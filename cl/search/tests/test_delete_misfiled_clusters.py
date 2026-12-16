"""Tests for the delete_misfiled_clusters command."""

import csv
import tempfile
from pathlib import Path
from unittest import mock

from django.core.files.storage import InMemoryStorage
from django.core.management import call_command
from django.db.models.deletion import Collector
from django.forms.models import model_to_dict

from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.favorites.factories import NoteFactory
from cl.people_db.factories import PersonFactory
from cl.recap.factories import ProcessingQueueFactory
from cl.search.documents import (
    ES_CHILD_ID,
    OpinionClusterDocument,
    ParentheticalGroupDocument,
)
from cl.search.factories import (
    CitationWithParentsFactory,
    CourtFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
    OpinionWithParentsFactory,
    ParentheticalFactory,
)
from cl.search.management.commands.delete_misfiled_clusters import (
    backup_name,
    push_cite_counts,
    read_backup,
    run,
)
from cl.search.models import (
    Citation,
    Docket,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    Parenthetical,
    ParentheticalGroup,
)
from cl.tests.cases import (
    ESIndexTestCase,
    TestCase,
    TransactionTestCase,
)
from cl.users.factories import UserFactory

COMMAND = "cl.search.management.commands.delete_misfiled_clusters"


class DeleteMisfiledClustersTest(TestCase):
    """Delete, repeat and revert two filings that share a docket.

    The first filing cites a real opinion, describes it in a parenthetical,
    has a reporter citation, a judge on its panel and a judge who joined
    its opinion. Another real opinion cites the first filing.
    """

    def setUp(self) -> None:
        self.court = CourtFactory(id="txctapp15")
        self.real = OpinionWithParentsFactory(
            cluster__docket__court=self.court
        )
        self.real.cluster.citation_count = 3
        self.real.cluster.save()
        # A real opinion that also describes `real`, so `real` keeps a
        # parenthetical group after the filing is deleted.
        ParentheticalFactory(
            describing_opinion=OpinionWithParentsFactory(
                cluster__docket__court=self.court
            ),
            described_opinion=self.real,
            text="holding that a real opinion is an opinion",
            score=0.9,
        )

        self.docket = DocketFactory(court=self.court)
        self.filing = OpinionFactory(
            cluster=OpinionClusterFactory(docket=self.docket), sha1="a" * 40
        )
        self.filing_2 = OpinionFactory(
            cluster=OpinionClusterFactory(docket=self.docket), sha1="b" * 40
        )
        CitationWithParentsFactory(cluster=self.filing.cluster)
        OpinionsCited.objects.create(
            citing_opinion=self.filing, cited_opinion=self.real, depth=1
        )
        ParentheticalFactory(
            describing_opinion=self.filing,
            described_opinion=self.real,
            text="holding that a brief is not an opinion",
            score=0.5,
        )
        self.filing.cluster.panel.add(PersonFactory())
        self.filing.joined_by.add(PersonFactory())
        self.citer = OpinionWithParentsFactory(
            cluster__docket__court=self.court
        )
        OpinionsCited.objects.create(
            citing_opinion=self.citer, cited_opinion=self.filing, depth=1
        )

        self.storage = InMemoryStorage()
        # The Elasticsearch push is covered by DeleteMisfiledClustersESTest.
        patcher = mock.patch(f"{COMMAND}.push_cite_counts", return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Citation finding needs real opinion text; only its call is checked.
        patcher = mock.patch(
            f"{COMMAND}.find_citations_and_parentheticals_for_opinion_by_pks"
        )
        self.find_citations = patcher.start()
        self.addCleanup(patcher.stop)
        self.row_1 = (self.filing.cluster_id, self.filing.sha1)
        self.row_2 = (self.filing_2.cluster_id, self.filing_2.sha1)

    def run_rows(
        self,
        rows: list[tuple[int, str]],
        apply: bool = True,
        revert: bool = False,
    ) -> dict[str, int]:
        """Run the command over the given CSV rows."""
        return run(self.storage, rows, apply=apply, revert=revert)

    def test_dry_run_changes_nothing(self) -> None:
        """Without --apply, nothing is deleted and no backup is written."""
        stats = self.run_rows([self.row_1, self.row_2], apply=False)

        self.assertEqual(stats, {"deleted": 2})
        self.assertEqual(OpinionCluster.objects.count(), 5)
        self.assertFalse(
            self.storage.exists(backup_name(self.filing.cluster_id))
        )

    @mock.patch(f"{COMMAND}.get_backup_storage")
    def test_command_reads_the_csv(self, mock_storage) -> None:
        """The command runs a dry run over the CSV rows by default."""
        mock_storage.return_value = self.storage
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clusters.csv"
            with path.open("w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["cluster_id", "sha1"])
                writer.writerows([self.row_1, self.row_2])
            call_command("delete_misfiled_clusters", str(path))

        self.assertEqual(OpinionCluster.objects.count(), 5)

    def test_apply_deletes_and_repairs(self) -> None:
        """Both filings and their docket go; the real opinion is repaired."""
        stats = self.run_rows([self.row_1, self.row_2])

        self.assertEqual(stats, {"deleted": 2})
        self.assertFalse(
            OpinionCluster.objects.filter(
                pk__in=[self.filing.cluster_id, self.filing_2.cluster_id]
            ).exists()
        )
        self.assertFalse(Docket.objects.filter(pk=self.docket.pk).exists())
        self.assertFalse(
            OpinionsCited.objects.filter(cited_opinion=self.real).exists()
        )
        self.assertEqual(Citation.objects.count(), 0)
        self.real.cluster.refresh_from_db()
        self.assertEqual(self.real.cluster.citation_count, 2)
        # The group is rebuilt from the parenthetical that remains.
        group = ParentheticalGroup.objects.get(opinion=self.real)
        self.assertEqual(
            group.representative.text,
            "holding that a real opinion is an opinion",
        )
        # The opinion that cited the filing gets its citations found again.
        self.find_citations.delay.assert_called_once_with(
            [self.citer.pk], compute_embeddings=False
        )

    def test_docket_stays_while_another_cluster_uses_it(self) -> None:
        """Deleting one of two clusters on a docket keeps the docket."""
        stats = self.run_rows([self.row_1])

        self.assertEqual(stats, {"deleted": 1})
        self.assertTrue(Docket.objects.filter(pk=self.docket.pk).exists())
        backup = read_backup(self.storage, self.filing.cluster_id)
        self.assertIsNotNone(backup)
        self.assertFalse(backup["docket_deleted"])

    def test_apply_twice_is_safe(self) -> None:
        """A second run skips the deleted clusters and changes no count."""
        self.run_rows([self.row_1, self.row_2])
        stats = self.run_rows([self.row_1, self.row_2])

        self.assertEqual(stats, {"already_deleted": 2})
        self.real.cluster.refresh_from_db()
        self.assertEqual(self.real.cluster.citation_count, 2)

    def test_revert_restores_everything(self) -> None:
        """--revert puts back every row as it was, and the citation count."""
        # Read from the database, so both sides hold stored values.
        filing = Opinion.objects.get(pk=self.filing.pk)
        before_times = self.times(filing)
        before = {
            "docket": model_to_dict(Docket.objects.get(pk=self.docket.pk)),
            "cluster": model_to_dict(filing.cluster),
            "opinion": model_to_dict(filing),
            "citation": model_to_dict(Citation.objects.get()),
        }
        self.run_rows([self.row_1, self.row_2])
        stats = self.run_rows([self.row_1, self.row_2], revert=True)

        self.assertEqual(stats, {"restored": 2})
        filing = Opinion.objects.get(pk=self.filing.pk)
        after = {
            "docket": model_to_dict(Docket.objects.get(pk=self.docket.pk)),
            "cluster": model_to_dict(filing.cluster),
            "opinion": model_to_dict(filing),
            "citation": model_to_dict(Citation.objects.get()),
        }
        for name in before:
            with self.subTest(row=name):
                self.assertEqual(after[name], before[name])
        # model_to_dict leaves out the auto timestamps; they keep their
        # microseconds too.
        self.assertEqual(self.times(filing), before_times)
        self.assertTrue(
            OpinionsCited.objects.filter(
                citing_opinion=self.citer, cited_opinion=self.filing
            ).exists()
        )
        self.assertEqual(
            self.find_citations.delay.call_args_list,
            [mock.call([self.citer.pk], compute_embeddings=False)] * 2,
        )
        self.assertTrue(
            OpinionsCited.objects.filter(
                citing_opinion=self.filing, cited_opinion=self.real
            ).exists()
        )
        self.assertEqual(
            Parenthetical.objects.filter(describing_opinion=filing).count(), 1
        )
        self.assertEqual(
            ParentheticalGroup.objects.filter(opinion=self.real).count(), 1
        )
        self.real.cluster.refresh_from_db()
        self.assertEqual(self.real.cluster.citation_count, 3)

        # Reverting again finds every cluster in place.
        self.assertEqual(
            self.run_rows([self.row_1, self.row_2], revert=True),
            {"already_restored": 2},
        )

    @staticmethod
    def times(opinion: Opinion) -> list[object]:
        """date_created and date_modified of an opinion, its cluster and docket."""
        return [
            (row.date_created, row.date_modified)
            for row in (opinion, opinion.cluster, opinion.cluster.docket)
        ]

    def test_revert_follows_the_delete_order(self) -> None:
        """The revert puts back the cluster that holds the docket first.

        The filings are deleted in two runs, so the docket is in the
        second filing's backup, and the CSV of the revert lists them in
        another order.
        """
        self.run_rows([self.row_1])
        self.run_rows([self.row_2])

        stats = self.run_rows([self.row_1, self.row_2], revert=True)

        self.assertEqual(stats, {"restored": 2})
        self.assertEqual(
            OpinionCluster.objects.filter(docket=self.docket).count(), 2
        )

    def test_partial_revert_waits_for_the_docket(self) -> None:
        """A revert without the cluster that holds the docket skips safely."""
        self.run_rows([self.row_1, self.row_2])

        stats = self.run_rows([self.row_1], revert=True)

        self.assertEqual(stats, {"docket_missing": 1})
        self.assertFalse(
            OpinionCluster.objects.filter(pk=self.filing.cluster_id).exists()
        )
        self.assertEqual(
            self.run_rows([self.row_1, self.row_2], revert=True),
            {"restored": 2},
        )

    def test_reports_missing_clusters_and_backups(self) -> None:
        """An unknown cluster is reported, not fatal, in both directions."""
        row = (self.filing_2.cluster_id + 1000, "f" * 40)

        self.assertEqual(self.run_rows([row]), {"missing": 1})
        self.assertEqual(self.run_rows([row], revert=True), {"no_backup": 1})

    def test_skips_clusters_that_must_stay(self) -> None:
        """Each check keeps its cluster in place and says why."""
        with self.subTest(status="stale"):
            stats = self.run_rows([(self.filing.cluster_id, "c" * 40)])
            self.assertEqual(stats, {"stale": 1})

        with self.subTest(status="blocked"):
            note = NoteFactory(content_object=self.filing.cluster)
            self.assertEqual(self.run_rows([self.row_1]), {"blocked": 1})
            note.delete()

        with self.subTest(status="set_null_refs"):
            # Deleting filing_2 last deletes the docket, which a RECAP
            # upload still points to.
            ProcessingQueueFactory(
                court=self.court, uploader=UserFactory(), docket=self.docket
            )
            stats = self.run_rows([self.row_1, self.row_2])
            self.assertEqual(stats, {"deleted": 1, "set_null_refs": 1})

        self.assertTrue(
            OpinionCluster.objects.filter(pk=self.filing_2.cluster_id).exists()
        )

    def test_skips_a_cluster_that_changed_during_the_run(self) -> None:
        """Rows that change between the backup and the delete stop it."""
        with mock.patch(
            f"{COMMAND}.serialize_rows", side_effect=[[{"a": 1}], [{"a": 2}]]
        ):
            stats = self.run_rows([self.row_1])

        self.assertEqual(stats, {"changed_during_run": 1})
        self.assertTrue(
            OpinionCluster.objects.filter(pk=self.filing.cluster_id).exists()
        )
        self.real.cluster.refresh_from_db()
        self.assertEqual(self.real.cluster.citation_count, 3)
        # A revert must not find a backup of a delete that never happened.
        self.assertFalse(
            self.storage.exists(backup_name(self.filing.cluster_id))
        )

    def test_a_failing_cluster_does_not_stop_the_run(self) -> None:
        """An error is reported for its cluster, and the next one runs."""
        delete = Collector.delete
        failed: list[int] = []

        def fail_first(collector: Collector) -> object:
            if not failed:
                failed.append(1)
                raise RuntimeError("database went away")
            return delete(collector)

        with mock.patch.object(
            Collector, "delete", autospec=True, side_effect=fail_first
        ):
            stats = self.run_rows([self.row_1, self.row_2])

        self.assertEqual(stats, {"error": 1, "deleted": 1})
        self.assertTrue(
            OpinionCluster.objects.filter(pk=self.filing.cluster_id).exists()
        )
        self.assertFalse(
            self.storage.exists(backup_name(self.filing.cluster_id))
        )
        self.real.cluster.refresh_from_db()
        self.assertEqual(self.real.cluster.citation_count, 3)


class DeleteMisfiledClustersESTest(ESIndexTestCase, TransactionTestCase):
    """The delete and the revert keep the opinion index in step."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.rebuild_index("search.OpinionCluster")
        cls.rebuild_index("search.ParentheticalGroup")

    def setUp(self) -> None:
        super().setUp()
        court = CourtFactory(id="txctapp15")
        self.real = OpinionWithParentsFactory(cluster__docket__court=court)
        self.real.cluster.citation_count = 3
        self.real.cluster.save()
        self.filing = OpinionWithParentsFactory(
            cluster__docket__court=court, sha1="a" * 40
        )
        OpinionsCited.objects.create(
            citing_opinion=self.filing, cited_opinion=self.real, depth=1
        )
        # A group about the real opinion, written by another opinion, so
        # the delete does not rebuild it.
        ParentheticalFactory(
            describing_opinion=OpinionWithParentsFactory(
                cluster__docket__court=court
            ),
            described_opinion=self.real,
            text="holding that a real opinion is an opinion",
            score=0.9,
        )
        create_parenthetical_groups(self.real.cluster)
        self.group = ParentheticalGroup.objects.get(opinion=self.real)
        self.storage = InMemoryStorage()
        self.rows = [(self.filing.cluster_id, self.filing.sha1)]

    def cite_counts(self) -> tuple[object, object, object]:
        """CiteCount of the real cluster, its opinion and its group."""
        cluster_id = self.real.cluster_id
        cluster_doc = OpinionClusterDocument.get(id=str(cluster_id))
        opinion_doc = OpinionClusterDocument.get(
            id=ES_CHILD_ID(self.real.pk).OPINION, routing=cluster_id
        )
        group_doc = ParentheticalGroupDocument.get(id=str(self.group.pk))
        if cluster_doc is None or opinion_doc is None or group_doc is None:
            self.fail("The real cluster is not indexed.")
        return (
            cluster_doc.citeCount,
            opinion_doc.citeCount,
            group_doc.citeCount,
        )

    def filing_indexed(self) -> bool:
        """Whether the filing's cluster or opinion is in the index."""
        cluster_id = self.filing.cluster_id
        return OpinionClusterDocument.exists(
            id=str(cluster_id)
        ) or OpinionClusterDocument.exists(
            id=ES_CHILD_ID(self.filing.pk).OPINION, routing=cluster_id
        )

    def test_delete_and_revert_update_the_index(self) -> None:
        """The filing leaves and comes back; the cited counts follow."""
        self.assertTrue(self.filing_indexed())

        run(self.storage, self.rows, apply=True, revert=False)
        self.assertFalse(self.filing_indexed())
        self.assertEqual(self.cite_counts(), (2, 2, 2))

        run(self.storage, self.rows, apply=True, revert=True)
        self.assertTrue(self.filing_indexed())
        self.assertEqual(self.cite_counts(), (3, 3, 3))

    def test_push_cite_counts_skips_missing_documents(self) -> None:
        """A cluster that is not indexed counts as an error, not a crash."""
        not_indexed = OpinionClusterFactory(
            docket=self.real.cluster.docket, citation_count=7
        )
        if doc := OpinionClusterDocument.get(id=str(not_indexed.pk)):
            doc.delete()

        errors = push_cite_counts({self.real.cluster_id, not_indexed.pk})

        self.assertEqual(errors, 1)
