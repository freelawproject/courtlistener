"""California court ID mappings and docket number helpers."""

import logging
import re
from enum import StrEnum
from typing import Literal, TypeGuard

from juriscraper.state.california.appellatecases_courtinfo_ca_gov.models import (
    CaCourtID,
)

from cl.lib.model_helpers import (
    make_docket_number_core as make_docket_number_core_global,
)
from cl.lib.string_utils import normalize_dashes

logger = logging.getLogger(__name__)


class CACourtID(StrEnum):
    """Enumerated values of California appellate and supreme court IDs."""

    SUPREME_COURT = CaCourtID.SUPREME_COURT
    SC_APP_DIV = "calappdeptsuper"
    COA = "calctapp"
    FIRST_COA = CaCourtID.FIRST_COA
    SECOND_COA = CaCourtID.SECOND_COA
    THIRD_COA = CaCourtID.THIRD_COA
    FOURTH_COA_DIV1 = CaCourtID.FOURTH_COA_DIV_1
    FOURTH_COA_DIV2 = CaCourtID.FOURTH_COA_DIV_2
    FOURTH_COA_DIV3 = CaCourtID.FOURTH_COA_DIV_3
    FIFTH_COA = CaCourtID.FIFTH_COA
    SIXTH_COA = CaCourtID.SIXTH_COA
    SUPER = "calsuperct"
    MUNICIPAL = "calmunct"


type CACoACourtID = Literal[
    CACourtID.COA,
    CACourtID.FIRST_COA,
    CACourtID.SECOND_COA,
    CACourtID.THIRD_COA,
    CACourtID.FOURTH_COA_DIV1,
    CACourtID.FOURTH_COA_DIV2,
    CACourtID.FOURTH_COA_DIV3,
    CACourtID.FIFTH_COA,
    CACourtID.SIXTH_COA,
]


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
    CACourtID.SUPREME_COURT: re.compile(r"\bS\d{6}\b", re.I),
    CACourtID.FIRST_COA: re.compile(r"\bA\d{6}\b", re.I),
    CACourtID.SECOND_COA: re.compile(r"\bB\d{6}\b", re.I),
    CACourtID.THIRD_COA: re.compile(r"\bC\d{6}\b", re.I),
    CACourtID.FOURTH_COA_DIV1: re.compile(r"\bD\d{6}\b", re.I),
    CACourtID.FOURTH_COA_DIV2: re.compile(r"\bE\d{6}\b", re.I),
    CACourtID.FOURTH_COA_DIV3: re.compile(r"\bG\d{6}\b", re.I),
    CACourtID.FIFTH_COA: re.compile(r"\bF\d{6}\b", re.I),
    CACourtID.SIXTH_COA: re.compile(r"\bH\d{6}\b", re.I),
    CACourtID.COA: re.compile(r"\b[A-HS]\d{6}\b", re.I),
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


COUNTY_COURT_NAME = re.compile(
    r"(?P<county>.+?)(?: County)? (?P<kind>Superior|Municipal|Juvenile) Court\b"
)
"""A county trial court as California prints it, ignoring the branch that may follow."""


def court_id_from_docket_number(docket_number: str) -> CACourtID:
    """Extracts the court ID from a California docket number.

    Returns:
        The court ID.

    Raises:
        KeyError: If the first character of the docket number is not one of S or A-H.
    """
    return _CA_DN_PREFIXES[docket_number[0].upper()]
