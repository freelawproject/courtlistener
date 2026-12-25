"""Helpers for running, caching, and summarizing searches."""

import logging
import pickle
import re
from typing import Any, TypedDict, cast
from urllib.parse import parse_qs, urlencode
lazy from collections.abc import Callable

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, Page, PageNotAnInteger, Paginator
from elasticsearch.dsl import A
from eyecite.tokenizers import HyperscanTokenizer
from waffle import flag_is_active
lazy from django.contrib.auth.models import User
lazy from django.db.models import QuerySet
lazy from django.http import HttpRequest
lazy from django.http.request import QueryDict
lazy from django_elasticsearch_dsl.search import Search
lazy from elasticsearch.dsl.response import Response
lazy from elasticsearch.dsl.response.hit import Hit
lazy from eyecite.models import FullCaseCitation

from cl.citations.match_citations_queries import es_get_query_citation
from cl.citations.utils import get_citation_depth_between_clusters
from cl.lib.bot_detector import is_bot
from cl.lib.crypto import sha256
from cl.lib.elasticsearch_utils import (
    build_es_base_query,
    build_es_main_query,
    compute_lowest_possible_estimate,
    convert_str_date_fields_to_date_objects,
    fetch_es_results,
    get_query_embedding,
    has_semantic_params,
    limit_inner_hits,
    merge_courts_from_db,
    merge_semantic_relevant_chunks,
    merge_unavailable_fields_on_parent_document,
    set_results_highlights,
    simplify_estimated_count,
)
from cl.lib.paginators import ESPaginator
from cl.lib.utils import (
    sanitize_unbalanced_parenthesis,
    sanitize_unbalanced_quotes,
)
from cl.search.constants import CIRCUIT_COURT_IDS, RELATED_PATTERN
from cl.search.documents import (
    AudioDocument,
    DocketDocument,
    ESRECAPDocument,
    OpinionClusterDocument,
    OpinionDocument,
    ParentheticalGroupDocument,
    PersonDocument,
)
from cl.search.es_docket_sources import ALL_ES_SOURCES
from cl.search.exception import (
    BadProximityQuery,
    DisallowedWildcardPattern,
    InputTooLongError,
    InvalidRelativeDateSyntax,
    UnbalancedParenthesesQuery,
    UnbalancedQuotesQuery,
)
from cl.search.forms import SearchForm, _clean_form
from cl.search.models import (
    SEARCH_TYPES,
    Court,
    OpinionCluster,
    SearchQuery,
)
from cl.stats.constants import StatMethod, StatMetric, StatQueryType
from cl.stats.utils import tally_stat
from cl.users.models import UserProfile
from cl.users.utils import is_search_history_on_cached
lazy from cl.lib.types import CleanData
lazy from cl.search.types import ESDocumentType

HYPERSCAN_TOKENIZER: HyperscanTokenizer = HyperscanTokenizer(
    cache_dir=".hyperscan"
)

logger: logging.Logger = logging.getLogger(__name__)


def check_pagination_depth(
    page_number: int,
    max_depth: int = settings.MAX_SEARCH_PAGINATION_DEPTH,
) -> None:
    """Check if the pagination is too deep (indicating a crawler).

    Args:
        page_number: The requested page number.
        max_depth: Maximum allowed pagination depth.

    Raises:
        PermissionDenied: If page_number exceeds max_depth.
    """
    if page_number > max_depth:
        logger.warning(
            "Query depth of %s denied access (probably a crawler)",
            page_number,
        )
        raise PermissionDenied


def make_get_string(
    request: HttpRequest,
    nuke_fields: list[str] | None = None,
) -> str:
    """Makes a get string from the request object.

    If necessary, it removes the pagination parameters.
    """
    if nuke_fields is None:
        nuke_fields = ["page", "show_alert_modal"]
    get_dict = parse_qs(request.META["QUERY_STRING"])
    for key in nuke_fields:
        try:
            del get_dict[key]
        except KeyError:
            pass
    get_string = urlencode(get_dict, True)
    if len(get_string) > 0:
        get_string += "&"
    return get_string


class CircuitCourts(TypedDict):
    """A circuit's name and its courts, as the court picker lists them."""

    name: str
    courts: list[Court]


def group_courts_by_circuit(courts: list[Court]) -> list[CircuitCourts]:
    """Group federal district or bankruptcy courts by circuit for the court picker.

    Args:
        courts: The courts to group.

    Returns:
        The circuits that have at least one of the courts, each with its courts
        in the order given. Courts that no circuit claims come last, under
        "Other Courts", so a newly added court can still be selected.
    """
    groups: list[CircuitCourts] = [
        {"name": name, "courts": [c for c in courts if c.pk in court_ids]}
        for name, court_ids in CIRCUIT_COURT_IDS.items()
    ]
    mapped_ids = frozenset().union(*CIRCUIT_COURT_IDS.values())
    groups.append(
        {
            "name": "Other Courts",
            "courts": [c for c in courts if c.pk not in mapped_ids],
        }
    )
    return [group for group in groups if group["courts"]]


def merge_form_with_courts(
    courts: QuerySet[Court],
    search_form: SearchForm,
) -> tuple[dict[str, list], str, str]:
    """Merges the courts dict with the values from the search form.

    Final value is like (note that order is significant):
    courts = {
        'federal': [
            {'name': 'Eighth Circuit',
             'id': 'ca8',
             'checked': True,
             'jurisdiction': 'F',
             'has_oral_argument_scraper': True,
            },
            ...
        ],
        'district': [
            {'name': 'Third Circuit',
             'courts': [
                {'name': 'D. Delaware',
                 'id': 'ded',
                 'checked': False,
                 'jurisdiction': 'FD',
                 'has_oral_argument_scraper': False,
                },
                ...
             ],
            },
            ...
        ],
        'district_historical': [{}, {}, {}],
        'state': [
            [{}, {}, {}][][]
        ],
        ...
    }

    State courts are a special exception. For layout purposes, they get
    bundled by supreme court and then by hand. Yes, this means new state courts
    requires manual adjustment here.

    District and bankruptcy courts are grouped by circuit, except for the
    terminated ones, which get a list of their own.
    """
    # Are any of the checkboxes checked?

    court_field_values = {
        field.html_name.removeprefix("court_"): field.value()
        for field in search_form
        if field.html_name.startswith("court_")
    }
    checked_statuses = list(court_field_values.values())
    no_facets_selected = not any(checked_statuses)
    all_facets_selected = all(checked_statuses)
    court_count = str(sum(status is True for status in checked_statuses))
    court_count_human = court_count
    if all_facets_selected:
        court_count_human = "All"

    for court in courts:
        if no_facets_selected:
            setattr(court, "checked", True)
        elif court.pk in court_field_values:
            setattr(court, "checked", court_field_values[court.pk])

    # Build the dict with jurisdiction keys and arrange courts into tabs
    court_tabs: dict[str, list] = {
        "federal": [],
        "state": [],
        "special": [],
        "military": [],
        "tribal": [],
    }
    district_courts = []
    bap_bundle = []
    b_bundle = []
    states = []
    territories = []
    for court in courts:
        if court.jurisdiction == Court.FEDERAL_APPELLATE:
            court_tabs["federal"].append(court)
        elif court.jurisdiction == Court.FEDERAL_DISTRICT:
            district_courts.append(court)
        elif court.jurisdiction in Court.BANKRUPTCY_JURISDICTIONS:
            # Bankruptcy gets bundled into BAPs and regular courts.
            if court.jurisdiction == Court.FEDERAL_BANKRUPTCY_PANEL:
                bap_bundle.append(court)
            else:
                b_bundle.append(court)
        elif court.jurisdiction in Court.STATE_JURISDICTIONS:
            states.append(court)
        elif court.jurisdiction in Court.TERRITORY_JURISDICTIONS:
            territories.append(court)
        elif court.jurisdiction in [
            Court.FEDERAL_SPECIAL,
            Court.COMMITTEE,
            Court.INTERNATIONAL,
        ]:
            court_tabs["special"].append(court)
        elif court.jurisdiction in Court.MILITARY_JURISDICTIONS:
            court_tabs["military"].append(court)
        elif court.jurisdiction in Court.TRIBAL_JURISDICTIONS:
            court_tabs["tribal"].append(court)

    # Put the bankruptcy bundles in the courts dict
    if bap_bundle:
        court_tabs["bankruptcy_panel"] = [bap_bundle]
    for tab, tab_courts in (
        ("district", district_courts),
        ("bankruptcy", b_bundle),
    ):
        court_tabs[tab] = group_courts_by_circuit(
            [c for c in tab_courts if not c.is_terminated]
        )
        court_tabs[f"{tab}_historical"] = [
            c for c in tab_courts if c.is_terminated
        ]
    court_tabs["state"] = [states, territories]

    return court_tabs, court_count_human, court_count


async def add_depth_counts(
    search_data: dict[str, Any],
    search_results: Page | list,
) -> OpinionCluster | None:
    """If the search data contains a single "cites" term (e.g., "cites:(123)"), calculate and append the citation depth information between each ES result and the cited OpinionCluster. We only do this for *single* "cites" terms to avoid the complexity of trying to render multiple depth relationships for all the possible result-citation combinations.

    Args:
        search_data: The cleaned search form data
        search_results: The paginated ES results

    Returns:
        The OpinionCluster if the lookup was successful
    """
    cites_query_matches = re.findall(r"cites:\((\d+)\)", search_data["q"])
    if (
        len(cites_query_matches) == 1
        and search_data["type"] == SEARCH_TYPES.OPINION
    ):
        try:
            cited_cluster = await OpinionCluster.objects.aget(
                sub_opinions__pk=cites_query_matches[0]
            )
        except OpinionCluster.DoesNotExist:
            return None
        else:
            # On ES errors the results are an (empty) list, not a Page.
            results = (
                search_results.object_list
                if isinstance(search_results, Page)
                else search_results
            )
            for result in results:
                result[
                    "citation_depth"
                ] = await get_citation_depth_between_clusters(
                    citing_cluster_pk=result["cluster_id"],
                    cited_cluster_pk=cited_cluster.pk,
                )
            return cited_cluster
    else:
        return None


def frontend_search_sources(request: HttpRequest) -> tuple[str, ...]:
    """Return the names of the gated sources whose frontend_search_flag is on for this request, which the search frontend (search page, RSS search feed and the create-alert estimate) may show.

    Each source's flag is the same as its docket pages', since results link
    to them. The search APIs don't use it: they include sources with their
    own flags. Sorted, so it's stable in cache keys.
    """
    return tuple(
        sorted(
            source.name
            for source in ALL_ES_SOURCES
            if source.frontend_search_flag
            and flag_is_active(request, source.frontend_search_flag)
        )
    )


def scotus_search_api_enabled(request: HttpRequest) -> bool:
    """Whether the v4 Search API may include SCOTUS content for this request.

    It has its own flag, scotus_search_api, so the API can launch apart from
    the search frontend. v3 never shows SCOTUS. Temporary: remove once the
    SCOTUS Search API launches.
    """
    return bool(flag_is_active(request, "scotus_search_api"))


def store_search_query(request: HttpRequest, search_results: dict) -> None:
    """Saves an user's search query in a SearchQuery model.

    Args:
        request: the request object
        search_results: the dict returned by `do_es_search` function
    """
    if not flag_is_active(request, "store-search-queries"):
        # Do not store search queries
        return

    if is_bot(request):
        return
    if request.user.is_authenticated:
        save_history = UserProfile.objects.values_list(
            "save_query_history", flat=True
        ).get(user_id=request.user.pk)
        if not save_history:
            return
    is_error = search_results.get("error")
    is_semantic = has_semantic_params(request.GET)
    search_query = SearchQuery(
        user=None if request.user.is_anonymous else request.user,
        get_params=request.GET.urlencode(),
        failed=is_error,
        query_time_ms=None,
        hit_cache=False,
        source=SearchQuery.WEBSITE,
        engine=SearchQuery.ELASTICSEARCH,
        query_mode=SearchQuery.SEMANTIC
        if is_semantic
        else SearchQuery.KEYWORD,
    )
    if is_error:
        # Leave `query_time_ms` as None if there is an error
        search_query.save()
        return

    search_query.query_time_ms = search_results["results_details"][0]
    # do_es_search returns 1 as query time if the micro cache was hit
    search_query.hit_cache = search_query.query_time_ms == 1

    search_query.save()


def store_search_api_query(
    request: HttpRequest, failed: bool, query_time: int | None, engine: int
) -> None:
    """Store the search query from the Search API.

    Args:
        request: The HTTP request object.
        failed: Boolean indicating if the query execution failed.
        query_time: The time taken to execute the query in milliseconds or
            None if not applicable.
        engine: The search engine used to execute the query.
    """
    if is_bot(request):
        return

    is_semantic = has_semantic_params(request.GET)
    query_type = (
        StatQueryType.SEMANTIC if is_semantic else StatQueryType.KEYWORD
    )
    tally_stat(
        StatMetric.SEARCH_RESULTS,
        labels={
            "query_type": query_type,
            "method": StatMethod.API,
        },
    )

    if not flag_is_active(request, "store-search-api-queries"):
        # Do not store search queries in the DB
        return

    if request.user.is_authenticated and not is_search_history_on_cached(
        cast("User", request.user).pk
    ):
        return

    SearchQuery.objects.create(
        user=None if request.user.is_anonymous else request.user,
        get_params=request.GET.urlencode(),
        failed=failed,
        query_time_ms=query_time,
        hit_cache=False,
        source=SearchQuery.API,
        engine=engine,
        query_mode=SearchQuery.SEMANTIC
        if is_semantic
        else SearchQuery.KEYWORD,
    )


class CachedESSearchResults(TypedDict):
    """Elasticsearch search results and counts as stored in the cache."""

    es_results_items: Response | list
    main_query_hits: int | None
    cardinality_count_response: Response | int | None
    child_cardinality_count_response: Response | int | None


def get_micro_cache_key(key_prefix: str = "search_results_cache:") -> str:
    """Just a small wrapper useful for testing."""
    return key_prefix


def retrieve_cached_search_results(
    clean_params: dict, key_prefix: str
) -> tuple[CachedESSearchResults | None, str]:
    """Retrieve cached search results based on the GET parameters.

    Args:
        clean_params: The cleaned search parameters provided by the user.
        key_prefix: The key prefix used to generate the cache key.

    Returns:
        A two-tuple containing either the cached search results and the
        cache key based on a prefix and the get parameters, or None and the cache key
        if no cached results were found.
    """
    sorted_params = dict(sorted(clean_params.items()))
    params_hash = sha256(pickle.dumps(sorted_params))
    cache_key = f"{key_prefix}{params_hash}"
    cached_results = cache.get(cache_key)
    if cached_results:
        return pickle.loads(cached_results), cache_key
    return None, cache_key


def fetch_facets(
    search_query: Search,
    cd: CleanData,
    search_form: SearchForm,
    error: bool,
) -> list:
    """Fetch status facet counts, using the micro-cache when possible.

    Builds a cache key that excludes stat_* params so toggling status
    checkboxes reuses cached facet counts (the counts are the same even if the
    facets are checked or unchecked).

    Args:
        search_query: The base Elasticsearch search query.
        cd: Cleaned search parameters.
        search_form: The search form to attach counts to.
        error: Whether the search query had validation errors.

    Returns:
        A list of BoundField objects with count attributes set.
    """
    facet_cd = cd if not error else {"type": cd["type"]}
    facet_cache_params = {
        k: v for k, v in facet_cd.items() if not str(k).startswith("stat_")
    }
    facet_key_prefix = get_micro_cache_key("facet_counts_cache:")
    cached_facets, facet_cache_key = retrieve_cached_search_results(
        facet_cache_params, facet_key_prefix
    )
    facet_values: dict[str, int] = {}
    if cached_facets and settings.ELASTICSEARCH_MICRO_CACHE_ENABLED:
        facet_values = cached_facets  # type: ignore[assignment]
    else:
        facet_cd["just_facets_query"] = True
        es_queries = build_es_base_query(search_query, facet_cd)
        facet_query = es_queries.search_query
        facet_query.aggs.bucket("status", A("terms", field="status.raw"))
        facet_query = facet_query.extra(size=0)
        response = facet_query.execute()
        try:
            buckets = response.aggregations.status.buckets
            facet_values = {
                group["key"]: group["doc_count"] for group in buckets
            }
        except KeyError, AttributeError:
            facet_values = {}
        if settings.ELASTICSEARCH_MICRO_CACHE_ENABLED:
            cache.set(
                facet_cache_key,
                pickle.dumps(facet_values),
                settings.SEARCH_RESULTS_MICRO_CACHE,
            )

    facet_fields = []
    for field in search_form:
        if not field.html_name.startswith("stat_"):
            continue
        try:
            count = facet_values[field.html_name.replace("stat_", "")]
        except KeyError:
            count = 0
        setattr(field, "count", count)
        facet_fields.append(field)
    return facet_fields


def get_results_from_paginator(
    paginator: Paginator, page_num: int = 1
) -> Page:
    """Get results Page from Paginator.

    Args:
        paginator: The paginator to get results from
        page_num: Page number to request

    Returns:
        Page object
    """
    try:
        results = paginator.page(page_num)
    except PageNotAnInteger:
        results = paginator.page(1)
    except EmptyPage:
        results = paginator.page(paginator.num_pages)

    return results


def enrich_search_results(
    results: Page, search_type: str, get_params: CleanData
) -> None:
    """Enrich dataset before returning to user.

    Args:
        results: A ESPaginator page object
        search_type: The search type
        get_params: A dictionary of parameters sent in request
    """
    convert_str_date_fields_to_date_objects(results, search_type)
    merge_courts_from_db(results, search_type)
    limit_inner_hits(get_params, results, search_type)
    set_results_highlights(results, search_type)
    merge_unavailable_fields_on_parent_document(results, search_type)


def fetch_and_paginate_results(
    clean_params: dict,
    search_query: Search,
    child_docs_count_query: Search | None,
    rows_per_page: int = settings.SEARCH_PAGE_SIZE,
    cache_key: str | None = None,
) -> tuple[Page | list, int, bool, int | None, int | None]:
    """Fetch and paginate elasticsearch results.

    Args:
        clean_params: The user’s cleaned search parameters.
        search_query: Elasticsearch DSL Search object
        child_docs_count_query: The ES DSL Query to perform the count for
            child documents if required, otherwise None.
        rows_per_page: Number of records wanted per page
        cache_key: The cache key to use.

    Returns:
        A five-tuple: the paginated results, the ES query time, whether
        there was an error, the total number of hits for the main document, and
        the total number of hits for the child document.
    """
    search_type = clean_params["type"]
    page = int(clean_params["page"])

    # Check cache for displaying insights on the Home Page.
    if cache_key is not None:
        cache_data = cache.get(cache_key)
        if cache_data is not None:
            cached_data = pickle.loads(cache_data)
            # TODO: hits and main_total are deprecated.
            #  Remove after the current micro-cache has expired.
            use_es_items = "es_results_items" in cached_data
            hits = (
                cached_data["es_results_items"]
                if use_es_items
                else cached_data["hits"]
            )
            total = (
                cached_data["cardinality_count_response"]
                if use_es_items
                else cached_data["main_total"]
            )
            # Create ESPaginator that contains the total results count.
            paginator = ESPaginator(
                total,
                hits,
                rows_per_page,
            )

            results = get_results_from_paginator(paginator, page)
            enrich_search_results(results, search_type, clean_params)
            return results, 0, False, None, None

    # Check micro-cache for all other search requests.
    key_prefix = get_micro_cache_key("search_results_cache:")
    results_dict, micro_cache_key = retrieve_cached_search_results(
        clean_params, key_prefix
    )
    if results_dict:
        # TODO: hits, main_total and child_total are deprecated.
        #  Remove after the current micro-cache has expired.
        use_es_items = "es_results_items" in results_dict
        hits = (
            results_dict["es_results_items"]
            if use_es_items
            else results_dict["hits"]  # type: ignore[typeddict-item]
        )
        # The search view only caches the integer estimate under these keys;
        # the Response variant is written by the API micro-cache.
        main_total = (
            cast("int | None", results_dict["cardinality_count_response"])
            if use_es_items
            else results_dict["main_total"]  # type: ignore[typeddict-item]
        )
        child_total = (
            cast(
                "int | None", results_dict["child_cardinality_count_response"]
            )
            if use_es_items
            else results_dict["child_total"]  # type: ignore[typeddict-item]
        )

        # Create paginator from ES hits
        paginator = ESPaginator(main_total, hits, rows_per_page)
        # Get appropriate page
        results = get_results_from_paginator(paginator, page)
        # Enrich results
        enrich_search_results(results, search_type, clean_params)

        return results, 1, False, main_total, child_total

    # Check pagination depth
    query_string = clean_params.get("q", "")
    is_related_query = bool(RELATED_PATTERN.search(query_string))
    max_pagination_depth = (
        settings.MAX_RELATED_SEARCH_PAGINATION_DEPTH
        if is_related_query
        else settings.MAX_SEARCH_PAGINATION_DEPTH
    )
    check_pagination_depth(page, max_pagination_depth)

    # Fetch results from ES
    hits, query_time, error, main_total, child_total = fetch_es_results(
        clean_params, search_query, child_docs_count_query, page, rows_per_page
    )
    if error:
        return [], query_time, error, main_total, child_total

    # Create paginator from ES hits
    paginator = ESPaginator(main_total, hits, rows_per_page)

    # Get appropriate page
    results = get_results_from_paginator(paginator, page)

    # Enrich results
    enrich_search_results(results, search_type, clean_params)

    results_dict = {
        "es_results_items": hits,
        "main_query_hits": None,
        "cardinality_count_response": main_total,
        "child_cardinality_count_response": child_total,
    }
    if cache_key is not None:
        # Cache only ES hits for displaying insights on the Home Page.
        serialized_data = pickle.dumps(results_dict)
        cache.set(cache_key, serialized_data, settings.QUERY_RESULTS_CACHE)
    elif settings.ELASTICSEARCH_MICRO_CACHE_ENABLED:
        # Cache ES hits and counts for all other search requests.
        serialized_data = pickle.dumps(results_dict)
        cache.set(
            micro_cache_key,
            serialized_data,
            settings.SEARCH_RESULTS_MICRO_CACHE,
        )

    return results, query_time, error, main_total, child_total


def remove_missing_citations(
    missing_citations: list[FullCaseCitation], cd: CleanData
) -> tuple[list[str], str]:
    """Removes missing citations from the query and returns the missing citations as strings and the modified query.

    Args:
        missing_citations: A list of FullCaseCitation objects representing
            the citations that are missing from the query.
        cd: A CleanData object containing the query string.

    Returns:
        A two-tuple containing a list of missing citation strings and the
        suggested query string with missing citations removed.
    """
    missing_citations_str = [
        citation.corrected_citation() for citation in missing_citations
    ]
    query_string = cd["q"]
    for citation in missing_citations_str:
        query_string = query_string.replace(citation, "")
    suggested_query = (
        " ".join(query_string.split()) if missing_citations_str else ""
    )
    return missing_citations_str, suggested_query


class ESSearchResult(TypedDict):
    """The results of a search and the context for rendering them."""

    results: Page | list
    results_details: list[int | None]
    search_form: Any
    search_summary_str: str
    search_summary_dict: dict
    error: bool
    courts: dict[str, list]
    court_count_human: str
    court_count: str
    query_citation: Hit | None
    cited_cluster: Any
    related_cluster: Any
    facet_fields: list
    error_message: str
    suggested_query: str
    estimated_count_threshold: int
    missing_citations: list[str]


def do_es_search(
    get_params: QueryDict,
    rows: int = settings.SEARCH_PAGE_SIZE,
    facet: bool = True,
    cache_key: str | None = None,
    is_csv_export: bool = False,
    courts: QuerySet[Court] | None = None,
    is_semantic_frontend_active: bool = False,
    include_sources: tuple[str, ...] = (),
) -> ESSearchResult:
    """Run Elasticsearch searching and filtering and prepare data to display.

    Args:
        get_params: The request.GET params sent by user.
        rows: The number of Elasticsearch results to request
        facet: Whether to complete faceting in the query
        cache_key: A cache key with which to save the results. Note that it
            does not do anything clever with the actual query, so if you use this, your
            cache key should *already* have factored in the query. If None, no caching
            is set or used. Results are saved for six hours.
        is_csv_export: Indicates if the data being processed is intended for
            an export process.
        courts: QuerySet of courts used in the jurisdiction picker.
        is_semantic_frontend_active: Whether the semantic search frontend is enabled for this request.
        include_sources: Names of the gated sources RECAP results may
            include. Empty by default; the search page sets it with
            frontend_search_sources.

    Returns:
        A big dict of variables for use in the search results, homepage, or
        other location.
    """
    if courts is None:
        courts = cast("QuerySet[Court]", Court.objects.filter(in_use=True))
    paged_results: Page | list = []
    query_time: int | None = 0
    total_query_results: int | None = 0
    top_hits_limit: int | None = 5
    document_type: type[ESDocumentType] | None
    error_message = ""
    suggested_query = ""
    total_child_results: int | None = 0
    related_cluster = None
    cited_cluster = None
    query_citation = None
    facet_fields = []
    missing_citations_str: list[str] = []
    error = True

    search_form = SearchForm(
        get_params,
        courts=courts,
        is_semantic_frontend_active=is_semantic_frontend_active,
    )
    match get_params.get("type", SEARCH_TYPES.OPINION):
        case SEARCH_TYPES.PARENTHETICAL:
            document_type = ParentheticalGroupDocument
        case SEARCH_TYPES.ORAL_ARGUMENT:
            document_type = AudioDocument
        case SEARCH_TYPES.PEOPLE:
            document_type = PersonDocument
        case SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS:
            document_type = DocketDocument
            # Set a different number of results per page for RECAP SEARCH
            rows = (
                settings.RECAP_SEARCH_PAGE_SIZE if not is_csv_export else rows
            )
        case SEARCH_TYPES.OPINION:
            document_type = OpinionClusterDocument
        case _:
            document_type = None

    if search_form.is_valid() and document_type:
        # Copy cleaned_data to preserve the original data when displaying the form
        cd = search_form.cleaned_data.copy()
        cd["include_sources"] = include_sources
        # Create necessary filters to execute ES query
        search_query = document_type.search()
        try:
            if cd["type"] in [
                SEARCH_TYPES.OPINION,
                SEARCH_TYPES.RECAP,
                SEARCH_TYPES.DOCKETS,
            ]:
                query_citation, missing_citations = es_get_query_citation(cd)
                if cd["type"] == SEARCH_TYPES.OPINION:
                    missing_citations_str, suggested_query = (
                        remove_missing_citations(missing_citations, cd)
                    )
                    cd["q"] = suggested_query if suggested_query else cd["q"]

            # For semantic searches, generate the embedding once so both
            # the main query and the facets query reuse it instead of
            # making duplicate calls to the inception microservice.
            if has_semantic_params(cd) and not cd.get("embedding"):
                cd["embedding"] = get_query_embedding(cd["q"])

            (
                s,
                child_docs_count_query,
                top_hits_limit,
            ) = build_es_main_query(search_query, cd)

            # Set the default page value if the page parameter is missing or
            # invalid. Set it to 1 to generate the same hash for page 1,
            # regardless of whether the page parameter is included.
            try:
                page = int(get_params.get("page", 1))
            except ValueError:
                page = 1
            cleaned_params = search_form.cleaned_data.copy()
            cleaned_params["page"] = page
            # Part of the micro-cache key, so results cached for one set of
            # sources are never served to another.
            cleaned_params["include_sources"] = include_sources
            # Use a smaller page size for semantic results so the longer
            # chunk previews are less overwhelming to scan.
            if has_semantic_params(cd):
                rows = settings.SEMANTIC_SEARCH_PAGE_SIZE
            (
                paged_results,
                query_time,
                error,
                total_query_results,
                total_child_results,
            ) = fetch_and_paginate_results(
                cleaned_params,
                s,
                child_docs_count_query,
                rows_per_page=rows,
                cache_key=cache_key,
            )
            if has_semantic_params(cd):
                merge_semantic_relevant_chunks(paged_results)
            cited_cluster = async_to_sync(add_depth_counts)(
                # Also returns cited cluster if found
                search_data=cd,
                search_results=paged_results,
            )
            related_prefix = RELATED_PATTERN.search(cd["q"])
            if related_prefix:
                related_pks = related_prefix.group("pks").split(",")
                related_cluster = OpinionCluster.objects.filter(
                    sub_opinions__pk__in=related_pks
                ).distinct("pk")
        except UnbalancedParenthesesQuery as e:
            error = True
            error_message = "unbalanced_parentheses"
            if e.error_type == UnbalancedParenthesesQuery.QUERY_STRING:
                suggested_query = sanitize_unbalanced_parenthesis(
                    cd.get("q", "")
                )
        except UnbalancedQuotesQuery as e:
            error = True
            error_message = "unbalanced_quotes"
            if e.error_type == UnbalancedParenthesesQuery.QUERY_STRING:
                suggested_query = sanitize_unbalanced_quotes(cd.get("q", ""))
        except BadProximityQuery as e:
            error = True
            error_message = "bad_proximity_token"
            suggested_query = "proximity_filter"
            if e.error_type == UnbalancedParenthesesQuery.QUERY_STRING:
                suggested_query = "proximity_query"
        except DisallowedWildcardPattern:
            error = True
            error_message = "disallowed_wildcard_pattern"
        except InvalidRelativeDateSyntax:
            error = True
            error_message = "invalid_relative_date_syntax"
        except InputTooLongError:
            error = True
            error_message = "input_too_long_error"
        finally:
            # Make sure to always call the _clean_form method
            search_form = _clean_form(
                get_params, search_form.cleaned_data, courts
            )
            if cd["type"] == SEARCH_TYPES.OPINION and facet:
                facet_fields = fetch_facets(
                    search_query, cd, search_form, error
                )

    courts_dict, court_count_human, court_count = merge_form_with_courts(
        courts, search_form
    )
    search_summary_str = search_form.as_text(court_count_human)
    search_summary_dict = search_form.as_display_dict(court_count_human)
    results_details = [
        query_time,
        total_query_results,
        top_hits_limit,
        total_child_results,
    ]

    return {
        "results": paged_results,
        "results_details": results_details,
        "search_form": search_form,
        "search_summary_str": search_summary_str,
        "search_summary_dict": search_summary_dict,
        "error": error,
        "courts": courts_dict,
        "court_count_human": court_count_human,
        "court_count": court_count,
        "query_citation": query_citation,
        "cited_cluster": cited_cluster,
        "related_cluster": related_cluster,
        "facet_fields": facet_fields,
        "error_message": error_message,
        "suggested_query": suggested_query,
        "estimated_count_threshold": simplify_estimated_count(
            compute_lowest_possible_estimate(
                settings.ELASTICSEARCH_CARDINALITY_PRECISION
            )
        ),
        "missing_citations": missing_citations_str,
    }


def get_headers_and_transformations_for_search_export(
    type: str,
) -> tuple[list[str], dict[str, Callable[..., Any]] | None]:
    """Retrieves CSV headers and data transformation functions for a given search type.

    This function determines the appropriate CSV headers and data transformation
    functions based on the specified Elasticsearch search type. It combines
    headers and transformations from relevant document classes to generate a
    comprehensive set for CSV export.

    Args:
        type: The type of Elasticsearch search to be performed. Valid values
            are defined in the `SEARCH_TYPES` enum.

    Returns:
        A tuple containing:
        - A list of strings representing the CSV headers.
        - A dictionary where keys are field names and values are callable functions
          that define the data transformations.
    """
    match type:
        case SEARCH_TYPES.PEOPLE:
            keys = PersonDocument.get_csv_headers()
            transformations = PersonDocument.get_csv_transformations()
        case SEARCH_TYPES.ORAL_ARGUMENT:
            keys = AudioDocument.get_csv_headers()
            transformations = AudioDocument.get_csv_transformations()
        case SEARCH_TYPES.PARENTHETICAL:
            keys = ParentheticalGroupDocument.get_csv_headers()
            transformations = (
                ParentheticalGroupDocument.get_csv_transformations()
            )
        case SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS:
            keys = (
                DocketDocument.get_csv_headers()
                + ESRECAPDocument.get_csv_headers()
            )
            transformations = (
                DocketDocument.get_csv_transformations()
                | ESRECAPDocument.get_csv_transformations()
            )
        case SEARCH_TYPES.OPINION:
            keys = (
                OpinionClusterDocument.get_csv_headers()
                + OpinionDocument.get_csv_headers()
            )
            transformations = (
                OpinionClusterDocument.get_csv_transformations()
                | OpinionDocument.get_csv_transformations()
            )
        case _:
            return [], None

    return keys, transformations


def fetch_es_results_for_csv(
    queryset: QueryDict, search_type: str
) -> tuple[list[dict[str, Any]], bool]:
    """Retrieves matching results from Elasticsearch and returns them as a list.

    This method will flatten nested results (like those returned by opinion and
    recap searches) and limit the number of results in the list to
    `settings.MAX_SEARCH_RESULTS_EXPORTED`.

    Args:
        queryset: The query parameters sent by the user.
        search_type: The type of Elasticsearch search to be performed.

    Returns:
        A tuple containing a list of dictionaries, where each dictionary
        represents a single search result and a boolean value indicating
        whether a search error occurred.
    """
    csv_rows: list[dict[str, Any]] = []

    search = do_es_search(
        queryset, rows=settings.MAX_SEARCH_RESULTS_EXPORTED, is_csv_export=True
    )
    if search["error"]:
        return csv_rows, True

    results = search["results"]
    if isinstance(results, list):
        return (
            [],
            True,
        )  # results is only ever a list if error is True so this is unreachable in practice, but the type checker doesn't know that
    max_results = settings.MAX_SEARCH_RESULTS_EXPORTED
    match search_type:
        case SEARCH_TYPES.OPINION | SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS:
            for result in results.object_list:
                parent_dict = result.to_dict(skip_empty=False)
                child_docs = parent_dict.get("child_docs")
                if child_docs:
                    for doc in child_docs:
                        csv_rows.append(doc["_source"].to_dict() | parent_dict)
                        if len(csv_rows) >= max_results:
                            return csv_rows, False
                else:
                    csv_rows.append(parent_dict)
                    if len(csv_rows) >= max_results:
                        return csv_rows, False
        case _:
            for result in results.object_list:
                csv_rows.append(result.to_dict(skip_empty=False))
                if len(csv_rows) >= max_results:
                    return csv_rows, False

    return csv_rows, False
