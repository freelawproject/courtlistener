"""General-purpose template tags and filters."""

import random
import re
import urllib.parse
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from django import template
from django.core.exceptions import ValidationError
from django.template.defaultfilters import date as date_filter
from django.utils.dateparse import parse_datetime
from django.utils.formats import date_format
from django.utils.html import escape, format_html
from django.utils.safestring import SafeString, mark_safe
from django.utils.timezone import make_aware
from elasticsearch.dsl import AttrDict, AttrList
lazy from django.template import Context
lazy from django.template.context import RequestContext

from cl.search.constants import (
    ALERTS_HL_TAG,
    CORPUS_SEARCH_SCOPES,
    SEARCH_HL_TAG,
)
from cl.search.models import SEARCH_TYPES, Court

register = template.Library()


@register.simple_tag(takes_context=True)
def get_full_host(context, username=None, password=None):
    """Return the current URL with the correct protocol and port.

    No trailing slash.

    Args:
        context: The template context that is passed in.
        username: A HTTP Basic Auth username to show in the URL
        password: A HTTP Basic Auth password to show in the URL
    """
    if any([username, password]):
        assert all([username, password]), (
            "If a username is provided, a "
            "password must also be provided and "
            "vice versa."
        )
    r = context.get("request")
    if r is None:
        protocol = "http"
        domain_and_port = "courtlistener.com"
    else:
        protocol = "https" if r.is_secure() else "http"
        domain_and_port = r.get_host()

    return mark_safe(
        "{protocol}://{username}{password}{domain_and_port}".format(
            protocol=protocol,
            username="" if username is None else username,
            password="" if password is None else f":{password}@",
            domain_and_port=domain_and_port,
        )
    )


@register.simple_tag(takes_context=True)
def get_canonical_element(context: Context) -> SafeString:
    """Render a canonical link element for the request's path on the full host."""
    href = f"{get_full_host(context)}{context['request'].path}"
    return format_html(
        '<link rel="canonical" href="{}" />',
        href,
    )


@register.simple_tag(takes_context=False)
def granular_date(
    obj, field_name, granularity=None, iso=False, default="Unknown"
):
    """Return the date truncated according to its granularity.

    Args:
        obj: The object to get the value from
        field_name: The attribute to be converted to a string.
        granularity: The granularity to perform. If None, we assume that
            getattr(obj, 'date_%s_field_name') will work.
        iso: Whether to return an iso8601 date or a human readable one.
        default: The value to return when the date is empty.

    Returns:
        A string representation of the date.
    """
    from cl.people_db.models import (
        GRANULARITY_DAY,
        GRANULARITY_MONTH,
        GRANULARITY_YEAR,
    )

    if not isinstance(obj, dict):
        # Convert it to a dict. It's easier to convert this way than from a dict
        # to an object.
        obj = obj.__dict__

    d = obj.get(field_name, None)
    if granularity is None:
        date_parts = field_name.split("_")
        granularity = obj[f"{date_parts[0]}_granularity_{date_parts[1]}"]

    if not d:
        return default
    if iso is False:
        if granularity == GRANULARITY_DAY:
            return date_format(d, format="F j, Y")
        if granularity == GRANULARITY_MONTH:
            return date_format(d, format="F, Y")
        if granularity == GRANULARITY_YEAR:
            return date_format(d, format="Y")
    else:
        if granularity == GRANULARITY_DAY:
            return date_format(d, format="Y-m-d")
        if granularity == GRANULARITY_MONTH:
            return date_format(d, format="Y-m")
        if granularity == GRANULARITY_YEAR:
            return date_format(d, format="Y")

    raise ValidationError(
        "Fell through date granularity template tag. This could mean that you "
        "have a date without an associated granularity. Did you apply the "
        "validation rules? Is full_clean() getting called in your save() "
        "method?"
    )


@register.filter
def get(mapping, key):
    """Emulates the dictionary get.

    Useful when keys have spaces or other punctuation.
    """
    return mapping.get(key, "")


@register.simple_tag
def random_int(a: int, b: int) -> int:
    """Return a random integer from ``a`` to ``b``, inclusive."""
    return random.randint(a, b)


@register.filter
def docket_entry_fragment(doc: AttrDict) -> str:
    """Return the URL fragment of a RECAP search document's entry on the docket page, e.g. "#entry-7", or "". Use it to link documents without a page of their own to their entry.

    :param doc: The document's ES content, as get_es_doc_content returns it.
    :return: The fragment, including its "#", or "".
    """
    # Imported here because elasticsearch_utils imports models that import
    # this module, which would make a top-level import circular.
    from cl.lib.elasticsearch_utils import get_docket_entry_fragment

    return get_docket_entry_fragment(doc)


@register.filter
def get_es_doc_content(
    mapping: AttrDict | dict, scheduled_alert: bool = False
) -> AttrDict | dict | str:
    """Returns the ES document content placed in the "_source" field if the document is an AttrDict, or just returns the content if it's not necessary to extract from "_source" such as in scheduled alerts where the content is a dict.

    Args:
        mapping: The AttrDict or dict instance to extract the content from.
        scheduled_alert: A boolean indicating if the content belongs to a
            scheduled alert where the content is already in place.

    Returns:
        The ES document content.
    """
    if scheduled_alert:
        return mapping
    try:
        return mapping["_source"]
    except KeyError:
        return ""


@register.simple_tag
def citation(obj) -> str:
    """Build the citation string for an object."""
    # Inline import to avoid circular dependency
    from cl.opinion_page.utils import build_citation_string

    return build_citation_string(obj)


@register.simple_tag
def contains_highlights(content: str, alert: bool = False) -> bool:
    """Check if a given string contains the mark tag used in highlights.

    Args:
        content: The input string to check.
        alert: Whether this tag is being used in the alert template.

    Returns:
        True if the mark highlight tag is found, otherwise False.
    """
    hl_tag = ALERTS_HL_TAG if alert else SEARCH_HL_TAG
    pattern = rf"<{hl_tag}>.*?</{hl_tag}>"
    matches = re.findall(pattern, content)
    return bool(matches)


@register.filter
def render_string_or_list(value: Any) -> Any:
    """Filter to render list of strings separated by commas or the original value.

    Args:
        value: The value to be rendered.

    Returns:
        The original value or comma-separated values.
    """
    if isinstance(value, (list | AttrList)):
        return ", ".join(str(item) for item in value)
    return value


# HTML tag pattern for splitting text into tags vs. content.
_HTML_TAG_RE = re.compile(r"(<[^>]+>)")


@register.filter(is_safe=True)
def highlight_query(text: str, query: str) -> str:
    """Wrap quoted phrases from *query* in ``<mark>`` tags within already-escaped HTML text.

    Only quoted phrases (e.g. ``"fair use"``) are highlighted — these
    correspond to the keyword component of a hybrid semantic search.

    Designed to run *after* ``linebreaksbr`` and ``read_more`` so that
    the ``<mark>`` tags are never broken by word-level truncation.
    Only highlights inside text content — HTML tags are left untouched.

    Args:
        text: The rendered HTML string (already escaped).
        query: The raw search query typed by the user.

    Returns:
        HTML-safe string with matching phrases wrapped in
        ``<mark>``.
    """
    if not query or not text:
        return text

    text = str(text)

    # Only extract quoted phrases — these are the keyword part of a
    # hybrid search and the only terms we want to visually highlight.
    phrases = [p.strip() for p in re.findall(r'"([^"]*)"', query) if p.strip()]
    if not phrases:
        return text

    # HTML-escape each phrase so it matches against the already-escaped
    # text (e.g. & → &amp;), then regex-escape for safe pattern use,
    # sorted by length to avoid partial matches (e.g. "fair use" before "fair").
    pattern = "|".join(
        re.escape(escape(p)) for p in sorted(phrases, key=len, reverse=True)
    )

    # Split into HTML tags and text runs; only highlight in text runs.
    # Word boundaries (\b) prevent partial matches inside longer words.
    parts = _HTML_TAG_RE.split(text)
    for i, part in enumerate(parts):
        if not part.startswith("<"):
            parts[i] = re.sub(
                rf"\b({pattern})\b",
                r"<mark>\1</mark>",
                part,
                flags=re.IGNORECASE,
            )

    return mark_safe("".join(parts))


@register.filter
def get_highlight(result: AttrDict | dict[str, Any], field: str) -> Any:
    """Returns the highlighted version of the field is present, otherwise, falls back to the original field value.

    Args:
        result: The search result object.
        field: The name of the field for which to retrieve the highlighted
            version.

    Returns:
        The highlighted field value if available, otherwise, the original
        field value.
    """
    hl_value = None
    original_value = getattr(result, field, "")
    if isinstance(result, AttrDict) and hasattr(result.meta, "highlight"):
        hl_value = getattr(result.meta.highlight, field, None)
    elif isinstance(result, dict):
        hl_value = result.get("meta", {}).get("highlight", {}).get(field)
        original_value = result.get(field, "")

    return render_string_or_list(hl_value) if hl_value else original_value


@register.simple_tag
def extract_q_value(query: str) -> str:
    """Extract the value of the "q" parameter from a URL-encoded query string.

    Args:
        query: The URL-encoded query string.

    Returns:
        The value of the "q" parameter or an empty string if "q" is not found.
    """
    parsed_query = urllib.parse.parse_qs(query)
    return parsed_query.get("q", [""])[0]


@register.simple_tag(takes_context=True)
def alerts_supported(context: RequestContext, search_type: str) -> bool:
    """Determine if search alerts are supported based on the search type and flag status.

    Args:
        context: The template context, which includes the request, required
            for the waffle flag.
        search_type: The type of search being performed.

    Returns:
        True if alerts are supported, False otherwise.
    """
    return search_type in (
        SEARCH_TYPES.OPINION,
        SEARCH_TYPES.ORAL_ARGUMENT,
        SEARCH_TYPES.RECAP,
    )


@register.filter
def group_courts(courts: list[Court], num_columns: int) -> list:
    """Divide courts in equal groupings while keeping related courts together.

    Args:
        courts: Courts to group.
        num_columns: Number of groups wanted

    Returns:
        The courts grouped together
    """
    column_len = len(courts) // num_columns
    remainder = len(courts) % num_columns

    groups = []
    start = 0
    for index in range(num_columns):
        # Calculate the end index for this chunk
        end = start + column_len + (1 if index < remainder else 0)

        # Find the next COLR as a starting point (Court of last resort)
        COLRs = [Court.TERRITORY_SUPREME, Court.STATE_SUPREME]
        while end < len(courts) and courts[end].jurisdiction not in COLRs:
            end += 1

        # Create the column and add it to result
        groups.append(courts[start:end])
        start = end

    return groups


@register.filter
def format_date(date_str: str) -> str:
    """Formats a date string in the format 'F jS, Y'.

    Useful for formatting ES child document results where dates are not date
    objects.
    """
    try:
        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
        return date_filter(date_obj, "F jS, Y")
    except ValueError, TypeError:
        return date_str


@register.filter
def parse_utc_date(datetime_object: str | datetime) -> datetime:
    """Parse an ISO-8601 UTC datetime string or a naive datetime UTC object and return a timezone-aware datetime in UTC.

    Args:
        datetime_object: A string representing a UTC datetime in ISO 8601
            format or a naive UTC datetime object.

    Returns:
        A timezone-aware datetime object with UTC as the timezone.
    """
    return make_aware(
        (
            parse_datetime(datetime_object)
            if isinstance(datetime_object, str)
            else datetime_object
        ),
        UTC,
    )


@register.filter
def datetime_in_utc(date_obj) -> str:
    """Formats a datetime object in UTC with timezone displayed.

    For example: 'Nov. 25, 2024, 01:28 p.m. UTC'.
    """
    if date_obj is None:
        return ""
    try:
        return date_filter(
            date_obj.astimezone(UTC),
            "M. j, Y, h:i a T",
        )
    except ValueError, TypeError:
        return date_obj


@register.filter
def build_docket_id_q_param(request_q: str, docket_id: str) -> str:
    """Build a query string that includes the docket ID and any existing query parameters.

    Args:
        request_q: The current query string, if present.
        docket_id: The docket_id to append to the query string.

    Returns:
        The query string with the docket_id included.
    """
    if request_q:
        return f"({request_q}) AND docket_id:{docket_id}"
    return f"docket_id:{docket_id}"


@register.filter
def humanize_number(value):
    """Formats a number into a human-readable abbreviated form.

    Args:
        value: The number to format. Can be an integer, float, or string representation of a number.

    Returns:
        The formatted number as a string. If the input cannot be converted to a number, it is returned as-is.

    Example usage:
        >>> humanize_number(500)
        '500'
        >>> humanize_number(1050)
        '1K'
        >>> humanize_number(10987)
        '11K'
        >>> humanize_number(1500000)
        '1.5M'
        >>> humanize_number(2000000000)
        '2B'
    """
    try:
        num = float(f"{value:.3g}")
    except TypeError, ValueError:
        return value

    if num < 1_000:
        return str(value)

    magnitude = 0
    while abs(num) >= 1000:
        magnitude += 1
        num /= 1000.0

    abbreviation = ["", "K", "M", "B"][magnitude]

    # Round to one decimal place
    num = round(num * 10) / 10

    if num == int(num):
        formatted = str(int(num))
    else:
        formatted = str(num)

    return f"{formatted}{abbreviation}"


@register.filter
def has_attr(obj, attr_name):
    """Return True if obj has attribute attr_name."""
    return hasattr(obj, attr_name)


@register.filter
def get_item(obj, key):
    """Get item using bracket notation. Works for dicts, forms, lists, etc."""
    try:
        return obj[key]
    except KeyError, TypeError, IndexError:
        return ""


@register.filter
def get_attr(obj, attr_name):
    """Return the value of the attribute attr_name."""
    return getattr(obj, attr_name, "")


@register.filter
def has_any_perm(perms_for_app, model_name: str) -> bool:
    """Return True if the user has view, change, or delete permission for the given model name within an app, e.g. ``perms.search|has_any_perm:"docketentry"``. Lets templates check the view/change/delete permission for diferents models."""
    return any(
        perms_for_app[f"{action}_{model_name}"]
        for action in ("view", "change", "delete")
    )


@register.simple_tag
def get_request_value(request_get, field_name):
    """Simple tag to get value from request.GET given a field name."""
    return request_get.get(field_name, "")


@register.simple_tag
def render_field_with_id(field, field_id):
    """Render a form field with a custom ID attribute.

    Django marks a field with errors ``aria-invalid`` on its own, but its
    default ``aria-describedby`` points at ``<auto_id>_error``, so it is
    overridden here to match the ``<field_id>-error`` element that
    c-form.input renders.
    """
    attrs = {"id": field_id}
    if field.errors:
        attrs["aria-describedby"] = f"{field_id}-error"
    return field.as_widget(attrs=attrs)


@register.simple_tag
def corpus_search_scopes():
    """Return corpus search tab scopes for server-rendered templates."""
    return CORPUS_SEARCH_SCOPES


@register.filter
def http_url(url: str) -> str:
    """Return the URL only if it uses the http/https scheme, else "".

    Guards against rendering an unvalidated string as a
    ``javascript:`` URI in an ``href`` attribute.

    Args:
        url: The URL to check.

    Returns:
        The URL if safe, otherwise an empty string.
    """
    if url and url.startswith(("http://", "https://")):
        return url
    return ""


class ColumnSort(TypedDict):
    """Sort state of a table column, as returned by ``column_sort``."""

    direction: Literal["ascending", "descending", ""]
    order_by: str


@register.simple_tag(takes_context=True)
def column_sort(
    context: Context, sortable_by: str | None
) -> ColumnSort | None:
    """Return the sort state of a table column.

    Orderings are a sort key, with a leading ``-`` for descending. The
    table's ordering is the request's ``order_by`` parameter.

    Args:
        context: The template context that is passed in.
        sortable_by: The column's ``sortable_by`` value: the ordering it
            applies when the table isn't sorted by it. Empty for a column that can't be sorted.

    Returns:
        None for a column that can't be sorted. Otherwise ``direction``, the
        column's ``aria-sort`` value, empty unless the table is sorted by it,
        and ``order_by``, the ordering its sort link applies.

    Raises:
        TemplateSyntaxError: A column can be sorted and the context has no
            ``request``.
    """
    if not sortable_by:
        return None
    if not (request := context.get("request")):
        raise template.TemplateSyntaxError(
            "column_sort needs the request in the template context to sort "
            "a column."
        )
    ordering = request.GET.get("order_by", "")
    key = sortable_by.removeprefix("-")
    if ordering.removeprefix("-") != key:
        return {"direction": "", "order_by": sortable_by}
    if ordering.startswith("-"):
        return {"direction": "descending", "order_by": key}
    return {"direction": "ascending", "order_by": f"-{key}"}
