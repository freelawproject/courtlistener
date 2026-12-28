"""Tests for the clear_dead_ia_links management command."""

from datetime import UTC, datetime
from typing import Any
from unittest import mock

import requests
import responses
import time_machine
from django.core.management import call_command

from cl.corpus_importer.management.commands.clear_dead_ia_links import (
    clear_dead_ia_links,
    get_ia_file_names,
)
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    RECAPDocumentFactory,
)
from cl.search.models import RECAPDocument, RECAPDocumentEvent
from cl.tests.cases import TestCase

COMMAND = "cl.corpus_importer.management.commands.clear_dead_ia_links"
ITEM = "gov.uscourts.dcd.190597"
OTHER_ITEM = "gov.uscourts.dcd.190598"
CHECK_IDENTIFIER_URL = "https://archive.org/services/check_identifier.php"
CREATED = datetime(2026, 12, 1, tzinfo=UTC)
CLEARED = datetime(2026, 12, 28, tzinfo=UTC)
NEXT_RUN = datetime(2027, 1, 28, tzinfo=UTC)


class ClearDeadIALinksTest(TestCase):
    """Check which Internet Archive links are cleared, and what happens next.

    The answers of the Internet Archive are mocked at the HTTP level.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        """Create documents with dead links and documents with working ones."""
        cls.docket = DocketFactory(
            court=CourtFactory(id="dcd"), pacer_case_id="190597"
        )
        cls.xml_import = cls.make_document(32, prefix="https://www.")
        cls.other_name = cls.make_document(55, local_suffix="_3")
        cls.attachment = cls.make_document(
            32,
            attachment_number=1,
            document_type=RECAPDocument.ATTACHMENT,
            prefix="https://www.",
        )
        cls.dead = [cls.xml_import, cls.other_name, cls.attachment]
        cls.working = [
            cls.make_document(24, prefix="https://www."),
            cls.make_document(25, local_suffix="_1"),
        ]
        cls.working_files = [f"{ITEM}.24.0.pdf", f"{ITEM}.25.0.pdf"]

    def setUp(self) -> None:
        """Mock the Internet Archive, skip the pauses and set the date."""
        super().setUp()
        get_ia_file_names.cache_clear()
        self.archive = responses.RequestsMock(
            assert_all_requests_are_fired=False
        )
        self.enterContext(self.archive)
        self.enterContext(mock.patch("time.sleep"))
        self.enterContext(time_machine.travel(CLEARED, tick=False))
        self.list_files(*self.working_files)

    @classmethod
    def make_document(
        cls,
        number: int,
        item: str = ITEM,
        prefix: str = "https://",
        local_suffix: str = "",
        **kwargs: Any,
    ) -> RECAPDocument:
        """Create an available document with a link and a local file."""
        stem = f"{item}.{number}.{kwargs.get('attachment_number', 0)}"
        fields = {
            "filepath_ia": f"{prefix}archive.org/download/{item}/{stem}.pdf",
            "filepath_local": f"recap/{item}/{stem}{local_suffix}.pdf",
            "is_available": True,
            **kwargs,
        }
        with time_machine.travel(CREATED, tick=False):
            return RECAPDocumentFactory(
                docket_entry=DocketEntryFactory(docket=cls.docket),
                document_number=str(number),
                **fields,
            )

    def answer(self, item: str = ITEM, **answer: Any) -> None:
        """Set the Archive's answer to a request for an item's metadata."""
        self.archive.upsert(
            responses.GET, f"https://archive.org/metadata/{item}", **answer
        )

    def list_files(self, *names: str) -> None:
        """Let the Archive list these files in the item."""
        self.answer(
            json={"metadata": {}, "files": [{"name": name} for name in names]}
        )

    def assert_links(
        self, documents: list[RECAPDocument], cleared: bool
    ) -> None:
        """Assert that all the documents' links were cleared, or none."""
        for document in documents:
            with self.subTest(link=document.filepath_ia):
                link = document.filepath_ia
                document.refresh_from_db()
                self.assertEqual(document.filepath_ia, "" if cleared else link)

    def run_and_get_log(self, *args: str) -> str:
        """Run the command and return what it logged, one message per line."""
        # The test runner disables logging, so assertLogs() can't be used.
        with mock.patch(f"{COMMAND}.logger") as logger:
            call_command("clear_dead_ia_links", *args)
        return "\n".join(
            call.args[0] % call.args[1:] for call in logger.method_calls
        )

    def run_upload_job(self) -> int:
        """Run upload_to_ia without the network, and count the uploads."""
        with mock.patch(
            "cl.corpus_importer.tasks.upload_to_ia",
            return_value=[mock.Mock(ok=True)],
        ) as upload:
            call_command(
                "upload_to_ia", "--action", "upload-non-free-pdfs-to-ia"
            )
        return upload.call_count

    def test_clears_dead_links_only(self) -> None:
        """Links to files that the Archive has are kept."""
        old_link = self.other_name.filepath_ia

        output = self.run_and_get_log()

        self.assert_links(self.working, cleared=False)
        for document in self.dead:
            self.assertIn(
                f"document {document.pk}: {document.filepath_ia}", output
            )
        self.assert_links(self.dead, cleared=True)
        self.assertIn("Cleared 3 dead links. Checked 5;", output)
        self.assertEqual(self.other_name.date_modified, CLEARED)
        self.assertEqual(self.working[0].date_modified, CREATED)
        # The item is only read once.
        self.assertEqual(len(self.archive.calls), 1)
        # The old link can be recovered from the document's history.
        links = RECAPDocumentEvent.objects.filter(
            pgh_obj_id=self.other_name.pk
        ).values_list("filepath_ia", flat=True)
        self.assertEqual(links.latest("pgh_id"), old_link)

    def test_encoded_file_name(self) -> None:
        """An encoded link is compared with the plain name in the list."""
        link = f"https://www.archive.org/download/{ITEM}/a%20b.pdf"
        document = self.make_document(70, filepath_ia=link)
        self.list_files("a b.pdf")

        clear_dead_ia_links()

        self.assert_links([document], cleared=False)

    def test_unclear_answer_keeps_links(self) -> None:
        """A fault at the Archive is never taken for a missing file."""
        other_dead = self.make_document(
            1, item=OTHER_ITEM, prefix="https://www."
        )
        self.answer(OTHER_ITEM, json={"files": [{"name": "other.pdf"}]})
        unavailable = {"json": {"code": "not_available"}}
        cases: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = [
            ("time-out", {"body": requests.Timeout()}, None),
            ("server error", {"status": 503}, None),
            ("not JSON", {"body": "<html>"}, None),
            ("dark item", {"json": {"is_dark": True}}, None),
            ("error message", {"json": {"error": "Try later"}}, None),
            ("empty answer, item exists", {"json": {}}, unavailable),
            ("empty answer, check fails", {"json": {}}, {"status": 503}),
            ("empty answer, odd check", {"json": {}}, {"json": {}}),
        ]
        for name, answer, check in cases:
            with self.subTest(name):
                get_ia_file_names.cache_clear()
                self.answer(**answer)
                if check:
                    self.archive.upsert(
                        responses.GET, CHECK_IDENTIFIER_URL, **check
                    )
                output = self.run_and_get_log()
                self.assertIn(f"{self.xml_import.pk}, ", output)
                self.assertIn("no clear answer for 5,", output)
                self.assert_links(self.dead + self.working, cleared=False)
        # The run went on with the next item.
        self.assert_links([other_dead], cleared=True)

    def test_item_does_not_exist(self) -> None:
        """All links to an item are dead if its identifier is still free."""
        self.answer(json={})
        self.archive.get(CHECK_IDENTIFIER_URL, json={"code": "available"})

        clear_dead_ia_links()

        self.assert_links(self.dead + self.working, cleared=True)

    def test_documents_that_are_not_checked(self) -> None:
        """Some links are kept although their file isn't listed."""
        with time_machine.travel(CLEARED, tick=False):
            recent = self.make_document(70, prefix="https://www.")
            RECAPDocument.objects.filter(pk=recent.pk).update(
                date_modified=CLEARED
            )
        kept = [
            recent,
            # upload_to_ia can't send these.
            self.make_document(71, prefix="https://www.", filepath_local=""),
            self.make_document(72, prefix="https://www.", is_available=False),
            # These two kinds were never found dead.
            self.make_document(73, prefix="https://www.", date_upload=CREATED),
            self.make_document(74),
            # Not a link to a file.
            self.make_document(
                75, filepath_ia=f"https://www.archive.org/details/{ITEM}"
            ),
        ]

        self.assertEqual(clear_dead_ia_links()["checked"], 5)

        self.assert_links(kept, cleared=False)

    def test_repaired_links_are_kept(self) -> None:
        """After the upload job, further runs change nothing."""
        # upload_to_ia skips documents that failed three times.
        RECAPDocument.objects.filter(pk=self.xml_import.pk).update(
            ia_upload_failure_count=3
        )
        clear_dead_ia_links()
        self.assertEqual(self.run_upload_job(), 3)

        # The Archive doesn't list the new files yet.
        self.assertEqual(clear_dead_ia_links()["dead"], 0)

        self.list_files(
            *self.working_files,
            f"{ITEM}.32.0.pdf",
            f"{ITEM}.32.1.pdf",
            f"{ITEM}.55.0.pdf",
        )
        get_ia_file_names.cache_clear()
        with time_machine.travel(NEXT_RUN, tick=False):
            # Document 55 is looked at again: its local file ends in "_3".
            counts = clear_dead_ia_links()
        self.assertEqual(counts, {"checked": 3, "dead": 0, "unknown": 0})
        self.assertEqual(self.run_upload_job(), 0)
        self.other_name.refresh_from_db()
        self.assertEqual(
            self.other_name.filepath_ia,
            f"https://archive.org/download/{ITEM}/{ITEM}.55.0.pdf",
        )

    def test_link_changed_during_the_run(self) -> None:
        """A link that was replaced while the Archive answered is kept."""
        new_link = f"https://archive.org/download/{ITEM}/new.pdf"

        def change_link(_: Any) -> tuple[int, dict[str, str], str]:
            """Replace the link before the Archive's answer arrives."""
            RECAPDocument.objects.filter(pk=self.xml_import.pk).update(
                filepath_ia=new_link
            )
            return 200, {}, '{"files": [{"name": "other.pdf"}]}'

        self.archive.remove(
            responses.GET, f"https://archive.org/metadata/{ITEM}"
        )
        self.archive.add_callback(
            responses.GET,
            f"https://archive.org/metadata/{ITEM}",
            callback=change_link,
        )

        clear_dead_ia_links()

        self.xml_import.refresh_from_db()
        self.assertEqual(self.xml_import.filepath_ia, new_link)
        self.assert_links([self.other_name], cleared=True)

    def test_dry_run_changes_nothing(self) -> None:
        """A dry run logs the dead links and keeps them."""
        output = self.run_and_get_log("--dry-run")

        self.assertIn(self.xml_import.filepath_ia, output)
        self.assertIn("Would clear 3 dead links.", output)
        self.assert_links(self.dead + self.working, cleared=False)

    def test_limit_and_start_pk(self) -> None:
        """A limited run can be continued from the PK it logs."""
        output = self.run_and_get_log("--limit", "1")

        next_pk = self.xml_import.pk + 1
        self.assertIn(f"use --start-pk {next_pk}.", output)
        self.assert_links([self.xml_import], cleared=True)
        self.assert_links([self.other_name, self.attachment], cleared=False)

        with mock.patch(f"{COMMAND}.BATCH_SIZE", 1):
            call_command("clear_dead_ia_links", "--start-pk", str(next_pk))
        self.assert_links([self.other_name, self.attachment], cleared=True)
        self.assert_links(self.working, cleared=False)
        self.assertEqual(len(self.archive.calls), 1)
