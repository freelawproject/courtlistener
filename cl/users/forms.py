"""Forms for user profiles, registration, passwords, and webhooks."""

import re
from typing import cast
lazy from collections.abc import Iterator

from allauth.socialaccount.models import SocialAccount
from disposable_email_domains import blocklist
from django import forms
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.forms import (
    PasswordChangeForm,
    PasswordResetForm,
    SetPasswordForm,
    UserCreationForm,
)
from django.contrib.auth.models import User
from django.contrib.auth.validators import ASCIIUsernameValidator
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.forms import ModelForm
from django.urls import reverse
from django.utils.html import format_html
from hcaptcha.fields import hCaptchaField
from localflavor.us.forms import USStateField, USZipCodeField
from localflavor.us.us_states import STATE_CHOICES

from cl.api.models import Webhook, WebhookEventType, WebhookVersions
from cl.api.utils import get_selectable_webhook_versions
from cl.lib.auth import filter_by_email
from cl.lib.AuthenticationBackend import LOOKS_LIKE_EMAIL, accounts_for_email
from cl.sso.emails import emails as sso_emails
from cl.sso.events import record_auth_event
from cl.sso.models import AuthMethod, AuthOutcome, MembershipSource
from cl.sso.policy import (
    refusal_message,
    requirement_for_email,
    requirement_for_user,
    requirement_login_url,
    sso_start_url,
)
from cl.sso.sessions import sso_authenticated_within
from cl.users.models import UserProfile
from cl.users.utils import emails
lazy from cl.lib.types import EmailType


# Many forms in here use unusual autocomplete attributes. These conform with
# https://html.spec.whatwg.org/multipage/forms.html#autofill, and enables them
# to be autofilled in various ways.
class ProfileForm(ModelForm):
    """Form for editing a user's profile settings and address."""

    STATE_CHOICES = list(STATE_CHOICES)
    STATE_CHOICES.insert(0, ("", "---------"))
    state = USStateField(
        widget=forms.Select(
            choices=STATE_CHOICES,
            attrs={"class": "form-control", "autocomplete": "address-level1"},
        ),
        required=False,
    )
    zip_code = USZipCodeField(
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "postal-code"}
        ),
        required=False,
    )

    class Meta:
        model = UserProfile
        fields = (
            "employer",
            "address1",
            "address2",
            "city",
            "state",
            "zip_code",
            "is_tester",
            "docket_default_order_desc",
            "barmembership",
            "plaintext_preferred",
            "save_query_history",
        )
        widgets = {
            "employer": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "organization",
                }
            ),
            "barmembership": forms.SelectMultiple(
                attrs={"size": "8", "class": "form-control"}
            ),
            "address1": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "address-line1",
                }
            ),
            "address2": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "address-line2",
                }
            ),
            "city": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "address-level2",
                }
            ),
        }


class CleanEmailMixin:
    """Form mixin that rejects emails from blocked domains."""

    def clean_email(self):
        """Validate that the email's domain isn't blocked.

        Raises:
            forms.ValidationError: If the domain is a disposable email
                provider or in ``BLOCKED_DOMAINS``.
        """
        email = self.cleaned_data.get("email")
        user_part, domain_part = email.rsplit("@", 1)
        blocklist.update(settings.BLOCKED_DOMAINS)
        if domain_part in blocklist:
            raise forms.ValidationError(
                f"{domain_part} is a blocked email provider",
                code="bad_email_domain",
            )
        return email


class UserForm(ModelForm, CleanEmailMixin):
    """Form for editing a user's name and email."""

    email = forms.EmailField(
        required=True,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "email"}
        ),
    )

    class Meta:
        model = User
        fields = (
            "first_name",
            "last_name",
            "email",
        )
        widgets = {
            "first_name": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "given-name",
                    "required": True,
                }
            ),
            "last_name": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "family-name",
                    "required": True,
                }
            ),
        }

    def clean_email(self) -> str:
        """Refuse moving an account onto a domain that requires SSO.

        People get onto such a domain by signing in through its IdP, which
        links their account. Allowing it here would let anybody put their
        account on a firm's domain without the firm's sign-on, and pick up
        the firm's benefits. Accounts already linked to that organization
        through SSO may change between its addresses.

        :return: The cleaned address.
        :raises ValidationError: If the new address requires SSO.
        """
        email = super().clean_email()
        if email.strip().lower() == (self.instance.email or "").lower():
            return email
        requirement = requirement_for_email(email)
        if requirement is None:
            return email
        linked = requirement.organization.memberships.filter(
            user=self.instance, source=MembershipSource.SSO
        ).exists()
        if not linked:
            raise forms.ValidationError(
                refusal_message(requirement, email), code="sso_required"
            )
        return email


def validate_username_is_not_an_email(value: str) -> None:
    """Reject usernames shaped like an email address.

    ASCIIUsernameValidator permits "@" and ".", which makes somebody else's
    email address a registerable username. That interferes with signing in by
    email, and there is no non-revealing way to refuse only the addresses that
    have accounts: "that username is taken" would tell the registrant the
    address exists here. Refusing everything email-shaped is a flat rule about
    the format, so the response says nothing about what is in the database.

    The shape test is the same one the sign-in backend uses to decide whether
    an identifier is an address, so a username this accepts can never be
    mistaken for an address at sign-in. Something like "mal@ory" is fine; it
    has no domain.

    Args:
        value: The submitted username.
    """
    if LOOKS_LIKE_EMAIL.match(value):
        raise ValidationError(
            "Usernames cannot be email addresses.",
            code="username_looks_like_email",
        )


class UserCreationFormExtended(UserCreationForm, CleanEmailMixin):
    """A bit of an unusual form because instead of creating it ourselves, we are overriding the one from Django. Thus, instead of declaring everything explicitly like we normally do, we just override the specific parts we want to, after calling the super class's __init__().

    Only one account may hold an email address, but the form never reports
    that an address is taken: "this email is already in use" would let anyone
    test whether an address has an account here. Instead the form validates
    normally and records the collision in ``email_taken``, and the view is
    expected to respond exactly as it would for a successful signup while
    emailing the address owner. Usernames get no such protection because they
    are already public in tag and prayer URLs, so username collisions are
    reported as errors like any other. What usernames may not do is look like
    an email address: see validate_username_is_not_an_email.

    This check belongs on the registration form only. UserForm, which shares
    CleanEmailMixin, must not get it until existing duplicate accounts have
    been cleaned up, or those users could no longer save their settings page.
    """

    email_taken: bool

    def __init__(self, *args, **kwargs):
        """Build the form with stricter username validation, labels, and widget attributes."""
        super().__init__(*args, **kwargs)
        self.email_taken = False
        self.fields["username"].validators = [
            # Protect against homoglyph attacks
            ASCIIUsernameValidator(),
            validate_username_is_not_an_email,
        ]

        self.fields["username"].label = "User Name*"
        self.fields["email"].label = "Email Address*"
        self.fields["password1"].label = "Password*"
        self.fields["password2"].label = "Confirm Password*"
        self.fields["first_name"].label = "First Name*"
        self.fields["last_name"].label = "Last Name*"

        # Give all fields a form-control class.
        for field in self.fields.values():
            field.widget.attrs.update({"class": "form-control"})

        self.fields["username"].widget.attrs.update(
            {"class": "form-control", "autocomplete": "username"}
        )
        self.fields["email"].required = True
        self.fields["email"].widget.attrs.update({"autocomplete": "email"})
        self.fields["password1"].widget.attrs.update(
            {"autocomplete": "new-password"}
        )
        self.fields["password2"].widget.attrs.update(
            {"autocomplete": "new-password"}
        )
        self.fields["first_name"].widget.attrs.update(
            {"autocomplete": "given-name", "required": True}
        )
        self.fields["last_name"].widget.attrs.update(
            {"autocomplete": "family-name", "required": True}
        )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = (
            "username",
            "email",
            "first_name",
            "last_name",
        )
        field_classes = {
            # Django's Meta maps this to UsernameField, whose to_python()
            # NFKC-normalizes before validators run. That would fold
            # lookalikes with an ASCII decomposition (fullwidth letters,
            # ligatures) into ASCII and let ASCIIUsernameValidator accept
            # them, so a plain CharField keeps them rejected instead.
            "username": forms.CharField,
        }

    def _email_is_taken(self, value: str) -> bool:
        """Report whether an account other than the bound instance holds `value` as its email address.

        Address matching goes through filter_by_email, the one definition of
        "same address" that sign-in, confirmation and password reset share, so
        a duplicate this misses can't be one the LOWER(email) index or the
        sign-in backend would catch.

        The bound instance is excluded so that claiming a stub account, where
        the form is bound to the stub that already holds the address, is not
        mistaken for a duplicate. Other stubs holding the address don't count
        either: nobody can sign in to a stub, so one is never a reason to
        refuse a signup, and the view binds the form to a stub whenever one
        exists.

        Args:
            value: The string to compare against the email column.

        Returns:
            True if some other, non-stub account already has that address.
        """
        users = filter_by_email(
            User.objects.exclude(profile__stub_account=True), value
        )
        if self.instance.pk:
            users = users.exclude(pk=self.instance.pk)
        return users.exists()

    def clean_email(self) -> str:
        """Run the shared email checks, then record whether another account already holds this address in ``email_taken``.

        A taken address is deliberately not a validation error. See the class
        docstring for why.
        """
        email = super().clean_email()
        # Whether a domain uses SSO is public, so saying so here doesn't
        # reveal whether this address has an account.
        if requirement := requirement_for_email(email):
            raise forms.ValidationError(
                refusal_message(requirement, email), code="sso_required"
            )
        self.email_taken = self._email_is_taken(email)
        return email

    def clean_first_name(self):
        """Validate that the first name has no special characters.

        Raises:
            forms.ValidationError: If the first name contains special
                characters such as ``!``, ``@``, or ``.``.
        """
        # pyrefly:ignore[bad-assignment]
        first_name: str = self.cleaned_data.get("first_name")
        if re.search(r"""[!"#$%&()*+,./:;<=>?@[\]_{|}~]+""", first_name):
            raise forms.ValidationError(
                "First name must not contain any special characters."
            )
        return first_name


class EmailConfirmationForm(forms.Form):
    """Form for requesting an email confirmation link."""

    email = forms.EmailField(
        widget=forms.EmailInput(
            attrs={
                "class": "form-control input-lg",
                "placeholder": "Your Email Address",
                "autocomplete": "email",
                "autofocus": "on",
            }
        ),
        required=True,
    )


class OptInConsentForm(forms.Form):
    """Captcha-protected form for agreeing to the terms when creating an account."""

    consent = forms.BooleanField(
        error_messages={
            "required": "To create a new account, you must agree below.",
        },
        required=True,
    )
    hcaptcha = hCaptchaField()


class PasswordConfirmForm(forms.Form):
    """Re-prompts the logged-in user for their password as a guard.

    Used by views that perform irreversible operations on the user's account
    (deleting it, rotating their API token, etc.).
    """

    password = forms.CharField(
        label="Confirm your password to continue...",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control input-lg",
                "placeholder": "Your password...",
                "autocomplete": "off",
                "autofocus": "on",
            },
        ),
    )

    def __init__(self, request=None, *args, **kwargs):
        """Keep the request for ``clean``.

        SSO accounts confirm with a recent IdP sign-in instead of a password.
        ``uses_sso`` tells the template to hide the password field.
        """
        self.request = request
        super().__init__(*args, **kwargs)
        self.uses_sso = False
        self.sso_reauth_url = ""
        user = getattr(request, "user", None)
        if request is None or user is None or not user.is_authenticated:
            return
        requirement = requirement_for_user(user)
        if user.has_usable_password() and requirement is None:
            return
        self.uses_sso = True
        self.fields["password"].required = False
        next_url = request.get_full_path()
        self.sso_reauth_url = (
            requirement_login_url(
                requirement, email=user.email, next_url=next_url
            )
            if requirement
            else sso_start_url(email=user.email, next_url=next_url)
        )

    def clean_password(self) -> dict[str, str]:
        """Validate that the password, if given, is the logged-in user's.

        Accounts that use SSO must have signed in through their IdP within
        ``SSO_REAUTHENTICATION_SECONDS`` instead.

        Returns:
            The form's cleaned data.

        Raises:
            ValidationError: If the password doesn't authenticate the
                logged-in user, or an SSO account hasn't signed in recently.
        """
        if self.uses_sso:
            if self.request is None or not sso_authenticated_within(
                self.request, settings.SSO_REAUTHENTICATION_SECONDS
            ):
                raise ValidationError(
                    format_html(
                        'For your security, <a href="{}">sign in again '
                        "through your organization</a>, then come back here "
                        "within {} minutes.",
                        self.sso_reauth_url,
                        settings.SSO_REAUTHENTICATION_SECONDS // 60,
                    )
                )
            return self.cleaned_data

        password = self.cleaned_data["password"]

        if password:
            # Pass the username, not the User, and check what comes back:
            # authenticate() also resolves email addresses, and this is a
            # re-prompt for *this* account, not an identity lookup. Without the
            # identity check, somebody whose username happened to be another
            # person's email address could clear this guard with that person's
            # password.
            user = authenticate(
                self.request,
                username=self.request.user.get_username(),
                password=password,
            )
            if user is None or user.pk != self.request.user.pk:
                raise ValidationError(
                    "Your password was invalid. Please try again."
                )

        return self.cleaned_data


class CustomPasswordChangeForm(PasswordChangeForm):
    """A form that lets a user change his/her password by entering their old password. Overrides Django default form to allow the customization of attributes."""

    old_password = forms.CharField(
        label="Old password",
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "autocomplete": "current-password",
            }
        ),
    )
    new_password1 = forms.CharField(
        label="New password",
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "new-password"}
        ),
    )
    new_password2 = forms.CharField(
        label="New password confirmation",
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "new-password"}
        ),
    )


class CustomPasswordResetForm(PasswordResetForm):
    """A simple subclassing of a Django form in order to change class attributes."""

    def __init__(self, *args, **kwargs):
        """Build the form with an empty account cache and styled email widget."""
        super().__init__(*args, **kwargs)
        # Set by accounts_at_address(), which is asked the same question more
        # than once per request.
        self._accounts: list[User] = []
        self._accounts_at: str | None = None

        self.fields["email"].widget.attrs.update(
            {
                "class": "form-control input-lg",
                "placeholder": "Your Email Address",
                "autocomplete": "email",
            }
        )

    def accounts_at_address(self, email: str) -> list[User]:
        """Find the accounts a reset request for an address could act on.

        The accounts Django would consider — active, with a usable password —
        minus stubs, which have no usable password anyway, plus accounts SSO
        created without a password. Includes accounts
        whose address nobody has proven they own, so it answers "is there an
        account here?" rather than "may this address have a reset link?". Use
        ``get_users()`` for the latter.

        Cached, because Django's ``save()`` calls ``get_users()`` again after
        we have already asked, and this is an unauthenticated endpoint that
        shouldn't run the same query three times per request.

        Args:
            email: The submitted address.

        Returns:
            The matching accounts, each with its profile loaded.
        """
        if self._accounts_at != email:
            candidates = list(
                accounts_for_email(email).select_related("profile")
            )
            # SSO creates accounts without a password. Once SSO no longer
            # applies to one (its domain stopped requiring SSO, or support
            # moved it to a personal address), a reset is how its owner sets
            # one. Other passwordless accounts, such as bots, stay excluded.
            passwordless = [
                u.pk for u in candidates if not u.has_usable_password()
            ]
            sso_created = set(
                SocialAccount.objects.filter(
                    user_id__in=passwordless
                ).values_list("user_id", flat=True)
                if passwordless
                else []
            )
            self._accounts = [
                user
                for user in candidates
                if user.has_usable_password() or user.pk in sso_created
            ]
            self._accounts_at = email
        return self._accounts

    def confirmed_accounts_at_address(self, email: str) -> list[User]:
        """Narrow ``accounts_at_address()`` to the ones that confirmed it.

        The only place that reads ``profile``. Kept beside the fetch that
        select-relates it, so the two can't drift apart and turn this into a
        query per account.

        Args:
            email: The submitted address.

        Returns:
            The accounts at that address that have confirmed it.
        """
        return [
            user
            for user in self.accounts_at_address(email)
            if user.profile.email_confirmed  # pyrefly: ignore[missing-attribute]
        ]

    def get_users(self, email: str) -> Iterator[User]:
        """Return the accounts allowed to receive a reset link.

        Narrower than Django's version, which mails any active account with a
        usable password: we also require the address to be confirmed.

        Without that, somebody can point their own account at an address they
        don't control and have us mail a reset token to whoever reads it. The
        owner, primed by a phishing message, resets that password and starts
        using the account believing it's theirs — while the person who set it
        up keeps the account's API token and quota. Changing an address clears
        ``email_confirmed`` (see ``cl.users.views.view_settings``), so this
        check bites the moment the address is repointed.

        Accounts that must sign in through SSO never get one: a reset would
        give them a password their organization's policy forbids.

        Args:
            email: The submitted address.

        Returns:
            The accounts to mail a reset link to.
        """
        return iter(
            user
            for user in self.confirmed_accounts_at_address(email)
            if requirement_for_user(user) is None
        )

    def save(self, *args, **kwargs) -> None:
        """Send whichever of three emails fits the submitted address.

        The response is the same either way, so this can't be used to test
        whether an address has an account; only the inbox's owner learns
        anything, and only about their own address.

        - A confirmed account: the usual reset link.
        - Only unconfirmed accounts: a note pointing at the confirmation page.
          They can't have a reset link (see ``get_users()``), and confirming
          is what unblocks both signing in and resetting, so this is a way out
          rather than a dead end. Deliberately a plain link to the form and
          not a live activation key: minting one here would let an
          unauthenticated request rotate an account's pending key at will,
          and would put a working token in an inbox nobody has yet proven
          they own.
        - Nothing at all: the "no account found" note we've always sent.

        Before any of those, an address that may only be used through SSO
        (or whose confirmed accounts all must use SSO) gets a "sign in with
        your organization's SSO" note instead of a reset link.
        """
        recipient_addr = self.cleaned_data["email"]
        accounts = self.accounts_at_address(recipient_addr)
        confirmed = self.confirmed_accounts_at_address(recipient_addr)
        resettable = list(self.get_users(recipient_addr))
        # Accounts left in ``resettable`` are on their organization's SSO
        # exception list, so they still get their link.
        requirement = None
        if not resettable:
            requirement = requirement_for_email(recipient_addr) or (
                requirement_for_user(confirmed[0]) if confirmed else None
            )
        if requirement is not None:
            record_auth_event(
                request=kwargs.get("request"),
                method=AuthMethod.PASSWORD_RESET,
                outcome=AuthOutcome.REFUSED,
                user=confirmed[0] if confirmed else None,
                identifier=recipient_addr,
                detail=f"SSO required ({requirement.reason})",
            )
            sso_email = sso_emails["sign_in_with_sso"]
            send_mail(
                sso_email["subject"],
                sso_email["body"]
                % (
                    requirement.organization.name,
                    requirement_login_url(requirement, email=recipient_addr),
                    f"{reverse('contact')}?issue_type=support",
                ),
                sso_email["from_email"],
                [recipient_addr],
            )
            return
        if resettable:
            super().save(*args, **kwargs)
            return

        email: EmailType
        if len(accounts) > 0:
            # Every match is unconfirmed, or the branch above would have run.
            email = emails["reset_needs_confirmation"]
            body = email["body"] % reverse("email_confirmation_request")
        else:
            email = emails["no_account_found"]
            body = email["body"] % ("password reset", reverse("register"))
        send_mail(
            email["subject"], body, email["from_email"], [recipient_addr]
        )


class CustomSetPasswordForm(SetPasswordForm):
    """A simple subclassing of a Django form in order to change class attributes."""

    def __init__(self, user, *args, **kwargs):
        """Build the form with styled password widgets."""
        super().__init__(user, *args, **kwargs)

        self.fields["new_password1"].widget.attrs.update(
            {
                "class": "form-control",
                "autocomplete": "new-password",
                "autofocus": "on",
            }
        )
        self.fields["new_password2"].widget.attrs.update(
            {"class": "form-control", "autocomplete": "new-password"}
        )


class WebhookForm(ModelForm):
    """Form for creating or updating a webhook."""

    def __init__(self, update=None, request_user=None, *args, **kwargs):
        """Build the form, limiting the event type and version choices.

        When updating, only the webhook's current event type and version are
        offered, read-only. When creating, v3 is offered only when
        SCOTUS_ALERT_WEBHOOKS_ENABLED is on, and an event type is shown only
        if the user still lacks a webhook for it in one of those versions.
        """
        super().__init__(*args, **kwargs)

        # Determine the webhook type options to show accordingly.
        if update:
            # If we're updating an existing webhook, we only want to show the
            # webhook type that matches the current webhook.
            instance_type = [
                i
                for i in WebhookEventType.choices
                if i[0] == self.instance.event_type
            ]
            instance_version = [
                i
                for i in WebhookVersions.choices
                if i[0] == self.instance.version
            ]
            self.fields["event_type"].choices = instance_type
            self.fields["event_type"].widget.attrs["readonly"] = True
            self.fields["version"].choices = instance_version
            self.fields["version"].widget.attrs["readonly"] = True

        else:
            # If we're creating a new webhook, show the webhook type options
            # that are available for the user. One webhook for each event type
            # is allowed.
            webhooks = request_user.webhooks.all()
            used_version_types = [
                f"{w.event_type}_{w.version}" for w in webhooks
            ]
            # v3 exists for SCOTUS alerts, so it launches with them.
            version_choices = get_selectable_webhook_versions(
                WebhookVersions.v3, settings.SCOTUS_ALERT_WEBHOOKS_ENABLED
            )
            available_type_choices = {
                w_type
                for w_type in WebhookEventType.choices
                for w_version in version_choices
                if f"{w_type[0]}_{w_version[0]}" not in used_version_types
            }
            self.fields["event_type"].choices = available_type_choices
            cast(
                "forms.ChoiceField", self.fields["version"]
            ).choices = version_choices

    class Meta:
        model = Webhook
        fields = (
            "url",
            "event_type",
            "enabled",
            "version",
        )
        widgets = {
            "event_type": forms.Select(
                attrs={"class": "form-control"},
            ),
            "url": forms.TextInput(
                attrs={"class": "form-control"},
            ),
            "enabled": forms.CheckboxInput(
                attrs={"class": "webhook-checkbox"},
            ),
            "version": forms.Select(
                attrs={"class": "form-control"},
            ),
        }
