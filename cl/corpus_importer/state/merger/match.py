"""Declarations of how a merger picks the stored row it merges into, and the checks that bind them to a merger."""

from __future__ import annotations

import logging
import operator
import typing
from dataclasses import dataclass, field
from functools import cached_property, partial, reduce
from typing import Any, Final, cast, override

from django.db.models import Field, Model, Q, QuerySet

from cl.corpus_importer.state.utils import MergeResult

from .parameters import Create, Update
from .pool import Ordering, Pool, PoolReader, Relatives
from .specifications import Comparison, ShorthandComparison
lazy from . import state as MergerState

if typing.TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable, Sequence

    from .base import Merger

logger = logging.getLogger(__name__)


# These should be sentinels, but those don't seem to work with `match` statements so here we are
@dataclass(slots=True)
class Next:
    """Fall through to the next tier. After the last tier, a merger that matched nothing creates and one that is a duplicate is judged by its candidates."""


@dataclass(slots=True)
class Fail:
    """Fail the merger, or as a `duplicate` outcome every merger sharing the key."""

    text: str = ""

    def create(self, text: str) -> Fail:
        """Create a new instance with the given text appended to the message."""
        return Fail(self.text + "; " + text)


@dataclass(slots=True)
class First:
    """Take the first candidate in a tier's given order."""


@dataclass(slots=True)
class Missing[ModelT: Model]:
    """One scrape with no rows matching its key."""

    scrape: _Member[ModelT]


@dataclass(slots=True)
class Matched[ModelT: Model]:
    """One scrape and one row with the same key."""

    scrape: _Member[ModelT]
    row: ModelT


@dataclass(slots=True)
class _MatchGroup[ModelT: Model]:
    """Scrapes competing for the same rows, and every reading of those rows that matches one of them.

    Attributes:
        scrapes: The members in the group.
        readings: The rows' readings in the order they were read; a row read once per row of a joined table appears once per matching reading.
    """

    scrapes: list[_Member[ModelT]] = field(default_factory=list)
    readings: list[ModelT] = field(default_factory=list)

    @property
    def rows(self) -> list[ModelT]:
        """The distinct rows of the group, each as its first matching reading, in the order they were read."""
        rows: dict[Any, ModelT] = {}
        for row in self.readings:
            rows.setdefault(row.pk, row)
        return list(rows.values())

    def resolve(self, resolution: Resolution[ModelT]) -> None:
        """Set the resolution of every scrape in this group."""
        for scrape in self.scrapes:
            scrape.resolution = resolution


@dataclass(slots=True)
class _Assignment:
    """Result of an assignment operation.

    Attributes:
        unassigned: Ambiguous groups that the operation was not able to assign.
        assigned: PKs of rows that were assigned during the operation.
    """

    unassigned: list[_MatchGroup]
    assigned: set[Any]


class _Filter:
    """Filter a member's candidates on more terms, then apply outcomes.

    Attributes:
        terms: The terms the candidates are filtered on.
        missing: What happens when the filter leaves no candidates.
        ambiguous: What happens when more than one candidate remains.
    """

    __slots__ = ("terms", "missing", "ambiguous")

    def __init__(
        self,
        *terms: str | bool,
        missing: Next | Create | Fail = Fail(),
        ambiguous: Next | Create | Fail | First | Narrow = Fail(),
    ) -> None:
        """Declare a filter.

        Args:
            *terms: The terms to filter the candidates on.
            missing: The outcome when no candidate satisfies the terms.
            ambiguous: The outcome when several still do.
        """
        self.terms: Final[tuple[Comparison, ...]] = tuple(
            Comparison.ensure(term) for term in terms
        )
        self.missing: Final[Next | Create | Fail] = missing
        self.ambiguous: Final[Next | Create | Fail | First | Narrow] = (
            ambiguous
        )

    def bind(
        self,
        merger: type[Merger],
    ) -> list[Exception]:
        """Bind this outcome, and everything it chains to.

        Args:
            merger: The merger to bind to.

        Returns:
            Any validation errors
        """
        errors: list[Exception] = []

        for term in self.terms:
            errors.extend(term.bind(merger))

        if isinstance(self.ambiguous, Narrow):
            errors.extend(self.ambiguous.bind(merger))

        return errors

    def evaluate_scrape(self, state: MergerState.Lookup) -> tuple[Any, ...]:
        """The values a scrape is grouped by: its relation params' primary keys, then its scraped value for each term.

        Args:
            state: The scrape's merger state.

        Returns:
            A tuple equal to `evaluate_row` of every row the scrape matches.
        """
        return (
            *(
                state.relation_params[name].pk
                for name in sorted(state.relation_params)
            ),
            *(t.scraped_value(state) for t in self.terms),
        )

    def evaluate_row[ModelT: Model](
        self, row: ModelT, relation_names: Iterable[str]
    ) -> tuple[Any, ...]:
        """The values a stored row is grouped by: its relations' primary keys, then its stored value for each term.

        Args:
            row: A row read from the pool.
            relation_names: The names of the relations scrapes are bound to by their relation params.

        Returns:
            A tuple equal to `evaluate_scrape` of every scrape the row matches.
        """
        relation_attnames = [
            cast(
                "Field",
                row._meta.get_field(name),
            ).attname
            for name in sorted(relation_names)
        ]
        return (
            *(getattr(row, attname) for attname in relation_attnames),
            *(term.stored_value(row) for term in self.terms),
        )

    def __repr__(self) -> str:
        """The filter's terms, and its narrowing if it has one."""
        narrow = (
            f", ambiguous={self.ambiguous!r}"
            if isinstance(self.ambiguous, Narrow)
            else ""
        )
        return f"{type(self).__name__}({' and '.join(repr(t) for t in self.terms)}{narrow})"

    def _resolve[ModelT: Model](
        self,
        members: Iterable[_Member[ModelT]],
        readings: Iterable[ModelT],
        unavailable: set[Any],
        outer: tuple[_Filter, ...],
    ) -> _Assignment:
        """Resolve the members this filter matches unambiguously or misses, and apply its outcomes to the rest.

        Args:
            members: The members to assign.
            readings: Readings of the rows they may match.
            unavailable: Primary keys of rows already assigned, which are skipped.
            outer: The filters this one narrows, outermost first, whose values the members and readings must still share.

        Returns:
            The groups left for the caller to resolve, and the rows assigned.
        """
        filters = (*outer, self)
        match_pool = _MatchPool(members, readings, filters, unavailable)

        match self.missing:
            case Fail():
                resolution = self.missing.create(f"Row missing for {self!r}")
            case Create():
                resolution = Create()
            case Next():
                resolution = Next()

        assigned: set[Any] = set()

        for missing in match_pool.missing:
            missing.scrape.resolution = resolution

        for match in match_pool.matched:
            match.scrape.resolution = Update(match.row)
            assigned.add(match.row.pk)

        unassigned: list[_MatchGroup] = []
        for ambiguous in match_pool.ambiguous:
            match self.ambiguous:
                case First():
                    if len(ambiguous.scrapes) > 1:
                        logger.error(
                            "%d scrapes attempting to take first of %d rows with %r",
                            len(ambiguous.scrapes),
                            len(ambiguous.rows),
                            self,
                        )
                        unassigned.append(ambiguous)
                    else:
                        ambiguous.resolve(Update(ambiguous.rows[0]))
                        assigned.add(ambiguous.rows[0].pk)
                case Fail():
                    unassigned.append(ambiguous)
                case Create():
                    ambiguous.resolve(Create())
                case Next():
                    ambiguous.resolve(Next())
                case Narrow():
                    narrowed = self.ambiguous._resolve(
                        ambiguous.scrapes,
                        ambiguous.readings,
                        unavailable,
                        filters,
                    )
                    assigned.update(narrowed.assigned)
                    unassigned.extend(narrowed.unassigned)

        return _Assignment(unassigned, assigned)


class Narrow(_Filter):
    """A `Narrow` separates scraped items sharing a key as well as stored rows sharing one."""

    __slots__ = ()


class Key(_Filter):
    """A match tier: the terms that find a member's candidate rows, and what to do when it finds none, several, or shares them.

    Attributes:
        duplicate: What happens when another member has equal values for every term of the tier.
        ordering: The names of fields to order candidates by, each with an optional leading `-` for descending.
    """

    __slots__ = (
        "duplicate",
        "ordering",
    )

    def __init__(
        self,
        *terms: str | bool,
        missing: Next | Create | Fail = Next(),
        ambiguous: Next | Create | Fail | First | Narrow = Fail(),
        duplicate: Next | Fail = Fail(),
        ordering: Ordering = (),
    ) -> None:
        """Declare a tier.

        Args:
            *terms: The terms the stored rows must equal the scrape on.
            missing: What to do when a scrape matches no rows.
            ambiguous: What to do when one or more scrapes and any number of rows are identical before narrowing.
            duplicate: What to do with scrapes that are identical after the base filter and every narrowing in this key have been applied.
            ordering: The names of fields to order candidates by, each with an optional leading `-` for descending. A `pk` ordering will be appended if not present in order to break ties.
        """
        super().__init__(*terms, missing=missing, ambiguous=ambiguous)
        if "pk" not in ordering and "-pk" not in ordering:
            ordering = (*ordering, "pk")
        self.duplicate: Final[Next | Fail] = duplicate
        self.ordering: Final[Ordering] = ordering

    @override
    def bind(self, merger: type[Merger]) -> list[Exception]:
        """Bind a tier.

        Args:
            merger: The merger to bind to.

        Returns:
            Any validation errors
        """
        errors: list[Exception] = super().bind(merger)
        fields = {f.name: f for f in merger.config.model._meta.concrete_fields}

        for item in self.ordering:
            name = item.removeprefix("-")
            if name == "pk":
                continue
            if (field := fields.get(name)) is None:
                errors.append(
                    ValueError(
                        f"cannot order by {item!r}: an ordering is a concrete field of {merger.config.model.__name__} or pk, optionally prefixed with '-'"
                    )
                )
            elif field.is_relation:
                errors.append(
                    ValueError(
                        f"{name!r} is a relation, which the database orders by the related model's ordering"
                    )
                )

        return errors

    def chain_terms(self) -> Generator[Comparison]:
        """The terms of every `Narrow` the tier's `ambiguous` outcome chains through, in order."""
        outcome = self.ambiguous
        while isinstance(outcome, Narrow):
            yield from outcome.terms
            outcome = outcome.ambiguous

    def where[ModelT: Model](self, members: Iterable[_Member[ModelT]]) -> Q:
        """A filter satisfied by every stored row the tier can match for `members`.

        Built from the members' relation params and the terms comparing a stored field directly; the other terms are left to matching in memory, so rows that satisfy it may still not match.

        Args:
            members: The members the tier assigns.

        Returns:
            One alternative for each distinct set of values among the members.
        """
        alternatives: dict[tuple[Any, ...], Q] = {}
        for member in members:
            state = member.state
            values = [
                (term.field.name, term.scraped_value(state))
                for term in self.terms
                if term.field is not None
            ]
            key = (
                *(
                    (name, row.pk)
                    for name, row in sorted(state.relation_params.items())
                ),
                *values,
            )
            if key in alternatives:
                continue
            alternatives[key] = Q(**state.relation_params) & reduce(
                operator.and_,
                (
                    Q(**{f"{name}__isnull": True})
                    if value is None
                    else Q(**{name: value})
                    for name, value in values
                ),
                Q(),
            )
        return reduce(operator.or_, alternatives.values())

    def assign[ModelT: Model](
        self,
        members: Iterable[_Member[ModelT]],
        rows: Iterable[ModelT],
        unavailable: set[Any],
    ) -> _Assignment:
        """Assign members to rows by this tier, applying its `duplicate` outcome to the groups its filters leave ambiguous.

        Args:
            members: The members to assign.
            rows: The rows they may match, as read from the pool.
            unavailable: Primary keys of rows already assigned, which are skipped.

        Returns:
            The groups passed on to the next tier, and the rows assigned.
        """
        assignment = self._resolve(members, rows, unavailable, ())
        unassigned: list[_MatchGroup] = []

        for duplicate in assignment.unassigned:
            match self.duplicate:
                case Fail():
                    fail = self.duplicate.create(
                        f"{len(duplicate.scrapes)} scrapes match {len(duplicate.rows)} rows with {self!r}"
                    )
                    duplicate.resolve(fail)
                    logger.error(fail.text)
                    assignment.assigned.update(
                        {row.pk for row in duplicate.rows}
                    )
                case Next():
                    duplicate.resolve(Next())
                    unassigned.append(duplicate)

        return _Assignment(unassigned, assignment.assigned)


class Match:
    """An ordered list of tiers that picks the stored row a merger merges into.

    Attributes:
        tiers: The tiers, in priority order.
        columns: The stored fields the tiers compare or order by. Set by `bind`.
        attributes: The merger attributes the tiers compare by shorthand. Set by `bind`.
    """

    __slots__ = ("tiers", "columns", "attributes")

    columns: frozenset[str]
    attributes: frozenset[str]

    def __init__(self, *tiers: Key) -> None:
        """Declare a match. Nothing is checked until `bind`.

        Args:
            *tiers: The tiers, in priority order.
        """
        self.tiers: Final[tuple[Key, ...]] = tiers

    def bind(self, merger: type[Merger]) -> list[Exception]:
        """Check the declaration against a merger and produce what the matcher consumes.

        Args:
            merger: The merger class the match is declared on.

        Returns:
            Any validation errors
        """
        errors: list[Exception] = []

        for key in self.tiers:
            errors.extend(key.bind(merger))

        if not errors:
            self.attributes = frozenset(
                term.attribute
                for tier in self.tiers
                for term in (*tier.terms, *tier.chain_terms())
                if isinstance(term, ShorthandComparison)
            )
            self.columns = frozenset(
                name
                for tier in self.tiers
                for name in (
                    *(
                        f
                        for term in (*tier.terms, *tier.chain_terms())
                        for f in term.stored._db_fields
                    ),
                    *(
                        item.removeprefix("-")
                        for item in tier.ordering
                        if item.removeprefix("-") != "pk"
                    ),
                )
            )

        return errors

    def check_pool(self, pool: Pool) -> list[Exception]:
        """Check the match against the pool its rows are read from.

        A keyed pool queries each tier by the terms comparing a stored column
        directly, so a tier without one would read the pool whole. A pool read
        whole has no such need.

        Args:
            pool: The pool the merger's rows are read from.

        Returns:
            One error per tier that cannot be queried in `pool`.
        """
        if not isinstance(pool, Relatives):
            return []
        return [
            ValueError(
                "A keyed pool needs a term comparing a stored field directly, or it would read every row"
            )
            for tier in self.tiers
            if all(term.field is None for term in tier.terms)
        ]

    def assign[ModelT: Model](
        self, members: Collection[_Member[ModelT]], reader: PoolReader[ModelT]
    ) -> None:
        """Resolve every member, tier by tier.

        Args:
            members: The members to resolve.
            reader: The reader of the pool the members' rows are in.
        """
        unavailable: set[Any] = set()
        duplicates: list[_MatchGroup] = []

        for tier in self.tiers:
            if not members:
                break
            rows = reader.rows(partial(tier.where, members), tier.ordering)
            assignment = tier.assign(members, rows, unavailable)
            duplicates = assignment.unassigned
            unavailable.update(assignment.assigned)
            members = [m for m in members if isinstance(m.resolution, Next)]

        last = self.tiers[-1]

        for duplicate in duplicates:
            if len(duplicate.rows) == 0:
                duplicate.resolve(last.missing)
                continue

            msg = f"Unable to disambiguate {len(duplicate.scrapes)} scrapes matching {len(duplicate.rows)} rows"

            match last.ambiguous:
                case Create() | First():
                    duplicate.resolve(Create())
                case Fail():
                    fail = last.ambiguous.create(msg)
                    duplicate.resolve(fail)
                    logger.error(fail.text)
                case Narrow() | Next():
                    duplicate.resolve(Fail(msg))
                    logger.error(msg)

        members = [m for m in members if isinstance(m.resolution, Next)]

        for member in members:
            member.resolution = Create()


class _MatchPool[ModelT: Model]:
    """Members grouped with the rows they compete for, and sorted by how each group resolves."""

    def __init__(
        self,
        scrapes: Iterable[_Member[ModelT]],
        readings: Iterable[ModelT],
        filters: Sequence[_Filter],
        unavailable: set[Any],
    ) -> None:
        """Match members to readings with equal values for every filter, and group the members competing for a row.

        A pool may read a row once per row of a joined table, each time with different annotations, so one row can carry several sets of values. A member is a candidate only for the readings with its own values, but members whose candidates share a row compete for it and are grouped together.

        Args:
            scrapes: The members to group.
            readings: Readings of the rows they may match.
            filters: The filters whose values members and readings must share.
            unavailable: Primary keys of rows already assigned, which are skipped.
        """
        names = next(m.state for m in scrapes).relation_params.keys()
        claims: dict[tuple[Any, ...], list[_Member[ModelT]]] = {}
        for member in scrapes:
            claims.setdefault(
                tuple(
                    v for f in filters for v in f.evaluate_scrape(member.state)
                ),
                [],
            ).append(member)

        claimed = [
            (values, row)
            for row in readings
            if row.pk not in unavailable
            and (
                values := tuple(
                    v for f in filters for v in f.evaluate_row(row, names)
                )
            )
            in claims
        ]

        # Union-find over the claimed sets of values, linking the sets read from one row.
        parents: dict[tuple[Any, ...], tuple[Any, ...]] = {}

        def root(values: tuple[Any, ...]) -> tuple[Any, ...]:
            while (parent := parents.setdefault(values, values)) != values:
                values = parent
            return values

        first_claim: dict[Any, tuple[Any, ...]] = {}
        for values, row in claimed:
            parents[root(values)] = root(
                first_claim.setdefault(row.pk, values)
            )

        groups: dict[tuple[Any, ...], _MatchGroup[ModelT]] = {}
        for values, members in claims.items():
            groups.setdefault(root(values), _MatchGroup()).scrapes.extend(
                members
            )
        for values, row in claimed:
            groups[root(values)].readings.append(row)

        self.groups: Final[list[_MatchGroup[ModelT]]] = list(groups.values())

    @cached_property
    def missing(self) -> Sequence[Missing[ModelT]]:
        """Iterator of mergers which did not match any row."""
        return [
            Missing(g.scrapes[0])
            for g in self.groups
            if len(g.scrapes) == 1 and len(g.rows) == 0
        ]

    @cached_property
    def matched(self) -> Sequence[Matched[ModelT]]:
        """Iterator of unambiguously matched mergers along with their claimed rows."""
        return [
            Matched(g.scrapes[0], g.rows[0])
            for g in self.groups
            if len(g.scrapes) == 1 and len(g.rows) == 1
        ]

    @cached_property
    def ambiguous(self) -> Sequence[_MatchGroup[ModelT]]:
        """Groups of several members, or of one member matching several rows."""
        return [
            g
            for g in self.groups
            if (len(g.scrapes) == 1 and len(g.rows) > 1) or len(g.scrapes) > 1
        ]


type Resolution[M: Model] = Update[M] | Create | Fail | Next
"""How a member's lookup ended: the row it merges into, a new row, or a failure."""


@dataclass(slots=True)
class _Member[M: Model]:
    """A merger in a group and how its lookup is going.

    Attributes:
        state: The merger's state, which its scrape and params are read from.
        resolution: How the member's lookup ended, or `Next` while it is still looking.
    """

    state: MergerState.Lookup[Any, Any, M]
    resolution: Resolution[M] = field(default_factory=Next)


class MatchGroup[M: Model]:
    """Assigns the stored rows of a pool to the mergers of a sibling group, tier by tier.

    Every merger of the group has to be joined before any asks for its verdict: the first verdict assigns every joined merger, so that a tier is a priority across the group and the result does not depend on the order the mergers were created in. Rows created while the group merges are not seen.
    """

    __slots__ = ("merger", "reader", "_members", "_assigned")

    def __init__(
        self,
        merger: type[Merger[Any, Any, M]],
        pool: Pool,
        *,
        relation: QuerySet[M] | None,
        params: Any,
    ) -> None:
        """Start a group.

        Args:
            merger: The class of the group's mergers.
            pool: The pool the merger's rows are read from.
            relation: What the parent holds in the group's relation, if the group is a relation of another merger.
            params: The params the group's mergers were created with.
        """
        self.merger: type[Merger[Any, Any, M]] = merger
        self.reader: PoolReader[M] = pool.reader(
            merger,
            relation=relation,
            params=params,
            ordering=merger.match.tiers[0].ordering,
        )
        self._members: dict[int, _Member[M]] = {}
        self._assigned: bool = False

    def join(
        self, merger: Merger[Any, Any, M], state: MergerState.Lookup
    ) -> None:
        """Make a merger a member of the group.

        Args:
            merger: A merger of the group's class with its values computed. Mergers that fail validation or are not looking for their row are not members.
            state: The merger's state.
        """
        self._members[id(merger)] = _Member(state)

    def verdict(
        self, merger: Merger[Any, Any, M]
    ) -> (
        MergerState.Create[Any, Any, M]
        | MergerState.Update[Any, Any, M]
        | MergerState.Failed[Any, Any, M]
    ):
        """Say what a member's lookup comes to.

        The first call assigns every joined member.

        Args:
            merger: A member of the group.

        Returns:
            The state the merger moves to: creating a row, updating the row it was assigned, or failed.
        """
        if not self._assigned:
            self.merger.match.assign(self._members.values(), self.reader)
            self._assigned = True
        match self._members[id(merger)].resolution:
            case Update(instance):
                return self._members[id(merger)].state.update(instance)
            case Fail(text):
                return self._members[id(merger)].state.failed(
                    text,
                    MergeResult.failed(self.merger.config.model.__name__),
                )
            case Create():
                return self._members[id(merger)].state.create()
            case Next():
                raise ValueError(
                    "Merger found in `Next` state after `assign` call."
                )
