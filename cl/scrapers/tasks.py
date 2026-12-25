"""Celery tasks for extracting content from scraped documents and processing scraped data."""

import logging
import random
import re
import time
import traceback
from collections import defaultdict
from io import BytesIO

import botocore.exceptions
import httpx
import openai
import requests
from asgiref.sync import async_to_sync, sync_to_async
from bs4 import BeautifulSoup
from django.apps import apps
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils.html import strip_tags
from httpx import Response
from juriscraper.lib.exceptions import PacerLoginException
from juriscraper.pacer import CaseQuery
from redis import ConnectionError as RedisConnectionError
lazy import celery

from cl.audio.dispatch import _release_lock
from cl.audio.models import Audio
from cl.celery_init import app
from cl.citations.tasks import (
    find_citations_and_parentheticals_for_opinion_by_pks,
)
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.lib.celery_utils import throttle_task
from cl.lib.db_tools import release_db_connection
from cl.lib.exceptions import CourtQueryError, IQuerySaveError, ScrapeFailed
from cl.lib.juriscraper_utils import get_scraper_object_by_name
from cl.lib.llm import call_llm_transcription
from cl.lib.microservice_utils import (
    clean_up_recap_document_file,
    microservice,
)
from cl.lib.models import AbstractPDF
from cl.lib.pacer import map_cl_to_pacer_id
from cl.lib.pacer_session import ProxyPacerSession, get_or_cache_pacer_cookies
from cl.lib.privacy_tools import anonymize, set_blocked_status
from cl.lib.recap_utils import needs_ocr
from cl.lib.storage import (
    S3GlacierInstantRetrievalStorage,
    clobbering_get_name,
)
from cl.lib.string_utils import trunc
from cl.lib.utils import is_iter
from cl.recap.mergers import save_iquery_to_docket_base
from cl.scrapers.management.commands.merge_opinion_versions import (
    get_query_from_url,
    merge_versions_by_text_similarity,
)
from cl.scrapers.utils import citation_is_duplicated, make_citation
from cl.search.cluster_sources import ClusterSources
from cl.search.models import (
    Docket,
    Opinion,
    OriginatingCourtInformation,
    RECAPDocument,
)
from cl.search.state.shared import AbstractStateDocument, ProcessingError

logger = logging.getLogger(__name__)

ExtractProcessResult = tuple[str, str | None]


def update_document_from_text(
    opinion: Opinion, juriscraper_module: str = ""
) -> dict:
    """Extract additional metadata from document text.

    Note that this updates the values but does not save them for Docket,
    OpinionCluster, Opinion and OriginatingCourtInformation. Saving is left to
    the calling function. It does save Citations

    Args:
        opinion: Opinion object
        juriscraper_module: full module to get Site object

    Returns:
        the extracted data dictionary
    """
    court_id = opinion.cluster.docket.court.pk
    site = get_scraper_object_by_name(court_id, juriscraper_module)
    if site is None:
        logger.debug("No site found %s", juriscraper_module)
        return {}

    citation_created = False
    metadata_dict = site.extract_from_text(opinion.plain_text or opinion.html)
    for model_name, data in metadata_dict.items():
        if model_name == "Docket":
            if data.get("docket_number"):
                data["docket_number_raw"] = data["docket_number"]
            opinion.cluster.docket.__dict__.update(data)
        elif model_name == "OpinionCluster":
            opinion.cluster.__dict__.update(data)
        elif model_name == "Citation":
            citation = make_citation(data, opinion.cluster, court_id)
            if not citation or citation_is_duplicated(citation, data):
                continue
            citation.save()
            citation_created = True
        elif model_name == "Opinion":
            opinion.__dict__.update(data)
        elif model_name == "OriginatingCourtInformation":
            docket = opinion.cluster.docket
            if data.get("docket_number"):
                data["docket_number_raw"] = data["docket_number"]
            if docket.originating_court_information:
                docket.originating_court_information.__dict__.update(data)
            else:
                docket.originating_court_information = (
                    OriginatingCourtInformation(**data)
                )

        else:
            raise NotImplementedError(
                f"Object type of {model_name} not yet supported."
            )

    # if the candidate citation was saved successfully, it will have an id
    metadata_dict["citation_created"] = citation_created

    return metadata_dict


@app.task(
    bind=True,
    autoretry_for=(httpx.ConnectError, httpx.ReadTimeout),
    max_retries=5,
    retry_backoff=10,
)
def extract_opinion_content(
    self,
    pk: int,
    juriscraper_module: str = "",
    ocr_available: bool = False,
    percolate_opinion: bool = False,
) -> None:
    """Given an opinion PK, we extract it, sniffing its extension, then store its contents in the database.  Finally, we asynchronously find citations in the document content and match them to other documents.

    This implementation uses local paths.

    After reviewing some related errors on Sentry we realized that some
    opinions that didn't need OCR were being extracted using OCR.

    Doctor has a method to decide if a document should be extracted using OCR
    that works by checking if the document contains images. The problem with
    that is if a PDF that its content is mostly text contains an image (like a
    stamp or a signature) it'll be fully converted to images to then be
    extracted using OCR. That's not good in large documents due to the
    unnecessary use of resources.

    That's why it's better to first try to extract the content without OCR,
    then if the extraction doesn't return any content try to extract it using
    OCR.
    That means that we'll only use OCR for those PDF documents that are fully
    composed of images.

    Note that this approach won't work well for those documents with mixed
    content (text pages + images pages) in these cases we'll only extract the
    text content. Fortunately seems that documents like those are not too
    common.

    Args:
        self: The Celery task
        pk: The opinion primary key to work on
        juriscraper_module: the full module string to re-import a Site object
        ocr_available: Whether the PDF converting function should use OCR
        percolate_opinion: Whether to percolate the related opinion document in
            order to trigger search alerts.
            larger scrape.
    """
    opinion = Opinion.objects.get(pk=pk)

    with opinion.local_path.open(mode="rb") as document_file:
        # Try to extract opinion content without using OCR.
        response = async_to_sync(microservice)(
            service="document-extract",
            file=document_file,
        )
        if not response.is_success:
            logger.error(
                "Error from document-extract microservice: %s",
                response.status_code,
                extra=dict(
                    opinion_id=opinion.id,
                    url=opinion.download_url,
                    local_path=opinion.local_path.name,
                    fingerprint=[
                        f"{opinion.cluster.docket.court_id}-document-extract-failure"
                    ],
                ),
            )
            return

        data = response.json()
        content = data["content"]
        extracted_by_ocr = data["extracted_by_ocr"]
        # For PDF documents, if there's no content after the extraction without OCR
        # Let's try to extract using OCR.
        if (
            ocr_available
            and needs_ocr(content)
            and ".pdf" in str(opinion.local_path)
        ):
            document_file.seek(0)
            ocr_response = async_to_sync(microservice)(
                service="document-extract-ocr",
                file=document_file,
                params={"ocr_available": ocr_available},
            )
            if ocr_response.is_success:
                data = ocr_response.json()
                content = data["content"]
                extracted_by_ocr = True
            else:
                # Keep the result of the extraction without OCR.
                logger.error(
                    "Error from document-extract-ocr microservice: %s",
                    ocr_response.status_code,
                    extra=dict(
                        opinion_id=opinion.id,
                        url=opinion.download_url,
                        local_path=opinion.local_path.name,
                        fingerprint=[
                            f"{opinion.cluster.docket.court_id}-document-extract-ocr-failure"
                        ],
                    ),
                )

    extension = opinion.local_path.name.split(".")[-1]
    opinion.extracted_by_ocr = extracted_by_ocr

    if data["page_count"]:
        opinion.page_count = data["page_count"]

    assert isinstance(content, str), (
        f"content must be of type str, not {type(content)}"
    )

    set_blocked_status(opinion, content, extension)
    update_document_from_text(opinion, juriscraper_module)

    if data["err"]:
        logger.error(
            "****Error: %s, extracting text from %s: %s****",
            data["err"],
            extension,
            opinion,
        )
        return

    # Save item
    # noinspection PyBroadException
    try:
        if opinion.cluster.docket.originating_court_information:
            opinion.cluster.docket.originating_court_information.save()

        opinion.cluster.docket.save()
        opinion.cluster.save()
        opinion.save()
    except Exception:
        logger.error(
            "****Error saving text to the db for: %s****\n%s",
            opinion,
            traceback.format_exc(),
        )
        return

    find_and_merge_versions.delay(pk=opinion.id)

    # Identify and link citations within the document content
    find_citations_and_parentheticals_for_opinion_by_pks.apply_async(
        ([opinion.pk], False, False, percolate_opinion)
    )


# TODO: Remove after the new extract_opinion_content is deployed.
@app.task(
    bind=True,
    autoretry_for=(httpx.ConnectError, httpx.ReadTimeout),
    max_retries=5,
    retry_backoff=10,
)
def extract_doc_content(
    self,
    pk: int,
    juriscraper_module: str = "",
    ocr_available: bool = False,
    citation_jitter: bool = False,
) -> None:
    """Given an opinion PK, we extract it, sniffing its extension, then store its contents in the database.  Finally, we asynchronously find citations in the document content and match them to other documents.

    This implementation uses local paths.

    After reviewing some related errors on Sentry we realized that some
    opinions that didn't need OCR were being extracted using OCR.

    Doctor has a method to decide if a document should be extracted using OCR
    that works by checking if the document contains images. The problem with
    that is if a PDF that its content is mostly text contains an image (like a
    stamp or a signature) it'll be fully converted to images to then be
    extracted using OCR. That's not good in large documents due to the
    unnecessary use of resources.

    That's why it's better to first try to extract the content without OCR,
    then if the extraction doesn't return any content try to extract it using
    OCR.
    That means that we'll only use OCR for those PDF documents that are fully
    composed of images.

    Note that this approach won't work well for those documents with mixed
    content (text pages + images pages) in these cases we'll only extract the
    text content. Fortunately seems that documents like those are not too
    common.

    Args:
        self: The Celery task
        pk: The opinion primary key to work on
        juriscraper_module: the full module string to re-import a Site object
        ocr_available: Whether the PDF converting function should use OCR
        citation_jitter: Whether to apply jitter before running the citation
            parsing code. This can be useful do spread these tasks out when doing a
            larger scrape.
    """
    opinion = Opinion.objects.get(pk=pk)

    with opinion.local_path.open(mode="rb") as document_file:
        # Try to extract opinion content without using OCR.
        response = async_to_sync(microservice)(
            service="document-extract",
            file=document_file,
        )
        if not response.is_success:
            logger.error(
                "Error from document-extract microservice: %s",
                response.status_code,
                extra=dict(
                    opinion_id=opinion.id,
                    url=opinion.download_url,
                    local_path=opinion.local_path.name,
                    fingerprint=[
                        f"{opinion.cluster.docket.court_id}-document-extract-failure"
                    ],
                ),
            )
            return

        data = response.json()
        content = data["content"]
        extracted_by_ocr = data["extracted_by_ocr"]
        # For PDF documents, if there's no content after the extraction without OCR
        # Let's try to extract using OCR.
        if (
            ocr_available
            and needs_ocr(content)
            and ".pdf" in str(opinion.local_path)
        ):
            document_file.seek(0)
            ocr_response = async_to_sync(microservice)(
                service="document-extract-ocr",
                file=document_file,
                params={"ocr_available": ocr_available},
            )
            if ocr_response.is_success:
                data = ocr_response.json()
                content = data["content"]
                extracted_by_ocr = True
            else:
                # Keep the result of the extraction without OCR.
                logger.error(
                    "Error from document-extract-ocr microservice: %s",
                    ocr_response.status_code,
                    extra=dict(
                        opinion_id=opinion.id,
                        url=opinion.download_url,
                        local_path=opinion.local_path.name,
                        fingerprint=[
                            f"{opinion.cluster.docket.court_id}-document-extract-ocr-failure"
                        ],
                    ),
                )

    extension = opinion.local_path.name.split(".")[-1]
    opinion.extracted_by_ocr = extracted_by_ocr

    if data["page_count"]:
        opinion.page_count = data["page_count"]

    assert isinstance(content, str), (
        f"content must be of type str, not {type(content)}"
    )

    set_blocked_status(opinion, content, extension)
    update_document_from_text(opinion, juriscraper_module)

    if data["err"]:
        logger.error(
            "****Error: %s, extracting text from %s: %s****",
            data["err"],
            extension,
            opinion,
        )
        return

    # Save item
    # noinspection PyBroadException
    try:
        if opinion.cluster.docket.originating_court_information:
            opinion.cluster.docket.originating_court_information.save()

        opinion.cluster.docket.save()
        opinion.cluster.save()
        opinion.save()
    except Exception:
        logger.error(
            "****Error saving text to the db for: %s****\n%s",
            opinion,
            traceback.format_exc(),
        )
        return

    find_and_merge_versions.delay(pk=opinion.id)

    # Identify and link citations within the document content
    find_citations_and_parentheticals_for_opinion_by_pks.apply_async(
        ([opinion.pk],), countdown=random.randint(0, 3600)
    )


@app.task(bind=True)
def find_and_merge_versions(self, pk: int) -> None:
    """Find versions of the `pk` opinion, and try to merge them.

    Since this relies on text similarity, we are calling it from
    `extract_opinion_content`

    Currently only checks for exact `download_url` match, update this when
    different strategies are implemented

    Args:
        self: the celery task
        pk: opinion primary key
    """
    recently_scraped_opinion = Opinion.objects.get(id=pk)
    if not recently_scraped_opinion.download_url:
        return
    query = get_query_from_url(recently_scraped_opinion.download_url, "exact")
    versions = (
        Opinion.objects.filter(query)
        .filter(cluster__source=ClusterSources.COURT_WEBSITE)
        .exclude(id=pk)
        .exclude(main_version__isnull=False)
        .order_by("-date_created")
    )

    # versions are ordered in descending date_created, we keep the latest
    # creation as the main version, since we expect it to be freshest
    # from the court's server. Since this task is called on a scrape, we assume
    # that is the most recent
    if versions.exists():
        stats: defaultdict[str, int] = defaultdict(lambda: 0)
        merge_versions_by_text_similarity(
            recently_scraped_opinion, versions, stats
        )
        logger.debug(stats)


@app.task(
    bind=True,
    autoretry_for=(
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
    ),
    max_retries=3,
    retry_backoff=10,
)
def extract_recap_pdf(
    self,
    pks: int | list[int],
    ocr_available: bool = True,
    check_if_needed: bool = True,
    citation_queue: str | None = None,
):
    """Temporary task method to prevent `extract_recap_pdf` tasks currently in the Celery queue from failing. Should be removed once there are no remaining tasks referencing this method."""
    return async_to_sync(extract_pdf_document_base)(
        pks,
        ocr_available,
        check_if_needed,
        "search.RECAPDocument",
        citation_queue,
    )


@app.task(
    bind=True,
    autoretry_for=(
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
    ),
    max_retries=3,
    retry_backoff=10,
)
def extract_formatted_text_document(
    self,
    pks: int | list[int],
    ocr_available: bool = True,
    check_if_needed: bool = True,
    model_name: str = "search.RECAPDocument",
    strip_html_tags: bool = False,
    citation_queue: str | None = None,
) -> list[int]:
    """Celery task wrapper for `extract_formatted_text_document_base`.

    Extract the contents from a document if necessary.

    In order to avoid the issue described [here](
    https://github.com/freelawproject/courtlistener/issues/2103#issuecomment-1206700403)

    If a Celery task is called as a synchronous function within another parent
    task, when it fails, the parent task will be retried and every retry logged
    to sentry.

    To avoid logging every retry to sentry, a new base method was created:
    extract_formatted_text_document_base that method should be used when a
    synchronous call is needed within a parent task.

    And this task wrapper should be used elsewhere for asynchronous calls
    (delay, async).

    Args:
        self: The bound Celery task.
        pks: The document pk or list of pks to work on.
        ocr_available: Whether it's necessary to perform OCR extraction.
        check_if_needed: Whether it's necessary to check if the document
            needs extraction.
        model_name: The name of the document model (inheriting from
            `AbstractPDF`) to operate on. This is passed as a string to avoid
            serialization errors during task initialization (see [this comment](
            https://github.com/freelawproject/courtlistener/pull/6761/changes/BASE..540fd91fa5e9e43a96926e891cdb2de83d31088b#r2717354169
            )).
        strip_html_tags: Whether to strip HTML tags from the extracted
            content. Use for HTML or WPD documents so that plain_text contains
            plain text rather than markup.
        citation_queue: Celery queue for the citation-extraction task. See `extract_formatted_text_document_base`.

    Returns:
        A list of processed document pks.
    """
    return async_to_sync(extract_formatted_text_document_base)(
        pks,
        ocr_available,
        check_if_needed,
        model_name,
        strip_html_tags,
        citation_queue,
    )


@app.task(
    bind=True,
    autoretry_for=(
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
    ),
    max_retries=3,
    retry_backoff=10,
)
def extract_pdf_document(
    self,
    pks: int | list[int],
    ocr_available: bool = True,
    check_if_needed: bool = True,
    model_name: str = "search.RECAPDocument",
    citation_queue: str | None = None,
) -> list[int]:
    """Thin wrapper around extract_formatted_text_document.

    Kept so that existing Celery tasks referencing this name
    continue to work until they are fully processed.
    """
    return async_to_sync(extract_pdf_document_base)(
        pks,
        ocr_available,
        check_if_needed,
        model_name,
        citation_queue,
    )


async def extract_formatted_text_document_base(
    pks: int | list[int],
    ocr_available: bool = True,
    check_if_needed: bool = True,
    model_name: str = "search.RECAPDocument",
    strip_html_tags: bool = False,
    citation_queue: str | None = None,
) -> list[int]:
    """Extract the contents from a document if necessary.

    Args:
        pks: The document pk or list of pks to work on.
        ocr_available: Whether it's necessary to perform OCR extraction.
        check_if_needed: Whether it's necessary to check if the document
            needs extraction.
        model_name: The name of the document model (inheriting from
            `AbstractPDF`) to operate on.
        strip_html_tags: Whether to strip HTML tags from the extracted
            content. Use for HTML or WPD documents so that plain_text contains
            plain text rather than markup.
        citation_queue: Celery queue for the citation-extraction task the
            RECAPDocument post_save signal enqueues when plain_text changes. Lets batch
            jobs route that costly work off the default queue. See
            cl.search.signals.handle_recap_doc_change.

    Returns:
        A list of processed document pks.
    """
    if not is_iter(pks):
        pks = [pks]

    model = apps.get_model(model_name)
    processed: list[int] = []
    for pk in pks:
        rd = await model.objects.aget(pk=pk)
        if check_if_needed and not rd.needs_extraction:
            # Early abort if the item doesn't need extraction and the user
            # hasn't disabled early abortion.
            processed.append(pk)
            continue

        # Doctor can take several minutes to answer. An idle Postgres
        # connection is dropped long before that by network/server idle
        # timeouts, and the asave() below then fails with "SSL connection has
        # been closed unexpectedly". Release the connection for the wait;
        # Django reopens one on the next query.
        await sync_to_async(release_db_connection)()

        try:
            document_file = rd.filepath_local.open(mode="rb")
        except FileNotFoundError:
            await clean_up_recap_document_file(rd)
            continue

        # Reuse the downloaded file if extraction needs an OCR fallback.
        with document_file:
            response = await microservice(
                service="document-extract",
                file=document_file,
            )
            if not response.is_success:
                continue

            content = response.json()["content"]
            extracted_by_ocr = response.json()["extracted_by_ocr"]
            if isinstance(rd, AbstractStateDocument) and (
                pages := response.json().get("page_count")
            ):
                rd.page_count = pages
            if strip_html_tags and not str(rd.filepath_local).endswith(".pdf"):
                content = strip_tags(content)
            ocr_needed = needs_ocr(content, page_count=rd.page_count)
            if ocr_available and ocr_needed:
                document_file.seek(0)
                response = await microservice(
                    service="document-extract-ocr",
                    file=document_file,
                    params={"ocr_available": ocr_available},
                )
                if response.is_success:
                    content = response.json()["content"]
                    extracted_by_ocr = True

        has_content = bool(content)
        match has_content, extracted_by_ocr:
            case True, True:
                rd.ocr_status = AbstractPDF.OCR_COMPLETE
            case True, False:
                if not ocr_needed:
                    rd.ocr_status = AbstractPDF.OCR_UNNECESSARY
            case False, True:
                rd.ocr_status = AbstractPDF.OCR_FAILED
            case False, False:
                rd.ocr_status = AbstractPDF.OCR_NEEDED

        rd.plain_text, _ = anonymize(content)
        rd.plain_text = rd.plain_text.replace("\0", "")
        # Kludgey fix to handle RECAPDocument's custom save logic.
        if isinstance(rd, RECAPDocument):
            # Steer the citation-extraction task the post_save signal enqueues
            # onto the requested queue (batch jobs use this to keep the default
            # queue clear).
            rd.citation_queue = citation_queue
            await rd.asave(
                do_extraction=False,
                update_fields=["ocr_status", "plain_text"],
            )
        elif isinstance(rd, AbstractStateDocument):
            update_fields = ["ocr_status", "plain_text", "page_count"]
            if not has_content:
                rd.processing_error = ProcessingError.EXTRACTION_FAILURE
                update_fields.append("processing_error")
            await rd.asave(update_fields=update_fields)
        else:
            await rd.asave(update_fields=["ocr_status", "plain_text"])
        processed.append(pk)

    return processed


async def extract_pdf_document_base(
    pks: int | list[int],
    ocr_available: bool = True,
    check_if_needed: bool = True,
    model_name: str = "search.RECAPDocument",
    citation_queue: str | None = None,
) -> list[int]:
    """Thin wrapper around extract_formatted_text_document_base.

    Kept as an orphan so that existing Celery tasks referencing this name
    continue to work until they are fully processed.
    """
    return await extract_formatted_text_document_base(
        pks,
        ocr_available,
        check_if_needed,
        model_name,
        citation_queue=citation_queue,
    )


@app.task(
    bind=True,
    autoretry_for=(
        httpx.ConnectError,
        httpx.ReadTimeout,
        httpx.TimeoutException,
    ),
    max_retries=3,
    retry_backoff=10,
)
def process_audio_file(self, pk) -> None:
    """Given the key to an audio file, extract its content and add the related meta data to the database.

    Args:
        self: A Celery task object
        pk: Audio file pk
    """
    audio_obj = Audio.objects.get(pk=pk)
    date_argued = audio_obj.docket.date_argued
    if date_argued:
        date_argued_str = date_argued.strftime("%Y-%m-%d")
        date_argued_year = date_argued.year
    else:
        date_argued_str, date_argued_year = None, None

    audio_data = {
        "court_full_name": audio_obj.docket.court.full_name,
        "court_short_name": audio_obj.docket.court.short_name,
        "court_pk": audio_obj.docket.court.pk,
        "court_url": audio_obj.docket.court.url,
        "docket_number": audio_obj.docket.docket_number,
        "date_argued": date_argued_str,
        "date_argued_year": date_argued_year,
        "case_name": audio_obj.case_name,
        "case_name_full": audio_obj.case_name_full,
        "case_name_short": audio_obj.case_name_short,
        "download_url": audio_obj.download_url,
    }
    audio_response: Response = async_to_sync(microservice)(
        service="convert-audio",
        item=audio_obj,
        params=audio_data,
    )
    audio_response.raise_for_status()
    cf = ContentFile(audio_response.content)
    file_name = f"{trunc(best_case_name(audio_obj).lower(), 72)}_cl.mp3"
    audio_obj.local_path_mp3.save(file_name, cf, save=False)
    audio_obj.duration = round(
        float(
            async_to_sync(microservice)(
                service="audio-duration",
                file=audio_response.content,
                file_type="mp3",
            ).text
        )
    )
    audio_obj.processing_complete = True
    audio_obj.save(
        update_fields=[
            "duration",
            "local_path_mp3",
            "processing_complete",
        ]
    )
    # Free the dispatch lock so a later dispatch for this pk isn't skipped
    # until the TTL expires. Failed runs keep it, so the TTL acts as backoff.
    _release_lock("process_audio_file", pk)
    # Transcription dispatch is owned by reenqueue_pending_audio_tasks_daemon.
    # We deliberately do not hand off here — the daemon paces dispatches to
    # stay under OpenAI's safe concurrency.


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, RedisConnectionError),
    max_retries=3,
    interval_start=5,
    interval_step=5,
)
@throttle_task("1/s", key="court_id")
def update_docket_info_iquery(
    self: celery.Task, d_pk: int, court_id: str
) -> None:
    """Throttled Celery task wrapper for update_docket_info_iquery_base."""
    try:
        return async_to_sync(update_docket_info_iquery_base)(d_pk, court_id)
    except CourtQueryError as exc:
        logger.warning("%s", exc)
        if self.request.retries == self.max_retries:
            return None
        raise self.retry(exc=exc.__cause__)
    except IQuerySaveError as exc:
        if self.request.retries == self.max_retries:
            logger.warning("%s", exc)
            return None
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)


async def update_docket_info_iquery_base(d_pk: int, court_id: str) -> None:
    """Update the docket info from iquery.

    Args:
        d_pk: The ID of the docket
        court_id: The court of the docket. Needed for throttling by court.
    """
    session_data = await get_or_cache_pacer_cookies(
        "pacer_scraper",
        settings.PACER_USERNAME,
        password=settings.PACER_PASSWORD,
    )
    s = ProxyPacerSession(
        cookies=session_data.cookies,
        username=settings.PACER_USERNAME,
        password=settings.PACER_PASSWORD,
        proxy=session_data.proxy_address,
    )
    d = await Docket.objects.aget(pk=d_pk, court_id=court_id)
    report = CaseQuery(map_cl_to_pacer_id(d.court_id), s)
    try:
        async with s:
            await report.query(d.pacer_case_id)
    except httpx.HTTPError as exc:
        raise CourtQueryError(
            "Timeout or unknown RequestException on iquery crawl."
        ) from exc
    if not report.data:
        return

    await save_iquery_to_docket_base(
        report.data,
        report.response.text,
        d,
        tag_names=None,
        skip_iquery_sweep=True,
    )


def process_scotus_captcha_transcription(transcription: str) -> str:
    """Converts the transcription of a SCOTUS audio CAPTCHA into a list of five alphanumeric characters. Throws an error if it is unable to do so.

    SCOTUS audio CAPTCHAs consist of three alphanumeric characters read out using the NATO phonetic alphabet. This makes extracting them from a transcription quite easy. The main challenge is that certain transcription models may choose odd spellings of certain phonetic characters, alternatively spell or not spell numbers, and insert punctuation in arbitrary locations. This method attempts to deal with all of those.

    Args:
        transcription: The transcription of the CAPTCHA.

    Returns:
        The alphanumeric characters extracted from the transcription.
    """
    numeric_map = {
        "zero": "0",
        "one": "1",
        "two": "2",
        "three": "3",
        "four": "4",
        "five": "5",
        "six": "6",
        "seven": "7",
        "eight": "8",
        "nine": "9",
    }

    words = [
        word for word in re.split(r"[^a-z0-9]+", transcription.lower()) if word
    ]

    if len(words) != 5:
        raise ScrapeFailed(f"Expected 5 words, got {len(words)} ({words})")
    if any([len(word) == 0 for word in words]):
        raise ScrapeFailed(f"Expected all words to be non-empty (got {words})")

    characters = [
        numeric_map[word] if word in numeric_map else word[0] for word in words
    ]

    return "".join(characters)


def get_scotus_captcha_solution(
    session: requests.Session,
    base_url: str,
    form_url: str,
    anti_forgery_token: str,
    n_tries: int = 3,
    wait: float = 1.0,
) -> tuple[str, str]:
    """Get the solution to the SCOTUS audio CAPTCHA with retries.

    Args:
        session: The requests session to use.
        base_url: The base URL of the SCOTUS website.
        form_url: The URL for the subscription form.
        anti_forgery_token: The anti-forgery token to pass in requests.
        n_tries: The maximum number of times to try generating CAPTCHAs.
            Defaults to 3, which given the 4% failure rate observed in whisper-1,
            should produce an overall failure rate of 0.0064%.
        wait: Time in seconds to wait between consecutive transcription attempts.

    Returns:
        A tuple containing the solution and the CAPTCHA ID.
    """
    captcha_reset_url = f"{base_url}/Captcha/Reset"
    captcha_payload = {"__RequestVerificationToken": anti_forgery_token}
    error_messages = []

    for attempt in range(n_tries):
        reset_response = session.post(
            captcha_reset_url,
            data=captcha_payload,
            headers={
                "Referer": form_url,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=10,
        )
        reset_response.raise_for_status()
        reset_data = reset_response.json()
        captcha_id = reset_data.get("captchaId")
        if not captcha_id:
            raise ScrapeFailed(
                f"Failed to get captchaId from /Captcha/Reset. Response: {reset_response.text}"
            )

        # Fetch the Audio
        audio_url = f"{base_url}/Captcha/audio?captchaId={captcha_id}"
        audio_response = session.get(
            audio_url, headers={"Referer": form_url}, timeout=10
        )
        audio_response.raise_for_status()

        # Solve the captcha
        audio_file = BytesIO(audio_response.content)
        transcription = call_llm_transcription(
            ("captcha.wav", audio_file),
            api_key=settings.OPENAI_TRANSCRIPTION_KEY,
            model="whisper-1",
        )
        try:
            solution = process_scotus_captcha_transcription(transcription)
        except ScrapeFailed as e:
            error_messages.append(str(e))
        else:
            if attempt > 0:
                logger.warning(
                    "Generated valid CAPTCHA solution in %d attempts.\nErrors: %s",
                    attempt + 1,
                    error_messages,
                )
            return solution, captcha_id
        time.sleep(wait)
    raise ValueError(
        f"Failed to generate valid CAPTCHA solution in {n_tries} attempts.\nErrors: {error_messages}"
    )


@app.task(bind=True, max_retries=3, autoretry_for=(ScrapeFailed,))
@throttle_task("30/m")
def subscribe_to_scotus_updates(self: celery.Task, pk: int) -> None:
    """Subscribe to SCOTUS email updates for a given opinion.

    Args:
        self: The celery task
        pk: The primary key of the Docket object to subscribe for.

    Raises:
        ScrapeFailed: If the subscription form could not be found, the CAPTCHA could not be solved, a JSON response
            could not be decoded, or the subscription process failed for any other reason.
    """
    if settings.OPENAI_TRANSCRIPTION_KEY is None:
        logger.error(
            "OPENAI_TRANSCRIPTION_KEY environment variable is not set."
        )
        raise ScrapeFailed(
            "OPENAI_TRANSCRIPTION_KEY environment variable is not set."
        )

    docket = Docket.objects.get(pk=pk)
    docket_number = docket.docket_number

    base_url = "https://file.supremecourt.gov"
    form_url = f"{base_url}/CaseNotification?caseNumber={docket_number}"
    with requests.Session() as session:
        session.headers.update(
            {
                "User-Agent": "Free Law Project",
            }
        )
        try:
            logger.info(
                "Fetching subscription page for case %s", docket_number
            )
            response = session.get(form_url, timeout=10)
            response.raise_for_status()
            scotus_html = BeautifulSoup(response.content, "html.parser")
            form = scotus_html.find("form", id="CaseNotificationForm")
            if not form:
                raise ScrapeFailed(
                    "Could not find the main subscription form."
                )

            # Collect all form inputs and include the anti-forgery token and CaseNumber
            payload = {}
            for input_tag in form.find_all("input"):
                name = input_tag.get("name")
                value = input_tag.get("value", "")
                if name:
                    payload[name] = value

            anti_forgery_token = payload.get("__RequestVerificationToken")
            if not anti_forgery_token:
                raise ScrapeFailed(
                    "Could not find __RequestVerificationToken."
                )

            solution, captcha_id = get_scotus_captcha_solution(
                session, base_url, form_url, anti_forgery_token
            )

            # Validate Kendo captcha.
            captcha_validate_url = f"{base_url}/Captcha/validate"
            validate_payload = {
                "captchaId": captcha_id,
                "captcha": solution,
                "__RequestVerificationToken": anti_forgery_token,
            }
            validate_response = session.post(
                captcha_validate_url,
                data=validate_payload,
                headers={
                    "Referer": form_url,
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                timeout=10,
            )
            validate_response.raise_for_status()

            # Kendo validation returns JSON: true or false
            if validate_response.json() is not True:
                raise ScrapeFailed(
                    f"CAPTCHA validation failed via AJAX. Response: {validate_response.text}"
                )

            # Main Form Submission
            final_submit_url = f"{base_url}{form.get('action')}"

            # Final Payload Update
            payload.update(
                {
                    "Email": settings.SCOTUS_RECAP_EMAIL,
                    "captcha": solution,
                    "SubscribeButton": "Subscribe",
                }
            )
            # Send the final request
            post_response = session.post(
                final_submit_url, data=payload, timeout=10
            )
            post_response.raise_for_status()

            if (
                "Docket Case Notification" in post_response.text
                and "verification link will be sent" in post_response.text
            ):
                logger.info(
                    "Successfully submitted subscription for case %s. Verification email pending.",
                    docket_number,
                )
            else:
                # Try to check other errors from the HTML response and log them...
                raise ScrapeFailed(
                    f"Main form submission failed for case {docket_number}."
                )
        except requests.JSONDecodeError as e:
            logger.warning(
                "Failed to decode JSON response during SCOTUS subscription: %s",
                e,
            )
            raise ScrapeFailed(f"Failed to decode JSON response: {e}")
        except openai.APIError as e:
            logger.warning(
                "OpenAI API error during SCOTUS subscription: %s", e
            )
            raise ScrapeFailed(f"OpenAI API error: {e}")
        except requests.RequestException as e:
            logger.warning("Network error during SCOTUS subscription: %s", e)
            raise ScrapeFailed(f"Network error: {e}")
        except Exception as e:
            logger.warning("Unexpected error during SCOTUS subscription")
            raise ScrapeFailed(str(e))


@app.task(
    bind=True,
    autoretry_for=(
        botocore.exceptions.HTTPClientError,
        botocore.exceptions.ConnectionError,
        botocore.exceptions.EndpointConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
    ignore_result=True,
)
def save_response_to_s3(self: celery.Task, key: str, content: bytes) -> None:
    """Archive a scraped response or parsed docket to S3.

    Offloads the (blocking, ~150ms) S3 PUT from the state back-scrape loop onto
    Celery workers so archiving runs concurrently instead of serially pacing the
    scrape. Writes to the private Glacier Instant Retrieval bucket, clobbering any
    existing object at ``key``.

    Args:
        self: The Celery task instance.
        key: Destination S3 key.
        content: Raw bytes to write.
    """
    storage = S3GlacierInstantRetrievalStorage(
        naming_strategy=clobbering_get_name
    )
    with storage.open(key, "wb") as f:
        f.write(content)
    logger.info("Archived %s to %s", key, storage.bucket_name)
