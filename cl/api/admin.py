"""Django admin configuration for API throttles and webhooks."""

from django import forms
from django.contrib import admin
lazy from django.db.models import Model
lazy from django.http import HttpRequest

from cl.api.models import APIThrottle, Webhook, WebhookEvent


class APIThrottleInlineForm(forms.ModelForm):
    """Inline form for User admin that prevents editing MEMBERSHIP throttles.

    Django admin inlines call `get_readonly_fields(request, obj)` with the
    parent object (User), not the inline instance, so that hook can't be used
    for per-row control. Instead, we disable fields when the instance comes
    from a MEMBERSHIP source, making them read-only in the UI and ignoring
    any submitted changes.
    """

    class Meta:
        model = APIThrottle
        fields = ("user", "throttle_type", "rate", "source", "notes")

    def __init__(self, *args, **kwargs):
        """Build the form, disabling every field for existing MEMBERSHIP throttles."""
        super().__init__(*args, **kwargs)

        instance = self.instance
        if (
            instance
            and instance.pk
            and instance.source == APIThrottle.Source.MEMBERSHIP
        ):
            for field in self.fields.values():
                field.disabled = True


@admin.register(APIThrottle)
class APIThrottleAdmin(admin.ModelAdmin):
    """Admin for per-user API throttle overrides."""

    raw_id_fields = ("user",)
    list_display = (
        "user",
        "throttle_type",
        "rate",
        "source",
        "date_created",
    )
    list_filter = ("throttle_type", "source")
    search_fields = (
        "user__username",
        "user__email",
        "user__pk",
    )
    readonly_fields = (
        "date_created",
        "date_modified",
    )

    def get_readonly_fields(
        self, request: HttpRequest, obj: Model | None = None
    ) -> tuple[str, ...]:
        """Lock the user on existing throttles, and MEMBERSHIP rows entirely.

        The user can be chosen when a throttle is created, but is locked
        afterwards so a throttle can't be moved to another account. MEMBERSHIP
        rows are owned by the Neon webhook handlers, and editing them in admin
        would silently get overwritten by the next webhook.

        Args:
            request: The current HTTP request.
            obj: The throttle being edited, or None on the add page.

        Returns:
            The names of the fields to show read-only.
        """
        base = tuple(super().get_readonly_fields(request, obj))
        if not isinstance(obj, APIThrottle):
            return base
        if obj.source == APIThrottle.Source.MEMBERSHIP:
            return (
                *base,
                "user",
                "throttle_type",
                "rate",
                "blocked",
                "source",
                "notes",
            )
        return (*base, "user")


class APIThrottleInline(admin.TabularInline):
    """Inline for editing API throttles, with MEMBERSHIP throttles read-only."""

    model = APIThrottle
    extra = 0
    raw_id_fields = ("user",)
    form = APIThrottleInlineForm
    fields = ("user", "throttle_type", "rate", "source", "notes")


@admin.register(Webhook)
class WebhookAdmin(admin.ModelAdmin):
    """Admin for webhooks."""

    raw_id_fields = ("user",)
    list_display = (
        "__str__",
        "enabled",
        "get_event_type_display",
        "version",
        "failure_count",
    )
    list_filter = (
        "enabled",
        "event_type",
        "version",
    )
    readonly_fields = (
        "date_created",
        "date_modified",
    )


class WebhookInline(admin.TabularInline):
    """Inline for editing webhooks on a parent object's admin page."""

    model = Webhook
    extra = 1


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    """Admin for webhook events."""

    raw_id_fields = ("webhook",)
    list_display = (
        "__str__",
        "webhook",
        "date_created",
        "next_retry_date",
        "event_status",
        "status_code",
    )
    list_filter = (
        "debug",
        "status_code",
    )
    readonly_fields = (
        "date_created",
        "date_modified",
    )
