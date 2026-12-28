"""Celery tasks for importing PACER, state, and archival data and uploading to the Internet Archive."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import os
import re
import shutil
from contextlib import contextmanager
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from pyexpat import ExpatError
from re import Pattern
from tempfile import NamedTemporaryFile
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    Literal,
    NotRequired,
    TypedDict,
    Unpack,
    cast,
)
from urllib.parse import urljoin
from uuid import UUID
lazy from datetime import date

import botocore.exceptions
import environ
import eyecite
import httpx
import internetarchive as ia
import requests
from asgiref.sync import async_to_sync, sync_to_async
from celery import Task, chain
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile, File
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    IntegrityError,
    transaction,
)
from django.db.models import Prefetch
from django.db.models.query import prefetch_related_objects
from django.utils.timezone import localtime, now
from eyecite.tokenizers import HyperscanTokenizer
from httpx import (
    ConnectError,
    HTTPError,
    HTTPStatusError,
    NetworkError,
    ReadTimeout,
    RemoteProtocolError,
    RequestError,
    Response,
    TimeoutException,
)
from httpx import Response as HttpxResponse
from juriscraper.lib.exceptions import PacerLoginException, ParsingException
from juriscraper.lib.string_utils import CaseNameTweaker, harmonize
from juriscraper.pacer import (
    ACMSAttachmentPage,
    ACMSDocketReport,
    AppellateAttachmentPage,
    AppellateDocketReport,
    AttachmentPage,
    CaseQuery,
    ClaimsRegister,
    DocketReport,
    DownloadConfirmationPage,
    FreeOpinionReport,
    ListOfCreditors,
    PossibleCaseNumberApi,
    ShowCaseDocApi,
)
from juriscraper.pacer.reports import BaseReport
from juriscraper.scotus import (
    SCOTUSDocketReport,
    SCOTUSDocketReportHTM,
    SCOTUSDocketReportHTML,
)
from juriscraper.state.florida import FloridaCase
from juriscraper.state.texas import (
    TexasCaseEvent,
    TexasCaseParty,
    TexasCourtOfCriminalAppealsDocket,
    TexasCourtOfCriminalAppealsScraper,
    TexasSupremeCourtAppellateBrief,
    TexasSupremeCourtCaseEvent,
    TexasSupremeCourtDocket,
    TexasSupremeCourtScraper,
)
from juriscraper.state.texas.common import (
    CourtID,
    CourtType,
    TexasAppellateBrief,
    TexasCaseDocument,
)
from juriscraper.state.texas.court_of_appeals import (
    TexasCourtOfAppealsDocket,
    TexasCourtOfAppealsScraper,
)
from openai import (
    APIConnectionError,
    APIError,
    ConflictError,
    InternalServerError,
    RateLimitError,
)
from pydantic import ValidationError
from redis import ConnectionError as RedisConnectionError
from rest_framework.renderers import JSONRenderer
from sentry_sdk import capture_exception
lazy from juriscraper.scotus.scotus_docket_report_base import (
    Attachment as SCOTUSDocketReportAttachment,
)
lazy from juriscraper.scotus.scotus_docket_report_base import (
    Docket as SCOTUSDocketReportDocket,
)
lazy from juriscraper.scotus.scotus_docket_report_base import (
    DocketEntry as SCOTUSDocketReportDocketEntry,
)

from cl.alerts.tasks import enqueue_docket_alert, send_alert_and_webhook
from cl.alerts.utils import set_skip_percolation_if_parties_data
from cl.celery_init import app
from cl.citations.tasks import (
    find_citations_and_parentheticals_for_opinion_by_pks,
)
from cl.citations.utils import filter_out_non_case_law_citations
from cl.corpus_importer.api_serializers import IADocketSerializer
from cl.corpus_importer.case_name_llm import extract_case_names
from cl.corpus_importer.llm_models import CaseNameExtractionResponse
from cl.corpus_importer.management.utils import TexasDocketMeta
from cl.corpus_importer.state.florida.mergers import FloridaDocketMerger
from cl.corpus_importer.state.ledger import LoadLedger
from cl.corpus_importer.state.loader import LoadPhase, fingerprint
from cl.corpus_importer.state.registry import get_loader
from cl.corpus_importer.state.utils import MergeResult
from cl.corpus_importer.utils import (
    compute_binary_probe_jitter,
    compute_blocked_court_wait,
    compute_next_binary_probe,
    create_docket_entry_sequence_numbers,
    extract_file_name_from_url,
    is_appellate_court,
    is_long_appellate_document_number,
    make_iquery_probing_key,
    mark_ia_upload_needed,
    texas_js_court_id_to_court_id,
    texas_originating_court_to_court_id,
)
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.lib.celery_utils import throttle_task
from cl.lib.courts import find_court_object_by_name
from cl.lib.crypto import sha1
from cl.lib.decorators import retry, time_call
from cl.lib.exceptions import CourtQueryError, IQuerySaveError
from cl.lib.llm import is_content_filter_error
from cl.lib.microservice_utils import (
    doc_page_count_service,
    microservice,
)
from cl.lib.model_helpers import (
    make_texas_docket_number_core,
)
from cl.lib.pacer import (
    get_blocked_status,
    get_first_missing_de_date,
    is_pacer_court_accessible,
    lookup_and_save,
    map_cl_to_pacer_id,
    map_pacer_to_cl_id,
)
from cl.lib.pacer_session import (
    ProxyPacerSession,
    SessionData,
    get_or_cache_pacer_cookies,
    get_pacer_cookie_from_cache,
)
from cl.lib.recap_utils import (
    get_bucket_name,
    get_docket_filename,
    get_document_filename,
)
from cl.lib.redis_utils import delete_redis_semaphore, get_redis_interface
from cl.lib.storage import AWSMediaStorage, read_file_bytes
from cl.people_db.lookup_utils import (
    lookup_judge_by_full_name,
    lookup_judge_by_full_name_and_set_attr,
)
from cl.people_db.models import Attorney, Role
from cl.recap.constants import CR_2017, CR_OLD, CV_2017, CV_2020, CV_OLD
from cl.recap.mergers import (
    add_bankruptcy_data_to_docket,
    add_claims_to_docket,
    add_parties_and_attorneys,
    add_tags_to_objs,
    find_docket_object,
    make_recap_sequence_number,
    merge_pacer_docket_into_cl_docket,
    normalize_long_description,
    normalize_scotus_parties,
    process_case_query_report,
    save_iquery_to_docket,
    update_docket_metadata,
)
from cl.recap.models import (
    PROCESSING_QUEUE_SOURCE,
    UPLOAD_TYPE,
    FjcIntegratedDatabase,
    PacerHtmlFiles,
    ProcessingQueue,
)
from cl.scrapers.models import PACERFreeDocumentLog, PACERFreeDocumentRow
from cl.scrapers.tasks import (
    extract_pdf_document,
    extract_pdf_document_base,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.documents import ESRECAPDocument
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    CaseTransfer,
    ClaimHistory,
    Court,
    Docket,
    DocketEntry,
    Opinion,
    OpinionCluster,
    OriginatingCourtInformation,
    RECAPDocument,
    SCOTUSDocketEntry,
    ScotusDocketMetadata,
    SCOTUSDocument,
    Tag,
    TrialCourtData,
)
from cl.search.state.florida.models import FloridaDocument
from cl.search.state.shared import AbstractStateDocument, CourtRefused
from cl.search.state.texas.models import (
    TexasDocketEntry,
    TexasDocument,
)
from cl.search.tasks import index_docket_parties_in_es, percolate_document
from cl.settings import COURT_REQUEST_USER_AGENT
lazy from cl.audio.models import Audio
lazy from cl.lib.types import TaskData

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")

logger = logging.getLogger(__name__)

env = environ.FileAwareEnv()


def increment_failure_count(obj: Audio | Docket | RECAPDocument) -> None:
    """Increment and save the object's Internet Archive upload failure count."""
    if obj.ia_upload_failure_count is None:
        obj.ia_upload_failure_count = 1
    else:
        obj.ia_upload_failure_count += 1
    obj.save()


def generate_ia_json(
    d_pk: int,
    database: str = "default",
) -> tuple[Docket, str]:
    """Generate JSON for upload to Internet Archive.

    Args:
        d_pk: The PK of the docket to generate JSON for
        database: The name of the database to use for the queries

    Returns:
        A tuple of the docket object requested and a string of json data
        to upload.
    """
    # This is a pretty highly optimized query that minimizes the hits to the DB
    # when generating a docket JSON rendering, regardless of how many related
    # objects the docket has such as docket entries, parties, etc.
    ds = (
        Docket.objects.filter(pk=d_pk)
        .select_related(
            "originating_court_information",
            "bankruptcy_information",
            "idb_data",
        )
        .prefetch_related(
            "panel",
            "parties",
            # Django appears to have a bug where you can't defer a field on a
            # queryset where you prefetch the values. If you try to, it
            # crashes. We should be able to just do the prefetch below like
            # the ones above and then do the defer statement at the end, but
            # that throws an error.
            Prefetch(
                "docket_entries__recap_documents",
                queryset=RECAPDocument.objects.all().defer("plain_text"),
            ),
            Prefetch(
                "claims__claim_history_entries",
                queryset=ClaimHistory.objects.all().defer("plain_text"),
            ),
        )
        .using(database)
    )
    d = ds[0]

    # Prefetching attorneys needs to be done in a second pass where we can
    # access the party IDs identified above. If we don't do it this way, Django
    # generates a bad query that double-joins the attorney table to the role
    # table. See notes in #901. Doing this way makes for a very large query,
    # but one that is fairly efficient since the double-join, while still
    # there, appears to be ignored by the query planner.
    # Do not add a `using` method here, it causes an additional (unnecessary)
    # query to be run. I think this is a Django bug.
    party_ids = [p.pk for p in d.parties.all()]
    attorney_prefetch = Prefetch(
        "parties__attorneys",
        queryset=Attorney.objects.filter(
            roles__docket_id=d_pk, parties__id__in=party_ids
        )
        .distinct()
        .prefetch_related(
            Prefetch(
                # Only roles for those attorneys in the docket.
                "roles",
                queryset=Role.objects.filter(docket_id=d_pk),
            )
        ),
    )
    prefetch_related_objects(
        [d],
        *[
            "parties__party_types__criminal_complaints",
            "parties__party_types__criminal_counts",
            attorney_prefetch,
        ],
    )

    renderer = JSONRenderer()
    json_str = renderer.render(
        IADocketSerializer(d).data,
        accepted_media_type="application/json; indent=2",
    ).decode()
    return d, json_str


@app.task(bind=True, ignore_result=True)
def save_ia_docket_to_disk(self, d_pk: int, output_directory: str) -> None:
    """For each docket given, save it to disk.

    Args:
        self: The celery task
        d_pk: The PK of the docket to serialize to disk
        output_directory: The location to save the docket's JSON
    """
    _, j = generate_ia_json(d_pk)
    with (Path(output_directory) / f"{d_pk}.json").open("w") as f:
        f.write(j)


@app.task(bind=True, ignore_result=True)
def upload_recap_json(self, pk: int, database: str = "default") -> None:
    """Make a JSON object for a RECAP docket and upload it to IA."""
    d, json_str = generate_ia_json(pk, database=database)

    file_name = get_docket_filename(d.court_id, d.pacer_case_id, "json")
    bucket_name = get_bucket_name(d.court_id, d.pacer_case_id)
    responses = upload_to_ia(
        self,
        identifier=bucket_name,
        files={file_name: BytesIO(json_str.encode())},
        title=best_case_name(d),
        collection=settings.IA_COLLECTIONS,
        court_id=d.court_id,
        source_url=f"https://www.courtlistener.com{d.get_absolute_url()}",
        media_type="texts",
        description="This item represents a case in PACER, the U.S. "
        "Government's website for federal case data. This "
        "information is uploaded quarterly. To see our most "
        "recent version please use the source url parameter, "
        "linked below. To see the canonical source for this data, "
        "please consult PACER directly.",
    )
    if responses is None:
        increment_failure_count(d)
        return

    if all(r.ok for r in responses):
        d.ia_upload_failure_count = None
        d.ia_date_first_changed = None
        d.ia_needs_upload = False
        d.filepath_ia_json = (
            f"https://archive.org/download/{bucket_name}/{file_name}"
        )
        d.save()
    else:
        increment_failure_count(d)


async def download_recap_item(
    url: str,
    filename: str,
    clobber: bool = False,
) -> None:
    """Download a RECAP item to ``MEDIA_ROOT/recap/<filename>``.

    Existing files are kept unless ``clobber`` is set. Timeouts, HTTP errors,
    and an existing file are logged rather than raised.
    """
    logger.info("  Getting item at: %s", url)
    location = Path(settings.MEDIA_ROOT) / "recap" / filename
    try:
        if location.is_file() and not clobber:
            raise OSError(f"    IOError: File already exists at {location}")
        async with httpx.AsyncClient(
            follow_redirects=True, http2=True
        ) as client:
            r = await client.get(
                url,
                timeout=60,
                headers={"User-Agent": "Free Law Project"},
            )
        r.raise_for_status()
    except TimeoutException:
        logger.warning("    Timed out attempting to get: %s\n", url)
    except HTTPError as e:
        logger.warning("    Unable to get %s\nException was:\n%s", url, e)
    except OSError as e:
        logger.warning("    %s", e)
    else:
        with NamedTemporaryFile(prefix="recap_download_") as tmp:
            tmp.write(r.content)
            tmp.flush()
            # Successful download. Copy from tmp to the right spot. Note
            # that this will clobber.
            shutil.copyfile(tmp.name, location)


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, RedisConnectionError),
    max_retries=2,
)
def get_and_save_free_document_report(
    self: Task,
    court_id: str,
    start: date,
    end: date,
    log_id: int = 0,
    day_span: int = 1,
) -> tuple[int, int]:
    """Celery task wrapper for get_and_save_free_document_report_base."""
    try:
        return async_to_sync(get_and_save_free_document_report_base)(
            court_id, start, end, log_id, day_span
        )
    except CourtQueryError as exc:
        if self.request.retries == self.max_retries:
            logger.error("%s at %s (%s to %s).", exc, court_id, start, end)
            return PACERFreeDocumentLog.SCRAPE_FAILED, 0
        logger.info(
            "%s at %s (%s to %s). Retrying.", exc, court_id, start, end
        )
        raise self.retry(exc=exc.__cause__, countdown=5)


async def get_and_save_free_document_report_base(
    court_id: str,
    start: date,
    end: date,
    log_id: int = 0,
    day_span: int = 1,
) -> tuple[int, int]:
    """Download the Free document report and save it to the DB.

    Args:
        court_id: A pacer court id.
        start: a date object representing the first day to get results.
        end: a date object representing the last day to get results.
        log_id: a PACERFreeDocumentLog object id
        day_span: how many days each PACER sub-query should cover. Smaller
            values produce more, smaller requests, which is friendlier to proxy
            read timeouts.

    Returns:
        The status code of the scrape
    """
    msg = ""
    try:
        # Cancel fetching on its own event loop, not via a Celery signal in
        # the sync caller. Keep saves outside the timeout to avoid retrying
        # while a storage or database write may still be running.
        async with asyncio.timeout(240):
            session_data = await get_or_cache_pacer_cookies(
                "pacer_scraper",
                username=settings.PACER_USERNAME,
                password=settings.PACER_PASSWORD,
            )
            async with ProxyPacerSession(
                cookies=session_data.cookies,
                username=settings.PACER_USERNAME,
                password=settings.PACER_PASSWORD,
                proxy=session_data.proxy_address,
            ) as s:
                report = FreeOpinionReport(court_id, s)
                await report.query(
                    start, end, sort="case_number", day_span=day_span
                )
    except (
        TypeError,
        HTTPError,
        PacerLoginException,
        ParsingException,
        TimeoutError,
        ValueError,
    ) as exc:
        match exc:
            case TypeError() | ValueError():
                msg = (
                    "TypeError getting free document report results, likely due "
                    "to failure to get Nonce."
                )
            case HTTPError():
                msg = "Unable to get free document report results"
            case TimeoutError():
                msg = "Timed out getting free document report results"
            case PacerLoginException():
                msg = "PacerLoginException while getting free docs"
            case ParsingException():
                if "nonce" in f"{exc}":
                    msg = "Didn't get Nonce"
                elif "XML" in f"{exc}":
                    msg = (
                        "Written opinion reports are blocked. Please "
                        "contact the court director"
                    )
                else:
                    msg = "Unknown parsing error in written opinion report"

        raise CourtQueryError(msg) from exc

    try:
        results = report.data
    except (IndexError, HTTPError) as exc:
        # IndexError: When the page isn't downloaded properly.
        # HTTPError: raise_for_status in parse hit bad status.
        raise CourtQueryError(
            "Unable to parse free document report results"
        ) from exc

    if log_id and not settings.DEVELOPMENT:
        # We only save the html when the script is run automatically every day and
        # not in development environment
        log = await PACERFreeDocumentLog.objects.aget(pk=log_id)
        if hasattr(report, "responses_with_params"):
            for result in report.responses_with_params:
                # FreeOpinionReport now also returns a list of dicts with additional
                # data instead of a list of requests responses. We do this to verify
                # if we have the new version of juriscraper with the new attribute.
                if isinstance(result, dict):
                    response = result.get("response")
                    query_start = result.get("start")
                    query_end = result.get("end")

                    if response and query_start and query_end:
                        pacer_file = await sync_to_async(PacerHtmlFiles)(
                            content_object=log,
                            upload_type=UPLOAD_TYPE.FREE_OPINIONS_REPORT,
                        )
                        await sync_to_async(pacer_file.filepath.save)(
                            f"free_opinions_report_{court_id}_from_{query_start.replace('/', '-')}_to_{query_end.replace('/', '-')}.html",
                            ContentFile(response.text.encode()),
                        )

    document_rows_to_create = []
    for row in results:
        # There is a document without a case number in pacer, skip it (issue #4547)
        if not row["docket_number"]:
            logger.warning(
                "No case number for document, court: %s, date_filed: %s",
                row["court_id"],
                row["date_filed"],
            )
            continue

        document_row = PACERFreeDocumentRow(
            court_id=row["court_id"],
            pacer_case_id=row["pacer_case_id"],
            docket_number=row["docket_number"],
            case_name=row["case_name"],
            date_filed=row["date_filed"],
            pacer_doc_id=row["pacer_doc_id"],
            pacer_seq_no=row["pacer_seq_no"],
            document_number=row["document_number"],
            description=row["description"],
            nature_of_suit=row["nature_of_suit"],
            cause=row["cause"],
        )
        document_rows_to_create.append(document_row)

    # Create PACERFreeDocumentRow in bulk
    await PACERFreeDocumentRow.objects.abulk_create(document_rows_to_create)

    return PACERFreeDocumentLog.SCRAPE_SUCCESSFUL, len(document_rows_to_create)


@app.task(bind=True, max_retries=5, ignore_result=True)
def process_free_opinion_result(
    self,
    row_pk: int,
    court_id: str,
    cnt: CaseNameTweaker,
) -> TaskData | None:
    """Add data from a free opinion report to our DB.

    Args:
        self: The celery task
        row_pk: The pk of the PACERFreeDocumentRow to get
        court_id: The court where the item was found, used for throttling
        cnt: A case name tweaker, since they're expensive to initialize

    Returns:
        a dict containing the free document row, the court id, etc.
    """
    try:
        result = PACERFreeDocumentRow.objects.get(pk=row_pk)
    except PACERFreeDocumentRow.DoesNotExist:
        logger.warning("Unable to find PACERFreeDocumentRow: %s", row_pk)
        self.request.chain = None
        return None

    court = Court.objects.get(pk=map_pacer_to_cl_id(result.court_id))
    result.case_name = harmonize(result.case_name)
    # TODO: Come up with some way to do this that satisfies the type checker
    # pyrefly:ignore[missing-attribute]
    result.case_name_short = cnt.make_case_name_short(result.case_name)

    row_copy = copy.copy(result)
    # If we don't do this, the doc's date_filed becomes the docket's
    # date_filed. Bad.
    delattr(row_copy, "date_filed")
    # If we don't do this, we get the PACER court id and it crashes
    delattr(row_copy, "court_id")
    # If we don't do this, the id of result tries to smash that of the docket.
    delattr(row_copy, "id")
    start_time = now()
    try:
        with transaction.atomic():
            d = lookup_and_save(row_copy, court)
            if not d:
                msg = f"Unable to create docket for {result}"
                logger.error(msg)
                result.error_msg = msg
                result.save()
                self.request.chain = None
                return None
            d.blocked, d.date_blocked = async_to_sync(get_blocked_status)(d)
            async_to_sync(mark_ia_upload_needed)(d, save_docket=False)
            d.save()

            try:
                de, _ = DocketEntry.objects.update_or_create(
                    docket=d,
                    entry_number=result.document_number,
                    defaults={
                        "date_filed": result.date_filed,
                        "description": result.description,
                    },
                )
            except DocketEntry.MultipleObjectsReturned:
                # This shouldn't happen, but sometimes it does. Handle it.
                de = DocketEntry.objects.filter(
                    docket=d, entry_number=result.document_number
                ).earliest("pk")
                de.date_filed = result.date_filed
                de.description = result.description

            # Update the psn if we have a new value
            de.pacer_sequence_number = (
                result.pacer_seq_no or de.pacer_sequence_number
            )
            # When rsn is generated by the free opinion report, it's poor
            # quality (these entries come in isolation). When it is generated
            # by a docket or other source, it tends to be better. Prefer an
            # existing rsn if we have it.
            recap_sequence_number = make_recap_sequence_number(
                result.date_filed, 1
            )
            de.recap_sequence_number = (
                de.recap_sequence_number or recap_sequence_number
            )
            de.save()
            rds = RECAPDocument.objects.filter(
                docket_entry=de,
                document_number=result.document_number,
                attachment_number=None,
            )
            rd_count = rds.count()
            if rd_count == 0:
                rd = RECAPDocument.objects.create(
                    docket_entry=de,
                    document_number=result.document_number,
                    attachment_number=None,
                    pacer_doc_id=result.pacer_doc_id,
                    document_type=RECAPDocument.PACER_DOCUMENT,
                    is_free_on_pacer=True,
                )
                rd_created = True
            else:
                # Could be one item (great!) or more than one (not great).
                # Choose the earliest item and upgrade it.
                rd = rds.earliest("date_created")
                rd.pacer_doc_id = result.pacer_doc_id
                rd.document_type = RECAPDocument.PACER_DOCUMENT
                rd.is_free_on_pacer = True
                rd.save()
                rd_created = False
    except IntegrityError as e:
        msg = f"Raised IntegrityError: {e}"
        logger.error(msg)
        if self.request.retries == self.max_retries:
            result.error_msg = msg
            result.save()
            return None
        raise self.retry(exc=e)
    except DatabaseError as e:
        msg = f"Unable to complete database transaction:\n{e}"
        logger.error(msg)
        result.error_msg = msg
        result.save()
        self.request.chain = None
        return None

    if rd_created:
        newly_enqueued = enqueue_docket_alert(d.pk)
        if newly_enqueued:
            send_alert_and_webhook(d.pk, start_time)

    return {
        "result": result,
        "rd_pk": rd.pk,
        "pacer_court_id": result.court_id,
        # Another source can upload the PDF before the scraper gets here.
        "skip_pdf_download": not rd_created and bool(rd.is_available),
    }


@app.task(
    bind=True,
    autoretry_for=(RequestError, RedisConnectionError),
    max_retries=15,
    interval_start=5,
    interval_step=5,
    ignore_result=True,
)
def get_and_process_free_pdf(
    self: Task,
    data: TaskData,
    row_pk: int,
    court_id: str,
    citation_queue: str | None = None,
) -> TaskData | None:
    """Get a PDF from a PACERFreeDocumentRow object.

    Args:
        self: The celery task
        data: The returned results from the previous task, takes the form
            of:
            {'result': <PACERFreeDocumentRow> object,
             'rd_pk': rd.pk,
             'pacer_court_id': result.court_id,
             'skip_pdf_download': bool}
        row_pk: The PACERFreeDocumentRow operate on
        court_id: The court_id (used for throttling).
        citation_queue: Celery queue for the citation-extraction task the
            RECAPDocument post_save signal enqueues after text extraction. Lets batch
            jobs keep that work off the default queue.
    """
    if data is None:
        return None
    result = data["result"]
    rd = RECAPDocument.objects.get(pk=data["rd_pk"])

    if data.get("skip_pdf_download"):
        # We already have the PDF. The opinion import extracts its own text.
        return {"result": result, "rd_pk": rd.pk}

    # Check court connectivity, if fails retry the task, hopefully, it'll be
    # retried in a different not blocked node
    if not is_pacer_court_accessible(rd.docket_entry.docket.court_id):
        if self.request.retries == self.max_retries:
            msg = f"Blocked by court: {rd.docket_entry.docket.court_id}"
            logger.warning(msg)
            self.request.chain = None
            return None
        raise self.retry()

    cookies_data = async_to_sync(get_or_cache_pacer_cookies)(
        "pacer_scraper",
        username=settings.PACER_USERNAME,
        password=settings.PACER_PASSWORD,
    )
    try:
        r, r_msg = async_to_sync(download_pacer_pdf_by_rd)(
            rd.pk,
            result.pacer_case_id,
            result.pacer_doc_id,
            cookies_data,
            de_seq_num=rd.docket_entry.pacer_sequence_number,
        )
    except HTTPStatusError as exc:
        if exc.response.status_code in [
            HTTPStatus.INTERNAL_SERVER_ERROR,
            HTTPStatus.GATEWAY_TIMEOUT,
        ]:
            msg = (
                "Ran into HTTPError while getting PDF: "
                f"{exc.response.status_code}."
            )
            if self.request.retries == self.max_retries:
                logger.error(msg)
                self.request.chain = None
                return None
            logger.info(f"{msg} Retrying.")  # noqa: G004
            raise self.retry(exc=exc)
        msg = (
            "Ran into unknown HTTPError while getting PDF: "
            f"{exc.response.status_code}. Aborting."
        )
        logger.error(msg)
        self.request.chain = None
        return None
    except PacerLoginException as exc:
        msg = "PacerLoginException while getting free docs."
        logger.info(f"{msg} Retrying.")  # noqa: G004
        # Refresh cookies before retrying
        async_to_sync(get_or_cache_pacer_cookies)(
            "pacer_scraper",
            username=settings.PACER_USERNAME,
            password=settings.PACER_PASSWORD,
            refresh=True,
        )
        raise self.retry(exc=exc)
    except (ReadTimeout, RequestError) as exc:
        msg = "Request exception getting free PDF"
        if self.request.retries == self.max_retries:
            logger.warning(msg)
            self.request.chain = None
            return None
        logger.info(f"{msg} Retrying.")  # noqa: G004
        raise self.retry(exc=exc)

    pdf_bytes = None
    if r:
        pdf_bytes = r.content
    attachment_number = 0  # Always zero for free opinions
    success, msg = async_to_sync(update_rd_metadata)(
        rd.pk,
        pdf_bytes,
        r_msg,
        result.court_id,
        result.pacer_case_id,
        result.pacer_doc_id,
        result.document_number,
        attachment_number,
    )

    if success is False:
        PACERFreeDocumentRow.objects.filter(pk=row_pk).update(error_msg=msg)
        self.request.chain = None
        return None

    rd.refresh_from_db()
    rd.is_free_on_pacer = True
    rd.save()

    # Get the data temporarily. OCR is done for all nightly free
    # docs in a separate batch, but may as well do the easy ones.
    async_to_sync(extract_pdf_document_base)(
        rd.pk,
        ocr_available=False,
        check_if_needed=False,
        citation_queue=citation_queue,
    )
    return {"result": result, "rd_pk": rd.pk}


class OverloadedException(Exception):
    """Raised when the Internet Archive's S3 API is overloaded."""


@app.task(bind=True)
def upload_pdf_to_ia(self: Task, rd_pk: int) -> None:
    """Upload a RECAP document's PDF to the Internet Archive.

    On success, the archive URL is saved on the document and its failure
    count is cleared. On failure, its failure count is incremented.
    """
    rd = RECAPDocument.objects.get(pk=rd_pk)
    d = rd.docket_entry.docket
    file_name = get_document_filename(
        d.court_id,
        d.pacer_case_id,
        rd.document_number,
        rd.attachment_number or 0,
    )
    bucket_name = get_bucket_name(d.court_id, d.pacer_case_id)
    responses = upload_to_ia(
        self,
        identifier=bucket_name,
        files={file_name: rd.filepath_local},
        title=best_case_name(d),
        collection=settings.IA_COLLECTIONS,
        court_id=d.court_id,
        source_url=f"https://www.courtlistener.com{rd.get_absolute_url()}",
        media_type="texts",
        description="This item represents a case in PACER, the U.S. "
        "Government's website for federal case data. If you wish "
        "to see the entire case, please consult PACER directly.",
    )
    if responses is None:
        increment_failure_count(rd)
        return

    if all(r.ok for r in responses):
        rd.ia_upload_failure_count = None
        rd.filepath_ia = (
            f"https://archive.org/download/{bucket_name}/{file_name}"
        )
        rd.save()
    else:
        increment_failure_count(rd)


access_key = settings.IA_ACCESS_KEY
secret_key = settings.IA_SECRET_KEY
ia_session = ia.get_session(
    {"s3": {"access": access_key, "secret": secret_key}}
)


def upload_to_ia(
    self: Task,
    identifier: str,
    files: str | list[str] | list[BytesIO] | dict[str, BytesIO],
    title: str,
    collection: list[str],
    court_id: str,
    source_url: str,
    media_type: str,
    description: str,
) -> list[requests.Response] | None:
    """Upload an item and its files to the Internet Archive.

    On the Internet Archive there are Items and files. Items have a global
    identifier, and files go inside the item:

        https://internetarchive.readthedocs.io/en/latest/items.html

    This function mirrors the IA library's similar upload function,
    but builds in retries and various assumptions that make
    sense. Note that according to emails with IA staff, it is best to
    maximize the number of files uploaded to an Item at a time, rather
    than uploading each file in a separate go.

    Args:
        self: The celery task
        identifier: The global identifier within IA for the item you wish to
            work with.
        files: This is a weird parameter from the IA library. It can accept:
            - str: A path to the file to upload
            - list: A list of paths to files or of file objects
            - dict: A filename to file object/path mapping. It's unclear if a list of
            these can be provided as an argument!
        title: The title of the item in IA
        collection: The collection to add the item to in IA
        court_id: The court ID info for the item
        source_url: A URL link where the item can found
        media_type: The IA mediatype value for the item
        description: A description of the item

    Returns:
        List of response objects, one per file, or None if an error
        occurred.
        list or None
    """
    try:
        # Before pushing files, check if the endpoint is overloaded. This is
        # lighter-weight than attempting a document upload off the bat.
        if ia_session.s3_is_overloaded(identifier, access_key):
            raise OverloadedException("S3 is currently overloaded.")
    except OverloadedException as exc:
        # Overloaded: IA wants us to slow down.
        if self.request.retries == self.max_retries:
            # Give up for now. It'll get done next time cron is run.
            return None
        raise self.retry(exc=exc)
    logger.info(
        "Uploading file to Internet Archive with identifier: %s and files %s",
        identifier,
        files,
    )
    try:
        item = ia_session.get_item(identifier)
        responses = cast(
            "list[requests.Response]",
            item.upload(
                files=files,
                metadata={
                    "title": title,
                    "collection": collection,
                    "contributor": '<a href="https://free.law">Free Law Project</a>',
                    "court": court_id,
                    "source_url": source_url,
                    "language": "eng",
                    "mediatype": media_type,
                    "description": description,
                    "licenseurl": "https://www.usa.gov/government-works",
                },
                queue_derive=False,
                verify=True,
            ),
        )
    except ExpatError as exc:
        # ExpatError: The syntax of the XML file that's supposed to be returned
        #             by IA is bad (or something).
        if self.request.retries == self.max_retries:
            # Give up for now. It'll get done next time cron is run.
            return None
        raise self.retry(exc=exc)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in [
            HTTPStatus.FORBIDDEN,  # Can't access bucket, typically.
            HTTPStatus.BAD_REQUEST,  # Corrupt PDF, typically.
        ]:
            return [exc.response]
        if self.request.retries == self.max_retries:
            # This exception is also raised when the endpoint is
            # overloaded, but doesn't get caught in the
            # OverloadedException below due to multiple processes
            # running at the same time. Just give up for now.
            return None
        raise self.retry(exc=exc)
    except (requests.Timeout, requests.RequestException) as exc:
        logger.warning(
            "Timeout or unknown RequestException. Unable to upload "
            "to IA. Trying again if retries not exceeded: %s",
            identifier,
        )
        if self.request.retries == self.max_retries:
            # Give up for now. It'll get done next time cron is run.
            return None
        raise self.retry(exc=exc)
    except FileNotFoundError:
        # For some reason the file path is populated but no good. No point in
        # retrying. Just abort.
        return None
    logger.info(
        "Item uploaded to IA with responses %s",
        [r.status_code for r in responses],
    )
    return responses


@app.task
def mark_court_done_on_date(log_id: int, status: int) -> int | None:
    """Set a free document log's status and completion date.

    Returns:
        The status, or None if the log doesn't exist.
    """
    try:
        doc_log = PACERFreeDocumentLog.objects.get(pk=log_id)
    except PACERFreeDocumentLog.DoesNotExist:
        return None
    else:
        doc_log.status = status
        doc_log.date_completed = now()
        doc_log.save()

    return status


@app.task(ignore_result=True)
def delete_pacer_row(data: TaskData, pk: int) -> list[int]:
    """Delete a free document row, if it still exists.

    Returns:
        A list holding the RECAP document PK from ``data``.
    """
    try:
        PACERFreeDocumentRow.objects.get(pk=pk).delete()
    except PACERFreeDocumentRow.DoesNotExist:
        pass
    return [data["rd_pk"]]


def make_fjc_idb_lookup_params(
    item: FjcIntegratedDatabase,
) -> dict[str, str | None]:
    """Given an IDB row, generate good params for looking up that item in the PossibleCaseNumberApi.

    Args:
        item: The FjcIntegratedDatabase row you wish to work with.

    Returns:
        A dict with params you can pass to get_pacer_case_id_and_title.
    """
    params = {
        "office_number": item.office if item.office else None,
    }
    if item.plaintiff or item.defendant:
        # Note that criminal data lacks plaintiff or defendant info in IDB. We
        # could try using "United States" as the plaintiff, but in many cases
        # the plaintiff takes the form of a state. E.g. "Arizona, State of v.
        # Luenig". For a random sample, see:
        # https://www.courtlistener.com/?q=docketNumber%3Acr+AND+-case_name%3Aunited&type=r&order_by=random_123+desc.
        # ∴ not much we can do here for criminal cases
        params["case_name"] = f"{item.plaintiff} v. {item.defendant}"

    if item.dataset_source in [CR_2017, CR_OLD]:
        if item.multidistrict_litigation_docket_number:
            params["docket_number_letters"] = "md"
        else:
            params["docket_number_letters"] = "cr"
    elif item.dataset_source in [CV_2017, CV_2020, CV_OLD]:
        params["docket_number_letters"] = "cv"
    return params


@app.task(
    bind=True,
    autoretry_for=(RedisConnectionError,),
    max_retries=5,
    interval_start=5 * 60,
    interval_step=10 * 60,
    ignore_results=True,
)
def get_pacer_case_id_and_title(
    self: Task,
    pass_through: Any,
    docket_number: str,
    court_id: str,
    session_data: SessionData | None = None,
    user_pk: int | None = None,
    case_name: str | None = None,
    office_number: str | None = None,
    docket_number_letters: str | None = None,
) -> TaskData | None:
    """Celery task wrapper for get_pacer_case_id_and_title_base."""
    try:
        return async_to_sync(get_pacer_case_id_and_title_base)(
            pass_through,
            docket_number,
            court_id,
            session_data,
            user_pk,
            case_name,
            office_number,
            docket_number_letters,
        )
    except CourtQueryError as exc:
        if self.request.retries == self.max_retries:
            logger.warning("%s", exc)
            self.request.chain = None
            return None
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)


async def get_pacer_case_id_and_title_base(
    pass_through: Any,
    docket_number: str,
    court_id: str,
    session_data: SessionData | None = None,
    user_pk: int | None = None,
    case_name: str | None = None,
    office_number: str | None = None,
    docket_number_letters: str | None = None,
) -> TaskData | None:
    """Get the pacer_case_id and title values for a district court docket.

    Use heuristics to disambiguate the results.

    office_number and docket_number_letters are only needed when they are not
    already part of the docket_number passed in. Multiple parameters are needed
    here to allow flexibility when using this API. Some sources, like the IDB,
    have this data all separated out, so it helps not to try to recreate docket
    numbers from data that comes all pulled apart.

    Args:
        pass_through: This data will be passed through as a key to the
            returned dict for downstream tasks to receive.
        docket_number: The docket number to look up. This is a flexible
            field that accepts a variety of docket number styles.
        court_id: The CourtListener court ID for the docket number
        session_data: A SessionData object containing the session's cookies
            and proxy.
        user_pk: The PK of a user making the request. This can be provided
            instead of the cookies parameter. If so, this will get the user's cookies
            from redis instead of passing them in as an argument.
        case_name: The case name to use for disambiguation. Disambiguation
            is done in Juriscraper using edit distance.
        office_number: The number (or letter) where the case took place.
            Typically, this is in the beginning of the docket number before the colon.
            This will be used for disambiguation. If you passed it as part of the
            docket number, it is not needed here.
        docket_number_letters: These are the letters, (cv, cr, md, etc.)
            that may appear in a docket number. This is used for disambiguation. If
            you passed these letters in the docket number, you do not need to pass
            these letters again here.

    Returns:
        The dict formed by the PossibleCaseNumberApi lookup if a good
        value is identified, else None. The dict takes the form of:
        {
            'docket_number': force_unicode(node.xpath('./@number')[0]),
            'pacer_case_id': force_unicode(node.xpath('./@id')[0]),
            'title': force_unicode(node.xpath('./@title')[0]),
            'pass_through': pass_through,
        }
    """
    logger.info(
        "Getting pacer_case_id for docket_number %s in court %s",
        docket_number,
        court_id,
    )

    if not session_data:
        if not user_pk:
            raise Exception(
                "user_pk is unavailable, cookies cannot be retrieved from cache"
            )
        session_data = await get_pacer_cookie_from_cache(user_pk)
        if not session_data:
            raise Exception("Cookies not available in cache")

    s = ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    )
    report = PossibleCaseNumberApi(map_cl_to_pacer_id(court_id), s)

    msg = ""
    try:
        async with s:
            await report.query(docket_number)
    except (HTTPError, PacerLoginException) as exc:
        match exc:
            case HTTPError():
                msg = (
                    "Network error while running possible case number query on: "
                    "%s.%s"
                )
            case PacerLoginException():
                msg = (
                    "PacerLoginException while running possible case number query "
                    "on: %s.%s"
                )

        raise CourtQueryError(msg % (court_id, docket_number)) from exc

    try:
        result = report.data(
            case_name=case_name,
            office_number=office_number,
            docket_number_letters=docket_number_letters,
        )
        if result is not None:
            result["pass_through"] = pass_through
        return result
    except ParsingException:
        return None


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, HTTPError),
    max_retries=5,
    interval_start=5 * 60,
    interval_step=10 * 60,
    ignore_result=True,
)
def do_case_query_by_pacer_case_id(
    self: Task,
    data: TaskData,
    court_id: str,
    session_data: SessionData,
    tag_names: list[str] | None = None,
) -> TaskData | None:
    """Celery task wrapper for do_case_query_by_pacer_case_id_base."""
    result = async_to_sync(do_case_query_by_pacer_case_id_base)(
        data, court_id, session_data, tag_names
    )
    if result is None:
        self.request.chain = None
    return result


async def do_case_query_by_pacer_case_id_base(
    data: TaskData,
    court_id: str,
    session_data: SessionData,
    tag_names: list[str] | None = None,
) -> TaskData | None:
    """Run a case query (iquery.pl) query on a case and save the data.

    Args:
        data: A dict containing at least the following: {
            'pacer_case_id': The internal pacer case ID for the item.
            }
        court_id: A courtlistener court ID
        session_data: A SessionData object containing the session's cookies
            and proxy.
        tag_names: A list of tag names to associate with the docket when
            saving it in the DB.

    Returns:
        A dict with the pacer_case_id and docket_pk values.
    """
    if data is None:
        logger.info("Empty data argument. Exiting.")
        return None

    s = ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    )
    pacer_case_id = data.get("pacer_case_id")
    report = CaseQuery(map_cl_to_pacer_id(court_id), s)
    logger.info("Querying docket report %s.%s", court_id, pacer_case_id)
    try:
        d = await Docket.objects.aget(
            pacer_case_id=pacer_case_id, court_id=court_id
        )
    except Docket.DoesNotExist:
        d = None
    except Docket.MultipleObjectsReturned:
        d = None

    async with s:
        await report.query(pacer_case_id)
    docket_data = report.data
    logger.info(
        "Querying and parsing complete for %s.%s", court_id, pacer_case_id
    )

    if not docket_data:
        logger.info("No valid docket data for %s.%s", court_id, pacer_case_id)
        return None

    # Merge the contents into CL.
    if d is None:
        d = await find_docket_object(
            court_id,
            pacer_case_id,
            docket_data["docket_number"],
            docket_data.get("federal_defendant_number"),
            docket_data.get("federal_dn_judge_initials_assigned"),
            docket_data.get("federal_dn_judge_initials_referred"),
        )

    if d is None:
        raise ParsingException("Unable to find or create the docket.")
    d.add_recap_source()
    await update_docket_metadata(d, docket_data)
    await d.asave()

    await add_tags_to_objs(tag_names, [d])

    # Add the HTML to the docket in case we need it someday.
    pacer_file = await sync_to_async(PacerHtmlFiles)(
        content_object=d, upload_type=UPLOAD_TYPE.CASE_REPORT_PAGE
    )
    await sync_to_async(
        pacer_file.filepath.save
    )(
        "case_report.html",  # We only care about the ext w/S3PrivateUUIDStorageTest
        ContentFile(report.response.text.encode()),
    )

    logger.info("Created/updated docket: %s", d)
    return {
        "pacer_case_id": pacer_case_id,
        "docket_pk": d.pk,
    }


@app.task(bind=True, ignore_result=True)
def filter_docket_by_tags(
    self: Task,
    data: dict[Any, Any] | None,
    tags: list[str] | None,
    court_id: str,
) -> dict[Any, Any] | None:
    """Stop the chain if the docket that'll be updated is already tagged.

    This is useful for if you're running a bulk download a second time and want
    to avoid downloading items you already purchased in the previous run.

    Args:
        self: The celery task
        data: The data from the previous task in the chain
        tags: A list of tag names.
        court_id: The CL court ID for the item.

    Returns:
        None if a tagged docket is found, else passes through the data
        parameter.
    """
    if data is None:
        logger.info("Empty data argument. Terminating chains and exiting.")
        self.request.chain = None
        return None

    ds = Docket.objects.filter(
        pacer_case_id=data["pacer_case_id"],
        court_id=court_id,
        tags__name__in=tags,
    ).distinct()

    count = ds.count()
    if count > 0:
        logger.info(
            "Found %s dockets that were already tagged for "
            "pacer_case_id '%s', court_id '%s'. Aborting chain",
            count,
            data["pacer_case_id"],
            court_id,
        )
        self.request.chain = None
        return None
    return data


async def query_case_query_report(
    court_id: str, pacer_case_id: str
) -> tuple[dict[str, Any], str]:
    """Query the iquery page for a given PACER case ID.

    Args:
        court_id: A CL court ID where we'll look things up.
        pacer_case_id: The Pacer Case ID to lookup.

    Returns:
        A two tuple, the report data and the report HTML text.
    """
    session_data = await get_or_cache_pacer_cookies(
        "pacer_scraper",
        settings.PACER_USERNAME,
        password=settings.PACER_PASSWORD,
    )
    async with ProxyPacerSession(
        cookies=session_data.cookies,
        username=settings.PACER_USERNAME,
        password=settings.PACER_PASSWORD,
        proxy=session_data.proxy_address,
    ) as s:
        report = CaseQuery(map_cl_to_pacer_id(court_id), s)
        await report.query(pacer_case_id)
        if report.response is None:
            raise ParsingException("The case query returned no response.")
        return report.data, report.response.text


def make_docket_by_iquery_base(
    self: Task,
    court_id: str,
    pacer_case_id: str,
    using: str = "default",
    tag_names: list[str] | None = None,
    log_results_redis: bool = False,
    skip_iquery_sweep: bool = False,
) -> int | None:
    """Using the iquery endpoint, create or update a docket.

    Args:
        self: The celery task
        court_id: A CL court ID where we'll look things up
        pacer_case_id: The pacer_case_id to use to look up the case
        using: The database to use for the docket lookup
        tag_names: A list of strings that should be added to the docket as
            tags
        log_results_redis: Log results in redis for the ready mix project
        skip_iquery_sweep: Whether to avoid triggering the iquery sweep
            signal. Useful for ignoring reports added by the probe daemon or the iquery
            sweep itself.

    Returns:
        None if failed, else the ID of the created/updated docket
    """
    try:
        report_data, report_text = async_to_sync(query_case_query_report)(
            court_id, pacer_case_id
        )
    except HTTPError as exc:
        logger.warning(
            "Timeout or unknown RequestException on iquery crawl. "
            "Trying again if retries not exceeded."
        )
        if self.request.retries == self.max_retries:
            return None
        raise self.retry(exc=exc)

    r = get_redis_interface("CACHE")
    if not report_data:
        logger.info(
            "No valid data found in iquery page for %s.%s",
            court_id,
            pacer_case_id,
        )
        if log_results_redis:
            # Increase iquery_empty_results for this court in Redis
            r.hincrby("iquery_empty_results", court_id, 1)
        return None

    if log_results_redis:
        # Restart iquery_empty_results if got a valid iquery page.
        r.hset("iquery_empty_results", court_id, 0)

    d = async_to_sync(find_docket_object)(
        court_id,
        pacer_case_id,
        report_data["docket_number"],
        report_data.get("federal_defendant_number"),
        report_data.get("federal_dn_judge_initials_assigned"),
        report_data.get("federal_dn_judge_initials_referred"),
        using=using,
    )

    d.pacer_case_id = pacer_case_id
    d.add_recap_source()
    try:
        return save_iquery_to_docket(
            report_data,
            report_text,
            d,
            tag_names,
            skip_iquery_sweep=skip_iquery_sweep,
        )
    except IQuerySaveError as exc:
        if self.request.retries == self.max_retries:
            logger.warning("%s", exc)
            return None
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)


# Retry 10 times. First one after 1m, then again every 5 minutes.
@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, RedisConnectionError),
    max_retries=10,
    interval_start=1 * 60,
    interval_step=5 * 60,
    ignore_result=True,
)
def make_docket_by_iquery(
    self: Task,
    court_id: str,
    pacer_case_id: str,
    using: str = "default",
    tag_names: list[str] | None = None,
    log_results_redis: bool = False,
    skip_iquery_sweep: bool = True,
) -> int | None:
    """make_docket_by_iquery_base wrapper without throttling for its use in bulk imports to avoid Celery runaways when used in combination with CeleryThrottle.

    Args:
        self: The celery task
        court_id: A CL court ID where we'll look things up
        pacer_case_id: The pacer_case_id to use to look up the case
        using: The database to use for the docket lookup
        tag_names: A list of strings that should be added to the docket as
            tags
        log_results_redis: Log results in redis for the ready mix project
        skip_iquery_sweep: Whether to avoid triggering the iquery sweep
            signal. Useful for ignoring reports added by the probe daemon or the iquery
            sweep itself.

    Returns:
        None if failed, else the ID of the created/updated docket
    """
    return make_docket_by_iquery_base(
        self,
        court_id,
        pacer_case_id,
        using,
        tag_names,
        log_results_redis,
        skip_iquery_sweep,
    )


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, RedisConnectionError),
    max_retries=10,
    interval_start=1 * 60,
    interval_step=5 * 60,
    ignore_result=True,
)
@throttle_task(settings.IQUERY_COURT_RATE, key="court_id")
def make_docket_by_iquery_sweep(
    self: Task,
    court_id: str,
    pacer_case_id: str,
    using: str = "default",
    tag_names: list[str] | None = None,
    log_results_redis: bool = False,
    skip_iquery_sweep: bool = False,
) -> int | None:
    """make_docket_by_iquery_base wrapper with court throttling for its use in the iquery sweep signal.

    Args:
        self: The celery task
        court_id: A CL court ID where we'll look things up
        pacer_case_id: The pacer_case_id to use to look up the case
        using: The database to use for the docket lookup
        tag_names: A list of strings that should be added to the docket as
            tags
        log_results_redis: Log results in redis for the ready mix project
        skip_iquery_sweep: Whether to avoid triggering the iquery sweep
            signal. Useful for ignoring reports added by the probe daemon or the iquery
            sweep itself.

    Returns:
        None if failed, else the ID of the created/updated docket
    """
    return make_docket_by_iquery_base(
        self,
        court_id,
        pacer_case_id,
        using,
        tag_names,
        log_results_redis,
        skip_iquery_sweep,
    )


@retry((TimeoutException, PacerLoginException), tries=3, delay=0.25, backoff=1)
def query_iquery_page(
    court_id: str, pacer_case_id: str
) -> None | tuple[dict[str, Any], str]:
    """A small wrapper to query the iquery page for a given PACER case ID to support retries via the @retry decorator in case of a failure.

    Args:
        court_id: A CL court ID where we'll look things up.
        pacer_case_id: The Pacer Case ID to lookup.

    Returns:
        A two tuple, False and None if not a valid report or the report data
        and the report HTML text.
    """
    report_data, report_text = async_to_sync(query_case_query_report)(
        court_id, pacer_case_id
    )
    if not report_data:
        logger.info(
            "No valid data found in iquery page for %s.%s",
            court_id,
            pacer_case_id,
        )
        return None
    return report_data, report_text


@app.task(
    bind=True,
    ignore_result=True,
)
def probe_or_scrape_iquery_pages(
    self: Task,
    court_id: str,
    latest_know_case_id_db: str | None,
    testing: bool = False,
) -> None:
    """Using the iquery endpoint, to perform forward probing and retrieve the highest watermark we can scrape. Or perform a fixed sweep in case the court hasn't caught up yet.

    Args:
        self: The celery task
        court_id: A CL court ID where we'll look things up.
        latest_know_case_id_db: The latest known pacer case ID from DB if available.
        testing: A boolean indicating whether this was called from tests.
    """
    from cl.corpus_importer.signals import (
        update_latest_case_id_and_schedule_iquery_sweep,
    )

    r = get_redis_interface("CACHE")
    probe_iteration = 1
    latest_match = 0
    probe_offset = 0
    highest_known_pacer_case_id = int(
        r.hget("iquery:highest_known_pacer_case_id", court_id) or 0
    )

    # latest_known_case_id_db represents the latest known PACER case ID from a
    # court. If it's greater than the current highest_known_pacer_case_id in
    # Redis, we can conclude that the court hasn't caught up yet. In this
    # scenario, instead of performing the regular exploration mode which can be
    # slow we can switch to a fixed sweep mode. This mode will process
    # IQUERY_FIXED_SWEEP case IDs per cycle and update the
    # highest_known_pacer_case_id so the scraper can continue progressing at
    # a fixed pace each cycle until
    # highest_known_pacer_case_id + settings.IQUERY_FIXED_SWEEP is equal to or
    # greater than latest_known_case_id_db.
    # Note that including settings.IQUERY_FIXED_SWEEP in the comparison is important
    # so that the fixed sweep mode runs only up to latest_known_case_id_db.
    # Otherwise, we might miss a few cases during the transition from fixed sweep
    # back to regular exploration mode.
    do_fixed_sweep = (
        (
            highest_known_pacer_case_id + settings.IQUERY_FIXED_SWEEP
            < int(latest_know_case_id_db)
        )
        if latest_know_case_id_db
        else False
    )
    # Avoid random jitter when performing a fixed sweep.
    jitter = 0 if do_fixed_sweep else compute_binary_probe_jitter(testing)
    reports_data = []
    found_match = False
    pacer_case_id_to_lookup = highest_known_pacer_case_id
    # In fixed sweep mode, probing is not required, but we perform one iteration
    # just to verify that the court is not down or that we haven't been blocked.
    probe_iteration_limit = (
        1 if do_fixed_sweep else settings.IQUERY_PROBE_MAX_OFFSET
    )
    while probe_offset + jitter < probe_iteration_limit:
        pacer_case_id_to_lookup, probe_offset = compute_next_binary_probe(
            highest_known_pacer_case_id, probe_iteration, jitter
        )
        probe_iteration += 1
        try:
            report = query_iquery_page(court_id, str(pacer_case_id_to_lookup))
        except TimeoutException:
            logger.warning(
                "The court %s website is probably down. Aborting the probe task.",
                court_id,
            )
            break

        except RequestError as exc:
            logger.warning(
                "Network error probing iquery for %s. Aborting the probe task: %s",
                court_id,
                exc,
            )
            delete_redis_semaphore("CACHE", make_iquery_probing_key(court_id))
            return

        except HTTPStatusError:
            # Set expiration accordingly and value to 2 to difference from
            # other waiting times.
            court_blocked_attempts = r.incr(
                f"iquery:court_blocked_attempts:{court_id}"
            )
            if (
                court_blocked_attempts
                > settings.IQUERY_COURT_BLOCKED_MAX_ATTEMPTS
            ):
                court_blocked_time, total_accumulated_time = (
                    compute_blocked_court_wait(court_blocked_attempts - 1)
                )
                logger.error(
                    "The court %s has blocked the iquery page probing "
                    "for around %s hours.",
                    court_id,
                    total_accumulated_time / 3600,
                )
                # Restart court_blocked attempts.
                r.set(f"iquery:court_blocked_attempts:{court_id}", 0)
                r.set(
                    f"iquery:court_wait:{court_id}",
                    settings.IQUERY_COURT_BLOCKED_WAIT,
                    ex=settings.IQUERY_COURT_BLOCKED_WAIT,
                )
            else:
                next_blocked_court_wait, _ = compute_blocked_court_wait(
                    court_blocked_attempts
                )
                r.set(
                    f"iquery:court_wait:{court_id}",
                    next_blocked_court_wait,
                    ex=next_blocked_court_wait,
                )
                logger.warning(
                    "HTTPError occurred when crawling iquery. The court %s website "
                    "is probably down or has blocked us. Abort probing for %s hours ",
                    court_id,
                    next_blocked_court_wait / 3600,
                )
            delete_redis_semaphore("CACHE", make_iquery_probing_key(court_id))
            return

        if report is not None:
            # Find and update/store the Docket.
            reports_data.append(
                (pacer_case_id_to_lookup, report[0], report[1])
            )
            latest_match = pacer_case_id_to_lookup
            found_match = True
            # Restart court_blocked_attempts and court_empty_probe_attempts.
            r.set(f"iquery:court_blocked_attempts:{court_id}", 0)
            r.set(f"iquery:court_empty_probe_attempts:{court_id}", 0)
        elif found_match:
            # If a match has been found and this is a blank hit, abort it.
            break

    if latest_match > highest_known_pacer_case_id and testing:
        # For testing purposes update iquery:test_highest_known_pacer_case_id
        r.hset(
            "iquery:test_highest_known_pacer_case_id", court_id, latest_match
        )

    if do_fixed_sweep:
        # The court hasn't caught up; perform a fixed sweep.
        logger.info(
            "Scheduling a fixed sweep for court %s — case IDs from %s to %s.",
            court_id,
            highest_known_pacer_case_id,
            highest_known_pacer_case_id + settings.IQUERY_FIXED_SWEEP,
        )
        update_latest_case_id_and_schedule_iquery_sweep(
            None,
            court_id,
            highest_known_pacer_case_id + settings.IQUERY_FIXED_SWEEP,
        )
        delete_redis_semaphore("CACHE", make_iquery_probing_key(court_id))
        return

    if not reports_data:
        today = localtime().weekday()
        # Only increment court_empty_probe_attempts if today is not
        # Saturday (5) or Sunday (6). Courts usually don't publish on weekends,
        # so this prevents logging courts as stuck due to this expected behavior.
        if today in [5, 6]:
            logger.info(
                "Ignoring empty probe over the weekend for court %s - case IDs from %s to %s.",
                court_id,
                str(highest_known_pacer_case_id),
                str(pacer_case_id_to_lookup),
            )
        else:
            logger.info(
                "No cases were found during this probe for court %s - case IDs from %s to %s.",
                court_id,
                str(highest_known_pacer_case_id),
                str(pacer_case_id_to_lookup),
            )
            court_empty_probe_attempts = r.incr(
                f"iquery:court_empty_probe_attempts:{court_id}"
            )
            # Compute the duration of empty probes in hours based on the number
            # of court_empty_probe_attempts and the current IQUERY_PROBE_WAIT
            # interval
            empty_probes_hours = (
                court_empty_probe_attempts * settings.IQUERY_PROBE_WAIT
            ) / 3600
            court_empty_probe_limit_hours = (
                settings.IQUERY_EMPTY_PROBES_LIMIT_HOURS.get(
                    court_id,
                    settings.IQUERY_EMPTY_PROBES_LIMIT_HOURS["default"],
                )
            )
            if empty_probes_hours >= court_empty_probe_limit_hours:
                logger.error(
                    "Court %s has accumulated many probe attempts over "
                    "approximately %s hours. It appears the probe may be stuck; "
                    "manual intervention may be required.",
                    court_id,
                    court_empty_probe_limit_hours,
                )
                # Restart court_blocked_attempts to avoid continue logging the
                # error on next iterations.
                r.set(f"iquery:court_empty_probe_attempts:{court_id}", 0)
                # Add a court wait time of one hour so the problem can be
                # manually handled.
                r.set(
                    f"iquery:court_wait:{court_id}",
                    3600,
                    ex=3600,
                )

    # Process all the reports retrieved during the probing.
    # Avoid triggering the iQuery sweep signal except for the latest hit.
    skip_iquery_sweep = True
    for index, report_content in enumerate(reports_data):
        pacer_case_id, report_data, report_text = report_content
        if index == len(reports_data) - 1:
            # Only trigger the sweep signal on the last hit.
            skip_iquery_sweep = False
        try:
            process_case_query_report(
                court_id,
                pacer_case_id=str(pacer_case_id),
                report_data=report_data,
                report_text=report_text,
                skip_iquery_sweep=skip_iquery_sweep,
            )
        except IntegrityError:
            # Individual IntegrityError retries failed for the report. Log the
            # error and try the next report.
            logger.error(
                "IntegrityError occurred when processing iquery page for "
                "court: %s and pacer_case_id: %s",
                court_id,
                pacer_case_id,
            )
            continue
    delete_redis_semaphore("CACHE", make_iquery_probing_key(court_id))


class DocketReportQueryParams(TypedDict):
    """A structured representation of optional keyword arguments.

    For usage see DocketReport.query()
    """

    date_range_type: NotRequired[Literal["Filed", "Entered"]]
    date_start: NotRequired[date | None]
    date_end: NotRequired[date | None]
    doc_num_start: NotRequired[str | int | None]
    doc_num_end: NotRequired[str | int | None]
    show_parties_and_counsel: NotRequired[bool]
    show_terminated_parties: NotRequired[bool]
    show_list_of_member_cases: NotRequired[bool]
    include_pdf_headers: NotRequired[bool]
    show_multiple_docs: NotRequired[bool]
    output_format: NotRequired[Literal["html", "pdf"]]
    order_by: NotRequired[Literal["date", "-date", "document_number"]]


# Retry 10 times. First one after 1m, then again every 5 minutes.
@app.task(
    bind=True,
    autoretry_for=(PacerLoginException,),
    max_retries=10,
    interval_start=1 * 60,
    interval_step=5 * 60,
    ignore_result=True,
)
def get_docket_by_pacer_case_id(
    self: Task,
    data: TaskData,
    court_id: str,
    session_data: SessionData,
    docket_pk: int | None = None,
    tag_names: list[str] | None = None,
    **kwargs: Unpack[DocketReportQueryParams],
) -> TaskData | None:
    """Celery task wrapper for get_docket_by_pacer_case_id_base."""
    try:
        result = async_to_sync(get_docket_by_pacer_case_id_base)(
            data, court_id, session_data, docket_pk, tag_names, **kwargs
        )
    except CourtQueryError as exc:
        if self.request.retries == self.max_retries:
            logger.error("%s Aborting chain.", exc)
            self.request.chain = None
            return None
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)
    if result is None:
        self.request.chain = None
    return result


async def get_docket_by_pacer_case_id_base(
    data: TaskData,
    court_id: str,
    session_data: SessionData,
    docket_pk: int | None = None,
    tag_names: list[str] | None = None,
    **kwargs: Unpack[DocketReportQueryParams],
) -> TaskData | None:
    """Get a docket by PACER case id, CL court ID, and a collection of kwargs that can be passed to the DocketReport query.

    For details of acceptable parameters, see DocketReport.query()

    Args:
        data: A dict containing:
            Required: 'pacer_case_id': The internal case ID of the item in PACER.
            Optional: 'docket_pk': The ID of the docket to work on to avoid lookups
                      if it's known in advance.
        court_id: A courtlistener court ID.
        session_data: A SessionData object containing the session's cookies
            and proxy.
        docket_pk: The PK of the docket to update. Can also be provided in
            the data param, above.
        tag_names: A list of tag names that should be stored with the item
            in the DB.
        kwargs: A variety of keyword args to pass to DocketReport.query().

    Returns:
        A dict indicating if we need to update the search engine.
    """
    if data is None:
        logger.info("Empty data argument. Exiting.")
        return None

    # Attempt a light docket look up, we'll do better after fetching more data
    pacer_case_id = data["pacer_case_id"]
    docket_pk = docket_pk or data.get("docket_pk")
    if docket_pk:
        d = await Docket.objects.aget(pk=docket_pk)
    else:
        try:
            d = await Docket.objects.aget(
                pacer_case_id=pacer_case_id, court_id=court_id
            )
        except Docket.DoesNotExist:
            d = None
        except Docket.MultipleObjectsReturned:
            d = None

    if d is not None:
        first_missing_date = await get_first_missing_de_date(d)
        kwargs.setdefault("date_start", first_missing_date)

    logging_id = f"{court_id}.{pacer_case_id}"
    logger.info("Querying docket report %s", logging_id)
    s = ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    )
    report = DocketReport(map_cl_to_pacer_id(court_id), s)

    try:
        async with s:
            await report.query(pacer_case_id, **kwargs)
    except HTTPError as exc:
        raise CourtQueryError(
            f"Network error getting docket: {logging_id}"
        ) from exc
    docket_data = report.data
    logger.info("Querying and parsing complete for %s", logging_id)

    if not docket_data:
        logger.info("No valid docket data for %s", logging_id)
        return None

    if d is None:
        d = await find_docket_object(
            court_id,
            pacer_case_id,
            docket_data["docket_number"],
            docket_data.get("federal_defendant_number"),
            docket_data.get("federal_dn_judge_initials_assigned"),
            docket_data.get("federal_dn_judge_initials_referred"),
        )

    rds_created, content_updated = await sync_to_async(
        merge_pacer_docket_into_cl_docket
    )(
        d,
        pacer_case_id,
        docket_data,
        report,
        appellate=False,
        tag_names=tag_names,
    )
    return {
        "docket_pk": d.pk,
        "content_updated": bool(rds_created or content_updated),
    }


class AppellateDocketReportQueryParams(TypedDict):
    """A structured representation of optional keyword arguments.

    For usage see AppellateDocketReport.query()
    """

    show_docket_entries: NotRequired[bool]
    show_orig_docket: NotRequired[bool]
    show_prior_cases: NotRequired[bool]
    show_associated_cases: NotRequired[bool]
    show_panel_info: NotRequired[bool]
    show_party_atty_info: NotRequired[bool]
    show_caption: NotRequired[bool]
    date_start: NotRequired[date | None]
    date_end: NotRequired[date | None]
    output_format: NotRequired[Literal["html", "xml"]]


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException,),
    max_retries=2,
    interval_start=5 * 60,
    interval_step=10 * 60,
    ignore_result=True,
)
def get_appellate_docket_by_docket_number(
    self: Task,
    docket_number: str,
    court_id: str,
    session_data: SessionData,
    tag_names: list[str] | None = None,
    **kwargs: Unpack[AppellateDocketReportQueryParams],
) -> TaskData | None:
    """Celery task wrapper for get_appellate_docket_by_docket_number_base."""
    try:
        result = async_to_sync(get_appellate_docket_by_docket_number_base)(
            docket_number, court_id, session_data, tag_names, **kwargs
        )
    except CourtQueryError as exc:
        logger.warning("%s", exc)
        if self.request.retries == self.max_retries:
            self.request.chain = None
            return None
        raise self.retry(exc=exc.__cause__)
    if result is None:
        self.request.chain = None
    return result


async def get_appellate_docket_by_docket_number_base(
    docket_number: str,
    court_id: str,
    session_data: SessionData,
    tag_names: list[str] | None = None,
    **kwargs: Unpack[AppellateDocketReportQueryParams],
) -> TaskData | None:
    """Get a docket by docket number, CL court ID, and a collection of kwargs that can be passed to the DocketReport query.

    For details of acceptable parameters, see DocketReport.query()

    Args:
        docket_number: The docket number of the case.
        court_id: A courtlistener/PACER appellate court ID.
        session_data: A SessionData object containing the session's cookies
            and proxy.
        tag_names: The tag name that should be stored with the item in the
            DB, if desired.
        kwargs: A variety of keyword args to pass to DocketReport.query().
    """
    s = ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    )
    report = AppellateDocketReport(court_id, s)

    logging_id = f"{court_id} - {docket_number}"
    logger.info("Querying docket report %s", logging_id)

    try:
        async with s:
            await report.query(docket_number, **kwargs)
    except HTTPError as e:
        raise CourtQueryError(f"Problem getting docket {logging_id}") from e

    docket_data = report.data
    logger.info("Querying and parsing complete for %s", logging_id)

    if docket_data == {}:
        logger.info("Unable to find docket: %s", logging_id)
        return None

    try:
        d = await Docket.objects.aget(
            docket_number_raw=docket_number, court_id=court_id
        )
    except Docket.DoesNotExist:
        d = None
    except Docket.MultipleObjectsReturned:
        d = None

    if d is None:
        d = await find_docket_object(
            court_id,
            docket_number,
            docket_number,
            docket_data.get("federal_defendant_number"),
            docket_data.get("federal_dn_judge_initials_assigned"),
            docket_data.get("federal_dn_judge_initials_referred"),
        )

    rds_created, content_updated = await sync_to_async(
        merge_pacer_docket_into_cl_docket
    )(
        d,
        docket_number,
        docket_data,
        report,
        appellate=True,
        tag_names=tag_names,
    )
    return {
        "docket_pk": d.pk,
        "content_updated": bool(rds_created or content_updated),
    }


async def get_att_report_by_rd(
    rd: RECAPDocument,
    session_data: SessionData,
) -> ACMSAttachmentPage | AppellateAttachmentPage | AttachmentPage | None:
    """Method to get the attachment report for the item in PACER.

    Args:
        rd: The RECAPDocument object to use as a source.
        session_data: A SessionData object containing the session's cookies
            and proxy.

    Returns:
        The attachment report populated with the results
    """
    if not rd.pacer_doc_id:
        return None

    de = await DocketEntry.objects.aget(id=rd.docket_entry_id)
    d = await Docket.objects.aget(id=de.docket_id)
    pacer_court_id = map_cl_to_pacer_id(d.court_id)
    is_appellate_case = await is_appellate_court(pacer_court_id)
    is_acms_document = rd.is_acms_document()

    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        att_report: (
            ACMSAttachmentPage | AppellateAttachmentPage | AttachmentPage
        )
        if is_acms_document:
            if not d.pacer_case_id:
                return None
            att_report = ACMSAttachmentPage(pacer_court_id, s)
            await att_report.query(d.pacer_case_id, rd.pacer_doc_id)
        else:
            att_report = (
                AppellateAttachmentPage(pacer_court_id, s)
                if is_appellate_case
                else AttachmentPage(pacer_court_id, s)
            )
            await att_report.query(rd.pacer_doc_id)
        return att_report


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException,),
    max_retries=5,
    interval_start=5,
    interval_step=5,
    ignore_result=True,
)
def get_attachment_page_by_rd(
    self: Task,
    rd_pk: int,
    session_data: SessionData,
) -> ACMSAttachmentPage | AppellateAttachmentPage | AttachmentPage | None:
    """Get the attachment page for the item in PACER.

    Args:
        self: The celery task
        rd_pk: The PK of a RECAPDocument object to use as a source.
        session_data: A SessionData object containing the session's cookies
            and proxy.

    Returns:
        The attachment report populated with the results
    """
    rd = RECAPDocument.objects.get(pk=rd_pk)
    if not rd.pacer_doc_id:
        # Some docket entries are just text/don't have a pacer_doc_id.
        self.request.chain = None
        return None
    try:
        att_report = async_to_sync(get_att_report_by_rd)(rd, session_data)
    except HTTPStatusError as exc:
        if exc.response.status_code in [
            HTTPStatus.INTERNAL_SERVER_ERROR,
            HTTPStatus.GATEWAY_TIMEOUT,
        ]:
            logger.warning(
                "Ran into HTTPError: %s. Retrying.", exc.response.status_code
            )
            raise self.retry(exc=exc)
        msg = "Ran into unknown HTTPError. %s. Aborting."
        logger.error(msg, exc.response.status_code)
        self.request.chain = None
        return None
    except RequestError as exc:
        logger.warning("Unable to get attachment page for %s", rd)
        raise self.retry(exc=exc)
    return att_report


# Retry 10 times. First one after 1m, then again every 5 minutes.
@app.task(
    bind=True,
    autoretry_for=(PacerLoginException,),
    max_retries=10,
    interval_start=1 * 60,
    interval_step=5 * 60,
    ignore_result=True,
)
def get_bankr_claims_registry(
    self: Task,
    data: TaskData,
    session_data: SessionData,
    tag_names: list[str] | None = None,
) -> TaskData | None:
    """Celery task wrapper for get_bankr_claims_registry_base."""
    try:
        result = async_to_sync(get_bankr_claims_registry_base)(
            data, session_data, tag_names
        )
    except CourtQueryError as exc:
        if self.request.retries == self.max_retries:
            self.request.chain = None
            logger.error("%s Max retries completed. Aborting chain.", exc)
            return data
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)
    if result is None:
        self.request.chain = None
    return result


async def get_bankr_claims_registry_base(
    data: TaskData,
    session_data: SessionData,
    tag_names: list[str] | None = None,
) -> TaskData | None:
    """Get the bankruptcy claims registry for a docket.

    Args:
        data: A dict of data containing, primarily, a key to 'docket_pk' for
            the docket for which we want to get the registry. Other keys will be
            ignored.
        session_data: A SessionData object containing the session's cookies
            and proxy.
        tag_names: A list of tag names that should be stored with the claims
            registry information in the DB.
    """
    if data is None or data.get("docket_pk") is None:
        logger.warning("Empty data argument or parameter. Exiting.")
        return None

    d = await Docket.objects.aget(pk=data["docket_pk"])
    logging_id = f"docket {d.pk} with pacer_case_id {d.pacer_case_id}"
    logger.info("Querying claims information for %s", logging_id)
    s = ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    )
    report = ClaimsRegister(map_cl_to_pacer_id(d.court_id), s)

    try:
        async with s:
            await report.query(d.pacer_case_id, d.docket_number_raw)
    except HTTPError as exc:
        raise CourtQueryError(
            f"Network error while getting claims report for {logging_id}."
        ) from exc
    claims_data = report.data
    logger.info("Querying and parsing complete for %s", logging_id)

    # Save the HTML
    pacer_file = await sync_to_async(PacerHtmlFiles)(
        content_object=d, upload_type=UPLOAD_TYPE.CLAIMS_REGISTER
    )
    await sync_to_async(pacer_file.filepath.save)(
        "random.html",  # We only care about the ext w/S3PrivateUUIDStorageTest
        ContentFile(report.response.text.encode()),
    )

    if not claims_data:
        logger.info("No valid claims data for %s", logging_id)
        return data

    # Merge the contents into CL
    await sync_to_async(add_bankruptcy_data_to_docket)(d, claims_data)
    await sync_to_async(add_claims_to_docket)(
        d, claims_data["claims"], tag_names
    )
    logger.info("Created/updated claims data for %s", logging_id)
    return data


def create_attachment_pq(
    rd_pk: int,
    user_pk: int,
    source: int = PROCESSING_QUEUE_SOURCE.UNKNOWN,
) -> ProcessingQueue:
    """Create a ProcessingQueue instance for an attachment.

    Note that the PQ returned hasn't been persisted in the database.
    It must be saved in a subsequent step.

    Args:
        rd_pk: The pk of the RECAPDocument.
        user_pk: The pk of the User uploading the attachment.
        source: The PROCESSING_QUEUE_SOURCE value to tag this PQ with.
            Defaults to UNKNOWN since this helper is also used by internal
            management-command scripts that don't have a more specific source.

    Returns:
        A ProcessingQueue instance for the attachment upload.
    """
    rd = RECAPDocument.objects.get(pk=rd_pk)
    user = User.objects.get(pk=user_pk)
    return ProcessingQueue(
        court_id=rd.docket_entry.docket.court_id,
        pacer_doc_id=rd.pacer_doc_id,
        uploader=user,
        upload_type=UPLOAD_TYPE.ATTACHMENT_PAGE,
        pacer_case_id=rd.docket_entry.docket.pacer_case_id,
        source=source,
    )


@app.task(bind=True, ignore_result=True)
def save_attachment_pq_object(
    self: Task,
    attachment_report: AttachmentPage,
    rd_pk: int,
    user_pk: int,
) -> int:
    """Create an item in the processing queue for an attachment page.

    This is a helper shim to convert attachment page results into processing
    queue objects that can be processed by our standard pipeline.

    Args:
        self: The celery task
        attachment_report: An AttachmentPage object that's already queried
            a page and populated its data attribute.
        rd_pk: The RECAP document that the attachment page is associated
            with
        user_pk: The user to associate with the ProcessingQueue object when
            it's created.

    Returns:
        The pk of the ProcessingQueue object that's created.
    """
    pq = create_attachment_pq(
        rd_pk,
        user_pk,
    )
    att_report_text = attachment_report.response.text
    pq.filepath_local.save(
        "attachment_page.html", ContentFile(att_report_text.encode())
    )
    return pq.pk


def save_attachment_pq_from_text(
    rd_pk: int,
    user_pk: int,
    att_report_text: str,
) -> int:
    """Create an item in the processing queue for an attachment page from the att report text.

    Args:
        rd_pk: The RECAP document that the attachment page is associated
            with
        user_pk: The user to associate with the ProcessingQueue object when
            it's created.
        att_report_text: The attachment page report text.

    Returns:
        The pk of the ProcessingQueue object that's created.
    """
    pq = create_attachment_pq(
        rd_pk,
        user_pk,
        source=PROCESSING_QUEUE_SOURCE.EMAIL,
    )
    pq.filepath_local.save(
        "attachment_page.html", ContentFile(att_report_text.encode())
    )
    return pq.pk


async def download_acms_pdf_by_rd(
    court_id: str,
    acms_entry_id: str,
    acms_doc_id: str,
    session_data: SessionData,
) -> tuple[Response | None, str]:
    """Download a PDF document from ACMS given its entry and document IDs.

    Args:
        court_id: The court ID,
        acms_entry_id: The ACMS docket entry ID.
        acms_doc_id: The ACMS document ID to download.
        session_data: A SessionData object containing the session's cookies
            and proxy information.

    Returns:
        A two-tuple of requests.Response object usually containing a PDF,
        or None if that wasn't possible, and a string representing the error if
        there was one.
    """
    pacer_court_id = map_cl_to_pacer_id(court_id)
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        report = ACMSDocketReport(pacer_court_id, s)
        return await report.download_pdf(acms_entry_id, acms_doc_id)


async def download_pacer_pdf_by_rd(
    rd_pk: int,
    pacer_case_id: str,
    pacer_doc_id: str,
    session_data: SessionData,
    magic_number: str | None = None,
    de_seq_num: int | None = None,
) -> tuple[Response | None, str]:
    """Using a RECAPDocument object ID, download the PDF if it doesn't already exist.

    Args:
        rd_pk: The PK of the RECAPDocument to download
        pacer_case_id: The internal PACER case ID number
        pacer_doc_id: The internal PACER document ID to download
        session_data: A SessionData object containing the session's cookies
            and proxy.
        magic_number: The magic number to fetch PACER documents for free
            this is an optional field, only used by RECAP Email documents
        de_seq_num: The docket entry's PACER sequence number, if known.

    Returns:
        A two-tuple of httpx.Response object usually containing a PDF,
        or None if that wasn't possible, and a string representing the error if
        there was one.
    """
    rd = await RECAPDocument.objects.aget(pk=rd_pk)
    de = await DocketEntry.objects.aget(id=rd.docket_entry_id)
    d = await Docket.objects.aget(id=de.docket_id)
    pacer_court_id = map_cl_to_pacer_id(d.court_id)
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        if await is_appellate_court(pacer_court_id):
            report = AppellateDocketReport(pacer_court_id, s)
            pacer_doc_id = (
                pacer_doc_id
                if not rd.attachment_number
                else f"{pacer_doc_id[:3]}1{pacer_doc_id[4:]}"
            )
            r, r_msg = await report.download_pdf(
                pacer_doc_id=pacer_doc_id, pacer_case_id=pacer_case_id
            )
        else:
            report = FreeOpinionReport(pacer_court_id, s)
            r, r_msg = await report.download_pdf(
                pacer_case_id,
                pacer_doc_id,
                magic_number,
                # Without a magic number, Juriscraper sends this as multipart
                # form data, and httpx only accepts str/bytes values there.
                de_seq_num=str(de_seq_num) if de_seq_num is not None else None,
            )
        return r, r_msg


async def download_pdf_by_magic_number(
    court_id: str,
    pacer_doc_id: str,
    pacer_case_id: str,
    session_data: SessionData,
    magic_number: str,
    appellate: bool = False,
    de_seq_num: str | None = None,
    acms: bool = False,
) -> tuple[Response | None, str]:
    """Small wrapper to fetch a PACER PDF document by magic number.

    Args:
        court_id: A CourtListener court ID to query the free document.
        pacer_doc_id: The pacer_doc_id to query the free document.
        pacer_case_id: The pacer_case_id to query the free document.
        session_data: A SessionData object containing the session's cookies
            and proxy.
        magic_number: The magic number to fetch PACER documents for free.
        appellate: Whether the download belongs to an appellate court.
        de_seq_num: The sequential number assigned by the PACER system to
            identify the docket entry within a case.
        acms: Whether the download belongs to an ACMS notification.

    Returns:
        A two-tuple of httpx.Response object usually containing a PDF,
        or None if that wasn't possible, and a string representing the error if
        there was one.
    """
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        report = FreeOpinionReport(court_id, s)
        return await report.download_pdf(
            pacer_case_id,
            pacer_doc_id,
            magic_number,
            appellate,
            de_seq_num,
            acms,
        )


async def get_document_number_from_confirmation_page(
    court_id: str, pacer_doc_id: str
) -> str:
    """Get the PACER document number from the PACER download confirmation page.

    Args:
        court_id: A CourtListener court ID to query the confirmation page.
        pacer_doc_id: The pacer_doc_id to query the confirmation page.

    Returns:
        The PACER document number is available or an empty string if not.
    """
    recap_email_user = await User.objects.aget(username="recap-email")
    session_data = await get_or_cache_pacer_cookies(
        recap_email_user.pk, settings.PACER_USERNAME, settings.PACER_PASSWORD
    )
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        doc_num_report = DownloadConfirmationPage(court_id, s)
        await doc_num_report.query(pacer_doc_id)
        data = doc_num_report.data
        return cast("str", data.get("document_number", ""))


async def get_document_number_for_appellate(
    court_id: str,
    pacer_doc_id: str,
    pq: ProcessingQueue,
    acms: bool = False,
) -> str:
    """A wrapper to get the PACER document number either from the download confirmation page or from the PDF document.

    Args:
        court_id: A CourtListener court ID to query the confirmation page.
        pacer_doc_id: The pacer_doc_id to query the confirmation page.
        pq: The ProcessingQueue that contains the PDF document.
        acms: Whether the download belongs to an ACMS notification.

    Returns:
        The PACER document number if available or an
        empty string if not.
    """
    pdf_bytes = None
    document_number = ""

    # Appellate courts "ca8", "cadc" don't use regular docket entry
    # numbering. Their PDF headers report a document number that doesn't
    # match the pacer_doc_id used when the same entry arrives via an
    # extension upload, causing duplicated docket entries when both sources
    # are merged. For these courts, check the download confirmation page
    # before falling back to the PDF.
    #
    # We fetch document_number via get_document_number_from_confirmation_page
    # instead of just using pacer_doc_id directly so we can detect if the court
    # starts reporting regular document numbers instead of pacer_doc_id-style
    # ones. If we used pacer_doc_id directly, we would never notice that change.
    # The alert below depends on reading what the confirmation page actually reports.
    check_confirmation_page_first = (
        court_id in ("ca8", "cadc") and pacer_doc_id and not acms
    )
    if check_confirmation_page_first:
        document_number = await get_document_number_from_confirmation_page(
            court_id, pacer_doc_id
        )
        if document_number and not is_long_appellate_document_number(
            document_number
        ):
            # This court is expected to report long, pacer_doc_id-style
            # numbers on the confirmation page. A regular-looking number
            # here suggests the court switched to normal docket numbering.
            # Alert so we can verify and clean up entries.
            logger.error(
                "Court %s returned a regular-looking document number '%s' for "
                "pacer_doc_id %s. It may no longer need special handling in "
                "get_document_number_for_appellate.",
                court_id,
                document_number,
                pacer_doc_id,
            )

    # Try to get the document number for appellate documents from the PDF
    if not document_number and pq.filepath_local:
        pdf_bytes = await read_file_bytes(pq.filepath_local)
    if not document_number and pdf_bytes:
        # For other jurisdictions try first to get it from the PDF document.
        dn_response = await microservice(
            service="document-number",
            file_type="pdf",
            file=pdf_bytes,
        )
        if dn_response.is_success and dn_response.text:
            document_number = dn_response.text

    if (
        not document_number
        and pacer_doc_id
        and not acms
        and not check_confirmation_page_first
    ):
        # If we still don't have the document number fall back on the
        # download confirmation page
        document_number = await get_document_number_from_confirmation_page(
            court_id, pacer_doc_id
        )

    # Document numbers from documents with attachments have the format
    # 1-1, 1-2, 1-3 or in ACMS 1.1, 1.2 in those cases the document number is
    # the left number.
    document_number_split = re.split(r"[-.]", document_number)
    if not len(document_number_split) == 1:
        document_number = document_number_split[0]

    if is_long_appellate_document_number(document_number):
        # If the number is really big, it's probably a court that uses
        # pacer_doc_id instead of regular docket entry numbering.
        # Force the fourth-digit to 0:
        # 00218987740 -> 00208987740, 123119177518 -> 123019177518
        document_number = f"{document_number[:3]}0{document_number[4:]}"

        # int() strips any number of leading zeros; convert back to str since
        # document_number stays a string throughout this function.
        document_number = str(int(document_number))

    return document_number


async def is_pacer_doc_sealed(court_id: str, pacer_doc_id: str) -> bool:
    """Check if a pacer doc is sealed, querying the document in PACER.

    If a receipt is returned the document is not sealed, otherwise is sealed.

    Args:
        court_id: A CourtListener court ID to query the confirmation page.
        pacer_doc_id: The pacer_doc_id to query the confirmation page.

    Returns:
        True if the document is sealed on PACER, False otherwise.
    """
    recap_email_user = await User.objects.aget(username="recap-email")
    session_data = await get_or_cache_pacer_cookies(
        recap_email_user.pk, settings.PACER_USERNAME, settings.PACER_PASSWORD
    )
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        receipt_report = DownloadConfirmationPage(court_id, s)
        await receipt_report.query(pacer_doc_id)
        return receipt_report.data == {}


async def is_docket_entry_sealed(
    court_id: str, case_id: str, doc_id: str | None
) -> bool:
    """Check if a docket entry is sealed, querying the download confirmation page in PACER. If a receipt is returned the docket entry is not sealed, otherwise is sealed.

    Args:
        court_id: A CourtListener court ID to query the confirmation page.
        case_id: The pacer_case_id to use to look up the case:
        doc_id: The pacer_doc_id to query the confirmation page.

    Returns:
        True if the entry is sealed on PACER, False otherwise.
    """
    # If doc_id is None, it’s probably a minute entry.
    if not doc_id:
        return False

    recap_email_user = await User.objects.aget(username="recap-email")
    session_data = await get_or_cache_pacer_cookies(
        recap_email_user.pk, settings.PACER_USERNAME, settings.PACER_PASSWORD
    )

    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        report = BaseReport(court_id, s)
        return await report.is_entry_sealed(case_id, doc_id)


async def update_rd_metadata(
    rd_pk: int,
    pdf_bytes: bytes | None,
    r_msg: str,
    court_id: str,
    pacer_case_id: str,
    pacer_doc_id: str,
    document_number: str,
    attachment_number: int,
    omit_page_count: bool = False,
) -> tuple[bool, str]:
    """After querying PACER and downloading a document, save it to the DB.

    Args:
        rd_pk: The primary key of the RECAPDocument to work on
        pdf_bytes: The byte array of the PDF.
        r_msg: A message from the download function about an error that was
            encountered.
        court_id: A CourtListener court ID to use for file names.
        pacer_case_id: The pacer_case_id to use in error logs.
        pacer_doc_id: The pacer_doc_id to use in error logs.
        document_number: The docket entry number for use in file names.
        attachment_number: The attachment number (if applicable) for use in
            file names.
        omit_page_count: If true, omit requesting the page_count from doctor.

    Returns:
        A two-tuple of a boolean indicating success and a corresponding
        error/success message string.
    """
    rd = await RECAPDocument.objects.aget(pk=rd_pk)
    if not pdf_bytes:
        if r_msg and "An attachment page was returned instead" in r_msg:
            msg = (
                "This PACER document is part of an attachment page. "
                "Our system currently lacks the metadata for this attachment. "
                "Please purchase the attachment page and try again."
            )
        elif r_msg:
            msg = f"{r_msg}: {court_id=}, {rd_pk=}"
        else:
            msg = (
                f"Unable to get PDF for RECAP Document '{rd_pk}' "
                f"at '{court_id}' with doc id '{pacer_doc_id}'"
            )
        return False, msg

    file_name = get_document_filename(
        court_id, pacer_case_id, document_number, attachment_number
    )
    cf = ContentFile(pdf_bytes)
    await sync_to_async(rd.filepath_local.save)(file_name, cf, save=False)
    rd.file_size = await sync_to_async(lambda: rd.filepath_local.size)()
    rd.is_available = True  # We've got the PDF.
    rd.date_upload = rd.date_upload or now()

    if not omit_page_count:
        # request.content is sometimes a str, sometimes unicode, so
        # force it all to be bytes, pleasing hashlib.
        rd.sha1 = sha1(pdf_bytes)
        response = await doc_page_count_service(rd)
        if response.is_success:
            rd.page_count = int(response.text)
        assert isinstance(rd.page_count, (int | type(None))), (
            "page_count must be an int or None."
        )

    # Save and extract, skipping OCR.
    await rd.asave()

    # Make sure we mark the docket as needing upload
    await mark_ia_upload_needed(rd.docket_entry.docket, save_docket=True)
    return True, "Saved item successfully"


def add_tags(rd: RECAPDocument, tag_name: str | None) -> None:
    """Add tags to a tree of objects starting with the RECAPDocument.

    Adds the tag to the RECAPDocument, Docket Entry, and Docket.

    Args:
        rd: The RECAPDocument where we begin the chain
        tag_name: The name of the tag to add
    """
    if tag_name is not None:
        tag, _ = Tag.objects.get_or_create(name=tag_name)
        tag.tag_object(rd.docket_entry.docket)
        tag.tag_object(rd.docket_entry)
        tag.tag_object(rd)


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, RequestError, HTTPError),
    max_retries=3,
    interval_start=5,
    interval_step=5,
    ignore_result=True,
)
@transaction.atomic
def get_pacer_doc_by_rd(
    self: Task,
    rd_pk: int,
    session_data: SessionData,
    tag: str | None = None,
) -> int | None:
    """A simple method for getting the PDF associated with a RECAPDocument.

    Args:
        self: The bound celery task
        rd_pk: The PK for the RECAPDocument object
        session_data: A SessionData object containing the session's cookies
            and proxy.
        tag: The name of a tag to apply to any modified items

    Returns:
        The RECAPDocument PK
    """
    rd = RECAPDocument.objects.get(pk=rd_pk)

    if rd.is_available:
        add_tags(rd, tag)
        self.request.chain = None
        return None

    pacer_case_id = rd.docket_entry.docket.pacer_case_id
    de_seq_num = rd.docket_entry.pacer_sequence_number
    r, r_msg = async_to_sync(download_pacer_pdf_by_rd)(
        rd.pk,
        pacer_case_id,
        rd.pacer_doc_id,
        session_data,
        de_seq_num=de_seq_num,
    )
    court_id = rd.docket_entry.docket.court_id

    pdf_bytes = None
    if r:
        pdf_bytes = r.content
    success, msg = async_to_sync(update_rd_metadata)(
        rd_pk,
        pdf_bytes,
        r_msg,
        court_id,
        pacer_case_id,
        rd.pacer_doc_id,
        rd.document_number,
        rd.attachment_number,
    )

    if success is False:
        self.request.chain = None
        return None
    add_tags(rd, tag)
    return rd.pk


@app.task(
    bind=True,
    autoretry_for=(ConnectError, ReadTimeout, HTTPError, RequestError),
    max_retries=15,
    interval_start=5,
    interval_step=5,
    ignore_result=True,
)
def get_pacer_doc_by_rd_and_description(
    self: Task,
    rd_pk: int,
    description_re: Pattern,
    session_data: SessionData,
    fallback_to_main_doc: bool = False,
    tag_name: list[str] | None = None,
) -> None:
    """Using a RECAPDocument object ID and a description of a document, get the document from PACER.

    This function was originally meant to get civil cover sheets, but can be
    repurposed as needed.

    Args:
        self: The celery task
        rd_pk: The PK of a RECAPDocument object to use as a source.
        description_re: A compiled regular expression to search against the
            description provided by the attachment page.
        session_data: A SessionData object containing the session's cookies
            and proxy.
        fallback_to_main_doc: Should we grab the main doc if none of the
            attachments match the regex?
        tag_name: A tag name to apply to any downloaded content.
    """
    rd = RECAPDocument.objects.get(pk=rd_pk)
    att_report = get_attachment_page_by_rd(self, rd_pk, session_data)

    att_found = next(
        (
            attachment.copy()
            for attachment in att_report.data.get("attachments", [])
            if description_re.search(attachment["description"])
        ),
        None,
    )
    if att_found:
        document_type = RECAPDocument.ATTACHMENT
    elif fallback_to_main_doc:
        logger.info(
            "Falling back to main document for pacer_doc_id: %s",
            rd.pacer_doc_id,
        )
        att_found = att_report.data
        document_type = RECAPDocument.PACER_DOCUMENT
    else:
        msg = f"Aborting. Did not find civil cover sheet for {rd}."
        logger.error(msg)
        self.request.chain = None
        return
    if not att_found.get("pacer_doc_id"):
        logger.warning("No pacer_doc_id for document (is it sealed?)")
        self.request.chain = None
        return

    # Try to find the attachment already in the collection
    rd, _ = RECAPDocument.objects.get_or_create(
        docket_entry=rd.docket_entry,
        attachment_number=att_found.get("attachment_number"),
        document_number=rd.document_number,
        pacer_doc_id=att_found["pacer_doc_id"],
        document_type=document_type,
        defaults={"date_upload": now()},
    )
    # Replace the description if we have description data.
    # Else fallback on old.
    rd.description = att_found.get("description", "") or rd.description
    if tag_name is not None:
        tag, _ = Tag.objects.get_or_create(name=tag_name)
        tag.tag_object(rd)

    if rd.is_available:
        # Great. Call it a day.
        rd.save()
        return

    pacer_case_id = rd.docket_entry.docket.pacer_case_id
    de_seq_num = rd.docket_entry.pacer_sequence_number
    r, r_msg = async_to_sync(download_pacer_pdf_by_rd)(
        rd.pk,
        pacer_case_id,
        att_found["pacer_doc_id"],
        session_data,
        de_seq_num=de_seq_num,
    )
    court_id = rd.docket_entry.docket.court_id

    pdf_bytes = None
    if r:
        pdf_bytes = r.content
    success, msg = async_to_sync(update_rd_metadata)(
        rd_pk,
        pdf_bytes,
        r_msg,
        court_id,
        pacer_case_id,
        rd.pacer_doc_id,
        rd.document_number,
        rd.attachment_number,
    )

    if success is False:
        self.request.chain = None
        return

    # Skip OCR for now. It'll happen in a second step.
    async_to_sync(extract_pdf_document_base)(rd.pk, ocr_available=False)


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException,),
    max_retries=15,
    interval_start=5,
    interval_step=5,
    ignore_result=True,
)
def get_pacer_doc_id_with_show_case_doc_url(
    self: Task,
    rd_pk: int,
    session_data: SessionData,
) -> None:
    """Celery task wrapper for get_pacer_doc_id_with_show_case_doc_url_base."""
    try:
        return async_to_sync(get_pacer_doc_id_with_show_case_doc_url_base)(
            rd_pk, session_data
        )
    except CourtQueryError as exc:
        if self.request.retries == self.max_retries:
            logger.error("%s Aborting.", exc)
            return None
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)


async def get_pacer_doc_id_with_show_case_doc_url_base(
    rd_pk: int,
    session_data: SessionData,
) -> None:
    """Use the show_case_doc URL to get pacer_doc_id values.

    Args:
        rd_pk: The pk of the RECAPDocument you want to get.
        session_data: A SessionData object containing the session's cookies
            and proxy.
    """
    rd = await RECAPDocument.objects.select_related(
        "docket_entry__docket"
    ).aget(pk=rd_pk)
    d = rd.docket_entry.docket
    # Type-only narrowing: this task has always assumed the docket has a
    # pacer_case_id, so don't add a runtime check here.
    pacer_case_id = cast("str", d.pacer_case_id)
    s = ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    )
    pacer_court_id = map_cl_to_pacer_id(d.court_id)
    report = ShowCaseDocApi(pacer_court_id, s)

    try:
        async with s:
            if rd.document_type == rd.ATTACHMENT:
                await report.query(
                    pacer_case_id, rd.document_number, rd.attachment_number
                )
            else:
                await report.query(pacer_case_id, rd.document_number)
    except HTTPError as exc:
        raise CourtQueryError(f"Unable to get PDF for {rd}") from exc
    try:
        pacer_doc_id = report.data
    except ParsingException:
        logger.error("Unable to get redirect for %s", rd)
        return
    else:
        rd.pacer_doc_id = pacer_doc_id
        await rd.asave()
        logger.info("Successfully saved pacer_doc_id to rd %s", rd_pk)


def list_of_creditors_report_path(court_id: str, file_name: str) -> Path:
    """Get the path of a list of creditors report file for a court.

    :param court_id: The court the report belongs to.
    :param file_name: The name of the report file.
    :return: The file's path inside the court's reports directory.
    """
    return (
        Path(settings.MEDIA_ROOT)
        / "list_of_creditors"
        / "reports"
        / court_id
        / file_name
    )


def make_csv_file(
    pipe_limited_file: str, court_id: str, d_number_file_name: str
) -> None:
    """Generate a CSV based on the data of the txt files.

    Returns:
        None, The function saves a CSV file in disk.
    """
    import pandas as pd  # Only import pandas if function is called.

    csv_file = list_of_creditors_report_path(
        court_id, f"{court_id}-{d_number_file_name}.csv"
    )
    docket_number = d_number_file_name.replace("-", ":")
    # Read the pipe-delimited text into a pandas DataFrame
    data = pd.read_csv(pipe_limited_file, delimiter="|", header=None)
    data.insert(0, "docket_number", docket_number)
    # Drop the row number column.
    data.drop(0, axis=1, inplace=True)
    # Save the DataFrame as a CSV file
    data.to_csv(csv_file, index=False, header=False)


def make_list_of_creditors_key(court_id: str, d_number_file_name: str) -> str:
    """Make the key for a docket's enqueued list of creditors query."""
    return f"list.creditors.enqueued:{court_id}-{d_number_file_name}"


@app.task(
    bind=True,
    autoretry_for=(PacerLoginException, RequestError),
    max_retries=5,
    ignore_result=True,
)
@throttle_task("1/s", key="court_id")
def query_and_save_list_of_creditors(
    self: Task,
    session_data: SessionData,
    court_id: str,
    d_number_file_name: str,
    docket_number: str,
    html_file: str,
    i: int,
    row: dict,
) -> None:
    """Celery task wrapper for query_and_save_list_of_creditors_base."""
    try:
        return async_to_sync(query_and_save_list_of_creditors_base)(
            session_data,
            court_id,
            d_number_file_name,
            docket_number,
            html_file,
            i,
            row,
        )
    except CourtQueryError as exc:
        if self.request.retries == self.max_retries:
            logger.info("%s Aborting.", exc)
            delete_redis_semaphore(
                "CACHE",
                make_list_of_creditors_key(court_id, d_number_file_name),
            )
            return None
        logger.info("%s Retrying.", exc)
        raise self.retry(exc=exc.__cause__)


async def query_and_save_list_of_creditors_base(
    session_data: SessionData,
    court_id: str,
    d_number_file_name: str,
    docket_number: str,
    html_file: str,
    i: int,
    row: dict,
) -> None:
    """Query a list of creditors report from PACER, then save the report as HTML and pipe-limited text files and convert them to CSVs.

    Args:
        session_data: A SessionData object containing the session's cookies
            and proxy.
        court_id: The court_id for the bankruptcy court.
        d_number_file_name: The docket number to use as file name.
        docket_number: The docket number of the case.
        html_file: The path to the HTML file where the report will be saved.
        i: The row index of the case in the input CSV file.
        row: The CSV row content.
    """
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        try:
            report = ListOfCreditors(court_id, s)
        except AssertionError:
            # This is not a bankruptcy court.
            logger.warning("Court %s is not a bankruptcy court.", court_id)
            await sync_to_async(delete_redis_semaphore)(
                "CACHE",
                make_list_of_creditors_key(court_id, d_number_file_name),
            )
            return

        # Check if HTML report for this docket_number already exists, if so
        # omit it. Otherwise, query the pacer_case_id and the list of creditors
        # report
        if not await sync_to_async(os.path.exists)(html_file):
            try:
                report_hidden_api = PossibleCaseNumberApi(court_id, s)
                await report_hidden_api.query(docket_number)
                result = report_hidden_api.data(
                    office_number=row["OFFICE"],
                    docket_number_letters="bk",
                )
            except ParsingException:
                logger.info(
                    "No valid hidden API response for %s in court: %s, possibly a sealed case.",
                    docket_number,
                    court_id,
                )
                await sync_to_async(delete_redis_semaphore)(
                    "CACHE",
                    make_list_of_creditors_key(court_id, d_number_file_name),
                )
                return

            if not result:
                logger.info(
                    "Skipping row: %s in court: %s, docket: %s, no result from hidden API",
                    i,
                    court_id,
                    docket_number,
                )
                await sync_to_async(delete_redis_semaphore)(
                    "CACHE",
                    make_list_of_creditors_key(court_id, d_number_file_name),
                )
                return

            pacer_case_id = result.get("pacer_case_id")
            if not pacer_case_id:
                logger.info(
                    "Skipping row: %s in court: %s, docket: %s, no pacer_case_id found.",
                    i,
                    court_id,
                    docket_number,
                )
                await sync_to_async(delete_redis_semaphore)(
                    "CACHE",
                    make_list_of_creditors_key(court_id, d_number_file_name),
                )
                return

            logger.info("File %s doesn't exist.", html_file)
            logger.info(
                "Querying report, court_id: %s, pacer_case_id: %s docket_number: %s",
                court_id,
                pacer_case_id,
                docket_number,
            )

            # First get the POST param to ensure the same cost as in the browser.
            try:
                post_param = await report.query_post_param()
            except IndexError as exc:
                raise CourtQueryError(
                    f"Failed to obtain a valid POST param for {court_id}."
                ) from exc

            if not post_param:
                await sync_to_async(delete_redis_semaphore)(
                    "CACHE",
                    make_list_of_creditors_key(court_id, d_number_file_name),
                )
                logger.info("Invalid POST param for %s, aborting...", court_id)
                return

            await report.query(
                pacer_case_id=pacer_case_id,
                docket_number=docket_number,
                post_param=post_param,
            )
            # Save report HTML in disk.
            if report.response is None:
                raise ParsingException(
                    "The creditors report returned no response."
                )
            await sync_to_async(Path(html_file).write_text)(
                report.response.text, encoding="utf-8"
            )

        else:
            logger.info(
                "File %s already exists court: %s.", html_file, court_id
            )

        text = (await sync_to_async(Path(html_file).read_bytes)()).decode(
            "utf-8"
        )
        report._parse_text(text)
        pipe_limited_file = str(
            list_of_creditors_report_path(
                court_id, f"{court_id}-{d_number_file_name}-raw.txt"
            )
        )

        raw_data = report.data
        pipe_limited_data = raw_data.get("data", "")
        if pipe_limited_data:
            # Save report HTML in disk.
            await sync_to_async(Path(pipe_limited_file).write_text)(
                pipe_limited_data, encoding="utf-8"
            )

        if pipe_limited_data:
            await sync_to_async(make_csv_file)(
                pipe_limited_file, court_id, d_number_file_name
            )
        await sync_to_async(delete_redis_semaphore)(
            "CACHE", make_list_of_creditors_key(court_id, d_number_file_name)
        )


@retry(
    ExceptionToCheck=(
        NetworkError,
        TimeoutException,
        RemoteProtocolError,
        HTTPStatusError,
    ),
    tries=3,
    delay=5,
    backoff=2,
    logger=logger,
)
def extract_recap_document_for_opinions(rd: RECAPDocument) -> HttpxResponse:
    """Call recap-extract from doctor with retries.

    Args:
        rd: the recap document to extract

    Returns:
        Response object
    """
    response = async_to_sync(microservice)(
        service="recap-extract",
        item=rd,
        params={"strip_margin": True},
    )
    response.raise_for_status()
    return response


# Special courts whose free RECAP opinions are copied into the opinions DB,
# like district and bankruptcy courts' are. Only courts with no opinion
# scraper of their own belong here; CIT and the Court of Federal Claims have
# scrapers, so importing them from RECAP too would make duplicates.
RECAP_OPINION_SPECIAL_COURT_IDS: list[str] = ["atrc"]


@app.task(bind=True, max_retries=5, ignore_result=True)
def recap_document_into_opinions(
    self,
    task_data: TaskData | None = None,
    recap_document_id: int | None = None,
    skip_citation_finding: bool = False,
) -> TaskData | None:
    """Ingest recap document into Opinions.

    Only documents from civil cases in district courts, from bankruptcy
    courts, and from the courts in RECAP_OPINION_SPECIAL_COURT_IDS are
    imported, and only if they cite case law. Others are silently skipped.

    Args:
        self: The bound Celery task.
        task_data: dictionary that will contain the recap_document_id,
            if called inside a chain() on the scraper_pacer_free_opinions
            command. This task should be chained after the PDF has
            been downloaded from PACER
        recap_document_id: The document id to inspect and import
        skip_citation_finding: send true when calling from bulk work command
            to prevent overloading the queues with single-opinion tasks

    Returns:
        The same `task_data` that came as input
    """
    if not recap_document_id and task_data:
        recap_document_id = task_data["rd_pk"]

    logger.info("Importing recap document %s", recap_document_id)
    recap_document = (
        RECAPDocument.objects.select_related("docket_entry__docket")
        .only(
            "sha1",
            "page_count",
            "filepath_local",
            "docket_entry__date_filed",
            "docket_entry__docket__docket_number",
            "docket_entry__docket__case_name",
            "docket_entry__docket__case_name_full",
            "docket_entry__docket__case_name_short",
        )
        .get(id=recap_document_id)
    )
    docket = recap_document.docket_entry.docket

    jurisdiction = recap_document.docket_entry.docket.court.jurisdiction
    court_id = recap_document.docket_entry.docket.court.id
    # `dcd` has a regular juriscraper scraper. Avoid duplicates
    if court_id in ["dcd", "orld"]:
        return task_data
    if (
        jurisdiction not in [Court.FEDERAL_DISTRICT, Court.FEDERAL_BANKRUPTCY]
        and court_id not in RECAP_OPINION_SPECIAL_COURT_IDS
    ):
        return task_data

    if jurisdiction == Court.FEDERAL_DISTRICT:
        if "cv" not in docket.docket_number_raw.lower():
            logger.info("Skipping non-civil opinion in district court")
            return task_data

    hash_exists_qs = Opinion.objects.filter(sha1=recap_document.sha1)
    if hash_exists_qs.exists():
        logger.info("Skipping existing hash %s", recap_document.sha1)
        return task_data

    response = extract_recap_document_for_opinions(rd=recap_document)
    r = response.json()

    try:
        citations = eyecite.get_citations(
            r["content"],
            tokenizer=HYPERSCAN_TOKENIZER,
            clean_steps=["all_whitespace"],
        )
    except AttributeError:
        # Tokenizer fails with some unicode characters
        # Ex. 42\u2009U.S.C.\u2009§\u200912131 \u2009 is a small space
        # fallback to regular citation match
        logger.warning(
            "Hyperscan failed for %s, trying w/o tokenizer", recap_document
        )
        citations = eyecite.get_citations(
            r["content"], clean_steps=["all_whitespace"]
        )

    case_law_citations = filter_out_non_case_law_citations(citations)
    if len(case_law_citations) == 0:
        logger.info("No citation found for rd: %s", recap_document.id)
        return task_data

    # repeat the check just before object creation
    if hash_exists_qs.exists():
        logger.info("Skipping existing hash %s", recap_document.sha1)
        return task_data

    with transaction.atomic():
        cluster = OpinionCluster.objects.create(
            case_name_full=docket.case_name_full,
            case_name=docket.case_name,
            case_name_short=docket.case_name_short,
            docket=docket,
            date_filed=recap_document.docket_entry.date_filed,
            source=ClusterSources.RECAP,
            precedential_status=PRECEDENTIAL_STATUS.UNKNOWN,
        )
        opinion = Opinion.objects.create(
            cluster=cluster,
            type=Opinion.TRIAL_COURT,
            plain_text=r["content"],
            page_count=recap_document.page_count,
            sha1=recap_document.sha1,
            local_path=recap_document.filepath_local,
            extracted_by_ocr=r["extracted_by_ocr"],
        )

        logger.info(
            "Successfully imported https://www.courtlistener.com/opinion/%s/decision/",
            cluster.id,
        )

    # Update case name using llm
    extract_case_name_from_recap_captions.delay(cluster.pk, recap_document_id)

    if not skip_citation_finding:
        find_citations_and_parentheticals_for_opinion_by_pks.delay(
            [opinion.pk]
        )

    # Return input task data to preserve the chain in scrape_pacer_free_opinion
    return task_data


@app.task(
    bind=True,
    max_retries=5,
    retry_backoff=True,
    autoretry_for=(
        RateLimitError,
        APIConnectionError,
        ConflictError,
        InternalServerError,
        APIError,
    ),
    retry_kwargs={"max_retries": 5},
)
def extract_case_name_from_recap_captions(
    self, cluster_pk: int, recap_document_id: int | None = None
):
    """Use an LLM to extract the case names of an opinion ingested from RECAP.

    The task sends the start of the first sub_opinion's text to the LLM,
    which reads the caption and returns the full case name and the
    Bluebook-style short name (see cl.corpus_importer.case_name_llm). When
    at least one name comes back, both are saved on the OpinionCluster.

    :param self: The Celery task instance.
    :param cluster_pk: Primary key of the OpinionCluster to process.
    :param recap_document_id: RECAPDocument id, used for logging. None when
        the caller does not know it.
    :return: None
    """
    # The case-name LLM call requires a funded OpenAI key. In local
    # development the dev key has no quota, so skip the call and leave the
    # scraped case name untouched. Tests (TESTING=True) still run the real
    # code path with the LLM call mocked, and production (DEVELOPMENT=False) is
    # unaffected.
    if settings.DEVELOPMENT and not settings.TESTING:
        logger.info(
            "Skipping LLM case name extraction in development "
            "(cluster_id=%s, recap_document_id=%s)",
            cluster_pk,
            recap_document_id,
        )
        return

    OPENAI_CASE_LAW_INFERENCE_KEY = env(
        "OPENAI_CASE_LAW_INFERENCE_KEY", default=None
    )

    cluster = OpinionCluster.objects.prefetch_related("sub_opinions").get(
        pk=cluster_pk
    )
    sub_opinion = cluster.sub_opinions.all().first()

    if not sub_opinion or not sub_opinion.plain_text:
        logger.error(
            "No content extracted to find case names for cluster_id=%s, recap_document_id=%s",
            cluster_pk,
            recap_document_id,
        )
        return

    try:
        llm_response = extract_case_names(
            sub_opinion.plain_text, OPENAI_CASE_LAW_INFERENCE_KEY
        )
    except ValidationError as e:
        logger.error(
            "LLM - Response validation error for cluster_id=%s, recap_document_id=%s",
            cluster_pk,
            recap_document_id,
            extra={
                "validation_errors": e.errors(),
                "fingerprint": ["llm-casenames-validation-error"],
            },
        )
        return
    except Exception as e:
        if is_content_filter_error(e):
            # The provider refuses to finish the reply for a few documents.
            # Asking again gives the same result, so keep the names as they
            # are and do not retry.
            logger.error(
                "LLM - Reply stopped by the content filter for cluster_id=%s, recap_document_id=%s",
                cluster_pk,
                recap_document_id,
                extra={"fingerprint": ["llm-casenames-content-filter"]},
            )
            return
        # Only expect to get instructor exceptions here to track them
        capture_exception(e)
        raise

    if not isinstance(llm_response, CaseNameExtractionResponse):
        # Added this to avoid type checker errors
        logger.error("LLM - Invalid response type: %s", type(llm_response))
        return

    llm_case_name = llm_response.case_name.strip()
    llm_case_name_full = llm_response.case_name_full.strip()

    if not llm_case_name or not llm_case_name_full:
        # The LLM did not return both names, so there is nothing to save:
        # one name is never written without the other. Add extra data to
        # the dict for debugging purposes
        dict_llm_response = llm_response.model_dump()
        dict_llm_response["recap_document_id"] = recap_document_id
        dict_llm_response["cluster"] = cluster_pk
        dict_llm_response["cluster_case_name"] = cluster.case_name
        dict_llm_response["cluster_case_name_full"] = cluster.case_name_full
        logger.error("LLM - No case name returned", dict_llm_response)
        return

    with transaction.atomic():
        # Update cluster names
        cluster.case_name = llm_case_name
        cluster.case_name_full = llm_case_name_full
        # Write only the names: a full save would write back every other
        # column as it was read before the model call, undoing changes made
        # meanwhile, such as a citation count increment.
        cluster.save(
            update_fields=["case_name", "case_name_full", "date_modified"]
        )
        logger.info(
            "Case names successfully updated https://www.courtlistener.com/opinion/%s/decision/",
            cluster.id,
        )


def is_pdf(response: Response | requests.Response) -> bool:
    """Check if an HTTP response wraps a PDF file using the "Content-Type" header.

    Args:
        response: The HTTPX or requests response to check.

    Returns:
        Whether the response is a PDF file.
    """
    return (
        # HTTP header names are case-insensitive; real requests.Response
        # uses CaseInsensitiveDict, but plain dicts (e.g. in tests) don't,
        # so look up the lowercase key to be safe in both scenarios.
        response.headers.get("content-type", "")
        # MIME types are also case-insensitive
        # (https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/MIME_types)
        .lower()
        .startswith("application/pdf")
    )


@contextmanager
def download_document_in_stream(
    url: str,
    identifier: str | int,
    temp_prefix: str = "scotus_",
    require_pdf: bool = True,
) -> Iterator[tuple[IO[bytes], str] | None]:
    """Download a file in stream and yield a temporary file to avoid using too much memory.

    Args:
        url: The URL to download from.
        identifier: An identifier for logging (docket_id, rd.pk, etc.)
        temp_prefix: Prefix for the temporary file name.
        require_pdf: If True, abort when Content-Type is not
            application/pdf. Set to False to accept any file type.

    Yields:
        A (NamedTemporaryFile, sha1_hex) tuple, or None if the
        download failed or the content-type check failed.
    """

    @retry(
        (requests.ConnectionError, requests.Timeout),
        tries=3,
        delay=1,
        backoff=2,
    )
    def download_to_file(tmp_file: IO[bytes]) -> str | None:
        tmp_file.seek(0)
        # Clear any partial content from previous attempt
        tmp_file.truncate()
        hasher = hashlib.sha1()
        with requests.get(
            url,
            stream=True,
            timeout=60,
            headers={"User-Agent": COURT_REQUEST_USER_AGENT},
        ) as response:
            response.raise_for_status()
            if require_pdf and not is_pdf(response):
                logger.warning(
                    "PDF download: Expected application/pdf for %s from %s; aborting.",
                    identifier,
                    url,
                )
                return None
            for chunk in response.iter_content(chunk_size=8 * 1024):
                if chunk:
                    tmp_file.write(chunk)
                    hasher.update(chunk)
            tmp_file.flush()
            tmp_file.seek(0)
            return hasher.hexdigest()

    with NamedTemporaryFile(prefix=temp_prefix, suffix=".pdf") as tmp:
        result = download_to_file(tmp)
        if result is None:
            yield None
        else:
            yield (tmp.file, result)


@app.task(
    bind=True,
    ignore_result=True,
)
def download_qp_scotus_pdf(self, docket_id: int) -> None:
    """Download and store the SCOTUS 'Questions Presented' PDF for a docket.

    This task looks up the Docket and its ScotusDocketMetadata, extracts the
    questions_presented_url, validates that the response is a PDF, and stores
    it in the questions_presented_file field.

    Args:
        self: The bound Celery task.
        docket_id: The related Docket ID
    """
    try:
        docket = Docket.objects.get(pk=docket_id)
    except Docket.DoesNotExist:
        logger.warning(
            "SCOTUS PDF download: Docket %s does not exist; skipping.",
            docket_id,
        )
        return

    scotus_meta = ScotusDocketMetadata.objects.get(docket=docket)

    qp_url = scotus_meta.questions_presented_url
    if not qp_url:
        logger.info(
            "SCOTUS PDF download: No questions_presented_url for docket %s.",
            docket_id,
        )
        return

    # Avoid re-downloading if we already have a file.
    if scotus_meta.questions_presented_file:
        logger.info(
            "SCOTUS PDF download: questions_presented_file already present "
            "for docket %s; skipping.",
            docket_id,
        )
        return

    logger.info(
        "SCOTUS PDF download: Fetching Questions Presented PDF for docket %s "
        "from %s",
        docket_id,
        qp_url,
    )
    with download_document_in_stream(
        qp_url, docket_id, "scotus_qp_", require_pdf=True
    ) as result:
        if result is None:
            logger.error(
                "Failed to download QP file for SCOTUS Docket %s from URL %s.",
                docket_id,
                qp_url,
            )
            return

        tmp, _ = result
        filename = f"{docket_id}-qp.pdf"
        scotus_meta.questions_presented_file.save(
            filename, File(tmp), save=True
        )
    logger.info(
        "SCOTUS PDF download: Stored Questions Presented PDF for docket %s.",
        docket_id,
    )


class _EnrichedSCOTUSDocketReportAttachment(TypedDict):
    """A `SCOTUSDocketReportAttachment` with additional properties required for entry into the database."""

    description: str
    document_url: str
    document_number: int | None

    pacer_doc_id: Literal[""]
    attachment_number: int


class _EnrichedSCOTUSDocketReportDocketEntry(TypedDict):
    """A `SCOTUSDocketReportDocketEntry` with additional properties required for entry into the database."""

    date_filed: date | None
    document_number: int | None
    description: str
    description_html: str
    attachments: list[_EnrichedSCOTUSDocketReportAttachment]

    pacer_doc_id: Literal[""]
    short_description: str


def _enriched_scotus_docket_entries(
    docket_entries: Sequence[SCOTUSDocketReportDocketEntry],
) -> list[_EnrichedSCOTUSDocketReportDocketEntry]:
    """Add sequential attachment numbers and pacer_doc_id to SCOTUS attachments.

    Args:
        docket_entries: A sequence of docket entry dictionaries.

    Returns:
        A list of enriched docket entries.
    """

    def enriched_attachment(
        attachment: SCOTUSDocketReportAttachment, idx: int
    ) -> _EnrichedSCOTUSDocketReportAttachment:
        return {
            "description": attachment["description"],
            "document_url": attachment["document_url"],
            "document_number": attachment["document_number"],
            "pacer_doc_id": "",
            "attachment_number": idx,
        }

    def enriched_docket_entry(
        docket_entry: SCOTUSDocketReportDocketEntry,
    ) -> _EnrichedSCOTUSDocketReportDocketEntry:
        return {
            "date_filed": docket_entry["date_filed"],
            "document_number": docket_entry["document_number"],
            "description": docket_entry["description"],
            "description_html": docket_entry["description_html"],
            "attachments": [
                enriched_attachment(attachment, idx)
                for idx, attachment in enumerate(
                    docket_entry["attachments"], start=1
                )
            ]
            if docket_entry["attachments"]
            else [],
            "pacer_doc_id": "",
            "short_description": docket_entry["attachments"][0]["description"]
            if docket_entry["attachments"]
            else "",
        }

    return [enriched_docket_entry(de) for de in docket_entries]


def merge_scotus_document(
    docket_entry: SCOTUSDocketEntry,
    doc_data: _EnrichedSCOTUSDocketReportAttachment,
    download_file: bool = True,
) -> tuple[bool, int]:
    """Merge a single SCOTUSDocument attachment into CL.

    Checks if the document exists, creating a SCOTUSDocument object if it does
    not. Then, if the document is new, was a placeholder, has no stored file
    (e.g. its earlier download failed), or the filename has changed, fetch the
    attachment PDF, store it, and compute metadata. The download is queued
    when the current transaction commits.

    Args:
        docket_entry: The docket entry this attachment belongs to.
        doc_data: The attachment data to merge.
        download_file: Whether to trigger the PDF download and extraction
            chain. Set to False when bulk importing to avoid overwhelming Celery
            workers.

    Returns:
        Tuple with entries:
        - A flag indicating whether the document was created.
        - The pk of the SCOTUSDocument object.
    """
    document_number = doc_data["document_number"]
    url = doc_data["document_url"]
    description = doc_data["description"]
    attachment_number = doc_data["attachment_number"]

    # Retrieve existing object or create new one
    lookup = {
        "docket_entry": docket_entry,
        "document_number": document_number,
        "attachment_number": attachment_number,
    }
    try:
        scotus_document = SCOTUSDocument.objects.get(**lookup)
        created = False
    except SCOTUSDocument.DoesNotExist:
        scotus_document = SCOTUSDocument(
            **lookup, description=description, url=url
        )
        # Its PDF is downloaded next, so don't percolate it yet: it's
        # percolated once, with its text, by percolate_scotus_document.
        scotus_document.skip_percolator_request = download_file
        scotus_document.save()
        created = True

    # Existing documents need a download if their filename has changed or
    # they have no stored file, whatever their URL: a filled-in placeholder
    # never had one, and a failed download didn't store one.
    needs_download = False
    if not created:
        old_file_name = extract_file_name_from_url(scotus_document.url)
        new_file_name = extract_file_name_from_url(url)
        needs_download = (
            not scotus_document.filepath_local
            or old_file_name != new_file_name
        )

        # Update the fields
        scotus_document.description = description
        scotus_document.url = url
        # A new PDF is downloaded next, and the document is percolated once
        # its text is ready (see percolate_scotus_document), so don't
        # percolate this save too.
        scotus_document.skip_percolator_request = (
            download_file and needs_download
        )
        scotus_document.save(
            update_fields=["description", "url", "date_modified"]
        )

    if download_file and (created or needs_download):
        percolate = percolate_scotus_document.si(scotus_document.pk)
        pdf_chain = chain(
            download_scotus_document_pdf.si(scotus_document.pk),
            extract_pdf_document.s(
                check_if_needed=False, model_name="search.SCOTUSDocument"
            ),
            # Also runs when the extraction service can't extract the text,
            # so the document is still percolated with its metadata.
            percolate,
        )
        # The chain stops at a task that fails for good (e.g. an HTTP error
        # or exhausted retries), so percolate the document then too. Celery
        # applies the chain's error callback to every task in it.
        pdf_chain.link_error(percolate)
        # Queue the download once the merge commits; otherwise the worker can
        # read the document before it exists or, for a filled-in placeholder,
        # while its url is still empty.
        transaction.on_commit(pdf_chain.apply_async)

    return created, scotus_document.pk


@app.task(ignore_result=True)
def percolate_scotus_document(doc_pk: int) -> None:
    """Percolate a new SCOTUSDocument once its PDF processing is done, so search alerts match its text too.

    Runs as the last step of the document's PDF chain, and as its error
    callback when a task in the chain fails. New documents with a PDF to
    download skip percolation when they're created (see
    merge_scotus_document), so this is their first percolation. Percolation
    is still gated by PERCOLATOR_SCOTUS_SEARCH_ALERTS_ENABLED.

    Args:
        doc_pk: The SCOTUSDocument pk.
    """
    scotus_document = (
        SCOTUSDocument.objects.select_related("docket_entry__docket")
        .filter(pk=doc_pk)
        .first()
    )
    if not scotus_document:
        return
    percolate_document(ESRECAPDocument, scotus_document.pk, scotus_document)


def add_scotus_placeholder_document(docket_entry: SCOTUSDocketEntry) -> None:
    """Give a SCOTUS entry without attachments an empty placeholder document, so ES, which indexes entries through their documents, can index it. Does nothing if the entry already has a document.

    :param docket_entry: The entry to add the placeholder to.
    :return: None
    """
    if docket_entry.scotus_documents.exists():
        return
    SCOTUSDocument.objects.create(docket_entry=docket_entry)


def fill_scotus_placeholder_document(
    docket_entry: SCOTUSDocketEntry,
    attachment: _EnrichedSCOTUSDocketReportAttachment,
    download_file: bool = False,
) -> int | None:
    """Turn the entry's placeholder, if it has one, into the given attachment by giving it the attachment's numbers. merge_scotus_document then finds it and fills in the rest, instead of creating a new document and leaving the empty placeholder next to it.

    If the entry already has other documents, the placeholder is stale and
    is deleted instead, so the attachments merge as usual. If it has more
    than one placeholder, which shouldn't happen, an error is logged and
    they're left untouched.

    :param docket_entry: The entry whose placeholder to fill in.
    :param attachment: The attachment data the placeholder becomes.
    :param download_file: Whether merge_scotus_document downloads the
    placeholder's PDF next. If so, this save isn't percolated: the document
    is percolated once its text is ready.
    :return: The placeholder's pk, or None if there was none to fill in.
    """
    # unique_together treats NULLs as distinct, so it doesn't stop an entry
    # from having more than one placeholder.
    placeholders = list(
        docket_entry.scotus_documents.filter(
            url="",
            document_number__isnull=True,
            attachment_number__isnull=True,
        )[:2]
    )
    if not placeholders:
        return None
    if len(placeholders) > 1:
        logger.error(
            "Multiple placeholder SCOTUSDocuments found for "
            "SCOTUSDocketEntry %s on Docket %s.",
            docket_entry.pk,
            docket_entry.docket_id,
        )
        return None
    placeholder = placeholders[0]
    # A worker running older code, e.g. during a deploy, can add documents
    # next to the placeholder. Giving it their numbers would then break the
    # entry's unique (document_number, attachment_number) pairs.
    if docket_entry.scotus_documents.exclude(pk=placeholder.pk).exists():
        placeholder.delete()
        return None
    placeholder.document_number = attachment["document_number"]
    placeholder.attachment_number = attachment["attachment_number"]
    placeholder.skip_percolator_request = download_file
    placeholder.save(
        update_fields=["document_number", "attachment_number", "date_modified"]
    )
    return placeholder.pk


def merge_scotus_docket_entry(
    docket: Docket,
    sequence_number: str,
    input_docket_entry: _EnrichedSCOTUSDocketReportDocketEntry,
    download_file: bool = True,
) -> tuple[bool, int | None, list[int]]:
    """Merges a SCOTUS docket entry into CL.

    An entry without attachments gets an empty placeholder document, which
    becomes its first attachment once it has some.

    Args:
        docket: The docket this entry belongs to.
        sequence_number: The sequence number of the docket entry.
        input_docket_entry: The docket entry being merged.
        download_file: Whether to trigger PDF download and extraction.

    Returns:
        Tuple with the following entries:
        - A flag which is set to true when the SCOTUSDocketEntry was created.
        - The pk of the updated SCOTUSDocketEntry object.
        - A list of PKs of SCOTUSDocument objects that were created or updated.
    """
    normalize_long_description(input_docket_entry)
    with transaction.atomic():
        # Acquire lock on the docket to prevent race conditions
        Docket.objects.select_for_update().get(pk=docket.pk)
        entry_number = input_docket_entry["document_number"]
        date_filed = input_docket_entry["date_filed"]
        description = input_docket_entry["description"]
        de = None
        de_created = False
        if entry_number:
            try:
                de = SCOTUSDocketEntry.objects.get(
                    docket=docket,
                    entry_number=entry_number,
                )
            except SCOTUSDocketEntry.DoesNotExist:
                # The entry may have been merged before it had attachments,
                # when no entry number could be parsed for it. Fall back to
                # the unnumbered lookups to avoid creating a duplicate.
                pass
            except SCOTUSDocketEntry.MultipleObjectsReturned:
                logger.error(
                    "Multiple matching SCOTUSDocketEntries found for entry_number "
                    "%s on Docket %s.",
                    entry_number,
                    docket.pk,
                )
                return False, None, []

        if de is None:
            unnumbered_lookup = (
                {"entry_number__isnull": True} if entry_number else {}
            )
            try:
                de = SCOTUSDocketEntry.objects.get(
                    docket=docket,
                    description=input_docket_entry["description"],
                    date_filed=input_docket_entry["date_filed"],
                    **unnumbered_lookup,
                )
            except SCOTUSDocketEntry.DoesNotExist:
                # Check if sequence_number already exists
                try:
                    de = SCOTUSDocketEntry.objects.get(
                        docket=docket,
                        sequence_number=sequence_number,
                        **unnumbered_lookup,
                    )
                except SCOTUSDocketEntry.DoesNotExist:
                    de = SCOTUSDocketEntry(
                        docket=docket,
                        date_filed=date_filed,
                        sequence_number=sequence_number,
                    )
                    de_created = True
                except SCOTUSDocketEntry.MultipleObjectsReturned:
                    logger.error(
                        "Multiple matching SCOTUSDocketEntries found for sequence_number "
                        "%s on Docket %s (extra %r).",
                        sequence_number,
                        docket.pk,
                        unnumbered_lookup,
                    )
                    return False, None, []
            except SCOTUSDocketEntry.MultipleObjectsReturned:
                logger.error(
                    "Multiple matching SCOTUSDocketEntries found for description "
                    "%s on Docket %s (extra %r).",
                    input_docket_entry["description"],
                    docket.pk,
                    unnumbered_lookup,
                )
                return False, None, []

        # Update fields
        if entry_number:
            de.entry_number = entry_number
        de.sequence_number = sequence_number
        de.description = description
        de.date_filed = date_filed
        de.save()

        attachments = input_docket_entry["attachments"]
        if not attachments:
            add_scotus_placeholder_document(de)
            return de_created, de.pk, []

        # Merge attachments; only track newly created document PKs
        doc_pks = []
        filled_placeholder_pk = fill_scotus_placeholder_document(
            de, attachments[0], download_file=download_file
        )
        for document in attachments:
            created, doc_pk = merge_scotus_document(
                de, document, download_file=download_file
            )
            # A filled-in placeholder is a new document to callers too.
            if created or doc_pk == filled_placeholder_pk:
                doc_pks.append(doc_pk)
        return de_created, de.pk, doc_pks


def add_scotus_docket_entries(
    docket: Docket,
    docket_entries: Sequence[SCOTUSDocketReportDocketEntry],
    download_file: bool = True,
) -> tuple[list[int], bool]:
    """Add or update SCOTUS docket entries for a docket.

    Args:
        docket: The Docket to add entries to.
        docket_entries: List of docket entry dicts from the scraper.
        download_file: Whether to trigger PDF download and extraction.

    Returns:
        A two-tuple: a list of PKs of SCOTUSDocument objects that were
        created or updated across all entries, and whether any
        SCOTUSDocketEntry was newly created (there's something to alert
        subscribers about).
    """
    enriched_docket_entries = _enriched_scotus_docket_entries(docket_entries)
    sequence_numbers = create_docket_entry_sequence_numbers(
        enriched_docket_entries, "date_filed"
    )
    all_doc_pks: list[int] = []
    content_updated = False
    for sequence_number, docket_entry in zip(
        sequence_numbers, enriched_docket_entries, strict=True
    ):
        de_created, de_pk, doc_pks = merge_scotus_docket_entry(
            docket,
            sequence_number,
            docket_entry,
            download_file=download_file,
        )
        if de_pk is None:
            logger.warning(
                "Failed to merge SCOTUSDocketEntry with sequence number %s "
                "on Docket %s",
                sequence_number,
                docket.pk,
            )
            continue
        all_doc_pks.extend(doc_pks)
        if de_created:
            content_updated = True
    return all_doc_pks, content_updated


def merge_scotus_docket(
    report_data: SCOTUSDocketReportDocket,
    download_file: bool = True,
) -> tuple[Docket, bool, list[int]]:
    """Merge SCOTUS docket data into a Docket and ScotusDocketMetadata.

    This will create or update the Docket row for the SCOTUS and
    then create or update the related ScotusDocketMetadata instance.
    If any docket entry was newly created, this also triggers a docket
    alert to current subscribers.

    Args:
        report_data: A dictionary containing parsed SCOTUS docket data.
        download_file: Whether to trigger PDF download and extraction.

    Returns:
        A three-tuple: the created or updated Docket instance, whether
        the QP file should be downloaded, and a list of PKs of SCOTUSDocument
        objects that were created or updated.
    """
    with transaction.atomic():
        court = Court.objects.get(pk="scotus")
        docket_number = report_data["docket_number"]
        if not docket_number:
            raise ValueError(
                "Docket number can't be missing in SCOTUS dockets."
            )

        case_name = report_data["case_name"]
        date_filed = report_data["date_filed"]
        lower_court_name = report_data["lower_court"]

        d = async_to_sync(find_docket_object)(
            court.pk,
            None,
            docket_number,
            None,
            None,
            None,
        )

        if d.pk:
            # If the docket already exists, compound the SCRAPER source.
            d.add_scraper_source()
        else:
            # Add SCRAPER source by default if it's a new Docket.
            d.source = Docket.SCRAPER

        d.docket_number = docket_number
        d.docket_number_raw = docket_number
        d.case_name = case_name if case_name else d.case_name
        d.date_filed = date_filed if date_filed else d.date_filed
        d.appeal_from_str = (
            lower_court_name if lower_court_name else d.appeal_from_str
        )
        if lower_court_name:
            lower_court = find_court_object_by_name(
                lower_court_name, bankruptcy=False
            )
            d.appeal_from = (
                lower_court if lower_court is not None else d.appeal_from
            )

        lower_court_case_numbers = report_data["lower_court_case_numbers"]
        lower_court_case_numbers_raw = report_data[
            "lower_court_case_numbers_raw"
        ]
        lower_court_decision_date = report_data["lower_court_decision_date"]
        lower_court_rehearing_denied_date = report_data[
            "lower_court_rehearing_denied_date"
        ]
        if (
            lower_court_case_numbers
            or lower_court_decision_date
            or lower_court_rehearing_denied_date
        ):
            oci = d.originating_court_information
            # Create originating_court_information if missing
            oci = OriginatingCourtInformation() if not oci else oci

            oci.docket_number = (
                ", ".join(lower_court_case_numbers)
                if lower_court_case_numbers
                else oci.docket_number
            )
            oci.docket_number_raw = (
                lower_court_case_numbers_raw
                if lower_court_case_numbers_raw
                else oci.docket_number_raw
            )
            oci.date_judgment = (
                lower_court_decision_date
                if lower_court_decision_date
                else oci.date_judgment
            )
            oci.date_rehearing_denied = (
                lower_court_rehearing_denied_date
                if lower_court_rehearing_denied_date
                else oci.date_rehearing_denied
            )
            oci.save()
            d.originating_court_information = oci
        # Marks this as real SCOTUS content for the ES signal
        # processor's docket_belongs check -- the Docket's own
        # source=SCRAPER is indistinguishable from an opinion-scraper
        # Docket, so it can't tell them apart on its own.
        d._index_in_es = True
        normalized_parties = (
            normalize_scotus_parties(report_data["parties"])
            if report_data["parties"]
            else []
        )
        # Like RECAP: if the parties fit the attorney limit, skip
        # percolating this save; the docket is percolated after its parties
        # are indexed, so alerts on party fields can match it.
        percolate_parties = set_skip_percolation_if_parties_data(
            normalized_parties, d
        )
        scotus_metadata = (
            ScotusDocketMetadata.objects.filter(docket=d).first()
            if d.pk
            else None
        )
        capital_case = bool(report_data["capital_case"])
        if (
            scotus_metadata is not None
            and not percolate_parties
            and scotus_metadata.capital_case != capital_case
        ):
            # The metadata update below percolates the docket after this
            # save, so don't percolate it twice.
            d.skip_percolator_request = True
        d.save()

        # Merge ScotusDocketMetadata
        # TODO: replace `defaults` and `setattr` with explicit assignments
        defaults: dict = {
            "capital_case": capital_case,
            "date_discretionary_court_decision": report_data[
                "discretionary_court_decision"
            ],
        }
        if links := report_data["links"]:
            defaults["linked_with"] = links

        if qp_url := report_data["questions_presented"]:
            # Some pages use relative URLs (e.g. "../qp/14-00556qp.pdf"
            # found in 14-556.html). Resolve them against the SCOTUS base
            # URL so we always store an absolute URL.
            if not qp_url.startswith("http"):
                qp_url = urljoin("https://www.supremecourt.gov/", qp_url)
            defaults["questions_presented_url"] = qp_url

        # True for a new Docket, and for an existing one (e.g. created to
        # hold a scraped opinion) that becomes SCOTUS docket content now.
        metadata_created = scotus_metadata is None
        if scotus_metadata is None:
            scotus_metadata = ScotusDocketMetadata(docket=d)
        for field, value in defaults.items():
            setattr(scotus_metadata, field, value)
        # The parties are merged after this block. If the docket is
        # percolated after its parties are indexed (below), don't percolate
        # this metadata change now, with the old parties.
        scotus_metadata.skip_percolator_request = (
            percolate_parties or metadata_created
        )
        scotus_metadata.save()
        download_qp = bool(
            qp_url and not scotus_metadata.questions_presented_file
        )

    # Merge Parties
    if normalized_parties:
        add_parties_and_attorneys(d, normalized_parties)
    if normalized_parties or metadata_created:
        # Party rows don't trigger ES signals, and the Docket was indexed when
        # its metadata was saved, before these parties existed. A docket that
        # just became SCOTUS content (new, or an existing opinion-only docket)
        # is always percolated here: its first ES write comes from the
        # metadata save, which isn't percolated, so it's never percolated on
        # save.
        index_docket_parties_in_es.delay(
            d.pk, percolate_parties=percolate_parties or metadata_created
        )

    # Docket entries merger:
    start_time = now()
    doc_pks, content_updated = add_scotus_docket_entries(
        d, report_data["docket_entries"], download_file=download_file
    )
    if content_updated:
        newly_enqueued = enqueue_docket_alert(d.pk)
        if newly_enqueued:
            send_alert_and_webhook.delay(d.pk, start_time)

    return d, download_qp, doc_pks


@app.task(bind=True)
def process_scotus_docket(
    self,
    report_data: SCOTUSDocketReportDocket,
    download_file: bool = True,
) -> int:
    """Process and merge a SCOTUS docket report.

    This task merges the provided SCOTUS docket report data into the database,
    triggers the asynchronous download of related PDFs, and controls task
    chaining behavior based on whether new RECAPDocument records were created.

    Args:
        self: The Celery task instance.
        report_data: Parsed SCOTUS docket report data.
        download_file: Whether to trigger PDF download and extraction.

    Returns:
        The primary key of the merged Docket.
    """
    docket, download_qp, _ = merge_scotus_docket(
        report_data, download_file=download_file
    )
    if download_qp:
        download_qp_scotus_pdf.delay(docket.pk)
    return docket.pk


@app.task(
    bind=True,
    ignore_result=True,
)
def download_scotus_document_pdf(self: Task, doc_pk: int) -> int | None:
    """Download a PDF for a SCOTUS document.

    Args:
        self: The Celery task instance
        doc_pk: The primary key of the SCOTUSDocument instance
            to update the attachment for.
    """
    try:
        # The document's storage path is built from its docket, so fetch that
        # with it rather than going back for it a query at a time.
        doc = SCOTUSDocument.objects.select_related(
            "docket_entry__docket"
        ).get(pk=doc_pk)
    except SCOTUSDocument.DoesNotExist:
        logger.warning(
            "SCOTUS document PDF download: SCOTUSDocument %s does not exist; skipping.",
            doc_pk,
        )
        self.request.chain = None
        return None

    url = doc.url
    logger.info(
        "SCOTUS PDF download: Fetching PDF for SCOTUSDocument %s from %s",
        doc_pk,
        url,
    )
    with download_document_in_stream(
        url, doc_pk, "scotus_", require_pdf=True
    ) as result:
        if result is None:
            logger.error(
                "Failed to download attachment PDF for SCOTUSDocument %s from URL %s.",
                doc_pk,
                url,
            )
            # The chain stops here, so percolate the document now, with
            # its metadata only.
            percolate_scotus_document.delay(doc_pk)
            self.request.chain = None
            return None

        tmp, sha1_hash = result
        filename = (
            f"scotus.{doc.docket_entry.docket.docket_number}."
            f"{doc.document_number}."
            f"{doc.attachment_number or 0}.pdf"
        )
        downloaded_file = File(tmp)
        doc.filepath_local.save(filename, downloaded_file, save=False)
        doc.file_size = downloaded_file.size
        doc.sha1 = sha1_hash
        response = async_to_sync(doc_page_count_service)(doc)
        if response.is_success:
            doc.page_count = int(response.text)
        assert isinstance(doc.page_count, (int | type(None))), (
            "page_count must be an int or None."
        )
        doc.save()
        return doc_pk


@app.task(
    bind=True,
    autoretry_for=(
        botocore.exceptions.HTTPClientError,
        botocore.exceptions.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
    ignore_result=True,
)
def download_and_parse_scotus_docket(
    self: Task, bucket: str, s3_key: str
) -> SCOTUSDocketReportDocket | None:
    """Download a SCOTUS docket file from S3 and parse it.

    Args:
        self: The Celery task instance.
        bucket: The S3 bucket name.
        s3_key: The S3 key for the docket file.

    Returns:
        Parsed docket data dict.
    """
    logger.info("Downloading and parsing SCOTUS file: %s.", s3_key)
    storage = AWSMediaStorage(bucket_name=bucket)
    with storage.open(s3_key, "rb") as f:
        content = cast("bytes", f.read()).decode("utf-8")

    ext = s3_key.rsplit(".", 1)[-1].lower()
    match ext:
        case "json":
            parser = SCOTUSDocketReport()
        case "html":
            parser = SCOTUSDocketReportHTML()
        case "htm":
            parser = SCOTUSDocketReportHTM()
        case _:
            logger.error("Unsupported file extension: %s for %s", ext, s3_key)
            self.request.chain = None
            return None

    parser._parse_text(content)
    data = parser.data
    if not data:
        logger.error(
            "Unparsable SCOTUS Docket at bucket: %s s3_key: %s", bucket, s3_key
        )
        self.request.chain = None
        return None

    return data


def ingest_scotus_docket(docket_data: SCOTUSDocketReportDocket) -> None:
    """Trigger the SCOTUS docket ingestion task that processes a SCOTUS docket report, downloads and merges related documents, and extracts document text from the resulting PDFs.

    Args:
        docket_data: Parsed SCOTUS docket report data.
    """
    process_scotus_docket.delay(docket_data)


def _download_texas_document(texas_document_pk: int) -> int | None:
    """Download a Texas document and save it locally, then percolate it.

    Accepts any file type. PDF-specific processing (page count) is only
    performed for PDFs. Non-PDF documents are marked as OCR_UNNECESSARY.
    Extraction is only dispatched for extractable types.

    The document is percolated once its file is processed: when its text
    extraction ends, or right away if there's nothing to extract or the
    download fails. Errors raised by the download aren't handled here, so
    callers must percolate the document on those too.

    Args:
        texas_document_pk: The primary key of the TexasDocument instance to
            update the attachment for.

    Returns:
        The primary key of the downloaded TexasDocument instance, or None
        if the process failed.
    """
    document = TexasDocument.download(texas_document_pk, extract=False)
    percolate_task = percolate_texas_document.si(texas_document_pk)
    if document is None or not document.extract(on_done=percolate_task):
        percolate_task.apply_async()
    return document.pk if document else None


@app.task(
    bind=True,
    ignore_result=True,
    # No retries because download_document_in_stream already has retry logic
)
@throttle_task("2/s")
def download_texas_document(self: Task, texas_document_pk: int) -> int | None:
    """Throttled version of the Texas document download task.

    Also percolates the document once its file is processed; see
    _download_texas_document.

    Args:
        self: The Celery task instance.
        texas_document_pk: The primary key of the TexasDocument instance.

    Returns:
        The primary key of the downloaded TexasDocument instance, or None
        if the process failed.
    """
    return _download_texas_document(texas_document_pk)


@app.task(ignore_result=True)
def percolate_texas_document(texas_document_pk: int) -> None:
    """Percolate a TexasDocument once its file is processed, so search alerts match its text too.

    merge_texas_document doesn't percolate the documents whose file it
    downloads, so this is their percolation: it runs when the text
    extraction ends, whether it succeeds or not, or right after the
    download when there's nothing to extract or the download fails.
    Percolation is still gated by PERCOLATOR_TEXAS_SEARCH_ALERTS_ENABLED.

    Args:
        texas_document_pk: The TexasDocument pk.
    """
    texas_document = (
        TexasDocument.objects.select_related("docket_entry__docket")
        .filter(pk=texas_document_pk)
        .first()
    )
    if not texas_document:
        return
    percolate_document(ESRECAPDocument, texas_document.pk, texas_document)


TAMES_PENDING_SUBSCRIPTIONS_KEY = "tames:pending_subscriptions"


def merge_texas_trial_court_data(
    docket: Docket,
    docket_data: TexasCourtOfCriminalAppealsDocket | TexasSupremeCourtDocket,
) -> MergeResult:
    """Create or update a TrialCourtData object to capture trial court information for Texas SC and CCA cases.

    Args:
        docket: The docket in the SC or CCA.
        docket_data: The scraped docket data.

    Returns:
        The result of the attempted merge operation.
    """
    originating_court = docket_data["originating_court"]
    if originating_court["court_type"] == CourtType.APPELLATE.value:
        logger.info(
            "Originating court for Texas docket %s is appellate. TrialCourtData unnecessary.",
            docket.docket_number,
        )
        return MergeResult.unnecessary()
    dn_trial = originating_court["case"]
    judge_name = originating_court["judge"]
    reporter = originating_court["reporter"]
    punishment = originating_court["punishment"]
    county = originating_court["county"]
    court_id = texas_originating_court_to_court_id(originating_court)
    court = None
    court_name = originating_court["name"]
    judge = None
    if court_id:
        try:
            court = Court.objects.get(pk=court_id)
        except Court.DoesNotExist:
            logger.error("Court with ID %s not found.", court_id)
            court = None
        else:
            court_name = court.full_name
        if judge_name:
            judge = async_to_sync(lookup_judge_by_full_name)(
                name=judge_name,
                court_id=court_id,
                event_date=None,
                require_living_judge=False,
            )

    try:
        trial_court_data = TrialCourtData.objects.get(
            docket=docket,
        )
    except TrialCourtData.DoesNotExist:
        logger.info(
            "No existing TrialCourtData object found for Texas docket %s. Creating...",
            docket.docket_number,
        )
        created = True
        trial_court_data = TrialCourtData(
            docket=docket,
        )
    else:
        created = False

    new_values = {
        "docket_number_trial": dn_trial,
        "docket_number_raw_trial": dn_trial,
        "judge_str": judge_name,
        "judge": judge,
        "reporter": reporter,
        "court_name": court_name,
        "court": court,
        "punishment": punishment,
        "county": county,
    }

    updated = not created and any(
        getattr(trial_court_data, k) != v for k, v in new_values.items()
    )
    if not created and not updated:
        return MergeResult.unnecessary()

    for k, v in new_values.items():
        setattr(trial_court_data, k, v)
    trial_court_data.save()
    if created:
        return MergeResult.created("TrialCourtData", trial_court_data.pk)
    return MergeResult.updated("TrialCourtData", trial_court_data.pk)


def merge_case_transfer(case_transfer: CaseTransfer) -> MergeResult:
    """Merges a CaseTransfer object in the database by first checking if it can be used to update an existing object, and if not, creating a new object (if necessary).

    Args:
        case_transfer: The CaseTransfer object to be merged.

    Returns:
        The result of this merge attempt.
    """
    logger.info(
        "Merging CaseTransfer from docket %s in court %s to docket %s in court %s on %s with type %s.",
        case_transfer.origin_docket_number,
        case_transfer.origin_court.pk,
        case_transfer.destination_docket_number,
        case_transfer.destination_court.pk,
        case_transfer.transfer_date.isoformat(),
        case_transfer.transfer_type,
    )
    candidate_case_transfers = CaseTransfer.objects.filter(
        origin_court=case_transfer.origin_court,
        origin_docket_number=case_transfer.origin_docket_number,
        destination_court=case_transfer.destination_court,
        destination_docket_number=case_transfer.destination_docket_number,
        transfer_type=case_transfer.transfer_type,
    )
    try:
        # Try to find an existing CaseTransfer to fill in info for.
        if case_transfer.origin_docket:
            existing_case_transfer = candidate_case_transfers.get(
                origin_docket=None
            )
        else:
            existing_case_transfer = candidate_case_transfers.get(
                destination_docket=None
            )
    except CaseTransfer.MultipleObjectsReturned:
        # This should never happen
        logger.error(
            "Found multiple matching CaseTransfer objects.",
        )
        return MergeResult.failed("CaseTransfer")
    except CaseTransfer.DoesNotExist:
        logger.info(
            "Could not find existing transfer to update. Checking if transfer already exists..."
        )
        try:
            existing_case_transfer = candidate_case_transfers.get(
                origin_docket=case_transfer.origin_docket,
                destination_docket=case_transfer.destination_docket,
            )
        except CaseTransfer.MultipleObjectsReturned:
            # Should never happen
            logger.error(
                "Found multiple matching CaseTransfer objects.",
            )
            return MergeResult.failed("CaseTransfer")
        except CaseTransfer.DoesNotExist:
            logger.info(
                "Did not find existing CaseTransfer object. Creating..."
            )
            case_transfer.save()
            return MergeResult.created("CaseTransfer", case_transfer.pk)
        logger.info(
            "Identical CaseTransfer object already exists. Merge is unnecessary."
        )
        return MergeResult.unnecessary()
    else:
        logger.info(
            "Updating existing CaseTransfer %s.", existing_case_transfer.pk
        )
        if case_transfer.origin_docket:
            existing_case_transfer.origin_docket = case_transfer.origin_docket
        else:
            existing_case_transfer.destination_docket = (
                case_transfer.destination_docket
            )
        existing_case_transfer.save()
        return MergeResult.updated("CaseTransfer", existing_case_transfer.pk)


def merge_texas_document(
    docket_entry: TexasDocketEntry,
    input_document: TexasCaseDocument,
    download_attachments: bool = True,
) -> MergeResult:
    """Merge a single TexasCaseDocument object into CL.

    Checks if the document exists, creating a TexasDocument object if it does
    not. Then, if the document is new or has changed (media_version_id is
    different, fetch the attachment PDF, store it, compute metadata, and
    mark the document as available.

    Args:
        docket_entry: The docket entry this attachment belongs to.
        input_document: The attachment to merge.
        download_attachments: Whether to download docket entry attachments.

    Returns:
        The result of the merge operation.
    """
    try:
        texas_document = TexasDocument.objects.get(
            media_id=input_document["media_id"],
            docket_entry=docket_entry,
        )
    except TexasDocument.DoesNotExist:
        existed = False
        needs_update = True
        texas_document = TexasDocument(
            media_id=input_document["media_id"],
            docket_entry=docket_entry,
        )
    else:
        existed = True
        needs_update = (
            str(texas_document.media_version_id)
            != input_document["media_version_id"]
            or not texas_document.filepath_local
        )

    if needs_update:
        texas_document.description = input_document["description"]
        texas_document.media_version_id = UUID(
            input_document["media_version_id"]
        )
        texas_document.url = input_document["document_url"]
        if texas_document.filepath_local:
            texas_document.filepath_local.delete(save=False)
        texas_document.filepath_local = ""
        texas_document.ocr_status = None
        texas_document.processing_error = None
        # Its file is downloaded next, so don't percolate it yet: it's
        # percolated once, with its text, by percolate_texas_document.
        texas_document.skip_percolator_request = download_attachments
        texas_document.save()
        if download_attachments:
            download = download_texas_document.si(texas_document.pk)
            # A download that ends with an error (e.g. the court refusing it)
            # doesn't reach the percolation, so percolate the document then.
            download.link_error(percolate_texas_document.si(texas_document.pk))
            # Queue the download once the merge commits; otherwise the worker
            # can read the document before it exists.
            transaction.on_commit(download.apply_async)
        if existed:
            return MergeResult.updated("TexasDocument", texas_document.pk)
        return MergeResult.created("TexasDocument", texas_document.pk)

    return MergeResult.unnecessary()


@transaction.atomic
def merge_texas_docket_entry(
    docket: Docket,
    sequence_number: str,
    case_event: TexasCaseEvent | TexasSupremeCourtCaseEvent,
    appellate_brief: TexasAppellateBrief
    | TexasSupremeCourtAppellateBrief
    | None = None,
    download_attachments: bool = True,
) -> MergeResult:
    """Merges a Texas docket entry into CL.

    Args:
        docket: The docket this entry belongs to.
        sequence_number: The sequence number of the docket entry.
        case_event: The docket entry information being merged.
        appellate_brief: Appellate brief information if the docket entry is
            an appellate brief, None otherwise.
        download_attachments: Whether to download docket entry attachments.

    Returns:
        The result of the merge operation.
    """
    logger.info(
        "Merging TexasDocketEntry with sequence number %s into Docket %s",
        sequence_number,
        docket.pk,
    )
    appellate_brief_flag = bool(appellate_brief)
    Docket.objects.select_for_update().get(pk=docket.pk)
    docket_entries = TexasDocketEntry.objects.filter(
        docket=docket,
        date_filed=case_event["date"],
        entry_type=case_event["type"],
        appellate_brief=appellate_brief_flag,
    )

    docket_entry = None
    try:
        docket_entry = docket_entries.get()
    except TexasDocketEntry.DoesNotExist:
        pass
    except TexasDocketEntry.MultipleObjectsReturned:
        # More filtering needed
        matching_sequence_numbers = docket_entries.filter(
            sequence_number=sequence_number
        )
        try:
            docket_entry = matching_sequence_numbers.get()
        except TexasDocketEntry.MultipleObjectsReturned:
            logger.error(
                "Multiple matching TexasDocketEntries found for sequence number %s on Docket %s.",
                sequence_number,
                docket.pk,
            )
            docket_entry = matching_sequence_numbers.first()
        except TexasDocketEntry.DoesNotExist:
            logger.error(
                "Could not find matching TexasDocketEntry with sequence number %s on Docket %s. Creating new docket entry, which may be a duplicate...",
                sequence_number,
                docket.pk,
            )
    else:
        logger.info(
            "Found existing TexasDocketEntry for sequence number %s on Docket %s. Updating entry.",
            sequence_number,
            docket.pk,
        )

    created = False
    if not docket_entry:
        docket_entry = TexasDocketEntry(
            docket=docket,
            date_filed=case_event["date"],
            entry_type=case_event["type"],
            appellate_brief=appellate_brief_flag,
        )
        created = True

    docket_entry.sequence_number = sequence_number
    docket_entry.description = (
        appellate_brief["description"] if appellate_brief else ""
    )
    docket_entry.disposition = case_event["disposition"]
    docket_entry.remarks = cast("str", case_event.get("remarks", ""))
    docket_entry.save()

    logger.info(
        "Merging attachments for TexasDocketEntry %s on Docket %s",
        docket_entry.pk,
        docket.pk,
    )
    result = (
        MergeResult.created("TexasDocketEntry", docket_entry.pk)
        if created
        else MergeResult.updated("TexasDocketEntry", docket_entry.pk)
    )
    for document in case_event["attachments"]:
        result = MergeResult.union(
            result,
            merge_texas_document(
                docket_entry,
                document,
                download_attachments=download_attachments,
            ),
        )
    return result


def merge_texas_docket_entries(
    docket: Docket,
    case_events: list[TexasCaseEvent] | list[TexasSupremeCourtCaseEvent],
    appellate_briefs: list[TexasAppellateBrief]
    | list[TexasSupremeCourtAppellateBrief],
    download_attachments: bool = True,
) -> MergeResult:
    """Merges a list of Texas case events and Texas appellate briefs for a given docket into CL.

    Args:
        docket: The parent docket.
        case_events: Scraped case events.
        appellate_briefs: Scraped appellate briefs.
        download_attachments: Whether to download attachments.

    Returns:
        The result of the merge operation.
    """
    brief_iter = iter(appellate_briefs)
    next_brief = next(brief_iter, None)

    result = MergeResult()
    for case_event, sequence_number in zip(
        case_events, create_docket_entry_sequence_numbers(case_events)
    ):
        appellate_brief = None
        if (
            next_brief is not None
            and case_event["date"] == next_brief["date"]
            and case_event["type"] == next_brief["type"]
            and case_event["attachments"] == next_brief["attachments"]
        ):
            appellate_brief = next_brief
            next_brief = next(brief_iter, None)
        result = MergeResult.union(
            result,
            merge_texas_docket_entry(
                docket,
                sequence_number,
                case_event,
                appellate_brief,
                download_attachments=download_attachments,
            ),
        )

    return result


def normalize_texas_parties(
    parties: list[TexasCaseParty],
) -> list[dict[str, Any]]:
    """Transform Texas court party data to PACER-like format.

    This allows reuse of the existing add_parties_and_attorneys() method for
    Texas court data.

    Args:
        parties: List of party dicts in Texas format.

    Returns:
        List of party dicts in PACER-like format compatible with
        add_parties_and_attorneys()
    """
    return [
        {
            "name": party["name"],
            "type": party["type"],
            "date_terminated": None,
            "extra_info": "",
            "attorneys": [
                {
                    "name": attorney,
                    "contact": attorney,
                    "roles": ["LEAD_ATTORNEY"] if i == 0 else ["UNKNOWN"],
                }
                for i, attorney in enumerate(
                    [rep for rep in party["representatives"] if len(rep) > 0]
                )
            ],
        }
        for party in parties
    ]


def texas_docket_has_valid_appellate_info(
    docket_data: TexasCourtOfCriminalAppealsDocket | TexasSupremeCourtDocket,
) -> bool:
    """Helper method returning whether a scraped Texas docket has appellate case info.

    Checks that the docket court is not an appellate court (cases in appellate
    courts cannot be appealed to appellate courts) and that the "appeals_court"
    entry of docket data is filled in.

    Args:
        docket_data: The scraped docket data.

    Returns:
        Whether the docket has appellate case information.
    """
    return docket_data["appeals_court"]["court_id"] != CourtID.UNKNOWN.value


def merge_texas_parties(
    docket: Docket, parties: list[TexasCaseParty]
) -> MergeResult:
    """Merge Texas case parties and attorneys into the given docket.

    This function takes a docket and a list of parties associated with a Texas
    case, normalizes the parties into a PACER-like format, and incorporates
    them along with their associated attorneys into the docket using
    add_parties_and_attorneys().

    Args:
        docket: The docket to which parties and attorneys should be added.
        parties: The parties involved in the Texas case.

    Returns:
        A MergeResult indicating the operation succeeded. Note that
        create and update flags are always False and pk is always None since
        add_parties_and_attorneys does not return this information.
    """
    add_parties_and_attorneys(docket, normalize_texas_parties(parties))
    return MergeResult.unnecessary()


def merge_texas_docket_originating_court(
    docket: Docket,
    docket_data: TexasCourtOfAppealsDocket
    | TexasCourtOfCriminalAppealsDocket
    | TexasSupremeCourtDocket,
) -> MergeResult:
    """Merge originating court information into the given Texas docket.

    Args:
        docket: The docket to add the originating court to.
        docket_data: The docket data from Juriscraper.

    Returns:
        The result of the merge operation.
    """
    if docket_data[
        "court_type"
    ] == CourtType.SUPREME and texas_docket_has_valid_appellate_info(
        docket_data
    ):
        ocd = docket_data["appeals_court"]
        if not ocd["case_number"]:
            logger.warning(
                "Skipping merge of OCI for Texas docket %s due to missing originating court docket number.",
                docket.docket_number,
            )
            return MergeResult.failed("OriginatingCourtInformation")
        oc_dn = sorted(ocd["case_number"])[0]
        oc_reporter = ""
        oc_judge = ocd["justice"]
        oc_id = texas_js_court_id_to_court_id(ocd["court_id"])
    elif (
        docket_data["originating_court"]["court_type"]
        != CourtType.UNKNOWN.value
    ):
        ocd = docket_data["originating_court"]
        oc_dn = ocd["case"]
        oc_reporter = ocd["reporter"]
        oc_judge = ocd["judge"]
        oc_id = texas_originating_court_to_court_id(ocd)
    else:
        logger.warning(
            "Skipping merge of OCI for Texas docket %s due to unknown originating court type.",
            docket.docket_number,
        )
        return MergeResult.failed("OriginatingCourtInformation")

    created = False
    if not docket.originating_court_information:
        created = True
        docket.originating_court_information = OriginatingCourtInformation()

    oci = docket.originating_court_information

    oci.docket_number = oc_dn
    oci.docket_number_raw = oc_dn
    oci.court_reporter = oc_reporter
    oci.assigned_to_str = oc_judge
    # Only update judge if we're able to associate them with a court.
    if oc_id:
        async_to_sync(lookup_judge_by_full_name_and_set_attr)(
            item=oci,
            target_field="assigned_to",
            full_name=oc_judge,
            court_id=oc_id,
            event_date=None,
            require_living_judge=False,
        )
    oci.save()
    if created:
        docket.save()
        return MergeResult.created("OriginatingCourtInformation", oci.pk)
    return MergeResult.updated("OriginatingCourtInformation", oci.pk)


def merge_texas_case_transfers(
    docket: Docket,
    docket_data: TexasCourtOfAppealsDocket
    | TexasCourtOfCriminalAppealsDocket
    | TexasSupremeCourtDocket,
) -> MergeResult:
    """This method creates or updates up any `CaseTransfer` objects which point to or originate from a given docket to capture appeal and work sharing information.

    If a `CaseTransfer` exists with the same origin and destination docket
    numbers and court fields as one we want to create, update the origin or
    destination docket foreign key field to point to this docket. This allows
    us to merge `CaseTransfer` objects for which we only have partial
    information and complete the information at a later time (or never if the
    origin/destination is a court we don't scrape).

    Args:
        docket: The docket to add the appeal information to.
        docket_data: The docket data from Juriscraper.

    Returns:
        The result of the CaseTransfer merge operation
    """
    logger.info(
        "Determining transfers for docket %s in court %s...",
        docket.docket_number,
        docket.court.pk,
    )

    originating_court = docket_data["originating_court"]
    oc_type = originating_court["court_type"]
    oc_dn: str = originating_court["case"]
    ac_id: str = (
        docket_data["appeals_court"]["court_id"]
        if docket_data["court_type"] == CourtType.SUPREME
        else ""
    )
    ac_dns: list[str] = (
        docket_data["appeals_court"]["case_number"]
        if docket_data["court_type"] == CourtType.SUPREME
        else []
    )
    trial_court_id = texas_originating_court_to_court_id(originating_court)
    appeal_transfer_origin_court_id: str | None = ""
    appeal_transfer_origin_dns: list[str] = []

    transfers = []

    match docket_data["court_id"]:
        # Death penalty cases are automatically appealed to the CCA so the
        # appellate court may be missing.
        case CourtID.COURT_OF_CRIMINAL_APPEALS.value if (
            ac_id == CourtID.UNKNOWN.value
        ):
            logger.info(
                "Docket %s in the CCA is a death penalty appeal",
                docket.docket_number,
            )

            if not trial_court_id:
                logger.error(
                    "Unable to determine trial court ID for Texas docket %s to create death penalty appeal CaseTransfer",
                    docket.docket_number,
                )
                return MergeResult.failed("CaseTransfer")

            appeal_transfer_origin_dns = [oc_dn]
            appeal_transfer_origin_court_id = trial_court_id
        case CourtID.COURT_OF_CRIMINAL_APPEALS.value:
            logger.info(
                "Docket %s is a non-death penalty CCA docket",
                docket.docket_number,
            )

            appeal_transfer_origin_dns = ac_dns
            appeal_transfer_origin_court_id = texas_js_court_id_to_court_id(
                ac_id
            )
        case CourtID.SUPREME_COURT.value if ac_id == CourtID.UNKNOWN.value:
            if oc_type == CourtType.UNKNOWN.value:
                logger.warning(
                    "Found Texas SC docket with no originating or appellate information (docket number %s).",
                    docket.docket_number,
                )

                return MergeResult.failed("CaseTransfer")

            logger.warning(
                "Found Texas SC docket with originating information but no appellate information (docket number %s). Falling back to using trial court to create appeal type transfer.",
                docket.docket_number,
            )

            appeal_transfer_origin_dns = [oc_dn]
            appeal_transfer_origin_court_id = trial_court_id
        case CourtID.SUPREME_COURT.value:
            logger.info("Docket %s is a SC docket", docket.docket_number)
            appeal_transfer_origin_court_id = texas_js_court_id_to_court_id(
                ac_id
            )
            appeal_transfer_origin_dns = ac_dns
        case _ if docket_data["court_type"] == CourtType.APPELLATE:
            logger.info(
                "Docket %s is an appellate docket", docket.docket_number
            )

            appeal_transfer_origin_court_id = trial_court_id
            appeal_transfer_origin_dns = [oc_dn]

            transfer_from = docket_data.get("transfer_from")
            if transfer_from:
                logger.info(
                    "Appellate docket %s has an incoming transfer",
                    docket.docket_number,
                )

                coa_transfer_date = transfer_from["date"]
                # If the transfer date is absent or empty, assume it matches the filing date
                if not coa_transfer_date:
                    logger.warning(
                        "Missing transfer date for transfer of docket %s. Defaulting to filing date.",
                        docket.docket_number,
                    )
                    coa_transfer_date = docket_data["date_filed"]

                coa_transfer_origin_court_id = texas_js_court_id_to_court_id(
                    transfer_from["court_id"]
                )

                if not coa_transfer_origin_court_id:
                    logger.warning(
                        "Could not determine origin court for workload transfer of docket %s. Skipping workload transfer.",
                        docket.docket_number,
                    )
                else:
                    try:
                        coa_transfer_origin_court = Court.objects.get(
                            pk=coa_transfer_origin_court_id
                        )
                    except Court.DoesNotExist:
                        logger.error(
                            "Court with ID %s not found while populating CaseTransfer.origin_court.",
                            coa_transfer_origin_court_id,
                        )
                    else:
                        # Texas Government Code 73.001 (accessed 2026-02-23)
                        coa_transfer_type = (
                            CaseTransfer.JURISDICTION
                            if docket_data["court_id"]
                            == CourtID.FIFTEENTH_COURT_OF_APPEALS.value
                            else CaseTransfer.WORKLOAD
                        )
                        transfers.append(
                            CaseTransfer(
                                origin_court=coa_transfer_origin_court,
                                origin_docket_number=transfer_from[
                                    "origin_docket"
                                ],
                                destination_court=docket.court,
                                destination_docket_number=docket.docket_number,
                                destination_docket=docket,
                                transfer_date=coa_transfer_date,
                                transfer_type=coa_transfer_type,
                            )
                        )
        case _:
            logger.error(
                "Unrecognized Texas court ID %s and type %s while creating CaseTransfer",
                docket_data["court_id"],
                docket_data["court_type"],
            )

            return MergeResult.failed("CaseTransfer")

    if appeal_transfer_origin_court_id:
        try:
            appeal_origin_court = Court.objects.get(
                pk=appeal_transfer_origin_court_id
            )
        except Court.DoesNotExist:
            logger.error(
                "Court with ID %s not found while populating CaseTransfer.origin_court with appeal type.",
                appeal_transfer_origin_court_id,
            )
        else:
            transfers.extend(
                CaseTransfer(
                    destination_court=docket.court,
                    destination_docket_number=docket.docket_number,
                    destination_docket=docket,
                    origin_court=appeal_origin_court,
                    origin_docket_number=appeal_transfer_origin_dn,
                    transfer_date=docket_data["date_filed"],
                    transfer_type=CaseTransfer.APPEAL,
                )
                for appeal_transfer_origin_dn in appeal_transfer_origin_dns
            )

    result = MergeResult()
    for transfer in transfers:
        result = MergeResult.union(result, merge_case_transfer(transfer))
    return result


def merge_texas_docket(
    docket_data: TexasCourtOfAppealsDocket
    | TexasCourtOfCriminalAppealsDocket
    | TexasSupremeCourtDocket,
    download_attachments: bool = True,
) -> MergeResult:
    """Merges scraped data from a Texas docket into the `Docket` table.

    When the merge creates docket entries, it also queues the docket alert
    for the docket's subscribers, like the SCOTUS merger does. Updated
    entries don't send alerts.

    Args:
        docket_data: The scraped Texas docket data.
        download_attachments: Whether to download docket entry attachments.

    Returns:
        The result of the merge operation.
    """
    court_id = texas_js_court_id_to_court_id(docket_data["court_id"])
    docket_number = docket_data["docket_number"]
    logger.info("Merging Texas docket %s", docket_number)

    if docket_data["court_type"] == CourtType.UNKNOWN.value:
        logger.error("Texas docket %s has unknown court type", docket_number)
        return MergeResult.failed("Docket")
    if court_id is None:
        logger.error(
            "Could not determine Court pk for Texas docket %s with court ID %s",
            docket_number,
            docket_data["court_id"],
        )
        return MergeResult.failed("Docket")

    with transaction.atomic():
        docket = None
        if docket_data["court_type"] == CourtType.APPELLATE:
            logger.info(
                "Docket is appellate. Checking if disaggregation is necessary..."
            )
            docket = async_to_sync(find_docket_object)(
                court_id="texapp",
                pacer_case_id=None,
                docket_number=docket_number,
                federal_defendant_number=None,
                federal_dn_judge_initials_assigned=None,
                federal_dn_judge_initials_referred=None,
                docket_source=Docket.SCRAPER,
                allow_create=False,
            )
            if docket is not None:
                logger.info(
                    "Disaggregated Texas appellate docket %s", docket_number
                )
                docket.court_id = court_id
        if docket is None:
            docket = async_to_sync(find_docket_object)(
                court_id=court_id,
                pacer_case_id=None,
                docket_number=docket_number,
                federal_defendant_number=None,
                federal_dn_judge_initials_assigned=None,
                federal_dn_judge_initials_referred=None,
                docket_source=Docket.SCRAPER,
                allow_create=True,
            )
        docket_created = docket.pk is None
        docket.add_scraper_source()
        docket.docket_number = docket_number
        docket.docket_number_core = make_texas_docket_number_core(
            docket_number
        )
        docket.date_filed = docket_data["date_filed"]
        docket.cause = docket_data["case_type"]
        docket.case_name = docket_data["case_name"]
        docket.case_name_full = docket_data["case_name_full"]
        docket.docket_number_raw = docket_number
        # Marks this as TAMES content for the ES signal processor's
        # docket_belongs check, since its source=SCRAPER is the same as an
        # opinion-scraper Docket's.
        docket._index_in_es = True
        percolate_parties = set_skip_percolation_if_parties_data(
            normalize_texas_parties(docket_data["parties"]), docket
        )
        originating_court_merge_result = merge_texas_docket_originating_court(
            docket, docket_data
        )

        if docket_data[
            "court_type"
        ] == CourtType.SUPREME and texas_docket_has_valid_appellate_info(
            docket_data
        ):
            lower_court_data = docket_data["appeals_court"]
            lower_court_id = texas_js_court_id_to_court_id(
                lower_court_data["court_id"]
            )
            lower_court_name = lower_court_data["district"]
        else:
            lower_court_data = docket_data["originating_court"]
            lower_court_id = texas_originating_court_to_court_id(
                lower_court_data
            )
            lower_court_name = lower_court_data.get("name", "")

        # Assumes that we will only fail to generate a court ID for trial courts and never appellate courts
        if lower_court_id:
            try:
                lower_court = Court.objects.get(pk=lower_court_id)
            except Court.DoesNotExist:
                logger.error(
                    "Could not find lower court with ID %s to set appeal_from for Texas docket.",
                    lower_court_id,
                )
            else:
                docket.appeal_from = lower_court
                lower_court_name = lower_court.full_name
        docket.appeal_from_str = lower_court_name

        docket.save()

    if docket_data["court_type"] == CourtType.SUPREME:
        trial_court_result = merge_texas_trial_court_data(docket, docket_data)
    else:
        trial_court_result = MergeResult.unnecessary()

    party_merge_result = merge_texas_parties(docket, docket_data["parties"])
    if docket_data["parties"]:
        # Party rows don't trigger ES signals, and the Docket was indexed
        # before these parties existed.
        index_docket_parties_in_es.delay(
            docket.pk, percolate_parties=percolate_parties
        )

    start_time = now()
    entry_merge_result = merge_texas_docket_entries(
        docket,
        docket_data["case_events"],
        docket_data["appellate_briefs"],
        download_attachments=download_attachments,
    )
    if entry_merge_result.creates.get("TexasDocketEntry"):
        newly_enqueued = enqueue_docket_alert(docket.pk)
        if newly_enqueued:
            send_alert_and_webhook.delay(docket.pk, start_time)

    merge_case_transfer_result = merge_texas_case_transfers(
        docket, docket_data
    )

    result = MergeResult.union(
        originating_court_merge_result, trial_court_result
    )
    result = MergeResult.union(result, party_merge_result)
    result = MergeResult.union(result, entry_merge_result)
    result = MergeResult.union(result, merge_case_transfer_result)
    bucket = result.creates if docket_created else result.updates
    bucket.setdefault("Docket", set()).add(docket.pk)

    if not result.success:
        logger.error(
            "One or more steps in Texas case merging failed for docket %s (pk %s) in court %s. Failures: %s",
            docket_number,
            docket.pk,
            court_id,
            result.failures,
        )

    return result


@app.task(
    bind=True,
    max_retries=5,
    ignore_result=True,
)
@time_call(logger)
def texas_ingest_docket_task(
    task: Task,
    i: tuple[bytes, TexasDocketMeta],
    download_attachments: bool = True,
    subscription_data: str | None = None,
) -> MergeResult:
    """Task to parse and merge a Texas docket.

    Args:
        task: The Celery task.
        i: Tuple with the following entries:
            - Bytes string to parse.
            - Docket metadata.
        download_attachments: Whether to download docket entry attachments.
        subscription_data: Optional JSON string to add to the pending
            subscriptions Redis SET when a new docket is created.

    Returns:
        The result of the merge operation.
    """
    content, meta = i
    logger.info("Attempting to parse Texas docket %s...", meta.case_number)
    try:
        match meta.court_code:
            case "cossup":
                parser = TexasSupremeCourtScraper()
            case "coscca":
                parser = TexasCourtOfCriminalAppealsScraper()
            case court_code if court_code.startswith("coa"):
                parser = TexasCourtOfAppealsScraper(meta.court_code)
            case _:
                logger.error(
                    "Unrecognized Texas court type %s. Cannot parse docket %s.",
                    meta.court_code,
                    meta.case_number,
                )
                task.request.chain = None
                return MergeResult.failed("Docket")

        parser._parse_text(content.decode("utf-8"))
        docket_data = parser.data
        if not docket_data:
            raise ValueError("Docket parser failed to produce a valid Docket")
    except Exception as e:
        logger.error(
            "Encountered error parsing Texas docket at URL %s: %s",
            meta.case_url,
            str(e),
        )
        task.request.chain = None
        return MergeResult.failed("Docket")
    result = merge_texas_docket(
        docket_data, download_attachments=download_attachments
    )
    if subscription_data and result.create:
        redis = get_redis_interface("CACHE")
        added = redis.sadd(TAMES_PENDING_SUBSCRIPTIONS_KEY, subscription_data)
        if not added:
            logger.info(
                "TAMES subscription already pending, skipping: %s",
                subscription_data,
            )
    return result


@app.task(
    autoretry_for=(
        botocore.exceptions.HTTPClientError,
        botocore.exceptions.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
    ignore_result=True,
)
def default_corpus_download_task(
    bucket: str, s3_key: str
) -> tuple[bytes, str, str]:
    """Downloads a scraped file from S3 and returns it for parsing.

    Args:
        bucket: S3 bucket name.
        s3_key: S3 key to download file from.

    Returns:
        Tuple with entries: Bytes of downloaded file, the bucket
        parameter, and the s3_key parameter.
    """
    logger.info("Downloading file from S3: %s", s3_key)
    storage = AWSMediaStorage(bucket_name=bucket)
    with storage.open(s3_key, "rb") as f:
        content = f.read()
    return content, bucket, s3_key


@app.task(
    autoretry_for=(
        botocore.exceptions.HTTPClientError,
        botocore.exceptions.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
    ignore_result=True,
)
@time_call(logger)
def texas_corpus_download_task(
    docket: tuple[str, str],
    docket_meta: tuple[str, str],
) -> tuple[bytes, TexasDocketMeta]:
    """Downloads a scraped file from S3 and returns it for parsing.

    Args:
        docket: Tuple of S3 bucket name and key where docket HTML is stored.
        docket_meta: Tuple of S3 bucket name and key where docket metadata\
            is stored.

    Returns:
        Tuple with entries: Bytes of downloaded file, dictionary with\
        response headers, and docket metadata.
    """
    storage = AWSMediaStorage(bucket_name=docket[0])
    logger.info(
        "Downloading docket HTML from S3: (Bucket: %s; Path: %s)",
        docket[0],
        docket[1],
    )
    with storage.open(docket[1], "rb") as f:
        content = f.read()

    storage = AWSMediaStorage(bucket_name=docket_meta[0])
    logger.info(
        "Downloading docket meta from S3: (Bucket: %s; Path: %s)",
        docket_meta[0],
        docket_meta[1],
    )
    with storage.open(docket_meta[1], "r") as f:
        meta = TexasDocketMeta.model_validate_json(f.read())

    return content, meta


@app.task(
    autoretry_for=(
        botocore.exceptions.HTTPClientError,
        botocore.exceptions.ConnectionError,
    ),
    max_retries=5,
    retry_backoff=10,
    ignore_result=True,
)
@time_call(logger)
def fl_corpus_download_task(bucket: str, key: str) -> tuple[bytes, str, str]:
    """Downloads a scraped file from S3 and returns it for parsing.

    Args:
        bucket: S3 bucket name docket data is stored.
        key: S3 key where docket data is stored

    Returns:
        Tuple of:
        - The bytes of the parsed JSON retrieved from S3
        - The bucket name
        - The S3 key
    """
    storage = AWSMediaStorage(bucket_name=bucket)
    logger.info(
        "Downloading docket JSON from S3: (Bucket: %s; Path: %s)",
        bucket,
        key,
    )
    with storage.open(key, "rb") as f:
        content = f.read()

    return content, bucket, key


@app.task(
    bind=True,
    ignore_result=True,
    autoretry_for=(CourtRefused,),
    max_retries=5,
    retry_backoff=5 * 60,
    retry_backoff_max=60 * 60,
    # Jitter picks a wait anywhere between zero and the backoff, which can
    # retry while the court is still refusing us.
    retry_jitter=False,
)
@throttle_task("2/s")
def download_fl_document(self: Task, fl_document_pk: int) -> int | None:
    """Download a Florida document and save it locally.

    Accepts any file type. PDF-specific processing (page count) is only
    performed for PDFs. A refusal from the court is retried with backoff and
    fails the task once the retries are exhausted.

    Args:
        self: The Celery task instance.
        fl_document_pk: The primary key of the `FloridaDocument` instance to
            update the attachment for.

    Returns:
        The primary key of the downloaded `FloridaDocument` instance, or None
        if the process failed.
    """
    document = FloridaDocument.download(fl_document_pk)
    return document.pk if document else None


@app.task(bind=True, max_retries=5, ignore_result=True)
def fl_ingest_docket_task(
    task: Task,
    download_result: tuple[bytes | FloridaCase, str, str],
    download_attachments: bool = True,
) -> MergeResult:
    """Task to parse and merge a Florida docket.

    Args:
        task: The Celery task.
        download_result: Tuple of:
            - The bytes of the parsed JSON retrieved from S3 or the fully parsed case.
            - The S3 bucket this case was retrieved from. Used for error messages. May be blank for tasks spawned from the
            poller daemon as we don't have a good way to access the bucket there.
            - The S3 key this case was retrieved from. Used for error messages.
        download_attachments: Whether to download docket entry attachments.

    Returns:
        The result of the merge operation.
    """
    case_bytes, bucket, key = download_result
    if isinstance(case_bytes, bytes):
        try:
            case = FloridaCase.deserialize(case_bytes.decode())
        except Exception:
            logger.exception(
                "Failed to deserialize Florida case stored in %s at %s",
                bucket,
                key,
            )
            return MergeResult.failed("Docket")
    else:
        case = case_bytes
    logger.info(
        "Attempting to merge Florida case %s",
        case.docket_number,
    )
    # Due to an oversight in the scraper, dockets with more than one page of entries may have duplicates. We want to log
    # these so they can be captured and fixed later.
    de_total = len(case.entries)
    de_unique = len(set(e.docket_entry_uuid for e in case.entries))
    if de_unique < de_total or de_total > 50:
        logger.error(
            "Florida case %s may have duplicate entries (%d total; %d unique)",
            case.docket_number,
            de_total,
            de_unique,
        )

    merger = FloridaDocketMerger(scrape=case, params=case.entries)
    with transaction.atomic():
        result = merger.merge()
    if result.failures:
        logger.error(
            "An error occurred while merging Florida case %s: %s",
            case.docket_number,
            result.failures,
        )
    if download_attachments:
        merged_pks = result.creates.get(
            FloridaDocument.__name__, set()
        ) | result.updates.get(FloridaDocument.__name__, set())
        # An update to a document that already has a file only changed its
        # metadata (a changed link UUID is matched back to the same document
        # by title), so it needs no download.
        attachment_pks = list(
            FloridaDocument.objects.filter(
                pk__in=merged_pks, filepath_local=""
            ).values_list("pk", flat=True)
        )
        logger.info("Downloading FloridaDocuments: %r", attachment_pks)
        for pk in attachment_pks:
            download_fl_document.si(pk).apply_async()
    return result


@app.task(
    bind=True,
    ignore_result=True,
    autoretry_for=(CourtRefused,),
    max_retries=5,
    retry_backoff=5 * 60,
    retry_backoff_max=60 * 60,
    # Jitter picks a wait anywhere between zero and the backoff, which can
    # retry while the court is still refusing us.
    retry_jitter=False,
)
def download_state_document(
    self: Task,
    model_name: str,
    pk: int,
    skip_extraction: bool,
    extraction_queue: str,
) -> int | None:
    """Celery task to download the file for a state document and store it in S3.

    A refusal from the court is retried with backoff and fails the task once
    the retries are exhausted.

    Args:
        self: The bound Celery task.
        model_name: The name of the state document model (must be a subclass of `AbstractStateDocument`).
        pk: The primary key of the object to download.
        skip_extraction: Skip the extraction step.
        extraction_queue: The celery queue to use for OCR extraction.

    Returns:
        The pk of the downloaded document, or None if the download failed.
    """
    model = apps.get_model(model_name)
    # Any model passed in should already be an `AbstractStateDocument`. Verify it for the type checker.
    assert issubclass(model, AbstractStateDocument)
    instance = model.download(
        pk, extract=not skip_extraction, queue=extraction_queue
    )
    return instance.pk if instance else None


STATE_SCRAPE_MERGE_RETRIES = 3

STATE_SCRAPE_MERGE_BACKOFF = 10


@app.task(
    bind=True, max_retries=STATE_SCRAPE_MERGE_RETRIES, ignore_result=True
)
def merge_state_scrape_row(
    self: Task,
    loader: str,
    row: int,
    payload: str,
    run_key: str,
    extract: bool,
    extraction_queue: str,
) -> None:
    """Merge one docket of a jkent scrape run, and extract what it wrote.

    Every path out of this task writes the row's outcome to the run's ledger,
    including the one where the retries run out -- otherwise a docket the
    database refused five times would be indistinguishable from one that
    merged, and a load's verification pass exists precisely to tell those
    apart. A merge that ran and would not have the scrape is recorded as
    rejected; one that never reached a verdict is recorded as errored, since
    only the latter is worth re-running the load over.

    Args:
        self: The bound Celery task.
        loader: The name the docket's loader is registered under in
            `cl.corpus_importer.state.registry`.
        row: The docket's row number in the run database's query, which is
            what the ledger and the load's report name it by.
        payload: The scrape, as the loader's `scrape_model` serialized it.
        run_key: The Redis key the run's ledger hangs off.
        extract: Whether to dispatch text extraction for the documents the
            merge writes.
        extraction_queue: The celery queue to extract on.
    """
    ledger = LoadLedger(run_key)
    try:
        loader_class = get_loader(loader)
    except KeyError:
        logger.error(
            "Cannot merge row %s: no state scrape loader named %r.",
            row,
            loader,
            extra=fingerprint(loader, LoadPhase.MERGE),
        )
        ledger.errored(row)
        return

    try:
        label, result, files = loader_class.merge_payload(payload)
    except ValidationError as error:
        logger.error(
            "Row %s of the %s run no longer validates for %s: %s",
            row,
            loader,
            loader_class.__name__,
            error,
            extra=fingerprint(loader, LoadPhase.MERGE),
        )
        ledger.errored(row)
        return
    except (DatabaseError, ValueError) as error:
        if self.request.retries < self.max_retries:
            logger.warning(
                "Merge of row %s of the %s run failed (attempt %s): %s",
                row,
                loader,
                self.request.retries + 1,
                error,
            )
            raise self.retry(
                exc=error,
                countdown=STATE_SCRAPE_MERGE_BACKOFF * 2**self.request.retries,
            )
        logger.exception(
            "Merge of row %s of the %s run failed %s times; giving up: %s",
            row,
            loader,
            self.max_retries + 1,
            error,
            extra=fingerprint(loader, LoadPhase.MERGE),
        )
        ledger.errored(row)
        return
    except Exception as error:
        logger.exception(
            "Merge of row %s of the %s run raised %s: %s",
            row,
            loader,
            type(error).__name__,
            error,
            extra=fingerprint(loader, LoadPhase.MERGE),
        )
        ledger.errored(row)
        return

    if result.success:
        logger.info("Merged row %s of the %s run (%s)", row, loader, label)
        ledger.merged(row, result, files)
    else:
        logger.error(
            "Merge of row %s of the %s run (%s) reported failures: %s",
            row,
            loader,
            label,
            result.failures,
            extra=fingerprint(loader, LoadPhase.MERGE),
        )
        ledger.rejected(row, result, files)

    if not extract:
        return
    try:
        dispatched = loader_class.dispatch_extraction(result, extraction_queue)
    except Exception:
        logger.exception(
            "Could not dispatch extraction for row %s of the %s run",
            row,
            loader,
            extra=fingerprint(loader, LoadPhase.EXTRACTION),
        )
        return
    ledger.extracting(len(dispatched))


@app.task(ignore_result=True)
def import_scanned_opinion_file(
    key: str,
    court_id: str | None,
    queue: str | None,
    overwrite: bool,
    database: str = DEFAULT_DB_ALIAS,
) -> None:
    """Import a scanning project final XML file from the portal's bucket.

    Queued by the import_scanned_opinions command, one task per file. A
    failure is logged instead of raised, and nothing of that file is saved.

    Args:
        key: The S3 key of the file, e.g. "export/3593/12.xml".
        court_id: The CL court id, or None to look it up in the XML.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        overwrite: Overwrite the opinion if it was imported already and its
            XML changed.
        database: The database that the court and date matching reads.
    """
    # The command imports this task, so import it here to avoid a cycle
    from cl.corpus_importer.management.commands.import_scanned_opinions import (
        import_s3_xml_file,
    )

    import_s3_xml_file(key, court_id, queue, overwrite, database)
