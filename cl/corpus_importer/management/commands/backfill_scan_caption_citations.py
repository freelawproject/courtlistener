"""Add the citations that scans imported before #8600 lost (#8619).

Until #8600, the scan importer read only `<citation>` elements, so a scan
whose parallel citations the portal left untagged in a caption paragraph,
e.g. `<p>158 Ohio St.3d 1436 2020-Ohio-877</p>`, was imported without
them. A re-import doesn't add them: imported scans are skipped, and an
overwrite never adds citations.
"""

import csv
import enum
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from bs4 import BeautifulSoup
from django.conf import settings
from django.core.management import CommandError, CommandParser
from django.db import DEFAULT_DB_ALIAS, transaction
from django.utils import timezone
from eyecite.models import FullCaseCitation

from cl.corpus_importer.management.commands.import_scanned_opinions import (
    REPLICA_DB_ALIAS,
    acquire_scan_import_locks,
    docket_numbers_disagree,
    find_full_citations,
    get_citation_strings,
    read_stored_scan_xml,
)
from cl.corpus_importer.utils import (
    add_citations_to_cluster,
    winnow_case_name,
)
from cl.lib.command_utils import VerboseCommand, logger
from cl.scrapers.utils import case_names_are_too_different
from cl.search.models import Citation, OpinionCluster

# A citation's volume, reporter and page, as stored in a Citation row.
# Strings aren't compared, since a stored neutral citation prints as
# "2021 Ohio 1082" and eyecite reads it as "2021-Ohio-1082".
type CitationKey = tuple[str, str, str]

CSV_FIELDS = [
    "cluster_id",
    "court_id",
    "source",
    "date_created",
    "scan_file",
    "citation",
    "origin",
    "label",
    "other_cluster_ids",
    "result",
]
PROGRESS_EVERY = 100


class Origin(enum.StrEnum):
    """Where the scan XML holds a citation."""

    # A `<citation>` element
    TAG = "tag"
    # A caption paragraph that is only citations
    CAPTION = "caption"


class Label(enum.StrEnum):
    """What a citation the cluster lacks is, in the order they are checked.

    Only `ADD` is added; the others are reported for review.
    """

    # The cluster lacks a citation of a `<citation>` element, which the
    # importer always read: another bug.
    FROM_TAG = "from_tag"
    # The XML gives more than one citation of its reporter, e.g. a caption
    # that prints the neighbouring table entries' citations too.
    AMBIGUOUS = "ambiguous"
    # The cluster has another citation of its reporter.
    CONFLICT = "conflict"
    # Another cluster that may be the same case has it: the scan may have
    # been added as a duplicate.
    DUPLICATE = "duplicate"
    # None of the above: the citation was lost, add it. Other clusters may
    # have it when they are clearly other cases, e.g. the decisions printed
    # on one table page and announced under one neutral citation.
    ADD = "add"


class Result(enum.StrEnum):
    """What the command did with a citation the cluster lacks."""

    ADDED = "added"
    WOULD_ADD = "would_add"
    # `add_citations_to_cluster` logs its failures instead of raising them
    ADD_FAILED = "add_failed"
    REPORTED = "reported"


@dataclass
class ScanCitation:
    """A citation read from a scan XML."""

    cite: FullCaseCitation
    key: CitationKey
    origin: Origin


@dataclass
class MissingCitation:
    """A citation of the scan XML that the cluster lacks."""

    scan_cite: ScanCitation
    label: Label
    other_cluster_ids: list[int] = field(default_factory=list)
    result: Result = Result.REPORTED


@dataclass(frozen=True)
class CaseIdentity:
    """What tells a cluster's case apart from another's."""

    cluster_id: int
    docket_number: str
    case_name: str


# The clusters a run labeled `ADD` for each citation, so a later cluster of
# the same case lacking it is labeled `DUPLICATE` in a dry run too, as in a
# real run, where the citation is in the database by then.
type Claims = dict[CitationKey, list[CaseIdentity]]


def case_identity(cluster: OpinionCluster) -> CaseIdentity:
    """Get what tells a cluster's case apart.

    Args:
        cluster: A cluster, with its docket.

    Returns:
        Its id, docket number and case name, or its full case name if it
        has no short one.
    """
    return CaseIdentity(
        cluster.pk,
        cluster.docket.docket_number or "",
        cluster.case_name or cluster.case_name_full or "",
    )


def case_names_differ(first: str, second: str) -> bool:
    """Tell whether two case names are at least slightly different.

    They differ when the words worth comparing of the shorter one aren't
    all in the other, so a name that only drops words, e.g. "Smith v.
    Jones" and "Smith v. Jones Co.", is the same.

    Args:
        first: A case name.
        second: Another case name.

    Returns:
        Whether they differ. A name without words to compare, e.g. an
        empty one, can't be told apart, so it doesn't differ.
    """
    if not winnow_case_name(first.lower()) or not winnow_case_name(
        second.lower()
    ):
        return False
    return case_names_are_too_different(first, second, threshold=1.0)


def may_be_same_case(first: CaseIdentity, second: CaseIdentity) -> bool:
    """Tell whether two clusters may be the same case.

    They are told apart only when both their docket numbers and their case
    names differ. A missing docket number or case name can't tell them
    apart. Different decisions of one docket, e.g. a jurisdiction ruling and
    the merits, count as the same case, so they are reported for review.

    Args:
        first: A cluster's case.
        second: Another cluster's case.

    Returns:
        Whether they may be the same case.
    """
    return not (
        docket_numbers_disagree(first.docket_number, second.docket_number)
        and case_names_differ(first.case_name, second.case_name)
    )


def citation_key(cite: FullCaseCitation) -> CitationKey | None:
    """Get the key a Citation row of the citation would have.

    Uses the corrected reporter and page, as stored by
    `add_citations_to_cluster`, which is given the corrected citation: e.g.
    "11 Misc 3d 134[A]" is stored as "11 Misc. 3d 134(A)".

    Args:
        cite: A citation found by eyecite.

    Returns:
        The volume, reporter and page, or None if one is missing.
    """
    volume = cite.groups.get("volume")
    page = cite.corrected_page()
    reporter = cite.corrected_reporter()
    if not (volume and page and reporter):
        return None
    return volume, reporter, page


def split_citation_strings(soup: BeautifulSoup) -> tuple[list[str], list[str]]:
    """Split the importer's citation strings into tagged and caption ones.

    `get_citation_strings` gives the `<citation>` elements' text first, then
    the caption paragraphs that are only citations. Splitting its result,
    instead of reading the caption here, keeps the importer's rule for those
    paragraphs in one place.

    Args:
        soup: The parsed XML.

    Returns:
        The strings of the `<citation>` elements, and those of the caption
        paragraphs.
    """
    cite_strings = get_citation_strings(soup)
    # Must keep the filter `get_citation_strings` applies to the elements,
    # or caption citations would be counted as tagged, or the reverse
    tag_count = sum(
        1
        for element in soup.select("citation")
        if element.get_text(" ", strip=True)
    )
    return cite_strings[:tag_count], cite_strings[tag_count:]


def read_scan_citations(xml: str) -> list[ScanCitation]:
    """Read the citations of a scan XML as the importer does now.

    Unlike `parse_citations`, a tagged string that isn't fully parsed isn't
    logged as an error: the importer already did when it imported the scan.
    A caption string is always fully parsed, since it is read only when it
    holds nothing but citations.

    Args:
        xml: The scan XML.

    Returns:
        The citations, those of `<citation>` elements first, without
        repeating a key. A citation found in both places counts as tagged.
    """
    soup = BeautifulSoup(xml, "lxml-xml")
    cites: dict[CitationKey, ScanCitation] = {}
    tagged, caption = split_citation_strings(soup)
    for origin, cite_strings in (
        (Origin.TAG, tagged),
        (Origin.CAPTION, caption),
    ):
        for cite_str in cite_strings:
            found, _ = find_full_citations(re.sub(r"\s+", " ", cite_str))
            for cite in found:
                if (key := citation_key(cite)) and key not in cites:
                    cites[key] = ScanCitation(cite, key, origin)
    return list(cites.values())


def find_missing_citations(
    cluster: CaseIdentity,
    scan_cites: list[ScanCitation],
    database: str,
    claims: Claims,
) -> list[MissingCitation]:
    """Find and label the scan's citations that the cluster lacks.

    A citation is labeled `ADD` only when adding it is safe: the cluster has
    no citation of its reporter, the scan gives one citation of that
    reporter, and no other cluster that may be the same case (see
    `may_be_same_case`) has it or was labeled `ADD` for it in this run.

    Caveat: of two clusters of the same case lacking one citation, the
    first one read gets it, and the other is labeled `DUPLICATE`. The
    clusters labeled `ADD` are only known within a run, so a dry run
    resumed with --start-after can label `ADD` what a single run wouldn't.

    Args:
        cluster: The cluster of the scan.
        scan_cites: The citations of the scan (see `read_scan_citations`).
        database: The database to read the citations from.
        claims: The clusters labeled `ADD` for each citation in this run.

    Returns:
        The missing citations, labeled, in the order of `scan_cites`.
    """
    cluster_id = cluster.cluster_id
    cluster_keys = set(
        Citation.objects.using(database)
        .filter(cluster_id=cluster_id)
        .values_list("volume", "reporter", "page")
    )
    cluster_reporters = {reporter for _, reporter, _ in cluster_keys}
    scan_reporter_counts: dict[str, int] = {}
    for scan_cite in scan_cites:
        reporter = scan_cite.key[1]
        scan_reporter_counts[reporter] = (
            scan_reporter_counts.get(reporter, 0) + 1
        )

    missing = []
    for scan_cite in scan_cites:
        if scan_cite.key in cluster_keys:
            continue
        volume, reporter, page = scan_cite.key
        if scan_cite.origin == Origin.TAG:
            missing.append(MissingCitation(scan_cite, Label.FROM_TAG))
        elif scan_reporter_counts[reporter] > 1:
            # Checked before the other clusters, since a table entry's
            # neighbors have those citations and aren't duplicates
            missing.append(MissingCitation(scan_cite, Label.AMBIGUOUS))
        elif reporter in cluster_reporters:
            missing.append(MissingCitation(scan_cite, Label.CONFLICT))
        elif same_case_ids := sorted(
            other.cluster_id
            for other in citation_holders(
                scan_cite.key, cluster_id, database, claims
            )
            if may_be_same_case(cluster, other)
        ):
            missing.append(
                MissingCitation(scan_cite, Label.DUPLICATE, same_case_ids)
            )
        else:
            missing.append(MissingCitation(scan_cite, Label.ADD))
    return missing


def citation_holders(
    key: CitationKey, cluster_id: int, database: str, claims: Claims
) -> list[CaseIdentity]:
    """Get the other clusters that have a citation, or were labeled for it.

    Args:
        key: The citation.
        cluster_id: The cluster to leave out.
        database: The database to read the citations from.
        claims: The clusters labeled `ADD` for each citation in this run.

    Returns:
        Each other cluster once.
    """
    volume, reporter, page = key
    holders = {
        cluster_id_: CaseIdentity(
            cluster_id_, docket_number or "", case_name or case_name_full or ""
        )
        for cluster_id_, docket_number, case_name, case_name_full in (
            Citation.objects.using(database)
            .filter(volume=volume, reporter=reporter, page=page)
            .exclude(cluster_id=cluster_id)
            .values_list(
                "cluster_id",
                "cluster__docket__docket_number",
                "cluster__case_name",
                "cluster__case_name_full",
            )
        )
    }
    for claim in claims.get(key, []):
        if claim.cluster_id != cluster_id:
            holders.setdefault(claim.cluster_id, claim)
    return list(holders.values())


def add_missing_citations(
    cluster: CaseIdentity, scan_cites: list[ScanCitation], claims: Claims
) -> list[MissingCitation]:
    """Add the citations a cluster lacks that are safe to add.

    The citations are labeled again on the default database first, since
    a replica can be behind, and the importer may have added a citation
    since. The cluster's `date_modified` is updated when one is added, so
    API clients syncing by it see the change.

    Safe to run while `import_scanned_opinions` runs: the scan's citations
    are locked with the importer's keys until the citations are added, so
    an import of a case with one of them waits for this, or this for it,
    and the later one sees the other's cluster.

    Args:
        cluster: The cluster of the scan.
        scan_cites: The citations of the scan (see `read_scan_citations`).
        claims: The clusters labeled `ADD` for each citation in this run.

    Returns:
        The missing citations, labeled again, with what was done with each.
    """
    cluster_id = cluster.cluster_id
    with transaction.atomic():
        # Every citation of the scan is locked, not only those labeled
        # `ADD` on the replica, since the labels can change here. Sorted
        # like the importer's keys, so the two can't deadlock.
        acquire_scan_import_locks(
            sorted(
                {
                    f"scan_import:citation:{c.cite.corrected_citation()}"
                    for c in scan_cites
                }
            )
        )
        missing = find_missing_citations(
            cluster, scan_cites, DEFAULT_DB_ALIAS, claims
        )
        to_add = [m for m in missing if m.label == Label.ADD]
        if not to_add:
            return missing
        add_citations_to_cluster(
            [m.scan_cite.cite.corrected_citation() for m in to_add], cluster_id
        )
        added_keys = set(
            Citation.objects.filter(cluster_id=cluster_id).values_list(
                "volume", "reporter", "page"
            )
        )
        for m in to_add:
            m.result = (
                Result.ADDED
                if m.scan_cite.key in added_keys
                else Result.ADD_FAILED
            )
        if any(m.result == Result.ADDED for m in to_add):
            OpinionCluster.objects.filter(pk=cluster_id).update(
                date_modified=timezone.now()
            )
    return missing


def scan_clusters(
    database: str, start_after: int | None, stop_before: int | None
) -> Iterator[OpinionCluster]:
    """Iterate over the clusters with a stored scan XML, by id.

    Covers clusters a scan was merged into as well as those it created.

    Args:
        database: The database to read.
        start_after: Leave out the clusters up to this id.
        stop_before: Leave out the clusters from this id on.

    Returns:
        The clusters, with their docket's court id and docket number.
    """
    clusters = (
        OpinionCluster.objects.using(database)
        .exclude(filepath_xml_scan="")
        .exclude(filepath_xml_scan__isnull=True)
        .select_related("docket")
        .only(
            "pk",
            "source",
            "date_created",
            "filepath_xml_scan",
            "case_name",
            "case_name_full",
            "docket__court_id",
            "docket__docket_number",
        )
        .order_by("pk")
    )
    if start_after is not None:
        clusters = clusters.filter(pk__gt=start_after)
    if stop_before is not None:
        clusters = clusters.filter(pk__lt=stop_before)
    return clusters.iterator(chunk_size=500)


def open_report(path: str) -> tuple[TextIO, csv.DictWriter]:
    """Open the CSV report for appending, so a resumed run adds to it.

    Args:
        path: The CSV path. Its header is written if it's new or empty.

    Returns:
        The open file and its writer.
    """
    report = Path(path)
    is_new = not report.exists() or report.stat().st_size == 0
    f = report.open("a", newline="", encoding="utf-8")
    writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
    if is_new:
        writer.writeheader()
    return f, writer


def report_row(
    cluster: OpinionCluster, missing: MissingCitation | None, label: str = ""
) -> dict[str, Any]:
    """Make a CSV row for a missing citation, or for a cluster's problem.

    Args:
        cluster: The cluster.
        missing: The missing citation, or None for a cluster-wide row.
        label: The label of a cluster-wide row, e.g. "xml_missing".

    Returns:
        The row.
    """
    row: dict[str, Any] = {
        "cluster_id": cluster.pk,
        "court_id": cluster.docket.court_id,
        "source": cluster.source,
        "date_created": cluster.date_created.isoformat(),
        "scan_file": cluster.filepath_xml_scan.name,
        "label": label,
        "result": Result.REPORTED,
    }
    if missing is None:
        return row
    return row | {
        "citation": missing.scan_cite.cite.corrected_citation(),
        "origin": missing.scan_cite.origin,
        "label": missing.label,
        "other_cluster_ids": " ".join(map(str, missing.other_cluster_ids)),
        "result": missing.result,
    }


def resume_hint(last_done: int | None) -> str:
    """Tell how to resume a run that stopped.

    Args:
        last_done: The last cluster whose rows are all written, or the
            --start-after of the run if none is.

    Returns:
        The --start-after to resume with, which writes no row twice.
    """
    if last_done is None:
        return "Resume without --start-after."
    return f"Resume with --start-after {last_done}."


class Command(VerboseCommand):
    """Add the caption citations lost by scans imported before #8600."""

    help = (
        "Read the stored scan XML of every cluster that has one, and add "
        "the citations of its caption paragraphs that the cluster lacks, "
        "when that is safe. Writes a CSV with one row per missing "
        "citation, added or reported for review."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the command arguments.

        Args:
            parser: The command parser.
        """
        parser.add_argument(
            "--output",
            required=True,
            help="The CSV to write. An existing one is appended to, so a "
            "run resumed with --start-after adds to it.",
        )
        parser.add_argument(
            "--no-dry-run",
            action="store_false",
            dest="dry_run",
            help="Add the citations. Without it, the command is a dry run: "
            "it writes the CSV without adding any citation.",
        )
        parser.add_argument(
            "--start-after",
            type=int,
            help="Leave out the clusters up to this id, to resume a run. "
            "A run that stops logs the --start-after to resume with.",
        )
        parser.add_argument(
            "--stop-before",
            type=int,
            help="Leave out the clusters from this id on. Cluster ids grow "
            "with time, and a scan imported before #8600 created or merged "
            "into a cluster that existed then, so the first cluster a scan "
            "created after #8600 was deployed (11226155 in production, on "
            "2026-12-04 at 03:48 UTC) leaves out the scans imported since. "
            "Older clusters that a scan merged into since are still read.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Stop after reading this many clusters.",
        )
        parser.add_argument(
            "--use-replica",
            action="store_true",
            help="Read the clusters and their citations from the scanning "
            "replica database. Citations are read again from the default "
            "database before they are added.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Read every scan cluster's XML and add its lost citations."""
        super().handle(*args, **options)
        if (limit := options["limit"]) is not None and limit < 1:
            raise CommandError("--limit must be at least 1.")
        start_after, stop_before = (
            options["start_after"],
            options["stop_before"],
        )
        if (
            start_after is not None
            and stop_before is not None
            and stop_before <= start_after + 1
        ):
            raise CommandError(
                "--stop-before must be greater than --start-after + 1, or "
                "no cluster is read."
            )
        database = DEFAULT_DB_ALIAS
        if options["use_replica"]:
            if REPLICA_DB_ALIAS not in settings.DATABASES:
                raise CommandError(
                    "--use-replica needs the scanning replica database, "
                    "which isn't set up here."
                )
            database = REPLICA_DB_ALIAS
        dry_run = options["dry_run"]

        counts: dict[str, int] = {}
        claims: Claims = {}
        read = 0
        # The last cluster whose rows are all written, and the one being
        # read, to log where to resume when the run stops
        last_done: int | None = start_after
        current: int | None = None
        f, writer = open_report(options["output"])
        try:
            with f:
                for cluster in scan_clusters(
                    database, start_after, stop_before
                ):
                    if limit is not None and read >= limit:
                        logger.info(
                            "Stopping after %s clusters, the --limit", limit
                        )
                        break
                    read += 1
                    current = cluster.pk
                    for row in self.process_cluster(
                        cluster, database, dry_run, claims
                    ):
                        writer.writerow(row)
                        key = f"{row['label']}/{row['result']}"
                        counts[key] = counts.get(key, 0) + 1
                    last_done = cluster.pk
                    if read % PROGRESS_EVERY == 0:
                        f.flush()
                        logger.info(
                            "Read %s clusters, up to %s. Rows: %s",
                            read,
                            cluster.pk,
                            counts,
                        )
        # Anything that stops the run, a database error or an interrupt too
        except BaseException:
            logger.error(
                "Stopped%s. Rows: %s. %s",
                f" at cluster {current}" if current != last_done else "",
                counts,
                resume_hint(last_done),
            )
            raise
        logger.info("Read %s clusters. Rows: %s", read, counts)

    @staticmethod
    def process_cluster(
        cluster: OpinionCluster, database: str, dry_run: bool, claims: Claims
    ) -> list[dict[str, Any]]:
        """Find a cluster's missing citations, and add those safe to add.

        Args:
            cluster: A cluster with a stored scan XML.
            database: The database to find the missing citations in.
            dry_run: Don't add any citation.
            claims: The clusters labeled `ADD` for each citation in this
                run, which the cluster's are added to.

        Returns:
            The CSV rows: one per missing citation, or one for a stored XML
            that is missing ("xml_missing") or can't be read ("xml_error").
        """
        try:
            xml = read_stored_scan_xml(cluster)
            scan_cites = read_scan_citations(xml) if xml else []
        except Exception:
            # A storage error other than a missing file, e.g. S3 throttling
            # or a network failure, or a file that isn't UTF-8, is reported
            # so one file doesn't stop the run. Database errors aren't
            # caught: they'd fail every cluster, so they stop the run.
            logger.exception(
                "Can't read the scan XML %s of cluster %s",
                cluster.filepath_xml_scan.name,
                cluster.pk,
            )
            return [report_row(cluster, None, "xml_error")]
        if not xml:
            return [report_row(cluster, None, "xml_missing")]
        identity = case_identity(cluster)
        missing = find_missing_citations(
            identity, scan_cites, database, claims
        )
        if any(m.label == Label.ADD for m in missing):
            if dry_run:
                for m in missing:
                    if m.label == Label.ADD:
                        m.result = Result.WOULD_ADD
            else:
                missing = add_missing_citations(identity, scan_cites, claims)
        for m in missing:
            if m.label == Label.ADD:
                claims.setdefault(m.scan_cite.key, []).append(identity)
        return [report_row(cluster, m) for m in missing]
