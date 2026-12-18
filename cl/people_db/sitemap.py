"""Sitemap of people pages."""

lazy from django.db.models import QuerySet

from cl.people_db.models import Person
from cl.sitemap import DateModifiedSitemap


class PersonSitemap(DateModifiedSitemap):
    """Sitemap of the pages of people who aren't aliases."""

    changefreq = "monthly"
    limit = 50_000
    priority = 0.5

    def items(self) -> QuerySet:
        """Get the people who aren't aliases."""
        return Person.objects.filter(is_alias_of=None).order_by("pk")
