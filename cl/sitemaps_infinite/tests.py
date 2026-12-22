"""Tests for the pre-generated sitemap generator."""

from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from unittest.mock import patch

import time_machine
from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache
from django.db import DEFAULT_DB_ALIAS
from django.test import RequestFactory, override_settings
from django.urls import reverse

from cl.lib.test_helpers import SitemapTest
from cl.opinion_page.sitemap import DocketSitemap
from cl.search.factories import DocketFactory
from cl.search.models import SEARCH_TYPES, Docket
from cl.sitemap import make_cache_key, make_sitemap_page_cache_key
from cl.sitemaps_infinite.sitemap_generator import (
    generate_urls_chunk,
    make_expiration_time,
    reset_sitemaps_cursor,
)
from cl.tests.cases import SimpleTestCase

FROZEN_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


@time_machine.travel(FROZEN_NOW, tick=False)
class ExpirationTimeTest(SimpleTestCase):
    """Is a page's expiration computed from the clock, whatever the cache backend?"""

    def test_expiration_is_now_plus_the_timeout(self) -> None:
        """Does the expiration land exactly one timeout after now?"""
        self.assertEqual(
            make_expiration_time(60 * 60 * 24), FROZEN_NOW + timedelta(days=1)
        )


@override_settings(DEVELOPMENT=False, TESTING=False)
class SitemapPagesInS3CacheTest(SitemapTest):
    """In production, do pages go to the S3 cache, and does the view read them there?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create one unblocked RECAP docket for the pregenerated section."""
        DocketFactory.create(
            source=Docket.RECAP, blocked=False, date_filed=date.today()
        )

    def setUp(self) -> None:
        """Stand in for production: an s3 cache alias exists and the switch is on."""
        super().setUp()
        self.setUpSiteDomain()
        reset_sitemaps_cursor()
        self.s3 = LocMemCache("sitemap-pages-s3-test", {})
        self.s3.clear()
        for patcher in (
            patch(
                "cl.lib.s3_cache.caches",
                {"s3": self.s3, "db_cache": caches["db_cache"]},
            ),
            patch("cl.lib.s3_cache.switch_is_active", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_generated_page_is_stored_in_s3_and_served(self) -> None:
        """Does the generator write under the 180-day key the view then reads?"""
        generate_urls_chunk()
        url = reverse(
            "sitemaps-pregenerated", kwargs={"section": SEARCH_TYPES.RECAP}
        )

        # Outside tests the infinite sitemap builds https keys, so the request
        # that must match them is secure too.
        request = RequestFactory().get(
            url, {"p": 1}, secure=True, HTTP_HOST="testserver"
        )
        key = make_sitemap_page_cache_key(
            make_cache_key(request, SEARCH_TYPES.RECAP, force_page=True)
        )
        self.assertTrue(key.startswith("180-days:"))
        self.assertEqual(len(self.s3.get(key)), 1)
        self.assertIsNone(
            caches["db_cache"].get(key.removeprefix("180-days:"))
        )

        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, HTTPStatus.OK)


class InfiniteSitemapDatabaseTest(SimpleTestCase):
    """Does an infinite sitemap read its items from the database it is given?"""

    def test_items_come_from_the_default_database_by_default(self) -> None:
        """Is the paginator's queryset bound to the default alias out of the box?"""
        self.assertEqual(
            DocketSitemap().paginator.queryset.db, DEFAULT_DB_ALIAS
        )

    def test_items_come_from_the_chosen_database(self) -> None:
        """Does setting ``database`` bind the paginator's queryset to that alias?"""
        sitemap = DocketSitemap()
        sitemap.database = "replica"
        self.assertEqual(sitemap.paginator.queryset.db, "replica")
