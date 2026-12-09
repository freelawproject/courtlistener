"""Mergers for scraped California dockets."""

import logging
from collections.abc import Sequence
from datetime import date

import courts_db
from juriscraper.state.california.appellatecases_courtinfo_ca_gov import (
    CaAppTrialCourtInfo,
)
from juriscraper.state.california.appellatecases_courtinfo_ca_gov.models import (
    CaAppCoaCaseLink,
    CaAppTrialCourtRef,
)
from juriscraper.state.docket import DocketTransfer
from pydantic import BaseModel

from cl.corpus_importer.state.california.scrape import (
    BaseCAScrapeDocket,
    CAScrapeCoADocket,
    CAScrapeDocketEntry,
    CAScrapeDocument,
    CAScrapeParty,
    CAScrapeRepresentative,
    CAScrapeSCDocket,
)
from cl.corpus_importer.state.common.case_transfer import (
    CaseTransferMerger,
    CaseTransferRelation,
    inbound_transfers,
)
from cl.corpus_importer.state.common.docket import (
    DocketEntryRelation,
    DocketMerger,
    PartyRelation,
)
from cl.corpus_importer.state.common.docket_entry import (
    DocketEntryMerger,
    DocumentMerger,
)
from cl.corpus_importer.state.common.party import (
    PartyMerger,
    PartyTypeMerger,
    RoleMerger,
)
from cl.corpus_importer.state.merger import (
    Fn,
    Merger,
    OneToOneRelation,
    RelatedParams,
    Scrape,
)
from cl.corpus_importer.state.utils import date_last_filing
from cl.people_db.models import Party
from cl.search.models import (
    CaliforniaDocketEntry,
    CaseTransfer,
    OriginatingCourtInformation,
    TrialCourtData,
)
from cl.search.state.california.models import CaliforniaDocument

logger = logging.getLogger(__name__)


def _none_to_empty_str(v: str | None) -> str:
    return v or ""


class CASCScrapeOCI(BaseModel):
    """Scraped OCI for CA SC."""

    link: CaAppCoaCaseLink
    disposition: str | None
    disposition_date: date | None


# pyrefly:ignore[bad-specialization]
class CAPartyMerger(PartyMerger[CAScrapeParty, RelatedParams[None]]):
    """Merger for California parties."""


class CARoleMerger(RoleMerger[CAScrapeRepresentative, RelatedParams[None]]):
    """Merger for California party representatives."""


# pyrefly:ignore[bad-specialization]
class CAPartyTypeMerger(PartyTypeMerger[CAScrapeParty, RelatedParams[None]]):
    """Merger for California party types."""


class CADocumentMerger(
    DocumentMerger[CAScrapeDocument, RelatedParams[None], CaliforniaDocument]
):
    """Merger for California documents."""


class CADocketEntryMerger(
    DocketEntryMerger[
        CAScrapeDocketEntry, RelatedParams[None], CaliforniaDocketEntry
    ]
):
    """Merger for California docket entries."""


class CACaseTransferMerger(
    CaseTransferMerger[DocketTransfer, RelatedParams[None]]
):
    """Merger for California case transfers."""


class CACoAOriginatingCourtInformationMerger(
    Merger[
        CaAppTrialCourtInfo, RelatedParams[None], OriginatingCourtInformation
    ]
):
    """Merger for California originating court information in CoA cases."""

    docket_number: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtInfo).trial_court_case_number
    )
    docket_number_raw: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtInfo).trial_court_case_number
    )
    ordering_judge_str: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtInfo).trial_court_judge
    )
    date_judgement: date | None = Scrape(CaAppTrialCourtInfo).judgment_date


class CASCOriginatingCourtInformationMerger(
    Merger[CASCScrapeOCI, RelatedParams[None], OriginatingCourtInformation]
):
    """Merger for California originating court information in SC cases."""

    docket_number: str = Fn(_none_to_empty_str)(
        Scrape(CASCScrapeOCI).link.docket_number
    )
    docket_number_raw: str = Fn(_none_to_empty_str)(
        Scrape(CASCScrapeOCI).link.docket_number
    )
    date_judgement: date | None = Scrape(CASCScrapeOCI).disposition_date


def _find_court_id(name: str | None) -> str | None:
    if name is None:
        return None
    matches = courts_db.find_court_ids_by_name(
        name,
        bankruptcy=False,
        location=None,
        allow_partial_matches=False,
    )
    if len(matches) == 0:
        logger.error("No matches found for court name %r", name)
        return None
    if len(matches) > 1:
        logger.error(
            "Multiple (%d) matches found for court name %r", len(matches), name
        )
        return None
    return matches[0]


class CASCTrialCourtDataMerger(
    Merger[CaAppTrialCourtRef, RelatedParams[None], TrialCourtData]
):
    """Merger for California trial court data in SC cases."""

    docket_number_trial: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtRef).case_number
    )
    docket_number_raw_trial: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtRef).case_number
    )
    court_name: str = Fn(_none_to_empty_str)(Scrape(CaAppTrialCourtRef).name)
    court_id: str | None = Fn(_find_court_id)(Scrape(CaAppTrialCourtRef).name)


def _ca_transfers(
    docket_data: BaseCAScrapeDocket, params: None
) -> list[DocketTransfer]:
    """Filter a case's transfers to inbound only.

    Args:
        docket_data: The scraped California case.
        params: Unused.

    Returns:
        The transfers to merge.
    """
    return inbound_transfers(docket_data, params)


class BaseCADocketMerger[DocketT: BaseCAScrapeDocket](
    DocketMerger[DocketT, None], abstract=True
):
    """Base for CA docket mergers."""

    court_id: str = Scrape(BaseCAScrapeDocket).court_id
    date_filed: date | None = Scrape(BaseCAScrapeDocket).date_filed
    date_last_filing: date | None = Fn(date_last_filing)(
        Scrape(BaseCAScrapeDocket)
    )
    date_argued: date | None = Scrape(BaseCAScrapeDocket).date_argued
    # TODO: Dispositions, citation, and cross-referenced cases

    parties: Sequence[Party] = PartyRelation(
        CAPartyMerger, party_type=CAPartyTypeMerger
    )

    california_docket_entries: list[CaliforniaDocketEntry] = (
        DocketEntryRelation(CADocketEntryMerger)
    )

    case_transfer_destination_docket: list[CaseTransfer] = (
        CaseTransferRelation(CACaseTransferMerger, _ca_transfers)
    )


class CACoADocketMerger(BaseCADocketMerger[CAScrapeCoADocket]):
    """Merging definition for CA appellate dockets."""

    date_terminated: date | None = Scrape(CAScrapeCoADocket).date_terminated
    originating_court_information: OriginatingCourtInformation = (
        OneToOneRelation(
            CACoAOriginatingCourtInformationMerger,
            Scrape(CAScrapeCoADocket).trial_court_info,
        )
    )


def _sc_tcd(
    docket: CAScrapeSCDocket,
) -> CaAppTrialCourtRef | None:
    if (lower_court_info := docket.lower_court_info) is None:
        return None

    if len(lower_court_info.trial_courts) == 0:
        return None

    tcs = sorted(
        lower_court_info.trial_courts,
        key=lambda tc: (tc.case_number or "", tc.name or ""),
    )
    leads = [tc for tc in tcs if tc.is_lead]

    if len(leads) == 0:
        logger.warning(
            "No trial court case marked as lead for %r. Using first.",
            docket.docket_number,
        )
        return tcs[0]

    if len(leads) > 1:
        logger.warning(
            "Multiple (%d) trial court cases marked as lead for %r. Using first.",
            len(leads),
            docket.docket_number,
        )

    return leads[0]


def _sc_oci(
    docket: CAScrapeSCDocket,
) -> CASCScrapeOCI | None:
    if (lower_court_info := docket.lower_court_info) is None:
        return None

    if len(lower_court_info.coa_cases) == 0:
        return None

    tcs = sorted(
        lower_court_info.coa_cases,
        key=lambda tc: (tc.docket_number or "", tc.district_division or ""),
    )
    leads = [tc for tc in tcs if tc.is_lead]

    if len(leads) == 0:
        logger.warning(
            "No CoA case marked as lead for %r. Using first.",
            docket.docket_number,
        )
        return CASCScrapeOCI(
            link=tcs[0],
            disposition=lower_court_info.coa_disposition,
            disposition_date=lower_court_info.coa_disposition_date,
        )

    if len(leads) > 1:
        logger.warning(
            "Multiple (%d) CoA cases marked as lead for %r. Using first.",
            len(leads),
            docket.docket_number,
        )

    return CASCScrapeOCI(
        link=tcs[0],
        disposition=lower_court_info.coa_disposition,
        disposition_date=lower_court_info.coa_disposition_date,
    )


class CASCDocketMerger(BaseCADocketMerger[CAScrapeSCDocket]):
    """Merging definition for CA SC dockets."""

    cause: str = Fn(_none_to_empty_str)(Scrape(CAScrapeSCDocket).issues)
    trial_court_data: TrialCourtData = OneToOneRelation(
        CASCTrialCourtDataMerger,
        Fn(_sc_tcd)(Scrape(CAScrapeSCDocket)),
    )
    originating_court_information: OriginatingCourtInformation = (
        OneToOneRelation(
            CASCOriginatingCourtInformationMerger,
            Fn(_sc_oci)(Scrape(CAScrapeSCDocket)),
        )
    )
