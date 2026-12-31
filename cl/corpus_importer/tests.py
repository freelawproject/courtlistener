import asyncio
import copy
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import mock
from unittest.mock import MagicMock, call, patch

import eyecite
import httpx
import pytest
import requests
import responses
import time_machine
from celery.exceptions import Retry
from django.conf import settings
from django.core import mail
from django.core.exceptions import ObjectDoesNotExist
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db.models.signals import post_save
from django.forms import modelform_factory
from django.test import override_settings
from django.utils import timezone
from django.utils.timezone import now
from eyecite.tokenizers import HyperscanTokenizer
from factory import RelatedFactory
from juriscraper.lib.string_utils import CaseNameTweaker, harmonize, titlecase
from juriscraper.pacer.free_documents import FreeOpinionReport
from juriscraper.state.texas import (
    TexasCaseParty,
)
from juriscraper.state.texas.common import CourtID, CourtType
from openai import RateLimitError
from pydantic import ValidationError
lazy from django.db.models import QuerySet

from cl.alerts.factories import DocketAlertFactory
from cl.alerts.models import DocketAlert
from cl.audio.factories import AudioFactory
from cl.corpus_importer.centralia import (
    StructuredExtractionStatus,
    compare_structured_extraction,
    merge_structured_opinion_into_cl_opinion,
    should_ingest,
)
from cl.corpus_importer.court_regexes import match_court_string
from cl.corpus_importer.factories import (
    CaseBodyFactory,
    CaseLawCourtFactory,
    CaseLawFactory,
    CitationFactory,
)
from cl.corpus_importer.llm_models import CaseNameExtractionResponse
from cl.corpus_importer.management.commands.backfill_recap_case_names import (
    pool_queryset,
)
from cl.corpus_importer.management.commands.claims_activity_project import (
    query_and_parse_claims_activity,
)
from cl.corpus_importer.management.commands.clean_up_mis_matched_dockets import (
    find_and_fix_mis_matched_dockets,
)
from cl.corpus_importer.management.commands.extract_structured_opinions import (
    extract_structured_opinion,
)
from cl.corpus_importer.management.commands.harvard_merge import (
    combine_non_overlapping_data,
    fetch_non_harvard_data,
    merge_cluster_dates,
    merge_opinion_clusters,
    update_cluster_source,
    update_docket_source,
)
from cl.corpus_importer.management.commands.harvard_opinions import (
    clean_body_content,
    parse_harvard_opinions,
    validate_dt,
)
from cl.corpus_importer.management.commands.make_aws_manifest_files import (
    get_monthly_record_ids_by_type,
)
from cl.corpus_importer.management.commands.normalize_judges_opinions import (
    normalize_authors_in_opinions,
    normalize_panel_in_opinioncluster,
)
from cl.corpus_importer.management.commands.probe_iquery_pages_daemon import (
    get_latest_pacer_case_id_for_courts,
)
from cl.corpus_importer.management.commands.scrape_pacer_free_opinions import (
    CL_OPERATIONAL_EXCLUSIONS,
    EXCLUDED_COURT_IDS,
    OUTSTANDING_FAILED_LOOKBACK_DAYS,
    do_everything,
    get_and_save_free_document_reports,
    get_outstanding_failed_dates,
    get_pdfs,
    report_free_document_scrape_stalls,
)
from cl.corpus_importer.management.commands.state_document_download import (
    download_state_documents,
)
from cl.corpus_importer.management.commands.update_casenames_wl_dataset import (
    check_case_names_match,
    parse_citations,
)
from cl.corpus_importer.signals import (
    handle_update_latest_case_id_and_schedule_iquery_sweep,
    update_latest_case_id_and_schedule_iquery_sweep,
)
from cl.corpus_importer.state.texas.utils import is_missing_file_page
from cl.corpus_importer.state.utils import MergeResult
from cl.corpus_importer.tasks import (
    download_recap_item,
    download_texas_document,
    extract_case_name_from_recap_captions,
    generate_ia_json,
    get_and_process_free_pdf,
    get_and_save_free_document_report,
    get_document_number_for_appellate,
    merge_texas_case_transfers,
    merge_texas_docket,
    merge_texas_docket_entry,
    merge_texas_docket_originating_court,
    merge_texas_document,
    merge_texas_parties,
    merge_texas_trial_court_data,
    normalize_texas_parties,
    probe_or_scrape_iquery_pages,
    process_free_opinion_result,
    recap_document_into_opinions,
    upload_to_ia,
)
from cl.corpus_importer.utils import (
    DocketSourceException,
    compare_documents,
    compute_binary_probe_jitter,
    compute_blocked_court_wait,
    compute_next_binary_probe,
    create_docket_entry_sequence_numbers,
    get_court_id,
    get_start_of_quarter,
    merge_case_names,
    merge_docket_numbers,
    merge_judges,
    merge_strings,
    winnow_case_name,
)
from cl.favorites.models import PrayerAvailability
from cl.lib.model_helpers import make_texas_docket_number_core
from cl.lib.pacer import process_docket_data
from cl.lib.pacer_session import SessionData
from cl.lib.redis_utils import (
    get_redis_interface,
    make_update_pacer_case_id_key,
)
from cl.people_db.factories import (
    ABARatingFactory,
    AttorneyFactory,
    EducationFactory,
    PartyFactory,
    PartyTypeFactory,
    PersonFactory,
    PersonWithChildrenFactory,
    PoliticalAffiliationFactory,
    PositionFactory,
    RoleFactory,
    SchoolFactory,
)
from cl.people_db.lookup_utils import (
    extract_judge_last_name,
    find_all_judges,
    find_just_name,
)
from cl.people_db.models import (
    Attorney,
    AttorneyOrganization,
    Party,
    PartyType,
    Position,
    Role,
)
from cl.recap.management.commands.nightly_pacer_updates import (
    get_docket_ids_docket_alerts,
    get_docket_ids_missing_info,
    get_docket_ids_week_ago_no_case_name,
    get_recap_documents_pray_and_pay,
)
from cl.recap.models import UPLOAD_TYPE, PacerHtmlFiles, ProcessingQueue
from cl.recap.tests.tests import mock_bucket_open
from cl.scrapers.models import PACERFreeDocumentLog, PACERFreeDocumentRow
from cl.scrapers.tasks import update_docket_info_iquery
from cl.search.cluster_sources import ClusterSources
from cl.search.factories import (
    CaseTransferFactory,
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionClusterWithChildrenAndParentsFactory,
    OpinionClusterWithMultipleOpinionsFactory,
    OpinionClusterWithParentsFactory,
    OpinionFactory,
    OpinionWithChildrenFactory,
    OpinionWithParentsFactory,
    RECAPDocumentFactory,
)
from cl.search.models import (
    SEARCH_TYPES,
    CaseTransfer,
    Citation,
    Court,
    Docket,
    Opinion,
    OpinionCluster,
    OriginatingCourtInformation,
    RECAPDocument,
    TrialCourtData,
)
from cl.search.state.texas.factories import (
    TexasAppellateBriefDictFactory,
    TexasAppellateCourtInfoDictFactory,
    TexasAppellateTransferDictFactory,
    TexasCaseDocumentDictFactory,
    TexasCaseEventDictFactory,
    TexasCasePartyDictFactory,
    TexasCourtOfAppealsDocketDictFactory,
    TexasDocketEntryFactory,
    TexasDocumentFactory,
    TexasFinalCourtDocketDictFactory,
    TexasOriginatingCourtDictFactory,
    TexasOriginatingDistrictCourtDictFactory,
    TexasSupremeCourtAppellateBriefDictFactory,
    TexasSupremeCourtCaseEventDictFactory,
)
from cl.search.state.texas.models import TexasDocketEntry, TexasDocument
from cl.settings import MEDIA_ROOT
from cl.tests.cases import SimpleTestCase, TestCase
from cl.tests.fakes import FakeCaseQueryReport, FakeFreeOpinionReport
from cl.tests.providers import fake
from cl.tests.utils import MockResponse
from cl.users.factories import UserProfileWithParentsFactory

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")


class UtilsTest(SimpleTestCase):
    def test_create_docket_entry_sequence_numbers(self):
        """Do we generate sequence numbers correctly?"""
        entry_1 = {"date": date.fromisoformat("2025-01-02")}
        entry_2 = {"date": date.fromisoformat("2025-01-02")}
        entry_3 = {"date": date.fromisoformat("2025-01-03")}

        output = create_docket_entry_sequence_numbers(
            [entry_1, entry_3, entry_2]
        )
        assert len(output) == 3
        assert output[0] == "2025-01-02.001"
        assert output[1] == "2025-01-03.001"
        assert output[2] == "2025-01-02.002"


class JudgeExtractionTest(SimpleTestCase):
    def test_get_judge_from_string_columbia(self) -> None:
        """Can we cleanly get a judge value from a string?"""
        tests = (
            (
                "CLAYTON <italic>Ch. Jus. of the Superior Court,</italic> "
                "delivered the following opinion of this Court: ",
                ["clayton"],
            ),
            ("OVERTON, J. &#8212; ", ["overton"]),
            ("BURWELL, J.:", ["burwell"]),
        )
        for q, a in tests:
            self.assertEqual(extract_judge_last_name(q), a)


class CourtMatchingTest(SimpleTestCase):
    """Tests related to converting court strings into court objects."""

    def test_get_fed_court_object_from_string(self) -> None:
        """Can we get the correct federal courts?"""
        pairs = (
            {"q": "Eastern District of New York", "a": "nyed"},
            {"q": "Northern District of New York", "a": "nynd"},
            {"q": "Southern District of New York", "a": "nysd"},
            # When we have unknown first word, we assume it's errant.
            {"q": "Nathan District of New York", "a": "nyd"},
            {"q": "Nate District of New York", "a": "nyd"},
            {"q": "Middle District of Pennsylvania", "a": "pamd"},
            {"q": "Middle Dist. of Pennsylvania", "a": "pamd"},
            {"q": "M.D. of Pennsylvania", "a": "pamd"},
        )
        for test in pairs:
            print(f"Testing: {test['q']}, expecting: {test['a']}")
            got = match_court_string(test["q"], federal_district=True)
            self.assertEqual(test["a"], got)

    def test_get_appellate_court_object_from_string(self) -> None:
        """Can we get the correct federal appellate courts?"""
        pairs = (
            {"q": "U. S. Court of Appeals for the Ninth Circuit", "a": "ca9"},
            {
                # FJC data does not appear to have a space between U. and S.
                "q": "U.S. Court of Appeals for the Ninth Circuit",
                "a": "ca9",
            },
            {"q": "U. S. Circuit Court for the Ninth Circuit", "a": "ca9"},
            {"q": "U.S. Circuit Court for the Ninth Circuit", "a": "ca9"},
        )
        for test in pairs:
            print(f"Testing: {test['q']}, expecting: {test['a']}")
            got = match_court_string(test["q"], federal_appeals=True)
            self.assertEqual(test["a"], got)

    def test_get_court_id_with_reporter_court_names(self) -> None:
        """Are courts found from the names reporters print, with commas?"""
        for court_name, court_id in [
            ("United States Court of Appeals, Ninth Circuit.", "ca9"),
            ("United States Court of Appeals, Eleventh Circuit.", "ca11"),
            ("United States District Court, S.D. New York.", "nysd"),
        ]:
            with self.subTest(court_name=court_name):
                self.assertEqual(get_court_id(court_name), [court_id])


@override_settings(
    EGRESS_PROXY_HOSTS=["http://proxy_1:9090", "http://proxy_2:9090"]
)
@pytest.mark.django_db
class PacerDocketParserTest(TestCase):
    """Can we parse RECAP dockets successfully?"""

    NUM_PARTIES = 3
    NUM_PETRO_ATTYS = 6
    NUM_FLOYD_ROLES = 3
    NUM_DOCKET_ENTRIES = 3

    @classmethod
    def setUpTestData(cls) -> None:
        cls.fp = (
            MEDIA_ROOT / "test" / "xml" / "gov.uscourts.akd.41664.docket.xml"
        )
        docket_number = "3:11-cv-00064"
        cls.court = CourtFactory.create()
        cls.docket = DocketFactory.create(
            source=Docket.RECAP,
            pacer_case_id="41664",
            docket_number=docket_number,
            court=cls.court,
            filepath_local__from_path=str(cls.fp),
        )

    def setUp(self) -> None:
        process_docket_data(self.docket, UPLOAD_TYPE.IA_XML_FILE, self.fp)

    def tearDown(self) -> None:
        Docket.objects.all().delete()
        Party.objects.all().delete()
        Attorney.objects.all().delete()
        AttorneyOrganization.objects.all().delete()

    def test_docket_entry_parsing(self) -> None:
        """Do we get the docket entries we expected?"""
        # Total count is good?
        all_rds = RECAPDocument.objects.all()
        self.assertEqual(self.NUM_DOCKET_ENTRIES, all_rds.count())

        # Main docs exist and look about right?
        rd = RECAPDocument.objects.get(pacer_doc_id="0230856334")
        desc = rd.docket_entry.description
        good_de_desc = all(
            [
                desc.startswith("COMPLAINT"),
                "Filing fee" in desc,
                desc.endswith("2011)"),
            ]
        )
        self.assertTrue(good_de_desc)

        # Attachments have good data?
        att_rd = RECAPDocument.objects.get(pacer_doc_id="02301132632")
        self.assertTrue(
            all(
                [
                    att_rd.description.startswith("Judgment"),
                    "redistributed" in att_rd.description,
                    att_rd.description.endswith("added"),
                ]
            ),
            f"Description didn't match. Got: {att_rd.description}",
        )
        self.assertEqual(att_rd.attachment_number, 1)
        self.assertEqual(att_rd.document_number, "116")
        self.assertEqual(att_rd.docket_entry.date_filed, date(2012, 12, 10))

        # Two documents under the docket entry?
        self.assertEqual(att_rd.docket_entry.recap_documents.all().count(), 2)

    def test_party_parsing(self) -> None:
        """Can we parse an XML docket and get good results in the DB."""
        self.assertEqual(self.docket.parties.all().count(), self.NUM_PARTIES)

        petro = self.docket.parties.get(name__contains="Petro")
        self.assertEqual(petro.party_types.all()[0].name, "Plaintiff")

        attorneys = petro.attorneys.all().distinct()
        self.assertEqual(attorneys.count(), self.NUM_PETRO_ATTYS)

        floyd = petro.attorneys.distinct().get(name__contains="Floyd")
        self.assertEqual(floyd.roles.all().count(), self.NUM_FLOYD_ROLES)
        self.assertEqual(floyd.name, "Floyd G. Short")
        self.assertEqual(floyd.email, "fshort@susmangodfrey.com")
        self.assertEqual(floyd.fax, "(206) 516-3883")
        self.assertEqual(floyd.phone, "(206) 373-7381")

        godfrey_llp = floyd.organizations.all()[0]
        self.assertEqual(godfrey_llp.name, "Susman Godfrey, LLP")
        self.assertEqual(godfrey_llp.address1, "1201 Third Ave.")
        self.assertEqual(godfrey_llp.address2, "Suite 3800")
        self.assertEqual(godfrey_llp.city, "Seattle")
        self.assertEqual(godfrey_llp.state, "WA")

    @patch(
        "cl.corpus_importer.tasks.get_or_cache_pacer_cookies",
        return_value=SessionData(None, "http://proxy_1:9090"),
    )
    def test_get_and_save_free_document_report(self, mock_cookies) -> None:
        """Test the retrieval and storage of free document report data."""
        with patch(
            "cl.corpus_importer.tasks.FreeOpinionReport",
            new=FakeFreeOpinionReport,
        ):
            get_and_save_free_document_report(
                "cand", now().date(), now().date()
            )

        row = PACERFreeDocumentRow.objects.all()
        self.assertEqual(row.count(), 1)
        self.assertEqual(row[0].court_id, "cand")
        self.assertEqual(row[0].docket_number, "5:18-ap-07075")
        self.assertTrue(row[0].description)
        self.assertTrue(row[0].date_filed)
        self.assertTrue(row[0].document_number)
        self.assertTrue(row[0].nature_of_suit)
        self.assertTrue(row[0].pacer_case_id)
        self.assertTrue(row[0].pacer_doc_id)
        self.assertTrue(row[0].pacer_seq_no)


class FreeOpinionExcludedCourtsTest(SimpleTestCase):
    """The free-opinion exclusion set defers to juriscraper and unions our own operational exclusions, rather than hardcoding a list that drifts."""

    def test_defers_to_juriscraper_and_unions_operational(self) -> None:
        # Every court juriscraper can't fetch must also be skipped here, and we
        # add nothing beyond that plus our own operational exclusions. This
        # guards against anyone re-hardcoding a divergent literal list.
        expected = set(FreeOpinionReport.EXCLUDED_COURT_IDS) | set(
            CL_OPERATIONAL_EXCLUSIONS
        )
        self.assertEqual(set(EXCLUDED_COURT_IDS), expected)

    def test_operational_exclusions_are_included(self) -> None:
        for court_id in CL_OPERATIONAL_EXCLUSIONS:
            self.assertIn(court_id, EXCLUDED_COURT_IDS)


class ScrapeFreeOpinionsLoopTest(TestCase):
    """Tests for the free-opinion catch-up loop and the stall reporter."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(
            id="nysd",
            jurisdiction=Court.FEDERAL_DISTRICT,
            in_use=True,
            end_date=None,
        )

    def _log(self, day: date, status: int) -> PACERFreeDocumentLog:
        return PACERFreeDocumentLog.objects.create(
            court_id=self.court.pk,
            date_queried=day,
            status=status,
        )

    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.time.sleep"
    )
    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.fetch_doc_report"
    )
    def test_failed_chunk_does_not_abort_remaining_days(
        self, mock_fetch, mock_sleep
    ) -> None:
        """A single failed day must not bail the rest of the range."""
        start = date(2025, 11, 1)
        end = date(2025, 11, 3)
        # Fail the middle day, succeed the others.
        mock_fetch.side_effect = lambda court, s, e, day_span=1: (
            s == date(2025, 11, 2)
        )

        get_and_save_free_document_reports(
            [self.court.pk], start, end, day_span=1
        )

        queried_days = [c.args[1] for c in mock_fetch.call_args_list]
        self.assertEqual(
            queried_days,
            [date(2025, 11, 1), date(2025, 11, 2), date(2025, 11, 3)],
            "All three days should be attempted despite the middle failure.",
        )

    def test_get_outstanding_failed_dates(self) -> None:
        """Only never-succeeded days within the look-back are returned."""
        before = date(2026, 5, 20)
        # Failed, never succeeded -> outstanding.
        self._log(date(2026, 5, 1), PACERFreeDocumentLog.SCRAPE_FAILED)
        # Failed then succeeded -> not outstanding.
        self._log(date(2026, 5, 2), PACERFreeDocumentLog.SCRAPE_FAILED)
        self._log(date(2026, 5, 2), PACERFreeDocumentLog.SCRAPE_SUCCESSFUL)
        # Succeeded only -> not outstanding.
        self._log(date(2026, 5, 3), PACERFreeDocumentLog.SCRAPE_SUCCESSFUL)
        # Failed but on/after `before` -> covered by the forward range.
        self._log(date(2026, 5, 20), PACERFreeDocumentLog.SCRAPE_FAILED)
        # Failed but older than the look-back floor -> dropped.
        old_day = date(2026, 5, 20) - timedelta(
            days=OUTSTANDING_FAILED_LOOKBACK_DAYS + 5
        )
        self._log(old_day, PACERFreeDocumentLog.SCRAPE_FAILED)

        with time_machine.travel(datetime(2026, 5, 26), tick=False):
            outstanding = get_outstanding_failed_dates(
                self.court.pk,
                before=before,
                floor=date(2026, 5, 26)
                - timedelta(days=OUTSTANDING_FAILED_LOOKBACK_DAYS),
            )

        self.assertEqual(outstanding, [date(2026, 5, 1)])

    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.time.sleep"
    )
    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.fetch_doc_report"
    )
    def test_catch_up_retries_outstanding_failed_day(
        self, mock_fetch, mock_sleep
    ) -> None:
        """The no-date path retries a failed day behind the cursor."""
        mock_fetch.return_value = False
        with time_machine.travel(datetime(2026, 5, 26), tick=False):
            today = date(2026, 5, 26)
            # Recent success -> cursor becomes today - 5 = 2026-05-21.
            self._log(
                today - timedelta(days=3),
                PACERFreeDocumentLog.SCRAPE_SUCCESSFUL,
            )
            # A failed day behind the cursor must be retried.
            self._log(
                today - timedelta(days=10), PACERFreeDocumentLog.SCRAPE_FAILED
            )

            get_and_save_free_document_reports(
                [self.court.pk], None, None, day_span=1
            )

        queried_days = [c.args[1] for c in mock_fetch.call_args_list]
        self.assertIn(date(2026, 5, 16), queried_days)
        # The retried failed day runs before the forward range begins.
        self.assertEqual(queried_days[0], date(2026, 5, 16))

    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.time.sleep"
    )
    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.fetch_doc_report"
    )
    def test_resolved_failed_day_is_kept_but_not_requeried(
        self, mock_fetch, mock_sleep
    ) -> None:
        """A failed day that later succeeded keeps its history and isn't redone."""
        mock_fetch.return_value = False
        gap_day = date(2026, 5, 16)
        with time_machine.travel(datetime(2026, 5, 26), tick=False):
            today = date(2026, 5, 26)
            # Recent success -> cursor becomes today - 5 = 2026-05-21.
            self._log(
                today - timedelta(days=3),
                PACERFreeDocumentLog.SCRAPE_SUCCESSFUL,
            )
            # gap_day already failed once and later succeeded.
            self._log(gap_day, PACERFreeDocumentLog.SCRAPE_FAILED)
            self._log(gap_day, PACERFreeDocumentLog.SCRAPE_SUCCESSFUL)

            get_and_save_free_document_reports(
                [self.court.pk], None, None, day_span=1
            )

        queried_days = [c.args[1] for c in mock_fetch.call_args_list]
        # Resolved day must not be re-queried (it has a success row)...
        self.assertNotIn(gap_day, queried_days)
        # ...but its failed row is kept as history.
        self.assertTrue(
            PACERFreeDocumentLog.objects.filter(
                court_id=self.court.pk,
                status=PACERFreeDocumentLog.SCRAPE_FAILED,
                date_queried=gap_day,
            ).exists()
        )

    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.logger"
    )
    def test_report_stalls_flags_stale_court(self, mock_logger) -> None:
        """A court whose newest success is too old is reported."""
        with time_machine.travel(datetime(2026, 5, 26), tick=False):
            self._log(date(2026, 4, 1), PACERFreeDocumentLog.SCRAPE_SUCCESSFUL)
            stalled = report_free_document_scrape_stalls(
                [self.court.pk], stale_days=14
            )

        self.assertEqual(stalled, [(self.court.pk, date(2026, 4, 1))])
        mock_logger.error.assert_called_once()
        # The Sentry fingerprint groups the alert per court.
        self.assertEqual(
            mock_logger.error.call_args.kwargs["extra"]["fingerprint"],
            ["pacer-free-opinion-stall", self.court.pk],
        )

    def test_report_stalls_ignores_fresh_court(self) -> None:
        """A court that advanced recently is not reported."""
        with time_machine.travel(datetime(2026, 5, 26), tick=False):
            self._log(
                date(2026, 5, 25), PACERFreeDocumentLog.SCRAPE_SUCCESSFUL
            )
            stalled = report_free_document_scrape_stalls(
                [self.court.pk], stale_days=14
            )
        self.assertEqual(stalled, [])

    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.logger"
    )
    def test_report_stalls_enumerates_gaps(self, mock_logger) -> None:
        """Outstanding failed days past the active window are listed as ranges."""
        with time_machine.travel(datetime(2026, 5, 26), tick=False):
            # Recent success -> the court itself is not stalled.
            self._log(
                date(2026, 5, 25), PACERFreeDocumentLog.SCRAPE_SUCCESSFUL
            )
            # A genuine single-day gap.
            self._log(date(2026, 3, 1), PACERFreeDocumentLog.SCRAPE_FAILED)
            # Three consecutive gap days -> collapse into one range.
            self._log(date(2026, 3, 5), PACERFreeDocumentLog.SCRAPE_FAILED)
            self._log(date(2026, 3, 6), PACERFreeDocumentLog.SCRAPE_FAILED)
            self._log(date(2026, 3, 7), PACERFreeDocumentLog.SCRAPE_FAILED)
            # Failed then succeeded -> resolved, not a gap.
            self._log(date(2026, 3, 2), PACERFreeDocumentLog.SCRAPE_FAILED)
            self._log(date(2026, 3, 2), PACERFreeDocumentLog.SCRAPE_SUCCESSFUL)
            # Failed inside the active re-query window -> still being retried.
            self._log(date(2026, 5, 24), PACERFreeDocumentLog.SCRAPE_FAILED)

            stalled = report_free_document_scrape_stalls(
                [self.court.pk], stale_days=14
            )

        self.assertEqual(stalled, [])
        gap_calls = [
            c
            for c in mock_logger.error.call_args_list
            if c.kwargs.get("extra", {}).get("fingerprint", [None])[0]
            == "pacer-free-opinion-gaps"
        ]
        self.assertEqual(len(gap_calls), 1)
        # args: (fmt, gap_count, range_count, court_id, range_lines)
        self.assertEqual(gap_calls[0].args[1], 4)  # 4 gap days
        self.assertEqual(gap_calls[0].args[2], 2)  # in 2 ranges
        self.assertEqual(gap_calls[0].args[3], self.court.pk)
        range_lines = gap_calls[0].args[4]
        self.assertIn("2026-03-01", range_lines)
        # Consecutive days collapse into a single "start to end" line.
        self.assertIn("2026-03-05 to 2026-03-07", range_lines)
        # Each range is on its own line.
        self.assertEqual(len(range_lines.splitlines()), 2)
        self.assertNotIn("2026-03-02", range_lines)
        self.assertNotIn("2026-05-24", range_lines)

    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.report_free_document_scrape_stalls"
    )
    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.ocr_available"
    )
    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.get_pdfs"
    )
    @patch(
        "cl.corpus_importer.management.commands.scrape_pacer_free_opinions.get_and_save_free_document_reports"
    )
    def test_do_everything_runs_stall_report(
        self, mock_reports, mock_pdfs, mock_ocr, mock_stalls
    ) -> None:
        """do-everything self-monitors by calling the stall reporter."""
        do_everything([self.court.pk], None, None, "pacerdoc1", day_span=1)
        mock_stalls.assert_called_once_with([self.court.pk])


class FreeOpinionAlreadyAvailableTest(TestCase):
    """A document that RECAP already has must still reach the opinion ingestion task when the free opinion report lists it later."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(
            id="nysd",
            jurisdiction=Court.FEDERAL_DISTRICT,
            in_use=True,
            end_date=None,
        )
        cls.docket = DocketFactory.create(
            court=cls.court,
            pacer_case_id="12345",
            docket_number="1:20-cv-01234",
            docket_number_raw="1:20-cv-01234",
            source=Docket.RECAP,
        )
        cls.de = DocketEntryFactory.create(
            docket=cls.docket,
            entry_number=119,
            date_filed=date(2026, 3, 20),
        )
        cls.rd = RECAPDocumentFactory.create(
            docket_entry=cls.de,
            document_number="119",
            attachment_number=None,
            pacer_doc_id="1234567890",
            is_available=True,
            sha1="0e5741e89ea3d43305f265ad80c193ae91d0075b",
        )

    def make_row(self) -> PACERFreeDocumentRow:
        """Build the free opinion report row for the existing document.

        Returns:
            The saved PACERFreeDocumentRow.
        """
        return PACERFreeDocumentRow.objects.create(
            court_id="nysd",
            pacer_case_id="12345",
            docket_number="1:20-cv-01234",
            case_name="Doe v. Bank of America, NA",
            date_filed=date(2026, 3, 20),
            pacer_doc_id="1234567890",
            document_number="119",
            description="OPINION AND ORDER",
            nature_of_suit="",
            cause="",
            error_msg="",
        )

    @patch("cl.corpus_importer.tasks.enqueue_docket_alert")
    @patch(
        "cl.corpus_importer.tasks.mark_ia_upload_needed",
        new_callable=mock.AsyncMock,
    )
    @patch(
        "cl.corpus_importer.tasks.get_blocked_status",
        new_callable=mock.AsyncMock,
        return_value=(False, None),
    )
    def test_available_document_keeps_the_chain_alive(
        self, mock_blocked, mock_ia, mock_alert
    ) -> None:
        """An available document must not cancel the rest of the chain."""
        row = self.make_row()
        with patch(
            "cl.corpus_importer.tasks.lookup_and_save",
            return_value=self.docket,
        ):
            data = process_free_opinion_result(
                row.pk, self.court.pk, CaseNameTweaker()
            )

        self.assertIsNotNone(data)
        self.assertEqual(data["rd_pk"], self.rd.pk)
        self.assertTrue(data["skip_pdf_download"])
        # delete_pacer_row removes the row at the end of the chain instead.
        self.assertTrue(
            PACERFreeDocumentRow.objects.filter(pk=row.pk).exists()
        )

    @patch("cl.corpus_importer.tasks.enqueue_docket_alert")
    @patch(
        "cl.corpus_importer.tasks.mark_ia_upload_needed",
        new_callable=mock.AsyncMock,
    )
    @patch(
        "cl.corpus_importer.tasks.get_blocked_status",
        new_callable=mock.AsyncMock,
        return_value=(False, None),
    )
    def test_unavailable_document_still_downloads_the_pdf(
        self, mock_blocked, mock_ia, mock_alert
    ) -> None:
        """A document without a PDF must still be downloaded from PACER."""
        RECAPDocument.objects.filter(pk=self.rd.pk).update(is_available=False)
        row = self.make_row()
        with patch(
            "cl.corpus_importer.tasks.lookup_and_save",
            return_value=self.docket,
        ):
            data = process_free_opinion_result(
                row.pk, self.court.pk, CaseNameTweaker()
            )

        self.assertIsNotNone(data)
        self.assertEqual(data["rd_pk"], self.rd.pk)
        self.assertFalse(data["skip_pdf_download"])

    @patch(
        "cl.corpus_importer.tasks.find_citations_and_parentheticals_for_opinion_by_pks"
    )
    @patch("cl.corpus_importer.tasks.extract_case_name_from_recap_captions")
    @patch("cl.corpus_importer.tasks.extract_recap_document_for_opinions")
    @patch("cl.corpus_importer.tasks.download_pacer_pdf_by_rd")
    @patch("cl.corpus_importer.tasks.enqueue_docket_alert")
    @patch(
        "cl.corpus_importer.tasks.mark_ia_upload_needed",
        new_callable=mock.AsyncMock,
    )
    @patch(
        "cl.corpus_importer.tasks.get_blocked_status",
        new_callable=mock.AsyncMock,
        return_value=(False, None),
    )
    def test_scraper_chain_imports_available_document(
        self,
        mock_blocked,
        mock_ia,
        mock_alert,
        mock_download,
        mock_extract,
        mock_llm,
        mock_find_citations,
    ) -> None:
        """The full get_pdfs chain must turn an available document into an opinion without buying it again."""
        mock_extract.return_value.json.return_value = {
            "content": "See Doe v. Roe, 671 F. Supp. 3d 387 (S.D.N.Y. 2023).",
            "extracted_by_ocr": False,
        }
        row = self.make_row()
        with patch(
            "cl.corpus_importer.tasks.lookup_and_save",
            return_value=self.docket,
        ):
            get_pdfs(
                [self.court.pk], date(2026, 3, 20), date(2026, 3, 20), "celery"
            )

        mock_download.assert_not_called()
        self.assertTrue(
            Opinion.objects.filter(
                sha1=self.rd.sha1, cluster__docket=self.docket
            ).exists()
        )
        self.assertFalse(
            PACERFreeDocumentRow.objects.filter(pk=row.pk).exists()
        )

    @patch("cl.corpus_importer.tasks.download_pacer_pdf_by_rd")
    @patch("cl.corpus_importer.tasks.get_or_cache_pacer_cookies")
    def test_skip_flag_does_not_buy_the_document_again(
        self, mock_cookies, mock_download
    ) -> None:
        """The skip flag must pass the document on without calling PACER."""
        row = self.make_row()
        data = get_and_process_free_pdf(
            {
                "result": row,
                "rd_pk": self.rd.pk,
                "pacer_court_id": "nysd",
                "skip_pdf_download": True,
            },
            row.pk,
            self.court.pk,
        )

        self.assertEqual(data["rd_pk"], self.rd.pk)
        mock_cookies.assert_not_called()
        mock_download.assert_not_called()


@patch(
    "cl.corpus_importer.tasks.find_citations_and_parentheticals_for_opinion_by_pks"
)
@patch("cl.corpus_importer.tasks.extract_case_name_from_recap_captions")
@patch("cl.corpus_importer.tasks.extract_recap_document_for_opinions")
class RecapDocumentIntoOpinionsCourtsTest(TestCase):
    """Which courts' free RECAP documents become opinions?

    recap_document_into_opinions copies free RECAP documents into the
    opinions DB, but only for some courts.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a docket with one available document in each court."""
        cls.rd_by_court: dict[str, RECAPDocument] = {}
        for court_id, jurisdiction, docket_number in [
            ("nysd", Court.FEDERAL_DISTRICT, "1:20-cv-01234"),
            ("atrc", Court.FEDERAL_SPECIAL, "1:26-at-00002"),
            ("uscfc", Court.FEDERAL_SPECIAL, "1:26-cv-00002"),
        ]:
            court = CourtFactory(
                id=court_id, jurisdiction=jurisdiction, in_use=True
            )
            docket = DocketFactory(
                court=court,
                docket_number=docket_number,
                docket_number_raw=docket_number,
                source=Docket.RECAP,
            )
            cls.rd_by_court[court_id] = RECAPDocumentFactory(
                docket_entry=DocketEntryFactory(
                    docket=docket, date_filed=date(2026, 12, 14)
                ),
                is_available=True,
                sha1=f"{court_id:0<40}",
            )

    def test_imports_only_allowed_courts(
        self,
        mock_extract: MagicMock,
        mock_llm: MagicMock,
        mock_find_citations: MagicMock,
    ) -> None:
        """Do only district and ATRC documents become opinions?

        Court of Federal Claims documents shouldn't, because that court's own
        opinion scraper already covers it.
        """
        mock_extract.return_value.json.return_value = {
            "content": "See Doe v. Roe, 671 F. Supp. 3d 387 (S.D.N.Y. 2023).",
            "extracted_by_ocr": False,
        }
        for court_id, imported in [
            ("nysd", True),
            ("atrc", True),
            ("uscfc", False),
        ]:
            with self.subTest(court_id=court_id):
                rd = self.rd_by_court[court_id]
                recap_document_into_opinions({}, rd.pk)
                self.assertEqual(
                    Opinion.objects.filter(
                        sha1=rd.sha1,
                        cluster__docket__court_id=court_id,
                    ).exists(),
                    imported,
                )


class GetQuarterTest(SimpleTestCase):
    """Can we properly figure out when the quarter that we're currently in began?"""

    def test_january(self) -> None:
        self.assertEqual(
            date(2018, 1, 1), get_start_of_quarter(date(2018, 1, 1))
        )
        self.assertEqual(
            date(2018, 1, 1), get_start_of_quarter(date(2018, 1, 10))
        )

    def test_december(self) -> None:
        self.assertEqual(
            date(2018, 10, 1), get_start_of_quarter(date(2018, 12, 1))
        )


class ImporterTransportTest(SimpleTestCase):
    """Check HTTP client boundaries without PACER or Internet Archive access."""

    def test_claims_queries_share_the_login_event_loop(self) -> None:
        """Await every query on the same loop and close the shared session."""
        loops = []

        async def record_loop(**kwargs: object) -> None:
            """Capture the event loop used by login and report requests."""
            loops.append(asyncio.get_running_loop())

        module = (
            "cl.corpus_importer.management.commands.claims_activity_project"
        )
        with (
            TemporaryDirectory() as directory,
            override_settings(MEDIA_ROOT=directory),
            patch(f"{module}.ProxyPacerSession") as session_class,
            patch(f"{module}.ClaimsActivity") as report_class,
        ):
            session_context = session_class.return_value
            session = session_context.__aenter__.return_value
            session.login.side_effect = record_loop
            report = report_class.return_value
            report.query = mock.AsyncMock(side_effect=record_loop)
            report.response = httpx.Response(200, text="<html></html>")
            report.data = {}

            query_and_parse_claims_activity(
                ["nysb"], date(2025, 1, 1), date(2025, 1, 2)
            )

            session.login.assert_awaited_once()
            self.assertEqual(report.query.await_count, 4)
            self.assertEqual(len(set(loops)), 1)
            session_context.__aexit__.assert_awaited_once()
            self.assertEqual(len(list(Path(directory).rglob("*.json"))), 4)

    async def test_download_recap_item_uses_httpx_content(self) -> None:
        """Write the downloaded bytes using the HTTPX response API."""
        content = b"%PDF-1.7 test document"
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=content)
            )
        )
        with TemporaryDirectory() as directory:
            destination = Path(directory, "recap", "test.pdf")
            destination.parent.mkdir()
            with (
                override_settings(MEDIA_ROOT=directory),
                patch(
                    "cl.corpus_importer.tasks.httpx.AsyncClient",
                    return_value=client,
                ),
            ):
                await download_recap_item(
                    "https://archive.org/download/test.pdf", "test.pdf"
                )
            self.assertEqual(destination.read_bytes(), content)

    async def test_confirmation_page_is_awaited_for_special_courts(
        self,
    ) -> None:
        """Normalize the confirmation result instead of processing a coroutine."""
        for court_id in ("ca8", "cadc"):
            with (
                self.subTest(court_id=court_id),
                patch(
                    "cl.corpus_importer.tasks.get_document_number_from_confirmation_page",
                    return_value="00218987740",
                ) as confirmation,
            ):
                result = await get_document_number_for_appellate(
                    court_id, "00218987740", ProcessingQueue()
                )
                self.assertEqual(result, "208987740")
                confirmation.assert_awaited_once_with(court_id, "00218987740")

    def test_ia_upload_handles_requests_http_errors(self) -> None:
        """Return terminal IA errors even though Requests considers them false."""
        for status_code in (400, 403):
            with (
                self.subTest(status_code=status_code),
                patch("cl.corpus_importer.tasks.ia_session") as ia_session,
            ):
                response = requests.Response()
                response.status_code = status_code
                ia_session.s3_is_overloaded.return_value = False
                ia_session.get_item.return_value.upload.side_effect = (
                    requests.HTTPError(response=response)
                )
                task = mock.MagicMock()
                result = upload_to_ia(
                    task,
                    identifier="test",
                    files="test.pdf",
                    title="Test docket",
                    collection=[],
                    court_id="ca8",
                    source_url="https://example.com/docket/",
                    media_type="texts",
                    description="Test",
                )
                self.assertEqual(result, [response])
                task.retry.assert_not_called()


@pytest.mark.django_db
class IAUploaderTest(TestCase):
    """Tests related to uploading docket content to the Internet Archive."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket_1 = DocketFactory()
        cls.docket_2 = DocketFactory()
        cls.docket_3 = DocketFactory()

        party_1 = PartyFactory.build()
        party_1.save()
        party_2 = PartyFactory.build()
        party_2.save()
        PartyTypeFactory(docket=cls.docket_1, party=party_1)
        PartyTypeFactory(docket=cls.docket_2, party=party_2)

        attorney = AttorneyFactory(docket=cls.docket_1)
        RoleFactory(docket=cls.docket_1, party=party_1, attorney=attorney)
        RoleFactory(docket=cls.docket_2, party=party_1, attorney=attorney)

        docket_entry = DocketEntryFactory(docket=cls.docket_1)
        RECAPDocumentFactory(docket_entry=docket_entry)

    def test_correct_json_generated(self) -> None:
        """Do we generate the correct JSON for a handful of tricky dockets?

        The most important thing here is that we don't screw up how we handle
        m2m relationships, which have a tendency of being tricky.
        """
        d, j_str = generate_ia_json(self.docket_1.pk)
        j = json.loads(j_str)
        parties = j["parties"]
        first_party = parties[0]
        first_party_attorneys = first_party["attorneys"]
        expected_num_attorneys = 1
        actual_num_attorneys = len(first_party_attorneys)
        self.assertEqual(
            expected_num_attorneys,
            actual_num_attorneys,
            msg="Got wrong number of attorneys when making IA JSON. "
            f"Got {actual_num_attorneys}, expected {expected_num_attorneys}: \n{first_party_attorneys}",
        )

        first_attorney = first_party_attorneys[0]
        attorney_roles = first_attorney["roles"]
        expected_num_roles = 1
        actual_num_roles = len(attorney_roles)
        self.assertEqual(
            actual_num_roles,
            expected_num_roles,
            msg="Got wrong number of roles on attorneys when making IA JSON. "
            f"Got {actual_num_roles}, expected {expected_num_roles}",
        )

    def test_num_queries_ok(self) -> None:
        """Have we regressed the number of queries it takes to make the JSON.

        It's very easy to use the DRF in a way that generates a LOT of queries.
        Let's avoid that.
        """
        with self.assertNumQueries(11):
            generate_ia_json(self.docket_1.pk)

        with self.assertNumQueries(9):
            generate_ia_json(self.docket_2.pk)

        with self.assertNumQueries(5):
            generate_ia_json(self.docket_3.pk)


class HarvardTests(TestCase):
    def setUp(self):
        """Setup harvard tests.

        This setup is a little distinct from normal ones.  Here we are actually
        setting up our patches which are used by the majority of the tests.
        Each one can be used or turned off.  See the teardown for more.
        """
        super().setUp()
        self.make_filepath_patch = patch(
            "cl.corpus_importer.management.commands.harvard_opinions.filepath_list"
        )
        self.filepath_list_func = self.make_filepath_patch.start()
        self.read_json_patch = patch(
            "cl.corpus_importer.management.commands.harvard_opinions.read_json"
        )
        self.read_json_func = self.read_json_patch.start()
        self.find_court_patch = patch(
            "cl.corpus_importer.management.commands.harvard_opinions.find_court"
        )
        self.find_court_func = self.find_court_patch.start()
        self.get_fix_list_patch = patch(
            "cl.corpus_importer.management.commands.harvard_opinions.get_fix_list"
        )
        self.get_fix_list = self.get_fix_list_patch.start()

        # Default values for Harvard Tests
        self.filepath_list_func.return_value = ["/one/fake/filepath.json"]
        self.find_court_func.return_value = ["harvard"]
        self.get_fix_list.return_value = []

    @classmethod
    def setUpTestData(cls) -> None:
        for court in ["harvard", "alnb"]:
            CourtFactory.create(id=court)

    def tearDown(self) -> None:
        """Tear down patches and remove added objects."""
        self.make_filepath_patch.stop()
        self.read_json_patch.stop()
        self.find_court_patch.stop()
        self.get_fix_list_patch.stop()
        super().tearDown()

    def _get_cite(self, case_law) -> Citation:
        """Fetch first citation added to case.

        Args:
            case_law: Case object

        Returns:
            First citation found
        """
        cites = eyecite.get_citations(
            case_law["citations"][0]["cite"], tokenizer=HYPERSCAN_TOKENIZER
        )
        return Citation.objects.get(
            volume=cites[0].groups["volume"],
            reporter=cites[0].groups["reporter"],
            page=cites[0].groups["page"],
        )

    def assertSuccessfulParse(self, expected_count_diff, bankruptcy=False):
        pre_install_count = OpinionCluster.objects.all().count()
        parse_harvard_opinions(
            {
                "reporter": None,
                "volumes": None,
                "page": None,
                "make_searchable": False,
                "court_id": None,
                "location": None,
                "bankruptcy": bankruptcy,
            }
        )
        post_install_count = OpinionCluster.objects.all().count()
        self.assertEqual(
            expected_count_diff, post_install_count - pre_install_count
        )
        print(post_install_count - pre_install_count, "✓")

    def test_partial_dates(self) -> None:
        """Can we validate partial dates?"""
        pairs = (
            {"q": "2019-01-01", "a": "2019-01-01"},
            {"q": "2019-01", "a": "2019-01-15"},
            {"q": "2019-05", "a": "2019-05-15"},
            {"q": "1870-05", "a": "1870-05-15"},
            {"q": "2019", "a": "2019-07-01"},
        )
        for test in pairs:
            print(f"Testing: {test['q']}, expecting: {test['a']}")
            got = validate_dt(test["q"])
            dt_obj = datetime.strptime(test["a"], "%Y-%m-%d").date()
            self.assertEqual(dt_obj, got[0])

    def test_short_opinion_matching(self) -> None:
        """Can we match opinions successfully when very small?"""
        aspby_case_body = '<casebody firstpage="1007" lastpage="1007" \
xmlns="http://nrs.harvard.edu/urn-3:HLS.Libr.US_Case_Law.Schema.Case_Body:v1">\n\
<parties id="b985-7">State, Respondent, v. Aspby, Petitioner,</parties>\n \
<docketnumber id="Apx">No. 73722-3.</docketnumber>\n  <opinion type="majority">\n \
<p id="AJ6">Petition for review of a decision of the Court of Appeals,\
 No. 48369-2-1, September 19, 2002. <em>Denied </em>September 30, 2003.\
</p>\n  </opinion>\n</casebody>\n'

        matching_cl_case = "Petition for review of a decision of the Court of \
Appeals, No. 48369-2-1, September 19, 2002. Denied September 30, 2003."
        nonmatch_cl_case = "Petition for review of a decision of the Court of \
Appeals, No. 19667-4-III, October 31, 2002. Denied September 30, 2003."

        harvard_characters = clean_body_content(aspby_case_body)
        good_characters = clean_body_content(matching_cl_case)
        bad_characters = clean_body_content(nonmatch_cl_case)

        good_match = compare_documents(harvard_characters, good_characters)
        self.assertEqual(good_match, 100)

        bad_match = compare_documents(harvard_characters, bad_characters)
        self.assertEqual(bad_match, 81)

    def test_new_case(self):
        """Can we import a new case?"""
        case_law = CaseLawFactory()
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)

        cite = self._get_cite(case_law)
        ops = cite.cluster.sub_opinions.all()
        expected_opinion_count = 1
        self.assertEqual(ops.count(), expected_opinion_count)

        op = ops[0]
        expected_op_type = Opinion.LEAD
        self.assertEqual(op.type, expected_op_type)

        expected_author_str = "Cowin"
        self.assertEqual(op.author_str, expected_author_str)

        # Test some cluster attributes
        cluster = cite.cluster

        self.assertEqual(cluster.judges, expected_author_str)
        self.assertEqual(
            cluster.date_filed,
            datetime.strptime(case_law["decision_date"], "%Y-%m-%d").date(),
        )
        self.assertEqual(cluster.case_name_full, case_law["name"])

        expected_other_dates = "March 3, 2009."
        self.assertEqual(cluster.other_dates, expected_other_dates)

        # Test some docket attributes
        docket = cite.cluster.docket
        self.assertEqual(docket.docket_number, case_law["docket_number"])

    def test_existing_docket_lookup(self):
        """Can we update an existing docket instead of creating a new one?"""
        case_law = CaseLawFactory()
        DocketFactory(
            docket_number=case_law["docket_number"],
            court_id="harvard",
            source=Docket.HARVARD,
            pacer_case_id=None,
            idb_data=None,
        )

        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)

        cite = self._get_cite(case_law)

        dockets = Docket.objects.all()
        self.assertEqual(dockets.count(), 1)

        # Test some docket attributes
        docket = cite.cluster.docket
        self.assertEqual(docket.docket_number, case_law["docket_number"])
        self.assertEqual(
            docket.case_name, harmonize(case_law["name_abbreviation"])
        )
        self.assertEqual(docket.ia_needs_upload, False)

    def test_new_bankruptcy_case(self):
        """Can we add a bankruptcy court?"""
        # Disable court_func patch to test ability to identify bank. ct.
        self.find_court_patch.stop()

        self.read_json_func.return_value = CaseLawFactory(
            court=CaseLawCourtFactory.create(
                name="United States Bankruptcy Court for the Northern "
                "District of Alabama "
            )
        )
        self.assertSuccessfulParse(0)
        self.assertSuccessfulParse(1, bankruptcy=True)

    def test_syllabus_and_summary_wrapping(self):
        """Did we properly parse syllabus and summary?"""
        data = '<casebody>  <summary id="b283-8"><em>Error from Bourbon \
Bounty.</em></summary>\
<syllabus id="b283-9">Confessions of judgment, provided for in title 11,\
 chap. 3, civil code, must be made in open court; a judgment entered on a \
confession taken by the clerk in vacation, is a nullity. <em>Semble, </em>the \
clerk, in vacation, is only authorized by § 389 to enter in vacation a judgment \
rendered by the court.</syllabus> <opinion type="majority"><p id="AvW"> \
delivered the opinion of the Court.</p></opinion> </casebody>'

        self.read_json_func.return_value = CaseLawFactory.create(
            casebody=CaseBodyFactory.create(data=data),
        )
        self.assertSuccessfulParse(1)
        cite = self._get_cite(self.read_json_func.return_value)
        self.assertEqual(cite.cluster.syllabus.count("<p>"), 1)
        self.assertEqual(cite.cluster.summary.count("<p>"), 1)

    def test_attorney_extraction(self):
        """Did we properly parse attorneys?"""
        data = '<casebody> <attorneys id="b284-5"><em>M. V. Voss, \
</em>for plaintiff in error.</attorneys> <attorneys id="b284-6">\
<em>W. O. Webb, </em>for defendant in error.</attorneys> \
<attorneys id="b284-7"><em>Voss, </em>for plaintiff in error,\
</attorneys> <attorneys id="b289-5"><em>Webb, </em>\
<page-number citation-index="1" label="294">*294</page-number>for \
defendant in error,</attorneys> <opinion type="majority"><p id="AvW"> \
delivered the opinion of the Court.</p></opinion> </casebody>'
        case_law = CaseLawFactory.create(
            casebody=CaseBodyFactory.create(data=data)
        )
        self.read_json_func.return_value = case_law

        self.assertSuccessfulParse(1)
        cite = self._get_cite(case_law)
        self.assertEqual(
            cite.cluster.attorneys,
            "M. V. Voss, for plaintiff in error., W. O. Webb, for defendant "
            "in error., Voss, for plaintiff in error,, Webb, for defendant "
            "in error,",
        )

    def test_per_curiam(self):
        """Did we identify the per curiam case."""
        case_law = CaseLawFactory.create(
            casebody=CaseBodyFactory.create(
                data='<casebody><opinion type="majority"><author '
                'id="b56-3">PER CURIAM:</author></casebody> '
            ),
        )
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)
        cite = self._get_cite(case_law)

        ops = cite.cluster.sub_opinions.all()
        self.assertEqual(ops[0].author_str, "Per Curiam")
        self.assertTrue(ops[0].per_curiam)

    def test_authors(self):
        """Did we find the authors and the list of judges."""
        casebody = """<casebody>
  <judges id="b246-5">Thomas, J., delivered the opinion of the \
  Court, in which Roberts, C. J., and Scaua, <page-number citation-index="1" \
  label="194">Kennedy, Sotjter, Ginsbtjrg, and Auto, JJ., joined. Stevens, J., \
   filed a dissenting opinion, in which Breyer, J., joined, \
   <em>post, </em>p. 202.</judges>
  <opinion type="majority">
    <author id="b247-5">Justice Thomas</author>
    <p id="AvW">delivered the opinion of the Court.</p>
  </opinion>
  <opinion type="dissent">
    <author id="b254-6">Justice Stevens,</author>
    <p id="Ab5">with whom Justice Breyer joins, dissenting.</p>
  </opinion>
</casebody>
        """
        case_law = CaseLawFactory(
            casebody=CaseBodyFactory.create(data=casebody),
        )
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)

        cite = self._get_cite(case_law)
        ops = cite.cluster.sub_opinions.all().order_by("author_str")

        self.assertEqual(ops[0].author_str, "Stevens")
        self.assertEqual(ops[1].author_str, "Thomas")

        self.assertEqual(
            cite.cluster.judges,
            "Auto, Breyer, Ginsbtjrg, Kennedy, Roberts, Scaua, Sotjter, "
            "Stevens, Thomas",
        )

    def test_xml_harvard_extraction(self):
        """Did we successfully not remove page citations while processing other elements?"""
        data = """
<casebody firstpage="1" lastpage="2">
<opinion type="majority">Everybody <page-number citation-index="1" \
label="194">*194</page-number>
 and next page <page-number citation-index="1" label="195">*195
 </page-number>wins.
 </opinion>
 </casebody>
"""
        case_law = CaseLawFactory.create(
            casebody=CaseBodyFactory.create(data=data),
        )
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)
        cite = self._get_cite(case_law)

        opinions = cite.cluster.sub_opinions.all().order_by("-pk")
        self.assertEqual(opinions[0].xml_harvard.count("</page-number>"), 2)

    def test_same_citation_different_case(self):
        """Same case name, different opinion - based on a BTA bug."""
        case_law = CaseLawFactory()
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)

        case_law["casebody"] = CaseBodyFactory.create(
            data='<casebody firstpage="1" lastpage="2">\n  \
            <opinion type="minority">Something else.</opinion>\n</casebody>'
        )
        self.read_json_func.return_value = case_law
        self.filepath_list_func.return_value = ["/another/fake/filepath.json"]
        self.assertSuccessfulParse(1)

    def test_bad_ibid_citation(self):
        """Can we add a case with a bad ibid citation?"""
        citations = [
            "7 Ct. Cl. 65",
            "1 Ct. Cls. R., p. 270, 3 id., p. 10; 7 W. R., p. 666",
        ]
        case_law = CaseLawFactory(
            citations=[CitationFactory(cite=cite) for cite in citations],
        )
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)
        cite = self._get_cite(case_law)
        self.assertEqual(str(cite), "7 Ct. Cl. 65")

    def test_no_volume_citation(self):
        """Can we handle an opinion that contains a citation without a volume?"""
        citations = [
            "Miller's Notebook, 179",
        ]
        case_law = CaseLawFactory(
            citations=[CitationFactory(cite=cite) for cite in citations],
        )
        self.read_json_func.return_value = case_law
        self.assertSuccessfulParse(1)

    def test_case_name_winnowing_comparison(self):
        """Test removing "United States" from case names and check if there is an overlap between two case names."""
        case_name_full = (
            "UNITED STATES of America, Plaintiff-Appellee, "
            "v. Wayne VINSON, Defendant-Appellant "
        )
        case_name_abbreviation = "United States v. Vinson"
        harvard_case = f"{case_name_full} {case_name_abbreviation}"

        case_name_cl = "United States v. Frank Esquivel"
        overlap = winnow_case_name(case_name_cl) & winnow_case_name(
            harvard_case
        )
        self.assertEqual(len(overlap), 0)

    def test_case_name_winnowing_ignores_accents(self) -> None:
        """Do names that only differ in their accents overlap?"""
        self.assertEqual(
            winnow_case_name("United States v. Frankie Dejesús")
            & winnow_case_name("United States v. DeJesus"),
            {"dejesus"},
        )

    def test_case_names_with_abbreviations(self):
        """Test what happens when the case name contains abbreviations."""
        # Check against itself, there must be an overlap
        case_1_data = {
            "case_name_full": "In the matter of S.J.S., a minor child. "
            "D.L.M. and D.E.M., Petitioners/Respondents v."
            " T.J.S.",
            "case_name_abbreviation": "D.L.M. v. T.J.S.",
            "case_name_cl": "D.L.M. v. T.J.S.",
            "overlaps": 2,
        }

        case_2_data = {
            "case_name_full": "Appeal of HAMILTON & CHAMBERS CO., INC.",
            "case_name_abbreviation": "Appeal of Hamilton & Chambers Co.",
            "case_name_cl": "Appeal of Hamilton & Chambers Co.",
            "overlaps": 4,
        }

        # Check against different case name, there shouldn't be an overlap
        case_3_data = {
            "case_name_full": "Henry B. Wesselman et al., as Executors of "
            "Blanche Wesselman, Deceased, Respondents, "
            "v. The Engel Company, Inc., et al., "
            "Appellants, et al., Defendants",
            "case_name_abbreviation": "Wesselman v. Engel Co.",
            "case_name_cl": " McQuillan v. Schechter",
            "overlaps": 0,
        }

        # A name printed in capitals keeps its words
        case_4_data = {
            "case_name_full": "James Sthubin, Appellant, v. the State of "
            "Florida, Appellee",
            "case_name_abbreviation": "James Sthubin v. State of Florida",
            "case_name_cl": "JAMES STHUBIN v. THE STATE OF FLORIDA",
            "overlaps": 3,
        }

        cases = [case_1_data, case_2_data, case_3_data, case_4_data]

        for case in cases:
            harvard_case = f"{case.get('case_name_full')} {case.get('case_name_abbreviation')}"
            overlap = winnow_case_name(
                case.get("case_name_cl")
            ) & winnow_case_name(harvard_case)

            self.assertEqual(len(overlap), case.get("overlaps"))


class CorpusImporterManagementCommmandsTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="nyappdiv")

        # Create object person
        cls.judge = PersonWithChildrenFactory.create(
            name_first="Paul",
            name_middle="J.",
            name_last="Yesawich",
            name_suffix="jr",
            date_dob="1923-11-27",
            date_granularity_dob="%Y-%m-%d",
        )
        position = PositionFactory.create(court=cls.court, person=cls.judge)
        cls.judge.positions.add(position)

        cls.judge_2 = PersonWithChildrenFactory.create(
            name_first="Harold",
            name_middle="Fleming",
            name_last="Snead",
            name_suffix="jr",
            date_dob="1903-06-16",
            date_granularity_dob="%Y-%m-%d",
            date_dod="1987-12-23",
            date_granularity_dod="%Y-%m-%d",
        )
        position_2 = PositionFactory.create(
            court=cls.court, person=cls.judge_2
        )
        cls.judge_2.positions.add(position_2)

    def test_normalize_author_str(self):
        """Normalize author_str field in opinions in Person object."""
        # Create opinion cluster with opinion and docket
        cluster = (
            OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Foo v. Bar",
                    case_name_full="Foo v. Bar",
                ),
                case_name="Foo v. Bar",
                date_filed=date.today(),
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text="Sample text",
                    author_str="Yesawich",
                    author=None,
                ),
            ),
        )

        # Check that the opinion doesn't have an author
        self.assertEqual(cluster[0].sub_opinions.all().first().author, None)

        # Run function to normalize authors in opinions
        normalize_authors_in_opinions()

        # Reload field values from the database.
        cluster[0].refresh_from_db()

        #  Check that the opinion now have an author
        self.assertEqual(
            cluster[0].sub_opinions.all().first().author, self.judge
        )

    def test_normalize_panel_str(self):
        """Normalize judges string field into panel field(m2m)."""
        cluster = OpinionClusterWithParentsFactory(
            docket=DocketFactory(
                court=self.court,
                case_name="Lorem v. Ipsum",
                case_name_full="Lorem v. Ipsum",
            ),
            case_name="Lorem v. Ipsum",
            date_filed=date.today(),
            judges="Snead, Yesawich",
        )

        # Check panel is empty
        self.assertEqual(len(cluster.panel.all()), 0)

        # Run function to normalize panel in opinion clusters
        normalize_panel_in_opinioncluster()

        # Reload field values from the database
        cluster.refresh_from_db()

        # Check that the opinion cluster now have judges in panel
        self.assertEqual(len(cluster.panel.all()), 2)


@patch(
    "cl.corpus_importer.management.commands.clean_up_mis_matched_dockets.download_file",
    side_effect=lambda a: {
        "name_abbreviation": "Benedict v. Hankook",
        "name": "Robert BENEDICT, Plaintiff, v. HANKOOK",
        "docket_number": "Civil Action No. 3:17\u2013cv\u2013109",
    },
)
class CleanUpMisMatchedDockets(TestCase):
    """Test find_and_fix_mis_matched_dockets method that finds and fixes mis matched opinion dockets added by Harvard importer."""

    @classmethod
    def setUpTestData(cls):
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        # Opinion cluster with mis matched docket.
        cls.cluster = (
            OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(
                    court=cls.court,
                    source=Docket.HARVARD,
                    case_name="Glover vs Pridemore",
                    case_name_full="Glover vs Pridemore",
                    docket_number="2:17-cv-00109",
                    pacer_case_id="12345",
                ),
                case_name="Foo v. Bar",
                date_filed=date.today(),
            ),
        )
        cf = ContentFile(b"Hello World att 1")
        cls.cluster[0].filepath_json_harvard.save("file.json", cf)

        # Opinion cluster with correct docket
        cluster_2 = (
            OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(
                    court=cls.court,
                    source=Docket.HARVARD,
                    case_name="Foo v. Bar",
                    case_name_full="Foo v. Bar",
                    docket_number="2:17-cv-00109",
                    pacer_case_id=None,
                ),
                case_name="Foo v. Bar",
                date_filed=date.today(),
            ),
        )
        cf = ContentFile(b"Hello World att 1")
        cluster_2[0].filepath_json_harvard.save("file.json", cf)

    def test_find_mis_matched_docket(self, mock_download_ia):
        """Test only find and report mis matched dockets."""
        dockets = Docket.objects.all()
        self.assertEqual(dockets.count(), 2)
        mis_matched_dockets = find_and_fix_mis_matched_dockets(fix=False)
        self.assertEqual(len(mis_matched_dockets), 1)
        self.assertEqual(dockets.count(), 2)

    def test_find_and_fix_mis_matched_dockets(self, mock_download_ia):
        """Test find and fix mis matched dockets."""
        cluster = self.cluster[0]
        mis_matched_docket = cluster.docket
        dockets = Docket.objects.all()
        self.assertEqual(dockets.count(), 2)
        mis_matched_dockets = find_and_fix_mis_matched_dockets(fix=True)
        self.assertEqual(len(mis_matched_dockets), 1)
        self.assertEqual(dockets.count(), 3)

        cluster.refresh_from_db()
        self.assertEqual(
            cluster.docket.docket_number, "Civil Action No. 3:17–cv–109"
        )
        self.assertEqual(cluster.docket.case_name, "Benedict v. Hankook")
        self.assertEqual(cluster.docket.source, Docket.HARVARD)

        # The mis matched docket is preserved, fix its source to RECAP.
        mis_matched_docket.refresh_from_db()
        self.assertEqual(mis_matched_docket.source, Docket.RECAP)


class HarvardMergerTests(TestCase):
    def setUp(self):
        """Setup harvard merger tests."""
        self.read_json_patch = patch(
            "cl.corpus_importer.management.commands.harvard_merge.read_json"
        )
        self.read_json_func = self.read_json_patch.start()

    def tearDown(self) -> None:
        """Tear down patches and remove added objects."""
        Docket.objects.all().delete()
        self.read_json_patch.stop()

    def test_merger(self):
        """Can we identify opinions correctly even when they are slightly different."""
        case_data = {
            "name": "CANNON v. THE STATE",
            "name_abbreviation": "Cannon v. State",
            "decision_date": "1944-11-18",
            "docket_number": "30614",
            "casebody": {
                "status": "ok",
                "data": '<casebody firstpage="757" lastpage="758" xmlns="http://nrs.harvard.edu/urn-3:HLS.Libr.US_Case_Law.Schema.Case_Body:v1">\n  <docketnumber id="b795-7">30614.</docketnumber>\n  <parties id="AAY">CANNON <em>v. </em>THE STATE.</parties>\n  <decisiondate id="b795-9">Decided November 18, 1944.</decisiondate>\n  <attorneys id="b796-4"><page-number citation-index="1" label="758">*758</page-number><em>B. B. Giles, </em>for plaintiff in error.</attorneys>\n  <attorneys id="b796-5"><em>Lindley W. Gamp, solicitor, John A. Boyhin, solicitor-general,. Durwood T. Bye, </em>contra.</attorneys>\n  <opinion type="majority">\n    <author id="b796-6">Broyles, C. J.</author>\n    <p id="Auq">(After stating the foregoing facts.) After the-disposal of counts 2 and 3, the only charge before the court and jury was that the defendant had sold distilled spirits and alcohol as a retail dealer, without first obtaining a license from the State Revenue Commissioner. The evidence adduced to show the guilt, of the accused on count 1 was wholly circumstantial, and was insufficient to exclude every reasonable hypothesis except that of his-guilt, and it failed to show beyond a reasonable doubt that he had sold distilled spirits or alcohol. The cases of <em>Thomas </em>v. <em>State, </em>65 <em>Ga. App. </em>749 (16 S. E. 2d, 447), and <em>Martin </em>v. <em>State, </em>68 <em>Ga. App. </em>169 (22 S. E. 2d, 193), cited in behalf of the defendant in error, are distinguished by their facts from this case. The verdict was-contrary to law and the evidence; and the overruling of the certiorari was error. <em>Judgment reversed.</em></p>\n    <judges id="Ae85">\n      <em>MacIntyre, J., concurs.</em>\n    </judges>\n  </opinion>\n  <opinion type="concurrence">\n    <author id="b796-7">Gardner, J.,</author>\n    <p id="AK2">concurring specially: Under the record the judgment should be reversed for another reason. Since the jury, based on the same evidence, found the defendant not guilty on count 2 for possessing liquors, and a verdict finding him guilty on count 1 for selling intoxicating liquors, the verdicts are repugnant and void as being inconsistent verdicts by the same jury based on the same \'evidence. <em>Britt </em>v. <em>State, </em>36 <em>Ga. App. </em>668 (137 S. E. 791), and cit.; <em>Kuck </em>v. <em>State, </em>149 <em>Ga. </em>191 (99 S. E. 622). I concur in the reversal for this additional reason.</p>\n  </opinion>\n</casebody>\n',
            },
        }
        self.read_json_func.return_value = case_data

        lead = """<p>The overruling of the certiorari was error.</p>
            <p><center>                       DECIDED NOVEMBER 18, 1944.</center>
            John Cannon was tried in the criminal court of Fulton County on an accusation containing three counts. Count I charged that in said county on July 24, 1943, he "did engage in and sell, as a retail dealer, distilled spirits and alcohol, without first obtaining a license from the State Revenue Commissioner of the State of Georgia." Count 2 charged that on July 24, 1943, he possessed forty-eight half pints and three pints of whisky in Fulton County, and had not been licensed by the State Revenue Commissioner to sell whisky as a retail or wholesale dealer. Count 3 charged that on September 24, 1943, in said county, he sold malt beverages as a retail dealer, without first securing a license from the State Revenue Commissioner. On the trial, after the close of the State's evidence, counsel for the accused made a motion that count 2 be stricken, and that a verdict for the defendant be directed on counts 1 and 3. The court sustained the motion as to counts 2 and 3, but overruled it as to count 1. The jury returned a verdict of guilty on count 1, and of not guilty on counts 2 and 3. Subsequently the defendant's certiorari was overruled by a judge of the superior court and that judgment is assigned as error. <span class="star-pagination">*Page 758</span>
            After the disposal of counts 2 and 3, the only charge before the court and jury was that the defendant had sold distilled spirits and alcohol as a retail dealer, without first obtaining a license from the State Revenue Commissioner. The evidence adduced to show the guilt of the accused on count 1 was wholly circumstantial, and was insufficient to exclude every reasonable hypothesis except that of his guilt, and it failed to show beyond a reasonable doubt that he had sold distilled spirits or alcohol. The cases of <em>Thomas</em> v. <em>State,</em> <cross_reference><span class="citation no-link">65 Ga. App. 749</span></cross_reference> (<cross_reference><span class="citation" data-id="3407553"><a href="/opinion/3412403/thomas-v-state/">16 S.E.2d 447</a></span></cross_reference>), and <em>Martin</em> v. <em>State,</em> <cross_reference><span class="citation no-link">68 Ga. App. 169</span></cross_reference> (<cross_reference><span class="citation" data-id="3405716"><a href="/opinion/3410794/martin-v-state/">22 S.E.2d 193</a></span></cross_reference>), cited in behalf of the defendant in error, are distinguished by their facts from this case. The verdict was contrary to law and the evidence; and the overruling of the certiorari was error.</p>
            <p><em>Judgment reversed. MacIntyre, J., concurs.</em></p>"""
        concurrence = """<p>Under the record the judgment should be reversed for another reason. Since the jury, based on the same evidence, found the defendant not guilty on count 2 for possessing liquors, and a verdict finding him guilty on count 1 for selling intoxicating liquors, the verdicts are repugnant and void as being inconsistent verdicts by the same jury based on the same evidence. <em>Britt</em> v. <em>State,</em> <cross_reference><span class="citation no-link">36 Ga. App. 668</span></cross_reference>
            (<cross_reference><span class="citation no-link">137 S.E. 791</span></cross_reference>), and cit.; <em>Kuck</em> v. <em>State,</em> <cross_reference><span class="citation" data-id="5582722"><a href="/opinion/5732248/kuck-v-state/">149 Ga. 191</a></span></cross_reference>
            (<cross_reference><span class="citation no-link">99 S.E. 622</span></cross_reference>). I concur in the reversal for this additional reason.</p>"""

        cluster = OpinionClusterWithMultipleOpinionsFactory(
            source=ClusterSources.COLUMBIA_ARCHIVE,
            docket=DocketFactory(source=Docket.COLUMBIA),
            sub_opinions__data=[
                {
                    "type": "020lead",
                    "html_with_citations": lead,
                    "author_str": "Broyles",
                },
                {
                    "type": "030concurrence",
                    "html_with_citations": concurrence,
                    "author_str": "Gardner",
                },
            ],
        )

        self.assertEqual(
            cluster.attorneys,
            "",
            msg="This value should be empty unless you have specified it in "
            "the factory.",
        )

        self.assertEqual(
            cluster.judges,
            "",
            msg="This value should be empty unless you have specified it in "
            "the factory.",
        )

        self.assertEqual(cluster.sub_opinions.all().count(), 2)

        merge_opinion_clusters(cluster_id=cluster.id)

        cluster.refresh_from_db()

        self.assertEqual(cluster.sub_opinions.all().count(), 2)

        self.assertEqual(
            cluster.attorneys,
            "B. B. Giles, for plaintiff in error., Lindley W. Gamp, "
            "solicitor, John A. Boyhin, solicitor-general,. Durwood T. Bye, "
            "contra.",
        )

        self.assertEqual(
            cluster.judges,
            "Broyles, Gardner, MacIntyre",
        )

    def test_non_overlapping(self):
        """Can we find fields that need merging."""
        case_data = {
            "casebody": {
                "data": '<casebody> <attorneys><page-number citation-index="1" label="758">*758</page-number><em>B. B. Giles, </em>for plaintiff in error.</attorneys>\n  <attorneys id="b796-5"><em>Lindley W. Gamp, solicitor, John A. Boyhin, solicitor-general,. Durwood T. Bye, </em>contra.</attorneys>\n  <opinion type="majority"> a simple opinion</opinion>\n</casebody>\n',
            },
        }
        self.read_json_func.return_value = case_data

        cluster = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(),
            attorneys="B. B. Giles, Lindley W. Gamp, and John A. Boyhin",
        )
        clean_dictionary = combine_non_overlapping_data(cluster, case_data)
        self.assertEqual(
            clean_dictionary,
            {
                "attorneys": (
                    "B. B. Giles, for plaintiff in error., Lindley W. Gamp, solicitor, John A. Boyhin, solicitor-general,. Durwood T. Bye, contra.",
                    "B. B. Giles, Lindley W. Gamp, and John A. Boyhin",
                )
            },
            msg="Should find differences to merge",
        )

        # Test that we can ignore matching fields
        cluster = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(),
            attorneys="B. B. Giles, for plaintiff in error., Lindley W. Gamp, solicitor, John A. Boyhin, solicitor-general,. Durwood T. Bye, contra.",
        )
        clean_dictionary = combine_non_overlapping_data(cluster, case_data)
        self.assertEqual(clean_dictionary, {}, msg="Attorneys are the same")

    def test_docket_number_merger(self):
        """Can we choose the correct docket number."""
        docket = DocketFactory(docket_number="17-3000")
        cluster = OpinionClusterWithParentsFactory(id=4, docket=docket)
        updated_docket_number = merge_docket_numbers(
            cluster, "Master Docket No. 17-3000L"
        )
        docket.docket_number = updated_docket_number
        docket.save()
        docket.refresh_from_db()
        self.assertEqual(docket.docket_number, "Master Docket 17-3000L")

    def test_sources_query(self):
        """Test query for Non Harvard Sources."""
        OpinionClusterFactory(
            source=ClusterSources.COLUMBIA_ARCHIVE,
            docket=DocketFactory(source=Docket.COLUMBIA),
            id=1,
            filepath_json_harvard="/the/file/path.json",
        )
        OpinionClusterFactory(
            source=ClusterSources.HARVARD_CASELAW,
            docket=DocketFactory(source=Docket.HARVARD),
            id=2,
            filepath_json_harvard="/a/file/path.json",
        )
        OpinionClusterFactory(
            source=ClusterSources.COLUMBIA_ARCHIVE_M_HARVARD,
            docket=DocketFactory(source=Docket.HARVARD_AND_COLUMBIA),
            id=3,
            filepath_json_harvard="/some/file/path.json",
        )
        OpinionClusterFactory(
            source=ClusterSources.COURT_WEBSITE,
            docket=DocketFactory(source=Docket.SCRAPER),
            id=4,
            filepath_json_harvard="/my/file/path.json",
        )
        OpinionClusterFactory(
            source=ClusterSources.COURT_WEBSITE,
            docket=DocketFactory(source=Docket.SCRAPER),
            id=5,
            filepath_json_harvard=None,
        )
        OpinionClusterFactory(
            docket=DocketFactory(source=Docket.HARVARD),
            id=6,
            filepath_json_harvard="",
        )

        cluster_ids = (
            OpinionCluster.objects.filter(
                docket__source__in=[
                    s[0]
                    for s in Docket.SOURCE_CHOICES
                    if "Harvard" not in s[1]
                ],
                filepath_json_harvard__isnull=False,
            )
            .exclude(filepath_json_harvard__exact="")
            .values_list("id", flat=True)
        )

        self.assertEqual([1, 4], list(sorted(cluster_ids)))

        case_data = {
            "docket_number": "345",
            "name_abbreviation": "A v. B",
            "name": "A v. B",
            "casebody": {
                "data": '<casebody><opinion type="majority">An opinion</opinion></casebody>'
            },
        }

        self.read_json_func.return_value = case_data

        cluster_ids = OpinionCluster.objects.filter(
            docket__source__in=[
                s[0] for s in Docket.SOURCE_CHOICES if "Harvard" not in s[1]
            ],
            filepath_json_harvard__isnull=False,
        ).values_list("id", flat=True)

        for id in cluster_ids:
            merge_opinion_clusters(cluster_id=id)

        self.assertEqual([1, 4, 5], list(sorted(cluster_ids)))

    def test_add_opinions_without_authors_in_cl(self):
        """Can we add opinions and update empty author_str fields via the Harvard merger?"""
        cluster = OpinionClusterWithMultipleOpinionsFactory(
            source=ClusterSources.COLUMBIA_ARCHIVE,
            docket=DocketFactory(source=Docket.COLUMBIA),
            sub_opinions__data=[
                {"author_str": "", "plain_text": "My opinion"},
                {"author_str": "", "plain_text": "I disagree"},
            ],
        )
        case_data = {
            "docket_number": "345",
            "name_abbreviation": "A v. B",
            "name": "A v. B",
            "casebody": {
                "data": '<casebody> <opinion type="majority"> '
                "<author>Broyles, C. J.</author>My opinion</opinion>"
                ' <opinion type="dissent"><author>Gardner, J.,</author>'
                "I disagree </opinion>"
                "</casebody>",
            },
        }
        self.read_json_func.return_value = case_data

        # Before merge: both opinions should have empty authors
        opinions = Opinion.objects.filter(cluster_id=cluster.id).order_by(
            "author_str"
        )
        self.assertEqual(
            list(opinions.values_list("author_str", flat=True)), ["", ""]
        )

        cluster_ids = OpinionCluster.objects.filter(
            docket__source__in=[
                s[0] for s in Docket.SOURCE_CHOICES if "Harvard" not in s[1]
            ],
            filepath_json_harvard__isnull=False,
        ).values_list("id", flat=True)

        for cluster_id in cluster_ids:
            merge_opinion_clusters(cluster_id=cluster_id)

        cluster.refresh_from_db()

        # After merge: authors should be populated from Harvard data
        opinions = Opinion.objects.filter(cluster_id=cluster.id).order_by(
            "author_str"
        )
        self.assertEqual(opinions.count(), 2)
        self.assertEqual(
            list(opinions.values_list("author_str", flat=True)),
            ["Broyles", "Gardner"],
        )
        self.assertNotEqual(opinions[0].xml_harvard, "")
        self.assertEqual(cluster.docket.source, Docket.HARVARD_AND_COLUMBIA)

    def test_add_opinions_with_authors_in_cl(self):
        """Can we update an opinion and leave author_str alone if already assigned."""
        cluster = OpinionClusterWithMultipleOpinionsFactory(
            source=ClusterSources.COLUMBIA_ARCHIVE,
            docket=DocketFactory(source=Docket.COLUMBIA),
            sub_opinions__data=[
                {"author_str": "Broyles", "plain_text": "My opinion"},
                {"author_str": "Gardner", "plain_text": "I disagree"},
            ],
        )
        case_data = {
            "docket_number": "345",
            "name_abbreviation": "A v. B",
            "name": "A v. B",
            "casebody": {
                "data": '<casebody> <opinion type="majority"> '
                "<author>Broyles, C. J.</author>My opinion</opinion>"
                ' <opinion type="dissent"><author>Gardner, J.,</author>'
                "I disagree </opinion>"
                "</casebody>",
            },
        }

        self.read_json_func.return_value = case_data

        author_query = Opinion.objects.filter(
            cluster_id=cluster.id
        ).values_list("author_str", flat=True)

        self.assertEqual(sorted(list(author_query)), ["Broyles", "Gardner"])

        merge_opinion_clusters(cluster_id=cluster.id)

        cluster.refresh_from_db()
        author_query = Opinion.objects.filter(
            cluster_id=cluster.id
        ).values_list("author_str", flat=True)

        self.assertEqual(
            Opinion.objects.filter(cluster_id=cluster.id).count(),
            2,
            msg="Oops",
        )

        self.assertNotEqual(
            Opinion.objects.filter(cluster_id=cluster.id)[0].xml_harvard, ""
        )

        self.assertEqual(cluster.docket.source, Docket.HARVARD_AND_COLUMBIA)

        self.assertEqual(sorted(list(author_query)), ["Broyles", "Gardner"])

    def test_merge_overlap_judges(self):
        """Can we merge overlap judge names?"""
        for item in [
            # Format: (cl judge, harvard prepared data, expected output)
            # CL item #4575556
            (
                "Barbera",
                "Barbera",
                "",  # No need to update value, expected output is empty
            ),
            # CL item #4573873
            (
                "Simpson, J. ~ Concurring Opinion by Pellegrini, Senior Judge",
                "Simpson",
                "",  # No need to update, cl data is better than harvard data
            ),
            (
                "January 1st 2020",  # CL  #bad data example
                "Simpson, J. ~ Concurring Opinion by Pellegrini, Senior Judge",
                # Harvard
                "Pellegrini, Simpson",  # harvard data is good, save it
            ),
            # CL item #4576003
            (
                "French, J.",
                "Fischer, French, Kennedy",
                "Fischer, French, Kennedy",
            ),
            # CL item #4576003
            (
                "Leavitt, President Judge",
                "Leavitt",
                "",  # extracted data is the same, no need to update
            ),
            # CL item #1301211
            (
                "Mikell",
                "MlKELL",  # there is a typo in the name, but it is very similar, we shouldn't be throwing an exception
                "Mikell",
            ),
        ]:
            # Pass a fake cluster id, it is only necessary to log a message when
            # skip_judge_merger option is set
            data_to_update = merge_judges((item[1], item[0]), cluster_id=12345)
            self.assertEqual(data_to_update.get("judges", ""), item[2])

    def test_merge_overlap_casenames(self):
        """Can we merge overlap case names?"""
        for item in [
            # CL item #4571581
            (
                {
                    "name": "Vivian PEREZ, Administratrix (Estate of Andres "
                    "Burgos) v. METROPOLITAN DISTRICT COMMISSION",
                    "name_abbreviation": "Perez v. Metro. Dist. Comm'n",
                },
                {
                    "cl_case_name": "Perez v. Metropolitan District Commisssion",
                    "cl_case_name_full": "",
                },
                {
                    "expected_case_name": "",
                    "expected_case_name_full": "Vivian PEREZ, Administratrix "
                    "(Estate of Andres Burgos) v. "
                    "METROPOLITAN DISTRICT "
                    "COMMISSION",
                },
            ),
            # CL item #4574207
            (
                {
                    "name": "Randy WEYERMAN v. FREEMAN EXPOSITIONS, INC., "
                    "Employer, and Old Republic Insurance Company, "
                    "Insurance Carrier",
                    "name_abbreviation": "Weyerman v. Freeman Expositions, "
                    "Inc.",
                },
                {
                    "cl_case_name": "Weyerman v. Freeman Expositions",
                    "cl_case_name_full": "",
                },
                {
                    "expected_case_name": "Weyerman v. Freeman Expositions, "
                    "Inc.",
                    "expected_case_name_full": "Randy WEYERMAN v. FREEMAN "
                    "EXPOSITIONS, INC., Employer, "
                    "and Old Republic Insurance "
                    "Company, Insurance Carrier",
                },
            ),
            # CL item #4576005
            (
                {
                    "name": "The STATE EX REL. MURRAY v. STATE EMPLOYMENT "
                    "RELATIONS BOARD",
                    "name_abbreviation": "State ex rel. Murray v. State "
                    "Emp't Relations Bd",
                },
                {
                    "cl_case_name": "State ex rel. Murray v. State Emp. "
                    "Relations Bd. (Slip Opinion)",
                    "cl_case_name_full": "",
                },
                {
                    "expected_case_name": "The State Ex Rel. Murray v. State "
                    "Employment Relations Board",
                    "expected_case_name_full": "State Ex Rel. Murray v. "
                    "State Emp. Relations Bd. ("
                    "Slip Opinion)",
                },
            ),
        ]:
            cluster = OpinionClusterWithParentsFactory(
                case_name=item[1].get("cl_case_name"),
                case_name_full=item[1].get("cl_case_name_full"),
            )

            data_to_update = merge_case_names(
                cluster,
                item[0],
                case_name_key="name_abbreviation",
                case_name_full_key="name",
            )

            self.assertEqual(
                data_to_update.get("case_name", ""),
                item[2].get("expected_case_name"),
            )

            self.assertEqual(
                data_to_update.get("case_name_full", ""),
                item[2].get("expected_case_name_full"),
            )

    def test_merge_date_filed(self):
        """Can we merge date filed?"""
        # Item format: (harvard_decision_date, cl date_filed, expected output)
        for item in [
            # CL item #4549197
            ("2018-10-23", date(2018, 11, 1), date(2018, 10, 23)),
            # CL item #4549214
            ("2018-10-19", date(2018, 11, 1), date(2018, 10, 19)),
            # CL item #4548724
            ("2018-10-30", date(2018, 11, 6), date(2018, 10, 30)),
        ]:
            cluster = OpinionClusterWithParentsFactory(
                date_filed=item[1],
                docket=DocketFactory(source=Docket.SCRAPER),
            )

            data_to_update = merge_cluster_dates(
                cluster, "date_filed", (item[0], item[1])
            )
            cluster.refresh_from_db()

            self.assertEqual(data_to_update.get("date_filed"), item[2])

    def test_update_docket_source(self):
        """Can we update docket source?"""
        docket_1 = DocketFactory(source=Docket.RECAP)
        cluster_1 = OpinionClusterWithParentsFactory(docket=docket_1)
        update_docket_source(cluster_1)
        docket_1.refresh_from_db()
        self.assertEqual(docket_1.source, Docket.HARVARD_AND_RECAP)

        with self.assertRaises(DocketSourceException):
            # Raise DocketSourceException if the initial source already contains
            # Harvard.
            docket_2 = DocketFactory(
                source=Docket.RECAP_AND_SCRAPER_AND_HARVARD
            )
            cluster_2 = OpinionClusterWithParentsFactory(docket=docket_2)
            update_docket_source(cluster_2)
            docket_2.refresh_from_db()

    def test_update_cluster_source(self):
        """Can we update cluster source?"""
        cluster_1 = OpinionClusterWithParentsFactory(
            source=ClusterSources.COURT_WEBSITE
        )
        update_cluster_source(cluster_1)
        cluster_1.refresh_from_db()
        self.assertEqual(cluster_1.source, ClusterSources.COURT_M_HARVARD)

        # Any source can now be merged with Harvard deterministically
        cluster_2 = OpinionClusterWithParentsFactory(
            source=ClusterSources.INTERNET_ARCHIVE
        )
        update_cluster_source(cluster_2)
        cluster_2.refresh_from_db()
        self.assertEqual(cluster_2.source, "AU")

    def test_merge_strings(self):
        """Can we choose the best string to fill the field?"""
        cluster = OpinionClusterWithParentsFactory(
            attorneys="A. G. Allen and O. N. Gibson, for appellants."
        )

        changed_values_dictionary = {
            "attorneys": (
                "A. G. Allen and O. N. Gibson, for appellants., H. G. Brome "
                "and C. H. Harkins, for respondents.",
                "A. G. Allen and O. N. Gibson, for appellants.",
            )
        }

        data_to_update = merge_strings(
            "attorneys", changed_values_dictionary.get("attorneys")
        )

        cluster.refresh_from_db()

        self.assertEqual(
            data_to_update.get("attorneys"),
            "A. G. Allen and O. N. Gibson, for appellants., H. G. Brome and "
            "C. H. Harkins, for respondents.",
        )

    def test_judge_name_extraction(self):
        """Can we extract out judges properly."""
        test_pairs = [
            (
                # Test if we are tripped up by multiple judge names in tag
                "ARNOLD, Circuit Judge, with whom BRIGHT, Senior Circuit Judge, and McMILLIAN and MAGILL, Circuit Judges, join,:",
                "Arnold",
            ),
            (
                # Test if we have issues with accents
                "POCHÉ, Acting P. J.",
                "Poche",
            ),
            (
                # Test Scottish name and different pattern
                "CHIEF JUSTICE McGRATH",
                "McGRATH",
            ),
            (
                # Test a common word issue, with Common Style
                "PAGE, J.",
                "Page",
            ),
            (
                # Test if CAPITALIZED words in long string causes issue
                "J. Michael Seabright, Chief United States District Judge         I.           INTRODUCTION",
                "Seabright",
            ),
            (
                # Test Surnames with numerals
                "WILLIAM H. PAULEY III, United States District Judge:",
                "Pauley III",
            ),
            (
                # Test apostrophes
                "Joseph E. O\u2019Neill, Presiding Judge.",
                "O'Neill",
            ),
            (
                # Test Hyphenated names
                "BAMATTRE-MANOUKIAN, Acting P. J.\u2014 2",
                "Bamattre-Manoukian",
            ),
            (
                # Test common who word name
                "De Vane, District Judge",
                "De Vane",
            ),
            (
                # Test another common two word name, titled
                "Van Goth, District Judge",
                "Van Goth",
            ),
            (
                # Test common two word, capitalized
                "VAN GOGH, District Judge",
                "Van Gogh",
            ),
            (
                # Test Simple name
                "Judge Smith",
                "Smith",
            ),
            (
                # Test honorific
                "Hon. Gonzalo P. Curiel, United States District Judge",
                "Curiel",
            ),
            (
                # Test abbreviated middle name
                "Terrence L. O'Brien, Circuit Judge",
                "O'Brien",
            ),
        ]
        for pair in test_pairs:
            author_str = titlecase(find_just_name(pair[0]))
            self.assertEqual(pair[1], author_str, msg=f"Failed: {pair[1]}")

    def test_panel_extraction(self):
        """Can we extract out judges properly."""
        test_pairs = [
            (
                # Test if we are tripped up by multiple judge names in tag
                "ARNOLD, Circuit Judge, with whom BRIGHT, Senior Circuit Judge, and McMILLIAN and MAGILL, Circuit Judges, join,:",
                ["ARNOLD", "BRIGHT", "MAGILL", "McMILLIAN"],
            ),
            (
                # Normal and
                "Judge MARQUEZ and Judge VOGT concur",
                ["MARQUEZ", "VOGT"],
            ),
            (
                # Test Suffixes
                "Judge MARQUEZ IV and Judge VOGT concur",
                ["MARQUEZ IV", "VOGT"],
            ),
            (
                "DENNIS joined by GRAVES, Circuit JUDGE",
                ["DENNIS", "GRAVES"],
            ),
            (
                "DENNIS joined by GRAVES, Circuit JUDGE",
                ["DENNIS", "GRAVES"],
            ),
            (
                "Present: Qua, C.J., Lummus, Dolan, Spalding, & Williams, JJ.",
                ["Dolan", "Lummus", "Qua", "Spalding", "Williams"],
            ),
            (
                "Argued before VAN BRUNT, P. J., and BARRETT, RUMSEY, PATTERSON, and O’BRIEN, JJ.",
                ["BARRETT", "O'BRIEN", "PATTERSON", "RUMSEY", "VAN BRUNT"],
            ),
        ]
        for pair in test_pairs:
            judge_list = find_all_judges(pair[0])
            self.assertEqual(pair[1], judge_list, msg=f"Failed: {pair[1]}")

    def test_process_harvard_data(self):
        """Can we correctly parse the data from json harvard?"""
        case_data = {
            "name": "CANNON v. THE STATE",
            "name_abbreviation": "Cannon v. State",
            "decision_date": "1944-11-18",
            "docket_number": "30614",
            "casebody": {
                "status": "ok",
                "data": '<casebody firstpage="757" lastpage="758" '
                'xmlns="http://nrs.harvard.edu/urn-3:HLS.Libr'
                ".US_Case_Law"
                '.Schema.Case_Body:v1">\n  <docketnumber '
                'id="b795-7">30614.</docketnumber>\n  <parties '
                'id="AAY">CANNON <em>v. </em>THE STATE.</parties>\n  '
                '<decisiondate id="b795-9">Decided November 18, '
                '1944.</decisiondate>\n  <attorneys id="b796-4"><page-number '
                'citation-index="1" label="758">*758</page-number><em>B. B. '
                "Giles, </em>for plaintiff in error.</attorneys>\n  "
                '<attorneys id="b796-5"><em>Lindley W. Gamp, solicitor, '
                "John A. Boyhin, solicitor-general,. Durwood T. Bye, "
                '</em>contra.</attorneys>\n  <syllabus id="b283-9"> This is '
                "a syllabus example.</syllabus><opinion "
                'type="majority">\n'
                '<author id="b796-6">Broyles, C. J.</author>\n  <p>Sample '
                'text</p>   <judges id="Ae85">\n      <em>MacIntyre, J., '
                "concurs.</em>\n    </judges>\n  </opinion>\n  <opinion "
                'type="concurrence">\n    <author id="b796-7">Gardner, J.,'
                "</author>\n    <p>Sample text</p>\n  "
                "</opinion>\n</casebody>\n",
            },
        }

        all_data = fetch_non_harvard_data(case_data)

        self.assertEqual(
            all_data.get("syllabus"), "<p> This is a syllabus example.</p>"
        )
        self.assertEqual(all_data.get("judges"), "Broyles, Gardner, MacIntyre")
        self.assertEqual(
            all_data.get("attorneys"),
            "B. B. Giles, for plaintiff in error., Lindley W. Gamp, "
            "solicitor, John A. Boyhin, solicitor-general,. Durwood T. Bye, "
            "contra.",
        )


class TexasMergerTest(TestCase):
    def setUp(self):
        """Set up texas merger tests."""
        self.download_task_patch = patch(
            "cl.corpus_importer.tasks.download_texas_document.si"
        )
        self.download_task_mock = self.download_task_patch.start()
        self.extract_document_patch = patch(
            "cl.scrapers.tasks.extract_formatted_text_document.si"
        )
        self.extract_document_mock = self.extract_document_patch.start()
        self.download_document_patch = patch(
            "cl.corpus_importer.tasks.download_document_in_stream"
        )
        self.download_document_mock = self.download_document_patch.start()
        # merge_texas_docket queues a docket alert for new entries. Its
        # semaphore lives in Redis, which parallel test workers share, so
        # keep these tests off it.
        self.enqueue_alert_patch = patch(
            "cl.corpus_importer.tasks.enqueue_docket_alert", return_value=False
        )
        self.enqueue_alert_mock = self.enqueue_alert_patch.start()

    @classmethod
    def setUpTestData(cls):
        """Create test data for Texas merger tests."""
        cls.texas_sc = CourtFactory.create(id="tex")
        cls.texas_cca = CourtFactory.create(id="texcrimapp")
        cls.texas_coa1 = CourtFactory.create(id="txctapp1")
        cls.texas_dc100 = CourtFactory.create(id="texdistct101")
        cls.docket_number_coa1 = "01-25-00011-CV"
        cls.docket_coa1 = DocketFactory.create(
            court=cls.texas_coa1,
            docket_number=cls.docket_number_coa1,
            docket_number_core=make_texas_docket_number_core(
                cls.docket_number_coa1
            ),
        )
        cls.docket_coa1_entry = TexasDocketEntryFactory.create(
            docket=cls.docket_coa1,
        )

    def tearDown(self):
        """Tear down patches."""
        self.download_task_patch.stop()
        self.extract_document_patch.stop()
        self.download_document_patch.stop()
        self.enqueue_alert_patch.stop()

    def get_random_docket_entry_dict(self, **kwargs):
        return fake.random_element(
            (
                TexasSupremeCourtAppellateBriefDictFactory(**kwargs),
                TexasSupremeCourtCaseEventDictFactory(**kwargs),
                TexasAppellateBriefDictFactory(**kwargs),
                TexasCaseEventDictFactory(**kwargs),
            )
        )

    def test_normalize_texas_parties_empty_atty_name(self):
        party_0 = TexasCasePartyDictFactory(representatives=[""])
        # Filter out empty representatives
        parties = [party_0]

        normalized = normalize_texas_parties(parties)

        self.assertEqual(
            normalized,
            [
                {
                    "name": party_0["name"],
                    "type": party_0["type"],
                    "date_terminated": None,
                    "extra_info": "",
                    "attorneys": [],
                }
            ],
        )

    @patch(
        "cl.corpus_importer.tasks.merge_texas_parties",
        return_value=MergeResult.created("Party", 1),
    )
    @patch(
        "cl.corpus_importer.tasks.merge_texas_case_transfers",
        return_value=MergeResult.created("CaseTransfer", 1),
    )
    @patch(
        "cl.corpus_importer.tasks.merge_texas_trial_court_data",
        return_value=MergeResult.created("TrialCourtData", 1),
    )
    @patch(
        "cl.corpus_importer.tasks.merge_texas_docket_originating_court",
        return_value=MergeResult.created("OriginatingCourtInformation", 1),
    )
    def test_merge_docket_entries_integration(
        self,
        mock_texas_oci,
        mock_texas_tcd,
        mock_texas_transfers,
        mock_texas_parties,
    ):
        n_events = fake.random_int(min=0, max=30)
        case_events = sorted(
            [TexasSupremeCourtCaseEventDictFactory() for _ in range(n_events)],
            key=lambda ce: ce["date"],
        )

        if len(case_events) == 0:
            appellate_brief_indices = []
        else:
            appellate_brief_indices = sorted(
                fake.random_elements(range(len(case_events)), unique=True)
            )

        appellate_briefs = [
            TexasSupremeCourtAppellateBriefDictFactory(
                date=case_events[i]["date"],
                type=case_events[i]["type"],
                attachments=case_events[i]["attachments"],
                remarks=case_events[i]["remarks"],
            )
            for i in appellate_brief_indices
        ]

        actual_flags = [
            True if i in appellate_brief_indices else False
            for i in range(len(case_events))
        ]

        docket_dict = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT,
            case_events=case_events,
            appellate_briefs=appellate_briefs,
        )
        original_docket_entries = [
            e["pk"] for e in TexasDocketEntry.objects.all().values("pk")
        ]
        merge_texas_docket(docket_dict)

        docket_entries = list(
            TexasDocketEntry.objects.exclude(
                pk__in=original_docket_entries
            ).order_by("sequence_number")
        )
        self.assertEqual(
            len(docket_entries),
            len(case_events),
            f"Generated {len(docket_entries)} docket entries from {len(case_events)} input case events.",
        )

        ab_index = 0
        for i, docket_entry in enumerate(docket_entries):
            self.assertEqual(
                docket_entry.appellate_brief,
                actual_flags[i],
                f"Docket entry {i} has the wrong appellate brief flag (found {docket_entry.appellate_brief}, expected {actual_flags[i]}).",
            )
            self.assertEqual(
                docket_entry.remarks,
                case_events[i]["remarks"],
                f"Docket entry {i} has the wrong remarks (found {docket_entry.remarks}, expected {case_events[i]['remarks']}).",
            )
            self.assertEqual(
                docket_entry.disposition,
                case_events[i]["disposition"],
                f"Docket entry {i} has the wrong disposition (found {docket_entry.disposition}, expected {case_events[i]['disposition']}).",
            )
            if actual_flags[i]:
                self.assertEqual(
                    docket_entry.description,
                    appellate_briefs[ab_index]["description"],
                    f"Docket entry {i} has the wrong description (found {docket_entry.description}, expected {appellate_briefs[ab_index]['description']}).",
                )
                ab_index += 1
            else:
                self.assertEqual(
                    docket_entry.description,
                    "",
                    f"Docket entry {i} should not have description (found {docket_entry.description}).",
                )

    def test_merge_texas_document_new_document(self):
        """Can we correctly add a new attachment to an existing docket entry?"""
        docket_entry = self.docket_coa1_entry

        input_document = TexasCaseDocumentDictFactory()

        with self.captureOnCommitCallbacks(execute=True):
            result = merge_texas_document(docket_entry, input_document)

        assert result.create is True
        assert result.success is True
        assert result.creates.get("TexasDocument")
        doc_pk = next(iter(result.creates["TexasDocument"]))
        try:
            created_document = TexasDocument.objects.get(pk=doc_pk)
        except ObjectDoesNotExist:
            created_document = None
        assert created_document is not None
        assert created_document.docket_entry_id == docket_entry.id
        assert created_document.description == input_document["description"]
        assert str(created_document.media_id) == input_document["media_id"]
        assert (
            str(created_document.media_version_id)
            == input_document["media_version_id"]
        )
        assert str(created_document.url) == input_document["document_url"]

        self.download_task_mock.assert_called_once_with(created_document.pk)

    def test_merge_texas_document_existing_document_no_update(self):
        """Can we correctly handle an existing document with no update needed?"""
        docket_entry = self.docket_coa1_entry
        input_document = TexasCaseDocumentDictFactory()

        # Create an existing and up to date attachment
        current_document = TexasDocumentFactory.create(
            docket_entry=docket_entry,
            description=input_document["description"],
            media_id=input_document["media_id"],
            media_version_id=input_document["media_version_id"],
            url=input_document["document_url"],
        )
        current_document.filepath_local = "a"
        current_document.save()

        result = merge_texas_document(docket_entry, input_document)

        assert result.create is False
        assert result.update is False
        assert result.success is True
        result_document = TexasDocument.objects.get(pk=current_document.pk)
        assert result_document is not None
        assert result_document.docket_entry_id == docket_entry.id
        assert result_document.description == input_document["description"]
        assert str(result_document.media_id) == input_document["media_id"]
        assert (
            str(result_document.media_version_id)
            == input_document["media_version_id"]
        )
        assert str(result_document.url) == input_document["document_url"]

        self.download_task_mock.assert_not_called()

    def test_merge_texas_document_existing_document_update(self):
        """Can we correctly update an existing document with new version?"""
        docket_entry = self.docket_coa1_entry
        input_document = TexasCaseDocumentDictFactory()
        old_document = TexasCaseDocumentDictFactory(
            media_id=input_document["media_id"],
        )

        current_document = TexasDocumentFactory.create(
            docket_entry=docket_entry,
            description=old_document["description"],
            media_id=old_document["media_id"],
            media_version_id=old_document["media_version_id"],
            url=old_document["document_url"],
        )

        with self.captureOnCommitCallbacks(execute=True):
            result = merge_texas_document(docket_entry, input_document)

        assert result.create is False
        assert result.update is True
        assert result.success is True
        assert current_document.pk in result.updates["TexasDocument"]
        result_document = TexasDocument.objects.get(pk=current_document.pk)
        assert result_document is not None
        assert result_document.docket_entry_id == docket_entry.id
        assert result_document.description == input_document["description"]
        assert str(result_document.media_id) == input_document["media_id"]
        assert (
            str(result_document.media_version_id)
            == input_document["media_version_id"]
        )
        assert str(result_document.url) == input_document["document_url"]

        self.download_task_mock.assert_called_once_with(current_document.pk)

    def test_merge_texas_document_skips_download_when_disabled(self):
        """Are attachment downloads skipped when download_attachments=False?"""
        docket_entry = self.docket_coa1_entry
        input_document = TexasCaseDocumentDictFactory()

        result = merge_texas_document(
            docket_entry, input_document, download_attachments=False
        )

        assert result.create is True
        assert result.success is True
        assert result.creates.get("TexasDocument")
        self.download_task_mock.assert_not_called()

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @mock.patch("cl.lib.microservice_utils.doc_page_count_service")
    @mock.patch("cl.scrapers.utils.get_extension", return_value=".pdf")
    @responses.activate
    def test_merge_texas_document_plaintext_extraction(
        self, ext_mock, pcs_mock, throttle_mock
    ):
        """Ensure plaintext extraction is triggered by `merge_texas_document`."""
        pcs_mock.return_value = httpx.Response(200, text="1")
        # Stop the mocks just for this test
        self.download_task_patch.stop()
        self.extract_document_patch.stop()
        self.download_document_patch.stop()

        input_document = TexasCaseDocumentDictFactory()

        # Slight optimization for the failure case where the merger fails to
        # request a PDF
        def get_test_pdf(
            request: requests.Request,
        ) -> tuple[int, dict[str, str], bytes]:
            with mock_bucket_open("ocr_pdf_test.pdf", "rb") as f:
                return 200, {"Content-Type": "application/pdf"}, f.read()

        response = responses.add_callback(
            responses.GET,
            input_document["document_url"],
            callback=get_test_pdf,
        )

        docket_entry = self.docket_coa1_entry
        with self.captureOnCommitCallbacks(execute=True):
            result = merge_texas_document(docket_entry, input_document)
        docket_entry.refresh_from_db()
        doc_pk = next(iter(result.creates["TexasDocument"]))
        document = TexasDocument.objects.get(pk=doc_pk)

        self.assertEqual(response.call_count, 1)
        self.assertEqual(document.url, input_document["document_url"])
        self.assertTrue(document.filepath_local)
        self.assertIsNone(document.processing_error)
        self.assertIn("UNITED", document.plain_text)

    def test_merge_texas_docket_entry_new_entry(self):
        """Can we correctly handle a docket entry?"""
        case_event = TexasCaseEventDictFactory(
            attachments=[TexasCaseDocumentDictFactory()],
            date=date.fromisoformat("2025-01-02"),
            type="Brief",
        )
        appellate_brief = None
        if fake.boolean():
            appellate_brief = TexasAppellateBriefDictFactory(
                date=case_event["date"],
                type=case_event["type"],
                attachments=case_event["attachments"],
            )

        with self.captureOnCommitCallbacks(execute=True):
            output = merge_texas_docket_entry(
                self.docket_coa1, "2025-01-02.000", case_event, appellate_brief
            )

        self.assertTrue(output.create)
        self.assertFalse(output.update)
        self.assertTrue(output.success)
        self.assertIn("TexasDocketEntry", output.creates)
        entry_pk = next(iter(output.creates["TexasDocketEntry"]))
        created_docket_entry = TexasDocketEntry.objects.get(pk=entry_pk)
        self.assertEqual(created_docket_entry.docket_id, self.docket_coa1.id)
        self.assertEqual(created_docket_entry.entry_type, case_event["type"])
        self.assertEqual(
            created_docket_entry.disposition, case_event["disposition"]
        )
        self.assertEqual(
            created_docket_entry.description,
            appellate_brief["description"] if appellate_brief else "",
        )
        self.assertEqual(
            created_docket_entry.remarks, case_event.get("remarks", "")
        )
        self.assertEqual(created_docket_entry.date_filed, case_event["date"])
        n_attachments = TexasDocument.objects.filter(
            docket_entry_id=created_docket_entry.id
        ).count()
        self.assertEqual(n_attachments, 1)
        self.assertEqual(self.download_task_mock.call_count, 1)

    def test_merge_texas_docket_entry_no_update(self):
        """Can we correctly handle a docket entry update noop?"""
        case_event = TexasCaseEventDictFactory(
            attachments=[TexasCaseDocumentDictFactory()],
            date=date.fromisoformat("2025-01-02"),
            type="Brief",
        )
        appellate_brief = None
        if fake.boolean():
            appellate_brief = TexasAppellateBriefDictFactory(
                date=case_event["date"],
                type=case_event["type"],
                attachments=case_event["attachments"],
            )

        with self.captureOnCommitCallbacks(execute=True):
            result = merge_texas_docket_entry(
                self.docket_coa1, "2025-01-02.000", case_event, appellate_brief
            )
        entry_pk = next(iter(result.creates["TexasDocketEntry"]))
        documents = TexasDocument.objects.filter(docket_entry_id=entry_pk)
        for document in documents:
            document.filepath_local = "a"
            document.save()
        # Reset call count
        self.download_task_mock.reset_mock()

        # noop
        with self.captureOnCommitCallbacks(execute=True):
            output = merge_texas_docket_entry(
                self.docket_coa1, "2025-01-02.000", case_event, appellate_brief
            )

        self.assertFalse(output.create)
        self.assertTrue(output.update)
        self.assertTrue(output.success)
        self.assertIn(entry_pk, output.updates["TexasDocketEntry"])
        created_docket_entry = TexasDocketEntry.objects.get(pk=entry_pk)
        self.assertEqual(created_docket_entry.docket_id, self.docket_coa1.id)
        self.assertEqual(created_docket_entry.entry_type, case_event["type"])
        self.assertEqual(
            created_docket_entry.disposition, case_event["disposition"]
        )
        self.assertEqual(
            created_docket_entry.description,
            appellate_brief["description"] if appellate_brief else "",
        )
        self.assertEqual(
            created_docket_entry.remarks, case_event.get("remarks", "")
        )
        self.assertEqual(created_docket_entry.date_filed, case_event["date"])
        n_attachments = TexasDocument.objects.filter(
            docket_entry_id=created_docket_entry.id
        ).count()
        self.assertEqual(n_attachments, len(case_event["attachments"]))
        self.assertEqual(self.download_task_mock.call_count, 0)

    def test_merge_texas_docket_entry_add_document(self):
        """Can we correctly add a new document to an existing docket entry?"""
        case_event = TexasCaseEventDictFactory(
            attachments=[TexasCaseDocumentDictFactory()],
            date=date.fromisoformat("2025-01-02"),
            type="Brief",
        )
        appellate_brief = None
        if fake.boolean():
            appellate_brief = TexasAppellateBriefDictFactory(
                date=case_event["date"],
                type=case_event["type"],
                attachments=case_event["attachments"],
            )
        initial_n_attachments = len(case_event["attachments"])

        with self.captureOnCommitCallbacks(execute=True):
            result = merge_texas_docket_entry(
                self.docket_coa1, "2025-01-02.000", case_event, appellate_brief
            )
        entry_pk = next(iter(result.creates["TexasDocketEntry"]))
        documents = TexasDocument.objects.filter(docket_entry_id=entry_pk)
        for document in documents:
            document.filepath_local = "a"
            document.save()
        # Reset call count
        self.download_task_mock.reset_mock()

        case_event["attachments"].append(TexasCaseDocumentDictFactory())
        with self.captureOnCommitCallbacks(execute=True):
            output = merge_texas_docket_entry(
                self.docket_coa1, "2025-01-02.000", case_event, appellate_brief
            )

        self.assertTrue(output.create)
        self.assertTrue(output.update)
        self.assertTrue(output.success)
        self.assertIn(entry_pk, output.updates["TexasDocketEntry"])
        created_docket_entry = TexasDocketEntry.objects.get(pk=entry_pk)
        self.assertEqual(created_docket_entry.docket_id, self.docket_coa1.id)
        self.assertEqual(created_docket_entry.entry_type, case_event["type"])
        self.assertEqual(
            created_docket_entry.remarks, case_event.get("remarks", "")
        )
        self.assertEqual(
            created_docket_entry.description,
            appellate_brief["description"] if appellate_brief else "",
        )
        self.assertEqual(
            created_docket_entry.disposition, case_event["disposition"]
        )
        self.assertEqual(created_docket_entry.date_filed, case_event["date"])
        n_attachments = TexasDocument.objects.filter(
            docket_entry_id=created_docket_entry.id
        ).count()
        self.assertEqual(n_attachments, initial_n_attachments + 1)
        self.assertEqual(self.download_task_mock.call_count, 1)

    def test_merge_texas_docket_entry_multiple_matches_with_sequence(self):
        """When multiple entries match by date/type/brief, use the one with matching sequence number."""
        # Create two entries with same date, type, and appellate_brief
        existing_entry_1 = TexasDocketEntryFactory.create(
            docket=self.docket_coa1,
            date_filed=date.fromisoformat("2025-01-02"),
            entry_type="Brief",
            appellate_brief=True,
            sequence_number="2025-01-02.000",
            disposition="First entry",
        )
        existing_entry_2 = TexasDocketEntryFactory.create(
            docket=self.docket_coa1,
            date_filed=date.fromisoformat("2025-01-02"),
            entry_type="Brief",
            appellate_brief=True,
            sequence_number="2025-01-02.001",
            disposition="Second entry",
        )

        case_event = TexasCaseEventDictFactory(
            attachments=[],
            disposition="Updated disposition",
            date=date.fromisoformat("2025-01-02"),
            type="Brief",
        )
        appellate_brief = TexasAppellateBriefDictFactory(
            date=case_event["date"],
            type=case_event["type"],
            attachments=case_event["attachments"],
        )

        # Should match the second entry by sequence number
        output = merge_texas_docket_entry(
            self.docket_coa1, "2025-01-02.001", case_event, appellate_brief
        )

        assert output.create is False
        assert output.update is True
        assert output.success is True
        assert existing_entry_2.pk in output.updates["TexasDocketEntry"]
        updated_entry = TexasDocketEntry.objects.get(pk=existing_entry_2.pk)
        assert updated_entry.disposition == case_event["disposition"]
        assert updated_entry.sequence_number == "2025-01-02.001"
        # Ensure the first entry was not modified
        existing_entry_1.refresh_from_db()
        assert existing_entry_1.disposition == "First entry"

    def test_merge_texas_docket_entry_single_match_updates_entry(self):
        """When exactly one entry matches by date/type/brief, update it even with different sequence number."""
        existing_entry = TexasDocketEntryFactory.create(
            docket=self.docket_coa1,
            date_filed=date.fromisoformat("2025-01-04"),
            entry_type="Brief",
            appellate_brief=True,
            sequence_number="2025-01-04.000",
            disposition="Original description",
        )

        case_event = TexasCaseEventDictFactory(
            attachments=[],
            disposition="Updated disposition",
            date=date.fromisoformat("2025-01-04"),
            type="Brief",
        )
        appellate_brief = TexasAppellateBriefDictFactory(
            date=case_event["date"],
            type=case_event["type"],
            attachments=case_event["attachments"],
        )

        # Should update existing entry and change its sequence number
        output = merge_texas_docket_entry(
            self.docket_coa1, "2025-01-04.001", case_event, appellate_brief
        )

        assert output.create is False
        assert output.update is True
        assert output.success is True
        assert existing_entry.pk in output.updates["TexasDocketEntry"]
        updated_entry = TexasDocketEntry.objects.get(pk=existing_entry.pk)
        assert updated_entry.disposition == case_event["disposition"]
        assert updated_entry.sequence_number == "2025-01-04.001"

    def test_merge_texas_docket_entry_multiple_matches_without_sequence(self):
        """When multiple entries match by date/type/brief but none match sequence, create a new entry."""
        # Create two entries with same date, type, and appellate_brief
        existing_entry_1 = TexasDocketEntryFactory.create(
            docket=self.docket_coa1,
            date_filed=date.fromisoformat("2025-01-03"),
            entry_type="Brief",
            appellate_brief=True,
            sequence_number="2025-01-03.000",
            disposition="First entry",
        )
        existing_entry_2 = TexasDocketEntryFactory.create(
            docket=self.docket_coa1,
            date_filed=date.fromisoformat("2025-01-03"),
            entry_type="Brief",
            appellate_brief=True,
            sequence_number="2025-01-03.001",
            disposition="Second entry",
        )
        case_event = TexasCaseEventDictFactory(
            attachments=[],
            disposition="New third entry",
            date=date.fromisoformat("2025-01-03"),
            type="Brief",
        )
        appellate_brief = TexasAppellateBriefDictFactory(
            date=case_event["date"],
            type=case_event["type"],
            attachments=case_event["attachments"],
        )

        # Should create a new entry since no sequence number matches
        output = merge_texas_docket_entry(
            self.docket_coa1, "2025-01-03.002", case_event, appellate_brief
        )

        assert output.create is True
        assert output.update is False
        assert output.success is True
        assert "TexasDocketEntry" in output.creates
        entry_pk = next(iter(output.creates["TexasDocketEntry"]))
        assert entry_pk not in (existing_entry_1.pk, existing_entry_2.pk)
        new_entry = TexasDocketEntry.objects.get(pk=entry_pk)
        assert new_entry.disposition == case_event["disposition"]
        assert new_entry.sequence_number == "2025-01-03.002"
        # Ensure existing entries were not modified
        existing_entry_1.refresh_from_db()
        existing_entry_2.refresh_from_db()
        assert existing_entry_1.disposition == "First entry"
        assert existing_entry_2.disposition == "Second entry"

    def test_merge_single_party_with_attorney(self):
        """Can we merge a single party with an attorney?"""
        parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="Test Party",
                type="Appellant",
                representatives=["Test Attorney"],
            )
        ]
        merge_texas_parties(self.docket_coa1, parties)

        # Check party was created
        assert Party.objects.filter(name="Test Party").exists()
        party = Party.objects.get(name="Test Party")

        # Check party type was associated with docket
        assert PartyType.objects.filter(
            docket=self.docket_coa1, party=party, name="Appellant"
        ).exists()

        # Check attorney was created
        assert Attorney.objects.filter(name="Test Attorney").exists()

        # Check role was created linking party, attorney, and docket
        assert Role.objects.filter(
            docket=self.docket_coa1,
            party=party,
            attorney__name="Test Attorney",
        ).exists()

    def test_merge_multiple_parties(self):
        """Can we merge multiple parties?"""
        parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="Appellant Party",
                type="Appellant",
                representatives=["Appellant Attorney"],
            ),
            TexasCaseParty(
                name="Appellee Party",
                type="Appellee",
                representatives=[
                    "Appellee Attorney One",
                    "Appellee Attorney Two",
                ],
            ),
        ]
        merge_texas_parties(self.docket_coa1, parties)

        # Check both parties were created
        assert Party.objects.filter(name="Appellant Party").exists()
        assert Party.objects.filter(name="Appellee Party").exists()

        # Check all attorneys were created
        assert Attorney.objects.filter(name="Appellant Attorney").exists()
        assert Attorney.objects.filter(name="Appellee Attorney One").exists()
        assert Attorney.objects.filter(name="Appellee Attorney Two").exists()

        # Check correct number of roles
        assert Role.objects.filter(docket=self.docket_coa1).count() == 3

    def test_merge_party_without_representatives(self):
        """Can we merge a party that has no representatives?"""
        parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="Pro Se Party",
                type="Appellant",
                representatives=[],
            )
        ]
        merge_texas_parties(self.docket_coa1, parties)

        # Check party was created
        assert Party.objects.filter(name="Pro Se Party").exists()

        # Check party type exists
        party = Party.objects.get(name="Pro Se Party")
        assert PartyType.objects.filter(
            docket=self.docket_coa1, party=party, name="Appellant"
        ).exists()

        # No attorneys should be created for this party
        assert (
            Role.objects.filter(docket=self.docket_coa1, party=party).count()
            == 0
        )

    def test_merge_empty_parties_preserves_existing(self):
        """Does merging empty parties preserve existing party data?"""
        # First add some parties
        initial_parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="Existing Party",
                type="Appellant",
                representatives=["Existing Attorney"],
            )
        ]
        merge_texas_parties(self.docket_coa1, initial_parties)
        initial_party_count = self.docket_coa1.parties.count()

        # Now merge empty list
        merge_texas_parties(self.docket_coa1, [])

        # Existing parties should be preserved
        assert self.docket_coa1.parties.count() == initial_party_count

    def test_normalize_single_party_no_representatives(self):
        """Can we normalize a party without representatives?"""
        parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="John Doe",
                type="Appellant",
                representatives=[],
            )
        ]
        result = normalize_texas_parties(parties)
        assert len(result) == 1
        assert result[0]["name"] == "John Doe"
        assert result[0]["type"] == "Appellant"
        assert result[0]["date_terminated"] is None
        assert result[0]["extra_info"] == ""
        assert result[0]["attorneys"] == []

    def test_normalize_single_party_with_representatives(self):
        """Can we normalize a party with multiple representatives?"""
        parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="Jane Smith",
                type="Appellee",
                representatives=[
                    "Attorney One",
                    "Attorney Two",
                    "Attorney Three",
                ],
            )
        ]
        result = normalize_texas_parties(parties)
        assert len(result) == 1
        assert result[0]["name"] == "Jane Smith"
        assert result[0]["type"] == "Appellee"
        assert len(result[0]["attorneys"]) == 3

        # First attorney should be lead
        assert result[0]["attorneys"][0]["name"] == "Attorney One"
        assert result[0]["attorneys"][0]["contact"] == "Attorney One"
        assert result[0]["attorneys"][0]["roles"] == ["LEAD_ATTORNEY"]

        # Subsequent attorneys should have UNKNOWN role
        assert result[0]["attorneys"][1]["name"] == "Attorney Two"
        assert result[0]["attorneys"][1]["roles"] == ["UNKNOWN"]
        assert result[0]["attorneys"][2]["name"] == "Attorney Three"
        assert result[0]["attorneys"][2]["roles"] == ["UNKNOWN"]

    def test_normalize_multiple_parties(self):
        """Can we normalize multiple parties?"""
        parties: list[TexasCaseParty] = [
            TexasCaseParty(
                name="Petitioner Corp",
                type="Petitioner",
                representatives=["Lead Counsel"],
            ),
            TexasCaseParty(
                name="Respondent LLC",
                type="Respondent",
                representatives=["Defense Attorney", "Co-Counsel"],
            ),
        ]
        result = normalize_texas_parties(parties)
        assert len(result) == 2

        assert result[0]["name"] == "Petitioner Corp"
        assert result[0]["type"] == "Petitioner"
        assert len(result[0]["attorneys"]) == 1
        assert result[0]["attorneys"][0]["roles"] == ["LEAD_ATTORNEY"]

        assert result[1]["name"] == "Respondent LLC"
        assert result[1]["type"] == "Respondent"
        assert len(result[1]["attorneys"]) == 2

    def test_normalize_empty_parties_list(self):
        """Can we handle an empty parties list?"""
        result = normalize_texas_parties([])
        assert result == []

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @mock.patch("cl.lib.microservice_utils.doc_page_count_service")
    @mock.patch("cl.scrapers.utils.get_extension", return_value=".pdf")
    @responses.activate
    def test_download_texas_document_pdf_success(
        self, ext_mock, pcs_mock, throttle_mock
    ):
        """Can we successfully download a PDF for a TexasDocument?"""
        self.download_document_patch.stop()
        texas_document = TexasDocumentFactory.create(
            docket_entry__date_filed=date(2024, 3, 1)
        )

        def get_test_pdf(
            request: requests.Request,
        ) -> tuple[int, dict[str, str], bytes]:
            with mock_bucket_open("ocr_pdf_test.pdf", "rb") as f:
                return 200, {"Content-Type": "application/pdf"}, f.read()

        pdf_response = responses.add_callback(
            responses.GET,
            texas_document.url,
            callback=get_test_pdf,
        )

        pcs_mock.return_value = httpx.Response(200, text="1")

        result = download_texas_document(texas_document.pk)

        self.assertIsNotNone(result)
        texas_document.refresh_from_db()
        docket = texas_document.docket_entry.docket
        bucket = f"gov.uscourts.{docket.court_id}.{docket.pk}"
        self.assertEqual(
            texas_document.filepath_local.name,
            f"recap/{bucket}/{bucket}.2024-03-01.{texas_document.pk}.pdf",
            "Filed in its docket's directory, named for the day it was filed "
            "and for the document itself.",
        )
        self.assertEqual(texas_document.page_count, 1)
        self.assertIsNone(texas_document.processing_error)
        self.assertEqual(pdf_response.call_count, 1)
        self.assertEqual(pcs_mock.call_count, 1)

    def test_download_texas_document_not_found(self):
        """Do we handle a missing TexasDocument gracefully?"""
        non_existent_pk = 99999

        result = download_texas_document(non_existent_pk)

        assert result is None
        self.download_document_mock.assert_not_called()

    def test_download_texas_document_download_failure(self):
        """Do we handle a failed document download gracefully?"""
        texas_document = TexasDocumentFactory.create(
            url="https://example.com/sample.pdf",
        )

        # Mock failed download
        self.download_document_mock.return_value.__enter__.return_value = None

        result = download_texas_document(texas_document.pk)

        assert result is None
        self.download_document_mock.assert_called_once_with(
            "https://example.com/sample.pdf",
            texas_document.pk,
            "texas_",
            require_pdf=False,
        )
        texas_document.refresh_from_db()
        assert not texas_document.filepath_local

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @mock.patch("cl.scrapers.utils.get_extension", return_value=".html")
    def test_download_texas_document_html(self, ext_mock, throttle_mock):
        """Does an HTML document get saved to filepath_local?"""
        from tempfile import NamedTemporaryFile

        texas_document = TexasDocumentFactory.create()

        with NamedTemporaryFile(suffix=".tmp") as tmp:
            tmp.write(b"<html>test</html>")
            tmp.flush()
            tmp.seek(0)
            self.download_document_mock.return_value.__enter__.return_value = (
                tmp,
                "abc123sha1",
            )

            result = download_texas_document(texas_document.pk)

        # HTML is extractable, so extraction is dispatched
        self.assertEqual(result, texas_document.pk)
        self.extract_document_mock.assert_called_once()
        texas_document.refresh_from_db()
        self.assertTrue(texas_document.filepath_local)
        self.assertEqual(texas_document.sha1, "abc123sha1")
        self.assertIn(".html", texas_document.filepath_local.name)
        self.assertIsNone(texas_document.processing_error)
        # No page_count for non-PDFs
        self.assertIsNone(texas_document.page_count)

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @mock.patch("cl.scrapers.utils.get_extension", return_value=".mp3")
    def test_download_texas_document_mp3_skips_extraction(
        self, ext_mock, throttle_mock
    ):
        """Does an MP3 get saved but skip extraction?"""
        from tempfile import NamedTemporaryFile

        texas_document = TexasDocumentFactory.create()

        with NamedTemporaryFile(suffix=".tmp") as tmp:
            tmp.write(b"fake mp3 data")
            tmp.flush()
            tmp.seek(0)
            self.download_document_mock.return_value.__enter__.return_value = (
                tmp,
                "mp3sha1hash",
            )

            result = download_texas_document(texas_document.pk)

        # MP3 is not extractable — no extraction dispatched
        self.assertEqual(result, texas_document.pk)
        self.extract_document_mock.assert_not_called()
        texas_document.refresh_from_db()
        self.assertTrue(texas_document.filepath_local)
        self.assertEqual(texas_document.sha1, "mp3sha1hash")
        self.assertIn(".mp3", texas_document.filepath_local.name)
        self.assertEqual(
            texas_document.ocr_status, TexasDocument.OCR_UNNECESSARY
        )
        self.assertIsNone(texas_document.processing_error)
        self.assertFalse(texas_document.plain_text)

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @mock.patch("cl.scrapers.utils.get_extension", return_value=".docx")
    @mock.patch("cl.search.state.shared.logger")
    def test_download_texas_document_unknown_extension_logged(
        self, logger_mock, ext_mock, throttle_mock
    ):
        """Do we log a warning for unknown file types but still save them?"""
        from tempfile import NamedTemporaryFile

        texas_document = TexasDocumentFactory.create()

        with NamedTemporaryFile(suffix=".tmp") as tmp:
            tmp.write(b"fake docx data")
            tmp.flush()
            tmp.seek(0)
            self.download_document_mock.return_value.__enter__.return_value = (
                tmp,
                "docxsha1",
            )

            result = download_texas_document(texas_document.pk)

        # Unknown extension is not extractable — no extraction dispatched
        self.assertEqual(result, texas_document.pk)
        self.extract_document_mock.assert_not_called()
        # Should log a warning about the unknown extension
        logger_mock.warning.assert_any_call(
            "Document download: Unexpected extension '%s' for %s %s from %s. Proceeding anyway.",
            ".docx",
            "TexasDocument",
            texas_document.pk,
            texas_document.url,
        )
        texas_document.refresh_from_db()
        self.assertTrue(texas_document.filepath_local)
        self.assertEqual(texas_document.sha1, "docxsha1")
        self.assertEqual(
            texas_document.ocr_status, TexasDocument.OCR_UNNECESSARY
        )
        self.assertIsNone(texas_document.processing_error)

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @responses.activate
    def test_download_texas_document_wpd_extracts_text(self, throttle_mock):
        """Does a WPD file get downloaded, stored, and its text extracted?"""
        self.download_task_patch.stop()
        self.extract_document_patch.stop()
        self.download_document_patch.stop()

        input_document = TexasCaseDocumentDictFactory()

        wpd_path = settings.MEDIA_ROOT / "test/search/opinion_wpd.wpd"

        def get_test_wpd(
            request: requests.Request,
        ) -> tuple[int, dict[str, str], bytes]:
            with wpd_path.open("rb") as f:
                return (
                    200,
                    {"Content-Type": "application/octet-stream"},
                    f.read(),
                )

        response = responses.add_callback(
            responses.GET,
            input_document["document_url"],
            callback=get_test_wpd,
        )

        docket_entry = self.docket_coa1_entry
        with self.captureOnCommitCallbacks(execute=True):
            result = merge_texas_document(docket_entry, input_document)
        document = TexasDocument.objects.get(
            pk=next(iter(result.creates["TexasDocument"]))
        )

        self.assertEqual(response.call_count, 1)
        self.assertTrue(document.filepath_local)
        self.assertIn(".wpd", document.filepath_local.name)
        # page_count should not be set for non-PDFs
        self.assertIsNone(document.page_count)
        # WPD extraction should produce text
        self.assertTrue(document.plain_text)
        self.assertIsNone(document.processing_error)

    @mock.patch("cl.lib.celery_utils.get_task_wait", return_value=0)
    @mock.patch("cl.scrapers.tasks.microservice", new_callable=mock.AsyncMock)
    @mock.patch("cl.scrapers.utils.get_extension", return_value=".html")
    def test_html_download_and_extraction_strips_tags(
        self, ext_mock, microservice_mock, throttle_mock
    ):
        """Does an HTML document get downloaded with text extracted and HTML tags stripped, ending with OCR_UNNECESSARY?"""
        from tempfile import NamedTemporaryFile

        from asgiref.sync import async_to_sync

        from cl.scrapers.tasks import extract_formatted_text_document_base

        texas_document = TexasDocumentFactory.create()
        html_content = (
            "<html><body><p>Hello <strong>world</strong></p></body></html>"
        )

        with NamedTemporaryFile(suffix=".tmp") as tmp:
            tmp.write(html_content.encode())
            tmp.flush()
            tmp.seek(0)
            self.download_document_mock.return_value.__enter__.return_value = (
                tmp,
                "htmlsha1hash",
            )

            download_result = download_texas_document(texas_document.pk)

        # HTML is extractable — pk returned and extraction dispatched
        self.assertEqual(download_result, texas_document.pk)
        texas_document.refresh_from_db()
        self.assertTrue(texas_document.filepath_local)
        self.assertIn(".html", texas_document.filepath_local.name)

        # Mock Doctor returning HTML content
        microservice_mock.return_value = httpx.Response(
            200,
            json={
                "content": html_content,
                "extracted_by_ocr": False,
            },
        )

        # Run extraction with strip_html_tags=True (as the management
        # command's extract_texas_documents does for HTML docs)
        async_to_sync(extract_formatted_text_document_base)(
            texas_document.pk,
            check_if_needed=False,
            model_name="search.TexasDocument",
            strip_html_tags=True,
        )

        texas_document.refresh_from_db()
        self.assertEqual(
            texas_document.ocr_status, TexasDocument.OCR_UNNECESSARY
        )
        self.assertIsNone(texas_document.processing_error)
        self.assertNotIn("<", texas_document.plain_text)
        self.assertIn("Hello", texas_document.plain_text)
        self.assertIn("world", texas_document.plain_text)

    def test_merge_texas_docket_originating_court_creates_new(self):
        """Can we create new originating court information?"""
        self.docket_coa1.originating_court_information = None
        self.docket_coa1.save()
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            docket_number=self.docket_number_coa1,
            docket_number_raw=self.docket_number_coa1,
            originating_court=TexasOriginatingDistrictCourtDictFactory(
                district=5,
            ),
        )

        result = merge_texas_docket_originating_court(
            self.docket_coa1, docket_data
        )

        assert result.create is True
        assert result.success is True

        self.docket_coa1.refresh_from_db()
        originating_info = self.docket_coa1.originating_court_information
        assert originating_info is not None
        assert (
            originating_info.docket_number
            == docket_data["originating_court"]["case"]
        )
        assert (
            originating_info.docket_number_raw
            == docket_data["originating_court"]["case"]
        )
        assert (
            originating_info.court_reporter
            == docket_data["originating_court"]["reporter"]
        )
        assert (
            originating_info.assigned_to_str
            == docket_data["originating_court"]["judge"]
        )

    def test_merge_texas_docket_originating_court_updates_existing(self):
        """Can we update existing originating court information?"""
        # Create existing originating court information
        self.docket_coa1.originating_court_information = (
            OriginatingCourtInformation.objects.create(
                docket_number_raw="OLD-123",
                docket_number="OLD-123",
                court_reporter="Old Reporter",
                assigned_to_str="Old Judge",
            )
        )
        self.docket_coa1.save()

        originating_court = TexasOriginatingDistrictCourtDictFactory()
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            docket_number_raw=self.docket_number_coa1,
            originating_court=originating_court,
        )

        result = merge_texas_docket_originating_court(
            self.docket_coa1, docket_data
        )

        assert result.create is False
        assert result.success is True

        self.docket_coa1.refresh_from_db()
        updated_info = self.docket_coa1.originating_court_information
        assert updated_info is not None
        assert updated_info.docket_number == originating_court["case"]
        assert updated_info.docket_number_raw == originating_court["case"]
        assert updated_info.court_reporter == originating_court["reporter"]
        assert updated_info.assigned_to_str == originating_court["judge"]

    def test_merge_texas_case_transfers_appellate_court_from_trial(self):
        """Can we create a CaseTransfer for an appellate court case?"""
        texas_district = CourtFactory.create(id="texdistct6")

        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=None,
        )

        result = merge_texas_case_transfers(self.docket_coa1, docket_data)

        assert result.success is True
        assert result.create is True

        transfers = CaseTransfer.objects.all()
        assert transfers.count() == 1
        transfer = transfers.first()
        assert transfer.destination_court == self.texas_coa1
        assert transfer.destination_docket_number == self.docket_number_coa1
        assert transfer.origin_court == texas_district
        assert transfer.origin_docket_number == originating_court["case"]
        assert transfer.transfer_type == CaseTransfer.APPEAL
        assert transfer.transfer_date == docket_data["date_filed"]

    def test_merge_texas_case_transfers_appellate_with_workload_transfer(
        self,
    ):
        """Can we create CaseTransfer for appellate case with work sharing?"""
        texas_district = CourtFactory.create(id="texdistct6")
        texas_coa2 = CourtFactory.create(id="txctapp2")

        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        transfer_from = TexasAppellateTransferDictFactory(
            court_id=CourtID.SECOND_COURT_OF_APPEALS,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=transfer_from,
        )

        result = merge_texas_case_transfers(self.docket_coa1, docket_data)

        assert result.success is True
        assert result.create is True

        transfers = CaseTransfer.objects.all()
        assert transfers.count() == 2

        appeal_transfer = transfers.get(transfer_type=CaseTransfer.APPEAL)
        assert appeal_transfer.destination_court == self.texas_coa1
        assert (
            appeal_transfer.destination_docket_number
            == self.docket_number_coa1
        )
        assert appeal_transfer.origin_court == texas_district
        assert (
            appeal_transfer.origin_docket_number == originating_court["case"]
        )

        workload_transfer = transfers.get(transfer_type=CaseTransfer.WORKLOAD)
        assert workload_transfer.destination_court == self.texas_coa1
        assert (
            workload_transfer.destination_docket_number
            == self.docket_number_coa1
        )
        assert workload_transfer.origin_court == texas_coa2
        assert (
            workload_transfer.origin_docket_number
            == transfer_from["origin_docket"]
        )

    def test_merge_texas_case_transfers_supreme_court(self):
        """Can we create a CaseTransfer for a Supreme Court case?"""
        docket_sc = DocketFactory.create(court=self.texas_sc)

        appeals_court = TexasAppellateCourtInfoDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            _n_cases=1,
            case_number=[self.docket_number_coa1],
        )
        docket_data = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT,
            docket_number=docket_sc.docket_number,
            appeals_court=appeals_court,
            is_direct_appeal=False,
        )

        result = merge_texas_case_transfers(docket_sc, docket_data)

        assert result.success is True
        assert result.create is True

        transfers = CaseTransfer.objects.all()
        self.assertEqual(transfers.count(), 1)
        transfer = transfers.first()
        self.assertEqual(transfer.destination_court, self.texas_sc)
        self.assertEqual(
            transfer.destination_docket_number, docket_sc.docket_number
        )
        self.assertEqual(transfer.origin_court, self.texas_coa1)
        self.assertEqual(
            transfer.origin_docket_number, self.docket_number_coa1
        )
        self.assertEqual(transfer.transfer_type, CaseTransfer.APPEAL)
        self.assertEqual(transfer.transfer_date, docket_data["date_filed"])

    def test_merge_texas_case_transfers_cca_from_appellate(self):
        """Can we create a CaseTransfer for CCA from appellate court?"""
        docket_cca = DocketFactory.create(court=self.texas_cca)

        appeals_court = TexasAppellateCourtInfoDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            _n_cases=1,
            case_number=[self.docket_number_coa1],
        )
        docket_data = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.COURT_OF_CRIMINAL_APPEALS,
            docket_number=docket_cca.docket_number,
            appeals_court=appeals_court,
            is_direct_appeal=False,
        )

        result = merge_texas_case_transfers(docket_cca, docket_data)

        assert result.success is True
        assert result.create is True

        transfers = CaseTransfer.objects.all()
        self.assertEqual(transfers.count(), 1)
        transfer = transfers.first()
        self.assertEqual(transfer.destination_court, self.texas_cca)
        self.assertEqual(
            transfer.destination_docket_number, docket_cca.docket_number
        )
        self.assertEqual(transfer.origin_court, self.texas_coa1)
        self.assertEqual(
            transfer.origin_docket_number, self.docket_number_coa1
        )
        self.assertEqual(transfer.transfer_type, CaseTransfer.APPEAL)

    def test_merge_texas_case_transfers_cca_death_penalty_direct_appeal(
        self,
    ):
        """Can we handle death penalty direct appeals to CCA?"""
        texas_district = CourtFactory.create(id="texdistct6")
        docket_cca = DocketFactory.create(court=self.texas_cca)

        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5
        )
        docket_data = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.COURT_OF_CRIMINAL_APPEALS,
            docket_number=docket_cca.docket_number,
            originating_court=originating_court,
            is_direct_appeal=True,
        )

        result = merge_texas_case_transfers(docket_cca, docket_data)

        assert result.success is True
        assert result.create is True

        transfers = CaseTransfer.objects.all()
        assert transfers.count() == 1
        transfer = transfers.first()
        assert transfer.destination_court == self.texas_cca
        assert transfer.destination_docket_number == docket_cca.docket_number
        assert transfer.origin_court == texas_district
        assert transfer.origin_docket_number == originating_court["case"]
        assert transfer.transfer_type == CaseTransfer.APPEAL

    def test_merge_texas_case_transfers_no_trial_court_info(self):
        """Do we handle appellate cases without trial court info?"""
        originating_court = TexasOriginatingCourtDictFactory(
            court_type=CourtType.UNKNOWN,
            case="",
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=None,
        )

        result = merge_texas_case_transfers(self.docket_coa1, docket_data)

        assert result.success is True

        transfers = CaseTransfer.objects.all()
        assert transfers.count() == 0

    def test_merge_texas_case_transfers_duplicate_handling(self):
        """Do we properly handle duplicate CaseTransfer objects?"""
        texas_district = CourtFactory.create(id="texdistct6")

        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=None,
        )

        CaseTransferFactory.create(
            origin_court=texas_district,
            origin_docket=None,
            origin_docket_number=originating_court["case"],
            destination_court=self.texas_coa1,
            destination_docket_number=self.docket_number_coa1,
            destination_docket=self.docket_coa1,
            transfer_date=docket_data["date_filed"],
            transfer_type=CaseTransfer.APPEAL,
        )

        result = merge_texas_case_transfers(self.docket_coa1, docket_data)

        assert result.success is True
        assert result.create is False

        transfers = CaseTransfer.objects.all()
        assert transfers.count() == 1

    def test_merge_texas_case_transfers_multiple(self):
        """Can we correctly handle multiple appellate transfers on one docket?"""
        aci = TexasAppellateCourtInfoDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS, _n_cases=3
        )
        docket_data = TexasFinalCourtDocketDictFactory(
            appeals_court=aci,
            is_direct_appeal=False,
        )

        merge_texas_case_transfers(self.docket_coa1, docket_data)
        transfers = CaseTransfer.objects.all()
        self.assertEqual(transfers.count(), 3)
        source_dns = set(aci["case_number"])
        db_dns = set(transfer.origin_docket_number for transfer in transfers)
        self.assertEqual(source_dns, db_dns)

    def test_merge_texas_case_transfers_appellate_with_unknown_workload_transfer_court(
        self,
    ):
        """Do we gracefully skip workload transfers when the origin court is unknown?"""
        texas_district = CourtFactory.create(id="texdistct6")

        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        transfer_from = TexasAppellateTransferDictFactory(
            court_id=CourtID.UNKNOWN,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=transfer_from,
        )

        result = merge_texas_case_transfers(self.docket_coa1, docket_data)

        assert result.success is True

        # Only the appeal transfer should be created; the workload transfer
        # should be skipped because the origin court is unknown.
        transfers = CaseTransfer.objects.all()
        assert transfers.count() == 1
        transfer = transfers.first()
        assert transfer.transfer_type == CaseTransfer.APPEAL
        assert transfer.origin_court == texas_district

    def test_merge_texas_docket_appellate_sets_appeal_from(self):
        """Does merge_texas_docket set appeal_from for appellate courts?"""
        texas_district = CourtFactory.create(id="texdistct6")
        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=None,
        )

        result = merge_texas_docket(docket_data)

        assert result.success is True
        assert self.docket_coa1.pk in result.updates["Docket"]

        self.docket_coa1.refresh_from_db()
        assert self.docket_coa1.date_filed == docket_data["date_filed"]
        assert self.docket_coa1.cause == docket_data["case_type"]
        assert self.docket_coa1.appeal_from_id == "texdistct6"
        assert self.docket_coa1.appeal_from_str == texas_district.full_name

    def test_merge_texas_docket_existing_docket_marked_as_update(self):
        """Does merge_texas_docket record an existing docket as an update?"""
        CourtFactory.create(id="texdistct6")
        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            docket_number=self.docket_number_coa1,
            originating_court=originating_court,
            transfer_from=None,
        )

        # Precondition: the docket we're about to merge already exists.
        assert Docket.objects.filter(pk=self.docket_coa1.pk).exists()

        result = merge_texas_docket(docket_data)

        assert result.success is True
        assert self.docket_coa1.pk not in result.creates.get("Docket", set())
        assert self.docket_coa1.pk in result.updates.get("Docket", set())

    def test_merge_texas_docket_final_court_sets_appeal_from(self):
        """Does merge_texas_docket set appeal_from for final courts?"""
        sc_dn = "25-1066"
        docket_sc = DocketFactory.create(
            court=self.texas_sc,
            docket_number=sc_dn,
            docket_number_core=make_texas_docket_number_core(sc_dn),
        )
        appeals_court = TexasAppellateCourtInfoDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
        )
        docket_data = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT,
            docket_number=docket_sc.docket_number,
            appeals_court=appeals_court,
            originating_court=TexasOriginatingDistrictCourtDictFactory(
                district=100
            ),
            is_direct_appeal=False,
        )

        result = merge_texas_docket(docket_data)

        assert result.success is True
        assert docket_sc.pk in result.updates["Docket"]

        docket_sc.refresh_from_db()
        assert docket_sc.date_filed == docket_data["date_filed"]
        assert docket_sc.cause == docket_data["case_type"]
        assert docket_sc.appeal_from_id == "txctapp1"
        assert docket_sc.appeal_from_str == self.texas_coa1.full_name

    @patch("cl.corpus_importer.tasks.send_alert_and_webhook")
    def test_new_entries_queue_a_docket_alert(
        self, mock_send: mock.MagicMock
    ) -> None:
        """Does a merge that creates entries queue one docket alert for the docket, from when the entries started merging?"""
        self.enqueue_alert_mock.return_value = True
        before = now()
        docket_dict = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT.value
        )

        result = merge_texas_docket(docket_dict)

        self.assertTrue(result.creates.get("TexasDocketEntry"))
        docket_pk = next(iter(result.creates["Docket"]))
        self.enqueue_alert_mock.assert_called_once_with(docket_pk)
        mock_send.delay.assert_called_once()
        sent_pk, since = mock_send.delay.call_args.args
        self.assertEqual(sent_pk, docket_pk)
        self.assertGreaterEqual(since, before)

    def test_subscriber_gets_an_email_for_new_entries(self) -> None:
        """End to end: does a subscriber of a Texas docket get an alert email listing the entries a TAMES merge just created?"""
        self.enqueue_alert_mock.return_value = True
        docket_dict = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT.value,
            case_events=[
                TexasCaseEventDictFactory(
                    type="Notice filed", date=date(2025, 1, 2)
                )
            ],
            appellate_briefs=[],
        )
        merge_texas_docket(docket_dict)
        docket = Docket.objects.get(
            court_id="tex", docket_number=docket_dict["docket_number"]
        )
        DocketAlert.objects.create(
            docket=docket, user=UserProfileWithParentsFactory().user
        )
        mail.outbox.clear()
        # TAMES lists events in date order, so the new one comes last.
        docket_dict["case_events"].append(
            TexasCaseEventDictFactory(
                type="Brief on the merits filed", date=date(2025, 2, 3)
            )
        )

        merge_texas_docket(docket_dict)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Brief on the merits filed", mail.outbox[0].body)
        self.assertNotIn("Notice filed", mail.outbox[0].body)

    @patch("cl.corpus_importer.tasks.send_alert_and_webhook")
    def test_merge_without_new_entries_sends_no_alert(
        self, mock_send: mock.MagicMock
    ) -> None:
        """Does merging the same docket again, which only finds existing entries, leave the alert alone?"""
        docket_dict = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT.value
        )
        merge_texas_docket(docket_dict)
        self.enqueue_alert_mock.reset_mock()

        result = merge_texas_docket(docket_dict)

        self.assertFalse(result.creates.get("TexasDocketEntry"))
        self.enqueue_alert_mock.assert_not_called()
        mock_send.delay.assert_not_called()

    @patch("cl.corpus_importer.tasks.send_alert_and_webhook")
    def test_alert_already_queued_is_not_sent_twice(
        self, mock_send: mock.MagicMock
    ) -> None:
        """When the docket's alert semaphore is already taken, is the alert left to the task that took it?"""
        self.enqueue_alert_mock.return_value = False
        merge_texas_docket(
            TexasFinalCourtDocketDictFactory(
                court_id=CourtID.SUPREME_COURT.value
            )
        )
        self.enqueue_alert_mock.assert_called_once()
        mock_send.delay.assert_not_called()

    def test_merge_texas_docket_appeal_from_missing_court(self):
        docket_dict = TexasFinalCourtDocketDictFactory.create(
            is_direct_appeal=False,
            appeals_court=TexasAppellateCourtInfoDictFactory(
                court_id="texas_coa17", district="Not Real Court of Appeals"
            ),
        )

        result = merge_texas_docket(docket_dict)

        assert result.success is True

        docket_pk = next(iter(result.creates["Docket"]))
        docket = Docket.objects.get(pk=docket_pk)

        assert (
            docket.appeal_from_str == docket_dict["appeals_court"]["district"]
        )
        assert docket.appeal_from is None

    @patch(
        "cl.corpus_importer.tasks.merge_texas_case_transfers",
        return_value=MergeResult.created("CaseTransfer", 1),
    )
    @patch(
        "cl.corpus_importer.tasks.merge_texas_docket_entry",
        return_value=MergeResult.created("TexasDocketEntry", 1),
    )
    @patch(
        "cl.corpus_importer.tasks.merge_texas_parties",
        return_value=MergeResult.created("Party", 1),
    )
    @patch(
        "cl.corpus_importer.tasks.merge_texas_docket_originating_court",
        return_value=MergeResult.created("OriginatingCourtInformation", 1),
    )
    def test_merge_texas_docket_populates_all_fields(
        self, mock_oci, mock_parties, mock_entry, mock_transfers
    ):
        """Does merge_texas_docket populate all Docket fields from input data?"""
        texas_district = CourtFactory.create(id="texdistct6")
        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        docket_data = TexasCourtOfAppealsDocketDictFactory(
            court_id=CourtID.FIRST_COURT_OF_APPEALS,
            originating_court=originating_court,
            transfer_from=None,
        )

        result = merge_texas_docket(docket_data)

        assert result.success is True
        assert result.creates.get("Docket")
        docket_pk = next(iter(result.creates["Docket"]))

        docket = Docket.objects.get(pk=docket_pk)
        assert docket.source & Docket.SCRAPER
        assert docket.court_id == "txctapp1"
        assert docket.docket_number == docket_data["docket_number"]
        assert docket.docket_number_core == make_texas_docket_number_core(
            docket_data["docket_number"]
        )
        assert docket.docket_number_raw == docket_data["docket_number"]
        assert docket.case_name == docket_data["case_name"]
        assert docket.case_name_full == docket_data["case_name_full"]
        assert docket.date_filed == docket_data["date_filed"]
        assert docket.cause == docket_data["case_type"]
        assert docket.appeal_from_id == "texdistct6"
        assert docket.appeal_from_str == texas_district.full_name

    def test_merge_trial_court_data(self):
        """Can we create and then update TrialCourtData?"""
        # Test written with the help of Claude Code
        texas_district = CourtFactory.create(id="texdistct6")
        originating_court = TexasOriginatingDistrictCourtDictFactory(
            district=5,
        )
        docket_data = TexasFinalCourtDocketDictFactory(
            court_id=CourtID.SUPREME_COURT,
            originating_court=originating_court,
        )

        docket_sc = DocketFactory.create(court=self.texas_sc)
        result = merge_texas_trial_court_data(docket_sc, docket_data)

        assert result.create is True
        assert result.success is True
        assert result.creates.get("TrialCourtData")
        tcd_pk = next(iter(result.creates["TrialCourtData"]))

        tcd = TrialCourtData.objects.get(pk=tcd_pk)
        assert tcd.docket_id == docket_sc.pk
        assert tcd.docket_number_raw_trial == originating_court["case"]
        assert tcd.docket_number_trial == originating_court["case"]
        assert tcd.judge_str == originating_court["judge"]
        assert tcd.reporter == originating_court["reporter"]
        assert tcd.punishment == originating_court["punishment"]
        assert tcd.county == originating_court["county"]
        assert tcd.court == texas_district
        assert tcd.court_name == texas_district.full_name

        # Merging the same data again should be unnecessary
        result2 = merge_texas_trial_court_data(docket_sc, docket_data)
        tcd.refresh_from_db()
        assert result2.create is False
        assert result2.update is False
        assert result2.success is True
        assert tcd.docket_number_raw_trial == originating_court["case"]
        assert tcd.docket_number_trial == originating_court["case"]
        assert tcd.judge_str == originating_court["judge"]
        assert tcd.reporter == originating_court["reporter"]
        assert tcd.punishment == originating_court["punishment"]
        assert tcd.county == originating_court["county"]
        assert TrialCourtData.objects.filter(docket=docket_sc).count() == 1

        # Merging changed data should update
        new_dn = originating_court["case"] + "Different"
        originating_court["case"] = new_dn

        result3 = merge_texas_trial_court_data(docket_sc, docket_data)
        tcd.refresh_from_db()
        assert result3.create is False
        assert result3.update is True
        assert result3.success is True
        assert tcd.docket_number_raw_trial == originating_court["case"]
        assert tcd.docket_number_trial == new_dn
        assert tcd.judge_str == originating_court["judge"]
        assert tcd.reporter == originating_court["reporter"]
        assert tcd.punishment == originating_court["punishment"]
        assert tcd.county == originating_court["county"]
        assert tcd.pk in result3.updates["TrialCourtData"]
        assert TrialCourtData.objects.filter(docket=docket_sc).count() == 1


class TexasPlaceholderDocumentTest(TestCase):
    """Texas entries without attachments get one empty placeholder document, which becomes their first attachment once they have some."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the Texas docket the tests merge their entry into."""
        cls.docket = DocketFactory(
            court=CourtFactory(id="txctapp1"), source=Docket.SCRAPER
        )

    def setUp(self) -> None:
        """Keep the merges from downloading the attachments."""
        download_patch = patch(
            "cl.corpus_importer.tasks.download_texas_document.si"
        )
        self.download_mock = download_patch.start()
        self.addCleanup(download_patch.stop)

    def _merge(self, attachments: list[dict[str, Any]]) -> MergeResult:
        """Merge the same entry with the given attachments and return the merge result."""
        case_event = TexasCaseEventDictFactory(
            date=date(2025, 1, 2), type="Notice", attachments=attachments
        )
        with self.captureOnCommitCallbacks(execute=True):
            return merge_texas_docket_entry(
                self.docket, "2025-01-02.000", case_event
            )

    def _documents(self) -> QuerySet[TexasDocument]:
        """Return the documents of the docket's entries."""
        return TexasDocument.objects.filter(docket_entry__docket=self.docket)

    def test_entry_without_attachments_gets_one_placeholder(self) -> None:
        """Merging an entry without attachments, even twice, leaves it with a single placeholder, which the merge doesn't report as new."""
        for _ in range(2):
            result = self._merge(attachments=[])
            self.assertNotIn("TexasDocument", result.creates)

        placeholder = self._documents().get()
        self.assertTrue(placeholder.is_placeholder)
        self.assertIsNone(placeholder.media_id)
        self.assertIsNone(placeholder.media_version_id)
        self.download_mock.assert_not_called()

    def test_placeholder_becomes_the_first_attachment(self) -> None:
        """Once the entry has attachments, its placeholder becomes the first one instead of staying empty next to them, and gets its file downloaded."""
        self._merge(attachments=[])
        placeholder = self._documents().get()
        attachments = [
            TexasCaseDocumentDictFactory(),
            TexasCaseDocumentDictFactory(),
        ]

        result = self._merge(attachments=attachments)

        filled = TexasDocument.objects.get(pk=placeholder.pk)
        self.assertEqual(str(filled.media_id), attachments[0]["media_id"])
        self.assertEqual(
            str(filled.media_version_id), attachments[0]["media_version_id"]
        )
        self.assertEqual(filled.url, attachments[0]["document_url"])
        self.assertEqual(self._documents().count(), 2)
        self.assertFalse(any(d.is_placeholder for d in self._documents()))
        self.assertIn(placeholder.pk, result.updates["TexasDocument"])
        self.assertEqual(self.download_mock.call_count, 2)
        self.download_mock.assert_any_call(placeholder.pk)

    def test_entry_with_documents_gets_no_placeholder(self) -> None:
        """An entry that already has documents doesn't get a placeholder when merged again without attachments."""
        self._merge(attachments=[TexasCaseDocumentDictFactory()])

        self._merge(attachments=[])

        self.assertFalse(self._documents().get().is_placeholder)

    def test_stale_placeholder_is_deleted(self) -> None:
        """A placeholder left next to real documents, e.g. by a worker running older code during a deploy, is deleted on the next merge instead of taking the media_id of a document that already has it."""
        self._merge(attachments=[])
        placeholder = self._documents().get()
        document = TexasDocumentFactory(docket_entry=placeholder.docket_entry)

        self._merge(
            attachments=[
                TexasCaseDocumentDictFactory(media_id=str(document.media_id))
            ]
        )

        self.assertEqual(list(self._documents()), [document])

    @patch("cl.corpus_importer.tasks.logger")
    def test_multiple_placeholders_are_left_untouched(
        self, mock_logger: MagicMock
    ) -> None:
        """If an entry somehow has more than one placeholder, the merge logs an error and leaves them as they are, merging the attachment as a new document."""
        self._merge(attachments=[])
        entry = self._documents().get().docket_entry
        TexasDocument.objects.create(docket_entry=entry)
        attachment = TexasCaseDocumentDictFactory()

        self._merge(attachments=[attachment])

        mock_logger.error.assert_called_once()
        documents = TexasDocument.objects.filter(docket_entry=entry)
        self.assertEqual(sum(d.is_placeholder for d in documents), 2)
        self.assertTrue(
            documents.filter(media_id=attachment["media_id"]).exists()
        )

    def test_placeholder_can_be_saved_in_forms(self) -> None:
        """Do model forms, like the admin's, accept a placeholder's blank url, media_id and media_version_id?

        Staff can then save the placeholder and the entry it's an inline of.
        """
        self._merge(attachments=[])
        fields = ["url", "media_id", "media_version_id"]
        form_class = modelform_factory(TexasDocument, fields=fields)

        form = form_class(
            data=dict.fromkeys(fields, ""),
            instance=self._documents().get(),
        )

        self.assertTrue(form.is_valid(), form.errors)

    @patch(
        "cl.corpus_importer.management.commands.state_document_download.CeleryThrottle"
    )
    @patch(
        "cl.corpus_importer.management.commands.state_document_download.download_state_document"
    )
    def test_download_command_skips_placeholders(
        self, mock_download: MagicMock, _mock_throttle: MagicMock
    ) -> None:
        """state_document_download schedules the documents without a file, but not placeholders, which have no URL to download from."""
        self._merge(attachments=[])
        document = TexasDocumentFactory(
            docket_entry__docket=self.docket, filepath_local=""
        )

        download_state_documents(
            TexasDocument,
            throttle_min_items=1,
            download_queue="celery",
            extraction_queue="celery",
            delay=0,
            download_order="asc",
            skip_extraction=False,
            auto_resume=False,
        )

        mock_download.si.assert_called_once_with(
            TexasDocument._meta.label, document.pk, False, "celery"
        )


@patch(
    "cl.corpus_importer.tasks.get_or_cache_pacer_cookies",
    return_value=SessionData(None, "http://proxy_1:9090"),
)
@override_settings(
    IQUERY_CASE_PROBE_DAEMON_ENABLED=True,
    IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True,
    EGRESS_PROXY_HOSTS=["http://proxy_1:9090", "http://proxy_2:9090"],
)
class ScrapeIqueryPagesTest(TestCase):
    """Tests related to probe_iquery_pages_daemon command."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.court_canb = CourtFactory(id="canb", jurisdiction="FB")
        cls.court_cand = CourtFactory(id="cand", jurisdiction="FB")
        cls.court_txed = CourtFactory(id="txed", jurisdiction="FB")
        cls.court_nysd = CourtFactory(id="nysd", jurisdiction="FB")
        cls.court_gamb = CourtFactory(id="gamb", jurisdiction="FB")
        cls.court_hib = CourtFactory(id="hib", jurisdiction="FB")
        cls.court_gand = CourtFactory(id="gand", jurisdiction="FB")
        cls.court_ca1 = CourtFactory(id="ca1", jurisdiction="F")
        cls.court_cacd = CourtFactory(id="cacd", jurisdiction="FB")
        cls.court_vib = CourtFactory(id="vib", jurisdiction="FB")
        cls.court_mowd = CourtFactory(id="mowd", jurisdiction="FB")

    def setUp(self) -> None:
        super().setUp()
        self.r = get_redis_interface("CACHE")
        keys_to_clean = [
            "iquery:highest_known_pacer_case_id",
            "iquery:court_wait:*",
            "iquery.probing.enqueued:*",
            "iquery:test_highest_known_pacer_case_id",
            "iquery:pacer_case_id_current",
            "iquery:court_blocked_attempts:*",
            "iquery:court_empty_probe_attempts:*",
            "iquery:latest_known_pacer_case_id",
        ]
        for key_to_clean in keys_to_clean:
            key = self.r.keys(key_to_clean)
            if key:
                self.r.delete(*key)

    def test_compute_next_binary_probe(self, mock_cookies):
        """Confirm the method compute_next_binary_probe generates the expected probe pattern based on the initial variables."""
        highest_known_pacer_case_id = 0
        probe_pattern = []
        for i in range(18):
            next_probe, _ = compute_next_binary_probe(
                highest_known_pacer_case_id,
                i + 1,
                jitter=0,
            )
            probe_pattern.append(next_probe)

        expected_pattern = [
            1,
            2,
            4,
            8,
            16,
            32,
            64,
            96,
            128,
            160,
            192,
            224,
            256,
            288,
            320,
            352,
            384,
            416,
        ]
        self.assertEqual(
            expected_pattern,
            probe_pattern,
            msg="The probe pattern didn't match",
        )

        # Apply jitter.
        probe_pattern_jitter = []
        jitter = 5
        for i in range(9):
            next_probe, _ = compute_next_binary_probe(
                highest_known_pacer_case_id, i + 1, jitter=jitter
            )
            probe_pattern_jitter.append(next_probe)

        # Each element of probe_pattern_jitter can't deviate more than 13
        # round(256 * 0.05)
        unique_probe_pattern_jitter = set(probe_pattern_jitter)
        # Ensure no duplicated values are generated.
        self.assertEqual(
            len(unique_probe_pattern_jitter), len(probe_pattern_jitter)
        )

        for i, (expected, actual) in enumerate(
            zip(expected_pattern, probe_pattern_jitter)
        ):
            # jitter is not applied in the first iteration to speed up
            # the detection of new cases once courts catch up.
            jitter_applied = 0 if i == 0 else jitter
            self.assertEqual(actual - jitter_applied, expected)

    def test_jitter_is_capped(self, mock_cookies):
        """Confirm that jitter can't be greater than IQUERY_MAX_PROBE."""
        jitter = compute_binary_probe_jitter(testing=False)
        self.assertTrue(jitter < settings.IQUERY_MAX_PROBE)

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_iquery_pages_probe_task(self, mock_cookies):
        """Test probe_or_scrape_iquery_pages task."""
        dockets = Docket.objects.filter(court_id=self.court_cand.pk)
        self.assertEqual(dockets.count(), 0)
        r = get_redis_interface("CACHE")
        # Simulate a highest_known_pacer_case_id  = 8
        r.hset("iquery:highest_known_pacer_case_id", self.court_cand.pk, 8)
        r.hset(
            "iquery:test_highest_known_pacer_case_id", self.court_cand.pk, 8
        )
        # Execute the task
        probe_or_scrape_iquery_pages.delay(
            self.court_cand.pk, "0", testing=True
        )

        # New highest_known_pacer_case_id according to the cand test pattern in
        # test_patterns
        # {
        #         9: False, #1
        #         10: False, #2
        #         12: True, #4
        #         13: True, #5
        #         16: True, #8
        #         18: True, #10
        #         24: True, #16
        #         40: False, #32
        #         72: False, #64
        #         136: False, #128
        #         137: True, #129
        #         264: True, #256
        #     }
        # Note that the probing is aborted on 136 after reaching to False hits
        highest_known_pacer_case_id = r.hget(
            "iquery:test_highest_known_pacer_case_id", self.court_cand.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 24)
        # Probing will add 3 more dockets
        self.assertEqual(
            dockets.count(), 3, msg="Docket number doesn't match."
        )

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_iquery_pages_probe_nysd(self, mock_cookies):
        """Test probe_or_scrape_iquery_pages."""
        dockets = Docket.objects.filter(court_id=self.court_nysd.pk)
        self.assertEqual(dockets.count(), 0)
        r = get_redis_interface("CACHE")
        # Simulate a highest_known_pacer_case_id  = 8
        r.hset("iquery:highest_known_pacer_case_id", self.court_nysd.pk, 8)
        r.hset(
            "iquery:test_highest_known_pacer_case_id", self.court_nysd.pk, 8
        )
        # Execute the task
        probe_or_scrape_iquery_pages.delay(
            self.court_nysd.pk, None, testing=True
        )

        # New highest_known_pacer_case_id according to the nysd test pattern in
        # cl.tests.fakes.test_patterns
        # {
        #         9: False,
        #         10: False,
        #         12: False,
        #         16: True,
        #         24: True,
        #         40: True,
        #         72: True,
        #         104: True,
        #         136: True,
        #         168: True,
        #         200: True,
        #         232: True,
        #         264: True,
        #         296: True,
        #         328: True,
        #         360: True,
        #         392: True,
        #         424: True, #18
        #         456: True,
        #     }
        # Note that the probe is terminated on 424 after reaching the 18 probe
        # iterations.
        highest_known_pacer_case_id = r.hget(
            "iquery:test_highest_known_pacer_case_id", self.court_nysd.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 424)
        # Probing will add 15 more dockets
        dockets = Docket.objects.filter(
            court_id=self.court_nysd.pk,
        )
        self.assertEqual(
            dockets.count(), 15, msg="Docket number doesn't match."
        )
        dockets_added = Docket.objects.filter(
            court_id=self.court_nysd.pk,
            pacer_case_id__in=[
                "16",
                "24",
                "40",
                "72",
                "104",
                "136",
                "168",
                "200",
                "232",
                "264",
                "296",
                "328",
                "360",
                "392",
                "424",
            ],
        )
        self.assertEqual(
            dockets_added.count(), 15, msg="Docket number doesn't match."
        )

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_iquery_pages_probe_court_down(self, mock_cookies):
        """Test a court is down or has blocked us.

        Abort the scrape and set a long wait equals to
        IQUERY_COURT_BLOCKED_WAIT.
        """
        r = get_redis_interface("CACHE")
        # Simulate a highest_known_pacer_case_id  = 8
        r.hset("iquery:highest_known_pacer_case_id", self.court_gamb.pk, 8)
        r.hset(
            "iquery:test_highest_known_pacer_case_id", self.court_gamb.pk, 8
        )
        # Execute the task
        probe_or_scrape_iquery_pages.delay(
            self.court_gamb.pk, None, testing=True
        )

        # highest_known_pacer_case_id is not updated due to the block.
        highest_known_pacer_case_id = r.hget(
            "iquery:test_highest_known_pacer_case_id", self.court_gamb.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 8)
        # court_wait is set to IQUERY_COURT_BLOCKED_WAIT
        court_wait = r.get(f"iquery:court_wait:{self.court_gamb.pk}")
        self.assertEqual(int(court_wait), settings.IQUERY_COURT_BLOCKED_WAIT)

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch("cl.corpus_importer.tasks.logger")
    def test_iquery_pages_probe_court_timeout(self, mock_logger, mock_cookies):
        """Test a CaseQuery request times out.

        Abort the task after an iquery page retrieval fails after individual
        retries.
        """
        r = get_redis_interface("CACHE")
        # Simulate a highest_known_pacer_case_id  = 8
        r.hset("iquery:highest_known_pacer_case_id", self.court_hib.pk, 8)
        r.hset("iquery:test_highest_known_pacer_case_id", self.court_hib.pk, 8)
        # Execute the task
        with patch("cl.lib.decorators.time.sleep") as mock_sleep:
            probe_or_scrape_iquery_pages.delay(
                self.court_hib.pk, None, testing=True
            )

        # 2 sleeps before aborting the task. The probe is retried 2 times
        # independently via the @retry decorator.
        self.assertEqual(mock_sleep.call_count, 2)
        # highest_known_pacer_case_id is not updated due to the Timeout.
        highest_known_pacer_case_id = r.hget(
            "iquery:test_highest_known_pacer_case_id", self.court_hib.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 8)

        mock_logger.warning.assert_called_with(
            "The court %s website is probably down. Aborting the probe task.",
            self.court_hib.pk,
        )

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_probe_iquery_pages_daemon(self, mock_cookies):
        """Test probe_iquery_pages_daemon by providing an initial and final pacer_case_ids to scrape."""
        dockets = Docket.objects.all()
        self.assertEqual(dockets.count(), 0)
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_canb.pk, 0)
        r.hset("iquery:highest_known_pacer_case_id", self.court_cand.pk, 135)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gamb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_hib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_cacd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_vib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_mowd.pk}", 1000, ex=3600)

        with patch("cl.lib.decorators.time.sleep"):
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )
        # 3 additional dockets should exist after complete the probe.
        # 2 for canb and 1 for cand
        self.assertEqual(
            dockets.count(), 3, msg="Docket number doesn't match."
        )

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch("cl.corpus_importer.tasks.logger")
    def test_probe_iquery_pages_daemon_court_down_and_timeout(
        self, mock_logger, mock_cookies
    ):
        """Test probe_iquery_pages_daemon when a court has blocked us or is the requests are timing out."""
        dockets = Docket.objects.all()
        self.assertEqual(dockets.count(), 0)
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_gamb.pk, 8)
        r.hset("iquery:highest_known_pacer_case_id", self.court_hib.pk, 8)

        court_wait_gamb = r.get(f"iquery:court_wait:{self.court_gamb.pk}")
        self.assertEqual(court_wait_gamb, None)
        court_wait_hib = r.get(f"iquery:court_wait:{self.court_hib.pk}")
        self.assertEqual(court_wait_hib, None)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_cand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_canb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_cacd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_vib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_mowd.pk}", 1000, ex=3600)

        with patch("cl.lib.decorators.time.sleep") as mock_sleep:
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )

        # Assertions for court_gamb blocked.
        # highest_known_pacer_case_id is not updated due to court_gamb block.
        highest_known_pacer_case_id = r.hget(
            "iquery:highest_known_pacer_case_id", self.court_gamb.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 8)
        # court_wait is set to IQUERY_COURT_BLOCKED_WAIT
        court_wait = r.get(f"iquery:court_wait:{self.court_gamb.pk}")
        self.assertEqual(int(court_wait), settings.IQUERY_COURT_BLOCKED_WAIT)

        # Assertions for court_hib timeouts.
        # 2 sleeps before aborting the task. The probe is retried 2 times
        # independently via the @retry decorator.
        self.assertEqual(mock_sleep.call_count, 2)
        # highest_known_pacer_case_id is not updated due to the block.
        highest_known_pacer_case_id = r.hget(
            "iquery:highest_known_pacer_case_id", self.court_hib.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 8)
        # court_wait is set to 2 (IQUERY_COURT_BLOCKED_WAIT)
        expected_call = call(
            "The court %s website is probably down. Aborting the probe task.",
            self.court_hib.pk,
        )
        assert expected_call in mock_logger.warning.mock_calls, (
            "Expected Timeout warning call was not triggered."
        )

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_update_latest_case_id_and_schedule_iquery_sweep_integration(
        self, mock_cookies
    ):
        """Test if the latest pacer_case_id is kept up to date upon docket creation and if the iquery retrieval is performed properly."""
        # Connect handle_update_latest_case_id_and_schedule_iquery_sweep signal
        # with a unique dispatch_uid for this test
        test_dispatch_uid = (
            "test_handle_update_latest_case_id_and_schedule_iquery_sweep"
        )
        post_save.connect(
            handle_update_latest_case_id_and_schedule_iquery_sweep,
            sender=Docket,
            dispatch_uid=test_dispatch_uid,
        )
        try:
            pacer_files = PacerHtmlFiles.objects.all()
            dockets = Docket.objects.filter(court_id=self.court_gand)
            self.assertEqual(dockets.count(), 0)

            r = get_redis_interface("CACHE")
            # Simulate a highest_known_pacer_case_id = 5
            r.hset("iquery:highest_known_pacer_case_id", self.court_gand.pk, 5)
            ### Create a Docket with a pacer_case_id bigger than highest_known_pacer_case_id
            # IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED is False. So no signal should
            # be processed.
            with (
                override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False),
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
            ):
                DocketFactory(
                    court=self.court_gand,
                    appeal_from=None,
                    source=Docket.RECAP,
                    case_name="New Incoming Docket",
                    docket_number="2:20-cv-00601",
                    pacer_case_id="20",
                )

            # update_latest_case_id_and_schedule_iquery_sweep shouldn't be called.
            self.assertEqual(mock_iquery_sweep.call_count, 0)
            # No additional Dockets should have been created.
            self.assertEqual(
                dockets.count(), 1, msg="Wrong number of dockets returned."
            )
            highest_known_pacer_case_id = r.hget(
                "iquery:highest_known_pacer_case_id", self.court_gand.pk
            )
            # highest_known_pacer_case_id shouldn't be changed.
            self.assertEqual(
                int(highest_known_pacer_case_id),
                5,
                msg="Wrong pacer_case_id returned.",
            )

            ### Create a Docket with a pacer_case_id smaller than highest_known_pacer_case_id
            with (
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
            ):
                DocketFactory(
                    court=self.court_gand,
                    appeal_from=None,
                    source=Docket.RECAP,
                    docket_number="2:20-cv-00600",
                    pacer_case_id="4",
                )

            # update_latest_case_id_and_schedule_iquery_sweep should be called 1 time
            self.assertEqual(
                mock_iquery_sweep.call_count,
                1,
                msg="The number of signals triggered didn't match.",
            )

            # highest_known_pacer_case_id shouldn't have changed.
            highest_known_pacer_case_id = r.hget(
                "iquery:highest_known_pacer_case_id", self.court_gand.pk
            )
            self.assertEqual(
                int(highest_known_pacer_case_id),
                5,
                msg="Wrong pacer_case_id returned.",
            )
            # No extra dockets were created by the sweep.
            self.assertEqual(dockets.count(), 2)

            ### Create a Docket with a pacer_case_id bigger than highest_known_pacer_case_id
            r.hset("iquery:pacer_case_id_current", self.court_gand.pk, 5)
            with (
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
            ):
                DocketFactory(
                    court=self.court_gand,
                    appeal_from=None,
                    source=Docket.RECAP,
                    case_name="New Incoming Docket",
                    docket_number="2:20-cv-00601",
                    pacer_case_id="8",
                )

            # update_latest_case_id_and_schedule_iquery_sweep should be called once.
            # The 2 dockets retrieved by the iquery sweep shouldn't call
            # update_latest_case_id_and_schedule_iquery_sweep.
            self.assertEqual(mock_iquery_sweep.call_count, 1)

            # Two dockets should have been created.
            self.assertEqual(
                dockets.count(), 5, msg="Wrong number of dockets returned."
            )
            # Two PACER HTML files should be stored by now via iquery sweep.
            self.assertEqual(2, pacer_files.count())

            highest_known_pacer_case_id = r.hget(
                "iquery:highest_known_pacer_case_id", self.court_gand.pk
            )
            self.assertEqual(int(highest_known_pacer_case_id), 8)

            ### Create an appellate RECAP docket, it should be ignored
            with (
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
            ):
                DocketFactory(
                    court=self.court_ca1,
                    source=Docket.RECAP,
                    docket_number="2:20-cv-00603",
                    pacer_case_id=9,
                )

            dockets = Docket.objects.filter(court_id=self.court_ca1)
            # One docket created by the factory.
            self.assertEqual(dockets.count(), 1)
            highest_known_pacer_case_id = r.hget(
                "iquery:highest_known_pacer_case_id", self.court_ca1.pk
            )
            # highest_known_pacer_case_id shouldn't exist for this court.
            self.assertEqual(highest_known_pacer_case_id, None)

            ### Integration test probing task + sweep task
            # IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED True
            dockets = Docket.objects.filter(court_id=self.court_cand.pk)
            self.assertEqual(dockets.count(), 0)
            r = get_redis_interface("CACHE")
            # Simulate a highest_known_pacer_case_id  = 8
            r.hset("iquery:highest_known_pacer_case_id", self.court_cand.pk, 8)
            r.hset("iquery:pacer_case_id_current", self.court_cand.pk, 8)
            with (
                override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True),
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
            ):
                # Execute the probing task
                probe_or_scrape_iquery_pages.delay(
                    self.court_cand.pk, None, testing=True
                )

            # update_latest_case_id_and_schedule_iquery_sweep should be called
            # 1 time only for the latest probing hit.
            self.assertEqual(
                mock_iquery_sweep.call_count,
                1,
                msg="Wrong number of sweep task called.",
            )
            # Probing will add 3 dockets (12, 16, 24) + 2 added for the sweep task (13,18).
            self.assertEqual(
                dockets.count(), 5, msg="Docket count doesn't match."
            )
            # 7 additional PACER HTML files should be stored by now, 3 added by the
            # probing task + 4 added by the sweep task.
            pacer_files = PacerHtmlFiles.objects.all()
            self.assertEqual(9, pacer_files.count())
            # Assert HTML content was properly stored in one of them.
            self.assertEqual(
                "<span>Test</span>", pacer_files[0].filepath.read().decode()
            )

            ### Integration test probing task + sweep
            # IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED False
            with override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False):
                # Create docket pacer_case_id 12, which is the last docket in
                # the probe. Even though it already exists, it should trigger
                # a sweep task.
                DocketFactory(
                    court=self.court_txed,
                    appeal_from=None,
                    source=Docket.RECAP,
                    case_name="New Incoming Docket 12",
                    docket_number="2:10-cv-00602",
                    pacer_case_id="12",
                )

            dockets = Docket.objects.filter(court_id=self.court_txed.pk)
            self.assertEqual(
                dockets.count(), 1, msg="Docket count doesn't match for txed."
            )
            r = get_redis_interface("CACHE")
            # Simulate a highest_known_pacer_case_id  = 8
            r.hset("iquery:highest_known_pacer_case_id", self.court_txed.pk, 8)
            r.hset("iquery:pacer_case_id_current", self.court_txed.pk, 8)
            with (
                override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False),
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
            ):
                # Execute the probing task
                probe_or_scrape_iquery_pages.delay(
                    self.court_txed.pk, None, testing=True
                )

            # update_latest_case_id_and_schedule_iquery_sweep should be called
            # 1 time only for the latest probing hit.
            self.assertEqual(
                mock_iquery_sweep.call_count,
                1,
                msg="Wrong number of sweep task called.",
            )
            # Probing will add 3 dockets (9,10) + 1 added for the sweep task (11).
            # Docket 12 already exists however, it should still trigger the sweep task that adds 11.
            self.assertEqual(
                dockets.count(), 4, msg="Docket count doesn't match for txed."
            )
        finally:
            # Ensure the signal is disconnected after the test
            post_save.disconnect(
                handle_update_latest_case_id_and_schedule_iquery_sweep,
                sender=Docket,
                dispatch_uid=test_dispatch_uid,
            )

    def test_compute_blocked_court_wait(self, mock_cookies):
        """Confirm the method compute_blocked_court_wait generates the expected waiting pattern based on the block attempt."""
        wait_pattern = []
        total_accumulated_time_pattern = []
        for i in range(settings.IQUERY_COURT_BLOCKED_MAX_ATTEMPTS):
            next_blocked_court_wait, total_accumulated_time = (
                compute_blocked_court_wait(
                    i + 1,
                )
            )
            wait_pattern.append(next_blocked_court_wait)
            total_accumulated_time_pattern.append(total_accumulated_time)

        expected_wait_pattern = [600, 1200, 2400, 4800, 9600, 19200]
        expected_total_accumulated_time_pattern = [
            600,
            1800,
            4200,
            9000,
            18600,
            37800,
        ]
        self.assertEqual(
            expected_wait_pattern,
            wait_pattern,
            msg="The blocked court wait pattern didn't match",
        )
        self.assertEqual(
            expected_total_accumulated_time_pattern,
            total_accumulated_time_pattern,
            msg="The total blocked court accumulated wait pattern didn't match",
        )

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch("cl.corpus_importer.tasks.logger")
    def test_probe_iquery_pages_daemon_court_blocked_max_attempts(
        self, mock_logger, mock_cookies
    ):
        """Test probe_iquery_pages_daemon when a court has blocked us for several hours. After IQUERY_COURT_BLOCKED_MAX_ATTEMPTS is reached, an alert via an error should be triggered so manual intervention can be taken."""
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_gamb.pk, 0)

        court_wait_gamb = r.get(f"iquery:court_wait:{self.court_gamb.pk}")
        self.assertEqual(court_wait_gamb, None)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_cand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_canb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_hib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_cacd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_vib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_mowd.pk}", 1000, ex=3600)

        tests = [600, 1200, 2400, 4800, 9600, 19200]
        for expected_wait in tests:
            with self.subTest(expected_wait=expected_wait):
                r.delete(f"iquery:court_wait:{self.court_gamb.pk}")
                with patch("cl.lib.decorators.time.sleep"):
                    call_command(
                        "probe_iquery_pages_daemon",
                        testing_iterations=1,
                    )

                # Assertions for court_gamb blocked.
                # court_wait is set to IQUERY_COURT_BLOCKED_WAIT
                court_wait = r.get(f"iquery:court_wait:{self.court_gamb.pk}")
                self.assertEqual(int(court_wait), expected_wait)

        # Test one more attempt. The alert error should be triggered.
        r.delete(f"iquery:court_wait:{self.court_gamb.pk}")
        with patch("cl.lib.decorators.time.sleep"):
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )

        mock_logger.error.assert_called_with(
            "The court %s has blocked the iquery page probing "
            "for around %s hours.",
            self.court_gamb.pk,
            10.5,
        )
        court_wait = r.get(f"iquery:court_wait:{self.court_gamb.pk}")
        self.assertEqual(int(court_wait), 600)
        court_blocked_attempts = r.get(
            f"iquery:court_blocked_attempts:{self.court_gamb.pk}"
        )
        self.assertEqual(int(court_blocked_attempts), 0)

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch("cl.corpus_importer.tasks.logger")
    @patch(
        "cl.corpus_importer.management.commands.probe_iquery_pages_daemon.logger"
    )
    @override_settings(
        IQUERY_EMPTY_PROBES_LIMIT_HOURS={
            "default": 0.41,
        },
        IQUERY_PROBE_WAIT=300,
    )
    def test_probe_iquery_pages_daemon_court_got_stuck(
        self, mock_logger_daemon, mock_logger, mock_cookies
    ):
        """Test probe_iquery_pages_daemon when the probe daemon got stuck in a court after IQUERY_EMPTY_PROBES_LIMIT_HOURS are reached."""
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_cacd.pk, 0)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_cand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_canb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_hib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gamb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_vib.pk}", 100, ex=3600)
        r.set(f"iquery:court_wait:{self.court_mowd.pk}", 1000, ex=3600)

        court_wait_cacd = r.get(f"iquery:court_wait:{self.court_cacd.pk}")
        self.assertEqual(court_wait_cacd, None)

        monday = datetime(2025, 7, 21)
        monday_local = timezone.make_aware(
            monday, timezone.get_default_timezone()
        )
        for test in range(1, 5):
            with self.subTest(test=test):
                r.delete(f"iquery:court_wait:{self.court_cacd.pk}")
                with (
                    time_machine.travel(monday_local, tick=False),
                    patch("cl.lib.decorators.time.sleep"),
                ):
                    call_command(
                        "probe_iquery_pages_daemon",
                        testing_iterations=1,
                    )

                # Assertions for court_cacd empty probe.
                # court_wait is set to one hour.
                empty_probe_attempts = r.get(
                    f"iquery:court_empty_probe_attempts:{self.court_cacd.pk}"
                )
                self.assertEqual(int(empty_probe_attempts), test)

        mock_logger_daemon.info.assert_any_call(
            "Skipping court %s for %s hours.",
            self.court_hib.pk,
            round(3600 / 3600, 2),
        )

        # Test one more attempt. The alert error should be triggered.
        r.delete(f"iquery:court_wait:{self.court_cacd.pk}")
        with (
            time_machine.travel(monday_local, tick=False),
            patch("cl.lib.decorators.time.sleep"),
        ):
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )

        mock_logger.error.assert_called_with(
            "Court %s has accumulated many probe attempts over "
            "approximately %s hours. It appears the probe may be stuck; "
            "manual intervention may be required.",
            self.court_cacd.pk,
            0.41,
        )
        court_wait = r.get(f"iquery:court_wait:{self.court_cacd.pk}")
        self.assertEqual(int(court_wait), 3600)
        court_empty_attempts = r.get(
            f"iquery:court_empty_probe_attempts:{self.court_cacd.pk}"
        )
        self.assertEqual(int(court_empty_attempts), 0)

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch("cl.corpus_importer.tasks.logger")
    @override_settings(
        IQUERY_EMPTY_PROBES_LIMIT_HOURS={
            "default": 60,
            "vib": 120,
        },
        IQUERY_PROBE_WAIT=14_400,
    )
    def test_probe_iquery_pages_daemon_special_court_got_stuck(
        self, mock_logger, mock_cookies
    ):
        """Test probe_iquery_pages_daemon when the probe daemon got stuck in a special court after its hardcoded limit is reached."""
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_vib.pk, 0)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_cand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_canb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_hib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gamb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_cacd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_mowd.pk}", 1000, ex=3600)

        court_wait_cacd = r.get(f"iquery:court_wait:{self.court_vib.pk}")
        self.assertEqual(court_wait_cacd, None)

        monday = datetime(2025, 7, 21)
        monday_local = timezone.make_aware(
            monday, timezone.get_default_timezone()
        )
        for test in range(1, 30):
            with self.subTest(test=test):
                r.delete(f"iquery:court_wait:{self.court_vib.pk}")
                with (
                    time_machine.travel(monday_local, tick=False),
                    patch("cl.lib.decorators.time.sleep"),
                ):
                    call_command(
                        "probe_iquery_pages_daemon",
                        testing_iterations=1,
                    )

                # Assertions for court_vib empty probe.
                # court_wait is set to one hour.
                empty_probe_attempts = r.get(
                    f"iquery:court_empty_probe_attempts:{self.court_vib.pk}"
                )
                self.assertEqual(
                    int(empty_probe_attempts), test, "Wrong empty probes."
                )

        # Test one more attempt. The alert error should be triggered.
        r.delete(f"iquery:court_wait:{self.court_vib.pk}")
        with (
            time_machine.travel(monday_local, tick=False),
            patch("cl.lib.decorators.time.sleep"),
        ):
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )

        mock_logger.error.assert_called_with(
            "Court %s has accumulated many probe attempts over "
            "approximately %s hours. It appears the probe may be stuck; "
            "manual intervention may be required.",
            self.court_vib.pk,
            120,
        )
        court_wait = r.get(f"iquery:court_wait:{self.court_vib.pk}")
        self.assertEqual(int(court_wait), 3600)
        court_empty_attempts = r.get(
            f"iquery:court_empty_probe_attempts:{self.court_vib.pk}"
        )
        self.assertEqual(int(court_empty_attempts), 0)

    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch("cl.corpus_importer.tasks.logger")
    @patch(
        "cl.corpus_importer.management.commands.probe_iquery_pages_daemon.logger"
    )
    @override_settings(
        IQUERY_EMPTY_PROBES_LIMIT_HOURS={
            "default": 0.41,
        },
        IQUERY_PROBE_WAIT=300,
    )
    def test_probe_iquery_pages_daemon_ignores_empty_probes_on_weekends(
        self, mock_logger_daemon, mock_logger, mock_cookies
    ):
        """Test probe_iquery_pages_daemon ignores empty probes on weekends.

        Courts typically do not publish new cases on weekends.
        """
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_cacd.pk, 0)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_cand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_canb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_hib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gamb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_vib.pk}", 100, ex=3600)
        r.set(f"iquery:court_wait:{self.court_mowd.pk}", 1000, ex=3600)

        court_wait_cacd = r.get(f"iquery:court_wait:{self.court_cacd.pk}")
        self.assertEqual(court_wait_cacd, None)

        saturday = datetime(2025, 7, 19)
        saturday_local = timezone.make_aware(
            saturday, timezone.get_default_timezone()
        )
        sunday = datetime(2025, 7, 20)
        sunday_local = timezone.make_aware(
            sunday, timezone.get_default_timezone()
        )
        for test in range(1, 6):
            with self.subTest(test=test):
                r.delete(f"iquery:court_wait:{self.court_cacd.pk}")
                weekend_day = sunday_local if test % 2 == 0 else saturday_local
                with (
                    time_machine.travel(weekend_day, tick=False),
                    patch("cl.lib.decorators.time.sleep"),
                ):
                    call_command(
                        "probe_iquery_pages_daemon",
                        testing_iterations=1,
                    )

                # court_empty_probe_attempts for court 'cacd' shouldn't be
                # incremented, since all empty probes are occurring over the
                # weekend.
                empty_probe_attempts = r.get(
                    f"iquery:court_empty_probe_attempts:{self.court_cacd.pk}"
                )
                self.assertEqual(empty_probe_attempts, None)
                mock_logger.info.assert_called_with(
                    "Ignoring empty probe over the weekend for court %s - case IDs from %s to %s.",
                    self.court_cacd.pk,
                    str(0),
                    str(416),
                )

    @patch(
        "cl.scrapers.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_prevent_update_docket_info_iquery_from_triggering_sweeps(
        self, mock_cookies
    ):
        """Confirm that update_latest_case_id_and_schedule_iquery_sweep is not called by update_docket_info_iquery task."""
        # Connect handle_update_latest_case_id_and_schedule_iquery_sweep signal
        # with a unique dispatch_uid for this test
        test_dispatch_uid = (
            "test_2_handle_update_latest_case_id_and_schedule_iquery_sweep"
        )
        post_save.connect(
            handle_update_latest_case_id_and_schedule_iquery_sweep,
            sender=Docket,
            dispatch_uid=test_dispatch_uid,
        )

        with override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False):
            docket_gand = DocketFactory(
                court=self.court_gand,
                source=Docket.RECAP,
                appeal_from=None,
                case_name="GAND Docket",
                docket_number="2:20-cv-00609",
                pacer_case_id="8",
            )

            docket_cand = DocketFactory(
                court=self.court_cand,
                source=Docket.RECAP,
                appeal_from=None,
                case_name="CAND Docket",
                docket_number="2:20-cv-00606",
                pacer_case_id="16",
            )
        try:
            r = get_redis_interface("CACHE")
            r.hset("iquery:highest_known_pacer_case_id", self.court_gand.pk, 5)
            # Test case with IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False
            with (
                override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False),
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
                patch(
                    "cl.scrapers.tasks.get_or_cache_pacer_cookies",
                    return_value=mock_cookies.return_value,
                ),
            ):
                update_docket_info_iquery.apply_async(
                    args=(docket_gand.pk, docket_gand.court_id)
                )

            # update_latest_case_id_and_schedule_iquery_sweep shouldn't be called.
            self.assertEqual(mock_iquery_sweep.call_count, 0)

            # Test case with IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True
            with (
                override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True),
                patch(
                    "cl.corpus_importer.signals.update_latest_case_id_and_schedule_iquery_sweep",
                    side_effect=lambda *args, **kwargs: (
                        update_latest_case_id_and_schedule_iquery_sweep(
                            *args, **kwargs
                        )
                    ),
                ) as mock_iquery_sweep,
                self.captureOnCommitCallbacks(execute=True),
                patch(
                    "cl.scrapers.tasks.get_or_cache_pacer_cookies",
                    return_value=mock_cookies.return_value,
                ),
            ):
                update_docket_info_iquery.apply_async(
                    args=(docket_cand.pk, docket_cand.court_id)
                )

            # update_latest_case_id_and_schedule_iquery_sweep shouldn't be called.
            self.assertEqual(mock_iquery_sweep.call_count, 0)
        finally:
            # Ensure the signal is disconnected after the test
            post_save.disconnect(
                handle_update_latest_case_id_and_schedule_iquery_sweep,
                sender=Docket,
                dispatch_uid=test_dispatch_uid,
            )

    def test_nightly_pacer_updates_queries(self, mock_cookies):
        """Test nightly_pacer_updates command queries."""
        d_1 = DocketFactory(
            source=Docket.RECAP,
            court=self.court_canb,
            appeal_from=None,
            pacer_case_id="12345",
            date_filed=None,
            date_terminated=None,
            case_name="",
        )
        d_2 = DocketFactory(
            source=Docket.RECAP,
            court=self.court_canb,
            appeal_from=None,
            pacer_case_id="12346",
            date_filed=None,
            date_terminated=date(2018, 11, 4),
            case_name="",
        )
        two_weeks_ago = now() - timedelta(days=14)
        with time_machine.travel(two_weeks_ago, tick=False):
            d_3 = DocketFactory(
                source=Docket.RECAP,
                appeal_from=None,
                court=self.court_canb,
                pacer_case_id="12346",
                date_filed=date(2018, 11, 4),
                date_terminated=None,
                case_name="",
            )

        user_profile = UserProfileWithParentsFactory()
        DocketAlertFactory(
            docket=d_2,
            user=user_profile.user,
            alert_type=DocketAlert.SUBSCRIPTION,
        )
        DocketAlertFactory(
            docket=d_3,
            user=user_profile.user,
            alert_type=DocketAlert.SUBSCRIPTION,
        )

        # Confirm queries return the expected docket IDs
        docket_ids = get_docket_ids_missing_info(5)
        self.assertEqual(
            set(docket_ids),
            {d_1.pk, d_2.pk},
            msg="Wrong IDs returned by get_docket_ids_missing_info",
        )

        docket_ids_alerts = get_docket_ids_docket_alerts()
        self.assertEqual(
            set(docket_ids_alerts),
            {d_3.pk},
            msg="Wrong IDs returned by get_docket_ids_docket_alerts",
        )

        docket_ids_no_case_name = get_docket_ids_week_ago_no_case_name()
        self.assertEqual(
            set(docket_ids_no_case_name),
            {d_1.pk, d_2.pk},
            msg="Wrong IDs returned by get_docket_ids_week_ago_no_case_name",
        )

    def test_can_retrieve_old_prayers_to_check(self, mock_cookies):
        """Verifies retrieval of old, unchecked RECAP documents for 'pray and pay'."""
        mock_date = now().replace(day=1, hour=5)
        # Create DocketEntry instances with different filing dates
        ten_days_old_entry = DocketEntryFactory(
            date_filed=mock_date - timedelta(days=10)
        )
        ninety_one_days_old_entry = DocketEntryFactory(
            date_filed=mock_date - timedelta(days=91)
        )
        ninety_five_days_old_entry = DocketEntryFactory(
            date_filed=mock_date - timedelta(days=95)
        )

        # Create RECAPDocument instances associated with the DocketEntry instances
        rd_1 = RECAPDocumentFactory(docket_entry=ten_days_old_entry)
        rd_2 = RECAPDocumentFactory(
            docket_entry=ninety_one_days_old_entry,
        )
        rd_3 = RECAPDocumentFactory(
            docket_entry=ninety_one_days_old_entry,
            document_type=RECAPDocument.ATTACHMENT,
            attachment_number=1,
        )
        rd_4 = RECAPDocumentFactory(
            docket_entry=ninety_five_days_old_entry,
        )
        rd_5 = RECAPDocumentFactory(
            docket_entry=ninety_five_days_old_entry,
            document_type=RECAPDocument.ATTACHMENT,
            attachment_number=1,
        )

        # Simulate PrayerAvailability records with different last_checked dates
        PrayerAvailability.objects.create(
            recap_document=rd_1, last_checked=mock_date - timedelta(days=3)
        )
        PrayerAvailability.objects.create(
            recap_document=rd_2, last_checked=mock_date - timedelta(days=3)
        )
        PrayerAvailability.objects.create(
            recap_document=rd_3, last_checked=mock_date - timedelta(days=1)
        )
        PrayerAvailability.objects.create(
            recap_document=rd_4, last_checked=mock_date - timedelta(days=7)
        )
        PrayerAvailability.objects.create(
            recap_document=rd_5, last_checked=mock_date - timedelta(days=2)
        )

        # Retrieve the RECAP documents that should be checked
        with time_machine.travel(mock_date, tick=False):
            recap_documents = get_recap_documents_pray_and_pay()

        self.assertIn(rd_2, recap_documents)
        self.assertIn(rd_4, recap_documents)
        # Not old enough
        self.assertNotIn(rd_1, recap_documents)
        # Not expected: Last Checked on the same day it should have been unsealed
        self.assertNotIn(rd_3, recap_documents)
        # Not expected: Checked after it should have been unsealed
        self.assertNotIn(rd_5, recap_documents)

    def test_get_latest_pacer_case_id_for_courts(self, mock_cookies):
        """Test get_latest_pacer_case_id_for_courts helper."""
        today = date.today()
        DocketFactory(
            court=self.court_canb,
            appeal_from=None,
            source=Docket.RECAP,
            pacer_case_id="23000",
            date_filed=date(2018, 11, 4),
        )
        d_canb_latest = DocketFactory(
            court=self.court_canb,
            appeal_from=None,
            source=Docket.RECAP,
            pacer_case_id="43000",
            date_filed=today,
        )
        DocketFactory(
            court=self.court_cand,
            appeal_from=None,
            source=Docket.RECAP,
            pacer_case_id="103000",
            date_filed=date(2018, 11, 4),
        )
        d_cand_latest = DocketFactory(
            court=self.court_cand,
            appeal_from=None,
            source=Docket.RECAP,
            pacer_case_id="209000",
            date_filed=today,
        )

        call_command(
            "ready_mix_cases_project",
            task="set-latest-case-ids",
            court_type="all",
        )

        r = get_redis_interface("CACHE")
        latest_court_ids = get_latest_pacer_case_id_for_courts(
            [self.court_cand.pk, self.court_canb.pk, self.court_mowd.pk], r
        )
        # The latest pacer_case_id from each court should be returned.
        self.assertEqual(
            latest_court_ids[self.court_cand.pk],
            int(d_cand_latest.pacer_case_id),
        )
        self.assertEqual(
            latest_court_ids[self.court_canb.pk],
            int(d_canb_latest.pacer_case_id),
        )

    @patch(
        "cl.scrapers.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    @patch(
        "cl.corpus_importer.tasks.CaseQuery",
        new=FakeCaseQueryReport,
    )
    def test_perform_fixed_sweeps_when_court_is_not_up_to_date(
        self, mock_cookies
    ):
        """Confirm that the iquery probe command performs a fixed sweep when it is known that there is a more recent pacer_case_id in DB."""
        with override_settings(IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=False):
            today = date.today()
            DocketFactory(
                court=self.court_mowd,
                appeal_from=None,
                source=Docket.RECAP,
                case_name="MOWD Docket 2",
                docket_number="2:20-cv-006032",
                pacer_case_id="3021",
                date_filed=today,
            )

        # Set latest know pacer_case_ids and store in Redis.
        call_command(
            "ready_mix_cases_project",
            task="set-latest-case-ids",
            court_type="all",
        )

        dockets = Docket.objects.all()
        self.assertEqual(dockets.count(), 1)
        r = get_redis_interface("CACHE")
        r.hset("iquery:highest_known_pacer_case_id", self.court_mowd.pk, 3000)
        r.hset("iquery:pacer_case_id_current", self.court_mowd.pk, 3000)

        # Set a big court_wait for the following courts in order to abort them in
        # this test.
        r.set(f"iquery:court_wait:{self.court_canb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_cand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_nysd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gamb.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_hib.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_gand.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_txed.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_cacd.pk}", 1000, ex=3600)
        r.set(f"iquery:court_wait:{self.court_vib.pk}", 1000, ex=3600)

        with (
            override_settings(
                IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True, IQUERY_FIXED_SWEEP=10
            ),
            patch("cl.lib.decorators.time.sleep"),
            patch(
                "cl.corpus_importer.tasks.query_iquery_page",
                return_value=({}, ""),
            ) as mock_query_iquery_page,
        ):
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )

        # query_iquery_page should be called only one time on fixed sweep mode.
        self.assertEqual(
            mock_query_iquery_page.call_count,
            1,
            "query_iquery_page shouldn't be called.",
        )

        highest_known_pacer_case_id = r.hget(
            "iquery:highest_known_pacer_case_id", self.court_mowd.pk
        )
        pacer_case_id_current = r.hget(
            "iquery:pacer_case_id_current", self.court_mowd.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 3010)
        self.assertEqual(int(pacer_case_id_current), 3009)

        # No additional dockets have been added at this point.
        self.assertEqual(
            dockets.count(), 1, msg="Docket number doesn't match."
        )

        with (
            override_settings(
                IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True, IQUERY_FIXED_SWEEP=10
            ),
            patch("cl.lib.decorators.time.sleep"),
            patch(
                "cl.corpus_importer.tasks.query_iquery_page",
                return_value=({}, ""),
            ) as mock_query_iquery_page,
        ):
            call_command(
                "probe_iquery_pages_daemon",
                testing_iterations=1,
            )

        # 3 additional dockets should exist the sweep is completed.
        self.assertEqual(
            dockets.count(), 4, msg="Docket number doesn't match."
        )
        highest_known_pacer_case_id = r.hget(
            "iquery:highest_known_pacer_case_id", self.court_mowd.pk
        )
        pacer_case_id_current = r.hget(
            "iquery:pacer_case_id_current", self.court_mowd.pk
        )
        self.assertEqual(int(highest_known_pacer_case_id), 3020)
        self.assertEqual(int(pacer_case_id_current), 3019)

        # Test switching to exploration mode when reaching the latest known PACER case ID.
        test_dispatch_uid = (
            "test_fixed_handle_update_latest_case_id_and_schedule_iquery_sweep"
        )
        post_save.connect(
            handle_update_latest_case_id_and_schedule_iquery_sweep,
            sender=Docket,
            dispatch_uid=test_dispatch_uid,
        )
        try:
            with (
                override_settings(
                    IQUERY_SWEEP_UPLOADS_SIGNAL_ENABLED=True,
                    IQUERY_FIXED_SWEEP=10,
                ),
                patch("cl.lib.decorators.time.sleep"),
                self.captureOnCommitCallbacks(execute=True),
            ):
                call_command(
                    "probe_iquery_pages_daemon",
                    testing_iterations=1,
                )

            # 1 additional dockets should be added during the exploration mode.
            self.assertEqual(
                dockets.count(), 5, msg="Docket number doesn't match."
            )
            highest_known_pacer_case_id = r.hget(
                "iquery:highest_known_pacer_case_id", self.court_mowd.pk
            )
            pacer_case_id_current = r.hget(
                "iquery:pacer_case_id_current", self.court_mowd.pk
            )
            self.assertEqual(int(highest_known_pacer_case_id), 3022)
            self.assertEqual(int(pacer_case_id_current), 3021)
        finally:
            # Ensure the signal is disconnected after the test
            post_save.disconnect(
                handle_update_latest_case_id_and_schedule_iquery_sweep,
                sender=Docket,
                dispatch_uid=test_dispatch_uid,
            )


class WestCitationImportTest(TestCase):
    def test_parse_citation(self) -> None:
        """Test parse citation for federal and journal citations."""
        correct_response = [
            {
                "volume": "238",
                "reporter": "F.3d",
                "page": "273",
                "type": Citation.FEDERAL,
            },
            {
                "volume": "72",
                "reporter": "Soc. Serv. Rev.",
                "page": "318",
                "type": Citation.JOURNAL,
            },
        ]
        citation_strings = ["238 F.3d 273", "72 Soc.Sec.Rep.Serv. 318"]
        valid_citations = parse_citations(citation_strings)
        self.assertEqual(
            valid_citations, correct_response, msg="Citations incorrect parsed"
        )


class CaseNamesTest(SimpleTestCase):
    def test_check_case_names_match(self) -> None:
        """Can we check if the case names match?"""
        case_names_tests = (
            (
                "U.S. v. Smith",
                "United States v. Smith",
                True,
            ),
            (
                "United States v. Guerrero-Martinez",  # 736793
                "United States v. Hector Guerrero-Martinez, AKA Hector Guerrero AKA Hector Martinez-Guerrero",
                True,
            ),
            (
                "In re CP",  # 2140442
                "In Re CP",
                True,
            ),
            (
                "Dennis v. City of Easton",  # 730246
                "Richard Dennis, Penelope Dennis, Loretta M. Dennis v. City of Easton, Edward J. Ferraro, Robet S. Stein, Doris Asteak, Paul Schleuter, Howard B. White, Easton Board of Health",
                True,
            ),
            (
                "Parmelee v. Bruggeman",  # 736598
                "Allan Parmelee v. Milford Bruggeman Janine Bruggeman Friend of the Court for the State of Michigan Nancy Rose, Employee of the State of Michigan for the Friend of the Court Glenda Friday, Employee of the State of Michigan for the Friend of the Court Karen Dunn, Employee of the State of Michigan for the Friend of the Court Thomas Kreckman, Employee of the State of Michigan for the Friend of the Court State of Michigan",
                True,
            ),
            (
                "Automobile Assur. Financial Corp. v. Syrett Corp.",  # 735935
                "Automobile Assurance Financial Corporation, a Utah Corporation Venuti and Associates, Inc., a Utah Corporation Venuti Partners, Ltd., a Utah Limited Partnership Frank P. Venuti, an Individual, Parker M. Nielson v. Syrett Corporation, a Delaware Corporation, Formerly a Utah Corporation, John R. Riley, an Individual, Third-Party-Defendant",
                True,
            ),
            (
                "Christopher Ambroze, M.D., PC v. Aetna Health Plans of New York, Inc.",  # 735476
                "Christopher Ambroze, M.D., P.C., Rockville Anesthesia Group, Llp, Harvey Finkelstein, Plainview Anesthesiologists, P.C., Joseph A. Singer, Atlantic Anesthesia Associates, P.C. v. Aetna Health Plans of New York, Inc., Aetna Health Management, Inc., Aetna Life and Casualty Company, C. Frederick Berger, and Gregg Stolzberg",
                True,
            ),
            (
                "O'Neal v. Merkel",  # 730350
                "Terence Kenneth O'Neal v. T.E. Merkel Nurse Cashwell Nurse Allen Nurse Davis Mr. Conn, and Franklin E. Freeman, Jr. Gary Dixon Doctor Lowy Doctor Shaw Doctor Castalloe Harry Allsbrook Mr. Cherry",
                True,
            ),
        )
        for wl_casename, cl_casename, overlap in case_names_tests:
            self.assertEqual(
                check_case_names_match(wl_casename, cl_casename),
                overlap,
                msg=f"Case names don't match: {wl_casename} - {cl_casename}",
            )


class AWSManifestTest(TestCase):
    def setUp(self) -> None:
        self.r = get_redis_interface("CACHE")

    @patch(
        "cl.corpus_importer.management.commands.make_aws_manifest_files.compute_monthly_export"
    )
    def test_skips_export_if_previous_timestamp_doesnt_exists(
        self, mock_compute_monthly_export
    ):
        """Verifies the command skips monthly export if no previous timestamp is found."""
        # Ensure no previous timestamp exists in redis
        export_key = f"bulk_import:{SEARCH_TYPES.OPINION}"
        self.r.delete(export_key)

        call_command(
            "make_aws_manifest_files",
            record_type=SEARCH_TYPES.OPINION,
            bucket_name="test-bucket",
            monthly_export=True,
        )
        # Assert that compute_monthly_export was NOT called,
        # indicating the timestamp check prevented execution.
        mock_compute_monthly_export.assert_not_called()

    @patch(
        "cl.corpus_importer.management.commands.make_aws_manifest_files.compute_monthly_export"
    )
    def test_command_stores_current_timestamp_after_delta_export(
        self, mock_compute_monthly_export
    ):
        """Verifies the command stores the current timestamp after an export."""
        timestamp_two_weeks_ago = datetime.now() - timedelta(weeks=2)
        export_key = f"bulk_import:{SEARCH_TYPES.ORAL_ARGUMENT}"
        self.r.set(export_key, str(timestamp_two_weeks_ago), 60 * 60)

        timestamp_now = timezone.now()
        with time_machine.travel(timestamp_now, tick=False):
            call_command(
                "make_aws_manifest_files",
                record_type=SEARCH_TYPES.ORAL_ARGUMENT,
                bucket_name="test-bucket",
                monthly_export=True,
            )
        # Assert that compute_monthly_export was called
        mock_compute_monthly_export.assert_called_once()

        # Assert that the timestamp retrieved from Redis is the expected current
        # timestamp
        timestamp_from_cache = self.r.get(export_key)
        self.assertEqual(str(timestamp_now), timestamp_from_cache)

    @patch(
        "cl.corpus_importer.management.commands.make_aws_manifest_files.export_records_in_batches"
    )
    @patch(
        "cl.corpus_importer.management.commands.make_aws_manifest_files.compute_monthly_export"
    )
    def test_command_stores_current_timestamp_after_full_export(
        self, mock_compute_monthly_export, mock_compute_full_export
    ):
        """Verifies the command stores the current timestamp after a full export."""
        timestamp_two_weeks_ago = datetime.now() - timedelta(weeks=2)
        export_key = f"bulk_import:{SEARCH_TYPES.ORAL_ARGUMENT}"
        self.r.set(export_key, str(timestamp_two_weeks_ago), 60 * 60)

        timestamp_now = timezone.now()
        with time_machine.travel(timestamp_now, tick=False):
            call_command(
                "make_aws_manifest_files",
                record_type=SEARCH_TYPES.ORAL_ARGUMENT,
                bucket_name="test-bucket",
                all_records=True,
            )
        # Assert that compute_monthly_export was not called
        mock_compute_monthly_export.assert_not_called()

        mock_compute_full_export.assert_called_once()

        # Assert that the timestamp retrieved from Redis is the expected current
        # timestamp
        timestamp_from_cache = self.r.get(export_key)
        self.assertEqual(str(timestamp_now), timestamp_from_cache)

    def test_can_get_recent_records_from_nested_models(self):
        """Verifies get_monthly_record_ids_by_type returns records updated directly or through related models."""
        last_export_timestamp = datetime.now() - timedelta(weeks=1)
        school = SchoolFactory(name="New York Law School")
        # Create older Person records with associated nested objects
        with time_machine.travel(
            last_export_timestamp - timedelta(weeks=1), tick=False
        ):
            person_1 = PersonFactory.create(gender="m")
            ABARatingFactory(person=person_1, year_rated=2005)
            EducationFactory(person=person_1, school=school)
            PositionFactory(person=person_1)
            PositionFactory(person=person_1)

            person_2 = PersonFactory.create()
            rating_person_2 = ABARatingFactory(
                person=person_2, rating="q", year_rated=2005
            )
            EducationFactory(person=person_2, school=school)
            PositionFactory(person=person_2)

            person_3 = PersonFactory.create(gender="m")
            ABARatingFactory(person=person_3, year_rated=2005)
            EducationFactory(person=person_3, school=school)
            PositionFactory(person=person_3)

            person_4 = PersonFactory.create(gender="m")
            ABARatingFactory(person=person_4, year_rated=2005)
            EducationFactory(person=person_4, school=school)
            PositionFactory(person=person_4)

            person_5 = PersonFactory.create()
            ABARatingFactory(person=person_5, year_rated=2005)
            EducationFactory(person=person_5, school=school)
            position_person_5 = PositionFactory(person=person_5)

            person_6 = PersonFactory()
            PositionFactory(person=person_6)

            person_7 = PersonFactory()
            ABARatingFactory(person=person_7, year_rated=2004)
            PositionFactory(person=person_7)

            # Create more older person records
            PersonFactory.create_batch(3)

        school_2 = SchoolFactory(name="American University")
        # Update existing Person records or their related nested objects
        with time_machine.travel(
            last_export_timestamp + timedelta(days=2), tick=False
        ):
            person_1.name_first = "New name"
            person_1.save()

            rating_person_2.rating = "wq"
            rating_person_2.save()

            ABARatingFactory(person=person_3, year_rated=2020)
            EducationFactory(person=person_4, school=school_2)

            position_person_5.position_type = Position.JUSTICE
            position_person_5.save()

            PoliticalAffiliationFactory(person=person_6)

            person_8 = PersonFactory()
            PositionFactory(person=person_8)

            # Create new Person records
            PersonFactory.create_batch(10)

        records = get_monthly_record_ids_by_type(
            SEARCH_TYPES.PEOPLE, last_export_timestamp
        )

        # Check the total number of returned records
        # Should include the 6 updated/affected old records and 1 newly created
        # record
        self.assertEqual(len(records), 7)

        record_ids = [x[0] for x in records]
        # Assert that the updated/affected old records are included
        # Person_1's name was updated
        self.assertIn(person_1.id, record_ids)
        # A related ABARating was updated
        self.assertIn(person_2.id, record_ids)
        # A new related ABARating was created
        self.assertIn(person_3.id, record_ids)
        # A new related Education was created
        self.assertIn(person_4.id, record_ids)
        # A related Position was updated
        self.assertIn(person_5.id, record_ids)
        # A new related PoliticalAffiliation was created
        self.assertIn(person_6.id, record_ids)
        # A new record with a Judge position
        self.assertIn(person_8.id, record_ids)
        # Assert that the old record that was not updated is NOT included
        self.assertNotIn(person_7.id, record_ids)

    def test_get_monthly_harvard_non_ocr_opinions(self):
        """Verifies retrieval of Harvard Law, non-OCR opinion IDs."""
        last_export_timestamp = datetime.now() - timedelta(weeks=1)
        # Create opinions with different sources and OCR status before the
        # timestamp
        with time_machine.travel(
            last_export_timestamp - timedelta(weeks=1), tick=False
        ):
            opinion_1 = OpinionWithParentsFactory(
                cluster=OpinionClusterFactory(
                    source=ClusterSources.HARVARD_CASELAW,
                    docket=DocketFactory(),
                ),
                extracted_by_ocr=False,
            )
            opinion_2 = OpinionWithParentsFactory(
                cluster=OpinionClusterFactory(
                    source=ClusterSources.HARVARD_CASELAW,
                    docket=DocketFactory(),
                ),
                extracted_by_ocr=False,
            )
            opinion_3 = OpinionWithParentsFactory(
                cluster=OpinionClusterFactory(
                    source=ClusterSources.COURT_WEBSITE, docket=DocketFactory()
                ),
                extracted_by_ocr=True,
            )

        # Create and update opinions after the timestamp
        with time_machine.travel(
            last_export_timestamp + timedelta(days=2), tick=False
        ):
            opinion_1.author_str = "Author updated"
            opinion_1.save()
            opinion_3.author_str = "Author updated"
            opinion_3.save()
            opinion_4 = OpinionWithParentsFactory(
                cluster=OpinionClusterFactory(
                    source=ClusterSources.COLUMBIA_ARCHIVE,
                    docket=DocketFactory(),
                ),
                extracted_by_ocr=True,
            )
            opinion_5 = OpinionWithParentsFactory(
                cluster=OpinionClusterFactory(
                    source=ClusterSources.HARVARD_CASELAW,
                    docket=DocketFactory(),
                ),
                extracted_by_ocr=False,
            )

        records = get_monthly_record_ids_by_type(
            SEARCH_TYPES.OPINION, last_export_timestamp
        )
        # Check the total number of returned records
        print(records)
        self.assertEqual(len(records), 2)

        record_ids = [x[0] for x in records]
        # Updated after timestamp, Harvard, not OCR
        self.assertIn(opinion_1.id, record_ids)
        # Created after timestamp, Harvard, not OCR
        self.assertIn(opinion_5.id, record_ids)
        # Created before timestamp, not updated
        self.assertNotIn(opinion_2.id, record_ids)
        # Created after timestamp, but OCR'd and not Harvard
        self.assertNotIn(opinion_4.id, record_ids)
        # Updated after timestamp, but OCR'd and Not Harvard
        self.assertNotIn(opinion_4.id, record_ids)

    def test_can_get_recent_records_from_flat_models(self):
        """Verifies get_monthly_record_ids_by_type returns records created or updated after a timestamp for flat models."""
        last_export_timestamp = datetime.now() - timedelta(weeks=1)

        # Create some old audio records
        with time_machine.travel(
            last_export_timestamp - timedelta(weeks=1), tick=False
        ):
            old_audio_1 = AudioFactory()
            old_audio_2 = AudioFactory()
            old_audio_3 = AudioFactory()
            for _ in range(4):
                AudioFactory()

        # Update two of the older records and create new ones after the
        # timestamp
        with time_machine.travel(
            last_export_timestamp + timedelta(days=2), tick=False
        ):
            old_audio_1.case_name = "Oral argument updated 1"
            old_audio_1.save()

            old_audio_2.case_name = "Oral argument updated 2"
            old_audio_2.save()
            for _ in range(8):
                AudioFactory()

        records = get_monthly_record_ids_by_type(
            SEARCH_TYPES.ORAL_ARGUMENT, last_export_timestamp
        )
        # Check the total number of returned records
        # Should include the 2 updated old records and the 8 newly created
        # records
        self.assertEqual(len(records), 10)

        record_ids = [x[0] for x in records]
        # Verify that the updated records are included
        self.assertIn(old_audio_1.id, record_ids)
        self.assertIn(old_audio_2.id, record_ids)
        # Verify that the old record that was not updated is NOT included
        self.assertNotIn(old_audio_3.id, record_ids)


class CaseNameExtractionResponseTest(SimpleTestCase):
    """Does the reply model accept both names or neither, and nothing else?"""

    def test_both_names_or_neither(self) -> None:
        """Is a reply with exactly one empty name rejected?"""
        accepted = {
            "both filled": ("Jane Roe v. John Doe", "Roe v. Doe"),
            "both empty": ("", ""),
        }
        for name, (full, short) in accepted.items():
            with self.subTest(reply=name):
                reply = CaseNameExtractionResponse(
                    case_name_full=full, case_name=short
                )
                self.assertEqual(reply.case_name, short)

        rejected = {
            "short name empty": ("Jane Roe v. John Doe", ""),
            "full name empty": ("", "Roe v. Doe"),
            "short name blank": ("Jane Roe v. John Doe", "  "),
        }
        for name, (full, short) in rejected.items():
            with (
                self.subTest(reply=name),
                self.assertRaises(ValidationError),
            ):
                CaseNameExtractionResponse(
                    case_name_full=full, case_name=short
                )


class LlmTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.court_ga = CourtFactory(id="gasd")
        cls.opinion_cluster = OpinionClusterWithChildrenAndParentsFactory(
            docket=DocketFactory(
                court=cls.court_ga,
                case_name="Carrecter v. Herrin",
            ),
            case_name="Carrecter v. Herrin",
            case_name_short="Carrecter",
            date_filed=date.today(),
            sub_opinions=RelatedFactory(
                OpinionWithChildrenFactory,
                factory_related_name="cluster",
                plain_text="IN THE UNITED STATES DISTRICT COURT \nFOR THE SOUTHERN DISTRICT OF GEORGIA \nSTATESBORO DIVISION \n\nJMARKUS CARRECTER, \nPlaintiff,                           CIVIL ACTION NO.: 6:25-cv-17 \n      Vv.\nGEORGE HERRIN, JR., TYRONE OLIVER,  | \nand GREGORY DOZIER, \n            Defendants. \n\nORDER \n     The  Magistrate  Judge  issued  a  Report  and  Recommendation  for the  Court  to  dismiss \nPlaintiff's  cause  of  action.   Doc.  7.   Plaintiff did  not  file  Objections  to  this  Report  and \nRecommendation, and the time to do so has elapsed.  Accordingly, upon review, I find no clear \nerror  in  the  Magistrate  Judge’s  Report  and  Recommendation  and  ADOPT  the  Report  and \nRecommendation as the opinion of the Court.  See Macort v. Prem, Inc., 208 F. App’x 781, 784 \n(11th  Cir,  2006)  (If no  specific  objections  are  made  or  no  objections  are  made  at  all,  “the \nappropriate standard of review for the report and recommendation is clear error.”).  1 DISMISS \nwithout prejudice Plaintiffs Complaint, DIRECT the Clerk of Court to CLOSE this case and \nenter the appropriate judgment of dismissal, and DENY Plaintiff leave to file in forma pauperis. \n     SO ORDERED, this        day of September, 2025. \n\n                                               GL: \n                         /              BOL \n                        /       HONORABLEY’RANDAL HALL \n                        \\     UNITED STATES DISTRICT COURT \n                              SOUTHERN DISTRICT OF GEORGIA ",
            ),
        )

        cls.de = DocketEntryFactory(
            docket=cls.opinion_cluster.docket,
            entry_number=8,
        )
        cls.recap_doc = RECAPDocumentFactory(
            docket_entry=cls.de,
            pacer_doc_id="05705053987",
            document_number="8",
            document_type=RECAPDocument.PACER_DOCUMENT,
        )

        cls.valid_response = CaseNameExtractionResponse(
            case_name="Carrecter v. Herrin",
            case_name_full="JMarkus Carrecter v. George Herrin, Jr., Tyrone Oliver, and Gregory Dozier",
        )

    @mock.patch.dict(
        "os.environ", {"OPENAI_CASE_LAW_INFERENCE_KEY": "123"}, clear=True
    )
    @mock.patch("cl.corpus_importer.case_name_llm.call_llm")
    def test_extract_case_name_task_updates_fields(self, mock_call_llm):
        """Verifies that the task saves both names on the OpinionCluster."""
        mock_call_llm.return_value = self.valid_response

        extract_case_name_from_recap_captions(
            self.opinion_cluster.pk, self.recap_doc.pk
        )

        self.opinion_cluster.refresh_from_db()

        self.assertEqual(
            self.opinion_cluster.case_name_full,
            "JMarkus Carrecter v. George Herrin, Jr., Tyrone Oliver, and Gregory Dozier",
        )
        self.assertEqual(self.opinion_cluster.case_name, "Carrecter v. Herrin")

    @mock.patch.dict(
        "os.environ", {"OPENAI_CASE_LAW_INFERENCE_KEY": "123"}, clear=True
    )
    @mock.patch("cl.corpus_importer.case_name_llm.call_llm")
    def test_extract_case_name_task_sends_start_of_text(
        self, mock_call_llm: mock.MagicMock
    ) -> None:
        """Verifies that the LLM receives the first 4,000 characters only."""
        mock_call_llm.return_value = self.valid_response
        opinion = self.opinion_cluster.sub_opinions.first()
        opinion.plain_text = "A" * 4000 + "B" * 100
        opinion.save()

        extract_case_name_from_recap_captions(
            self.opinion_cluster.pk, self.recap_doc.pk
        )

        self.assertEqual(
            mock_call_llm.call_args.kwargs["user_prompt"], "A" * 4000
        )

    @mock.patch("cl.corpus_importer.case_name_llm.call_llm")
    @mock.patch.dict(
        "os.environ", {"OPENAI_CASE_LAW_INFERENCE_KEY": "123"}, clear=True
    )
    @mock.patch.object(
        extract_case_name_from_recap_captions, "retry", autospec=True
    )
    def test_extract_case_name_task_retries_on_ratelimit(
        self, mock_retry, mock_call_llm
    ):
        """Tests that the task retries once when call_llm raises a RateLimitError, then proceeds successfully with a valid response on retry."""
        error_body = b'{"error":{"message":"Rate limit exceeded","type":"rate_limit_exceeded"}}'
        mock_response = MockResponse(429, error_body)
        setattr(mock_response, "request", {})
        setattr(mock_response, "headers", {"x-request-id": "1"})

        # Side effect list: raise first, then return success json on retry
        side_effects = [
            RateLimitError(
                "Rate limit exceeded", response=mock_response, body=error_body
            ),
            self.valid_response,
        ]

        def call_llm_side_effect(*args, **kwargs):
            result = side_effects.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        mock_call_llm.side_effect = call_llm_side_effect

        # patch retry so it raises celery.exceptions.Retry
        mock_retry.side_effect = Retry()

        with self.assertRaises(Retry):
            # expected retry exception
            extract_case_name_from_recap_captions(
                self.opinion_cluster.pk, self.recap_doc.pk
            )

        mock_retry.assert_called_once()

        # After retry exception, manually call the task again with successful mock response
        # to simulate the retry handling completing successfully.
        mock_call_llm.side_effect = None
        mock_call_llm.return_value = self.valid_response

        extract_case_name_from_recap_captions(
            self.opinion_cluster.pk, self.recap_doc.pk
        )
        self.opinion_cluster.refresh_from_db()

        self.assertEqual(
            self.opinion_cluster.case_name_full,
            "JMarkus Carrecter v. George Herrin, Jr., Tyrone Oliver, and Gregory Dozier",
        )

    @mock.patch("cl.corpus_importer.case_name_llm.call_llm")
    @mock.patch("cl.corpus_importer.tasks.logger")
    @mock.patch.dict(
        "os.environ", {"OPENAI_CASE_LAW_INFERENCE_KEY": "123"}, clear=True
    )
    def test_extract_case_name_task_keeps_names_on_content_filter(
        self, mock_logger: mock.MagicMock, mock_call_llm: mock.MagicMock
    ) -> None:
        """Does a content-filter stop leave the names as they are?"""
        completion = mock.MagicMock()
        completion.choices = [mock.MagicMock(finish_reason="content_filter")]
        error = Exception("Max retries exceeded")
        error.last_completion = completion  # type: ignore[attr-defined]
        mock_call_llm.side_effect = error
        names_before = (
            self.opinion_cluster.case_name,
            self.opinion_cluster.case_name_full,
        )

        result = extract_case_name_from_recap_captions(
            self.opinion_cluster.pk, self.recap_doc.pk
        )

        self.assertIsNone(result)
        mock_call_llm.assert_called_once()
        self.opinion_cluster.refresh_from_db()
        self.assertEqual(
            (
                self.opinion_cluster.case_name,
                self.opinion_cluster.case_name_full,
            ),
            names_before,
        )
        self.assertIn(
            "content filter", mock_logger.error.call_args.args[0].lower()
        )

    @mock.patch("cl.corpus_importer.case_name_llm.call_llm")
    @mock.patch("cl.corpus_importer.tasks.logger")
    @mock.patch.dict(
        "os.environ", {"OPENAI_CASE_LAW_INFERENCE_KEY": "123"}, clear=True
    )
    def test_extract_case_name_from_recap_captions_handles_validation_error(
        self, mock_logger, mock_call_llm
    ):
        """Test that extract_case_name_from_recap_captions catches Pydantic ValidationError from call_llm and handles it correctly by logging and returning without an exception."""
        mock_call_llm.side_effect = ValidationError.from_exception_data(
            "Invalid data", line_errors=[]
        )

        result = extract_case_name_from_recap_captions(
            self.opinion_cluster.pk, self.recap_doc.pk
        )

        self.assertIsNone(result)

        # Logger.error should have been called at least once with validation error message
        mock_logger.error.assert_called()
        called_messages = [
            args[0] for args, _ in mock_logger.error.call_args_list
        ]
        self.assertTrue(
            any(
                "validation error" in message.lower()
                for message in called_messages
            )
        )

    @mock.patch("cl.corpus_importer.case_name_llm.call_llm")
    @mock.patch.dict(
        "os.environ", {"OPENAI_CASE_LAW_INFERENCE_KEY": "123"}, clear=True
    )
    def test_extract_case_name_task_keeps_names_without_both(
        self, mock_call_llm: mock.MagicMock
    ) -> None:
        """Are the cluster's names kept when a reply lacks either name?"""
        before = (
            self.opinion_cluster.case_name,
            self.opinion_cluster.case_name_full,
        )
        # model_construct skips validation, to check the task on its own.
        replies = {
            "short name empty": CaseNameExtractionResponse.model_construct(
                case_name_full="Jane Roe v. John Doe", case_name=""
            ),
            "full name empty": CaseNameExtractionResponse.model_construct(
                case_name_full="", case_name="Roe v. Doe"
            ),
            "both blank": CaseNameExtractionResponse(
                case_name_full="  ", case_name=" "
            ),
            "both empty": CaseNameExtractionResponse(
                case_name_full="", case_name=""
            ),
        }
        for name, reply in replies.items():
            with self.subTest(reply=name):
                mock_call_llm.return_value = reply

                extract_case_name_from_recap_captions(
                    self.opinion_cluster.pk, self.recap_doc.pk
                )

                self.opinion_cluster.refresh_from_db()
                self.assertEqual(
                    (
                        self.opinion_cluster.case_name,
                        self.opinion_cluster.case_name_full,
                    ),
                    before,
                )


class TamesMissingFileTest(SimpleTestCase):
    """Test detection of TAMES 'File not found' error pages."""

    test_dir = (
        Path(settings.INSTALL_ROOT) / "cl" / "corpus_importer" / "test_assets"
    )

    def test_missing_file_page_detected(self):
        """Verify a TAMES 'File not found' page is correctly identified."""
        fixture_path = self.test_dir / "missing_file.html"
        with fixture_path.open("rb") as f:
            self.assertTrue(is_missing_file_page(f.read()))

    def test_normal_page_not_flagged(self):
        """Verify a normal HTML page is not flagged as missing."""
        normal_html = b"<html><body><p>Normal page content</p></body></html>"
        self.assertFalse(is_missing_file_page(normal_html))


class IquerySweepLockTest(SimpleTestCase):
    """Tests for the Redis lock around the iquery sweep counters."""

    court_id = "test_iquery_lock"

    def setUp(self) -> None:
        super().setUp()
        self.r = get_redis_interface("CACHE")
        self.lock_key = make_update_pacer_case_id_key(self.court_id)
        self._clean()
        self.addCleanup(self._clean)
        self.r.hset("iquery:highest_known_pacer_case_id", self.court_id, 5)
        self.r.hset("iquery:pacer_case_id_current", self.court_id, 5)

    def _clean(self) -> None:
        """Remove this test's lock and counter fields from Redis."""
        self.r.delete(self.lock_key)
        self.r.hdel("iquery:highest_known_pacer_case_id", self.court_id)
        self.r.hdel("iquery:pacer_case_id_current", self.court_id)

    def _counters(self) -> tuple[int, int]:
        """Return (highest_known_pacer_case_id, pacer_case_id_current)."""
        return (
            int(
                self.r.hget(
                    "iquery:highest_known_pacer_case_id", self.court_id
                )
            ),
            int(self.r.hget("iquery:pacer_case_id_current", self.court_id)),
        )

    @patch(
        "cl.corpus_importer.signals.make_docket_by_iquery_sweep.apply_async"
    )
    def test_updates_counters_while_lock_held(self, mock_apply) -> None:
        """Both counters advance and the lock is released afterwards."""
        update_latest_case_id_and_schedule_iquery_sweep(
            None, court_pk=self.court_id, fixed_case_id_sweep=9
        )
        self.assertEqual(mock_apply.call_count, 3)
        self.assertEqual(self._counters(), (9, 8))
        self.assertIsNone(self.r.get(self.lock_key))

    @patch(
        "cl.corpus_importer.signals.make_docket_by_iquery_sweep.apply_async"
    )
    def test_lost_lock_does_not_overwrite_counters(self, mock_apply) -> None:
        """If the lease expires mid-sweep and another process takes the lock, the stale holder must not write its counters."""

        def steal_lock(*args, **kwargs) -> None:
            self.r.set(self.lock_key, "another-process")

        mock_apply.side_effect = steal_lock
        update_latest_case_id_and_schedule_iquery_sweep(
            None, court_pk=self.court_id, fixed_case_id_sweep=9
        )
        self.assertEqual(self._counters(), (5, 5))
        # The other process's lock must be left alone.
        self.assertEqual(self.r.get(self.lock_key), "another-process")

    @patch(
        "cl.corpus_importer.signals.make_docket_by_iquery_sweep.apply_async",
        side_effect=ConnectionError("broker down"),
    )
    def test_lock_released_when_enqueue_fails(self, mock_apply) -> None:
        """An enqueue failure releases the lock and leaves counters as is."""
        with self.assertRaises(ConnectionError):
            update_latest_case_id_and_schedule_iquery_sweep(
                None, court_pk=self.court_id, fixed_case_id_sweep=9
            )
        self.assertIsNone(self.r.get(self.lock_key))
        self.assertEqual(self._counters(), (5, 5))


class CentraliaShouldIngestTest(SimpleTestCase):
    """Test the gate deciding whether a structured read is stored."""

    @staticmethod
    def make_payload(**overrides) -> dict:
        """Build a minimal ingestible payload, then apply overrides.

        :param overrides: Top-level payload keys to replace.
        :return: The payload.
        """
        payload = {
            "status": "valid",
            "cluster": {"doc_type": "opinion"},
            "opinions": [
                {"order": 1, "type": "majority", "html": "<p>Affirmed.</p>"}
            ],
            "headmatter": {"text": "COURT OF APPEALS"},
            "diagnostics": {
                "scan_pages": [],
                "text_missing_pages": [],
                "cid_pages": [],
            },
        }
        payload.update(overrides)
        return payload

    def test_declines_bad_payloads(self) -> None:
        """Are untrustworthy payloads declined?"""
        opinion = Opinion(plain_text="Affirmed.")
        test_cases = (
            ("scanned status", {"status": "scanned"}),
            ("failed status", {"status": "failed"}),
            # A parse that left content unplaced or raised a warning. The
            # flat text stands until a human has looked at it.
            ("review status", {"status": "review"}),
            (
                "scan pages",
                {
                    "diagnostics": {
                        "scan_pages": [2],
                        "text_missing_pages": [],
                        "cid_pages": [],
                    }
                },
            ),
            (
                "textless pages",
                {
                    "diagnostics": {
                        "scan_pages": [],
                        "text_missing_pages": [3],
                        "cid_pages": [],
                    }
                },
            ),
            (
                "CID pages",
                {
                    "diagnostics": {
                        "scan_pages": [],
                        "text_missing_pages": [],
                        "cid_pages": [1],
                    }
                },
            ),
            ("no writings", {"opinions": []}),
            (
                "html-less writings",
                {"opinions": [{"order": 1, "type": "majority", "html": ""}]},
            ),
            (
                "review-flavored writing html",
                {
                    "opinions": [
                        {
                            "order": 1,
                            "type": "majority",
                            "html": '<span class="chip">majority</span><p>Hi</p>',
                        }
                    ]
                },
            ),
        )
        for label, overrides in test_cases:
            with self.subTest(label=label):
                ingestible, reason = should_ingest(
                    opinion, self.make_payload(**overrides)
                )
                self.assertFalse(ingestible, msg=reason)

    def test_declines_partial_reads(self) -> None:
        """Is a read that recovered too little text declined?"""
        opinion = Opinion(plain_text="x" * 10_000)
        ingestible, reason = should_ingest(opinion, self.make_payload())
        self.assertFalse(ingestible)
        self.assertIn("already extracted", reason)

    def test_text_coverage_ignores_whitespace_and_counts_the_syllabus(
        self,
    ) -> None:
        """Is coverage counted without whitespace and with the syllabus?

        pdftotext pads `plain_text` with layout whitespace a structured read
        drops, and the PDF it came from includes the syllabus.
        """
        syllabus_text = "Held: the statute applies to petitioner."
        payload = self.make_payload(
            opinions=[
                {"order": 1, "type": "majority", "html": "<p>Affirmed.</p>"}
            ],
            headmatter={"text": "COURT OF APPEALS"},
            sections={"syllabus": {"html": [syllabus_text]}},
        )
        payload["opinions"][0]["text"] = "Affirmed."
        whole_pdf = f"COURT OF APPEALS {syllabus_text} Affirmed."
        for label, plain_text in (
            ("padded", "\n\n    ".join(whole_pdf.split(" ")) + " " * 500),
            ("unpadded", whole_pdf),
        ):
            with self.subTest(label=label):
                opinion = Opinion(plain_text=plain_text)

                ingestible, reason = should_ingest(opinion, payload)

                self.assertTrue(ingestible, msg=reason)
                metrics = compare_structured_extraction(opinion, payload)
                self.assertEqual(metrics["old_chars"], metrics["new_chars"])

    def test_ingests_a_clean_read(self) -> None:
        """Does a complete read of a real opinion pass the gate?"""
        opinion = Opinion(plain_text="Affirmed.")
        ingestible, reason = should_ingest(opinion, self.make_payload())
        self.assertTrue(ingestible, msg=reason)
        self.assertEqual(reason, "status=valid")


class CentraliaIngestTest(TestCase):
    """Test ingesting a structured payload onto a CL opinion."""

    test_dir = (
        Path(settings.INSTALL_ROOT) / "cl" / "corpus_importer" / "test_assets"
    )

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="test", jurisdiction="F")
        with (cls.test_dir / "centralia_payload_multi.json").open(
            encoding="utf-8"
        ) as f:
            cls.multi_payload = json.load(f)
        with (cls.test_dir / "centralia_payload_single.json").open(
            encoding="utf-8"
        ) as f:
            cls.single_payload = json.load(f)

    def setUp(self) -> None:
        self.cluster = OpinionClusterFactory(
            docket=DocketFactory(court=self.court),
            date_filed=date(2024, 1, 1),
        )
        self.seed = OpinionFactory(
            cluster=self.cluster,
            type=Opinion.COMBINED,
            plain_text="The judgment is affirmed.",
            html="",
            xml_harvard="<sentinel/>",
            download_url="https://example.com/opinion.pdf",
            local_path="pdf/2024/01/01/opinion.pdf",
        )

    def test_a_multi_writing_payload_splits_the_opinion(self) -> None:
        """Does each writing after the first become a sibling opinion?

        The seed keeps the first writing, so citations to it still point at
        the decision and its PDF. Siblings get no PDF, sha1 or download
        URL, so the PDF is offered once and duplicate and version detection
        don't group them with the seed.
        """
        opinion_pks, reason = merge_structured_opinion_into_cl_opinion(
            self.seed, self.multi_payload
        )

        self.assertEqual(len(opinion_pks), 2, msg=reason)
        self.assertEqual(opinion_pks[0], self.seed.pk)
        self.seed.refresh_from_db()
        self.assertEqual(self.seed.type, Opinion.LEAD)
        self.assertEqual(self.seed.author_str, "Walker")
        self.assertEqual(self.seed.ordering_key, 1)
        self.assertIn("The judgment of the district court", self.seed.html)
        self.assertEqual(self.seed.plain_text, "The judgment is affirmed.")

        dissent = Opinion.objects.get(pk=opinion_pks[1])
        self.assertEqual(dissent.cluster_id, self.cluster.pk)
        self.assertEqual(dissent.type, Opinion.DISSENT)
        self.assertEqual(dissent.author_str, "Lee")
        self.assertFalse(dissent.per_curiam)
        self.assertEqual(dissent.ordering_key, 2)
        self.assertTrue(
            dissent.html.startswith('<div class="centralia">'),
            msg=dissent.html[:80],
        )
        self.assertEqual(dissent.plain_text, "I respectfully dissent.")
        self.assertEqual(dissent.local_path.name, "")
        self.assertEqual(
            self.seed.local_path.name, "pdf/2024/01/01/opinion.pdf"
        )
        self.assertEqual(dissent.sha1, "")
        self.assertIsNone(dissent.download_url)
        self.assertEqual(self.cluster.sub_opinions.count(), 2)

    def test_an_unsigned_order_is_per_curiam(self) -> None:
        """Is an unsigned order in a split paper a per curiam lead?

        The scraper credits a SCOTUS cert denial with a dissent from it to
        the dissent's author, since that is the only name on the paper. The
        seed takes the order when the paper is split, so the seed's author
        must be dropped, not kept for the order.
        """
        self.seed.author = PersonFactory()
        self.seed.author_str = ""
        self.seed.save()
        payload = copy.deepcopy(self.multi_payload)
        payload["opinions"][0].update(
            type="order", author=None, author_name=None, author_title=None
        )

        opinion_pks, reason = merge_structured_opinion_into_cl_opinion(
            self.seed, payload
        )

        self.assertEqual(len(opinion_pks), 2, msg=reason)
        self.seed.refresh_from_db()
        self.assertEqual(self.seed.type, Opinion.LEAD)
        self.assertTrue(self.seed.per_curiam)
        self.assertEqual(self.seed.author_str, "")
        self.assertIsNone(self.seed.author_id)
        dissent = Opinion.objects.get(pk=opinion_pks[1])
        self.assertEqual(dissent.type, Opinion.DISSENT)
        self.assertFalse(dissent.per_curiam)
        self.assertEqual(dissent.author_str, "Lee")

    def test_a_signed_order_is_not_per_curiam(self) -> None:
        """Does an order with an author keep it, unflagged, in a split paper?

        Only an order with neither an author nor an author name is the
        court's own. One the read found a signer for is that judge's.
        """
        author = PersonFactory()
        for author_fields, author_str, author_id in (
            ({"author": None, "author_name": "WALKER"}, "Walker", None),
            ({"author": "WALKER", "author_name": None}, "", author.pk),
        ):
            with self.subTest(author_fields=author_fields):
                self.cluster.sub_opinions.exclude(pk=self.seed.pk).delete()
                self.seed.author = author
                self.seed.author_str = ""
                self.seed.save()
                payload = copy.deepcopy(self.multi_payload)
                payload["opinions"][0].update(type="order", **author_fields)

                opinion_pks, reason = merge_structured_opinion_into_cl_opinion(
                    self.seed, payload
                )

                self.assertEqual(len(opinion_pks), 2, msg=reason)
                self.seed.refresh_from_db()
                self.assertFalse(self.seed.per_curiam)
                self.assertEqual(self.seed.author_str, author_str)
                self.assertEqual(self.seed.author_id, author_id)

    def test_a_lone_unsigned_order_keeps_its_author(self) -> None:
        """Does a single-writing order keep the author it already had?

        Only a split paper drops the seed's author for an unsigned order.
        A lone order is imported as before, so single-opinion clusters
        keep the author the scraper gave them.
        """
        author = PersonFactory()
        self.seed.author = author
        self.seed.author_str = ""
        self.seed.save()
        payload = copy.deepcopy(self.single_payload)
        payload["opinions"][0].update(
            type="order", author=None, author_name=None, author_title=None
        )

        opinion_pks, reason = merge_structured_opinion_into_cl_opinion(
            self.seed, payload
        )

        self.assertEqual(opinion_pks, [self.seed.pk], msg=reason)
        self.seed.refresh_from_db()
        self.assertEqual(self.seed.type, Opinion.LEAD)
        self.assertFalse(self.seed.per_curiam)
        self.assertEqual(self.seed.author_str, "")
        self.assertEqual(self.seed.author_id, author.pk)

    def test_orders_fall_back_to_position(self) -> None:
        """Are unusable Centralia orders replaced by 1 to N?

        Ordering keys must be unique within a cluster, so duplicate or
        missing orders must not stop the split.
        """
        for orders in ([1, 1], [None, 2], [0, 1]):
            with self.subTest(orders=orders):
                cluster = OpinionClusterFactory(
                    docket=DocketFactory(court=self.court),
                    date_filed=date(2024, 1, 1),
                )
                seed = OpinionFactory(cluster=cluster, html="", plain_text="")
                payload = copy.deepcopy(self.multi_payload)
                for writing, order in zip(payload["opinions"], orders):
                    writing["order"] = order

                opinion_pks, reason = merge_structured_opinion_into_cl_opinion(
                    seed, payload
                )

                self.assertEqual(len(opinion_pks), 2, msg=reason)
                self.assertEqual(
                    list(
                        cluster.sub_opinions.order_by(
                            "ordering_key"
                        ).values_list("type", "ordering_key")
                    ),
                    [(Opinion.LEAD, 1), (Opinion.DISSENT, 2)],
                )

    @patch("cl.corpus_importer.centralia.logger")
    def test_refuses_to_split_unsafely(self, mock_logger) -> None:
        """Is a split refused when it isn't safe, leaving the cluster as is?

        A split is unsafe when a writing has no HTML or the cluster already
        has several opinions. The second case is also what stops a split cluster from being split
        again, since its siblings share the original PDF.
        """
        no_html = copy.deepcopy(self.multi_payload)
        no_html["opinions"][1]["html"] = " "
        for name, payload, add_sibling, expected in (
            ("blank writing", no_html, False, "a writing carries no html"),
            ("existing sibling", self.multi_payload, True, "already has 2"),
        ):
            with self.subTest(name):
                cluster = OpinionClusterFactory(
                    docket=DocketFactory(court=self.court),
                    date_filed=date(2024, 1, 1),
                )
                seed = OpinionFactory(cluster=cluster, html="", plain_text="")
                if add_sibling:
                    OpinionFactory(cluster=cluster)

                opinion_pks, reason = merge_structured_opinion_into_cl_opinion(
                    seed, payload
                )

                self.assertEqual(opinion_pks, [])
                self.assertIn(expected, reason)
                self.assertEqual(mock_logger.warning.call_args.args[2], reason)
                self.assertEqual(
                    cluster.sub_opinions.count(), 2 if add_sibling else 1
                )
                seed.refresh_from_db()
                self.assertEqual(seed.html, "")

    def test_a_lone_writing_ingests_as_the_lead(self) -> None:
        """Does a single-writing paper become the lead opinion?

        The seed arrives as COMBINED from the text pipeline, which could not
        tell writings apart. Centralia can, so a paper holding exactly one
        is that court's decision.
        """
        self.assertEqual(self.seed.type, Opinion.COMBINED)

        ingested, reason = merge_structured_opinion_into_cl_opinion(
            self.seed, self.single_payload
        )

        self.seed.refresh_from_db()
        self.assertTrue(ingested, msg=reason)
        self.assertEqual(self.seed.type, Opinion.LEAD)
        self.assertTrue(self.seed.per_curiam)
        self.assertEqual(self.seed.ordering_key, 1)
        self.assertTrue(
            self.seed.html.startswith('<div class="centralia">'),
            msg=self.seed.html[:80],
        )
        self.assertEqual(
            self.seed.xml_harvard,
            "<sentinel/>",
            msg="xml_harvard must never be touched",
        )
        self.assertEqual(self.cluster.sub_opinions.count(), 1)


class ExtractStructuredOpinionTest(TestCase):
    """Test extracting a scraped opinion's PDF with Centralia."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="test", jurisdiction="F")
        with (
            CentraliaIngestTest.test_dir / "centralia_payload_multi.json"
        ).open(encoding="utf-8") as f:
            cls.multi_payload = json.load(f)

    def setUp(self) -> None:
        self.cluster = OpinionClusterFactory(
            docket=DocketFactory(court=self.court),
            date_filed=date(2024, 1, 1),
        )
        self.seed = OpinionFactory(
            cluster=self.cluster,
            html="",
            plain_text="",
            local_path="pdf/2024/01/01/opinion.pdf",
        )
        response = mock.MagicMock(is_success=True)
        response.json.return_value = {"success": True, **self.multi_payload}
        patches = [
            patch(
                "cl.corpus_importer.management.commands."
                "extract_structured_opinions.microservice",
                new_callable=mock.AsyncMock,
                return_value=response,
            ),
            # The PDF is only streamed to the mocked microservice
            patch("django.db.models.fields.files.FieldFile.open"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @patch(
        "cl.corpus_importer.management.commands.extract_structured_opinions."
        "find_citations_and_parentheticals_for_opinion_by_pks"
    )
    def test_a_split_finds_citations_for_every_opinion(
        self, mock_find_citations
    ) -> None:
        """Are citations found for the seed and its new siblings?

        A dry run must save nothing and queue nothing.
        """
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = extract_structured_opinion(self.seed, dry_run=dry_run)

                self.assertEqual(result["writings"], 2)
                if dry_run:
                    self.assertEqual(
                        result["status"],
                        StructuredExtractionStatus.WOULD_INGEST,
                        msg=result["reason"],
                    )
                    self.assertEqual(self.cluster.sub_opinions.count(), 1)
                    mock_find_citations.si.assert_not_called()
                    continue
                self.assertEqual(
                    result["status"],
                    StructuredExtractionStatus.INGESTED,
                    msg=result["reason"],
                )
                self.assertEqual(self.cluster.sub_opinions.count(), 2)
                mock_find_citations.si.assert_called_once_with(
                    list(
                        self.cluster.sub_opinions.order_by(
                            "ordering_key"
                        ).values_list("pk", flat=True)
                    )
                )


class BackfillRecapCaseNamesCommandTest(TestCase):
    """Does backfill_recap_case_names pick the right clusters and queue them?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create three RECAP clusters with text, a day apart, and two that are not in scope."""
        court = CourtFactory(id="gasd")

        def make_cluster(source: str, plain_text: str) -> OpinionCluster:
            """Create a cluster with one opinion holding the given text."""
            return OpinionClusterWithChildrenAndParentsFactory(
                docket=DocketFactory(court=court),
                source=source,
                case_name="Roe v. Doe",
                case_name_full="",
                date_filed=date(2024, 5, 1),
                sub_opinions=RelatedFactory(
                    OpinionWithChildrenFactory,
                    factory_related_name="cluster",
                    plain_text=plain_text,
                ),
            )

        with time_machine.travel(datetime(2025, 10, 2, 12), tick=False):
            cls.first = make_cluster(
                ClusterSources.RECAP, "JANE ROE v. JOHN DOE"
            )
        with time_machine.travel(datetime(2025, 10, 3, 12), tick=False):
            cls.second = make_cluster(ClusterSources.RECAP, "IN RE: JANE ROE")
        with time_machine.travel(datetime(2025, 10, 4, 12), tick=False):
            cls.third = make_cluster(ClusterSources.RECAP, "ROE v. ACME CO.")
        cls.no_text = make_cluster(ClusterSources.RECAP, "")
        cls.scraped = make_cluster(ClusterSources.COURT_WEBSITE, "A v. B")

    def test_pool_holds_recap_clusters_with_text(self) -> None:
        """Are other sources and clusters without opinion text left out?"""
        pool = pool_queryset([ClusterSources.RECAP])

        self.assertEqual(
            list(pool.values_list("id", flat=True)),
            [self.first.pk, self.second.pk, self.third.pk],
        )

    def test_pool_bounds(self) -> None:
        """Do the id and creation-date bounds narrow the pool?"""
        sources = [ClusterSources.RECAP]
        cases = {
            "start_id": (
                pool_queryset(sources, start_id=self.second.pk),
                [self.second.pk, self.third.pk],
            ),
            "end_id": (
                pool_queryset(sources, end_id=self.first.pk),
                [self.first.pk],
            ),
            "created_after includes the cutoff date": (
                pool_queryset(sources, created_after=date(2025, 10, 3)),
                [self.second.pk, self.third.pk],
            ),
            "created_before excludes the cutoff date": (
                pool_queryset(sources, created_before=date(2025, 10, 3)),
                [self.first.pk],
            ),
        }
        for name, (pool, expected) in cases.items():
            with self.subTest(bound=name):
                self.assertEqual(
                    list(pool.values_list("id", flat=True)), expected
                )

    @mock.patch(
        "cl.corpus_importer.management.commands.backfill_recap_case_names.CeleryThrottle"
    )
    @mock.patch(
        "cl.corpus_importer.management.commands.backfill_recap_case_names.extract_case_name_from_recap_captions"
    )
    def test_queues_one_task_per_cluster_in_id_order(
        self, mock_task: mock.MagicMock, mock_throttle: mock.MagicMock
    ) -> None:
        """Does --all queue the task for every pool cluster, in order?"""
        call_command("backfill_recap_case_names", all=True, queue="batch2")

        self.assertEqual(
            mock_task.apply_async.call_args_list,
            [
                mock.call(args=(self.first.pk,), queue="batch2"),
                mock.call(args=(self.second.pk,), queue="batch2"),
                mock.call(args=(self.third.pk,), queue="batch2"),
            ],
        )
        self.assertEqual(mock_throttle.return_value.maybe_wait.call_count, 3)

    @mock.patch(
        "cl.corpus_importer.management.commands.backfill_recap_case_names.CeleryThrottle"
    )
    @mock.patch(
        "cl.corpus_importer.management.commands.backfill_recap_case_names.extract_case_name_from_recap_captions"
    )
    def test_limit_and_start_id(
        self, mock_task: mock.MagicMock, mock_throttle: mock.MagicMock
    ) -> None:
        """Do --limit and --start-id decide which clusters are queued?"""
        call_command("backfill_recap_case_names", limit=1)
        self.assertEqual(
            mock_task.apply_async.call_args_list,
            [mock.call(args=(self.first.pk,), queue="batch1")],
        )

        mock_task.reset_mock()
        call_command("backfill_recap_case_names", start_id=self.second.pk)
        self.assertEqual(
            mock_task.apply_async.call_args_list,
            [
                mock.call(args=(self.second.pk,), queue="batch1"),
                mock.call(args=(self.third.pk,), queue="batch1"),
            ],
        )

    @mock.patch(
        "cl.corpus_importer.management.commands.backfill_recap_case_names.extract_case_name_from_recap_captions"
    )
    def test_needs_a_bound_or_all(self, mock_task: mock.MagicMock) -> None:
        """Is a call with no bound and no --all refused, queuing nothing?"""
        with self.assertRaises(CommandError):
            call_command("backfill_recap_case_names")

        mock_task.apply_async.assert_not_called()

    @mock.patch(
        "cl.corpus_importer.management.commands.backfill_recap_case_names.extract_case_name_from_recap_captions"
    )
    def test_negative_numbers_are_refused(
        self, mock_task: mock.MagicMock
    ) -> None:
        """Are a negative --limit and --throttle-min-items refused?"""
        for option in ("limit", "throttle_min_items"):
            with self.subTest(option=option), self.assertRaises(CommandError):
                call_command(
                    "backfill_recap_case_names", all=True, **{option: -1}
                )

        mock_task.apply_async.assert_not_called()
