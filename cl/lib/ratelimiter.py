"""Rate-limiting decorators and helpers for identifying clients."""

import functools
import hashlib
import ipaddress
import socket
import sys
from collections.abc import Callable, Coroutine, Sequence
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any, Protocol, cast

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import BaseCache, caches
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django_ratelimit import ALL, UNSAFE
from django_ratelimit.core import get_header, is_ratelimited
from django_ratelimit.decorators import ratelimit
from django_ratelimit.exceptions import Ratelimited
from redis.exceptions import RedisError

from cl.lib.redis_utils import suppress_redis_write_errors

if TYPE_CHECKING:
    from cl.lib.types import DjangoViewDecorator, DjangoViewType

type RatelimitKey = Callable[[str, HttpRequest], str] | str
type RatelimitMethod = str | Sequence[str | None]


class RatelimitDecorator(Protocol):
    """A rate-limiting view decorator that preserves the view's signature."""

    def __call__[
        **P,
        Request: HttpRequest,
        Response: HttpResponseBase | Coroutine[Any, Any, HttpResponseBase],
    ](
        self, view: DjangoViewType[P, Request, Response]
    ) -> DjangoViewType[P, Request, Response]:
        """Protocol signature for decorating a view, returning a view of the same type."""
        ...


def get_viewer_ip(request: HttpRequest) -> str:
    """Get the viewer's exact IP address from CloudFront's header.

    CloudFront sends "IP:port", where the port seems to be random, so it is
    stripped: 96.23.39.106:51396 becomes 96.23.39.106. Use this when you need
    the address itself, as crawler verification does. To count requests, use
    get_ratelimit_ident instead.

    Args:
        request: The HTTP request from the user

    Returns:
        The address, normalized, with an IPv4-mapped IPv6 address
        unwrapped to plain IPv4. The empty string when CloudFront didn't send
        the header, as in local development, or sent something that isn't an
        address.
    """
    header = get_header(request, "CloudFront-Viewer-Address")
    if not header:
        return ""

    # The port is split off the right because an IPv6 address is itself
    # colon-separated: CloudFront sends it unbracketed, as in
    # 2600:1f18::1234:51396. Brackets are stripped just in case.
    address = header.rsplit(":", 1)[0].strip("[]")
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return ""

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def get_ratelimit_ident(request: HttpRequest) -> str:
    """Get the key to count the viewer's requests under.

    This is the viewer's address, except that an IPv6 address is widened to
    its /64, the smallest block a client is normally assigned. Otherwise a
    client could rotate through the addresses in its block to dodge a limit.

    Args:
        request: The HTTP request from the user

    Returns:
        The key, or the empty string when there's no viewer address, as
        in local development, where callers need their own fallback.
    """
    if not (ip := get_viewer_ip(request)):
        return ""
    if ipaddress.ip_address(ip).version == 4:
        return ip
    return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)


def get_ip_for_ratelimiter(group: str, request: HttpRequest) -> str:
    """A wrapper to get the IP in a ratelimiter.

    Args:
        group: Unused: The group key from the ratelimiter
        request: The HTTP request from the user

    Returns:
        A simple key that can be used to throttle the user if needed.
    """
    return get_ratelimit_ident(request)


def get_path_to_make_key(group: str, request: HttpRequest) -> str:
    """Return a string representing the full path to the requested page.

    This helper makes a good key to create a global limit to throttle requests.

    Args:
        group: Unused: The group key from the ratelimiter
        request: The HTTP request from the user

    Returns:
        A key that can be used to throttle request to a single URL if needed.
    """
    return request.path


def make_ratelimiter[
    **P,
    Request: HttpRequest,
    Response: HttpResponseBase | Coroutine[Any, Any, HttpResponseBase],
](
    *,
    key: RatelimitKey,
    rate: str | None,
    method: RatelimitMethod = ALL,
) -> DjangoViewDecorator[P, Request, Response]:
    """Build a rate-limiting decorator that works on sync and async views.

    django-ratelimit's own decorator is sync-only. Wrapped around an async
    view it hands Django a coroutine that nothing awaits, and the request dies
    with "didn't return an HttpResponse object" instead of being throttled, so
    MUST NOT be used directly on an async view. Sync views get that decorator
    unchanged here; async views get an async wrapper around it.

    The counting deliberately runs through django-ratelimit's sync path in a
    worker thread rather than through Django's async cache API. Every Django
    cache backend inherits ``BaseCache.aincr``, which is a read-modify-write
    -- RedisCache does not override it -- so concurrent requests lose
    increments and the limit doesn't hold. The sync path gets Redis's atomic
    INCR.

    A throttled request raises ``Ratelimited``, which RatelimitMiddleware
    turns into the 429 page. Unlike django-ratelimit's decorator, the async
    path here ignores the ``RATELIMIT_EXCEPTION_CLASS`` setting, which we
    don't set.

    Args:
        key: What to count by, as django-ratelimit's ``key`` argument: our
            key functions take (group, request) and return the string to count.
        rate: A django-ratelimit rate, like "10/m".
        method: Which HTTP methods to count. Defaults to all of them.

    Returns:
        A decorator to apply to a view.
    """
    sync_decorator = ratelimit(key=key, rate=rate, method=method)

    def decorator(
        view: DjangoViewType[P, Request, Response],
    ) -> DjangoViewType[P, Request, Response]:
        if not iscoroutinefunction(view):
            return sync_decorator(view)

        @functools.wraps(view)
        async def wrapper(
            request: Request, *args: P.args, **kwargs: P.kwargs
        ) -> Response:
            # thread_sensitive=False: this only touches the cache, so it has
            # no reason to hold the main thread, where it would serialize
            # every throttled view behind one Redis round trip at a time.
            limited = await sync_to_async(
                is_ratelimited, thread_sensitive=False
            )(
                request=request,
                group=None,
                fn=view,
                key=key,
                rate=rate,
                method=method,
                increment=True,
            )
            # setattr because django-ratelimit hangs this on the request
            # too, and HttpRequest has no such attribute to assign to.
            setattr(  # noqa: B010
                request,
                "limited",
                limited or getattr(request, "limited", False),
            )
            if limited:
                raise Ratelimited
            return await view(request, *args, **kwargs)

        return cast("DjangoViewType[P, Request, Response]", wrapper)

    return decorator


ratelimiter_all_1000_per_h: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="1000/h" if "test" not in sys.argv else None,
)
ratelimiter_all_2_per_m: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="2/m" if "test" not in sys.argv else None,
)
ratelimiter_all_5_per_m: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="5/m" if "test" not in sys.argv else None,
)
ratelimiter_unsafe_3_per_m: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="3/m" if "test" not in sys.argv else None,
    method=UNSAFE,
)
ratelimiter_unsafe_5_per_d: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="5/d" if "test" not in sys.argv else None,
    method=UNSAFE,
)
ratelimiter_unsafe_10_per_m: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="10/m" if "test" not in sys.argv else None,
    method=UNSAFE,
)
ratelimiter_all_10_per_m: RatelimitDecorator = make_ratelimiter(
    key=get_ip_for_ratelimiter,
    rate="10/m" if "test" not in sys.argv else None,
)
ratelimiter_all_10_per_h: RatelimitDecorator = make_ratelimiter(
    key=get_path_to_make_key,
    rate="10/h" if "test" not in sys.argv else None,
)
ratelimiter_unsafe_2000_per_h: RatelimitDecorator = make_ratelimiter(
    key=get_path_to_make_key,
    rate="2000/h" if "test" not in sys.argv else None,
    method=UNSAFE,
)

# See: https://www.bing.com/webmaster/help/how-to-verify-bingbot-3905dc26
# and: https://support.google.com/webmasters/answer/80553?hl=en
APPROVED_DOMAINS = [
    "google.com",
    "googlebot.com",
    "search.msn.com",
    "localhost",  # For dev.
]


def allow_verified_crawlers(limiter: RatelimitDecorator) -> RatelimitDecorator:
    """Build a view decorator that applies ``limiter`` but lets verified crawlers through.

    A request that trips the limit is checked against the crawler allowlist,
    see should_bypass_ratelimit, and served anyway when it passes; everyone
    else gets the 429. The check runs only on limited requests and its DNS
    answers are cached, so it costs nothing on the normal path.

    Works on sync and async views alike. The allowlist check does a pair of
    DNS lookups, so on an async view it runs in a worker thread rather than
    on the event loop.

    The limit fails open: when Redis can't count the request (it is full or
    unreachable), the view runs anyway. Only the counting is guarded, so the
    view runs once, and errors raised by the view itself, Redis errors
    included, still reach the caller.

    Args:
        limiter: A rate-limiting decorator from make_ratelimiter.

    Returns:
        A decorator with the same signature as ``limiter``.
    """

    def decorator[
        **P,
        Request: HttpRequest,
        Response: HttpResponseBase | Coroutine[Any, Any, HttpResponseBase],
    ](
        view: DjangoViewType[P, Request, Response],
    ) -> DjangoViewType[P, Request, Response]:
        """Wrap ``view`` in ``limiter``, letting verified crawlers past it."""

        def count_request(
            request: Request, *args: P.args, **kwargs: P.kwargs
        ) -> HttpResponse:
            """Stand in for the view, so the limiter counts without running it.

            The empty response it returns is thrown away.
            """
            return HttpResponse()

        # The limiter keeps one count per view, named after the module and
        # qualified name of the function it wraps, so the stand-in takes the
        # view's names to keep each view's count apart. Only the names are
        # copied: the view's __dict__ could make the stand-in look like a
        # coroutine function and send it down the limiter's async path.
        functools.update_wrapper(
            count_request,
            view,
            assigned=("__module__", "__name__", "__qualname__"),
            updated=(),
        )
        check_limit = limiter(count_request)

        if iscoroutinefunction(view):

            @functools.wraps(view)
            async def async_wrapper(
                request: Request, *args: P.args, **kwargs: P.kwargs
            ) -> Response:
                # thread_sensitive=False for the same reason as in
                # make_ratelimiter: this touches only the cache and DNS, and
                # the shared thread-sensitive worker is the wrong place to
                # wait on a name server.
                with suppress_redis_write_errors("crawler rate limit count"):
                    try:
                        await sync_to_async(
                            check_limit, thread_sensitive=False
                        )(request, *args, **kwargs)
                    except Ratelimited:
                        bypass = await sync_to_async(
                            should_bypass_ratelimit, thread_sensitive=False
                        )(request)
                        if not bypass:
                            raise
                return await view(request, *args, **kwargs)

            return cast("DjangoViewType[P, Request, Response]", async_wrapper)

        @functools.wraps(view)
        def wrapper(
            request: Request, *args: P.args, **kwargs: P.kwargs
        ) -> Response:
            with suppress_redis_write_errors("crawler rate limit count"):
                try:
                    check_limit(request, *args, **kwargs)
                except Ratelimited:
                    if not should_bypass_ratelimit(request):
                        raise
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


# 1000 requests an hour, with approved crawlers allowed past the limit.
ratelimit_deny_list: RatelimitDecorator = allow_verified_crawlers(
    ratelimiter_all_1000_per_h
)
# Two requests a minute, with approved crawlers allowed past the limit. For
# views that are cheap to serve but expensive to render, like sitemap files.
ratelimiter_all_2_per_m_except_crawlers: RatelimitDecorator = (
    allow_verified_crawlers(ratelimiter_all_2_per_m)
)


def host_is_approved(host: str) -> bool:
    """Check whether the domain is in our approved allowlist.

    Matches the approved domain itself or any subdomain of it, never a name
    that merely ends in the same letters: "notgooglebot.com" is not
    "googlebot.com". The forward lookup in is_verified_crawler only proves the
    requester controls the zone the PTR record names, so a loose suffix match
    would let anyone who registers such a look-alike domain allowlist
    themselves.

    Args:
        host: The hostname from a reverse DNS lookup.

    Returns:
        True if the host is an approved domain or one of its subdomains.
    """
    host = host.lower().rstrip(".")
    return any(
        host == domain or host.endswith(f".{domain}")
        for domain in APPROVED_DOMAINS
    )


def get_ratelimit_cache() -> BaseCache:
    """Return the cache backend that the rate limiters count in.

    Returns:
        The cache named by the RATELIMIT_USE_CACHE setting, or the default
        cache if that setting is unset.
    """
    cache_name = getattr(settings, "RATELIMIT_USE_CACHE", "default")
    return caches[cache_name]


def is_verified_crawler(ip: str) -> bool:
    """Check whether an address belongs to an approved crawler.

    A reverse DNS lookup must name an approved domain, and a forward lookup of
    that name must lead back to the address. A failed or malformed DNS answer
    counts as "no" rather than raising: this runs for requests already over
    their limit, and a lookup error there should get a 429, not a 500.

    Args:
        ip: The viewer's exact address, as from get_viewer_ip. A /64 from
            get_ratelimit_ident has no PTR record and would never match.

    Returns:
        True if the address belongs to an approved crawler.
    """
    try:
        host = socket.getfqdn(ip)
        if not host_is_approved(host):
            return False
        # getaddrinfo rather than gethostbyname, which only returns A records
        # and so could never confirm an IPv6 crawler.
        forward_ips = {
            ipaddress.ip_address(str(sockaddr[0]))
            for *_, sockaddr in socket.getaddrinfo(
                host, None, type=socket.SOCK_STREAM
            )
        }
    except OSError, UnicodeError:
        # OSError covers socket.gaierror (NXDOMAIN, SERVFAIL, timeouts).
        # UnicodeError is what the idna codec raises for a label over 63
        # characters, which whoever controls the PTR record can supply.
        return False
    # Parsed, so that equal addresses match however they're written.
    return ipaddress.ip_address(ip) in forward_ips


def should_bypass_ratelimit(request: HttpRequest) -> bool:
    """Should a request that hit its limit be let through anyway?

    True for an approved crawler. Both answers are cached, so that whoever is
    hammering us doesn't cost a fresh pair of DNS lookups on every request. A
    "no" is kept for an hour rather than a week, so a crawler that moves to a
    new address is picked up soon after.

    Also True when Redis fails, whether it is down or full: a Redis outage
    shouldn't turn the allowlist into a 500, so it fails open like the rate
    limit itself.

    Args:
        request: The HTTP request from the user

    Returns:
        True when the view should run despite the limit, else False.
    """
    if not (ip := get_viewer_ip(request)):
        # No CloudFront header, as in local development. There's nothing to
        # look up, and getfqdn("") would answer for this host instead.
        return False

    cache = get_ratelimit_cache()
    key = f"rl:allowlist:{ip}"
    try:
        cached = cache.get(key)
    except RedisError:
        return True
    # bool() rather than truthiness on the entry itself: a False is a real
    # cached answer, and entries written before this stored the IP string.
    if cached is not None:
        return bool(cached)

    verified = is_verified_crawler(ip)
    a_week = 60 * 60 * 24 * 7
    an_hour = 60 * 60
    with suppress_redis_write_errors("crawler allowlist cache"):
        cache.set(key, verified, a_week if verified else an_hour)
    return verified


def parse_rate(rate: str) -> tuple[int, int]:
    """Given the request rate string, return a two tuple of: <allowed number of requests>, <period of time in seconds>.

    Supported forms:
      - "1/s", "60/min", "5000/hour", "100/day" — unit form (uses first letter)
      - "10/5s", "1/5m"                         — multiplier + single-letter

    (Stolen from Django Rest Framework.)
    """
    num, period = rate.split("/")
    num_requests = int(num)
    if len(period) > 1 and not period.isalpha():
        # It takes the form of a 5d, or 10s, or whatever
        duration_multiplier = int(period[0:-1])
        duration_unit = period[-1]
    else:
        duration_multiplier = 1
        duration_unit = period[0]
    duration_base = {"s": 1, "m": 60, "h": 3600, "d": 86400}[duration_unit]
    return num_requests, duration_base * duration_multiplier


####################################
# Failed sign-in throttling        #
####################################
FAILED_LOGIN_LIMIT = 10
FAILED_LOGIN_WINDOW = 60 * 15  # Seconds


def make_failed_login_key(identifier: str) -> str:
    """Build the cache key holding the failed sign-in count for an identifier.

    The identifier is lowercased before hashing, so varying the case of a
    username or email doesn't buy a fresh bucket. Hashing keeps the key a fixed,
    cache-safe length and keeps submitted email addresses out of the cache.

    Args:
        identifier: The account identifier submitted on the sign-in form. It
            is whatever the person typed, not a resolved user, so that attempts against
            addresses with no account get counted too. Counting only resolved users
            would turn the throttle into an account-existence oracle.

    Returns:
        The cache key to count that identifier's failures under.
    """
    digest = hashlib.blake2s(
        identifier.strip().lower().encode(), digest_size=16
    ).hexdigest()
    return f"rl:failed-login:{digest}"


def count_login_attempt(identifier: str) -> int:
    """Count one sign-in attempt against an identifier and report the total.

    Count the attempt *before* checking the password, and compare the return
    against FAILED_LOGIN_LIMIT to decide whether to go on. Reading the count and
    raising it separately would not hold under load: password checking is slow,
    so a burst of simultaneous attempts would all read the same pre-increment
    count and all be let through. Here each attempt gets a distinct number.

    Counting attempts rather than failures costs the caller nothing, because a
    successful sign-in clears the counter; what survives in it is failures.

    Call this exactly once per sign-in POST, no matter how many candidate
    accounts the submitted password has to be checked against, so the count
    tracks attempts rather than password hashes.

    The window is anchored to the first attempt in it: add() sets the expiry and
    incr() leaves it alone, so attempts made while over the limit raise the count
    without pushing the block out. Nobody can hold an account's owner out beyond
    the original window by continuing to guess, and nothing survives the expiry,
    so there is no state for staff to clear.

    Callers MUST reject an over-limit attempt with the same error a wrong
    password gets. A distinct message would tell an attacker they'd found a live
    account.

    Args:
        identifier: The account identifier submitted on the sign-in form.

    Returns:
        How many attempts are now counted in the current window.
    """
    if not identifier:
        return 0
    cache = get_ratelimit_cache()
    key = make_failed_login_key(identifier)
    if cache.add(key, 1, FAILED_LOGIN_WINDOW):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        # The window lapsed between the add() and the incr(), so the count this
        # would have raised is gone. Start the next window instead of 500ing.
        cache.add(key, 1, FAILED_LOGIN_WINDOW)
        return 1


def reset_failed_login_count(identifier: str) -> None:
    """Forget an identifier's failed sign-ins after it authenticates.

    Args:
        identifier: The account identifier submitted on the sign-in form.
    """
    if not identifier:
        return
    get_ratelimit_cache().delete(make_failed_login_key(identifier))
