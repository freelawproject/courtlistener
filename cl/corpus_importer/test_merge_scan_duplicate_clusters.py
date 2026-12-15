import csv
import tempfile
from datetime import date
from pathlib import Path
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from override_storage.storage import LocMemStorage

from cl.alerts.factories import AlertFactory
from cl.alerts.models import ScheduledAlertHit
from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.corpus_importer.management.commands.merge_scan_duplicate_clusters import (
    SkipPair,
    merge_pair,
)
from cl.corpus_importer.test_import_scanned_opinions import (
    SCAN_XML_PATH,
    empty_scan_storage,
    make_soup,
)
from cl.favorites.factories import NoteFactory
from cl.favorites.models import GenericCount
from cl.lib.storage import get_name_by_incrementing
from cl.scrapers.management.commands.merge_opinion_versions import (
    delete_version_related_objects,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.documents import (
    ES_CHILD_ID,
    OpinionClusterDocument,
    OpinionDocument,
)
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
    OpinionWithParentsFactory,
    ParentheticalFactory,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    Citation,
    ClusterRedirection,
    Court,
    Docket,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    Parenthetical,
    ParentheticalGroup,
)
from cl.tests.cases import TestCase
from cl.visualizations.factories import VisualizationFactory

IMPORT_MODULE = (
    "cl.corpus_importer.management.commands.import_scanned_opinions"
)
MERGE_MODULE = (
    "cl.corpus_importer.management.commands.merge_scan_duplicate_clusters"
)
SHARED_MODULE = "cl.scrapers.management.commands.merge_opinion_versions"


class MergeScanDuplicateClustersTest(TestCase):
    """Tests for the merge_scan_duplicate_clusters command.

    The duplicates are made by the import itself, with its matching turned
    off, so they are what a missed match left in the database.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(
            id="fladistctapp4", jurisdiction=Court.STATE_APPELLATE
        )
        cls.scan_xml = SCAN_XML_PATH.read_text(encoding="utf-8")
        opinion = make_soup(cls.scan_xml).select_one("opinion")
        if opinion is None:
            raise ValueError("The test XML must have an opinion")
        # The court's slip opinion lacks the disposition and judges lines
        # the reporter prints, so the scan's text is the longer one
        for element in opinion.select("disposition, judges"):
            element.decompose()
        cls.slip_text = opinion.get_text(" ")

    def setUp(self) -> None:
        """Number and empty the stored scan files, like the import's tests."""
        self.enterContext(
            mock.patch.object(
                LocMemStorage, "get_available_name", get_name_by_incrementing
            )
        )
        self.enterContext(empty_scan_storage())

    def make_original(
        self, docket_number: str = "4D2023-9999", opinion_count: int = 1
    ) -> OpinionCluster:
        """Make a court website cluster of the test scan's case.

        Its opinions have the slip opinion's text, shorter than the scan's.
        """
        docket = DocketFactory.create(
            court=self.court,
            source=Docket.SCRAPER,
            docket_number=docket_number,
            case_name="Merritt v. State",
        )
        cluster = OpinionClusterFactory.create(
            docket=docket,
            case_name="Merritt v. State",
            date_filed=date(2024, 5, 22),
            source=ClusterSources.COURT_WEBSITE,
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            attorneys="",
            judges="",
        )
        Citation.objects.create(
            cluster=cluster,
            volume=388,
            reporter="So. 3d",
            page="1",
            type=Citation.STATE_REGIONAL,
        )
        OpinionFactory.create_batch(
            opinion_count,
            cluster=cluster,
            plain_text=self.slip_text,
            html="",
        )
        return cluster

    def import_duplicate(self, xml: str | None = None) -> OpinionCluster:
        """Import a scan as a new cluster, as when the import missed a match."""
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            mock.patch(
                f"{IMPORT_MODULE}.find_existing_cluster", return_value=None
            ),
        ):
            Path(tmp_dir, "scan.xml").write_text(
                xml or self.scan_xml, encoding="utf-8"
            )
            call_command(
                "import_scanned_opinions", court_id=self.court.pk, path=tmp_dir
            )
        return OpinionCluster.objects.filter(
            source=ClusterSources.SCANNING_PROJECT
        ).latest("pk")

    def scan_from_another_reporter(self) -> str:
        """The test XML as another scan of the case, in another reporter."""
        return (
            self.scan_xml.replace("388 So. 3d 1", "49 Fla. L. Weekly D1100")
            .replace('scan-id="3593"', 'scan-id="4000"')
            .replace('opinion-id="12"', 'opinion-id="1"')
        )

    def scan_table_entry(
        self, citation: str = "388 So. 3d 1", scan_id: int = 3593
    ) -> str:
        """The test XML as a table entry, whose opinion is one word.

        Args:
            citation: The citation of the entry.
            scan_id: The scan id, which must differ between the scans of
                one reporter volume for the import to add each one.
        """
        start = self.scan_xml.index("<opinion>") + len("<opinion>")
        end = self.scan_xml.index("</opinion>")
        return (
            (self.scan_xml[:start] + "<p>Reversed.</p>" + self.scan_xml[end:])
            .replace("388 So. 3d 1", citation)
            .replace('scan-id="3593"', f'scan-id="{scan_id}"')
        )

    def scan_with_dissent(self) -> str:
        """The test XML with a dissent after its majority opinion."""
        return self.scan_xml.replace(
            "</opinion>",
            '</opinion><opinion type="dissent"><author>WARNER, J.</author>'
            "<p>I respectfully dissent.</p></opinion>",
        )

    def run_command(
        self, rows: list[tuple[str | int, str | int]], **options: object
    ) -> list[dict[str, str]]:
        """Run the command over a CSV of (original, duplicate) ids.

        Returns:
            The rows of the result CSV.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path = Path(tmp_dir, "pairs.csv")
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["original_id", "duplicate_id"])
                writer.writerows(rows)
            results_path = Path(tmp_dir, "results.csv")
            call_command(
                "merge_scan_duplicate_clusters",
                str(csv_path),
                results=str(results_path),
                delay=0,
                **options,
            )
            with results_path.open(newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))

    def test_merge_on_different_dockets(self) -> None:
        """Does the original end as if the import had matched it?"""
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        duplicate = self.import_duplicate()
        scanned = duplicate.sub_opinions.get()
        scan_file = duplicate.filepath_xml_scan.name

        summary = merge_pair(original.pk, duplicate.pk)

        self.assertFalse(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )
        self.assertTrue(
            ClusterRedirection.objects.filter(
                deleted_cluster_id=duplicate.pk,
                cluster=original,
                reason=ClusterRedirection.DUPLICATE,
            ).exists()
        )
        original.refresh_from_db()
        scanned.refresh_from_db()
        old_opinion.refresh_from_db()
        self.assertEqual(
            (scanned.cluster_id, scanned.main_version, scanned.ordering_key),
            (original.pk, None, 1),
        )
        self.assertEqual(old_opinion.main_version, scanned)
        self.assertIsNone(old_opinion.ordering_key)
        self.assertEqual(original.filepath_xml_scan.name, scan_file)
        self.assertEqual(
            original.source,
            ClusterSources.merge_sources(
                ClusterSources.COURT_WEBSITE, ClusterSources.SCANNING_PROJECT
            ),
        )
        self.assertTrue(original.headmatter.startswith("<headmatter>"))
        self.assertIn("pro se", original.attorneys)
        self.assertIn("Gerber", original.judges)
        self.assertEqual(
            [str(c) for c in original.citations.all()], ["388 So. 3d 1"]
        )
        self.assertEqual(
            (
                summary.versions,
                summary.moved_opinions,
                summary.citations_added,
            ),
            ([(old_opinion.pk, scanned.pk)], [scanned.pk], []),
        )
        # Dockets are left alone
        self.assertEqual(
            Docket.objects.get(pk=original.docket_id).source, Docket.SCRAPER
        )
        duplicate_docket = Docket.objects.get(pk=duplicate.docket_id)
        self.assertFalse(duplicate_docket.clusters.exists())
        self.assertIsNone(summary.deleted_docket)

    def test_merge_on_the_same_docket(self) -> None:
        """Is a docket shared by the pair kept, even when asked to delete?"""
        original = self.make_original(docket_number="4D2023-2459")
        duplicate = self.import_duplicate()
        self.assertEqual(duplicate.docket_id, original.docket_id)

        summary = merge_pair(
            original.pk, duplicate.pk, delete_empty_docket=True
        )

        self.assertIsNone(summary.deleted_docket)
        self.assertEqual(
            list(OpinionCluster.objects.filter(docket=original.docket_id)),
            [original],
        )

    def test_merge_two_duplicates_of_an_original(self) -> None:
        """Does a second duplicate become a version of the first's scan?

        The import never replaces a cluster's scan, so the first scan
        merged stays the main opinion.
        """
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        first = self.import_duplicate()
        second = self.import_duplicate(self.scan_from_another_reporter())
        first_scan = first.sub_opinions.get()
        second_scan = second.sub_opinions.get()
        scan_file = first.filepath_xml_scan.name
        # As the import parsed it, whose reporter eyecite normalizes
        second_citation = str(second.citations.get())

        merge_pair(original.pk, first.pk)
        summary = merge_pair(original.pk, second.pk)

        original.refresh_from_db()
        old_opinion.refresh_from_db()
        second_scan.refresh_from_db()
        self.assertEqual(original.filepath_xml_scan.name, scan_file)
        self.assertEqual(
            list(original.sub_opinions.filter(main_version=None)),
            [first_scan],
        )
        self.assertEqual(old_opinion.main_version, first_scan)
        self.assertEqual(second_scan.main_version, first_scan)
        self.assertIsNone(second_scan.ordering_key)
        self.assertEqual(
            sorted(str(c) for c in original.citations.all()),
            sorted(["388 So. 3d 1", second_citation]),
        )
        self.assertEqual(summary.citations_added, [second_citation])
        self.assertEqual(
            ClusterRedirection.objects.filter(cluster=original).count(), 2
        )

    def test_merge_with_an_unpaired_scanned_opinion(self) -> None:
        """Does a scanned opinion without a match join as a main opinion?"""
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        duplicate = self.import_duplicate(self.scan_with_dissent())

        merge_pair(original.pk, duplicate.pk)

        old_opinion.refresh_from_db()
        lead, dissent = OpinionCluster.objects.get(
            pk=original.pk
        ).ordered_opinions
        self.assertEqual(
            [
                (lead.ordering_key, lead.type),
                (dissent.ordering_key, dissent.type),
            ],
            [(1, Opinion.LEAD), (2, Opinion.DISSENT)],
        )
        self.assertEqual(old_opinion.main_version, lead)
        self.assertIsNone(dissent.main_version)

    def test_merge_pairs_multiple_opinions(self) -> None:
        """Does each original opinion become a version of its scanned one?"""
        original = self.make_original()
        lead = original.sub_opinions.get()
        Opinion.objects.filter(pk=lead.pk).update(
            type=Opinion.COMBINED, author_str="Gerber", ordering_key=1
        )
        dissent = OpinionFactory.create(
            cluster=original,
            type=Opinion.DISSENT,
            author_str="Warner",
            plain_text="WARNER, J. I respectfully dissent.",
            ordering_key=2,
        )
        duplicate = self.import_duplicate(self.scan_with_dissent())

        merge_pair(original.pk, duplicate.pk)

        lead.refresh_from_db()
        dissent.refresh_from_db()
        scan_lead, scan_dissent = OpinionCluster.objects.get(
            pk=original.pk
        ).ordered_opinions
        self.assertIn("I respectfully dissent", scan_dissent.xml_scan)
        self.assertEqual(lead.main_version, scan_lead)
        self.assertEqual(dissent.main_version, scan_dissent)

    def test_unpaired_opinions_are_skipped(self) -> None:
        """Is nothing changed when the opinions can't be paired?"""
        original = self.make_original(opinion_count=2)
        duplicate = self.import_duplicate(self.scan_with_dissent())

        with self.assertRaisesMessage(SkipPair, "can't be paired"):
            merge_pair(original.pk, duplicate.pk)

        self.assertEqual(duplicate.sub_opinions.count(), 2)
        self.assertEqual(original.sub_opinions.count(), 2)
        self.assertFalse(ClusterRedirection.objects.exists())

    def test_references_follow_the_merge(self) -> None:
        """Do citations, parentheticals and user data follow the merge?"""
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        duplicate = self.import_duplicate()
        scanned = duplicate.sub_opinions.get()
        citing, other_citing = OpinionWithParentsFactory.create_batch(2)
        OpinionsCited.objects.create(
            citing_opinion=citing, cited_opinion=scanned
        )
        OpinionsCited.objects.create(
            citing_opinion=citing, cited_opinion=old_opinion
        )
        OpinionsCited.objects.create(
            citing_opinion=other_citing, cited_opinion=old_opinion
        )
        parenthetical = ParentheticalFactory.create(
            describing_opinion=citing, described_opinion=scanned
        )
        note = NoteFactory.create(content_object=duplicate)
        scotus_map = VisualizationFactory.create(cluster_start=duplicate)
        scotus_map.clusters.add(duplicate)
        GenericCount.objects.create(label=f"o.{duplicate.pk}:view", value=5)
        GenericCount.objects.create(label=f"o.{original.pk}:view", value=2)
        alert = AlertFactory.create()
        hit = ScheduledAlertHit.objects.create(
            user=alert.user,
            alert=alert,
            document_content={},
            content_type=ContentType.objects.get_for_model(Opinion),
            object_id=duplicate.pk,
        )

        merge_pair(original.pk, duplicate.pk)

        self.assertEqual(
            sorted(
                OpinionsCited.objects.values_list(
                    "citing_opinion", "cited_opinion"
                )
            ),
            sorted([(citing.pk, scanned.pk), (other_citing.pk, scanned.pk)]),
        )
        original.refresh_from_db()
        self.assertEqual(original.citation_count, 2)
        parenthetical.refresh_from_db()
        self.assertEqual(parenthetical.described_opinion, scanned)
        self.assertEqual(
            list(ParentheticalGroup.objects.values_list("opinion", flat=True)),
            [scanned.pk],
        )
        note.refresh_from_db()
        self.assertEqual(note.object_id, original.pk)
        scotus_map.refresh_from_db()
        self.assertEqual(scotus_map.cluster_start, original)
        self.assertEqual(list(scotus_map.clusters.all()), [original])
        self.assertEqual(
            list(GenericCount.objects.values_list("label", "value")),
            [(f"o.{original.pk}:view", 7)],
        )
        hit.refresh_from_db()
        self.assertEqual(hit.object_id, original.pk)

    def test_search_documents_follow_the_moved_opinions(self) -> None:
        """Is a moved opinion's document removed and indexed again?

        Its old document has the duplicate's routing, which deleting the
        duplicate cluster doesn't remove.
        """
        original = self.make_original()
        duplicate = self.import_duplicate()
        scanned = duplicate.sub_opinions.get()

        with (
            mock.patch(f"{MERGE_MODULE}.chain") as mock_chain,
            mock.patch(f"{MERGE_MODULE}.es_save_document") as mock_save,
            mock.patch(
                f"{MERGE_MODULE}.remove_document_from_es_index"
            ) as mock_remove,
            mock.patch(f"{IMPORT_MODULE}.remove_document_from_es_index"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            merge_pair(original.pk, duplicate.pk)

        mock_remove.si.assert_called_once_with(
            OpinionDocument.__name__,
            ES_CHILD_ID(scanned.pk).OPINION,
            duplicate.pk,
        )
        mock_save.si.assert_called_once_with(
            scanned.pk, "search.Opinion", OpinionDocument.__name__, True
        )
        mock_chain.assert_called_once_with(
            mock_remove.si.return_value, mock_save.si.return_value
        )
        mock_save.delay.assert_called_once_with(
            original.pk,
            "search.OpinionCluster",
            OpinionClusterDocument.__name__,
            True,
        )

    def test_empty_scan_docket_is_deleted_when_asked(self) -> None:
        """Is the duplicate's docket deleted only once nothing is left on it?"""
        original = self.make_original()
        first = self.import_duplicate()
        second = self.import_duplicate(self.scan_from_another_reporter())
        scan_docket = first.docket
        self.assertEqual(
            (second.docket_id, scan_docket.source),
            (scan_docket.pk, Docket.SCANNING_PROJECT),
        )

        first_summary = merge_pair(
            original.pk, first.pk, delete_empty_docket=True
        )
        second_summary = merge_pair(
            original.pk, second.pk, delete_empty_docket=True
        )

        self.assertIsNone(first_summary.deleted_docket)
        self.assertEqual(second_summary.deleted_docket, scan_docket.pk)
        self.assertFalse(Docket.objects.filter(pk=scan_docket.pk).exists())
        self.assertTrue(Docket.objects.filter(pk=original.docket_id).exists())

    def test_skip_reasons(self) -> None:
        """Is a pair that must not be merged skipped with its reason?"""
        original = self.make_original()
        duplicate = self.import_duplicate()
        not_scanned = self.make_original()
        ClusterRedirection.objects.create(
            deleted_cluster_id=999_999_998,
            cluster=None,
            reason=ClusterRedirection.SEALED,
        )
        for message, original_id, duplicate_id, reason in [
            ("same cluster", original.pk, original.pk, "the same cluster"),
            ("missing duplicate", original.pk, 0, "doesn't exist"),
            ("missing original", 0, duplicate.pk, "cluster 0 doesn't exist"),
            (
                "not scan-created",
                original.pk,
                not_scanned.pk,
                "not only the scanning project",
            ),
            ("sealed original", 999_999_998, duplicate.pk, "court order"),
        ]:
            with (
                self.subTest(message),
                self.assertRaisesMessage(SkipPair, reason),
            ):
                merge_pair(original_id, duplicate_id)
        self.assertTrue(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )

    def test_different_courts_need_the_csv_courts(self) -> None:
        """Is a pair in different courts merged only if the CSV says so?"""
        original = self.make_original()
        duplicate = self.import_duplicate()
        other_court = CourtFactory.create(id="fladistctapp5")
        Docket.objects.filter(pk=duplicate.docket_id).update(court=other_court)

        with self.assertRaisesMessage(
            SkipPair, "courts fladistctapp4 and fladistctapp5"
        ):
            merge_pair(original.pk, duplicate.pk)
        summary = merge_pair(
            original.pk, duplicate.pk, ("fladistctapp4", "fladistctapp5")
        )

        self.assertEqual(summary.merged_into, original.pk)

    def test_redirected_original_is_followed(self) -> None:
        """Is a duplicate merged into the cluster its original went to?"""
        original = self.make_original()
        duplicate = self.import_duplicate()
        ClusterRedirection.objects.create(
            deleted_cluster_id=999_999_999,
            cluster=original,
            reason=ClusterRedirection.DUPLICATE,
        )

        summary = merge_pair(999_999_999, duplicate.pk)

        self.assertEqual(summary.merged_into, original.pk)
        self.assertFalse(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )

    def test_dry_run_changes_nothing(self) -> None:
        """Does a dry run log the merge but leave the database as it was?"""
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        duplicate = self.import_duplicate()
        scanned = duplicate.sub_opinions.get()

        [result] = self.run_command(
            [(original.pk, duplicate.pk)], dry_run=True
        )

        self.assertEqual(
            (result["outcome"], result["moved_opinions"]),
            ("would merge", str(scanned.pk)),
        )
        self.assertTrue(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )
        self.assertFalse(ClusterRedirection.objects.exists())
        scanned.refresh_from_db()
        old_opinion.refresh_from_db()
        original.refresh_from_db()
        self.assertEqual(scanned.cluster_id, duplicate.pk)
        self.assertIsNone(old_opinion.main_version)
        self.assertFalse(original.filepath_xml_scan)
        self.assertEqual(original.source, ClusterSources.COURT_WEBSITE)

    def test_dry_run_plans_a_later_duplicate_after_the_earlier(self) -> None:
        """Does a dry run plan a second duplicate with the first merged?"""
        original = self.make_original()
        first = self.import_duplicate()
        second = self.import_duplicate(self.scan_from_another_reporter())
        first_scan = first.sub_opinions.get()
        second_scan = second.sub_opinions.get()

        results = self.run_command(
            [(original.pk, first.pk), (original.pk, second.pk)], dry_run=True
        )

        self.assertEqual(
            [(r["outcome"], r["versions"]) for r in results][1],
            ("would merge", f"{second_scan.pk}>{first_scan.pk}"),
        )
        self.assertEqual(
            OpinionCluster.objects.filter(
                pk__in=[first.pk, second.pk]
            ).count(),
            2,
        )
        self.assertFalse(ClusterRedirection.objects.exists())

    def test_citations_are_moved_without_parsing_them_again(self) -> None:
        """Is a citation eyecite can't read back from its text kept?"""
        original = self.make_original()
        duplicate = self.import_duplicate()
        Citation.objects.create(
            cluster=duplicate,
            volume=2021,
            reporter="NMSC",
            page="3",
            type=Citation.NEUTRAL,
        )

        summary = merge_pair(original.pk, duplicate.pk)

        self.assertEqual(summary.citations_added, ["2021 NMSC 3"])
        self.assertEqual(
            sorted(str(c) for c in original.citations.all()),
            ["2021 NMSC 3", "388 So. 3d 1"],
        )

    def test_rerun_skips_merged_rows(self) -> None:
        """Is a row merged before skipped, and a failing row passed over?"""
        original = self.make_original()
        duplicate = self.import_duplicate()
        rows: list[tuple[str | int, str | int]] = [
            ("not an id", duplicate.pk),
            (original.pk, duplicate.pk),
        ]

        first_run = self.run_command(rows)
        opinion_count = Opinion.objects.count()
        second_run = self.run_command(rows, start_row=1)

        self.assertEqual(
            [(r["row"], r["outcome"]) for r in first_run],
            [("0", "failed"), ("1", "merged")],
        )
        self.assertEqual(
            [(r["row"], r["outcome"], r["reason"]) for r in second_run],
            [
                (
                    "1",
                    "skipped",
                    f"the duplicate was already merged into {original.pk}",
                )
            ],
        )
        self.assertEqual(Opinion.objects.count(), opinion_count)
        self.assertEqual(ClusterRedirection.objects.count(), 1)

    def test_longer_original_text_stays_main(self) -> None:
        """Is a scan shorter than the original's text made its version?

        The original's text, citations and parentheticals stay shown and
        indexed, and the scan still brings its cluster data.
        """
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        Opinion.objects.filter(pk=old_opinion.pk).update(
            html_with_citations=f"<p>{self.slip_text}</p>"
        )
        duplicate = self.import_duplicate(
            self.scan_table_entry("49 Fla. L. Weekly D1100")
        )
        scanned = duplicate.sub_opinions.get()
        added_citation = str(duplicate.citations.get())
        cited, scan_cited = OpinionWithParentsFactory.create_batch(2)
        OpinionsCited.objects.create(
            citing_opinion=old_opinion, cited_opinion=cited
        )
        OpinionsCited.objects.create(
            citing_opinion=scanned, cited_opinion=scan_cited
        )
        parenthetical = ParentheticalFactory.create(
            describing_opinion=old_opinion, described_opinion=cited
        )

        summary = merge_pair(original.pk, duplicate.pk)

        original.refresh_from_db()
        old_opinion.refresh_from_db()
        scanned.refresh_from_db()
        self.assertEqual(summary.versions, [(scanned.pk, old_opinion.pk)])
        self.assertEqual(
            (scanned.cluster_id, scanned.main_version, scanned.ordering_key),
            (original.pk, old_opinion, None),
        )
        self.assertIsNone(old_opinion.main_version)
        self.assertEqual(list(original.ordered_opinions), [old_opinion])
        self.assertEqual(
            old_opinion.html_with_citations, f"<p>{self.slip_text}</p>"
        )
        self.assertEqual(
            list(
                OpinionsCited.objects.values_list(
                    "citing_opinion", "cited_opinion"
                )
            ),
            [(old_opinion.pk, cited.pk)],
        )
        self.assertTrue(
            Parenthetical.objects.filter(pk=parenthetical.pk).exists()
        )
        self.assertEqual(
            sorted(str(c) for c in original.citations.all()),
            sorted(["388 So. 3d 1", added_citation]),
        )
        self.assertTrue(original.filepath_xml_scan)
        self.assertIn("pro se", original.attorneys)

    def test_words_joined_by_entities_are_counted(self) -> None:
        """Are words that court HTML separates by &nbsp; counted apart?"""
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        longer_text = (
            f"{self.slip_text} The mandate shall issue forthwith, and the "
            "circuit court shall promptly hold the evidentiary hearing."
        )
        Opinion.objects.filter(pk=old_opinion.pk).update(
            html_with_citations=longer_text.replace(" ", "&nbsp;")
        )
        duplicate = self.import_duplicate()
        scanned = duplicate.sub_opinions.get()

        summary = merge_pair(original.pk, duplicate.pk)

        self.assertEqual(summary.versions, [(scanned.pk, old_opinion.pk)])

    def test_tie_keeps_the_original_text(self) -> None:
        """Is the original's opinion kept when neither text is longer?"""
        for message, no_text, scan_id in [
            ("same number of words", False, 3593),
            ("no text on either side", True, 4000),
        ]:
            with self.subTest(message):
                original = self.make_original()
                old_opinion = original.sub_opinions.get()
                duplicate = self.import_duplicate(
                    self.scan_xml.replace(
                        'scan-id="3593"', f'scan-id="{scan_id}"'
                    )
                )
                scanned = duplicate.sub_opinions.get()
                Opinion.objects.filter(pk=old_opinion.pk).update(
                    plain_text="" if no_text else scanned.clean_text
                )
                if no_text:
                    Opinion.objects.filter(pk=scanned.pk).update(
                        xml_scan="", html_with_citations=""
                    )
                    scanned.contents.update(content="")

                summary = merge_pair(original.pk, duplicate.pk)

                self.assertEqual(
                    summary.versions, [(scanned.pk, old_opinion.pk)]
                )

    def test_scan_text_is_read_from_its_content(self) -> None:
        """Is a scan's text read from its OpinionContent without XML?"""
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        duplicate = self.import_duplicate()
        scanned = duplicate.sub_opinions.get()
        self.assertTrue(scanned.contents.filter(is_main_version=True).exists())
        Opinion.objects.filter(pk=scanned.pk).update(
            xml_scan="", html_with_citations=""
        )

        summary = merge_pair(original.pk, duplicate.pk)

        self.assertEqual(summary.versions, [(old_opinion.pk, scanned.pk)])

    def test_longer_text_of_another_decision_is_skipped(self) -> None:
        """Is a longer scan that lacks the original's text skipped?

        It's another decision of the case, which mustn't hide the
        original's.
        """
        original = self.make_original()
        old_opinion = original.sub_opinions.get()
        Opinion.objects.filter(pk=old_opinion.pk).update(
            plain_text="The motion to exclude the expert testimony is denied. "
            * 20
        )
        duplicate = self.import_duplicate()

        with self.assertRaisesMessage(
            SkipPair,
            "the duplicate's longer text would replace the original's, of "
            "which it has only 0%",
        ):
            merge_pair(original.pk, duplicate.pk)

        self.assertTrue(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )

    def test_conflicting_citations_are_skipped(self) -> None:
        """Is a pair skipped when a reporter would get two citations?"""
        for message, citation, scan_id in [
            ("other volume", "389 So. 3d 1", 4000),
            ("other page", "388 So. 3d 5", 4001),
        ]:
            with self.subTest(message):
                original = self.make_original()
                duplicate = self.import_duplicate(
                    self.scan_table_entry(citation, scan_id)
                )

                with self.assertRaisesMessage(
                    SkipPair,
                    f"its citation {citation} conflicts with 388 So. 3d 1 "
                    f"of cluster {original.pk}",
                ):
                    merge_pair(original.pk, duplicate.pk)

                self.assertTrue(
                    OpinionCluster.objects.filter(pk=duplicate.pk).exists()
                )
                self.assertEqual(
                    [str(c) for c in original.citations.all()],
                    ["388 So. 3d 1"],
                )

    def test_conflicting_duplicates_are_skipped_in_any_order(self) -> None:
        """Are two duplicates whose citations conflict both skipped?

        Their other duplicate is merged, whatever the order of the rows.
        """
        original = self.make_original()
        first = self.import_duplicate(
            self.scan_table_entry("49 Fla. L. Weekly D1100", 4000)
        )
        second = self.import_duplicate(
            self.scan_table_entry("49 Fla. L. Weekly D1200", 4001)
        )
        other = self.import_duplicate()
        rows: list[tuple[str | int, str | int]] = [
            (original.pk, first.pk),
            (original.pk, other.pk),
            (original.pk, second.pk),
        ]

        outcomes = []
        for order in (rows, rows[::-1]):
            results = self.run_command(order, dry_run=True)
            outcomes.append(
                sorted((r["duplicate_id"], r["outcome"]) for r in results)
            )
        results = self.run_command(rows[::-1])

        expected = sorted(
            [
                (str(first.pk), "skipped"),
                (str(second.pk), "skipped"),
                (str(other.pk), "would merge"),
            ]
        )
        self.assertEqual(outcomes, [expected, expected])
        self.assertEqual(
            sorted((r["duplicate_id"], r["outcome"]) for r in results),
            sorted(
                [
                    (str(first.pk), "skipped"),
                    (str(second.pk), "skipped"),
                    (str(other.pk), "merged"),
                ]
            ),
        )
        reasons = {r["duplicate_id"]: r["reason"] for r in results}
        self.assertIn(f"of cluster {second.pk}", reasons[str(first.pk)])
        self.assertIn(f"of cluster {first.pk}", reasons[str(second.pk)])

    def test_far_end_parenthetical_groups_are_repaired(self) -> None:
        """Are the groups a version's parentheticals were in computed again?

        The groups belong to the cluster the version describes, outside
        the pair, and one deleted with its representative leaves the
        group's other parentheticals without one. They must end as a
        regroup of the cluster would leave them, without rewriting the
        groups that kept their members.
        """
        original = self.make_original()
        duplicate = self.import_duplicate(self.scan_table_entry())
        scanned = duplicate.sub_opinions.get()
        described, other_describing, third_describing = (
            OpinionWithParentsFactory.create_batch(3)
        )
        holding = "holding that a confession of error requires a hearing"
        by_version = ParentheticalFactory.create(
            describing_opinion=scanned,
            described_opinion=described,
            text=holding,
            score=0.9,
        )
        by_other = ParentheticalFactory.create(
            describing_opinion=other_describing,
            described_opinion=described,
            text=holding,
            score=0.1,
        )
        kept = ParentheticalFactory.create(
            describing_opinion=third_describing,
            described_opinion=described,
            text="explaining the standard for postconviction DNA testing",
            score=0.6,
        )
        changed_group = ParentheticalGroup.objects.create(
            opinion=described, representative=by_version, score=0.6, size=2
        )
        changed_group.parentheticals.set([by_version, by_other])
        kept_group = ParentheticalGroup.objects.create(
            opinion=described, representative=kept, score=0.2, size=1
        )
        kept_group.parentheticals.set([kept])

        merge_pair(original.pk, duplicate.pk)

        scanned.refresh_from_db()
        self.assertIsNotNone(scanned.main_version)
        self.assertFalse(
            Parenthetical.objects.filter(pk=by_version.pk).exists()
        )
        self.assertFalse(
            Parenthetical.objects.filter(
                described_opinion=described, group=None
            ).exists()
        )

        def get_groups() -> list[tuple[int, int, float]]:
            return sorted(
                (group.representative_id, group.size, round(group.score, 6))
                for group in ParentheticalGroup.objects.filter(
                    opinion=described
                )
            )

        repaired = get_groups()
        self.assertEqual(repaired, [(by_other.pk, 1, 0.05), (kept.pk, 1, 0.3)])
        self.assertTrue(
            ParentheticalGroup.objects.filter(pk=kept_group.pk).exists()
        )
        create_parenthetical_groups(described.cluster)
        self.assertEqual(get_groups(), repaired)

    def test_shared_helper_only_regroups_the_version_cluster(self) -> None:
        """Does the helper the import and scrapers share keep its cost?

        It never regroups the clusters the version describes, which can
        have thousands of parentheticals; this command repairs their groups
        itself.
        """
        version, described = OpinionWithParentsFactory.create_batch(2)
        ParentheticalFactory.create(
            describing_opinion=version, described_opinion=described
        )

        with mock.patch(
            f"{SHARED_MODULE}.create_parenthetical_groups"
        ) as regroup:
            delete_version_related_objects(version)

        self.assertNotIn(mock.call(described.cluster), regroup.call_args_list)

    def test_case_names_of_one_case_are_merged(self) -> None:
        """Is a pair merged when its names share a party, however written?

        The scan's case name is "Larry B. Merritt v. State of Florida".
        """
        for scan_id, case_name in enumerate(
            [
                "MERRITT v. STATE OF FLORIDA",
                "L. B. Merritt v. State",
                "Merritt, L. v. Fla. Dept. of Corrections",
            ],
            start=4000,
        ):
            with self.subTest(case_name):
                original = self.make_original()
                OpinionCluster.objects.filter(pk=original.pk).update(
                    case_name=case_name
                )
                duplicate = self.import_duplicate(
                    self.scan_xml.replace(
                        'scan-id="3593"', f'scan-id="{scan_id}"'
                    )
                )

                summary = merge_pair(original.pk, duplicate.pk)

                self.assertEqual(summary.merged_into, original.pk)

    def test_case_names_of_other_parties_are_skipped(self) -> None:
        """Is a pair skipped when its names don't show the same parties?

        A scanned table entry can carry the docket number of the case next
        to it, so only the names tell the two decisions apart.
        """
        original = self.make_original()
        duplicate = self.import_duplicate()
        for case_name, reason in [
            ("Christina Paylan v. Dept. of Health", "share no party"),
            ("Com. v. Smith, J.", "share no party"),
            ("Smith v. State of Florida", "share no party"),
            ("State of Florida", "can't be compared, one names no party"),
        ]:
            OpinionCluster.objects.filter(pk=original.pk).update(
                case_name=case_name
            )
            with (
                self.subTest(case_name),
                self.assertRaisesMessage(
                    SkipPair,
                    f"the case names {case_name!r} and 'Larry B. Merritt v. "
                    f"State of Florida' {reason}",
                ),
            ):
                merge_pair(original.pk, duplicate.pk)
        self.assertTrue(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )

    def test_citation_the_original_has_is_no_conflict(self) -> None:
        """Is a duplicate merged when its citation is already the original's?

        The original's own second citation in the reporter is no conflict
        with the duplicate's.
        """
        original = self.make_original()
        Citation.objects.create(
            cluster=original,
            volume=389,
            reporter="So. 3d",
            page="5",
            type=Citation.STATE_REGIONAL,
        )
        duplicate = self.import_duplicate()

        summary = merge_pair(original.pk, duplicate.pk)

        self.assertEqual(summary.citations_added, [])
        self.assertEqual(original.citations.count(), 2)
