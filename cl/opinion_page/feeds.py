"""Atom feeds of docket updates."""

from datetime import date, datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from django.contrib.syndication.views import Feed
from django.http import Http404, HttpRequest
from django.utils.feedgenerator import Atom1Feed
from django.utils.safestring import SafeText, mark_safe
lazy from django.db.models import QuerySet

from cl.lib.date_time import midnight_pt
from cl.lib.mime_types import lookup_mime_type
from cl.opinion_page.utils import make_docket_title
from cl.recap.constants import COURT_TIMEZONES
from cl.search.models import Docket
lazy from cl.opinion_page.docket_entry_sources import SourceDocketEntry


def _entry_number_of(item: SourceDocketEntry) -> int | None:
    """Return the entry's number, or None when it has none.

    Some sources, like Texas, have no entry numbers at all. Callers that
    treat unnumbered entries as minute entries MUST check the source's
    has_entry_numbers first.
    """
    return getattr(item, "entry_number", None)


def _filing_day(item: SourceDocketEntry) -> date | None:
    """Return the day the entry was filed, or None when it's undated.

    Some sources, like Florida, store a UTC timestamp in date_filed rather
    than a date. Its day is taken in the court's timezone, as the docket
    page shows it, since the UTC day can be the next one.
    """
    filed = item.date_filed
    if not isinstance(filed, datetime):
        return filed
    court_timezone = ZoneInfo(
        COURT_TIMEZONES.get(item.docket.court_id, "US/Eastern")
    )
    return filed.astimezone(court_timezone).date()


class DocketFeed(Feed):
    """This feed returns the results of a search feed.

    It lacks a second argument in the method b/c it gets its search query from
    a GET request.
    """

    feed_type = Atom1Feed
    link = "https://www.courtlistener.com/"
    author_name = "Free Law Project"
    author_email = "feeds@courtlistener.com"
    feed_copyright = "Created for the public domain by Free Law Project"

    def title(self, obj: Docket) -> str:
        """Title the feed as updates for the docket."""
        return f"Docket updates for {make_docket_title(obj)}"

    def get_object(self, request: HttpRequest, docket_id: int) -> Docket:
        """Return the docket this feed covers, or raise Http404."""
        try:
            return Docket.objects.only(
                "case_name",
                "case_name_short",
                "case_name_full",
                "docket_number",
                # For items()'s get_entry_source()
                "court_id",
                # For item_link()'s get_absolute_url()
                "slug",
            ).get(pk=docket_id)
        except Docket.DoesNotExist:
            raise Http404("Unable to find docket")

    def items(self, obj: Docket) -> QuerySet[SourceDocketEntry]:
        """Return the docket's 30 most recent dated entries for the feed."""
        source = obj.get_entry_source()
        return (
            source.entries_queryset(obj)
            # entries_queryset() prefetches every document for the docket
            # page; the feed only reads main_docs, so drop that and attach
            # just the one-doc-per-entry prefetch.
            .prefetch_related(None)
            .exclude(date_filed__isnull=True)
            .prefetch_related(source.main_docs_prefetch())
            .order_by(*source.order_by_desc)[:30]
        )

    def item_title(self, item: SourceDocketEntry) -> SafeText:
        """Title an entry by its number, or by its filing date when it has none.

        RECAP calls its unnumbered entries minute entries. Sources without
        entry numbers, like Texas, have no such thing, so theirs are titled
        plainly "Entry from <date>".
        """
        docket_title = make_docket_title(item.docket)
        entry_number = _entry_number_of(item)
        if entry_number:
            preface = f"Entry #{entry_number}"
        elif item.docket.get_entry_source().has_entry_numbers:
            preface = f"Minute entry from {_filing_day(item)}"
        else:
            preface = f"Entry from {_filing_day(item)}"
        return mark_safe(f"{preface} in {docket_title}")

    def item_description(self, item: SourceDocketEntry) -> str:
        """Return the entry's text as the docket page shows it, falling back to its main document's description."""
        # Sources like Texas keep an entry's text outside its description
        # field, and documents like Florida's have a name instead of a
        # description, so ask the source, as the docket page does.
        source = item.docket.get_entry_source()
        text = source.entry_display_text(item)
        try:
            # main_docs comes from the source's main_docs_prefetch()
            # to_attr, which pyrefly can't see.
            # pyrefly: ignore[missing-attribute]
            main_doc = item.main_docs[0]
        except IndexError:
            # No doc associated with entry
            return text
        return text or source.document_display_description(main_doc)

    def item_link(self, item: SourceDocketEntry) -> str:
        """Link to the entry on the docket page."""
        if entry_number := _entry_number_of(item):
            anchor = f"entry-{entry_number}"
        else:
            anchor = f"minute-entry-{item.pk}"
        return f"{item.docket.get_absolute_url()}?order_by=desc#{anchor}"

    def item_pubdate(self, item: SourceDocketEntry) -> datetime:
        """Use the entry's filing time when the source stores one, like Florida, and midnight Pacific time on its filing date otherwise."""
        if isinstance(item.date_filed, datetime):
            return item.date_filed
        return midnight_pt(item.date_filed)

    def item_enclosure_url(self, item: SourceDocketEntry) -> str | None:
        """Link to the entry's main document.

        Returns:
            The stored file's URL, or the source's external URL if there is
            no stored file. None for minute entries (unnumbered entries of a
            source that numbers its entries) and entries without documents.
            Sources without entry numbers, like Texas, get an enclosure for
            every entry with a document.
        """
        source = item.docket.get_entry_source()
        if not _entry_number_of(item) and source.has_entry_numbers:
            return None

        # If we don't have a representative document, abort.
        try:
            # pyrefly: ignore[missing-attribute]
            main_doc = item.main_docs[0]
        except IndexError:
            # No docs with entry
            return None

        # Serve the file if we have it
        path = main_doc.filepath_local
        if path:
            return f"https://storage.courtlistener.com/{path}"

        # If we don't have the file, serve a link to the source's own
        # external URL.
        return source.document_external_url(main_doc)

    def item_enclosure_mime_type(self, item: SourceDocketEntry) -> str:
        """Return the MIME type of the enclosure, read from its URL's file extension.

        Not every source stores PDFs: Texas also keeps HTML, WordPerfect and
        MP3 files. Extensions lookup_mime_type() doesn't know, and external
        URLs without one (like PACER's), get application/octet-stream.
        """
        url = self.item_enclosure_url(item) or ""
        return lookup_mime_type(urlparse(url).path)

    # See: https://validator.w3.org/feed/docs/error/UseZeroForUnknown.html
    item_enclosure_length = 0
