"""Django admin configuration for users, their profiles, emails, and history events."""

from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

from django.apps import apps
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.urls import reverse
from rest_framework.authtoken.models import Token
lazy from django.http import HttpRequest

from cl.alerts.admin import AlertInline, DocketAlertInline
from cl.api.admin import APIThrottleInline, WebhookInline
from cl.api.models import APIThrottle
from cl.api.utils import apply_membership_throttles
from cl.donate.admin import (
    DonationInline,
    MonthlyDonationInline,
    NeonMembershipInline,
)
from cl.donate.models import NeonMembership
from cl.favorites.admin import NoteInline, PrayerInline, UserTagInline
from cl.favorites.models import UserTag
from cl.lib.admin import (
    AdminLink,
    AdminLinkConfig,
    AdminTweaksMixin,
    build_admin_url,
    generate_admin_links,
)
from cl.lib.auth import filter_by_email
from cl.search.models import SearchQuery
from cl.sso.admin import UserOrganizationMembershipInline
from cl.users.models import (
    BarMembership,
    EmailFlag,
    EmailSent,
    FailedEmail,
    UserProfile,
)

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet

UserProxyEvent: type[Model] = cast(
    "type[Model]", apps.get_model("users", "UserProxyEvent")
)
UserProfileEvent: type[Model] = cast(
    "type[Model]", apps.get_model("users", "UserProfileEvent")
)


def _is_complete_email(value: str) -> bool:
    """Return True if value is a syntactically complete email address."""
    try:
        validate_email(value)
    except ValidationError:
        return False
    return True


class TokenInline(admin.StackedInline):
    """Inline for a user's API token."""

    model = Token


class UserProfileInline(admin.StackedInline):
    """Inline for a user's profile."""

    model = UserProfile


class CustomUserChangeForm(UserChangeForm):
    """User change form that loads permissions with their content types."""

    def __init__(self, *args, **kwargs):
        """Build the form, selecting permissions' content types in one query."""
        super().__init__(*args, **kwargs)
        # Ensure user_permissions field uses an optimized queryset
        if "user_permissions" in self.fields:
            self.fields[
                "user_permissions"
            ].queryset = Permission.objects.select_related("content_type")


# Replace the normal User admin with our better one.
admin.site.unregister(User)


@admin.register(User)
class UserAdmin(admin.ModelAdmin, AdminTweaksMixin):
    """Admin for users, with their profile, membership, API, and alert data inline."""

    form = CustomUserChangeForm  # optimize queryset for user_permissions field
    change_form_template = "admin/change_form_with_custom_links.html"
    readonly_fields = ("api_calls_count",)
    inlines = (
        UserProfileInline,
        NeonMembershipInline,
        UserOrganizationMembershipInline,
        APIThrottleInline,
        TokenInline,
        WebhookInline,
        AlertInline,
        DocketAlertInline,
        NoteInline,
        PrayerInline,
        UserTagInline,
        DonationInline,
        MonthlyDonationInline,
    )
    list_display = (
        "username",
        "get_email_confirmed",
        "get_stub_account",
    )
    list_filter = (
        "is_superuser",
        "profile__email_confirmed",
        "profile__stub_account",
    )
    search_help_text = (
        "Search Users by username, first name, last name, email, or pk."
    )
    search_fields = (
        "username",
        "first_name",
        "last_name",
        "email",
        "pk",
    )
    actions = ["refresh_api_throttles"]

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[User],
        search_term: str,
    ) -> tuple[QuerySet[User], bool]:
        """Filter the changelist, using the LOWER(email) index for complete addresses.

        Domain or partial terms keep the default icontains search.

        Args:
            request: The current HTTP request.
            queryset: The changelist queryset to filter.
            search_term: The raw string typed into the search box.

        Returns:
            Two-tuple of the filtered queryset and whether the caller
            needs to de-duplicate the results.
        """
        term = search_term.strip()
        if _is_complete_email(term):
            return filter_by_email(queryset, term), False
        return super().get_search_results(request, queryset, search_term)

    @admin.action(
        description="Refresh API throttles from active Neon membership"
    )
    def refresh_api_throttles(self, request, queryset):
        """Resync MEMBERSHIP-source API throttles for the selected users from each user's current active Neon membership.

        MANUAL-source throttles are never touched (the helper only
        manages MEMBERSHIP rows).
        """
        refreshed = 0
        skipped: list[str] = []
        not_updated: list[str] = []

        for user in queryset.select_related("membership"):
            try:
                membership = user.membership
            except NeonMembership.DoesNotExist:
                membership = None

            if not membership or not membership.is_active:
                skipped.append(user.username)
                continue

            if apply_membership_throttles(user, membership.level):
                refreshed += 1
            else:
                not_updated.append(user.username)

        if refreshed:
            self.message_user(
                request,
                f"Refreshed API throttles for {refreshed} user(s).",
                level=messages.SUCCESS,
            )
        if skipped:
            self.message_user(
                request,
                f"Skipped (no active Neon membership): {', '.join(skipped)}",
                level=messages.ERROR,
            )
        if not_updated:
            self.message_user(
                request,
                f"Could not refresh throttles (no matching membership level): {', '.join(not_updated)}",
                level=messages.ERROR,
            )

    def api_calls_count(self, obj):
        """Display the user's total API usage, or 0 for an unsaved user."""
        if obj.id is None:
            # New user, no API usage, bail.
            return 0

        return obj.profile.total_api_usage

    api_calls_count.short_description = "API Calls Count"

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """Add links to related event admin pages filtered by user/profile."""
        extra_context = extra_context or {}
        user = self.get_object(request, object_id)

        custom_links: list[AdminLinkConfig] = [
            {
                "label": "UserProxy Events",
                "model_class": UserProxyEvent,
                "query_params": {"pgh_obj": object_id},
            },
            {
                "label": "UserProfile Events",
                "model_class": UserProfileEvent,
                "query_params": {"pgh_obj": user.profile.pk},
            },
            {
                "label": "Search Queries",
                "model_class": SearchQuery,
                "query_params": {"user": object_id},
            },
            {
                "label": "Tags",
                "model_class": UserTag,
                "query_params": {"user": object_id},
            },
        ]

        links = generate_admin_links(custom_links)
        if user is not None:
            links.extend(self._get_membership_admin_links(user.pk))
            links.extend(self._get_neon_links(user.pk))
        extra_context["custom_links"] = links

        return super().change_view(
            request, object_id, form_url, extra_context=extra_context
        )

    @staticmethod
    def _get_membership_admin_links(user_id: int) -> list[AdminLink]:
        """Build links to the standalone membership and API throttle admins.

        Support staff edit these records on their own admin pages because
        the inlines on this page can't be saved without permission to change
        the user. The membership link opens the user's membership, or the add
        page with this user preselected when they don't have one yet. A user
        has at most one membership, because ``NeonMembership.user`` is
        one-to-one.

        Args:
            user_id: The pk of the user whose admin page is being rendered.

        Returns:
            A membership link followed by an API throttles link.
        """
        membership_pk = (
            NeonMembership.objects.filter(user_id=user_id)
            .values_list("pk", flat=True)
            .first()
        )
        if membership_pk is None:
            add_url = reverse("admin:donate_neonmembership_add")
            membership_link: AdminLink = {
                "href": f"{add_url}?{urlencode({'user': user_id})}",
                "label": "Add Membership",
            }
        else:
            membership_link = {
                "href": reverse(
                    "admin:donate_neonmembership_change",
                    args=[membership_pk],
                ),
                "label": "Edit Membership",
            }

        throttles_link: AdminLink = {
            "href": build_admin_url(APIThrottle, {"user": user_id}),
            "label": "API Throttles",
        }
        return [membership_link, throttles_link]

    @staticmethod
    def _get_neon_links(user_id: int) -> list[AdminLink]:
        """Build links to a user's Neon account and membership records.

        Links are only returned for records we have a Neon ID for, so users
        without a Neon account or membership get no link.

        Args:
            user_id: The pk of the user whose admin page is being rendered.

        Returns:
            Zero, one, or two links to the Neon admin site.
        """
        base_url = settings.NEON_ADMIN_URL.rstrip("/")
        links: list[AdminLink] = []

        account_id = (
            UserProfile.objects.filter(user_id=user_id)
            .values_list("neon_account_id", flat=True)
            .first()
        )
        if account_id:
            links.append(
                {
                    "href": f"{base_url}/accounts/{account_id}/about",
                    "label": "Neon User",
                }
            )

        membership_id = (
            NeonMembership.objects.filter(user_id=user_id)
            .values_list("neon_id", flat=True)
            .first()
        )
        if membership_id:
            links.append(
                {
                    "href": f"{base_url}/memberships/{membership_id}",
                    "label": "Neon Membership",
                }
            )
        return links

    @admin.display(description="Email Confirmed?")
    def get_email_confirmed(self, obj):
        """Display whether the user's email is confirmed."""
        return obj.profile.email_confirmed

    @admin.display(description="Stub Account?")
    def get_stub_account(self, obj):
        """Display whether the user is a stub account."""
        return obj.profile.stub_account


@admin.register(EmailFlag)
class EmailFlagAdmin(admin.ModelAdmin):
    """Admin for flags on email addresses."""

    search_fields = ("email_address",)
    list_filter = ("flag_type", "notification_subtype")
    list_display = (
        "email_address",
        "id",
        "flag_type",
        "notification_subtype",
        "date_created",
    )
    readonly_fields = (
        "date_modified",
        "date_created",
    )


@admin.register(EmailSent)
class EmailSentAdmin(admin.ModelAdmin):
    """Admin for stored sent emails."""

    search_fields = ("to",)
    list_display = (
        "to",
        "id",
        "subject",
        "date_created",
    )
    readonly_fields = (
        "date_modified",
        "date_created",
    )
    raw_id_fields = ("user",)


@admin.register(FailedEmail)
class FailedEmailAdmin(admin.ModelAdmin):
    """Admin for emails that failed to send."""

    search_fields = ("recipient",)
    list_display = (
        "recipient",
        "id",
        "status",
        "date_created",
    )
    readonly_fields = (
        "date_modified",
        "date_created",
    )
    raw_id_fields = ("stored_email",)


class BaseUserEventAdmin(admin.ModelAdmin):
    """Admin for history events with every field read-only, newest first."""

    ordering = ("-pgh_created_at",)
    # Define common attributes to be extended:
    common_list_display = ("get_pgh_created", "get_pgh_label")
    common_list_filters = ("pgh_created_at",)
    common_search_fields = ("pgh_obj",)
    # Default to common attributes:
    list_display = common_list_display
    list_filter = common_list_filters
    search_fields = common_search_fields

    @admin.display(ordering="pgh_created_at", description="Event triggered")
    def get_pgh_created(self, obj):
        """Display when the event was triggered."""
        return obj.pgh_created_at

    @admin.display(ordering="pgh_label", description="Event label")
    def get_pgh_label(self, obj):
        """Display the event's label."""
        return obj.pgh_label

    def get_readonly_fields(self, request, obj=None):
        """Make every field read-only."""
        return [field.name for field in self.model._meta.get_fields()]


@admin.register(UserProxyEvent)
class UserProxyEventAdmin(BaseUserEventAdmin):
    """Admin for user history events, searchable by email and username."""

    search_help_text = "Search UserProxyEvents by pgh_obj, email, or username."
    search_fields = BaseUserEventAdmin.common_search_fields + (
        "email",
        "username",
    )
    list_display = BaseUserEventAdmin.common_list_display + (
        "email",
        "username",
    )


@admin.register(UserProfileEvent)
class UserProfileEventAdmin(BaseUserEventAdmin):
    """Admin for user profile history events, searchable by username."""

    search_help_text = "Search UserProxyEvents by pgh_obj or username."
    search_fields = BaseUserEventAdmin.common_search_fields + (
        "user__username",
    )
    list_display = BaseUserEventAdmin.common_list_display + (
        "user",
        "email_confirmed",
    )
    list_filter = BaseUserEventAdmin.common_list_filters + ("email_confirmed",)


admin.site.register(BarMembership)
admin.site.register(Permission)
