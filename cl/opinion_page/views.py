"""Views for court, docket, RECAP document, opinion, and citation pages."""

import asyncio
import datetime
from collections import OrderedDict, defaultdict
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

import eyecite
import waffle
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.paginator import (
    EmptyPage,
    Page,
    PageNotAnInteger,
    Paginator,
)
from django.db.models import Prefetch, QuerySet
from django.http import (
    HttpRequest,
    HttpResponseRedirect,
)
from django.http.response import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
)
from django.shortcuts import (
    aget_object_or_404,
    render,
)
from django.template.response import SimpleTemplateResponse, TemplateResponse
from django.urls import reverse
from django.utils.timezone import now
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from eyecite.tokenizers import HyperscanTokenizer
from reporters_db import (
    EDITIONS,
    NAMES_TO_EDITIONS,
    REPORTERS,
    VARIATIONS_ONLY,
)
from seal_rookery.search import ImageSizes, seal
from waffle import flag_is_active

from cl.citations.parenthetical_utils import get_or_create_parenthetical_groups
from cl.citations.utils import (
    SLUGIFIED_EDITIONS,
    filter_out_non_case_law_citations,
    get_canonicals_from_reporter,
    slugify_reporter,
)
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.favorites import forms_v2 as favorites_forms_v2
from cl.favorites.decorators import track_view_counter
from cl.favorites.forms import NoteForm, get_note_form_for
from cl.favorites.utils import (
    get_existing_prayers_in_bulk,
    get_prayer_counts_in_bulk,
)
from cl.lib.auth import group_required
from cl.lib.bot_detector import is_bot
from cl.lib.decorators import cache_page_ignore_params
from cl.lib.http import is_ajax
from cl.lib.model_helpers import choices_to_csv
from cl.lib.models import THUMBNAIL_STATUSES
from cl.lib.ratelimiter import (
    ratelimit_deny_list,
    ratelimiter_all_10_per_h,
)
from cl.lib.search_utils import do_es_search, make_get_string
from cl.lib.string_utils import trunc
from cl.lib.thumbnails import make_png_thumbnail_for_instance
from cl.lib.url_utils import get_redirect_or_abort
from cl.lib.utils import human_sort
from cl.opinion_page import forms_v2
from cl.opinion_page.decorators import handle_cluster_redirection
from cl.opinion_page.docket_entry_sources import (
    DocketEntrySource,
    DocumentMenuRow,
    SourceDocketEntry,
    SourceDocument,
    attach_display_fields,
    document_url,
)
from cl.opinion_page.feeds import DocketFeed
from cl.opinion_page.forms import (
    CitationRedirectorForm,
    DocketEntryFilterForm,
    MeCourtUploadForm,
    MissCourtUploadForm,
    MoCourtUploadForm,
    TennWorkCompAppUploadForm,
    TennWorkCompClUploadForm,
)
from cl.opinion_page.utils import (
    AuthorityRow,
    build_authority_rows,
    build_idb_rows,
    build_party_groups,
    core_docket_data,
    es_cited_case_count,
    es_get_cited_clusters_with_cache,
    es_get_related_clusters_with_cache,
    es_related_case_count,
    generate_docket_entries_csv_data,
    is_source_hidden,
    separate_syllabus,
)
from cl.people_db.models import (
    AttorneyOrganization,
    CriminalCount,
    PartyType,
    Role,
)
from cl.recap.constants import COURT_TIMEZONES
from cl.recap.models import FjcIntegratedDatabase
from cl.search.models import (
    SEARCH_TYPES,
    Citation,
    Court,
    Docket,
    Opinion,
    OpinionCluster,
    Parenthetical,
    RECAPDocument,
    sort_cites,
)
from cl.search.selectors import get_clusters_from_citation_str

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

HYPERSCAN_TOKENIZER: HyperscanTokenizer = HyperscanTokenizer(
    cache_dir=".hyperscan"
)


async def court_homepage(request: HttpRequest, pk: str) -> HttpResponse:
    """Individual Court Home Pages."""
    available_courts = [
        "tennworkcompcl",
        "tennworkcompapp",
        "me",
        "mo",
        "moctapped",
        "moctappsd",
        "moctappwd",
        "miss",
        "missctapp",
    ]

    if pk not in available_courts:
        raise Http404("Court pages only implemented for select courts.")

    render_court = await Court.objects.aget(pk=pk)
    render_dict = {
        "private": False,
        "pk": pk,
        "court": render_court.full_name,
    }

    if pk == "tennworkcompapp" or pk == "tennworkcompcl":
        courts = ["tennworkcompcl", "tennworkcompapp"]
        template = "tn-court.html"
    else:
        courts = [pk]
        template = "court.html"

    court_seal = seal(pk, ImageSizes.SMALL)
    if "moctapp" in pk:
        # return mo seal
        court_seal = seal("mo", ImageSizes.SMALL)
    if "tennworkcomp" in pk:
        # return tenn seal
        court_seal = seal("tenn", ImageSizes.SMALL)

    render_dict["court_seal"] = court_seal

    for court in courts:
        if "tennwork" in court:
            results = f"results_{court}"
        else:
            results = "results"

        mutable_GET = request.GET.copy()
        # Do es search
        mutable_GET.update(  # type:ignore[no-matching-overload] This is a correct usage for QueryDict.update, but pyrefly thinks we're using MutableMapping.update
            {
                "order_by": "dateFiled desc",
                "type": SEARCH_TYPES.OPINION,
                "court": court,
                "filed_after": (
                    datetime.datetime.today() - datetime.timedelta(days=28)
                ),
            }
        )
        response = await sync_to_async(do_es_search)(mutable_GET)

        render_dict[results] = response["results"]
    return TemplateResponse(request, template, render_dict)


@group_required(
    "tenn_work_uploaders",
    "uploaders_tennworkcompcl",
    "uploaders_tennworkcompapp",
    "uploaders_me",
    "uploaders_mo",
    "uploaders_moctapped",
    "uploaders_moctappsd",
    "uploaders_moctappwd",
    "uploaders_miss",
    "uploaders_missctapp",
)
async def court_publish_page(request: HttpRequest, pk: str) -> HttpResponse:
    """Display upload form and intake Opinions for partner courts.

    Args:
        request: A GET or POST request for the page
        pk: The CL Court ID for each court
    """
    available_courts = [
        "tennworkcompcl",
        "tennworkcompapp",
        "me",
        "mo",
        "moctapped",
        "moctappsd",
        "moctappwd",
        "miss",
        "missctapp",
    ]

    if pk not in available_courts:
        raise Http404(
            "Court pages only implemented for Tennessee Worker Comp Courts, "
            "Maine SJC, Missouri Supreme Court, Missouri Court of Appeals, "
            "Mississippi Supreme Court and Mississippi Court of Appeals."
        )
    # Validate the user has permission
    # auser() is typed as AbstractBaseUser | AnonymousUser; the default user
    # model makes this exact.
    user = cast("User | AnonymousUser", await request.auser())
    if not user.is_staff and not user.is_superuser:
        if not await user.groups.filter(
            name__in=[f"uploaders_{pk}"]
        ).aexists():
            raise PermissionDenied(
                "You do not have permission to access this page."
            )

    # Fix type checker errors
    upload_form: Any

    upload_form_classes = {
        "tennworkcompcl": TennWorkCompClUploadForm,
        "tennworkcompapp": TennWorkCompAppUploadForm,
        "me": MeCourtUploadForm,
        "mo": MoCourtUploadForm,
        "moctapped": MoCourtUploadForm,
        "moctappsd": MoCourtUploadForm,
        "moctappwd": MoCourtUploadForm,
        "miss": MissCourtUploadForm,
        "missctapp": MissCourtUploadForm,
    }

    court_seal = seal(pk, ImageSizes.SMALL)
    if "moctapp" in pk:
        # return mo seal
        court_seal = seal("mo", ImageSizes.SMALL)
    if "tennworkcomp" in pk:
        # return tenn seal
        court_seal = seal("tenn", ImageSizes.SMALL)

    upload_form = upload_form_classes[pk]
    form = await sync_to_async(upload_form)(pk=pk)
    if request.method == "POST":
        form = await sync_to_async(upload_form)(
            request.POST, request.FILES, pk=pk
        )
        if await sync_to_async(form.is_valid)():
            cluster = await sync_to_async(form.save)()
            goto = reverse("view_case", args=[cluster.pk, cluster.slug])
            messages.info(
                request, "Document uploaded successfully.", extra_tags=goto
            )
            return HttpResponseRedirect(
                reverse("court_publish_page", kwargs={"pk": pk})
            )
        messages.info(request, "Error submitting form, please review below.")
    return TemplateResponse(
        request,
        "publish.html",
        {
            "court_image": court_seal,
            "form": form,
            "private": True,
            "pk": pk,
        },
    )


async def redirect_og_lookup(request: HttpRequest) -> HttpResponse:
    """Redirect an open graph bot to the page for a RECAP document so that it can get good thumbnails and metadata even though it's a PDF.

    If it hits an error, send the bot back to AWS to get the PDF, but set
    "no-og" parameter to be sure the file gets served.
    """
    # Since implementing Ada, the `get_redirect_or_abort` method now returns a
    # valid path for redirection, always prefixed with a slash (/). However,
    # FileField values cannot have a leading slash because it breaks how they
    # interact with MEDIA_ROOT.
    # To ensure compatibility, we're striping the leading slash from the
    # returned redirect path before using it to retrieve the RD record.
    file_path = get_redirect_or_abort(
        request, "file_path", throw_404=True
    ).lstrip("/")
    rd_filter = RECAPDocument.objects.filter(
        filepath_local=file_path
    ).prefetch_related("docket_entry")

    if (rd := await rd_filter.afirst()) is not None:
        return await view_recap_document(
            request,
            docket_id=rd.docket_entry.docket_id,
            doc_num=rd.document_number,
            att_num=rd.attachment_number,
            is_og_bot=True,
        )

    # We couldn't find the URL. Redirect back to AWS, but be sure to serve
    # the file this time. Ideally this doesn't happen, but let's be ready
    # in case it does.
    return HttpResponseRedirect(
        f"https://storage.courtlistener.com/{file_path}?no-og=1"
    )


async def redirect_docket_recap(
    request: HttpRequest,
    court: Court,
    pacer_case_id: str,
) -> HttpResponseRedirect:
    """Redirect to the page of the court's docket with the PACER case ID.

    Raises:
        Http404: If there is no such docket.
    """
    docket: Docket = await aget_object_or_404(
        Docket, pacer_case_id=pacer_case_id, court=court
    )
    return HttpResponseRedirect(
        reverse("view_docket", args=[docket.pk, docket.slug])
    )


async def fetch_docket_entries(
    docket: Docket,
) -> QuerySet[SourceDocketEntry]:
    """Fetch docket entries associated with a docket.

    Uses the source-appropriate model for the docket's court (see
    cl.opinion_page.docket_entry_sources).

    param docket: docket.id to get related docket_entries.
    returns: DocketEntry Queryset.
    """
    source = docket.get_entry_source()
    return source.entries_queryset(docket)


@track_view_counter(tracks="docket", label_format="d.%s:view")
@ratelimit_deny_list
async def view_docket(
    request: HttpRequest, pk: int, slug: str
) -> HttpResponse:
    """Render a docket's page of entries, filtered and sorted by the request's parameters.

    Shows 100 entries per page.
    """
    sort_order_asc = True
    use_new_design = await sync_to_async(flag_is_active)(
        request, "use_new_design"
    )
    note_form_class = (
        favorites_forms_v2.NoteForm if use_new_design else NoteForm
    )
    docket, context = await core_docket_data(
        request, pk, note_form_class=note_form_class
    )

    source = docket.get_entry_source()
    form_class = (
        forms_v2.DocketEntryFilterForm
        if use_new_design
        else DocketEntryFilterForm
    )
    form = form_class(
        request.GET,
        request=request,
        has_entry_numbers=source.has_entry_numbers,
    )
    de_list = await fetch_docket_entries(docket)

    if await sync_to_async(form.is_valid)():
        cd = form.cleaned_data

        if cd.get("entry_gte"):
            de_list = de_list.filter(entry_number__gte=cd["entry_gte"])
        if cd.get("entry_lte"):
            de_list = de_list.filter(entry_number__lte=cd["entry_lte"])
        if cd.get("filed_after"):
            de_list = de_list.filter(date_filed__gte=cd["filed_after"])
        if cd.get("filed_before"):
            de_list = de_list.filter(date_filed__lte=cd["filed_before"])
        if cd.get("order_by") == DocketEntryFilterForm.DESCENDING:
            sort_order_asc = False

    # Always order explicitly from the source config rather than relying on
    # each model's Meta.ordering fallback -- DocketEntry defaults ascending
    # but SCOTUSDocketEntry defaults descending, so an implicit fallback
    # would silently contradict the sort_order_asc flag used by the template.
    de_list = de_list.order_by(
        *(source.order_by_asc if sort_order_asc else source.order_by_desc)
    )

    page = request.GET.get("page", "1")

    @sync_to_async
    def paginate_docket_entries(
        docket_entries: QuerySet[SourceDocketEntry], docket_page: str
    ) -> Page:
        return Paginator(docket_entries, 100, orphans=10).get_page(docket_page)

    paginated_entries = await paginate_docket_entries(de_list, page)

    @sync_to_async
    def _attach_documents(entries: list) -> list:
        page_documents = []
        for entry in entries:
            entry.display_text = source.entry_display_text(entry)
            entry.documents = [
                document
                for document in source.documents_for_entry(entry)
                if source.document_is_listed(document)
            ]
            for document in entry.documents:
                attach_display_fields(source, document)
            page_documents.extend(entry.documents)
        return page_documents

    page_documents = await _attach_documents(
        await sync_to_async(list)(paginated_entries)
    )

    prayer_counts: dict[int, int] = {}
    existing_prayers: dict[int, bool] = {}

    if source.has_pay_and_pray:
        # Get prayer counts in bulk.
        prayer_counts = await get_prayer_counts_in_bulk(page_documents)

        user = await request.auser()
        if user.is_authenticated:
            # Check prayer existence in bulk.
            existing_prayers = await get_existing_prayers_in_bulk(
                cast("User", user), page_documents
            )

        # Merge counts and existing prayer status onto the documents.
        for doc in page_documents:
            doc.prayer_count = prayer_counts.get(doc.id, 0)
            doc.prayer_exists = existing_prayers.get(doc.id, False)

    return TemplateResponse(
        request,
        "docket.html",
        context
        | {
            "docket_entries": paginated_entries,
            "sort_order_asc": sort_order_asc,
            "form": form,
            "filters_applied": form.has_filters(),
            "get_string": make_get_string(request),
        },
    )


@cache_page_ignore_params(300, cache_alias="s3")
async def view_docket_feed(
    request: HttpRequest, docket_id: int
) -> HttpResponse:
    """Render a docket's Atom feed."""
    return await sync_to_async(DocketFeed())(request, docket_id=docket_id)


@ratelimit_deny_list
async def view_parties(
    request: HttpRequest,
    docket_id: int,
    slug: str,
) -> HttpResponse:
    """Show the parties and attorneys tab, 1,000 party types per page."""
    # Temporary: this tab has a v2 template, so it picks the v2 note form
    # itself until core_docket_data can choose it for every tab.
    note_form_class = (
        favorites_forms_v2.NoteForm
        if await sync_to_async(flag_is_active)(request, "use_new_design")
        else NoteForm
    )
    docket, context = await core_docket_data(
        request, docket_id, note_form_class=note_form_class
    )
    # We work with this data at the level of party_types so that we can group
    # the parties by this field. From there, we do a whole mess of prefetching,
    # which reduces the number of queries needed for this down to four instead
    # of potentially thousands (good times!)
    party_types = (
        docket.party_types.select_related("party")
        .prefetch_related(
            Prefetch(
                "party__roles",
                queryset=Role.objects.filter(docket=docket)
                .order_by("attorney_id", "role", "role_raw", "date_action")
                .select_related("attorney")
                .prefetch_related(
                    Prefetch(
                        "attorney__organizations",
                        queryset=AttorneyOrganization.objects.filter(
                            attorney_organization_associations__docket=docket
                        ).distinct(),
                        to_attr="firms_in_docket",
                    )
                ),
            ),
            Prefetch(
                "criminal_counts",
                queryset=CriminalCount.objects.all().order_by("status"),
            ),
            "criminal_complaints",
        )
        .order_by("name", "party__name")
    )

    page = request.GET.get("page", 1)

    @sync_to_async
    def paginate_parties(
        party_queryset: QuerySet[PartyType], parties_page: int | str
    ) -> Page:
        paginator = Paginator(party_queryset, 1000)
        try:
            return paginator.page(parties_page)
        except PageNotAnInteger:
            return paginator.page(1)
        except EmptyPage:
            return paginator.page(paginator.num_pages)

    party_types_paginator = await paginate_parties(party_types, page)
    # Page.object_list is typed as _SupportsPagination, but here it is the
    # sliced QuerySet, which supports async iteration.
    party_types_on_page = [
        party_type
        async for party_type in cast(
            "QuerySet[PartyType]", party_types_paginator.object_list
        )
    ]
    # TODO: Remove the legacy parties dict once new design is completely
    # rolled out.
    parties: dict[str, list] = {}
    for party_type in party_types_on_page:
        parties.setdefault(party_type.name, []).append(party_type)

    return TemplateResponse(
        request,
        "docket_parties.html",
        context
        | {
            "parties": parties,
            "party_groups": await sync_to_async(build_party_groups)(
                party_types_on_page
            ),
            "parties_paginator": party_types_paginator,
            "docket_entries": await docket.docket_entries.aexists(),
        },
    )


@ratelimit_deny_list
async def docket_idb_data(
    request: HttpRequest,
    docket_id: int,
    slug: str,
) -> HttpResponse:
    """Render a docket's FJC Integrated Database tab.

    Raises:
        Http404: If the docket has no IDB data.
    """
    # Temporary: this tab has a v2 template, so it picks the v2 note form
    # itself until core_docket_data can choose it for every tab.
    note_form_class = (
        favorites_forms_v2.NoteForm
        if await sync_to_async(flag_is_active)(request, "use_new_design")
        else NoteForm
    )
    docket, context = await core_docket_data(
        request, docket_id, note_form_class=note_form_class
    )
    try:
        idb_data = await FjcIntegratedDatabase.objects.aget(
            pk=docket.idb_data_id
        )
    except ObjectDoesNotExist:
        raise Http404("No IDB data for this docket at this time")

    return TemplateResponse(
        request,
        "docket_idb_data.html",
        context
        | {
            "docket_entries": await docket.docket_entries.aexists(),
            "idb_data": idb_data,
            "idb_rows": build_idb_rows(idb_data),
            "origin_csv": choices_to_csv(idb_data, "origin"),
            "jurisdiction_csv": choices_to_csv(idb_data, "jurisdiction"),
            "arbitration_csv": choices_to_csv(
                idb_data, "arbitration_at_filing"
            ),
            "class_action_csv": choices_to_csv(
                idb_data, "termination_class_action_status"
            ),
            "procedural_progress_csv": choices_to_csv(
                idb_data, "procedural_progress"
            ),
            "disposition_csv": choices_to_csv(idb_data, "disposition"),
            "nature_of_judgment_csv": choices_to_csv(
                idb_data, "nature_of_judgement"
            ),
            "judgment_csv": choices_to_csv(idb_data, "judgment"),
            "pro_se_csv": choices_to_csv(idb_data, "pro_se"),
        },
    )


@ratelimit_deny_list
async def docket_authorities(
    request: HttpRequest,
    docket_id: int,
    slug: str,
) -> HttpResponse:
    """Render a docket's authorities tab.

    Raises:
        Http404: If the docket has no authorities.
    """
    # Temporary: this tab has a v2 template, so it picks the v2 note form
    # itself until core_docket_data can choose it for every tab.
    use_new_design = await sync_to_async(flag_is_active)(
        request, "use_new_design"
    )
    note_form_class = (
        favorites_forms_v2.NoteForm if use_new_design else NoteForm
    )
    docket, context = await core_docket_data(
        request, docket_id, note_form_class=note_form_class
    )
    if not context["has_authorities"]:
        raise Http404("No authorities data for this docket at this time")

    @sync_to_async
    def paginate_authorities(page: str) -> tuple[Page, list[AuthorityRow]]:
        """Return the requested page of the docket's authorities and its v2 rows.

        Out-of-range and non-numeric pages are clamped to the nearest
        valid page, as on the entries tab. The rows are empty for the legacy
        template, which doesn't render them.
        """
        authorities = Paginator(
            docket.authority_opinions.distinct(), 100, orphans=10
        ).get_page(page)
        if not use_new_design:
            # Building the rows runs the summaries query, the page's most
            # expensive one, for text only the v2 template shows.
            return authorities, []
        return authorities, build_authority_rows(docket, authorities)

    authorities, authority_rows = await paginate_authorities(
        request.GET.get("page", "1")
    )
    return TemplateResponse(
        request,
        "docket_authorities.html",
        context
        | {
            "docket_entries": await docket.docket_entries.aexists(),
            "authorities": authorities,
            "authority_rows": authority_rows,
        },
    )


def make_rd_title(rd: SourceDocument, source: DocketEntrySource) -> str:
    """Build the document page's title, referring to the document the way its source does.

    This will result in three database loads if rd hasn't already cached the
    objects.
    """
    de = rd.docket_entry
    d = de.docket
    court = d.court
    return "{desc}{reference} in {case_name} ({court}{docket_number})".format(
        desc=f"{rd.description} &ndash; " if rd.description else "",
        reference=source.document_reference(rd),
        case_name=best_case_name(d),
        court=court.citation_string,
        docket_number=f", {d.docket_number}" if d.docket_number else "",
    )


# login_required goes first so that anonymous requests are redirected to sign
# in without counting against the limit. The limit is keyed by path, so all
# users share it, and anonymous traffic could otherwise block a docket's export
# for everyone.
@login_required
@ratelimiter_all_10_per_h
def download_docket_entries_csv(
    request: HttpRequest, docket_id: int
) -> HttpResponse:
    """Download csv file containing list of DocketEntry for specific Docket."""
    docket, _ = async_to_sync(core_docket_data)(request, docket_id)
    # Order explicitly from the source config: SCOTUSDocketEntry's
    # Meta.ordering is descending, while DocketEntry's is ascending.
    de_list = async_to_sync(fetch_docket_entries)(docket).order_by(
        *docket.get_entry_source().order_by_asc
    )
    court_id = docket.court_id
    case_name = docket.slug

    date_str = datetime.datetime.now().strftime("%Y-%m-%d")
    filename = f"{case_name}.{court_id}.{docket_id}.{date_str}.csv"

    # TODO check if for large files we'll cache or send file by email
    csv_content = generate_docket_entries_csv_data(de_list) if de_list else b""
    response: HttpResponse = HttpResponse(csv_content, content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@ratelimit_deny_list
async def view_recap_document(
    request: HttpRequest,
    docket_id: int,
    doc_num: str,
    att_num: int | None = None,
    slug: str = "",
    is_og_bot: bool = False,
) -> HttpResponse:
    """This view can either load an attachment or a regular document, depending on the URL pattern that is matched."""
    return await recap_document_context(
        request,
        docket_id,
        doc_num,
        att_num,
        slug,
        is_og_bot,
        "recap_document.html",
    )


async def view_recap_authorities(
    request: HttpRequest,
    docket_id: int,
    doc_num: str,
    att_num: int | None = None,
    slug: str = "",
    is_og_bot: bool = False,
) -> HttpResponse:
    """This view can display authorities of an attachment or a regular document, depending on the URL pattern that is matched."""
    response = await recap_document_context(
        request,
        docket_id,
        doc_num,
        att_num,
        slug,
        is_og_bot,
        "recap_authorities.html",
    )
    if isinstance(response, SimpleTemplateResponse) and response.context_data:
        c = response.context_data
        if not hasattr(c["rd"], "authorities_with_data"):
            raise Http404("No authorities available for this document.")
        c["authorities"] = c["rd"].authorities_with_data
    return response


async def recap_document_context(
    request: HttpRequest,
    docket_id: int,
    doc_num: str,
    att_num: int | None = None,
    slug: str = "",
    is_og_bot: bool = False,
    template: str = "",
) -> HttpResponse:
    """Returns an HttpResponse for a RECAPDocument or SCOTUSDocument, depending on the docket's court. This can be either an HttpResponseRedirect or a TemplateResponse."""
    docket = await aget_object_or_404(Docket, pk=docket_id)
    source = docket.get_entry_source()

    if await is_source_hidden(request, source):
        raise Http404("Docket not found.")

    # Tuples of (pk, attachment_number, description)
    try:
        rd_values = [
            x
            async for x in source.documents_for_docket_and_number(
                docket_id,
                doc_num,
            )
            .order_by("pk")
            .values_list("pk", "attachment_number", "description")
        ]
    except ValueError:
        # doc_num is a free-form <str:doc_num> URL segment, but some
        # sources (e.g. SCOTUSDocument.document_number) store it as an
        # IntegerField. A non-numeric doc_num raises here instead of
        # just matching nothing. Treat it the same as "no match".
        raise Http404("No document matches the given query.")

    if rd_values_tmp := list(filter(lambda x: x[1] == att_num, rd_values)):
        rd_value = rd_values_tmp[0]
    else:
        # Unable to find the docket entry the normal way. In appellate courts, this
        # can be because the main document was converted to an attachment, leaving no
        # main document behind. See:
        #
        # https://github.com/freelawproject/courtlistener/pull/2413
        #
        # When this happens, try redirecting to the first attachment for the entry,
        # if it exists.
        if att_num:
            raise Http404("No RECAPDocument matches the given query.")

        if list(filter(lambda x: x[1] == 1, rd_values)):
            # Get the URL to the attachment page and use the querystring
            # if the request included one
            attachment_page = document_url(
                docket_id,
                slug,
                doc_num,
                1,
            )
            if request.GET.urlencode():
                attachment_page += f"?{request.GET.urlencode()}"
            return HttpResponseRedirect(attachment_page)

        raise Http404("No document matches the given query.")

    rd = await source.get_document_for_render(rd_value[0])

    # Check if the user has requested automatic redirection to the document
    redirect_to_pacer_modal = False
    rd_download_redirect = request.GET.get("redirect_to_download", False)
    redirect_or_modal = request.GET.get("redirect_or_modal", False)
    if rd_download_redirect or redirect_or_modal:
        # Check if the document is available from CourtListener and
        # if it is, redirect to the local document. If it isn't, fall back
        # to the source's own external URL (PACER for RECAP, the source
        # court's website for SCOTUS) when rd_download_redirect is True.
        # redirect_or_modal instead opens the Buy-on-PACER modal.
        if rd.is_available:
            return HttpResponseRedirect(rd.filepath_local.url)
        external_url = source.document_external_url(rd)
        if external_url and rd_download_redirect:
            return HttpResponseRedirect(external_url)
        if source.has_pay_and_pray and external_url and redirect_or_modal:
            redirect_to_pacer_modal = True

    await sync_to_async(attach_document_page_fields)(source, rd)
    title = make_rd_title(rd, source)
    needs_thumb = rd.thumbnail_status != THUMBNAIL_STATUSES.COMPLETE
    if all([needs_thumb, rd.has_valid_pdf, is_og_bot]):
        await make_png_thumbnail_for_instance(
            pk=rd.pk,
            klass=type(rd),
            max_dimension=1068,
        )
        await rd.arefresh_from_db(fields=["thumbnail_status", "thumbnail"])

    note_form = await get_note_form_for(
        rd,
        await request.auser(),  # type: ignore[attr-defined]
        trunc(title, 100, ellipsis="..."),
    )

    # Override the og:url if we're serving a request to an OG crawler bot
    og_file_path_override = f"/{rd.filepath_local}" if is_og_bot else None

    prayer_counts: dict[int, int] = {}
    existing_prayers: dict[int, bool] = {}
    if source.has_pay_and_pray:
        prayer_counts = await get_prayer_counts_in_bulk([rd])
        user = await request.auser()
        if user.is_authenticated:
            # Check prayer existence.
            existing_prayers = await get_existing_prayers_in_bulk(
                cast("User", user), [rd]
            )

    # Merge counts and existing prayer status to RECAPDocuments.
    rd.prayer_count = prayer_counts.get(rd.id, 0)
    rd.prayer_exists = existing_prayers.get(rd.id, False)

    court_id = docket.court_id

    menu_rows: list[DocumentMenuRow]
    if source.document_menu_rows is not None:
        menu_rows = await sync_to_async(source.document_menu_rows)(rd)
    else:
        menu_rows = [(pk, att, desc, doc_num) for pk, att, desc in rd_values]
    # Generate attachment info. Use the docket's canonical slug (not the
    # request's slug segment, which callers can leave blank) -- matches
    # what get_absolute_url() always used.
    attachments = get_attachment_values(rd, menu_rows, docket_id, docket.slug)

    return TemplateResponse(
        request,
        template,
        {
            "rd": rd,
            "title": title,
            "og_file_path": og_file_path_override,
            "note_form": note_form,
            "private": True,  # Always True for RECAP docs.
            "timezone": COURT_TIMEZONES.get(court_id, "US/Eastern"),
            "redirect_to_pacer_modal": redirect_to_pacer_modal,
            "authorities": getattr(rd, "authorities", False),
            "attachments": attachments,
            "docket_source": source,
        },
    )


def attach_document_page_fields(
    source: DocketEntrySource, rd: SourceDocument
) -> None:
    """Resolve what the document page shows for a document and its entry from the document's source, in place.

    Callers in async views MUST wrap this in sync_to_async, since the
    source's callables may touch the ORM.
    """
    attach_display_fields(source, rd)
    # display_text is a page-only attribute, like the ones
    # attach_display_fields sets, so the entry is typed loosely.
    entry: Any = rd.docket_entry
    entry.display_text = source.entry_display_text(entry)


def get_attachment_values(
    rd: SourceDocument,
    rd_values: list[DocumentMenuRow],
    docket_id: int,
    slug: str,
) -> list[dict[str, str | int | None]]:
    """Build the document page's attachments menu: a window of rd_values around rd, each with its page URL and pk.

    Returns an empty list when rd_values holds rd alone. Rows outside the
    window are summed up in description-only items, whose url and pk are
    empty, so templates MUST NOT link those.
    """
    # How many documents to return
    max_displayed = 20
    # How many of those should be previous docs
    max_before = 3  # includes current doc
    attachments: list[dict[str, str | int | None]] = []
    if (doc_len := len(rd_values)) > 1:
        if doc_len <= max_displayed + 2:
            # Add two because there is no point having summaries like "plus one
            # additional document" when we could have just shown it.
            start = 0
            end = doc_len
        else:
            # Find the row by pk alone, since some sources don't number
            # their documents.
            rd_index = (
                next(
                    i
                    for i, values in enumerate(rd_values)
                    if values[0] == rd.pk
                )
                + 1
            )
            max_after = max_displayed - max_before
            # If there aren't enough after docs to fill max_displayed,
            # display additional before docs.
            if (under_max := doc_len - (rd_index + 1 + max_after)) < 0:
                max_before -= under_max  # under_max is negative
            if rd_index - max_before <= 1:
                start = 0
            else:
                # Add a description-only with the number of additional
                # documents before
                attachments.append(
                    {
                        "attachment_number": None,
                        "url": "",
                        "description": f"...and {rd_index - max_before} previous",
                        "pk": None,
                    }
                )
                # This shouldn't be able to go negative, but just making sure.
                start = rd_index - max_before
            end = rd_index + 1 + max_after  # Doesn't matter if this is over
        # Build each sibling's URL directly from its (docket_id, slug,
        # doc_num, attachment_number) - no need to modify `rd`.
        attachments.extend(
            {
                "attachment_number": att_num,
                "url": document_url(docket_id, slug, row_doc_num, att_num),
                "description": description,
                "pk": pk,
            }
            for pk, att_num, description, row_doc_num in rd_values[start:end]
        )

        if end < doc_len:
            attachments.append(
                {
                    "attachment_number": None,
                    "url": "",
                    "description": f"...and {doc_len - end} more",
                    "pk": None,
                }
            )
    return attachments


async def get_downloads_context(cluster: OpinionCluster) -> dict[str, Any]:
    """Generate the context for downloads.

    Builds a list of embeddable PDFs for accordion display when multiple
    PDFs exist (e.g. Lead Opinion, Concurrence, Dissent).

    Args:
        cluster: The opinion cluster.

    Returns:
        A dict with ``has_downloads``, ``download_file_path`` (first PDF URL),
        and ``embeddable_pdfs`` (list of dicts with label/url/id).
    """
    has_downloads = False
    download_file_path = None
    embeddable_pdfs: list[dict[str, Any]] = []

    if cluster.filepath_pdf_harvard:
        has_downloads = True
        download_file_path = cluster.filepath_pdf_harvard.url
        embeddable_pdfs.append(
            {
                "label": "Case Law Access Project Scan",
                "url": cluster.filepath_pdf_harvard.url,
                "id": "harvard",
            }
        )

    async for sub_opinion in cluster.sub_opinions.filter(
        main_version__isnull=True
    ).order_by("ordering_key"):
        if str(sub_opinion.local_path).endswith(".pdf"):
            has_downloads = True
            if not download_file_path:
                download_file_path = sub_opinion.local_path.url
            embeddable_pdfs.append(
                {
                    "label": sub_opinion.get_type_display(),
                    "url": sub_opinion.local_path.url,
                    "id": sub_opinion.pk,
                }
            )
        elif sub_opinion.download_url:
            has_downloads = True

    return {
        "has_downloads": has_downloads,
        "download_file_path": download_file_path,
        "embeddable_pdfs": embeddable_pdfs,
    }


async def setup_opinion_context(
    cluster: OpinionCluster, request: HttpRequest, tab: str
) -> dict[str, Any]:
    """Generate the basic page information we need to load the page.

    Args:
        cluster: The opinion cluster
        request: The HTTP request from the user
        tab: The tab to load

    Returns:
        The opinion page context used to generate the page
    """
    tab_intros = {
        "authorities": "Authorities for ",
        "cited-by": "Citations to ",
        "related-cases": "Similar cases to ",
        "summaries": "Summaries of ",
        "pdf": "Download PDF for ",
    }
    tab_intro = tab_intros.get(tab, "")
    title = f"{tab_intro}{trunc(best_case_name(cluster), 100, ellipsis='...')}"

    get_string = make_get_string(request)

    note_form = await get_note_form_for(
        cluster,
        await request.auser(),  # type: ignore[attr-defined]
        trunc(best_case_name(cluster), 100, ellipsis="..."),
    )

    # Identify opinions updated/added in partnership with v|lex for 3 years
    three_years_ago = (
        datetime.datetime.now() - timedelta(days=3 * 365)
    ).date()
    date_created = cluster.date_created.date()
    sponsored = (
        datetime.datetime(2022, 6, 1).date()
        <= date_created
        <= datetime.datetime(2024, 1, 31).date()
        and date_created > three_years_ago
    )

    context = {
        "tab": tab,
        "title": title,
        "caption": await cluster.acaption(),
        "cluster": cluster,
        "note_form": note_form,
        "get_string": get_string,
        "private": cluster.blocked,
        "sponsored": sponsored,
        "citations": sorted(cluster.citations.all(), key=sort_cites),
        "separate_syllabus": separate_syllabus(cluster),
    }

    download_context = await get_downloads_context(cluster)
    context.update(download_context)

    return context


async def get_opinions_queryset(
    sub_opinions_prefetch: str,
) -> QuerySet[OpinionCluster]:
    """Prepare a cluster queryset with common prefetches to prevent extra queries.

    Args:
        sub_opinions_prefetch: a plain string which identifies a prefetch
            path. If it's value is "no_text_fields", it will get the sub_opinions
            without their big text fields, for performance improvements

    Returns:
        the queryset
    """
    if sub_opinions_prefetch == "no_text_fields":
        prefetch = Prefetch(
            "sub_opinions",
            Opinion.objects.defer(
                "html_with_citations",
                "html",
                "plain_text",
                "xml_harvard",
                "xml_scan",
                "html_lawbox",
                "html_columbia",
                "html_anon_2020",
            ),
        )
    else:
        prefetch = Prefetch(sub_opinions_prefetch)

    return OpinionCluster.objects.prefetch_related(
        prefetch, "citations"
    ).select_related("docket__court")


async def render_opinion_view(
    request: HttpRequest,
    cluster: OpinionCluster,
    tab: str,
    additional_context: dict = {},
) -> HttpResponse:
    """Helper function to render opinion views with common context.

    Args:
        request: The HttpRequest object
        cluster: The OpinionCluster to render
        tab: The selected tab
        additional_context: Any additional context to be passed to the view

    Returns:
        HttpResponse
    """
    context = await setup_opinion_context(cluster, request, tab=tab)

    if additional_context:
        context.update(additional_context)

    return TemplateResponse(
        request,
        "opinions.html",
        context,
    )


async def update_opinion_tabs(request: HttpRequest, pk: int) -> HttpResponse:
    """Generate opinions tab dynamically.

    Args:
        request: The HTTP request from the user
        pk: OpinionCluster pk

    Returns:
        partial rendered or blank if not htmx request
    """
    if "HX-Request" not in request.headers:
        return HttpResponse("")

    if is_bot(request):
        return await sync_to_async(render)(
            request, "includes/opinion_tabs.html", {"cluster": None}
        )

    cluster = await OpinionCluster.objects.filter(pk=pk).afirst()
    if not cluster:
        return await sync_to_async(render)(
            request, "includes/opinion_tabs.html", {"cluster": None}
        )

    (
        authorities_count,
        summaries_count,
        ui_flag_for_o_es,
        download_context,
    ) = await asyncio.gather(
        cluster.aauthority_count(),
        cluster.parentheticals.acount(),
        sync_to_async(waffle.flag_is_active)(request, "ui_flag_for_o_es"),
        get_downloads_context(cluster),
    )
    # Default count when flag is disabled
    cited_by_count = 0
    related_cases_count = 0

    if ui_flag_for_o_es:
        # Flag enabled, query ES to get counts
        sub_opinion_pks = [
            str(opinion.pk)
            async for opinion in cluster.sub_opinions.all().only("pk")
        ]
        cited_by_count, related_cases_count = await asyncio.gather(
            es_cited_case_count(cluster.id, sub_opinion_pks),
            es_related_case_count(cluster.id, sub_opinion_pks),
        )

    # Get `tab` from request parameters (fallback to 'opinions')
    tab = request.GET.get("tab", "opinions")

    context = {
        "cluster": cluster,
        "authorities_count": authorities_count,
        "cited_by_count": cited_by_count,
        "summaries_count": summaries_count,
        "related_cases_count": related_cases_count,
        "tab": tab,
        "is_htmx": "HX-Request" in request.headers,
        "es_enabled": ui_flag_for_o_es,
    }

    context.update(download_context)

    return await sync_to_async(render)(
        request, "includes/opinion_tabs.html", context
    )


@never_cache
@handle_cluster_redirection
@track_view_counter(tracks="cluster", label_format="o.%s:view")
@ratelimit_deny_list
async def view_opinion(request: HttpRequest, pk: int, _: str) -> HttpResponse:
    """View Opinions.

    Args:
        request: HTTP request
        pk: The cluster PK
        _: url slug

    Returns:
        The old or new opinion HTML
    """
    cluster: OpinionCluster = await aget_object_or_404(
        await get_opinions_queryset("sub_opinions"), pk=pk
    )
    return await render_opinion_view(request, cluster, "opinions")


@handle_cluster_redirection
@ratelimit_deny_list
async def view_opinion_pdf(
    request: HttpRequest, pk: int, _: str
) -> HttpResponse:
    """View Opinion PDF Tab.

    Args:
        request: HTTP request
        pk: The cluster PK
        _: url slug

    Returns:
        Opinion PDF tab
    """
    cluster: OpinionCluster = await aget_object_or_404(
        await get_opinions_queryset("no_text_fields"), pk=pk
    )
    return await render_opinion_view(request, cluster, "pdf")


@handle_cluster_redirection
@ratelimit_deny_list
async def view_opinion_authorities(
    request: HttpRequest, pk: int, _: str
) -> HttpResponse:
    """View Opinion Table of Authorities.

    Args:
        request: HTTP request
        pk: The cluster PK
        _: url slug

    Returns:
        Table of Authorities tab
    """
    cluster: OpinionCluster = await aget_object_or_404(
        await get_opinions_queryset("no_text_fields"),
        pk=pk,
    )

    additional_context = {
        "authorities_with_data": await cluster.aauthorities_with_data(),
    }
    return await render_opinion_view(
        request, cluster, "authorities", additional_context
    )


@handle_cluster_redirection
@ratelimit_deny_list
async def view_opinion_cited_by(
    request: HttpRequest, pk: int, _: str
) -> HttpResponse:
    """View Cited By Tab.

    Args:
        request: HTTP request
        pk: The cluster PK
        _: url slug

    Returns:
        Cited By tab
    """
    cluster: OpinionCluster = await aget_object_or_404(
        await get_opinions_queryset("sub_opinions__opinions_cited"), pk=pk
    )
    cited_query = await es_get_cited_clusters_with_cache(cluster, request)
    additional_context = {
        "citing_clusters": cited_query.citing_clusters,
        "citing_cluster_count": cited_query.citing_cluster_count,
    }
    return await render_opinion_view(
        request, cluster, "cited-by", additional_context
    )


@handle_cluster_redirection
@ratelimit_deny_list
async def view_opinion_summaries(
    request: HttpRequest, pk: int, _: str
) -> HttpResponse:
    """View Opinion Summaries tab.

    Args:
        request: HTTP request
        pk: The cluster PK
        _: url slug

    Returns:
        Summaries tab
    """
    cluster: OpinionCluster = await aget_object_or_404(
        await get_opinions_queryset("no_text_fields"), pk=pk
    )
    parenthetical_groups_qs = await get_or_create_parenthetical_groups(cluster)
    parenthetical_groups = [
        parenthetical_group
        async for parenthetical_group in parenthetical_groups_qs.prefetch_related(
            Prefetch(
                "parentheticals",
                queryset=Parenthetical.objects.order_by("-score"),
            ),
            "parentheticals__describing_opinion__cluster__citations",
            "parentheticals__describing_opinion__cluster__docket__court",
            "representative__describing_opinion__cluster__citations",
            "representative__describing_opinion__cluster__docket__court",
        )
    ]
    summaries_count = await cluster.parentheticals.acount()

    additional_context = {
        "parenthetical_groups": parenthetical_groups,
        "summaries_count": summaries_count,
    }
    return await render_opinion_view(
        request, cluster, "summaries", additional_context
    )


@handle_cluster_redirection
@ratelimit_deny_list
async def view_opinion_related_cases(
    request: HttpRequest, pk: int, _: str
) -> HttpResponse:
    """View Related Cases Tab.

    Args:
        request: HTTP request
        pk: The cluster PK
        _: url slug

    Returns:
        Related Cases tab
    """
    cluster: OpinionCluster = await aget_object_or_404(
        await get_opinions_queryset("no_text_fields"), pk=pk
    )
    related_cluster_object = await es_get_related_clusters_with_cache(
        cluster, request
    )
    additional_context = {
        "related_algorithm": "mlt",
        "related_clusters": related_cluster_object.related_clusters,
        "sub_opinion_ids": related_cluster_object.sub_opinion_pks,
        "related_search_params": f"&{urlencode(related_cluster_object.url_search_params)}",
        "queries_timeout": related_cluster_object.timeout,
    }
    return await render_opinion_view(
        request, cluster, "related-cases", additional_context
    )


async def throw_404(request: HttpRequest, context: dict) -> HttpResponse:
    """Render the reporter volumes page with a 404 status."""
    return TemplateResponse(
        request,
        "volumes_for_reporter.html",
        context,
        status=HTTPStatus.NOT_FOUND,
    )


async def get_prev_next_volumes(
    reporter: str, volume: str
) -> tuple[str | None, str | None]:
    """Get the volume before and after the current one.

    Args:
        reporter: The reporter where the volume is found
        volume: The volume we're inspecting

    Returns:
        Tuple of the volume number we have prior to the selected one, and
        of the volume number after it.
    """
    raw_volumes = [
        vol
        async for vol in Citation.objects.filter(reporter=reporter)
        .values_list("volume", flat=True)
        .distinct()
    ]

    # Use human sort for volume strings, e.g. 77, 78, 78a, 78b, 79
    sorted_volumes = cast("list[str]", human_sort(raw_volumes))
    index = sorted_volumes.index(volume)
    volume_previous = sorted_volumes[index - 1] if index > 0 else None
    volume_next = (
        sorted_volumes[index + 1] if index + 1 < len(sorted_volumes) else None
    )
    return volume_next, volume_previous


async def reporter_or_volume_handler(
    request: HttpRequest, reporter: str, volume: str | None = None
) -> HttpResponse:
    """Show all the volumes for a given reporter abbreviation or all the cases for a reporter-volume dyad.

    Two things going on here:
    1. We don't know which reporter the user actually wants when they provide
       an ambiguous abbreviation. Just show them all.
    2. We want to also show off that we know all these reporter abbreviations.
    """
    root_reporter = EDITIONS.get(reporter)

    if not root_reporter:
        return await throw_404(
            request,
            {"no_reporters": True, "reporter": reporter, "private": False},
        )

    volume_names = [r["name"] for r in REPORTERS[root_reporter]]
    variation_names = {}
    variation_abbrevs = VARIATIONS_ONLY.get(reporter, [])
    for abbrev in variation_abbrevs:
        for r in REPORTERS[abbrev]:
            if r["name"] not in volume_names:
                variation_names[r["name"]] = abbrev

    if volume is None:
        # Show all the volumes for the case
        raw_volumes = [
            vol
            async for vol in Citation.objects.filter(reporter=reporter)
            .values_list("volume", flat=True)
            .distinct()
        ]

        # Human sort the volumes found for a given reporter
        volumes_in_reporter = human_sort(raw_volumes)

        if not volumes_in_reporter:
            return await throw_404(
                request,
                {
                    "no_volumes": True,
                    "reporter": reporter,
                    "volume_names": volume_names,
                    "private": False,
                },
            )

        return TemplateResponse(
            request,
            "volumes_for_reporter.html",
            {
                "reporter": reporter,
                "reporter_slug": slugify_reporter(reporter),
                "volume_names": volume_names,
                "volumes": volumes_in_reporter,
                "variation_names": variation_names,
                "private": False,
            },
        )

    # Show all the cases for a volume-reporter dyad
    cases_in_volume = (
        OpinionCluster.objects.filter(
            citations__reporter=reporter, citations__volume=volume
        )
        .select_related("docket")
        .only(
            "case_name",
            "case_name_full",
            "case_name_short",
            "date_filed",
            "slug",
            "blocked",
            "docket__docket_number",
        )
        .prefetch_related(
            Prefetch(
                "citations",
                queryset=Citation.objects.only(
                    "volume", "reporter", "page", "type", "cluster_id"
                ),
            )
        )
        .distinct()
        .order_by("date_filed")
    )

    page = request.GET.get("page", 1)

    @sync_to_async
    def paginate_volumes(
        volumes: QuerySet[OpinionCluster], volume_page: int | str
    ) -> Page:
        paginator = Paginator(volumes, 100, orphans=10)
        try:
            return paginator.page(volume_page)
        except PageNotAnInteger:
            return paginator.page(1)
        except EmptyPage:
            return paginator.page(paginator.num_pages)

    cases_page = await paginate_volumes(cases_in_volume, page)
    if cases_page.paginator.count == 0:
        return await throw_404(
            request,
            {
                "no_cases": True,
                "reporter": reporter,
                "volume_names": volume_names,
                "volume": volume,
                "private": False,
            },
        )

    volume_next, volume_previous = await get_prev_next_volumes(
        reporter, volume
    )
    has_blocked_cases = await cases_in_volume.filter(blocked=True).aexists()

    return TemplateResponse(
        request,
        "volumes_for_reporter.html",
        {
            "cases": cases_page,
            "reporter": reporter,
            "reporter_slug": slugify_reporter(reporter),
            "variation_names": variation_names,
            "volume": volume,
            "volume_names": volume_names,
            "volume_previous": volume_previous,
            "volume_next": volume_next,
            "private": has_blocked_cases,
        },
    )


async def make_reporter_dict() -> dict:
    """Make a dict of reporter names and abbreviations.

    The format here is something like:

        {
            "Atlantic Reporter": ['A.', 'A.2d', 'A.3d'],
        }
    """
    reporters_in_db = [
        rep
        async for rep in Citation.objects.order_by("reporter")
        .values_list("reporter", flat=True)
        .distinct()
    ]

    reporters: defaultdict | OrderedDict = defaultdict(list)
    for name, abbrev_list in NAMES_TO_EDITIONS.items():
        for abbrev in abbrev_list:
            if abbrev in reporters_in_db:
                reporters[name].append(abbrev)
    return OrderedDict(sorted(reporters.items(), key=lambda t: t[0]))


async def citation_handler(
    request: HttpRequest,
    reporter: str,
    volume: str,
    page: str,
) -> HttpResponse:
    """Load the page when somebody looks up a complete citation."""
    citation_str = " ".join([volume, reporter, page])
    clusters, cluster_count = await get_clusters_from_citation_str(
        reporter, volume, page
    )

    # Show the correct page....
    if cluster_count == 0:
        # No results for an otherwise valid citation.
        return TemplateResponse(
            request,
            "citation_redirect_info_page.html",
            {
                "none_found": True,
                "citation_str": citation_str,
                "private": False,
            },
            status=HTTPStatus.NOT_FOUND,
        )

    if cluster_count == 1:
        # Total success. Redirect to correct location.
        clusters_first = await clusters.afirst()
        return HttpResponseRedirect(clusters_first.get_absolute_url())

    if cluster_count > 1:
        # Multiple results. Show them.
        return TemplateResponse(
            request,
            "citation_redirect_info_page.html",
            {
                "too_many": True,
                "citation_str": citation_str,
                "clusters": clusters,
                "private": await clusters.filter(blocked=True).aexists(),
            },
            status=HTTPStatus.MULTIPLE_CHOICES,
        )
    return HttpResponse(status=500)


def make_citation_url_dict(
    reporter: str, volume: str | None, page: str | None
) -> dict[str, str]:
    """Make a dict of the volume/reporter/page, but only if truthy."""
    d = {"reporter": reporter}
    if volume:
        d["volume"] = volume
    if volume and page:
        d["page"] = page
    return d


async def attempt_reporter_variation(
    request: HttpRequest,
    reporter: str,
    volume: str | None,
    page: str | None,
) -> HttpResponse:
    """Try to disambiguate an unknown reporter using the variations dict.

    The variations dict looks like this:

        {
         "A. 2d": ["A.2d"],
         ...
         "P.R.": ["Pen. & W.", "P.R.R.", "P."],
        }

    This means that there can be more than one canonical reporter for a given
    variation. When that happens, we give up. When there's exactly one, we
    redirect to the canonical variation. When there's zero, we give up.

    Args:
        request: The HTTP request
        reporter: The reporter string we're trying to look up, e.g., "f-3d"
        volume: The volume requested, if provided
        page: The page requested, if provided
    """
    possible_canonicals = get_canonicals_from_reporter(reporter)
    if len(possible_canonicals) == 0:
        # Couldn't find it as a variation. Give up.
        return await throw_404(
            request,
            {"no_reporters": True, "reporter": reporter, "private": True},
        )

    if len(possible_canonicals) == 1:
        # Unambiguous reporter variation. Great. Redirect to the canonical
        # reporter
        return HttpResponseRedirect(
            reverse(
                "citation_redirector",
                kwargs=make_citation_url_dict(
                    possible_canonicals[0], volume, page
                ),
            ),
        )

    if len(possible_canonicals) > 1:
        # The reporter variation is ambiguous b/c it can refer to more than
        # one reporter. Abort with a 300 status.
        return TemplateResponse(
            request,
            "citation_redirect_info_page.html",
            {
                "too_many_reporter_variations": True,
                "reporter": reporter,
                "possible_canonicals": possible_canonicals,
                "private": True,
            },
            status=HTTPStatus.MULTIPLE_CHOICES,
        )
    return HttpResponse(status=500)


async def citation_redirector(
    request: HttpRequest,
    reporter: str,
    volume: str | None = None,
    page: str | None = None,
) -> HttpResponse:
    """Take a citation URL and use it to redirect the user to the canonical page for that citation.

    This uses the same infrastructure as the thing that identifies citations in
    the text of opinions.
    """
    reporter_slug = slugify_reporter(reporter)

    if reporter != reporter_slug:
        # Reporter provided in non-slugified form. Redirect to slugified
        # version.
        return HttpResponseRedirect(
            reverse(
                "citation_redirector",
                kwargs=make_citation_url_dict(
                    reporter_slug,
                    volume,
                    page,
                ),
            ),
        )

    # Look up the slugified reporter to get its proper version (so-2d -> So. 2d)
    proper_reporter = SLUGIFIED_EDITIONS.get(reporter, None)
    if not proper_reporter:
        return await attempt_reporter_variation(
            request, reporter, volume, page
        )

    # We have a reporter (show volumes in it), a volume (show cases in
    # it), or a citation (show matching citation(s))
    if proper_reporter and volume and page:
        return await citation_handler(request, proper_reporter, volume, page)
    if proper_reporter and volume and page is None:
        return await reporter_or_volume_handler(
            request, proper_reporter, volume
        )
    if proper_reporter and volume is None and page is None:
        return await reporter_or_volume_handler(request, proper_reporter)
    return HttpResponse(status=500)


@csrf_exempt
async def citation_homepage(request: HttpRequest) -> HttpResponse:
    """Show the citation homepage."""
    if request.method == "POST":
        form = CitationRedirectorForm(request.POST)
        if await sync_to_async(form.is_valid)():
            # Redirect to the page as a GET instead of a POST
            cd = form.cleaned_data
            citations = eyecite.get_citations(
                cd["reporter"], tokenizer=HYPERSCAN_TOKENIZER
            )
            case_law_citations = filter_out_non_case_law_citations(citations)
            if not case_law_citations:
                return TemplateResponse(
                    request,
                    "volumes_for_reporter.html",
                    {"no_citation_found": True, "private": False},
                    status=HTTPStatus.BAD_REQUEST,
                )
            citation_groups = case_law_citations[0].groups
            citation_dict = {
                "reporter": cast("str", citation_groups.get("reporter")),
                "volume": citation_groups.get("volume", None),
                "page": citation_groups.get("page", None),
            }
            kwargs = make_citation_url_dict(**citation_dict)
            return HttpResponseRedirect(
                reverse("citation_redirector", kwargs=kwargs)
            )
        # Error in form, somehow.
        return TemplateResponse(
            request,
            "citation_redirect_info_page.html",
            {"show_homepage": True, "form": form, "private": False},
        )

    form = CitationRedirectorForm()
    reporter_dict = await make_reporter_dict()
    return TemplateResponse(
        request,
        "citation_redirect_info_page.html",
        {
            "show_homepage": True,
            "reporter_dict": reporter_dict,
            "form": form,
            "private": False,
        },
    )


@ensure_csrf_cookie
async def block_item(request: HttpRequest) -> HttpResponse:
    """Block an item from search results using AJAX or htmx.

    htmx requests are answered with a partial that swaps the Blocked badge
    and a status message into the v2 docket page; AJAX requests get plain
    text.

    TODO: Remove all ajax logic once v2 is rolled out globally
    """
    is_htmx = "HX-Request" in request.headers
    if request.method != "POST" or not (is_htmx or is_ajax(request)):
        return HttpResponseNotAllowed(
            permitted_methods=["POST"], content="Not an ajax request"
        )

    # auser() is typed as AbstractBaseUser | AnonymousUser; the default user
    # model makes this exact.
    user = cast("User | AnonymousUser", await request.auser())
    obj_type = request.POST["type"]
    pk = request.POST["id"]

    if obj_type not in ["docket", "cluster"]:
        return HttpResponseBadRequest(
            "This view can not handle the provided type"
        )

    has_change_docket = await sync_to_async(user.has_perm)(
        "search.change_docket"
    )
    if not has_change_docket:
        raise PermissionDenied("You lack permission to block this item.")

    if obj_type == "cluster":
        has_change_cluster = await sync_to_async(user.has_perm)(
            "search.change_opinioncluster"
        )
        if not has_change_cluster:
            raise PermissionDenied("You lack permission to block this item.")

    cluster: OpinionCluster | None = None
    if obj_type == "cluster":
        # Block the cluster
        cluster = await aget_object_or_404(OpinionCluster, pk=pk)
        if cluster is not None:
            cluster.blocked = True
            cluster.date_blocked = now()
            await cluster.asave()

    docket_pk = (
        pk
        if obj_type == "docket"
        else cluster.docket_id
        if cluster is not None
        else None
    )
    if not docket_pk:
        return HttpResponse("It worked")

    d: Docket = await aget_object_or_404(Docket, pk=docket_pk)
    d.blocked = True
    d.date_blocked = now()
    await d.asave()

    if is_htmx:
        return TemplateResponse(
            request,
            "v2_includes/docket_block_htmx/blocked.html",
            {"docket": d},
        )
    return HttpResponse("It worked")
