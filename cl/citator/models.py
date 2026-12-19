"""Models for the citator: treatment analyses of opinion clusters."""

from typing import TYPE_CHECKING

import pghistory
from django.db import models

from cl.citations.models import UnmatchedCitation, UnmatchedCitedCase
from cl.citator.taxonomy import DISPOSITION_CHOICES, TREATMENT_CHOICES
from cl.lib.models import AbstractDateTimeModel
from cl.search.models import Opinion, OpinionCluster

if TYPE_CHECKING:
    from pghistory.models import Event

    # Event models that pghistory.track() adds to this module at runtime.
    CitatorAnalysisEvent: type[Event]
    CitatorDirectHistoryEvent: type[Event]
    CitatorTreatmentEvent: type[Event]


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


class TreatmentSource(models.TextChoices):
    """Who wrote a citator treatment row."""

    ANALYSIS = "analysis", "Written by the analysis at ingest"
    CORRECTION = "correction", "Corrected by a user or expert"


class TreatmentAppliedBy(models.TextChoices):
    """Which court applied a citator treatment."""

    CITING_COURT = "citing_court", "The citing court applied it"
    ANOTHER_COURT = "another_court", "Another court applied it"


@pghistory.track(
    pghistory.UpdateEvent(
        # Matching the cited case later rewrites these fields without
        # changing what the analysis read, so it must not record a past
        # version.
        condition=pghistory.AnyChange(
            exclude=[
                "cited_cluster",
                "cited_unmatched_citation",
                "cited_unmatched_case",
            ],
            exclude_auto=True,
        ),
        row=pghistory.Old,
    ),
    pghistory.DeleteEvent(),
)
class CitatorTreatment(AbstractDateTimeModel):
    """What a cluster's opinion does to one case it cites.

    A row exists only for a treated cited case; a cited case with no row is a
    plain citation. Ingest replaces the analysis's rows as a set, except
    corrections, which a user or expert wrote over an analysis row and which
    stay across re-runs.
    """

    id = models.BigAutoField(primary_key=True)
    citator_analysis = models.ForeignKey(
        CitatorAnalysis,
        help_text="The analysis that produced this treatment.",
        on_delete=models.CASCADE,
        related_name="treatments",
    )
    citing_opinion = models.ForeignKey(
        Opinion,
        help_text=(
            "The opinion of the analysis's citing cluster, e.g. a dissent, "
            "whose text carries this treatment."
        ),
        on_delete=models.SET_NULL,
        related_name="citator_treatments",
        null=True,
        blank=True,
    )
    cited_cluster = models.ForeignKey(
        OpinionCluster,
        help_text="The cited case, once it has been matched to a cluster.",
        on_delete=models.SET_NULL,
        related_name="citator_treatments_received",
        null=True,
        blank=True,
    )
    cited_unmatched_citation = models.ForeignKey(
        UnmatchedCitation,
        help_text=(
            "The cited case while it has no cluster and the opinion gives a "
            "citation for it."
        ),
        on_delete=models.SET_NULL,
        related_name="citator_treatments",
        null=True,
        blank=True,
        db_index=False,
    )
    cited_unmatched_case = models.ForeignKey(
        UnmatchedCitedCase,
        help_text=(
            "The cited case while it has no cluster and the opinion gives no "
            "citation for it."
        ),
        on_delete=models.SET_NULL,
        related_name="citator_treatments",
        null=True,
        blank=True,
        db_index=False,
    )
    treatment_label = models.CharField(
        help_text=(
            "What the citing opinion does to the cited case, as a citing or "
            "related-reference slug from the citator taxonomy, e.g. "
            "'distinguished_by'. Empty when no label fits the treatment."
        ),
        choices=TREATMENT_CHOICES,
        max_length=64,
        blank=True,
    )
    treatment_outside_taxonomy = models.TextField(
        help_text=(
            "The treatment in the model's own words when no taxonomy label "
            "fits it. Empty when the treatment has a label."
        ),
        blank=True,
    )
    source = models.CharField(
        help_text=(
            "Who wrote this row. Ingest replaces only the rows the analysis "
            "wrote, so corrections survive a re-run."
        ),
        choices=TreatmentSource,
        default=TreatmentSource.ANALYSIS,
        max_length=16,
    )
    treatment_applied_by = models.CharField(
        help_text=(
            "Whether the citing court applied the treatment itself, or "
            "reports that another court did, as with an 'as recognized by' "
            "label."
        ),
        choices=TreatmentAppliedBy,
        default=TreatmentAppliedBy.CITING_COURT,
        max_length=16,
    )
    cited_case_name = models.TextField(
        help_text=(
            "The cited case as the citing opinion names it. Empty when the "
            "opinion names none."
        ),
        blank=True,
    )
    acting_case_name = models.TextField(
        help_text=(
            "For an 'as recognized by' label, the case that applied the "
            "treatment, as the citing opinion names it. Empty for any other "
            "label."
        ),
        blank=True,
    )
    evidence_quote = models.TextField(
        help_text=(
            "The passage of the citing opinion that supports this treatment, "
            "shown to users. Empty when the model gave none."
        ),
        blank=True,
    )
    model_rationale = models.TextField(
        help_text=(
            "The model's one-sentence reason for the label, kept for review "
            "and not shown to users."
        ),
        blank=True,
    )

    class Meta:
        verbose_name = "Citator Treatment"
        verbose_name_plural = "Citator Treatments"
        indexes = [
            # These pointers are set only while the cited case has no
            # cluster, so most rows leave them null. Indexing only the rows
            # that set one keeps the indexes small.
            models.Index(
                fields=["cited_unmatched_citation"],
                condition=models.Q(cited_unmatched_citation__isnull=False),
                name="citator_treat_unm_citation_idx",
            ),
            models.Index(
                fields=["cited_unmatched_case"],
                condition=models.Q(cited_unmatched_case__isnull=False),
                name="citator_treat_unm_case_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Treatment {self.pk} in analysis {self.citator_analysis_id} "
            f"({self.treatment_label or 'no label'})"
        )
