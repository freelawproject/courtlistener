"""Results of merging scraped state data, with the files each merge handled."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final
lazy from datetime import date

from juriscraper.state.docket import Docket


@dataclass(frozen=True, slots=True)
class FileTally:
    """What a merge did with the files a scrape had waiting for it.

    Instances are immutable and combine with `|`. `NO_FILES` is the shared
    empty one, so a merge that touched no file allocates nothing.

    Attributes:
        moved: Files now at their published key because this merge's
            publish put them there.
        missing: Files that were not there to move -- a path outside the
            scrape's layout, or a key the bucket does not hold. Re-running
            the load will not conjure these; the scrape has to be run again.
        failed: Files the storage backend refused to copy for some other
            reason. These are worth re-running the load over.
    """

    moved: int = 0
    missing: int = 0
    failed: int = 0

    def __bool__(self) -> bool:
        """Whether this counted anything at all."""
        return bool(self.moved or self.missing or self.failed)

    def __or__(self, other: FileTally) -> FileTally:
        """Add two tallies together.

        An empty tally is returned as the other side rather than summed, since
        almost every merge in a tree touches no file and there is no reason for
        each of them to allocate.
        """
        if not other:
            return self
        if not self:
            return other
        return FileTally(
            moved=self.moved + other.moved,
            missing=self.missing + other.missing,
            failed=self.failed + other.failed,
        )

    @property
    def unpublished(self) -> int:
        """Files that had a move to make and did not make it."""
        return self.missing + self.failed

    def __str__(self) -> str:
        return (
            f"{self.moved} moved, {self.missing} not found, "
            f"{self.failed} could not be moved"
        )


NO_FILES: Final = FileTally()


@dataclass
class MergeResult:
    """Stores data about the result of an attempted merge operation.

    Attributes:
        creates: Objects which needed to be created. Key is object name and
            value is a list of PKs to created objects.
        updates: Objects which needed to be updated.
        failures: Objects for which the merge operation failed. Items will be
            None if an object needed to be created but that operation failed.
    """

    creates: dict[str, set[Any]] = field(default_factory=dict)
    updates: dict[str, set[Any]] = field(default_factory=dict)
    failures: dict[str, list[Any | None]] = field(default_factory=dict)

    @staticmethod
    def union[S, U](a: MergeResult, b: MergeResult) -> MergeResult:
        """Creates a new MergeResult object storing the combined results of two objects."""
        return MergeResult(
            creates={
                k: a.creates.get(k, set()) | b.creates.get(k, set())
                for k in a.creates.keys() | b.creates.keys()
            },
            updates={
                k: a.updates.get(k, set()) | b.updates.get(k, set())
                for k in a.updates.keys() | b.updates.keys()
            },
            failures={
                k: [*a.failures.get(k, []), *b.failures.get(k, [])]
                for k in a.failures.keys() | b.failures.keys()
            },
        )

    def __or__(self, other: MergeResult) -> MergeResult:
        return MergeResult.union(self, other)

    @property
    def success(self) -> bool:
        """Whether the merge recorded no failures."""
        return not self.failures

    @property
    def update(self) -> bool:
        """Whether the merge updated anything."""
        return bool(self.updates)

    @property
    def create(self) -> bool:
        """Whether the merge created anything."""
        return bool(self.creates)

    @staticmethod
    def created(model: str, pk: Any) -> MergeResult:
        """Shorthand for the result of a successful create operation.

        Args:
            model: The model which was created.
            pk: The primary key of created object.

        Returns:
            The constructed MergeResult object.
        """
        return MergeResult(creates={model: {pk}})

    @staticmethod
    def updated(model: str, pk: Any) -> MergeResult:
        """Shorthand for the result of a successful update operation.

        Args:
            model: The model which was updated.
            pk: The primary key of the updated object.

        Returns:
            The constructed MergeResult object.
        """
        return MergeResult(updates={model: {pk}})

    @staticmethod
    def failed(model: str, pk: Any | None = None) -> MergeResult:
        """Shorthand for the result of a failed merge operation.

        Args:
            model: The model which failed.
            pk: The (optional) primary key of the failed object.

        Returns:
            The constructed MergeResult object.
        """
        return MergeResult(failures={model: [pk]})

    @staticmethod
    def unnecessary() -> MergeResult:
        """Shorthand for the result of an unnecessary merge operation.

        Returns:
            The constructed MergeResult object.
        """
        return MergeResult()


def date_last_filing[DocketT: Docket](docket_data: DocketT) -> date | None:
    """Get the date of the most recent filing in a docket or `None` if unavailable."""
    filing_dates = sorted(
        e.date_filed for e in docket_data.entries if e.date_filed
    )
    return filing_dates[-1] if filing_dates else docket_data.date_filed


def latest_date(*dates: date | None) -> date | None:
    """Get the latest of several dates, ignoring `None`, or `None` if there are none."""
    return max((d for d in dates if d is not None), default=None)
