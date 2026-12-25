"""Shared sitemap base class and cached sitemap views."""

import hashlib
from calendar import timegm
from datetime import datetime
from typing import Protocol

from django.contrib.sitemaps.views import x_robots_tag
from django.contrib.sites.shortcuts import get_current_site
from django.core.paginator import (
    EmptyPage,
    InvalidPage,
    Page,
    Paginator,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.utils.encoding import escape_uri_path, force_bytes
from django.utils.functional import cached_property
from django.utils.http import http_date
from django.utils.module_loading import import_string
lazy from django.contrib.sitemaps import Sitemap
lazy from django.core.cache.backends.base import BaseCache
lazy from django.db.models import QuerySet

from cl.lib.decorators import tiered_cache
from cl.lib.ratelimiter import (
    ratelimiter_all_2_per_m_except_crawlers,
)
from cl.lib.s3_cache import get_s3_cache, make_s3_cache_key

SITEMAP_COUNT_TIMEOUT = 60 * 60 * 24
# How long a section page's URL list stays cached. A full page rarely changes;
# the trailing partial page gains rows, so it is rebuilt daily.
FULL_PAGE_TIMEOUT = 60 * 60 * 24 * 180
PARTIAL_PAGE_TIMEOUT = 60 * 60 * 24


class HasDateModified(Protocol):
    """A model row with a ``date_modified`` column."""

    date_modified: datetime


class DateModifiedSitemap(Sitemap):
    """Sitemap of model rows whose ``lastmod`` is their ``date_modified`` column.

    Subclasses must return a QuerySet from ``items()`` whose model has an
    indexed ``date_modified`` column. ``get_latest_lastmod`` asks the database
    for the newest value through that index instead of using Django's default,
    which instantiates every item in Python. The sitemap index calls
    ``get_latest_lastmod`` for every section on each uncached render, so this
    must stay cheap even for sections with millions of rows.
    """

    def items(self) -> QuerySet:
        """Get the rows in the sitemap. Subclasses must override this."""
        raise NotImplementedError

    def lastmod(self, obj: HasDateModified) -> datetime:
        """Use the row's modification date."""
        return obj.date_modified

    def get_latest_lastmod(self) -> datetime | None:
        """Get the newest modification date among the items, if there are any."""
        return (
            self.items()
            .order_by("-date_modified")
            .values_list("date_modified", flat=True)
            .first()
        )


@tiered_cache(memory_timeout=60 * 10, redis_timeout=SITEMAP_COUNT_TIMEOUT)
def count_sitemap_items(sitemap_path: str) -> int:
    """Count a sitemap's items, cached in memory for ten minutes and in Redis for a day.

    The index and every section page need the count to paginate, and on the
    big sections it is a sequential scan of millions of rows. A day-old count
    only moves the last page boundary, and the index is cached for longer
    than that anyway.

    Args:
        sitemap_path: The dotted path of a Sitemap subclass whose ``items()``
            returns a QuerySet. A string rather than the class, so the cache
            key stays readable.

    Returns:
        The number of items in the sitemap.
    """
    return import_string(sitemap_path)().items().count()


class CachedCountPaginator(Paginator):
    """A paginator given its count up front, so paging never counts rows.

    The count decides only how many pages there are. Each page is sliced by
    ``per_page`` alone, so rows added since the count was taken still appear
    on the last page; only an entirely new page waits for the next count.
    """

    def __init__(
        self, object_list: QuerySet, per_page: int, count: int
    ) -> None:
        """Paginate ``object_list`` by ``per_page``, taking ``count`` as its length."""
        super().__init__(object_list, per_page)
        self._count = count

    @cached_property
    def count(self) -> int:
        """The count supplied at construction."""
        return self._count

    def page(self, number: int | str) -> Page:
        """Get a page sliced by ``per_page`` alone.

        Django clamps the slice to ``count`` so that orphans land on the last
        page. With a cached count that clamp would hide rows added since the
        count was taken, and sitemaps use no orphans, so the clamp is dropped.
        """
        number = self.validate_number(number)
        bottom = (number - 1) * self.per_page
        return Page(
            self.object_list[bottom : bottom + self.per_page], number, self
        )


class CachedCountSitemap(DateModifiedSitemap):
    """A DateModifiedSitemap whose page count comes from the cache.

    Only for sections paginated by offset. Pregenerated sections keep the
    cursor paginator from InfinitePaginatorSitemap and must not extend this.
    """

    @property
    def paginator(self) -> Paginator:
        """Paginate the items with a cached count."""
        path = f"{type(self).__module__}.{type(self).__qualname__}"
        return CachedCountPaginator(
            self.items(), self.limit, count_sitemap_items(path)
        )


def get_sitemap_page_cache() -> BaseCache:
    """Get the cache that holds the URL lists of sitemap pages.

    The S3 cache in production; the database cache in development and tests,
    and whenever the enable-s3-cache switch is off. The section view and the
    pre-generation command must agree on this store and on
    make_sitemap_page_cache_key, or a generated page is never served.
    """
    return get_s3_cache("db_cache")


def make_sitemap_page_cache_key(cache_key: str) -> str:
    """Make the key a sitemap page is stored under in get_sitemap_page_cache().

    Every page is keyed under the longest timeout's prefix, whether it is
    stored for 180 days or for one. The S3 backend keeps the real expiry
    inside the object and honors it on reads, so a partial page still lapses
    after a day; the prefix only bounds how long an expired object lingers.
    Keying all pages alike lets the view find a page with one lookup instead
    of trying every prefix it might have been written under.

    Args:
        cache_key: The page's key as built by make_cache_key here or by the
            generator's make_cache_key; both spell the same page the same way.
    """
    return make_s3_cache_key(cache_key, FULL_PAGE_TIMEOUT)


def get_sitemap_page_number(request: HttpRequest) -> int:
    """Get the page a sitemap request asks for through ``?p``, the first by default.

    Raises:
        Http404: For a page that is not a positive integer, as Django's own
            sitemap view answers a page it cannot parse.
    """
    raw = request.GET.get("p", "1")
    try:
        page = int(raw)
    except ValueError:
        raise Http404(f"No page '{raw}'")
    if page < 1:
        raise Http404(f"No page '{raw}'")
    return page


def make_cache_key(
    request: HttpRequest, section: str, force_page: bool = False
) -> str:
    """Make a Cache key for a URL.

    This is a simplified version of django's get_cache_key method, which
    factors in additional things like the method and the headers that were
    received, but it adds a section parameter to make the key slightly more
    readable.

    Note that only 'p' GET parameter is included in the key.

    Args:
        request: The HttpRequest from the client
        section: The section of the sitemap that is loaded
        force_page: Include page=1 to the cache key by default

    Returns:
        a key that can be used to cache the request
    """
    # url without query string
    base_url: str = request.build_absolute_uri(escape_uri_path(request.path))

    # include only 'p' parameter to the cache key, make it more deterministic
    if page := request.GET.get("p", 1 if force_page else None):
        base_url = f"{base_url}?p={page}"

    url = hashlib.md5(force_bytes(base_url))

    return f"sitemap.{section}.{url.hexdigest()}"


@ratelimiter_all_2_per_m_except_crawlers
@x_robots_tag
def cached_sitemap(
    request: HttpRequest,
    sitemaps: dict[str, Sitemap],
    section: str | None = None,
    template_name: str = "sitemap.xml",
    content_type: str = "application/xml",
) -> HttpResponse:
    """Copy the django sitemap code, but cache URLs.

    See Django documentation for parameter details.
    """
    req_protocol = request.scheme
    req_site = get_current_site(request)

    if section not in sitemaps:
        raise Http404(f"No sitemap available for section: {section!r}")
    sitemap = sitemaps[section]
    page = get_sitemap_page_number(request)

    # handle infinite sitemaps, force p=1 by default
    force_page = bool(getattr(sitemap, "force_page_in_cache", False))

    cache = get_sitemap_page_cache()
    cache_key = make_sitemap_page_cache_key(
        make_cache_key(request, section, force_page)
    )
    urls = cache.get(cache_key)

    # return HttpResponse(f'{request.build_absolute_uri(escape_uri_path(request.path))} {cache_key} {urls}', content_type='text/plain')
    if not urls and not isinstance(urls, list):
        # No cache for this page, otherwise cache exists and it could be the empty list
        try:
            if callable(sitemap):
                sitemap = sitemap()
            urls = sitemap.get_urls(
                page=page, site=req_site, protocol=req_protocol
            )
        except EmptyPage:
            raise Http404(f"Page {page} empty")
        except InvalidPage:
            raise Http404(f"Page '{page}' does not exist")

        if len(urls) == sitemap.limit:
            # Full sitemap. Cache it a long time.
            cache_length = FULL_PAGE_TIMEOUT
        else:
            # Partial sitemap. Short cache.
            cache_length = PARTIAL_PAGE_TIMEOUT
        cache.set(cache_key, urls, cache_length)

    lastmod = None
    all_sites_lastmod = True
    if all_sites_lastmod:
        site_lastmod = getattr(sitemap, "latest_lastmod", None)
        if site_lastmod is not None:
            site_lastmod = (
                site_lastmod.utctimetuple()
                if isinstance(site_lastmod, datetime)
                else site_lastmod.timetuple()
            )
            lastmod = (
                site_lastmod if lastmod is None else max(lastmod, site_lastmod)
            )
        else:
            all_sites_lastmod = False

    response = TemplateResponse(
        request, template_name, {"urlset": urls}, content_type=content_type
    )
    if all_sites_lastmod and lastmod is not None:
        # if lastmod is defined for all sites, set header so as
        # ConditionalGetMiddleware is able to send 304 NOT MODIFIED
        response["Last-Modified"] = http_date(timegm(lastmod))
    return response
