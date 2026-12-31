"""Regression coverage for docket reports displaying entry rather than filing dates."""

from datetime import UTC, date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

from asgiref.sync import async_to_sync
from django.core.files.uploadedfile import SimpleUploadedFile
from juriscraper.pacer import DocketReport

from cl.lib.pacer import process_docket_data
from cl.recap.factories import DocketEntryDataFactory, ProcessingQueueFactory
from cl.recap.mergers import (
    add_docket_entries,
    make_recap_sequence_number,
    merge_pacer_docket_into_cl_docket,
)
from cl.recap.models import PROCESSING_STATUS, UPLOAD_TYPE
from cl.recap.tasks import process_recap_docket
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    RECAPDocumentFactory,
)
from cl.search.models import DocketEntry, RECAPDocument
from cl.tests.cases import TestCase
from cl.users.factories import UserFactory


class EnteredDateReportTest(TestCase):
    """Exercise real HTML parsing and persisted docket-entry merges."""

    def setUp(self) -> None:
        """Create a fictional docket with a known filing datetime."""
        court = CourtFactory(id="cand", jurisdiction="FD")
        self.docket = DocketFactory(
            court=court, docket_number="1:26-cv-00001", pacer_case_id="100001"
        )
        self.entry = DocketEntryFactory(
            docket=self.docket,
            entry_number=1,
            date_filed=date(2026, 11, 3),
            time_filed=time(9, 30),
            description="Synthetic order",
        )

    def report_html(
        self, header: str, number: str = "1", column_date: str = "11/04/2026"
    ) -> str:
        """Build a fictional PACER report without real case or account data."""
        return f"""<html><body>
        <table><tr><td>Example v. Sample<br>Date Filed: 11/01/2026</td></tr></table>
        <table><tbody>
        <tr><td>{header}</td><td>#</td><td>Docket Text</td></tr>
        <tr><td>{column_date}</td><td>{number}</td><td>Synthetic order</td></tr>
        </tbody></table></body></html>"""

    def import_report(self, header: str, number: str = "1") -> None:
        """Import synthetic HTML through the actual parser and database merger."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "docket.html"
            path.write_text(self.report_html(header, number))
            self.assertEqual(
                process_docket_data(
                    self.docket, UPLOAD_TYPE.DOCKET, str(path)
                ),
                self.docket.pk,
            )

    def test_entered_report_preserves_existing_filing_datetime(self) -> None:
        """Entered-date columns cannot replace a known filing date or time."""
        for header in ("Date Entered", "Docket Date"):
            with self.subTest(header=header):
                self.import_report(header)
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
                self.assertEqual(self.entry.time_filed, time(9, 30))
                modified = self.entry.date_modified
                sequence = self.entry.recap_sequence_number
                self.import_report(header)
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.date_modified, modified)
                self.assertEqual(self.entry.recap_sequence_number, sequence)
                self.assertEqual(
                    DocketEntry.objects.filter(docket=self.docket).count(), 1
                )

    def test_filed_report_corrects_existing_filing_date(self) -> None:
        """A genuine filed-date report still corrects the date and clears old time."""
        self.import_report("Date Filed")
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.date_filed, date(2026, 11, 4))
        self.assertIsNone(self.entry.time_filed)

    def merge_report(
        self, header: str, column_date: str = "11/04/2026"
    ) -> None:
        """Exercise the shared PACER fetch merger with a genuinely parsed report."""
        report = DocketReport("cand")
        report._parse_text(self.report_html(header, column_date=column_date))
        merge_pacer_docket_into_cl_docket(
            self.docket, self.docket.pacer_case_id, report.data, report
        )

    def test_fetched_entered_report_preserves_filing_datetime(self) -> None:
        """The shared fetch merger must retain parsed entered-date metadata."""
        self.merge_report("Date Entered")
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
        self.assertEqual(self.entry.time_filed, time(9, 30))
        self.assertEqual(
            DocketEntry.objects.filter(docket=self.docket).count(), 1
        )

    def test_fetched_filed_report_corrects_filing_date(self) -> None:
        """The shared fetch merger must still apply genuine filed-date corrections."""
        self.merge_report("Date Filed")
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.date_filed, date(2026, 11, 4))
        self.assertIsNone(self.entry.time_filed)

    def test_alternating_report_sequence_uses_displayed_date(self) -> None:
        """Characterize legacy ordering: its date prefix follows the report column."""
        original_pk = self.entry.pk
        original_sequence = make_recap_sequence_number(date(2026, 11, 3), 1)
        self.entry.recap_sequence_number = original_sequence
        self.entry.save()
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.recap_sequence_number, original_sequence)
        for header, column_date, expected_prefix in (
            ("Date Entered", "11/04/2026", date(2026, 11, 4)),
            ("Date Filed", "11/03/2026", date(2026, 11, 3)),
            ("Date Entered", "11/04/2026", date(2026, 11, 4)),
        ):
            with self.subTest(header=header):
                self.merge_report(header, column_date)
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.pk, original_pk)
                self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
                self.assertEqual(self.entry.time_filed, time(9, 30))
                self.assertEqual(
                    self.entry.recap_sequence_number,
                    make_recap_sequence_number(expected_prefix, 1),
                )
                self.assertEqual(
                    DocketEntry.objects.filter(docket=self.docket).count(), 1
                )

    def test_parsed_pacer_sequence_identifies_numbered_entry(self) -> None:
        """Non-null PACER sequence disambiguates entries sharing a document number."""
        self.entry.pacer_sequence_number = 42
        self.entry.save()
        other = DocketEntryFactory(
            docket=self.docket,
            entry_number=1,
            pacer_sequence_number=43,
            date_filed=date(2026, 11, 2),
            description="Other synthetic order",
        )
        html = self.report_html("Date Entered").replace(
            "Synthetic order</td>",
            'Synthetic order<span><input name="arr_de_seq_nums" '
            'id="arr_de_seq_nums_42" value="42"></span></td>',
        )
        for _ in range(2):
            report = DocketReport("cand")
            report._parse_text(html)
            self.assertEqual(
                report.data["docket_entries"][0]["pacer_seq_no"], "42"
            )
            merge_pacer_docket_into_cl_docket(
                self.docket, self.docket.pacer_case_id, report.data, report
            )
            self.entry.refresh_from_db()
            other.refresh_from_db()
            self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
            self.assertEqual(self.entry.time_filed, time(9, 30))
            self.assertEqual(self.entry.pacer_sequence_number, 42)
            self.assertEqual(other.pacer_sequence_number, 43)
            self.assertEqual(other.date_filed, date(2026, 11, 2))
            self.assertEqual(other.description, "Other synthetic order")
            self.assertEqual(
                DocketEntry.objects.filter(docket=self.docket).count(), 2
            )

    def test_cross_date_unnumbered_reports_retain_legacy_duplicate(
        self,
    ) -> None:
        """Do not conflate numberless entries across dates based only on description."""
        self.entry.entry_number = None
        self.entry.save()
        document = RECAPDocumentFactory(
            docket_entry=self.entry, document_number="", pacer_doc_id=None
        )
        # This factory numbers empty entries; restore the numberless fixture.
        self.entry.entry_number = None
        self.entry.save()
        document.document_number = ""
        document.save()
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.entry_number)
        original_pk = self.entry.pk
        self.assertEqual(
            DocketEntry.objects.filter(docket=self.docket).count(), 1
        )
        self.assertEqual(
            RECAPDocument.objects.filter(
                docket_entry__docket=self.docket
            ).count(),
            1,
        )
        for header, column_date in (
            ("Date Entered", "11/04/2026"),
            ("Date Entered", "11/04/2026"),
            ("Date Filed", "11/03/2026"),
        ):
            with self.subTest(header=header):
                report = DocketReport("cand")
                report._parse_text(self.report_html(header, "", column_date))
                merge_pacer_docket_into_cl_docket(
                    self.docket, self.docket.pacer_case_id, report.data, report
                )
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.pk, original_pk)
                self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
                self.assertEqual(self.entry.time_filed, time(9, 30))
                self.assertEqual(
                    DocketEntry.objects.filter(docket=self.docket).count(), 2
                )
                self.assertEqual(
                    RECAPDocument.objects.filter(
                        docket_entry__docket=self.docket
                    ).count(),
                    2,
                )
                duplicate = DocketEntry.objects.exclude(pk=original_pk).get(
                    docket=self.docket
                )
                self.assertEqual(duplicate.date_filed, date(2026, 11, 4))

    def test_new_entered_entry_keeps_available_datetime(self) -> None:
        """New entries still localize datetime input when the report is entered-ordered."""
        row = DocketEntryDataFactory(
            document_number=2,
            date_filed=datetime(2026, 11, 4, 17, 30, tzinfo=UTC),
        )
        async_to_sync(add_docket_entries)(
            self.docket, [row], ordered_by="date_entered"
        )
        entry = DocketEntry.objects.get(docket=self.docket, entry_number=2)
        self.assertEqual(entry.date_filed, date(2026, 11, 4))
        self.assertEqual(entry.time_filed, time(9, 30))

    def test_uploaded_entered_report_preserves_filing_datetime(self) -> None:
        """The normal upload processing task must pass the parser's date metadata."""
        queue = ProcessingQueueFactory(
            court=self.docket.court,
            pacer_case_id=self.docket.pacer_case_id,
            uploader=UserFactory(),
            upload_type=UPLOAD_TYPE.DOCKET,
            filepath_local=SimpleUploadedFile(
                "docket.html", self.report_html("Date Entered").encode()
            ),
        )
        self.addCleanup(queue.filepath_local.delete)
        result = async_to_sync(process_recap_docket)(queue.pk)
        self.assertIsNotNone(result)
        self.assertEqual(result["docket_pk"], self.docket.pk)
        queue.refresh_from_db()
        self.assertEqual(queue.status, PROCESSING_STATUS.SUCCESSFUL)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
        self.assertEqual(self.entry.time_filed, time(9, 30))

    def test_entered_report_creates_new_entries(self) -> None:
        """Keep legacy creation and sequence behavior when only entered dates exist."""
        self.import_report("Date Entered", "2")
        entry = DocketEntry.objects.get(docket=self.docket, entry_number=2)
        self.assertEqual(entry.date_filed, date(2026, 11, 4))
        self.assertIsNone(entry.time_filed)
        self.assertEqual(
            entry.recap_sequence_number,
            make_recap_sequence_number(date(2026, 11, 4), 1),
        )
        self.import_report("Date Entered", "2")
        self.assertEqual(
            DocketEntry.objects.filter(docket=self.docket).count(), 2
        )

    def test_unknown_metadata_keeps_legacy_corrections(self) -> None:
        """Absent or unfamiliar report metadata must not freeze ordinary imports."""
        for ordered_by in (None, "unknown", "date_filed"):
            with self.subTest(ordered_by=ordered_by):
                self.entry.date_filed = date(2026, 11, 3)
                self.entry.time_filed = time(9, 30)
                self.entry.save()
                row = DocketEntryDataFactory(
                    document_number=1, date_filed=date(2026, 11, 4)
                )
                async_to_sync(add_docket_entries)(
                    self.docket, [row], ordered_by=ordered_by
                )
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.date_filed, date(2026, 11, 4))
                self.assertIsNone(self.entry.time_filed)

    def test_unnumbered_matching_remains_idempotent(self) -> None:
        """Preserve date-and-description matching for unnumbered minute entries."""
        self.entry.entry_number = None
        self.entry.date_filed = date(2026, 11, 4)
        self.entry.save()
        for _ in range(2):
            self.import_report("Date Entered", "")
            self.entry.refresh_from_db()
            self.assertEqual(self.entry.date_filed, date(2026, 11, 4))
            self.assertEqual(self.entry.time_filed, time(9, 30))
            self.assertEqual(
                DocketEntry.objects.filter(docket=self.docket).count(), 1
            )

    def test_do_not_update_existing_still_leaves_database_unchanged(
        self,
    ) -> None:
        """The existing opt-out remains effective with entered-date metadata."""
        row = DocketEntryDataFactory(
            document_number=1,
            date_filed=date(2026, 11, 4),
            description="Changed",
        )
        async_to_sync(add_docket_entries)(
            self.docket,
            [row],
            do_not_update_existing=True,
            ordered_by="date_entered",
        )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.description, "Synthetic order")
        self.assertEqual(self.entry.date_filed, date(2026, 11, 3))
        self.assertEqual(self.entry.time_filed, time(9, 30))
