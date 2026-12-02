"""Views for managing, disabling, and enabling search and docket alerts."""

from http import HTTPStatus

import waffle
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    HttpResponseNotFound,
    HttpResponseRedirect,
)
from django.shortcuts import (
    aget_object_or_404,
    get_list_or_404,
    get_object_or_404,
    render,
)
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from cl.alerts.forms import DocketAlertConfirmForm
from cl.alerts.models import Alert, DocketAlert
from cl.alerts.tasks import send_unsubscription_confirmation
from cl.lib.http import is_ajax
from cl.lib.ratelimiter import (
    ratelimit_deny_list,
    ratelimiter_unsafe_3_per_m,
)
from cl.lib.types import AuthenticatedHttpRequest
from cl.opinion_page import docket_entry_sources
from cl.opinion_page.utils import make_docket_title, user_has_alert
from cl.search.models import Docket
from cl.users.models import UserProfile
from cl.users.utils import build_search_alert_rows
from cl.users.views import view_search_alerts


@login_required
def edit_alert_redirect(request, pk):
    """Note that this method is still very useful because it gives people an opportunity to login if they come to the site via one of our email alerts."""
    # check if the user can edit this, or if they are url hacking
    alert = get_object_or_404(Alert, pk=pk, user=request.user)
    return HttpResponseRedirect(f"/?{alert.query}&edit_alert={alert.pk}")


@login_required
def delete_alert(request, pk):
    """Delete one of the user's search alerts.

    htmx requests come from the v2 search alerts page and must be POSTs.
    They get that page back, rendered without the deleted alert, with a
    toast naming it, and with focus on the Delete of the row that took its
    place, at the ``position`` the button posts. The page swaps in only the
    table and the toast. No Django message is added, since the toast already
    reports the delete. An alert that is already gone, deleted from another
    tab for instance, counts as deleted: the user wanted it gone, so the
    page comes back the same way, with a toast that can't name it.

    Other requests come from legacy pages and redirect: to the alert's
    search results if ``redirect_to_search_page`` is posted, otherwise to
    the user's alert list, with a message confirming the delete.
    """
    try:
        pk = int(pk)
    except ValueError:
        return HttpResponseRedirect("/")

    is_htmx = request.headers.get("HX-Request")
    if is_htmx and request.method != "POST":
        return HttpResponseNotAllowed(
            permitted_methods={"POST"}, content="Not a POST request."
        )

    if is_htmx:
        # Filtering by user keeps other users' alerts out of reach, as the
        # lookup below does for legacy requests.
        alert = Alert.objects.filter(pk=pk, user=request.user).first()
        if alert:
            alert.delete()
        response = view_search_alerts(request)
        context = response.context_data
        if context is None:
            raise TypeError("view_search_alerts returned no context_data")
        alerts = context["search_alerts"]
        position = request.POST.get("position", "")
        # The row after the deleted one moves up into its position. When the
        # last row was deleted, the new last row takes focus instead; with no
        # rows left, -1 marks none and the empty text takes focus.
        context["search_alerts_rows"] = build_search_alert_rows(
            alerts,
            request.user.profile,
            focus_index=min(
                int(position) if position.isdigit() else 0, len(alerts) - 1
            ),
        )
        context["alert_deleted"] = True
        context["deleted_alert_name"] = alert.name if alert else ""
        response["HX-Trigger-After-Settle"] = "search-alert-deleted"
        return response

    # check if the user can edit this, or if they are url hacking
    alert = get_object_or_404(Alert, pk=pk, user=request.user)

    # if they've made it this far, they have permission to edit the alert
    alert.delete()
    messages.add_message(
        request,
        messages.SUCCESS,
        f"Your alert <strong>{alert.name}</strong> was deleted successfully.",
    )
    if request.POST.get("redirect_to_search_page", None):
        return HttpResponseRedirect(f"{reverse('show_results')}?{alert.query}")
    return HttpResponseRedirect(reverse("profile_search_alerts"))


@login_required
def delete_alert_confirm(request, pk):
    """Render the confirmation page for deleting a search alert."""
    return render(
        request,
        "delete_confirm.html",
        {"alert_id": pk, "private": False},
    )


@csrf_exempt
@require_http_methods(["POST"])
@ratelimiter_unsafe_3_per_m
def one_click_disable_alert(request: HttpRequest, secret_key: str):
    """Disable an alert based on a secret key."""
    alert = get_object_or_404(Alert, secret_key=secret_key)
    alert.rate = Alert.OFF
    alert.save()
    # Mail clients send POSTs; an ugly response is OK.
    return HttpResponse("You have been successfully unsubscribed!")


@require_http_methods(["POST"])
@ratelimiter_unsafe_3_per_m
def htmx_disable_alert(request: HttpRequest, secret_key: str):
    """Disables a specified alert within an HTMX-powered page."""
    if not request.headers.get("hx-request"):
        return HttpResponseNotFound(
            "Your attempt to disable the alert was unsuccessful."
        )

    alert = get_object_or_404(Alert, secret_key=secret_key)
    alert.rate = Alert.OFF
    alert.save()

    return TemplateResponse(
        request,
        "includes/search_alerts/table_row.html",
        {"alert": alert, "hx_swap": True},
    )


@ratelimiter_unsafe_3_per_m
@ratelimit_deny_list
def disable_alert(request: HttpRequest, secret_key: str):
    """Display a confirmation or success page whenever a user chooses to disable their search alerts.

    Args:
        request: The HttpRequest from the client
        secret_key: The secret key for the search alert

    Returns:
        The HttpResponse to send to the client
    """
    alert = get_object_or_404(Alert, secret_key=secret_key)

    # Handle confirmation form POST requests
    if request.method == "POST":
        form = DocketAlertConfirmForm(request.POST)
        if form.is_valid():
            prev_rate = alert.rate
            alert.rate = Alert.OFF
            alert.save()
            return render(
                request,
                "disable_alert.html",
                {"alert": alert, "prev_rate": prev_rate, "private": True},
            )
        # If the form is invalid, show the form errors.
        return render(
            request,
            "search_alert_confirmation.html",
            {
                "alert": alert,
                "form": form,
                "private": True,
                "h_captcha_site_key": settings.HCAPTCHA_SITEKEY,
            },
        )

    if request.user.is_authenticated:
        # If the user is logged in, disable the search alert. No confirmation page
        # required
        prev_rate = alert.rate
        alert.rate = Alert.OFF
        alert.save()
        return render(
            request,
            "disable_alert.html",
            {"alert": alert, "prev_rate": prev_rate, "private": True},
        )

    form = DocketAlertConfirmForm()
    return render(
        request,
        "search_alert_confirmation.html",
        {
            "alert": alert,
            "form": form,
            "private": True,
            "h_captcha_site_key": settings.HCAPTCHA_SITEKEY,
        },
    )


@require_http_methods(["GET"])
def disable_alert_list(request: HttpRequest):
    """Renders a list of search alerts associated with a user's email, allowing them to disable alerts selectively.

    Args:
        request: The incoming HTTP request, containing the private
            keys as query string parameters.
    """
    private_keys = request.GET.getlist("keys")
    alerts = get_list_or_404(Alert, secret_key__in=private_keys)

    return TemplateResponse(
        request,
        "manage_search_alerts.html",
        {
            "alerts": alerts,
            "private": True,
        },
    )


@ratelimit_deny_list
def enable_alert(request, secret_key):
    """Set a search alert's rate from the ``rate`` query parameter.

    The alert is found by its secret key. The rendered page reports whether
    the rate was missing or unknown.
    """
    alert = get_object_or_404(Alert, secret_key=secret_key)
    rate = request.GET.get("rate")
    if not rate:
        failed = "a rate was not provided"
    else:
        if rate not in Alert.ALL_FREQUENCIES:
            failed = "an unknown rate was provided"
        else:
            alert.rate = rate
            alert.save()
            failed = ""
    return render(
        request,
        "enable_alert.html",
        {"alert": alert, "failed": failed, "private": True},
    )


@login_required
def toggle_docket_alert(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Creates or disables the user's alert on a docket.

    Routes on the request type: htmx requests from the v2 docket page and the
    v2 docket alerts table get a fragment to swap in place, legacy AJAX
    requests get a plain text message.
    """
    if request.headers.get("HX-Request"):
        return _toggle_docket_alert_htmx(request)
    return _toggle_docket_alert_legacy(request)


def _toggle_docket_alert_htmx(
    request: AuthenticatedHttpRequest,
) -> HttpResponse:
    """Toggles the alert for an htmx POST and returns the v2 fragment.

    The fragment depends on the page that sent the request. The docket
    alerts table sends `source="docket_alerts_table"` and gets one that
    updates that row's button and the table's status region. Any other
    request gets the docket page's fragment.

    A user at their quota is refused a new or re-enabled subscription. The
    refusal is still a 200: htmx does not swap error responses, and the
    partial carries the status message. On the docket page it also carries
    the live alert count for the page's quota dialog, and the
    `HX-Trigger-After-Swap` header is what opens that dialog, once the count
    is in the page and the menu has closed and refocused its trigger. The
    alerts table has no dialog: the button stays on "Enable" and the status
    region announces the refusal.

    The `recap_installed` cookie, set by the page when the RECAP extension
    announces itself, raises the quota by the RECAP bonus. The cookie is
    taken at face value.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(permitted_methods={"POST"})
    docket_pk = request.POST.get("id", "")
    if not docket_pk.isdecimal():
        return HttpResponseBadRequest(
            "Unable to alter alert. Please provide ID attribute"
        )
    docket = get_object_or_404(Docket, pk=docket_pk)
    # Locking the profile serialises the user's toggles, so two concurrent
    # requests cannot both pass the quota check or both create the alert.
    with transaction.atomic():
        profile = UserProfile.objects.select_for_update().get(
            user=request.user
        )
        alert = DocketAlert.objects.filter(
            user=request.user, docket=docket
        ).first()
        quota_reached = False
        subscription_count = 0
        headers = {}
        if alert and alert.alert_type == DocketAlert.SUBSCRIPTION:
            alert.alert_type = DocketAlert.UNSUBSCRIPTION
            alert.save()
            has_alert = False
            message = "Alert disabled successfully"
        elif not profile.can_make_another_alert(
            recap_installed=bool(request.COOKIES.get("recap_installed"))
        ):
            has_alert = False
            quota_reached = True
            subscription_count = (
                DocketAlert.objects.subscriptions()
                .filter(user=request.user)
                .count()
            )
            message = "You have reached your docket alert limit."
            headers["HX-Trigger-After-Swap"] = "docket-alert-quota-reached"
        else:
            if alert:
                alert.alert_type = DocketAlert.SUBSCRIPTION
                alert.save()
            else:
                DocketAlert.objects.create(docket=docket, user=request.user)
            has_alert = True
            message = "Alerts are now enabled for this docket"

    alert_toggle_template = (
        "v2_includes/docket_alerts_htmx/table_toggle.html"
        if request.POST.get("source") == "docket_alerts_table"
        else "v2_includes/docket_alerts_htmx/toggle.html"
    )

    return TemplateResponse(
        request,
        alert_toggle_template,
        {
            "docket": docket,
            "has_alert": has_alert,
            "message": message,
            "quota_reached": quota_reached,
            "subscription_count": subscription_count,
        },
        headers=headers,
    )


def _toggle_docket_alert_legacy(
    request: AuthenticatedHttpRequest,
) -> HttpResponse:
    """Use Ajax to create or delete an alert for a user.

    TODO: Remove once new design is completely rolled out, together with
    the router in toggle_docket_alert and static-global/js/toggle_settings.js.
    """
    # This could be removed and replaced using the docket-alert API.
    if request.user.is_anonymous:
        return HttpResponse("Please log in to continue.")

    if is_ajax(request) and request.method == "POST":
        docket_pk = request.POST.get("id")
        if not docket_pk:
            msg = "Unable to alter alert. Please provide ID attribute"
            return HttpResponse(msg)
        existing_alert = DocketAlert.objects.filter(
            user=request.user,
            docket_id=docket_pk,
        )
        if existing_alert.exists():
            if existing_alert[0].alert_type == DocketAlert.SUBSCRIPTION:
                # Use save() to force date_created to be updated
                da_alert = existing_alert[0]
                da_alert.alert_type = DocketAlert.UNSUBSCRIPTION
                da_alert.save()
                msg = "Alert disabled successfully"
            else:
                # Use save() to force date_created to be updated
                da_alert = existing_alert[0]
                da_alert.alert_type = DocketAlert.SUBSCRIPTION
                da_alert.save()
                msg = "Alerts are now enabled for this docket"
        else:
            DocketAlert.objects.create(docket_id=docket_pk, user=request.user)
            msg = "Alerts are now enabled for this docket"

        return HttpResponse(msg)
    return HttpResponseNotAllowed(
        permitted_methods={"POST"}, content="Not an ajax POST request."
    )


async def new_docket_alert(
    request: AuthenticatedHttpRequest, docket_id: int | None = None
) -> HttpResponse:
    """Allow users to create docket alerts for a docket.

    The docket is found by its ID, or by its PACER case and court IDs, which
    is how the RECAP extension links here. SCOTUS dockets are hidden behind
    the scotus_docket_page flag, like their docket pages.
    """
    if docket_id is not None:
        docket = await aget_object_or_404(Docket, pk=docket_id)
        if docket.get_entry_source() is docket_entry_sources.SCOTUS and (
            not await sync_to_async(waffle.flag_is_active)(
                request, "scotus_docket_page"
            )
        ):
            raise Http404("Docket not found.")
        return await render_new_docket_alert(request, docket)

    pacer_case_id = request.GET.get("pacer_case_id")
    court_id = request.GET.get("court_id")
    if not pacer_case_id or not court_id:
        return TemplateResponse(
            request,
            "docket_alert_new.html",
            {
                "docket": None,
                "title": "400: Invalid request creating docket alert",
                "private": True,
            },
            status=HTTPStatus.BAD_REQUEST,
        )
    try:
        docket = await Docket.objects.aget(
            pacer_case_id=pacer_case_id, court_id=court_id
        )
    except Docket.DoesNotExist:
        return TemplateResponse(
            request,
            "docket_alert_new.html",
            {
                "docket": None,
                "title": "New Docket Alert for Unknown Case",
                "private": True,
            },
            status=HTTPStatus.NOT_FOUND,
        )
    except Docket.MultipleObjectsReturned:
        docket = await Docket.objects.filter(
            pacer_case_id=pacer_case_id, court_id=court_id
        ).aearliest("date_created")

    return await render_new_docket_alert(request, docket)


async def render_new_docket_alert(
    request: AuthenticatedHttpRequest, docket: Docket
) -> TemplateResponse:
    """Render the new docket alert page for a docket."""
    title = f"New Docket Alert for {make_docket_title(docket)}"
    has_alert = await user_has_alert(await request.auser(), docket)  # type: ignore[arg-type]
    # docket_alerts_button.html gates the alerts button on the docket
    # having a page at its source, mirroring the docket page toolbar.
    docket_source_url = await sync_to_async(
        docket.get_entry_source().docket_url
    )(docket)
    return TemplateResponse(
        request,
        "docket_alert_new.html",
        {
            "title": title,
            "has_alert": has_alert,
            "docket": docket,
            "docket_source_url": docket_source_url,
            "private": True,
        },
    )


def set_docket_alert_state(
    docket_alert: DocketAlert, target_state: int
) -> None:
    """Flip the alert_type for a docket alert.

    Args:
        docket_alert: The docket alert to flip.
        target_state: The new alert_type to set.
    """
    # Only flip the alert_type if it's not already the same
    if docket_alert.alert_type == target_state:
        return

    docket_alert.alert_type = target_state
    docket_alert.save()
    if target_state == DocketAlert.UNSUBSCRIPTION:
        # Send Unsubscription confirmation email to the user
        send_unsubscription_confirmation.delay(docket_alert.pk)


@ratelimiter_unsafe_3_per_m
@ratelimit_deny_list
def toggle_docket_alert_confirmation(
    request: HttpRequest,
    route_prefix: str,
    secret_key: str,
) -> HttpResponse:
    """Show a confirmation or success page for toggling docket alerts.

    Args:
        request: The HttpRequest from the client
        route_prefix: The route prefix, unsubscribe or subscribe
        secret_key: The secret key for the docket alert

    Returns:
        The HttpResponse to send to the client
    """
    target_state = DocketAlert.UNSUBSCRIPTION
    if route_prefix == "subscribe":
        target_state = DocketAlert.SUBSCRIPTION
    try:
        docket_alert = DocketAlert.objects.get(secret_key=secret_key)
    except DocketAlert.DoesNotExist:
        return render(
            request,
            "docket_alert.html",
            {
                "docket_alert_not_found": True,
                "da_subscription_type": DocketAlert.SUBSCRIPTION,
                "private": True,
                "target_state": target_state,
            },
            status=HTTPStatus.NOT_FOUND,
        )
    # Handle confirmation form POST requests
    if request.method == "POST":
        form = DocketAlertConfirmForm(request.POST)
        if form.is_valid():
            set_docket_alert_state(docket_alert, target_state)
            return render(
                request,
                "docket_alert.html",
                {
                    "docket_alert": docket_alert,
                    "private": True,
                    "target_state": target_state,
                },
            )
        # If the form is invalid, show the form errors.
        return render(
            request,
            "docket_alert_confirmation.html",
            {
                "docket_alert": docket_alert,
                "form": form,
                "private": True,
                "target_state": target_state,
                "h_captcha_site_key": settings.HCAPTCHA_SITEKEY,
            },
        )

    if request.user.is_authenticated:
        # If the user is logged in, flip the docket alert. No confirmation page
        # required
        set_docket_alert_state(docket_alert, target_state)
        return render(
            request,
            "docket_alert.html",
            {
                "docket_alert": docket_alert,
                "private": True,
                "target_state": target_state,
            },
        )

    # Unauthenticated users need to confirm their action, render the
    # confirmation page
    form = DocketAlertConfirmForm()
    return render(
        request,
        "docket_alert_confirmation.html",
        {
            "docket_alert": docket_alert,
            "form": form,
            "private": True,
            "target_state": target_state,
            "h_captcha_site_key": settings.HCAPTCHA_SITEKEY,
        },
    )


@csrf_exempt
@require_http_methods(["POST"])
@ratelimiter_unsafe_3_per_m
def one_click_docket_alert_unsubscribe(
    request: HttpRequest,
    secret_key: str,
) -> HttpResponse:
    """Unsubscribes a user from docket alerts for a specific docket.

    Args:
        request: The HttpRequest from the client
        secret_key: The secret key for the docket alert

    Returns:
        The HttpResponse to send to the client
    """
    try:
        docket_alert = DocketAlert.objects.get(secret_key=secret_key)
    except DocketAlert.DoesNotExist:
        return HttpResponseNotFound(
            "Your attempt to unsubscribe was unsuccessful."
        )

    set_docket_alert_state(docket_alert, DocketAlert.UNSUBSCRIPTION)

    return HttpResponse("You have been successfully unsubscribed!")
