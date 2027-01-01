"""Clear dead Internet Archive links so that upload_to_ia sends the PDFs again."""

import time
from collections import Counter, defaultdict
from datetime import timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import unquote

import requests
from django.db.models import CharField, F, Func, Max, Q, QuerySet, Value
from django.utils.timezone import now
lazy from django.core.management.base import CommandParser

from cl.corpus_importer.tasks import ia_session
from cl.lib.command_utils import VerboseCommand, logger
from cl.search.models import RECAPDocument

# Number of consecutive RECAPDocument PKs to look at per query.
BATCH_SIZE = 10_000
# Seconds to wait before each item that is read from the Internet Archive.
PAUSE = 0.5
# The Archive queues uploads, so a new file isn't listed at once. Documents
# that changed more recently than this are left for a later run.
MIN_AGE = timedelta(days=7)


def file_name_of(field: str) -> Func:
    """Build the expression for the part of a path or URL after its last slash."""
    return Func(
        F(field),
        Value("^.*/"),
        Value(""),
        function="REGEXP_REPLACE",
        output_field=CharField(),
    )


def get_suspect_documents() -> QuerySet[RECAPDocument]:
    """Select the documents whose Internet Archive link may be dead.

    These have no ``date_upload``, and a link that either comes from the old
    import of RECAP's docket XML (the uploader never writes "www.") or names
    another file than ``filepath_local`` does. Many of the links work: this only
    limits how many items have to be read from the Archive. Documents that
    upload_to_ia can't send again are left out.

    No index covers this: always narrow it to a range of PKs.
    """
    return (
        RECAPDocument.objects.alias(
            ia_file_name=file_name_of("filepath_ia"),
            local_file_name=file_name_of("filepath_local"),
        )
        .filter(
            Q(filepath_ia__startswith="https://www.archive.org/")
            | ~Q(ia_file_name=F("local_file_name")),
            filepath_ia__regex="/download/[^/]+/.",
            date_upload=None,
            date_modified__lt=now() - MIN_AGE,
            is_available=True,
        )
        .exclude(filepath_local="")
    )


# Documents of one docket are often spread over a few batches.
@lru_cache(maxsize=1000)
def get_ia_file_names(identifier: str) -> frozenset[str]:
    """Read the names of the files in an item on the Internet Archive.

    Args:
        identifier: The identifier of the item, as in its URLs.

    Returns:
        The file names. Empty only if the item certainly doesn't exist.

    Raises:
        requests.RequestException: If the Archive can't be read. The session
            has retried overload and server errors by then.
        ValueError: If the answer doesn't tell which files there are.
    """
    time.sleep(PAUSE)
    item = ia_session.get_item(identifier)
    if item.files:
        return frozenset(file["name"] for file in item.files)
    # The answer for an unknown item is an empty object. Get a second opinion,
    # so that a fault at the Archive isn't taken for a missing item.
    if not item.exists and item.identifier_available():
        return frozenset()
    # For example, an item that the Archive has taken down ("dark").
    raise ValueError("The Internet Archive lists no files for this item.")


def clear_dead_ia_links(
    start_pk: int = 1, limit: int | None = None, dry_run: bool = False
) -> Counter[str]:
    """Clear links to files that aren't on the Internet Archive, in PK order.

    A link is kept if the Archive can't tell whether its file is there. The
    upload failure count is reset too, because upload_to_ia skips documents
    that failed three times. ``date_modified`` is bumped so that API clients
    see the change.

    Args:
        start_pk: The first PK to look at.
        limit: Stop after checking this many links. None means no limit.
        dry_run: Whether to only log the dead links.

    Returns:
        The number of links that were checked, dead and unknown.
    """
    counts = Counter(checked=0, dead=0, unknown=0)
    last_pk = RECAPDocument.objects.aggregate(last=Max("pk"))["last"] or 0
    while start_pk <= last_pk and counts["checked"] != limit:
        end_pk = start_pk + BATCH_SIZE
        remaining = None if limit is None else limit - counts["checked"]
        links = dict(
            get_suspect_documents()
            .filter(pk__gte=start_pk, pk__lt=end_pk)
            .order_by("pk")
            .values_list("pk", "filepath_ia")[:remaining]
        )
        start_pk = max(links) + 1 if len(links) == remaining else end_pk
        if not links:
            continue

        pks_by_item = defaultdict(list)
        for pk, link in links.items():
            pks_by_item[link.split("/download/")[1].split("/")[0]].append(pk)

        for identifier, pks in pks_by_item.items():
            counts["checked"] += len(pks)
            try:
                names = get_ia_file_names(identifier)
            except (requests.RequestException, KeyError, ValueError) as exc:
                counts["unknown"] += len(pks)
                logger.warning(
                    "Kept the links of documents %s: %s: %s",
                    pks,
                    identifier,
                    exc,
                )
                continue

            dead = {
                pk: links[pk]
                for pk in pks
                if unquote(links[pk].split(f"/{identifier}/", 1)[1])
                not in names
            }
            counts["dead"] += len(dead)
            for pk, link in dead.items():
                logger.info("Dead link of document %s: %s", pk, link)
            if dead and not dry_run:
                # Skip a document whose link was changed since it was read.
                RECAPDocument.objects.filter(
                    pk__in=dead, filepath_ia__in=dead.values()
                ).update(
                    filepath_ia="",
                    ia_upload_failure_count=None,
                    date_modified=now(),
                )

        logger.info(
            "%s so far. To continue this %s, use --start-pk %s.",
            dict(counts),
            "dry run" if dry_run else "run",
            start_pk,
        )
    return counts


class Command(VerboseCommand):
    """Clear dead Internet Archive links on RECAP documents.

    It can be run again at any time: links to files that the Archive has are
    kept.
    """

    help = (
        "Clear filepath_ia on RECAP documents if the file isn't on the "
        "Internet Archive, so that upload_to_ia sends their PDFs again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the range and dry run options."""
        parser.add_argument(
            "--start-pk",
            type=int,
            default=1,
            help="The first RECAPDocument PK to look at. Default: 1.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Stop after checking this many links. Default: no limit.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Check and log the links, but don't clear them.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Clear the links and log the totals."""
        super().handle(*args, **options)
        counts = clear_dead_ia_links(
            start_pk=options["start_pk"],
            limit=options["limit"],
            dry_run=options["dry_run"],
        )
        logger.info(
            "%s %s dead links. Checked %s; the Archive gave no clear answer "
            "for %s, which were kept.",
            "Would clear" if options["dry_run"] else "Cleared",
            counts["dead"],
            counts["checked"],
            counts["unknown"],
        )
