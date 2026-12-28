"""Helpers for gathering homepage statistics."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from cache_memoize import cache_memoize
from django.contrib.auth.models import User
from django.db.models import Sum, Value
from django.db.models.functions import Coalesce, Floor
from django.utils.timezone import make_aware, now

from cl.audio.models import Audio
from cl.custom_filters.templatetags.text_filters import naturalduration
from cl.lib.redis_utils import get_redis_interface
from cl.search.models import Opinion
from cl.search.selectors import get_total_estimate_count
from cl.stats.constants import StatMetric

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    def cache_memoize[F: Callable](
        *args: Any, **kwargs: Any
    ) -> Callable[[F], F]:
        """Type check only shadow of the `cache_memoize` decorator to allow correct inference."""


def get_redis_stat_sum(
    key_pattern: str, days: int = 10, start: int = 0
) -> int:
    """Get sum of a stat from Redis for a window of days.

    Args:
        key_pattern: Redis key pattern with {date} placeholder
                    (e.g., "alerts.sent.{date}", "api:v4.d:{date}.count")
        days: Number of days in the window (default: 10)
        start: Days ago the window starts (default: 0, i.e. today). Use
               start=1 to skip today's still-filling bucket.

    Returns:
        Sum of the stat values across all days in the window
    """
    r = get_redis_interface("STATS")
    keys = []
    for x in range(start, start + days):
        d = (now().date() - timedelta(days=x)).isoformat()
        keys.append(key_pattern.format(date=d))
    return sum(int(result) for result in r.mget(*keys) if result is not None)


# The stats are recomputed on a miss, so a full Redis must not fail the page.
@cache_memoize(5 * 60, cache_alias="non_essential")
def get_v2_homepage_stats():
    """Get all stats displayed in the new homepage and return them as a dict."""
    make_aware(datetime.today() - timedelta(days=10), UTC)

    # Get stats from Redis (new system)
    alerts_in_last_ten = get_redis_stat_sum(
        f"{StatMetric.ALERTS_SENT}.{{date}}"
    )
    queries_in_last_ten = get_redis_stat_sum("search.results.{date}")
    api_in_last_ten = get_redis_stat_sum("api:v4.d:{date}.count")

    # Let the DB calculate total minutes and default to 0 if no rows exist
    minutes_of_oa = Audio.objects.aggregate(
        minutes=Floor(Coalesce(Sum("duration"), Value(0)) / Value(60.0))
    )["minutes"]

    return {
        "alerts_in_last_ten": alerts_in_last_ten,
        "queries_in_last_ten": queries_in_last_ten,
        "api_in_last_ten": api_in_last_ten,
        "minutes_of_oa": int(minutes_of_oa),
        "opinion_count": get_total_estimate_count("search_opinion"),
        "docket_count": get_total_estimate_count("search_docket"),
        "recap_doc_count": get_total_estimate_count("search_recapdocument"),
    }


# The stats are recomputed on a miss, so a full Redis must not fail the page.
@cache_memoize(5 * 60, cache_alias="non_essential")
def get_homepage_stats():
    """Get any stats that are displayed on the homepage and return them as a dict."""
    ten_days_ago = make_aware(datetime.today() - timedelta(days=10), UTC)

    # Get stats from Redis
    alerts_in_last_ten = get_redis_stat_sum(
        f"{StatMetric.ALERTS_SENT}.{{date}}"
    )
    queries_in_last_ten = get_redis_stat_sum("search.results.{date}")
    api_in_last_ten = get_redis_stat_sum("api:v4.d:{date}.count")

    # Get stats from database
    opinions_in_last_ten = Opinion.objects.filter(
        date_created__gte=ten_days_ago
    ).count()
    oral_arguments_in_last_ten = Audio.objects.filter(
        date_created__gte=ten_days_ago
    ).count()

    return {
        "alerts_in_last_ten": alerts_in_last_ten,
        "queries_in_last_ten": queries_in_last_ten,
        "api_in_last_ten": api_in_last_ten,
        "opinions_in_last_ten": opinions_in_last_ten,
        "oral_arguments_in_last_ten": oral_arguments_in_last_ten,
        "users_in_last_ten": User.objects.filter(
            date_joined__gte=ten_days_ago
        ).count(),
        "days_of_oa": naturalduration(
            Audio.objects.aggregate(Sum("duration"))["duration__sum"],
            as_dict=True,
        )["d"],
        "private": False,  # VERY IMPORTANT!
    }
