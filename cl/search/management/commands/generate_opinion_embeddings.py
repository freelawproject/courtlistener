"""Queue tasks to generate opinion text embeddings and save them to S3."""

from contextlib import ExitStack
from itertools import batched, islice
from pathlib import Path
from typing import Any
lazy from argparse import ArgumentParser
lazy from collections.abc import Iterator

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
from cl.search.tasks import create_opinion_text_embeddings, save_embeddings

# How many IDs of an IDs file go into each database query.
IDS_QUERY_CHUNK_SIZE = 5000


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
    key = f"{SEARCH_TYPES.OPINION}_inception_embedding:log"
    if not ids_file:
        return key
    return f"{key}:{get_ids_file_checkpoint_suffix(ids_file)}"


class Command(VerboseCommand):
    """Queue embedding generation for opinions in batches limited by token count."""

    help = "Gets text embeddings for opinions and stores them in S3."

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the command with no throttle."""
        super().__init__(*args, **kwargs)
        self.throttle: CeleryThrottle

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add the database, token, start, resume, count, queue, throttle, device, and opinion ID options."""
        parser.add_argument(
            "--database",
            type=str,
            default="default",
            help="Let the user decide which DB name to use",
        )
        parser.add_argument(
            "--token-count",
            type=int,
            help="How many tokens per batch.",
            required=True,
        )
        parser.add_argument(
            "--start-id",
            type=int,
            default=0,
            help="Which opinion ID should we start with, in case it crashes? "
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
            "--embedding-queue",
            type=str,
            default="batch1",
            help="Which celery queue to use for embedding.",
        )
        parser.add_argument(
            "--upload-queue",
            type=str,
            default="batch1",
            help="which celery queue to use for uploading to S3.",
        )
        parser.add_argument(
            "--throttle-min-items",
            type=int,
            default=5,
            help="The celery throttle min items.",
        )
        parser.add_argument(
            "--device",
            type=str,
            choices=["cpu", "gpu"],
            default="gpu",
            help="Which device to use for running the Inception service (CPU or GPU).",
        )
        parser.add_argument(
            "--opinion-ids",
            nargs="+",
            type=int,
            help="""The Opinion ids to process.
            May be more than one. If this argument is used,
            other filters will be ignored""",
        )
        parser.add_argument(
            "--opinion-ids-file",
            type=str,
            help="The path of a local file with the Opinion ids to process, "
            "one per line. Unlike --opinion-ids, it can hold hundreds of "
            "thousands of ids and it can be resumed with --start-id or "
            "--auto-resume. The file is lost if the pod is terminated, so "
            "run the command in a pod that isn't killed regularly.",
        )

        parser.add_argument(
            "--max-batch-opinions",
            type=int,
            help="The maximum number of opinions per batch, whatever their "
            "token count. Use it so batches of short opinions don't exceed "
            "the Inception service's MAX_BATCH_SIZE. Lower it too if a "
            "batch keeps failing in the service.",
        )
        parser.add_argument(
            "--too-long-ids-file",
            type=str,
            help="The path of a local file where the ids of the opinions "
            "skipped for exceeding --token-count are appended, one per "
            "line, to compute them separately. Until they are computed, "
            "exclude them too when looking for missing embeddings.",
        )
        parser.add_argument(
            "--too-short-ids-file",
            type=str,
            help="The path of a local file where the ids of the opinions "
            "skipped for being under MIN_OPINION_SIZE are appended, one per "
            "line, to exclude them when looking for missing embeddings.",
        )

    def send_batch(
        self,
        batch: list[int],
        embedding_queue: str,
        upload_queue: str,
        database: str,
        device: str,
    ) -> None:
        """Send a batch of items for embedding creation and saving to S3.

        Args:
            batch: A list of Opinion IDs representing the batch to process.
            embedding_queue: The name of the queue to process the embedding task.
            upload_queue: The name of the queue to process the saving task.
            database: The database to be used during processing.
            device: The device to run the embedding model on.
        """
        self.throttle.maybe_wait()
        chain(
            create_opinion_text_embeddings.si(batch, database, device).set(
                queue=embedding_queue
            ),
            save_embeddings.s().set(queue=upload_queue),
        ).apply_async()

    @staticmethod
    def get_opinions(
        database: str,
        start_id: int,
        count: int | None,
        opinion_ids: list[int] | None,
    ) -> tuple[int, Iterator[Opinion]]:
        """Get the opinions to embed, in ID order, with their best text.

        Opinions that are versions of another opinion are left out.

        Args:
            database: The database to read the opinions from.
            start_id: The first opinion ID to process. Only used when
                `opinion_ids` is None.
            count: The maximum number of opinions to process, if any.
            opinion_ids: The IDs to process, in ascending order. If None,
                all the opinions from `start_id` are processed.

        Returns:
            A two-tuple: how many opinions to expect, and an iterator over
            them. For `opinion_ids`, the first is the number of IDs, which
            is more than the opinions found if some IDs are missing from
            the database or are versions.
        """
        opinions = (
            Opinion.objects.using(database)
            .filter(main_version__isnull=True)
            .order_by("pk")
        )
        if opinion_ids is None:
            opinions = opinions.filter(id__gte=start_id)
            opinions_with_best_text = opinions.with_best_text()
            if count is not None:
                opinions = opinions[:count]
                opinions_with_best_text = opinions_with_best_text[:count]
            logger.info("Getting count of opinions to process.")
            total = opinions.count()
            logger.info("Count finished.")
            return total, opinions_with_best_text.iterator(chunk_size=1000)

        def iterate_in_chunks() -> Iterator[Opinion]:
            """Query the IDs a chunk at a time.

            A single query can't take hundreds of thousands of IDs.
            """
            for ids_chunk in batched(opinion_ids, IDS_QUERY_CHUNK_SIZE):
                yield from (
                    opinions.filter(id__in=ids_chunk)
                    .with_best_text()
                    .iterator(chunk_size=1000)
                )

        if count is None:
            return len(opinion_ids), iterate_in_chunks()
        # The limit applies to the opinions found, not to the IDs: IDs that
        # are missing or are versions don't use it up.
        return min(count, len(opinion_ids)), islice(iterate_in_chunks(), count)

    def handle(self, *args: Any, **options: Any) -> None:
        """Queue embedding of the selected opinions in batches under the token limit.

        Opinions that aren't versions of another opinion are selected by ID,
        from an IDs file, or from ``--start-id``. Opinions shorter than
        ``MIN_OPINION_SIZE`` tokens are skipped, and opinions over the token
        limit are logged and skipped. The IDs of both are also appended to
        ``--too-short-ids-file`` and ``--too-long-ids-file`` if given.

        The checkpoint that ``--auto-resume`` reads is saved each time a
        batch is sent, and it points to the first opinion that hasn't been
        sent. Runs over ``--opinion-ids`` save no checkpoint.

        Raises:
            CommandError: If both ``--opinion-ids`` and
                ``--opinion-ids-file`` are given, or the IDs file is missing
                or invalid.
        """
        embedding_queue = options["embedding_queue"]
        upload_queue = options["upload_queue"]
        database = options["database"]
        token_count_limit = options["token_count"]
        count = options.get("count", None)
        auto_resume = options["auto_resume"]
        min_opinion_size = settings.MIN_OPINION_SIZE
        start_id = options["start_id"]
        throttle_min_items = options["throttle_min_items"]
        device = options["device"]
        ids_file = options["opinion_ids_file"]
        max_batch_opinions = options["max_batch_opinions"]
        self.throttle = CeleryThrottle(
            queue_name=embedding_queue, min_items=throttle_min_items
        )

        if options["opinion_ids"] and ids_file:
            raise CommandError(
                "Use either --opinion-ids or --opinion-ids-file, not both."
            )
        if max_batch_opinions is not None and max_batch_opinions < 1:
            raise CommandError("--max-batch-opinions must be at least 1.")

        checkpoint_key: str | None = None
        opinion_ids: list[int] | None = None
        if options["opinion_ids"]:
            opinion_ids = sorted(set(options["opinion_ids"]))
        else:
            # Read the file first, so a missing one is reported as such.
            file_ids = read_ids_file(ids_file) if ids_file else None
            checkpoint_key = compose_redis_key(ids_file)
            if auto_resume:
                start_id = get_last_parent_document_id_processed(
                    checkpoint_key
                )
                self.stdout.write(
                    f"Auto-resume enabled starting embedding from ID: {start_id}."
                )
            if file_ids is not None:
                opinion_ids = [
                    opinion_id
                    for opinion_id in file_ids
                    if opinion_id >= start_id
                ]
                if file_ids and not opinion_ids:
                    logger.warning(
                        "All the IDs in %s are below the starting ID %s. "
                        "Nothing to do.",
                        ids_file,
                        start_id,
                    )

        total, opinions = self.get_opinions(
            database, start_id, count, opinion_ids
        )
        current_batch: list[int] = []
        current_batch_size = 0
        processed_count = 0
        last_opinion_id: int | None = None
        with ExitStack() as stack:
            # Append, so a resumed run adds to what earlier runs skipped.
            # Line buffering puts each ID on disk before the checkpoint can
            # move past it; a terminated pod doesn't flush open files.
            too_long_file, too_short_file = (
                stack.enter_context(
                    Path(path).open("a", buffering=1, encoding="utf-8")
                )
                if path
                else None
                for path in (
                    options["too_long_ids_file"],
                    options["too_short_ids_file"],
                )
            )
            for opinion in opinions:
                opinion_id = last_opinion_id = opinion.pk
                processed_count += 1
                if not processed_count % 1000:
                    logger.info(
                        "Processed %s/%s, (%s), last ID requested for embedding: %s",
                        processed_count,
                        total,
                        f"{processed_count * 1.0 / total:.0%}",
                        opinion_id,
                    )
                token_count = opinion.token_count
                if token_count < min_opinion_size:
                    if too_short_file:
                        too_short_file.write(f"{opinion_id}\n")
                    continue
                if token_count > token_count_limit:
                    # Log documents that individually exceed the batch size.
                    logger.error(
                        "The opinion ID:%s exceeds the batch size limit.",
                        opinion_id,
                    )
                    if too_long_file:
                        too_long_file.write(f"{opinion_id}\n")
                    continue
                # Check if adding this opinion would exceed the batch size.
                batch_is_full = (
                    max_batch_opinions is not None
                    and len(current_batch) >= max_batch_opinions
                )
                if (
                    batch_is_full
                    or current_batch_size + token_count > token_count_limit
                ):
                    # Send the current batch since adding this opinion would break the limit.
                    self.send_batch(
                        current_batch,
                        embedding_queue,
                        upload_queue,
                        database,
                        device,
                    )
                    current_batch = []
                    current_batch_size = 0
                    if checkpoint_key:
                        # This opinion is the first one that hasn't been sent.
                        # Checkpointing an opinion of a batch that is still
                        # being filled would make a resumed run skip the
                        # opinions before it in that batch.
                        log_last_document_indexed(opinion_id, checkpoint_key)

                current_batch.append(opinion_id)
                current_batch_size += token_count

        # Send any remainder
        if current_batch:
            self.send_batch(
                current_batch, embedding_queue, upload_queue, database, device
            )
        if checkpoint_key and last_opinion_id is not None:
            log_last_document_indexed(last_opinion_id + 1, checkpoint_key)

        logger.info(
            "Successfully requested for embedding %s items from pk %s.",
            processed_count,
            start_id,
        )
