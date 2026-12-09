"""Factories for mocking output of California Juriscraper modules."""

from datetime import date, timedelta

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
from juriscraper.state.california.supreme_courts_ca_gov import (
    models as ca_sc_models,
)
from juriscraper.state.california.supreme_courts_ca_gov import (
    vocabularies as ca_sc_vocab,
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
from cl.corpus_importer.state.california.utils import CACourtID
from cl.corpus_importer.state.test_utils import PydanticConstructFactory
from cl.tests.providers import LegalProvider

Faker.add_provider(LegalProvider)

SUPREME_COURT_ID = "cal"
"""Juriscraper's court ID for the California Supreme Court."""

APPEAL_COURT_IDS = [
    court_id
    for court_id in ca_acca_models.COURT_IDS
    if court_id != SUPREME_COURT_ID
]
"""Juriscraper's court IDs for the Courts of Appeal."""

COURTS_WITHOUT_SCHEDULED_ACTIONS = frozenset(
    {SUPREME_COURT_ID, "calctapp_3rd", "calctapp_5th"}
)
"""Courts whose case pages carry no "Future Scheduled Actions" tab."""

_COURT_PREFIXES = {
    court_id: prefix
    for prefix, (_, court_id) in ca_acca_models.COURT_CONFIG.items()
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

    court = FuzzyChoice(list(ca_acca_models.COURT_IDS))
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
                f"{_COURT_PREFIXES[randgen.choice(APPEAL_COURT_IDS)]}{randgen.randint(1, 999_999):06}"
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
            f"{_COURT_PREFIXES[randgen.choice(list(ca_acca_models.COURT_IDS))]}{randgen.randint(1, 999_999):06}"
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
            else f"{ca_acca_models.BASE_URL}/documents/{o.docket_number}.{o.file_format}"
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
                    f"{_COURT_PREFIXES[SUPREME_COURT_ID]}{randgen.randint(1, 999_999):06}"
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
                            f"{_COURT_PREFIXES[randgen.choice(APPEAL_COURT_IDS)]}{randgen.randint(1, 999_999):06}"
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
                    f"{_COURT_PREFIXES[SUPREME_COURT_ID]}{randgen.randint(1, 999_999):06}"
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


class _ArgumentSessionFactory(PydanticConstructFactory):
    """Gives a model the dates, title and type of one oral argument session.

    The session ends the same day it starts unless ``multi_day`` is set, and
    its title is built from its dates and type.
    """

    class Meta:
        abstract = True

    class Params:
        multi_day = FuzzyChoice((True, False))

    date_session_start = FuzzyDate(date(2010, 1, 1))
    date_session_end = LazyAttribute(
        lambda o: o.date_session_start + timedelta(days=int(o.multi_day))
    )
    session_type = FuzzyChoice(ca_sc_models.CalSupremeSessionType)
    session_title = LazyAttribute(
        lambda o: " ".join(
            (
                (
                    f"{o.date_session_start:%B} {o.date_session_start.day},"
                    f" {o.date_session_start.year}"
                    if not o.multi_day
                    else f"{o.date_session_start:%B} {o.date_session_start.day}"
                    f" and {o.date_session_end:%B} {o.date_session_end.day},"
                    f" {o.date_session_end.year}"
                ),
                (
                    "Oral Argument Cases"
                    if o.session_type
                    == ca_sc_models.CalSupremeSessionType.REGULAR
                    else f"{o.session_type.value.title()} Session"
                ),
            )
        )
    )


class _CalSupremeCaseFactory(_CaseFactory):
    """Gives a model the court and docket number of a case on the briefs site."""

    class Meta:
        abstract = True

    court = FuzzyChoice(list(ca_sc_models.COURT_IDS))


class CalSupremeSessionDocument(PydanticConstructFactory):
    """A session-level document the court linked above the case listings."""

    class Meta:
        model = ca_sc_models.CalSupremeSessionDocument

    description = Faker("text")
    url = Faker("url")
    filename = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("file_name", extension="pdf"),
        no_declaration=None,
    )


class CalSupremeArgumentSession(_ArgumentSessionFactory):
    """One oral argument session listed on the briefs index."""

    class Meta:
        model = ca_sc_models.CalSupremeArgumentSession

    court = SUPREME_COURT_ID
    session_note = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    documents = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=List([SubFactory(CalSupremeSessionDocument)]),
        no_declaration=LazyFunction(list),
    )
    source_url = Faker("url")


class CalSupremeBrief(PydanticConstructFactory):
    """A single brief (or letter, motion, or notice) filed in a case.

    ``filename`` is present exactly when ``url`` is, and ``document_type_raw``
    is the coded ``document_type``'s own text when there is one.
    """

    class Meta:
        model = ca_sc_models.CalSupremeBrief

    document_number = Faker("pyint", min_value=1)
    description = Faker("text")
    document_type = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyChoice(ca_sc_vocab.CaBriefDocumentType),
        no_declaration=None,
    )
    document_type_raw = Maybe(
        "document_type",
        yes_declaration=LazyAttribute(lambda o: o.document_type.value),
        no_declaration=Faker("text"),
    )
    filed_by = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    date_filed = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    url = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("url"),
        no_declaration=None,
    )
    filename = Maybe(
        "url",
        yes_declaration=Faker("file_name", extension="pdf"),
        no_declaration=None,
    )


class CalSupremeBriefCase(_CalSupremeCaseFactory, _ArgumentSessionFactory):
    """A case's brief listing under one oral argument session.

    A case's argument date is known only when its session ran a single day.
    """

    class Meta:
        model = ca_sc_models.CalSupremeBriefCase

    case_name = Faker("case_name")
    heading_raw = LazyAttribute(lambda o: f"{o.docket_number} - {o.case_name}")
    date_argued = Maybe(
        "multi_day",
        yes_declaration=None,
        no_declaration=LazyAttribute(lambda o: o.date_session_start),
    )
    consolidated_with = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=List(
            [
                LazyFunction(
                    lambda: (
                        f"{_COURT_PREFIXES[randgen.choice(list(ca_sc_models.COURT_IDS))]}{randgen.randint(1, 999_999):06}"
                    )
                )
            ]
        ),
        no_declaration=LazyFunction(list),
    )
    notes = Maybe(
        "consolidated_with",
        yes_declaration=LazyAttribute(
            lambda o: f"(Consolidated with {', '.join(o.consolidated_with)})"
        ),
        no_declaration=Maybe(
            FuzzyChoice((True, False)),
            yes_declaration=Faker("text"),
            no_declaration=None,
        ),
    )
    briefs = List([SubFactory(CalSupremeBrief, document_number=1)])
    source_url = Faker("url")
    source_entry_point = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CalSupremeDownloadedBrief(_CalSupremeCaseFactory):
    """Archive record for a downloaded brief PDF."""

    class Meta:
        model = ca_sc_models.CalSupremeDownloadedBrief

    document_number = Faker("pyint", min_value=1)
    description = Faker("text")
    date_filed = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    brief_url = Faker("url")
    local_path = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CAScrapeRepresentativeFactory(Factory):
    """A normalized party representative."""

    class Meta:
        model = CAScrapeRepresentative

    name = Faker("name")
    firm = None
    address = None


class CAScrapePartyFactory(Factory):
    """A normalized party with no representatives."""

    class Meta:
        model = CAScrapeParty

    name = Faker("name")
    party_type = ScrapePartyType.UNKNOWN
    party_type_raw = "Petitioner and Appellant"
    pro_se = False
    address = None
    representatives = LazyFunction(list)


class CAScrapeDocumentFactory(Factory):
    """A normalized brief document."""

    class Meta:
        model = CAScrapeDocument

    url = Faker("url")
    document_number = Sequence(lambda n: n)
    description = Faker("text", max_nb_chars=25)
    document_type_raw = "Opening Brief on the Merits"
    document_type = ca_sc_vocab.CaBriefDocumentType.OPENING_BRIEF_ON_THE_MERITS
    filed_by = None
    date_filed = None


class CAScrapeDocketEntryFactory(Factory):
    """A normalized docket entry with no filers or attachments."""

    class Meta:
        model = CAScrapeDocketEntry

    date_filed = FuzzyDate(date(2000, 1, 1))
    entry_type = ScrapeDocketEntryType.UNKNOWN
    description = Faker("text", max_nb_chars=25)
    notes = None
    filed_by = LazyFunction(list)
    attachments = LazyFunction(list)


class CAScrapeDocketTransferFactory(Factory):
    """An inbound appeal transfer from a Court of Appeal."""

    class Meta:
        model = DocketTransfer

    direction = TransferDirection.INBOUND
    reason = TransferReason.APPEAL
    court_id = CACourtID.THIRD_COA
    docket_number = Sequence(lambda n: f"C{n + 100000}")


class _CAScrapeDocketFactory(Factory):
    """The fields every normalized docket carries."""

    class Meta:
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
        model = CAScrapeSCDocket

    court_id = CACourtID.SUPREME_COURT
    docket_number = Sequence(lambda n: f"S{n + 100000}")
    status = None
    issues = None
    lower_court_info = None


class CAScrapeCoADocketFactory(_CAScrapeDocketFactory):
    """A normalized Court of Appeal docket."""

    class Meta:
        model = CAScrapeCoADocket

    court_id = CACourtID.THIRD_COA
    docket_number = Sequence(lambda n: f"C{n + 100000}")
    date_terminated = None
    trial_court_info = None
