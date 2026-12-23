"""Tests for cl.lib.ratelimiter, which has to work on async views too.

The views and the URLconf below are the fixtures: the bug these guard against
(#2930) only shows up when a request goes through Django's real handler, which
is what decides whether a view is awaited or run in a thread. Calling a
decorated view directly would pass either way.
"""

import asyncio
import socket
from collections.abc import Coroutine
from http import HTTPStatus
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import path
from django_ratelimit.exceptions import Ratelimited
from redis import ConnectionError
from redis.exceptions import (
    OutOfMemoryError,  # pyrefly:ignore[missing-module-attribute] Missing from the types-redis stubs, but redis-py has it
)
lazy from django.core.handlers.wsgi import WSGIRequest

from cl.lib import ratelimiter
from cl.lib.ratelimiter import (
    RatelimitDecorator,
    get_ip_for_ratelimiter,
    get_ratelimit_ident,
    get_viewer_ip,
    host_is_approved,
    is_verified_crawler,
    make_ratelimiter,
    ratelimit_deny_list,
    should_bypass_ratelimit,
)
from cl.tests.cases import SimpleTestCase
lazy from cl.lib.types import DjangoViewType

one_per_hour: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter, rate="1/h"
)
two_per_hour: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter, rate="2/h"
)
five_per_hour: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter, rate="5/h"
)


@two_per_hour
def sync_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok")


@two_per_hour
async def async_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok")


@five_per_hour
async def racing_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok")


def throttled(request: HttpRequest, exception: Exception) -> HttpResponse:
    """Stand in for the real 429 page, which needs the full middleware stack.

    These tests are about who counts the request and whether the response is a
    response at all, not about what the page says.
    """
    return HttpResponse("throttled", status=HTTPStatus.TOO_MANY_REQUESTS)


urlpatterns = [
    path("sync/", sync_view),
    path("async/", async_view),
    path("racing/", racing_view),
]

VIEWER = {"CloudFront-Viewer-Address": "192.0.2.1:51396"}
IPV6_VIEWER = {"CloudFront-Viewer-Address": "2001:4860:4801:10::1:51396"}


@override_settings(
    ROOT_URLCONF="cl.lib.test_ratelimiter",
    MIDDLEWARE=["django_ratelimit.middleware.RatelimitMiddleware"],
    RATELIMIT_VIEW="cl.lib.test_ratelimiter.throttled",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            # Unique LOCATION so this cache is its own LocMemCache instance,
            # and process-local so a sibling --parallel worker clearing redis
            # can't reset our counters mid-test.
            "LOCATION": "ratelimiter-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "ratelimiter-test",
        },
    },
)
class RateLimiterTest(SimpleTestCase):
    """Do the rate limiters throttle sync and async views alike?"""

    def setUp(self) -> None:
        super().setUp()
        cache.clear()

    def test_a_sync_view_gets_throttled(self) -> None:
        for _ in range(2):
            r = self.client.get("/sync/", headers=VIEWER)
            self.assertEqual(r.status_code, HTTPStatus.OK)

        r = self.client.get("/sync/", headers=VIEWER)
        self.assertEqual(r.status_code, HTTPStatus.TOO_MANY_REQUESTS)

    async def test_an_async_view_gets_throttled(self) -> None:
        """Does an async view get a 429 rather than a 500?

        A sync decorator around an async view hands Django a coroutine nobody
        awaits, and the request dies with "didn't return an HttpResponse
        object" on the *first* request, before any limit is reached. See #2930.
        """
        for _ in range(2):
            r = await self.async_client.get("/async/", headers=VIEWER)
            self.assertEqual(r.status_code, HTTPStatus.OK)

        r = await self.async_client.get("/async/", headers=VIEWER)
        self.assertEqual(r.status_code, HTTPStatus.TOO_MANY_REQUESTS)

    async def test_simultaneous_async_requests_are_all_counted(self) -> None:
        """Does the limit hold when the requests arrive at once?

        Counting goes through the sync cache API on purpose: Django's async
        cache API increments with a read-modify-write, so racing requests
        overwrite each other's counts and sail past the limit.
        """
        responses = await asyncio.gather(
            *[
                self.async_client.get("/racing/", headers=VIEWER)
                for _ in range(20)
            ]
        )

        allowed = [r for r in responses if r.status_code == HTTPStatus.OK]
        self.assertEqual(len(allowed), 5)


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "allowlist-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "allowlist-test",
        },
    },
)
class AllowlistTest(SimpleTestCase):
    """Does the crawler allowlist answer, and remember, correctly?"""

    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.request: WSGIRequest = RequestFactory().get("/", headers=VIEWER)

    def test_a_yes_is_looked_up_once(self) -> None:
        with mock.patch.object(
            ratelimiter, "is_verified_crawler", return_value=True
        ) as verify:
            self.assertTrue(should_bypass_ratelimit(self.request))
            self.assertTrue(should_bypass_ratelimit(self.request))

        self.assertEqual(verify.call_count, 1)

    def test_a_no_is_looked_up_once_too(self) -> None:
        """Is a rejection cached?

        Without this, an address that keeps hitting its limit pays for a pair
        of blocking DNS lookups on every single request.
        """
        with mock.patch.object(
            ratelimiter, "is_verified_crawler", return_value=False
        ) as verify:
            self.assertFalse(should_bypass_ratelimit(self.request))
            self.assertFalse(should_bypass_ratelimit(self.request))

        self.assertEqual(verify.call_count, 1)

    def test_an_entry_from_the_old_format_still_counts_as_a_yes(self) -> None:
        """Entries written before this stored the IP string, not a bool."""
        cache.set("rl:allowlist:192.0.2.1", "192.0.2.1", 60)

        with mock.patch.object(ratelimiter, "is_verified_crawler") as verify:
            self.assertTrue(should_bypass_ratelimit(self.request))

        verify.assert_not_called()

    def test_ipv6_is_verified_by_its_exact_address(self) -> None:
        """A /64 has no PTR record, so it must not be what gets looked up."""
        request = RequestFactory().get("/", headers=IPV6_VIEWER)
        with mock.patch.object(
            ratelimiter, "is_verified_crawler", return_value=True
        ) as verify:
            self.assertTrue(should_bypass_ratelimit(request))

        verify.assert_called_once_with("2001:4860:4801:10::1")

    def test_a_request_without_the_header_is_not_looked_up(self) -> None:
        """getfqdn("") answers for this host, so there is nothing to ask."""
        with mock.patch.object(ratelimiter, "is_verified_crawler") as verify:
            self.assertFalse(
                should_bypass_ratelimit(RequestFactory().get("/"))
            )

        verify.assert_not_called()

    def test_a_dead_cache_fails_open(self) -> None:
        """A Redis outage lets the request through rather than 500ing."""
        dead_cache = mock.Mock()
        dead_cache.get.side_effect = ConnectionError
        with (
            mock.patch.object(
                ratelimiter, "get_ratelimit_cache", return_value=dead_cache
            ),
            mock.patch.object(ratelimiter, "is_verified_crawler") as verify,
        ):
            self.assertTrue(should_bypass_ratelimit(self.request))

        verify.assert_not_called()

    @mock.patch("cl.lib.redis_utils.logger")
    def test_a_full_redis_still_answers(
        self, mock_logger: mock.MagicMock
    ) -> None:
        """Does a full Redis refusing to remember the answer still get one?

        Reads still work when Redis is full (#8254); only the write is
        refused.
        """
        full_cache = mock.Mock()
        full_cache.get.return_value = None
        full_cache.set.side_effect = OutOfMemoryError("full")
        with (
            mock.patch.object(
                ratelimiter, "get_ratelimit_cache", return_value=full_cache
            ),
            mock.patch.object(
                ratelimiter, "is_verified_crawler", return_value=False
            ),
        ):
            self.assertFalse(should_bypass_ratelimit(self.request))

        full_cache.set.assert_called_once()
        mock_logger.warning.assert_called_once()


class CrawlerVerificationTest(SimpleTestCase):
    """Does the reverse-then-forward DNS check accept only real crawlers?"""

    def test_only_approved_domains_and_their_subdomains_match(self) -> None:
        """A look-alike domain must not pass for an approved one.

        The forward lookup only proves the requester controls the zone the
        PTR record names, so whoever registers "notgooglebot.com" controls
        that zone and would sail through a plain suffix match.
        """
        cases = {
            "crawl-66-249-66-1.googlebot.com": True,
            "googlebot.com": True,
            "rate-limited-proxy-66-249-90-77.google.com": True,
            "msnbot-157-55-39-1.search.msn.com": True,
            "CRAWL-1.GOOGLEBOT.COM.": True,
            "notgooglebot.com": False,
            "crawl.notgooglebot.com": False,
            "evilgoogle.com": False,
            "googlebot.com.evil.example": False,
            "notlocalhost": False,
        }
        for host, expected in cases.items():
            with self.subTest(host=host):
                self.assertEqual(host_is_approved(host), expected)

    def test_a_failed_forward_lookup_is_not_approved(self) -> None:
        """Is a DNS error on the forward lookup a "no" rather than a crash?

        socket.getaddrinfo raises gaierror on NXDOMAIN, SERVFAIL or a
        timeout, and UnicodeError for a label over 63 characters, which
        whoever controls the PTR record can hand us.
        """
        for error in (socket.gaierror, UnicodeError):
            with (
                self.subTest(error=error.__name__),
                mock.patch.object(
                    ratelimiter.socket,
                    "getfqdn",
                    return_value="crawl-66-249-66-1.googlebot.com",
                ),
                mock.patch.object(
                    ratelimiter.socket, "getaddrinfo", side_effect=error
                ),
            ):
                self.assertFalse(is_verified_crawler("66.249.66.1"))

    def test_an_ipv6_crawler_is_confirmed_by_its_aaaa_record(self) -> None:
        """Does the forward lookup see IPv6 addresses, however written?

        gethostbyname only returns A records, so it could never confirm an
        IPv6 crawler.
        """
        answers = [
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                6,
                "",
                ("2001:4860:4801:0010:0000:0000:0000:0001", 0, 0, 0),
            ),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("66.249.66.1", 0)),
        ]
        cases = {
            "2001:4860:4801:10::1": True,
            "66.249.66.1": True,
            "2001:4860:4801:10::2": False,
        }
        for address, expected in cases.items():
            with (
                self.subTest(address=address),
                mock.patch.object(
                    ratelimiter.socket,
                    "getfqdn",
                    return_value="crawl-66-249-66-1.googlebot.com",
                ),
                mock.patch.object(
                    ratelimiter.socket, "getaddrinfo", return_value=answers
                ),
            ):
                self.assertEqual(is_verified_crawler(address), expected)


class ViewerAddressTest(SimpleTestCase):
    """Is CloudFront's header read into the right address and bucket?"""

    def test_ipv6_is_exact_for_verification_but_a_64_for_counting(
        self,
    ) -> None:
        cases = {
            "192.0.2.1:51396": ("192.0.2.1", "192.0.2.1"),
            "2001:db8:1:2:3:4:5:6:51396": (
                "2001:db8:1:2:3:4:5:6",
                "2001:db8:1:2::",
            ),
            "[2001:db8:1:2::6]:51396": ("2001:db8:1:2::6", "2001:db8:1:2::"),
            "::ffff:192.0.2.1:51396": ("192.0.2.1", "192.0.2.1"),
        }
        for header, (exact, bucket) in cases.items():
            with self.subTest(header=header):
                request = RequestFactory().get(
                    "/", headers={"CloudFront-Viewer-Address": header}
                )
                self.assertEqual(get_viewer_ip(request), exact)
                self.assertEqual(get_ratelimit_ident(request), bucket)

    def test_a_missing_or_garbled_header_has_no_address(self) -> None:
        for headers in ({}, {"CloudFront-Viewer-Address": "nonsense:1"}):
            with self.subTest(headers=headers):
                request = RequestFactory().get("/", headers=headers)
                self.assertEqual(get_viewer_ip(request), "")
                self.assertEqual(get_ratelimit_ident(request), "")


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "deny-list-test",
        },
        "non_essential": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "deny-list-test",
        },
    },
)
class DenyListTest(SimpleTestCase):
    """What happens to a request that has already hit the crawler cap?"""

    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.request: WSGIRequest = RequestFactory().get("/", headers=VIEWER)
        # Stands in for the allowlist's cache during a Redis outage.
        self.dead_cache: mock.Mock = mock.Mock()
        self.dead_cache.get.side_effect = ConnectionError

    @staticmethod
    def _decorate[
        **P,
        Request: HttpRequest,
        Response: HttpResponse | Coroutine[Any, Any, HttpResponse],
    ](
        view: DjangoViewType[P, Request, Response],
    ) -> DjangoViewType[P, Request, Response]:
        """Wrap a view in a deny list whose limiter really counts.

        ratelimiter_all_1000_per_h no-ops under test, which would leave nothing
        for the allowlist to be asked about.
        """
        with mock.patch.object(
            ratelimiter, "ratelimiter_all_1000_per_h", one_per_hour
        ):
            return ratelimit_deny_list(view)

    def test_a_stranger_over_the_cap_is_refused(self) -> None:
        wrapped = self._decorate(lambda request: HttpResponse("ok"))

        self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)
        with (
            mock.patch.object(
                ratelimiter, "is_verified_crawler", return_value=False
            ),
            self.assertRaises(Ratelimited),
        ):
            wrapped(self.request)

    async def test_an_async_stranger_over_the_cap_is_refused(self) -> None:
        """Does the async wrapper re-raise from inside its except clause?"""

        async def view(request: HttpRequest) -> HttpResponse:
            return HttpResponse("ok")

        wrapped = self._decorate(view)

        response = await wrapped(self.request)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        with (
            mock.patch.object(
                ratelimiter, "is_verified_crawler", return_value=False
            ),
            self.assertRaises(Ratelimited),
        ):
            await wrapped(self.request)

    def test_a_crawler_over_the_cap_gets_through(self) -> None:
        wrapped = self._decorate(lambda request: HttpResponse("ok"))

        self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)
        with mock.patch.object(
            ratelimiter, "is_verified_crawler", return_value=True
        ):
            self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)

    def test_a_dead_cache_during_the_allowlist_check_is_not_a_500(
        self,
    ) -> None:
        """Does a Redis hiccup inside `except Ratelimited` fail open?

        The neighboring `except ConnectionError` only guards the try body, so
        an error raised while checking the allowlist would otherwise escape.
        """
        wrapped = self._decorate(lambda request: HttpResponse("ok"))

        self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)
        with mock.patch.object(
            ratelimiter, "get_ratelimit_cache", return_value=self.dead_cache
        ):
            self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)

    def test_a_dns_failure_during_the_allowlist_check_is_not_a_500(
        self,
    ) -> None:
        """Does a broken forward lookup get the request refused, not crashed?"""
        wrapped = self._decorate(lambda request: HttpResponse("ok"))

        self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)
        with (
            mock.patch.object(
                ratelimiter.socket,
                "getfqdn",
                return_value="crawl-66-249-66-1.googlebot.com",
            ),
            mock.patch.object(
                ratelimiter.socket, "getaddrinfo", side_effect=socket.gaierror
            ),
            self.assertRaises(Ratelimited),
        ):
            wrapped(self.request)

    async def test_a_dead_cache_is_not_a_500_on_an_async_view(self) -> None:
        async def view(request: HttpRequest) -> HttpResponse:
            return HttpResponse("ok")

        wrapped = self._decorate(view)

        response = await wrapped(self.request)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        with mock.patch.object(
            ratelimiter, "get_ratelimit_cache", return_value=self.dead_cache
        ):
            response = await wrapped(self.request)

        self.assertEqual(response.status_code, HTTPStatus.OK)

    @mock.patch("cl.lib.redis_utils.logger")
    @mock.patch(
        "django.core.cache.backends.locmem.LocMemCache.add",
        side_effect=OutOfMemoryError("full"),
    )
    def test_a_full_redis_while_counting_lets_the_view_run(
        self, mock_add: mock.MagicMock, mock_logger: mock.MagicMock
    ) -> None:
        """Does a count Redis refuses for lack of memory fail open?

        A full Redis (#8254) raises OutOfMemoryError, which is not a
        ConnectionError.
        """
        wrapped = self._decorate(lambda request: HttpResponse("ok"))

        self.assertEqual(wrapped(self.request).status_code, HTTPStatus.OK)
        mock_add.assert_called_once()
        mock_logger.warning.assert_called_once()

    @mock.patch("cl.lib.redis_utils.logger")
    @mock.patch(
        "django.core.cache.backends.locmem.LocMemCache.add",
        side_effect=OutOfMemoryError("full"),
    )
    async def test_a_full_redis_while_counting_lets_an_async_view_run(
        self, mock_add: mock.MagicMock, mock_logger: mock.MagicMock
    ) -> None:
        """Does the async wrapper fail open on a full Redis too?

        The count runs in a worker thread with its own cache connection, so
        the cache class is patched rather than one instance.
        """

        async def view(request: HttpRequest) -> HttpResponse:
            """Answer without touching Redis."""
            return HttpResponse("ok")

        wrapped = self._decorate(view)

        response = await wrapped(self.request)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        mock_add.assert_called_once()
        mock_logger.warning.assert_called_once()

    def test_a_redis_error_from_the_view_runs_it_once(self) -> None:
        """Is a view that raises a Redis error left alone rather than rerun?

        Only the count may fail open. Running the view again would repeat
        whatever it did before the error, like saving an alert.
        """
        calls: list[HttpRequest] = []

        def view(request: HttpRequest) -> HttpResponse:
            """Record the call, then fail as a full Redis would."""
            calls.append(request)
            raise OutOfMemoryError("full")

        wrapped = self._decorate(view)

        with self.assertRaises(OutOfMemoryError):
            wrapped(self.request)
        self.assertEqual(len(calls), 1)

    async def test_a_redis_error_from_an_async_view_runs_it_once(
        self,
    ) -> None:
        """Is an async view that raises a Redis error left alone rather than rerun?"""
        calls: list[HttpRequest] = []

        async def view(request: HttpRequest) -> HttpResponse:
            """Record the call, then fail as a lost connection would."""
            calls.append(request)
            raise ConnectionError("gone")

        wrapped = self._decorate(view)

        with self.assertRaises(ConnectionError):
            await wrapped(self.request)
        self.assertEqual(len(calls), 1)

    def test_each_view_keeps_its_own_count(self) -> None:
        """Does each wrapped view still count its requests separately?

        The limiter names its count after the function it wraps, and the
        deny list hands it a stand-in, so the stand-in must carry the view's
        name.
        """

        def first_view(request: HttpRequest) -> HttpResponse:
            """Answer as the first of two limited views."""
            return HttpResponse("first")

        def second_view(request: HttpRequest) -> HttpResponse:
            """Answer as the second of two limited views."""
            return HttpResponse("second")

        first = self._decorate(first_view)
        second = self._decorate(second_view)

        self.assertEqual(first(self.request).status_code, HTTPStatus.OK)
        # The cap is one an hour per view, so the other view still answers.
        self.assertEqual(second(self.request).status_code, HTTPStatus.OK)
        with (
            mock.patch.object(
                ratelimiter, "is_verified_crawler", return_value=False
            ),
            self.assertRaises(Ratelimited),
        ):
            first(self.request)
