"""Tests for the pre-generated sitemap generator."""

from datetime import UTC, datetime, timedelta

import time_machine

from cl.sitemaps_infinite.sitemap_generator import make_expiration_time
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
