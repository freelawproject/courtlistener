import re
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest import mock
from uuid import UUID

import pytz
import time_machine
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import send_mail
from django.core.management import call_command
from django.test import AsyncClient, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import now
from lxml import html
from selenium.webdriver.common.by import By
from timeout_decorator import timeout_decorator
from waffle.testutils import override_switch
lazy from django.core.mail import EmailMultiAlternatives
lazy from lxml.html import HtmlElement

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

from cl.alerts.docket_alert_sources import (
    FLORIDA_ALERT_SOURCE,
    RECAP_ALERT_SOURCE,
    SCOTUS_ALERT_SOURCE,
    TEXAS_ALERT_SOURCE,
)
from cl.alerts.factories import (
    AlertFactory,
    DocketAlertFactory,
    DocketAlertWithParentsFactory,
)
from cl.alerts.forms import CreateAlertForm
from cl.alerts.management.commands.cl_send_scheduled_alerts import (
    DAYS_TO_DELETE,
)
from cl.alerts.management.commands.handle_old_docket_alerts import (
    build_user_report,
)
from cl.alerts.models import (
    SCHEDULED_ALERT_HIT_STATUS,
    SEARCH_TYPES,
    Alert,
    DocketAlert,
    ScheduledAlertHit,
)
from cl.alerts.tasks import (
    get_docket_notes_and_tags_by_user,
    send_alert_and_webhook,
)
from cl.alerts.utils import (
    InvalidDateError,
    add_document_hit_to_alert_set,
    build_alert_email_subject,
    fetch_all_search_alerts_results,
    has_document_alert_hit_been_triggered,
    is_match_all_query,
    percolate_es_document,
)
from cl.api.factories import APIThrottleFactory, WebhookFactory
from cl.api.models import (
    WEBHOOK_EVENT_STATUS,
    ThrottleType,
    Webhook,
    WebhookEvent,
    WebhookEventType,
    WebhookVersions,
)
from cl.api.utils import get_webhook_deprecation_date
from cl.audio.factories import AudioWithParentsFactory
from cl.audio.models import Audio
from cl.donate.models import (
    MembershipPaymentStatus,
    NeonMembership,
    NeonMembershipLevel,
)
from cl.donate.utils import LEGACY_MEMBERSHIP_HELP_URL
from cl.favorites.factories import NoteFactory, PrayerFactory, UserTagFactory
from cl.favorites.models import Prayer
from cl.lib.decorators import clear_tiered_cache
from cl.lib.redis_utils import get_redis_interface
from cl.lib.test_helpers import SimpleUserDataMixin
from cl.people_db.factories import PersonFactory
from cl.people_db.models import Party
from cl.search.api_serializers import FloridaDocketEntrySerializer
from cl.search.constants import ACIS_COURT_IDS
from cl.search.documents import (
    AudioDocument,
    AudioPercolator,
)
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionWithParentsFactory,
    RECAPDocumentFactory,
    SCOTUSDocketEntryFactory,
    SCOTUSDocumentFactory,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    Docket,
    DocketEntry,
    RECAPDocument,
)
from cl.search.state.florida.factories import (
    FloridaDocketEntryFactory,
    FloridaDocumentFactory,
)
from cl.search.state.florida.models import (
    FloridaDocketEntry,
    FloridaDocument,
)
from cl.search.state.texas.factories import (
    TexasDocketEntryFactory,
    TexasDocumentFactory,
)
from cl.search.types import PercolatorResponses
from cl.tests.base import SELENIUM_TIMEOUT, BaseSeleniumTest
from cl.tests.cases import (
    APITestCase,
    ESIndexTestCase,
    MockTallyStatMixin,
    SearchAlertsAssertions,
    SimpleTestCase,
    TestCase,
)
from cl.tests.utils import MockResponse, make_client
from cl.users.factories import UserFactory, UserProfileWithParentsFactory
from cl.users.models import EmailSent


class AlertTest(SimpleUserDataMixin, ESIndexTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user_no_member = UserProfileWithParentsFactory()
        cls.user_no_member.user.password = make_password("password")
        cls.user_no_member.user.save()

        cls.user_member = UserProfileWithParentsFactory()
        cls.user_member.user.password = make_password("password")
        cls.user_member.user.save()

        cls.membership_termination_date = now() + timedelta(days=1)
        NeonMembership.objects.create(
            level=NeonMembershipLevel.LEGACY,
            user=cls.user_member.user,
            termination_date=cls.membership_termination_date,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )

        cls.user_member_tier_1 = UserProfileWithParentsFactory()
        cls.user_member_tier_1.user.password = make_password("password")
        cls.user_member_tier_1.user.save()
        NeonMembership.objects.create(
            level=NeonMembershipLevel.TIER_1,
            neon_id="12345",
            user=cls.user_member_tier_1.user,
            termination_date=cls.membership_termination_date,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )

    def assert_form_validation_error(self, expected: str, html_content: str):
        html_doc = html.fromstring(html_content)
        validation_error = cast(
            "list[HtmlElement]",
            html_doc.xpath('//p[contains(@class, "help-block")]'),
        )
        assert validation_error, "No validation error found"

        error_text = validation_error[0].text_content().strip()
        self.assertIn(
            expected,
            error_text,
            f"Expected {expected!r} not found in validation error:\n{error_text}",
        )

    def setUp(self) -> None:
        # Set up some handy variables
        self.alert_params = {
            "query": "q=asdf",
            "name": "dummy alert",
            "rate": "dly",
            "alert_type": SEARCH_TYPES.OPINION,
        }
        self.alert = Alert.objects.create(user_id=1001, **self.alert_params)

    def tearDown(self) -> None:
        Alert.objects.all().delete()

    async def test_create_alert(self) -> None:
        """Can we create an alert by sending a post?"""
        user = await User.objects.aget(username="pandora")
        alert_user = Alert.objects.filter(user=user)
        self.assertEqual(await alert_user.acount(), 0)
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        r = await self.async_client.post(
            reverse("show_results"), self.alert_params, follow=True
        )

        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", r.content.decode())
        self.assertEqual(await alert_user.acount(), 1)
        alert_created = await alert_user.afirst()
        if alert_created:
            self.assertEqual(alert_created.alert_type, SEARCH_TYPES.OPINION)
        await self.async_client.alogout()

    async def test_non_recap_rt_alert_succeeds_for_member(self) -> None:
        """Confirm that RT alert creation for non-RECAP alerts succeeds for members."""
        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_member.user.username, password="password"
            )
        )
        rt_alert_params = self.alert_params.copy()
        rt_alert_params["rate"] = Alert.REAL_TIME
        r = await self.async_client.post(
            reverse("show_results"), rt_alert_params, follow=True
        )
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", r.content.decode())

        alert_user = Alert.objects.filter(user=self.user_member.user)
        self.assertEqual(await alert_user.acount(), 1)
        alert_created = await alert_user.afirst()
        if alert_created:
            self.assertEqual(alert_created.alert_type, SEARCH_TYPES.OPINION)
            self.assertEqual(alert_created.rate, Alert.REAL_TIME)
        await self.async_client.alogout()

    async def test_non_recap_rt_alert_succeeds_with_unlimited_flag(
        self,
    ) -> None:
        """Allows non recap real-time alert creation for non-member with unlimited flag."""
        # Grant the user the ability to create unlimited alerts
        self.user_no_member.unlimited_docket_alerts = True
        await self.user_no_member.asave()

        # Login as the non-member user with the unlimited flag
        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_no_member.user.username, password="password"
            )
        )

        # Prepare the real-time alert parameters
        rt_alert_params = self.alert_params.copy()
        rt_alert_params["rate"] = Alert.REAL_TIME

        # Attempt to create the alert
        r = await self.async_client.post(
            reverse("show_results"), rt_alert_params, follow=True
        )
        self.assertEqual(r.redirect_chain[0][1], 302)

        # Confirm success message is present in response
        self.assertIn("successfully", r.content.decode())

        alert_user = Alert.objects.filter(user=self.user_no_member.user)
        self.assertEqual(await alert_user.acount(), 1)
        alert_created = await alert_user.afirst()
        if alert_created:
            self.assertEqual(alert_created.alert_type, SEARCH_TYPES.OPINION)
            self.assertEqual(alert_created.rate, Alert.REAL_TIME)
        await self.async_client.alogout()

    async def test_fail_non_recap_rt_alert_for_no_member(self) -> None:
        """Confirm that RT alert creation for non-RECAP alerts displays the regular limitation message for non-members."""
        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_no_member.user.username, password="password"
            )
        )
        rt_alert_params = self.alert_params.copy()
        rt_alert_params["rate"] = Alert.REAL_TIME
        r = await self.async_client.post(
            reverse("show_results"), rt_alert_params, follow=True
        )
        self.assertIn("only supported for members", r.content.decode())
        self.assertIn(
            "Please select another rate or become a member to create this alert.",
            r.content.decode(),
        )

        alert_user = Alert.objects.filter(user=self.user_no_member.user)
        self.assertEqual(await alert_user.acount(), 0)
        await self.async_client.alogout()

    async def test_fail_non_recap_rt_alert_for_expired_membership(
        self,
    ) -> None:
        """Confirm that RT alert creation for non-RECAP alerts displays the regular limitation message for expired memberships."""
        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_member.user.username, password="password"
            )
        )
        rt_alert_params = self.alert_params.copy()
        rt_alert_params["rate"] = Alert.REAL_TIME
        # Pin the grace period so two days past termination counts as expired.
        with (
            override_settings(NEON_MEMBERSHIP_GRACE_PERIOD_DAYS=0),
            time_machine.travel(
                self.membership_termination_date + timedelta(days=2),
                tick=False,
            ),
        ):
            r = await self.async_client.post(
                reverse("show_results"), rt_alert_params, follow=True
            )

        self.assertIn("only supported for members", r.content.decode())
        self.assertIn(
            "Please select another rate or become a member to create this alert.",
            r.content.decode(),
        )

        alert_user = Alert.objects.filter(user=self.user_no_member.user)
        self.assertEqual(await alert_user.acount(), 0)
        await self.async_client.alogout()

    async def test_non_member_recap_rt_alert_fails(self):
        """RECAP RT alerts should be rejected for free users."""
        assert await self.async_client.alogin(
            username=self.user_no_member.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.REAL_TIME
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assert_form_validation_error(
            "to create Real Time alerts.", content
        )
        alerts = Alert.objects.filter(user=self.user_no_member.user)
        self.assertEqual(await alerts.acount(), 0)
        await self.async_client.alogout()

    async def test_recap_rt_alert_for_member(self) -> None:
        """Confirm that RT alert creation for RECAP alerts succeeds for members within their quota."""
        # Non-RECAP alerts do not count toward the RECAP alerts quota.
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_member_tier_1.user,
            rate=Alert.MONTHLY,
            alert_type=SEARCH_TYPES.OPINION,
        )
        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_member_tier_1.user.username,
                password="password",
            )
        )
        rt_alert_params = self.alert_params.copy()
        rt_alert_params["rate"] = Alert.REAL_TIME
        rt_alert_params["alert_type"] = SEARCH_TYPES.RECAP
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, rt_alert_params, follow=True)
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", r.content.decode())

        alert_user = Alert.objects.filter(
            user=self.user_member_tier_1.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        self.assertEqual(await alert_user.acount(), 1)
        alert_created = await alert_user.afirst()
        if alert_created:
            self.assertEqual(alert_created.alert_type, SEARCH_TYPES.RECAP)
            self.assertEqual(alert_created.rate, Alert.REAL_TIME)

        # Add 4 more rt alerts.
        await sync_to_async(AlertFactory.create_batch)(
            4,
            user=self.user_member_tier_1.user,
            rate=Alert.REAL_TIME,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.REAL_TIME
        params["alert_type"] = SEARCH_TYPES.RECAP
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assert_form_validation_error(
            "You've used all of the alerts included with your membership.",
            content,
        )
        neon_id = self.user_member_tier_1.user.membership.neon_id
        expected_upgrade_url = f"https://donate.free.law/constituent/memberships/upgrade/{neon_id}"
        self.assertIn(expected_upgrade_url, content)

        # no new alert should be created
        self.assertEqual(await alert_user.acount(), 5)
        await self.async_client.alogout()

    async def test_recap_rt_alert_with_unlimited_flag(self) -> None:
        """Allows RECAP real-time alert creation for non-member with unlimited flag."""
        # Grant the user the ability to create unlimited alerts
        self.user_no_member.unlimited_docket_alerts = True
        await self.user_no_member.asave()

        # Login as the non-member user with the unlimited flag
        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_no_member.user.username, password="password"
            )
        )

        # Prepare RECAP real-time alert parameters
        rt_alert_params = self.alert_params.copy()
        rt_alert_params["rate"] = Alert.REAL_TIME
        rt_alert_params["alert_type"] = SEARCH_TYPES.RECAP

        # Submit the alert creation request
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, rt_alert_params, follow=True)
        self.assertEqual(r.redirect_chain[0][1], 302)

        # Confirm success message is present in response
        self.assertIn("successfully", r.content.decode())

        # Verify the alert was created and has correct attributes
        alert_user = Alert.objects.filter(
            user=self.user_no_member.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        self.assertEqual(await alert_user.acount(), 1)
        alert_created = await alert_user.afirst()
        if alert_created:
            self.assertEqual(alert_created.alert_type, SEARCH_TYPES.RECAP)
            self.assertEqual(alert_created.rate, Alert.REAL_TIME)

        # Add 4 more rt alerts.
        await sync_to_async(AlertFactory.create_batch)(
            4,
            user=self.user_no_member.user,
            rate=Alert.REAL_TIME,
            alert_type=SEARCH_TYPES.DOCKETS,
        )

        # Submit a new alert creation request
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, rt_alert_params, follow=True)
        self.assertEqual(r.redirect_chain[0][1], 302)

        # Confirm success message is present in response
        self.assertIn("successfully", r.content.decode())

        await self.async_client.alogout()

    async def test_legacy_member_recap_rt_alert_fails_when_over_quota(self):
        """RECAP + REAL_TIME should be rejected once the legacy member hits their quota (0)."""
        assert await self.async_client.alogin(
            username=self.user_member.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.REAL_TIME
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        # Legacy members can't upgrade online, so they're routed to the help
        # page rather than the Neon upgrade flow that 404s for them (#7136).
        self.assert_form_validation_error(
            "You've used all of the alerts included with your legacy membership.",
            content,
        )
        # Scope the link assertions to the validation error itself; the alert
        # modal always renders a (JS-hidden) upgrade button on every page.
        validation_error = cast(
            "list[HtmlElement]",
            html.fromstring(content).xpath(
                '//p[contains(@class, "help-block")]'
            ),
        )
        error_html = html.tostring(validation_error[0], encoding="unicode")
        self.assertIn(LEGACY_MEMBERSHIP_HELP_URL, error_html)
        self.assertNotIn(
            "https://donate.free.law/constituent/memberships/upgrade/",
            error_html,
        )

        alerts = Alert.objects.filter(user=self.user_member.user)
        self.assertEqual(await alerts.acount(), 0)

        await self.async_client.alogout()

    async def test_non_member_recap_other_rate_alert(self):
        """Non-RT RECAP alerts should be rejected once a free user exceeds the quota."""
        # Non-RECAP alerts do not count toward the RECAP alerts quota.
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_no_member.user,
            rate=Alert.MONTHLY,
            alert_type=SEARCH_TYPES.OPINION,
        )

        # Non-member inside the quota.
        assert await self.async_client.alogin(
            username=self.user_no_member.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        params["alert_type"] = SEARCH_TYPES.DOCKETS
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", content)

        # 1 new alert should be created
        alerts = Alert.objects.filter(
            user=self.user_no_member.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        self.assertEqual(await alerts.acount(), 1)

        # Add 4 more other rate alerts.
        await sync_to_async(AlertFactory.create_batch)(
            4,
            user=self.user_no_member.user,
            rate=Alert.WEEKLY,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        params["alert_type"] = SEARCH_TYPES.RECAP

        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assert_form_validation_error(
            "To create more than 5 alerts", content
        )

        # no new alert should be created
        self.assertEqual(await alerts.acount(), 5)
        await self.async_client.alogout()

    async def test_member_recap_other_rate_alert(self):
        """Non-RT RECAP alerts should be rejected once the member exceeds the allowed quota."""
        # Non-RECAP alerts do not count toward the RECAP alerts quota.
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_member_tier_1.user,
            rate=Alert.MONTHLY,
            alert_type=SEARCH_TYPES.OPINION,
        )

        # Member inside the quota.
        assert await self.async_client.alogin(
            username=self.user_member_tier_1.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        params["alert_type"] = SEARCH_TYPES.RECAP
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", content)

        # 1 new alert should be created
        alerts = Alert.objects.filter(
            user=self.user_member_tier_1.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        self.assertEqual(await alerts.acount(), 1)

        # Create 10 additional alerts to reach the allowed quota.
        await sync_to_async(AlertFactory.create_batch)(
            4,
            user=self.user_member_tier_1.user,
            rate=Alert.DAILY,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_member_tier_1.user,
            rate=Alert.MONTHLY,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assert_form_validation_error(
            "You've used all of the alerts included with your membership.",
            content,
        )
        neon_id = self.user_member_tier_1.user.membership.neon_id
        expected_upgrade_url = f"https://donate.free.law/constituent/memberships/upgrade/{neon_id}"
        self.assertIn(expected_upgrade_url, content)

        # no new alert should be created
        self.assertEqual(await alerts.acount(), 10)
        await self.async_client.alogout()

    async def test_edit_alert_constraints(self):
        """Confirm that alerts can be edited even if the user is over their quota. Also confirm that they can’t change an off alert to an active alert if doing so would exceed the quota."""
        # Create 5 RECAP alerts that would hit the user quota.
        await sync_to_async(AlertFactory.create_batch)(
            10,
            user=self.user_member_tier_1.user,
            rate=Alert.WEEKLY,
            alert_type=SEARCH_TYPES.RECAP,
        )

        alerts = Alert.objects.filter(
            user=self.user_member_tier_1.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        alert_to_edit = await alerts.afirst()

        # Member is over quota but can still edit alerts.
        # User is turning off the alert.
        assert await self.async_client.alogin(
            username=self.user_member_tier_1.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.OFF
        params["alert_type"] = SEARCH_TYPES.RECAP
        params["edit_alert"] = alert_to_edit.pk
        url = (
            reverse("show_results")
            + f"?type={SEARCH_TYPES.RECAP}&edit_alert={alert_to_edit.pk}"
        )
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", content)

        # User now has one alert available. Creation succeeds.
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        params["alert_type"] = SEARCH_TYPES.RECAP
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", content)
        alerts = Alert.objects.filter(
            user=self.user_member_tier_1.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        self.assertEqual(await alerts.acount(), 11)

        # Attempting to toggle an alert from “off” to an active state that
        # exceeds the quota should fail.
        params = self.alert_params.copy()
        params["rate"] = Alert.MONTHLY
        params["alert_type"] = SEARCH_TYPES.RECAP
        params["edit_alert"] = alert_to_edit.pk
        url = (
            reverse("show_results")
            + f"?type={SEARCH_TYPES.RECAP}&edit_alert={alert_to_edit.pk}"
        )
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assert_form_validation_error(
            "You've used all of the alerts included with your membership.",
            content,
        )
        await self.async_client.alogout()

    async def test_edit_alert_constraints_non_member(self):
        """Confirm that alerts can be edited even if a non-member user is over their quota. But they can't create additional alerts once the limit is reached."""
        # Create 5 RECAP alerts that would hit the user quota.
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_no_member.user,
            rate=Alert.DAILY,
            alert_type=SEARCH_TYPES.RECAP,
        )

        alerts = Alert.objects.filter(
            user=self.user_no_member.user,
            alert_type__in=[SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS],
        )
        alert_to_edit = await alerts.afirst()
        # Member is over quota but can still edit alerts.
        assert await self.async_client.alogin(
            username=self.user_no_member.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        params["alert_type"] = SEARCH_TYPES.RECAP
        params["edit_alert"] = alert_to_edit.pk
        url = (
            reverse("show_results")
            + f"?type={SEARCH_TYPES.RECAP}&edit_alert={alert_to_edit.pk}"
        )
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", content)

        # The user has now reached the alert limit for non-members.
        # Any further attempt to create an alert should fail.
        params = self.alert_params.copy()
        params["rate"] = Alert.DAILY
        params["alert_type"] = SEARCH_TYPES.RECAP
        url = reverse("show_results") + f"?type={SEARCH_TYPES.RECAP}"
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assert_form_validation_error(
            "To create more than 5 alerts and to gain access to real time alerts",
            content,
        )
        await self.async_client.alogout()

    async def test_fail_gracefully(self) -> None:
        """Do we fail gracefully when an invalid alert form is sent?"""
        # Use a copy to shield other tests from changes.
        bad_alert_params = self.alert_params.copy()
        # Break the form
        bad_alert_params.pop("query", None)
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        r = await self.async_client.post("/", bad_alert_params, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("error creating your alert", r.content.decode())
        await self.async_client.alogout()

    async def test_fail_gracefully_on_invalid_alert_type(self) -> None:
        """Do we fail gracefully when an invalid alert type is sent?"""
        invalid_alert_type_params = self.alert_params.copy()
        invalid_alert_type_params["alert_type"] = SEARCH_TYPES.PEOPLE
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        r = await self.async_client.post(
            "/", invalid_alert_type_params, follow=True
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("error creating your alert", r.content.decode())
        self.assert_form_validation_error(
            f"{SEARCH_TYPES.PEOPLE} is not one of the available choices.",
            r.content.decode(),
        )
        await self.async_client.alogout()

    def test_new_alert_gets_secret_key(self) -> None:
        """When you create a new alert, does it get a secret key?"""
        self.assertTrue(self.alert.secret_key)

    async def test_are_alerts_disabled_when_the_link_is_visited(self) -> None:
        """Do we avoid the confirmation page and disable the search alert when the user is logged in?"""
        self.assertEqual(self.alert.rate, self.alert_params["rate"])
        await self.async_client.alogin(username="pandora", password="password")
        await self.async_client.get(
            reverse("disable_alert", args=[self.alert.secret_key])
        )
        await self.alert.arefresh_from_db()
        self.assertEqual(self.alert.rate, "off")

    async def test_is_confirmation_page_shown_when_anonymous_user_click_the_link(
        self,
    ) -> None:
        """Do we show the confirmation page when an anonymous user clicks the link?"""
        self.assertEqual(self.alert.rate, self.alert_params["rate"])
        response = await self.async_client.get(
            reverse("disable_alert", args=[self.alert.secret_key])
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn(
            "Please confirm your unsubscription", response.content.decode()
        )
        self.assertIn("Your daily opinion alert", response.content.decode())
        self.assertIn("Unsubscribe", response.content.decode())

    async def test_can_we_disable_alert_using_the_one_click_link(
        self,
    ) -> None:
        """Can we disable a search alert using the one-click link?"""
        self.assertEqual(self.alert.rate, self.alert_params["rate"])
        response = await self.async_client.post(
            reverse("one_click_disable_alert", args=[self.alert.secret_key])
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        await self.alert.arefresh_from_db()
        self.assertEqual(self.alert.rate, "off")

    async def test_are_alerts_enabled_when_the_link_is_visited(self) -> None:
        self.assertEqual(self.alert.rate, self.alert_params["rate"])
        self.alert.rate = "off"
        new_rate = "wly"
        path = reverse("enable_alert", args=[self.alert.secret_key])
        await self.async_client.get(f"{path}?rate={new_rate}")
        await self.alert.arefresh_from_db()
        self.assertEqual(self.alert.rate, new_rate)

    async def test_disallows_alert_type_change_for_non_recap_alerts(self):
        """Confirm that a frontend request that changes the alert_type in a non-recap alert fails."""
        alert_to_edit = await sync_to_async(AlertFactory)(
            user=self.user_member.user,
            rate=Alert.REAL_TIME,
            query=f"q=test&type={SEARCH_TYPES.OPINION}",
        )
        assert await self.async_client.alogin(
            username=self.user_member.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.OFF
        params["query"] = f"q=test&type={SEARCH_TYPES.ORAL_ARGUMENT}"
        params["edit_alert"] = alert_to_edit.pk
        url = (
            reverse("show_results")
            + f"?type={SEARCH_TYPES.OPINION}&edit_alert={alert_to_edit.pk}"
        )
        r = await self.async_client.post(url, params, follow=True)
        content = r.content.decode()
        self.assertIn("You cannot change alert_type once set", content)
        await self.async_client.alogout()

    async def test_alert_type_change_for_recap_alerts(self):
        """Confirm that a frontend request that changes the alert_type in a recap alert succeeds."""
        alert_to_edit = await sync_to_async(AlertFactory)(
            user=self.user_member.user,
            rate=Alert.REAL_TIME,
            query=f"q=test&type={SEARCH_TYPES.RECAP}",
            alert_type=SEARCH_TYPES.RECAP,
        )
        assert await self.async_client.alogin(
            username=self.user_member.user.username, password="password"
        )
        params = self.alert_params.copy()
        params["rate"] = Alert.OFF
        params["query"] = f"q=test&type={SEARCH_TYPES.RECAP}"
        params["alert_type"] = SEARCH_TYPES.DOCKETS
        params["edit_alert"] = alert_to_edit.pk
        url = (
            reverse("show_results")
            + f"?type={SEARCH_TYPES.RECAP}&edit_alert={alert_to_edit.pk}"
        )
        r = await self.async_client.post(url, params, follow=True)
        self.assertEqual(r.redirect_chain[0][1], 302)
        self.assertIn("successfully", r.content.decode())

        await alert_to_edit.arefresh_from_db()
        self.assertEqual(alert_to_edit.alert_type, SEARCH_TYPES.DOCKETS)
        await self.async_client.alogout()


@mock.patch(
    "cl.alerts.utils.get_alerts_set_prefix",
    return_value="alert_hits_cleanup_test",
)
@override_settings(ELASTICSEARCH_DISABLED=True)
class AlertHitsSetCleanupTest(TestCase):
    """Are the Redis sets storing an alert's document hits removed when the Alert is deleted?"""

    def setUp(self) -> None:
        super().setUp()
        self.r = get_redis_interface("CACHE")
        self._clean_redis()
        self.addCleanup(self._clean_redis)

    def _clean_redis(self) -> None:
        keys = self.r.keys("alert_hits_cleanup_test:*")
        if keys:
            self.r.delete(*keys)

    def test_remove_alert_hits_set_on_alert_deletion(
        self, mock_prefix
    ) -> None:
        """Deleting an Alert should remove every per-document-type Redis set that stored its hits."""
        alert = AlertFactory(
            rate=Alert.REAL_TIME,
            name="Test RECAP Alert cleanup",
            query="docket_number=1:21-bk-1234&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )

        # Simulate hits stored across several document-type sets for this alert.
        add_document_hit_to_alert_set(self.r, alert.pk, "d", 1)
        add_document_hit_to_alert_set(self.r, alert.pk, "co", 1)
        add_document_hit_to_alert_set(self.r, alert.pk, "r", 5)

        # Confirm the sets exist before deletion.
        self.assertTrue(
            has_document_alert_hit_been_triggered(self.r, alert.pk, "d", 1)
        )
        self.assertTrue(
            has_document_alert_hit_been_triggered(self.r, alert.pk, "co", 1)
        )
        self.assertTrue(
            has_document_alert_hit_been_triggered(self.r, alert.pk, "r", 5)
        )

        # Create a set for a different alert to ensure it is not affected.
        other_alert = AlertFactory(
            rate=Alert.REAL_TIME,
            name="Other RECAP Alert",
            query="docket_number=1:21-bk-9999&type=r",
            alert_type=SEARCH_TYPES.RECAP,
        )
        add_document_hit_to_alert_set(self.r, other_alert.pk, "d", 1)

        alert_pk = alert.pk
        alert.delete()

        # All sets for the deleted alert should be gone.
        self.assertEqual(
            self.r.keys(f"alert_hits_cleanup_test:{alert_pk}.*"),
            [],
        )
        self.assertFalse(
            has_document_alert_hit_been_triggered(self.r, alert_pk, "d", 1)
        )
        self.assertFalse(
            has_document_alert_hit_been_triggered(self.r, alert_pk, "co", 1)
        )
        self.assertFalse(
            has_document_alert_hit_been_triggered(self.r, alert_pk, "r", 5)
        )

        # The unrelated alert's set must remain untouched.
        self.assertTrue(
            has_document_alert_hit_been_triggered(
                self.r, other_alert.pk, "d", 1
            )
        )


class DocketAlertTest(TestCase):
    """Do docket alerts work properly?"""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory()
        cls.court = CourtFactory()

        # Create a DOCKET_ALERT webhook
        cls.webhook = WebhookFactory(
            user=cls.user,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/",
            enabled=True,
        )

    def setUp(self) -> None:
        self.before = now()
        # Create a new docket
        self.docket = Docket.objects.create(
            source=Docket.RECAP,
            court_id=self.court.pk,
            pacer_case_id="asdf",
            docket_number="12-cv-02354",
            docket_number_raw="12-cv-02354",
            case_name="Vargas v. Wilkins",
        )

        # Add an alert for it
        self.alert = DocketAlert.objects.create(
            docket=self.docket, user=self.user
        )

        # Add a new docket entry to it
        de = DocketEntry.objects.create(docket=self.docket, entry_number=1)
        RECAPDocument.objects.create(
            docket_entry=de,
            document_type=RECAPDocument.PACER_DOCUMENT,
            document_number="1",
            pacer_doc_id="232322332",
            is_available=False,
        )
        self.after = now()

    def tearDown(self) -> None:
        Docket.objects.all().delete()
        DocketAlert.objects.all().delete()
        DocketEntry.objects.all().delete()

    def test_triggering_docket_alert(self) -> None:
        """Does the alert trigger when it should?"""
        send_alert_and_webhook(self.docket.pk, self.before)

        # Does the alert go out? It should.
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].extra_headers["X-Entity-Ref-ID"],
            f"docket.alert:{self.docket.pk}",
        )
        self.assertEqual(
            mail.outbox[0].extra_headers["List-Unsubscribe-Post"],
            "List-Unsubscribe=One-Click",
        )
        unsubscribe_url = reverse(
            "one_click_docket_alert_unsubscribe", args=[self.alert.secret_key]
        )
        self.assertIn(
            unsubscribe_url,
            mail.outbox[0].extra_headers["List-Unsubscribe"],
        )

    def test_nothing_happens_for_timers_after_de_creation(self) -> None:
        """Do we avoid sending alerts for timers after the de was created?"""
        send_alert_and_webhook(self.docket.pk, self.after)

        # Do zero emails go out? None should.
        self.assertEqual(len(mail.outbox), 0)

    @mock.patch(
        "cl.api.webhooks.requests.post",
        side_effect=lambda *args, **kwargs: MockResponse(200, mock_raw=True),
    )
    def test_triggering_docket_webhook(self, mock_post) -> None:
        """Does the docket alert trigger the DocketAlert Webhook?"""
        send_alert_and_webhook(self.docket.pk, self.before)
        webhook_triggered = WebhookEvent.objects.filter(webhook=self.webhook)

        # Does the webhook was triggered?
        self.assertEqual(webhook_triggered.count(), 1)
        webhook_event = webhook_triggered.first()
        assert webhook_event is not None  # for the type checker
        content = webhook_event.content
        assert content is not None  # for the type checker
        # Compare the content of the webhook to the recap document
        pacer_doc_id = content["payload"]["results"][0]["recap_documents"][0][
            "pacer_doc_id"
        ]
        self.assertEqual("232322332", pacer_doc_id)
        self.assertEqual(
            webhook_event.event_status,
            WEBHOOK_EVENT_STATUS.SUCCESSFUL,
        )

    @mock.patch(
        "cl.api.webhooks.requests.post",
        side_effect=lambda *args, **kwargs: MockResponse(200, mock_raw=True),
    )
    def test_v3_docket_webhook_payload_has_its_source(
        self, mock_post: mock.MagicMock
    ) -> None:
        """v3 docket webhooks also get the API path of their entries.

        Earlier versions keep their payload as it was.
        """
        WebhookFactory(
            user=self.user,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/v3",
            enabled=True,
            version=WebhookVersions.v3,
        )

        send_alert_and_webhook(self.docket.pk, self.before)

        payloads = dict(
            WebhookEvent.objects.values_list("webhook__version", "content")
        )
        v1_payload = payloads[WebhookVersions.v1]["payload"]
        self.assertEqual(list(v1_payload), ["results"])
        self.assertEqual(
            payloads[WebhookVersions.v3]["payload"],
            {
                "source": reverse(
                    "docketentry-list", kwargs={"version": "v4"}
                ),
                **v1_payload,
            },
        )

    @mock.patch("cl.alerts.tasks.send_docket_alert_webhook_events")
    def test_recap_webhook_task_gets_two_arguments(
        self, mock_webhooks: mock.MagicMock
    ) -> None:
        """RECAP alerts queue the webhook task with its old two arguments.

        Workers still on the old task signature accept them during a deploy.
        """
        send_alert_and_webhook(self.docket.pk, self.before)

        self.assertEqual(len(mock_webhooks.delay.call_args.args), 2)


def florida_entry(docket: Docket, **kwargs: Any) -> FloridaDocketEntry:
    """Create a Florida entry on the docket, submitted by a party with no attorneys.

    FloridaDocketEntryFactory otherwise gives each entry a party with an
    attorney organization, and AttorneyOrganizationFactory leaves the unique
    lookup_key empty, so a second organization fails to save.
    """
    return FloridaDocketEntryFactory(
        docket=docket,
        submitted_by=Party.objects.create(name="Jane Roe"),
        **kwargs,
    )


class DocketAlertSourceTest(TestCase):
    """Does the per-source alert registry resolve the right queries and templates for RECAP, SCOTUS and Texas dockets?"""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.recap_docket = DocketFactory(court=CourtFactory())
        cls.recap_de_1 = DocketEntryFactory(docket=cls.recap_docket)
        cls.recap_de_2 = DocketEntryFactory(docket=cls.recap_docket)

        cls.scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        cls.scotus_docket = DocketFactory(court=cls.scotus_court)
        cls.scotus_de_1 = SCOTUSDocketEntryFactory(docket=cls.scotus_docket)
        cls.scotus_de_2 = SCOTUSDocketEntryFactory(docket=cls.scotus_docket)

    def test_recap_source_entries_by_pk_returns_docket_entries(self) -> None:
        """Does RECAP_ALERT_SOURCE.entries_by_pk look up DocketEntry rows?"""
        entries = RECAP_ALERT_SOURCE.entries_by_pk(
            [self.recap_de_1.pk, self.recap_de_2.pk]
        )
        self.assertEqual(
            set(entries.values_list("pk", flat=True)),
            {self.recap_de_1.pk, self.recap_de_2.pk},
        )

    def test_recap_source_entries_since_returns_docket_entries(self) -> None:
        """Does RECAP_ALERT_SOURCE.entries_since filter by creation time?"""
        before = now()
        de_new = DocketEntryFactory(docket=self.recap_docket)
        entries = RECAP_ALERT_SOURCE.entries_since(self.recap_docket, before)
        self.assertEqual(
            set(entries.values_list("pk", flat=True)), {de_new.pk}
        )

    def test_scotus_source_entries_by_pk_returns_scotus_docket_entries(
        self,
    ) -> None:
        """Does SCOTUS_ALERT_SOURCE.entries_by_pk look up SCOTUSDocketEntry rows, not DocketEntry?"""
        entries = SCOTUS_ALERT_SOURCE.entries_by_pk(
            [self.scotus_de_1.pk, self.scotus_de_2.pk]
        )
        self.assertEqual(
            set(entries.values_list("pk", flat=True)),
            {self.scotus_de_1.pk, self.scotus_de_2.pk},
        )

    def test_scotus_source_entries_since_returns_scotus_docket_entries(
        self,
    ) -> None:
        """Does SCOTUS_ALERT_SOURCE.entries_since filter by creation time, same as RECAP's?"""
        before = now()
        de_new = SCOTUSDocketEntryFactory(docket=self.scotus_docket)
        entries = SCOTUS_ALERT_SOURCE.entries_since(self.scotus_docket, before)
        self.assertEqual(
            set(entries.values_list("pk", flat=True)), {de_new.pk}
        )

    def test_scotus_source_lookups_return_oldest_entries_first(self) -> None:
        """Do both SCOTUS lookups return entries oldest first, like RECAP's?"""
        before = now()
        des = [
            SCOTUSDocketEntryFactory(
                docket=self.scotus_docket, sequence_number=seq
            )
            for seq in ("2025-01-03.001", "2025-01-01.001", "2025-01-02.001")
        ]
        expected = ["2025-01-01.001", "2025-01-02.001", "2025-01-03.001"]
        lookups = {
            "entries_by_pk": SCOTUS_ALERT_SOURCE.entries_by_pk(
                [de.pk for de in des]
            ),
            "entries_since": SCOTUS_ALERT_SOURCE.entries_since(
                self.scotus_docket, before
            ),
        }
        for lookup_name, qs in lookups.items():
            with self.subTest(lookup=lookup_name):
                self.assertEqual([de.sequence_number for de in qs], expected)

    def test_scotus_source_lookups_leave_out_placeholders(self) -> None:
        """Do both SCOTUS lookups leave placeholder documents out, so the alert email renders entries without attachments as procedural entries instead of as a document row?"""
        before = now()
        placeholder_entry = SCOTUSDocketEntryFactory(docket=self.scotus_docket)
        SCOTUSDocumentFactory(
            docket_entry=placeholder_entry,
            url="",
            document_number=None,
            attachment_number=None,
        )
        attachment_entry = SCOTUSDocketEntryFactory(docket=self.scotus_docket)
        attachment = SCOTUSDocumentFactory(docket_entry=attachment_entry)
        expected = {
            placeholder_entry.pk: [],
            attachment_entry.pk: [attachment],
        }
        lookups = {
            "entries_by_pk": SCOTUS_ALERT_SOURCE.entries_by_pk(list(expected)),
            "entries_since": SCOTUS_ALERT_SOURCE.entries_since(
                self.scotus_docket, before
            ),
        }
        for lookup_name, qs in lookups.items():
            with self.subTest(lookup=lookup_name):
                self.assertEqual(
                    {de.pk: list(de.scotus_documents.all()) for de in qs},
                    expected,
                )

    def test_docket_get_alert_source_dispatches_by_court_id(self) -> None:
        """Does Docket.get_alert_source() route to the right registry entry?"""
        self.assertIs(self.recap_docket.get_alert_source(), RECAP_ALERT_SOURCE)
        self.assertIs(
            self.scotus_docket.get_alert_source(), SCOTUS_ALERT_SOURCE
        )

    def test_scotus_webhook_payload_takes_two_queries(self) -> None:
        """Serializing SCOTUS entries_by_pk for webhooks takes two queries.

        That holds however many entries and documents there are.
        """
        entries = []
        for _ in range(2):
            entry = SCOTUSDocketEntryFactory(docket=self.scotus_docket)
            for n in (1, 2):
                SCOTUSDocumentFactory(docket_entry=entry, attachment_number=n)
            entries.append(entry)

        with self.assertNumQueries(2):
            payload = [
                SCOTUS_ALERT_SOURCE.webhook_serializer(de).data
                for de in SCOTUS_ALERT_SOURCE.entries_by_pk(
                    [entry.pk for entry in entries]
                )
            ]

        self.assertEqual(
            [len(entry["scotus_documents"]) for entry in payload], [2, 2]
        )

    def test_texas_courts_use_the_texas_source(self) -> None:
        """Do the Texas Supreme Court, the Court of Criminal Appeals and the courts of appeals route to TEXAS_ALERT_SOURCE?"""
        for court_id in ("tex", "texcrimapp", "txctapp1", "txctapp15"):
            with self.subTest(court_id=court_id):
                docket = DocketFactory(
                    court=CourtFactory(id=court_id, jurisdiction="S")
                )
                self.assertIs(docket.get_alert_source(), TEXAS_ALERT_SOURCE)

    def test_texas_source_lookups_return_new_entries_oldest_first(
        self,
    ) -> None:
        """Do both Texas lookups return TexasDocketEntry rows oldest first, and does entries_since leave out the ones created before `since` and the ones on other dockets?"""
        court = CourtFactory(id="tex", jurisdiction="S")
        docket = DocketFactory(court=court)
        since = now()
        with time_machine.travel(since - timedelta(seconds=1), tick=False):
            old_entry = TexasDocketEntryFactory(
                docket=docket, sequence_number="2025-01-01.001"
            )
        with time_machine.travel(since, tick=False):
            des = [
                TexasDocketEntryFactory(docket=docket, sequence_number=seq)
                for seq in ("2025-01-03.001", "2025-01-02.001")
            ]
            # Created at the same time, so only the docket filter leaves it
            # out of entries_since.
            other_docket_entry = TexasDocketEntryFactory(
                docket=DocketFactory(court=court),
                sequence_number="2025-01-04.001",
            )
        expected = ["2025-01-02.001", "2025-01-03.001"]
        lookups = {
            "entries_by_pk": TEXAS_ALERT_SOURCE.entries_by_pk(
                [de.pk for de in des]
            ),
            "entries_since": TEXAS_ALERT_SOURCE.entries_since(docket, since),
        }
        for lookup_name, qs in lookups.items():
            with self.subTest(lookup=lookup_name):
                self.assertEqual([de.sequence_number for de in qs], expected)
                self.assertNotIn(old_entry, list(qs))
                self.assertNotIn(other_docket_entry, list(qs))

    def test_texas_entries_since_loads_in_two_queries(self) -> None:
        """Does the Texas lookup load its entries, their docket and their documents (minus plain_text) in two queries, however many entries there are?"""
        docket = DocketFactory(court=CourtFactory(id="tex", jurisdiction="S"))
        before = now()
        for n in (1, 2):
            TexasDocumentFactory(
                docket_entry=TexasDocketEntryFactory(
                    docket=docket, sequence_number=f"2025-01-0{n}.001"
                )
            )
        with self.assertNumQueries(2):
            docs = [
                doc
                for de in TEXAS_ALERT_SOURCE.entries_since(docket, before)
                for doc in de.texasdocument_set.all()
            ]
            for doc in docs:
                str(doc.docket_entry.docket.court)
        self.assertEqual(len(docs), 2)
        for doc in docs:
            self.assertIn("plain_text", doc.get_deferred_fields())

    def test_acis_courts_use_the_florida_source(self) -> None:
        """Do the Florida Supreme Court and the six District Courts of Appeal route to FLORIDA_ALERT_SOURCE?"""
        self.assertEqual(len(ACIS_COURT_IDS), 7)
        for court_id in ACIS_COURT_IDS:
            with self.subTest(court_id=court_id):
                docket = DocketFactory(
                    court=CourtFactory(id=court_id, jurisdiction="S")
                )
                self.assertIs(docket.get_alert_source(), FLORIDA_ALERT_SOURCE)

    def test_florida_source_lookups_return_new_entries_oldest_first(
        self,
    ) -> None:
        """Do both Florida lookups return entries by filing date, then by pk when filed at the same time, with undated ones last, and does entries_since leave out the ones created before `since` and the ones on other dockets?"""
        court = CourtFactory(id="fla", jurisdiction="S")
        docket = DocketFactory(court=court)
        since = datetime(2026, 1, 10, 12, tzinfo=UTC)
        with time_machine.travel(since - timedelta(seconds=1), tick=False):
            old_entry = florida_entry(docket, date_filed=since)
        with time_machine.travel(since, tick=False):
            undated = florida_entry(docket, date_filed=None)
            tied = [
                florida_entry(docket, date_filed=since - timedelta(days=1))
                for _ in range(3)
            ]
            oldest = florida_entry(
                docket, date_filed=since - timedelta(days=2)
            )
            other_docket_entry = florida_entry(
                DocketFactory(court=court), date_filed=since
            )
        # Rewrite the first tied entry, so Postgres no longer happens to
        # return the tied ones in pk order when the lookup doesn't ask for it.
        FloridaDocketEntry.objects.filter(pk=tied[0].pk).update(
            entry_name="Rewritten"
        )
        expected = [oldest, *tied, undated]
        lookups = {
            "entries_by_pk": FLORIDA_ALERT_SOURCE.entries_by_pk(
                [de.pk for de in expected]
            ),
            "entries_since": FLORIDA_ALERT_SOURCE.entries_since(docket, since),
        }
        for lookup_name, qs in lookups.items():
            with self.subTest(lookup=lookup_name):
                self.assertEqual(list(qs), expected)
                self.assertNotIn(old_entry, list(qs))
                self.assertNotIn(other_docket_entry, list(qs))

    def test_florida_documents_are_listed_in_the_order_they_were_stored(
        self,
    ) -> None:
        """Does the Florida lookup list an entry's documents in the order they were stored, and not by link_uuid?"""
        entry = florida_entry(
            DocketFactory(court=CourtFactory(id="fla", jurisdiction="S"))
        )
        documents = [
            FloridaDocumentFactory(docket_entry=entry, link_uuid=UUID(int=n))
            for n in (3, 1, 2)
        ]
        de = FLORIDA_ALERT_SOURCE.entries_by_pk([entry.pk]).get()
        self.assertEqual(list(de.documents.all()), documents)

    def test_florida_entries_since_loads_in_two_queries(self) -> None:
        """Does the Florida lookup load what the email renders, with the document page URLs but without plain_text, in two queries, however many entries there are?"""
        docket = DocketFactory(court=CourtFactory(id="fla", jurisdiction="S"))
        before = now()
        for _ in range(2):
            FloridaDocumentFactory(
                docket_entry=florida_entry(docket), document_name=""
            )
        with self.assertNumQueries(2):
            docs = [
                doc
                for de in FLORIDA_ALERT_SOURCE.entries_since(docket, before)
                for doc in de.documents.all()
            ]
            for doc in docs:
                self.assertTrue(doc.get_absolute_url())
                self.assertTrue(doc.description)
                str(doc.docket_entry.docket.court)
        self.assertEqual(len(docs), 2)
        for doc in docs:
            self.assertIn("plain_text", doc.get_deferred_fields())

    def test_florida_webhook_payload_takes_two_queries(self) -> None:
        """Does serializing Florida entries_by_pk for webhooks take two queries, however many entries and documents there are?"""
        docket = DocketFactory(court=CourtFactory(id="fla", jurisdiction="S"))
        entries = [florida_entry(docket) for _ in range(2)]
        for entry in entries:
            FloridaDocumentFactory.create_batch(2, docket_entry=entry)
        serializer = FLORIDA_ALERT_SOURCE.webhook_serializer
        assert serializer is not None  # for the type checker

        with self.assertNumQueries(2):
            payload = [
                serializer(de).data
                for de in FLORIDA_ALERT_SOURCE.entries_by_pk(
                    [entry.pk for entry in entries]
                )
            ]

        self.assertEqual(
            [len(entry["florida_documents"]) for entry in payload], [2, 2]
        )

    def test_entries_since_preloads_what_the_alert_email_renders(self) -> None:
        """Does entries_since load the entries, their docket and their documents (minus plain_text) in two queries, however many entries there are?"""
        before = now()
        # Two entries, so any per-entry query shows up in the count.
        for n in (10, 11):
            RECAPDocumentFactory(
                docket_entry=DocketEntryFactory(
                    docket=self.recap_docket,
                    entry_number=n,
                    date_filed=datetime(2025, 1, 2).date(),
                    time_filed=time(15, 30),
                ),
                document_number=str(n),
            )
            SCOTUSDocumentFactory(
                docket_entry=SCOTUSDocketEntryFactory(
                    docket=self.scotus_docket, entry_number=n
                ),
                document_number=n,
            )

        cases = [
            (
                "RECAP",
                RECAP_ALERT_SOURCE,
                self.recap_docket,
                "recap_documents",
            ),
            (
                "SCOTUS",
                SCOTUS_ALERT_SOURCE,
                self.scotus_docket,
                "scotus_documents",
            ),
        ]
        for source_name, source, docket, docs_attr in cases:
            with self.subTest(source=source_name):
                # One query for the entries joined with their docket, one
                # for all their documents.
                with self.assertNumQueries(2):
                    docs = [
                        doc
                        for de in source.entries_since(docket, before)
                        for doc in getattr(de, docs_attr).all()
                    ]
                    for doc in docs:
                        doc.get_absolute_url()
                        # RECAP entries with a time_filed resolve their
                        # court's timezone through their docket.
                        getattr(doc.docket_entry, "datetime_filed", None)
                self.assertEqual(len(docs), 2)
                for doc in docs:
                    self.assertIn("plain_text", doc.get_deferred_fields())


class DocketAlertScotusTest(TestCase):
    """Does send_alert_and_webhook work end-to-end for a SCOTUS docket -- resolving SCOTUSDocketEntry rows and rendering the SCOTUS templates?"""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory()
        cls.court = CourtFactory(id="scotus", jurisdiction="F")

    def setUp(self) -> None:
        self.before = now()
        self.docket = DocketFactory(court=self.court)
        self.alert = DocketAlert.objects.create(
            docket=self.docket, user=self.user
        )

    def test_triggering_docket_alert_for_a_scotus_docket(self) -> None:
        """Does the alert go out, using the SCOTUS entries/templates, for an entry created after `since`?"""
        de = SCOTUSDocketEntryFactory(docket=self.docket)
        SCOTUSDocumentFactory(docket_entry=de)
        send_alert_and_webhook(self.docket.pk, self.before)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.docket.case_name, mail.outbox[0].body)

    def test_nothing_happens_for_timers_after_de_creation(self) -> None:
        """Do we avoid sending alerts for timers after the de was created?"""
        de = SCOTUSDocketEntryFactory(docket=self.docket)
        SCOTUSDocumentFactory(docket_entry=de)
        after = now()
        send_alert_and_webhook(self.docket.pk, after)
        self.assertEqual(len(mail.outbox), 0)

    def test_multiple_new_entries_render_correctly_in_one_alert_email(
        self,
    ) -> None:
        """A single alert email bundles every entry created since `since`."""
        de1 = SCOTUSDocketEntryFactory(docket=self.docket)
        SCOTUSDocumentFactory(docket_entry=de1, description="First entry")
        de2 = SCOTUSDocketEntryFactory(docket=self.docket)
        SCOTUSDocumentFactory(docket_entry=de2, description="Second entry")

        send_alert_and_webhook(self.docket.pk, self.before)
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn("First entry", body)
        self.assertIn("Second entry", body)

    @override_settings(SCOTUS_ALERT_WEBHOOKS_ENABLED=True)
    @mock.patch(
        "cl.api.webhooks.requests.post",
        side_effect=lambda *args, **kwargs: MockResponse(200, mock_raw=True),
    )
    def test_triggering_scotus_docket_webhook(
        self, mock_post: mock.MagicMock
    ) -> None:
        """A SCOTUS docket alert sends the SCOTUS entries to v3 webhooks.

        Earlier versions only know the RECAP results format.
        """
        for version in (WebhookVersions.v2, WebhookVersions.v3):
            WebhookFactory(
                user=self.user,
                event_type=WebhookEventType.DOCKET_ALERT,
                url=f"https://example.com/{version}",
                enabled=True,
                version=version,
            )
        de = SCOTUSDocketEntryFactory(
            docket=self.docket, description="SCOTUS entry"
        )
        document = SCOTUSDocumentFactory(docket_entry=de)
        # Entry pks of different sources can collide.
        DocketEntryFactory(pk=de.pk, description="RECAP entry")

        send_alert_and_webhook(self.docket.pk, self.before)

        version, content = WebhookEvent.objects.values_list(
            "webhook__version", "content"
        ).get()
        self.assertEqual(version, WebhookVersions.v3)
        self.assertEqual(
            content["payload"]["source"],
            reverse("scotusdocketentry-list", kwargs={"version": "v4"}),
        )
        results = content["payload"]["results"]
        self.assertEqual([e["description"] for e in results], ["SCOTUS entry"])
        self.assertEqual(
            [doc["id"] for doc in results[0]["scotus_documents"]],
            [document.pk],
        )

    @mock.patch("cl.alerts.tasks.send_docket_alert_webhook_events")
    def test_scotus_webhooks_are_gated_by_setting(self, mock_webhooks) -> None:
        """Check that SCOTUS alert webhooks follow their setting.

        The alert email always goes out, while the webhook is only queued
        when SCOTUS_ALERT_WEBHOOKS_ENABLED is on.
        """
        de = SCOTUSDocketEntryFactory(docket=self.docket)
        SCOTUSDocumentFactory(docket_entry=de)
        for enabled in (False, True):
            with (
                self.subTest(webhooks_enabled=enabled),
                override_settings(SCOTUS_ALERT_WEBHOOKS_ENABLED=enabled),
            ):
                mail.outbox.clear()
                mock_webhooks.reset_mock()
                send_alert_and_webhook(self.docket.pk, self.before)
                self.assertEqual(len(mail.outbox), 1)
                self.assertEqual(mock_webhooks.delay.called, enabled)


class DocketAlertTexasTest(TestCase):
    """Does send_alert_and_webhook work end to end for a Texas docket, resolving TexasDocketEntry rows and rendering the Texas templates?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the subscriber and a Texas Supreme Court."""
        cls.user = UserFactory()
        cls.court = CourtFactory(id="tex", jurisdiction="S")

    def setUp(self) -> None:
        """Create a subscribed Texas docket and remember when the test started."""
        self.before = now()
        self.docket = DocketFactory(court=self.court, docket_number="26-0999")
        DocketAlert.objects.create(docket=self.docket, user=self.user)

    @mock.patch("cl.alerts.tasks.send_docket_alert_webhook_events")
    def test_alert_email_shows_the_tames_text_and_no_webhook_goes_out(
        self, mock_webhooks: mock.MagicMock
    ) -> None:
        """Does one email go out with the entry's type, description, disposition and remarks, a link to the document through its page with the TAMES fallback, scraped markup escaped in the HTML part, and no webhook queued?"""
        entry = TexasDocketEntryFactory(
            docket=self.docket,
            entry_type="Petition for Review filed",
            description="Petition for review",
            disposition="Granted",
            remarks="<script>alert(1)</script>",
        )
        document = TexasDocumentFactory(
            docket_entry=entry,
            description="Petition",
            url="https://search.txcourts.gov/SearchMedia.aspx?MediaID=1",
        )

        send_alert_and_webhook(self.docket.pk, self.before)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        # Like the SCOTUS email, the link goes through the document page,
        # which serves our copy once we have it and falls back to TAMES.
        fallback_url = (
            f"https://www.courtlistener.com{document.get_absolute_url()}"
            "?redirect_to_download=True"
        )
        for part in (message.body, html):
            self.assertIn("Petition for Review filed", part)
            self.assertIn("Disposition: Granted", part)
            self.assertIn(fallback_url, part)
            self.assertNotIn("search.txcourts.gov", part)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("Document<br>Number", html)
        self.assertIn(">From RECAP with TAMES fallback</a>", html)
        self.assertIn(
            f"Download from RECAP with TAMES fallback: {fallback_url}",
            message.body,
        )
        mock_webhooks.delay.assert_not_called()

    def test_stored_file_is_offered_from_recap_instead_of_tames(self) -> None:
        """When we already have the file, does each part link it as "From RECAP", like the SCOTUS email, and leave out the TAMES copy?"""
        TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(docket=self.docket),
            description="Brief",
            filepath_local="texas/brief.pdf",
            url="https://search.txcourts.gov/SearchMedia.aspx?MediaID=2",
        )
        send_alert_and_webhook(self.docket.pk, self.before)
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        self.assertIn(">From RECAP</a>", html)
        self.assertIn("Download from RECAP: ", message.body)
        self.assertIn("texas/brief.pdf", message.body)
        for part in (message.body, html):
            self.assertNotIn("TAMES", part)
            self.assertNotIn("MediaID=2", part)

    def test_only_the_courtlistener_docket_link_is_offered(self) -> None:
        """Does the email link the docket on CourtListener only, like the SCOTUS email, and not on TAMES?"""
        TexasDocketEntryFactory(docket=self.docket)
        send_alert_and_webhook(self.docket.pk, self.before)
        message = mail.outbox[0]
        for part in (message.body, message.alternatives[0][0]):
            self.assertIn(
                f"https://www.courtlistener.com{self.docket.get_absolute_url()}",
                part,
            )
            self.assertNotIn("View Docket on TAMES", part)
            self.assertNotIn("search.txcourts.gov/Case.aspx", part)

    def test_entries_without_documents_are_listed(self) -> None:
        """Most TAMES entries have no attachment: does the email still list them?"""
        TexasDocketEntryFactory(
            docket=self.docket, entry_type="Notice of appearance"
        )
        send_alert_and_webhook(self.docket.pk, self.before)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Notice of appearance", mail.outbox[0].body)

    def test_document_without_a_link_is_named_without_one(self) -> None:
        """Is a document with neither a stored file nor a usable URL listed by name, with no dangling link, in both parts?"""
        TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(docket=self.docket),
            description="Sealed exhibit",
            url="javascript:alert(1)",
        )
        send_alert_and_webhook(self.docket.pk, self.before)
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        self.assertIn("Sealed exhibit\n", message.body)
        self.assertNotIn("Sealed exhibit:", message.body)
        self.assertNotIn("javascript:", message.body)
        self.assertNotIn("javascript:", html)

    def test_multiple_new_entries_go_in_one_email(self) -> None:
        """Does a single alert email bundle every entry created since `since`?"""
        for n, entry_type in enumerate(("First event", "Second event"), 1):
            TexasDocketEntryFactory(
                docket=self.docket,
                entry_type=entry_type,
                sequence_number=f"2025-01-0{n}.001",
            )
        send_alert_and_webhook(self.docket.pk, self.before)
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn("First event", body)
        self.assertIn("Second event", body)

    def test_nothing_happens_for_entries_before_since(self) -> None:
        """Is no email sent when every entry predates `since`?"""
        created_at = now()
        with time_machine.travel(created_at, tick=False):
            TexasDocketEntryFactory(docket=self.docket)
        send_alert_and_webhook(
            self.docket.pk, created_at + timedelta(seconds=1)
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_case_name_is_escaped_in_the_html_part(self) -> None:
        """Is the scraped case name escaped in the HTML heading, while the plain text part keeps it as is?"""
        self.docket.case_name = (
            '<a href="https://example.com">Smith</a> v. Jones'
        )
        self.docket.save()
        TexasDocketEntryFactory(docket=self.docket)
        send_alert_and_webhook(self.docket.pk, self.before)
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        self.assertIn(
            "&lt;a href=&quot;https://example.com&quot;&gt;Smith&lt;/a&gt; v. Jones",
            html,
        )
        self.assertNotIn('<a href="https://example.com">', html)
        self.assertIn(self.docket.case_name, message.body)


class DocketAlertFloridaTest(TestCase):
    """Does send_alert_and_webhook work end to end for a Florida docket, resolving FloridaDocketEntry rows and rendering the Florida templates?"""

    ACIS_DOCUMENT_URL = "https://acis-api.flcourts.gov/courts/cms/file/1"

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Florida Supreme Court docket and its subscriber."""
        cls.docket = DocketFactory(
            court=CourtFactory(id="fla", jurisdiction="S"),
            docket_number="SC2026-0001",
        )
        cls.user = UserFactory()
        DocketAlert.objects.create(docket=cls.docket, user=cls.user)

    def setUp(self) -> None:
        """Remember when the test started."""
        self.before = now()

    def send_alert(self) -> tuple[str, str]:
        """Send the docket's alert and return the text and HTML parts of the one email it sends."""
        send_alert_and_webhook(self.docket.pk, self.before)
        self.assertEqual(len(mail.outbox), 1)
        message = cast("EmailMultiAlternatives", mail.outbox[0])
        return str(message.body), str(message.alternatives[0][0])

    def test_alert_email_shows_the_acis_text(self) -> None:
        """Do both parts show the entry's name, description, status and party, with scraped markup escaped in the HTML one?"""
        florida_entry(
            self.docket,
            entry_name="Order - Order to Show Cause",
            description="<script>alert(1)</script>",
            status=FloridaDocketEntry.STATUS_VACATED,
            submitted_by_name="Jane Roe",
        )
        text_part, html_part = self.send_alert()
        for part in (text_part, html_part):
            self.assertIn("Order - Order to Show Cause", part)
            self.assertIn("Status: Vacated", part)
            self.assertIn("On behalf of: Jane Roe", part)
        self.assertIn("<script>alert(1)</script>", text_part)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_part)
        self.assertNotIn("<script>", html_part)
        self.assertNotIn("Document<br>Number", html_part)

    def test_document_links_never_go_to_acis(self) -> None:
        """Does a stored document link to its file, and one we don't have yet to its CourtListener page, since ACIS only serves documents with a token?"""
        entry = florida_entry(self.docket)
        FloridaDocumentFactory(
            docket_entry=entry,
            document_name="Stored brief",
            filepath_local="recap/stored-brief.pdf",
            url=self.ACIS_DOCUMENT_URL,
        )
        missing = FloridaDocumentFactory(
            docket_entry=entry,
            document_name="Missing brief",
            url=self.ACIS_DOCUMENT_URL,
        )
        page_url = (
            f"https://www.courtlistener.com{missing.get_absolute_url()}"
            "?redirect_to_download=True"
        )
        text_part, html_part = self.send_alert()

        self.assertRegex(
            text_part,
            r"Stored brief\nDownload from RECAP: \S*/recap/stored-brief\.pdf\n",
        )
        self.assertIn(
            f"Missing brief\nView on CourtListener: {page_url}\n", text_part
        )
        self.assertRegex(
            html_part,
            r'Stored brief:\s+<a href="\S*/recap/stored-brief\.pdf">From RECAP</a>',
        )
        self.assertRegex(
            html_part,
            rf'Missing brief:\s+<a href="{re.escape(page_url)}">View on CourtListener</a>',
        )
        for part in (text_part, html_part):
            self.assertNotIn("flcourts.gov", part)

    def test_entry_without_documents_is_listed(self) -> None:
        """Does the email list an entry that has no documents?"""
        florida_entry(self.docket, entry_name="Notice of Appearance")
        for part in self.send_alert():
            self.assertIn("Notice of Appearance", part)
            self.assertNotIn("View on CourtListener:", part)
            self.assertNotIn("From RECAP", part)

    def test_placeholder_documents_are_left_out(self) -> None:
        """Do the queries behind the alerts leave out an entry's placeholder, so emails and webhooks list the entry without documents and only show real ones?"""
        placeholder_entry = florida_entry(self.docket)
        FloridaDocument.objects.create(docket_entry=placeholder_entry)
        entry = florida_entry(self.docket)
        document = FloridaDocumentFactory(docket_entry=entry)
        expected = {placeholder_entry.pk: [], entry.pk: [document]}
        cases = {
            "entries_by_pk": FLORIDA_ALERT_SOURCE.entries_by_pk(
                list(expected)
            ),
            "entries_since": FLORIDA_ALERT_SOURCE.entries_since(
                self.docket, self.before
            ),
        }
        for name, entries in cases.items():
            with self.subTest(name):
                self.assertEqual(
                    {e.pk: list(e.documents.all()) for e in entries}, expected
                )

    def test_dates_are_florida_days(self) -> None:
        """Do both parts show the day the entry was filed in Florida, not the UTC day or the server's, and "Unknown" for an undated entry?"""
        cases = (
            # 11:30 PM on Jan. 4 in Florida, already Jan. 5 in UTC.
            (datetime(2026, 1, 5, 4, 30, tzinfo=UTC), "Jan 4, 2026"),
            # 12:30 AM on Jan. 5 in Florida, still Jan. 4 in the server's
            # Pacific timezone.
            (datetime(2026, 1, 5, 5, 30, tzinfo=UTC), "Jan 5, 2026"),
            (None, "Unknown"),
        )
        entry = florida_entry(self.docket)
        for date_filed, expected in cases:
            with self.subTest(date_filed=date_filed):
                mail.outbox.clear()
                FloridaDocketEntry.objects.filter(pk=entry.pk).update(
                    date_filed=date_filed
                )
                text_part, html_part = self.send_alert()
                self.assertIn(f"Date Filed: {expected}\n", text_part)
                self.assertRegex(html_part, rf"<td>\s+{expected}\s+</td>")

    def test_multiple_new_entries_go_in_one_email(self) -> None:
        """Does a single email list every new entry, oldest first?"""
        for day, name in ((3, "Second event"), (2, "First event")):
            florida_entry(
                self.docket,
                entry_name=name,
                date_filed=datetime(2026, 1, day, 15, tzinfo=UTC),
            )
        for part in self.send_alert():
            # The HTML part also shows the first entry in its preheader.
            self.assertLess(
                part.index("First event"), part.index("Second event")
            )

    def test_case_name_is_escaped_in_the_html_part(self) -> None:
        """Is the scraped case name escaped in the HTML heading, while the plain text part keeps it as is?"""
        self.docket.case_name = "<b>Smith</b> v. Jones"
        self.docket.save()
        florida_entry(self.docket)
        text_part, html_part = self.send_alert()
        self.assertIn("&lt;b&gt;Smith&lt;/b&gt; v. Jones", html_part)
        self.assertNotIn("<b>Smith</b>", html_part)
        self.assertIn(self.docket.case_name, text_part)

    @override_settings(FLORIDA_ALERT_WEBHOOKS_ENABLED=True)
    @mock.patch(
        "cl.api.webhooks.requests.post",
        side_effect=lambda *args, **kwargs: MockResponse(200, mock_raw=True),
    )
    def test_webhook_sends_the_florida_entries_to_v3_only(
        self, mock_post: mock.MagicMock
    ) -> None:
        """Does a Florida docket alert send its entries, and not the RECAP ones with the same pks, to v3 webhooks only? Earlier versions only know the RECAP results format."""
        for version in WebhookVersions.values:
            WebhookFactory(
                user=self.user,
                event_type=WebhookEventType.DOCKET_ALERT,
                url=f"https://example.com/{version}",
                enabled=True,
                version=version,
            )
        entry = florida_entry(self.docket, entry_name="Florida entry")
        document = FloridaDocumentFactory(docket_entry=entry)
        # Entry pks of different sources can collide.
        DocketEntryFactory(pk=entry.pk, description="RECAP entry")
        # Creating webhooks emails the admins.
        mail.outbox.clear()

        self.send_alert()

        version, content = WebhookEvent.objects.values_list(
            "webhook__version", "content"
        ).get()
        self.assertEqual(version, WebhookVersions.v3)
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(
            content["payload"]["source"],
            reverse("floridadocketentry-list", kwargs={"version": "v4"}),
        )
        (result,) = content["payload"]["results"]
        self.assertEqual(result["entry_name"], "Florida entry")
        # Related objects go as ids, where the API has links.
        self.assertEqual(result["docket"], self.docket.pk)
        self.assertEqual(result["submitted_by"], entry.submitted_by_id)
        (document_result,) = result["florida_documents"]
        self.assertEqual(document_result["link_uuid"], str(document.link_uuid))
        self.assertEqual(
            document_result["absolute_url"], document.get_absolute_url()
        )

    def test_webhook_results_have_the_fields_of_the_api(self) -> None:
        """Do the webhook's entries and documents have the same fields as the florida-docket-entries API, except for resource_uri? The payload's source tells receivers to parse them like that API's objects."""
        serializer = FLORIDA_ALERT_SOURCE.webhook_serializer
        assert serializer is not None  # for the type checker
        webhook_fields = serializer().fields
        api_fields = FloridaDocketEntrySerializer().fields
        self.assertEqual(
            set(webhook_fields), set(api_fields) - {"resource_uri"}
        )
        self.assertEqual(
            set(webhook_fields["florida_documents"].child.fields),
            set(api_fields["florida_documents"].child.fields)
            - {"resource_uri"},
        )

    @mock.patch("cl.alerts.tasks.send_docket_alert_webhook_events")
    def test_webhooks_are_gated_by_their_own_setting(
        self, mock_webhooks: mock.MagicMock
    ) -> None:
        """Does the email always go out, while the webhook is only queued when FLORIDA_ALERT_WEBHOOKS_ENABLED is on, whatever the SCOTUS setting is?"""
        florida_entry(self.docket)
        for florida_on, scotus_on in (
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        ):
            with (
                self.subTest(florida=florida_on, scotus=scotus_on),
                override_settings(
                    FLORIDA_ALERT_WEBHOOKS_ENABLED=florida_on,
                    SCOTUS_ALERT_WEBHOOKS_ENABLED=scotus_on,
                ),
            ):
                mail.outbox.clear()
                mock_webhooks.reset_mock()
                self.send_alert()
                self.assertEqual(mock_webhooks.delay.called, florida_on)


class DocketAlertWebhookSourceGateTest(TestCase):
    """Do docket alert webhooks go out only for sources whose entries send_docket_alert_webhook_events can serialize?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a subscriber and a stand-in court for the new source."""
        cls.user = UserFactory()
        cls.court = CourtFactory(id="newsource", jurisdiction="S")

    @override_settings(
        SCOTUS_ALERT_WEBHOOKS_ENABLED=True, FLORIDA_ALERT_WEBHOOKS_ENABLED=True
    )
    @mock.patch("cl.alerts.tasks.send_docket_alert_webhook_events")
    def test_new_source_alerts_send_email_but_no_webhook(
        self, mock_webhooks: mock.MagicMock
    ) -> None:
        """Does a source added to the registry send its alert email without queuing a webhook, even with SCOTUS and Florida webhooks enabled? The webhook task can only serialize sources with a webhook serializer."""
        # A copy of the SCOTUS source is a different object, standing in
        # for any source added later.
        new_source = replace(SCOTUS_ALERT_SOURCE)
        docket = DocketFactory(court=self.court)
        DocketAlert.objects.create(docket=docket, user=self.user)
        before = now()
        SCOTUSDocumentFactory(
            docket_entry=SCOTUSDocketEntryFactory(docket=docket)
        )
        with mock.patch.dict(
            "cl.alerts.docket_alert_sources._ALERT_SOURCES_BY_COURT_ID",
            {self.court.pk: new_source},
        ):
            send_alert_and_webhook(docket.pk, before)

        self.assertEqual(len(mail.outbox), 1)
        mock_webhooks.delay.assert_not_called()


class DisableDocketAlertTest(TestCase):
    """Do old docket alerts get disabled or alerted properly?"""

    fixtures = ["test_court.json"]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.alert = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            docket__date_terminated="2020-01-01",
        )

    def backdate_alert(self) -> None:
        DocketAlert.objects.filter(pk=self.alert.pk).update(
            date_modified=now() - timedelta(days=365)
        )

    def test_alert_created_recently_termination_year_ago(self) -> None:
        self.alert.docket.date_terminated = timezone.localdate() - timedelta(
            days=365
        )
        self.alert.docket.save()

        report = build_user_report(self.alert.user)
        # This alert was recent (the test created it a few seconds ago),
        # so no actions should be taken
        self.assertEqual(
            report.total_count(),
            0,
            msg=f"Got dockets when we shouldn't have gotten any: {report.__dict__}",
        )

    def test_old_alert_recent_termination(self) -> None:
        """Flag it if alert is old and item was terminated 90-97 days ago."""
        self.backdate_alert()
        for i in range(90, 97):
            new_date_terminated = timezone.localdate() - timedelta(days=i)
            print(f"Trying a date_terminated of {new_date_terminated}")
            self.alert.docket.date_terminated = new_date_terminated
            self.alert.docket.save()
            report = build_user_report(self.alert.user, delete=True)
            self.assertEqual(report.old_dockets, [self.alert.docket])


class UnlimitedAlertsTest(TestCase):
    def test_create_one_alert(self) -> None:
        """Can a user create an alert?"""
        up = UserProfileWithParentsFactory()
        self.assertTrue(
            up.can_make_another_alert(),
            msg="User with no alerts cannot make its first alert.",
        )

        # Make another alert, and see if the user can still make yet another
        _ = DocketAlertWithParentsFactory(
            user=up.user,
            docket__source=Docket.RECAP,
            docket__date_terminated="2020-01-01",
        )

        self.assertTrue(
            up.can_make_another_alert(),
            msg="User with one alert cannot make another.",
        )

    @override_settings(MAX_FREE_DOCKET_ALERTS=0, DOCKET_ALERT_RECAP_BONUS=1)
    def test_recap_bonus_raises_the_free_limit(self) -> None:
        """The RECAP bonus adds to the free limit only when it is claimed."""
        up = UserProfileWithParentsFactory()
        self.assertFalse(
            up.can_make_another_alert(),
            msg="Got the bonus without claiming RECAP.",
        )
        self.assertTrue(
            up.can_make_another_alert(recap_installed=True),
            msg="Claiming RECAP did not raise the limit.",
        )
        DocketAlertWithParentsFactory(
            user=up.user, docket__source=Docket.RECAP
        )
        self.assertFalse(
            up.can_make_another_alert(recap_installed=True),
            msg="The bonus allowed more alerts than the raised limit.",
        )

    @override_settings(MAX_FREE_DOCKET_ALERTS=0)
    def test_email_grantlist(self) -> None:
        """Do you get unlimited alerts by email address?"""
        up = UserProfileWithParentsFactory(user__email="juno@free.law")
        self.assertFalse(
            up.unlimited_docket_alerts,
            msg="User has unlimited alerts, but shouldn't.",
        )
        self.assertFalse(
            up.email_grants_unlimited_docket_alerts,
            msg="Grantlist allowed even though email should not be on list.",
        )
        self.assertFalse(
            up.can_make_another_alert(),
            msg="Was able to make alerts even though the max free "
            "alerts was overridden to zero.",
        )
        with self.settings(UNLIMITED_DOCKET_ALERT_EMAIL_DOMAINS=["free.law"]):
            self.assertTrue(
                up.email_grants_unlimited_docket_alerts,
                msg="Grantlist denied even though email should be allowed. ",
            )
            self.assertTrue(
                up.can_make_another_alert(),
                msg="Unable to make an alert even though user's email is "
                "granted unlimited docket alerts",
            )


class AlertSeleniumTest(BaseSeleniumTest):
    fixtures = ["test_court.json"]

    def setUp(self) -> None:
        # Set up some handy variables
        self.async_client = AsyncClient()
        self.alert_params = {
            "query": "q=asdf",
            "name": "dummy alert",
            "rate": "dly",
        }
        UserProfileWithParentsFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
        )
        super().setUp()

    @timeout_decorator.timeout(SELENIUM_TIMEOUT)
    def test_edit_alert(self) -> None:
        """Can we edit the alert and see the message about it being edited?"""
        user = User.objects.get(username="pandora")
        alert = Alert(
            user=user,
            name=self.alert_params["name"],
            query=self.alert_params["query"],
            rate=self.alert_params["rate"],
        )
        alert.save()

        # Pan tries to edit their alert
        url = "{url}{path}?{q}&edit_alert={pk}".format(
            url=self.live_server_url,
            path=reverse("show_results"),
            q=alert.query,
            pk=alert.pk,
        )
        self.browser.get(url)

        # But winds up at the sign in form
        self.assertIn(reverse("sign-in"), self.browser.current_url)

        # So Pan signs in.
        self.browser.find_element(By.ID, "username").send_keys("pandora")
        self.browser.find_element(By.ID, "password").send_keys("password")
        self.browser.find_element(By.ID, "password").submit()

        # And gets redirected to the SERP where they see a notice about their
        # alert being edited.
        self.assert_text_in_node("editing your alert", "body")


class AlertAPITests(ESIndexTestCase, APITestCase):
    """Check that API CRUD operations are working well for search alerts."""

    @classmethod
    def setUpTestData(cls) -> None:
        # Users need a related UserProfile for the alert quota validation.
        cls.user_1 = UserProfileWithParentsFactory().user
        cls.user_2 = UserProfileWithParentsFactory().user

        cls.membership_termination_date = now() + timedelta(days=1)
        # Non-member used to exercise the free-user quota.
        cls.no_member_profile = UserProfileWithParentsFactory()
        cls.user_no_member = cls.no_member_profile.user
        # Legacy member: RT quota 0, other rates quota 5.
        cls.user_legacy_member = UserProfileWithParentsFactory().user
        NeonMembership.objects.create(
            level=NeonMembershipLevel.LEGACY,
            user=cls.user_legacy_member,
            termination_date=cls.membership_termination_date,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )
        # Tier 1 member: RT quota 5, other rates quota 10.
        cls.user_member_tier_1 = UserProfileWithParentsFactory().user
        NeonMembership.objects.create(
            level=NeonMembershipLevel.TIER_1,
            user=cls.user_member_tier_1,
            termination_date=cls.membership_termination_date,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )

    def setUp(self) -> None:
        self.alert_path = reverse("alert-list", kwargs={"version": "v4"})
        self.client = make_client(self.user_1.pk)
        self.client_2 = make_client(self.user_2.pk)
        self.client_no_member = make_client(self.user_no_member.pk)
        self.client_legacy_member = make_client(self.user_legacy_member.pk)
        self.client_member_tier_1 = make_client(self.user_member_tier_1.pk)
        # The alert quota and throttle read cached APIThrottle overrides; start
        # each test with a clean cache so throttle rows don't leak between them.
        clear_tiered_cache()

    def tearDown(self):
        Alert.objects.all().delete()
        clear_tiered_cache()

    async def make_an_alert(
        self,
        client,
        alert_name="testing_name",
        alert_query="q=testing_query&",
        alert_rate="dly",
        alert_type=None,
    ):
        data = {
            "name": alert_name,
            "query": alert_query,
            "rate": alert_rate,
        }
        if alert_type:
            data["alert_type"] = alert_type
        return await client.post(self.alert_path, data, format="json")

    async def test_make_an_alert(self) -> None:
        """Can we make an alert?"""
        # Make a simple search alert
        search_alert = Alert.objects.all()
        response = await self.make_an_alert(self.client)
        self.assertEqual(await search_alert.acount(), 1)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

    async def test_list_users_alerts(self) -> None:
        """Can we list user's own alerts?"""
        # Make two alerts for user_1
        await self.make_an_alert(self.client, alert_name="alert_1")
        await self.make_an_alert(self.client, alert_name="alert_2")

        # Make one alert for user_2
        await self.make_an_alert(self.client_2, alert_name="alert_3")

        # Get the alerts for user_1, should be 2
        response = await self.client.get(self.alert_path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(len(response.json()["results"]), 2)

        # Get the alerts for user_2, should be 1
        response_2 = await self.client_2.get(self.alert_path)
        self.assertEqual(response_2.status_code, HTTPStatus.OK)
        self.assertEqual(len(response_2.json()["results"]), 1)

    def test_delete_alert(self) -> None:
        """Can we delete an alert?

        Avoid users from deleting other users' alerts.
        """
        with self.captureOnCommitCallbacks(execute=True):
            # Make two alerts for user_1
            alert_1 = async_to_sync(self.make_an_alert)(
                self.client,
                alert_name="alert_1",
                alert_query=f"q=testing_query&type={SEARCH_TYPES.ORAL_ARGUMENT}",
            )
            alert_2 = async_to_sync(self.make_an_alert)(
                self.client, alert_name="alert_2"
            )

        search_alert = Alert.objects.all()
        self.assertEqual(search_alert.count(), 2)

        # Confirm alert is indexed in ES
        alert_1_id = alert_1.json()["id"]
        self.assertTrue(
            AudioPercolator.exists(id=alert_1_id),
            msg=f"Alert id: {alert_1.json()['id']} was not indexed.",
        )

        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1.json()["id"], "version": "v4"},
        )

        # Delete the alert for user_1
        response = async_to_sync(self.client.delete)(alert_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NO_CONTENT)
        self.assertEqual(search_alert.count(), 1)

        # Confirm alert was removed from ES
        self.assertFalse(
            AudioPercolator.exists(id=alert_1_id),
            msg=f"Alert id: {alert_1.json()['id']} shouldn't be indexed.",
        )

        alert_2_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_2.json()["id"], "version": "v4"},
        )

        # user_2 tries to delete a user_1 alert, it should fail
        response = async_to_sync(self.client_2.delete)(alert_2_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(search_alert.count(), 1)

    async def test_alert_detail(self) -> None:
        """Can we get the details of an alert?

        Avoid users from getting other users' alerts.
        """
        # Make one alerts for user_1
        alert_1 = await self.make_an_alert(self.client, alert_name="alert_1")
        search_alert = Alert.objects.all()
        self.assertEqual(await search_alert.acount(), 1)
        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1.json()["id"], "version": "v4"},
        )

        # Get the alert detail for user_1
        response = await self.client.get(alert_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["alert_type"], SEARCH_TYPES.OPINION)

        # user_2 tries to get user_1 alert, it should fail
        response = await self.client_2.get(alert_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    def test_alert_update(self) -> None:
        """Can we update an alert?"""
        # Use a member client since the alert is updated to a Real-Time rate,
        # which is only allowed for members.
        client = self.client_member_tier_1
        with self.captureOnCommitCallbacks(execute=True):
            # Make one alert for the member user
            alert_1 = async_to_sync(self.make_an_alert)(
                client,
                alert_name="alert_1",
                alert_query=f"q=testing_query&type={SEARCH_TYPES.ORAL_ARGUMENT}",
            )
        self.assertEqual(
            alert_1.json()["alert_type"], SEARCH_TYPES.ORAL_ARGUMENT
        )
        search_alert = Alert.objects.all()
        self.assertEqual(search_alert.count(), 1)

        # Confirm alert is indexed in ES upon creation.
        doc = AudioPercolator.get(id=alert_1.json()["id"])
        response_str = str(doc.to_dict())
        self.assertIn("'query': 'testing_query'", response_str)
        self.assertEqual(doc.rate, "dly")

        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1.json()["id"], "version": "v4"},
        )

        # Update the alert
        data_updated = {
            "name": "alert_1_updated",
            "query": f"q=testing_2_query&type={SEARCH_TYPES.ORAL_ARGUMENT}",
            "rate": Alert.REAL_TIME,
        }
        with self.captureOnCommitCallbacks(execute=True):
            response = async_to_sync(client.put)(
                alert_1_path_detail, data_updated
            )

        # Check that the alert was updated
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["name"], "alert_1_updated")
        self.assertEqual(response.json()["id"], alert_1.json()["id"])

        # Confirm alert is updated in ES upon update.
        doc = AudioPercolator.get(id=alert_1.json()["id"])
        response_str = str(doc.to_dict())
        self.assertIn("'query': 'testing_2_query'", response_str)
        self.assertEqual(doc.rate, "rt")

    async def test_invalid_alert_type_fail(self) -> None:
        """Does creating an alert for an unsupported type raises an error?"""
        alert_1 = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=testing_query&type={SEARCH_TYPES.PEOPLE}",
        )
        self.assertEqual(
            alert_1.json()["alert_type"][0],
            f"Unsupported alert type: {SEARCH_TYPES.PEOPLE}",
        )
        search_alert = Alert.objects.all()
        self.assertEqual(await search_alert.acount(), 0)

    async def test_can_validate_required_fields(self) -> None:
        # Test creation with missing required fields:
        response = await self.client.post(self.alert_path, {}, format="json")

        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("This field is required.", response.json()["name"])
        self.assertIn("This field is required.", response.json()["query"])
        self.assertIn("This field is required.", response.json()["rate"])

        # Create a valid alert for subsequent update testing:
        alert_1 = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
        )
        alert_1_data = alert_1.json()
        # Try to update an alert using a PUT request with missing required
        # fields:
        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1_data["id"], "version": "v4"},
        )
        data_updated = {"name": "alert_1_updated"}  # Missing query and rate
        response = await self.client.put(alert_1_path_detail, data_updated)

        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("This field is required.", response.json()["query"])
        self.assertIn("This field is required.", response.json()["rate"])

    async def test_can_update_alert_using_patch_request(self) -> None:
        # Create an initial alert for testing:
        alert_1 = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
        )
        alert_1_data = alert_1.json()

        # Verify initial alert state:
        self.assertEqual(alert_1_data["alert_type"], SEARCH_TYPES.OPINION)
        search_alert = Alert.objects.all()
        self.assertEqual(await search_alert.acount(), 1)

        # Construct the detail URL for the alert:
        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1_data["id"], "version": "v4"},
        )

        # Update the alert's name:
        data_updated = {"name": "alert_1_updated"}
        response = await self.client.patch(alert_1_path_detail, data_updated)

        # Check that the alert was updated
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["name"], "alert_1_updated")
        self.assertEqual(response.json()["id"], alert_1_data["id"])

        # Update the alert's rate:
        data_updated = {"rate": "wly"}
        response = await self.client.patch(alert_1_path_detail, data_updated)

        # Verify successful rate update, and that name persists:
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["id"], alert_1_data["id"])
        self.assertEqual(response.json()["name"], "alert_1_updated")
        self.assertEqual(response.json()["rate"], "wly")

    async def test_avoid_saving_match_all_alerts(self) -> None:
        """Confirm that creating/updating a match-all alert query is rejected."""
        # Match all alert fails on creation:
        match_all_alert = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=&type={SEARCH_TYPES.RECAP}",
        )
        self.assertEqual(match_all_alert.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn(
            "You can't create a match-all alert. Please try narrowing your query.",
            match_all_alert.json()["query"],
        )

        # Try validation on update. Create a valid alert first.
        alert_1 = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=testing_query&type={SEARCH_TYPES.RECAP}",
            alert_type=SEARCH_TYPES.RECAP,
        )

        alert_1_data = alert_1.json()
        # Try to update the alert to a match-all query
        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1_data["id"], "version": "v4"},
        )
        data_updated = {
            "name": "alert_1_updated",
            "query": "type=r&order_by=score+desc&",
            "rate": Alert.DAILY,
            "alert_type": SEARCH_TYPES.RECAP,
        }
        response = await self.client.put(
            alert_1_path_detail, data_updated, format="json"
        )

        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn(
            "You can't create a match-all alert. Please try narrowing your query.",
            response.json()["query"],
        )

    async def test_saving_case_only_and_recap_alert(self) -> None:
        """Confirm a case only and both cases and filings alert can be created/updated from the API."""
        test_cases = [SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS]

        for search_type in test_cases:
            with self.subTest(search_type=search_type):
                alert_created = await self.make_an_alert(
                    self.client,
                    alert_name="alert_1",
                    alert_query=f"q=case only &type={SEARCH_TYPES.RECAP}",
                    alert_type=search_type,
                )
                self.assertEqual(alert_created.status_code, HTTPStatus.CREATED)
                alert_created_data = alert_created.json()
                self.assertEqual(alert_created_data["alert_type"], search_type)

        # Try validation on update. Create a RECAP alert first.
        recap_alert = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=RECAP alert &type={SEARCH_TYPES.RECAP}",
            alert_type=SEARCH_TYPES.RECAP,
        )
        alert_alert_data = recap_alert.json()
        # Try to update the alert to a case only alert.
        alert_alert_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_alert_data["id"], "version": "v4"},
        )
        data_updated = {
            "name": "alert_alert_updated",
            "query": "q=recap&type=r&order_by=score+desc&",
            "rate": Alert.DAILY,
            "alert_type": SEARCH_TYPES.DOCKETS,
        }
        response = await self.client.put(
            alert_alert_path_detail, data_updated, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        alert_data = response.json()
        self.assertEqual(alert_data["alert_type"], SEARCH_TYPES.DOCKETS)

    async def test_invalid_recap_alert_type_fails(self) -> None:
        """Confirm that an error is raised if an invalid alert_type is provided for a RECAP search query."""
        # Set a non-RECAP search type for a RECAP alert query.
        test_cases = [SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS]
        for search_type in test_cases:
            with self.subTest(search_type=search_type):
                alert_created = await self.make_an_alert(
                    self.client,
                    alert_name="alert_1",
                    alert_query=f"q=RECAP query &type={search_type}",
                    alert_type=SEARCH_TYPES.OPINION,
                )
                self.assertEqual(
                    alert_created.status_code, HTTPStatus.BAD_REQUEST
                )
                self.assertIn(
                    "The specified alert type is not valid for the given RECAP search query.",
                    alert_created.json()["alert_type"],
                )

    async def test_alert_type_not_provided_for_recap_alert(self) -> None:
        """Confirm that if alert_type is not provided in a RECAP search query, an error is raised."""
        test_cases = [SEARCH_TYPES.DOCKETS, SEARCH_TYPES.RECAP]
        for search_type in test_cases:
            with self.subTest(search_type=search_type):
                alert_created = await self.make_an_alert(
                    self.client,
                    alert_name="alert_1",
                    alert_query=f"q=RECAP query &type={search_type}",
                )
                self.assertEqual(
                    alert_created.status_code, HTTPStatus.BAD_REQUEST
                )
                self.assertIn(
                    "Please provide an alert type for your RECAP search query.",
                    alert_created.json()["alert_type"][0],
                )

    async def test_alert_type_is_ignored_in_non_recap_alerts(self) -> None:
        """Confirm that if alert_type is provided in the request, it is ignored. The alert type is instead determined from the alert’s search query."""
        test_cases = [SEARCH_TYPES.OPINION, SEARCH_TYPES.ORAL_ARGUMENT]
        for search_type in test_cases:
            with self.subTest(search_type=search_type):
                alert_created = await self.make_an_alert(
                    self.client,
                    alert_name="alert_1",
                    alert_query=f"q=RECAP query &type={search_type}",
                    alert_type=SEARCH_TYPES.DOCKETS,
                )
                self.assertEqual(alert_created.status_code, HTTPStatus.CREATED)
                alert_created_data = alert_created.json()
                self.assertEqual(alert_created_data["alert_type"], search_type)

    async def test_disallows_alert_type_change_for_non_recap_alerts(
        self,
    ) -> None:
        """Confirm that an API request that changes the alert_type in a non-recap alert fails."""
        # Create an initial alert for testing:
        alert_1 = await self.make_an_alert(
            self.client,
            alert_name="alert_1",
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
        )
        alert_1_data = alert_1.json()
        # Construct the detail URL for the alert:
        alert_1_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alert_1_data["id"], "version": "v4"},
        )

        # Update the alert's search type:
        data_updated = {
            "query": f"q=testing_query&type={SEARCH_TYPES.ORAL_ARGUMENT}"
        }
        response = await self.client.patch(alert_1_path_detail, data_updated)

        # Check that the alert_type change request fails.
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn(
            "You cannot change alert_type once set",
            response.json()["alert_type"][0],
        )

    async def test_alert_type_change_for_recap_alerts(self) -> None:
        """Confirm that an API request that changes the alert_type in a recap alert succeeds."""
        test_cases = {
            SEARCH_TYPES.DOCKETS: SEARCH_TYPES.RECAP,
            SEARCH_TYPES.RECAP: SEARCH_TYPES.DOCKETS,
        }
        for search_type, search_type_target in test_cases.items():
            with self.subTest(search_type=search_type):
                # Create an initial alert for testing:
                alert_1 = await self.make_an_alert(
                    self.client,
                    alert_name="alert_1",
                    alert_query=f"q=testing_query&type={search_type}",
                    alert_type=search_type,
                )
                alert_1_data = alert_1.json()
                # Construct the detail URL for the alert:
                alert_1_path_detail = reverse(
                    "alert-detail",
                    kwargs={"pk": alert_1_data["id"], "version": "v4"},
                )

                # Update the alert's search type:
                data_updated = {
                    "query": f"q=testing_query&type={search_type_target}",
                    "alert_type": search_type_target,
                }
                response = await self.client.patch(
                    alert_1_path_detail, data_updated
                )

                # Check that the alert_type change succeeds.
                self.assertEqual(response.status_code, HTTPStatus.OK)
                self.assertEqual(
                    response.json()["alert_type"], search_type_target
                )

    async def test_non_member_rt_alert_rejected(self) -> None:
        """Non-members cannot create Real-Time alerts through the API."""
        response = await self.make_an_alert(
            self.client_no_member,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
            alert_rate=Alert.REAL_TIME,
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        self.assertIn(
            "You must be a member to create Real Time alerts.",
            response.json()["detail"],
        )
        self.assertEqual(
            await Alert.objects.filter(user=self.user_no_member).acount(), 0
        )

    async def test_member_can_create_rt_non_recap_alert(self) -> None:
        """Members can create Real-Time non-RECAP alerts through the API."""
        response = await self.make_an_alert(
            self.client_member_tier_1,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
            alert_rate=Alert.REAL_TIME,
        )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(
            await Alert.objects.filter(user=self.user_member_tier_1).acount(),
            1,
        )

    async def test_unlimited_flag_user_can_create_rt_recap_alert(self) -> None:
        """A non-member with the unlimited alerts flag bypasses the membership and quota restrictions, including for RECAP Real-Time alerts."""
        self.no_member_profile.unlimited_docket_alerts = True
        await self.no_member_profile.asave()

        response = await self.make_an_alert(
            self.client_no_member,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.RECAP}",
            alert_rate=Alert.REAL_TIME,
            alert_type=SEARCH_TYPES.RECAP,
        )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(response.json()["alert_type"], SEARCH_TYPES.RECAP)

    async def test_free_user_recap_quota_exceeded(self) -> None:
        """Free users are limited to 5 RECAP/DOCKETS alerts for non-RT rates."""
        # Fill the quota with 5 DOCKETS DAILY alerts.
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_no_member,
            rate=Alert.DAILY,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        # The 6th RECAP/DOCKETS alert is rejected.
        response = await self.make_an_alert(
            self.client_no_member,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.RECAP}",
            alert_rate=Alert.DAILY,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        self.assertIn(
            "To create more than 5 alerts", response.json()["detail"]
        )
        self.assertEqual(
            await Alert.objects.filter(user=self.user_no_member).acount(), 5
        )

    async def test_non_recap_alerts_dont_count_toward_quota(self) -> None:
        """Non-RECAP alerts are not subject to the RECAP quota, so a free user can create more than 5 of them."""
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_no_member,
            rate=Alert.DAILY,
            alert_type=SEARCH_TYPES.OPINION,
        )
        response = await self.make_an_alert(
            self.client_no_member,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
            alert_rate=Alert.DAILY,
        )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(
            await Alert.objects.filter(user=self.user_no_member).acount(), 6
        )

    async def test_legacy_member_recap_rt_rejected(self) -> None:
        """Legacy members have a RECAP Real-Time quota of 0, so their first RECAP RT alert is rejected with the legacy help message."""
        response = await self.make_an_alert(
            self.client_legacy_member,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.RECAP}",
            alert_rate=Alert.REAL_TIME,
            alert_type=SEARCH_TYPES.RECAP,
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        detail = response.json()["detail"]
        # Legacy members can't upgrade online, so they're routed to the help
        # page rather than the Neon upgrade flow that 404s for them (#7136).
        self.assertIn(
            "You've used all of the alerts included with your legacy membership.",
            detail,
        )
        self.assertIn(LEGACY_MEMBERSHIP_HELP_URL, detail)
        neon_id = await sync_to_async(
            lambda: self.user_legacy_member.membership.neon_id  # pyrefly:ignore[missing-attribute]
        )()
        self.assertNotIn(
            f"https://donate.free.law/constituent/memberships/upgrade/{neon_id}",
            detail,
        )
        self.assertEqual(
            await Alert.objects.filter(user=self.user_legacy_member).acount(),
            0,
        )

    async def test_member_recap_rt_quota_exceeded(self) -> None:
        """Tier 1 members have a RECAP Real-Time quota of 5; the 6th RECAP RT alert is rejected."""
        await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_member_tier_1,
            rate=Alert.REAL_TIME,
            alert_type=SEARCH_TYPES.DOCKETS,
        )
        response = await self.make_an_alert(
            self.client_member_tier_1,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.RECAP}",
            alert_rate=Alert.REAL_TIME,
            alert_type=SEARCH_TYPES.RECAP,
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        self.assertIn(
            "You've used all of the alerts included with your membership.",
            response.json()["detail"],
        )
        self.assertEqual(
            await Alert.objects.filter(user=self.user_member_tier_1).acount(),
            5,
        )

    async def test_editing_alert_at_quota_excludes_itself(self) -> None:
        """A user at their quota can still edit an existing RECAP alert, since the alert being edited is excluded from the quota count."""
        # Fill the free user's non-RT quota with 5 DOCKETS DAILY alerts.
        alerts = await sync_to_async(AlertFactory.create_batch)(
            5,
            user=self.user_no_member,
            rate=Alert.DAILY,
            alert_type=SEARCH_TYPES.DOCKETS,
            query="q=testing_query&type=r",
        )
        alert_path_detail = reverse(
            "alert-detail",
            kwargs={"pk": alerts[0].pk, "version": "v4"},
        )
        # Editing an existing alert while at the quota succeeds because the
        # alert being edited is excluded from the count.
        data_updated = {
            "name": "edited_name",
            "query": "q=testing_query&type=r",
            "rate": Alert.DAILY,
            "alert_type": SEARCH_TYPES.DOCKETS,
        }
        response = await self.client_no_member.put(
            alert_path_detail, data_updated, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["name"], "edited_name")

    async def test_alert_frequency_estimation_included_on_success(
        self,
    ) -> None:
        """A successful alert creation includes the alert frequency estimation for the last 100 days in the response."""
        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(250, 0),
        ):
            response = await self.make_an_alert(
                self.client,
                alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
            )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(response.json()["estimated_hits"], 250)

    async def test_alert_rejected_when_query_too_broad(self) -> None:
        """An alert whose query averages more than MAX_ALERT_RESULTS_PER_DAY hits per day is rejected, and the estimation is surfaced under the same response key."""
        # 3500 hits / 100 days = 35 hits per day, above the limit of 30.
        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(3500, 0),
        ):
            response = await self.make_an_alert(
                self.client,
                alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
            )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        # estimated_hits is returned as an integer, matching the success
        # response, rather than a list of stringified errors.
        self.assertEqual(response.json()["estimated_hits"], 3500)
        self.assertIn("results per day", response.json()["detail"])
        self.assertEqual(await Alert.objects.all().acount(), 0)

    async def test_alert_rejected_when_query_is_invalid(self) -> None:
        """An alert whose query can't be validated by SearchForm (so the estimation can't be computed) is rejected with a 400 instead of being silently created."""
        # cited_gt expects a whole number; "foo" makes SearchForm invalid, so
        # get_alert_estimation_count returns None.
        response = await self.make_an_alert(
            self.client,
            alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}&cited_gt=foo",
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("invalid", str(response.json()["query"]))
        self.assertEqual(await Alert.objects.all().acount(), 0)

    async def test_alert_rejected_when_query_cant_be_built(self) -> None:
        """An alert whose query passes SearchForm but can't be built into an ES query (e.g. unbalanced parentheses) is rejected with a 400 carrying the specific reason, instead of being silently created."""
        response = await self.make_an_alert(
            self.client,
            alert_query=f"q=(testing_query&type={SEARCH_TYPES.OPINION}",
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("unbalanced parentheses", str(response.json()["detail"]))
        self.assertEqual(await Alert.objects.all().acount(), 0)

    async def test_alert_frequency_not_estimated_on_name_only_patch(
        self,
    ) -> None:
        """The estimation only runs when the query is being set; a name-only update doesn't re-run it."""
        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(100, 0),
        ) as mock_estimation:
            alert = await self.make_an_alert(
                self.client,
                alert_query=f"q=testing_query&type={SEARCH_TYPES.OPINION}",
            )
            self.assertEqual(alert.status_code, HTTPStatus.CREATED)
            self.assertEqual(mock_estimation.call_count, 1)

            alert_path_detail = reverse(
                "alert-detail",
                kwargs={"pk": alert.json()["id"], "version": "v4"},
            )
            response = await self.client.patch(
                alert_path_detail, {"name": "edited_name"}
            )
            self.assertEqual(response.status_code, HTTPStatus.OK)
            # The estimation wasn't run again on the name-only update.
            self.assertEqual(mock_estimation.call_count, 1)
            self.assertNotIn("estimated_hits", response.json())

    def test_alert_frequency_estimation_real_query(self) -> None:
        """The estimation is computed from the alert query against ES and returned in the response."""
        mock_date = timezone.localtime(now()).replace(day=1, hour=5)
        with (
            time_machine.travel(mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            opinion = OpinionWithParentsFactory.create(
                cluster__precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                cluster__case_name="Frequency API Test O",
                cluster__date_filed=now().date(),
                plain_text="Lorem dolor",
            )

        with time_machine.travel(mock_date, tick=False):
            response = async_to_sync(self.make_an_alert)(
                self.client,
                alert_query=f"q=Frequency API Test O&type={SEARCH_TYPES.OPINION}",
            )
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(response.json()["estimated_hits"], 1)

        opinion.cluster.delete()

    async def test_commercial_agreement_bypasses_alert_quota(self) -> None:
        """A user with a commercial agreement (an ALERTS APIThrottle) bypasses the membership/non-member alert quota and can create more than the free limit of 5 RECAP/DOCKETS alerts."""
        commercial_user = (
            await sync_to_async(UserProfileWithParentsFactory)()
        ).user
        # Generous rate so the throttle itself doesn't block the 6 creates.
        await sync_to_async(APIThrottleFactory)(
            user=commercial_user,
            throttle_type=ThrottleType.ALERTS,
            rate="100/min",
        )
        await sync_to_async(clear_tiered_cache)()
        client = await sync_to_async(make_client)(commercial_user.pk)

        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(0, 0),
        ):
            # Create 6 DOCKETS alerts, one past the free quota of 5.
            for i in range(6):
                response = await self.make_an_alert(
                    client,
                    alert_name=f"commercial_alert_{i}",
                    alert_query="q=testing_query&type=r",
                    alert_type=SEARCH_TYPES.DOCKETS,
                )
                self.assertEqual(
                    response.status_code,
                    HTTPStatus.CREATED,
                    msg=f"Alert {i} should have been created.",
                )
        self.assertEqual(
            await Alert.objects.filter(user=commercial_user).acount(), 6
        )

    async def test_commercial_alert_throttle_rate_limits(self) -> None:
        """A commercial user's alert creation is rate-limited by their configured ALERTS throttle."""
        commercial_user = (
            await sync_to_async(UserProfileWithParentsFactory)()
        ).user
        await sync_to_async(APIThrottleFactory)(
            user=commercial_user,
            throttle_type=ThrottleType.ALERTS,
            rate="2/min",
        )
        await sync_to_async(clear_tiered_cache)()
        client = await sync_to_async(make_client)(commercial_user.pk)

        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(0, 0),
        ):
            # The first two requests fit within the 2/min alert throttle.
            for i in range(2):
                response = await self.make_an_alert(
                    client,
                    alert_name=f"throttled_alert_{i}",
                    alert_query="q=testing_query&type=r",
                    alert_type=SEARCH_TYPES.DOCKETS,
                )
                self.assertEqual(response.status_code, HTTPStatus.CREATED)

            # The third request exceeds the alert throttle.
            response = await self.make_an_alert(
                client,
                alert_name="throttled_alert_2",
                alert_query="q=testing_query&type=r",
                alert_type=SEARCH_TYPES.DOCKETS,
            )
            self.assertEqual(
                response.status_code, HTTPStatus.TOO_MANY_REQUESTS
            )
        self.assertEqual(
            await Alert.objects.filter(user=commercial_user).acount(), 2
        )

    async def test_commercial_writes_bypass_global_user_throttle(
        self,
    ) -> None:
        """Commercial alert writes run at the AlertThrottle rate, not the global per-user API throttle.

        The user gets a deliberately tight global API throttle (3/min) on top
        of a generous ALERTS throttle (100/min). Without the per-method
        routing in ``SearchAlertViewSet.get_throttles``, the 4th write would be
        rejected by the global 3/min throttle; with it, only the AlertThrottle
        applies, so all writes succeed.
        """
        commercial_user = (
            await sync_to_async(UserProfileWithParentsFactory)()
        ).user
        # A tight global API throttle that would block writes if it applied.
        await sync_to_async(APIThrottleFactory)(
            user=commercial_user,
            throttle_type=ThrottleType.API,
            rate="3/min",
        )
        # A generous commercial alert throttle.
        await sync_to_async(APIThrottleFactory)(
            user=commercial_user,
            throttle_type=ThrottleType.ALERTS,
            rate="100/min",
        )
        await sync_to_async(clear_tiered_cache)()
        client = await sync_to_async(make_client)(commercial_user.pk)

        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(0, 0),
        ):
            # Five writes, well past the global 3/min throttle.
            for i in range(5):
                response = await self.make_an_alert(
                    client,
                    alert_name=f"bypass_alert_{i}",
                    alert_query="q=testing_query&type=r",
                    alert_type=SEARCH_TYPES.DOCKETS,
                )
                self.assertEqual(
                    response.status_code,
                    HTTPStatus.CREATED,
                    msg=f"Alert {i} should not be blocked by the global "
                    "user throttle.",
                )
        self.assertEqual(
            await Alert.objects.filter(user=commercial_user).acount(), 5
        )

    async def test_non_commercial_writes_keep_global_user_throttle(
        self,
    ) -> None:
        """Non-commercial users are still bound by the global per-user API throttle on the alerts endpoint (the endpoint isn't left unthrottled).

        With a tight 3/min global throttle and no ALERTS override, the 4th
        write is rejected.
        """
        regular_user = (
            await sync_to_async(UserProfileWithParentsFactory)()
        ).user
        await sync_to_async(APIThrottleFactory)(
            user=regular_user,
            throttle_type=ThrottleType.API,
            rate="3/min",
        )
        await sync_to_async(clear_tiered_cache)()
        client = await sync_to_async(make_client)(regular_user.pk)

        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(0, 0),
        ):
            # The first three writes fit within the global 3/min throttle.
            for i in range(3):
                response = await self.make_an_alert(
                    client,
                    alert_name=f"regular_alert_{i}",
                    alert_query="q=testing_query&type=r",
                    alert_type=SEARCH_TYPES.DOCKETS,
                )
                self.assertEqual(response.status_code, HTTPStatus.CREATED)

            # The fourth write exceeds the global throttle.
            response = await self.make_an_alert(
                client,
                alert_name="regular_alert_3",
                alert_query="q=testing_query&type=r",
                alert_type=SEARCH_TYPES.DOCKETS,
            )
            self.assertEqual(
                response.status_code, HTTPStatus.TOO_MANY_REQUESTS
            )

    async def test_commercial_reads_do_not_consume_write_budget(
        self,
    ) -> None:
        """A commercial user's reads use the global throttle, not the AlertThrottle, so polling their alert list neither gets rejected by the alert rate nor consumes their alert-write budget."""
        commercial_user = (
            await sync_to_async(UserProfileWithParentsFactory)()
        ).user
        # A tight alert throttle: if reads counted against it, the GETs below
        # would 429 and/or starve the writes.
        await sync_to_async(APIThrottleFactory)(
            user=commercial_user,
            throttle_type=ThrottleType.ALERTS,
            rate="2/min",
        )
        await sync_to_async(clear_tiered_cache)()
        client = await sync_to_async(make_client)(commercial_user.pk)

        # Five list reads, more than the 2/min alert rate; none are throttled
        # because reads fall back to the generous global user throttle.
        for _ in range(5):
            response = await client.get(self.alert_path)
            self.assertEqual(response.status_code, HTTPStatus.OK)

        with mock.patch(
            "cl.alerts.api_serializers.get_alert_estimation_count",
            return_value=(0, 0),
        ):
            # The full 2/min write budget is still available after the reads.
            for i in range(2):
                response = await self.make_an_alert(
                    client,
                    alert_name=f"read_budget_alert_{i}",
                    alert_query="q=testing_query&type=r",
                    alert_type=SEARCH_TYPES.DOCKETS,
                )
                self.assertEqual(response.status_code, HTTPStatus.CREATED)
        self.assertEqual(
            await Alert.objects.filter(user=commercial_user).acount(), 2
        )


@mock.patch("cl.search.tasks.percolator_alerts_models_supported", new=[Audio])
class SearchAlertsWebhooksTest(
    ESIndexTestCase, TestCase, SearchAlertsAssertions
):
    """Test Search Alerts Webhooks."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("alerts.Alert")
        cls.rebuild_index("search.OpinionCluster")
        cls.user_profile = UserProfileWithParentsFactory()
        cls.user_profile_1 = UserProfileWithParentsFactory()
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
            version=2,
        )
        cls.webhook_enabled_1 = WebhookFactory(
            user=cls.user_profile_1.user,
            event_type=WebhookEventType.SEARCH_ALERT,
            url="https://example.com/",
            enabled=True,
        )
        with cls.captureOnCommitCallbacks(execute=True):
            cls.search_alert_oa = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA",
                query="type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.user_profile_2 = UserProfileWithParentsFactory()
            cls.webhook_disabled = WebhookFactory(
                user=cls.user_profile_2.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=False,
            )
            cls.user_profile_3 = UserProfileWithParentsFactory(
                user__email="test_3@email.com"
            )
            cls.webhook_user_3 = WebhookFactory(
                user=cls.user_profile_3.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
                version=1,
            )

        cls.c1 = CourtFactory(
            id="canb", jurisdiction="I", citation_string="Bankr. C.D. Cal."
        )
        cls.person_1 = PersonFactory.create(
            gender="m",
        )
        cls.pt_tz = pytz.timezone(settings.TIME_ZONE)
        cls.day_before_date_filed = cls.pt_tz.localize(
            datetime(2025, 2, 28, 13, 30, 0)
        )
        cls.current_day_date_filed = cls.pt_tz.localize(
            datetime(2025, 3, 1, 1, 30, 0)
        )
        cls.mock_date = cls.pt_tz.localize(datetime(2025, 3, 1, 2, 30, 0))
        with (
            mock.patch(
                "cl.search.tasks.percolator_alerts_models_supported",
                new=[Audio],
            ),
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(cls.mock_date, tick=False),
            cls.captureOnCommitCallbacks(execute=True),
            mock.patch(
                "cl.scrapers.tasks.microservice",
                side_effect=lambda *args, **kwargs: MockResponse(200, b"10"),
            ),
            mock.patch(
                "cl.lib.es_signal_processor.allow_es_audio_indexing",
                side_effect=lambda x, y: True,
            ),
        ):
            cls.dly_oral_argument = AudioWithParentsFactory.create(
                case_name="Dly Test OA",
                docket__date_argued=now() - timedelta(hours=5),
            )

    def test_alert_frequency_estimation(self):
        """Test alert frequency ES API endpoint for Opinion Alerts."""
        search_params = {
            "type": SEARCH_TYPES.OPINION,
            "q": "Frequency Test O",
        }
        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "3", "day_count": "100"}
            ),
            search_params,
        )
        self.assertEqual(r.json()["count"], 0)

        mock_date = timezone.localtime(now()).replace(day=1, hour=5)
        with (
            time_machine.travel(mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            frequency_o = OpinionWithParentsFactory.create(
                cluster__precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                cluster__case_name="Frequency Test O",
                cluster__date_filed=now().date(),
                plain_text="Lorem dolor",
            )

        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "3", "day_count": "100"}
            ),
            search_params,
        )
        self.assertEqual(r.json()["count"], 1)

        frequency_o.cluster.delete()

    def test_long_alert_subjects_truncation(self):
        """Test long alert subjects get truncated below 935 characters."""
        alerts_hits = []
        for i in range(15):
            alert: Alert = AlertFactory.create(
                name="Lorem ipsum dolor sit amet, consectetur adipiscing elit. Mauris aliquet ut."
            )
            alerts_hits.append((alert, "", [], 1))

        subject = build_alert_email_subject(alerts_hits)
        self.assertEqual(len(subject), 934)
        self.assertIn("...", subject)


class PrayAndPayAlertsWebhooksTest(TestCase):
    """Test Pray and Pay Webhooks.

    Integration tests for pray-and-pay webhook functionality. These tests
    verify the complete signal flow:
    1. Create prayers for a RECAP document (is_available=False)
    2. Set RECAPDocument.is_available = True (triggers signal)
    3. Signal calls send_prayer_emails()
    4. send_prayer_emails() updates prayers to GRANTED and sends webhooks

    The webhook payload structure:
    {
      "webhook": {...},
      "payload": {
        "id": 1234,                    // Prayer ID
        "date_created": "2025-04-16T21:24:18.879312-07:00",
        "status": 2,                   // Prayer.GRANTED
        "recap_document": 436149610,   // RECAPDocument ID
        "user": 456                    // User ID
      }
    }
    """

    @classmethod
    def setUpTestData(cls):
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.user_profile = UserProfileWithParentsFactory()

        # Create webhook for PRAY_AND_PAY event type (v1)
        cls.webhook_v1_enabled = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.PRAY_AND_PAY,
            url="https://example.com/",
            enabled=True,
            version=1,
        )

        # Create user with v2 webhook
        cls.user_profile_2 = UserProfileWithParentsFactory()
        cls.webhook_v2_enabled = WebhookFactory(
            user=cls.user_profile_2.user,
            event_type=WebhookEventType.PRAY_AND_PAY,
            url="https://example.com/",
            enabled=True,
            version=2,
        )

        # Create user with disabled webhook
        cls.user_profile_3 = UserProfileWithParentsFactory()
        cls.webhook_disabled = WebhookFactory(
            user=cls.user_profile_3.user,
            event_type=WebhookEventType.PRAY_AND_PAY,
            url="https://example.com/",
            enabled=False,
        )

    def test_send_pray_and_pay_webhooks_v1_and_v2(self):
        """Can we send pray-and-pay webhooks when a document becomes available?

        Integration test that verifies the complete flow:
        1. Create prayers for unavailable document
        2. Make document available (triggers signal)
        3. Prayers are granted and webhooks sent
        """
        # Create unavailable RECAP document
        de = DocketEntryFactory(docket__court=self.court, entry_number=1)
        rd = RECAPDocumentFactory(
            docket_entry=de,
            document_number=1,
            is_available=False,
        )

        # Create WAITING prayers for both users
        prayer_v1 = PrayerFactory(
            user=self.user_profile.user,
            recap_document=rd,
            status=Prayer.WAITING,
        )
        prayer_v2 = PrayerFactory(
            user=self.user_profile_2.user,
            recap_document=rd,
            status=Prayer.WAITING,
        )

        # Verify prayers start as WAITING
        self.assertEqual(prayer_v1.status, Prayer.WAITING)
        self.assertEqual(prayer_v2.status, Prayer.WAITING)

        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            # Trigger the signal by making document available
            rd.is_available = True
            rd.save()

        # Refresh prayers from database
        prayer_v1.refresh_from_db()
        prayer_v2.refresh_from_db()

        # Verify prayers are now GRANTED
        self.assertEqual(prayer_v1.status, Prayer.GRANTED)
        self.assertEqual(prayer_v2.status, Prayer.GRANTED)

        # Two webhook events (v1, v2) should be triggered
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 2)

        # Verify both users received webhooks
        webhook_users = {event.webhook.user for event in webhook_events}
        self.assertEqual(
            webhook_users,
            {self.user_profile.user, self.user_profile_2.user},
        )

        # Validate payload structure
        for event in webhook_events:
            content = event.content
            self.assertEqual(
                content["webhook"]["event_type"],
                WebhookEventType.PRAY_AND_PAY,
            )
            self.assertEqual(content["payload"]["status"], Prayer.GRANTED)
            self.assertEqual(content["payload"]["recap_document"], rd.id)
            self.assertIn(
                content["payload"]["id"], [prayer_v1.id, prayer_v2.id]
            )

        # Confirm webhooks for V1 and V2 are properly triggered
        webhook_versions = {
            event.content["webhook"]["version"] for event in webhook_events
        }
        self.assertEqual(webhook_versions, {1, 2})

    def test_pray_and_pay_webhook_payload_fields(self):
        """Test detailed field validation for pray-and-pay webhooks.

        Verifies the payload matches the expected structure through the
        complete signal flow.
        """
        # Create unavailable document and waiting prayer
        de = DocketEntryFactory(docket__court=self.court, entry_number=2)
        rd = RECAPDocumentFactory(
            docket_entry=de,
            document_number=2,
            is_available=False,
        )

        prayer = PrayerFactory(
            user=self.user_profile.user,
            recap_document=rd,
            status=Prayer.WAITING,
        )

        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            # Trigger signal by making document available
            rd.is_available = True
            rd.save()

        webhook_event = WebhookEvent.objects.first()
        content = webhook_event.content
        payload = content["payload"]

        # Validate all required fields are present
        self.assertIn("id", payload)
        self.assertIn("date_created", payload)
        self.assertIn("status", payload)
        self.assertIn("recap_document", payload)

        # Validate field values
        self.assertEqual(payload["id"], prayer.id)
        self.assertEqual(payload["status"], Prayer.GRANTED)
        self.assertEqual(payload["recap_document"], rd.id)

        # Validate webhook metadata
        self.assertEqual(
            content["webhook"]["event_type"],
            WebhookEventType.PRAY_AND_PAY,
        )

    def test_pray_and_pay_webhook_only_granted_status(self):
        """Test that webhooks are only sent when prayers are granted.

        Documents that are already available should not trigger webhooks
        when prayers are created.
        """
        # Create document that's already available
        de = DocketEntryFactory(docket__court=self.court, entry_number=3)
        rd = RECAPDocumentFactory(
            docket_entry=de,
            document_number=3,
            is_available=True,  # Already available
        )

        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            # Create a WAITING prayer (shouldn't create webhook)
            PrayerFactory(
                user=self.user_profile.user,
                recap_document=rd,
                status=Prayer.WAITING,
            )

            # Update same document again (should not trigger since already available)
            rd.description = "Updated description"
            rd.save()

        # No webhook events should be created
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 0)

    def test_pray_and_pay_webhook_disabled(self):
        """Verify that webhooks are not sent to disabled webhook endpoints."""
        # Create unavailable document
        de = DocketEntryFactory(docket__court=self.court, entry_number=4)
        rd = RECAPDocumentFactory(
            docket_entry=de,
            document_number=4,
            is_available=False,
        )

        # Create prayer for user with disabled webhook
        prayer = PrayerFactory(
            user=self.user_profile_3.user,
            recap_document=rd,
            status=Prayer.WAITING,
        )

        initial_count = WebhookEvent.objects.filter(
            webhook=self.webhook_disabled
        ).count()

        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            # Trigger signal by making document available
            rd.is_available = True
            rd.save()

        # Verify prayer was granted (email sent)
        prayer.refresh_from_db()
        self.assertEqual(prayer.status, Prayer.GRANTED)

        # No webhook event should be created for disabled webhook
        final_count = WebhookEvent.objects.filter(
            webhook=self.webhook_disabled
        ).count()
        self.assertEqual(
            final_count,
            initial_count,
            msg="Webhook event should not be created for disabled webhook.",
        )

    def test_is_match_all_query(self):
        """Confirm is_match_all_query correctly detects match-all or non-match-all queries based on the input query string."""
        test_cases = {
            "type=o&docket_number=&order_by=score+desc&stat_Published=": True,
            "type=r&order_by=score+desc&": True,
            "type=r&q=&order_by=score+desc&": True,
            "filter=": True,
            "type=r": True,
            "type=o&order_by=score+desc&q=    ": True,
            "order_by=score+desc": True,
            "": True,
            "q=People%20v%20Martinez&type=o&order_by=score%20desc&stat_Published=on": False,
            "type=oa&docket_number=19-1010&order_by=score+desc&": False,
            "type=oa&docket_number=19-1010&order_by=score+desc&stat_Published=": False,
            "q=hello": False,
            "filter=value": False,
            "&highlight=on&semantic=true": True,
        }

        for query_string, expected in test_cases.items():
            with self.subTest(query_string=query_string):
                self.assertEqual(is_match_all_query(query_string), expected)

    def test_clean_query_raises_validation_error_for_match_all(self):
        """Confirm CreateAlertForm.clean_query raises ValidationError when the query is a match-all query."""
        test_user = UserProfileWithParentsFactory()
        form = CreateAlertForm(
            data={
                "name": "Test Alert",
                "query": "type=r&order_by=score+desc",
                "rate": Alert.DAILY,
                "alert_type": SEARCH_TYPES.RECAP,
            },
            user=test_user.user,
        )
        is_valid = form.is_valid()
        self.assertFalse(is_valid)
        self.assertIn("query", form.errors)
        self.assertIn(
            "You can't create a match-all alert. Please try narrowing your query.",
            form.errors["query"],
        )


class DocketAlertAPITests(APITestCase):
    """Check that API CRUD operations are working well for docket alerts."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user_1 = UserFactory()
        cls.user_2 = UserFactory()

        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(
            case_name="BARTON v. State Board for Rodgers Educator Certification",
            docket_number_core="0600078",
            docket_number="No. 06-11-00078-CV",
            court=cls.court,
        )
        cls.docket_1 = DocketFactory(
            case_name="Young v. State",
            docket_number_core="7101462",
            docket_number="No. 07-11-1462-CR",
            court=cls.court,
        )

    def setUp(self) -> None:
        self.docket_alert_path = reverse(
            "docket-alert-list", kwargs={"version": "v3"}
        )
        self.client = make_client(self.user_1.pk)
        self.client_2 = make_client(self.user_2.pk)

    def tearDown(cls):
        DocketAlert.objects.all().delete()

    async def make_a_docket_alert(
        self,
        client,
        docket_pk=None,
    ):
        docket_id = self.docket.id
        if docket_pk:
            docket_id = docket_pk

        data = {
            "docket": docket_id,
        }
        return await client.post(self.docket_alert_path, data, format="json")

    async def test_make_a_docket_alert(self) -> None:
        """Can we make a docket alert?"""
        # Make a simple docket alert
        docket_alert = DocketAlert.objects.all()
        ten_days_ahead = now() + timedelta(days=10)
        with time_machine.travel(ten_days_ahead, tick=False):
            response = await self.make_a_docket_alert(self.client)
        docket_alert_first = await docket_alert.afirst()
        self.assertEqual(docket_alert_first.date_modified, ten_days_ahead)  # type: ignore[union-attr]
        self.assertEqual(await docket_alert.acount(), 1)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

    async def test_list_users_docket_alerts(self) -> None:
        """Can we list user's own alerts?"""
        # Make two docket alerts for user_1
        await self.make_a_docket_alert(self.client)
        await self.make_a_docket_alert(self.client, docket_pk=self.docket_1.id)

        # Make one docket alert for user_2
        await self.make_a_docket_alert(self.client_2)

        # Get the docket alerts for user_1, should be 2
        response = await self.client.get(self.docket_alert_path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["count"], 2)

        # Get the docket alerts for user_2, should be 1
        response_2 = await self.client_2.get(self.docket_alert_path)
        self.assertEqual(response_2.status_code, HTTPStatus.OK)
        self.assertEqual(response_2.json()["count"], 1)

    async def test_delete_docket_alert(self) -> None:
        """Can we delete an docket alert?

        Avoid users from deleting other users' docket alerts.
        """
        # Make two docket alerts for user_1
        docket_alert_1 = await self.make_a_docket_alert(self.client)
        docket_alert_2 = await self.make_a_docket_alert(
            self.client, docket_pk=self.docket_1.id
        )

        docket_alert = DocketAlert.objects.all()
        self.assertEqual(await docket_alert.acount(), 2)

        docket_alert_1_path_detail = reverse(
            "docket-alert-detail",
            kwargs={"pk": docket_alert_1.json()["id"], "version": "v3"},
        )

        # Delete the docket_alert for user_1
        response = await self.client.delete(docket_alert_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NO_CONTENT)
        self.assertEqual(await docket_alert.acount(), 1)

        docket_alert_2_path_detail = reverse(
            "docket-alert-detail",
            kwargs={"pk": docket_alert_2.json()["id"], "version": "v3"},
        )

        # user_2 tries to delete a user_1 docket alert, it should fail
        response = await self.client_2.delete(docket_alert_2_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(await docket_alert.acount(), 1)

    async def test_docket_alert_detail(self) -> None:
        """Can we get the details of a docket alert?

        Avoid users from getting other users' docket alerts.
        """
        # Make one docket alert for user_1
        docket_alert_1 = await self.make_a_docket_alert(self.client)
        docket_alert = DocketAlert.objects.all()
        self.assertEqual(await docket_alert.acount(), 1)
        docket_alert_1_path_detail = reverse(
            "docket-alert-detail",
            kwargs={"pk": docket_alert_1.json()["id"], "version": "v3"},
        )

        # Get the docket alert detail for user_1
        response = await self.client.get(docket_alert_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # user_2 tries to get user_1 docket alert, it should fail
        response = await self.client_2.get(docket_alert_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    async def test_docket_alert_update(self) -> None:
        """Can we update a docket alert?"""
        # Make one alerts for user_1
        docket_alert_1 = await self.make_a_docket_alert(self.client)
        docket_alert = DocketAlert.objects.all()
        self.assertEqual(await docket_alert.acount(), 1)
        docket_alert_first = await docket_alert.afirst()
        self.assertEqual(
            docket_alert_first.alert_type,  # type: ignore[union-attr]
            DocketAlert.SUBSCRIPTION,
        )
        docket_alert_1_path_detail = reverse(
            "docket-alert-detail",
            kwargs={"pk": docket_alert_1.json()["id"], "version": "v3"},
        )

        # Update the docket alert
        data_updated = {
            "docket": self.docket.pk,
            "alert_type": DocketAlert.UNSUBSCRIPTION,
        }

        ten_days_ahead = now() + timedelta(days=10)
        with time_machine.travel(ten_days_ahead, tick=False):
            response = await self.client.put(
                docket_alert_1_path_detail, data_updated
            )

        # Confirm date_modified is updated on put method
        docket_alert_first = await docket_alert.afirst()
        self.assertEqual(docket_alert_first.date_modified, ten_days_ahead)  # type: ignore[union-attr]

        # Check that the alert was updated
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(
            response.json()["alert_type"], DocketAlert.UNSUBSCRIPTION
        )
        self.assertEqual(response.json()["id"], docket_alert_1.json()["id"])

    async def test_docket_alert_patch(self) -> None:
        """Can we update a docket alert?"""
        # Make one alerts for user_1
        docket_alert_1 = await self.make_a_docket_alert(self.client)
        docket_alert = DocketAlert.objects.all()
        self.assertEqual(await docket_alert.acount(), 1)
        docket_alert_first = await docket_alert.afirst()
        self.assertEqual(
            docket_alert_first.alert_type,  # type: ignore[union-attr]
            DocketAlert.SUBSCRIPTION,
        )
        docket_alert_1_path_detail = reverse(
            "docket-alert-detail",
            kwargs={"pk": docket_alert_1.json()["id"], "version": "v3"},
        )

        # Update the docket alert
        data_updated = {
            "alert_type": DocketAlert.UNSUBSCRIPTION,
        }

        ten_days_ahead = now() + timedelta(days=10)
        with time_machine.travel(ten_days_ahead, tick=False):
            response = await self.client.patch(
                docket_alert_1_path_detail, data_updated
            )

        # Confirm date_modified is updated on patch method
        docket_alert_first = await docket_alert.afirst()
        self.assertEqual(docket_alert_first.date_modified, ten_days_ahead)  # type: ignore[union-attr]

        # Check that the alert was updated
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(
            response.json()["alert_type"], DocketAlert.UNSUBSCRIPTION
        )
        self.assertEqual(response.json()["id"], docket_alert_1.json()["id"])

        # Patch docket alert
        data_updated = {"docket": self.docket_1.pk}
        eleven_days_ahead = now() + timedelta(days=11)
        with time_machine.travel(eleven_days_ahead, tick=False):
            response = await self.client.patch(
                docket_alert_1_path_detail, data_updated
            )

        # date_modified is updated on patch method when updating any other field
        docket_alert_first = await docket_alert.afirst()
        self.assertEqual(docket_alert_first.date_modified, eleven_days_ahead)  # type: ignore[union-attr]


class OldDocketAlertsReportToggleTest(TestCase):
    """Do old docket alerts date_modified is properly updated when toggling the alert and correctly reported by OldAlertReport?"""

    @classmethod
    def setUpTestData(cls):
        cls.user_profile = UserProfileWithParentsFactory()
        test_user = cls.user_profile.user
        test_user.password = make_password("password")
        test_user.save()

    def test_disable_docket_alerts_without_deleting_them(self):
        """Can we disable docket alerts that should be disabled only by changing their alert_type to "Unsubscription"?"""
        # Create an old unsubscription docket alert from a case terminated long
        # time ago.
        one_year_ago = now() - timedelta(days=365)
        with time_machine.travel(one_year_ago, tick=False):
            DocketAlertWithParentsFactory(
                docket__source=Docket.RECAP,
                docket__date_terminated="2020-01-01",
                user=self.user_profile.user,
                alert_type=DocketAlert.UNSUBSCRIPTION,
            )

        docket_alerts = DocketAlert.objects.all()
        active_docket_alerts = DocketAlert.objects.filter(
            alert_type=DocketAlert.SUBSCRIPTION
        )

        self.assertEqual(docket_alerts.count(), 1)
        self.assertEqual(active_docket_alerts.count(), 0)

        # Run the report, since the docket alert is "Unsubscription" no action
        # should be taken.
        report = build_user_report(self.user_profile.user, delete=True)
        self.assertEqual(report.total_count(), 0)

        # Create an old subscription docket alert from a case terminated long
        # time ago.
        with time_machine.travel(one_year_ago, tick=False):
            DocketAlertWithParentsFactory(
                docket__source=Docket.RECAP,
                docket__date_terminated="2020-01-02",
                user=self.user_profile.user,
                alert_type=DocketAlert.SUBSCRIPTION,
            )

        self.assertEqual(docket_alerts.count(), 2)
        self.assertEqual(active_docket_alerts.count(), 1)

        # Run the report, now the old subscription docket alert should be
        # disabled changing its alert_type to "Unsubscription", not deleting it
        report = build_user_report(self.user_profile.user, delete=True)
        self.assertEqual(len(report.disabled_dockets), 1)
        self.assertEqual(report.total_count(), 1)
        self.assertEqual(active_docket_alerts.count(), 0)
        self.assertEqual(docket_alerts.count(), 2)

        # Run the report again, no new alerts to warn or disable.
        report = build_user_report(self.user_profile.user, delete=True)
        self.assertEqual(report.total_count(), 0)

    @time_machine.travel("2024-01-15T12:00:00Z", tick=False)
    def test_old_docket_alert_report_timeline(self):
        """Can we properly warn and disable docket alerts based on their age considering their date_modified is updated when the alert_type change?"""
        base = now()

        # Create today a subscription docket alert from a case terminated long
        # time ago.
        da = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            docket__date_terminated="2020-01-01",
            docket__date_last_filing=None,
            user=self.user_profile.user,
            alert_type=DocketAlert.SUBSCRIPTION,
            date_last_hit=None,
        )
        docket_alerts = DocketAlert.objects.all()
        active_docket_alerts = DocketAlert.objects.filter(
            alert_type=DocketAlert.SUBSCRIPTION
        )

        # Run the report
        report = build_user_report(self.user_profile.user, delete=True)
        # After calling the report no warning should go out since it was just
        # created.
        self.assertEqual(report.total_count(), 0)
        self.assertEqual(docket_alerts.count(), 1)
        self.assertEqual(active_docket_alerts.count(), 1)

        # Simulate user disabling docket alert 60 days in the future.
        plus_sixty_days = base + timedelta(days=60)
        with time_machine.travel(plus_sixty_days, tick=False):
            # User disabled Docket alert manually.
            da.alert_type = DocketAlert.UNSUBSCRIPTION
            da.save()

        da.refresh_from_db()
        # The alert_type and date_modified is updated.
        self.assertEqual(da.alert_type, DocketAlert.UNSUBSCRIPTION)
        self.assertEqual(da.date_modified, plus_sixty_days)

        # Simulate user re-enabling docket alert 85 days in the future.
        plus_eighty_five_days = base + timedelta(days=85)
        with time_machine.travel(plus_eighty_five_days, tick=False):
            # User re-enable Docket alert manually.
            da.alert_type = DocketAlert.SUBSCRIPTION
            da.save()

        da.refresh_from_db()
        # The alert_type and date_modified is updated.
        self.assertEqual(da.alert_type, DocketAlert.SUBSCRIPTION)
        self.assertEqual(da.date_modified, plus_eighty_five_days)

        # Report is run 95 days in the future, 10 days since docket alert was
        # re-enabled
        plus_ninety_five_days = base + timedelta(days=95)
        with time_machine.travel(plus_ninety_five_days, tick=False):
            report = build_user_report(self.user_profile.user, delete=True)

        # After run the report 95 days in the future no warning should go out
        # since the docket alert was re-enabled 10 days ago.
        self.assertEqual(report.total_count(), 0)
        self.assertEqual(active_docket_alerts.count(), 1)

        # Report is run 268 days in the future, 183 days since docket alert was
        # re-enabled
        plus_two_hundred_sixty_eight_days = base + timedelta(days=268)
        with time_machine.travel(
            plus_two_hundred_sixty_eight_days, tick=False
        ):
            report = build_user_report(self.user_profile.user, delete=True)

        # After run the report 268 days in the future a warning should go out
        # but no alert should be disabled since the docket alert was re-enabled
        # 183 days ago.
        self.assertEqual(report.total_count(), 1)
        self.assertEqual(len(report.very_old_alerts), 1)
        self.assertEqual(active_docket_alerts.count(), 1)

        # Report is run 272 days in the future, 187 days since docket alert was
        # re-enabled
        plus_two_hundred_seventy_two_days = base + timedelta(days=272)
        with time_machine.travel(
            plus_two_hundred_seventy_two_days, tick=False
        ):
            report = build_user_report(self.user_profile.user, delete=True)

        # After run the report 272 days in the future the alert should be
        # disabled since the docket alert was re-enabled 187 days ago.
        self.assertEqual(report.total_count(), 1)
        self.assertEqual(len(report.disabled_alerts), 1)
        self.assertEqual(active_docket_alerts.count(), 0)

    async def test_toggle_docket_alert_date_update(self):
        """Does the docket alert toggle view properly update docket alerts date_modified when toggling the alert_type?"""
        # A docket alert is created today for a case terminated on 2020-01-01
        da = await sync_to_async(DocketAlertWithParentsFactory)(
            docket__source=Docket.RECAP,
            docket__date_terminated="2020-01-01",
            docket__date_last_filing=None,
            user=self.user_profile.user,
            alert_type=DocketAlert.SUBSCRIPTION,
            date_last_hit=None,
        )

        self.assertTrue(
            await self.async_client.alogin(
                username=self.user_profile.user.username, password="password"
            )
        )
        post_data = {"id": da.docket.pk}
        header = {"X_REQUESTED_WITH": "XMLHttpRequest"}

        # Send an AJAX request to toggle_docket_alert view and confirm the
        # is disabled and the date_modified updated.
        sixty_days_ahead = now() + timedelta(days=60)
        with time_machine.travel(sixty_days_ahead, tick=False):
            await self.async_client.post(
                reverse("toggle_docket_alert"),
                data=post_data,
                follow=True,
                **header,
            )
        await da.arefresh_from_db()
        self.assertEqual(da.alert_type, DocketAlert.UNSUBSCRIPTION)
        self.assertEqual(da.date_modified, sixty_days_ahead)

        # Send an AJAX request to toggle_docket_alert view and confirm the
        # is enabled and the date_modified updated.
        eighty_five_days_ahead = now() + timedelta(days=85)
        with time_machine.travel(eighty_five_days_ahead, tick=False):
            await self.async_client.post(
                reverse("toggle_docket_alert"),
                data=post_data,
                follow=True,
                **header,
            )
        await da.arefresh_from_db()
        self.assertEqual(da.alert_type, DocketAlert.SUBSCRIPTION)
        self.assertEqual(da.date_modified, eighty_five_days_ahead)


class ToggleDocketAlertHtmxTest(TestCase):
    """The docket alert toggle answers htmx requests with a v2 fragment."""

    FRAGMENT = "v2_includes/docket_alerts_htmx/toggle.html"
    TABLE_FRAGMENT = "v2_includes/docket_alerts_htmx/table_toggle.html"

    @classmethod
    def setUpTestData(cls) -> None:
        cls.profile = UserProfileWithParentsFactory()
        cls.docket = DocketFactory(source=Docket.RECAP)

    def setUp(self) -> None:
        self.client.force_login(self.profile.user)

    def toggle(self, source: str = "") -> _MonkeyPatchedWSGIResponse:
        """Posts the toggle the way a v2 page does.

        Without `source` it's the docket page; pass it to post as the docket
        alerts table does.
        """
        data = {"id": self.docket.pk}
        if source:
            data["source"] = source
        return self.client.post(
            reverse("toggle_docket_alert"),
            data,
            headers={"HX-Request": "true"},
        )

    def count_id(self) -> str:
        """The id attribute of the quota dialog's alert count on the docket page."""
        return f'id="docket-alert-quota-count-{self.docket.pk}"'

    def subscriptions(self) -> int:
        """How many active alerts the user has on the docket."""
        return DocketAlert.objects.filter(
            user=self.profile.user,
            docket=self.docket,
            alert_type=DocketAlert.SUBSCRIPTION,
        ).count()

    def test_legacy_request_keeps_the_legacy_response(self) -> None:
        """A non-htmx, non-ajax POST is still refused as before."""
        r = self.client.post(
            reverse("toggle_docket_alert"), {"id": self.docket.pk}
        )
        self.assertEqual(r.status_code, HTTPStatus.METHOD_NOT_ALLOWED)

    def test_htmx_creates_the_alert(self) -> None:
        """The first toggle subscribes and swaps in the subscribed state."""
        self.assertEqual(self.subscriptions(), 0)
        r = self.toggle()
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, self.FRAGMENT)
        self.assertEqual(self.subscriptions(), 1)
        self.assertTrue(r.context["has_alert"])
        self.assertFalse(r.context["quota_reached"])
        self.assertNotIn("HX-Trigger-After-Swap", r)
        self.assertContains(r, f'id="docket-alert-label-{self.docket.pk}"')
        self.assertContains(r, f'id="docket-alert-toggle-{self.docket.pk}"')
        self.assertContains(r, f'id="docket-alert-status-{self.docket.pk}"')
        self.assertContains(r, 'hx-swap-oob="innerHTML"', count=3)
        self.assertNotContains(r, self.count_id())

    def test_htmx_disables_the_alert(self) -> None:
        """Toggling a subscribed docket unsubscribes it."""
        self.toggle()
        r = self.toggle()
        self.assertEqual(self.subscriptions(), 0)
        self.assertTemplateUsed(r, self.FRAGMENT)
        self.assertFalse(r.context["has_alert"])

    @override_settings(MAX_FREE_DOCKET_ALERTS=0)
    def test_htmx_refuses_to_subscribe_over_quota(self) -> None:
        """A user at quota gets the quota dialog instead of an alert.

        The partial fills the dialog's alert count out of band, and the
        header is what opens the dialog on the page.
        """
        r = self.toggle()
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(self.subscriptions(), 0)
        self.assertFalse(r.context["has_alert"])
        self.assertTrue(r.context["quota_reached"])
        self.assertEqual(r.context["subscription_count"], 0)
        self.assertEqual(
            r["HX-Trigger-After-Swap"], "docket-alert-quota-reached"
        )
        self.assertContains(r, f'{self.count_id()} hx-swap-oob="innerHTML"')

    @override_settings(MAX_FREE_DOCKET_ALERTS=1)
    def test_htmx_allows_disabling_at_quota(self) -> None:
        """Quota never blocks turning an alert off."""
        self.toggle()
        r = self.toggle()
        self.assertEqual(self.subscriptions(), 0)
        self.assertFalse(r.context["has_alert"])
        self.assertFalse(r.context["quota_reached"])

    @override_settings(MAX_FREE_DOCKET_ALERTS=1)
    def test_quota_dialog_reports_the_current_count(self) -> None:
        """The dialog's count is the user's live subscription total."""
        DocketAlertFactory(
            user=self.profile.user, docket=DocketFactory(source=Docket.RECAP)
        )
        r = self.toggle()
        self.assertTrue(r.context["quota_reached"])
        self.assertEqual(r.context["subscription_count"], 1)

    @override_settings(MAX_FREE_DOCKET_ALERTS=0, DOCKET_ALERT_RECAP_BONUS=1)
    def test_recap_cookie_grants_the_bonus(self) -> None:
        """A truthy recap_installed cookie raises the quota by the RECAP bonus; absent or empty, the free limit applies."""
        r = self.toggle()
        self.assertTrue(r.context["quota_reached"])
        self.assertEqual(self.subscriptions(), 0)

        self.client.cookies["recap_installed"] = ""
        r = self.toggle()
        self.assertTrue(r.context["quota_reached"])
        self.assertEqual(self.subscriptions(), 0)

        self.client.cookies["recap_installed"] = "true"
        r = self.toggle()
        self.assertFalse(r.context["quota_reached"])
        self.assertEqual(self.subscriptions(), 1)

        self.docket = DocketFactory(source=Docket.RECAP)
        r = self.toggle()
        self.assertTrue(r.context["quota_reached"])
        self.assertEqual(r.context["subscription_count"], 1)

    def test_table_gets_its_own_fragment(self) -> None:
        """The alerts table gets a fragment that updates its row and status region.

        Each toggle swaps in the button for the new state, named after the
        case, and the message for the status region to announce.
        """
        self.docket = DocketFactory(
            source=Docket.RECAP, case_name="United States v. Trump"
        )
        DocketAlertFactory(user=self.profile.user, docket=self.docket)
        row_id = f'id="docket-alert-row-toggle-{self.docket.pk}"'
        cases = [
            (
                "disable",
                "Enable alert for United States v. Trump",
                "Alert disabled successfully",
            ),
            (
                "enable",
                "Disable alert for United States v. Trump",
                "Alerts are now enabled for this docket",
            ),
        ]
        for action, label, message in cases:
            with self.subTest(action=action):
                r = self.toggle(source="docket_alerts_table")
                self.assertTemplateUsed(r, self.TABLE_FRAGMENT)
                self.assertTemplateNotUsed(r, self.FRAGMENT)
                self.assertContains(r, f'{row_id} hx-swap-oob="innerHTML"')
                self.assertContains(r, label)
                self.assertContains(r, message)

    def test_htmx_without_id_is_a_bad_request(self) -> None:
        """A missing or malformed docket id is the caller's error.

        Superscript two passes str.isdigit() but int() rejects it, so a
        looser check would let it through to a 500 in the query.
        """
        for data in ({}, {"id": "abc"}, {"id": "²"}):
            with self.subTest(data=data):
                r = self.client.post(
                    reverse("toggle_docket_alert"),
                    data,
                    headers={"HX-Request": "true"},
                )
                self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)

    def test_htmx_unknown_docket_is_not_found(self) -> None:
        """A well-formed id for a docket that does not exist is a 404."""
        r = self.client.post(
            reverse("toggle_docket_alert"),
            {"id": self.docket.pk + 100000},
            headers={"HX-Request": "true"},
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_htmx_from_a_logged_out_user_redirects_to_login(self) -> None:
        """Logged-out users are sent to sign in, never handed a fragment."""
        self.client.logout()
        r = self.toggle()
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertIn(reverse("sign-in"), r["Location"])


class OldDocketAlertsWebhooksTest(TestCase):
    """Test Old Docket Alerts Webhooks."""

    @classmethod
    def setUpTestData(cls):
        cls.user_profile = UserProfileWithParentsFactory()
        cls.webhook_enabled = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.OLD_DOCKET_ALERTS_REPORT,
            url="https://example.com/",
            enabled=True,
            version=1,
        )
        cls.webhook_v2_enabled = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.OLD_DOCKET_ALERTS_REPORT,
            url="https://example.com/",
            enabled=True,
            version=2,
        )
        cls.disabled_docket_alert = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            docket__date_terminated="2020-01-01",
            user=cls.user_profile.user,
        )
        cls.old_docket_alert = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            docket__date_terminated=now() - timedelta(days=92),
            user=cls.user_profile.user,
        )
        cls.very_old_docket_alert = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            docket__date_terminated=now() - timedelta(days=182),
            user=cls.user_profile.user,
        )

        cls.user_profile_2 = UserProfileWithParentsFactory()
        cls.webhook_disabled = WebhookFactory(
            user=cls.user_profile_2.user,
            event_type=WebhookEventType.OLD_DOCKET_ALERTS_REPORT,
            url="https://example.com/",
            enabled=False,
        )
        cls.disabled_docket_alert_2 = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            docket__date_terminated="2020-01-01",
            user=cls.user_profile_2.user,
        )

    def test_send_old_docket_alerts_webhook(self):
        """Can we send webhook events for old and disabled docket alerts?"""
        docket_alerts = DocketAlert.objects.all()
        active_docket_alerts = DocketAlert.objects.filter(
            alert_type=DocketAlert.SUBSCRIPTION
        )
        # Update docket alerts date_modified to simulate an old alert.
        docket_alerts.update(date_modified=now() - timedelta(days=365))
        self.assertEqual(docket_alerts.count(), 4)
        self.assertEqual(active_docket_alerts.count(), 4)

        # Run handle_old_docket_alerts command, mocking webhook request.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            call_command(
                "handle_old_docket_alerts",
                delete_old_alerts=True,
                send_alerts=True,
            )

        # Two emails should go out, one for user_profile and one for
        # user_profile_2
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(active_docket_alerts.count(), 2)

        webhook_events = WebhookEvent.objects.all()
        # Two webhook events (v1, v2) should be triggered for user_profile since
        # user_profile_2 webhook endpoint is disabled.
        self.assertEqual(len(webhook_events), 2)

        # Confirm webhooks for V1 and V2 are properly triggered.
        webhook_versions = {
            webhook.content["webhook"]["version"] for webhook in webhook_events
        }
        self.assertEqual(webhook_versions, {1, 2})

        self.assertEqual(
            webhook_events[0].event_status,
            WEBHOOK_EVENT_STATUS.SUCCESSFUL,
        )
        self.assertEqual(
            webhook_events[0].webhook.user,
            self.user_profile.user,
        )
        content = webhook_events[0].content

        # Compare the webhook event payload.
        self.assertEqual(
            content["webhook"]["event_type"],
            WebhookEventType.OLD_DOCKET_ALERTS_REPORT,
        )
        # Disabled alerts
        self.assertEqual(len(content["payload"]["disabled_alerts"]), 1)
        self.assertEqual(
            content["payload"]["disabled_alerts"][0]["id"],
            self.disabled_docket_alert.pk,
        )
        self.assertEqual(
            content["payload"]["disabled_alerts"][0]["alert_type"],
            DocketAlert.UNSUBSCRIPTION,
        )
        self.assertEqual(
            content["payload"]["disabled_alerts"][0]["docket"],
            self.disabled_docket_alert.docket.pk,
        )

        # Old alerts for webhook (Very old alerts in report)
        self.assertEqual(len(content["payload"]["old_alerts"]), 1)
        self.assertEqual(
            content["payload"]["old_alerts"][0]["id"],
            self.very_old_docket_alert.pk,
        )
        self.assertEqual(
            content["payload"]["old_alerts"][0]["alert_type"],
            DocketAlert.SUBSCRIPTION,
        )
        self.assertEqual(
            content["payload"]["old_alerts"][0]["docket"],
            self.very_old_docket_alert.docket.pk,
        )

        # Confirm deprecation date webhooks according the version.
        v1_webhook_event = WebhookEvent.objects.filter(
            webhook=self.webhook_enabled
        ).first()
        v2_webhook_event = WebhookEvent.objects.filter(
            webhook=self.webhook_v2_enabled
        ).first()
        self.assertEqual(
            v1_webhook_event.content["webhook"]["deprecation_date"],
            get_webhook_deprecation_date(settings.WEBHOOK_V1_DEPRECATION_DATE),
        )
        self.assertEqual(
            v2_webhook_event.content["webhook"]["deprecation_date"], None
        )

        # Run command again
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            call_command(
                "handle_old_docket_alerts",
                delete_old_alerts=True,
                send_alerts=True,
            )

        # One more email should go out for old and very old alerts.
        # No disabled alert.
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(active_docket_alerts.count(), 2)

    def test_send_old_docket_alerts_webhook_only_warn(self):
        """Can we send webhook events that only warn about old docket alerts?"""
        docket_alerts = DocketAlert.objects.all()
        active_docket_alerts = DocketAlert.objects.filter(
            alert_type=DocketAlert.SUBSCRIPTION
        )
        # Update docket alerts date_modified to simulate an old alert.
        docket_alerts.update(date_modified=now() - timedelta(days=365))
        self.assertEqual(docket_alerts.count(), 4)
        self.assertEqual(active_docket_alerts.count(), 4)

        # Run handle_old_docket_alerts command with delete_old_alerts=False,
        # mocking webhook request.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            call_command(
                "handle_old_docket_alerts",
                delete_old_alerts=False,
                send_alerts=True,
            )

        # Two emails should go out, one for user_profile and one for
        # user_profile_2
        self.assertEqual(len(mail.outbox), 2)

        # Two webhook events (v1, v2) should be triggered for user_profile since
        # user_profile_2 webhook endpoint is disabled.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 2)

        # Confirm webhooks for V1 and V2 are properly triggered.
        webhook_versions = {
            webhook.content["webhook"]["version"] for webhook in webhook_events
        }
        self.assertEqual(webhook_versions, {1, 2})

        self.assertEqual(
            webhook_events[0].webhook.user,
            self.user_profile.user,
        )
        content = webhook_events[0].content
        # Compare the webhook event payload
        self.assertEqual(
            content["webhook"]["event_type"],
            WebhookEventType.OLD_DOCKET_ALERTS_REPORT,
        )
        # No disabled alerts since delete_old_alerts=False
        self.assertEqual(len(content["payload"]["disabled_alerts"]), 0)

        # Old alerts for webhook (Very old alerts in report)
        # Two old alerts, the alert that should have been disabled now is
        # within old alerts
        self.assertEqual(len(content["payload"]["old_alerts"]), 2)

        old_index = 1
        disabled_index = 0
        if (
            content["payload"]["old_alerts"][0]["id"]
            == self.very_old_docket_alert.pk
        ):
            old_index = 0
            disabled_index = 1

        self.assertEqual(
            content["payload"]["old_alerts"][old_index]["docket"],
            self.very_old_docket_alert.docket.pk,
        )
        self.assertEqual(
            content["payload"]["old_alerts"][disabled_index]["docket"],
            self.disabled_docket_alert.docket.pk,
        )


class DocketAlertGetNotesTagsTests(TestCase):
    """Can we return notes and tags for a docket alert properly?"""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user_1 = UserFactory()
        cls.user_2 = UserFactory()
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket_1 = DocketFactory(
            court=cls.court,
        )
        cls.docket_2 = DocketFactory(
            court=cls.court,
        )
        cls.docket_3 = DocketFactory(
            court=cls.court,
        )
        cls.note_docket_1_user_1 = NoteFactory(
            user=cls.user_1,
            content_object=cls.docket_1,
            notes="Note 1 Test",
        )
        cls.note_docket_2_user_1 = NoteFactory(
            user=cls.user_1,
            content_object=cls.docket_2,
            notes="",
        )
        cls.note_docket_1_user_2 = NoteFactory(
            user=cls.user_2,
            content_object=cls.docket_1,
            notes="Note 2 Test",
        )
        cls.note_cluster_same_pk_user_1 = NoteFactory(
            user=cls.user_1,
            content_object=OpinionClusterFactory(
                id=cls.docket_3.pk, docket=cls.docket_1
            ),
            notes="Note on a cluster sharing docket_3's pk",
        )

        cls.orphan_tag_user_1 = UserTagFactory(user=cls.user_1, name="orphan")
        cls.tag_1_user_1 = UserTagFactory(user=cls.user_1, name="tag_1_user_1")
        cls.tag_2_user_1 = UserTagFactory(user=cls.user_1, name="tag_2_user_1")
        cls.tag_1_user_1.dockets.add(cls.docket_1.pk)
        cls.tag_2_user_1.dockets.add(cls.docket_1.pk, cls.docket_2)

        cls.tag_1_user_2 = UserTagFactory(user=cls.user_2, name="tag_1_user_2")
        cls.tag_1_user_2.dockets.add(cls.docket_1.pk, cls.docket_2)

    def test_get_docket_notes_and_tags_by_user(self) -> None:
        """Can we properly get the user notes and tags for a docket?"""
        (
            notes_docket_1_user_1,
            tags_docket_1_user_1,
        ) = get_docket_notes_and_tags_by_user(self.docket_1.pk, self.user_1.pk)
        self.assertEqual(notes_docket_1_user_1, "Note 1 Test")
        self.assertEqual(
            tags_docket_1_user_1, [self.tag_1_user_1, self.tag_2_user_1]
        )

        (
            notes_docket_1_user_2,
            tags_docket_1_user_2,
        ) = get_docket_notes_and_tags_by_user(self.docket_1.pk, self.user_2.pk)
        self.assertEqual(notes_docket_1_user_2, "Note 2 Test")
        self.assertEqual(tags_docket_1_user_2, [self.tag_1_user_2])

        (
            notes_docket_2_user_1,
            tags_docket_2_user_1,
        ) = get_docket_notes_and_tags_by_user(self.docket_2.pk, self.user_1.pk)
        self.assertEqual(notes_docket_2_user_1, None)
        self.assertEqual(tags_docket_2_user_1, [self.tag_2_user_1])

        (
            notes_docket_2_user_2,
            tags_docket_2_user_2,
        ) = get_docket_notes_and_tags_by_user(self.docket_2.pk, self.user_2.pk)
        self.assertEqual(notes_docket_2_user_2, None)
        self.assertEqual(tags_docket_2_user_2, [self.tag_1_user_2])

        (
            notes_docket_3_user_1,
            tags_docket_3_user_1,
        ) = get_docket_notes_and_tags_by_user(self.docket_3.pk, self.user_1.pk)
        # user_1's note on the cluster sharing docket_3's pk isn't a docket
        # note, so it must not show up here.
        self.assertEqual(notes_docket_3_user_1, None)
        self.assertEqual(tags_docket_3_user_1, [])


@mock.patch("cl.search.tasks.percolator_alerts_models_supported", new=[Audio])
@mock.patch(
    "cl.lib.es_signal_processor.allow_es_audio_indexing",
    side_effect=lambda x, y: True,
)
@override_settings(
    NO_MATCH_HL_SIZE=100, WAFFLE_CACHE_PREFIX="SearchAlertsOAESTests"
)
@override_switch("increment-stats", active=True)
class SearchAlertsOAESTests(
    MockTallyStatMixin, ESIndexTestCase, TestCase, SearchAlertsAssertions
):
    """Test ES Search Alerts."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("audio.Audio")
        cls.rebuild_index("alerts.Alert")
        cls.court_1 = CourtFactory(
            id="cabc",
            full_name="Testing Supreme Court",
            jurisdiction="FB",
            citation_string="Bankr. C.D. Cal.",
        )
        cls.docket = DocketFactory(
            court=cls.court_1,
            date_argued=now().date(),
            docket_number="20-5736",
        )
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
        cls.webhook_enabled = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.SEARCH_ALERT,
            url="https://example.com/",
            enabled=True,
        )
        with cls.captureOnCommitCallbacks(execute=True):
            cls.search_alert = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert OA",
                query="q=RT+Test+OA+19-5735&case_name=Audio&judge=John+Smith&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.search_alert_2 = AlertFactory(
                user=cls.user_profile_2.user,
                rate=Alert.REAL_TIME,
                name="Test Alert OA 2",
                query="q=RT+Test+OA&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.search_alert_3 = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily",
                query="q=Test+OA&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.search_alert_4 = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily 2",
                query="q=DLY+Test+V2+19-5741&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.search_alert_5 = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.WEEKLY,
                name="Test Alert OA Weekly",
                query="q=Test+OA&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.search_alert_6 = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.MONTHLY,
                name="Test Alert OA Monthly",
                query="q=Test+OA&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            cls.search_alert_7 = AlertFactory(
                user=cls.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert OA RT Docket ID",
                query=f"q=docket_id:{cls.docket.pk}&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )

    @classmethod
    def tearDownClass(cls):
        Alert.objects.all().delete()
        Audio.objects.all().delete()
        super().tearDownClass()

    def test_alert_frequency_estimation(self, mock_abort_audio):
        """Test alert frequency ES API endpoint."""
        search_params = {
            "type": SEARCH_TYPES.ORAL_ARGUMENT,
            "q": "Frequency Test OA",
        }
        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "3", "day_count": "100"}
            ),
            search_params,
        )
        self.assertEqual(r.json()["count"], 0)

        mock_date = timezone.localtime(now()).replace(day=1, hour=5)
        with (
            time_machine.travel(mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # When the Audio object is created it should trigger an alert.
            rt_oral_argument = AudioWithParentsFactory.create(
                case_name="Frequency Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
            )

        r = self.client.get(
            reverse(
                "alert_frequency", kwargs={"version": "3", "day_count": "100"}
            ),
            search_params,
        )
        self.assertEqual(r.json()["count"], 1)
        rt_oral_argument.delete()

    def test_send_oa_search_alert_webhooks(self, mock_abort_audio):
        """Can we send RT OA search alerts?"""
        mock_date = timezone.localtime(now()).replace(day=1, hour=5)
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            with (
                time_machine.travel(mock_date, tick=False),
                self.captureOnCommitCallbacks(execute=True),
            ):
                # When the Audio object is created it should trigger an alert.
                transcript = (
                    "RT Test OA transcript Fusce luctus, eros vitae "
                    "iaculis tincidunt, sem ligula maximus est, "
                    "in pulvinar lacus augue eget enim. Nam viverra "
                    "leo ut lectus varius, a dapibus ante lobortis. "
                )
                rt_oral_argument = AudioWithParentsFactory.create(
                    case_name="Audio Case",
                    docket__court=self.court_1,
                    docket__date_argued=now().date(),
                    docket__docket_number="19-5735",
                    stt_status=Audio.STT_COMPLETE,
                    judges="John Smith",
                    stt_transcript=transcript,
                    stt_source=Audio.STT_OPENAI_WHISPER,
                )

        # Send RT alerts
        with time_machine.travel(mock_date, tick=False):
            call_command("cl_send_rt_percolator_alerts", testing_mode=True)
            alerts_runtime_naive = datetime.now()
        # Confirm Alert date_last_hit is updated.
        self.search_alert.refresh_from_db()
        self.search_alert_2.refresh_from_db()
        self.assertEqual(
            self.search_alert.date_last_hit,
            mock_date,
            msg="Alert date of last hit didn't match.",
        )
        self.assertEqual(
            self.search_alert_2.date_last_hit,
            mock_date,
            msg="Alert date of last hit didn't match.",
        )

        webhooks_enabled = Webhook.objects.filter(enabled=True)
        self.assertEqual(len(webhooks_enabled), 1)
        # Two OA search alert emails should be sent, one for user_profile and
        # one for user_profile_2
        self.assertEqual(len(mail.outbox), 2)
        emails_by_subject = {email.subject: email for email in mail.outbox}
        alert_subject = f"1 Alert has hits: {self.search_alert.name}"
        self.assertIn(alert_subject, emails_by_subject)
        alert_email = emails_by_subject[alert_subject]
        text_content = alert_email.body

        self.assertIn(rt_oral_argument.case_name, text_content)

        # Should have the List-Unsubscribe-Post and List-Unsubscribe header
        # because the email only includes one alert.
        self.assertIn("List-Unsubscribe", alert_email.extra_headers)
        self.assertIn("List-Unsubscribe-Post", alert_email.extra_headers)
        unsubscribe_url = reverse(
            "one_click_disable_alert", args=[self.search_alert.secret_key]
        )
        self.assertIn(
            unsubscribe_url,
            alert_email.extra_headers["List-Unsubscribe"],
        )

        # Highlighting tags are not set in text version
        self.assertNotIn("<strong>", text_content)

        # Extract HTML version.
        html_content = None
        for content, content_type in alert_email.alternatives:
            if content_type == "text/html":
                html_content = content
                break

        # Highlighting tags are set for matched fields.
        self.assertIn("<strong>19-5735</strong>", html_content)
        self.assertIn("<strong>RT Test OA</strong>", html_content)
        self.assertIn("<strong>Audio</strong>", html_content)
        self.assertIn("<strong>John</strong>", html_content)
        self.assertIn("<strong>Smith</strong>", html_content)

        # Confirm that the snippet is truncated to the fragment_size defined
        # for the field when it's HL.
        snippet = self._extract_snippet_content(html_content)
        self.assertTrue(len(snippet) < len(transcript))

        # Confirm that query overridden in the 'View Full Results' URL to
        # include a filter by timestamp.
        self._assert_timestamp_filter(
            html_content, Alert.REAL_TIME, alerts_runtime_naive
        )

        # The right alert type template is used.
        self.assertIn("oral argument", html_content)

        # 4 webhook events should be sent to user_profile.
        # rt_oral_argument should trigger: search_alert, search_alert_3,
        # search_alert_5 and search_alert_6.
        # search_alert_2 is omitted since it's related user doesn't have a
        # search alert webhook enabled.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 4)

        # Compare webhook content.
        matching = [
            event.content
            for event in webhook_events
            if event.content["payload"]["alert"]["query"]
            == self.search_alert.query
        ]
        self.assertEqual(len(matching), 1)
        content = matching[0]
        self.assertEqual(
            content["payload"]["alert"]["query"], self.search_alert.query
        )
        self.assertEqual(content["payload"]["alert"]["rate"], "rt")
        self.assertEqual(
            len(content["payload"]["results"]),
            1,
        )
        self.assertEqual(
            content["payload"]["results"][0]["caseName"],
            rt_oral_argument.case_name,
        )
        self.assertEqual(
            content["payload"]["results"][0]["docketNumber"],
            rt_oral_argument.docket.docket_number,
        )
        self.assertEqual(
            content["payload"]["results"][0]["snippet"],
            rt_oral_argument.transcript,
        )
        self.assertEqual(
            content["payload"]["results"][0]["judge"],
            rt_oral_argument.judges,
        )
        self.assertEqual(
            content["payload"]["results"][0]["court"],
            rt_oral_argument.docket.court.full_name,
        )
        self.assertEqual(
            content["payload"]["results"][0]["source"],
            rt_oral_argument.source,
        )

        # Confirm no HL fields are properly displayed.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            mock_date = timezone.localtime(now()).replace(day=1, hour=5)
            with (
                time_machine.travel(mock_date, tick=False),
                self.captureOnCommitCallbacks(execute=True),
            ):
                # When the Audio object is created it should trigger an alert.
                transcript = (
                    "This a different transcript Curabitur id lorem "
                    "vel orci aliquam commodo vitae a neque. Nam a "
                    "nulla mi. Fusce elementum felis eget luctus "
                    "venenatis. Cras tincidunt a dolor ac commodo. "
                    "Duis vel turpis hendrerit, consequat dui quis, "
                    "tincidunt elit"
                )
                rt_oral_argument_2 = AudioWithParentsFactory.create(
                    case_name="No HL OA Alert",
                    docket=self.docket,
                    stt_status=Audio.STT_COMPLETE,
                    judges="George Smith",
                    stt_transcript=transcript,
                )

        # Send RT alerts
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(len(mail.outbox), 3, msg="Wrong number of emails.")
        text_content = mail.outbox[2].body

        # Confirm all fields are displayed in the plain text version.
        self.assertIn(rt_oral_argument_2.case_name, text_content)
        self.assertIn(rt_oral_argument_2.judges, text_content)
        self.assertIn(rt_oral_argument_2.docket.docket_number, text_content)
        self.assertIn("This a different transcript", text_content)
        self.assertIn(
            rt_oral_argument_2.docket.court.citation_string, text_content
        )

        # Extract HTML version.
        html_content = None
        for content, content_type in mail.outbox[2].alternatives:
            if content_type == "text/html":
                html_content = content
                break

        # Confirm all fields are displayed in the HTML version.
        self.assertIn(rt_oral_argument_2.case_name, html_content)
        self.assertIn(rt_oral_argument_2.judges, html_content)
        self.assertIn(rt_oral_argument_2.docket.docket_number, html_content)
        self.assertIn("This a different transcript", html_content)
        self.assertIn(
            rt_oral_argument_2.docket.court.citation_string,
            html_content.replace("&nbsp;", " "),
        )

        # Confirm that the snippet is truncated to the fragment_size defined
        # for the field when no HL is matched.
        snippet = self._extract_snippet_content(html_content)
        self.assertTrue(len(snippet) < len(transcript))

        webhook_events.delete()
        rt_oral_argument.delete()
        rt_oral_argument_2.delete()

    def test_send_alert_on_document_creation(self, mock_abort_audio):
        """Avoid sending Search Alerts on document updates."""
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # When the Audio object is created it should trigger an alert.
            rt_oral_argument = AudioWithParentsFactory.create(
                case_name="RT Audio Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
                judges="John Smith",
            )

        # Send RT alerts
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # Two OA search alert emails should be sent, one for user_profile and
        # one for user_profile_2
        self.assertEqual(len(mail.outbox), 2)
        emails_by_recipient = {email.to[0]: email for email in mail.outbox}
        text_content = emails_by_recipient[self.user_profile.user.email].body
        self.assertIn(rt_oral_argument.case_name, text_content)

        # 4 webhook events should be sent to user_profile.
        # rt_oral_argument should trigger: search_alert, search_alert_3,
        # search_alert_5 and search_alert_6.
        # search_alert_2 is omitted since it's related user doesn't have a
        # search alert webhook enabled.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 4)

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # Audio object is updated.
            rt_oral_argument.sha1 = "12345"
            rt_oral_argument.save()

        # Send RT alerts
        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        # New alerts shouldn't be sent. Since document was just updated.
        self.assertEqual(len(mail.outbox), 2)
        emails_by_recipient = {email.to[0]: email for email in mail.outbox}
        text_content = emails_by_recipient[self.user_profile.user.email].body
        self.assertIn(rt_oral_argument.case_name, text_content)

        # No new webhook events should be triggered.
        # Since document was just updated.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 4)
        rt_oral_argument.delete()

    def test_es_alert_update_and_delete(self, mock_abort_audio):
        """Can we update and delete an alert, and expect these changes to be properly reflected in Elasticsearch?"""
        with self.captureOnCommitCallbacks(execute=True):
            # Create a new alert.
            search_alert_1 = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test Alert OA",
                query="type=oa&docket_number=19-1010&order_by=score desc",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )

        # Confirm it was properly indexed in ES.
        search_alert_1_id = search_alert_1.pk
        doc = AudioPercolator.get(id=search_alert_1_id)
        response_str = str(doc.to_dict())
        self.assertIn("'query': '19-1010'", response_str)
        self.assertIn("'rate': 'rt'", response_str)
        self.assertNotIn("function_score", response_str)

        with self.captureOnCommitCallbacks(execute=True):
            # Update Alert
            search_alert_1.query = "type=oa&docket_number=19-1020"
            search_alert_1.rate = "dly"
            search_alert_1.save()

        doc = AudioPercolator.get(id=search_alert_1_id)
        response_str = str(doc.to_dict())

        # Confirm changes in ES.
        self.assertIn("'query': '19-1020'", response_str)
        self.assertIn("'rate': 'dly'", response_str)

        # Delete Alert
        search_alert_1.delete()

        s = AudioPercolator.search().query("match_all")
        response = s.execute()
        response_str = str(response.to_dict())

        # Confirm whether the alert was also deleted in Elasticsearch.
        self.assertNotIn(f"'_id': '{search_alert_1_id}'", response_str)

    def send_alerts_by_rate_and_confirm_assertions(
        self,
        rate,
        document,
        search_alert,
        mock_date,
        stat_count,
        alert_count,
        previous_date=None,
    ):
        self.mock_tally_stat.reset_mock()
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            with time_machine.travel(mock_date, tick=False):
                # Call dly command
                call_command("cl_send_scheduled_alerts", rate=rate)

        # Confirm tally_stat was called with the expected increment.
        self.mock_tally_stat.assert_called_once()
        self.assertEqual(
            self.mock_tally_stat.call_args.kwargs["inc"], stat_count
        )

        # Confirm Alert date_last_hit is updated.
        search_alert.refresh_from_db()

        # One OA search alert email should be sent
        self.assertEqual(len(mail.outbox), alert_count)
        text_content = mail.outbox[alert_count - 1].body
        self.assertIn(document.case_name, text_content)

        # The right alert type template is used.
        self.assertIn("oral argument", text_content)

        # Extract HTML version.
        html_content = None
        for content, content_type in mail.outbox[alert_count - 1].alternatives:
            if content_type == "text/html":
                html_content = content
                break

        if previous_date:
            self.assertEqual(search_alert.date_last_hit, previous_date)
        else:
            self.assertEqual(search_alert.date_last_hit, mock_date)
            # Confirm that timestamp filter is properly set in the
            # 'View Full Results' URL.
            self._assert_timestamp_filter(html_content, rate, mock_date)

        # Confirm stored alerts instances status is set to SENT.
        scheduled_hits = ScheduledAlertHit.objects.filter(alert__rate=rate)
        for scheduled_hit in scheduled_hits:
            self.assertEqual(
                scheduled_hit.hit_status, SCHEDULED_ALERT_HIT_STATUS.SENT
            )

    def test_send_alert_multiple_alert_rates(self, mock_abort_audio):
        """Confirm dly, wly and mly alerts are properly stored and sent according to their periodicity."""
        with self.captureOnCommitCallbacks(execute=True):
            dly_oral_argument = AudioWithParentsFactory.create(
                case_name="DLY Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5739",
            )
        # When a new document is created, and it triggers a dly, wly or mly
        # It's stored to send it later.
        scheduled_alerts = ScheduledAlertHit.objects.filter(
            alert__rate=Alert.DAILY
        )
        self.assertEqual(scheduled_alerts.count(), 1)
        # At this stage no alerts or webhooks should go out.
        self.assertEqual(len(mail.outbox), 0)

        # 3 webhook events should be triggered in RT regardless of alert rate
        # or user donations.
        # dly_oral_argument document should trigger 3 webhooks: search_alert_3,
        # search_alert_5 and search_alert_6.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 3)

        # Send dly alerts and check assertions.
        mock_date = timezone.localtime(timezone.now()).replace(day=1, hour=0)
        self.send_alerts_by_rate_and_confirm_assertions(
            Alert.DAILY,
            dly_oral_argument,
            self.search_alert_3,
            mock_date,
            stat_count=1,
            alert_count=1,
        )

        # Daily command is executed the next day again, it shouldn't send more
        # alerts. Since previous alerts have already been sent.
        current_date = timezone.localtime(timezone.now()).replace(
            day=2, hour=0
        )
        self.send_alerts_by_rate_and_confirm_assertions(
            Alert.DAILY,
            dly_oral_argument,
            self.search_alert_3,
            current_date,
            stat_count=0,
            alert_count=1,
            previous_date=mock_date,
        )
        # Create an additional document that should be included in wly and mly
        # Alerts.
        with self.captureOnCommitCallbacks(execute=True):
            wly_oral_argument = AudioWithParentsFactory.create(
                case_name="WLY Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5741",
            )
        # Send wly alerts and check assertions.
        current_date = timezone.localtime(timezone.now()).replace(
            day=7, hour=0
        )
        self.send_alerts_by_rate_and_confirm_assertions(
            Alert.WEEKLY,
            dly_oral_argument,
            self.search_alert_5,
            current_date,
            stat_count=1,
            alert_count=2,
        )
        # Create an additional document that should be included mly Alert.
        with self.captureOnCommitCallbacks(execute=True):
            mly_oral_argument = AudioWithParentsFactory.create(
                case_name="MLY Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5742",
            )
        # Send mly alerts on a day after 28th, it must fail.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            mock_date = timezone.localtime(now()).replace(
                month=1, day=30, hour=0
            )
            with time_machine.travel(mock_date, tick=False):
                # Call mly command
                with self.assertRaises(InvalidDateError):
                    call_command("cl_send_scheduled_alerts", rate="mly")

        # Send mly alerts.
        current_date = timezone.localtime(timezone.now()).replace(
            day=28, hour=0
        )
        self.send_alerts_by_rate_and_confirm_assertions(
            Alert.MONTHLY,
            dly_oral_argument,
            self.search_alert_6,
            current_date,
            stat_count=1,
            alert_count=3,
        )
        # Remove tests objects.
        dly_oral_argument.delete()
        wly_oral_argument.delete()
        mly_oral_argument.delete()

    @mock.patch(
        "cl.alerts.management.commands.cl_send_scheduled_alerts.logger"
    )
    def test_group_alerts_and_hits(self, mock_logger, mock_abort_audio):
        with self.captureOnCommitCallbacks(execute=True):
            rt_oa_search_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test RT Alert OA",
                query="q=docketNumber:19-5739 OR docketNumber:19-5740&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            rt_oa_search_alert_2 = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Test RT Alert OA 2",
                query="q=docketNumber:19-5741&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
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
            # When the Audio object is created it should trigger an alert.
            rt_oral_argument_1 = AudioWithParentsFactory.create(
                case_name="DLY Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5739",
            )
            # When the Audio object is created it should trigger an alert.
            rt_oral_argument_2 = AudioWithParentsFactory.create(
                case_name="DLY Test OA 2",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5740",
            )
            # When the Audio object is created it should trigger an alert.
            rt_oral_argument_3 = AudioWithParentsFactory.create(
                case_name="DLY Test V2",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5741",
            )

        # Send RT alerts
        mock_date = now() - timedelta(days=10)
        self.mock_tally_stat.reset_mock()
        with time_machine.travel(mock_date, tick=False):
            call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # 1 email should be sent for the rt_oa_search_alert and rt_oa_search_alert_2
        self.assertEqual(
            len(mail.outbox), 1, msg="Wrong number of emails sent."
        )
        # Confirm stat was incremented by the RT command.
        self.mock_tally_stat.assert_called_once()
        self.assertEqual(self.mock_tally_stat.call_args.kwargs["inc"], 1)

        # The OA RT alert email should contain 2 alerts, one for rt_oa_search_alert
        # and one for rt_oa_search_alert_2. First alert should contain 2 hits.
        # Second alert should contain only 1 hit.

        # Assert text version.
        text_content = mail.outbox[0].body
        self.assertIn(rt_oral_argument_1.case_name, text_content)
        self.assertIn(rt_oral_argument_2.case_name, text_content)
        self.assertIn(rt_oral_argument_3.case_name, text_content)
        subject = mail.outbox[0].subject
        self.assertIn("2 Alerts have hits:", subject)
        self.assertIn(rt_oa_search_alert.name, subject)
        self.assertIn(rt_oa_search_alert_2.name, subject)

        # Assert html version.
        html_content = self.get_html_content_from_email(mail.outbox[0])
        self._confirm_number_of_alerts(html_content, 2)
        self._count_alert_hits_and_child_hits(
            html_content,
            rt_oa_search_alert.name,
            2,
            rt_oral_argument_1.case_name,
            0,
        )
        self._count_alert_hits_and_child_hits(
            html_content,
            rt_oa_search_alert.name,
            2,
            rt_oral_argument_2.case_name,
            0,
        )
        self._count_alert_hits_and_child_hits(
            html_content,
            rt_oa_search_alert_2.name,
            1,
            rt_oral_argument_3.case_name,
            0,
        )

        # 10 webhook events should be triggered in RT:
        # rt_oral_argument_1 should trigger 4: search_alert_3, search_alert_5,
        # search_alert_6 and rt_oa_search_alert.
        # rt_oral_argument_2 should trigger 4: search_alert_3, search_alert_5,
        # search_alert_6 and rt_oa_search_alert.
        # rt_oral_argument_3 should trigger 2: search_alert_4 and rt_oa_search_alert.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(
            len(webhook_events), 10, msg="Unexpected number of webhooks sent."
        )

        # 7 webhook event should be sent to user_profile for 4 different
        # alerts
        webhook_events = WebhookEvent.objects.all()
        triggered_alerts_expected = [
            self.search_alert_3.pk,
            self.search_alert_4.pk,
            self.search_alert_5.pk,
            self.search_alert_6.pk,
            rt_oa_search_alert.pk,
            rt_oa_search_alert_2.pk,
        ]
        for webhook_content in webhook_events:
            content = webhook_content.content["payload"]
            if content["alert"]["id"] in triggered_alerts_expected:
                self.assertEqual(len(content["results"]), 1)
            else:
                self.assertTrue(False, "Search Alert webhooks failed.")

        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            time_machine.travel(mock_date, tick=False),
        ):
            # Call command dly
            call_command("cl_send_scheduled_alerts", rate="dly")

        # One OA search alert email should be sent.
        mock_logger.info.assert_called_with("Sent 1 dly email alerts.")
        self.assertEqual(
            len(mail.outbox), 2, msg="Wrong number of emails sent."
        )
        text_content = mail.outbox[1].body
        subject = mail.outbox[1].subject
        self.assertIn("2 Alerts have hits:", subject)
        self.assertIn(self.search_alert_3.name, subject)
        self.assertIn(self.search_alert_4.name, subject)

        # The right alert type template is used.
        self.assertIn("oral argument", text_content)

        # The alert email should contain 3 hits.
        self.assertIn(rt_oral_argument_1.case_name, text_content)
        self.assertIn(rt_oral_argument_2.case_name, text_content)
        self.assertIn(rt_oral_argument_3.case_name, text_content)

        # Grouped  below two alerts.
        self.assertIn(self.search_alert_3.name, text_content)
        self.assertIn(self.search_alert_4.name, text_content)

        # Should not include the List-Unsubscribe-Post header.
        self.assertIn("List-Unsubscribe", mail.outbox[1].extra_headers)
        self.assertNotIn("List-Unsubscribe-Post", mail.outbox[1].extra_headers)
        alert_list_url = reverse("disable_alert_list")
        self.assertIn(
            alert_list_url,
            mail.outbox[1].extra_headers["List-Unsubscribe"],
        )
        self.assertIn(
            f"keys={self.search_alert_3.secret_key}",
            mail.outbox[1].extra_headers["List-Unsubscribe"],
        )
        self.assertIn(
            f"keys={self.search_alert_4.secret_key}",
            mail.outbox[1].extra_headers["List-Unsubscribe"],
        )

        # Extract HTML version.
        html_content = None
        for content, content_type in mail.outbox[1].alternatives:
            if content_type == "text/html":
                html_content = content
                break

        # Highlights are properly set in scheduled alerts.
        self.assertIn("<strong>19-5741</strong>", html_content)

        rt_oral_argument_1.delete()
        rt_oral_argument_2.delete()
        rt_oral_argument_3.delete()

        # Confirm tally_stat was called twice total: once by RT, once by
        # the daily command, each incrementing by 1.
        self.assertEqual(self.mock_tally_stat.call_count, 2)
        for call in self.mock_tally_stat.call_args_list:
            self.assertEqual(call.kwargs["inc"], 1)

        # Remove test instances.
        rt_oa_search_alert.delete()

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=5)
    def test_send_multiple_rt_alerts(self, mock_abort_audio):
        """Confirm all RT alerts are properly sent if the percolator response contains more than ELASTICSEARCH_PAGINATION_BATCH_SIZE results. So additional requests are performed in order to retrieve all the available results."""
        memberships = NeonMembership.objects.all()
        self.assertEqual(memberships.count(), 2)
        self.assertEqual(len(mail.outbox), 0)
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 0)

        # Create 10 additional Alerts for different users.
        alerts_created = []
        for i in range(10):
            user_profile = UserProfileWithParentsFactory.create()

            if i != 1:
                # Avoid creating a membership for one User in order to test this
                # RT Alert is not sent.
                NeonMembership.objects.create(
                    user=user_profile.user,
                    level=NeonMembershipLevel.LEGACY,
                    payment_status=MembershipPaymentStatus.SUCCEEDED,
                )
            WebhookFactory(
                user=user_profile.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
            )
            with self.captureOnCommitCallbacks(execute=True):
                alert = AlertFactory.create(
                    user=user_profile.user,
                    rate=Alert.REAL_TIME,
                    name=f"Test Alert RT {i}",
                    query="q=RT+Test+OA&type=oa",
                    alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
                )
                alerts_created.append(alert)

        webhooks = Webhook.objects.all()
        self.assertEqual(len(webhooks), 11)
        memberships = NeonMembership.objects.all()
        self.assertEqual(len(memberships), 11)
        total_rt_alerts = Alert.objects.filter(rate=Alert.REAL_TIME)
        # 2 created in setUpTestData + 10
        self.assertEqual(total_rt_alerts.count(), 13)

        # Clear the outbox
        mail.outbox = []

        # Trigger RT alerts adding a document that matches the alerts.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rt_oral_argument = AudioWithParentsFactory.create(
                case_name="RT Audio Test OA",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
                judges="John Smith",
            )

        # Send RT alerts
        mock_date = now() - timedelta(days=2)
        self.mock_tally_stat.reset_mock()
        with time_machine.travel(mock_date, tick=False):
            call_command("cl_send_rt_percolator_alerts", testing_mode=True)

        # 11 OA search alert emails should be sent, one for each user that
        # had donated enough.
        self.assertEqual(len(mail.outbox), 11)
        text_content = mail.outbox[0].body
        self.assertIn(rt_oral_argument.case_name, text_content)

        # 14 webhook events should be sent to users with a Webhook active.
        # rt_oral_argument should trigger: search_alert, search_alert_3,
        # search_alert_5 and search_alert_6.
        # And 10 additional new alerts created in this test.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 14)
        content = webhook_events[0].content["payload"]
        self.assertEqual(len(content["results"]), 1)

        # Confirm tally_stat was called with inc=11 (one per user email).
        self.mock_tally_stat.assert_called_once()
        self.assertEqual(self.mock_tally_stat.call_args.kwargs["inc"], 11)

        # Remove test instances.
        rt_oral_argument.delete()
        for alert in alerts_created:
            alert.delete()

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=5)
    def test_batched_alerts_match_documents_ingestion(self, mock_abort_audio):
        """Confirm that batched alerts are properly stored according to document ingestion when percolated in real time."""
        # Create a set of 11 users, webhooks and Alerts.
        alerts_created = []
        audios_created = []
        for i in range(10):
            user_profile = UserProfileWithParentsFactory.create()
            WebhookFactory(
                user=user_profile.user,
                event_type=WebhookEventType.SEARCH_ALERT,
                url="https://example.com/",
                enabled=True,
            )
            with self.captureOnCommitCallbacks(execute=True):
                alert = AlertFactory.create(
                    user=user_profile.user,
                    rate=Alert.DAILY,
                    name=f"Test Alert OA {i}",
                    query="q=OA&+19-5735&type=oa",
                    alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
                )
                alerts_created.append(alert)
            # Create a new document that triggers each existing alert created
            # at this stage.
            with (
                mock.patch(
                    "cl.api.webhooks.requests.post",
                    side_effect=lambda *args, **kwargs: MockResponse(
                        200, mock_raw=True
                    ),
                ),
                self.captureOnCommitCallbacks(execute=True),
            ):
                audio = AudioWithParentsFactory.create(
                    case_name="Test OA",
                    docket__court=self.court_1,
                    docket__date_argued=now().date(),
                    docket__docket_number="19-5735",
                )
                audios_created.append(audio)

        # Clear the outbox
        mail.outbox = []
        self.assertEqual(len(mail.outbox), 0)

        # Webhooks for all alert rates and users are sent in real time.
        webhook_events = WebhookEvent.objects.all()
        webhook_events_rate = defaultdict(list)
        for event in webhook_events:
            content = event.content["payload"]
            alert_rate = content["alert"]["rate"]
            webhook_events_rate[alert_rate].append(event)

        # Total webhooks triggered.
        self.assertEqual(len(webhook_events), 85)

        # 65 DLY webhooks,the last alert created should trigger 10 hits and
        # this number is reduced by 1 in each subsequent iteration. The first
        # alert should only trigger one webhook since it was the only document
        # that triggered the alert at that stage.
        # Total DLY webhooks sum of: [10, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1]
        self.assertEqual(len(webhook_events_rate[Alert.DAILY]), 65)
        # 10 WLY webhooks, one for each document created.
        self.assertEqual(len(webhook_events_rate[Alert.WEEKLY]), 10)
        # 10 MLY webhooks, one for each document created.
        self.assertEqual(len(webhook_events_rate[Alert.MONTHLY]), 10)

        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            # Call dly command
            call_command("cl_send_scheduled_alerts", rate="dly")

        # 11 email Alerts should be sent.
        self.assertEqual(len(mail.outbox), 11)

        # Remove test instances.
        for audio in audios_created:
            audio.delete()
        for alert in alerts_created:
            alert.delete()

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=5)
    def test_percolate_document_in_batches(self, mock_abort_audio):
        """Confirm when getting alerts in batches and an alert previously retrieved is updated during this process. It's not returned again."""
        alerts_created = []
        for i in range(6):
            with self.captureOnCommitCallbacks(execute=True):
                user_profile = UserProfileWithParentsFactory.create()
                alert = AlertFactory.create(
                    user=user_profile.user,
                    rate=Alert.REAL_TIME,
                    name=f"Test Alert RT {i}",
                    query="q=Lorem+Ipsum+20-5739&type=oa",
                    alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
                )
                alerts_created.append(alert)

        # Save a document to percolate it later.
        with (
            mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            rt_oral_argument = AudioWithParentsFactory.create(
                case_name="Lorem Ipsum",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="20-5739",
            )

        # Percolate the document. First batch.
        document_index = AudioDocument._index._name
        percolator_responses = percolate_es_document(
            str(rt_oral_argument.pk),
            AudioPercolator._index._name,
            document_index,
            app_label="audio.Audio",
        )
        ids_in_results = [
            result.id for result in percolator_responses.main_response.hits
        ]

        with self.captureOnCommitCallbacks(execute=True):
            # Update the first in the previous batch.
            alert_to_modify = alerts_created[0]
            alert_to_modify.rate = "dly"
            alert_to_modify.save()

        # Percolate the next page.
        search_after = percolator_responses.main_response.hits[-1].meta.sort
        percolator_responses = percolate_es_document(
            str(rt_oral_argument.pk),
            AudioPercolator._index._name,
            document_index,
            app_label="audio.Audio",
            main_search_after=search_after,
        )

        # The document updated shouldn't be retrieved again.
        # Since documents are ordered by asc date_created instead of timestamp.
        for result in percolator_responses.main_response.hits:
            self.assertNotIn(result.id, ids_in_results)
            ids_in_results.append(result.id)

    def test_avoid_sending_or_scheduling_disabled_alerts(
        self, mock_abort_audio
    ):
        """Can we avoid sending or_scheduling disabled search alerts?."""
        with self.captureOnCommitCallbacks(execute=True):
            rt_alert_disabled = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.OFF,
                name="Test Alert OA Daily",
                query="q=Disabled+Alert&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            dly_alert_disabled = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.OFF,
                name="Test Alert OA Daily",
                query="q=Disabled+Alert&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            # When the Audio object is created it should trigger an alert.
            oral_argument = AudioWithParentsFactory.create(
                case_name="Disabled+Alert",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
            )

        # No RT Alert emails should be sent.
        self.assertEqual(len(mail.outbox), 0)
        # No Webhooks should be sent.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(len(webhook_events), 0)

        # No Scheduled Alerts should be created.
        schedule_alerts = ScheduledAlertHit.objects.all()
        self.assertEqual(schedule_alerts.count(), 0)

        rt_alert_disabled.delete()
        dly_alert_disabled.delete()
        oral_argument.delete()

    def test_avoid_re_sending_scheduled_sent_alerts(self, mock_abort_audio):
        """Can we prevent re-sending scheduled alerts that have already been sent?"""
        with self.captureOnCommitCallbacks(execute=True):
            dly_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily",
                query="q=Scheduled+Alert&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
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
            # When the Audio object is created it should trigger an alert.
            oral_argument = AudioWithParentsFactory.create(
                case_name="Scheduled+Alert",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
            )

        # No RT Alert emails should be sent for the DLY alert.
        self.assertEqual(len(mail.outbox), 0)
        # 1 Webhook event should be sent in RT.
        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(webhook_events.count(), 1)

        # 1 Scheduled Alert should be created in SCHEDULED status.
        all_alert_hits = ScheduledAlertHit.objects.all()
        self.assertEqual(all_alert_hits.count(), 1)
        self.assertEqual(
            all_alert_hits[0].hit_status, SCHEDULED_ALERT_HIT_STATUS.SCHEDULED
        )

        # Send dly alerts and check assertions.
        mock_date = timezone.localtime(now()).replace(day=1, hour=0)
        with time_machine.travel(mock_date, tick=False):
            # Call dly command
            call_command("cl_send_scheduled_alerts", rate=Alert.DAILY)

        # 1 Alert email should be sent.
        self.assertEqual(len(mail.outbox), 1)
        # No additional Webhook event should be sent.
        self.assertEqual(webhook_events.count(), 1)
        # 1 Scheduled Alert should be now in SENT status.
        self.assertEqual(all_alert_hits.count(), 1)
        self.assertEqual(
            all_alert_hits[0].hit_status, SCHEDULED_ALERT_HIT_STATUS.SENT
        )

        # Create a new Audio Document which will schedule a new DLY Alert hit.
        mock_date = now() + timedelta(days=DAYS_TO_DELETE - 5)
        with (
            time_machine.travel(mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            oral_argument_2 = AudioWithParentsFactory.create(
                case_name="Scheduled+Alert",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
            )

        # No additional Alert email should be sent.
        self.assertEqual(len(mail.outbox), 1)
        # 1 additional Webhook event should be sent.
        self.assertEqual(webhook_events.count(), 2)
        # 2 Scheduled Alert, one in Scheduled status and one in Sent status.
        schedule_alerts = ScheduledAlertHit.objects.filter(
            hit_status=SCHEDULED_ALERT_HIT_STATUS.SCHEDULED
        )
        self.assertEqual(schedule_alerts.count(), 1)
        scheduled_alert_pk = schedule_alerts[0].pk
        sent_alerts = ScheduledAlertHit.objects.filter(
            hit_status=SCHEDULED_ALERT_HIT_STATUS.SENT
        )
        self.assertEqual(sent_alerts.count(), 1)

        # Send dly alerts after DAYS_TO_DELETE and check assertions.
        mock_date = now() + timedelta(days=DAYS_TO_DELETE + 1)
        with time_machine.travel(mock_date, tick=False):
            # Call dly command
            call_command("cl_send_scheduled_alerts", rate=Alert.DAILY)

        # 1 additional Alert email should be sent.
        self.assertEqual(len(mail.outbox), 2)
        # No additional Webhook event should be sent.
        self.assertEqual(webhook_events.count(), 2)
        # The Old Scheduled Alert Hit should be deleted and the most recent one
        # is now in SENT status.
        self.assertEqual(all_alert_hits.count(), 1)
        self.assertEqual(
            all_alert_hits[0].hit_status, SCHEDULED_ALERT_HIT_STATUS.SENT
        )
        self.assertEqual(all_alert_hits[0].pk, scheduled_alert_pk)

        with self.captureOnCommitCallbacks(execute=True):
            # Create a MONTHLY Alert
            dly_alert_2 = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.MONTHLY,
                name="Test Alert OA MONTHLY",
                query="q=Monthly+Hit&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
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
            # Schedule the MONTHLY Alert hit.
            oral_argument_3 = AudioWithParentsFactory.create(
                case_name="Monthly+Hit",
                docket__court=self.court_1,
                docket__date_argued=now().date(),
                docket__docket_number="19-5735",
            )

        # Now we should have 1 scheduled Alert hit and 1 sent Alert hit.
        self.assertEqual(all_alert_hits.count(), 2)
        schedule_alerts = ScheduledAlertHit.objects.filter(
            hit_status=SCHEDULED_ALERT_HIT_STATUS.SCHEDULED
        )
        self.assertEqual(schedule_alerts.count(), 1)
        sent_alerts = ScheduledAlertHit.objects.filter(
            hit_status=SCHEDULED_ALERT_HIT_STATUS.SENT
        )
        self.assertEqual(sent_alerts.count(), 1)

        # Send dly alerts after DAYS_TO_DELETE and check assertions.
        mock_date = now() + timedelta(days=2 * DAYS_TO_DELETE + 1)
        with time_machine.travel(mock_date, tick=False):
            # Call dly command
            call_command("cl_send_scheduled_alerts", rate=Alert.DAILY)

        # After 2*DAYS_TO_DELETE also scheduled Alerts hits are removed.
        self.assertEqual(all_alert_hits.count(), 0)

        dly_alert.delete()
        dly_alert_2.delete()
        oral_argument.delete()
        oral_argument_2.delete()
        oral_argument_3.delete()

    @override_settings(SCHEDULED_ALERT_HITS_LIMIT=3)
    def test_scheduled_hits_limit(self, mock_abort_audio):
        """Confirm we only store the max number of alert hits set in settings."""
        with self.captureOnCommitCallbacks(execute=True):
            alert_1 = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily 1",
                query="q=USA+vs+Bank+&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            alert_2 = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily 2",
                query="q=Texas+vs+Corp&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            alert_3 = AlertFactory(
                user=self.user_profile_2.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily 3",
                query="q=Texas+vs+Corp&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )

        oa_created = []
        for i in range(4):
            with self.captureOnCommitCallbacks(execute=True):
                oral_argument = AudioWithParentsFactory.create(
                    case_name="USA vs Bank",
                    docket__court=self.court_1,
                    docket__date_argued=now().date(),
                    docket__docket_number="19-5735",
                )
                oa_created.append(oral_argument)

                if i in (1, 2):
                    # Only schedule two hits for this one.
                    oral_argument_2 = AudioWithParentsFactory.create(
                        case_name="Texas vs Corp",
                        docket__court=self.court_1,
                        docket__date_argued=now().date(),
                        docket__docket_number="20-5030",
                    )
                    oa_created.append(oral_argument_2)

        # Call dly command
        call_command("cl_send_scheduled_alerts", rate=Alert.DAILY)

        # Two emails should be sent, one for user_profile and one for user_profile_2
        self.assertEqual(len(mail.outbox), 2)
        emails_by_recipient = {email.to[0]: email for email in mail.outbox}
        first_email = emails_by_recipient[self.user_profile.user.email]
        second_email = emails_by_recipient[self.user_profile_2.user.email]

        # Confirm emails contains the hits+ count.
        self.assertIn(
            f"had {settings.SCHEDULED_ALERT_HITS_LIMIT}+ hits",
            first_email.body,
        )
        # No "+" if hits do not reach the SCHEDULED_ALERT_HITS_LIMIT.
        self.assertIn(
            "had 2 hits",
            second_email.body,
        )

        # Confirm each email contains the max number of hits for each alert.
        self.assertEqual(
            first_email.body.count("USA vs Bank"),
            settings.SCHEDULED_ALERT_HITS_LIMIT,
        )
        self.assertEqual(
            first_email.body.count("Texas vs Corp"),
            2,
        )
        self.assertEqual(
            second_email.body.count("Texas vs Corp"),
            2,
        )

        for oa in oa_created:
            oa.delete()

        alert_1.delete()
        alert_2.delete()
        alert_3.delete()


@override_settings(ELASTICSEARCH_DISABLED=True)
class SearchAlertsIndexingCommandTests(ESIndexTestCase, TestCase):
    """Test the cl_index_search_alerts command."""

    @classmethod
    def setUpTestData(cls):
        cls.user_profile = UserProfileWithParentsFactory()
        cls.user_profile_2 = UserProfileWithParentsFactory()

        cls.search_alert = AlertFactory(
            user=cls.user_profile.user,
            rate=Alert.REAL_TIME,
            name="Test Alert OA",
            query="q=RT+Test+OA&type=oa",
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )
        cls.search_alert_2 = AlertFactory(
            user=cls.user_profile_2.user,
            rate=Alert.REAL_TIME,
            name="Test Alert OA 2",
            query="q=RT+Test+OA&type=oa",
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )
        cls.search_alert_3 = AlertFactory(
            user=cls.user_profile.user,
            rate=Alert.DAILY,
            name="Test Alert OA Daily",
            query="q=Test+OA&type=oa",
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )
        cls.search_alert_4 = AlertFactory(
            user=cls.user_profile.user,
            rate=Alert.WEEKLY,
            name="Test Alert OA Weekly",
            query="q=Test+OA&type=oa",
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )
        cls.search_alert_5 = AlertFactory(
            user=cls.user_profile.user,
            rate=Alert.MONTHLY,
            name="Test Alert OA Monthly",
            query="q=Test+OA&type=oa",
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )
        cls.search_alert_6 = AlertFactory(
            user=cls.user_profile.user,
            rate=Alert.MONTHLY,
            name="Test Alert O RT",
            query="q=Test+Opinion Alert",
            alert_type=SEARCH_TYPES.OPINION,
        )

    def tearDown(self) -> None:
        self.delete_index("alerts.Alert")
        self.create_index("alerts.Alert")

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=20)
    @mock.patch("cl.alerts.management.commands.cl_index_search_alerts.logger")
    def test_cl_index_search_alerts_command(self, mock_logger):
        """Confirm the command only index the right Alerts into the ES."""
        s = AudioPercolator.search().query("match_all")
        response = s.execute()
        response_dict = response.to_dict()
        self.assertEqual(response_dict["hits"]["total"]["value"], 0)

        # Call cl_index_search_alerts command.
        call_command(
            "cl_index_search_alerts",
            pk_offset=0,
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )

        s = AudioPercolator.search().query("match_all")
        response = s.execute()
        response_dict = response.to_dict()
        # Only OA Alerts should be indexed.
        self.assertEqual(response_dict["hits"]["total"]["value"], 5)

        pks_alerts_compare = [
            self.search_alert.pk,
            self.search_alert_2.pk,
            self.search_alert_3.pk,
            self.search_alert_4.pk,
            self.search_alert_5.pk,
        ]
        for alert_pk in pks_alerts_compare:
            self.assertTrue(
                AudioPercolator.exists(id=alert_pk),
                msg=f"Alert id: {alert_pk} was not indexed.",
            )

        # Call cl_index_search_alerts command for a not supported query type:
        call_command(
            "cl_index_search_alerts",
            pk_offset=0,
            alert_type=SEARCH_TYPES.PEOPLE,
        )

        mock_logger.info.assert_called_with(
            "'%s' Alert type indexing is not supported yet.",
            SEARCH_TYPES.PEOPLE,
        )

    @mock.patch("cl.alerts.management.commands.cl_index_search_alerts.logger")
    def test_index_from_pk_offset(self, mock_logger):
        """Confirm elements with pk lt pk_offset are omitted from  indexing."""
        # Call cl_index_search_alerts command.
        call_command(
            "cl_index_search_alerts",
            pk_offset=self.search_alert_3.pk,
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )

        s = AudioPercolator.search().query("match_all")
        response = s.execute()
        response_dict = response.to_dict()
        # Only 3 elements should be indexed.
        self.assertEqual(response_dict["hits"]["total"]["value"], 3)

        pks_alerts_compare = [
            self.search_alert_3.pk,
            self.search_alert_4.pk,
            self.search_alert_5.pk,
        ]
        for alert_pk in pks_alerts_compare:
            self.assertTrue(
                AudioPercolator.exists(id=alert_pk),
                msg=f"Alert id: {alert_pk} was not indexed.",
            )

    def test_avoid_indexing_no_valid_alert_query(self):
        """Confirm invalid alert queries are not indexed."""
        with self.captureOnCommitCallbacks(execute=True):
            not_valid_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily 2",
                query="q=DLY+Test+V2&type=oa&argued_after=1",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
            valid_alert = AlertFactory(
                user=self.user_profile.user,
                rate=Alert.DAILY,
                name="Test Alert OA Daily 2",
                query="q=DLY+Test+V2&type=oa",
                alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
            )
        # Call cl_index_search_alerts command.
        call_command(
            "cl_index_search_alerts",
            pk_offset=not_valid_alert.pk,
            alert_type=SEARCH_TYPES.ORAL_ARGUMENT,
        )

        s = AudioPercolator.search().query("match_all")
        response = s.execute()
        response_dict = response.to_dict()
        # Only 1 element should be indexed (valid_alert).
        self.assertEqual(response_dict["hits"]["total"]["value"], 1)
        self.assertTrue(
            AudioPercolator.exists(id=valid_alert.pk),
            msg=f"Alert id: {valid_alert.pk} was not indexed.",
        )


class FetchAllSearchAlertsResultsTest(SimpleTestCase):
    class FakeHits:
        def __init__(self, total, markers):
            self.total = SimpleNamespace(value=total)
            self.hits = [
                SimpleNamespace(meta=SimpleNamespace(sort=[marker]))
                for marker in markers
            ]

        def __iter__(self):
            return iter(self.hits)

        def __getitem__(self, item):
            return self.hits[item]

    @classmethod
    def make_response(cls, total, *markers):
        return SimpleNamespace(hits=cls.FakeHits(total, markers))

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=1)
    @mock.patch("cl.alerts.utils.percolate_es_document")
    def test_paginates_dataclass_responses(self, mock_percolate):
        initial = PercolatorResponses(
            self.make_response(3, "main-1"),
            self.make_response(1, "rd-1"),
            self.make_response(1, "d-1"),
        )
        mock_percolate.side_effect = [
            PercolatorResponses(
                self.make_response(3, "main-2"),
                self.make_response(1, "rd-2"),
                self.make_response(1, "d-2"),
            ),
            PercolatorResponses(
                self.make_response(3, "main-3"),
                self.make_response(1, "rd-3"),
                self.make_response(1, "d-3"),
            ),
        ]

        main_hits, rd_hits, d_hits = fetch_all_search_alerts_results(
            initial, "document-id", "percolator-index"
        )

        self.assertEqual(len(main_hits), 3)
        self.assertEqual(len(rd_hits), 3)
        self.assertEqual(len(d_hits), 3)
        self.assertEqual(mock_percolate.call_count, 2)

    @override_settings(ELASTICSEARCH_PAGINATION_BATCH_SIZE=1)
    @mock.patch("cl.alerts.utils.percolate_es_document")
    def test_handles_empty_auxiliary_responses(self, mock_percolate):
        initial = PercolatorResponses(
            self.make_response(2, "main-1"),
            self.make_response(0),
            self.make_response(0),
        )
        mock_percolate.return_value = PercolatorResponses(
            self.make_response(2, "main-2"), None, None
        )

        main_hits, rd_hits, d_hits = fetch_all_search_alerts_results(
            initial, "document-id", "percolator-index"
        )

        self.assertEqual(len(main_hits), 2)
        self.assertEqual(rd_hits, [])
        self.assertEqual(d_hits, [])
        mock_percolate.assert_called_once_with(
            "document-id",
            "percolator-index",
            main_search_after=["main-1"],
            rd_search_after=None,
            d_search_after=None,
        )


class OneClickUnsubscribeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user_profile = UserProfileWithParentsFactory()
        cls.alert = DocketAlertWithParentsFactory(
            docket__source=Docket.RECAP,
            user=cls.user_profile.user,
        )

    def test_can_unsubscribe_docket_alert_with_post_request(self):
        """Confirm the one click unsubscribe endpoint updates the alert state."""
        self.assertEqual(self.alert.alert_type, DocketAlert.SUBSCRIPTION)

        response = self.client.post(
            reverse(
                "one_click_docket_alert_unsubscribe",
                args=[self.alert.secret_key],
            )
        )
        self.alert.refresh_from_db()

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(self.alert.alert_type, DocketAlert.UNSUBSCRIPTION)

        # check unsubscription confirmation email
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("[Unsubscribed]", mail.outbox[0].subject)


@override_settings(EMAIL_BACKEND="cl.lib.email_backends.EmailBackend")
class EmailWithSurrogatesTest(TestCase):
    def setUp(self):
        EmailSent.objects.all().delete()

    @mock.patch("django_ses.SESBackend.get_rate_limit", return_value=10)
    def test_can_send_mail_with_surrogate_pairs(self, mock_backend):
        send_mail(
            "Test surrogate pairs",
            "government interest.\udce2\udc80\udc9d Saxe v. State Coll.",
            "from@example.com",
            ["to@example.com"],
        )
        # checks the message is properly stored in the DB
        self.assertEqual(EmailSent.objects.count(), 1)
        email = EmailSent.objects.first()
        self.assertEqual(
            email.plain_text,
            "government interest.” Saxe v. State Coll.\n",
        )
