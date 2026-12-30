"""Annotate opinion HTML with links to the opinions it cites."""

import html
import re
from typing import TYPE_CHECKING

from django.urls import reverse
from eyecite import annotate_citations
from eyecite.models import CitationBase, IdCitation, SupraCitation

from cl.citations.match_citations import (
    MULTIPLE_MATCHES_RESOURCE,
    NO_MATCH_RESOURCE,
)
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.lib.string_utils import trunc
lazy from cl.citations.types import MatchedResourceType

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

type Annotation = tuple[tuple[int, int], str, str]


def generate_annotations(
    citation_resolutions: Mapping[MatchedResourceType, Sequence[CitationBase]],
) -> list[Annotation]:
    """Generate the string annotations to insert into the opinion text.

    Args:
        citation_resolutions: A map of lists of citations in the opinion

    Returns:
        The new HTML containing citations
    """
    from cl.opinion_page.views import make_citation_url_dict

    annotations: list[Annotation] = []
    for opinion, citations in citation_resolutions.items():
        if opinion is NO_MATCH_RESOURCE:  # If unsuccessfully matched...
            annotation_pre, annotation_post = (
                '<span class="citation no-link">',
                "</span>",
            )
            # Annotate all unmatched citations
            annotations.extend(
                [
                    (c.span(), annotation_pre, annotation_post)
                    for c in citations
                ]
            )
        elif opinion is MULTIPLE_MATCHES_RESOURCE:
            # Multiple matches, can't disambiguate
            for c in citations:
                # Annotate all citations can't be disambiguated to citation
                # lookup page
                if not c.groups or not c.groups.get("reporter"):
                    continue

                kwargs = make_citation_url_dict(
                    c.groups["reporter"],
                    c.groups.get("volume"),
                    c.groups.get("page"),
                )
                citation_url = reverse("citation_redirector", kwargs=kwargs)
                annotation_pre, annotation_post = (
                    '<span class="citation multiple-matches">'
                    f'<a href="{html.escape(citation_url)}">',
                    "</a></span>",
                )
                annotations.append((c.span(), annotation_pre, annotation_post))
        else:
            # Successfully matched citations
            for citation in citations:
                opinion_url = html.escape(opinion.cluster.get_absolute_url())
                case_name = trunc(best_case_name(opinion.cluster), 60, "...")
                safe_case_name = html.escape(case_name)
                # if pin cite exists - add page to url if number
                # if multiple pages - link to first e.g. 122-123, add #122
                if citation.metadata.pin_cite:
                    match = re.search(r"\d+", citation.metadata.pin_cite)
                    if match:
                        opinion_url = f"{opinion_url}#{match.group()}"
                annotation_pre, annotation_post = (
                    f'<span class="citation" data-id="{opinion.pk}">'
                    f'<a href="{opinion_url}"'
                    f' aria-description="Citation for case: {safe_case_name}"'
                    ">",
                    "</a></span>",
                )
                if isinstance(citation, (IdCitation | SupraCitation)):
                    # for ID and Supra citations use full span to
                    # to avoid unbalanced html
                    annotation_span = citation.full_span()
                else:
                    annotation_span = citation.span_with_pincite()

                annotations.append(
                    (annotation_span, annotation_pre, annotation_post)
                )
    return annotations


def create_cited_html(
    citation_resolutions: Mapping[MatchedResourceType, Sequence[CitationBase]],
    get_citations_kwargs: dict[str, str],
    single_doc: bool = True,
) -> str:
    """Using the opinion itself and a list of citations found within it, make the citations into links to the correct citations.

    Args:
        citation_resolutions: A map of lists of citations in the opinion
        get_citations_kwargs: contains the original citation text,
            used as a fallback when there were no resolutions
        single_doc: anything under 200k characters is a single document
            this is 99.9% of all opinions.

    Returns:
        The new HTML containing citations
    """
    if not citation_resolutions:
        if get_citations_kwargs.get("markup_text"):
            new_html = get_citations_kwargs["markup_text"]
        else:
            plain_text = get_citations_kwargs.get("plain_text") or ""
            if single_doc:
                new_html = (
                    f'<pre class="inline">{html.escape(plain_text)}</pre>'
                )
            else:
                new_html = html.escape(plain_text)
        return new_html

    document = next(iter(citation_resolutions.values()))[0].document
    # eyecite.get_citations attaches the Document to every citation it returns
    assert document is not None

    if document.markup_text:  # If opinion was originally HTML...
        new_html = annotate_citations(
            plain_text=document.plain_text,
            annotations=generate_annotations(citation_resolutions),
            source_text=document.markup_text,
            unbalanced_tags="skip",  # Don't risk overwriting existing tags
            offset_updater=document.plain_to_markup,
        )
    else:  # Else, present `source_text` wrapped in <pre> HTML tags...
        if single_doc:
            source_text = f'<pre class="inline">{html.escape(document.source_text)}</pre>'
        else:
            source_text = html.escape(document.source_text)
        new_html = annotate_citations(
            plain_text=document.plain_text,
            annotations=[
                (span, f"</pre>{pre}", f'{post}<pre class="inline">')
                for span, pre, post in generate_annotations(
                    citation_resolutions
                )
            ],
            source_text=source_text,
        )

    # Return the newly-annotated text
    return new_html
