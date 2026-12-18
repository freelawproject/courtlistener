"""Tests for the shared sitemap base class."""

from datetime import UTC, datetime, timedelta

import time_machine
lazy from django.db.models import QuerySet

from cl.people_db.factories import PersonFactory
from cl.people_db.models import Person
from cl.sitemap import DateModifiedSitemap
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
