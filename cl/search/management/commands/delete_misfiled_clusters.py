"""Delete opinion clusters whose document is not an opinion.

Built for the Texas clusters that hold briefs, motions and other filings
scraped from the court's document search. The input is a CSV with a
`cluster_id` and the `sha1` of the cluster's only opinion.
"""

import csv
import datetime
import json
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

from django.apps import apps
from django.conf import settings
from django.core import serializers
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import F, Model, QuerySet, Value
from django.db.models.deletion import Collector
from django.db.models.functions import Greatest
from elasticsearch.dsl import connections
from elasticsearch.helpers import bulk
from storages.backends.s3 import S3Storage

from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.citations.tasks import (
    find_citations_and_parentheticals_for_opinion_by_pks,
)
from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import VerboseCommand, logger
from cl.search.deletion_utils import get_deletion_blockers
from cl.search.documents import (
    ES_CHILD_ID,
    OpinionClusterDocument,
    ParentheticalGroupDocument,
)
from cl.search.models import (
    Docket,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    Parenthetical,
    ParentheticalGroup,
)

BACKUP_PREFIX = "misfiled-clusters"
# Clusters per Elasticsearch bulk request when pushing citeCount.
ES_CHUNK = 500
# Opinions per citation-finding task when relinking citing opinions.
CITING_CHUNK = 100
# Statuses that need no follow-up.
DONE_STATUSES = {"deleted", "restored", "already_deleted", "already_restored"}


def get_backup_storage() -> Storage:
    """Private bucket that keeps one JSON backup per deleted cluster.

    The backups are what `--revert` restores from, so they must outlive
    the run.
    """
    return S3Storage(
        bucket_name=settings.AWS_PRIVATE_STORAGE_BUCKET_NAME,
        default_acl="private",
        file_overwrite=True,
    )


def backup_name(cluster_id: int) -> str:
    """Path of a cluster's backup in the backup storage."""
    return f"{BACKUP_PREFIX}/{cluster_id}.json"


class FullPrecisionEncoder(DjangoJSONEncoder):
    """JSON encoder that keeps the microseconds of times.

    DjangoJSONEncoder cuts them to milliseconds, so a restore would not
    put back the exact `date_created` and `date_modified`.
    """

    def default(self, o: Any) -> Any:
        """Encode times in full ISO format; defer everything else."""
        if isinstance(o, datetime.datetime | datetime.time):
            return o.isoformat()
        return super().default(o)


def load_csv(path: str) -> list[tuple[int, str]]:
    """Read and validate the whole input CSV before anything runs.

    Returns:
        (cluster_id, opinion sha1) pairs.
    """
    rows = []
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            try:
                rows.append((int(row["cluster_id"]), row["sha1"].strip()))
            except (KeyError, TypeError, ValueError) as e:
                raise ValueError(f"CSV line {n}: {row} ({e})") from e
    return rows


def collect(cluster: OpinionCluster, delete_docket: bool) -> Collector:
    """Gather every row a delete of the cluster (and docket) would remove."""
    collector = Collector(using="default")
    target: Model = cluster.docket if delete_docket else cluster
    # The django-stubs protocol for `objs` names the __getitem__ parameter
    # `index`, which neither list nor QuerySet does, so pyrefly rejects
    # both; a one-item list is what Django expects.
    collector.collect(cast(Any, [target]))
    collector.sort()
    return collector


def read_backup(storage: Storage, cluster_id: int) -> dict[str, Any] | None:
    """Load a cluster's backup, or None if it has none."""
    name = backup_name(cluster_id)
    if not storage.exists(name):
        return None
    with storage.open(name) as f:
        return json.loads(f.read())


def unexpected_field_updates(collector: Collector) -> list[str]:
    """Name the SET_NULL updates the delete would make, except the expected one.

    A deleted parenthetical group sets `Parenthetical.group` to null on
    the other parentheticals in it; recomputing the groups fixes that.
    Any other SET_NULL update would leave a row the backup cannot repair.
    """
    # SET_NULL is recorded lazily, as querysets that may match no row.
    return [
        f"{field.model.__name__}.{field.name}"
        for (field, _value), batches in collector.field_updates.items()
        if field is not Parenthetical._meta.get_field("group")
        and any(
            batch.exists() if isinstance(batch, QuerySet) else batch
            for batch in batches
        )
    ]


def links_not_in_parents(
    through: type[Model], links: Iterable[Model], collector: Collector
) -> list[Model]:
    """Keep the m2m links whose declaring row is not also being deleted.

    The serialized row of the model that declares an m2m field carries its
    links, and restoring that row puts them back. Serializing those links
    again would insert each one twice. Links owned by a row that stays
    (for example, another model's m2m to a deleted cluster) are kept.
    """
    # For an auto-created through model, `auto_created` is the declaring model.
    owner = cast(type[Model], through._meta.auto_created)
    fk = next(
        f
        for f in through._meta.fields
        if f.is_relation and f.related_model is owner
    )
    owner_pks = {o.pk for o in collector.data.get(owner, ())}
    return [
        link for link in links if getattr(link, fk.attname) not in owner_pks
    ]


def serialize_rows(collector: Collector) -> list[dict[str, Any]]:
    """Serialize the collected rows in the order they must be restored.

    Collector order is a safe delete order, so its reverse is a safe
    insert order. The m2m lists are sorted, so two serializations of the
    same rows compare equal.
    """
    objs: list[Model] = []
    for model, instances in reversed(collector.data.items()):
        rows = sorted(instances, key=lambda o: o.pk)
        if model._meta.auto_created:
            # CourtListener connects a post_delete receiver to every model,
            # so Django collects m2m through rows here instead of as fast
            # deletes.
            rows = links_not_in_parents(model, rows, collector)
        objs.extend(rows)
    for qs in collector.fast_deletes:
        if qs.model._meta.auto_created:
            objs.extend(links_not_in_parents(qs.model, qs, collector))
        else:
            objs.extend(qs)
    # The python serializer plus a JSON round trip, rather than the json
    # serializer, so times keep their microseconds.
    serialized = json.loads(
        json.dumps(
            serializers.serialize("python", objs), cls=FullPrecisionEncoder
        )
    )
    for row in serialized:
        model = apps.get_model(row["model"])
        for name, value in row["fields"].items():
            if model._meta.get_field(name).many_to_many:
                value.sort()
    return serialized


def cited_cluster_ids(cluster: OpinionCluster) -> list[int]:
    """Clusters whose citation_count includes a citation by this cluster.

    Citation finding adds 1 per distinct cited cluster, so the delete
    takes away 1 per distinct cited cluster. A count already at 0 is
    left out, so the revert gives back exactly what the delete took.
    """
    return sorted(
        set(
            OpinionsCited.objects.filter(citing_opinion__cluster=cluster)
            .exclude(cited_opinion__cluster=cluster)
            .filter(cited_opinion__cluster__citation_count__gt=0)
            .values_list("cited_opinion__cluster_id", flat=True)
        )
    )


def citing_opinion_ids(cluster: OpinionCluster) -> list[int]:
    """Opinions outside this cluster that cite its opinion.

    Their citation links to it are deleted with it, but their text still
    links to it and their search documents still list it in `cites`.
    """
    return sorted(
        set(
            OpinionsCited.objects.filter(cited_opinion__cluster=cluster)
            .exclude(citing_opinion__cluster=cluster)
            .values_list("citing_opinion_id", flat=True)
        )
    )


def described_cluster_ids(cluster: OpinionCluster) -> list[int]:
    """Clusters whose parenthetical groups include text from this cluster."""
    return sorted(
        set(
            Parenthetical.objects.filter(describing_opinion__cluster=cluster)
            .exclude(described_opinion__cluster=cluster)
            .values_list("described_opinion__cluster_id", flat=True)
        )
    )


class ChangedDuringRun(Exception):
    """The rows to delete changed between the backup and the delete."""


def delete_cluster(
    storage: Storage, cluster_id: int, sha1: str, dry_run: bool
) -> str:
    """Back up and delete one cluster, and its docket if nothing else uses it.

    Safe to repeat: a cluster that is gone and has a backup is reported as
    already deleted. The backup is written before the delete, and the
    delete and the citation_count changes share one transaction.

    Returns:
        What happened to the cluster.
    """
    cluster = (
        OpinionCluster.objects.filter(pk=cluster_id)
        .select_related("docket")
        .first()
    )
    if cluster is None:
        return (
            "already_deleted"
            if storage.exists(backup_name(cluster_id))
            else "missing"
        )
    if list(cluster.sub_opinions.values_list("sha1", flat=True)) != [sha1]:
        return "stale"
    cluster_blocked, docket_blocked = get_deletion_blockers(cluster)
    if cluster_blocked:
        return "blocked"

    collector = collect(cluster, delete_docket=not docket_blocked)
    if refs := unexpected_field_updates(collector):
        logger.warning("Cluster %s: delete would null %s", cluster_id, refs)
        return "set_null_refs"
    if dry_run:
        return "deleted"

    backup = {
        "cluster_id": cluster_id,
        "docket_deleted": not docket_blocked,
        "cited_clusters": cited_cluster_ids(cluster),
        "described_clusters": described_cluster_ids(cluster),
        "citing_opinions": citing_opinion_ids(cluster),
        # The revert follows the reverse delete order, so a row shared by
        # listed clusters (a docket, a citation between two filings) is
        # back before the clusters that need it.
        "deleted_at": time.time(),
        "rows": serialize_rows(collector),
    }
    name = backup_name(cluster_id)
    # Delete first, so the new backup replaces an old one on any storage,
    # not only on one that overwrites.
    storage.delete(name)
    storage.save(name, ContentFile(json.dumps(backup).encode()))
    try:
        with transaction.atomic():
            OpinionCluster.objects.filter(
                pk__in=backup["cited_clusters"]
            ).update(
                citation_count=Greatest(F("citation_count") - 1, Value(0))
            )
            # Collect again inside the transaction, so rows added since the
            # backup are not deleted without being in it.
            fresh = collect(cluster, delete_docket=not docket_blocked)
            if serialize_rows(fresh) != backup["rows"]:
                raise ChangedDuringRun
            fresh.delete()
    except ChangedDuringRun:
        storage.delete(name)
        return "changed_during_run"
    except Exception:
        # Nothing was committed, so the backup describes a delete that did
        # not happen; a revert must not restore from it.
        storage.delete(name)
        raise
    return "deleted"


def restore_cluster(storage: Storage, cluster_id: int) -> str:
    """Put back one deleted cluster from its backup.

    Safe to repeat: a cluster that exists again is skipped. Parenthetical
    groups are not restored; `finish` recomputes them.

    Returns:
        What happened to the cluster.
    """
    if OpinionCluster.objects.filter(pk=cluster_id).exists():
        return "already_restored"
    if (backup := read_backup(storage, cluster_id)) is None:
        return "no_backup"
    if not backup["docket_deleted"]:
        docket_id = next(
            row["fields"]["docket"]
            for row in backup["rows"]
            if row["model"] == "search.opinioncluster"
            and row["pk"] == cluster_id
        )
        if not Docket.objects.filter(pk=docket_id).exists():
            # The docket is in the backup of another cluster that was
            # deleted later; restore that one first.
            return "docket_missing"

    try:
        with transaction.atomic():
            for row in serializers.deserialize("python", backup["rows"]):
                obj = row.object
                if isinstance(obj, ParentheticalGroup):
                    continue
                if isinstance(obj, Parenthetical):
                    obj.group = None
                row.save()
            OpinionCluster.objects.filter(
                pk__in=backup["cited_clusters"]
            ).update(citation_count=F("citation_count") + 1)
    except IntegrityError:
        # For example, a citation to a filing whose backup is not in this
        # run. Report it and go on, so one cluster does not stop the rest.
        logger.exception("Cluster %s could not be restored", cluster_id)
        return "restore_failed"
    return "restored"


def restore_order(
    storage: Storage, rows: list[tuple[int, str]]
) -> list[tuple[int, str]]:
    """Order the rows newest deletion first, the order a revert needs.

    Rows with no backup go last; the revert reports them as they are.
    """

    def deleted_at(row: tuple[int, str]) -> float:
        backup = read_backup(storage, row[0])
        return backup.get("deleted_at", 0.0) if backup else -1.0

    return sorted(rows, key=deleted_at, reverse=True)


def push_cite_counts(cluster_ids: set[int]) -> int:
    """Copy citation_count from the database to Elasticsearch.

    `update()` sends no signals, so the index would keep the old counts.
    Missing documents are skipped, not retried.

    Returns:
        How many document updates Elasticsearch rejected.
    """
    client = connections.get_connection(alias="no_retry_connection")
    index = OpinionClusterDocument._index._name
    ids = sorted(cluster_ids)
    errors = 0
    for start in range(0, len(ids), ES_CHUNK):
        docs = []
        clusters = OpinionCluster.objects.filter(
            pk__in=ids[start : start + ES_CHUNK]
        ).only("pk", "citation_count")
        opinions = Opinion.objects.filter(
            cluster_id__in=ids[start : start + ES_CHUNK]
        ).values_list("pk", "cluster_id")
        counts = {c.pk: c.citation_count for c in clusters}
        for pk, count in counts.items():
            docs.append(
                {
                    "_op_type": "update",
                    "_index": index,
                    "_id": pk,
                    "doc": {"citeCount": count},
                }
            )
        for opinion_id, parent_id in opinions:
            docs.append(
                {
                    "_op_type": "update",
                    "_index": index,
                    "_id": ES_CHILD_ID(opinion_id).OPINION,
                    "_routing": parent_id,
                    "doc": {"citeCount": counts[parent_id]},
                }
            )
        # A parenthetical group document copies its opinion's cluster count.
        groups = ParentheticalGroup.objects.filter(
            opinion__cluster_id__in=ids[start : start + ES_CHUNK]
        ).values_list("pk", "opinion__cluster_id")
        for group_id, parent_id in groups:
            docs.append(
                {
                    "_op_type": "update",
                    "_index": ParentheticalGroupDocument._index._name,
                    "_id": group_id,
                    "doc": {"citeCount": counts[parent_id]},
                }
            )
        _ok, failed = bulk(client, docs, raise_on_error=False)
        errors += len(failed) if isinstance(failed, list) else failed
    return errors


def finish(storage: Storage, cluster_ids: list[int], revert: bool) -> None:
    """Repair the data that points from the listed clusters to others.

    Recomputes the parenthetical groups and pushes citeCount to
    Elasticsearch for every cluster named in the backups. Both steps set
    the current state, so this can run again after a crash. After a
    revert, the restored clusters get their own groups back too.
    """
    described: set[int] = set(cluster_ids) if revert else set()
    cited: set[int] = set()
    citing: set[int] = set()
    for cluster_id in cluster_ids:
        if (backup := read_backup(storage, cluster_id)) is None:
            continue
        described.update(backup["described_clusters"])
        cited.update(backup["cited_clusters"])
        citing.update(backup.get("citing_opinions", []))

    logger.info(
        "Recomputing parenthetical groups of %d clusters", len(described)
    )
    throttle = CeleryThrottle(queue_name=settings.CELERY_ETL_TASK_QUEUE)
    for cluster in OpinionCluster.objects.filter(pk__in=described).iterator():
        throttle.maybe_wait()
        create_parenthetical_groups(cluster)

    logger.info(
        "Pushing citeCount of %d clusters to Elasticsearch", len(cited)
    )
    if errors := push_cite_counts(cited):
        logger.warning("Elasticsearch rejected %d citeCount updates", errors)

    # Finding the citations again rewrites the links in the opinion text
    # and its `cites` field: they drop a deleted filing and point at a
    # restored one again. The text itself is unchanged, so no new
    # embeddings are needed.
    citing_ids = sorted(
        Opinion.objects.filter(pk__in=citing).values_list("pk", flat=True)
    )
    logger.info("Finding citations again in %d opinions", len(citing_ids))
    for start in range(0, len(citing_ids), CITING_CHUNK):
        throttle.maybe_wait()
        find_citations_and_parentheticals_for_opinion_by_pks.delay(
            citing_ids[start : start + CITING_CHUNK], compute_embeddings=False
        )


def run(
    storage: Storage, rows: list[tuple[int, str]], apply: bool, revert: bool
) -> dict[str, int]:
    """Delete (or restore) every listed cluster, then repair related data.

    Without `apply`, only counts what a delete would do. Every step is
    safe to repeat, so after a crash run the same command again.

    Returns:
        How many clusters ended in each status.
    """
    # Each delete and restore queues Elasticsearch tasks through the
    # model signals, so keep the ETL queue from flooding.
    throttle = CeleryThrottle(queue_name=settings.CELERY_ETL_TASK_QUEUE)
    ordered = restore_order(storage, rows) if revert else rows
    stats: dict[str, int] = {}
    for i, (cluster_id, sha1) in enumerate(ordered, start=1):
        throttle.maybe_wait()
        try:
            if revert:
                status = restore_cluster(storage, cluster_id)
            else:
                status = delete_cluster(storage, cluster_id, sha1, not apply)
        except Exception:
            # Report it and go on, so one cluster does not stop the run
            # or skip the repairs in `finish`.
            logger.exception("Cluster %s failed", cluster_id)
            status = "error"
        stats[status] = stats.get(status, 0) + 1
        if status not in DONE_STATUSES:
            logger.warning("Cluster %s: %s", cluster_id, status)
        if i % 500 == 0:
            logger.info("%d of %d: %s", i, len(rows), stats)

    logger.info("%s %s", "DONE" if apply else "DRY RUN", stats)
    if apply:
        finish(storage, [cluster_id for cluster_id, _sha1 in rows], revert)
    return stats


class Command(VerboseCommand):
    """Delete, or restore, clusters whose document is not an opinion."""

    help = (
        "Delete the clusters listed in a CSV (cluster_id, sha1), with their "
        "docket when nothing else uses it. Writes a backup of every deleted "
        "row first, so --revert can put them back. Dry run unless --apply."
    )

    def add_arguments(self, parser) -> None:
        """Add the CSV path and the mode flags."""
        parser.add_argument(
            "csv", help="CSV with cluster_id and sha1 columns."
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Delete for real. Without it, only count what would happen.",
        )
        parser.add_argument(
            "--revert",
            action="store_true",
            help="Restore the clusters of the CSV from their backups.",
        )

    def handle(self, *args, **options) -> None:
        """Run the delete, or with --revert the restore, over the CSV."""
        super().handle(*args, **options)
        if options["revert"] and not options["apply"]:
            raise ValueError("--revert needs --apply.")
        run(
            get_backup_storage(),
            load_csv(options["csv"]),
            apply=options["apply"],
            revert=options["revert"],
        )
