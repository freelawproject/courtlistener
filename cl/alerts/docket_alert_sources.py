"""Per-docket-type sources of the entries and templates for docket alerts."""

from dataclasses import dataclass
lazy from collections.abc import Callable
lazy from datetime import datetime

from django.db.models import Prefetch, QuerySet
lazy from rest_framework.serializers import ModelSerializer

from cl.corpus_importer.api_serializers import (
    DocketEntrySerializer,
    FloridaDocketEntrySerializer,
    SCOTUSDocketEntrySerializer,
)
from cl.search.constants import ACIS_COURT_IDS, TAMES_COURT_IDS
from cl.search.models import (
    Docket,
    DocketEntry,
    FloridaDocketEntry,
    FloridaDocument,
    RECAPDocument,
    SCOTUSDocketEntry,
    SCOTUSDocument,
    TexasDocketEntry,
    TexasDocument,
)


@dataclass(frozen=True)
class DocketAlertSource:
    """Describes how one "flavor" of docket resolves the entries a docket alert should notify about, which templates render its email, and which serializer builds its webhook payload. RECAP/PACER is the default; SCOTUS, Texas and Florida override it.

    ``entries_by_pk`` resolves a precise list of entry pks into a queryset --
    used for RECAP's recap.email re-notify case, where the caller already
    knows exactly which (already-seen) entry it's re-announcing.

    ``entries_since`` resolves entries created at or after a timestamp --
    the normal way a docket alert finds "what's new" for any source.

    ``email_txt_template``/``email_html_template`` name the templates
    make_alert_messages renders for this source.

    ``webhook_serializer`` serializes each entry from ``entries_by_pk`` for
    send_docket_alert_webhook_events.

    ``api_view_name`` names the REST API list view of this source's
    entries. v3+ webhooks send its path as the payload's ``source``.

    Sources without docket alert webhooks yet, like Texas, leave both None.
    """

    entries_by_pk: Callable[[list[int]], QuerySet]
    entries_since: Callable[[Docket, datetime], QuerySet]
    email_txt_template: str
    email_html_template: str
    webhook_serializer: type[ModelSerializer] | None = None
    api_view_name: str | None = None


def _with_email_relations(
    qs: QuerySet, documents_attr: str, documents: QuerySet
) -> QuerySet:
    """Preload what a docket alert email renders -- each entry's docket (with its court, which DocketEntry.datetime_filed reads for the timezone) and documents, minus their potentially huge plain_text -- in a fixed number of queries, however many entries there are. Re-rendering the evaluated entries, as make_alert_messages does per recipient, adds no queries.

    Docket alert webhooks serialize the same entries (see
    DocketAlertSource.webhook_serializer), so their payloads rely on this
    preloading too.

    Args:
        qs: The entries queryset.
        documents_attr: The entry model's reverse accessor to its
            documents, e.g. "recap_documents".
        documents: The documents to load under each entry, e.g. all of
            them, or all but the ones the email shouldn't list.
    """
    return qs.select_related("docket__court").prefetch_related(
        Prefetch(documents_attr, queryset=documents.defer("plain_text"))
    )


# RECAP


def _recap_entries_by_pk(des_pks: list[int]) -> QuerySet:
    """Return the DocketEntry rows matching the given pks."""
    return _with_email_relations(
        DocketEntry.objects.filter(pk__in=des_pks).order_by(
            "recap_sequence_number", "entry_number"
        ),
        "recap_documents",
        RECAPDocument.objects.all(),
    )


def _recap_entries_since(docket: Docket, since: datetime) -> QuerySet:
    """Return the docket's entries created at or after `since`."""
    return _with_email_relations(
        DocketEntry.objects.filter(
            date_created__gte=since, docket=docket
        ).order_by("recap_sequence_number", "entry_number"),
        "recap_documents",
        RECAPDocument.objects.all(),
    )


RECAP_ALERT_SOURCE = DocketAlertSource(
    entries_by_pk=_recap_entries_by_pk,
    entries_since=_recap_entries_since,
    email_txt_template="docket_alert_email.txt",
    email_html_template="docket_alert_email.html",
    webhook_serializer=DocketEntrySerializer,
    api_view_name="docketentry-list",
)


# SCOTUS


def _scotus_email_documents() -> QuerySet[SCOTUSDocument]:
    """Return the SCOTUS documents an alert email lists under their entry: all but placeholders, so entries without attachments render as procedural entries with no documents."""
    return SCOTUSDocument.objects.exclude(url="")


def _scotus_entries_by_pk(des_pks: list[int]) -> QuerySet:
    """Return the SCOTUSDocketEntry rows matching the given pks."""
    return _with_email_relations(
        SCOTUSDocketEntry.objects.filter(pk__in=des_pks).order_by(
            "sequence_number"
        ),
        "scotus_documents",
        _scotus_email_documents(),
    )


def _scotus_entries_since(docket: Docket, since: datetime) -> QuerySet:
    """Return the docket's SCOTUSDocketEntry rows created at or after `since`."""
    return _with_email_relations(
        SCOTUSDocketEntry.objects.filter(
            date_created__gte=since, docket=docket
        ).order_by("sequence_number"),
        "scotus_documents",
        _scotus_email_documents(),
    )


SCOTUS_ALERT_SOURCE = DocketAlertSource(
    entries_by_pk=_scotus_entries_by_pk,
    entries_since=_scotus_entries_since,
    email_txt_template="docket_alert_email_scotus.txt",
    email_html_template="docket_alert_email_scotus.html",
    webhook_serializer=SCOTUSDocketEntrySerializer,
    api_view_name="scotusdocketentry-list",
)


# Texas


def _texas_entries_by_pk(des_pks: list[int]) -> QuerySet:
    """Return the TexasDocketEntry rows matching the given pks."""
    return _with_email_relations(
        TexasDocketEntry.objects.filter(pk__in=des_pks).order_by(
            "sequence_number"
        ),
        "texasdocument_set",
        TexasDocument.objects.all(),
    )


def _texas_entries_since(docket: Docket, since: datetime) -> QuerySet:
    """Return the docket's TexasDocketEntry rows created at or after `since`."""
    return _with_email_relations(
        TexasDocketEntry.objects.filter(
            date_created__gte=since, docket=docket
        ).order_by("sequence_number"),
        "texasdocument_set",
        TexasDocument.objects.all(),
    )


TEXAS_ALERT_SOURCE = DocketAlertSource(
    entries_by_pk=_texas_entries_by_pk,
    entries_since=_texas_entries_since,
    email_txt_template="docket_alert_email_texas.txt",
    email_html_template="docket_alert_email_texas.html",
)


# Florida


def _florida_email_documents() -> QuerySet[FloridaDocument]:
    """Return the Florida documents an alert lists under their entry, in the order they were stored and without placeholders, like the docket page does."""
    return FloridaDocument.objects.exclude(url="").order_by(
        "date_created", "pk"
    )


def _florida_entries_by_pk(des_pks: list[int]) -> QuerySet:
    """Return the FloridaDocketEntry rows matching the given pks."""
    return _with_email_relations(
        # ACIS entries have no sequence number, so pk breaks ties between
        # entries filed at the same time.
        FloridaDocketEntry.objects.filter(pk__in=des_pks).order_by(
            "date_filed", "pk"
        ),
        "documents",
        _florida_email_documents(),
    )


def _florida_entries_since(docket: Docket, since: datetime) -> QuerySet:
    """Return the docket's FloridaDocketEntry rows created at or after `since`."""
    return _with_email_relations(
        FloridaDocketEntry.objects.filter(
            date_created__gte=since, docket=docket
        ).order_by("date_filed", "pk"),
        "documents",
        _florida_email_documents(),
    )


FLORIDA_ALERT_SOURCE = DocketAlertSource(
    entries_by_pk=_florida_entries_by_pk,
    entries_since=_florida_entries_since,
    email_txt_template="docket_alert_email_florida.txt",
    email_html_template="docket_alert_email_florida.html",
    webhook_serializer=FloridaDocketEntrySerializer,
    api_view_name="floridadocketentry-list",
)


_ALERT_SOURCES_BY_COURT_ID: dict[str, DocketAlertSource] = {
    "scotus": SCOTUS_ALERT_SOURCE,
    **{court_id: TEXAS_ALERT_SOURCE for court_id in TAMES_COURT_IDS},
    **{court_id: FLORIDA_ALERT_SOURCE for court_id in ACIS_COURT_IDS},
}
