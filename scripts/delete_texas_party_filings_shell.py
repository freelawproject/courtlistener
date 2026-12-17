# Issue #8480. Paste this whole file into `python manage.py shell`.
#
# Texas appellate clusters hold a party's filing (a brief, a motion, a
# letter) or a court order, not an opinion. apply() deletes each cluster
# that the CSV lists, with its opinion, and with its docket when nothing
# else uses the docket. Their pages then return 404. No redirect is kept.
# A cluster is deleted only if its only opinion still has the sha1 that the
# CSV gives, and nothing that users made (a note, a tag, an alert) points
# at it.
#
# The paste only runs a dry run, which changes nothing.
# If the dry run output matches the expected numbers, type: apply()
# To delete only 100 clusters first, type: apply(limit=100)
# If apply() stops, type apply() again. It skips the clusters that are done.
# If apply() or rollback() was killed, run it again, then type reindex(),
# to repair search and the citations of the last clusters.
# To undo apply(), type: rollback()
# To see what rollback() would undo, type: rollback(dry_run=True)
#
# apply() lists each cluster it deletes in /tmp/8480-run.csv, and writes
# every row it deletes to /tmp/8480-backups/<cluster id>.json.gz first.
# rollback() restores the clusters that the run report lists, from the
# backups. Keep both, and copy them off the pod before it is replaced.
# If only the run report is lost, rollback(all_rows=True) restores every
# CSV cluster that has a backup. If the backups are lost, no rollback is
# possible. The PDFs stay in storage, so a restored cluster has its file.
#
# Side effects:
# - Search: the delete signals remove the documents, and the restore
#   signals add them again. apply() and rollback() then queue citation
#   finding again for the opinions that cite a listed cluster, and update
#   citeCount in search. All of it goes to CELERY_ETL_TASK_QUEUE, throttled.
#   Measured on a local copy: about 5 tasks for each deleted cluster, so
#   about 63,000 for the whole run, plus one for each 100 opinions that
#   cite a listed cluster.
# - citation_count of each cluster that a deleted filing cited goes down
#   by 1, and rollback() adds the 1 back.
# - History: the database triggers write a history row for each deleted
#   row, and for each restored one.
# - date_modified changes on the opinions that cite a listed cluster,
#   because their citations are found again. rollback() cannot restore it.
#
# A plain console prints a module docstring back, so the header is comments.
# ruff: noqa: D100
import csv
import datetime
import gzip
import hashlib
import io
import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, cast

import httpx
from django.conf import settings
from django.core import serializers
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import F, Model, QuerySet, Value
from django.db.models.deletion import Collector
from django.db.models.functions import Greatest
from elasticsearch.dsl import connections
from elasticsearch.helpers import bulk

from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.citations.tasks import (
    find_citations_and_parentheticals_for_opinion_by_pks,
)
from cl.lib.celery_utils import CeleryThrottle
from cl.search.deletion_utils import (
    CLUSTER_BLOCKER_KEYS,
    DOCKET_BLOCKER_KEYS,
    check_blocking_relations,
)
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
    OpinionsCitedByRECAPDocument,
    Parenthetical,
    ParentheticalGroup,
)
from cl.search.tasks import es_save_document, index_related_cites_fields

ISSUE = "8480"
# One row for each cluster, with the columns cluster_id,sha1.
CSV_SOURCE = "https://github.com/user-attachments/files/36507101/texas-misfiled-clusters.csv"
CSV_SHA256 = "99b7b3c8bcce89c1e2ef9fdbe4ed080b9d102c4fc96d5b185a44b7dd8b745840"
REPORT_DIR = Path("/tmp")
RUN_REPORT = REPORT_DIR / f"{ISSUE}-run.csv"
BACKUP_DIR = REPORT_DIR / f"{ISSUE}-backups"
REPORT_COLUMNS = [
    "cluster_id",
    "sha1",
    "docket_id",
    "docket_deleted",
    "action",
]
NOT_LISTED = "skipped: not in the run report"
SHA1 = re.compile(r"[0-9a-f]{40}")
QUEUE = settings.CELERY_ETL_TASK_QUEUE
# Opinions for each citation finding task.
CITING_CHUNK = 100
# Documents for each search request that updates citeCount.
ES_CHUNK = 500
EXPECTED = (
    "Expected, from a local copy of the dev database made on 2026-11-19: "
    "13778 'would change', with 9952 dockets, nothing else."
)


def load_rows() -> list[tuple[int, str]]:
    """Read the CSV and check all of it before any row runs.

    :return: (cluster id, sha1 of its only opinion) for each row.
    """
    if CSV_SOURCE.startswith("https://"):
        response = httpx.get(CSV_SOURCE, follow_redirects=True, timeout=60)
        response.raise_for_status()
        content = response.content
    else:
        content = Path(CSV_SOURCE).read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != CSV_SHA256:
        raise ValueError(f"CSV checksum is {digest}, expected {CSV_SHA256}")
    # utf-8-sig drops a BOM that would corrupt the first header.
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    rows = []
    seen = set()
    for n, row in enumerate(reader, start=2):
        try:
            cluster_id, sha1 = int(row["cluster_id"]), row["sha1"].strip()
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise ValueError(f"CSV line {n} is not valid: {row} ({e})") from e
        if cluster_id <= 0 or not SHA1.fullmatch(sha1):
            raise ValueError(f"CSV line {n} is not valid: {row}")
        if cluster_id in seen:
            raise ValueError(f"CSV line {n} repeats cluster {cluster_id}")
        seen.add(cluster_id)
        rows.append((cluster_id, sha1))
    return rows


def backup_path(cluster_id: int) -> Path:
    """Return the path of the backup of one deleted cluster."""
    return BACKUP_DIR / f"{cluster_id}.json.gz"


def encode_value(value: Any) -> Any:
    """Encode a value for JSON, with the microseconds of times.

    DjangoJSONEncoder cuts them to milliseconds, so a restore would not put
    back the exact date_created and date_modified.
    """
    if isinstance(value, datetime.datetime | datetime.time):
        return value.isoformat()
    return DjangoJSONEncoder().default(value)


def write_backup(cluster_id: int, backup: dict[str, Any]) -> None:
    """Write the backup of one cluster, replacing an older one."""
    BACKUP_DIR.mkdir(exist_ok=True)
    path = backup_path(cluster_id)
    partial = path.with_suffix(".partial")
    with gzip.open(partial, "wt") as f:
        json.dump(backup, f, default=encode_value)
    # A run killed while it writes leaves only the partial file.
    partial.replace(path)


def read_backup(cluster_id: int) -> dict[str, Any] | None:
    """Return the backup of one cluster, or None when it has none."""
    path = backup_path(cluster_id)
    if not path.exists():
        return None
    with gzip.open(path, "rt") as f:
        return json.load(f)


def changed_ids() -> list[int] | None:
    """Return the clusters that the run report lists as deleted.

    :return: The ids in the order of their last delete, or None when there
    is no run report.
    """
    if not RUN_REPORT.exists():
        return None
    with RUN_REPORT.open(newline="") as f:
        ids = [
            int(row["cluster_id"])
            for row in csv.DictReader(f)
            if row["action"] == "changed"
        ]
    # A cluster whose delete did not commit is deleted again by the next
    # apply(), so its last row gives its place in the delete order.
    return list(reversed(dict.fromkeys(reversed(ids))))


def collect(cluster: OpinionCluster, delete_docket: bool) -> Collector:
    """Gather every row that a delete of the cluster (or docket) removes."""
    collector = Collector(using="default")
    target: Model = cluster.docket if delete_docket else cluster
    collector.collect(cast(Any, [target]))
    collector.sort()
    return collector


def unexpected_field_updates(collector: Collector) -> list[str]:
    """Name the SET_NULL updates of the delete, except the expected one.

    A deleted parenthetical group sets Parenthetical.group to null on the
    other parentheticals in it, and the repair computes the groups again.
    Any other one would change a row that the backup does not hold.
    """
    group = Parenthetical._meta.get_field("group")
    # Django records SET_NULL as querysets that may match no row.
    return [
        f"{field.model.__name__}.{field.name}"
        for (field, _value), batches in collector.field_updates.items()
        if field is not group
        and any(
            batch.exists() if isinstance(batch, QuerySet) else batch
            for batch in batches
        )
    ]


def links_not_in_parents(
    through: type[Model], links: list[Model], collector: Collector
) -> list[Model]:
    """Keep the m2m links whose declaring row is not deleted too.

    The backup of the declaring row holds its links, and its restore puts
    them back. A second copy of those links would insert them twice.
    """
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
    """Serialize the collected rows in the order a restore inserts them.

    The order of the collector is a safe delete order, so its reverse is a
    safe insert order.
    """
    objs: list[Model] = []
    for model, instances in reversed(collector.data.items()):
        rows = sorted(instances, key=lambda o: o.pk)
        if model._meta.auto_created:
            # Every model has a post_delete receiver, so Django collects the
            # m2m through rows here instead of as fast deletes.
            rows = links_not_in_parents(model, rows, collector)
        objs.extend(rows)
    for qs in collector.fast_deletes:
        if qs.model._meta.auto_created:
            objs.extend(links_not_in_parents(qs.model, list(qs), collector))
        else:
            objs.extend(qs)
    return serializers.serialize("python", objs)


def related_ids(cluster: OpinionCluster) -> dict[str, list[int]]:
    """Return the rows outside the cluster that its delete leaves stale.

    cited_clusters: clusters whose citation_count counts a citation by the
    cluster. Citation finding adds 1 for each distinct cited cluster, so the
    delete takes 1 from each. A count at 0 is left out, so that rollback()
    gives back exactly what apply() took.
    described_clusters: clusters whose parenthetical groups hold text from
    the cluster.
    citing_opinions and citing_documents: opinions and RECAP documents that
    cite the cluster. Their text links to it and search lists it in their
    cites field.
    """
    cites = OpinionsCited.objects.filter(citing_opinion__cluster=cluster)
    cited_by = OpinionsCited.objects.filter(cited_opinion__cluster=cluster)
    return {
        "cited_clusters": sorted(
            set(
                cites.exclude(cited_opinion__cluster=cluster)
                .filter(cited_opinion__cluster__citation_count__gt=0)
                .values_list("cited_opinion__cluster_id", flat=True)
            )
        ),
        "described_clusters": sorted(
            set(
                Parenthetical.objects.filter(
                    describing_opinion__cluster=cluster
                )
                .exclude(described_opinion__cluster=cluster)
                .values_list("described_opinion__cluster_id", flat=True)
            )
        ),
        "citing_opinions": sorted(
            set(
                cited_by.exclude(citing_opinion__cluster=cluster).values_list(
                    "citing_opinion_id", flat=True
                )
            )
        ),
        "citing_documents": sorted(
            set(
                OpinionsCitedByRECAPDocument.objects.filter(
                    cited_opinion__cluster=cluster
                ).values_list("citing_document_id", flat=True)
            )
        ),
    }


def blockers(cluster: OpinionCluster, deleted: set[int]) -> tuple[bool, bool]:
    """Say if user data blocks the cluster, and if the docket must stay.

    :param deleted: Listed clusters that count as deleted already. The dry
    run deletes nothing, so it passes the clusters it would delete before
    this one, and gets the same docket answer as apply().
    :return: Whether the cluster is blocked, and whether its docket stays.
    """
    found = check_blocking_relations(cluster)
    blocked = any(found.get(key, False) for key in CLUSTER_BLOCKER_KEYS)
    other_keys = set(DOCKET_BLOCKER_KEYS) - {"search.OpinionCluster"}
    other_clusters = set(
        cluster.docket.clusters.exclude(pk=cluster.pk).values_list(
            "pk", flat=True
        )
    )
    docket_stays = bool(other_clusters - deleted) or any(
        found.get(key, False) for key in other_keys
    )
    return blocked, docket_stays


def delete_one(
    cluster_id: int, sha1: str, write: bool, deleted: set[int], done: set[int]
) -> tuple[int | None, bool, str]:
    """Back up and delete one cluster, and its docket when nothing uses it.

    Call it inside a transaction. The backup is written before the delete,
    so it exists for each delete that commits.
    :param deleted: See blockers().
    :param done: Clusters that the run report lists as deleted.
    :return: The docket id, whether the docket goes, and the action.
    """
    clusters = OpinionCluster.objects.filter(pk=cluster_id).select_related(
        "docket"
    )
    if write:
        # Lock the cluster and its docket, so no other writer adds a row
        # that points at them between the backup and the delete.
        clusters = clusters.select_for_update()
    cluster = clusters.first()
    if cluster is None:
        if cluster_id in done or backup_path(cluster_id).exists():
            return None, False, "skipped: already done"
        return None, False, "skipped: missing"
    docket_id = cluster.docket_id
    if list(cluster.sub_opinions.values_list("sha1", flat=True)) != [sha1]:
        return docket_id, False, "skipped: value changed"
    blocked, docket_stays = blockers(cluster, deleted)
    if blocked:
        return docket_id, False, "skipped: blocked by user data"
    collector = collect(cluster, delete_docket=not docket_stays)
    if refs := unexpected_field_updates(collector):
        print(f"Cluster {cluster_id}: the delete would set {refs} to null")
        return docket_id, False, "skipped: would null references"
    if not write:
        return docket_id, not docket_stays, "would change"
    backup = {
        "cluster_id": cluster_id,
        "docket_deleted": not docket_stays,
        **related_ids(cluster),
        "deleted_at": time.time(),
        "rows": serialize_rows(collector),
    }
    write_backup(cluster_id, backup)
    OpinionCluster.objects.filter(pk__in=backup["cited_clusters"]).update(
        citation_count=Greatest(F("citation_count") - 1, Value(0))
    )
    collector.delete()
    return docket_id, not docket_stays, "changed"


def restore_one(cluster_id: int, write: bool) -> tuple[int | None, bool, str]:
    """Put back one deleted cluster from its backup.

    Call it inside a transaction. The parenthetical groups are not in the
    backup. The repair computes them again.
    :return: The docket id, whether the docket comes back, and the action.
    """
    if OpinionCluster.objects.filter(pk=cluster_id).exists():
        return None, False, "skipped: already done"
    backup = read_backup(cluster_id)
    if backup is None:
        return None, False, "skipped: no backup"
    docket_id = next(
        row["fields"]["docket"]
        for row in backup["rows"]
        if row["model"] == "search.opinioncluster" and row["pk"] == cluster_id
    )
    if not backup["docket_deleted"]:
        if not Docket.objects.filter(pk=docket_id).exists():
            # Another backup holds the docket. Its cluster was deleted
            # after this one, so rollback() restores it first.
            return docket_id, False, "skipped: docket missing"
    if not write:
        return docket_id, backup["docket_deleted"], "would change"
    for row in serializers.deserialize("python", backup["rows"]):
        obj = row.object
        if isinstance(obj, ParentheticalGroup):
            continue
        if isinstance(obj, Parenthetical):
            obj.group = None
        # Old data coming back must not send search alerts.
        setattr(obj, "skip_percolator_request", True)
        row.save()
    OpinionCluster.objects.filter(pk__in=backup["cited_clusters"]).update(
        citation_count=F("citation_count") + 1
    )
    return docket_id, backup["docket_deleted"], "changed"


def push_cite_counts(cluster_ids: set[int]) -> None:
    """Copy citation_count from the database to search.

    update() sends no signals, so search would keep the old counts. The
    cluster, its opinions and its parenthetical groups each hold a copy.
    """
    client = connections.get_connection(alias="no_retry_connection")
    ids = sorted(cluster_ids)
    errors = 0
    for start in range(0, len(ids), ES_CHUNK):
        chunk = ids[start : start + ES_CHUNK]
        counts = dict(
            OpinionCluster.objects.filter(pk__in=chunk).values_list(
                "pk", "citation_count"
            )
        )
        docs = [
            {
                "_op_type": "update",
                "_index": OpinionClusterDocument._index._name,
                "_id": pk,
                "doc": {"citeCount": count},
            }
            for pk, count in counts.items()
        ]
        for opinion_id, parent_id in Opinion.objects.filter(
            cluster_id__in=chunk
        ).values_list("pk", "cluster_id"):
            docs.append(
                {
                    "_op_type": "update",
                    "_index": OpinionClusterDocument._index._name,
                    "_id": ES_CHILD_ID(opinion_id).OPINION,
                    "_routing": parent_id,
                    "doc": {"citeCount": counts[parent_id]},
                }
            )
        for group_id, parent_id in ParentheticalGroup.objects.filter(
            opinion__cluster_id__in=chunk
        ).values_list("pk", "opinion__cluster_id"):
            docs.append(
                {
                    "_op_type": "update",
                    "_index": ParentheticalGroupDocument._index._name,
                    "_id": group_id,
                    "doc": {"citeCount": counts[parent_id]},
                }
            )
        # A document missing from search is skipped, not an error to stop on.
        _ok, failed = bulk(client, docs, raise_on_error=False)
        errors += len(failed) if isinstance(failed, list) else failed
    if errors:
        print(f"Search has no document for {errors} citeCount updates.")


def repair(cluster_ids: list[int], restored: bool) -> None:
    """Fix the rows outside the listed clusters that point at them.

    It computes parenthetical groups again, copies citation_count to search,
    and finds the citations again in the opinions and RECAP documents that
    cite a listed cluster. Each step sets the current state, so it is safe
    to run again.
    :param restored: The clusters came back, so they get their own
    parenthetical groups back too.
    """
    described = set(cluster_ids) if restored else set()
    cited: set[int] = set()
    citing: set[int] = set()
    documents: set[int] = set()
    for cluster_id in cluster_ids:
        backup = read_backup(cluster_id)
        if backup is None:
            continue
        described.update(backup["described_clusters"])
        cited.update(backup["cited_clusters"])
        citing.update(backup["citing_opinions"])
        documents.update(backup["citing_documents"])
    throttle = CeleryThrottle(queue_name=QUEUE)
    print(f"Computing the parenthetical groups of {len(described)} clusters")
    for cluster in OpinionCluster.objects.filter(pk__in=described).iterator():
        throttle.maybe_wait()
        create_parenthetical_groups(cluster)
    print(f"Copying citeCount of {len(cited)} clusters to search")
    push_cite_counts(cited)
    citing_ids = sorted(
        Opinion.objects.filter(pk__in=citing).values_list("pk", flat=True)
    )
    print(f"Finding the citations again in {len(citing_ids)} opinions")
    for start in range(0, len(citing_ids), CITING_CHUNK):
        throttle.maybe_wait()
        # The text did not change, so no new embeddings are needed.
        find_citations_and_parentheticals_for_opinion_by_pks.apply_async(
            args=[citing_ids[start : start + CITING_CHUNK]],
            kwargs={"compute_embeddings": False},
            queue=QUEUE,
        )
    # Citation finding updates cites in search only when it resolves some
    # citation, and the database rows are already right, so index them.
    print(f"Updating cites of {len(citing_ids)} opinions in search")
    for opinion_id in citing_ids:
        throttle.maybe_wait()
        index_related_cites_fields.delay(OpinionsCited.__name__, opinion_id)
    print(f"Updating cites of {len(documents)} RECAP documents in search")
    for document_id in sorted(documents):
        throttle.maybe_wait()
        index_related_cites_fields.delay(
            OpinionsCitedByRECAPDocument.__name__, document_id
        )


def print_actions(actions: Counter, dockets: int, path: Path) -> None:
    """Print the count of each action and where the report is."""
    for action, count in sorted(actions.items()):
        print(f"  {action}: {count}")
    print(f"  dockets with them: {dockets}")
    print(f"Report: {path}")


def run_delete(write: bool, limit: int | None) -> Counter:
    """Delete the listed clusters, or count what a delete would do.

    :param limit: Stop after this number of clusters change.
    :return: The number of clusters for each action.
    """
    # A shell that waited can hold a connection that the server closed.
    close_old_connections()
    rows = load_rows()
    done = set(changed_ids() or [])
    path = RUN_REPORT if write else REPORT_DIR / f"{ISSUE}-dry-run.csv"
    # A dry run replaces its report. A real run adds to it, so a resumed run
    # keeps the rows of the run before.
    new_file = not write or not path.exists()
    throttle = CeleryThrottle(queue_name=QUEUE) if write else None
    actions: Counter = Counter()
    deleted: set[int] = set()
    changed: list[int] = []
    dockets = 0
    with path.open("a" if write else "w", newline="", buffering=1) as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(REPORT_COLUMNS)
        for i, (cluster_id, sha1) in enumerate(rows, start=1):
            if throttle:
                # Each delete queues tasks that remove it from search.
                throttle.maybe_wait()
            # The report row is written before the commit. So the report can
            # list a delete that did not commit, which rollback() skips, but
            # it never misses one.
            with transaction.atomic():
                docket_id, docket_goes, action = delete_one(
                    cluster_id, sha1, write, deleted, done
                )
                writer.writerow(
                    [cluster_id, sha1, docket_id, docket_goes, action]
                )
            actions[action] += 1
            if action in ("changed", "would change"):
                deleted.add(cluster_id)
                changed.append(cluster_id)
                dockets += docket_goes
            if i % 500 == 0:
                print(f"{i} of {len(rows)}")
            if limit and len(changed) >= limit:
                break
    print("DONE." if write else "DRY RUN, nothing changed.")
    print_actions(actions, dockets, path)
    if write:
        repair(changed, restored=False)
    return actions


def run_restore(dry_run: bool, all_rows: bool, limit: int | None) -> Counter:
    """Restore the deleted clusters, or count what a restore would do.

    :return: The number of clusters for each action.
    """
    close_old_connections()
    rows = load_rows()
    listed = changed_ids()
    if all_rows:
        # The newest delete comes back first, so that a docket or a citation
        # that two listed clusters share is back before the one that needs it.
        deleted_at: dict[int, float] = {}
        for cluster_id, _sha1 in rows:
            if backup := read_backup(cluster_id):
                deleted_at[cluster_id] = backup["deleted_at"]
        order = sorted(deleted_at, key=deleted_at.__getitem__, reverse=True)
        order += [c for c, _ in rows if c not in deleted_at]
        to_restore = set(order)
    else:
        to_restore = set(listed or [])
        order = list(reversed(listed or []))
        order += [c for c, _ in rows if c not in to_restore]
    name = "rollback-dry-run" if dry_run else "rollback"
    path = REPORT_DIR / f"{ISSUE}-{name}.csv"
    new_file = dry_run or not path.exists()
    throttle = None if dry_run else CeleryThrottle(queue_name=QUEUE)
    sha1s = dict(rows)
    actions: Counter = Counter()
    changed: list[int] = []
    dockets = 0
    with path.open("w" if dry_run else "a", newline="", buffering=1) as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(REPORT_COLUMNS)
        for i, cluster_id in enumerate(order, start=1):
            if throttle:
                # Each restore queues tasks that add it to search.
                throttle.maybe_wait()
            listed_row = cluster_id in to_restore
            try:
                with transaction.atomic():
                    docket_id, docket_back, action = restore_one(
                        cluster_id, write=not dry_run and listed_row
                    )
            except IntegrityError as e:
                # For example, a citation from another filing whose backup
                # is not restored. The rest can still come back.
                print(f"Cluster {cluster_id} could not be restored: {e}")
                docket_id, docket_back = None, False
                action = "skipped: restore failed"
            if not listed_row and action == "would change":
                action = NOT_LISTED
            elif not listed_row and action == "skipped: already done":
                action = "skipped: not deleted"
            # Written after the commit: the run report is the ledger of
            # apply(), and this report only tells what rollback() did.
            row = [cluster_id, sha1s.get(cluster_id), docket_id, docket_back]
            writer.writerow([*row, action])
            actions[action] += 1
            if action in ("changed", "would change"):
                changed.append(cluster_id)
                dockets += docket_back
            if i % 500 == 0:
                print(f"{i} of {len(order)}")
            if limit and len(changed) >= limit:
                break
    print(
        "ROLLBACK DRY RUN, nothing changed." if dry_run else "ROLLBACK DONE."
    )
    print_actions(actions, dockets, path)
    if actions[NOT_LISTED]:
        print(
            "Clusters that are deleted, but that the run report does not "
            f"list: {actions[NOT_LISTED]}. They stay deleted."
        )
        print("To restore them too, type: rollback(all_rows=True)")
    if not dry_run:
        repair(changed, restored=True)
    return actions


def dry_run(limit: int | None = None) -> Counter:
    """Report what apply() would delete. Writes nothing to the database."""
    actions = run_delete(write=False, limit=limit)
    # Printed here, so a dry run that fails does not say "type: apply()".
    print(EXPECTED)
    print("If the numbers match, type: apply()")
    return actions


def apply(limit: int | None = None) -> Counter:
    """Delete the clusters, and list each delete in the run report."""
    return run_delete(write=True, limit=limit)


def rollback(
    limit: int | None = None, dry_run: bool = False, all_rows: bool = False
) -> Counter:
    """Undo apply(): restore each cluster that the run report lists.

    :param all_rows: Do not read the run report. Restore each CSV cluster
    that is deleted and has a backup.
    """
    if not all_rows and changed_ids() is None:
        print(f"No run report at {RUN_REPORT}.")
        print("rollback() cannot know which clusters apply() deleted.")
        print("If you have a copy of the run report, put it there.")
        print("To restore each CSV cluster that has a backup, type:")
        print("  rollback(all_rows=True)")
        return Counter()
    return run_restore(dry_run=dry_run, all_rows=all_rows, limit=limit)


def reindex() -> None:
    """Repair search and citations for every cluster in the run report.

    For a killed apply() or rollback(): a kill can land after a delete
    queued its search tasks and before the commit, or before the repair of
    the last clusters.
    """
    close_old_connections()
    ids = changed_ids() or []
    throttle = CeleryThrottle(queue_name=QUEUE)
    # A listed cluster in the database is one whose delete did not commit,
    # which may have removed it from search, or one that rollback() put back.
    for cluster in OpinionCluster.objects.filter(pk__in=ids):
        throttle.maybe_wait()
        es_save_document.delay(
            cluster.pk, "search.OpinionCluster", "OpinionClusterDocument", True
        )
        for opinion_id in cluster.sub_opinions.values_list("pk", flat=True):
            es_save_document.delay(
                opinion_id, "search.Opinion", "OpinionDocument", True
            )
    # This also computes the groups of the listed clusters that are back.
    # After apply() they are gone, so that step finds none of them.
    repair(ids, restored=True)


stats = dry_run()
