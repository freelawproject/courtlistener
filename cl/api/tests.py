import json
import time
from collections import OrderedDict, defaultdict
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from typing import Any
from unittest import mock
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import time_machine
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.humanize.templatetags.humanize import intcomma, ordinal
from django.contrib.sites.models import Site
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.db.models import Prefetch
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.test.client import AsyncClient, AsyncRequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now
from django.utils.xmlutils import UnserializableContentError
from lxml import html as lhtml
from redis.exceptions import (
    OutOfMemoryError,  # pyrefly:ignore[missing-module-attribute] Missing from the types-redis stubs, but redis-py has it
)
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.pagination import Cursor, CursorPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView
from rest_framework_xml.renderers import XMLRenderer
from waffle.models import Flag
from waffle.testutils import override_flag, override_switch
lazy from rest_framework.throttling import BaseThrottle

from cl.alerts.api_views import DocketAlertViewSet, SearchAlertViewSet
from cl.api.api_permissions import V3APIPermission
from cl.api.constants import LEVEL_TO_RATES, TIER_3_RATES
from cl.api.factories import (
    APIThrottleFactory,
    WebhookEventFactory,
    WebhookFactory,
)
from cl.api.models import (
    WEBHOOK_EVENT_STATUS,
    APIThrottle,
    ThrottleType,
    WebhookEvent,
    WebhookEventType,
)
from cl.api.pagination import VersionBasedPagination
from cl.api.utils import (
    DOUBLE_API_THROTTLES_SWITCH,
    CitationCountRateThrottle,
    CloudFrontAnonRateThrottle,
    EventCounterThrottle,
    ExceptionalUserRateThrottle,
    FetchRateThrottle,
    LoggingMixin,
    TagRateThrottle,
    apply_membership_throttles,
    clear_membership_throttles,
    detect_unknown_filter_params,
    get_all_throttle_overrides,
    get_logging_prefix,
    get_user_api_usage,
    invert_user_logs,
    is_valid_filter_param,
    promo_doubling_applies,
    promo_switch_is_active,
)
from cl.api.views import make_court_variable
from cl.api.webhooks import send_webhook_event
from cl.audio.api_views import AudioViewSet
from cl.audio.audio_sources import AudioSources
from cl.audio.factories import AudioFactory
from cl.disclosures.api_views import (
    AgreementViewSet,
    DebtViewSet,
    FinancialDisclosureViewSet,
    GiftViewSet,
    InvestmentViewSet,
    NonInvestmentIncomeViewSet,
    ReimbursementViewSet,
    SpouseIncomeViewSet,
)
from cl.disclosures.api_views import (
    PositionViewSet as DisclosurePositionViewSet,
)
from cl.disclosures.models import Investment
from cl.donate.factories import NeonMembershipFactory
from cl.donate.models import (
    MembershipPaymentStatus,
    NeonMembership,
    NeonMembershipLevel,
)
from cl.favorites.api_views import DocketTagViewSet, UserTagViewSet
from cl.favorites.models import GenericCount
from cl.lib.decorators import clear_tiered_cache
from cl.lib.redis_utils import get_redis_interface
from cl.lib.test_helpers import AudioTestCase, SimpleUserDataMixin
from cl.lib.url_utils import BASE_URL
from cl.people_db.api_views import (
    ABARatingViewSet,
    AttorneyViewSet,
    EducationViewSet,
    PartyViewSet,
    PersonViewSet,
    PoliticalAffiliationViewSet,
    RetentionEventViewSet,
    SchoolViewSet,
    SourceViewSet,
)
from cl.people_db.api_views import (
    PositionViewSet as PeoplePositionViewSet,
)
from cl.people_db.factories import (
    AttorneyFactory,
    AttorneyOrganizationFactory,
    PartyFactory,
    PartyTypeFactory,
    RoleFactory,
)
from cl.people_db.models import Attorney
from cl.recap.factories import (
    FjcIntegratedDatabaseFactory,
    ProcessingQueueFactory,
)
from cl.recap.views import (
    EmailProcessingQueueViewSet,
    FjcIntegratedDatabaseViewSet,
    PacerDocIdLookupViewSet,
    PacerFetchRequestViewSet,
    PacerProcessingQueueViewSet,
)
from cl.search.api_renderers import SafeXMLRenderer
from cl.search.api_views import (
    CourtViewSet,
    DocketEntryViewSet,
    DocketViewSet,
    OpinionClusterViewSet,
    OpinionsCitedViewSet,
    OpinionViewSet,
    OriginatingCourtInformationViewSet,
    RECAPDocumentViewSet,
    SCOTUSDocketEntryViewSet,
    ScotusDocketMetadataViewSet,
    SCOTUSDocumentViewSet,
    TagViewSet,
    TexasDocketEntryViewSet,
    TexasDocumentViewSet,
)
from cl.search.factories import (
    BankruptcyInformationFactory,
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterWithChildrenAndParentsFactory,
    OpinionClusterWithParentsFactory,
    OpinionWithParentsFactory,
    RECAPDocumentFactory,
)
from cl.search.filters import CourtFilter, DocketFilter, OpinionFilter
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    SEARCH_TYPES,
    Citation,
    ClusterRedirection,
    Court,
    Docket,
    DocketEntry,
    Opinion,
    OriginatingCourtInformation,
    RECAPDocument,
)
from cl.stats.models import Event
from cl.tests.cases import (
    ESIndexTestCase,
    TestCase,
)
from cl.tests.utils import MockResponse, make_client
from cl.users.factories import UserFactory, UserProfileWithParentsFactory
from cl.users.models import UserProfile
from cl.visualizations.api_views import JSONViewSet, VisualizationViewSet


class BasicAPIPageTest(ESIndexTestCase, TestCase):
    """Test the basic views."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("search.OpinionCluster")

    def setUp(self) -> None:
        self.async_client = AsyncClient()

    async def test_api_root(self) -> None:
        r = await self.async_client.get(
            reverse("api-root", kwargs={"version": "v4"}),
            HTTP_ACCEPT="text/html",
        )
        self.assertEqual(r.status_code, 200)

    async def test_options_request(self) -> None:
        r = await self.async_client.options(reverse("court_index"))
        self.assertEqual(r.status_code, 200)

    async def test_court_index(self) -> None:
        r = await self.async_client.get(reverse("court_index"))
        self.assertEqual(r.status_code, 200)

    async def test_drf_login_redirects_to_sign_in(self) -> None:
        """Is DRF's browsable-API login page pointed at our own?

        Its own login view skips the ratelimiting, redirect sanitizing and
        confirmed-email check that /sign-in/ has.
        """
        r = await self.async_client.get(reverse("drf_login_redirect"))
        self.assertRedirects(
            r, reverse("sign-in"), fetch_redirect_response=False
        )

    async def test_wiki_data_endpoint(self) -> None:
        """Does the wiki data endpoint return the expected JSON structure?"""
        await caches["default"].adelete("wiki-data")
        r = await self.async_client.get(reverse("wiki_data"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/json")
        data = json.loads(r.content)
        expected_keys = {
            "court_count",
            "citation_count",
            "alerts_sent_count",
            "citation_lookup",
            "financial_disclosures",
            "alerts",
            "rss_feeds",
            "prayers",
            "feeds",
            "podcasts",
        }
        self.assertEqual(set(data.keys()), expected_keys)
        self.assertIsInstance(data["court_count"], int)
        self.assertIsInstance(data["citation_count"], int)
        self.assertIsInstance(data["alerts_sent_count"], int)
        citation = data["citation_lookup"]
        self.assertIn("throttle_count", citation)
        self.assertIn("throttle_period", citation)
        self.assertIn("max_per_request", citation)
        self.assertIn("disclosures", data["financial_disclosures"])
        self.assertIn("investments", data["financial_disclosures"])
        alerts = data["alerts"]
        self.assertIsInstance(alerts["max_free_docket_alerts"], int)
        self.assertIsInstance(alerts["docket_alert_recap_bonus"], int)
        self.assertIsInstance(alerts["rt_alerts_sending_rate"], int)
        self.assertIsInstance(alerts["max_attorneys_to_percolate"], int)
        for key in ("full", "partial", "none"):
            self.assertIsInstance(data["rss_feeds"][key], str)
        prayers = data["prayers"]
        self.assertIsInstance(prayers["daily_quota"], int)
        self.assertEqual(
            prayers["member_daily_quota"], prayers["daily_quota"] * 3
        )
        self.assertIsInstance(prayers["granted_count"], int)
        self.assertIsInstance(prayers["distinct_users"], int)
        self.assertIsInstance(prayers["distinct_documents"], int)
        self.assertIsInstance(prayers["total_cost"], str)
        self.assertIsInstance(data["feeds"]["opinion_courts"], str)
        self.assertIsInstance(data["podcasts"]["oral_argument_courts"], str)

    async def test_wiki_coverage_data_endpoint(self) -> None:
        """Does the coverage data endpoint return the expected JSON structure?"""
        await caches["default"].adelete("wiki-coverage-data")
        r = await self.async_client.get(reverse("wiki_coverage_data"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/json")
        data = json.loads(r.content)
        expected_keys = {"judges", "oral_arguments", "financial_disclosures"}
        self.assertEqual(set(data.keys()), expected_keys)
        self.assertIsInstance(data["judges"]["count"], int)
        self.assertIn("duration_minutes", data["oral_arguments"])
        financial_disclosures = data["financial_disclosures"]
        for key in (
            "disclosures",
            "investments",
            "positions",
            "agreements",
            "non_investment_income",
            "spousal_income",
            "reimbursements",
            "gifts",
            "debts",
        ):
            self.assertIsInstance(financial_disclosures[key], int)

    async def test_wiki_coverage_data_rounds_oa_duration(self) -> None:
        """Is the total oral argument duration rounded to the nearest minute?

        The wiki renders this value as-is, so CourtListener has to do the
        rounding itself rather than serving a raw float.
        """
        await caches["default"].adelete("wiki-coverage-data")
        await sync_to_async(AudioFactory)(duration=250)
        r = await self.async_client.get(reverse("wiki_coverage_data"))
        data = json.loads(r.content)
        duration_minutes = data["oral_arguments"]["duration_minutes"]
        self.assertIsInstance(duration_minutes, int)
        self.assertEqual(duration_minutes, 4)


class APIOptionsTest(TestCase):
    """OPTIONS lists the fields an endpoint returns."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the user who makes the requests."""
        cls.user = UserFactory()

    async def get_options(self, view_name: str) -> dict[str, Any]:
        """Return the v4 OPTIONS response for a view name."""
        await self.async_client.aforce_login(self.user)
        r = await self.async_client.options(
            reverse(view_name, kwargs={"version": "v4"})
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return r.json()

    async def test_writable_endpoint_lists_fields(self) -> None:
        """Are fields listed at the top level, and still under POST?"""
        data = await self.get_options("court-list")
        self.assertIn("full_name", data["fields"])
        self.assertEqual(data["fields"], data["actions"]["POST"])

    async def test_endpoints_without_fields(self) -> None:
        """Do endpoints without GET or a serializer leave fields out?"""
        for view_name in ("increment-event-list", "search-list", "api-root"):
            with self.subTest(view_name=view_name):
                self.assertNotIn("fields", await self.get_options(view_name))

    async def test_view_without_serializer_class(self) -> None:
        """Do views that inherit get_serializer but set no class still work?"""
        await self.async_client.aforce_login(self.user)
        r = await self.async_client.options(reverse("webhooks-render-form"))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertNotIn("fields", r.json())


@override_settings(WAFFLE_CACHE_PREFIX="test_jurisdictions_v2_waffle")
@override_flag("use_new_design", active=True)
class JurisdictionsV2TemplateTest(TestCase):
    """Row markup of the v2 jurisdictions table that the template builds itself.

    `WAFFLE_CACHE_PREFIX` isolates the flag cache from parallel workers, see
    `DocketPageV2TemplateTest`.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        # Pin the jurisdiction: make_court_variable() drops TESTING_COURT rows,
        # and the factory's random choice would otherwise hit it sometimes.
        cls.with_url = CourtFactory(
            id="v2withurl", jurisdiction="F", url="https://example.com/"
        )
        cls.without_url = CourtFactory(id="v2nourl", jurisdiction="F", url="")
        cls.unsafe_url = CourtFactory(
            id="v2badurl", jurisdiction="F", url="javascript:alert(1)"
        )

    async def test_row_links(self) -> None:
        """Does every court link to its search, and only courts with an http(s) URL to a homepage?"""
        r = await self.async_client.get(reverse("court_index"))
        tbody = lhtml.fromstring(r.content).findall(".//tbody")[0]
        search_url = reverse("show_results")
        expected = (
            (self.with_url, [self.with_url.url]),
            (self.without_url, []),
            (self.unsafe_url, []),
        )
        for court, homepage_links in expected:
            with self.subTest(court=court.pk):
                search_href = (
                    f"{search_url}?q=&court_{court.pk}=on&order_by=score+desc"
                )
                rows = [
                    row
                    for row in tbody.findall("tr")
                    if any(
                        a.get("href") == search_href
                        for a in row.findall(".//a")
                    )
                ]
                self.assertEqual(len(rows), 1)
                self.assertEqual(
                    [
                        a.get("href")
                        for a in rows[0].findall(".//a")
                        if a.get("class") == "links-external"
                    ],
                    homepage_links,
                )


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        },
    }
)
class WikiDataRssFeedTests(TestCase):
    """Test the payload rendered by the wiki-data endpoint."""

    @classmethod
    def setUpTestData(cls):
        cls.scraped_court = CourtFactory(
            full_name="Supreme Court of Testlandia",
            has_opinion_scraper=True,
            has_oral_argument_scraper=True,
        )
        cls.full_fd = CourtFactory(
            jurisdiction=Court.FEDERAL_DISTRICT,
            short_name="D. Full Feed",
            position=940.1,
            pacer_has_rss_feed=True,
            pacer_rss_entry_types="all",
        )
        cls.full_fd_two = CourtFactory(
            jurisdiction=Court.FEDERAL_DISTRICT,
            short_name="D. Full Two",
            position=940.2,
            pacer_has_rss_feed=True,
            pacer_rss_entry_types="all",
        )
        cls.full_fd_three = CourtFactory(
            jurisdiction=Court.FEDERAL_DISTRICT,
            short_name="D. Full Three",
            position=940.3,
            pacer_has_rss_feed=True,
            pacer_rss_entry_types="all",
        )
        cls.full_f = CourtFactory(
            jurisdiction=Court.FEDERAL_APPELLATE,
            short_name="Full Feed Circuit",
            pacer_has_rss_feed=True,
            pacer_rss_entry_types="all",
        )
        cls.partial_fb = CourtFactory(
            jurisdiction=Court.FEDERAL_BANKRUPTCY,
            short_name="Bankr. D. Partial",
            pacer_has_rss_feed=True,
            pacer_rss_entry_types="order, motion",
        )
        cls.no_feed_fd = CourtFactory(
            jurisdiction=Court.FEDERAL_DISTRICT,
            short_name="D. No Feed",
            pacer_has_rss_feed=False,
        )

    def setUp(self) -> None:
        self.async_client = AsyncClient()
        caches["default"].delete("wiki-data")

    async def test_rss_feed_markdown(self) -> None:
        """Are courts rendered into the right RSS feed markdown sections?"""
        r = await self.async_client.get(reverse("wiki_data"))
        self.assertEqual(r.status_code, 200)
        rss_feeds = json.loads(r.content)["rss_feeds"]

        full = rss_feeds["full"]
        self.assertIn("# District Courts", full)
        # Three courts flow into a two-column table reading top to bottom,
        # then left to right.
        self.assertIn("| D. Full Feed | D. Full Three |", full)
        self.assertIn("| D. Full Two |  |", full)
        # Appellate courts are omitted from the full feed section.
        self.assertNotIn("Full Feed Circuit", full)

        partial = rss_feeds["partial"]
        self.assertIn("# Bankruptcy Courts", partial)
        self.assertIn("| Court | Docket Entry Types |", partial)
        self.assertIn("| Bankr. D. Partial | order, motion |", partial)

        none_feed = rss_feeds["none"]
        self.assertIn("# District Courts", none_feed)
        self.assertIn("D. No Feed", none_feed)
        # Courts with feeds don't appear in the no-feed section.
        self.assertNotIn("D. Full Feed", none_feed)

    async def test_court_link_list_markdown(self) -> None:
        """Are scraped courts rendered as markdown link lists?"""
        r = await self.async_client.get(reverse("wiki_data"))
        self.assertEqual(r.status_code, 200)
        data = json.loads(r.content)

        pk = self.scraped_court.pk
        feed_url = BASE_URL + reverse(
            "jurisdiction_feed", kwargs={"court": pk}
        )
        self.assertIn(
            f"- [Supreme Court of Testlandia]({feed_url})",
            data["feeds"]["opinion_courts"],
        )
        podcast_url = BASE_URL + reverse(
            "jurisdiction_podcast", kwargs={"court": pk}
        )
        self.assertIn(
            f"- [Supreme Court of Testlandia]({podcast_url})",
            data["podcasts"]["oral_argument_courts"],
        )
        # Courts without scrapers don't appear in either list.
        self.assertNotIn("D. Full Feed", data["feeds"]["opinion_courts"])
        self.assertNotIn(
            "D. Full Feed", data["podcasts"]["oral_argument_courts"]
        )

    @patch("cl.api.views.get_total_estimate_count", return_value=12345)
    async def test_citation_count_uses_estimate(
        self, mock_estimate: MagicMock
    ) -> None:
        """Is citation_count read from Postgres's estimate, not COUNT(*)?

        An exact count of the citations table outlasts the request timeout
        in production, and the payload is only cached once it's built, so
        an exact count leaves the endpoint timing out on every request.
        """
        r = await self.async_client.get(reverse("wiki_data"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(json.loads(r.content)["citation_count"], 12345)
        mock_estimate.assert_called_once_with(Citation._meta.db_table)

    async def test_bust_cache_param(self) -> None:
        """Does ?bust_cache rebuild the cached response for staff only?

        Both wiki-data endpoints share the same get_or_build_wiki_json()
        caching logic, so one parametrized test covers both instead of
        duplicating it per endpoint.
        """
        non_staff = await sync_to_async(UserFactory)(is_staff=False)
        staff = await sync_to_async(UserFactory)(is_staff=True)
        cases = [
            ("wiki_data", "wiki-data", "rss_feeds"),
            (
                "wiki_coverage_data",
                "wiki-coverage-data",
                "financial_disclosures",
            ),
        ]
        for url_name, cache_key, marker_key in cases:
            with self.subTest(url_name=url_name):
                # A fresh, logged-out client per case, so the previous
                # case's aforce_login(staff) can't leak into this one's
                # anonymous/non-staff assertions.
                self.async_client = AsyncClient()
                sentinel = {"sentinel": True}
                await caches["default"].aset(cache_key, sentinel)

                # Without the param, the cached payload is served.
                r = await self.async_client.get(reverse(url_name))
                self.assertEqual(json.loads(r.content), sentinel)

                # Anonymous and non-staff users can't bust the cache.
                r = await self.async_client.get(
                    reverse(url_name), {"bust_cache": ""}
                )
                self.assertEqual(json.loads(r.content), sentinel)
                await self.async_client.aforce_login(non_staff)
                r = await self.async_client.get(
                    reverse(url_name), {"bust_cache": ""}
                )
                self.assertEqual(json.loads(r.content), sentinel)

                # Staff can: the response is rebuilt and re-cached.
                await self.async_client.aforce_login(staff)
                r = await self.async_client.get(
                    reverse(url_name), {"bust_cache": ""}
                )
                data = json.loads(r.content)
                self.assertIn(marker_key, data)
                cached = await caches["default"].aget(cache_key)
                self.assertIn(marker_key, cached)

    @patch("cl.search.selectors.get_total_estimate_count", return_value=54321)
    async def test_fd_counts_use_estimates(
        self, mock_estimate: MagicMock
    ) -> None:
        """Are financial disclosure counts read from Postgres's estimates?

        Exact counts of the bigger disclosure tables (e.g. investments) are
        too slow to run in a request, so the wiki endpoints time out if they
        use COUNT(*).
        """
        await caches["default"].adelete("wiki-coverage-data")
        r = await self.async_client.get(reverse("wiki_coverage_data"))
        self.assertEqual(r.status_code, 200)
        fd_data = json.loads(r.content)["financial_disclosures"]
        self.assertEqual(set(fd_data.values()), {54321})
        mock_estimate.assert_any_call(Investment._meta.db_table)


class CoverageTests(ESIndexTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("search.OpinionCluster")
        cls.court_scotus = CourtFactory(id="scotus", jurisdiction="F")
        cls.court_cand = CourtFactory(id="cand", jurisdiction="FD")

        cls.c_scotus_1 = OpinionClusterWithChildrenAndParentsFactory(
            case_name="Strickland v. Lorem.",
            docket=DocketFactory(
                court=cls.court_scotus, docket_number="123456"
            ),
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            date_filed=date(2000, 8, 15),
        )
        cls.c_scotus_2 = OpinionClusterWithChildrenAndParentsFactory(
            case_name="America vs Bank",
            docket=DocketFactory(
                court=cls.court_scotus, docket_number="34-2535"
            ),
            precedential_status=PRECEDENTIAL_STATUS.ERRATA,
            date_filed=date(2024, 6, 15),
        )
        cls.c_cand_1 = OpinionClusterWithChildrenAndParentsFactory(
            case_name="Johnson v. National",
            docket=DocketFactory(
                court=cls.court_cand, docket_number="36-2000"
            ),
            precedential_status=PRECEDENTIAL_STATUS.UNPUBLISHED,
            date_filed=date(1999, 7, 15),
        )
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.OPINION,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    async def test_make_court_variable(self) -> None:
        """Confirm opinions counts per court are properly returned."""
        r = get_redis_interface("CACHE")
        cache_count = r.keys(":1:court_counts_o")
        if cache_count:
            r.delete(*cache_count)
        courts = await make_court_variable()
        for court in courts:
            if court.pk == self.court_scotus.pk:
                self.assertEqual(2, court.count)
            if court.pk == self.court_cand.pk:
                self.assertEqual(1, court.count)


@mock.patch(
    "cl.api.utils.get_logging_prefix",
    return_value="api:test_counts",
)
class ApiQueryCountTests(TestCase):
    """Check that the number of queries for an API doesn't explode.

    I expect these tests to regularly need updating as new features are added
    to the APIs, but in the meantime, they're important checks because of how
    easy it is to explode the APIs. The issue that happens here is that if
    you're not careful, adding a related field to a model will add at least 20
    queries to each API request, one per returned item. This *kills*
    performance.
    """

    fixtures = [
        "test_objects_query_counts.json",
        "attorney_party.json",
    ]

    def clear_query_caches(self):
        """Resets all caches that may prevent query execution.

        Needed to ensure deterministic behavior of ``assertNumQueries`` (or
        after external changes to some Django database records).
        """
        self.addCleanup(Site.objects.clear_cache)
        self.addCleanup(ContentType.objects.clear_cache)

    def setUp(self) -> None:
        # Add the permissions to the user.
        up = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        ps = Permission.objects.filter(codename="has_recap_api_access")
        up.user.user_permissions.add(*ps)
        self.assertTrue(
            self.client.login(username="recap-user", password="password")
        )

        ProcessingQueueFactory.create(court_id="scotus", uploader=up.user)
        AudioFactory.create(docket_id=1)

        r = get_redis_interface("STATS")
        api_prefix = "api:test_counts.count"
        r.set(api_prefix, 101)
        self.clear_query_caches()
        # This call is a bit arbitrary, and intended to warm caches
        # so that we have consistent cache behavior for tests.
        self.client.get(reverse("audio-list", kwargs={"version": "v3"}))

    def tearDown(self) -> None:
        UserProfile.objects.all().delete()

    def test_audio_api_query_counts(self, mock_logging_prefix) -> None:
        with self.assertNumQueries(4):
            path = reverse("audio-list", kwargs={"version": "v3"})
            self.client.get(path)

    def test_no_bad_query_on_empty_parameters(
        self, mock_logging_prefix
    ) -> None:
        with CaptureQueriesContext(connection) as ctx:
            # Test issue 2066, ensuring that we ignore empty filters.
            path = reverse("docketentry-list", kwargs={"version": "v3"})
            self.client.get(path, {"docket__id": ""})
            for query in ctx.captured_queries:
                bad_query = 'IN (SELECT U0."id" FROM "search_docket" U0)'
                if bad_query in query["sql"]:
                    self.fail(
                        "DRF made a nasty query we thought we "
                        f"banished: {bad_query=}"
                    )

    def test_search_api_query_counts(self, mock_logging_prefix) -> None:
        with self.assertNumQueries(7):
            path = reverse("docket-list", kwargs={"version": "v3"})
            self.client.get(path)

        with self.assertNumQueries(6):
            path = reverse("docketentry-list", kwargs={"version": "v3"})
            self.client.get(path)

        with self.assertNumQueries(4):
            path = reverse("recapdocument-list", kwargs={"version": "v3"})
            self.client.get(path)

        with self.assertNumQueries(8):
            path = reverse("opinioncluster-list", kwargs={"version": "v3"})
            self.client.get(path)

        with self.assertNumQueries(5):
            path = reverse("opinion-list", kwargs={"version": "v3"})
            self.client.get(path)

        with self.assertNumQueries(2):
            path = reverse(
                "bankruptcyinformation-list", kwargs={"version": "v3"}
            )
            self.client.get(path)

    def test_party_endpoint_query_counts(self, mock_logging_prefix) -> None:
        with self.assertNumQueries(7):
            path = reverse("party-list", kwargs={"version": "v3"})
            self.client.get(path)

    def test_attorney_endpoint_query_counts(self, mock_logging_prefix) -> None:
        with self.assertNumQueries(4):
            path = reverse("attorney-list", kwargs={"version": "v3"})
            self.client.get(path)

    def test_recap_api_query_counts(self, mock_logging_prefix) -> None:
        with self.assertNumQueries(3):
            path = reverse("processingqueue-list", kwargs={"version": "v3"})
            self.client.get(path)

        with self.assertNumQueries(3):
            path = reverse("fast-recapdocument-list", kwargs={"version": "v3"})
            self.client.get(path, {"pacer_doc_id": "17711118263"})

    def test_recap_api_required_filter(self, mock_logging_prefix) -> None:
        path = reverse("fast-recapdocument-list", kwargs={"version": "v3"})
        r = self.client.get(path, {"pacer_doc_id": "17711118263"})
        self.assertEqual(r.status_code, HTTPStatus.OK)
        r = self.client.get(path, {"pacer_doc_id__in": "17711118263,asdf"})
        self.assertEqual(r.status_code, HTTPStatus.OK)

    def test_count_on_query_counts(self, mock_logging_prefix) -> None:
        """Check that a v4 API request with param `count=on` only performs 2 queries to the database: one to check the authenticated user, and another to select the count."""
        with CaptureQueriesContext(connection) as ctx:
            path = reverse("audio-list", kwargs={"version": "v4"})
            params = {"count": "on"}
            self.client.get(path, params)

        self.assertEqual(
            len(ctx.captured_queries),
            2,
            msg=f"{len(ctx.captured_queries)} queries executed, 2 expected",
        )

        executed_queries = [query["sql"] for query in ctx.captured_queries]
        expected_queries = [
            'FROM "auth_user" WHERE "auth_user"."id" =',
            'SELECT COUNT(*) AS "__count"',
        ]
        for executed_query, expected_fragment in zip(
            executed_queries, expected_queries
        ):
            self.assertIn(
                expected_fragment,
                executed_query,
                msg=f"Expected query fragment not found: {expected_fragment}",
            )

    def test_standard_request_no_count_query(
        self, mock_logging_prefix
    ) -> None:
        """Check that a v4 API request without param `count=on` doesn't perform a count query."""
        with CaptureQueriesContext(connection) as ctx:
            path = reverse("docket-list", kwargs={"version": "v4"})
            self.client.get(path)

        executed_queries = [query["sql"] for query in ctx.captured_queries]
        for sql in executed_queries:
            self.assertNotIn(
                'SELECT COUNT(*) AS "__count"',
                sql,
                msg="Unexpected COUNT query found in standard request.",
            )


class ApiEventCreationTestCase(TestCase):
    """Check that events are created properly."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory.create()

    def setUp(self) -> None:
        self.r = get_redis_interface("STATS")
        self.flush_stats()
        self.endpoint_name = "audio-list"

    def tearDown(self) -> None:
        self.flush_stats()

    def flush_stats(self) -> None:
        # Flush existing stats (else previous tests cause issues)
        keys = self.r.keys("api:*")
        if keys:
            self.r.delete(*keys)

    async def hit_the_api(self, api_version) -> None:
        path = reverse("audio-list", kwargs={"version": f"{api_version}"})
        request = AsyncRequestFactory().get(path)

        # Create the view and change the milestones to be something we can test
        # (Otherwise, we need to make 1,000 requests in this test)
        view = AudioViewSet.as_view({"get": "list"})
        view.milestones = [1]

        # Set the attributes needed in the absence of middleware
        request.user = self.user
        await sync_to_async(view)(request, version=f"{api_version}")

    @mock.patch("cl.api.utils.create_or_update_zoho_account")
    @mock.patch(
        "cl.api.utils.get_logging_prefix",
        return_value="api:Test",
    )
    @mock.patch.object(LoggingMixin, "milestones", new=[1])
    async def test_are_v3_events_created_properly(
        self, mock_logging_prefix, mock_zoho_task
    ) -> None:
        """Are event objects created as v3 API requests are made?"""
        await self.hit_the_api("v3")

        expected_event_count = 2
        self.assertEqual(expected_event_count, await Event.objects.acount())
        event_descriptions = {
            event.description async for event in Event.objects.all()
        }
        expected_descriptions = set()
        expected_descriptions.add("API v3 has logged 1 total requests.")
        expected_descriptions.add(
            f"User '{self.user.username}' has placed their 1st API v3 request."
        )
        self.assertEqual(event_descriptions, expected_descriptions)
        mock_zoho_task.delay.assert_not_called()

    @mock.patch("cl.api.utils.tag_zoho_record")
    @mock.patch("cl.api.utils.create_or_update_zoho_account")
    @mock.patch(
        "cl.api.utils.get_logging_prefix",
        return_value="api:Test",
    )
    @mock.patch.object(LoggingMixin, "milestones", new=[1])
    async def test_are_v4_events_created_properly(
        self, mock_logging_prefix, mock_zoho_task, mock_tag_task
    ) -> None:
        """Are event objects created as V4 API requests are made?"""
        await self.hit_the_api("v4")

        expected_event_count = 2
        self.assertEqual(expected_event_count, await Event.objects.acount())
        event_descriptions = {
            event.description async for event in Event.objects.all()
        }
        expected_descriptions = set()
        expected_descriptions.add("API v4 has logged 1 total requests.")
        expected_descriptions.add(
            f"User '{self.user.username}' has placed their 1st API v4 request."
        )
        self.assertEqual(event_descriptions, expected_descriptions)
        # Without an active membership, the milestone fires the sync task
        # alone — no chain, no tag task.
        mock_zoho_task.si.assert_called_once_with(self.user.pk, 1)
        mock_zoho_task.si.return_value.apply_async.assert_called_once()
        mock_tag_task.s.assert_not_called()

    @mock.patch("cl.api.utils.celery_chain")
    @mock.patch("cl.api.utils.tag_zoho_record")
    @mock.patch("cl.api.utils.create_or_update_zoho_account")
    @mock.patch(
        "cl.api.utils.get_logging_prefix",
        return_value="api:Test",
    )
    @mock.patch.object(LoggingMixin, "milestones", new=[1])
    async def test_v4_milestone_chains_tag_task_for_active_member(
        self,
        mock_logging_prefix,
        mock_zoho_task,
        mock_tag_task,
        mock_chain,
    ) -> None:
        """Active members get the tag task chained after the sync task."""
        await sync_to_async(NeonMembershipFactory.create)(
            user=self.user, level=NeonMembershipLevel.TIER_2
        )

        await self.hit_the_api("v4")

        mock_zoho_task.s.assert_called_once_with(self.user.pk, 1)
        mock_tag_task.s.assert_called_once_with(NeonMembershipLevel.TIER_2)
        mock_chain.assert_called_once_with(
            mock_zoho_task.s.return_value,
            mock_tag_task.s.return_value,
        )
        mock_chain.return_value.apply_async.assert_called_once()

    # Set the api prefix so that other tests
    # run in parallel do not affect this one.
    @mock.patch(
        "cl.api.utils.get_logging_prefix",
        side_effect=lambda *args, **kwargs: (
            f"{get_logging_prefix(*args, **kwargs)}-Test"
        ),
    )
    async def test_api_logged_correctly(self, mock_logging_prefix) -> None:
        # Global stats
        self.assertEqual(mock_logging_prefix.called, 0)
        await self.hit_the_api("v3")
        self.assertEqual(mock_logging_prefix.called, 1)
        self.assertEqual(int(self.r.get("api:v3-Test.count")), 1)

        # User stats
        self.assertEqual(
            self.r.zscore("api:v3-Test.user.counts", self.user.pk), 1.0
        )

        # IP address
        keys = self.r.keys("api:v3-Test.d:*")
        ip_key = next(k for k in keys if k.endswith("ip_map"))
        self.assertEqual(self.r.hlen(ip_key), 1)

        # Endpoints
        self.assertEqual(
            self.r.zscore("api:v3-Test.endpoint.counts", self.endpoint_name), 1
        )

        # Timings
        self.assertAlmostEqual(
            int(self.r.get("api:v3-Test.timing")), 10, delta=2000
        )

    @mock.patch("cl.api.utils.create_or_update_zoho_account")
    @mock.patch(
        "cl.api.utils.get_logging_prefix",
        side_effect=lambda *args, **kwargs: (
            f"{get_logging_prefix(*args, **kwargs)}-Test"
        ),
    )
    async def test_api_logged_correctly_v4(
        self, mock_logging_prefix, mock_zoho_task
    ) -> None:
        # Global stats
        self.assertEqual(mock_logging_prefix.called, 0)
        await self.hit_the_api("v4")

        self.assertEqual(mock_logging_prefix.called, 1)
        self.assertEqual(int(self.r.get("api:v4-Test.count")), 1)

        # User stats
        self.assertEqual(
            self.r.zscore("api:v4-Test.user.counts", self.user.pk), 1.0
        )

        # IP address
        keys = self.r.keys("api:v4-Test.d:*")
        ip_key = next(k for k in keys if k.endswith("ip_map"))
        self.assertEqual(self.r.hlen(ip_key), 1)

        # Endpoints
        self.assertEqual(
            self.r.zscore("api:v4-Test.endpoint.counts", self.endpoint_name), 1
        )

        # Timings
        self.assertAlmostEqual(
            int(self.r.get("api:v4-Test.timing")), 10, delta=2000
        )


@override_settings(BLOCK_NEW_V3_USERS=True)
@mock.patch(
    "cl.api.utils.get_logging_prefix",
    return_value="api-block-test:v3",
)
class BlockV3APITests(TestCase):
    """Check that V3 API is restricted for anonymous and new users."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user_1 = UserFactory()
        cls.user_2 = UserFactory()
        cls.client_1 = make_client(cls.user_1.pk)
        cls.client_2 = make_client(cls.user_2.pk)

        cls.audio_path_v3 = reverse("audio-list", kwargs={"version": "v3"})
        cls.audio_path_v4 = reverse("audio-list", kwargs={"version": "v4"})
        cls.debt_path_v4 = reverse("debt-list", kwargs={"version": "v4"})
        cls.debt_path_v3 = reverse("debt-list", kwargs={"version": "v3"})

    def setUp(self) -> None:
        self.r = get_redis_interface("STATS")
        self.flush_stats()

    def tearDown(self) -> None:
        self.flush_stats()

    def flush_stats(self) -> None:
        keys = self.r.keys("api-block-test:*")
        if keys:
            self.r.delete(*keys)

        v3_user_list = self.r.keys("v3-users-list")
        if v3_user_list:
            self.r.delete(*v3_user_list)

        v3_user_blocked_list = self.r.keys("v3-blocked-users-list")
        if v3_user_blocked_list:
            self.r.delete(*v3_user_blocked_list)

    def create_v3_user_list(self) -> None:
        v3_stats_members = self.r.zrange(
            "api-block-test:v3.user.counts", 0, -1
        )
        if v3_stats_members:
            self.r.sadd("v3-users-list", *v3_stats_members)

    async def test_block_v3_for_new_users(self, mock_api_prefix) -> None:
        """Confirm new v3 API users are blocked."""
        # A new user request is not detected because we only check some
        # requests. In this case, it's not checked.
        with mock.patch.object(
            V3APIPermission, "check_request", return_value=False
        ):
            response = await self.client_1.get(
                self.audio_path_v3, format="json"
            )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Now check the request and block the request and user.
        with mock.patch.object(
            V3APIPermission, "check_request", return_value=True
        ):
            response = await self.client_1.get(
                self.audio_path_v3, format="json"
            )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        self.assertEqual(
            response.json()["detail"],
            "As a new user, you don't have permission to access V3 of the API. Please use V4 instead.",
        )

        # Once the user is caught, they are added to the V3 blocked list, so
        # every consecutive request from the user is blocked.
        response = await self.client_1.get(self.audio_path_v3, format="json")
        self.assertEqual(
            response.status_code,
            HTTPStatus.FORBIDDEN,
            msg="Consecutive request.",
        )
        self.assertEqual(
            response.json()["detail"],
            "As a new user, you don't have permission to access V3 of the API. Please use V4 instead.",
        )

    async def test_allow_v3_for_existing_users(self, mock_api_prefix) -> None:
        """Confirm that existing v3 API users are granted access to use it."""
        # Simulate v3 existing user and create v3 user list.
        self.r.zincrby("api-block-test:v3.user.counts", 1, self.user_2.pk)
        self.create_v3_user_list()
        with mock.patch.object(
            V3APIPermission, "check_request", return_value=True
        ):
            response = await self.client_2.get(
                self.audio_path_v3, format="json"
            )
        self.assertEqual(response.status_code, HTTPStatus.OK)

    async def test_block_v3_for_anonymous_users(self, mock_api_prefix) -> None:
        """Confirm anonymous v3 API users are blocked."""
        with mock.patch.object(
            V3APIPermission, "check_request", return_value=True
        ):
            response = await self.async_client.get(self.audio_path_v3)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)

    async def test_allow_v4_for_new_users(self, mock_api_prefix) -> None:
        """Confirm new API users are allowed to use V4 of the API."""
        with mock.patch.object(
            V3APIPermission, "check_request", return_value=True
        ):
            response = await self.client_2.get(
                self.audio_path_v4, format="json"
            )
        self.assertEqual(response.status_code, HTTPStatus.OK)

    async def test_block_v4_for_anonymous_users(self, mock_api_prefix) -> None:
        """Confirm anonymous API users are not allowed to use V4 of the API."""
        with mock.patch.object(
            V3APIPermission, "check_request", return_value=True
        ):
            response = await self.async_client.get(self.audio_path_v4)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)

    async def test_confirm_v4_post_requests_are_not_allowed(
        self, mock_api_prefix
    ) -> None:
        """Confirm V4 users are not allowed to POST requests."""
        response = await self.client_2.post(self.debt_path_v4, {})
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

    async def test_confirm_v3_post_requests_are_not_allowed(
        self, mock_api_prefix
    ) -> None:
        """Confirm V3 users are not allowed to POST requests."""
        response = await self.client_2.post(self.debt_path_v3, {})
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

    async def test_confirm_anonymous_post_requests_are_not_allowed(
        self, mock_api_prefix
    ) -> None:
        """Confirm anonymous users are not allowed to POST requests."""
        response = await self.async_client.post(self.debt_path_v4, {})
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)


class AuthRequiredAPIEndpointsTest(TestCase):
    """Judge, financial disclosure and audio endpoints require an account."""

    endpoints = [
        "audio-list",
        "person-list",
        "position-list",
        "retentionevent-list",
        "education-list",
        "school-list",
        "politicalaffiliation-list",
        "source-list",
        "abarating-list",
        "agreement-list",
        "debt-list",
        "financialdisclosure-list",
        "gift-list",
        "investment-list",
        "noninvestmentincome-list",
        "disclosureposition-list",
        "reimbursement-list",
        "spouseincome-list",
    ]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory()

    async def test_anonymous_users_are_rejected(self) -> None:
        """Do anonymous requests get a 401?"""
        for endpoint in self.endpoints:
            with self.subTest(endpoint=endpoint):
                path = reverse(endpoint, kwargs={"version": "v4"})
                r = await self.async_client.get(path)
                self.assertEqual(r.status_code, HTTPStatus.UNAUTHORIZED)

    async def test_authenticated_users_can_read(self) -> None:
        """Can logged-in users without model permissions still read?"""
        await self.async_client.aforce_login(self.user)
        for endpoint in self.endpoints:
            with self.subTest(endpoint=endpoint):
                path = reverse(endpoint, kwargs={"version": "v4"})
                r = await self.async_client.get(path)
                self.assertEqual(r.status_code, HTTPStatus.OK)


class DRFOrderingTests(TestCase):
    """Does ordering work generally and specifically?"""

    fixtures = ["judge_judy.json", "test_objects_search.json"]

    @classmethod
    def setUpTestData(cls):
        cls.user = UserFactory()

    def setUp(self) -> None:
        self.async_client = AsyncClient()
        self.async_client.force_login(self.user)
        self.client.force_login(self.user)

    async def test_position_ordering(self):
        path = reverse("position-list", kwargs={"version": "v3"})
        r = await self.async_client.get(path, {"order_by": "date_start"})
        self.assertLess(
            r.data["results"][0]["date_start"],
            r.data["results"][-1]["date_start"],
        )
        r = await self.async_client.get(path, {"order_by": "-date_start"})
        self.assertGreater(
            r.data["results"][0]["date_start"],
            r.data["results"][-1]["date_start"],
        )

    async def test_opinion_ordering_by_id(self):
        path = reverse("opinion-list", kwargs={"version": "v3"})
        r = await self.async_client.get(path, {"order_by": "id"})
        self.assertLess(
            r.data["results"][0]["resource_uri"],
            r.data["results"][-1]["resource_uri"],
        )
        r = await self.async_client.get(path, {"order_by": "-id"})
        self.assertGreater(
            r.data["results"][0]["resource_uri"],
            r.data["results"][-1]["resource_uri"],
        )


class FilteringCountTestMixin:
    """Mixin for adding an additional test assertion."""

    # noinspection PyPep8Naming
    async def assertCountInResults(self, expected_count):
        """Do we get the correct number of API results from the endpoint?"""
        print(f"Path and q are: {self.path}, {self.q}")
        r = await self.async_client.get(self.path, self.q)
        self.assertLess(
            r.status_code,
            400,
            msg=f"Status code of {r.status_code} is higher than 400. Here's "
            f"the JSON: \n{r.json()}",
        )
        got = len(r.data["results"])
        try:
            path = r.request.get("path")
            query_string = r.request.get("query_string")
            url = f"{path}?{query_string}"
        except AttributeError:
            url = self.path
        self.assertEqual(
            got,
            expected_count,
            msg=f"Expected {expected_count}, but got {got} in {url}\n\nr.data was: {r.data}",
        )
        return r


class DRFCourtApiFilterTests(TestCase, FilteringCountTestMixin):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.parent_court = CourtFactory(
            id="parent1",
            full_name="Parent Court",
            short_name="PC",
            citation_string="PC",
            in_use=True,
            has_opinion_scraper=True,
            has_oral_argument_scraper=False,
            start_date=date(2000, 1, 1),
            end_date=None,
            jurisdiction=Court.FEDERAL_APPELLATE,
            date_modified=datetime(2021, 1, 1, tzinfo=UTC),
        )

        cls.child_court1 = CourtFactory(
            id="child1",
            parent_court=cls.parent_court,
            full_name="Child Court 1",
            short_name="CC1",
            citation_string="CC1",
            in_use=False,
            has_opinion_scraper=False,
            has_oral_argument_scraper=True,
            start_date=date(2010, 6, 15),
            end_date=date(2020, 12, 31),
            jurisdiction=Court.STATE_SUPREME,
            date_modified=datetime(2022, 6, 15, tzinfo=UTC),
        )
        cls.child_court2 = CourtFactory(
            id="child2",
            parent_court=cls.parent_court,
            full_name="Child Court 2",
            short_name="CC2",
            citation_string="CC2",
            in_use=True,
            has_opinion_scraper=False,
            has_oral_argument_scraper=False,
            start_date=date(2015, 5, 20),
            end_date=None,
            jurisdiction=Court.STATE_TRIAL,
            date_modified=datetime(2023, 3, 10, tzinfo=UTC),
        )

        cls.orphan_court = CourtFactory(
            id="orphan",
            full_name="Orphan Court",
            short_name="OC",
            citation_string="OC",
            in_use=True,
            has_opinion_scraper=False,
            has_oral_argument_scraper=False,
            start_date=date(2012, 8, 25),
            end_date=None,
            jurisdiction=Court.FEDERAL_DISTRICT,
            date_modified=datetime(2023, 5, 5, tzinfo=UTC),
        )
        cls.qs = Court.objects.exclude(jurisdiction=Court.TESTING_COURT)
        cls.path = reverse("court-list", kwargs={"version": "v4"})
        cls.user = UserFactory()

    def setUp(self):
        super().setUp()
        self.q: dict[str, Any] = {}

        self.async_client = AsyncClient()
        self.async_client.force_login(self.user)
        self.client.force_login(self.user)

    async def test_parent_court_filter(self):
        """Can we filter courts by parent_court id?"""
        self.q["parent_court"] = "parent1"
        # Should return child1 and child2:
        response = await self.assertCountInResults(2)

        # Verify the returned court IDs
        court_ids = [court["id"] for court in response.data["results"]]
        self.assertEqual(set(court_ids), {"child1", "child2"})

        # Filter for courts with parent_court id='orphan' (none should match)
        self.q = {"parent_court": "orphan"}
        await self.assertCountInResults(0)

    async def test_no_parent_court_filter(self):
        """Do we get all courts when using no filters?"""
        self.q = {}
        count = await self.qs.acount()
        await self.assertCountInResults(count)

    async def test_invalid_parent_court_filter(self):
        """Do we handle invalid parent_court values correctly?"""
        self.q["parent_court"] = "nonexistent"
        await self.assertCountInResults(0)

    async def test_id_filter(self):
        """Can we filter courts by id?"""
        self.q["id"] = "child1"
        response = await self.assertCountInResults(1)
        self.assertEqual(response.data["results"][0]["id"], "child1")

    async def test_in_use_filter(self):
        """Can we filter courts by in_use field?"""
        self.q = {"in_use": "true"}
        in_use_count = await self.qs.filter(in_use=True).acount()
        await self.assertCountInResults(in_use_count)
        self.q = {"in_use": "false"}
        not_in_use_count = await self.qs.filter(in_use=False).acount()
        await self.assertCountInResults(not_in_use_count)

    async def test_has_opinion_scraper_filter(self):
        """Can we filter courts by has_opinion_scraper field?"""
        self.q = {"has_opinion_scraper": "true"}
        has_scraper = await self.qs.filter(has_opinion_scraper=True).acount()
        await self.assertCountInResults(has_scraper)
        self.q = {"has_opinion_scraper": "false"}
        hasnt_scraper = await self.qs.filter(
            has_opinion_scraper=False
        ).acount()
        await self.assertCountInResults(
            hasnt_scraper
        )  # child1, child2, orphan

    async def test_has_oral_argument_scraper_filter(self):
        """Can we filter courts by has_oral_argument_scraper field?"""
        self.q = {"has_oral_argument_scraper": "true"}
        has_scraper = await self.qs.filter(
            has_oral_argument_scraper=True
        ).acount()
        await self.assertCountInResults(has_scraper)
        self.q = {"has_oral_argument_scraper": "false"}
        hasnt_scraper = await self.qs.filter(
            has_oral_argument_scraper=False
        ).acount()
        await self.assertCountInResults(hasnt_scraper)

    async def test_position_filter(self):
        """Can we filter courts by position with integer lookups?"""
        self.q = {"position__gt": self.child_court1.position}
        count = await self.qs.filter(
            position__gt=self.child_court1.position
        ).acount()
        await self.assertCountInResults(count)
        self.q = {"position__lte": self.child_court1.position}
        count = await self.qs.filter(
            position__lte=self.child_court1.position
        ).acount()
        await self.assertCountInResults(count)

    async def test_start_date_filter(self):
        """Can we filter courts by start_date with date lookups?"""
        self.q = {"start_date__year": "2015"}
        count = await self.qs.filter(start_date__year=2015).acount()
        await self.assertCountInResults(count)
        self.q = {"start_date__gte": "2010-01-01"}
        count = await self.qs.filter(start_date__gte="2010-01-01").acount()
        await self.assertCountInResults(count)

    async def test_end_date_filter(self):
        """Can we filter courts by end_date with date lookups?"""
        self.q = {"end_date__day": "31"}
        count = await self.qs.filter(end_date__day=31).acount()
        await self.assertCountInResults(count)
        self.q = {"end_date__year": "2024"}
        count = await self.qs.filter(end_date__year=2024).acount()
        await self.assertCountInResults(count)

    async def test_short_name_filter(self):
        """Can we filter courts by short_name with text lookups?"""
        self.q = {"short_name__iexact": "Cc1"}
        count = await self.qs.filter(short_name__iexact="Cc1").acount()
        await self.assertCountInResults(count)
        self.q = {"short_name__istartswith": "cc"}
        count = await self.qs.filter(short_name__istartswith="cc").acount()
        await self.assertCountInResults(count)

    async def test_full_name_filter(self):
        """Can we filter courts by full_name with text lookups?"""
        self.q = {"full_name__istartswith": "Child"}
        count = await self.qs.filter(full_name__istartswith="Child").acount()
        await self.assertCountInResults(count)

    async def test_citation_string_filter(self):
        """Can we filter courts by citation_string with text lookups?"""
        self.q = {"citation_string": "OC"}
        count = await self.qs.filter(citation_string="OC").acount()
        await self.assertCountInResults(count)
        self.q = {"citation_string__istartswith": "CC"}
        count = await self.qs.filter(
            citation_string__istartswith="CC"
        ).acount()
        await self.assertCountInResults(count)

    async def test_jurisdiction_filter(self):
        """Can we filter courts by jurisdiction?"""
        self.q = {
            "jurisdiction": [
                Court.FEDERAL_APPELLATE,
                Court.FEDERAL_DISTRICT,
            ]
        }
        count = await self.qs.filter(
            jurisdiction__in=[Court.FEDERAL_APPELLATE, Court.FEDERAL_DISTRICT]
        ).acount()
        await self.assertCountInResults(count)  # parent1 and orphan

    async def test_combined_filters(self):
        """Can we filter courts with multiple filters applied?"""
        self.q = {
            "in_use": "true",
            "has_opinion_scraper": "false",
            "position__gt": self.child_court1.position,
        }
        count = await self.qs.filter(
            in_use=True,
            has_opinion_scraper=False,
            position__gt=self.child_court1.position,
        ).acount()
        await self.assertCountInResults(count)


class DRFJudgeApiFilterTests(
    SimpleUserDataMixin, TestCase, FilteringCountTestMixin
):
    """Do the filters work properly?"""

    fixtures = ["judge_judy.json"]

    @async_to_sync
    async def setUp(self) -> None:
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        self.q: dict[Any, Any] = {}

    async def test_judge_filtering_by_first_name(self) -> None:
        """Can we filter by first name?"""
        self.path = reverse("person-list", kwargs={"version": "v3"})

        # Filtering with good values brings back 1 result.
        self.q = {"name_first__istartswith": "judith"}
        await self.assertCountInResults(1)

        # Filtering with bad values brings back no results.
        self.q = {"name_first__istartswith": "XXX"}
        await self.assertCountInResults(0)

    async def test_judge_filtering_by_date(self) -> None:
        """Do the various date filters work properly?"""
        self.path = reverse("person-list", kwargs={"version": "v3"})

        # Exact match for her birthday
        correct_date = date(1942, 10, 21)
        self.q = {"date_dob": correct_date.isoformat()}
        await self.assertCountInResults(1)

        # People born after the day before her birthday
        before = correct_date - timedelta(days=1)
        self.q = {"date_dob__gt": before.isoformat()}
        await self.assertCountInResults(1)

        # Flip the logic. This should return no results.
        self.q = {"date_dob__lt": before.isoformat()}
        await self.assertCountInResults(0)

    async def test_nested_judge_filtering(self) -> None:
        """Can we filter across various relations?

        Each of these assertions adds another parameter making our final test
        a pretty complex combination.
        """
        self.path = reverse("person-list", kwargs={"version": "v3"})

        # No results for a bad query
        self.q["educations__degree_level"] = "cert"
        await self.assertCountInResults(0)

        # One result for a good query
        self.q["educations__degree_level"] = "jd"
        await self.assertCountInResults(1)

        # Again, no results
        self.q["educations__degree_year"] = 1400
        await self.assertCountInResults(0)

        # But with the correct year...one result
        self.q["educations__degree_year"] = 1965
        await self.assertCountInResults(1)

        # Judy went to "New York Law School"
        self.q["educations__school__name__istartswith"] = "New York Law"
        await self.assertCountInResults(1)

        # Moving on to careers. Bad value, then good.
        self.q["positions__job_title__istartswith"] = "XXX"
        await self.assertCountInResults(0)
        self.q["positions__job_title__istartswith"] = "Corporate"
        await self.assertCountInResults(1)

        # Moving on to titles...bad value, then good.
        self.q["positions__position_type"] = "act-jud"
        await self.assertCountInResults(0)
        self.q["positions__position_type"] = "prac"
        await self.assertCountInResults(1)

        # Political affiliation filtering...bad, then good.
        self.q["political_affiliations__political_party"] = "r"
        await self.assertCountInResults(0)
        self.q["political_affiliations__political_party"] = "d"
        await self.assertCountInResults(2)

        # Sources
        about_now = "2015-12-17T00:00:00Z"
        self.q["sources__date_modified__gt"] = about_now
        await self.assertCountInResults(0)
        self.q.pop("sources__date_modified__gt")  # Next key doesn't overwrite.
        self.q["sources__date_modified__lt"] = about_now
        await self.assertCountInResults(2)

        # ABA Ratings
        self.q["aba_ratings__rating"] = "q"
        await self.assertCountInResults(0)
        self.q["aba_ratings__rating"] = "nq"
        await self.assertCountInResults(2)

    async def test_education_filtering(self) -> None:
        """Can we filter education objects?"""
        self.path = reverse("education-list", kwargs={"version": "v3"})

        # Filter by degree
        self.q["degree_level"] = "cert"
        await self.assertCountInResults(0)
        self.q["degree_level"] = "jd"
        await self.assertCountInResults(1)

        # Filter by degree's related field, School
        self.q["school__name__istartswith"] = "XXX"
        await self.assertCountInResults(0)
        self.q["school__name__istartswith"] = "New York"
        await self.assertCountInResults(1)

    async def test_title_filtering(self) -> None:
        """Can Judge Titles be filtered?"""
        self.path = reverse("position-list", kwargs={"version": "v3"})

        # Filter by title_name
        self.q["position_type"] = "act-jud"
        await self.assertCountInResults(0)
        self.q["position_type"] = "c-jud"
        await self.assertCountInResults(1)

    async def test_reverse_filtering(self) -> None:
        """Can we filter Source objects by judge name?"""
        # I want any source notes about judge judy.
        self.path = reverse("source-list", kwargs={"version": "v3"})
        self.q = {"person": 2}
        await self.assertCountInResults(1)

    async def test_position_filters(self) -> None:
        """Can we filter on positions."""
        self.path = reverse("position-list", kwargs={"version": "v3"})

        # I want positions to do with judge #2 (Judy)
        self.q["person"] = 2
        await self.assertCountInResults(2)

        # Retention events
        self.q["retention_events__retention_type"] = "reapp_gov"
        await self.assertCountInResults(1)

        # Appointer was Bill, id of 1
        self.q["appointer"] = 1
        await self.assertCountInResults(1)
        self.q["appointer"] = 3
        await self.assertCountInResults(0)

    async def test_racial_filters(self) -> None:
        """Can we filter by race?"""
        self.path = reverse("person-list", kwargs={"version": "v3"})
        self.q = {"race": "w"}
        await self.assertCountInResults(2)

        # Do an OR. This returns judges that are either black or white (not
        # that it matters, MJ)
        self.q["race"] = ["w", "b"]
        await self.assertCountInResults(3)

    async def test_circular_relationships(self) -> None:
        """Do filters configured using strings instead of classes work?"""
        self.path = reverse("education-list", kwargs={"version": "v3"})

        # Traverse person, position
        self.q["person__positions__job_title__istartswith"] = "xxx"
        await self.assertCountInResults(0)
        self.q["person__positions__job_title__istartswith"] = "Corporate"
        await self.assertCountInResults(2)

        # Just traverse to the judge table
        self.q["person__name_first"] = "Judy"  # Nope.
        await self.assertCountInResults(0)
        self.q["person__name_first"] = "Judith"  # Yep.
        await self.assertCountInResults(2)

    async def test_exclusion_filters(self) -> None:
        """Can we exclude using !'s?"""
        self.path = reverse("position-list", kwargs={"version": "v3"})

        # I want positions to do with any judge other than judge #1
        # Note the exclamation mark. In a URL this would look like
        # "?judge!=1". Fun stuff.
        self.q["person!"] = 2
        await self.assertCountInResults(1)  # Bill


class DRFRecapApiFilterTests(TestCase, FilteringCountTestMixin):
    fixtures = ["recap_docs.json"]

    @classmethod
    def setUpTestData(cls) -> None:
        # Add the permissions to the user.
        up = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        ps = Permission.objects.filter(codename="has_recap_api_access")
        up.user.user_permissions.add(*ps)

        cls.docket = Docket.objects.get(pk=1)
        cls.docket_2 = DocketFactory()
        firm = AttorneyOrganizationFactory(
            name="Lawyers LLP", lookup_key="6201in816"
        )
        cls.attorney = AttorneyFactory(
            name="Juneau",
            contact_raw="Juneau\r\nAlaska",
            phone="555-555-5555",
            fax="555-555-5555",
            email="j@me.com",
            date_created="2017-04-25T23:52:43.497Z",
            date_modified="2017-04-25T23:52:43.497Z",
            organizations=[firm],
            docket=cls.docket,
        )
        cls.attorney_2 = AttorneyFactory(
            organizations=[firm], docket=cls.docket_2
        )
        cls.party = PartyFactory(
            name="Honker",
            extra_info="",
            docket=cls.docket,
            attorneys=[cls.attorney],
            date_created="2017-04-25T23:53:11.745Z",
            date_modified="2017-04-25T23:53:11.745Z",
        )
        PartyTypeFactory.create(
            party=cls.party,
            name="Defendant",
            extra_info="Klaxon",
            docket=cls.docket,
        )

    @async_to_sync
    async def setUp(self) -> None:
        self.assertTrue(
            await self.async_client.alogin(
                username="recap-user", password="password"
            )
        )
        self.q: dict[Any, Any] = {}

    async def test_docket_entry_to_docket_filters(self) -> None:
        """Do a variety of docket entry filters work?"""
        self.path = reverse("docketentry-list", kwargs={"version": "v3"})

        # Docket filters...
        self.q["docket__id"] = 1
        await self.assertCountInResults(1)
        self.q["docket__id"] = 10000000000
        await self.assertCountInResults(0)
        self.q = {"docket__id!": 100000000}
        await self.assertCountInResults(1)

    async def test_docket_tag_filters(self) -> None:
        """Can we filter dockets by tags?"""
        self.path = reverse("docket-list", kwargs={"version": "v3"})

        self.q = {"docket_entries__recap_documents__tags": 1}
        await self.assertCountInResults(1)
        self.q = {"docket_entries__recap_documents__tags": 2}
        await self.assertCountInResults(0)

    async def test_docket_entry_docket_court_filters(self) -> None:
        self.path = reverse("docketentry-list", kwargs={"version": "v3"})

        # Across docket to court...
        self.q["docket__court__id"] = "ca1"
        await self.assertCountInResults(1)
        self.q["docket__court__id"] = "foo"
        await self.assertCountInResults(0)

    async def test_nested_recap_document_filters(self) -> None:
        self.path = reverse("docketentry-list", kwargs={"version": "v3"})

        self.q["id"] = 1
        await self.assertCountInResults(1)
        self.q = {"recap_documents__id": 1}
        await self.assertCountInResults(1)
        self.q = {"recap_documents__id": 2}
        await self.assertCountInResults(0)

        self.q = {"recap_documents__tags": 1}
        await self.assertCountInResults(1)
        self.q = {"recap_documents__tags": 2}
        await self.assertCountInResults(0)

        # Something wacky...
        self.q = {"recap_documents__docket_entry__docket__id": 1}
        await self.assertCountInResults(1)
        self.q = {"recap_documents__docket_entry__docket__id": 2}
        await self.assertCountInResults(0)

    async def test_recap_document_filters(self) -> None:
        self.path = reverse("recapdocument-list", kwargs={"version": "v3"})

        self.q["id"] = 1
        await self.assertCountInResults(1)
        self.q["id"] = 2
        await self.assertCountInResults(0)

        self.q = {"pacer_doc_id": 17711118263}
        await self.assertCountInResults(1)
        self.q = {"pacer_doc_id": "17711118263-nope"}
        await self.assertCountInResults(0)

        self.q = {"docket_entry__id": 1}
        await self.assertCountInResults(1)
        self.q = {"docket_entry__id": 2}
        await self.assertCountInResults(0)

        self.q = {"tags": 1}
        await self.assertCountInResults(1)
        self.q = {"tags": 2}
        await self.assertCountInResults(0)
        self.q = {"tags__name": "test"}
        await self.assertCountInResults(1)
        self.q = {"tags__name": "test2"}
        await self.assertCountInResults(0)

    async def test_attorney_filters(self) -> None:
        self.path = reverse("attorney-list", kwargs={"version": "v3"})

        self.q["id"] = self.attorney.pk
        await self.assertCountInResults(1)
        self.q["id"] = self.attorney_2.pk
        await self.assertCountInResults(1)

        self.q = {"docket__id": self.docket.pk}
        await self.assertCountInResults(1)
        self.q = {"docket__id": self.docket_2.pk}
        await self.assertCountInResults(0)

        self.q = {"parties_represented__id": self.party.pk}
        await self.assertCountInResults(1)
        self.q = {"parties_represented__id": 9999}
        await self.assertCountInResults(0)
        self.q = {"parties_represented__name__startswith": "Honker"}
        await self.assertCountInResults(1)
        self.q = {"parties_represented__name__startswith": "Honker-Nope"}
        await self.assertCountInResults(0)

        # Adds extra role to the existing attorney
        attorney = await Attorney.objects.afirst()
        party = await sync_to_async(PartyFactory)(
            docket=self.docket_2,
            attorneys=[attorney],
        )
        await sync_to_async(PartyTypeFactory.create)(
            party=party,
            docket=self.docket_2,
        )
        self.q = {"docket__date_created__range": "2017-04-14,2017-04-15"}
        await self.assertCountInResults(1)
        self.q = {"docket__date_created__range": "2017-04-15,2017-04-16"}
        await self.assertCountInResults(0)

        # Initial request: Fetch all related records
        self.q = {"docket__id": self.docket.pk}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of parties
        self.assertEqual(
            len(results[0]["parties_represented"]),
            2,
            msg=f"Expected 2, but got {len(results[0]['parties_represented'])}.\n\nr.data was: {r.data}",
        )

        # Fetch attorney records for docket (repeat request with "filter_nested_results")
        self.q = {"docket__id": self.docket.pk, "filter_nested_results": True}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify top-level record has single party (due to filter)
        self.assertEqual(
            len(results[0]["parties_represented"]),
            1,
            msg=f"Expected 1, but got {len(results[0]['parties_represented'])}.\n\nr.data was: {r.data}",
        )
        # Verify expected party is present in the parties_represented list
        self.assertIn(
            str(self.party.pk), results[0]["parties_represented"][0]["party"]
        )

        # Request using parties_represented lookup: Fetch all related records
        self.q = {"parties_represented__docket__id": self.docket_2.pk}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of parties
        self.assertEqual(
            len(results[0]["parties_represented"]),
            2,
            msg=f"Expected 2, but got {len(results[0]['parties_represented'])}.\n\nr.data was: {r.data}",
        )

        # Fetch attorney records for parties associated with docket_2 (repeat with "filter_nested_results")
        self.q = {
            "parties_represented__docket__id": self.docket_2.pk,
            "filter_nested_results": True,
        }
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of parties
        self.assertEqual(
            len(results[0]["parties_represented"]),
            1,
            msg=f"Expected 1, but got {len(results[0]['parties_represented'])}.\n\nr.data was: {r.data}",
        )
        # Verify expected party is present in the parties_represented list
        self.assertIn(
            str(party.pk), results[0]["parties_represented"][0]["party"]
        )

    async def test_party_filters(self) -> None:
        self.path = reverse("party-list", kwargs={"version": "v3"})

        self.q["id"] = self.party.pk
        await self.assertCountInResults(1)
        self.q["id"] = 999_999
        await self.assertCountInResults(0)

        # This represents dockets that the party was a part of.
        self.q = {"docket__id": self.docket.id}
        await self.assertCountInResults(1)
        self.q = {"docket__id": self.docket_2.id}
        await self.assertCountInResults(0)

        # Contrasted with this, which joins based on their attorney.
        self.q = {"attorney__docket__id": self.docket.pk}
        await self.assertCountInResults(1)
        self.q = {"attorney__docket__id": self.docket_2.pk}
        await self.assertCountInResults(0)

        self.q = {"name": "Honker"}
        await self.assertCountInResults(1)
        self.q = {"name__istartswith": "Honk"}
        await self.assertCountInResults(1)

        self.q = {"name": "Cardinal Bonds"}
        await self.assertCountInResults(0)

        self.q = {"attorney__name__istartswith": "Juneau"}
        await self.assertCountInResults(1)
        self.q = {"attorney__name__istartswith": "Juno"}
        await self.assertCountInResults(0)

        # Add another attorney to the party record but linked to another docket
        await sync_to_async(RoleFactory.create)(
            party=self.party, docket=self.docket_2, attorney=self.attorney_2
        )

        # Fetch all party records for docket
        self.q = {"docket__id": self.docket.pk}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of attorneys
        self.assertEqual(
            len(results[0]["attorneys"]),
            2,
            msg=f"Expected 2, but got {len(results[0]['attorneys'])}.\n\nr.data was: {r.data}",
        )

        # Fetch top-level record for docket (repeat with "filter_nested_results")
        self.q = {"docket__id": self.docket.pk, "filter_nested_results": True}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify the record has only one attorney (due to filter)
        self.assertEqual(
            len(results[0]["attorneys"]),
            1,
            msg=f"Expected 1, but got {len(results[0]['attorneys'])}.\n\nr.data was: {r.data}",
        )
        # Check if retrieved attorney matches expected record
        self.assertEqual(
            results[0]["attorneys"][0]["attorney_id"], self.attorney.pk
        )

        # Add another party type to the party record but linked to a different docket
        await sync_to_async(PartyTypeFactory.create)(
            party=self.party, docket=self.docket_2
        )

        # Fetch all party records for docket
        self.q = {"docket__id": self.docket.pk}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of attorneys
        self.assertEqual(
            len(results[0]["attorneys"]),
            2,
            msg=f"Expected 2, but got {len(results[0]['attorneys'])}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of party types
        self.assertEqual(
            len(results[0]["party_types"]),
            2,
            msg=f"Expected 2, but got {len(results[0]['party_types'])}.\n\nr.data was: {r.data}",
        )

        # Fetch top-level record for docket (repeat with "filter_nested_results")
        self.q = {"docket__id": self.docket.pk, "filter_nested_results": True}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify the record has only one attorney and one party type (due to filter)
        self.assertEqual(
            len(results[0]["attorneys"]),
            1,
            msg=f"Expected 1, but got {len(results[0]['attorneys'])}.\n\nr.data was: {r.data}",
        )
        self.assertEqual(
            len(results[0]["party_types"]),
            1,
            msg=f"Expected 1, but got {len(results[0]['party_types'])}.\n\nr.data was: {r.data}",
        )
        # Check if retrieved party type matches expected record
        self.assertNotEqual(
            results[0]["party_types"][0]["docket_id"], self.docket_2.pk
        )

        # Fetch party details based on attorney lookup
        self.q = {"attorney__docket__id": self.docket_2.pk}
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Verify record has expected number of attorneys
        self.assertEqual(
            len(results[0]["attorneys"]),
            2,
            msg=f"Expected 2, but got {len(results[0]['attorneys'])}.\n\nr.data was: {r.data}",
        )

        # Apply additional filter to refine previous request
        self.q = {
            "attorney__docket__id": self.docket_2.pk,
            "filter_nested_results": True,
        }
        r = await self.async_client.get(self.path, self.q)
        results = r.data["results"]
        self.assertEqual(
            len(results),
            1,
            msg=f"Expected 1, but got {len(results)}.\n\nr.data was: {r.data}",
        )
        # Ensure only attorney_2 is associated with the filtered party
        self.assertEqual(
            len(results[0]["attorneys"]),
            1,
            msg=f"Expected 1, but got {len(results[0]['attorneys'])}.\n\nr.data was: {r.data}",
        )
        self.assertEqual(
            results[0]["attorneys"][0]["attorney_id"], self.attorney_2.pk
        )

    async def test_docket_party_name_filter_no_duplicates(self) -> None:
        """Verify filtering by party name doesn't return duplicate dockets."""
        self.path = reverse("docket-list", kwargs={"version": "v4"})

        # Create two parties with matching names on the same docket
        attorney_1 = await Attorney.objects.aget(pk=self.attorney.pk)
        party1 = await sync_to_async(PartyFactory)(
            name="Corp Alpha Plaintiff LLC",
            attorneys=[attorney_1],
            docket=self.docket,
        )

        attorney_2 = await Attorney.objects.aget(pk=self.attorney_2.pk)
        party2 = await sync_to_async(PartyFactory)(
            name="Corp Beta Defendant Inc",
            attorneys=[attorney_2],
            docket=self.docket,
        )
        await sync_to_async(PartyTypeFactory.create)(
            docket=self.docket, party=party1, name="Plaintiff"
        )
        await sync_to_async(PartyTypeFactory)(
            docket=self.docket, party=party2, name="Defendant"
        )

        self.q = {
            "id": self.docket.id,
            "parties__name__istartswith": "Corp",
        }
        # Should return exactly 1 result, not 2 duplicates
        await self.assertCountInResults(1)


class DRFSearchAppAndAudioAppApiFilterTest(
    AudioTestCase, FilteringCountTestMixin
):
    fixtures = [
        "judge_judy.json",
        "test_objects_search.json",
    ]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )

    @async_to_sync
    async def setUp(self) -> None:
        self.assertTrue(
            await self.async_client.alogin(
                username="recap-user", password="password"
            )
        )
        self.q: dict[Any, Any] = {}

    async def test_cluster_filters(self) -> None:
        """Do a variety of cluster filters work?"""
        self.path = reverse("opinioncluster-list", kwargs={"version": "v3"})

        # Related filters
        self.q["panel__id"] = 2
        await self.assertCountInResults(1)
        self.q["non_participating_judges!"] = 1  # Exclusion filter.
        await self.assertCountInResults(1)
        self.q["sub_opinions__author"] = 2
        await self.assertCountInResults(4)

        # Citation filters
        self.q = {
            "citations__volume": "56",
            "citations__reporter": "F.2d",
            "citations__page": "9",
        }
        await self.assertCountInResults(1)

        # Integer lookups
        self.q = {"scdb_votes_majority__gt": 10}
        await self.assertCountInResults(0)
        self.q["scdb_votes_majority__gt"] = 1
        await self.assertCountInResults(1)

    async def test_opinion_filter(self) -> None:
        """Do a variety of opinion filters work?"""
        self.path = reverse("opinion-list", kwargs={"version": "v3"})

        # Simple filters
        self.q["sha1"] = "asdfasdfasdfasdfasdfasddf-nope"
        await self.assertCountInResults(0)
        self.q["sha1"] = "asdfasdfasdfasdfasdfasddf"
        await self.assertCountInResults(6)

        # Boolean filter
        self.q["per_curiam"] = False
        await self.assertCountInResults(6)

        # Related filters
        self.q["cluster__panel"] = 1
        await self.assertCountInResults(0)
        self.q["cluster__panel"] = 2
        await self.assertCountInResults(4)

        self.q = {"author__name_first__istartswith": "Nope"}
        await self.assertCountInResults(0)
        self.q["author__name_first__istartswith"] = "jud"
        await self.assertCountInResults(6)

        self.q = {"joined_by__name_first__istartswith": "Nope"}
        await self.assertCountInResults(0)
        self.q["joined_by__name_first__istartswith"] = "jud"
        await self.assertCountInResults(1)

        types = [Opinion.COMBINED]
        self.q = {"type": types}
        await self.assertCountInResults(5)
        types.append(Opinion.LEAD)
        await self.assertCountInResults(6)

    async def test_docket_filters(self) -> None:
        """Do a variety of docket filters work?"""
        self.path = reverse("docket-list", kwargs={"version": "v3"})

        # Simple filter
        self.q["docket_number"] = "14-1165-nope"
        await self.assertCountInResults(0)
        self.q["docket_number"] = "docket number 1 005"
        await self.assertCountInResults(1)

        # Related filters
        self.q["court"] = "test"
        await self.assertCountInResults(1)

        self.q["clusters__panel__name_first__istartswith"] = "jud-nope"
        await self.assertCountInResults(0)
        self.q["clusters__panel__name_first__istartswith"] = "jud"
        await self.assertCountInResults(1)

        self.q["audio_files__sha1"] = (
            "de8cff186eb263dc06bdc5340860eb6809f898d3-nope"
        )
        await self.assertCountInResults(0)
        self.q["audio_files__sha1"] = (
            "de8cff186eb263dc06bdc5340860eb6809f898d3"
        )
        await self.assertCountInResults(1)

    async def test_audio_filters(self) -> None:
        self.path = reverse("audio-list", kwargs={"version": "v3"})

        # Simple filter
        self.q["sha1"] = "de8cff186eb263dc06bdc5340860eb6809f898d3-nope"
        await self.assertCountInResults(0)
        self.q["sha1"] = "de8cff186eb263dc06bdc5340860eb6809f898d3"
        await self.assertCountInResults(1)

        # Related filter
        self.q["docket__court"] = "test"
        await self.assertCountInResults(1)

        # Multiple choice filter

        sources = [AudioSources.COURT_WEBSITE]
        self.q = {"source": sources}
        await self.assertCountInResults(2)
        sources.append(AudioSources.BRAD_HEATH_ARCHIVE)
        await self.assertCountInResults(3)

    async def test_opinion_cited_filters(self) -> None:
        """Do the filters on the opinions_cited work?"""
        self.path = reverse("opinionscited-list", kwargs={"version": "v3"})

        # Simple related filter
        self.q["citing_opinion__sha1"] = "asdf-nope"
        await self.assertCountInResults(0)
        self.q["citing_opinion__sha1"] = "asdfasdfasdfasdfasdfasddf"
        await self.assertCountInResults(4)

        # Fancy filter: Citing Opinions written by judges with first name
        # istartingwith "jud"
        self.q["citing_opinion__author__name_first__istartswith"] = "jud-nope"
        await self.assertCountInResults(0)
        self.q["citing_opinion__author__name_first__istartswith"] = "jud"
        await self.assertCountInResults(4)


class DRFFieldSelectionTest(SimpleUserDataMixin, TestCase):
    """Test selecting only certain fields."""

    fixtures = [
        "judge_judy.json",
        "test_objects_search.json",
    ]

    async def test_only_some_fields_returned(self) -> None:
        """Can we return only some of the fields?"""
        # First check the Judge endpoint, one of our more complicated ones.
        path = reverse("person-list", kwargs={"version": "v3"})
        fields_to_return = ["educations", "date_modified", "slug"]
        q = {"fields": ",".join(fields_to_return)}
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        r = await self.async_client.get(path, q)
        self.assertEqual(
            len(r.data["results"][0].keys()), len(fields_to_return)
        )

        # One more check for good measure.
        path = reverse("opinioncluster-list", kwargs={"version": "v3"})
        fields_to_return = ["per_curiam", "slug"]
        r = await self.async_client.get(path, q)
        self.assertEqual(
            len(r.data["results"][0].keys()), len(fields_to_return)
        )


class ExamplePagination(VersionBasedPagination):
    page_size = 5
    max_pagination_depth = 10


class V3DRFPaginationTest(SimpleTestCase):
    # Liberally borrows from drf.tests.test_pagination.py

    def setUp(self) -> None:
        self.pagination = ExamplePagination()
        self.queryset = range(1, 101)

    def paginate_queryset(self, request: Request):
        return list(self.pagination.paginate_queryset(self.queryset, request))

    def test_page_one(self) -> None:
        request = Request(APIRequestFactory().get("/"))
        request.version = "v3"
        queryset = self.paginate_queryset(request)
        self.assertEqual(queryset, [1, 2, 3, 4, 5])

    def test_page_two(self) -> None:
        request = Request(APIRequestFactory().get("/", {"page": 2}))
        request.version = "v3"
        queryset = self.paginate_queryset(request)
        self.assertEqual(queryset, [6, 7, 8, 9, 10])

    def test_deep_pagination(self) -> None:
        with self.assertRaises(NotFound):
            request = Request(APIRequestFactory().get("/", {"page": 20}))
            request.version = "v3"
            self.paginate_queryset(request)


# Mock handle_database_cursor_pagination helpers
original_handle_database_cursor_pagination = (
    VersionBasedPagination.handle_database_cursor_pagination
)


def handle_database_cursor_pagination_wrapper(*args, **kwargs):
    handle_database_cursor_pagination_wrapper.call_count += 1
    handle_database_cursor_pagination_wrapper.call_args = args
    return original_handle_database_cursor_pagination(*args, **kwargs)


class V4DRFPaginationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user_1 = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        ps = Permission.objects.filter(
            codename__in=[
                "has_recap_api_access",
                "has_recap_upload_access",
                "view_processingqueue",
                "view_emailprocessingqueue",
            ]
        )
        cls.user_1.user.user_permissions.add(*ps)
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        for i in range(10):
            DocketFactory(
                court=cls.court,
                source=Docket.HARVARD,
                pacer_case_id=str(i),
            )
        cls.user = UserFactory()

    def setUp(self) -> None:
        class SimplePagination(VersionBasedPagination):
            page_size = 5
            max_pagination_depth = 10
            ordering = "-id"

        self.pagination = SimplePagination()
        # Required to use a Model to support CursorPagination
        self.queryset = Docket.objects.all().order_by("-id")

        self.async_client = AsyncClient()
        self.async_client.force_login(self.user)
        self.client.force_login(self.user)

    def paginate_queryset(self, request: Request):
        return list(self.pagination.paginate_queryset(self.queryset, request))

    async def _compare_page_results(self, results, sort_key, start, end):
        page_2_expected = [
            pk
            async for pk in (
                Docket.objects.all()
                .order_by(sort_key)[start:end]
                .values_list("pk", flat=True)
            )
        ]

        self.assertEqual(
            results,
            list(page_2_expected),
            msg=f"Error comparing {sort_key} results from: {start} to {end} ",
        )

    async def _api_v4_request(self, endpoint, params, method="get"):
        url = reverse(endpoint, kwargs={"version": "v4"})
        api_client = await sync_to_async(make_client)(self.user_1.user.pk)
        if method == "get":
            return await api_client.get(url, params)
        if method == "post":
            return await api_client.post(url, params)
        return None

    @classmethod
    def generate_test_cursor(cls, paginator, ordering_key: str) -> str | None:
        """Generates a valid cursor for testing according to the ordering key type.

        Args:
            paginator: paginator object to encode cursor.
            ordering_key: The ordering key of the cursor.

        Returns:
            A valid cursor for testing.
        """
        position = 10 if "id" in ordering_key else now()
        cursor = Cursor(offset=1, reverse=False, position=position)
        encoded_cursor = paginator.encode_cursor(cursor)
        parsed_url = urlparse(encoded_cursor)
        query_params = parse_qs(parsed_url.query)
        return query_params.get("cursor", [None])[0]

    async def _base_test_for_v4_endpoints(
        self,
        endpoint,
        default_ordering,
        secondary_cursor_key,
        non_cursor_key,
        viewset,
    ):
        """Base test for V4 endpoints for cursor and page number pagination."""
        cursor_paginator = CursorPagination()
        cursor_paginator.base_url = "/"

        # Mock handle_database_cursor_pagination
        # Initialize call count and call arguments tracking
        handle_database_cursor_pagination_wrapper.call_count = 0
        handle_database_cursor_pagination_wrapper.call_args = None
        with mock.patch.object(
            VersionBasedPagination,
            "handle_database_cursor_pagination",
            new=handle_database_cursor_pagination_wrapper,
        ) as mock_cursor_pagination:
            cursor_value = V4DRFPaginationTest.generate_test_cursor(
                cursor_paginator, default_ordering
            )
            # Confirm the default sorting key works with cursor pagination
            response = await self._api_v4_request(
                endpoint, {"cursor": cursor_value}
            )
        self.assertEqual(
            response.status_code,
            200,
            msg="Wrong status code primary cursor key.",
        )
        self.assertEqual(
            mock_cursor_pagination.call_count,
            1,
            msg="Wrong number of cursor calls",
        )
        args = mock_cursor_pagination.call_args
        requested_ordering = args[2]
        self.assertEqual(
            requested_ordering, default_ordering, msg="Wrong ordering key"
        )

        # Try a different cursor sorting key.
        cursor_value = V4DRFPaginationTest.generate_test_cursor(
            cursor_paginator, secondary_cursor_key
        )
        params = {"order_by": secondary_cursor_key, "cursor": cursor_value}
        handle_database_cursor_pagination_wrapper.call_count = 0
        handle_database_cursor_pagination_wrapper.call_args = None
        with mock.patch.object(
            VersionBasedPagination,
            "handle_database_cursor_pagination",
            new=handle_database_cursor_pagination_wrapper,
        ) as mock_cursor_pagination:
            response = await self._api_v4_request(endpoint, params)

        self.assertEqual(
            response.status_code,
            200,
            msg="Wrong status code secondary cursor key.",
        )

        # Confirm cursor pagination is also applied in this request for secondary_cursor_key
        self.assertEqual(
            mock_cursor_pagination.call_count,
            1,
            msg="Wrong number of cursor calls for secondary key",
        )
        args = mock_cursor_pagination.call_args
        requested_ordering = args[2]
        self.assertEqual(
            requested_ordering, secondary_cursor_key, msg="Wrong ordering key"
        )

        if non_cursor_key:
            # Try a non-cursor sorting key and avoid deep pagination
            params = {"order_by": non_cursor_key, "page": 20}
            with mock.patch.object(
                viewset, "pagination_class", ExamplePagination
            ):
                response = await self._api_v4_request(endpoint, params)
            self.assertEqual(
                response.status_code,
                404,
                msg="Wrong status code page number pagination.",
            )
            self.assertEqual(
                response.json()["detail"],
                "Invalid page: Deep API pagination is not allowed. Please review API documentation.",
            )

    async def _test_v4_non_cursor_endpoints(
        self,
        endpoint,
        additional_params,
        secondary_non_cursor_key,
        viewset,
    ):
        """Base test for V4 endpoints for cursor and page number pagination."""
        # Mock handle_database_cursor_pagination
        handle_database_cursor_pagination_wrapper.call_count = 0
        handle_database_cursor_pagination_wrapper.call_args = None
        with mock.patch.object(
            VersionBasedPagination,
            "handle_database_cursor_pagination",
            new=handle_database_cursor_pagination_wrapper,
        ) as mock_cursor_pagination:
            # Confirm the default sorting doesn't work with cursor pagination
            response = await self._api_v4_request(endpoint, additional_params)
        self.assertEqual(
            response.status_code,
            200,
            msg="Wrong status code primary cursor key.",
        )
        self.assertEqual(
            mock_cursor_pagination.call_count,
            0,
            msg="Wrong number of cursor calls",
        )

        # Confirm a secondary sorting key doesn't work with cursor pagination
        params = {"order_by": secondary_non_cursor_key}
        params.update(additional_params)
        handle_database_cursor_pagination_wrapper.call_count = 0
        handle_database_cursor_pagination_wrapper.call_args = None
        with mock.patch.object(
            VersionBasedPagination,
            "handle_database_cursor_pagination",
            new=handle_database_cursor_pagination_wrapper,
        ) as mock_cursor_pagination:
            response = await self._api_v4_request(endpoint, params)
        self.assertEqual(
            response.status_code,
            200,
            msg="Wrong status code primary cursor key.",
        )
        self.assertEqual(
            mock_cursor_pagination.call_count,
            0,
            msg="Wrong number of cursor calls",
        )

        # Confirm we can avoid deep pagination
        params.update({"page": 20})
        with mock.patch.object(viewset, "pagination_class", ExamplePagination):
            response = await self._api_v4_request(endpoint, params)
        self.assertEqual(
            response.status_code,
            404,
            msg="Wrong status code page number pagination.",
        )
        self.assertEqual(
            response.json()["detail"],
            "Invalid page: Deep API pagination is not allowed. Please review API documentation.",
        )

    def test_generic_page_one(self) -> None:
        """Confirm the content of a generic V4 page one."""
        request = Request(APIRequestFactory().get("/"))
        request.version = "v4"
        queryset = self.paginate_queryset(request)
        page_1_expected = Docket.objects.all().order_by("-id")[:5]
        self.assertEqual(queryset, list(page_1_expected))

    async def test_next_page_cursor_default_sorting(self) -> None:
        """Confirm cursor pagination is used as default pagination class on the default sorting key ID."""
        # Request then first page and compare the results.
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"})
            )
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "-id", 0, 5)

        # Go to the next page and compare the results.
        next_page_url = response.json()["next"]
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(next_page_url)
        results = response.json()["results"]
        ids = [result["id"] for result in results]
        self.assertEqual(len(results), 5)
        await self._compare_page_results(ids, "-id", 5, 10)

    async def test_next_page_cursor_date_created_sorting(self) -> None:
        """Confirm cursor pagination is used as pagination class when sorting by date_created which also supports cursor pagination."""
        params = {"order_by": "date_created"}
        # Request then first page and compare the results.
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "date_created", 0, 5)

        # Go to the next page and compare the results.
        next_page_url = response.json()["next"]
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(next_page_url)
        results = response.json()["results"]
        ids = [result["id"] for result in results]
        self.assertEqual(len(results), 5)
        await self._compare_page_results(ids, "date_created", 5, 10)

        # Inverse sorting:
        params = {"order_by": "-date_created"}
        # Request then first page and compare the results.
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "-date_created", 0, 5)

        # Go to the next page and compare the results.
        next_page_url = response.json()["next"]
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(next_page_url)
        results = response.json()["results"]
        ids = [result["id"] for result in results]
        self.assertEqual(len(results), 5)
        await self._compare_page_results(ids, "-date_created", 5, 10)

    async def test_next_page_date_filed_sorting(self) -> None:
        """Confirm normal pagination is used as the pagination class when sorting by keys other than ID and date_created, which don’t support cursor pagination, such as date_filed."""
        for i in range(5):
            await sync_to_async(DocketFactory)(
                court=self.court,
                source=Docket.HARVARD,
                pacer_case_id=f"1234{i + 1}",
                date_filed=date(2015, 8, i + 1),
            )

        params: dict[str, str | int] = {"order_by": "date_filed"}
        # Request then first page and compare the results. In this sorting key
        # results where date_filed is not None are shown first.
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "date_filed", 0, 5)

        # Go to the next page and compare the results. The exact order of the
        # results in this page is not checked because it is not guaranteed.
        # Due to None values.
        next_page_url = response.json()["next"]
        self.assertIn("page", next_page_url)
        params.update({"page": 2})
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        results = response.json()["results"]
        self.assertEqual(len(results), 5)

        # Inverse order. Here results with None date_filed are shown first.
        # The exact order of the  results is not checked because it is not
        # guaranteed. Due to None values.
        params = {"order_by": "-date_filed"}
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )

        self.assertEqual(response.status_code, 200, msg="Wrong status code")
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        next_page_url = response.json()["next"]
        self.assertIn("page", next_page_url)

        params.update({"page": 3})
        # Go to the last page. Confirm the results with date_filed are
        # properly ordered.
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "-date_filed", 10, 15)
        self.assertEqual(len(results), 5)

    async def test_ignore_cursor_or_page_params(self) -> None:
        """Confirm that the cursor or page param is ignored on a request that belongs to a sorting cursor-only or page-only key."""
        for i in range(5):
            await sync_to_async(DocketFactory)(
                court=self.court,
                source=Docket.HARVARD,
                pacer_case_id=f"1235{i + 1}",
                date_filed=date(2015, 8, i + 1),
            )

        params: dict[str, str | int] = {"order_by": "date_created"}
        # Start requesting the first page of date_created which uses cursor
        # pagination.
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        self.assertEqual(response.status_code, 200, msg="Wrong status code")
        results = response.json()["results"]
        self.assertEqual(len(results), 5)

        # Change the sorting key to date_filed which doesn't support cursor
        # pagination and go to the next page.
        next_page_url = response.json()["next"]
        next_page_url = next_page_url.replace(
            "order_by=date_created", "order_by=date_filed"
        )
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(next_page_url)

        # It should return the first page sorting results by date_filed, ignoring
        # the cursor param.
        self.assertEqual(response.status_code, 200, msg="Wrong status code")
        next_page_url = response.json()["next"]
        self.assertIn("page=2", next_page_url)
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "date_filed", 0, 5)

        # Request then second page sorting by ID, it should use cursor pagination
        # while the page param should be ignored.
        params = {"page": 2}
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )
        results = response.json()["results"]
        self.assertEqual(len(results), 5)
        ids = [result["id"] for result in results]
        await self._compare_page_results(ids, "-id", 0, 5)

    async def test_next_page_invalid_cursor_request(self) -> None:
        """Confirm that an invalid cursor error message is raised if the sorting key is changed to an incompatible one from the current cursor."""
        # Request the first page sorting by date_created
        params = {"order_by": "date_created"}
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(
                reverse("docket-list", kwargs={"version": "v4"}), params
            )

        self.assertEqual(response.status_code, 200, msg="Wrong status code")
        results = response.json()["results"]
        self.assertEqual(len(results), 5)

        # Change the sorting key to ID and go to the next page.
        # A 404 status code and Invalid cursor message should be raised.
        next_page_url = response.json()["next"]
        next_page_url = next_page_url.replace(
            "order_by=date_created", "order_by=id"
        )
        with mock.patch.object(
            DocketViewSet, "pagination_class", ExamplePagination
        ):
            response = await self.async_client.get(next_page_url)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Invalid cursor")

    async def test_alerts_endpoint(self):
        """Test the V4 Alerts endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="alert-list",
            default_ordering="-date_created",
            secondary_cursor_key="date_created",
            non_cursor_key="name",
            viewset=SearchAlertViewSet,
        )

    async def test_docket_entries_endpoint(self):
        """Test the V4 Docket Entries endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="docketentry-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="date_filed",
            viewset=DocketEntryViewSet,
        )

    async def test_originatingcourtinformation_endpoint(self):
        """Test the V4 Originating Court Information endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="originatingcourtinformation-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="date_filed",
            viewset=OriginatingCourtInformationViewSet,
        )

    async def test_recapdocument_endpoint(self):
        """Test the V4 RECAPDocument endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="recapdocument-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="date_upload",
            viewset=RECAPDocumentViewSet,
        )

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_scotus_metadata_v4_pagination"
    )
    async def test_scotus_docket_metadata_endpoint(self) -> None:
        """Test that the V4 SCOTUS docket metadata endpoint's cursor pagination works properly."""
        # override_flag writes to the database, which async code can't do
        # directly.
        await sync_to_async(self.enterContext)(
            override_flag("scotus-api", active=True)
        )
        await self._base_test_for_v4_endpoints(
            endpoint="scotusdocketmetadata-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=ScotusDocketMetadataViewSet,
        )

    @override_settings(WAFFLE_CACHE_PREFIX="test_scotus_entries_v4_pagination")
    async def test_scotus_docket_entries_endpoint(self) -> None:
        """Test the V4 SCOTUS docket entries endpoint pagination.

        Confirms that its cursor and page number pagination works properly.
        """
        # override_flag writes to the database, which async code can't do
        # directly.
        await sync_to_async(self.enterContext)(
            override_flag("scotus-api", active=True)
        )
        await self._base_test_for_v4_endpoints(
            endpoint="scotusdocketentry-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=SCOTUSDocketEntryViewSet,
        )

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_scotus_documents_v4_pagination"
    )
    async def test_scotus_documents_endpoint(self) -> None:
        """Test the V4 SCOTUS documents endpoint pagination.

        Confirms that its cursor and page number pagination works properly.
        """
        # override_flag writes to the database, which async code can't do
        # directly.
        await sync_to_async(self.enterContext)(
            override_flag("scotus-api", active=True)
        )
        await self._base_test_for_v4_endpoints(
            endpoint="scotusdocument-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="document_number",
            viewset=SCOTUSDocumentViewSet,
        )

    @override_settings(WAFFLE_CACHE_PREFIX="test_texas_entries_v4_pagination")
    async def test_texas_docket_entries_endpoint(self) -> None:
        """Test the V4 Texas docket entries endpoint pagination.

        Confirms that its cursor pagination works properly. It has no
        non-cursor sorting key, since it only sorts by indexed fields.
        """
        # override_flag writes to the database, which async code can't do
        # directly.
        await sync_to_async(self.enterContext)(
            override_flag("texas-api", active=True)
        )
        await self._base_test_for_v4_endpoints(
            endpoint="texasdocketentry-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=TexasDocketEntryViewSet,
        )

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_texas_documents_v4_pagination"
    )
    async def test_texas_documents_endpoint(self) -> None:
        """Test the V4 Texas documents endpoint pagination.

        Confirms that its cursor pagination works properly. It has no
        non-cursor sorting key, since it only sorts by indexed fields.
        """
        await sync_to_async(self.enterContext)(
            override_flag("texas-api", active=True)
        )
        await self._base_test_for_v4_endpoints(
            endpoint="texasdocument-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key=None,
            viewset=TexasDocumentViewSet,
        )

    async def test_audio_endpoint(self):
        """Test the V4 Audio endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="audio-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="date_blocked",
            viewset=AudioViewSet,
        )

    async def test_opinioncluster_endpoint(self):
        """Test the V4 OpinionCluster endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="opinioncluster-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="date_filed",
            viewset=OpinionClusterViewSet,
        )

    async def test_opinion_endpoint(self):
        """Test the V4 Opinion endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="opinion-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=OpinionViewSet,
        )

    async def test_opinions_cited_endpoint(self):
        """Test the V4 OpinionsCited endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="opinionscited-list",
            default_ordering="-id",
            secondary_cursor_key="id",
            non_cursor_key="citing_opinion",
            viewset=OpinionsCitedViewSet,
        )

    async def test_tag_endpoint(self):
        """Test the V4 Tag endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="tag-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="name",
            viewset=TagViewSet,
        )

    async def test_people_endpoint(self):
        """Test the V4 People endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="person-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="date_dob",
            viewset=PersonViewSet,
        )

    async def test_positions_endpoint(self):
        """Test the V4 Positions endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="position-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="date_elected",
            viewset=PeoplePositionViewSet,
        )

    async def test_retention_events_endpoint(self):
        """Test the V4 Retention Events endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="retentionevent-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="date_retention",
            viewset=RetentionEventViewSet,
        )

    async def test_educations_endpoint(self):
        """Test the V4 Educations endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="education-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=EducationViewSet,
        )

    async def test_schools_endpoint(self):
        """Test the V4 Schools endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="school-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="name",
            viewset=SchoolViewSet,
        )

    async def test_political_affiliations_endpoint(self):
        """Test the V4 Political Affiliations endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="politicalaffiliation-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="date_start",
            viewset=PoliticalAffiliationViewSet,
        )

    async def test_sources_endpoint(self):
        """Test the V4 Sources endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="source-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="date_accessed",
            viewset=SourceViewSet,
        )

    async def test_aba_ratings_endpoint(self):
        """Test the V4 ABA Ratings endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="abarating-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key="year_rated",
            viewset=ABARatingViewSet,
        )

    async def test_party_endpoint(self):
        """Test the V4 Party endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="party-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=PartyViewSet,
        )

    async def test_attorney_endpoint(self):
        """Test the V4 Attorney endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="attorney-list",
            default_ordering="-id",
            secondary_cursor_key="date_created",
            non_cursor_key=None,
            viewset=AttorneyViewSet,
        )

    async def test_processingqueue_endpoint(self):
        """Test the V4 ProcessingQueue endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="processingqueue-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=PacerProcessingQueueViewSet,
        )

    async def test_emailprocessingqueue_endpoint(self):
        """Test the V4 EmailProcessingQueue endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="emailprocessingqueue-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=EmailProcessingQueueViewSet,
        )

    async def test_pacerfetchqueue_endpoint(self):
        """Test the V4 PacerFetchQueue endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="pacerfetchqueue-list",
            default_ordering="-id",
            secondary_cursor_key="date_completed",
            non_cursor_key="",
            viewset=PacerFetchRequestViewSet,
        )

    async def test_fjcintegrateddatabase_endpoint(self):
        """Test the V4 FJCIntegratedDatabase endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="fjcintegrateddatabase-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="date_filed",
            viewset=FjcIntegratedDatabaseViewSet,
        )

    async def test_usertag_endpoint(self):
        """Test the V4 User Tag endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="UserTag-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="name",
            viewset=UserTagViewSet,
        )

    async def test_dockettag_endpoint(self):
        """Test the V4 DocketTag endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="DocketTag-list",
            default_ordering="-id",
            secondary_cursor_key="id",
            non_cursor_key="docket",
            viewset=DocketTagViewSet,
        )

    async def test_jsonversion_endpoint(self):
        """Test the V4 JSONVersion endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="jsonversion-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=JSONViewSet,
        )

    async def test_scotusmap_endpoint(self):
        """Test the V4 SCOTUSMap endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="scotusmap-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="user",
            viewset=VisualizationViewSet,
        )

    async def test_agreement_endpoint(self):
        """Test the V4 Agreement endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="agreement-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=AgreementViewSet,
        )

    async def test_debt_endpoint(self):
        """Test the V4 Debt endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="debt-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=DebtViewSet,
        )

    async def test_financialdisclosure_endpoint(self):
        """Test the V4 Financial Disclosure endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="financialdisclosure-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=FinancialDisclosureViewSet,
        )

    async def test_gift_endpoint(self):
        """Test the V4 Gift endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="gift-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=GiftViewSet,
        )

    async def test_investment_endpoint(self):
        """Test the V4 Investment endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="investment-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=InvestmentViewSet,
        )

    async def test_noninvestmentincome_endpoint(self):
        """Test the V4 Non-Investment Income endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="noninvestmentincome-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=NonInvestmentIncomeViewSet,
        )

    async def test_disclosureposition_endpoint(self):
        """Test the V4 Disclosure Position endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="disclosureposition-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=DisclosurePositionViewSet,
        )

    async def test_reimbursement_endpoint(self):
        """Test the V4 Reimbursement endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="reimbursement-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=ReimbursementViewSet,
        )

    async def test_spouseincome_endpoint(self):
        """Test the V4 Spouse Income endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="spouseincome-list",
            default_ordering="-id",
            secondary_cursor_key="date_modified",
            non_cursor_key="",
            viewset=SpouseIncomeViewSet,
        )

    async def test_docket_alert_endpoint(self):
        """Test the V4 DocketAlert endpoint confirming that their cursor and page number pagination works properly."""
        await self._base_test_for_v4_endpoints(
            endpoint="docket-alert-list",
            default_ordering="-date_created",
            secondary_cursor_key="date_created",
            non_cursor_key="",
            viewset=DocketAlertViewSet,
        )

    # non-cursor pagination endpoints
    async def test_courts_endpoint(self):
        """Test the V4 Courts endpoint confirming page number pagination works properly."""
        await self._test_v4_non_cursor_endpoints(
            endpoint="court-list",
            additional_params={},
            secondary_non_cursor_key="end_date",
            viewset=CourtViewSet,
        )

    async def test_recap_query_endpoint(self):
        """Test the V4 RECAPQuery endpoint confirming page number pagination works properly."""
        await self._test_v4_non_cursor_endpoints(
            endpoint="fast-recapdocument-list",
            additional_params={"pacer_doc_id": "1"},
            secondary_non_cursor_key="pacer_doc_id",
            viewset=PacerDocIdLookupViewSet,
        )

    async def test_membership_webhooks_endpoint(self):
        """Test membership-webhooks endpoint works on V4."""
        r = await self._api_v4_request("membership-webhooks-list", {}, "post")
        data = json.loads(r.content)
        self.assertIn("This field is required.", data["eventTrigger"])
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)

    async def test_citation_lookup_endpoint(self):
        """Test CitationLookup endpoint works on V4."""
        r = await self._api_v4_request(
            "citation-lookup-list", {"text": "this is a text"}, "post"
        )
        data = json.loads(r.content)
        # The response should be an empty json object and a success HTTP code.
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(data), 0)


class DRFRecapPermissionTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        # Add the permissions to the user.
        UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )

        cls.paths = [
            reverse(path, kwargs={"version": "v3"})
            for path in [
                "recapdocument-list",
                "docketentry-list",
                "attorney-list",
                "party-list",
            ]
        ]

    async def test_authenticated_user_has_access(self) -> None:
        """Authenticated users can read all RECAP endpoints."""
        self.assertTrue(
            await self.async_client.alogin(
                username="recap-user", password="password"
            )
        )
        for path in self.paths:
            r = await self.async_client.get(path)
            self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_anonymous_user_lacks_access(self) -> None:
        """Anonymous users are denied access to RECAP endpoints."""
        for path in self.paths:
            r = await self.async_client.get(path)
            self.assertIn(
                r.status_code,
                (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN),
            )


class WebhooksProxySecurityTest(TestCase):
    """Test Webhook proxy security."""

    @classmethod
    def setUpTestData(cls):
        cls.user_profile = UserProfileWithParentsFactory()
        cls.webhook_https = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://127.0.0.1:3000",
            enabled=True,
        )

        cls.webhook_http = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="http://127.0.0.1:3000",
            enabled=True,
        )
        cls.webhook_0_0_0_0 = WebhookFactory(
            user=cls.user_profile.user,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="http://0.0.0.0:5050",
            enabled=True,
        )

    def test_avoid_sending_webhooks_to_internal_ips(self):
        """Can we avoid sending webhooks to internal IPs?"""
        webhook_event = WebhookEventFactory(
            webhook=self.webhook_https,
            content="{'message': 'ok_1'}",
            event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
        )
        send_webhook_event(webhook_event)
        webhook_event.refresh_from_db()
        self.assertNotEqual(
            webhook_event.response,
            "",
            msg="Empty response from insecure webhook post. Is cl-webhook-sentry up?",
        )
        self.assertIn("IP 127.0.0.1 is blocked", webhook_event.response)
        self.assertEqual(
            webhook_event.status_code,
            HTTPStatus.FORBIDDEN,
        )

        webhook_event_2 = WebhookEventFactory(
            webhook=self.webhook_http,
            content="{'message': 'ok_1'}",
            event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
        )
        send_webhook_event(webhook_event_2)
        webhook_event_2.refresh_from_db()
        self.assertNotEqual(
            webhook_event.response,
            "",
            msg="Empty response from insecure webhook post. Is cl-webhook-sentry up?",
        )
        self.assertIn("IP 127.0.0.1 is blocked", webhook_event_2.response)
        self.assertEqual(
            webhook_event_2.status_code,
            HTTPStatus.FORBIDDEN,
        )

        webhook_event_3 = WebhookEventFactory(
            webhook=self.webhook_0_0_0_0,
            content="{'message': 'ok_1'}",
            event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
        )
        send_webhook_event(webhook_event_3)
        webhook_event_3.refresh_from_db()
        self.assertNotEqual(
            webhook_event.response,
            "",
            msg="Empty response from insecure webhook post. Is cl-webhook-sentry up?",
        )
        self.assertIn("IP 0.0.0.0 is blocked", webhook_event_3.response)
        self.assertEqual(
            webhook_event_3.status_code,
            HTTPStatus.FORBIDDEN,
        )


class WebhooksMilestoneEventsTest(TestCase):
    """Test Webhook milestone events tracking."""

    @classmethod
    def setUpTestData(cls):
        cls.user_profile_1 = UserProfileWithParentsFactory()
        cls.user_profile_2 = UserProfileWithParentsFactory()
        cls.webhook_user_1 = WebhookFactory(
            user=cls.user_profile_1.user,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/",
            enabled=True,
        )
        cls.webhook_user_2 = WebhookFactory(
            user=cls.user_profile_2.user,
            event_type=WebhookEventType.RECAP_FETCH,
            url="https://example.com/",
            enabled=True,
        )

    def setUp(self) -> None:
        self.r = get_redis_interface("STATS")
        self.flush_stats()

    def tearDown(self) -> None:
        self.flush_stats()

    def flush_stats(self) -> None:
        # Flush existing stats
        keys = self.r.keys("webhook:*")
        if keys:
            self.r.delete(*keys)

    @mock.patch(
        "cl.api.utils.get_webhook_logging_prefix",
        return_value="webhook:test_1",
    )
    async def test_webhook_milestone_events_creation(self, mock_prefix):
        """Are webhook events properly tracked and milestone events created?"""
        webhook_event_1 = await sync_to_async(WebhookEventFactory)(
            webhook=self.webhook_user_1,
            content="{'message': 'ok_1'}",
            event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
        )
        # Send one webhook event for user_1.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            await sync_to_async(send_webhook_event)(webhook_event_1)

        webhook_events = WebhookEvent.objects.all()
        self.assertEqual(await webhook_events.acount(), 1)
        webhook_events_first = await webhook_events.afirst()
        self.assertEqual(
            webhook_events_first.event_status, WEBHOOK_EVENT_STATUS.SUCCESSFUL
        )

        total_events = Event.objects.filter(user=None).order_by("date_created")
        user_1_events = Event.objects.filter(
            user=self.webhook_user_1.user
        ).order_by("date_created")

        # Confirm one webhook global event and a webhook user event are created
        self.assertEqual(await total_events.acount(), 1)
        self.assertEqual(await user_1_events.acount(), 1)
        global_description = (
            f"User '{self.webhook_user_1.user.username}' "
            f"has placed their {intcomma(ordinal(1))} webhook event."
        )
        user_1_events_first = await user_1_events.afirst()
        self.assertEqual(user_1_events_first.description, global_description)
        user_description = "Webhooks have logged 1 total successful events."
        total_events_first = await total_events.afirst()
        self.assertEqual(total_events_first.description, user_description)

        # Send 4 more new webhook events for user_1:
        for _ in range(4):
            webhook_event = await sync_to_async(WebhookEventFactory)(
                webhook=self.webhook_user_1,
                content="{'message': 'ok_1'}",
                event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
            )
            with mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ):
                await sync_to_async(send_webhook_event)(webhook_event)

        self.assertEqual(await webhook_events.acount(), 5)

        # Confirm new global and user webhook events are created.
        self.assertEqual(await total_events.acount(), 2)
        self.assertEqual(await user_1_events.acount(), 2)
        # Confirm the new events counter were properly increased.
        user_description = (
            f"User '{self.webhook_user_1.user.username}' "
            f"has placed their {intcomma(ordinal(5))} webhook event."
        )
        user_1_events_last = await user_1_events.alast()
        self.assertEqual(user_1_events_last.description, user_description)
        global_description = "Webhooks have logged 5 total successful events."
        total_events_last = await total_events.alast()
        self.assertEqual(total_events_last.description, global_description)

        # Send 5 new webhook events for user_2
        for _ in range(5):
            webhook_event_2 = await sync_to_async(WebhookEventFactory)(
                webhook=self.webhook_user_2,
                content="{'message': 'ok_2'}",
                event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
            )
            with mock.patch(
                "cl.api.webhooks.requests.post",
                side_effect=lambda *args, **kwargs: MockResponse(
                    200, mock_raw=True
                ),
            ):
                await sync_to_async(send_webhook_event)(webhook_event_2)

        user_2_events = Event.objects.filter(
            user=self.webhook_user_2.user
        ).order_by("date_created")

        # Confirm 5 webhook milestone event for user_2
        user_description = (
            f"User '{self.webhook_user_2.user.username}' "
            f"has placed their {intcomma(ordinal(5))} webhook event."
        )
        user_2_events_last = await user_2_events.alast()
        self.assertEqual(user_2_events_last.description, user_description)

        # Confirm 10 global webhook milestone event
        global_description = "Webhooks have logged 10 total successful events."
        total_events_last = await total_events.alast()
        self.assertEqual(total_events_last.description, global_description)

    @mock.patch(
        "cl.api.utils.get_webhook_logging_prefix",
        return_value="webhook:test_2",
    )
    async def test_avoid_logging_not_successful_webhook_events(
        self, mock_prefix
    ):
        """Can we avoid logging debug and failing webhook events?"""
        webhook_event_1 = await sync_to_async(WebhookEventFactory)(
            webhook=self.webhook_user_1,
            content="{'message': 'ok_1'}",
            event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
        )
        # Send a webhook event that fails to be delivered.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                500, mock_raw=True
            ),
        ):
            await sync_to_async(send_webhook_event)(webhook_event_1)

        webhook_events = WebhookEvent.objects.all()
        await webhook_event_1.arefresh_from_db()
        self.assertEqual(
            webhook_event_1.event_status, WEBHOOK_EVENT_STATUS.ENQUEUED_RETRY
        )
        self.assertEqual(await webhook_events.acount(), 1)
        # Confirm no milestone event should be created.
        milestone_events = Event.objects.all()
        self.assertEqual(await milestone_events.acount(), 0)

        webhook_event_2 = await sync_to_async(WebhookEventFactory)(
            webhook=self.webhook_user_1,
            content="{'message': 'ok_1'}",
            event_status=WEBHOOK_EVENT_STATUS.IN_PROGRESS,
            debug=True,
        )
        # Send a debug webhook event.
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockResponse(
                200, mock_raw=True
            ),
        ):
            await sync_to_async(send_webhook_event)(webhook_event_2)

        await webhook_event_2.arefresh_from_db()
        self.assertEqual(
            webhook_event_2.event_status, WEBHOOK_EVENT_STATUS.SUCCESSFUL
        )
        self.assertEqual(await webhook_events.acount(), 2)
        # Confirm no milestone event should be created.
        self.assertEqual(await milestone_events.acount(), 0)


class CountParameterTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.user_1 = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        permissions = Permission.objects.filter(
            codename__in=["has_recap_api_access", "has_recap_upload_access"]
        )
        cls.user_1.user.user_permissions.add(*permissions)

        cls.court_canb = CourtFactory(id="canb")
        cls.court_cand = CourtFactory(id="cand")

        cls.url = reverse("docket-list", kwargs={"version": "v4"})

        for i in range(7):
            DocketFactory(
                court=cls.court_canb,
                source=Docket.RECAP,
                pacer_case_id=str(100 + i),
            )
        for i in range(5):
            DocketFactory(
                court=cls.court_cand,
                source=Docket.HARVARD,
                pacer_case_id=str(200 + i),
            )

    def setUp(self):
        self.client = make_client(self.user_1.user.pk)

    async def test_count_on_returns_only_count(self):
        """Test that when 'count=on' is specified, the API returns only the count."""
        params = {"count": "on"}
        response = await self.client.get(self.url, params)

        self.assertEqual(response.status_code, 200)
        # The response should only contain the 'count' key
        self.assertEqual(list(response.data.keys()), ["count"])
        self.assertIsInstance(response.data["count"], int)
        # The count should match the total number of dockets
        expected_count = await Docket.objects.acount()
        self.assertEqual(response.data["count"], expected_count)

    async def test_standard_response_includes_count_url(self):
        """Test that the standard response includes a 'count' key with the count URL."""
        response = await self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("count", response.data)
        count_url = response.data["count"]
        self.assertIsInstance(count_url, str)
        self.assertIn("count=on", count_url)

    async def test_invalid_count_parameter(self):
        """Test that invalid 'count' parameter values are handled appropriately."""
        params = {"count": "invalid"}
        response = await self.client.get(self.url, params)

        self.assertEqual(response.status_code, 200)
        # The response should be the standard paginated response
        self.assertIn("results", response.data)
        self.assertIsInstance(response.data["results"], list)

    async def test_count_with_filters(self):
        """Test that the count returned matches the filters applied."""
        params = {"court": "canb", "source": Docket.RECAP, "count": "on"}
        response = await self.client.get(self.url, params)

        self.assertEqual(response.status_code, 200)
        expected_count = await Docket.objects.filter(
            court__id="canb",
            source=Docket.RECAP,
        ).acount()
        self.assertEqual(response.data["count"], expected_count)

    async def test_count_with_no_results(self):
        """Test that 'count=on' returns zero when no results match the filters."""
        params = {"court": "cand", "source": Docket.RECAP, "count": "on"}
        response = await self.client.get(self.url, params)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)


class TestApiUsage(SimpleTestCase):
    """Tests for combining v3 and v4 API usage data."""

    def setUp(self):
        """Set up test environment before each test.

        We create fresh mocks to avoid state bleeding between tests.
        """
        self.mock_redis = MagicMock()
        self.mock_pipeline = MagicMock()
        self.mock_redis.pipeline.return_value = self.mock_pipeline

    @patch("cl.api.utils.get_redis_interface")
    def test_single_date_combined_usage(self, mock_get_redis):
        """Test the following for a single date.

        1. Both v3 and v4 usage is fetched
        2. Counts are properly combined
        3. The output format matches template expectations.
        """
        mock_get_redis.return_value = self.mock_redis

        self.mock_pipeline.execute.return_value = [
            # First result: v3 API data
            [("1", 100.0), ("2", 50.0)],
            # Second result: v4 API data
            [("1", 50.0), ("2", 25.0)],
        ]

        results = invert_user_logs(
            start="2023-01-01", end="2023-01-01", add_usernames=False
        )

        expected = defaultdict(dict)
        expected[1] = OrderedDict({"2023-01-01": 150, "total": 150})
        expected[2] = OrderedDict({"2023-01-01": 75, "total": 75})

        self.assertEqual(results, expected)

    @patch("cl.api.utils.get_redis_interface")
    def test_multiple_dates_combined_usage(self, mock_get_redis):
        """Test the following across multiple dates.

        1. API usage is correctly combined from both v3 and v4
        2. Totals accumulate properly across dates
        3. The data structure matches template expectations
        4. Date ordering is preserved.
        """
        mock_get_redis.return_value = self.mock_redis
        self.mock_pipeline.execute.return_value = [
            # January 1st - v3 API
            [("1", 100.0), ("2", 50.0)],
            # January 1st - v4 API
            [("1", 50.0), ("2", 25.0)],
            # January 2nd - v3 API
            [("1", 200.0), ("2", 100.0)],
            # January 2nd - v4 API
            [("1", 100.0), ("2", 50.0)],
        ]

        results = invert_user_logs(
            start="2023-01-01", end="2023-01-02", add_usernames=False
        )

        # User 1:
        #   Jan 1: 150 (100 from v3 + 50 from v4)
        #   Jan 2: 300 (200 from v3 + 100 from v4)
        #   Total: 450
        # User 2:
        #   Jan 1: 75 (50 from v3 + 25 from v4)
        #   Jan 2: 150 (100 from v3 + 50 from v4)
        #   Total: 225
        expected = defaultdict(dict)
        expected[1] = OrderedDict(
            {"2023-01-01": 150, "2023-01-02": 300, "total": 450}
        )
        expected[2] = OrderedDict(
            {"2023-01-01": 75, "2023-01-02": 150, "total": 225}
        )

        self.assertEqual(results, expected)

    @patch("cl.api.utils.get_redis_interface")
    def test_single_user_usage_combines_versions(self, mock_get_redis):
        """get_user_api_usage sums v3 and v4 scores per date."""
        mock_get_redis.return_value = self.mock_redis
        self.mock_pipeline.execute.return_value = [
            100.0,  # Jan 1 v3
            50.0,  # Jan 1 v4
            None,  # Jan 2 v3, no usage
            25.0,  # Jan 2 v4
        ]

        results = get_user_api_usage(1, start="2023-01-01", end="2023-01-02")

        self.assertEqual(
            results, {"2023-01-01": 150, "2023-01-02": 25, "total": 175}
        )
        # Guards the member encoding: a mismatch reads as zero, not an error.
        self.mock_pipeline.zscore.assert_any_call(
            "api:v4.user.d:2023-01-01.counts", 1
        )

    @patch("cl.api.utils.get_redis_interface")
    def test_single_user_usage_with_no_history(self, mock_get_redis):
        """A user with no requests in the range still gets a total."""
        mock_get_redis.return_value = self.mock_redis
        self.mock_pipeline.execute.return_value = [None, None]

        results = get_user_api_usage(1, start="2023-01-01", end="2023-01-01")

        self.assertEqual(results, {"total": 0})

    @patch("cl.api.utils.get_redis_interface")
    def test_anonymous_user_handling(self, mock_get_redis):
        """Test the handling of anonymous users, which have the following special requirements.

        1. Both 'None' and 'AnonymousUser' should be treated as the same user
        2. They should be combined under 'AnonymousUser' in the output
        3. Their usage should be summed correctly across both identifiers
        4. They should work with both API versions.
        """
        mock_get_redis.return_value = self.mock_redis
        self.mock_pipeline.execute.return_value = [
            # January 1st - v3
            [
                ("None", 30.0),
                ("1", 100.0),
                ("AnonymousUser", 20.0),
            ],
            # January 1st - v4
            [
                ("AnonymousUser", 25.0),
                ("1", 50.0),
            ],
            # January 2nd - v3
            [("None", 40.0), ("1", 200.0)],
            # January 2nd - v4
            [
                ("1", 100.0),
                ("AnonymousUser", 35.0),
            ],
        ]

        results = invert_user_logs(
            start="2023-01-01", end="2023-01-02", add_usernames=False
        )

        expected = defaultdict(dict)
        # Expected results:
        # Anonymous user on Jan 1:
        #   - v3: 30 (None) + 20 (AnonymousUser) = 50
        #   - v4: 25 (AnonymousUser) = 25
        #   - Total for Jan 1: 75
        # Anonymous user on Jan 2:
        #   - v3: 40 (None) = 40
        #   - v4: 35 (AnonymousUser) = 35
        #   - Total for Jan 2: 75
        # Anonymous total across all dates: 150
        expected["AnonymousUser"] = OrderedDict(
            {
                "2023-01-01": 75,
                "2023-01-02": 75,
                "total": 150,
            }
        )
        expected[1] = OrderedDict(
            {
                "2023-01-01": 150,
                "2023-01-02": 300,
                "total": 450,
            }
        )

        self.assertEqual(results, expected)

        self.assertNotIn("None", results)

        self.assertIn("AnonymousUser", results)

        # Verify ordering is maintained even with anonymous users
        anonymous_data = results["AnonymousUser"]
        dates = list(anonymous_data.keys())
        dates.remove("total")
        self.assertEqual(dates, ["2023-01-01", "2023-01-02"])


@patch("cl.api.utils.make_cache_key_for_no_filter_mixin")
@mock.patch(
    "cl.api.utils.get_logging_prefix",
    return_value="api:TestCache",
)
@mock.patch.object(LoggingMixin, "milestones", new=[100])
class CacheListApiResponseTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserFactory()

    def setUp(self):
        self.cache = caches["db_cache"]
        self.async_client = AsyncClient()
        self.async_client.force_login(self.user)
        self.client.force_login(self.user)
        return super().setUp()

    def tearDown(self):
        r = get_redis_interface("STATS")
        keys = r.keys("api:TestCache*")
        if keys:
            r.delete(*keys)

    def _check_cached_request(self, path, params, cache_key):
        """Helper method to verify caching behavior for a given request.

        Args:
            path (str): The URL path to make the request to.
            params (dict): Dictionary of query parameters for the request.
            cache_key (str): The expected cache key for the response.
        """
        # Checks the cache key does not exist before the first request
        self.assertFalse(self.cache.has_key(cache_key))

        # Make the first request and capture the number of database queries
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(path, params)

        # After the first request, the cache key should exist
        self.assertTrue(self.cache.has_key(cache_key))
        # Verify that more than one query was executed for the initial request
        self.assertGreater(len(ctx.captured_queries), 1)

        # Repeat the same query to verify it's served from the cache
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(path, params)

        # For the cached request, at most 2 queries should be executed: one to
        # check the authenticated user, and another to get the cached data.
        self.assertLessEqual(
            len(ctx.captured_queries),
            2,
            msg=f"{len(ctx.captured_queries)} queries executed, at most 2 expected",
        )

    def test_no_filters_no_pagination_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that a response is cached when there are no filters and no pagination."""
        fake_cache_key = "cache_no_filter_no_pagination"
        # Mock the method that generates the cache key to return a predictable value
        mock_cache_key_method.return_value = fake_cache_key

        # Call the helper method to check caching behavior with no parameters
        path = reverse("docket-list", kwargs={"version": "v4"})
        self._check_cached_request(
            path=path, params={}, cache_key=fake_cache_key
        )

        # Delete the fake key after the test
        self.cache.delete(fake_cache_key)

    def test_no_filters_count_request_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that a v4 count request is cached when no filters are applied."""
        fake_cache_key = "cache_no_filter_count_request"
        mock_cache_key_method.return_value = fake_cache_key

        # Resolve the URL for the 'docket-list' endpoint and add the count
        # parameter
        path = reverse("docket-list", kwargs={"version": "v4"})
        params = {"count": "on"}

        # Call the helper method to check caching behavior with parameters
        self._check_cached_request(path, params, fake_cache_key)

        # Delete the fake key after the test
        self.cache.delete(fake_cache_key)

    def test_count_request_with_filters_not_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that a v4 count request is not cached when filters are applied."""
        fake_cache_key = "count_request_w_filters_no_cache"
        mock_cache_key_method.return_value = fake_cache_key

        # Resolve the URL for the 'docket-list' endpoint and add the count
        # parameter
        path = reverse("docket-list", kwargs={"version": "v4"})
        params = {"count": "on", "pacer_case_id": 533886}

        # Checks the cache key does not exist before the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

        # Make the request with filters
        self.client.get(path, params)

        # Confirm the cache key still does not exist after the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

    def test_no_filters_ordering_request_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that a ordered response is cached when no filters are requested."""
        fake_cache_key = "cache_no_filter_count_request"
        mock_cache_key_method.return_value = fake_cache_key

        # Resolve the URL for the 'docket-list' endpoint and add a custom order
        path = reverse("docket-list", kwargs={"version": "v4"})
        params = {"order_by": "-id"}

        # Call the helper method to check caching behavior with parameters
        self._check_cached_request(path, params, fake_cache_key)

        # Delete the fake key after the test
        self.cache.delete(fake_cache_key)

    def test_filters_applied_not_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that a response is NOT cached when filters are applied."""
        fake_cache_key = "cache_filters_key"
        mock_cache_key_method.return_value = fake_cache_key

        # Resolve the URL for the 'docket-list' endpoint and add a filter
        path = reverse("docket-list", kwargs={"version": "v4"})
        params = {"court": "ca1"}

        # Checks the cache key does not exist before the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

        # Make the request with filters
        self.client.get(path, params)

        # Confirm the cache key still does not exist after the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

        # Delete the fake key after the test
        self.cache.delete(fake_cache_key)

    def test_pagination_applied_not_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that a response is NOT cached when pagination (cursor or page) is applied."""
        fake_cache_key = "cache_page_or_cursor"
        mock_cache_key_method.return_value = fake_cache_key

        # Checks the cache key does not exist before the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

        # Resolve the URL for the 'docket-list' endpoint and add a cursor
        path = reverse("docket-list", kwargs={"version": "v4"})
        cursor_paginator = CursorPagination()
        cursor_paginator.base_url = "/"
        cursor = V4DRFPaginationTest.generate_test_cursor(
            cursor_paginator, "id"
        )
        params = {"cursor": cursor}

        # Make the request with cursor pagination
        self.client.get(path, params)

        # Confirm the cache key still does not exist after the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

    def test_dynamic_fields_applied_not_cached(
        self, mock_get_logging_prefix, mock_cache_key_method
    ):
        """Test that responses with dynamic 'fields' or 'omit' parameters are not cached."""
        fake_cache_key = "cache_dynamic_fields"
        mock_cache_key_method.return_value = fake_cache_key

        # Checks the cache key does not exist before the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

        # Resolve the URL for the 'docket-list' endpoint
        path = reverse("docket-list", kwargs={"version": "v4"})

        # --- Test with 'fields' parameter ---
        # Define parameters to request specific fields.
        params = {"fields": "id"}

        # Make the request with the fields param
        self.client.get(path, params)

        # Confirm the cache key still does not exist after the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

        # --- Test with 'omit' parameter ---
        # Define parameters to omit specific fields.
        params = {"omit": "id"}

        # Make the request with the omit param
        self.client.get(path, params)

        # Confirm the cache key still does not exist after the request
        self.assertFalse(self.cache.has_key(fake_cache_key))

    def test_empty_dynamic_fields_not_cached(
        self,
        mock_get_logging_prefix: MagicMock,
        mock_cache_key_method: MagicMock,
    ) -> None:
        """Empty `fields` or `omit` parameters skip the cache too."""
        fake_cache_key = "cache_empty_dynamic_fields"
        mock_cache_key_method.return_value = fake_cache_key
        path = reverse("docket-list", kwargs={"version": "v4"})

        for param in ("fields", "omit"):
            with self.subTest(param=param):
                response = self.client.get(path, {param: ""})
                self.assertEqual(response.status_code, HTTPStatus.OK)
                self.assertFalse(self.cache.has_key(fake_cache_key))

    def test_empty_fields_does_not_share_cache_with_full_list(
        self,
        mock_get_logging_prefix: MagicMock,
        mock_cache_key_method: MagicMock,
    ) -> None:
        """An empty `fields` request neither fills nor reads the list cache.

        `?fields=` strips every field, so sharing the cache key would hand
        empty objects to the next user who asks for the full list, or full
        objects to someone who asked for none.
        """
        fake_cache_key = "cache_empty_fields_vs_full_list"
        mock_cache_key_method.return_value = fake_cache_key
        self.addCleanup(self.cache.delete, fake_cache_key)
        docket = DocketFactory()
        other_user = UserFactory()
        path = reverse("docket-list", kwargs={"version": "v4"})

        # Cold cache: the empty request runs first, then another user asks
        # for the full list.
        empty = self.client.get(path, {"fields": ""}).json()["results"]
        self.assertEqual(empty, [{}])
        self.client.force_login(other_user)
        full = self.client.get(path).json()["results"]
        self.assertEqual(full[0].get("id"), docket.pk)

        # Warm cache: the full list is now cached, but the empty request
        # still gets empty objects.
        self.assertTrue(self.cache.has_key(fake_cache_key))
        self.client.force_login(self.user)
        empty = self.client.get(path, {"fields": ""}).json()["results"]
        self.assertEqual(empty, [{}])


class EventCountApiTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        # Get the versioned URL for the increment-event endpoint
        cls.increment_event_v4 = reverse(
            "increment-event-list", kwargs={"version": "v4"}
        )

    def test_can_validate_label_format(self):
        """Verify invalid event labels are rejected with a 400 response."""
        invalid_label = "invalid-label-format"
        response = self.client.post(
            self.increment_event_v4, {"label": invalid_label}
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        data = response.data
        self.assertEqual(data["label"][0], "Invalid label format provided.")

        more_than_10_digit_label = "d.12345678910:view"
        response = self.client.post(
            self.increment_event_v4, {"label": more_than_10_digit_label}
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        data = response.data
        self.assertEqual(data["label"][0], "Invalid label format provided.")

    def test_can_create_new_events(self):
        """Verify new events can be created through the API."""
        label = "d.123:view"

        # Ensure no existing record
        event_record = GenericCount.objects.filter(label=label)
        self.assertFalse(event_record.exists())

        # First request — should create the counter with value 0, return it
        response = self.client.post(self.increment_event_v4, {"label": label})
        self.assertEqual(response.status_code, HTTPStatus.ACCEPTED)

        data = response.data
        self.assertEqual(data["label"], label)
        self.assertEqual(data["value"], 0)

        # Counter should now exist and be 1
        view_counter = event_record.first()
        self.assertIsNotNone(view_counter)
        self.assertEqual(view_counter.value, 1)

    def test_can_increment_exiting_events(self):
        """Verify existing events can be incremented through the API."""
        # Create an initial event record
        label = "d.345:view"
        event_record = GenericCount.objects.create(label=label, value=3)

        response = self.client.post(self.increment_event_v4, {"label": label})
        self.assertEqual(response.status_code, HTTPStatus.ACCEPTED)

        # Refresh the event_record object from the database
        event_record.refresh_from_db()
        # Assert that the value of the event record has been incremented by 1
        self.assertEqual(event_record.value, 4)


class DeferredDocketEntryTestMixin:
    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        deferred_or_only_fields, _ = qs.query.deferred_loading
        return Response(
            {
                "deferred_or_only": set(deferred_or_only_fields),
                "prefetches": qs._prefetch_related_lookups,
            },
            status=status.HTTP_200_OK,
        )


class DeferredDocketEntryViewSet(
    DeferredDocketEntryTestMixin, DocketEntryViewSet
):
    queryset = (
        DocketEntry.objects.select_related(
            "docket",
        )
        .prefetch_related(
            "recap_documents__tags",
            "tags",
        )
        .defer("recap_sequence_number")
        .order_by("-id")
    )


class DeferredDocketEntryOnlyViewSet(
    DeferredDocketEntryTestMixin, DocketEntryViewSet
):
    queryset = (
        DocketEntry.objects.select_related(
            "docket",
        )
        .prefetch_related(
            "recap_documents__tags",
            "tags",
        )
        .only("id", "recap_sequence_number")
        .order_by("-id")
    )


class DynamicNestedFieldsMixinTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.factory = RequestFactory()
        cls.view = DeferredDocketEntryViewSet.as_view({"get": "list"})
        cls.view_2 = DeferredDocketEntryOnlyViewSet.as_view({"get": "list"})

        cls.user_1 = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        ps = Permission.objects.filter(codename="has_recap_api_access")
        ps_upload = Permission.objects.filter(
            codename="has_recap_upload_access"
        )
        cls.user_1.user.user_permissions.add(*ps)
        cls.user_1.user.user_permissions.add(*ps_upload)
        cls.court = CourtFactory(id="canb", jurisdiction="FB")

        cls.docket = DocketFactory(
            source=Docket.RECAP,
            court=cls.court,
            docket_number="23-4567",
            pacer_case_id="104490",
        )
        cls.rd = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket,
            ),
            document_number="1",
            is_available=True,
            is_free_on_pacer=True,
            page_count=17,
            pacer_doc_id="17711118263",
            document_type=RECAPDocument.PACER_DOCUMENT,
            ocr_status=4,
        )
        token, _ = Token.objects.get_or_create(user=cls.user_1.user)
        cls.token, _ = Token.objects.get_or_create(user=cls.user_1.user)

    async def _api_v4_request(self, endpoint, params):
        url = reverse(endpoint, kwargs={"version": "v4"})
        api_client = await sync_to_async(make_client)(self.user_1.user.pk)
        return await api_client.get(url, params)

    async def test_omit_nested_field(self) -> None:
        """Confirm that specifying 'omit' for parent or nested fields excludes them from the API response."""
        response = await self._api_v4_request(
            "docketentry-list",
            {"omit": "entry_number,recap_documents__plain_text"},
        )
        results = response.json()["results"]
        self.assertEqual(len(results), 1)

        # Assert top‐level keys exactly match
        self.assertNotIn("entry_number", set(results[0].keys()))

        # Assert nested fields.
        self.assertNotIn(
            "plain_text", set(results[0]["recap_documents"][0].keys())
        )

    async def test_allowed_nested_field(self) -> None:
        """Confirm that specifying 'fields' for parent or nested fields filters the API response to include only those fields."""
        response = await self._api_v4_request(
            "docketentry-list",
            {"fields": "entry_number,recap_documents__plain_text"},
        )
        results = response.json()["results"]
        self.assertEqual(len(results), 1)

        # Assert top‐level keys exactly match
        self.assertEqual(len(results[0].keys()), 2)
        self.assertIn("entry_number", set(results[0].keys()))

        # Assert nested fields.
        self.assertEqual(len(results[0]["recap_documents"][0].keys()), 1)
        self.assertIn(
            "plain_text", set(results[0]["recap_documents"][0].keys())
        )

    async def test_fields_all_gone_nested(self):
        """If no fields are selected, all fields are omitted, including those from the nested serializer."""
        response = await self._api_v4_request(
            "docketentry-list",
            {"fields": ""},
        )
        results = response.json()["results"]
        self.assertEqual(len(results), 1)

        # Assert top‐level keys exactly match
        self.assertEqual(len(results[0].keys()), 0)

    async def test_nested_omit_and_fields_used(self):
        """Omit and fields can be used together at the nested field level."""
        response = await self._api_v4_request(
            "docketentry-list",
            {
                "fields": "id,entry_number,description,recap_documents__plain_text,recap_documents__id",
                "omit": "description,recap_documents__plain_text",
            },
        )

        results = response.json()["results"]
        self.assertEqual(len(results), 1)

        # Assert top‐level keys exactly match
        self.assertEqual(len(results[0].keys()), 3)
        self.assertEqual(
            set(results[0].keys()), {"id", "entry_number", "recap_documents"}
        )

        # Assert nested fields.
        self.assertEqual(len(results[0]["recap_documents"][0].keys()), 1)
        self.assertEqual(set(results[0]["recap_documents"][0].keys()), {"id"})

    def test_deffer_fields_custom_queryset(self):
        """Confirms that the deferring fields logic works correctly with a custom queryset that uses select_related and prefetch_related."""
        request = self.factory.get(
            "/",
            {
                "fields": "id__test,id,entry_number,recap_sequence_number,description,recap_documents__plain_text,recap_documents__id",
            },
            HTTP_AUTHORIZATION=f"Token {self.token.key}",
        )
        response = self.view(request)
        self.assertEqual(response.status_code, 200)

        deferred_fields = response.data["deferred_or_only"]
        self.assertEqual(
            deferred_fields,
            {
                "date_filed",
                "date_created",
                "date_modified",
                "pacer_sequence_number",
                "recap_sequence_number",
                "time_filed",
            },
        )

        prefetches = response.data["prefetches"]
        self.assertEqual(len(prefetches), 3)
        self.assertIn("recap_documents__tags", prefetches)
        self.assertIn("tags", prefetches)

    def test_deffer_omit_fields_custom_queryset(self):
        """Confirms that the deferring fields logic works correctly with a custom queryset that uses select_related and prefetch_related."""
        request = self.factory.get(
            "/",
            {
                "omit": "entry_number,description,recap_documents__plain_text,recap_documents__pacer_doc_id",
            },
            HTTP_AUTHORIZATION=f"Token {self.token.key}",
        )
        response = self.view(request)
        self.assertEqual(response.status_code, 200)

        deferred_fields = response.data["deferred_or_only"]
        self.assertEqual(
            deferred_fields,
            {"entry_number", "description", "recap_sequence_number"},
        )

        prefetches = response.data["prefetches"]
        self.assertEqual(len(prefetches), 3)
        self.assertIn("recap_documents__tags", prefetches)
        self.assertIn("tags", prefetches)

    def test_deffer_fields_custom_queryset_with_only(self):
        """Confirms that the deferring fields logic doesn't modify original only statements in the queryset."""
        request = self.factory.get(
            "/",
            {
                "fields": "id,entry_number,recap_sequence_number,description,recap_documents__plain_text,recap_documents__id",
            },
            HTTP_AUTHORIZATION=f"Token {self.token.key}",
        )
        response = self.view_2(request)
        self.assertEqual(response.status_code, 200)

        only_fields = response.data["deferred_or_only"]
        self.assertEqual(only_fields, {"id", "recap_sequence_number"})

        prefetches = response.data["prefetches"]
        self.assertEqual(len(prefetches), 3)
        self.assertIn("recap_documents__tags", prefetches)
        self.assertIn("tags", prefetches)


class DeclaredPrefetchDocketEntryViewSet(DocketEntryViewSet):
    """Docket entries whose view declares a filtered, ordered Prefetch."""

    queryset = DocketEntry.objects.prefetch_related(
        Prefetch(
            "recap_documents",
            queryset=RECAPDocument.objects.exclude(
                attachment_number=2
            ).order_by("-attachment_number"),
        )
    ).order_by("-id")


class DeferredFieldsDeclaredPrefetchTest(TestCase):
    """DeferredFieldsMixin keeps a view's declared Prefetch querysets."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create an entry with three attachments and a token to read it."""
        cls.view = DeclaredPrefetchDocketEntryViewSet.as_view({"get": "list"})
        cls.token, _ = Token.objects.get_or_create(user=UserFactory())
        entry = DocketEntryFactory(
            docket=DocketFactory(court=CourtFactory(), source=Docket.RECAP)
        )
        cls.attachments = {
            number: RECAPDocumentFactory(
                docket_entry=entry,
                document_number="1",
                attachment_number=number,
                document_type=RECAPDocument.ATTACHMENT,
            )
            for number in (1, 2, 3)
        }

    def test_fields_and_omit_keep_declared_prefetch(self) -> None:
        """Do fields and omit keep the declared filter and order?

        The mixin used to add a second Prefetch of the same relation, which
        Django rejects, so any nested fields or omit param errored.
        """
        expected_ids = [self.attachments[3].pk, self.attachments[1].pk]
        cases = [
            ({}, None),
            ({"fields": "id,recap_documents__id"}, {"id"}),
            ({"omit": "recap_documents__description"}, None),
        ]
        for params, document_keys in cases:
            with self.subTest(params=params):
                request = RequestFactory().get(
                    "/", params, HTTP_AUTHORIZATION=f"Token {self.token.key}"
                )
                with CaptureQueriesContext(connection) as ctx:
                    response = self.view(request)
                self.assertEqual(response.status_code, HTTPStatus.OK)
                documents = response.data["results"][0]["recap_documents"]
                self.assertEqual([d["id"] for d in documents], expected_ids)
                if "omit" in params:
                    self.assertNotIn("description", documents[0])
                if document_keys is None:
                    continue
                self.assertEqual(set(documents[0]), document_keys)
                # The fields param's deferral applies to the declared
                # queryset: unrequested columns aren't read.
                document_sql = [
                    q["sql"]
                    for q in ctx.captured_queries
                    if 'FROM "search_recapdocument"' in q["sql"]
                ]
                self.assertEqual(len(document_sql), 1, document_sql)
                self.assertNotIn('"plain_text"', document_sql[0])


class DeferredFieldsRenamedSourceTest(TestCase):
    """DeferredFieldsMixin handles nested fields named unlike their relation."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a user and rows with originating court info and redirections."""
        cls.user = UserFactory()
        court_info = OriginatingCourtInformation.objects.create(
            docket_number="1-23"
        )
        cls.docket = DocketFactory(
            court=CourtFactory(), originating_court_information=court_info
        )
        cls.cluster = OpinionClusterWithParentsFactory()
        cls.deleted_cluster_id = 999999
        ClusterRedirection.objects.create(
            deleted_cluster_id=cls.deleted_cluster_id,
            cluster=cls.cluster,
            reason=ClusterRedirection.VERSION,
        )

    def test_nested_omit_prefetches_the_source(self) -> None:
        """Does omit on these nested fields work instead of erroring?

        The mixin used to prefetch the field's name, which isn't a relation
        of the model, so these requests returned a 500.
        """
        self.client.force_login(self.user)
        cases = [
            (
                "docket",
                self.docket.pk,
                "original_court_info__date_filed",
                lambda data: data["original_court_info"]["docket_number"],
                "1-23",
            ),
            (
                "opinioncluster",
                self.cluster.pk,
                "cluster_redirections__reason",
                lambda data: [
                    redirection["deleted_cluster_id"]
                    for redirection in data["cluster_redirections"]
                ],
                [self.deleted_cluster_id],
            ),
        ]
        for basename, pk, omit, get_value, expected in cases:
            list_url = reverse(f"{basename}-list", kwargs={"version": "v4"})
            detail_url = reverse(
                f"{basename}-detail", kwargs={"version": "v4", "pk": pk}
            )
            for url, params in (
                (list_url, {"id": pk, "omit": omit}),
                (detail_url, {"omit": omit}),
            ):
                with self.subTest(url=url, omit=omit):
                    r = self.client.get(url, params)
                    self.assertEqual(r.status_code, HTTPStatus.OK)
                    data = r.json()
                    row = data["results"][0] if "results" in data else data
                    self.assertEqual(get_value(row), expected)


class ClusterRedirectionTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.deleted_cluster_id = 999999
        cls.redirect_to_cluster = OpinionClusterWithParentsFactory.create()
        ClusterRedirection.objects.create(
            deleted_cluster_id=cls.deleted_cluster_id,
            cluster=cls.redirect_to_cluster,
            reason=ClusterRedirection.VERSION,
        )
        cls.user = UserProfileWithParentsFactory.create(
            user__username="a-user",
            user__password=make_password("password"),
        )
        cls.sealed_cluster_id = 6666666
        ClusterRedirection.objects.create(
            reason=ClusterRedirection.SEALED,
            deleted_cluster_id=cls.sealed_cluster_id,
            cluster=None,
        )

    async def test_opinion_cluster_redirection(self):
        """Test that a deleted cluster redirects to an existing cluster."""
        url = reverse(
            "opinioncluster-detail",
            kwargs={
                "version": "v4",
                "pk": self.deleted_cluster_id,
                "format": "json",
            },
        )
        api_client = await sync_to_async(make_client)(self.user.user.pk)
        response = await api_client.get(url)
        self.assertEqual(response.status_code, HTTPStatus.MOVED_PERMANENTLY)
        redirect_url = response.headers["Location"]

        # Check that extra kwargs are passed
        self.assertTrue(
            "v4" in redirect_url,
            "'version' extra kwarg not passed in redirection",
        )
        self.assertTrue(
            ".json" in redirect_url,
            "'format' extra kwarg not passed in redirection",
        )

        redirect_response = await api_client.get(redirect_url)
        data = json.loads(redirect_response.content)
        self.assertEqual(data["id"], self.redirect_to_cluster.id)

        # Check that we don't get false redirections for non-existent record
        url = reverse(
            "opinioncluster-detail", kwargs={"version": "v4", "pk": 777777}
        )
        response = await api_client.get(url)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

        # Check that a sealed record returns proper code and message
        message = dict(ClusterRedirection.REDIRECTION_REASON)[
            ClusterRedirection.SEALED
        ]
        url = reverse(
            "opinioncluster-detail",
            kwargs={"version": "v4", "pk": self.sealed_cluster_id},
        )
        response = await api_client.get(url)
        self.assertEqual(response.json()["detail"], message)
        self.assertEqual(response.status_code, HTTPStatus.GONE)

    async def test_non_integer_cluster_id_returns_404(self):
        """Test that a non-integer cluster ID returns 404 instead of raising a ValueError."""
        api_client = await sync_to_async(make_client)(self.user.user.pk)
        for bad_pk in ("undefined", "abc"):
            with self.subTest(pk=bad_pk):
                url = reverse(
                    "opinioncluster-detail",
                    kwargs={"version": "v4", "pk": bad_pk},
                )
                response = await api_client.get(url)
                self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    async def test_cluster_redirections_nested_field(self):
        """Test that cluster_redirections appears as a nested field on the OpinionCluster detail endpoint with correct data."""
        url = reverse(
            "opinioncluster-detail",
            kwargs={"version": "v4", "pk": self.redirect_to_cluster.pk},
        )
        api_client = await sync_to_async(make_client)(self.user.user.pk)
        response = await api_client.get(url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        data = response.json()

        self.assertIn("cluster_redirections", data)
        redirections = data["cluster_redirections"]
        self.assertEqual(len(redirections), 1)

        redirection = redirections[0]
        expected_fields = {"date_created", "deleted_cluster_id", "reason"}
        self.assertEqual(set(redirection.keys()), expected_fields)
        self.assertEqual(
            redirection["deleted_cluster_id"], self.deleted_cluster_id
        )
        self.assertEqual(redirection["reason"], ClusterRedirection.VERSION)


class TestOpinionViewsetXMLRendering(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserProfileWithParentsFactory.create(
            user__username="a-user",
            user__password=make_password("password"),
        )
        cls.op_id = 5555555
        cls.op = OpinionWithParentsFactory.create(
            plain_text="\x0cAn invalid character", id=cls.op_id
        )
        cls.good_xml_op_id = 444444
        cls.good_xml_op = OpinionWithParentsFactory.create(
            plain_text="No invalid characters", id=cls.good_xml_op_id
        )

    async def test_xml_rendering(self):
        """Can we handle invalid characters when XML is requested?"""
        url = reverse(
            "opinion-detail",
            kwargs={"version": "v4", "pk": self.op_id, "format": "xml"},
        )

        try:
            XMLRenderer().render({"plain_text": self.op.plain_text})
            self.fail("XMLRenderer.render should fail")
        except UnserializableContentError:
            pass

        api_client = await sync_to_async(make_client)(self.user.user.pk)
        response = await api_client.get(url)
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Check that we don't call the cleaning function when XML is valid
        url = reverse(
            "opinion-detail",
            kwargs={
                "version": "v4",
                "pk": self.good_xml_op_id,
                "format": "xml",
            },
        )
        with mock.patch("cl.search.api_renderers.clean_xml_data") as patched:
            api_client = await sync_to_async(make_client)(self.user.user.pk)
            response = await api_client.get(url)
            patched.assert_not_called()

        # Check that Redis set is populated
        r = get_redis_interface("CACHE")
        problematic_set = r.smembers(SafeXMLRenderer.redis_set_name)
        # int ids were converted to strings
        self.assertTrue(str(self.op_id) in problematic_set)
        self.assertFalse(str(self.good_xml_op_id) in problematic_set)


class BankruptcyInformationAPITests(TestCase):
    """Tests for the bankruptcy-information endpoint and the bankruptcy_information field on the docket endpoint."""

    @classmethod
    def setUpTestData(cls):
        cls.user_1 = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        ps = Permission.objects.filter(codename="has_recap_api_access")
        ps_upload = Permission.objects.filter(
            codename="has_recap_upload_access"
        )
        cls.user_1.user.user_permissions.add(*ps)
        cls.user_1.user.user_permissions.add(*ps_upload)
        cls.court = CourtFactory(id="canb", jurisdiction="FB")

        # Create a docket with bankruptcy information
        cls.docket = DocketFactory(
            source=Docket.RECAP,
            court=cls.court,
            docket_number="23-4567",
            pacer_case_id="104490",
        )

        # Create bankruptcy information linked to the docket
        cls.bankruptcy_info = BankruptcyInformationFactory(
            docket=cls.docket,
            chapter="7",
            trustee_str="John Doe",
        )

        # Create another docket without bankruptcy information for comparison
        cls.docket_no_bankruptcy = DocketFactory(
            source=Docket.RECAP,
            court=cls.court,
            docket_number="23-9999",
            pacer_case_id="999999",
        )

    async def _api_v4_request(self, endpoint, params=None):
        url = reverse(endpoint, kwargs={"version": "v4"})
        api_client = await sync_to_async(make_client)(self.user_1.user.pk)
        return await api_client.get(url, params or {})

    async def test_bankruptcy_information_field_appears_in_docket_list(
        self,
    ) -> None:
        """Confirm that the bankruptcy_information field appears in the docket-list endpoint response when a docket has bankruptcy info."""
        response = await self._api_v4_request("docket-list")
        results = response.json()["results"]

        # Find the docket with bankruptcy information
        docket_with_bankruptcy = next(
            (d for d in results if d["id"] == self.docket.id), None
        )
        self.assertIsNotNone(docket_with_bankruptcy)
        assert docket_with_bankruptcy is not None  # for the type checker

        # Confirm the bankruptcy_information field is present and is a URL
        self.assertIn("bankruptcy_information", docket_with_bankruptcy)
        self.assertIsNotNone(docket_with_bankruptcy["bankruptcy_information"])
        self.assertIn(
            "/api/rest/v4/bankruptcy-information/",
            docket_with_bankruptcy["bankruptcy_information"],
        )

        # Find the docket without bankruptcy information
        docket_without_bankruptcy = next(
            (d for d in results if d["id"] == self.docket_no_bankruptcy.id),
            None,
        )
        self.assertIsNotNone(docket_without_bankruptcy)
        assert docket_without_bankruptcy is not None  # for the type checker

        # Confirm the bankruptcy_information field is None for dockets without it
        self.assertIn("bankruptcy_information", docket_without_bankruptcy)
        self.assertIsNone(docket_without_bankruptcy["bankruptcy_information"])

    async def test_bankruptcy_information_endpoint_returns_data(self) -> None:
        """Confirm that the bankruptcy-information endpoint returns the expected data."""
        response = await self._api_v4_request("bankruptcyinformation-list")
        self.assertEqual(response.status_code, 200)

        results = response.json()["results"]
        self.assertEqual(len(results), 1)

        bankruptcy_data = results[0]
        self.assertEqual(bankruptcy_data["chapter"], "7")
        self.assertEqual(bankruptcy_data["trustee_str"], "John Doe")
        self.assertIn("docket", bankruptcy_data)
        self.assertIn("/api/rest/v4/dockets/", bankruptcy_data["docket"])

    async def test_bankruptcy_information_detail_endpoint(self) -> None:
        """Confirm that the bankruptcy-information detail endpoint works correctly."""
        url = reverse(
            "bankruptcyinformation-detail",
            kwargs={"version": "v4", "pk": self.bankruptcy_info.id},
        )
        api_client = await sync_to_async(make_client)(self.user_1.user.pk)
        response = await api_client.get(url)

        self.assertEqual(response.status_code, 200)

        bankruptcy_data = response.json()
        self.assertEqual(bankruptcy_data["id"], self.bankruptcy_info.id)
        self.assertEqual(bankruptcy_data["chapter"], "7")
        self.assertEqual(bankruptcy_data["trustee_str"], "John Doe")

    async def test_omit_bankruptcy_information_field_from_docket(
        self,
    ) -> None:
        """Confirm that the bankruptcy_information field can be omitted from the docket-list endpoint using the omit parameter."""
        response = await self._api_v4_request(
            "docket-list", {"omit": "bankruptcy_information"}
        )
        results = response.json()["results"]

        # Find the docket with bankruptcy information
        docket_with_bankruptcy = next(
            (d for d in results if d["id"] == self.docket.id), None
        )
        self.assertIsNotNone(docket_with_bankruptcy)
        assert docket_with_bankruptcy is not None  # for the type checker

        # Confirm the bankruptcy_information field is NOT present
        self.assertNotIn("bankruptcy_information", docket_with_bankruptcy)

    async def test_filter_bankruptcy_information_fields(self) -> None:
        """Confirm that specific fields can be requested from the bankruptcy-information endpoint using the fields parameter."""
        response = await self._api_v4_request(
            "bankruptcyinformation-list", {"fields": "id,chapter"}
        )
        results = response.json()["results"]
        self.assertEqual(len(results), 1)

        bankruptcy_data = results[0]
        # Should only have the requested fields
        self.assertEqual(set(bankruptcy_data.keys()), {"id", "chapter"})
        self.assertEqual(bankruptcy_data["chapter"], "7")

    async def test_docket_list_with_bankruptcy_information_in_fields(
        self,
    ) -> None:
        """Confirm that when requesting specific fields on docket-list, the bankruptcy_information field can be included."""
        response = await self._api_v4_request(
            "docket-list",
            {"fields": "id,docket_number,bankruptcy_information"},
        )
        results = response.json()["results"]

        # Find the docket with bankruptcy information
        docket_with_bankruptcy = next(
            (d for d in results if d["id"] == self.docket.id), None
        )
        self.assertIsNotNone(docket_with_bankruptcy)
        assert docket_with_bankruptcy is not None  # for the type checker

        # Should only have the requested fields
        self.assertEqual(
            set(docket_with_bankruptcy.keys()),
            {"id", "docket_number", "bankruptcy_information"},
        )
        self.assertIsNotNone(docket_with_bankruptcy["bankruptcy_information"])


class UnknownFilterParameterBlockingTests(TestCase):
    """Integration tests for unknown filter parameter blocking."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory()
        cls.court = CourtFactory(id="test")

    def test_unknown_params_return_400(self) -> None:
        """Unknown filter parameters return a 400 response."""
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("court-list", kwargs={"version": "v4"}),
            {"invalid_param": "value"},
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        data = response.json()
        self.assertIn("detail", data)
        self.assertIn("unknown_params", data)
        self.assertIn("invalid_param", data["unknown_params"])

    def test_framework_params_always_accepted(self) -> None:
        """Standard framework parameters (page, order_by, etc.) are never rejected."""
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("court-list", kwargs={"version": "v4"}),
            {
                "page": "1",
                "order_by": "id",
                "format": "json",
                "fields": "id,full_name",
                "omit": "resource_uri",
            },
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_fjc_class_action_in_lookup_returns_400(self) -> None:
        """`class_action__in` on the FJC endpoint is no longer a valid filter (it produced a 500 when combined with a BooleanField in django-filter), so it should be rejected as an unknown param."""
        FjcIntegratedDatabaseFactory(class_action=True)
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("fjcintegrateddatabase-list", kwargs={"version": "v4"}),
            {"class_action__in": "True"},
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        data = response.json()
        self.assertEqual(
            data["detail"], "Unknown filter parameters are not allowed."
        )
        self.assertEqual(data["unknown_params"], ["class_action__in"])


class UnknownFilterParameterUtilsTests(SimpleTestCase):
    """Unit tests for unknown filter parameter utility functions."""

    def test_is_valid_filter_param_direct_filters(self) -> None:
        """Verify that is_valid_filter_param validates direct filters."""
        self.assertTrue(is_valid_filter_param("id", CourtFilter))
        self.assertTrue(is_valid_filter_param("date_modified", CourtFilter))
        self.assertFalse(is_valid_filter_param("invalid", CourtFilter))
        # Test lookup variants with OpinionFilter which has them
        self.assertTrue(is_valid_filter_param("id__gte", OpinionFilter))

    def test_is_valid_filter_param_handles_none(self) -> None:
        """Verify that is_valid_filter_param handles None filterset."""
        self.assertFalse(is_valid_filter_param("id", None))

    def test_is_valid_filter_param_nested_related_filters(self) -> None:
        """Verify that is_valid_filter_param handles nested RelatedFilters."""
        # Valid nested RelatedFilter paths
        self.assertTrue(is_valid_filter_param("cluster", OpinionFilter))
        self.assertTrue(
            is_valid_filter_param("cluster__docket", OpinionFilter)
        )
        self.assertTrue(
            is_valid_filter_param("cluster__docket__court", OpinionFilter)
        )
        self.assertTrue(
            is_valid_filter_param("cluster__docket__court__id", OpinionFilter)
        )

        # Invalid nested paths
        self.assertFalse(
            is_valid_filter_param("cluster__invalid", OpinionFilter)
        )
        self.assertFalse(
            is_valid_filter_param("cluster__docket__invalid", OpinionFilter)
        )

    def test_detect_unknown_filter_params(self) -> None:
        """Verify detection of unknown parameters."""
        query_params = {
            "id": "test",  # valid
            "page": "1",  # framework param
            "invalid": "value",  # unknown
        }

        unknown = detect_unknown_filter_params(query_params, CourtFilter)

        self.assertEqual(unknown, {"invalid"})

    def test_detect_unknown_filter_params_all_valid(self) -> None:
        """Verify no unknowns when all params are valid."""
        query_params = {
            "id": "test",
            "page": "1",
            "order_by": "id",
        }

        unknown = detect_unknown_filter_params(query_params, CourtFilter)

        self.assertEqual(unknown, set())

    def test_is_valid_filter_param_max_depth_prevents_dos(self) -> None:
        """Verify that deeply nested circular filters are rejected.

        This prevents DOS attacks where an attacker creates params like:
        clusters__docket__clusters__docket__... (repeated many times)
        """
        # Build a deeply nested circular filter path that exceeds max depth
        deep_circular_path = "__".join(
            ["clusters", "docket"] * 10
        )  # 20 levels deep

        # Should be rejected due to depth limit, not cause recursion error
        self.assertFalse(
            is_valid_filter_param(deep_circular_path, DocketFilter)
        )


class APIThrottleModelTest(TestCase):
    """Tests for the APIThrottle model."""

    def test_rate_validation_accepts_valid_formats(self) -> None:
        """Test that rate validation accepts valid rate formats."""
        valid_rates = [
            "100/hour",
            "1000/day",
            "60/min",
            "5000/hour",
            "10/second",
        ]

        for rate in valid_rates:
            with self.subTest(rate=rate):
                throttle = APIThrottleFactory.build(rate=rate, blocked=False)
                # Should not raise
                throttle.clean()

    def test_rate_validation_rejects_invalid_formats(self) -> None:
        """Test that rate validation rejects invalid rate formats."""
        invalid_rates = [
            "invalid",
            "100",
            "/hour",
            "abc/hour",
            "100/",
            "100/invalid",
            "100/2h",  # number before unit is invalid
        ]

        for rate in invalid_rates:
            with self.subTest(rate=rate):
                throttle = APIThrottleFactory.build(rate=rate, blocked=False)
                with self.assertRaises(ValidationError) as ctx:
                    throttle.clean()
                self.assertIn("rate", ctx.exception.message_dict)

    def test_blocked_user_does_not_require_rate(self) -> None:
        """Test that blocked users don't need a rate."""
        throttle = APIThrottleFactory.build(blocked=True, rate="")
        # Should not raise
        throttle.clean()

    def test_non_blocked_user_requires_rate(self) -> None:
        """Test that non-blocked users must have a rate."""
        throttle = APIThrottleFactory.build(blocked=False, rate="")
        with self.assertRaises(ValidationError) as ctx:
            throttle.clean()
        self.assertIn("rate", ctx.exception.message_dict)


class APIThrottleConstraintTest(TestCase):
    """Tests for uniqueness rules on APIThrottle."""

    def test_multiple_rates_allowed_for_same_user_and_type(self) -> None:
        """Same user + throttle_type can have multiple distinct-unit rates."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="50/hour",
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="125/day",
        )
        self.assertEqual(
            APIThrottle.objects.filter(
                user=user, throttle_type=ThrottleType.API
            ).count(),
            3,
        )

    def test_duplicate_rate_raises_integrity_error(self) -> None:
        """The same (user, throttle_type, rate) tuple cannot be inserted twice."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
        )
        with self.assertRaises(IntegrityError):
            APIThrottleFactory(
                user=user,
                throttle_type=ThrottleType.API,
                rate="5/min",
            )

    def test_conflicting_time_unit_rejected_by_clean(self) -> None:
        """Two rates sharing a time unit (e.g. 5/min and 10/min) fail full_clean()."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
            source=APIThrottle.Source.MANUAL,
        )
        conflict = APIThrottleFactory.build(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MANUAL,
        )
        with self.assertRaises(ValidationError) as ctx:
            conflict.full_clean()
        self.assertIn("rate", ctx.exception.message_dict)
        self.assertIn("per-minute", ctx.exception.message_dict["rate"][0])

    def test_conflicting_unit_aliases_rejected_by_clean(self) -> None:
        """'min' and 'minute' normalize to the same unit and should conflict."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
            source=APIThrottle.Source.MANUAL,
        )
        conflict = APIThrottleFactory.build(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/minute",
            source=APIThrottle.Source.MANUAL,
        )
        with self.assertRaises(ValidationError):
            conflict.full_clean()

    def test_different_throttle_types_do_not_conflict(self) -> None:
        """Same unit is fine if the throttle_type differs."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
        )
        other = APIThrottleFactory.build(
            user=user,
            throttle_type=ThrottleType.CITATION_LOOKUP,
            rate="10/min",
        )
        # Should not raise.
        other.full_clean()

    def test_different_sources_do_not_conflict(self) -> None:
        """A MANUAL and a MEMBERSHIP rate sharing a time unit are allowed."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
            source=APIThrottle.Source.MANUAL,
        )
        other = APIThrottleFactory.build(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        # Should not raise — different source.
        other.full_clean()


class ThrottleOverrideIntegrationTest(TestCase):
    """Integration tests for throttle overrides using the APIThrottle model."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Start at setUpClass so the patched prefix is active during
        # setUp/tearDown calls to clear_tiered_cache(). A class decorator
        # would only wrap test_* methods, leaving setUp unpatched.
        patcher = mock.patch(
            "cl.lib.decorators.get_tiered_cache_prefix",
            new=lambda: "tiered_throttle_override_integration_test",
        )
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    def setUp(self) -> None:
        clear_tiered_cache()

    def tearDown(self) -> None:
        clear_tiered_cache()

    def test_get_all_throttle_overrides_returns_dict(self) -> None:
        """Test that get_all_throttle_overrides returns a dict of rate lists."""
        throttle = APIThrottleFactory(
            throttle_type=ThrottleType.API,
            blocked=False,
            rate="10000/hour",
        )

        overrides = get_all_throttle_overrides(ThrottleType.API)

        self.assertIn(throttle.user.username, overrides)
        self.assertEqual(overrides[throttle.user.username], ["10000/hour"])

    def test_get_all_throttle_overrides_returns_multiple_rates(self) -> None:
        """Test that multiple rates for one user are all returned."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            blocked=False,
            rate="5/min",
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            blocked=False,
            rate="50/hour",
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            blocked=False,
            rate="125/day",
        )

        overrides = get_all_throttle_overrides(ThrottleType.API)

        self.assertIn(user.username, overrides)
        self.assertEqual(
            sorted(overrides[user.username]),
            sorted(["5/min", "50/hour", "125/day"]),
        )

    def test_get_all_throttle_overrides_includes_zero_rate(self) -> None:
        """Test that a 0/min rate (blocking) is included in the override list."""
        throttle = APIThrottleFactory(
            throttle_type=ThrottleType.API,
            blocked=False,
            rate="0/min",
        )

        overrides = get_all_throttle_overrides(ThrottleType.API)

        self.assertIn(throttle.user.username, overrides)
        self.assertEqual(overrides[throttle.user.username], ["0/min"])

    def test_throttle_overrides_are_cached(self) -> None:
        """Test that throttle overrides are cached."""
        # Create a throttle
        throttle = APIThrottleFactory(
            throttle_type=ThrottleType.API,
            rate="5000/hour",
        )

        # First call
        overrides1 = get_all_throttle_overrides(ThrottleType.API)
        self.assertIn(throttle.user.username, overrides1)

        # Delete the throttle from DB
        throttle.delete()

        # Second call should still return cached result
        overrides2 = get_all_throttle_overrides(ThrottleType.API)
        self.assertIn(throttle.user.username, overrides2)

        # Clear cache and call again
        clear_tiered_cache()
        overrides3 = get_all_throttle_overrides(ThrottleType.API)
        self.assertNotIn(throttle.user.username, overrides3)

    def test_different_throttle_types_have_separate_caches(self) -> None:
        """Test that API and CITATION_LOOKUP have separate cache entries."""
        api_throttle = APIThrottleFactory(
            throttle_type=ThrottleType.API,
            rate="10000/hour",
        )
        citation_throttle = APIThrottleFactory(
            throttle_type=ThrottleType.CITATION_LOOKUP,
            rate="120/min",
        )

        api_overrides = get_all_throttle_overrides(ThrottleType.API)
        citation_overrides = get_all_throttle_overrides(
            ThrottleType.CITATION_LOOKUP
        )

        self.assertIn(api_throttle.user.username, api_overrides)
        self.assertNotIn(citation_throttle.user.username, api_overrides)

        self.assertIn(citation_throttle.user.username, citation_overrides)
        self.assertNotIn(api_throttle.user.username, citation_overrides)

    def test_overrides_drop_membership_when_user_lacks_active_membership(
        self,
    ) -> None:
        """MEMBERSHIP rows are dropped for users with no NeonMembership."""
        throttle = APIThrottleFactory(
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        overrides = get_all_throttle_overrides(ThrottleType.API)
        self.assertNotIn(throttle.user.username, overrides)

    @override_settings(NEON_MEMBERSHIP_GRACE_PERIOD_DAYS=0)
    def test_overrides_drop_membership_when_membership_terminated(
        self,
    ) -> None:
        """MEMBERSHIP throttles are dropped once the term ends, with no grace."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        NeonMembershipFactory(
            user=user,
            termination_date=now() - timedelta(days=1),
        )
        overrides = get_all_throttle_overrides(ThrottleType.API)
        self.assertNotIn(user.username, overrides)

    @override_settings(NEON_MEMBERSHIP_GRACE_PERIOD_DAYS=3)
    def test_overrides_keep_membership_within_grace_period(self) -> None:
        """MEMBERSHIP throttles survive the grace period after the term ends."""
        in_grace = UserFactory()
        past_grace = UserFactory()
        for user, days_ago in ((in_grace, 2), (past_grace, 4)):
            APIThrottleFactory(
                user=user,
                throttle_type=ThrottleType.API,
                rate="10/min",
                source=APIThrottle.Source.MEMBERSHIP,
            )
            NeonMembershipFactory(
                user=user,
                termination_date=now() - timedelta(days=days_ago),
            )

        overrides = get_all_throttle_overrides(ThrottleType.API)

        self.assertIn(in_grace.username, overrides)
        self.assertNotIn(past_grace.username, overrides)

    def test_overrides_drop_membership_when_payment_failed(self) -> None:
        """MEMBERSHIP throttles are dropped when payment_status is FAILED."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        NeonMembershipFactory(
            user=user,
            payment_status=MembershipPaymentStatus.FAILED,
        )
        overrides = get_all_throttle_overrides(ThrottleType.API)
        self.assertNotIn(user.username, overrides)

    def test_overrides_keep_membership_when_payment_pending(self) -> None:
        """MEMBERSHIP throttles are kept while a payment is still pending."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        NeonMembershipFactory(
            user=user,
            payment_status=MembershipPaymentStatus.PENDING,
        )
        overrides = get_all_throttle_overrides(ThrottleType.API)
        self.assertIn(user.username, overrides)

    def test_overrides_keep_membership_when_active(self) -> None:
        """MEMBERSHIP throttles for users with an active membership are returned."""
        user = UserFactory()
        for rate in ("10/min", "75/hour", "300/day"):
            APIThrottleFactory(
                user=user,
                throttle_type=ThrottleType.API,
                rate=rate,
                source=APIThrottle.Source.MEMBERSHIP,
            )
        NeonMembershipFactory(user=user)
        overrides = get_all_throttle_overrides(ThrottleType.API)
        self.assertIn(user.username, overrides)
        self.assertEqual(
            sorted(overrides[user.username]),
            sorted(["10/min", "75/hour", "300/day"]),
        )

    def test_overrides_any_manual_drops_all_membership(self) -> None:
        """A MANUAL override fully replaces the user's MEMBERSHIP set."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="100/day",
            source=APIThrottle.Source.MANUAL,
        )
        for rate in ("10/min", "75/hour"):
            APIThrottleFactory(
                user=user,
                throttle_type=ThrottleType.API,
                rate=rate,
                source=APIThrottle.Source.MEMBERSHIP,
            )
        NeonMembershipFactory(user=user)
        overrides = get_all_throttle_overrides(ThrottleType.API)
        self.assertEqual(overrides[user.username], ["100/day"])


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "multi-rate-throttle-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "multi-rate-throttle-test",
        },
    }
)
@override_switch(DOUBLE_API_THROTTLES_SWITCH, active=False)
class MultiRateThrottleTest(TestCase):
    """Tests for multi-rate enforcement via ExceptionalUserRateThrottle.

    Pins the promo switch off (it defaults on via WAFFLE_SWITCH_DEFAULT) so
    these assert base-rate enforcement; the x2 promo is covered separately by
    PromoDoubleThrottleTest.
    """

    def setUp(self) -> None:
        clear_tiered_cache()
        caches["default"].clear()

    def tearDown(self) -> None:
        clear_tiered_cache()
        caches["default"].clear()

    def test_zero_rate_blocks_first_request(self) -> None:
        """A 0/min rate raises Throttled with a block-specific message."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="0/min",
        )
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        throttle = ExceptionalUserRateThrottle()
        with self.assertRaises(Throttled) as ctx:
            throttle.allow_request(request, view=None)
        # No meaningful retry time for a blocked user, wait is None,
        # so DRF omits the Retry-After header.
        self.assertIsNone(ctx.exception.wait)
        self.assertIn("blocked", str(ctx.exception.detail).lower())
        # The raw "0/min" rate should NOT leak into the user-facing message.
        self.assertNotIn("0/min", str(ctx.exception.detail))

    def test_strictest_rate_wins(self) -> None:
        """With 5/min and 50/hour, the 6th request raises Throttled citing 5/min."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/min",
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="50/hour",
        )
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        for _ in range(5):
            throttle = ExceptionalUserRateThrottle()
            self.assertTrue(throttle.allow_request(request, view=None))

        throttle = ExceptionalUserRateThrottle()
        with self.assertRaises(Throttled) as ctx:
            throttle.allow_request(request, view=None)
        self.assertIn("5/min", str(ctx.exception.detail))

    def test_requests_allowed_when_no_override(self) -> None:
        """Default rates still apply when the user has no override rows."""
        user = UserFactory()
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        throttle = ExceptionalUserRateThrottle()
        self.assertTrue(throttle.allow_request(request, view=None))

    def test_retry_after_set_when_longer_window_has_older_entries(
        self,
    ) -> None:
        """Retry-After is populated when a shorter rate fails with older entries still cached."""
        # Rates 1/min + 5/hour share a single timestamp history (sized to
        # the hour window). After the minute window rolls but the hour
        # window does not, the next 1/min failure must still produce a
        # positive wait(): entries left in history from outside the
        # minute window can otherwise make DRF's wait() return None and
        # drop the Retry-After header.
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="1/min",
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="5/hour",
        )
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        t0 = datetime(2026, 4, 23, 12, 0, 0, tzinfo=UTC)

        with time_machine.travel(t0, tick=False):
            throttle = ExceptionalUserRateThrottle()
            self.assertTrue(throttle.allow_request(request, view=None))

        # Minute window has rolled; still under 5/hour.
        with time_machine.travel(t0 + timedelta(seconds=61), tick=False):
            throttle = ExceptionalUserRateThrottle()
            self.assertTrue(throttle.allow_request(request, view=None))

        # Exceeds 1/min. History holds t0 (hour-window only) + t0+61.
        with time_machine.travel(t0 + timedelta(seconds=62), tick=False):
            throttle = ExceptionalUserRateThrottle()
            with self.assertRaises(Throttled) as ctx:
                throttle.allow_request(request, view=None)
            # Newest in-window entry is t0+61 → 60 - (62 - 61) = 59s.
            # DRF ceils wait to an int inside Throttled.__init__.
            self.assertEqual(ctx.exception.wait, 59)
            self.assertIn("1/min", str(ctx.exception.detail))

    @mock.patch("cl.api.utils.get_all_throttle_overrides")
    def test_retry_after_set_when_rate_tightened_after_history_accumulated(
        self,
        mock_overrides: mock.MagicMock,
    ) -> None:
        """Retry-After is set when a newly added rate's limit is smaller than cached entries in its window."""
        # User starts with an hour-scope rate and burns several requests
        # inside a minute. Then a tighter per-minute rate is added. The
        # next request is throttled by the minute rate while history
        # still holds more entries than num_requests allows; wait()
        # must return the time until enough entries age out of the
        # minute window, not None.
        user = UserFactory()
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        t0 = datetime(2026, 4, 23, 12, 0, 0, tzinfo=UTC)

        # Phase 1: only 10/hour is configured. Burn the budget.
        mock_overrides.return_value = {user.username: ["10/hour"]}
        for i in range(10):
            with time_machine.travel(t0 + timedelta(seconds=i), tick=False):
                throttle = ExceptionalUserRateThrottle()
                self.assertTrue(throttle.allow_request(request, view=None))

        # Phase 2: 5/min is added. All 10 cached entries sit inside the
        # new minute window; wait() must return the time until the
        # 6th-oldest entry (t0+5) ages out at t0+65, i.e. 35s.
        mock_overrides.return_value = {user.username: ["10/hour", "5/min"]}
        with time_machine.travel(t0 + timedelta(seconds=30), tick=False):
            throttle = ExceptionalUserRateThrottle()
            with self.assertRaises(Throttled) as ctx:
                throttle.allow_request(request, view=None)
            self.assertEqual(ctx.exception.wait, 35)
            self.assertIn("5/min", str(ctx.exception.detail))

    def test_manual_zero_min_overrides_active_membership(self) -> None:
        """A MANUAL 0/min row blocks even when MEMBERSHIP rates would allow."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="0/min",
            source=APIThrottle.Source.MANUAL,
        )
        for rate in ("10/min", "75/hour"):
            APIThrottleFactory(
                user=user,
                throttle_type=ThrottleType.API,
                rate=rate,
                source=APIThrottle.Source.MEMBERSHIP,
            )
        NeonMembershipFactory(user=user)

        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        throttle = ExceptionalUserRateThrottle()
        with self.assertRaises(Throttled) as ctx:
            throttle.allow_request(request, view=None)
        self.assertIn("blocked", str(ctx.exception.detail).lower())


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "redis-refuses-writes-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "redis-refuses-writes-test",
        },
    }
)
@override_switch(DOUBLE_API_THROTTLES_SWITCH, active=False)
class RedisRefusesWritesAPITest(TestCase):
    """Does the API keep answering when Redis refuses writes it doesn't need?

    A full Redis refuses every write with OutOfMemoryError (#8254). Throttle
    history is not part of the response, so the request must still succeed.
    """

    def setUp(self) -> None:
        """Start each test with empty caches."""
        clear_tiered_cache()
        caches["default"].clear()

    def tearDown(self) -> None:
        """Empty the caches so nothing leaks into other tests."""
        clear_tiered_cache()
        caches["default"].clear()

    @staticmethod
    def _skipped_writes(mock_logger: MagicMock) -> list[str]:
        """Return the descriptions of the writes the Redis helper skipped."""
        return [call.args[1] for call in mock_logger.warning.call_args_list]

    @mock.patch("cl.lib.redis_utils.logger")
    def test_throttles_allow_requests_redis_refuses_to_record(
        self, mock_logger: MagicMock
    ) -> None:
        """Does every throttle allow a request whose history Redis refuses?"""
        user = UserFactory()
        # The citation throttle reads the citations from the view; no text
        # counts as one citation lookup.
        view = mock.Mock()
        view.validate_request_data.return_value = {}
        throttles: list[
            tuple[type[BaseThrottle], User | AnonymousUser, str]
        ] = [
            (CloudFrontAnonRateThrottle, AnonymousUser(), "anon"),
            (TagRateThrottle, user, "tags"),
            (EventCounterThrottle, user, "events"),
            (ExceptionalUserRateThrottle, user, "user"),
            (CitationCountRateThrottle, user, "user"),
        ]
        for throttle_class, request_user, scope in throttles:
            with self.subTest(throttle=throttle_class.__name__):
                mock_logger.reset_mock()
                request = Request(RequestFactory().get("/"))
                request.user = request_user

                with mock.patch.object(
                    caches["default"],
                    "set",
                    side_effect=OutOfMemoryError("full"),
                ):
                    allowed = throttle_class().allow_request(request, view)

                self.assertTrue(allowed)
                self.assertIn(
                    f"throttle history ({scope})",
                    self._skipped_writes(mock_logger),
                )

    @mock.patch("cl.lib.redis_utils.logger")
    def test_api_answers_when_redis_refuses_throttle_writes(
        self, mock_logger: MagicMock
    ) -> None:
        """Does a v4 endpoint still answer when Redis refuses its throttle writes?"""
        self.client.force_login(UserFactory())

        with mock.patch.object(
            caches["default"], "set", side_effect=OutOfMemoryError("full")
        ):
            r = self.client.get(
                reverse("court-list", kwargs={"version": "v4"})
            )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIn(
            "throttle history (user)", self._skipped_writes(mock_logger)
        )

    @override_settings(WAFFLE_CACHE_PREFIX="redis-refuses-waffle-writes")
    @mock.patch("cl.api.middleware.is_replica_configured", return_value=True)
    @mock.patch("cl.lib.redis_utils.logger")
    def test_api_answers_when_redis_refuses_waffle_writes(
        self, mock_logger: MagicMock, _mock_replica: MagicMock
    ) -> None:
        """Does a v4 endpoint answer when Redis refuses waffle's cache write?

        The replica-reads middleware looks its flag up on every /api/rest/
        GET. When the flag's cache key has expired, waffle reads the database
        and re-caches the flag; a full Redis refused that write and the
        request ended as a 500 (#8254).
        """
        Flag.objects.create(name="replica-reads", everyone=False)
        self.client.force_login(UserFactory())
        full = OutOfMemoryError("full")
        non_essential = {
            "BACKEND": "cl.lib.redis_utils.BestEffortWriteRedisCache",
            "LOCATION": f"redis://{settings.REDIS_HOST}:{settings.REDIS_PORT}",
        }

        with (
            self.settings(
                CACHES={**settings.CACHES, "non_essential": non_essential}
            ),
            # A cold key, so waffle goes to the database and re-caches.
            mock.patch.object(RedisCache, "get", return_value=None),
            mock.patch.object(RedisCache, "add", side_effect=full),
            # Redis is full for every alias, not only the non-essential one.
            mock.patch.object(caches["default"], "add", side_effect=full),
            mock.patch.object(caches["default"], "set", side_effect=full),
        ):
            r = self.client.get(
                reverse("court-list", kwargs={"version": "v4"})
            )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        flag_key = Flag._cache_key("replica-reads")
        self.assertIn(
            f"cache add {flag_key!r}", self._skipped_writes(mock_logger)
        )


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "anon-throttle-ident-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "anon-throttle-ident-test",
        },
    }
)
class AnonThrottleIdentTest(TestCase):
    """Does the anonymous throttle count a client by one stable key?

    Behind CloudFront, X-Forwarded-For and REMOTE_ADDR both vary from request
    to request, so keying on them scattered one client's requests across many
    buckets and the limit stopped holding (#7655).
    """

    def setUp(self) -> None:
        caches["default"].clear()
        self.factory = RequestFactory()
        self.view = APIView()

    def _request(self, **headers) -> Request:
        """Build the DRF request a throttle sees, anonymous until given a user."""
        return Request(self.factory.get("/", **headers))

    def test_the_viewer_address_decides_the_key(self) -> None:
        """One viewer behind two proxy paths gets one key, not two."""
        throttle = CloudFrontAnonRateThrottle()
        first = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:51396",
            HTTP_X_FORWARDED_FOR="10.0.0.1",
            REMOTE_ADDR="10.0.0.1",
        )
        second = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:22222",
            HTTP_X_FORWARDED_FOR="10.0.0.2",
            REMOTE_ADDR="10.0.0.2",
        )

        self.assertEqual(
            throttle.get_cache_key(first, view=self.view),
            throttle.get_cache_key(second, view=self.view),
        )

    def test_two_viewers_are_counted_separately(self) -> None:
        throttle = CloudFrontAnonRateThrottle()
        one = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:51396"
        )
        two = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.107:51396"
        )

        self.assertNotEqual(
            throttle.get_cache_key(one, view=self.view),
            throttle.get_cache_key(two, view=self.view),
        )

    def test_it_falls_back_without_the_header(self) -> None:
        """Local development and tests see no CloudFront header."""
        throttle = CloudFrontAnonRateThrottle()
        request = self._request(REMOTE_ADDR="10.0.0.1")

        self.assertEqual(throttle.get_ident(request), "10.0.0.1")

    def test_an_authenticated_client_is_keyed_by_user(self) -> None:
        """The viewer address decides nothing once there's a user.

        get_ident() is only reached on the anonymous branch, so a signed-in
        user counts by their pk no matter which address CloudFront reports.
        """
        user = UserFactory()
        throttle = ExceptionalUserRateThrottle()
        first = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:51396"
        )
        first.user = user
        second = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="203.0.113.9:22222"
        )
        second.user = user

        key = throttle.get_cache_key(first, view=self.view)
        self.assertEqual(key, throttle.get_cache_key(second, view=self.view))
        self.assertIn(str(user.pk), key)

    def test_two_authenticated_clients_are_counted_separately(self) -> None:
        """Even sharing one address, as an office behind one NAT would."""
        throttle = ExceptionalUserRateThrottle()
        requests = []
        for _ in range(2):
            request = self._request(
                HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:51396"
            )
            request.user = UserFactory()
            requests.append(request)

        self.assertNotEqual(
            throttle.get_cache_key(requests[0], view=self.view),
            throttle.get_cache_key(requests[1], view=self.view),
        )

    def test_the_anon_throttle_skips_authenticated_clients(self) -> None:
        """It returns no key at all for them, as DRF's does."""
        throttle = CloudFrontAnonRateThrottle()
        request = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:51396"
        )
        request.user = UserFactory()

        self.assertIsNone(throttle.get_cache_key(request, view=self.view))

    def test_the_user_scope_keys_anonymous_clients_the_same_way(self) -> None:
        """Anonymous requests are counted in the user scope too.

        DRF's UserRateThrottle falls back to the ident for a request with no
        user, which is why an anonymous client can see the user scope's
        "5/min" message. That key has to be stable for the same reason, and
        for every other UserRateThrottle an anonymous client can reach: the
        event counter and the read-only tag endpoints.
        """
        first = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:51396",
            REMOTE_ADDR="10.0.0.1",
        )
        second = self._request(
            HTTP_CLOUDFRONT_VIEWER_ADDRESS="96.23.39.106:22222",
            REMOTE_ADDR="10.0.0.2",
        )

        for throttle_class in (
            ExceptionalUserRateThrottle,
            EventCounterThrottle,
            TagRateThrottle,
        ):
            with self.subTest(throttle=throttle_class.__name__):
                throttle = throttle_class()
                self.assertEqual(
                    throttle.get_cache_key(first, view=self.view),
                    throttle.get_cache_key(second, view=self.view),
                )


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "fetch-rate-throttle-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "fetch-rate-throttle-test",
        },
    }
)
class FetchRateThrottleTest(TestCase):
    """Tests for FetchRateThrottle, the Fetch API's dedicated throttle.

    See #7503: the Fetch API runs at its own generous default rate,
    independent of the global per-user API throttle.
    """

    def setUp(self) -> None:
        clear_tiered_cache()
        caches["default"].clear()

    def tearDown(self) -> None:
        clear_tiered_cache()
        caches["default"].clear()

    def test_default_rate_applies(self) -> None:
        """The default 'fetch' rate is enforced when a user has no override."""
        user = UserFactory()
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        num_requests, _ = FetchRateThrottle().parse_rate(
            FetchRateThrottle.THROTTLE_RATES["fetch"]
        )
        assert num_requests is not None  # for the type checker
        for _ in range(num_requests):
            throttle = FetchRateThrottle()
            self.assertTrue(throttle.allow_request(request, view=None))

        throttle = FetchRateThrottle()
        with self.assertRaises(Throttled):
            throttle.allow_request(request, view=None)

    def test_default_rate_is_independent_of_global_user_throttle(
        self,
    ) -> None:
        """A tight global API override doesn't affect the fetch scope."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="1/min",
        )
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        for _ in range(5):
            throttle = FetchRateThrottle()
            self.assertTrue(throttle.allow_request(request, view=None))

    def test_manual_override_tightens_default_rate(self) -> None:
        """A MANUAL RECAP_FETCH override replaces the default fetch rate."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.RECAP_FETCH,
            rate="1/min",
        )
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        throttle = FetchRateThrottle()
        self.assertTrue(throttle.allow_request(request, view=None))

        throttle = FetchRateThrottle()
        with self.assertRaises(Throttled) as ctx:
            throttle.allow_request(request, view=None)
        self.assertIn("1/min", str(ctx.exception.detail))

    def test_zero_rate_blocks(self) -> None:
        """A 0/min RECAP_FETCH override blocks the user entirely."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.RECAP_FETCH,
            rate="0/min",
        )
        factory = RequestFactory()
        request = factory.get("/")
        request.user = user

        throttle = FetchRateThrottle()
        with self.assertRaises(Throttled) as ctx:
            throttle.allow_request(request, view=None)
        self.assertIn("blocked", str(ctx.exception.detail).lower())


@override_settings(
    WAFFLE_CACHE_PREFIX="PromoDoubleThrottleTest",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "promo-double-throttle-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "promo-double-throttle-test",
        },
    },
)
@override_switch(DOUBLE_API_THROTTLES_SWITCH, active=True)
class PromoDoubleThrottleTest(TestCase):
    """Membership-promotion x2 API throttle.

    The throttle history cache must be private to this class: DRF keys it by
    user pk in the shared Redis cache, and parallel test workers have separate
    databases whose pk sequences collide.
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Isolate this class's tiered_cache namespace so cached overrides /
        # exclusion sets don't leak across classes. Start in setUpClass so the
        # patched prefix is active during setUp/tearDown clear_tiered_cache().
        patcher = mock.patch(
            "cl.lib.decorators.get_tiered_cache_prefix",
            new=lambda: "tiered_promo_double_throttle_test",
        )
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    def setUp(self) -> None:
        clear_tiered_cache()
        caches["default"].clear()

    def tearDown(self) -> None:
        clear_tiered_cache()
        caches["default"].clear()

    @staticmethod
    def _make_member(level: int, rate: str) -> User:
        """Active member at `level` with a single MEMBERSHIP API rate."""
        user = UserFactory()
        NeonMembershipFactory(user=user, level=level)
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate=rate,
            source=APIThrottle.Source.MEMBERSHIP,
        )
        return user

    @staticmethod
    def _allowed_count(user: User, attempts: int) -> int:
        """Count requests allowed before the throttle first raises Throttled."""
        request = RequestFactory().get("/")
        request.user = user
        allowed = 0
        for _ in range(attempts):
            throttle = ExceptionalUserRateThrottle()
            try:
                throttle.allow_request(request, view=None)
            except Throttled:
                break
            allowed += 1
        return allowed

    def test_paid_member_rate_doubled(self) -> None:
        """A paid member's 2/min is enforced as 4/min during the promo."""
        user = self._make_member(NeonMembershipLevel.TIER_2, "2/min")
        self.assertEqual(self._allowed_count(user, 6), 4)

    def test_lso_member_rate_doubled(self) -> None:
        """LSO members are included; 2/min becomes 4/min during the promo."""
        user = self._make_member(NeonMembershipLevel.LSO_1, "2/min")
        self.assertEqual(self._allowed_count(user, 6), 4)

    def test_edu_member_not_doubled(self) -> None:
        """EDU members are excluded; 2/min stays 2/min."""
        user = self._make_member(NeonMembershipLevel.EDU, "2/min")
        self.assertEqual(self._allowed_count(user, 6), 2)

    @override_switch(DOUBLE_API_THROTTLES_SWITCH, active=False)
    def test_member_base_rate_when_switch_off(self) -> None:
        """With the promo off, a paid member's 2/min is enforced as-is."""
        user = self._make_member(NeonMembershipLevel.TIER_2, "2/min")
        self.assertEqual(self._allowed_count(user, 6), 2)

    def test_non_member_doubled_in_isolated_bucket(self) -> None:
        """A non-member is eligible and counted in the _promo2x bucket."""
        user = UserFactory()
        self.assertTrue(promo_doubling_applies(user))
        request = RequestFactory().get("/")
        request.user = user
        throttle = ExceptionalUserRateThrottle()
        self.assertTrue(throttle.allow_request(request, view=None))
        self.assertTrue((throttle.key or "").endswith("_promo2x"))

    def test_manual_override_not_doubled(self) -> None:
        """Commercial/MANUAL overrides are excluded from the promo."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="2/min",
            source=APIThrottle.Source.MANUAL,
        )
        self.assertFalse(promo_doubling_applies(user))
        self.assertEqual(self._allowed_count(user, 6), 2)

    def test_switch_status_cached(self) -> None:
        """The switch is read once, then served from the cache."""
        with mock.patch(
            "cl.api.utils.switch_is_active", return_value=True
        ) as mocked:
            self.assertTrue(promo_switch_is_active())
            self.assertTrue(promo_switch_is_active())
            mocked.assert_called_once()
        # Switch to a fresh tiered-cache namespace to force a re-read, instead
        # of flushing the entire cache.
        with (
            mock.patch(
                "cl.lib.decorators.get_tiered_cache_prefix",
                return_value="tiered_switch_status_reread",
            ),
            mock.patch(
                "cl.api.utils.switch_is_active", return_value=False
            ) as mocked,
        ):
            self.assertFalse(promo_switch_is_active())
            mocked.assert_called_once()


class MembershipThrottleSyncTest(TestCase):
    """Tests for apply_membership_throttles / clear_membership_throttles."""

    def setUp(self) -> None:
        clear_tiered_cache()

    def tearDown(self) -> None:
        clear_tiered_cache()

    def test_each_tier_writes_correct_rates(self) -> None:
        """Every level in LEVEL_TO_RATES writes MEMBERSHIP rows with matching rates."""
        for level, rates in LEVEL_TO_RATES.items():
            with self.subTest(level=level):
                user = UserFactory()
                self.assertTrue(apply_membership_throttles(user, level))
                got = list(
                    APIThrottle.objects.filter(
                        user=user,
                        throttle_type=ThrottleType.API,
                        source=APIThrottle.Source.MEMBERSHIP,
                    ).values_list("rate", flat=True)
                )
                self.assertEqual(sorted(got), sorted(rates))

    def test_upgrade_replaces_membership_rows(self) -> None:
        """A second apply call replaces the previous tier's MEMBERSHIP rows."""
        user = UserFactory()
        apply_membership_throttles(user, NeonMembershipLevel.TIER_1)
        apply_membership_throttles(user, NeonMembershipLevel.TIER_3)

        rates = sorted(
            APIThrottle.objects.filter(
                user=user,
                throttle_type=ThrottleType.API,
                source=APIThrottle.Source.MEMBERSHIP,
            ).values_list("rate", flat=True)
        )
        self.assertEqual(rates, sorted(TIER_3_RATES))

    def test_apply_writes_membership_alongside_manual(self) -> None:
        """MANUAL rows coexist in the DB with MEMBERSHIP rows from apply()."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="0/min",
            source=APIThrottle.Source.MANUAL,
        )
        apply_membership_throttles(user, NeonMembershipLevel.TIER_1)

        manual = list(
            APIThrottle.objects.filter(
                user=user, source=APIThrottle.Source.MANUAL
            ).values_list("rate", flat=True)
        )
        membership = sorted(
            APIThrottle.objects.filter(
                user=user, source=APIThrottle.Source.MEMBERSHIP
            ).values_list("rate", flat=True)
        )
        self.assertEqual(manual, ["0/min"])
        self.assertEqual(membership, sorted(["10/min", "75/hour", "300/day"]))

    def test_clear_only_removes_membership_rows(self) -> None:
        """clear_membership_throttles deletes MEMBERSHIP rows but not MANUAL."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="0/min",
            source=APIThrottle.Source.MANUAL,
        )
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        clear_membership_throttles(user)

        remaining = list(
            APIThrottle.objects.filter(user=user).values_list("rate", "source")
        )
        self.assertEqual(remaining, [("0/min", APIThrottle.Source.MANUAL)])

    def test_unknown_level_is_no_op(self) -> None:
        """Levels not in LEVEL_TO_RATES (e.g. BASIC) write no rows and return False."""
        user = UserFactory()
        self.assertFalse(
            apply_membership_throttles(user, NeonMembershipLevel.BASIC)
        )
        self.assertFalse(APIThrottle.objects.filter(user=user).exists())

    def test_apply_skips_cache_clear_by_default(self) -> None:
        """apply_* does not invalidate the cache unless clear_cache=True."""
        user = UserFactory()
        with mock.patch("cl.api.utils.clear_tiered_cache") as mock_clear:
            apply_membership_throttles(user, NeonMembershipLevel.TIER_1)
        mock_clear.assert_not_called()

    def test_apply_clears_cache_when_requested(self) -> None:
        """apply_* invalidates the cache when called with clear_cache=True."""
        user = UserFactory()
        with mock.patch("cl.api.utils.clear_tiered_cache") as mock_clear:
            apply_membership_throttles(
                user, NeonMembershipLevel.TIER_1, clear_cache=True
            )
        mock_clear.assert_called_once()

    def test_clear_clears_throttle_cache_when_rows_deleted(self) -> None:
        """clear_* invalidates the cache only when rows actually get deleted."""
        user = UserFactory()
        APIThrottleFactory(
            user=user,
            throttle_type=ThrottleType.API,
            rate="10/min",
            source=APIThrottle.Source.MEMBERSHIP,
        )
        with mock.patch("cl.api.utils.clear_tiered_cache") as mock_clear:
            clear_membership_throttles(user)
        mock_clear.assert_called_once()


@override_settings(WAFFLE_CACHE_PREFIX="TestApiUsageEndpoint")
@override_switch(DOUBLE_API_THROTTLES_SWITCH, active=False)
class TestApiUsageEndpoint(TestCase):
    """Tests for the GET /api/rest/v4/api-usage/ endpoint."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # get_current_throttle_usage -> get_all_throttle_overrides is
        # @tiered_cache; isolate its prefix so state can't leak across classes.
        patcher = mock.patch(
            "cl.lib.decorators.get_tiered_cache_prefix",
            new=lambda: "tiered_api_usage_endpoint",
        )
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls):
        cls.user = UserFactory()

    def setUp(self):
        self.url = reverse("api-usage-list", kwargs={"version": "v4"})
        self.client.force_login(self.user)
        clear_tiered_cache()
        # Throttle history lives in the cache, which isn't rolled back between
        # tests. Without this, requests accumulate across the class and the
        # later tests might get a 429 instead of a payload.
        caches["default"].delete(f"throttle_api_usage_{self.user.pk}")

    def _row(self, data, scope, rate):
        return next(
            r
            for r in data["current_usage"]
            if r["scope"] == scope and r["rate"] == rate
        )

    def test_unauthenticated_request(self):
        """Anonymous users get a 401."""
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)

    def test_authenticated_returns_correct_shape(self):
        """Response contains all expected top-level keys."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        data = response.json()
        self.assertIn("current_usage", data)
        self.assertIn("historical_usage", data)
        self.assertIn("membership", data)

    def test_current_usage_reflects_throttle_cache(self):
        """Seeded throttle cache timestamps appear in current_usage."""
        default_cache = caches["default"]
        current_time = time.time()
        # 10 requests in the last hour (newest-first order)
        timestamps = [current_time - i * 60 for i in range(10)]
        cache_key = f"throttle_user_{self.user.pk}"
        default_cache.set(cache_key, timestamps, timeout=3600)

        data = self.client.get(self.url).json()
        api_usage = next(
            u for u in data["current_usage"] if u["scope"] == "user"
        )
        self.assertGreaterEqual(api_usage["used"], 10)
        self.assertIsNotNone(api_usage["reset_at"])
        self.assertGreater(api_usage["remaining"], 0)

    def test_current_usage_empty_cache(self):
        """No prior requests → used 0, reset_at null (citations scope)."""
        # Clear any existing throttle state
        default_cache = caches["default"]
        default_cache.delete(f"throttle_user_{self.user.pk}")
        default_cache.delete(f"throttle_citations_{self.user.pk}")

        data = self.client.get(self.url).json()
        citation_usage = next(
            u for u in data["current_usage"] if u["scope"] == "citations"
        )
        self.assertEqual(citation_usage["used"], 0)
        self.assertIsNone(citation_usage["reset_at"])

    def test_current_usage_with_custom_override(self):
        """A single APIThrottle override is reflected in the row limit."""
        APIThrottleFactory(
            user=self.user, throttle_type=ThrottleType.API, rate="100/hour"
        )
        clear_tiered_cache()
        data = self.client.get(self.url).json()
        self.assertEqual(self._row(data, "user", "100/hour")["limit"], 100)

    def test_multidimensional_api_override(self):
        """Multiple API rates for one user are each reported."""
        for rate in ("100/hour", "1000/day"):
            APIThrottleFactory(
                user=self.user, throttle_type=ThrottleType.API, rate=rate
            )
        clear_tiered_cache()  # override cache is populated lazily
        data = self.client.get(self.url).json()
        self.assertEqual(self._row(data, "user", "100/hour")["limit"], 100)
        self.assertEqual(self._row(data, "user", "1000/day")["limit"], 1000)

    def test_citations_multidimensional_counts_citations(self):
        """Citations rows sum citation counts, not request counts."""
        for rate in ("30/min", "200/hour"):
            APIThrottleFactory(
                user=self.user,
                throttle_type=ThrottleType.CITATION_LOOKUP,
                rate=rate,
            )
        now = time.time()
        caches["default"].set(
            f"throttle_citations_{self.user.pk}",
            [[5, now - 1], [3, now - 2]],  # [citation_count, timestamp]
            timeout=3600,
        )
        clear_tiered_cache()
        row = self._row(
            self.client.get(self.url).json(), "citations", "30/min"
        )
        self.assertEqual(row["used"], 8)  # 5 + 3 citations, not 2 requests

    def test_api_usage_scope_reported(self):
        """This endpoint's own api_usage scope and limits appear in usage."""
        now = time.time()
        caches["default"].set(
            f"throttle_api_usage_{self.user.pk}",
            [now - i for i in range(3)],
            timeout=3600,
        )
        data = self.client.get(self.url).json()
        # Both configured api_usage rates are reported with their limits.
        self.assertEqual(self._row(data, "api_usage", "10/min")["limit"], 10)
        self.assertEqual(
            self._row(data, "api_usage", "120/hour")["limit"], 120
        )
        # The 3 seeded timestamps (plus this request) count against the window.
        self.assertGreaterEqual(
            self._row(data, "api_usage", "10/min")["used"], 3
        )

    def test_fetch_scope_reflects_dedicated_throttle(self):
        """The Fetch API's own throttle (#7503) is reported like any other scope, keyed off its own cache entry and independent of the "user" scope's usage."""
        default_cache = caches["default"]
        default_cache.delete(f"throttle_fetch_{self.user.pk}")

        data = self.client.get(self.url).json()
        fetch_usage = next(
            u for u in data["current_usage"] if u["scope"] == "fetch"
        )
        self.assertEqual(fetch_usage["rate"], "30/min")
        self.assertEqual(fetch_usage["used"], 0)
        self.assertIsNone(fetch_usage["reset_at"])

    def test_fetch_override_reported_independently_of_user_scope(self):
        """A RECAP_FETCH override changes the "fetch" row's limit without affecting the "user" scope's rows."""
        APIThrottleFactory(
            user=self.user,
            throttle_type=ThrottleType.RECAP_FETCH,
            rate="500/hour",
        )
        # An unrelated "user" scope override, so its row's rate is known
        # rather than whatever DEFAULT_THROTTLE_RATES["user"] resolves to
        # under test settings.
        APIThrottleFactory(
            user=self.user, throttle_type=ThrottleType.API, rate="50/hour"
        )
        now = time.time()
        caches["default"].set(
            f"throttle_fetch_{self.user.pk}",
            [now - i for i in range(5)],
            timeout=3600,
        )
        # Other tests in this class write directly to this cache key and
        # don't clean up after themselves; start from a known-empty state.
        caches["default"].delete(f"throttle_user_{self.user.pk}")
        clear_tiered_cache()
        data = self.client.get(self.url).json()
        self.assertEqual(
            self._row(data, "fetch", "500/hour")["used"],
            5,
        )
        # The unrelated "user" row is untouched by the fetch-only override.
        self.assertEqual(self._row(data, "user", "50/hour")["used"], 0)

    def test_endpoint_not_throttled_when_user_is_throttled(self):
        """The endpoint stays reachable after the user is throttled."""
        APIThrottleFactory(
            user=self.user, throttle_type=ThrottleType.API, rate="1/min"
        )
        now = time.time()
        caches["default"].set(  # already well over the 1/min limit
            f"throttle_user_{self.user.pk}",
            [now - i for i in range(10)],
            timeout=86400,
        )
        clear_tiered_cache()
        for _ in range(3):
            self.assertEqual(
                self.client.get(self.url).status_code, HTTPStatus.OK
            )

    def test_blocked_user_can_still_read_usage(self):
        """A '0/min' user is reported blocked and can still reach the endpoint."""
        APIThrottleFactory(
            user=self.user, throttle_type=ThrottleType.API, rate="0/min"
        )
        clear_tiered_cache()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        row = self._row(response.json(), "user", "0/min")
        self.assertTrue(row["blocked"])
        self.assertEqual(row["remaining"], 0)

    @patch("cl.api.utils.get_redis_interface")
    def test_historical_usage_data_returned(self, mock_get_redis):
        """Historical usage pulls data from Redis via get_user_api_usage."""
        mock_redis = MagicMock()
        mock_pipeline = MagicMock()
        mock_redis.pipeline.return_value = mock_pipeline
        mock_get_redis.return_value = mock_redis

        # get_user_api_usage issues one ZSCORE per (date, version) across the
        # 15-day inclusive window, so the pipeline returns 30 scalars.
        execute_results: list[float | None] = [None] * 30
        execute_results[-2] = 42.0  # today, v3
        execute_results[-1] = 18.0  # today, v4
        mock_pipeline.execute.return_value = execute_results

        response = self.client.get(self.url)
        data = response.json()

        today_iso = date.today().isoformat()
        self.assertEqual(data["historical_usage"].get(today_iso), 60)
        self.assertEqual(data["historical_usage"]["total"], 60)

    @patch("cl.api.utils.get_redis_interface")
    def test_no_historical_usage_data(self, mock_get_redis):
        """User with no API history gets total: 0."""
        mock_redis = MagicMock()
        mock_pipeline = MagicMock()
        mock_redis.pipeline.return_value = mock_pipeline
        mock_get_redis.return_value = mock_redis

        # 15-day window × 2 versions = 30 empty result slots, no user data anywhere.
        mock_pipeline.execute.return_value = [None] * 30

        response = self.client.get(self.url)
        data = response.json()

        self.assertEqual(data["historical_usage"].get("total", 0), 0)

    def test_membership_info_present(self):
        """User with active NeonMembership sees level + is_active."""
        NeonMembership.objects.create(
            user=self.user,
            level=NeonMembershipLevel.TIER_2,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )
        response = self.client.get(self.url)
        data = response.json()

        self.assertIsNotNone(data["membership"])
        self.assertEqual(data["membership"]["level"], "CL Membership - Tier 2")
        self.assertTrue(data["membership"]["is_active"])

    def test_no_membership(self):
        """User without a membership gets null."""
        response = self.client.get(self.url)
        data = response.json()
        self.assertIsNone(data["membership"])

    def test_reset_at_matches_retry_after_after_a_rate_cut(self):
        """reset_at tracks Retry-After when a rate drops mid-window."""
        # Nine requests across the hour, then the limit falls 10/h -> 5/h.
        now = time.time()
        history = [now - 60 * i for i in range(5, 50, 5)]  # newest-first
        caches["default"].set(
            f"throttle_user_{self.user.pk}", history, timeout=3600
        )
        APIThrottleFactory(
            user=self.user, throttle_type=ThrottleType.API, rate="5/hour"
        )
        clear_tiered_cache()

        row = self._row(self.client.get(self.url).json(), "user", "5/hour")

        throttle = ExceptionalUserRateThrottle()
        throttle.history = history
        throttle.now = now
        throttle.num_requests, throttle.duration = throttle.parse_rate(
            "5/hour"
        )

        self.assertEqual(row["used"], 9)
        self.assertEqual(row["remaining"], 0)
        self.assertAlmostEqual(
            datetime.fromisoformat(row["reset_at"]).timestamp(),
            now + throttle.wait(),
            delta=1,
        )


class APIThrottleAdminTest(TestCase):
    """The standalone API throttle admin can't move a throttle to another user."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a manual throttle, another user, and a staff user with only throttle permissions."""
        cls.throttle = APIThrottleFactory(rate="100/hour")
        cls.other_user = UserFactory()
        cls.support_user = UserProfileWithParentsFactory(
            user__is_staff=True
        ).user
        cls.support_user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="api",
                codename__in=["change_apithrottle", "view_apithrottle"],
            )
        )

    def test_user_is_locked_on_existing_throttle(self) -> None:
        """Does editing a manual throttle leave its user alone, even if one is posted?"""
        original_user = self.throttle.user
        self.client.force_login(self.support_user)

        r = self.client.post(
            reverse("admin:api_apithrottle_change", args=[self.throttle.pk]),
            {
                "user": self.other_user.pk,
                "throttle_type": ThrottleType.API,
                "rate": "200/hour",
                "source": APIThrottle.Source.MANUAL,
                "notes": "",
            },
        )

        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.throttle.refresh_from_db()
        self.assertEqual(self.throttle.user, original_user)
        self.assertEqual(self.throttle.rate, "200/hour")
