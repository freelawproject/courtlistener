"""Helpers for percolating documents against search alerts and enforcing alert limits."""

import copy
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum, auto
from typing import Any, cast
from urllib.parse import parse_qs

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.http import QueryDict
from elasticsearch import Elasticsearch
from elasticsearch.dsl import MultiSearch, Q, Search, connections
from elasticsearch.dsl.query import Query
from elasticsearch.dsl.response import Hit, Response
from elasticsearch.exceptions import ApiError, RequestError, TransportError
from redis import Redis

from cl.alerts.constants import RECAP_ALERT_QUOTAS
from cl.alerts.models import (
    SCHEDULED_ALERT_HIT_STATUS,
    Alert,
    DocketAlert,
    ScheduledAlertHit,
)
from cl.api.models import ThrottleType
from cl.api.utils import has_throttle_override
from cl.lib.command_utils import logger
from cl.lib.elasticsearch_utils import (
    add_es_highlighting,
    add_fields_boosting,
    build_fulltext_query,
    build_has_child_filters,
    build_highlights_dict,
    build_join_es_filters,
    do_es_alert_estimation_query,
    merge_highlights_into_result,
)
from cl.lib.string_utils import trunc
from cl.lib.types import CleanData
from cl.recap.constants import bankruptcy_data_fields
from cl.search.constants import (
    ALERTS_HL_TAG,
    SEARCH_OPINION_CHILD_HL_FIELDS,
    SEARCH_OPINION_HL_FIELDS,
    SEARCH_OPINION_QUERY_FIELDS,
    SEARCH_RECAP_CHILD_HL_FIELDS,
    SEARCH_RECAP_CHILD_QUERY_FIELDS,
    SEARCH_RECAP_HL_FIELDS,
    opinion_boosts_es,
    recap_boosts_es,
)
from cl.search.documents import (
    AudioDocument,
    AudioPercolator,
    DocketDocument,
    DocketDocumentPlain,
    ESOpinionDocumentPlain,
    ESRECAPBaseDocument,
    ESRECAPDocumentPlain,
    OpinionClusterDocument,
    OpinionPercolator,
    RECAPPercolator,
)
from cl.search.exception import (
    BadProximityQuery,
    DisallowedWildcardPattern,
    ElasticBadRequestError,
    ElasticServerError,
    InputTooLongError,
    InvalidRelativeDateSyntax,
    UnbalancedParenthesesQuery,
    UnbalancedQuotesQuery,
)
from cl.search.forms import SearchForm
from cl.search.models import SEARCH_TYPES, Docket
from cl.search.types import (
    ESDictDocument,
    ESDocumentType,
    PercolatorResponses,
    SearchAlertHitType,
)

COMMON_QUERY_PARAMS = {"type", "order_by", "semantic", "highlight"}


@dataclass
class DocketAlertReportObject:
    """A docket alert and the docket it is on."""

    da_alert: DocketAlert
    docket: Docket


@dataclass
class TaskCompletionStatus:
    """Progress of an Elasticsearch task."""

    completed: bool = False
    created: int = 0
    total: int = 0
    start_time_millis: int | None = None


class OldAlertReport:
    """A user's docket alerts on terminated dockets, split into old, very old, and disabled alerts."""

    def __init__(self):
        """Start with no alerts in any group."""
        self.old_alerts = []
        self.very_old_alerts = []
        self.disabled_alerts = []

    @property
    def old_dockets(self):
        """The dockets of the old alerts."""
        return [obj.docket for obj in self.old_alerts]

    @property
    def very_old_dockets(self):
        """The dockets of the very old alerts."""
        return [obj.docket for obj in self.very_old_alerts]

    @property
    def disabled_dockets(self):
        """The dockets of the disabled alerts."""
        return [obj.docket for obj in self.disabled_alerts]

    def total_count(self):
        """Count the alerts across all groups."""
        return (
            len(self.old_alerts)
            + len(self.very_old_alerts)
            + len(self.disabled_alerts)
        )


class InvalidDateError(Exception):
    """Raised when a date is invalid."""


def create_percolator_search_query(
    index_name: str,
    final_query: Query | None,
    search_after: int | None = None,
):
    """Create an Elasticsearch search query with pagination.

    Args:
        index_name: The name of the Elasticsearch index to search.
        final_query: Elasticsearch DSL Query object, or None.
        search_after: An optional parameter for search_after pagination.

    Returns:
        An Elasticsearch search object with the specified query and pagination settings.
    """
    s = Search(index=index_name)
    s = s.query(final_query)
    s = s.source(includes=["id"])
    s = s.sort("id")
    s = s[: settings.ELASTICSEARCH_PAGINATION_BATCH_SIZE]
    if search_after:
        s = s.extra(search_after=search_after)
    return s


def get_percolator_es_client() -> Elasticsearch:
    """Return the default Elasticsearch client with the percolator timeout.

    Search alert requests use PERCOLATOR_REQUEST_TIMEOUT instead of the much
    longer ELASTICSEARCH_TIMEOUT, so a slow cluster raises ConnectionTimeout,
    which the alert tasks retry with backoff, instead of holding a worker.
    """
    return connections.get_connection().options(
        request_timeout=settings.PERCOLATOR_REQUEST_TIMEOUT
    )


type _DocumentsToPercolate = tuple[
    ESDictDocument, ESDictDocument | None, ESDictDocument | None
]


def percolate_es_document(
    document_id: str,
    percolator_index: str,
    document_index: str | None = None,
    documents_to_percolate: _DocumentsToPercolate | None = None,
    app_label: str | None = None,
    main_search_after: int | None = None,
    rd_search_after: int | None = None,
    d_search_after: int | None = None,
) -> PercolatorResponses:
    """Percolate a document against a defined Elasticsearch Percolator query.

    Args:
        document_id: The document ID in ES index to be percolated.
        percolator_index: The ES percolator index name.
        document_index: The ES document index where the document lives.
        documents_to_percolate: A three-tuple containing the documents to
            percolate: the full document, the document with only child fields,
            and the document with only parent fields.
        app_label: The app label and model that belongs to the document
            being percolated.
        main_search_after: Optional the ES main percolator query
            search_after param  for deep pagination.
        rd_search_after: Optional the ES RECAPDocument percolator query
            search_after param  for deep pagination.
        d_search_after: Optional the ES Docket document percolator query
            search_after param  for deep pagination.

    Returns:
        A PercolatorResponses dataclass containing the main percolator
        response, the RECAPDocument percolator response (if applicable), and the
        Docket percolator response (if applicable).
    """
    percolate_query_child = percolate_query_parent = None
    if document_index:
        # If document_index is provided, use it along with the document_id to refer
        # to the document to percolate.
        percolate_query = Q(
            "percolate",
            field="percolator_query",
            index=document_index,
            id=document_id,
        )
    elif documents_to_percolate:
        main_document_content_plain, child_document, parent_document = (
            documents_to_percolate
        )
        # Otherwise, use the document_dict to perform the percolation query.
        percolate_query = Q(
            "percolate",
            field="percolator_query",
            document=main_document_content_plain,
        )
        percolate_query_child = (
            Q(
                "percolate",
                field="percolator_query",
                document=child_document,
            )
            if child_document
            else None
        )
        percolate_query_parent = (
            Q(
                "percolate",
                field="percolator_query",
                document=parent_document,
            )
            if parent_document
            else None
        )
    else:
        raise NotImplementedError(
            "A document_index or documents_to_percolate must be provided to "
            "build the percolator query."
        )

    exclude_rate_off = Q("term", rate=Alert.OFF)
    final_query = Q(
        "bool",
        must=[percolate_query],
        must_not=[exclude_rate_off],
    )
    s_rd = s_d = None
    s = create_percolator_search_query(
        percolator_index, final_query, search_after=main_search_after
    )
    match app_label:
        case "search.RECAPDocument" | "search.SCOTUSDocument":
            child_highlight_options, _ = build_highlights_dict(
                SEARCH_RECAP_CHILD_HL_FIELDS, ALERTS_HL_TAG
            )
            parent_highlight_options, _ = build_highlights_dict(
                SEARCH_RECAP_HL_FIELDS, ALERTS_HL_TAG
            )
            child_highlight_options["fields"].update(
                parent_highlight_options["fields"]
            )
            extra_options = {"highlight": child_highlight_options}
            s = s.extra(**extra_options)

            if (main_search_after is None) == (rd_search_after is None):
                s_rd = create_percolator_search_query(
                    percolator_index,
                    percolate_query_child,
                    search_after=rd_search_after,
                )
            if (main_search_after is None) == (d_search_after is None):
                s_d = create_percolator_search_query(
                    percolator_index,
                    percolate_query_parent,
                    search_after=d_search_after,
                )
        case "search.Docket":
            s = add_es_highlighting(
                s, {"type": SEARCH_TYPES.RECAP}, alerts=True
            )
        case "audio.Audio":
            s = add_es_highlighting(
                s, {"type": SEARCH_TYPES.ORAL_ARGUMENT}, alerts=True
            )
        case "search.Opinion":
            child_highlight_options, _ = build_highlights_dict(
                SEARCH_OPINION_CHILD_HL_FIELDS, ALERTS_HL_TAG
            )
            parent_highlight_options, _ = build_highlights_dict(
                SEARCH_OPINION_HL_FIELDS, ALERTS_HL_TAG
            )
            child_highlight_options["fields"].update(
                parent_highlight_options["fields"]
            )
            extra_options = {"highlight": child_highlight_options}
            s = s.extra(**extra_options)
        case _:
            raise NotImplementedError(
                "Percolator search alerts not supported for %s", app_label
            )

    s = s.source(excludes=["percolator_query"])

    # Perform the main percolator query, the RECAP query, and the Docket
    # percolator query in a single request.
    multi_search = MultiSearch(using=get_percolator_es_client())
    multi_search = multi_search.add(s)
    if s_rd:
        multi_search = multi_search.add(s_rd)
    if s_d:
        multi_search = multi_search.add(s_d)
    responses = multi_search.execute()

    rd_response = d_response = None
    main_response = responses[0]
    if s_rd:
        rd_response = responses[1]
    if s_d:
        d_response = responses[2]
    return PercolatorResponses(
        main_response=main_response,
        rd_response=rd_response,
        d_response=d_response,
    )


def fetch_all_search_alerts_results(
    initial_responses: PercolatorResponses, *args
) -> tuple[list[Hit], list[Hit], list[Hit]]:
    """Fetches all search alerts results based on a given percolator query and the initial responses. It retrieves all the search results that exceed the initial batch size by iteratively calling percolate_es_document method with the necessary pagination parameters.

    Args:
        initial_responses: A PercolatorResponses dataclass containing the
            initial ES Percolator Responses.
        args: Additional arguments to pass to the percolate_es_document method.

    Returns:
        A three-tuple containing the main percolator results, the
        RECAPDocument percolator results (if applicable), and the Docket
        percolator results (if applicable).
    """

    def get_search_after(response: Response | None) -> Any:
        # TODO: Response.hits is annotated upstream as a plain list, but at runtime
        # it is an AttrList that also exposes the raw `hits` payload.
        if response and cast(Any, response.hits).hits:
            return response.hits[-1].meta.sort
        return None

    all_main_alert_hits = []
    all_rd_alert_hits = []
    all_d_alert_hits = []

    main_response = initial_responses.main_response
    all_main_alert_hits.extend(main_response.hits)
    main_total_hits = main_response.hits.total.value
    main_alerts_returned = len(main_response.hits.hits)
    rd_response = d_response = None
    if initial_responses.rd_response:
        rd_response = initial_responses.rd_response
        all_rd_alert_hits.extend(rd_response.hits)
    if initial_responses.d_response:
        d_response = initial_responses.d_response
        all_d_alert_hits.extend(d_response.hits)

    if main_total_hits <= settings.ELASTICSEARCH_PAGINATION_BATCH_SIZE:
        return all_main_alert_hits, all_rd_alert_hits, all_d_alert_hits

    alerts_retrieved = main_alerts_returned
    main_search_after = get_search_after(main_response)
    rd_search_after = get_search_after(rd_response)
    d_search_after = get_search_after(d_response)
    while True:
        search_after_params = {
            "main_search_after": main_search_after,
            "rd_search_after": rd_search_after,
            "d_search_after": d_search_after,
        }
        responses = percolate_es_document(*args, **search_after_params)
        if not responses.main_response:
            break

        all_main_alert_hits.extend(responses.main_response.hits)
        main_alerts_returned = len(responses.main_response.hits.hits)
        alerts_retrieved += main_alerts_returned

        if responses.rd_response:
            all_rd_alert_hits.extend(responses.rd_response.hits)
        if responses.d_response:
            all_d_alert_hits.extend(responses.d_response.hits)
        # Check if all results have been retrieved. If so break the loop
        # Otherwise, increase search_after.
        if alerts_retrieved >= main_total_hits or main_alerts_returned == 0:
            break
        main_search_after = get_search_after(responses.main_response)
        rd_search_after = get_search_after(responses.rd_response)
        d_search_after = get_search_after(responses.d_response)

    return all_main_alert_hits, all_rd_alert_hits, all_d_alert_hits


def add_cutoff_timestamp_filter(
    query: str, cut_off_date: date | datetime | None
) -> str:
    """Append a timestamp range filter to an existing Elasticsearch query.

    Args:
        query: The original query string.
        cut_off_date: The lower bound datetime for the timestamp filter.

    Returns:
        The query string with the appended timestamp range filter.
    """
    if not cut_off_date:
        return query

    iso_datetime = (
        cut_off_date.strftime("%Y-%m-%dT%H:%M:%S")
        if isinstance(cut_off_date, datetime)
        else cut_off_date.strftime("%Y-%m-%d")
    )
    base_filter = f"timestamp:[{iso_datetime} TO *]"
    return f"({query}) AND {base_filter}" if query else base_filter


def override_alert_query(
    alert: Alert, cut_off_date: date | None = None
) -> QueryDict:
    """Override the query parameters for a given alert based on its type and an optional cut-off date.

    Args:
        alert: The Alert object for which the query will be overridden.
        cut_off_date: An optional date used to set a threshold in the query.

    Returns:
        A QueryDict object containing the modified query parameters.
    """
    qd = QueryDict(alert.query.encode(), mutable=True)
    qd["q"] = add_cutoff_timestamp_filter(qd.get("q", ""), cut_off_date)
    return qd


def scheduled_alert_hits_limit_reached(
    alert_pk: int,
    user_pk: int,
    content_type: ContentType | None = None,
    object_id: int | None = None,
    child_document: bool = False,
) -> bool:
    """Check if the alert hits limit has been reached for a specific alert-user combination.

    For child documents (RECAPDocument, Opinion), two limits are checked:
        1. Per-parent limit: caps child hits per parent object.
        2. Global alert limit: caps distinct parent objects per alert.
    If either limit is reached, returns True.

    Args:
        alert_pk: The alert_id.
        user_pk: The user_id.
        content_type: The related content_type.
        object_id: The related object_id.
        child_document: True if the document to schedule is a child document.

    Returns:
        True if the limit has been reached, otherwise False.
    """
    base_filter = ScheduledAlertHit.objects.filter(
        alert_id=alert_pk,
        user_id=user_pk,
        hit_status=SCHEDULED_ALERT_HIT_STATUS.SCHEDULED,
    )

    # Child-specific per-parent limit
    if child_document and content_type:
        child_hits_count = base_filter.filter(object_id=object_id).count()
        if child_hits_count > 0:
            # Parent case already scheduled. Only enforce per-parent
            # child limit.
            is_opinion_hit = content_type.model == "opinion"
            child_hits_limit = (
                settings.OPINION_HITS_PER_RESULT
                if is_opinion_hit
                else settings.RECAP_CHILD_HITS_PER_RESULT
            ) + 1
            if child_hits_count >= child_hits_limit:
                log_fn = logger.error if is_opinion_hit else logger.info
                log_fn(
                    "Skipping child hit for Alert ID: %s and object_id %s, there "
                    "are %s child hits stored for this alert-instance.",
                    alert_pk,
                    object_id,
                    child_hits_count,
                )
                return True
            # Child limit not reached, allow this hit.
            return False

    # Global alert limit
    global_hits_count = (
        base_filter.only("object_id").distinct("object_id").count()
    )
    if global_hits_count >= settings.SCHEDULED_ALERT_HITS_LIMIT:
        logger.info(
            "Skipping hit for Alert ID: %s, there are %s distinct hits stored "
            "for this alert.",
            alert_pk,
            global_hits_count,
        )
        return True

    return False


def get_alerts_set_prefix() -> str:
    """Simple tool for getting the prefix for the alert hits set.

    Useful for avoiding test collisions.
    """
    return "alert_hits"


def make_alert_set_key(alert_id: int, document_type: str) -> str:
    """Generate a Redis key for storing alert hits.

    Args:
        alert_id: The ID of the alert.
        document_type: The type of document associated with the alert.

    Returns:
        A Redis key string in the format "alert_hits:{alert_id}.{document_type}".
    """
    return f"{get_alerts_set_prefix()}:{alert_id}.{document_type}"


def add_document_hit_to_alert_set(
    r: Redis, alert_id: int, document_type: str, document_id: int | str
) -> None:
    """Add a document ID to the Redis SET associated with an alert ID.

    Args:
        r: Redis client instance.
        alert_id: The alert identifier.
        document_type: The type of document associated with the alert.
        document_id: The document identifier to add: a pk, or a uid like
            "scotus_123" for documents whose pk could collide with RECAP pks.
    """
    alert_key = make_alert_set_key(alert_id, document_type)
    r.sadd(alert_key, document_id)


def remove_alert_hits_set(r: Redis, alert_id: int) -> None:
    """Remove every Redis SET storing document hits for a given alert ID.

    A separate SET is created per document type (e.g. "alert_hits:5.d",
    "alert_hits:5.r"). When an Alert is deleted these sets are no longer used
    and would otherwise leak Redis memory, so we scan and delete all of them.

    Args:
        r: Redis client instance.
        alert_id: The alert identifier.
    """
    match_pattern = f"{get_alerts_set_prefix()}:{alert_id}.*"
    keys = list(r.scan_iter(match=match_pattern))
    if keys:
        r.delete(*keys)


def has_document_alert_hit_been_triggered(
    r: Redis, alert_id: int, document_type: str, document_id: int | str
) -> bool:
    """Check if a document ID is a member of the Redis SET associated with an alert ID.

    Args:
        r: Redis client instance.
        alert_id: The alert identifier.
        document_type: The type of document associated with the alert.
        document_id: The document identifier to check: a pk, or a uid like
            "scotus_123" for documents whose pk could collide with RECAP pks.

    Returns:
        True if the docket ID is a member of the set, False otherwise.
    """
    alert_key = make_alert_set_key(alert_id, document_type)
    return r.sismember(alert_key, document_id)


def build_plain_percolator_query(cd: CleanData) -> Query | None:
    """Build a plain query based on the provided clean data for its use in the Percolator.

    Args:
        cd: The query CleanedData.

    Returns:
        An ES Query object representing the built query, or None for search
        types the Percolator does not support.
    """
    match cd["type"]:
        case (
            SEARCH_TYPES.RECAP
            | SEARCH_TYPES.DOCKETS
            | SEARCH_TYPES.RECAP_DOCUMENT
            | SEARCH_TYPES.OPINION
        ):
            if cd["type"] == SEARCH_TYPES.OPINION:
                text_fields = SEARCH_OPINION_QUERY_FIELDS.copy()
                text_fields.extend(
                    add_fields_boosting(
                        cd,
                        list(opinion_boosts_es.keys()),
                    )
                )
            else:
                text_fields = SEARCH_RECAP_CHILD_QUERY_FIELDS.copy()
                text_fields.extend(
                    add_fields_boosting(
                        cd,
                        list(recap_boosts_es.keys()),
                    )
                )
            child_filters = build_has_child_filters(cd)
            parent_filters = build_join_es_filters(cd)
            parent_filters.extend(child_filters)

            string_query = build_fulltext_query(
                text_fields, cd.get("q", ""), only_queries=True
            )

            match parent_filters, string_query:
                case [[], []]:
                    raise NotImplementedError(
                        "Indexing match-all queries is not supported."
                    )
                case [[], _]:
                    return Q(
                        "bool",
                        should=string_query,
                        minimum_should_match=1,
                    )
                case [_, []]:
                    return Q(
                        "bool",
                        filter=parent_filters,
                    )
                case [_, _]:
                    return Q(
                        "bool",
                        filter=parent_filters,
                        should=string_query,
                        minimum_should_match=1,
                    )

    return None


def transform_percolator_child_document(
    es_document: ESDictDocument, hit_meta: dict[str, Any]
) -> None:
    """Transform the given ES document by adding a child document with highlights.

    Args:
        es_document: The ES document to be transformed.
        hit_meta: The hit meta from the percolator hit, containing highlights

    Returns:
        None, document is modified in place.
    """
    child_document = copy.deepcopy(es_document)
    if hasattr(hit_meta, "highlight"):
        merge_highlights_into_result(
            hit_meta.highlight.to_dict(),
            child_document,
        )
    es_document["child_docs"] = [child_document]


def include_recap_document_hit(
    alert_id: int, recap_document_hits: list[int], docket_hits: list[int]
) -> bool:
    """Determine if an alert should include the percolated RECAPDocument based on its presence in the given lists.

    If an alert hit reached this method it was found in the main percolator request.
    So we just need to confirm the following conditions to avoid including a
    RECAPDocument into a Docket-only query alert.

    alert_in_docket_hits     alert_in_rd_hits   Output
        False                    False           True  AND Cross-object queries
        False                    True            True  RD-only queries.
        True                     False           False Docket-only queries.
        True                     True            True  OR Cross-object queries

    Args:
        alert_id: The ID of the alert to check.
        recap_document_hits: A list RECAPDocument alert hits IDs.
        docket_hits: A list Docket alert hits IDs.

    Returns:
        True if the alert should include a RECAP document hit, otherwise False.
    """
    alert_in_rd_hits = alert_id in recap_document_hits
    alert_in_docket_hits = alert_id in docket_hits
    if alert_in_docket_hits and not alert_in_rd_hits:
        return False
    return True


def get_field_names(mapping_dict):
    """List the field names in an Elasticsearch mapping.

    Includes subfields as ``field.subfield``, except those whose names end
    in ``exact`` or ``raw``.
    """
    field_names = []
    for key, value in mapping_dict["properties"].items():
        field_names.append(key)
        if "fields" in value:
            field_names.extend(
                f"{key}.{subfield}"
                for subfield in value["fields"]
                if not subfield.endswith(("exact", "raw"))
            )
    return field_names


def select_es_document_fields(
    es_document_class: type[ESDocumentType],
    main_document: ESDictDocument,
    fields_to_ignore: set[str],
) -> ESDictDocument:
    """Select specific required fields from an Elasticsearch document.

    Args:
        es_document_class: The class of the ES document mapping.
        main_document: The main ES document from which fields are to be
            selected.
        fields_to_ignore: A set of field names to be ignored when selecting
            fields from the document.

    Returns:
        A new ESDictDocument containing only the selected fields.
    """
    mapping_dict = es_document_class._doc_type.mapping.to_dict()
    fields_to_select = set(get_field_names(mapping_dict))
    fields_to_select -= set(fields_to_ignore)
    return {
        key: main_document[key]
        for key in fields_to_select
        if key in main_document
    }


def prepare_percolator_content(
    app_label: str, document_id: str
) -> tuple[str, str | None, _DocumentsToPercolate | None]:
    """Prepare percolator content for different according to the app_label.

    It returns the percolator index name and the ES document index where the
    document lives. For RECAPDocument, instead of an ES document index, the
    document to percolate is prepared based on the ESRECAPDocumentPlain mapping
    that includes docket fields like parties.

    Args:
        app_label: The label of the app to determine the percolator and
            document indices.
        document_id: The ID of the document to fetch and prepare, used for
            RECAP documents.

    Returns:
        A three tuple containing the percolator index name, document index
        name, and a tuple containing the documents to percolate: the full document,
        the document with only child fields, and the document with only parent fields
        or None if no dict documents to percolate.
    """
    percolator_index: str
    es_document_index: str | None
    documents_to_percolate: _DocumentsToPercolate | None
    match app_label:
        case "audio.Audio":
            percolator_index = AudioPercolator._index._name
            es_document_index = AudioDocument._index._name
            documents_to_percolate = None
        case "search.Docket":
            percolator_index = RECAPPercolator._index._name
            es_document_index = None
            model = apps.get_model(app_label)
            docket = model.objects.get(pk=document_id)
            document_content_plain = DocketDocumentPlain().prepare(docket)
            del document_content_plain["docket_child"]
            documents_to_percolate = (
                document_content_plain,
                None,
                None,
            )
        # SCOTUS documents share the RECAP percolator index and mapping.
        case "search.RECAPDocument" | "search.SCOTUSDocument":
            percolator_index = RECAPPercolator._index._name
            es_document_index = None
            model = apps.get_model(app_label)
            rd = model.objects.get(pk=document_id)
            document_content_plain = ESRECAPDocumentPlain().prepare(rd)
            # Remove docket_child to avoid document parsing errors.
            del document_content_plain["docket_child"]

            r_fields_to_ignore = {"absolute_url"}
            child_document_content = select_es_document_fields(
                ESRECAPBaseDocument, document_content_plain, r_fields_to_ignore
            )

            d_fields_to_ignore = {
                "docket_slug",
                "docket_absolute_url",
                "court_exact",
                "timestamp",
            }
            parent_document_content = select_es_document_fields(
                DocketDocument, document_content_plain, d_fields_to_ignore
            )
            documents_to_percolate = (
                document_content_plain,
                child_document_content,
                parent_document_content,
            )

        case "search.Opinion":
            percolator_index = OpinionPercolator._index._name
            es_document_index = None
            model = apps.get_model(app_label)
            opinion = model.objects.get(pk=document_id)
            document_content_plain = ESOpinionDocumentPlain().prepare(opinion)
            # Remove cluster_child to avoid document parsing errors.
            del document_content_plain["cluster_child"]

            documents_to_percolate = (
                document_content_plain,
                None,
                None,
            )
        case _:
            raise NotImplementedError(
                "Percolator search alerts not supported for %s", app_label
            )

    return percolator_index, es_document_index, documents_to_percolate


def set_skip_percolation_if_bankruptcy_data(
    docket_data: dict[str, Any], d: Docket
) -> None:
    """Set skip percolation flag if bankruptcy data is present.

    Args:
        docket_data: A dict containing the docket data fields.
        d: The docket to be saved.
    """
    if bool(set(docket_data.keys()) & set(bankruptcy_data_fields)):
        d.skip_percolator_request = True


def _exceeds_attorney_limit(
    parties_data: list[dict[str, Any]], limit: int
) -> bool:
    """Check if total attorneys in parties data exceeds the given limit.

    Stops counting early once the limit is exceeded for efficiency, since
    parties data can be very large.

    Args:
        parties_data: A list of dicts containing the parties data.
        limit: The maximum number of attorneys allowed.

    Returns:
        True if the total number of attorneys exceeds the limit.
    """
    count = 0
    for party in parties_data:
        count += len(party.get("attorneys", []))
        if count > limit:
            return True
    return False


def set_skip_percolation_if_parties_data(
    parties_data: list[dict[str, Any]], d: Docket
) -> bool:
    """Set skip percolation flag if parties data is present.

    If parties data is available and the attorney count does not exceed the
    limit, percolation is skipped during docket save(), since percolation
    will be scheduled after merging and indexing parties.

    Args:
        parties_data: A list of dicts containing the parties data.
        d: The docket to be saved.

    Returns:
        True if the docket should be percolated after merging parties,
        False otherwise.
    """
    if not parties_data:
        return False

    if _exceeds_attorney_limit(
        parties_data, settings.MAX_ATTORNEYS_TO_PERCOLATE
    ):
        # Party limit exceeded. Do not skip percolation. The docket will be
        # percolated without considering parties via the ES signal processor.
        return False

    d.skip_percolator_request = True
    return True


def build_alert_email_subject(hits: list[SearchAlertHitType]) -> str:
    """Build the email subject line for search alert emails.

    "X Alert(s) have hits: alert_name_1, alert_name_2 ..."

    Args:
        hits: A list of search alert hits, where each hit contains the
            alert details.

    Returns:
        A string representing the email subject line.
    """
    alert_count = len(hits)
    alert_names_str = ", ".join(alert_hit[0].name for alert_hit in hits)
    if alert_count > 1:
        alert_subject = f"{alert_count} Alerts have hits: {alert_names_str}"
    else:
        alert_subject = f"{alert_count} Alert has hits: {alert_names_str}"
    # Truncate the subject to a maximum length of 935 characters, which is
    # Gmail's allowed subject size for display and also below RFC2822  line limit specs
    return trunc(alert_subject, 935, ellipsis="...")


def is_match_all_query(qs: str) -> bool:
    """Determine whether a given query string is a match-all query.

    Args:
        qs: The raw query string to evaluate.

    Returns:
        True if the query string has no parameters other than those in
        COMMON_QUERY_PARAMS or if all remaining values are empty; False otherwise.
    """
    parsed = parse_qs(qs, keep_blank_values=True)
    # Drop common query params
    for key in COMMON_QUERY_PARAMS:
        parsed.pop(key, None)

    # If any remaining value is not empty, it is not a match-all query.
    return not any(val.strip() for vals in parsed.values() for val in vals)


class AlertLimitViolation(Enum):
    """The reason a user can't create or edit an alert with a given rate."""

    # The user isn't eligible to create Real-Time alerts.
    REAL_TIME_NOT_ALLOWED = auto()
    # A member has used all the RECAP/DOCKETS alerts included with their plan.
    MEMBER_QUOTA_EXCEEDED = auto()
    # A free user has reached the free RECAP/DOCKETS alert quota.
    FREE_QUOTA_EXCEEDED = auto()


@dataclass
class AlertLimitResult:
    """Outcome of evaluating an alert against the user's membership limits."""

    # The violation found, or None when the alert is within limits.
    violation: AlertLimitViolation | None
    # The free-tier quota for the alert's rate, for building the user message.
    free_quota: int


def check_alert_limits(
    user: User,
    rate: str,
    alert_type: str | None,
    *,
    exclude_alert_pk: int | None = None,
) -> AlertLimitResult:
    """Evaluate whether creating or editing an alert would exceed the user's membership-based alert limits.

    This holds the business logic shared by the alert creation form
    (``CreateAlertForm.clean_rate``) and the API serializer
    (``SearchAlertSerializer``). Each caller is responsible for turning the
    returned violation into an appropriate error message and exception type.

    Args:
        user: The alert owner.
        rate: The alert rate (``Alert.REAL_TIME``, ``Alert.DAILY``, etc.).
        alert_type: The resolved alert_type (e.g. RECAP, DOCKETS, OPINION).
        exclude_alert_pk: When editing an existing alert, its pk, so it's
            excluded from the quota count. None when creating a new alert.

    Returns:
        An ``AlertLimitResult`` with the violation found (or None when
        within limits) and the free-tier quota for the rate.
    """
    profile = user.profile  # type: ignore[attr-defined]
    quotas = RECAP_ALERT_QUOTAS[
        Alert.REAL_TIME if rate == Alert.REAL_TIME else "other_rates"
    ]
    free_quota = quotas.get("free", 0)

    # Users with a commercial agreement (an APIThrottle of type ALERTS) bypass
    # the membership/non-member alert limits entirely. Their alert creation is
    # governed by the AlertThrottle rate instead.
    if has_throttle_override(user, ThrottleType.ALERTS):
        return AlertLimitResult(None, free_quota)

    # Don't enforce limits when disabling an existing alert.
    if exclude_alert_pk is not None and rate == Alert.OFF:
        return AlertLimitResult(None, free_quota)

    # Only members or users with the unlimited alerts flag can create RT
    # alerts, regardless of the alert type.
    if (
        rate == Alert.REAL_TIME
        and not profile.is_eligible_for_rt_search_alerts
    ):
        return AlertLimitResult(
            AlertLimitViolation.REAL_TIME_NOT_ALLOWED, free_quota
        )

    # Quotas only apply to RECAP/DOCKETS alerts for users that don't have the
    # unlimited alerts flag.
    if profile.unlimited_docket_alerts or alert_type not in {
        SEARCH_TYPES.RECAP,
        SEARCH_TYPES.DOCKETS,
    }:
        return AlertLimitResult(None, free_quota)

    level_key = (
        user.membership.level  # type: ignore[attr-defined]
        if profile.is_member
        else "free"
    )
    allowed = quotas.get(level_key, free_quota)

    query_params: dict[str, Any] = {"user": user}
    if rate == Alert.REAL_TIME:
        query_params["rate"] = Alert.REAL_TIME
    else:
        query_params["rate__in"] = [Alert.DAILY, Alert.WEEKLY, Alert.MONTHLY]
    alerts = Alert.objects.filter(
        **query_params,
        alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
    )
    if exclude_alert_pk is not None:
        # Exclude the alert being edited from the count.
        alerts = alerts.exclude(pk=exclude_alert_pk)

    if alerts.count() + 1 > allowed:
        violation = (
            AlertLimitViolation.MEMBER_QUOTA_EXCEEDED
            if profile.is_member
            else AlertLimitViolation.FREE_QUOTA_EXCEEDED
        )
        return AlertLimitResult(violation, free_quota)
    return AlertLimitResult(None, free_quota)


def get_alert_estimation_count(
    query_data: QueryDict,
    day_count: int,
    include_sources: tuple[str, ...] = (),
) -> tuple[int, int] | None:
    """Estimate the number of alert hits a query would have produced over the last ``day_count`` days.

    This is the request-independent core of ``cl.api.views.get_result_count``,
    so it can be reused to estimate an alert's frequency from a stored alert
    query instead of an HTTP request.

    Args:
        query_data: A QueryDict holding the alert's search query parameters.
        day_count: The number of days to average the estimation across.
        include_sources: Names of the gated sources RECAP estimates may
            count. Empty by default; only the create-alert modal on the
            search frontend sets it, with frontend_search_sources.

    Returns:
        A two-tuple ``(total_hits, case_only_hits)`` where
        ``case_only_hits`` is 0 for non-RECAP search types, or None if the query
        can't be validated by SearchForm.

    Raises:
        ElasticBadRequestError: If the query can't be built (e.g.
            unbalanced parentheses/quotes, disallowed wildcards) or Elasticsearch
            can't parse it.
        ElasticServerError: If the Elasticsearch request fails for any
            other reason (e.g. a transport or connection error).
    """
    search_form = SearchForm(query_data)
    if not search_form.is_valid():
        return None

    cd = search_form.cleaned_data
    cd["include_sources"] = include_sources
    total_case_only_query_results = 0
    try:
        match cd["type"]:
            case SEARCH_TYPES.ORAL_ARGUMENT:
                search_query = AudioDocument.search()
                total_query_results, _ = do_es_alert_estimation_query(
                    search_query, cd, day_count
                )
            case SEARCH_TYPES.OPINION:
                search_query = OpinionClusterDocument.search()
                total_query_results, _ = do_es_alert_estimation_query(
                    search_query, cd, day_count
                )
            case SEARCH_TYPES.RECAP:
                search_query = DocketDocument.search()
                (
                    total_query_results,
                    total_case_only_query_results,
                ) = do_es_alert_estimation_query(search_query, cd, day_count)
            case _:
                total_query_results = 0
    except (
        UnbalancedParenthesesQuery,
        UnbalancedQuotesQuery,
        BadProximityQuery,
        DisallowedWildcardPattern,
        InvalidRelativeDateSyntax,
        InputTooLongError,
    ) as e:
        raise ElasticBadRequestError(detail=e.message)
    except TransportError, ConnectionError, RequestError:
        raise ElasticServerError()
    except ApiError as e:
        if "Failed to parse query" in str(e):
            raise ElasticBadRequestError()
        raise ElasticServerError()
    return total_query_results, total_case_only_query_results
