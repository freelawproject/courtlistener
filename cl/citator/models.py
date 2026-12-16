"""Models for the citator: treatment analyses of opinion clusters."""

from django.db import models

from cl.lib.models import AbstractDateTimeModel
from cl.search.models import OpinionCluster


class CitatorAnalysis(AbstractDateTimeModel):
    """The current treatment analysis of one opinion cluster.

    There is at most one row per cluster. A newer analysis replaces this row
    in place rather than adding a new one.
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

    class Meta:
        verbose_name = "Citator Analysis"
        verbose_name_plural = "Citator Analyses"

    def __str__(self) -> str:
        return (
            f"Analysis of cluster {self.citing_cluster_id} "
            f"(pipeline {self.treatment_pipeline_version})"
        )
