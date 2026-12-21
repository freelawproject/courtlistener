# Issue #8265. Paste this whole file into `python manage.py shell`.
# A plain console prints a module docstring back, so the file has none.
# ruff: noqa: D100
#
# Some clusters imported from CAP have wrong metadata. apply() corrects three
# fields, one row of the input file at a time:
# - citation.reporter: A.D.2d -> A.D. for first-series NY Appellate Division
#   citations. Volume and page stay.
# - cluster.filepath_json_harvard: the pointer goes to another CAP case printed
#   on the same page. apply() points it to the right CAP case.
# - cluster.date_filed: set to the decision date of the CAP case.
#
# The paste only runs a dry run, which changes nothing.
# If the dry run output matches the expected numbers, type: apply()
# To change only 100 rows first, type: apply(limit=100)
# If apply() stops, type apply() again. It skips the rows that are done.
# To undo apply(), type: rollback()
# apply() lists each row it changes in /tmp/8265-run.csv, and rollback()
# reverts only the rows in that list. Keep the file.
# If apply() or rollback() was stopped, then after it finishes type:
# reindex(last=10). A stop can fall between a save and its search update, and
# the next run skips that row as done. reindex() alone sends every row again.
# Changed dates and citations queue search updates on the Celery queue in
# CELERY_ETL_TASK_QUEUE (etl_tasks). Alerts are not sent for them.
import csv
import hashlib
import io
import time
from collections import Counter
from datetime import date
from pathlib import Path

import httpx
from django.conf import settings
from django.db import close_old_connections, transaction

from cl.lib.celery_utils import CeleryThrottle
from cl.search.models import Citation, OpinionCluster, ParentheticalGroup
from cl.search.tasks import update_children_docs_by_query, update_es_document

ISSUE = "8265"
# One row for each value, with the columns model,id,field,old,new.
CSV_SOURCE = "https://github.com/user-attachments/files/36721901/8265-cap-corrections.csv"
CSV_SHA256 = "f5634ca1e61c33c140df90d566e84549fda517e9bee5b59bb0a24dd6fb0646b8"
REPORT_DIR = Path("/tmp")
RUN_REPORT = REPORT_DIR / f"{ISSUE}-run.csv"
REPORT_COLUMNS = [
    "model",
    "id",
    "field",
    "expected",
    "target",
    "found",
    "action",
]
NOT_LISTED = "skipped: not in the run report"
POINTER = "filepath_json_harvard"
# A value as the CSV holds it: a date for date_filed, a string otherwise.
type Value = date | str | None
# The fields that each model may change, and how to read a CSV cell for each.
FIELDS = {
    ("cluster", "date_filed"): lambda text: (
        date.fromisoformat(text) if text else None
    ),
    ("cluster", POINTER): str,
    ("citation", "reporter"): str,
}
# Seconds to wait after each save that queues search updates on
# CELERY_ETL_TASK_QUEUE. A pointer is not indexed, so its save queues nothing.
DELAY = 0.1
EXPECTED = (
    "Expected, from the dev database on 2026-12-21: would change: "
    "6680 date_filed, 7040 filepath_json_harvard, 8685 reporter, and no "
    "skipped rows. Production can differ by a few rows. If any count is off "
    "by more than 100, do not apply: ask the author."
)


def load_rows() -> list[tuple[str, int, str, Value, Value]]:
    """Read the CSV and check all of it before any row runs.

    :return: (model, id, field, old value, new value) for each row, in file
    order. Pointer rows are ordered so that a cluster leaves a CAP case before
    another cluster takes it.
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
    for n, row in enumerate(reader, start=2):
        try:
            parse = FIELDS[(row["model"], row["field"])]
            old, new = parse(row["old"]), parse(row["new"])
            rows.append((row["model"], int(row["id"]), row["field"], old, new))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"CSV line {n} is not valid: {row} ({e})") from e
        if old == new:
            raise ValueError(f"CSV line {n} has the same old and new value")
    return rows


def changed_keys() -> set[tuple[str, int, str]] | None:
    """Return the rows that the run report lists as changed by apply().

    :return: (model, id, field) for each row, or None when there is no run
    report.
    """
    if not RUN_REPORT.exists():
        return None
    with RUN_REPORT.open(newline="") as f:
        return {
            (row["model"], int(row["id"]), row["field"])
            for row in csv.DictReader(f)
            if row["action"] == "changed"
        }


def current_value(record: OpinionCluster | Citation, field: str) -> Value:
    """Read a field the way the CSV holds it. A file field gives its path."""
    value = getattr(record, field)
    return (value.name or "") if field == POINTER else value


def change_cluster(
    row_id: int,
    field: str,
    expected: Value,
    target: Value,
    write: bool,
    left: dict[Value, set[int]],
) -> tuple[Value, str]:
    """Move one cluster field from expected to target.

    :param left: The clusters that this run moved away from each CAP case,
    or would move in a dry run.
    :return: The value found, and what happened to the row.
    """
    clusters = OpinionCluster.objects.filter(pk=row_id)
    if write:
        # Lock the row, so that no other writer changes it between the check
        # and the save.
        clusters = clusters.select_for_update()
    cluster = clusters.first()
    if cluster is None:
        return None, "skipped: missing"
    found = current_value(cluster, field)
    if found == target:
        return found, "skipped: already done"
    if found != expected:
        return found, "skipped: value changed"
    if field == POINTER:
        # Two clusters on one CAP case are duplicates, so never make one. A
        # cluster that this run moved away earlier frees the case, also in a
        # dry run, where it still holds it in the database.
        holders = set(
            OpinionCluster.objects.filter(**{POINTER: target})
            .exclude(pk=row_id)
            .values_list("pk", flat=True)
        )
        if holders - left.get(target, set()):
            return found, "skipped: CAP case used by another cluster"
    if write:
        setattr(cluster, field, target)
        # A fix of old data must not send search alerts. The models do not
        # declare the flag, and the signal processor reads it with getattr().
        setattr(cluster, "skip_percolator_request", True)
        # Model.save(), not update(), so the signals update search. It skips
        # OpinionCluster.save(), which would also rewrite the slug from the
        # case name, a change that rollback() could not undo.
        super(OpinionCluster, cluster).save(
            update_fields=[field, "date_modified"]
        )
    return found, "changed" if write else "would change"


def change_citation(
    row_id: int, field: str, expected: Value, target: Value, write: bool
) -> tuple[Value, str]:
    """Move one citation's reporter from expected to target.

    :return: The value found, and what happened to the row.
    """
    citations = Citation.objects.filter(pk=row_id)
    if write:
        citations = citations.select_for_update()
    citation = citations.first()
    if citation is None:
        return None, "skipped: missing"
    found = current_value(citation, field)
    if found == target:
        return found, "skipped: already done"
    if found != expected:
        return found, "skipped: value changed"
    # A cluster has each citation once. If it already has the target one,
    # leave both as they are.
    twin = Citation.objects.filter(
        cluster_id=citation.cluster_id,
        volume=citation.volume,
        page=citation.page,
        **{field: target},
    ).exclude(pk=row_id)
    if twin.exists():
        return found, "skipped: cluster has the target citation"
    if write:
        setattr(citation, field, target)
        setattr(citation, "skip_percolator_request", True)
        citation.save(update_fields=[field, "date_modified"])
    return found, "changed" if write else "would change"


def run(
    write: bool,
    undo: bool = False,
    limit: int | None = None,
    only_keys: set[tuple[str, int, str]] | None = None,
) -> Counter:
    """Run the CSV rows, and write one report row for each of them.

    :param write: False for a dry run.
    :param undo: Put the old values back. The rows run in reverse order, so
    a pointer chain unwinds from its end.
    :param limit: Stop after this number of rows change.
    :param only_keys: Change only these rows. The other rows are checked and
    reported, and never written.
    :return: The number of rows for each field and action.
    """
    # A shell that waited can hold a connection that the server closed.
    close_old_connections()
    rows = load_rows()
    if undo:
        rows.reverse()
    if write:
        path = REPORT_DIR / f"{ISSUE}-rollback.csv" if undo else RUN_REPORT
    else:
        name = "rollback-dry-run" if undo else "dry-run"
        path = REPORT_DIR / f"{ISSUE}-{name}.csv"
    # A dry run replaces its report. A real run adds to it, so a resumed run
    # keeps the rows of the run before.
    new_file = not write or not path.exists()
    actions = Counter()
    left: dict[Value, set[int]] = {}
    to_change = 0
    with path.open("a" if write else "w", newline="", buffering=1) as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(REPORT_COLUMNS)
        for i, (model, row_id, field, old, new) in enumerate(rows, start=1):
            expected, target = (new, old) if undo else (old, new)
            listed = only_keys is None or (model, row_id, field) in only_keys
            # The report row is written before the commit. So the report can
            # list a change that did not commit, which rollback() skips, but
            # it never misses a change.
            with transaction.atomic():
                if model == "cluster":
                    found, action = change_cluster(
                        row_id, field, expected, target, write and listed, left
                    )
                else:
                    found, action = change_citation(
                        row_id, field, expected, target, write and listed
                    )
                if not listed and action == "would change":
                    action = NOT_LISTED
                if field == POINTER and action in ("changed", "would change"):
                    left.setdefault(expected, set()).add(row_id)
                writer.writerow(
                    [model, row_id, field, expected, target, found, action]
                )
            actions[f"{field}: {action}"] += 1
            if action in ("changed", "would change"):
                to_change += 1
            if action == "changed" and field != POINTER:
                time.sleep(DELAY)
            if i % 1000 == 0:
                print(f"{i} of {len(rows)}")
            if limit and to_change >= limit:
                break
    print("DONE." if write else "DRY RUN, nothing changed.")
    for action, count in sorted(actions.items()):
        print(f"  {action}: {count}")
    print(f"Report: {path}")
    not_listed = sum(n for a, n in actions.items() if a.endswith(NOT_LISTED))
    if not_listed:
        print(
            "Rows that hold the new value, but that the run report does not "
            f"list as changed: {not_listed}. They keep their value."
        )
        print("To revert them too, type: rollback(all_rows=True)")
    return actions


def dry_run(limit: int | None = None) -> Counter:
    """Report what apply() would change. Writes nothing to the database."""
    actions = run(write=False, limit=limit)
    # Printed here, so a dry run that fails does not say "type: apply()".
    print(EXPECTED)
    print("If the numbers match, type: apply()")
    return actions


def apply(limit: int | None = None) -> Counter:
    """Change the rows for real, and list each change in the run report."""
    return run(write=True, limit=limit)


def rollback(
    limit: int | None = None, dry_run: bool = False, all_rows: bool = False
) -> Counter:
    """Undo apply(): put the old value back on each row that it changed.

    The run report says which rows apply() changed. A row that had the new
    value before apply() is not in it, and keeps its value.
    :param all_rows: Do not read the run report. Revert each CSV row that
    holds the new value.
    """
    only_keys = None if all_rows else changed_keys()
    if only_keys is None and not all_rows:
        print(f"No run report at {RUN_REPORT}.")
        print("rollback() cannot know which rows apply() changed.")
        print("If you have a copy of the run report, put it there.")
        print("To revert each row that holds the new value, type:")
        print("  rollback(all_rows=True)")
        return Counter()
    return run(write=not dry_run, undo=True, limit=limit, only_keys=only_keys)


def reindex(last: int | None = None) -> None:
    """Send the search fields of the changed rows to search again.

    It reads the rows that the run and rollback reports list as changed, and
    sends the current database values of their clusters, so it is right after
    apply() and after rollback() alike.
    :param last: Only the last rows of each report, e.g. after a stopped run.
    """
    close_old_connections()
    cluster_ids = {}
    for path in (RUN_REPORT, REPORT_DIR / f"{ISSUE}-rollback.csv"):
        if not path.exists():
            continue
        with path.open(newline="") as f:
            rows = [
                row
                for row in csv.DictReader(f)
                if row["action"] == "changed" and row["field"] != POINTER
            ]
        for row in rows[-last:] if last else rows:
            pk = int(row["id"])
            if row["model"] == "citation":
                pk = Citation.objects.get(pk=pk).cluster_id
            cluster_ids[pk] = None
    throttle = CeleryThrottle(queue_name=settings.CELERY_ETL_TASK_QUEUE)
    fields = ["dateFiled", "citation"]
    for i, pk in enumerate(cluster_ids, start=1):
        throttle.maybe_wait()
        # The last argument skips the alert check: old data sends no alerts.
        update_es_document.si(
            "OpinionClusterDocument",
            fields,
            ("search.OpinionCluster", pk),
            None,
            None,
            True,
        ).apply_async(queue=settings.CELERY_ETL_TASK_QUEUE)
        update_children_docs_by_query.si(
            "OpinionDocument", pk, list(fields)
        ).apply_async(queue=settings.CELERY_ETL_TASK_QUEUE)
        groups = ParentheticalGroup.objects.filter(opinion__cluster_id=pk)
        for group_id in groups.values_list("pk", flat=True):
            update_es_document.si(
                "ParentheticalGroupDocument",
                ["date_filed", "citation"],
                ("search.ParentheticalGroup", group_id),
                ("search.OpinionCluster", pk),
                {"date_filed": ["dateFiled"], "citation": ["citation"]},
                True,
            ).apply_async(queue=settings.CELERY_ETL_TASK_QUEUE)
        if i % 1000 == 0:
            print(f"{i} of {len(cluster_ids)}")
    print(f"DONE. Sent {len(cluster_ids)} clusters to search again.")


stats = dry_run()
