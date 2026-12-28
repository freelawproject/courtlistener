"""Who has to use single sign-on, and where they should be sent.

Every enforcement point (registration, email change, password sign-in,
password reset, HTTP Basic auth and existing sessions) asks the functions in
this module, so the rules live in one place.
"""

from dataclasses import dataclass

from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
lazy from django.contrib.auth.models import User
lazy from django.utils.safestring import SafeString

from cl.sso.flags import sso_enabled
from cl.sso.models import (
    Enforcement,
    Organization,
    OrganizationDomain,
    SSOConnection,
    SSOEmailException,
)


class RequirementReason:
    """Why somebody must sign in with SSO."""

    DOMAIN = "domain"
    LINKED = "linked"
    STAFF = "staff"


@dataclass(frozen=True)
class SSORequirement:
    """A rule that says a person must sign in through an organization's IdP.

    ``connection`` is where to send them. Organizations with no enabled
    connection never produce a requirement, so staff can switch a broken
    connection off without locking its people out.
    """

    organization: Organization
    connection: SSOConnection
    reason: str


def email_domain(email: str) -> str:
    """Return the lowercased domain of an address, or "" if it has none.

    :param email: An email address.
    :return: The part after the last "@", lowercased.
    """
    _, at, domain = email.strip().rpartition("@")
    return domain.lower() if at else ""


def enabled_connection(organization: Organization) -> SSOConnection | None:
    """Pick the IdP connection to send an organization's people to.

    :param organization: The organization.
    :return: Its oldest enabled connection, or None.
    """
    return (
        organization.connections.filter(is_enabled=True)
        .select_related("social_app")
        .order_by("pk")
        .first()
    )


def verified_domain_for_email(email: str) -> OrganizationDomain | None:
    """Find the verified organization domain an address is on.

    :param email: An email address.
    :return: The verified domain record, or None.
    """
    if not (domain := email_domain(email)):
        return None
    return (
        OrganizationDomain.objects.filter(
            domain=domain, verified_at__isnull=False
        )
        .select_related("organization")
        .first()
    )


def is_email_exception(organization: Organization, email: str) -> bool:
    """Whether staff have allowed this address to keep using a password.

    :param organization: The organization that owns the address's domain.
    :param email: The address.
    :return: True if it is on the organization's exception list.
    """
    return SSOEmailException.objects.filter(
        organization=organization, email__iexact=email.strip()
    ).exists()


def sso_option_for_email(
    email: str,
) -> tuple[OrganizationDomain, SSOConnection] | None:
    """Find the SSO login to offer somebody who typed this address.

    Used by the "sign in with SSO" page. Domains with enforcement off aren't
    offered, so organizations can test their setup before people see it.

    :param email: The address the person typed.
    :return: The domain and the connection to send them to, or None.
    """
    if not sso_enabled():
        return None
    domain = verified_domain_for_email(email)
    if domain is None or domain.enforcement == Enforcement.OFF:
        return None
    if (connection := enabled_connection(domain.organization)) is None:
        return None
    return domain, connection


def requirement_for_email(email: str) -> SSORequirement | None:
    """Whether an address may only be used through SSO.

    True for addresses on a verified domain whose enforcement is "required",
    unless the address is on the organization's exception list or the
    organization has no enabled connection. Whether the domain uses SSO isn't
    secret, so callers may tell people about it.

    :param email: The address.
    :return: The requirement, or None if passwords are allowed.
    """
    if not sso_enabled():
        return None
    domain = verified_domain_for_email(email)
    if domain is None or domain.enforcement != Enforcement.REQUIRED:
        return None
    organization = domain.organization
    if is_email_exception(organization, email):
        return None
    # Nowhere to send them, so passwords stay allowed (see SSORequirement).
    if (connection := enabled_connection(organization)) is None:
        return None
    return SSORequirement(
        organization=organization,
        connection=connection,
        reason=RequirementReason.DOMAIN,
    )


def requirement_for_user(user: User) -> SSORequirement | None:
    """Whether an account may only sign in through SSO.

    An account must use SSO if any of these is true:

    - Staff SSO is required (SSO_REQUIRED_FOR_STAFF) and the account is
      staff or a superuser. They must use the staff organization's IdP.
    - Its address is covered by ``requirement_for_email``.
    - It is linked to an IdP of an organization that requires SSO on any
      of its domains. Moving the account to another address doesn't let a
      linked person get around their organization's policy.

    Organizations with no enabled connection are skipped, so disabling a
    connection lets its people use passwords again instead of locking them
    out (including the staff who would re-enable it).

    :param user: The account.
    :return: The first requirement that applies, or None.
    """
    if not sso_enabled():
        return None
    if settings.SSO_REQUIRED_FOR_STAFF and (
        user.is_staff or user.is_superuser
    ):
        staff_org = Organization.objects.filter(
            is_staff_organization=True
        ).first()
        # Without a staff organization or an enabled connection there is
        # nowhere to send staff, and refusing their passwords would lock
        # everybody out of the admin.
        if staff_org is not None and (
            connection := enabled_connection(staff_org)
        ):
            return SSORequirement(
                organization=staff_org,
                connection=connection,
                reason=RequirementReason.STAFF,
            )

    if user.email and (requirement := requirement_for_email(user.email)):
        return requirement

    providers = SocialAccount.objects.filter(user=user).values("provider")
    linked_orgs = (
        Organization.objects.filter(
            connections__social_app__provider_id__in=providers,
            domains__enforcement=Enforcement.REQUIRED,
            domains__verified_at__isnull=False,
        )
        .distinct()
        .order_by("pk")
    )
    for linked_org in linked_orgs:
        if user.email and is_email_exception(linked_org, user.email):
            continue
        if (connection := enabled_connection(linked_org)) is None:
            continue
        return SSORequirement(
            organization=linked_org,
            connection=connection,
            reason=RequirementReason.LINKED,
        )
    return None


def sso_start_url(email: str = "", next_url: str = "") -> str:
    """Build a link to the "sign in with SSO" page.

    :param email: An address to fill in for the person.
    :param next_url: Where to go after signing in.
    :return: A path with the given query parameters.
    """
    params = {k: v for k, v in (("email", email), ("next", next_url)) if v}
    url = reverse("sso_start")
    return f"{url}?{urlencode(params)}" if params else url


def requirement_login_url(
    requirement: SSORequirement, email: str = "", next_url: str = ""
) -> str:
    """Build a link that signs somebody in to satisfy a requirement.

    Goes straight to the requirement's connection, since the "sign in with
    SSO" page picks an IdP by email domain and can't help people whose
    address isn't on one (staff, or linked people on a personal address).
    A GET of the login URL shows a confirm page that POSTs to the IdP.

    :param requirement: The requirement to satisfy.
    :param email: Their address, used only if we fall back to the SSO page.
    :param next_url: Where to go after signing in. Dropped unless it's a
        path on this site.
    :return: A path with query parameters.
    """
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts=None):
        next_url = ""
    # None only when the SocialApp was edited into a broken state.
    if (login_url := requirement.connection.get_login_url()) is None:
        return sso_start_url(email=email, next_url=next_url)
    if not next_url:
        return login_url
    return f"{login_url}?{urlencode({'next': next_url})}"


def refusal_message(
    requirement: SSORequirement, email: str = "", next_url: str = ""
) -> SafeString:
    """Explain to somebody that they have to sign in with SSO.

    :param requirement: Why they have to.
    :param email: Their address, to carry over if we fall back to the SSO
        page.
    :param next_url: Where to go after signing in.
    :return: An HTML message safe to show on a page.
    """
    return format_html(
        '{} requires single sign-on. <a href="{}">Sign in with {} SSO</a> '
        "instead.",
        requirement.organization.name,
        requirement_login_url(requirement, email=email, next_url=next_url),
        requirement.organization.name,
    )
