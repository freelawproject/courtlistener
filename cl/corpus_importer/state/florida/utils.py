"""Florida court ID mappings and docket number helpers."""

import logging
import re

from juriscraper.state.florida.courts import FloridaCourtID

from cl.lib.string_utils import normalize_dashes

logger = logging.getLogger(__name__)

FL_APPELLATE_COURT_ID: str = "fladistctapp"

FLORIDA_COURT_ID_MAP: dict[str, str] = {
    FloridaCourtID.SUPREME_COURT.value: "fla",
    FloridaCourtID.FIRST_COA.value: "fladistctapp1",
    FloridaCourtID.SECOND_COA.value: "fladistctapp2",
    FloridaCourtID.THIRD_COA.value: "fladistctapp3",
    FloridaCourtID.FOURTH_COA.value: "fladistctapp4",
    FloridaCourtID.FIFTH_COA.value: "fladistctapp5",
    FloridaCourtID.SIXTH_COA.value: "fladistctapp6",
}

# Non-comprehensive list of court IDs that can be handled by Florida make_docket_number_core
FLORIDA_COURT_IDS: set[str] = set(FLORIDA_COURT_ID_MAP.values()) | {
    FL_APPELLATE_COURT_ID
}


def is_florida_court(court_id: str) -> bool:
    """Check if the given `court_id` belongs to a Florida state court.

    Args:
        court_id: The court ID to check.

    Returns:
        Whether the ID belongs to a Florida state court.
    """
    return court_id in FLORIDA_COURT_IDS


# Courts that can be the far side of a case transfer. Juriscraper aggregates
# Florida's circuit and county courts into single court IDs, so they map to
# CourtListener's aggregate courts. Administrative agencies, the Office of
# the Judges of Compensation Claims, and federal courts have no usable
# CourtListener mapping.
FLORIDA_TRANSFER_COURT_ID_MAP: dict[str, str] = FLORIDA_COURT_ID_MAP | {
    FloridaCourtID.CIRCUIT.value: "flacirct",
    FloridaCourtID.COUNTY.value: "flactyct",
    FloridaCourtID.DOAH.value: "fladivadminhrg",
}


# <Year>-<Case number>. Older opinions print a two-digit year and no leading
# zeros, e.g. "21-284" for "2021-0284". A four-digit year keeps its minimum
# of four digits, so a number cut short isn't read as another case.
_YEAR_AND_CASE_NUMBER = r"(\d{4}-\d{4,5}|\d{2}-\d{1,5})"
# <District>D<Year>-<Case number>
FLORIDA_APPELLATE_DN_RE = re.compile(rf"([1-6]D){_YEAR_AND_CASE_NUMBER}")
# SC<Year>-<Case number>
FLORIDA_SUPREME_DN_RE = re.compile(rf"(SC){_YEAR_AND_CASE_NUMBER}")

# Florida's oldest case numbers have the year 1960, so a two-digit year from
# 60 on is in the 1900s
FLORIDA_FIRST_DN_YEAR = 60


def _make_current_format_core(prefix: str, year_and_case_number: str) -> str:
    """Build the core that a docket number has in the current format.

    Args:
        prefix: The court prefix, e.g. "SC" or "4D".
        year_and_case_number: The year, with two or four digits, a dash and
            the case number within the year.

    Returns:
        The core, e.g. "4d20210284" for "4D" and "21-284".
    """
    year, case_number = year_and_case_number.split("-")
    if len(year) == 2:
        century = "19" if int(year) >= FLORIDA_FIRST_DN_YEAR else "20"
        year = century + year
    return f"{prefix}{year}{int(case_number):04d}".lower()


def make_docket_number_core(
    docket_number: str,
    /,
    court_id: str = FLORIDA_COURT_ID_MAP[FloridaCourtID.SUPREME_COURT.value],
) -> str:
    """Normalize Florida docket numbers.

    The `court_id` parameter helps determine what format to force.

    Older formats get the core of the current format, e.g. "4D21-284" and
    "4D2021-0284" both become "4d20210284". A number without the "SC" or
    district prefix has no core, since it doesn't say which court it is from.

    Args:
        docket_number: The docket number to normalize.
        court_id: The court ID of the docket. Defaults to the Supreme Court.

    Returns:
        The normalized Florida docket number, or an empty string if none is
        found.
    """
    if not is_florida_court(court_id):
        logger.error(
            "Cannot make Florida DN core from non-Florida court %s", court_id
        )
        return ""
    dn_clean = docket_number.strip().upper()
    if not dn_clean:
        return ""
    dn_clean = normalize_dashes(dn_clean)

    if court_id == FLORIDA_COURT_ID_MAP[FloridaCourtID.SUPREME_COURT.value]:
        pattern = FLORIDA_SUPREME_DN_RE
    elif court_id.startswith("fladistctapp"):
        pattern = FLORIDA_APPELLATE_DN_RE
    else:
        logger.error("Unsupported Florida court ID: %s", court_id)
        return ""

    # A set, since a case can be printed in both formats
    cores = sorted(
        {
            _make_current_format_core(*match)
            for match in pattern.findall(dn_clean)
        }
    )

    if not cores:
        # Not an error: reporters print numbers without the district
        logger.warning(
            "Unable to find valid Florida DN for court %s in string %s",
            court_id,
            docket_number,
        )
        return ""

    if len(cores) > 1:
        logger.warning(
            "Found multiple Florida DNs for court %s in string %s. Using %s",
            court_id,
            docket_number,
            cores[0],
        )
    return cores[0]
