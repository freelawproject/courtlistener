"""Tests for the Florida ACIS poller management command."""

import json
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, cast
from unittest import mock
from uuid import UUID, uuid4
lazy from pathlib import Path

import time_machine
from asgiref.sync import async_to_sync
from django.core.management import call_command
from juriscraper.state.florida.common import FloridaPaginatedResults
from juriscraper.state.florida.courts import FloridaCourt, FloridaCourtID
from juriscraper.state.florida.scraper import CourtMetadata, PaginationFailed
lazy from juriscraper.state.florida import FloridaScraper
lazy from juriscraper.state.florida.cases import FloridaCase

from cl.corpus_importer.state.florida.factories import FloridaCaseFactory
from cl.lib.redis_utils import get_redis_interface
from cl.scrapers.management.commands import fl_poller as fl_cmd_module
from cl.scrapers.management.commands.back_scrape_fl_dockets import S3_BASE
from cl.scrapers.management.commands.fl_poller import (
    DE_DOC_ENDPOINT,
    DOCKET_ENDPOINT,
    Command,
    FloridaDocumentPollParser,
    FloridaDocumentUpdate,
    FloridaUpdate,
)
from cl.scrapers.management.utils import S3Cache, ScraperCheckpointTracker
from cl.search.factories import CourtFactory, DocketFactory
from cl.search.state.florida.factories import FloridaDocumentFactory
from cl.tests.cases import SimpleTestCase, TestCase

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping, Sequence

DATE_PARAM_FMT = "%Y-%m-%dT%H:%M:%S.000Z"
FROZEN_NOW = datetime(2026, 8, 20, 12, tzinfo=UTC)
START = datetime(2026, 8, 19, 12, tzinfo=UTC)
CYCLE_BASE = S3_BASE / "2026" / "08" / "20" / "12"

# Trackers with test-only keys so tests can't collide with a real poller's
# checkpoint in Redis.
POLL_TRACKER = ScraperCheckpointTracker("test_flacis_poll")
CMD_TRACKER = ScraperCheckpointTracker("test_flacis_cmd")


class StopPolling(Exception):
    """Raised by the mocked inter-cycle sleep to break poll's infinite loop."""


def make_court_metadata(external_id: int) -> CourtMetadata:
    """Build a CourtMetadata carrying only the fields the poller reads (the court's external identifier and resource UUID)."""
    return CourtMetadata(
        court=FloridaCourt.model_construct(
            external_identifier=external_id, resource_id=uuid4()
        ),
        case_party_subtypes=[],
        case_categories=[],
        docket_entry_subtypes=[],
    )


def make_update(court_external_id: int = 2) -> FloridaUpdate:
    """Build a FloridaUpdate for a fresh case UUID in the given court."""
    return FloridaUpdate.model_construct(
        case_uuid=uuid4(), court_external_id=court_external_id
    )


def make_document_update(
    court_external_id: int = 2, link_uuid: UUID | None = None
) -> FloridaDocumentUpdate:
    """Build a FloridaDocumentUpdate for a fresh case UUID in the given court."""
    return FloridaDocumentUpdate.model_construct(
        case_uuid=uuid4(),
        court_external_id=court_external_id,
        link_uuid=link_uuid or uuid4(),
    )


def make_page(
    updates: Sequence[FloridaUpdate],
) -> FloridaPaginatedResults[FloridaUpdate]:
    """Wrap updates in one page of paginated results."""
    return FloridaPaginatedResults[FloridaUpdate].model_construct(
        results=updates
    )


class FakeFloridaScraper:
    """In-memory stand-in for FloridaScraper.

    Yields pre-seeded pages per endpoint and returns pre-seeded
    ``fetch_case_data`` results keyed by case UUID string, recording every
    request so tests can assert on query parameters. A ``case_results`` value
    may be a ``(case, errors)`` tuple, an Exception to return, or a callable
    to invoke (letting tests simulate a raising fetch).
    """

    def __init__(
        self,
        courts: dict[FloridaCourtID, CourtMetadata],
        pages: (
            dict[
                str,
                list[
                    FloridaPaginatedResults[FloridaUpdate] | PaginationFailed
                ],
            ]
            | None
        ) = None,
        case_results: dict[str, object] | None = None,
    ) -> None:
        self._courts = courts
        self.pages = pages or {}
        self.case_results = case_results or {}
        self.page_requests: list[tuple[str, dict]] = []
        self.case_requests: list[tuple[str, str]] = []

    @property
    def courts(self):
        """Mirror FloridaScraper.courts: an awaitable resolving to the dict."""

        async def get_courts() -> dict[FloridaCourtID, CourtMetadata]:
            return self._courts

        return get_courts()

    async def _enumerate_pages(
        self, endpoint: str, parser, params: Mapping | None = None
    ) -> AsyncGenerator[
        FloridaPaginatedResults[FloridaUpdate] | PaginationFailed
    ]:
        self.page_requests.append((endpoint, dict(params or {})))
        for page in self.pages.get(endpoint, []):
            yield page

    async def fetch_case_data(
        self, case_uuid: str, court_id: str
    ) -> tuple[FloridaCase, list[PaginationFailed]] | Exception:
        self.case_requests.append((case_uuid, court_id))
        result = self.case_results[case_uuid]
        if callable(result):
            result = result()
        return cast(
            "tuple[FloridaCase, list[PaginationFailed]] | Exception", result
        )


class FloridaDocumentPollParserTest(SimpleTestCase):
    """Unit test for the poll-endpoint results parser."""

    def test_parse_full_extracts_case_identifiers(self):
        """The parser must pull the case UUID and court external ID out of each result's caseHeader and the document link UUID out of the result."""
        case_uuid = uuid4()
        link_uuid = uuid4()
        payload = json.dumps(
            {
                "_embedded": {
                    "results": [
                        {
                            "caseHeader": {
                                "caseInstanceUUID": str(case_uuid),
                                "courtID": 2,
                            },
                            "documentLinkUUID": str(link_uuid),
                        }
                    ]
                },
                "page": {
                    "size": 50,
                    "totalElements": 1,
                    "totalPages": 1,
                    "number": 0,
                },
            }
        )

        parsed = FloridaDocumentPollParser(court_id="fl").parse_full(payload)

        self.assertEqual(
            parsed.results,
            [
                FloridaDocumentUpdate.model_construct(
                    case_uuid=case_uuid,
                    court_external_id=2,
                    link_uuid=link_uuid,
                )
            ],
        )


@time_machine.travel(FROZEN_NOW, tick=False)
@mock.patch.object(Command, "checkpoint_tracker", POLL_TRACKER)
class FlPollerPollTest(TestCase):
    """Coverage for Command.poll against a fake scraper.

    The checkpoint tracker is patched so tests operate on an isolated Redis
    key and cannot collide with a real poller's checkpoint.
    """

    def setUp(self):
        super().setUp()
        self.r = get_redis_interface("CACHE")
        self.r.delete(POLL_TRACKER.autoresume_key)
        self.court_metadata = make_court_metadata(2)
        self.courts = {FloridaCourtID.FIRST_COA: self.court_metadata}
        self.throttle = mock.MagicMock()
        self.cache = mock.Mock()
        self.mock_save = mock.patch.object(
            fl_cmd_module, "save_case_to_s3"
        ).start()
        self.mock_save.return_value = "test"
        self.mock_ingest = mock.patch.object(
            fl_cmd_module, "fl_ingest_docket_task"
        ).start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self.r.delete(POLL_TRACKER.autoresume_key)
        super().tearDown()

    def run_poll(
        self,
        scraper: FakeFloridaScraper,
        *,
        iterations: int = 1,
        download_attachments: bool = True,
        case_backfill_days: int = 0,
        between_cycles: Callable[[], None] = lambda: None,
    ) -> None:
        """Run poll for the given number of cycles.

        The inter-cycle sleep is mocked to call `between_cycles`, then raise
        after the last cycle since the loop has no other exit.
        """
        remaining = iterations

        async def sleep(_seconds: float) -> None:
            nonlocal remaining
            remaining -= 1
            if not remaining:
                raise StopPolling()
            between_cycles()

        with (
            mock.patch.object(fl_cmd_module.asyncio, "sleep", sleep),
            self.assertRaises(StopPolling),
        ):
            async_to_sync(Command().poll)(
                self.throttle,
                cast("FloridaScraper", scraper),
                cast("S3Cache", self.cache),
                [FloridaCourtID.FIRST_COA],
                case_backfill_days,
                0,
                START,
                "test_queue",
                download_attachments,
            )

    def test_new_cases_are_archived_and_dispatched(self):
        """Every discovered case must be archived to S3, handed to the Celery ingestion task on the requested queue."""
        case_a = FloridaCaseFactory()
        case_b = FloridaCaseFactory()
        update_a = make_update()
        update_b = make_update()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DOCKET_ENDPOINT: [make_page([update_a, update_b])]},
            case_results={
                str(update_a.case_uuid): (case_a, []),
                str(update_b.case_uuid): (case_b, []),
            },
        )

        self.run_poll(scraper)

        self.assertEqual(
            [c.args for c in self.mock_save.call_args_list],
            [
                (
                    CYCLE_BASE,
                    FloridaCourtID.FIRST_COA,
                    case_a,
                    self.throttle,
                    "test_queue",
                ),
                (
                    CYCLE_BASE,
                    FloridaCourtID.FIRST_COA,
                    case_b,
                    self.throttle,
                    "test_queue",
                ),
            ],
        )
        self.assertEqual(
            [c.args for c in self.mock_ingest.si.call_args_list],
            [
                (
                    (
                        case_a,
                        "",
                        self.mock_save.return_value,
                    ),
                    True,
                ),
                (
                    (
                        case_b,
                        "",
                        self.mock_save.return_value,
                    ),
                    True,
                ),
            ],
        )
        self.mock_ingest.si.return_value.set.assert_called_with(
            queue="test_queue"
        )
        self.assertEqual(
            self.mock_ingest.si.return_value.set.return_value.apply_async.call_count,
            2,
        )

    def test_cycle_archives_under_hourly_prefix(self):
        """Raw responses and parsed cases from a cycle must be archived under a prefix for the hour the cycle started, so later cycles don't overwrite them."""
        case = FloridaCaseFactory()
        update = make_update()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DOCKET_ENDPOINT: [make_page([update])]},
            case_results={str(update.case_uuid): (case, [])},
        )

        self.run_poll(scraper)

        self.assertEqual(self.cache.base, CYCLE_BASE)
        self.assertEqual(self.mock_save.call_args.args[0], CYCLE_BASE)

    def test_each_cycle_gets_its_own_prefix(self):
        """A cycle in a later hour must archive under that hour's prefix rather than reusing the first cycle's."""
        case = FloridaCaseFactory()
        update = make_update()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DOCKET_ENDPOINT: [make_page([update])]},
            case_results={str(update.case_uuid): (case, [])},
        )
        bases: list[Path] = []

        def next_hour() -> None:
            bases.append(self.cache.base)
            traveller.shift(timedelta(hours=1))

        with time_machine.travel(FROZEN_NOW, tick=False) as traveller:
            self.run_poll(scraper, iterations=2, between_cycles=next_hour)
        bases.append(self.cache.base)

        self.assertEqual(
            bases, [CYCLE_BASE, S3_BASE / "2026" / "08" / "20" / "13"]
        )
        self.assertEqual(
            [c.args[0] for c in self.mock_save.call_args_list], bases
        )

    def test_duplicate_updates_are_ingested_once(self):
        """A case surfaced more than once in a cycle, whether by both endpoints or by several of its documents, must be fetched and ingested only once."""
        case = FloridaCaseFactory()
        case_update = make_update()
        document_updates = [
            FloridaDocumentUpdate.model_construct(
                case_uuid=case_update.case_uuid,
                court_external_id=case_update.court_external_id,
                link_uuid=uuid4(),
            )
            for _ in range(2)
        ]
        scraper = FakeFloridaScraper(
            self.courts,
            pages={
                DE_DOC_ENDPOINT: [make_page(document_updates)],
                DOCKET_ENDPOINT: [make_page([case_update])],
            },
            case_results={str(case_update.case_uuid): (case, [])},
        )

        self.run_poll(scraper)

        self.assertEqual(
            scraper.case_requests,
            [(str(case_update.case_uuid), FloridaCourtID.FIRST_COA.value)],
        )
        self.mock_ingest.si.assert_called_once_with(
            (
                case,
                "",
                self.mock_save.return_value,
            ),
            True,
        )

    def test_fetch_failures_are_skipped(self):
        """A fetch that raises, returns an Exception, or returns errors must be skipped without aborting the cycle; later updates still ingest."""
        raising = make_update()
        returns_exc = make_update()
        has_errors = make_update()
        good = make_update()
        good_case = FloridaCaseFactory()

        def boom() -> tuple[FloridaCase, list[PaginationFailed]]:
            raise RuntimeError("boom")

        scraper = FakeFloridaScraper(
            self.courts,
            pages={
                DOCKET_ENDPOINT: [
                    make_page([raising, returns_exc, has_errors, good])
                ]
            },
            case_results={
                str(raising.case_uuid): boom,
                str(returns_exc.case_uuid): ValueError("bad court"),
                str(has_errors.case_uuid): (
                    FloridaCaseFactory(),
                    [PaginationFailed(0, "network", DOCKET_ENDPOINT, {})],
                ),
                str(good.case_uuid): (good_case, []),
            },
        )

        self.run_poll(scraper)

        self.mock_save.assert_called_once()
        self.mock_ingest.si.assert_called_once_with(
            (
                good_case,
                "",
                self.mock_save.return_value,
            ),
            True,
        )

    def test_pagination_failure_is_logged_and_polling_continues(self):
        """A PaginationFailed page must be logged as an error while updates from surviving pages are still processed."""
        case = FloridaCaseFactory()
        update = make_update()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={
                DOCKET_ENDPOINT: [
                    PaginationFailed(0, "network", DOCKET_ENDPOINT, {}),
                    make_page([update]),
                ]
            },
            case_results={str(update.case_uuid): (case, [])},
        )

        with mock.patch.object(fl_cmd_module.logger, "error") as mock_error:
            self.run_poll(scraper)

        self.assertTrue(mock_error.called)
        self.mock_ingest.si.assert_called_once_with(
            (
                case,
                "",
                self.mock_save.return_value,
            ),
            True,
        )

    def test_poll_queries_both_endpoints_and_advances_window(self):
        """Each cycle must query both poll endpoints for the court, starting from the provided start date and, on later cycles, from one minute before the previous cycle's poll time."""
        scraper = FakeFloridaScraper(self.courts)

        self.run_poll(scraper, iterations=2)

        de_doc_requests = [
            p for e, p in scraper.page_requests if e == DE_DOC_ENDPOINT
        ]
        docket_requests = [
            p for e, p in scraper.page_requests if e == DOCKET_ENDPOINT
        ]
        self.assertEqual(len(de_doc_requests), 2)
        self.assertEqual(len(docket_requests), 2)

        court_uuid = str(self.court_metadata.court.resource_id)
        self.assertEqual(docket_requests[0]["caseHeader.courtID"], court_uuid)
        self.assertEqual(de_doc_requests[0]["caseHeader.courtID"], court_uuid)

        start_param = START.strftime(DATE_PARAM_FMT)
        self.assertEqual(
            docket_requests[0]["caseHeader.filedDateFrom"], start_param
        )
        self.assertEqual(
            de_doc_requests[0]["docketEntryHeader.docketEntryFiledDateFrom"],
            start_param,
        )
        overlap_param = (FROZEN_NOW - timedelta(minutes=1)).strftime(
            DATE_PARAM_FMT
        )
        self.assertEqual(
            docket_requests[1]["caseHeader.filedDateFrom"], overlap_param
        )
        self.assertEqual(
            de_doc_requests[1]["docketEntryHeader.docketEntryFiledDateFrom"],
            overlap_param,
        )

    def test_checkpoint_advances_after_each_cycle(self):
        """The checkpoint must be saved once a cycle finishes, at the date of that cycle's poll time."""
        scraper = FakeFloridaScraper(self.courts)

        self.run_poll(scraper)

        self.assertEqual(
            POLL_TRACKER.get(), (FROZEN_NOW - timedelta(minutes=1)).date()
        )

    def test_case_backfill_days_widens_query_window(self):
        """Both endpoints must be queried from --case-backfill-days before the start of the cycle, so late-arriving updates aren't missed."""
        scraper = FakeFloridaScraper(self.courts)

        self.run_poll(scraper, case_backfill_days=2)

        expected = (START - timedelta(days=2)).strftime(DATE_PARAM_FMT)
        for endpoint, params in scraper.page_requests:
            with self.subTest(endpoint=endpoint):
                date_param = (
                    params["caseHeader.filedDateFrom"]
                    if endpoint == DOCKET_ENDPOINT
                    else params["docketEntryHeader.docketEntryFiledDateFrom"]
                )
                self.assertEqual(date_param, expected)

    def test_known_dockets_are_skipped(self):
        """A new-case result whose docket is already stored must not be fetched or ingested again, while an unknown one still is."""
        court = CourtFactory(id="fla")
        known = make_update()
        DocketFactory(court=court, pacer_case_id=str(known.case_uuid))
        unknown = make_update()
        case = FloridaCaseFactory()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DOCKET_ENDPOINT: [make_page([known, unknown])]},
            case_results={str(unknown.case_uuid): (case, [])},
        )

        self.run_poll(scraper)

        self.assertEqual(
            scraper.case_requests,
            [(str(unknown.case_uuid), FloridaCourtID.FIRST_COA.value)],
        )
        self.mock_ingest.si.assert_called_once()

    def test_known_documents_are_skipped(self):
        """A docket-entry document whose link UUID is already stored must not trigger a refetch of its case, while an unknown one does."""
        known = make_document_update()
        FloridaDocumentFactory(link_uuid=known.link_uuid)
        unknown = make_document_update()
        case = FloridaCaseFactory()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DE_DOC_ENDPOINT: [make_page([known, unknown])]},
            case_results={str(unknown.case_uuid): (case, [])},
        )

        self.run_poll(scraper)

        self.assertEqual(
            scraper.case_requests,
            [(str(unknown.case_uuid), FloridaCourtID.FIRST_COA.value)],
        )
        self.mock_ingest.si.assert_called_once()

    def test_half_filled_placeholders_are_not_known_documents(self) -> None:
        """Is a document still fetched when only a placeholder holds its link UUID, as when the merge that was filling it in failed?"""
        update = make_document_update()
        FloridaDocumentFactory(link_uuid=update.link_uuid, url="")
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DE_DOC_ENDPOINT: [make_page([update])]},
            case_results={str(update.case_uuid): (FloridaCaseFactory(), [])},
        )

        self.run_poll(scraper)

        self.assertEqual(
            scraper.case_requests,
            [(str(update.case_uuid), FloridaCourtID.FIRST_COA.value)],
        )
        self.mock_ingest.si.assert_called_once()

    def test_download_attachments_flag_reaches_ingestion_task(self):
        """The download_attachments flag must be forwarded to the ingestion task."""
        case = FloridaCaseFactory()
        update = make_update()
        scraper = FakeFloridaScraper(
            self.courts,
            pages={DOCKET_ENDPOINT: [make_page([update])]},
            case_results={str(update.case_uuid): (case, [])},
        )

        self.run_poll(scraper, download_attachments=False)

        self.mock_ingest.si.assert_called_once_with(
            (
                case,
                "",
                self.mock_save.return_value,
            ),
            False,
        )


@time_machine.travel(FROZEN_NOW, tick=False)
@mock.patch.object(Command, "checkpoint_tracker", CMD_TRACKER)
@mock.patch.object(Command, "poll", new_callable=mock.AsyncMock)
class FlPollerCommandTest(SimpleTestCase):
    """Coverage for handle(): court parsing, start-date resolution, and checkpoint auto-resume. poll itself is mocked out."""

    def setUp(self):
        super().setUp()
        self.r = get_redis_interface("CACHE")
        self.r.delete(CMD_TRACKER.autoresume_key)

    def tearDown(self):
        self.r.delete(CMD_TRACKER.autoresume_key)
        super().tearDown()

    def test_start_defaults_to_backfill_window(self, mock_poll):
        """Without auto-resume, polling must start --case-backfill-days ago and only the requested courts must be polled."""
        call_command("fl_poller", courts="fla", case_backfill_days=3)

        (
            _throttle,
            _scraper,
            _cache,
            court_ids,
            case_backfill_days,
            _polling_delay,
            start,
            queue,
            download_attachments,
        ) = mock_poll.call_args.args
        self.assertEqual(court_ids, [FloridaCourtID.SUPREME_COURT])
        self.assertEqual(case_backfill_days, 3)
        self.assertEqual(start, FROZEN_NOW - timedelta(days=3))
        self.assertTrue(download_attachments)

    def test_auto_resume_starts_from_checkpoint(self, mock_poll):
        """With --auto-resume and a stored checkpoint, polling must start at the checkpoint date."""
        CMD_TRACKER.set(date(2026, 8, 1))

        call_command("fl_poller", auto_resume=True)

        self.assertEqual(mock_poll.call_args.args[6], datetime(2026, 8, 1))

    def test_auto_resume_without_checkpoint_falls_back(self, mock_poll):
        """With --auto-resume but no stored checkpoint, the command must warn and fall back to the --case-backfill-days window."""
        with mock.patch.object(fl_cmd_module.logger, "warning") as mock_warn:
            call_command("fl_poller", auto_resume=True, case_backfill_days=2)

        mock_warn.assert_any_call(
            "No checkpoint found. Falling back to --case-backfill-days=%d",
            2,
        )
        self.assertEqual(
            mock_poll.call_args.args[6], FROZEN_NOW - timedelta(days=2)
        )

    def test_use_cache_and_archive_responses_reach_cache_handler(
        self, mock_poll
    ):
        """--use-cache and --archive-responses must be forwarded to the S3 cache handler, and the cache must be off by default so updates aren't served stale."""
        for options, expected in (
            ({}, (False, False)),
            ({"use_cache": True}, (True, False)),
            ({"archive_responses": True}, (False, True)),
        ):
            with self.subTest(options=options):
                with mock.patch.object(
                    Command,
                    "throttle_scraper_and_cache",
                    return_value=(mock.Mock(), mock.Mock(), mock.Mock()),
                ) as mock_build:
                    call_command("fl_poller", **options)

                use_cache, archive_responses = mock_build.call_args.args[4:6]
                self.assertEqual((use_cache, archive_responses), expected)

    def test_no_download_attachments_option(self, mock_poll):
        """--no-download-attachments must disable attachment downloads in the dispatched ingestion tasks."""
        call_command("fl_poller", no_download_attachments=True)

        self.assertFalse(mock_poll.call_args.args[8])
