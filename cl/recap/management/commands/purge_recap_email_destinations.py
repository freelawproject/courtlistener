"""Blank the @recap.email addresses stored on email processing queue items."""

from datetime import timedelta
from typing import Any

from django.core.management import CommandError
from django.db.models import Count, Max, Min, Q
from django.utils.timezone import now
lazy from django.core.management.base import CommandParser

from cl.lib.command_utils import VerboseCommand, logger
from cl.recap.models import PROCESSING_STATUS, EmailProcessingQueue

# Items in these statuses are done: no task reads their addresses again.
PURGEABLE_STATUSES = (
    PROCESSING_STATUS.SUCCESSFUL,
    PROCESSING_STATUS.INVALID_CONTENT,
)

# A live item is saved again within about 12 hours: task retries take up to
# about 6 hours, and Celery redelivers an unacknowledged task after 6 hours.
# Two days leaves a margin, so a lower --stale-days can't blank a live item.
MIN_OPTION_VALUES = {"stale_days": 2, "lookback_days": 1, "batch_size": 1}


def build_purge_filter(
    backfill: bool, stale_days: int, lookback_days: int
) -> Q:
    """Build the filter for queue items whose addresses can be blanked.

    An item qualifies when it finished in one of ``PURGEABLE_STATUSES``, or
    when it has not changed in ``stale_days``, whatever its status. Live items
    are saved again within hours by their task's retries, so a stale item is
    a failure nobody reprocessed or a task that gave up. Items that already
    have no addresses are left out.

    Args:
        backfill: Whether to match every qualifying item. Otherwise, only
            match items that qualified in the last ``lookback_days``, which
            is enough for a daily run.
        stale_days: Days without changes after which any item qualifies.
        lookback_days: Days a daily run looks back. More than one covers a
            missed run.

    Returns:
        The filter to apply to ``EmailProcessingQueue``.
    """
    current_time = now()
    stale_cutoff = current_time - timedelta(days=stale_days)
    finished = Q(status__in=PURGEABLE_STATUSES)
    stale = Q(date_modified__lt=stale_cutoff)
    if not backfill:
        lookback = timedelta(days=lookback_days)
        finished &= Q(date_modified__gte=current_time - lookback)
        stale &= Q(date_modified__gte=stale_cutoff - lookback)
    return (finished | stale) & ~Q(destination_emails=[])


def purge_recap_email_destinations(
    backfill: bool,
    stale_days: int,
    lookback_days: int,
    batch_size: int,
    dry_run: bool = False,
) -> int:
    """Blank ``destination_emails`` on queue items that no longer need it.

    The addresses tell who submitted each email, and only
    ``process_recap_email`` reads them, to subscribe the submitter to the
    docket's alerts. See ``build_purge_filter`` for the items that qualify.

    Caller caveat: reprocessing a blanked item from the admin doesn't
    subscribe its submitter. The raw email in S3 keeps the addresses.

    Args:
        backfill: Whether to blank every qualifying item instead of only the
            ones from the daily window.
        stale_days: Days without changes after which any item qualifies.
        lookback_days: Days a daily run looks back.
        batch_size: Number of consecutive PKs to update per query.
        dry_run: Whether to only count the qualifying items, by status.

    Returns:
        The number of items blanked, or that would be blanked on a dry run.
    """
    purge_filter = build_purge_filter(backfill, stale_days, lookback_days)
    queue_items = EmailProcessingQueue.objects.filter(purge_filter)

    if dry_run:
        total = 0
        for row in (
            queue_items.values("status")
            .annotate(count=Count("pk"))
            .order_by("status")
        ):
            logger.info(
                "Would blank %s items with status %s.",
                row["count"],
                row["status"],
            )
            total += row["count"]
        return total

    bounds = queue_items.aggregate(first=Min("pk"), last=Max("pk"))
    if bounds["first"] is None:
        return 0

    # Walk PK ranges instead of collecting IDs, so a backfill over the whole
    # table holds no ID list in memory and each UPDATE is short. The filter
    # is applied again in each UPDATE, so an item that a task picked up
    # since the bounds were read is skipped.
    total = 0
    for start in range(bounds["first"], bounds["last"] + 1, batch_size):
        total += EmailProcessingQueue.objects.filter(
            purge_filter, pk__gte=start, pk__lt=start + batch_size
        ).update(destination_emails=[])
    return total


class Command(VerboseCommand):
    """Blank the @recap.email addresses on email processing queue items."""

    help = (
        "Blank destination_emails on recap.email queue items that finished "
        "successfully or failed validity tests, and on any item unchanged "
        "for --stale-days. Run daily, or once with --backfill."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the mode, window and batch options."""
        parser.add_argument(
            "--backfill",
            action="store_true",
            help="Blank every qualifying item, not only the daily window.",
        )
        parser.add_argument(
            "--stale-days",
            type=int,
            default=30,
            help="Blank items of any status that have not changed in this "
            "many days. Minimum: 2. Default: 30.",
        )
        parser.add_argument(
            "--lookback-days",
            type=int,
            default=2,
            help="Days a daily run looks back. Ignored with --backfill. "
            "Default: 2.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=5_000,
            help="Number of consecutive PKs to update per query. "
            "Default: 5000.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only log how many items would be blanked, by status.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Validate the options and blank the qualifying items.

        Raises:
            CommandError: If an option is below its value in
                ``MIN_OPTION_VALUES``.
        """
        super().handle(*args, **options)
        for option, minimum in MIN_OPTION_VALUES.items():
            if options[option] < minimum:
                raise CommandError(
                    f"--{option.replace('_', '-')} must be {minimum} or more."
                )

        count = purge_recap_email_destinations(
            backfill=options["backfill"],
            stale_days=options["stale_days"],
            lookback_days=options["lookback_days"],
            batch_size=options["batch_size"],
            dry_run=options["dry_run"],
        )
        action = "Would blank" if options["dry_run"] else "Blanked"
        logger.info("%s destination_emails on %s queue items.", action, count)
