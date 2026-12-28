"""Re-run the case-name extraction over existing RECAP-sourced clusters."""

from datetime import date
from typing import Any
lazy from collections.abc import Iterable

from django.conf import settings
from django.db.models import Exists, OuterRef, QuerySet
lazy from django.core.management.base import CommandParser

from cl.corpus_importer.tasks import extract_case_name_from_recap_captions
from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import CommandError, VerboseCommand, logger
from cl.search.cluster_sources import ClusterSources
from cl.search.models import Opinion, OpinionCluster

# How often progress is logged while queueing.
LOG_EVERY = 1000
# Clusters created from a RECAP document and nothing else. Clusters that
# later had a scraped opinion merged in ("GS") are left out: their first
# opinion may not be the RECAP document (courtlistener#8591).
DEFAULT_SOURCES = [ClusterSources.RECAP]


def pool_queryset(
    sources: list[str],
    created_after: date | None = None,
    created_before: date | None = None,
    start_id: int | None = None,
    end_id: int | None = None,
    db_connection: str = "default",
) -> QuerySet[OpinionCluster]:
    """Select the clusters the backfill runs over, in id order.

    A cluster is in the pool when its source is one of ``sources`` and at
    least one of its opinions has extracted text, which is what the
    extraction task needs. The date and id bounds narrow the pool; each is
    optional.

    :param sources: Cluster source codes to include.
    :param created_after: Keep clusters created on or after this date.
    :param created_before: Keep clusters created before this date.
    :param start_id: Keep clusters with this id or a greater one.
    :param end_id: Keep clusters with this id or a smaller one.
    :param db_connection: Database alias to select from.
    :return: The clusters, ordered by id, with only the id loaded.
    """
    has_text = Opinion.objects.filter(cluster_id=OuterRef("pk")).exclude(
        plain_text=""
    )
    clusters = (
        OpinionCluster.objects.using(db_connection)
        .filter(source__in=sources)
        .filter(Exists(has_text))
    )
    if created_after:
        clusters = clusters.filter(date_created__date__gte=created_after)
    if created_before:
        clusters = clusters.filter(date_created__date__lt=created_before)
    if start_id is not None:
        clusters = clusters.filter(id__gte=start_id)
    if end_id is not None:
        clusters = clusters.filter(id__lte=end_id)
    return clusters.only("id").order_by("id")


class Command(VerboseCommand):
    """Queue the case-name extraction task for existing RECAP clusters.

    A run queues one task per cluster of the pool, in id order, and logs
    the last id it queued; pass that id plus one as ``--start-id`` to
    continue a stopped run. The command needs a range of ids, a range of
    creation dates, a ``--limit`` or ``--all``, so that a bare call cannot
    queue the whole pool by accident.
    """

    help = (
        "Re-run the LLM case-name extraction over existing RECAP-sourced "
        "opinion clusters (courtlistener#8591)."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the pool filters and the queue settings."""
        parser.add_argument(
            "--all",
            action="store_true",
            default=False,
            help="Queue the whole pool. Required when no bound is given.",
        )
        parser.add_argument(
            "--sources",
            nargs="+",
            default=DEFAULT_SOURCES,
            help="Cluster source codes to include. Default: RECAP only.",
        )
        parser.add_argument(
            "--created-after",
            type=date.fromisoformat,
            help="Only clusters created on or after this date (ISO-8601).",
        )
        parser.add_argument(
            "--created-before",
            type=date.fromisoformat,
            help="Only clusters created before this date (ISO-8601).",
        )
        parser.add_argument(
            "--start-id",
            type=int,
            help=(
                "First cluster id to include. To continue a stopped run, "
                "pass the last id it logged, plus one."
            ),
        )
        parser.add_argument(
            "--end-id", type=int, help="Last cluster id to include."
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Queue at most this many clusters. 0: no limit.",
        )
        parser.add_argument(
            "--queue",
            default="batch1",
            help="The Celery queue the extraction tasks go to.",
        )
        parser.add_argument(
            "--throttle-min-items",
            type=int,
            default=50,
            help="Keep about this many tasks waiting in the queue.",
        )
        parser.add_argument(
            "--use-replica",
            action="store_true",
            default=False,
            help="Select the pool from the replica database.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Select the pool and queue it.

        Raises:
            CommandError: When neither a bound nor ``--all`` is given, when
                ``--limit`` or ``--throttle-min-items`` is negative, or when
                the replica is requested but not configured.
        """
        super().handle(*args, **options)
        for name in ("limit", "throttle_min_items"):
            if options[name] < 0:
                raise CommandError(
                    f"--{name.replace('_', '-')} cannot be negative."
                )
        has_bound = any(
            options[name] is not None
            for name in (
                "created_after",
                "created_before",
                "start_id",
                "end_id",
            )
        )
        if not (has_bound or options["limit"] or options["all"]):
            raise CommandError(
                "Specify a range of ids, a range of creation dates, a "
                "--limit, or --all."
            )
        db_connection = "default"
        if options["use_replica"]:
            if "replica" not in settings.DATABASES:
                raise CommandError("No replica database is configured.")
            db_connection = "replica"

        clusters = pool_queryset(
            options["sources"],
            options["created_after"],
            options["created_before"],
            options["start_id"],
            options["end_id"],
            db_connection,
        )
        throttle = CeleryThrottle(
            queue_name=options["queue"],
            min_items=options["throttle_min_items"],
        )
        ids = clusters.values_list("id", flat=True)
        if options["limit"]:
            ids = ids[: options["limit"]]
        self.queue(ids.iterator(chunk_size=1000), options["queue"], throttle)

    def queue(
        self, ids: Iterable[int], queue: str, throttle: CeleryThrottle
    ) -> None:
        """Queue one extraction task per cluster, behind the Celery throttle.

        The last id queued is logged as the run goes and when it ends, which
        is what a later run needs for ``--start-id``.

        :param ids: Cluster ids to queue, in ascending order.
        :param queue: The Celery queue to use.
        :param throttle: The throttle keeping the queue short.
        :return: None
        """
        queued = 0
        last_id = None
        for cluster_id in ids:
            throttle.maybe_wait()
            extract_case_name_from_recap_captions.apply_async(
                args=(cluster_id,), queue=queue
            )
            queued += 1
            last_id = cluster_id
            if queued % LOG_EVERY == 0:
                logger.info(
                    "Queued %s clusters, last id %s", queued, cluster_id
                )
        logger.info("Done: queued %s clusters, last id %s", queued, last_id)
