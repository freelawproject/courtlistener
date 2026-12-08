"""Factories for mocking output of California Juriscraper modules."""

from datetime import date

from factory import Maybe, SelfAttribute
from factory.declarations import List, SubFactory
from factory.faker import Faker
from factory.fuzzy import FuzzyChoice, FuzzyDate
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

from cl.corpus_importer.state.california.utils import CA_COURT_ID_MAP
from cl.corpus_importer.state.test_utils import PydanticConstructFactory
from cl.tests.providers import LegalProvider

Faker.add_provider(LegalProvider)


class CaAppCaseUnavailable(PydanticConstructFactory):
    """Yielded when a speculative case number search returns 'Case Not Found'."""

    class Meta:
        model = ca_acca_models.CaAppCaseUnavailable

    docket_number = Faker("federal_district_docket_number")
    court = FuzzyChoice(iter(CA_COURT_ID_MAP.values()))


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
    attorneys = List([SubFactory(Faker, provider="name")])
    pro_per = FuzzyChoice((True, False))


class CaAppBriefNotesCredit(PydanticConstructFactory):
    """A party/attorney credit recovered from the Briefs ``Notes`` cell."""

    class Meta:
        model = ca_acca_models.CaAppBriefNotesCredit

    party = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("name"),
        no_declaration=None,
    )
    attorneys = List([SubFactory(Faker, provider="name")])


class CaAppBrief(PydanticConstructFactory):
    """A brief filing record from the Briefs tab."""

    class Meta:
        model = ca_acca_models.CaAppBrief

    brief_type = Faker("text")
    date_filed = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    date_due = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=SubFactory(
            FuzzyDate,
            start_date=SelfAttribute("date_filed"),
        ),
        no_declaration=None,
    )
    filed_by = List([SubFactory(CaAppBriefParty)])
    notes_filed_by = List([SubFactory(CaAppBriefNotesCredit)])
    notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )


class CaAppDisposition(PydanticConstructFactory):
    """Disposition information. Structure differs between SC and CoA."""

    class Meta:
        model = ca_acca_models.CaAppDisposition

    description = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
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
    disposition_notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    publication_status = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyChoice(ca_acca_vocab.CaPublicationStatus),
        no_declaration=None,
    )
    publication_status_raw = Maybe(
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
    """A party in the case."""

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
    attorneys = List([SubFactory(CaAppAttorney)])
    pro_per = FuzzyChoice((True, False))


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
        yes_declaration=Faker("federal_district_docket_number"),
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

    docket_number = Faker("federal_district_docket_number")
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


class CaDocument(PydanticConstructFactory):
    """A document archived from a case summary page."""

    class Meta:
        model = ca_acca_models.CaDocument

    docket_number = Faker("federal_district_docket_number")
    court = FuzzyChoice(iter(CA_COURT_ID_MAP.values()))
    document_type = FuzzyChoice(ca_acca_models.CaDocumentType)
    file_format = Faker("pystr")
    source_collection = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyChoice(ca_acca_models.CaOpinionCollection),
        no_declaration=None,
    )
    source_url = Faker("url")
    local_path = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CaUnavailableOpinion(PydanticConstructFactory):
    """A published opinion the site records but offers no file for."""

    class Meta:
        model = ca_acca_models.CaUnavailableOpinion

    docket_number = Faker("federal_district_docket_number")
    court = FuzzyChoice(iter(CA_COURT_ID_MAP.values()))
    evidence = FuzzyChoice(ca_acca_models.CaOpinionEvidence)
    publication_status = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyChoice(ca_acca_vocab.CaPublicationStatus),
        no_declaration=None,
    )
    publication_status_raw = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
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
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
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
    trial_court_case_numbers = List(
        [SubFactory(Faker, provider="federal_district_docket_number")]
    )
    supreme_court_case_number = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("federal_district_docket_number"),
        no_declaration=None,
    )
    source_url = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("url"),
        no_declaration=None,
    )


class CaAppDocket(PydanticConstructFactory):
    """Main output model -- a complete California appellate case docket."""

    class Meta:
        model = ca_acca_models.CaAppDocket

    docket_number = Faker("federal_district_docket_number")
    court = FuzzyChoice(iter(CA_COURT_ID_MAP.values()))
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
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    case_status = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    date_argued = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    issues = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    case_citation = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("citation"),
        no_declaration=None,
    )
    coa_case_numbers = List(
        [SubFactory(Faker, provider="federal_district_docket_number")]
    )
    cross_referenced_cases = List([SubFactory(CaAppCrossReferencedCase)])
    supreme_court_case_number = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("federal_district_docket_number"),
        no_declaration=None,
    )
    trial_court_case_numbers = List(
        [SubFactory(Faker, provider="federal_district_docket_number")]
    )
    entries = List([SubFactory(CaAppDocketEntry)])
    scheduled_actions = List([SubFactory(CaAppScheduledAction)])
    briefs = List([SubFactory(CaAppBrief)])
    dispositions = List([SubFactory(CaAppDisposition)])
    parties = List([SubFactory(CaAppParty)])
    trial_court_info = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=SubFactory(CaAppTrialCourtInfo),
        no_declaration=None,
    )
    lower_court_info = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=SubFactory(CaAppLowerCourtInfo),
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
    subscription_urls = List([SubFactory(Faker, provider="url")])


class CalSupremeSessionDocument(PydanticConstructFactory):
    """A session-level document the court linked above the case listings."""

    class Meta:
        model = ca_sc_models.CalSupremeSessionDocument

    description = Faker("text")
    url = Faker("url")
    filename = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CalSupremeArgumentSession(PydanticConstructFactory):
    """One oral argument session listed on the briefs index."""

    class Meta:
        model = ca_sc_models.CalSupremeArgumentSession

    court = FuzzyChoice(("cal",))
    session_title = Faker("text")
    date_session_start = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    date_session_end = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    session_type = FuzzyChoice(ca_sc_models.CalSupremeSessionType)
    session_note = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    documents = List([SubFactory(CalSupremeSessionDocument)])
    source_url = Faker("url")


class CalSupremeBrief(PydanticConstructFactory):
    """A single brief (or letter, motion, or notice) filed in a case."""

    class Meta:
        model = ca_sc_models.CalSupremeBrief

    document_number = Faker("pyint")
    description = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    document_type_raw = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )
    document_type = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyChoice(ca_sc_vocab.CodedBriefDocumentType),
        no_declaration=None,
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
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CalSupremeBriefCase(PydanticConstructFactory):
    """A case's brief listing under one oral argument session."""

    class Meta:
        model = ca_sc_models.CalSupremeBriefCase

    court = FuzzyChoice(("cal",))
    docket_number = Faker("federal_district_docket_number")
    case_name = Faker("case_name")
    heading_raw = Faker("text")
    date_argued = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=FuzzyDate(date(2000, 1, 1)),
        no_declaration=None,
    )
    date_session_start = FuzzyDate(date(2000, 1, 1))
    date_session_end = FuzzyDate(date(2000, 1, 1))
    session_title = Faker("text")
    session_type = FuzzyChoice(ca_sc_models.CalSupremeSessionType)
    notes = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("text"),
        no_declaration=None,
    )
    consolidated_with = List(
        [SubFactory(Faker, provider="federal_district_docket_number")]
    )
    briefs = List([SubFactory(CalSupremeBrief)])
    source_url = Faker("url")
    source_entry_point = Maybe(
        FuzzyChoice((True, False)),
        yes_declaration=Faker("pystr"),
        no_declaration=None,
    )


class CalSupremeDownloadedBrief(PydanticConstructFactory):
    """Archive record for a downloaded brief PDF."""

    class Meta:
        model = ca_sc_models.CalSupremeDownloadedBrief

    court = FuzzyChoice(("cal",))
    docket_number = Faker("federal_district_docket_number")
    document_number = Faker("pyint")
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
