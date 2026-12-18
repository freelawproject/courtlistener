"""Models for the citator: treatment analyses of opinion clusters."""

from typing import TYPE_CHECKING

import pghistory
from django.db import models

from cl.citations.models import UnmatchedCitation, UnmatchedCitedCase
from cl.citator.taxonomy import DISPOSITION_CHOICES
from cl.lib.models import AbstractDateTimeModel
from cl.search.models import OpinionCluster

if TYPE_CHECKING:
    from pghistory.models import Event

    # Event models that pghistory.track() adds to this module at runtime.
    CitatorAnalysisEvent: type[Event]
    CitatorDirectHistoryEvent: type[Event]


class DeprecationReason(models.TextChoices):
    """What made a citator analysis outdated, so that a re-run is due."""

    CITATIONS_CHANGED = (
        "citations_changed",
        "The cluster's cited cases changed",
    )
    TEXT_CHANGED = "text_changed", "The cluster's opinion text changed"
    MANUAL = "manual", "Flagged manually by staff"


@pghistory.track(
    pghistory.UpdateEvent(
        # Flagging or clearing a deprecation leaves the analysis itself
        # unchanged, so it must not record a past version on its own.
        condition=pghistory.AnyChange(
            exclude=["date_deprecated", "deprecation_reason"],
            exclude_auto=True,
        ),
        row=pghistory.Old,
    ),
    pghistory.DeleteEvent(),
)
class CitatorAnalysis(AbstractDateTimeModel):
    """The current treatment analysis of one opinion cluster.

    There is at most one row per cluster. A newer analysis replaces this row
    in place rather than adding a new one.

    An analysis with ``date_deprecated`` set is still the one shown to users
    until a re-run replaces it.
    """

    citing_cluster = models.OneToOneField(
        OpinionCluster,
        help_text="The citing cluster whose opinions this analysis read.",
        on_delete=models.CASCADE,
        related_name="citator_analysis",
    )
    treatment_pipeline_version = models.CharField(
        help_text=(
            "The treatment-analysis model-and-prompt set that produced this "
            "analysis, in Calendar Versioning (CalVer) as YYYY.0M, e.g. "
            "'2026.09'. Keep the month zero-padded: versions are compared as "
            "strings, and '2026.9' would sort after '2026.10'."
        ),
        max_length=16,
    )
    input_text_sha256 = models.CharField(
        help_text=(
            "SHA-256 hex digest of the text this analysis read, with its "
            "citation spans. Ingest compares it to the current text and "
            "writes nothing if the text changed while the analysis ran."
        ),
        max_length=64,
    )
    date_analyzed = models.DateTimeField(
        help_text="When the current version of this analysis was ingested.",
    )
    date_deprecated = models.DateTimeField(
        help_text=(
            "When an event made this analysis outdated, so that a re-run is "
            "due. Null while the analysis is up to date."
        ),
        null=True,
        blank=True,
    )
    deprecation_reason = models.CharField(
        help_text=(
            "What made this analysis outdated. Empty while the analysis is up to date."
        ),
        choices=DeprecationReason,
        max_length=32,
        blank=True,
    )

    class Meta:
        verbose_name = "Citator Analysis"
        verbose_name_plural = "Citator Analyses"
        indexes = [
            # Serves the re-run queue. Only deprecated rows are indexed, so
            # the index stays small while most analyses are current.
            models.Index(
                fields=["date_deprecated"],
                condition=models.Q(date_deprecated__isnull=False),
                name="citator_analysis_deprecated_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Analysis of cluster {self.citing_cluster_id} "
            f"(pipeline {self.treatment_pipeline_version})"
        )


@pghistory.track(
    pghistory.UpdateEvent(
        # Matching the decision below later rewrites these fields without
        # changing what the analysis read, so it must not record a past
        # version.
        condition=pghistory.AnyChange(
            exclude=[
                "appealed_cluster",
                "appealed_unmatched_citation",
                "appealed_unmatched_case",
            ],
            exclude_auto=True,
        ),
        row=pghistory.Old,
    ),
    pghistory.DeleteEvent(),
)
class CitatorDirectHistory(AbstractDateTimeModel):
    """One decision a cluster reviewed directly, and what it did to it.

    An analysis has one row per decision under review, or a single row with
    no appealed decision when the opinion states an outcome but names no
    decision below. The citing cluster is copied from the analysis so the
    history can be walked in either direction with one indexed lookup.
    """

    citator_analysis = models.ForeignKey(
        CitatorAnalysis,
        help_text="The analysis of the reviewing decision.",
        on_delete=models.CASCADE,
        related_name="direct_history",
    )
    citing_cluster = models.ForeignKey(
        OpinionCluster,
        help_text=(
            "The reviewing decision. Always the analysis's citing cluster, "
            "copied at ingest."
        ),
        on_delete=models.CASCADE,
        related_name="citator_history_reviewed",
    )
    appealed_cluster = models.ForeignKey(
        OpinionCluster,
        help_text=(
            "The decision under review, once it has been matched to a cluster."
        ),
        on_delete=models.SET_NULL,
        related_name="citator_history_on_appeal",
        null=True,
        blank=True,
    )
    appealed_unmatched_citation = models.ForeignKey(
        UnmatchedCitation,
        help_text=(
            "The decision under review while it has no cluster and the "
            "opinion gives a citation for it."
        ),
        on_delete=models.SET_NULL,
        related_name="citator_history_on_appeal",
        null=True,
        blank=True,
    )
    appealed_unmatched_case = models.ForeignKey(
        UnmatchedCitedCase,
        help_text=(
            "The decision under review while it has no cluster and the "
            "opinion gives no citation for it."
        ),
        on_delete=models.SET_NULL,
        related_name="citator_history_on_appeal",
        null=True,
        blank=True,
    )
    disposition_label = models.CharField(
        help_text=(
            "What the reviewing decision did to the decision under review, as "
            "a direct-history slug from the citator taxonomy, e.g. "
            "'reversed_and_remanded_by'. "
            "Empty when no label fits the outcome."
        ),
        choices=DISPOSITION_CHOICES,
        max_length=64,
        blank=True,
    )
    appealed_case_name = models.TextField(
        help_text=(
            "The decision under review as the opinion names it. Empty when "
            "the opinion names none."
        ),
        blank=True,
    )
    appealed_court_text = models.TextField(
        help_text=(
            "The court of the decision under review as the opinion states "
            "it, e.g. 'E.D.N.Y.'. Empty when the opinion states none."
        ),
        blank=True,
    )
    disposition_sentence = models.TextField(
        help_text=(
            "The sentence of the opinion that states the outcome. Every row "
            "of a consolidated appeal has the same one."
        ),
    )
    decision_below_quote = models.TextField(
        help_text=(
            "The passage that identifies the decision under review, kept to "
            "verify the row and not shown to users. Empty on the row with no "
            "appealed decision."
        ),
        blank=True,
    )

    class Meta:
        verbose_name = "Citator Direct History"
        verbose_name_plural = "Citator Direct History"

    def __str__(self) -> str:
        return (
            f"Direct history of cluster {self.citing_cluster_id} "
            f"({self.disposition_label or 'no label'})"
        )
