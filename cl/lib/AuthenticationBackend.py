"""Authentication backend and sign-in form that accept a username or email."""

import re
from typing import Any

from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import User
from django.db.models import F, QuerySet
from django.urls import reverse
from django.views.decorators.debug import sensitive_variables
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.http import HttpRequest

from cl.lib.auth import filter_by_email
from cl.lib.ratelimiter import (
    FAILED_LOGIN_LIMIT,
    count_login_attempt,
    reset_failed_login_count,
)
from cl.sso.events import record_auth_event
from cl.sso.models import AuthMethod, AuthOutcome
from cl.sso.policy import refusal_message, requirement_for_user

# There can be many accounts for a given email address. To prevent
# DOS attacks, only check this many of them, then stop.
MAX_EMAIL_CANDIDATES = 3

# The loosest test that still tells an address from a username: something, an
# "@", and a domain with a dot in it. Anything stricter risks turning away an
# address that an older validator once let into auth_user.
LOOKS_LIKE_EMAIL: re.Pattern[str] = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def accounts_for_email(email: str) -> QuerySet[User]:
    """Find the live accounts an email address reaches.

    The one definition of what "this address" means, shared by sign-in and by
    password reset so the two can't drift into disagreeing about which
    accounts an address refers to. Callers add their own ordering, limits and
    further filters.

    Args:
        email: The submitted address.

    Returns:
        A queryset of the accounts holding that address.
    """
    return (
        filter_by_email(User.objects.all(), email)
        .filter(is_active=True)
        # Stub accounts are placeholders for people who never signed up, so
        # there is nobody behind them to sign in or ask for a reset.
        .exclude(profile__stub_account=True)
    )


class EmailOrUsernameModelBackend(ModelBackend):
    """Authenticate people by username or by email address.

    Django's ModelBackend resolves credentials with an exact match on
    ``username``, which fails the many people who only remember the address
    they signed up with. This backend tries the username first and falls back
    to accounts whose email address matches, so either identifier works.

    Callers use it through ``django.contrib.auth.authenticate()`` as usual;
    there is nothing CourtListener-specific in its interface. Two caveats:

    - An email address can match several accounts, because ``auth_user.email``
      is not unique. The submitted password disambiguates them, and only
      ``MAX_EMAIL_CANDIDATES`` of them are ever checked.
    - The user it returns is not necessarily allowed to log in. As with
      ModelBackend, deciding that is the form's job: an account with a correct
      password but an unconfirmed address comes back from here so that
      ``ConfirmedEmailAuthenticationForm`` can tell its owner to go confirm it.
    """

    @sensitive_variables("password")
    def authenticate(
        self,
        request: HttpRequest | None,
        username: str | None = None,
        password: str | None = None,
        **kwargs: Any,
    ) -> User | None:
        """Find the account the submitted credentials belong to.

        The username is tried first and wins outright, because usernames may
        legally contain "@" and "." — ``victim@example.com`` is a registerable
        username. If a username matches but its password doesn't, we go on to
        the email candidates anyway, so registering a username equal to
        somebody's address can't lock that person out of email sign-in.

        Args:
            request: The request being authenticated, if there is one.
            username: What the person typed in the identifier field: a
                username, an email address, or a User (whose str() is its username).
            password: The submitted password.
            **kwargs: Unused.

        Returns:
            The matching User, or None if the credentials match nothing.
        """
        if username is None:
            username = kwargs.get(User.USERNAME_FIELD)
        if username is None or password is None:
            return None
        # PasswordConfirmForm has historically passed a User here, relying on
        # User.__str__ returning the username.
        identifier = str(username)

        by_username = self._get_by_username(identifier)
        if (
            by_username is not None
            and by_username.check_password(password)
            and self.user_can_authenticate(by_username)
        ):
            return by_username

        candidates = self._get_email_candidates(
            identifier, exclude=by_username
        )
        if by_username is None and not candidates:
            # Nothing to check the password against. Run one throwaway hash
            # so that an address with no account takes as long as an address
            # with one. This is Django's own idiom, lifted verbatim from
            # ModelBackend.authenticate(); the User is never saved, so there
            # is no stored password here for validate_password() to check.
            # nosemgrep: python.django.security.audit.unvalidated-password.unvalidated-password
            User().set_password(password)
            return None

        # Candidates come back confirmed-first, then most recently used, so
        # the first one whose password matches is the best available: a
        # confirmed account if any matched, otherwise an unconfirmed one that
        # the form will turn into a "validate your email address" message.
        # Among confirmed accounts that means the most recently used one wins,
        # which is also the account the duplicate-account merge will keep, so
        # nothing changes for the user when their accounts are later merged.
        # Stopping at the first match also means no password is ever hashed
        # needlessly.
        for candidate in candidates:
            if candidate.check_password(
                password
            ) and self.user_can_authenticate(candidate):
                return candidate
        return None

    def _get_by_username(self, identifier: str) -> User | None:
        """Look an account up by exact username.

        Args:
            identifier: The submitted identifier.

        Returns:
            The account with that username, or None.
        """
        try:
            return User.objects.get_by_natural_key(identifier)
        except User.DoesNotExist:
            return None

    def _get_email_candidates(
        self, identifier: str, exclude: User | None
    ) -> list[User]:
        """Find the accounts an email address could refer to.

        Ordered by confirmed-then-most-recently-used and capped at
        MAX_EMAIL_CANDIDATES, because every account returned costs a password
        verification.

        Unconfirmed accounts stay in the list on purpose. Dropping them would
        turn "you never confirmed your address" into a generic "wrong
        credentials", which is less helpful than what people get today.

        Args:
            identifier: The submitted identifier.
            exclude: An account already checked by username, if any, so we
                don't verify the same password against the same account twice.

        Returns:
            The candidate accounts, confirmed ones first and, within
            that, most recently used first.
        """
        # Only an address has candidates, and the query is worth skipping for
        # anything else. This also keeps an empty identifier from matching
        # every account with a blank email address, a legal value on auth_user.
        if not LOOKS_LIKE_EMAIL.match(identifier):
            return []

        candidates = (
            accounts_for_email(identifier)
            .select_related("profile")
            # Confirmed accounts first, then most recently used. Confirmed
            # first is what keeps the cap below from being weaponised: anybody
            # can point an account at an address they don't control, but only
            # somebody who reads that address can confirm it, so planted
            # accounts can never crowd a confirmed one out of the candidates.
            .order_by(
                F("profile__email_confirmed").desc(nulls_last=True),
                F("last_login").desc(nulls_last=True),
            )
        )
        if exclude is not None:
            candidates = candidates.exclude(pk=exclude.pk)
        return list(candidates[:MAX_EMAIL_CANDIDATES])


class ConfirmedEmailAuthenticationForm(AuthenticationForm):
    """Your average form, but with an additional tweak to ensure that only users with confirmed email addresses can log in.

    This is needed because we create stub accounts for people that donate and
    don't already have accounts. Without this check, people could sign up for
    accounts, log in, and see the donations of somebody that previously only
    had a stub account.

    It also throttles repeated failed sign-ins per submitted account
    identifier, so that credential stuffing can't work around the view's per-IP
    limit by spreading its guesses across many IPs.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the form."""
        super().__init__(*args, **kwargs)

    def clean(self) -> dict[str, Any]:
        """Authenticate the user, counting attempts against the identifier.

        This is Django's own ``clean()`` with an attempt counter around the
        ``authenticate()`` call. Two things are worth knowing about it:

        Over-limit attempts get the *same* error as a wrong password. A distinct
        "too many attempts" message would tell an attacker they had found a live
        account, and would tell someone hammering a stranger's address that
        their nuisance had worked.

        An over-limit attempt is refused before ``authenticate()`` runs, so it
        costs no password hashes. It still counts, but counting doesn't extend
        the window: it ends a fixed time after the first attempt in it either
        way, so nobody can hold an account's owner out by continuing to guess.

        Returns:
            The form's cleaned data.

        Raises:
            forms.ValidationError: If the credentials are wrong, the
                identifier is over its limit, or the user isn't allowed to log in.
        """
        username = self.cleaned_data.get("username")
        password = self.cleaned_data.get("password")
        if username is None or not password:
            return self.cleaned_data

        # Count first, then check the password. One unit per POST, however many
        # candidate accounts the backend has to check the password against.
        if count_login_attempt(username) > FAILED_LOGIN_LIMIT:
            raise self.get_invalid_login_error()

        self.user_cache = authenticate(
            self.request, username=username, password=password
        )
        if self.user_cache is None:
            raise self.get_invalid_login_error()

        # The password was right, so this is the account's owner, even if
        # confirm_login_allowed() turns them away for an unconfirmed email.
        reset_failed_login_count(username)
        self.confirm_login_allowed(self.user_cache)
        return self.cleaned_data

    def confirm_login_allowed(self, user: AbstractBaseUser) -> None:
        """Make sure the user may sign in with a password.

        The user must be active, have a confirmed email address, and not be
        required to sign in through SSO.

        If the given user cannot log in, this method should raise a
        ``forms.ValidationError``.

        If the given user may log in, this method should return None.
        """
        if not user.is_active:
            raise forms.ValidationError(
                self.error_messages["inactive"],
                code="inactive",
            )

        # pyrefly: ignore[missing-attribute]
        if not user.profile.email_confirmed:
            raise forms.ValidationError(
                'Please <a href="{}">validate your email address</a> to '
                "log in.".format(reverse("email_confirmation_request"))
            )

        # Checked only after the password was right, so this tells nobody
        # anything about an account they can't already sign in to.
        if isinstance(user, User) and (
            requirement := requirement_for_user(user)
        ):
            record_auth_event(
                request=self.request,
                method=AuthMethod.PASSWORD,
                outcome=AuthOutcome.REFUSED,
                user=user,
                detail=f"SSO required ({requirement.reason})",
            )
            next_url = ""
            if self.request is not None:
                next_url = self.request.POST.get(
                    "next", self.request.GET.get("next", "")
                )
            raise forms.ValidationError(
                refusal_message(requirement, user.email, next_url=next_url),
                code="sso_required",
            )
