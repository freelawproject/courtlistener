"""Pools: which stored rows a group of sibling mergers can match, and the readers that fetch them."""

from __future__ import annotations

import copy
import typing
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Any, Self, cast, override

from django.db.models import Manager, Model, Q, QuerySet
lazy from django.db.models.expressions import Combinable

from .specifications import AttributeMerger, Source

if typing.TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from .base import Merger

type Ordering = tuple[str, ...]
"""Fields rows are ordered by, each a field name or `pk` with an optional `-`."""


@dataclass(slots=True)
class PoolReader[M: Model](ABC):
    """Hands out the rows of a pool to the mergers of a sibling group.

    A reader is built per sibling group by `Pool.reader` and lives as long as the group's matching does.

    Attributes:
        query: The pool's query, which each request narrows.
    """

    query: QuerySet[M]

    @abstractmethod
    def rows(self, where: Callable[[], Q], ordering: Ordering) -> Sequence[M]:
        """Get the rows that may match what a match tier claims.

        Args:
            where: Builds a filter every row the tier can match satisfies. A reader may return rows that do not satisfy it, so callers match the rows they get back.
            ordering: The order the rows are wanted in.

        Returns:
            The rows, in `ordering`.
        """

    @abstractmethod
    def prune(self, relation: QuerySet[M], keep: Collection[Any]) -> None:
        """Delete the rows of a parent's relation that were not kept.

        Args:
            relation: The parent's rows in the relation being replaced.
            keep: The primary keys of the rows to keep.
        """


@dataclass(slots=True)
class WholeReader[M: Model](PoolReader[M]):
    """Reads a pool's rows in one query, so every tier is matched in memory.

    Suits pools that are small and bounded by the group, such as what a parent holds in a relation.

    Attributes:
        ordering: The order the query's rows come in. Requests for any other ordering are sorted in memory.
    """

    ordering: Ordering
    _rows: list[M] | None = field(default=None, init=False)

    def _read(self) -> list[M]:
        """The query's rows, read on the first call only."""
        if self._rows is None:
            self._rows = list(self.query)
        return self._rows

    @override
    def rows(self, where: Callable[[], Q], ordering: Ordering) -> Sequence[M]:
        """Get every row of the pool; `where` is not built.

        Rows created after the first call are not included.
        """
        rows = list(self.query)
        if ordering == self.ordering:
            return rows
        ordered = list(rows)
        for item in reversed(ordering):
            value = attrgetter(item.removeprefix("-"))
            ordered.sort(
                key=lambda row: (value(row) is None, value(row)),
                reverse=item.startswith("-"),
            )
            ordered.sort(key=lambda row: value(row) is None)
        return ordered

    @override
    def prune(self, relation: QuerySet[M], keep: Collection[Any]) -> None:
        """Delete the pool's rows whose primary key is not kept, reading them first if they have not been read."""
        read = {row.pk for row in self._read()}
        self.query.model._default_manager.filter(
            pk__in=read - set(keep)
        ).delete()


@dataclass(slots=True)
class KeyedReader[M: Model](PoolReader[M]):
    """Reads a pool's rows with one query per request, filtered by what the request claims.

    Suits pools whose scope is larger than a group needs, such as everything under a docket where a group is one party's attorneys.
    """

    @override
    def rows(self, where: Callable[[], Q], ordering: Ordering) -> Sequence[M]:
        """Query the pool's rows satisfying `where`; every call is a query."""
        return list(self.query.filter(where()).order_by(*ordering))

    @override
    def prune(self, relation: QuerySet[M], keep: Collection[Any]) -> None:
        """Delete the relation's rows whose primary key is not kept, without reading them first."""
        relation.exclude(pk__in=keep).delete()


class Pool(ABC):
    """Says which stored rows a group of sibling mergers can match.

    Attributes:
        filters: Expressions bounding the pool's rows, by query filter name.
        annotations: Expressions put on every row the pool reads, by the key they are read back under.
    """

    def __init__(self) -> None:
        """Build a pool."""
        self.annotations: Mapping[str, Combinable] = {}

    def annotate(self, **annotations: Combinable) -> Self:
        """Add annotations to the pool.

        Args:
            **annotations: Django query expressions, by key.

        Returns:
            A new pool with the annotations added.
        """
        annotated = copy.copy(self)
        annotated.annotations = {**self.annotations, **annotations}
        return annotated

    def query[M: Model](
        self,
        merger: type[Merger[Any, Any, M]],
        base: QuerySet[M],
        ordering: Ordering,
    ) -> QuerySet[M]:
        """Build the query for the pool's rows out of a base query.

        Args:
            merger: The merger class whose fields the rows are loaded with.
            base: The query bounding the rows by the pool's filters.
            ordering: The order of the rows.

        Returns:
            The base query loading the merger's fields, with the pool's annotations, ordered.
        """
        return (
            base.only(*merger.config.fields)
            .prefetch_related(*merger.config.registry.prefetch)
            .annotate(**self.annotations)
            .order_by(*ordering)
        )

    @abstractmethod
    def reader[M: Model](
        self,
        merger: type[Merger[Any, Any, M]],
        *,
        relation: QuerySet[M] | None,
        params: Any,
        ordering: Ordering,
    ) -> PoolReader[M]:
        """Build the reader of this pool's rows for a sibling group.

        Args:
            merger: The class of the group's mergers.
            relation: What the parent holds in the group's relation, if the group is a relation of another merger.
            params: The params the group's mergers were created with, which the pool's filters are evaluated against.
            ordering: The first match tier's ordering.

        Returns:
            The reader of the pool's rows.
        """


class Siblings(Pool):
    """Rows with the same parent object."""

    @override
    def reader[M: Model](
        self,
        merger: type[Merger[Any, Any, M]],
        *,
        relation: QuerySet[M] | None,
        params: Any,
        ordering: Ordering,
    ) -> PoolReader[M]:
        """Read the parent's relation whole, from its prefetched rows when it has them.

        Raises:
            TypeError: If there is no relation, as for a root merger.
        """
        if relation is None:
            raise TypeError(
                "A Siblings pool needs a parent's relation to read"
            )
        if relation._result_cache is not None:
            # The relation was prefetched with the first tier's ordering.
            return WholeReader(relation, ordering)
        return WholeReader(self.query(merger, relation, ordering), ordering)


class Relatives(Pool):
    """The model's rows bounded by filters on an ancestor or params."""

    def __init__(self, **filters: Any) -> None:
        """Build the pool.

        Args:
            **filters: Filter expressions bounding the pool, each reading only params, ancestors and constants.

        Raises:
            TypeError: If a filter is not such an expression.
        """
        super().__init__()

        for name, value in filters.items():
            if value._sources & Source.DATABASE:
                raise TypeError(
                    f"Pool filter {name!r} may only read params, ancestors and constants"
                )
        self.filters: Mapping[str, AttributeMerger] = filters

    @override
    def reader[M: Model](
        self,
        merger: type[Merger[Any, Any, M]],
        *,
        relation: QuerySet[M] | None,
        params: Any,
        ordering: Ordering,
    ) -> PoolReader[M]:
        """Read the model's rows that satisfy the filters, one query per request."""
        manager = cast("Manager[M]", merger.config.model._default_manager)
        base = manager.filter(
            **{
                name: value.transform(None, params, None)
                for name, value in self.filters.items()
            }
        )
        return KeyedReader(self.query(merger, base, ordering))


class Global(Relatives):
    """Every row of the model's default manager."""

    def __init__(self) -> None:
        """Build the pool."""
        super().__init__()
