import csv
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import time_machine
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command

from cl.corpus_importer.management.commands.import_scanned_opinions import (
    REPLICA_DB_ALIAS,
)
from cl.corpus_importer.test_import_scanned_opinions import (
    empty_scan_storage,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    OpinionClusterFactory,
)
from cl.search.models import Citation, OpinionCluster
from cl.tests.cases import TestCase

COMMAND_MODULE = (
    "cl.corpus_importer.management.commands.backfill_scan_caption_citations"
)


def make_scan_xml(tagged: str, caption: list[str]) -> str:
    """Make a scan XML with a tagged citation and caption paragraphs."""
    paragraphs = "".join(f"<p>{text}</p>" for text in caption)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<casebody scan-id="1" opinion-id="2" schema="1">'
        f"<citation>{tagged}</citation>{paragraphs}"
        "<parties><party>State</party> <separator>v.</separator> "
        "<party>Carlier</party></parties>"
        "<opinion><p>Appeal not accepted.</p></opinion></casebody>"
    )


class BackfillScanCaptionCitationsTest(TestCase):
    """Tests for the backfill_scan_caption_citations command."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(id="ohio")

    def setUp(self) -> None:
        self.enterContext(empty_scan_storage())
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output /= "report.csv"

    def make_scan_cluster(
        self,
        xml: str,
        citations: list[tuple[str, str, str]],
        source: str = ClusterSources.SCANNING_PROJECT,
    ) -> OpinionCluster:
        """Make a cluster with a stored scan XML and citations."""
        cluster = OpinionClusterFactory.create(
            docket=DocketFactory.create(court=self.court), source=source
        )
        # The stored path is dated by `date_filed`, which the factory
        # leaves as a string until the cluster is read back
        cluster.refresh_from_db()
        cluster.filepath_xml_scan.save(
            "1-2-141-ne3d-251.xml", ContentFile(xml.encode())
        )
        for volume, reporter, page in citations:
            self.add_citation(cluster, volume, reporter, page)
        return cluster

    @staticmethod
    def add_citation(
        cluster: OpinionCluster, volume: str, reporter: str, page: str
    ) -> None:
        """Add a citation to a cluster."""
        Citation.objects.create(
            cluster=cluster,
            volume=volume,
            reporter=reporter,
            page=page,
            type=Citation.STATE,
        )

    @staticmethod
    def citation_keys(cluster: OpinionCluster) -> set[tuple[str, str, str]]:
        """Get the volume, reporter and page of a cluster's citations."""
        return set(
            Citation.objects.filter(cluster=cluster).values_list(
                "volume", "reporter", "page"
            )
        )

    def run_backfill(
        self, dry_run: bool = False, **options: Any
    ) -> list[dict[str, str]]:
        """Run the command and read its CSV.

        Args:
            dry_run: Run it without --no-dry-run, its default dry run.
            options: The other options of the command.
        """
        call_command(
            "backfill_scan_caption_citations",
            *([] if dry_run else ["--no-dry-run"]),
            output=str(self.output),
            **options,
        )
        with self.output.open(encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def test_adds_the_lost_caption_citations(self) -> None:
        """Are the caption citations a pre-fix import lost added?"""
        cluster = self.make_scan_cluster(
            make_scan_xml(
                "141 N.E.3d 251", ["158 Ohio St.3d 1436 2020-Ohio-877"]
            ),
            [("141", "N.E.3d", "251")],
        )
        before = cluster.date_modified

        with time_machine.travel(
            datetime(2026, 12, 10, tzinfo=UTC), tick=False
        ):
            rows = self.run_backfill()

        self.assertEqual(
            self.citation_keys(cluster),
            {
                ("141", "N.E.3d", "251"),
                ("158", "Ohio St. 3d", "1436"),
                ("2020", "Ohio", "877"),
            },
        )
        cluster.refresh_from_db()
        self.assertNotEqual(cluster.date_modified, before)
        self.assertEqual(
            cluster.date_modified, datetime(2026, 12, 10, tzinfo=UTC)
        )
        self.assertEqual(
            [
                (r["citation"], r["origin"], r["label"], r["result"])
                for r in rows
            ],
            [
                ("158 Ohio St. 3d 1436", "caption", "add", "added"),
                ("2020-Ohio-877", "caption", "add", "added"),
            ],
        )
        self.assertEqual(rows[0]["cluster_id"], str(cluster.pk))
        self.assertEqual(rows[0]["court_id"], "ohio")
        self.assertEqual(rows[0]["scan_file"], cluster.filepath_xml_scan.name)

    def test_an_empty_citation_element_is_not_counted_as_tagged(self) -> None:
        """Are caption citations still told apart after an empty tag?

        The importer leaves out an empty `<citation>` element, so counting
        it would take the first caption paragraph for a tagged one.
        """
        cluster = self.make_scan_cluster(
            make_scan_xml(
                "141 N.E.3d 251</citation><citation> ",
                ["158 Ohio St.3d 1436"],
            ),
            [("141", "N.E.3d", "251")],
        )

        rows = self.run_backfill()

        self.assertIn(
            ("158", "Ohio St. 3d", "1436"), self.citation_keys(cluster)
        )
        self.assertEqual(
            [(r["origin"], r["result"]) for r in rows], [("caption", "added")]
        )

    def test_covers_clusters_a_scan_was_merged_into(self) -> None:
        """Is a cluster from another source with a scan XML read too?"""
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"]),
            [("141", "N.E.3d", "251")],
            source=ClusterSources.merge_sources(
                ClusterSources.COURT_WEBSITE, ClusterSources.SCANNING_PROJECT
            ),
        )

        self.run_backfill()

        self.assertIn(
            ("158", "Ohio St. 3d", "1436"), self.citation_keys(cluster)
        )

    def test_nothing_to_do(self) -> None:
        """Does a cluster with all its citations come out without rows?"""
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"]),
            [("141", "N.E.3d", "251"), ("158", "Ohio St. 3d", "1436")],
        )
        # Not a scan cluster: never read
        OpinionClusterFactory.create(
            docket=DocketFactory.create(court=self.court)
        )

        rows = self.run_backfill()

        self.assertEqual(rows, [])
        self.assertEqual(len(self.citation_keys(cluster)), 2)

    def test_adds_a_citation_with_a_corrected_page(self) -> None:
        """Is a citation whose page eyecite corrects added and read back?

        "11 Misc 3d 134[A]" is stored as "11 Misc. 3d 134(A)".
        """
        cluster = self.make_scan_cluster(
            make_scan_xml("8 N.Y.S.3d 100", ["11 Misc 3d 134[A]"]),
            [("8", "N.Y.S.3d", "100")],
        )
        before = cluster.date_modified

        rows = self.run_backfill()

        self.assertIn(
            ("11", "Misc. 3d", "134(A)"), self.citation_keys(cluster)
        )
        cluster.refresh_from_db()
        self.assertNotEqual(cluster.date_modified, before)
        self.assertEqual(
            [(r["citation"], r["label"], r["result"]) for r in rows],
            [("11 Misc. 3d 134(A)", "add", "added")],
        )

    def test_compares_corrected_pages(self) -> None:
        """Is a stored corrected page matched, on the cluster and on others?"""
        xml = make_scan_xml("8 N.Y.S.3d 100", ["11 Misc 3d 134[A]"])
        holder = self.make_scan_cluster(
            xml, [("8", "N.Y.S.3d", "100"), ("11", "Misc. 3d", "134(A)")]
        )
        lacking = self.make_scan_cluster(xml, [("8", "N.Y.S.3d", "100")])

        rows = self.run_backfill()

        self.assertEqual(
            self.citation_keys(lacking), {("8", "N.Y.S.3d", "100")}
        )
        # The holder has it, so it has no row
        self.assertEqual(
            [
                (r["cluster_id"], r["label"], r["other_cluster_ids"])
                for r in rows
            ],
            [(str(lacking.pk), "duplicate", str(holder.pk))],
        )

    def test_reports_a_citation_another_cluster_has(self) -> None:
        """Is a citation that another cluster has reported, not added?"""
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["2020-Ohio-877"]),
            [("141", "N.E.3d", "251")],
        )
        other = OpinionClusterFactory.create(
            docket=DocketFactory.create(court=self.court)
        )
        self.add_citation(other, "2020", "Ohio", "877")

        rows = self.run_backfill()

        self.assertEqual(
            self.citation_keys(cluster), {("141", "N.E.3d", "251")}
        )
        self.assertEqual(
            [(r["label"], r["other_cluster_ids"], r["result"]) for r in rows],
            [("duplicate", str(other.pk), "reported")],
        )

    def test_reports_a_caption_with_several_citations_of_a_reporter(
        self,
    ) -> None:
        """Is a table entry's caption, listing its neighbours, not added?

        Several short decisions printed on one page share the caption, so
        only one of its citations of the reporter is the cluster's.
        """
        cluster = self.make_scan_cluster(
            make_scan_xml(
                "141 N.E.3d 251",
                [
                    "177 Ohio St.3d 1438",
                    "177 Ohio St.3d 1439",
                    "177 Ohio St.3d 1440",
                ],
            ),
            [("141", "N.E.3d", "251")],
        )
        # The neighbours were imported from the same page
        for page in ("1438", "1440"):
            neighbour = OpinionClusterFactory.create(
                docket=DocketFactory.create(court=self.court)
            )
            self.add_citation(neighbour, "177", "Ohio St. 3d", page)

        rows = self.run_backfill()

        self.assertEqual(
            self.citation_keys(cluster), {("141", "N.E.3d", "251")}
        )
        self.assertEqual(
            [r["label"] for r in rows], ["ambiguous", "ambiguous", "ambiguous"]
        )

    def test_reports_a_citation_whose_reporter_the_cluster_has(self) -> None:
        """Is a citation reported when the cluster has another of its reporter?

        E.g. a portal transcription error stored as "171 Ohio 1500" blocks
        the neutral citation, whose reporter is also "Ohio".
        """
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["2023-Ohio-3955"]),
            [("141", "N.E.3d", "251"), ("171", "Ohio", "1500")],
        )

        rows = self.run_backfill()

        self.assertNotIn(("2023", "Ohio", "3955"), self.citation_keys(cluster))
        self.assertEqual(
            [(r["label"], r["result"]) for r in rows],
            [("conflict", "reported")],
        )

    def test_reports_a_missing_tagged_citation(self) -> None:
        """Is a missing `<citation>` element's citation reported apart?"""
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", []),
            [("158", "Ohio St. 3d", "1436")],
        )

        rows = self.run_backfill()

        self.assertNotIn(("141", "N.E.3d", "251"), self.citation_keys(cluster))
        self.assertEqual(
            [(r["origin"], r["label"], r["result"]) for r in rows],
            [("tag", "from_tag", "reported")],
        )

    def test_reports_a_missing_stored_xml(self) -> None:
        """Is a cluster whose stored XML is gone reported?"""
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", []), []
        )

        # `read_stored_scan_xml` returns "" for a file missing from storage
        with mock.patch(
            f"{COMMAND_MODULE}.read_stored_scan_xml", return_value=""
        ):
            rows = self.run_backfill()

        self.assertEqual(
            [(r["cluster_id"], r["label"]) for r in rows],
            [(str(cluster.pk), "xml_missing")],
        )

    def test_dry_run_adds_nothing(self) -> None:
        """Is the command a dry run without --no-dry-run?

        It writes the CSV without adding citations.
        """
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"]),
            [("141", "N.E.3d", "251")],
        )
        before = cluster.date_modified

        rows = self.run_backfill(dry_run=True)

        self.assertEqual(
            self.citation_keys(cluster), {("141", "N.E.3d", "251")}
        )
        cluster.refresh_from_db()
        self.assertEqual(cluster.date_modified, before)
        self.assertEqual(
            [(r["label"], r["result"]) for r in rows], [("add", "would_add")]
        )

    def test_start_after_and_limit(self) -> None:
        """Do --start-after and --limit choose the clusters read?"""
        xml = make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"])
        clusters = [
            self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
            for _ in range(3)
        ]

        rows = self.run_backfill(start_after=clusters[0].pk, limit=1)

        self.assertEqual(
            [r["cluster_id"] for r in rows], [str(clusters[1].pk)]
        )
        self.assertEqual(len(self.citation_keys(clusters[0])), 1)
        self.assertEqual(len(self.citation_keys(clusters[2])), 1)

    def test_stop_before(self) -> None:
        """Does --stop-before leave out the clusters from its id on?

        It leaves out the scans imported since the fix, whose clusters were
        created after the given one.
        """
        xml = make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"])
        clusters = [
            self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
            for _ in range(3)
        ]

        rows = self.run_backfill(stop_before=clusters[1].pk)

        self.assertEqual(
            [r["cluster_id"] for r in rows], [str(clusters[0].pk)]
        )
        self.assertEqual(len(self.citation_keys(clusters[0])), 2)
        self.assertEqual(len(self.citation_keys(clusters[1])), 1)
        self.assertEqual(len(self.citation_keys(clusters[2])), 1)

    def test_stop_before_must_leave_a_cluster_to_read(self) -> None:
        """Is a --stop-before that leaves nothing after --start-after refused?"""
        for start_after, stop_before in ((10, 10), (10, 11), (10, 5)):
            with (
                self.subTest(start_after=start_after, stop_before=stop_before),
                self.assertRaises(CommandError),
            ):
                self.run_backfill(
                    start_after=start_after, stop_before=stop_before
                )

    def test_a_resumed_run_appends_to_the_csv(self) -> None:
        """Does a second run keep the first run's rows and one header?"""
        xml = make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"])
        first = self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
        second = self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
        self.run_backfill(dry_run=True, limit=1)

        rows = self.run_backfill(dry_run=True, start_after=first.pk)

        self.assertEqual(
            [r["cluster_id"] for r in rows], [str(first.pk), str(second.pk)]
        )

    def test_use_replica_needs_the_replica_database(self) -> None:
        """Is --use-replica refused where no replica is set up?"""
        with mock.patch.dict(settings.DATABASES):
            settings.DATABASES.pop(REPLICA_DB_ALIAS, None)
            with self.assertRaises(CommandError):
                self.run_backfill(use_replica=True)
