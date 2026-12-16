import logging
import operator
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import permutations
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast, override

from django.db import connection, transaction
from django.db.models import F, Model, Q, QuerySet
from django.db.models.signals import post_delete, post_init
from django.test.utils import CaptureQueriesContext
from juriscraper.state.docket import Document as ScrapeDocument

from cl.corpus_importer.state.common.docket import (
    DocketEntryRelation,
    PartyRelation,
)
from cl.corpus_importer.state.common.party import PartyMerger
from cl.corpus_importer.state.merger import (
    Constant,
    Create,
    Fn,
    Lookup,
    ManyStrategy,
    ManyToManyRelation,
    Merger,
    MergerConfig,
    MergerState,
    OneToManyRelation,
    OneToOneRelation,
    Params,
    RelatedParams,
    Scrape,
    ThroughParameters,
    Update,
)
from cl.corpus_importer.state.merger.match import (
    Fail,
    First,
    Key,
    Match,
    MatchGroup,
    Narrow,
    Next,
)
from cl.corpus_importer.state.merger.pool import (
    Global,
    Pool,
    Relatives,
    Siblings,
)
from cl.corpus_importer.state.merger.specifications import (
    Ancestor,
    Annotation,
    Coalesce,
    Comparison,
    Database,
    ShorthandComparison,
    Source,
    VerboseComparison,
)
from cl.corpus_importer.state.utils import MergeResult
from cl.people_db.factories import (
    PartyFactory,
    PartyTypeFactory,
    PersonFactory,
)
from cl.people_db.models import Party, PartyType, Person
from cl.search.docket_sources import DocketSources
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
)
from cl.search.models import (
    Court,
    Docket,
    DocketEntry,
    OriginatingCourtInformation,
    TrialCourtData,
)
from cl.search.state.florida.models import FloridaDocument
from cl.tests.cases import SimpleTestCase, TestCase

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence


def merger_test[**P, R](
    *, expected_query_count: int | range | None = None
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def decorator(f: Callable[P, R]) -> Callable[P, R]:
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            counts = {"merger": 0, "test": 0}
            merger_sql: list[str] = []
            merge_depth = 0

            original_merge = Merger.merge

            def counting_merge(merger_self: Any) -> Any:
                nonlocal merge_depth
                merge_depth += 1
                try:
                    return original_merge(merger_self)
                finally:
                    merge_depth -= 1

            def count_query(
                execute: Any, sql: Any, params: Any, many: Any, context: Any
            ) -> Any:
                # Skip savepoint bookkeeping from transaction.atomic(); it only
                # appears because tests already run inside a transaction.
                if not sql.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK")):
                    if merge_depth:  # pyrefly:ignore[redundant-condition] See https://github.com/meta/pyrefly/issues/5563
                        counts["merger"] += 1
                        merger_sql.append(sql)
                    else:
                        counts["test"] += 1
                return execute(sql, params, many, context)

            Merger.merge = counting_merge  # type: ignore[method-assign, assignment]

            with connection.execute_wrapper(count_query):
                output = f(*args, **kwargs)

            if expected_query_count is not None:
                if isinstance(args[0], TestCase):
                    # It's okay if the query count is below the expect amount, but we still assert it isn't to force
                    # the expectation to be updated whenever performance is improved.
                    if isinstance(expected_query_count, int):
                        args[0].assertEqual(
                            counts["merger"],
                            expected_query_count,
                            "Merger query count should be equal to expectation.",
                        )
                    elif isinstance(expected_query_count, range):
                        args[0].assertIn(
                            counts["merger"],
                            expected_query_count,
                            "Merger query count should be in expected range.",
                        )

            return output

        return wrapper

    return decorator


def merged_docket(result: MergeResult) -> Docket:
    """Fetch the docket a merge created; the merge must have created one."""
    return Docket.objects.get(pk=next(iter(result.creates["Docket"])))


@contextmanager
def table_row(test: TestCase, label: str) -> Iterator[None]:
    """Run one row of a case table as its own subtest, rolling back its database writes when it ends.

    Rows that merge the same docket or count rows of a table would otherwise
    see what an earlier row wrote.

    Args:
        test: The test running the table.
        label: The name the row is reported under.
    """
    with test.subTest(label), transaction.atomic():
        yield
        transaction.set_rollback(True)


DOCKET_SAVE_READS = (
    "case_name",
    "slug",
    "docket_number_raw",
    "docket_number_core",
)
"""The fields saving a docket that has a case name reads."""


class SluggedPersonMerger(Merger[dict[str, str], RelatedParams[None], Person]):
    """A person found by their slug."""

    config: ClassVar[MergerConfig[Person]] = MergerConfig(model=Person)
    match: ClassVar[Match] = Match(Key("slug"))

    name_first: str = Scrape(dict)["first"]
    name_last: str = Scrape(dict)["last"]
    slug: str = Scrape(dict)["slug"]


class NamedPartyMerger(Merger[dict[str, str], RelatedParams[None], Party]):
    """A party found by its name."""

    config: ClassVar[MergerConfig[Party]] = MergerConfig(model=Party)
    match: ClassVar[Match] = Match(Key("name"))

    name: str = Scrape(dict)["name"]


class PartyTypeMerger(
    Merger[dict[str, str], ThroughParameters[None], PartyType]
):
    """The type a party appears under on a docket."""

    config: ClassVar[MergerConfig[PartyType]] = MergerConfig(model=PartyType)

    name: str = Scrape(dict)["type"]


class BaseMergerTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create()
        cls.docket = DocketFactory.create()
        # pyrefly:ignore[bad-assignment]
        cls.docket_number: str = cls.docket.docket_number

    def existing_docket_merger(
        self,
    ) -> type[Merger[dict[str, Any], None, Docket]]:
        """A merger that finds `self.docket` by its primary key and keeps its court, source and docket number.

        Tests subclass it to add the specs they exercise, overriding any of
        its own specs to change the stored docket.
        """
        docket = self.docket

        class ExistingDocketMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            court: Court = Constant(docket.court)
            source: int = Constant(docket.source)
            docket_number: str | None = Constant(docket.docket_number)

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return self.found(
                    state,
                    Docket.objects.filter(pk=docket.pk).only(
                        *self.config.fields
                    )[:2],
                )

        return ExistingDocketMerger

    def parties_merger(
        self, strategy: ManyStrategy = ManyStrategy.REPLACE
    ) -> type[Merger[dict[str, Any], None, Docket]]:
        """A merger of `self.docket` and the parties on it, each typed through `PartyType`."""
        ExistingDocketMerger = self.existing_docket_merger()

        class TestMerger(ExistingDocketMerger):
            parties: list[Party] = ManyToManyRelation(
                NamedPartyMerger,
                Scrape(dict)["parties"],
                PartyTypeMerger,
                strategy=strategy,
            )

        return TestMerger

    @merger_test(expected_query_count=1)
    def test_merger_creates_object(self) -> None:
        """Does a merger whose lookup finds nothing create the object from its specs, calling each mapping once?"""
        start_count = Docket.objects.count()
        map_calls = 0

        def test_mapping(i: dict[str, str], params: Any) -> str:
            nonlocal map_calls
            map_calls += 1
            return "ABCDEFG"

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            court: Court = Constant(self.court)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Fn(test_mapping)(Scrape(dict), Params(Any))

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return state.create()

        r = TestMerger({}, params=None).merge()

        self.assertEqual(
            Docket.objects.count(),
            start_count + 1,
            "Docket should be created when it doesn't exist.",
        )
        self.assertEqual(r.success, True, "Merger should signal success.")
        self.assertEqual(
            r.create, True, "Merger should signal object was created."
        )
        self.assertEqual(
            r.update, False, "Merger should not signal object was updated."
        )
        self.assertEqual(
            ["Docket"], list(r.creates), "Merger should only create a Docket."
        )
        self.assertEqual(
            len(r.creates["Docket"]),
            1,
            "Exactly one Docket should be created.",
        )
        self.assertEqual(map_calls, 1)
        created_docket = Docket.objects.get(pk=r.creates["Docket"].pop())
        self.assertEqual(created_docket.docket_number, "ABCDEFG")
        self.assertEqual(created_docket.court_id, self.court.id)
        self.assertEqual(created_docket.source, DocketSources.SCRAPER)

    @merger_test(expected_query_count=2)
    def test_merger_updates_docket(self) -> None:
        """Does a merger whose lookup finds the docket update it in place from its specs?"""
        tc = self
        new_dn = self.docket_number + "New"
        start_docket_count = Docket.objects.count()

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=DOCKET_SAVE_READS
            )

            court_id: str = Constant(self.court.id)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Constant(new_dn)

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return self.found(
                    state,
                    Docket.objects.filter(pk=tc.docket.pk).only(
                        *self.config.fields
                    )[:2],
                )

        r = TestMerger({}, params=None).merge()

        self.assertEqual(
            Docket.objects.count(),
            start_docket_count,
            "Docket should not be created when it exists.",
        )
        self.assertEqual(r.success, True, "Merger should signal success.")
        self.assertEqual(
            r.create, False, "Merger should not signal object was created."
        )
        self.assertEqual(
            r.update, True, "Merger should signal object was updated."
        )
        self.assertEqual(
            ["Docket"], list(r.updates), "Merger should only update a Docket."
        )
        self.assertEqual(
            len(r.updates["Docket"]),
            1,
            "Exactly one Docket should be updated.",
        )
        updated_pk = r.updates["Docket"].pop()
        self.assertEqual(
            updated_pk, self.docket.pk, "The correct Docket should be updated."
        )
        self.docket.refresh_from_db()
        self.assertEqual(
            self.docket.docket_number,
            new_dn,
            "The correct Docket should be updated.",
        )
        self.assertEqual(
            self.docket.source,
            DocketSources.SCRAPER,
        )
        self.assertEqual(
            self.docket.court_id,
            self.court.id,
        )

    @merger_test(expected_query_count=2)
    def test_related_mergers_1to1(self) -> None:
        class TestRelatedMerger(
            Merger[
                dict[str, str],
                RelatedParams[None],
                OriginatingCourtInformation,
            ]
        ):
            config: ClassVar[MergerConfig[OriginatingCourtInformation]] = (
                MergerConfig(model=OriginatingCourtInformation)
            )

            docket_number: str = Scrape(dict)["sr"]

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            court: Court = Constant(self.court)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Constant(self.docket_number + "New")
            originating_court_information: OriginatingCourtInformation = (
                OneToOneRelation(
                    TestRelatedMerger,
                    Scrape(dict)["mctest"],
                )
            )

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return state.create()

        i = {"mctest": {"sr": "test"}}
        result = TestMerger(i, params=None).merge()

        self.assertIn("OriginatingCourtInformation", result.creates)
        self.assertEqual(len(result.creates["OriginatingCourtInformation"]), 1)
        oci_pk = result.creates["OriginatingCourtInformation"].pop()
        oci = OriginatingCourtInformation.objects.get(pk=oci_pk)
        self.assertEqual(oci.docket_number, i["mctest"]["sr"])
        self.assertEqual(oci.docket.pk, result.creates["Docket"].pop())

    @merger_test(expected_query_count=9)
    def test_related_mergers_reverse_1to1(self) -> None:
        """Does a reverse one-to-one relation, where the OneToOneField lives on the child, create the child pointing at the parent, then update that row on a later merge instead of creating a second one? The child merger does not declare the foreign key; the relation sets it."""

        class TestRelatedMerger(
            Merger[dict[str, str], RelatedParams[None], TrialCourtData]
        ):
            config: ClassVar[MergerConfig[TrialCourtData]] = MergerConfig(
                model=TrialCourtData
            )

            docket_number_trial: str = Scrape(dict)["dn"]

        ExistingDocketMerger = self.existing_docket_merger()

        class TestMerger(ExistingDocketMerger):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=DOCKET_SAVE_READS
            )

            court: Court = Constant(self.court)
            source: int = Constant(DocketSources.SCRAPER)
            trialcourtdata: TrialCourtData = OneToOneRelation(
                TestRelatedMerger,
                Scrape(dict)["trial"],
            )

        result = TestMerger({"trial": {"dn": "CR-123"}}, params=None).merge()

        self.assertTrue(result.success)
        self.assertIn("TrialCourtData", result.creates)
        created = TrialCourtData.objects.get(docket=self.docket)
        self.assertEqual(created.docket_number_trial, "CR-123")
        result = TestMerger({"trial": {"dn": "CR-999"}}, params=None).merge()

        self.assertTrue(result.success)
        self.assertNotIn("TrialCourtData", result.creates)
        self.assertEqual(TrialCourtData.objects.count(), 1)
        created.refresh_from_db()
        self.assertEqual(created.docket_number_trial, "CR-999")

    def test_one_to_one_relation_must_be_a_one_to_one_field(self) -> None:
        """A one-to-one spec reads its direction off the model, so the field it names has to be one-to-one in the first place. Is a spec pointed at anything else refused when the merger is defined?"""

        class TestRelatedMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            description: str = Scrape(dict)["df"]

        with self.assertRaises(TypeError):

            class TestMerger(Merger[dict[str, Any], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                docket_entries: list[DocketEntry] = OneToOneRelation(
                    TestRelatedMerger,
                    Scrape(dict[str, str] | None),
                )

    @merger_test(expected_query_count=5)
    def test_related_mergers_child(self) -> None:
        class TestRelatedMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            description: str = Scrape(dict)["df"]

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, DocketEntry]
            ) -> MergerState.LookupOutput[Any, Any, DocketEntry]:
                return state.create()

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            court: Court = Constant(self.court)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Constant(self.docket_number + "New")
            docket_entries: list[DocketEntry] = OneToManyRelation(
                TestRelatedMerger,
                Scrape(dict)["mctest"],
            )

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return state.create()

        i = {
            "mctest": [
                {"df": "test1"},
                {"df": "test2"},
                {"df": "test3"},
            ]
        }
        result = TestMerger(i, params=None).merge()

        self.assertIn("DocketEntry", result.creates)
        self.assertEqual(len(result.creates["DocketEntry"]), 3)
        des = list(
            DocketEntry.objects.filter(pk__in=result.creates["DocketEntry"])
        )
        self.assertEqual(len(des), 3)
        self.assertEqual(
            set(de.description for de in des),
            set(mctest["df"] for mctest in i["mctest"]),
        )
        self.assertEqual(
            set(de.docket.pk for de in des), set(result.creates["Docket"])
        )

    @merger_test(expected_query_count=8)
    def test_related_mergers_m2m_simple(self) -> None:
        """Does a plain (no-through) many-to-many relation create the targets and link them to the parent? Uses batched candidate lookups so the bulk-linking path is exercised."""

        class TestPersonMerger(SluggedPersonMerger):
            @classmethod
            def candidates(
                cls, parent: Model, params: RelatedParams[None]
            ) -> QuerySet[Person]:
                return Person.objects.filter(empanelled_dockets=parent)

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            court: Court = Constant(self.court)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Constant("M2M-SIMPLE")
            panel: list[Person] = ManyToManyRelation(
                TestPersonMerger,
                Scrape(dict)["panel"],
            )

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return state.create()

        i = {
            "panel": [
                {"first": "Jane", "last": "Doe", "slug": "jane-doe-m2m"},
                {"first": "John", "last": "Roe", "slug": "john-roe-m2m"},
            ]
        }
        result = TestMerger(i, params=None).merge()

        self.assertIn("Person", result.creates)
        self.assertEqual(len(result.creates["Person"]), 2)
        docket = Docket.objects.get(pk=result.creates["Docket"].pop())
        self.assertEqual(
            set(docket.panel.values_list("name_last", flat=True)),
            {"Doe", "Roe"},
        )

    @merger_test(expected_query_count=9)
    def test_related_mergers_m2m_through(self) -> None:
        """Does a many-to-many relation with a `through` model create the targets, link them to the parent, and populate the through row's own fields from the same scrape?"""
        i = {
            "parties": [
                {"name": "Alice", "type": "Plaintiff"},
                {"name": "Bob", "type": "Defendant"},
            ]
        }
        result = self.parties_merger()(i, params=None).merge()

        self.assertIn("Party", result.creates)
        self.assertEqual(len(result.creates["Party"]), 2)
        self.assertIn("PartyType", result.creates)
        self.assertEqual(len(result.creates["PartyType"]), 2)
        self.assertEqual(
            set(self.docket.parties.values_list("name", flat=True)),
            {"Alice", "Bob"},
        )
        self.assertEqual(
            {
                (pt.party.name, pt.name)
                for pt in PartyType.objects.filter(docket=self.docket)
            },
            {("Alice", "Plaintiff"), ("Bob", "Defendant")},
        )

    def test_m2m_through_merger_must_match_through_model(self) -> None:
        """Is a `through` merger for the wrong model refused?

        A many-to-many spec whose `through` merger targets a model other than
        the relation's actual through model should fail when the merger is
        defined, with an error naming the mismatch.
        """

        class TestWrongThroughMerger(
            Merger[dict[str, str], ThroughParameters[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            description: str = Scrape(dict)["type"]

        with self.assertRaisesRegex(
            TypeError, "parties: Model for through merger is DocketEntry"
        ):

            class TestMerger(Merger[dict[str, Any], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                parties: list[Party] = ManyToManyRelation(
                    NamedPartyMerger,
                    Scrape(dict)["parties"],
                    TestWrongThroughMerger,
                )

    @merger_test(expected_query_count=9)
    def test_related_mergers_m2m_simple_disassociate(self) -> None:
        """Does DISASSOCIATE on a plain many-to-many remove stale associations while keeping the objects themselves?"""
        stale = PersonFactory.create()
        self.docket.panel.add(stale)
        ExistingDocketMerger = self.existing_docket_merger()

        class TestMerger(ExistingDocketMerger):
            panel: list[Person] = ManyToManyRelation(
                SluggedPersonMerger,
                Scrape(dict)["panel"],
                strategy=ManyStrategy.DISASSOCIATE,
            )

        i = {
            "panel": [
                {"first": "Jane", "last": "Doe", "slug": "jane-doe-dis"},
            ]
        }
        result = TestMerger(i, params=None).merge()

        self.assertTrue(result.success)
        self.docket.refresh_from_db()
        self.assertTrue(
            Person.objects.filter(pk=stale.pk).exists(),
            "DISASSOCIATE must not delete the stale person.",
        )
        self.assertEqual(
            set(self.docket.panel.values_list("name_last", flat=True)),
            {"Doe"},
            "The stale association should be removed.",
        )

    @merger_test(expected_query_count=26)
    def test_related_mergers_m2m_through_prunes_stale_rows(self) -> None:
        """Do DISASSOCIATE and REPLACE on a through many-to-many both prune the stale through rows, with DISASSOCIATE keeping the stale related object and REPLACE deleting it outright?"""
        cases = [
            ("disassociate", ManyStrategy.DISASSOCIATE, True),
            ("replace", ManyStrategy.REPLACE, False),
        ]
        for name, strategy, party_kept in cases:
            with table_row(self, name):
                stale_party = Party.objects.create(name=f"Stale {name}")
                PartyType.objects.create(
                    docket=self.docket, party=stale_party, name="Plaintiff"
                )

                result = self.parties_merger(strategy)(
                    {"parties": [{"name": "Alice", "type": "Plaintiff"}]},
                    params=None,
                ).merge()

                self.assertTrue(result.success)
                self.assertEqual(
                    Party.objects.filter(pk=stale_party.pk).exists(),
                    party_kept,
                )
                self.assertFalse(
                    PartyType.objects.filter(
                        docket=self.docket, party=stale_party
                    ).exists(),
                    "The stale party's link to the docket should be removed.",
                )
                self.assertEqual(
                    set(self.docket.parties.values_list("name", flat=True)),
                    {"Alice"},
                )

    @merger_test(expected_query_count=4)
    def test_related_mergers_child_replace_keeps_rows_on_invalid_child(
        self,
    ) -> None:
        """Does REPLACE leave existing rows alone when a child's input is invalid? The child gives up before looking anything up, so the row it would have matched isn't known and can't be pruned safely."""
        stale = DocketEntry.objects.create(
            docket=self.docket, description="Stale"
        )

        class TestRelatedMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )
            match: ClassVar[Match] = Match(Key("description"))

            description: str = Scrape(dict)["df"]

            @staticmethod
            def validator(scrape: dict[str, str]) -> bool:
                return scrape["df"] != "Invalid"

        ExistingDocketMerger = self.existing_docket_merger()

        class TestMerger(ExistingDocketMerger):
            docket_entries: list[DocketEntry] = OneToManyRelation(
                TestRelatedMerger,
                Scrape(dict)["entries"],
            )

        i = {"entries": [{"df": "Fresh"}, {"df": "Invalid"}]}
        result = TestMerger(i, params=None).merge()

        self.assertFalse(result.success)
        self.assertTrue(
            DocketEntry.objects.filter(pk=stale.pk).exists(),
            "A failed child merge must not let REPLACE delete existing rows.",
        )
        self.assertEqual(
            set(
                self.docket.docket_entries.values_list(
                    "description", flat=True
                )
            ),
            {"Stale", "Fresh"},
        )

    @merger_test(expected_query_count=3)
    def test_related_mergers_m2m_replace_keeps_rows_on_ambiguous_child(
        self,
    ) -> None:
        """Does REPLACE leave existing rows alone when a child's lookup matches several rows? The merger can't pick one, so it never learns which row belongs to this scrape."""
        stale_party = Party.objects.create(name="Stale Party")
        PartyType.objects.create(
            docket=self.docket, party=stale_party, name="Plaintiff"
        )
        Party.objects.create(name="Ambiguous")
        Party.objects.create(name="Ambiguous")

        i = {"parties": [{"name": "Ambiguous", "type": "Plaintiff"}]}
        result = self.parties_merger()(i, params=None).merge()

        self.assertFalse(result.success)
        self.assertTrue(
            Party.objects.filter(pk=stale_party.pk).exists(),
            "An ambiguous child lookup must not let REPLACE delete existing "
            "rows.",
        )
        self.assertTrue(
            PartyType.objects.filter(
                docket=self.docket, party=stale_party
            ).exists(),
            "An ambiguous child lookup must not let REPLACE prune existing "
            "through rows.",
        )

    @merger_test(expected_query_count=1)
    def test_merger_subclassing(self) -> None:
        class TestMerger(Merger[dict[str, str], dict[str, Any], Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            court: Court = Constant(self.court)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Constant("ABCDEFG")

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return state.create()

        class TestMerger2(TestMerger):
            court: Court = Constant(self.court)
            docket_number: str = Constant("ABCDEFGH")
            assigned_to_str: str = Params(dict)["assigned_to_str"]

        ats = "test"
        result = TestMerger2({}, params={"assigned_to_str": ats}).merge()

        self.assertIn("Docket", result.creates)
        self.assertEqual(len(result.creates["Docket"]), 1)
        docket = Docket.objects.get(pk=result.creates["Docket"].pop())
        self.assertEqual(docket.docket_number, "ABCDEFGH")
        self.assertEqual(docket.source, DocketSources.SCRAPER)
        self.assertEqual(docket.assigned_to_str, ats)


class KeyedEntryMerger(Merger[dict[str, str], Any, DocketEntry]):
    """A docket entry found by its description among its docket's entries."""

    config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
        model=DocketEntry
    )
    match: ClassVar[Match] = Match(Key("description"))

    description: str = Scrape(dict)["description"]


class DocketIdEntryMerger(Merger[dict[str, int], Any, DocketEntry]):
    """A docket entry that computes its docket as the foreign key's raw ID."""

    config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
        model=DocketEntry
    )

    docket_id: int = Scrape(dict)["docket_id"]


class KeyedDocketMerger(Merger[dict[str, Any], Any, Docket]):
    """A docket found by its docket number, with its entries."""

    config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)
    match: ClassVar[Match] = Match(Key("docket_number"))

    docket_number: str = Scrape(dict)["docket_number"]
    source: int = Constant(DocketSources.SCRAPER)
    docket_entries: list[DocketEntry] = OneToManyRelation(
        KeyedEntryMerger,
        Scrape(dict)["entries"],
    )


class KeyedCourtMerger(Merger[dict[str, Any], None, Court]):
    """A court found by its ID, with its dockets."""

    config: ClassVar[MergerConfig[Court]] = MergerConfig(model=Court)
    match: ClassVar[Match] = Match(Key("id"))

    id: str = Scrape(dict)["id"]
    dockets: list[Docket] = OneToManyRelation(
        KeyedDocketMerger,
        Scrape(dict)["dockets"],
    )


class SiblingMatchTest(TestCase):
    """How mergers created together find the objects they merge into."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create()
        cls.dockets = [
            DocketFactory.create(
                court=cls.court,
                source=DocketSources.SCRAPER,
                docket_number=f"SIBLING-{n}",
            )
            for n in range(2)
        ]
        for docket in cls.dockets:
            for description in ("First", "Second"):
                DocketEntryFactory.create(
                    docket=docket, description=description
                )

    def scrape(self, docket: Docket, *descriptions: str) -> dict[str, Any]:
        """The scrape of a docket holding entries with these descriptions."""
        return {
            "docket_number": docket.docket_number,
            "entries": [{"description": d} for d in descriptions],
        }

    @merger_test(expected_query_count=2)
    def test_siblings_are_looked_up_together(self) -> None:
        """Do sibling mergers share one lookup query, with nothing more to do when the scrape matches the DB? One query finds the docket and one its entries."""
        result = KeyedDocketMerger(
            self.scrape(self.dockets[0], "First", "Second"), params=None
        ).merge()

        self.assertTrue(result.success, result.failures)
        self.assertFalse(result.create)
        self.assertFalse(result.update)

    @merger_test(expected_query_count=3)
    def test_children_are_fetched_for_every_parent_at_once(self) -> None:
        """Does one query fetch the children of every sibling parent? One query finds the court, one its dockets and one all of their entries."""
        result = KeyedCourtMerger(
            {
                "id": self.court.pk,
                "dockets": [
                    self.scrape(docket, "First", "Second")
                    for docket in self.dockets
                ],
            },
            params=None,
        ).merge()

        self.assertTrue(result.success, result.failures)
        self.assertFalse(result.create)
        self.assertFalse(result.update)

    def test_replace_prunes_rows_missing_from_the_scrape(self) -> None:
        """Does REPLACE delete exactly the rows the scrape no longer has, keeping those matched and those created along the way?"""
        docket = self.dockets[0]
        result = KeyedDocketMerger(
            self.scrape(docket, "First", "Third"), params=None
        ).merge()

        self.assertTrue(result.success, result.failures)
        self.assertEqual(
            sorted(
                docket.docket_entries.values_list("description", flat=True)
            ),
            ["First", "Third"],
        )
        self.assertEqual(
            sorted(
                self.dockets[1].docket_entries.values_list(
                    "description", flat=True
                )
            ),
            ["First", "Second"],
            "Another parent's rows are out of scope.",
        )

    def test_duplicate_keys_fail_once(self) -> None:
        """Does a scrape repeating a key fail every member sharing it, one failure each, with nothing created and no row pruned?"""
        docket = self.dockets[0]
        result = KeyedDocketMerger(
            self.scrape(docket, "Third", "Third"), params=None
        ).merge()

        self.assertEqual(result.failures, {"DocketEntry": [None, None]})
        self.assertNotIn("DocketEntry", result.creates)
        self.assertEqual(
            sorted(
                docket.docket_entries.values_list("description", flat=True)
            ),
            ["First", "Second"],
        )


class LoadedFieldsTest(TestCase):
    """Which fields a merger loads of the objects it merges into."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create()
        cls.docket = DocketFactory.create(
            court=cls.court,
            source=DocketSources.SCRAPER,
            docket_number="LOADED-1",
        )
        for description in ("First", "Second"):
            DocketEntryFactory.create(
                docket=cls.docket, description=description
            )
        cls.scrape = {
            "docket_number": cls.docket.docket_number,
            "entries": [{"description": "First"}, {"description": "Second"}],
        }

    def merged(self, merger: Merger[Any, Any, Any]) -> Any:
        """Run a merge that is expected to succeed.

        :return: The object merged into.
        """
        merger.merge()
        state = merger.state
        if not isinstance(state, MergerState.Complete):
            self.fail(f"The merge did not complete: {state}")
        return state.output

    def test_lookup_loads_only_used_fields(self) -> None:
        """Does a lookup leave out the fields no spec uses, both of the objects it finds and of the related objects it loads with them?"""
        court = self.merged(
            KeyedCourtMerger(
                {"id": self.court.pk, "dockets": [self.scrape]}, params=None
            )
        )
        [docket] = court.dockets.all()
        entries = docket.docket_entries.all()

        self.assertIn("full_name", court.get_deferred_fields())
        self.assertIn("case_name", docket.get_deferred_fields())
        self.assertNotIn("docket_number", docket.get_deferred_fields())
        self.assertEqual(len(entries), 2)
        for entry in entries:
            self.assertIn("entry_number", entry.get_deferred_fields())
            self.assertNotIn("description", entry.get_deferred_fields())

    def test_relation_loads_only_used_fields(self) -> None:
        """Are the objects a parent holds read without the fields no spec uses, in a single query?"""
        merger = KeyedDocketMerger(
            self.scrape, params=None, existing=Update(self.docket)
        )
        with CaptureQueriesContext(connection) as queries:
            merger.merge()

        self.assertEqual(len(queries), 1, queries.captured_queries)
        selected = queries[0]["sql"].partition(" FROM ")[0]
        self.assertIn('"description"', selected)
        self.assertNotIn('"entry_number"', selected)

    def test_one_to_one_loads_only_used_fields(self) -> None:
        """Is the object on the other side of a one-to-one relation read without the fields no spec uses?"""
        origin = OriginatingCourtInformation.objects.create(
            docket_number="ORIGIN-1"
        )
        self.docket.originating_court_information = origin
        self.docket.save()

        class OriginMerger(
            Merger[dict[str, str], Any, OriginatingCourtInformation]
        ):
            config: ClassVar[MergerConfig[OriginatingCourtInformation]] = (
                MergerConfig(model=OriginatingCourtInformation)
            )

            docket_number: str = Scrape(dict)["docket_number"]

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            docket_number: str = Scrape(dict)["docket_number"]
            originating_court_information: OriginatingCourtInformation = (
                OneToOneRelation(OriginMerger, Scrape(dict)["origin"])
            )

        docket = Docket.objects.get(pk=self.docket.pk)
        self.merged(
            TestMerger(
                {
                    "docket_number": docket.docket_number,
                    "origin": {"docket_number": "ORIGIN-1"},
                },
                params=None,
                existing=Update(docket),
            )
        )

        loaded = docket.originating_court_information
        if loaded is None:
            self.fail("The docket lost its originating court information.")
        self.assertIn("court_reporter", loaded.get_deferred_fields())
        self.assertNotIn("docket_number", loaded.get_deferred_fields())

    def test_overridden_lookup_loads_only_used_fields(self) -> None:
        """Are the candidates of a lookup that runs its own query read without the fields no spec uses?"""

        class TestMerger(KeyedDocketMerger):
            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, Docket]
            ) -> MergerState.LookupOutput[Any, Any, Docket]:
                return self.found(
                    state,
                    Docket.objects.filter(
                        docket_number=self.docket_number
                    ).only(*self.config.fields)[:2],
                )

        docket = self.merged(TestMerger(self.scrape, params=None))

        self.assertEqual(docket.pk, self.docket.pk)
        self.assertIn("case_name", docket.get_deferred_fields())
        self.assertNotIn("docket_number", docket.get_deferred_fields())

    def test_keyed_pool_loads_only_used_fields(self) -> None:
        """Does a keyed pool read its rows without the fields no spec uses?"""
        reader = Global().reader(
            KeyedDocketMerger, relation=None, params=None, ordering=("pk",)
        )

        [docket] = reader.rows(Q, ("pk",))

        self.assertIn("case_name", docket.get_deferred_fields())
        self.assertNotIn("docket_number", docket.get_deferred_fields())

    def test_pruned_objects_are_deleted_whole(self) -> None:
        """Does a deletion signal get every field of a pruned object, though the lookup that found it loaded only some?"""
        deferred: list[set[str]] = []

        def record(instance: DocketEntry, **kwargs: Any) -> None:
            """Note which fields a deleted entry was loaded without."""
            deferred.append(instance.get_deferred_fields())

        post_delete.connect(record, sender=DocketEntry)
        self.addCleanup(post_delete.disconnect, record, sender=DocketEntry)

        self.merged(
            KeyedDocketMerger(
                self.scrape | {"entries": [{"description": "First"}]},
                params=None,
            )
        )

        self.assertEqual(deferred, [set()])

    def test_declared_reads_are_loaded(self) -> None:
        """Is a field a merger says it reads loaded although no spec uses it?"""

        class TestMerger(KeyedDocketMerger):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=("case_name",)
            )

        docket = self.merged(TestMerger(self.scrape, params=None))

        self.assertNotIn("case_name", docket.get_deferred_fields())
        self.assertIn("case_name_full", docket.get_deferred_fields())

    def test_reads_extend_inherited_reads(self) -> None:
        """Does a merger that declares reads of its own still load the ones its parent declared?"""

        class ParentMerger(KeyedDocketMerger):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=("case_name",)
            )

        class ChildMerger(ParentMerger):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=("slug",)
            )

        docket = self.merged(ChildMerger(self.scrape, params=None))

        self.assertNotIn("case_name", docket.get_deferred_fields())
        self.assertNotIn("slug", docket.get_deferred_fields())


class EntryMerger(Merger[dict[str, str], Any, DocketEntry]):
    """A minimal child merger for exercising related specs on `Docket`."""

    config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
        model=DocketEntry
    )


class MergerSpecOrderTest(SimpleTestCase):
    def test_after_orders_related_specs_regardless_of_declaration(
        self,
    ) -> None:
        """Does a spec run after the specs it names in `after`, even when it is declared first?"""

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            docket_entries: list[DocketEntry] = DocketEntryRelation(
                EntryMerger
            )
            parties: Sequence[Party] = PartyRelation()

        self.assertEqual(
            [spec._name for spec in TestMerger.config.registry.merge_order],
            ["parties", "docket_entries"],
        )

    def test_after_unknown_spec_is_a_validation_error(self) -> None:
        """Is a dependency on a spec the merger doesn't have reported rather than silently ignored?"""
        with self.assertRaisesRegex(
            TypeError,
            "docket_entries: Runs after unknown related spec parties",
        ):

            class TestMerger(Merger[dict[str, str], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                docket_entries: list[DocketEntry] = DocketEntryRelation(
                    EntryMerger
                )

    def test_after_cycle_is_rejected(self) -> None:
        """Are circular dependencies between related specs refused when the merger is defined, rather than when it first merges?"""
        with self.assertRaisesRegex(TypeError, "CycleError"):

            class TestMerger(Merger[dict[str, str], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                docket_entries: list[DocketEntry] = OneToManyRelation(
                    EntryMerger, Scrape(dict)["entries"], after=["parties"]
                )
                parties: list[Party] = ManyToManyRelation(
                    PartyMerger,
                    Scrape(dict)["parties"],
                    after=["docket_entries"],
                )


class FoundTest(TestCase):
    """How a merger that runs its own query turns the rows it finds into a verdict."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory.create()
        cls.entries = [
            DocketEntryFactory.create(docket=cls.docket, description=d)
            for d in ("First", "Second")
        ]

    def test_found_converts_query_to_verdict(self) -> None:
        """Does `found` create for no rows, update the one row, and fail naming the ambiguity for two?"""
        merger = KeyedEntryMerger({"description": "First"}, params=None)
        state = cast("MergerState.Lookup", merger.state)
        entries = DocketEntry.objects.filter(docket=self.docket)

        with self.subTest("zero rows"):
            verdict = merger.found(state, entries.none())

            self.assertIsInstance(verdict, MergerState.Create)

        with self.subTest("one row"):
            verdict = merger.found(
                state, entries.filter(pk=self.entries[0].pk)[:2]
            )

            self.assertIsInstance(verdict, MergerState.Update)
            if isinstance(verdict, MergerState.Update):
                self.assertEqual(verdict.instance.pk, self.entries[0].pk)

        with self.subTest("evaluated queryset"):
            evaluated = entries.filter(pk=self.entries[0].pk)
            list(evaluated)

            with self.assertNumQueries(0):
                verdict = merger.found(state, evaluated)

            self.assertIsInstance(verdict, MergerState.Update)

        with self.subTest("two rows"):
            # The test runner silences logging.
            logging.disable(logging.NOTSET)
            self.addCleanup(logging.disable)
            with self.assertLogs(
                "cl.corpus_importer.state.merger.base", "ERROR"
            ):
                verdict = merger.found(state, entries[:2])

            self.assertIsInstance(verdict, MergerState.Failed)
            self.assertEqual(verdict.result, MergeResult.failed("DocketEntry"))


class MergerConfigInheritanceTest(SimpleTestCase):
    def test_declared_config_keeps_inherited_specs(self) -> None:
        """Does a subclass that declares its own config still merge the specs its base declared, without leaking its own specs into the base?"""

        class BaseTestMerger(
            Merger[dict[str, str], None, Docket], abstract=True
        ):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            case_name: str = Constant("")

        class TestMerger(BaseTestMerger):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            docket_number: str = Constant("")

        self.assertEqual(
            set(TestMerger.config.registry.attr),
            {"case_name", "docket_number"},
        )

    def test_undeclared_config_inherits_base_config(self) -> None:
        """Does a subclass that doesn't declare a config inherit its base's model and match?"""

        class BaseTestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)
            match: ClassVar[Match] = Match(Key("docket_number"))

            docket_number: str = Constant("")

        class TestMerger(BaseTestMerger):
            case_name: str = Constant("")

        self.assertIs(TestMerger.config.model, Docket)
        self.assertEqual(TestMerger.match.tiers, BaseTestMerger.match.tiers)
        self.assertEqual(
            set(TestMerger.config.registry.attr),
            {"case_name", "docket_number"},
        )
        self.assertEqual(
            set(BaseTestMerger.config.registry.attr), {"docket_number"}
        )


CASE_NAME = Docket.case_name
CASE_NAME_FULL = Docket.case_name_full


def _prefer_stored(stored: str | None, scraped: str) -> str:
    """Keep a stored value over a scraped one."""
    return stored or scraped


def _if_stored(stored: str | None, scraped: Any) -> Any:
    """Use a scraped value only when a value is already stored."""
    return scraped if stored else None


class DatabaseSpecTest(TestCase):
    """Specs that read the object being merged into."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create()
        cls.docket = DocketFactory.create(
            court=cls.court,
            source=DocketSources.SCRAPER,
            docket_number="DB-1",
            case_name="Stored Name",
        )
        cls.blank_docket = DocketFactory.create(
            court=cls.court,
            source=DocketSources.SCRAPER,
            docket_number="DB-2",
            case_name="",
        )

    def merger(self) -> type[Merger[dict[str, str], None, Docket]]:
        """A docket merger keeping any case name already stored."""
        court = self.court

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=DOCKET_SAVE_READS
            )

            court_id: str = Constant(court.pk)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Scrape(dict)["docket_number"]
            case_name: str = Fn(_prefer_stored)(
                Database(CASE_NAME), Scrape(dict)["case_name"]
            )

        return TestMerger

    def loaded(
        self, merger: type[Merger[Any, Any, Docket]], docket: Docket
    ) -> Docket:
        """Read a docket the way the merger's lookup would."""
        return (
            Docket.objects.filter(pk=docket.pk)
            .only(*merger.config.fields)
            .prefetch_related(*merger.config.registry.prefetch)
            .get()
        )

    def test_reads_object_merged_into(self) -> None:
        """Does a spec reading the database see the object being merged into, keeping a stored value and falling back to the scrape when there is no object or its value is blank? Is the object updated only when the merged value differs from the stored one?"""
        merger = self.merger()
        cases: list[tuple[str, str, Any, str, bool]] = [
            ("no object", "DB-NEW", Create(), "Scraped Name", False),
            (
                "stored",
                "DB-1",
                Update(self.loaded(merger, self.docket)),
                "Stored Name",
                False,
            ),
            (
                "blank stored",
                "DB-2",
                Update(self.loaded(merger, self.blank_docket)),
                "Scraped Name",
                True,
            ),
        ]
        for name, docket_number, existing, expected, updated in cases:
            with self.subTest(name):
                result = merger(
                    {
                        "docket_number": docket_number,
                        "case_name": "Scraped Name",
                    },
                    params=None,
                    existing=existing,
                ).merge()

                self.assertTrue(result.success, result.failures)
                self.assertEqual(result.update, updated)
                self.assertEqual(
                    Docket.objects.get(docket_number=docket_number).case_name,
                    expected,
                )

    def test_database_spec_is_evaluated_once_per_merge(self) -> None:
        """Is a spec reading the database evaluated once per merge, against the object merged into, whether the merger creates, updates a given object or finds one by lookup?"""
        court = self.court
        stored_seen: list[str | None] = []

        def record(stored: str | None, scraped: str) -> str:
            stored_seen.append(stored)
            return _prefer_stored(stored, scraped)

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=DOCKET_SAVE_READS
            )
            match: ClassVar[Match] = Match(Key("docket_number"))

            court_id: str = Constant(court.pk)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Scrape(dict)["docket_number"]
            case_name: str = Fn(record)(
                Database(CASE_NAME), Scrape(dict)["case_name"]
            )

        cases: list[tuple[str, str, Any, list[str | None]]] = [
            ("create", "DB-NEW", Create(), [None]),
            (
                "update",
                "DB-1",
                Update(self.loaded(TestMerger, self.docket)),
                ["Stored Name"],
            ),
            ("lookup", "DB-1", Lookup(), ["Stored Name"]),
        ]
        for name, docket_number, existing, expected in cases:
            with self.subTest(name):
                stored_seen.clear()

                result = TestMerger(
                    {
                        "docket_number": docket_number,
                        "case_name": "Scraped Name",
                    },
                    params=None,
                    existing=existing,
                ).merge()

                self.assertTrue(result.success, result.failures)
                self.assertEqual(stored_seen, expected)

    def test_lookup_sees_scraped_value_of_database_spec(self) -> None:
        """Does a lookup see the scraped version of an attribute that reads the database when it is the natural key, and the merger the stored version of every such attribute once the object is found?"""
        seen: list[str] = []
        court = self.court

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=DOCKET_SAVE_READS
            )
            match: ClassVar[Match] = Match(Key("docket_number"))

            court_id: str = Constant(court.pk)
            source: int = Constant(DocketSources.SCRAPER)
            docket_number: str = Coalesce(
                Database(Docket.docket_number),
                Scrape(dict)["docket_number"],
                default="",
            )
            case_name: str = Fn(_prefer_stored)(
                Database(CASE_NAME), Scrape(dict)["case_name"]
            )

            @override
            def lookup(
                self, state: MergerState.Lookup[dict[str, str], None, Docket]
            ) -> MergerState.LookupOutput[dict[str, str], None, Docket]:
                seen.append(self.docket_number)
                return super().lookup(state)

        merger = TestMerger(
            {"docket_number": "DB-1", "case_name": "Scraped Name"},
            params=None,
        )
        result = merger.merge()

        self.assertTrue(result.success, result.failures)
        self.assertFalse(result.create)
        self.assertEqual(seen, ["DB-1"])
        self.assertEqual(merger.case_name, "Stored Name")

    def test_relation_input_reads_stored_value(self) -> None:
        """Is a relation whose input reads the database merged with the value stored on the object being merged into?"""

        class OriginMerger(
            Merger[dict[str, str], Any, OriginatingCourtInformation]
        ):
            config: ClassVar[MergerConfig[OriginatingCourtInformation]] = (
                MergerConfig(model=OriginatingCourtInformation)
            )

            docket_number: str = Scrape(dict)["docket_number"]

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                model=Docket, reads=DOCKET_SAVE_READS
            )

            docket_entries: list[DocketEntry] = OneToManyRelation(
                KeyedEntryMerger,
                Fn(_if_stored)(Database(CASE_NAME), Scrape(dict)["entries"]),
            )
            originating_court_information: OriginatingCourtInformation = (
                OneToOneRelation(
                    OriginMerger,
                    Fn(_if_stored)(
                        Database(CASE_NAME), Scrape(dict)["origin"]
                    ),
                )
            )

        result = TestMerger(
            {
                "entries": [{"description": "Entry"}],
                "origin": {"docket_number": "ORIGIN-1"},
            },
            params=None,
            existing=Update(self.loaded(TestMerger, self.docket)),
        ).merge()

        self.assertTrue(result.success, result.failures)
        for model in ("DocketEntry", "OriginatingCourtInformation"):
            with self.subTest(model):
                self.assertEqual(len(result.creates.get(model, ())), 1)

    def test_fields_read_from_database_are_loaded(self) -> None:
        """Is a field a spec reads from the database loaded, though no spec merges into it?"""

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            case_name: str = Fn(_prefer_stored)(
                Database(CASE_NAME_FULL), Scrape(dict)["case_name"]
            )

        docket = self.loaded(TestMerger, self.docket)

        self.assertNotIn("case_name_full", docket.get_deferred_fields())
        self.assertIn("case_name_short", docket.get_deferred_fields())

    def test_database_field_of_another_model_is_rejected(self) -> None:
        """Is a spec reading a field of a model other than the merger's refused when the merger is defined?"""
        with self.assertRaisesRegex(TypeError, "is from DocketEntry"):

            class TestMerger(Merger[dict[str, str], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                case_name: str | None = Database(DocketEntry.description)


class SaveStateTest(TestCase):
    """How a merger writes the object it merged into."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create()
        cls.docket = DocketFactory.create(
            court=cls.court,
            source=DocketSources.SCRAPER,
            docket_number="SAVE-1",
        )

    @merger_test(expected_query_count=0)
    def test_unchanged_update_is_neither_written_nor_recorded(self) -> None:
        """Does an update that changes nothing skip the write and report no update?"""
        result = KeyedDocketMerger(
            {"docket_number": "SAVE-1", "entries": []},
            params=None,
            existing=Update(self.docket),
        ).merge()

        self.assertTrue(result.success, result.failures)
        self.assertFalse(result.update)

    def test_forced_update_is_recorded_without_writing(self) -> None:
        """Does a forced save of an unchanged object report it as updated without writing it?"""

        class TestMerger(Merger[dict[str, str], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            docket_number: str = Scrape(dict)["docket_number"]

            @override
            def update(
                self, state: MergerState.Update[Any, Any, Docket]
            ) -> MergerState.UpdateOutput[Any, Any, Docket]:
                save_state = super().update(state)
                if not isinstance(save_state, MergerState.Save):
                    return save_state
                return state.save(
                    save_state.operation.instance,
                    save_state.operation.fields,
                    save_state.result,
                    save_state.transformed,
                    force=True,
                )

        with CaptureQueriesContext(connection) as queries:
            result = TestMerger(
                {"docket_number": "SAVE-1"},
                params=None,
                existing=Update(self.docket),
            ).merge()

        self.assertTrue(result.success, result.failures)
        self.assertEqual(result.updates["Docket"], {self.docket.pk})
        self.assertEqual(len(queries), 0, queries.captured_queries)


class ExpressionSourceTest(SimpleTestCase):
    """What expressions record about the inputs they read, and how `==` builds terms."""

    def test_specs_track_what_they_read(self) -> None:
        """Does every kind of expression report which inputs it reads and which stored fields it reads?"""
        cases: list[tuple[str, Any, Source, set[str]]] = [
            ("constant", Constant(1), Source.CONSTANT, set()),
            ("params item", Params(dict)["a"], Source.MERGE, set()),
            (
                "params attribute",
                Params(SimpleNamespace).x,
                Source.MERGE,
                set(),
            ),
            ("scrape item", Scrape(dict)["a"], Source.MERGE, set()),
            (
                "scrape attribute",
                Scrape(ScrapeDocument).url,
                Source.MERGE,
                set(),
            ),
            ("ancestor", Ancestor(Docket).pk, Source.MERGE, set()),
            ("database", Database(CASE_NAME), Source.DATABASE, {"case_name"}),
            (
                "database attribute",
                cast("str", Database(CASE_NAME)).upper,
                Source.DATABASE,
                {"case_name"},
            ),
            ("annotation", Annotation("role"), Source.DATABASE, set()),
            (
                "call on scrape",
                Fn(str)(Scrape(dict)["a"]),
                Source.CONSTANT | Source.MERGE,
                set(),
            ),
            (
                "call on database",
                Fn(_prefer_stored)(Database(CASE_NAME_FULL), Constant("")),
                Source.CONSTANT | Source.DATABASE,
                {"case_name_full"},
            ),
            (
                "call on database and a plain value",
                Fn(_prefer_stored)(Database(CASE_NAME), ""),
                Source.CONSTANT | Source.DATABASE,
                {"case_name"},
            ),
            (
                "related",
                OneToManyRelation(
                    EntryMerger,
                    cast(
                        "Any",
                        Fn(_prefer_stored)(
                            Database(CASE_NAME), Scrape(dict)["a"]
                        ),
                    ),
                ),
                Source.CONSTANT | Source.MERGE | Source.DATABASE,
                {"case_name"},
            ),
            (
                "coalesce",
                Coalesce(Database(CASE_NAME), Scrape(dict)["a"], default=""),
                Source.MERGE | Source.DATABASE,
                {"case_name"},
            ),
            (
                "coalesce without scrape",
                Coalesce(Database(CASE_NAME), Constant("a"), default=""),
                Source.CONSTANT | Source.DATABASE,
                {"case_name"},
            ),
            (
                "item keyed by database",
                Constant(cast("Any", {}))[Database(CASE_NAME)],
                Source.CONSTANT | Source.DATABASE,
                {"case_name"},
            ),
            (
                "item keyed by scrape",
                Constant(cast("Any", {}))[Scrape(dict)["a"]],
                Source.CONSTANT | Source.MERGE,
                set(),
            ),
        ]
        for name, spec, sources, db_fields in cases:
            with self.subTest(name):
                self.assertEqual(spec._sources, sources)
                self.assertEqual(set(spec._db_fields), db_fields)

    def test_item_keyed_by_expression_on_scrape(self) -> None:
        """Can the scrape be indexed by the value of another expression?"""
        spec: Any = Scrape(dict)[Params(str)]

        self.assertEqual(spec.transform({"a": 1}, "a", None), 1)

    def test_attribute_chained_on_database_value(self) -> None:
        """Is an attribute chained onto a stored field read from the field's value rather than from the object holding it?"""
        spec: Any = cast("str", Database(CASE_NAME)).upper()

        self.assertEqual(
            spec.transform({}, None, Docket(case_name="Stored")), "STORED"
        )

    def test_annotations_are_propagated_without_duplicates(self) -> None:
        """Are the annotation keys an expression reads collected once each, in order?"""
        spec: Any = Fn(_prefer_stored)(Annotation("role"), Annotation("role"))
        other: Any = Fn(_prefer_stored)(spec, Annotation("kind"))

        self.assertEqual(spec._annotations, ("role",))
        self.assertEqual(other._annotations, ("role", "kind"))
        self.assertEqual(other._sources, Source.CONSTANT | Source.DATABASE)

    def test_annotation_reads_attribute_and_loads_no_column(self) -> None:
        """Does an annotation read the attribute off the stored row without adding a column to load?"""
        spec = Annotation("role")

        self.assertEqual(
            spec.transform(None, None, SimpleNamespace(role="Appellant")),
            "Appellant",
        )
        self.assertEqual(spec._db_fields, ())
        self.assertEqual(spec._annotations, ("role",))

    def test_eq_builds_comparison(self) -> None:
        """Does `==` between expressions build a comparison of the two sides?"""
        left, right = Database(Docket.case_name), Scrape(dict)["n"]
        term = left == right

        self.assertIsInstance(term, VerboseComparison)
        self.assertIs(term.stored, left)
        self.assertIs(term.scraped, right)

    def test_eq_with_plain_value_is_not_a_comparison(self) -> None:
        """Is `==` with something other than an expression left to Python?"""
        self.assertNotIsInstance(
            Database(Docket.case_name) == None,  # noqa: E711
            Comparison,
        )

    def test_specs_hash_and_compare_by_identity_in_containers(self) -> None:
        """Do containers tell two equal-looking expressions apart?"""
        a, b = Scrape(dict)["a"], Scrape(dict)["a"]

        self.assertEqual(len({a, b}), 2)
        self.assertIn(a, {a: 1})
        self.assertEqual(len(dict.fromkeys([a, b])), 2)


def _raise(*_: Any) -> Any:
    """Fail if called, to show an expression was never evaluated."""
    raise AssertionError("Expression should not have been evaluated")


class CoalesceSpecTest(SimpleTestCase):
    """Expressions picking the first usable value among several."""

    def test_outputs_first_truthy_or_integer_value(self) -> None:
        """Is the first argument that evaluates to a truthy value or an integer output, or the default when there is none?"""
        cases: list[tuple[str, dict[str, Any], Any]] = [
            ("first truthy", {"a": "x", "b": "y"}, "x"),
            ("skips None", {"a": None, "b": "y"}, "y"),
            ("skips empty string", {"a": "", "b": "y"}, "y"),
            ("skips empty list", {"a": [], "b": "y"}, "y"),
            ("keeps zero", {"a": 0, "b": 5}, 0),
            ("default", {"a": None, "b": ""}, "d"),
        ]
        spec: Any = Coalesce(Scrape(dict)["a"], Scrape(dict)["b"], default="d")
        for name, scrape, expected in cases:
            with self.subTest(name):
                self.assertEqual(spec.transform(scrape, None, None), expected)

    def test_default_defaults_to_none(self) -> None:
        """Is None output when every argument is unusable and no default is given?"""
        spec: Any = Coalesce(Scrape(dict)["a"])

        self.assertIsNone(spec.transform({"a": ""}, None, None))

    def test_default_is_not_evaluated(self) -> None:
        """Is an expression passed as the default output as-is rather than evaluated?"""
        default = Scrape(dict)["b"]
        spec: Any = Coalesce(Scrape(dict)["a"], default=default)

        self.assertIs(
            spec.transform({"a": None, "b": "y"}, None, None), default
        )

    def test_arguments_after_a_usable_value_are_not_evaluated(self) -> None:
        """Are arguments after the first usable one left unevaluated?"""
        spec: Any = Coalesce(Scrape(dict)["a"], Fn(_raise)(), default="d")

        self.assertEqual(spec.transform({"a": "x"}, None, None), "x")

    def test_reads_database(self) -> None:
        """Can a stored value be coalesced with a scraped one?"""
        spec: Any = Coalesce(
            Database(CASE_NAME), Scrape(dict)["a"], default=""
        )
        cases: list[tuple[str, Docket | None, str]] = [
            ("stored", Docket(case_name="Stored"), "Stored"),
            ("blank stored", Docket(case_name=""), "Scraped"),
            ("no object", None, "Scraped"),
        ]
        for name, docket, expected in cases:
            with self.subTest(name):
                self.assertEqual(
                    spec.transform({"a": "Scraped"}, None, docket), expected
                )


NS = SimpleNamespace


class PartyPoolMerger(Merger[dict[str, str], Any, Party]):
    """A party, for tests of the pools that read parties."""

    config: ClassVar[MergerConfig[Party]] = MergerConfig(model=Party)

    name: str = Scrape(dict)["name"]


PARTY_POOL = Relatives(party_types__docket=Ancestor(Docket)).annotate(
    role=F("party_types__name")
)
"""The parties on an ancestor docket, each with its role on that docket."""


class PoolTest(TestCase):
    """Which rows a pool puts in scope, and how its readers hand them out."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket_a = DocketFactory.create()
        cls.docket_b = DocketFactory.create()
        cls.entries = [
            DocketEntryFactory.create(
                docket=cls.docket_a, description=description
            )
            for description in ("First", "Second", "Third")
        ]
        DocketEntryFactory.create(docket=cls.docket_b, description="Other")
        cls.party = PartyFactory.create(
            name="Shared Party", docket=cls.docket_a
        )
        PartyTypeFactory.create(
            docket=cls.docket_a, party=cls.party, name="Appellant"
        )
        PartyTypeFactory.create(
            docket=cls.docket_b, party=cls.party, name="Respondent"
        )

    def siblings_reader(self, relation: QuerySet[DocketEntry]) -> Any:
        """A reader over a docket's entries, as its parent's relation."""
        return Siblings().reader(
            KeyedEntryMerger,
            relation=relation,
            params=None,
            ordering=("pk",),
        )

    def keyed_reader(self) -> Any:
        """A reader over the entries of the first docket, one query per call."""
        return Relatives(docket=Ancestor(Docket)).reader(
            KeyedEntryMerger,
            relation=None,
            params=RelatedParams(None, parent=self.docket_a),
            ordering=("pk",),
        )

    def test_filter_values_may_read_params_ancestors_and_constants(
        self,
    ) -> None:
        """Is a filter value built from params, ancestors and constants accepted?"""
        pool = Relatives(
            docket=Ancestor(Docket),
            court=Params(SimpleNamespace).court,
            source=Constant(DocketSources.SCRAPER),
            number=Fn(_raise)(Ancestor(Docket), Constant(1)),
        )

        self.assertEqual(
            set(pool.filters), {"docket", "court", "source", "number"}
        )

    def test_annotate_returns_new_pool(self) -> None:
        """Does annotating leave the pool it was called on unchanged?"""
        base = Relatives(party_types__docket=Ancestor(Docket))
        annotated = base.annotate(role=F("party_types__name"))

        self.assertEqual(base.annotations, {})
        self.assertEqual(set(annotated.annotations), {"role"})
        self.assertEqual(set(annotated.filters), {"party_types__docket"})
        self.assertIsInstance(annotated, Relatives)

    def test_annotation_reuses_filter_join(self) -> None:
        """Does a party on two dockets get only this docket's role?"""
        reader = PARTY_POOL.reader(
            PartyPoolMerger,
            relation=None,
            params=RelatedParams(None, parent=self.docket_a),
            ordering=("pk",),
        )

        rows: Sequence[Any] = reader.rows(Q, ("pk",))

        self.assertEqual([r.role for r in rows], ["Appellant"])

    def test_query_loads_annotates_and_orders(self) -> None:
        """Does a pool query load only the merger's fields, carry the annotations and sort as asked?"""
        query = PARTY_POOL.query(
            PartyPoolMerger,
            Party.objects.filter(party_types__docket=self.docket_b),
            ("-pk",),
        )

        self.assertEqual(
            list(query.values_list("role", flat=True)), ["Respondent"]
        )
        self.assertEqual(
            query.query.order_by,
            ("-pk",),
        )
        self.assertEqual(
            query.query.deferred_loading[0],
            frozenset(PartyPoolMerger.config.fields),
        )

    def test_relatives_are_bounded_by_filters(self) -> None:
        """Does a relatives pool read only the rows its filters allow?"""
        rows = self.keyed_reader().rows(Q, ("pk",))

        self.assertEqual(
            [r.description for r in rows], ["First", "Second", "Third"]
        )

    def test_global_pool_reads_the_default_manager(self) -> None:
        """Does a global pool read rows of every parent?"""
        reader = Global().reader(
            KeyedEntryMerger, relation=None, params=None, ordering=("pk",)
        )

        self.assertEqual(
            {r.pk for r in reader.rows(Q, ("pk",))},
            set(DocketEntry.objects.values_list("pk", flat=True)),
        )

    def test_whole_reader_reads_once(self) -> None:
        """Does a whole reader answer every call from one query?"""
        reader = self.siblings_reader(self.docket_a.docket_entries.all())

        with self.assertNumQueries(1):
            reader.rows(Q, ("pk",))
            reader.rows(Q, ("-pk",))

    def test_whole_reader_sorts_in_memory(self) -> None:
        """Does a whole reader return every row, in the order asked for?"""
        reader = self.siblings_reader(self.docket_a.docket_entries.all())

        self.assertEqual(
            [r.pk for r in reader.rows(Q, ("-pk",))],
            [e.pk for e in reversed(self.entries)],
        )

    def test_prefetched_relation_is_not_read_again(self) -> None:
        """Does a whole reader use a prefetched relation as it is?"""
        docket = Docket.objects.prefetch_related("docket_entries").get(
            pk=self.docket_a.pk
        )
        reader = self.siblings_reader(docket.docket_entries.all())

        with self.assertNumQueries(0):
            rows = reader.rows(Q, ("pk",))

        self.assertEqual(len(rows), len(self.entries))

    def test_keyed_reader_queries_per_call(self) -> None:
        """Does a keyed reader run one query per call, in the order asked for?"""
        reader = self.keyed_reader()

        with self.assertNumQueries(2):
            first = reader.rows(Q, ("pk",))
            second = reader.rows(Q, ("-pk",))

        self.assertEqual([r.pk for r in first], [e.pk for e in self.entries])
        self.assertEqual(
            [r.pk for r in second], [e.pk for e in reversed(self.entries)]
        )

    def test_siblings_without_relation_is_rejected(self) -> None:
        """Does a siblings pool refuse to read when there is no parent relation?"""
        with self.assertRaises(TypeError):
            Siblings().reader(
                KeyedEntryMerger,
                relation=None,
                params=None,
                ordering=("pk",),
            )

    def test_whole_prune_deletes_unkept_read_rows(self) -> None:
        """Does pruning a whole reader delete the rows it read that are not kept?"""
        relation = self.docket_a.docket_entries.all()
        reader = self.siblings_reader(relation)
        reader.rows(Q, ("pk",))
        kept = self.entries[0]

        reader.prune(relation, {kept.pk})

        self.assertEqual(
            list(self.docket_a.docket_entries.values_list("pk", flat=True)),
            [kept.pk],
        )
        self.assertEqual(
            self.docket_b.docket_entries.count(),
            1,
            "Rows outside the pool are out of scope.",
        )

    def test_whole_prune_reads_when_rows_never_ran(self) -> None:
        """Does pruning a whole reader that has not read yet still delete exactly the unkept rows?"""
        relation = self.docket_a.docket_entries.all()
        reader = self.siblings_reader(relation)
        kept = self.entries[1]

        reader.prune(relation, {kept.pk})

        self.assertEqual(
            list(self.docket_a.docket_entries.values_list("pk", flat=True)),
            [kept.pk],
        )

    def test_keyed_prune_excludes_without_reading(self) -> None:
        """Does pruning a keyed reader delete by exclusion without reading the pool first?"""
        relation = self.docket_a.docket_entries.all()
        reader = self.keyed_reader()
        kept = self.entries[2]

        with CaptureQueriesContext(connection) as queries:
            reader.prune(relation, {kept.pk})

        self.assertEqual(
            list(self.docket_a.docket_entries.values_list("pk", flat=True)),
            [kept.pk],
        )
        # The only `SELECT` of the entries is the one `QuerySet.delete()`
        # collects its rows with, so the pool is never read.
        self.assertEqual(
            sum(
                q["sql"].startswith('SELECT "search_docketentry"."id"')
                for q in queries
            ),
            1,
        )


class NumberedEntryMerger(Merger[dict[str, str], Any, DocketEntry]):
    """A docket entry whose number is scraped as text."""

    config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
        model=DocketEntry
    )
    match: ClassVar[Match] = Match(Key("entry_number"))

    entry_number: str = Scrape(dict)["number"]


class MatchDeclarationTest(SimpleTestCase):
    """Declaring match tiers and binding them to a merger."""

    def test_annotation_in_declared_pool_is_accepted(self) -> None:
        """Is an annotation the declared pool adds accepted in a term?"""
        Match(Key(Annotation("role") == Scrape(dict)["r"])).bind(
            KeyedEntryMerger
        )

    def test_bound_tier_ordering_ends_in_pk(self) -> None:
        """Does every tier's ordering end in `pk`, whether or not it has a `First`, leaving an ordering that already names `pk` or `-pk` as written?"""
        cases: dict[str, tuple[Key, tuple[str, ...]]] = {
            "no First": (Key("description"), ("pk",)),
            "First without pk": (
                Key(
                    "description",
                    ambiguous=First(),
                    ordering=("-date_created",),
                ),
                ("-date_created", "pk"),
            ),
            "First naming pk": (
                Key("description", ambiguous=First(), ordering=("pk",)),
                ("pk",),
            ),
            "First naming -pk": (
                Key("description", ambiguous=First(), ordering=("-pk",)),
                ("-pk",),
            ),
        }
        for name, (key, ordering) in cases.items():
            with self.subTest(name):
                bound = Match(key)
                bound.bind(KeyedEntryMerger)
                self.assertEqual(bound.tiers[0].ordering, ordering)

    def test_tier_ordering_is_that_of_the_first_a_narrow_chain_ends_in(
        self,
    ) -> None:
        """Does a tier take the ordering of the `First` ending its `Narrow` chain?"""
        bound = Match(
            Key(
                "description",
                ambiguous=Narrow(
                    Database(DocketEntry.entry_number)
                    == Scrape(dict)["number"],
                    ambiguous=First(),
                ),
                ordering=("-date_created",),
            )
        )
        bound.bind(KeyedEntryMerger)
        self.assertEqual(bound.tiers[0].ordering, ("-date_created", "pk"))

    def test_columns_include_stored_fields_and_orderings(self) -> None:
        """Are the columns every stored field of every term plus every ordering field?"""
        bound = Match(
            Key(
                "description",
                ambiguous=Narrow(
                    Database(DocketEntry.entry_number)
                    == Scrape(dict)["number"],
                    ambiguous=First(),
                ),
                ordering=("-date_created", "pk"),
            )
        )
        bound.bind(KeyedEntryMerger)
        self.assertEqual(
            bound.columns, {"description", "entry_number", "date_created"}
        )

    def test_shorthand_on_a_foreign_key_attname_binds_to_the_field(
        self,
    ) -> None:
        """Does a shorthand term named by a foreign key's attname bind to the foreign key, loading its column?"""
        bound = Match(Key("docket_id"))
        bound.bind(DocketIdEntryMerger)
        term = bound.tiers[0].terms[0]
        self.assertIs(term.field, DocketEntry._meta.get_field("docket"))
        self.assertIsInstance(term, ShorthandComparison)
        self.assertEqual(term.attribute, "docket_id")
        self.assertEqual(bound.columns, {"docket"})

    def test_outcomes(self) -> None:
        """Do tiers and narrows default to the outcomes the declaration documents, with `Fail` passed as a class turned into an instance wherever it is an outcome?"""
        bare = Key(missing=Fail(), duplicate=Fail())
        cases: dict[str, tuple[Any, Any]] = {
            "tier missing": (Key().missing, Next()),
            "tier ambiguous": (Key().ambiguous, Fail()),
            "tier duplicate": (Key().duplicate, Fail()),
            "narrow missing": (Narrow().missing, Fail()),
            "narrow ambiguous": (Narrow().ambiguous, Fail()),
            "bare Fail for missing": (bare.missing, Fail()),
            "bare Fail for duplicate": (bare.duplicate, Fail()),
        }
        for name, (outcome, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(outcome, expected)

    def test_bound_outcomes_are_carried(self) -> None:
        """Does a bound tier carry its outcomes, with a `Narrow` bound too?"""
        message = Fail()
        bound = Match(
            Key(
                "description",
                missing=Create(),
                ambiguous=Narrow(
                    Database(DocketEntry.entry_number)
                    == Scrape(dict)["number"],
                    missing=message,
                ),
                duplicate=Next(),
            )
        )
        bound.bind(KeyedEntryMerger)
        tier = bound.tiers[0]
        self.assertIs(type(tier.missing), Create)
        self.assertIs(type(tier.duplicate), Next)
        self.assertIsInstance(tier.ambiguous, Narrow)
        self.assertEqual(tier.ambiguous.missing, message)
        self.assertEqual(len(list(tier.chain_terms())), 1)
        self.assertEqual(len(tier.terms), 1)

    def test_keyed_pool_needs_a_bare_term(self) -> None:
        """Does a keyed pool reject a tier with no bare `Database` term, and a whole pool accept it?"""
        bound = Match(
            Key(
                Fn(operator.methodcaller("lower"))(
                    Database(DocketEntry.description)
                )
                == Scrape(dict)["d"]
            )
        )
        bound.bind(KeyedEntryMerger)
        self.assertTrue(bound.check_pool(Global()))
        self.assertTrue(bound.check_pool(Relatives()))
        self.assertFalse(bound.check_pool(Siblings()))

    def test_keyed_pool_accepts_bare_terms(self) -> None:
        """Is a tier with a shorthand term or a bare `Database` term accepted by a keyed pool?"""
        for name, key in {
            "shorthand": Key("description"),
            "explicit": Key(
                Database(DocketEntry.description) == Scrape(dict)["d"]
            ),
        }.items():
            with self.subTest(name):
                bound = Match(key)
                bound.bind(KeyedEntryMerger)
                self.assertEqual(bound.check_pool(Global()), [])

    def test_keyed_pool_reports_each_bare_less_tier(self) -> None:
        """Is there one error per tier without a bare term?"""
        bound = Match(
            Key(),
            Key("description"),
            Key(Constant(1) == Database(DocketEntry.entry_number)),
        )
        bound.bind(KeyedEntryMerger)
        self.assertEqual(len(bound.check_pool(Global())), 1)

    def test_shorthand_term_values(self) -> None:
        """Does the shorthand read the stored column and the merger's computed value, converted by the field?"""
        bound = Match(Key("entry_number"))
        bound.bind(NumberedEntryMerger)
        (term,) = bound.tiers[0].terms
        state = MergerState.Lookup(
            {"number": "5"}, None, {}, {"entry_number": "5"}
        )
        self.assertEqual(
            term.scraped_value(state),
            5,
        )
        self.assertEqual(term.stored_value(DocketEntry(entry_number=5)), 5)
        self.assertIsNotNone(term.field)
        self.assertIsInstance(term, ShorthandComparison)
        self.assertEqual(term.attribute, "entry_number")

    def test_explicit_term_values(self) -> None:
        """Does an explicit term evaluate each side against its own input?"""
        bound = Match(
            Key(
                Fn(operator.methodcaller("lower"))(
                    Database(DocketEntry.description)
                )
                == Fn(str.lower)(Scrape(dict)["d"])
            )
        )
        bound.bind(KeyedEntryMerger)
        (term,) = bound.tiers[0].terms
        state = MergerState.Lookup({"d": "AbC"}, None, {}, {"d": "AbC"})
        self.assertEqual(term.scraped_value(state), "abc")
        self.assertEqual(
            term.stored_value(DocketEntry(description="XyZ")), "xyz"
        )
        self.assertIsNone(term.field)
        self.assertIsInstance(term, VerboseComparison)

    def test_explicit_bare_term_converts_scraped_value(self) -> None:
        """Is the scraped side of a bare `Database` term converted by the stored field?"""
        bound = Match(
            Key(Database(DocketEntry.entry_number) == Scrape(dict)["n"])
        )
        bound.bind(KeyedEntryMerger)
        (term,) = bound.tiers[0].terms
        state = MergerState.Lookup({"n": "7"}, None, {}, {"n": "7"})
        self.assertEqual(term.scraped_value(state), 7)


class MatchEntryMerger(Merger[dict[str, Any], Any, DocketEntry]):
    """A docket entry with every field the match tests key on."""

    config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
        model=DocketEntry, reads=("date_created",)
    )

    description: str = Scrape(dict)["description"]
    entry_number: int | None = Scrape(dict)["number"]
    pacer_sequence_number: int | None = Scrape(dict)["pacer"]
    recap_sequence_number: str = Scrape(dict)["recap"]


class UuidDocumentMerger(Merger[dict[str, str], Any, FloridaDocument]):
    """A Florida document whose link UUID is scraped as text."""

    config: ClassVar[MergerConfig[FloridaDocument]] = MergerConfig(
        model=FloridaDocument
    )

    link_uuid: str = Scrape(dict)["uuid"]


def entry_scrape(
    description: str,
    number: int | None = None,
    pacer: int | None = None,
    recap: str = "",
) -> dict[str, Any]:
    """The scrape of a docket entry for `MatchEntryMerger`."""
    return {
        "description": description,
        "number": number,
        "pacer": pacer,
        "recap": recap,
    }


def matching[T: Merger](base: type[T], match: Match, pool: Pool) -> type[T]:
    """A subclass of `base` that matches by `match` in `pool`, for building a `MatchGroup` around an arbitrary match."""
    return cast(
        "type[T]",
        type(
            base.__name__,
            (base,),
            {"match": match, "pool": pool},
        ),
    )


POOLS: list[Pool] = [Siblings(), Relatives(docket=Ancestor(Docket))]


class MatchGroupTest(TestCase):
    """How a sibling group's rows are assigned tier by tier."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory.create()

    def matcher_errors(self) -> Any:
        """Capture the errors the matcher logs, which the test runner otherwise silences."""
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable)
        return self.assertLogs(
            "cl.corpus_importer.state.merger.match", "ERROR"
        )

    def test_missing_next_then_create(self) -> None:
        """Does a member matching no row create when every tier falls through?"""
        DocketEntryFactory.create(
            docket=self.docket, description="other", entry_number=1
        )

        match = Match(Key("description"), Key("entry_number"))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(
                    entry_scrape("absent", number=2), params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                self.assertIsInstance(
                    group.verdict(merger), MergerState.Create
                )

    def test_missing_fail(self) -> None:
        """Does `missing=Fail` fail the member with the tier's text and its key?"""
        pool = Siblings()
        entry_merger = matching(
            MatchEntryMerger, Match(Key("description", missing=Fail())), pool
        )
        group = MatchGroup(
            entry_merger,
            pool,
            relation=self.docket.docket_entries.all(),
            params=RelatedParams(None, parent=self.docket),
        )
        merger = entry_merger(entry_scrape("absent"), params=None)
        group.join(merger, cast("MergerState.Lookup", merger.state))

        verdict = group.verdict(merger)

        self.assertIsInstance(verdict, MergerState.Failed)
        self.assertEqual(verdict.result, MergeResult.failed("DocketEntry"))

    def test_unique_candidate_is_claimed(self) -> None:
        """Does a member with one candidate that nobody else has merge into it?"""
        row = DocketEntryFactory.create(docket=self.docket, description="only")
        DocketEntryFactory.create(docket=self.docket, description="other")

        match = Match(Key("description"))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(entry_scrape("only"), params=None)
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)
                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, row.pk)

    def test_ambiguous_create(self) -> None:
        """Does `ambiguous=Create` create instead of failing?"""
        DocketEntryFactory.create(docket=self.docket, description="twice")
        DocketEntryFactory.create(docket=self.docket, description="twice")

        match = Match(Key("description", ambiguous=Create()))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(entry_scrape("twice"), params=None)
                group.join(merger, cast("MergerState.Lookup", merger.state))

                self.assertIsInstance(
                    group.verdict(merger), MergerState.Create
                )

    def test_first_takes_ordering(self) -> None:
        """Does `First` take the first candidate in its ordering?"""
        older = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        newer = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )
        for row, year in ((older, 2020), (newer, 2021)):
            DocketEntry.objects.filter(pk=row.pk).update(
                date_created=datetime(year, 1, 1, tzinfo=UTC)
            )

        match = Match(
            Key(
                "description",
                ambiguous=First(),
                ordering=("-date_created",),
            )
        )

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(entry_scrape("twice"), params=None)
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)
                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, newer.pk)

    def test_later_tier_first_uses_its_own_ordering(self) -> None:
        """Does a later tier's `First` take the first row in its own ordering, not in the first tier's order?"""
        older = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        newer = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )
        for row, year in ((older, 2020), (newer, 2021)):
            DocketEntry.objects.filter(pk=row.pk).update(
                date_created=datetime(year, 1, 1, tzinfo=UTC)
            )

        match = Match(
            Key("entry_number"),
            Key(
                "description",
                ambiguous=First(),
                ordering=("-date_created",),
            ),
        )

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(
                    entry_scrape("twice", number=99), params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)
                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, newer.pk)

    def test_first_collision_next_creates_on_last_tier(self) -> None:
        """Do members `First` takes one row create when the last tier lets duplicates through?"""
        DocketEntryFactory.create(docket=self.docket, description="same")
        lowered = Fn(operator.methodcaller("lower"))
        match = Match(
            Key(
                lowered(Database(DocketEntry.description))
                == lowered(Scrape(dict)["description"]),
                ambiguous=First(),
                duplicate=Next(),
                ordering=("pk",),
            )
        )

        # A keyed pool cannot query a term that transforms its stored field.
        pool = Siblings()
        entry_merger = matching(MatchEntryMerger, match, pool)
        group = MatchGroup(
            entry_merger,
            pool,
            relation=self.docket.docket_entries.all(),
            params=RelatedParams(None, parent=self.docket),
        )
        mergers = [
            entry_merger(entry_scrape(description), params=None)
            for description in ("SAME", "same")
        ]
        for merger in mergers:
            group.join(merger, cast("MergerState.Lookup", merger.state))

        for merger in mergers:
            self.assertIsInstance(group.verdict(merger), MergerState.Create)

    def test_duplicate_fails_every_member(self) -> None:
        """Do members with one key all fail, with a single log line?"""
        DocketEntryFactory.create(docket=self.docket, description="shared")
        pool = Siblings()
        entry_merger = matching(
            MatchEntryMerger, Match(Key("description")), pool
        )
        group = MatchGroup(
            entry_merger,
            pool,
            relation=self.docket.docket_entries.all(),
            params=RelatedParams(None, parent=self.docket),
        )
        mergers = [
            entry_merger(entry_scrape("shared"), params=None),
            entry_merger(entry_scrape("shared"), params=None),
        ]
        for merger in mergers:
            group.join(merger, cast("MergerState.Lookup", merger.state))

        with self.matcher_errors() as logs:
            verdicts = [group.verdict(m) for m in mergers]

        self.assertIsInstance(verdicts[0], MergerState.Failed)
        self.assertIsInstance(verdicts[1], MergerState.Failed)
        self.assertIn("2 scrapes match 1 rows", verdicts[0].reason)
        self.assertIn("2 scrapes match 1 rows", verdicts[1].reason)
        self.assertEqual(len(logs.records), 1)

    def test_duplicate_next_sends_member_to_later_tier(self) -> None:
        """Does `duplicate=Next` on an earlier tier leave the duplicates to the tiers after it?"""
        first = DocketEntryFactory.create(
            docket=self.docket, description="shared", entry_number=1
        )
        second = DocketEntryFactory.create(
            docket=self.docket, description="shared", entry_number=2
        )

        match = Match(
            Key("description", duplicate=Next()),
            Key("entry_number"),
        )

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(
                        entry_scrape("shared", number=1), params=None
                    ),
                    entry_merger(
                        entry_scrape("shared", number=2), params=None
                    ),
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                verdicts = [group.verdict(m) for m in mergers]
                self.assertIsInstance(verdicts[0], MergerState.Update)
                self.assertIsInstance(verdicts[1], MergerState.Update)
                self.assertEqual(verdicts[0].instance.pk, first.pk)
                self.assertEqual(verdicts[1].instance.pk, second.pk)

    def test_tier_priority_across_group(self) -> None:
        """Does a match in an earlier tier beat one in a later tier whatever the order of the members?"""
        row = DocketEntryFactory.create(
            docket=self.docket, description="d", entry_number=1
        )
        by_number = entry_scrape("a", number=1)
        by_description = entry_scrape("d", number=2)
        match = Match(Key("entry_number"), Key("description"))

        for name, scrapes, expected in (
            (
                "number first",
                [by_number, by_description],
                [row.pk, None],
            ),
            (
                "description first",
                [by_description, by_number],
                [None, row.pk],
            ),
        ):
            for pool in POOLS:
                with self.subTest(f"{name}, {type(pool).__name__}"):
                    entry_merger = matching(MatchEntryMerger, match, pool)
                    group = MatchGroup(
                        entry_merger,
                        pool,
                        relation=self.docket.docket_entries.all(),
                        params=RelatedParams(None, parent=self.docket),
                    )
                    mergers = [entry_merger(s, params=None) for s in scrapes]
                    for merger in mergers:
                        group.join(
                            merger, cast("MergerState.Lookup", merger.state)
                        )

                    for merger, pk in zip(mergers, expected, strict=True):
                        verdict = group.verdict(merger)
                        if pk is None:
                            self.assertIsInstance(verdict, MergerState.Create)
                            continue
                        self.assertIsInstance(verdict, MergerState.Update)
                        self.assertEqual(verdict.instance.pk, pk)

    def test_failed_member_candidates_unavailable_later(self) -> None:
        """Are the rows a failed member could have matched kept from the tiers after its failure?"""
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )

        match = Match(Key("description"), Key("entry_number"))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(entry_scrape("twice", number=7), params=None),
                    entry_merger(entry_scrape("other", number=1), params=None),
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                failed, created = (group.verdict(m) for m in mergers)

                self.assertIsInstance(failed, MergerState.Failed)
                self.assertIn("1 scrapes match 2 rows", failed.reason)
                self.assertIsInstance(created, MergerState.Create)

    def test_next_leaves_candidates_available(self) -> None:
        """Are the rows of a member leaving by `Next` still offered to later tiers?"""
        first = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )

        match = Match(
            Key("description", ambiguous=Next()),
            Key("entry_number"),
        )

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(
                    entry_scrape("twice", number=1), params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)
                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, first.pk)

    def test_narrow_separates_members(self) -> None:
        """Do members sharing a tier key but differing on a narrowed term each claim their row?"""
        first = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        second = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )

        match = Match(Key("description", ambiguous=Narrow("entry_number")))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(entry_scrape("twice", number=2), params=None),
                    entry_merger(entry_scrape("twice", number=1), params=None),
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                verdicts = [group.verdict(m) for m in mergers]
                self.assertIsInstance(verdicts[0], MergerState.Update)
                self.assertIsInstance(verdicts[1], MergerState.Update)
                self.assertEqual(verdicts[0].instance.pk, second.pk)
                self.assertEqual(verdicts[1].instance.pk, first.pk)

    def test_narrow_failure_key_includes_narrowed_terms(self) -> None:
        """Does the key of a failure after a `Narrow` carry the narrowed terms' values?"""
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )

        match = Match(Key("description", ambiguous=Narrow("entry_number")))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(
                    entry_scrape("twice", number=1), params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)

                self.assertIsInstance(verdict, MergerState.Failed)
                self.assertIn(
                    "DocketEntry.entry_number == entry_number", verdict.reason
                )

    def test_duplicate_stops_contesting_rows_a_narrow_rules_out(self) -> None:
        """Does a duplicate leave a row to another member once a `Narrow` term rules the row out for it?"""
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        second = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )

        match = Match(Key("description", ambiguous=Narrow("entry_number")))

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(entry_scrape("twice", number=1), params=None),
                    entry_merger(entry_scrape("twice", number=1), params=None),
                    entry_merger(entry_scrape("twice", number=2), params=None),
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                *failed, updated = (group.verdict(m) for m in mergers)

                for verdict in failed:
                    self.assertIsInstance(verdict, MergerState.Failed)
                    self.assertIn("2 scrapes match 1 rows", verdict.reason)
                self.assertIsInstance(updated, MergerState.Update)
                self.assertEqual(updated.instance.pk, second.pk)

    def test_duplicate_takes_only_the_rows_its_narrow_chain_leaves(
        self,
    ) -> None:
        """Does a failed duplicate keep later tiers from the rows its `Narrow` left it, and no others?"""
        DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=1
        )
        second = DocketEntryFactory.create(
            docket=self.docket, description="twice", entry_number=2
        )

        match = Match(
            Key("description", ambiguous=Narrow("entry_number")),
            Key("entry_number"),
        )

        for pool in POOLS:
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(entry_scrape("twice", number=1), params=None),
                    entry_merger(entry_scrape("twice", number=1), params=None),
                    entry_merger(entry_scrape("other", number=2), params=None),
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                *failed, updated = (group.verdict(m) for m in mergers)

                for verdict in failed:
                    self.assertIsInstance(verdict, MergerState.Failed)
                    self.assertIn("2 scrapes match 1 rows", verdict.reason)
                self.assertIsInstance(updated, MergerState.Update)
                self.assertEqual(updated.instance.pk, second.pk)

    def test_nested_narrow_chain(self) -> None:
        """Does each branch of a `Narrow` chained through two more reach its outcome?"""
        by_number = Narrow("entry_number", missing=Create())
        by_raw = Narrow(
            "pacer_sequence_number", missing=Create(), ambiguous=by_number
        )
        match = Match(
            Key("recap_sequence_number", "description", ambiguous=by_raw)
        )

        for pool in POOLS:
            entry_merger = matching(MatchEntryMerger, match, pool)

            def make_group(docket: Docket):
                return MatchGroup(
                    entry_merger,
                    pool,
                    relation=docket.docket_entries.all(),
                    params=RelatedParams(None, parent=docket),
                )

            def init_merger(
                description: str, number: int, pacer: int
            ) -> MatchEntryMerger:
                return entry_merger(
                    entry_scrape(
                        description, number=number, pacer=pacer, recap="r"
                    ),
                    params=None,
                )

            def create_entry(
                docket: Docket, description: str, number: int, pacer: int
            ) -> DocketEntry:
                return docket.docket_entries.create(
                    description=description,
                    entry_number=number,
                    pacer_sequence_number=pacer,
                    recap_sequence_number="r",
                )

            with self.subTest(type(pool).__name__):
                with self.subTest("one row"):
                    docket = DocketFactory.create()
                    stored = create_entry(docket, "a", 1, 1)
                    group = make_group(docket)
                    merger = init_merger("a", number=9, pacer=9)
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                    verdict = group.verdict(merger)
                    self.assertIsInstance(verdict, MergerState.Update)
                    self.assertEqual(verdict.instance.pk, stored.pk)

                with self.subTest("separated by raw type"):
                    docket = DocketFactory.create()
                    create_entry(docket, "b", 1, 1)
                    target = create_entry(docket, "b", 2, 1)
                    group = make_group(docket)
                    merger = init_merger("b", number=2, pacer=1)
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                    verdict = group.verdict(merger)
                    self.assertIsInstance(verdict, MergerState.Update)
                    self.assertEqual(verdict.instance.pk, target.pk)

                with self.subTest("no raw type matches"):
                    docket = DocketFactory.create()
                    create_entry(docket, "c", 1, 1)
                    create_entry(docket, "c", 2, 1)
                    group = make_group(docket)
                    merger = init_merger("c", number=3, pacer=1)
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                    self.assertIsInstance(
                        group.verdict(merger), MergerState.Create
                    )

                with self.subTest("separated by number"):
                    docket = DocketFactory.create()
                    create_entry(docket, "d", 1, 1)
                    target = create_entry(docket, "d", 1, 2)
                    create_entry(docket, "d", 2, 1)
                    group = make_group(docket)
                    merger = init_merger("d", number=1, pacer=2)
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                    verdict = group.verdict(merger)
                    self.assertIsInstance(verdict, MergerState.Update)
                    self.assertEqual(verdict.instance.pk, target.pk)

                with self.subTest("no number matches"):
                    docket = DocketFactory.create()
                    create_entry(docket, "e", 1, 1)
                    create_entry(docket, "e", 1, 2)
                    group = make_group(docket)
                    merger = init_merger("e", number=1, pacer=9)
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                    self.assertIsInstance(
                        group.verdict(merger), MergerState.Create
                    )

                with self.subTest("equal on every term to several rows"):
                    docket = DocketFactory.create()
                    create_entry(docket, "f", 1, 1)
                    create_entry(docket, "f", 1, 1)
                    group = make_group(docket)
                    merger = init_merger("f", number=1, pacer=1)
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                    self.assertIsInstance(
                        group.verdict(merger), MergerState.Failed
                    )

                with self.subTest("members equal on every term"):
                    docket = DocketFactory.create()
                    create_entry(docket, "g", 1, 1)
                    group = make_group(docket)
                    mergers = [
                        init_merger("g", number=1, pacer=1),
                        init_merger("g", number=1, pacer=1),
                    ]
                    for merger in mergers:
                        group.join(
                            merger, cast("MergerState.Lookup", merger.state)
                        )
                    for merger in mergers:
                        self.assertIsInstance(
                            group.verdict(merger), MergerState.Failed
                        )

    def test_none_key_matches_null_row(self) -> None:
        """Does a scraped `None` match the row with a null value, through a null query for a keyed pool?"""
        row = DocketEntryFactory.create(
            docket=self.docket, description="x", entry_number=None
        )
        DocketEntryFactory.create(
            docket=self.docket, description="x", entry_number=5
        )
        match = Match(Key("entry_number"))

        for pool in (Siblings(), Global()):
            with self.subTest(type(pool).__name__):
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                merger = entry_merger(
                    entry_scrape("x", number=None), params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)

                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, row.pk)

    def test_joined_rows_collapse_by_pk(self) -> None:
        """Is a stored party that a pool reads once for each of its roles one candidate, not an ambiguity?"""
        docket = DocketFactory.create()
        party = PartyFactory.create(name="Two Roles", docket=docket)
        PartyTypeFactory.create(docket=docket, party=party, name="Appellant")
        PartyTypeFactory.create(docket=docket, party=party, name="Respondent")
        params = RelatedParams(None, parent=docket)
        reader = PARTY_POOL.reader(
            PartyPoolMerger, relation=None, params=params, ordering=("pk",)
        )
        self.assertEqual(
            len(reader.rows(Q, ("pk",))),
            2,
            "The pool reads one row for each of the party's roles.",
        )
        merger_class = matching(
            PartyPoolMerger, Match(Key("name")), PARTY_POOL
        )
        group = MatchGroup(
            merger_class, PARTY_POOL, relation=None, params=params
        )
        merger = merger_class({"name": "Two Roles"}, params=None)
        group.join(merger, cast("MergerState.Lookup", merger.state))

        verdict = group.verdict(merger)

        self.assertIsInstance(verdict, MergerState.Update)
        self.assertEqual(verdict.instance.pk, party.pk)

    def test_party_matches_by_any_of_its_roles(self) -> None:
        """Does a stored party holding two roles on a docket match a scraped party with either role, though another stored party shares its name?"""
        docket = DocketFactory.create()
        both = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=both, name="Child")
        PartyTypeFactory.create(docket=docket, party=both, name="Respondent")
        other = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=other, name="Appellant")
        params = RelatedParams(None, parent=docket)
        merger_class = matching(
            PartyPoolMerger,
            Match(
                Key(
                    "name",
                    Annotation("role") == Scrape(dict)["role"],
                    ambiguous=First(),
                ),
                Key("name", ambiguous=Fail(), duplicate=Next()),
            ),
            PARTY_POOL,
        )

        for role in ("Child", "Respondent"):
            with self.subTest(role):
                group = MatchGroup(
                    merger_class, PARTY_POOL, relation=None, params=params
                )
                merger = merger_class(
                    {"name": "A. R.", "role": role}, params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)

                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, both.pk)

    def test_roles_of_one_party_are_not_claimed_twice(self) -> None:
        """Do two scraped parties, each matching a different role of one stored party, compete for that party rather than both updating it?"""
        docket = DocketFactory.create()
        both = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=both, name="Child")
        PartyTypeFactory.create(docket=docket, party=both, name="Respondent")
        params = RelatedParams(None, parent=docket)
        merger_class = matching(
            PartyPoolMerger,
            Match(
                Key(
                    "name",
                    Annotation("role") == Scrape(dict)["role"],
                    ambiguous=First(),
                ),
            ),
            PARTY_POOL,
        )
        group = MatchGroup(
            merger_class, PARTY_POOL, relation=None, params=params
        )
        mergers = [
            merger_class({"name": "A. R.", "role": role}, params=None)
            for role in ("Child", "Respondent")
        ]
        for merger in mergers:
            group.join(merger, cast("MergerState.Lookup", merger.state))

        for merger in mergers:
            self.assertIsInstance(group.verdict(merger), MergerState.Failed)

    def test_scrape_takes_only_rows_matching_its_own_values(self) -> None:
        """Does a scraped party take only a stored party holding its role, though that party shares another role with an older party of the same name?"""
        docket = DocketFactory.create()
        older = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=older, name="Respondent")
        newer = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=newer, name="Child")
        PartyTypeFactory.create(docket=docket, party=newer, name="Respondent")
        params = RelatedParams(None, parent=docket)
        merger_class = matching(
            PartyPoolMerger,
            Match(
                Key(
                    "name",
                    Annotation("role") == Scrape(dict)["role"],
                    ambiguous=First(),
                ),
            ),
            PARTY_POOL,
        )
        group = MatchGroup(
            merger_class, PARTY_POOL, relation=None, params=params
        )
        merger = merger_class({"name": "A. R.", "role": "Child"}, params=None)
        group.join(merger, cast("MergerState.Lookup", merger.state))

        verdict = group.verdict(merger)

        self.assertIsInstance(verdict, MergerState.Update)
        self.assertEqual(verdict.instance.pk, newer.pk)

    def test_narrow_sees_every_role_of_a_party(self) -> None:
        """Does a narrowing on role match a scraped party to a stored party by any of that party's roles?"""
        docket = DocketFactory.create()
        both = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=both, name="Child")
        PartyTypeFactory.create(docket=docket, party=both, name="Respondent")
        other = Party.objects.create(name="A. R.")
        PartyTypeFactory.create(docket=docket, party=other, name="Appellant")
        params = RelatedParams(None, parent=docket)
        merger_class = matching(
            PartyPoolMerger,
            Match(
                Key(
                    "name",
                    ambiguous=Narrow(
                        Annotation("role") == Scrape(dict)["role"]
                    ),
                ),
            ),
            PARTY_POOL,
        )

        for role in ("Child", "Respondent"):
            with self.subTest(role):
                group = MatchGroup(
                    merger_class, PARTY_POOL, relation=None, params=params
                )
                merger = merger_class(
                    {"name": "A. R.", "role": role}, params=None
                )
                group.join(merger, cast("MergerState.Lookup", merger.state))

                verdict = group.verdict(merger)

                self.assertIsInstance(verdict, MergerState.Update)
                self.assertEqual(verdict.instance.pk, both.pk)

    def test_keyed_pool_reads_only_claimed_rows(self) -> None:
        """Does a keyed pool load only the rows a tier's scraped values can match, rather than every row in the pool?"""
        claimed = DocketEntryFactory.create(
            docket=self.docket, description="claimed"
        )
        for n in range(3):
            DocketEntryFactory.create(
                docket=self.docket, description=f"other {n}"
            )
        pool = Global()
        merger_class = matching(
            MatchEntryMerger, Match(Key("description")), pool
        )
        group = MatchGroup(merger_class, pool, relation=None, params=None)
        merger = merger_class(entry_scrape("claimed"), params=None)
        group.join(merger, cast("MergerState.Lookup", merger.state))
        loaded: list[Any] = []

        def record(
            sender: type[Model], instance: Model, **kwargs: Any
        ) -> None:
            loaded.append(instance.pk)

        post_init.connect(record, sender=DocketEntry)
        self.addCleanup(post_init.disconnect, record, sender=DocketEntry)

        verdict = group.verdict(merger)

        self.assertIsInstance(verdict, MergerState.Update)
        self.assertEqual(loaded, [claimed.pk])

    def test_relation_params_are_part_of_the_key(self) -> None:
        """Do members whose relation params differ match the rows of their own parent, however alike their scrapes?"""
        other = DocketFactory.create()
        mine = self.docket.docket_entries.create(description="same")
        theirs = other.docket_entries.create(description="same")
        pool = Global()
        merger_class = matching(
            MatchEntryMerger, Match(Key("description")), pool
        )
        group = MatchGroup(merger_class, pool, relation=None, params=None)
        mergers = [
            merger_class(
                entry_scrape("same"),
                params=RelatedParams(
                    None, parent=self.docket, parent_name="docket"
                ),
            ),
            merger_class(
                entry_scrape("same"),
                params=RelatedParams(None, parent=other, parent_name="docket"),
            ),
        ]
        for merger in mergers:
            group.join(merger, cast("MergerState.Lookup", merger.state))

        verdicts = [group.verdict(m) for m in mergers]
        self.assertIsInstance(verdicts[0], MergerState.Update)
        self.assertIsInstance(verdicts[1], MergerState.Update)
        self.assertEqual(verdicts[0].instance.pk, mine.pk)
        self.assertEqual(verdicts[1].instance.pk, theirs.pk)

    def test_keyed_query_count_is_fixed(self) -> None:
        """Does a keyed pool cost one query per tier whatever the number of members?"""
        match = Match(Key("description"), Key("entry_number"))
        for count in (1, 10):
            with self.subTest(count):
                pool = Relatives(docket=Ancestor(Docket))
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(
                        entry_scrape(f"absent {n}", number=n), params=None
                    )
                    for n in range(count)
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                with self.assertNumQueries(2):
                    verdicts = [group.verdict(m) for m in mergers]

                for verdict in verdicts:
                    self.assertIsInstance(verdict, MergerState.Create)

    def test_keyed_tier_without_unassigned_members_is_not_queried(
        self,
    ) -> None:
        """Does a keyed pool go unread by tiers that every member has already left?"""
        DocketEntryFactory.create(docket=self.docket, description="found")
        pool = Relatives(docket=Ancestor(Docket))
        entry_merger = matching(
            MatchEntryMerger,
            Match(Key("description"), Key("entry_number")),
            pool,
        )
        group = MatchGroup(
            entry_merger,
            pool,
            relation=self.docket.docket_entries.all(),
            params=RelatedParams(None, parent=self.docket),
        )
        merger = entry_merger(entry_scrape("found"), params=None)
        group.join(merger, cast("MergerState.Lookup", merger.state))

        with self.assertNumQueries(1):
            group.verdict(merger)

    def test_whole_query_count_is_fixed(self) -> None:
        """Does a whole pool cost one query whatever the number of members and tiers?"""
        match = Match(
            Key("description"),
            Key(
                "entry_number",
                ambiguous=First(),
                ordering=("-date_created",),
            ),
            Key("pacer_sequence_number"),
        )
        pool = Siblings()
        entry_merger = matching(MatchEntryMerger, match, pool)
        for count in (1, 10):
            with self.subTest(count):
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [
                    entry_merger(
                        entry_scrape(f"absent {n}", number=n, pacer=n),
                        params=None,
                    )
                    for n in range(count)
                ]
                for merger in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )

                with self.assertNumQueries(1):
                    verdicts = [group.verdict(m) for m in mergers]

                for verdict in verdicts:
                    self.assertIsInstance(verdict, MergerState.Create)

    def test_result_ignores_member_order(self) -> None:
        """Does every order of the members give each scrape the same verdict?"""
        first = self.docket.docket_entries.create(
            description="d", entry_number=1
        )
        second = self.docket.docket_entries.create(
            description="d", entry_number=2
        )
        scrapes = [
            (entry_scrape("z", number=1), first.pk),
            (entry_scrape("d", number=3), second.pk),
            (entry_scrape("e", number=4), None),
        ]
        match = Match(
            Key("entry_number"),
            Key(
                "description",
                ambiguous=First(),
                ordering=("pk",),
            ),
        )

        for order in permutations(scrapes):
            with self.subTest([s["number"] for s, _ in order]):
                pool = Siblings()
                entry_merger = matching(MatchEntryMerger, match, pool)
                group = MatchGroup(
                    entry_merger,
                    pool,
                    relation=self.docket.docket_entries.all(),
                    params=RelatedParams(None, parent=self.docket),
                )
                mergers = [(entry_merger(s, params=None), e) for s, e in order]
                for merger, _ in mergers:
                    group.join(
                        merger, cast("MergerState.Lookup", merger.state)
                    )
                for scrape, (merger, pk) in zip(order, mergers, strict=True):
                    verdict = group.verdict(merger)
                    if pk is None:
                        self.assertIsInstance(verdict, MergerState.Create)
                        continue
                    self.assertIsInstance(verdict, MergerState.Update)
                    self.assertEqual(verdict.instance.pk, pk)

    def test_prune_delegates_to_the_reader(self) -> None:
        """Does the group delete the relation's rows that were not kept?"""
        kept = self.docket.docket_entries.create(description="kept")
        self.docket.docket_entries.create(description="stale")
        relation = self.docket.docket_entries.all()
        pool = Siblings()
        group = MatchGroup(
            matching(MatchEntryMerger, Match(Key("description")), pool),
            pool,
            relation=self.docket.docket_entries.all(),
            params=RelatedParams(None, parent=self.docket),
        )

        group.reader.prune(relation, {kept.pk})

        self.assertEqual(
            list(self.docket.docket_entries.values_list("pk", flat=True)),
            [kept.pk],
        )

    def test_reads_the_pool_in_the_first_tiers_order(self) -> None:
        """Does a group's reader order rows by the first tier's ordering, ending in pk?"""
        older = self.docket.docket_entries.create(
            description="twice", entry_number=1
        )
        newer = self.docket.docket_entries.create(
            description="twice", entry_number=2
        )
        older.date_created = datetime(2020, 1, 1, tzinfo=UTC)
        older.save()
        newer.date_created = datetime(2021, 1, 1, tzinfo=UTC)
        newer.save()
        pool = Relatives(docket=Ancestor(Docket))
        merger = matching(
            MatchEntryMerger,
            Match(
                Key(
                    "description",
                    ambiguous=First(),
                    ordering=("-date_created",),
                )
            ),
            pool,
        )

        group = MatchGroup(
            merger,
            pool,
            relation=None,
            params=RelatedParams(None, parent=self.docket),
        )
        member = merger(entry_scrape("twice"), params=None)
        group.join(member, cast("MergerState.Lookup", member.state))

        verdict = group.verdict(member)
        self.assertIsInstance(verdict, MergerState.Update)
        self.assertEqual(verdict.instance.pk, newer.pk)

    def test_accepts_the_match_of_a_merger_that_overrides_lookup(
        self,
    ) -> None:
        """Does starting a group leave the match of a merger that overrides `lookup` unchecked, since the merger never matches by it?"""

        class OverridingEntryMerger(MatchEntryMerger):
            match = Match(
                Key(
                    Fn(operator.methodcaller("lower"))(
                        Database(DocketEntry.description)
                    )
                    == Scrape(dict)["description"]
                )
            )

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, DocketEntry]
            ) -> MergerState.LookupOutput[Any, Any, DocketEntry]:
                return state.create()

        MatchGroup(OverridingEntryMerger, Global(), relation=None, params=None)


class MatchDeclarationWiringTest(SimpleTestCase):
    """How a merger's declared pool and match are bound when its class is defined."""

    def test_declared_pool_and_match_are_inherited_independently(self) -> None:
        """Does a subclass that overrides only its match keep its base's pool, and one that overrides only its pool keep its base's match?"""

        class BaseEntryMerger(Merger[dict[str, str], Any, DocketEntry]):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            pool = Relatives(docket=Ancestor(Docket))
            match = Match(Key("description"))

            description: str = Scrape(dict)["description"]

        class OrderedEntryMerger(BaseEntryMerger):
            match = Match(
                Key(
                    "description",
                    ambiguous=First(),
                    ordering=("-pk",),
                )
            )

        class SiblingEntryMerger(BaseEntryMerger):
            pool = Siblings()

        self.assertIs(OrderedEntryMerger.pool, BaseEntryMerger.pool)
        self.assertIsNot(OrderedEntryMerger.match, BaseEntryMerger.match)
        self.assertEqual(OrderedEntryMerger.match.tiers[0].ordering, ("-pk",))
        self.assertEqual(
            SiblingEntryMerger.match.tiers, BaseEntryMerger.match.tiers
        )
        self.assertIsNot(SiblingEntryMerger.pool, BaseEntryMerger.pool)
        self.assertEqual(BaseEntryMerger.match.tiers[0].ordering, ("pk",))

    def test_invalid_match_fails_class_definition(self) -> None:
        """Is a match naming a field its merger does not compute refused when the merger is defined, naming the problem?"""
        with self.assertRaisesRegex(TypeError, "nope"):

            class BadEntryMerger(Merger[dict[str, str], Any, DocketEntry]):
                config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                    model=DocketEntry
                )

                match = Match(Key("nope"))

    def test_keyed_declared_pool_without_bare_term_fails_class_definition(
        self,
    ) -> None:
        """Is a merger declaring a keyed pool refused when one of its tiers has no term comparing a stored field directly?"""
        with self.assertRaisesRegex(TypeError, "keyed pool needs a term"):

            class TermlessEntryMerger(
                Merger[dict[str, str], Any, DocketEntry]
            ):
                config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                    model=DocketEntry
                )

                pool = Global()

    def test_keyed_declared_pool_is_not_checked_when_lookup_is_overridden(
        self,
    ) -> None:
        """Is a merger that overrides `lookup` left unchecked against the pool it declares, since it never matches by its match?"""

        class OverridingEntryMerger(Merger[dict[str, str], Any, DocketEntry]):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            pool = Global()

            @override
            def lookup(
                self, state: MergerState.Lookup[Any, Any, DocketEntry]
            ) -> MergerState.LookupOutput[Any, Any, DocketEntry]:
                return state.create()

    def test_keyed_default_pool_without_bare_term_fails_relation_validation(
        self,
    ) -> None:
        """Is a many-to-many with a through merger refused when its related merger, which defaults to a keyed pool, has a tier with no term comparing a stored field directly?"""

        class LowerNamePartyMerger(
            Merger[dict[str, str], RelatedParams[None], Party]
        ):
            config: ClassVar[MergerConfig[Party]] = MergerConfig(model=Party)

            match = Match(
                Key(
                    Fn(operator.methodcaller("lower"))(Database(Party.name))
                    == Scrape(dict)["name"]
                )
            )

            name: str = Scrape(dict)["name"]

        class SiblingNamePartyMerger(LowerNamePartyMerger):
            pool = Siblings()

        class TypeMerger(
            Merger[dict[str, str], ThroughParameters[None], PartyType]
        ):
            config: ClassVar[MergerConfig[PartyType]] = MergerConfig(
                model=PartyType
            )

            name: str = Scrape(dict)["type"]

        with self.assertRaisesRegex(
            TypeError, "parties: LowerNamePartyMerger.*keyed pool needs a term"
        ):

            class ThroughDocketMerger(Merger[dict[str, Any], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                parties: list[Party] = ManyToManyRelation(
                    LowerNamePartyMerger,
                    Scrape(dict)["parties"],
                    TypeMerger,
                )

        with self.subTest("a declared pool is accepted"):

            class SiblingThroughDocketMerger(
                Merger[dict[str, Any], None, Docket]
            ):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                parties: list[Party] = ManyToManyRelation(
                    SiblingNamePartyMerger,
                    Scrape(dict)["parties"],
                    TypeMerger,
                )

        with self.subTest("no through merger reads the relation whole"):

            class PlainDocketMerger(Merger[dict[str, Any], None, Docket]):
                config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                    model=Docket
                )

                parties: list[Party] = ManyToManyRelation(
                    LowerNamePartyMerger, Scrape(dict)["parties"]
                )

    def test_config_fields_include_match_columns(self) -> None:
        """Does a field a match orders by get loaded although no spec uses it?"""

        class OrderedEntryMerger(Merger[dict[str, str], Any, DocketEntry]):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            match = Match(
                Key(
                    "description",
                    ambiguous=First(),
                    ordering=("date_created",),
                )
            )

            description: str = Scrape(dict)["description"]

        class PlainEntryMerger(OrderedEntryMerger):
            match = Match(Key("description"))

        self.assertIn("date_created", OrderedEntryMerger.config.fields)
        self.assertNotIn("date_created", PlainEntryMerger.config.fields)

    def test_prefetch_follows_pool(self) -> None:
        """Is a one-to-many relation prefetched only when its merger reads the parent's relation, as a siblings pool does?"""

        class SiblingEntryMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            match = Match(Key("description"))

            description: str = Scrape(dict)["description"]

        class RelativeEntryMerger(SiblingEntryMerger):
            pool = Relatives(docket=Ancestor(Docket))

        for child, prefetched in (
            (SiblingEntryMerger, True),
            (RelativeEntryMerger, False),
        ):
            with self.subTest(child.__name__):

                class TestMerger(Merger[dict[str, Any], None, Docket]):
                    config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                        model=Docket
                    )

                    docket_entries: list[DocketEntry] = OneToManyRelation(
                        child, Scrape(dict)["entries"]
                    )

                spec = TestMerger.config.registry.one_to_many["docket_entries"]
                self.assertEqual(
                    [p.prefetch_to for p in spec.prefetch],
                    ["docket_entries"] if prefetched else [],
                )


class MatchWiringTest(TestCase):
    """How mergers match their children through the pool and match they declare."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory.create()

    def test_prefetch_carries_pool_annotations(self) -> None:
        """Are the rows prefetched for a siblings pool annotated as the pool says, so a term reading the annotation works on them?"""
        DocketEntryFactory.create(docket=self.docket, description="Labelled")

        class LabelledEntryMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            pool = Siblings().annotate(label=F("description"))
            match = Match(Key("description"))

            description: str = Scrape(dict)["description"]

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            docket_entries: list[DocketEntry] = OneToManyRelation(
                LabelledEntryMerger, Scrape(dict)["entries"]
            )

        docket = Docket.objects.prefetch_related(
            *TestMerger.config.registry.prefetch
        ).get(pk=self.docket.pk)

        with self.assertNumQueries(0):
            [entry] = docket.docket_entries.all()
        self.assertEqual(cast("Any", entry).label, "Labelled")

    def test_replace_prune_by_exclusion_for_keyed_pool(self) -> None:
        """Does REPLACE delete a relation's unkept rows by exclusion, without reading them, when the children are matched in a keyed pool?"""
        keep = DocketEntryFactory.create(
            docket=self.docket, description="Keep globally"
        )
        stale = DocketEntryFactory.create(
            docket=self.docket, description="Stale globally"
        )

        class GlobalEntryMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            pool = Global()
            match = Match(Key("description"))

            description: str = Scrape(dict)["description"]

        class TestMerger(Merger[dict[str, Any], None, Docket]):
            config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)

            docket_entries: list[DocketEntry] = OneToManyRelation(
                GlobalEntryMerger, Scrape(dict)["entries"]
            )

        with CaptureQueriesContext(connection) as queries:
            result = TestMerger(
                {"entries": [{"description": "Keep globally"}]},
                params=None,
                existing=Update(self.docket),
            ).merge()

        self.assertTrue(result.success, result.failures)
        self.assertEqual(
            list(self.docket.docket_entries.values_list("pk", flat=True)),
            [keep.pk],
        )
        self.assertFalse(DocketEntry.objects.filter(pk=stale.pk).exists())
        # One `SELECT` of the entries finds the kept row by its key; the only
        # other is the deletion collecting the rows to delete, which names the
        # kept rows it excludes.
        selects = [
            q["sql"]
            for q in queries
            if q["sql"].startswith('SELECT "search_docketentry"."id"')
        ]
        self.assertEqual(len(selects), 2, selects)
        self.assertIn("NOT", selects[1])

    def test_group_without_lookup_members_reads_nothing(self) -> None:
        """Does a relation whose children are all invalid run no pool query and prune nothing, whichever pool its merger has?"""
        stale = DocketEntryFactory.create(
            docket=self.docket, description="Stale"
        )

        class SiblingEntryMerger(
            Merger[dict[str, str], RelatedParams[None], DocketEntry]
        ):
            config: ClassVar[MergerConfig[DocketEntry]] = MergerConfig(
                model=DocketEntry
            )

            match = Match(Key("description"))

            description: str = Scrape(dict)["description"]

            @staticmethod
            def validator(scrape: dict[str, str]) -> bool:
                return False

        class GlobalEntryMerger(SiblingEntryMerger):
            pool = Global()

        for child in (SiblingEntryMerger, GlobalEntryMerger):
            with self.subTest(child.__name__):

                class TestMerger(Merger[dict[str, Any], None, Docket]):
                    config: ClassVar[MergerConfig[Docket]] = MergerConfig(
                        model=Docket
                    )

                    docket_entries: list[DocketEntry] = OneToManyRelation(
                        child, Scrape(dict)["entries"]
                    )

                merger = TestMerger(
                    {"entries": [{"description": "A"}, {"description": "B"}]},
                    params=None,
                    existing=Update(self.docket),
                )
                with self.assertNumQueries(0):
                    result = merger.merge()

                self.assertEqual(
                    result.failures, {"DocketEntry": [None, None]}
                )
                self.assertTrue(
                    DocketEntry.objects.filter(pk=stale.pk).exists()
                )
