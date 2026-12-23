"""Helpers for docket numbers, upload paths, validation, and CSV export of models."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db.models import Field, FileField, Model
from django.utils.safestring import SafeString
from django.utils.text import get_valid_filename
from django.utils.timezone import now
from juriscraper.state.texas.common import (
    DOCKET_NUMBER_REGEXES as TEXAS_DN_REGEXES,
)

from cl.custom_filters.templatetags.text_filters import oxford_join
from cl.lib.recap_utils import get_bucket_name
from cl.lib.string_utils import normalize_dashes

if TYPE_CHECKING:
    from cl.audio.models import Audio
    from cl.lasc.models import LASCJSON
    from cl.search.models import (
        Docket,
        Opinion,
        OpinionCluster,
        RECAPDocument,
    )

dist_d_num_regex = r"(?:\d:)?(\d\d)-[a-zA-Z]{1,5}-(\d+)"
appellate_bankr_d_num_regex = r"(\d\d)-(\d+)"
scotus_d_a_num_regex = r"(\d{2})a(\d{1,5})"

logger: logging.Logger = logging.getLogger(__name__)


def is_docket_number(value: str) -> bool:
    """Check if a string starts with a district or appellate bankruptcy docket number."""
    pattern = rf"{dist_d_num_regex}|{appellate_bankr_d_num_regex}"
    if re.match(pattern, value):
        return True
    return False


def clean_docket_number(docket_number: str | None) -> str:
    """Clean a docket number and returns the actual docket_number if is a valid docket number and if there is only one valid docket number.

    Converts docket numbers like:

    CIVIL ACTION NO. 7:17-CV-00426 -> 7:17-CV-00426
    4:20-cv-01245 -> 4:20-cv-01245
    No. 17-1142 -> 17-1142
    17-1142 -> 17-1142
    Nos. C 123-80-123-82 -> "" no valid docket number
    Nos. 212-213 -> "" no valid docket number
    Nos. 17-11426, 15-11166 -> "" multiple valid docket numbers

    Args:
        docket_number: The docket number to clean.

    Returns:
        The cleaned docket number or an empty string if no valid docket
        number is found.
    """
    if docket_number is None:
        return ""

    # Normalize dashes
    docket_number = normalize_dashes(docket_number)
    # Normalize to lowercase
    docket_number = docket_number.lower()
    # Match all the valid district docket numbers in a string.
    district_m = re.findall(r"\b(?:\d:)?\d\d-[a-zA-Z]{1,5}-\d+", docket_number)
    if len(district_m) == 1:
        return district_m[0]

    # Match all the valid bankruptcy and appellate docket numbers at the
    # beginning of a string, after a blank space or after a comma.
    bankr_m = re.findall(r"(?<![^ ,])\d\d-\d+", docket_number)
    if len(bankr_m) == 1:
        return bankr_m[0]

    return ""


def clean_scotus_docket_number(docket_number: str | None) -> str:
    """Clean a SCOTUS docket number, prioritizing the NN-NNNN format over the NNA format.

    SCOTUS docket numbers can appear in formats like:
        No. 01-8148         -> 01-8148
        No. 01A576          -> 01a576
        No. 01A576 (01-8099) -> 01-8099  (prioritize NN-NNNN)
        No. 01-8148 (01A587) -> 01-8148  (prioritize NN-NNNN)

    When multiple numbers of the same type are found, the lexicographically
    smallest one is selected to ensure deterministic behavior.

    Args:
        docket_number: The docket number to clean.

    Returns:
        The cleaned docket number or an empty string.
    """
    if not docket_number:
        return ""

    docket_number = normalize_dashes(docket_number)
    docket_number = docket_number.lower()

    scotus_m = re.findall(r"(?<![^ ,(])\d\d-\d+", docket_number)

    if len(scotus_m) == 1:
        return scotus_m[0]
    if len(scotus_m) > 1:
        logger.warning(
            "Multiple NN-NNNN docket numbers found in: %s", docket_number
        )
        return min(scotus_m)

    scotus_a_m = re.findall(r"\b\d{2}a\d{1,5}\b", docket_number)

    if len(scotus_a_m) == 1:
        return scotus_a_m[0]
    if len(scotus_a_m) > 1:
        logger.warning(
            "Multiple NNA docket numbers found in: %s", docket_number
        )
        return min(scotus_a_m)

    return ""


def make_appellate_bankr_number_core(cleaned_docket_number: str) -> str | None:
    """Make the core of an appellate or bankruptcy docket number.

    Returns:
        The two-digit year followed by the case number padded to six digits,
        or None if the docket number doesn't match.
    """
    bankr_m = re.search(appellate_bankr_d_num_regex, cleaned_docket_number)
    if bankr_m:
        # Pad to six characters because some courts have a LOT of bankruptcies
        return f"{bankr_m.group(1)}{int(bankr_m.group(2)):06d}"
    return None


def make_docket_number_core(docket_number: str | None) -> str:
    """Make a core docket number from an existing docket number.

    Converts docket numbers like:

        2:12-cv-01032
        12-cv-01032
        12-332

    Into:

        1201032

    Changes here should be reflected in the RECAP extension's
    makeDocketNumberCore function.

    Args:
        docket_number: A docket number to condense

    Returns:
        empty string if no change possible, or the condensed version if it
        worked. Note that all values returned are strings. We cannot return an int
        because that'd strip leading zeroes, which we need.
    """
    if docket_number is None:
        return ""

    cleaned_docket_number = clean_docket_number(docket_number)

    district_m = re.search(dist_d_num_regex, cleaned_docket_number)
    if district_m:
        return f"{district_m.group(1)}{int(district_m.group(2)):05d}"

    if bankr_n_core := make_appellate_bankr_number_core(cleaned_docket_number):
        return bankr_n_core

    return ""


def is_texas_court(court_id: str) -> bool:
    """Check if the given court_id belongs to a Texas state court.

    Args:
        court_id: The CourtListener court_id to check.

    Returns:
        True if the court is a Texas state court.
    """
    return (
        court_id == "tex"
        or court_id == "texcrimapp"
        or court_id.startswith(
            ("txctapp", "texdistct", "texcrimdistct", "texctyct")
        )
    )


def normalize_texas_appellate_docket_number(docket_number: str) -> str:
    """Normalizes a Texas appellate docket number pulled from the Appellate Case Information table. Returns the original docket number with normalized dashes and converted to lowercase if it can't be normalized into an appellate docket number.

    Args:
        docket_number: The docket number to clean.

    Returns:
        The cleaned docket number.
    """
    docket_number = normalize_dashes(docket_number.lower().strip())
    cr_ending = docket_number.endswith("cr")
    cv_ending = docket_number.endswith("cv")
    if docket_number.endswith("r") and not cr_ending:
        docket_number = docket_number[:-1] + "cr"
        cr_ending = True
    if docket_number.endswith("v") and not cv_ending:
        docket_number = docket_number[:-1] + "cv"
        cv_ending = True
    if not cr_ending and not cv_ending:
        return docket_number
    parts = [part for part in docket_number.split("-") if part]
    if len(parts) < 2:
        return docket_number
    suffix = parts.pop()
    if not all(part.isdigit() for part in parts):
        return docket_number
    # Three numeric parts (e.g. "09-01-404"): zero-pad to NN-NN-NNNNN
    if len(parts) == 3:
        return f"{int(parts[0]):0>2}-{int(parts[1]):0>2}-{int(parts[2]):0>5}-{suffix}"
    # Joined digits total 9 (e.g. "0199-01326"): re-slice to NN-NN-NNNNN
    joined = "".join(parts)
    if len(joined) == 9:
        return f"{joined[:2]}-{joined[2:4]}-{joined[4:]}-{suffix}"
    return docket_number


def clean_texas_docket_number(docket_number: str | None) -> str:
    """Clean a Texas docket number by extracting the valid docket number from potentially dirty input using Juriscraper's regex patterns.

    Converts inputs like:

        Case Number: 04-97-00972-CV -> 04-97-00972-CV
        04-97-00972-CV -> 04-97-00972-CV

    Args:
        docket_number: The docket number to clean.

    Returns:
        The cleaned docket number or empty string if no valid match.
    """
    if not docket_number:
        return ""

    docket_number = normalize_dashes(docket_number)

    # Try fullmatch on the entire string first (clean input)
    for regex in TEXAS_DN_REGEXES:
        if regex.fullmatch(docket_number):
            return docket_number

    tokens = (
        # Strip leading and trailing punctuation from tokens since it's likely invalid.
        re.compile(r"^[^a-z0-9]+|[^a-z0-9]+$", re.IGNORECASE).sub("", token)
        for token in docket_number.split()
    )
    matching_parts = [
        token
        for token in tokens
        for regex in TEXAS_DN_REGEXES
        if regex.fullmatch(token)
    ]

    if len(matching_parts) == 0:
        logger.warning(
            "Could not find valid Texas docket number in string %s. Using empty string as clean docket number",
            docket_number,
        )
        return ""

    matching_parts.sort()
    if len(matching_parts) > 1:
        logger.warning(
            "Found multiple docket numbers combined %s. Using %s as clean docket number.",
            docket_number,
            matching_parts[0],
        )
    return matching_parts[0]


def make_texas_docket_number_core(docket_number: str | None) -> str:
    """Normalize Texas docket numbers.

    First cleans the docket number using Juriscraper's DOCKET_NUMBER_REGEXES
    to extract the actual docket number, then normalizes by stripping all
    non-alphanumeric characters and lowercasing.

    There is overlap between valid Texas docket numbers and valid Federal
    docket numbers, but they need to be normalized differently so we need a
    separate method.

    Args:
        docket_number: The docket number to normalize.

    Returns:
        The normalized docket number, or empty string if no valid
        docket number is found.
    """
    if docket_number is None:
        return ""

    cleaned = clean_texas_docket_number(docket_number)
    if not cleaned:
        return ""

    not_alphanum_regex = re.compile(r"[^a-z0-9]")
    return not_alphanum_regex.sub("", cleaned.lower())


def make_scotus_docket_number_core(docket_number: str | None) -> str:
    """Normalize SCOTUS docket numbers like 16A985 or 01-8148.

    Prioritizes the NN-NNNN format over the NNA format when both are present.

    Args:
        docket_number: The docket number to condense.

    Returns:
        empty string if no change possible, or the condensed version if it
        worked. Note that all values returned are strings. We cannot return an int
        because that'd strip leading zeroes, which we need.
    """
    if not docket_number:
        return ""

    cleaned_docket_number = clean_scotus_docket_number(docket_number)

    if bankr_n_core := make_appellate_bankr_number_core(cleaned_docket_number):
        return bankr_n_core

    scotus_a_m = re.search(scotus_d_a_num_regex, cleaned_docket_number)
    if scotus_a_m:
        year, serial = scotus_a_m.groups()
        return f"{year}A{int(serial):05d}"

    return ""


def make_path(root: str, filename: str) -> str:
    """Make a simple path for uploaded files.

    Start with the `root` node, and use the current date as the subdirectories.
    """
    d = now()
    return str(
        Path(root) / f"{d.year}" / f"{d.month:02d}" / f"{d.day:02d}" / filename
    )


def _make_llm_file_path(root: str, instance: Model, filename: str) -> str:
    """Make a file path for LLM related uploads.

    Falls back to uuid4 when instance.pk is None (unsaved instance)

    Args:
        root: The root directory for the file path.
        instance: The model instance.
        filename: The original filename.

    Returns:
        The generated file path.
    """
    ext = Path(filename).suffix
    name = instance.pk or uuid4().hex
    return make_path(root, f"{name}{ext}")


make_llm_task_input_file_path: partial[str] = partial(
    _make_llm_file_path, "llm-tasks"
)
make_llm_request_response_file_path: partial[str] = partial(
    _make_llm_file_path, "llm-requests"
)
make_llm_task_response_file_path: partial[str] = partial(
    _make_llm_file_path, "llm-tasks/responses"
)


def make_lasc_path(instance: LASCJSON, filename: str) -> str:
    """Make a simple path for uploaded files.

    Start with the `root` node, and use the current date as the subdirectories.
    """
    return str(
        Path("lasc-data") / instance.sha1[0:2] / f"{instance.sha1[2:]}.json"
    )


def make_recap_path(instance: Docket, filename: str) -> str:
    """Make a path to a good location on the local system for RECAP files.

    This dumps them all into the same directory, which seems to be OK, at least
    so far.
    """
    return f"recap/{get_valid_filename(filename)}"


def base_recap_path(
    instance: RECAPDocument, filename: str, base_dir: str
) -> str:
    """Make a filepath, accepting an extra parameter for the base directory.

    Mirrors technique used by original RECAP server to upload PDFs to IA.
    """
    return str(
        Path(base_dir)
        / get_bucket_name(
            instance.docket_entry.docket.court_id,
            instance.docket_entry.docket.pacer_case_id,
        )
        / filename
    )


class SupportsPdfPath(Protocol):
    """A model that knows where its own PDFs live.

    Most implementors get this by subclassing `AbstractPDF`, but not all do --
    `ScotusDocketMetadata` stores a PDF on a model that is not itself a
    document -- so the contract is a Protocol rather than the base class.
    """

    def get_pdf_path(self, filename: str, thumbs: bool = False) -> str:
        """Get the storage path for a PDF, or for its thumbnail if ``thumbs`` is set."""
        ...


def make_pdf_path(
    instance: SupportsPdfPath, filename: str, thumbs: bool = False
) -> str:
    """`upload_to` callback for PDF `FileField`s.

    Existing migrations reference this function by its dotted path, so it must
    remain importable from here even though the path logic itself now lives on
    each model's `get_pdf_path`.
    """
    return instance.get_pdf_path(filename, thumbs=thumbs)


def make_json_path(instance: Model, filename: str) -> str:
    """`upload_to` callback for JSON files, dated under ``json-data``."""
    # As additional types are needed, this will need to mirror the format of
    # make_pdf_path, by doing type checking.
    return make_path("json-data", filename)


def make_lasc_json_path(instance: LASCJSON, filename: str) -> str:
    """`upload_to` callback for LASC JSON files."""
    # As additional types are needed, this will need to mirror the format of
    # make_pdf_path, by doing type checking.
    return make_lasc_path(instance, filename)


def make_pdf_thumb_path(instance: SupportsPdfPath, filename: str) -> str:
    """`upload_to` callback for PDF thumbnails."""
    return make_pdf_path(instance, filename, thumbs=True)


def make_upload_path(
    instance: Audio | Opinion | OpinionCluster, filename: str
) -> str:
    """Return a string like pdf/2010/08/13/foo_v._var.pdf.

    This function requires that when you save an item you provide an attribute
    called file_with_date on the object. That date will be used to place the
    item in the correct location on disk.
    """
    if hasattr(instance, "file_with_date"):
        d = instance.file_with_date
    else:
        from cl.audio.models import Audio
        from cl.search.models import Opinion, OpinionCluster

        if isinstance(instance, Audio):
            d = instance.docket.date_argued
            if d is None:
                raise TypeError(
                    "Cannot save audio with null docket.date_argued and no file_with_date attribute"
                )
        elif isinstance(instance, Opinion):
            d = instance.cluster.date_filed
        elif isinstance(instance, OpinionCluster):
            d = instance.date_filed
        else:
            raise TypeError(
                f"{instance.__class__!r} is not supported by make_upload_path without a file_with_date attribute"
            )

    return f"{filename.split('.')[-1]}/{d.year}/{d.month:02d}/{d.day:02d}/{get_valid_filename(filename)}"


def validate_partial_date[M: Model](
    instance: M, fields: Iterable[str]
) -> None:
    """Ensure that partial dates make sense.

    Validates that:
     - Both granularity and date field are either completed or empty (one cannot
       be completed if the other is not).
     - If a partial date, the day/month is/are set to 01.
    """
    from cl.people_db.models import GRANULARITY_MONTH, GRANULARITY_YEAR

    for field in fields:
        d = getattr(instance, f"date_{field}")
        granularity = getattr(instance, f"date_granularity_{field}")

        if any([d, granularity]) and not all([d, granularity]):
            raise ValidationError(
                {
                    f"date_{field}": "Date and granularity must both be complete "
                    f"or blank. Hint: The values are: date: {d}, "
                    f"granularity: {granularity}"
                }
            )

        # If a partial date, are days/month set to 1?
        bad_date = False
        if granularity == GRANULARITY_YEAR:
            if d.month != 1 and d.day != 1:
                bad_date = True
        if granularity == GRANULARITY_MONTH:
            if d.day != 1:
                bad_date = True
        if bad_date:
            raise ValidationError(
                {
                    f"date_{field}": "Granularity was set as partial, but date "
                    "appears to include month/day other than 1."
                }
            )


def validate_is_not_alias[M: Model](
    instance: M, fields: Iterable[str]
) -> None:
    """Ensure that an alias to an object is not being used instead of the object itself.

    Requires that the object have an is_alias property or attribute.
    """
    for field in fields:
        referenced_object = getattr(instance, field)
        if referenced_object is not None and referenced_object.is_alias:
            raise ValidationError(
                {
                    field: f'Cannot set "{field}" field to an alias of a "{type(referenced_object).__name__}". Hint: '
                    f'"{referenced_object}" is an alias of "{referenced_object.is_alias_of}"'
                }
            )


def validate_has_full_name(instance: Any) -> None:
    """This ensures that blank values are not passed to the first and last name fields. Normally this can be done by the DB layer, but people could still pass blank strings through, and this blocks even that."""
    if not all([instance.name_first, instance.name_last]):
        raise ValidationError("Both first and last names are required.")


def validate_nomination_fields_ok(instance: Any) -> None:
    """Validate the following date rules.

    - date_nominated and date_elected cannot both have values
    - if nominated, then date_elected not complete and vice versa.
    """
    if instance.date_nominated and instance.date_elected:
        raise ValidationError(
            "Cannot have both a date nominated and a date elected."
        )

    if instance.how_selected:
        selection_type_group = instance.SELECTION_METHOD_GROUPS[
            instance.how_selected
        ]
        if selection_type_group == "Election" and instance.date_nominated:
            raise ValidationError(
                "Cannot have a nomination date for a position with how_selected of "
                f"{instance.get_how_selected_display()}"
            )
        if selection_type_group == "Appointment" and instance.date_elected:
            raise ValidationError(
                "Cannot have an election date for a position with how_selected of "
                f"{instance.get_how_selected_display()}"
            )


def validate_supervisor(instance: Any) -> None:
    """Ensure that the supervisor field makes sense.

    - Supervisors can only be judges.
    - Supervisor field can only be completed when the position is that of a
      clerk.
    """
    sup = instance.supervisor
    if sup:
        if not sup.is_judge:
            raise ValidationError(
                {
                    "supervisor": "The supervisor field can only be set to a "
                    f"judge, but '{sup.name_full}' does not appear to have ever "
                    "been a judge."
                }
            )

    if sup and not instance.is_clerkship:
        raise ValidationError(
            f"You have configured a supervisor for this field ('{sup.name_full}'), but it "
            f"the position_type is not a clerkship. Instead it's: '{instance.position_type}'"
        )


def validate_all_or_none(instance: Any, fields: Sequence[str]) -> None:
    """Ensure that all fields are complete or that none are complete."""
    num_fields = len(fields)
    completed_fields = sum(
        1 for f in fields if getattr(instance, f) or getattr(instance, f) == 0
    )
    all_complete = completed_fields == num_fields
    none_complete = completed_fields == 0
    if not any([all_complete, none_complete]):
        raise ValidationError(
            "{} of the following fields are complete, but either all of them need to be, or none of them need to be: {}".format(
                completed_fields, ", ".join(fields)
            )
        )


def validate_exactly_n(instance: Any, n: int, fields: Iterable[str]) -> None:
    """Ensure that exactly n of the fields has a value."""
    completed_fields = sum(1 for f in fields if getattr(instance, f))
    if completed_fields != n:
        raise ValidationError(
            "Exactly {} of the following fields can be completed (currently "
            "{} are): {}".format(n, completed_fields, ", ".join(fields))
        )


def validate_at_most_n(instance: Any, n: int, fields: Iterable[str]) -> None:
    """Ensure that at most n fields are complete."""
    completed_fields = sum(1 for f in fields if getattr(instance, f))
    if completed_fields > n:
        raise ValidationError(
            "Exactly {} of the following fields can be completed (currently "
            "{} are): {}".format(n, completed_fields, ", ".join(fields))
        )


def validate_not_all(instance: Any, fields: Sequence[str]) -> None:
    """Make sure that all of the passed fields are not complete."""
    num_fields = len(fields)
    num_completed_fields = sum(1 for f in fields if getattr(instance, f))
    if num_completed_fields == num_fields:
        # They're all completed. Boo!
        raise ValidationError(
            f"All of the following fields cannot be completed: {', '.join(fields)}"
        )


def make_choices_group_lookup[K, V](
    c: Iterable[tuple[K, V | list[Sequence[K]] | tuple[Sequence[K]]]],
) -> dict[K, K | V]:
    """Invert a choices variable in a model to get the group name for a tuple."""
    d: dict[K, K | V] = {}
    for choice, value in c:
        if isinstance(value, (list | tuple)):
            for t in value:
                d[t[0]] = choice
        else:
            d[choice] = value
    return d


def invert_choices_group_lookup[K, V](c: Iterable[tuple[K, V]]) -> dict[V, K]:
    """Invert a choices variable in a model to get the key from the value.

    (key:, 'value') -> {'value': key}.
    """
    return {value: choice for choice, value in c}


def choices_to_csv[M: Model](obj: M, field_name: str) -> SafeString:
    """Produce a CSV of possible choices for a field on an object.

    Args:
        obj: The object type you want to inspect
        field_name: The field on the object you want to get the choices for

    Returns:
        s: A comma-separated list of possible values for the field
    """
    field = obj._meta.get_field(field_name)
    if not isinstance(field, Field):
        raise TypeError(f"{field_name} is not a concrete field")
    # Get the second value in the choices tuple
    choice_values = [t for s, t in field.flatchoices]
    return oxford_join(choice_values, conjunction="or", separator=";")


def linkify_orig_docket_number(agency: str, og_docket_number: str) -> str:
    """Make an originating docket number for an appellate case into a link (MVP version).

    **NOTE: These links are presented to users and should be subject to strict security checks.**

    For example, each regex should be carefully written so it accepts only the narrowest of
    matches. The risk is that:

      - Mallory uploads a bad document via the RECAP APIs (these are open APIs).
      - The code here parses that upload in a way to create a redirect on the federalregister.gov
        website.
      - federalregister.gov has an open redirect vulnerability (these are common).
      - The user clicks a link on our site that goes to federalregister.gov, which redirects the
        user to evilsite.com (b/c evilsite.com got through our checks here).
      - The user is tricked on that site into doing something bad.

    This is all quite unlikely, but we can ensure it doesn't happen by being strict about
    the inputs our regular expressions capture.

    Args:
        agency: The administrative agency the case originated from
        og_docket_number: The docket number where the case was originally heard.

    Returns:
        A linkified version of the docket number for the user to click on, or the original if no link can be made.
    """
    # Simple pattern for Federal Register citations
    fr_match = re.search(
        r"(\d{1,3})\s*(?:FR|Fed\.?\s*Reg\.?)\s*(\d{1,6}(?:,\d{3})*)",
        og_docket_number,
    )

    if fr_match:
        volume, page = fr_match.groups()
        return f"https://www.federalregister.gov/citation/{volume}-FR-{page}"

    # NLRB pattern
    if agency == "National Labor Relations Board":
        match = re.match(
            r"^(?:NLRB-)?(\d{1,2})-?([A-Z]{2})-?(\d{1,6})$", og_docket_number
        )
        if match:
            region, case_type, number = match.groups()
            formatted_number = (
                f"{region.zfill(2)}-{case_type}-{number.zfill(6)}"
            )
            return f"https://www.nlrb.gov/case/{formatted_number}"

    # US Tax Court pattern
    if any(x in agency for x in ("Tax", "Internal Revenue")):
        match = re.match(
            r"^(?:USTC-)?(\d{1,5})-(\d{2})([A-Z])?$", og_docket_number
        )
        if match:
            number, year, letter_suffix = match.groups()
            formatted_number = f"{number.zfill(5)}-{year}"
            if letter_suffix:
                formatted_number += letter_suffix
            return (
                f"https://dawson.ustaxcourt.gov/case-detail/{formatted_number}"
            )

    # EPA non-Federal Register pattern
    if "Environmental Protection" in agency:
        match = re.match(
            r"^EPA-(HQ|R\d{2})-[A-Z]{2,5}-\d{4}-\d{4}$", og_docket_number
        )
        if match:
            return f"https://www.regulations.gov/docket/{match.group(0)}"

    """Add other agencies as feasible. Note that the Federal Register link should cover multiple agencies.
    """
    # If no match is found, return empty str
    return ""


class CSVExportMixin:
    """Export model rows to CSV.

    Subclasses list their fields in csv_columns, or override get_csv_columns
    and get_column_function.
    """

    # The fields exported to CSV, in order.
    csv_columns: list[str] = []

    def get_csv_columns(self, get_column_name: bool = False) -> list[str]:
        """Get list of column names required in a csv file.

        If get column name is True. It will add class name to attribute.

        Args:
            get_column_name: bool. Whether add class name to attr name

        Returns:
            list of attrs of class to get into csv file
        """
        if not self.csv_columns:
            raise NotImplementedError(
                "Subclass must set csv_columns or implement get_csv_columns"
            )
        columns = list(self.csv_columns)
        if get_column_name:
            columns = [self.add_class_name(col) for col in columns]
        return columns

    def get_column_function(self) -> dict[str, Callable[[str], str]]:
        """Get dict of attrs: function to apply on field value if it needs to be pre-processed before being add to csv.

        returns: dict -- > {attr1: function}
        """
        if not self.csv_columns:
            raise NotImplementedError(
                "Subclass must set csv_columns or implement get_column_function"
            )
        return {}

    def to_csv_row(self) -> list[str]:
        """Get fields in model based on attrs column names.

        Apply function to attr value if required. Return list of modified
        values for csv row.
        """
        row = []
        functions = self.get_column_function()
        columns = self.get_csv_columns(get_column_name=False)
        for field in columns:
            attr = getattr(self, field)
            if not attr:
                attr = ""
            function = functions.get(field)
            if function:
                attr = function(field)
            row.append(attr)
        return row

    def add_class_name(self, attribute_name: str) -> str:
        """Prefix an attribute name with the lowercased class name and an underscore."""
        return f"{self.__class__.__name__.lower()}_{attribute_name}"


@cache
def auto_now_fields(model: type[Model]) -> tuple[str, ...]:
    """Collect the names of a model's `auto_now` fields (e.g. `date_modified`).

    Args:
        model: The model to inspect.

    Returns:
        The names of every concrete `auto_now` field on the model.
    """
    return tuple(
        f.name
        for f in model._meta.concrete_fields
        if getattr(f, "auto_now", False)
    )


@cache
def file_fields(model: type[Model]) -> tuple[str, ...]:
    """Collect the names of a model's `FileField`s (e.g. `filepath_local`).

    Args:
        model: The model to inspect.

    Returns:
        The names of every `FileField` on the model.
    """
    return tuple(
        f.name for f in model._meta.get_fields() if isinstance(f, FileField)
    )
