"""Mergers for scraped California dockets."""

import logging
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import PurePosixPath
from typing import ClassVar, cast, override
from urllib.parse import urlparse

import courts_db
from asgiref.sync import async_to_sync
from django.db import models
from juriscraper.state.california.appellatecases_courtinfo_ca_gov import (
    CaAppTrialCourtInfo,
)
from juriscraper.state.california.appellatecases_courtinfo_ca_gov.models import (
    CaAppCoaCaseLink,
    CaAppTrialCourtRef,
)
from juriscraper.state.california.supreme_courts_ca_gov.vocabularies import (
    CaBriefDocumentType,
)
from juriscraper.state.docket import DocketEntryType as ScrapeDocketEntryType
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
from cl.corpus_importer.state.california.utils import (
    CACourtID,
    make_docket_number_core,
)
from cl.corpus_importer.state.common.case_transfer import (
    CaseTransferMerger,
    CaseTransferRelation,
)
from cl.corpus_importer.state.common.docket import (
    DocketEntryRelation,
    DocketMerger,
    PartyRelation,
)
from cl.corpus_importer.state.common.docket_entry import (
    AttachmentRelation,
    DocumentMerger,
    docket_party_id,
)
from cl.corpus_importer.state.common.party import (
    AttorneyMerger,
    AttorneyRelation,
    PartyMerger,
    PartyTypeMerger,
    RoleMerger,
    pro_se_status,
)
from cl.corpus_importer.state.merger import (
    Ancestor,
    Fn,
    Merger,
    MergerConfig,
    MergerState,
    OneToOneRelation,
    RelatedParams,
    Scrape,
    WithStrategy,
)
from cl.corpus_importer.state.merger.lookup import RelationLookup
from cl.corpus_importer.state.merger.strategy import overwrite_if_present
from cl.corpus_importer.state.utils import date_last_filing
from cl.people_db.models import Attorney, Party, PartyType
from cl.recap.mergers import find_docket_object_query
from cl.search.models import (
    CaliforniaDocketEntry,
    CaseTransfer,
    Docket,
    OriginatingCourtInformation,
    TrialCourtData,
)
from cl.search.state.california.models import (
    CADocumentType,
    CaliforniaDocument,
)

logger = logging.getLogger(__name__)


def _none_to_empty_str(v: str | None) -> str:
    return v or ""


class CASCScrapeOCI(BaseModel):
    """Scraped OCI for CA SC."""

    link: CaAppCoaCaseLink
    disposition: str | None
    disposition_date: date | None


def _attorney_contact(representative: CAScrapeRepresentative) -> str:
    return "\n".join(
        part for part in (representative.firm, representative.address) if part
    )


class CARoleMerger(RoleMerger[CAScrapeRepresentative, RelatedParams[None]]):
    """Merger for the role linking a California representative to a party."""


class CAAttorneyMerger(
    AttorneyMerger[CAScrapeRepresentative, RelatedParams[RelatedParams[None]]]
):
    """Merger for a California representative, keeping the firm and address California lists for them."""

    contact_raw: str = Fn(_attorney_contact)(Scrape(CAScrapeRepresentative))


# pyrefly:ignore[bad-specialization]
class CAPartyMerger(PartyMerger[CAScrapeParty, RelatedParams[None]]):
    """Merger for California parties."""

    attorneys: Sequence[Attorney] = AttorneyRelation(
        attorney=CAAttorneyMerger, role=CARoleMerger
    )


PARTY_TYPE_NAME_MAX_LENGTH: int | None = cast(
    models.CharField, PartyType._meta.get_field("name")
).max_length
"""How much of a role name `PartyType` can store."""


def _party_type_name(party: CAScrapeParty) -> str:
    """The role California prints for the party, or the normalized type when it prints none. Truncated to fit `PartyType.name`."""
    name = party.party_type_raw or party.party_type.value.title()
    return name[:PARTY_TYPE_NAME_MAX_LENGTH]


# pyrefly:ignore[bad-specialization]
class CAPartyTypeMerger(PartyTypeMerger[CAScrapeParty, RelatedParams[None]]):
    """Merger for the party type linking a California party to the docket.

    California's party address belongs to the party's place on the case, so
    it is stored on the party type.
    """

    name: str = Fn(_party_type_name)(Scrape(CAScrapeParty))
    pro_se: int = Fn(pro_se_status)(Scrape(CAScrapeParty).pro_se)
    extra_info: str = Fn(_none_to_empty_str)(Scrape(CAScrapeParty).address)


def _document_type(document_type: CaBriefDocumentType | None) -> int:
    if document_type is None:
        return CADocumentType.UNKNOWN
    return CADocumentType(document_type.code)


def _file_name(url: str) -> str:
    return PurePosixPath(urlparse(url).path).name


class CADocumentMerger(
    DocumentMerger[CAScrapeDocument, RelatedParams[None], CaliforniaDocument]
):
    """Merger for California documents.

    California gives documents no identifier, and a document's number is its
    position in the scrape, which shifts when earlier documents are added. A
    document is matched among its docket entry's documents on its type and
    description, falling back to its type and file name. Several matches are
    narrowed by the raw type and then the number.
    """

    config: ClassVar[MergerConfig[CaliforniaDocument]] = MergerConfig(
        model=CaliforniaDocument
    )

    document_number: int = Scrape(CAScrapeDocument).document_number
    description: str = Scrape(CAScrapeDocument).description
    document_type: int = Fn(_document_type)(
        Scrape(CAScrapeDocument).document_type
    )
    document_type_raw: str = Fn(_none_to_empty_str)(
        Scrape(CAScrapeDocument).document_type_raw
    )
    file_name: str = Fn(_file_name)(Scrape(CAScrapeDocument).url)

    @override
    def lookup(
        self,
        state: MergerState.Lookup[
            CAScrapeDocument,
            RelatedParams[RelatedParams[None]],
            CaliforniaDocument,
        ],
    ) -> MergerState.LookupOutput[
        CAScrapeDocument,
        RelatedParams[RelatedParams[None]],
        CaliforniaDocument,
    ]:
        """Find the docket entry's stored document this document is, if any."""
        stored: Sequence[CaliforniaDocument] = (
            self.siblings.existing()
            if isinstance(self.siblings, RelationLookup)
            else list(self.stored)
        )
        candidates = [
            d
            for d in stored
            if d.document_type == self.document_type
            and d.description == self.description
        ] or [
            d
            for d in stored
            if d.document_type == self.document_type
            and d.file_name == self.file_name
        ]
        for field in ("document_type_raw", "document_number"):
            if len(candidates) <= 1:
                break
            candidates = [
                d
                for d in candidates
                if getattr(d, field) == getattr(self, field)
            ]
        return state.resolve(candidates)


def _submitted_by_name(entry: CAScrapeDocketEntry) -> str:
    return "; ".join(party.name for party in entry.filed_by if party.name)


def _submitted_by_id(entry: CAScrapeDocketEntry, docket: Docket) -> int | None:
    """Resolve the filer to a party on the docket, leaving it unresolved when the entry names several filers since the FK holds only one."""
    if len(entry.filed_by) != 1:
        return None
    return docket_party_id(entry.filed_by[0].name, docket)


class CADocketEntryMerger(
    Merger[CAScrapeDocketEntry, RelatedParams[None], CaliforniaDocketEntry]
):
    """Merger for California docket entries.

    Subclasses `Merger` rather than the shared `DocketEntryMerger`, whose
    cross-state entry type `CaliforniaDocketEntry` does not store. California
    gives entries no identifier, so they are matched on what the court
    prints.
    """

    config: ClassVar[MergerConfig[CaliforniaDocketEntry]] = MergerConfig(
        model=CaliforniaDocketEntry,
        key=("date_filed", "description", "brief"),
    )

    date_filed: date | None = Scrape(CAScrapeDocketEntry).date_filed
    description: str = Scrape(CAScrapeDocketEntry).description
    notes: str = Fn(_none_to_empty_str)(Scrape(CAScrapeDocketEntry).notes)
    brief: bool = Fn(lambda t: t is ScrapeDocketEntryType.BRIEF)(
        Scrape(CAScrapeDocketEntry).entry_type
    )
    submitted_by_name: str = Fn(_submitted_by_name)(
        Scrape(CAScrapeDocketEntry)
    )
    # Keep a party resolved on an earlier scrape rather than clearing it when
    # this scrape can't find a match.
    submitted_by_id: int | None = WithStrategy(
        Fn(_submitted_by_id)(Scrape(CAScrapeDocketEntry), Ancestor(Docket)),
        overwrite_if_present,
    )
    documents: list[CaliforniaDocument] = AttachmentRelation(CADocumentMerger)


class CACaseTransferMerger(
    CaseTransferMerger[DocketTransfer, RelatedParams[None]]
):
    """Merger for California case transfers."""

    origin_court_id: str = Scrape(DocketTransfer).court_id


class CACoAOriginatingCourtInformationMerger(
    Merger[
        CaAppTrialCourtInfo, RelatedParams[None], OriginatingCourtInformation
    ]
):
    """Merger for California originating court information in CoA cases."""

    config: ClassVar[MergerConfig[OriginatingCourtInformation]] = MergerConfig(
        model=OriginatingCourtInformation
    )

    docket_number: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtInfo).trial_court_case_number
    )
    docket_number_raw: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtInfo).trial_court_case_number
    )
    ordering_judge_str: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtInfo).trial_court_judge
    )
    date_judgment: date | None = Scrape(CaAppTrialCourtInfo).judgment_date


class CASCOriginatingCourtInformationMerger(
    Merger[CASCScrapeOCI, RelatedParams[None], OriginatingCourtInformation]
):
    """Merger for California originating court information in SC cases."""

    config: ClassVar[MergerConfig[OriginatingCourtInformation]] = MergerConfig(
        model=OriginatingCourtInformation
    )

    docket_number: str = Fn(_none_to_empty_str)(
        Scrape(CASCScrapeOCI).link.docket_number
    )
    docket_number_raw: str = Fn(_none_to_empty_str)(
        Scrape(CASCScrapeOCI).link.docket_number
    )
    date_judgment: date | None = Scrape(CASCScrapeOCI).disposition_date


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

    config: ClassVar[MergerConfig[TrialCourtData]] = MergerConfig(
        model=TrialCourtData
    )

    docket_number_trial: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtRef).case_number
    )
    docket_number_raw_trial: str = Fn(_none_to_empty_str)(
        Scrape(CaAppTrialCourtRef).case_number
    )
    court_name: str = Fn(_none_to_empty_str)(Scrape(CaAppTrialCourtRef).name)
    court_id: str | None = Fn(_find_court_id)(Scrape(CaAppTrialCourtRef).name)


def _docket_number_core(docket_number: str | None, court_id: str) -> str:
    return make_docket_number_core(
        docket_number or "", court_id=CACourtID(court_id)
    )


class BaseCADocketMerger[DocketT: BaseCAScrapeDocket](
    DocketMerger[DocketT, None], abstract=True
):
    """Base for CA docket mergers.

    Dockets are matched on their court and docket number, so a scrape whose
    docket number holds no valid California number is refused rather than
    merged into a new docket on every scrape.
    """

    court_id: str = Scrape(BaseCAScrapeDocket).court_id
    docket_number_core: str = Fn(_docket_number_core)(
        Scrape(BaseCAScrapeDocket).docket_number,
        Scrape(BaseCAScrapeDocket).court_id,
    )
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
        CaseTransferRelation(CACaseTransferMerger)
    )

    @override
    def lookup(
        self,
        state: MergerState.Lookup[DocketT, None, Docket],
    ) -> MergerState.LookupOutput[DocketT, None, Docket]:
        """Find the docket with this docket number in the scrape's court.

        A Court of Appeal docket stored under the aggregate Court of Appeal
        is found too, so the merge moves it into its district.
        """
        query_narrow = async_to_sync(find_docket_object_query)(
            court_id=state.scrape.court_id,
            pacer_case_id=None,
            docket_number=state.scrape.docket_number or "",
            docket_number_core=self.docket_number_core,
            federal_defendant_number=None,
            federal_dn_judge_initials_assigned=None,
            federal_dn_judge_initials_referred=None,
            skip_dn_core_confirmation=True,
            cheap_count=False,
        )

        if state.scrape.court_id == CACourtID.SUPREME_COURT:
            return state.resolve(query_narrow)

        if query_narrow.count() == 0:
            query_narrow = async_to_sync(find_docket_object_query)(
                court_id=CACourtID.COA,
                pacer_case_id=None,
                docket_number=state.scrape.docket_number or "",
                docket_number_core=self.docket_number_core,
                federal_defendant_number=None,
                federal_dn_judge_initials_assigned=None,
                federal_dn_judge_initials_referred=None,
                skip_dn_core_confirmation=True,
                cheap_count=False,
            )

        return state.resolve(query_narrow)

    @staticmethod
    def validator(scrape: BaseCAScrapeDocket) -> bool:
        """Check that the docket number holds a California docket number for the court."""
        return bool(_docket_number_core(scrape.docket_number, scrape.court_id))


class CACoADocketMerger(BaseCADocketMerger[CAScrapeCoADocket]):
    """Merging definition for CA appellate dockets."""

    date_terminated: date | None = Scrape(CAScrapeCoADocket).date_terminated
    originating_court_information: OriginatingCourtInformation = (
        OneToOneRelation(
            CACoAOriginatingCourtInformationMerger,
            Scrape(CAScrapeCoADocket).trial_court_info,
        )
    )


def _lead[T: CaAppTrialCourtRef | CaAppCoaCaseLink](
    cases: Sequence[T],
    sort_key: Callable[[T], tuple[str, str]],
    kind: str,
    docket_number: str,
) -> T | None:
    """Pick the case California marks as lead.

    Args:
        cases: The lower court cases listed for a docket.
        sort_key: Orders the cases so the choice is the same on every scrape.
        kind: What the cases are, for log messages.
        docket_number: The docket the cases belong to, for log messages.

    Returns:
        The first lead case, the first case when none is marked lead, or
        `None` when there are no cases.
    """
    if not cases:
        return None

    ordered = sorted(cases, key=sort_key)
    leads = [case for case in ordered if case.is_lead]

    if not leads:
        logger.warning(
            "No %s marked as lead for %r. Using first.", kind, docket_number
        )
        return ordered[0]

    if len(leads) > 1:
        logger.warning(
            "Multiple (%d) %ss marked as lead for %r. Using first.",
            len(leads),
            kind,
            docket_number,
        )

    return leads[0]


def _sc_tcd(
    docket: CAScrapeSCDocket,
) -> CaAppTrialCourtRef | None:
    if (lower_court_info := docket.lower_court_info) is None:
        return None

    return _lead(
        lower_court_info.trial_courts,
        lambda tc: (tc.case_number or "", tc.name or ""),
        "trial court case",
        docket.docket_number,
    )


def _sc_oci(
    docket: CAScrapeSCDocket,
) -> CASCScrapeOCI | None:
    if (lower_court_info := docket.lower_court_info) is None:
        return None

    link = _lead(
        lower_court_info.coa_cases,
        lambda case: (case.docket_number or "", case.district_division or ""),
        "CoA case",
        docket.docket_number,
    )
    if link is None:
        return None

    return CASCScrapeOCI(
        link=link,
        disposition=lower_court_info.coa_disposition,
        disposition_date=lower_court_info.coa_disposition_date,
    )


class CASCDocketMerger(BaseCADocketMerger[CAScrapeSCDocket]):
    """Merging definition for CA SC dockets."""

    cause: str = Fn(_none_to_empty_str)(Scrape(CAScrapeSCDocket).issues)
    trialcourtdata: TrialCourtData = OneToOneRelation(
        CASCTrialCourtDataMerger,
        Fn(_sc_tcd)(Scrape(CAScrapeSCDocket)),
    )
    originating_court_information: OriginatingCourtInformation = (
        OneToOneRelation(
            CASCOriginatingCourtInformationMerger,
            Fn(_sc_oci)(Scrape(CAScrapeSCDocket)),
        )
    )
