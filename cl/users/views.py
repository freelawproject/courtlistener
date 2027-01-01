"""Views for account registration, confirmation, and the user's profile pages."""

import logging
from collections import OrderedDict
from datetime import timedelta
from email.utils import parseaddr
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, TypedDict

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.views import PasswordResetView
from django.core.exceptions import SuspiciousOperation, ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, models, transaction
from django.db.models import F
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect
from django.template.defaultfilters import urlencode
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.timezone import localdate, localtime, now
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import (
    sensitive_post_parameters,
    sensitive_variables,
)
from django.views.decorators.http import require_http_methods
from rest_framework.authtoken.models import Token
from rest_framework.renderers import JSONRenderer
from waffle import flag_is_active

from cl.alerts.models import DocketAlert
from cl.api.models import (
    WEBHOOK_EVENT_STATUS,
    ThrottleType,
    WebhookEvent,
    WebhookEventType,
)
from cl.api.utils import (
    double_rate,
    get_all_throttle_overrides,
    get_recent_api_request_count,
    promo_doubling_applies,
)
from cl.api.views import parse_throttle_rate_for_template
from cl.custom_filters.decorators import check_honeypot
from cl.donate.models import NeonMembership
from cl.donate.utils import (
    DONOR_PORTAL_URL,
    FLP_MEMBERSHIP_URL,
    get_membership_upgrade_url,
)
from cl.favorites.forms import NoteForm
from cl.favorites.forms_v2 import NoteForm as NoteFormV2
from cl.favorites.utils import NOTEABLE_MODELS
from cl.lib.auth import filter_by_email
from cl.lib.crypto import generate_activation_key
from cl.lib.ratelimiter import (
    ratelimiter_all_5_per_m,
    ratelimiter_unsafe_10_per_m,
    ratelimiter_unsafe_2000_per_h,
)
from cl.lib.url_utils import get_redirect_or_abort
from cl.lib.utils import resolve_active_tab
from cl.search.es_docket_sources import SOURCE_BY_MODEL, es_uid
from cl.search.models import SEARCH_TYPES, Docket
from cl.sso.flags import sso_enabled
from cl.sso.membership import get_effective_membership
from cl.sso.models import MembershipSource, OrganizationMembership
from cl.stats.metrics import accounts_deleted_total
from cl.users.data_export import (
    build_user_data_export,
    claim_daily_export,
    had_recent_export,
)
from cl.users.forms import (
    CustomPasswordChangeForm,
    CustomPasswordResetForm,
    EmailConfirmationForm,
    OptInConsentForm,
    PasswordConfirmForm,
    ProfileForm,
    UserCreationFormExtended,
    UserForm,
)
from cl.users.models import UserProfile
from cl.users.tasks import (
    create_neon_account,
    notify_existing_account_holder,
    send_new_account_emails,
    update_neon_account,
)
from cl.users.utils import (
    build_alerts_tabs,
    build_docket_alert_rows,
    convert_to_stub_account,
    delete_user_assets,
    emails,
    message_dict,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cl.favorites.models import Note
    from cl.lib.types import AuthenticatedHttpRequest, EmailType, TabItem

logger = logging.getLogger(__name__)


@login_required
@never_cache
def view_alerts(request: HttpRequest) -> HttpResponse:
    """Redirect to the docket alerts page if the user only has docket alerts, otherwise to search alerts."""
    if (
        not request.user.alerts.exists()
        and request.user.docket_alerts.filter(
            alert_type=DocketAlert.SUBSCRIPTION
        ).exists()
    ):
        return redirect("profile_docket_alerts")
    return redirect("profile_search_alerts")


@login_required
@never_cache
def view_search_alerts(request: HttpRequest) -> HttpResponse:
    """Render the user's search alerts, each with its search type."""
    search_alerts = request.user.alerts.all()
    for a in search_alerts:
        # default to 'o' because if there's no 'type' param in the search UI,
        # that's an opinion search.
        a.type = QueryDict(a.query).get("type", SEARCH_TYPES.OPINION)
    return TemplateResponse(
        request,
        "profile/alerts.html",
        {
            "search_alerts": search_alerts,
            "page": "search_alerts",
            "private": True,
            "page_title": "Search Alerts",
            "tabs": build_alerts_tabs(),
        },
    )


@login_required
@never_cache
def view_docket_alerts(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the user's docket subscriptions, sorted by the ``order_by`` parameter.

    Defaults to the most recently triggered alerts first.
    """
    order_by_param = request.GET.get("order_by", "")
    if order_by_param.startswith("-"):
        direction = "-"
        order_name = order_by_param.lstrip("-")
    else:
        direction = ""
        order_name = order_by_param
    name_map = {
        "name": "docket__case_name",
        "court": "docket__court__short_name",
        "hit": "date_last_hit",
        "date_filed": "docket__date_filed",
        "docket_number": "docket__docket_number",
    }
    if not (order_by := name_map.get(order_name)):
        # Set default order
        direction = "-"
        order_name = "hit"
        order_by = name_map[order_name]
    docket_alerts = request.user.docket_alerts.filter(
        alert_type=DocketAlert.SUBSCRIPTION
    ).select_related("docket__court")
    tiebreaker = f"{direction}pk"
    if order_by == "date_last_hit":
        if direction == "-":
            docket_alerts = docket_alerts.order_by(
                F(order_by).desc(nulls_last=True), tiebreaker
            )
        else:
            docket_alerts = docket_alerts.order_by(
                F(order_by).asc(nulls_first=True), tiebreaker
            )
    else:
        docket_alerts = docket_alerts.order_by(
            f"{direction}{order_by}", tiebreaker
        )

    sorting_fields = {
        col: {
            "url_param": f"{'-' if order_name == col and direction == '' else ''}{col}",
            "direction": "down"
            if (order_name == col and direction == "-")
            else "up",
        }
        for col in name_map
    }

    return TemplateResponse(
        request,
        "profile/alerts.html",
        {
            "docket_alerts": docket_alerts,
            "docket_alerts_rows": build_docket_alert_rows(docket_alerts),
            "page": "docket_alerts",
            "private": True,
            "page_title": "Docket Alerts",
            "sorting_fields": sorting_fields,
            "tabs": build_alerts_tabs(),
        },
    )


class NoteRow(TypedDict):
    """One note in a table of the v2 Notes page.

    Attributes:
        name: The note's name.
        url: The noted item's page, or an empty string when it has none.
        details: The values of the columns between Name and Notes, in
            column order. Empty for every tab but Dockets.
        notes: The note's text.
        form: The form the row's note editor renders.
    """

    name: str
    url: str
    details: list[str]
    notes: str
    form: NoteFormV2


class NotesPanel(TypedDict):
    """One tab of the v2 Notes page and the table it shows.

    Attributes:
        key: The tab's key, shared with its TabItem.
        label: The tab's label.
        columns: The table's column headers, as c-flex-table expects them.
        rows: The user's notes of this type.
        search_url: A search limited to the items the notes are attached to.
    """

    key: str
    label: str
    columns: list[dict[str, str]]
    rows: list[NoteRow]
    search_url: str | None


# The tabs of the v2 Notes page in display order: the NOTEABLE_MODELS bucket
# each one shows, its key and its label.
NOTES_TABS = (
    ("Dockets", "dockets", "Dockets"),
    ("Documents", "documents", "Documents"),
    ("Opinions", "opinions", "Opinions"),
    ("Oral Arguments", "oral-arguments", "Oral Arguments"),
)
DOCKET_DETAIL_COLUMNS = ("Last Filing", "Docket Number", "Court")


def build_note_row(note: Note, target: models.Model) -> NoteRow:
    """Build the table row of the v2 Notes page for one note.

    Args:
        note: The note to show.
        target: The object the note is attached to.

    Returns:
        The row, with the docket columns filled in when target is a Docket.
    """
    # Every noteable model has get_absolute_url, but some objects have no
    # page of their own and return an empty string or None.
    url: str = getattr(target, "get_absolute_url", lambda: "")() or ""
    details: list[str] = []
    if isinstance(target, Docket):
        url = f"{url}?order_by=desc"
        details = [
            date_format(target.date_last_filing, "M j, Y")
            if target.date_last_filing
            else "(none)",
            target.docket_number or "",
            target.court.citation_string,
        ]
    return {
        "name": note.name,
        "url": url,
        "details": details,
        "notes": note.notes or "(none)",
        "form": NoteFormV2(instance=note),
    }


def build_note_panels(
    note_forms: Mapping[str, list[tuple[NoteForm, models.Model]]],
    search_urls: Mapping[str, str | None],
) -> list[NotesPanel]:
    """Build the tabs of the v2 Notes page, each with the rows of its table.

    Args:
        note_forms: The user's notes as view_notes groups them, keyed by
            NOTEABLE_MODELS bucket.
        search_urls: The search limited to each bucket's noted items, keyed
            by NOTEABLE_MODELS bucket.

    Returns:
        One panel per entry of NOTES_TABS, in that order. A panel without
        notes has no rows.
    """
    panels: list[NotesPanel] = []
    for bucket, key, label in NOTES_TABS:
        detail_columns = DOCKET_DETAIL_COLUMNS if bucket == "Dockets" else ()
        panels.append(
            {
                "key": key,
                "label": label,
                "columns": [
                    {"label": column}
                    for column in ("Name", *detail_columns, "Notes", "Actions")
                ],
                "rows": [
                    build_note_row(form.instance, target)
                    for form, target in note_forms[bucket]
                ],
                "search_url": search_urls[bucket],
            }
        )
    return panels


@login_required
@never_cache
def view_notes(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show the logged-in user's notes, grouped by the kind of object each is attached to (docket, opinion, oral argument, or RECAP document)."""
    notes = request.user.notes.prefetch_related("content_object").order_by(
        "pk"
    )
    note_forms: OrderedDict[str, list[tuple[NoteForm, models.Model]]] = (
        OrderedDict((label, []) for label in NOTEABLE_MODELS.values())
    )
    for note in notes:
        target = note.content_object
        if target is None:
            continue
        bucket = NOTEABLE_MODELS.get(type(target))
        if bucket is None:
            continue
        # Carried alongside the form so the template can build a link/
        # icon for the noted object.
        note_forms[bucket].append((NoteForm(instance=note), target))
    search_url = reverse("show_results")
    docket_search_url = (
        f"{search_url}?type=r&q=xxx AND docket_id:("
        + " OR ".join(str(target.pk) for _, target in note_forms["Dockets"])
        + ")"
    )
    oral_search_url = (
        f"{search_url}?type=oa&q=xxx AND id:("
        + " OR ".join(
            str(target.pk) for _, target in note_forms["Oral Arguments"]
        )
        + ")"
    )
    # The ES id field holds RECAP pks only; other sources' documents are
    # matched by their uid (e.g. "scotus_123").
    ids: list[str] = []
    uids: list[str] = []
    for _, d in note_forms["Documents"]:
        # Documents from sources that aren't indexed yet (e.g. Texas) are
        # left out: their pks would match unrelated RECAP documents by id.
        if type(d) not in SOURCE_BY_MODEL:
            continue
        if uid := es_uid(type(d), d.pk):
            uids.append(uid)
        else:
            ids.append(str(d.pk))
    id_query = f"id:({' OR '.join(ids)})"
    uid_query = f"uid:({' OR '.join(uids)})"
    # ES rejects an empty "id:()" or "uid:()", so each is only added when
    # it has values, and there's no link when no document is searchable.
    recap_search_url: str | None = None
    if ids or uids:
        if ids and uids:
            document_query = f"({id_query} OR {uid_query})"
        else:
            document_query = id_query if ids else uid_query
        recap_search_url = f"{search_url}?type=r&q=xxx AND {document_query}"
    opinion_search_url = (
        f"{search_url}?q=xxx AND cluster_id:("
        + " OR ".join(str(target.pk) for _, target in note_forms["Opinions"])
        + ")&stat_Precedential=on&stat_Non-Precedential=on&stat_Errata=on&stat_Separate%20Opinion=on&stat_In-chambers=on&stat_Relating-to%20orders=on&stat_Unknown%20Status=on"
    )
    context: dict[str, Any] = {
        "private": True,
        "note_forms": note_forms,
        "blank_note_form": NoteForm(),
        "docket_search_url": docket_search_url,
        "oral_search_url": oral_search_url,
        "recap_search_url": recap_search_url,
        "opinion_search_url": opinion_search_url,
    }
    if flag_is_active(request, "use_new_design"):
        note_panels = build_note_panels(
            note_forms,
            {
                "Dockets": docket_search_url,
                "Documents": recap_search_url,
                "Opinions": opinion_search_url,
                "Oral Arguments": oral_search_url,
            },
        )
        tabs: list[TabItem] = [
            {
                "key": panel["key"],
                "label": panel["label"],
                "count": len(panel["rows"]),
            }
            for panel in note_panels
        ]
        context.update(
            {
                "note_panels": note_panels,
                "tabs": tabs,
                "active_tab": resolve_active_tab(tabs, request.GET.get("tab")),
            }
        )
    return TemplateResponse(request, "profile/notes.html", context)


class MembershipDetail(TypedDict):
    """One labelled row in the membership details list."""

    label: str
    value: str


def build_membership_details(
    membership: NeonMembership,
) -> list[MembershipDetail]:
    """Build the Level / Term / Payment / Status rows of the Membership page.

    Values are display-ready. The term end is a ``<time>`` element showing the
    time in the site's time zone, which ``base.js`` rewrites in the
    visitor's own time zone. Status comes last, preceded by Payment for
    inactive memberships, where it usually explains why. An active
    membership's term always "ends". An inactive one can still have an end
    date in the future (e.g., a declined renewal payment), so its term row says
    "ended" only once the date has passed.
    """
    is_active = membership.is_active
    details: list[MembershipDetail] = [
        {"label": "Level", "value": membership.get_level_display()}
    ]
    if termination_date := membership.termination_date:
        term_ended = not is_active and (
            localdate(termination_date) < localdate()
        )
        details.append(
            {
                "label": "Term ended" if term_ended else "Term ends",
                "value": format_html(
                    '<time data-local-time datetime="{}">{}</time>',
                    termination_date.isoformat(),
                    date_format(
                        localtime(termination_date), r"F j, Y \a\t g:i A T"
                    ),
                ),
            }
        )
    if not is_active:
        details.append(
            {
                "label": "Payment",
                "value": membership.get_payment_status_display(),
            }
        )
    details.append(
        {"label": "Status", "value": "Active" if is_active else "Inactive"}
    )
    return details


@login_required
@never_cache
def view_membership(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show the user's membership level and status, and how to manage it.

    The membership may exist but be inactive (e.g., a failed payment or an
    ended term), so the template checks ``membership.is_active`` rather than
    only whether a membership exists.
    """
    membership = NeonMembership.objects.filter(user=request.user).first()
    return TemplateResponse(
        request,
        "profile/membership.html",
        {
            "page": "profile_your_support",
            "private": True,
            "membership": membership,
            "details": (
                build_membership_details(membership) if membership else []
            ),
            "upgrade_url": (
                get_membership_upgrade_url(membership) if membership else ""
            ),
            "membership_url": FLP_MEMBERSHIP_URL,
            "donor_portal_url": DONOR_PORTAL_URL,
        },
    )


@login_required
@never_cache
def view_api(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the API documentation tab of the user's API page."""
    return TemplateResponse(
        request,
        "profile/api.html",
        {
            "private": True,
            "page": "api_info",
            "page_title": "API Documentation",
        },
    )


@login_required
@never_cache
def view_api_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the API token tab of the user's API page."""
    return TemplateResponse(
        request,
        "profile/api.html",
        {"private": True, "page": "api_token", "page_title": "API Token"},
    )


@sensitive_post_parameters("password")
@login_required
@never_cache
@ratelimiter_unsafe_10_per_m
@ratelimiter_unsafe_2000_per_h
def reset_api_token(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Replace the user's API token after they confirm their password.

    Shows the confirmation form with the user's API request count from the
    last five minutes, and redirects to the token page after a reset.
    """
    if request.method == "POST":
        reset_form = PasswordConfirmForm(request, request.POST)
        if reset_form.is_valid():
            with transaction.atomic():
                Token.objects.filter(user=request.user).delete()
                Token.objects.create(user=request.user)
            messages.success(
                request,
                "Your API token has been reset. Update any scripts or "
                "services that use the old token.",
            )
            return HttpResponseRedirect(reverse("view_api_token"))
    else:
        reset_form = PasswordConfirmForm(request=request)
    return TemplateResponse(
        request,
        "profile/api_token_reset.html",
        {
            "reset_form": reset_form,
            "recent_api_count": get_recent_api_request_count(
                request.user, window_seconds=5 * 60
            ),
            "page": "api_token",
            "page_title": "Reset API Token",
            "private": True,
        },
    )


@login_required
@never_cache
def view_api_usage(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the API usage tab with the user's effective API rate limits.

    Blocking rates (``0/...``) are left out.
    """
    overrides = get_all_throttle_overrides(ThrottleType.API)
    user_rates = overrides.get(request.user.username) or []
    if not user_rates:
        raw_default = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["user"]
        user_rates = (
            [raw_default]
            if isinstance(raw_default, str)
            else list(raw_default)
        )
    # Reflect the membership-promotion x2 boost so the displayed limits match
    # what the throttle actually enforces.
    if promo_doubling_applies(request.user):
        user_rates = [double_rate(r) for r in user_rates]
    # Drop "0/..." rates — those mean blocked, not a throughput limit.
    throttle_rates = [
        parsed
        for r in user_rates
        if not r.startswith("0/")
        and (parsed := parse_throttle_rate_for_template(r)) is not None
    ]

    return TemplateResponse(
        request,
        "profile/api.html",
        {
            "private": True,
            "page": "api_usage",
            "page_title": "API Usage",
            "throttle_rates": throttle_rates,
        },
    )


@sensitive_variables(
    # Contains password info
    "user_cd",
    # Contains activation key
    "email",
)
@login_required
@never_cache
def view_settings(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show and save the user's account and profile settings.

    Changing the email address unconfirms the account, emails both the new
    and old addresses, and logs the user out. Outside development, saving
    also queues a Neon account update or creation.
    """
    old_email = request.user.email  # this line has to be at the top to work.
    user = request.user
    up = user.profile
    user_form = UserForm(request.POST or None, instance=user)
    profile_form = ProfileForm(request.POST or None, instance=up)
    if profile_form.is_valid() and user_form.is_valid():
        user_cd = user_form.cleaned_data
        new_email = user_cd["email"]
        changed_email = old_email != new_email
        if changed_email:
            # Email was changed.
            up.activation_key = generate_activation_key()
            up.key_expires = now() + timedelta(5)
            up.email_confirmed = False

            # Send an email to the new and old addresses. New for verification;
            # old for notification of the change.
            email: EmailType = emails["email_changed_successfully"]
            send_mail(
                email["subject"],
                email["body"] % (user.username, up.activation_key),
                email["from_email"],
                [new_email],
            )
            email: EmailType = emails["notify_old_address"]
            send_mail(
                email["subject"],
                email["body"] % (user.username, old_email, new_email),
                email["from_email"],
                [old_email],
            )
            msg = message_dict["email_changed_successfully"]
            messages.add_message(request, msg["level"], msg["message"])
            logout(request)
        else:
            # if the email wasn't changed, simply inform of success.
            msg = message_dict["settings_changed_successfully"]
            messages.add_message(request, msg["level"], msg["message"])

        # New email address and changes above are saved here.
        profile_form.save()
        user_form.save()

        if not settings.DEVELOPMENT:
            if up.neon_account_id:
                update_neon_account.delay(user.pk)
            else:
                create_neon_account.delay(user.pk)

        return HttpResponseRedirect(reverse("view_settings"))

    effective = get_effective_membership(user)
    return TemplateResponse(
        request,
        "profile/settings.html",
        {
            "profile_form": profile_form,
            "user_form": user_form,
            "sso_memberships": (
                OrganizationMembership.objects.filter(
                    user=user, source=MembershipSource.SSO
                ).select_related("organization")
                if sso_enabled()
                else []
            ),
            # Only this organization's banner says it supplies the benefits.
            "benefits_organization": effective.organization
            if effective
            else None,
            "page": "profile_settings",
            "private": True,
        },
    )


@login_required
def view_user_id(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the user's CourtListener ID."""
    user = request.user
    return TemplateResponse(
        request,
        "profile/cl_id.html",
        {"user_id": user.pk, "private": True},
    )


@sensitive_post_parameters("password")
@login_required
@ratelimiter_unsafe_10_per_m
@ratelimiter_unsafe_2000_per_h
def delete_account(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Delete the user's account after they confirm their password.

    Emails a deletion notice, deletes the user's assets, converts the
    account to a stub, records the deletion in the log by user id, and logs
    the user out.
    """
    non_deleted_map_count = request.user.scotus_maps.filter(
        deleted=False
    ).count()
    if request.method == "POST":
        delete_form = PasswordConfirmForm(request, request.POST)
        if delete_form.is_valid():
            email: EmailType = emails["account_deleted"]
            # Build the notice now, while the user still has their real
            # username.
            body = email["body"] % request.user
            with transaction.atomic():
                delete_user_assets(request.user)
                user = convert_to_stub_account(request.user)
            logger.info(
                "Account deletion: type=%s user_id=%s date=%s",
                "standard",
                user.pk,
                now().isoformat(timespec="seconds"),
            )
            # The account is already deleted, so a failed notice must not
            # turn into an error page or skip the logout below.
            try:
                send_mail(
                    email["subject"],
                    body,
                    email["from_email"],
                    email["to"],
                )
            except Exception:
                logger.exception(
                    "Failed to send account deletion notice for user %s",
                    user.pk,
                )
            accounts_deleted_total.inc()
            update_session_auth_hash(request, user)
            logout(request)
            return HttpResponseRedirect(reverse("delete_profile_done"))

    else:
        delete_form = PasswordConfirmForm(request=request)
    return TemplateResponse(
        request,
        "profile/delete.html",
        {
            "non_deleted_map_count": non_deleted_map_count,
            "delete_form": delete_form,
            "page": "profile_settings",
            "private": True,
        },
    )


async def delete_profile_done(request: HttpRequest) -> HttpResponse:
    """Render the page confirming the account was deleted."""
    return TemplateResponse(request, "profile/deleted.html", {"private": True})


@sensitive_post_parameters("password")
@never_cache
@login_required
@ratelimiter_unsafe_10_per_m
@ratelimiter_unsafe_2000_per_h
@sensitive_variables()
def take_out(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Show the data export page, and download the export on POST.

    The user must confirm their password, and gets one export every 24
    hours. The export is built in memory during the request, which is fine
    for the small amount of data a typical account holds.
    """
    is_post = request.method == "POST"
    form = PasswordConfirmForm(request, request.POST if is_post else None)
    if not is_post or not form.is_valid():
        return TemplateResponse(
            request, "profile/take_out.html", {"form": form, "private": True}
        )

    # Check the limit first so a refused request skips building the export,
    # but claim the day only once the export is ready, so an error while
    # building it doesn't stop the user from trying again. The claim is the
    # atomic step; the check is a shortcut.
    if not had_recent_export(request.user):
        response = JsonResponse(
            build_user_data_export(request.user),
            json_dumps_params={"indent": 2},
        )
        if claim_daily_export(request.user):
            filename = f"courtlistener-data-{now():%Y-%m-%d}.json"
            response["Content-Disposition"] = (
                f'attachment; filename="{filename}"'
            )
            return response

    form.add_error(
        None,
        "You can download your data once every 24 hours. Please try again "
        "24 hours after your last download.",
    )
    return TemplateResponse(
        request,
        "profile/take_out.html",
        {"form": form, "private": True},
        status=HTTPStatus.TOO_MANY_REQUESTS,
    )


@sensitive_post_parameters("password1", "password2")
@ratelimiter_unsafe_10_per_m
@ratelimiter_unsafe_2000_per_h
@sensitive_variables(
    # Contains password info
    "cd",
    # Contains activation key
    "email",
)
@check_honeypot(field_name="skip_me_if_alive")
@never_cache
def register(request: HttpRequest) -> HttpResponse:
    """Allow only an anonymous user to register."""
    redirect_to = get_redirect_or_abort(request, "next")
    # Every successful-looking outcome below, including a refused duplicate,
    # must produce this exact redirect. Anything that differs between the
    # outcomes tells an observer whether the address already had an account.
    # The address is stripped to match what the form's EmailField cleans, so
    # the URL is what register_success expects to validate.
    email = request.POST.get("email", "").strip()
    success_url = (
        reverse("register_success")
        + f"?next={urlencode(redirect_to)}&email={urlencode(email)}"
    )
    if request.user.is_anonymous:
        if request.method == "POST":
            # Use the same stripped address the form will clean, so a
            # stub found here is the same account the form's duplicate
            # check sees, and vice versa. Emails aren't unique, so more than
            # one stub can hold the address. Prefer an active stub (a donor
            # or Neon member) over a deleted account's inactive one, so the
            # membership comes with the claim; then claim the most recent.
            stub_account = (
                filter_by_email(
                    User.objects.filter(profile__stub_account=True), email
                )
                .order_by("-is_active", "-date_joined")
                .first()
            )

            if stub_account:
                form = UserCreationFormExtended(
                    request.POST, instance=stub_account
                )
            else:
                form = UserCreationFormExtended(request.POST)

            consent_form = OptInConsentForm(request.POST)
            if form.is_valid() and consent_form.is_valid():
                cd = form.cleaned_data
                if form.email_taken:
                    # Somebody already holds this address. Create nothing, and
                    # tell only the address owner, by email, which nobody else
                    # can read. Mail goes through the same async path as the
                    # real signup so the response takes the same shape.
                    #
                    # The real signup below also hashes the password when it
                    # creates the user, and that hash dwarfs everything else
                    # in the request. Hash here too, so the response time
                    # doesn't say which path ran. This is Django's own idiom,
                    # from ModelBackend.authenticate(); the User is never
                    # saved, so there is no stored password to validate.
                    # nosemgrep: python.django.security.audit.unvalidated-password.unvalidated-password
                    User().set_password(cd["password1"])
                    notify_existing_account_holder.delay(cd["email"])
                    return HttpResponseRedirect(success_url)

                try:
                    # Create the user and profile together, so a failure
                    # can't leave a user without a profile, who can't log in.
                    with transaction.atomic():
                        if not stub_account:
                            # make a new user that is active, but has not
                            # confirmed their email address
                            user = User.objects.create_user(
                                cd["username"], cd["email"], cd["password1"]
                            )
                            up = UserProfile(user=user)
                        else:
                            # Upgrade the stub account to make it a regular
                            # account.
                            user = stub_account
                            user.set_password(cd["password1"])
                            user.username = cd["username"]
                            user.is_active = True
                            up = stub_account.profile
                            up.stub_account = False

                        if cd["first_name"]:
                            user.first_name = cd["first_name"]
                        if cd["last_name"]:
                            user.last_name = cd["last_name"]
                        user.save()

                        # Build and assign the activation key
                        up.activation_key = generate_activation_key()
                        up.key_expires = now() + timedelta(days=5)
                        up.save()

                except IntegrityError as e:
                    # Redirect to success if user already exists
                    try:
                        User.objects.get(username=cd["username"])
                        return HttpResponseRedirect(success_url)

                    # Else, display generic error message and rerender form
                    except User.DoesNotExist:
                        logger.exception(
                            "Unexpected IntegrityError during registration: user does not exist after IntegrityError. Original error: %s",
                            str(e),
                        )

                        form.add_error(
                            "username",
                            "An error occurred during registration. Please try again.",
                        )
                        return TemplateResponse(
                            request,
                            "register/register.html",
                            {
                                "form": form,
                                "consent_form": consent_form,
                                "private": False,
                            },
                        )

                # Only reached if user creation succeeded
                send_new_account_emails.delay(user.pk)
                return HttpResponseRedirect(success_url)
        else:
            form = UserCreationFormExtended()
            consent_form = OptInConsentForm()
        return TemplateResponse(
            request,
            "register/register.html",
            {"form": form, "consent_form": consent_form, "private": False},
        )
    # The user is already logged in. Direct them to their settings page as
    # a logical fallback
    return HttpResponseRedirect(reverse("view_settings"))


@never_cache
def register_success(request: HttpRequest) -> HttpResponse:
    """Tell the user they have been registered and allow them to continue where they left off."""
    redirect_to = get_redirect_or_abort(request, "next")
    email = request.GET.get("email", "")
    if email:
        try:
            validate_email(email)
        except ValidationError:
            raise SuspiciousOperation("Invalid Email address")

    default_from = parseaddr(settings.DEFAULT_FROM_EMAIL)[1]
    return TemplateResponse(
        request,
        "register/registration_complete.html",
        {
            "redirect_to": redirect_to,
            "email": email,
            "default_from": default_from,
            "private": True,
        },
    )


@ratelimiter_all_5_per_m
@sensitive_variables("activation_key")
@never_cache
def confirm_email(request, activation_key):
    """Confirms email addresses for a user and sends an email to the admins.

    Checks if a hash in a confirmation link is valid, and if so sets the user's
    email address as valid.

    Confirmation only happens on POST. A GET renders a page with a button, so
    that mail scanners and link prefetchers that follow links in emails can't
    consume the single-use key before the human clicks it.

    Rate limited per IP (GHSA-638g-xf9h-6qcg) since this view has no other
    protection against brute-forcing activation_key. The limit allows several
    requests a minute because one confirmation takes a GET and a POST, and
    users reload and scanners prefetch.
    """
    ups = UserProfile.objects.filter(activation_key=activation_key)
    if not len(ups):
        return TemplateResponse(
            request,
            "register/confirm.html",
            {"invalid": True, "private": True},
        )

    confirmed_accounts_count = 0
    expired_key_count = 0
    for up in ups:
        if up.email_confirmed:
            confirmed_accounts_count += 1
        if up.key_expires is None:
            raise TypeError("Found user with key with no expiration")
        if up.key_expires < now():
            expired_key_count += 1

    if confirmed_accounts_count == len(ups):
        # All the accounts were already confirmed.
        return TemplateResponse(
            request,
            "register/confirm.html",
            {"already_confirmed": True, "private": True},
        )

    if expired_key_count > 0:
        return TemplateResponse(
            request,
            "register/confirm.html",
            {"expired": True, "private": True},
        )

    if request.method != "POST":
        # Valid key, but don't change anything on a GET. Ask the human to
        # confirm.
        return TemplateResponse(
            request,
            "register/confirm.html",
            {"needs_confirmation": True, "private": True},
        )

    # Tests pass; Save the profile
    for up in ups:
        up.email_confirmed = True
        # Invalidate the key so it's single-use (GHSA-638g-xf9h-6qcg): once
        # spent, it shouldn't still work as a lookup value if it ever leaks
        # (server logs, browser history, a referrer header) or gets reused.
        up.activation_key = ""
        up.save()
        if not settings.DEVELOPMENT:
            if up.neon_account_id:
                update_neon_account.delay(up.user.pk)
            else:
                create_neon_account.delay(up.user.pk)

    return TemplateResponse(
        request, "register/confirm.html", {"success": True, "private": True}
    )


@ratelimiter_unsafe_10_per_m
@ratelimiter_unsafe_2000_per_h
@sensitive_variables(
    "activation_key",
    # Contains activation key
    "email",
)
@check_honeypot(field_name="skip_me_if_alive")
def request_email_confirmation(request: HttpRequest) -> HttpResponse:
    """Send an email confirmation email."""
    if request.method == "POST":
        form = EmailConfirmationForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            users = filter_by_email(User.objects.all(), cd["email"])
            if not len(users):
                # Normally, we'd throw an error here, but instead we pretend it
                # was a success. Meanwhile, we send an email saying that a
                # request was made, but we don't have an account with that
                # email address.
                email: EmailType = emails["no_account_found"]
                message = email["body"] % (
                    "email confirmation",
                    reverse("register"),
                )
                send_mail(
                    email["subject"],
                    message,
                    email["from_email"],
                    [cd["email"]],
                )
                return HttpResponseRedirect(reverse("email_confirm_success"))

            key_expires = now() + timedelta(days=5)
            email: EmailType = emails["confirm_existing_account"]

            for user in users:
                # Generate one activation key per user. This prevents an
                # attacker from creating and gaining access to an account in
                # between when a victim creates their account and when they
                # confirm it. See: https://github.com/freelawproject/courtlistener-ghsa-638g-xf9h-6qcg/pull/1
                activation_key = generate_activation_key()

                # associate it with the user's accounts.
                up = user.profile
                up.activation_key = activation_key
                up.key_expires = key_expires
                up.save()

                send_mail(
                    email["subject"],
                    email["body"] % activation_key,
                    email["from_email"],
                    [user.email],
                )
            return HttpResponseRedirect(reverse("email_confirm_success"))
    else:
        form = EmailConfirmationForm()
    return TemplateResponse(
        request,
        "register/request_email_confirmation.html",
        {"private": True, "form": form},
    )


@never_cache
def email_confirm_success(request: HttpRequest) -> HttpResponse:
    """Render the page confirming an email confirmation link was requested."""
    return TemplateResponse(
        request,
        "register/request_email_confirmation_success.html",
        {"private": False},
    )


@sensitive_post_parameters("old_password", "new_password1", "new_password2")
# Saving the user can fail with the new password or its hash in local variables.
@sensitive_variables()
@login_required
@never_cache
@ratelimiter_unsafe_10_per_m
@ratelimiter_unsafe_2000_per_h
def password_change(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Change the user's password, keeping them logged in.

    Accounts made through SSO have no password to change, so they're sent to
    their settings instead.
    """
    if not request.user.has_usable_password():
        return HttpResponseRedirect(reverse("view_settings"))
    if request.method == "POST":
        form = CustomPasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            form.save()
            msg = message_dict["pwd_changed_successfully"]
            messages.add_message(request, msg["level"], msg["message"])
            update_session_auth_hash(request, form.user)
            return HttpResponseRedirect(reverse("password_change"))
    else:
        form = CustomPasswordChangeForm(user=request.user)
    return TemplateResponse(
        request,
        "profile/password_form.html",
        {"form": form, "page": "profile_password", "private": False},
    )


@login_required
@never_cache
def view_webhooks(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the webhooks page."""
    return TemplateResponse(
        request,
        "profile/webhooks.html",
        {
            "private": True,
            "page": "api_webhooks",
            "sub_page": "webhooks",
        },
    )


@login_required
@never_cache
def view_webhook_logs(
    request: AuthenticatedHttpRequest,
    route_prefix: str,
) -> HttpResponse:
    """Render the webhooks logs page."""
    page_title = "Webhook Logs"
    sub_page = "logs"
    debug = False
    if route_prefix == "test-logs":
        page_title = "Webhook Test Logs"
        sub_page = "test_logs"
        debug = True

    return TemplateResponse(
        request,
        "profile/webhooks_logs.html",
        {
            "private": True,
            "page": "api_webhooks",
            "page_title": page_title,
            "sub_page": sub_page,
            "debug": debug,
            "event_types": WebhookEventType,
            "event_statuses": WEBHOOK_EVENT_STATUS.STATUS,
        },
    )


@login_required
@never_cache
def view_webhook_logs_detail(
    request: AuthenticatedHttpRequest, pk: int
) -> HttpResponse:
    """Render the webhook event detail page."""
    webhook_event = get_object_or_404(
        WebhookEvent, webhook__user=request.user, pk=pk
    )
    renderer = JSONRenderer()
    json_content = renderer.render(
        webhook_event.content,
        accepted_media_type="application/json; indent=2;",
    ).decode()
    sub_page = "logs"
    if webhook_event.debug:
        sub_page = "test_logs"

    return TemplateResponse(
        request,
        "includes/webhook-event-detail.html",
        {
            "private": True,
            "page": "api_webhooks",
            "sub_page": sub_page,
            "webhook_event": webhook_event,
            "json_content": json_content,
        },
    )


@login_required
@require_http_methods(["POST"])
def toggle_recap_email_auto_subscription(
    request: AuthenticatedHttpRequest,
) -> HttpResponse:
    """Toggle the user's setting to auto-subscribe to recap.email cases."""
    if request.user.is_anonymous:
        return HttpResponse("Please log in to continue.")

    user = request.user
    if request.POST["current_toggle_status"] == "True":
        UserProfile.objects.filter(user=user).update(auto_subscribe=False)
        msg = "Auto-subscribe to @recap.email cases is now disabled"
    else:
        UserProfile.objects.filter(user=user).update(auto_subscribe=True)
        msg = "Auto-subscribe to @recap.email cases is now enabled"
    return HttpResponse(msg)


@login_required
@never_cache
def view_recap_email(request: AuthenticatedHttpRequest) -> HttpResponse:
    """Render the user's RECAP email page with their auto-subscribe setting."""
    auto_subscribe = request.user.profile.auto_subscribe
    return TemplateResponse(
        request,
        "profile/recap_email.html",
        {
            "private": True,
            "page": "profile_recap",
            "auto_subscribe": auto_subscribe,
        },
    )


@method_decorator(ratelimiter_unsafe_10_per_m, name="post")
@method_decorator(ratelimiter_unsafe_2000_per_h, name="post")
class RateLimitedPasswordResetView(PasswordResetView):
    """Custom Password reset view with rate limiting."""

    template_name = "register/password_reset_form.html"
    email_template_name = "register/password_reset_email.html"
    form_class = CustomPasswordResetForm


class SafeRedirectLoginView(auth_views.LoginView):
    """Custom LoginView that validates and sanitizes the redirect URL after a successful login.

    This view inherits from Django's built-in LoginView but adds an extra layer
    of security by ensuring the redirect URL submitted by the login form is safe
    It prevents potential open redirect vulnerabilities.
    """

    def get_redirect_url(self):
        """Return the user-originating redirect URL if it's safe. otherwise falls back to the default.

        This method ensures users cannot be redirected to malicious URLs after
        logging in, even if they attempt to provide one.
        """
        return get_redirect_or_abort(self.request, self.redirect_field_name)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Add ``sso_enabled`` so the page only links to SSO while it's on."""
        return super().get_context_data(sso_enabled=sso_enabled(), **kwargs)
