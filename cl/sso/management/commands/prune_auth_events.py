"""Delete sign-in audit events older than the privacy policy cutoff."""

from datetime import timedelta
from typing import Any
lazy import argparse

from django.conf import settings
from django.utils import timezone

from cl.lib.command_utils import VerboseCommand
from cl.sso.models import AuthEvent


class Command(VerboseCommand):
    """Delete AuthEvent rows older than the privacy policy cutoff.

    Meant to run daily from a CronJob.
    """

    help = (
        "Deletes AuthEvent records older than the privacy cutoff, in batches."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the --batch-size option."""
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="How many rows to delete per query.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Delete events created more than ``PRIVACY_POLICY_CUTOFF_DAYS - 1`` days ago."""
        super().handle(*args, **options)
        # Cutoff minus one, as cl_delete_old_search_queries does, so a daily
        # run never leaves rows older than the cutoff.
        cutoff_date = (
            timezone.now()
            - timedelta(days=settings.PRIVACY_POLICY_CUTOFF_DAYS)
            + timedelta(days=1)
        )
        old_events = AuthEvent.objects.filter(date_created__lt=cutoff_date)
        # Small batches keep each transaction short on a large backlog.
        total = 0
        while pks := list(
            old_events.order_by("pk").values_list("pk", flat=True)[
                : options["batch_size"]
            ]
        ):
            deleted, _ = AuthEvent.objects.filter(pk__in=pks).delete()
            total += deleted
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {total} AuthEvent records older than "
                f"{settings.PRIVACY_POLICY_CUTOFF_DAYS} days."
            )
        )
