"""Declarations of how a merger picks the stored row it merges into, and the checks that bind them to a merger."""

from __future__ import annotations

import logging
import operator
import typing
from collections import Counter, defaultdict
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from functools import reduce
from typing import Any, Final, cast

from django.core.exceptions import ValidationError
from django.db.models import Field, Model, Q, QuerySet
from typing_extensions import Sentinel

from cl.corpus_importer.state.utils import MergeResult

from . import state as MergerState
from .parameters import Create, Update
from .pool import Ordering, Pool, PoolReader
from .specifications import (
    Comparison,
)

if typing.TYPE_CHECKING:
    from .base import Merger

logger = logging.getLogger(__name__)

Next = Sentinel("Next")
"""Fall through to the next tier. After the last tier, a merger that matched nothing creates and one that is a duplicate is judged by its candidates."""

Fail = Sentinel("Fail")
"""Fail the merger, or as a `duplicate` outcome every merger sharing the key."""

First = Sentinel("First")
"""Take the first candidate in a tier's given order."""


class Narrow:
    """Filter an ambiguous member's candidates on more terms, then apply outcomes of its own.

    A `Narrow` separates scraped items sharing a key as well as stored rows sharing one.

    Attributes:
        terms: The terms the candidates are filtered on.
        missing: What happens when the filter leaves no candidates.
        ambiguous: What happens when more than one candidate remains.
    """

    __slots__ = ("terms", "missing", "ambiguous")

    def __init__(
        self,
        *terms: str | bool,
        missing: Next | Create | Fail = Fail,
        ambiguous: Next | Create | Fail | First | Narrow = Fail,
    ) -> None:
        """Declare a narrowing.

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


class Key:
    """A match tier: the terms that find a member's candidate rows, and what to do when it finds none, several, or shares them.

    Attributes:
        terms: The terms the stored rows must equal the member on.
        missing: What happens when no available row matches.
        ambiguous: What happens when the match is not one member to one row.
        duplicate: What happens when another member has equal values for every term of the tier.
        ordering: The names of fields to order candidates by, each with an optional leading `-` for descending.
    """

    __slots__ = (
        "terms",
        "missing",
        "ambiguous",
        "duplicate",
        "ordering",
    )

    def __init__(
        self,
        *terms: str | bool,
        missing: Next | Create | Fail = Next,
        ambiguous: Next | Create | Fail | First | Narrow = Fail,
        duplicate: Next | Fail = Fail,
        ordering: Ordering = (),
    ) -> None:
        """Declare a tier.

        Args:
            *terms: The terms the stored rows must equal the member on.
            missing: The outcome when no available row matches.
            ambiguous: The outcome when several rows match, or when members that are not duplicates share a candidate.
            duplicate: The outcome for members that nothing in the tier can tell apart.
            ordering: The names of fields to order candidates by, each with an optional leading `-` for descending. A `pk` ordering will be appended if not present in order to break ties.
        """
        if "pk" not in ordering and "-pk" not in ordering:
            ordering = (*ordering, "pk")
        self.terms: Final[tuple[Comparison, ...]] = tuple(
            Comparison.ensure(term) for term in terms
        )
        self.missing: Final[Next | Create | Fail] = missing
        self.ambiguous: Final[Next | Create | Fail | First | Narrow] = (
            ambiguous
        )
        self.duplicate: Final[Next | Fail] = duplicate
        self.ordering: Final[Ordering] = ordering

    def bind(self, merger: type[Merger]) -> list[Exception]:
        """Bind a tier.

        Args:
            merger: The merger to bind to.
            tier_index: The tier's position in the match, counted from 1.
            key: The tier as declared.

        Returns:
            Any validation errors
        """
        errors: list[Exception] = []
        fields = {f.name: f for f in merger.config.model._meta.concrete_fields}
        for term in self.terms:
            errors.extend(term.bind(merger))

        if isinstance(self.ambiguous, Narrow):
            errors.extend(self.ambiguous.bind(merger))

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


class Match:
    """An ordered list of tiers that picks the stored row a merger merges into.

    Attributes:
        tiers: The tiers, in priority order.
    """

    __slots__ = ("tiers", "columns")

    tiers: tuple[Key, ...]
    columns: frozenset[str]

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
        if not pool.keyed:
            return []
        return [
            ValueError(
                "A keyed pool needs a term comparing a stored field directly, or it would read every row"
            )
            for tier in self.tiers
            if all(term.field is None for term in tier.terms)
        ]


class _Rejected(Exception):
    """A scraped value that the stored field it is compared with cannot hold; its message says which."""


@dataclass(slots=True)
class _Failure:
    """How a member's lookup ended in failure.

    Attributes:
        text: The reason, as given to the failed state and the log.
    """

    text: Final[str]


type Resolution[M: Model] = Update[M] | Create | _Failure
"""How a member's lookup ended: the row it merges into, a new row, or a failure."""


@dataclass(slots=True)
class _TierKey:
    """What a member is told apart by in one tier.

    Attributes:
        relations: The primary keys of the member's relation params, in sorted param-name order.
        values: The scraped values of the tier's key terms.
        chain: The scraped values of the terms of every `Narrow` the tier chains through.
    """

    relations: Final[tuple[Any, ...]]
    values: Final[tuple[Any, ...]]
    chain: Final[tuple[Any, ...]]

    @property
    def key(self) -> tuple[Any, ...]:
        """The values stored rows must equal to be the member's candidates."""
        return (*self.relations, *self.values)

    @property
    def duplicate(self) -> tuple[Any, ...]:
        """The values that members share when nothing in the tier can tell them apart."""
        return (*self.key, *self.chain)


@dataclass(slots=True)
class _Member[M: Model]:
    """A merger in a group and how its lookup is going.

    Attributes:
        merger: The merger.
        state: The merger's state, which its scrape and params are read from.
        keys: The member's `_TierKey` for each tier. Empty until the group is assigned.
        resolution: How the member's lookup ended, or `None` while it is still looking.
    """

    merger: Merger[Any, Any, M]
    state: MergerState.Lookup[Any, Any, M]
    keys: tuple[_TierKey, ...] = ()
    resolution: Resolution[M] | None = None


@dataclass(slots=True)
class _Entry[M: Model]:
    """A member's progress through one tier.

    Attributes:
        member: The member.
        key: The member's key in the tier.
        candidates: The available rows still matching the member, in the order the pool handed them out. A pool that reads one row for each join may list a primary key more than once.
        last: The candidates before the last filter that emptied them, or the current ones while there are some.
        depth: How many terms of the tier's `Narrow` chain have filtered the candidates.
        outcome: What the tier decided for the member so far.
    """

    member: _Member[M]
    key: _TierKey
    candidates: list[M]
    last: list[M]
    depth: int = 0
    outcome: Resolution[M] | Next | None = None

    @property
    def shown_key(self) -> tuple[Any, ...]:
        """The values the member has been told apart by so far, as a failure reports them."""
        return (*self.key.key, *self.key.chain[: self.depth])

    @property
    def pks(self) -> list[Any]:
        """The primary keys of the candidates, each once, in order."""
        return list(dict.fromkeys(row.pk for row in self.candidates))

    def narrow(self, terms: Sequence[Comparison]) -> None:
        """Keep the candidates equal to the member on the next terms of its `Narrow` chain.

        Args:
            terms: The terms of the `Narrow` being applied, which must be the ones following those already applied.
        """
        values = self.key.chain[self.depth : self.depth + len(terms)]
        self.depth += len(terms)
        self.candidates = [
            row
            for row in self.candidates
            if all(
                term.stored_value(row) == value
                for term, value in zip(terms, values, strict=True)
            )
        ]
        if self.candidates:
            self.last = self.candidates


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
        self._members[id(merger)] = _Member(merger, state)

    def verdict(
        self, merger: Merger[Any, Any, M], state: MergerState.Lookup
    ) -> (
        MergerState.Create[Any, Any, M]
        | MergerState.Update[Any, Any, M]
        | MergerState.Failed[Any, Any, M]
    ):
        """Say what a member's lookup comes to.

        The first call assigns every joined member.

        Args:
            merger: A member of the group.
            state: The merger's state.

        Returns:
            The state the merger moves to: creating a row, updating the row it was assigned, or failed.
        """
        self.assign()
        resolution = self._members[id(merger)].resolution
        if isinstance(resolution, Update):
            return state.update(resolution.instance)
        if isinstance(resolution, _Failure):
            return state.failed(
                resolution.text,
                MergeResult.failed(self.merger.config.model.__name__),
            )
        return state.create()

    def assign(self) -> None:
        """Assign every member, tier by tier."""
        if self._assigned:
            return
        self._assigned = True
        if not self._members:
            return
        relation_names = sorted(
            next(iter(self._members.values())).state.relation_params
        )
        relation_attnames = [
            cast(Field, self.merger.config.model._meta.get_field(name)).attname
            for name in relation_names
        ]
        live = [
            m
            for m in self._members.values()
            if self._evaluate(m, relation_names)
        ]
        unavailable: set[Any] = set()

        for position, tier in enumerate(self.merger.match.tiers):
            looking = [m for m in live if m.resolution is None]
            if not looking:
                continue

            alternatives: dict[tuple[Any, ...], Q] = {}
            for member in looking:
                key = member.keys[position]
                if key.key in alternatives:
                    continue
                terms = [
                    Q(**{f"{term.field.name}__isnull": True})
                    if value is None
                    else Q(**{term.field.name: value})
                    for term, value in zip(tier.terms, key.values, strict=True)
                    if term.field is not None
                ]
                alternatives[key.key] = Q(
                    **member.state.relation_params
                ) & reduce(operator.and_, terms, Q())

            rows = self.reader.rows(
                reduce(operator.or_, alternatives.values()), tier.ordering
            )
            index: dict[tuple[Any, ...], list[M]] = defaultdict(list)
            for row in rows:
                if row.pk not in unavailable:
                    row_key = (
                        *(
                            getattr(row, attname)
                            for attname in relation_attnames
                        ),
                        *(term.stored_value(row) for term in tier.terms),
                    )
                    index[row_key].append(row)

            entries = []
            for member in looking:
                key = member.keys[position]
                candidates = index.get(key.key, [])
                entries.append(_Entry(member, key, candidates, candidates))
            # A member that an earlier tier assigned still shares its key.
            sharing = Counter(m.keys[position].duplicate for m in live)
            # On a last tier that lets duplicates through, they are judged by their
            # candidates like any other member.
            if (
                position == len(self.merger.match.tiers) - 1
                and tier.duplicate is Next
            ):
                stage = tier
                sub_entries = entries

                while sub_entries:
                    holders: dict[Any, list[_Entry[M]]] = defaultdict(list)
                    for entry in sub_entries:
                        for pk in entry.pks:
                            holders[pk].append(entry)

                    narrowing: list[_Entry[M]] = []
                    for entry in sub_entries:
                        if not entry.pks:
                            if stage.missing is Fail:
                                err = f"{self.merger.__name__}: No matches (key {entry.shown_key})"
                                entry.outcome = _Failure(err)
                                logger.error("%s", err)
                                continue
                            entry.outcome = stage.missing
                        elif (
                            len(entry.pks) == 1
                            and len(holders[entry.pks[0]]) == 1
                        ):
                            entry.outcome = Update(entry.candidates[0])
                        else:
                            if isinstance(stage.ambiguous, Narrow):
                                narrowing.append(entry)
                            elif stage.ambiguous is First:
                                entry.outcome = Update(entry.candidates[0])
                            elif stage.ambiguous is Fail:
                                rivals = {
                                    id(h)
                                    for pk in entry.pks
                                    for h in holders[pk]
                                }
                                err = f"{self.merger.__name__}: {len(entry.pks)} rows for {len(rivals)} scraped items (key {entry.shown_key})"
                                entry.outcome = _Failure(err)
                                logger.error("%s", err)
                            else:
                                entry.outcome = stage.ambiguous

                    if not isinstance(narrow := stage.ambiguous, Narrow):
                        break
                    for entry in narrowing:
                        entry.narrow(narrow.terms)
                    stage = narrow
                    sub_entries = narrowing
            else:
                stage = tier
                sub_entries = [
                    entry
                    for entry in entries
                    if sharing[entry.key.duplicate] <= 1
                ]
                bystanders = [
                    entry
                    for entry in entries
                    if sharing[entry.key.duplicate] > 1
                ]

                while sub_entries:
                    holders: dict[Any, list[_Entry[M]]] = defaultdict(list)
                    for entry in (*sub_entries, *bystanders):
                        for pk in entry.pks:
                            holders[pk].append(entry)

                    narrowing: list[_Entry[M]] = []
                    for entry in sub_entries:
                        if not entry.pks:
                            if stage.missing is Fail:
                                err = f"{self.merger.__name__}: No matches (key {entry.shown_key})"
                                entry.outcome = _Failure(err)
                                logger.error("%s", err)
                                continue
                            entry.outcome = stage.missing
                        elif (
                            len(entry.pks) == 1
                            and len(holders[entry.pks[0]]) == 1
                        ):
                            entry.outcome = Update(entry.candidates[0])
                        else:
                            if isinstance(stage.ambiguous, Narrow):
                                narrowing.append(entry)
                            elif stage.ambiguous is First:
                                entry.outcome = Update(entry.candidates[0])
                            elif stage.ambiguous is Fail:
                                rivals = {
                                    id(h)
                                    for pk in entry.pks
                                    for h in holders[pk]
                                }
                                err = f"{self.merger.__name__}: {len(entry.pks)} rows for {len(rivals)} scraped items (key {entry.shown_key})"
                                entry.outcome = _Failure(err)
                                logger.error("%s", err)
                            else:
                                entry.outcome = stage.ambiguous

                    if not isinstance(narrow := stage.ambiguous, Narrow):
                        break
                    for entry in (*narrowing, *bystanders):
                        entry.narrow(narrow.terms)
                    stage = narrow
                    sub_entries = narrowing

                sets: dict[tuple[Any, ...], list[_Entry[M]]] = defaultdict(
                    list
                )
                for entry in bystanders:
                    sets[entry.key.duplicate].append(entry)

                for shared, group in sets.items():
                    if tier.duplicate is Fail:
                        for sub_entry in group:
                            sub_entry.outcome = _Failure(
                                f"{self.merger.__name__}: {sharing[shared]} scraped items share a key (key {sub_entry.shown_key})"
                            )
                        logger.error("%s", group[0].outcome)
                    else:
                        for sub_entry in group:
                            # pyrefly:ignore[bad-assignment]
                            sub_entry.outcome = tier.duplicate

            claims: dict[Any, list[_Entry[M]]] = defaultdict(list)
            for entry in entries:
                if isinstance(entry.outcome, Update):
                    claims[entry.outcome.instance.pk].append(entry)

            for group in claims.values():
                if len(group) > 1:
                    if tier.duplicate is Fail:
                        for sub_entry in group:
                            sub_entry.outcome = _Failure(
                                f"{self.merger.__name__}: {len(group)} scraped items share a key (key {sub_entry.shown_key})"
                            )
                        logger.error("%s", group[0].outcome)
                    else:
                        for sub_entry in group:
                            # pyrefly:ignore[bad-assignment]
                            sub_entry.outcome = tier.duplicate

            for entry in entries:
                outcome = entry.outcome
                if isinstance(outcome, Update):
                    unavailable.add(outcome.instance.pk)
                elif isinstance(outcome, _Failure):
                    unavailable.update(row.pk for row in entry.last)
                if outcome is not None and outcome is not Next:
                    entry.member.resolution = outcome

        for member in live:
            if member.resolution is None:
                member.resolution = Create

    def _evaluate(self, member: _Member[M], relation_names: list[str]) -> bool:
        """Compute a member's key in every tier, failing the member if a stored field rejects one of its values.

        Returns:
            Whether the member can be matched.
        """
        try:
            member.keys = tuple(
                _TierKey(
                    tuple(
                        member.state.relation_params[name].pk
                        for name in relation_names
                    ),
                    tuple(self._scraped(member, t) for t in tier.terms),
                    tuple(
                        self._scraped(member, t) for t in tier.chain_terms()
                    ),
                )
                for tier in self.merger.match.tiers
            )
        except _Rejected as rejected:
            text = f"{self.merger.__name__}: {rejected} (tier {1}, key ())"
            logger.error("%s", text)
            member.resolution = _Failure(text)
            return False
        return True

    def _scraped(self, member: _Member[M], term: Comparison) -> Any:
        """A member's scraped value for a term.

        Raises:
            _Rejected: If the term's stored field cannot hold the value.
        """
        try:
            return term.scraped_value(member.merger, member.state)
        except ValidationError:
            raise _Rejected(
                f"{cast(Field, term.field).name} cannot hold scraped value {term.scraped_raw(member.merger, member.state)!r}"
            ) from None
