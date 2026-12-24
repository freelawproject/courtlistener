"""Tests for the purge_recap_email_destinations management command."""

from datetime import UTC, datetime, timedelta
from typing import Any

import time_machine
from django.core.management import CommandError, call_command

from cl.recap.factories import EmailProcessingQueueFactory
from cl.recap.management.commands.purge_recap_email_destinations import (
    purge_recap_email_destinations,
)
from cl.recap.models import (
    PROCESSING_STATUS,
    EmailProcessingQueue,
    EmailSource,
)
from cl.search.factories import CourtFactory
from cl.tests.cases import TestCase
from cl.users.factories import UserFactory

NOW = datetime(2026, 12, 11, 23, 30, tzinfo=UTC)
ALL_STATUSES = [status for status, _ in PROCESSING_STATUS.NAMES]
FINISHED_STATUSES = {
    PROCESSING_STATUS.SUCCESSFUL,
    PROCESSING_STATUS.INVALID_CONTENT,
}


class PurgeRecapEmailDestinationsTest(TestCase):
    """Check which queue items get their @recap.email addresses blanked."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the court and uploader shared by every queue item."""
        cls.court = CourtFactory()
        cls.uploader = UserFactory()

    def make_item(
        self, age: timedelta, status: int, **kwargs: Any
    ) -> EmailProcessingQueue:
        """Create a queue item last modified ``age`` before ``NOW``."""
        with time_machine.travel(NOW - age, tick=False):
            return EmailProcessingQueueFactory(
                court=self.court,
                uploader=self.uploader,
                status=status,
                **kwargs,
            )

    def make_items_by_status(
        self, age: timedelta
    ) -> dict[int, EmailProcessingQueue]:
        """Create one queue item per status, all last modified ``age`` ago."""
        return {status: self.make_item(age, status) for status in ALL_STATUSES}

    def purge(self, **kwargs: Any) -> int:
        """Run the purge at ``NOW`` with the command's defaults."""
        options: dict[str, Any] = {
            "backfill": False,
            "stale_days": 30,
            "lookback_days": 2,
            "batch_size": 5_000,
        }
        options.update(kwargs)
        with time_machine.travel(NOW, tick=False):
            return purge_recap_email_destinations(**options)

    def assert_blanked(
        self, item: EmailProcessingQueue, blanked: bool
    ) -> None:
        """Assert whether the item's addresses were blanked."""
        item.refresh_from_db()
        if blanked:
            self.assertEqual(item.destination_emails, [])
        else:
            self.assertNotEqual(item.destination_emails, [])

    def test_recent_items_only_finished_statuses(self) -> None:
        """Only recent items that finished processing are blanked.

        Queued, in-progress and retrying items still need the addresses, and
        failed items are kept for reprocessing.
        """
        items = self.make_items_by_status(timedelta(hours=1))

        for backfill in (False, True):
            with self.subTest(backfill=backfill):
                count = self.purge(backfill=backfill)
                self.assertEqual(count, 0 if backfill else 2)
                for status, item in items.items():
                    with self.subTest(status=status):
                        self.assert_blanked(item, status in FINISHED_STATUSES)

    def test_stale_items_any_status(self) -> None:
        """Items of any status are blanked once unchanged for stale_days."""
        stale_items = self.make_items_by_status(timedelta(days=31))
        fresh_items = self.make_items_by_status(timedelta(days=29))

        count = self.purge()

        self.assertEqual(count, len(ALL_STATUSES))
        for status in ALL_STATUSES:
            with self.subTest(status=status):
                self.assert_blanked(stale_items[status], True)
                # Outside the daily window, so not even finished ones yet.
                self.assert_blanked(fresh_items[status], False)

        count = self.purge(backfill=True)

        self.assertEqual(count, len(FINISHED_STATUSES))
        for status in ALL_STATUSES:
            with self.subTest(status=status, backfill=True):
                self.assert_blanked(
                    fresh_items[status], status in FINISHED_STATUSES
                )

    def test_daily_run_skips_items_outside_window(self) -> None:
        """A daily run only covers its lookback window; a backfill covers all."""
        old_finished = self.make_item(
            timedelta(days=3), PROCESSING_STATUS.SUCCESSFUL
        )
        old_stale = self.make_item(
            timedelta(days=35), PROCESSING_STATUS.FAILED
        )

        self.assertEqual(self.purge(), 0)
        self.assert_blanked(old_finished, False)
        self.assert_blanked(old_stale, False)

        self.assertEqual(self.purge(lookback_days=4), 1)
        self.assert_blanked(old_finished, True)
        self.assert_blanked(old_stale, False)

        self.assertEqual(self.purge(backfill=True), 1)
        self.assert_blanked(old_stale, True)

    def test_every_source_is_blanked(self) -> None:
        """PACER, state and SCOTUS items are all blanked."""
        for source, _ in EmailSource.NAMES:
            with self.subTest(source=source):
                item = self.make_item(
                    timedelta(hours=1),
                    PROCESSING_STATUS.SUCCESSFUL,
                    source=source,
                )
                self.assertEqual(self.purge(), 1)
                self.assert_blanked(item, True)

    def test_small_batches_cover_pk_gaps(self) -> None:
        """Every item is blanked when PK ranges are smaller than the gaps."""
        items = [
            self.make_item(timedelta(hours=1), PROCESSING_STATUS.SUCCESSFUL)
            for _ in range(7)
        ]
        for item in items[1:5]:
            item.delete()
        remaining = [items[0], *items[5:]]

        self.assertEqual(self.purge(batch_size=2), len(remaining))
        for item in remaining:
            with self.subTest(pk=item.pk):
                self.assert_blanked(item, True)

    def test_purge_is_idempotent_and_keeps_date_modified(self) -> None:
        """A second run blanks nothing, and blanking keeps date_modified."""
        item = self.make_item(timedelta(hours=1), PROCESSING_STATUS.SUCCESSFUL)
        date_modified = item.date_modified

        self.assertEqual(self.purge(), 1)
        self.assertEqual(self.purge(), 0)

        item.refresh_from_db()
        self.assertEqual(item.destination_emails, [])
        self.assertEqual(item.date_modified, date_modified)

    def test_dry_run_counts_without_writing(self) -> None:
        """A dry run returns the count and leaves the addresses in place."""
        finished = self.make_item(
            timedelta(hours=1), PROCESSING_STATUS.INVALID_CONTENT
        )
        stale = self.make_item(
            timedelta(days=31), PROCESSING_STATUS.IN_PROGRESS
        )

        self.assertEqual(self.purge(dry_run=True), 2)
        self.assert_blanked(finished, False)
        self.assert_blanked(stale, False)

    def test_command_modes(self) -> None:
        """The command blanks in daily and backfill modes, and checks options."""
        recent = self.make_item(
            timedelta(hours=1), PROCESSING_STATUS.SUCCESSFUL
        )
        old = self.make_item(timedelta(days=10), PROCESSING_STATUS.SUCCESSFUL)

        with time_machine.travel(NOW, tick=False):
            call_command("purge_recap_email_destinations")
        self.assert_blanked(recent, True)
        self.assert_blanked(old, False)

        with time_machine.travel(NOW, tick=False):
            call_command("purge_recap_email_destinations", "--backfill")
        self.assert_blanked(old, True)

        # A one-day stale window could blank an item still in Celery's queue.
        for option, value in (
            ("--stale-days", "1"),
            ("--lookback-days", "0"),
            ("--batch-size", "0"),
        ):
            with self.subTest(option=option):
                with self.assertRaises(CommandError):
                    call_command(
                        "purge_recap_email_destinations", option, value
                    )

        with time_machine.travel(NOW, tick=False):
            call_command("purge_recap_email_destinations", "--stale-days", "2")
