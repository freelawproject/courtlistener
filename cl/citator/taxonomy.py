"""The citator's treatment labels, their severity and their definitions.

Label columns store a label's slug with these choices and no foreign key, so
a change to a label's tier or wording is a deploy, never a backfill. A
retired label stays listed with ``active=False`` so the rows that carry it
still resolve.
"""

from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import models


class Severity(models.IntegerChoices):
    """How much a treatment weakens a case; a higher value is more severe."""

    NEUTRAL = 1, "Neutral"
    CAUTION = 2, "Caution"
    WARNING = 3, "Warning"
    STOP = 4, "Stop"


class ReferenceDirection(models.TextChoices):
    """Where a label applies: on appeal, citing, or reporting a treatment."""

    DIRECT_HISTORY = "direct_history", "Direct history"
    CITING_REFERENCE = "citing_reference", "Citing reference"
    # A later case reports a treatment another case applied, e.g. "Limited
    # as recognized by", and keeps that treatment's severity.
    RELATED_REFERENCE = "related_reference", "Related reference"


@dataclass(frozen=True)
class TreatmentLabel:
    """One label of the taxonomy.

    ``cited_wording`` is shown on the page of the case that received the
    treatment ("Distinguished by"), ``citing_wording`` on the page of the
    case that gave it ("Distinguishing"). ``definition`` is one sentence with
    ``{actor}`` and ``{target}`` slots, filled per page with ``str.format``:
    the actor is the court or case that acted, the target the case it acted
    on.
    """

    slug: str
    cited_wording: str
    citing_wording: str
    severity: Severity
    direction: ReferenceDirection
    definition: str
    active: bool = True


_DIRECT = ReferenceDirection.DIRECT_HISTORY
_CITING = ReferenceDirection.CITING_REFERENCE

# Most consequential first: within a tier, direct history before citing
# references. This order only picks the lead label when several apply; rows
# are sorted by tier, never by it.
_BASE_LABELS = (
    TreatmentLabel(
        slug="reversed_by",
        cited_wording="Reversed by",
        citing_wording="Reversed",
        severity=Severity.STOP,
        direction=_DIRECT,
        definition="On direct appeal, {actor} reversed {target}.",
    ),
    TreatmentLabel(
        slug="reversed_and_remanded_by",
        cited_wording="Reversed and remanded by",
        citing_wording="Reversed and remanded",
        severity=Severity.STOP,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} reversed {target} and sent the case back "
            "for further proceedings."
        ),
    ),
    TreatmentLabel(
        slug="vacated_by",
        cited_wording="Vacated by",
        citing_wording="Vacated",
        severity=Severity.STOP,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} set aside {target}, leaving it without "
            "legal effect."
        ),
    ),
    TreatmentLabel(
        slug="vacated_and_remanded_by",
        cited_wording="Vacated and remanded by",
        citing_wording="Vacated and remanded",
        severity=Severity.STOP,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} set aside {target}, leaving it without "
            "legal effect, and sent the case back for further proceedings."
        ),
    ),
    TreatmentLabel(
        slug="overruled_by",
        cited_wording="Overruled by",
        citing_wording="Overruling",
        severity=Severity.STOP,
        direction=_CITING,
        definition="{actor} expressly overruled all or part of {target}.",
    ),
    TreatmentLabel(
        slug="abrogated_by",
        cited_wording="Abrogated by",
        citing_wording="Abrogating",
        severity=Severity.STOP,
        direction=_CITING,
        definition=(
            "{actor} effectively, but not explicitly, overruled all or part of "
            "{target}."
        ),
    ),
    TreatmentLabel(
        slug="affirmed_in_part_reversed_in_part_by",
        cited_wording="Affirmed in part; Reversed in part by",
        citing_wording="Affirmed in part; Reversed in part",
        severity=Severity.WARNING,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} affirmed part of {target} and reversed "
            "other parts of it."
        ),
    ),
    TreatmentLabel(
        slug="affirmed_in_part_vacated_in_part_by",
        cited_wording="Affirmed in part; Vacated in part by",
        citing_wording="Affirmed in part; Vacated in part",
        severity=Severity.WARNING,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} affirmed part of {target} and set aside "
            "other parts of it."
        ),
    ),
    TreatmentLabel(
        slug="questioned_by",
        cited_wording="Questioned by",
        citing_wording="Questioning",
        severity=Severity.WARNING,
        direction=_CITING,
        definition=(
            "{actor} questioned the continuing validity or precedential value of "
            "{target}, either because another decision implicitly undermines it "
            "or because of intervening events such as judicial or legislative "
            "overruling."
        ),
    ),
    TreatmentLabel(
        slug="disapproved_by",
        cited_wording="Disapproved by",
        citing_wording="Disapproving",
        severity=Severity.WARNING,
        direction=_CITING,
        definition=(
            "{actor} expressly or implicitly disapproved all or part of {target} "
            "for its reasoning or result and reached a contrary holding, but did "
            "not overrule it."
        ),
    ),
    TreatmentLabel(
        slug="limited_by",
        cited_wording="Limited by",
        citing_wording="Limiting",
        severity=Severity.WARNING,
        direction=_CITING,
        definition=(
            "{actor} narrowed the scope or applicability of {target} rather than "
            "extending it or accepting it as authoritative."
        ),
    ),
    TreatmentLabel(
        slug="remanded_by",
        cited_wording="Remanded by",
        citing_wording="Remanded",
        severity=Severity.CAUTION,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} sent {target} back for further "
            "proceedings."
        ),
    ),
    TreatmentLabel(
        slug="cert_granted_by",
        cited_wording="Cert. granted by",
        citing_wording="Cert. granted",
        severity=Severity.CAUTION,
        direction=_DIRECT,
        definition=(
            "On a petition for review, {actor} agreed to hear an appeal of "
            "{target}."
        ),
    ),
    TreatmentLabel(
        slug="criticized_by",
        cited_wording="Criticized by",
        citing_wording="Criticizing",
        severity=Severity.CAUTION,
        direction=_CITING,
        definition=(
            "{actor} criticized all or part of the reasoning of {target} but, "
            "unlike Disapproved, did not reach a contrary holding, or the "
            "criticism is dicta."
        ),
    ),
    TreatmentLabel(
        slug="distinguished_by",
        cited_wording="Distinguished by",
        citing_wording="Distinguishing",
        severity=Severity.CAUTION,
        direction=_CITING,
        definition=(
            "{actor} reached a different result because its facts, procedural "
            "posture or law differ from those of {target}, a treatment "
            "sometimes also called declined to extend."
        ),
    ),
    TreatmentLabel(
        slug="declined_to_follow_by",
        cited_wording="Declined to follow by",
        citing_wording="Declining to follow",
        severity=Severity.CAUTION,
        direction=_CITING,
        definition=(
            "{actor} chose not to apply the reasoning or ruling of {target}, and "
            "no more specific treatment applies."
        ),
    ),
    TreatmentLabel(
        slug="dismissed_by",
        cited_wording="Dismissed by",
        citing_wording="Dismissed",
        severity=Severity.NEUTRAL,
        direction=_DIRECT,
        definition=(
            "On direct appeal, {actor} ended the appeal of {target} without "
            "deciding its merits."
        ),
    ),
    TreatmentLabel(
        slug="cert_denied_by",
        cited_wording="Cert. denied by",
        citing_wording="Cert. denied",
        severity=Severity.NEUTRAL,
        direction=_DIRECT,
        definition=(
            "On a petition for review, {actor} refused to hear an appeal of "
            "{target}."
        ),
    ),
    TreatmentLabel(
        slug="affirmed_by",
        cited_wording="Affirmed by",
        citing_wording="Affirmed",
        severity=Severity.NEUTRAL,
        direction=_DIRECT,
        definition="On direct appeal, {actor} affirmed {target}.",
    ),
    # The outcome of a review that no other direct-history label names.
    TreatmentLabel(
        slug="ordered_by",
        cited_wording="Ordered by",
        citing_wording="Ordered",
        severity=Severity.NEUTRAL,
        direction=_DIRECT,
        definition=(
            "On review, {actor} entered an order on {target} that no other label "
            "describes."
        ),
    ),
    # A plain citation: the citing case relies on the cited one without any
    # other treatment.
    TreatmentLabel(
        slug="cited_by",
        cited_wording="Cited by",
        citing_wording="Cites",
        severity=Severity.NEUTRAL,
        direction=_CITING,
        definition="{actor} cited {target} without treating it in any other way.",
    ),
)


# Citing wordings of recognized forms that "Recognizes to be" plus the
# participle would make ungrammatical.
_RECOGNIZED_CITING_WORDINGS = {
    "declined_to_follow_by": "Recognizes to be not followed",
}


def _recognized(label: TreatmentLabel) -> TreatmentLabel:
    """Build the "as recognized by" form of a negative citing treatment.

    The actor of the recognized form is the case that reports the treatment,
    not the case that applied it.
    """
    participle = label.cited_wording.removesuffix(" by")
    return TreatmentLabel(
        slug=f"{label.slug.removesuffix('_by')}_as_recognized_by",
        cited_wording=f"{participle} as recognized by",
        citing_wording=_RECOGNIZED_CITING_WORDINGS.get(
            label.slug, f"Recognizes to be {participle.lower()}"
        ),
        severity=label.severity,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=label.definition.replace(
            "{actor}", "{actor} recognized that another case", 1
        ),
        active=label.active,
    )


# Each negative citing treatment also has an "as recognized by" form, listed
# right after it.
TREATMENT_LABELS: tuple[TreatmentLabel, ...] = tuple(
    form
    for label in _BASE_LABELS
    for form in (
        (label, _recognized(label))
        if label.direction == _CITING and label.severity != Severity.NEUTRAL
        else (label,)
    )
)

# A repeated slug would make one label shadow another in the choices.
if len({label.slug for label in TREATMENT_LABELS}) != len(TREATMENT_LABELS):
    raise ImproperlyConfigured("Citator treatment label slugs must be unique.")

# Retired labels stay valid so existing rows keep their meaning.
DISPOSITION_CHOICES = [
    (label.slug, label.cited_wording)
    for label in TREATMENT_LABELS
    if label.direction == _DIRECT
]

# A plain citation has no treatment row, so "cited_by" is display text only.
TREATMENT_CHOICES = [
    (label.slug, label.cited_wording)
    for label in TREATMENT_LABELS
    if label.direction != _DIRECT and label.slug != "cited_by"
]
