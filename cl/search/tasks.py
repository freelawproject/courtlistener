"""Celery tasks for indexing search documents, percolating alerts, and generating embeddings."""

import asyncio
import concurrent.futures
import csv
import io
import json
import logging
import uuid
from collections.abc import Generator
from datetime import UTC, date, datetime
from functools import partial
from importlib import import_module
from pathlib import PurePosixPath
from random import randint
from typing import Any, Literal, NoReturn, NotRequired, TypedDict

from botocore import exceptions as botocore_exception
from celery import Task
from celery.canvas import chain
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.core.files.base import ContentFile
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Prefetch, QuerySet
from django.http import QueryDict
from django.template import loader
from elastic_transport import ObjectApiResponse
from elasticsearch.dsl import Document, Q, UpdateByQuery, connections
from elasticsearch.dsl.response import UpdateByQueryResponse
from elasticsearch.exceptions import (
    ApiError,
    ConflictError,
    ConnectionError,
    ConnectionTimeout,
    NotFoundError,
    RequestError,
)
from elasticsearch.helpers import parallel_bulk, streaming_bulk
from httpx import (
    HTTPStatusError,
    NetworkError,
    ReadError,
    RemoteProtocolError,
    TimeoutException,
)
from openai import (
    APIConnectionError,
    InternalServerError,
    RateLimitError,
)
from openai import APIError as OpenAIApiError
from openai import ConflictError as OpenAIApiConflictError
from redis import Redis

from cl.alerts.tasks import (
    percolator_response_processing,
    send_or_schedule_search_alerts,
)
from cl.audio.models import Audio
from cl.celery_init import app
from cl.corpus_importer.utils import is_bankruptcy_court
from cl.lib.db_tools import log_db_connection_info
from cl.lib.elasticsearch_utils import build_daterange_query
from cl.lib.microservice_utils import (
    log_invalid_embedding_errors,
    microservice,
)
from cl.lib.redis_utils import get_redis_interface
from cl.lib.search_index_utils import (
    get_parties_from_case_name,
    get_parties_from_case_name_bankr,
    index_documents_in_bulk,
)
from cl.lib.search_utils import (
    fetch_es_results_for_csv,
    get_headers_and_transformations_for_search_export,
)
from cl.lib.storage import AWSMediaStorage, S3IntelligentTieringStorage
from cl.lib.string_utils import camel_to_snake
from cl.people_db.models import Person, Position
from cl.search.docket_number_cleaner import (
    call_models_and_compare_results,
    process_llm_batches,
    tie_breaker_prompts,
    update_docket_number,
)
from cl.search.documents import (
    ES_CHILD_ID,
    AudioDocument,
    DocketDocument,
    ESRECAPDocument,
    OpinionClusterDocument,
    OpinionDocument,
    PersonDocument,
    PositionDocument,
)
from cl.search.es_docket_sources import (
    ALL_ES_SOURCES,
    ES_SOURCE_BY_NAME,
    RECAP_ES_SOURCE,
    SOURCE_BY_MODEL,
)
from cl.search.forms import SearchForm
from cl.search.models import (
    SEARCH_TYPES,
    Docket,
    DocketEntry,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    OpinionsCitedByRECAPDocument,
    RECAPDocument,
    SCOTUSDocument,
)
from cl.search.types import (
    ESDictDocument,
    ESDocumentNameType,
    ESDocumentType,
    ESModelType,
    EventTable,
    SaveESDocumentReturn,
)

# The models of every docket source, used to decide what's percolated.
SOURCE_DOCUMENT_MODELS = tuple(
    source.document_model for source in ALL_ES_SOURCES
)
SOURCE_METADATA_MODELS = tuple(
    source.metadata_model
    for source in ALL_ES_SOURCES
    if source.metadata_model is not None
)

percolator_alerts_models_supported = [
    Audio,
    RECAPDocument,
    SCOTUSDocument,
    Docket,
]

logger = logging.getLogger(__name__)

es_document_module = import_module("cl.search.documents")


def person_first_time_indexing(parent_id: int, position: Position) -> None:
    """Index a person and their no judiciary positions into Elasticsearch.

    It creates a parent document for the person and indexes each non-judiciary
    position as a child document.

    Args:
        parent_id: The ID of the Person.
        position: A Position instance.
    """
    # Create the parent document if it does not exist yet in ES
    person_doc = PersonDocument()
    doc = person_doc.prepare(position.person)
    PersonDocument(meta={"id": parent_id}, **doc).save(
        skip_empty=False, return_doc_meta=True
    )

    # After indexing the person, look for non-judicial positions that have not
    # been indexed and index them.
    person_positions = Position.objects.filter(person_id=parent_id)
    non_judicial_positions = [
        pos for pos in person_positions if not pos.is_judicial_position
    ]
    for person_position in non_judicial_positions:
        doc_id = ES_CHILD_ID(person_position.pk).POSITION
        if PositionDocument.exists(id=doc_id, routing=parent_id):
            continue

        position_doc = PositionDocument()
        pos_doc = position_doc.prepare(person_position)
        es_args = {
            "_routing": parent_id,
            "meta": {"id": doc_id},
        }
        PositionDocument(**es_args, **pos_doc).save(
            skip_empty=False,
            return_doc_meta=False,
            refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
        )


def get_instance_from_db[ModelT: ESModelType](
    instance_id: int, model: type[ModelT]
) -> ModelT | None:
    """Get a model instance from DB or return None if it doesn't exist.

    Args:
        instance_id: The primary key of the parent instance.
        model: The model class of the instance.

    Returns:
        The object instance or None if it doesn't exist.
    """
    try:
        return model.objects.get(pk=instance_id)
    except ObjectDoesNotExist:
        logger.warning(
            "The %s with ID %s doesn't exists and it cannot be updated in ES.",
            model.__name__,
            instance_id,
        )
        log_db_connection_info(model.__name__, instance_id)
        return None


@app.task(
    bind=True,
    autoretry_for=(ConnectionError, ConflictError, ConnectionTimeout),
    max_retries=5,
    retry_backoff=1 * 60,
    retry_backoff_max=10 * 60,
    retry_jitter=True,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def es_save_document(
    self: Task,
    instance_id: int,
    app_label: str,
    es_document_name: ESDocumentNameType,
    skip_percolator_request: bool = False,
) -> SaveESDocumentReturn | None:
    """Save a document in Elasticsearch using a provided callable.

    Args:
        self: The celery task
        instance_id: The instance ID of the document to save.
        app_label: The app label and model that belongs to the document
            being added.
        es_document_name: A Elasticsearch DSL document name.
        skip_percolator_request: Whether to skip the subsequent percolator
            request.

    Returns:
        `SaveESDocumentReturn` object containing the ID of the document
        saved in the ES index, the content of the document and the app label
        associated with the document or None.
    """
    es_args = {}
    es_document = getattr(es_document_module, es_document_name)

    # Get the instance to save in ES from DB.
    model = apps.get_model(app_label)
    instance = get_instance_from_db(instance_id, model)
    if not instance:
        # Abort task the instance is not found in DB.
        self.request.chain = None
        return None
    match app_label:
        case "people_db.Position":
            parent_id = getattr(instance.person, "pk", None)
            if not all(
                [
                    parent_id,
                    # avoid indexing position records if the parent is not a judge
                    instance.person.is_judge,
                ]
            ):
                self.request.chain = None
                return None
            if not PersonDocument.exists(id=parent_id):
                person_first_time_indexing(parent_id, instance)

            doc_id = ES_CHILD_ID(instance.pk).POSITION
            es_args["_routing"] = parent_id
        case "people_db.Person":
            # index person records only if they were ever a judge.
            if not instance.is_judge:
                self.request.chain = None
                return None
            doc_id = instance.pk
        case _ if model in SOURCE_BY_MODEL:
            parent_id = getattr(instance.docket_entry.docket, "pk", None)
            if not parent_id:
                self.request.chain = None
                return None

            if not DocketDocument.exists(id=parent_id):
                # create the parent document if it does not exist in ES
                docket_doc = DocketDocument()
                doc = docket_doc.prepare(instance.docket_entry.docket)
                DocketDocument(meta={"id": parent_id}, **doc).save(
                    skip_empty=False, return_doc_meta=True
                )
            doc_id = getattr(
                ES_CHILD_ID(instance.pk),
                SOURCE_BY_MODEL[type(instance)].child_id_property,
            )
            es_args["_routing"] = parent_id
        case "search.Opinion":
            parent_id = getattr(instance.cluster, "pk", None)
            if not parent_id:
                self.request.chain = None
                return None

            if not OpinionClusterDocument.exists(id=parent_id):
                # create the parent document if it does not exist in ES
                cluster_doc = OpinionClusterDocument()
                doc = cluster_doc.prepare(instance.cluster)
                OpinionClusterDocument(meta={"id": parent_id}, **doc).save(
                    skip_empty=False, return_doc_meta=True
                )

            doc_id = ES_CHILD_ID(instance.pk).OPINION
            es_args["_routing"] = parent_id
        case _:
            doc_id = instance_id

    es_args["meta"] = {"id": doc_id}
    es_doc = es_document()
    doc = es_doc.prepare(instance)
    response = es_document(**es_args, **doc).save(
        skip_empty=False,
        return_doc_meta=True,
        refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
    )
    if (
        type(instance) in percolator_alerts_models_supported
        and response["_version"] == 1
        and not skip_percolator_request
    ):
        # Only send search alerts when a new instance of a model that support
        # Alerts is indexed in ES _version:1
        return SaveESDocumentReturn(
            document_id=response["_id"].split("_")[-1],
            document_content=doc,
            app_label=app_label,
        )
    self.request.chain = None
    return None


def document_fields_to_update(
    es_document: type[ESDocumentType],
    main_instance: ESModelType,
    affected_fields: list[str],
    related_instance: ESModelType | None,
    fields_map: dict | None,
) -> dict[str, Any]:
    """Generate a dictionary of fields and values to update based on a provided map and an instance.

    Args:
        es_document: The Elasticsearch DSL document class.
        main_instance: The main instance to update, this is the instance
            that's directly related to the document mapping.
        affected_fields: A list of field names that need to be updated.
        related_instance: The related instance which is not directly
            connected to the document mapping, although some of its fields are used to
            populate the document.
        fields_map: A map from which ES field names are to be extracted.

    Returns:
        A dictionary with fields and values to update.
    """
    fields_to_update = {}

    if fields_map and related_instance:
        # If a fields_maps and a related instance is provided, extract the
        # fields values from the related instance or using the main instance
        # prepare methods.

        # If any of the changed fields has a "prepare" value, extract all the
        # values based on the foreign key relations.
        contains_prepare = any(
            fields_map.get(field, []) == ["prepare"]
            for field in affected_fields
        )
        if contains_prepare:
            return es_document().prepare(main_instance)

        for field in affected_fields:
            document_fields = fields_map[field]
            for doc_field in document_fields:
                if not doc_field:
                    continue
                if field.startswith("get_") and field.endswith("_display"):
                    fields_to_update[doc_field] = getattr(
                        related_instance, field
                    )()
                else:
                    prepare_method = getattr(
                        es_document(), f"prepare_{doc_field}", None
                    )
                    if prepare_method:
                        field_value = prepare_method(main_instance)
                    else:
                        if (
                            es_document == DocketDocument
                            and doc_field == "party"
                        ):
                            # Get party from docket case_name if no normalized
                            # parties are available.
                            if main_instance.parties.exists():
                                continue
                            field_value = (
                                get_parties_from_case_name_bankr(
                                    main_instance.case_name
                                )
                                if is_bankruptcy_court(main_instance.court_id)
                                else get_parties_from_case_name(
                                    main_instance.case_name
                                )
                            )
                        else:
                            field_value = getattr(related_instance, field)
                    fields_to_update[doc_field] = field_value
    else:
        # No fields_map is provided, extract field values only using the main
        # instance prepare methods.
        for field in affected_fields:
            prepare_method = getattr(es_document(), f"prepare_{field}", None)
            if not prepare_method:
                continue
            field_value = prepare_method(main_instance)
            fields_to_update[field] = field_value

    if fields_to_update:
        # If fields to update, append the timestamp to be updated too.
        prepare_timestamp = getattr(es_document(), "prepare_timestamp", None)
        if prepare_timestamp:
            field_value = prepare_timestamp(main_instance)
            fields_to_update["timestamp"] = field_value
    return fields_to_update


@app.task(
    bind=True,
    max_retries=3,
    ignore_result=True,
)
def email_search_results(self: Task, user_id: int, query: str):
    """Sends an email to the user with their search results as a CSV attachment.

    Args:
        self: The bound Celery task.
        user_id: The ID of the user to send the email to.
        query: The user's search query string.
    """
    user = User.objects.get(pk=user_id)
    # Parse the query string into a dictionary
    qd = QueryDict(query.encode(), mutable=True)

    # Create a search form instance and validate the query data
    search_form = SearchForm(qd)
    if not search_form.is_valid():
        return

    # Get the cleaned data from the validated form
    cd = search_form.cleaned_data

    # Fetch search results from Elasticsearch based on query and search type
    search_results, error = fetch_es_results_for_csv(
        queryset=qd, search_type=cd["type"]
    )

    # Retry task if an error occurred and retry limit not reached.
    if error:
        if self.request.retries == self.max_retries:
            return
        raise self.retry()

    if not search_results:
        return

    # Get the headers and basic transformation for the CSV file based on the
    # search type
    csv_headers, csv_transformations = (
        get_headers_and_transformations_for_search_export(cd["type"])
    )
    if not csv_headers:
        return

    # Create the CSV content and store in a StringIO object
    with io.StringIO() as output:
        csvwriter = csv.DictWriter(
            output,
            fieldnames=csv_headers,
            extrasaction="ignore",
            quotechar='"',
            quoting=csv.QUOTE_ALL,
        )
        csvwriter.writeheader()
        for row in search_results:
            if csv_transformations:
                for key, function in csv_transformations.items():
                    row[key] = function(row[key] if key in row else row)

            clean_dict = {
                camel_to_snake(key): value for key, value in row.items()
            }
            csvwriter.writerow(clean_dict)

        csv_content: str = output.getvalue()

    # Prepare email content
    txt_template = loader.get_template("search_results_email.txt")
    email_context = {
        "username": user.username,
        "query_link": f"https://www.courtlistener.com/?{query}",
    }

    # Create email object
    message = EmailMessage(
        subject="Your Search Results are Ready!",
        body=txt_template.render(email_context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
    )

    # Generate a filename for the CSV attachment with timestamp
    now = datetime.now()
    filename = f"search_results_{now.strftime('%Y%m%d_%H%M%S')}.csv"

    # Send email with attachments
    message.attach(filename, csv_content, "text/csv")
    message.send(fail_silently=False)


@app.task(
    bind=True,
    autoretry_for=(ConnectionError, ConflictError, ConnectionTimeout),
    max_retries=5,
    retry_backoff=1 * 60,
    retry_backoff_max=10 * 60,
    retry_jitter=True,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def update_es_document(
    self: Task,
    es_document_name: ESDocumentNameType,
    fields_to_update: list[str],
    main_instance_data: tuple[str, int],
    related_instance_data: tuple[str, int] | None = None,
    fields_map: dict | None = None,
    skip_percolator_request: bool = False,
    should_check_for_embeddings: bool = False,
) -> SaveESDocumentReturn | None:
    """Update a document in Elasticsearch.

    Args:
        self: The celery task
        es_document_name: The Elasticsearch document type name.
        fields_to_update: A list containing the fields to update.
        main_instance_data: A two tuple, the main instance app label and the
            main instance ID to update.
        related_instance_data: A two-tuple: the related instance's app label
            and the related instance ID from which to extract field values. None if the
            update doesn't involve a related instance.
        fields_map: A dict containing fields that can be updated or None if
            mapping is not required for the update.
        skip_percolator_request: Whether to skip the subsequent percolator request
        should_check_for_embeddings: Only set by tasks sent by the previous
            release. If True for an OpinionDocument, also indexes the
            opinion's embeddings from S3. Remove in a follow-up (#8680).

    Returns:
        `SaveESDocumentReturn` object containing the ID of the document
        saved in the ES index, the content of the document and the app label
        associated with the document or None.
    """
    es_document = getattr(es_document_module, es_document_name)
    main_app_label, main_instance_id = main_instance_data
    if should_check_for_embeddings and es_document is OpinionDocument:
        # Only for the deploy window of #8680: the previous release's signal
        # processor chains this task after computing embeddings and expects
        # it to index them. Remove with this parameter once that release's
        # tasks are gone.
        index_single_opinion_embeddings(None, main_instance_id)
    # Get the main instance from DB, to extract the latest values.
    main_model = apps.get_model(main_app_label)
    main_model_instance = get_instance_from_db(main_instance_id, main_model)
    if not main_model_instance:
        return None

    es_doc = get_doc_from_es(es_document, main_model_instance)
    if not es_doc:
        return None

    related_instance = None
    # If provided, get the related instance from DB to extract the latest values.
    related_instance_app_label = None
    if related_instance_data:
        related_instance_app_label, related_instance_id = related_instance_data
        related_instance_model = apps.get_model(related_instance_app_label)
        related_instance = get_instance_from_db(
            related_instance_id, related_instance_model
        )
        if not related_instance:
            return None

    # Get the fields to update and their values from DB.
    fields_values_to_update = document_fields_to_update(
        es_document,
        main_model_instance,
        fields_to_update,
        related_instance,
        fields_map,
    )
    if not fields_values_to_update:
        # Abort, avoid updating not indexed fields, like "source" in Docket.
        return None

    Document.update(
        es_doc,
        **fields_values_to_update,
        refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
    )

    if not skip_percolator_request and should_percolate_update(
        main_model_instance,
        related_instance_app_label,
        fields_to_update,
    ):
        doc = es_doc.prepare(main_model_instance)
        return SaveESDocumentReturn(
            document_id=str(main_instance_id),
            document_content=doc,
            app_label=main_app_label,
        )

    # Abort subsequent percolation tasks for not supported models.
    self.request.chain = None
    return None


def should_percolate_update(
    main_instance: ESModelType,
    related_instance_app_label: str | None,
    fields_to_update: list[str],
) -> bool:
    """Decide whether a partial ES update should trigger search alerts.

    Covers dockets and docket-source documents (RECAP, SCOTUS).

    Args:
        main_instance: The updated main instance.
        related_instance_app_label: The app label of the related instance
            whose change triggered the update, if any.
        fields_to_update: The ES fields updated.

    Returns:
        True if the update should be percolated.
    """
    if related_instance_app_label and (
        apps.get_model(related_instance_app_label) in SOURCE_METADATA_MODELS
    ):
        # Docket metadata changes (BankruptcyInformation,
        # ScotusDocketMetadata) update the Docket.
        return True
    if not isinstance(main_instance, (Docket, *SOURCE_DOCUMENT_MODELS)):
        return False
    if related_instance_app_label == "search.DocketEntry":
        # A RECAP entry change would re-percolate every document of the
        # entry, so RECAP skips it. SCOTUS entry changes are percolated.
        return False
    # Updates that bring a document's file or text are percolated once its
    # text is ready instead: after citation matching for RECAP, and after
    # the PDF processing for SCOTUS (percolate_scotus_document).
    return not {"plain_text", "filepath_local"} & set(fields_to_update)


def get_es_doc_id_and_parent_id(
    es_document: type[ESDocumentType], instance: ESModelType
) -> tuple[int | str, int | None]:
    """Retrieve the Elasticsearch document ID and parent ID for a given ES document type and DB instance.

    Args:
        es_document: The ES document class type.
        instance: The DB instance related to the ES document.

    Returns:
        A two-tuple containing the Elasticsearch document ID and the
        parent ID.
    """
    if es_document is PositionDocument:
        doc_id = ES_CHILD_ID(instance.pk).POSITION
        parent_id = getattr(instance, "person_id", None)
    elif es_document is ESRECAPDocument and type(instance) in SOURCE_BY_MODEL:
        doc_id = getattr(
            ES_CHILD_ID(instance.pk),
            SOURCE_BY_MODEL[type(instance)].child_id_property,
        )
        parent_id = getattr(instance.docket_entry, "docket_id", None)
    elif es_document is OpinionDocument:
        doc_id = ES_CHILD_ID(instance.pk).OPINION
        parent_id = getattr(instance, "cluster_id", None)
    else:
        doc_id = instance.pk
        parent_id = None

    return doc_id, parent_id


def get_doc_from_es[DocumentT: ESDocumentType](
    es_document: type[DocumentT],
    instance: ESModelType,
) -> DocumentT | None:
    """Get a document in Elasticsearch.

    Args:
        es_document: The Elasticsearch document type.
        instance: The instance of the document to retrieve.

    Returns:
        An Elasticsearch document if found, otherwise None.
    """
    # Get doc_id and routing for parent and child documents.
    instance_id, parent_id = get_es_doc_id_and_parent_id(es_document, instance)
    get_args: dict[str, int | str] = (
        {"id": instance_id, "routing": parent_id}
        if parent_id
        else {"id": instance_id}
    )
    try:
        main_doc = es_document.get(**get_args)
    except NotFoundError:
        if isinstance(instance, Person) and not instance.is_judge:
            # If the instance is a Person and is not a Judge, avoid indexing.
            return None

        es_args: dict[str, int | str | dict] = (
            {"_routing": parent_id} if parent_id else {}
        )
        doc = es_document().prepare(instance)
        es_args["meta"] = {"id": instance_id}
        try:
            es_document(**es_args, **doc).save(
                skip_empty=False,
                return_doc_meta=False,
                refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
            )
        except (ConflictError, RequestError) as exc:
            logger.error(
                "Error indexing the %s with ID: %s. Exception was: %s",
                es_document.Django.model.__name__.capitalize(),
                instance_id,
                type(exc).__name__,
            )

        return None
    return main_doc


def handle_ubq_retries(
    self: Task,
    exc: (
        ConnectionError
        | ConflictError
        | ConnectionTimeout
        | NotFoundError
        | ApiError
    ),
    count_query: QuerySet | None = None,
) -> NoReturn:
    """Handles the retry logic for update_children_docs_by_query task based on the exception received and number of documents to update.

    Always raises: either a retry or the exception it was given.

    Args:
        self: The celery task
        exc: The exception that triggered the retry.
        count_query: Optional a Queryset to retrieve the number of docs to
            update.
    """
    # ConflictError and NotFoundError are ApiError subclasses that are always
    # retried, so they're excluded here. Any other ApiError is only retried
    # when it's a search_context_missing_exception.
    if isinstance(exc, ApiError) and not isinstance(
        exc, ConflictError | NotFoundError
    ):
        error_info = exc.info if isinstance(exc.info, dict) else {}
        if (
            error_info.get("error", {}).get("type")
            != "search_context_missing_exception"
        ):
            raise exc

    retry_count = self.request.retries
    if retry_count >= self.max_retries:
        raise exc

    if isinstance(exc, ConnectionError | ConnectionTimeout) and count_query:
        num_documents = count_query.count()
        estimated_time_ms = num_documents * 90  # 90ms per document
        # Convert ms to seconds
        estimated_delay_sec = round(estimated_time_ms / 1000)
        # Apply exponential backoff with jitter
        min_delay_sec = max(estimated_delay_sec, 10)
        jitter_sec = randint(10, 30)
        countdown_sec = ((retry_count + 1) * min_delay_sec) + jitter_sec
    else:
        # Default case for ConflictError, NotFoundError or ApiError search_context_missing_exception
        min_delay_sec = 10  # 10 seconds
        max_delay_sec = 15  # 15 seconds
        countdown_sec = ((retry_count + 1) * min_delay_sec) + randint(
            min_delay_sec, max_delay_sec
        )

    raise self.retry(exc=exc, countdown=countdown_sec)


def count_docket_child_documents(docket: Docket) -> int:
    """Count the documents of every source under a Docket, i.e. the child documents its ES parent should have.

    Args:
        docket: The Docket whose documents to count.
    """
    return sum(
        source.document_model.objects.filter(
            docket_entry__docket_id=docket.pk
        ).count()
        for source in ALL_ES_SOURCES
        # A source limited to other courts can't have children here, so
        # skip it without a query.
        if not source.court_ids or docket.court_id in source.court_ids
    )


def handle_incomplete_ubq_update(
    self: Task,
    response: UpdateByQueryResponse,
    expected_doc_count: int,
    es_document_name: ESDocumentNameType,
    parent_instance_id: int,
) -> None:
    """Retry an UpdateByQuery that didn't update every child document.

    An UpdateByQuery only updates children that are already searchable, so
    a child indexed shortly before it is skipped and keeps stale parent
    fields (see #7965). Version conflicts leave the same kind of gap.

    Logs a warning and schedules a single retry, which gives pending writes
    time to become searchable. Never raises once that retry is used: a gap
    that outlives it means the child isn't in ES at all.

    Args:
        self: The celery task
        response: The UpdateByQuery response.
        expected_doc_count: The number of child documents in the database.
        es_document_name: The Elasticsearch Document type updated.
        parent_instance_id: The parent instance ID.
    """
    missing_doc_count = expected_doc_count - response.total
    if (
        missing_doc_count <= 0
        and not response.version_conflicts
        and not response.failures
    ):
        return

    logger.warning(
        "Incomplete UBQ update of %s children for parent ID %s: matched %s "
        "of %s documents, %s version conflicts, %s failures.",
        es_document_name,
        parent_instance_id,
        response.total,
        expected_doc_count,
        response.version_conflicts,
        len(response.failures),
    )
    if self.request.retries:
        return
    raise self.retry(countdown=randint(10, 25))


@app.task(
    bind=True,
    max_retries=5,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def update_children_docs_by_query(
    self: Task,
    es_document_name: ESDocumentNameType,
    parent_instance_id: int,
    fields_to_update: list[str],
    fields_map: dict[str, str] | None = None,
    event_table: EventTable | None = None,
) -> None:
    """Update child documents in Elasticsearch in bulk using the UpdateByQuery API.

    Args:
        self: The celery task
        es_document_name: The Elasticsearch Document type name to update.
        parent_instance_id: The parent instance ID containing the fields to update.
        fields_to_update: List of field names to be updated.
        fields_map: A mapping from model fields to Elasticsearch document fields.
        event_table: Optional, the EventTable type that triggered the action
    """
    es_document = getattr(es_document_module, es_document_name)
    s = es_document.search()
    if es_document is PositionDocument:
        s = s.query("parent_id", type="position", id=parent_instance_id)
        parent_doc_class = PersonDocument
        main_doc = parent_doc_class.exists(parent_instance_id)
        parent_instance = get_instance_from_db(parent_instance_id, Person)
        if not parent_instance:
            return
        count_query = Position.objects.filter(person_id=parent_instance_id)
        count_children = count_query.count

    elif es_document is ESRECAPDocument:
        if event_table == EventTable.DOCKET_ENTRY:
            s = s.query("term", docket_entry_id=parent_instance_id)
            parent_instance = get_instance_from_db(
                parent_instance_id, DocketEntry
            )
            if not parent_instance:
                return
            main_instance_id = parent_instance.docket.pk
            count_query = RECAPDocument.objects.filter(
                docket_entry_id=parent_instance_id
            )
            # The term query on docket_entry_id only matches RECAP
            # documents; other sources keep their entry ID in
            # docket_entry_uid.
            count_children = count_query.count
        elif event_table in [None, EventTable.DOCKET]:
            s = s.query(
                "parent_id", type="recap_document", id=parent_instance_id
            )
            parent_instance = get_instance_from_db(parent_instance_id, Docket)
            if not parent_instance:
                return
            main_instance_id = parent_instance.pk
            count_query = RECAPDocument.objects.filter(
                docket_entry__docket_id=parent_instance_id
            )
            # The parent_id query matches the children of every source,
            # so all of them are expected to be updated.
            count_children = partial(
                count_docket_child_documents, parent_instance
            )
        else:
            return
        parent_doc_class = DocketDocument
        main_doc = parent_doc_class.exists(main_instance_id)
    elif (
        es_document is OpinionDocument or es_document is OpinionClusterDocument
    ):
        s = s.query("parent_id", type="opinion", id=parent_instance_id)
        parent_doc_class = OpinionClusterDocument
        parent_instance = get_instance_from_db(
            parent_instance_id, OpinionCluster
        )
        main_doc = parent_doc_class.exists(parent_instance_id)
        if not parent_instance:
            return
        # Opinion versions aren't indexed, so they aren't counted.
        count_query = Opinion.objects.filter(
            cluster_id=parent_instance_id, main_version__isnull=True
        )
        count_children = count_query.count

    else:
        # Abort UBQ update for a not supported document
        return

    if not main_doc:
        # The parent may only be missing because its own indexing task hasn't
        # run yet, so retry once before giving up.
        if not self.request.retries:
            raise self.retry(countdown=randint(10, 25))
        return

    client = connections.get_connection(alias="no_retry_connection")
    ubq = (
        UpdateByQuery(using=client, index=es_document._index._name)
        .query(s.to_dict()["query"])
        .params(
            timeout=f"{settings.ELASTICSEARCH_TIMEOUT}s",
            # Aborting on the first version conflict would leave every child
            # after it stale; handle_incomplete_ubq_update retries instead.
            conflicts="proceed",
        )
    )

    # Build the UpdateByQuery script and execute it
    script_lines = []
    params = {}
    if fields_to_update:
        # If there are fields to update include the timestamp field too.
        fields_to_update = [*fields_to_update, "timestamp"]
    for field_to_update in fields_to_update:
        field_list = (
            ["timestamp"]
            if field_to_update == "timestamp"
            else (
                fields_map[field_to_update]
                if fields_map
                else [field_to_update]
            )
        )
        for field_name in field_list:
            script_lines.append(
                f"ctx._source.{field_name} = params.{field_name};"
            )
            prepare_method = getattr(
                parent_doc_class(), f"prepare_{field_name}", None
            )
            if prepare_method:
                # This work for DE but might not work for other types or fields that
                # require some processing.
                params[field_name] = prepare_method(parent_instance)
            else:
                params[field_name] = getattr(parent_instance, field_to_update)
    script_source = "\n".join(script_lines)

    ubq = ubq.script(source=script_source, params=params)
    try:
        response = ubq.execute()
    except (
        ConnectionError,
        ConflictError,
        ConnectionTimeout,
        NotFoundError,
        ApiError,
    ) as exc:
        handle_ubq_retries(self, exc, count_query=count_query)

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        es_document._index.refresh()

    handle_incomplete_ubq_update(
        self, response, count_children(), es_document_name, parent_instance_id
    )


@app.task(
    bind=True,
    autoretry_for=(
        ConnectionError,
        NotFoundError,
        ConflictError,
        ConnectionTimeout,
    ),
    max_retries=5,
    retry_backoff=1 * 60,
    retry_backoff_max=10 * 60,
    retry_jitter=True,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def index_docket_parties_in_es(
    self: Task, docket_id: int, percolate_parties: bool = True
) -> None:
    """Update a document in Elasticsearch.

    Args:
        self: The celery task
        docket_id: The docket ID to update in ES.
        percolate_parties: Whether percolate parties.
    """
    docket = get_instance_from_db(docket_id, Docket)
    if not docket:
        return
    docket_document_dict = DocketDocument().prepare(docket)
    party_fields = [
        "party_id",
        "party",
        "attorney_id",
        "attorney",
        "firm_id",
        "firm",
    ]
    fields_to_update = {
        key: values
        for key, values in docket_document_dict.items()
        if key in party_fields
    }
    docket_document = DocketDocument.get(id=docket_id)
    Document.update(
        docket_document,
        **fields_to_update,
        refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
    )
    if percolate_parties:
        # Percolate Docket after parties are up-to-date.
        chain(
            send_or_schedule_search_alerts.s(
                SaveESDocumentReturn(
                    document_id=str(docket_id),
                    document_content=docket_document_dict,
                    app_label="search.Docket",
                )
            ),
            percolator_response_processing.s(),
        ).apply_async()


def bulk_indexing_generator(
    docs_query_set: QuerySet,
    es_document: type[ESDocumentType],
    base_doc: dict[str, str],
    child_id_property: str | None = None,
    parent_id: int | None = None,
) -> Generator[ESDictDocument]:
    """Generate ES documents for bulk indexing.

    Args:
        docs_query_set: The queryset of model instances to be indexed.
        es_document: The Elasticsearch document class corresponding to
            the instance model.
        child_id_property: Optional, the property to be used for generating
            ES child document ID.
        parent_id: Optional, the parent instance ID used for routing in ES.
            This parameter must only be provided when indexing documents that belong to
            the same parent document.
        base_doc: The base ES document fields.

    Returns:
        Yields ES child documents for bulk indexing.
    """
    parent_id_mappings = {
        # Every docket source's documents reach their Docket through
        # docket_entry, the same assumption es_save_document makes.
        **{
            source.child_id_property: lambda document: (
                document.docket_entry.docket_id
            )
            for source in ALL_ES_SOURCES
        },
        "OPINION": lambda document: document.cluster_id,
    }
    for doc in docs_query_set.iterator():
        es_doc = es_document().prepare(doc)
        if child_id_property:
            if not parent_id:
                routing_id_lambda = parent_id_mappings.get(child_id_property)
                if not routing_id_lambda:
                    continue
                # Get the routing_id from the parent document's ID.
                routing_id = routing_id_lambda(doc)
            else:
                # The parent_id was provided when indexing documents that
                # belong to the same parent.
                routing_id = parent_id
            doc_params = {
                "_id": getattr(ES_CHILD_ID(doc.pk), child_id_property),
                "_routing": f"{routing_id}",
            }
        else:
            doc_params = {
                "_id": doc.pk,
            }
        es_doc.update(base_doc)
        es_doc.update(doc_params)
        yield es_doc


def index_documents_in_bulk_from_queryset(
    docs_queryset: QuerySet,
    es_document: type[ESDocumentType],
    base_doc: dict[str, str],
    child_id_property: str | None = None,
    parent_instance_id: int | None = None,
    use_streaming_bulk: bool = False,
) -> list[str]:
    """Index documents in bulk from a queryset into ES.

    Indexes documents using either streaming or parallel bulk  operations,
    depending on the mode.

    Args:
        docs_queryset: A queryset containing the documents to index.
        es_document: The Elasticsearch document class corresponding to
            the instance model.
        child_id_property: Optional, the property to be used for generating
            ES child document ID.
        base_doc: The base ES document fields.
        parent_instance_id: Optional, the parent instance ID used for
            routing in ES.
        use_streaming_bulk: Set to True to enable streaming bulk, which is used in
            TestCase-based tests because parallel_bulk is incompatible with them.
            Or force the use of streaming_bulk to reduce memory usage.
            https://github.com/freelawproject/courtlistener/pull/3324#issue-1970675619
            Default is False.

    Returns:
        A list of IDs of documents that failed to index.
    """
    client = connections.get_connection()
    failed_child_docs = []

    if use_streaming_bulk:
        # Use streaming_bulk in TestCase based tests. Since parallel_bulk
        # doesn't work on them. Or force the use of streaming_bulk to reduce
        # memory usage.
        for success, info in streaming_bulk(
            client,
            bulk_indexing_generator(
                docs_queryset,
                es_document,
                base_doc,
                child_id_property,
                parent_instance_id,
            ),
            chunk_size=settings.ELASTICSEARCH_BULK_BATCH_SIZE,
        ):
            if not success:
                failed_child_docs.append(info["index"]["_id"])
    else:
        # Use parallel_bulk in production and tests based on TransactionTestCase
        for success, info in parallel_bulk(
            client,
            bulk_indexing_generator(
                docs_queryset,
                es_document,
                base_doc,
                child_id_property,
                parent_instance_id,
            ),
            thread_count=settings.ELASTICSEARCH_PARALLEL_BULK_THREADS,
            chunk_size=settings.ELASTICSEARCH_BULK_BATCH_SIZE,
        ):
            if not success:
                failed_child_docs.append(info["index"]["_id"])

    return failed_child_docs


@app.task(
    bind=True,
    autoretry_for=(ConnectionError,),
    max_retries=3,
    interval_start=5,
    ignore_result=True,
)
def index_parent_and_child_docs(
    self: Task,
    instance_ids: list[int],
    search_type: str,
    use_streaming_bulk: bool = False,
    source_name: str = RECAP_ES_SOURCE.name,
) -> None:
    """Index parent and child documents in Elasticsearch.

    Args:
        self: The Celery task instance
        instance_ids: The parent instance IDs to index.
        search_type: The Search Type to index parent and child docs.
        use_streaming_bulk: Set to True to enable streaming bulk, which is used in
            TestCase-based tests because parallel_bulk is incompatible with them.
            Or force the use of streaming_bulk to reduce memory usage.
            https://github.com/freelawproject/courtlistener/pull/3324#issue-1970675619
            Default is False.
        source_name: The name of a registered ESDocketSource. For the
            RECAP search type, its documents are indexed as children; other
            search types don't use it.
    """
    source = ES_SOURCE_BY_NAME[source_name]
    match search_type:
        case SEARCH_TYPES.PEOPLE:
            parent_es_document = PersonDocument
            child_es_document = PositionDocument
            child_id_property = "POSITION"
        case SEARCH_TYPES.RECAP:
            parent_es_document = DocketDocument
            child_es_document = ESRECAPDocument
            child_id_property = source.child_id_property
        case SEARCH_TYPES.OPINION:
            parent_es_document = OpinionClusterDocument
            child_es_document = OpinionDocument
            child_id_property = "OPINION"
        case _:
            return

    model_label = parent_es_document.Django.model.__name__.capitalize()
    for instance_id in instance_ids:
        if search_type == SEARCH_TYPES.PEOPLE:
            instance = Person.objects.prefetch_related("positions").get(
                pk=instance_id
            )
            child_docs = instance.positions.all()
        elif search_type == SEARCH_TYPES.RECAP:
            instance = Docket.objects.get(pk=instance_id)
            child_docs = source.document_model.objects.filter(
                docket_entry__docket=instance
            )
        elif search_type == SEARCH_TYPES.OPINION:
            instance = OpinionCluster.objects.get(pk=instance_id)
            child_docs = instance.sub_opinions.all()
        else:
            return

        if not parent_es_document.exists(instance_id):
            # Parent document is not yet indexed, index it.
            doc = parent_es_document().prepare(instance)
            es_args = {
                "meta": {"id": instance_id},
            }
            try:
                parent_es_document(**es_args, **doc).save(
                    skip_empty=False,
                    return_doc_meta=False,
                    refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
                )
            except (ConflictError, RequestError) as exc:
                logger.error(
                    "Error indexing the %s with ID: %s. Exception was: %s",
                    model_label,
                    instance_id,
                    type(exc).__name__,
                )
                continue

        # Index child documents in bulk.
        base_doc = {
            "_op_type": "index",
            "_index": parent_es_document._index._name,
        }

        failed_child_docs = index_documents_in_bulk_from_queryset(
            child_docs,
            child_es_document,
            base_doc,
            child_id_property=child_id_property,
            parent_instance_id=instance_id,
            use_streaming_bulk=use_streaming_bulk,
        )

        if failed_child_docs:
            logger.error(
                "Error indexing child documents from the %s with ID: %s. Child IDs are: %s",
                model_label,
                instance_id,
                failed_child_docs,
            )

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        parent_es_document._index.refresh()


@app.task(
    bind=True,
    autoretry_for=(ConnectionError,),
    max_retries=3,
    interval_start=5,
    ignore_result=True,
)
def index_parent_or_child_docs_in_es(
    self: Task,
    instance_ids: list[int],
    search_type: str,
    document_type: str | None,
    use_streaming_bulk: bool = False,
    source_name: str = RECAP_ES_SOURCE.name,
) -> None:
    """Index parent or child documents in Elasticsearch.

    Args:
        self: The Celery task instance
        instance_ids: The parent instance IDs to index.
        search_type: The Search Type to index parent and child docs.
        document_type: The document type to index, 'parent' or 'child' documents
        use_streaming_bulk: Set to True to enable streaming bulk, which is used in
            TestCase-based tests because parallel_bulk is incompatible with them.
            Or force the use of streaming_bulk to reduce memory usage.
            https://github.com/freelawproject/courtlistener/pull/3324#issue-1970675619
            Default is False.
        source_name: The name of a registered ESDocketSource. For the
            RECAP search type, child instance_ids are its documents; other
            search types don't use it.

    Raises:
        ValueError: If indexing child documents for a search type that has
            none.
    """
    parent_instances = QuerySet()
    child_instances = QuerySet()
    child_es_document = None
    child_id_property = None
    source = ES_SOURCE_BY_NAME[source_name]
    match search_type:
        case SEARCH_TYPES.RECAP:
            parent_es_document = DocketDocument
            child_es_document = ESRECAPDocument
            child_id_property = source.child_id_property
            if document_type == "parent":
                parent_instances = Docket.objects.filter(pk__in=instance_ids)
            elif document_type == "child":
                child_instances = source.document_model.objects.filter(
                    pk__in=instance_ids
                )
        case SEARCH_TYPES.OPINION:
            parent_es_document = OpinionClusterDocument
            child_es_document = OpinionDocument
            child_id_property = "OPINION"
            if document_type == "parent":
                parent_instances = OpinionCluster.objects.filter(
                    pk__in=instance_ids
                )
            elif document_type == "child":
                child_instances = Opinion.objects.filter(pk__in=instance_ids)
        case SEARCH_TYPES.ORAL_ARGUMENT:
            parent_es_document = AudioDocument
            if document_type == "parent":
                parent_instances = Audio.objects.filter(pk__in=instance_ids)
        case _:
            return

    base_doc = {
        "_op_type": "index",
        "_index": parent_es_document._index._name,
    }
    if document_type == "child":
        if child_es_document is None:
            raise ValueError(f"{search_type} has no child documents to index.")
        # Then index only child documents in bulk.
        failed_docs = index_documents_in_bulk_from_queryset(
            child_instances,
            child_es_document,
            base_doc,
            child_id_property=child_id_property,
            use_streaming_bulk=use_streaming_bulk,
        )

        if failed_docs:
            # The ES document class is shared by every docket source, so
            # name the failing model from the queryset instead.
            model_label = child_instances.model.__name__.capitalize()
            logger.error(
                "Error indexing documents from %s, Failed Doc IDs are: %s",
                model_label,
                failed_docs,
            )

    if document_type == "parent":
        # Index only parent documents.
        failed_docs = index_documents_in_bulk_from_queryset(
            parent_instances,
            parent_es_document,
            base_doc,
            use_streaming_bulk=use_streaming_bulk,
        )
        if failed_docs:
            model_label = parent_es_document.Django.model.__name__.capitalize()
            logger.error(
                "Error indexing documents from %s, Failed Doc IDs are: %s",
                model_label,
                failed_docs,
            )

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        parent_es_document._index.refresh()


@app.task(
    bind=True,
    autoretry_for=(ConnectionError, ConflictError, ConnectionTimeout),
    max_retries=5,
    retry_backoff=1 * 60,
    retry_backoff_max=10 * 60,
    retry_jitter=True,
    ignore_result=True,
    queue=settings.CELERY_ETL_TASK_QUEUE,
)
def remove_document_from_es_index(
    self: Task,
    es_document_name: ESDocumentNameType,
    instance_id: int,
    routing: int | None,
) -> None:
    """Remove a document from an Elasticsearch index.

    Args:
        self: The celery task
        es_document_name: The Elasticsearch document type name.
        instance_id: The ID of the instance to be removed from the
            Elasticsearch index.
        routing: The routing value used to look up the document.
    """
    es_document = getattr(es_document_module, es_document_name)
    delete_args: dict[str, int | str] = {
        "index": es_document._index._name,
        "id": instance_id,
    }
    if routing:
        delete_args["routing"] = routing
    es = connections.get_connection()
    try:
        es.delete(**delete_args)
        if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
            # Set auto-refresh, used for testing.
            es_document._index.refresh()
    except NotFoundError:
        logger.info(
            "The document with ID: %s can't be deleted from the %s index,"
            " it doesn't exist.",
            instance_id,
            es_document._index._name,
        )


@app.task(
    bind=True,
    autoretry_for=(ConnectionError,),
    max_retries=5,
    interval_start=5,
    ignore_result=True,
)
def index_dockets_in_bulk(
    self: Task, instance_ids: list[int], testing_mode: bool = False
) -> None:
    """Index dockets in bulk in Elasticsearch.

    Args:
        self: The Celery task instance
        instance_ids: The Docket IDs to index.
        testing_mode: Set to True to enable streaming bulk, which is used in
            TestCase-based tests because parallel_bulk is incompatible with them.
            https://github.com/freelawproject/courtlistener/pull/3324#issue-1970675619
            Default is False.
    """
    dockets = Docket.objects.filter(pk__in=instance_ids)
    # Index dockets in bulk.
    client = connections.get_connection()
    base_doc = {
        "_op_type": "index",
        "_index": DocketDocument._index._name,
    }
    failed_docs = []
    if testing_mode:
        # Use streaming_bulk in TestCase based tests. Since parallel_bulk
        # doesn't work on them.
        for success, info in streaming_bulk(
            client,
            bulk_indexing_generator(
                dockets,
                DocketDocument,
                base_doc,
            ),
            chunk_size=settings.ELASTICSEARCH_BULK_BATCH_SIZE,
        ):
            if not success:
                failed_docs.append(info["index"]["_id"])

    else:
        for success, info in parallel_bulk(
            client,
            bulk_indexing_generator(
                dockets,
                DocketDocument,
                base_doc,
            ),
            thread_count=settings.ELASTICSEARCH_PARALLEL_BULK_THREADS,
            chunk_size=settings.ELASTICSEARCH_BULK_BATCH_SIZE,
        ):
            if not success:
                failed_docs.append(info["index"]["_id"])

    if failed_docs:
        logger.error("Error indexing Dockets in bulk IDs are: %s", failed_docs)

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        DocketDocument._index.refresh()


def build_bulk_cites_doc[ModelT: ESModelType](
    es_child_doc_class: type[ESDocumentType],
    child_id: int,
    child_doc_model: type[ModelT],
) -> tuple[ESDictDocument, ModelT | None]:
    """Builds a bulk document for updating cites field in an ES document.

    Args:
        es_child_doc_class: The ES child document class to update.
        child_id: The child document ID to update.
        child_doc_model: The child document to update model class.

    Returns:
        A two-tuple: a dictionary representing the ES update operation if
        the document exists; otherwise an empty dictionary and the related
        document’s instance if available.
    """
    child_instance = get_instance_from_db(child_id, child_doc_model)
    if not child_instance:
        return {}, None

    match child_instance:
        case RECAPDocument():
            parent_document_id = child_instance.docket_entry.docket.pk
            child_id_property = "RECAP"
        case Opinion():
            parent_document_id = child_instance.cluster.pk
            child_id_property = "OPINION"
        case _:
            return {}, None

    cites_prepared = es_child_doc_class().prepare_cites(child_instance)
    doc_id = getattr(ES_CHILD_ID(child_id), child_id_property)
    if not es_child_doc_class.exists(id=doc_id, routing=parent_document_id):
        # If the ChildDocument does not exist, it might not be indexed yet.
        # Raise a NotFoundError to retry the task; hopefully, it will be
        # indexed soon.
        raise NotFoundError(
            f"The {child_doc_model.__name__} {child_instance.pk} is not indexed.",
            "",
            {"id": child_instance.pk},
        )

    doc_to_update = {
        "_id": doc_id,
        "_routing": parent_document_id,
        "doc": {"cites": cites_prepared},
    }
    return doc_to_update, child_instance


def percolate_document(
    es_doc_class: type[ESDocumentType], document_id: int, instance: ESModelType
) -> None:
    """Percolate a document by preparing it and sending it for alert matching.

    Args:
        es_doc_class: The ES document class used to prepare the document.
        document_id: The ID of the document in DB.
        instance: The model instance to be prepared and percolated.
    """
    doc = es_doc_class().prepare(instance)
    chain(
        send_or_schedule_search_alerts.s(
            SaveESDocumentReturn(
                document_id=str(document_id),
                document_content=doc,
                app_label=f"{instance._meta.app_label}.{instance.__class__.__name__}",
            )
        ),
        percolator_response_processing.s(),
    ).apply_async()


class _CiteCountUpdateDict(TypedDict):
    _id: int | str
    _op_type: Literal["update"]
    _index: str
    _routing: NotRequired[int]
    doc: dict


def build_cite_count_update(
    cluster_ids_to_update: list[int],
) -> list[_CiteCountUpdateDict]:
    """Create update documents for OpinionClusterDocument.citeCount.

    Args:
        cluster_ids_to_update: the cluster ids to update

    Returns:
        the dicts / documents defining the updates
    """
    # Query all clusters to update and retrieve only their sub_opinions
    # with the necessary fields.
    prefetch = Prefetch("sub_opinions", queryset=Opinion.objects.only("pk"))
    clusters_with_sub_opinions = (
        OpinionCluster.objects.filter(pk__in=cluster_ids_to_update)
        .only("pk", "citation_count")
        .prefetch_related(prefetch)
    )

    documents_to_update = []
    _index = OpinionClusterDocument._index._name
    for cluster in clusters_with_sub_opinions:
        if not OpinionClusterDocument.exists(id=cluster.pk):
            # If the OpinionClusterDocument does not exist, it might
            # not be indexed yet. Raise a NotFoundError to retry the
            # task; hopefully, it will be indexed soon.
            raise NotFoundError(
                f"The OpinionCluster {cluster.pk} is not indexed.",
                "",
                {"id": cluster.pk},
            )

        # Build the OpinionCluster dicts for updating the citeCount.
        doc_to_update: _CiteCountUpdateDict = {
            "_id": cluster.pk,
            "doc": {"citeCount": cluster.citation_count},
            "_op_type": "update",
            "_index": _index,
        }
        documents_to_update.append(doc_to_update)

        for opinion in cluster.sub_opinions.all():
            if not OpinionClusterDocument.exists(
                id=ES_CHILD_ID(opinion.pk).OPINION, routing=cluster.pk
            ):
                # If the OpinionDocument does not exist, it might
                # not be indexed yet. Raise a NotFoundError to retry the
                # task; hopefully, it will be indexed soon.
                raise NotFoundError(
                    f"The Opinion {opinion.pk} is not indexed.",
                    "",
                    {"id": opinion.pk},
                )

            # Build the Opinion dicts for updating the citeCount.
            doc_to_update = {
                "_id": ES_CHILD_ID(opinion.pk).OPINION,
                "_routing": cluster.pk,
                "_op_type": "update",
                "_index": _index,
                "doc": {"citeCount": cluster.citation_count},
            }
            documents_to_update.append(doc_to_update)

    return documents_to_update


@app.task(
    bind=True,
    autoretry_for=(
        ConnectionError,
        ConflictError,
        NotFoundError,
        ConnectionTimeout,
    ),
    max_retries=6,
    retry_backoff=2 * 60,
    retry_backoff_max=20 * 60,
    retry_jitter=True,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def index_related_cites_fields(
    self: Task,
    model_name: str,
    child_id: int,
    cluster_ids_to_update: list[int] | None = None,
    percolate_opinion: bool = False,
) -> None:
    """Index 'cites' and 'citeCount' fields in ES documents in a one request.

    Args:
        self: The Celery task instance.
        model_name: The model name that originated the request.
        child_id: The child document ID to update with the cites.
        cluster_ids_to_update: Optional; the cluster IDs where 'citeCount'
            should be updated.
        percolate_opinion: Whether to percolate the related opinion document in
            order to trigger search alerts.
    """
    documents_to_update: list[ESDictDocument]
    cites_doc_to_update: ESDictDocument
    base_doc: ESDictDocument
    citing_doc: ESModelType | None
    child_doc_model: type[Opinion] | type[RECAPDocument]
    es_child_doc_class: type[OpinionDocument] | type[ESRECAPDocument]
    match model_name:
        case OpinionsCited.__name__:
            base_doc = {
                "_op_type": "update",
                "_index": OpinionClusterDocument._index._name,
            }
            # TODO: adjust `cites_doc_to_update` so that the structured type can be conserved.
            documents_to_update = [
                dict(d)
                for d in build_cite_count_update(cluster_ids_to_update or [])
            ]

            # Finally build the Opinion dict for updating the cites.
            child_doc_model = Opinion
            es_child_doc_class = OpinionDocument
            cites_doc_to_update, citing_doc = build_bulk_cites_doc(
                es_child_doc_class, child_id, child_doc_model
            )

        case OpinionsCitedByRECAPDocument.__name__:
            # Build the RECAPDocument dict for updating the cites.
            base_doc = {
                "_op_type": "update",
                "_index": DocketDocument._index._name,
            }
            documents_to_update = []

            child_doc_model = RECAPDocument
            es_child_doc_class = ESRECAPDocument
            cites_doc_to_update, citing_doc = build_bulk_cites_doc(
                es_child_doc_class, child_id, child_doc_model
            )
        case _:
            return

    if cites_doc_to_update and base_doc:
        cites_doc_to_update.update(base_doc)
        documents_to_update.append(cites_doc_to_update)

    if not documents_to_update:
        return

    index_documents_in_bulk(documents_to_update)

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        OpinionClusterDocument._index.refresh()
        DocketDocument._index.refresh()

    if (
        citing_doc
        and es_child_doc_class
        and (
            model_name == OpinionsCitedByRECAPDocument.__name__
            or percolate_opinion
        )
    ):
        # Percolate if it’s the RECAP‐cited‐by document or if percolation is
        # enabled for opinions.
        percolate_document(es_child_doc_class, child_id, citing_doc)


@app.task(
    bind=True,
    max_retries=5,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def remove_parent_and_child_docs_by_query(
    self: Task,
    es_document_name: ESDocumentNameType,
    main_instance_ids: list[int],
    event_table: EventTable | None = None,
) -> None:
    """Remove documents in Elasticsearch by query using the delete_by_query API.

    Args:
        self: The celery task
        es_document_name: The Elasticsearch Document type name to delete.
        main_instance_ids: The main instance IDs to remove.
        event_table: Optional, the EventTable type that triggered the action
    """
    es_document = getattr(es_document_module, es_document_name)
    s = es_document.search()
    # For EventTable.DOCKET and EventTable.DOCKET_ENTRY, main_instance_ids is
    # a list containing a single element, which is the parent ID used to remove
    # its child documents.
    instance_id = main_instance_ids[0]

    match event_table:
        case EventTable.DOCKET if es_document is ESRECAPDocument:
            parent_query = Q("term", _id=instance_id)
            child_query = Q("parent_id", type="recap_document", id=instance_id)
            should_query = Q(
                "bool",
                should=[parent_query, child_query],
                minimum_should_match=1,
            )
            s = s.query(should_query)
            query = s.to_dict()["query"]
            count_query = RECAPDocument.objects.filter(
                docket_entry__docket_id=instance_id
            )
        case EventTable.DOCKET_ENTRY if es_document is ESRECAPDocument:
            child_query = Q("term", docket_entry_id=instance_id)
            s = s.query(child_query)
            query = s.to_dict()["query"]
            count_query = RECAPDocument.objects.filter(
                docket_entry_id=instance_id
            )

        case EventTable.RECAP_DOCUMENT if es_document is ESRECAPDocument:
            ids_to_remove = [
                ES_CHILD_ID(doc_id).RECAP for doc_id in main_instance_ids
            ]
            child_query = Q("terms", _id=ids_to_remove)
            s = s.query(child_query)
            query = s.to_dict()["query"]
            count_query = RECAPDocument.objects.filter(
                pk__in=main_instance_ids
            )

        case _:
            # Abort DeleteByQuery request for a not supported document type.
            return

    client = connections.get_connection(alias="no_retry_connection")
    try:
        client.delete_by_query(
            index=es_document._index._name, body={"query": query}
        )
    except (ConnectionError, NotFoundError) as exc:
        handle_ubq_retries(self, exc, count_query=count_query)

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        es_document._index.refresh()


@app.task(
    bind=True,
    autoretry_for=(ConnectionError, NotFoundError),
    max_retries=5,
    interval_start=5,
    ignore_result=True,
)
def remove_documents_by_query(
    self: Task,
    es_document_name: ESDocumentNameType,
    instance_ids: list[int] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    testing_mode: bool = False,
    requests_per_second: int | None = None,
    max_docs: int = 0,
) -> ObjectApiResponse[Any] | None:
    """Remove documents from ES by query.

    This method deletes documents from a specified ES document type based on a
    combination of criteria such as document IDs, and a date range.

    Args:
        self: The Celery task instance.
        es_document_name: The Elasticsearch Document type name to delete.
        instance_ids: Optional, a list of document IDs to delete. If None,
            deletion is based on the date range.
        start_date: Optional, the start date of the date range for document deletion.
        end_date: Optional, the end date of the date range for document deletion.
        testing_mode: Optional, if True, performs the removal synchronously.
        requests_per_second: Optional, the target number of sub-requests per
            second for a delete by query operation.
        max_docs: Optional, maximum number of documents to process.

    Returns:
        The ES request response, or None for unsupported removal actions.
    """
    optional_params: dict[str, str | int] = {}
    es_document = getattr(es_document_module, es_document_name)
    s = es_document.search()
    match es_document_name:
        case "DocketDocument" if instance_ids:
            # Remove non-recap dockets.
            remove_query = Q("terms", _id=instance_ids)
            s = s.query(remove_query)
            query = s.to_dict()["query"]
        case "OpinionDocument" if start_date and end_date:
            # Remove OpinionDocument by a timestamp range date query.
            date_range_query = build_daterange_query(
                "timestamp", end_date, start_date
            )
            child_query_opinion = Q("match", cluster_child="opinion")
            remove_query = Q(
                "bool", must=[date_range_query[0], child_query_opinion]
            )
            s = s.query(remove_query)
            query = s.to_dict()["query"]
            if not testing_mode:
                # Execute the task asynchronously.
                optional_params.update({"wait_for_completion": "false"})
            if max_docs:
                optional_params.update({"max_docs": max_docs})
            if requests_per_second:
                optional_params.update(
                    {"requests_per_second": requests_per_second}
                )
        case _:
            # Abort DeleteByQuery request for a not supported document type.
            return None

    if not testing_mode:
        # Ignore ConflictErrors, by proceeding with the deletion.
        optional_params.update({"conflicts": "proceed"})

    client = connections.get_connection(alias="no_retry_connection")
    response = client.delete_by_query(
        index=es_document._index._name,
        body={"query": query},
        params=optional_params,
    )
    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        es_document._index.refresh()

    return response


def request_embeddings_for_batch(batch: dict, service_name: str) -> list[dict]:
    """Get embeddings from the specified Inception batch microservice.

    param batch: A list of dictionaries, where each dictionary represents an
    opinion document with the following keys:
        "id": The Opinion ID.
        "text": The content of the opinion.
    param service_name: The name of the Inception microservice to use, e.g.,
        "inception-batch" or "inception-cpu-batch".

    Returns:
        A list of dictionaries, each containing the embeddings for the
        corresponding opinion document as returned  by the inception microservice.
    """
    data = json.dumps(batch)
    response = asyncio.run(
        microservice(
            service=service_name,
            method="POST",
            data=data,
        )
    )
    return response.json()


def inception_batch_request(batch: dict) -> list[dict]:
    """Get embeddings from the GPU version of the inception microservice."""
    return request_embeddings_for_batch(batch, "inception-batch")


def inception_cpu_batch_request(batch: dict) -> list[dict]:
    """Get embeddings from the CPU version of the inception microservice."""
    return request_embeddings_for_batch(batch, "inception-cpu-batch")


def embeddings_cache_key():
    """Get the prefix of embeddings cache keys."""
    return "embeddings:"


def get_embeddings_cache_key(batch_uuid: str, batch_range: str) -> str:
    """Get the cache key for an embeddings batch's range."""
    return f"{embeddings_cache_key()}{batch_uuid}-{batch_range}"


@app.task(
    bind=True,
    autoretry_for=(
        NetworkError,
        TimeoutException,
        RemoteProtocolError,
        HTTPStatusError,
        ReadError,
        botocore_exception.HTTPClientError,
        botocore_exception.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
)
def compute_single_opinion_embeddings(self, pk: int) -> bool:
    """Celery task to compute and store text embeddings for a single opinion.

    This task fetches the opinion record, extracts its best available text,
    and sends it to the `inception-text` microservice to generate embeddings.
    If embeddings are successfully computed, they are saved to S3.

    Automatically retries up to 5 times with exponential backoff (10s base)
    in case of network or protocol-related errors.

    Args:
        self: The Celery task.
        pk: The primary key of the opinion to process.

    Returns:
        True if embeddings were saved. False if the opinion is missing, too
        short, or the microservice call failed.
    """
    opinion = Opinion.objects.filter(id=pk).with_best_text().first()
    if not opinion or opinion.token_count < settings.MIN_OPINION_SIZE:
        return False

    embeddings = asyncio.run(
        microservice(
            service="inception-text",
            data=opinion.clean_text,
        )
    )
    # Exit early if the microservice call failed
    if not embeddings.is_success:
        if not isinstance(embeddings, list):
            log_invalid_embedding_errors(embeddings)
        return False

    # Save embeddings to S3.
    storage = S3IntelligentTieringStorage()
    file_contents = json.dumps(
        {"id": pk, "embeddings": embeddings.json()["embeddings"]}
    )
    file_path = str(
        PurePosixPath(
            "embeddings",
            "opinions",
            settings.NLP_EMBEDDING_MODEL,
            f"{pk}.json",
        )
    )
    storage.save(file_path, ContentFile(file_contents))
    return True


@app.task(
    bind=True,
    autoretry_for=(
        botocore_exception.HTTPClientError,
        botocore_exception.ConnectionError,
        ConnectionError,
        ConflictError,
        ConnectionTimeout,
    ),
    max_retries=5,
    retry_backoff=10,
    queue=settings.CELERY_ETL_TASK_QUEUE,
    ignore_result=True,
)
def index_single_opinion_embeddings(
    self: Task, embeddings_computed: bool | None, pk: int
) -> None:
    """Add an opinion's stored embeddings to its OpinionDocument in ES.

    Reads the embeddings that `compute_single_opinion_embeddings` saved to S3
    and sends a partial update with only the `embeddings` field, so the
    opinion's text is not reindexed. If the OpinionDocument is missing, it is
    indexed from the DB first. Opinion versions are skipped. Meant to run
    right after that task in a chain, which passes its result as
    `embeddings_computed`; see `queue_opinion_embeddings`.

    Args:
        self: The Celery task.
        embeddings_computed: Whether the previous task saved embeddings. If
            False, nothing is indexed. None means unknown (the task ran on
            the previous release): index the file if there is one.
        pk: The primary key of the opinion.
    """
    # None only happens during the deploy window of #8680: the previous
    # release's compute task returns nothing, even when it saved embeddings,
    # so check S3 anyway. Once that release's tasks are gone, this can go
    # back to `if not embeddings_computed` and the parameter to `bool`.
    if embeddings_computed is False:
        return
    embeddings = download_embedding(AWSMediaStorage(), pk)
    if not embeddings:
        if embeddings_computed:
            logger.error(
                "Expected embeddings for OpinionDocument %s, but none found",
                pk,
            )
        return
    opinion = Opinion.objects.filter(pk=pk).first()
    if not opinion or opinion.main_version_id:
        # Removed from the DB, or a version, which isn't indexed in ES.
        return
    # The partial update below fails on a missing document, so index it from
    # the DB if needed, as update_es_document used to do for embeddings.
    get_doc_from_es(OpinionDocument, opinion)
    # The file is stored under the opinion's pk, so use that rather than the
    # "id" inside it.
    update_opinion_documents_embeddings(
        [{"id": pk, "embeddings": embeddings["embeddings"]}]
    )


def queue_opinion_embeddings(
    opinion_pk: int, queue: str | None = None
) -> None:
    """Compute an opinion's embeddings and add them to its ES document.

    Does nothing unless `settings.ENABLE_EMBEDDING_COMPUTATION` is on. The
    tasks are queued once the current transaction commits, so call it when
    the opinion's text is final, e.g. after citation finding.

    Args:
        opinion_pk: The primary key of the opinion.
        queue: The Celery queue for the embeddings computation. If None, the
            default task routing is used. Bulk jobs should pass their own
            queue so the embeddings microservice calls don't flood the default
            queue. The ES update always runs in the ETL queue, like other ES
            updates.
    """
    if not settings.ENABLE_EMBEDDING_COMPUTATION:
        return
    compute = compute_single_opinion_embeddings.si(opinion_pk)
    if queue:
        compute = compute.set(queue=queue)
    c = chain(compute, index_single_opinion_embeddings.s(opinion_pk))
    transaction.on_commit(partial(c.apply_async))


@app.task(
    bind=True,
    autoretry_for=(
        NetworkError,
        TimeoutException,
        RemoteProtocolError,
        HTTPStatusError,
        ReadError,
    ),
    max_retries=5,
    retry_backoff=10,
)
def create_opinion_text_embeddings(
    self, batch: list[int], database: str, device: str = "cpu"
) -> str | None:
    """Get embeddings for Opinion texts from inception.

    Args:
        self: The Celery task.
        batch: A list of Opinion IDs representing the batch to process.
        database: The database to be used during processing.
        device: The device to run the embedding generation on (e.g., 'cpu'
            or 'gpu'). Defaults to 'cpu'.

    Returns:
        The cache key used to temporarily store embeddings.
    """
    opinions = (
        Opinion.objects.filter(id__in=batch).with_best_text().using(database)
    )
    opinions_to_vectorize = [
        {"id": opinion.pk, "text": opinion.clean_text} for opinion in opinions
    ]
    if not opinions_to_vectorize:
        self.request.chain = None
        return None

    batch_range = f"{batch[0]}_{batch[-1]}"
    batch_request = {"documents": opinions_to_vectorize}
    inception_service = (
        inception_batch_request
        if device == "gpu"
        else inception_cpu_batch_request
    )
    embeddings = inception_service(batch_request)
    # Use a UUID to guarantee the uniqueness of this batch of stored embeddings
    batch_uuid = str(uuid.uuid4().hex)
    cache_key = get_embeddings_cache_key(batch_uuid, batch_range)
    cache.set(cache_key, embeddings, 60 * 30)
    return cache_key


@app.task(
    bind=True,
    autoretry_for=(
        botocore_exception.HTTPClientError,
        botocore_exception.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
)
def save_embeddings(
    self,
    cache_key: str,
    directory: str = "opinions",
) -> None:
    """Save embeddings to S3.

    The embeddings list is the response from a batch request to the
    inception microservice, which has the following structure:

    [
        {
            'id': 1,
            'embeddings': [
                {
                    'chunk_number': 1,
                    'chunk': 'search_document: First test document',
                    'embedding': [-0.01209942298567295...]
                },
                {
                    'chunk_number': 2,
                    'chunk': 'search_document: First test document',
                    'embedding': [-1.01200886298552476...]
                },
            ]
        },
        {
            'id': 2,
            'embeddings': [
                {
                    'chunk_number': 1,
                    'chunk': 'search_document: Second test document',
                    'embedding': [0.07617326825857162...]
                },
            ]
        },
    ]

    Each object uploaded to S3 is a JSON file containing one of the items
    in the previous list.

    For example, if uploading a batch of opinion embeddings, each file will
    be stored embeddings/opinions/freelawproject/modernbert-embed-base_finetune_512/{opinion_id}.json

    Args:
        self: The Celery task.
        cache_key: The cache key used to temporarily store the embeddings.
        directory: The directory where the embeddings will be stored.
    """
    embeddings = cache.get(cache_key, None)
    if embeddings is None:
        batch_range = cache_key.rsplit("-", 1)[-1]
        logger.error(
            "Embeddings for the opinion range %s are missing from Redis",
            batch_range,
        )
        return

    if not isinstance(embeddings, list):
        log_invalid_embedding_errors(embeddings)
        return

    storage = S3IntelligentTieringStorage()
    for embedding_record in embeddings:
        record_id = embedding_record["id"]
        file_contents = json.dumps(embedding_record)
        file_path = str(
            PurePosixPath(
                "embeddings",
                directory,
                settings.NLP_EMBEDDING_MODEL,
                f"{record_id}.json",
            )
        )
        storage.save(file_path, ContentFile(file_contents))

    # Delete the cache key after the saving process is complete.
    cache.delete(cache_key)


def download_embedding(
    storage: AWSMediaStorage, pk: int, directory: str = "opinions"
) -> dict | None:
    """Download a single embedding from S3.

    Args:
        storage: Storage backend instance.
        pk: The record ID.
        directory: Directory where the embedding is stored.

    Returns:
        The embedding data as a dict, or None if not found.
    """
    file_path = str(
        PurePosixPath(
            "embeddings",
            directory,
            settings.NLP_EMBEDDING_MODEL,
            f"{pk}.json",
        )
    )
    logger.info("Attempting to retrieve embedding from: %s", file_path)
    try:
        with storage.open(file_path, "rb") as f:
            file_contents = f.read().decode("utf-8")
        return json.loads(file_contents)
    except FileNotFoundError:
        logger.error("Embeddings for opinion ID:%s doesn't exist.", pk)
        return None


@app.task(
    bind=True,
    autoretry_for=(
        botocore_exception.HTTPClientError,
        botocore_exception.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
    ignore_result=True,
)
def retrieve_embeddings(
    self,
    opinion_ids: list[int],
    directory: str = "opinions",
) -> list[dict] | None:
    """Download opinion embeddings from S3 for the given opinion IDs.

    Args:
        self: The Celery task instance.
        opinion_ids: A list of opinion IDs for which to retrieve embeddings.
        directory: The directory where the embeddings are stored.

    Returns:
        A list of dictionaries containing the embeddings.
    """
    storage = AWSMediaStorage()
    embeddings: list[dict] = []
    # Download embeddings concurrently.
    with concurrent.futures.ThreadPoolExecutor() as executor:
        futures = [
            executor.submit(download_embedding, storage, opinion_id, directory)
            for opinion_id in opinion_ids
        ]
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            if result:
                embeddings.append(result)
    return embeddings


@app.task(
    bind=True,
    autoretry_for=(ConnectionError, ConflictError, ConnectionTimeout),
    max_retries=5,
    retry_backoff=1 * 60,
    retry_backoff_max=10 * 60,
    retry_jitter=True,
    ignore_result=True,
)
def index_embeddings(
    self: Task,
    embeddings: list[dict],
) -> None:
    """Update opinion documents in bulk with embeddings.

    Args:
        self: The Celery task instance.
        embeddings: A list of dictionaries, each containing the opinion ID
            and its corresponding embeddings to update.

    Returns:
        None if there are no documents to update.
    """
    update_opinion_documents_embeddings(embeddings)


def update_opinion_documents_embeddings(embeddings: list[dict]) -> None:
    """Update the `embeddings` field of opinion documents in ES, in bulk.

    Only `embeddings` and `timestamp` are sent, so the rest of each document
    is left as it is. Opinions that are no longer in the DB, or that are
    versions of another opinion, are skipped.

    Args:
        embeddings: A list of dicts, each with the opinion "id" and its
            "embeddings".
    """
    base_doc = {
        "_op_type": "update",
        "_index": OpinionClusterDocument._index._name,
    }
    documents_to_update = []
    for embeddings_item in embeddings:
        opinion_id = embeddings_item["id"]
        opinion_instance = (
            Opinion.objects.filter(id=opinion_id)
            .only("pk", "cluster", "main_version")
            .first()
        )
        if not opinion_instance or opinion_instance.main_version:
            # The opinion has been removed from the DB or has a main version
            continue

        doc_to_update = {
            "_id": ES_CHILD_ID(opinion_id).OPINION,
            "_routing": opinion_instance.cluster_id,
            "doc": {
                "embeddings": embeddings_item["embeddings"],
                "timestamp": datetime.now(UTC),
            },
        }
        doc_to_update.update(base_doc)
        documents_to_update.append(doc_to_update)

    if not documents_to_update:
        return

    index_documents_in_bulk(documents_to_update)

    if settings.ELASTICSEARCH_DSL_AUTO_REFRESH:
        # Set auto-refresh, used for testing.
        OpinionClusterDocument._index.refresh()


@app.task(
    bind=True,
    max_retries=5,
    retry_backoff=True,
    autoretry_for=(
        RateLimitError,
        APIConnectionError,
        OpenAIApiConflictError,
        InternalServerError,
        OpenAIApiError,
    ),
    retry_kwargs={"max_retries": 5},
)
def clean_docket_number_by_court(
    self: Task,
    court_batch: list[dict[int, str]],
    court_mapping: str,
    start_timestamp: datetime,
    r: Redis | None = None,
) -> None:
    """Cleans docket numbers for the respective court_mapping using cascading model passes.

    The cleaning process involves:
    1. Running two mini models to find consensus on cleaned docket numbers.
    2. For non-consensus results, running two full models for further comparison.
    3. For remaining ties, using a tie-breaker model to finalize the cleaned docket numbers.
    4. Updating the docket numbers in the database with the cleaned results.

    Args:
        self: The bound Celery task.
        court_batch: A batch of court records with docket IDs and numbers.
        court_mapping: Identifier for the court mapping used in model prompts.
        start_timestamp: Timestamp marking the start of the daemon job.
        r: A Redis connection. Defaults to the cache connection.
    """
    if r is None:
        r = get_redis_interface("CACHE")
    # First pass with two mini models to find consensus
    next_model_batches = call_models_and_compare_results(
        court_batch=court_batch,
        court_mapping=court_mapping,
        model_one="openai/gpt-4o-mini",
        model_two="openai/gpt-4.1-mini",
        start_timestamp=start_timestamp,
        r=r,
    )
    # Next pass with two full models for non-consensus
    if not next_model_batches:
        return
    tie_breaker_batches = call_models_and_compare_results(
        court_batch=next_model_batches,
        court_mapping=court_mapping,
        model_one="openai/gpt-4o",
        model_two="openai/gpt-4.1",
        start_timestamp=start_timestamp,
        r=r,
    )
    # Third pass with tie-breaker model
    if not tie_breaker_batches:
        return
    tie_breaker_results = process_llm_batches(
        llm_batches=tie_breaker_batches,
        system_prompt=tie_breaker_prompts.get(court_mapping, ""),
        model_id="openai/gpt-4o",
        retry=0,
        max_retries=settings.DOCKET_NUMBER_CLEANING_LLM_MAX_RETRIES,
        batch_size=settings.DOCKET_NUMBER_CLEANING_LLM_BATCH_SIZE,
        all_cleaned=dict(),
    )
    for (
        docket_id,
        docket_number,
    ) in tie_breaker_results.items():
        update_docket_number(docket_id, docket_number, start_timestamp, r)
