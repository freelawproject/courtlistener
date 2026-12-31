"""Normalized scrape models for California."""

import itertools
import logging
from collections import Counter
from typing import Literal
lazy from collections.abc import Hashable, Iterable
lazy from datetime import date

import courts_db
from juriscraper.lib.string_utils import CaseNameTweaker
from juriscraper.state.california.appellatecases_courtinfo_ca_gov.models import (
    CaAppAttorney,
    CaAppBrief,
    CaAppBriefNotesCredit,
    CaAppBriefParty,
    CaAppCrossReferencedCase,
    CaAppDisposition,
    CaAppDocket,
    CaAppDocketEntry,
    CaAppLowerCourtInfo,
    CaAppParty,
    CaAppTrialCourtInfo,
    CaDocument,
    CaDocumentType,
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
    COUNTY_COURT_NAME,
    CACoACourtID,
    CACourtID,
    court_id_from_docket_number,
)
from cl.search.models import Court

logger = logging.getLogger(__name__)

cnt = CaseNameTweaker()


class CAScrapeDocument(Document):
    """Normalized version of `CalSupremeBrief`.

    Attributes:
        document_number: Document number provided by California
        description: Description provided by California
        document_type_raw: Raw document type value
        filed_by: Name of the filer provided by California
        date_filed: Date of filing provided by California
    """

    document_number: int
    description: str
    document_type_raw: str | None
    document_type: CaDocumentType | None = None
    filed_by: str | None
    date_filed: date | None

    @classmethod
    def from_scrape(cls, scrape: CaDocument) -> CAScrapeDocument:
        """Convert a scraped document."""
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
    """Normalized version of `CaAppAttorney`.

    Attributes:
        firm: Attorney's firm if provided
        address: Attorney's address if provided
    """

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
                    name=scrape.name,
                )
            case str():
                return cls(address=None, firm=None, name=scrape)


class CAScrapeParty(Party[CAScrapeRepresentative]):
    """Normalized version of `CaAppParty`.

    Attributes:
        address: Party's address if provided
        party_type_raw: Raw party type value
        pro_se: Whether this party is self-represented
        role_index: The index, from 1, of this party among the docket's parties with the same name and role
    """

    address: str | None
    party_type_raw: str
    pro_se: bool
    role_index: int = 1

    @classmethod
    def from_docket(cls, scrapes: Iterable[CaAppParty]) -> list[CAScrapeParty]:
        """Convert the parties listed on a docket, numbering those that share a name and role."""
        counter: Counter[tuple[str, str]] = Counter()
        parties = []
        for scrape in scrapes:
            party = cls.from_scrape(scrape)
            identity = (party.name, party.party_type_raw.lower())
            counter[identity] += 1
            party.role_index = counter[identity]
            parties.append(party)
        return parties

    @classmethod
    def from_scrape(
        cls, scrape: CaAppParty | CaAppBriefParty | CaAppBriefNotesCredit | str
    ) -> CAScrapeParty:
        """Convert a scraped docket entry."""
        match scrape:
            case CaAppParty():
                return cls(
                    name=scrape.name,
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
                    name=scrape.name,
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
    """Normalized version of `CaAppDocketEntry`.

    Attributes:
        date_filed: Filing date of this entry
        filed_by: Party(s) that filed this entry
        description: Description of this entry provided by California
        notes: Notes on this entry provided by California
        note_index: The index of this entry in the list of identical entries. Helps for disambiguation.
    """

    # pyrefly:ignore[bad-override]
    date_filed: date | None
    filed_by: list[CAScrapeParty]
    description: str
    notes: str | None
    note_index: int

    @classmethod
    def from_scrape(
        cls,
        scrape: CaAppDocketEntry | CaAppBrief,
        note_counter: Counter[tuple[Hashable, ...]],
    ) -> CAScrapeDocketEntry:
        """Convert a scraped docket entry."""
        match scrape:
            case CaAppDocketEntry():
                entry = cls(
                    date_filed=scrape.date_filed,
                    entry_type=DocketEntryType.UNKNOWN,
                    filed_by=[],
                    attachments=[],
                    description=scrape.description,
                    notes=scrape.notes,
                    note_index=0,
                )
            case CaAppBrief():
                entry = cls(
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
                    note_index=0,
                )
        identity = (
            entry.date_filed,
            entry.entry_type,
            entry.description,
            tuple(party.name for party in entry.filed_by if party.name),
            entry.notes or "",
        )
        entry.note_index = note_counter[identity]
        note_counter[identity] += 1
        return entry


class BaseCAScrapeDocket(
    Docket[DocketTransfer, CAScrapeDocketEntry, CAScrapeParty]
):
    """Normalized version of `CaAppDocket`.

    Attributes:
        date_filed: The filing date of this docket
        cross_referenced_cases: Cases referenced by this docket
        dispositions: Dispositions on this case
        citation: Citation string for this case if available
    """

    # pyrefly:ignore[bad-override]
    date_filed: date | None
    cross_referenced_cases: list[CaAppCrossReferencedCase]
    dispositions: list[CaAppDisposition]
    citation: str | None
    date_argued: date | None

    @classmethod
    def _coa_from_scrape(
        cls, court_id: CACoACourtID, scrape: CaAppDocket
    ) -> CAScrapeCoADocket:
        """Convert a scraped docket."""
        transfers = []
        if trial_court := scrape.trial_court_info:
            if not (name := trial_court.trial_court_name):
                logger.error(
                    "Empty trial court name for transfer in %s",
                    scrape.docket_number,
                )
            else:
                matches: list[str] = []
                if county_court := COUNTY_COURT_NAME.match(name):
                    # A county's juvenile court is a division of its superior court.
                    kind = (
                        "Municipal"
                        if county_court["kind"] == "Municipal"
                        else "Superior"
                    )
                    matches = list(
                        Court.objects.filter(
                            full_name=f"{kind} Court of California, County of {county_court['county']}"
                        )
                        .order_by("pk")
                        .values_list("pk", flat=True)
                    )
                if not matches:
                    matches = sorted(
                        courts_db.find_court_ids_by_name(
                            name,
                            bankruptcy=False,
                            location="California",
                            allow_partial_matches=False,
                        )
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
        counter: Counter[tuple[Hashable, ...]] = Counter()
        return CAScrapeCoADocket(
            case_name_full=scrape.case_name,
            case_name=scrape.case_name,
            case_name_short=cnt.make_case_name_short(scrape.case_name),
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
                CAScrapeDocketEntry.from_scrape(e, counter)
                for e in itertools.chain(scrape.entries, scrape.briefs)
            ],
            parties=CAScrapeParty.from_docket(scrape.parties),
            transfers=transfers,
            trial_court_info=scrape.trial_court_info,
        )

    @classmethod
    def _sc_from_scrape(
        cls, court_id: Literal[CACourtID.SUPREME_COURT], scrape: CaAppDocket
    ) -> CAScrapeSCDocket:
        transfers = [
            DocketTransfer(
                direction=TransferDirection.INBOUND,
                reason=TransferReason.APPEAL,
                court_id=court_id_from_docket_number(dn),
                docket_number=dn,
            )
            for dn in scrape.coa_case_numbers
        ]
        counter: Counter[tuple[Hashable, ...]] = Counter()
        return CAScrapeSCDocket(
            date_argued=scrape.date_argued,
            case_name_full=scrape.case_name,
            case_name=scrape.case_name,
            case_name_short=cnt.make_case_name_short(scrape.case_name),
            citation=scrape.case_citation,
            court_id=court_id,
            cross_referenced_cases=scrape.cross_referenced_cases,
            date_filed=scrape.date_filed,
            dispositions=scrape.dispositions,
            docket_number=scrape.docket_number,
            docket_type=DocketType.UNKNOWN,
            entries=[
                CAScrapeDocketEntry.from_scrape(e, counter)
                for e in itertools.chain(
                    scrape.entries,
                    scrape.briefs,
                )
            ],
            issues=scrape.issues,
            lower_court_info=scrape.lower_court_info,
            parties=CAScrapeParty.from_docket(scrape.parties),
            status=scrape.case_status,
            transfers=transfers,
        )

    @classmethod
    def from_scrape(
        cls, scrape: CaAppDocket
    ) -> CAScrapeSCDocket | CAScrapeCoADocket:
        """Normalize a scraped docket."""
        match court_id := CACourtID(scrape.court):
            case CACourtID.SUPREME_COURT:
                return cls._sc_from_scrape(court_id, scrape)
            case (
                CACourtID.COA
                | CACourtID.FIRST_COA
                | CACourtID.SECOND_COA
                | CACourtID.THIRD_COA
                | CACourtID.FOURTH_COA_DIV1
                | CACourtID.FOURTH_COA_DIV2
                | CACourtID.FOURTH_COA_DIV3
                | CACourtID.FIFTH_COA
                | CACourtID.SIXTH_COA
            ):
                return cls._coa_from_scrape(court_id, scrape)
            case _:
                raise TypeError(
                    f"California scrape normalization only supports the supreme court and courts of appeal (given ID {court_id!r})"
                )


class CAScrapeSCDocket(BaseCAScrapeDocket):
    """California supreme court docket.

    Attributes:
        status: Status of this docket if provided
        issues: Issues on this docket if provided
        lower_court_info: COA and trial court info for this docket if provided
        date_argued: The date this case was argued or None if it hasn't yet
    """

    status: str | None
    issues: str | None
    lower_court_info: CaAppLowerCourtInfo | None


class CAScrapeCoADocket(BaseCAScrapeDocket):
    """California appellate docket.

    Attributes:
        date_terminated: The date this docket was terminated
        date_argued: The date (as a string) this case was argued or None if it hasn't yet
        trial_court_info: Information about the originating trial court of this case if applicable and available
    """

    date_terminated: date | None
    trial_court_info: CaAppTrialCourtInfo | None


type CAScrapeDocket = CAScrapeSCDocket | CAScrapeCoADocket
