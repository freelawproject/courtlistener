# Issue #8266. Paste this whole file into `python manage.py shell`.
# A plain console prints a module docstring back, so the file has none.
# ruff: noqa: D100
#
# Some opinions have no usable text: their text fields are empty, or hold an
# old "Error: Couldn't open file" message, or only the caption while the full
# text is in another field. apply() fixes the opinions in the input file:
# - kind "extract": extract the text again from the opinion's stored file
#   with doctor, as the scrapers do, then parse its citations again.
# - kind "citations": parse the citations again from the field that holds the
#   full text.
# It changes an opinion only if its text is still what it was when the file
# was made. It does not touch the docket or the cluster's metadata, and sends
# no search alerts.
#
# The paste only runs a dry run, which changes nothing.
# If the dry run output matches the expected numbers, type: apply()
# To change only 20 opinions first, type: apply(limit=20)
# If apply() stops, type apply() again. It skips the opinions that are done.
# Then type: reindex(last=10). A stop can fall between a save and its search
# update.
# To undo apply(), type: rollback()
# apply() writes each opinion's old text and citations to /tmp/8266-run.csv,
# and rollback() restores them from there. It is the only copy: keep the file.
# Each change queues search, citation count and embedding tasks on Celery.
import csv
import hashlib
import io
import json
import sys
import time
from collections import Counter
from pathlib import Path

import httpx
from asgiref.sync import async_to_sync
from django.db import close_old_connections, transaction
from django.db.models import F
from django.utils.dateparse import parse_datetime

from cl.citations.models import UnmatchedCitation
from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.citations.tasks import (
    store_opinion_citations_and_update_parentheticals,
)
from cl.lib.microservice_utils import microservice
from cl.lib.privacy_tools import set_blocked_status
from cl.lib.recap_utils import needs_ocr
from cl.search.models import (
    Opinion,
    OpinionCluster,
    OpinionsCited,
    Parenthetical,
)
from cl.search.tasks import index_related_cites_fields, update_es_document

ISSUE = "8266"
# One row for each opinion, with the columns id,kind,fingerprint.
CSV_SOURCE = (
    "https://github.com/user-attachments/files/36721912/8266-opinion-text.csv"
)
CSV_SHA256 = "f62ac065ce2f4d40056ffe0c0437535ef24a7d7d2d0e9e747345b2c2668dc2de"
REPORT_DIR = Path("/tmp")
RUN_REPORT = REPORT_DIR / f"{ISSUE}-run.csv"
REPORT_COLUMNS = [
    "id",
    "kind",
    "expected",
    "found",
    "after",
    "action",
    "backup",
]
NOT_LISTED = "skipped: not in the run report"
KINDS = {"extract", "citations"}
# The text fields an opinion's fingerprint covers.
TEXT_FIELDS = [
    "plain_text",
    "html",
    "html_lawbox",
    "html_columbia",
    "html_anon_2020",
    "xml_harvard",
    "xml_scan",
    "html_with_citations",
]
# The opinion fields that a fix writes, and rollback() puts back.
OPINION_FIELDS = [
    "plain_text",
    "html",
    "html_with_citations",
    "extracted_by_ocr",
    "page_count",
]
FILE_ERROR_PREFIX = "Error: Couldn't open file '"
# Seconds to wait after each changed opinion.
DELAY = 0.2
EXPECTED = (
    "Expected, from the dev database on 2026-12-22: extract: would change: "
    "1716, and no skipped rows. Production can differ by a few rows. If any "
    "count is off by more than 20, do not apply: ask the author."
)
# Run reports hold whole texts.
csv.field_size_limit(sys.maxsize)


def fingerprint(opinion: Opinion) -> str:
    """Hash the opinion's text fields, to tell if they changed."""
    joined = "\x00".join(getattr(opinion, f) or "" for f in TEXT_FIELDS)
    return hashlib.sha256(joined.encode()).hexdigest()


def load_rows() -> list[tuple[int, str, str]]:
    """Read the CSV and check all of it before any row runs.

    :return: (id, kind, fingerprint) for each row.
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
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    rows = []
    for n, row in enumerate(reader, start=2):
        try:
            row_id, kind, expected = (
                int(row["id"]),
                row["kind"],
                row["fingerprint"],
            )
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"CSV line {n} is not valid: {row} ({e})") from e
        if kind not in KINDS or len(expected) != 64:
            raise ValueError(f"CSV line {n} is not valid: {row}")
        rows.append((row_id, kind, expected))
    return rows


def changed_rows() -> dict[int, dict[str, str]] | None:
    """Return the last row the run report lists as changed, by opinion id.

    :return: None when there is no run report.
    """
    if not RUN_REPORT.exists():
        return None
    with RUN_REPORT.open(newline="") as f:
        return {
            int(row["id"]): row
            for row in csv.DictReader(f)
            if row["action"] == "changed"
        }


def derived_rows(opinion_id: int) -> dict[str, list]:
    """Read the rows that parsing an opinion's citations writes."""
    unmatched = UnmatchedCitation.objects.filter(citing_opinion_id=opinion_id)
    return {
        "cited": list(
            OpinionsCited.objects.filter(citing_opinion_id=opinion_id)
            .order_by("pk")
            .values_list("cited_opinion_id", "depth")
        ),
        "parentheticals": list(
            Parenthetical.objects.filter(describing_opinion_id=opinion_id)
            .order_by("pk")
            .values_list("described_opinion_id", "text", "score")
        ),
        "unmatched": list(
            unmatched.order_by("pk").values(
                *[
                    f.attname
                    for f in UnmatchedCitation._meta.concrete_fields
                    if f.attname
                    not in (
                        "id",
                        "citing_opinion_id",
                        "date_created",
                        "date_modified",
                    )
                ]
            )
        ),
    }


def take_backup(opinion: Opinion) -> dict:
    """Save what a fix may change, so that rollback() can put it back."""
    cluster = opinion.cluster
    return {
        "opinion": {f: getattr(opinion, f) for f in OPINION_FIELDS},
        "blocked": cluster.blocked,
        "date_blocked": cluster.date_blocked.isoformat()
        if cluster.date_blocked
        else None,
        **derived_rows(opinion.pk),
    }


def extract_text(opinion: Opinion) -> None:
    """Extract the text of the opinion's stored file into the opinion.

    The same steps as cl.scrapers.tasks.extract_opinion_content, without
    updating metadata from the text, merging versions or saving the docket
    and cluster, which would rewrite their slugs.
    """
    with opinion.local_path.open(mode="rb") as document_file:
        response = async_to_sync(microservice)(
            service="document-extract", file=document_file
        )
        if not response.is_success:
            raise RuntimeError(f"doctor returned {response.status_code}")
        data = response.json()
        extracted_by_ocr = data["extracted_by_ocr"]
        if needs_ocr(data["content"]) and ".pdf" in str(opinion.local_path):
            document_file.seek(0)
            ocr = async_to_sync(microservice)(
                service="document-extract-ocr",
                file=document_file,
                params={"ocr_available": True},
            )
            if ocr.is_success:
                data, extracted_by_ocr = ocr.json(), True
    if data["err"]:
        raise RuntimeError(f"doctor error: {data['err']}")
    opinion.extracted_by_ocr = extracted_by_ocr
    if data["page_count"]:
        opinion.page_count = data["page_count"]
    extension = opinion.local_path.name.split(".")[-1]
    # Writes html or plain_text, and can block the cluster.
    set_blocked_status(opinion, data["content"], extension)
    if opinion.plain_text.startswith(FILE_ERROR_PREFIX):
        # The text went to html: the old error must not stay in plain_text.
        opinion.plain_text = ""


def save_opinion(opinion: Opinion, blocked_before: tuple) -> None:
    """Save the fixed fields, and the cluster's blocked status if it changed."""
    # A fix of old data must not send search alerts. The models do not
    # declare the flag, and the signal processor reads it with getattr().
    setattr(opinion, "skip_percolator_request", True)
    opinion.save(update_fields=[*OPINION_FIELDS, "date_modified"])
    cluster = opinion.cluster
    if (cluster.blocked, cluster.date_blocked) != blocked_before:
        setattr(cluster, "skip_percolator_request", True)
        # Model.save(), not OpinionCluster.save(), which rewrites the slug.
        super(OpinionCluster, cluster).save(
            update_fields=["blocked", "date_blocked", "date_modified"]
        )


def citation_increments(
    opinion: Opinion, cited_before: set[int], own_before: int
) -> dict[str, int]:
    """Get how much parsing raised the citation count of each cluster.

    It adds one to each cluster with an opinion this opinion did not cite
    before, and its own cluster's count is compared directly.
    """
    cited_after = set(
        OpinionsCited.objects.filter(citing_opinion_id=opinion.pk).values_list(
            "cited_opinion_id", flat=True
        )
    )
    increments = dict.fromkeys(
        Opinion.objects.filter(pk__in=cited_after - cited_before)
        .values_list("cluster_id", flat=True)
        .distinct(),
        1,
    )
    own = OpinionCluster.objects.values_list("citation_count", flat=True).get(
        pk=opinion.cluster_id
    )
    if own != own_before:
        increments[opinion.cluster_id] = own - own_before
    return {str(k): v for k, v in increments.items()}


def fix_opinion(opinion: Opinion, kind: str) -> tuple[str, dict]:
    """Fix one opinion. Call it in a transaction.

    :return: The action, and the backup with the citation count increments.
    """
    backup = take_backup(opinion)
    cited_before = {pk for pk, _ in backup["cited"]}
    own_before = opinion.cluster.citation_count
    blocked_before = (opinion.cluster.blocked, opinion.cluster.date_blocked)
    if kind == "extract":
        extract_text(opinion)
        if not (opinion.html or opinion.plain_text).strip():
            return "failed: no text in the stored file", backup
        save_opinion(opinion, blocked_before)
    store_opinion_citations_and_update_parentheticals(opinion)
    backup["increments"] = citation_increments(
        opinion, cited_before, own_before
    )
    return "changed", backup


def restore_opinion(opinion: Opinion, backup: dict) -> None:
    """Put back what fix_opinion() changed. Call it in a transaction."""
    blocked_before = (opinion.cluster.blocked, opinion.cluster.date_blocked)
    for field, value in backup["opinion"].items():
        setattr(opinion, field, value)
    opinion.cluster.blocked = backup["blocked"]
    opinion.cluster.date_blocked = (
        parse_datetime(backup["date_blocked"])
        if backup["date_blocked"]
        else None
    )
    save_opinion(opinion, blocked_before)
    described = set(
        Parenthetical.objects.filter(
            describing_opinion_id=opinion.pk
        ).values_list("described_opinion__cluster_id", flat=True)
    )
    OpinionsCited.objects.filter(citing_opinion_id=opinion.pk).delete()
    Parenthetical.objects.filter(describing_opinion_id=opinion.pk).delete()
    UnmatchedCitation.objects.filter(citing_opinion_id=opinion.pk).delete()
    OpinionsCited.objects.bulk_create(
        OpinionsCited(
            citing_opinion_id=opinion.pk, cited_opinion_id=c, depth=d
        )
        for c, d in backup["cited"]
    )
    Parenthetical.objects.bulk_create(
        Parenthetical(
            describing_opinion_id=opinion.pk,
            described_opinion_id=c,
            text=t,
            score=s,
        )
        for c, t, s in backup["parentheticals"]
    )
    UnmatchedCitation.objects.bulk_create(
        UnmatchedCitation(citing_opinion_id=opinion.pk, **row)
        for row in backup["unmatched"]
    )
    described |= set(
        Opinion.objects.filter(
            pk__in=[c for c, _, _ in backup["parentheticals"]]
        ).values_list("cluster_id", flat=True)
    )
    for cluster in OpinionCluster.objects.filter(pk__in=described):
        create_parenthetical_groups(cluster)
    increments = {int(k): v for k, v in backup["increments"].items()}
    for cluster_id, n in increments.items():
        OpinionCluster.objects.filter(pk=cluster_id).update(
            citation_count=F("citation_count") - n
        )
    transaction.on_commit(
        lambda: index_related_cites_fields.delay(
            OpinionsCited.__name__, opinion.pk, list(increments)
        )
    )


def run(write: bool, undo: bool = False, limit: int | None = None) -> Counter:
    """Run the CSV rows, and write one report row for each of them.

    :param write: False for a dry run.
    :param undo: Restore the backups that the run report holds.
    :param limit: Stop after this number of opinions change.
    :return: The number of rows for each kind and action.
    """
    # A shell that waited can hold a connection that the server closed.
    close_old_connections()
    rows = load_rows()
    done = changed_rows() or {}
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
    to_change = 0
    with path.open("a" if write else "w", newline="", buffering=1) as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(REPORT_COLUMNS)
        for i, (row_id, kind, expected) in enumerate(rows, start=1):
            with transaction.atomic():
                opinion = (
                    Opinion.objects.select_for_update(of=("self",))
                    .select_related("cluster")
                    .filter(pk=row_id)
                    .first()
                )
                found = fingerprint(opinion) if opinion else ""
                after, backup = "", {}
                fixed = done.get(row_id, {})
                if opinion is None:
                    action = "skipped: missing"
                elif undo and not fixed:
                    action = (
                        NOT_LISTED
                        if found != expected
                        else "skipped: already done"
                    )
                elif undo and found == expected:
                    action = "skipped: already done"
                elif undo and found != fixed.get("after"):
                    action = "skipped: value changed"
                elif not undo and found != expected:
                    action = (
                        "skipped: already done"
                        if fixed and found == fixed.get("after")
                        else "skipped: value changed"
                    )
                elif not write:
                    action = "would change"
                elif undo:
                    restore_opinion(opinion, json.loads(fixed["backup"]))
                    action, after = "changed", fingerprint(opinion)
                else:
                    try:
                        action, backup = fix_opinion(opinion, kind)
                    except Exception as e:
                        action = f"failed: {type(e).__name__}: {e}"[:200]
                    if action == "changed":
                        opinion.refresh_from_db()
                        after = fingerprint(opinion)
                    else:
                        transaction.set_rollback(True)
                # The report row is written before the commit. So the report
                # can list a change that did not commit, which the next run
                # redoes, but it never misses a change.
                writer.writerow(
                    [
                        row_id,
                        kind,
                        expected,
                        found,
                        after,
                        action,
                        json.dumps(backup, default=str),
                    ]
                )
            actions[
                f"{kind}: {action.split(':', 2)[0] if action.startswith('failed') else action}"
            ] += 1
            if action in ("changed", "would change"):
                to_change += 1
            if action == "changed":
                time.sleep(DELAY)
            if i % 100 == 0:
                print(f"{i} of {len(rows)}")
            if limit and to_change >= limit:
                break
    print("DONE." if write else "DRY RUN, nothing changed.")
    for action, count in sorted(actions.items()):
        print(f"  {action}: {count}")
    print(f"Report: {path}")
    return actions


def dry_run(limit: int | None = None) -> Counter:
    """Report what apply() would change. Writes nothing to the database."""
    actions = run(write=False, limit=limit)
    # Printed here, so a dry run that fails does not say "type: apply()".
    print(EXPECTED)
    print("If the numbers match, type: apply()")
    return actions


def apply(limit: int | None = None) -> Counter:
    """Fix the opinions, and keep each one's backup in the run report."""
    return run(write=True, limit=limit)


def rollback(limit: int | None = None, dry_run: bool = False) -> Counter:
    """Undo apply(): restore each opinion it changed from the run report.

    An opinion whose text changed again after apply() is left alone.
    """
    if not RUN_REPORT.exists():
        print(f"No run report at {RUN_REPORT}.")
        print("rollback() restores the old text and citations from it, and")
        print("there is no other copy. Put a saved copy of the file there.")
        return Counter()
    return run(write=not dry_run, undo=True, limit=limit)


def reindex(last: int | None = None) -> None:
    """Send the changed opinions' text and citation fields to search again."""
    close_old_connections()
    rows = [
        r
        for path in (RUN_REPORT, REPORT_DIR / f"{ISSUE}-rollback.csv")
        if path.exists()
        for r in csv.DictReader(path.open(newline=""))
        if r["action"] == "changed"
    ]
    for row in rows[-last:] if last else rows:
        # The last argument skips the alert check: old data sends no alerts.
        update_es_document.si(
            "OpinionDocument",
            ["text", "extracted_by_ocr"],
            ("search.Opinion", int(row["id"])),
            None,
            None,
            True,
        ).apply_async()
        index_related_cites_fields.delay(
            OpinionsCited.__name__, int(row["id"])
        )
        time.sleep(DELAY)
    print("DONE.")


stats = dry_run()
