"""The citator's treatment labels, their severity and their definitions."""

from dataclasses import dataclass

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


class Disposition(models.TextChoices):
    """What a reviewing decision did to the decision under review.

    Each member's label is the wording shown on the page of the case that
    received the disposition, e.g. "Reversed by".
    """

    REVERSED_BY = "reversed_by", "Reversed by"
    REVERSED_AND_REMANDED_BY = (
        "reversed_and_remanded_by",
        "Reversed and remanded by",
    )
    VACATED_BY = "vacated_by", "Vacated by"
    VACATED_AND_REMANDED_BY = (
        "vacated_and_remanded_by",
        "Vacated and remanded by",
    )
    AFFIRMED_IN_PART_REVERSED_IN_PART_BY = (
        "affirmed_in_part_reversed_in_part_by",
        "Affirmed in part; Reversed in part by",
    )
    AFFIRMED_IN_PART_VACATED_IN_PART_BY = (
        "affirmed_in_part_vacated_in_part_by",
        "Affirmed in part; Vacated in part by",
    )
    REMANDED_BY = "remanded_by", "Remanded by"
    CERT_GRANTED_BY = "cert_granted_by", "Cert. granted by"
    DISMISSED_BY = "dismissed_by", "Dismissed by"
    CERT_DENIED_BY = "cert_denied_by", "Cert. denied by"
    AFFIRMED_BY = "affirmed_by", "Affirmed by"
    # The outcome of a review that no other disposition names.
    ORDERED_BY = "ordered_by", "Ordered by"


class Treatment(models.TextChoices):
    """What a citing opinion does to a case it cites.

    Each member's label is the wording shown on the page of the case that
    received the treatment, e.g. "Distinguished by". In the "as recognized by"
    members, the citing opinion reports a treatment that another case applied.
    """

    OVERRULED_BY = "overruled_by", "Overruled by"
    OVERRULED_AS_RECOGNIZED_BY = (
        "overruled_as_recognized_by",
        "Overruled as recognized by",
    )
    ABROGATED_BY = "abrogated_by", "Abrogated by"
    ABROGATED_AS_RECOGNIZED_BY = (
        "abrogated_as_recognized_by",
        "Abrogated as recognized by",
    )
    QUESTIONED_BY = "questioned_by", "Questioned by"
    QUESTIONED_AS_RECOGNIZED_BY = (
        "questioned_as_recognized_by",
        "Questioned as recognized by",
    )
    DISAPPROVED_BY = "disapproved_by", "Disapproved by"
    DISAPPROVED_AS_RECOGNIZED_BY = (
        "disapproved_as_recognized_by",
        "Disapproved as recognized by",
    )
    LIMITED_BY = "limited_by", "Limited by"
    LIMITED_AS_RECOGNIZED_BY = (
        "limited_as_recognized_by",
        "Limited as recognized by",
    )
    CRITICIZED_BY = "criticized_by", "Criticized by"
    CRITICIZED_AS_RECOGNIZED_BY = (
        "criticized_as_recognized_by",
        "Criticized as recognized by",
    )
    DISTINGUISHED_BY = "distinguished_by", "Distinguished by"
    DISTINGUISHED_AS_RECOGNIZED_BY = (
        "distinguished_as_recognized_by",
        "Distinguished as recognized by",
    )
    DECLINED_TO_FOLLOW_BY = "declined_to_follow_by", "Declined to follow by"
    DECLINED_TO_FOLLOW_AS_RECOGNIZED_BY = (
        "declined_to_follow_as_recognized_by",
        "Declined to follow as recognized by",
    )


# A plain citation: the citing case relies on the cited one without any other
# treatment. It has no treatment row, so it's display text only and not a
# member of Treatment.
CITED_BY = "cited_by"
CITED_BY_WORDING = "Cited by"


@dataclass(frozen=True)
class LabelMetadata:
    """What the citator knows about a label besides its slug and wording.

    Attributes:
        citing_wording: The wording shown on the page of the case that gave
            the treatment, e.g. "Distinguishing". The enum member's label is
            the wording for the case that received it, e.g. "Distinguished
            by".
        severity: How much the treatment weakens the case that received it.
        direction: Where the label applies: on appeal, citing, or reporting
            a treatment that another case applied.
        definition: One sentence with ``{actor}`` and ``{target}`` slots,
            filled per page with ``str.format``. The actor is the court or
            case that acted, or that reports the treatment in an "as
            recognized by" label. The target is the case that received the
            treatment.
        active: Whether the label is still in use. False for a retired label,
            kept so that the rows that carry it still resolve.
    """

    citing_wording: str
    severity: Severity
    direction: ReferenceDirection
    definition: str
    active: bool = True


# Keyed by slug, so a value read from a label column works as the key.
#
# Most consequential first: within a tier, direct history before citing
# references. This order only picks the lead label when several apply; rows
# are sorted by tier, never by it.
LABEL_METADATA: dict[str, LabelMetadata] = {
    Disposition.REVERSED_BY: LabelMetadata(
        citing_wording="Reversed",
        severity=Severity.STOP,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition="On direct appeal, {actor} reversed {target}.",
    ),
    Disposition.REVERSED_AND_REMANDED_BY: LabelMetadata(
        citing_wording="Reversed and remanded",
        severity=Severity.STOP,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} reversed {target} and sent the case "
            "back for further proceedings."
        ),
    ),
    Disposition.VACATED_BY: LabelMetadata(
        citing_wording="Vacated",
        severity=Severity.STOP,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} set aside {target}, leaving it "
            "without legal effect."
        ),
    ),
    Disposition.VACATED_AND_REMANDED_BY: LabelMetadata(
        citing_wording="Vacated and remanded",
        severity=Severity.STOP,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} set aside {target}, leaving it "
            "without legal effect, and sent the case back for further "
            "proceedings."
        ),
    ),
    Treatment.OVERRULED_BY: LabelMetadata(
        citing_wording="Overruling",
        severity=Severity.STOP,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition="{actor} expressly overruled all or part of {target}.",
    ),
    Treatment.OVERRULED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be overruled",
        severity=Severity.STOP,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case expressly overruled all "
            "or part of {target}."
        ),
    ),
    Treatment.ABROGATED_BY: LabelMetadata(
        citing_wording="Abrogating",
        severity=Severity.STOP,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} effectively, but not explicitly, overruled all or part "
            "of {target}."
        ),
    ),
    Treatment.ABROGATED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be abrogated",
        severity=Severity.STOP,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case effectively, but not "
            "explicitly, overruled all or part of {target}."
        ),
    ),
    Disposition.AFFIRMED_IN_PART_REVERSED_IN_PART_BY: LabelMetadata(
        citing_wording="Affirmed in part; Reversed in part",
        severity=Severity.WARNING,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} affirmed part of {target} and "
            "reversed other parts of it."
        ),
    ),
    Disposition.AFFIRMED_IN_PART_VACATED_IN_PART_BY: LabelMetadata(
        citing_wording="Affirmed in part; Vacated in part",
        severity=Severity.WARNING,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} affirmed part of {target} and set "
            "aside other parts of it."
        ),
    ),
    Treatment.QUESTIONED_BY: LabelMetadata(
        citing_wording="Questioning",
        severity=Severity.WARNING,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} questioned the continuing validity or precedential "
            "value of {target}, either because another decision implicitly "
            "undermines it or because of intervening events such as "
            "judicial or legislative overruling."
        ),
    ),
    Treatment.QUESTIONED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be questioned",
        severity=Severity.WARNING,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case questioned the continuing "
            "validity or precedential value of {target}, either because "
            "another decision implicitly undermines it or because of "
            "intervening events such as judicial or legislative overruling."
        ),
    ),
    Treatment.DISAPPROVED_BY: LabelMetadata(
        citing_wording="Disapproving",
        severity=Severity.WARNING,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} expressly or implicitly disapproved all or part of "
            "{target} for its reasoning or result and reached a contrary "
            "holding, but did not overrule it."
        ),
    ),
    Treatment.DISAPPROVED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be disapproved",
        severity=Severity.WARNING,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case expressly or implicitly "
            "disapproved all or part of {target} for its reasoning or "
            "result and reached a contrary holding, but did not overrule "
            "it."
        ),
    ),
    Treatment.LIMITED_BY: LabelMetadata(
        citing_wording="Limiting",
        severity=Severity.WARNING,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} narrowed the scope or applicability of {target} rather "
            "than extending it or accepting it as authoritative."
        ),
    ),
    Treatment.LIMITED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be limited",
        severity=Severity.WARNING,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case narrowed the scope or "
            "applicability of {target} rather than extending it or "
            "accepting it as authoritative."
        ),
    ),
    Disposition.REMANDED_BY: LabelMetadata(
        citing_wording="Remanded",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} sent {target} back for further "
            "proceedings."
        ),
    ),
    Disposition.CERT_GRANTED_BY: LabelMetadata(
        citing_wording="Cert. granted",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On a petition for review, {actor} agreed to hear an appeal of "
            "{target}."
        ),
    ),
    Treatment.CRITICIZED_BY: LabelMetadata(
        citing_wording="Criticizing",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} criticized all or part of the reasoning of {target} "
            "but, unlike Disapproved, did not reach a contrary holding, or "
            "the criticism is dicta."
        ),
    ),
    Treatment.CRITICIZED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be criticized",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case criticized all or part of "
            "the reasoning of {target} but, unlike Disapproved, did not "
            "reach a contrary holding, or the criticism is dicta."
        ),
    ),
    Treatment.DISTINGUISHED_BY: LabelMetadata(
        citing_wording="Distinguishing",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} reached a different result because its facts, "
            "procedural posture or law differ from those of {target}, a "
            "treatment sometimes also called declined to extend."
        ),
    ),
    Treatment.DISTINGUISHED_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be distinguished",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case reached a different "
            "result because its facts, procedural posture or law differ "
            "from those of {target}, a treatment sometimes also called "
            "declined to extend."
        ),
    ),
    Treatment.DECLINED_TO_FOLLOW_BY: LabelMetadata(
        citing_wording="Declining to follow",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} chose not to apply the reasoning or ruling of "
            "{target}, and no more specific treatment applies."
        ),
    ),
    Treatment.DECLINED_TO_FOLLOW_AS_RECOGNIZED_BY: LabelMetadata(
        citing_wording="Recognizes to be not followed",
        severity=Severity.CAUTION,
        direction=ReferenceDirection.RELATED_REFERENCE,
        definition=(
            "{actor} recognized that another case chose not to apply the "
            "reasoning or ruling of {target}, and no more specific "
            "treatment applies."
        ),
    ),
    Disposition.DISMISSED_BY: LabelMetadata(
        citing_wording="Dismissed",
        severity=Severity.NEUTRAL,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On direct appeal, {actor} ended the appeal of {target} without "
            "deciding its merits."
        ),
    ),
    Disposition.CERT_DENIED_BY: LabelMetadata(
        citing_wording="Cert. denied",
        severity=Severity.NEUTRAL,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On a petition for review, {actor} refused to hear an appeal of "
            "{target}."
        ),
    ),
    Disposition.AFFIRMED_BY: LabelMetadata(
        citing_wording="Affirmed",
        severity=Severity.NEUTRAL,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition="On direct appeal, {actor} affirmed {target}.",
    ),
    Disposition.ORDERED_BY: LabelMetadata(
        citing_wording="Ordered",
        severity=Severity.NEUTRAL,
        direction=ReferenceDirection.DIRECT_HISTORY,
        definition=(
            "On review, {actor} entered an order on {target} that no other "
            "label describes."
        ),
    ),
    CITED_BY: LabelMetadata(
        citing_wording="Cites",
        severity=Severity.NEUTRAL,
        direction=ReferenceDirection.CITING_REFERENCE,
        definition=(
            "{actor} cited {target} without treating it in any other way."
        ),
    ),
}
