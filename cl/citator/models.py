"""Models for the citator: treatment analyses of opinion clusters."""

from typing import TYPE_CHECKING

import pghistory
from django.db import models

from cl.lib.models import AbstractDateTimeModel
from cl.search.models import OpinionCluster

if TYPE_CHECKING:
    from pghistory.models import Event

    # Event models that pghistory.track() adds to this module at runtime.
    CitatorAnalysisEvent: type[Event]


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
