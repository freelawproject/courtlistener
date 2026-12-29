"""Django admin configuration for single sign-on organizations and sign-in events."""

import csv
from typing import TYPE_CHECKING, Any, cast

from allauth.account.models import EmailAddress
from allauth.socialaccount.admin import SocialAppAdmin as AllauthSocialAppAdmin
from allauth.socialaccount.admin import SocialAppForm
from allauth.socialaccount.models import SocialApp, SocialToken
from django.conf import settings
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BLANK_CHOICE_DASH, Count, Q, QuerySet
from django.forms import (
    BaseInlineFormSet,
    JSONField,
    ModelForm,
    PasswordInput,
)
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.views.decorators.debug import (
    sensitive_post_parameters,
    sensitive_variables,
)

from cl.donate.models import NeonMembershipLevel
from cl.sso.models import (
    ORGANIZATION_LEVELS,
    AuthEvent,
    Organization,
    OrganizationDomain,
    OrganizationMembership,
    SSOConnection,
    SSOEmailException,
    normalize_domain,
)
from cl.sso.throttles import sync_organization_throttles, sync_user_throttles

if TYPE_CHECKING:
    from django.forms import ChoiceField


def spreadsheet_safe(value: str) -> str:
    """Stop a spreadsheet from running a CSV cell as a formula.

    Args:
        value: A cell's text.

    Returns:
        The text, with a leading quote if it starts like a formula.
    """
    if value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{value}"
    return value


# Shown in place of a saved SAML private key.
HIDDEN_KEY = "(saved, hidden)"
# Shown in place of a newly typed one when the save failed.
UNSAVED_KEY = "(not saved, enter it again)"


def hide_private_key(app_settings: Any, mask: str = HIDDEN_KEY) -> Any:
    """Mask the SAML private key in a SocialApp's settings.

    Args:
        app_settings: The settings, as parsed from JSON.
        mask: What to show instead of a key. Text that is a mask already is
            left alone.

    Returns:
        A copy with the mask in place of the key, or the settings unchanged
        if they hold no key.
    """
    if not isinstance(app_settings, dict):
        return app_settings
    advanced = app_settings.get("advanced")
    if not isinstance(advanced, dict) or advanced.get("private_key") in (
        None,
        "",
        HIDDEN_KEY,
        UNSAVED_KEY,
    ):
        return app_settings
    return {**app_settings, "advanced": {**advanced, "private_key": mask}}


class SocialAppSettingsField(JSONField):
    """A SocialApp's settings, never showing the SAML private key."""

    def bound_data(self, data: Any, initial: Any) -> Any:
        """Say that a newly typed key is gone when the save failed.

        Only used to redraw a submitted form. Showing ``HIDDEN_KEY`` would
        look as if the new key had been saved.
        """
        return hide_private_key(super().bound_data(data, initial), UNSAVED_KEY)

    def prepare_value(self, value: Any) -> Any:
        """Mask the key whenever the field is drawn, errors included."""
        return super().prepare_value(hide_private_key(value))


class SocialAppAdminForm(SocialAppForm):
    """An IdP's settings, with secrets that can be set but never read."""

    class Meta(SocialAppForm.Meta):
        """Mask the settings, and leave out a field we don't use."""

        # Neither OIDC nor SAML uses "key".
        exclude = ["key"]
        field_classes = {"settings": SocialAppSettingsField}
        help_texts = {
            "settings": "A saved SAML private key shows as "
            f'"{HIDDEN_KEY}". Leave that text to keep the key, or replace it '
            "with a new one, writing its line breaks as \\n.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Say whether a secret is saved, without sending it to the page."""
        super().__init__(*args, **kwargs)
        # Unlike a text input, this never puts its value in the HTML.
        self.fields["secret"].widget = PasswordInput(
            attrs={"size": "100", "autocomplete": "new-password"}
        )
        self.fields["secret"].help_text = (
            "A secret is saved. Leave this blank to keep it, or enter a new "
            "one to replace it."
            if self.instance.secret
            else "No secret is saved."
        )
        # Otherwise a blank field counts as a change in the admin's history.
        self.initial["secret"] = ""
        # allauth ignores an app that isn't on the current site, so signing
        # in through it would be a 404.
        self.fields["sites"].required = True
        if self.instance.pk is None:
            self.initial.setdefault("sites", [settings.SITE_ID])

    def clean_secret(self) -> str:
        """Keep the saved secret if the field was left blank."""
        return self.cleaned_data["secret"] or self.instance.secret

    def clean_settings(self) -> Any:
        """Put the saved private key back where the page masked it.

        Raises:
            ValidationError: If a mask was entered but there is no saved key
                to put back.
        """
        app_settings = self.cleaned_data["settings"]
        if app_settings is None:
            return {}
        if (
            not isinstance(app_settings, dict)
            or not isinstance(advanced := app_settings.get("advanced"), dict)
            or advanced.get("private_key") not in (HIDDEN_KEY, UNSAVED_KEY)
        ):
            return app_settings
        # hide_private_key only masks a key that is there.
        saved = self.instance.settings
        if (
            advanced["private_key"] == UNSAVED_KEY
            or hide_private_key(saved) == saved
        ):
            raise ValidationError("Enter the SAML private key again.")
        advanced["private_key"] = saved["advanced"]["private_key"]
        return app_settings

    def clean(self) -> None:
        """Ask for the secret again when its destination changes.

        allauth sends the secret to the IdP at ``server_url``. Otherwise
        somebody could point that at their own server and read it there.
        """
        super().clean()
        app_settings = self.cleaned_data.get("settings")
        if (
            not isinstance(app_settings, dict)
            or not self.instance.secret
            or "secret" in self.changed_data
        ):
            return
        saved = self.instance.settings
        saved_url = saved.get("server_url") if isinstance(saved, dict) else ""
        if app_settings.get("server_url") != saved_url:
            self.add_error(
                "secret", "Enter the secret again to change server_url."
            )

    def _post_clean(self) -> None:
        """Hold the app to the same rules as attaching it to an organization.

        ``SSOConnection.clean`` only runs on the organization's page. It
        needs the new values on the instance, which Django puts there here.
        """
        super()._post_clean()  # type: ignore[misc]
        if not self.errors:
            try:
                SSOConnection(social_app=self.instance).clean()
            except ValidationError as error:
                self.add_error(None, error.messages)
        # The page comes back with the box empty. Without this, fixing the
        # other error and saving would quietly keep the old secret.
        if self.errors and "secret" in self.changed_data:
            self.add_error("secret", "Not saved. Enter the new secret again.")


# allauth registers its models itself. Nothing here uses its tokens or email
# addresses, so staff have no reason to see them. EmailConfirmation is unused
# too, but allauth only registers it if ACCOUNT_EMAIL_CONFIRMATION_HMAC is off.
admin.site.unregister([SocialToken, EmailAddress, SocialApp])


@admin.register(SocialApp)
class SocialAppAdmin(AllauthSocialAppAdmin):
    """Organizations' IdPs, whose secrets can be set but never read."""

    form = SocialAppAdminForm

    # An error while saving would otherwise send the secrets to Sentry, in
    # the request's body and the local variables of the functions below this.
    @method_decorator(sensitive_post_parameters())
    @sensitive_variables()
    def changeform_view(
        self, request: HttpRequest, *args: Any, **kwargs: Any
    ) -> HttpResponse:
        """Show or save an app, keeping its secrets out of error reports."""
        return super().changeform_view(request, *args, **kwargs)

    def has_view_permission(
        self, request: HttpRequest, obj: SocialApp | None = None
    ) -> bool:
        """Only show apps to staff who can edit them.

        Django's read-only page skips the form and prints every field as
        saved, secrets included.
        """
        return self.has_change_permission(request, obj)

    def lookup_allowed(
        self, lookup: str, value: Any, request: HttpRequest
    ) -> bool:
        """Refuse list filters on fields that hold secrets.

        Otherwise ``?secret__startswith=a`` gives the secret away one
        character at a time.
        """
        if lookup.partition("__")[0] in ("secret", "key", "settings"):
            return False
        return super().lookup_allowed(lookup, value, request)


class OrganizationDomainForm(ModelForm):
    """An organization's domain, normalized as the model stores it."""

    def clean_domain(self) -> str:
        """Normalize the domain, so case variants count as duplicates."""
        return normalize_domain(self.cleaned_data["domain"])


class OrganizationDomainInline(admin.TabularInline):
    """An organization's email domains."""

    model = OrganizationDomain
    form = OrganizationDomainForm
    extra = 0
    fields = ("domain", "enforcement", "verified_at")


class SSOConnectionForm(ModelForm):
    """An IdP connection, warning what disabling it does."""

    class Meta:
        help_texts = {
            "is_enabled": "If an organization has no enabled connection, its "
            "people can sign in with passwords, even where SSO is required. "
            "To keep passwords blocked during an IdP outage, leave this on.",
        }


class SSOConnectionInline(admin.StackedInline):
    """An organization's IdP connections, with the URLs its IdP needs."""

    model = SSOConnection
    form = SSOConnectionForm
    extra = 0
    raw_id_fields = ("social_app",)
    fields = ("social_app", "is_enabled", "idp_settings")
    readonly_fields = ("idp_settings",)

    @admin.display(description="URLs for the IdP")
    def idp_settings(self, obj: SSOConnection) -> str:
        """Show the URLs to send the organization's IdP admin."""
        if not obj.pk:
            return "Save first."
        if not (urls := obj.get_idp_settings()):
            return "Give the SocialApp an ID with no slashes first."
        return format_html_join(
            mark_safe("<br>"),
            "{}: <code>{}</code>",
            urls.items(),
        )


class UserOrganizationMembershipInline(admin.TabularInline):
    """A user's organization memberships, read-only, for the User page."""

    model = OrganizationMembership
    fields = ("organization", "role", "source", "has_seat", "last_sso_login")
    readonly_fields = fields
    extra = 0
    can_delete = False
    show_change_link = True

    def get_queryset(
        self, request: HttpRequest
    ) -> QuerySet[OrganizationMembership]:
        """Fetch each membership's organization in the same query."""
        return super().get_queryset(request).select_related("organization")

    def has_add_permission(
        self, request: HttpRequest, obj: object | None = None
    ) -> bool:
        """Memberships can't be added from the User page."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: object | None = None
    ) -> bool:
        """Memberships can't be edited from the User page."""
        return False


class SSOEmailExceptionForm(ModelForm):
    """An email exception, stored lowercased."""

    def clean_email(self) -> str:
        """Lowercase the address."""
        return self.cleaned_data["email"].lower()


class SSOEmailExceptionFormSet(BaseInlineFormSet):
    """Email exceptions, refusing case variants of one address."""

    def clean(self) -> None:
        """Reject two rows for the same address in one save.

        The unique constraint is on ``Lower("email")``, which Django's
        formset uniqueness check skips, so without this the database
        rejects the save with a 500.

        Raises:
            ValidationError: If two rows hold the same address.
        """
        super().clean()
        seen: set[str] = set()
        for form in self.forms:
            data = getattr(form, "cleaned_data", {})
            if data.get("DELETE") or not (email := data.get("email")):
                continue
            if email in seen:
                raise ValidationError(f"{email} is listed more than once.")
            seen.add(email)


class SSOEmailExceptionInline(admin.TabularInline):
    """Addresses exempt from an organization's enforcement."""

    model = SSOEmailException
    form = SSOEmailExceptionForm
    formset = SSOEmailExceptionFormSet
    extra = 0


class OrganizationForm(ModelForm):
    """Only offer the levels an organization can give."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Drop group levels from the dropdown.

        A saved group level stays listed so the page still shows it, and
        ``Organization.clean`` asks for a new one on save.
        """
        super().__init__(*args, **kwargs)
        # Django leaves out the fields of somebody who can only view.
        if "membership_level" not in self.fields:
            return
        field = cast("ChoiceField", self.fields["membership_level"])
        current = self.instance.membership_level
        field.choices = BLANK_CHOICE_DASH + [
            (value, label)
            for value, label in NeonMembershipLevel.TYPES
            if value in ORGANIZATION_LEVELS or value == current
        ]


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    """Organizations, with their domains, connections and members."""

    form = OrganizationForm

    list_display = (
        "name",
        "membership_level",
        "seats",
        "termination_date",
        "is_staff_organization",
    )
    list_filter = ("is_staff_organization", "membership_level")
    search_fields = ("name", "slug", "domains__domain")
    prepopulated_fields = {"slug": ("name",)}
    inlines = (
        OrganizationDomainInline,
        SSOConnectionInline,
        SSOEmailExceptionInline,
    )
    readonly_fields = ("members",)
    actions = ("export_members",)

    def get_queryset(self, request: HttpRequest) -> QuerySet[Organization]:
        """Annotate seat counts so the list page doesn't query per row."""
        return (
            super()
            .get_queryset(request)
            .annotate(
                # distinct, since searching by domain joins the domains and
                # would count each seat once per matching domain.
                seat_count=Count(
                    "memberships",
                    filter=Q(memberships__has_seat=True),
                    distinct=True,
                )
            )
        )

    @admin.display(description="Seats used")
    def seats(self, obj: Organization) -> str:
        """Show seats used against the limit, e.g. "12 / 25"."""
        limit = "∞" if obj.seat_limit is None else obj.seat_limit
        return f"{getattr(obj, 'seat_count', 0)} / {limit}"

    @admin.display(description="Members")
    def members(self, obj: Organization) -> str:
        """Link to the organization's members, with its seat count."""
        if not obj.pk:
            return "Save first."
        url = reverse("admin:sso_organizationmembership_changelist")
        return format_html(
            '<a href="{}?organization__id__exact={}">View members</a> '
            "({} seats used)",
            url,
            obj.pk,
            self.seats(obj),
        )

    def save_related(
        self,
        request: HttpRequest,
        form: ModelForm,
        formsets: list[BaseInlineFormSet],
        change: bool,
    ) -> None:
        """Re-sync members' API throttles after the organization changes.

        The organization's level decides its members' API rates, so a
        level change in the admin has to reach them. It waits for the
        commit, so a request in between can't cache the old rates again.
        """
        super().save_related(request, form, formsets, change)
        organization = form.instance
        transaction.on_commit(
            lambda: sync_organization_throttles(organization)
        )

    @admin.action(description="Export members as CSV")
    def export_members(
        self, request: HttpRequest, queryset: QuerySet[Organization]
    ) -> HttpResponse:
        """Download one row per member of the selected organizations."""
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            'attachment; filename="organization-members.csv"'
        )
        writer = csv.writer(response)
        writer.writerow(
            [
                "organization",
                "username",
                "email",
                "role",
                "source",
                "has_seat",
                "last_sso_login",
            ]
        )
        memberships = OrganizationMembership.objects.filter(
            organization__in=queryset
        ).select_related("organization", "user")
        for m in memberships:
            writer.writerow(
                [
                    m.organization.slug,
                    spreadsheet_safe(m.user.username),
                    spreadsheet_safe(m.user.email),
                    m.role,
                    m.source,
                    m.has_seat,
                    m.last_sso_login.isoformat() if m.last_sso_login else "",
                ]
            )
        return response


@admin.register(OrganizationMembership)
class OrganizationMembershipAdmin(admin.ModelAdmin):
    """The people who belong to organizations."""

    list_display = (
        "user",
        "organization",
        "role",
        "source",
        "has_seat",
        "last_sso_login",
    )
    list_filter = ("organization", "role", "source", "has_seat")
    search_fields = ("user__username", "user__email")
    raw_id_fields = ("user",)
    list_select_related = ("user", "organization")
    readonly_fields = ("last_sso_login",)

    def save_model(
        self,
        request: HttpRequest,
        obj: OrganizationMembership,
        form: ModelForm,
        change: bool,
    ) -> None:
        """Save the membership and re-sync the API throttles it affects.

        A change of user re-syncs the previous user too, so they lose the
        organization's rates. Syncing waits for the commit.
        """
        users = [obj.user]
        if change and "user" in form.changed_data:
            users.append(OrganizationMembership.objects.get(pk=obj.pk).user)
        super().save_model(request, obj, form, change)

        def sync() -> None:
            """Sync each affected user's throttles."""
            for user in users:
                sync_user_throttles(user)

        transaction.on_commit(sync)


@admin.register(AuthEvent)
class AuthEventAdmin(admin.ModelAdmin):
    """A read-only view of the sign-in audit log."""

    list_display = (
        "date_created",
        "user",
        "method",
        "outcome",
        "connection",
        "ip_address",
        "detail",
    )
    list_filter = ("method", "outcome")
    search_fields = ("user__username", "user__email", "ip_address")
    raw_id_fields = ("user", "connection")
    list_select_related = (
        "user",
        "connection__organization",
        "connection__social_app",
    )
    date_hierarchy = "date_created"

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Audit records are only ever written by the application."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: AuthEvent | None = None
    ) -> bool:
        """Audit records can't be edited."""
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: AuthEvent | None = None
    ) -> bool:
        """Audit records can't be deleted from the admin."""
        return False
