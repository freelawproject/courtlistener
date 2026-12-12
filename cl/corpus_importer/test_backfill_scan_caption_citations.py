import csv
import itertools
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import time_machine
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import DatabaseError

from cl.corpus_importer.management.commands.backfill_scan_caption_citations import (
    find_missing_citations,
)
from cl.corpus_importer.management.commands.import_scanned_opinions import (
    REPLICA_DB_ALIAS,
    read_stored_scan_xml,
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
from cl.search.models import Citation, Docket, OpinionCluster
from cl.tests.cases import TestCase

COMMAND_MODULE = (
    "cl.corpus_importer.management.commands.backfill_scan_caption_citations"
)
# Respondents for the default case names of the test clusters, which must
# differ from each other's
RESPONDENTS = ["Towns", "Sanford", "Hodgkin", "Lewis", "Carlier", "Bennett"]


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
        """Make the court of the test clusters."""
        cls.court = CourtFactory.create(id="ohio")

    def setUp(self) -> None:
        """Empty the scan storage and give each test its own CSV path."""
        self.enterContext(empty_scan_storage())
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output /= "report.csv"
        self.case_numbers = itertools.count()

    def make_cluster(
        self,
        docket_number: str | None = None,
        case_name: str | None = None,
        source: str = ClusterSources.COURT_WEBSITE,
    ) -> OpinionCluster:
        """Make a cluster of a case of its own, unless told otherwise.

        The factories give random docket numbers and case names, which could
        make two clusters look like the same case, or not, by chance.
        """
        n = next(self.case_numbers)
        if docket_number is None:
            docket_number = f"2021-{1000 + n}"
        if case_name is None:
            case_name = f"State v. {RESPONDENTS[n % len(RESPONDENTS)]}"
        return OpinionClusterFactory.create(
            # Not a RECAP docket, which must have a docket number
            docket=DocketFactory.create(
                court=self.court,
                docket_number=docket_number,
                source=Docket.SCRAPER,
            ),
            case_name=case_name,
            case_name_full=case_name,
            source=source,
        )

    def make_scan_cluster(
        self,
        xml: str | bytes,
        citations: list[tuple[str, str, str]],
        source: str = ClusterSources.SCANNING_PROJECT,
        docket_number: str | None = None,
        case_name: str | None = None,
    ) -> OpinionCluster:
        """Make a cluster with a stored scan XML and citations."""
        cluster = self.make_cluster(docket_number, case_name, source)
        # The stored path is dated by `date_filed`, which the factory
        # leaves as a string until the cluster is read back
        cluster.refresh_from_db()
        cluster.filepath_xml_scan.save(
            "1-2-141-ne3d-251.xml",
            ContentFile(xml if isinstance(xml, bytes) else xml.encode()),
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
            xml,
            [("8", "N.Y.S.3d", "100"), ("11", "Misc. 3d", "134(A)")],
            docket_number="2021-0001",
        )
        lacking = self.make_scan_cluster(
            xml, [("8", "N.Y.S.3d", "100")], docket_number="2021-0001"
        )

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

    def test_reports_a_citation_a_cluster_of_the_same_case_may_have(
        self,
    ) -> None:
        """Is a citation another cluster has reported, unless another case?

        Only a cluster whose docket number and case name both differ is
        another case.
        """
        cases = [
            ("same docket number", "2021-0001", "State v. Sanford"),
            ("same case name", "2021-0002", "State v. Carlier"),
            ("case name with fewer words", "2021-0002", "Carlier"),
            ("no docket number", "", "State v. Sanford"),
            ("no case name", "2021-0002", ""),
        ]
        for page, (description, docket_number, case_name) in enumerate(
            cases, start=100
        ):
            with self.subTest(description):
                cluster = self.make_scan_cluster(
                    make_scan_xml("141 N.E.3d 251", [f"2020-Ohio-{page}"]),
                    [("141", "N.E.3d", "251")],
                    docket_number="2021-0001",
                    case_name="State v. Carlier Jr.",
                )
                other = self.make_cluster(docket_number, case_name)
                self.add_citation(other, "2020", "Ohio", str(page))

                rows = self.run_backfill()

                self.assertEqual(
                    self.citation_keys(cluster), {("141", "N.E.3d", "251")}
                )
                self.assertEqual(
                    [
                        (r["label"], r["other_cluster_ids"], r["result"])
                        for r in rows
                        if r["cluster_id"] == str(cluster.pk)
                    ][-1:],
                    [("duplicate", str(other.pk), "reported")],
                )

    def test_adds_a_citation_shared_with_other_cases(self) -> None:
        """Is a citation added when the clusters having it are other cases?

        The decisions printed on one table page share its citation, and
        those announced together share a neutral citation.
        """
        cluster = self.make_scan_cluster(
            make_scan_xml(
                "176 N.E.3d 54", ["165 Ohio St.3d 1432 2021-Ohio-3837"]
            ),
            [("176", "N.E.3d", "54")],
            docket_number="2020-1503",
            case_name="State v. Towns",
        )
        other = self.make_cluster("2021-1198", "Bennett v. Ohio Redistricting")
        self.add_citation(other, "165", "Ohio St. 3d", "1432")
        self.add_citation(other, "2021", "Ohio", "3837")

        rows = self.run_backfill()

        self.assertEqual(
            self.citation_keys(cluster),
            {
                ("176", "N.E.3d", "54"),
                ("165", "Ohio St. 3d", "1432"),
                ("2021", "Ohio", "3837"),
            },
        )
        self.assertEqual(
            [(r["label"], r["other_cluster_ids"], r["result"]) for r in rows],
            [("add", "", "added"), ("add", "", "added")],
        )

    def test_dry_run_and_real_run_agree_on_clusters_lacking_one_citation(
        self,
    ) -> None:
        """Do both runs label alike two clusters lacking the same citation?

        Two other cases both get it. Of two clusters of one case, the first
        gets it and the other is reported as its duplicate, though in a
        dry run the first doesn't have it yet.
        """
        xml = make_scan_xml("176 N.E.3d 54", ["165 Ohio St.3d 1432"])
        towns = self.make_scan_cluster(
            xml, [("176", "N.E.3d", "54")], docket_number="2020-1503"
        )
        sanford = self.make_scan_cluster(
            xml, [("176", "N.E.3d", "54")], docket_number="2021-0801"
        )
        sanford_again = self.make_scan_cluster(
            xml,
            [("176", "N.E.3d", "54")],
            docket_number="2021-0801",
            case_name=OpinionCluster.objects.get(pk=sanford.pk).case_name,
        )
        expected_labels = [
            (str(towns.pk), "add", ""),
            (str(sanford.pk), "add", ""),
            (str(sanford_again.pk), "duplicate", str(sanford.pk)),
        ]

        for dry_run, added in ((True, "would_add"), (False, "added")):
            with self.subTest(dry_run=dry_run):
                self.output.unlink(missing_ok=True)

                rows = self.run_backfill(dry_run=dry_run)

                self.assertEqual(
                    [
                        (r["cluster_id"], r["label"], r["other_cluster_ids"])
                        for r in rows
                    ],
                    expected_labels,
                )
                self.assertEqual(
                    [r["result"] for r in rows], [added, added, "reported"]
                )
        for cluster, has_it in (
            (towns, True),
            (sanford, True),
            (sanford_again, False),
        ):
            self.assertEqual(
                ("165", "Ohio St. 3d", "1432") in self.citation_keys(cluster),
                has_it,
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

    def test_reports_a_storage_error_and_goes_on(self) -> None:
        """Does a storage error on one cluster leave the others read?

        Storage raises errors other than a missing file, e.g. when S3
        throttles requests past the client's retries.
        """
        xml = make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"])
        failing = self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
        other = self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])

        def read_xml(cluster: OpinionCluster) -> str:
            if cluster.pk == failing.pk:
                raise ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")
            return read_stored_scan_xml(cluster)

        with (
            mock.patch(
                f"{COMMAND_MODULE}.read_stored_scan_xml", side_effect=read_xml
            ),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
        ):
            rows = self.run_backfill()

        self.assertEqual(
            [(r["cluster_id"], r["label"], r["result"]) for r in rows],
            [
                (str(failing.pk), "xml_error", "reported"),
                (str(other.pk), "add", "added"),
            ],
        )
        self.assertEqual(rows[0]["scan_file"], failing.filepath_xml_scan.name)
        mock_logger.exception.assert_called_once_with(
            mock.ANY, failing.filepath_xml_scan.name, failing.pk
        )
        self.assertEqual(len(self.citation_keys(failing)), 1)

    def test_reports_a_scan_xml_that_isnt_utf_8(self) -> None:
        """Is a stored XML that can't be decoded reported?"""
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["State v. Peña"]).encode(
                "latin-1"
            ),
            [("141", "N.E.3d", "251")],
        )

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            rows = self.run_backfill()

        self.assertEqual(
            [(r["cluster_id"], r["label"]) for r in rows],
            [(str(cluster.pk), "xml_error")],
        )
        mock_logger.exception.assert_called_once()

    def test_a_stopped_run_logs_where_to_resume(self) -> None:
        """Does a run stopped by a database error log where to resume?

        A database error isn't reported per cluster, since it would fail
        every cluster after it. Resuming where the log says writes no row
        twice.
        """
        xml = make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"])
        clusters = [
            self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
            for _ in range(3)
        ]

        def find(cluster: Any, *args: Any) -> Any:
            if cluster.cluster_id == clusters[1].pk:
                raise DatabaseError("connection lost")
            return find_missing_citations(cluster, *args)

        with (
            mock.patch(
                f"{COMMAND_MODULE}.find_missing_citations", side_effect=find
            ),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            self.assertRaises(DatabaseError),
        ):
            self.run_backfill(dry_run=True)

        _, stopped_at, _, hint = mock_logger.error.call_args.args
        self.assertEqual(stopped_at, f" at cluster {clusters[1].pk}")
        self.assertEqual(hint, f"Resume with --start-after {clusters[0].pk}.")

        rows = self.run_backfill(dry_run=True, start_after=clusters[0].pk)

        self.assertEqual(
            [r["cluster_id"] for r in rows], [str(c.pk) for c in clusters]
        )

    def test_locks_the_citations_with_the_importers_keys(self) -> None:
        """Are the scan's citations locked before they are checked again?

        The keys are the ones `import_scanned_opinions` locks, so an import
        of a case with one of them can't add it to another cluster between
        the check and the insert. A dry run, which adds nothing, doesn't
        lock.
        """
        xml = make_scan_xml(
            "141 N.E.3d 251", ["158 Ohio St.3d 1436 2020-Ohio-877"]
        )
        cluster = self.make_scan_cluster(xml, [("141", "N.E.3d", "251")])
        calls: list[str] = []

        def lock(keys: list[str]) -> None:
            calls.append("lock")
            self.assertEqual(
                keys,
                [
                    "scan_import:citation:141 N.E.3d 251",
                    "scan_import:citation:158 Ohio St. 3d 1436",
                    "scan_import:citation:2020-Ohio-877",
                ],
            )

        def find(*args: Any) -> Any:
            calls.append(f"find on {args[2]}")
            return find_missing_citations(*args)

        for dry_run, expected in (
            (True, ["find on default"]),
            (False, ["find on default", "lock", "find on default"]),
        ):
            calls.clear()
            with (
                self.subTest(dry_run=dry_run),
                mock.patch(
                    f"{COMMAND_MODULE}.acquire_scan_import_locks",
                    side_effect=lock,
                ),
                mock.patch(
                    f"{COMMAND_MODULE}.find_missing_citations",
                    side_effect=find,
                ),
            ):
                self.run_backfill(dry_run=dry_run)
                self.assertEqual(calls, expected)

        self.assertEqual(len(self.citation_keys(cluster)), 3)

    def test_checks_again_on_the_default_database_before_adding(
        self,
    ) -> None:
        """Is a citation added since the first check left out?

        The first check can read a replica that is behind, or an import
        can add the citation to a cluster of the same case right after it.
        """
        xml = make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"])
        cluster = self.make_scan_cluster(
            xml, [("141", "N.E.3d", "251")], docket_number="2021-0001"
        )
        before = cluster.date_modified
        holders: list[OpinionCluster] = []

        def find(*args: Any) -> Any:
            missing = find_missing_citations(*args)
            if not holders:
                # Another cluster of the case gets it after the first check
                holder = self.make_cluster(docket_number="2021-0001")
                self.add_citation(holder, "158", "Ohio St. 3d", "1436")
                holders.append(holder)
            return missing

        with mock.patch(
            f"{COMMAND_MODULE}.find_missing_citations", side_effect=find
        ):
            rows = self.run_backfill()

        self.assertEqual(
            [(r["label"], r["other_cluster_ids"], r["result"]) for r in rows],
            [("duplicate", str(holders[0].pk), "reported")],
        )
        self.assertEqual(
            self.citation_keys(cluster), {("141", "N.E.3d", "251")}
        )
        cluster.refresh_from_db()
        self.assertEqual(cluster.date_modified, before)

    def test_reports_a_citation_that_fails_to_be_added(self) -> None:
        """Is a citation `add_citations_to_cluster` doesn't add reported?

        It logs its failures instead of raising them.
        """
        cluster = self.make_scan_cluster(
            make_scan_xml("141 N.E.3d 251", ["158 Ohio St.3d 1436"]),
            [("141", "N.E.3d", "251")],
        )
        before = cluster.date_modified

        with mock.patch(f"{COMMAND_MODULE}.add_citations_to_cluster"):
            rows = self.run_backfill()

        self.assertEqual(
            [(r["label"], r["result"]) for r in rows], [("add", "add_failed")]
        )
        cluster.refresh_from_db()
        self.assertEqual(cluster.date_modified, before)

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
