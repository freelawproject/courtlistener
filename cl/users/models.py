"""Models for user profiles, bar memberships, email flags, and stored emails."""

import re
import uuid
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING

import pghistory
from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import FieldError
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import models
from django.db.models import Q, UniqueConstraint
from django.utils.timezone import now
from localflavor.us.models import USStateField

from cl.api.utils import invert_user_logs
from cl.lib.model_helpers import invert_choices_group_lookup
from cl.lib.models import AbstractDateTimeModel
from cl.lib.redis_utils import get_redis_interface
from cl.sso.membership import EffectiveMembership, get_effective_membership

if TYPE_CHECKING:
    from pghistory.models import Event

    # Event models that pghistory.track() adds to this module at runtime.
    UserGroupsEvent: type[Event]
    UserPermissionsEvent: type[Event]
    UserProfileBarMembershipEvent: type[Event]
    UserProfileEvent: type[Event]
    UserProxyEvent: type[Event]

donation_exclusion_codes = [
    1,  # Unknown error
    3,  # Cancelled
    6,  # Failed
    7,  # Reclaimed/Refunded
]


class BarMembership(models.Model):
    """A state bar membership, identified by its state."""

    barMembership = USStateField(
        "the two letter state abbreviation of a bar membership"
    )

    def __str__(self) -> str:
        return self.get_barMembership_display()

    class Meta:
        verbose_name = "bar membership"
        ordering = ["barMembership"]


@pghistory.track()
class UserProfile(models.Model):
    """A user's settings and details beyond Django's user model."""

    user = models.OneToOneField(
        User,
        related_name="profile",
        verbose_name="the user this model extends",
        on_delete=models.CASCADE,
        unique=True,
    )
    barmembership = models.ManyToManyField(
        BarMembership,
        verbose_name="the bar memberships held by the user",
        blank=True,
    )
    stub_account = models.BooleanField(
        default=False,
    )
    employer = models.CharField(
        help_text="the user's employer",
        max_length=100,
        blank=True,
        null=True,
    )
    address1 = models.CharField(
        max_length=100,
        blank=True,
        null=True,
    )
    address2 = models.CharField(
        max_length=100,
        blank=True,
        null=True,
    )
    city = models.CharField(
        max_length=50,
        blank=True,
        null=True,
    )
    state = models.CharField(
        max_length=2,
        blank=True,
        null=True,
    )
    zip_code = models.CharField(
        max_length=10,
        blank=True,
        null=True,
    )
    avatar = models.ImageField(
        help_text="the user's avatar",
        upload_to="avatars/%Y/%m/%d",
        blank=True,
    )
    unlimited_docket_alerts = models.BooleanField(
        help_text="Should the user get unlimited docket alerts?",
        default=False,
    )
    plaintext_preferred = models.BooleanField(
        help_text="should the alert should be sent in plaintext",
        default=False,
    )
    activation_key = models.CharField(
        help_text="A single-use key emailed to the user to confirm their "
        "email address. Blanked once it is spent (GHSA-638g-xf9h-6qcg), so "
        "it is empty for most accounts.",
        max_length=40,
        blank=True,
    )
    key_expires = models.DateTimeField(
        help_text="The time and date when the user's activation_key expires",
        blank=True,
        null=True,
    )
    email_confirmed = models.BooleanField(
        help_text="The user has confirmed their email address",
        default=False,
    )
    notes = models.TextField(
        help_text="Any notes about the user.",
        blank=True,
    )
    is_tester = models.BooleanField(
        help_text="The user tests new features before they are finished",
        default=False,
    )
    recap_email = models.EmailField(
        help_text="Generated recap email address for the user.",
        blank=True,
    )
    auto_subscribe = models.BooleanField(
        help_text="If enabled, for every new case that comes in from the "
        "user's recap.email address, a new docket subscription for the case "
        "will be created; if disabled we'll ask users if they want to "
        "subscribe to the case.",
        default=True,
    )
    docket_default_order_desc = models.BooleanField(
        help_text="Sort dockets in descending order by default",
        default=False,
    )
    neon_account_id = models.CharField(
        help_text="Unique identifier assigned by Neon CRM to a customer record",
        blank=True,
    )
    prayers_public = models.BooleanField(
        help_text="If enabled, the user's pending document prayers will be viewable by the public",
        default=False,
    )
    save_query_history = models.BooleanField(
        help_text="Should the user's search query history be saved?",
        default=True,
    )

    @cached_property
    def effective_membership(self) -> EffectiveMembership | None:
        """The membership whose benefits the user gets, if any.

        Worked out once per profile instance. Code that changes a membership
        and reads it again on the same instance must
        ``del profile.effective_membership`` first.

        :return: See ``get_effective_membership``.
        """
        return get_effective_membership(self.user)

    @property
    def is_member(self) -> bool:
        """Does the user get membership benefits?

        True for an active Neon membership of their own, or a seat in an
        active organization (see ``effective_membership``).

        Returns:
            bool: True if so, False if not.
        """
        return self.effective_membership is not None

    @property
    def is_eligible_for_rt_search_alerts(self) -> bool:
        """Determine whether the user is eligible to receive real-time search alerts.

        Returns:
            bool: True if the user is either an active member or has the
            unlimited docket alerts flag enabled.
        """
        return self.is_member or self.unlimited_docket_alerts

    @property
    def email_grants_unlimited_docket_alerts(self) -> bool:
        """Does the user's email grant them unlimited docket alerts?

        Returns:
            True if their email is on the list; else False.
        """
        # Don't check if the email is confirmed. They can't log in if so.
        domain = self.user.email.split("@")[1]
        if domain in settings.UNLIMITED_DOCKET_ALERT_EMAIL_DOMAINS:
            return True
        return False

    def can_make_another_alert(self, recap_installed: bool = False) -> bool:
        """Can the user make another alert?

        The answer is yes, if any of the following is true:
         - They get unlimited ones
         - They are a member
         - Their email domain is unlimited
         - They are under the free threshold, which the RECAP bonus raises
           when `recap_installed` is True

        Args:
            recap_installed: Whether the user has the RECAP extension, as
                far as the caller can tell. The value is not verified here.

        Returns:
            True if they can make another alert; else False.
        """
        limit = settings.MAX_FREE_DOCKET_ALERTS
        if recap_installed:
            limit += settings.DOCKET_ALERT_RECAP_BONUS
        if any(
            [
                # Place performant checks first
                self.unlimited_docket_alerts,
                self.email_grants_unlimited_docket_alerts,
                self.is_member,
                self.user.docket_alerts.subscriptions().count() < limit,
            ]
        ):
            return True
        return False

    @property
    def recent_api_usage(self) -> dict[str, int]:
        """Get stats about API usage for the user for the past 14 days.

        Returns:
            collections.OrderedDict: A dict of date-count pairs indicating the amount of times the
            user has hit the API per day.
        """
        start = datetime.today() - timedelta(days=14)
        end = datetime.today()
        data = invert_user_logs(start, end, add_usernames=False)
        return data[self.user.pk]

    @property
    def total_api_usage(self) -> int:
        """Lifetime count of API requests for this user across v3 + v4."""
        r = get_redis_interface("STATS")
        pipe = r.pipeline()
        for api_prefix in ("v3", "v4"):
            pipe.zscore(f"api:{api_prefix}.user.counts", self.user_id)
        return sum(int(count) for count in pipe.execute() if count)

    def __str__(self) -> str:
        return f"{self.user.username}"

    class Meta:
        verbose_name = "user profile"
        verbose_name_plural = "user profiles"


@pghistory.track(
    pghistory.InsertEvent(), pghistory.DeleteEvent(), obj_field=None
)
class UserProfileBarMembership(UserProfile.barmembership.through):
    """A model class to track user profile barmembership m2m relation."""

    class Meta:
        proxy = True


class EMAIL_NOTIFICATIONS:
    """SES Email Notifications Subtypes."""

    UNDETERMINED = 0
    GENERAL = 1
    NO_EMAIL = 2
    SUPPRESSED = 3
    ON_ACCOUNT_SUPPRESSION_LIST = 4
    MAILBOX_FULL = 5
    MESSAGE_TOO_LARGE = 6
    CONTENT_REJECTED = 7
    ATTACHMENT_REJECTED = 8
    COMPLAINT = 9
    MAX_RETRY_REACHED = 10

    TYPES = (
        (UNDETERMINED, "Undetermined"),
        (GENERAL, "General"),
        (NO_EMAIL, "NoEmail"),
        (SUPPRESSED, "Suppressed"),
        (ON_ACCOUNT_SUPPRESSION_LIST, "OnAccountSuppressionList"),
        (MAILBOX_FULL, "MailboxFull"),
        (MESSAGE_TOO_LARGE, "MessageTooLarge"),
        (CONTENT_REJECTED, "ContentRejected"),
        (ATTACHMENT_REJECTED, "AttachmentRejected"),
        (COMPLAINT, "Complaint"),
        (MAX_RETRY_REACHED, "MaxRetryReached"),
    )
    INVERTED = invert_choices_group_lookup(TYPES)


class FLAG_TYPES:
    """EmailFlag Flag Types."""

    BAN = 0
    BACKOFF = 1
    TYPES = (
        (BAN, "Email banned"),
        (BACKOFF, "Email backoff event"),
    )


class EmailFlag(AbstractDateTimeModel):
    """Stores flags for email addresses."""

    email_address = models.EmailField(
        help_text="The email address the EmailFlag object is related to.",
    )
    flag_type = models.SmallIntegerField(
        help_text="The flag type assigned, "
        "Email ban: ban an email address and avoid sending any email. "
        "Email backoff event: an active backoff event.",
        choices=FLAG_TYPES.TYPES,
        default=FLAG_TYPES.BAN,
    )
    notification_subtype = models.SmallIntegerField(
        help_text="The SES notification subtype that triggered the object.",
        choices=EMAIL_NOTIFICATIONS.TYPES,
        default=EMAIL_NOTIFICATIONS.UNDETERMINED,
    )
    retry_counter = models.SmallIntegerField(
        help_text="The retry counter for exponential backoff events.",
        blank=True,
        null=True,
    )
    next_retry_date = models.DateTimeField(
        help_text="The next retry datetime for exponential backoff events.",
        blank=True,
        null=True,
    )
    checked = models.DateTimeField(
        help_text="The datetime the recipient's deliverability was checked"
        " since the last bounce event.",
        blank=True,
        null=True,
    )

    class Meta:
        indexes = [
            models.Index(fields=["email_address"]),
            models.Index(fields=["flag_type", "checked"]),
        ]
        # Creates a unique constraint to allow only one BAN and Backoff Event
        # object for each email_address
        constraints = [
            UniqueConstraint(
                fields=["email_address"],
                condition=Q(flag_type=FLAG_TYPES.BAN),
                name="unique_email_ban",
            ),
            UniqueConstraint(
                fields=["email_address"],
                condition=Q(flag_type=FLAG_TYPES.BACKOFF),
                name="unique_email_backoff",
            ),
        ]

    @property
    def under_waiting_period(self) -> bool:
        """Does the backoff event is under waiting period?

        Returns:
            bool: True if so, False if not.
        """
        return (
            self.next_retry_date is not None and now() < self.next_retry_date
        )

    def __str__(self) -> str:
        return f"{self.get_flag_type_display()} for {self.email_address}"


class EmailSent(AbstractDateTimeModel):
    """Stores email messages."""

    user = models.ForeignKey(
        User,
        help_text="The user that this message is related to in case of users "
        "change their email address we can send failed email to the user's "
        "new email address, this is optional in case we send email to an"
        "email address that doesn't belong to a CL user.",
        related_name="emails",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    message_id = models.UUIDField(
        help_text="Unique message identifier",
        default=uuid.uuid4,
        editable=False,
    )
    from_email = models.CharField(
        help_text="From email address", max_length=300
    )
    to = ArrayField(
        models.CharField(max_length=254),
        help_text="List of email recipients",
        blank=True,
        null=True,
    )
    bcc = ArrayField(
        models.CharField(max_length=254),
        help_text="List of BCC emails addresses",
        blank=True,
        null=True,
    )
    cc = ArrayField(
        models.CharField(max_length=254),
        help_text="List of CC emails addresses",
        blank=True,
        null=True,
    )
    reply_to = ArrayField(
        models.CharField(max_length=254),
        help_text="List of Reply to emails addresses",
        blank=True,
        null=True,
    )
    subject = models.TextField(help_text="Subject", blank=True)
    plain_text = models.TextField(
        help_text="Plain Text Message Body", blank=True
    )
    html_message = models.TextField(help_text="HTML Message Body", blank=True)
    headers = models.JSONField(
        help_text="Original email Headers", blank=True, null=True
    )

    class Meta:
        indexes = [
            models.Index(fields=["message_id"]),
        ]
        verbose_name = "Sent Email"
        verbose_name_plural = "Emails Sent"

    def convert_to_email_multipart(
        self,
    ) -> EmailMessage | EmailMultiAlternatives:
        """Composes an email multipart message from the data stored.

        Returns:
            email: Return an EmailMessage or EmailMultiAlternatives message
        """
        # Get the required fields to compose the email multipart message
        keys_to_use = ("subject", "from_email", "reply_to", "headers", "to")
        msg_dict = {k: v for k, v in self.__dict__.items() if k in keys_to_use}

        # If the message has a related User, choose the user email address to
        # ensure we send it to the updated user email address.
        if self.user:
            msg_dict["to"] = [self.user.email]

        email: EmailMessage | EmailMultiAlternatives
        if self.html_message:
            if self.plain_text:
                msg_dict["body"] = self.plain_text
                email = EmailMultiAlternatives(**msg_dict)
                email.attach_alternative(self.html_message, "text/html")
            else:
                msg_dict["body"] = self.html_message
                email = EmailMultiAlternatives(**msg_dict)
                email.content_subtype = "html"
        else:
            msg_dict["body"] = self.plain_text
            email = EmailMessage(**msg_dict)
        return email

    def __str__(self) -> str:
        return f"Email: {self.message_id}"


class STATUS_TYPES:
    """FailedEmail Status Types."""

    WAITING = 0
    ENQUEUED = 1
    ENQUEUED_DELIVERY = 2
    IN_PROGRESS = 3
    SUCCESSFUL = 4
    STATUS = (
        (WAITING, "Waiting for a delivery signal to enqueue."),
        (ENQUEUED, "Awaiting processing in queue after a backoff event."),
        (
            ENQUEUED_DELIVERY,
            "Awaiting processing in queue due to a delivery event.",
        ),
        (IN_PROGRESS, "Item is currently being processed."),
        (SUCCESSFUL, "Item processed successfully."),
    )


class FailedEmail(AbstractDateTimeModel):
    """Stores enqueue failed messages."""

    stored_email = models.ForeignKey(
        EmailSent,
        help_text="The related stored email message.",
        related_name="failed_emails",
        on_delete=models.CASCADE,
    )
    recipient = models.EmailField(
        help_text="The email address to which the delivery failed.",
    )
    status = models.SmallIntegerField(
        help_text="The enqueue failed message status.",
        default=STATUS_TYPES.WAITING,
        choices=STATUS_TYPES.STATUS,
    )
    next_retry_date = models.DateTimeField(
        help_text="The scheduled datetime to retry sending the message.",
        blank=True,
        null=True,
    )

    class Meta:
        indexes = [
            models.Index(fields=["recipient"]),
        ]
        constraints = [
            UniqueConstraint(
                fields=["recipient"],
                condition=Q(status=STATUS_TYPES.ENQUEUED),
                name="unique_failed_enqueued",
            )
        ]

    def __str__(self) -> str:
        return f"Failed Email: {self.stored_email.message_id}"


def generate_recap_email(
    user_profile: UserProfile, append: int | None = None
) -> str:
    """Make a unique ``@recap.email`` address from the user's username.

    Non-alphanumeric runs become dots, and a number is appended if the
    address is taken.

    Raises:
        FieldError: If no free address is found after 100 attempts.
    """
    username = user_profile.user.username
    recap_email_header = re.sub(r"[^0-9a-zA-Z]+", ".", username) + str(
        append if append is not None else ""
    )
    recap_email = f"{recap_email_header.lower()}@recap.email"
    user_profiles_with_match = UserProfile.objects.filter(
        recap_email=recap_email
    )
    if append is not None and append >= 100:
        raise FieldError("Too many requests made to generate recap email.")
    if len(user_profiles_with_match) > 0:
        return generate_recap_email(user_profile, (append or 0) + 1)
    return recap_email


@pghistory.track(
    pghistory.UpdateEvent(
        condition=pghistory.AnyChange(exclude_auto=True), row=pghistory.Old
    ),
    pghistory.DeleteEvent(),
    obj_field=pghistory.ObjForeignKey(
        related_name="pgh_events",
        related_query_name="pgh_events_query",
    ),
)
class UserProxy(User):
    """A proxy model class to track auth user model."""

    class Meta:
        proxy = True


@pghistory.track()
class GroupProxy(Group):
    """A proxy model class to track auth group model."""

    class Meta:
        proxy = True


@pghistory.track()
class PermissionProxy(Permission):
    """A proxy model class to track auth permission model."""

    class Meta:
        proxy = True


@pghistory.track(
    pghistory.InsertEvent(), pghistory.DeleteEvent(), obj_field=None
)
class GroupPermissions(Group.permissions.through):
    """A proxy model class to track group permissions m2m relation."""

    class Meta:
        proxy = True


@pghistory.track(
    pghistory.InsertEvent(), pghistory.DeleteEvent(), obj_field=None
)
class UserGroups(User.groups.through):
    """A proxy model class to track user groups m2m relation."""

    class Meta:
        proxy = True


@pghistory.track(
    pghistory.InsertEvent(), pghistory.DeleteEvent(), obj_field=None
)
class UserPermissions(User.user_permissions.through):
    """A proxy model class to track user permissions m2m relation."""

    class Meta:
        proxy = True
