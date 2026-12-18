"""Models for citations from opinions and RECAP documents that couldn't be resolved."""

import re
from typing import TYPE_CHECKING, Self

import pghistory
from django.db import models
lazy from eyecite.models import FullCaseCitation

from cl.citations.utils import map_reporter_db_cite_type
from cl.lib.models import AbstractDateTimeModel
from cl.search.models import (
    BaseCitation,
    Citation,
    Opinion,
    OpinionCluster,
    RECAPDocument,
)

if TYPE_CHECKING:
    from pghistory.models import Event

    # Event models that pghistory.track() adds to this module at runtime.
    UnmatchedCitedCaseEvent: type[Event]


class BaseUnmatchedCitation(BaseCitation):
    """Track citations found in a citing Opinion or RECAPDocument that couldn't be resolved to a cluster."""

    NO_CITATION = 1
    FOUND = 2
    RESOLVED = 3
    FAILED_AMBIGUOUS = 4
    FAILED = 5
    STATUS = (
        (
            NO_CITATION,
            "The citation does not exist in the search_citation table.",
        ),
        (
            FOUND,
            "The citation now exists on the search_citation table. "
            "In the case of opinions, we haven't tried to update the citing "
            "Opinion.html_with_citations yet",
        ),
        (
            RESOLVED,
            "The citation resolution task was run successfully and this "
            "citation is now matched. In the case of opinions, citing "
            "Opinion.html_with_citations was updated successfully",
        ),
        (
            FAILED_AMBIGUOUS,
            "The citation resolution failed because this citation resolved to "
            "more than 1 cluster. In the case of opinions, the citing opinion "
            "Opinion.html_with_citations update failed for this citation.",
        ),
        (
            FAILED,
            "We couldn't resolve the citation. In the case of opinions, the "
            "citing Opinion.html_with_citations update failed for this "
            "citation",
        ),
    )
    status: models.SmallIntegerField = models.SmallIntegerField(
        help_text="Status of resolution of the initially unmatched citation",
        choices=STATUS,
    )
    citation_string: models.TextField = models.TextField(
        help_text="The unparsed citation string in case it doesn't match the "
        "regular citation model in BaseCitation"
    )
    court_id: models.TextField = models.TextField(
        help_text="A court_id as identified by eyecite from the opinion's "
        "context. May be useful to know where to find missing citations"
    )
    year: models.SmallIntegerField = models.SmallIntegerField(
        help_text="A year identified by eyecite from the opinion's context",
        null=True,
    )

    class Meta:
        abstract = True

    @classmethod
    def create_from_eyecite_base(
        cls,
        eyecite_citation: FullCaseCitation,
        has_multiple_matches: bool,
    ) -> Self:
        """Create an unmatched citation instance using an eyecite FullCaseCitation.

        Saving is left to the caller

        Args:
            eyecite_citation: a FullCaseCitation as returned by
                eyecite.get_citations
            has_multiple_matches: if the citation was resolved to
                MULTIPLE_MATCHES_RESOURCE

        Returns:
            a UnmatchedCitation object, without a `citing_opinion` or
            `citing_recapdocument`
        """
        cite_type_str = eyecite_citation.all_editions[0].reporter.cite_type
        year = eyecite_citation.metadata.year or ""
        year_int = int(year) if re.fullmatch(r"\d{4}", year) else None
        unmatched_citation = cls(
            status=cls.NO_CITATION,
            citation_string=eyecite_citation.matched_text(),
            court_id=eyecite_citation.metadata.court or "",
            year=year_int,
            volume=eyecite_citation.groups["volume"],
            reporter=eyecite_citation.corrected_reporter(),
            page=eyecite_citation.corrected_page(),
            type=map_reporter_db_cite_type(cite_type_str),
        )

        # The citation exists in the search_citation table, but it couldn't
        # be resolved
        if has_multiple_matches:
            unmatched_citation.status = cls.FAILED_AMBIGUOUS
        elif Citation.objects.filter(
            volume=unmatched_citation.volume,
            reporter=unmatched_citation.reporter,
            page=unmatched_citation.page,
            type=unmatched_citation.type,
        ).exists():
            unmatched_citation.status = cls.FAILED

        return unmatched_citation


class UnmatchedCitation(BaseUnmatchedCitation):
    """A citation from an opinion that couldn't be matched."""

    citing_opinion: models.ForeignKey = models.ForeignKey(
        Opinion,
        help_text="The opinion citing this citation",
        on_delete=models.CASCADE,
        related_name="unmatched_citations",
    )
    case_name: models.TextField = models.TextField(
        help_text="The cited case's name as the citing opinion gives it",
        null=True,
        blank=True,
    )
    docket_number: models.TextField = models.TextField(
        help_text="The cited case's docket number as the citing opinion "
        "gives it.",
        null=True,
        blank=True,
    )

    class Meta:
        indexes = [
            models.Index(
                fields=["volume", "reporter", "page"],
            )
        ]
        unique_together = (("citing_opinion", "volume", "reporter", "page"),)

    @classmethod
    def create_from_eyecite(
        cls,
        eyecite_citation: FullCaseCitation,
        citing_opinion: Opinion,
        has_multiple_matches: bool,
    ) -> UnmatchedCitation:
        """Create an UnmatchedCitation from an eyecite FullCaseCitation.

        Saving is left to the caller

        Args:
            eyecite_citation: a FullCaseCitation as returned by
                eyecite.get_citations
            citing_opinion: the Opinion that cites this unresolved citation
            has_multiple_matches: if the citation was resolved to
                MULTIPLE_MATCHES_RESOURCE

        Returns:
            an UnmatchedCitation object
        """
        unmatched_citation = cls.create_from_eyecite_base(
            eyecite_citation, has_multiple_matches
        )
        unmatched_citation.citing_opinion = citing_opinion
        return unmatched_citation


class UnmatchedCitationFromRECAPDocument(BaseUnmatchedCitation):
    """A citation from a RECAP document that couldn't be matched."""

    citing_recapdocument: models.ForeignKey = models.ForeignKey(
        RECAPDocument,
        help_text="The RECAPDocument citing this unmatched citation",
        on_delete=models.CASCADE,
        related_name="unmatched_citations",
    )

    class Meta:
        indexes = [
            models.Index(
                fields=["volume", "reporter", "page"],
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "citing_recapdocument",
                    "volume",
                    "reporter",
                    "page",
                ],
                name="unique_unmatchedcitationfromrecap_cite",
            )
        ]

    @classmethod
    def create_from_eyecite(
        cls,
        eyecite_citation: FullCaseCitation,
        citing_recapdocument: RECAPDocument,
        has_multiple_matches: bool,
    ) -> UnmatchedCitationFromRECAPDocument:
        """Create an UnmatchedCitationFromRECAPDocument from an eyecite FullCaseCitation.

        Saving is left to the caller

        Args:
            eyecite_citation: a FullCaseCitation as returned by
                eyecite.get_citations
            citing_recapdocument: the RECAPDocument that cites this
                unresolved citation
            has_multiple_matches: if the citation was resolved to
                MULTIPLE_MATCHES_RESOURCE

        Returns:
            an UnmatchedCitationFromRECAPDocument object
        """
        unmatched_citation = cls.create_from_eyecite_base(
            eyecite_citation, has_multiple_matches
        )
        unmatched_citation.citing_recapdocument = citing_recapdocument
        return unmatched_citation


class MatchConfidence(models.TextChoices):
    """How many metadata fields agreed when an unmatched cited case was matched."""

    HIGH = "high", "Docket number, case name, court and year all agree"
    MEDIUM = "medium", "Docket number, court and year agree"
    LOW = "low", "Only two of the fields agree"
    NONE = "none", "No match"


@pghistory.track(
    pghistory.UpdateEvent(
        # The metadata match rewrites these fields without changing the
        # case the analysis read, so it must not record a past version.
        condition=pghistory.AnyChange(
            exclude=[
                "matched_cluster",
                "unmatched_citation",
                "match_confidence",
            ],
            exclude_auto=True,
        ),
        row=pghistory.Old,
    ),
    pghistory.DeleteEvent(),
)
class UnmatchedCitedCase(AbstractDateTimeModel):
    """A case an opinion cites by name alone, with no reporter citation.

    The match fields start empty and are filled later by a metadata match
    against clusters and UnmatchedCitation rows. The row is kept after a
    match, like an UnmatchedCitation.
    """

    id = models.BigAutoField(primary_key=True)
    citing_opinion = models.ForeignKey(
        Opinion,
        help_text="The opinion that cites this case.",
        on_delete=models.CASCADE,
        related_name="unmatched_cited_cases",
    )
    matched_cluster = models.ForeignKey(
        OpinionCluster,
        help_text="The cluster the metadata match found, if it found one.",
        on_delete=models.SET_NULL,
        related_name="unmatched_cited_cases",
        null=True,
        blank=True,
    )
    unmatched_citation = models.ForeignKey(
        UnmatchedCitation,
        help_text=(
            "The UnmatchedCitation row the metadata match found, if it found "
            "one instead of a cluster. The case then follows that row's "
            "status until it resolves to a cluster."
        ),
        on_delete=models.SET_NULL,
        related_name="unmatched_cited_cases",
        null=True,
        blank=True,
    )
    case_name = models.TextField(
        help_text="The cited case's name as the citing opinion gives it.",
        blank=True,
    )
    court_id = models.TextField(
        help_text=(
            "The CourtListener court id of the cited case's court, e.g. "
            "'ca2', as read from the citing opinion. Empty when the opinion "
            "states no court or it maps to none."
        ),
        blank=True,
    )
    docket_number = models.TextField(
        help_text=(
            "The cited case's docket number as the citing opinion states it. "
            "Empty when it states none."
        ),
        blank=True,
    )
    year = models.SmallIntegerField(
        help_text="The cited case's year as the citing opinion states it.",
        null=True,
        blank=True,
    )
    match_confidence = models.CharField(
        help_text=(
            "How many metadata fields the match agreed on. High and medium "
            "matches are shown to users; low ones are kept but not shown."
        ),
        choices=MatchConfidence,
        max_length=16,
        default=MatchConfidence.NONE,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "citing_opinion",
                    "case_name",
                    "court_id",
                    "docket_number",
                    "year",
                ],
                # Without this, two rows with a null year never collide.
                nulls_distinct=False,
                name="unique_unmatchedcitedcase_per_opinion",
            ),
        ]
        indexes = [
            # Serves the metadata match. Only rows with no match yet are
            # indexed, so the index shrinks as cases get matched.
            models.Index(
                fields=["id"],
                condition=models.Q(match_confidence=MatchConfidence.NONE),
                name="unmatchedcitedcase_unmatched_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.case_name} (cited by opinion {self.citing_opinion_id})"
