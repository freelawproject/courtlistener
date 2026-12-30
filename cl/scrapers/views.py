"""API endpoints that receive state court and SCOTUS update emails for processing."""

from dataclasses import dataclass

from django.contrib.auth.models import User
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.serializers import ModelSerializer
from rest_framework.viewsets import ModelViewSet
lazy from celery import Task

from cl.api.utils import EmailProcessingQueueAPIUsersWithView, LoggingMixin
from cl.recap.filters import EmailProcessingQueueFilter
from cl.recap.models import EmailProcessingQueue, EmailSource
from cl.recap.tasks import process_scotus_email, process_texas_email
from cl.search.models import Court


@dataclass
class EmailProcessingTask:
    """Stores information about how to process an incoming state update email.

    Attributes:
        task: The task to send the email to be processed by.
        source: The source of the email to be processed.
        username: The username of the User to set as the uploader of the\
            email.
    """

    task: Task
    source: int
    username: str


STATE_SITE_TASK_MAP: dict[str, dict[str, EmailProcessingTask]] = {
    "tx": {
        "tames": EmailProcessingTask(
            task=process_texas_email,
            source=EmailSource.STATE,
            username="recap-email",
        )
    }
}


class StateEmailProcessingQueueSerializer(ModelSerializer):
    """Serializer for a state court update email queued for processing."""

    uploader = serializers.HiddenField(
        default=serializers.CurrentUserDefault(),
    )
    court = serializers.PrimaryKeyRelatedField(
        queryset=Court.state_courts.all(),
        html_cutoff=500,  # Show all values in HTML view.
        required=True,
    )
    mail = serializers.JSONField(write_only=True)
    receipt = serializers.JSONField(write_only=True)

    class Meta:
        model = EmailProcessingQueue
        fields = "__all__"
        read_only_fields = (
            "error_message",
            "recap_documents",
            "status",
        )

    def validate(self, attrs):
        """Validate that the mail and receipt have the keys needed to process the email.

        Raises:
            ValidationError: If a required key is missing or ``"undefined"``.
        """
        mail = attrs["mail"]
        receipt = attrs["receipt"]

        for attr_name in [
            "message_id",
            "timestamp",
            "source",
            "destination",
            "headers",
        ]:
            if (
                mail.get(attr_name) is None
                or mail.get(attr_name) == "undefined"
            ):
                raise ValidationError(
                    f"The JSON value at key 'mail' should include '{attr_name}'."
                )

        for attr_name in ["timestamp", "recipients"]:
            if (
                receipt.get(attr_name) is None
                or receipt.get(attr_name) == "undefined"
            ):
                raise ValidationError(
                    f"The JSON value at key 'receipt' should include '{attr_name}'."
                )

        return attrs

    def create(self, validated_data):
        """Create the queue item without the mail and receipt."""
        validated_data.pop("mail", None)
        validated_data.pop("receipt", None)
        return super().create(validated_data)


class StateEmailEndpoint(LoggingMixin, ModelViewSet):
    """API endpoint that queues state court update emails for processing."""

    permission_classes = (EmailProcessingQueueAPIUsersWithView,)
    queryset = EmailProcessingQueue.objects.all().order_by("-id")
    serializer_class = StateEmailProcessingQueueSerializer
    filterset_class = EmailProcessingQueueFilter
    ordering_fields = ("id", "date_created", "date_modified")
    ordering = "-id"
    cursor_ordering_fields = ["id", "date_created", "date_modified"]

    def get_message_id_from_request_data(self):
        """Get the email's message ID from the request's mail, if present."""
        data = self.request.data
        if not isinstance(data, dict):
            return None
        return data.get("mail", {}).get("message_id")

    def get_destination_emails_from_request_data(self):
        """Get the email's recipients from the request's receipt, if present."""
        data = self.request.data
        if not isinstance(data, dict):
            return None
        return data.get("receipt", {}).get("recipients")

    def create(self, request, *args, **kwargs):
        """Queue the email for the state and site in the URL.

        Responds with 400 if the state and site have no processing task.
        """
        state = kwargs["state"]
        site = kwargs["site"]
        if (
            not state
            or not site
            or state not in STATE_SITE_TASK_MAP
            or site not in STATE_SITE_TASK_MAP[state]
        ):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer, state=state, site=site)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )

    def perform_create(self, serializer, **kwargs):
        """Save the email as uploaded by the site's email user and queue its processing task."""
        state = kwargs["state"]
        site = kwargs["site"]
        processing_task_info = STATE_SITE_TASK_MAP[state][site]
        email_user = User.objects.get(username=processing_task_info.username)
        epq = serializer.save(
            uploader=email_user,
            message_id=self.get_message_id_from_request_data(),
            destination_emails=self.get_destination_emails_from_request_data(),
            source=processing_task_info.source,
        )
        processing_task_info.task.delay(epq.pk)
        return epq


class SCOTUSEmailProcessingQueueSerializer(
    StateEmailProcessingQueueSerializer
):
    """Serializer for a SCOTUS update email queued for processing."""

    court = serializers.PrimaryKeyRelatedField(
        queryset=Court.objects.filter(pk="scotus"),
        required=True,
    )


class ScraperSCOTUSEmailEndpoint(LoggingMixin, ModelViewSet):
    """API endpoint that queues SCOTUS update emails for processing."""

    permission_classes = (EmailProcessingQueueAPIUsersWithView,)
    queryset = EmailProcessingQueue.objects.all().order_by("-id")
    serializer_class = SCOTUSEmailProcessingQueueSerializer
    filterset_class = EmailProcessingQueueFilter
    ordering_fields = ("id", "date_created", "date_modified")
    ordering = "-id"
    cursor_ordering_fields = ["id", "date_created", "date_modified"]

    def get_message_id_from_request_data(self):
        """Get the email's message ID from the request's mail, if present."""
        data = self.request.data
        if not isinstance(data, dict):
            return None
        return data.get("mail", {}).get("message_id")

    def get_destination_emails_from_request_data(self):
        """Get the email's recipients from the request's receipt, if present."""
        data = self.request.data
        if not isinstance(data, dict):
            return None
        return data.get("receipt", {}).get("recipients")

    def perform_create(self, serializer):
        """Save the email as uploaded by the ``recap-email`` user and queue its processing."""
        scotus_email_user = User.objects.get(username="recap-email")
        epq = serializer.save(
            message_id=self.get_message_id_from_request_data(),
            destination_emails=self.get_destination_emails_from_request_data(),
            uploader=scotus_email_user,
            source=EmailSource.SCOTUS,
        )
        process_scotus_email.delay(epq.id)
        return epq
