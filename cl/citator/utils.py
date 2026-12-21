"""Helpers that keep citator rows attached when clusters are merged."""

from typing import TYPE_CHECKING

from django.utils.timezone import now

from cl.citator.models import (
    CitatorAnalysis,
    DeprecationReason,
    TreatmentSource,
)

if TYPE_CHECKING:
    from cl.search.models import OpinionCluster


def repoint_citator_analysis(
    main_cluster: OpinionCluster, version_cluster: OpinionCluster
) -> None:
    """Move a merged-away cluster's citator analysis to the cluster it joins.

    Call this before deleting `version_cluster`: its analysis, treatments
    and direct history are cascade deleted with it.

    - If only the version cluster has an analysis, it moves to the main
      cluster, along with its treatments and direct history. It's flagged
      as deprecated, since it read the version's text, not the main
      opinion's.
    - If both clusters have one, the main cluster's analysis is kept. Only
      the version's corrections move to it, so that expert work survives;
      its other rows are deleted with the version cluster.

    Args:
        main_cluster: the cluster that is kept
        version_cluster: the cluster being merged away
    """
    version_analysis = CitatorAnalysis.objects.filter(
        citing_cluster=version_cluster
    ).first()
    if version_analysis is None:
        return

    main_analysis = CitatorAnalysis.objects.filter(
        citing_cluster=main_cluster
    ).first()
    if main_analysis is not None:
        version_analysis.treatments.filter(
            source=TreatmentSource.CORRECTION
        ).update(citator_analysis=main_analysis)
        return

    version_analysis.citing_cluster = main_cluster
    update_fields = ["citing_cluster", "date_modified"]
    # Keep an earlier deprecation: its date says when the re-run became due.
    if version_analysis.date_deprecated is None:
        version_analysis.date_deprecated = now()
        version_analysis.deprecation_reason = DeprecationReason.TEXT_CHANGED
        update_fields += ["date_deprecated", "deprecation_reason"]
    version_analysis.save(update_fields=update_fields)
