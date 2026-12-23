"""Views for notes, tags, and prayers."""

from asgiref.sync import sync_to_async
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import EmptyPage, Page, PageNotAnInteger, Paginator
from django.db import IntegrityError
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseNotAllowed,
    HttpResponseServerError,
)
from django.shortcuts import aget_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils.datastructures import MultiValueDictKeyError
from django.views.decorators.http import require_http_methods
from waffle import flag_is_active
lazy from django.db.models import QuerySet

from cl.favorites.forms import NoteForm
from cl.favorites.forms_v2 import NoteForm as NoteFormV2
from cl.favorites.models import DocketTag, Note, Prayer, UserTag
from cl.favorites.selectors import prayer_eligible
from cl.favorites.utils import (
    NOTEABLE_MODELS,
    TagDocketRow,
    TagRow,
    build_tag_docket_rows,
    build_tag_rows,
    create_prayer,
    delete_prayer,
    get_existing_prayers_in_bulk,
    get_lifetime_prayer_stats,
    get_note_for_target,
    get_prayer_counts_in_bulk,
    get_top_prayers,
    get_user_prayer_history,
    get_user_prayers,
)
from cl.lib.http import is_ajax
from cl.search.models import Docket, RECAPDocument
from cl.users.models import UserProfile
lazy from cl.lib.types import AuthenticatedHttpRequest


def get_note(request: HttpRequest) -> Note | None:
    """Look up the requesting user's Note for the object named in POST data.

    Args:
        request: The request, expected to carry ``content_type`` (a
            ContentType pk) and ``object_id`` in POST data, identifying the
            noted object.

    Returns:
        The user's Note for that object, a blank unsaved Note if the
        object is valid but has no Note yet, or None if content_type/
        object_id are missing, invalid, or don't resolve to a model in
        NOTEABLE_MODELS.
    """
    content_type_pk = request.POST.get("content_type")
    raw_object_id = request.POST.get("object_id")
    if not content_type_pk or not raw_object_id:
        return None

    try:
        content_type = ContentType.objects.get_for_id(int(content_type_pk))
        object_id = int(raw_object_id)
    except ContentType.DoesNotExist, ValueError:
        return None

    model_class = content_type.model_class()
    if model_class not in NOTEABLE_MODELS:
        return None

    note = get_note_for_target(model_class, object_id, request.user)
    if note is None:
        note = Note()
    return note


@login_required
def save_or_update_note(request: HttpRequest) -> HttpResponse:
    """Save or update a note.

    Routes on the request type: htmx requests from the v2 pages get the form
    fragment to swap in place, legacy AJAX requests get a plain text message.
    """
    if request.headers.get("HX-Request"):
        return _save_or_update_note_htmx(request)

    return _save_or_update_note_ajax(request)


def _save_or_update_note_ajax(request: HttpRequest) -> HttpResponse:
    """Uses ajax to save or update a note.

    Receives a request as an argument, and then uses that plus POST data to
    create or update a note in the database for a specific user. If the
    user already has a note for the document, it updates the note with the
    new information. If not, it creates a new note.
    """
    if is_ajax(request):
        note = get_note(request)
        if note is None:
            return HttpResponseServerError(
                "Unknown document, audio, docket or recap document id."
            )

        f = NoteForm(request.POST, instance=note)
        if f.is_valid():
            new_note = f.save(commit=False)
            new_note.user = request.user
            try:
                new_note.save()
            except IntegrityError:
                # User already has this note.
                return HttpResponse("It worked")
        else:
            # Validation errors fail silently. Probably could be better.
            return HttpResponseServerError("Failure. Form invalid")

        return HttpResponse("It worked")
    return HttpResponseNotAllowed(
        permitted_methods={"POST"}, content="Not an ajax request."
    )


def _note_form_response(
    request: HttpRequest, form: NoteFormV2, event: str | None = None
) -> TemplateResponse:
    """Render the v2 note form fragment for htmx.

    Args:
        request: The request being answered.
        form: The form to render, with its errors if any.
        event: The event to announce once the fragment is swapped in, set
            only when the note was saved or deleted. It also updates the
            note button on the page and, through the dialog's listeners,
            closes the dialog. A response that carries errors must leave it
            unset so the dialog stays open.

    Returns:
        The fragment response.
    """
    if event is None:
        return TemplateResponse(
            request, "v2_includes/add_note/form.html", {"form": form}
        )
    return TemplateResponse(
        request,
        "v2_includes/add_note/form.html",
        {"form": form, "update_trigger": True},
        headers={"HX-Trigger-After-Swap": event},
    )


def _save_or_update_note_htmx(request: HttpRequest) -> HttpResponse:
    """Save or update the user's note for an object and return the v2 form.

    Every outcome except a non-POST request is a 200 with the form fragment,
    because htmx does not swap error responses. Invalid input comes back as
    the form with its errors. A request that doesn't name a noteable object
    comes back with an error on object_id, since the form accepts blank ids
    and would otherwise save a note attached to nothing.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(
            permitted_methods={"POST"}, content="Not a POST request."
        )

    note = get_note(request)
    form = NoteFormV2(request.POST, instance=note)
    is_valid = form.is_valid()
    if note is None:
        form.add_error("object_id", "No such object exists.")
    elif is_valid:
        new_note = form.save(commit=False)
        new_note.user = request.user
        try:
            new_note.save()
        except IntegrityError:
            # A concurrent request created this user's note first. Update
            # that note instead of dropping this edit.
            existing = get_note(request)
            if existing is not None and existing.pk:
                existing.name = form.cleaned_data["name"]
                existing.notes = form.cleaned_data["notes"]
                existing.save()
                new_note = existing
        saved_form = NoteFormV2(
            instance=new_note,
            initial={"default_name": form.cleaned_data["default_name"]},
        )
        return _note_form_response(request, saved_form, "note-saved")

    return _note_form_response(request, form)


@login_required
def delete_note(request: HttpRequest) -> HttpResponse:
    """Delete a user's note.

    Routes on the request type: htmx requests from the v2 pages get the form
    fragment to swap in place, legacy AJAX requests get a plain text message.
    """
    if request.headers.get("HX-Request"):
        return _delete_note_htmx(request)

    return _delete_note_ajax(request)


def _delete_note_ajax(request: HttpRequest) -> HttpResponse:
    """Delete a user's note.

    Deletes a note for a user using an ajax call and post data.
    """
    if is_ajax(request):
        note = get_note(request)
        if note is None:
            return HttpResponseServerError(
                "Unknown document, audio, docket, or recap document id."
            )
        note.delete()

        try:
            if request.POST["message"] == "True":
                # used on the profile page. True is a string, not a bool.
                messages.add_message(
                    request,
                    messages.SUCCESS,
                    "Your note was deleted successfully.",
                )
        except MultiValueDictKeyError:
            # This happens if message isn't set.
            pass

        return HttpResponse("It worked.")

    return HttpResponseNotAllowed(
        permitted_methods=["POST"], content="Not an ajax request."
    )


def _delete_note_htmx(request: HttpRequest) -> HttpResponse:
    """Delete the user's note for an object and return the v2 form.

    Every outcome except a non-POST request is a 200 with the form fragment,
    because htmx does not swap error responses. A request that names no
    noteable object comes back with the form and an error on object_id. A
    request for a note that is already gone counts as deleted, since the user
    wanted it gone and a second click or another tab can race this one.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(
            permitted_methods={"POST"}, content="Not a POST request."
        )

    note = get_note(request)
    if note is None:
        form = NoteFormV2(request.POST)
        form.is_valid()
        form.add_error("object_id", "No such object exists.")
    else:
        # get_note() returns an unsaved Note when the user has none.
        if note.pk:
            note.delete()
        # The page's suggested name, sent back by the form, restores the
        # prefill the page had before the note existed.
        default_name = request.POST.get("default_name", "")[:100]
        empty_form = NoteFormV2(
            initial={
                "content_type": request.POST.get("content_type"),
                "object_id": request.POST.get("object_id"),
                "name": default_name,
                "default_name": default_name,
            }
        )
        return _note_form_response(request, empty_form, "note-deleted")

    return _note_form_response(request, form)


async def view_tag(request, username, tag_name):
    """Show a user's tag and its dockets.

    Raises:
        Http404: If the tag doesn't exist, or is unpublished and the viewer
            isn't its owner.
    """
    tag = await aget_object_or_404(
        UserTag, name=tag_name, user__username=username
    )

    if tag.published is False:
        if await User.objects.aget(pk=tag.user_id) != await request.auser():
            # They don't even get to see if it exists.
            raise Http404("This tag does not exist")

    # The v2 page is served only with both flags while its template is WIP.
    # TODO(v2-rollout): Remove this branch and _view_tag_legacy.
    if not (
        await sync_to_async(flag_is_active)(request, "use_new_design")
        and await sync_to_async(flag_is_active)(request, "use_wip_design")
    ):
        return await _view_tag_legacy(request, tag, username)

    is_page_owner = tag.user_id == (await request.auser()).pk
    dockets = tag.dockets.select_related(
        "court", "assigned_to", "referred_to"
    ).order_by("date_filed", "pk")

    @sync_to_async
    def paginate_dockets(
        docket_list: QuerySet[Docket], page_number: str | None
    ) -> tuple[Page, list[TagDocketRow]]:
        """Returns the requested page of dockets and its rows."""
        page = Paginator(docket_list, 50).get_page(page_number)
        return page, build_tag_docket_rows(
            page.object_list, untag_from=tag if is_page_owner else None
        )

    dockets_page, docket_rows = await paginate_dockets(
        dockets, request.GET.get("page")
    )

    return TemplateResponse(
        request,
        "tag.html",
        {
            "tag": tag,
            "tag_owner": username,
            "dockets_page": dockets_page,
            "docket_rows": docket_rows,
            "private": False,
            "is_page_owner": is_page_owner,
        },
    )


async def _view_tag_legacy(
    request: HttpRequest, tag: UserTag, username: str
) -> HttpResponse:
    """Show a tag's legacy page, which lists every docket of the tag.

    TODO(v2-rollout): Remove this helper and the router in view_tag.
    Keep the v2 branch as the whole view.
    """
    # Calculate the total tag count (as we add more types of taggables, add
    # them here).
    enhanced_dockets = tag.dockets.all().order_by("date_filed")
    total_tag_count = await enhanced_dockets.acount()
    async for docket in enhanced_dockets:
        docket_tag = await DocketTag.objects.aget(docket=docket, tag=tag)
        docket.association_id = docket_tag.pk
    requested_user = await aget_object_or_404(User, username=username)
    is_page_owner = await request.auser() == requested_user

    return TemplateResponse(
        request,
        "tag.html",
        {
            "tag": tag,
            "dockets": enhanced_dockets,
            "total_tag_count": total_tag_count,
            "private": False,
            "is_page_owner": is_page_owner,
        },
    )


async def view_tags(request: HttpRequest, username: str) -> HttpResponse:
    """Show the user their tags if they're looking at their own, or show the public tags of somebody else."""
    requested_user = await aget_object_or_404(User, username=username)
    is_page_owner = await request.auser() == requested_user
    # TODO(v2-rollout): Remove this branch and _view_tags_legacy.
    if not await sync_to_async(flag_is_active)(request, "use_new_design"):
        return _view_tags_legacy(request, requested_user, is_page_owner)

    tags = UserTag.objects.filter(user=requested_user).order_by("name")
    if not is_page_owner:
        tags = tags.filter(published=True)

    @sync_to_async
    def paginate_tags(
        tag_list: QuerySet[UserTag], page_number: str | None
    ) -> tuple[Page, list[TagRow]]:
        """Returns the requested page of tags and its rows."""
        page = Paginator(tag_list, 10).get_page(page_number)
        return page, build_tag_rows(page.object_list, username)

    tags_page, tag_rows = await paginate_tags(tags, request.GET.get("page"))

    return TemplateResponse(
        request,
        "tag_list.html",
        {
            "requested_user": requested_user,
            "is_page_owner": is_page_owner,
            "tags_page": tags_page,
            "tag_rows": tag_rows,
            "private": False,
        },
    )


def _view_tags_legacy(
    request: HttpRequest, requested_user: User, is_page_owner: bool
) -> HttpResponse:
    """Show a user's tag list page, whose tags the browser loads from the API.

    TODO(v2-rollout): Remove this helper and the router in view_tags.
    Keep the v2 branch as the whole view.
    """
    return TemplateResponse(
        request,
        "tag_list.html",
        {
            "requested_user": requested_user,
            "is_page_owner": is_page_owner,
            "private": False,
        },
    )


async def open_prayers(request: HttpRequest) -> HttpResponse:
    """Show the user top open prayer requests."""
    top_prayers = await get_top_prayers()

    page = request.GET.get("page", 1)

    @sync_to_async
    def paginate_open_prayers(top_prayers, prayer_page):
        paginator = Paginator(top_prayers, 25, orphans=10)
        try:
            return paginator.page(prayer_page)
        except PageNotAnInteger:
            return paginator.page(1)
        except EmptyPage:
            return paginator.page(paginator.num_pages)

    paginated_entries = await paginate_open_prayers(top_prayers, page)

    recap_documents = paginated_entries.object_list

    user = await request.auser()
    existing_prayers = {}
    if user.is_authenticated:
        # Check prayer existence in bulk.
        existing_prayers = await get_existing_prayers_in_bulk(
            user, recap_documents
        )

    # Merge counts and existing prayer status to RECAPDocuments.
    async for rd in recap_documents:
        rd.prayer_exists = existing_prayers.get(rd.id, False)

    granted_stats = await get_lifetime_prayer_stats(Prayer.GRANTED)
    waiting_stats = await get_lifetime_prayer_stats(Prayer.WAITING)

    context = {
        "top_prayers": paginated_entries,
        "private": False,
        "granted_stats": granted_stats,
        "waiting_stats": waiting_stats,
    }

    return TemplateResponse(request, "top_prayers.html", context)


@login_required
async def create_prayer_view(
    request: AuthenticatedHttpRequest, recap_document: int
) -> HttpResponse:
    """Create the user's prayer for a document.

    htmx requests get an updated prayer button. Other requests get a plain
    response, or a server error if the user has reached their daily limit.
    """
    user = request.user
    is_htmx_request = request.headers.get("hx-request", False)
    regular_size = bool(request.POST.get("regular_size"))
    recap_document_obj = await RECAPDocument.objects.aget(id=recap_document)
    is_eligible, _ = await prayer_eligible(user)
    if not is_eligible:
        if is_htmx_request:
            prayer_counts = await get_prayer_counts_in_bulk(
                [recap_document_obj]
            )
            return TemplateResponse(
                request,
                "includes/pray_and_pay_htmx/pray_button.html",
                {
                    "prayer_exists": False,
                    "document_id": recap_document,
                    "count": prayer_counts.get(recap_document_obj.pk, 0),
                    "daily_limit_reached": True,
                    "regular_size": regular_size,
                    "should_swap": True,
                    "outcome": "limit",
                    "document_number": recap_document_obj.document_number,
                    "attachment_number": recap_document_obj.attachment_number,
                },
            )
        return HttpResponseServerError(
            "User have reached your daily request limit"
        )

    prayer = await create_prayer(
        user, recap_document_obj, is_eligible=is_eligible
    )
    if is_htmx_request:
        # create_prayer returns None both for a duplicate and for a document
        # that became available, so check the DB to tell them apart.
        prayer_exists = (
            prayer is not None
            or await Prayer.objects.filter(
                user=user, recap_document=recap_document_obj
            ).aexists()
        )
        if prayer:
            outcome = "added"
        elif prayer_exists:
            outcome = "already_added"
        else:
            outcome = "not_added"
        # Fetch after creation so the new prayer is included in the count.
        prayer_counts = await get_prayer_counts_in_bulk([recap_document_obj])
        return TemplateResponse(
            request,
            "includes/pray_and_pay_htmx/pray_button.html",
            {
                "prayer_exists": prayer_exists,
                "document_id": recap_document_obj.pk,
                "count": prayer_counts.get(recap_document_obj.pk, 0),
                "daily_limit_reached": False,
                "outcome": outcome,
                "document_number": recap_document_obj.document_number,
                "attachment_number": recap_document_obj.attachment_number,
                "regular_size": regular_size,
                "should_swap": True,
            },
        )
    return HttpResponse("It worked.")


@login_required
async def delete_prayer_view(
    request: AuthenticatedHttpRequest, recap_document: int
) -> HttpResponse:
    """Delete the user's waiting prayer for a document.

    htmx requests get an updated prayer button. Other requests get a plain
    response.
    """
    user = request.user
    recap_document_obj = await RECAPDocument.objects.aget(id=recap_document)

    deleted = await delete_prayer(user, recap_document_obj)
    regular_size = bool(request.POST.get("regular_size"))
    source = request.POST.get("source", "")
    if request.headers.get("hx-request"):
        # delete_prayer only deletes waiting prayers, so a False result can
        # mean the prayer was already gone or that it was already granted.
        prayer_exists = (
            not deleted
            and await Prayer.objects.filter(
                user=user, recap_document=recap_document_obj
            ).aexists()
        )
        if deleted:
            outcome = "removed"
        elif prayer_exists:
            outcome = "not_removed"
        else:
            outcome = "already_removed"
        prayer_counts = await get_prayer_counts_in_bulk([recap_document_obj])
        return TemplateResponse(
            request,
            "includes/pray_and_pay_htmx/pray_button.html",
            {
                "prayer_exists": prayer_exists,
                "document_id": recap_document_obj.pk,
                "count": prayer_counts.get(recap_document_obj.pk, 0),
                "regular_size": regular_size,
                "should_swap": True if source != "user_prayer_list" else False,
                "outcome": outcome,
                "document_number": recap_document_obj.document_number,
                "attachment_number": recap_document_obj.attachment_number,
            },
            headers={"HX-Trigger": "prayersListChanged"},
        )
    return HttpResponse("It worked.")


async def user_prayers_view(
    request: HttpRequest, username: str
) -> HttpResponse:
    """Show a user's waiting prayers, paginated, with their prayer stats.

    Visitors other than the user are redirected to the top prayers unless
    the user's prayers are public.
    """
    queryset = User.objects.prefetch_related("profile")
    requested_user = await aget_object_or_404(queryset, username=username)
    is_page_owner = await request.auser() == requested_user

    page_public = requested_user.profile.prayers_public

    if not (is_page_owner or page_public):
        return redirect("top_prayers")

    rd_with_prayers_waiting = await get_user_prayers(
        requested_user, Prayer.WAITING
    )

    user_history = await get_user_prayer_history(requested_user)

    _, num_remaining = await prayer_eligible(requested_user)

    waiting_page = request.GET.get("page", 1)

    @sync_to_async
    def paginate_waiting_prayers(waiting_prayers, prayer_page):
        paginator = Paginator(waiting_prayers, 25, orphans=10)
        try:
            return paginator.page(prayer_page)
        except PageNotAnInteger:
            return paginator.page(1)
        except EmptyPage:
            return paginator.page(paginator.num_pages)

    paginated_entries_waiting = await paginate_waiting_prayers(
        rd_with_prayers_waiting, waiting_page
    )

    context = {
        "rd_with_prayers_waiting": paginated_entries_waiting,
        "requested_user": requested_user,
        "is_page_owner": is_page_owner,
        "user_history": user_history,
        "num_remaining": num_remaining,
        "page_public": page_public,
        "private": False,
    }

    return TemplateResponse(request, "user_prayers_pending.html", context)


async def user_prayers_view_granted(
    request: HttpRequest, username: str
) -> HttpResponse:
    """Show a user's granted prayers, paginated, with their prayer stats.

    Visitors other than the user are redirected to the top prayers.
    """
    requested_user = await aget_object_or_404(User, username=username)
    is_page_owner = await request.auser() == requested_user

    # unlike pending prayers page, this should always remain private, per the current design
    if not is_page_owner:
        return redirect("top_prayers")

    rd_with_prayers_granted = await get_user_prayers(
        requested_user, Prayer.GRANTED
    )

    user_history = await get_user_prayer_history(requested_user)

    _, num_remaining = await prayer_eligible(requested_user)

    granted_page = request.GET.get("page", 1)

    @sync_to_async
    def paginate_granted_prayers(granted_page, prayer_page):
        paginator = Paginator(granted_page, 25, orphans=10)
        try:
            return paginator.page(prayer_page)
        except PageNotAnInteger:
            return paginator.page(1)
        except EmptyPage:
            return paginator.page(paginator.num_pages)

    paginated_entries_granted = await paginate_granted_prayers(
        rd_with_prayers_granted, granted_page
    )

    context = {
        "rd_with_prayers_granted": paginated_entries_granted,
        "requested_user": requested_user,
        "is_page_owner": is_page_owner,
        "user_history": user_history,
        "num_remaining": num_remaining,
        "private": False,
    }

    return TemplateResponse(request, "user_prayers_granted.html", context)


@login_required
@require_http_methods(["POST"])
def toggle_prayer_public(
    request: HttpRequest,
) -> HttpResponse:
    """Toggle the user's setting to make pending prayers public."""
    user = request.user
    next_toggle_status = not bool(request.POST.get("current_toggle_status"))
    UserProfile.objects.filter(user=user).update(
        prayers_public=next_toggle_status
    )
    return TemplateResponse(
        request,
        "includes/public_prayers_switch.html",
        {"page_public": next_toggle_status},
    )
