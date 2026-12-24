"""Django admin configuration for donations, memberships, and Neon webhook events."""

from django.contrib import admin
lazy from django.db.models import Model
lazy from django.http import HttpRequest

from cl.donate.models import (
    Donation,
    MonthlyDonation,
    NeonMembership,
    NeonWebhookEvent,
)


@admin.register(Donation)
class DonationAdmin(admin.ModelAdmin):
    """Admin for donations."""

    readonly_fields = (
        "date_modified",
        "date_created",
    )
    list_display = (
        "__str__",
        "amount",
        "payment_provider",
        "status",
        "date_created",
        "referrer",
    )
    list_filter = (
        "payment_provider",
        "status",
        "referrer",
    )
    raw_id_fields = ("donor",)


class DonationInline(admin.StackedInline):
    """Inline for editing donations on a parent object's admin page."""

    model = Donation
    extra = 0


@admin.register(MonthlyDonation)
class MonthlyDonationAdmin(admin.ModelAdmin):
    """Admin for monthly donations."""

    readonly_fields = (
        "date_created",
        "date_modified",
    )
    list_display = (
        "__str__",
        "donor_id",
        "enabled",
        "monthly_donation_amount",
        "failure_count",
        "monthly_donation_day",
    )
    list_filter = (
        "enabled",
        "failure_count",
        "monthly_donation_day",
    )
    raw_id_fields = ("donor",)


class MonthlyDonationInline(admin.TabularInline):
    """Inline for editing monthly donations on a parent object's admin page."""

    model = MonthlyDonation
    extra = 0


class NeonMembershipInline(admin.StackedInline):
    """Inline for editing Neon memberships on a parent object's admin page."""

    model = NeonMembership
    extra = 0


@admin.register(NeonMembership)
class NeonMembershipAdmin(admin.ModelAdmin):
    """Admin for Neon memberships, usable without permission to change users.

    Editing a membership through the inline on the user admin page requires
    permission to change the user, which also unlocks that user's privilege
    fields. This page lets support staff manage memberships with only the
    membership permissions. The user can be chosen when a membership is
    created, but is locked afterwards so a membership can't be moved to
    another account.
    """

    raw_id_fields = ("user",)
    list_display = (
        "user",
        "level",
        "payment_status",
        "termination_date",
        "date_modified",
    )
    list_filter = ("level", "payment_status")
    list_select_related = ("user",)
    search_fields = (
        "user__username",
        "user__email",
        "user__pk",
        "neon_id",
    )
    readonly_fields = (
        "date_created",
        "date_modified",
    )

    def get_readonly_fields(
        self, request: HttpRequest, obj: Model | None = None
    ) -> tuple[str, ...]:
        """Lock the user field on existing memberships.

        Args:
            request: The current HTTP request.
            obj: The membership being edited, or None on the add page.

        Returns:
            The names of the fields to show read-only.
        """
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is None:
            return readonly
        return (*readonly, "user")


@admin.register(NeonWebhookEvent)
class NeonWebhookEventAdmin(admin.ModelAdmin):
    """Admin for Neon webhook events."""

    list_display = (
        "id",
        "get_trigger",
        "account_id",
        "membership_id",
    )
    readonly_fields = (
        "date_created",
        "date_modified",
    )

    @admin.display(description="Trigger")
    def get_trigger(self, obj):
        """Display the event's trigger."""
        return obj.get_trigger_display()
