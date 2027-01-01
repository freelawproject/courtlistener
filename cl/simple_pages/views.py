"""Views for simple pages such as about, help, contact, and component demos."""

import logging
import re
from datetime import date
from http import HTTPStatus
from typing import Any

from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
)
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe

from cl.favorites.forms_v2 import NoteForm as NoteFormV2
from cl.favorites.models import Note
from cl.lib.utils import resolve_active_tab
from cl.opinion_page import docket_entry_sources
from cl.opinion_page.docket_entry_sources import attach_display_fields
from cl.opinion_page.forms_v2 import DocketEntryFilterForm
from cl.search.models import Court, RECAPDocument
from cl.simple_pages.forms import ContactForm
from cl.simple_pages.tasks import create_zoho_desk_ticket
lazy from cl.favorites.utils import TagDocketFact
lazy from cl.lib.types import TabItem

logger = logging.getLogger(__name__)


async def about(request: HttpRequest) -> HttpResponse:
    """Loads the about page."""
    return TemplateResponse(request, "about.html", {"private": False})


async def help_home(request: HttpRequest) -> HttpResponse:
    """Render the help home page."""
    return TemplateResponse(request, "help/index.html", {"private": False})


async def broken_email_help(request: HttpRequest) -> HttpResponse:
    """Render the help page for broken email."""
    return TemplateResponse(
        request,
        "help/broken_email_help.html",
        {"private": True},
    )


async def contact(
    request: HttpRequest,
    template_path: str = "contact_form.html",
    template_data: dict[str, ContactForm | str | bool] | None = None,
    initial: dict[str, str] | None = None,
) -> HttpResponse:
    """This is a fairly run-of-the-mill contact form, except that it can be overridden in various ways so that its logic can be called from other functions.

    We also use a field called phone_number in place of the subject field to
    defeat spam.
    """
    if template_data is None:
        template_data = {}
    if initial is None:
        initial = {}

    auser = await request.auser()  # type: ignore[attr-defined]
    if isinstance(auser, User):
        # Logged-in user
        is_authenticated = True
        user = auser
        account_email = user.email
    else:
        is_authenticated = False
        user = None
        account_email = ""

    if request.method == "POST":
        form = ContactForm(
            request.POST,
            is_authenticated=is_authenticated,
            account_email=account_email,
        )
        if form.is_valid():
            cd = form.cleaned_data
            # Uses phone_number as Subject field to defeat spam. If this field
            # begins with three digits, assume it's spam; fake success.
            if re.match(r"\d{3}", cd["phone_number"]):
                logger.info("Detected spam message. Not sending email.")
                return HttpResponseRedirect(reverse("contact_thanks"))

            logged_in_info: dict[str, Any] | None = None
            if user:
                profile = await sync_to_async(lambda: user.profile)()  # type: ignore[attr-defined]
                logged_in_info = {
                    "username": user.username,
                    "email": account_email,
                    "email_confirmed": profile.email_confirmed,
                }

            await sync_to_async(create_zoho_desk_ticket.delay)(
                subject=cd["phone_number"],
                name=cd["name"],
                email=account_email if is_authenticated else cd["email"],
                description=form.render_email_body(
                    user_agent=request.headers.get("user-agent", "Unknown"),
                    logged_in_info=logged_in_info,
                ),
                request_type=form.get_zoho_request_type(),
                assignee_id=form.get_zoho_assignee_id(),
            )
            return HttpResponseRedirect(reverse("contact_thanks"))
    else:
        # the form is loading for the first time
        issue_type = request.GET.get("issue_type")
        if issue_type and issue_type.lower() in ContactForm.VALID_ISSUE_TYPES:
            initial["issue_type"] = issue_type.lower()
        if user:
            initial["name"] = user.get_full_name()
        form = ContactForm(
            initial=initial,
            is_authenticated=is_authenticated,
            account_email=account_email,
        )

    template_data.update({"form": form, "private": False})
    return TemplateResponse(request, template_path, template_data)


async def contact_thanks(request: HttpRequest) -> HttpResponse:
    """Render the page thanking the user for contacting us."""
    return TemplateResponse(request, "contact_thanks.html", {"private": True})


async def validate_for_wot(request: HttpRequest) -> HttpResponse:
    """Respond with the Web of Trust site verification token."""
    return HttpResponse("bcb982d1e23b7091d5cf4e46826c8fc0")


async def components(request: HttpRequest) -> HttpResponse:
    """Render a demo page of UI components with mock data."""
    if (
        request.headers.get("HX-Request")
        and request.GET.get("toast") == "server"
    ):
        # The library's server-rendered toast demo: a toast rendered with
        # request-time content, swapped out of band into the page's
        # placeholder and opened by HX-Trigger-After-Settle, once Alpine has
        # bound the swapped markup.
        return TemplateResponse(
            request,
            "includes/components/toast_demo.html",
            {"rendered_at": timezone.localtime().strftime("%H:%M:%S")},
            headers={"HX-Trigger-After-Settle": "toast-demo-server-ready"},
        )

    if request.GET.get("combobox") == "search":
        # The library's remote combobox demo: pages of twenty made-up dockets
        # whose name starts with `q`. Searching for "error" fails on purpose.
        query = request.GET.get("q", "").lower()
        if query == "error":
            return JsonResponse(
                {"detail": "This search fails on purpose."},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        page = request.GET.get("page", "")
        end = (int(page) if page.isdecimal() and int(page) else 1) * 20
        matches = [
            {"value": number, "label": name}
            for number in range(1, 96)
            if (name := f"docket-{number:03d}").startswith(query)
        ]
        return JsonResponse(
            {
                "results": matches[end - 20 : end],
                "has_more": len(matches) > end,
            }
        )

    # Mock data for docket entry rows demo
    class MockRECAPDoc:
        PACER_DOCUMENT = RECAPDocument.PACER_DOCUMENT
        ATTACHMENT = RECAPDocument.ATTACHMENT

        def __init__(
            self,
            *,
            document_type: int = RECAPDocument.PACER_DOCUMENT,
            document_number: str = "1",
            attachment_number: int | None = None,
            description: str = "",
            filepath_local: str = "",
            filepath_ia: str = "",
            is_available: bool = False,
            is_sealed: bool | None = None,
            is_free_on_pacer: bool | None = None,
            page_count: int | None = None,
            pacer_doc_id: str = "",
            prayer_count: int = 0,
            prayer_exists: bool = False,
            pk: int = 0,
        ):
            self.document_type = document_type
            self.document_number = document_number
            self.attachment_number = attachment_number
            self.description = description
            self.filepath_local = filepath_local
            self.filepath_ia = filepath_ia
            self.is_available = is_available
            self.is_sealed = is_sealed
            self.is_free_on_pacer = is_free_on_pacer
            self.page_count = page_count
            self.pacer_doc_id = pacer_doc_id
            self.prayer_count = prayer_count
            self.prayer_exists = prayer_exists
            self.id = pk
            self.pk = pk
            self.date_upload = None
            # Filled in from the source config when the document is attached
            # to its entry, exactly as view_docket does it.
            self.label: str = ""
            self.detail_url: str | None = None
            self.external_url: str | None = None
            self.has_actions: bool = True

        @property
        def pacer_url(self) -> str:
            if self.pacer_doc_id:
                return (
                    f"https://ecf.canb.uscourts.gov/doc1/{self.pacer_doc_id}"
                )
            return ""

        def get_absolute_url(self) -> str:
            return f"/docket/{self.pk}/document/"

    class MockDocketEntry:
        def __init__(
            self,
            *,
            entry_number: int | None,
            date_filed: date,
            description: str,
            documents: list[MockRECAPDoc],
            pk: int = 0,
        ):
            self.entry_number = entry_number
            self.date_filed = date_filed
            self.datetime_filed = None
            self.description = description
            # view_docket attaches documents plus their resolved display
            # fields; the demo goes through the same source config so the
            # library shows what the real page shows.
            self.display_text = docket_entry_sources.RECAP.entry_display_text(
                self
            )
            self.documents = documents
            for document in documents:
                attach_display_fields(docket_entry_sources.RECAP, document)
            self.pk = pk

    demo_entries = [
        MockDocketEntry(
            entry_number=1,
            date_filed=date(2024, 4, 21),
            description=(
                "COMPLAINT against All Defendants United States of America"
                " (Filing fee $400 receipt number 0090-4495374)"
            ),
            pk=100,
            documents=[
                MockRECAPDoc(
                    document_type=RECAPDocument.PACER_DOCUMENT,
                    document_number="1",
                    description="Complaint",
                    filepath_local="/mock/complaint.pdf",
                    filepath_ia="https://archive.org/download/mock/complaint.pdf",
                    is_available=True,
                    pacer_doc_id="09876",
                    page_count=10,
                    pk=1001,
                ),
                MockRECAPDoc(
                    document_type=RECAPDocument.ATTACHMENT,
                    document_number="1",
                    attachment_number=1,
                    description="Civil Cover Sheet",
                    filepath_local="/mock/cover_sheet.pdf",
                    is_available=True,
                    pk=1002,
                ),
                MockRECAPDoc(
                    document_type=RECAPDocument.ATTACHMENT,
                    document_number="1",
                    attachment_number=2,
                    description="Summons to United States Attorney General",
                    pacer_doc_id="09877",
                    page_count=4,
                    pk=1003,
                ),
            ],
        ),
        MockDocketEntry(
            entry_number=None,
            date_filed=date(2024, 4, 21),
            description="Case Assigned to Judge Ellen S. Huvelle. (jd)",
            pk=101,
            documents=[],
        ),
    ]

    # Mock page object for component library demos. Mirrors the parts of
    # django.core.paginator.Page/Paginator that <c-pagination> reads;
    # `per_page` only feeds the start/end index math below.
    class MockPaginator:
        num_pages = 10
        per_page = 100
        count = 973

    class MockPageObj:
        number = 3
        has_previous = True
        has_next = True
        has_other_pages = True
        paginator = MockPaginator()

        def previous_page_number(self) -> int:
            return self.number - 1

        def next_page_number(self) -> int:
            return self.number + 1

        def start_index(self) -> int:
            return (self.number - 1) * self.paginator.per_page + 1

        def end_index(self) -> int:
            return self.number * self.paginator.per_page

    class MockCourt:
        FEDERAL_APPELLATE = Court.FEDERAL_APPELLATE
        jurisdiction = Court.FEDERAL_DISTRICT

    class MockDocket:
        pk = 12345
        court = MockCourt()

        def __getattr__(self, name: str) -> str:
            # Docket exposes one pacer_*_url property per PACER report. The
            # library only needs them to be non-empty for the menu to render,
            # so they all resolve to one placeholder rather than being listed
            # out one by one.
            if name.startswith("pacer_") and name.endswith("_url"):
                return "https://ecf.dcd.uscourts.gov/cgi-bin/DktRpt.pl"
            raise AttributeError(name)

    class MockSourceDocket:
        """A docket from one source, holding only the fields its demo reads."""

        def __init__(
            self, source: docket_entry_sources.DocketEntrySource, **fields: Any
        ) -> None:
            """Sets the docket's source and each given field as an attribute."""
            self.source = source
            self.__dict__.update(fields)

        def get_entry_source(self) -> docket_entry_sources.DocketEntrySource:
            """Returns the source this docket was created with."""
            return self.source

    demo_source_dockets = [
        MockSourceDocket(
            docket_entry_sources.RECAP,
            pacer_docket_url="https://ecf.dcd.uscourts.gov/cgi-bin/DktRpt.pl",
        ),
        MockSourceDocket(
            docket_entry_sources.SCOTUS,
            scotus_docket_url="https://www.supremecourt.gov/search.aspx?filename=/docket/docketfiles/html/public/24-719.html",
        ),
        MockSourceDocket(
            docket_entry_sources.TEXAS,
            texas_docket_url="https://search.txcourts.gov/Case.aspx?cn=24-0001&coa=cossup",
        ),
    ]

    pacer_url = "https://ecf.nysd.uscourts.gov/cgi-bin/DktRpt.pl"
    scotus_url = "https://www.supremecourt.gov/search.aspx?filename=/docket/docketfiles/html/public/24-719.html"

    def demo_fact(
        label: str = "",
        value: str = "",
        suffix: str = "",
        url: str | None = None,
        term: str = "",
    ) -> TagDocketFact:
        """Returns one fact of a demo tag docket row."""
        return {
            "term": term,
            "label": label,
            "value": value,
            "suffix": suffix,
            "url": url,
            "nofollow": False,
        }

    demo_tag_docket_rows: list[dict[str, Any]] = [
        {
            "docket": MockSourceDocket(
                docket_entry_sources.RECAP, pacer_docket_url=pacer_url
            ),
            "url": "#tag-docket-row",
            "case_name": "Triumph-Wef v. New York Futures",
            "docket_number": "1:02-cv-03650",
            "facts": [
                demo_fact(value="District Court, S.D. New York", term="Court"),
                demo_fact(
                    "Hon.",
                    "Robert Workman Sweet",
                    "presiding",
                    "#tag-docket-row",
                    term="Judge",
                ),
                demo_fact(
                    "Referred to", "Ronald L. Ellis", url="#tag-docket-row"
                ),
                demo_fact("Filed:", "May 13, 2002"),
                demo_fact("Terminated:", "Nov. 5, 2004"),
                demo_fact("Last Filing:", "Nov. 5, 2004"),
                demo_fact("1,284 entries", term="Entries"),
            ],
            "source_url": pacer_url,
            "search_url": "#tag-docket-row",
            "untag_url": "#tag-docket-row",
        },
        {
            "docket": MockSourceDocket(
                docket_entry_sources.SCOTUS, scotus_docket_url=scotus_url
            ),
            "url": "#tag-docket-row",
            "case_name": "Garland v. Cargill",
            "docket_number": "24-719",
            "facts": [
                demo_fact(
                    value="Supreme Court of the United States", term="Court"
                ),
                demo_fact("Filed:", "Dec. 20, 2024"),
            ],
            "source_url": scotus_url,
            "search_url": None,
            "untag_url": None,
        },
        {
            "docket": MockSourceDocket(docket_entry_sources.RECAP),
            "url": "#tag-docket-row",
            "case_name": "In re Estate of Harlan",
            "docket_number": "",
            "facts": [
                demo_fact(value="District Court, D. Alaska", term="Court"),
                demo_fact("0 entries", term="Entries"),
            ],
            "source_url": None,
            "search_url": None,
            "untag_url": None,
        },
    ]

    # Bound to a value below entry_gte's minimum so the library can show the
    # error state; is_valid() runs validation and fills the field's errors.
    demo_markdown = (
        "# Antitrust cases\n\n"
        "Dockets about **mergers** and *acquisitions*, ~~2023~~ 2024 onwards, "
        "found with `court:cand` on [CourtListener](https://www.courtlistener.com/).\n\n"
        "## To do\n\n"
        "- Compare with last month\n"
        "- [x] Read the complaint\n"
        "- [ ] Read the answer\n\n"
        "> Competition is the keystone of our economy.\n\n"
        "| Court | Dockets |\n|:------|--------:|\n| N.D. Cal. | 12 |\n| S.D.N.Y. | 7 |\n"
    )
    demo_invalid_filter_form = DocketEntryFilterForm({"entry_gte": "-1"})
    demo_invalid_filter_form.is_valid()
    demo_disabled_filter_form = DocketEntryFilterForm(initial={"entry_gte": 5})
    demo_disabled_filter_form.fields["entry_gte"].disabled = True

    demo_panel_tabs: list[TabItem] = [
        {"key": "first", "label": "First tab"},
        {"key": "second", "label": "Second tab"},
        {"key": "third", "label": "Third tab"},
    ]
    components_url = reverse("components")
    demo_link_tabs: list[TabItem] = [
        {
            "key": "search",
            "label": "Search Alerts",
            "icon": "magnifier",
            "url": f"{components_url}?link_tab=search#tabbed-cards",
        },
        {
            "key": "docket",
            "label": "Docket Alerts",
            "icon": "square_checklist",
            "url": f"{components_url}?link_tab=docket#tabbed-cards",
        },
    ]

    return TemplateResponse(
        request,
        "components.html",
        {
            "private": True,
            "demo_docket_entries": demo_entries,
            "demo_document": demo_entries[0].documents[2],
            "docket_source": docket_entry_sources.RECAP,
            "demo_page_obj": MockPageObj(),
            "demo_docket": MockDocket(),
            "demo_source_dockets": demo_source_dockets,
            "demo_tag_docket_rows": demo_tag_docket_rows,
            "demo_markdown": demo_markdown,
            "demo_filter_form": DocketEntryFilterForm(),
            "demo_note_form": NoteFormV2(),
            "demo_saved_note_form": NoteFormV2(
                instance=Note(pk=1, content_type_id=1, object_id=12345)
            ),
            "demo_invalid_filter_form": demo_invalid_filter_form,
            "demo_disabled_filter_form": demo_disabled_filter_form,
            "demo_panel_tabs": demo_panel_tabs,
            "demo_panel_active_tab": resolve_active_tab(
                demo_panel_tabs, request.GET.get("tab")
            ),
            "demo_link_tabs": demo_link_tabs,
            "demo_link_active_tab": resolve_active_tab(
                demo_link_tabs, request.GET.get("link_tab")
            ),
            "demo_metadata_items": [
                {"label": "Date Filed", "value": "January 14, 2025"},
                {
                    "label": "Last Updated",
                    "value": "January 20, 2025, 3:42 p.m. PST",
                    "tooltip_message": mark_safe(
                        "This date is <strong>not</strong> the date of the "
                        "latest filing in this case."
                    ),
                },
                {
                    "label": "Questions Presented",
                    "value": "View",
                    "url": "https://www.supremecourt.gov/qp/24-001qp.pdf",
                    "is_external": True,
                },
                {
                    "label": "Originating Court",
                    "value": "N.D. Cal.",
                    "suffix_text": "3:24-cv-01234",
                    "suffix_url": "/docket/1/example/",
                    "suffix_tooltip_message": (
                        "Search for this docket number in the RECAP Archive."
                    ),
                    "suffix_tooltip_label": (
                        "the docket number search for 3:24-cv-01234"
                    ),
                },
                {
                    "label": "Citation",
                    "value": "601 U.S. 416",
                    "one_click_select": True,
                },
            ],
        },
    )


def ratelimited(request: HttpRequest, exception: Exception) -> HttpResponse:
    """Show the 429 page to a request that tripped a rate limit.

    django-ratelimit dispatches here from RatelimitMiddleware.process_exception,
    which Django only calls synchronously, so this MUST stay sync. As a
    coroutine it is never awaited and the user gets a 500 instead of the 429.
    """
    return TemplateResponse(
        request,
        "429.html",
        {"private": True},
        status=HTTPStatus.TOO_MANY_REQUESTS,
    )
