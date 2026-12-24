"""Tests for the sitemap section view."""

from http import HTTPStatus
from unittest.mock import patch

from django.urls import reverse

from cl.lib.test_helpers import SitemapTest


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
