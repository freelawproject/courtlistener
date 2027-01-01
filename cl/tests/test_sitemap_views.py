"""Tests for the sitemap section view."""

from http import HTTPStatus
from unittest.mock import patch

from django.urls import reverse

from cl.lib.test_helpers import SitemapTest
from cl.simple_pages.sitemap import SimpleSitemap
from cl.sitemap import get_sitemap_page_cache, make_sitemap_page_cache_key


class SitemapCrawlerBypassTest(SitemapTest):
    """Do verified crawlers get sitemap files past the rate limit?"""

    # The limiters have no rate under the test runner, but the decorator still
    # consults this function, so patching it stands in for a tripped limit.
    RATELIMITER = "django_ratelimit.decorators.is_ratelimited"
    # The allowlist needs CloudFront's viewer header and two DNS lookups, so
    # its verdict is patched rather than staged.
    BYPASS = "cl.lib.ratelimiter.should_bypass_ratelimit"

    def setUp(self) -> None:
        """Point the tests at the simple section, which needs no fixtures."""
        super().setUp()
        self.sitemap_url = reverse("sitemaps", kwargs={"section": "simple"})

    def test_a_verified_crawler_over_the_limit_is_served(self) -> None:
        """Is a limited request served when the viewer is a verified crawler?"""
        with (
            patch(self.RATELIMITER, return_value=True),
            patch(self.BYPASS, return_value=True),
        ):
            response = self.client.get(self.sitemap_url)
        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_anyone_else_over_the_limit_gets_a_429(self) -> None:
        """Does a limited request from an unverified viewer still get the 429?"""
        with (
            patch(self.RATELIMITER, return_value=True),
            patch(self.BYPASS, return_value=False),
        ):
            response = self.client.get(self.sitemap_url)
        self.assertEqual(response.status_code, HTTPStatus.TOO_MANY_REQUESTS)


class SitemapPageNumberTest(SitemapTest):
    """Is the requested page parsed once, and refused when it is not a page?"""

    def setUp(self) -> None:
        """Point the tests at the simple section, which needs no fixtures."""
        super().setUp()
        self.sitemap_url = reverse("sitemaps", kwargs={"section": "simple"})

    def test_the_first_page_is_the_default(self) -> None:
        """Does a request without ``?p`` get the first page?"""
        response = self.client.get(self.sitemap_url)
        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_a_page_that_is_not_a_number_is_refused(self) -> None:
        """Is ``?p=abc`` a 404 rather than a server error?"""
        response = self.client.get(self.sitemap_url, {"p": "abc"})
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    def test_a_page_below_one_is_refused(self) -> None:
        """Is ``?p=0`` a 404, since pages are numbered from one?"""
        response = self.client.get(self.sitemap_url, {"p": 0})
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)


class SitemapPageCacheKeyTest(SitemapTest):
    """Is a cached page found by its section and number, however it was asked for?"""

    def setUp(self) -> None:
        """Point the tests at the simple section, which needs no fixtures."""
        super().setUp()
        self.sitemap_url = reverse("sitemaps", kwargs={"section": "simple"})

    def test_the_first_page_is_one_entry_however_it_is_asked_for(self) -> None:
        """Does ``?p=1`` read the page that a request without ``?p`` cached?"""
        response = self.client.get(self.sitemap_url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        cached = get_sitemap_page_cache().get(
            make_sitemap_page_cache_key("simple", 1)
        )
        self.assertIsInstance(cached, list)

        # Served from the cache: rendering again would call get_urls.
        with patch.object(
            SimpleSitemap, "get_urls", side_effect=AssertionError("rendered")
        ):
            response = self.client.get(self.sitemap_url, {"p": 1})
        self.assertEqual(response.status_code, HTTPStatus.OK)
