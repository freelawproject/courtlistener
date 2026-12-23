"""Shared types for requests, search queries, views, and position data."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Concatenate, NotRequired, TypedDict

from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django_elasticsearch_dsl.search import Search
from elasticsearch.dsl.query import Query

# This module is imported while Django settings load (via cl.celery_init), so
# importing models at runtime raises AppRegistryNotReady.
if TYPE_CHECKING:
    from cl.users.models import User

CleanData = dict[str, Any]
TaskData = dict[str, Any]


class AuthenticatedHttpRequest(HttpRequest):
    """An HTTP request whose user is a ``User``."""

    # Narrowing `user` is the purpose of this class; views that take it are
    # only reachable once authentication has run.
    user: User  # pyrefly:ignore[bad-override-mutable-attribute]


class EmailType(TypedDict, total=False):
    """An email's subject, body, sender, and recipients."""

    subject: str
    body: str
    from_email: str
    to: list[str]


class ESRangeQueryParams(TypedDict):
    """The bounds and relation of an Elasticsearch range query."""

    gte: str | int | float
    lte: str | int | float
    relation: NotRequired[str]


# fmt: off
SearchParam = TypedDict(
    "SearchParam",
    {
        "q": str,
        "fq": list[str],
        "mm": int,

        # Pagination & ordering
        "rows": int,
        "sort": str,

        # Faceting
        "facet": str,
        "facet.field": str,
        "facet.mincount": int,
        "facet.range": str,
        "facet.range.start": str,
        "facet.range.end": str,
        "facet.range.gap": str,

        # Highlighting
        "hl": str,
        "hl.fl": str,
        "fl": str,
        "f.text.hl.snippets": str,
        "f.text.hl.maxAlternateFieldLength": str,
        "f.text.hl.alternateField": str,

        # Grouping
        "group": str,
        "group.ngroups": str,
        "group.limit": int,
        "group.field": str,
        "group.sort": str,

        # Boosting
        "boost": str,
        "qf": str,
        "pf": str,
        "ps": float | str,

        # More Like This
        "mlt": str,
        "mlt.fl": str,
        "mlt.maxqt": int,
        "mlt.mintf": int,
        "mlt.minwl": int,
        "mlt.maxwl": int,
        "mlt.maxdf": int,

        "caller": str,
    },
    total=False,
)
# fmt: on


OptionsType = dict[str, str | Callable]


"""
The following classes provide a homogeneous collection of variables
as a reusable group. The goal of these classes is to work as
containers of the data that's coming from a Position queryset.

- The BasePositionMapping class contains the smallest set of common
fields that we use in the UI and we need in the API response.

- the ApiPositionMapping class inherits the attributes from the base
class and define new API-specific attributes.

when adding a new attribute to one of those classes, we need to make
sure the type of the new field is defaultdict[int, list[str]].

These classes contain an internal variable called __db_to_dataclass_map,
this mapping is used to define which fields should be included in each
container of the dataclass. This variable must be a nested dict where
the the first-level keys should point to fields in the Position model that
needs to be checked before adding data to the class, each of these keys
should have another dictionary as its value. The inner dictionary should
use name of fields or query relationships of the Position Model as keys
and the name of the dataclass attribute as its value. Here are some
examples:

if we have the following if-statement:

    if position.how_selected:
        map.selection_method_dict[person_pk].append(
            position.get_how_selected_display()
            )

We can represent it in the __db_to_dataclass_map variable like this:

    "how_selected": {
        "get_how_selected_display": "selection_method_dict",
    },

where the first-level key is 'how_selected' because the the if-statement was
checking that field before appending the value of the 'get_how_selected_display'
method to the 'selection_method_dict' attribute.

We can even use lookups that span relationships, for example:

    if position.appointer:
        map.appointer_dict[person_pk].append(
            position.appointer.person.name_full_reverse
        )

can be represented as:

    "appointer": {
        "appointer__person__name_full_reverse": "appointer_dict"
    },

"""


@dataclass
class BasePositionMapping:
    """Position fields grouped by position ID, for indexing a person's positions."""

    court_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    court_exact_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    appointer_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    selection_method_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    selection_method_id_dict: defaultdict[int, list[int]] = field(
        default_factory=lambda: defaultdict(list)
    )
    supervisor_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    predecessor_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )

    __db_to_dataclass_map = {
        "court": {
            "court__short_name": "court_dict",
            "court__pk": "court_exact_dict",
        },
        "appointer": {
            "appointer__person__name_full_reverse": "appointer_dict"
        },
        "how_selected": {
            "get_how_selected_display": "selection_method_dict",
            "how_selected": "selection_method_id_dict",
        },
        "supervisor": {"supervisor__name_full_reverse": "supervisor_dict"},
        "predecessor": {"predecessor__name_full_reverse": "predecessor_dict"},
    }

    def get_db_to_dataclass_map(self) -> dict[str, dict[str, str]]:
        """Map each position field to the lookups it provides and the dict each fills."""
        return self.__db_to_dataclass_map


@dataclass
class EsMainQueries:
    """A search with its boost mode and its parent and child queries."""

    search_query: Search
    boost_mode: str
    parent_query: Query | None = None
    child_query: Query | None = None


@dataclass
class EsJoinQueries:
    """The main, parent, and child queries of a parent-child search."""

    main_query: Query | list
    parent_query: Query | None
    child_query: Query | None
    has_text_query: bool


@dataclass
class ApiPositionMapping(BasePositionMapping):
    """Position fields grouped by position ID, with the extra fields used by the API."""

    position_type_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_nominated_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_elected_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_recess_appointment_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_referred_to_judicial_committee_dict: defaultdict[
        int, list[datetime]
    ] = field(default_factory=lambda: defaultdict(list))
    date_judicial_committee_action_dict: defaultdict[int, list[datetime]] = (
        field(default_factory=lambda: defaultdict(list))
    )
    date_hearing_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_confirmation_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_start_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_granularity_start_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_retirement_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_termination_dict: defaultdict[int, list[datetime]] = field(
        default_factory=lambda: defaultdict(list)
    )
    date_granularity_termination_dict: defaultdict[int, list[datetime]] = (
        field(default_factory=lambda: defaultdict(list))
    )

    judicial_committee_action_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    nomination_process_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    termination_reason_dict: defaultdict[int, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )

    __db_to_dataclass_map = {
        "position_type": {
            "get_position_type_display": "position_type_dict",
        },
        "date_nominated": {"date_nominated": "date_nominated_dict"},
        "date_elected": {"date_elected": "date_elected_dict"},
        "date_recess_appointment": {
            "date_recess_appointment": "date_recess_appointment_dict"
        },
        "date_referred_to_judicial_committee": {
            "date_referred_to_judicial_committee": "date_referred_to_judicial_committee_dict"
        },
        "date_judicial_committee_action": {
            "date_judicial_committee_action": "date_judicial_committee_action_dict"
        },
        "date_hearing": {"date_hearing": "date_hearing_dict"},
        "date_confirmation": {"date_confirmation": "date_confirmation_dict"},
        "date_start": {"date_start": "date_start_dict"},
        "date_granularity_start": {
            "date_granularity_start": "date_granularity_start_dict"
        },
        "date_retirement": {"date_retirement": "date_retirement_dict"},
        "date_termination": {"date_termination": "date_termination_dict"},
        "date_granularity_termination": {
            "date_granularity_termination": "date_granularity_termination_dict"
        },
        "judicial_committee_action": {
            "get_judicial_committee_action_display": "judicial_committee_action_dict"
        },
        "nomination_process": {
            "get_nomination_process_display": "nomination_process_dict"
        },
        "termination_reason": {
            "get_termination_reason_display": "termination_reason_dict"
        },
    }

    def get_db_to_dataclass_map(self) -> dict[str, dict[str, str]]:
        """Map each position field to its lookups and dicts, including the API-only fields."""
        parent_map = super().get_db_to_dataclass_map()
        return parent_map | self.__db_to_dataclass_map


# https://www.aazuspan.dev/blog/type-safety-and-non-empty-tuples-in-python/
type NonEmptyTuple[T] = tuple[T, *tuple[T, ...]]

type DjangoViewType[
    **P,
    Request: HttpRequest,
    Response: HttpResponse
    | Coroutine[Any, Any, HttpResponse]
    | HttpResponseBase
    | Coroutine[Any, Any, HttpResponseBase],
] = Callable[Concatenate[Request, P], Response]
type DjangoViewDecorator[
    **P,
    Request: HttpRequest,
    Response: HttpResponse
    | Coroutine[Any, Any, HttpResponse]
    | HttpResponseBase
    | Coroutine[Any, Any, HttpResponseBase],
] = Callable[
    [DjangoViewType[P, Request, Response]],
    DjangoViewType[P, Request, Response],
]


class TabItem(TypedDict):
    """One entry of the list passed to the c-tabs component.

    The component picks its mode from the entries: when they have a `url`,
    each tab is a link to its own page; when none do, each tab is a button
    that shows the c-tabs.panel with the same `key`. A list where only some
    entries have a `url` is not supported.

    Attributes:
        key: Identifies the tab. It's compared with the component's
            `active_tab` and used to build its ids, so it must be unique
            within the list.
        label: Text shown on the tab and in the mobile dropdown.
        icon: Name of an SVG in cl/assets/static-global/svg/ for the
            {% svg %} tag. Only shown in link mode.
        url: Page the tab links to. Only in link mode.
        count: Number shown after the label: in a chip on panel-mode tabs and
            in brackets in the mobile dropdown.
    """

    key: str
    label: str
    icon: NotRequired[str]
    url: NotRequired[str]
    count: NotRequired[int]
