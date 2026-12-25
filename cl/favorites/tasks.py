"""Celery tasks for checking prayed-for documents on PACER."""

import time

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils.timezone import now
from juriscraper.lib.exceptions import PacerLoginException
from juriscraper.pacer import DownloadConfirmationPage
from juriscraper.pacer.utils import is_pdf
from lxml.etree import ParserError
from redis import ConnectionError as RedisConnectionError
lazy from celery import Task

from cl.celery_init import app
from cl.lib.pacer import map_cl_to_pacer_id
from cl.lib.pacer_session import ProxyPacerSession, get_or_cache_pacer_cookies
from cl.search.models import RECAPDocument

from .models import PrayerAvailability
from .utils import (
    compute_lifetime_prayer_stats,
    lifetime_prayer_stats_cache_key,
    prayer_unavailable,
)


@app.task(
    bind=True,
    autoretry_for=(RedisConnectionError, PacerLoginException, ParserError),
    max_retries=5,
    interval_start=5,
    interval_step=5,
    ignore_result=True,
)
def check_prayer_pacer(self: Task, rd_pk: int, user_pk: int) -> None:
    """Celery task wrapper for check_prayer_pacer_base."""
    return async_to_sync(check_prayer_pacer_base)(rd_pk, user_pk)


async def check_prayer_pacer_base(rd_pk: int, user_pk: int) -> None:
    """Check document availability on PACER and update the prayer.

    Args:
        rd_pk: The primary key of RECAPDocument of interest
        user_pk: The primary key of the user who requested the document
    """
    rd = await (
        RECAPDocument.objects.select_related("docket_entry__docket")
        .defer("plain_text")
        .aget(pk=rd_pk)
    )

    court_id = map_cl_to_pacer_id(rd.docket_entry.docket.court_id)
    pacer_doc_id = rd.pacer_doc_id
    recap_user = await User.objects.aget(username="recap")
    session_data = await get_or_cache_pacer_cookies(
        recap_user.pk, settings.PACER_USERNAME, settings.PACER_PASSWORD
    )
    async with ProxyPacerSession(
        cookies=session_data.cookies, proxy=session_data.proxy_address
    ) as s:
        receipt_report = DownloadConfirmationPage(court_id, s)
        await receipt_report.query(pacer_doc_id)
    data = receipt_report.data

    if data == {} and not is_pdf(receipt_report.response):
        rd.is_sealed = True
        await rd.asave()
        await PrayerAvailability.objects.aupdate_or_create(
            recap_document=rd, defaults={"last_checked": now}
        )
        await sync_to_async(prayer_unavailable)(rd, user_pk)
        return
    # making sure that previously sealed documents that are now available are marked as such
    rd.is_sealed = False
    await rd.asave()
    await PrayerAvailability.objects.filter(recap_document=rd).adelete()

    billable_pages = int(data.get("billable_pages", 0))
    if billable_pages and billable_pages != 30:
        rd.page_count = billable_pages
        await rd.asave()


@app.task(ignore_result=True)
def refresh_lifetime_prayer_stats(status: int) -> None:
    """Recompute the cached lifetime stats for prayers with a status.

    Queued by get_lifetime_prayer_stats() when its cached stats go stale, so
    the slow queries run here instead of in a request. Does nothing if the
    stats are already fresh.

    Args:
        status: Prayer.WAITING or Prayer.GRANTED.
    """
    # When the queue is backlogged, readers queue another refresh every time
    # the refresh lock expires, so several can pile up for the same status.
    # Only the first of them to run needs to do the work; the rest find its
    # fresh stats here and skip the slow queries.
    entry = cache.get(lifetime_prayer_stats_cache_key(status))
    if entry is not None and time.time() < entry["refresh_after"]:
        return
    async_to_sync(compute_lifetime_prayer_stats)(status)
