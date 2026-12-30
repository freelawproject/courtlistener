"""Per-source configuration for fetching and rendering docket entries.

The source instances (``RECAP``, ``SCOTUS``, ``TEXAS``, ``FLORIDA``), the ``BY_COURT_ID`` map and
``source_for_court_id`` are meant to be read through the module, as
``docket_entry_sources.RECAP``, so they stay visually distinct from the
unrelated docket *data* sources in ``cl.search.docket_sources``
(``Docket.RECAP_SOURCES()``, ``Docket.RECAP``).
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, NotRequired, TypedDict, cast

from django.db.models import (
    Exists,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.html import conditional_escape, format_html_join
from django.utils.safestring import SafeString, mark_safe

from cl.custom_filters.templatetags.extras import http_url
from cl.search.constants import (
    ACIS_COURT_IDS,
    SCOTUS_COURT_IDS,
    TAMES_COURT_IDS,
)
from cl.search.models import (
    CaseTransfer,
    Court,
    Docket,
    DocketEntry,
    FederalCourtsQuerySet,
    FloridaDocketEntry,
    FloridaDocument,
    OpinionsCitedByRECAPDocument,
    RECAPDocument,
    SCOTUSDocketEntry,
    ScotusDocketMetadata,
    SCOTUSDocument,
    TexasDocketEntry,
    TexasDocument,
    TrialCourtData,
)
from cl.search.state.florida.models import FLORIDA_TIMEZONE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

# The entry and document models a DocketEntrySource can serve.
type SourceDocketEntry = (
    DocketEntry | SCOTUSDocketEntry | TexasDocketEntry | FloridaDocketEntry
)
type SourceDocument = (
    RECAPDocument | SCOTUSDocument | TexasDocument | FloridaDocument
)
# One document in the document page's attachments menu:
# (pk, attachment_number, description, doc_num).
type DocumentMenuRow = tuple[int, int | None, str, str]


class MetadataItem(TypedDict):
    """Shape of a single item in a metadata description list.

    Rendered by both the c-metadata-section cotton component and
    includes/metadata_section.html.

    one_click_select is a flag and tooltip_message/suffix_tooltip_message
    are plain content -- each stack decides its own concrete
    styling/mechanism. Setting a message is what shows its tooltip.
    tooltip_message may contain HTML; the caller must mark_safe it.
    """

    label: str
    value: str
    url: NotRequired[str]
    nofollow: NotRequired[bool]
    is_external: NotRequired[bool]
    # When set with url, the label itself is the link (no separate
    # value text) -- e.g. "Questions Presented".
    is_label_link: NotRequired[bool]
    aria_label: NotRequired[str]
    suffix_text: NotRequired[str]
    suffix_url: NotRequired[str]
    suffix_nofollow: NotRequired[bool]
    suffix_is_external: NotRequired[bool]
    suffix_aria_label: NotRequired[str]
    suffix_tooltip_message: NotRequired[str]
    suffix_tooltip_label: NotRequired[str]
    one_click_select: NotRequired[bool]
    tooltip_message: NotRequired[str]


class MetadataSection(TypedDict):
    """Shape of one rendered metadata section.

    Rendered by both the c-metadata-section cotton component and
    includes/metadata_section.html. A section with no items renders nothing, so
    callers MAY return empty sections rather than filtering them out.
    """

    items: list[MetadataItem]
    title: NotRequired[str]


def build_scotus_metadata(
    scotus_metadata: ScotusDocketMetadata | None,
) -> list[MetadataItem]:
    """Build metadata items for the SCOTUS docket metadata section."""
    if not scotus_metadata:
        return []

    items: list[MetadataItem] = []

    if scotus_metadata.capital_case:
        items.append({"label": "Capital Case", "value": "Yes"})

    if scotus_metadata.date_discretionary_court_decision:
        items.append(
            {
                "label": "Date of Discretionary Court Decision",
                "value": date_format(
                    scotus_metadata.date_discretionary_court_decision,
                    "N j, Y",
                ),
            }
        )

    if scotus_metadata.linked_with:
        items.append(
            {"label": "Linked With", "value": scotus_metadata.linked_with}
        )

    if scotus_metadata.questions_presented_file:
        items.append(
            {
                "label": "Questions Presented",
                "value": "Questions Presented",
                "url": scotus_metadata.questions_presented_file.url,
                "is_label_link": True,
            }
        )
    elif http_url(scotus_metadata.questions_presented_url):
        items.append(
            {
                "label": "Questions Presented",
                "value": "Questions Presented",
                "url": scotus_metadata.questions_presented_url,
                "is_external": True,
                "is_label_link": True,
            }
        )

    return items


class AdminNames(NamedTuple):
    """Admin URL/permission names for one of the two admin links rd_admin_tools.html shows -- one for the docket entry, one for the document itself."""

    entry: str
    document: str


class InitialDocumentButton(NamedTuple):
    """The initial-document button of one docket in the search results.

    ``url`` links to our own page for the document, and ``external_url``
    to the document outside CourtListener. ``text`` is the button label.
    """

    url: str | None
    external_url: str | None
    text: str


def _always_has_actions(document: Any) -> bool:
    """Return True: by default every document gets its action buttons."""
    return True


def _always_listed(document: Any) -> bool:
    """Return True: by default every document is listed under its entry."""
    return True


def _no_metadata_items(docket: Docket) -> list[MetadataItem]:
    """Return no items: by default a source adds nothing to the core docket metadata block."""
    return []


def _no_metadata_sections(docket: Docket) -> list[MetadataSection]:
    """Return no sections: by default a source adds no metadata sections of its own."""
    return []


def _entry_description(entry: Any) -> str:
    """Return the entry's own description: by default that's all the docket page shows for an entry."""
    return entry.description


def _document_description(document: Any) -> str:
    """Return the document's own description, as the docket page has always shown it."""
    return document.description


def _download_pdf_label(document: Any) -> str:
    """Return the download button's label for a source whose stored files are always PDFs."""
    return "Download PDF"


def _filter_by_date_field(
    entries: QuerySet, filed_after: date | None, filed_before: date | None
) -> QuerySet:
    """Keep the entries filed within the given days, both included, for a source whose date_filed is a date."""
    if filed_after:
        entries = entries.filter(date_filed__gte=filed_after)
    if filed_before:
        entries = entries.filter(date_filed__lte=filed_before)
    return entries


def _pdf_format_label(document: Any) -> str:
    """Return the format name the document page shows for a source whose stored files are always PDFs."""
    return "PDF"


def _numbered_document_reference(document: Any) -> str:
    """Return how the document page title refers to a numbered document, like "#12" or "#12, Att. #3"."""
    attachment = (
        f", Att. #{document.attachment_number}"
        if document.attachment_number
        else ""
    )
    return f"#{document.document_number}{attachment}"


@dataclass(frozen=True)
class DocketEntrySource:
    """Describes how to fetch, sort, and display docket entries and documents for one 'flavor' of docket. RECAP/PACER is the default; SCOTUS is the first override. A future state-specific model plugs in by adding one more instance and mapping its court ids below.

    ``empty_message`` is the sentence shown in place of the entry list
    when the docket has no entries at all. It carries no wrapper, so the
    caller supplies the surrounding element. Per-source copy that is plain
    text is a field here; copy that needs markup gets a dispatch template
    via ``component``.

    ``component`` picks which file renders this source's copy that needs
    markup. Both template stacks hold one file per component: under
    cotton/, the docket_source_button/, docket_source_attribution/ and
    document_source_link/ folders; under includes/, those three plus
    docket_empty_cta/, docket_source_li/, document_download_button/ and
    document_unavailable_message/. A source named "xyz" needs
    xyz.html in every folder of both stacks. A missing one fails at render
    time with an error that doesn't name it, so DocketSourceComponentTest
    checks that every component resolves. Sources that render the same
    copy MAY share a component instead of copying files.

    ``document_detail_url`` returns a CourtListener path that we build
    ourselves, or None. docket_entry_rows.html renders it unfiltered into
    an ``href``, so a source MUST NOT return an externally sourced URL
    from it.

    ``document_external_url`` points outside CourtListener, so its scheme
    MUST be guaranteed by us: either build the URL from a hardcoded
    prefix, as ``RECAPDocument.pacer_url`` does, or filter it through
    ``http_url``, as ``_scotus_document_external_url`` does. A source MUST
    NOT return a raw third-party string.

    ``metadata_items`` returns items appended to the core docket metadata
    block, so they render as part of that block with no heading or visual
    division (e.g. the SCOTUS docket metadata). ``metadata_sections``
    returns standalone titled sections rendered before the common ones
    (e.g. RECAP's Bankruptcy Information). A section titled like a common
    one replaces it, as Texas does with Originating Court Information.

    ``docket_url`` returns the docket's page on the source's own site, or
    None when the source has no page for it. core_docket_data() resolves
    it once into the ``docket_source_url`` context variable, which gates
    the docket toolbar in docket_tabs.html -- gating on
    ``docket.pacer_docket_url`` there would hide the toolbar for every
    non-PACER source.

    ``initial_document_buttons`` takes docket ids and returns the
    initial-document button for each docket that has one, keyed by docket
    id. The search results use it, so it MUST answer for a whole page of
    dockets in a constant number of queries.

    ``main_docs_prefetch`` returns a Prefetch that populates ``main_docs``
    with the one document representing an entry in the docket RSS feed
    (DocketFeed.items()).

    ``document_is_listed`` decides whether the docket page and its CSV
    export list a document under its entry. A source returns False for
    documents that only exist to index their entry, like SCOTUS and Florida
    placeholders.

    ``launch_flag`` names the flag that hides this source's dockets until
    launch, or None when they are public. While the flag is off for a
    request, every docket and document page of the source returns a 404;
    see ``is_source_hidden`` in cl.opinion_page.utils.

    ``has_entry_numbers`` says whether the source's entries carry an
    ``entry_number``. When False, the docket page drops its "Documents"
    range filter, since there is nothing to filter on.

    ``entry_display_text`` returns the text the docket page shows for an
    entry, which the view puts on ``entry.display_text``. The legacy stack
    renders it unescaped, as it always did for RECAP descriptions, so a
    source that builds it from scraped fields MUST escape them, e.g. with
    ``format_html_join``, as ``_texas_entry_display_text`` does.

    ``document_download_label`` returns the label of the button that
    downloads a document's stored file, which ``attach_display_fields`` puts
    on ``document.download_label``. It's "Download PDF" unless the source
    stores other formats.

    ``document_format_label`` names the stored file's format, like "PDF",
    for the document page's tab and links. ``attach_display_fields`` puts
    it on ``document.format_label``.

    ``document_reference`` returns how the document page title refers to a
    document: "#12, Att. #3" by default, for sources that number their
    documents.

    ``document_display_description`` does the same for each document's
    description, which ``attach_display_fields`` puts on
    ``document.display_description``. The legacy stack renders it unescaped
    too, so a source whose descriptions come from a scraper MUST escape
    them.

    ``filter_date_filed`` keeps the entries filed within the days of the
    docket page's "Filed after" and "Filed before" filters, both included.
    The default compares the days with ``date_filed`` directly, which only
    works when it is a date. A source that stores a timestamp, like
    Florida, MUST compare it with the start and end of each day in the
    court's timezone instead.

    ``document_menu_rows`` returns the documents listed in the document
    page's attachments menu, each with the ``doc_num`` of its own page. It
    is for sources whose documents don't share their entry's ``doc_num``,
    like Texas and Florida, where each document's page is keyed by its
    own UUID.
    None lists the documents that ``documents_for_docket_and_number``
    found for the page, as RECAP and SCOTUS do.

    Every callable below touches the ORM, so callers in async views MUST
    wrap them in ``sync_to_async``.
    """

    entries_queryset: Callable[[Docket], QuerySet[SourceDocketEntry]]
    documents_for_entry: Callable[[Any], Iterable]
    main_docs_prefetch: Callable[[], Prefetch]
    order_by_asc: tuple[str, ...]
    order_by_desc: tuple[str, ...]
    # Single-document lookup, for the document detail page, which reads
    # pk, attachment_number and description from the queryset's rows.
    documents_for_docket_and_number: Callable[
        [int, str], QuerySet[SourceDocument]
    ]
    get_document_for_render: Callable[[int], Awaitable[Any]]
    document_is_attachment: Callable[[Any], bool]
    document_label: Callable[[Any], str]
    document_detail_url: Callable[[Any], str | None]
    document_external_url: Callable[[Any], str | None]
    docket_url: Callable[[Docket], str | None]
    component: str
    empty_message: str
    initial_document_buttons: Callable[
        [Iterable[int]], dict[int, InitialDocumentButton]
    ]
    has_pay_and_pray: bool = True
    admin_url_names: AdminNames = AdminNames(
        entry="admin:search_docketentry_change",
        document="admin:search_recapdocument_change",
    )
    # Model names used to build the view/change/delete
    # permission triad checked before showing an admin link.
    admin_perm_names: AdminNames = AdminNames(
        entry="docketentry",
        document="recapdocument",
    )
    admin_document_label: str = "RECAP Document"
    document_has_actions: Callable[[Any], bool] = _always_has_actions
    document_is_listed: Callable[[Any], bool] = _always_listed
    metadata_items: Callable[[Docket], list[MetadataItem]] = _no_metadata_items
    metadata_sections: Callable[[Docket], list[MetadataSection]] = (
        _no_metadata_sections
    )
    launch_flag: str | None = None
    has_entry_numbers: bool = True
    entry_display_text: Callable[[Any], str] = _entry_description
    document_display_description: Callable[[Any], str] = _document_description
    document_download_label: Callable[[Any], str] = _download_pdf_label
    filter_date_filed: Callable[
        [QuerySet, date | None, date | None], QuerySet
    ] = _filter_by_date_field
    document_format_label: Callable[[Any], str] = _pdf_format_label
    document_reference: Callable[[Any], str] = _numbered_document_reference
    document_menu_rows: Callable[[Any], list[DocumentMenuRow]] | None = None


def attach_display_fields(source: DocketEntrySource, document: Any) -> None:
    """Resolve one document's display fields from its source, in place."""
    document.is_attachment = source.document_is_attachment(document)
    document.label = source.document_label(document)
    document.detail_url = source.document_detail_url(document)
    document.external_url = source.document_external_url(document)
    document.has_actions = source.document_has_actions(document)
    document.display_description = source.document_display_description(
        document
    )
    document.download_label = source.document_download_label(document)
    document.format_label = source.document_format_label(document)


# RECAP


def _recap_entries(docket: Docket) -> QuerySet[DocketEntry]:
    """Return this docket's DocketEntry queryset, with recap_documents prefetched for the docket page's entry list."""
    return docket.docket_entries.all().prefetch_related(
        Prefetch(
            "recap_documents",
            queryset=RECAPDocument.objects.defer("plain_text"),
        )
    )


def _recap_documents_for_entry(de: DocketEntry) -> QuerySet[RECAPDocument]:
    """Return the RECAPDocuments attached to this docket entry."""
    return de.recap_documents.all()


def _recap_main_docs_prefetch() -> Prefetch:
    """Prefetch each entry's main document into `main_docs`.

    Used for the docket RSS feed's description and enclosure.
    """
    return Prefetch(
        "recap_documents",
        queryset=RECAPDocument.objects.filter(
            document_type=RECAPDocument.PACER_DOCUMENT
        )
        .defer("plain_text")
        .order_by("date_created")[:1],
        to_attr="main_docs",
    )


def _recap_docket_url(docket: Docket) -> str | None:
    """Return the docket's PACER docket report URL, or None."""
    return docket.pacer_docket_url


def _recap_document_is_attachment(document: RECAPDocument) -> bool:
    """Return whether one RECAP document is an attachment (vs. the main document) within its entry."""
    return document.document_type == document.ATTACHMENT


def _recap_document_label(document: RECAPDocument) -> str:
    """Return the label identifying one RECAP document within its entry."""
    if document.document_type == RECAPDocument.ATTACHMENT:
        return f"Attachment {document.attachment_number}"
    return "Main Document"


def _recap_document_detail_url(document: RECAPDocument) -> str | None:
    """Return the URL of the CourtListener page for one RECAP document, or None if we don't have the file yet."""
    if not document.filepath_local:
        return None
    # Numberless minute entries have no URL of their own; get_absolute_url
    # returns an empty string for them.
    return document.get_absolute_url() or None


def _recap_document_external_url(document: RECAPDocument) -> str | None:
    """Return the PACER URL for one RECAP document, or None if it has none."""
    return document.pacer_url or None


def _recap_document_has_actions(document: RECAPDocument) -> bool:
    """Return whether one RECAP document gets action buttons.

    Numberless minute entries are not individually addressable on PACER, so
    there is nothing to download, buy or pray for. Both stacks hide the
    whole action area for them through ``has_actions``, in
    includes/de_list.html and cotton/docket_entry_rows.html.
    """
    return bool(document.document_number)


def _recap_metadata_sections(docket: Docket) -> list[MetadataSection]:
    """Build the metadata sections specific to a RECAP/PACER docket."""
    # Imported here rather than at module scope because cl.opinion_page.utils
    # imports from this module.
    from cl.opinion_page.utils import build_bankruptcy_metadata

    bankr_info = getattr(docket, "bankruptcy_information", None)
    return [
        {
            "items": build_bankruptcy_metadata(bankr_info),
            "title": "Bankruptcy Information",
        },
    ]


def _recap_documents_for_docket_and_number(
    docket_id: int, doc_num: str
) -> QuerySet[RECAPDocument]:
    """Look up RECAPDocuments by docket and document_number, for the document detail page."""
    return RECAPDocument.objects.filter(
        docket_entry__docket_id=docket_id, document_number=doc_num
    )


async def _get_recap_document_for_render(pk: int) -> RECAPDocument:
    """Fetch a single RECAPDocument for the document detail page, with the docket/court relation and the authorities annotation it needs already loaded."""
    return (
        await RECAPDocument.objects.select_related(
            "docket_entry__docket__court"
        )
        .annotate(
            authorities=Exists(
                OpinionsCitedByRECAPDocument.objects.filter(
                    citing_document=OuterRef("pk")
                )
            )
        )
        .aget(pk=pk)
    )


def _recap_initial_document_buttons(
    docket_ids: Iterable[int],
) -> dict[int, InitialDocumentButton]:
    """Return the initial-document button of each RECAP docket: a link to document #1 when we have its PDF, otherwise a link to buy it on PACER."""
    # This query retrieves initial documents considering two
    # possibilities:
    # 1. For district, bankruptcy, and appellate entries where we don't know
    #    if the entry contains attachments, it considers:
    #    document_number=1 and attachment_number=None and document_type=PACER_DOCUMENT
    #    This represents the main document with document_number 1.
    # 2. For appellate entries where the attachment page has already been
    #    merged, it considers:
    #    document_number=1 and attachment_number=1 and document_type=ATTACHMENT
    #    This represents document_number 1 that has been converted to an attachment.

    # federal_courts is typed as a plain Manager, which hides the
    # FederalCourtsQuerySet methods from the type checker.
    federal_courts = cast("FederalCourtsQuerySet", Court.federal_courts)
    appellate_court_ids = federal_courts.appellate_courts().values_list(
        "pk", flat=True
    )
    initial_documents = (
        RECAPDocument.objects.filter(
            Q(
                Q(
                    attachment_number=None,
                    document_type=RECAPDocument.PACER_DOCUMENT,
                )
                | Q(
                    attachment_number=1,
                    document_type=RECAPDocument.ATTACHMENT,
                    docket_entry__docket__court_id__in=appellate_court_ids,
                )
            ),
            docket_entry__docket_id__in=docket_ids,
            document_number="1",
        )
        .select_related(
            "docket_entry",
            "docket_entry__docket",
            "docket_entry__docket__court",
        )
        .only(
            "pk",
            "document_type",
            "document_number",
            "attachment_number",
            "pacer_doc_id",
            "is_available",
            "filepath_local",
            "docket_entry__docket_id",
            "docket_entry__docket__slug",
            "docket_entry__docket__pacer_case_id",
            "docket_entry__docket__court__jurisdiction",
            "docket_entry__docket__court_id",
        )
    )
    buttons: dict[int, InitialDocumentButton] = {}
    for initial_document in initial_documents:
        if initial_document.has_valid_pdf:
            button = InitialDocumentButton(
                initial_document.get_absolute_url(), None, "Initial Document"
            )
        else:
            button = InitialDocumentButton(
                None, initial_document.pacer_url, "Buy Initial Document"
            )
        buttons[initial_document.docket_entry.docket_id] = button
    return buttons


RECAP: DocketEntrySource = DocketEntrySource(
    entries_queryset=_recap_entries,
    documents_for_entry=_recap_documents_for_entry,
    main_docs_prefetch=_recap_main_docs_prefetch,
    order_by_asc=("recap_sequence_number", "entry_number"),
    order_by_desc=("-recap_sequence_number", "-entry_number"),
    document_is_attachment=_recap_document_is_attachment,
    document_label=_recap_document_label,
    document_detail_url=_recap_document_detail_url,
    document_external_url=_recap_document_external_url,
    document_has_actions=_recap_document_has_actions,
    docket_url=_recap_docket_url,
    metadata_sections=_recap_metadata_sections,
    component="recap",
    empty_message=(
        "There are no entries for this docket in the RECAP Archive. Please "
        "download the latest from PACER while using the RECAP Extension."
    ),
    documents_for_docket_and_number=_recap_documents_for_docket_and_number,
    get_document_for_render=_get_recap_document_for_render,
    initial_document_buttons=_recap_initial_document_buttons,
)


# SCOTUS
def _scotus_entries(docket: Docket) -> QuerySet[SCOTUSDocketEntry]:
    """Return this docket's SCOTUSDocketEntry queryset, with scotus_documents prefetched for the docket page's entry list."""
    return docket.scotus_docket_entries.all().prefetch_related(
        Prefetch(
            "scotus_documents",
            queryset=SCOTUSDocument.objects.defer("plain_text"),
        )
    )


def _scotus_documents_for_entry(
    de: SCOTUSDocketEntry,
) -> QuerySet[SCOTUSDocument]:
    """Return the SCOTUSDocuments attached to this docket entry."""
    return de.scotus_documents.all()


def _scotus_documents_for_docket_and_number(
    docket_id: int, doc_num: str
) -> QuerySet[SCOTUSDocument]:
    """Look up SCOTUSDocuments by docket and document_number, for the document detail page."""
    return SCOTUSDocument.objects.filter(
        docket_entry__docket_id=docket_id, document_number=doc_num
    )


async def _get_scotus_document_for_render(pk: int) -> SCOTUSDocument:
    """Fetch a single SCOTUSDocument for the document detail page, with the docket/court relation it needs already loaded."""
    return await SCOTUSDocument.objects.select_related(
        "docket_entry__docket__court"
    ).aget(pk=pk)


def document_url(
    docket_id: int, slug: str, doc_num: str, att_num: int | None
) -> str:
    """Build a document/attachment page URL."""
    kwargs: dict[str, Any] = {
        "docket_id": docket_id,
        "doc_num": doc_num,
        "slug": slug,
    }
    if att_num:
        kwargs["att_num"] = att_num
        return reverse("view_recap_attachment", kwargs=kwargs)
    return reverse("view_recap_document", kwargs=kwargs)


def _scotus_main_docs_prefetch() -> Prefetch:
    """Prefetch the lowest-attachment_number document per entry into `main_docs`.

    Used for the docket RSS feed's description and enclosure. A SCOTUS entry
    has no designated main document, so its lowest attachment_number stands in.
    """
    return Prefetch(
        "scotus_documents",
        queryset=SCOTUSDocument.objects.defer("plain_text").order_by(
            "attachment_number", "date_created"
        )[:1],
        to_attr="main_docs",
    )


def _scotus_document_is_attachment(document: SCOTUSDocument) -> bool:
    """Return True always: SCOTUSDocument has no "main document" concept, every SCOTUS document is an attachment."""
    return True


def _scotus_document_is_listed(document: SCOTUSDocument) -> bool:
    """Return False for placeholders: their entry is already listed, and they have no file or page of their own to show under it."""
    return not document.is_placeholder


def _scotus_document_label(document: SCOTUSDocument) -> str:
    """Return the label identifying one SCOTUS document within its entry.

    SCOTUSDocument has no "main document" concept: every SCOTUS document is
    an attachment. The scrapers always set attachment_number, but guard
    against a null one so a stray row can't render as "Attachment None".
    """
    if document.attachment_number is None:
        return "Attachment"
    return f"Attachment {document.attachment_number}"


def _scotus_document_detail_url(document: SCOTUSDocument) -> str | None:
    """Return the URL of the CourtListener page for one SCOTUS document, or None if we don't have the file yet."""
    if not document.filepath_local:
        return None
    return document.get_absolute_url() or None


def _scotus_document_external_url(document: SCOTUSDocument) -> str | None:
    """Return the supremecourt.gov URL for one SCOTUS document, or None.

    The URL comes from the court rather than from us, so it is filtered
    through http_url before being handed to a template.
    """
    return http_url(document.url) or None


def _scotus_metadata_items(docket: Docket) -> list[MetadataItem]:
    """Build the SCOTUS-specific items appended to the core docket metadata, so they render inside that block rather than as a section of their own."""
    return build_scotus_metadata(getattr(docket, "scotus_metadata", None))


def _scotus_docket_url(docket: Docket) -> str | None:
    """Return the docket's page on supremecourt.gov, or None when the docket has no docket_number to build it from."""
    return docket.scotus_docket_url or None


def _scotus_initial_document_buttons(
    docket_ids: Iterable[int],
) -> dict[int, InitialDocumentButton]:
    """Return the initial-document button of each SCOTUS docket.

    The initial document is the first attachment of the docket's earliest
    entry that has documents. SCOTUS documents are free, so the button
    links to our copy when we have it and to supremecourt.gov otherwise.
    """
    # distinct() on the docket keeps the first row of each docket in the
    # order_by below: its earliest entry, then its lowest attachment. pk
    # breaks ties, so the same document wins on every search.
    initial_documents = (
        SCOTUSDocument.objects.filter(docket_entry__docket_id__in=docket_ids)
        .select_related("docket_entry__docket")
        .order_by(
            "docket_entry__docket_id",
            "docket_entry__sequence_number",
            "attachment_number",
            "pk",
        )
        .distinct("docket_entry__docket_id")
        .only(
            "pk",
            "document_number",
            "attachment_number",
            "url",
            "filepath_local",
            "docket_entry__docket_id",
            "docket_entry__docket__slug",
        )
    )
    buttons: dict[int, InitialDocumentButton] = {}
    for initial_document in initial_documents:
        url = _scotus_document_detail_url(initial_document)
        external_url = (
            None if url else _scotus_document_external_url(initial_document)
        )
        if not url and not external_url:
            continue
        buttons[initial_document.docket_entry.docket_id] = (
            InitialDocumentButton(url, external_url, "Initial Document")
        )
    return buttons


SCOTUS: DocketEntrySource = DocketEntrySource(
    entries_queryset=_scotus_entries,
    documents_for_entry=_scotus_documents_for_entry,
    main_docs_prefetch=_scotus_main_docs_prefetch,
    order_by_asc=("sequence_number",),
    order_by_desc=("-sequence_number",),
    document_is_attachment=_scotus_document_is_attachment,
    document_is_listed=_scotus_document_is_listed,
    document_label=_scotus_document_label,
    document_detail_url=_scotus_document_detail_url,
    document_external_url=_scotus_document_external_url,
    documents_for_docket_and_number=_scotus_documents_for_docket_and_number,
    get_document_for_render=_get_scotus_document_for_render,
    docket_url=_scotus_docket_url,
    metadata_items=_scotus_metadata_items,
    initial_document_buttons=_scotus_initial_document_buttons,
    has_pay_and_pray=False,
    component="scotus",
    empty_message="There are no entries for this docket yet.",
    admin_url_names=AdminNames(
        entry="admin:search_scotusdocketentry_change",
        document="admin:search_scotusdocument_change",
    ),
    admin_perm_names=AdminNames(
        entry="scotusdocketentry",
        document="scotusdocument",
    ),
    admin_document_label="SCOTUS Document",
    launch_flag="scotus_docket_page",
)


# Shared by the state court sources (Texas and Florida)
def _display_lines_text(
    entry: TexasDocketEntry | FloridaDocketEntry,
) -> SafeString:
    """Return what the docket page shows for one state court entry: its display_lines, one per line.

    Every line comes from the court, so format_html_join escapes it before
    the lines are joined.
    """
    return format_html_join(
        mark_safe("<br>"), "{}", ((line,) for line in entry.display_lines)
    )


def _format_label_from_extension(
    document: TexasDocument | FloridaDocument,
) -> str:
    """Return the stored file's format, like "PDF" or "MP3", or "File" when there's no file.

    State courts can serve more than PDFs (TAMES also serves HTML,
    WordPerfect and MP3 files; ACIS files are almost always PDFs, but
    FloridaDocument also expects TIFFs), and their files are stored as they
    came, so "PDF" would be wrong for those.
    """
    if not document.file_extension:
        return "File"
    return document.file_extension.lstrip(".").upper()


def _download_label_from_extension(
    document: TexasDocument | FloridaDocument,
) -> str:
    """Return the download button's label, named after the stored file's format."""
    return f"Download {_format_label_from_extension(document)}"


def _unnumbered_document_reference(
    document: TexasDocument | FloridaDocument,
) -> str:
    """Return "Document": TAMES and ACIS number neither documents nor attachments, so the page title can't refer to one by number."""
    return "Document"


def _documents_by_uuid[D: (TexasDocument, FloridaDocument)](
    model: type[D], uuid_field: str, docket_id: int, doc_num: str
) -> QuerySet[D]:
    """Return the docket's document whose uuid_field is doc_num, for sources whose document pages are keyed by a UUID from the court.

    The detail page reads attachment_number from the rows, which these
    models don't have, so it's annotated as None: every document is served at
    the main document URL.

    doc_num MUST be a UUID in its canonical form, lowercase with hyphens, as
    get_absolute_url writes it. Anything else returns no documents, so the
    page answers 404: a malformed UUID would make the query raise, and other
    spellings of a valid one would serve the same page at several URLs.

    The UUIDs are only unique per entry, so in the rare case two entries of a
    docket share one, only the newest row is returned, since it has the
    latest entry and file.
    """
    documents = model.objects.annotate(
        attachment_number=Value(None, output_field=IntegerField())
    )
    try:
        document_uuid = uuid.UUID(doc_num)
    except ValueError:
        return documents.none()
    if str(document_uuid) != doc_num:
        return documents.none()
    # The view orders what this returns by pk and shows the first row, so
    # ordering here can't pick the newest one. Narrowing it to a single row
    # does, and keeps it to one query.
    latest_pk = (
        model.objects.filter(
            docket_entry__docket_id=docket_id, **{uuid_field: document_uuid}
        )
        .order_by("-pk")
        .values("pk")[:1]
    )
    return documents.filter(pk=Subquery(latest_pk))


def _case_transfers_section(docket: Docket) -> MetadataSection:
    """Build the "Case Transfers" section of a state court docket: the transfers that arrived at it or left it, loaded with their courts and dockets in one query."""
    # Imported here rather than at module scope because cl.opinion_page.utils
    # imports from this module.
    from cl.opinion_page.utils import build_case_transfer_metadata

    transfers = (
        CaseTransfer.objects.filter(
            Q(origin_docket=docket) | Q(destination_docket=docket)
        )
        .select_related(
            "origin_court",
            "destination_court",
            "origin_docket",
            "destination_docket",
        )
        .only(
            "transfer_type",
            "transfer_date",
            "origin_docket_number",
            "destination_docket_number",
            "origin_court__short_name",
            "destination_court__short_name",
            "origin_docket__slug",
            "destination_docket__slug",
        )
    )
    return {
        "items": build_case_transfer_metadata(docket, transfers),
        "title": "Case Transfers",
    }


# Texas
def _texas_entries(docket: Docket) -> QuerySet[TexasDocketEntry]:
    """Return this docket's TexasDocketEntry queryset, with its documents prefetched for the docket page's entry list."""
    # Going through the docket's reverse manager, like RECAP and SCOTUS do,
    # gives every entry this docket instance, so callers that read
    # entry.docket (like the RSS feed) don't query it once per entry.
    # pyrefly can't see the reverse accessor of an FK without related_name.
    # pyrefly: ignore[missing-attribute]
    return docket.texasdocketentry_set.all().prefetch_related(
        Prefetch(
            "texasdocument_set",
            # In the order of the document page's attachments menu.
            queryset=TexasDocument.objects.defer("plain_text").order_by("pk"),
        )
    )


def _texas_documents_for_entry(
    de: TexasDocketEntry,
) -> QuerySet[TexasDocument]:
    """Return the TexasDocuments attached to this docket entry."""
    return de.texasdocument_set.all()


def _texas_document_display_description(document: TexasDocument) -> str:
    """Return the document's description escaped, since it comes from TAMES and the legacy stack renders it unescaped."""
    return conditional_escape(document.description)


# The fifteen Texas Courts of Appeals: every TAMES court but the two courts
# of last resort.
_TEXAS_COURTS_OF_APPEALS: frozenset[str] = TAMES_COURT_IDS - {
    "tex",
    "texcrimapp",
}


def _texas_metadata_sections(docket: Docket) -> list[MetadataSection]:
    """Build the metadata sections specific to a Texas docket."""
    # Imported here rather than at module scope because cl.opinion_page.utils
    # imports from this module.
    from cl.opinion_page.utils import (
        build_originating_court_metadata,
        build_trial_court_metadata,
    )

    trial_court = (
        TrialCourtData.objects.filter(docket=docket)
        .select_related("court", "judge")
        .only(
            "court_name",
            "docket_number_trial",
            "docket_number_raw_trial",
            "county",
            "judge_str",
            "reporter",
            "date_filed",
            "punishment",
            "court__short_name",
            # Person.name_full and get_absolute_url read these.
            "judge__name_first",
            "judge__name_middle",
            "judge__name_last",
            "judge__name_suffix",
            "judge__slug",
        )
        .first()
    )
    # core_docket_data() reads the originating court information before it
    # builds the source sections, so this doesn't query it again.
    originating_court_items = build_originating_court_metadata(
        docket, docket.originating_court_information
    )
    # On a Supreme Court or Court of Criminal Appeals docket appealed from a
    # court of appeals, the merger keeps that court's case in the
    # originating court information, so its judge is that court's justice,
    # not a trial judge. Appeals that come straight from a trial court, like
    # death penalty cases, keep the Trial Judge label.
    if docket.appeal_from_id in _TEXAS_COURTS_OF_APPEALS:
        for item in originating_court_items:
            if item["label"] == "Trial Judge":
                item["label"] = "Court of Appeals Justice"
    # Originating Court Information replaces the common section, so Texas
    # sets its place: first, as on RECAP dockets, and above Case Transfers,
    # which can grow to any length. The appeal may show in both sections.
    return [
        {
            "items": originating_court_items,
            "title": "Originating Court Information",
        },
        {
            "items": build_trial_court_metadata(trial_court),
            "title": "Trial Court Information",
        },
        _case_transfers_section(docket),
    ]


def _texas_main_docs_prefetch() -> Prefetch:
    """Prefetch each entry's first document into `main_docs`.

    Used for the docket RSS feed's description and enclosure. A Texas entry
    has no designated main document, so its first stored one stands in.
    """
    return Prefetch(
        "texasdocument_set",
        queryset=TexasDocument.objects.defer("plain_text").order_by(
            "date_created", "pk"
        )[:1],
        to_attr="main_docs",
    )


def _texas_documents_for_docket_and_number(
    docket_id: int, doc_num: str
) -> QuerySet[TexasDocument]:
    """Return the docket's document whose media_id is doc_num, which is how Texas document pages are keyed."""
    return _documents_by_uuid(TexasDocument, "media_id", docket_id, doc_num)


async def _get_texas_document_for_render(pk: int) -> TexasDocument:
    """Fetch a single TexasDocument for its detail page, with the docket/court relation already loaded."""
    return await TexasDocument.objects.select_related(
        "docket_entry__docket__court"
    ).aget(pk=pk)


def _texas_document_menu_rows(
    document: TexasDocument,
) -> list[DocumentMenuRow]:
    """Return every document of this document's entry for its page's attachments menu, in the docket page's order.

    TAMES numbers neither documents nor attachments, so attachment_number
    is None and each row carries its own media_id as doc_num.
    """
    return [
        (pk, None, description, str(media_id))
        for pk, description, media_id in TexasDocument.objects.filter(
            docket_entry_id=document.docket_entry_id
        )
        .order_by("pk")
        .values_list("pk", "description", "media_id")
    ]


def _texas_document_is_attachment(document: TexasDocument) -> bool:
    """Return True always: a Texas entry has no "main document", every document is an attachment."""
    return True


def _texas_document_label(document: TexasDocument) -> str:
    """Return the label identifying one Texas document within its entry.

    TAMES numbers neither documents nor attachments, so every document gets
    the same label and its description tells them apart.
    """
    return "Document"


def _texas_document_detail_url(document: TexasDocument) -> str | None:
    """Return the URL of the CourtListener page for one Texas document, or None if we don't have the file yet, as for SCOTUS."""
    if not document.filepath_local:
        return None
    return document.get_absolute_url()


def _texas_document_external_url(document: TexasDocument) -> str | None:
    """Return the TAMES URL for one Texas document, or None.

    The URL comes from the court rather than from us, so it is filtered
    through http_url before being handed to a template.
    """
    return http_url(document.url) or None


def _texas_docket_url(docket: Docket) -> str | None:
    """Return the docket's case page on TAMES, or None when it can't be built."""
    return docket.texas_docket_url or None


def _texas_initial_document_buttons(
    docket_ids: Iterable[int],
) -> dict[int, InitialDocumentButton]:
    """Return the initial-document button of each Texas docket.

    The initial document is the first document of the docket's earliest
    entry that has documents. Like SCOTUS, the button links to our copy's
    page when we have the file and to TAMES otherwise.
    """
    # distinct() on the docket keeps the first row of each docket in the
    # order_by below: its earliest entry, then its first document. pk
    # breaks ties, so the same document wins on every search.
    initial_documents = (
        TexasDocument.objects.filter(docket_entry__docket_id__in=docket_ids)
        .select_related("docket_entry__docket")
        .order_by(
            "docket_entry__docket_id",
            "docket_entry__sequence_number",
            "date_created",
            "pk",
        )
        .distinct("docket_entry__docket_id")
        .only(
            "pk",
            "url",
            "filepath_local",
            "media_id",
            "docket_entry__docket_id",
            "docket_entry__docket__slug",
        )
    )
    buttons: dict[int, InitialDocumentButton] = {}
    for initial_document in initial_documents:
        url = _texas_document_detail_url(initial_document)
        external_url = (
            None if url else _texas_document_external_url(initial_document)
        )
        if not url and not external_url:
            continue
        buttons[initial_document.docket_entry.docket_id] = (
            InitialDocumentButton(url, external_url, "Initial Document")
        )
    return buttons


TEXAS: DocketEntrySource = DocketEntrySource(
    entries_queryset=_texas_entries,
    documents_for_entry=_texas_documents_for_entry,
    main_docs_prefetch=_texas_main_docs_prefetch,
    order_by_asc=("sequence_number",),
    order_by_desc=("-sequence_number",),
    document_is_attachment=_texas_document_is_attachment,
    document_label=_texas_document_label,
    document_detail_url=_texas_document_detail_url,
    document_external_url=_texas_document_external_url,
    documents_for_docket_and_number=_texas_documents_for_docket_and_number,
    get_document_for_render=_get_texas_document_for_render,
    document_menu_rows=_texas_document_menu_rows,
    docket_url=_texas_docket_url,
    initial_document_buttons=_texas_initial_document_buttons,
    has_pay_and_pray=False,
    component="texas",
    empty_message="There are no entries for this docket yet.",
    admin_url_names=AdminNames(
        entry="admin:search_texasdocketentry_change",
        document="admin:search_texasdocument_change",
    ),
    admin_perm_names=AdminNames(
        entry="texasdocketentry",
        document="texasdocument",
    ),
    admin_document_label="Texas Document",
    launch_flag="texas_docket_page",
    has_entry_numbers=False,
    entry_display_text=_display_lines_text,
    document_display_description=_texas_document_display_description,
    document_download_label=_download_label_from_extension,
    document_format_label=_format_label_from_extension,
    document_reference=_unnumbered_document_reference,
    metadata_sections=_texas_metadata_sections,
)


# Florida
def _florida_entries(docket: Docket) -> QuerySet[FloridaDocketEntry]:
    """Return this docket's FloridaDocketEntry queryset, with its documents prefetched for the docket page's entry list."""
    # The documents are listed in the order they were stored, the order the
    # merger got them from ACIS, as in the document page's attachments menu;
    # FloridaDocument's own ordering, by link_uuid, has nothing to do with it.
    # pyrefly can't see a reverse accessor declared in another app's module.
    # pyrefly: ignore[missing-attribute]
    return docket.florida_docket_entries.all().prefetch_related(
        Prefetch(
            "documents",
            queryset=FloridaDocument.objects.defer("plain_text").order_by(
                "date_created", "pk"
            ),
        )
    )


def _florida_documents_for_entry(
    de: FloridaDocketEntry,
) -> QuerySet[FloridaDocument]:
    """Return the FloridaDocuments attached to this docket entry."""
    return de.documents.all()


def _florida_main_docs_prefetch() -> Prefetch:
    """Prefetch each entry's first document into `main_docs`.

    Used for the docket RSS feed's description and enclosure. A Florida
    entry has no designated main document, so its first stored one stands
    in, not counting placeholders, which have no file to enclose.
    """
    return Prefetch(
        "documents",
        queryset=FloridaDocument.objects.exclude(url="")
        .defer("plain_text")
        .order_by("date_created", "pk")[:1],
        to_attr="main_docs",
    )


def _florida_filter_date_filed(
    entries: QuerySet, filed_after: date | None, filed_before: date | None
) -> QuerySet:
    """Keep the entries filed within the given days in Florida, both included.

    date_filed is the UTC timestamp ACIS gives, so each day is turned into
    the moments it starts and ends in Florida. Comparing the timestamp with
    a bare date would use the server's timezone instead and move entries
    filed near midnight to the wrong day.
    """
    if filed_after:
        start = datetime.combine(filed_after, time.min, FLORIDA_TIMEZONE)
        entries = entries.filter(date_filed__gte=start)
    # date.max has no next day to end on, and nothing is filed after it,
    # so it needs no upper bound.
    if filed_before and filed_before < date.max:
        end = datetime.combine(
            filed_before + timedelta(days=1), time.min, FLORIDA_TIMEZONE
        )
        entries = entries.filter(date_filed__lt=end)
    return entries


def _florida_documents_for_docket_and_number(
    docket_id: int, doc_num: str
) -> QuerySet[FloridaDocument]:
    """Return the docket's document whose link_uuid is doc_num, which is how Florida document pages are keyed.

    The detail page also reads description from the rows, which
    FloridaDocument only has as a property, so it's annotated with the
    document's name. Callers MUST read the rows with values_list, as the page
    does: Django can't set an annotation over a property, so building
    instances fails.
    """
    return _documents_by_uuid(
        FloridaDocument, "link_uuid", docket_id, doc_num
    ).annotate(description=F("document_name"))


async def _get_florida_document_for_render(pk: int) -> FloridaDocument:
    """Fetch a single FloridaDocument for its detail page, with the docket/court relation already loaded."""
    return await FloridaDocument.objects.select_related(
        "docket_entry__docket__court"
    ).aget(pk=pk)


def _florida_document_menu_rows(
    document: FloridaDocument,
) -> list[DocumentMenuRow]:
    """Return every document of this document's entry for its page's attachments menu, in the docket page's order.

    ACIS numbers neither documents nor attachments, so attachment_number is
    None and each row carries its own link_uuid as doc_num. A document
    without a name goes by its entry's, as FloridaDocument.description does.
    Placeholders are left out, since they have no page to link to.
    """
    entry_name = document.docket_entry.entry_name
    return [
        (pk, None, name or entry_name, str(link_uuid))
        for pk, name, link_uuid in FloridaDocument.objects.filter(
            docket_entry_id=document.docket_entry_id
        )
        .exclude(url="")
        .order_by("date_created", "pk")
        .values_list("pk", "document_name", "link_uuid")
    ]


def _florida_document_is_attachment(document: FloridaDocument) -> bool:
    """Return True always: a Florida entry has no "main document", every document is an attachment."""
    return True


def _florida_document_is_listed(document: FloridaDocument) -> bool:
    """Return False for placeholders, as for SCOTUS: their entry is already listed, and they have no file or page of their own to show under it."""
    return not document.is_placeholder


def _florida_document_label(document: FloridaDocument) -> str:
    """Return the label identifying one Florida document within its entry.

    ACIS numbers neither documents nor attachments, so every document gets
    the same label and its name tells them apart.
    """
    return "Document"


def _florida_document_detail_url(document: FloridaDocument) -> str | None:
    """Return the URL of the CourtListener page for one Florida document, or None if we don't have the file yet, as for SCOTUS and Texas."""
    if not document.filepath_local:
        return None
    return document.get_absolute_url() or None


def _florida_document_external_url(document: FloridaDocument) -> str | None:
    """Return None: ACIS only serves a document to a request that carries a solved proof-of-work token, so its URL can't be linked. Readers get our stored copy instead."""
    return None


def _florida_document_display_description(document: FloridaDocument) -> str:
    """Return the document's name escaped, since ACIS gives documents a name rather than a description, and the legacy stack renders it unescaped."""
    return conditional_escape(document.document_name)


def _florida_docket_url(docket: Docket) -> str | None:
    """Return the docket's case page on ACIS, or None when it can't be built."""
    return docket.florida_docket_url or None


def _florida_metadata_sections(docket: Docket) -> list[MetadataSection]:
    """Build the metadata sections specific to a Florida docket."""
    # Imported here rather than at module scope because cl.opinion_page.utils
    # imports from this module.
    from cl.opinion_page.utils import build_originating_court_metadata

    # Source sections render before the common ones, so Florida returns the
    # Originating Court Information itself, which replaces the common
    # section, to keep it first and above Case Transfers, as on Texas
    # dockets. core_docket_data() reads the originating court information
    # before it builds the source sections, so this doesn't query it again.
    return [
        {
            "items": build_originating_court_metadata(
                docket, docket.originating_court_information
            ),
            "title": "Originating Court Information",
        },
        _case_transfers_section(docket),
    ]


def _florida_initial_document_buttons(
    docket_ids: Iterable[int],
) -> dict[int, InitialDocumentButton]:
    """Return the initial-document button of each Florida docket.

    The initial document is the first document of the docket's earliest
    entry that has documents, not counting placeholders. The button links to
    our copy's page. ACIS documents can't be linked, so dockets whose initial
    document isn't stored get none.
    """
    # distinct() on the docket keeps the first row of each docket in the
    # order_by below: its earliest entry, then its first document. pk
    # breaks ties, so the same document wins on every search.
    initial_documents = (
        FloridaDocument.objects.filter(docket_entry__docket_id__in=docket_ids)
        .exclude(url="")
        .select_related("docket_entry__docket")
        .order_by(
            "docket_entry__docket_id",
            "docket_entry__date_filed",
            "docket_entry__pk",
            "date_created",
            "pk",
        )
        .distinct("docket_entry__docket_id")
        .only(
            "pk",
            "filepath_local",
            "link_uuid",
            "docket_entry__docket_id",
            "docket_entry__docket__slug",
        )
    )
    buttons: dict[int, InitialDocumentButton] = {}
    for initial_document in initial_documents:
        if url := _florida_document_detail_url(initial_document):
            buttons[initial_document.docket_entry.docket_id] = (
                InitialDocumentButton(url, None, "Initial Document")
            )
    return buttons


FLORIDA: DocketEntrySource = DocketEntrySource(
    entries_queryset=_florida_entries,
    documents_for_entry=_florida_documents_for_entry,
    main_docs_prefetch=_florida_main_docs_prefetch,
    # ACIS doesn't number its entries, so they are sorted by when they were
    # filed, and pk keeps entries filed at the same moment in a stable order.
    order_by_asc=("date_filed", "pk"),
    order_by_desc=("-date_filed", "-pk"),
    document_is_attachment=_florida_document_is_attachment,
    document_is_listed=_florida_document_is_listed,
    document_label=_florida_document_label,
    document_detail_url=_florida_document_detail_url,
    document_external_url=_florida_document_external_url,
    documents_for_docket_and_number=_florida_documents_for_docket_and_number,
    get_document_for_render=_get_florida_document_for_render,
    document_menu_rows=_florida_document_menu_rows,
    docket_url=_florida_docket_url,
    initial_document_buttons=_florida_initial_document_buttons,
    has_pay_and_pray=False,
    component="florida",
    empty_message="There are no entries for this docket yet.",
    admin_url_names=AdminNames(
        entry="admin:search_floridadocketentry_change",
        document="admin:search_floridadocument_change",
    ),
    admin_perm_names=AdminNames(
        entry="floridadocketentry",
        document="floridadocument",
    ),
    admin_document_label="Florida Document",
    launch_flag="florida_docket_page",
    has_entry_numbers=False,
    entry_display_text=_display_lines_text,
    document_display_description=_florida_document_display_description,
    document_download_label=_download_label_from_extension,
    document_format_label=_format_label_from_extension,
    document_reference=_unnumbered_document_reference,
    metadata_sections=_florida_metadata_sections,
    filter_date_filed=_florida_filter_date_filed,
)

# Courts whose dockets use a source other than RECAP. source_for_court_id
# falls back to RECAP for any court not listed here.
BY_COURT_ID: dict[str, DocketEntrySource] = {
    **{court_id: SCOTUS for court_id in SCOTUS_COURT_IDS},
    **{court_id: TEXAS for court_id in TAMES_COURT_IDS},
    **{court_id: FLORIDA for court_id in ACIS_COURT_IDS},
}


def source_for_court_id(court_id: str) -> DocketEntrySource:
    """Return the DocketEntrySource of a court's dockets, RECAP by default."""
    return BY_COURT_ID.get(court_id, RECAP)
