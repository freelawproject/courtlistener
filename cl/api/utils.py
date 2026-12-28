"""Shared REST API helpers: serializers, filters, throttles, and usage logging."""

import logging
import time
import warnings
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from itertools import batched, chain
from typing import Any, TypedDict

import eyecite
from asgiref.sync import async_to_sync, sync_to_async
from celery import chain as celery_chain
from dateutil import parser
from dateutil.rrule import DAILY, rrule
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.humanize.templatetags.humanize import intcomma, ordinal
from django.core.cache import cache as default_cache
from django.core.cache import caches
from django.db import transaction
from django.db.models import F, Model, Prefetch, Q, QuerySet
from django.db.models.constants import LOOKUP_SEP
from django.urls import resolve
from django.utils.decorators import method_decorator
from django.utils.encoding import force_str
from django.utils.functional import cached_property
from django.utils.timezone import now
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers
from eyecite.tokenizers import HyperscanTokenizer
from rest_framework import serializers
from rest_framework.exceptions import NotFound, Throttled, ValidationError
from rest_framework.metadata import SimpleMetadata
from rest_framework.permissions import DjangoModelPermissions
from rest_framework.request import Request, clone_request
from rest_framework.response import Response as DRFResponse
from rest_framework.throttling import (
    AnonRateThrottle,
    SimpleRateThrottle,
    UserRateThrottle,
)
from rest_framework_filters import FilterSet, RelatedFilter
from rest_framework_filters.backends import RestFrameworkFilterBackend
from rest_framework_filters.filterset import related
from waffle import flag_is_active, switch_is_active
lazy from django.core.cache.backends.base import BaseCache
lazy from requests import Response

from cl.api.constants import LEVEL_TO_RATES
from cl.api.models import (
    WEBHOOK_EVENT_STATUS,
    APIThrottle,
    ThrottleType,
    Webhook,
    WebhookEvent,
    WebhookEventType,
    WebhookVersions,
)
from cl.citations.utils import filter_out_non_case_law_and_non_valid_citations
from cl.donate.models import (
    NeonMembership,
    NeonMembershipLevel,
)
from cl.lib.decorators import clear_tiered_cache, tiered_cache
from cl.lib.ratelimiter import (
    get_ratelimit_ident,
    parse_rate,
)
from cl.lib.redis_utils import (
    get_redis_interface,
    suppress_redis_write_errors,
)
from cl.sso.flags import sso_enabled
from cl.sso.models import Organization, OrganizationMembership
from cl.stats.constants import StatMetric, StatWebhookEventType
from cl.stats.models import Event
from cl.stats.utils import MILESTONES_FLAT, get_milestone_range, tally_stat
from cl.users.tasks import (
    create_or_update_zoho_account,
    notify_failing_webhook,
    tag_zoho_record,
)

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")

# Map WebhookEventType integer values to StatWebhookEventType string values
# for Prometheus metric labeling.
WEBHOOK_EVENT_TYPE_TO_STAT: dict[int, StatWebhookEventType] = {
    WebhookEventType.DOCKET_ALERT: StatWebhookEventType.DOCKET_ALERT,
    WebhookEventType.SEARCH_ALERT: StatWebhookEventType.SEARCH_ALERT,
    WebhookEventType.RECAP_FETCH: StatWebhookEventType.RECAP_FETCH,
    WebhookEventType.OLD_DOCKET_ALERTS_REPORT: StatWebhookEventType.OLD_DOCKET_ALERTS_REPORT,
    WebhookEventType.PRAY_AND_PAY: StatWebhookEventType.PRAY_AND_PAY,
}

BOOLEAN_LOOKUPS = ["exact"]
DATETIME_LOOKUPS = [
    "exact",
    "gte",
    "gt",
    "lte",
    "lt",
    "range",
    "year",
    "month",
    "day",
    "hour",
    "minute",
    "second",
]
DATE_LOOKUPS = DATETIME_LOOKUPS[:-3]
INTEGER_LOOKUPS = ["exact", "gte", "gt", "lte", "lt", "range"]
BASIC_TEXT_LOOKUPS = [
    "exact",
    "iexact",
    "startswith",
    "istartswith",
]

logger = logging.getLogger(__name__)


class HyperlinkedModelSerializerWithId(serializers.HyperlinkedModelSerializer):
    """Extend the HyperlinkedModelSerializer to add IDs as well for the best of both worlds."""

    id = serializers.ReadOnlyField()


# Standard DRF/framework query parameters that are always valid
VALID_FRAMEWORK_PARAMS: frozenset[str] = frozenset(
    {
        # Pagination
        "page",
        "page_size",
        "cursor",
        # Ordering
        "order_by",
        # Format
        "format",
        # Dynamic fields
        "fields",
        "omit",
        # Counting (v4)
        "count",
    }
)


# Maximum allowed depth for nested filter validation to prevent DOS attacks
# via circular filter references (e.g., clusters__docket__clusters__docket__...)
MAX_FILTER_DEPTH = 4


def is_valid_filter_param(
    param: str,
    filterset_class: type[FilterSet] | None,
    depth: int = 0,
) -> bool:
    """Check if a parameter is valid for the given filterset.

    Handles nested RelatedFilter lookups like 'cluster__docket__court' by
    recursively traversing the RelatedFilter chain. Also handles negation
    filters with '!' suffix (e.g., 'person!' means "not equal to").

    Args:
        param: The parameter name to validate.
        filterset_class: The FilterSet class for validation.
        depth: Current recursion depth (used internally to prevent DOS).

    Returns:
        True if the parameter is valid, False otherwise.
    """
    if filterset_class is None:
        return False

    # Prevent DOS via deeply nested circular filter references
    if depth > MAX_FILTER_DEPTH:
        return False

    # Handle negation filter suffix (e.g., person! -> person)
    if param.endswith("!"):
        param = param[:-1]

    base_filters = filterset_class.base_filters

    # Direct match - parameter exists in base_filters
    if param in base_filters:
        return True

    # Handle nested lookups (e.g., cluster__docket__court)
    if LOOKUP_SEP not in param:
        return False

    # Split on first __ to get prefix and rest
    prefix, rest = param.split(LOOKUP_SEP, 1)

    # Check if prefix is a RelatedFilter
    filter_instance = base_filters.get(prefix)
    if not isinstance(filter_instance, RelatedFilter):
        return False

    # Recursively validate rest against the related filterset
    related_filterset = filter_instance.filterset
    return is_valid_filter_param(rest, related_filterset, depth + 1)


def detect_unknown_filter_params(
    query_params: dict[str, str],
    filterset_class: type[FilterSet] | None,
) -> set[str]:
    """Detect unknown filter parameters in the request.

    Args:
        query_params: The query parameters from the request.
        filterset_class: The FilterSet class for validation.

    Returns:
        Set of unknown parameter names.
    """
    unknown_params: set[str] = set()
    for param in query_params:
        if param in VALID_FRAMEWORK_PARAMS:
            continue
        if not is_valid_filter_param(param, filterset_class):
            unknown_params.add(param)

    return unknown_params


class DisabledHTMLFilterBackend(RestFrameworkFilterBackend):
    """Disable showing filters in the browsable API.

    Ideally, we'd want to show fields in the browsable API, but for related
    objects this loads every object into the HTML and it loads them from the DB
    one query at a time. It's insanity, so it's gotta be disabled globally.
    """

    def to_html(self, request, queryset, view):
        """Render no filter controls."""
        return ""


class UnknownFilterParamValidationBackend(RestFrameworkFilterBackend):
    """Filter backend that validates query params against known filter fields.

    Returns a 400 error for requests containing unknown filter parameters.
    This prevents unfiltered queries caused by typos or invalid parameters.
    """

    def filter_queryset(self, request, queryset, view):
        """Validate query parameters without applying filters.

        This backend only validates parameters and blocks unknown ones.
        It does NOT apply filters itself - that's handled by
        DisabledHTMLFilterBackend. Calling super().filter_queryset() would
        apply filters twice, causing duplicate results from JOINs.

        Args:
            request: The DRF request object.
            queryset: The queryset to filter.
            view: The view instance.

        Returns:
            The queryset unchanged.

        Raises:
            ValidationError: If unknown parameters are found.
        """
        filterset_class = self.get_filterset_class(view, queryset)

        # Skip validation for views without a filterset (e.g., search API views
        # that use their own form-based validation)
        if filterset_class is not None:
            if unknown_params := detect_unknown_filter_params(
                request.query_params, filterset_class
            ):
                raise ValidationError(
                    {
                        "detail": "Unknown filter parameters are not allowed.",
                        "unknown_params": sorted(unknown_params),
                    }
                )

        # Return queryset unchanged - actual filtering is done by
        # DisabledHTMLFilterBackend
        return queryset

    def to_html(self, request, queryset, view):
        """Return empty string to prevent template errors in browsable API."""
        return ""


class FilterManyToManyMixin(FilterSet):
    """Mixin for filtering nested many-to-many relationships.

    Provides helper methods to efficiently filter nested querysets when using
    `RelatedFilter` classes in filtersets. This is particularly useful for
    scenarios where you need to filter on attributes of related models through
    many-to-many relationships.

    **Required Properties:**
    - **`join_table_cleanup_mapping`**: A dictionary mapping the field_name
      or custom labels used for `RelatedFilter` fields to the corresponding
      field names in the join table. This mapping is essential for correct
      filtering.
    """

    join_table_cleanup_mapping: dict[str, str] = {}

    def _get_filter_label(self, field_name: str) -> str:
        """Maps a filter field name to its corresponding label.

        When defining filters(Declarative or using the `fields` attribute) in a
        filterset, the field name used internally might not directly match the
        the label used in the request. This method helps resolve this
        discrepancy by mapping the given `field_name` to its correct label.

        This is particularly useful for custom filter methods where only the
        field name is available, and obtaining the triggering label is not
        straightforward.

        Args:
            field_name (str): The field name as used within the filterset.

        Returns:
            str: The corresponding label for the given field name.
        """
        FIELD_NAME_LABEL_MAPPING = {
            filter_class.field_name: label
            for label, filter_class in self.filters.items()
        }
        return FIELD_NAME_LABEL_MAPPING[field_name]

    def _clean_join_table_key(self, key: str) -> str:
        """Cleans and adjusts a given key for compatibility with prefetch queries.

        This method modifies specific lookups within the `key` to ensure
        correct filtering when used in prefetch queries. It iterates over a
        mapping of URL keys to new keys, replacing instances of URL keys with
        their corresponding new keys.

        Args:
            key (str): The original key to be cleaned.

        Returns:
            str: The cleaned key, adjusted for prefetch query compatibility.
        """
        join_table_key = key
        for url_key, new_key in self.join_table_cleanup_mapping.items():
            join_table_key = join_table_key.replace(url_key, new_key, 1)
        return join_table_key

    def get_filters_for_join_table(self) -> dict[str, Any]:
        """Processes request filters for use in a join table query.

        Iterates through the request filters, cleaning and transforming them to
        be suitable for applying filtering conditions to a join table. Returns
        a dictionary containing the filtered criteria to be applied to the join
        table query.

        Args:
            name: The name of label used to trigger the custom filtering method

        Returns:
            dict: A dictionary containing the filtered criteria for the join
            table query.
        """
        filters: dict[str, Any] = {}
        # Iterate over related filtersets
        for related_name, related_filterset in self.related_filtersets.items():
            prefix = f"{related(self, related_name)}{LOOKUP_SEP}"
            # Check if the related filterset has data to apply
            if self.data is None or not any(
                value.startswith(prefix) for value in self.data
            ):
                # Skip processing if no parameter starts with the prefix
                continue

            # Extract and clean the field name to be used as a filter.
            #
            # We start with the field name from the `filters` dictionary,
            # which is associated with the `related_name`.
            #
            # The `_clean_join_table_key` method is used to ensure
            # compatibility with prefetch queries.  The cleaned field name is
            # then used to  construct a lookup expression that will perform
            # an `IN` query. This approach is efficient for filtering multiple
            # values.
            clean_field_name = self._clean_join_table_key(
                self.filters[related_name].field_name
            )
            lookup_expr = LOOKUP_SEP.join([clean_field_name, "in"])

            # Extract the field name to retrieve values from the subquery.
            #
            # This field is determined by the `to_field_name` attribute of
            # the related filterset's field. If not specified, the default `pk`
            # (primary key) is used.
            #
            # The subquery is constructed using the underlying form's
            # `cleaned_data` to ensure that invalid lookups in the request are
            # gracefully ignored.
            to_field_name = (
                getattr(
                    self.filters[related_name].field, "to_field_name", "pk"
                )
                or "pk"
            )
            subquery = related_filterset.qs.values(to_field_name)

            # Merge the current lookup expression into the existing filter set.
            filters = filters | {lookup_expr: subquery}

        return filters


class NoEmptyFilterSet(FilterSet):
    """A custom filterset to ensure we don't get empty filter parameters."""

    def __init__(
        self, data=None, queryset=None, *, relationship=None, **kwargs
    ):
        """Build the filterset, dropping empty parameters from ``data``."""
        # Remove any empty query parameters from the QueryDict. Fixes #2066
        if data:
            # Make a mutable copy so we can tweak it.
            data = data.copy()
            [data.pop(k) for k, v in list(data.items()) if not v]
        super().__init__(
            data=data, queryset=queryset, relationship=relationship, **kwargs
        )


class SimpleMetadataWithFilters(SimpleMetadata):
    """Metadata that also describes the view's fields and filters."""

    def determine_metadata(self, request, view):
        """Add the view's fields, filters and ordering to its metadata.

        Views that don't support GET, or have no serializer, get no fields.
        The API root has no filterset, so its metadata is returned unchanged.
        """
        metadata = super().determine_metadata(request, view)

        if "GET" in view.allowed_methods and getattr(
            view, "serializer_class", None
        ):
            view.request = clone_request(request, "GET")
            try:
                metadata["fields"] = self.get_serializer_info(
                    view.get_serializer()
                )
            finally:
                view.request = request

        filters: OrderedDict[str, OrderedDict[str, Any]] = OrderedDict()
        if not hasattr(view, "filterset_class"):
            # This is the API Root, which is not filtered.
            return metadata

        for (
            filter_name,
            filter_type,
        ) in view.filterset_class.base_filters.items():
            filter_parts = filter_name.split("__")
            filter_name = filter_parts[0]

            if filter_name not in filters:
                filters[filter_name] = OrderedDict(
                    type=filter_type.__class__.__name__,
                    lookup_types=[],
                )

            # Type
            if len(filter_parts) == 1:
                filters[filter_name]["type"] = filter_type.__class__.__name__

            # Lookup fields
            if len(filter_parts) > 1:
                lookup_type = filter_parts[1]
                filters[filter_name]["lookup_types"].append(lookup_type)
            else:
                if isinstance(filter_type, RelatedFilter):
                    model_name = filter_type.filterset.Meta.model._meta.verbose_name_plural.title()
                    filters[filter_name]["lookup_types"] = (
                        f"See available filters for '{model_name}'"
                    )
                else:
                    filters[filter_name]["lookup_types"].append("exact")

            # Do choices
            choices = filter_type.extra.get("choices", False)
            if choices:
                filters[filter_name]["choices"] = [
                    {
                        "value": choice_value,
                        "display_name": force_str(
                            choice_name, strings_only=True
                        ),
                    }
                    for choice_value, choice_name in choices
                ]

        metadata["filters"] = filters

        if hasattr(view, "ordering_fields"):
            metadata["ordering"] = view.ordering_fields
        return metadata

    def determine_actions(self, request, view):
        """Simple override to always show the field information even for people that don't have POST access.

        Fixes issue #732.
        """
        actions = {}
        for method in {"PUT", "POST"} & set(view.allowed_methods):
            view.request = clone_request(request, method)
            if method == "PUT" and hasattr(view, "get_object"):
                view.get_object()
            serializer = view.get_serializer()
            actions[method] = self.get_serializer_info(serializer)
            view.request = request

        return actions


def get_logging_prefix(api_version: str) -> str:
    """Simple tool for getting the prefix for logging API requests.

    Useful for mocking the logger.
    """
    return f"api:{api_version}"


class LoggingMixin:
    """Log requests to Redis.

    This draws inspiration from the code that can be found at:
      https://github.com/aschn/drf-tracking/blob/master/rest_framework_tracking/mixins.py

    The big distinctions, however, are that this code uses Redis for greater
    speed, and that it logs significantly less information.

    We want to know:
     - How many queries in last X days, total?
     - How many queries ever, total?
     - How many queries total made by user X?
     - How many queries per day made by user X?
    """

    milestones = get_milestone_range("SM", "XXXL")

    def initial(self, request, *args, **kwargs):
        """Set ``requested_at`` to now, for timing the request."""
        super().initial(request, *args, **kwargs)

        # For logging the timing in self.finalize_response
        self.requested_at = now()

    def finalize_response(self, request, response, *args, **kwargs):
        """Log the request's usage stats unless the response is an exception."""
        response = super().finalize_response(
            request, response, *args, **kwargs
        )

        if not response.exception:
            # Don't log things like 401, 403, etc.,
            # noinspection PyBroadException
            try:
                results = self._log_request(request)
                self._handle_events(results, request.user, request.version)
            except Exception as e:
                logger.exception(
                    "Unable to log API response timing info: %s", e
                )
        return response

    def _get_response_ms(self) -> int:
        """Get the duration of the request response cycle in milliseconds.

        In case of negative duration 0 is returned.
        """
        response_timedelta = now() - self.requested_at
        response_ms = int(response_timedelta.total_seconds() * 1000)

        return max(response_ms, 0)

    def _log_request(self, request):
        d = date.today().isoformat()
        user = request.user
        client_ip = get_ratelimit_ident(request)
        endpoint = resolve(request.path_info).url_name
        response_ms = self._get_response_ms()

        r = get_redis_interface("STATS")
        pipe = r.pipeline()
        api_prefix = get_logging_prefix(request.version)

        # Global and daily tallies for all URLs.
        pipe.incr(f"{api_prefix}.count")
        pipe.incr(f"{api_prefix}.d:{d}.count")
        pipe.incr(f"{api_prefix}.timing", response_ms)
        pipe.incr(f"{api_prefix}.d:{d}.timing", response_ms)

        # Use a sorted set to store the user stats, with the score representing
        # the number of queries the user made total or on a given day.
        user_pk = user.pk or "AnonymousUser"
        pipe.zincrby(f"{api_prefix}.user.counts", 1, user_pk)
        pipe.zincrby(f"{api_prefix}.user.d:{d}.counts", 1, user_pk)

        # Use a hash to store a per-day map between IP addresses and user pks
        # Get a user pk with: `hget api:v3.d:2022-05-18.ip_map 172.19.0.1`
        if client_ip is not None:
            ip_key = f"{api_prefix}.d:{d}.ip_map"
            pipe.hset(ip_key, client_ip, user_pk)
            pipe.expire(ip_key, 60 * 60 * 24 * 14)  # Two weeks

        # Use a sorted set to store all the endpoints with score representing
        # the number of queries the endpoint received total or on a given day.
        pipe.zincrby(f"{api_prefix}.endpoint.counts", 1, endpoint)
        pipe.zincrby(f"{api_prefix}.endpoint.d:{d}.counts", 1, endpoint)

        # We create a per-day key in redis for timings. Inside the key we have
        # members for every endpoint, with score of the total time. So to get
        # the average for an endpoint you need to get the number of requests
        # and the total time for the endpoint and divide.
        timing_key = f"{api_prefix}.endpoint.d:{d}.timings"
        pipe.zincrby(timing_key, response_ms, endpoint)

        return pipe.execute()

    def _handle_events(self, results, user, api_version):
        total_count = results[0]
        user_count = results[4]

        if total_count in MILESTONES_FLAT:
            Event.objects.create(
                description=f"API {api_version} has logged {total_count} total requests."
            )

        # Skip user-specific logic if not authenticated or not at a milestone.
        if not user.is_authenticated or user_count not in self.milestones:
            return

        Event.objects.create(
            description=f"User '{user.username}' has placed their {intcomma(ordinal(user_count))} API {api_version} request.",
            user=user,
        )

        # Only v4 triggers Zoho updates
        if api_version != "v4":
            return

        membership = getattr(user, "membership", None)
        is_active_member = membership and membership.is_active

        if is_active_member:
            celery_chain(
                create_or_update_zoho_account.s(user.pk, int(user_count)),
                tag_zoho_record.s(membership.level),
            ).apply_async()
        else:
            create_or_update_zoho_account.si(
                user.pk, int(user_count)
            ).apply_async(ignore_result=True)


class CacheListMixin:
    """Cache listed results."""

    @method_decorator(cache_page(60))
    # Ensure that permissions are maintained and not cached!
    @method_decorator(vary_on_headers("Cookie", "Authorization"))
    def list(self, *args, **kwargs):
        """List results, cached for a minute per cookie and authorization."""
        return super().list(*args, **kwargs)


def make_cache_key_for_no_filter_mixin(
    prefix: str, ordering_key: str, is_count_request: bool
) -> str:
    """Generates a cache key for the `NoFilterCacheListMixin`.

    The key varies based on whether a count or ordered is requested. Useful
    for mocking the logger.
    """
    return (
        f"{prefix}_count" if is_count_request else f"{prefix}_{ordering_key}"
    )


class NoFilterCacheListMixin:
    """A mixin that caches list of results when there's no pagination and either a count is requested or no filters are applied to the queryset.

    It leverages Django's caching mechanism to store responses when no filters
    or pagination are applied to the queryset, improving performance by
    avoiding repeated database queries for frequently accessed data.

    Attributes:
        no_filters_cache_key (str, optional): A custom prefix for the cache key.
            If not provided, the class name will be used as the prefix.
    """

    def list(self, request, *args, **kwargs):
        """List results, using and filling the cache for eligible requests.

        V3 requests and requests with pagination, dynamic fields, or filters
        are never cached. Cached responses last ten minutes.
        """
        queryset = self.filter_queryset(self.get_queryset())
        has_filters = queryset.query.has_filters()
        is_count_request = (
            request.query_params.get("count") == "on"
            and request.version == "v4"
        )
        has_pagination = request.query_params.get(
            "cursor"
        ) or request.query_params.get("page")
        # Check presence, not truthiness: an empty `?fields=` strips every
        # field, so it must not read from or write to the shared cache key.
        has_dynamic_fields = (
            "fields" in request.query_params or "omit" in request.query_params
        )
        is_v3_request = request.version == "v3"

        # Determine the cache key prefix. Uses a custom key if provided,
        # otherwise default to the class name.
        prefix = getattr(self, "no_filters_cache_key", self.__class__.__name__)
        # Get the ordering key from the request, defaulting to the view's
        # ordering
        ordering_key = request.query_params.get("order_by", self.ordering)

        cache = caches["db_cache"]
        cache_key = make_cache_key_for_no_filter_mixin(
            prefix, ordering_key, is_count_request
        )

        # Attempt to retrieve the response from cache only if eligible.
        # Caching is applied when there's no pagination and either a count is
        # requested or no filters are active, ensuring we cache full,
        # unfiltered/unpaginated datasets or counts, which are likely to be
        # reused frequently.
        should_cache_response = (
            not is_v3_request
            and not has_pagination
            and not has_dynamic_fields
            and not has_filters
        )
        if should_cache_response:
            cached_data = cache.get(cache_key) or None
            if cached_data:
                # For backward compatibility, Handle legacy Response objects
                # still in cache. This branch can be removed once all cached
                # responses are migrated away from DRFResponse instances.
                if isinstance(cached_data, DRFResponse):
                    return cached_data
                return DRFResponse(cached_data)

        def _save_page_in_cache(
            cache_connection: BaseCache, key: str, data: dict[str, Any]
        ):
            """Helper function to save the response in the cache.

            Args:
                cache_connection: The cache instance (e.g., Django's `caches["db_cache"]`).
                key (str): The cache key under which to store the response.
                data (dict): Dictionary containing the data to be cached.
            """
            # Cache the response for 10 minutes
            cache_connection.set(key, data, 10 * 60)

        page = self.paginate_queryset(queryset)
        if page is not None:
            # If pagination is applied, serialize the paginated data
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            if should_cache_response:
                _save_page_in_cache(cache, cache_key, response.data)
            return response

        serializer = self.get_serializer(queryset, many=True)
        response = DRFResponse(serializer.data)
        if should_cache_response:
            _save_page_in_cache(cache, cache_key, response.data)
        return response


@tiered_cache(memory_timeout=60, redis_timeout=300)
def get_all_throttle_overrides(
    throttle_type: int,
) -> dict[str, list[str]]:
    """Get all throttle overrides of a given type, cached in both tiers.

    Overrides are cached for 5 minutes in Redis and 1 minute in memory, so an
    override change made in one process reaches the others within a minute of
    the Redis entry being refreshed.

    Throttle rates are composed from two sources:

    - MANUAL overrides always apply.
    - MEMBERSHIP overrides apply only if the user's NeonMembership is active
      as defined by ``NeonMembership.objects.active()`` (payment status grants
      benefits and the term, grace period included, has not ended) or,
      while SSO is on, the user holds a seat in an active organization, and
      no MANUAL overrides
      exist. If any MANUAL overrides are present, they fully replace the
      MEMBERSHIP set.

    Args:
        throttle_type: The ThrottleType integer value (API or CITATION_LOOKUP).

    Returns:
        Dictionary mapping username to a list of rate strings. A list
        containing a '0/...' rate blocks the user, because the enforcement
        loop rejects on `count >= 0`.
    """
    manual_throttles = APIThrottle.objects.filter(
        throttle_type=throttle_type,
        source=APIThrottle.Source.MANUAL,
    ).values_list("user__username", "rate")

    active_members = Q(
        user_id__in=NeonMembership.objects.active().values("user_id")
    )
    if sso_enabled():
        active_members |= Q(
            user_id__in=OrganizationMembership.objects.filter(
                has_seat=True,
                organization__in=Organization.objects.active(),
            ).values("user_id")
        )
    membership_throttles = APIThrottle.objects.filter(
        active_members,
        throttle_type=throttle_type,
        source=APIThrottle.Source.MEMBERSHIP,
    ).values_list("user__username", "rate")

    overrides: dict[str, list[str]] = {}
    users_with_manual_throttle: set[str] = set()
    for username, rate in manual_throttles:
        if not rate:
            continue
        overrides.setdefault(username, []).append(rate)
        users_with_manual_throttle.add(username)
    for username, rate in membership_throttles:
        if not rate:
            continue
        if username in users_with_manual_throttle:
            # Any MANUAL throttle fully replaces the user's MEMBERSHIP set.
            continue
        overrides.setdefault(username, []).append(rate)
    return overrides


# Temporary: membership-promotion x2 API boost. Remove this
# block and its call sites when the promo ends.
DOUBLE_API_THROTTLES_SWITCH = "double_api_throttles"


def double_rate(rate: str) -> str:
    """Return a DRF rate string with its request count doubled.

    Example:
        "10/min" -> "20/min"
    """
    num, _, period = rate.partition("/")
    return f"{int(num) * 2}/{period}"


@tiered_cache(memory_timeout=60, redis_timeout=300)
def get_promo_excluded_usernames() -> set[str]:
    """Return usernames excluded from the x2 API promotion.

    Excluded users:
    - Users with a manual/commercial API throttle override.
    - Active EDU members.

    All other authenticated users (paid members, LSO members, and
    non-members) receive doubled API limits while the promotion switch is
    enabled.
    """
    manual_users = set(
        APIThrottle.objects.filter(
            throttle_type=ThrottleType.API,
            source=APIThrottle.Source.MANUAL,
        ).values_list("user__username", flat=True)
    )
    edu_members = set(
        NeonMembership.objects.active()
        .filter(level=NeonMembershipLevel.EDU)
        .values_list("user__username", flat=True)
    )
    return manual_users | edu_members


@tiered_cache(memory_timeout=60, redis_timeout=600)
def promo_switch_is_active() -> bool:
    """Whether the promo switch is on.

    Cached via tiered_cache so we avoid a waffle lookup on every API
    request. A flip takes up to the redis tier timeout to take
    effect, which is acceptable for enabling/disabling the promotion.
    """
    return switch_is_active(DOUBLE_API_THROTTLES_SWITCH)


def promo_doubling_applies(user: User) -> bool:
    """Return whether the x2 API promotion applies to this user."""
    if not promo_switch_is_active():
        return False
    if not user.is_authenticated:
        return False
    return user.username not in get_promo_excluded_usernames()


def apply_membership_throttles(
    user: User, level: int, clear_cache: bool = False
) -> bool:
    """Sync a user's MEMBERSHIP-based API throttles to match the given membership level.

    This function replaces all existing MEMBERSHIP-source `APIThrottle` records for the user
    with the rate limits defined for the provided `level`.

    Important behavior:
    - Only throttles with `source=MEMBERSHIP` are modified.
    - MANUAL-source throttles are never modified and always take precedence over MEMBERSHIP
      throttles in `get_all_throttle_overrides`.
    - Existing MEMBERSHIP throttles are fully removed before new ones are created.

    This function is a no-op when:
    - The provided `level` does not exist in `LEVEL_TO_RATES`
      (e.g., unsupported, legacy, or commercial levels)

    Args:
        user: The user whose throttles are being synced.
        level: The Neon membership level to map to a set of rates.
        clear_cache: When True, call ``clear_tiered_cache()`` after writing
            the new throttle rows. Defaults to False, allowing batch callers
            to defer cache clearing until after a loop and avoid repeated
            invalidations on each iteration.

    Returns:
        bool: True if throttles were successfully applied, False if skipped.
    """
    rates = LEVEL_TO_RATES.get(level)
    if rates is None:
        logger.info(
            "No throttle mapping for membership level=%s (user=%s); skipping.",
            level,
            user.username,
        )
        return False

    with transaction.atomic():
        APIThrottle.objects.filter(
            user=user,
            throttle_type=ThrottleType.API,
            source=APIThrottle.Source.MEMBERSHIP,
        ).delete()
        for rate in rates:
            APIThrottle.objects.create(
                user=user,
                throttle_type=ThrottleType.API,
                rate=rate,
                source=APIThrottle.Source.MEMBERSHIP,
                notes=f"Set by Neon membership level={level}.",
            )

    if clear_cache:
        clear_tiered_cache()
    return True


def clear_membership_throttles(user: User, clear_cache: bool = True) -> None:
    """Delete the user's MEMBERSHIP-source API throttle rows.

    MANUAL rows are never touched.

    Args:
        user: The user whose membership throttles are removed.
        clear_cache: When True, call ``clear_tiered_cache()`` if any rows
            were deleted. Batch callers can pass False and clear the cache once
            after their loop instead of scanning Redis on every iteration.
    """
    deleted, _ = APIThrottle.objects.filter(
        user=user,
        throttle_type=ThrottleType.API,
        source=APIThrottle.Source.MEMBERSHIP,
    ).delete()
    if deleted and clear_cache:
        clear_tiered_cache()


def get_recent_api_request_count(user: User, window_seconds: int) -> int:
    """Count this user's authenticated API requests within the given window.

    Reads the same in-memory timestamp history that ExceptionalUserRateThrottle
    populates on every authenticated API hit, keyed as
    ``throttle_user_<user_pk>``. The cache TTL equals the longest configured
    throttle window (currently a day), so any ``window_seconds`` shorter than
    that returns an accurate count.
    """
    key = UserRateThrottle.cache_format % {"scope": "user", "ident": user.pk}
    if promo_doubling_applies(user):
        key = f"{key}_promo2x"
    history: list[float] = default_cache.get(key, [])
    cutoff = time.time() - window_seconds
    return sum(1 for ts in history if ts > cutoff)


class ThrottleUsageRow(TypedDict):
    """Current usage information for a single throttle rate window."""

    scope: str
    rate: str
    used: int
    limit: int
    remaining: int
    window_seconds: int
    reset_at: str | None
    blocked: bool


def _coerce_rate_list(raw: str | list[str] | None) -> list[str]:
    """Return a throttle rate configuration as a list of rate strings."""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    return list(raw)


def _effective_rates(
    throttle_type: ThrottleType,
    username: str,
    default_rates: dict[str, str | list[str]],
    default_scope: str,
) -> list[str]:
    """Return the effective rate list for a user's throttle type."""
    return get_all_throttle_overrides(throttle_type).get(
        username
    ) or _coerce_rate_list(default_rates.get(default_scope))


def _next_available_at(
    in_window: list[tuple[int, float]],
    used: int,
    limit: int,
    duration: int,
) -> float | None:
    """When the window will next admit a request that it won't admit now.

    This function calculates the earliest time at which a new request can be
    accommodated in the throttle window, considering the current usage and
    the limit.

    Args:
        in_window: ``(weight, timestamp)`` entries inside the rate window.
        used: Total weight currently in the window.
        limit: Requests (or citations) the rate allows per window.
        duration: Window length in seconds.

    Returns:
        Unix timestamp, or None if no expiry would admit a request.
    """
    if not in_window or limit == 0:
        # A '0/...' rate blocks outright; no amount of expiry admits anything.
        return None

    # Weight that must expire before the next request fits: enforcement admits
    # a request while used < limit. Clamped at 1 because under the limit the
    # next request already fits, and the oldest entry leaving the window is
    # simply when capacity next grows.
    needed = max(used - limit + 1, 1)

    expiry: float | None = None
    expired = 0
    for weight, timestamp in sorted(in_window, key=lambda entry: entry[1]):
        # An oversized entry occupies proportionally more of the window, so it
        # holds its slot proportionally longer — matches throttle_request.
        expiry = timestamp + max(weight / limit, 1) * duration
        expired += weight
        if expired >= needed:
            break
    # Exhausting the loop means even a drained window can't fit the request;
    # enforcement reports the newest entry's scaled expiry, so return that.
    return expiry


def _build_usage_rows(
    scope: str,
    rates: list[str],
    now: float,
    weighted_history: list[tuple[int, float]],
) -> list[ThrottleUsageRow]:
    """Build throttle usage rows for a scope from cached request history.

    History contains ``(weight, timestamp)`` pairs, where the weight is one
    request for API throttles or the citation count for citation throttles.
    """
    usage_rows: list[ThrottleUsageRow] = []
    for rate in rates:
        limit, duration = parse_rate(rate)
        cutoff = now - duration
        in_window = [(w, ts) for w, ts in weighted_history if ts > cutoff]
        used = sum(w for w, _ in in_window)

        next_at = _next_available_at(in_window, used, limit, duration)
        reset_at = (
            None
            if next_at is None
            else datetime.fromtimestamp(next_at, tz=UTC).isoformat()
        )

        usage_rows.append(
            {
                "scope": scope,
                "rate": rate,
                "used": used,
                "limit": limit,
                "remaining": max(limit - used, 0),
                "window_seconds": duration,
                "reset_at": reset_at,
                "blocked": limit == 0,
            }
        )
    return usage_rows


def get_current_throttle_usage(user: User) -> list[ThrottleUsageRow]:
    """Per-(scope, rate) live throttle usage for an authenticated user.

    Covers the "user" (API), "citations", and "fetch" scopes. Mirrors
    enforcement exactly: effective rates come from
    ``get_all_throttle_overrides`` (MANUAL/MEMBERSHIP precedence + membership
    expiry honored), falling back to ``DEFAULT_THROTTLE_RATES``; the x2 promo
    is applied to the API scope when it applies to this user; counts come from
    the same cache keys the throttles write to. One row per rate, so
    multidimensional limits are fully reported. The dedicated ``api_usage``
    scope that governs this endpoint is included too; it is never overridden,
    so it always reports the default rates.
    """
    default_rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]  # type: ignore[misc]
    username = user.username
    now = time.time()
    usage_rows: list[ThrottleUsageRow] = []

    # --- API scope ("user"): one timestamp per request -----------------
    api_rates = _effective_rates(
        ThrottleType.API, username, default_rates, "user"
    )
    api_key = f"throttle_user_{user.pk}"
    if promo_doubling_applies(user):
        api_rates = [double_rate(r) for r in api_rates]
        api_key = f"{api_key}_promo2x"
    api_history: list[float] = default_cache.get(api_key, [])
    usage_rows += _build_usage_rows(
        "user", api_rates, now, [(1, ts) for ts in api_history]
    )

    # --- Citations scope: history is [citation_count, timestamp] -------
    citation_rates = _effective_rates(
        ThrottleType.CITATION_LOOKUP, username, default_rates, "citations"
    )
    citation_history: list[tuple[int, float]] = default_cache.get(
        f"throttle_citations_{user.pk}", []
    )
    usage_rows += _build_usage_rows(
        "citations",
        citation_rates,
        now,
        [(count, ts) for count, ts in citation_history],
    )

    # --- API usage scope: this endpoint's own limit -------------------
    api_usage_rates = _coerce_rate_list(default_rates.get("api_usage"))
    api_usage_history: list[float] = default_cache.get(
        f"throttle_api_usage_{user.pk}", []
    )
    usage_rows += _build_usage_rows(
        "api_usage",
        api_usage_rates,
        now,
        [(1, ts) for ts in api_usage_history],
    )

    # --- Fetch scope ("fetch"): one timestamp per request ---------------
    # No promo doubling here: the x2 promo only ever applies to "user".
    fetch_rates = _effective_rates(
        ThrottleType.RECAP_FETCH, username, default_rates, "fetch"
    )
    fetch_history: list[float] = default_cache.get(
        f"throttle_fetch_{user.pk}", []
    )
    usage_rows += _build_usage_rows(
        "fetch", fetch_rates, now, [(1, ts) for ts in fetch_history]
    )

    # Limit closest to being hit first; blocked rows float to the top.
    usage_rows.sort(
        key=lambda r: (
            1.0
            if r["blocked"]
            else (r["used"] / r["limit"] if r["limit"] else 0.0)
        ),
        reverse=True,
    )
    return usage_rows


class CloudFrontIdentMixin:
    """Identify anonymous clients by the address CloudFront saw.

    DRF identifies an anonymous client from X-Forwarded-For or REMOTE_ADDR.
    Neither is stable behind our CDN: the same client arrives with a different
    ident from request to request, so its requests scatter across throttle
    buckets and the limit stops holding — some requests sail through while
    others are refused, with wildly different retry times (#7655).

    CloudFront-Viewer-Address carries the viewer's real address, which is what
    the rest of the codebase already counts by. Requests without the header
    (local development, tests) fall back to DRF's behavior.
    """

    def get_ident(self, request):
        """Identify the client by its CloudFront viewer address, if present."""
        return get_ratelimit_ident(request) or super().get_ident(request)


class BestEffortThrottleHistoryMixin(SimpleRateThrottle):
    """Record throttle history without letting a Redis failure fail the request.

    Throttles record every allowed request in Redis. When Redis refuses that
    write, because it is full or down, the request is still allowed and the
    failure is logged as a warning (#8254). The caveat: while Redis keeps
    refusing writes, nothing is recorded, so the limit is not enforced until
    Redis accepts writes again.
    """

    # Set by SimpleRateThrottle.__init__ from the scope's rate.
    duration: int | None

    def _save_history(self, history: list[Any], timeout: float | None) -> None:
        """Store the history under this request's throttle key, if Redis allows.

        Args:
            history: The history to store, newest entry first.
            timeout: How long Redis should keep it, in seconds.
        """
        with suppress_redis_write_errors(f"throttle history ({self.scope})"):
            self.cache.set(self.key, history, timeout)

    def throttle_success(self) -> bool:
        """Record the request in the history and allow it."""
        self.history.insert(0, self.now)
        self._save_history(self.history, self.duration)
        return True


class CloudFrontAnonRateThrottle(
    CloudFrontIdentMixin, BestEffortThrottleHistoryMixin, AnonRateThrottle
):
    """The anonymous rate limit, keyed on the viewer's real address."""


class TagRateThrottle(
    CloudFrontIdentMixin, BestEffortThrottleHistoryMixin, UserRateThrottle
):
    """Higher dedicated rate limit for the tag endpoints."""

    scope = "tags"


class EventCounterThrottle(
    CloudFrontIdentMixin, BestEffortThrottleHistoryMixin, UserRateThrottle
):
    """Throttles increment-event."""

    scope = "events"


def has_throttle_override(user: User, throttle_type: int) -> bool:
    """Whether the user has an active throttle override of the given type.

    Uses the same source of truth as the throttles themselves
    (``get_all_throttle_overrides``), so MANUAL/MEMBERSHIP precedence and
    membership expiry are honored.

    Args:
        user: The user to check.
        throttle_type: The ThrottleType integer value.

    Returns:
        True if the user has an active override of that type.
    """
    return user.username in get_all_throttle_overrides(throttle_type)


class ExceptionalUserRateThrottle(
    CloudFrontIdentMixin, BestEffortThrottleHistoryMixin, UserRateThrottle
):
    """User rate throttle that supports multiple simultaneous rate limits.

    Reads per-user overrides from the APIThrottle table. Blocking is expressed
    by a rate of '0/min' (or any '0/...') — the enforcement check
    `count >= num_requests` with num_requests=0 is always true.
    """

    # The APIThrottle type whose per-user overrides this throttle reads.
    throttle_type = ThrottleType.API

    def __init__(self):
        """Load the scope's default rates, which may be one rate or a list."""
        raw = self.THROTTLE_RATES.get(self.scope)
        if raw is None:
            self.rate = None
            self.default_rates: list[str] = []
        elif isinstance(raw, str):
            self.rate = raw
            self.default_rates = [raw]
        else:
            self.default_rates = list(raw)
            # Set self.rate so DRF base-class attrs have valid defaults.
            self.rate = self.default_rates[0]

        if self.rate is not None:
            self.num_requests, self.duration = self.parse_rate(self.rate)

    def _promo_applies(self, request) -> bool:
        """Whether the x2 promo applies to this user-scope request."""
        return self.scope == "user" and promo_doubling_applies(request.user)

    def get_cache_key(self, request, view):
        """Get the throttle's cache key, with a separate key while the x2 promo applies."""
        key = super().get_cache_key(request, view)
        if key is None:
            return None
        # Promo: isolate doubled-quota usage so reverting to base rates at
        # promo end doesn't count it against the smaller window.
        if self._promo_applies(request):
            return f"{key}_promo2x"
        return key

    def get_effective_rates(self, request) -> list[str]:
        """The rates to enforce for this request.

        Per-user ``APIThrottle`` overrides win over the scope defaults, with
        the x2 promo applied on top when it applies.
        """
        overrides = get_all_throttle_overrides(self.throttle_type)
        rates = overrides.get(request.user.username) or self.default_rates
        if self._promo_applies(request):
            rates = [double_rate(r) for r in rates]
        return rates

    def allow_request(self, request, view):
        """Check the request against every effective rate.

        Requests are allowed if the scope has no rate or there is no cache
        key for the request.
        """
        if self.rate is None:
            return True

        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True

        self.history = self.cache.get(self.key, [])
        self.now = self.timer()

        return self._check_multi_rate(self.get_effective_rates(request))

    def _check_multi_rate(self, rates: list[str]) -> bool:
        """Enforce multiple rate windows against one shared timestamp history.

        All rates share a single in-cache list of request timestamps. The cache
        TTL is the longest window so entries relevant to longer-window checks
        are preserved.

        Args:
            rates: List of rate strings, e.g. ['5/min', '50/hour'].

        Returns:
            True if allowed, False if throttled.
        """
        parsed: list[tuple[int, int, str]] = []
        for r in rates:
            n, d = self.parse_rate(r)
            if n is not None and d is not None:
                parsed.append((n, d, r))
        max_duration = max(d for _, d, _ in parsed)

        # Drop entries older than the longest window.
        while self.history and self.history[-1] <= self.now - max_duration:
            self.history.pop()

        # Check tightest window first for fast rejection.
        for num_requests, duration, rate in sorted(parsed, key=lambda p: p[1]):
            cutoff = self.now - duration
            count = sum(1 for ts in self.history if ts > cutoff)
            if count >= num_requests:
                # Set these so DRF's wait() → correct Retry-After.
                self.num_requests = num_requests
                self.duration = duration
                self.failing_rate = rate
                return self.throttle_failure()

        self.history.insert(0, self.now)
        self._save_history(self.history, max_duration)
        return True

    def wait(self) -> float | None:
        """Compute Retry-After using only timestamps in the failing window.

        DRF's default wait() relies on len(self.history) and a division-based
        calculation, which breaks in multi-rate scenarios:

        1. Overlapping windows: entries from longer durations inflate history
        size, causing available_requests <= 0 and returning None incorrectly.
        2. Dynamic rate changes: if limits are tightened after history has built
        up, the naive count-based approach underestimates pressure within the
        active window.

        Instead, we compute how many requests must expire before a new request fits,
        then return the time until the most recent of those expiring requests leaves
        the window.
        """
        if self.duration is None or self.num_requests is None:
            return None

        window_start = self.now - self.duration
        window_requests = [ts for ts in self.history if ts > window_start]

        # Number of requests that must expire for one new request to be allowed.
        excess_requests = len(window_requests) - self.num_requests + 1
        if excess_requests <= 0 or excess_requests > len(window_requests):
            # <= 0: request is actually within limit (unexpected in throttle_failure context)
            return None

        # history is assumed newest-first
        # The last element in window_requests is the oldest in the window
        # The target is the newest request that must expire
        expiry_time = window_requests[-excess_requests] + self.duration

        return max(expiry_time - self.now, 0.0)

    def throttle_failure(self) -> bool:
        """Raise Throttled with a message tailored to the failing rate."""
        wait = self.wait()
        if self.num_requests == 0:
            # A '0/...' rate is used to block a user; surface that
            # explicitly rather than as a rate-limit message.
            detail = (
                "Request was throttled. Your account is currently "
                "blocked from making API requests."
            )
        else:
            detail = (
                f"Request was throttled. Rate limit exceeded: "
                f"{self.failing_rate}."
            )
        raise Throttled(wait=wait, detail=detail)


class AlertThrottle(ExceptionalUserRateThrottle):
    """Per-user throttle for the search alerts endpoint (scope 'alerts').

    Unlike the global user throttle, this scope has no default rate, so it
    never throttles regular users: members and non-members create alerts
    bounded by their membership quota (see ``check_alert_limits``) and the
    global user throttle. Only users with a commercial agreement, configured
    via an ``APIThrottle`` row of type ALERTS, are throttled here at their
    configured rate, and those same users bypass the membership quota.

    ``SearchAlertViewSet.get_throttles`` wires this throttle in only for
    commercial users' write requests (POST/PUT/PATCH), as the sole throttle
    for those requests. That way commercial alert writes run at the configured
    rate instead of being capped by the global per-user API throttle, while
    their reads still fall back to that global throttle.
    """

    scope = "alerts"
    throttle_type = ThrottleType.ALERTS

    def allow_request(self, request, view):
        """Check the request against the user's configured alert rates.

        This throttle always allows anonymous users and users without an
        ALERTS override.
        """
        if not request.user or not request.user.is_authenticated:
            return True

        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True

        rates = self.get_effective_rates(request)
        if not rates:
            # No commercial alert throttle configured for this user; their
            # alert creation isn't rate-limited beyond the global throttle.
            return True

        self.history = self.cache.get(self.key, [])
        self.now = self.timer()
        return self._check_multi_rate(rates)


class FetchRateThrottle(ExceptionalUserRateThrottle):
    """Dedicated rate limit for the RECAP Fetch API (scope 'fetch').

    Buying PACER documents via the Fetch API is something CourtListener
    wants to encourage, so it runs at its own generous default rate instead
    of being capped by the global per-user API throttle, and that rate
    applies to every authenticated user regardless of membership status.
    See #7503. Individual abusive users can still be capped or blocked via
    a MANUAL ``APIThrottle`` row of this type, same as other scopes.
    """

    scope = "fetch"
    throttle_type = ThrottleType.RECAP_FETCH


class CitationCountRateThrottle(ExceptionalUserRateThrottle):
    """Limits the rate of API calls that may be made by users based on the number of citations they try to look up."""

    def get_citation_count_from_request(self, request, view) -> int:
        """Gets the number of citations from a request.

        This helper method retrieves the number of citations from a request
        object. It first validates the data using the `validate_request_data`
        method. If valid, it extracts the citations list, stores it in the
        view instance and it returns the number of citations in the list.

        Returns:
            int: The number of citations as an integer.
        """
        validated_data = view.validate_request_data(request)
        text = validated_data.get("text", None)
        if not text:
            # Since the 'text' key is missing from the request, the user is
            # likely trying to retrieve opinions using a reporter, volume,
            # and page combination. This approach allows looking up one
            # citation at a time.
            return 1

        citation_objs = filter_out_non_case_law_and_non_valid_citations(
            eyecite.get_citations(text, tokenizer=HYPERSCAN_TOKENIZER)
        )
        view.citation_list = citation_objs
        return len(citation_objs)

    def get_cache_key_for_citations(self, request, view):
        """Get the user's cache key for the citation throttle."""
        return self.cache_format % {
            "scope": "citations",
            "ident": request.user.pk,
        }

    def get_citations_rate(self, request) -> list[str]:
        """Check for a custom citations API rate limit from the database.

        If the authenticated user has a custom rate limit set in the database,
        it returns that value. A rate of '0/min' (or any '0/...') blocks the
        user. Otherwise, it returns the default rate limit.

        Args:
            request: The request object with the user's data.

        Returns:
            Rate string (e.g., '100/hour'), or None if user is blocked.
        """
        default = self.THROTTLE_RATES["citations"]
        if default is None:
            default_rates: list[str] = []
        elif isinstance(default, str):
            default_rates = [default]
        else:
            default_rates = list(default)
        overrides = get_all_throttle_overrides(ThrottleType.CITATION_LOOKUP)
        return overrides.get(request.user.username) or default_rates

    def throttle_request_by_citation_count(self, request, view):
        """Throttle the request if the user's citations exceed any rate window.

        If no window is exceeded, the request's citation count is recorded.

        Raises:
            Throttled: If any rate window has been exceeded.
        """
        rates = self.get_citations_rate(request)
        parsed: list[tuple[int, int]] = [
            (n, d)
            for r in rates
            for n, d in [self.parse_rate(r)]
            if n is not None and d is not None
        ]
        max_duration = max(d for _, d in parsed)

        self.key = self.get_cache_key_for_citations(request, view)
        self.history = self.cache.get(self.key, [])
        self.request_timestamp = self.timer()

        # History entries are [count, inserted_timestamp]. Drop entries older
        # than the longest window, they don't contribute to any check.
        cutoff_longest = self.request_timestamp - max_duration
        while self.history and self.history[-1][1] <= cutoff_longest:
            self.history.pop()

        # Check each rate window, tightest first for fast rejection.
        for (num, duration), rate in sorted(
            zip(parsed, rates, strict=True), key=lambda pair: pair[0][1]
        ):
            window_cutoff = self.request_timestamp - duration
            citations_in_window = sum(
                count for count, ts in self.history if ts > window_cutoff
            )
            if citations_in_window >= num:
                self.throttle_request(num, duration, rate)

        self.save_citation_count(request, view, max_duration)

    def save_citation_count(self, request, view, max_duration: float):
        """Insert [count, inserted_timestamp] into cache history.

        History TTL is the longest rate window; entries are filtered per-rate
        at check time in throttle_request_by_citation_count.
        """
        citation_count = self.get_citation_count_from_request(request, view)
        if not citation_count:
            return

        self.history.insert(0, [citation_count, self.request_timestamp])
        self._save_history(self.history, max_duration)

    def allow_request(self, request, view):
        """Check the request against both the citation and request rates.

        Only POST requests look up citations, so others, such as OPTIONS,
        are only checked against the request rates.

        Raises:
            Throttled: If the citation rate has been exceeded.
        """
        if request.method == "POST":
            self.throttle_request_by_citation_count(request, view)
        return super().allow_request(request, view)

    def throttle_request(
        self, max_num_citations: int, duration: float, rate: str
    ):
        """Raise Throttled for a specific rate window that was exceeded.

        Computes wait_until as the timestamp at which the oldest entry
        contributing to the overrun drops out of the rate's window. An
        oversized single request (count > max_num_citations) is treated as
        occupying proportionally more of the window — e.g., a 60-citation
        request against a 20/min rate reports a 3-minute wait.

        The exception includes details about the throttling:

        - `error_message`: A message indicating the request was throttled.
        - `wait_until`: An ISO 8601 formatted string representing the soonest
                    time the next request can be made without throttling.

        Raises:
            Throttled: The exception includes details about the throttling.
        """
        window_cutoff = self.request_timestamp - duration
        relevant = [
            (count, ts) for count, ts in self.history if ts > window_cutoff
        ]
        soonest_time = None
        for idx in reversed(range(len(relevant))):
            remaining = sum(count for count, _ in relevant[:idx])
            if remaining < max_num_citations or not idx:
                count, ts = relevant[idx]
                effective_duration = (
                    max(count / max_num_citations, 1) * duration
                )
                datetime_obj = datetime.fromtimestamp(
                    ts + effective_duration, UTC
                )
                soonest_time = datetime_obj.isoformat()
                break

        raise Throttled(
            detail={
                "error_message": f"Too many requests (allowed rate: {rate}).",
                "wait_until": soonest_time,
            }
        )


class ApiUsageRateThrottle(ExceptionalUserRateThrottle):
    """Dedicated throttle for the API usage endpoint (scope 'api_usage').

    Has its own cache key, so monitoring usage never consumes the quota being
    monitored, and exhausting the API quota never limits this endpoint.
    """

    scope = "api_usage"

    def get_effective_rates(self, request) -> list[str]:
        """Use the scope's default rates, ignoring per-user overrides."""
        return self.default_rates


class RECAPUsersReadOnly(DjangoModelPermissions):
    """Provides access to users with the right permissions.

    Such users must have the has_recap_api_access flag set on their account for
    this object type.
    """

    perms_map = {
        "GET": ["%(app_label)s.has_recap_api_access"],
        "OPTIONS": ["%(app_label)s.has_recap_api_access"],
        "HEAD": ["%(app_label)s.has_recap_api_access"],
        "POST": ["%(app_label)s.add_%(model_name)s"],
        "PUT": ["%(app_label)s.change_%(model_name)s"],
        "PATCH": ["%(app_label)s.change_%(model_name)s"],
        "DELETE": ["%(app_label)s.delete_%(model_name)s"],
    }


class RECAPUploaders(DjangoModelPermissions):
    """Provides some users upload permissions in RECAP.

    Such users must have the has_recap_upload_access flag set on their account
    """

    perms_map = {
        "GET": ["%(app_label)s.view_%(model_name)s"],
        "OPTIONS": ["%(app_label)s.has_recap_upload_access"],
        "HEAD": ["%(app_label)s.has_recap_upload_access"],
        "POST": ["%(app_label)s.has_recap_upload_access"],
    }


class EmailProcessingQueueAPIUsersWithView(DjangoModelPermissions):
    """Let users with view access read and users with email upload access post."""

    perms_map = {
        "POST": ["%(app_label)s.has_recap_email_upload_access"],
        "GET": ["%(app_label)s.view_%(model_name)s"],
        "HEAD": ["%(app_label)s.view_%(model_name)s"],
        "OPTIONS": ["%(app_label)s.view_%(model_name)s"],
    }


def make_date_str_list(
    start: str | datetime,
    end: str | datetime,
) -> list[str]:
    """Make a list of date strings for a date span.

    Args:
        start: The beginning date, as a string or datetime object
        end: The end date, as a string or datetime object

    Returns:
        A list of dates in the ISO-8601 format
    """
    if isinstance(start, str):
        start = parser.parse(start, fuzzy=False)
    if isinstance(end, str):
        end = parser.parse(end, fuzzy=False)
    return [
        d.date().isoformat() for d in rrule(DAILY, dtstart=start, until=end)
    ]


def invert_user_logs(
    start: str | datetime,
    end: str | datetime,
    add_usernames: bool = True,
) -> dict[str, dict[str, int]]:
    """Aggregate API usage statistics per user over a date range.

    - Anonymous users are aggregated under the key 'AnonymousUser'.
    - Both v3 and v4 API counts are combined in the results.

    Args:
        start: Beginning date (inclusive) for the query range
        end: End date (inclusive) for the query range
        add_usernames: If True, replaces user IDs with usernames as keys.
            When False, uses only user IDs as keys.

    Returns:
        Dictionary mapping user identifiers (usernames if `add_usernames=True`,
        otherwise user IDs) to their daily API usage counts and totals.
        Inner dictionaries are ordered by date. Only dates with usage are included.
    """
    r = get_redis_interface("STATS")
    pipe = r.pipeline()

    dates = make_date_str_list(start, end)
    versions = ["v3", "v4"]
    for d in dates:
        for version in versions:
            pipe.zrange(
                f"api:{version}.user.d:{d}.counts",
                0,
                -1,
                withscores=True,
            )

    # results contains alternating v3/v4 API usage data for each date queried.
    # For example, if querying 2023-01-01 to 2023-01-02, results might look like:
    # [
    #     # 2023-01-01 v3 data: [(user_id, count), ...]
    #     [("1", 100.0), ("2", 50.0)],
    #     # 2023-01-01 v4 data
    #     [("1", 50.0), ("2", 25.0)],
    #     # 2023-01-02 v3 data
    #     [("1", 200.0), ("2", 100.0)],
    #     # 2023-01-02 v4 data
    #     [("1", 100.0), ("2", 50.0)]
    # ]
    # We zip this with dates to combine v3/v4 counts per user per day
    results = pipe.execute()

    out: defaultdict = defaultdict(dict)

    def update_user_counts(_user_id, _count, _date):
        user_is_anonymous = _user_id == "None" or _user_id == "AnonymousUser"
        _user_id = "AnonymousUser" if user_is_anonymous else int(_user_id)
        _count = int(_count)
        out.setdefault(_user_id, OrderedDict())
        out[_user_id].setdefault(_date, 0)
        out[_user_id][_date] += _count
        out[_user_id].setdefault("total", 0)
        out[_user_id]["total"] += _count

    for d, api_usage in zip(dates, batched(results, len(versions))):
        for user_id, count in chain(*api_usage):
            update_user_counts(user_id, count, d)

    # Sort the values
    for k, v in out.items():
        out[k] = OrderedDict(sorted(v.items(), key=lambda t: t[0]))

    if not add_usernames:
        return out

    # Add usernames as alternate keys for every value possible.
    user_keyed_out = {}
    for k, v in out.items():
        try:
            user = User.objects.get(pk=k)
        except User.DoesNotExist, ValueError:
            user_keyed_out[k] = v
        else:
            user_keyed_out[user.username] = v

    return user_keyed_out


def get_user_api_usage(
    user_id: int,
    start: str | datetime,
    end: str | datetime,
) -> dict[str, int]:
    """Get one user's daily API usage counts over a date range.

    Combines v3 and v4 counts using O(1) ZSCORE lookups against the per-day
    sorted sets that ``LoggingMixin`` populates, so the cost is independent of
    how many users hit the API. ``invert_user_logs`` answers the same question
    by reading every day's set in full, which suits the admin-facing reports
    but is wasteful for a single user.

    Args:
        user_id: The pk of the user whose usage to look up
        start: Beginning date (inclusive) for the query range
        end: End date (inclusive) for the query range

    Returns:
        Dictionary mapping ISO dates with usage to their counts, in
        chronological order, followed by a 'total' key. Dates without usage
        are omitted; 'total' is always present.
    """
    r = get_redis_interface("STATS")
    pipe = r.pipeline()
    versions = ["v3", "v4"]
    dates = make_date_str_list(start, end)
    for d in dates:
        for version in versions:
            # Members are written by zincrby with an int pk, which redis-py
            # encodes as its decimal string, so an int argument matches. A
            # mismatch here would read as zero usage rather than erroring.
            pipe.zscore(f"api:{version}.user.d:{d}.counts", user_id)

    # One score (or None) per version per date, e.g.
    # [v3_day1, v4_day1, v3_day2, v4_day2, ...].
    results = pipe.execute()

    out: dict[str, int] = {}
    total = 0
    for d, scores in zip(dates, batched(results, len(versions)), strict=True):
        if count := sum(int(score) for score in scores if score):
            out[d] = count
            total += count
    out["total"] = total
    return out


def get_user_ids_for_date_range(
    start: str | datetime,
    end: str | datetime,
) -> set[int]:
    """Get a list of user IDs that used the API during a span of time.

    Args:
        start: The beginning of when you want to find users. A str to be
            interpreted by dateparser.
        end: The end of when you want to find users.  A str to be
            interpreted by dateparser.

    Returns:
        Set of user IDs during a time period. Will not contain anonymous
        users.
    """
    r = get_redis_interface("STATS")
    pipe = r.pipeline()

    date_strs = make_date_str_list(start, end)
    for d in date_strs:
        pipe.zrange(f"api:v3.user.d:{d}.counts", 0, -1)

    results: list = pipe.execute()
    result_set: set = set().union(*results)
    return {int(i) for i in result_set if i.isdigit()}


def get_count_for_endpoint(endpoint: str, start: str, end: str) -> int:
    """Get the count of hits for an endpoint by name, during a date range.

    Args:
        endpoint: The endpoint to get the count for. Typically something
            like 'docket-list' or 'docket-detail'
        start: The beginning date (inclusive) you want the results for.
        end: The end date (inclusive) you want the results for.

    Returns:
        int: The count for that endpoint
    """
    r = get_redis_interface("STATS")
    pipe = r.pipeline()

    dates = make_date_str_list(start, end)
    for d in dates:
        pipe.zscore(f"api:v3.endpoint.d:{d}.counts", endpoint)
    results = pipe.execute()
    return sum(r for r in results if r)


def get_avg_ms_for_endpoint(endpoint: str, d: datetime) -> float:
    """Get the average response time of an endpoint on a given day.

    Args:
        endpoint: The endpoint to get the average timing for. Typically
            something like 'docket-list' or 'docket-detail'
        d: The date to get the timing for (a date object)

    Returns:
        The average number of ms that endpoint used to serve requests on
        that day.
    """
    d_str = d.isoformat()
    r = get_redis_interface("STATS")
    pipe = r.pipeline()
    pipe.zscore(f"api:v3.endpoint.d:{d_str}.timings", endpoint)
    pipe.zscore(f"api:v3.endpoint.d:{d_str}.counts", endpoint)
    results = pipe.execute()

    return results[0] / results[1]


async def get_coverage_data_fds() -> dict[str, int]:
    """Get estimated row counts for the financial disclosure tables.

    Uses Postgres's table estimates instead of COUNT(*), since exact counts
    of the bigger tables (e.g. investments) are too slow to run in a request.

    Returns:
        A dict mapping item types to their estimated counts.
    """
    # Imported here because cl.search.models imports this module (via
    # cl.users.models), and both of these import cl.search.models.
    from cl.disclosures.models import (
        Agreement,
        Debt,
        FinancialDisclosure,
        Gift,
        Investment,
        NonInvestmentIncome,
        Position,
        Reimbursement,
        SpouseIncome,
    )
    from cl.search.selectors import get_total_estimate_count

    models: dict[str, type[Model]] = {
        "disclosures": FinancialDisclosure,
        "investments": Investment,
        "positions": Position,
        "agreements": Agreement,
        "non_investment_income": NonInvestmentIncome,
        "spousal_income": SpouseIncome,
        "reimbursements": Reimbursement,
        "gifts": Gift,
        "debts": Debt,
    }
    return {
        k: await sync_to_async(get_total_estimate_count)(model._meta.db_table)
        for k, model in models.items()
    }


def get_next_webhook_retry_date(retry_counter: int) -> datetime:
    """Returns the next retry datetime to schedule a webhook retry based on its current retry counter.

    The next retry date is computed based to meet an exponential backoff with a
    starting multiplier of three.

      Retry counter | New Delay
      -------------+------------
            1      |     0:03
            2      |     0:09
            3      |     0:27
            4      |     1:21
            5      |     4:03
            6      |     12:09
            7      |     36:27


    The total elapsed time might vary for each webhook event depending on when
    the retry is executed since the retry method is going to be executed every
    minute. On average the total elapsed time in the 7th retry would be 54
    hours and 39 minutes.

    Args:
        retry_counter: The current retry_counter used to compute the next
            retry date.

    Returns:
        datatime: The next retry datetime.
    """
    INITIAL_TIME = 3  # minutes
    # Update new_next_retry_date exponentially
    return now() + timedelta(minutes=pow(INITIAL_TIME, retry_counter + 1))


WEBHOOK_MAX_RETRY_COUNTER = 7


async def check_webhook_failure_count_and_notify(
    webhook_event: WebhookEvent,
) -> None:
    """Check if a Webhook needs to be disabled and/or send a notification about a failing webhook event. Only email failing webhook notifications based on the oldest active ENQUEUED_RETRY WebhookEvent, avoiding sending notifications for every failing webhook event.

    Args:
        webhook_event: The related WebhookEvent to check.
    """
    # Send failing webhook events notifications for only some of the retries
    notify_on = {
        0: False,
        1: True,  # Send first webhook failing notification
        2: False,
        3: False,
        4: False,
        5: True,  # Send second webhook failing notification
        6: False,
        7: True,  # Send webhook disabled notification
    }
    webhook = await Webhook.objects.aget(webhook_events=webhook_event)
    if not webhook.enabled or webhook_event.debug:
        return

    # pyrefly types Django fields by their read type, so it rejects F()
    # expressions, which Django accepts on assignment.
    webhook.failure_count = F("failure_count") + 1  # type: ignore[bad-assignment]
    update_fields = ["failure_count"]

    current_try_counter = webhook_event.retry_counter
    notify = notify_on[current_try_counter]
    if notify:
        oldest_enqueued_for_retry = await WebhookEvent.objects.filter(
            webhook=webhook,
            event_status=WEBHOOK_EVENT_STATUS.ENQUEUED_RETRY,
            debug=False,
        ).aearliest("date_created")
        if current_try_counter >= WEBHOOK_MAX_RETRY_COUNTER:
            webhook.enabled = False
            update_fields.append("enabled")
            update_fields.append("date_modified")
            # If the parent webhook is disabled mark all current ENQUEUED_RETRY
            # events as ENDPOINT_DISABLED
            await WebhookEvent.objects.filter(
                webhook=webhook,
                event_status=WEBHOOK_EVENT_STATUS.ENQUEUED_RETRY,
                debug=False,
            ).aupdate(
                event_status=WEBHOOK_EVENT_STATUS.ENDPOINT_DISABLED,
                date_modified=now(),
            )
        if oldest_enqueued_for_retry.pk == webhook_event.pk:
            failure_counter = current_try_counter + 1
            await sync_to_async(notify_failing_webhook.delay)(
                webhook_event.pk, failure_counter, webhook.enabled
            )

    # Save webhook and avoid emailing admins via signal in cl.users.signals
    await webhook.asave(update_fields=update_fields)


def update_webhook_event_after_request(
    webhook_event: WebhookEvent,
    response: Response | None = None,
    error: str | None = "",
) -> None:
    """Update the webhook event after sending the POST request.

    If the webhook event fails, increase the retry counter, next retry date and
    increase its parent webhook failure count. If the webhook event reaches the
    max retry counter marks it as Failed. If there is no error marks it as
    Successful.

    Args:
        webhook_event: The WebhookEvent to update.
        response: Optional in case we receive a requests Response object, to
            update the WebhookEvent accordingly.
        error: Optional, if we don't receive a request Response we'll
            receive an error to log it.
    """
    failed_request = False
    data = ""
    status_code = None
    if response is not None:
        # The webhook response is consumed as a stream to avoid blocking the
        # process and overflowing memory on huge responses. We only read and
        # store the first 4KB
        for chunk in response.iter_content(1024 * 4, decode_unicode=True):
            data = chunk
            break
        response.close()
        status_code = response.status_code
        # If the response status code is not 2xx. It's considered a failed
        # attempt, and it'll be enqueued for retry.
        if not 200 <= response.status_code < 300:
            failed_request = True
    webhook_event.status_code = status_code
    webhook_event.response = data

    if failed_request or error:
        if error is None:
            error = ""
        webhook_event.error_message = error
        async_to_sync(check_webhook_failure_count_and_notify)(webhook_event)
        if webhook_event.retry_counter >= WEBHOOK_MAX_RETRY_COUNTER:
            # If the webhook has reached the max retry counter, mark as failed
            webhook_event.event_status = WEBHOOK_EVENT_STATUS.FAILED
            webhook_event.retry_counter = F("retry_counter") + 1  # type: ignore[bad-assignment]
            webhook_event.save()
            return

        webhook_event.next_retry_date = get_next_webhook_retry_date(
            webhook_event.retry_counter
        )
        webhook_event.retry_counter = F("retry_counter") + 1  # type: ignore[bad-assignment]
        webhook_event.event_status = WEBHOOK_EVENT_STATUS.ENQUEUED_RETRY
        if webhook_event.debug:
            # Test events are not enqueued for retry.
            webhook_event.event_status = WEBHOOK_EVENT_STATUS.FAILED
    else:
        webhook_event.event_status = WEBHOOK_EVENT_STATUS.SUCCESSFUL
        if not webhook_event.debug:
            # Only log successful webhook events and not debug.
            results = log_webhook_event(webhook_event.webhook.user.pk)
            handle_webhook_events(results, webhook_event.webhook.user)
            event_type_label = WEBHOOK_EVENT_TYPE_TO_STAT.get(
                webhook_event.webhook.event_type
            )
            if event_type_label:
                tally_stat(
                    StatMetric.WEBHOOKS_SENT,
                    labels={"event_type": event_type_label},
                )
    webhook_event.save()


class WebhookKeyType(TypedDict):
    """The ``webhook`` key of a webhook event's payload."""

    event_type: int
    version: int
    date_created: str | None
    deprecation_date: str | None


def get_webhook_deprecation_date(webhook_deprecation_date: str) -> str:
    """Convert a webhook deprecation date string to ISO-8601 format with UTC timezone.

    Args:
        webhook_deprecation_date: The deprecation date as a string in
            "YYYY-MM-DD" format.

    Returns:
        The ISO-8601 formatted date string with UTC timezone.
    """
    return (
        datetime.strptime(webhook_deprecation_date, "%Y-%m-%d")
        .replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=UTC)
        .isoformat()
    )


def get_selectable_webhook_versions(
    gated_version: WebhookVersions | None = None,
    enabled: bool = False,
) -> list[tuple[int, str]]:
    """Return the webhook versions users can pick for a new webhook.

    Use it to hold back a webhook release until it launches.

    Args:
        gated_version: The first version to hold back. It and every later
            version are left out unless enabled is True. If None, every
            version is returned.
        enabled: Whether the gated release is live, e.g. the value of the
            flag or setting that controls it.

    Only the versions offered for new webhooks are limited. Existing webhooks
    of a gated version keep working and stay editable.
    """
    if gated_version is None or enabled:
        return list(WebhookVersions.choices)
    return [
        (version, label)
        for version, label in WebhookVersions.choices
        if version < gated_version
    ]


def generate_webhook_key_content(webhook: Webhook) -> WebhookKeyType:
    """Generate a dictionary representing the content for the webhook key.

    Args:
        webhook: The Webhook instance.

    Returns:
        A dictionary containing webhook details, event type, version,
        creation date in ISO format, and deprecation date according webhook version.
    """
    deprecation_date: str | None = None
    match webhook.version:
        case WebhookVersions.v1:
            deprecation_date = get_webhook_deprecation_date(
                settings.WEBHOOK_V1_DEPRECATION_DATE
            )
        case WebhookVersions.v2:
            deprecation_date = None

    return {
        "event_type": webhook.event_type,
        "version": webhook.version,
        "date_created": webhook.date_created.isoformat(),
        "deprecation_date": deprecation_date,
    }


def get_webhook_logging_prefix() -> str:
    """Simple tool for getting the prefix for logging webhook requests.

    Useful for mocking the logger.
    """
    return "webhook:v1"


def log_webhook_event(webhook_user_id: int) -> list[int | float]:
    """Log a successful webhook event to redis.

    Args:
        webhook_user_id: The webhook user id

    Returns:
        A list of successful webhook events' global count and the user's
        webhook count.
    """
    r = get_redis_interface("STATS")
    pipe = r.pipeline()
    webhook_prefix = get_webhook_logging_prefix()

    # Global tallies for all webhook endpoints and users.
    pipe.incr(f"{webhook_prefix}.count")

    # Use a sorted set to store the user stats, with the score representing
    # the number of successful webhook request the user made in total.
    pipe.zincrby(f"{webhook_prefix}.user.counts", 1, webhook_user_id)

    return pipe.execute()


def handle_webhook_events(results: list[int | float], user: User) -> None:
    """Create global and user tracking events if a webhook milestone is reached.

    Args:
        results: A list of successful webhook events' global count and the
            user's webhook count.
        user: The webhook user
    """
    total_count = results[0]
    user_count = results[1]

    if total_count in MILESTONES_FLAT:
        Event.objects.create(
            description=f"Webhooks have logged {total_count} total successful events."
        )

    if user_count in MILESTONES_FLAT:
        Event.objects.create(
            description=f"User '{user.username}' has placed their "
            f"{intcomma(ordinal(user_count))} webhook event.",
            user=user,
        )


class DynamicFieldsMixin:
    """A serializer mixin that takes an additional `fields` argument that controls which fields should be displayed."""

    @property
    def prevent_nested_processing(self) -> bool:
        """True when this serializer is not the root nor a root’s list-child."""
        return not (
            self is self.root  # type: ignore[attr-defined]
            or (
                self.parent is self.root  # type: ignore[attr-defined]
                and getattr(self.parent, "many", False)  # type: ignore[attr-defined]
            )
        )

    @cached_property
    def fields(self):
        """Filters the fields according to the `fields` query parameter.

        A blank `fields` parameter (?fields) will remove all fields. Not
        passing `fields` will pass all fields individual fields are comma
        separated (?fields=id,name,url,email).

        """
        fields = super().fields

        if not hasattr(self, "_context"):
            # We are being called before a request cycle
            return fields

        if self.prevent_nested_processing:
            return fields

        try:
            request = getattr(self, "context", {})["request"]
        except KeyError:
            conf = getattr(settings, "DRF_DYNAMIC_FIELDS", {})
            if conf.get("SUPPRESS_CONTEXT_WARNING", False) is not True:
                warnings.warn(
                    "Context does not have access to request. "
                    "See README for more information."
                )
            return fields

        params = request.GET
        source = get_source_path(self)
        level = compute_level(self)

        filter_fields = self.get_filter_fields(
            params.get("fields", None), level, source
        )
        omit_fields = self.get_omit_fields(
            params.get("omit", None), level, source
        )

        # Drop any fields that are not specified in the `fields` argument.
        existing = set(fields.keys())
        if filter_fields is None:
            # no fields param given, don't filter.
            allowed = existing
        else:
            allowed = set(filter(None, filter_fields))

        # omit fields in the `omit` argument.
        omitted = set(filter(None, omit_fields))

        for field in existing:
            if field not in allowed:
                fields.pop(field, None)

            if field in omitted:
                fields.pop(field, None)

        return fields

    def get_filter_fields[Default: Iterable[str] | None](
        self,
        params,
        level: int,
        source: str,
        default: Default = None,
        include_parent: bool = True,
    ) -> Iterable[str] | Default:
        """Split a comma-separated fields parameter, or return ``default`` if it is missing."""
        try:
            return params.split(",")
        except AttributeError:
            return default

    def get_omit_fields(self, params, level, source):
        """Split a comma-separated omit parameter, or return an empty list if it is missing."""
        return self.get_filter_fields(
            params, level, source, default=[], include_parent=False
        )


class NestedDynamicFieldsMixin(DynamicFieldsMixin):
    """A serializer mixin that extends DynamicFieldsMixin to allow nested serializers to filter their fields based on the original `fields` query parameter.

    Unlike the base mixin—which only applies filtering at the root serializer,
    this subclass:

    - Disables the `prevent_nested_processing` guard, allowing each level of nested
    serializer to apply field filtering independently.
    - Overrides `get_filter_fields` to slice the raw `fields` string
    down to exactly those names relevant at this serializer’s
    current nesting depth (using get_fields_for_level_and_prefix).
    - `get_filter_fields` first delegates to the super method for splitting
      the comma‐separated string, then calls a helper that:
        • Selects only the fields that are nested under this serializer's path in
          the hierarchy
        • Returns direct children at depth `level + 1`
    """

    @property
    def prevent_nested_processing(self):
        """Always False, so every nesting level filters its fields."""
        return False

    def get_filter_fields[Default: Iterable[str] | None](
        self,
        params,
        level: int,
        source: str,
        default: Default = None,
        include_parent: bool = True,
    ) -> set[str] | Default:
        """Parse the raw `fields` parameter and return the subset of fields that apply at this serializer’s nesting level under the given source prefix."""
        fields = super().get_filter_fields(
            params, level, source, default, include_parent
        )
        return get_fields_for_level_and_prefix(
            fields,
            level,
            source,
            default=default,
            include_parent=include_parent,
        )


def get_source_path(serializer) -> str:
    """Recursively walks up the serializer tree to build the nested field path."""
    parent = getattr(serializer, "parent", None)
    if not parent:
        return ""
    parent_path = get_source_path(parent)
    name = getattr(serializer, "field_name", None)
    if not name:
        return parent_path
    return f"{parent_path}__{name}" if parent_path else name


def get_fields_for_level_and_prefix[
    Fields: Iterable[str] | None,
    Default: Iterable[str] | None,
](
    fields_list: Fields,
    level: int,
    source: str,
    include_parent: bool,
    default: Default,
) -> set[str] | Default:
    """Extract the field names relevant to a specific nesting depth from a list of double‑underscore lookup strings."""
    if not fields_list:
        return default

    prefix = source.split("__") if source else []
    allowed = set()
    # pyrefly:ignore[not-iterable]
    for f in fields_list:
        parts = f.split("__")

        if parts[:level] != prefix:
            continue

        if len(parts) <= level + 1:
            allowed.add(parts[-1])
            continue

        if len(parts) > level + 1 and include_parent:
            # include parent field to ensure nesting proceeds
            allowed.add(parts[level])
            continue

    # If the only allowed fields are exactly the prefix itself,
    # fall back to default
    if allowed == set(prefix):
        return default

    return allowed


def compute_level(serializer) -> int:
    """Recursively count how many ancestors of `serializer` are not ListSerializer instances. Stops when parent is None."""
    parent = getattr(serializer, "parent", None)
    if parent is None:
        # base case, reached the top
        return 0

    # if this immediate parent is a ListSerializer, don’t count it, otherwise 1
    this_level = 0 if isinstance(parent, serializers.ListSerializer) else 1

    # recurse on the parent itself
    return this_level + compute_level(parent)


class RetrieveFilteredFieldsMixin:
    """Serializer mixin that works out which model fields the ``fields`` and ``omit`` parameters leave out."""

    @staticmethod
    def _get_concrete_fields_for_model(model: type[Model]) -> list[str]:
        return [
            f.name
            for f in model._meta.get_fields()
            if getattr(f, "concrete", False)
        ]

    def _filter_top_level_fields_to_defer(
        self, field_list: set[str] | None, keep_if: Callable
    ) -> list[str]:
        """Method to retrieve the top-level fields to defer, given a list of field names (allow or omit) and a condition that determines which fields to defer.

        Args:
            field_list: A list of field names to filter by.
            keep_if: A function that takes a field name and returns a
                boolean indicating whether to defer the field.

        Returns:
            A list of top field names to defer
        """
        meta = getattr(self, "Meta", None)
        model = getattr(meta, "model", None)
        if not field_list or model is None:
            return []

        all_fields = self._get_concrete_fields_for_model(model)
        return [name for name in all_fields if keep_if(name, field_list)]

    def _get_disallowed_top_level_fields_to_defer(self) -> list[str]:
        """Determine which top-level model fields should be deferred when an explicit fields filter is in use. Other model fields not explicitly included in 'fields' are deferred.

        Returns:
            A list of disallowed top field names to defer
        """
        allow = getattr(self, "_flat_allow", None)
        return self._filter_top_level_fields_to_defer(
            allow, keep_if=lambda name, allow: name not in allow
        )

    def _get_omit_top_level_fields_to_defer(self) -> list[str]:
        """Determine which top-level model fields should be deferred when an explicit omit filter is in use. Valid database fields in the omit list will be deferred.

        Returns:
            A list of omit top field names to defer.
        """
        omit = getattr(self, "_flat_omit", None)
        return self._filter_top_level_fields_to_defer(
            omit, keep_if=lambda name, omit: name in omit
        )

    def _get_nested_level_fields_to_defer(
        self,
        nested_mapping: defaultdict[str, list[str]] | dict,
        should_defer: Callable,
    ) -> dict[str, tuple[type[Model], list[str]]]:
        """Method to retrieve nested fields to defer based on a mapping and a defer condition.

        Args:
            nested_mapping: A nested mapping from fields to defer
            should_defer: A function that takes a field name and returns a
                boolean indicating whether to defer the field.

        Returns:
            A dict mapping each nested field's source to its model and the
            fields to defer.
        """
        nested_defer_map: dict[str, tuple[type[Model], list[str]]] = {}
        for parent, items in nested_mapping.items():
            field = getattr(self, "fields", {}).get(parent)
            if not field:
                continue

            child_serializer = getattr(field, "child", field)
            meta = getattr(child_serializer, "Meta", None)
            nested_model = (
                getattr(meta, "model", None) if meta is not None else None
            )
            if nested_model is None:
                continue

            child_names: list[str] = []
            # Filter out nested fields that have a database column associated
            # with them.
            field_names = self._get_concrete_fields_for_model(nested_model)
            # Determine which nested fields to defer
            child_names.extend(
                name for name in field_names if should_defer(name, items)
            )

            if child_names:
                # Keyed by source, the relation to prefetch, since a field
                # like texas_documents reads texasdocument_set.
                nested_defer_map[field.source] = (nested_model, child_names)

        return nested_defer_map

    def _get_disallowed_nested_level_fields_to_defer(
        self,
    ) -> dict[str, tuple[type[Model], list[str]]]:
        """Determine which top-level model fields should be deferred when an explicit fields filter is in use. Other model fields not explicitly included in 'fields' are deferred.

        Returns:
            A dict containing the mapping of nested fields to defer.
        """
        allow_map = getattr(self, "_nested_allow", {})
        return self._get_nested_level_fields_to_defer(
            allow_map,
            should_defer=lambda name, allow_list: name not in allow_list,
        )

    def _get_omit_nested_level_fields_to_defer(
        self,
    ) -> dict[str, tuple[type[Model], list[str]]]:
        """Determine which nested-model fields should be deferred for each nested serializer when an explicit omit filter is in use.

        Returns:
            A dict containing the mapping of nested fields to defer.
        """
        omit_map = getattr(self, "_nested_omit", {})
        return self._get_nested_level_fields_to_defer(
            omit_map, should_defer=lambda name, omit_list: name in omit_list
        )

    def get_deferred_model_fields(
        self,
    ) -> tuple[list[str], dict[str, tuple[type[Model], list[str]]]]:
        """Returns a flat list of omitted model-fields; top-level and nested.

        Ensures that parsing of "fields"/"omit" has run by accessing ".fields".

        Returns:
            A two tuple of top fields names to defer and a dict containing
            the mapping of nested fields to defer.
        """
        self._flat_allow = set()
        self._flat_omit = set()
        self._nested_allow = defaultdict(list)
        self._nested_omit = defaultdict(list)
        try:
            request = getattr(self, "context", {})["request"]
        except KeyError:
            logger.error("Serializer context does not have access to request.")
            return [], {}

        params = request.GET
        try:
            filter_fields = params.get("fields", None).split(",")
        except AttributeError:
            filter_fields = []

        try:
            omit_fields = params.get("omit", None).split(",")
        except AttributeError:
            omit_fields = []

        # store top-level and nested fields specified in the `fields` argument.
        for filtered_field in filter_fields:
            if "__" in filtered_field:
                parent, child = filtered_field.split("__", 1)
                self._nested_allow[parent].append(child)
                # If a nested field is allowed the related parent level field
                # must also be allowed
                self._flat_allow.add(parent)
            else:
                self._flat_allow.add(filtered_field)

        # store top-level and nested fields in the `omit` argument.
        for omitted_field in omit_fields:
            if "__" in omitted_field:
                parent, child = omitted_field.split("__", 1)
                self._nested_omit[parent].append(child)
            else:
                self._flat_omit.add(omitted_field)

        # Top‑level fields to defer
        omit_top = self._get_omit_top_level_fields_to_defer()
        disallowed_top = self._get_disallowed_top_level_fields_to_defer()
        top_fields = list(set(omit_top + disallowed_top))

        # Nested specs to defer
        defer_omit = self._get_omit_nested_level_fields_to_defer()
        defer_disallowed = self._get_disallowed_nested_level_fields_to_defer()

        # Merge child lists under each parent
        nested_to_defer: dict[str, tuple[type[Model], list[str]]] = {}
        for parent in defer_omit.keys() | defer_disallowed.keys():
            if parent in defer_omit:
                model, omit_names = defer_omit[parent]
            else:
                model, omit_names = defer_disallowed[parent]

            disallowed_names = (
                defer_disallowed[parent][1]
                if parent in defer_disallowed
                else []
            )
            combined = set(omit_names) | set(disallowed_names)
            nested_to_defer[parent] = (model, list(combined))

        return top_fields, nested_to_defer


class DeferredFieldsMixin:
    """ViewSet Mixin that does the following.

    - defers top‐level model columns based on omit/fields
    - omit deferring select related fields
    - builds a Prefetch for each nested relation to defer its columns,
    merging cleanly with any existing prefetches in the right order.
    """

    def get_queryset(self) -> QuerySet:
        """Get the queryset with the serializer's omitted fields deferred.

        Querysets that use ``values()`` or ``annotate()`` are returned as is.
        """
        qs = super().get_queryset()  # type: ignore[misc]
        # Skip for queries that uses values() or annotate()
        if qs.query.values_select or qs.query.annotations:
            return qs

        existing_select_related = set(qs.query.select_related or ())
        original_fields_defer_only, is_defer = qs.query.deferred_loading
        original_deferred_fields = (
            set(original_fields_defer_only) if is_defer else set()
        )
        serializer = self.get_serializer_class()(  # type: ignore[attr-defined]
            context=self.get_serializer_context()  # type: ignore[attr-defined]
        )

        parent_fields, nested_map = serializer.get_deferred_model_fields()
        # Remove select_related fields from the top-level deferred fields.
        # Add the original deferred fields.
        parent_defer_to_keep = (
            set(parent_fields) - existing_select_related
        ) | original_deferred_fields
        qs = qs.defer(*parent_defer_to_keep)

        # Prepare to rebuild prefetch_related in correct order
        nested_prefetches = []
        existing_simple_lookups = list(qs._prefetch_related_lookups)
        # Prefetch objects the view declared, by relation. The deferral builds
        # on their querysets instead of replacing them, so their filters and
        # ordering survive the fields and omit params.
        declared_prefetches = {
            lookup.prefetch_to: lookup
            for lookup in existing_simple_lookups
            if isinstance(lookup, Prefetch)
        }
        parent_model = serializer.Meta.model
        for parent_field, (child_model, child_fields) in nested_map.items():
            # Look for FKs in the child serializer linked to the parent model.
            # f.many_to_one is True for ForeignKey fields
            # and f.remote_field.model is the parent model.
            fk_names = {
                f.name
                for f in child_model._meta.get_fields()
                if getattr(f, "many_to_one", False)
                and getattr(f.remote_field, "model", None) == parent_model
            }
            child_fields = [f for f in child_fields if f not in fk_names]
            if not child_fields:
                continue
            declared = declared_prefetches.get(parent_field)
            if declared is not None and declared.queryset is not None:
                # Django rejects two Prefetches of one relation with
                # different querysets, so replace the declared one.
                existing_simple_lookups.remove(declared)
                child_qs = declared.queryset
            else:
                child_qs = child_model.objects.all()  # type: ignore[attr-defined]
            nested_prefetches.append(
                Prefetch(parent_field, queryset=child_qs.defer(*child_fields))
            )

        new_qs = qs._clone()
        # Apply prefetches in the correct order to prevent conflicts.
        new_qs._prefetch_related_lookups = (
            nested_prefetches + existing_simple_lookups
        )
        return new_qs


class WaffleFlagMixin:
    """ViewSet mixin that answers 404 unless the ``waffle_flag`` is active.

    The flag is checked after authentication, so flags that target users or
    groups work for token and OAuth requests too. Register the viewset with
    ``cl.api.drf_routers.WaffleFlagRouter`` so the API root also hides its
    route while the flag is off.
    """

    waffle_flag: str

    def check_permissions(self, request: Request) -> None:
        """Raise a 404 if the flag is off, then check the usual permissions."""
        # DRF's authentication also sets the user on the Django request,
        # which is what waffle reads to target users and groups.
        if not flag_is_active(request._request, self.waffle_flag):
            raise NotFound()
        super().check_permissions(request)  # type: ignore[misc]
