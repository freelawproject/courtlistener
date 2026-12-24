import datetime
from typing import Any, cast
from unittest import mock

import time_machine
from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.test.utils import override_settings
from django.urls import reverse
from django.utils.dateformat import format
from django.utils.timezone import localtime, now
from elasticsearch.dsl import Q, connections
from waffle.testutils import override_switch

from cl.alerts.factories import AlertFactory
from cl.alerts.management.commands.cl_send_recap_alerts import (
    get_day_before_query_date,
    index_daily_recap_documents,
)
from cl.alerts.models import (
    SCHEDULED_ALERT_HIT_STATUS,
    SEARCH_TYPES,
    Alert,
    ScheduledAlertHit,
)
from cl.alerts.utils import (
    has_document_alert_hit_been_triggered,
    percolate_es_document,
    prepare_percolator_content,
    set_skip_percolation_if_bankruptcy_data,
    set_skip_percolation_if_parties_data,
)
from cl.api.factories import WebhookFactory
from cl.api.models import WebhookEvent, WebhookEventType
from cl.api.utils import get_webhook_deprecation_date
from cl.donate.models import (
    MembershipPaymentStatus,
    NeonMembership,
    NeonMembershipLevel,
)
from cl.lib.date_time import midnight_pt
from cl.lib.redis_utils import get_redis_interface
from cl.lib.test_helpers import RECAPSearchTestCase
from cl.people_db.factories import (
    AttorneyFactory,
    AttorneyOrganizationFactory,
    PartyFactory,
    PartyTypeFactory,
)
from cl.people_db.models import Attorney
from cl.recap.factories import DocketWithBankruptcyDataFactory
from cl.recap.mergers import (
    add_bankruptcy_data_to_docket,
    add_parties_and_attorneys,
)
from cl.search.documents import (
    ES_CHILD_ID,
    DocketDocument,
    RECAPPercolator,
    RECAPSweepDocument,
)
from cl.search.factories import (
    BankruptcyInformationFactory,
    CitationWithParentsFactory,
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
    RECAPDocumentFactory,
    SCOTUSDocumentFactory,
)
from cl.search.models import Docket, RECAPDocument
from cl.search.state.texas.factories import TexasDocumentFactory
from cl.search.tasks import (
    index_docket_parties_in_es,
)
from cl.tests.cases import (
    ESIndexTestCase,
    MockTallyStatMixin,
    SearchAlertsAssertions,
    TestCase,
)
from cl.tests.utils import MockResponse
from cl.users.factories import UserProfileWithParentsFactory


@mock.patch(
    "cl.alerts.utils.get_alerts_set_prefix",
    return_value="alert_hits_sweep",
)
@override_switch("increment-stats", active=True)
@override_settings(WAFFLE_CACHE_PREFIX="RECAPAlertsSweepIndexTest")
class RECAPAlertsSweepIndexTest(
    MockTallyStatMixin,
    RECAPSearchTestCase,
    ESIndexTestCase,
    TestCase,
    SearchAlertsAssertions,
):
    """RECAP Alerts Sweep Index Tests."""

    @staticmethod
    def rebuild_percolator_index():
        RECAPPercolator._index._name = "recap_percolator_sweep"
        RECAPPercolator._index.delete(ignore=404)
        RECAPPercolator.init()

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")

        # runs early each day. Use minus two hours to prevent errors caused by
        # Daylight Saving Time transitions.
        date_now = midnight_pt(now().date()) - datetime.timedelta(hours=2)
        cls.mock_date_indexing = date_now - datetime.timedelta(days=1)
        cls.mock_date = date_now
        with (
            time_machine.travel(cls.mock_date_indexing, tick=False),
            cls.captureOnCommitCallbacks(execute=True),
        ):
            super().setUpTestData()

            cls.user_profile = UserProfileWithParentsFactory()
            NeonMembership.objects.create(
                level=NeonMembershipLevel.LEGACY,
                user=cls.user_profile.user,
                payment_status=MembershipPaymentStatus.SUCCEEDED,
            )
            cls.user_profile_2 = UserProfileWithParentsFactory()
            NeonMembership.objects.create(
                level=NeonMembershipLevel.LEGACY,
                user=cls.user_profile_2.user,
                payment_status=MembershipPaymentStatus.SUCCEEDED,
            )
            cls.user_profile_no_member = UserProfileWithParentsFactory()
            cls.user_profile_unlimited_alerts = UserProfileWithParentsFactory(
                unlimited_docket_alerts=True
            )
            cls.webhook_enabled = WebhookFactory(
                user=cls.user_profile.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
            )

    def setUp(self):
        super().setUp()
        self.r = get_redis_interface("CACHE")
        self.r.delete("alert_sweep:task_id")
        keys = self.r.keys("alert_hits_sweep:*")
        if keys:
            self.r.delete(*keys)

    def test_filter_recap_alerts_to_send(self, mock_prefix) -> None:
        """Test filtering RECAP alerts that meet the following conditions to be sent.

        - RECAP type alert.
        - RT or DLY rate
        - RT alerts require the user to have an active membership or the
        unlimited search alerts flag.
        """
        rt_recap_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test RT RECAP Alert",
            query="docket_number=1:21-bk-1234&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        rt_recap_alert_unlimited_flag = AlertFactory(
            user=self.user_profile_unlimited_alerts.user,
            rate=Alert.REAL_TIME,
            name="Unlimited Search - Test RT RECAP Alert",
            query="docket_number=1:21-bk-1234&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        dly_recap_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.DAILY,
            name="Test DLY RECAP Alert",
            query='q="401 Civil"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        AlertFactory(
            user=self.user_profile_no_member.user,
            rate=Alert.REAL_TIME,
            name="Test RT RECAP Alert no Member",
            query='q="401 Civil"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)
            alerts_runtime_naive = datetime.datetime.now()

        # Validate that 3 emails were sent: one for each valid alert above.
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(rt_recap_alert.name, html_content)

        # Confirm that query overridden in the 'View Full Results' URL to
        # include a filter by timestamp.
        self._assert_timestamp_filter(
            html_content,
            Alert.REAL_TIME,
            alerts_runtime_naive,
            sweep_index=True,
        )

        # Confirm Alert date_last_hit is updated.
        rt_recap_alert.refresh_from_db()
        self.assertEqual(
            rt_recap_alert.date_last_hit,
            self.mock_date,
            msg="Alert date of last hit didn't match.",
        )

        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertIn(rt_recap_alert_unlimited_flag.name, html_content)

        html_content = self.get_html_content_from_email(mail.outbox[-1])
        # Confirm that query overridden in the 'View Full Results' URL to
        # include a filter by timestamp.
        self._assert_timestamp_filter(
            html_content, Alert.DAILY, alerts_runtime_naive
        )

        # Confirm Alert date_last_hit is updated.
        dly_recap_alert.refresh_from_db()
        self.assertEqual(
            dly_recap_alert.date_last_hit,
            self.mock_date,
            msg="Alert date of last hit didn't match.",
        )

        self.assertIn(dly_recap_alert.name, html_content)

    def test_index_daily_recap_documents(self, mock_prefix) -> None:
        """Test index_daily_recap_documents method over different documents conditions."""
        RECAPSweepDocument._index.delete(ignore=404)
        RECAPSweepDocument.init()
        recap_search = DocketDocument.search()
        recap_dockets = recap_search.query(Q("match", docket_child="docket"))
        self.assertEqual(recap_dockets.count(), 2)

        recap_documents = recap_search.query(
            Q("match", docket_child="recap_document")
        )
        self.assertEqual(recap_documents.count(), 3)

        sweep_search = RECAPSweepDocument.search()
        self.assertEqual(
            sweep_search.count(),
            0,
            msg="Wrong number of documents in the sweep index.",
        )

        # Index documents based Dockets changed yesterday + all their
        # RECAPDocuments indexed.
        with time_machine.travel(self.mock_date, tick=False):
            query_date = get_day_before_query_date()
            documents_indexed = index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                query_date,
                testing=True,
            )
        self.assertEqual(
            documents_indexed, 5, msg="Wrong number of documents indexed."
        )

        sweep_search = RECAPSweepDocument.search()
        dockets_sweep = sweep_search.query(Q("match", docket_child="docket"))
        self.assertEqual(dockets_sweep.count(), 2)

        documents_sweep = sweep_search.query(
            Q("match", docket_child="recap_document")
        )
        self.assertEqual(documents_sweep.count(), 3)

        # Index Docket changed today + their RECAPDocuments indexed on
        # previous days
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-1234",
                source=Docket.RECAP,
            )

        # Its related RD is ingested two days before.
        mock_two_days_before = self.mock_date - datetime.timedelta(days=2)
        with (
            time_machine.travel(mock_two_days_before, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                is_available=True,
            )

        # Run the indexer.
        with time_machine.travel(self.mock_date, tick=False):
            query_date = get_day_before_query_date()
            documents_indexed = index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                query_date,
                testing=True,
            )
        self.assertEqual(
            documents_indexed, 7, msg="Wrong number of documents indexed."
        )

        # Index a RECAPDocument changed today including its parent Docket
        # indexed on previous days.
        with (
            time_machine.travel(mock_two_days_before, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket_2 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE OFF",
                docket_number="1:21-bk-1250",
                source=Docket.RECAP,
            )

        # Its related RD is ingested yesterday.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de_2 = DocketEntryFactory(
                docket=docket_2,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            RECAPDocumentFactory(
                docket_entry=alert_de_2,
                description="Motion to File Lorem",
                document_number="2",
            )

        # Run the indexer.
        with time_machine.travel(self.mock_date, tick=False):
            query_date = get_day_before_query_date()
            documents_indexed = index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                query_date,
                testing=True,
            )
        self.assertEqual(
            documents_indexed, 9, msg="Wrong number of documents indexed."
        )

        # Docket and RD created on previous days, will be used later to confirm
        # documents got indexed into the sweep index after partial updates.
        mock_five_days_before = self.mock_date - datetime.timedelta(days=5)
        with (
            time_machine.travel(mock_five_days_before, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket_old = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED LOREM OFF",
                docket_number="1:21-bk-1254",
                source=Docket.RECAP,
            )
            alert_de_old = DocketEntryFactory(
                docket=docket_old,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            RECAPDocumentFactory(
                docket_entry=alert_de_old,
                description="Motion to File",
                document_number="1",
                is_available=True,
            )
            rd_old_2 = RECAPDocumentFactory(
                docket_entry=alert_de_old,
                description="Motion to File 2",
                document_number="2",
                is_available=True,
            )

        # Run the indexer. No new documents re_indexed.
        with time_machine.travel(self.mock_date, tick=False):
            query_date = get_day_before_query_date()
            documents_indexed = index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                query_date,
                testing=True,
            )
        self.assertEqual(
            documents_indexed, 9, msg="Wrong number of documents indexed."
        )

        # Update the documents yesterday:
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_old_2.document_number = "3"
            rd_old_2.save()

        # Run the indexer. No new documents re_indexed.
        with time_machine.travel(self.mock_date, tick=False):
            query_date = get_day_before_query_date()
            documents_indexed = index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                query_date,
                testing=True,
            )
        self.assertEqual(
            documents_indexed, 11, msg="Wrong number of documents indexed."
        )

        # Update the Docket yesterday:
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket_old.case_name = "SUBPOENAS SERVED LOREM OFF UPDATED"
            docket_old.save()

        # Run the indexer. No new documents re_indexed.
        with time_machine.travel(self.mock_date, tick=False):
            query_date = get_day_before_query_date()
            documents_indexed = index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                query_date,
                testing=True,
            )
        self.assertEqual(
            documents_indexed, 12, msg="Wrong number of documents indexed."
        )

        docket_old.delete()
        docket.delete()
        docket_2.delete()

    def test_filter_out_alerts_to_send_by_query_and_hits(
        self, mock_prefix
    ) -> None:
        """Test RECAP alerts can be properly filtered out according to their query and hits matched conditions.

        - Docket-only Alerts should be triggered only if the Docket was
          modified on the day. This prevents sending Alerts due to related
          RDs added on the same day which can match the query due to parent
          fields indexed into the RDs.
            - The Docket or RD shouldn’t have triggered the alert previously.
            - RECAP-only Alerts should only include RDs that have not triggered the
              same alert previously. If there are no hits after filtering RDs,
              don’t send the alert.
            - Cross-object queries should only include RDs that have not triggered
              the same alert previously. If there are no hits after filtering RDs,
              don’t send the alert.

        Assert the content structure accordingly.
        """
        # This docket-only alert matches a Docket ingested today.
        docket_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Docket Only",
            query='q="401 Civil"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            self.de.docket.case_name,
            0,
        )

        # Assert email text version:
        txt_email = mail.outbox[0].body
        self.assertIn(docket_only_alert.name, txt_email)

        # The following test shouldn't match the Docket-only alert when the RD
        # is added today since its parent Docket was not modified today.
        AlertFactory(
            user=self.user_profile_2.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Docket Only Not Triggered",
            query='q="405 Civil"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        # Simulate docket is ingested a day before.
        one_day_before = self.mock_date_indexing - datetime.timedelta(days=1)
        with (
            time_machine.travel(one_day_before, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:21-bk-1234",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="'U.S. Government Defendant",
                jury_demand="1,000,000",
            )

        # Its related RD is ingested yesterday.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652436",
                plain_text="plain text for 018036652436",
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)
        # The RD ingestion's shouldn't match the docket-only alert.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        # Test a RECAP-only alert query.
        recap_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert RECAP Only",
            query='q="plain text for 018036652436"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)
        # 1 New alert should be triggered.
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self._confirm_number_of_alerts(html_content, 1)
        # Only one child hit should be included in the case within the alert.
        self._count_alert_hits_and_child_hits(
            html_content,
            recap_only_alert.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            [rd.description],
        )
        # Assert email text version:
        txt_email = mail.outbox[1].body
        self.assertIn(recap_only_alert.name, txt_email)
        self.assertIn(rd.description, txt_email)

        # Confirm that the document timestamp "Date Updated" is rendered in the alert
        self._assert_date_updated(
            self.mock_date_indexing, html_content, txt_email
        )

        # Confirm docket entries are sorted by order_by=desc in the docket URL
        self.assertIn(
            f"https://www.courtlistener.com{alert_de.docket.get_absolute_url()}?order_by=desc",
            html_content,
        )
        self.assertIn(
            f"https://www.courtlistener.com{alert_de.docket.get_absolute_url()}?order_by=desc",
            txt_email,
        )

        # Trigger the same alert again to confirm that no new alert is
        # triggered because previous hits have already triggered the same alert
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)
        # No new alert should be triggered.
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # Create a new RD for the same DocketEntry to confirm this new RD is
            # properly included in the alert email.
            rd_2 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 2",
                document_number="2",
                is_available=True,
                page_count=3,
                pacer_doc_id="018036652436",
                plain_text="plain text for 018036652436",
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing only the new RD created.
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[2])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            [rd_2.description],
        )

        # The following test confirms that hits previously matched with other
        # alerts can match a different alert.
        recap_only_alert_2 = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert RECAP Only Docket Entry",
            query=f"q=docket_entry_id:{alert_de.pk}&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing two RDs (rd and rd_2)
        self.assertEqual(
            len(mail.outbox), 4, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[3])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            recap_only_alert_2.name,
            alert_de.docket.case_name,
            [rd.description, rd_2.description],
        )
        # Assert email text version:
        txt_email = mail.outbox[3].body
        self.assertIn(recap_only_alert.name, txt_email)
        self.assertIn(rd.description, txt_email)
        self.assertIn(rd_2.description, txt_email)

        # The following test confirms that a cross-object alert is properly
        # matched and triggered
        cross_object_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object query",
            query=f'q="Motion to File 2"&docket_number={docket.docket_number}&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing one RD (rd_2)
        self.assertEqual(
            len(mail.outbox), 5, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[4])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            cross_object_alert.name,
            alert_de.docket.case_name,
            [rd_2.description],
        )
        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        # Assert webhook event child hits.
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            cross_object_alert.name,
            1,
            alert_de.docket.case_name,
            1,
        )

        # Assert email text version:
        txt_email = mail.outbox[4].body
        self.assertIn(cross_object_alert.name, txt_email)
        self.assertIn(rd_2.description, txt_email)

        docket.delete()

    def test_special_cross_object_alerts_or_clause(self, mock_prefix) -> None:
        """This test confirms that hits are properly filtered out or included in alerts for special cross-object alerts that can match either a Docket-only hit and/or Docket + RDs simultaneously in the same hit. These cases include queries that use an OR clause combining Docket field + RD fields."""
        # The following test confirms that an alert with a query that can match
        # a Docket or RECAPDocuments from different cases simultaneously are
        # properly filtered.
        cross_object_alert_d_or_rd_field = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object query",
            query=f"q=docket_id:{self.de.docket.pk} OR pacer_doc_id:{self.rd_2.pacer_doc_id}&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing a Docket-only hit and a
        # Docket with the nested RD matched.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self._confirm_number_of_alerts(html_content, 1)

        # This hit should only display the Docket matched by its ID,
        # no RECAPDocument should be matched.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_d_or_rd_field.name,
            2,
            self.de.docket.case_name,
            0,
        )
        # The second hit should display the rd_2 nested below its parent docket.
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_d_or_rd_field.name,
            self.de_1.docket.case_name,
            [self.rd_2.description],
        )
        # Assert email text version:
        txt_email = mail.outbox[0].body
        self.assertIn(cross_object_alert_d_or_rd_field.name, txt_email)
        self.assertIn(self.rd_2.description, txt_email)

        # This test confirms that we're able to trigger cross-object alerts
        # that include an OR clause and match documents that belong to the
        # same case.
        cross_object_alert_d_or_rd_field_same_case = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object query",
            query=f"q=docket_id:{self.de.docket.pk} OR pacer_doc_id:{self.rd.pacer_doc_id}&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered, containing the RD document nested
        # below its parent docket.
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self._confirm_number_of_alerts(html_content, 1)
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_d_or_rd_field.name,
            1,
            self.de.docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_d_or_rd_field_same_case.name,
            self.de.docket.case_name,
            [self.rd.description],
        )

    def test_special_cross_object_alerts_text_query(self, mock_prefix) -> None:
        """This test confirms that hits are properly filtered out or included in alerts for special cross-object alerts that can match either a Docket-only hit and/or Docket + RDs simultaneously in the same hit. These cases include queries that use a text query that can match a Docket and RD field simultaneously."""
        # This test confirms a text query cross-object alert matches documents
        # according to trigger conditions like indexed date and previous triggers
        # by the same document.
        cross_object_alert_text = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object text query",
            query='q="United states"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        mock_two_days_before = self.mock_date_indexing - datetime.timedelta(
            days=2
        )
        with (
            time_machine.travel(mock_two_days_before, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="United States of America",
                docket_number="1:21-bk-1009",
                source=Docket.RECAP,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # No alert should be triggered since the matched docket was not
        # modified during the current day.
        self.assertEqual(
            len(mail.outbox), 0, msg="Outgoing emails don't match."
        )

        # Index new documents that match cross_object_alert_text, an RD, and
        # an empty docket.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File",
            )
            rd_3 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File New",
                document_number="2",
                pacer_doc_id="018036652875",
                plain_text="United states Lorem",
            )

            docket_2 = DocketFactory(
                court=self.court,
                case_name="United States vs Lorem",
                docket_number="1:21-bk-1008",
                source=Docket.RECAP,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # An alert should be triggered containing two hits. One matched by
        # the rd_3 plain text description and one matched by docket_2 case_name
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self._confirm_number_of_alerts(html_content, 1)
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_text.name,
            2,
            docket.case_name,
            1,
        )
        # rd_3 should appear nested in this hit.
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_text.name,
            docket.case_name,
            [rd_3.description],
        )
        # The docket_2 hit shouldn't contain RDs.
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_text.name,
            docket_2.case_name,
            [],
        )
        # Modify 1:21-bk-1009 docket today:
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.cause = "405 Civil"
            docket.save()

        # Trigger the alert again:
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing the docket as a hit with
        # no nested RDs.
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        self._confirm_number_of_alerts(html_content, 1)
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_text.name,
            1,
            docket.case_name,
            0,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_text.name,
            docket.case_name,
            [],
        )

        # Trigger alert again:
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)
        # No new alerts should be triggered.
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        # Index new documents that match cross_object_alert_text, an RD, and
        # an empty docket.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Hearing new",
                document_number="3",
                pacer_doc_id="0180366528790",
                plain_text="Lorem ipsum",
            )
            rd_5 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Hearing new 2",
                document_number="4",
                pacer_doc_id="018026657750",
                plain_text="United states of america plain text",
            )

        # This test confirms that we're able to trigger cross-object alerts
        # that include an OR clause and a cross-object text query.
        cross_object_alert_d_or_rd_field_text_query = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object query combined.",
            query=f"q=docket_id:{self.de.docket.pk} OR "
            f"pacer_doc_id:{self.rd.pacer_doc_id} OR "
            f'("United States of America" OR '
            f"pacer_doc_id:{rd_3.pacer_doc_id})&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered, containing the RD document nested below
        # its parent docket.
        html_content = self.get_html_content_from_email(mail.outbox[2])
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )
        # The email contains two alerts: one for cross_object_alert_text
        # triggered by the new rd_5 added, and one for cross_object_alert_d_or_rd_field_text_query.
        self._confirm_number_of_alerts(html_content, 2)
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_text.name,
            1,
            docket.case_name,
            1,
        )
        # The cross_object_alert_d_or_rd_field_text_query alert contains two
        # hits. The first one matches "docket" and rd_3 and rd_5 nested below
        # due to the OR clause in the text query, and the second hit matches
        # self.de.docket and self.rd.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_d_or_rd_field_text_query.name,
            2,
            docket.case_name,
            2,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_d_or_rd_field_text_query.name,
            docket.case_name,
            [rd_3.description, rd_5.description],
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_d_or_rd_field_text_query.name,
            self.de.docket.case_name,
            [self.rd.description],
        )

        # This test confirms that hits are properly filtered when using AND in
        # the text query.
        cross_object_alert_d_or_rd_field_text_query_and = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object query combined.",
            query=f'q=("United States of America" AND '
            f"pacer_doc_id:{rd_3.pacer_doc_id})&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered, containing rd_3 document nested below
        # its parent docket.
        html_content = self.get_html_content_from_email(mail.outbox[3])
        self.assertEqual(
            len(mail.outbox), 4, msg="Outgoing emails don't match."
        )
        self._confirm_number_of_alerts(html_content, 1)
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_d_or_rd_field_text_query_and.name,
            1,
            docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_d_or_rd_field_text_query_and.name,
            docket.case_name,
            [rd_3.description],
        )

        docket.delete()
        docket_2.delete()

    @mock.patch("cl.alerts.management.commands.cl_send_recap_alerts.logger")
    def test_alert_fails_gracefully(self, mock_logger, mock_prefix) -> None:
        """This test confirms that if an alert has bad syntax or another Elasticsearch issue that prevents it from being sent, it fails gracefully by logging the error and continuing with the remaining alerts."""
        AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Failing Alert query",
            query="q=test :&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Good query",
            query="q=SUBPOENAS SERVED OFF&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)
        error = "ApiError(200, 'N/A', 'Failed to parse query [test AND :]')"
        mock_logger.warning.assert_called_with(
            "ApiError when querying an alert from the sweep index: %s", error
        )
        # Confirm remaining alert was properly sent.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        # Confirm alert_sweep keys are removed from Redis.
        self.assertFalse(self.r.exists("alert_sweep:main_re_index_completed"))
        self.assertFalse(self.r.exists("alert_sweep:rd_re_index_completed"))

    def test_send_alerts_on_custom_date(self, mock_prefix) -> None:
        """This test confirms that the cl_send_recap_alerts --query-date argument works correctly to send alerts for the specified date."""
        indexing_date = self.mock_date - datetime.timedelta(days=5)
        with (
            time_machine.travel(indexing_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 5 Days Ago",
                docket_number="1:21-bk-1239",
                source=Docket.RECAP,
            )

        AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert 5 days ago",
            query="q=SUBPOENAS SERVED 5 Days Ago&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )

        # Run the command using a date that should not trigger any alerts.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            call_command(
                "cl_send_recap_alerts",
                query_date=indexing_date - datetime.timedelta(days=1),
                testing_mode=True,
            )
        # No alerts should be triggered.
        self.assertEqual(
            len(mail.outbox), 0, msg="Outgoing emails don't match."
        )

        # Run the command on the same date the documents were indexed.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            call_command(
                "cl_send_recap_alerts",
                query_date=indexing_date,
                testing_mode=True,
            )
        # Confirm remaining alert was properly sent.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

    def test_limit_alert_case_child_hits(self, mock_prefix) -> None:
        """Test limit case child hits up to 5 and display the "View additional results for this Case" button."""
        with (
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=self.de.docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            rd_descriptions = []
            for i in range(4):
                rd = RECAPDocumentFactory(
                    docket_entry=alert_de,
                    description=f"Motion to File {i + 1}",
                    document_number=f"{i + 1}",
                    pacer_doc_id=f"018036652436{i + 1}",
                )
                if i < 3:
                    # Omit the last alert to compare. Only up to 3 should be
                    # included in the case.
                    rd_descriptions.append(rd.description)

        recap_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert RECAP Only Docket Entry",
            query=f"q=docket_entry_id:{alert_de.pk}&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(recap_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The case alert should contain up to 3 child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            recap_only_alert.name,
            1,
            self.de.docket.case_name,
            3,
        )
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            rd_descriptions,
        )
        # Assert the View more results button is present in the alert.
        self.assertIn("View Additional Results for this Case", html_content)

        # Assert email text version:
        txt_email = mail.outbox[0].body
        self.assertIn(recap_only_alert.name, txt_email)
        for description in rd_descriptions:
            with self.subTest(
                description=description, msg="Plain text descriptions"
            ):
                self.assertIn(
                    description,
                    txt_email,
                    msg="RECAPDocument wasn't found in the email content.",
                )

        self.assertIn("View Additional Results for this Case", txt_email)

        alert_de.delete()

    def test_cross_object_parties_alert_query(self, mock_prefix) -> None:
        """Test a cross object alert including parties can be properly triggered."""
        cross_object_parties_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Cross",
            query='party_name="Janet Dolor"&q=MOTION Sed que ipsa&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )

        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=self.de.docket,
                entry_number=2,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION Sed que ipsa quae ab illo inventore",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File Party Test",
                document_number="2",
                pacer_doc_id="01803665243325",
            )
            firm = AttorneyOrganizationFactory(
                name="Associates LLP 3", lookup_key="firm_llp_2"
            )
            attorney = AttorneyFactory(
                name="John Lorem",
                organizations=[firm],
                docket=self.de.docket,
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Defendant Janet Dolor",
                    docket=self.de.docket,
                    attorneys=[attorney],
                ),
                docket=self.de.docket,
            )
            index_docket_parties_in_es.delay(self.de.docket.pk)

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        html_content = self.get_html_content_from_email(mail.outbox[0])

        self._confirm_number_of_alerts(html_content, 1)
        # Only one child hit should be included in the case within the alert.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_parties_alert.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_parties_alert.name,
            alert_de.docket.case_name,
            [rd.description],
        )

        # Trigger alert again.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # Shouldn't be sent again.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        alert_de.delete()

    def test_docket_only_parties_alert_query(self, mock_prefix) -> None:
        """Test a docket only alert including parties can be properly triggered."""
        docket_parties_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Docket Only Parties",
            query='atty_name="Debbie Russell"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        html_content = self.get_html_content_from_email(mail.outbox[0])
        self._confirm_number_of_alerts(html_content, 1)
        # No child hits in the docket only alert.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_parties_alert.name,
            1,
            self.de.docket.case_name,
            0,
        )

        # Trigger alert again.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # Shouldn't be sent again.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

    @override_settings(SCHEDULED_ALERT_HITS_LIMIT=3)
    def test_multiple_alerts_email_hits_limit_per_alert(
        self, mock_prefix
    ) -> None:
        """Test multiple alerts can be grouped in an email and hits within an alert are limited to SCHEDULED_ALERT_HITS_LIMIT (3) hits."""
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-123",
                source=Docket.RECAP,
                cause="410 Civil",
            )
            dockets_created = []
            for i in range(3):
                docket_created = DocketFactory(
                    court=self.court,
                    case_name=f"SUBPOENAS SERVED CASE {i}",
                    docket_number=f"1:21-bk-123{i}",
                    source=Docket.RECAP,
                    cause="410 Civil",
                )
                dockets_created.append(docket_created)

            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                pacer_doc_id="018036652439",
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 2",
                document_number="2",
                pacer_doc_id="018036652440",
                plain_text="plain text lorem",
            )

        docket_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Docket Only",
            query='q="410 Civil"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        recap_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert RECAP Only Docket Entry",
            query=f"q=docket_entry_id:{alert_de.pk}&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        cross_object_alert_with_hl = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object",
            query=f'q="File Amicus Curiae" AND "Motion to File 2" AND '
            f'"plain text lorem" AND "410 Civil" AND '
            f"id:{rd_2.pk}&docket_number={docket.docket_number}"
            f'&case_name="{docket.case_name}"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        AlertFactory(
            user=self.user_profile_2.user,
            rate=Alert.REAL_TIME,
            name="Test Alert Cross-object",
            query=f'q="File Amicus Curiae" AND "Motion to File 2" AND '
            f'"plain text lorem" AND "410 Civil" AND '
            f"id:{rd_2.pk}&docket_number={docket.docket_number}"
            f'&case_name="{docket.case_name}"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        # Assert webhooks.
        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        self.assertEqual(len(webhook_events), 3)
        # Assert docket-only alert.
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 3)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            3,
            docket.case_name,
            0,
        )
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            docket_only_alert.name,
            3,
            docket.case_name,
            0,
        )

        # Assert RECAP-only alert.
        self.assertIn(recap_only_alert.name, html_content)
        # The recap-only alert contain 2 child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            recap_only_alert.name,
            1,
            alert_de.docket.case_name,
            2,
        )
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            recap_only_alert.name,
            1,
            alert_de.docket.case_name,
            2,
        )
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            [rd.description, rd_2.description],
        )

        # Assert Cross-object alert.
        self.assertIn(recap_only_alert.name, html_content)
        # The cross-object alert only contain 1 child hit.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_with_hl.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            cross_object_alert_with_hl.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_with_hl.name,
            alert_de.docket.case_name,
            [rd_2.description],
        )

        # Assert HL in the cross_object_alert_with_hl
        self.assertIn(f"<strong>{docket.case_name}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{docket.case_name}</strong>"), 1
        )
        self.assertIn(f"<strong>{docket.docket_number}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{docket.docket_number}</strong>"), 1
        )
        self.assertIn(f"<strong>{rd_2.plain_text}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{rd_2.plain_text}</strong>"), 1
        )
        self.assertIn(f"<strong>{rd_2.description}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{rd_2.description}</strong>"), 1
        )
        self.assertIn("<strong>File Amicus Curiae</strong>", html_content)
        self.assertEqual(
            html_content.count("<strong>File Amicus Curiae</strong>"), 1
        )

        # Assert HL content in webhooks.
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "caseName",
            f"<strong>{docket.case_name}</strong>",
            child_field=False,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "docketNumber",
            f"<strong>{docket.docket_number}</strong>",
            child_field=False,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "snippet",
            f"<strong>{rd_2.plain_text}</strong>",
            child_field=True,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "short_description",
            f"<strong>{rd_2.description}</strong>",
            child_field=True,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "description",
            "<strong>File Amicus Curiae</strong>",
            child_field=True,
        )

        # Assert email text version:
        txt_email = mail.outbox[0].body
        self.assertIn(recap_only_alert.name, txt_email)
        self.assertIn(docket_only_alert.name, txt_email)
        self.assertIn(cross_object_alert_with_hl.name, txt_email)
        for description in [rd.description, rd_2.description]:
            with self.subTest(
                description=description, msg="Plain text descriptions"
            ):
                self.assertIn(
                    description,
                    txt_email,
                    msg="RECAPDocument wasn't found in the email content.",
                )

        docket.delete()
        for d in dockets_created:
            d.delete()

    def test_schedule_wly_and_mly_recap_alerts(self, mock_prefix) -> None:
        """Test Weekly and Monthly RECAP Search Alerts are scheduled daily before being sent later."""
        docket_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.WEEKLY,
            name="Test Alert Docket Only",
            query='q="401 Civil"&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        recap_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.MONTHLY,
            name="Test Alert RECAP Only Docket Entry",
            query=f"q=docket_entry_id:{self.de.pk}&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        cross_object_alert_with_hl = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.WEEKLY,
            name="Test Alert Cross-object",
            query=f'q="401 Civil" id:{self.rd.pk}&type=r',
            alert_type=SEARCH_TYPES.RECAP,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # Weekly and monthly alerts are not sent right away but are scheduled as
        # ScheduledAlertHit to be sent by the cl_send_scheduled_alerts command.
        self.assertEqual(
            len(mail.outbox), 0, msg="Outgoing emails don't match."
        )
        schedule_alerts = ScheduledAlertHit.objects.all()
        self.assertEqual(schedule_alerts.count(), 3)

        # Webhooks are send immediately as hits are matched.
        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        self.assertEqual(len(webhook_events), 3)

        week_ago = self.mock_date + datetime.timedelta(days=7)
        with time_machine.travel(week_ago, tick=False):
            # Send scheduled Weekly alerts and check assertions.
            call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)
            alerts_runtime_naive = datetime.datetime.now()

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        # Assert docket-only alert.
        html_content = self.get_html_content_from_email(mail.outbox[0])

        # Confirm that query overridden in the 'View Full Results' URL to
        # include a filter by timestamp.
        self._assert_timestamp_filter(
            html_content, Alert.WEEKLY, alerts_runtime_naive
        )

        # Confirm Alert date_last_hit is updated.
        docket_only_alert.refresh_from_db()
        self.assertEqual(
            docket_only_alert.date_last_hit,
            week_ago,
            msg="Alert date of last hit didn't match.",
        )

        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            self.de.docket.case_name,
            0,
        )
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_with_hl.name,
            1,
            self.de.docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_with_hl.name,
            self.de.docket.case_name,
            [self.rd.description],
        )
        # Assert email text version:
        txt_email = mail.outbox[0].body
        self.assertIn(docket_only_alert.name, txt_email)
        self.assertIn(cross_object_alert_with_hl.name, txt_email)
        self.assertIn(self.rd.description, txt_email)

        # Confirm that the document timestamp "Date Updated" is rendered in the alert
        self._assert_date_updated(
            self.mock_date_indexing, html_content, txt_email
        )

        # Send scheduled Monthly alerts and check assertions.
        current_date = localtime(now()).replace(day=1, hour=8)
        with time_machine.travel(current_date, tick=False):
            call_command("cl_send_scheduled_alerts", rate=Alert.MONTHLY)
            alerts_runtime_naive = datetime.datetime.now()

        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[1])

        # Confirm that query overridden in the 'View Full Results' URL to
        # include a filter by timestamp.
        self._assert_timestamp_filter(
            html_content, Alert.MONTHLY, alerts_runtime_naive
        )

        # Confirm Alert date_last_hit is updated.
        recap_only_alert.refresh_from_db()
        self.assertEqual(
            recap_only_alert.date_last_hit,
            current_date,
            msg="Alert date of last hit didn't match.",
        )

        self._count_alert_hits_and_child_hits(
            html_content,
            recap_only_alert.name,
            1,
            self.de.docket.case_name,
            2,
        )
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            self.de.docket.case_name,
            [self.rd.description, self.rd_att.description],
        )
        # Assert email text version:
        txt_email = mail.outbox[1].body
        self.assertIn(recap_only_alert.name, txt_email)
        self.assertIn(self.rd.description, txt_email)
        self.assertIn(self.rd_att.description, txt_email)

        # Confirm that the document timestamp "Date Updated" is rendered in the alert
        self._assert_date_updated(
            self.mock_date_indexing, html_content, txt_email
        )

    def test_alert_frequency_estimation(self, mock_prefix) -> None:
        """Test alert frequency ES API endpoint for RECAP Alerts."""
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Frequency Test RECAP",
        }
        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "4", "day_count": "100"}
            ),
            search_params,
        )
        self.assertEqual(r.json()["count"], 0)
        with (
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # Docket filed today.
            docket = DocketFactory(
                court=self.court,
                case_name="Frequency Test RECAP",
                docket_number="1:21-bk-1240",
                source=Docket.RECAP,
                date_filed=now().date(),
            )

            # RECAPDocument filed today that belongs to a docket filed outside
            # the estimation range.
            date_outside_range = now() - datetime.timedelta(days=102)
            alert_de = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Frequency Test RECAP",
                    docket_number="1:21-bk-1245",
                    source=Docket.RECAP,
                    date_filed=date_outside_range.date(),
                ),
                entry_number=1,
                date_filed=now().date(),
            )
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Frequency Test RECAP",
                document_number="1",
                pacer_doc_id="018036652450",
            )
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Frequency Test RECAP 2",
                document_number="2",
                pacer_doc_id="0180366524502",
            )

        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "4", "day_count": "100"}
            ),
            search_params,
        )
        # 3 expected hits in the last 100 days for regular alerts.
        # 1 expected hits in the last 100 days for case only alerts.
        self.assertEqual(r.json()["count"], 3)
        self.assertEqual(r.json()["count_case_only"], 1)

        with (
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # RECAPDocument filed today that belongs to a docket filed outside
            # the estimation range.
            date_outside_range = now() - datetime.timedelta(days=102)
            alert_de_2 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Frequency Test RECAP 2",
                    docket_number="1:21-bk-12452",
                    source=Docket.RECAP,
                    date_filed=date_outside_range.date(),
                ),
                entry_number=1,
                date_filed=now().date(),
            )
            RECAPDocumentFactory(
                docket_entry=alert_de_2,
                description="Frequency Test RECAP 2",
                document_number="1",
                pacer_doc_id="018036652453",
            )
            RECAPDocumentFactory(
                docket_entry=alert_de_2,
                description="Frequency Test RECAP 2",
                document_number="2",
                pacer_doc_id="01803665245023",
            )

        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "4", "day_count": "100"}
            ),
            search_params,
        )
        # 5 expected hits in the last 100 days regular alerts.
        # 2 expected hits in the last 100 days for case only alerts.
        self.assertEqual(r.json()["count"], 5)
        self.assertEqual(r.json()["count_case_only"], 2)

        with (
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # Docket filed today.
            docket_2 = DocketFactory(
                court=self.court,
                case_name="Frequency Test RECAP 3",
                docket_number="1:21-bk-12497",
                source=Docket.RECAP,
                date_filed=now().date(),
            )

        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "4", "day_count": "100"}
            ),
            search_params,
        )
        # 6 expected hits in the last 100 days regular alerts.
        # 2 expected hits in the last 100 days for case only alerts.
        self.assertEqual(r.json()["count"], 6)
        self.assertEqual(r.json()["count_case_only"], 2, "error")

        docket.delete()
        docket_2.delete()
        alert_de.docket.delete()
        alert_de_2.docket.delete()

    @override_settings(PERCOLATOR_RECAP_SEARCH_ALERTS_ENABLED=True)
    def test_percolator_plus_sweep_alerts_integration(
        self, mock_prefix
    ) -> None:
        """Integration test to confirm alerts missing by the percolator approach are properly send by the sweep index without duplicating alerts."""
        # Rename percolator index for this test to avoid collisions.
        self.rebuild_percolator_index()

        with self.captureOnCommitCallbacks(execute=True):
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only",
                query='q="410 Civil"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
            cross_object_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Cross-object",
                query='q=pacer_doc_id:0190645981 AND "SUBPOENAS SERVED CASE"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
            cross_object_alert_after_update = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Cross-object 2",
                query='q=pacer_doc_id:0190645981 AND "SUBPOENAS SERVED CASE UPDATED"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )

        with mock.patch("cl.users.signals.notify_new_or_updated_webhook"):
            webhook_2_1 = WebhookFactory(
                user=self.user_profile.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
                version=2,
            )

        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-227",
                source=Docket.RECAP,
                cause="410 Civil",
            )
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )

            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 1",
                document_number="1",
                pacer_doc_id="0190645981",
                plain_text="plain text lorem",
            )
        self.mock_tally_stat.reset_mock()
        with time_machine.travel(self.mock_date, tick=False):
            call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        # Confirm tally_stat was called once by the RT command.
        self.mock_tally_stat.assert_called_once()
        self.assertEqual(self.mock_tally_stat.call_args.kwargs["inc"], 1)

        # Assert webhooks.
        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        # One webhook should be triggered for each webhook version (V1, V2) and
        # for each document ingested that matched each alert. 4 Webhook events total.
        self.assertEqual(
            len(webhook_events), 4, msg="Webhook events didn't match."
        )

        # Confirm webhooks for V1 and V2 are properly triggered.
        webhook_versions = [
            webhook["webhook"]["version"] for webhook in webhook_events
        ]
        self.assertEqual(
            webhook_versions.count(2),
            2,
            msg="Wrong number of V2 webhook events.",
        )
        self.assertEqual(
            webhook_versions.count(1),
            2,
            msg="Wrong number of V1 webhook events.",
        )

        subject = mail.outbox[0].subject
        self.assertIn("2 Alerts have hits:", subject)
        self.assertIn(docket_only_alert.name, subject)
        self.assertIn(cross_object_alert.name, subject)

        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 2)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            docket.case_name,
            0,
        )

        # The cross_object_alert-only alert contain 1 nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert.name,
            1,
            docket.case_name,
            1,
        )

        # Now update the docket case_name to match cross_object_alert_after_update
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.case_name = "SUBPOENAS SERVED CASE UPDATED"
            docket.save()

        # No new alerts triggered by the percolator.
        # cross_object_alert_after_update alert is missed by the percolator.
        # due to the related RECAPDocument is not being percolated after the
        # Docket field update.
        with time_machine.travel(self.mock_date, tick=False):
            call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        # The missing alert should be sent by the Sweep index alert approach.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        # Assert webhooks.
        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        # One webhook should be triggered for each webhook version (V1, V2) and
        # for each document ingested that matched each alert. 6 Webhook events total.
        self.assertEqual(
            len(webhook_events), 6, msg="Webhook events didn't match."
        )

        # Confirm webhooks for V1 and V2 are properly triggered.
        webhook_versions = [
            webhook["webhook"]["version"] for webhook in webhook_events
        ]
        self.assertEqual(
            webhook_versions.count(2),
            3,
            msg="Wrong number of V2 webhook events.",
        )
        self.assertEqual(
            webhook_versions.count(1),
            3,
            msg="Wrong number of V1 webhook events.",
        )

        # Confirm deprecation date webhooks according the version.
        v1_webhook_event = WebhookEvent.objects.filter(
            webhook=self.webhook_enabled
        ).first()
        v2_webhook_event = WebhookEvent.objects.filter(
            webhook=webhook_2_1
        ).first()
        assert v1_webhook_event is not None  # for the type checker
        assert v2_webhook_event is not None  # for the type checker
        v1_content = v1_webhook_event.content
        v2_content = v2_webhook_event.content
        assert v1_content is not None  # for the type checker
        assert v2_content is not None  # for the type checker
        self.assertEqual(
            v1_content["webhook"]["deprecation_date"],
            get_webhook_deprecation_date(settings.WEBHOOK_V1_DEPRECATION_DATE),
        )
        self.assertEqual(v2_content["webhook"]["deprecation_date"], None)

        self.assertEqual(
            mail.outbox[1].subject,
            f"1 Alert has hits: {cross_object_alert_after_update.name}",
        )

        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertIn(cross_object_alert_after_update.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)

        # The cross_object_alert_after_update alert contain 1 nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_after_update.name,
            1,
            docket.case_name,
            1,
        )

        # Confirm total stat increment is 2: 1 from RT + 1 from sweep.
        # (tally_stat may be called more than twice since the sweep command
        # calls it separately for RT and DLY rates, some with inc=0.)
        total_inc = sum(
            c.kwargs["inc"] for c in self.mock_tally_stat.call_args_list
        )
        self.assertEqual(total_inc, 2)
        docket.delete()

    def test_case_only_alerts(self, mock_prefix) -> None:
        """Confirm that case-only alerts are properly sent and that they are triggered only once per case. This means that if a Docket or a RECAPDocument belonging to the case triggers the alert, subsequent changes to the Docket or the ingestion of another matching RECAPDocument for the same case will not trigger the alert again."""
        # Test: Case-only alert Docket Only query
        docket_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Case Only Alert Docket Only query",
            query='q="405 Civil"&type=r',
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        one_day_future = self.mock_date + datetime.timedelta(days=1)
        with (
            time_machine.travel(one_day_future, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:23-bk-1239",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="U.S. Government Defendant",
                jury_demand="1,000,000",
            )

        two_day_future = self.mock_date + datetime.timedelta(days=2)
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(two_day_future, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # The docket-only alert query should be triggered.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match...."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            docket.case_name,
            0,
        )

        # Update the docket on a different day. The case-only alert should not
        # be triggered again.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.docket_number = "1:23-bk-1240"
            docket.save()

        # No new alerts should be triggered for the case only alert.
        with time_machine.travel(self.mock_date, tick=False):
            call_command("cl_send_recap_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox),
            1,
            msg="No new alert should be triggered for this case-only alert.",
        )

        # Confirm that a different Docket can still trigger the case-only alert.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket_2 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE 2",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:23-bk-1250",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="U.S. Government Defendant",
                jury_demand="1,000",
            )

        with time_machine.travel(self.mock_date, tick=False):
            call_command("cl_send_recap_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertIn(docket_only_alert.name, html_content)
        self.assertIn(docket_2.case_name, html_content)

        # Ingest RECAPDocuments for additional test cases.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652436",
                plain_text="plain text for 018036652436",
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 2",
                document_number="2",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652437",
                plain_text="plain text for 018036652437",
            )

        # Test: Case-only alert RECAP only query.
        recap_only_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.WEEKLY,
            name="Test Case Only Alert RECAP Only",
            query='q="plain text for 018036652436"&type=r',
            alert_type=SEARCH_TYPES.DOCKETS,
        )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # Trigger the scheduled weekly alert.
        week_ago = self.mock_date + datetime.timedelta(days=7)
        with time_machine.travel(week_ago, tick=False):
            # Send scheduled Weekly alerts.
            call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)

        # The recap_only alert should be triggered by rd.
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[2])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            [rd.description],
        )

        # Ingest a new document that potentially could trigger the recap_only
        # alert again.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_3 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Hearing",
                document_number="3",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652438",
                plain_text="plain text for 018036652436",
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        with time_machine.travel(week_ago, tick=False):
            # Send scheduled Weekly alerts.
            call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)

        # No new alert should be triggered again, since rd_3 belongs to the
        # same case for which the alert has already been triggered.
        self.assertEqual(
            len(mail.outbox),
            3,
            msg="No new alert should be triggered for this case-only alert.",
        )

        # Test: Case-only alert Cross-object query.
        cross_object_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Case Only Alert Cross-object query",
            query=f'q="Motion to File"&docket_number={docket.docket_number}&type=r',
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing two RDs, rd and rd_2
        self.assertEqual(
            len(mail.outbox), 4, msg="Outgoing emails don't match."
        )

        html_content = self.get_html_content_from_email(mail.outbox[3])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            cross_object_alert.name,
            alert_de.docket.case_name,
            [rd.description, rd_2.description],
        )

        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        # Assert webhook event child hits.
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            cross_object_alert.name,
            1,
            alert_de.docket.case_name,
            2,
        )
        # Assert email text version:
        txt_email = mail.outbox[3].body
        self.assertIn(cross_object_alert.name, txt_email)
        self.assertIn(rd.description, txt_email)

        # Ingest a new document that can trigger the case only alert.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 3",
                document_number="4",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652439",
                plain_text="plain text for 018036652439",
            )

        # No new alerts should be triggered for the case only alert.
        with time_machine.travel(self.mock_date, tick=False):
            call_command("cl_send_recap_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox),
            4,
            msg="No new alert should be triggered for this case-only alert.",
        )

        # Test: Case-only alert Docket OR RECAPDocument query.
        docket_or_rd_alert = AlertFactory(
            user=self.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Case Only Alert Docket OR RECAPDocument query",
            query=f"q=short_description:Hearing OR docketNumber:{docket.docket_number}&type=r",
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
        ):
            call_command("cl_send_recap_alerts", testing_mode=True)

        # A new alert should be triggered containing rd_3
        self.assertEqual(
            len(mail.outbox), 5, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[4])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            docket_or_rd_alert.name,
            alert_de.docket.case_name,
            [rd_3.description],
        )

        # Change a document that potentially could trigger the docket_or_rd_alert
        # alert again.
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_2.description = "Hearing"
            rd_2.save()

        # No new alerts should be triggered, since rd_2 belongs to the same
        # case from which the alert has already been triggered.
        with time_machine.travel(self.mock_date, tick=False):
            call_command("cl_send_recap_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox),
            5,
            msg="No new alert should be triggered for this case-only alert.",
        )

        docket.delete()
        docket_only_alert.delete()
        docket_2.delete()

    def test_sweep_index_skips_scotus(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """SCOTUS search alerts only go through the percolator, so the daily sweep index gets RECAP content changed that day but not SCOTUS content."""
        RECAPSweepDocument._index.delete(ignore=404)
        RECAPSweepDocument.init()
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            scotus_document = SCOTUSDocumentFactory(
                docket_entry__docket__court=CourtFactory(id="scotus")
            )
            rd = RECAPDocumentFactory(
                docket_entry__docket__court=self.court_2,
                docket_entry__docket__source=Docket.RECAP,
            )

        with time_machine.travel(self.mock_date, tick=False):
            index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                get_day_before_query_date(),
                testing=True,
            )

        swept_ids = {hit.meta.id for hit in RECAPSweepDocument.search().scan()}
        self.assertIn(str(rd.docket_entry.docket_id), swept_ids)
        self.assertIn(ES_CHILD_ID(rd.pk).RECAP, swept_ids)
        self.assertNotIn(
            str(scotus_document.docket_entry.docket_id), swept_ids
        )
        self.assertNotIn(ES_CHILD_ID(scotus_document.pk).SCOTUS, swept_ids)

        with self.captureOnCommitCallbacks(execute=True):
            scotus_document.docket_entry.docket.delete()
            rd.docket_entry.docket.delete()

    def test_sweep_index_skips_texas(
        self, mock_prefix: mock.MagicMock
    ) -> None:
        """Texas search alerts only go through the percolator, so the daily sweep index gets RECAP content changed that day but not Texas content."""
        RECAPSweepDocument._index.delete(ignore=404)
        RECAPSweepDocument.init()
        with (
            time_machine.travel(self.mock_date_indexing, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            texas_document = TexasDocumentFactory(
                docket_entry__docket__court=CourtFactory(
                    id="txctapp1", jurisdiction="SA"
                ),
                docket_entry__docket__source=Docket.SCRAPER,
            )
            texas_docket = texas_document.docket_entry.docket
            # The factory saves the docket before its entry exists, when it
            # isn't Texas content yet; saving it again indexes it.
            texas_docket.save()
            rd = RECAPDocumentFactory(
                docket_entry__docket__court=self.court_2,
                docket_entry__docket__source=Docket.RECAP,
            )
        texas_es_id = ES_CHILD_ID(texas_document.pk).TEXAS
        # Both are in the main index, so leaving them out is the sweep's doing.
        self.assertTrue(DocketDocument.exists(id=texas_docket.pk))
        self.assertEqual(
            DocketDocument.search().filter("term", _id=texas_es_id).count(),
            1,
        )

        with time_machine.travel(self.mock_date, tick=False):
            index_daily_recap_documents(
                self.r,
                DocketDocument._index._name,
                RECAPSweepDocument,
                get_day_before_query_date(),
                testing=True,
            )

        swept_ids = {hit.meta.id for hit in RECAPSweepDocument.search().scan()}
        self.assertIn(str(rd.docket_entry.docket_id), swept_ids)
        self.assertNotIn(str(texas_docket.pk), swept_ids)
        self.assertNotIn(texas_es_id, swept_ids)

        with self.captureOnCommitCallbacks(execute=True):
            texas_docket.delete()
            rd.docket_entry.docket.delete()


@override_settings(PERCOLATOR_RECAP_SEARCH_ALERTS_ENABLED=True)
@mock.patch(
    "cl.alerts.utils.get_alerts_set_prefix",
    return_value="alert_hits_percolator",
)
@override_settings(NO_MATCH_HL_SIZE=100)
class RECAPAlertsPercolatorTest(
    RECAPSearchTestCase, ESIndexTestCase, TestCase, SearchAlertsAssertions
):
    """RECAP Alerts Percolator Tests."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")

        date_now = midnight_pt(now().date())
        cls.mock_date = date_now.replace(
            hour=20, minute=0, second=0, microsecond=0
        )
        with time_machine.travel(cls.mock_date, tick=False):
            super().setUpTestData()
            cls.court = CourtFactory(
                id="cand",
                jurisdiction="FB",
                citation_string="California Bank.",
            )
            cls.docket_3 = DocketFactory(
                court=cls.court,
                case_name="SUBPOENAS SERVED OFF",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:21-bk-1235",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="'U.S. Government Defendant",
                jury_demand="1,000,000",
            )
            call_command(
                "cl_index_parent_and_child_docs",
                search_type=SEARCH_TYPES.RECAP,
                queue="celery",
                pk_offset=0,
                testing_mode=True,
            )

            cls.user_profile = UserProfileWithParentsFactory()
            NeonMembership.objects.create(
                level=NeonMembershipLevel.LEGACY,
                user=cls.user_profile.user,
                payment_status=MembershipPaymentStatus.SUCCEEDED,
            )
            cls.webhook_enabled = WebhookFactory(
                user=cls.user_profile.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
            )
            cls.user_profile_2 = UserProfileWithParentsFactory()
            NeonMembership.objects.create(
                level=NeonMembershipLevel.LEGACY,
                user=cls.user_profile_2.user,
                payment_status=MembershipPaymentStatus.SUCCEEDED,
            )
            cls.user_profile_no_member = UserProfileWithParentsFactory()
            cls.webhook_enabled = WebhookFactory(
                user=cls.user_profile_no_member.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
            )

        # Parties with 1 attorney to use "under limit".
        cls.parties_one_attorney = [
            {
                "attorneys": [
                    {
                        "contact": "Littler Mendelson LCC\n3344 Peachtree Road, NE\nSuite 1000\nAtlanta, GA 30326-4083\n404-443-000\nFax: 404-000-000\nEmail: lpp@mail.com\n",
                        "name": "John Limit Attorney",
                        "roles": ["LEAD ATTORNEY"],
                    },
                ],
                "date_terminated": None,
                "extra_info": "",
                "name": "Defendant Janet Dolor",
                "type": "Defendant",
            },
        ]

        # Parties with 2 attorneys to use as "over limit".
        cls.parties_two_attorneys = [
            {
                "attorneys": [
                    {
                        "contact": "Littler Test LCC\n3344 Peachtree Road, NE\nSuite 1000\nAtlanta, GA 30326-4083\n404-443-000\nFax: 404-000-000\nEmail: lpp@mail.com\n",
                        "name": "John Limit Attorney",
                        "roles": ["ATTORNEY TO BE NOTICED"],
                    },
                    {
                        "contact": "Littler Test LCC\n3344 Peachtree Road, NE\nSuite 1000\nAtlanta, GA 30326-4083\n404-443-000\nFax: 404-000-000\nEmail: lpp@mail.com\n",
                        "name": "Jane Limit Attorney",
                        "roles": ["ATTORNEY TO BE NOTICED"],
                    },
                ],
                "date_terminated": None,
                "extra_info": "",
                "name": "Defendant Janet Dolor",
                "type": "Defendant",
            },
        ]

    def _clean_alert_hits(self):
        self.r = get_redis_interface("CACHE")
        keys = self.r.keys("alert_hits_percolator:*")
        if keys:
            self.r.delete(*keys)

    def setUp(self):
        RECAPPercolator._index.delete(ignore=404)
        RECAPPercolator.init()

        self._clean_alert_hits()

        self.percolator_call_count = 0

    def count_percolator_calls(self, method, *args, **kwargs) -> None:
        """Wraps the helper percolator method to count its calls and assert the expected count."""
        # Increment the call count
        self.percolator_call_count += 1

        # Call the method
        return method(*args, **kwargs)

    def reset_and_assert_percolator_count(self, expected) -> None:
        """Resets the helper percolator method count and asserts the expected number of calls."""
        assert self.percolator_call_count == expected, (
            f"Expected {expected} method calls, but got {self.percolator_call_count}"
        )
        self.percolator_call_count = 0

    @classmethod
    def delete_documents_from_index(cls, index_alias, queries):
        es_conn = connections.get_connection()
        for query_id in queries:
            es_conn.delete(index=index_alias, id=query_id)

    def test_recap_document_cross_object_percolator_queries(
        self, mock_prefix
    ) -> None:
        """Test if a variety of RECAPDocuments can trigger cross-object percolator queries."""
        created_queries_ids = []

        # Test Percolate a RECAPDocument. It should match the query containing
        # a Docket query terms + party filter + and RECAPDocument filter.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED ON",
            "attachment_number": "2",
            "party": "Defendant Jane Roe",
            "order_by": "score desc",
        }
        query_id = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id)
        app_label = "search.RECAPDocument"
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd_att.pk)
        )
        expected_queries = 1
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id), True
        )

        # Test Percolate a RECAPDocument. It should match the query containing
        # a Docket query terms and RECAPDocument filter.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED ON",
            "document_number": "1",
            "order_by": "score desc",
        }
        query_id_1 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_1)
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd.pk)
        )
        expected_queries = 1
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_1),
            True,
        )

        # Test Percolate a RECAPDocument. It should match the query containing
        # Docket AND RD text query terms.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "(SUBPOENAS SERVED ON) AND (Amicus Curiae Lorem Served)",
            "order_by": "score desc",
        }
        query_id_2 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_2)
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd.pk)
        )
        expected_queries = 2
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_1),
            True,
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_2),
            True,
        )

        # Test Percolate a RECAPDocument. It should match the query containing
        # Docket AND OR text query terms.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "(SUBPOENAS SERVED ON) OR (Amicus Curiae Lorem Served)",
            "order_by": "score desc",
        }
        query_id_3 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_3)
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd.pk)
        )
        expected_queries = 3
        self.assertEqual(
            len(responses.main_response),
            expected_queries,
            msg="Wrong number of queries matched.",
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_1),
            True,
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_2),
            True,
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_3),
            True,
        )

    def test_recap_document_percolator(self, mock_prefix) -> None:
        """Test if a variety of RECAPDocument triggers a RD-only percolator query."""
        created_queries_ids = []
        # Test percolate text query + different filters.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Mauris iaculis" AND pacer_doc_id:016156723121 AND '
            "entry_date_filed:[2014-07-04T00:00:00Z TO 2014-07-20T00:00:00Z]",
            "document_number": "3",
            "description": "Leave to File",
            "order_by": "score desc",
        }
        query_id = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id)
        app_label = "search.RECAPDocument"
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd_2.pk)
        )
        expected_queries = 1
        self.assertEqual(
            len(responses.main_response),
            expected_queries,
            msg="Matched queries didn't match.",
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id), True
        )

        # Test percolate only filters combination.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "document_number": "1",
            "attachment_number": "2",
            "description": "Amicus Curiae",
            "order_by": "score desc",
        }
        query_id = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id)
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd_att.pk)
        )
        expected_queries = 1
        self.assertEqual(
            len(responses.main_response),
            expected_queries,
            msg="Matched queries didn't match.",
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id), True
        )

        # Test percolate a different document targeting a different filters
        # combination.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Leave to File",
            "document_number": "1",
            "order_by": "score desc",
        }
        query_id = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id)
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd.pk)
        )
        expected_queries = 1
        self.assertEqual(
            len(responses.main_response),
            expected_queries,
            msg="Matched queries didn't match.",
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id), True
        )

        # Test percolate the same document loosen the query.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Leave to File",
            "order_by": "score desc",
        }
        query_id_2 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_2)
        responses = self.prepare_and_percolate_document(
            app_label, str(self.rd.pk)
        )
        expected_queries = 2
        self.assertEqual(
            len(responses.main_response),
            expected_queries,
            msg="Matched queries didn't match.",
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id), True
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_2),
            True,
        )

    def test_docket_percolator(self, mock_prefix) -> None:
        """Test if a variety of Docket documents triggers a percolator query."""
        document_index_alias = DocketDocument._index._name
        created_queries_ids = []

        # Test Percolate a docket object. It shouldn't match the query
        # containing a RECAPDocument filter
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED ON",
            "document_number": "1",
            "order_by": "score desc",
        }
        query_id = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id)
        responses = percolate_es_document(
            str(self.de.docket.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 0
        self.assertEqual(len(responses.main_response), expected_queries)

        # Test Percolate a docket object. It shouldn't match the query
        # containing text query terms contained only in a RD.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "(SUBPOENAS SERVED ON) AND (Amicus Curiae Lorem Served)",
            "order_by": "score desc",
        }
        query_id_1 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_1)
        responses = percolate_es_document(
            str(self.de.docket.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 0
        self.assertEqual(len(responses.main_response), expected_queries)

        # Test Percolate a docket object. Combining docket terms OR RECAPDocument
        # fields. This query can be triggered only by the Docket document.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "(SUBPOENAS SERVED ON) OR (Amicus Curiae Lorem Served)",
            "order_by": "score desc",
        }
        query_id_2 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_2)
        responses = percolate_es_document(
            str(self.de.docket.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 1
        self.assertEqual(
            len(responses.main_response), expected_queries, msg="error 1"
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_2),
            True,
        )

        # Test percolate text query + different filters.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": 'cause:"401 Civil"',
            "case_name": "SUBPOENAS SERVED ON",
            "party": "Defendant Jane Roe",
            "filed_after": datetime.date(2015, 8, 16),
            "order_by": "score desc",
        }
        query_id_3 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_3)
        responses = percolate_es_document(
            str(self.de.docket.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 2
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_2),
            True,
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_3),
            True,
        )

        # Test percolate text query + case_name filter.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"405 Civil"',
            "case_name": "SUBPOENAS SERVED OFF",
            "order_by": "score desc",
        }
        query_id_4 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_4)
        responses = percolate_es_document(
            str(self.docket_3.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 1
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_4),
            True,
        )

        # Test percolate one filter.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "SUBPOENAS SERVED OFF",
            "order_by": "score desc",
        }
        query_id_5 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_5)
        responses = percolate_es_document(
            str(self.de_1.docket.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 1
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_5),
            True,
        )

        # Test percolate text query.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED ON",
            "order_by": "score desc",
        }
        query_id_6 = self.save_percolator_query(cd, RECAPPercolator)
        created_queries_ids.append(query_id_6)
        responses = percolate_es_document(
            str(self.de.docket.pk),
            RECAPPercolator._index._name,
            document_index_alias,
            app_label="search.Docket",
        )
        expected_queries = 3
        self.assertEqual(len(responses.main_response), expected_queries)
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_2),
            True,
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_3),
            True,
        )
        self.assertEqual(
            self.confirm_query_matched(responses.main_response, query_id_6),
            True,
        )

    def test_index_and_delete_recap_alerts_from_percolator(
        self, mock_prefix
    ) -> None:
        """Test a RECAP alert is removed from the RECAPPercolator index."""
        with self.captureOnCommitCallbacks(execute=True):
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.WEEKLY,
                name="Test Alert Docket Only",
                query='q="401 Civil"&type=r&order_by=score desc',
                alert_type=SEARCH_TYPES.RECAP,
            )
        self.assertTrue(
            RECAPPercolator.exists(id=docket_only_alert.pk),
            msg=f"Alert id: {docket_only_alert.pk} was not indexed.",
        )
        alert_doc = RECAPPercolator.get(id=docket_only_alert.pk)
        response_str = str(alert_doc.to_dict())
        self.assertIn("401 Civil", response_str)
        self.assertIn("'rate': 'wly'", response_str)
        # function_score breaks percolator queries. Ensure it is never indexed.
        self.assertNotIn("function_score", response_str)

        docket_only_alert_id = docket_only_alert.pk
        # Remove the alert.
        docket_only_alert.delete()
        self.assertFalse(
            RECAPPercolator.exists(id=docket_only_alert_id),
            msg=f"Alert id: {docket_only_alert_id} was not indexed.",
        )

        with self.captureOnCommitCallbacks(execute=True):
            # Index an alert with Docket filters.
            docket_only_alert_filter = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.WEEKLY,
                name="Test Alert Docket Only",
                query='q="401 Civil"&case_name="Lorem Ipsum"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        self.assertTrue(
            RECAPPercolator.exists(id=docket_only_alert_filter.pk),
            msg=f"Alert id: {docket_only_alert_filter.pk} was not indexed.",
        )

        docket_only_alert_filter_id = docket_only_alert_filter.pk
        # Remove the alert.
        docket_only_alert_filter.delete()
        self.assertFalse(
            RECAPPercolator.exists(id=docket_only_alert_filter_id),
            msg=f"Alert id: {docket_only_alert_filter_id} was not indexed.",
        )

    def test_alert_hit_not_stored_for_non_member_rt_without_webhook(
        self, mock_prefix
    ) -> None:
        """Confirm the hit is not stored in the alert_hits Redis set when a Real-Time alert belongs to a non-member user without a webhook enabled.

        For such alerts the hit is neither delivered via webhook nor scheduled
        for an email digest (non-members aren't eligible for RT email alerts),
        so recording it would only grow the Redis set unbounded.
        """
        with self.captureOnCommitCallbacks(execute=True):
            non_member = UserProfileWithParentsFactory()
            # Real-Time alert owned by a non-member user without a webhook.
            non_member_alert = AlertFactory(
                user=non_member.user,
                rate=Alert.REAL_TIME,
                name="Test RT Non-member No Webhook",
                query='q="SUBPOENAS SERVED NO HIT"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
            # Member alert with the same query, used as a control to confirm
            # the ingested docket actually matches the percolator query.
            member_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test RT Member Control",
                query='q="SUBPOENAS SERVED NO HIT"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                date_filed=datetime.date(2024, 8, 19),
                case_name="SUBPOENAS SERVED NO HIT",
                docket_number="1:21-bk-9876",
                source=Docket.RECAP,
            )

        r = get_redis_interface("CACHE")
        # Control: the member alert matched, so its hit is stored in the set.
        # This proves the ingested docket triggered the shared percolator query.
        self.assertTrue(
            has_document_alert_hit_been_triggered(
                r, member_alert.pk, "d", docket.pk
            ),
            msg="The member alert hit should be stored in the Redis set.",
        )
        # No webhook should be sent for a non-member user without a webhook.
        self.assertEqual(
            WebhookEvent.objects.filter(webhook__user=non_member.user).count(),
            0,
            msg="No webhook should be sent for a non-member without a webhook.",
        )
        # The non-member alert hit must NOT be stored in the Redis set since
        # the alert was neither delivered nor scheduled.
        self.assertFalse(
            has_document_alert_hit_been_triggered(
                r, non_member_alert.pk, "d", docket.pk
            ),
            msg="Non-member RT alert without a webhook should not be stored.",
        )
        self.assertFalse(
            has_document_alert_hit_been_triggered(
                r, non_member_alert.pk, "co", docket.pk
            ),
            msg="Non-member RT case-only hit should not be stored.",
        )

        docket.delete()

    def test_alert_hit_stored_for_non_member_rt_with_webhook(
        self, mock_prefix
    ) -> None:
        """Confirm the hit is stored in the alert_hits Redis set when a Real-Time alert belongs to a non-member user that has a webhook enabled.

        Webhooks are delivered for all users in real time regardless of
        membership, so the hit must be recorded to avoid re-sending it.
        """
        with self.captureOnCommitCallbacks(execute=True):
            # self.user_profile_no_member is a non-member with a webhook enabled.
            non_member_alert = AlertFactory(
                user=self.user_profile_no_member.user,
                rate=Alert.REAL_TIME,
                name="Test RT Non-member With Webhook",
                query='q="SUBPOENAS SERVED WEBHOOK HIT"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                date_filed=datetime.date(2024, 8, 19),
                case_name="SUBPOENAS SERVED WEBHOOK HIT",
                docket_number="1:21-bk-9877",
                source=Docket.RECAP,
            )

        # A webhook should be sent for the non-member user with a webhook.
        self.assertEqual(
            WebhookEvent.objects.filter(
                webhook__user=self.user_profile_no_member.user
            ).count(),
            1,
            msg="One webhook should be sent for the non-member with a webhook.",
        )
        # Because the webhook was delivered, the hit must be stored in the set.
        r = get_redis_interface("CACHE")
        self.assertTrue(
            has_document_alert_hit_been_triggered(
                r, non_member_alert.pk, "d", docket.pk
            ),
            msg="Non-member RT alert with a webhook should be stored.",
        )
        self.assertTrue(
            has_document_alert_hit_been_triggered(
                r, non_member_alert.pk, "co", docket.pk
            ),
            msg="Non-member RT case-only hit should be stored.",
        )

        docket.delete()

    def test_percolate_document_on_ingestion(self, mock_prefix) -> None:
        """Confirm a Docket or RECAPDocument is percolated upon ingestion."""
        docket_indexing_time = self.mock_date - datetime.timedelta(seconds=15)
        with self.captureOnCommitCallbacks(execute=True):
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 1",
                query='q="SUBPOENAS SERVED CASE"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(docket_indexing_time, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                date_filed=datetime.date(2024, 8, 19),
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-1234",
                source=Docket.RECAP,
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        txt_content = mail.outbox[0].body

        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            docket.case_name,
            0,
        )

        # Confirm that the Docket timestamp "Date Updated" is rendered in the alert
        self.assertIn(
            format(docket_indexing_time, "F jS, Y h:i a T"), html_content
        )
        self.assertIn(
            format(docket_indexing_time, "F jS, Y h:i a T"), txt_content
        )

        with self.captureOnCommitCallbacks(execute=True):
            recap_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert RECAP Only 2",
                query='q="plain text for 018036652436"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="SUBPOENAS SERVED OFF",
                    docket_number="1:21-bk-1239",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652436",
                plain_text="plain text for 018036652436 Curabitur id lorem vel "
                "orci aliquam commodo vitae a neque. Nam a nulla mi."
                " Fusce elementum felis eget luctus venenatis. Cras "
                "tincidunt a dolor ac commodo. Duis vel turpis hendrerit",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        self.assertIn(rd.description, html_content)
        self.assertIn(recap_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The RECAPDocument alert contain one nested child hit.
        self._count_alert_hits_and_child_hits(
            html_content,
            recap_only_alert.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        # Confirm that the snippet is truncated to the fragment_size defined
        # for the field when it's HL.
        snippet = self._extract_snippet_content(html_content)
        self.assertTrue(len(snippet) < len(rd.plain_text))

        txt_email = mail.outbox[1].body
        # Confirm that the document timestamp "Date Updated" is rendered in the alert
        self._assert_date_updated(self.mock_date, html_content, txt_email)

        with self.captureOnCommitCallbacks(execute=True):
            # Related DE. RD creation.
            de_entry_field_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert RECAP Only 3",
                query='q="Hearing for Leave"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de_2 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="SUBPOENAS SERVED ON",
                    docket_number="1:21-bk-12876",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="Hearing for Leave to File Amicus Curiae Lorem Served",
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=alert_de_2,
                description="Motion to File",
                document_number="1",
                is_available=True,
                page_count=5,
                pacer_doc_id="01803665477",
                plain_text="plain text for 01803665477 Curabitur id lorem vel "
                "orci aliquam commodo vitae a neque. Nam a nulla mi."
                " Fusce elementum felis eget luctus venenatis. Cras "
                "tincidunt a dolor ac commodo. Duis vel turpis hendrerit",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        html_content = self.get_html_content_from_email(mail.outbox[2])
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )
        self.assertIn(rd_2.description, html_content)
        self.assertIn(de_entry_field_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The RECAPDocument alert contain one nested child hit.
        self._count_alert_hits_and_child_hits(
            html_content,
            de_entry_field_alert.name,
            1,
            alert_de_2.docket.case_name,
            1,
        )

        # Confirm that the snippet is truncated to the fragment_size defined
        # for the field when no HL is matched.
        snippet = self._extract_snippet_content(html_content)
        self.assertTrue(len(snippet) < len(rd_2.plain_text))

        with self.captureOnCommitCallbacks(execute=True):
            # DE/RD update.
            de_entry_field_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert RECAP Only 4",
                query='q="Hearing to File Updated"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de_2.description = "Hearing to File Updated"
            alert_de_2.save()

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # No alert should be triggered on DE updates.
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )

        # Alert is triggered only after a RECAPDocument creation/update to avoid
        # percolating the same document twice.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_2.document_number = "2"
            rd_2.save()

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 4, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[3])

        self.assertIn(rd_2.description, html_content)
        self.assertIn(de_entry_field_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The RECAPDocument alert contain one nested child hit.
        self._count_alert_hits_and_child_hits(
            html_content,
            de_entry_field_alert.name,
            1,
            alert_de_2.docket.case_name,
            1,
        )

        with self.captureOnCommitCallbacks(execute=True):
            # Docket update.
            docket_update_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 5",
                query='q="SUBPOENAS SERVED LOREM"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.case_name = "SUBPOENAS SERVED LOREM"
            docket.save()

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        html_content = self.get_html_content_from_email(mail.outbox[4])
        self.assertEqual(
            len(mail.outbox), 5, msg="Outgoing emails don't match."
        )
        self.assertIn(docket_update_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_update_alert.name,
            1,
            docket.case_name,
            0,
        )

        with self.captureOnCommitCallbacks(execute=True):
            # Percolate Docket upon Bankruptcy data is added/updated.
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 6",
                query="q=(SUBPOENAS SERVED) AND chapter:7&type=r",
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            BankruptcyInformationFactory(docket=docket, chapter="7")

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        html_content = self.get_html_content_from_email(mail.outbox[5])
        self.assertEqual(
            len(mail.outbox), 6, msg="Outgoing emails don't match."
        )
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)

        with self.captureOnCommitCallbacks(execute=True):
            # Percolate Docket upon parties data is added/updated.
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 7",
                query='atty_name="John Lorem"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        firm = AttorneyOrganizationFactory(
            name="Associates LLP 2", lookup_key="firm_llp"
        )
        attorney = AttorneyFactory(
            name="John Lorem",
            organizations=[firm],
            docket=docket,
        )
        PartyTypeFactory.create(
            party=PartyFactory(
                name="Defendant Jane Roe",
                docket=docket,
                attorneys=[attorney],
            ),
            docket=docket,
        )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
        ):
            index_docket_parties_in_es.delay(docket.pk)

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 7, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[6])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)

    def test_recap_alerts_highlighting(self, mock_prefix) -> None:
        """Confirm RECAP Search alerts are properly highlighted."""
        with self.captureOnCommitCallbacks(execute=True):
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only",
                query='q="SUBPOENAS SERVED CASE"&docket_number="1:21-bk-1234"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-1234",
                source=Docket.RECAP,
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        self.assertIn(f"<strong>{docket.case_name}</strong>", html_content)
        self.assertIn(f"<strong>{docket.docket_number}</strong>", html_content)

        with self.captureOnCommitCallbacks(execute=True):
            recap_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert RECAP Only",
                query='q="plain text for 018036652000"&description="Affidavit Of Compliance"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="SUBPOENAS SERVED OFF",
                    docket_number="1:21-bk-1239",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                description="Affidavit Of Compliance",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                pacer_doc_id="018036652000",
                plain_text="plain text for 018036652000",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertIn(recap_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        self.assertIn(f"<strong>{rd.plain_text}</strong>", html_content)
        self.assertIn(
            f"<strong>{rd.docket_entry.description}</strong>", html_content
        )

    @override_settings(
        SCHEDULED_ALERT_HITS_LIMIT=3, RECAP_CHILD_HITS_PER_RESULT=5
    )
    def test_group_percolator_alerts(self, mock_prefix) -> None:
        """Test group Percolator RECAP Alerts in an email and hits."""
        with (
            time_machine.travel(self.mock_date, tick=False),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-123",
                source=Docket.RECAP,
                cause="410 Civil",
            )
            dockets_created = []
            docket_case_names = [docket.case_name]
            for i in range(3):
                docket_created = DocketFactory(
                    court=self.court,
                    case_name=f"SUBPOENAS SERVED CASE {i}",
                    docket_number=f"1:21-bk-123{i}",
                    source=Docket.RECAP,
                    cause="410 Civil",
                )
                dockets_created.append(docket_created)
                if i < 2:
                    docket_case_names.append(docket_created.case_name)

            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )

            rd_1 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 1",
                document_number="1",
                pacer_doc_id="01803665981",
                plain_text="plain text lorem",
            )
            rd_descriptions = [rd_1.description]
            rd_ids = [rd_1.pk]
            for i in range(5):
                rd = RECAPDocumentFactory(
                    docket_entry=alert_de,
                    description=f"Motion to File {i + 2}",
                    document_number=f"{i + 2}",
                    pacer_doc_id=f"018036652436{i + 2}",
                )
                if i < 4:
                    # Omit the last alert to compare. Only up to 5 should be
                    # included in the case.
                    rd_descriptions.append(rd.description)

                rd_ids.append(rd.pk)

            with self.captureOnCommitCallbacks(execute=True):
                docket_only_alert = AlertFactory(
                    user=self.user_profile.user,
                    rate=Alert.REAL_TIME,
                    name="Test Alert Docket Only",
                    query='q="410 Civil"&type=r',
                    alert_type=SEARCH_TYPES.RECAP,
                )
                docket_only_alert_no_member = AlertFactory(
                    user=self.user_profile_no_member.user,
                    rate=Alert.REAL_TIME,
                    name="Test Alert Docket Only",
                    query='q="410 Civil"&type=r',
                    alert_type=SEARCH_TYPES.RECAP,
                )
                recap_only_alert = AlertFactory(
                    user=self.user_profile.user,
                    rate=Alert.REAL_TIME,
                    name="Test Alert RECAP Only Docket Entry",
                    query=f"q=docket_entry_id:{alert_de.pk}&type=r",
                    alert_type=SEARCH_TYPES.RECAP,
                )
                cross_object_alert_with_hl = AlertFactory(
                    user=self.user_profile.user,
                    rate=Alert.REAL_TIME,
                    name="Test Alert Cross-object",
                    query=f'q="File Amicus Curiae" AND "Motion to File 1" AND '
                    f'"plain text lorem" AND "410 Civil" AND '
                    f"id:{rd_1.pk}&docket_number={docket.docket_number}"
                    f'&case_name="{docket.case_name}"&type=r',
                    alert_type=SEARCH_TYPES.RECAP,
                )

        self.assertEqual(
            len(mail.outbox), 0, msg="Outgoing emails don't match."
        )

        # Assert webhooks.
        webhook_events = WebhookEvent.objects.filter(
            webhook__user=self.user_profile.user
        ).values_list("content", flat=True)
        # 11 webhooks for user_profile should be triggered one for each
        # document ingested that matched each alert.
        self.assertEqual(
            len(webhook_events), 11, msg="Webhook events didn't match."
        )
        # 4 Webhooks for docket_only_alert without any nested recap_documents.
        self._count_percolator_webhook_hits_and_child_hits(
            webhook_events, docket_only_alert.name, 4, 0, None
        )
        # 6 Webhooks for recap_only_alert each one with 1 recap_document nested.
        self._count_percolator_webhook_hits_and_child_hits(
            webhook_events, recap_only_alert.name, 6, 6, rd_ids
        )
        # 1 Webhook for cross_object_alert_with_hl with 1 recap_document nested.
        self._count_percolator_webhook_hits_and_child_hits(
            webhook_events, cross_object_alert_with_hl.name, 1, 1, [rd_1.pk]
        )
        webhook_events_no_member_user = WebhookEvent.objects.filter(
            webhook__user=self.user_profile_no_member.user
        ).values_list("content", flat=True)
        # 5 webhooks for user_profile should be triggered one for each
        # document ingested that matched docket_only_alert_no_member
        self.assertEqual(
            len(webhook_events_no_member_user),
            4,
            msg="Webhook events didn't match.",
        )
        # 4 Webhooks for docket_only_alert without any nested recap_documents.
        self._count_percolator_webhook_hits_and_child_hits(
            webhook_events_no_member_user,
            docket_only_alert_no_member.name,
            4,
            0,
            None,
        )

        rt_mock_date_sent = self.mock_date + datetime.timedelta(
            seconds=settings.REAL_TIME_ALERTS_SENDING_RATE
        )
        with time_machine.travel(rt_mock_date_sent, tick=False):
            call_command("cl_send_rt_percolator_alerts", testing_mode=True)
            alerts_runtime_naive = datetime.datetime.now()

        # Only one email should be triggered because email alerts for
        # non-members are omitted.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        # Assert docket-only alert.
        html_content = self.get_html_content_from_email(mail.outbox[0])

        # Confirm that query overridden in the 'View Full Results' URL to
        # include a filter by timestamp.
        self._assert_timestamp_filter(
            html_content, Alert.REAL_TIME, alerts_runtime_naive
        )

        # Confirm Alert date_last_hit is updated.
        docket_only_alert.refresh_from_db()
        self.assertEqual(
            docket_only_alert.date_last_hit,
            rt_mock_date_sent,
            msg="Alert date of last hit didn't match.",
        )

        txt_email = mail.outbox[0].body
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 3)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            3,
            docket.case_name,
            0,
        )
        # Assert email text version.
        self.assertIn(docket_only_alert.name, txt_email)
        for case_name in docket_case_names:
            with self.subTest(
                alert=case_name, msg="Assert case_name in email."
            ):
                self.assertIn(case_name, txt_email)

        # Assert RECAP-only alert.
        self.assertIn(recap_only_alert.name, html_content)
        # The recap-only alert contain 2 child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            recap_only_alert.name,
            1,
            alert_de.docket.case_name,
            5,
        )
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            rd_descriptions,
        )
        # Assert the View more results button is present in the alert.
        self.assertIn("View Additional Results for this Case", html_content)
        self.assertEqual(
            html_content.count("View Additional Results for this Case"), 1
        )

        # Assert email text version.
        self.assertIn(recap_only_alert.name, txt_email)
        self.assertIn("View Additional Results for this Case", txt_email)
        for rd_description in rd_descriptions:
            with self.subTest(
                alert=rd_description,
                msg="Assert RECAPDocument description in email.",
            ):
                self.assertIn(rd_description, txt_email)

        # Assert Cross-object alert.
        # The cross-object alert only contain 1 child hit.
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_with_hl.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            cross_object_alert_with_hl.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        self._assert_child_hits_content(
            html_content,
            cross_object_alert_with_hl.name,
            alert_de.docket.case_name,
            [rd_1.description],
        )

        # Assert email text version.
        self.assertIn(cross_object_alert_with_hl.name, txt_email)

        # Assert HL in the cross_object_alert_with_hl
        self.assertIn(f"<strong>{docket.case_name}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{docket.case_name}</strong>"), 1
        )
        self.assertIn(f"<strong>{docket.docket_number}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{docket.docket_number}</strong>"), 1
        )
        self.assertIn(f"<strong>{rd_1.plain_text}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{rd_1.plain_text}</strong>"), 1
        )
        self.assertIn(f"<strong>{rd_1.description}</strong>", html_content)
        self.assertEqual(
            html_content.count(f"<strong>{rd_1.description}</strong>"), 1
        )
        self.assertIn("<strong>File Amicus Curiae</strong>", html_content)
        self.assertEqual(
            html_content.count("<strong>File Amicus Curiae</strong>"), 1
        )

        # Assert HL content in webhooks.
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "caseName",
            f"<strong>{docket.case_name}</strong>",
            child_field=False,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "docketNumber",
            f"<strong>{docket.docket_number}</strong>",
            child_field=False,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "snippet",
            f"<strong>{rd_1.plain_text}</strong>",
            child_field=True,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "short_description",
            f"<strong>{rd_1.description}</strong>",
            child_field=True,
        )
        self._assert_webhook_hit_hl(
            webhook_events,
            cross_object_alert_with_hl.name,
            "description",
            "<strong>File Amicus Curiae</strong>",
            child_field=True,
        )

        for docket in dockets_created:
            docket.delete()

    def test_filter_out_alerts_to_send_by_query_and_hits(
        self, mock_prefix
    ) -> None:
        """Test RECAP alerts can be properly filtered out according to their query and hits matched conditions.

        - Docket-only Alerts should be triggered only upon a Docket ingestion.
          committing RECAPDocument ingestion that can match the alert.
        - The Docket or RD shouldn’t have triggered the alert previously.
        - RECAP-only Alerts should only include RDs that have not triggered the
          same alert previously.
        """
        scheduled_hits = ScheduledAlertHit.objects.all()
        self.assertEqual(len(scheduled_hits), 0)

        with self.captureOnCommitCallbacks(execute=True):
            # The following test should match the Docket-only query on docket
            # ingestion
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only Not Triggered",
                query='q="405 Civil"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:21-bk-1234",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="'U.S. Government Defendant",
                jury_demand="1,000,000",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )

        # Assert docket-only alert.
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            docket.case_name,
            0,
        )

        with self.captureOnCommitCallbacks(execute=True):
            # Test "AND" and "OR" cross object alert queries.
            cross_object_alert_d_and_rd_field = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Cross-object query AND",
                query='q="405 Civil" AND pacer_doc_id:018036652436&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
            cross_object_alert_d_or_rd_field = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Cross-object query OR",
                query='q="018036652436" OR cause:405&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        # RD ingestion.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652436",
                plain_text="plain text for 018036652436",
            )

        # The RD ingestion's shouldn't match the docket-only alert.
        # It should only match the cross_object_alert_d_and_rd_field and
        # cross_object_alert_d_or_rd_field alerts.
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        html_content = self.get_html_content_from_email(mail.outbox[1])
        self._confirm_number_of_alerts(html_content, 2)
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_d_and_rd_field.name,
            1,
            docket.case_name,
            1,
        )
        self._count_alert_hits_and_child_hits(
            html_content,
            cross_object_alert_d_or_rd_field.name,
            1,
            docket.case_name,
            1,
        )

        # Call cl_send_rt_percolator_alerts again. No alerts should be sent this time.
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        scheduled_hits = ScheduledAlertHit.objects.filter(
            hit_status=SCHEDULED_ALERT_HIT_STATUS.SENT
        )
        self.assertEqual(len(scheduled_hits), 3)
        docket.delete()

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=3)
    def test_retrieve_all_the_matched_alerts_in_batches(self, mock_prefix):
        """Confirm that we can retrieve all the matched alerts by the percolator if the number of alerts matched exceeds the initial query ELASTICSEARCH_PAGINATION_BATCH_SIZE. Also assert that no RT alerts are scheduled to be sent according to its rate."""
        alerts_created_user_1 = []
        alerts_created_user_2 = []
        for i in range(6):
            with self.captureOnCommitCallbacks(execute=True):
                docket_only_alert = AlertFactory(
                    user=self.user_profile.user,
                    rate=Alert.WEEKLY,
                    name=f"Test Alert Docket Only {i}",
                    query='q="405 Civil"&type=r',
                    alert_type=SEARCH_TYPES.RECAP,
                )
                alerts_created_user_1.append(docket_only_alert)
                docket_only_alert_2 = AlertFactory(
                    user=self.user_profile_no_member.user,
                    rate=Alert.WEEKLY,
                    name=f"Test Alert Docket Only {i}",
                    query='q="405 Civil"&type=r',
                    alert_type=SEARCH_TYPES.RECAP,
                )
                alerts_created_user_2.append(docket_only_alert_2)

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:21-bk-1234",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="'U.S. Government Defendant",
                jury_demand="1,000,000",
            )

        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        # 12 webhook events should be triggered, 6 for user_profile
        # 6 for user_profile_no_member since it does have a webhook enabled
        self.assertEqual(
            len(webhook_events), 12, msg="Webhook events didn't match."
        )

        # Send scheduled Weekly alerts and check assertions.
        call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)

        # 2 emails should be sent for user_profile_no_member and user_profile
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )

        # Assert 6 alerts are contained in the email for user_profile
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self._confirm_number_of_alerts(html_content, 6)
        for alert in alerts_created_user_1:
            with self.subTest(alert=alert, msg="Assert alert in email."):
                self.assertIn(alert.name, html_content)

        # Assert 6 alerts are contained in the email for user_profile_no_member
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self._confirm_number_of_alerts(html_content, 6)
        for alert in alerts_created_user_2:
            with self.subTest(alert=alert, msg="Assert alert in email."):
                self.assertIn(alert.name, html_content)

        docket.delete()

    def test_count_percolator_requests_on_related_documents(
        self, mock_prefix
    ) -> None:
        """Confirm a percolator request is performed only once when adding or updating related documents like BankruptcyInformation or Parties."""
        with self.captureOnCommitCallbacks(execute=True):
            AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 7",
                query="q=(SUBPOENAS SERVED) AND chapter:7&type=r",
                alert_type=SEARCH_TYPES.RECAP,
            )
            AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 8",
                query="q=(SUBPOENAS SERVED) AND chapter:8&type=r",
                alert_type=SEARCH_TYPES.RECAP,
            )
            AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 9",
                query='q="American vs Lorem"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )

        # Confirm that only one percolation request is performed upon a Docket
        # creation and a subsequent BankruptcyData merge.
        with (
            mock.patch(
                "cl.alerts.tasks.has_document_alert_hit_been_triggered",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        has_document_alert_hit_been_triggered, *args, **kwargs
                    )
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = Docket(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                docket_number="1:21-bk-1234",
                docket_number_raw="1:21-bk-1234",
                source=Docket.RECAP,
                pacer_case_id="999555",
            )
            docket_data = cast(
                "dict[str, Any]",
                DocketWithBankruptcyDataFactory(
                    court_id=docket.court_id,
                    case_name=docket.case_name,
                    chapter=7,
                ),
            )
            set_skip_percolation_if_bankruptcy_data(docket_data, docket)
            docket.save()
            add_bankruptcy_data_to_docket(docket, docket_data)

        self.reset_and_assert_percolator_count(expected=1)
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        # Restore skip_percolator_request flag.
        docket.skip_percolator_request = False

        # Confirm that only one percolation request is performed upon a Docket
        # Update and a subsequent BankruptcyData merge.
        with (
            mock.patch(
                "cl.alerts.tasks.has_document_alert_hit_been_triggered",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        has_document_alert_hit_been_triggered, *args, **kwargs
                    )
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.docket_number = "1:21-bk-1235"
            docket_data = cast(
                "dict[str, Any]",
                DocketWithBankruptcyDataFactory(
                    court_id=docket.court_id,
                    case_name=docket.case_name,
                    chapter=8,
                ),
            )
            set_skip_percolation_if_bankruptcy_data(docket_data, docket)
            docket.save()
            add_bankruptcy_data_to_docket(docket, docket_data)

        self.reset_and_assert_percolator_count(expected=1)
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        # Restore skip_percolator_request flag.
        docket.skip_percolator_request = False

        # Confirm that a regular Docket update with no subsequent BankruptcyData
        # merge triggers the percolation request.
        with (
            mock.patch(
                "cl.alerts.tasks.has_document_alert_hit_been_triggered",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        has_document_alert_hit_been_triggered, *args, **kwargs
                    )
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.case_name = "American vs Lorem"
            docket_data = {"docket_number": "1:21-bk-1238"}
            set_skip_percolation_if_bankruptcy_data(docket_data, docket)
            docket.save()
            add_bankruptcy_data_to_docket(docket, docket_data)

        self.reset_and_assert_percolator_count(expected=1)
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 3, msg="Outgoing emails don't match."
        )
        # Restore skip_percolator_request flag.
        docket.skip_percolator_request = False

        # Confirm that only one percolation request is performed upon a Docket
        # Update and a subsequent parties merge.
        with self.captureOnCommitCallbacks(execute=True):
            AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Docket Only 10",
                query='atty_name="John Lorem"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
        data = {
            "parties": [
                {
                    "attorneys": [
                        {
                            "contact": "Lane Powell",
                            "name": "John Lorem",
                            "roles": [],
                        }
                    ],
                    "date_terminated": None,
                    "extra_info": "",
                    "name": "Insurance Company",
                    "type": "Plaintiff",
                },
            ]
        }
        with (
            mock.patch(
                "cl.alerts.tasks.has_document_alert_hit_been_triggered",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        has_document_alert_hit_been_triggered, *args, **kwargs
                    )
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.refresh_from_db()
            docket.case_name = "Lorem Parties"
            set_skip_percolation_if_parties_data(data["parties"], docket)
            docket.save()
        # No percolation on docket update.
        self.reset_and_assert_percolator_count(expected=0)

        with mock.patch(
            "cl.alerts.tasks.has_document_alert_hit_been_triggered",
            side_effect=lambda *args, **kwargs: self.count_percolator_calls(
                has_document_alert_hit_been_triggered, *args, **kwargs
            ),
        ):
            add_parties_and_attorneys(docket, data["parties"])
            index_docket_parties_in_es.delay(docket.pk)

        # Percolation is performed upon the merging of parties.
        self.reset_and_assert_percolator_count(expected=1)
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 4, msg="Outgoing emails don't match."
        )

    @override_settings(MAX_ATTORNEYS_TO_PERCOLATE=1)
    def test_skip_parties_percolation_when_attorneys_exceed_limit(
        self, mock_prefix
    ) -> None:
        """Confirm that when the number of attorneys exceeds MAX_ATTORNEYS_TO_PERCOLATE, percolation is skipped on docket save and index_docket_parties_in_es is not called, so no percolation happens at all."""
        with self.captureOnCommitCallbacks(execute=True):
            AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Attorney Limit",
                query='atty_name="John Limit Attorney"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )

        # Percolation should be skipped on docket save.
        with (
            mock.patch(
                "cl.alerts.tasks.has_document_alert_hit_been_triggered",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        has_document_alert_hit_been_triggered, *args, **kwargs
                    )
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = Docket(
                court=self.court,
                case_name="Attorney Limit Case",
                docket_number="1:21-bk-9999",
                docket_number_raw="1:21-bk-9999",
                source=Docket.RECAP,
                pacer_case_id="999888",
            )
            percolate_parties = set_skip_percolation_if_parties_data(
                self.parties_two_attorneys, docket
            )
            docket.save()
            add_parties_and_attorneys(docket, self.parties_two_attorneys)

        # Confirm the attorney count from the dict matches the DB count.
        dict_attorney_count = sum(
            len(p.get("attorneys", [])) for p in self.parties_two_attorneys
        )
        db_attorney_count = (
            Attorney.objects.filter(roles__docket=docket).distinct().count()
        )
        self.assertEqual(dict_attorney_count, db_attorney_count)

        # No alert matched via percolation.
        self.reset_and_assert_percolator_count(expected=0)
        # set_skip_percolation_if_parties_data should return False.
        self.assertFalse(percolate_parties)
        # skip_percolator_request should not exist.
        self.assertFalse(getattr(docket, "skip_percolator_request", False))

        # When attorneys are within the limit, percolation should be skipped
        # on docket save and happen after merging parties.
        with (
            mock.patch(
                "cl.alerts.tasks.has_document_alert_hit_been_triggered",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        has_document_alert_hit_been_triggered, *args, **kwargs
                    )
                ),
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.refresh_from_db()
            docket.case_name = "Attorney Limit Updated"
            percolate_parties = set_skip_percolation_if_parties_data(
                self.parties_one_attorney, docket
            )
            docket.save()

        # No percolation on docket save since skip was set.
        self.reset_and_assert_percolator_count(expected=0)
        # skip_percolator_request should be True.
        self.assertTrue(docket.skip_percolator_request)
        # set_skip_percolation_if_parties_data should return True.
        self.assertTrue(percolate_parties)

        with mock.patch(
            "cl.alerts.tasks.has_document_alert_hit_been_triggered",
            side_effect=lambda *args, **kwargs: self.count_percolator_calls(
                has_document_alert_hit_been_triggered, *args, **kwargs
            ),
        ):
            add_parties_and_attorneys(docket, self.parties_one_attorney)
            index_docket_parties_in_es.delay(docket.pk)

        # Percolation is performed upon the merging of parties.
        self.reset_and_assert_percolator_count(expected=1)

        docket.delete()

    def test_recap_document_parties_percolation_based_on_attorney_limit(
        self, mock_prefix
    ) -> None:
        """Confirm that parties data is included or excluded from percolation based on the attorney count relative to MAX_ATTORNEYS_TO_PERCOLATE for RECAPDocuments."""
        docket = DocketFactory(
            court=self.court,
            case_name="Party Limit Docket Case",
            date_filed=datetime.date(2025, 8, 16),
            docket_number="1:21-bk-7888",
            source=Docket.RECAP,
        )

        with self.captureOnCommitCallbacks(execute=True):
            party_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Cross Party Limit",
                query='party_name="Janet Dolor"&q=MOTION Sed que ipsa&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
            non_party_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Non-Party RD Limit",
                query="q=MOTION Sed que ipsa&type=r",
                alert_type=SEARCH_TYPES.RECAP,
            )

        # Under limit: parties are percolated, both alerts should match.
        with (
            self.subTest("Under limit - parties percolated"),
            override_settings(MAX_ATTORNEYS_TO_PERCOLATE=10),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=2,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION Sed que ipsa quae ab illo inventore",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File Party Limit Test",
                document_number="2",
                pacer_doc_id="01803665243326",
            )
            add_parties_and_attorneys(docket, self.parties_one_attorney)

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # Both alerts should match since parties are within the limit.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(party_alert.name, html_content)
        self.assertIn(non_party_alert.name, html_content)

        mail.outbox.clear()
        rd.delete()
        alert_de.delete()

        # Over limit: parties excluded, only non-party alert matches.
        with (
            self.subTest("Over limit - parties excluded"),
            override_settings(MAX_ATTORNEYS_TO_PERCOLATE=1),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(self.mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=3,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION Sed que ipsa quae ab illo inventore",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File Party Limit Test",
                document_number="3",
                pacer_doc_id="01803665243327",
            )
            add_parties_and_attorneys(docket, self.parties_two_attorneys)

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # The party-based alert should not match since parties data is
        # excluded from percolation due to attorney count exceeding the
        # limit. The non-party alert should still match.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(non_party_alert.name, html_content)
        self.assertNotIn(party_alert.name, html_content)

        rd.delete()
        alert_de.delete()
        docket.delete()

    def test_docket_parties_percolation_based_on_attorney_limit(
        self, mock_prefix
    ) -> None:
        """Confirm that parties data is included or excluded from percolation based on the attorney count relative to MAX_ATTORNEYS_TO_PERCOLATE for Dockets."""
        with self.captureOnCommitCallbacks(execute=True):
            party_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Docket Party Limit",
                query='atty_name="John Limit Attorney"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )
            non_party_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Non-Party Docket Limit",
                query='case_name="Attorney Limit Docket Case"&type=r',
                alert_type=SEARCH_TYPES.RECAP,
            )

        # Under the limit: parties are percolated, both alerts should match.
        with (
            self.subTest("Under limit - parties percolated"),
            override_settings(MAX_ATTORNEYS_TO_PERCOLATE=10),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = Docket(
                court=self.court,
                case_name="Attorney Limit Docket Case",
                docket_number="1:21-bk-8888",
                docket_number_raw="1:21-bk-8888",
                source=Docket.RECAP,
                date_filed=datetime.date(2025, 8, 16),
                pacer_case_id="324242",
            )
            percolate_parties = set_skip_percolation_if_parties_data(
                self.parties_one_attorney, docket
            )
            docket.save()

        with (
            self.subTest("Under limit - parties percolated"),
            override_settings(MAX_ATTORNEYS_TO_PERCOLATE=10),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.refresh_from_db()
            add_parties_and_attorneys(docket, self.parties_one_attorney)
            index_docket_parties_in_es.delay(
                docket.pk, percolate_parties=percolate_parties
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # Both alerts should match since parties are within the limit.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(party_alert.name, html_content)
        self.assertIn(non_party_alert.name, html_content)

        # Cleanup for next test.
        mail.outbox.clear()
        self._clean_alert_hits()

        # Over the limit: parties excluded, only non-party alert matches.
        with (
            self.subTest("Over limit - parties excluded"),
            override_settings(MAX_ATTORNEYS_TO_PERCOLATE=1),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.skip_percolator_request = False  # Restart status
            docket.case_name = "Attorney Limit Docket Case 2"
            percolate_parties = set_skip_percolation_if_parties_data(
                self.parties_two_attorneys, docket
            )

            docket.save()
            add_parties_and_attorneys(docket, self.parties_two_attorneys)
            index_docket_parties_in_es.delay(
                docket.pk, percolate_parties=percolate_parties
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # The party-based alert should not match since parties data is
        # excluded from percolation due to attorney count exceeding the
        # limit. The non-party alert should still match.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(non_party_alert.name, html_content)
        self.assertNotIn(party_alert.name, html_content)

        docket.delete()

    def test_case_only_alerts(self, mock_prefix) -> None:
        """Confirm that case-only alerts are properly sent and that they are triggered only once per case. This means that if a Docket or a RECAPDocument belonging to the case triggers the alert, subsequent changes to the Docket or the ingestion of another matching RECAPDocument for the same case will not trigger the alert again."""
        # Test: Case-only alert Docket Only query
        with self.captureOnCommitCallbacks(execute=True):
            docket_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.WEEKLY,
                name="Test Case Only Alert Docket Only query",
                query='q="405 Civil"&type=r',
                alert_type=SEARCH_TYPES.DOCKETS,
            )

        self.assertTrue(RECAPPercolator.exists(id=docket_only_alert.pk))
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:23-bk-1256",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="U.S. Government Defendant",
                jury_demand="1,000,000",
                date_filed=datetime.date(2024, 8, 19),
            )

        # Send scheduled Weekly alerts.
        call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)

        # The docket-only alert query should be triggered.
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match...."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self.assertIn(docket_only_alert.name, html_content)
        self._confirm_number_of_alerts(html_content, 1)
        # The docket-only alert doesn't contain any nested child hits.
        self._count_alert_hits_and_child_hits(
            html_content,
            docket_only_alert.name,
            1,
            docket.case_name,
            0,
        )

        # Update the docket the case-only alert should not
        # be triggered again.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket.docket_number = "1:23-bk-1240"
            docket.save()

        # No new alerts should be triggered for the case only alert.
        call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)
        self.assertEqual(
            len(mail.outbox),
            1,
            msg="No new alert should be triggered for this case-only alert.",
        )

        # Confirm that a different Docket can still trigger the case-only alert.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket_2 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED CASE 2",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                docket_number="1:23-bk-1250",
                nature_of_suit="440",
                source=Docket.RECAP,
                cause="405 Civil",
                jurisdiction_type="U.S. Government Defendant",
                jury_demand="1,000",
            )

        call_command("cl_send_scheduled_alerts", rate=Alert.WEEKLY)
        self.assertEqual(
            len(mail.outbox), 2, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[1])
        self.assertIn(docket_only_alert.name, html_content)
        self.assertIn(docket_2.case_name, html_content)

        # Test: Case-only alert RECAP only query.
        with self.captureOnCommitCallbacks(execute=True):
            recap_only_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Case Only Alert RECAP Only",
                query='q="plain text for 018036652436"&type=r',
                alert_type=SEARCH_TYPES.DOCKETS,
            )

        # Ingest RECAPDocuments for additional test cases.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            alert_de = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2024, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            rd = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File",
                document_number="1",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652436",
                plain_text="plain text for 018036652436",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # The recap_only alert should be triggered by rd.
        self.assertEqual(
            len(mail.outbox), 3, msg="3 Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[2])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            recap_only_alert.name,
            alert_de.docket.case_name,
            [rd.description],
        )

        # Ingest a new document that potentially could trigger the recap_only
        # alert again.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Hearing",
                document_number="3",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652438",
                plain_text="plain text for 018036652436",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # No new alert should be triggered again, since rd_3 belongs to the
        # same case for which the alert has already been triggered.
        self.assertEqual(
            len(mail.outbox),
            3,
            msg="No new alert should be triggered for this case-only alert.",
        )

        # Test: Case-only alert Cross-object query.
        with self.captureOnCommitCallbacks(execute=True):
            cross_object_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Case Only Alert Cross-object query",
                query=f'q="Motion to File"&docket_number={docket.docket_number}&type=r',
                alert_type=SEARCH_TYPES.DOCKETS,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_2 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 2",
                document_number="2",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652437",
                plain_text="plain text for 018036652437",
            )
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # A new alert should be triggered containing two RDs, rd and rd_2
        self.assertEqual(
            len(mail.outbox), 4, msg="Outgoing emails don't match."
        )

        html_content = self.get_html_content_from_email(mail.outbox[3])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            cross_object_alert.name,
            alert_de.docket.case_name,
            [rd_2.description],
        )

        webhook_events = WebhookEvent.objects.all().values_list(
            "content", flat=True
        )
        # Assert webhook event child hits.
        self._count_webhook_hits_and_child_hits(
            list(webhook_events),
            cross_object_alert.name,
            1,
            alert_de.docket.case_name,
            1,
        )
        # Assert email text version:
        txt_email = mail.outbox[3].body
        self.assertIn(cross_object_alert.name, txt_email)
        self.assertIn(rd.description, txt_email)

        # Ingest a new document that can trigger the case only alert.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Motion to File 3",
                document_number="4",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652439",
                plain_text="plain text for 018036652439",
            )

        # No new alerts should be triggered for the case only alert.
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox),
            4,
            msg="No new alert should be triggered for this case-only alert.",
        )

        # Test: Case-only alert Docket OR RECAPDocument query.
        with self.captureOnCommitCallbacks(execute=True):
            docket_or_rd_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Case Only Alert Docket OR RECAPDocument query",
                query=f"q=short_description:Hearing OR docketNumber:{docket.docket_number}&type=r",
                alert_type=SEARCH_TYPES.DOCKETS,
            )

        # Ingest a new document that can trigger the docket_or_rd_alert
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_3 = RECAPDocumentFactory(
                docket_entry=alert_de,
                description="Hearing",
                document_number="5",
                is_available=True,
                page_count=5,
                pacer_doc_id="018036652439",
                plain_text="plain text for 018036652439",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # A new alert should be triggered containing rd_3
        self.assertEqual(
            len(mail.outbox), 5, msg="Error outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[4])
        self._confirm_number_of_alerts(html_content, 1)
        self._assert_child_hits_content(
            html_content,
            docket_or_rd_alert.name,
            alert_de.docket.case_name,
            [rd_3.description],
        )

        # Change a document that potentially could trigger the docket_or_rd_alert
        # alert again.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd_2.description = "Hearing"
            rd_2.save()

        # No new alerts should be triggered, since rd_2 belongs to the same
        # case from which the alert has already been triggered.
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox),
            5,
            msg="No new alert should be triggered for this case-only alert.",
        )

        docket_only_alert.delete()
        docket.delete()
        docket_2.delete()

    def test_percolate_rd_upon_cites_fields_update(self, mock_prefix) -> None:
        """Test RECAPDocument percolation to match queries that involve the cites field."""
        rd_indexing_time = self.mock_date - datetime.timedelta(seconds=15)
        with self.captureOnCommitCallbacks(execute=True):
            opinion = OpinionFactory(
                cluster=OpinionClusterFactory(docket=self.de.docket)
            )
            rd_cites_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Opinion cites",
                query=f"q=cites:{opinion.pk}&type=r",
                alert_type=SEARCH_TYPES.RECAP,
            )
            rd = RECAPDocumentFactory(
                docket_entry=self.de,
                description="Motion to File",
                document_number="5",
                pacer_doc_id=3243434,
                is_available=True,
            )
            CitationWithParentsFactory.create(
                volume="948",
                reporter="F.3d",
                page="593",
                cluster=opinion.cluster,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            mock.patch(
                "cl.alerts.tasks.prepare_percolator_content",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        prepare_percolator_content, *args, **kwargs
                    )
                ),
            ),
            time_machine.travel(rd_indexing_time, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd.plain_text = (
                "In Fisher v. SD Protection Inc., 948 F.3d 593 (2d Cir. 2020)"
            )
            rd.ocr_status = RECAPDocument.OCR_COMPLETE
            rd.save(
                update_fields=["ocr_status", "plain_text"],
            )

        # A single percolator call upon plain_text extraction and citation matching.
        self.reset_and_assert_percolator_count(expected=1)

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        txt_content = mail.outbox[0].body

        self.assertIn(rd_cites_alert.name, html_content)
        self.assertIn(rd_cites_alert.name, txt_content)
        self._confirm_number_of_alerts(html_content, 1)
        self._count_alert_hits_and_child_hits(
            html_content,
            rd_cites_alert.name,
            1,
            self.rd.docket_entry.docket.case_name,
            1,
        )

    def test_percolates_rd_upon_plain_text_extraction_if_no_citations(
        self, mock_prefix
    ) -> None:
        """The RECAPDocument percolation upon the plain_text extraction is delayed in order to avoid two percolation requests if the plain_text contains citations. But in case no citations are found the document should still be percolated to match other types of alerts with no citations."""
        rd_indexing_time = self.mock_date - datetime.timedelta(seconds=15)
        with self.captureOnCommitCallbacks(execute=True):
            rd_no_cites = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert Opinion cites",
                query="q=Plain text extracted&type=r",
                alert_type=SEARCH_TYPES.RECAP,
            )
            rd = RECAPDocumentFactory(
                docket_entry=self.de,
                description="Motion to File",
                document_number="6",
                pacer_doc_id=3243478,
                is_available=True,
            )

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            mock.patch(
                "cl.alerts.tasks.prepare_percolator_content",
                side_effect=lambda *args, **kwargs: (
                    self.count_percolator_calls(
                        prepare_percolator_content, *args, **kwargs
                    )
                ),
            ),
            time_machine.travel(rd_indexing_time, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rd.plain_text = "Plain text extracted no citations."
            rd.ocr_status = RECAPDocument.OCR_COMPLETE
            rd.save(
                update_fields=["ocr_status", "plain_text"],
            )

        # A single percolator call upon plain_text extraction and citation matching.
        self.reset_and_assert_percolator_count(expected=1)

        # The plain_text alert should be triggered.
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 1, msg="Outgoing emails don't match."
        )
        html_content = self.get_html_content_from_email(mail.outbox[0])
        txt_content = mail.outbox[0].body

        self.assertIn(rd_no_cites.name, html_content)
        self.assertIn(rd_no_cites.name, txt_content)
        self._confirm_number_of_alerts(html_content, 1)
        self._count_alert_hits_and_child_hits(
            html_content,
            rd_no_cites.name,
            1,
            self.rd.docket_entry.docket.case_name,
            1,
        )
