"""Tests for the sitemap index view."""

import re
from datetime import UTC, datetime
from typing import cast
lazy from collections.abc import Sized

import time_machine
from django.core.cache import caches
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from lxml import etree

from cl.audio.factories import AudioWithParentsFactory
from cl.lib.test_helpers import SitemapTest
from cl.people_db.factories import PersonFactory
from cl.search.factories import DocketFactory, OpinionClusterWithParentsFactory
from cl.search.models import PRECEDENTIAL_STATUS, Docket
from cl.sitemap import DateModifiedSitemap
from cl.urls import sitemaps

FROZEN_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
SITEMAP_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
# The tables behind the sections that read their lastmod from the database.
ITEM_TABLES = (
    "search_opinioncluster",
    "audio_audio",
    "people_db_person",
    "search_docket",
)


@time_machine.travel(FROZEN_NOW, tick=False)
class SitemapIndexTest(SitemapTest):
    """Does the index list every section with a lastmod, without loading items?"""

    @classmethod
    def setUpTestData(cls) -> None:
        # One row for every section that reads its lastmod from the database.
        # The blocked and filed dates are "today" on the frozen clock, which
        # the sections' rolling windows then measure from.
        today = FROZEN_NOW.date()
        AudioWithParentsFactory.create(blocked=False)
        AudioWithParentsFactory.create(blocked=True, date_blocked=today)
        OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=1,
            date_filed=today,
        )
        OpinionClusterWithParentsFactory.create(
            blocked=True, date_blocked=today
        )
        DocketFactory.create(
            source=Docket.RECAP, blocked=True, date_blocked=today
        )
        PersonFactory.create()

    def test_index_has_a_lastmod_per_database_section(self) -> None:
        """Does every database-backed section appear once, with a lastmod?"""
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("sitemap_index"))
        self.assertEqual(response.status_code, 200)

        tree = etree.fromstring(response.content)
        locations = cast(
            "list[str]",
            tree.xpath("//s:sitemap/s:loc/text()", namespaces=SITEMAP_NS),
        )
        sections = set()
        for location in locations:
            match = re.search(r"/sitemap-(.+)\.xml", location)
            if match is None:
                self.fail(f"Unexpected index entry: {location}")
            sections.add(match.group(1))
        self.assertEqual(sections, set(sitemaps))

        lastmods = cast(
            "Sized", tree.xpath("//s:sitemap/s:lastmod", namespaces=SITEMAP_NS)
        )
        database_sections = [
            section
            for section, sitemap in sitemaps.items()
            if issubclass(sitemap, DateModifiedSitemap)
        ]
        self.assertEqual(len(lastmods), len(database_sections))

        # The index may count rows and take the newest one, but it must never
        # load them: that is what used to put millions of rows in memory.
        for query in queries.captured_queries:
            sql = query["sql"]
            if not any(table in sql for table in ITEM_TABLES):
                continue
            with self.subTest(sql=sql[:120]):
                self.assertTrue(
                    "COUNT(" in sql or "LIMIT 1" in sql,
                    msg="The sitemap index loaded item rows.",
                )

    def test_a_warm_index_paginates_without_counting(self) -> None:
        """Does a second render take every section's page count from the cache?"""
        warm_up = self.client.get(reverse("sitemap_index"))
        self.assertEqual(warm_up.status_code, 200)
        # Drop the cached page, so the view renders again instead of
        # replaying the first response.
        caches["db_cache"].clear()

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("sitemap_index"))
        self.assertEqual(response.status_code, 200)

        counts = [
            query["sql"]
            for query in queries.captured_queries
            if "COUNT(" in query["sql"]
            and any(table in query["sql"] for table in ITEM_TABLES)
        ]
        self.assertEqual(
            counts, [], msg="The sitemap index counted a section again."
        )
