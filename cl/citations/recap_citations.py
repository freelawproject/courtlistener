"""Find and store the citations in RECAP documents."""

from typing import TYPE_CHECKING

from django.db import transaction
from eyecite import get_citations
from eyecite.tokenizers import HyperscanTokenizer
lazy from eyecite.models import CitationBase

from cl.citations.match_citations import (
    MULTIPLE_MATCHES_RESOURCE,
    NO_MATCH_RESOURCE,
    do_resolve_citations,
)
from cl.citations.unmatched_citations_utils import handle_unmatched_citations
from cl.citations.utils import make_get_citations_kwargs
from cl.search.documents import ESRECAPDocument
from cl.search.models import OpinionsCitedByRECAPDocument, RECAPDocument
from cl.search.tasks import index_related_cites_fields, percolate_document

if TYPE_CHECKING:
    from cl.citations.types import MatchedResourceType, SupportedCitationType

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")


def store_recap_citations(document: RECAPDocument) -> None:
    """Identify citations from federal filings to opinions.

    Args:
        document: A search.RECAPDocument object.
    """
    chunks = make_get_citations_kwargs(document)
    citations = []
    for chunk in chunks:
        # Extract the citations from the document's text
        cite_chunk: list[CitationBase] = get_citations(
            tokenizer=HYPERSCAN_TOKENIZER,
            **chunk,
        )
        citations.extend(cite_chunk)

    # If no citations are found, abort the resolution process, but perform
    # the RECAPDocument percolation before aborting, since the percolation
    # was previously delayed.
    if not citations:
        percolate_document(ESRECAPDocument, document.pk, document)
        return

    # Resolve all those different citation objects to Opinion objects,
    # using a variety of heuristics.
    citation_resolutions: dict[
        MatchedResourceType, list[SupportedCitationType]
    ] = do_resolve_citations(citations, document)

    # Delete the unmatched citations
    unmatched_citations = citation_resolutions.pop(NO_MATCH_RESOURCE, [])

    # Delete multiple matches citations
    ambiguous_citations = citation_resolutions.pop(
        MULTIPLE_MATCHES_RESOURCE, []
    )

    with transaction.atomic():
        handle_unmatched_citations(
            document,
            unmatched_citations + ambiguous_citations,
            citation_resolutions,
        )

        # delete existing citation entries
        OpinionsCitedByRECAPDocument.objects.filter(
            citing_document=document.pk
        ).delete()

        objects_to_create = [
            OpinionsCitedByRECAPDocument(
                citing_document_id=document.pk,
                cited_opinion_id=opinion_object.pk,
                depth=len(cits),
            )
            for opinion_object, cits in citation_resolutions.items()
        ]

        OpinionsCitedByRECAPDocument.objects.bulk_create(objects_to_create)

    # Update changes in ES.
    index_related_cites_fields.delay(
        OpinionsCitedByRECAPDocument.__name__,
        document.pk,
    )
