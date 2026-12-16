"""California court ID mappings and docket number helpers."""

import logging
import re
from enum import StrEnum
from typing import TypeGuard

from cl.lib.model_helpers import (
    make_docket_number_core as make_docket_number_core_global,
)
from cl.lib.string_utils import normalize_dashes

logger = logging.getLogger(__name__)


class CACourtID(StrEnum):
    """Enumerated values of California appellate and supreme court IDs."""

    SUPREME_COURT = "cal"
    SC_APP_DIV = "calappdeptsuper"
    COA = "calctapp"
    FIRST_COA = "calctapp1d"
    SECOND_COA = "calctapp2d"
    THIRD_COA = "calctapp3d"
    FOURTH_COA_DIV1 = "calctapp4d1"
    FOURTH_COA_DIV2 = "calctapp4d2"
    FOURTH_COA_DIV3 = "calctapp4d3"
    FIFTH_COA = "calctapp5d"
    SIXTH_COA = "calctapp6d"
    SUPER = "calsuperct"
    MUNICIPAL = "calmunct"


CA_COURT_ID_MAP: dict[str, CACourtID] = {
    "cal": CACourtID.SUPREME_COURT,
    "calctapp_1st": CACourtID.FIRST_COA,
    "calctapp_2nd": CACourtID.SECOND_COA,
    "calctapp_3rd": CACourtID.THIRD_COA,
    "calctapp_4th_div1": CACourtID.FOURTH_COA_DIV1,
    "calctapp_4th_div2": CACourtID.FOURTH_COA_DIV2,
    "calctapp_4th_div3": CACourtID.FOURTH_COA_DIV3,
    "calctapp_5th": CACourtID.FIFTH_COA,
    "calctapp_6th": CACourtID.SIXTH_COA,
}

_CA_DN_PREFIXES: dict[str, CACourtID] = {
    "S": CACourtID.SUPREME_COURT,
    "A": CACourtID.FIRST_COA,
    "B": CACourtID.SECOND_COA,
    "C": CACourtID.THIRD_COA,
    "D": CACourtID.FOURTH_COA_DIV1,
    "E": CACourtID.FOURTH_COA_DIV2,
    "G": CACourtID.FOURTH_COA_DIV3,
    "F": CACourtID.FIFTH_COA,
    "H": CACourtID.SIXTH_COA,
}

_CA_DN_PATTERNS: dict[CACourtID, re.Pattern] = {
    CACourtID.SUPREME_COURT: re.compile(r"S\d{6}", re.I),
    CACourtID.FIRST_COA: re.compile(r"A\d{6}", re.I),
    CACourtID.SECOND_COA: re.compile(r"B\d{6}", re.I),
    CACourtID.THIRD_COA: re.compile(r"C\d{6}", re.I),
    CACourtID.FOURTH_COA_DIV1: re.compile(r"D\d{6}", re.I),
    CACourtID.FOURTH_COA_DIV2: re.compile(r"E\d{6}", re.I),
    CACourtID.FOURTH_COA_DIV3: re.compile(r"G\d{6}", re.I),
    CACourtID.FIFTH_COA: re.compile(r"F\d{6}", re.I),
    CACourtID.SIXTH_COA: re.compile(r"H\d{6}", re.I),
    CACourtID.COA: re.compile(r"[A-HS]\d{6}", re.I),
}


def is_california_court(court_id: str) -> TypeGuard[CACourtID]:
    """Check if the given `court_id` belongs to a California state court.

    Args:
        court_id: The court ID to check.

    Returns:
        Whether the ID belongs to a California state court.
    """
    return court_id in CACourtID


def make_docket_number_core(
    docket_number: str,
    /,
    court_id: CACourtID = CACourtID.SUPREME_COURT,
) -> str:
    """Normalize California docket numbers.

    The `court_id` parameter helps determine what format to force.

    Args:
        docket_number: The docket number to normalize.
        court_id: The court ID of the docket. Defaults to the Supreme Court.

    Returns:
        The normalized California docket number.
    """
    if not is_california_court(court_id):
        logger.error(
            "Cannot make California DN core from non-California court %s",
            court_id,
        )
        return ""
    if court_id not in _CA_DN_PATTERNS:
        logger.warning(
            "California court %s is not specifically supported. Falling back to global cl.lib.model_helpers.make_docket_number_core",
            court_id,
        )
        return make_docket_number_core_global(docket_number)

    dn_clean = docket_number.strip().upper()
    if not dn_clean:
        return ""
    dn_clean = normalize_dashes(dn_clean)

    matches = _CA_DN_PATTERNS[court_id].findall(dn_clean)

    if not matches:
        logger.error(
            "Unable to find valid California DN for court %s in string %r",
            court_id,
            docket_number,
        )
        return ""

    if len(matches) > 1:
        matches.sort()
        logger.warning(
            "Found multiple California DNs for court %s in string %r. Using %r",
            court_id,
            docket_number,
            matches[0],
        )

    not_alphanum_regex = re.compile(r"[^a-z0-9]")
    return not_alphanum_regex.sub("", matches[0].lower())


def court_id_from_docket_number(docket_number: str) -> CACourtID:
    """Extracts the court ID from a California docket number.

    Returns:
        The court ID.

    Raises:
        KeyError: If the first character of the docket number is not one of S or A-H.
    """
    return _CA_DN_PREFIXES[docket_number[0].upper()]
