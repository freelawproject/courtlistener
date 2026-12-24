"""Tests for the pre-generated sitemap generator."""

from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from unittest.mock import patch

import time_machine
from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS
from django.test import RequestFactory, override_settings
from django.urls import reverse

from cl.lib.test_helpers import SitemapTest
from cl.opinion_page.sitemap import DocketSitemap
from cl.search.factories import DocketFactory
from cl.search.models import SEARCH_TYPES, Docket
from cl.sitemap import make_cache_key, make_sitemap_page_cache_key
from cl.sitemaps_infinite.base_sitemap import CacheableList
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


class GeneratorDatabaseTest(SitemapTest):
    """Does the generator hand its database alias to every sitemap it builds?"""

    def setUp(self) -> None:
        """Start from a fresh cursor with the test site domain in place."""
        super().setUp()
        self.setUpSiteDomain()
        reset_sitemaps_cursor()

    def test_sitemaps_are_built_on_the_given_database(self) -> None:
        """Is each sitemap's database set before its pages are generated?"""
        seen: list[str] = []

        def record(sitemap: DocketSitemap, *args, **kwargs) -> CacheableList:
            """Note which database the sitemap would read from, and yield no rows."""
            seen.append(sitemap.database)
            return CacheableList()

        with patch.object(
            DocketSitemap,
            "get_urls_by_cursor",
            autospec=True,
            side_effect=record,
        ):
            generate_urls_chunk(database="scanning-replica")
        self.assertEqual(seen, ["scanning-replica"])


class GenerateSitemapsCommandTest(SimpleTestCase):
    """Does the command read from the database the caller asked for?"""

    GENERATOR = "cl.sitemaps_infinite.management.commands.generate_sitemaps.generate_urls_chunk"

    def test_reads_from_the_default_database_by_default(self) -> None:
        """Does a plain run generate on the default alias?"""
        with patch(self.GENERATOR) as generate:
            call_command("generate_sitemaps")
        generate.assert_called_once_with(False, database=DEFAULT_DB_ALIAS)

    def test_use_replica_reads_from_the_scanning_replica(self) -> None:
        """Does --use-replica generate on the scanning replica when it exists?"""
        # The alias is spelled out rather than imported, so this fails if the
        # command is ever pointed at another replica.
        with (
            patch.dict(
                settings.DATABASES,
                {"scanning-replica": settings.DATABASES["default"]},
            ),
            patch(self.GENERATOR) as generate,
        ):
            call_command("generate_sitemaps", use_replica=True)
        generate.assert_called_once_with(False, database="scanning-replica")

    def test_use_replica_needs_the_replica_database(self) -> None:
        """Is --use-replica refused where the scanning replica is not set up?"""
        with patch.dict(settings.DATABASES):
            settings.DATABASES.pop("scanning-replica", None)
            with self.assertRaises(CommandError):
                call_command("generate_sitemaps", use_replica=True)


class GeneratorEmptyPageTest(SitemapTest):
    """Does the generator stop at a page that comes back empty, rather than retry it forever?"""

    def setUp(self) -> None:
        """Start from a fresh cursor with the test site domain in place."""
        super().setUp()
        self.setUpSiteDomain()
        reset_sitemaps_cursor()

    def test_an_empty_page_after_the_first_ends_the_section(self) -> None:
        """Is a section whose second page comes back empty recorded as one page long?"""
        url = {
            "location": "https://testserver/docket/1/a/",
            "lastmod": None,
            "changefreq": "weekly",
            "priority": "0.5",
            "alternates": [],
        }
        # Page one has a row and a next page; page two has nothing after the
        # cursor, as when the rows behind it left the section's filter.
        pages = iter([([url], True), ([], False)])

        def next_page(
            sitemap: DocketSitemap, *args, **kwargs
        ) -> CacheableList:
            """Serve the scripted pages, setting the paginator state as the real method does."""
            urls, has_next = next(pages)
            sitemap._has_next = has_next
            sitemap._cursor = "after-page-1" if has_next else None
            return CacheableList(urls)

        with patch.object(
            DocketSitemap,
            "get_urls_by_cursor",
            autospec=True,
            side_effect=next_page,
        ) as get_urls:
            generate_urls_chunk()

        self.assertEqual(get_urls.call_count, 2)
        self.assertEqual(DocketSitemap().paginator.num_pages, 1)
