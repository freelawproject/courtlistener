from unittest import mock
lazy from contextlib import AbstractContextManager

from django.test.utils import override_settings
from juriscraper.state.texas.common import CourtID

from cl.alerts.factories import AlertFactory
from cl.alerts.models import SEARCH_TYPES, Alert, ScheduledAlertHit
from cl.alerts.tasks import send_or_schedule_search_alerts
from cl.alerts.utils import prepare_percolator_content
from cl.api.factories import WebhookFactory
from cl.api.models import WebhookEventType, WebhookVersions
from cl.corpus_importer.tasks import (
    _download_texas_document,
    merge_texas_docket,
    merge_texas_document,
    percolate_texas_document,
)
from cl.lib.redis_utils import get_redis_interface
from cl.search.documents import RECAPPercolator
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    RECAPDocumentFactory,
)
from cl.search.models import Docket
from cl.search.state.texas.factories import (
    TexasCaseDocumentDictFactory,
    TexasCasePartyDictFactory,
    TexasCourtOfAppealsDocketDictFactory,
    TexasDocketEntryFactory,
    TexasDocumentFactory,
    TexasOriginatingDistrictCourtDictFactory,
)
from cl.search.state.texas.models import TexasDocketEntry, TexasDocument
from cl.search.types import SaveESDocumentReturn
from cl.tests.cases import ESIndexTestCase, TestCase, TransactionTestCase
from cl.users.factories import UserProfileWithParentsFactory


@override_settings(
    PERCOLATOR_TEXAS_SEARCH_ALERTS_ENABLED=True,
    PERCOLATOR_RECAP_SEARCH_ALERTS_ENABLED=False,
)
@mock.patch(
    "cl.alerts.utils.get_alerts_set_prefix",
    return_value="alert_hits_texas_percolator",
)
class TexasAlertsPercolatorTest(ESIndexTestCase, TransactionTestCase):
    """Do Texas dockets and documents trigger search alerts through the RECAP percolator, once each, and only when their own setting is on?"""

    @classmethod
    def setUpClass(cls) -> None:
        """Build the people and RECAP indices once for the class, and point the RECAP percolator at an index of its own."""
        super().setUpClass()
        # Unlike the other indices, the percolator index isn't suffixed per
        # test class, so classes running in parallel would delete each
        # other's percolator index.
        cls.percolator_index_name = RECAPPercolator._index._name
        RECAPPercolator._index._name = "recap_percolator_texas"
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")

    @classmethod
    def tearDownClass(cls) -> None:
        """Delete the class's percolator index and restore the shared one."""
        RECAPPercolator._index.delete(ignore=404)
        RECAPPercolator._index._name = cls.percolator_index_name
        super().tearDownClass()

    def setUp(self) -> None:
        """Reset the percolator index and alert hits, and create the court and the user that owns the alerts."""
        RECAPPercolator._index.delete(ignore=404)
        RECAPPercolator.init()
        r = get_redis_interface("CACHE")
        if keys := r.keys("alert_hits_texas_percolator:*"):
            r.delete(*keys)
        self.court = CourtFactory(id="txctapp1", jurisdiction="SA")
        self.user = UserProfileWithParentsFactory().user
        super().setUp()

    def _make_alert(
        self, query: str, alert_type: str = SEARCH_TYPES.RECAP
    ) -> Alert:
        """Create a daily alert, which is always scheduled whatever the user's membership."""
        return AlertFactory(
            user=self.user,
            rate=Alert.DAILY,
            query=query,
            alert_type=alert_type,
        )

    def _make_texas_entry(self) -> TexasDocketEntry:
        """Create a Texas docket entry on a new TAMES docket."""
        return TexasDocketEntryFactory(
            docket=DocketFactory(court=self.court, source=Docket.SCRAPER)
        )

    def _merge_document(
        self, entry: TexasDocketEntry, download_attachments: bool
    ) -> int:
        """Merge a new "Petition for review" document into the entry and return its pk."""
        result = merge_texas_document(
            entry,
            TexasCaseDocumentDictFactory(description="Petition for review"),
            download_attachments=download_attachments,
        )
        (pk,) = result.creates["TexasDocument"]
        return pk

    def _hits(self, alert: Alert) -> list[ScheduledAlertHit]:
        """Return the hits scheduled for an alert."""
        return list(ScheduledAlertHit.objects.filter(alert=alert))

    def _count_percolations(self) -> AbstractContextManager[mock.MagicMock]:
        """Count percolations by wrapping prepare_percolator_content."""
        return mock.patch(
            "cl.alerts.tasks.prepare_percolator_content",
            wraps=prepare_percolator_content,
        )

    def test_texas_documents_follow_their_percolator_setting(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Is a new Texas document percolated only when PERCOLATOR_TEXAS_SEARCH_ALERTS_ENABLED is on, whatever the SCOTUS setting?"""
        alert = self._make_alert('q="petition for review"&type=r')
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                override_settings(
                    PERCOLATOR_TEXAS_SEARCH_ALERTS_ENABLED=enabled,
                    PERCOLATOR_SCOTUS_SEARCH_ALERTS_ENABLED=not enabled,
                ),
            ):
                TexasDocumentFactory(
                    docket_entry=self._make_texas_entry(),
                    description="Petition for review",
                )
                self.assertEqual(len(self._hits(alert)), 1 if enabled else 0)

    def test_new_document_is_percolated_once_its_file_is_processed(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Is a new document whose file is downloaded percolated neither when it's created nor when its text is saved, but once by percolate_texas_document, matching its text too?"""
        description_alert = self._make_alert('q="petition for review"&type=r')
        text_alert = self._make_alert('q="habeas corpus"&type=r')
        entry = self._make_texas_entry()

        with (
            self._count_percolations() as mock_percolate,
            mock.patch(
                "cl.corpus_importer.tasks.download_texas_document.si"
            ) as mock_download,
        ):
            pk = self._merge_document(entry, download_attachments=True)
        self.assertEqual(mock_percolate.call_count, 0)
        mock_download.assert_called_once_with(pk)
        # A download that ends with an error still percolates the document.
        download = mock_download.return_value
        download.link_error.assert_called_once_with(
            percolate_texas_document.si(pk)
        )
        download.apply_async.assert_called_once_with()

        texas_document = TexasDocument.objects.get(pk=pk)
        texas_document.plain_text = "The writ of habeas corpus is denied."
        with self._count_percolations() as mock_percolate:
            texas_document.save(update_fields=["plain_text"])
        self.assertEqual(mock_percolate.call_count, 0)

        with self._count_percolations() as mock_percolate:
            percolate_texas_document(pk)
        self.assertEqual(mock_percolate.call_count, 1)
        hits = self._hits(description_alert)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].object_id, entry.docket_id)
        self.assertEqual(hits[0].content_type.model, "texasdocument")
        child_doc = hits[0].document_content["child_docs"][0]
        self.assertEqual(child_doc["uid"], f"texas_{pk}")
        self.assertEqual(len(self._hits(text_alert)), 1)

    def test_document_without_a_download_is_percolated_on_creation(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Is a document merged without a download percolated when it's created?"""
        alert = self._make_alert('q="petition for review"&type=r')
        with self._count_percolations() as mock_percolate:
            self._merge_document(
                self._make_texas_entry(), download_attachments=False
            )
        self.assertEqual(mock_percolate.call_count, 1)
        self.assertEqual(len(self._hits(alert)), 1)

    def test_texas_updates_are_percolated_without_duplicate_hits(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Are updates to Texas documents and entries percolated, matching new alerts without a second hit for an alert that already matched?"""
        entry = self._make_texas_entry()
        first_alert = self._make_alert('q="petition for review"&type=r')
        texas_document = TexasDocumentFactory(
            docket_entry=entry, description="Petition for review"
        )
        self.assertEqual(len(self._hits(first_alert)), 1)

        def update_document() -> None:
            """Change the document's description."""
            texas_document.description = "Reply to the petition for review"
            texas_document.save(update_fields=["description"])

        def update_entry() -> None:
            """Change the docket entry's disposition."""
            entry.disposition = "Petition denied"
            entry.save()

        # (alert query, alert type, change to make, hit content type)
        cases = [
            (
                'q="reply to the petition"&type=r',
                SEARCH_TYPES.RECAP,
                update_document,
                "texasdocument",
            ),
            (
                'q="petition denied"&type=r',
                SEARCH_TYPES.RECAP,
                update_entry,
                "texasdocument",
            ),
        ]
        for query, alert_type, change, content_type in cases:
            with self.subTest(query=query):
                alert = self._make_alert(query, alert_type)
                with self._count_percolations() as mock_percolate:
                    change()
                self.assertEqual(mock_percolate.call_count, 1)
                hits = self._hits(alert)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].content_type.model, content_type)
                # Updated content is percolated again, but the first alert
                # never gets a second hit for the same document.
                self.assertEqual(len(self._hits(first_alert)), 1)

    def test_document_getting_a_new_file_is_percolated_once(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Is a document whose file changes (a new media_version_id) left unpercolated by the merge's save, and percolated once, with its new data, by percolate_texas_document?"""
        alert = self._make_alert('q="amended petition"&type=r')
        entry = self._make_texas_entry()
        input_document = TexasCaseDocumentDictFactory(
            description="Petition for review"
        )
        merge_texas_document(entry, input_document, download_attachments=False)

        input_document["media_version_id"] = TexasCaseDocumentDictFactory()[
            "media_version_id"
        ]
        input_document["description"] = "Amended petition for review"
        with (
            self._count_percolations() as mock_percolate,
            mock.patch(
                "cl.corpus_importer.tasks.download_texas_document.si"
            ) as mock_download,
        ):
            result = merge_texas_document(
                entry, input_document, download_attachments=True
            )
        (pk,) = result.updates["TexasDocument"]
        # Not percolated by the merge; the download is queued instead.
        self.assertEqual(mock_percolate.call_count, 0)
        mock_download.assert_called_once_with(pk)
        self.assertEqual(self._hits(alert), [])

        with self._count_percolations() as mock_percolate:
            percolate_texas_document(pk)
        self.assertEqual(mock_percolate.call_count, 1)
        self.assertEqual(len(self._hits(alert)), 1)

    @override_settings(PERCOLATOR_RECAP_SEARCH_ALERTS_ENABLED=True)
    def test_texas_and_recap_documents_with_the_same_pk(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Does a Texas document whose pk equals an already-alerted RECAP document's pk still trigger its own hit?"""
        alert = self._make_alert('q="petition for review"&type=r')
        # A pk no factory reaches: the ES index is shared by the whole class,
        # so a lower pk could match a Texas document another test indexed.
        shared_pk = 9_000_000
        RECAPDocumentFactory(
            id=shared_pk,
            docket_entry=DocketEntryFactory(
                docket=DocketFactory(
                    court=CourtFactory(id="ca1", jurisdiction="F"),
                    source=Docket.RECAP,
                )
            ),
            description="Petition for review",
        )
        self.assertEqual(len(self._hits(alert)), 1)

        TexasDocumentFactory(
            id=shared_pk,
            docket_entry=self._make_texas_entry(),
            description="Petition for review",
        )
        self.assertEqual(
            {hit.content_type.model for hit in self._hits(alert)},
            {"recapdocument", "texasdocument"},
        )

    def test_texas_docket_percolated_after_its_parties(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Is a merged Texas docket percolated once, after its parties are indexed, so party alerts match it, and percolated again without duplicate hits when merged again?"""
        CourtFactory(id="texdistct6")
        party_alert = self._make_alert(
            "party_name=Lone Star Holdings&type=d", SEARCH_TYPES.DOCKETS
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS.value,
            docket_number="01-25-00099-CV",
            case_name="Lone Star Holdings v. Travis County",
            originating_court=TexasOriginatingDistrictCourtDictFactory(
                district=5
            ),
            parties=[
                TexasCasePartyDictFactory(
                    name="Lone Star Holdings", representatives=[]
                )
            ],
            case_events=[],
            appellate_briefs=[],
            transfer_from=None,
            transfer_to=None,
        )

        with self._count_percolations() as mock_percolate:
            result = merge_texas_docket(docket_data)
        self.assertEqual(mock_percolate.call_count, 1)
        (docket_pk,) = result.creates["Docket"]
        hits = self._hits(party_alert)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].object_id, docket_pk)
        self.assertEqual(hits[0].content_type.model, "docket")

        case_name_alert = self._make_alert(
            'q="Lone Star Holdings v. Travis County, Texas"&type=d',
            SEARCH_TYPES.DOCKETS,
        )
        docket_data["case_name"] = "Lone Star Holdings v. Travis County, Texas"
        with self._count_percolations() as mock_percolate:
            merge_texas_docket(docket_data)
        # The docket's own save is skipped; it's percolated after parties.
        self.assertEqual(mock_percolate.call_count, 1)
        self.assertEqual(len(self._hits(party_alert)), 1)
        self.assertEqual(len(self._hits(case_name_alert)), 1)

    @override_settings(PERCOLATOR_MISSING_DOCUMENT_MAX_RETRIES=0)
    def test_deleted_document_is_dropped_quietly(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Is a Texas document deleted before its alerts are sent dropped instead of failing the task?"""
        response = SaveESDocumentReturn(
            document_id="0",
            document_content={},
            app_label="search.TexasDocument",
        )
        result = send_or_schedule_search_alerts.apply(args=(response,))
        self.assertIsNone(result.get())

    def test_texas_webhooks_follow_their_own_setting(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Does a Texas alert hit send the search alert webhook, to v3+ webhooks only, when TEXAS_ALERT_WEBHOOKS_ENABLED is on, whatever the SCOTUS setting, while always being scheduled for the email?"""
        alert = self._make_alert('q="petition for review"&type=r')
        webhooks = {
            version: WebhookFactory(
                user=self.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
                version=version,
            )
            for version in (WebhookVersions.v1, WebhookVersions.v3)
        }
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                override_settings(
                    TEXAS_ALERT_WEBHOOKS_ENABLED=enabled,
                    SCOTUS_ALERT_WEBHOOKS_ENABLED=not enabled,
                ),
                mock.patch(
                    "cl.alerts.tasks.send_search_alert_webhook_es.delay"
                ) as mock_webhook,
            ):
                ScheduledAlertHit.objects.all().delete()
                TexasDocumentFactory(
                    docket_entry=self._make_texas_entry(),
                    description="Petition for review",
                )
                sent_to = [
                    call.args[1] for call in mock_webhook.call_args_list
                ]
                self.assertEqual(
                    sent_to,
                    [webhooks[WebhookVersions.v3].pk] if enabled else [],
                )
                self.assertEqual(len(self._hits(alert)), 1)


class TexasDocumentDownloadPercolationTest(TestCase):
    """Does a Texas document download percolate the document once its file is processed, whatever happens to the file?"""

    def setUp(self) -> None:
        """Mock the percolation task's signature."""
        self.percolate_patch = mock.patch(
            "cl.corpus_importer.tasks.percolate_texas_document.si"
        )
        self.mock_percolate_si = self.percolate_patch.start()
        self.addCleanup(self.percolate_patch.stop)
        self.percolate = self.mock_percolate_si.return_value

    def test_percolation_waits_for_the_extraction(self) -> None:
        """Is the document percolated by the extraction's callback when an extraction is dispatched, and right away otherwise?"""
        # (case, what the download returns, whether extract() dispatches)
        cases = [
            ("failed download", None, False),
            ("nothing to extract", mock.MagicMock(), False),
            ("extraction dispatched", mock.MagicMock(), True),
        ]
        for label, document, dispatched in cases:
            with (
                self.subTest(label),
                mock.patch.object(
                    TexasDocument, "download", return_value=document
                ) as mock_download,
            ):
                self.percolate.reset_mock()
                if document is not None:
                    document.extract.return_value = dispatched

                _download_texas_document(1)

                mock_download.assert_called_once_with(1, extract=False)
                self.mock_percolate_si.assert_called_with(1)
                if document is not None:
                    document.extract.assert_called_once_with(
                        on_done=self.percolate
                    )
                self.assertEqual(
                    self.percolate.apply_async.call_count,
                    0 if dispatched else 1,
                )

    def test_extraction_runs_its_callback_when_done(self) -> None:
        """Does extract() pass on_done to the extraction task as both its success and error callback?"""
        texas_document = TexasDocumentFactory(
            filepath_local="texas/document.pdf"
        )
        for on_done in (self.percolate, None):
            with (
                self.subTest(on_done=on_done),
                mock.patch(
                    "cl.scrapers.tasks.extract_formatted_text_document.si"
                ) as mock_extract,
            ):
                self.assertTrue(texas_document.extract(on_done=on_done))
                mock_extract.return_value.set.return_value.apply_async.assert_called_once_with(
                    link=on_done, link_error=on_done
                )
