"""Queue tasks to index opinion embeddings from S3 into Elasticsearch."""

import csv
import re
import time
from pathlib import Path
from typing import Any
lazy from argparse import ArgumentParser

from celery import chain
from django.conf import settings
from django.core.management import CommandError

from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import (
    VerboseCommand,
    get_ids_file_checkpoint_suffix,
    logger,
    read_ids_file,
)
from cl.lib.indexing_utils import (
    get_last_parent_document_id_processed,
    log_last_document_indexed,
)
from cl.search.models import SEARCH_TYPES, Opinion
from cl.search.tasks import index_embeddings, retrieve_embeddings


def compose_redis_key(ids_file: str | None = None) -> str:
    """Compose the Redis key where a run's checkpoint is stored.

    Args:
        ids_file: The path of the run's IDs file, if it has one; it must
            exist. Runs over an IDs file get a key of their own, made of
            the file's name and a hash of its contents, so they don't
            share a checkpoint with any run over other IDs.

    Returns:
        A Redis key as a string.
    """
    key = f"{SEARCH_TYPES.OPINION}_embedding_indexing:log"
    if not ids_file:
        return key
    return f"{key}:{get_ids_file_checkpoint_suffix(ids_file)}"


class Command(VerboseCommand):
    """Queue embedding indexing for opinions from the database, an IDs file, or an S3 inventory CSV."""

    help = "Retrieve opinion embeddings from S3 and index them into ES."

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the command with no throttle or queues set yet."""
        super().__init__(*args, **kwargs)
        self.throttle: CeleryThrottle
        self.retrieval_queue: str
        self.indexing_queue: str
        self.checkpoint_key: str
        self.batch_size: int
        self.delay: float

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add the batch, start, resume, count, queue, throttle, inventory, IDs file, and delay options."""
        parser.add_argument(
            "--batch-size",
            type=int,
            help="How many embeddings to index per batch.",
            required=True,
        )
        parser.add_argument(
            "--start-id",
            type=int,
            default=0,
            help="Which opinion ID or CSV row should we start with, in case it crashes? "
            "With --opinion-ids-file, the IDs below it are skipped.",
        )
        parser.add_argument(
            "--auto-resume",
            action="store_true",
            default=False,
            help="Auto resume the command using the last document_id logged in Redis. "
            "If --start-id is provided, it'll be ignored. A run over "
            "--opinion-ids-file resumes from its own checkpoint, which is "
            "stored under the file's name and a hash of its contents.",
        )
        parser.add_argument(
            "--count",
            type=int,
            help="The number of opinions to process.",
        )
        parser.add_argument(
            "--indexing-queue",
            type=str,
            default="batch1",
            help="Which celery queue to use for embeddings indexing.",
        )
        parser.add_argument(
            "--retrieval-queue",
            type=str,
            default="batch1",
            help="Which celery queue to use for S3 retrieval.",
        )
        parser.add_argument(
            "--throttle-min-items",
            type=int,
            default=5,
            help="The celery throttle min items.",
        )
        parser.add_argument(
            "--inventory-file",
            type=str,
            help="Path to the inventory CSV relative to MEDIA_ROOT.",
        )
        parser.add_argument(
            "--inventory-rows",
            type=int,
            help="The number of rows in the inventory file.",
        )
        parser.add_argument(
            "--opinion-ids-file",
            type=str,
            help="The path of a local file with the Opinion ids to index, "
            "one per line. The file is lost if the pod is terminated, so "
            "run the command in a pod that isn't killed regularly.",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=1.0,
            help="How long to wait between scheduled tasks.",
        )

    def maybe_schedule_chunk(
        self,
        chunk: list[int],
        processed_count: int,
        count: int,
        resume_from: int,
    ) -> None:
        """Schedule a chunk of IDs for embedding retrieval and indexing if the batch is ready.

        The checkpoint that ``--auto-resume`` reads is saved here, once the
        chunk is scheduled, so a resumed run never skips IDs that were
        still waiting in a chunk.

        Args:
            chunk: List of opinion IDs to be processed in the current batch.
            processed_count: Number of items processed so far.
            count: Total number of items to process.
            resume_from: The opinion ID or CSV row that a resumed run
                should start with if this chunk is scheduled.
        """
        last_item = count == processed_count
        if processed_count % self.batch_size != 0 and not last_item:
            return

        self.throttle.maybe_wait()
        chain(
            retrieve_embeddings.si(chunk).set(queue=self.retrieval_queue),
            index_embeddings.s().set(queue=self.indexing_queue),
        ).apply_async()
        chunk.clear()
        log_last_document_indexed(resume_from, self.checkpoint_key)
        time.sleep(self.delay)

    @staticmethod
    def maybe_log_progress(
        processed_count: int, opinion_id: int, total: int
    ) -> None:
        """Log progress during indexing every 1000 items.

        Args:
            processed_count: Number of items processed so far.
            opinion_id: The last opinion ID processed.
            total: Total number of items to process.
        """
        if processed_count % 1000 == 0:
            logger.info(
                "Processed %s/%s, (%s), last ID/row requested for embeddings indexing: %s",
                processed_count,
                total,
                f"{processed_count * 1.0 / total:.0%}",
                opinion_id,
            )

    def handle(self, *args: Any, **options: Any) -> None:
        """Queue embedding indexing in chunks for the selected opinions.

        Opinion IDs come from the IDs file or the inventory CSV's rows if
        one is given, otherwise from the database. All three start at
        ``--start-id``, or at the checkpoint when auto-resuming.

        Raises:
            CommandError: If an inventory file is given without
                ``--inventory-rows`` or doesn't exist, if the IDs file is
                missing or invalid, or if both files are given.
        """
        self.retrieval_queue = options["retrieval_queue"]
        self.indexing_queue = options["indexing_queue"]
        self.batch_size = options["batch_size"]
        self.delay = options["delay"]
        count = options["count"]
        auto_resume = options["auto_resume"]
        start_id = options["start_id"]
        throttle_min_items = options["throttle_min_items"]
        inventory_file = options.get("inventory_file")
        inventory_rows = options.get("inventory_rows")
        ids_file = options.get("opinion_ids_file")

        if inventory_file and ids_file:
            raise CommandError(
                "Use either --inventory-file or --opinion-ids-file, not both."
            )
        # Read the file first, so a missing one is reported as such.
        file_ids = read_ids_file(ids_file) if ids_file else None
        self.checkpoint_key = compose_redis_key(ids_file)

        if inventory_file and not inventory_rows:
            raise CommandError(
                "--inventory-rows is required when using --inventory-file."
            )

        self.throttle = CeleryThrottle(
            queue_name=self.indexing_queue, min_items=throttle_min_items
        )
        if auto_resume:
            start_id = get_last_parent_document_id_processed(
                self.checkpoint_key
            )
            self.stdout.write(
                f"Auto-resume enabled starting embeddings indexing from ID: {start_id}."
            )

        chunk: list[int] = []
        processed_count = 0
        if file_ids is not None:
            opinion_ids = [
                opinion_id for opinion_id in file_ids if opinion_id >= start_id
            ]
            if file_ids and not opinion_ids:
                logger.warning(
                    "All the IDs in %s are below the starting ID %s. "
                    "Nothing to do.",
                    ids_file,
                    start_id,
                )
            if count is not None:
                opinion_ids = opinion_ids[:count]
            count = len(opinion_ids)
            for opinion_id in opinion_ids:
                chunk.append(opinion_id)
                processed_count += 1
                self.maybe_schedule_chunk(
                    chunk, processed_count, count, opinion_id + 1
                )
                self.maybe_log_progress(processed_count, opinion_id, count)
        elif inventory_file:
            count = inventory_rows - start_id
            id_pattern = re.compile(r"/(\d+)\.json$")
            media_path = Path(settings.MEDIA_ROOT) / inventory_file
            if not media_path.exists():
                raise CommandError(f"CSV file not found: {media_path}")
            with media_path.open(newline="", encoding="utf-8") as csvfile:
                reader = csv.reader(csvfile)
                for idx, row in enumerate(reader):
                    if idx < start_id:
                        # Skip the rows before the starting one.
                        continue
                    opinion_id_match = id_pattern.search(row[1])
                    opinion_id = int(opinion_id_match.group(1))
                    chunk.append(opinion_id)
                    processed_count += 1
                    self.maybe_schedule_chunk(
                        chunk, processed_count, count, idx + 1
                    )
                    self.maybe_log_progress(processed_count, idx, count)
        else:
            # Process opinions from DB.
            opinions = Opinion.objects.filter(id__gte=start_id).order_by("pk")
            # Limit opinions to retrieve if count was provided.
            opinions_to_process = (
                opinions[:count] if count is not None else opinions
            )
            count = opinions_to_process.count()
            for opinion in opinions_to_process.iterator():
                opinion_id = opinion.pk
                chunk.append(opinion_id)
                processed_count += 1
                self.maybe_schedule_chunk(
                    chunk, processed_count, count, opinion_id + 1
                )
                self.maybe_log_progress(processed_count, opinion_id, count)

        logger.info(
            "Successfully requested for embeddings indexing %s items from pk %s.",
            processed_count,
            start_id,
        )
