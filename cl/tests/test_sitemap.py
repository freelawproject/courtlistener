"""Tests for the shared sitemap base class."""

from datetime import UTC, datetime, timedelta

import time_machine
from django.core.paginator import EmptyPage
lazy from django.db.models import QuerySet

from cl.lib.decorators import clear_tiered_cache
from cl.lib.test_helpers import SitemapTest
from cl.people_db.factories import PersonFactory
from cl.people_db.models import Person
from cl.sitemap import (
    CachedCountPaginator,
    CachedCountSitemap,
    DateModifiedSitemap,
)
from cl.tests.cases import TestCase

FROZEN_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


class PersonDateModifiedSitemap(DateModifiedSitemap):
    """A minimal sitemap over every person, to exercise the base class."""

    def items(self) -> QuerySet[Person]:
        """Get every person."""
        return Person.objects.order_by("pk")


@time_machine.travel(FROZEN_NOW, tick=False)
class DateModifiedSitemapTest(TestCase):
    """Does DateModifiedSitemap read lastmod from date_modified without loading rows?"""

    def test_lastmod_is_the_row_date_modified(self) -> None:
        """Does lastmod return the row's date_modified?"""
        person = PersonFactory.create()
        self.assertEqual(
            PersonDateModifiedSitemap().lastmod(person), person.date_modified
        )

    def test_latest_lastmod_is_the_newest_date_modified(self) -> None:
        """Does get_latest_lastmod return the newest date_modified in one query?"""
        older, newer = PersonFactory.create_batch(2)
        # date_modified is auto_now, so set the rows apart with updates that
        # bypass it.
        Person.objects.filter(pk=older.pk).update(
            date_modified=FROZEN_NOW - timedelta(days=2)
        )
        Person.objects.filter(pk=newer.pk).update(
            date_modified=FROZEN_NOW - timedelta(days=1)
        )
        with self.assertNumQueries(1):
            latest = PersonDateModifiedSitemap().get_latest_lastmod()
        self.assertEqual(latest, FROZEN_NOW - timedelta(days=1))

    def test_latest_lastmod_is_none_without_items(self) -> None:
        """Does get_latest_lastmod return None when there are no items?"""
        self.assertIsNone(PersonDateModifiedSitemap().get_latest_lastmod())


class PersonCachedCountSitemap(CachedCountSitemap):
    """A minimal cached-count sitemap over every person, two per page."""

    limit = 2

    def items(self) -> QuerySet[Person]:
        """Get every person."""
        return Person.objects.order_by("pk")


class CachedCountPaginatorTest(TestCase):
    """Does the paginator use the count it is given instead of querying?"""

    def test_pages_come_from_the_given_count(self) -> None:
        """Are num_pages and the page slice derived from the supplied count?"""
        PersonFactory.create_batch(3)
        with self.assertNumQueries(0):
            paginator = CachedCountPaginator(
                Person.objects.order_by("pk"), 2, 3
            )
            self.assertEqual(paginator.count, 3)
            self.assertEqual(paginator.num_pages, 2)
        with self.assertNumQueries(1):
            self.assertEqual(len(paginator.page(2).object_list), 1)

    def test_last_page_is_not_capped_by_the_count(self) -> None:
        """Do rows added since the count was taken still appear on the last page?"""
        PersonFactory.create_batch(3)
        # A count of 0 is what a section cached while it was empty carries.
        paginator = CachedCountPaginator(Person.objects.order_by("pk"), 2, 0)
        self.assertEqual(paginator.num_pages, 1)
        self.assertEqual(len(paginator.page(1).object_list), 2)
        with self.assertRaises(EmptyPage):
            paginator.page(2)


class CachedCountSitemapTest(SitemapTest):
    """Is a section counted once and then paginated from the cache?"""

    def test_count_is_queried_once(self) -> None:
        """Does the first paginator count the rows and the second reuse it?"""
        PersonFactory.create_batch(3)
        sitemap = PersonCachedCountSitemap()
        with self.assertNumQueries(1):
            self.assertEqual(sitemap.paginator.num_pages, 2)
        with self.assertNumQueries(0):
            self.assertEqual(sitemap.paginator.num_pages, 2)

    def test_clearing_the_cache_counts_again(self) -> None:
        """Is the count stale until the cache is cleared, then fresh?"""
        PersonFactory.create()
        sitemap = PersonCachedCountSitemap()
        self.assertEqual(sitemap.paginator.count, 1)
        PersonFactory.create_batch(2)
        self.assertEqual(sitemap.paginator.count, 1)
        clear_tiered_cache()
        self.assertEqual(sitemap.paginator.count, 3)

    def test_new_rows_appear_before_the_count_refreshes(self) -> None:
        """Does a page list rows added after the section's count was cached as 0?"""
        sitemap = PersonCachedCountSitemap()
        self.assertEqual(sitemap.paginator.count, 0)
        PersonFactory.create()
        self.assertEqual(sitemap.paginator.count, 0)
        self.assertEqual(len(sitemap.paginator.page(1).object_list), 1)
