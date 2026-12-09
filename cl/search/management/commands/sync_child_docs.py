"""Find, and optionally fix, child documents whose parent fields are out of sync with their parent (see #7965)."""

import json
from argparse import ArgumentParser
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from django.conf import settings
from django.core.management import CommandError
from django.db.models import Model, QuerySet
from elasticsearch.dsl import connections
from elasticsearch.helpers import scan
from elasticsearch.serializer import JSONSerializer

from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import VerboseCommand, logger
from cl.lib.indexing_utils import (
    get_last_parent_document_id_processed,
    log_last_document_indexed,
)
from cl.search.documents import (
    ES_CHILD_ID,
    DocketDocument,
    ESRECAPDocument,
    OpinionClusterDocument,
    OpinionDocument,
)
from cl.search.es_docket_sources import (
    ES_SOURCE_BY_NAME,
    RECAP_ES_SOURCE,
    ESDocketSource,
)
from cl.search.models import (
    SEARCH_TYPES,
    Docket,
    Opinion,
    OpinionCluster,
    RECAPDocument,
    SCOTUSDocument,
)
from cl.search.signals import (
    o_field_mapping,
    recap_document_field_mapping,
    scotus_document_field_mapping,
)
from cl.search.tasks import (
    get_parent_fields_for_children,
    update_children_docs_by_query,
)
from cl.search.types import ESDocumentType

# The docket fields each source's documents copy, as the save signals map
# them. A new source needs its map here too.
DOCKET_FIELDS_MAPS: dict[type[Model], dict[str, list[str]]] = {
    RECAPDocument: recap_document_field_mapping["save"][Docket][
        "docket_entry__docket"
    ],
    SCOTUSDocument: scotus_document_field_mapping["save"][Docket][
        "docket_entry__docket"
    ],
}

# Opinions copy fields from their cluster and from the cluster's docket;
# both reach them through the cluster's update_children_docs_by_query.
OPINION_FIELDS_MAP: dict[str, list[str]] = {
    **o_field_mapping["save"][OpinionCluster]["sub_opinions"],
    **o_field_mapping["save"][Docket]["docket"],
}

json_serializer = JSONSerializer()


@dataclass(frozen=True)
class ChildSyncTarget:
    """The child documents a run compares with their parents.

    Attributes:
        name: Names the run's --auto-resume keys.
        parent_label: What a parent is called in the output.
        parents: The parents to check.
        parent_document: The parents' ES document class.
        parent_field: The child document field holding the parent's ID.
        children: The child models to compare.
        child_parent_lookup: The lookup from a child model to its parent's ID.
        child_id_property: The ES_CHILD_ID property giving a child's ES ID.
        child_document: The children's ES document class.
        fields_map: The parent fields children copy, as the save signals map
            them.
        related: The relations the parent's prepare methods read.
        index_options: The cl_index_parent_and_child_docs options that index
            these documents.
    """

    name: str
    parent_label: str
    parents: QuerySet[Any]
    parent_document: type[ESDocumentType]
    parent_field: str
    children: QuerySet[Any]
    child_parent_lookup: str
    child_id_property: str
    child_document: type[ESDocumentType]
    fields_map: dict[str, list[str]]
    related: tuple[str, ...]
    index_options: str


def get_sync_target(
    search_type: str, source: ESDocketSource
) -> ChildSyncTarget:
    """Get what a run compares: opinions with their cluster, or a docket source's RECAP-index children with their docket.

    Args:
        search_type: SEARCH_TYPES.RECAP or SEARCH_TYPES.OPINION.
        source: The docket source, used only with SEARCH_TYPES.RECAP.
    """
    if search_type == SEARCH_TYPES.OPINION:
        return ChildSyncTarget(
            name="opinion",
            parent_label="cluster",
            parents=OpinionCluster.objects.all(),
            parent_document=OpinionClusterDocument,
            parent_field="cluster_id",
            # Opinion versions aren't indexed.
            children=Opinion.objects.filter(main_version__isnull=True),
            child_parent_lookup="cluster_id",
            child_id_property="OPINION",
            child_document=OpinionDocument,
            fields_map=OPINION_FIELDS_MAP,
            related=("docket",),
            index_options=f"--search-type {SEARCH_TYPES.OPINION}",
        )
    return ChildSyncTarget(
        name=source.name,
        parent_label="docket",
        parents=Docket.objects.filter(source.docket_filter()),
        parent_document=DocketDocument,
        parent_field="docket_id",
        children=source.document_model.objects.all(),
        child_parent_lookup="docket_entry__docket_id",
        child_id_property=source.child_id_property,
        child_document=ESRECAPDocument,
        fields_map=DOCKET_FIELDS_MAPS[source.document_model],
        related=("assigned_to", "referred_to"),
        index_options=(
            f"--search-type {SEARCH_TYPES.RECAP} --source {source.name}"
        ),
    )


@dataclass
class SyncReport:
    """Counts gathered by a run of the command."""

    parents_checked: int = 0
    parents_out_of_sync: int = 0
    parents_missing: int = 0
    parents_scheduled: int = 0
    children_out_of_sync: int = 0
    children_missing: int = 0
    children_misplaced: int = 0
    fields_out_of_sync: Counter[str] = field(default_factory=Counter)


def compose_redis_key(name: str, fix: bool) -> str:
    """Compose the Redis key a run logs its progress to, for --auto-resume.

    Report-only and fix runs log apart, so a report doesn't move a fix run's
    resume point.

    Args:
        name: The name of the child documents being processed, from their
            ChildSyncTarget.
        fix: Whether the run fixes what it finds.
    """
    mode = "_fix" if fix else ""
    return f"es_sync_child_docs_{name}{mode}:log"


def to_es_value(value: Any) -> Any:
    """Convert a value to what an ES document's _source holds for it.

    Documents are written as JSON, so e.g. a date is a string in _source.
    Empty values come back as None: a missing field and an empty one put no
    term in the index, so they match the same queries.

    Args:
        value: The value to convert.
    """
    # The serializer passes a bare string through as an already serialized
    # body, so the value goes in a list.
    es_value = json.loads(json_serializer.dumps([value]))[0]
    return None if es_value in ("", [], None) else es_value


def find_out_of_sync_parents(
    target: ChildSyncTarget, parent_ids: Sequence[int], report: SyncReport
) -> list[int]:
    """Compare the ES child documents of a batch of parents with the parents.

    Only the target's children are compared, with the target's fields map.
    Adds what it finds to the report and the log, including what this
    command doesn't fix: children missing from ES, children indexed under
    another parent, and parents missing from ES.

    Args:
        target: The child documents to compare.
        parent_ids: The IDs of the parents to check.
        report: The report to add counts to.

    Returns:
        The IDs of the parents with children out of sync that are in ES
        themselves, the ones update_children_docs_by_query can update.
    """
    lookup = target.child_parent_lookup
    child_parent_ids = {
        getattr(ES_CHILD_ID(pk), target.child_id_property): parent_id
        for pk, parent_id in target.children.filter(
            **{f"{lookup}__in": parent_ids}
        )
        # The models' default ordering would sort every batch for nothing.
        .order_by()
        .values_list("pk", lookup)
    }
    if not child_parent_ids:
        return []

    fields_map = target.fields_map
    expected_fields = {
        parent.pk: {
            name: to_es_value(value)
            for name, value in get_parent_fields_for_children(
                target.parent_document, parent, list(fields_map), fields_map
            ).items()
        }
        for parent in target.parents.filter(
            pk__in=set(child_parent_ids.values())
        ).select_related(*target.related)
    }
    parent_field = target.parent_field
    query = {
        "query": {"terms": {parent_field: list(parent_ids)}},
        "_source": list(
            {name for names in fields_map.values() for name in names}
            | {parent_field}
        ),
    }

    # The query also matches the parents' own documents, whose ES ID is the
    # parent's.
    parent_es_ids = {str(parent_id): parent_id for parent_id in parent_ids}
    parents_found = set()
    out_of_sync_fields: defaultdict[int, set[str]] = defaultdict(set)
    children_found = 0
    label = target.parent_label
    # A plain scan gives _source as stored; Document hits would turn dates
    # into datetimes.
    for hit in scan(
        connections.get_connection(),
        query=query,
        index=target.child_document._index._name,
    ):
        if (found_parent_id := parent_es_ids.get(hit["_id"])) is not None:
            parents_found.add(found_parent_id)
            continue
        # Skips other sources' documents.
        if (parent_id := child_parent_ids.get(hit["_id"])) is None:
            continue
        child_source = hit["_source"]
        if child_source.get(parent_field) != parent_id:
            # A copy left under the parent the document was moved from.
            # Updating the current parent's children can't reach it.
            report.children_misplaced += 1
            logger.info(
                "Child %s is indexed under %s %s instead of %s.",
                hit["_id"],
                label,
                child_source.get(parent_field),
                parent_id,
            )
            continue
        children_found += 1
        # Skips the children of a parent deleted after its children were
        # read.
        if (expected := expected_fields.get(parent_id)) is None:
            continue
        fields = [
            name
            for name, value in expected.items()
            if to_es_value(child_source.get(name)) != value
        ]
        if not fields:
            continue
        report.children_out_of_sync += 1
        report.fields_out_of_sync.update(fields)
        out_of_sync_fields[parent_id].update(fields)

    report.children_missing += len(child_parent_ids) - children_found
    parents_missing = expected_fields.keys() - parents_found
    report.parents_missing += len(parents_missing)
    for parent_id in sorted(parents_missing):
        logger.info("%s %s is missing from ES.", label.capitalize(), parent_id)
    report.parents_out_of_sync += len(out_of_sync_fields)
    for parent_id, fields in sorted(out_of_sync_fields.items()):
        logger.info(
            "%s %s has children out of sync: %s.",
            label.capitalize(),
            parent_id,
            ", ".join(sorted(fields)),
        )
    return sorted(out_of_sync_fields.keys() - parents_missing)


SEARCH_TYPE_CHOICES = [SEARCH_TYPES.RECAP, SEARCH_TYPES.OPINION]


class Command(VerboseCommand):
    """Report, and optionally fix, child documents out of sync with their parent."""

    help = (
        "Report RECAP-index child documents whose docket fields differ from "
        "their docket's, or opinions whose cluster fields differ from their "
        "cluster's, and with --fix, update them from the parent."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add the search type, source, parent range, resume, batching, fix and queue options."""
        parser.add_argument(
            "--search-type",
            type=str,
            default=SEARCH_TYPES.RECAP,
            choices=SEARCH_TYPE_CHOICES,
            help=f"Check RECAP-index children ({SEARCH_TYPES.RECAP}) or "
            f"opinions ({SEARCH_TYPES.OPINION}).",
        )
        parser.add_argument(
            "--source",
            type=str,
            default=RECAP_ES_SOURCE.name,
            choices=list(ES_SOURCE_BY_NAME),
            help="The docket source whose documents to check. Only works "
            f"with --search-type {SEARCH_TYPES.RECAP}.",
        )
        parser.add_argument(
            "--pk-offset",
            type=int,
            default=0,
            help="The docket or cluster ID to start from.",
        )
        parser.add_argument(
            "--pk-limit",
            type=int,
            help="The last docket or cluster ID to check. Use it to sample "
            "a range; such runs don't move the --auto-resume point.",
        )
        parser.add_argument(
            "--auto-resume",
            action="store_true",
            help="Start from the last ID a run in the same mode logged. "
            "Replaces --pk-offset.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=1000,
            help="The number of parents checked per ES query.",
        )
        parser.add_argument(
            "--fix",
            action="store_true",
            help="Update the children of each parent found out of sync.",
        )
        parser.add_argument(
            "--queue",
            type=str,
            default=settings.CELERY_ETL_TASK_QUEUE,
            help="The celery queue for the --fix updates.",
        )
        parser.add_argument(
            "--throttle-min-items",
            type=int,
            default=100,
            help="The minimum number of --fix updates to keep in the queue.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Check the parents in batches, then print the counts.

        Raises:
            CommandError: If the search type or source is unknown, a
                non-RECAP source is used with opinions, or --chunk-size is
                below 1.
        """
        super().handle(*args, **options)
        # call_command doesn't check `choices` on optional arguments.
        if (search_type := options["search_type"]) not in SEARCH_TYPE_CHOICES:
            raise CommandError(
                f"Unknown --search-type {search_type}. Choose from: "
                f"{', '.join(SEARCH_TYPE_CHOICES)}."
            )
        if (source := ES_SOURCE_BY_NAME.get(options["source"])) is None:
            raise CommandError(
                f"Unknown --source {options['source']}. Choose from: "
                f"{', '.join(ES_SOURCE_BY_NAME)}."
            )
        if source is not RECAP_ES_SOURCE and search_type != SEARCH_TYPES.RECAP:
            raise CommandError(
                f"--source {source.name} only works with --search-type "
                f"{SEARCH_TYPES.RECAP}."
            )
        if options["chunk_size"] < 1:
            raise CommandError("--chunk-size must be at least 1.")
        target = get_sync_target(search_type, source)
        fix = options["fix"]
        queue = options["queue"]
        log_key = compose_redis_key(target.name, fix)
        pk_offset = options["pk_offset"]
        if options["auto_resume"]:
            pk_offset = get_last_parent_document_id_processed(log_key)
            self.stdout.write(
                f"Auto-resume enabled, starting from ID: {pk_offset}."
            )

        parents = target.parents.filter(pk__gte=pk_offset).order_by("pk")
        # A sampled range doesn't move the resume point of a full run.
        log_progress = options["pk_limit"] is None
        if not log_progress:
            parents = parents.filter(pk__lte=options["pk_limit"])

        fields_map = target.fields_map
        throttle = CeleryThrottle(
            queue_name=queue, min_items=options["throttle_min_items"]
        )
        report = SyncReport()
        label = target.parent_label
        for parent_ids in batched(
            parents.values_list("pk", flat=True).iterator(),
            options["chunk_size"],
        ):
            report.parents_checked += len(parent_ids)
            fixable_parent_ids = find_out_of_sync_parents(
                target, parent_ids, report
            )
            for parent_id in fixable_parent_ids if fix else []:
                throttle.maybe_wait()
                update_children_docs_by_query.si(
                    target.child_document.__name__,
                    parent_id,
                    list(fields_map),
                    fields_map,
                ).set(queue=queue).apply_async()
                report.parents_scheduled += 1
            if log_progress:
                log_last_document_indexed(parent_ids[-1], log_key)
            self.stdout.write(
                f"Checked {report.parents_checked} {label}s up to ID "
                f"{parent_ids[-1]}; {report.parents_out_of_sync} out of sync "
                "so far."
            )

        self.print_report(report, target, fix)

    def print_report(
        self, report: SyncReport, target: ChildSyncTarget, fix: bool
    ) -> None:
        """Print a run's counts, with the commands that fix what this one doesn't.

        Args:
            report: The counts to print.
            target: The child documents checked.
            fix: Whether the run fixed what it found.
        """
        label = target.parent_label
        self.stdout.write(
            f"Checked {report.parents_checked} {label}s. "
            f"{report.parents_out_of_sync} have children out of sync "
            f"({report.children_out_of_sync} children)."
        )
        for name, count in report.fields_out_of_sync.most_common():
            self.stdout.write(f"  {name}: {count} children")
        if fix:
            self.stdout.write(
                f"Scheduled updates for {report.parents_scheduled} {label}s."
            )
        index_command = (
            f"cl_index_parent_and_child_docs {target.index_options} "
            "--missing --document-type"
        )
        if report.parents_missing:
            self.stdout.write(
                f"{report.parents_missing} {label}s with children are missing "
                "from ES, so --fix can't update their children; "
                f"{index_command} parent indexes them."
            )
        if report.children_missing:
            self.stdout.write(
                f"{report.children_missing} children are missing from ES; "
                f"{index_command} child indexes them."
            )
        if report.children_misplaced:
            self.stdout.write(
                f"{report.children_misplaced} children are indexed under "
                f"another {label}; the log lists them."
            )
