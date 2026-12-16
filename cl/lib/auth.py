"""Helpers for looking up users by email and restricting views to groups."""

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, cast

from django.contrib.auth.decorators import user_passes_test
from django.db.models import QuerySet, Value
from django.db.models.functions import Lower
from django.http.request import HttpRequest
from django.http.response import HttpResponseBase

lazy from cl.lib.types import DjangoViewType

if TYPE_CHECKING:
    from django.contrib.auth.models import (
        AbstractBaseUser,
        AnonymousUser,
        User,
    )


def filter_by_email(queryset: QuerySet[User], email: str) -> QuerySet[User]:
    """Narrow a queryset of users to those holding an email address.

    The one place that decides when two addresses are the same address. Sign
    in, registration, email confirmation and password reset all have to agree
    on that, so they all come through here.

    Prefer this to ``email__iexact``, which compiles to ``UPPER()`` and so
    can't use the auth_user_email_lower_idx index, and which folds case in
    Python on one side — ``str.lower()`` and Postgres's ``LOWER()`` disagree
    on some non-ASCII characters.

    Callers keep their own idea of *which* accounts they want: registration
    wants stubs, confirmation wants everybody, sign-in wants neither. This
    only settles the address.

    Args:
        queryset: The users to narrow.
        email: The address to match. An empty one matches nothing, rather
            than matching every account with a blank address, which is a legal value
            on auth_user.

    Returns:
        The narrowed queryset.
    """
    if not email:
        return queryset.none()
    return queryset.alias(email_lower=Lower("email")).filter(
        email_lower=Lower(Value(email))
    )


def group_required[
    **P,
    Request: HttpRequest,
    Response: HttpResponseBase | Coroutine[Any, Any, HttpResponseBase],
](
    *group_names: str,
) -> Callable[
    [DjangoViewType[P, Request, Response]],
    DjangoViewType[P, Request, Response],
]:
    """Verify user group membership.

    Args:
        group_names: Array of strings

    Returns:
        Whether the user is in one of the groups
    """

    def in_groups(u: AbstractBaseUser | AnonymousUser) -> bool:
        if u.is_authenticated:
            return (
                bool(cast("User", u).groups.filter(name__in=group_names))
                | cast("User", u).is_superuser
            )
        return False

    return user_passes_test(in_groups)
