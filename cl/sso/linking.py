"""What happens when somebody signs in through an organization's IdP.

``resolve_sso_login`` runs before allauth logs anybody in. It finds or
creates the CourtListener account for the IdP identity, links them, and
records the person's place in the organization. Two of its rules are easy
to miss:

- A new link is only ever made to a *confirmed* account. Anybody can point
  an account at an address they don't own; only somebody who reads that
  address can confirm it. Linking to an unconfirmed account would hand an
  SSO user an account somebody else may have planted (and still holds the
  API token for), so in that case a fresh account is made and support is
  told about the duplicate.
- An account already linked to a *different* identity from the same IdP is
  never linked automatically. IdPs reuse addresses when people leave, so a
  new person with an old address must not inherit the old person's account.
- A new identity is never linked to an account that already exists until
  somebody enters the code we email to that account, in the same browser.
  Many IdPs let people or delegated admins edit the address they send, so
  the address alone doesn't prove who is signing in.
- No account is made (or stub upgraded) until the person agrees to the same
  terms registration asks for (see ``start_pending_signup``).
"""

import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, cast

from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.mail import mail_managers, send_mail
from django.db import transaction
from django.db.models import F
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
lazy from django.http import HttpRequest

from cl.lib.auth import filter_by_email
from cl.lib.AuthenticationBackend import accounts_for_email
from cl.sso.emails import emails
from cl.sso.events import record_auth_event
from cl.sso.models import (
    AuthMethod,
    AuthOutcome,
    MembershipRole,
    MembershipSource,
    Organization,
    OrganizationMembership,
    SSOConnection,
)
from cl.sso.policy import email_domain, sso_start_url
from cl.sso.throttles import sync_user_throttles
from cl.users.models import UserProfile
from cl.users.tasks import create_neon_account, update_neon_account

logger = logging.getLogger(__name__)

# The request attribute that carries what happened from resolve_sso_login to
# the user_logged_in handler in cl.sso.signals.
SSO_LOGIN_ATTR = "_cl_sso_login"

# Where a link waiting for its emailed code is kept in the session.
PENDING_LINK_KEY = "sso_pending_link"
PENDING_LINK_SECONDS = 15 * 60
MAX_CODE_ATTEMPTS = 5

# Where a sign-up waiting for the person's consent is kept in the session.
PENDING_SIGNUP_KEY = "sso_pending_signup"
PENDING_SIGNUP_SECONDS = 15 * 60
# Set on the request once the person has agreed to the terms.
SSO_CONSENT_ATTR = "_cl_sso_consent"


@dataclass
class SSOLoginResult:
    """What ``resolve_sso_login`` decided, for the post-login handler."""

    connection: SSOConnection
    outcome: str


class SSORefusal(Exception):
    """Raised inside ``resolve_sso_login`` to stop a login.

    Caught outside the database transaction, so the audit record of the
    refusal survives the rollback of anything the login had started.
    """

    def __init__(
        self,
        reason: str,
        detail: str,
        connection: SSOConnection | None = None,
        user: User | None = None,
    ) -> None:
        """Describe the refusal.

        :param reason: A message for the person, shown on the error page.
        :param detail: A note for the audit log.
        :param connection: The connection the login came through, if known.
        :param user: The account involved, if any.
        """
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.connection = connection
        self.user = user


class SSOLinkPending(Exception):
    """Raised inside ``resolve_sso_login`` to hold a link for its code.

    A new identity would be linked to an account that already exists. Its
    owner confirms with an emailed code first (see ``start_pending_link``).
    """

    def __init__(self, user: User, confirmed_count: int = 1) -> None:
        """Describe the link.

        :param user: The existing account or stub.
        :param confirmed_count: How many confirmed accounts share the address.
        """
        super().__init__(user.pk)
        self.user = user
        self.confirmed_count = confirmed_count


class SSOConsentRequired(Exception):
    """Raised inside ``resolve_sso_login`` before it makes an account.

    The person hasn't agreed to the terms yet (see ``start_pending_signup``).
    """


def require_consent(request: HttpRequest) -> None:
    """Stop an SSO login that would make an account without consent.

    :param request: The current request.
    :raises SSOConsentRequired: If the person hasn't agreed to the terms.
    """
    if not getattr(request, SSO_CONSENT_ATTR, False):
        raise SSOConsentRequired


def refusal_response(
    request: HttpRequest, refusal: SSORefusal
) -> ImmediateHttpResponse:
    """Log a refused SSO login and build the error page that stops it.

    :param request: The current request.
    :param refusal: Why the login was refused.
    :return: An ImmediateHttpResponse for the caller to raise.
    """
    record_auth_event(
        request=request,
        method=AuthMethod.SSO,
        outcome=AuthOutcome.REFUSED,
        # The account may have been created in the rolled-back transaction.
        user=refusal.user if refusal.user and refusal.user.pk else None,
        connection=refusal.connection,
        detail=refusal.detail,
    )
    response = TemplateResponse(
        request,
        "sso/error.html",
        {"reason": refusal.reason, "private": True},
        status=403,
    )
    return ImmediateHttpResponse(response)


def get_connection(sociallogin: SocialLogin) -> SSOConnection | None:
    """Find the enabled organization connection a login came through.

    :param sociallogin: The pending login.
    :return: The connection, or None if the IdP isn't tied to an
    organization, is switched off, or shares its provider ID with another
    connection.
    """
    # allauth keys identities on (provider ID, uid), so two IdPs sharing a
    # provider ID could sign in as each other's people.
    connections = list(
        SSOConnection.objects.filter(
            social_app__provider_id=sociallogin.account.provider,
            is_enabled=True,
        ).select_related("organization", "social_app")[:2]
    )
    return connections[0] if len(connections) == 1 else None


def social_user(sociallogin: SocialLogin) -> User:
    """Return the account a pending login carries.

    allauth always fills this in before ``pre_social_login``: the linked
    account for a known identity, or an unsaved ``User`` built from the
    IdP's claims for a new one.

    :param sociallogin: The pending login.
    :return: The account.
    """
    return cast("User", sociallogin.user)


def asserted_email(sociallogin: SocialLogin) -> str:
    """Return the address the IdP vouched for, lowercased.

    allauth never copies it onto ``sociallogin.user``, because
    ACCOUNT_USER_MODEL_EMAIL_FIELD is None.

    :param sociallogin: The pending login.
    :return: The address, or "" if the IdP sent none.
    """
    if sociallogin.email_addresses:
        return sociallogin.email_addresses[0].email.strip().lower()
    return ""


def generate_username(email: str) -> str:
    """Make an unused username for an account created by SSO.

    Based on the address's local part, restricted to the characters
    registration allows, and never shaped like an address (see
    ``validate_username_is_not_an_email``).

    :param email: The person's address.
    :return: A username nobody has.
    """
    base = re.sub(r"[^A-Za-z0-9_.+-]", "", email.partition("@")[0])[:30]
    base = base or "user"
    candidate = base
    while User.objects.filter(username=candidate).exists():
        candidate = f"{base}-{secrets.randbelow(10**6):06d}"
    return candidate


def best_confirmed_account(email: str) -> tuple[User | None, int]:
    """Pick the existing account an SSO login should link to.

    The same choice sign-in makes (``EmailOrUsernameModelBackend``): most
    recently used first, among accounts that confirmed the address.

    :param email: The address the IdP vouched for.
    :return: The account (or None) and how many confirmed accounts matched.
    """
    candidates = list(
        accounts_for_email(email)
        .filter(profile__email_confirmed=True)
        .order_by(F("last_login").desc(nulls_last=True))
    )
    return (candidates[0] if candidates else None), len(candidates)


def sync_neon_on_commit(user: User, profile: UserProfile) -> None:
    """Create or update the person's Neon account once the login commits.

    The same sync confirming an address by email does.

    :param user: The account that was confirmed.
    :param profile: Its profile, for the Neon account id.
    """
    if settings.DEVELOPMENT:
        return
    task = (
        update_neon_account if profile.neon_account_id else create_neon_account
    )
    transaction.on_commit(lambda: task.delay(user.pk), robust=True)


def upgrade_stub(
    stub: User, email: str, first_name: str, last_name: str
) -> User:
    """Turn a stub account (a donor or Neon member) into a real one.

    The same upgrade ``register`` does, without a password: the person signs
    in through their IdP.

    :param stub: The stub account holding the address.
    :param email: The address the IdP vouched for.
    :param first_name: The person's first name from the IdP, if any.
    :param last_name: The person's last name from the IdP, if any.
    :return: The upgraded account.
    """
    stub.username = generate_username(email)
    stub.is_active = True
    stub.first_name = first_name or stub.first_name
    stub.last_name = last_name or stub.last_name
    stub.set_unusable_password()
    stub.save()
    profile = UserProfile.objects.get(user=stub)
    profile.stub_account = False
    profile.email_confirmed = True
    profile.save()
    sync_neon_on_commit(stub, profile)
    return stub


def create_account(sociallogin: SocialLogin, email: str) -> User:
    """Create a confirmed account for somebody new to CourtListener.

    The IdP and the domain verification vouch for the address, so it starts
    confirmed. There is no password; the person signs in through their IdP.

    :param sociallogin: The pending login, for the person's name.
    :param email: The address the IdP vouched for.
    :return: The new account.
    """
    user = User.objects.create_user(
        generate_username(email),
        email,
        first_name=social_user(sociallogin).first_name or "",
        last_name=social_user(sociallogin).last_name or "",
    )
    user.set_unusable_password()
    user.save()
    profile = UserProfile.objects.create(user=user, email_confirmed=True)
    sync_neon_on_commit(user, profile)
    return user


def flag_for_support(
    request: HttpRequest,
    connection: SSOConnection,
    user: User,
    detail: str,
) -> None:
    """Tell FLP support about an account that needs a person to look at it.

    :param request: The current request.
    :param connection: The connection the login came through.
    :param user: The account that was linked or created.
    :param detail: What support should look at.
    """
    record_auth_event(
        request=request,
        method=AuthMethod.SSO,
        outcome=AuthOutcome.FLAGGED,
        user=user,
        connection=connection,
        detail=detail,
    )
    subject = f"SSO: duplicate accounts for {user.email}"
    body = (
        f"{detail}\n\nAccount used: {user.username} (id {user.pk}), "
        f"organization: {connection.organization}.\n\nSee the duplicate "
        "accounts SOP on wiki.free.law."
    )
    # Only once the link is committed; a refused login sends nothing.
    transaction.on_commit(lambda: mail_managers(subject, body), robust=True)


def refuse_if_linked(user: User, connection: SSOConnection) -> None:
    """Refuse to link an account another identity at this IdP already has.

    :param user: The account a new IdP identity would be linked to.
    :param connection: The connection the login came through.
    :raises SSORefusal: If the account is already linked to this IdP.
    """
    if SocialAccount.objects.filter(
        user=user, provider=connection.provider_id
    ).exists():
        raise SSORefusal(
            "This address belongs to a CourtListener account that is "
            "already linked to a different person in your "
            "organization's sign-on. Please contact us.",
            "address already linked to another IdP subject",
            connection=connection,
            user=user,
        )


def find_or_create_account(
    request: HttpRequest,
    sociallogin: SocialLogin,
    connection: SSOConnection,
    email: str,
) -> User:
    """Make an account for a newly seen IdP identity.

    :param request: The current request.
    :param sociallogin: The pending login.
    :param connection: The connection it came through.
    :param email: The address the IdP vouched for.
    :return: The new account.
    :raises SSOLinkPending: If an account already holds the address.
    :raises SSORefusal: If that account can't be linked safely.
    :raises SSOConsentRequired: If an account would be made or a stub
    upgraded before the person agreed to the terms.
    """
    user, confirmed_count = best_confirmed_account(email)
    if user is not None:
        refuse_if_linked(user, connection)
        raise SSOLinkPending(user, confirmed_count)

    # Only active stubs (donors and Neon members). Deleted accounts are
    # inactive stubs that keep their address, and must not go to whoever
    # holds the address next.
    stub = (
        filter_by_email(
            User.objects.filter(is_active=True, profile__stub_account=True),
            email,
        )
        .select_related("profile")
        .order_by("pk")
        .first()
    )
    if stub is not None:
        refuse_if_linked(stub, connection)
        # Upgrading a stub is registering; its owner never agreed.
        require_consent(request)
        raise SSOLinkPending(stub)

    require_consent(request)
    user = create_account(sociallogin, email)
    if accounts_for_email(email).exclude(pk=user.pk).exists():
        flag_for_support(
            request,
            connection,
            user,
            "Unconfirmed accounts already used this address, so SSO made a "
            "new account instead of linking one of them.",
        )
    return user


def join_organization(
    user: User, organization: Organization
) -> OrganizationMembership:
    """Record an SSO login in the person's organization membership.

    Creates the membership on the first login, gives the person a seat if
    one is free, and notifies the organization's admins and FLP when the
    seats run out.

    :param user: Who signed in.
    :param organization: The organization they signed in through.
    :return: The membership.
    """
    membership, created = OrganizationMembership.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={"source": MembershipSource.SSO, "has_seat": False},
    )
    gained_seat = False
    if not membership.has_seat and organization.seat_limit is not None:
        # Lock the organization so simultaneous sign-ins can't both take the
        # last seat.
        Organization.objects.select_for_update().filter(
            pk=organization.pk
        ).first()
        # Another sign-in by this person may have taken the seat meanwhile.
        membership.refresh_from_db(fields=["has_seat"])
    if not membership.has_seat and organization.has_free_seat():
        membership.has_seat = True
        gained_seat = True
    membership.last_sso_login = timezone.now()
    membership.save()

    if gained_seat:
        transaction.on_commit(lambda: sync_user_throttles(user), robust=True)
    elif created:
        transaction.on_commit(
            lambda: notify_seat_limit(user, organization), robust=True
        )
    return membership


def notify_seat_limit(user: User, organization: Organization) -> None:
    """Tell the organization's admins and FLP that the seats ran out.

    :param user: The person who didn't get a seat.
    :param organization: Their organization.
    """
    admins = list(
        organization.memberships.filter(role=MembershipRole.ADMIN)
        .select_related("user")
        .values_list("user__email", flat=True)
    )
    email = emails["seat_limit_reached"]
    subject = email["subject"] % organization.name
    body = email["body"] % (
        user.email,
        organization.name,
        organization.seat_limit,
        f"{reverse('contact')}?issue_type=support",
    )
    if admins:
        send_mail(subject, body, email["from_email"], admins)
    mail_managers(subject, body)


def _link_in_transaction(
    request: HttpRequest,
    sociallogin: SocialLogin,
    connection: SSOConnection,
    email: str,
) -> tuple[User, str]:
    """Do the database work of ``resolve_sso_login``.

    Runs inside a transaction, so a refusal raised part way through undoes
    any account it created or linked.

    :param request: The current request.
    :param sociallogin: The pending login.
    :param connection: The connection it came through.
    :param email: The address the IdP vouched for.
    :return: The account and the ``AuthOutcome``.
    :raises SSORefusal: If the login must not go ahead.
    """
    organization = connection.organization
    on_verified_domain = organization.domains.filter(
        domain=email_domain(email), verified_at__isnull=False
    ).exists()

    if sociallogin.is_existing:
        user = social_user(sociallogin)
        outcome = AuthOutcome.SUCCESS
    else:
        # A new identity may only claim an address on a domain this
        # organization has proven it controls. Otherwise any IdP could
        # assert anybody's address and take over their account.
        if not email or not on_verified_domain:
            raise SSORefusal(
                "Your sign-on returned an address that isn't on one of "
                f"{organization.name}'s verified domains, so it can't be "
                "used with CourtListener. Please contact your IT team.",
                f"unverified domain {email_domain(email)!r}",
                connection=connection,
            )
        user = find_or_create_account(request, sociallogin, connection, email)
        outcome = AuthOutcome.CREATED
        sociallogin.connect(request, user)

    profile = UserProfile.objects.filter(user=user).first()
    if not user.is_active or profile is None or profile.stub_account:
        raise SSORefusal(
            "This CourtListener account has been deactivated or deleted. "
            "Please contact us.",
            "inactive or stub account",
            connection=connection,
            user=user,
        )

    # The IdP vouches for the address on its organization's verified
    # domain, which is as good as clicking a confirmation link.
    if (
        not profile.email_confirmed
        and on_verified_domain
        and user.email.strip().lower() == email
    ):
        profile.email_confirmed = True
        profile.save(update_fields=["email_confirmed"])
        sync_neon_on_commit(user, profile)

    join_organization(user, organization)
    return user, outcome


def resolve_sso_login(request: HttpRequest, sociallogin: SocialLogin) -> None:
    """Decide which account an SSO login signs in to, and link it.

    Called from ``SocialAccountAdapter.pre_social_login``. On return,
    ``sociallogin`` is backed by a saved, linked account and allauth goes on
    to log it in. What happened is left on the request for the
    ``user_logged_in`` handler in ``cl.sso.signals``.

    :param request: The current request.
    :param sociallogin: The pending login.
    :raises ImmediateHttpResponse: To stop the login with an error page.
    """
    connection = get_connection(sociallogin)
    if connection is None:
        raise refusal_response(
            request,
            SSORefusal(
                "Single sign-on isn't set up for this organization. Please "
                "contact us.",
                "no enabled connection for provider "
                f"{sociallogin.account.provider}",
            ),
        )
    email = asserted_email(sociallogin)

    try:
        with transaction.atomic():
            user, outcome = _link_in_transaction(
                request, sociallogin, connection, email
            )
    except SSORefusal as refusal:
        raise refusal_response(request, refusal)
    except SSOLinkPending as pending:
        raise start_pending_link(request, sociallogin, connection, pending)
    except SSOConsentRequired:
        raise start_pending_signup(request, sociallogin)

    if outcome != AuthOutcome.SUCCESS:
        record_auth_event(
            request=request,
            method=AuthMethod.SSO,
            outcome=outcome,
            user=user,
            connection=connection,
        )
    setattr(
        request,
        SSO_LOGIN_ATTR,
        SSOLoginResult(connection=connection, outcome=outcome),
    )


def start_pending_signup(
    request: HttpRequest, sociallogin: SocialLogin
) -> ImmediateHttpResponse:
    """Park a login that would make an account until the person consents.

    The consent page (``sso_consent``) replays the login once they agree.
    It covers both ways in, the continue page and IdP-initiated sign-in.

    :param request: The current request.
    :param sociallogin: The pending login.
    :return: A redirect to the consent page, for the caller to raise.
    """
    request.session[PENDING_SIGNUP_KEY] = {
        "sociallogin": sociallogin.serialize(),
        "expires_at": int(time.time()) + PENDING_SIGNUP_SECONDS,
    }
    return ImmediateHttpResponse(HttpResponseRedirect(reverse("sso_consent")))


def start_pending_link(
    request: HttpRequest,
    sociallogin: SocialLogin,
    connection: SSOConnection,
    pending: SSOLinkPending,
) -> ImmediateHttpResponse:
    """Park a link in this browser's session and email the account a code.

    Binding the link to the session is what makes the code safe: somebody
    whose IdP asserts another person's address never sees the code, and the
    account's owner entering it in their own browser links nothing.

    :param request: The current request.
    :param sociallogin: The pending login.
    :param connection: The connection it came through.
    :param pending: The account the identity would be linked to.
    :return: A redirect to the code page, for the caller to raise.
    """
    user = pending.user
    code = f"{secrets.randbelow(1_000_000):06d}"
    person = social_user(sociallogin)
    request.session[PENDING_LINK_KEY] = {
        "user_id": user.pk,
        "email": asserted_email(sociallogin),
        "connection_id": connection.pk,
        "provider": sociallogin.account.provider,
        "uid": sociallogin.account.uid,
        "first_name": person.first_name or "",
        "last_name": person.last_name or "",
        "confirmed_count": pending.confirmed_count,
        "next": sociallogin.state.get("next") or "",
        "code_hash": make_password(code),
        "expires_at": int(time.time()) + PENDING_LINK_SECONDS,
        "attempts": 0,
    }
    email = emails["link_code"]
    try:
        send_mail(
            email["subject"],
            email["body"]
            % (
                user.first_name or user.username,
                connection.organization.name,
                user.username,
                code,
            ),
            email["from_email"],
            [user.email],
        )
    except Exception:
        logger.exception("Couldn't send the SSO link code to %s", user.pk)
        del request.session[PENDING_LINK_KEY]
        return ImmediateHttpResponse(
            TemplateResponse(
                request,
                "sso/error.html",
                {
                    "reason": "We couldn't email your confirmation code. "
                    "Please try again in a few minutes.",
                    "private": True,
                },
                status=503,
            )
        )
    return ImmediateHttpResponse(
        HttpResponseRedirect(reverse("sso_confirm_link"))
    )


def finish_pending_link(
    request: HttpRequest, pending: dict[str, Any]
) -> SSOConnection:
    """Link the identity ``start_pending_link`` parked.

    Call only once its code checks out. The person then signs in through
    their IdP as usual.

    :param request: The current request.
    :param pending: What ``start_pending_link`` put in the session.
    :return: The connection the identity was linked through.
    :raises SSORefusal: If the link is no longer safe to make.
    """
    connection = (
        SSOConnection.objects.select_related("organization")
        .filter(pk=pending["connection_id"], is_enabled=True)
        .first()
    )
    user = User.objects.filter(pk=pending["user_id"], is_active=True).first()
    if (
        connection is None
        or user is None
        or user.email.strip().lower() != pending["email"]
    ):
        raise SSORefusal(
            "This account changed while we waited for your code. Please "
            "sign in again.",
            "pending link target changed",
            connection=connection,
            user=user,
        )
    with transaction.atomic():
        # Either side may have been linked elsewhere in the meantime.
        refuse_if_linked(user, connection)
        if SocialAccount.objects.filter(
            provider=pending["provider"], uid=pending["uid"]
        ).exists():
            raise SSORefusal(
                "Your sign-on is already linked to another CourtListener "
                "account. Please contact us.",
                "IdP subject already linked",
                connection=connection,
                user=user,
            )
        outcome = AuthOutcome.LINKED
        if UserProfile.objects.filter(user=user, stub_account=True).exists():
            upgrade_stub(
                user,
                pending["email"],
                pending["first_name"],
                pending["last_name"],
            )
            outcome = AuthOutcome.CREATED
        SocialAccount.objects.create(
            user=user, provider=pending["provider"], uid=pending["uid"]
        )
        record_auth_event(
            request=request,
            method=AuthMethod.SSO,
            outcome=outcome,
            user=user,
            connection=connection,
        )
        if pending["confirmed_count"] > 1:
            flag_for_support(
                request,
                connection,
                user,
                f"{pending['confirmed_count']} confirmed accounts share "
                "this address. SSO linked the most recently used one.",
            )
        if outcome == AuthOutcome.LINKED:
            transaction.on_commit(
                lambda: send_linked_email(user, connection), robust=True
            )
    return connection


def send_linked_email(user: User, connection: SSOConnection) -> None:
    """Tell somebody their existing account is now linked to SSO.

    :param user: The account that was linked.
    :param connection: The connection it was linked to.
    """
    email = emails["account_linked"]
    name = connection.organization.name
    send_mail(
        email["subject"] % name,
        email["body"]
        % (
            user.first_name or user.username,
            name,
            user.username,
            sso_start_url(),
        ),
        email["from_email"],
        [user.email],
    )
