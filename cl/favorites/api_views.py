"""REST API viewsets for tags, prayers, and event counters."""

from http import HTTPStatus
from typing import Any

from django.db import transaction
from django.db.models import F, Q
from rest_framework import permissions
from rest_framework.exceptions import ValidationError
from rest_framework.mixins import CreateModelMixin
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import TemplateHTMLRenderer
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet, ModelViewSet
lazy from rest_framework.request import Request

from cl.api.api_permissions import IsOwner, V3APIPermission
from cl.api.authentication import ReplicaRoutingSessionAuthentication
from cl.api.pagination import MediumAdjustablePagination
from cl.api.utils import EventCounterThrottle, LoggingMixin, TagRateThrottle
from cl.favorites.api_permissions import IsTagOwner
from cl.favorites.api_serializers import (
    DocketTagSerializer,
    EventCountSerializer,
    PrayerSerializer,
    UserTagHtmxSerializer,
    UserTagSerializer,
)
from cl.favorites.filters import DocketTagFilter, PrayerFilter, UserTagFilter
from cl.favorites.models import DocketTag, GenericCount, Prayer, UserTag
from cl.favorites.utils import build_tag_rows
from cl.lib.bot_detector import is_bot
from cl.lib.url_utils import is_safe_url, parse_url_with_ada


class UserTagViewSet(ModelViewSet):
    """API endpoint for tags, readable when published and writable by their owner."""

    # get_queryset() below returns every published tag (not just the
    # requester's own) so that reads work, but that same queryset backs
    # update/destroy's get_object() lookup. Without an object-level
    # ownership check here, any authenticated user could PATCH/PUT/DELETE
    # -- and PUT could reassign ownership of -- any other user's published
    # tag (GHSA-4587-9786-r6vp). IsOwner is the same guard
    # VisualizationViewSet already uses for this identical shape.
    permission_classes = [
        permissions.IsAuthenticatedOrReadOnly,
        IsOwner,
        V3APIPermission,
    ]
    throttle_classes = [TagRateThrottle]
    serializer_class = UserTagSerializer
    pagination_class = MediumAdjustablePagination
    filterset_class = UserTagFilter
    ordering_fields = (
        "date_created",
        "date_modified",
        "name",
        "view_count",
    )
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]

    def get_queryset(self):
        """Get published tags and, for authenticated users, their own tags."""
        q = Q(published=True)
        if self.request.user.is_authenticated:
            q |= Q(user=self.request.user)
        return UserTag.objects.filter(q).order_by("-id")


class UserTagHtmxViewSet(UserTagViewSet):
    """Htmx actions behind the controls of the tag list page.

    Shares the permissions, rate limit and queryset of the tags API, takes
    the session as its only authentication and answers with HTML. Only
    PATCH and DELETE are available.
    """

    renderer_classes = [TemplateHTMLRenderer]
    authentication_classes = [ReplicaRoutingSessionAuthentication]
    # Without a version in the URL, requests would count as the default, v3.
    versioning_class = None
    http_method_names = ["patch", "delete"]
    serializer_class = UserTagHtmxSerializer
    # The API's filter backends refuse `next`; no action here filters.
    filter_backends = ()
    # The partial that answers a PATCH of each field.
    field_templates = {
        "published": "v2_includes/tag_list/public_toggle.html",
    }

    def partial_update(
        self, request: Request, *args: Any, **kwargs: Any
    ) -> Response:
        """Change one field of the tag and render that field's control."""
        tag = self.get_object()
        serializer = self.get_serializer(tag, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        if len(serializer.validated_data) != 1:
            raise ValidationError("Change one field per request.")
        ((field, value),) = serializer.validated_data.items()
        setattr(tag, field, value)
        tag.save(update_fields=[field, "date_modified"])
        (row,) = build_tag_rows([tag], request.user.get_username())
        return Response(
            {"row": row}, template_name=self.field_templates[field]
        )

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Delete the tag and redirect to a same-site `next`, else reload."""
        self.perform_destroy(self.get_object())
        next_url = parse_url_with_ada(request.query_params.get("next", ""))
        headers = {"HX-Refresh": "true"}
        if is_safe_url(next_url, request):
            headers = {"HX-Redirect": next_url}
        response = Response(status=HTTPStatus.NO_CONTENT, headers=headers)
        # Nothing to render here: the header makes htmx redirect or reload. An
        # empty content skips the template renderer and keeps the return type.
        response.content = b""
        return response


class DocketTagViewSet(ModelViewSet):
    """API endpoint for tags applied to dockets."""

    permission_classes = [IsAuthenticated, IsTagOwner, V3APIPermission]
    throttle_classes = [TagRateThrottle]
    serializer_class = DocketTagSerializer
    filterset_class = DocketTagFilter
    pagination_class = MediumAdjustablePagination
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = ["id"]

    def get_queryset(self):
        """Get docket tags whose tag is the user's own or published."""
        return DocketTag.objects.filter(
            Q(tag__user=self.request.user) | Q(tag__published=True)
        )


class DocketTagHtmxViewSet(DocketTagViewSet):
    """Htmx action behind the untag button of a tag's docket list.

    Shares the permissions, rate limit and queryset of the docket tags API,
    takes the session as its only authentication and only allows DELETE.
    """

    renderer_classes = [TemplateHTMLRenderer]
    authentication_classes = [ReplicaRoutingSessionAuthentication]
    # Without a version in the URL, requests would count as the default, v3.
    versioning_class = None
    http_method_names = ["delete"]
    filter_backends = ()

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Remove the tag from the docket and have htmx reload the page."""
        self.perform_destroy(self.get_object())
        response = Response(
            status=HTTPStatus.NO_CONTENT, headers={"HX-Refresh": "true"}
        )
        response.content = b""
        return response


class PrayerViewSet(LoggingMixin, ModelViewSet):
    """A ModelViewset to handle CRUD operations for Prayer."""

    permission_classes = [IsAuthenticated, V3APIPermission]
    serializer_class = PrayerSerializer
    pagination_class = MediumAdjustablePagination
    filterset_class = PrayerFilter
    ordering_fields = ("date_created",)
    # Default cursor ordering key
    ordering = "-date_created"
    # Additional cursor ordering fields
    cursor_ordering_fields = ["date_created"]
    # Only allow these methods. Restricting PUT and PATCH.
    http_method_names = ["get", "post", "delete", "head", "options"]

    def get_queryset(self):
        """Return a list of all the open prayers for the currently authenticated user."""
        user = self.request.user
        return Prayer.objects.filter(
            user=user, status=Prayer.WAITING
        ).order_by("-date_created")


class EventCounterViewset(CreateModelMixin, GenericViewSet):
    """API endpoint that increments counters for view events."""

    serializer_class = EventCountSerializer
    permission_classes = (permissions.AllowAny,)
    authentication_classes = []
    throttle_classes = [EventCounterThrottle]

    def create(self, request, *args, **kwargs):
        """Handle a POST request to increment event counters based on their label.

        This method validates incoming request data, retrieves or creates a
        GenericCount record for the specified label, and atomically increments
        its value by 1. It then returns the label and the previous count value
        before the increment.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event_data = serializer.validated_data

        if is_bot(request):
            # Recognized crawlers shouldn't inflate view/download counters.
            return Response(
                {"label": event_data["label"], "value": 0},
                status=HTTPStatus.ACCEPTED,
            )

        with transaction.atomic():
            counter_record, _ = (
                GenericCount.objects.select_for_update().get_or_create(
                    label=event_data["label"]
                )
            )
            initial_count = counter_record.value
            # pyrefly:ignore[bad-assignment] Hopefully fixed in a future version
            counter_record.value = F("value") + 1
            counter_record.save(update_fields=["value"])

        headers = self.get_success_headers(serializer.data)
        return Response(
            {"label": counter_record.label, "value": initial_count},
            status=HTTPStatus.ACCEPTED,
            headers=headers,
        )
