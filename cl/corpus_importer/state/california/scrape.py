"""Normalized scrape models for California."""

import itertools
import logging
from datetime import date

import courts_db
from juriscraper.state.california.appellatecases_courtinfo_ca_gov import (
    CaAppBrief,
    CaAppCrossReferencedCase,
    CaAppDisposition,
    CaAppDocketEntry,
    CaAppLowerCourtInfo,
    CaAppParty,
    CaAppTrialCourtInfo,
    CaDocument,
)
from juriscraper.state.california.appellatecases_courtinfo_ca_gov.models import (
    CaAppAttorney,
    CaAppBriefNotesCredit,
    CaAppBriefParty,
    CaAppDocket,
)
from juriscraper.state.california.supreme_courts_ca_gov.models import (
    CalSupremeBrief,
    CalSupremeBriefCase,
)
from juriscraper.state.california.supreme_courts_ca_gov.vocabularies import (
    CaBriefDocumentType,
)
from juriscraper.state.docket import (
    Docket,
    DocketEntry,
    DocketEntryType,
    DocketTransfer,
    DocketType,
    Document,
    Party,
    PartyType,
    Representative,
    TransferDirection,
    TransferReason,
)

from cl.corpus_importer.state.california.utils import (
    CA_COURT_ID_MAP,
    CACourtID,
    court_id_from_docket_number,
)

logger = logging.getLogger(__name__)


class CAScrapeDocument(Document):
    """Normalized version of `CalSupremeBrief`."""

    document_number: int
    description: str
    document_type_raw: str | None
    document_type: CaBriefDocumentType | None = None
    filed_by: str | None
    date_filed: date | None

    @classmethod
    def from_scrape(
        cls, scrape: CalSupremeBrief | CaDocument
    ) -> CAScrapeDocument:
        """Convert a scraped document."""
        match scrape:
            case CalSupremeBrief():
                return cls(
                    url=scrape.url if scrape.url else "",
                    document_number=scrape.document_number - 1,
                    description=scrape.description,
                    document_type_raw=scrape.document_type_raw,
                    document_type=scrape.document_type,
                    filed_by=scrape.filed_by,
                    date_filed=scrape.date_filed,
                )
            case CaDocument():
                return cls(
                    url=scrape.source_url,
                    document_number=0,
                    description="",
                    document_type_raw="",
                    document_type=scrape.document_type,
                    filed_by=None,
                    date_filed=None,
                )


class CAScrapeRepresentative(Representative):
    """Normalized version of `CaAppAttorney`."""

    firm: str | None
    address: str | None

    @classmethod
    def from_scrape(
        cls, scrape: CaAppAttorney | str
    ) -> CAScrapeRepresentative:
        """Convert a scraped attorney."""
        match scrape:
            case CaAppAttorney():
                return cls(
                    address=scrape.address,
                    firm=scrape.firm,
                    name=scrape.name if scrape.name else "",
                )
            case str():
                return cls(address=None, firm=None, name=scrape)


class CAScrapeParty(Party[CAScrapeRepresentative]):
    """Normalized version of `CaAppParty`."""

    address: str | None
    party_type_raw: str
    pro_se: bool

    @classmethod
    def from_scrape(
        cls, scrape: CaAppParty | CaAppBriefParty | CaAppBriefNotesCredit | str
    ) -> CAScrapeParty:
        """Convert a scraped docket entry."""
        match scrape:
            case CaAppParty():
                return cls(
                    name=scrape.name if scrape.name else "",
                    party_type=PartyType.UNKNOWN,  # TODO: Normalize `role`
                    party_type_raw=scrape.role if scrape.role else "",
                    pro_se=scrape.pro_per,
                    representatives=[
                        CAScrapeRepresentative.from_scrape(a)
                        for a in scrape.attorneys
                    ],
                    address=scrape.address,
                )
            case CaAppBriefParty():
                return cls(
                    name=scrape.name if scrape.name else "",
                    party_type=PartyType.UNKNOWN,  # TODO: Normalize `role`
                    party_type_raw=scrape.role if scrape.role else "",
                    pro_se=scrape.pro_per,
                    representatives=[
                        CAScrapeRepresentative.from_scrape(a)
                        for a in scrape.attorneys
                    ],
                    address=None,
                )
            case CaAppBriefNotesCredit():
                return cls(
                    name=scrape.party if scrape.party else "",
                    party_type=PartyType.UNKNOWN,
                    party_type_raw="",
                    pro_se=False,
                    representatives=[
                        CAScrapeRepresentative.from_scrape(a)
                        for a in scrape.attorneys
                    ],
                    address=None,
                )
            case str():
                return cls(
                    name=scrape,
                    party_type=PartyType.UNKNOWN,
                    party_type_raw="",
                    pro_se=False,
                    representatives=[],
                    address=None,
                )


class CAScrapeDocketEntry(DocketEntry[CAScrapeDocument]):
    """Normalized version of `CaAppDocketEntry`."""

    # pyrefly:ignore[bad-override]
    date_filed: date | None
    filed_by: list[CAScrapeParty]
    description: str
    notes: str | None

    @classmethod
    def from_scrape(
        cls,
        scrape: CaAppDocketEntry | CaAppBrief | CalSupremeBrief,
    ) -> CAScrapeDocketEntry:
        """Convert a scraped docket entry."""
        match scrape:
            case CaAppDocketEntry():
                return cls(
                    date_filed=scrape.date_filed,
                    entry_type=DocketEntryType.UNKNOWN,
                    filed_by=[],
                    attachments=[],
                    description=scrape.description,
                    notes=scrape.notes,
                )
            case CaAppBrief():
                return cls(
                    date_filed=scrape.date_filed,
                    entry_type=DocketEntryType.BRIEF,
                    filed_by=[
                        CAScrapeParty.from_scrape(p)
                        for p in itertools.chain(
                            scrape.filed_by, scrape.notes_filed_by
                        )
                    ],
                    attachments=[],
                    description=scrape.brief_type,
                    notes=scrape.notes,
                )
            case CalSupremeBrief():
                return cls(
                    date_filed=scrape.date_filed,
                    entry_type=DocketEntryType.BRIEF,
                    filed_by=[CAScrapeParty.from_scrape(scrape.filed_by)]
                    if scrape.filed_by is not None
                    else [],
                    attachments=[CAScrapeDocument.from_scrape(scrape)],
                    description=scrape.description,
                    notes=None,
                )


class BaseCAScrapeDocket(
    # pyrefly:ignore[bad-specialization]
    Docket[DocketTransfer, CAScrapeDocketEntry, CAScrapeParty]
):
    """Normalized version of `CaAppDocket`."""

    # pyrefly:ignore[bad-override]
    date_filed: date | None
    cross_referenced_cases: list[CaAppCrossReferencedCase]
    dispositions: list[CaAppDisposition]
    citation: str | None
    date_argued: date | None


class CAScrapeSCDocket(BaseCAScrapeDocket):
    """California supreme court docket."""

    status: str | None
    issues: str | None
    lower_court_info: CaAppLowerCourtInfo | None

    @classmethod
    def from_scrape(
        cls, scrape: CaAppDocket | CalSupremeBriefCase
    ) -> CAScrapeSCDocket:
        """Convert a scraped docket."""
        court_id = CA_COURT_ID_MAP[scrape.court]
        match scrape:
            case CaAppDocket():
                transfers = [
                    DocketTransfer(
                        direction=TransferDirection.INBOUND,
                        reason=TransferReason.APPEAL,
                        court_id=court_id_from_docket_number(dn),
                        docket_number=dn,
                    )
                    for dn in scrape.coa_case_numbers
                ]
                entries = [
                    CAScrapeDocketEntry.from_scrape(e)
                    for e in itertools.chain(
                        scrape.entries,
                        scrape.briefs,
                    )
                ]
                if scrape.date_filed is not None:
                    date_filed = scrape.date_filed
                elif len(entries) > 0:
                    date_filed = min(
                        e.date_filed
                        for e in entries
                        if e.date_filed is not None
                    )
                else:
                    date_filed = None
                return cls(
                    date_argued=scrape.date_argued,
                    case_name_full=scrape.case_name,
                    case_name=scrape.case_name,
                    case_name_short=scrape.case_name,
                    citation=scrape.case_citation,
                    court_id=court_id,
                    cross_referenced_cases=scrape.cross_referenced_cases,
                    date_filed=date_filed,
                    dispositions=scrape.dispositions,
                    docket_number=scrape.docket_number,
                    docket_type=DocketType.UNKNOWN,
                    entries=entries,
                    issues=scrape.issues,
                    lower_court_info=scrape.lower_court_info,
                    parties=[
                        CAScrapeParty.from_scrape(p) for p in scrape.parties
                    ],
                    status=scrape.case_status,
                    transfers=transfers,
                )
            case CalSupremeBriefCase():
                case_name = scrape.case_name if scrape.case_name else ""
                return cls(
                    date_argued=scrape.date_argued,
                    case_name_full=scrape.heading_raw,
                    case_name=case_name,
                    case_name_short=case_name,
                    citation=None,
                    court_id=court_id,
                    cross_referenced_cases=[],
                    date_filed=None,
                    dispositions=[],
                    docket_number=scrape.docket_number,
                    docket_type=DocketType.UNKNOWN,  # TODO: Normalize `case_type`
                    entries=[
                        CAScrapeDocketEntry.from_scrape(e)
                        for e in scrape.briefs
                    ],
                    issues=None,
                    lower_court_info=None,
                    parties=[],
                    status=None,
                    transfers=[],
                )


class CAScrapeCoADocket(BaseCAScrapeDocket):
    """California appellate docket."""

    date_terminated: date | None
    trial_court_info: CaAppTrialCourtInfo | None

    @classmethod
    def from_scrape(cls, scrape: CaAppDocket) -> CAScrapeCoADocket:
        """Convert a scraped docket."""
        court_id = CA_COURT_ID_MAP[scrape.court]
        transfers = []
        if trial_court := scrape.trial_court_info:
            if not (name := trial_court.trial_court_name):
                logger.error(
                    "Empty trial court name for transfer in %s",
                    scrape.docket_number,
                )
            else:
                matches = courts_db.find_court_ids_by_name(
                    name,
                    bankruptcy=False,
                    location="California",
                    allow_partial_matches=False,
                )
                if len(matches) == 0:
                    logger.error(
                        "No matching ID for trial court %r (docket %s)",
                        name,
                        scrape.docket_number,
                    )
                else:
                    if len(matches) > 1:
                        logger.warning(
                            "%d matching IDs for trial court %r (docket %s). Using %r",
                            len(matches),
                            name,
                            scrape.docket_number,
                            matches[0],
                        )
                    transfers.extend(
                        DocketTransfer(
                            direction=TransferDirection.INBOUND,
                            reason=TransferReason.APPEAL,
                            court_id=matches[0],
                            docket_number=dn,
                        )
                        for dn in scrape.trial_court_case_numbers
                    )
        if (dn := scrape.supreme_court_case_number) is not None:
            transfers.append(
                DocketTransfer(
                    direction=TransferDirection.OUTBOUND,
                    reason=TransferReason.APPEAL,
                    court_id=CACourtID.SUPREME_COURT,
                    docket_number=dn,
                )
            )
        return cls(
            case_name_full=scrape.case_name,
            case_name=scrape.case_name,
            case_name_short=scrape.case_name,
            citation=scrape.case_citation,
            court_id=court_id,
            cross_referenced_cases=scrape.cross_referenced_cases,
            # TODO: The format of `date_argued` for CoA isn't specified so we can't parse. Find out
            date_argued=None,
            date_filed=scrape.date_filed,
            date_terminated=scrape.date_terminated,
            docket_number=scrape.docket_number,
            docket_type=DocketType.UNKNOWN,  # TODO: Normalize `case_type`
            dispositions=scrape.dispositions,
            entries=[
                CAScrapeDocketEntry.from_scrape(e)
                for e in itertools.chain(scrape.entries, scrape.briefs)
            ],
            parties=[CAScrapeParty.from_scrape(p) for p in scrape.parties],
            transfers=transfers,
            trial_court_info=scrape.trial_court_info,
        )


type CAScrapeDocket = CAScrapeSCDocket | CAScrapeCoADocket
