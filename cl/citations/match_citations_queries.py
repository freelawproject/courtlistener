#!/usr/bin/env python
"""Elasticsearch queries for matching citations to opinions."""

from elasticsearch.dsl import Q
from eyecite import get_citations
from eyecite.models import FullCaseCitation
from eyecite.tokenizers import HyperscanTokenizer
lazy from django_elasticsearch_dsl.search import Search
lazy from elasticsearch.dsl.query import Query
lazy from elasticsearch.dsl.response import Hit

from cl.citations.utils import (
    QUERY_LENGTH,
    get_years_from_reporter,
    make_name_param,
)
from cl.search.documents import OpinionDocument
lazy from cl.citations.types import SupportedCitationType
lazy from cl.lib.types import CleanData
lazy from cl.search.models import Opinion

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")


def fetch_citations(search_query: Search) -> list[Hit]:
    """Fetches citation matches from Elasticsearch based on the provided search query.

    Args:
        search_query: The Elasticsearch DSL Search object.

    Returns:
        A list of ES Hits objects.
    """
    citation_hits = []
    #  Sorts by id, then ordering_key with missing values sorted last
    search_query = search_query.sort(
        {"ordering_key": {"order": "asc", "missing": "_last"}}, "id"
    )
    # Only retrieve fields required for the lookup.
    search_query = search_query.source(
        includes=["id", "caseName", "absolute_url", "dateFiled", "cluster_id"]
    )
    # Citation resolution aims for a single match to show the tip. Setting up a size of 2 is
    # enough to determine if there is more than one match after cluster collapse
    search_query = search_query.extra(size=2, collapse={"field": "cluster_id"})
    response = search_query.execute()
    citation_hits.extend(response.hits)
    return citation_hits


def es_reverse_match(
    results: list[Hit],
    citing_opinion: Opinion,
) -> list[Hit]:
    """Elasticsearch method that uses the case name of the found document to verify that it is a match on the original.

    Args:
        results: The Response object containing search results.
        citing_opinion: The citing opinion to confirm the reverse match.

    Returns:
        A list of OpinionDocument matched.
    """
    opinion_document = OpinionDocument.search()
    for result in results:
        case_name, length = make_name_param(result["caseName"])
        # Avoid overly long queries
        start = max(length - QUERY_LENGTH, 0)
        query_tokens = case_name.split()[start:]
        query = " ".join(query_tokens)
        # Construct a proximity query_string
        # ~ performs a proximity search for the preceding phrase
        # See: https://www.elastic.co/guide/en/elasticsearch/reference/current/query-dsl-query-string-query.html#_proximity_searches
        value = f'"{query}"~{len(query_tokens)}'
        # Create a search object with the query

        reverse_query = Q(
            "bool",
            must=Q(
                "query_string",
                fields=["text"],
                query=value,
                quote_field_suffix=".exact",
                default_operator="AND",
                type="phrase",
            ),
            filter=[
                Q("term", id=citing_opinion.pk),
                Q("match", cluster_child="opinion"),
            ],
        )
        search = opinion_document.query(reverse_query)
        new_response = fetch_citations(search)
        if len(new_response) == 1:
            return [result]

    # Reverse match failed, return all the possible results based on case name and citation from es_case_name_query
    # query, if a citation is being annotated it will be linked to citation lookup page
    return results


def es_case_name_query(
    search_query: Query,
    citation: SupportedCitationType,
    citing_opinion: Opinion | None = None,
) -> list[Hit]:
    """Execute an Elasticsearch query to find case names based on a given citation and citing opinion.

    Args:
        search_query: The base query to perform the search.
        citation: The citation object containing metadata about the case.
        citing_opinion: The opinion object where the case name should appear

    Returns:
        A elasticsearch Response object with the search results or a list
        of OpinionDocument objects if matches are found.
    """
    query, length = make_name_param(
        citation.metadata.defendant, citation.metadata.plaintiff
    )
    # Use an Elasticsearch minimum_should_match query, starting with requiring
    # all words to match and decreasing by one word each time until a match is
    # found
    opinion_document = OpinionDocument.search()
    results = []
    for num_words in range(length, 0, -1):
        case_name_query = Q(
            "match",
            caseName={"query": query, "minimum_should_match": f"{num_words}"},
        )
        # Combine the base params query with the case_name_query, using a must
        # clause
        combined_query = search_query & case_name_query
        search = opinion_document.query(combined_query)
        results = fetch_citations(search)
        if len(results) == 1 and not citing_opinion:
            # We found an unique match using citation and case name
            return results
        if len(results) >= 1 and citing_opinion:
            # For 1 result, make sure case name of match actually appears in
            # citing doc. For multiple results, use same technique to
            # potentially narrow down
            return es_reverse_match(results, citing_opinion)
    return results


def es_search_db_for_full_citation(
    full_citation: FullCaseCitation,
) -> tuple[list[Hit], bool]:
    """For a citation object, try to match it to an item in the database using a variety of heuristics.

    Args:
        full_citation: A FullCaseCitation instance.

    Returns:
        A two tuple, the ElasticSearch Result object with the results, or an empty list if
        no hits and a boolean indicating whether the citation was found.
    """
    # do_resolve_citations attaches the citing Opinion to FullCaseCitations
    citing_opinion: Opinion | None = getattr(
        full_citation, "citing_opinion", None
    )
    # TODO: This is here to preserve an odd (and probably incorrect) behavior from before the type fix pass and should be removed eventually
    if citing_opinion is None:
        setattr(full_citation, "citing_opinion", None)
    search_query = OpinionDocument.search()
    filters = [
        # Q(
        #     "term", **{"status.raw": "Published"}
        # ),  # Non-precedential documents aren't cited
        Q("match", cluster_child="opinion"),
    ]

    must_not = []
    if citing_opinion is not None:
        # Eliminate self-cites.
        must_not.append(Q("match", id=citing_opinion.pk))

    # Set up filter parameters
    if full_citation.year:
        start_year = end_year = full_citation.year
    else:
        start_year, end_year = get_years_from_reporter(full_citation)
        if citing_opinion is not None and citing_opinion.cluster.date_filed:
            end_year = min(
                end_year,
                citing_opinion.cluster.date_filed.year,
            )

    filters.append(
        Q(
            "range",
            dateFiled={
                "gte": f"{start_year}-01-01T00:00:00Z",
                "lte": f"{end_year}-12-31T23:59:59Z",
            },
        )
    )
    if full_citation.metadata.court:
        filters.append(
            Q("term", **{"court_id.raw": full_citation.metadata.court})
        )

    # Take 1: Use a phrase query to search the citation field.
    filters.append(
        Q(
            "match_phrase",
            **{"citation.exact": full_citation.corrected_citation()},
        )
    )
    query = Q("bool", must_not=must_not, filter=filters)
    citations_query = search_query.query(query)
    results = fetch_citations(citations_query)

    citation_found = True if len(results) > 0 else False
    if len(results) == 1:
        return results, citation_found
    if len(results) > 1:
        if full_citation.metadata.defendant:
            # We get to this part when we are resolving full case citations to annotate them
            # e.g. "People v. Williams, 307 Ill. Dec. 312" and being cited in an opinion
            results = es_case_name_query(
                query,
                full_citation,
                citing_opinion,
            )

    # Return all possible results
    return results, citation_found


def es_get_query_citation(
    cd: CleanData,
) -> tuple[Hit | None, list[FullCaseCitation]]:
    """Extract citations from the query.

    If it's a single citation, search for it into ES, and if found, return it.

    Args:
        cd: A CleanData instance.

    Returns:
        A two tuple the ES Hit object or None and the list of
        missing citations from the query.
    """
    missing_citations: list[FullCaseCitation] = []
    if not cd.get("q"):
        return None, missing_citations
    citations = get_citations(cd["q"], tokenizer=HYPERSCAN_TOKENIZER)
    citations = [c for c in citations if isinstance(c, FullCaseCitation)]

    matches = None
    for citation in citations:
        matches, citation_found = es_search_db_for_full_citation(citation)
        if not citation_found:
            missing_citations.append(citation)

    if len(citations) == 1 and matches and len(matches) == 1:
        # If only one match, show the tip
        return matches[0], missing_citations
    # No exact match, don't show the tip
    return None, missing_citations
