"""Types for showing the authorities cited by opinions and RECAP documents."""

from dataclasses import dataclass, field
from typing import Literal

lazy from django.db.models.query import QuerySet

from cl.search.models import (
    OpinionCluster,
    OpinionsCitedByRECAPDocument,
    RECAPDocument,
)


@dataclass
class ViewAuthority:
    """A cited authority as shown on a page: its caption, citation count, and link."""

    caption: str
    count: int
    url: str


@dataclass
class AuthoritiesContext:
    """Template context for the authorities cited by an opinion cluster or RECAP document.

    Call ``post_init`` before use to fill in the authorities.
    """

    citation_record: OpinionCluster | RECAPDocument
    query_string: str
    full_list_authorities: (
        QuerySet[OpinionCluster] | QuerySet[OpinionsCitedByRECAPDocument]
    ) = field(init=False)
    total_authorities_count: int
    top_authorities: list[ViewAuthority] = field(init=False)
    view_all_url: str
    doc_type: Literal["opinion", "document"]
    query_all_authorities: bool = False

    async def post_init(self) -> None:
        """Set the top five authorities, and for RECAP documents the full list of authorities."""
        if isinstance(self.citation_record, RECAPDocument):
            self.full_list_authorities = (
                self.citation_record.authorities_with_data
            )

            if self.query_all_authorities:
                # Evaluate and cache the queryset to reused the data for subsequent
                # calculations and minimizes the number of database queries required
                # to compute the values of "top_authorities" and the full list of
                # authorities in Django templates.
                list(self.full_list_authorities)

            self.top_authorities = [
                ViewAuthority(
                    caption=await record.cited_opinion.cluster.acaption(),
                    count=record.depth,
                    url=f"{record.cited_opinion.cluster.get_absolute_url()}?{self.query_string}",
                )
                for record in self.full_list_authorities[:5]
            ]
        else:
            authorities_with_data = (
                await self.citation_record.aauthorities_with_data()
            )
            self.top_authorities = [
                ViewAuthority(
                    caption=await record.acaption(),
                    count=record.citation_depth,
                    url=f"{record.get_absolute_url()}?{self.query_string}",
                )
                for record in authorities_with_data[:5]
            ]
