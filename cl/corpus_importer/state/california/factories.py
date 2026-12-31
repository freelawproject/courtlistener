"""Factories for mocking output of California Juriscraper modules."""

from datetime import date

from factory.base import Factory
from factory.declarations import (
    LazyAttribute,
    LazyFunction,
    List,
    Maybe,
    Sequence,
    SubFactory,
)
from factory.faker import Faker
from factory.fuzzy import FuzzyChoice, FuzzyDate
from factory.random import randgen
from juriscraper.state.california.appellatecases_courtinfo_ca_gov import (
    models as ca_acca_models,
)
from juriscraper.state.california.appellatecases_courtinfo_ca_gov import (
    vocabularies as ca_acca_vocab,
)
from juriscraper.state.docket import (
    DocketEntryType as ScrapeDocketEntryType,
)
from juriscraper.state.docket import (
    DocketTransfer,
    DocketType,
    TransferDirection,
    TransferReason,
)
from juriscraper.state.docket import PartyType as ScrapePartyType

from cl.corpus_importer.state.california.scrape import (
    CAScrapeCoADocket,
    CAScrapeDocketEntry,
    CAScrapeDocument,
    CAScrapeParty,
    CAScrapeRepresentative,
    CAScrapeSCDocket,
)
from cl.corpus_importer.state.california.utils import (
    _CA_DN_PREFIXES,
    CACourtID,
)
from cl.corpus_importer.state.test_utils import PydanticConstructFactory
from cl.tests.providers import LegalProvider

Faker.add_provider(LegalProvider)

SUPREME_COURT_ID = "cal"
"""Juriscraper's court ID for the California Supreme Court."""

APPEAL_COURT_IDS = [
    court_id
    for court_id in ca_acca_models.CaCourtID
    if court_id != SUPREME_COURT_ID
]
"""Juriscraper's court IDs for the Courts of Appeal."""

COURTS_WITHOUT_SCHEDULED_ACTIONS = frozenset(
    {
        SUPREME_COURT_ID,
        ca_acca_models.CaCourtID.THIRD_COA,
        ca_acca_models.CaCourtID.FIFTH_COA,
    }
)
"""Courts whose case pages carry no "Future Scheduled Actions" tab."""

_COURT_PREFIXES = {
    court_id: prefix for prefix, court_id in _CA_DN_PREFIXES.items()
}
_OPINIONS_URL = "https://courts.ca.gov/opinions"
_SUPREME_OPINION_DISPOSITIONS = (
    "Opinion: Affirmed",
    "Opinion: Reversed",
    "Opinion: Reversed in part",
)


class _CaseFactory(PydanticConstructFactory):
    """Gives a model a ``court`` and a ``docket_number`` with that court's prefix.

    Declares the ``is_supreme`` parameter so subclasses can vary fields that
    only one kind of court populates.
    """

    class Meta:
        abstract = True

    class Params:
        is_supreme = LazyAttribute(lambda o: o.court == SUPREME_COURT_ID)

    court = FuzzyChoice(list(ca_acca_models.CaCourtID))
    docket_number = LazyAttribute(
        lambda o: f"{_COURT_PREFIXES[o.court]}{randgen.randint(1, 999_999):06}"
    )


class _PublicationStatusFactory(PydanticConstructFactory):
    """Gives a model a publication status and the court's own text for it."""

    class Meta:
        abstract = True

    publication_status = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyChoice(ca_acca_vocab.CaPublicationStatus),
        no_declaration=None,
    )
    publication_status_raw = LazyAttribute(
        lambda o: o.publication_status.value if o.publication_status else None
    )


class CaAppCaseUnavailable(_CaseFactory):
    """Yielded when a speculative case number search returns 'Case Not Found'."""

    class Meta:
        model = ca_acca_models.CaAppCaseUnavailable


class CaAppDocketEntry(PydanticConstructFactory):
    """A single entry from the Docket (Register of Actions) tab."""

    class Meta:
        model = ca_acca_models.CaAppDocketEntry

    date_filed = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    description = Faker("text")
    notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )


class CaAppScheduledAction(PydanticConstructFactory):
    """One outstanding deadline from the CoA "Future Scheduled Actions" tab."""

    class Meta:
        model = ca_acca_models.CaAppScheduledAction

    description = Faker("text")
    date_due = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )


class CaAppBriefParty(PydanticConstructFactory):
    """One party (with its attorneys) credited with filing a brief."""

    class Meta:
        model = ca_acca_models.CaAppBriefParty

    name = Faker("name")
    role = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    pro_per = FuzzyChoice((True, False))
    attorneys = Maybe(
        "pro_per",
        yes_declaration=LazyFunction(list),
        no_declaration=List([Faker("name")]),
    )


class CaAppBriefNotesCredit(PydanticConstructFactory):
    """A party/attorney credit recovered from the Briefs ``Notes`` cell."""

    class Meta:
        model = ca_acca_models.CaAppBriefNotesCredit

    party = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    attorneys = List([Faker("name")])


class CaAppBrief(PydanticConstructFactory):
    """A brief filing record from the Briefs tab.

    A brief is either filed (``date_filed``) or outstanding (``date_due``),
    never both: the site clears the deadline once the brief arrives.
    """

    class Meta:
        model = ca_acca_models.CaAppBrief

    class Params:
        is_outstanding = FuzzyChoice((True, False))

    brief_type = Faker("text")
    date_filed = Maybe(
        "is_outstanding",
        yes_declaration=None,
        no_declaration=FuzzyDate(date(2000, 1, 1)),
    )
    date_due = Maybe(
        "is_outstanding",
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    filed_by = List([SubFactory(CaAppBriefParty)])
    notes_filed_by = List([SubFactory(CaAppBriefNotesCredit)])
    notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )


class CaAppDisposition(_PublicationStatusFactory):
    """Disposition information. Structure differs between SC and CoA."""

    class Meta:
        model = ca_acca_models.CaAppDisposition

    description = Faker("text")
    disposition_date = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    disposition_type = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    disposition_notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    author = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    participants = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    case_citation = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("citation"),
        no_declaration=None,
    )


class CaAppAttorney(PydanticConstructFactory):
    """Attorney representation record."""

    class Meta:
        model = ca_acca_models.CaAppAttorney

    name = Faker("name")
    firm = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    address = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("address"),
        no_declaration=None,
    )


class CaAppParty(PydanticConstructFactory):
    """A party in the case. A pro per party has no attorneys."""

    class Meta:
        model = ca_acca_models.CaAppParty

    name = Faker("name")
    role = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    address = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("address"),
        no_declaration=None,
    )
    pro_per = FuzzyChoice((True, False))
    attorneys = Maybe(
        "pro_per",
        yes_declaration=LazyFunction(list),
        no_declaration=List([SubFactory(CaAppAttorney)]),
    )


class CaAppTrialCourtInfo(PydanticConstructFactory):
    """Trial court information from the Trial Court tab (CoA cases)."""

    class Meta:
        model = ca_acca_models.CaAppTrialCourtInfo

    trial_court_name = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("court_name"),
        no_declaration=None,
    )
    county = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    trial_court_case_number = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("federal_district_docket_number"),
        no_declaration=None,
    )
    trial_court_judge = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    judgment_date = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )


class CaAppCoaCaseLink(PydanticConstructFactory):
    """A single Court of Appeal case linked from an SC Lower Court tab."""

    class Meta:
        model = ca_acca_models.CaAppCoaCaseLink

    district_division = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    docket_number = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=LazyFunction(
            lambda: (
                f"{_COURT_PREFIXES[CACourtID(randgen.choice(APPEAL_COURT_IDS))]}{randgen.randint(1, 999_999):06}"
            )
        ),
        no_declaration=None,
    )
    case_link = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("url"),
        no_declaration=None,
    )
    is_lead = FuzzyChoice((True, False))


class CaAppTrialCourtRef(PydanticConstructFactory):
    """One trial-court matter underlying a Supreme Court case."""

    class Meta:
        model = ca_acca_models.CaAppTrialCourtRef

    name = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("court_name"),
        no_declaration=None,
    )
    case_number = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("federal_district_docket_number"),
        no_declaration=None,
    )
    is_lead = FuzzyChoice((True, False))


class CaAppLowerCourtInfo(PydanticConstructFactory):
    """Lower court information from the Lower Court tab (SC cases)."""

    class Meta:
        model = ca_acca_models.CaAppLowerCourtInfo

    coa_cases = List([SubFactory(CaAppCoaCaseLink)])
    coa_disposition = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    coa_disposition_date = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    trial_courts = List([SubFactory(CaAppTrialCourtRef)])


class CaAppCrossReferencedCase(PydanticConstructFactory):
    """A related case listed under "Cross Referenced Cases"."""

    class Meta:
        model = ca_acca_models.CaAppCrossReferencedCase

    docket_number = LazyFunction(
        lambda: (
            f"{_COURT_PREFIXES[randgen.choice(list(_COURT_PREFIXES.keys()))]}{randgen.randint(1, 999_999):06}"
        )
    )
    case_name = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("case_name"),
        no_declaration=None,
    )
    case_link = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("url"),
        no_declaration=None,
    )


class CaDocument(_CaseFactory):
    """A document archived from a case summary page.

    An opinion is served from one of the ``courts.ca.gov`` opinion
    collections; an order is served from the appellatecases host and has no
    collection.
    """

    class Meta:
        model = ca_acca_models.CaDocument

    document_type = FuzzyChoice(ca_acca_models.CaDocumentType)
    file_format = FuzzyChoice(("pdf", "doc", "docx"))
    source_collection = Maybe(
        LazyAttribute(
            lambda o: o.document_type == ca_acca_models.CaDocumentType.OPINION
        ),
        yes_declaration=FuzzyChoice(ca_acca_models.CaOpinionCollection),
        no_declaration=None,
    )
    source_url = LazyAttribute(
        lambda o: (
            f"{_OPINIONS_URL}/{o.source_collection.value}/{o.docket_number}.{o.file_format}"
            if o.source_collection
            else f"https://fake.kalifornia.gov/documents/{o.docket_number}.{o.file_format}"
        )
    )
    local_path = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CaUnavailableOpinion(_CaseFactory, _PublicationStatusFactory):
    """A published opinion the site records but offers no file for.

    The two courts state publication differently. A Court of Appeal record
    carries a published ``publication_status``; a Supreme Court record has
    none and records the opinion in ``disposition_description``.
    """

    class Meta:
        model = ca_acca_models.CaUnavailableOpinion

    evidence = LazyAttribute(
        lambda o: (
            ca_acca_models.CaOpinionEvidence.OPINION_DISPOSITION
            if o.is_supreme
            else ca_acca_models.CaOpinionEvidence.PUBLICATION_STATUS
        )
    )
    publication_status = Maybe(
        "is_supreme",
        yes_declaration=None,
        no_declaration=FuzzyChoice(
            [
                status
                for status in ca_acca_vocab.CaPublicationStatus
                if status.published
            ]
        ),
    )
    case_name = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("case_name"),
        no_declaration=None,
    )
    case_citation = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("citation"),
        no_declaration=None,
    )
    disposition_description = Maybe(
        "is_supreme",
        yes_declaration=FuzzyChoice(_SUPREME_OPINION_DISPOSITIONS),
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=Faker("text"),
            no_declaration=None,
        ),
    )
    disposition_date = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    disposition_type = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    author = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    participants = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    date_filed = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    date_terminated = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    trial_court_case_numbers = List([Faker("federal_district_docket_number")])
    supreme_court_case_number = Maybe(
        "is_supreme",
        yes_declaration=None,
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=LazyFunction(
                lambda: (
                    f"{_COURT_PREFIXES[CACourtID.SUPREME_COURT]}{randgen.randint(1, 999_999):06}"
                )
            ),
            no_declaration=None,
        ),
    )
    source_url = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("url"),
        no_declaration=None,
    )


class CaAppDocket(_CaseFactory):
    """Main output model -- a complete California appellate case docket.

    Fields the model marks as Supreme Court only or Court of Appeal only are
    populated only for that kind of court.
    """

    class Meta:
        model = ca_acca_models.CaAppDocket

    case_name = Faker("case_name")
    case_type = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    division = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    date_filed = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    date_terminated = Maybe(
        "is_supreme",
        yes_declaration=None,
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=FuzzyDate(date(2000, 1, 1)),
            no_declaration=None,
        ),
    )
    case_status = Maybe(
        "is_supreme",
        yes_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=Faker("text"),
            no_declaration=None,
        ),
        no_declaration=None,
    )
    date_argued = Maybe(
        "is_supreme",
        yes_declaration=None,
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=Faker("date", pattern="%m/%d/%Y"),
            no_declaration=None,
        ),
    )
    issues = Maybe(
        "is_supreme",
        yes_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=Faker("text"),
            no_declaration=None,
        ),
        no_declaration=None,
    )
    case_citation = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("citation"),
        no_declaration=None,
    )
    coa_case_numbers = Maybe(
        "is_supreme",
        yes_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=List(
                [
                    LazyFunction(
                        lambda: (
                            f"{_COURT_PREFIXES[CACourtID(randgen.choice(APPEAL_COURT_IDS))]}{randgen.randint(1, 999_999):06}"
                        )
                    )
                ]
            ),
            no_declaration=LazyFunction(list),
        ),
        no_declaration=LazyFunction(list),
    )
    cross_referenced_cases = List([SubFactory(CaAppCrossReferencedCase)])
    supreme_court_case_number = Maybe(
        "is_supreme",
        yes_declaration=None,
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=LazyFunction(
                lambda: (
                    f"{_COURT_PREFIXES[CACourtID.SUPREME_COURT]}{randgen.randint(1, 999_999):06}"
                )
            ),
            no_declaration=None,
        ),
    )
    trial_court_case_numbers = Maybe(
        "is_supreme",
        yes_declaration=LazyFunction(list),
        no_declaration=List([Faker("federal_district_docket_number")]),
    )
    entries = List([SubFactory(CaAppDocketEntry)])
    scheduled_actions = Maybe(
        LazyAttribute(lambda o: o.court in COURTS_WITHOUT_SCHEDULED_ACTIONS),
        yes_declaration=LazyFunction(list),
        no_declaration=List([SubFactory(CaAppScheduledAction)]),
    )
    briefs = List([SubFactory(CaAppBrief)])
    dispositions = List([SubFactory(CaAppDisposition)])
    parties = List([SubFactory(CaAppParty)])
    trial_court_info = Maybe(
        "is_supreme",
        yes_declaration=None,
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=SubFactory(CaAppTrialCourtInfo),
            no_declaration=None,
        ),
    )
    lower_court_info = Maybe(
        "is_supreme",
        yes_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=SubFactory(CaAppLowerCourtInfo),
            no_declaration=None,
        ),
        no_declaration=None,
    )
    source_url = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("url"),
        no_declaration=None,
    )
    source_entry_point = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )
    subscription_urls = List([Faker("url")])


class CAScrapeRepresentativeFactory(Factory):
    """A normalized party representative."""

    class Meta:
        """Configures the factory to build normalized representatives."""

        model = CAScrapeRepresentative

    name = Faker("name")
    firm = None
    address = None


class CAScrapePartyFactory(Factory):
    """A normalized party with no representatives."""

    class Meta:
        """Configures the factory to build normalized parties."""

        model = CAScrapeParty

    name = Faker("name")
    party_type = ScrapePartyType.UNKNOWN
    party_type_raw = "Petitioner and Appellant"
    pro_se = False
    address = None
    representatives = LazyFunction(list)


class CAScrapeDocumentFactory(Factory):
    """A normalized court order."""

    class Meta:
        """Configures the factory to build normalized documents."""

        model = CAScrapeDocument

    url = Faker("url")
    document_number = Sequence(lambda n: n)
    description = Faker("text", max_nb_chars=25)
    document_type_raw = "Order"
    document_type = ca_acca_models.CaDocumentType.ORDER
    filed_by = None
    date_filed = None


class CAScrapeDocketEntryFactory(Factory):
    """A normalized docket entry with no filers or attachments."""

    class Meta:
        """Configures the factory to build normalized docket entries."""

        model = CAScrapeDocketEntry

    date_filed = FuzzyDate(date(2000, 1, 1))
    entry_type = ScrapeDocketEntryType.UNKNOWN
    description = Faker("text", max_nb_chars=25)
    notes = None
    note_index = 0
    filed_by = LazyFunction(list)
    attachments = LazyFunction(list)


class CAScrapeDocketTransferFactory(Factory):
    """An inbound appeal transfer from a Court of Appeal."""

    class Meta:
        """Configures the factory to build normalized case transfers."""

        model = DocketTransfer

    direction = TransferDirection.INBOUND
    reason = TransferReason.APPEAL
    court_id = CACourtID.THIRD_COA
    docket_number = Sequence(lambda n: f"C{n + 100000}")


class _CAScrapeDocketFactory(Factory):
    """The fields every normalized docket carries."""

    class Meta:
        """Keeps the factory from being built directly."""

        abstract = True

    case_name = Faker("case_name")
    case_name_full = LazyAttribute(lambda o: o.case_name)
    case_name_short = LazyAttribute(lambda o: o.case_name)
    date_filed = FuzzyDate(date(2000, 1, 1))
    date_argued = None
    docket_type = DocketType.UNKNOWN
    citation = None
    entries = LazyFunction(list)
    parties = LazyFunction(list)
    transfers = LazyFunction(list)
    cross_referenced_cases = LazyFunction(list)
    dispositions = LazyFunction(list)


class CAScrapeSCDocketFactory(_CAScrapeDocketFactory):
    """A normalized Supreme Court docket."""

    class Meta:
        """Configures the factory to build normalized Supreme Court dockets."""

        model = CAScrapeSCDocket

    court_id = CACourtID.SUPREME_COURT
    docket_number = Sequence(lambda n: f"S{n + 100000}")
    status = None
    issues = None
    lower_court_info = None


class CAScrapeCoADocketFactory(_CAScrapeDocketFactory):
    """A normalized Court of Appeal docket."""

    class Meta:
        """Configures the factory to build normalized Court of Appeal dockets."""

        model = CAScrapeCoADocket

    court_id = CACourtID.THIRD_COA
    docket_number = Sequence(lambda n: f"C{n + 100000}")
    date_terminated = None
    trial_court_info = None
