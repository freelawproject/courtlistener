"""Helpers for stub accounts, deleting users' data, account emails, and the profile pages' display data."""

from collections.abc import Iterable
from typing import TypedDict

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import transaction
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.timezone import localtime
from rest_framework.authtoken.models import Token

from cl.alerts.models import Alert, AlertEvent, DocketAlert, DocketAlertEvent
from cl.api.models import (
    APIThrottleEvent,
    WebhookHistoryEvent,
)
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.favorites.models import (
    DocketTagEvent,
    NoteEvent,
    PrayerEvent,
    UserTagEvent,
)
from cl.lib.crypto import md5
from cl.lib.decorators import tiered_cache
from cl.lib.types import EmailType, TabItem
from cl.search.models import SEARCH_TYPES
from cl.users.models import (
    UserGroupsEvent,
    UserPermissionsEvent,
    UserProfile,
    UserProfileBarMembershipEvent,
    UserProfileEvent,
    UserProxyEvent,
)


def create_stub_account(
    user_data: dict[str, str],
    profile_data: dict[str, str],
) -> tuple[User, UserProfile]:
    """Create a minimal user account in CL.

    This can be helpful when receiving anonymous donations, payments from
    external applications like XERO, etc.

    Args:
        user_data: Generally cleaned data from a cl.users.forms.UserForm
        profile_data: Generally cleaned data from a
            cl.users.forms.ProfileForm

    Returns:
        A tuple of a User and UserProfile objects
    """
    with transaction.atomic():
        email = user_data["email"]
        new_user = User.objects.create_user(
            # Use a hash of the email address to reduce the odds of somebody
            # wanting to create an account that already exists. We'll change
            # this to good values later, when/if the stub account is upgraded
            # to a real account with a real username.
            md5(email),
            email,
            first_name=user_data["first_name"],
            last_name=user_data["last_name"],
        )

        # Associate a profile
        profile = UserProfile.objects.create(
            user=new_user,
            stub_account=True,
            address1=profile_data["address1"],
            address2=profile_data.get("address2"),
            city=profile_data["city"],
            state=profile_data["state"],
            zip_code=profile_data["zip_code"],
        )
    return new_user, profile


def convert_to_stub_account(user: User) -> User:
    """Set all fields to as blank as possible.

    Args:
        user: The user to operate on.

    Returns:
        The new user object.
    """
    user.first_name = "Deleted"
    user.last_name = ""
    user.is_active = False
    user.username = md5(user.email)
    user.set_unusable_password()
    user.save()

    profile = user.profile
    profile.address1 = None
    profile.address2 = None
    profile.city = None
    profile.employer = None
    profile.state = None
    profile.stub_account = True
    profile.email_confirmed = False
    profile.zip_code = None
    profile.save()

    profile.barmembership.clear()

    # Blanking the fields above writes the user's prior values (real name,
    # address, employer, etc.) into the pghistory event tables — UserProxy
    # stores the old row on update. Purge that history here, after the final
    # write, so we don't retain the PII we just tried to remove. This must
    # run after the blanking, not in delete_user_assets, which executes first.
    UserProfileEvent.objects.filter(user_id=user.pk).delete()
    UserProxyEvent.objects.filter(pgh_obj_id=user.pk).delete()
    UserProfileBarMembershipEvent.objects.filter(
        userprofile_id=profile.pk
    ).delete()

    return user


def delete_user_assets(user: User) -> None:
    """Delete any associated data from a user account and profile.

    This removes the user's live assets (alerts, notes, prayers, API
    credentials, etc.) and then purges the pghistory event rows that reference
    them, so the deletion itself leaves no trace in the history tables. The
    user and profile rows are not deleted here; `convert_to_stub_account`
    blanks those afterwards.

    Args:
        user: The user whose assets should be deleted.
    """
    # Store user_tags before deleting the user-related objects.
    user_tags = user.user_tags.all()
    user_tags_ids = [user_tag.pk for user_tag in user_tags]

    user.alerts.all().delete()
    user.api_throttles.all().delete()
    user.docket_alerts.all().delete()
    user.emails.all().delete()
    user.events.all().delete()
    user.notes.all().delete()
    user.prayers.all().delete()
    user.scotus_maps.all().delete()
    user.search_queries.all().delete()
    Token.objects.filter(user=user).delete()
    user_tags.delete()
    user.webhooks.all().delete()
    # Donations are financial records we need to keep, so disable the
    # recurring ones rather than deleting them.
    user.monthly_donations.all().update(enabled=False)

    # After deleting user-related objects, nuke history objects related to the
    # user so that events generated due to delete() are also removed.
    AlertEvent.objects.filter(user_id=user.pk).delete()
    APIThrottleEvent.objects.filter(user_id=user.pk).delete()
    DocketAlertEvent.objects.filter(user_id=user.pk).delete()
    DocketTagEvent.objects.filter(tag__id__in=user_tags_ids).delete()
    NoteEvent.objects.filter(user_id=user.pk).delete()
    PrayerEvent.objects.filter(user_id=user.pk).delete()
    UserGroupsEvent.objects.filter(user_id=user.pk).delete()
    UserPermissionsEvent.objects.filter(user_id=user.pk).delete()
    UserTagEvent.objects.filter(user_id=user.pk).delete()
    WebhookHistoryEvent.objects.filter(user_id=user.pk).delete()


emails: dict[str, EmailType] = {
    "account_deleted": {
        "subject": "User deleted their account on CourtListener!",
        "body": "Sad day indeed. Somebody deleted their account completely, "
        "blowing it to smithereens. The user that deleted their "
        "account was: \n\n"
        " - %s\n\n"
        "Can't keep 'em all, I suppose.\n\n",
        "from_email": settings.DEFAULT_FROM_EMAIL,
        "to": [a[1] for a in settings.MANAGERS],
    },
    "email_changed_successfully": {
        "subject": "Email changed successfully on CourtListener",
        "body": "Hello %s,\n\n"
        "You have successfully changed your email address at "
        "CourtListener. Please confirm this change by clicking the "
        "following link within five days:\n\n"
        "  https://www.courtlistener.com/email/confirm/%s\n\n"
        "Thanks for using our site,\n\n"
        "The Free Law Project Team\n\n"
        "------------------\n"
        "For questions or comments, please see our contact page, "
        "https://www.courtlistener.com/contact/.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "notify_old_address": {
        "subject": "This email address is no longer in use on CourtListener",
        "body": "Hello %s,\n\n"
        "A moment ago somebody, hopefully you, changed the email address on "
        "your CourtListener account. Previously, it used:\n\n"
        "    %s\n\n"
        "But now it is set to:\n\n"
        "    %s\n\n"
        "If you made this change, no action is needed. If you did not make "
        "this change, please get in touch with us as soon as possible by "
        "sending a message to:\n\n"
        "    security@free.law\n\n"
        "Thanks for using our site,\n\n"
        "The Free Law Project Team\n\n",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "confirm_your_new_account": {
        "subject": "Confirm your account on CourtListener.com",
        "body": "Hello, %s, and thanks for signing up for an account on "
        "CourtListener.com.\n\n"
        "To send you emails, we need you to activate your account with "
        "CourtListener. To activate your account, click this link "
        "within five days:\n\n"
        "    https://www.courtlistener.com/email/confirm/%s/\n\n"
        "We're always adding features and listening to your requests. "
        "To join the conversation:\n\n"
        " - Sign up for the Free Law Project newsletter: https://donate.free.law/np/clients/freelawproject/subscribe.jsp?subscription=9\n"
        " - Follow Free Law project on BlueSky: https://bsky.app/profile/free.law\n"
        " - Check our blog for the latest news and updates: https://free.law/blog/\n\n"
        "Thanks for using CourtListener and joining our community,\n\n"
        "The Free Law Project Team\n\n"
        "-------------------\n"
        "For questions or comments, please see our contact page, "
        "https://www.courtlistener.com/contact/.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "confirm_existing_account": {
        "subject": "Confirm your account on CourtListener.com",
        "body": "Hello,\n\n"
        "Somebody, probably you, has asked that we send an email "
        "confirmation link to this address.\n\n"
        "If this was you, please confirm your email address by "
        "clicking the following link within five days:\n\n"
        "https://www.courtlistener.com/email/confirm/%s\n\n"
        "If this was not you, you can disregard this email.\n\n"
        "Thanks for using our site,\n"
        "The Free Law Project Team\n\n"
        "-------\n"
        "For questions or comments, please visit our contact page, "
        "https://www.courtlistener.com/contact/\n"
        "We're always happy to hear from you.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "reset_needs_confirmation": {
        "subject": "Confirm your email address to reset your CourtListener "
        "password",
        "body": "Hello,\n\n"
        ""
        "Somebody — probably you — has asked that we send password reset "
        "instructions to this address. We do have an account using this "
        "address, but the address has never been confirmed, so we can't "
        "send a reset link to it yet.\n\n"
        ""
        "Confirming an address is how we know the account belongs to "
        "whoever reads this inbox. Until that happens, anybody could point "
        "an account at your address, so we don't send reset links to "
        "unconfirmed addresses. To confirm yours, visit:\n\n"
        ""
        "    https://www.courtlistener.com%s\n\n"
        ""
        "Once it's confirmed you'll be able to reset your password and "
        "sign in as usual.\n\n"
        ""
        "If this was not you, you can ignore this email. Nothing about the "
        "account has changed.\n\n"
        ""
        "Thanks for using our site,\n\n"
        "The Free Law Project Team\n\n"
        "------------------\n"
        "For questions or comments, please see our contact page, "
        "https://www.courtlistener.com/contact/.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    # Used both when people want to confirm an email address and when they
    # want to reset their password, with one small tweak in the wording.
    "no_account_found": {
        "subject": "Password reset and username information on "
        "CourtListener.com",
        "body": "Hello,\n\n"
        ""
        "Somebody — probably you — has asked that we send %s "
        "instructions to this address. If this was you, "
        "we regret to inform you that we do not have an account with "
        "this email address. This sometimes happens when people "
        "have have typos in their email address when they sign up or "
        "change their email address.\n\n"
        ""
        "If you think that may have happened to you, the solution is "
        "to simply create a new account using your email address:\n\n"
        ""
        "    https://www.courtlistener.com%s\n\n"
        ""
        "That usually will fix the problem.\n\n"
        ""
        "If this was not you, you can ignore this email.\n\n"
        ""
        "Thanks for using our site,\n\n"
        ""
        "The Free Law Project Team\n\n"
        "-------\n"
        "For questions or comments, please visit our contact page, "
        "https://www.courtlistener.com/contact/\n"
        "We're always happy to hear from you.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    # Sent instead of creating a second account when somebody signs up with an
    # address that already has one. The HTTP response never says the address
    # is taken, so this email is the only place the address owner learns that.
    "account_already_exists": {
        "subject": "You already have an account on CourtListener.com",
        "body": "Hello,\n\n"
        ""
        "Somebody — probably you — just tried to create a new CourtListener "
        "account using this email address. An account with this address "
        "already exists, so we did not create a second one.\n\n"
        ""
        "You do not need a new account. To get back into the one you already "
        "have, sign in with this email address and your password:\n\n"
        ""
        "    https://www.courtlistener.com%s\n\n"
        ""
        "If you have forgotten your password, you can reset it here:\n\n"
        ""
        "    https://www.courtlistener.com%s\n\n"
        ""
        "If this was not you, you can ignore this email. No changes were made "
        "to your account.\n\n"
        ""
        "Thanks for using our site,\n\n"
        ""
        "The Free Law Project Team\n\n"
        "-------\n"
        "For questions or comments, please visit our contact page, "
        "https://www.courtlistener.com/contact/\n"
        "We're always happy to hear from you.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "email_not_confirmed": {
        "subject": "Please confirm your account on %s",
        "body": "Hello, %s,\n\n"
        "During routine maintenance of our site, we discovered that "
        "your email address has not been confirmed. To confirm your "
        "email address and continue using our site, please click the "
        "following link:\n\n"
        " - https://www.courtlistener.com/email/confirm/%s\n\n"
        "Unfortunately, accounts that are not confirmed cannot log in, "
        "will stop receiving alerts, and will eventually be deleted "
        "from our system.\n\n"
        "Thanks for using our site,\n\n"
        "The Free Law Project Team\n\n\n"
        "------------------\n"
        "For questions or comments, please see our contact page, "
        "https://www.courtlistener.com/contact/.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "new_account_created": {
        "subject": "New user confirmed on CourtListener: %s",
        "body": "A new user has signed up on CourtListener and they'll be "
        "automatically welcomed soon!\n\n"
        "  Their name is: %s\n"
        "  Their email address is: %s\n\n"
        "Sincerely,\n\n"
        "The CourtListener Bots",
        "from_email": settings.DEFAULT_FROM_EMAIL,
        "to": [a[1] for a in settings.MANAGERS],
    },
    "not_valid_edu_account": {
        "subject": "Request for a .edu Membership",
        "body": "Hello, %s,\n\n"
        "We've reviewed your request and, since your email doesn't end in "
        ".edu, it looks like you don't meet the eligibility requirements for "
        "an EDU membership. These accounts are reserved for users with "
        "verified affiliations to accredited educational institutions.\n\n"
        "If you are one of a small group of individuals where your "
        "university provided email doesn't end in .edu (which is common for "
        "international students and a small number of U.S. schools that use "
        "different email domains), and you'd like to pursue the EDU "
        "membership option, please fill out our contact form: "
        "https://www.courtlistener.com/contact/?issue_type=memberships\n\n"
        "Include the following:\n"
        "1. Where you're studying or doing research\n"
        "2. A brief explanation of why you're unable to use a .edu email "
        "address\n\n"
        "We'll review your submission and follow up with next steps. More "
        "details on EDU membership eligibility are available on our wiki: "
        "https://wiki.free.law/c/courtlistener/help/memberships/individual-memberships/edu-memberships\n\n"
        "If you are not a student or researcher affiliated with a "
        "university, we'd still love to have you as part of our community "
        "as a regular member. You can find more information about our "
        "memberships at https://wiki.free.law/c/courtlistener/help/memberships.",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "not_confirmed_edu_account": {
        "subject": "Confirm Your .edu Membership Email",
        "body": "Hello,\n\n"
        "Thank you for requesting a .edu membership.\n\n"
        "We noticed that your email address has not yet been confirmed in "
        "CourtListener.com. To complete your membership request, please "
        "confirm your email address by clicking the following link:\n\n"
        "   https://www.courtlistener.com/email/confirm/%s\n\n"
        "------------------\n\n"
        "Need help? Please visit our contact page: https://www.courtlistener.com/contact/",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
    "not_edu_account_in_system": {
        "subject": "Complete Your .edu Membership Registration",
        "body": "Hello,\n\n"
        "We received your request for a .edu membership, but it looks like "
        "there is no account in CourtListener.com with this email address.\n\n"
        "To proceed, use your .edu address to create an account here:\n\n"
        "   https://www.courtlistener.com/register/ \n\n"
        "Once your account is created and confirmed, you’ll be all set with "
        "your .edu membership!\n\n"
        "------------------\n\n"
        "If you already have an account but are still seeing this message, please "
        "reach out through our contact page:\n\n"
        "   https://www.courtlistener.com/contact/",
        "from_email": settings.DEFAULT_FROM_EMAIL,
    },
}

message_dict = {
    "email_changed_successfully": {
        "level": messages.SUCCESS,
        "message": "Your settings were saved successfully and you have been "
        "logged out. To sign back in and continue using "
        "CourtListener, please confirm your new email address by "
        "checking your email within five days.",
    },
    "settings_changed_successfully": {
        "level": messages.SUCCESS,
        "message": "Your settings were saved successfully.",
    },
    "pwd_changed_successfully": {
        "level": messages.SUCCESS,
        "message": "Your password was changed successfully",
    },
}


@tiered_cache(memory_timeout=60, redis_timeout=60 * 5)
def is_search_history_on_cached(user_pk: int) -> bool:
    """Return whether the user wants their search queries saved.

    Cached for five minutes, so changes may take that long to apply. Intended
    for the API; website requests should read the profile directly.

    Args:
        user_pk: The primary key of the user.

    Returns:
        True if the user's search queries should be saved.
    """
    return UserProfile.objects.values_list(
        "save_query_history", flat=True
    ).get(user_id=user_pk)


class DocketAlertRow(TypedDict):
    """One row of the docket alerts table on the user's alerts page.

    Display values are ready-made strings, so the template prints them as
    they are.

    Attributes:
        case_name: The docket's best case name.
        date_filed: The date the case was filed, in the site's date format,
            or "Not provided" if it's unknown.
        docket_pk: The docket's primary key, which the alert toggle posts to
            identify the docket.
        docket_number: The docket number, or "Not provided" if it's unknown.
        court: The court's short name.
        last_hit: When the alert last triggered, in the site's date and time
            format, or "Never" if it hasn't yet.
        url: The docket's page, with its newest entries first.
    """

    case_name: str
    date_filed: str
    docket_pk: int
    docket_number: str
    court: str
    last_hit: str
    url: str


def build_docket_alert_rows(
    alerts: Iterable[DocketAlert],
) -> list[DocketAlertRow]:
    """Build the rows of the docket alerts table on the user's alerts page.

    Returns one row per alert, in the order given, so the caller's sorting
    is kept. No alerts give an empty list.

    Pass alerts loaded with `select_related("docket__court")`: each row
    reads the alert's docket and that docket's court, which otherwise costs
    two queries per alert.
    """
    not_provided = "Not provided"
    docket_rows: list[DocketAlertRow] = []

    for alert in alerts:
        docket = alert.docket
        docket_rows.append(
            {
                "case_name": best_case_name(docket),
                "date_filed": (
                    date_format(docket.date_filed)
                    if docket.date_filed
                    else not_provided
                ),
                "docket_number": docket.docket_number or not_provided,
                "docket_pk": docket.pk,
                "court": docket.court.short_name,
                "last_hit": (
                    date_format(
                        localtime(alert.date_last_hit), "DATETIME_FORMAT"
                    )
                    if alert.date_last_hit
                    else "Never"
                ),
                "url": f"{docket.get_absolute_url()}?order_by=desc",
            }
        )
    return docket_rows


class SearchAlertRow(TypedDict):
    """One row of the search alerts table on the user's alerts page.

    Display values are ready-made strings, so the template prints them as
    they are.

    Attributes:
        alert_type: The kind of search the alert runs: "Case Law", "Oral
            Argument", "RECAP" or "RECAP Cases Only".
        can_edit: Whether the user may edit the alert. False for a Real Time
            alert when the user isn't eligible for Real Time alerts.
        delete_attrs: Extra attributes for the row's Delete button:
            {"autofocus": True} on the row that takes focus after a delete,
            empty on every other row.
        delete_url: The view that deletes the alert.
        edit_url: The search page with the alert loaded for editing.
        feed_label: The feed link's text: "Podcast" for oral argument
            alerts, "Subscribe" for the others.
        feed_url: The alert's search as a podcast for oral argument alerts,
            or as an Atom feed for the others.
        frequency: How often the alert is sent, such as "Daily".
        last_hit: When the alert last triggered, as a date such as
            "Dec 12, 2024", or "Never" if it hasn't yet.
        name: The alert's name.
        url: The alert's search results.
    """

    name: str
    alert_type: str
    last_hit: str
    url: str
    frequency: str
    feed_url: str
    feed_label: str
    edit_url: str
    can_edit: bool
    delete_url: str
    delete_attrs: dict[str, bool]


def build_search_alert_rows(
    alerts: Iterable[Alert],
    profile: UserProfile,
    focus_index: int | None = None,
) -> list[SearchAlertRow]:
    """Build the rows of the search alerts table on the user's alerts page.

    Returns one row per alert, in the order given, so the caller's sorting
    is kept. No alerts give an empty list.

    Pass the profile of the user who owns the alerts. It only decides
    whether each row's alert can be edited.

    Pass focus_index only when rendering the table after a delete: the row
    at that position gets an autofocused Delete button, so focus stays in
    the list instead of falling back to the top of the page. An index out
    of range marks no row.
    """
    type_labels = {
        SEARCH_TYPES.OPINION: "Case Law",
        SEARCH_TYPES.ORAL_ARGUMENT: "Oral Argument",
        SEARCH_TYPES.RECAP: "RECAP",
        SEARCH_TYPES.DOCKETS: "RECAP Cases Only",
    }
    alert_url = reverse("show_results")
    feed_url = reverse("search_feed", args=["search"])
    podcast_url = reverse("search_podcast", args=["search"])
    rt_eligible = profile.is_eligible_for_rt_search_alerts

    search_rows: list[SearchAlertRow] = []

    for index, alert in enumerate(alerts):
        url = f"{alert_url}?{alert.query}"
        is_oral_argument = alert.alert_type == SEARCH_TYPES.ORAL_ARGUMENT
        search_rows.append(
            {
                "name": alert.name,
                "alert_type": type_labels.get(alert.alert_type, ""),
                "last_hit": (
                    date_format(localtime(alert.date_last_hit), "M j, Y")
                    if alert.date_last_hit
                    else "Never"
                ),
                "url": url,
                "frequency": alert.get_rate_display(),
                "feed_url": (
                    f"{podcast_url if is_oral_argument else feed_url}"
                    f"?{alert.query}"
                ),
                "feed_label": "Podcast" if is_oral_argument else "Subscribe",
                "edit_url": f"{url}&edit_alert={alert.pk}",
                "can_edit": rt_eligible or alert.rate != Alert.REAL_TIME,
                "delete_url": reverse("delete_alert", kwargs={"pk": alert.pk}),
                "delete_attrs": (
                    {"autofocus": True} if index == focus_index else {}
                ),
            }
        )

    return search_rows


def build_alerts_tabs() -> list[TabItem]:
    """Build the entries of the tabs on the user's alerts pages.

    Entries are in display order. Each key matches the `page` value its view
    passes, so the template can use `page` as the tabs' `active_tab`.
    """
    return [
        {
            "key": "search_alerts",
            "label": "Search Alerts",
            "url": reverse("profile_search_alerts"),
            "icon": "magnifier",
        },
        {
            "key": "docket_alerts",
            "label": "Docket Alerts",
            "url": reverse("profile_docket_alerts"),
            "icon": "file_text",
        },
    ]
