"""Merge the duplicate clusters that the scanned opinion import created.

When the import failed to match a scanned case to its existing cluster, it
added a new cluster. This merges each duplicate listed in a CSV into its
original much like the import merges a scan into the cluster it matches (see
`merge_into_cluster` in `import_scanned_opinions`), except that the longer
text stays the main opinion: most duplicates are scans the import couldn't
match because they are only a table entry, like "Affirmed".
"""

import csv
import html
import itertools
import re
import time
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from operator import attrgetter
from pathlib import Path
from typing import Any

import nh3
import pghistory
from celery.canvas import Signature, chain
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, CommandParser
from django.db import transaction
from django.db.models import F, ForeignObjectRel, Q
from django.test import override_settings
from django.utils import timezone
from localflavor.us.us_states import US_STATES
from pghistory.models import Event

from cl.alerts.models import ScheduledAlertHit
from cl.citations.group_parentheticals import compute_parenthetical_groups
from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.corpus_importer.management.commands.import_scanned_opinions import (
    GENERIC_PARTY_WORDS,
    LONG_FIELDS,
    SHORT_FIELDS,
    acquire_scan_import_locks,
    describe_opinions,
    fill_from_version,
    get_lead_opinion,
    make_version,
    pair_opinions,
)
from cl.corpus_importer.utils import winnow_case_name
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.favorites.models import GenericCount
from cl.favorites.utils import get_notes_for
from cl.lib.command_utils import VerboseCommand, logger
from cl.scrapers.management.commands.merge_opinion_versions import (
    update_referencing_objects,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.documents import (
    ES_CHILD_ID,
    OpinionClusterDocument,
    OpinionDocument,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    Citation,
    ClusterRedirection,
    Docket,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    Parenthetical,
    ParentheticalGroup,
)
from cl.search.tasks import es_save_document, remove_document_from_es_index
from cl.visualizations.models import SCOTUSMap

# The cluster fields that the import fills from a scan when they're empty
# (see `merge_into_cluster`)
FILLED_CLUSTER_FIELDS = (
    *SHORT_FIELDS.values(),
    *LONG_FIELDS.values(),
    "headmatter",
    "judges",
)

# A duplicate's text only replaces an original text of this many words if
# this share of the original's word sequences is in it. On the trial slice,
# the duplicates that would replace a different decision shared at most 17%,
# and those of the same decision at least 27%.
MIN_REPLACED_WORDS = 100
MIN_SHARED_SEQUENCES = 0.2
SEQUENCE_LENGTH = 4

# Case name words that don't tell the parties apart, besides the import's:
# states, abbreviations like "Com.", and the agencies, courts and kinds of
# case on one side of many different cases, e.g. "B. N. v. Dept. of
# Children & Families" and "In the Interest of J.N. v. Department of
# Children and Families". Some are also initials, like "J.R.", which only
# skips more pairs. "Washington" and "West" are kept, being surnames too.
NON_PARTY_WORDS = (
    GENERIC_PARTY_WORDS
    | {word for _, name in US_STATES for word in name.lower().split()}
    | set(
        "ad adoption al another appeal association attorney authority bank "
        "board child children co com commissioner company compensation corp "
        "corporation corrections county court ct dec department dept dist "
        "district doc eighth et families family father general guardian "
        "hawai health human ii iii insurance int interest interests judicial "
        "jr litem llc marriage mem minor mother na national office others "
        "parent parental parole pbpp police probation program relationship "
        "review rights school secretary security services social sr "
        "termination township trust twp ucbr unemployment us wcab "
        "workers".split()
    )
) - {"washington", "west"}

RESULT_COLUMNS = [
    "row",
    "original_id",
    "duplicate_id",
    "outcome",
    "reason",
    "merged_into",
    "moved_opinions",
    "versions",
    "citations_added",
    "filled_fields",
    "deleted_docket",
]


class SkipPair(Exception):
    """A pair that must not be merged, with the reason as its message."""


@dataclass
class MergeSummary:
    """What merging a duplicate cluster changed, for the result log."""

    merged_into: int
    versions: list[tuple[int, int]]
    moved_opinions: list[int] = field(default_factory=list)
    citations_added: list[str] = field(default_factory=list)
    filled_fields: list[str] = field(default_factory=list)
    deleted_docket: int | None = None

    def as_row(self) -> dict[str, Any]:
        """Get the summary as columns of the result CSV.

        Returns:
            The columns, with the versions as "version>main" opinion ids.
        """
        return {
            "merged_into": self.merged_into,
            "moved_opinions": " ".join(map(str, self.moved_opinions)),
            "versions": " ".join(f"{v}>{m}" for v, m in self.versions),
            "citations_added": "; ".join(self.citations_added),
            "filled_fields": " ".join(self.filled_fields),
            "deleted_docket": self.deleted_docket or "",
        }


def get_main_opinions(cluster: OpinionCluster) -> list[Opinion]:
    """Get a cluster's opinions that aren't versions, in printed order.

    Args:
        cluster: The cluster.

    Returns:
        The opinions.
    """
    return list(
        cluster.sub_opinions.filter(main_version__isnull=True).order_by(
            "ordering_key", "pk"
        )
    )


def get_shown_text(opinions: list[Opinion]) -> str:
    """Get the text the opinions' page shows, without markup or entities.

    The page shows the first text field each opinion has (see
    `Opinion.clean_text`). Entities are decoded, since some court HTML
    separates its words with `&nbsp;`. The import also stores a scan's XML
    as the main `OpinionContent` of its opinion, which is read when no
    field has text, so the text is found whichever of the two the database
    keeps.

    Args:
        opinions: The opinions.

    Returns:
        Their texts, joined by spaces.
    """
    texts = []
    for opinion in opinions:
        if not (text := opinion.clean_text).strip():
            content = (
                opinion.contents.filter(is_main_version=True)
                .values_list("content", flat=True)
                .first()
            )
            text = nh3.clean(content or "", tags=set())
        texts.append(html.unescape(text))
    return " ".join(texts)


def get_word_sequences(text: str) -> set[tuple[str, ...]]:
    """Get the sequences of consecutive words of a text, to compare it.

    Only words of three letters or more are read, which leaves out the page
    numbers, punctuation and most OCR noise that differ between versions.

    Args:
        text: The text.

    Returns:
        The sequences of `SEQUENCE_LENGTH` words.
    """
    words = re.findall(r"[a-z]{3,}", text.lower())
    return {
        tuple(words[i : i + SEQUENCE_LENGTH])
        for i in range(len(words) - SEQUENCE_LENGTH + 1)
    }


def check_replaced_text(original_text: str, duplicate_text: str) -> None:
    """Check that a duplicate whose text replaces the original's contains it.

    A longer text that shares little with the original's is another
    decision of the case, like a ruling on another motion the same day.

    Args:
        original_text: The text the original shows.
        duplicate_text: The longer text the duplicate shows.

    Raises:
        SkipPair: If the original's text is long and the duplicate's
            shares too little of it.
    """
    if len(original_text.split()) < MIN_REPLACED_WORDS:
        return
    if not (original_sequences := get_word_sequences(original_text)):
        return
    shared = len(original_sequences & get_word_sequences(duplicate_text))
    if (share := shared / len(original_sequences)) < MIN_SHARED_SEQUENCES:
        raise SkipPair(
            "the duplicate's longer text would replace the original's, of "
            f"which it has only {share:.0%}"
        )


def plan_versions(
    original_opinions: list[Opinion],
    duplicate_opinions: list[Opinion],
    keep_original: bool,
) -> list[tuple[Opinion, Opinion]] | None:
    """Pair the opinions of the two clusters as (version, main opinion).

    Every opinion of the side that isn't kept becomes a version. A single
    opinion is the whole case: when the kept side has one, every other
    opinion becomes its version, and a single opinion of the other side
    becomes a version of the kept side's lead opinion. Otherwise each
    opinion must pair with one of the same writing, like in
    `plan_opinion_merge`.

    Args:
        original_opinions: The original's main opinions.
        duplicate_opinions: The duplicate's main opinions.
        keep_original: Keep the original's opinions as the main ones,
            instead of the duplicate's.

    Returns:
        The pairs, or None if the opinions can't be paired.
    """
    versions, mains = original_opinions, duplicate_opinions
    if keep_original:
        versions, mains = duplicate_opinions, original_opinions
    if not versions or not mains:
        return None
    if len(mains) == 1:
        return [(version, mains[0]) for version in versions]
    if len(versions) == 1:
        return [(versions[0], get_lead_opinion(mains))]
    return pair_opinions(versions, mains)


def find_pair(
    original_id: int,
    duplicate_id: int,
    csv_courts: tuple[str, str] | None,
) -> tuple[OpinionCluster, OpinionCluster]:
    """Find the clusters of a pair and check that they can be merged.

    An original that was merged into another cluster is followed to it.
    Call it inside a transaction: it locks both clusters against an import
    merging a scan into them.

    Args:
        original_id: The id of the cluster to keep.
        duplicate_id: The id of the scan-created cluster to merge into it.
        csv_courts: The (original, duplicate) court ids the CSV gives, which
            allow a pair in different courts when the clusters are in them.

    Returns:
        The original and the duplicate.

    Raises:
        SkipPair: If the pair must not be merged.
    """
    if original_id == duplicate_id:
        raise SkipPair("the original and the duplicate are the same cluster")
    if redirection := ClusterRedirection.objects.filter(
        deleted_cluster_id=duplicate_id
    ).first():
        raise SkipPair(
            f"the duplicate was already merged into {redirection.cluster_id}"
        )
    if redirection := ClusterRedirection.objects.filter(
        deleted_cluster_id=original_id
    ).first():
        if redirection.cluster_id is None:
            raise SkipPair("the original was removed by court order")
        logger.info(
            "Cluster %s was merged into %s; merging %s into it instead",
            original_id,
            redirection.cluster_id,
            duplicate_id,
        )
        original_id = redirection.cluster_id
        if original_id == duplicate_id:
            raise SkipPair("the original redirects to the duplicate")

    acquire_scan_import_locks(
        sorted(
            f"scan_import:cluster:{pk}" for pk in (original_id, duplicate_id)
        )
    )
    clusters = OpinionCluster.objects.select_related("docket").in_bulk(
        [original_id, duplicate_id]
    )
    if not (duplicate := clusters.get(duplicate_id)):
        raise SkipPair("the duplicate cluster doesn't exist")
    if not (original := clusters.get(original_id)):
        raise SkipPair(f"the original cluster {original_id} doesn't exist")
    if duplicate.source != ClusterSources.SCANNING_PROJECT:
        raise SkipPair(
            f"the duplicate's source is {duplicate.source!r}, not only the "
            "scanning project"
        )
    courts = (original.docket.court_id, duplicate.docket.court_id)
    if courts[0] != courts[1] and courts != csv_courts:
        raise SkipPair(
            f"the clusters are in courts {courts[0]} and {courts[1]}"
        )
    return original, duplicate


def check_case_names(
    original: OpinionCluster, duplicate: OpinionCluster
) -> None:
    """Check that the case names of the clusters name the same parties.

    A scanned table entry can carry a neighboring case's docket number, so
    that court, date, docket number and citation agree for two different
    decisions. Like the import (see `is_another_case_of_the_page`), names
    that share no party word are of different cases. Unlike it, a name
    without a party word, like "State of Iowa", can't confirm the case, and
    the pair is skipped too. Names of one case written differently, like
    "PSP" for "Pennsylvania State Police", are skipped as well.

    Args:
        original: The cluster to keep.
        duplicate: The cluster to merge into it.

    Raises:
        SkipPair: If the names don't share a party word.
    """
    names = [best_case_name(cluster) for cluster in (original, duplicate)]
    words = [winnow_case_name(name) - NON_PARTY_WORDS for name in names]
    if not all(words):
        raise SkipPair(
            f"the case names {names[0]!r} and {names[1]!r} can't be "
            "compared, one names no party"
        )
    if words[0].isdisjoint(words[1]):
        raise SkipPair(
            f"the case names {names[0]!r} and {names[1]!r} share no party"
        )


def check_citation_conflicts(
    original: OpinionCluster,
    duplicate: OpinionCluster,
    other_duplicate_ids: list[int],
) -> None:
    """Check that the merge gives no reporter two citations on the original.

    Two citations in one reporter, like 236 and 237 A.3d 1036, mean an OCR
    error or two decisions, and which one is right can't be told here. The
    other duplicates of the original are compared too, so that when two of
    them conflict, both are skipped whatever their order in the CSV. A
    citation the original already has adds nothing, so it's not compared.

    Args:
        original: The cluster to keep.
        duplicate: The cluster to merge into it.
        other_duplicate_ids: The ids of the original's other duplicates.

    Raises:
        SkipPair: If a citation of the duplicate conflicts with one of the
            original or of another duplicate.
    """
    existing = set(
        original.citations.values_list("volume", "reporter", "page")
    )
    citations = [
        citation
        for citation in duplicate.citations.order_by("pk")
        if (citation.volume, citation.reporter, citation.page) not in existing
    ]
    others = Citation.objects.filter(
        Q(cluster=original) | Q(cluster_id__in=other_duplicate_ids),
        reporter__in={citation.reporter for citation in citations},
    ).order_by("cluster_id", "pk")
    for other in others:
        for citation in citations:
            if citation.reporter == other.reporter and (
                citation.volume,
                citation.page,
            ) != (other.volume, other.page):
                raise SkipPair(
                    f"its citation {citation} conflicts with {other} of "
                    f"cluster {other.cluster_id}"
                )


def add_duplicate_citations(
    original: OpinionCluster, duplicate: OpinionCluster
) -> list[str]:
    """Move the duplicate's citations to the original, like the import adds them.

    The rows are moved instead of parsed again from their text, which
    eyecite doesn't always read back the same, e.g. "2021 NMSC 3". A
    citation the original already has is deleted, so
    `update_referencing_objects` doesn't move it. Call it once
    `check_citation_conflicts` passed.

    Args:
        original: The cluster to keep.
        duplicate: The cluster to merge into it.

    Returns:
        The added citations.
    """
    existing = set(
        original.citations.values_list("volume", "reporter", "page")
    )
    added = []
    for citation in duplicate.citations.order_by("pk"):
        if (citation.volume, citation.reporter, citation.page) in existing:
            continue
        # Saved, not updated, for the signals that update the search index
        citation.cluster = original
        citation.save()
        added.append(str(citation))
    duplicate.citations.all().delete()
    return added


def fill_cluster_fields(
    original: OpinionCluster, duplicate: OpinionCluster
) -> list[str]:
    """Fill the original's empty fields from the duplicate, unsaved.

    Like the import, the original's values are kept, its precedential
    status is only set when unknown, and the scanning project is added to
    its source. Unlike the import, the original's docket is left alone.

    Args:
        original: The cluster to keep.
        duplicate: The cluster to merge into it.

    Returns:
        The names of the filled fields.
    """
    filled = [
        name
        for name in FILLED_CLUSTER_FIELDS
        if getattr(duplicate, name) and not getattr(original, name)
    ]
    for name in filled:
        setattr(original, name, getattr(duplicate, name))
    unknown = ("", PRECEDENTIAL_STATUS.UNKNOWN)
    if (
        original.precedential_status in unknown
        and duplicate.precedential_status not in unknown
    ):
        original.precedential_status = duplicate.precedential_status
        filled.append("precedential_status")
    if duplicate.filepath_xml_scan and not original.filepath_xml_scan:
        original.filepath_xml_scan.name = duplicate.filepath_xml_scan.name
        filled.append("filepath_xml_scan")
    original.source = ClusterSources.merge_sources(
        original.source, ClusterSources.SCANNING_PROJECT
    )
    return filled


def move_opinions(
    original: OpinionCluster,
    duplicate: OpinionCluster,
    keep_original: bool,
) -> list[int]:
    """Move every opinion of the duplicate, versions included, to the original.

    The ordering key is unique in a cluster, so the opinions of the side
    that become versions give theirs up.

    Args:
        original: The cluster to keep.
        duplicate: The cluster to merge into it.
        keep_original: Whether the original's opinions stay the main ones.

    Returns:
        The ids of the moved opinions.
    """
    moved_ids = list(
        duplicate.sub_opinions.order_by("pk").values_list("pk", flat=True)
    )
    if keep_original:
        duplicate.sub_opinions.update(ordering_key=None)
    else:
        original.sub_opinions.exclude(ordering_key=None).update(
            ordering_key=None
        )
    # A new date_modified, so those who sync by it see the opinions move
    Opinion.objects.filter(pk__in=moved_ids).update(
        cluster=original, date_modified=timezone.now()
    )
    return moved_ids


def find_groups_losing_members(
    original: OpinionCluster, versions: list[Opinion]
) -> tuple[Counter[int], dict[int, list[int]]]:
    """Find the parenthetical groups that making the versions changes.

    `make_version` deletes the parentheticals a version wrote, so their
    groups on other clusters lose members, or are deleted with their
    representative and leave the others without a group. Call it before
    the versions are made, once every opinion of the pair is in the
    original.

    Args:
        original: The cluster to keep, whose groups are computed again.
        versions: The opinions that become versions.

    Returns:
        The number of the versions' parentheticals about each other
        cluster, and the other members of each group they are in, by group.
    """
    written = Parenthetical.objects.filter(
        describing_opinion__in=versions
    ).exclude(described_opinion__cluster=original)
    deleted_by_cluster = Counter(
        written.values_list("described_opinion__cluster_id", flat=True)
    )
    members_by_group: dict[int, list[int]] = {
        group_id: []
        for group_id in written.exclude(group=None).values_list(
            "group_id", flat=True
        )
    }
    for group_id, pk in (
        Parenthetical.objects.filter(group_id__in=members_by_group)
        .exclude(describing_opinion__in=versions)
        .values_list("group_id", "pk")
    ):
        members_by_group[group_id].append(pk)
    return deleted_by_cluster, members_by_group


def repair_parenthetical_groups(
    deleted_by_cluster: Counter[int], members_by_group: dict[int, list[int]]
) -> None:
    """Group the parentheticals left as `create_parenthetical_groups` would.

    Only the changed groups are computed again, not every group of the
    cited cases, which can have thousands. Taking members out of a group
    can only split it, so its other members are grouped on their own. The
    cluster's other groups keep their members and representative, and
    their score, a share of all the cluster's parentheticals, is scaled to
    the parentheticals left. Call it after the versions are made.

    Args:
        deleted_by_cluster: The number of deleted parentheticals about
            each other cluster, from `find_groups_losing_members`.
        members_by_group: The other members of the groups they were in.
    """
    ParentheticalGroup.objects.filter(pk__in=members_by_group).delete()
    totals = {}
    for cluster_id, deleted in deleted_by_cluster.items():
        totals[cluster_id] = total = Parenthetical.objects.filter(
            described_opinion__cluster_id=cluster_id
        ).count()
        if total:
            ParentheticalGroup.objects.filter(
                opinion__cluster_id=cluster_id
            ).update(score=F("score") * ((total + deleted) / total))
    for member_ids in members_by_group.values():
        members = list(
            Parenthetical.objects.filter(pk__in=member_ids)
            .select_related("described_opinion")
            .order_by("-score")
        )
        if not members:
            continue
        total = totals[members[0].described_opinion.cluster_id]
        for computed in compute_parenthetical_groups(members):
            group = ParentheticalGroup.objects.create(
                opinion=computed.representative.described_opinion,
                representative=computed.representative,
                # The score is computed as a share of the given members
                score=computed.score * len(members) / total,
                size=computed.size,
            )
            group.parentheticals.set(computed.parentheticals)


def repoint_cluster_references(
    original: OpinionCluster, duplicate: OpinionCluster
) -> None:
    """Point to the original what `update_referencing_objects` leaves out.

    SCOTUS maps would be deleted with the duplicate, and the opinion page's
    view counter and opinion alert hits name the cluster by its id.

    Args:
        original: The cluster to keep.
        duplicate: The cluster to merge into it.
    """
    SCOTUSMap.objects.filter(cluster_start=duplicate).update(
        cluster_start=original
    )
    SCOTUSMap.objects.filter(cluster_end=duplicate).update(
        cluster_end=original
    )
    for scotus_map in SCOTUSMap.objects.filter(clusters=duplicate):
        scotus_map.clusters.remove(duplicate)
        scotus_map.clusters.add(original)

    # The label of `view_opinion`'s counter
    if duplicate_views := GenericCount.objects.filter(
        label=f"o.{duplicate.pk}:view"
    ).first():
        views, _ = GenericCount.objects.get_or_create(
            label=f"o.{original.pk}:view"
        )
        GenericCount.objects.filter(pk=views.pk).update(
            value=F("value") + duplicate_views.value
        )
        duplicate_views.delete()

    # An opinion hit has the opinion content type but the cluster id (see
    # `percolator_response_processing`)
    ScheduledAlertHit.objects.filter(
        content_type=ContentType.objects.get_for_model(Opinion),
        object_id=duplicate.pk,
    ).update(object_id=original.pk)


def reindex_merged_cluster(
    original: OpinionCluster, moved_ids: list[int], duplicate_id: int
) -> None:
    """Update the search index once the merge is committed.

    The opinions were moved by a queryset update, which sends no signal,
    and deleting the duplicate cluster removes its own document but not
    those of its opinions, so they're removed from the duplicate's routing
    by hand, like in `merge_opinion_versions`. The cluster and its main
    opinions are then indexed again, which also brings the panel and
    citations moved without signals.

    Args:
        original: The merged cluster.
        moved_ids: The ids of the opinions moved from the duplicate.
        duplicate_id: The id of the duplicate cluster.
    """
    main_ids = set(
        original.sub_opinions.filter(main_version__isnull=True).values_list(
            "pk", flat=True
        )
    )

    def index_opinion(pk: int) -> Signature:
        return es_save_document.si(
            pk, "search.Opinion", OpinionDocument.__name__, True
        )

    def queue_tasks() -> None:
        es_save_document.delay(
            original.pk,
            "search.OpinionCluster",
            OpinionClusterDocument.__name__,
            True,
        )
        for pk in moved_ids:
            removal = remove_document_from_es_index.si(
                OpinionDocument.__name__, ES_CHILD_ID(pk).OPINION, duplicate_id
            )
            if pk in main_ids:
                # Both documents have the same id and may share a shard, so
                # the old one must be gone before the new one is indexed
                chain(removal, index_opinion(pk)).apply_async()
            else:
                removal.apply_async()
        for pk in main_ids.difference(moved_ids):
            index_opinion(pk).apply_async()

    transaction.on_commit(queue_tasks)


def docket_has_attached_data(docket: Docket) -> bool:
    """Check whether anything besides its history is attached to a docket.

    Every relation is read, so models added later are covered. Notes point
    to the docket through a generic key, so they are read apart.

    Args:
        docket: The docket.

    Returns:
        True if a row other than a pghistory event refers to it.
    """
    if (
        docket.originating_court_information_id
        or docket.idb_data
        or get_notes_for(docket).exists()
    ):
        return True
    for relation in Docket._meta.get_fields():
        if not (
            isinstance(relation, ForeignObjectRel)
            or relation.many_to_many
            or relation.one_to_many
        ):
            continue
        related_model = relation.related_model
        if not isinstance(related_model, type) or issubclass(
            related_model, Event
        ):
            # Events are history, which is kept when the docket is deleted
            continue
        if isinstance(relation, ForeignObjectRel):
            related = related_model._default_manager.filter(
                **{relation.field.name: docket}
            )
        else:
            related = getattr(docket, relation.name).all()
        if related.exists():
            return True
    return False


def merge_pair(
    original_id: int,
    duplicate_id: int,
    csv_courts: tuple[str, str] | None = None,
    delete_empty_docket: bool = False,
    other_duplicate_ids: list[int] | None = None,
) -> MergeSummary:
    """Merge a scan-created duplicate cluster into its original.

    The original keeps its id, gets the duplicate's citations and its empty
    fields filled, like on an import match (see `merge_into_cluster`), and
    the duplicate is deleted and redirected to it. Everything that refers
    to the duplicate or its opinions follows them. Nothing is changed when
    a check fails.

    The side whose main opinions have more words keeps them as the main
    ones, and the other side's become their versions. On a tie, including
    when neither has text, the original's are kept. A pair is skipped when
    its case names share no party (see `check_case_names`), when its
    citations conflict (see `check_citation_conflicts`) or when the
    duplicate's longer text lacks the original's (see
    `check_replaced_text`).

    Caveat: the original's docket is never changed. The duplicate's docket
    is only deleted when asked, if it's another docket that was created by
    the scanning project alone and has nothing else attached.

    Args:
        original_id: The id of the cluster to keep.
        duplicate_id: The id of the scan-created cluster to merge into it.
        csv_courts: The (original, duplicate) court ids the CSV gives, which
            allow a pair in different courts (see `find_pair`).
        delete_empty_docket: Delete the duplicate's docket when it's left
            empty.
        other_duplicate_ids: The ids of the original's other duplicates,
            whose citations must not conflict with the duplicate's.

    Returns:
        What the merge changed.

    Raises:
        SkipPair: If the pair must not be merged.
    """
    with (
        transaction.atomic(),
        pghistory.context(
            command="merge_scan_duplicate_clusters",
            original_id=original_id,
            duplicate_id=duplicate_id,
        ),
    ):
        original, duplicate = find_pair(original_id, duplicate_id, csv_courts)
        check_case_names(original, duplicate)
        check_citation_conflicts(
            original, duplicate, other_duplicate_ids or []
        )
        original_opinions = get_main_opinions(original)
        duplicate_opinions = get_main_opinions(duplicate)
        original_text = get_shown_text(original_opinions)
        duplicate_text = get_shown_text(duplicate_opinions)
        keep_original = len(original_text.split()) >= len(
            duplicate_text.split()
        )
        if not keep_original:
            check_replaced_text(original_text, duplicate_text)
        if not (
            pairs := plan_versions(
                original_opinions, duplicate_opinions, keep_original
            )
        ):
            raise SkipPair(
                f"the original's opinions {describe_opinions(original_opinions)}"
                " can't be paired with the duplicate's "
                f"{describe_opinions(duplicate_opinions)}"
            )
        summary = MergeSummary(
            merged_into=original.pk,
            versions=[(version.pk, main.pk) for version, main in pairs],
        )

        summary.citations_added = add_duplicate_citations(original, duplicate)
        summary.filled_fields = fill_cluster_fields(original, duplicate)
        get_authors = attrgetter("author_id", "author_str", "joined_by_str")
        for version, main in pairs:
            authors = get_authors(main)
            fill_from_version(main, version)
            if get_authors(main) != authors:
                main.save(
                    update_fields=[
                        "author",
                        "author_str",
                        "joined_by_str",
                        "date_modified",
                    ]
                )

        summary.moved_opinions = move_opinions(
            original, duplicate, keep_original
        )
        for opinion in duplicate_opinions:
            opinion.cluster = original
        deleted_by_cluster, members_by_group = find_groups_losing_members(
            original, [version for version, _ in pairs]
        )
        for version, main in pairs:
            make_version(version, main)
        repair_parenthetical_groups(deleted_by_cluster, members_by_group)
        update_referencing_objects(original, duplicate)
        repoint_cluster_references(original, duplicate)
        if original.parentheticals.exists():
            # Each cluster's groups were computed without the other's
            create_parenthetical_groups(original)

        # Citation finding counts each citing opinion once per cluster
        original.citation_count = (
            OpinionsCited.objects.filter(cited_opinion__cluster=original)
            .values("citing_opinion")
            .distinct()
            .count()
        )
        original.save(
            update_fields=[
                *summary.filled_fields,
                "source",
                "citation_count",
                "date_modified",
            ]
        )
        reindex_merged_cluster(original, summary.moved_opinions, duplicate.pk)

        ClusterRedirection.create_from_clusters(
            original, duplicate, ClusterRedirection.DUPLICATE
        )
        docket = duplicate.docket
        duplicate.delete()
        if (
            delete_empty_docket
            and docket.pk != original.docket_id
            and docket.source == Docket.SCANNING_PROJECT
            and not docket_has_attached_data(docket)
        ):
            summary.deleted_docket = docket.pk
            docket.delete()
    return summary


def merge_row(
    row: dict[str, str],
    dry_run: bool,
    delete_empty_docket: bool,
    other_duplicate_ids: list[int],
) -> dict[str, Any]:
    """Merge the pair of a CSV row in its own transaction or savepoint.

    A pair that fails a check or raises is left as it was, so the run goes
    on with the next row.

    Args:
        row: The CSV row, with `original_id` and `duplicate_id`, and
            optionally `original_court_id` and `duplicate_court_id`.
        dry_run: Only log the outcome as the one the merge would have;
            the caller rolls it back.
        delete_empty_docket: Delete the duplicate's docket when it's left
            empty.
        other_duplicate_ids: The ids of the other duplicates the CSV gives
            for the row's original.

    Returns:
        The columns of the result CSV, except the row number.
    """
    result = {
        "original_id": row["original_id"],
        "duplicate_id": row["duplicate_id"],
    }
    csv_courts = (
        row.get("original_court_id", ""),
        row.get("duplicate_court_id", ""),
    )
    try:
        summary = merge_pair(
            int(row["original_id"]),
            int(row["duplicate_id"]),
            csv_courts,
            delete_empty_docket,
            other_duplicate_ids,
        )
    except SkipPair as e:
        logger.info(
            "Skipping %s -> %s: %s",
            row["duplicate_id"],
            row["original_id"],
            e,
        )
        return result | {"outcome": "skipped", "reason": str(e)}
    except Exception as e:
        logger.exception(
            "Failed to merge %s into %s",
            row["duplicate_id"],
            row["original_id"],
        )
        return result | {"outcome": "failed", "reason": repr(e)}
    outcome = "would merge" if dry_run else "merged"
    logger.info(
        "%s %s into %s: %s",
        outcome.capitalize(),
        row["duplicate_id"],
        summary.merged_into,
        summary.as_row(),
    )
    return result | {"outcome": outcome} | summary.as_row()


def process_csv(
    csv_path: str,
    results_path: str,
    dry_run: bool,
    start_row: int,
    limit: int | None,
    delay: float,
    delete_empty_dockets: bool,
) -> Counter[str]:
    """Merge the pairs of a CSV, logging each row's result to another CSV.

    The result CSV is written as the rows are processed, so an interrupted
    run keeps the log of the rows it did.

    The citations of each duplicate are checked against those of every
    other duplicate of its original in the CSV, including the rows outside
    `start_row` and `limit`, so the outcome doesn't depend on row order.

    A dry run rolls back after each run of consecutive rows with the same
    original, so a later duplicate of an original is planned with the
    earlier ones merged, as in a real run.

    Caveat: a dry run misplans the rows of an original that aren't next to
    each other, and a duplicate docket left empty only by the rows of
    several originals.

    Args:
        csv_path: The CSV of pairs, with `original_id` and `duplicate_id`.
        results_path: The result CSV to create.
        dry_run: Roll the merges back.
        start_row: The first row to process, counting the rows after the
            header from 0.
        limit: The number of rows to process, or None for all.
        delay: Seconds to wait after each merge.
        delete_empty_dockets: Delete each duplicate's docket when it's
            left empty.

    Returns:
        The number of rows by outcome.

    Raises:
        CommandError: If the CSV lacks the id columns.
    """
    outcomes: Counter[str] = Counter()
    # A deleted row's search document is removed right away, not on commit
    # (see `ESSignalProcessor.handle_delete`), so a rollback wouldn't undo it
    es_disabled = (
        override_settings(ELASTICSEARCH_DISABLED=True)
        if dry_run
        else nullcontext()
    )
    duplicates_by_original: defaultdict[str, set[str]] = defaultdict(set)
    # The rows are read twice instead of kept, which takes about 230 MB for
    # the 88,800 rows of the production CSV
    with Path(csv_path).open(newline="", encoding="utf-8") as csv_file:
        reader = csv.DictReader(csv_file)
        if missing := {"original_id", "duplicate_id"}.difference(
            reader.fieldnames or []
        ):
            raise CommandError(f"The CSV lacks the columns {sorted(missing)}")
        for row in reader:
            if row["duplicate_id"].isdigit():
                duplicates_by_original[row["original_id"]].add(
                    row["duplicate_id"]
                )
    stop = None if limit is None else start_row + limit
    with (
        Path(csv_path).open(newline="", encoding="utf-8") as csv_file,
        Path(results_path).open("x", newline="", encoding="utf-8") as results,
        es_disabled,
    ):
        writer = csv.DictWriter(results, RESULT_COLUMNS)
        writer.writeheader()
        rows = itertools.islice(
            enumerate(csv.DictReader(csv_file)), start_row, stop
        )
        for _, group in itertools.groupby(
            rows, key=lambda item: item[1]["original_id"]
        ):
            # Outside a dry run each merge commits on its own
            with transaction.atomic() if dry_run else nullcontext():
                for index, row in group:
                    other_duplicate_ids = sorted(
                        int(pk)
                        for pk in duplicates_by_original[row["original_id"]]
                        if pk != row["duplicate_id"]
                    )
                    result = merge_row(
                        row, dry_run, delete_empty_dockets, other_duplicate_ids
                    )
                    writer.writerow({"row": index} | result)
                    results.flush()
                    outcomes[result["outcome"]] += 1
                    if result["outcome"] == "merged":
                        # Each merge queues search index tasks
                        time.sleep(delay)
                if dry_run:
                    transaction.set_rollback(True)
    return outcomes


class Command(VerboseCommand):
    """Merge the duplicate clusters of the scanned opinion import."""

    help = (
        "Merge the scan-created duplicate clusters listed in a CSV into "
        "their original clusters, keeping the longer text as the main "
        "opinion. A pair whose case names share no party, or whose merge "
        "would give the original two citations in one reporter, is skipped."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the command arguments.

        Args:
            parser: The command parser.
        """
        parser.add_argument(
            "csv_path",
            type=str,
            help="A CSV with one row per duplicate and the columns "
            "original_id and duplicate_id. Optional original_court_id and "
            "duplicate_court_id columns allow a pair in different courts.",
        )
        parser.add_argument(
            "--results",
            type=str,
            required=True,
            help="The CSV to log each row's outcome to. It must not exist.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Merge the pairs and roll them back, logging what would "
            "change. The merges are rolled back after each run of "
            "consecutive rows with the same original, so the output is "
            "only exact when the rows of each original are next to each "
            "other and, with --delete-empty-dockets, no duplicate docket "
            "is shared by the duplicates of several originals.",
        )
        parser.add_argument(
            "--start-row",
            type=int,
            default=0,
            help="The first row to process, counting the rows after the "
            "header from 0. Merged rows are skipped anyway, so a run started "
            "again only merges the rows left.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Process at most this many rows.",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=0.1,
            help="Seconds to wait after each merge, to throttle the search "
            "index tasks it queues.",
        )
        parser.add_argument(
            "--delete-empty-dockets",
            action="store_true",
            help="Delete a duplicate's docket left without clusters, if it "
            "isn't the original's, was created by the scanning project "
            "alone, and has nothing else attached. Dockets are kept by "
            "default, since they have no redirection.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Merge the pairs of the CSV.

        Raises:
            CommandError: If an option is out of range.
        """
        super().handle(*args, **options)
        if options["start_row"] < 0:
            raise CommandError("--start-row can't be negative.")
        if (limit := options["limit"]) is not None and limit < 1:
            raise CommandError("--limit must be at least 1.")
        outcomes = process_csv(
            options["csv_path"],
            options["results"],
            options["dry_run"],
            options["start_row"],
            limit,
            options["delay"],
            options["delete_empty_dockets"],
        )
        logger.info("Rows by outcome: %s", dict(outcomes))
