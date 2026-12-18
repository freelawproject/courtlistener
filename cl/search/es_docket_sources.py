"""Per-source configuration for the shared Elasticsearch signal-processing machinery.

Used by cl.lib.es_signal_processor and the ES indexing tasks in
cl.search.tasks. Each source's court_ids also feed the RECAP search court
picker and, with its frontend_search_flag, the RECAP search gate.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from django.conf import settings
from django.db import models
from django.db.models import Exists, OuterRef, Q, QuerySet

from cl.search.constants import (
    ACIS_COURT_IDS,
    SCOTUS_COURT_IDS,
    TAMES_COURT_IDS,
)
from cl.search.models import (
    BankruptcyInformation,
    Court,
    Docket,
    FederalCourtsQuerySet,
    FloridaDocketEntry,
    FloridaDocument,
    OpinionCluster,
    RECAPDocument,
    ScotusDocketMetadata,
    SCOTUSDocument,
    TexasDocketEntry,
    TexasDocument,
)

# The document models an ESDocketSource can index.
type SourceDocument = (
    RECAPDocument | SCOTUSDocument | TexasDocument | FloridaDocument
)


@dataclass(frozen=True)
class ESDocketSource:
    """Describes how one docket source's RECAP-style content plugs into the shared Elasticsearch signal-processing code.

    That content is docket entries, documents, and an optional docket-level
    metadata model.

    ``name`` identifies the source where a plain string is needed, e.g.
    the ``--source`` option of cl_index_parent_and_child_docs.

    ``docket_entries_related_name`` is the attribute on Docket that
    reaches this source's entries (e.g. ``docket_entries`` for RECAP).

    ``document_model`` is the Django model indexed into ESRECAPDocument
    for this source (e.g. RECAPDocument).

    ``child_id_property`` is the name of the ``ES_CHILD_ID`` property
    (in cl.search.documents) that generates this source's document ES
    _id. Each source needs its own prefix -- two sources sharing one
    could generate the same _id for different pks and silently overwrite
    each other's document.

    ``docket_belongs`` decides whether a given Docket is this source's.

    ``docket_filter`` returns a Q selecting the saved Dockets bulk indexing
    should pick for this source, matching what the signal processor
    indexes. It's a callable because this module is imported while models
    are still loading.

    ``ready_to_index`` decides whether there's enough data to index the
    Docket's own fields right now. Defaults to always-ready.

    ``metadata_model`` is the optional docket-level metadata model whose
    changes should cascade to the Docket (and its documents) in ES (e.g.
    BankruptcyInformation for RECAP, ScotusDocketMetadata for SCOTUS).

    ``uid_namespace`` prefixes the searchable ``uid`` and
    ``docket_entry_uid`` fields of this source's documents (e.g. "scotus"
    gives "scotus_123"). None for RECAP, whose documents keep the integer
    ``id`` and ``docket_entry_id`` fields instead.

    ``court_ids`` limits the source to Dockets from these courts, so
    has_entries can rule out other courts without a query. Also used where
    only an indexed document's court is known, like percolation and the
    alerts sweep. Empty means any court not claimed by another source
    (RECAP).

    ``percolator_setting`` names the boolean setting that turns on search
    alerts (percolation) for this source's dockets and documents.

    ``in_alerts_sweep`` is whether the daily RECAP alerts sweep
    (cl_send_recap_alerts) covers this source. Sources outside it only
    trigger alerts through the percolator.

    ``frontend_search_flag`` names the waffle flag that decides whether the
    search frontend shows this source. Where it's off, RECAP searches leave
    its courts out (see gated_court_ids), and the search APIs always do
    unless they include the source themselves. None for sources shown
    everywhere, like RECAP.
    """

    name: str
    docket_entries_related_name: str
    document_model: type[models.Model]
    child_id_property: str
    docket_belongs: Callable[[Docket], bool]
    docket_filter: Callable[[], Q]
    metadata_model: type[models.Model] | None
    percolator_setting: str
    ready_to_index: Callable[[Docket], bool] = lambda docket: True
    uid_namespace: str | None = None
    court_ids: frozenset[str] = frozenset()
    in_alerts_sweep: bool = True
    frontend_search_flag: str | None = None

    def has_entries(self, docket: Docket) -> bool:
        """Whether the Docket has any docket entries from this source.

        Dockets from a court outside ``court_ids`` return False without a
        query, so callers can check every source on each Docket save
        without an extra EXISTS query per source.
        """
        if self.court_ids and docket.court_id not in self.court_ids:
            return False
        return getattr(docket, self.docket_entries_related_name).exists()


def _scotus_docket_belongs(docket: Docket) -> bool:
    """True for a court_id="scotus" Docket that is real SCOTUS content, not one created only to hold a scraped Opinion. merge_scotus_docket uses the same source=SCRAPER value cl_scrape_opinions sets for every scraped Opinion, so source alone can't tell the two apart.

    True if the Docket was explicitly marked at save time
    (merge_scotus_docket sets `docket._index_in_es` before its first
    save), or if it already has a ScotusDocketMetadata row.
    ScotusDocketMetadata is what keeps the Docket belonging on every
    save after the first.
    """
    if docket.court_id not in SCOTUS_COURT_IDS:
        return False
    return (
        getattr(docket, "_index_in_es", False)
        or getattr(docket, "scotus_metadata", None) is not None
    )


def _scotus_docket_filter() -> Q:
    """Select court_id="scotus" Dockets with a ScotusDocketMetadata row or at least one SCOTUSDocument. _index_in_es only exists in memory, so it can't be matched in SQL; Dockets with a document are included because es_save_document indexes a document's Docket along with it when the Docket isn't indexed yet."""
    # The court filter wraps both branches so the query can use the court
    # index instead of checking every Docket.
    return Q(court_id="scotus") & (
        Q(scotus_metadata__isnull=False)
        | Q(
            Exists(
                SCOTUSDocument.objects.filter(
                    docket_entry__docket=OuterRef("pk")
                )
            )
        )
    )


def _scotus_ready_to_index(docket: Docket) -> bool:
    """True once the Docket has a ScotusDocketMetadata row. capital_case lives there, so waiting for it means the Docket's first ES write already has every field, instead of an incomplete first write followed by a second one once the metadata arrives."""
    return getattr(docket, "scotus_metadata", None) is not None


def _texas_docket_belongs(docket: Docket) -> bool:
    """True for a TAMES Docket, not one created only to hold a scraped Opinion. Like SCOTUS, merge_texas_docket and the opinion scrapers both use source=SCRAPER, so source alone can't tell the two apart.

    True if the Docket was explicitly marked at save time
    (merge_texas_docket sets `docket._index_in_es` before its save), or if
    it already has Texas entries. The entries are what keep the Docket
    belonging on saves outside the merger, such as admin edits; a Docket
    merged with no entries is only updated by the next merge.
    """
    if docket.court_id not in TAMES_COURT_IDS:
        return False
    return (
        getattr(docket, "_index_in_es", False)
        or TexasDocketEntry.objects.filter(docket=docket).exists()
    )


def _texas_docket_filter() -> Q:
    """Select TAMES-court Dockets with a TexasDocketEntry or without an OpinionCluster, so bulk indexing also picks TAMES Dockets with no entries yet while leaving out the Dockets created only to hold a scraped Opinion.

    The signal processor can't use this rule: opinion scrapers save a new
    Docket before its OpinionCluster, so at that save the Docket has
    neither.
    """
    # The court filter wraps both branches so the query can use the court
    # index instead of checking every Docket.
    return Q(court_id__in=TAMES_COURT_IDS) & (
        Q(Exists(TexasDocketEntry.objects.filter(docket=OuterRef("pk"))))
        | ~Q(Exists(OpinionCluster.objects.filter(docket=OuterRef("pk"))))
    )


def _florida_docket_belongs(docket: Docket) -> bool:
    """True for an ACIS Docket, not one created only to hold a scraped Opinion. Like Texas, FloridaDocketMerger and the opinion scrapers both use source=SCRAPER, so source alone can't tell the two apart.

    True if FloridaDocketMerger marked the Docket at save time (it sets
    `docket._index_in_es`), or if it already has Florida entries, which
    keep it belonging on saves outside the merger, such as admin edits.
    """
    if docket.court_id not in ACIS_COURT_IDS:
        return False
    return (
        getattr(docket, "_index_in_es", False)
        or FloridaDocketEntry.objects.filter(docket=docket).exists()
    )


def _florida_docket_filter() -> Q:
    """Select ACIS-court Dockets with a FloridaDocketEntry or without an OpinionCluster, like _texas_docket_filter."""
    return Q(court_id__in=ACIS_COURT_IDS) & (
        Q(Exists(FloridaDocketEntry.objects.filter(docket=OuterRef("pk"))))
        | ~Q(Exists(OpinionCluster.objects.filter(docket=OuterRef("pk"))))
    )


RECAP_ES_SOURCE = ESDocketSource(
    name="recap",
    docket_entries_related_name="docket_entries",
    document_model=RECAPDocument,
    child_id_property="RECAP",
    docket_belongs=lambda docket: docket.source in Docket.RECAP_SOURCES(),
    docket_filter=lambda: Q(source__in=Docket.RECAP_SOURCES()),
    metadata_model=BankruptcyInformation,
    percolator_setting="PERCOLATOR_RECAP_SEARCH_ALERTS_ENABLED",
)
SCOTUS_ES_SOURCE = ESDocketSource(
    name="scotus",
    docket_entries_related_name="scotus_docket_entries",
    document_model=SCOTUSDocument,
    child_id_property="SCOTUS",
    docket_belongs=_scotus_docket_belongs,
    docket_filter=_scotus_docket_filter,
    metadata_model=ScotusDocketMetadata,
    percolator_setting="PERCOLATOR_SCOTUS_SEARCH_ALERTS_ENABLED",
    ready_to_index=_scotus_ready_to_index,
    uid_namespace="scotus",
    court_ids=SCOTUS_COURT_IDS,
    frontend_search_flag="scotus_docket_page",
    # The sweep reads RECAP's integer ids, which SCOTUS documents leave
    # empty; SCOTUS alerts always go through the percolator.
    in_alerts_sweep=False,
)
TEXAS_ES_SOURCE = ESDocketSource(
    name="texas",
    docket_entries_related_name="texasdocketentry_set",
    document_model=TexasDocument,
    child_id_property="TEXAS",
    docket_belongs=_texas_docket_belongs,
    docket_filter=_texas_docket_filter,
    metadata_model=None,
    percolator_setting="PERCOLATOR_TEXAS_SEARCH_ALERTS_ENABLED",
    uid_namespace="texas",
    court_ids=TAMES_COURT_IDS,
    frontend_search_flag="texas_docket_page",
    # Like SCOTUS, Texas documents leave RECAP's integer ids empty, so
    # Texas alerts only go through the percolator.
    in_alerts_sweep=False,
)
FLORIDA_ES_SOURCE = ESDocketSource(
    name="florida",
    docket_entries_related_name="florida_docket_entries",
    document_model=FloridaDocument,
    child_id_property="FLORIDA",
    docket_belongs=_florida_docket_belongs,
    docket_filter=_florida_docket_filter,
    metadata_model=None,
    percolator_setting="PERCOLATOR_FLORIDA_SEARCH_ALERTS_ENABLED",
    uid_namespace="florida",
    court_ids=ACIS_COURT_IDS,
    frontend_search_flag="florida_docket_page",
    in_alerts_sweep=False,
)

# Every known source, used wherever the shared code needs to loop over all
# of them uniformly.
ALL_ES_SOURCES: tuple[ESDocketSource, ...] = (
    RECAP_ES_SOURCE,
    SCOTUS_ES_SOURCE,
    TEXAS_ES_SOURCE,
    FLORIDA_ES_SOURCE,
)

# Each source by name, for callers that only have a string (CLI options,
# Celery task arguments).
ES_SOURCE_BY_NAME: dict[str, ESDocketSource] = {
    source.name: source for source in ALL_ES_SOURCES
}

# Every model (document or metadata) belonging to a source, mapped back to
# that source -- so a caller with only a model TYPE on hand (e.g. a
# signal's `instance`) can recover the rest of that source's configuration.
SOURCE_BY_MODEL: dict[type[models.Model], ESDocketSource] = {
    **{source.document_model: source for source in ALL_ES_SOURCES},
    **{
        source.metadata_model: source
        for source in ALL_ES_SOURCES
        if source.metadata_model is not None
    },
}


def source_for_court(court_id: str) -> ESDocketSource:
    """Return the source that owns the indexed dockets of a court.

    Only valid for dockets that are in the RECAP index: e.g. a "scotus"
    Docket created only to hold a scraped Opinion isn't SCOTUS content, but
    it's never indexed either.
    """
    for source in ALL_ES_SOURCES:
        if court_id in source.court_ids:
            return source
    return RECAP_ES_SOURCE


def percolator_enabled(source: ESDocketSource) -> bool:
    """Whether search alerts (percolation) are on for a source."""
    return bool(getattr(settings, source.percolator_setting, False))


def es_uid(model: type[models.Model], pk: int) -> str | None:
    """Return the ES uid of a source's object, its pk prefixed with the source's uid_namespace, e.g. "scotus_123". It's what ESRECAPDocument's uid and docket_entry_uid fields hold, so it can be used to match those documents in a search query.

    :param model: The document model whose source namespaces the uid. For
    docket_entry_uid, pass the document model with the docket entry's pk.
    :param pk: The pk to prefix.
    :return: The uid, or None for sources without a uid_namespace, like
    RECAP, whose documents are matched by their integer id fields instead.
    """
    source = SOURCE_BY_MODEL.get(model)
    if not source or not source.uid_namespace:
        return None
    return f"{source.uid_namespace}_{pk}"


def gated_court_ids(included_sources: tuple[str, ...]) -> list[str]:
    """Return the courts RECAP searches must leave out: those of the gated sources (with a frontend_search_flag) other than included_sources.

    :param included_sources: Names of the gated sources the request may see
    (see frontend_search_sources).
    """
    return sorted(
        court_id
        for source in ALL_ES_SOURCES
        if source.frontend_search_flag and source.name not in included_sources
        for court_id in source.court_ids
    )


def recap_search_courts(
    included_sources: tuple[str, ...],
) -> QuerySet[Court]:
    """Return the courts offered in the RECAP search court picker: the PACER courts plus the ones every other registered source adds. Use it only for search; PACER-specific code (scrapers, uploads) must keep using all_pacer_courts(), which excludes non-PACER courts like SCOTUS.

    :param included_sources: Names of the gated sources the search can
    return (see frontend_search_sources). Courts of the other gated sources
    aren't offered.
    """
    # federal_courts is typed as a plain Manager, which hides the
    # FederalCourtsQuerySet methods from the type checker.
    pacer_courts = cast(
        FederalCourtsQuerySet, Court.federal_courts
    ).all_pacer_courts()
    gated_ids = gated_court_ids(included_sources)
    source_court_ids = [
        court_id
        for source in ALL_ES_SOURCES
        for court_id in source.court_ids
        if court_id not in gated_ids
    ]
    if not source_court_ids:
        return pacer_courts
    return (
        Court.objects.filter(pk__in=source_court_ids, in_use=True)
        | pacer_courts
    )
