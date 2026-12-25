import csv
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import override_settings

from cl.people_db.factories import PersonFactory
from cl.search.cluster_sources import ClusterSources
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
    OpinionsCitedByRECAPDocumentFactory,
    ParentheticalFactory,
    RECAPDocumentFactory,
)
from cl.search.models import (
    SEARCH_TYPES,
    Citation,
    ClusterRedirection,
    Docket,
    DocketEntry,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    ParentheticalGroup,
)
from cl.tests.cases import TestCase

MERGE_MODULE = (
    "cl.corpus_importer.management.commands.merge_scan_duplicate_clusters"
)


def add_citation(
    cluster: OpinionCluster, volume: int, reporter: str = "So. 3d"
) -> None:
    """Give a cluster a citation, in So. 3d by default."""
    Citation.objects.create(
        cluster=cluster,
        volume=volume,
        reporter=reporter,
        page="1",
        type=Citation.STATE_REGIONAL,
    )


class MergeScanDuplicateClustersTest(TestCase):
    """Tests for the merge_scan_duplicate_clusters command."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(id="fladistctapp")

    def make_cluster(
        self, source: str, text: str, case_name: str, **cluster_fields
    ) -> OpinionCluster:
        """Make a cluster with one opinion on a docket of its own.

        A scanned cluster's docket is one the scan import created.
        """
        docket = DocketFactory.create(
            court=self.court,
            source=(
                Docket.SCANNING_PROJECT
                if source == ClusterSources.SCANNING_PROJECT
                else Docket.SCRAPER
            ),
            case_name=case_name,
            docket_number="1D24-100",
        )
        cluster = OpinionClusterFactory.create(
            docket=docket,
            source=source,
            case_name=case_name,
            date_filed="2024-05-22",
            **cluster_fields,
        )
        OpinionFactory.create(
            cluster=cluster, plain_text="", html="", xml_scan=text
        )
        return cluster

    def make_pair(self) -> tuple[OpinionCluster, OpinionCluster]:
        """Make an original with full text and a scanned table entry of it."""
        original = self.make_cluster(
            ClusterSources.COURT_WEBSITE,
            "<p>The full text of the opinion.</p>",
            "Merritt v. State",
            disposition="Affirmed",
            headmatter="",
            judges="Warner",
        )
        duplicate = self.make_cluster(
            ClusterSources.SCANNING_PROJECT,
            "<p>Affirmed.</p>",
            "Edward Merritt v. State of Florida",
            disposition="Reversed",
            headmatter="<p>Merritt v. State</p>",
            history="<p>Appeal from the Circuit Court.</p>",
            judges="Warner, Authority, Duty",
            filepath_xml_scan="scans/merritt.xml",
        )
        add_citation(duplicate, 388)
        return original, duplicate

    def run_command(
        self, pairs: list[tuple[OpinionCluster, OpinionCluster]], **options
    ) -> list[dict[str, str]]:
        """Run the command on a CSV of the pairs and read its results."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path, results = Path(tmp_dir, "in.csv"), Path(tmp_dir, "out")
            with csv_path.open("w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["original_id", "duplicate_id"])
                for original, duplicate in pairs:
                    writer.writerow([original.pk, duplicate.pk])
            call_command(
                "merge_scan_duplicate_clusters",
                csv_path,
                results=results,
                **options,
            )
            with results.open() as f:
                return list(csv.DictReader(f))

    def test_merge(self) -> None:
        """The duplicate is merged and what refers to it follows."""
        original, duplicate = self.make_pair()
        keep = original.sub_opinions.get()
        scan = duplicate.sub_opinions.get()
        citation = duplicate.citations.get()
        citing = OpinionFactory.create(
            cluster=self.make_cluster(
                ClusterSources.COURT_WEBSITE, "text", "Doe v. Roe"
            )
        )
        OpinionsCited.objects.create(citing_opinion=citing, cited_opinion=scan)
        ParentheticalFactory.create(
            describing_opinion=citing, described_opinion=scan
        )
        document = RECAPDocumentFactory.create()
        OpinionsCitedByRECAPDocumentFactory.create(
            citing_document=document, cited_opinion=scan
        )
        duplicate_docket = duplicate.docket_id

        results = self.run_command([(original, duplicate)])

        self.assertEqual(results[0]["outcome"], "merged")
        self.assertEqual(results[0]["reason"], "")
        self.assertFalse(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )
        self.assertFalse(Opinion.objects.filter(pk=scan.pk).exists())
        self.assertFalse(Docket.objects.filter(pk=duplicate_docket).exists())
        self.assertTrue(
            ClusterRedirection.objects.filter(
                deleted_cluster_id=duplicate.pk,
                cluster=original,
                reason=ClusterRedirection.DUPLICATE,
            ).exists()
        )
        original.refresh_from_db()
        keep.refresh_from_db()
        # The original's text and values are kept, its empty ones filled
        self.assertEqual(keep.xml_scan, "<p>The full text of the opinion.</p>")
        self.assertEqual(original.disposition, "Affirmed")
        self.assertEqual(original.judges, "Warner")
        self.assertEqual(
            original.history, "<p>Appeal from the Circuit Court.</p>"
        )
        self.assertEqual(original.filepath_xml_scan.name, "scans/merritt.xml")
        # The duplicate's citation row is moved as it was
        self.assertEqual(original.citations.get(), citation)
        self.assertTrue(
            OpinionsCited.objects.filter(
                citing_opinion=citing, cited_opinion=keep
            ).exists()
        )
        self.assertEqual(original.citation_count, 1)
        self.assertEqual(keep.parentheticals.get().describing_opinion, citing)
        self.assertEqual(ParentheticalGroup.objects.get().opinion, keep)
        self.assertEqual(keep.citing_documents.get().citing_document, document)

        rerun = self.run_command([(original, duplicate)])
        self.assertEqual(rerun[0]["outcome"], "skipped")
        self.assertEqual(
            rerun[0]["reason"], "the duplicate was already merged"
        )

    def test_the_scan_names_are_left_out(self) -> None:
        """The scan's OCR names don't fill the original's, its text does."""
        original, duplicate = self.make_pair()
        OpinionCluster.objects.filter(pk=original.pk).update(
            judges="", case_name_full="", case_name_short="", attorneys=""
        )
        Docket.objects.filter(pk=original.docket_id).update(
            case_name_full="", case_name_short=""
        )
        OpinionCluster.objects.filter(pk=duplicate.pk).update(
            case_name_full="Edward Merritt, Appellant, v. State of Fl- orida",
            case_name_short="Edward",
            date_filed_is_approximate=True,
            attorneys="Jane Doe, for Appellant.",
        )
        Docket.objects.filter(pk=duplicate.docket_id).update(
            case_name_full="Edward Merritt v. State", case_name_short="Edward"
        )
        judge = PersonFactory.create()
        duplicate.panel.add(judge)
        duplicate.non_participating_judges.add(judge)
        original.sub_opinions.update(
            author=None, author_str="", joined_by_str="", per_curiam=False
        )
        scan = duplicate.sub_opinions.get()
        Opinion.objects.filter(pk=scan.pk).update(
            author=judge,
            author_str="Bernstein",
            joined_by_str="Kennedy",
            per_curiam=True,
        )
        scan.joined_by.add(judge)

        results = self.run_command([(original, duplicate)])

        self.assertEqual(results[0]["outcome"], "merged")
        original.refresh_from_db()
        keep = original.sub_opinions.get()
        self.assertEqual(
            [
                original.judges,
                original.case_name_full,
                original.case_name_short,
            ],
            ["", "", ""],
        )
        self.assertFalse(original.date_filed_is_approximate)
        self.assertFalse(original.panel.exists())
        self.assertFalse(original.non_participating_judges.exists())
        self.assertEqual(
            [
                keep.author,
                keep.author_str,
                keep.joined_by_str,
                keep.per_curiam,
            ],
            [None, "", "", False],
        )
        self.assertFalse(keep.joined_by.exists())
        self.assertEqual(
            [original.docket.case_name_full, original.docket.case_name_short],
            ["", ""],
        )
        self.assertEqual(original.attorneys, "Jane Doe, for Appellant.")
        self.assertEqual(
            original.history, "<p>Appeal from the Circuit Court.</p>"
        )

    def test_dry_run_changes_nothing(self) -> None:
        original, duplicate = self.make_pair()

        results = self.run_command([(original, duplicate)], dry_run=True)

        self.assertEqual(results[0]["outcome"], "would merge")
        self.assertTrue(
            OpinionCluster.objects.filter(pk=duplicate.pk).exists()
        )
        self.assertFalse(original.citations.exists())

    def test_skip_reasons(self) -> None:
        """Pairs that would lose text or join two decisions are skipped."""

        def longer_text(original, duplicate):
            duplicate.sub_opinions.update(
                xml_scan="<p>A longer text here.</p>" * 9
            )

        def other_parties(original, duplicate):
            duplicate.case_name = "Stalnaker v. Naples Estates"
            duplicate.save()

        def citation_conflict(original, duplicate):
            add_citation(original, 389)

        def another_series(original, duplicate):
            add_citation(original, 999, "So. 2d")

        def two_scanned_opinions(original, duplicate):
            OpinionFactory.create(cluster=duplicate)

        def two_original_opinions(original, duplicate):
            OpinionFactory.create(cluster=original)

        def wrote_parentheticals(original, duplicate):
            cited = OpinionClusterFactory.create(docket=original.docket)
            ParentheticalFactory.create(
                describing_opinion=duplicate.sub_opinions.get(),
                described_opinion=OpinionFactory.create(cluster=cited),
            )

        cases = {
            "the duplicate's text is longer": longer_text,
            "share no party": other_parties,
            "conflicts with 389 So. 3d 1": citation_conflict,
            "conflicts with 999 So. 2d 1": another_series,
            "the duplicate has 2 opinions": two_scanned_opinions,
            "the original has 2 main opinions": two_original_opinions,
            "wrote parentheticals": wrote_parentheticals,
        }
        for reason, change in cases.items():
            with self.subTest(reason):
                original, duplicate = self.make_pair()
                change(original, duplicate)
                results = self.run_command([(original, duplicate)])
                self.assertEqual(results[0]["outcome"], "skipped")
                self.assertIn(reason, results[0]["reason"])
                self.assertTrue(
                    OpinionCluster.objects.filter(pk=duplicate.pk).exists()
                )

    def test_headmatter_only_fills_an_original_without_sections(
        self,
    ) -> None:
        """The page shows headmatter instead of the original's disposition."""
        for disposition, headmatter in (
            ("Affirmed", ""),
            ("", "<p>Merritt v. State</p>"),
        ):
            with self.subTest(disposition=disposition):
                original, duplicate = self.make_pair()
                OpinionCluster.objects.filter(pk=original.pk).update(
                    disposition=disposition
                )
                self.run_command([(original, duplicate)])
                original.refresh_from_db()
                self.assertEqual(original.headmatter, headmatter)

    def test_dockets_left_apart(self) -> None:
        """The clusters are merged, and the dockets stay as they were.

        But for a docket of the scan import that is left with nothing.
        """

        def recap_docket(original, duplicate):
            Docket.objects.filter(pk=duplicate.docket_id).update(
                source=Docket.RECAP
            )
            DocketEntryFactory.create(docket=duplicate.docket)

        def docket_adopted_by_the_scan(original, duplicate):
            Docket.objects.filter(pk=duplicate.docket_id).update(
                date_created=datetime(2014, 10, 30, tzinfo=UTC)
            )

        def another_case_on_docket(original, duplicate):
            OpinionClusterFactory.create(
                docket=original.docket, case_name="Doe v. Roe"
            )

        def another_case_sharing_a_word(original, duplicate):
            for model, pk in (
                (OpinionCluster, original.pk),
                (OpinionCluster, duplicate.pk),
                (Docket, original.docket_id),
            ):
                model.objects.filter(pk=pk).update(
                    case_name="Ojiwe Group Home v. State"
                )
            OpinionClusterFactory.create(
                docket=duplicate.docket,
                case_name="At Home Auto Glass v. Progressive",
            )

        cases = [
            ("predates the scan", recap_docket, False),
            ("predates the scan", docket_adopted_by_the_scan, False),
            ("is another case: 'Doe v. Roe'", another_case_on_docket, True),
            (
                "is another case: 'At Home Auto Glass v. Progressive'",
                another_case_sharing_a_word,
                False,
            ),
        ]
        for reason, change, scan_docket_is_deleted in cases:
            with self.subTest(change.__name__):
                original, duplicate = self.make_pair()
                change(original, duplicate)
                dockets = Docket.objects.filter(
                    pk__in=[original.docket_id, duplicate.docket_id]
                ).order_by("pk")
                before = list(dockets.values())
                entries = list(DocketEntry.objects.values("pk", "docket_id"))

                results = self.run_command([(original, duplicate)])

                self.assertEqual(results[0]["outcome"], "merged")
                self.assertIn(reason, results[0]["reason"])
                self.assertFalse(
                    OpinionCluster.objects.filter(pk=duplicate.pk).exists()
                )
                if scan_docket_is_deleted:
                    before = [
                        docket
                        for docket in before
                        if docket["id"] != duplicate.docket_id
                    ]
                self.assertEqual(list(dockets.values()), before)
                self.assertEqual(
                    list(DocketEntry.objects.values("pk", "docket_id")),
                    entries,
                )

    def test_a_merged_docket_is_not_deleted_by_a_later_row(self) -> None:
        """Two duplicates on one scan docket, whatever the order of rows.

        The first original's row merges the scan docket into its docket, so
        the second finds its duplicate on that older docket and leaves it. A
        dry run, which rolls back the first merge, tells the same.
        """
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                first, first_scan = self.make_pair()
                second, second_scan = self.make_pair()
                scan_docket = first_scan.docket_id
                OpinionCluster.objects.filter(pk=second_scan.pk).update(
                    docket_id=scan_docket
                )
                pairs = [(first, first_scan), (second, second_scan)]
                if reverse:
                    pairs.reverse()

                dry_run = self.run_command(pairs, dry_run=True)
                results = self.run_command(pairs)

                self.assertEqual(
                    [r["reason"] for r in dry_run],
                    [r["reason"] for r in results],
                )

                self.assertEqual(
                    [r["original_id"] for r in results],
                    [str(first.pk), str(second.pk)],
                )
                self.assertEqual(
                    [r["outcome"] for r in results], ["merged", "merged"]
                )
                self.assertEqual(results[0]["reason"], "")
                self.assertIn(
                    f"the duplicate's docket {first.docket_id} "
                    "predates the scan",
                    results[1]["reason"],
                )
                self.assertFalse(
                    Docket.objects.filter(pk=scan_docket).exists()
                )
                self.assertEqual(
                    Docket.objects.filter(
                        pk__in=[first.docket_id, second.docket_id]
                    ).count(),
                    2,
                )

    def test_citation_the_original_has_is_no_conflict(self) -> None:
        original, duplicate = self.make_pair()
        add_citation(original, 388)
        results = self.run_command([(original, duplicate)])
        self.assertEqual(results[0]["outcome"], "merged")
        self.assertEqual(original.citations.count(), 1)

    def test_a_citation_in_another_reporter_is_no_conflict(self) -> None:
        original, duplicate = self.make_pair()
        add_citation(original, 140, "Fla.")
        results = self.run_command([(original, duplicate)])
        self.assertEqual(results[0]["outcome"], "merged")
        self.assertEqual(original.citations.count(), 2)

    def test_a_citation_the_original_spells_another_way_is_kept_once(
        self,
    ) -> None:
        original, duplicate = self.make_pair()
        add_citation(original, 388, "So.3d")
        results = self.run_command([(original, duplicate)])
        self.assertEqual(results[0]["outcome"], "merged")
        self.assertEqual(str(original.citations.get()), "388 So.3d 1")

    def test_parties_named_by_initials(self) -> None:
        """Initials tell apart the names that have no other party word."""
        name = "E.T. v. Department of Children and Families"
        for scan_name, outcome, reason in (
            (
                "E.T., etc. v. Florida Department of Children and Families",
                "merged",
                "",
            ),
            (
                "J.R. v. Department of Children and Families",
                "skipped",
                "share no party",
            ),
        ):
            with self.subTest(scan_name):
                original = self.make_cluster(
                    ClusterSources.COURT_WEBSITE,
                    "<p>The full text of the opinion.</p>",
                    name,
                )
                duplicate = self.make_cluster(
                    ClusterSources.SCANNING_PROJECT,
                    "<p>Affirmed.</p>",
                    scan_name,
                )
                results = self.run_command([(original, duplicate)])
                self.assertEqual(results[0]["outcome"], outcome)
                self.assertIn(reason, results[0]["reason"])

    def test_an_original_gets_a_single_scan_xml(self) -> None:
        """A second scan of an original is skipped, in a dry run too.

        The import knows a scan by the XML of its cluster, so a scan merged
        without it would be imported again.
        """
        original, first = self.make_pair()
        second = self.make_cluster(
            ClusterSources.SCANNING_PROJECT,
            "<p>Affirmed.</p>",
            "Merritt v. State",
            filepath_xml_scan="scans/merritt_2.xml",
        )
        pairs = [(original, first), (original, second)]
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                results = self.run_command(pairs, dry_run=dry_run)
                self.assertEqual(
                    [r["outcome"] for r in results],
                    ["would merge" if dry_run else "merged", "skipped"],
                )
                self.assertEqual(
                    results[1]["reason"], "the original already has a scan XML"
                )
        self.assertTrue(OpinionCluster.objects.filter(pk=second.pk).exists())
        original.refresh_from_db()
        self.assertEqual(original.filepath_xml_scan.name, "scans/merritt.xml")

    def test_a_parenthetical_of_an_opinion_citing_both_is_moved(self) -> None:
        original, duplicate = self.make_pair()
        keep = original.sub_opinions.get()
        scan = duplicate.sub_opinions.get()
        citing = self.make_cluster(
            ClusterSources.COURT_WEBSITE, "text", "Doe v. Roe"
        ).sub_opinions.get()
        for cited in (keep, scan):
            OpinionsCited.objects.create(
                citing_opinion=citing, cited_opinion=cited
            )
        ParentheticalFactory.create(
            describing_opinion=citing, described_opinion=scan
        )

        self.run_command([(original, duplicate)])

        self.assertEqual(keep.parentheticals.get().describing_opinion, citing)
        self.assertEqual(citing.opinions_cited.get(), keep)

    def test_a_duplicate_citing_the_original_lowers_its_count(self) -> None:
        original, duplicate = self.make_pair()
        OpinionCluster.objects.filter(pk=original.pk).update(citation_count=5)
        OpinionsCited.objects.create(
            citing_opinion=duplicate.sub_opinions.get(),
            cited_opinion=original.sub_opinions.get(),
        )

        self.run_command([(original, duplicate)])

        original.refresh_from_db()
        self.assertEqual(original.citation_count, 4)

    def test_a_neutral_citation_of_other_cases_is_left_out(self) -> None:
        """The scan import gave a table page's neutral citation to each case."""
        for page, other_holder in (
            ("56", "another case"),
            ("57", None),
            ("58", "another duplicate of the original"),
        ):
            with self.subTest(other_holder=other_holder):
                original, duplicate = self.make_pair()
                OpinionCluster.objects.filter(pk=original.pk).update(
                    disposition=""
                )
                pairs = [(original, duplicate)]
                holders = [duplicate]
                if other_holder:
                    holders.append(
                        self.make_cluster(
                            ClusterSources.SCANNING_PROJECT, "", "Merritt"
                        )
                    )
                if other_holder == "another duplicate of the original":
                    pairs.append((original, holders[1]))
                for cluster in holders:
                    Citation.objects.create(
                        cluster=cluster,
                        volume=2024,
                        reporter="WI App",
                        page=page,
                        type=Citation.NEUTRAL,
                    )

                results = self.run_command(pairs)

                self.assertEqual(results[0]["outcome"], "merged")
                original.refresh_from_db()
                cited = {str(c) for c in original.citations.all()}
                if other_holder == "another case":
                    self.assertEqual(
                        results[0]["reason"],
                        "citations other cases share: 2024 WI App 56",
                    )
                    self.assertEqual(cited, {"388 So. 3d 1"})
                    # Its headmatter prints the citation too
                    self.assertEqual(original.headmatter, "")
                else:
                    self.assertEqual(results[0]["reason"], "")
                    self.assertEqual(
                        cited, {"388 So. 3d 1", f"2024 WI App {page}"}
                    )
                    self.assertEqual(
                        original.headmatter, "<p>Merritt v. State</p>"
                    )

    def test_a_resumed_run_leaves_out_what_a_full_run_does(self) -> None:
        """The merged duplicates' shared citation is gone, but not forgotten.

        Each of two cases has a duplicate with a table page's neutral
        citation. The run interrupted after the first merge deleted the
        first one's copy, so the second's is the last.
        """
        pairs = [self.make_pair(), self.make_pair()]
        for _, duplicate in pairs:
            Citation.objects.create(
                cluster=duplicate,
                volume=2024,
                reporter="WI App",
                page="56",
                type=Citation.NEUTRAL,
            )

        first = self.run_command(pairs, limit=1)
        resumed = self.run_command(pairs, start_row=1)

        for (original, _), results in zip(pairs, [first, resumed]):
            self.assertEqual(results[0]["outcome"], "merged")
            self.assertEqual(
                results[0]["reason"],
                "citations other cases share: 2024 WI App 56",
            )
            self.assertFalse(
                original.citations.filter(reporter="WI App").exists()
            )

    def test_conflicting_duplicates_are_skipped_in_any_order(self) -> None:
        original, first = self.make_pair()
        second = self.make_cluster(
            ClusterSources.SCANNING_PROJECT, "", "Merritt v. State"
        )
        add_citation(second, 389)
        for pairs in (
            [(original, first), (original, second)],
            [(original, second), (original, first)],
        ):
            with self.subTest(pairs=pairs):
                results = self.run_command(pairs, dry_run=True)
                self.assertEqual(
                    [r["outcome"] for r in results], ["skipped", "skipped"]
                )

    def test_a_failed_row_does_not_stop_the_run(self) -> None:
        """Its duplicate is indexed again, since the rollback doesn't do it."""
        pairs = [self.make_pair(), self.make_pair()]
        with (
            mock.patch(
                f"{MERGE_MODULE}.delete_duplicate_opinion",
                side_effect=[ValueError("boom"), None],
            ),
            mock.patch(
                f"{MERGE_MODULE}.index_parent_and_child_docs"
            ) as index_task,
            override_settings(ELASTICSEARCH_DISABLED=False),
        ):
            results = self.run_command(pairs)
        self.assertEqual([r["outcome"] for r in results], ["failed", "merged"])
        self.assertIn("boom", results[0]["reason"])
        index_task.apply_async.assert_called_once_with(
            args=([pairs[0][1].pk], SEARCH_TYPES.OPINION),
            queue=settings.CELERY_ETL_TASK_QUEUE,
        )
