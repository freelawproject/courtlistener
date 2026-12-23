"""Celery tasks for account emails, Neon and Zoho syncing, and webhook notifications."""

import logging
from http import HTTPStatus
lazy from collections.abc import Sequence

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.template import loader
from django.urls import reverse
from django.utils.timezone import now
from django.views.decorators.debug import sensitive_variables
from requests.exceptions import HTTPError, Timeout
lazy from celery import Task

from cl.api.models import Webhook, WebhookEvent
from cl.celery_init import app
from cl.donate.models import NeonMembershipLevel
from cl.lib.email_utils import make_multipart_email
from cl.lib.neon_utils import NeonClient
from cl.lib.zoho import (
    ContactsModule,
    LeadsModule,
)

logger = logging.getLogger(__name__)


def abort_or_retry(task, exc):
    """Abort a task if we've run out of retries. Else, retry it."""
    if task.request.retries == task.max_retries:
        return
    raise task.retry(exc=exc)


@app.task(
    bind=True,
    autoretry_for=(Timeout,),
    max_retries=3,
    interval_start=5,
    ignore_result=True,
)
def create_neon_account(self: Task, user_id: int) -> None:
    """Checks for existing Neon CRM accounts using the user's email address and handles account creation or sends an email alert to donate@free.law when multiple unmerged accounts share the same email address, requesting further action to resolve the issue and minimize data inconsistencies.

    Args:
        self: The bound Celery task.
        user_id (int): The ID of the user to check and potentially create an
        account for.
    """
    user = User.objects.select_related("profile").get(pk=user_id)
    neon_client = NeonClient()
    neon_accounts = neon_client.search_account_by_email(user.email)

    if len(neon_accounts) > 1:
        # Neon CRM automatically merges accounts with identical names and
        # email addresses. This process, called Account Match feature, ensures
        # consistent data across records. However, If the accounts are very
        # close (email and phone match but not name) the accounts will be
        # entered into the Partial Match Queue. This queue allows users to
        # review these potential matches and decide whether to merge them
        # manually.
        subject = f"[Action Needed]: Please merge multiple accounts found for {user.email}"
        txt_template = "emails/neon_multiple_accounts.txt"
        body = loader.get_template(txt_template).render({"user": user})
        send_mail(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            ["donate@free.law"],
        )
        return

    profile = user.profile  # pyrefly: ignore[missing-attribute]
    if len(neon_accounts) == 1:
        # We found an existing account that matches the email address. we'll
        # use that one instead of creating a new one to avoid potential future
        # merges.
        profile.neon_account_id = neon_accounts[0]["Account ID"]
        profile.save(update_fields=["neon_account_id"])
        return

    if len(neon_accounts) == 0:
        # No account found, create one
        try:
            new_account_id = neon_client.create_account(user)
        except HTTPError as exc:
            if (
                exc.response.status_code != HTTPStatus.INTERNAL_SERVER_ERROR
                or self.request.retries == self.max_retries
            ):
                raise exc
            raise self.retry(exc=exc)
        profile.neon_account_id = new_account_id
        profile.save(update_fields=["neon_account_id"])


@app.task(ignore_result=True)
# If sending fails, the email body with the activation key would reach Sentry.
@sensitive_variables()
def send_new_account_emails(user_id: int) -> None:
    """Send the emails that follow a successful registration.

    Emails the new user their activation link and tells MANAGERS about the
    signup. The register view enqueues this rather than sending mail inline so
    that a signup on a fresh address and a signup on a taken address (see
    notify_existing_account_holder) both return after one enqueue and no SMTP
    round trips. Otherwise the response time would reveal which case occurred.

    Args:
        user_id: The pk of the User that was just created or claimed.
    """
    user = User.objects.filter(pk=user_id).select_related("profile").first()
    if user is None:
        # The account was deleted between the view and the worker picking
        # this up. Nothing useful to send.
        logger.warning(
            "Skipping new account emails: user %s no longer exists.", user_id
        )
        return

    # Imported here because cl.users.models imports this module indirectly
    # (via cl.api.utils), and cl.users.utils imports cl.users.models.
    from cl.users.utils import emails

    profile = user.profile  # pyrefly: ignore[missing-attribute]
    confirm_email = emails["confirm_your_new_account"]
    send_mail(
        confirm_email["subject"],
        confirm_email["body"] % (user.username, profile.activation_key),
        confirm_email["from_email"],
        [user.email],
    )
    managers_email = emails["new_account_created"]
    send_mail(
        managers_email["subject"] % user.username,
        managers_email["body"]
        % (user.get_full_name() or "Not provided", user.email),
        managers_email["from_email"],
        managers_email["to"],
    )


@app.task(ignore_result=True)
def notify_existing_account_holder(recipient: str) -> None:
    """Tell an address owner that a signup was attempted with their address.

    Used when registration is refused because the address already has an
    account. The refusal is never shown in the HTTP response, since that would
    let anyone test whether an address has an account; this email is how the
    owner learns what happened and how to get back into their account.

    Args:
        recipient: The email address the signup attempt used.
    """
    # Imported here to avoid a circular import; see send_new_account_emails.
    from cl.users.utils import emails

    email = emails["account_already_exists"]
    send_mail(
        email["subject"],
        email["body"] % (reverse("sign-in"), reverse("password_reset")),
        email["from_email"],
        [recipient],
    )


@app.task(
    bind=True,
    autoretry_for=(Timeout,),
    max_retries=3,
    interval_start=5,
    ignore_result=True,
)
def update_neon_account(self: Task, user_id: int) -> None:
    """Updates the Neon CRM account associated with the given user_id.

    This task retrieves the user information from the database, fetches the
    Neon CRM account ID, and then updates the Neon CRM account with any
    relevant user data changes.

    Args:
        self: The bound Celery task.
        user_id (int): The ID of the user whose Neon CRM account should be
        updated.

    """
    user = User.objects.select_related("profile").get(pk=user_id)
    profile = user.profile  # pyrefly: ignore[missing-attribute]
    neon_client = NeonClient()
    neon_client.update_account(user, profile.neon_account_id)


@app.task(
    bind=True,
    autoretry_for=(Timeout,),
    max_retries=3,
    interval_start=5,
)
def create_or_update_zoho_account(
    self: Task, user_id: int, milestone: int
) -> tuple[str, int] | None:
    """Celery task to create or update a Zoho CRM record for a given user.

    This task:
    - Builds a Zoho payload from the User model
    - Checks if the user exists as a Contact or Lead in Zoho
    - Updates the existing record or creates a new Contact if none exist

    Args:
        self: The bound Celery task.
        user_id: The primary key of the user to sync with Zoho
        milestone: A milestone value to store in the 'API_calls' field

    Returns:
        A ``(module_name, record_id)`` tuple identifying the record that
        was created or updated. The chained ``tag_zoho_record`` task uses
        this to skip a follow-up search.
    """
    user = User.objects.select_related("profile").get(pk=user_id)
    milestone_payload = {"API_calls": milestone}

    # Initialize Zoho modules
    contacts_module = ContactsModule()
    contacts_module.initialize()

    leads_module = LeadsModule()
    leads_module.initialize()

    lead_records = leads_module.get_record_by_cl_id_or_email(
        emails=[user.email], cl_ids=[user.pk]
    )
    # Update the first matching Lead, if found
    if lead_records:
        payload = leads_module.build_payload_from_user(user)
        record_id = lead_records[0].get_id()
        leads_module.update_record(record_id, payload | milestone_payload)
        return ("Leads", record_id)

    # Try to find existing Zoho records
    contact_records = contacts_module.get_record_by_cl_id_or_email(
        emails=[user.email], cl_ids=[user.pk]
    )
    # Update the first matching Contact, if found
    if contact_records:
        payload = contacts_module.build_payload_from_user(user)
        record_id = contact_records[0].get_id()
        contacts_module.update_record(record_id, payload | milestone_payload)
        return ("Contacts", record_id)

    # Otherwise, create a new Contact
    payload = contacts_module.build_payload_from_user(user) | milestone_payload
    created = contacts_module.create_record(payload)
    return ("Contacts", ContactsModule.get_action_record_id(created[0]))


def _membership_tag_for_level(level: int) -> str:
    """Return the Zoho tag name for a given NeonMembershipLevel."""
    if level == NeonMembershipLevel.EDU:
        return "Student"
    return "CL Membership"


@app.task(
    bind=True,
    autoretry_for=(Timeout,),
    max_retries=3,
    interval_start=5,
    ignore_result=True,
)
def tag_zoho_record_for_membership(
    self: Task, user_id: int, level: int
) -> None:
    """Add the membership tag to the user's Zoho Lead or Contact record.

    Looks up the user in Zoho by CourtListener ID and email, preferring a
    Lead match over a Contact match (mirroring `create_or_update_zoho_account`).
    If no record is found, the task is a no-op — the record will get tagged
    next time the user shows up in Zoho.

    Args:
        self: The bound Celery task.
        user_id: The primary key of the user whose Zoho record to tag.
        level: The NeonMembershipLevel value used to choose the tag name.
    """
    user = User.objects.get(pk=user_id)
    tag_name = _membership_tag_for_level(level)

    leads_module = LeadsModule()
    contacts_module = ContactsModule()

    lead_records = leads_module.get_record_by_cl_id_or_email(
        emails=[user.email], cl_ids=[user.pk]
    )
    if lead_records:
        leads_module.add_tags(lead_records[0].get_id(), [tag_name])
        return

    contact_records = contacts_module.get_record_by_cl_id_or_email(
        emails=[user.email], cl_ids=[user.pk]
    )
    if contact_records:
        contacts_module.add_tags(contact_records[0].get_id(), [tag_name])
        return

    logger.info(
        "No Zoho Lead/Contact found for user %s; skipping membership tag.",
        user_id,
    )


@app.task(
    bind=True,
    autoretry_for=(Timeout,),
    max_retries=3,
    interval_start=5,
    ignore_result=True,
)
def tag_zoho_record(
    self: Task,
    record_info: Sequence[str | int] | None,
    level: int,
) -> None:
    """Tag a known Zoho record. Used as the second link in the API-milestone chain."""
    if not record_info:
        return  # upstream didn't find/create anything; nothing to tag
    module_name, record_id = record_info
    tag_name = _membership_tag_for_level(level)
    module = LeadsModule() if module_name == "Leads" else ContactsModule()
    module.add_tags(int(record_id), [tag_name])


@app.task(ignore_result=True)
def notify_new_or_updated_webhook(
    webhook_pk: int,
    created: bool,
) -> None:
    """Send a notification to the admins if a webhook was created or updated.

    Args:
        webhook_pk: The webhook PK that was created or updated.
        created: Whether the webhook was just created or not.
    """
    webhook = Webhook.objects.get(pk=webhook_pk)

    action = "created" if created else "updated"
    subject = f"A webhook was {action}"
    txt_template = "emails/new_or_updated_webhook.txt"
    html_template = "emails/new_or_updated_webhook.html"
    context = {"webhook": webhook, "action": action}
    msg = make_multipart_email(
        subject,
        html_template,
        txt_template,
        context,
        [a[1] for a in settings.MANAGERS],
    )
    msg.send()


@app.task(ignore_result=True)
def notify_failing_webhook(
    webhook_event_pk: int,
    failure_counter: int,
    webhook_enabled: bool,
) -> None:
    """Send a notification to the webhook user when a webhook event fails, or it has been disabled.

    Args:
        webhook_event_pk: The related webhook event PK.
        failure_counter: The current webhook event failure counter.
        webhook_enabled: Whether the webhook has been disabled.
    """
    webhook_event = WebhookEvent.objects.get(pk=webhook_event_pk)
    webhook = webhook_event.webhook
    first_name = webhook.user.first_name
    subject = f"[Action Needed]: Your {webhook.get_event_type_display()} webhook is failing."
    if not webhook_enabled:
        subject = f"[Action Needed]: Your {webhook.get_event_type_display()} webhook is now disabled."
    txt_template = "emails/failing_webhook.txt"
    html_template = "emails/failing_webhook.html"
    context = {
        "webhook": webhook,
        "webhook_event_pk": webhook_event_pk,
        "failure_counter": failure_counter,
        "first_name": first_name,
        "disabled": not webhook_enabled,
    }
    msg = make_multipart_email(
        subject, html_template, txt_template, context, [webhook.user.email]
    )
    msg.send()


def get_days_disabled(webhook: Webhook) -> str:
    """Compute and return a string saying the number of days the webhook has been disabled.

    Args:
        webhook: The related Webhook object.

    Returns:
        A string with the number of days the webhook has been disabled.
    """
    date_disabled = webhook.date_modified
    today = now()
    days = (today - date_disabled).days
    str_day = "day"
    if days > 1:
        str_day = "days"
    return f"{days} {str_day}"


@app.task(ignore_result=True)
def send_webhook_still_disabled_email(webhook_pk: int) -> None:
    """Send an email to the webhook owner when a webhook endpoint is still disabled after 1, 2, and 3 days.

    Args:
        webhook_pk: The related webhook PK.
    """
    webhook = Webhook.objects.get(pk=webhook_pk)
    first_name = webhook.user.first_name
    days_disabled = get_days_disabled(webhook)
    subject = f"[Action Needed]: Your {webhook.get_event_type_display()} webhook has been disabled for {days_disabled}."
    txt_template = "emails/webhook_still_disabled.txt"
    html_template = "emails/webhook_still_disabled.html"
    context = {
        "webhook": webhook,
        "first_name": first_name,
    }
    msg = make_multipart_email(
        subject, html_template, txt_template, context, [webhook.user.email]
    )
    msg.send()
