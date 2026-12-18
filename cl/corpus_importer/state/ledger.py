"""The record of outstanding loader work.

This is additional bookkeeping to verify that we haven't dropped anything
during our celery run. We keep track of mergers/extractions in flight, and
report in the end if anything is missing.

Alongside that, a ledger holds the two sets `--retry` works from: the rows
whose merge never reached a verdict, and the documents a run wrote that
extraction never came back on. Both are drained by the retry that reads them
and refilled by whatever fails again, so neither needs pruning as work
succeeds -- a row or document that comes back clean is simply never re-added.

Every key is written with a TTL, so a run nobody comes back to verify does not
leave its ledger behind for good.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final
lazy from collections.abc import Collection

from django.utils import timezone
lazy from redis import Redis

from cl.corpus_importer.state.utils import NO_FILES, FileTally, MergeResult
from cl.lib.redis_utils import get_redis_interface

logger = logging.getLogger(__name__)

LEDGER_TTL: Final = 60 * 60 * 24 * 7
"""Seconds a ledger outlives its last write. A week is long enough to come
back to a weekend's run on Monday and short enough that abandoned runs clear
themselves out."""

PARTS: Final = (
    "pending",
    "counts",
    "creates",
    "updates",
    "started",
    "merge_retry",
    "extraction_retry",
)
"""Every key a ledger writes, for `clear` to take away together."""

FILE_COUNTS: Final = {
    "moved": "files_moved",
    "missing": "files_missing",
    "failed": "files_failed",
}


@dataclass(frozen=True)
class LedgerTotals:
    """What a run's ledger adds up to.

    These span the run database rather than any one pass over it: a load
    resumed with `--auto-resume` adds to the totals its first attempt left,
    which is the point of not clearing them.

    Attributes:
        dispatched: Rows sent to the merge queue.
        merged: Rows whose merge came back clean.
        rejected: Rows whose merge ran and reported failures.
        errored: Rows whose merge could not run to a verdict at all.
        documents: Documents sent to the extraction queue.
        creates: Objects created, counted per model name.
        updates: Objects updated, counted per model name.
        files: What the run's merges did with the scraped files they had to
            publish. See `cl.corpus_importer.state.utils.FileTally`.
    """

    dispatched: int = 0
    merged: int = 0
    rejected: int = 0
    errored: int = 0
    documents: int = 0
    creates: dict[str, int] = field(default_factory=dict)
    updates: dict[str, int] = field(default_factory=dict)
    files: FileTally = NO_FILES

    @property
    def failed(self) -> int:
        """Rows that did not merge."""
        return self.rejected + self.errored


@dataclass(frozen=True)
class RetryRows:
    """The rows a retry has to put back on the queue.

    Attributes:
        errored: Rows whose merge reported that it could not reach a
            verdict.
        lost: Rows that were dispatched and never reported either way, which
            is celery having dropped them.
    """

    errored: set[int] = field(default_factory=set)
    lost: set[int] = field(default_factory=set)

    @property
    def rows(self) -> set[int]:
        """Every row to retry, however it came to be one."""
        return self.errored | self.lost

    def __bool__(self) -> bool:
        """Whether there is anything to retry at all."""
        return bool(self.errored or self.lost)


class LoadLedger:
    """One run's ledger, keyed off the run database it loads."""

    def __init__(self, key: str, ttl: int = LEDGER_TTL) -> None:
        """Initialize the ledger.

        Args:
            key: The run's key, which the ledger's own keys hang off.
            ttl: Seconds each key outlives its last write.
        """
        self.key = key
        self.ttl = ttl

    @property
    def _redis(self) -> Redis:
        """The Redis the ledger is kept in."""
        return get_redis_interface("CACHE")

    def _name(self, part: str) -> str:
        """The Redis key holding one part of the ledger."""
        return f"{self.key}:{part}"

    def clear(self) -> None:
        """Drop the whole ledger, for a run starting over from the top."""
        try:
            self._redis.delete(*(self._name(part) for part in PARTS))
        except Exception:
            logger.exception("Could not clear the ledger at %s", self.key)

    def start(self) -> datetime:
        """Mark when this run began, and say when that was.

        Returns:
            When the run began, whether this call set it or an earlier
            one did.
        """
        now = timezone.now()
        try:
            name = self._name("started")
            # NX so a resumed run keeps the moment its first attempt set.
            self._redis.set(name, now.isoformat(), nx=True, ex=self.ttl)
            if stored := self._redis.get(name):
                return datetime.fromisoformat(stored)
        except Exception:
            logger.exception("Could not start the ledger at %s", self.key)
        return now

    def started(self) -> datetime | None:
        """When this run began, or `None` if nothing recorded it."""
        try:
            if stored := self._redis.get(self._name("started")):
                return datetime.fromisoformat(stored)
        except Exception:
            logger.exception("Could not read the ledger at %s", self.key)
        return None

    def dispatched(self, row: int, label: str) -> None:
        """Record that `row` has gone to the merge queue for the first time.

        Args:
            row: The row's position in the run database's query.
            label: Something to recognise the row by, such as its docket
                number, so the report can name it without a second lookup.
        """
        self._pend(row, label)
        self._count(dispatched=1)

    def redispatched(self, row: int, label: str, errored: bool) -> None:
        """Record that a retry has put `row` back on the merge queue.

        The row was counted as dispatched when it first went, so it is not
        counted again.

        Args:
            row: The row's position in the run database's query.
            label: Something to recognise the row by. See `dispatched`.
            errored: Whether the row is going back after an error that was
                counted against the run, which this takes back. Its retried merge
                counts it again if it fails again.
        """
        self._pend(row, label)
        if errored:
            self._count(errored=-1)

    def withdrawn(self, errored: int, lost: int) -> None:
        """Take back the counts of rows a retry read and will not dispatch.

        A row held for retry that has stopped being usable, or that the run
        database no longer has, is no longer retryable, so leaving it counted
        as dispatched or errored would have every later verification alert on
        work nothing can finish. The retry reports those rows itself.

        Args:
            errored: Rows held after an error, now withdrawn.
            lost: Rows celery lost, now withdrawn.
        """
        counts: dict[str, int] = {}
        if errored or lost:
            counts["dispatched"] = -(errored + lost)
        if errored:
            counts["errored"] = -errored
        self._count(**counts)

    def _pend(self, row: int, label: str) -> None:
        """Write `row` into the pending hash, where it waits for an outcome."""
        try:
            name = self._name("pending")
            pipeline = self._redis.pipeline()
            pipeline.hset(name, str(row), label or str(row))
            pipeline.expire(name, self.ttl)
            pipeline.execute()
        except Exception:
            logger.exception("Could not dispatch row %s to %s", row, self.key)

    def merged(
        self, row: int, result: MergeResult, files: FileTally = NO_FILES
    ) -> None:
        """Record that `row` merged cleanly, and what its merge wrote.

        Args:
            row: The row's position in the run database's query.
            result: The merge's result, counted into the run's totals.
            files: What became of the files the merge had to publish.
        """
        self._settle(row, "merged", result, files)

    def rejected(
        self, row: int, result: MergeResult, files: FileTally = NO_FILES
    ) -> None:
        """Record that `row`'s merge failed.

        Args:
            row: The row's position in the run database's query.
            result: The merge's result. A merge that failed partway still
                created and updated objects worth counting.
            files: What became of the files the merge had to publish.
        """
        self._settle(row, "rejected", result, files)

    def errored(self, row: int) -> None:
        """Record that `row`'s merge never reached a verdict.

        Kept apart from `rejected` because the two want different people: a
        rejected row is a scrape to go and fix, an errored one is a row to
        re-run. See `LedgerTotals`.

        Args:
            row: The row's position in the run database's query.
        """
        self._settle(row, "errored", None, NO_FILES)
        self._hold_for_retry(self._name("merge_retry"), (str(row),))

    def extracting(self, documents: int) -> None:
        """Record document sent for text extraction, to check up on later.

        Args:
            documents: How many went to the extraction queue.
        """
        if documents:
            self._count(documents=documents)

    def outstanding_count(self) -> int:
        """How many dispatched rows are pending an outcome.

        This is what a load's wait polls on.
        """
        try:
            return int(self._redis.hlen(self._name("pending")))
        except Exception:
            logger.exception("Could not read the ledger at %s", self.key)
            return 0

    def outstanding(self, limit: int) -> dict[int, str]:
        """Some(limit) of the rows that never reported either way, to name in a report.

        Args:
            limit: The most to return.

        Returns:
            Row number to the label it was dispatched under, lowest rows
            first.
        """
        try:
            _, pending = self._redis.hscan(self._name("pending"), count=limit)
        except Exception:
            logger.exception("Could not read the ledger at %s", self.key)
            return {}
        rows = sorted((int(row), label) for row, label in pending.items())
        return dict(rows[:limit])

    def retry_documents(self, pks: Collection[int]) -> None:
        """Record documents extraction has not come back on, to retry later.

        Called from a load's verification pass, which has just asked the
        database the same question. What lands here is therefore a snapshot
        taken at that moment rather than a live answer, which is the point:
        intersected with the same query at retry time, it holds a retry to the
        documents *this* run was waiting on, where the query alone would sweep
        in any later run's outstanding documents too.

        Args:
            pks: The documents still waiting. Held as a set, so a second
                verification pass over the same run adds nothing new.
        """
        self._hold_for_retry(
            self._name("extraction_retry"), tuple(str(pk) for pk in pks)
        )

    def retry_counts(self) -> tuple[int, int]:
        """How much is waiting to be retried, without taking any of it.

        Returns:
            Rows whose merge wants re-running, and documents whose
            extraction does.
        """
        try:
            pipeline = self._redis.pipeline()
            pipeline.scard(self._name("merge_retry"))
            pipeline.hlen(self._name("pending"))
            pipeline.scard(self._name("extraction_retry"))
            errored, pending, documents = pipeline.execute()
        except Exception:
            logger.exception("Could not read the ledger at %s", self.key)
            return 0, 0
        return int(errored) + int(pending), int(documents)

    def rows_to_retry(self) -> RetryRows:
        """Take the rows whose merge never reached a verdict.

        Drains the redis values during read!

        Returns:
            The rows to re-dispatch, by their position in the query.
        """
        return RetryRows(
            errored=_numbers(self._drain_set(self._name("merge_retry"))),
            lost=_numbers(self._drain_hash(self._name("pending"))),
        )

    def documents_to_retry(self) -> set[int]:
        """Take the documents extraction never came back on.

        Drains the redis values during read!

        Returns:
            The document PKs to re-check and re-dispatch.
        """
        pks = self._drain_set(self._name("extraction_retry"))
        return {int(pk) for pk in pks if pk.lstrip("-").isdigit()}

    def pending_key(self) -> str:
        """The Redis key holding every outstanding row, for a report to point at when it can only name a few of them."""
        return self._name("pending")

    def totals(self) -> LedgerTotals:
        """Everything the run's merges reported, added up."""
        try:
            counts = self._redis.hgetall(self._name("counts"))
            creates = self._redis.hgetall(self._name("creates"))
            updates = self._redis.hgetall(self._name("updates"))
        except Exception:
            logger.exception("Could not read the ledger at %s", self.key)
            return LedgerTotals()
        return LedgerTotals(
            dispatched=int(counts.get("dispatched", 0)),
            merged=int(counts.get("merged", 0)),
            rejected=int(counts.get("rejected", 0)),
            errored=int(counts.get("errored", 0)),
            documents=int(counts.get("documents", 0)),
            creates={model: int(n) for model, n in creates.items()},
            updates={model: int(n) for model, n in updates.items()},
            files=FileTally(
                **{
                    attribute: int(counts.get(field_name, 0))
                    for attribute, field_name in FILE_COUNTS.items()
                }
            ),
        )

    def _settle(
        self,
        row: int,
        outcome: str,
        result: MergeResult | None,
        files: FileTally,
    ) -> None:
        """Take `row` off the pending hash and count what its merge did."""
        try:
            self._redis.hdel(self._name("pending"), str(row))
        except Exception:
            logger.exception("Could not settle row %s of %s", row, self.key)
        self._count(**{outcome: 1} | _file_counts(files))
        if result is None:
            return
        for part, models in (
            ("creates", result.creates),
            ("updates", result.updates),
        ):
            if not models:
                continue
            try:
                name = self._name(part)
                pipeline = self._redis.pipeline()
                for model, pks in models.items():
                    pipeline.hincrby(name, model, len(pks))
                pipeline.expire(name, self.ttl)
                pipeline.execute()
            except Exception:
                logger.exception(
                    "Could not count %s against %s", part, self.key
                )

    def _hold_for_retry(self, name: str, members: Collection[str]) -> None:
        """Add `members` to one of the retry sets, and keep it alive.

        Args:
            name: The Redis key of the set.
            members: What to add. An empty collection writes nothing, so a
                run with nothing to retry leaves no key behind at all.
        """
        if not members:
            return
        try:
            pipeline = self._redis.pipeline()
            pipeline.sadd(name, *members)
            pipeline.expire(name, self.ttl)
            # A no-op to reset the ttl
            pipeline.expire(self._name("started"), self.ttl)
            pipeline.execute()
        except Exception:
            logger.exception(
                "Could not hold %s members in %s", len(members), name
            )

    def _drain_set(self, name: str) -> set[str]:
        """Read a set and delete it in one round trip.

        Args:
            name: The Redis key of the set.

        Returns:
            What it held, empty where Redis could not be reached.
        """
        try:
            pipeline = self._redis.pipeline()
            pipeline.smembers(name)
            pipeline.delete(name)
            members, _ = pipeline.execute()
        except Exception:
            logger.exception("Could not drain %s", name)
            return set()
        return set(members)

    def _drain_hash(self, name: str) -> set[str]:
        """Read a hash's fields and delete it in one round trip.

        Args:
            name: The Redis key of the hash.

        Returns:
            Its fields, empty where Redis could not be reached.
        """
        try:
            pipeline = self._redis.pipeline()
            pipeline.hkeys(name)
            pipeline.delete(name)
            fields, _ = pipeline.execute()
        except Exception:
            logger.exception("Could not drain %s", name)
            return set()
        return set(fields)

    def _count(self, **counts: int) -> None:
        """Add to the run's counters, and keep them alive.

        Args:
            counts: Field in the `counts` hash to how much to add to it.
                Sent as one pipeline, since every counter a call is given lives in
                the same hash.
        """
        if not counts:
            return
        try:
            name = self._name("counts")
            pipeline = self._redis.pipeline()
            for field_name, by in counts.items():
                pipeline.hincrby(name, field_name, by)
            pipeline.expire(name, self.ttl)
            pipeline.execute()
        except Exception:
            logger.exception(
                "Could not count %s against %s",
                ", ".join(counts),
                self.key,
            )


def _numbers(rows: Collection[str]) -> set[int]:
    """The row numbers among `rows`, which Redis hands back as strings.

    Args:
        rows: What one of the ledger's keys held.

    Returns:
        Those that are row numbers, as numbers.
    """
    return {int(row) for row in rows if row.lstrip("-").isdigit()}


def _file_counts(files: FileTally) -> dict[str, int]:
    """The counter fields one merge's file outcomes add to.

    Args:
        files: What the merge did with the files it had to publish.

    Returns:
        Field in the `counts` hash to how much to add, leaving out the
        outcomes that did not happen so that the usual merge writes nothing
        extra at all.
    """
    if not files:
        return {}
    return {
        field_name: count
        for attribute, field_name in FILE_COUNTS.items()
        if (count := getattr(files, attribute))
    }
