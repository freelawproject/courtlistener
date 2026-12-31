"""Tests for California utilities and mergers."""

from datetime import date
from typing import Any, cast
from unittest import mock

from juriscraper.state.california.appellatecases_courtinfo_ca_gov.models import (
    CaAppBrief,
    CaAppCoaCaseLink,
    CaAppDocketEntry,
    CaAppLowerCourtInfo,
    CaAppTrialCourtRef,
    CaDocumentType,
)
from juriscraper.state.docket import (
    DocketEntryType as ScrapeDocketEntryType,
)
from juriscraper.state.docket import (
    DocketTransfer,
    TransferDirection,
    TransferReason,
)
lazy from django.db.models import QuerySet

from cl.corpus_importer.state.california import factories as scrape_factories
from cl.corpus_importer.state.california.factories import (
    CAScrapeCoADocketFactory,
    CAScrapeDocketEntryFactory,
    CAScrapeDocketTransferFactory,
    CAScrapeDocumentFactory,
    CAScrapePartyFactory,
    CAScrapeRepresentativeFactory,
    CAScrapeSCDocketFactory,
)
from cl.corpus_importer.state.california.mergers import (
    CACoADocketMerger,
    CASCDocketMerger,
)
from cl.corpus_importer.state.california.scrape import (
    BaseCAScrapeDocket,
    CAScrapeDocument,
    CAScrapeSCDocket,
)
from cl.corpus_importer.state.california.utils import (
    CACourtID,
    make_docket_number_core,
)
from cl.people_db.models import Party, PartyType
from cl.search.factories import CourtFactory, DocketFactory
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
from cl.tests.cases import TestCase
lazy from cl.corpus_importer.state.utils import MergeResult


class CaliforniaUtilsTest(TestCase):
    """Test California docket-number normalization."""

    def test_docket_number_core(self) -> None:
        """Check accepted numbers, court prefixes, and invalid input."""
        self.assertEqual(make_docket_number_core("S192014"), "s192014")
        self.assertEqual(
            make_docket_number_core(
                "S192014", court_id=CACourtID.SUPREME_COURT
            ),
            "s192014",
        )
        self.assertEqual(
            make_docket_number_core(
                "C200145", court_id=CACourtID.SUPREME_COURT
            ),
            "",
        )
        self.assertEqual(
            # pyrefly:ignore[bad-argument-type]
            make_docket_number_core("Meowdy, partner", court_id="tx"),
            "",
        )
        self.assertEqual(
            make_docket_number_core("C200145", court_id=CACourtID.THIRD_COA),
            "c200145",
        )
        self.assertEqual(
            make_docket_number_core("S198314", court_id=CACourtID.SECOND_COA),
            "",
        )
        self.assertEqual(make_docket_number_core("WR-70,849-04"), "")

        self.assertEqual(
            make_docket_number_core("Case Number: S123456"),
            "s123456",
        )
        self.assertEqual(
            make_docket_number_core(
                "Case Number: G201137; F200145",
                court_id=CACourtID.FIFTH_COA,
            ),
            "f200145",
        )

        self.assertEqual(make_docket_number_core("garbage text"), "")


class CaliforniaMergerTestCase(TestCase):
    """Shared courts and helpers for the California merger tests."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the Supreme Court and the First and Third District Courts of Appeal."""
        cls.cal = CourtFactory.create(id=CACourtID.SUPREME_COURT)
        cls.calctapp3d = CourtFactory.create(id=CACourtID.THIRD_COA)
        cls.calctapp1d = CourtFactory.create(id=CACourtID.FIRST_COA)

    @staticmethod
    def merged_docket(result: MergeResult) -> Docket:
        """The docket a merge created."""
        return Docket.objects.get(pk=next(iter(result.creates["Docket"])))

    @staticmethod
    def entries(docket: Docket) -> QuerySet[CaliforniaDocketEntry]:
        """The docket's California docket entries."""
        return CaliforniaDocketEntry.objects.filter(docket=docket)

    @staticmethod
    def oci(docket: Docket) -> OriginatingCourtInformation:
        """The docket's originating court information."""
        return OriginatingCourtInformation.objects.get(docket=docket)

    def merge_sc(self, **kwargs: Any) -> tuple[MergeResult, Docket]:
        """Merge a new Supreme Court docket and return the result and docket."""
        result = CASCDocketMerger(
            CAScrapeSCDocketFactory.create(**kwargs), params=None
        ).merge()
        self.assertTrue(result.success)
        return result, self.merged_docket(result)

    def merge_coa(self, **kwargs: Any) -> tuple[MergeResult, Docket]:
        """Merge a new Court of Appeal docket and return the result and docket."""
        result = CACoADocketMerger(
            CAScrapeCoADocketFactory.create(**kwargs), params=None
        ).merge()
        self.assertTrue(result.success)
        return result, self.merged_docket(result)

    def merge_scraped_sc(self, **kwargs: Any) -> tuple[MergeResult, Docket]:
        """Normalize and merge Supreme Court docket S123456 as Juriscraper returns it, and return the result and docket."""
        fields: dict[str, Any] = {
            "court": CACourtID.SUPREME_COURT,
            "docket_number": "S123456",
            "coa_case_numbers": [],
            "lower_court_info": None,
            "entries": [],
            "briefs": [],
            "parties": [],
        }
        scrape = cast(
            "CAScrapeSCDocket",
            BaseCAScrapeDocket.from_scrape(
                scrape_factories.CaAppDocket.create(**{**fields, **kwargs})
            ),
        )
        result = CASCDocketMerger(scrape, params=None).merge()
        self.assertTrue(result.success)
        return result, Docket.objects.get(docket_number="S123456")


class CaliforniaDocketMergerTest(CaliforniaMergerTestCase):
    """Tests for merging California dockets."""

    def test_merge_creates_sc_docket(self) -> None:
        """Does merging a Supreme Court case create a docket with the scrape's values?"""
        scrape = CAScrapeSCDocketFactory.create(
            docket_number="S123456",
            date_argued=date(2024, 3, 4),
            issues="Whether the lower court erred.",
            entries=[
                CAScrapeDocketEntryFactory.create(date_filed=date(2023, 1, 2)),
                CAScrapeDocketEntryFactory.create(date_filed=date(2023, 5, 6)),
            ],
        )

        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        docket = self.merged_docket(result)
        self.assertEqual(docket.court_id, CACourtID.SUPREME_COURT)
        self.assertEqual(docket.docket_number, "S123456")
        self.assertEqual(docket.docket_number_raw, "S123456")
        self.assertEqual(docket.docket_number_core, "s123456")
        self.assertEqual(docket.case_name, scrape.case_name)
        self.assertEqual(docket.date_filed, scrape.date_filed)
        self.assertEqual(docket.date_argued, date(2024, 3, 4))
        self.assertEqual(docket.date_last_filing, date(2023, 5, 6))
        self.assertEqual(docket.cause, "Whether the lower court erred.")
        self.assertEqual(docket.source, Docket.SCRAPER)

    def test_merge_creates_coa_docket(self) -> None:
        """Does merging a Court of Appeal case create a docket with its termination date?"""
        _, docket = self.merge_coa(
            docket_number="C654321", date_terminated=date(2022, 2, 3)
        )

        self.assertEqual(docket.court_id, CACourtID.THIRD_COA)
        self.assertEqual(docket.docket_number_core, "c654321")
        self.assertEqual(docket.date_terminated, date(2022, 2, 3))

    def test_merge_without_entries_uses_date_filed(self) -> None:
        """Does a docket with no entries take its last filing date from the date filed?"""
        _, docket = self.merge_sc(date_filed=date(2020, 7, 8), entries=[])

        self.assertEqual(docket.date_last_filing, date(2020, 7, 8))

    def test_merge_updates_existing_docket(self) -> None:
        """Does merging a case update the stored docket with its number instead of creating a second?"""
        existing = DocketFactory.create(
            court=self.cal,
            docket_number="S123456",
            docket_number_raw="S123456",
            docket_number_core="s123456",
            pacer_case_id=None,
            source=Docket.SCRAPER,
        )
        scrape = CAScrapeSCDocketFactory.create(docket_number="S123456")

        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertEqual(result.updates["Docket"], {existing.pk})
        self.assertNotIn("Docket", result.creates)
        existing.refresh_from_db()
        self.assertEqual(existing.case_name, scrape.case_name)

    def test_merge_brief_listing_keeps_docket_facts(self) -> None:
        """Does merging the Supreme Court's brief listing, which lacks the docket's dates and issues, keep the ones a full docket scrape stored?"""
        full = CAScrapeSCDocketFactory.create(
            date_filed=date(2023, 1, 2),
            date_argued=date(2024, 3, 4),
            issues="Whether the lower court erred.",
            entries=[
                CAScrapeDocketEntryFactory.create(date_filed=date(2023, 5, 6))
            ],
        )
        docket = self.merged_docket(
            CASCDocketMerger(full, params=None).merge()
        )
        briefs = CAScrapeSCDocketFactory.create(
            docket_number=full.docket_number,
            date_filed=None,
            date_argued=None,
            issues=None,
            entries=[
                CAScrapeDocketEntryFactory.create(
                    date_filed=date(2023, 3, 4),
                    entry_type=ScrapeDocketEntryType.BRIEF,
                )
            ],
        )

        result = CASCDocketMerger(briefs, params=None).merge()

        self.assertTrue(result.success)
        docket.refresh_from_db()
        self.assertEqual(docket.date_filed, date(2023, 1, 2))
        self.assertEqual(docket.date_argued, date(2024, 3, 4))
        self.assertEqual(docket.date_last_filing, date(2023, 5, 6))
        self.assertEqual(docket.cause, "Whether the lower court erred.")

    def test_merge_moves_aggregate_court_docket_into_district(self) -> None:
        """Does a Court of Appeal case match a docket stored under the aggregate Court of Appeal and move it into its district?"""
        aggregate = CourtFactory.create(id=CACourtID.COA)
        existing = DocketFactory.create(
            court=aggregate,
            docket_number="C123456",
            docket_number_raw="C123456",
            docket_number_core="c123456",
            pacer_case_id=None,
            source=Docket.SCRAPER,
        )

        result = CACoADocketMerger(
            CAScrapeCoADocketFactory.create(docket_number="C123456"),
            params=None,
        ).merge()

        self.assertTrue(result.success)
        self.assertEqual(result.updates["Docket"], {existing.pk})
        existing.refresh_from_db()
        self.assertEqual(existing.court_id, CACourtID.THIRD_COA)

    def test_merge_prefers_district_docket_over_aggregate(self) -> None:
        """Does a Court of Appeal case match the docket in its district rather than one in the aggregate court?"""
        aggregate = CourtFactory.create(id=CACourtID.COA)
        for court in (aggregate, self.calctapp3d):
            DocketFactory.create(
                court=court,
                docket_number="C123456",
                docket_number_raw="C123456",
                docket_number_core="c123456",
                pacer_case_id=None,
                source=Docket.SCRAPER,
            )

        result = CACoADocketMerger(
            CAScrapeCoADocketFactory.create(docket_number="C123456"),
            params=None,
        ).merge()

        self.assertTrue(result.success)
        self.assertEqual(
            Docket.objects.get(
                pk=next(iter(result.updates["Docket"]))
            ).court_id,
            CACourtID.THIRD_COA,
        )

    def test_merge_supreme_court_ignores_aggregate_court(self) -> None:
        """Does a Supreme Court case ignore a docket with its number in the aggregate Court of Appeal?"""
        aggregate = CourtFactory.create(id=CACourtID.COA)
        DocketFactory.create(
            court=aggregate,
            docket_number="S123456",
            docket_number_raw="S123456",
            docket_number_core="s123456",
            pacer_case_id=None,
            source=Docket.SCRAPER,
        )

        result, docket = self.merge_sc(docket_number="S123456")

        self.assertEqual(docket.court_id, CACourtID.SUPREME_COURT)
        self.assertEqual(
            Docket.objects.filter(docket_number="S123456").count(), 2
        )

    def test_merge_does_not_match_other_court(self) -> None:
        """Does a docket number shared with another court get its own docket?"""
        DocketFactory.create(
            court=self.calctapp3d,
            docket_number="S123456",
            docket_number_core="s123456",
            pacer_case_id=None,
            source=Docket.SCRAPER,
        )

        result, docket = self.merge_sc(docket_number="S123456")

        self.assertEqual(docket.court_id, CACourtID.SUPREME_COURT)
        self.assertEqual(
            Docket.objects.filter(docket_number="S123456").count(), 2
        )

    def test_merge_refuses_unusable_docket_number(self) -> None:
        """Is a docket whose number holds no California docket number refused instead of created?"""
        before = Docket.objects.count()

        for docket_number in ("garbage", "A123456", ""):
            with self.subTest(docket_number=docket_number):
                result = CASCDocketMerger(
                    CAScrapeSCDocketFactory.create(
                        docket_number=docket_number
                    ),
                    params=None,
                ).merge()
                self.assertFalse(result.success)

        self.assertEqual(Docket.objects.count(), before)


class CaliforniaOriginatingCourtMergerTest(CaliforniaMergerTestCase):
    """Tests for the originating court data merged with California dockets."""

    def test_coa_creates_originating_court_information(self) -> None:
        """Does a Court of Appeal case's trial court tab become originating court information?"""
        info = scrape_factories.CaAppTrialCourtInfo.create(
            trial_court_case_number="21CV000123",
            trial_court_judge="Hon. Pat Doe",
            judgment_date=date(2021, 9, 10),
        )

        _, docket = self.merge_coa(trial_court_info=info)

        oci = self.oci(docket)
        self.assertEqual(oci.docket_number, "21CV000123")
        self.assertEqual(oci.docket_number_raw, "21CV000123")
        self.assertEqual(oci.ordering_judge_str, "Hon. Pat Doe")
        self.assertEqual(oci.date_judgment, date(2021, 9, 10))

    def test_coa_without_trial_court_info_has_no_originating_court(
        self,
    ) -> None:
        """Does a Court of Appeal case with no trial court tab get no originating court information?"""
        _, docket = self.merge_coa(trial_court_info=None)

        self.assertFalse(
            OriginatingCourtInformation.objects.filter(docket=docket).exists()
        )

    def test_sc_creates_originating_court_information_from_coa_case(
        self,
    ) -> None:
        """Does a Supreme Court case's Court of Appeal case become originating court information with the CoA disposition date?"""
        info = CaAppLowerCourtInfo.model_construct(
            coa_cases=[
                CaAppCoaCaseLink.model_construct(
                    district_division="Third",
                    docket_number="C111111",
                    case_link=None,
                    is_lead=True,
                )
            ],
            coa_disposition="Affirmed",
            coa_disposition_date=date(2023, 4, 5),
            trial_courts=[],
        )

        _, docket = self.merge_sc(lower_court_info=info)

        oci = self.oci(docket)
        self.assertEqual(oci.docket_number, "C111111")
        self.assertEqual(oci.docket_number_raw, "C111111")
        self.assertEqual(oci.date_judgment, date(2023, 4, 5))

    def test_sc_uses_lead_coa_case(self) -> None:
        """Does a Supreme Court case with several Court of Appeal cases take originating court information from the lead one, even when another sorts first?"""
        info = CaAppLowerCourtInfo.model_construct(
            coa_cases=[
                CaAppCoaCaseLink.model_construct(
                    district_division="First",
                    docket_number="A000001",
                    case_link=None,
                    is_lead=False,
                ),
                CaAppCoaCaseLink.model_construct(
                    district_division="Third",
                    docket_number="C000002",
                    case_link=None,
                    is_lead=True,
                ),
            ],
            coa_disposition=None,
            coa_disposition_date=None,
            trial_courts=[],
        )

        _, docket = self.merge_sc(lower_court_info=info)

        self.assertEqual(self.oci(docket).docket_number, "C000002")

    def test_sc_without_lead_coa_case_uses_first(self) -> None:
        """Does a Supreme Court case with no lead Court of Appeal case fall back to the first in sorted order?"""
        info = CaAppLowerCourtInfo.model_construct(
            coa_cases=[
                CaAppCoaCaseLink.model_construct(
                    district_division="Third",
                    docket_number="C000002",
                    case_link=None,
                    is_lead=False,
                ),
                CaAppCoaCaseLink.model_construct(
                    district_division="First",
                    docket_number="A000001",
                    case_link=None,
                    is_lead=False,
                ),
            ],
            coa_disposition=None,
            coa_disposition_date=None,
            trial_courts=[],
        )

        _, docket = self.merge_sc(lower_court_info=info)

        self.assertEqual(self.oci(docket).docket_number, "A000001")

    def test_sc_creates_trial_court_data_from_lead_trial_court(self) -> None:
        """Does a Supreme Court case's lead trial court become trial court data?"""
        CourtFactory.create(id="calsuppctla")
        info = CaAppLowerCourtInfo.model_construct(
            coa_cases=[],
            coa_disposition=None,
            coa_disposition_date=None,
            trial_courts=[
                CaAppTrialCourtRef.model_construct(
                    name="Alameda Superior Court",
                    case_number="22CV000001",
                    is_lead=False,
                ),
                CaAppTrialCourtRef.model_construct(
                    name="Los Angeles Superior Court",
                    case_number="19CV000002",
                    is_lead=True,
                ),
            ],
        )

        _, docket = self.merge_sc(lower_court_info=info)

        trial = TrialCourtData.objects.get(docket=docket)
        self.assertEqual(trial.docket_number_trial, "19CV000002")
        self.assertEqual(trial.docket_number_raw_trial, "19CV000002")
        self.assertEqual(trial.court_name, "Los Angeles Superior Court")
        self.assertEqual(trial.court_id, "calsuppctla")

    def test_sc_trial_court_data_without_court_match_has_no_court(
        self,
    ) -> None:
        """Is trial court data still created, with no court, when a trial court's name matches none or several courts?"""
        for matches in ([], ["calsuppctla", "calsuppctsd"]):
            with (
                self.subTest(matches=matches),
                mock.patch(
                    "cl.corpus_importer.state.california.mergers.courts_db.find_court_ids_by_name",
                    return_value=matches,
                ),
            ):
                info = CaAppLowerCourtInfo.model_construct(
                    coa_cases=[],
                    coa_disposition=None,
                    coa_disposition_date=None,
                    trial_courts=[
                        CaAppTrialCourtRef.model_construct(
                            name="Ambiguous Court",
                            case_number="19CV000002",
                            is_lead=True,
                        )
                    ],
                )

                _, docket = self.merge_sc(lower_court_info=info)

                trial = TrialCourtData.objects.get(docket=docket)
                self.assertIsNone(trial.court_id)
                self.assertEqual(trial.court_name, "Ambiguous Court")

    def test_trial_court_names(self) -> None:
        """Do Supreme Court trial court data and Court of Appeal transfers resolve the trial court names California prints, with their branches, to the county's court, and leave boards without one?"""
        for court_id, kind, county in (
            ("calsuppctsm", "Superior", "San Mateo"),
            ("calsuppctama", "Superior", "Amador"),
            ("calmunctsbd", "Municipal", "San Bernardino"),
            ("calsuppctla", "Superior", "Los Angeles"),
        ):
            CourtFactory.create(
                id=court_id,
                full_name=f"{kind} Court of California, County of {county}",
            )

        for name, expected in (
            (
                "San Mateo County Superior Court - Main (Redwood City)",
                "calsuppctsm",
            ),
            ("San Mateo County Juvenile Court", "calsuppctsm"),
            ("Amador Superior Court", "calsuppctama"),
            (
                "San Bernardino County Municipal Court Victorville Division",
                "calmunctsbd",
            ),
            ("Los Angeles Superior Court", "calsuppctla"),
            ("Public Utilities Commission", None),
        ):
            with self.subTest(name=name):
                _, docket = self.merge_sc(
                    lower_court_info=CaAppLowerCourtInfo.model_construct(
                        coa_cases=[],
                        coa_disposition=None,
                        coa_disposition_date=None,
                        trial_courts=[
                            CaAppTrialCourtRef.model_construct(
                                name=name, case_number="1", is_lead=True
                            )
                        ],
                    )
                )
                self.assertEqual(
                    TrialCourtData.objects.get(docket=docket).court_id,
                    expected,
                )

                scrape = BaseCAScrapeDocket.from_scrape(
                    scrape_factories.CaAppDocket.create(
                        court=CACourtID.THIRD_COA,
                        supreme_court_case_number=None,
                        trial_court_case_numbers=["1"],
                        trial_court_info=scrape_factories.CaAppTrialCourtInfo.create(
                            trial_court_name=name
                        ),
                    )
                )
                self.assertEqual(
                    [t.court_id for t in scrape.transfers],
                    [expected] if expected else [],
                )

    def test_sc_without_lower_court_info_has_neither(self) -> None:
        """Does a Supreme Court case with no lower court tab get no originating court data?"""
        _, docket = self.merge_sc(lower_court_info=None)

        self.assertFalse(TrialCourtData.objects.filter(docket=docket).exists())
        self.assertFalse(OriginatingCourtInformation.objects.exists())


class CaliforniaPartyMergerTest(CaliforniaMergerTestCase):
    """Tests for merging California parties."""

    def test_merge_creates_party_with_type_and_attorney(self) -> None:
        """Does merging a party create its type with role, pro se flag, and address, and its attorney with the firm and address?"""
        party = CAScrapePartyFactory.create(
            name="Acme Corp.",
            party_type_raw="Respondent",
            address="1 Main St",
            representatives=[
                CAScrapeRepresentativeFactory.create(
                    name="Jane Counsel",
                    firm="Counsel LLP",
                    address="2 Court St",
                )
            ],
        )

        _, docket = self.merge_sc(parties=[party])

        party_type = PartyType.objects.get(docket=docket)
        self.assertEqual(party_type.party.name, "Acme Corp.")
        self.assertEqual(party_type.name, "Respondent")
        self.assertEqual(party_type.pro_se, PartyType.PRO_SE_NO)
        self.assertEqual(party_type.extra_info, "1 Main St")
        attorney = party_type.party.attorneys.get()
        self.assertEqual(attorney.name, "Jane Counsel")
        self.assertEqual(attorney.contact_raw, "Counsel LLP\n2 Court St")

    def test_merge_pro_se_party(self) -> None:
        """Is a pro per party marked pro se?"""
        _, docket = self.merge_sc(
            parties=[CAScrapePartyFactory.create(pro_se=True)]
        )

        self.assertEqual(
            PartyType.objects.get(docket=docket).pro_se, PartyType.PRO_SE_YES
        )

    def test_merge_party_without_role_uses_normalized_type(self) -> None:
        """Does a party with no printed role fall back to the normalized party type's name?"""
        _, docket = self.merge_sc(
            parties=[CAScrapePartyFactory.create(party_type_raw="")]
        )

        self.assertEqual(PartyType.objects.get(docket=docket).name, "Unknown")

    def test_merge_truncates_long_role(self) -> None:
        """Is a role longer than `PartyType.name` truncated instead of failing the merge?"""
        _, docket = self.merge_sc(
            parties=[CAScrapePartyFactory.create(party_type_raw="R" * 150)]
        )

        self.assertEqual(PartyType.objects.get(docket=docket).name, "R" * 100)

    def test_remerge_is_idempotent(self) -> None:
        """Does merging the same case again leave its parties and attorneys as they were?"""
        scrape = CAScrapeSCDocketFactory.create(
            parties=[
                CAScrapePartyFactory.create(
                    representatives=[CAScrapeRepresentativeFactory.create()]
                ),
                CAScrapePartyFactory.create(),
            ]
        )
        first = CASCDocketMerger(scrape, params=None).merge()
        docket = self.merged_docket(first)
        counts = (Party.objects.count(), PartyType.objects.count())

        second = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(second.success)
        self.assertNotIn("Docket", second.creates)
        self.assertEqual(
            (Party.objects.count(), PartyType.objects.count()), counts
        )
        self.assertEqual(PartyType.objects.filter(docket=docket).count(), 2)

    def test_remerge_renames_changed_role_in_place(self) -> None:
        """Does a party whose printed role changed keep its party type?"""
        party = CAScrapePartyFactory.create(party_type_raw="Petitioner")
        scrape = CAScrapeSCDocketFactory.create(parties=[party])
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )
        party_type = PartyType.objects.get(docket=docket)

        party.party_type_raw = "Appellant"
        CASCDocketMerger(scrape, params=None).merge()

        party_type.refresh_from_db()
        self.assertEqual(party_type.name, "Appellant")
        self.assertEqual(PartyType.objects.filter(docket=docket).count(), 1)

    def test_merge_party_listed_repeatedly(self) -> None:
        """Does a party name listed under several roles, or several times under one role, get a party for each listing, which merging again keeps?"""
        parties = [
            scrape_factories.CaAppParty.create(
                name="A. R.",
                role=role,
                pro_per=False,
                attorneys=[
                    scrape_factories.CaAppAttorney.create(name=attorney)
                ],
            )
            for role, attorney in (
                ("Overview party", "Jane Counsel"),
                ("Overview party", "John Advocate"),
                ("Respondent", "Pat Lawyer"),
            )
        ]

        def stored(docket: Docket) -> set[tuple[int, str, str]]:
            """The primary key, role and attorney of each party on the docket."""
            return {
                (pt.party_id, pt.name, pt.party.attorneys.get().name)
                for pt in PartyType.objects.filter(docket=docket)
            }

        _, docket = self.merge_scraped_sc(parties=parties)
        first = stored(docket)

        self.assertEqual(
            {(role, attorney) for _, role, attorney in first},
            {
                ("Overview party", "Jane Counsel"),
                ("Overview party", "John Advocate"),
                ("Respondent", "Pat Lawyer"),
            },
        )

        self.merge_scraped_sc(parties=parties)

        self.assertEqual(stored(docket), first)

    def test_remerge_same_name_changed_role(self) -> None:
        """Does a party sharing its name with another on the docket keep its party when its role changes?"""
        kept = CAScrapePartyFactory.create(
            name="A. R.", party_type_raw="Petitioner"
        )
        changed = CAScrapePartyFactory.create(
            name="A. R.", party_type_raw="Respondent"
        )
        scrape = CAScrapeSCDocketFactory.create(parties=[kept, changed])
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )
        party_ids = dict(
            PartyType.objects.filter(docket=docket).values_list(
                "name", "party_id"
            )
        )

        changed.party_type_raw = "Appellant"
        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertEqual(
            dict(
                PartyType.objects.filter(docket=docket).values_list(
                    "name", "party_id"
                )
            ),
            {
                "Petitioner": party_ids["Petitioner"],
                "Appellant": party_ids["Respondent"],
            },
        )


class CaliforniaDocketEntryMergerTest(CaliforniaMergerTestCase):
    """Tests for merging California docket entries."""

    def test_merge_creates_entries(self) -> None:
        """Does merging a case create its entries with the scrape's values?"""
        _, docket = self.merge_sc(
            entries=[
                CAScrapeDocketEntryFactory.create(
                    date_filed=date(2023, 1, 2),
                    description="Petition for review filed",
                    notes="Fee paid",
                ),
                CAScrapeDocketEntryFactory.create(
                    date_filed=None,
                    description="Answer",
                    entry_type=ScrapeDocketEntryType.BRIEF,
                ),
            ]
        )

        entries = {e.description: e for e in self.entries(docket).all()}
        petition = entries["Petition for review filed"]
        self.assertEqual(petition.date_filed, date(2023, 1, 2))
        self.assertEqual(petition.notes, "Fee paid")
        self.assertFalse(petition.brief)
        answer = entries["Answer"]
        self.assertIsNone(answer.date_filed)
        self.assertEqual(answer.notes, "")
        self.assertTrue(answer.brief)

    def test_merge_same_brief_by_different_filers(self) -> None:
        """Do two parties filing the same brief on the same day get an entry each?"""
        briefs = [
            CAScrapeDocketEntryFactory.create(
                date_filed=date_filed,
                description="Amicus curiae brief",
                entry_type=ScrapeDocketEntryType.BRIEF,
                filed_by=[CAScrapePartyFactory.create(name=name)],
            )
            for date_filed in (date(2023, 1, 2), None)
            for name in ("Acme Corp.", "Beta LLC")
        ]

        _, docket = self.merge_sc(entries=briefs)

        self.assertEqual(self.entries(docket).count(), 4)

    def test_remerge_is_idempotent(self) -> None:
        """Does merging the same entries again leave them as they were?"""
        scrape = CAScrapeSCDocketFactory.create(
            entries=[
                CAScrapeDocketEntryFactory.create(),
                CAScrapeDocketEntryFactory.create(date_filed=None),
            ]
        )
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )

        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertNotIn("CaliforniaDocketEntry", result.creates)
        self.assertEqual(self.entries(docket).count(), 2)

    def test_remerge_keeps_entries_missing_from_scrape(self) -> None:
        """Does an entry absent from a later scrape stay on the docket?"""
        kept = CAScrapeDocketEntryFactory.create()
        scrape = CAScrapeSCDocketFactory.create(
            entries=[kept, CAScrapeDocketEntryFactory.create()]
        )
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )

        scrape.entries = [kept]
        CASCDocketMerger(scrape, params=None).merge()

        self.assertEqual(self.entries(docket).count(), 2)

    def test_remerge_updates_changed_notes_in_place(self) -> None:
        """Does an entry whose notes changed match its stored entry instead of creating another?"""
        entry = CAScrapeDocketEntryFactory.create(
            date_filed=date(2023, 1, 2), description="Order", notes="First"
        )
        scrape = CAScrapeSCDocketFactory.create(entries=[entry])
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )

        entry.notes = "Second"
        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertNotIn("CaliforniaDocketEntry", result.creates)
        self.assertEqual(self.entries(docket).get().notes, "Second")

    def test_merge_repeated_entries(self) -> None:
        """Do entries differing only in their notes, or not at all, get an entry each, and does merging again add only what the scrape gained?"""

        def entry(notes: str | None) -> CaAppDocketEntry:
            """A docket entry differing from the others only in its notes."""
            return scrape_factories.CaAppDocketEntry.create(
                date_filed=date(2023, 1, 2),
                description="Filed proof of service.",
                notes=notes,
            )

        def brief(notes: str | None) -> CaAppBrief:
            """A brief differing from the others only in its notes."""
            return scrape_factories.CaAppBrief.create(
                date_filed=date(2023, 1, 2),
                brief_type="Reply brief",
                filed_by=[],
                notes_filed_by=[],
                notes=notes,
            )

        def stored(docket: Docket) -> dict[int, tuple[str, str]]:
            """The description and notes of the docket's entries by primary key."""
            return {
                e.pk: (e.description, e.notes) for e in self.entries(docket)
            }

        entries = [entry(None), entry(None), entry("Volume 1")]
        briefs = [brief(None), brief(None), brief("Under seal")]
        _, docket = self.merge_scraped_sc(entries=entries, briefs=briefs)
        first = stored(docket)
        self.assertCountEqual(
            first.values(),
            [
                ("Filed proof of service.", ""),
                ("Filed proof of service.", ""),
                ("Filed proof of service.", "Volume 1"),
                ("Reply brief", ""),
                ("Reply brief", ""),
                ("Reply brief", "Under seal"),
            ],
        )

        self.merge_scraped_sc(entries=entries, briefs=briefs)
        self.assertEqual(stored(docket), first)

        # An unrelated entry without notes must not shift how repeats match.
        other = scrape_factories.CaAppDocketEntry.create(
            date_filed=date(2022, 1, 2),
            description="Record requested",
            notes=None,
        )
        self.merge_scraped_sc(
            entries=[other, entry(None), *entries], briefs=briefs
        )
        second = stored(docket)
        self.assertEqual({pk: second[pk] for pk in first}, first)
        self.assertCountEqual(
            [v for pk, v in second.items() if pk not in first],
            [("Record requested", ""), ("Filed proof of service.", "")],
        )

    def test_remerge_repeated_entry_with_changed_notes(self) -> None:
        """Does one of several entries differing only in their notes keep its stored entry when its notes change?"""
        a, b = (
            CAScrapeDocketEntryFactory.create(
                date_filed=date(2023, 1, 2), description="Order", notes=notes
            )
            for notes in ("First", "Second")
        )
        scrape = CAScrapeSCDocketFactory.create(entries=[a, b])
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )
        pks = {e.notes: e.pk for e in self.entries(docket)}

        b.notes = "Second, corrected"
        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertEqual(
            {e.notes: e.pk for e in self.entries(docket)},
            {"First": pks["First"], "Second, corrected": pks["Second"]},
        )

    def test_merge_links_single_filer_to_docket_party(self) -> None:
        """Is an entry filed by one party linked to that party on the docket?"""
        filer = CAScrapePartyFactory.create(name="Acme Corp.")
        _, docket = self.merge_sc(
            parties=[filer],
            entries=[CAScrapeDocketEntryFactory.create(filed_by=[filer])],
        )

        entry = self.entries(docket).get()
        self.assertEqual(entry.submitted_by_name, "Acme Corp.")
        self.assertEqual(
            entry.submitted_by, Party.objects.get(name="Acme Corp.")
        )

    def test_merge_unknown_filer_keeps_name_only(self) -> None:
        """Is the filer's name kept when no party on the docket matches?"""
        _, docket = self.merge_sc(
            entries=[
                CAScrapeDocketEntryFactory.create(
                    filed_by=[CAScrapePartyFactory.create(name="Amicus Inc.")]
                )
            ]
        )

        entry = self.entries(docket).get()
        self.assertEqual(entry.submitted_by_name, "Amicus Inc.")
        self.assertIsNone(entry.submitted_by)

    def test_merge_several_filers_links_none(self) -> None:
        """Does an entry filed by several parties record every name but link no party?"""
        a = CAScrapePartyFactory.create(name="Acme Corp.")
        b = CAScrapePartyFactory.create(name="Beta LLC")
        _, docket = self.merge_sc(
            parties=[a, b],
            entries=[CAScrapeDocketEntryFactory.create(filed_by=[a, b])],
        )

        entry = self.entries(docket).get()
        self.assertEqual(entry.submitted_by_name, "Acme Corp.; Beta LLC")
        self.assertIsNone(entry.submitted_by)

    def test_remerge_keeps_resolved_filer(self) -> None:
        """Does a later scrape that can't resolve the filer keep the party linked earlier?"""
        filer = CAScrapePartyFactory.create(name="Acme Corp.")
        entry = CAScrapeDocketEntryFactory.create(filed_by=[filer])
        scrape = CAScrapeSCDocketFactory.create(
            parties=[filer], entries=[entry]
        )
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )

        scrape.parties = []
        CASCDocketMerger(scrape, params=None).merge()

        self.assertIsNotNone(self.entries(docket).get().submitted_by)


class CaliforniaDocumentMergerTest(CaliforniaMergerTestCase):
    """Tests for merging California brief documents."""

    def test_merge_creates_documents(self) -> None:
        """Does merging an entry create its documents with the scrape's values?"""
        document = CAScrapeDocumentFactory.create(
            url="https://example.com/briefs/S123456_opening.pdf",
            document_number=3,
            description="Opening Brief on the Merits",
            document_type=CaDocumentType.ORDER,
            document_type_raw="Order",
        )
        _, docket = self.merge_sc(
            entries=[
                CAScrapeDocketEntryFactory.create(
                    entry_type=ScrapeDocketEntryType.BRIEF,
                    attachments=[document],
                )
            ]
        )

        stored = self.entries(docket).get().documents.get()
        self.assertEqual(stored.url, document.url)
        self.assertEqual(stored.file_name, "S123456_opening.pdf")
        self.assertEqual(stored.document_number, 3)
        self.assertEqual(stored.description, "Opening Brief on the Merits")
        self.assertEqual(stored.document_type, CADocumentType.ORDER)
        self.assertEqual(stored.document_type_raw, "Order")

    def test_merge_unclassified_document_type(self) -> None:
        """Is a document type the vocabulary doesn't cover stored as unknown, keeping the court's wording?"""
        _, docket = self.merge_sc(
            entries=[
                CAScrapeDocketEntryFactory.create(
                    attachments=[
                        CAScrapeDocumentFactory.create(
                            document_type=None,
                            document_type_raw="Request for Something Odd",
                        )
                    ]
                )
            ]
        )

        stored = self.entries(docket).get().documents.get()
        self.assertEqual(stored.document_type, CADocumentType.UNKNOWN)
        self.assertEqual(stored.document_type_raw, "Request for Something Odd")

    def test_merge_document_without_url(self) -> None:
        """Is a document with no URL stored with a blank file name?"""
        _, docket = self.merge_sc(
            entries=[
                CAScrapeDocketEntryFactory.create(
                    attachments=[CAScrapeDocumentFactory.create(url="")]
                )
            ]
        )

        stored = self.entries(docket).get().documents.get()
        self.assertEqual(stored.file_name, "")

    def test_remerge_is_idempotent(self) -> None:
        """Does merging the same documents again leave them as they were?"""
        scrape = CAScrapeSCDocketFactory.create(
            entries=[
                CAScrapeDocketEntryFactory.create(
                    attachments=[
                        CAScrapeDocumentFactory.create(document_number=1),
                        CAScrapeDocumentFactory.create(document_number=2),
                    ]
                )
            ]
        )
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )

        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertNotIn("CaliforniaDocument", result.creates)
        entry = self.entries(docket).get()
        self.assertEqual(entry.documents.count(), 2)

    def remerge_documents(
        self,
        first: list[CAScrapeDocument],
        second: list[CAScrapeDocument],
    ) -> tuple[list[CaliforniaDocument], MergeResult]:
        """Merge an entry with the first documents, then again with the second.

        Returns:
            The documents stored before the second merge, and its result.
        """
        entry = CAScrapeDocketEntryFactory.create(
            date_filed=date(2023, 1, 1),
            description="Briefs",
            attachments=first,
        )
        scrape = CAScrapeSCDocketFactory.create(entries=[entry])
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )
        before = list(
            CaliforniaDocument.objects.filter(docket_entry__docket=docket)
        )

        entry.attachments = second
        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        return before, result

    def test_remerge_renumbered_document_updates_in_place(self) -> None:
        """Does a document whose position in the scrape changed match on its type and description?"""
        original = CAScrapeDocumentFactory.create(
            document_number=1, description="Opening"
        )
        moved = original.model_copy(update={"document_number": 2})

        before, result = self.remerge_documents([original], [moved])

        self.assertNotIn("CaliforniaDocument", result.creates)
        stored = CaliforniaDocument.objects.get()
        self.assertEqual(stored.pk, before[0].pk)
        self.assertEqual(stored.document_number, 2)

    def test_remerge_reworded_document_matches_by_file_name(self) -> None:
        """Does a document whose description changed match on its type and file name?"""
        original = CAScrapeDocumentFactory.create(
            url="https://example.com/S1_opening.pdf", description="Opening"
        )
        reworded = original.model_copy(update={"description": "Reworded"})

        before, result = self.remerge_documents([original], [reworded])

        self.assertNotIn("CaliforniaDocument", result.creates)
        stored = CaliforniaDocument.objects.get()
        self.assertEqual(stored.pk, before[0].pk)
        self.assertEqual(stored.description, "Reworded")

    def test_remerge_different_type_creates_document(self) -> None:
        """Is a document of another type stored separately even with the same description and file name?"""
        original = CAScrapeDocumentFactory.create(
            document_type=CaDocumentType.ORDER
        )
        other = original.model_copy(
            update={
                "document_number": original.document_number + 1,
                "document_type": CaDocumentType.OPINION,
            }
        )

        _, result = self.remerge_documents([original], [original, other])

        self.assertEqual(len(result.creates["CaliforniaDocument"]), 1)
        self.assertEqual(CaliforniaDocument.objects.count(), 2)

    def test_remerge_changed_type_updates_document_with_number(self) -> None:
        """Does a document whose type changed update the stored document with its number, since an entry holds one document per number?"""
        original = CAScrapeDocumentFactory.create(document_type=None)
        sibling = original.model_copy(
            update={
                "document_number": original.document_number + 1,
                "document_type_raw": "Other",
            }
        )
        typed = original.model_copy(
            update={"document_type": CaDocumentType.ORDER}
        )
        reworded = original.model_copy(update={"document_type_raw": "Third"})

        for name, first, second in (
            ("recognized type", [original], [typed]),
            ("raw type", [original, sibling], [reworded, sibling]),
        ):
            with self.subTest(name):
                CaliforniaDocument.objects.all().delete()
                before, result = self.remerge_documents(first, second)

                self.assertNotIn("CaliforniaDocument", result.creates)
                self.assertEqual(
                    {d.pk for d in CaliforniaDocument.objects.all()},
                    {d.pk for d in before},
                )

    def test_remerge_narrows_same_description_by_raw_type(self) -> None:
        """Are documents sharing a type and description told apart by their raw type?"""
        a = CAScrapeDocumentFactory.create(
            document_number=1, description="Brief", document_type_raw="A"
        )
        b = CAScrapeDocumentFactory.create(
            document_number=2, description="Brief", document_type_raw="B"
        )

        before, result = self.remerge_documents([a, b], [b, a])

        self.assertEqual(CaliforniaDocument.objects.count(), 2)
        self.assertNotIn("CaliforniaDocument", result.creates)
        self.assertEqual(
            {d.pk: d.document_type_raw for d in before},
            {
                d.pk: d.document_type_raw
                for d in CaliforniaDocument.objects.all()
            },
        )

    def test_remerge_narrows_same_raw_type_by_number(self) -> None:
        """Are documents sharing a type, description and raw type told apart by their number?"""
        a = CAScrapeDocumentFactory.create(
            document_number=1, description="Brief", document_type_raw="A"
        )
        b = a.model_copy(update={"document_number": 2})

        before, result = self.remerge_documents([a, b], [a, b])

        self.assertNotIn("CaliforniaDocument", result.creates)
        self.assertEqual(
            {d.pk: d.document_number for d in before},
            {
                d.pk: d.document_number
                for d in CaliforniaDocument.objects.all()
            },
        )

    def test_remerge_changed_url_resets_download_state(self) -> None:
        """Does a document whose URL changed lose its stored file so it is downloaded again?"""
        document = CAScrapeDocumentFactory.create(document_number=1)
        scrape = CAScrapeSCDocketFactory.create(
            entries=[CAScrapeDocketEntryFactory.create(attachments=[document])]
        )
        docket = self.merged_docket(
            CASCDocketMerger(scrape, params=None).merge()
        )
        stored = self.entries(docket).get().documents.get()
        stored.filepath_local = "recap/stored.pdf"
        stored.save()

        document.url = "https://example.com/replacement.pdf"
        CASCDocketMerger(scrape, params=None).merge()

        stored.refresh_from_db()
        self.assertEqual(stored.url, "https://example.com/replacement.pdf")
        self.assertFalse(stored.filepath_local)


class CaliforniaCaseTransferMergerTest(CaliforniaMergerTestCase):
    """Tests for the transfers merged with California dockets."""

    def test_merge_creates_transfer_from_coa(self) -> None:
        """Does a Supreme Court case reviewing a Court of Appeal case get an inbound transfer from it?"""
        _, docket = self.merge_sc(
            docket_number="S123456",
            transfers=[
                CAScrapeDocketTransferFactory.create(
                    court_id=CACourtID.THIRD_COA, docket_number="C111111"
                )
            ],
        )

        transfer = CaseTransfer.objects.get(destination_docket=docket)
        self.assertEqual(transfer.origin_court_id, CACourtID.THIRD_COA)
        self.assertEqual(transfer.origin_docket_number, "C111111")
        self.assertEqual(
            transfer.destination_court_id, CACourtID.SUPREME_COURT
        )
        self.assertEqual(transfer.destination_docket_number, "S123456")
        self.assertEqual(transfer.transfer_type, CaseTransfer.APPEAL)

    def test_merge_skips_outbound_transfer(self) -> None:
        """Is a Court of Appeal case's outbound transfer to the Supreme Court left to the Supreme Court's docket?"""
        _, docket = self.merge_coa(
            transfers=[
                DocketTransfer(
                    direction=TransferDirection.OUTBOUND,
                    reason=TransferReason.APPEAL,
                    court_id=CACourtID.SUPREME_COURT,
                    docket_number="S123456",
                )
            ]
        )

        self.assertFalse(CaseTransfer.objects.exists())

    def test_remerge_is_idempotent(self) -> None:
        """Does merging the same transfers again leave one transfer per origin?"""
        scrape = CAScrapeSCDocketFactory.create(
            transfers=[CAScrapeDocketTransferFactory.create()]
        )
        CASCDocketMerger(scrape, params=None).merge()

        result = CASCDocketMerger(scrape, params=None).merge()

        self.assertTrue(result.success)
        self.assertEqual(CaseTransfer.objects.count(), 1)

    def test_merge_without_date_filed_skips_transfer(self) -> None:
        """Does a case with no filing date or dated entries merge without its transfer, since a transfer needs a date?"""
        _, docket = self.merge_sc(
            date_filed=None,
            transfers=[CAScrapeDocketTransferFactory.create()],
        )

        self.assertIsNone(docket.date_filed)
        self.assertFalse(CaseTransfer.objects.exists())

    def test_merge_without_date_filed_dates_transfer_from_first_entry(
        self,
    ) -> None:
        """Does a case with no filing date date its transfer from its earliest entry?"""
        _, docket = self.merge_sc(
            date_filed=None,
            entries=[
                CAScrapeDocketEntryFactory.create(date_filed=filed)
                for filed in (date(2024, 3, 4), None, date(2024, 1, 2))
            ],
            transfers=[CAScrapeDocketTransferFactory.create()],
        )

        self.assertIsNone(docket.date_filed)
        transfer = CaseTransfer.objects.get(destination_docket=docket)
        self.assertEqual(transfer.transfer_date, date(2024, 1, 2))

    def test_remerge_without_date_filed_dates_transfer_from_stored_docket(
        self,
    ) -> None:
        """Does a scrape with no filing date still merge its transfer when the stored docket has a filing date?"""
        _, docket = self.merge_sc(
            docket_number="S123456", date_filed=date(2024, 1, 2)
        )

        CASCDocketMerger(
            CAScrapeSCDocketFactory.create(
                docket_number="S123456",
                date_filed=None,
                transfers=[CAScrapeDocketTransferFactory.create()],
            ),
            params=None,
        ).merge()

        transfer = CaseTransfer.objects.get(destination_docket=docket)
        self.assertEqual(transfer.transfer_date, date(2024, 1, 2))
