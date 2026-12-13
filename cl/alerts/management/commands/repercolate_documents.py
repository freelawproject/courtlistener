"""Re-run search alert percolation for documents created in a time window."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.db.models import QuerySet

from cl.lib.argparse_types import valid_date_time
from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import VerboseCommand, logger
from cl.search.cluster_sources import ClusterSources
from cl.search.documents import (
    DocketDocument,
    ESRECAPDocument,
    OpinionDocument,
)
from cl.search.models import Docket, Opinion, RECAPDocument, SCOTUSDocument
from cl.search.tasks import percolate_document
from cl.search.types import ESDocumentType, ESModelType


@dataclass(frozen=True)
class PercolationTarget:
    """A kind of document whose search alerts can be percolated again.

    Attributes:
        es_doc_class: The ES document class used to prepare the document.
        queryset: Builds the documents created in ``[start, end)`` that would
            normally have been percolated.
    """

    es_doc_class: type[ESDocumentType]
    queryset: Callable[[datetime, datetime], QuerySet]


def _dockets(start: datetime, end: datetime) -> QuerySet[Docket]:
    """Return the dockets created in the window."""
    return Docket.objects.filter(date_created__gte=start, date_created__lt=end)


def _recap_documents(
    start: datetime, end: datetime
) -> QuerySet[RECAPDocument]:
    """Return the unsealed RECAP documents created in the window."""
    return RECAPDocument.objects.filter(
        date_created__gte=start, date_created__lt=end
    ).exclude(is_sealed=True)


def _scotus_documents(
    start: datetime, end: datetime
) -> QuerySet[SCOTUSDocument]:
    """Return the SCOTUS documents created in the window."""
    return SCOTUSDocument.objects.filter(
        date_created__gte=start, date_created__lt=end
    )


def _scraped_opinions(start: datetime, end: datetime) -> QuerySet[Opinion]:
    """Return the scraped opinions created in the window.

    Only opinions scraped from court websites are percolated in normal
    operation; bulk imports such as scans or Harvard are not, and must not
    start alerting users about old cases here.
    """
    return Opinion.objects.filter(
        date_created__gte=start,
        date_created__lt=end,
        cluster__source__contains=ClusterSources.COURT_WEBSITE,
    )


# Audio is left out on purpose: its alert hits aren't recorded in the Redis
# alert-hit sets, so percolating it again would send duplicate alerts.
TARGETS: dict[str, PercolationTarget] = {
    "docket": PercolationTarget(DocketDocument, _dockets),
    "recap-document": PercolationTarget(ESRECAPDocument, _recap_documents),
    "scotus-document": PercolationTarget(ESRECAPDocument, _scotus_documents),
    "opinion": PercolationTarget(OpinionDocument, _scraped_opinions),
}


def repercolate(
    target: PercolationTarget,
    start: datetime,
    end: datetime,
    throttle: CeleryThrottle,
) -> int:
    """Queue search alert percolation for every document of a target in a window.

    Users who already got an alert for a document won't get it again: the
    alert-hit sets in Redis are checked before an alert is sent or scheduled.
    Alerts recovered this way are sent late, at the alert's usual rate.

    Args:
        target: The kind of document to percolate.
        start: Include documents created at or after this time.
        end: Include documents created before this time.
        throttle: Limits how far ahead of the search alerts queue we get.

    Returns:
        The number of documents queued.
    """
    count = 0
    instance: ESModelType
    for count, instance in enumerate(
        target.queryset(start, end).order_by("pk").iterator(), start=1
    ):
        throttle.maybe_wait()
        percolate_document(target.es_doc_class, instance.pk, instance)
        if not count % 1000:
            logger.info("Queued %d documents.", count)
    return count


class Command(VerboseCommand):
    """Percolate documents again so their missed search alerts are sent."""

    help = (
        "Percolate documents created in a time window against search "
        "alerts again. Use it after an Elasticsearch outage: a document is "
        "only percolated when it's first indexed, so documents whose "
        "percolation failed never trigger alerts. Users who already got an "
        "alert for a document won't get it twice."
    )

    def add_arguments(self, parser) -> None:
        """Add the window, document type, throttle and dry-run arguments."""
        parser.add_argument(
            "--start",
            type=valid_date_time,
            required=True,
            help="Include documents created at or after this time. Naive "
            "times are UTC.",
        )
        parser.add_argument(
            "--end",
            type=valid_date_time,
            required=True,
            help="Include documents created before this time. Naive times "
            "are UTC.",
        )
        parser.add_argument(
            "--types",
            nargs="+",
            choices=list(TARGETS),
            default=list(TARGETS),
            help="Which kinds of documents to percolate. Default: all.",
        )
        parser.add_argument(
            "--queue-min-items",
            type=int,
            default=50,
            help="Keep the search alerts queue between this many and twice "
            "this many tasks.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Count the documents that would be percolated, without "
            "queuing anything.",
        )

    def handle(self, *args, **options) -> None:
        """Queue percolation for each requested document type in the window."""
        super().handle(*args, **options)
        start: datetime = options["start"]
        end: datetime = options["end"]
        if start >= end:
            logger.error("--start must be before --end.")
            return

        throttle = CeleryThrottle(
            queue_name=settings.CELERY_SEARCH_ALERTS_QUEUE,
            min_items=options["queue_min_items"],
        )
        for name in options["types"]:
            target = TARGETS[name]
            if options["dry_run"]:
                logger.info(
                    "Would percolate %d %s(s) created in [%s, %s).",
                    target.queryset(start, end).count(),
                    name,
                    start.isoformat(),
                    end.isoformat(),
                )
                continue
            queued = repercolate(target, start, end, throttle)
            logger.info(
                "Queued %d %s(s) created in [%s, %s).",
                queued,
                name,
                start.isoformat(),
                end.isoformat(),
            )
