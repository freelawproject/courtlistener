"""Merge the duplicate clusters that the scanned opinion import created.

Each CSV row names a scan-created duplicate cluster and the original it
duplicates. The merge is `delete_duplicate_opinion`'s; this command adds the
checks that trial runs on production data showed are needed, and keeps what
other opinions say about the duplicate.
"""

import csv
import itertools
from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.test import override_settings
from localflavor.us.us_states import US_STATES
from reporters_db import EDITIONS, VARIATIONS_ONLY
lazy from django.core.management import CommandParser

from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.corpus_importer.management.commands.import_scanned_opinions import (
    GENERIC_PARTY_WORDS,
    docket_numbers_disagree,
)
from cl.corpus_importer.utils import winnow_case_name
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import VerboseCommand, logger
from cl.scrapers.management.commands.delete_duplicates import (
    delete_duplicate_opinion,
)
from cl.scrapers.management.commands.merge_opinion_versions import (
    delete_version_related_objects,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.models import (
    SEARCH_TYPES,
    Citation,
    CitationEvent,
    ClusterRedirection,
    Docket,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    OpinionsCitedByRECAPDocument,
    Parenthetical,
)
from cl.search.tasks import index_parent_and_child_docs

# Case name words that don't tell the parties apart, besides the import's:
# states, abbreviations, and the agencies, courts and kinds of case on one
# side of many different cases. "Washington" and "West" are surnames too.
NON_PARTY_WORDS = (
    GENERIC_PARTY_WORDS
    | {word for _, name in US_STATES for word in name.lower().split()}
    | set(
        "ad adoption al another appeal association attorney authority bank "
        "board child children co com commissioner company compensation corp "
        "corporation corrections county court ct dec department dept dist "
        "district doc eighth et etc families family father general guardian "
        "hawai health human ii iii insurance int interest interests judicial "
        "jr litem llc marriage mem minor mother na national office others "
        "parent parental parole pbpp police probation program relationship "
        "review rights school secretary security services social sr "
        "termination township trust twp ucbr unemployment us wcab "
        "workers".split()
    )
) - {"washington", "west"}

# The import adds its source to an older docket it adopts, so only a docket
# created since the import started, on 2026-11-22, is one it created
SCAN_IMPORT_START = datetime(2026, 11, 22, tzinfo=UTC)

RESULT_COLUMNS = ["row", "original_id", "duplicate_id", "outcome", "reason"]

# The cluster fields that the opinion page doesn't show when it has headmatter
HIDDEN_BY_HEADMATTER = (
    "correction",
    "attorneys",
    "headnotes",
    "syllabus",
    "summary",
    "history",
    "disposition",
)

# The scan's values that merge_metadata must not give the original. The scan
# import reads names with OCR heuristics, which trials found often wrong: an
# author who didn't sit, judges like "Affected, Because", a first name as
# the short case name, captions with line breaks and footnote marks. Its
# panel, joined-by and non-participating judges come from those names, and
# an approximate date is the scan's, not the original's. With the empty
# values that merge_metadata skips.
SCAN_FIELDS_LEFT_OUT: dict[type, dict[str, Any]] = {
    Opinion: {
        "author": None,
        "author_str": "",
        "joined_by_str": "",
        "per_curiam": False,
    },
    OpinionCluster: {
        "case_name_full": "",
        "case_name_short": "",
        "date_filed_is_approximate": False,
        "judges": "",
    },
    Docket: {"case_name_full": "", "case_name_short": ""},
}


class SkipPair(Exception):
    """A pair that must not be merged, with the reason as its message."""


def get_pair_opinions(
    original_id: int, duplicate_id: int
) -> tuple[Opinion, Opinion]:
    """Get the opinion to keep and the one to delete, checking the clusters.

    `delete_duplicate_opinion` merges one opinion into another and deletes
    the duplicate's cluster with whatever else it holds, so only a
    duplicate with a single opinion is merged, into an original with a
    single main opinion.

    Raises:
        SkipPair: If a cluster is gone or isn't what the merge expects.
    """
    if ClusterRedirection.objects.filter(
        deleted_cluster_id=duplicate_id
    ).exists():
        raise SkipPair("the duplicate was already merged")
    clusters = OpinionCluster.objects.select_for_update().in_bulk(
        [original_id, duplicate_id]
    )
    if not (duplicate := clusters.get(duplicate_id)):
        raise SkipPair("the duplicate doesn't exist")
    if not (original := clusters.get(original_id)):
        raise SkipPair("the original doesn't exist")
    if duplicate.source != ClusterSources.SCANNING_PROJECT:
        raise SkipPair(f"the duplicate's source is {duplicate.source!r}")
    duplicate_opinions = list(duplicate.sub_opinions.all())
    if len(duplicate_opinions) != 1:
        raise SkipPair(f"the duplicate has {len(duplicate_opinions)} opinions")
    original_opinions = list(
        original.sub_opinions.filter(main_version__isnull=True)
    )
    if len(original_opinions) != 1:
        raise SkipPair(
            f"the original has {len(original_opinions)} main opinions"
        )
    return original_opinions[0], duplicate_opinions[0]


def get_party_words(case: OpinionCluster | Docket) -> set[str]:
    """Get the words of a case name that tell its parties apart.

    A party named by initials, like "E.T." or "J.R.", is joined into a word
    like "et" or "jr", which NON_PARTY_WORDS has. So the initials are the
    party words of a name that has no other.
    """
    name = best_case_name(case)
    words = winnow_case_name(name)
    if party_words := words - NON_PARTY_WORDS:
        return party_words
    name = name.replace(" ", "")
    return {word for word in words if f"{'.'.join(word)}.".upper() in name}


def shared_party_words(
    case: OpinionCluster | Docket, other: OpinionCluster | Docket
) -> tuple[set[str], set[str], set[str]]:
    """Get the party words of two case names, and those they share."""
    words, other_words = get_party_words(case), get_party_words(other)
    return words, other_words, words & other_words


def share_a_party(
    case: OpinionCluster | Docket, other: OpinionCluster | Docket
) -> bool:
    """Tell whether the case names of two clusters or dockets share a party.

    A name without a party word, like "In re Estate", shares none.
    """
    return bool(shared_party_words(case, other)[2])


def name_one_case(
    case: OpinionCluster | Docket, other: OpinionCluster | Docket
) -> bool:
    """Tell whether two case names agree enough to be one case's.

    Stricter than `share_a_party`: one shared word like "home", "john" or
    "resignation" is in the names of many cases. So the names must share
    two words, or all the words of one, as "Smith v. State" and "John
    Smith v. State" do.
    """
    words, other_words, shared = shared_party_words(case, other)
    return bool(shared) and (len(shared) > 1 or shared in (words, other_words))


def check_case_names(
    original: OpinionCluster, duplicate: OpinionCluster
) -> None:
    """Check that the case names of the clusters name the same parties.

    A scanned table entry can carry a neighboring case's docket number, so
    that court, date and docket number agree for two different decisions.

    Raises:
        SkipPair: If a name has no party word or they share none.
    """
    if not share_a_party(original, duplicate):
        raise SkipPair(
            f"the case names {best_case_name(original)!r} and "
            f"{best_case_name(duplicate)!r} share no party"
        )


def reporter_edition(reporter: str) -> str:
    """Get the edition that a reporter abbreviation is a spelling of.

    For example "F.4th" for "F. 4th". An abbreviation that is an edition,
    like "B.R.", that reporters-db doesn't know, or that spells several
    editions, is returned as it is.
    """
    if reporter in EDITIONS:
        return reporter
    editions = VARIATIONS_ONLY.get(reporter, [reporter])
    return editions[0] if len(editions) == 1 else reporter


def reporter_series(reporter: str) -> str:
    """Get the reporter of which a reporter abbreviation is a series.

    For example "N.W." for "N.W.2d" and "N.W.3d", and "F." for "F. 4th", a
    spelling of "F.4th". An abbreviation reporters-db doesn't know, or that
    spells several reporters, is returned as it is.
    """
    return EDITIONS.get(reporter_edition(reporter), reporter)


def citation_key(citation: Citation) -> tuple[str, str, str]:
    """Get what identifies a citation, whatever the spelling of its reporter."""
    return citation.volume, reporter_edition(citation.reporter), citation.page


def check_citation_conflicts(
    original: OpinionCluster,
    duplicate: OpinionCluster,
    other_duplicate_ids: list[int],
) -> None:
    """Check that the merge gives no reporter two citations on the original.

    Two citations in one reporter, or in two of its series like N.W.2d and
    N.W.3d, mean an OCR error or two decisions. The original's other
    duplicates in the CSV are compared too, so that two conflicting
    duplicates are both skipped whatever their order. A citation the
    original already has, in any spelling of its reporter, adds nothing, so
    it's not compared.

    Raises:
        SkipPair: If a citation of the duplicate conflicts with another.
    """
    existing = {
        citation_key(citation) for citation in original.citations.all()
    }
    new = [
        citation
        for citation in duplicate.citations.all()
        if citation_key(citation) not in existing
    ]
    others = Citation.objects.filter(
        Q(cluster=original) | Q(cluster_id__in=other_duplicate_ids)
    )
    for other in others:
        for citation in new:
            if reporter_series(citation.reporter) == reporter_series(
                other.reporter
            ) and citation_key(citation) != citation_key(other):
                raise SkipPair(
                    f"its citation {citation} conflicts with {other} of "
                    f"cluster {other.cluster_id}"
                )


def delete_respelled_citations(
    original: OpinionCluster, duplicate: OpinionCluster
) -> None:
    """Delete the duplicate's citations that the original spells another way.

    E.g. "15 F.4th 1254" when the original has "15 F. 4th 1254": moved to
    the original, the citation would be shown twice.
    """
    spellings = {
        citation_key(citation): citation.reporter
        for citation in original.citations.all()
    }
    for citation in duplicate.citations.all():
        reporter = spellings.get(citation_key(citation), citation.reporter)
        if reporter != citation.reporter:
            citation.delete()


def find_shared_neutral_citations(
    original_by_duplicate: dict[int, int],
) -> set[tuple[str, str, str]]:
    """Find the duplicates' neutral citations that several cases have.

    A neutral citation names a single decision, but the scan import gave
    the one printed on a table page, e.g. "2024 WI App 56", to every
    decision listed on it. An original and its duplicates are one case.

    A merge deletes the shared citations it leaves out, so the citations
    the duplicates had are read from their history too, for a run resumed
    after an interruption to count the duplicates it merged.

    Returns:
        The volume, reporter and page of each shared citation.
    """
    citations: set[tuple[str, str, str]] = set()
    past: set[tuple[str, str, str, int]] = set()
    for duplicate_ids in itertools.batched(original_by_duplicate, 10_000):
        citations |= set(
            Citation.objects.filter(
                cluster_id__in=duplicate_ids, type=Citation.NEUTRAL
            ).values_list("volume", "reporter", "page")
        )
        past |= set(
            CitationEvent.objects.filter(
                cluster_id__in=duplicate_ids, type=Citation.NEUTRAL
            ).values_list("volume", "reporter", "page", "cluster_id")
        )
    holders = Citation.objects.filter(
        volume__in={volume for volume, _, _ in citations},
        reporter__in={reporter for _, reporter, _ in citations},
    ).values_list("volume", "reporter", "page", "cluster_id")
    cases: defaultdict[tuple[str, str, str], set[int]] = defaultdict(set)
    for volume, reporter, page, cluster_id in itertools.chain(holders, past):
        if (volume, reporter, page) in citations:
            cases[volume, reporter, page].add(
                original_by_duplicate.get(cluster_id, cluster_id)
            )
    return {citation for citation, ids in cases.items() if len(ids) > 1}


def delete_shared_neutral_citations(
    duplicate: OpinionCluster, shared_citations: set[tuple[str, str, str]]
) -> list[str]:
    """Delete the duplicate's neutral citations that other cases have too.

    Returns:
        The deleted citations.
    """
    shared = [
        citation
        for citation in duplicate.citations.filter(type=Citation.NEUTRAL)
        if (citation.volume, citation.reporter, citation.page)
        in shared_citations
    ]
    for citation in shared:
        citation.delete()
    return [str(citation) for citation in shared]


def check_opinions(original: Opinion, duplicate: Opinion) -> None:
    """Check that deleting the duplicate's opinion loses nothing of value.

    Most duplicates are scans of a table entry, like "Affirmed", while the
    original holds the full text. Parentheticals the duplicate wrote would
    be deleted with it, taking their groups on the cited cases along.

    Raises:
        SkipPair: If the duplicate's text is longer, or it wrote parentheticals.
    """
    original_words = len(original.clean_text.split())
    duplicate_words = len(duplicate.clean_text.split())
    if duplicate_words > original_words:
        raise SkipPair(
            f"the duplicate's text is longer ({duplicate_words} words "
            f"against {original_words})"
        )
    if duplicate.authored_parentheticals.exists():
        raise SkipPair("the duplicate's opinion wrote parentheticals")


def is_scan_docket(docket: Docket) -> bool:
    """Tell whether the scan import created a docket, as its only source."""
    return (
        docket.source == Docket.SCANNING_PROJECT
        and docket.date_created >= SCAN_IMPORT_START
    )


def why_keep_dockets(
    original: OpinionCluster, duplicate: OpinionCluster
) -> str:
    """Tell why the duplicate's docket must not be merged into the original's.

    `delete_duplicate_opinion` moves everything on the duplicate's docket to
    the original's and deletes it. Only a docket the scan import created,
    with the scan as its only source, may go: an older one can be the
    docket of another row's original, whose deletion would chain merges
    across rows, or hold RECAP entries. And only into a docket of the same
    case: old Florida dockets without a district in their number hold
    several cases.

    Returns:
        The reason, or an empty string if the dockets can be merged.
    """
    docket, scan_docket = original.docket, duplicate.docket
    if docket.pk == scan_docket.pk:
        return ""
    if not is_scan_docket(scan_docket):
        return f"the duplicate's docket {scan_docket.pk} predates the scan"
    if docket.court_id != scan_docket.court_id:
        return (
            f"the dockets are in {docket.court_id} and {scan_docket.court_id}"
        )
    if docket_numbers_disagree(
        scan_docket.docket_number or "", docket.docket_number
    ):
        return (
            f"the docket numbers {docket.docket_number!r} and "
            f"{scan_docket.docket_number!r} disagree"
        )
    if not name_one_case(original, docket):
        return (
            f"the original's docket {docket.pk} is another case: "
            f"{best_case_name(docket)!r}"
        )
    others = (
        OpinionCluster.objects.filter(docket__in=[docket, scan_docket])
        .exclude(pk__in=[original.pk, duplicate.pk])
        .only("case_name", "case_name_full", "case_name_short")
    )
    for cluster in others:
        if not name_one_case(original, cluster):
            return (
                f"cluster {cluster.pk} on the dockets is another case: "
                f"{best_case_name(cluster)!r}"
            )
    return ""


def move_citing_references(
    keep: Opinion, duplicate: Opinion
) -> tuple[int, int]:
    """Point what cites or describes the duplicate's opinion to the kept one.

    Only the scan carried the reporter citation, so other opinions' citations
    resolved to it, and deleting it would delete them. A citing opinion or
    document that already cites the kept cluster keeps its row to it, and
    its parentheticals are moved like the others.

    Returns:
        The number of citing opinions and of parentheticals moved.
    """
    pair_clusters = [keep.cluster_id, duplicate.cluster_id]
    citing_keep = OpinionsCited.objects.filter(
        cited_opinion__cluster_id=keep.cluster_id
    ).values("citing_opinion_id")
    moved_parentheticals = (
        Parenthetical.objects.filter(described_opinion=duplicate)
        .exclude(describing_opinion__cluster_id__in=pair_clusters)
        .update(described_opinion=keep)
    )
    moved_citing = (
        OpinionsCited.objects.filter(cited_opinion=duplicate)
        .exclude(citing_opinion__cluster_id__in=pair_clusters)
        .exclude(citing_opinion_id__in=citing_keep)
        .update(cited_opinion=keep)
    )
    OpinionsCitedByRECAPDocument.objects.filter(
        cited_opinion=duplicate
    ).exclude(
        citing_document_id__in=OpinionsCitedByRECAPDocument.objects.filter(
            cited_opinion=keep
        ).values("citing_document_id")
    ).update(cited_opinion=keep)
    return moved_citing, moved_parentheticals


def merge_pair(
    original_id: int,
    duplicate_id: int,
    other_duplicate_ids: list[int],
    shared_citations: set[tuple[str, str, str]],
    merged_dockets: dict[int, int],
    scanned_originals: set[int],
) -> str:
    """Merge a scan-created duplicate cluster into its original.

    Call it inside a transaction. See `delete_duplicate_opinion` for the
    merge: the original's empty fields are filled, but not from the scan's
    `SCAN_FIELDS_LEFT_OUT`, its own values kept, the duplicate's citations
    move to it, and the duplicate's opinion and cluster are deleted. The
    duplicate's docket is merged into the original's and deleted only when
    `why_keep_dockets` allows it, and its neutral citations that other cases
    share aren't kept. A docket of the scan import that is left apart is
    deleted if the duplicate was all it held. `merged_dockets` maps each
    scan docket merged so far to the docket it went into, and gets the
    merge of this pair's. `scanned_originals` has the originals given a
    scan XML so far, and gets this pair's.

    Returns:
        What the merge left out and why, or an empty string.

    Raises:
        SkipPair: If the pair must not be merged.
    """
    keep, duplicate = get_pair_opinions(original_id, duplicate_id)
    cluster, scan = keep.cluster, duplicate.cluster
    # A dry run rolls back each row, so the duplicate is still on a scan
    # docket that an earlier row merged into another
    if docket_id := merged_dockets.get(scan.docket_id):
        scan.docket = Docket.objects.get(pk=docket_id)
    check_case_names(cluster, scan)
    left_out = []
    if citations := delete_shared_neutral_citations(scan, shared_citations):
        left_out.append(f"citations other cases share: {', '.join(citations)}")
        # The scan's headmatter prints them too
        scan.headmatter = ""
    check_citation_conflicts(cluster, scan, other_duplicate_ids)
    check_opinions(keep, duplicate)
    # A cluster's scan XML is how the import knows a scan was imported, and
    # it holds one: a second scan would be imported again as a new cluster.
    # A dry run rolls back each row, so the set has what earlier rows filled.
    if scan.filepath_xml_scan and (
        cluster.filepath_xml_scan or original_id in scanned_originals
    ):
        raise SkipPair("the original already has a scan XML")
    delete_respelled_citations(cluster, scan)
    scan_docket = scan.docket
    if docket_reason := why_keep_dockets(cluster, scan):
        left_out.append(f"dockets left apart: {docket_reason}")
        # delete_duplicate_opinion leaves alone the dockets of clusters it
        # sees on one docket. The scan cluster is deleted, not saved.
        scan.docket = cluster.docket
    scan_docket_id = scan.docket_id

    moved_citing, moved_parentheticals = move_citing_references(
        keep, duplicate
    )
    # Also lowers the citation count of the cases the duplicate cited, in
    # the database, and the original can be one of them
    delete_version_related_objects(duplicate)
    cluster.refresh_from_db(fields=["citation_count"])
    cluster.citation_count += moved_citing
    scanned: list[Opinion | OpinionCluster | Docket] = [duplicate, scan]
    if scan_docket_id != cluster.docket_id:
        scanned.append(scan.docket)
    for scanned_object in scanned:
        for name, empty in SCAN_FIELDS_LEFT_OUT[type(scanned_object)].items():
            setattr(scanned_object, name, empty)
    # Or delete_duplicate_opinion moves them to the original
    scan.panel.clear()
    scan.non_participating_judges.clear()
    duplicate.joined_by.clear()
    # The opinion page shows headmatter in place of these sections, so the
    # scan's would hide the original's own
    if any(getattr(cluster, field) for field in HIDDEN_BY_HEADMATTER):
        scan.headmatter = ""
    # merge_metadata leaves these out, which the scan import fills in the
    # clusters it merges into
    filled = {
        field: value
        for field, value in (
            ("history", scan.history),
            ("filepath_xml_scan", scan.filepath_xml_scan.name),
        )
        if value and not getattr(cluster, field)
    }
    for field, value in filled.items():
        setattr(cluster, field, value)
    # Non-strict: the original's values are kept and only empty ones filled
    delete_duplicate_opinion(keep, duplicate, False, defaultdict(int))
    if moved_citing or filled:
        cluster.save(
            update_fields=["citation_count", "date_modified", *filled]
        )
    if moved_parentheticals:
        create_parenthetical_groups(cluster)
    if "filepath_xml_scan" in filled:
        scanned_originals.add(original_id)
    if scan_docket_id != cluster.docket_id:
        merged_dockets[scan_docket_id] = cluster.docket_id
    elif (
        docket_reason
        and is_scan_docket(scan_docket)
        and not scan_docket.clusters.exists()
    ):
        scan_docket.delete()
    return "; ".join(left_out)


def merge_row(
    original_id: int,
    duplicate_id: int,
    dry_run: bool,
    other_duplicate_ids: list[int],
    shared_citations: set[tuple[str, str, str]],
    merged_dockets: dict[int, int],
    scanned_originals: set[int],
) -> tuple[str, str]:
    """Merge a pair in its own transaction.

    Returns:
        The outcome and its reason.
    """
    try:
        with transaction.atomic():
            reason = merge_pair(
                original_id,
                duplicate_id,
                other_duplicate_ids,
                shared_citations,
                merged_dockets,
                scanned_originals,
            )
            if dry_run:
                transaction.set_rollback(True)
    except SkipPair as e:
        return "skipped", str(e)
    except Exception as e:
        logger.exception(
            "Failed to merge %s into %s", duplicate_id, original_id
        )
        if not settings.ELASTICSEARCH_DISABLED:
            # A deleted row's search document is removed right away, so the
            # rollback doesn't bring back the duplicate's. Index them again,
            # behind the removals in their queue.
            index_parent_and_child_docs.apply_async(
                args=([duplicate_id], SEARCH_TYPES.OPINION),
                queue=settings.CELERY_ETL_TASK_QUEUE,
            )
        return "failed", repr(e)
    return ("would merge" if dry_run else "merged"), reason


def process_csv(
    csv_path: str,
    results_path: str,
    dry_run: bool,
    start_row: int,
    limit: int | None,
) -> Counter[str]:
    """Merge the pairs of a CSV, logging each row's outcome to another CSV.

    The pairs are merged in order of original, then duplicate, whatever the
    order of the CSV. A scan docket can hold the duplicates of originals on
    several dockets, and goes to the first of them it can be merged into.

    Returns:
        The number of rows by outcome.
    """
    with Path(csv_path).open(newline="", encoding="utf-8") as csv_file:
        pairs = sorted(
            (int(row["original_id"]), int(row["duplicate_id"]))
            for row in csv.DictReader(csv_file)
        )
    # Each duplicate's citations are compared with every other duplicate of
    # its original, including those outside the rows processed
    duplicates_by_original: defaultdict[int, set[int]] = defaultdict(set)
    for original_id, duplicate_id in pairs:
        duplicates_by_original[original_id].add(duplicate_id)
    shared_citations = find_shared_neutral_citations(
        {duplicate_id: original_id for original_id, duplicate_id in pairs}
    )

    outcomes: Counter[str] = Counter()
    merged_dockets: dict[int, int] = {}
    scanned_originals: set[int] = set()
    stop = None if limit is None else start_row + limit
    # Each merge queues search index tasks
    throttle = CeleryThrottle(queue_name=settings.CELERY_ETL_TASK_QUEUE)
    # A deleted row's search document is removed right away, not on commit,
    # so a rollback wouldn't bring it back
    es_disabled = (
        override_settings(ELASTICSEARCH_DISABLED=True)
        if dry_run
        else nullcontext()
    )
    with (
        Path(results_path).open("x", newline="", encoding="utf-8") as results,
        es_disabled,
    ):
        writer = csv.writer(results)
        writer.writerow(RESULT_COLUMNS)
        for index, (original_id, duplicate_id) in itertools.islice(
            enumerate(pairs), start_row, stop
        ):
            others = duplicates_by_original[original_id] - {duplicate_id}
            outcome, reason = merge_row(
                original_id,
                duplicate_id,
                dry_run,
                sorted(others),
                shared_citations,
                merged_dockets,
                scanned_originals,
            )
            logger.info("Row %s: %s %s", index, outcome, reason)
            writer.writerow(
                [index, original_id, duplicate_id, outcome, reason]
            )
            results.flush()
            outcomes[outcome] += 1
            if outcome == "merged":
                throttle.maybe_wait()
    return outcomes


class Command(VerboseCommand):
    """Merge the duplicate clusters of the scanned opinion import."""

    help = (
        "Merge the scan-created duplicate clusters listed in a CSV into their "
        "originals with delete_duplicate_opinion, skipping the pairs that "
        "would lose text or join different decisions, and merging only the "
        "dockets the scan import created for the same case."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the command arguments."""
        parser.add_argument(
            "csv_path",
            help="A CSV with one row per duplicate and the columns "
            "original_id and duplicate_id.",
        )
        parser.add_argument(
            "--results",
            required=True,
            help="The CSV to log each row's outcome to. It must not exist.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Merge each pair and roll it back.",
        )
        parser.add_argument(
            "--start-row",
            type=int,
            default=0,
            help="The first row to process, counting from 0 in the order "
            "they are processed: by original_id, then duplicate_id.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Process at most this many rows.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Merge the pairs of the CSV."""
        super().handle(*args, **options)
        outcomes = process_csv(
            options["csv_path"],
            options["results"],
            options["dry_run"],
            options["start_row"],
            options["limit"],
        )
        logger.info("Rows by outcome: %s", dict(outcomes))
