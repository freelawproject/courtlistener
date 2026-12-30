"""Load the output of a jkent scrape run into CourtListener.

A jkent run leaves behind a SQLite database whose `results` table holds one row
per object the scraper yielded, each as a JSON blob in `data_json` tagged with
the scraper model that produced it.

A subclass supplies five things:

* `name`, the key it is registered under in `cl.corpus_importer.state.registry`,
  which is how a merge task finds its way back to the loader that sent it;
* `query`, the SQL that pulls one row per docket out of `results`, doing
  whatever joining and de-duplication the run needs;
* `normalize`, an optional hook that reshapes each row's payload in Python,
  for the part of the work SQL is a poor fit for;
* `scrape_model`, the Pydantic model each payload is validated into;
* `merger`, which writes a validated scrape to the database.

Loaders that specify a `private_prefix` will have their files moved as part
of the follow up work for a merge.

The run database is opened read-only.
"""

import json
import logging
import sqlite3
import time
from abc import ABC
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final, assert_never, cast
lazy from datetime import datetime

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, ValidationError
lazy from django.db.models import QuerySet

from cl.corpus_importer.state.ledger import LoadLedger, RetryRows
from cl.corpus_importer.state.merger import Merger, MergerState
from cl.corpus_importer.state.preflight import (
    STANDARD_CHECKS,
    CheckResult,
    PreflightCheck,
    PreflightFailed,
    run_checks,
)
from cl.corpus_importer.state.storage import (
    PublishOutcome,
    copy_file,
    delete_file,
)
from cl.corpus_importer.state.utils import NO_FILES, FileTally, MergeResult
from cl.lib.celery_utils import CeleryThrottle
from cl.lib.indexing_utils import log_last_document_indexed
from cl.lib.redis_utils import get_redis_interface
from cl.search.models import Docket
lazy from cl.search.state.shared import AbstractStateDocument

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

logger = logging.getLogger(__name__)

DOCKET_PATH: Final = "docket_entry__docket"
"""The lookup from a state document to its docket.

Not a per-loader setting: `AbstractStateDocument.get_pdf_path` builds a
document's storage path out of `self.docket_entry.docket`, so a model that
reached its docket some other way could not be published at all."""

CHECKPOINT_EVERY: Final = 250
MERGE_POLL: Final = 10.0
EXTRACTION_POLL: Final = 60.0
DEFAULT_IN_FLIGHT_TIME: Final = 300.0  # Seconds
DEFAULT_VERIFY_TIMEOUT: Final = 1800.0  # Seconds
OUTSTANDING_SHOWN: Final = 20
RETRY_BATCH: Final = 500


class LoadPhase(StrEnum):
    """A phase of a load that can go wrong, and the Sentry issue it files under.

    Preflight has two phases to simplify reporting.
    """

    PREFLIGHT = "state-scrape-database-integrity"
    PREFLIGHT_PARTIAL = "state-scrape-database-incomplete"
    MERGE = "state-scrape-merge-failed"
    EXTRACTION = "state-scrape-extraction-incomplete"
    RECONCILIATION = "state-scrape-rows-dropped"
    PUBLISHING = "state-scrape-files-unpublished"


def fingerprint(loader: str, phase: LoadPhase) -> dict[str, list[str]]:
    """Sentry fingerprinting helper.

    Args:
        loader: The loader's registered name, such as `nycoa`.
        phase: Which phase went wrong.

    Returns:
        The `extra` to log the error with. See
        `cl.lib.sentry.fingerprint_sentry_error`.
    """
    return {"fingerprint": [loader, phase.value]}


class UnusableScrape(Exception):
    """Raised by `normalize` for a row it refuses to dispatch.

    Use this where merging the row would write something wrong. This is
    particularly useful in cases where a webpage gives us contradictory
    data like "There are 100 docket entries" and "0 docket entries found"
    """


class WaitOutcome(Enum):
    """How a load stopped waiting on one of its queues."""

    DRAINED = auto()  # Happy
    STALLED = auto()  # Steady but non-zero
    TIMED_OUT = auto()  # Timed out waiting for stability

    @property
    def conclusive(self) -> bool:
        """Whether this outcome says anything about the work still left."""
        return self is not WaitOutcome.TIMED_OUT


class RowOutcome(Enum):
    """Why a row did not become a scrape."""

    INVALID = auto()
    REFUSED = auto()


@dataclass
class ExtractionReport:
    """Running stats for extractions.

    Attributes:
        dispatched: Documents the run's merges sent to the extraction queue.
            A document with no file to read, or one already extracted, is never
            sent and so is never expected back.
        outstanding: Documents written since the run began that extraction
            has not come back on.
        failed: Documents extraction ran on and could not read. A matter for
            the extraction pipeline rather than for the load.
        sample: A few outstanding PKs, to go and look at.
        since: The moment the window starts at, so a reader knows what the
            two window-scoped counts covered.
        wait: How the load stopped waiting on extraction, or `None` where it
            did not wait at all. `outstanding` only means "never going to happen"
            when this is `STALLED`.
    """

    dispatched: int = 0
    outstanding: int = 0
    failed: int = 0
    sample: list[int] = field(default_factory=list)
    since: datetime | None = None
    wait: WaitOutcome | None = None

    @property
    def complete(self) -> bool:
        """Whether extraction has come back on everything in the window."""
        return not self.outstanding

    @property
    def abandoned(self) -> bool:
        """Whether extraction demonstrably stopped, rather than merely not having finished by the time the load gave up watching."""
        return bool(self.outstanding) and self.wait is WaitOutcome.STALLED

    def __str__(self) -> str:
        window = f" since {self.since:%Y-%m-%d %H:%M}" if self.since else ""
        return (
            f"{self.dispatched} documents dispatched, {self.outstanding} "
            f"still unextracted, {self.failed} failed{window}"
        )


@dataclass
class LoadReport:
    """Summary stats for a load run.

    Attributes:
        seen: Rows the query returned.
        invalid: Payloads that would not decode, failed validation against
            `scrape_model`, or that `normalize` passed over by returning `None`.
        refused: Rows `normalize` turned away with `UnusableScrape`.
        dispatched: Rows sent to the merge queue.
        merged: Dispatched rows whose merge came back clean.
        rejected: Dispatched rows whose merge ran and reported failures,
            which includes a merger turning a scrape away in its own `validate`.
            Reported apart from `errored` because the scrape is what is wrong.
        errored: Dispatched rows whose merge never reached a verdict: its
            retries ran out, the payload no longer validates against the deployed
            code, or something nothing expected was raised. Re-running the load
            over them is what settles these.
        missing_count: How many dispatched rows never reported anything at
            all. These are the ones celery lost; re-running the load over the same
            rows is how they get merged.
        missing: A sample of at most `OUTSTANDING_SHOWN` of them, keyed by
            row number and named by the label they were dispatched under. A
            sample, not the set, because there is no bound on how large the set
            can get: a broker that went down leaves the whole run in it. The rest
            stay in the ledger's `pending` key in Redis until its TTL expires.
        merge_wait: How the load stopped waiting on the merge queue, or
            `None` where it did not wait at all. `missing_count` only means "never
            going to happen" when this is `STALLED`.
        rows_read: Whether the run database was opened. False for a
            `verify_only` pass, whose zeroes for `seen`, `invalid` and `refused`
            mean "did not look" rather than "found none".
        creates: Objects created, counted per model name.
        updates: Objects updated, counted per model name.
        files: What the run's merges did with the scraped files they had to
            move into the public bucket.
        extraction: What became of the documents the run dispatched for text
            extraction, or `None` where the load did not check.
        preflight: What each check made of the run database before the load
            read it, empty for a pass that opened no database. See
            `cl.corpus_importer.state.preflight`.
    """

    seen: int = 0
    invalid: int = 0
    refused: int = 0
    dispatched: int = 0
    merged: int = 0
    rejected: int = 0
    errored: int = 0
    missing_count: int = 0
    missing: dict[int, str] = field(default_factory=dict)
    merge_wait: WaitOutcome | None = None
    rows_read: bool = True
    creates: dict[str, int] = field(default_factory=dict)
    updates: dict[str, int] = field(default_factory=dict)
    files: FileTally = NO_FILES
    extraction: ExtractionReport | None = None
    preflight: tuple[CheckResult, ...] = ()

    @property
    def failed(self) -> int:
        """Dispatched rows that did not merge, however they came not to."""
        return self.rejected + self.errored

    @property
    def accounted_for(self) -> bool:
        """Whether every row the load dispatched reported an outcome."""
        return not self.missing_count

    @property
    def dropped(self) -> bool:
        """Whether rows demonstrably went astray, as against a load that stopped waiting while its queue was still coming down."""
        return bool(self.missing_count) and self.merge_wait is (
            WaitOutcome.STALLED
        )

    def __str__(self) -> str:
        # A load that skipped dispatching has no stats from the scrape DB.
        parts = [f"{self.seen} seen"] if self.rows_read else []
        parts += [
            f"{self.dispatched} dispatched",
            f"{self.merged} merged",
            f"{self.rejected} rejected",
            f"{self.errored} errored",
        ]
        if self.rows_read:
            parts += [f"{self.invalid} invalid", f"{self.refused} refused"]
        parts.append(f"{self.missing_count} missing")
        return ", ".join(parts)


class JKentScrapeLoader[
    ScrapeType: BaseModel,
    ScrapeMerger: Merger,
    ParamType = None,
](ABC):
    """Loads one jkent run database into CourtListener.

    Attributes:
        name: The key this loader is registered under in
            `cl.corpus_importer.state.registry`. It travels on the celery message
            in place of the loader itself.
        query: SQL run against the run database, returning one row per
            object to merge. It must select the payload column (`payload_column`),
            and may select anything else `normalize` needs. Rows are streamed, so
            a query over a large run does not have to fit in memory.
        payload_column: The column holding the scraper's JSON blob.
        scrape_model: The Pydantic model each normalized payload is
            validated into. This is the merger's input type.
        merger: The merger to run for each scrape. A merger that takes
            parameters gets them from `params`.
        document_model: The state document model this loader's merges write,
            whose rows are sent for text extraction as the merges land. Leave
            `None` for a loader that writes no documents.
        private_prefix: Where in the private bucket the scraper leaves the
            files it downloads. A merge stores these keys as they are, and
            `publish_files` moves them. Leave empty for a loader whose documents
            are downloaded some other way.
    """

    name: ClassVar[str]
    query: ClassVar[str]
    payload_column: ClassVar[str] = "data_json"
    scrape_model: type[ScrapeType]
    merger: type[ScrapeMerger]
    document_model: ClassVar[type[AbstractStateDocument] | None] = None
    private_prefix: ClassVar[str] = ""

    def __init__(
        self,
        database: Path | str,
        *,
        limit: int | None = None,
        extract: bool = True,
        ingest_queue: str = "celery",
        ingest_throttle: int = 0,
        extraction_queue: str = "celery",
        extraction_throttle: int = 0,
        db_delay: float = 0.0,
        start_row: int = 0,
        run_key: str | None = None,
        verify: bool = True,
        in_flight_time: float = DEFAULT_IN_FLIGHT_TIME,
        verify_timeout: float = DEFAULT_VERIFY_TIMEOUT,
    ) -> None:
        """Initialize the loader.

        Args:
            database: Path to the run's SQLite database.
            limit: Stop after this many rows, counted from `start_row`. For
                trying a loader out against a large run. A limited run keeps no
                checkpoint, since the position it stopped at means nothing to a
                later full load.
            extract: Have each merge dispatch text extraction for the
                documents it writes.
            ingest_queue: The celery queue to merge dockets on.
            ingest_throttle: Keep the merge queue at roughly this many
                tasks, waiting for it to drain when it runs longer. Zero
                dispatches as fast as the run database can be read, which buries
                the queue and hands the workers a whole run's merges at once.
            extraction_queue: The celery queue to extract documents on.
            extraction_throttle: Keep the extraction queue at roughly this
                many tasks the same way. Merges dispatch their own extraction, so
                throttling the merge queue paces this one indirectly; set this as
                well to hold extraction to a rate of its own, or see the command's
                `--skip-extraction` for the other way to pace a backfill.
            db_delay: Seconds to wait after each row, to keep a long load
                from monopolising the queue. Zero runs flat out.
            start_row: Skip this many rows before dispatching anything. The
                rows a query returns are ordered, and a run database never
                changes, so a row's position in one is stable enough to resume
                from.
            run_key: Redis key this run's checkpoint and ledger hang off.
                The checkpoint records progress as the load goes, for a later run
                to resume from, and is deleted once the load reaches the end of
                the query so that a finished load leaves nothing behind for the
                next one to trip over. The ledger is what `verify` reads. Defaults
                to `default_run_key()` which should work for almost all cases.
            verify: Wait for the dispatched merges to report back and check
                what came of them. See `verify`.
            in_flight_time: Seconds a phase's outstanding count has to hold
                steady before the load concludes the rest is never coming. Has to
                exceed the longest legitimate gap between two decrements -- a
                merge's whole retry envelope, or the slowest extraction job -- or
                slow work reads as lost work.
            verify_timeout: Seconds to wait on a phase whose count is still
                coming down before giving up and reporting it as outstanding. Each
                phase gets its own.
        """
        self.database = Path(database)
        self.limit = limit
        self.extract = extract
        self.ingest_queue = ingest_queue
        self.extraction_queue = extraction_queue
        self.db_delay = db_delay
        self.start_row = start_row
        self.run_key = run_key or self.default_run_key()
        self.ledger = LoadLedger(self.run_key)
        self.should_verify = verify
        self.in_flight_time = in_flight_time
        self.verify_timeout = verify_timeout
        self.throttles = [
            CeleryThrottle(min_items=minimum, queue_name=queue)
            for minimum, queue in (
                (ingest_throttle, ingest_queue),
                (extraction_throttle if extract else 0, extraction_queue),
            )
            if minimum
        ]

    extra_checks: ClassVar[tuple[PreflightCheck, ...]] = ()
    """Checks this loader wants run over a run database on top of
    `STANDARD_CHECKS`."""

    def default_run_key(self) -> str:
        """The Redis key a load keys its ledger and checkpoint off, unless overridden.

        Returns:
            The key.
        """
        return f"state_scrape_load:{self.name}:{self.database.name}"

    def all_rows(self) -> Iterator[tuple[int, sqlite3.Row]]:
        """Stream every row `query` selects.

        Yields:
            The row's position in the query, counting from one, and the
            row itself.
        """
        with self.connected() as connection:
            with closing(connection.execute(self.query)) as cursor:
                yield from enumerate(cursor, start=1)

    @contextmanager
    def connected(self) -> Iterator[sqlite3.Connection]:
        """Open the run database read-only, for the length of the block.

        Yields:
            The connection, handing back rows that can be read by column
            name.

        Raises:
            FileNotFoundError: If the run database is not there.
        """
        if not self.database.exists():
            raise FileNotFoundError(f"No run database at {self.database}")
        uri = f"file:{self.database.resolve()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            yield connection

    def rows(self) -> Iterator[tuple[int, sqlite3.Row]]:
        """Stream the rows `query` selects, honouring `start_row` and `limit`.

        Yields:
            The row's position in the query, counting from one and
            counting the rows `start_row` skipped, and the row itself. The
            position is what a checkpoint and the ledger name a row by, so it
            has to be the absolute one.
        """
        for count, row in self.all_rows():
            if count <= self.start_row:
                continue
            if self.limit is not None and count - self.start_row > self.limit:
                return
            yield count, row

    def normalize(
        self, payload: dict[str, Any], row: sqlite3.Row
    ) -> dict[str, Any] | None:
        """Reshape one row's payload into something `scrape_model` accepts.

        Args:
            payload: The decoded `payload_column` JSON.
            row: The whole row, for anything else the query selected.

        Returns:
            The payload to validate, or `None` to pass over this row,
            which the report counts as invalid. Pass over a row there is
            nothing useful to do with; a payload that *should* merge but does
            not fit the model is better left to fail validation, which names
            the fields at fault.

        Raises:
            UnusableScrape: For a row that should count as refused rather
                than a routine skip. See `UnusableScrape`.
        """
        return payload

    @classmethod
    def params(cls, scrape: ScrapeType) -> ParamType:
        """Optional merger parameters."""
        return cast("ParamType", None)

    @classmethod
    def label(cls, scrape: ScrapeType) -> str:
        """Something to recognise `scrape` by in a log line or the ledger.

        Defaults to the scrape's docket number.
        """
        return str(getattr(scrape, "docket_number", "") or "")

    @staticmethod
    def _identify(payload: object, number: int) -> str:
        """Narrowest identity for a row, docket_number | row number."""
        if isinstance(payload, dict) and (
            docket := payload.get("docket_number")
        ):
            return f"{docket} (row {number})"
        return f"row {number}"

    def _prepare(
        self, number: int, row: sqlite3.Row
    ) -> ScrapeType | RowOutcome:
        """Error handling wrapper over normalize.

        Args:
            number: The row's position in the query.
            row: The run database row.

        Returns:
            The scrape, or the outcome that stopped it.
        """
        try:
            payload = json.loads(row[self.payload_column])
        except (json.JSONDecodeError, TypeError) as error:
            logger.error(
                "%s of %s: could not decode %s: %s",
                self._identify(None, number),
                self.database.name,
                self.payload_column,
                error,
            )
            return RowOutcome.INVALID
        try:
            normalized = self.normalize(payload, row)
        except UnusableScrape as error:
            logger.error(
                "%s of %s: refusing to merge it: %s",
                self._identify(payload, number),
                self.database.name,
                error,
            )
            return RowOutcome.REFUSED
        if normalized is None:
            return RowOutcome.INVALID
        try:
            return self.scrape_model.model_validate(normalized)
        except ValidationError as error:
            logger.exception(
                "%s of %s: does not fit %s: %s",
                self._identify(normalized, number),
                self.database.name,
                self.scrape_model.__name__,
                error,
            )
            return RowOutcome.INVALID

    def scrapes(self) -> Iterator[ScrapeType]:
        """Yield the scrape for every row that produced one."""
        for number, row in self.rows():
            prepared = self._prepare(number, row)
            if not isinstance(prepared, RowOutcome):
                yield prepared

    @classmethod
    def merge_one(cls, scrape: ScrapeType) -> tuple[MergeResult, FileTally]:
        """Merge a single scrape, then publish its files.

        Runs in celery worker.

        Args:
            scrape: The scrape to merge.

        Returns:
            The result of the merge and the publish together, and what
            became of the scrape's files.
        """
        merger = cls.merger(scrape, params=cls.params(scrape))
        with transaction.atomic():
            result = merger.merge()
        files = cls.reconcile_files(scrape, merger)
        if isinstance(
            state := merger.state, MergerState.Complete
        ) and isinstance(state.output, Docket):
            published, tally = cls.publish_files(state.output)
            result |= published
            files |= tally
        return result, files

    @classmethod
    def reconcile_files(
        cls, scrape: ScrapeType, merger: ScrapeMerger
    ) -> FileTally:
        """Bring storage in line with a merge that has just committed, before its files are published. Override for a merger that tracks files.

        :param scrape: The scrape that was merged.
        :param merger: The merger, in the state the merge left it in.
        :return: What became of the scrape's files other than being published.
        """
        return NO_FILES

    @classmethod
    def delete_removed_files(
        cls, stored: Mapping[int, tuple[str, str]]
    ) -> None:
        """Delete the files of the documents a merge removed.

        Published files are named by primary key, so no surviving document
        can share one. A file still in the private bucket can be: the scraper
        names files by content, so one file listed under two filings is one
        key. Any key another document still points at is left alone.

        :param stored: Each document's file and thumbnail before the merge,
            keyed by the document's primary key.
        """
        if not stored or (model := cls.document_model) is None:
            return
        kept = set(
            model._default_manager.filter(pk__in=stored).values_list(
                "pk", flat=True
            )
        )
        removed = [stored[pk] for pk in stored.keys() - kept]
        paths = {path for path, _ in removed if path}
        referenced = set(
            model._default_manager.filter(
                filepath_local__in=paths
            ).values_list("filepath_local", flat=True)
        )
        private = settings.AWS_PRIVATE_STORAGE_BUCKET_NAME
        public = settings.AWS_STORAGE_BUCKET_NAME
        for path, thumbnail in removed:
            if path and path not in referenced:
                delete_file(
                    private if path.startswith(cls.private_prefix) else public,
                    path,
                )
            if thumbnail:
                delete_file(public, thumbnail)

    @classmethod
    def merge_payload(cls, payload: str) -> tuple[str, MergeResult, FileTally]:
        """Merge one dispatched row, given the payload celery carried.

        Args:
            payload: The scrape, as the load dumped it at dispatch.

        Returns:
            The scrape's label, the result of merging it, and what
            became of its files.

        Raises:
            pydantic.ValidationError: If the payload no longer fits
                `scrape_model` -- which, since the load validated the scrape it
                dumped before dispatching it, means the message and the code that
                will merge it were deployed out of step, and no amount of retrying
                will reconcile them.
        """
        scrape = cls.scrape_model.model_validate_json(payload)
        return cls.label(scrape), *cls.merge_one(scrape)

    @classmethod
    def publish_files(cls, docket: Docket) -> tuple[MergeResult, FileTally]:
        """Move each of a docket's files from private to public.

        A file goes where the document says it belongs, which for a state
        document is the RECAP layout its `upload_to` would have filed a
        download under; see `AbstractStateDocument.get_pdf_path`. Only the
        extension of the scraped key survives, so a file the scraper named its
        own way is renamed as it is published.

        Args:
            docket: The docket a merge just committed.

        Returns:
            The documents repointed, as updates, and what became of each
            file there was a move to make.
        """
        if not cls.private_prefix or (model := cls.document_model) is None:
            return MergeResult(), NO_FILES
        documents: QuerySet[AbstractStateDocument] = (
            model._default_manager.filter(**{DOCKET_PATH: docket})
            .exclude(filepath_local="")
            .select_related(DOCKET_PATH)
        )
        private = settings.AWS_PRIVATE_STORAGE_BUCKET_NAME
        public = settings.AWS_STORAGE_BUCKET_NAME
        moved: set[int] = set()
        tally = NO_FILES
        sources: dict[str, str] = {}
        for document in documents:
            current = document.filepath_local.name or ""
            if (target := document.get_pdf_path(current)) == current:
                continue
            bucket = (
                private if current.startswith(cls.private_prefix) else public
            )
            outcome = copy_file(
                bucket,
                current,
                target,
                getattr(document, "content_type", ""),
            )
            match outcome:
                case PublishOutcome.FAILED:
                    tally |= FileTally(failed=1)
                    continue
                case PublishOutcome.MISSING:
                    published_location = ""
                case PublishOutcome.PUBLISHED:
                    published_location = target
                case _:
                    assert_never(outcome)
            if not model._default_manager.filter(
                pk=document.pk, filepath_local=current
            ).update(
                filepath_local=published_location, date_modified=timezone.now()
            ):
                continue
            if outcome is PublishOutcome.MISSING:
                tally |= FileTally(missing=1)
                continue
            moved.add(document.pk)
            sources[current] = bucket
            tally |= FileTally(moved=1)
        referenced = set(
            model._default_manager.filter(
                filepath_local__in=sources
            ).values_list("filepath_local", flat=True)
        )
        for key, bucket in sources.items():
            if key not in referenced:
                delete_file(bucket, key)
        if not moved:
            return MergeResult(), tally
        return MergeResult(updates={model.__name__: moved}), tally

    @classmethod
    def published_only(
        cls, documents: QuerySet[AbstractStateDocument]
    ) -> QuerySet[AbstractStateDocument]:
        """Leave out the documents whose file has not been published yet, which extraction could not read.

        Args:
            documents: Documents of `document_model`.

        Returns:
            Those whose file is where CourtListener serves it from.
        """
        if not cls.private_prefix:
            return documents
        return documents.exclude(filepath_local__startswith=cls.private_prefix)

    @classmethod
    def dispatch_extraction(cls, result: MergeResult, queue: str) -> set[int]:
        """Sends doc pks to celery queue for extraction.

        Args:
            result: One merge's result, read for the document PKs it
                created or updated.
            queue: The celery queue to extract on.

        Returns:
            The PKs actually sent. A document with no file to read, or
            one already extracted, is skipped and left out, so that what comes
            back is exactly the set worth expecting extraction of.
        """
        if (model := cls.document_model) is None:
            return set()
        pks = result.creates.get(model.__name__, set()) | result.updates.get(
            model.__name__, set()
        )
        if not pks:
            return set()
        dispatched = {
            document.pk
            for document in cls.published_only(
                model._default_manager.filter(pk__in=pks)
            )
            if document.extract(queue)
        }
        logger.info(
            "Dispatched extraction for %s of %s %s",
            len(dispatched),
            len(pks),
            model.__name__,
        )
        return dispatched

    def preflight(self) -> tuple[CheckResult, ...]:
        """Put every check to the run database before anything is dispatched.

        Runs all of a DBs preflight checks (unless one raises). Reports all,
        even successes.

        Returns:
            What each check made of the run database.

        Raises:
            PreflightFailed: If any check says the load must not go on.
                Every finding is logged and sent to Sentry before this is raised.
        """
        with self.connected() as connection:
            results = run_checks(
                connection, (*STANDARD_CHECKS, *self.extra_checks)
            )
        for result in results:
            if not result.outcome.is_failure:
                logger.info(
                    "%s: checked %s, found none.",
                    self.database.name,
                    result.description,
                )
                continue
            # Distinct fingerprint for partial and full
            phase, consequence = (
                (LoadPhase.PREFLIGHT, "so the load will not run")
                if result.outcome.stops_the_load
                else (
                    LoadPhase.PREFLIGHT_PARTIAL,
                    "so the load will go ahead without them",
                )
            )
            for error in result.errors:
                logger.error(
                    "%s: %s -- %s, %s.",
                    self.database.name,
                    result.description,
                    error.summary,
                    consequence,
                    extra=fingerprint(self.name, phase) | dict(error.detail),
                )
        if failed := [
            result for result in results if result.outcome.stops_the_load
        ]:
            raise PreflightFailed(
                f"{self.database.name} failed "
                f"{len(failed)} of {len(results)} checks, so nothing was "
                "dispatched: " + "; ".join(str(result) for result in failed)
            )
        return results

    def load(self) -> LoadReport:
        """Dispatch every row to celery for merging + extraction.

        Checks the run database first; see `preflight`.

        Returns:
            What the run dispatched, and -- unless `verify` was turned
            off -- what came of it.

        Raises:
            PreflightFailed: If the run database is not one this loader
                can read. Nothing is dispatched.
        """
        checks = self.preflight()
        report = self._dispatch_all()
        report.preflight = checks
        self.verify(report)
        return report

    def verify_only(self) -> LoadReport:
        """Check up on a load that already ran, without reading its run database.

        The other half of `load`, for settling a run that stopped watching its
        queues while they were still coming down. This is what the command's
        `--skip-load` calls.

        Returns:
            What the ledger says became of the run, with the counts only
            the run database could have supplied left at zero. See
            `LoadReport.rows_read`.
        """
        report = LoadReport(rows_read=False)
        self.verify(report)
        return report

    def retry(self) -> LoadReport:
        """Re-dispatch what a previous load of this run left unfinished.

        Reads the two sets the ledger holds -- rows whose merge never reached
        a verdict, and documents extraction never came back on -- and puts
        them back on the queues, then verifies the result the way a load does.
        Both sets are taken as they are read, so whatever fails again is
        written back by the same paths that recorded it the first time and a
        retry that fixes everything leaves nothing behind.

        Nothing here checkpoints and nothing clears the ledger: the run's
        totals and the moment it started have to survive, since the totals are
        what a retry adds to and the moment is what its extraction re-check
        is scoped by.

        Returns:
            What the retry dispatched and what came of it.
        """
        report = LoadReport(rows_read=False)
        self._retry_merges(report)
        self._retry_extractions()
        self.verify(report)
        return report

    def _retry_merges(self, report: LoadReport) -> None:
        """Re-dispatch the rows whose merge never reached a verdict.

        The rows are named by position, so this reads the run database again
        to get their payloads back. A row that has since stopped being usable
        -- the loader's own rules having changed under it -- is counted as
        invalid or refused here rather than being dispatched to fail again,
        and it and any row the run database no longer has are withdrawn from
        the run's totals, since nothing can retry them. See
        `LoadLedger.withdrawn`.

        Args:
            report: The report to fill in, modified in place.
        """
        if not (retry := self.ledger.rows_to_retry()):
            return
        rows = retry.rows
        logger.info("Retrying %s rows of %s", len(rows), self.database.name)
        report.rows_read = True
        found: set[int] = set()
        unusable: set[int] = set()
        for number, row in self.all_rows():
            if number not in rows:
                continue
            found.add(number)
            report.seen += 1
            prepared = self._prepare(number, row)
            if prepared is RowOutcome.REFUSED:
                report.refused += 1
                unusable.add(number)
                continue
            if prepared is RowOutcome.INVALID:
                report.invalid += 1
                unusable.add(number)
                continue
            self._dispatch(number, prepared, retry=retry)
            report.dispatched += 1
            if self.db_delay:
                time.sleep(self.db_delay)
        missing = rows - found
        withdrawn = unusable | missing
        self.ledger.withdrawn(
            errored=len(withdrawn & retry.errored),
            lost=len(withdrawn & retry.lost),
        )
        if missing:
            logger.error(
                "%s rows held for retry are not in %s at all, so they cannot "
                "be re-merged and have now been dropped from the ledger: %s",
                len(missing),
                self.database.name,
                sorted(missing)[:OUTSTANDING_SHOWN],
                extra=fingerprint(self.name, LoadPhase.MERGE),
            )

    def _retry_extractions(self) -> None:
        """Re-dispatch the documents extraction never came back on.

        What the ledger holds are candidates, not a worklist: they were
        outstanding when the run last verified itself, and by now some may
        have been extracted by a later load or by `state_document_download`.
        Each batch is therefore put back through `unextracted`, which drops
        those and the ones extraction ran on and failed, before any of it is
        dispatched.
        """
        if not self.extract or (model := self.document_model) is None:
            return
        if (since := self.ledger.started()) is None:
            _, held = self.ledger.retry_counts()
            if held:
                logger.error(
                    "Holding %s documents of the %s run for retry but no "
                    "longer know when the run began, so cannot tell which of "
                    "them are still outstanding. They are left in the ledger "
                    "until it expires. Sweep them up with `state_document_"
                    "download --skip-download`.",
                    held,
                    self.name,
                    extra=fingerprint(self.name, LoadPhase.EXTRACTION),
                )
            return
        if not (documents := self.ledger.documents_to_retry()):
            return
        logger.info(
            "Retrying extraction of up to %s documents of %s",
            len(documents),
            self.database.name,
        )
        ordered = sorted(documents)
        for start in range(0, len(ordered), RETRY_BATCH):
            batch = ordered[start : start + RETRY_BATCH]
            for throttle in self.throttles:
                throttle.maybe_wait()
            still_waiting = self.published_only(
                model.unextracted(since).filter(pk__in=batch)
            )
            dispatched = sum(
                1
                for document in still_waiting
                if document.extract(self.extraction_queue)
            )
            self.ledger.extracting(dispatched)

    @property
    def checkpointing(self) -> str | None:
        """The key this load's position is worth recording under, if any."""
        if self.limit is not None:
            return None
        return self.run_key

    def _checkpoint(self, row: int) -> None:
        """Record that the load has dispatched every row up to and including `row`, counting from the start of the query rather than `start_row`.

        Args:
            row: The last row the load dispatched.
        """
        if (key := self.checkpointing) is None:
            return
        try:
            log_last_document_indexed(row, key)
        except Exception:
            logger.exception("Could not checkpoint %s", key)

    def _clear_checkpoint(self) -> None:
        """Drop the checkpoint, load completed."""
        if (key := self.checkpointing) is None:
            return
        try:
            get_redis_interface("CACHE").delete(key)
        except Exception:
            logger.exception("Could not clear checkpoint %s", key)

    def _dispatch_all(self) -> LoadReport:
        """Read the run database and hand every usable row to the queue."""
        report = LoadReport()
        if self.start_row:
            logger.info(
                "Loading %s from row %s", self.database.name, self.start_row
            )
        else:
            # Starting from 0, fresh ledger
            self.ledger.clear()
        self.ledger.start()
        for number, row in self.rows():
            report.seen += 1
            if report.seen % CHECKPOINT_EVERY == 0:
                logger.info(
                    "Loading %s: %s seen, %s dispatched",
                    self.database.name,
                    report.seen,
                    report.dispatched,
                )
                self._checkpoint(number - 1)
            prepared = self._prepare(number, row)
            if prepared is RowOutcome.REFUSED:
                report.refused += 1
                continue
            if prepared is RowOutcome.INVALID:
                report.invalid += 1
                continue
            self._dispatch(number, prepared)
            report.dispatched += 1
            if self.db_delay:
                time.sleep(self.db_delay)
        self._clear_checkpoint()
        logger.info(
            "Dispatched %s rows of %s", report.dispatched, self.database.name
        )
        return report

    def _dispatch(
        self,
        number: int,
        scrape: ScrapeType,
        *,
        retry: RetryRows | None = None,
    ) -> None:
        """Send one row's merge to the queue, writing it down as it goes.

        Args:
            number: The row's position in the query.
            scrape: The validated scrape. Its own dump is what the worker
                gets, so what the worker validates is what this load read.
            retry: What a retry read from the ledger, when this is one
                putting the row back rather than its first dispatch. See
                `LoadLedger.redispatched`.
        """
        # Imported here because the task module imports the registry, which
        # imports every loader, which imports this module.
        from cl.corpus_importer.tasks import merge_state_scrape_row

        for throttle in self.throttles:
            throttle.maybe_wait()
        if retry is None:
            self.ledger.dispatched(number, self.label(scrape))
        else:
            self.ledger.redispatched(
                number, self.label(scrape), errored=number in retry.errored
            )
        merge_state_scrape_row.si(
            loader=self.name,
            row=number,
            payload=scrape.model_dump_json(),
            run_key=self.run_key,
            extract=self.extract,
            extraction_queue=self.extraction_queue,
        ).set(queue=self.ingest_queue).apply_async()

    def verify(self, report: LoadReport) -> None:
        """Wait for the dispatched merges, then say what never came back.

        A load's own process cannot tell a merge that is queued from one that
        will never run: celery drops a task whose retries run out or whose
        worker is killed, and says nothing to anyone. This reads the ledger
        instead, which both sides write to, and fills in the half of the
        report the loading process could not know -- including `missing`, the
        rows that were dispatched and never heard from again.

        Where the load wrote documents, it goes on to check those against the
        database, since a merge reporting success says only that extraction
        was dispatched, not that it ran.

        Each wait ends one of three ways, and which one it was is what the
        report is read on. A count that reaches zero is a clean run. A count
        that holds steady for `in_flight_time` says the rest is not coming, and
        that is the finding. A count still falling when `verify_timeout` runs
        out says only that the load stopped watching -- see `WaitOutcome`.

        This establishes the facts and then hands them to `alert`, which is
        what decides any of it is worth waking someone over.

        Args:
            report: The report to fill in, modified in place.
        """
        if not self.should_verify:
            return
        ledger = self.ledger
        report.missing_count, report.merge_wait = self._await_drain(
            ledger.outstanding_count, poll=MERGE_POLL, work="merges"
        )
        if report.missing_count:
            report.missing = ledger.outstanding(OUTSTANDING_SHOWN)
        totals = ledger.totals()
        report.dispatched = totals.dispatched or report.dispatched
        report.merged = totals.merged
        report.rejected = totals.rejected
        report.errored = totals.errored
        report.creates = totals.creates
        report.updates = totals.updates
        report.files = totals.files
        if self.extract and (model := self.document_model) is not None:
            report.extraction = self._await_extraction(ledger, model)
        self.alert(report)
        # The ledger is left where it is. It expires on its own, and until it
        # does it is the only account of what a run did -- which a run that
        # was resumed partway adds to rather than replaces.

    def alert(self, report: LoadReport) -> None:
        """Raise, to the log and so to Sentry, whatever a load got wrong.

        The one place that decides what is worth an alert, kept apart from the
        checks that established the facts so that neither is buried in the
        other. It stays on the loader rather than moving to the command that
        usually drives one, because anything calling `load()` wants these
        raised and a caller that is not a management command has no other way
        to hear about them.

        Each category is fingerprinted so the four arrive in Sentry as four
        issues rather than one heap: a docket the database would not take, a
        docket celery lost, a file that never reached the public bucket, and a
        document nothing ever read are four different problems with four
        different people to chase. See `fingerprint` for why they group by
        loader and not by run.

        Note the asymmetry with the per-docket failures the workers report:
        those reach Sentry whether or not this ever runs. Everything here
        depends on a load having stayed to verify itself.

        Args:
            report: The filled-in report.
        """
        if report.failed:
            # Each worker already logged the docket it gave up on. This is the
            # run-level count, filed under the same issue.
            logger.error(
                "%s of %s dockets of the %s run would not merge: %s rejected "
                "by a merge that ran, %s errored before one could.",
                report.failed,
                report.dispatched,
                self.name,
                report.rejected,
                report.errored,
                extra=fingerprint(self.name, LoadPhase.MERGE),
            )
        if report.dropped:
            logger.error(
                "%s dockets of the %s run were dispatched and never reported "
                "back, which means celery lost them: a worker died mid-merge "
                "or the message went astray. Nothing else will say so. "
                "Re-run the load over them; merging is idempotent. "
                "Run database %s. Here are %s of them, and every one is in "
                "Redis at %s until that key expires: %s",
                report.missing_count,
                self.name,
                self.database.name,
                len(report.missing),
                self.ledger.pending_key(),
                report.missing,
                extra=fingerprint(self.name, LoadPhase.RECONCILIATION),
            )
        if unpublished := report.files.unpublished:
            logger.error(
                "%s files of the %s run are not in the bucket CourtListener "
                "serves, so %s documents point at nothing. %s were not where "
                "the scrape said they were, which re-running the load will "
                "not mend -- the scrape has to run again. %s were refused by "
                "the bucket, which re-running the load will. Run database %s.",
                unpublished,
                self.name,
                unpublished,
                report.files.missing,
                report.files.failed,
                self.database.name,
                extra=fingerprint(self.name, LoadPhase.PUBLISHING),
            )
        if (extraction := report.extraction) and extraction.abandoned:
            logger.error(
                "%s documents written by the %s run have no extracted text "
                "and no failure recorded against them, so extraction never "
                "ran on them. A call to the extraction service that fails "
                "leaves no other trace. `state_document_download "
                "--skip-download` will pick them up. Run database %s, first "
                "%s of them: %s",
                extraction.outstanding,
                self.name,
                self.database.name,
                len(extraction.sample),
                extraction.sample,
                extra=fingerprint(self.name, LoadPhase.EXTRACTION),
            )

    def _await_drain(
        self,
        count: Callable[[], int],
        *,
        poll: float,
        work: str,
    ) -> tuple[int, WaitOutcome]:
        """Watch `count` come down, and say why the watching stopped.

        The signal is our own outstanding count, not anything celery is asked
        about. That matters for three reasons: celery cannot see a task a dead
        worker took with it, an `inspect` broadcast costs every worker in the
        fleet a reply, and a task name says nothing about which run dispatched
        it -- a concurrent load of the same court would look like work in
        flight forever. A count that keeps falling, however slowly, says
        somebody is still working on our rows; a count that stops says nobody
        is.

        Each call gets its own `verify_timeout`, so no phase is starved by
        another running long, and none of the budget is spent dispatching --
        `load` sends everything before it verifies anything.

        Args:
            count: Reads how much is still outstanding. Called once per
                pass, so it wants to be cheap.
            poll: Seconds between passes.
            work: What is being waited on, for the log line.

        Returns:
            What is still outstanding, and how the wait ended.
        """
        deadline = time.monotonic() + self.verify_timeout
        outstanding = count()
        steady_since = time.monotonic()
        while outstanding:
            now = time.monotonic()
            if now - steady_since >= self.in_flight_time:
                return outstanding, WaitOutcome.STALLED
            if now >= deadline:
                return outstanding, WaitOutcome.TIMED_OUT
            logger.info(
                "Waiting on %s %s of %s",
                outstanding,
                work,
                self.database.name,
            )
            time.sleep(poll)
            if (current := count()) != outstanding:
                outstanding, steady_since = current, time.monotonic()
        return 0, WaitOutcome.DRAINED

    def _await_extraction(
        self, ledger: LoadLedger, model: type[AbstractStateDocument]
    ) -> ExtractionReport:
        """Wait for the documents the run dispatched to come back extracted.

        Waits and reports; whether what it finds is worth an alert is `alert`'s
        to decide.

        Args:
            ledger: The run's ledger, read for the count dispatched and the
                moment the run began.
            model: The document model the run's merges wrote.

        Returns:
            What became of them.
        """
        totals = ledger.totals()
        since = ledger.started()
        if not totals.documents or since is None:
            return ExtractionReport(dispatched=totals.documents, since=since)
        # Polling asks only for the count; the full picture, which costs two
        # more queries, is put together once at the end.
        _, wait = self._await_drain(
            lambda: self.published_only(model.unextracted(since)).count(),
            poll=EXTRACTION_POLL,
            work="extractions",
        )
        # Always ask for the full picture, even where nothing is outstanding: a
        # document extraction ran on and could not read leaves nothing
        # outstanding but is still worth reporting, and it is two queries
        # once at the end of a run.
        return self._extraction_status(
            ledger, model, totals.documents, since, wait
        )

    @classmethod
    def _extraction_status(
        cls,
        ledger: LoadLedger,
        model: type[AbstractStateDocument],
        dispatched: int,
        since: datetime,
        wait: WaitOutcome,
    ) -> ExtractionReport:
        """Gets extraction status for this model since the run started.

        Updates the ledger accordingly.

        Args:
            ledger: The run's ledger, handed the outstanding PKs.
            model: The document model the run's merges wrote.
            dispatched: How many documents the run sent to be extracted.
            since: The moment the run began.
            wait: How the wait on extraction ended.

        Returns:
            What the database says.
        """
        outstanding: list[int] = list(
            cls.published_only(model.unextracted(since)).values_list(
                "pk", flat=True
            )
        )
        ledger.retry_documents(outstanding)
        return ExtractionReport(
            dispatched=dispatched,
            outstanding=len(outstanding),
            failed=model.written_since(since)
            .filter(ocr_status=model.OCR_FAILED)
            .count(),
            sample=outstanding[:OUTSTANDING_SHOWN],
            since=since,
            wait=wait,
        )
