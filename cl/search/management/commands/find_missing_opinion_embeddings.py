"""Find the opinions of an IDs file whose embeddings are missing from S3 or ES."""

from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from pathlib import Path
from typing import Any
lazy from argparse import ArgumentParser
lazy from collections.abc import Iterator

from django.core.management import CommandError
from elasticsearch.dsl import Q

from cl.lib.command_utils import VerboseCommand, logger, read_ids_file
from cl.lib.storage import AWSMediaStorage
from cl.search.documents import ES_CHILD_ID, OpinionClusterDocument
from cl.search.models import Opinion
from cl.search.tasks import get_embedding_path

# How many IDs are checked between progress logs, and per ES or database
# query.
CHUNK_SIZE = 1000


def find_ids_missing_from_s3(
    opinion_ids: list[int], threads: int
) -> Iterator[int]:
    """Find the opinions that have no embeddings file in S3.

    One request per opinion is sent, concurrently.

    Args:
        opinion_ids: The opinion IDs to check.
        threads: How many requests to send at the same time.

    Returns:
        An iterator over the IDs without a file, in the order given.
    """
    storage = AWSMediaStorage()
    with ThreadPoolExecutor(max_workers=threads) as executor:
        for ids_chunk in batched(opinion_ids, CHUNK_SIZE):
            exists = executor.map(
                lambda pk: storage.exists(get_embedding_path(pk)), ids_chunk
            )
            for opinion_id, file_exists in zip(ids_chunk, exists):
                if not file_exists:
                    yield opinion_id
            logger.info("Checked up to opinion ID %s in S3.", ids_chunk[-1])


def find_ids_missing_from_es(opinion_ids: list[int]) -> Iterator[int]:
    """Find the opinions whose ES document has no embeddings.

    Opinions that aren't indexed in ES at all are included.

    Args:
        opinion_ids: The opinion IDs to check.

    Returns:
        An iterator over the IDs without embeddings, in the order given.

    Raises:
        CommandError: If ES times out. A query that fails in some shards
            raises the ES client's own error. Either way, opinions left out
            of an incomplete response aren't reported as missing.
    """
    has_embeddings = Q(
        "nested",
        path="embeddings",
        query=Q("exists", field="embeddings.chunk_number"),
    )
    for ids_chunk in batched(opinion_ids, CHUNK_SIZE):
        response = (
            OpinionClusterDocument.search()
            .query("ids", values=[ES_CHILD_ID(pk).OPINION for pk in ids_chunk])
            .filter(has_embeddings)
            .source(False)
            .extra(size=len(ids_chunk))
            .params(allow_partial_search_results=False)
            .execute()
        )
        if response.timed_out:
            raise CommandError(
                "The ES query timed out, so its results are incomplete."
            )
        found = {hit.meta.id for hit in response}
        for opinion_id in ids_chunk:
            if ES_CHILD_ID(opinion_id).OPINION not in found:
                yield opinion_id
        logger.info("Checked up to opinion ID %s in ES.", ids_chunk[-1])


class Command(VerboseCommand):
    """Write the opinions of an IDs file that still lack embeddings to a new file."""

    help = (
        "Check which opinions of an IDs file have no embeddings in S3 or "
        "ES, and write their IDs to a file that generate_opinion_embeddings "
        "or cl_index_embeddings can take."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add the IDs file, output, target, exclusion, database, and threads options."""
        parser.add_argument(
            "--opinion-ids-file",
            type=str,
            required=True,
            help="The path of a local file with the Opinion ids to check, "
            "one per line.",
        )
        parser.add_argument(
            "--output-file",
            type=str,
            required=True,
            help="The path of the local file to write the missing ids to, "
            "one per line. It is overwritten, but only once the whole check "
            "has finished.",
        )
        parser.add_argument(
            "--target",
            type=str,
            choices=["s3", "es"],
            required=True,
            help="Where to look for the embeddings: the files that "
            "generate_opinion_embeddings saves to S3, or the documents that "
            "cl_index_embeddings updates in ES.",
        )
        parser.add_argument(
            "--exclude-ids-file",
            type=str,
            nargs="+",
            default=[],
            help="Paths of local files with Opinion ids to leave out, such "
            "as the --too-short-ids-file of generate_opinion_embeddings, "
            "and its --too-long-ids-file until those are computed. May be "
            "more than one.",
        )
        parser.add_argument(
            "--database",
            type=str,
            default="default",
            help="The database used to leave out the opinions that can't "
            "have embeddings.",
        )
        parser.add_argument(
            "--threads",
            type=int,
            default=20,
            help="How many S3 requests to send at the same time.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Write the IDs that lack embeddings in the target to the output file.

        IDs in the exclusion files are left out. So are the IDs that aren't
        in the database or are versions of another opinion, since they never
        get embeddings; without this, re-running the embedding commands on
        the output would never empty it.

        With the ES target, opinions with no document in ES are reported
        too. ``cl_index_embeddings`` only updates documents that exist, so
        those opinions stay in the output until their documents are indexed.

        The output file is only written if the whole check finishes, so a
        failed run can't leave a partial list that looks complete.

        Raises:
            CommandError: If an IDs file is missing or invalid, or if ES
                returns incomplete results.
        """
        super().handle(*args, **options)
        excluded_ids: set[int] = set()
        for exclude_file in options["exclude_ids_file"]:
            excluded_ids.update(read_ids_file(exclude_file))
        opinion_ids = [
            opinion_id
            for opinion_id in read_ids_file(options["opinion_ids_file"])
            if opinion_id not in excluded_ids
        ]

        missing_ids = (
            find_ids_missing_from_s3(opinion_ids, options["threads"])
            if options["target"] == "s3"
            else find_ids_missing_from_es(opinion_ids)
        )
        main_opinions = Opinion.objects.using(options["database"]).filter(
            main_version__isnull=True
        )
        missing_count = 0
        output_path = Path(options["output_file"])
        partial_path = output_path.with_name(f"{output_path.name}.partial")
        with partial_path.open("w", encoding="utf-8") as output_file:
            for ids_chunk in batched(missing_ids, CHUNK_SIZE):
                embeddable_ids = main_opinions.filter(
                    id__in=ids_chunk
                ).values_list("id", flat=True)
                for opinion_id in sorted(embeddable_ids):
                    output_file.write(f"{opinion_id}\n")
                    missing_count += 1
        partial_path.replace(output_path)

        self.stdout.write(
            f"{missing_count} of {len(opinion_ids)} opinions have no "
            f"embeddings in {options['target']}. Their IDs were written to "
            f"{options['output_file']}."
        )
