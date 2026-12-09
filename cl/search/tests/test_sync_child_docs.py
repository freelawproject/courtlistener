"""Tests for the sync_child_docs command (#7965)."""

import datetime
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.db.models import Model
from elasticsearch.dsl import Document, connections

from cl.lib.redis_utils import get_redis_interface
from cl.people_db.factories import PersonFactory
from cl.search.documents import (
    ES_CHILD_ID,
    ESRECAPDocument,
    OpinionClusterDocument,
    OpinionDocument,
)
from cl.search.es_docket_sources import ALL_ES_SOURCES
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
    RECAPDocumentFactory,
    ScotusDocketMetadataFactory,
    SCOTUSDocumentFactory,
)
from cl.search.management.commands.sync_child_docs import (
    DOCKET_FIELDS_MAPS,
    OPINION_FIELDS_MAP,
    compose_redis_key,
)
from cl.search.models import (
    SEARCH_TYPES,
    Docket,
    DocketEntry,
    OpinionCluster,
    RECAPDocument,
)
from cl.search.signals import (
    recap_document_field_mapping,
    scotus_document_field_mapping,
)
from cl.search.tasks import update_children_docs_by_query
from cl.tests.cases import ESIndexTestCase, SimpleTestCase, TestCase

COMMAND = "cl.search.management.commands.sync_child_docs"

# Every kind of value the children copy: text, dates, judge IDs and names.
DOCKET_VALUES = {
    "case_name_full": "Lorem Ipsum v. Dolor Sit",
    "docket_number": "1:21-cv-01234",
    "cause": "35:271 Patent Infringement",
    "jury_demand": "Plaintiff",
    "jurisdiction_type": "Federal question",
    "date_argued": datetime.date(2021, 2, 3),
    "date_filed": datetime.date(2021, 1, 2),
    "date_terminated": datetime.date(2022, 4, 5),
    "referred_to_str": "Magistrate Judge Smith",
}

# Every kind of value opinions copy from their cluster.
CLUSTER_VALUES = {
    "case_name": "Lorem v. Ipsum",
    "case_name_full": "Lorem Ipsum v. Dolor Sit",
    "date_filed": datetime.date(2021, 5, 6),
    "judges": "Lovelace",
    "attorneys": "Ada Lovelace for the appellant",
    "nature_of_suit": "830 Patent",
    "precedential_status": "Published",
    "procedural_history": "Appeal from the district court",
    "posture": "Appeal",
    "syllabus": "A syllabus",
    "scdb_id": "2021-001",
    "citation_count": 3,
}

# What opinions copy from their cluster's docket.
CLUSTER_DOCKET_VALUES = {
    "docket_number": "21-123",
    "date_argued": datetime.date(2021, 2, 3),
    "date_reargued": datetime.date(2021, 3, 4),
    "date_reargument_denied": datetime.date(2021, 4, 5),
}

# The options that pick each kind of child document.
TARGET_OPTIONS = {
    "recap": ["--source", "recap"],
    "scotus": ["--source", "scotus"],
    "opinion": ["--search-type", SEARCH_TYPES.OPINION],
}


class DocketFieldsMapsTest(SimpleTestCase):
    """Every docket source has a fields map."""

    def test_every_source_has_a_fields_map(self) -> None:
        """A source added without a map fails here instead of in the command."""
        for source in ALL_ES_SOURCES:
            with self.subTest(source=source.name):
                self.assertIn(source.document_model, DOCKET_FIELDS_MAPS)


class SyncChildDocsOptionsTest(SimpleTestCase):
    """sync_child_docs rejects options it can't run with."""

    def test_rejects_invalid_options(self) -> None:
        """call_command doesn't check choices, so the command does."""
        for options, message in [
            ({"source": "texas"}, "Unknown --source texas"),
            ({"chunk_size": 0}, "--chunk-size must be at least 1"),
            ({"search_type": "p"}, "Unknown --search-type p"),
            (
                {"search_type": SEARCH_TYPES.OPINION, "source": "scotus"},
                "--source scotus only works with --search-type r",
            ),
        ]:
            with (
                self.subTest(options=options),
                self.assertRaisesMessage(CommandError, message),
            ):
                call_command("sync_child_docs", **options)


class SyncChildDocsTest(ESIndexTestCase, TestCase):
    """sync_child_docs reports children out of sync with their parent and fixes them."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.scotus = CourtFactory(id="scotus", jurisdiction="F")
        cls.judge = PersonFactory(name_first="Ada", name_last="Lovelace")

    def setUp(self) -> None:
        """Start and end every test without resume points in Redis."""
        super().setUp()
        redis = get_redis_interface("CACHE")
        for name in [source.name for source in ALL_ES_SOURCES] + ["opinion"]:
            for fix in (False, True):
                key = compose_redis_key(name, fix)
                redis.delete(key)
                self.addCleanup(redis.delete, key)

    def make_recap_docket(self) -> tuple[Docket, list[str]]:
        """Index a RECAP docket with every copied field set and two documents, returning it with its children's ES IDs."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court,
                source=Docket.RECAP,
                nature_of_suit="830 Patent",
                assigned_to=self.judge,
                **DOCKET_VALUES,
            )
            documents = [
                RECAPDocumentFactory(
                    docket_entry=DocketEntryFactory(docket=docket)
                )
                for _ in range(2)
            ]
        return docket, [ES_CHILD_ID(rd.pk).RECAP for rd in documents]

    def make_scotus_docket(self) -> tuple[Docket, list[str]]:
        """Index a SCOTUS docket with every copied field set and two documents, returning it with its children's ES IDs."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = ScotusDocketMetadataFactory(
                docket__court=self.scotus,
                docket__source=Docket.SCRAPER,
                docket__assigned_to=self.judge,
                **{
                    f"docket__{name}": value
                    for name, value in DOCKET_VALUES.items()
                },
            ).docket
            documents = [
                SCOTUSDocumentFactory(docket_entry__docket=docket)
                for _ in range(2)
            ]
        return docket, [ES_CHILD_ID(doc.pk).SCOTUS for doc in documents]

    def make_cluster(self) -> tuple[OpinionCluster, list[str]]:
        """Index a cluster with every copied field set, two opinions and an opinion version, returning it with its opinions' ES IDs."""
        with self.captureOnCommitCallbacks(execute=True):
            cluster = OpinionClusterFactory(
                docket=DocketFactory(
                    court=self.court,
                    source=Docket.HARVARD,
                    **CLUSTER_DOCKET_VALUES,
                ),
                **CLUSTER_VALUES,
            )
            opinions = [
                OpinionFactory(cluster=cluster, author=self.judge)
                for _ in range(2)
            ]
            # Versions aren't indexed, so they aren't missing children.
            OpinionFactory(
                cluster=cluster, author=self.judge, main_version=opinions[0]
            )
        return cluster, [ES_CHILD_ID(op.pk).OPINION for op in opinions]

    def run_command(
        self,
        target: str,
        first: Model,
        *args: str,
        last: Model | None = None,
        sample: bool = True,
    ) -> str:
        """Run the command on a TARGET_OPTIONS target from the first parent and return its output.

        It checks up to the last parent (the first one by default) as a
        sampled run, or, with sample=False, every parent from the first one
        on, like a full run.
        """
        limit = ["--pk-limit", str((last or first).pk)] if sample else []
        out = StringIO()
        call_command(
            "sync_child_docs",
            *TARGET_OPTIONS[target],
            "--pk-offset",
            str(first.pk),
            *limit,
            *args,
            stdout=out,
        )
        return out.getvalue()

    def resume_from(self, *args: str) -> str:
        """Run an --auto-resume run on RECAP dockets and return its output."""
        out = StringIO()
        call_command(
            "sync_child_docs",
            "--source",
            "recap",
            "--auto-resume",
            *args,
            stdout=out,
        )
        return out.getvalue()

    def get_child(
        self, es_id: str, document: type[Document] = ESRECAPDocument
    ) -> dict:
        """Get a child document's _source."""
        return connections.get_connection().get(
            index=document._index._name, id=es_id
        )["_source"]

    def set_child_fields(
        self,
        es_id: str,
        document: type[Document] = ESRECAPDocument,
        **fields: object,
    ) -> None:
        """Overwrite fields of a child document in ES only, leaving it out of sync with its parent."""
        client = connections.get_connection()
        index_name = document._index._name
        routing = client.get(index=index_name, id=es_id)["_routing"]
        client.update(
            index=index_name,
            id=es_id,
            routing=routing,
            doc=fields,
            refresh=True,
        )

    def test_children_in_sync_report_nothing(self) -> None:
        """Freshly indexed children match their parent in every field, dates and judges included."""
        for target, make_parent, label in [
            ("recap", self.make_recap_docket, "dockets"),
            ("scotus", self.make_scotus_docket, "dockets"),
            ("opinion", self.make_cluster, "clusters"),
        ]:
            with self.subTest(target=target):
                parent, _ = make_parent()

                output = self.run_command(target, parent)

                self.assertIn(
                    f"Checked 1 {label}. 0 have children out of sync", output
                )
                self.assertNotIn("missing from ES", output)

    def test_reports_children_out_of_sync(self) -> None:
        """A stale text field and a stale date are reported per field, without changing the children."""
        for source, make_docket in [
            ("recap", self.make_recap_docket),
            ("scotus", self.make_scotus_docket),
        ]:
            with self.subTest(source=source):
                docket, es_ids = make_docket()
                self.set_child_fields(es_ids[0], caseName="Stale v. Name")
                self.set_child_fields(es_ids[1], dateFiled="1999-01-01")

                output = self.run_command(source, docket)

                self.assertIn(
                    "1 have children out of sync (2 children)", output
                )
                self.assertIn("caseName: 1 children", output)
                self.assertIn("dateFiled: 1 children", output)
                self.assertEqual(
                    self.get_child(es_ids[0])["caseName"], "Stale v. Name"
                )

    def test_reports_opinions_out_of_sync(self) -> None:
        """A stale cluster field and a stale docket field are reported per field on opinions."""
        cluster, es_ids = self.make_cluster()
        self.set_child_fields(es_ids[0], OpinionDocument, caseName="Stale")
        self.set_child_fields(es_ids[1], OpinionDocument, docketNumber="99-9")

        output = self.run_command("opinion", cluster)

        self.assertIn("1 have children out of sync (2 children)", output)
        self.assertIn("caseName: 1 children", output)
        self.assertIn("docketNumber: 1 children", output)

    def test_missing_field_matches_an_empty_value(self) -> None:
        """A child without a field is in sync with a docket whose field is empty."""
        docket, es_ids = self.make_recap_docket()
        Docket.objects.filter(pk=docket.pk).update(cause="")
        client = connections.get_connection()
        client.update(
            index=ESRECAPDocument._index._name,
            id=es_ids[0],
            routing=docket.pk,
            script={"source": "ctx._source.remove('cause')"},
            refresh=True,
        )
        self.set_child_fields(es_ids[1], cause="")

        output = self.run_command("recap", docket)

        self.assertIn("0 have children out of sync", output)

    def test_counts_children_missing_from_es(self) -> None:
        """A child missing from ES is counted as missing, not out of sync."""
        docket, es_ids = self.make_recap_docket()
        connections.get_connection().delete(
            index=ESRECAPDocument._index._name,
            id=es_ids[0],
            routing=docket.pk,
            refresh=True,
        )

        output = self.run_command("recap", docket)

        self.assertIn("0 have children out of sync", output)
        self.assertIn(
            "1 children are missing from ES; cl_index_parent_and_child_docs "
            "--search-type r --source recap --missing --document-type child "
            "indexes them.",
            output,
        )

    @mock.patch(f"{COMMAND}.CeleryThrottle")
    def test_skips_fixing_dockets_missing_from_es(self, throttle) -> None:
        """--fix doesn't update the children of a docket missing from ES, which the update can't reach, and says how to index it."""
        docket, es_ids = self.make_recap_docket()
        self.set_child_fields(es_ids[0], caseName="Stale v. Name")
        connections.get_connection().delete(
            index=ESRECAPDocument._index._name, id=docket.pk, refresh=True
        )

        with mock.patch.object(update_children_docs_by_query, "si") as si:
            output = self.run_command("recap", docket, "--fix")

        si.assert_not_called()
        self.assertIn("1 have children out of sync (1 children)", output)
        self.assertIn("Scheduled updates for 0 dockets.", output)
        self.assertIn(
            "1 dockets with children are missing from ES, so --fix can't "
            "update their children; cl_index_parent_and_child_docs "
            "--search-type r --source recap --missing --document-type parent "
            "indexes them.",
            output,
        )

    def test_counts_opinions_missing_from_es(self) -> None:
        """Opinion and cluster documents missing from ES are counted, with the commands that index them."""
        cluster, es_ids = self.make_cluster()
        client = connections.get_connection()
        client.delete(
            index=OpinionDocument._index._name,
            id=es_ids[0],
            routing=cluster.pk,
            refresh=True,
        )
        client.delete(
            index=OpinionClusterDocument._index._name,
            id=cluster.pk,
            refresh=True,
        )

        output = self.run_command("opinion", cluster)

        for document_type in ("parent", "child"):
            with self.subTest(document_type=document_type):
                self.assertIn(
                    "cl_index_parent_and_child_docs --search-type o --missing "
                    f"--document-type {document_type} indexes them.",
                    output,
                )
        self.assertIn("1 clusters with children are missing", output)
        self.assertIn("1 children are missing from ES", output)

    def test_counts_children_indexed_under_another_docket(self) -> None:
        """A child left under the docket its document was moved from is counted apart, not compared with its new docket."""
        old_docket, _ = self.make_recap_docket()
        new_docket, _ = self.make_recap_docket()
        moved = RECAPDocument.objects.filter(
            docket_entry__docket=old_docket
        ).first()
        # Without signals, like a move whose ES update failed.
        DocketEntry.objects.filter(pk=moved.docket_entry_id).update(
            docket=new_docket
        )

        output = self.run_command("recap", old_docket, last=new_docket)

        self.assertIn("0 have children out of sync", output)
        self.assertIn("1 children are indexed under another docket", output)
        self.assertIn("1 children are missing from ES", output)

    @mock.patch(f"{COMMAND}.CeleryThrottle")
    def test_fix_updates_only_dockets_out_of_sync(self, throttle) -> None:
        """--fix updates the children of a docket out of sync with its source's map, and leaves dockets in sync alone."""
        for source, make_docket, fields_map in [
            (
                "recap",
                self.make_recap_docket,
                recap_document_field_mapping["save"][Docket][
                    "docket_entry__docket"
                ],
            ),
            (
                "scotus",
                self.make_scotus_docket,
                scotus_document_field_mapping["save"][Docket][
                    "docket_entry__docket"
                ],
            ),
        ]:
            with self.subTest(source=source):
                docket, es_ids = make_docket()
                clean_docket, _ = make_docket()
                self.set_child_fields(es_ids[0], caseName="Stale v. Name")

                with mock.patch.object(
                    update_children_docs_by_query,
                    "si",
                    wraps=update_children_docs_by_query.si,
                ) as si:
                    for target in (docket, clean_docket):
                        output = self.run_command(source, target, "--fix")

                si.assert_called_once_with(
                    ESRECAPDocument.__name__,
                    docket.pk,
                    list(fields_map),
                    fields_map,
                )
                self.assertIn("Scheduled updates for 0 dockets.", output)
                self.assertEqual(
                    self.get_child(es_ids[0])["caseName"], docket.case_name
                )
                self.assertIn(
                    "0 have children out of sync",
                    self.run_command(source, docket),
                )

    @mock.patch(f"{COMMAND}.CeleryThrottle")
    def test_fix_updates_only_clusters_out_of_sync(self, throttle) -> None:
        """--fix updates the opinions of a cluster out of sync from the cluster and its docket, and leaves clusters in sync alone."""
        cluster, es_ids = self.make_cluster()
        clean_cluster, _ = self.make_cluster()
        self.set_child_fields(es_ids[0], OpinionDocument, docketNumber="99-9")

        with mock.patch.object(
            update_children_docs_by_query,
            "si",
            wraps=update_children_docs_by_query.si,
        ) as si:
            for target in (cluster, clean_cluster):
                output = self.run_command("opinion", target, "--fix")

        si.assert_called_once_with(
            OpinionDocument.__name__,
            cluster.pk,
            list(OPINION_FIELDS_MAP),
            OPINION_FIELDS_MAP,
        )
        self.assertIn("Scheduled updates for 0 clusters.", output)
        self.assertEqual(
            self.get_child(es_ids[0], OpinionDocument)["docketNumber"],
            CLUSTER_DOCKET_VALUES["docket_number"],
        )

    def test_skips_dockets_outside_the_range(self) -> None:
        """Only dockets in the --pk-offset/--pk-limit range are checked."""
        docket, _ = self.make_recap_docket()
        _, other_es_ids = self.make_recap_docket()
        self.set_child_fields(other_es_ids[0], caseName="Stale v. Name")

        output = self.run_command("recap", docket)

        self.assertIn("Checked 1 dockets. 0 have children out of sync", output)

    def test_counts_add_up_across_batches(self) -> None:
        """Counts add up over batches, with a progress line per batch."""
        docket, es_ids = self.make_recap_docket()
        later_docket, later_es_ids = self.make_recap_docket()
        self.set_child_fields(es_ids[0], caseName="Stale v. Name")
        self.set_child_fields(later_es_ids[0], caseName="Stale v. Name")

        output = self.run_command(
            "recap", docket, "--chunk-size", "1", last=later_docket
        )

        self.assertIn(f"Checked 1 dockets up to ID {docket.pk};", output)
        self.assertIn(f"Checked 2 dockets up to ID {later_docket.pk};", output)
        self.assertIn(
            "Checked 2 dockets. 2 have children out of sync (2 children).",
            output,
        )

    def test_auto_resume_starts_from_the_last_docket_logged(self) -> None:
        """--auto-resume starts from the last docket of the last batch a full run checked."""
        docket, _ = self.make_recap_docket()
        later_docket, _ = self.make_recap_docket()
        self.run_command("recap", docket, "--chunk-size", "2", sample=False)

        output = self.resume_from()

        self.assertIn(f"starting from ID: {later_docket.pk}.", output)

    def test_sampled_runs_keep_the_resume_point(self) -> None:
        """A run with --pk-limit doesn't move the resume point of a full run."""
        docket, _ = self.make_recap_docket()
        later_docket, _ = self.make_recap_docket()
        self.run_command("recap", docket, sample=False)
        self.run_command("recap", docket)

        output = self.resume_from()

        self.assertIn(f"starting from ID: {later_docket.pk}.", output)

    def test_opinion_runs_resume_apart_from_recap(self) -> None:
        """An opinion run doesn't move the resume point of RECAP runs."""
        cluster, _ = self.make_cluster()
        self.run_command("opinion", cluster, sample=False)

        output = self.resume_from()

        self.assertIn("starting from ID: 0.", output)

    @mock.patch(f"{COMMAND}.CeleryThrottle")
    def test_fix_runs_resume_apart_from_reports(self, throttle) -> None:
        """A report run doesn't move the resume point of --fix runs."""
        docket, _ = self.make_recap_docket()
        self.run_command("recap", docket, sample=False)

        output = self.resume_from("--fix")

        self.assertIn("starting from ID: 0.", output)
