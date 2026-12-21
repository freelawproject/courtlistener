import datetime
import math
import re
import urllib.parse
import uuid
from dataclasses import replace
from http import HTTPStatus
from itertools import product
from typing import Any
from unittest import mock

import time_machine
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib import admin, messages
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.core.paginator import Paginator
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils.timezone import now
from elasticsearch.dsl import Q
from juriscraper.state.florida.courts import FloridaCourtID
from juriscraper.state.texas.common import CourtID
from lxml import etree, html
from rest_framework.serializers import CharField
from waffle.testutils import override_flag

from cl.alerts.utils import add_cutoff_timestamp_filter
from cl.corpus_importer.state.florida.factories import (
    FloridaCaseFactory,
    FloridaCasePartyFactory,
)
from cl.corpus_importer.state.florida.factories import (
    FloridaDocketEntryFactory as ScrapedFloridaDocketEntryFactory,
)
from cl.corpus_importer.state.florida.factories import (
    FloridaDocumentFactory as ScrapedFloridaDocumentFactory,
)
from cl.corpus_importer.state.florida.utils import make_docket_number_core
from cl.corpus_importer.tasks import (
    add_scotus_docket_entries,
    enrich_scotus_attachments,
    fl_ingest_docket_task,
    merge_texas_docket,
)
from cl.favorites.factories import NoteFactory
from cl.lib.elasticsearch_utils import (
    build_es_main_query,
    build_search_feed_query,
    clean_count_query,
    compute_lowest_possible_estimate,
    exclude_courts,
    fetch_es_results,
    hidden_court_ids,
    merge_unavailable_fields_on_parent_document,
    set_results_highlights,
    simplify_estimated_count,
)
from cl.lib.indexing_utils import log_last_document_indexed
from cl.lib.model_helpers import make_texas_docket_number_core
from cl.lib.redis_utils import get_redis_interface
from cl.lib.search_index_utils import (
    get_parties_from_case_name,
    get_parties_from_case_name_bankr,
)
from cl.lib.search_utils import (
    enrich_search_results,
    frontend_search_sources,
    get_results_from_paginator,
)
from cl.lib.test_helpers import (
    RECAPSearchTestCase,
    rd_type_v4_api_keys,
    recap_document_v4_api_keys,
    recap_type_v4_api_keys,
    recap_v3_keys,
    skip_if_common_tests_skipped,
    v4_meta_keys,
    v4_recap_meta_keys,
)
from cl.people_db.factories import (
    AttorneyFactory,
    AttorneyOrganizationFactory,
    PartyFactory,
    PartyTypeFactory,
    PersonFactory,
)
from cl.search.admin import RECAPDocumentAdmin
from cl.search.api_serializers import (
    DocketESResultSerializer,
    OAESResultSerializer,
    OpinionClusterESResultSerializer,
    PersonESResultSerializer,
    RECAPDocumentESResultSerializer,
    RECAPESResultSerializer,
)
from cl.search.api_utils import CursorESList
from cl.search.api_views import (
    SearchV4ViewSet,
    _ESResultSerializer,
    _ESResultSerializers,
)
from cl.search.constants import (
    ACIS_COURT_IDS,
    SCOTUS_COURT_IDS,
    TAMES_COURT_IDS,
)
from cl.search.documents import (
    ES_CHILD_ID,
    AudioDocument,
    DocketDocument,
    ESRECAPDocument,
    OpinionClusterDocument,
    PersonDocument,
)
from cl.search.es_docket_sources import (
    ALL_ES_SOURCES,
    FLORIDA_ES_SOURCE,
    RECAP_ES_SOURCE,
    SCOTUS_ES_SOURCE,
    SOURCE_BY_MODEL,
    TEXAS_ES_SOURCE,
    recap_search_courts,
)
from cl.search.factories import (
    BankruptcyInformationFactory,
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionsCitedByRECAPDocumentFactory,
    OpinionWithParentsFactory,
    RECAPDocumentFactory,
    SCOTUSAttachmentDataFactory,
    SCOTUSDocketEntryDataFactory,
    SCOTUSDocketEntryFactory,
    ScotusDocketMetadataFactory,
    SCOTUSDocumentFactory,
)
from cl.search.management.commands.cl_index_parent_and_child_docs import (
    compose_redis_key,
    get_last_parent_document_id_processed,
)
from cl.search.management.commands.fix_rd_broken_links import (
    get_docket_events_and_slug_count,
    get_dockets_to_fix,
)
from cl.search.models import (
    SEARCH_TYPES,
    Court,
    Docket,
    DocketEvent,
    OpinionsCitedByRECAPDocument,
    RECAPDocument,
    SCOTUSDocketEntry,
    ScotusDocketMetadata,
    SCOTUSDocument,
    TexasDocketEntry,
    TexasDocument,
)
from cl.search.signals import (
    docket_field_mapping,
    florida_document_field_mapping,
    scotus_document_field_mapping,
    texas_document_field_mapping,
)
from cl.search.state.florida.factories import (
    FloridaDocketEntryFactory,
    FloridaDocumentFactory,
)
from cl.search.state.florida.models import FloridaDocketEntry, FloridaDocument
from cl.search.state.texas.factories import (
    TexasCasePartyDictFactory,
    TexasCourtOfAppealsDocketDictFactory,
    TexasDocketEntryFactory,
    TexasDocumentFactory,
    TexasOriginatingDistrictCourtDictFactory,
)
from cl.search.tasks import (
    es_save_document,
    index_docket_parties_in_es,
    index_parent_and_child_docs,
    index_parent_or_child_docs_in_es,
    index_related_cites_fields,
    update_children_docs_by_query,
    update_es_document,
)
from cl.search.types import EventTable
from cl.tests.cases import (
    AuthenticatedClientMixin,
    CountESTasksTestCase,
    ESIndexTestCase,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    V4SearchAPIAssertions,
)


class RECAPSearchTest(RECAPSearchTestCase, ESIndexTestCase, TestCase):
    """RECAP Search Tests."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")
        super().setUpTestData()
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )
        # Index parties in ES.
        index_docket_parties_in_es.delay(cls.de.docket.pk)

    @staticmethod
    def _clean_micro_cache():
        r = get_redis_interface("CACHE")
        keys = r.keys(":1:search_results_cache_test:*")
        if keys:
            r.delete(*keys)

    async def _test_article_count(self, params, expected_count, field_name):
        r = await self.async_client.get("/", params)
        tree = html.fromstring(r.content.decode())
        got = len(tree.xpath("//article"))
        self.assertEqual(
            got,
            expected_count,
            msg=f"Did not get the right number of search results in Frontend with {field_name} "
            "filter applied.\n"
            f"Expected: {expected_count}\n"
            f"     Got: {got}\n\n"
            f"Params were: {params}",
        )
        return r

    def _count_child_documents(
        self, article, html_content, expected_count, field_name
    ):
        tree = html.fromstring(html_content)
        article = tree.xpath("//article")[article]
        got = len(article.xpath(".//h4"))
        self.assertEqual(
            got,
            expected_count,
            msg=f"Did not get the right number of child documents {field_name}\n"
            f"Expected: {expected_count}\n"
            f"     Got: {got}\n\n",
        )

    def _compare_child_entry_date_filed(
        self, article, html_content, child_index, expected_date
    ):
        """Assert entry date filed in child results."""
        tree = html.fromstring(html_content)
        article = tree.xpath("//article")[article]
        col_md_offset_half_elements = article.xpath(
            ".//div[@class='bottom']//div[@class='col-md-offset-half']"
        )
        col_md_offset_half_elem = col_md_offset_half_elements[child_index]
        inline_element = col_md_offset_half_elem.xpath(
            ".//div[contains(@class, 'date-block')]"
        )[0]
        date = inline_element.xpath(".//time[@class='meta-data-value']")
        meta_data_value = date[0].text.strip()
        self.assertEqual(
            meta_data_value,
            expected_date,
            msg="Did not get the right expected entry date filed \n"
            f"Expected: {expected_date}\n"
            f"     Got: {meta_data_value}\n\n",
        )

    def _assert_results_header_content(self, html_content, expected_text):
        h2_element = html.fromstring(html_content).xpath(
            '//h2[@id="result-count"]'
        )
        h2_content = html.tostring(
            h2_element[0], method="text", encoding="unicode"
        ).replace("\xa0", " ")
        self.assertIn(
            expected_text,
            h2_content.strip(),
            msg=f"'{expected_text}' was not found within the results header.",
        )

    def _test_main_es_query(self, cd, parent_expected, field_name):
        search_query = DocketDocument.search()
        (s, child_docs_count_query, *_) = build_es_main_query(search_query, cd)
        hits, _, _, total_query_results, child_total = fetch_es_results(
            cd,
            s,
            child_docs_count_query,
            1,
        )
        self.assertEqual(
            total_query_results,
            parent_expected,
            msg=f"Did not get the right number of parent documents {field_name}\n"
            f"Expected: {parent_expected}\n"
            f"     Got: {total_query_results}\n\n",
        )
        return hits.to_dict()

    def _compare_response_child_value(
        self,
        response,
        parent_index,
        child_index,
        expected_value,
        field_name,
    ):
        self.assertEqual(
            expected_value,
            response["hits"]["hits"][parent_index]["inner_hits"][
                "filter_query_inner_recap_document"
            ]["hits"]["hits"][child_index]["_source"][field_name],
            msg=f"Did not get the right {field_name} value.",
        )

    def _count_child_documents_dict(
        self, hit, response, expected_count, field_name
    ):
        got = len(
            response["hits"]["hits"][hit]["inner_hits"][
                "filter_query_inner_recap_document"
            ]["hits"]["hits"]
        )
        self.assertEqual(
            expected_count,
            got,
            msg=f"Did not get the right number of child documents {field_name}\n"
            f"Expected: {expected_count}\n"
            f"     Got: {got}\n\n",
        )

    @staticmethod
    def _parse_initial_document_button(response):
        """Parse the initial document button within the HTML response."""
        tree = html.fromstring(response.content.decode())
        try:
            initial_document = tree.xpath(
                "//a[contains(@class, 'initial-document')]"
            )[0]
        except IndexError:
            return None, None
        return (
            initial_document.get("href"),
            initial_document.text_content().strip(),
        )

    def test_has_child_text_queries(self) -> None:
        """Test has_child text queries."""
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Discharging Debtor",
        }
        response = self._test_main_es_query(cd, 1, "q")
        self.assertEqual(
            1,
            len(
                response["hits"]["hits"][0]["inner_hits"][
                    "filter_query_inner_recap_document"
                ]["hits"]["hits"]
            ),
        )

        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Document attachment",
        }
        response = self._test_main_es_query(cd, 1, "q")
        self.assertEqual(
            1,
            len(
                response["hits"]["hits"][0]["inner_hits"][
                    "filter_query_inner_recap_document"
                ]["hits"]["hits"]
            ),
        )
        self.assertEqual(
            "Document attachment",
            response["hits"]["hits"][0]["inner_hits"][
                "filter_query_inner_recap_document"
            ]["hits"]["hits"][0]["_source"]["short_description"],
        )

        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Maecenas nunc justo",
        }
        response = self._test_main_es_query(cd, 1, "q")
        self.assertEqual(
            1,
            len(
                response["hits"]["hits"][0]["inner_hits"][
                    "filter_query_inner_recap_document"
                ]["hits"]["hits"]
            ),
        )

    def test_child_and_parent_filter_queries(self) -> None:
        """Test has_child filters method."""
        # Filter by parent field, court.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "court": "ca1",
        }
        r = self._test_main_es_query(cd, 1, "court")
        self._count_child_documents_dict(0, r, 1, "court filter")

        # Filter by parent field, caseName
        cd = {"type": SEARCH_TYPES.RECAP, "case_name": "SUBPOENAS SERVED ON"}

        r = self._test_main_es_query(cd, 1, "caseName")
        self._count_child_documents_dict(0, r, 2, "caseName filter")

        # Filter by child field, description
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "description": "Amicus Curiae Lorem",
        }
        r = self._test_main_es_query(cd, 1, "description")
        self._count_child_documents_dict(0, r, 2, "description filter")

        # Filter by child field, description
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "document_number": 3,
        }
        r = self._test_main_es_query(cd, 1, "document_number")
        self._count_child_documents_dict(0, r, 1, "document_number filter")

        # Combine child filters
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "description": "Amicus Curiae Lorem",
            "available_only": True,
        }
        r = self._test_main_es_query(cd, 1, "description +  available_only")
        self._count_child_documents_dict(
            0, r, 1, "description +  available_only"
        )

        # Combine parent-child filters
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "attachment_number": 2,
        }
        r = self._test_main_es_query(
            cd, 1, "docket_number + attachment_number"
        )
        self._count_child_documents_dict(
            0, r, 1, "docket_number + attachment_number"
        )

        # Combine parent filter and query.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "q": "Document attachment",
        }
        r = self._test_main_es_query(cd, 1, "q")
        self._count_child_documents_dict(
            0, r, 1, "docket_number + Document attachment"
        )

    async def test_recap_dockets_search_type(self) -> None:
        """Confirm dockets search type works properly."""
        # Perform a RECAP search type.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Amicus Curiae Lorem"}
        # Frontend
        r = await self._test_article_count(params, 1, "text query description")
        # Two child documents are shown.
        self._count_child_documents(
            0, r.content.decode(), 2, "text query description"
        )
        # No View Additional Results button is shown.
        self.assertNotIn("View Additional Results for", r.content.decode())

        # Perform the same query with DOCKETS search type.
        params["type"] = SEARCH_TYPES.DOCKETS
        # Frontend
        r = await self._test_article_count(params, 1, "text query description")
        # Only 1 child document is shown.
        self._count_child_documents(
            0, r.content.decode(), 1, "text query description"
        )
        # The View Additional Results button is shown.
        self.assertIn("View Additional Results for", r.content.decode())

    def test_frontend_docket_and_docket_entries_count(self) -> None:
        """Assert RECAP search results counts in the fronted.

        Below and above the estimation threshold.
        """
        # Perform a RECAP match all search.
        params = {"type": SEARCH_TYPES.RECAP}
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 2, "match all query"
        )
        counts_text = self._get_frontend_counts_text(r)
        # 2 cases and 3 Docket entries in counts are returned
        self.assertIn("2 Cases and 3 Docket Entries", counts_text)

        with self.captureOnCommitCallbacks(execute=True):
            # Confirm an empty docket is shown in a match_all query.
            empty_docket = DocketFactory(
                court=self.court,
                case_name="America vs Ipsum",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="1:21-bk-1235",
                source=Docket.RECAP,
            )

        r = async_to_sync(self._test_article_count)(
            params, 3, "match all query"
        )
        counts_text = self._get_frontend_counts_text(r)
        # 3 cases and 3 Docket entries in counts are returned
        self.assertIn("3 Cases and 3 Docket Entries", counts_text)

        # Assert estimated counts above the threshold.
        with mock.patch(
            "cl.lib.elasticsearch_utils.simplify_estimated_count",
            return_value=simplify_estimated_count(
                compute_lowest_possible_estimate(
                    settings.ELASTICSEARCH_CARDINALITY_PRECISION
                )
            ),
        ):
            r = async_to_sync(self.async_client.get)("/", params)
        counts_text = self._get_frontend_counts_text(r)
        self.assertIn(
            "About 1,800 Cases and 1,800 Docket Entries", counts_text
        )
        with self.captureOnCommitCallbacks(execute=True):
            empty_docket.delete()

    def test_sorting(self) -> None:
        """Can we do sorting on various fields?"""
        sort_fields = [
            "score desc",
            "dateFiled desc",
            "dateFiled asc",
            "random_123 desc",
        ]
        for sort_field in sort_fields:
            r = self.client.get(
                "/", {"type": SEARCH_TYPES.RECAP, "order_by": sort_field}
            )
            self.assertNotIn(
                "an error",
                r.content.decode().lower(),
                msg=f"Got an error when doing a judge search ordered by {sort_field}",
            )

    async def test_phrase_plus_conjunction_search(self) -> None:
        """Confirm phrase + conjunction search works properly."""
        params = {
            "q": "",
            "description": '"leave to file" AND amicus',
            "type": SEARCH_TYPES.RECAP,
        }
        r = await self.async_client.get(
            reverse("show_results"),
            params,
        )
        self.assertIn("2 Cases", r.content.decode())
        self.assertIn("SUBPOENAS SERVED ON", r.content.decode())

        params["description"] = '"leave to file" amicus'
        r = await self.async_client.get(
            reverse("show_results"),
            params,
        )
        self.assertIn("2 Cases", r.content.decode())
        self.assertIn("SUBPOENAS SERVED ON", r.content.decode())

        params["description"] = '"leave to file" AND "amicus"'
        r = await self.async_client.get(
            reverse("show_results"),
            params,
        )
        self.assertIn("2 Cases", r.content.decode())
        self.assertIn("SUBPOENAS SERVED ON", r.content.decode())

        params["description"] = (
            '"leave to file" AND "amicus" "Discharging Debtor"'
        )
        r = await self.async_client.get(
            reverse("show_results"),
            params,
        )
        self.assertIn("1 Case", r.content.decode())
        self.assertIn("SUBPOENAS SERVED OFF", r.content.decode())

    async def test_issue_727_doc_att_numbers(self) -> None:
        """Can we send integers to the document number and attachment number fields?"""
        r = await self.async_client.get(
            reverse("show_results"),
            {"type": SEARCH_TYPES.RECAP, "document_number": "1"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        r = await self.async_client.get(
            reverse("show_results"),
            {"type": SEARCH_TYPES.RECAP, "attachment_number": "1"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_case_name_filter(self) -> None:
        """Confirm case_name filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "SUBPOENAS SERVED OFF",
        }

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "case_name")

    async def test_court_filter(self) -> None:
        """Confirm court filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "court": "canb"}

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "court")

    async def test_document_description_filter(self) -> None:
        """Confirm description filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "description": "MOTION for Leave to File Amicus Curiae Lorem",
        }

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "description")

    def test_docket_number_filter(self) -> None:
        """Confirm docket_number filter works properly."""
        # Regular docket_number filtering.
        params = {"type": SEARCH_TYPES.RECAP, "docket_number": "1:21-bk-1234"}

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        async_to_sync(self._test_article_count)(params, 1, "docket_number")

        # Filter by case by docket_number containing repeated numbers like: 1:21-bk-0021
        with self.captureOnCommitCallbacks(execute=True):
            entry = DocketEntryFactory(
                docket__docket_number="1:21-bk-0021",
                docket__court=self.court,
                docket__source=Docket.RECAP,
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem",
            )

        params = {"type": SEARCH_TYPES.RECAP, "docket_number": "1:21-bk-0021"}
        r = async_to_sync(self._test_article_count)(params, 1, "docket_number")
        self.assertIn("<mark>1:21-bk-0021</mark>", r.content.decode())

        # docket_number filter works properly combined with child document fields
        with self.captureOnCommitCallbacks(execute=True):
            RECAPDocumentFactory(
                docket_entry=entry,
                description="New File",
                document_number="1",
                is_available=False,
                page_count=5,
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-0021",
            "document_number": 1,
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "docket_number and document_number"
        )
        self.assertIn("<mark>1:21-bk-0021</mark>", r.content.decode())
        self.assertIn("New File", r.content.decode())

        # docket_number text query containing repeated numbers works properly
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "1:21-bk-0021",
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "docketNumber text query"
        )
        self.assertIn("<mark>1:21-bk-0021</mark>", r.content.decode())

        # Fielded query also works for numbers containing repeated numbers
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "docketNumber:1:21-bk-0021",
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "docketNumber fielded query"
        )
        self.assertIn("<mark>1:21-bk-0021</mark>", r.content.decode())

        # Remove factories to prevent affecting other tests.
        entry.docket.delete()

    async def test_attachment_number_filter(self) -> None:
        """Confirm attachment number filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "attachment_number": 2}

        # Frontend
        await self._test_article_count(params, 1, "attachment_number")

    async def test_assigned_to_judge_filter(self) -> None:
        """Confirm assigned_to filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "assigned_to": "Thalassa Miller"}

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "assigned_to")

    async def test_referred_to_judge_filter(self) -> None:
        """Confirm referred_to_judge filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "referred_to": "Persephone Sinclair",
        }

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "referred_to")

    async def test_nature_of_suit_filter(self) -> None:
        """Confirm nature_of_suit filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "nature_of_suit": "440"}

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "nature_of_suit")

    async def test_filed_after_filter(self) -> None:
        """Confirm filed_after filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "filed_after": "2016-08-16"}

        # Frontend
        await self._test_article_count(params, 1, "filed_after")

    async def test_filed_before_filter(self) -> None:
        """Confirm filed_before filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "filed_before": "2015-08-17"}

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "filed_before")

    async def test_entry_filed_after_filter(self) -> None:
        """Confirm entry_filed_after filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "entry_date_filed_after": "2015-08-19",
        }

        # Frontend
        r = await self._test_article_count(params, 1, "filed_after")
        self.assertIn(self.de.description, r.content.decode())

    async def test_entry_filed_before_filter(self) -> None:
        """Confirm entry_filed_before filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "entry_date_filed_before": "2014-07-05",
        }

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        r = await self._test_article_count(params, 1, "filed_before")
        self.assertIn(self.de_1.description, r.content.decode())

    async def test_document_number_filter(self) -> None:
        """Confirm document number filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "document_number": "3"}

        # Frontend
        await self._test_article_count(params, 1, "document_number")

    def test_available_only_field(self) -> None:
        """Confirm available only filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "available_only": True}

        # Frontend
        async_to_sync(self._test_article_count)(params, 1, "available_only")

        # Add docket with no document
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court,
                case_name="Reese Exploration v. Williams Natural Gas ",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="5:90-cv-04007",
                nature_of_suit="440",
                source=Docket.RECAP,
            )

        # perform the previous query and check we still get one result
        async_to_sync(self._test_article_count)(params, 1, "available_only")

        # perform a text query using the name of the new docket and the available_only filter
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Reese",
            "available_only": True,
        }
        async_to_sync(self._test_article_count)(params, 0, "available_only")

        # add a document that is not available to the new docket
        with self.captureOnCommitCallbacks(execute=True):
            entry = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem",
            )
            recap_document = RECAPDocumentFactory(
                docket_entry=entry,
                description="New File",
                document_number="1",
                is_available=False,
                page_count=5,
            )

        # Query all documents but only show results with PDFs
        params = {"type": SEARCH_TYPES.RECAP, "available_only": True}
        async_to_sync(self._test_article_count)(params, 1, "available_only")

        # Repeat the text query using the name of the new docket
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Reese",
            "available_only": True,
        }
        async_to_sync(self._test_article_count)(params, 0, "available_only")

        # Update the status of the document to reflect it's available
        with self.captureOnCommitCallbacks(execute=True):
            recap_document.is_available = True
            recap_document.save()

        # Query all documents but only show results with PDFs
        params = {"type": SEARCH_TYPES.RECAP, "available_only": True}
        async_to_sync(self._test_article_count)(params, 2, "available_only")

        # Repeat text search, 1 result expected since the doc is available now
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Reese",
            "available_only": True,
        }
        async_to_sync(self._test_article_count)(params, 1, "available_only")

        with self.captureOnCommitCallbacks(execute=True):
            docket.delete()

    def test_show_documents_when_combining_the_is_available_filter(self):
        """Confirm documents are being shown properly when using the is_available filter."""
        # Add docket with available documents
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court,
                case_name="NYU Hospitals Center v. League of Voluntary Hospitals",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="1:17-cv-04465",
                nature_of_suit="440",
                source=Docket.RECAP,
            )
            e_1_d_1 = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="United Healthcare Workers East, League of Voluntary Hospitals and Homes of New York",
            )
            RECAPDocumentFactory(
                docket_entry=e_1_d_1,
                document_number="1",
                is_available=True,
                page_count=5,
            )
            e_2_d_1 = DocketEntryFactory(
                docket=docket,
                entry_number=2,
                date_filed=datetime.date(2015, 8, 19),
                description="Not available document for the League of Voluntary Hospitals and Homes of New York",
            )
            RECAPDocumentFactory(
                docket_entry=e_2_d_1,
                document_number="2",
                is_available=False,
                page_count=5,
            )

            docket_2 = DocketFactory(
                court=self.court,
                case_name="Eaton Vance AZ Muni v. National Voluntary",
                docket_number="1:17-cv-04465",
                source=Docket.RECAP,
            )
            e_28_d_2 = DocketEntryFactory(
                docket=docket_2,
                entry_number=28,
                description="ORDER granting 27 Motion to Continue",
            )
            RECAPDocumentFactory(
                docket_entry=e_28_d_2,
                document_number="28",
                is_available=False,
                page_count=5,
            )
            e_29_d_2 = DocketEntryFactory(
                docket=docket_2,
                entry_number=29,
                description="ORDER granting 23 Motion for More Definite Statement. Signed by Judge Mary H Murguia",
            )
            RECAPDocumentFactory(
                docket_entry=e_29_d_2,
                document_number="29",
                is_available=True,
            )

            docket_3 = DocketFactory(
                court=self.court,
                case_name="Kathleen B. Thomas",
                docket_number="1:17-cv-04465",
                source=Docket.RECAP,
            )
            e_14_d_3 = DocketEntryFactory(
                docket=docket_3,
                entry_number=14,
                description="Petition Completed March 29, 2019 Filed by Debtor Kathleen B. Thomas",
            )
            RECAPDocumentFactory(
                docket_entry=e_14_d_3,
                document_number="14",
                is_available=False,
            )
            e_27_d_3 = DocketEntryFactory(
                docket=docket_3,
                entry_number=27,
                description="Financial Management Course Certificate Filed by Debtor Kathleen B. Thomas",
            )
            RECAPDocumentFactory(
                docket_entry=e_27_d_3,
                document_number="27",
                is_available=True,
            )

        # Query all documents with the word "Voluntary" in the case name and only show results with PDFs
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Voluntary",
            "available_only": True,
        }
        r = async_to_sync(self._test_article_count)(
            params, 2, "case_name + available_only"
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertNotIn("Document #28", r.content.decode())
        self.assertIn("Document #29", r.content.decode())

        # Query all documents with the word "Kathleen" in the description and only show results with PDFs
        params = {
            "type": SEARCH_TYPES.RECAP,
            "description": "Kathleen",
            "available_only": True,
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "description + available_only"
        )
        self.assertIn("Document #27", r.content.decode())
        self.assertNotIn("Document #14", r.content.decode())

        # Query all documents with the word "Voluntary" in the description and case name
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Voluntary",
            "description": "Voluntary",
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "case_name + description + available_only"
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertIn("Document #2", r.content.decode())

        # Query all documents with the word "Voluntary" in the description and case name and only show results with PDFs
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Voluntary",
            "description": "Voluntary",
            "available_only": True,
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "case_name + description + available_only"
        )
        self.assertIn("Document #1", r.content.decode())

        # test the combination of the text query and the available_only filter
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Voluntary Hospitals"',
            "available_only": True,
        }
        r = async_to_sync(self._test_article_count)(
            params, 1, "case_name + available_only"
        )
        self.assertIn("Document #1", r.content.decode())

        with self.captureOnCommitCallbacks(execute=True):
            docket.delete()
            docket_2.delete()
            docket_3.delete()

    def test_filter_docket_with_no_documents(self) -> None:
        """Confirm we can filter dockets with no documents."""
        # Add dockets with no documents
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court,
                case_name="Ready Mix Hampton",
                date_filed=datetime.date(2021, 8, 16),
                source=Docket.RECAP,
            )
            BankruptcyInformationFactory(docket=docket, chapter="7")

            docket_2 = DocketFactory(
                court=self.court,
                case_name="Ready Mix Hampton",
                date_filed=datetime.date(2021, 8, 16),
                source=Docket.RECAP,
            )
            BankruptcyInformationFactory(docket=docket_2, chapter="8")

        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "chapter:7",
            "court": f"{self.court.pk} innb",
            "case_name": "ready mix",
            "filed_after": datetime.date(2020, 1, 1),
        }
        async_to_sync(self._test_article_count)(
            cd, 1, "court + case_name + filed_after + query_string"
        )
        with self.captureOnCommitCallbacks(execute=True):
            docket.delete()
            docket_2.delete()

    def test_cause_filter(self) -> None:
        """Confirm cause filter works properly."""
        # Confirm parties extracted from case_name are available in filters.
        with self.captureOnCommitCallbacks(execute=True):
            d = DocketFactory(
                court=self.court,
                docket_number="23-cv-12335",
                case_name="Lockhart v. Gainwell Technologies LLC",
                cause="31:3730 Qui Tam False Claims Act",
                source=Docket.RECAP,
            )
            d_2 = DocketFactory(
                court=self.court,
                docket_number="22-cv-00526",
                case_name="Schermerhorn v. Quality Enterprises USA, Inc.",
                cause="31:3730 Qui Tam False Claims Act",
                source=Docket.RECAP,
            )

        cause_str = "31:3730 Qui Tam False Claims Act"
        params = {
            "type": SEARCH_TYPES.RECAP,
            # Do it in main query box
            "q": f'cause:"{cause_str}"',
        }
        async_to_sync(self._test_article_count)(
            params, 2, "faceted_cause_query_string"
        )
        params = {
            "type": SEARCH_TYPES.RECAP,
            # Do it in the cause field as a phrase
            "cause": f'"{cause_str}"',
        }
        async_to_sync(self._test_article_count)(params, 2, "cause_filter")

        with self.captureOnCommitCallbacks(execute=True):
            d.delete()
            d_2.delete()

    def test_party_name_filter(self) -> None:
        """Confirm party_name filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "Defendant Jane Roe",
        }

        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        async_to_sync(self._test_article_count)(params, 1, "party_name")

        # Confirm parties extracted from case_name are available in filters.
        with self.captureOnCommitCallbacks(execute=True):
            d = DocketFactory(
                court=self.court,
                pacer_case_id="345784",
                docket_number="12-cv-03345",
                case_name="John Smith v. Bank of America",
                source=Docket.RECAP,
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "John Smith",
        }
        async_to_sync(self._test_article_count)(params, 1, "party_name")
        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "Bank of America",
        }
        async_to_sync(self._test_article_count)(params, 1, "party_name")
        d.delete()

    def test_party_name_and_children_filter(self) -> None:
        """Confirm dockets with children are shown when using the party filter."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court,
                case_name="America v. Lorem",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="1:17-cv-04465",
                nature_of_suit="440",
                source=Docket.RECAP,
            )
            e_1_d_1 = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="COMPLAINT against NYU Hospitals Center, Tisch Hospital",
            )
            firm = AttorneyOrganizationFactory(
                name="Lawyers LLP", lookup_key="6201in816"
            )
            attorney = AttorneyFactory(
                name="Harris Martin",
                organizations=[firm],
                docket=docket,
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Bill Lorem",
                    docket=docket,
                    attorneys=[attorney],
                ),
                docket=docket,
            )

            RECAPDocumentFactory(
                docket_entry=e_1_d_1,
                document_number="1",
                is_available=True,
                page_count=5,
            )
            e_2_d_1 = DocketEntryFactory(
                docket=docket,
                entry_number=2,
                date_filed=datetime.date(2015, 8, 19),
                description="Not available document for Mott v. NYU Hospitals Center",
            )
            RECAPDocumentFactory(
                docket_entry=e_2_d_1,
                document_number="2",
                is_available=False,
                page_count=5,
            )

            docket_2 = DocketFactory(
                case_name="America v. Lorem",
                court=self.court,
                docket_number="3:98-ms-148395",
                source=Docket.RECAP,
            )
            firm_2 = AttorneyOrganizationFactory(
                name="America LLP", lookup_key="4421in816"
            )
            attorney_2 = AttorneyFactory(
                name="Harris Martin",
                organizations=[firm_2],
                docket=docket_2,
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Bill Lorem",
                    docket=docket_2,
                    attorneys=[attorney_2],
                ),
                docket=docket_2,
            )
            d3 = DocketEntryFactory(
                docket=docket_2,
                entry_number=3,
                date_filed=datetime.date(2015, 8, 19),
                description="COMPLAINT against NYU Hospitals Center, Tisch Hospital",
            )
            RECAPDocumentFactory(
                docket_entry=d3,
                document_number="3",
                is_available=True,
                page_count=5,
                description="Ut lobortis urna at condimentum lacinia",
            )
            docket_3 = DocketFactory(
                case_name="America v. Lorem",
                court=self.court,
                docket_number="1:56-ms-1000",
                source=Docket.RECAP,
            )
            firm_3 = AttorneyOrganizationFactory(
                name="America LLP", lookup_key="4421in818"
            )
            attorney_3 = AttorneyFactory(
                name="Harris Martin",
                organizations=[firm_3],
                docket=docket_3,
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Other Party",
                    docket=docket_3,
                    attorneys=[attorney_3],
                ),
                docket=docket_3,
            )
            d4 = DocketEntryFactory(
                docket=docket_3,
                entry_number=4,
                date_filed=datetime.date(2015, 8, 19),
                description="COMPLAINT against Lorem",
            )
            RECAPDocumentFactory(
                docket_entry=d4,
                document_number="4",
                is_available=True,
                page_count=5,
                description="Ut lobortis urna at condimentum lacinia",
            )
            RECAPDocumentFactory(
                docket_entry=d4,
                document_number="5",
                is_available=False,
                page_count=5,
                description="Suspendisse bibendum eu",
            )

            empty_docket = DocketFactory(
                court=self.court,
                case_name="California v. America",
                date_filed=datetime.date(2010, 8, 16),
                docket_number="1:19-cv-04400",
                source=Docket.RECAP,
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Bill Lorem",
                    docket=empty_docket,
                    attorneys=[attorney],
                ),
                docket=empty_docket,
            )

        ## The party filter does not match any documents for the given search criteria
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "hospital",
            "description": "center",
            "party_name": "Frank Paul Sabatini",
        }
        # 0 result expected. The party_name doesn't match any case.
        async_to_sync(self._test_article_count)(
            params, 0, "text query + description + party_name"
        )

        ## The party filter can constrain the results returned, along with a parent filter.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "court": "canb ca1",
            "party_name": "Defendant Jane Roe",
        }
        # 1 result expected. The party_name field match one case with two RDs.
        r = async_to_sync(self._test_article_count)(
            params, 1, "court + party_name"
        )
        self._count_child_documents(
            0, r.content.decode(), 2, "court + party_name"
        )
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "2 Docket Entries"
        )

        ## The party filter can constrain the results returned, along with
        # case_name filter.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": '"America"',
            "party_name": "Bill Lorem",
        }
        # 3 results expected. It matches 2 cases: one with 2 RDs and one with 1
        # and 1 empty docket.
        r = async_to_sync(self._test_article_count)(
            params, 3, "case_name + party_name"
        )
        self._count_child_documents(
            0, r.content.decode(), 2, "case_name + party_name"
        )
        self._count_child_documents(
            1, r.content.decode(), 1, "case_name + party_name"
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertIn("Document #2", r.content.decode())
        self.assertIn("Document #3", r.content.decode())
        self.assertIn(docket.docket_number, r.content.decode())
        self.assertIn(docket_2.docket_number, r.content.decode())
        self.assertIn(empty_docket.docket_number, r.content.decode())
        self._assert_results_header_content(r.content.decode(), "3 Cases")
        self._assert_results_header_content(
            r.content.decode(), "3 Docket Entries"
        )

        ## The party filter can constrain the results returned, along with
        # parent and child filters. The empty docket is excluded from results.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "America",
            "party_name": "Bill Lorem",
            "available_only": True,
        }
        # 2 results expected. It matches 2 cases each with 1 RD
        r = async_to_sync(self._test_article_count)(
            params, 2, "case_name + party_name + available_only "
        )
        self._count_child_documents(
            0, r.content.decode(), 1, "case_name + party_name +available_only"
        )
        self._count_child_documents(
            1, r.content.decode(), 1, "case_name + party_name +available_only"
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertIn("Document #3", r.content.decode())
        self.assertIn(docket.docket_number, r.content.decode())
        self.assertIn(docket_2.docket_number, r.content.decode())
        self._assert_results_header_content(r.content.decode(), "2 Cases")
        self._assert_results_header_content(
            r.content.decode(), "2 Docket Entries"
        )

        ## The party filter can constrain the results returned, along with
        # query string and child filters.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "against",
            "description": "COMPLAINT",
            "available_only": True,
            "party_name": "Other Party",
        }
        # 1 result expected. It matches 1 case with one RD.
        r = async_to_sync(self._test_article_count)(
            params, 1, "text query + description + party_name"
        )
        self._count_child_documents(
            0, r.content.decode(), 1, "text query + description + party_name"
        )
        self.assertIn("Document #4", r.content.decode())
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "1 Docket Entry"
        )

        ## The attorney filter can constrain the results returned, along with
        # child filters.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "Bill Lorem",
            "document_number": 3,
        }
        # 1 result expected. It matches only one RD.
        r = async_to_sync(self._test_article_count)(
            params, 1, "case_name + description + atty_name + document_number"
        )
        self._count_child_documents(
            0,
            r.content.decode(),
            1,
            "case_name + description + atty_name + document_number",
        )
        self.assertIn("Document #3", r.content.decode())
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "1 Docket Entry"
        )

        ## The party_name and attorney filter can constrain the results
        # returned, along with parent and child filters.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": '"America v. Lorem"',
            "description": "COMPLAINT against",
            "party_name": "Bill Lorem",
            "atty_name": "Harris Martin",
        }
        # 2 results expected. Each of them with one RD.
        r = async_to_sync(self._test_article_count)(
            params, 2, "case_name + description + party_name + atty_name"
        )
        self._count_child_documents(
            0,
            r.content.decode(),
            1,
            "case_name + description + party_name + atty_name",
        )
        self._count_child_documents(
            1,
            r.content.decode(),
            1,
            "case_name + description + party_name + atty_name",
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertIn("Document #3", r.content.decode())
        self._assert_results_header_content(r.content.decode(), "2 Cases")
        self._assert_results_header_content(
            r.content.decode(), "2 Docket Entries"
        )

        ## The party_name and attorney filter can constrain the results
        # returned, along with string query.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "America",
            "party_name": "Bill Lorem",
            "atty_name": "Harris Martin",
        }
        # It matches 3 cases: one with 2 RDs and one with 1 and an empty docket
        r = async_to_sync(self._test_article_count)(
            params, 3, "text query + party_name + attorney"
        )
        self._count_child_documents(
            0, r.content.decode(), 2, "text query + party_name + attorney"
        )
        self._count_child_documents(
            1, r.content.decode(), 1, "text query + party_name + attorney"
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertIn("Document #2", r.content.decode())
        self.assertIn("Document #3", r.content.decode())
        self.assertIn(docket.docket_number, r.content.decode())
        self.assertIn(docket_2.docket_number, r.content.decode())
        self.assertIn(empty_docket.docket_number, r.content.decode())
        self._assert_results_header_content(r.content.decode(), "3 Cases")
        self._assert_results_header_content(
            r.content.decode(), "3 Docket Entries"
        )

        ## To search for a docket without filings by parties, it is possible to
        # use the Advanced Search syntax and combine docket-level fields.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "party:(Bill Lorem) AND attorney:(Harris Martin)",
            "case_name": "California",
        }
        # It matches 1 case without filings.
        r = async_to_sync(self._test_article_count)(
            params, 1, "text query + case_name"
        )
        self.assertIn(empty_docket.docket_number, r.content.decode())

        ## The attorney filter can constrain the results returned at document
        # level, along with string query, parent and child filters.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Ut lobortis urna",
            "case_name": '"America v. Lorem"',
            "description": "COMPLAINT against",
            "party_name": "Other Party",
        }
        # It matches 1 cases with one RD.
        r = async_to_sync(self._test_article_count)(
            params, 1, "text query + case_name + description + party_name"
        )
        self._count_child_documents(
            0,
            r.content.decode(),
            1,
            "text query + case_name + description + party_name",
        )
        self.assertIn("Document #4", r.content.decode())
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "1 Docket Entry"
        )

        ## Only filter by party and attorney. It returns the cases that match
        # the filters and all their RDs (max 5 per case).
        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "Bill Lorem",
            "atty_name": "Harris Martin",
        }
        # It matches 3 cases. One with 2 RDs, one with 1 and one without RDs
        r = async_to_sync(self._test_article_count)(
            params, 3, "party_name + attorney"
        )
        self._count_child_documents(
            0, r.content.decode(), 2, "party_name + attorney"
        )
        self._count_child_documents(
            1, r.content.decode(), 1, "party_name + attorney"
        )
        self.assertIn("Document #1", r.content.decode())
        self.assertIn("Document #2", r.content.decode())
        self.assertIn("Document #3", r.content.decode())

        self.assertIn(docket.docket_number, r.content.decode())
        self.assertIn(docket_2.docket_number, r.content.decode())
        self.assertIn(empty_docket.docket_number, r.content.decode())
        self._assert_results_header_content(r.content.decode(), "3 Cases")
        self._assert_results_header_content(
            r.content.decode(), "3 Docket Entries"
        )

        with self.captureOnCommitCallbacks(execute=True):
            docket.delete()
            docket_2.delete()
            docket_3.delete()
            empty_docket.delete()

    async def test_atty_name_filter(self) -> None:
        """Confirm atty_name filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "atty_name": "Debbie Russell"}

        # Frontend, 2 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "atty_name")

    async def test_combine_filters(self) -> None:
        """Confirm that combining filters works properly."""
        # Get results for a broad filter
        params = {"type": SEARCH_TYPES.RECAP, "case_name": "SUBPOENAS SERVED"}

        # Frontend, 2 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 2, "case_name")

        # Constraint results by adding document number filter.
        params["docket_number"] = "12-1235"
        # Frontend, 1 result expected since RECAPDocuments are grouped by case
        await self._test_article_count(params, 1, "case_name + docket_number")

        # Filter at document level.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "available_only": True,
        }
        # Frontend
        await self._test_article_count(
            params, 1, "docket_number + available_only"
        )

        # Combine query and filter.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "available_only": True,
            "q": "Amicus Curiae Lorem",
        }
        # Frontend
        r = await self._test_article_count(params, 1, "filter + text query")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "child filter + text query"
        )

    @override_settings(VIEW_MORE_CHILD_HITS=6, RECAP_CHILD_HITS_PER_RESULT=5)
    def test_docket_child_documents(self) -> None:
        """Confirm results contain the right number of child documents."""
        # Get results for a broad filter
        with self.captureOnCommitCallbacks(execute=True):
            rd_1 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="2",
                is_available=True,
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="3",
                is_available=True,
            )
            rd_3 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="4",
                is_available=True,
            )
            rd_4 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="5",
                is_available=False,
            )
            rd_5 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="6",
                is_available=False,
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "q": "SUBPOENAS SERVED ON",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(params, 1, "docket_number")
        # Count child documents under docket.
        self._count_child_documents(0, r.content.decode(), 5, "docket_number")

        # Confirm view additional results button is shown and link params are correct.
        self.assertIn("View Additional Results for", r.content.decode())
        tree = html.fromstring(r.content.decode())
        docket_id_link = tree.xpath(
            '//a[@class="btn-default btn view-additional-results"]/@href'
        )[0]
        decoded_url = urllib.parse.unquote(docket_id_link)
        self.assertIn(
            f"(SUBPOENAS+SERVED+ON)+AND+docket_id:{self.de.docket_id}",
            decoded_url,
        )
        self.assertIn("docket_number=1:21-bk-1234", decoded_url)

        # View additional results:
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"docket_id:{self.de.docket.id}",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(params, 1, "docket_number")
        # Count child documents under docket.
        self._count_child_documents(0, r.content.decode(), 6, "docket_number")
        # The "See full docket for details" button is shown if the case has
        # more entries than VIEW_MORE_CHILD_HITS.
        self.assertIn("See full docket for details", r.content.decode())
        self.assertNotIn("View Additional Results for", r.content.decode())

        # Constraint filter:
        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "available_only": True,
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 1, "docket_number + available_only"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 4, "docket_number + available_only"
        )
        # Confirm view additional results button is not shown.
        self.assertNotIn(
            "View Additional Results for this Case", r.content.decode()
        )

        # Remove 1 RECAPDocument to ensure the docket does not contain more than
        # VIEW_MORE_CHILD_HITS entries.
        with self.captureOnCommitCallbacks(execute=True):
            rd_1.delete()
        # View additional results query:
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"docket_id:{self.de.docket.id}",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(params, 1, "docket_number")
        # Count child documents under docket.
        self._count_child_documents(0, r.content.decode(), 6, "docket_number")
        # The "See full docket for details" button is not shown because the case
        # does not contain more than VIEW_MORE_CHILD_HITS entries.
        self.assertNotIn("See full docket for details", r.content.decode())
        self.assertNotIn("View Additional Results for", r.content.decode())

        with self.captureOnCommitCallbacks(execute=True):
            rd_2.delete()
            rd_3.delete()
            rd_4.delete()
            rd_5.delete()

    async def test_advanced_queries(self) -> None:
        """Confirm advance queries works properly."""
        # Advanced query string, firm
        params = {"type": SEARCH_TYPES.RECAP, "q": "firm:(Associates LLP)"}

        # Frontend
        r = await self._test_article_count(params, 1, "advance firm")
        # No child documents in this query since parties are only indexed
        # at Docket level.
        self._count_child_documents(0, r.content.decode(), 0, "advance firm")

        # Advanced query string, pacer_case_id
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"pacer_case_id:{self.de_1.docket.pacer_case_id}",
        }
        # Frontend
        r = await self._test_article_count(params, 1, "pacer_case_id")
        # 1 Child document matched.
        self._count_child_documents(0, r.content.decode(), 1, "pacer_case_id")

        # Advanced query string, page_count OR document_type
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "page_count:5 OR document_type:Attachment",
        }

        # Frontend
        r = await self._test_article_count(
            params, 1, "page_count OR document_type"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "page_count OR document_type"
        )

        # Advanced query string, entry_date_filed NOT document_type
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "entry_date_filed:[2015-08-18T00:00:00Z TO 2015-08-20T00:00:00Z] NOT document_type:Attachment",
        }

        # Frontend
        r = await self._test_article_count(
            params, 1, "page_count OR document_type"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "page_count OR document_type"
        )

        # Advanced query string, "SUBPOENAS SERVED" NOT "OFF"
        params = {"type": SEARCH_TYPES.RECAP, "q": "SUBPOENAS SERVED NOT OFF"}

        # Frontend
        r = await self._test_article_count(
            params, 1, '"SUBPOENAS SERVED" NOT "OFF"'
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, '"SUBPOENAS SERVED" NOT "OFF"'
        )

        # Advanced query string, pacer_doc_id
        params = {"type": SEARCH_TYPES.RECAP, "q": "pacer_doc_id:018036652436"}

        # Frontend
        r = await self._test_article_count(params, 1, '"pacer_doc_id"')
        # Count child documents under docket.
        self._count_child_documents(0, r.content.decode(), 1, '"pacer_doc_id"')

        # Advanced query string, entry_number
        params = {"type": SEARCH_TYPES.RECAP, "q": "entry_number:1"}

        # Frontend
        r = await self._test_article_count(params, 1, '"pacer_doc_id"')
        # Count child documents under docket.
        self._count_child_documents(0, r.content.decode(), 2, '"entry_number"')

    def test_advanced_query_cites(self) -> None:
        """Confirm cites advance query works properly."""
        # Advanced query string, cites
        # Frontend
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"cites:({self.opinion.pk})",
        }

        r = async_to_sync(self._test_article_count)(params, 1, "cites")
        # Count child documents under docket.

        self._count_child_documents(0, r.content.decode(), 1, '"cites"')

        # Add a new OpinionsCitedByRECAPDocument
        with self.captureOnCommitCallbacks(execute=True):
            opinion_2 = OpinionWithParentsFactory()
            OpinionsCitedByRECAPDocument.objects.bulk_create(
                [
                    OpinionsCitedByRECAPDocument(
                        citing_document=self.rd_att,
                        cited_opinion=opinion_2,
                        depth=1,
                    )
                ]
            )
            # Update changes in ES using index_related_cites_fields
            index_related_cites_fields.delay(
                OpinionsCitedByRECAPDocument.__name__, self.rd_att.pk
            )
        # Frontend
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"cites:({opinion_2.pk} OR {self.opinion.pk})",
        }
        r = async_to_sync(self._test_article_count)(params, 1, "cites")
        # Count child documents under docket.
        self._count_child_documents(0, r.content.decode(), 2, '"cites"')
        with self.captureOnCommitCallbacks(execute=True):
            opinion_2.cluster.docket.delete()

    async def test_text_queries(self) -> None:
        """Confirm text queries works properly."""
        # Text query case name.
        params = {"type": SEARCH_TYPES.RECAP, "q": "SUBPOENAS SERVED OFF"}

        # Frontend
        r = await self._test_article_count(params, 1, "text query case name")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "text query case name"
        )

        # Text query description.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Amicus Curiae Lorem"}

        # Frontend
        r = await self._test_article_count(params, 1, "text query description")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "text query description"
        )

        # Text query text.
        params = {"type": SEARCH_TYPES.RECAP, "q": "PACER Document Franklin"}

        # Frontend
        r = await self._test_article_count(params, 1, "text query text")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "text query text"
        )

        # Text query text judge.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Thalassa Miller"}

        # Frontend
        r = await self._test_article_count(params, 1, "text query judge")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "text query judge"
        )

    @override_settings(NO_MATCH_HL_SIZE=50)
    async def test_results_highlights(self) -> None:
        """Confirm highlights are shown properly."""
        # Highlight case name.
        params = {"type": SEARCH_TYPES.RECAP, "q": "SUBPOENAS SERVED OFF"}

        r = await self._test_article_count(params, 1, "highlights case name")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "highlights case name"
        )

        self.assertIn("<mark>SUBPOENAS SERVED OFF</mark>", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>SUBPOENAS SERVED OFF</mark>"), 1
        )

        # Confirm we can limit the length of the plain_text snippet using the
        # NO_MATCH_HL_SIZE setting.
        tree = html.fromstring(r.content.decode())
        plain_text = tree.xpath(
            '(//article)[1]/div[@class="bottom"]/div[@class="col-md-offset-half"]/p/text()'
        )
        # Clean the plain_text string.
        plain_text_string = plain_text[0].strip()
        cleaned_plain_text = re.sub(r"\s+", " ", plain_text_string)
        cleaned_plain_text = cleaned_plain_text.replace("…", "")
        # The actual no_match_size in this test using fvh is a bit longer due
        # to it includes an extra word.
        self.assertEqual(len(cleaned_plain_text), 58)

        # Confirm we can limit the length of the plain_text snippet using the
        # NO_MATCH_HL_SIZE setting on a match_all query.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "dateFiled desc",
        }

        r = await self._test_article_count(params, 2, "highlights case name")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "highlights case name"
        )
        self.assertIn("SUBPOENAS SERVED OFF", r.content.decode())
        tree = html.fromstring(r.content.decode())
        plain_text = tree.xpath(
            '(//article)[1]/div[@class="bottom"]/div[@class="col-md-offset-half"]/p/text()'
        )
        # Clean the plain_text string.
        plain_text_string = plain_text[0].strip()
        cleaned_plain_text = re.sub(r"\s+", " ", plain_text_string)
        cleaned_plain_text = cleaned_plain_text.replace("…", "")
        # The actual no_match_size in this test using fvh is a bit longer due
        # to it includes an extra word.
        self.assertEqual(len(cleaned_plain_text), 58)

        # Highlight assigned_to.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Thalassa Miller"}

        r = await self._test_article_count(params, 1, "highlights assigned_to")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "highlights case name"
        )

        self.assertIn("<mark>Thalassa Miller</mark>", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>Thalassa Miller</mark>"), 1
        )

        # Highlight referred_to.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Persephone Sinclair"}

        r = await self._test_article_count(params, 1, "highlights referred_to")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "highlights case name"
        )

        self.assertIn("<mark>Persephone Sinclair</mark>", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>Persephone Sinclair</mark>"), 1
        )

        # Highlight docketNumber.
        params = {"type": SEARCH_TYPES.RECAP, "q": "1:21-bk-1234"}

        r = await self._test_article_count(
            params, 1, "highlights docketNumber"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "highlights docketNumber"
        )

        self.assertIn("<mark>1:21-bk-1234", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>1:21-bk-1234</mark>"), 1
        )

        # Highlight description.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Discharging Debtor"}

        r = await self._test_article_count(params, 1, "highlights description")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "highlights description"
        )

        self.assertIn("<mark>Discharging Debtor</mark>", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>Discharging Debtor</mark>"), 1
        )
        # Highlight suitNature and text.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Lorem 440"}

        r = await self._test_article_count(params, 1, "highlights suitNature")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 2, "highlights suitNature"
        )
        self.assertIn("<mark>Lorem</mark>", r.content.decode())
        self.assertEqual(r.content.decode().count("<mark>Lorem</mark>"), 2)

        # Highlight plain_text exact snippet.
        params = {"type": SEARCH_TYPES.RECAP, "q": 'Maecenas nunc "justo"'}

        r = await self._test_article_count(params, 1, "highlights plain_text")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "highlights plain_text"
        )
        self.assertEqual(
            r.content.decode().count("<mark>Maecenas nunc</mark>"), 1
        )
        self.assertEqual(r.content.decode().count("<mark>justo</mark>"), 1)

        # Highlight plain_text snippet.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Mauris leo"}

        r = await self._test_article_count(params, 1, "highlights plain_text")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "highlights plain_text"
        )
        self.assertEqual(r.content.decode().count("<mark>Mauris</mark>"), 1)
        self.assertEqual(r.content.decode().count("<mark>leo</mark>"), 1)

        # Highlight short_description.
        params = {"type": SEARCH_TYPES.RECAP, "q": '"Document attachment"'}

        r = await self._test_article_count(params, 1, "short_description")
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "highlights plain_text"
        )
        self.assertEqual(
            r.content.decode().count("<mark>Document attachment</mark>"), 1
        )

        # Highlight filter: caseName
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "SUBPOENAS SERVED ON",
        }
        r = await self._test_article_count(params, 1, "highlights caseName")
        self.assertIn("<mark>SUBPOENAS</mark>", r.content.decode())
        self.assertIn("<mark>SERVED</mark>", r.content.decode())
        self.assertIn("<mark>ON</mark>", r.content.decode())

        # Highlight filter: description
        params = {
            "type": SEARCH_TYPES.RECAP,
            "description": "Amicus Curiae Lorem",
        }
        r = await self._test_article_count(params, 1, "highlights description")
        self.assertIn("<mark>Amicus</mark>", r.content.decode())
        self.assertEqual(r.content.decode().count("<mark>Amicus</mark>"), 2)

        # Highlight filter: docket number
        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
        }
        r = await self._test_article_count(
            params, 1, "highlights docket number"
        )
        self.assertIn("<mark>1:21-bk-1234", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>1:21-bk-1234</mark>"), 1
        )

        # Highlight filter: Nature of Suit
        params = {
            "type": SEARCH_TYPES.RECAP,
            "nature_of_suit": "440",
        }
        r = await self._test_article_count(
            params, 1, "highlights Nature of Suit"
        )
        self.assertIn("<mark>440</mark>", r.content.decode())

        # Highlight filter: Assigned to
        params = {"type": SEARCH_TYPES.RECAP, "assigned_to": "Thalassa Miller"}
        r = await self._test_article_count(
            params, 1, "highlights Nature of Suit"
        )
        self.assertIn("<mark>Thalassa</mark>", r.content.decode())
        self.assertIn("<mark>Miller</mark>", r.content.decode())

        # Highlight filter: Referred to
        params = {"type": SEARCH_TYPES.RECAP, "referred_to": "Persephone"}
        r = await self._test_article_count(params, 1, "highlights Referred to")
        self.assertIn("<mark>Persephone</mark>", r.content.decode())

        # Highlight filter + query
        params = {
            "type": SEARCH_TYPES.RECAP,
            "description": "Amicus Curiae Lorem",
            "q": "Document attachment",
        }
        r = await self._test_article_count(params, 1, "filter + query")
        self.assertIn("<mark>Amicus</mark>", r.content.decode())
        self.assertEqual(r.content.decode().count("<mark>Amicus</mark>"), 1)
        self.assertIn("<mark>Document attachment</mark>", r.content.decode())
        self.assertEqual(
            r.content.decode().count("<mark>Document attachment</mark>"), 1
        )

    @override_settings(NO_MATCH_HL_SIZE=50)
    def test_phrase_search_stemming(self) -> None:
        """Confirm stemming doesn't affect a phrase search."""
        with self.captureOnCommitCallbacks(execute=True):
            rd_1 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="10",
                is_available=False,
                plain_text="Lorem Dr. Israel also demonstrated a misunderstanding and misapplication of antitrust concepts Ipsum",
            )

        search_phrase = '"Dr. Israel also demonstrated a misunderstanding and misapplication of antitrust concepts"'
        params = {"type": SEARCH_TYPES.RECAP, "q": search_phrase}
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 1, "phrase_search_stemming"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "phrase_search_stemming"
        )

        # Confirm phrase search are properly highlighted.
        search_term = search_phrase.replace('"', "")
        self.assertIn(f"<mark>{search_term}</mark>", r.content.decode())

        with self.captureOnCommitCallbacks(execute=True):
            rd_1.delete()

    @override_settings(NO_MATCH_HL_SIZE=50)
    def test_phrase_search_duplicated_terms(self) -> None:
        """Confirm duplicated terms doesn't affect a phrase search."""
        with self.captureOnCommitCallbacks(execute=True):
            rd_1 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="11",
                is_available=False,
                plain_text="Lorem this was finished, this unwieldy process has led ipsum,",
            )

        # This phrase shouldn't return results since it doesn't match the
        # original content.
        search_phrase = '"this was finished, unwieldy process"'
        params = {"type": SEARCH_TYPES.RECAP, "q": search_phrase}
        # Frontend
        async_to_sync(self._test_article_count)(
            params, 0, "phrase_search_duplicated_terms"
        )

        # This phrase should match a result.
        search_phrase = '"this was finished, this unwieldy process"'
        params = {"type": SEARCH_TYPES.RECAP, "q": search_phrase}
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 1, "phrase_search_duplicated_terms"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "phrase_search_duplicated_terms"
        )

        # Confirm phrase search are properly highlighted.
        search_term = search_phrase.replace('"', "")
        self.assertIn(f"<mark>{search_term}</mark>", r.content.decode())

        # Confirm we're able to HL terms combined with chars like ",", "." or
        # or any other symbols.
        search_phrase = '"this was finished, this unwieldy process" ipsum'
        params = {"type": SEARCH_TYPES.RECAP, "q": search_phrase}
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 1, "phrase_search_duplicated_terms"
        )
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "phrase_search_duplicated_terms"
        )

        # Confirm phrase search are properly highlighted.
        self.assertIn(
            "<mark>this was finished, this unwieldy process</mark>",
            r.content.decode(),
        )
        self.assertIn("<mark>ipsum</mark>", r.content.decode())

        with self.captureOnCommitCallbacks(execute=True):
            rd_1.delete()

    def test_results_ordering(self) -> None:
        """Confirm results ordering works properly."""
        # Order by random order.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "random_123 desc",
        }
        # Frontend
        async_to_sync(self._test_article_count)(params, 2, "order random desc")

        # Order by score desc (relevance).
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "score desc",
        }
        # Frontend
        async_to_sync(self._test_article_count)(params, 2, "order score desc")

        with self.captureOnCommitCallbacks(execute=True):
            de_4 = DocketEntryFactory(
                docket=DocketFactory(
                    docket_number="12-1236",
                    court=self.court_2,
                    case_name="SUBPOENAS SERVED FOUR",
                    source=Docket.RECAP,
                ),
                entry_number=4,
                date_filed=None,
            )
            RECAPDocumentFactory(
                docket_entry=de_4,
                document_number="4",
            )
            firm = AttorneyOrganizationFactory(
                lookup_key="280kingofi",
                name="Law Firm LLP",
            )
            attorney = AttorneyFactory(
                name="Debbie Russell",
                organizations=[firm],
                docket=de_4.docket,
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Defendant Jane Roe",
                    docket=de_4.docket,
                    attorneys=[attorney],
                ),
                docket=de_4.docket,
            )
            index_docket_parties_in_es.delay(de_4.docket.pk)

            de_5 = DocketEntryFactory(
                docket=DocketFactory(
                    docket_number="12-1238",
                    court=self.court_2,
                    case_name="Macenas Justo",
                    source=Docket.RECAP,
                ),
                date_filed=datetime.date(2013, 6, 19),
            )
            RECAPDocumentFactory(
                docket_entry=de_5,
                document_number="5",
            )

            # Docket entry with a very old date_filed.
            de_6 = DocketEntryFactory(
                docket=DocketFactory(
                    docket_number="12-0000",
                    court=self.court_2,
                    case_name="SUBPOENAS SERVED OLD",
                    source=Docket.RECAP,
                ),
                entry_number=6,
                date_filed=datetime.date(1732, 2, 23),
            )
            RECAPDocumentFactory(
                docket_entry=de_6,
                document_number="6",
            )
            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Defendant Jane Roe",
                    docket=de_5.docket,
                    attorneys=[attorney],
                ),
                docket=de_5.docket,
            )
            index_docket_parties_in_es.delay(de_5.docket.pk)

            empty_docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED FIVE",
                docket_number="12-1237",
                source=Docket.RECAP,
            )

            PartyTypeFactory.create(
                party=PartyFactory(
                    name="Defendant Jane Roe",
                    docket=empty_docket,
                    attorneys=[attorney],
                ),
                docket=empty_docket,
            )
            index_docket_parties_in_es.delay(empty_docket.pk)

        # Order by entry_date_filed desc
        # Ordering by a child field, dockets without entries should come last.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "entry_date_filed desc",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 5, "order entry_date_filed desc"
        )

        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1235")
            < r.content.decode().index("12-0000")
            < r.content.decode().index("12-1236")
            < r.content.decode().index("12-1237"),
            msg="'1:21-bk-1234' should come BEFORE '12-1235' when order_by entry_date_filed  desc.",
        )

        # Confirm entry date filed are properly displayed.
        self._compare_child_entry_date_filed(
            0, r.content.decode(), 0, "August 19th, 2015"
        )
        self._compare_child_entry_date_filed(
            0, r.content.decode(), 1, "August 19th, 2015"
        )
        self._compare_child_entry_date_filed(
            1, r.content.decode(), 0, "July 5th, 2014"
        )
        self._compare_child_entry_date_filed(
            2, r.content.decode(), 0, "February 23rd, 1732"
        )

        # Order by entry_date_filed asc
        # Ordering by a child field, dockets without entries should come last.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "entry_date_filed asc",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 5, "order entry_date_filed asc"
        )
        self.assertTrue(
            r.content.decode().index("12-0000")
            < r.content.decode().index("12-1235")
            < r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1236")
            < r.content.decode().index("12-1237"),
            msg="'12-0000' should come BEFORE '12-1235' when order_by entry_date_filed asc.",
        )

        # Confirm entry date filed are properly displayed.
        self._compare_child_entry_date_filed(
            0, r.content.decode(), 0, "February 23rd, 1732"
        )
        self._compare_child_entry_date_filed(
            1, r.content.decode(), 0, "July 5th, 2014"
        )
        self._compare_child_entry_date_filed(
            2, r.content.decode(), 0, "August 19th, 2015"
        )
        self._compare_child_entry_date_filed(
            2, r.content.decode(), 1, "August 19th, 2015"
        )

        # Order by entry_date_filed desc in match all queries.
        # Ordering by a child field, dockets without entries should come last.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "entry_date_filed desc",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 6, "order entry_date_filed desc"
        )
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1235")
            < r.content.decode().index("12-1238")
            < r.content.decode().index("12-0000")
            < r.content.decode().index("12-1236")
            < r.content.decode().index("12-1237"),
            msg="'1:21-bk-1234' should come BEFORE '12-1235' when order_by entry_date_filed  desc.",
        )

        # Order by entry_date_filed asc in match all queries.
        # Ordering by a child field, dockets without entries should come last.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "entry_date_filed asc",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 6, "order entry_date_filed asc"
        )
        self.assertTrue(
            r.content.decode().index("12-0000")
            < r.content.decode().index("12-1238")
            < r.content.decode().index("12-1235")
            < r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1236")
            < r.content.decode().index("12-1237"),
            msg="'12-0000' should come BEFORE '12-1238' when order_by entry_date_filed asc.",
        )

        # Order by entry_date_filed desc filtering only parties
        # Ordering by a child field, dockets without entries should come last.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "entry_date_filed desc",
            "party_name": "Defendant Jane Roe",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 4, "order entry_date_filed desc"
        )
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1238")
            < r.content.decode().index("12-1236")
            < r.content.decode().index("12-1237"),
            msg="'1:21-bk-1234' should come BEFORE '12-1238' when order_by entry_date_filed  desc.",
        )

        # Order by entry_date_filed asc filtering only parties.
        # Ordering by a child field, dockets without entries should come last.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "entry_date_filed asc",
            "party_name": "Defendant Jane Roe",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 4, "order entry_date_filed asc"
        )
        self.assertTrue(
            r.content.decode().index("12-1238")
            < r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1236")
            < r.content.decode().index("12-1237"),
            msg="'12-1238' should come BEFORE '1:21-bk-1234' when order_by entry_date_filed asc.",
        )

        with self.captureOnCommitCallbacks(execute=True):
            de_4.docket.delete()
            de_5.docket.delete()
            de_6.docket.delete()
            empty_docket.delete()

        # Order by dateFiled desc
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
        }

        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 2, "order dateFiled desc"
        )
        self.assertTrue(
            r.content.decode().index("12-1235")
            < r.content.decode().index("1:21-bk-1234"),
            msg="'12-1235' should come BEFORE '1:21-bk-1234' when order_by dateFiled desc.",
        )

        # Order by dateFiled asc
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled asc",
        }
        # Frontend
        r = async_to_sync(self._test_article_count)(
            params, 2, "order dateFiled asc"
        )
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")
            < r.content.decode().index("12-1235"),
            msg="'1:21-bk-1234' should come BEFORE '12-1235' when order_by dateFiled asc.",
        )

    async def test_fail_rd_type_gracefully_frontend(self) -> None:
        """Confirm that the rd type fails gracefully in the frontend."""
        params = {"type": SEARCH_TYPES.RECAP_DOCUMENT}
        # Frontend
        r = await self.async_client.get("/", params)
        self.assertEqual(r.status_code, 200)
        self.assertIn("encountered an error", r.content.decode())

    def test_initial_document_button(self) -> None:
        """Confirm the initial document button is properly shown on different scenarios."""
        district_court = CourtFactory(id="cand", jurisdiction="FD")

        dockets_to_remove = []
        # Add dockets with no documents
        with self.captureOnCommitCallbacks(execute=True):
            # District document initial document available
            de_1 = DocketEntryFactory(
                docket=DocketFactory(
                    court=district_court,
                    case_name="Lorem District vs Complaint Available",
                    docket_number="1:21-bk-1234",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_1.docket)
            sample_file = SimpleUploadedFile("recap_filename.pdf", b"file")
            initial_document_1 = RECAPDocumentFactory(
                docket_entry=de_1,
                document_number="1",
                document_type=RECAPDocument.PACER_DOCUMENT,
                is_available=True,
                filepath_local=sample_file,
                pacer_doc_id="1234567",
            )
            # This attachment 1 should be ignored for non-appellate courts
            RECAPDocumentFactory(
                docket_entry=de_1,
                document_number="1",
                attachment_number=1,
                document_type=RECAPDocument.ATTACHMENT,
                is_available=True,
                filepath_local=sample_file,
                pacer_doc_id="1234568",
            )

            # District document initial document not available
            de_2 = DocketEntryFactory(
                docket=DocketFactory(
                    court=district_court,
                    case_name="Lorem District vs Complaint Not Available",
                    docket_number="1:21-bk-1235",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_2.docket)
            initial_document_2 = RECAPDocumentFactory(
                docket_entry=de_2,
                document_number="1",
                document_type=RECAPDocument.PACER_DOCUMENT,
                is_available=False,
                pacer_doc_id="234563",
            )
            # This attachment 1 should be ignored for non-appellate courts
            RECAPDocumentFactory(
                docket_entry=de_2,
                document_number="1",
                attachment_number=1,
                document_type=RECAPDocument.ATTACHMENT,
                is_available=False,
                pacer_doc_id="234564",
            )

            # Appellate document initial not available and not pacer_doc_id
            de_3 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_2,
                    case_name="Appellate Complaint Not Available no pacer_doc_id",
                    docket_number="1:21-bk-1235",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_3.docket)
            RECAPDocumentFactory(
                docket_entry=de_3,
                document_number="1",
                is_available=False,
                pacer_doc_id=None,
            )

            # Appellate document initial document available
            de_4 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_2,
                    case_name="Lorem Appellate vs Complaint Available",
                    docket_number="1:21-bk-1236",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_4.docket)
            sample_file = SimpleUploadedFile("recap_filename.pdf", b"file")
            initial_document_4 = RECAPDocumentFactory(
                docket_entry=de_4,
                document_number="1",
                attachment_number=1,
                document_type=RECAPDocument.ATTACHMENT,
                is_available=True,
                filepath_local=sample_file,
                pacer_doc_id="7654321",
            )

            # Appellate document notice of appeal not available
            de_5 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_2,
                    case_name="Lorem Appellate vs Notice of appeal not Available",
                    docket_number="1:21-bk-1239",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_5.docket)
            initial_document_5 = RECAPDocumentFactory(
                docket_entry=de_5,
                document_number="1",
                attachment_number=1,
                document_type=RECAPDocument.ATTACHMENT,
                is_available=False,
                pacer_doc_id="765425",
            )

            # No DocketEntry for the initial document available
            empty_docket = DocketFactory(
                court=district_court,
                case_name="Lorem No Initial Complaint Entry",
                docket_number="1:21-bk-1237",
                source=Docket.RECAP,
            )
            dockets_to_remove.append(empty_docket)
            # Bankruptcy document initial document available
            de_6 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Lorem Bankruptcy vs Petition Available",
                    docket_number="1:21-bk-1240",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_6.docket)
            sample_file = SimpleUploadedFile("recap_filename.pdf", b"file")
            initial_document_6 = RECAPDocumentFactory(
                docket_entry=de_6,
                document_number="1",
                document_type=RECAPDocument.PACER_DOCUMENT,
                is_available=True,
                filepath_local=sample_file,
                pacer_doc_id="12345875",
            )

            # Bankruptcy document initial document not available
            de_7 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Lorem Bankruptcy vs Petition Not Available",
                    docket_number="1:21-bk-1240",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            dockets_to_remove.append(de_7.docket)
            initial_document_7 = RECAPDocumentFactory(
                docket_entry=de_7,
                document_number="1",
                document_type=RECAPDocument.PACER_DOCUMENT,
                is_available=False,
                pacer_doc_id="35345875",
            )

        # District document initial document available
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem District vs Complaint Available"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Document available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertEqual("Initial Document", button_text)
        self.assertEqual(initial_document_1.get_absolute_url(), button_url)

        # District document initial document not available. Show Buy button.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem District vs Complaint Not Available"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Complaint Not available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertEqual("Buy Initial Document", button_text)
        self.assertEqual(initial_document_2.pacer_url, button_url)

        # Appellate notice of appeal available
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem Appellate vs Complaint Available"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Complaint Appellate available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertEqual("Initial Document", button_text)
        self.assertEqual(initial_document_4.get_absolute_url(), button_url)

        # No docket entry is available for the initial document. No button is shown.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem No Initial Complaint Entry"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Complaint Entry no available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertIsNone(button_text)
        self.assertIsNone(button_url)

        # Appellate document initial not available and not pacer_doc_id.
        # No button is shown.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Appellate Complaint Not Available no pacer_doc_id"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Appellate Complaint button no available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertIsNone(button_text)
        self.assertIsNone(button_url)

        # Appellate notice of appeal not available. Button Buy Notice of appeal
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem Appellate vs Notice of appeal not Available"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Complaint Appellate available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertEqual("Buy Initial Document", button_text)
        self.assertEqual(initial_document_5.pacer_url, button_url)

        "Lorem Bankruptcy vs Petition Available"

        # Bankruptcy document initial petition available
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem Bankruptcy vs Petition Available"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Complaint available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertEqual("Initial Document", button_text)
        self.assertEqual(initial_document_6.get_absolute_url(), button_url)

        # Bankruptcy document initial petition not available. Show Buy button.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": '"Lorem Bankruptcy vs Petition Not Available"',
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Complaint Not available"
        )
        button_url, button_text = self._parse_initial_document_button(r)
        self.assertEqual(
            "Buy Initial Document",
            button_text,
        )
        self.assertEqual(initial_document_7.pacer_url, button_url)

        for docket in dockets_to_remove:
            docket.delete()

    @override_flag("scotus_docket_page", active=True)
    @override_settings(
        WAFFLE_CACHE_PREFIX="test_initial_document_buttons_on_mixed_page"
    )
    def test_initial_document_buttons_on_mixed_page(self) -> None:
        """Confirm a results page with RECAP and SCOTUS dockets gives each docket the initial document button of its own source."""
        scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        district_court = CourtFactory(id="cand", jurisdiction="FD")
        dockets_to_remove = []
        with self.captureOnCommitCallbacks(execute=True):
            recap_entry = DocketEntryFactory(
                docket=DocketFactory(
                    court=district_court,
                    case_name="Lorem Mixed Page Recap",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
            )
            recap_document = RECAPDocumentFactory(
                docket_entry=recap_entry,
                document_number="1",
                document_type=RECAPDocument.PACER_DOCUMENT,
                is_available=False,
                pacer_doc_id="234564",
            )
            scotus_docket = DocketFactory(
                court=scotus_court, case_name="Lorem Mixed Page Scotus"
            )
            ScotusDocketMetadataFactory(docket=scotus_docket)
            scotus_document = SCOTUSDocumentFactory(
                docket_entry__docket=scotus_docket,
                docket_entry__date_filed=datetime.date(2024, 1, 1),
                attachment_number=1,
                url="https://www.supremecourt.gov/DocketPDF/24/24-2/a.pdf",
            )
            dockets_to_remove.extend([recap_entry.docket, scotus_docket])

        cd = {"type": SEARCH_TYPES.RECAP, "q": '"Lorem Mixed Page"'}
        r = async_to_sync(self._test_article_count)(cd, 2, "mixed page")
        tree = html.fromstring(r.content.decode())
        buttons = {}
        for article in tree.xpath("//article"):
            title = article.xpath("./h3/a")[0].text_content().strip()
            button = article.xpath(
                ".//a[contains(@class, 'initial-document')]"
            )
            buttons[title] = (
                (button[0].get("href"), button[0].text_content().strip())
                if button
                else (None, None)
            )
        expected = {
            "Lorem Mixed Page Recap": (
                recap_document.pacer_url,
                "Buy Initial Document",
            ),
            "Lorem Mixed Page Scotus": (
                scotus_document.url,
                "Initial Document",
            ),
        }
        for case_name, expected_button in expected.items():
            with self.subTest(case_name=case_name):
                title = next(
                    (t for t in buttons if t.startswith(case_name)), None
                )
                self.assertIsNotNone(title, f"{case_name} not in results")
                self.assertEqual(expected_button, buttons[title])

        for docket in dockets_to_remove:
            docket.delete()

    @override_flag("scotus_docket_page", active=True)
    @override_settings(
        WAFFLE_CACHE_PREFIX="test_scotus_docket_titles_have_no_empty_parentheses"
    )
    def test_scotus_docket_titles_have_no_empty_parentheses(self) -> None:
        """Confirm SCOTUS docket titles hide the court citation: the year alone when the docket has a date, and no parentheses when it doesn't."""
        scotus_court = CourtFactory(
            id="scotus", jurisdiction="F", citation_string="SCOTUS"
        )
        with self.captureOnCommitCallbacks(execute=True):
            dated_docket = DocketFactory(
                court=scotus_court,
                case_name="Lorem Title Dated",
                date_filed=datetime.date(2024, 3, 1),
            )
            undated_docket = DocketFactory(
                court=scotus_court,
                case_name="Lorem Title Undated",
                date_filed=None,
            )
            # SCOTUS dockets are only indexed once they have metadata.
            ScotusDocketMetadataFactory(docket=dated_docket)
            ScotusDocketMetadataFactory(docket=undated_docket)
        self.addCleanup(dated_docket.delete)
        self.addCleanup(undated_docket.delete)

        cd = {"type": SEARCH_TYPES.RECAP, "q": '"Lorem Title"'}
        r = async_to_sync(self._test_article_count)(cd, 2, "scotus titles")
        tree = html.fromstring(r.content.decode())
        # Collapse the template's line breaks and &nbsp; into spaces.
        titles = {
            " ".join(a.text_content().split())
            for a in tree.xpath("//article/h3/a")
        }
        self.assertEqual(
            titles, {"Lorem Title Dated (2024)", "Lorem Title Undated"}
        )

    async def test_get_results_from_paginator(self) -> None:
        """Assert Paginator Page objects are handled as expected."""
        # Make basic paginator with 50 elements, 10 per page
        num_items = 50
        per_page = 10
        num_pages = num_items // per_page
        self.assertEqual(num_pages, 5)

        a = [1] * num_items
        p = Paginator(a, per_page)

        # Default page_num 1
        r = get_results_from_paginator(p)
        self.assertEqual(r.number, 1)
        self.assertEqual(r.has_previous(), False)

        # Not integer page_num should return first page
        r = get_results_from_paginator(p, page_num="a")
        self.assertEqual(r.number, 1)
        self.assertEqual(r.has_previous(), False)

        # Higher page number should return last page
        r = get_results_from_paginator(p, page_num=num_pages + 1)
        self.assertEqual(r.number, num_pages)
        self.assertEqual(r.has_previous(), True)
        self.assertEqual(r.has_next(), False)

        # Empty paginator should return a single empty page
        p = Paginator([], 1)

        # Default page_num 1
        r = get_results_from_paginator(p)
        self.assertEqual(r.number, 1)
        self.assertEqual(r.has_previous(), False)
        self.assertEqual(r.has_next(), False)

        # Not integer page_num should return first page
        r = get_results_from_paginator(p, page_num="a")
        self.assertEqual(r.number, 1)
        self.assertEqual(r.has_previous(), False)
        self.assertEqual(r.has_next(), False)

        # Higher page number should return last page
        r = get_results_from_paginator(p, page_num=2)
        self.assertEqual(r.number, 1)
        self.assertEqual(r.has_previous(), False)
        self.assertEqual(r.has_next(), False)

    async def test_enrich_search_results(self) -> None:
        """Assert Paginator Page objects are enriched as expected.

        Ideally, this would validate each step of the enrichment, but those
        tests do not appear to exist yet.
        """
        # Create empty paginator
        paginator = Paginator([], 1)
        page = paginator.page(1)

        search_type = SEARCH_TYPES.OPINION
        get_params = {}

        r = enrich_search_results(page, search_type, get_params)

        # Shouldn't be a response
        self.assertIsNone(r)

    @mock.patch(
        "cl.lib.search_utils.get_micro_cache_key",
        return_value="search_results_cache_test:",
    )
    @mock.patch("cl.lib.search_utils.fetch_es_results")
    @override_settings(
        RECAP_SEARCH_PAGE_SIZE=2, ELASTICSEARCH_MICRO_CACHE_ENABLED=True
    )
    async def test_micro_cache_for_search_results(
        self, mock_fetch_es, mock_cache_key
    ) -> None:
        """Assert micro-cache for search results behaves properly."""
        # Clean search_results_cache before starting the test.
        self._clean_micro_cache()

        mock_fetch_es.side_effect = lambda *args, **kwargs: fetch_es_results(
            *args, **kwargs
        )
        # Combine query and filter.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "available_only": True,
            "q": "Amicus Curiae Lorem",
        }
        # First query shouldn't be cached.
        r = await self._test_article_count(params, 1, "filter + text query")
        # fetch_es_results is called one time.
        self.assertEqual(mock_fetch_es.call_count, 1)
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "child filter + text query"
        )
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "1 Docket Entry"
        )

        # Repeat the query:
        r = await self._test_article_count(params, 1, "filter + text query")
        # fetch_es_results is not called again; results are retrieved from the cache.
        self.assertEqual(mock_fetch_es.call_count, 1)
        # Count child documents under docket.
        self._count_child_documents(
            0, r.content.decode(), 1, "child filter + text query"
        )
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "1 Docket Entry"
        )
        # 1ms query time when using the micro-cache.
        self.assertIn("1ms", r.content.decode())

        # Change params order and repeat the query:
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Amicus Curiae Lorem",
            "available_only": True,
        }
        r = await self._test_article_count(params, 1, "filter + text query")
        # fetch_es_results is not called again; results are retrieved from the cache.
        self.assertEqual(mock_fetch_es.call_count, 1)
        self._assert_results_header_content(r.content.decode(), "1 Case")
        self._assert_results_header_content(
            r.content.decode(), "1 Docket Entry"
        )

        # Change query content.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Amicus Curiae",
            "available_only": True,
        }
        r = await self._test_article_count(params, 1, "filter + text query")
        # fetch_es_results is called this time; the cache is not used.
        self.assertEqual(mock_fetch_es.call_count, 2)

        # Confirm searches with no results are also cached.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Index Curiae",
            "available_only": True,
        }
        r = await self._test_article_count(params, 0, "filter + text query")
        self.assertIn(
            "had no results",
            r.content.decode(),
        )
        # fetch_es_results is called this time; the cache is not used.
        self.assertEqual(mock_fetch_es.call_count, 3)

        # Repeat the query:
        r = await self._test_article_count(params, 0, "filter + text query")
        self.assertIn(
            "had no results",
            r.content.decode(),
        )
        # fetch_es_results is not called again; results are retrieved from the cache.
        self.assertEqual(mock_fetch_es.call_count, 3)

        # Confirm results without page parameter are cached as page 1.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "",
        }
        r = await self._test_article_count(params, 2, "filter + text query")
        # fetch_es_results is called this time; the cache is not used.
        self.assertEqual(mock_fetch_es.call_count, 4)

        # Confirm results without q parameter are cached as q="".
        params = {
            "type": SEARCH_TYPES.RECAP,
        }
        r = await self._test_article_count(params, 2, "filter + text query")
        # fetch_es_results is not called again; results are retrieved from the cache.
        self.assertEqual(mock_fetch_es.call_count, 4)

        # Same parameters, including page: 1 explicitly.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "",
            "page": "1",
        }
        r = await self._test_article_count(params, 2, "filter + text query")
        # fetch_es_results is not called again; results are retrieved from the cache.
        self.assertEqual(mock_fetch_es.call_count, 4)

        # Same parameters page 2.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "",
            "page": "2",
        }
        r = await self._test_article_count(params, 0, "filter + text query")
        # fetch_es_results is called this time; the cache is not used.
        self.assertEqual(mock_fetch_es.call_count, 5)
        self._clean_micro_cache()

    @override_settings(
        SEARCH_API_PAGE_SIZE=2, ELASTICSEARCH_MICRO_CACHE_ENABLED=True
    )
    @mock.patch(
        "cl.lib.search_utils.get_micro_cache_key",
        return_value="search_results_cache_test:",
    )
    @mock.patch("cl.lib.search_utils.fetch_es_results")
    async def test_search_micro_cache_ignore_invalid_params(
        self, mock_fetch_es, mock_cache_key
    ) -> None:
        """Confirm that invalid search parameters are ignored when caching a Search Frontend request."""
        mock_fetch_es.side_effect = lambda *args, **kwargs: fetch_es_results(
            *args, **kwargs
        )
        self._clean_micro_cache()

        # Initial request.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "case_name": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
            "highlight": True,
        }
        await self._test_article_count(search_params, 2, "filter + text query")
        self.assertEqual(
            mock_fetch_es.call_count, 1, "Wrong number of query calls."
        )

        # Same request with an additional invalid parameter.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "case_name": "SUBPOENAS SERVED",
            "fake_param": "fake",
            "order_by": "dateFiled desc",
            "highlight": True,
        }
        await self._test_article_count(search_params, 2, "filter + text query")
        # The request ignores the invalid parameter, so the cache key remains the same
        # and the response is retrieved from the cache.
        self.assertEqual(
            mock_fetch_es.call_count, 1, "Wrong number of query calls."
        )
        self._clean_micro_cache()

    def test_uses_exact_version_for_case_name_field(self) -> None:
        """Confirm that stemming and synonyms are disabled on the case_name filter and text query."""
        with self.captureOnCommitCallbacks(execute=True):
            de = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_2,
                    case_name="Howell v. Indiana",
                    case_name_short="Dolor",
                    case_name_full="Ipsum Dolor",
                    docket_number="1:21-bk-1235",
                    source=Docket.RECAP,
                ),
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem Served",
            )
            RECAPDocumentFactory(
                docket_entry=de,
                document_number="1",
                is_available=False,
                pacer_doc_id=None,
            )
            RECAPDocumentFactory(
                docket_entry=de,
                document_number="2",
                is_available=False,
                pacer_doc_id=None,
            )
            docket_2 = DocketFactory(
                court=self.court_2,
                case_name="Howells v. Indiana",
                case_name_short="Dolor",
                case_name_full="Lorem Ipsum",
                docket_number="1:21-bk-1235",
                source=Docket.RECAP,
            )
            DocketFactory(
                court=self.court_2,
                case_name="Howells v. LLC Indiana",
                case_name_short="Dolor",
                case_name_full="Lorem Ipsum",
                docket_number="1:21-bk-1235",
                source=Docket.RECAP,
            )

        # case_name filter: Howell
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Howell",
        }
        r = async_to_sync(self._test_article_count)(cd, 1, "Disable stemming")
        self._count_child_documents(
            0, r.content.decode(), 2, "case_name filter"
        )
        self.assertIn("<mark>Howell</mark>", r.content.decode())

        # case_name filter: Howell + document_number 1
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Howell",
            "document_number": 1,
        }
        r = async_to_sync(self._test_article_count)(
            cd, 1, "Disable stemming case_name + child filter."
        )
        self._count_child_documents(
            0, r.content.decode(), 1, "case_name + child filter"
        )
        self.assertIn("<mark>Howell</mark>", r.content.decode())

        # case_name filter: Howells
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Howells",
        }
        r = async_to_sync(self._test_article_count)(cd, 2, "Disable stemming")
        self.assertIn("<mark>Howells</mark>", r.content.decode())

        # quoted case_name filter: "Howells v. Indiana" expect exact match
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": '"Howells v. Indiana"',
        }
        r = async_to_sync(self._test_article_count)(cd, 1, "Disable stemming")
        self.assertIn("<mark>Howells v. Indiana</mark>", r.content.decode())

        # No quoted case_name filter: A match for 'Indiana Howell' is expected,
        # as the order is not mandatory
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Indiana Howell",
        }
        r = async_to_sync(self._test_article_count)(cd, 1, "No phrase search.")
        self.assertIn("<mark>Howell</mark>", r.content.decode())
        self.assertIn("<mark>Indiana</mark>", r.content.decode())

        # Quoted case_name filter: "Indiana v. Howells" match is not expected
        # as order is mandatory
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": '"Indiana v. Howells"',
        }
        async_to_sync(self._test_article_count)(cd, 0, "Phrase search.")

        # text query: Howell
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Howell",
        }
        r = async_to_sync(self._test_article_count)(cd, 1, "text query")
        self.assertIn("<mark>Howell</mark>", r.content.decode())

        # text query: Howells
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Howells",
        }
        r = async_to_sync(self._test_article_count)(cd, 2, "Disable stemming")
        self.assertIn("<mark>Howells</mark>", r.content.decode())

        # text query: Howell ind (stemming and synonyms disabled)
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Howell ind",
        }
        r = async_to_sync(self._test_article_count)(
            cd, 0, "Disable stemming and synonyms"
        )

        de.docket.delete()
        docket_2.delete()

    def test_timestamp_filtering(self) -> None:
        """Confirm the timestamp fielded filter works properly."""
        # Add docket with no document
        mock_date = now().replace(
            day=28, hour=0, minute=0, second=0, microsecond=0
        )
        with (
            time_machine.travel(mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            docket = DocketFactory(
                court=self.court,
                case_name="Lorem vs Natural Gas ",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="5:90-cv-04007",
                nature_of_suit="440",
                source=Docket.RECAP,
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Natural Gas",
        }
        params["q"] = add_cutoff_timestamp_filter(params["q"], mock_date)
        # Docket with mock_date as timestamp should be found.
        async_to_sync(self._test_article_count)(params, 1, "timestamp")

        # Filter by date:
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Natural Gas",
        }
        params["q"] = add_cutoff_timestamp_filter(
            params["q"], mock_date.date()
        )
        # Docket with mock_date as timestamp should be found.
        async_to_sync(self._test_article_count)(params, 1, "timestamp")

        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Natural Gas",
        }
        params["q"] = add_cutoff_timestamp_filter(
            params["q"], mock_date + datetime.timedelta(seconds=1)
        )
        # Querying for a timestamp one second greater than mock_date shouldn't return any results.
        async_to_sync(self._test_article_count)(params, 0, "timestamp")

        # Test timestamp filter for RDs.
        with (
            time_machine.travel(mock_date, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            entry = DocketEntryFactory(
                docket=docket,
                entry_number=1,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem",
            )
            RECAPDocumentFactory(
                docket_entry=entry,
                description="New File",
                document_number="1",
                is_available=False,
                page_count=5,
            )
            RECAPDocumentFactory(
                docket_entry=entry,
                description="New File",
                document_number="2",
                is_available=True,
                page_count=5,
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "New File",
            "available_only": True,
        }
        params["q"] = add_cutoff_timestamp_filter(params["q"], mock_date)
        # RECAPDocument with mock_date as timestamp should be found.
        r = async_to_sync(self._test_article_count)(params, 1, "timestamp")
        self._count_child_documents(0, r.content.decode(), 1, "timestamp")

        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "New File",
        }
        params["q"] = add_cutoff_timestamp_filter(
            params["q"], mock_date + datetime.timedelta(seconds=1)
        )
        # Querying for a timestamp one second greater than mock_date shouldn't return any results.
        async_to_sync(self._test_article_count)(params, 0, "timestamp")

        docket.delete()

    def test_relative_dates_filtering(self):
        """Confirm that the relative date filter works properly by returning the expected documents within the requested range."""
        today = now().replace(hour=23, minute=59, second=0, microsecond=0)
        with (
            time_machine.travel(today, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # 9 days ago
            d_1 = DocketFactory(
                court=self.court,
                case_name="Ipsum SUBPOENAS Lorem",
                date_filed=(today - datetime.timedelta(days=9)).date(),
                source=Docket.RECAP,
                pacer_case_id="23456",
                docket_number="55-1234",
            )
            # 40 days ago
            d_2 = DocketFactory(
                court=self.court,
                case_name="Ipsum SUBPOENAS Lorem",
                date_filed=(today - datetime.timedelta(days=40)).date(),
                source=Docket.RECAP,
                pacer_case_id="23457",
                docket_number="56-1234",
            )
            # 400 days ago
            d_3 = DocketFactory(
                court=self.court,
                case_name="Ipsum SUBPOENAS Lorem",
                date_filed=(today - datetime.timedelta(days=400)).date(),
                source=Docket.RECAP,
                pacer_case_id="23458",
                docket_number="57-1234",
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
        }

        test_cases = [
            ("1d ago", []),  # No case within the range.
            ("9d ago", [d_1]),  # Only the 9-day old
            ("past 10 days", [d_1]),  # Only the 9-day old
            ("30d ago", [d_1]),  # only the 9-day old
            ("60d ago", [d_1, d_2]),  # 10-day + 40-day old
            ("1m ago", [d_1]),  # only the 9-day old
            ("2m ago", [d_1, d_2]),  # 10-day + 40-day old
            ("365d ago", [d_1, d_2]),  # 10-day + 40-day old
            ("1y ago", [d_1, d_2]),  # 10-day + 40-day old
            ("2y ago", [d_1, d_2, d_3]),  # all of them
        ]

        for relative_date, expected_cases in test_cases:
            with self.subTest(expr=relative_date):
                cd = {**params, "filed_after": relative_date}
                r = async_to_sync(self._test_article_count)(
                    cd,
                    len(expected_cases),
                    f"filed_after={relative_date}, expected {len(expected_cases)}",
                )
                for docket in expected_cases:
                    # Confirm the right cases are displayed.
                    self.assertIn(docket.docket_number, r.content.decode())

        d_1.delete()
        d_2.delete()
        d_3.delete()

    def test_relative_dates_entry_filed_filtering(self):
        """Confirm that the relative date filter works properly for the entry_date_filed  field by returning the expected documents within the requested range."""
        today = now().replace(hour=23, minute=59, second=0, microsecond=0)
        with (
            time_machine.travel(today, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # 9 days ago
            de_1 = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Ipsum SUBPOENAS Lorem",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2010, 2, 23),
                date_filed=(today - datetime.timedelta(days=9)).date(),
            )
            rd_1 = RECAPDocumentFactory(
                docket_entry=de_1,
                description="SUBPOENAS SERVED 9 days ago",
            )

            # 40 days ago
            de_2 = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Ipsum SUBPOENAS Lorem",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2010, 2, 23),
                date_filed=(today - datetime.timedelta(days=40)).date(),
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=de_2,
                description="SUBPOENAS SERVED 40 days ago",
            )

            # 400 days ago
            de_3 = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Ipsum SUBPOENAS Lorem",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2010, 2, 23),
                date_filed=(today - datetime.timedelta(days=400)).date(),
            )
            rd_3 = RECAPDocumentFactory(
                docket_entry=de_3,
                description="SUBPOENAS SERVED 400 days ago",
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
        }

        test_cases = [
            ("1d ago", []),  # No document within the range.
            ("9d ago", [rd_1]),  # Only the 9-day old
            ("past 10 days", [rd_1]),  # Only the 9-day old
            ("30d ago", [rd_1]),  # only the 9-day old
            ("60d ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("1m ago", [rd_1]),  # only the 9-day old
            ("2m ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("365d ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("1y ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("2y ago", [rd_1, rd_2, rd_3]),  # all of them
        ]

        for relative_date, expected_cases in test_cases:
            with self.subTest(expr=relative_date):
                cd = {**params, "entry_date_filed_after": relative_date}
                r = async_to_sync(self._test_article_count)(
                    cd,
                    len(expected_cases),
                    f"entry_date_filed_after={relative_date}, expected {len(expected_cases)}",
                )
                for rd in expected_cases:
                    # Confirm the right cases are displayed.
                    self.assertIn(rd.description, r.content.decode())

        de_1.docket.delete()
        de_2.docket.delete()
        de_3.docket.delete()

    def test_invalid_relative_date_syntax(self):
        """Confirm that a custom error is displayed to users when they enter an invalid relative date syntax."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
        }
        test_cases = ["1d", "5 day", "invalid date", "12/05-23"]
        for invalid_date in test_cases:
            with self.subTest(expr=invalid_date):
                cd = {**params, "filed_after": invalid_date}
                r = async_to_sync(self._test_article_count)(
                    cd, 0, "Invalid date syntax."
                )
                self.assertIn(
                    "The date entered has an invalid format.",
                    r.content.decode(),
                )


class RECAPSearchDecayRelevancyTest(
    AuthenticatedClientMixin, ESIndexTestCase, V4SearchAPIAssertions, TestCase
):
    """RECAP Search Decay Relevancy  Tests."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("search.Docket")

        # Same keywords but different dateFiled
        cls.docket_old = DocketFactory(
            case_name="Keyword Match",
            case_name_full="",
            case_name_short="",
            docket_number="1:21-bk-1235",
            source=Docket.RECAP,
            date_filed=datetime.date(1832, 2, 23),
        )
        cls.rd_old = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_old,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="019036000435",
        )

        cls.docket_recent = DocketFactory(
            case_name="Keyword Match",
            case_name_full="",
            case_name_short="",
            docket_number="1:21-bk-1236",
            source=Docket.RECAP,
            date_filed=datetime.date(2024, 2, 23),
        )
        cls.rd_recent = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_recent,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="019036000436",
        )

        # Different relevance with same dateFiled
        cls.docket_low_relevance = DocketFactory(
            case_name="Highly Relevant Keywords",
            case_name_full="",
            case_name_short="",
            nature_of_suit="",
            docket_number="1:21-bk-1238",
            source=Docket.RECAP,
            date_filed=datetime.date(2022, 2, 23),
        )
        cls.rd_low_relevance = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_low_relevance,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="019036000437",
        )

        cls.docket_high_relevance = DocketFactory(
            case_name="Highly Relevant Keywords",
            case_name_full="",
            case_name_short="",
            docket_number="1:21-bk-1237",
            source=Docket.RECAP,
            nature_of_suit="More Highly Relevant Keywords",
            cause="More Highly Relevant Keywords",
            date_filed=datetime.date(2022, 2, 23),
        )
        cls.rd_high_relevance = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_high_relevance,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="01903600048",
        )

        # Different relevance with different dateFiled
        cls.docket_high_relevance_old_date = DocketFactory(
            case_name="Ipsum Dolor Terms",
            case_name_full="",
            case_name_short="",
            docket_number="1:21-bk-1239",
            source=Docket.RECAP,
            nature_of_suit="More Ipsum Dolor Terms",
            cause="More Ipsum Dolor Terms",
            date_filed=datetime.date(1900, 2, 23),
        )
        cls.rd_high_relevance_old_date = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_high_relevance_old_date,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="01903600049",
        )

        cls.docket_high_relevance_null_date = DocketFactory(
            case_name="Ipsum Dolor Terms",
            case_name_full="",
            case_name_short="",
            docket_number="1:21-bk-1240",
            source=Docket.RECAP,
            nature_of_suit="More Ipsum Dolor Terms",
            cause="More Ipsum Dolor Terms",
            date_filed=None,
        )
        cls.rd_high_relevance_null_date = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_high_relevance_null_date,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="01903600050",
        )

        cls.docket_low_relevance_new_date = DocketFactory(
            case_name="Ipsum Dolor Terms",
            case_name_full="",
            case_name_short="",
            nature_of_suit="",
            docket_number="1:21-bk-1241",
            source=Docket.RECAP,
            date_filed=datetime.date(2024, 12, 23),
        )
        cls.rd_low_relevance_new_date = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_low_relevance_new_date,
                entry_number=1,
                description="",
            ),
            description="",
            is_available=False,
            pacer_doc_id="01903600051",
        )

        super().setUpTestData()
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

        cls.test_cases = [
            {
                "name": "Same keywords, different dateFiled",
                "search_params": {
                    "q": "Keyword Match",
                    "order_by": "score desc",
                    "type": SEARCH_TYPES.RECAP,
                },
                "expected_order_frontend": [
                    cls.docket_recent.docket_number,  # Most recent dateFiled
                    cls.docket_old.docket_number,  # Oldest dateFiled
                ],
                "expected_order": [  # API
                    cls.docket_recent.pk,
                    cls.docket_old.pk,
                ],
            },
            {
                "name": "Different relevancy same dateFiled",
                "search_params": {
                    "q": "Highly Relevant Keywords",
                    "order_by": "score desc",
                    "type": SEARCH_TYPES.RECAP,
                },
                "expected_order_frontend": [
                    cls.docket_high_relevance.docket_number,
                    # Most relevant by keywords
                    cls.docket_low_relevance.docket_number,
                    # Less relevant by keywords
                ],
                "expected_order": [  # API
                    cls.docket_high_relevance.pk,
                    cls.docket_low_relevance.pk,
                ],
            },
            {
                "name": "Different relevancy different dateFiled",
                "search_params": {
                    "q": "Ipsum Dolor Terms",
                    "order_by": "score desc",
                    "type": SEARCH_TYPES.RECAP,
                },
                "expected_order_frontend": [
                    cls.docket_low_relevance_new_date.docket_number,  # Combination of relevance and date rank it first.
                    cls.docket_high_relevance_old_date.docket_number,
                    cls.docket_high_relevance_null_date.docket_number,  # docs with a null dateFiled are ranked lower.
                ],
                "expected_order": [  # API
                    cls.docket_low_relevance_new_date.pk,
                    cls.docket_high_relevance_old_date.pk,
                    cls.docket_high_relevance_null_date.pk,
                ],
            },
            {
                "name": "Fixed main score for all (0 or 1) (using filters) and different dateFiled",
                "search_params": {
                    "case_name": "Ipsum Dolor Terms",
                    "order_by": "score desc",
                    "type": SEARCH_TYPES.RECAP,
                },
                "expected_order_frontend": [
                    cls.docket_low_relevance_new_date.docket_number,  # Most recent dateFiled
                    cls.docket_high_relevance_old_date.docket_number,
                    cls.docket_high_relevance_null_date.docket_number,  # docs with a null dateFiled are ranked lower.
                ],
                "expected_order": [  # API
                    cls.docket_low_relevance_new_date.pk,
                    cls.docket_high_relevance_old_date.pk,
                    cls.docket_high_relevance_null_date.pk,
                ],
            },
            {
                "name": "Match all query decay relevancy.",
                "search_params": {
                    "q": "",
                    "order_by": "score desc",
                    "type": SEARCH_TYPES.RECAP,
                },
                "expected_order_frontend": [
                    cls.docket_low_relevance_new_date.docket_number,
                    # 2024, 12, 23 1:21-bk-1241
                    cls.docket_recent.docket_number,
                    # 2024, 2, 23 1:21-bk-1236
                    cls.docket_low_relevance.docket_number,
                    # 2022, 2, 23 1:21-bk-1238 Indexed first, displayed first.
                    cls.docket_high_relevance.docket_number,
                    # 2022, 2, 23 1:21-bk-1237
                    cls.docket_high_relevance_old_date.docket_number,
                    # 1800, 2, 23 1:21-bk-1239
                    cls.docket_old.docket_number,  # 1732, 2, 23 1:21-bk-1235
                    cls.docket_high_relevance_null_date.docket_number,
                    # Null dateFiled 1:21-bk-1240
                ],
                "expected_order": [  # V4 API
                    cls.docket_low_relevance_new_date.pk,
                    # 2024, 12, 23 1:21-bk-1241
                    cls.docket_recent.pk,
                    # 2024, 2, 23 1:21-bk-1236
                    cls.docket_high_relevance.pk,
                    # 2022, 2, 23 1:21-bk-1237 Higher PK in V4, API pk is a secondary sorting key.
                    cls.docket_low_relevance.pk,
                    # 2022, 2, 23 1:21-bk-1238 Lower PK
                    cls.docket_high_relevance_old_date.pk,
                    # 1800, 2, 23 1:21-bk-1239
                    cls.docket_old.pk,  # 1732, 2, 23 1:21-bk-1235
                    cls.docket_high_relevance_null_date.pk,
                    # Null 1:21-bk-1240
                ],
                "expected_order_v3": [  # V3 API
                    cls.docket_low_relevance_new_date.pk,
                    # 2024, 12, 23 1:21-bk-1241
                    cls.docket_recent.pk,
                    # 2024, 2, 23 1:21-bk-1236
                    cls.docket_low_relevance.pk,
                    # 2022, 2, 23 1:21-bk-1238 Indexed first, displayed first.
                    cls.docket_high_relevance.pk,
                    # 2022, 2, 23 1:21-bk-1237
                    cls.docket_high_relevance_old_date.pk,
                    # 1800, 2, 23 1:21-bk-1239
                    cls.docket_old.pk,  # 1732, 2, 23 1:21-bk-1235
                    cls.docket_high_relevance_null_date.pk,
                    # Null 1:21-bk-1240
                ],
            },
        ]

    def test_relevancy_decay_scoring_frontend(self) -> None:
        """Test relevancy decay scoring for RECAP search Frontend."""
        for test in self.test_cases:
            with self.subTest(test["name"]):
                r = async_to_sync(self._test_article_count)(
                    test["search_params"],
                    len(test["expected_order_frontend"]),
                    f"Failed count {test['name']}",
                )
                self._assert_order_in_html(
                    r.content.decode(), test["expected_order_frontend"]
                )

    def test_relevancy_decay_scoring_v4_api(self) -> None:
        """Test relevancy decay scoring for RECAP search V4 API."""
        search_types = [
            SEARCH_TYPES.RECAP,
            SEARCH_TYPES.DOCKETS,
            SEARCH_TYPES.RECAP_DOCUMENT,
        ]
        for search_type in search_types:
            for test in self.test_cases:
                test["search_params"]["type"] = search_type
                self._test_results_ordering(test, "docket_id", version="v4")

    def test_relevancy_decay_scoring_v3_api(self) -> None:
        """Test relevancy decay scoring for RECAP search V4 API."""
        search_types = [SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS]
        for search_type in search_types:
            for test in self.test_cases:
                test["search_params"]["type"] = search_type
                self._test_results_ordering(test, "docket_id", version="v3")


class RECAPSearchAPICommonTests(RECAPSearchTestCase):
    version_api = "v3"
    skip_common_tests = True

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.judge_api = PersonFactory.create(
            name_first="George", name_last="Doe", name_suffix="2"
        )
        cls.court_api = CourtFactory(
            id="ca9", jurisdiction="F", citation_string="Appeals. CA9."
        )
        cls.de_api = DocketEntryFactory(
            docket=DocketFactory(
                court=cls.court_api,
                case_name="America vs API Lorem",
                case_name_full="America vs API Lorem vs. Bank",
                date_filed=datetime.date(2016, 4, 16),
                date_argued=datetime.date(2022, 5, 20),
                date_reargued=datetime.date(2023, 5, 21),
                date_terminated=datetime.date(2023, 7, 21),
                docket_number="1:24-bk-0000",
                assigned_to=cls.judge_api,
                referred_to=cls.judge_api,
                nature_of_suit="569",
                source=Docket.RECAP,
                cause="401 Civil",
                jury_demand="Plaintiff",
                jurisdiction_type="U.S. Government Defendant",
            ),
            entry_number=1,
            date_filed=datetime.date(2020, 8, 19),
            description="MOTION for Leave Lorem vs America",
        )
        cls.firm_api = AttorneyOrganizationFactory(
            name="Associates America", lookup_key="firm_api"
        )
        cls.attorney_api = AttorneyFactory(
            name="John Doe",
            organizations=[cls.firm_api],
            docket=cls.de_api.docket,
        )
        cls.party_type = PartyTypeFactory.create(
            party=PartyFactory(
                name="Defendant John Doe",
                docket=cls.de_api.docket,
                attorneys=[cls.attorney_api],
            ),
            docket=cls.de_api.docket,
        )
        cls.rd_api = RECAPDocumentFactory(
            docket_entry=cls.de_api,
            description="Order Letter",
            document_number="2",
            is_available=False,
            page_count=100,
            pacer_doc_id="019036000435",
            plain_text="This a plain text to be shown in the API",
        )
        OpinionsCitedByRECAPDocument.objects.create(
            citing_document=cls.rd_api,
            cited_opinion=cls.opinion,
            depth=1,
        )
        BankruptcyInformationFactory(
            docket=cls.de_api.docket, trustee_str="Lorem Ipsum"
        )

        cls.de_empty_fields_api = DocketEntryFactory(
            docket=DocketFactory(
                court=cls.court_api,
                date_reargued=None,
                source=Docket.RECAP_AND_SCRAPER,
                pacer_case_id=None,
                case_name="",
                case_name_full="",
            ),
            description="",
        )
        cls.rd_empty_fields_api = RECAPDocumentFactory(
            docket_entry=cls.de_empty_fields_api,
            description="empty fields",
            pacer_doc_id="",
        )
        cls.empty_docket_api = DocketFactory(
            court=cls.court_api,
            date_argued=None,
            source=Docket.RECAP_AND_IDB,
            case_name_full="",
        )

    async def _test_api_results_count(
        self, params, expected_count, field_name
    ):
        r = await self.async_client.get(
            reverse("search-list", kwargs={"version": "v3"}), params
        )
        got = len(r.data["results"])
        self.assertEqual(
            got,
            expected_count,
            msg=f"Did not get the right number of search results in API with {field_name} "
            "filter applied.\n"
            f"Expected: {expected_count}\n"
            f"     Got: {got}\n\n"
            f"Params were: {params}",
        )
        return r

    @skip_if_common_tests_skipped
    async def test_case_name_filter(self) -> None:
        """Confirm case_name filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "SUBPOENAS SERVED OFF",
        }

        # API, 2 result expected since RECAPDocuments are not grouped.
        await self._test_api_results_count(params, 1, "case_name")

    @skip_if_common_tests_skipped
    async def test_court_filter(self) -> None:
        """Confirm court filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "court": "canb"}

        # Double the results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(params, expected_results, "court")

    @skip_if_common_tests_skipped
    async def test_document_description_filter(self) -> None:
        """Confirm description filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "description": "MOTION for Leave to File Amicus Curiae Lorem",
        }
        # # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "description"
        )

    @skip_if_common_tests_skipped
    async def test_docket_number_filter(self) -> None:
        """Confirm docket_number filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "docket_number": "1:21-bk-1234"}

        # # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "docket_number"
        )

    @skip_if_common_tests_skipped
    async def test_attachment_number_filter(self) -> None:
        """Confirm attachment number filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "attachment_number": 2}

        await self._test_api_results_count(params, 1, "attachment_number")

    @skip_if_common_tests_skipped
    async def test_assigned_to_judge_filter(self) -> None:
        """Confirm assigned_to filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "assigned_to": "Thalassa Miller"}

        # # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "assigned_to"
        )

    @skip_if_common_tests_skipped
    async def test_referred_to_judge_filter(self) -> None:
        """Confirm referred_to_judge filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "referred_to": "Persephone Sinclair",
        }

        # # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "referred_to"
        )

    @skip_if_common_tests_skipped
    async def test_nature_of_suit_filter(self) -> None:
        """Confirm nature_of_suit filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "nature_of_suit": "440"}

        # # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "nature_of_suit"
        )

    @skip_if_common_tests_skipped
    async def test_filed_after_filter(self) -> None:
        """Confirm filed_after filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "filed_after": "2016-08-16"}

        await self._test_api_results_count(params, 1, "filed_after")

    @skip_if_common_tests_skipped
    async def test_filed_before_filter(self) -> None:
        """Confirm filed_before filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "filed_before": "2015-08-17"}

        # # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "filed_before"
        )

    @skip_if_common_tests_skipped
    async def test_entry_filed_after_filter(self) -> None:
        """Confirm entry_filed_after filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "entry_date_filed_after": "2020-08-19",
        }
        # API
        r = await self._test_api_results_count(
            params, 1, "entry_date_filed_after"
        )
        self.assertIn(self.de_api.description, r.content.decode())

    @skip_if_common_tests_skipped
    async def test_entry_filed_before_filter(self) -> None:
        """Confirm entry_filed_before filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "entry_date_filed_before": "2014-07-05",
        }
        # API, 1 result expected since RECAPDocuments are grouped by case
        r = await self._test_api_results_count(
            params, 1, "entry_date_filed_before"
        )
        self.assertIn(self.de_1.description, r.content.decode())

    @skip_if_common_tests_skipped
    async def test_document_number_filter(self) -> None:
        """Confirm document number filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "document_number": "3"}

        await self._test_api_results_count(params, 1, "document_number")

    @skip_if_common_tests_skipped
    async def test_available_only_field(self) -> None:
        """Confirm available only filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "available_only": True}

        # API
        await self._test_api_results_count(params, 1, "available_only")

    @skip_if_common_tests_skipped
    async def test_combine_filters(self) -> None:
        """Confirm that combining filters works properly."""
        # Get results for a broad filter
        params = {"type": SEARCH_TYPES.RECAP, "case_name": "SUBPOENAS SERVED"}

        # More results expected in v3 since the results are not grouped.
        expected_results = 3 if self.version_api == "v3" else 2
        await self._test_api_results_count(
            params, expected_results, "case_name"
        )

        # Constraint results by adding document number filter.
        params["docket_number"] = "12-1235"
        # API, 2 result expected since RECAPDocuments are not grouped.
        await self._test_api_results_count(
            params, 1, "case_name + docket_number"
        )

        # Filter at document level.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "available_only": True,
        }
        # API
        await self._test_api_results_count(
            params, 1, "docket_number + available_only"
        )

        # Combine query and filter.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "available_only": True,
            "q": "Amicus Curiae Lorem",
        }
        # API
        await self._test_api_results_count(params, 1, "filter + text query")

    @skip_if_common_tests_skipped
    async def test_text_queries(self) -> None:
        """Confirm text queries works properly."""
        # Text query case name.
        params = {"type": SEARCH_TYPES.RECAP, "q": "SUBPOENAS SERVED OFF"}
        # API
        await self._test_api_results_count(params, 1, "text query case name")

        # Text query description.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Amicus Curiae Lorem"}

        # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "text query description"
        )

        # Text query text.
        params = {"type": SEARCH_TYPES.RECAP, "q": "PACER Document Franklin"}

        # API
        await self._test_api_results_count(params, 1, "text query text")

        # Text query text judge.
        params = {"type": SEARCH_TYPES.RECAP, "q": "Thalassa Miller"}

        # More results expected in v3 since the results are not grouped.
        expected_results = 2 if self.version_api == "v3" else 1
        await self._test_api_results_count(
            params, expected_results, "text query judge"
        )


class RECAPSearchAPIV3Test(
    RECAPSearchAPICommonTests, ESIndexTestCase, TestCase, V4SearchAPIAssertions
):
    """RECAP Search API V3 Tests."""

    skip_common_tests = False

    @classmethod
    def setUpTestData(cls):
        cls.mock_date = now().replace(day=15, hour=0)
        with time_machine.travel(cls.mock_date, tick=False):
            super().setUpTestData()
            call_command(
                "cl_index_parent_and_child_docs",
                search_type=SEARCH_TYPES.RECAP,
                queue="celery",
                pk_offset=0,
                testing_mode=True,
            )

    async def test_party_name_filter(self) -> None:
        """Confirm party_name filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "Defendant Jane Roe",
        }

        # API, 2 result expected since RECAPDocuments are not grouped.
        await self._test_api_results_count(params, 2, "party_name")

    async def test_atty_name_filter(self) -> None:
        """Confirm atty_name filter works properly."""
        params = {"type": SEARCH_TYPES.RECAP, "atty_name": "Debbie Russell"}

        # API, 2 result expected since RECAPDocuments are not grouped.
        await self._test_api_results_count(params, 2, "atty_name")

    def test_docket_child_documents(self) -> None:
        """Confirm results contain the right number of child documents."""
        # Get results for a broad filter

        with self.captureOnCommitCallbacks(execute=True):
            rd_1 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="2",
                is_available=True,
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="3",
                is_available=True,
            )
            rd_3 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="4",
                is_available=True,
            )
            rd_4 = RECAPDocumentFactory(
                docket_entry=self.de,
                document_number="5",
                is_available=False,
            )

        params = {"type": SEARCH_TYPES.RECAP, "docket_number": "1:21-bk-1234"}
        # API
        async_to_sync(self._test_api_results_count)(params, 6, "docket_number")

        # Constraint filter:
        params = {
            "type": SEARCH_TYPES.RECAP,
            "docket_number": "1:21-bk-1234",
            "available_only": True,
        }
        # API
        async_to_sync(self._test_api_results_count)(
            params, 4, "docket_number + available_only"
        )
        rd_1.delete()
        rd_2.delete()
        rd_3.delete()
        rd_4.delete()

    async def test_advanced_queries(self) -> None:
        """Confirm advance queries works properly."""
        # Advanced query string, firm AND short_description
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": 'short_description:"Document attachment"',
        }
        # API
        await self._test_api_results_count(params, 1, "short_description")

        # Advanced query string, page_count OR document_type
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "page_count:5 OR document_type:Attachment",
        }
        # API
        await self._test_api_results_count(
            params, 2, "page_count OR document_type"
        )

        # Advanced query string, entry_date_filed NOT document_type
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "entry_date_filed:[2015-08-18T00:00:00Z TO 2015-08-20T00:00:00Z] NOT document_type:Attachment",
        }
        # API
        await self._test_api_results_count(
            params, 1, "page_count OR document_type"
        )

        # Advanced query string, "SUBPOENAS SERVED" NOT "OFF"
        params = {"type": SEARCH_TYPES.RECAP, "q": "SUBPOENAS SERVED NOT OFF"}

        # API
        await self._test_api_results_count(
            params, 2, '"SUBPOENAS SERVED" NOT "OFF"'
        )

    async def test_results_api_fields(self) -> None:
        """Confirm fields in RECAP Search API results."""
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_api.pk}",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_to_check = [
            "absolute_url",
            "assignedTo",
            "assigned_to_id",
            "attachment_number",
            "caseName",
            "cause",
            "court",
            "court_citation_string",
            "court_exact",
            "court_id",
            "dateArgued",
            "dateFiled",
            "dateTerminated",
            "description",
            "docketNumber",
            "docket_entry_id",
            "docket_id",
            "document_number",
            "document_type",
            "entry_date_filed",
            "entry_number",
            "filepath_local",
            "id",
            "is_available",
            "jurisdictionType",
            "juryDemand",
            "page_count",
            "referredTo",
            "referred_to_id",
            "short_description",
            "snippet",
            "suitNature",
            "timestamp",
        ]
        self.assertEqual(len(keys_to_check), len(recap_v3_keys))
        keys_count = len(r.data["results"][0])
        self.assertEqual(
            keys_count, len(keys_to_check), msg="Wrong number of keys."
        )
        content_to_compare = {"result": self.rd_api}
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_v3_keys,
            None,
            None,
        )

        # Confirm expected values for empty fields.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_empty_fields_api.pk}",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(recap_v3_keys))
        content_to_compare = {"result": self.rd_empty_fields_api}
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_v3_keys,
            None,
            None,
        )

    async def test_results_api_highlighted_fields(self) -> None:
        """Confirm highlighted fields in V3 RECAP Search API results."""
        # API HL enabled by default.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_api.pk} plain_text:(shown in the API)",
        }

        # RECAP Search type HL disabled.
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(recap_v3_keys))
        content_to_compare = {
            "result": self.rd_api,
            "snippet": "This a plain text to be <mark>shown in the API</mark>",
        }
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_v3_keys,
            None,
            None,
        )

    async def test_results_ordering(self) -> None:
        """Confirm results ordering works properly."""
        # Order by random order.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "random_123 desc",
        }
        # API
        await self._test_api_results_count(params, 3, "order random")

        # Order by entry_date_filed desc
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "entry_date_filed desc",
        }

        # API
        r = await self._test_api_results_count(params, 3, "order")
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")  # 2015, 8, 19
            < r.content.decode().index("12-1235"),  # 2014, 7, 19
            msg="'1:21-bk-1234' should come BEFORE '12-1235' when order_by entry_date_filed desc.",
        )

        params["type"] = SEARCH_TYPES.DOCKETS
        r = await self._test_api_results_count(params, 2, "order")
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")  # 2015, 8, 19
            < r.content.decode().index("12-1235"),  # 2014, 7, 19
            msg="'1:21-bk-1234' should come BEFORE '12-1235' when order_by entry_date_filed desc.",
        )

        # Order by entry_date_filed asc
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "entry_date_filed asc",
        }
        # API
        r = await self._test_api_results_count(params, 3, "order")
        self.assertTrue(
            r.content.decode().index("12-1235")  # 2014, 7, 19
            < r.content.decode().index("1:21-bk-1234"),  # 2015, 8, 19
            msg="'12-1235' should come BEFORE '1:21-bk-1234' when order_by entry_date_filed asc.",
        )

        params["type"] = SEARCH_TYPES.DOCKETS
        r = await self._test_api_results_count(params, 2, "order")
        self.assertTrue(
            r.content.decode().index("12-1235")  # 2014, 7, 19
            < r.content.decode().index("1:21-bk-1234"),  # 2015, 8, 19
            msg="'12-1235' should come BEFORE '1:21-bk-1234' when order_by entry_date_filed asc.",
        )

    async def test_api_results_date_filed_ordering(self) -> None:
        """Confirm api results date_filed ordering works properly.

        In the RECAP search type, the dateFiled sorting is converted to
        entry_date_filed.
        """
        # Order by dateFiled desc
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
        }
        # API
        r = await self._test_api_results_count(params, 3, "order")
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")  # edf: 2015, 8, 19
            < r.content.decode().index("12-1235"),  # edf: 2014, 7, 19
            msg="'12-1235' should come BEFORE '1:21-bk-1234' when order_by desc.",
        )

        params["type"] = SEARCH_TYPES.DOCKETS
        r = await self._test_api_results_count(params, 2, "order")
        self.assertTrue(
            r.content.decode().index("12-1235")  # dateFiled:2016, 8, 16
            < r.content.decode().index(
                "1:21-bk-1234"
            ),  # dateFiled:2015, 8, 16
            msg="'12-1235' should come BEFORE '1:21-bk-1234' when order_by desc.",
        )

        # Order by dateFiled asc
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled asc",
        }

        # API
        r = await self._test_api_results_count(params, 3, "order")
        self.assertTrue(
            r.content.decode().index("12-1235")  # edf: 2014, 7, 19
            < r.content.decode().index("1:21-bk-1234"),  # edf: 2015, 8, 19
            msg="'12-1235' should come BEFORE '1:21-bk-1234' when order_by asc.",
        )

        params["type"] = SEARCH_TYPES.DOCKETS
        r = await self._test_api_results_count(params, 2, "order")
        self.assertTrue(
            r.content.decode().index("1:21-bk-1234")  # dateFiled:2015, 8, 16
            < r.content.decode().index("12-1235"),  # dateFiled:2016, 8, 16
            msg="'1:21-bk-1234' should come BEFORE '12-1235' when order_by asc.",
        )

    async def test_api_d_type(self) -> None:
        """Confirm the DOCKETS search type works properly in the V3 API grouping results by docket_id."""
        # Order by dateFiled desc
        params = {
            "type": SEARCH_TYPES.DOCKETS,
        }
        total_unique_rds = (
            await RECAPDocument.objects.all()
            .order_by("docket_entry__docket__pk")
            .distinct("docket_entry__docket__pk")
            .acount()
        )
        # API
        r = await self._test_api_results_count(
            params, total_unique_rds, "DOCKETS search type"
        )
        self.assertEqual(
            r.data["count"],
            total_unique_rds,
            msg="Results count didn't match.",
        )


class DocketESResultSerializerTest(DocketESResultSerializer):
    """The serializer class for testing DOCKETS search type results.

    Includes a test_score field for testing purposes.
    """

    test_score = CharField(read_only=True)


class RECAPDocumentESResultSerializerTest(RECAPDocumentESResultSerializer):
    """The serializer class for testing RECAP_DOCUMENT search type results.

    Includes a test_score field for testing purposes.
    """

    test_score = CharField(read_only=True)


class RECAPESResultSerializerTest(RECAPESResultSerializer):
    """The serializer class for resting RECAP search type results.

    Includes a test_score field for testing purposes.
    """

    test_score = CharField(read_only=True)


RECAP_API_V4_COURT_LIST_KEY = "recap_search_api_v4:minimal-court-list"


# Patch the cached court list access to prevent inconsistent results from
# parallel test workers editing it.
@mock.patch(
    "cl.lib.courts.get_cache_key_for_court_list",
    new=lambda: RECAP_API_V4_COURT_LIST_KEY,
)
@mock.patch(
    "cl.search.signals.get_cache_key_for_court_list",
    new=lambda: RECAP_API_V4_COURT_LIST_KEY,
)
class RECAPSearchAPIV4Test(
    AuthenticatedClientMixin,
    RECAPSearchAPICommonTests,
    ESIndexTestCase,
    TestCase,
    V4SearchAPIAssertions,
):
    """RECAP Search API V4 Tests."""

    version_api = "v4"
    skip_common_tests = False

    @classmethod
    def setUpTestData(cls):
        # Clear anything from a previous run
        cache.delete(RECAP_API_V4_COURT_LIST_KEY)
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")
        cls.mock_date = now().replace(day=15, hour=0)
        with time_machine.travel(cls.mock_date, tick=False):
            super().setUpTestData()
            call_command(
                "cl_index_parent_and_child_docs",
                search_type=SEARCH_TYPES.RECAP,
                queue="celery",
                pk_offset=0,
                testing_mode=True,
            )
            # Index parties in ES.
            index_docket_parties_in_es.delay(cls.de_api.docket.pk)

    @staticmethod
    def _clean_micro_cache():
        r = get_redis_interface("CACHE")
        keys = r.keys(":1:search_results_cache_api_test:*")
        if keys:
            r.delete(*keys)

    @staticmethod
    def mock_merge_unavailable_fields_on_parent_document(*args, **kwargs):
        """Mock function that first deletes a specific RECAPDocument and then calls the original merge function with the provided arguments."""
        rd = RECAPDocument.objects.get(pacer_doc_id="rd_to_delete")
        rd.delete()
        return merge_unavailable_fields_on_parent_document(*args, **kwargs)

    @staticmethod
    def mock_set_results_highlights(results, search_type):
        """Intercepts set_results_highlights as a helper to append the test_score for testing purposes."""
        set_results_highlights(results, search_type)
        for result in results:
            if hasattr(result.meta, "sort"):
                result["test_score"] = result.meta.sort[0]

    async def _test_api_results_count(
        self, params, expected_count, field_name
    ):
        r = await self.async_client.get(
            reverse("search-list", kwargs={"version": "v4"}), params
        )
        got = len(r.data["results"])
        self.assertEqual(
            got,
            expected_count,
            msg=f"Did not get the right number of search results in API with {field_name} "
            "filter applied.\n"
            f"Expected: {expected_count}\n"
            f"     Got: {got}\n\n"
            f"Params were: {params}",
        )
        return r

    async def test_case_name_filter(self) -> None:
        """Confirm case_name filter works properly."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "SUBPOENAS SERVED OFF",
        }
        # API, 2 result expected since RECAPDocuments are not grouped.
        await self._test_api_results_count(params, 1, "case_name")

    async def test_results_api_fields(self) -> None:
        """Confirm fields in V4 RECAP Search API results."""
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_api.pk}",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(recap_type_v4_api_keys))
        rd_keys_count = len(r.data["results"][0]["recap_documents"][0])
        self.assertEqual(rd_keys_count, len(recap_document_v4_api_keys))
        content_to_compare = {"result": self.rd_api, "V4": True}
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_type_v4_api_keys,
            recap_document_v4_api_keys,
            v4_recap_meta_keys,
        )

    async def test_capital_case_not_in_api_results(self) -> None:
        """capital_case isn't exposed in V4 RECAP results yet: not on the docket, its nested documents, or RECAP document results.

        The SCOTUS search API (#8153) adds it.
        """
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_api.pk}",
        }
        r = await self._test_api_results_count(search_params, 1, "type r")
        docket_result = r.data["results"][0]
        self.assertNotIn("capital_case", docket_result)
        self.assertNotIn("capital_case", docket_result["recap_documents"][0])

        search_params["type"] = SEARCH_TYPES.RECAP_DOCUMENT
        r = await self._test_api_results_count(search_params, 1, "type rd")
        self.assertNotIn("capital_case", r.data["results"][0])

    async def test_results_api_empty_fields(self) -> None:
        """Confirm empty fields values in V4 RECAP Search API results."""
        # Confirm expected values for empty fields.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_empty_fields_api.pk}",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")

        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(recap_type_v4_api_keys))
        rd_keys_count = len(r.data["results"][0]["recap_documents"][0])
        self.assertEqual(rd_keys_count, len(recap_document_v4_api_keys))
        content_to_compare = {"result": self.rd_empty_fields_api, "V4": True}
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_type_v4_api_keys,
            recap_document_v4_api_keys,
            v4_recap_meta_keys,
        )

        # Query a docket with no filings.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"docket_id:{self.empty_docket_api.pk}",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(recap_type_v4_api_keys))
        recap_documents = r.data["results"][0].get("recap_documents")
        self.assertEqual(recap_documents, [])

    async def test_results_api_highlighted_fields(self) -> None:
        """Confirm highlighted fields in V4 RECAP Search API results."""
        # API HL disabled.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{self.rd_api.pk} cause:(401 Civil) court_citation_string:Appeals juryDemand:Plaintiff short_description:(Order Letter) plain_text:(shown in the API)",
            "assigned_to": "George",
            "referred_to": "George",
            "case_name": "America vs API",
            "docket_number": "1:24-bk-0000",
            "nature_of_suit": "569",
            "description": "MOTION for Leave",
        }

        # RECAP Search type HL disabled.
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(recap_type_v4_api_keys))
        rd_keys_count = len(r.data["results"][0]["recap_documents"][0])
        self.assertEqual(rd_keys_count, len(recap_document_v4_api_keys))
        content_to_compare = {"result": self.rd_api, "V4": True}
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_type_v4_api_keys,
            recap_document_v4_api_keys,
            v4_recap_meta_keys,
        )

        # RECAP_DOCUMENT Search type HL disabled.
        search_params["type"] = SEARCH_TYPES.RECAP_DOCUMENT
        r = await self._test_api_results_count(search_params, 1, "API fields")
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_document_v4_api_keys,
            None,
            v4_meta_keys,
        )

        # RECAP Search type HL enabled.
        search_params["type"] = SEARCH_TYPES.RECAP
        search_params["highlight"] = True
        r = await self._test_api_results_count(search_params, 1, "API fields")
        content_to_compare = {
            "result": self.rd_api,
            "V4": True,
            "assignedTo": "<mark>George</mark> Doe II",
            "caseName": "<mark>America</mark> <mark>vs</mark> <mark>API</mark> Lorem",
            "cause": "<mark>401</mark> <mark>Civil</mark>",
            "court_citation_string": "<mark>Appeals</mark>. CA9.",
            "docketNumber": "<mark>1:24-bk-0000</mark>",
            "juryDemand": "<mark>Plaintiff</mark>",
            "referredTo": "<mark>George</mark> Doe II",
            "suitNature": "<mark>569</mark>",
            "description": "<mark>MOTION</mark> <mark>for</mark> <mark>Leave</mark> Lorem vs America",
            "short_description": "<mark>Order Letter</mark>",
            "snippet": "This a plain text to be <mark>shown in the API</mark>",
        }
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_type_v4_api_keys,
            recap_document_v4_api_keys,
            v4_recap_meta_keys,
        )

        # RECAP_DOCUMENT Search type HL enabled.
        search_params["type"] = SEARCH_TYPES.RECAP_DOCUMENT
        r = await self._test_api_results_count(search_params, 1, "API fields")
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_document_v4_api_keys,
            None,
            v4_meta_keys,
        )

        # Match all query RECAP Search type HL disabled, get snippet from DB.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "dateFiled desc",
            "highlight": False,
        }
        with override_settings(NO_MATCH_HL_SIZE=50):
            r = await self._test_api_results_count(
                search_params, 5, "API fields"
            )
        content_to_compare = {
            "result": self.rd_2,
            "snippet": "Mauris iaculis, leo sit amet hendrerit vehicula, M",
            "V4": True,
        }
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_type_v4_api_keys,
            recap_document_v4_api_keys,
            v4_recap_meta_keys,
        )

        # Match all query RECAP Search type HL enabled, get snippet from ES.
        search_params["highlight"] = True
        with override_settings(NO_MATCH_HL_SIZE=50):
            r = await self._test_api_results_count(
                search_params, 5, "API fields"
            )
        content_to_compare = {
            "result": self.rd_2,
            "snippet": "Mauris iaculis, leo sit amet hendrerit vehicula, Maecenas",
            "V4": True,
        }
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_type_v4_api_keys,
            recap_document_v4_api_keys,
            v4_recap_meta_keys,
        )

        # Match all query RECAP_DOCUMENT type HL enabled, get snippet from DB.
        search_params = {
            "type": SEARCH_TYPES.RECAP_DOCUMENT,
            "order_by": "dateFiled desc",
            "highlight": False,
        }
        with override_settings(NO_MATCH_HL_SIZE=50):
            r = await self._test_api_results_count(
                search_params, 5, "API fields"
            )
        content_to_compare = {
            "result": self.rd_2,
            "snippet": "Mauris iaculis, leo sit amet hendrerit vehicula, M",
            "V4": True,
        }
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_document_v4_api_keys,
            None,
            v4_meta_keys,
        )

        # Match all query RECAP_DOCUMENTtype HL enabled, get snippet from ES.
        search_params["highlight"] = True
        with override_settings(NO_MATCH_HL_SIZE=50):
            r = await self._test_api_results_count(
                search_params, 5, "API fields"
            )
        content_to_compare = {
            "result": self.rd_2,
            "snippet": "Mauris iaculis, leo sit amet hendrerit vehicula, Maecenas",
            "V4": True,
        }
        await self._test_api_fields_content(
            r,
            content_to_compare,
            recap_document_v4_api_keys,
            None,
            v4_meta_keys,
        )

    def test_date_filed_sorting_function_score(self) -> None:
        """Test if the function score used for the dateFiled sorting in the V4 of the RECAP Search API works as expected."""
        with self.captureOnCommitCallbacks(execute=True):
            # This Docket will be matched only by its RECAPDocument.
            docket_entry_recent = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Lorem Ipsum",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2024, 2, 23),
                date_filed=datetime.date(2022, 2, 23),
            )
            RECAPDocumentFactory(
                docket_entry=docket_entry_recent,
                description="SUBPOENAS SERVED NEW",
            )
            docket_old = DocketFactory(
                case_name="SUBPOENAS SERVED OLD",
                source=Docket.RECAP,
                date_filed=datetime.date(1732, 2, 23),
            )
            docket_null_date_filed = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED NULL",
                source=Docket.RECAP,
            )

        # Query string, order by dateFiled desc
        search_params = {
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
            "highlight": False,
        }

        params_date_filed_asc = search_params.copy()
        params_date_filed_asc["order_by"] = "dateFiled asc"

        params_entry_date_filed_asc = search_params.copy()
        params_entry_date_filed_asc["order_by"] = "entry_date_filed asc"

        params_match_all_date_filed_desc = search_params.copy()
        del params_match_all_date_filed_desc["q"]
        params_match_all_date_filed_desc["order_by"] = "dateFiled desc"

        params_match_all_date_filed_asc = search_params.copy()
        del params_match_all_date_filed_asc["q"]
        params_match_all_date_filed_asc["order_by"] = "dateFiled asc"

        params_match_all_entry_date_filed_asc = search_params.copy()
        del params_match_all_entry_date_filed_asc["q"]
        params_match_all_entry_date_filed_asc["order_by"] = (
            "entry_date_filed asc"
        )

        test_cases = [
            {
                "name": "Query string, order by dateFiled desc",
                "search_params": search_params,
                "expected_order": [
                    docket_entry_recent.docket.pk,  # 2024/02/23
                    self.de_1.docket.pk,  # 2016/08/16
                    self.de.docket.pk,  # 2015/8/16
                    docket_old.pk,  # 1732/2/23
                    docket_null_date_filed.pk,  # Null date_filed, pk 1
                ],
            },
            {
                "name": "Query string, order by dateFiled asc",
                "search_params": params_date_filed_asc,
                "expected_order": [
                    docket_old.pk,  # 1732/2/23
                    self.de.docket.pk,  # 2015/8/16
                    self.de_1.docket.pk,  # 2016/08/16
                    docket_entry_recent.docket.pk,  # 2024/02/23
                    docket_null_date_filed.pk,  # Null date_filed, pk 1
                ],
            },
            {
                "name": "Match all query, order by dateFiled desc",
                "search_params": params_match_all_date_filed_desc,
                "expected_order": [
                    docket_entry_recent.docket.pk,  # 2024/2/23
                    self.de_1.docket.pk,  # 2016/8/16
                    self.de_api.docket.pk,  # 2016/4/16
                    self.de.docket.pk,  # 2015/8/16
                    docket_old.pk,  # 1732/2/23
                    docket_null_date_filed.pk,  # Null date_filed, pk 3
                    self.empty_docket_api.pk,  # Null date_filed, pk 2
                    self.de_empty_fields_api.docket.pk,  # Null date_filed, pk 1
                ],
            },
            {
                "name": "Match all query, order by dateFiled asc",
                "search_params": params_match_all_date_filed_asc,
                "expected_order": [
                    docket_old.pk,  # 1732/2/23
                    self.de.docket.pk,  # 2015/8/16
                    self.de_api.docket.pk,  # 2016/4/16
                    self.de_1.docket.pk,  # 2016/8/16
                    docket_entry_recent.docket.pk,  # 2024/2/23
                    docket_null_date_filed.pk,  # Null date_filed, pk 3
                    self.empty_docket_api.pk,  # Null date_filed, pk 2
                    self.de_empty_fields_api.docket.pk,  # Null date_filed, pk 1
                ],
            },
            {
                "name": "Query string, order by entry_date_filed asc",
                "search_params": params_entry_date_filed_asc,
                "expected_order": [
                    self.de_1.docket.pk,  # 2014/7/19
                    self.de.docket.pk,  # 2015/8/16
                    docket_entry_recent.docket.pk,  # 2022/2/23
                    docket_null_date_filed.pk,  # Null date_filed, pk 3
                    docket_old.pk,  # 1732/2/23 No RD, pk 2
                ],
            },
            {
                "name": "Match all query, order by  entry_date_filed asc",
                "search_params": params_match_all_entry_date_filed_asc,
                "expected_order": [
                    self.de_1.docket.pk,  # 2014/7/19
                    self.de.docket.pk,  # 2015/8/16
                    self.de_api.docket.pk,  # 2020/8/19
                    docket_entry_recent.docket.pk,  # 2022/2/23
                    self.de_empty_fields_api.docket.pk,  # Null entry_date_filed but RD document, pk 1
                    docket_null_date_filed.pk,  # No RD, pk 4 *
                    docket_old.pk,  # No RD, pk 3 *
                    self.empty_docket_api.pk,  # Null entry_date_filed, pk 2 *
                ],
            },
        ]

        search_types = [SEARCH_TYPES.RECAP, SEARCH_TYPES.DOCKETS]
        for search_type in search_types:
            for test in test_cases:
                test["search_params"]["type"] = search_type
                self._test_results_ordering(test, "docket_id")

        with self.captureOnCommitCallbacks(execute=True):
            docket_entry_recent.docket.delete()
            docket_old.delete()
            docket_null_date_filed.delete()

    @override_settings(SEARCH_API_PAGE_SIZE=1)
    @mock.patch.object(
        SearchV4ViewSet,
        "search_serializers",
        _ESResultSerializers(
            recap=_ESResultSerializer(
                document=DocketDocument,
                serializer=RECAPESResultSerializerTest,
            ),
            docket=_ESResultSerializer(
                document=DocketDocument,
                serializer=DocketESResultSerializerTest,
            ),
            recap_document=_ESResultSerializer(
                document=DocketDocument,
                serializer=RECAPDocumentESResultSerializerTest,
            ),
            opinion=_ESResultSerializer(
                document=OpinionClusterDocument,
                serializer=OpinionClusterESResultSerializer,
            ),
            person=_ESResultSerializer(
                document=PersonDocument,
                serializer=PersonESResultSerializer,
            ),
            oral_argument=_ESResultSerializer(
                document=AudioDocument,
                serializer=OAESResultSerializer,
            ),
        ),
    )
    @mock.patch(
        "cl.search.api_utils.set_results_highlights",
        side_effect=mock_set_results_highlights,
    )
    def test_stable_scores_date_sort(
        self, mock_set_results_highlights
    ) -> None:
        """Test if the function's score remains stable when used for sorting by dateFiled asc and entry_date_filed asc across pagination, avoiding the impact of time running on the scores."""
        # Query string, order by dateFiled desc
        search_params = {
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled asc",
            "highlight": False,
        }

        # string query date_filed asc
        date_filed_asc_string_query = search_params
        # match_all query date_filed asc
        date_filed_asc_match_all = search_params.copy()
        del date_filed_asc_match_all["q"]
        # string query entry_date_filed asc
        entry_filed_asc_string_query = search_params.copy()
        entry_filed_asc_string_query["order_by"] = "entry_date_filed asc"
        # match_all query entry_date_filed asc
        entry_filed_asc_match_all = entry_filed_asc_string_query.copy()
        del entry_filed_asc_match_all["q"]

        tests_params = [
            date_filed_asc_string_query,
            date_filed_asc_match_all,
            entry_filed_asc_string_query,
            entry_filed_asc_match_all,
        ]
        # Generate tests for all the search types.
        all_tests = []

        for test_param in tests_params:
            for search_type in [
                SEARCH_TYPES.RECAP,
                SEARCH_TYPES.DOCKETS,
                SEARCH_TYPES.RECAP_DOCUMENT,
            ]:
                test_param_copy = test_param.copy()
                test_param_copy["type"] = search_type
                all_tests.append(test_param_copy)

        original_datetime = now().replace(day=1, hour=5, minute=0)
        for search_params in all_tests:
            with (
                self.subTest(
                    search_params=search_params, msg="Test stable scores."
                ),
                time_machine.travel(original_datetime, tick=False) as traveler,
            ):
                # Two first-page requests (no cursor) made on the same day will
                # now have consistent scores because scores are now computed
                # based on the same day's date.
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                date_score_1 = r.data["results"][0]["test_score"]

                traveler.shift(datetime.timedelta(minutes=1))
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                date_score_2 = r.data["results"][0]["test_score"]
                self.assertEqual(date_score_1, date_score_2)

                # Two first-page requests (no cursor) made on different days
                # will present scores variations, due to it being a different
                # day and date_filed and entry_date_filed are day granular.
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                date_score_1 = r.data["results"][0]["test_score"]

                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                date_score_2 = r.data["results"][0]["test_score"]

                self.assertNotEqual(date_score_2, date_score_1)

                # Two next_page requests preserve the same scores even thought
                # they are executed on different days. Since scores are computed
                # base on the cursor context date.
                next_page = r.data["next"]
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(next_page)
                date_score_next_1 = r.data["results"][0]["test_score"]

                # Two next_page requests preserve the same scores even though
                # they are executed on different days. Since scores are computed
                # based on the cursor context date.
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(next_page)
                date_score_next_2 = r.data["results"][0]["test_score"]
                previous_page = r.data["previous"]
                self.assertEqual(date_score_next_1, date_score_next_2)

                # Now, going to the previous page, the score should be the same
                # as the first request that showed the document.
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(previous_page)
                date_score_previous_2 = r.data["results"][0]["test_score"]
                self.assertEqual(date_score_2, date_score_previous_2)

    @override_settings(SEARCH_API_PAGE_SIZE=1)
    @mock.patch.object(
        SearchV4ViewSet,
        "search_serializers",
        _ESResultSerializers(
            recap=_ESResultSerializer(
                document=DocketDocument,
                serializer=RECAPESResultSerializerTest,
            ),
            docket=_ESResultSerializer(
                document=DocketDocument,
                serializer=DocketESResultSerializerTest,
            ),
            recap_document=_ESResultSerializer(
                document=DocketDocument,
                serializer=RECAPDocumentESResultSerializerTest,
            ),
            opinion=_ESResultSerializer(
                document=OpinionClusterDocument,
                serializer=OpinionClusterESResultSerializer,
            ),
            person=_ESResultSerializer(
                document=PersonDocument,
                serializer=PersonESResultSerializer,
            ),
            oral_argument=_ESResultSerializer(
                document=AudioDocument,
                serializer=OAESResultSerializer,
            ),
        ),
    )
    @mock.patch(
        "cl.search.api_utils.set_results_highlights",
        side_effect=mock_set_results_highlights,
    )
    def test_stable_results_decay_relevance_score_sorting(
        self, mock_set_results_highlights
    ) -> None:
        """Test whether result scores remain stable across pagination when using the custom decay relevance function, avoiding the impact of time on the scores."""
        # Query string, order by score desc
        search_params = {
            "q": "SUBPOENAS SERVED",
            "order_by": "score desc",
            "highlight": False,
        }

        # string query score asc
        score_asc_string_query = search_params
        # match_all query score asc
        score_asc_match_all = search_params.copy()
        del score_asc_match_all["q"]

        tests_params = [
            score_asc_string_query,
            score_asc_match_all,
        ]
        # Generate tests for all the search types.
        all_tests = []
        for test_param in tests_params:
            for search_type in [
                SEARCH_TYPES.RECAP,
                SEARCH_TYPES.DOCKETS,
                SEARCH_TYPES.RECAP_DOCUMENT,
            ]:
                test_param_copy = test_param.copy()
                test_param_copy["type"] = search_type
                all_tests.append(test_param_copy)

        original_datetime = now().replace(day=1, hour=5, minute=0)
        for search_params in all_tests:
            with (
                self.subTest(
                    search_params=search_params, msg="Test stable scores."
                ),
                time_machine.travel(original_datetime, tick=False) as traveler,
            ):
                # Two first-page requests (no cursor) made on the same day will
                # now have consistent scores because scores are now computed
                # based on the same day's date.
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                bm25_score_1 = r.data["results"][0]["test_score"]

                traveler.shift(datetime.timedelta(minutes=1))
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                bm25_score_2 = r.data["results"][0]["test_score"]
                self.assertEqual(bm25_score_1, bm25_score_2)

                # Two first-page requests (no cursor) made on different days
                # will present scores variations, due to it being a different
                # day.
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                bm25_score_1 = r.data["results"][0]["test_score"]

                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                bm25_score_2 = r.data["results"][0]["test_score"]

                self.assertNotEqual(bm25_score_2, bm25_score_1)

                # Two next_page requests preserve the same scores even thought
                # they are executed on different days. Since scores are computed
                # base on the cursor context date.
                next_page = r.data["next"]
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(next_page)
                bm25_score_next_1 = r.data["results"][0]["test_score"]

                # Two next_page requests preserve the same scores even though
                # they are executed on different days. Since scores are computed
                # based on the cursor context date.
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(next_page)
                bm25_score_next_2 = r.data["results"][0]["test_score"]
                previous_page = r.data["previous"]
                self.assertEqual(bm25_score_next_1, bm25_score_next_2)

                # Now, going to the previous page, the score should be the same
                # as the first request that showed the document.
                traveler.shift(datetime.timedelta(days=1))
                r = self.client.get(previous_page)
                bm25_score_previous_2 = r.data["results"][0]["test_score"]
                self.assertEqual(bm25_score_2, bm25_score_previous_2)

    @override_settings(SEARCH_API_PAGE_SIZE=6)
    def test_recap_results_cursor_api_pagination_for_r_type(self) -> None:
        """Test cursor pagination for V4 RECAP Search API."""
        created_dockets = []
        dockets_to_create = 20
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(dockets_to_create):
                docket_entry = DocketEntryFactory(
                    docket__source=Docket.RECAP,
                )
                RECAPDocumentFactory(
                    docket_entry=docket_entry,
                )
                created_dockets.append(docket_entry.docket)

        total_dockets = Docket.objects.all().count()
        total_rds = RECAPDocument.objects.all().count()
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "score desc",
            "highlight": False,
        }
        tests = [
            {
                "results": 6,
                "count_exact": total_dockets,
                "document_count": total_rds,
                "next": True,
                "previous": False,
            },
            {
                "results": 6,
                "count_exact": total_dockets,
                "document_count": total_rds,
                "next": True,
                "previous": True,
            },
            {
                "results": 6,
                "count_exact": total_dockets,
                "document_count": total_rds,
                "next": True,
                "previous": True,
            },
            {
                "results": 6,
                "count_exact": total_dockets,
                "document_count": total_rds,
                "next": True,
                "previous": True,
            },
            {
                "results": 1,
                "count_exact": total_dockets,
                "document_count": total_rds,
                "next": False,
                "previous": True,
            },
        ]
        order_types = [
            "score desc",
            "dateFiled desc",
            "dateFiled asc",
            "entry_date_filed asc",
            "entry_date_filed desc",
        ]
        for order_type in order_types:
            # Test forward pagination.
            next_page = None
            all_document_ids = []
            ids_per_page = []
            current_page = None
            with self.subTest(order_type=order_type, msg="Sorting order."):
                search_params["order_by"] = order_type
                for test in tests:
                    with self.subTest(test=test, msg="forward pagination"):
                        if not next_page:
                            r = self.client.get(
                                reverse(
                                    "search-list", kwargs={"version": "v4"}
                                ),
                                search_params,
                            )
                        else:
                            r = self.client.get(next_page)
                        # Test page variables.
                        next_page, _, current_page = self._test_page_variables(
                            r, test, current_page, search_params["type"]
                        )
                        ids_in_page = set()
                        for result in r.data["results"]:
                            all_document_ids.append(result["docket_id"])
                            ids_in_page.add(result["docket_id"])
                        ids_per_page.append(ids_in_page)

                # Confirm all the documents were shown when paginating forwards.
                self.assertEqual(
                    len(all_document_ids),
                    total_dockets,
                    msg="Wrong number of dockets.",
                )

                # Test backward pagination.
                tests_backward = tests.copy()
                tests_backward.reverse()
                previous_page = None
                all_ids_prev = []
                for test in tests_backward:
                    with self.subTest(test=test, msg="backward pagination"):
                        if not previous_page:
                            r = self.client.get(current_page)
                        else:
                            r = self.client.get(previous_page)

                        # Test page variables.
                        _, previous_page, current_page = (
                            self._test_page_variables(
                                r, test, current_page, search_params["type"]
                            )
                        )
                        ids_in_page_got = set()
                        for result in r.data["results"]:
                            all_ids_prev.append(result["docket_id"])
                            ids_in_page_got.add(result["docket_id"])
                        current_page_ids_prev = ids_per_page.pop()
                        # Check if IDs obtained with forward pagination match
                        # the IDs obtained when paginating backwards.
                        self.assertEqual(
                            current_page_ids_prev,
                            ids_in_page_got,
                            msg="Wrong dockets.",
                        )

                # Confirm all the documents were shown when paginating backwards.
                self.assertEqual(
                    len(all_ids_prev),
                    total_dockets,
                    msg="Wrong number of dockets.",
                )

        with self.captureOnCommitCallbacks(execute=True):
            # Remove Docket objects to avoid affecting other tests.
            for created_docket in created_dockets:
                created_docket.delete()

    def test_recap_cursor_api_pagination_count(self) -> None:
        """Test cursor pagination count for V4 RECAP Search API."""
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "score desc",
            "highlight": False,
        }
        total_dockets = Docket.objects.all().count()
        total_rds = RECAPDocument.objects.all().count()

        ## Get count from cardinality.
        with override_settings(ELASTICSEARCH_MAX_RESULT_COUNT=total_dockets):
            # RECAP Search request, count dockets.
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertEqual(
                r.data["count"],
                total_dockets,
                msg="Results count didn't match.",
            )
            self.assertEqual(
                r.data["document_count"],
                total_rds,
                msg="Document count didn't match.",
            )

            # DOCKETS Search request, count dockets.
            search_params["type"] = SEARCH_TYPES.DOCKETS
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertEqual(
                r.data["count"],
                total_dockets,
                msg="Results count didn't match.",
            )
            self.assertNotIn(
                "document_count",
                r.data,
                msg="Document count should not be present.",
            )

        with override_settings(ELASTICSEARCH_MAX_RESULT_COUNT=total_rds):
            # RECAP_DOCUMENT Search request, count RDs.
            search_params["type"] = SEARCH_TYPES.RECAP_DOCUMENT
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertEqual(
                r.data["count"],
                total_rds,
                msg="Results count didn't match.",
            )
            self.assertNotIn(
                "document_count",
                r.data,
                msg="Document count should not be present.",
            )

        ## Get count from main query.
        with override_settings(
            ELASTICSEARCH_MAX_RESULT_COUNT=total_dockets + 1
        ):
            # RECAP Search request, count dockets.
            search_params["type"] = SEARCH_TYPES.RECAP
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertEqual(
                r.data["count"],
                total_dockets,
                msg="Results count didn't match.",
            )
            # Document count is always retrieved from a cardinality query.
            self.assertEqual(
                r.data["document_count"],
                total_rds,
                msg="Document count didn't match.",
            )

            # DOCKETS Search request, count dockets.
            search_params["type"] = SEARCH_TYPES.DOCKETS
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertEqual(
                r.data["count"],
                total_dockets,
                msg="Results count didn't match.",
            )
            self.assertNotIn(
                "document_count",
                r.data,
                msg="Document count should not be present.",
            )

        with override_settings(ELASTICSEARCH_MAX_RESULT_COUNT=total_rds + 1):
            # RECAP_DOCUMENT Search request, count RDs.
            search_params["type"] = SEARCH_TYPES.RECAP_DOCUMENT
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertEqual(
                r.data["count"],
                total_rds,
                msg="Results count didn't match.",
            )
            self.assertNotIn(
                "document_count",
                r.data,
                msg="Document count should not be present.",
            )

    def test_recap_cursor_api_pagination_next_and_previous_page(self) -> None:
        """Test cursor pagination previous_page for V4 RECAP Search API."""
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "score desc",
            "highlight": False,
        }
        total_dockets = Docket.objects.all().count()

        # Fewer results than page_size, no next page, no previous page.
        with override_settings(SEARCH_API_PAGE_SIZE=total_dockets + 1):
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            self.assertIsNone(r.data["next"], msg="Next page doesn't match")
            self.assertIsNone(
                r.data["previous"], msg="Next page doesn't match"
            )

        with override_settings(SEARCH_API_PAGE_SIZE=total_dockets - 1):
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            # No previous page link since we're in the first page, but next.
            self.assertIsNone(
                r.data["previous"], msg="Previous page doesn't macht"
            )
            next_page = r.data["next"]
            self.assertTrue(next_page, msg="Next page doesn't macht")

            # Go to next page, not next page but previous.
            r = self.client.get(next_page)
            self.assertIsNone(r.data["next"], msg="Next page doesn't macht")
            previous_page = r.data["previous"]
            self.assertTrue(previous_page, msg="Previous page doesn't macht")

            # Go back to previous page, first page no previous page but next.
            r = self.client.get(previous_page)
            self.assertTrue(r.data["next"], msg="Next page doesn't macht")
            self.assertIsNone(
                r.data["previous"], msg="Previous page doesn't macht"
            )

    def test_recap_cursor_results_equals_page_size(self) -> None:
        """Test cursor pagination previous and next page when the number of equals the page_size."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(source=Docket.RECAP)

        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "score desc",
            "highlight": False,
        }
        total_dockets = Docket.objects.all().count()
        page_size = int(total_dockets / 2)
        with override_settings(SEARCH_API_PAGE_SIZE=page_size):
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            # No previous page link since we're in the first page, but next.
            self.assertIsNone(
                r.data["previous"], msg="Previous page doesn't macht"
            )
            next_page = r.data["next"]
            self.assertTrue(next_page, msg="Next page doesn't macht")

            # Go to next page, previous page but no next since results in page
            # are equal to page_size.
            r = self.client.get(next_page)
            previous_page = r.data["previous"]
            self.assertTrue(previous_page, msg="Previous page doesn't macht")
            self.assertEqual(len(r.data["results"]), page_size)
            self.assertIsNone(r.data["next"], msg="Next page doesn't macht")

            # Go back previous page, next page but no previous since results in
            # page are equal to page_size.
            r = self.client.get(previous_page)
            self.assertIsNone(
                r.data["previous"], msg="Previous page doesn't macht"
            )
            self.assertEqual(len(r.data["results"]), page_size)
            self.assertTrue(r.data["next"], msg="Next page doesn't macht")

        with self.captureOnCommitCallbacks(execute=True):
            docket.delete()

    @override_settings(SEARCH_API_PAGE_SIZE=2)
    def test_recap_cursor_results_consistency(self) -> None:
        """Test cursor pagination results consistency when documents are indexed or removed."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 1",
                source=Docket.RECAP,
                date_filed=datetime.date(2023, 2, 23),
            )
            docket_1 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 2",
                source=Docket.RECAP,
                date_filed=datetime.date(2022, 2, 23),
            )

        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
            "highlight": False,
        }

        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            search_params,
        )
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(r.data["count"], 4)
        self.assertEqual(r.data["document_count"], 3)
        next_page = r.data["next"]
        with self.captureOnCommitCallbacks(execute=True):
            docket_0 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 0",
                source=Docket.RECAP,
                date_filed=datetime.date(2024, 2, 23),
            )

        ids_in_previous_page = {docket.pk, docket_1.pk, docket_0.pk}
        r = self.client.get(next_page)
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)

        current_page_ids = set()
        for result in r.data["results"]:
            current_page_ids.add(result["docket_id"])

        # No Dockets from the previous page are shown in the next page.
        self.assertFalse(ids_in_previous_page & current_page_ids)

        with self.captureOnCommitCallbacks(execute=True):
            docket_0.delete()

        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            search_params,
        )
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(r.data["count"], 4)
        self.assertEqual(r.data["document_count"], 3)
        next_page = r.data["next"]

        with self.captureOnCommitCallbacks(execute=True):
            docket_3 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 3",
                source=Docket.RECAP,
                date_filed=datetime.date(2017, 2, 23),
            )

        r = self.client.get(next_page)
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        self.assertTrue(r.data["next"])

        current_page_ids = set()
        for result in r.data["results"]:
            current_page_ids.add(result["docket_id"])

        expected_ids = {docket_3.pk, self.de_1.docket.pk}
        # No Dockets from the previous page are shown in the next page.
        self.assertEqual(expected_ids, current_page_ids)

        next_page = r.data["next"]
        r = self.client.get(next_page)
        self.assertEqual(len(r.data["results"]), 1)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        self.assertIsNone(r.data["next"])
        self.assertEqual(r.data["results"][0]["docket_id"], self.de.docket.pk)

        with self.captureOnCommitCallbacks(execute=True):
            docket.delete()
            docket_1.delete()
            docket_3.delete()

    @override_settings(
        SEARCH_API_PAGE_SIZE=2, ELASTICSEARCH_API_MICRO_CACHE_ENABLED=True
    )
    @mock.patch(
        "cl.search.api_utils.get_micro_cache_key",
        return_value="search_results_cache_api_test:",
    )
    @mock.patch(
        "cl.search.api_utils.CursorESList.perform_es_query",
        autospec=True,
        wraps=CursorESList.perform_es_query,
    )
    def test_recap_micro_cache_for_search_api(
        self, mock_es_query, mock_cache_key
    ) -> None:
        """Assert micro-cache for search API results behaves properly."""
        self._clean_micro_cache()

        with self.captureOnCommitCallbacks(execute=True):
            docket_0 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 0",
                source=Docket.RECAP,
                date_filed=datetime.date(2024, 2, 23),
            )
            docket = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 1",
                source=Docket.RECAP,
                date_filed=datetime.date(2023, 2, 23),
            )
            docket_1 = DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED 2",
                source=Docket.RECAP,
                date_filed=datetime.date(2022, 2, 23),
            )

        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
            "highlight": True,
        }

        # Page 1
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            search_params,
        )

        p1_first_result_id = r.data["results"][0]["docket_id"]
        self.assertEqual(mock_es_query.call_count, 1)

        self.assertEqual(len(r.data["results"]), 2)
        self.assertIn("<mark>", r.data["results"][0]["caseName"])
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        next_page = r.data["next"]

        first_page_ids = {result["docket_id"] for result in r.data["results"]}

        # Page 2
        r = self.client.get(next_page)
        p2_first_result_id = r.data["results"][0]["docket_id"]
        self.assertEqual(mock_es_query.call_count, 2)
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        next_page = r.data["next"]

        second_page_ids = {result["docket_id"] for result in r.data["results"]}

        # No Dockets from the previous page are shown in the next page.
        self.assertFalse(second_page_ids & first_page_ids)

        # Page 3
        r = self.client.get(next_page)
        p3_first_result_id = r.data["results"][0]["docket_id"]
        self.assertEqual(mock_es_query.call_count, 3)
        self.assertEqual(len(r.data["results"]), 1)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        self.assertFalse(r.data["next"])

        third_page_ids = {result["docket_id"] for result in r.data["results"]}

        # No Dockets from the previous page are shown in the next page.
        self.assertFalse(second_page_ids & third_page_ids)

        # Cached requests.
        # Page 3
        r = self.client.get(next_page)
        # An ES request shouldn’t be made.
        self.assertEqual(mock_es_query.call_count, 3)
        previous_page = r.data["previous"]
        self.assertEqual(len(r.data["results"]), 1)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        self.assertFalse(r.data["next"])
        self.assertTrue(previous_page)
        cached_third_page_ids = {
            result["docket_id"] for result in r.data["results"]
        }
        # Confirm that the content and order match in the cached response.
        self.assertEqual(third_page_ids, cached_third_page_ids)
        self.assertEqual(p3_first_result_id, r.data["results"][0]["docket_id"])

        # Page 2
        r = self.client.get(previous_page)
        # An ES request shouldn’t be made.
        self.assertEqual(mock_es_query.call_count, 3)
        previous_page = r.data["previous"]
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        self.assertTrue(r.data["next"])
        self.assertTrue(previous_page)
        cached_second_page_ids = {
            result["docket_id"] for result in r.data["results"]
        }

        # Confirm that the content and order match in the cached response.
        self.assertEqual(p2_first_result_id, r.data["results"][0]["docket_id"])
        self.assertEqual(second_page_ids, cached_second_page_ids)

        # Page 1
        r = self.client.get(previous_page)
        # An ES request shouldn’t be made.
        self.assertEqual(mock_es_query.call_count, 3)
        self.assertEqual(len(r.data["results"]), 2)
        self.assertIn("<mark>", r.data["results"][0]["caseName"])
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(r.data["document_count"], 3)
        self.assertTrue(r.data["next"])
        self.assertFalse(r.data["previous"])
        cached_first_page_ids = {
            result["docket_id"] for result in r.data["results"]
        }

        # Confirm that the content and order match in the cached response.
        self.assertEqual(first_page_ids, cached_first_page_ids)
        self.assertEqual(p1_first_result_id, r.data["results"][0]["docket_id"])

        with self.captureOnCommitCallbacks(execute=True):
            docket_0.delete()
            docket_1.delete()
            docket.delete()

        self._clean_micro_cache()

    @override_settings(
        SEARCH_API_PAGE_SIZE=2, ELASTICSEARCH_API_MICRO_CACHE_ENABLED=True
    )
    @mock.patch(
        "cl.search.api_utils.get_micro_cache_key",
        return_value="search_results_cache_api_test:",
    )
    @mock.patch(
        "cl.search.api_utils.CursorESList.perform_es_query",
        autospec=True,
        wraps=CursorESList.perform_es_query,
    )
    def test_search_micro_cache_ignore_invalid_params(
        self, mock_es_query, mock_cache_key
    ) -> None:
        """Confirm that invalid search parameters are ignored when caching a Search API request."""
        self._clean_micro_cache()

        # Initial request.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "case_name": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
            "highlight": True,
        }
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            search_params,
        )
        self.assertEqual(len(r.data["results"]), 2)
        self.assertEqual(
            mock_es_query.call_count, 1, "Wrong number of query calls."
        )

        # Same request with an additional invalid parameter.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "SUBPOENAS SERVED",
            "case_name": "SUBPOENAS SERVED",
            "fake_param": "fake",
            "order_by": "dateFiled desc",
            "highlight": True,
        }
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            search_params,
        )
        # The request ignores the invalid parameter, so the cache key remains the same
        # and the response is retrieved from the cache.
        self.assertEqual(
            len(r.data["results"]),
            2,
        )
        self.assertEqual(
            mock_es_query.call_count, 1, "Wrong number of query calls."
        )
        self._clean_micro_cache()

    @override_settings(SEARCH_API_PAGE_SIZE=6)
    def test_recap_results_more_docs_field(self) -> None:
        """Test the more_docs fields to be shown properly when a docket has more than 5 RECAPDocuments matched."""
        rds_to_create = settings.RECAP_CHILD_HITS_PER_RESULT + 1
        with self.captureOnCommitCallbacks(execute=True):
            docket_entry = DocketEntryFactory(
                docket__source=Docket.RECAP,
            )
            for i in range(rds_to_create):
                RECAPDocumentFactory(
                    docket_entry=docket_entry,
                    document_number=str(i),
                )

        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "score desc",
            "highlight": False,
            "q": f"docket_id:{docket_entry.docket.pk}",
        }

        test_cases = [
            {
                "expected_results": settings.RECAP_CHILD_HITS_PER_RESULT,
                "more_docs": True,
            },
            {
                "expected_results": settings.RECAP_CHILD_HITS_PER_RESULT,
                "more_docs": False,
            },
            {
                "expected_results": settings.RECAP_CHILD_HITS_PER_RESULT - 1,
                "more_docs": False,
            },
        ]

        for test_case in test_cases:
            with self.subTest(test_case=test_case, msg="More docs test."):
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                self.assertEqual(len(r.data["results"]), 1)
                self.assertEqual(
                    len(r.data["results"][0]["recap_documents"]),
                    test_case["expected_results"],
                )
                self.assertEqual(
                    r.data["results"][0]["meta"]["more_docs"],
                    test_case["more_docs"],
                )

                with self.captureOnCommitCallbacks(execute=True):
                    RECAPDocument.objects.filter(
                        docket_entry__docket=docket_entry.docket
                    ).first().delete()

        with self.captureOnCommitCallbacks(execute=True):
            docket_entry.docket.delete()

    async def test_results_fields_for_d_type(self) -> None:
        """Confirm fields in V4 RECAP Search API results for the d type."""
        search_params = {
            "type": SEARCH_TYPES.DOCKETS,
            "q": f"docket_id:{self.rd_api.docket_entry.docket.pk}",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])

        d_type_v4_api_keys = recap_type_v4_api_keys.copy()
        del d_type_v4_api_keys["recap_documents"]
        self.assertEqual(keys_count, len(d_type_v4_api_keys))

        content_to_compare = {"result": self.rd_api, "V4": True}
        await self._test_api_fields_content(
            r, content_to_compare, d_type_v4_api_keys, None, v4_meta_keys
        )

    async def test_results_fields_for_rd_type(self) -> None:
        """Confirm fields in V4 RECAP Search API results for the rd type."""
        search_params = {
            "type": SEARCH_TYPES.RECAP_DOCUMENT,
            "q": f"id:{self.rd_api.pk}",
            "order_by": "score desc",
        }
        # API
        r = await self._test_api_results_count(search_params, 1, "API fields")
        keys_count = len(r.data["results"][0])
        self.assertEqual(keys_count, len(rd_type_v4_api_keys))

        content_to_compare = {"result": self.rd_api, "V4": True}
        await self._test_api_fields_content(
            r, content_to_compare, rd_type_v4_api_keys, None, v4_meta_keys
        )

    def test_render_missing_fields_from_es_document(self) -> None:
        """Confirm that missing fields from an ES document can be properly rendered in the API response.

        This can occur when fields are added to the document mapping but have
        not yet been indexed in the document because a document reindex is
        required.
        """
        with self.captureOnCommitCallbacks(execute=True):
            de_no_cites = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_api,
                    date_reargued=None,
                    source=Docket.RECAP_AND_SCRAPER,
                ),
                description="",
            )

        rd_no_cites = RECAPDocumentFactory(
            docket_entry=de_no_cites,
            description="latest null rd",
            pacer_doc_id="",
        )

        doc = ESRECAPDocument().prepare(rd_no_cites)
        doc_id = ES_CHILD_ID(rd_no_cites.pk).RECAP
        es_args = {"_routing": de_no_cites.docket.pk, "meta": {"id": doc_id}}
        doc.pop("cites")
        ESRECAPDocument(**es_args, **doc).save(
            skip_empty=False,
            return_doc_meta=True,
            refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
        )
        search_params = {
            "type": SEARCH_TYPES.RECAP_DOCUMENT,
            "q": f"id:{rd_no_cites.pk}",
            "order_by": "score desc",
        }
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            search_params,
        )
        self.assertEqual(len(r.data["results"]), 1)
        self.assertEqual(r.data["results"][0]["cites"], [])

        with self.captureOnCommitCallbacks(execute=True):
            de_no_cites.docket.delete()

    def test_handle_missing_documents_merging_values_from_db(self) -> None:
        """Confirm that we can gracefully handle documents returned by ES on a page that have been removed from the DB."""
        with self.captureOnCommitCallbacks(execute=True):
            docket_entry = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_api,
                    source=Docket.RECAP_AND_SCRAPER,
                ),
                description="",
            )
            rd = RECAPDocumentFactory(
                docket_entry=docket_entry,
                pacer_doc_id="rd_to_delete",
                plain_text="Lorem ipsum",
            )

        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"id:{rd.pk}",
            "order_by": "score desc",
        }

        with mock.patch(
            "cl.search.api_utils.merge_unavailable_fields_on_parent_document",
            side_effect=self.mock_merge_unavailable_fields_on_parent_document,
        ):
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}),
                search_params,
            )
        self.assertEqual(len(r.data["results"]), 1)
        self.assertEqual(
            r.data["results"][0]["recap_documents"][0]["snippet"], ""
        )
        with self.captureOnCommitCallbacks(execute=True):
            docket_entry.docket.delete()

    def test_dates_sorting_function_score_for_rd_type(self) -> None:
        """Test if the function score used for the dateFiled and entry_date_filed sorting in the V4 of the RECAP Search API works as expected for the RD type."""
        with self.captureOnCommitCallbacks(execute=True):
            latest_null_date_filed = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court_api,
                    date_reargued=None,
                    source=Docket.RECAP_AND_SCRAPER,
                ),
                description="",
            )
            rd_null_date_filed = RECAPDocumentFactory(
                docket_entry=latest_null_date_filed,
                description="latest null rd",
                pacer_doc_id="",
            )

        search_params = {
            "q": "SUBPOENAS SERVED",
            "order_by": "dateFiled desc",
            "highlight": False,
            "type": SEARCH_TYPES.RECAP_DOCUMENT,
        }

        params_match_all = search_params.copy()
        del params_match_all["q"]

        test_cases = [
            # dateFiled test cases for RECAP_DOCUMENT type. RDs are sorted
            # based on their docket dateFiled.
            {
                "name": "Query string, order by dateFiled desc",
                "order_by": "dateFiled desc",
                "search_params": search_params,
                "expected_results": 3,
                "expected_order": [
                    self.rd_2.pk,  # 2016/08/16
                    self.rd_att.pk,  # 2015/08/16 pk 2
                    self.rd.pk,  # 2015/08/16 pk 1
                ],
            },
            {
                "name": "Query string, order by dateFiled asc",
                "order_by": "dateFiled asc",
                "search_params": search_params,
                "expected_results": 3,
                "expected_order": [
                    self.rd_att.pk,  # 2015/08/16 pk 2
                    self.rd.pk,  # 2015/08/16 pk 1
                    self.rd_2.pk,  # 2016/08/16
                ],
            },
            {
                "name": "Match all query, order by dateFiled desc",
                "order_by": "dateFiled desc",
                "search_params": params_match_all,
                "expected_results": 6,
                "expected_order": [
                    self.rd_2.pk,  # 2016/08/16
                    self.rd_api.pk,  # 2016/04/16
                    self.rd_att.pk,  # 2015/08/16 pk 2
                    self.rd.pk,  # 2015/08/16 pk 1
                    rd_null_date_filed.pk,  # None pk 4
                    self.rd_empty_fields_api.pk,  # None pk 3
                ],
            },
            {
                "name": "Match all query, order by dateFiled asc",
                "order_by": "dateFiled asc",
                "search_params": params_match_all,
                "expected_results": 6,
                "expected_order": [
                    self.rd_att.pk,  # 2015/08/16 pk 2
                    self.rd.pk,  # 2015/08/16 pk 1
                    self.rd_api.pk,  # 2016/04/16
                    self.rd_2.pk,  # 2016/08/16
                    rd_null_date_filed.pk,  # None pk 4
                    self.rd_empty_fields_api.pk,  # None pk 3
                ],
            },
            # entry_date_filed test cases for RECAP_DOCUMENT type. RDs are
            # sorted based on their entry_date_filed.
            {
                "name": "Query string, order by entry_date_filed desc",
                "order_by": "entry_date_filed desc",
                "search_params": search_params,
                "expected_results": 3,
                "expected_order": [
                    self.rd_att.pk,  # 2015/08/19 pk 2
                    self.rd.pk,  # 2015/08/19 pk 1
                    self.rd_2.pk,  # 2014/07/19
                ],
            },
            {
                "name": "Query string, order by entry_date_filed asc",
                "order_by": "entry_date_filed asc",
                "search_params": search_params,
                "expected_results": 3,
                "expected_order": [
                    self.rd_2.pk,  # 2014/07/19
                    self.rd_att.pk,  # 2015/08/19 pk 2
                    self.rd.pk,  # 2015/08/19 pk 1
                ],
            },
            {
                "name": "Match all query, order by entry_date_filed desc",
                "order_by": "entry_date_filed desc",
                "search_params": params_match_all,
                "expected_results": 6,
                "expected_order": [
                    self.rd_api.pk,  # 2020/08/19
                    self.rd_att.pk,  # 2015/08/19 pk 2
                    self.rd.pk,  # 2015/08/19 pk 1
                    self.rd_2.pk,  # 2014/07/19
                    rd_null_date_filed.pk,  # None pk 4
                    self.rd_empty_fields_api.pk,  # None pk 3
                ],
            },
            {
                "name": "Match all query, order by entry_date_filed asc",
                "order_by": "entry_date_filed asc",
                "search_params": params_match_all,
                "expected_results": 6,
                "expected_order": [
                    self.rd_2.pk,  # 2014/07/19
                    self.rd_att.pk,  # 2015/08/19 pk 2
                    self.rd.pk,  # 2015/08/19 pk 1
                    self.rd_api.pk,  # 2020/08/19
                    rd_null_date_filed.pk,  # None pk 4
                    self.rd_empty_fields_api.pk,  # None pk 3
                ],
            },
        ]
        for test in test_cases:
            test["search_params"]["order_by"] = test["order_by"]
            self._test_results_ordering(test, "id")

        with self.captureOnCommitCallbacks(execute=True):
            latest_null_date_filed.docket.delete()

    @override_settings(SEARCH_API_PAGE_SIZE=4)
    def test_recap_results_cursor_api_pagination_rd(self) -> None:
        """Test cursor pagination for V4 RECAP Search API."""
        created_dockets = []
        dockets_to_create = 10
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(dockets_to_create):
                docket_entry = DocketEntryFactory(
                    docket__source=Docket.RECAP,
                )
                RECAPDocumentFactory(
                    docket_entry=docket_entry,
                )
                created_dockets.append(docket_entry.docket)

        total_rds = RECAPDocument.objects.all().count()
        search_params = {
            "type": SEARCH_TYPES.RECAP_DOCUMENT,
            "order_by": "score desc",
            "highlight": False,
        }
        tests = [
            {
                "results": 4,
                "count_exact": total_rds,
                "next": True,
                "previous": False,
            },
            {
                "results": 4,
                "count_exact": total_rds,
                "next": True,
                "previous": True,
            },
            {
                "results": 4,
                "count_exact": total_rds,
                "next": True,
                "previous": True,
            },
            {
                "results": 3,
                "count_exact": total_rds,
                "next": False,
                "previous": True,
            },
        ]
        order_types = [
            "score desc",
            "dateFiled desc",
            "dateFiled asc",
            "entry_date_filed asc",
            "entry_date_filed desc",
        ]
        for order_type in order_types:
            # Test forward pagination.
            next_page = None
            all_document_ids = []
            ids_per_page = []
            current_page = None
            with self.subTest(order_type=order_type, msg="Sorting order."):
                search_params["order_by"] = order_type
                for test in tests:
                    with self.subTest(test=test, msg="forward pagination"):
                        if not next_page:
                            r = self.client.get(
                                reverse(
                                    "search-list", kwargs={"version": "v4"}
                                ),
                                search_params,
                            )
                        else:
                            r = self.client.get(next_page)
                        # Test page variables.
                        next_page, _, current_page = self._test_page_variables(
                            r, test, current_page, search_params["type"]
                        )
                        ids_in_page = set()
                        for result in r.data["results"]:
                            all_document_ids.append(result["id"])
                            ids_in_page.add(result["id"])
                        ids_per_page.append(ids_in_page)

                # Confirm all the documents were shown when paginating forwards.
                self.assertEqual(
                    len(all_document_ids),
                    total_rds,
                    msg="Wrong number of dockets.",
                )

                # Test backward pagination.
                tests_backward = tests.copy()
                tests_backward.reverse()
                previous_page = None
                all_ids_prev = []
                for test in tests_backward:
                    with self.subTest(test=test, msg="backward pagination"):
                        if not previous_page:
                            r = self.client.get(current_page)
                        else:
                            r = self.client.get(previous_page)

                        # Test page variables.
                        _, previous_page, current_page = (
                            self._test_page_variables(
                                r, test, current_page, search_params["type"]
                            )
                        )
                        ids_in_page_got = set()
                        for result in r.data["results"]:
                            all_ids_prev.append(result["id"])
                            ids_in_page_got.add(result["id"])
                        current_page_ids_prev = ids_per_page.pop()
                        # Check if IDs obtained with forward pagination match
                        # the IDs obtained when paginating backwards.
                        self.assertEqual(
                            current_page_ids_prev,
                            ids_in_page_got,
                            msg="Wrong dockets.",
                        )

                # Confirm all the documents were shown when paginating backwards.
                self.assertEqual(
                    len(all_ids_prev),
                    total_rds,
                    msg="Wrong number of dockets.",
                )

        with self.captureOnCommitCallbacks(execute=True):
            # Remove Docket objects to avoid affecting other tests.
            for created_docket in created_dockets:
                created_docket.delete()

    def test_invalid_pagination_cursor(self) -> None:
        """Test to confirm that an invalid cursor error message is sent when an invalid cursor or incompatible search type to the cursor is requested in the V4 RECAP Search API."""
        search_params = {
            "type": SEARCH_TYPES.RECAP,
            "order_by": "score desc",
            "highlight": False,
            "cursor": "x-invalid_cursor-y",
        }
        total_dockets = Docket.objects.all().count()
        # Invalid cursor string.
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}), search_params
        )
        self.assertEqual(r.data["detail"], "Invalid cursor")

        # If a cursor is generated for an initial search type and then the search
        # type is changed without restarting the whole request, the cursor
        # will be incompatible with the new search type. Raise an Invalid Cursor
        # Error.
        del search_params["cursor"]
        with override_settings(SEARCH_API_PAGE_SIZE=total_dockets - 1):
            r = self.client.get(
                reverse("search-list", kwargs={"version": "v4"}), search_params
            )
            next = r.data["next"].replace(
                "type=r", f"type={SEARCH_TYPES.DOCKETS}"
            )
            r = self.client.get(next)
            self.assertEqual(r.data["detail"], "Invalid cursor")

    def test_verify_empty_lists_type_fields_after_partial_update(self):
        """Verify that list fields related to foreign keys are returned as empty lists after a partial update that removes the related instance and empties the list field."""
        with self.captureOnCommitCallbacks(execute=True):
            d = DocketFactory(
                case_name="Lorem Ipsum",
                court=self.court_2,
                source=Docket.RECAP,
            )
            firm = AttorneyOrganizationFactory(
                lookup_key="00kingofprussiaroadradnorkesslertopazmeltze87437",
                name="Law Firm LLP",
            )
            attorney = AttorneyFactory(
                name="Emily Green",
                organizations=[firm],
                docket=d,
            )
            party_type = PartyTypeFactory.create(
                party=PartyFactory(
                    name="Mary Williams Corp.",
                    docket=d,
                    attorneys=[attorney],
                ),
                docket=d,
            )

        search_params = {
            "type": SEARCH_TYPES.DOCKETS,
            "q": f"docket_id:{d.pk}",
        }
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}), search_params
        )

        fields_to_tests = [
            "party_id",
            "party",
            "attorney_id",
            "attorney",
            "firm_id",
            "firm",
        ]

        firm.delete()
        attorney.delete()
        party_type.delete()
        index_docket_parties_in_es.delay(d.pk)

        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}), search_params
        )
        # Lists fields should return []
        for field in fields_to_tests:
            with self.subTest(field=field, msg="List fields test."):
                self.assertEqual(r.data["results"][0][field], [])

        with self.captureOnCommitCallbacks(execute=True):
            d.delete()

    def test_relative_dates_filtering(self):
        """Confirm that the relative date filter in the API works properly by returning the expected documents within the requested range."""
        today = now().replace(hour=23, minute=59, second=0, microsecond=0)
        with (
            time_machine.travel(today, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # 9 days ago
            d_1 = DocketFactory(
                court=self.court,
                case_name="Ipsum SUBPOENAS Lorem",
                date_filed=(today - datetime.timedelta(days=9)).date(),
                source=Docket.RECAP,
                pacer_case_id="23456",
                docket_number="55-1234",
            )
            # 40 days ago
            d_2 = DocketFactory(
                court=self.court,
                case_name="Ipsum SUBPOENAS Lorem",
                date_filed=(today - datetime.timedelta(days=40)).date(),
                source=Docket.RECAP,
                pacer_case_id="23457",
                docket_number="56-1234",
            )
            # 400 days ago
            d_3 = DocketFactory(
                court=self.court,
                case_name="Ipsum SUBPOENAS Lorem",
                date_filed=(today - datetime.timedelta(days=400)).date(),
                source=Docket.RECAP,
                pacer_case_id="23458",
                docket_number="57-1234",
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
        }

        test_cases = [
            ("1d ago", []),  # No case within the range.
            ("9d ago", [d_1]),  # Only the 9-day old
            ("past 10 days", [d_1]),  # Only the 9-day old
            ("30d ago", [d_1]),  # only the 9-day old
            ("60d ago", [d_1, d_2]),  # 10-day + 40-day old
            ("1m ago", [d_1]),  # only the 9-day old
            ("2m ago", [d_1, d_2]),  # 10-day + 40-day old
            ("365d ago", [d_1, d_2]),  # 10-day + 40-day old
            ("1y ago", [d_1, d_2]),  # 10-day + 40-day old
            ("2y ago", [d_1, d_2, d_3]),  # all of them
        ]

        for relative_date, expected_cases in test_cases:
            with self.subTest(expr=relative_date):
                search_params = {**params, "filed_after": relative_date}
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                self.assertEqual(
                    len(r.data["results"]),
                    len(expected_cases),
                    f"filed_after={relative_date}, expected {len(expected_cases)}",
                )
                for docket in expected_cases:
                    # Confirm the right cases are displayed.
                    self.assertIn(docket.docket_number, r.content.decode())

        # Test a relative date range that is supported in the API.
        cd = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
            "filed_after": "1y ago",
            "filed_before": "30d ago",
        }
        r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            cd,
        )

        # only the d_2 docket falls between 365d and 30d ago
        self.assertEqual(len(r.data["results"]), 1)
        self.assertIn(d_2.docket_number, r.content.decode())

        d_1.delete()
        d_2.delete()
        d_3.delete()

    def test_relative_dates_entry_filed_filtering(self):
        """Confirm that the relative date filter works properly for the entry_date_filed  field by returning the expected documents within the requested range."""
        today = now().replace(hour=23, minute=59, second=0, microsecond=0)
        with (
            time_machine.travel(today, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            # 9 days ago
            de_1 = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Ipsum SUBPOENAS Lorem",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2010, 2, 23),
                date_filed=(today - datetime.timedelta(days=9)).date(),
            )
            rd_1 = RECAPDocumentFactory(
                docket_entry=de_1,
                description="SUBPOENAS SERVED 9 days ago",
            )

            # 40 days ago
            de_2 = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Ipsum SUBPOENAS Lorem",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2010, 2, 23),
                date_filed=(today - datetime.timedelta(days=40)).date(),
            )
            rd_2 = RECAPDocumentFactory(
                docket_entry=de_2,
                description="SUBPOENAS SERVED 40 days ago",
            )

            # 400 days ago
            de_3 = DocketEntryFactory(
                docket__source=Docket.RECAP,
                docket__case_name="Ipsum SUBPOENAS Lorem",
                docket__case_name_full="",
                docket__date_filed=datetime.date(2010, 2, 23),
                date_filed=(today - datetime.timedelta(days=400)).date(),
            )
            rd_3 = RECAPDocumentFactory(
                docket_entry=de_3,
                description="SUBPOENAS SERVED 400 days ago",
            )

        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
        }

        test_cases = [
            ("1d ago", []),  # No document within the range.
            ("9d ago", [rd_1]),  # Only the 9-day old
            ("past 10 days", [rd_1]),  # Only the 9-day old
            ("30d ago", [rd_1]),  # only the 9-day old
            ("60d ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("1m ago", [rd_1]),  # only the 9-day old
            ("2m ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("365d ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("1y ago", [rd_1, rd_2]),  # 10-day + 40-day old
            ("2y ago", [rd_1, rd_2, rd_3]),  # all of them
        ]

        for relative_date, expected_cases in test_cases:
            with self.subTest(expr=relative_date):
                search_params = {
                    **params,
                    "entry_date_filed_after": relative_date,
                }
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                self.assertEqual(
                    len(r.data["results"]),
                    len(expected_cases),
                    f"entry_date_filed_after={relative_date}, expected {len(expected_cases)}",
                )
                for rd in expected_cases:
                    # Confirm the right cases are displayed.
                    self.assertIn(rd.description, r.content.decode())

        de_1.docket.delete()
        de_2.docket.delete()
        de_3.docket.delete()

    def test_invalid_relative_date_syntax(self):
        """Confirm that a custom error is displayed to users when they enter an invalid relative date syntax."""
        params = {
            "type": SEARCH_TYPES.RECAP,
            "case_name": "Ipsum SUBPOENAS Lorem",
        }
        test_cases = ["1d", "5 day", "invalid date", "12/05-23"]
        for invalid_date in test_cases:
            with self.subTest(expr=invalid_date):
                search_params = {**params, "filed_after": invalid_date}
                r = self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    search_params,
                )
                self.assertIn(
                    "The date entered has an invalid format.",
                    r.content.decode(),
                )


class ESRECAPDocumentSCOTUSCompatibilityTest(TestCase):
    """Confirm DocketDocument/ESRECAPDocument.prepare() stay compatible with SCOTUS content (no RECAPDocument/DocketEntry rows)."""

    def setUp(self) -> None:
        self.court = CourtFactory(id="scotus", jurisdiction="F")

    def test_capital_case_true_on_scotus_document_and_docket(self) -> None:
        """A SCOTUS docket flagged as a capital case surfaces `True` at both the Docket and RECAPDocument ES-document levels."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court
        )
        docket = scotus_document.docket_entry.docket
        ScotusDocketMetadataFactory(docket=docket, capital_case=True)

        prepared_document = ESRECAPDocument().prepare(scotus_document)
        prepared_docket = DocketDocument().prepare(docket)

        self.assertIs(prepared_document["capital_case"], True)
        self.assertIs(prepared_docket["capital_case"], True)
        self.assertEqual(
            prepared_document["short_description"],
            scotus_document.description,
        )
        self.assertEqual(
            prepared_document["attachment_number"],
            scotus_document.attachment_number,
        )
        self.assertEqual(prepared_document["docket_id"], docket.pk)
        self.assertEqual(prepared_docket["caseName"], docket.case_name)
        self.assertEqual(prepared_docket["docketNumber"], docket.docket_number)

    def test_capital_case_false_is_not_confused_with_absent(self) -> None:
        """`capital_case=False` (a real SCOTUS case that isn't capital) must come back as `False`, not `None` (no SCOTUS metadata)."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court
        )
        docket = scotus_document.docket_entry.docket
        ScotusDocketMetadataFactory(docket=docket, capital_case=False)

        prepared_document = ESRECAPDocument().prepare(scotus_document)
        prepared_docket = DocketDocument().prepare(docket)

        self.assertIs(prepared_document["capital_case"], False)
        self.assertIs(prepared_docket["capital_case"], False)
        self.assertEqual(
            prepared_document["short_description"],
            scotus_document.description,
        )
        self.assertEqual(prepared_document["docket_id"], docket.pk)
        self.assertEqual(prepared_docket["caseName"], docket.case_name)

    def test_capital_case_none_without_scotus_metadata(self) -> None:
        """A SCOTUS docket with no ScotusDocketMetadata row yet reports `None`, not a crash."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court
        )
        docket = scotus_document.docket_entry.docket

        prepared_document = ESRECAPDocument().prepare(scotus_document)
        prepared_docket = DocketDocument().prepare(docket)

        self.assertIsNone(prepared_document["capital_case"])
        self.assertIsNone(prepared_docket["capital_case"])
        self.assertEqual(
            prepared_document["short_description"],
            scotus_document.description,
        )
        self.assertEqual(prepared_document["docket_id"], docket.pk)
        self.assertEqual(prepared_docket["caseName"], docket.case_name)

    def test_capital_case_none_on_plain_recap_docket(self) -> None:
        """A regular RECAP docket also reports `None` for capital_case, not a crash."""
        rd = RECAPDocumentFactory(docket_entry=DocketEntryFactory())
        docket = rd.docket_entry.docket

        prepared_document = ESRECAPDocument().prepare(rd)
        prepared_docket = DocketDocument().prepare(docket)

        self.assertIsNone(prepared_document["capital_case"])
        self.assertIsNone(prepared_docket["capital_case"])
        self.assertEqual(
            prepared_document["short_description"], rd.description
        )
        self.assertEqual(prepared_document["docket_id"], docket.pk)
        self.assertEqual(prepared_docket["caseName"], docket.case_name)

    def test_scotus_document_type_and_cites_do_not_crash(self) -> None:
        """SCOTUS documents have no document_type and no citation attributes; prepare() shouldn't raise AttributeError."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court
        )

        docket = scotus_document.docket_entry.docket
        prepared = ESRECAPDocument().prepare(scotus_document)

        self.assertIsNone(prepared["document_type"])
        self.assertEqual(prepared["cites"], [])
        self.assertEqual(
            prepared["short_description"], scotus_document.description
        )
        self.assertEqual(
            prepared["attachment_number"], scotus_document.attachment_number
        )
        self.assertEqual(prepared["docket_id"], docket.pk)

    def test_recap_document_type_and_cites_regression(self) -> None:
        """A regular RECAPDocument still gets its real document_type and cites values - the SCOTUS compatibility guards must not swallow the existing PACER behavior."""
        rd = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(),
            document_type=RECAPDocument.PACER_DOCUMENT,
        )
        citation = OpinionsCitedByRECAPDocumentFactory(
            citing_document=rd, cited_opinion=OpinionWithParentsFactory()
        )

        docket = rd.docket_entry.docket
        prepared = ESRECAPDocument().prepare(rd)

        self.assertEqual(prepared["document_type"], "PACER Document")
        self.assertEqual(prepared["cites"], [citation.cited_opinion_id])
        self.assertEqual(prepared["short_description"], rd.description)
        self.assertEqual(prepared["docket_id"], docket.pk)

    def test_es_id_and_uid_share_the_source_namespace(self) -> None:
        """Each source's ES _id comes from its own ES_CHILD_ID property, and SCOTUS's _id prefix is its uid_namespace plus "d" (for document)."""
        child_ids = [
            getattr(ES_CHILD_ID(42), source.child_id_property)
            for source in ALL_ES_SOURCES
        ]
        self.assertEqual(len(child_ids), len(set(child_ids)))
        self.assertEqual(ES_CHILD_ID(42).RECAP, "rd_42")
        self.assertEqual(
            ES_CHILD_ID(42).SCOTUS, f"{SCOTUS_ES_SOURCE.uid_namespace}d_42"
        )

    def test_ids_are_namespaced_for_scotus_only(self) -> None:
        """RECAP documents keep the integer id and docket_entry_id; SCOTUS documents leave them empty and use the namespaced uid fields, so the two sources' pks can't collide."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court
        )
        rd = RECAPDocumentFactory(docket_entry=DocketEntryFactory())

        scotus = ESRECAPDocument().prepare(scotus_document)
        recap = ESRECAPDocument().prepare(rd)

        with self.subTest("SCOTUS"):
            self.assertIsNone(scotus["id"])
            self.assertIsNone(scotus["docket_entry_id"])
            self.assertEqual(f"scotus_{scotus_document.pk}", scotus["uid"])
            self.assertEqual(
                f"scotus_{scotus_document.docket_entry_id}",
                scotus["docket_entry_uid"],
            )
        with self.subTest("RECAP"):
            self.assertEqual(rd.pk, recap["id"])
            self.assertEqual(rd.docket_entry_id, recap["docket_entry_id"])
            self.assertIsNone(recap["uid"])
            self.assertIsNone(recap["docket_entry_uid"])


class ESRECAPDocumentTexasCompatibilityTest(TestCase):
    """Confirm ESRECAPDocument.prepare() maps Texas documents, with the RECAP-only fields left empty."""

    def test_texas_document_fields(self) -> None:
        """Does a Texas document fill description, entry_date_filed, short_description and disposition, and leave the RECAP-only fields empty?"""
        texas_document = TexasDocumentFactory(
            docket_entry__docket__court=CourtFactory(id="tex"),
            docket_entry__description="Relator",
            docket_entry__disposition="Granted",
            docket_entry__date_filed=datetime.date(2025, 1, 2),
            description="Notice",
        )

        prepared = ESRECAPDocument().prepare(texas_document)

        self.assertEqual(prepared["description"], "Relator")
        self.assertEqual(
            prepared["entry_date_filed"], datetime.date(2025, 1, 2)
        )
        self.assertEqual(prepared["short_description"], "Notice")
        self.assertEqual(prepared["disposition"], "Granted")
        self.assertIs(prepared["is_available"], False)
        for field in (
            "entry_number",
            "document_number",
            "attachment_number",
            "pacer_doc_id",
            "absolute_url",
            "id",
            "docket_entry_id",
        ):
            with self.subTest(field=field):
                self.assertIsNone(prepared[field])

    def test_texas_document_with_a_file_is_available(self) -> None:
        """Is a Texas document with a stored file indexed as available, like a SCOTUS document?"""
        texas_document = TexasDocumentFactory(
            docket_entry__docket__court=CourtFactory(id="tex"),
            filepath_local="texas/26-0051/petition.pdf",
        )

        prepared = ESRECAPDocument().prepare(texas_document)

        self.assertIs(prepared["is_available"], True)

    def test_texas_child_id_has_its_own_prefix(self) -> None:
        """Does a Texas document get its own ES _id prefix, so its pk can't collide with a RECAP or SCOTUS document's?"""
        child_id = ES_CHILD_ID(42)
        self.assertEqual(child_id.TEXAS, "texasd_42")
        self.assertEqual(
            len({child_id.RECAP, child_id.SCOTUS, child_id.TEXAS}), 3
        )


class ESRECAPDocumentFloridaCompatibilityTest(TestCase):
    """Confirm ESRECAPDocument.prepare() maps Florida documents, with the RECAP-only fields left empty."""

    def test_florida_document_fields(self) -> None:
        """Does a Florida document fill description, entry_date_filed, short_description and entry_status, and leave the RECAP-only fields empty?"""
        florida_document = FloridaDocumentFactory(
            docket_entry__docket__court=CourtFactory(id="fla"),
            docket_entry__description="Appellant's initial brief",
            # A different day, so using date_filed instead would fail.
            docket_entry__date_filed=datetime.datetime(
                2024, 12, 31, 15, tzinfo=datetime.UTC
            ),
            docket_entry__date_submitted=datetime.datetime(
                2025, 1, 3, 3, tzinfo=datetime.UTC
            ),
            docket_entry__status=FloridaDocketEntry.STATUS_DOCKETED,
            document_name="Initial Brief on the Merits",
        )

        prepared = ESRECAPDocument().prepare(florida_document)

        self.assertEqual(prepared["description"], "Appellant's initial brief")
        self.assertEqual(
            prepared["entry_date_filed"], datetime.date(2025, 1, 2)
        )
        self.assertEqual(
            prepared["short_description"], "Initial Brief on the Merits"
        )
        self.assertEqual(prepared["entry_status"], "Docketed")
        self.assertIs(prepared["is_available"], False)
        for field in (
            "entry_number",
            "document_number",
            "attachment_number",
            "pacer_doc_id",
            "document_type",
            "absolute_url",
            "id",
            "docket_entry_id",
        ):
            with self.subTest(field=field):
                self.assertIsNone(prepared[field])

    def test_florida_short_description_falls_back_to_the_entry_name(
        self,
    ) -> None:
        """Does a Florida document without a name use its entry's name as short_description?"""
        florida_document = FloridaDocumentFactory(
            document_name="", docket_entry__entry_name="Motion for Rehearing"
        )

        prepared = ESRECAPDocument().prepare(florida_document)

        self.assertEqual(prepared["short_description"], "Motion for Rehearing")

    def test_other_sources_keep_their_fields(self) -> None:
        """Do RECAP, SCOTUS and Texas documents keep their entry_date_filed, with no entry_status?"""
        documents = [
            RECAPDocumentFactory(
                docket_entry__date_filed=datetime.date(2025, 1, 2),
            ),
            SCOTUSDocumentFactory(
                docket_entry__date_filed=datetime.date(2025, 1, 2),
            ),
            TexasDocumentFactory(
                docket_entry__date_filed=datetime.date(2025, 1, 2),
            ),
        ]
        for document in documents:
            with self.subTest(model=type(document).__name__):
                prepared = ESRECAPDocument().prepare(document)
                self.assertEqual(
                    prepared["entry_date_filed"], datetime.date(2025, 1, 2)
                )
                self.assertIsNone(prepared["entry_status"])

    def test_florida_child_id_has_its_own_prefix(self) -> None:
        """Does a Florida document get its own ES _id prefix, so its pk can't collide with another source's document?"""
        child_id = ES_CHILD_ID(42)
        self.assertEqual(child_id.FLORIDA, "floridad_42")
        self.assertEqual(
            len(
                {
                    child_id.RECAP,
                    child_id.SCOTUS,
                    child_id.TEXAS,
                    child_id.FLORIDA,
                }
            ),
            4,
        )


class SCOTUSFieldTrackerTest(SimpleTestCase):
    """Confirm the FieldTrackers added for #8020, #8484 and #8654 track exactly the fields the SCOTUS, Texas and Florida ES signal mappings depend on."""

    def test_trackers_match_the_es_signal_mappings(self) -> None:
        """A mapped field missing from its tracker would never trigger an ES update, and a tracked field missing from the mapping is dead weight."""
        cases = [
            (
                SCOTUSDocument,
                scotus_document_field_mapping["save"][SCOTUSDocument]["self"],
            ),
            (
                SCOTUSDocketEntry,
                scotus_document_field_mapping["save"][SCOTUSDocketEntry][
                    "docket_entry"
                ],
            ),
            (
                ScotusDocketMetadata,
                docket_field_mapping["reverse"][ScotusDocketMetadata][
                    "scotus_metadata"
                ],
            ),
            (
                TexasDocument,
                texas_document_field_mapping["save"][TexasDocument]["self"],
            ),
            (
                TexasDocketEntry,
                texas_document_field_mapping["save"][TexasDocketEntry][
                    "docket_entry"
                ],
            ),
            (
                FloridaDocument,
                florida_document_field_mapping["save"][FloridaDocument][
                    "self"
                ],
            ),
            (
                FloridaDocketEntry,
                florida_document_field_mapping["save"][FloridaDocketEntry][
                    "docket_entry"
                ],
            ),
        ]
        for model, fields_map in cases:
            with self.subTest(model=model.__name__):
                self.assertEqual(
                    set(model.es_rd_field_tracker.fields), set(fields_map)
                )


class ESDocketSourcesTest(TestCase):
    """Confirm the per-source ES docket configuration added for #8020 (cl.search.es_docket_sources) is internally consistent."""

    def test_all_sources_resolve_back_to_themselves_in_source_by_model(
        self,
    ) -> None:
        """Every source's document_model (and metadata_model, if any) must map back to that exact source."""
        for source in ALL_ES_SOURCES:
            self.assertIs(SOURCE_BY_MODEL[source.document_model], source)
            if source.metadata_model is not None:
                self.assertIs(SOURCE_BY_MODEL[source.metadata_model], source)

    def test_sources_meet_the_shared_indexing_assumptions(self) -> None:
        """Names and child _id prefixes must be unique, each prefix must exist on ES_CHILD_ID, and each document must reach its Docket through docket_entry, as bulk indexing routes children that way."""
        names = [source.name for source in ALL_ES_SOURCES]
        self.assertEqual(len(names), len(set(names)))
        # Compare the generated ids, not the property names: two properties
        # returning the same prefix would overwrite each other in ES.
        child_ids = [
            getattr(ES_CHILD_ID(1), source.child_id_property)
            for source in ALL_ES_SOURCES
        ]
        self.assertEqual(len(child_ids), len(set(child_ids)))
        for source in ALL_ES_SOURCES:
            with self.subTest(source=source.name):
                entry_model = source.document_model._meta.get_field(
                    "docket_entry"
                ).related_model
                self.assertIs(
                    entry_model._meta.get_field("docket").related_model,
                    Docket,
                )

    def test_docket_belongs_distinguishes_recap_from_scotus(self) -> None:
        """Each source's docket_belongs checks the field it actually relies on: Docket.source for RECAP, the _index_in_es flag or ScotusDocketMetadata for SCOTUS. A RECAP docket and a real SCOTUS docket each belong to exactly one source -- and a scotus-court docket with neither the flag nor metadata (one created only to hold a scraped Opinion) belongs to neither."""
        recap_docket = DocketFactory(
            source=Docket.RECAP,
            pacer_case_id="12345",
            docket_number_raw="1:20-cv-00001",
        )
        scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        opinion_only_docket = DocketFactory(
            court=scotus_court, source=Docket.SCRAPER
        )
        entry_only_docket = SCOTUSDocketEntryFactory(
            docket__court=scotus_court, docket__source=Docket.SCRAPER
        ).docket
        scotus_docket = ScotusDocketMetadataFactory(
            docket__court=scotus_court, docket__source=Docket.SCRAPER
        ).docket

        self.assertTrue(RECAP_ES_SOURCE.docket_belongs(recap_docket))
        self.assertFalse(SCOTUS_ES_SOURCE.docket_belongs(recap_docket))

        self.assertFalse(RECAP_ES_SOURCE.docket_belongs(opinion_only_docket))
        self.assertFalse(SCOTUS_ES_SOURCE.docket_belongs(opinion_only_docket))

        self.assertFalse(RECAP_ES_SOURCE.docket_belongs(entry_only_docket))
        self.assertFalse(SCOTUS_ES_SOURCE.docket_belongs(entry_only_docket))

        self.assertFalse(RECAP_ES_SOURCE.docket_belongs(scotus_docket))
        self.assertTrue(SCOTUS_ES_SOURCE.docket_belongs(scotus_docket))

    def test_has_entries_skips_the_query_for_other_courts(self) -> None:
        """has_entries rules out Dockets from courts outside the source's court_ids without a query, so the SCOTUS processor adds no query to RECAP Docket saves, while still finding real entries."""
        recap_entry = DocketEntryFactory(
            docket=DocketFactory(court=CourtFactory(), source=Docket.RECAP)
        )
        scotus_entry = SCOTUSDocketEntryFactory(
            docket__court=CourtFactory(id="scotus", jurisdiction="F"),
            docket__source=Docket.SCRAPER,
        )
        recap_docket = Docket.objects.get(pk=recap_entry.docket_id)
        scotus_docket = Docket.objects.get(pk=scotus_entry.docket_id)

        with self.assertNumQueries(0):
            self.assertFalse(SCOTUS_ES_SOURCE.has_entries(recap_docket))
        with self.assertNumQueries(1):
            self.assertTrue(SCOTUS_ES_SOURCE.has_entries(scotus_docket))
        with self.assertNumQueries(1):
            self.assertTrue(RECAP_ES_SOURCE.has_entries(recap_docket))

    def test_scotus_docket_belongs_via_flag_before_any_content(
        self,
    ) -> None:
        """A scotus-court Docket with the _index_in_es flag set, but no SCOTUSDocketEntry/ScotusDocketMetadata yet, already belongs -- this is the moment merge_scotus_docket first saves a brand new Docket, before its metadata exists."""
        scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        docket = DocketFactory(court=scotus_court, source=Docket.SCRAPER)
        docket._index_in_es = True

        self.assertTrue(SCOTUS_ES_SOURCE.docket_belongs(docket))

    def test_scotus_ready_to_index_requires_metadata(self) -> None:
        """ready_to_index is False until ScotusDocketMetadata exists, even if the Docket already belongs via the flag -- this is what defers the first ES write to a single, complete one."""
        scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        docket = DocketFactory(court=scotus_court, source=Docket.SCRAPER)
        docket._index_in_es = True

        self.assertTrue(SCOTUS_ES_SOURCE.docket_belongs(docket))
        self.assertFalse(SCOTUS_ES_SOURCE.ready_to_index(docket))

        ScotusDocketMetadataFactory(docket=docket)
        docket.refresh_from_db()
        self.assertTrue(SCOTUS_ES_SOURCE.ready_to_index(docket))

    def test_texas_docket_belongs_when_merged_or_with_entries(self) -> None:
        """Does a TAMES-court Docket belong to Texas while merge_texas_docket saves it or once it has Texas entries, and no other Docket?"""
        texas_court = CourtFactory(id="txctapp1", jurisdiction="SA")
        opinion_only_docket = DocketFactory(
            court=texas_court, source=Docket.SCRAPER
        )
        marked_docket = DocketFactory(court=texas_court, source=Docket.SCRAPER)
        marked_docket._index_in_es = True
        docket_with_entries = TexasDocketEntryFactory(
            docket__court=texas_court, docket__source=Docket.SCRAPER
        ).docket
        other_court_docket = TexasDocketEntryFactory(
            docket__court=CourtFactory(id="ca1"),
            docket__source=Docket.SCRAPER,
        ).docket
        other_court_docket._index_in_es = True

        cases = [
            ("opinion only", opinion_only_docket, False),
            ("marked", marked_docket, True),
            ("with entries", docket_with_entries, True),
            ("other court", other_court_docket, False),
        ]
        for name, docket, belongs in cases:
            with self.subTest(name, belongs=belongs):
                self.assertIs(TEXAS_ES_SOURCE.docket_belongs(docket), belongs)
                self.assertFalse(RECAP_ES_SOURCE.docket_belongs(docket))
                self.assertFalse(SCOTUS_ES_SOURCE.docket_belongs(docket))

    def test_texas_docket_filter_skips_only_opinion_dockets(self) -> None:
        """Does bulk indexing pick the TAMES-court Dockets with entries or without opinions, leaving out the opinion-only ones?"""
        texas_court = CourtFactory(id="tex", jurisdiction="S")
        with_entries = TexasDocketEntryFactory(
            docket__court=texas_court, docket__source=Docket.SCRAPER
        ).docket
        OpinionClusterFactory(docket=with_entries)
        without_entries = DocketFactory(
            court=texas_court, source=Docket.SCRAPER
        )
        opinion_only = DocketFactory(court=texas_court, source=Docket.SCRAPER)
        OpinionClusterFactory(docket=opinion_only)

        selected = set(
            Docket.objects.filter(
                TEXAS_ES_SOURCE.docket_filter(),
                pk__in=[
                    with_entries.pk,
                    without_entries.pk,
                    opinion_only.pk,
                ],
            ).values_list("pk", flat=True)
        )

        self.assertEqual(selected, {with_entries.pk, without_entries.pk})

    def test_florida_docket_belongs_when_merged_or_with_entries(self) -> None:
        """Does an ACIS-court Docket belong to Florida while FloridaDocketMerger saves it or once it has Florida entries, and no other Docket?"""
        florida_court = CourtFactory(id="fladistctapp1", jurisdiction="SA")
        opinion_only_docket = DocketFactory(
            court=florida_court, source=Docket.SCRAPER
        )
        marked_docket = DocketFactory(
            court=florida_court, source=Docket.SCRAPER
        )
        marked_docket._index_in_es = True
        docket_with_entries = FloridaDocketEntryFactory(
            docket__court=florida_court, docket__source=Docket.SCRAPER
        ).docket
        other_court_docket = DocketFactory(
            court=CourtFactory(id="ca1"), source=Docket.SCRAPER
        )
        other_court_docket._index_in_es = True

        cases = [
            ("opinion only", opinion_only_docket, False),
            ("marked", marked_docket, True),
            ("with entries", docket_with_entries, True),
            ("other court", other_court_docket, False),
        ]
        for name, docket, belongs in cases:
            with self.subTest(name, belongs=belongs):
                self.assertIs(
                    FLORIDA_ES_SOURCE.docket_belongs(docket), belongs
                )
                self.assertFalse(TEXAS_ES_SOURCE.docket_belongs(docket))

    def test_florida_docket_filter_skips_only_opinion_dockets(self) -> None:
        """Does bulk indexing pick the ACIS-court Dockets with entries or without opinions, leaving out the opinion-only ones?"""
        florida_court = CourtFactory(id="fla", jurisdiction="S")
        with_entries = FloridaDocketEntryFactory(
            docket__court=florida_court, docket__source=Docket.SCRAPER
        ).docket
        OpinionClusterFactory(docket=with_entries)
        without_entries = DocketFactory(
            court=florida_court, source=Docket.SCRAPER
        )
        opinion_only = DocketFactory(
            court=florida_court, source=Docket.SCRAPER
        )
        OpinionClusterFactory(docket=opinion_only)

        selected = set(
            Docket.objects.filter(
                FLORIDA_ES_SOURCE.docket_filter(),
                pk__in=[
                    with_entries.pk,
                    without_entries.pk,
                    opinion_only.pk,
                ],
            ).values_list("pk", flat=True)
        )

        self.assertEqual(selected, {with_entries.pk, without_entries.pk})


class RECAPSearchCourtsTest(TestCase):
    """recap_search_courts() offers the PACER courts plus the courts the other docket sources add, such as SCOTUS."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create PACER, SCOTUS and state courts."""
        for court_id, jurisdiction in [
            ("scotus", Court.FEDERAL_APPELLATE),
            ("ca1", Court.FEDERAL_APPELLATE),
            ("cand", Court.FEDERAL_DISTRICT),
            ("ohio", Court.STATE_SUPREME),
        ]:
            CourtFactory(id=court_id, jurisdiction=jurisdiction, end_date=None)

    def test_recap_search_courts_add_source_courts(self) -> None:
        """SCOTUS joins the PACER courts in the search list only when the search can include it, courts that are neither PACER nor claimed by a source stay out, and all_pacer_courts(), used by PACER scrapers and uploads, keeps excluding SCOTUS."""
        search_ids = set(
            recap_search_courts(included_sources=("scotus",)).values_list(
                "pk", flat=True
            )
        )
        self.assertLessEqual({"scotus", "ca1", "cand"}, search_ids)
        self.assertNotIn("ohio", search_ids)
        self.assertNotIn(
            "scotus",
            recap_search_courts(included_sources=()).values_list(
                "pk", flat=True
            ),
        )
        self.assertNotIn(
            "scotus",
            Court.federal_courts.all_pacer_courts().values_list(
                "pk", flat=True
            ),
        )


@override_settings(WAFFLE_CACHE_PREFIX="GatedSourceSearchTest")
class GatedSourceSearchTest(TestCase):
    """Does each gated source stay out of RECAP searches and the court picker until its own frontend_search_flag lets the request see it?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a PACER court and the courts of two gated sources."""
        for court_id, jurisdiction in [
            ("ca1", Court.FEDERAL_APPELLATE),
            ("scotus", Court.FEDERAL_APPELLATE),
            ("tex", Court.STATE_SUPREME),
        ]:
            CourtFactory(id=court_id, jurisdiction=jurisdiction, end_date=None)

    def setUp(self) -> None:
        """Register a second gated source, standing in for Texas."""
        texas = replace(
            SCOTUS_ES_SOURCE,
            name="texas",
            court_ids=frozenset({"tex"}),
            frontend_search_flag="texas_docket_page",
        )
        sources = (RECAP_ES_SOURCE, texas, SCOTUS_ES_SOURCE)
        for target in (
            "cl.search.es_docket_sources.ALL_ES_SOURCES",
            "cl.lib.search_utils.ALL_ES_SOURCES",
        ):
            patcher = mock.patch(target, sources)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_hidden_court_ids_follow_the_included_sources(self) -> None:
        """Does a RECAP search hide the courts of every gated source it doesn't include, and other search types none?"""
        cases = [
            (SEARCH_TYPES.RECAP, (), ["scotus", "tex"]),
            (SEARCH_TYPES.RECAP, ("scotus",), ["tex"]),
            (SEARCH_TYPES.DOCKETS, ("scotus", "texas"), []),
            (SEARCH_TYPES.OPINION, (), []),
        ]
        for search_type, included, hidden in cases:
            with self.subTest(type=search_type, included=included):
                cd = {"type": search_type, "include_sources": included}
                self.assertEqual(hidden_court_ids(cd), hidden)

    def test_exclude_courts_adds_one_clause_per_court(self) -> None:
        """Does the exclusion leave out every hidden court, appended to a bool query's own must_not?"""
        query = exclude_courts(
            Q("bool", must_not=[Q("term", status=1)]), ["scotus", "tex"]
        )
        self.assertEqual(
            query.to_dict()["bool"]["must_not"],
            [
                {"term": {"status": 1}},
                {"term": {"court_id.raw": "scotus"}},
                {"term": {"court_id.raw": "tex"}},
            ],
        )

    def test_court_picker_offers_only_included_sources(self) -> None:
        """Does the court picker offer SCOTUS when the request includes it, but not the courts of another gated source?"""
        court_ids = set(
            recap_search_courts(included_sources=("scotus",)).values_list(
                "pk", flat=True
            )
        )
        self.assertLessEqual({"ca1", "scotus"}, court_ids)
        self.assertNotIn("tex", court_ids)

    @override_flag("scotus_docket_page", active=True)
    @override_flag("texas_docket_page", active=False)
    def test_frontend_search_sources_follow_each_flag(self) -> None:
        """Does the search frontend include a source only when that source's own frontend_search_flag is on?"""
        request = RequestFactory().get("/")
        self.assertEqual(frontend_search_sources(request), ("scotus",))

    @override_flag("scotus_docket_page", active=True)
    @override_flag("texas_docket_page", active=True)
    def test_frontend_search_sources_are_sorted(self) -> None:
        """Are the included sources sorted by name, so cache keys don't depend on the order of ALL_ES_SOURCES?"""
        request = RequestFactory().get("/")
        self.assertEqual(frontend_search_sources(request), ("scotus", "texas"))


@override_settings(WAFFLE_CACHE_PREFIX="RECAPSearchCourtPickerTest")
class RECAPSearchCourtPickerTest(ESIndexTestCase, TestCase):
    """The RECAP search pages render SCOTUS in the court picker only behind the scotus_docket_page flag."""

    @classmethod
    def setUpClass(cls) -> None:
        """Build the Docket index the results page searches."""
        super().setUpClass()
        cls.rebuild_index("search.Docket")

    @classmethod
    def setUpTestData(cls) -> None:
        """Create SCOTUS and a circuit court for the Federal Appellate tab."""
        for court_id in ["scotus", "ca1"]:
            CourtFactory(
                id=court_id,
                jurisdiction=Court.FEDERAL_APPELLATE,
                end_date=None,
            )

    def test_recap_pages_offer_scotus_in_federal_appellate_tab(self) -> None:
        """Both the RECAP results page and the RECAP advanced search page render a SCOTUS checkbox in the Federal Appellate tab with the scotus_docket_page flag, and leave it out without it."""
        urls = [
            f"{reverse('show_results')}?type={SEARCH_TYPES.RECAP}",
            reverse("advanced_r"),
        ]
        for url, active in product(urls, [True, False]):
            with (
                self.subTest(url=url, flag=active),
                override_flag("scotus_docket_page", active=active),
            ):
                r = self.client.get(url)

                self.assertEqual(r.status_code, HTTPStatus.OK)
                federal_ids = {c.pk for c in r.context["courts"]["federal"]}
                self.assertEqual("scotus" in federal_ids, active)
                self.assertEqual(
                    'id="id_scotus"' in r.content.decode(), active
                )


class SCOTUSESIndexingSignalTest(
    CountESTasksTestCase, ESIndexTestCase, TransactionTestCase
):
    """Confirm the ES signal-processing wiring added for #8020 actually indexes/updates/deletes SCOTUS content automatically, via real Django signals and real Elasticsearch writes."""

    @classmethod
    def setUpClass(cls) -> None:
        """Start every test class run from an empty RECAP index."""
        super().setUpClass()
        cls.rebuild_index("search.Docket")

    def setUp(self) -> None:
        """Create the scotus Court every SCOTUS docket in these tests uses."""
        self.court = CourtFactory(id="scotus", jurisdiction="F")
        super().setUp()

    def test_scotus_document_create_and_delete(self) -> None:
        """Creating a SCOTUSDocument indexes it into ESRECAPDocument automatically, with the right fields; deleting it removes it from ES in turn, using its own scotusd_-prefixed _id."""
        with mock.patch(
            "cl.lib.es_signal_processor.es_save_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                es_save_document, True, *args, **kwargs
            ),
        ):
            scotus_document = SCOTUSDocumentFactory(
                docket_entry__docket__court=self.court,
                docket_entry__docket__source=Docket.SCRAPER,
            )
        # 1 call: the SCOTUSDocument itself. The new Docket has no
        # SCOTUS content yet (and no _index_in_es flag) at its own
        # creation moment, so it doesn't get its own es_save_document
        # call -- but it still ends up indexed, when its SCOTUSDocument
        # get indexed.
        self.reset_and_assert_task_count(expected=1)

        hit = ESRECAPDocument.get(id=ES_CHILD_ID(scotus_document.pk).SCOTUS)
        self.assertIsNone(hit.capital_case)
        self.assertEqual(hit.short_description, scotus_document.description)
        self.assertEqual(hit.document_number, scotus_document.document_number)
        self.assertEqual(
            hit.attachment_number, scotus_document.attachment_number
        )
        self.assertEqual(hit.is_available, scotus_document.is_available)
        self.assertIsNone(hit.filepath_local)

        scotus_document.delete()

        self.assertFalse(
            ESRECAPDocument.exists(id=ES_CHILD_ID(scotus_document.pk).SCOTUS)
        )

    def test_docket_creation_with_metadata_is_a_single_write(self) -> None:
        """Simulates merge_scotus_docket's real order: the Docket's own save (with the _index_in_es flag, before metadata exists) shouldn't trigger any ES write -- only the ScotusDocketMetadata creation right after does, and that one write already includes capital_case, instead of an incomplete first write followed by a second one to add it."""
        docket = DocketFactory.build(
            court=self.court, source=Docket.SCRAPER, appeal_from=None
        )
        docket._index_in_es = True
        with (
            mock.patch(
                "cl.lib.es_signal_processor.es_save_document.si",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    es_save_document, True, *args, **kwargs
                ),
            ),
            mock.patch(
                "cl.lib.es_signal_processor.update_es_document.si",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_es_document, True, *args, **kwargs
                ),
            ),
        ):
            docket.save()
        # The flag alone isn't enough -- ready_to_index still requires
        # ScotusDocketMetadata, so this save triggers nothing yet.
        self.reset_and_assert_task_count(expected=0)
        self.assertFalse(DocketDocument.exists(docket.pk))

        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            ScotusDocketMetadataFactory(docket=docket, capital_case=True)
        # 1 call: the metadata's own cascade creates the Docket's ES
        # doc directly, already complete.
        self.reset_and_assert_task_count(expected=1)

        hit = DocketDocument.get(id=docket.pk)
        self.assertIs(hit.capital_case, True)

    def test_capital_case_create_update_delete_propagates(self) -> None:
        """Creating, updating, and deleting ScotusDocketMetadata each propagate capital_case correctly to the Docket-level ES document and every SCOTUSDocument-level ES document under it -- create also fans out to multiple documents, confirming the bulk cascade."""
        entry = SCOTUSDocketEntryFactory(docket__court=self.court)
        doc_a = SCOTUSDocumentFactory(
            docket_entry=entry, document_number=1, attachment_number=1
        )
        doc_b = SCOTUSDocumentFactory(
            docket_entry=entry, document_number=1, attachment_number=2
        )
        docket_id = entry.docket_id

        # Create: capital_case=True propagates to the Docket + both
        # documents.
        with (
            mock.patch(
                "cl.lib.es_signal_processor.update_es_document.si",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_es_document, True, *args, **kwargs
                ),
            ),
            mock.patch(
                "cl.lib.es_signal_processor.update_children_docs_by_query.delay",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_children_docs_by_query, False, *args, **kwargs
                ),
            ),
        ):
            ScotusDocketMetadataFactory(docket_id=docket_id, capital_case=True)
        # 1 update_es_document call (the Docket itself) + 1
        # update_children_docs_by_query call (the bulk cascade to its
        # SCOTUSDocument children).
        self.reset_and_assert_task_count(expected=2)

        self.assertIs(DocketDocument.get(id=docket_id).capital_case, True)
        hit_a = ESRECAPDocument.get(id=ES_CHILD_ID(doc_a.pk).SCOTUS)
        hit_b = ESRECAPDocument.get(id=ES_CHILD_ID(doc_b.pk).SCOTUS)
        self.assertIs(hit_a.capital_case, True)
        self.assertIs(hit_b.capital_case, True)
        # The capital_case cascade is a partial ES update -- confirm it
        # doesn't wipe fields it wasn't supposed to touch.
        self.assertEqual(hit_a.short_description, doc_a.description)
        self.assertEqual(hit_a.document_number, doc_a.document_number)
        self.assertEqual(hit_b.short_description, doc_b.description)
        self.assertEqual(hit_b.document_number, doc_b.document_number)

        # Update: capital_case=False also propagates (fan-out already
        # proven above, so checking doc_a alone is enough here).
        metadata = ScotusDocketMetadata.objects.get(docket_id=docket_id)
        metadata.capital_case = False
        with (
            mock.patch(
                "cl.lib.es_signal_processor.update_es_document.si",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_es_document, True, *args, **kwargs
                ),
            ),
            mock.patch(
                "cl.lib.es_signal_processor.update_children_docs_by_query.delay",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_children_docs_by_query, False, *args, **kwargs
                ),
            ),
        ):
            metadata.save()
        self.reset_and_assert_task_count(expected=2)

        self.assertIs(DocketDocument.get(id=docket_id).capital_case, False)
        self.assertIs(
            ESRECAPDocument.get(id=ES_CHILD_ID(doc_a.pk).SCOTUS).capital_case,
            False,
        )

        # Delete: resets capital_case back to None on both.
        with (
            mock.patch(
                "cl.lib.es_signal_processor.update_es_document.delay",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_es_document, False, *args, **kwargs
                ),
            ),
            mock.patch(
                "cl.lib.es_signal_processor.update_children_docs_by_query.delay",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_children_docs_by_query, False, *args, **kwargs
                ),
            ),
        ):
            metadata.delete()
        self.reset_and_assert_task_count(expected=2)

        self.assertIsNone(DocketDocument.get(id=docket_id).capital_case)
        self.assertIsNone(
            ESRECAPDocument.get(id=ES_CHILD_ID(doc_a.pk).SCOTUS).capital_case
        )

    def test_docket_entry_field_change_propagates_to_documents(
        self,
    ) -> None:
        """A SCOTUSDocketEntry's own field change propagates to its child SCOTUSDocument's ES entry -- checked for every field in the entry's mapping (description, entry_number, date_filed)."""
        entry = SCOTUSDocketEntryFactory(
            docket__court=self.court, entry_number=1
        )
        scotus_document = SCOTUSDocumentFactory(docket_entry=entry)

        cases = [
            ("entry_number", 999, "entry_number", 999),
            (
                "description",
                "updated entry text",
                "description",
                "updated entry text",
            ),
            (
                "date_filed",
                datetime.date(2021, 6, 15),
                "entry_date_filed",
                datetime.datetime(2021, 6, 15),
            ),
        ]
        for field, new_value, es_field, expected in cases:
            with self.subTest(field=field):
                de = SCOTUSDocketEntry.objects.get(pk=entry.pk)
                setattr(de, field, new_value)
                # Queued with .si(): it's chained with the percolation tasks.
                with mock.patch(
                    "cl.lib.es_signal_processor.update_es_document.si",
                    side_effect=lambda *args, **kwargs: self.count_task_calls(
                        update_es_document, True, *args, **kwargs
                    ),
                ):
                    de.save()
                self.reset_and_assert_task_count(expected=1)

                hit = ESRECAPDocument.get(
                    id=ES_CHILD_ID(scotus_document.pk).SCOTUS
                )
                self.assertEqual(getattr(hit, es_field), expected)

    def test_entry_without_attachments_is_indexed_through_placeholder(
        self,
    ) -> None:
        """An entry merged without attachments is indexed in ES through its placeholder document, so its description can be searched. Once the entry has an attachment, the same ES document gets its fields."""
        docket = DocketFactory(court=self.court, source=Docket.SCRAPER)
        ScotusDocketMetadataFactory(docket=docket)

        def merge(
            document_number: int | None, attachments: list[dict[str, Any]]
        ) -> None:
            """Merge the same entry with the given attachments."""
            docket_entries = [
                SCOTUSDocketEntryDataFactory(
                    description="DISTRIBUTED for Conference.",
                    date_filed=datetime.date(2024, 3, 1),
                    document_number=document_number,
                    attachments=attachments,
                )
            ]
            enrich_scotus_attachments(docket_entries)
            add_scotus_docket_entries(
                docket, docket_entries, download_file=False
            )

        merge(document_number=None, attachments=[])

        placeholder = SCOTUSDocument.objects.get(docket_entry__docket=docket)
        es_id = ES_CHILD_ID(placeholder.pk).SCOTUS
        hit = ESRECAPDocument.get(id=es_id)
        self.assertEqual(hit.description, "DISTRIBUTED for Conference.")
        self.assertEqual(hit.absolute_url, "")
        self.assertEqual(
            ESRECAPDocument.search()
            .query("match", description="DISTRIBUTED")
            .count(),
            1,
        )

        merge(
            document_number=7,
            attachments=[
                SCOTUSAttachmentDataFactory(
                    description="Petition", document_number=7
                )
            ],
        )

        hit = ESRECAPDocument.get(id=es_id)
        self.assertEqual(hit.short_description, "Petition")
        self.assertEqual(hit.document_number, 7)
        self.assertEqual(hit.entry_number, 7)

    def test_scotus_docket_entry_delete_cascades_to_documents(self) -> None:
        """Deleting a SCOTUSDocketEntry cascades (on_delete=CASCADE) to its SCOTUSDocument children, each removed from ES in turn."""
        entry = SCOTUSDocketEntryFactory(docket__court=self.court)
        doc_a = SCOTUSDocumentFactory(docket_entry=entry, attachment_number=1)
        doc_b = SCOTUSDocumentFactory(docket_entry=entry, attachment_number=2)
        self.assertTrue(
            ESRECAPDocument.exists(id=ES_CHILD_ID(doc_a.pk).SCOTUS)
        )
        self.assertTrue(
            ESRECAPDocument.exists(id=ES_CHILD_ID(doc_b.pk).SCOTUS)
        )

        entry.delete()

        self.assertFalse(
            ESRECAPDocument.exists(id=ES_CHILD_ID(doc_a.pk).SCOTUS)
        )
        self.assertFalse(
            ESRECAPDocument.exists(id=ES_CHILD_ID(doc_b.pk).SCOTUS)
        )

    def _recap_and_scotus_documents_sharing_a_pk(
        self,
    ) -> tuple[RECAPDocument, SCOTUSDocument]:
        """Index a RECAPDocument and a SCOTUSDocument with the same pk."""
        shared_pk = 987650
        rd = RECAPDocumentFactory(
            pk=shared_pk,
            docket_entry=DocketEntryFactory(
                docket__court=CourtFactory(), docket__source=Docket.RECAP
            ),
            description="RECAP description",
        )
        scotus_document = SCOTUSDocumentFactory(
            pk=shared_pk, docket_entry__docket__court=self.court
        )
        return rd, scotus_document

    def test_entry_change_leaves_recap_document_with_same_pk_alone(
        self,
    ) -> None:
        """A SCOTUSDocketEntry change updates its SCOTUSDocument's ES entry, not the RECAPDocument's that shares its pk."""
        rd, scotus_document = self._recap_and_scotus_documents_sharing_a_pk()
        entry = scotus_document.docket_entry

        entry.description = "SCOTUS entry description"
        entry.save()

        scotus_hit = ESRECAPDocument.get(
            id=ES_CHILD_ID(scotus_document.pk).SCOTUS
        )
        self.assertEqual(scotus_hit.description, "SCOTUS entry description")
        rd_hit = ESRECAPDocument.get(id=ES_CHILD_ID(rd.pk).RECAP)
        self.assertEqual(rd_hit.description, rd.docket_entry.description)

    def test_delete_leaves_recap_document_with_same_pk_alone(self) -> None:
        """Deleting a SCOTUSDocument removes its own ES entry, not the RECAPDocument's that shares its pk."""
        rd, scotus_document = self._recap_and_scotus_documents_sharing_a_pk()

        scotus_document.delete()

        self.assertFalse(ESRECAPDocument.exists(id=ES_CHILD_ID(rd.pk).SCOTUS))
        self.assertTrue(ESRECAPDocument.exists(id=ES_CHILD_ID(rd.pk).RECAP))

    def test_scotus_dockets_are_sent_to_the_percolator(self) -> None:
        """Check SCOTUS Docket saves and updates are percolated.

        A SCOTUS Docket's ES save and update are percolated, like a RECAP
        Docket's.
        """
        # Not indexed yet: es_save_document only percolates a first write.
        with override_settings(ELASTICSEARCH_DISABLED=True):
            scotus_docket = ScotusDocketMetadataFactory(
                docket=DocketFactory(court=self.court, source=Docket.SCRAPER)
            ).docket
            recap_docket = DocketFactory(
                court=CourtFactory(), source=Docket.RECAP
            )

        for docket, percolates in [
            (scotus_docket, True),
            (recap_docket, True),
        ]:
            with self.subTest(source=docket.source):
                saved = es_save_document(
                    docket.pk, "search.Docket", DocketDocument.__name__
                )
                # Same arguments as a Docket's own field change.
                updated = update_es_document(
                    DocketDocument.__name__,
                    ["case_name"],
                    ("search.Docket", docket.pk),
                    ("search.Docket", docket.pk),
                    {"case_name": ["caseName"]},
                )

                self.assertEqual(saved is not None, percolates)
                self.assertEqual(updated is not None, percolates)

    def test_docket_entry_id_change_triggers_full_reprepare(self) -> None:
        """Reparenting a SCOTUSDocument to a SCOTUSDocketEntry on a different Docket triggers a full re-.prepare() via the "prepare" sentinel in the mapping."""
        entry_a = SCOTUSDocketEntryFactory(docket__court=self.court)
        entry_b = SCOTUSDocketEntryFactory(docket__court=self.court)
        scotus_document = SCOTUSDocumentFactory(docket_entry=entry_a)

        hit_before = ESRECAPDocument.get(
            id=ES_CHILD_ID(scotus_document.pk).SCOTUS
        )
        self.assertEqual(hit_before.docket_id, entry_a.docket_id)
        self.assertEqual(hit_before.caseName, entry_a.docket.case_name)

        d = SCOTUSDocument.objects.get(pk=scotus_document.pk)
        d.docket_entry = entry_b
        d.save()

        hit_after = ESRECAPDocument.get(
            id=ES_CHILD_ID(scotus_document.pk).SCOTUS
        )
        self.assertEqual(hit_after.docket_id, entry_b.docket_id)
        self.assertEqual(hit_after.caseName, entry_b.docket.case_name)

    def test_document_field_change_updates_in_place(self) -> None:
        """A SCOTUSDocument's own field change (description) updates that document's ES entry directly."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court,
            description="original",
        )

        d = SCOTUSDocument.objects.get(pk=scotus_document.pk)
        d.description = "updated"
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            d.save()
        self.reset_and_assert_task_count(expected=1)

        hit = ESRECAPDocument.get(id=ES_CHILD_ID(scotus_document.pk).SCOTUS)
        self.assertEqual(hit.short_description, "updated")

    def test_filepath_local_change_updates_is_available(self) -> None:
        """Setting filepath_local on an existing SCOTUSDocument updates both filepath_local and the derived is_available field in ES."""
        scotus_document = SCOTUSDocumentFactory(
            docket_entry__docket__court=self.court,
            filepath_local=None,
        )
        hit_before = ESRECAPDocument.get(
            id=ES_CHILD_ID(scotus_document.pk).SCOTUS
        )
        self.assertFalse(hit_before.is_available)

        d = SCOTUSDocument.objects.get(pk=scotus_document.pk)
        d.filepath_local.name = "recap/fake/test.pdf"
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            d.save()

        self.reset_and_assert_task_count(expected=1)

        hit_after = ESRECAPDocument.get(
            id=ES_CHILD_ID(scotus_document.pk).SCOTUS
        )
        self.assertTrue(hit_after.is_available)
        self.assertEqual(hit_after.filepath_local, "recap/fake/test.pdf")

    def test_docket_own_field_change_indexes_for_non_recap_source(
        self,
    ) -> None:
        """A Docket whose source isn't RECAP but has a ScotusDocketMetadata row still indexes on edit -- contrasted with a scotus-court Docket with no metadata and no _index_in_es flag (e.g. one created only to hold a scraped Opinion), and with an equally non-RECAP docket whose court_id isn't "scotus" either, both of which stay correctly skipped."""
        docket = ScotusDocketMetadataFactory(
            docket__court=self.court, docket__source=Docket.SCRAPER
        ).docket

        d = Docket.objects.get(pk=docket.pk)
        d.case_name = "Edited Name"
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            d.save()
        self.reset_and_assert_task_count(expected=1)

        self.assertEqual(
            DocketDocument.get(id=docket.pk).caseName, "Edited Name"
        )

        # Contrast 1: a scotus-court docket with no SCOTUS content and
        # no flag (e.g. one created only to hold a scraped Opinion)
        # must stay skipped, on creation and on edit.
        opinion_only_docket = DocketFactory(
            court=self.court,
            source=Docket.SCRAPER,
            case_name="Opinion Only",
        )
        self.assertFalse(DocketDocument.exists(opinion_only_docket.pk))

        ood = Docket.objects.get(pk=opinion_only_docket.pk)
        ood.case_name = "Still Opinion Only"
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            ood.save()
        self.reset_and_assert_task_count(expected=0)
        self.assertFalse(DocketDocument.exists(opinion_only_docket.pk))

        # Contrast 2: a docket that's equally non-RECAP but NOT scotus
        # should still be skipped entirely, on creation and on edit.
        non_scotus_court = CourtFactory(id="ordy3", jurisdiction="FD")
        other_docket = DocketFactory(
            court=non_scotus_court,
            source=Docket.SCRAPER,
            case_name="Unrelated",
        )
        self.assertFalse(DocketDocument.exists(other_docket.pk))

        od = Docket.objects.get(pk=other_docket.pk)
        od.case_name = "Still Unrelated"
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            od.save()
        self.reset_and_assert_task_count(expected=0)
        self.assertFalse(DocketDocument.exists(other_docket.pk))

    def test_bankruptcy_information_cascade_still_works(self) -> None:
        """Regression: BankruptcyInformation's cascade to the Docket and its RECAPDocuments (chapter, trustee_str) still works after generalizing the reverse-metadata dispatch for multiple sources."""
        bankr_court = CourtFactory(id="recapbankr", jurisdiction="FB")
        de = DocketEntryFactory(
            docket__court=bankr_court, docket__source=Docket.RECAP
        )
        rd = RECAPDocumentFactory(docket_entry=de)
        docket_id = de.docket_id

        with (
            mock.patch(
                "cl.lib.es_signal_processor.update_es_document.si",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_es_document, True, *args, **kwargs
                ),
            ),
            mock.patch(
                "cl.lib.es_signal_processor.update_children_docs_by_query.delay",
                side_effect=lambda *args, **kwargs: self.count_task_calls(
                    update_children_docs_by_query, False, *args, **kwargs
                ),
            ),
        ):
            BankruptcyInformationFactory(
                docket_id=docket_id, chapter="7", trustee_str="Jane Trustee"
            )
        self.reset_and_assert_task_count(expected=2)

        self.assertEqual(DocketDocument.get(id=docket_id).chapter, "7")
        self.assertEqual(
            DocketDocument.get(id=docket_id).trustee_str, "Jane Trustee"
        )
        hit = ESRECAPDocument.get(id=ES_CHILD_ID(rd.pk).RECAP)
        self.assertEqual(hit.chapter, "7")
        self.assertEqual(hit.trustee_str, "Jane Trustee")

    def test_docket_own_field_change_cascades_to_documents(self) -> None:
        """A Docket's own field change (case_name) cascades to its child SCOTUSDocument's ES entry, not just the DocketDocument itself."""
        entry = SCOTUSDocketEntryFactory(docket__court=self.court)
        scotus_document = SCOTUSDocumentFactory(docket_entry=entry)
        docket_id = entry.docket_id

        d = Docket.objects.get(pk=docket_id)
        d.case_name = "Edited Case Name"
        with mock.patch(
            "cl.lib.es_signal_processor.update_children_docs_by_query.delay",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_children_docs_by_query, False, *args, **kwargs
            ),
        ):
            d.save()
        self.reset_and_assert_task_count(expected=1)

        hit = ESRECAPDocument.get(id=ES_CHILD_ID(scotus_document.pk).SCOTUS)
        self.assertEqual(hit.caseName, "Edited Case Name")


@mock.patch("cl.corpus_importer.tasks.download_texas_document.si")
class TexasESIndexingSignalTest(ESIndexTestCase, TransactionTestCase):
    """Do the ES signals index, update and delete Texas content in the RECAP index, the way they do SCOTUS content?"""

    @classmethod
    def setUpClass(cls) -> None:
        """Start every test class run from an empty RECAP index."""
        super().setUpClass()
        cls.rebuild_index("search.Docket")

    def setUp(self) -> None:
        """Create the Court of Appeals the Texas dockets in these tests use."""
        self.court = CourtFactory(id="txctapp1", jurisdiction="SA")
        super().setUp()

    def test_texas_document_create_and_delete(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Is a new TexasDocument indexed with its texasd_ _id, its texas_ uids and its entry's fields, and removed from ES when deleted?"""
        texas_document = TexasDocumentFactory(
            docket_entry__docket__court=self.court,
            docket_entry__docket__source=Docket.SCRAPER,
            docket_entry__description="Relator",
            docket_entry__disposition="Granted",
            docket_entry__date_filed=datetime.date(2025, 1, 2),
            description="Notice of appeal",
        )
        es_id = ES_CHILD_ID(texas_document.pk).TEXAS

        hit = ESRECAPDocument.get(id=es_id)
        self.assertEqual(hit.uid, f"texas_{texas_document.pk}")
        self.assertEqual(
            hit.docket_entry_uid, f"texas_{texas_document.docket_entry_id}"
        )
        self.assertEqual(hit.description, "Relator")
        self.assertEqual(hit.disposition, "Granted")
        self.assertEqual(hit.short_description, "Notice of appeal")
        self.assertIs(hit.is_available, False)
        self.assertTrue(
            DocketDocument.exists(texas_document.docket_entry.docket_id)
        )

        texas_document.delete()

        self.assertFalse(ESRECAPDocument.exists(id=es_id))

    def test_changes_propagate_to_the_document(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Do changes to the document's file, its entry and its Docket, saved the way merge_texas_docket saves it, reach its ES document?"""
        texas_document = TexasDocumentFactory(
            docket_entry__docket__court=self.court,
            docket_entry__docket__source=Docket.SCRAPER,
            docket_entry__disposition="Pending",
        )
        es_id = ES_CHILD_ID(texas_document.pk).TEXAS

        texas_document.filepath_local = "texas/01-25-00011-CV/notice.pdf"
        texas_document.save()
        entry = texas_document.docket_entry
        entry.disposition = "Granted"
        entry.save()
        docket = Docket.objects.get(pk=entry.docket_id)
        docket._index_in_es = True
        docket.case_name = "Edited Case Name"
        docket.save()

        hit = ESRECAPDocument.get(id=es_id)
        self.assertIs(hit.is_available, True)
        self.assertEqual(hit.disposition, "Granted")
        self.assertEqual(hit.caseName, "Edited Case Name")
        self.assertEqual(
            DocketDocument.get(id=docket.pk).caseName, "Edited Case Name"
        )

    def test_docket_saved_outside_merger_updates_its_es_document(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Does a Docket with Texas entries, saved outside merge_texas_docket, update its ES document along with its documents' copy?"""
        # An admin edit, and an opinion scraper saving a Docket the merger
        # matched to its Texas case.
        for name, has_opinion in (("admin edit", False), ("opinion", True)):
            with self.subTest(name):
                texas_document = TexasDocumentFactory(
                    docket_entry__docket__court=self.court,
                    docket_entry__docket__source=Docket.SCRAPER,
                )
                docket = Docket.objects.get(
                    pk=texas_document.docket_entry.docket_id
                )
                if has_opinion:
                    OpinionClusterFactory(docket=docket)
                case_name = f"Edited by {name}"

                docket.case_name = case_name
                docket.save()

                self.assertEqual(
                    DocketDocument.get(id=docket.pk).caseName, case_name
                )
                es_id = ES_CHILD_ID(texas_document.pk).TEXAS
                self.assertEqual(
                    ESRECAPDocument.get(id=es_id).caseName, case_name
                )

    def test_opinion_only_docket_is_not_indexed(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Does a Docket in a TAMES court that only holds scraped opinions stay out of the RECAP index?"""
        docket = DocketFactory(court=self.court, source=Docket.SCRAPER)
        docket.case_name = "Edited Case Name"
        docket.save()

        self.assertFalse(DocketDocument.exists(docket.pk))

    def test_merged_docket_is_indexed_with_its_parties(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Does merge_texas_docket index a new Docket, and an existing opinion-only one, with the parties it merges?"""
        CourtFactory(id="texdistct6")
        existing_number = "01-25-00011-CV"
        existing_docket = DocketFactory(
            court=self.court,
            source=Docket.SCRAPER,
            docket_number=existing_number,
            docket_number_core=make_texas_docket_number_core(existing_number),
        )
        for docket_number in ("01-25-00099-CV", existing_number):
            with self.subTest(docket_number=docket_number):
                docket_data = TexasCourtOfAppealsDocketDictFactory(
                    court_id=CourtID.FIRST_COURT_OF_APPEALS.value,
                    docket_number=docket_number,
                    originating_court=TexasOriginatingDistrictCourtDictFactory(
                        district=5
                    ),
                    parties=[
                        TexasCasePartyDictFactory(
                            name="Lone Star Holdings", representatives=[]
                        )
                    ],
                    case_events=[],
                    appellate_briefs=[],
                    transfer_from=None,
                    transfer_to=None,
                )

                result = merge_texas_docket(docket_data)

                (docket_pk,) = result.creates.get(
                    "Docket", set()
                ) | result.updates.get("Docket", set())
                if docket_number == existing_number:
                    self.assertEqual(docket_pk, existing_docket.pk)
                hit = DocketDocument.get(id=docket_pk)
                self.assertIn("Lone Star Holdings", hit.party)


@mock.patch("cl.corpus_importer.tasks.download_fl_document.si")
class FloridaESIndexingSignalTest(ESIndexTestCase, TransactionTestCase):
    """Do the ES signals index, update and delete Florida content in the RECAP index, the way they do Texas content?"""

    @classmethod
    def setUpClass(cls) -> None:
        """Start every test class run from an empty RECAP index."""
        super().setUpClass()
        cls.rebuild_index("search.Docket")

    def setUp(self) -> None:
        """Create the District Court of Appeal the Florida dockets in these tests use."""
        self.court = CourtFactory(id="fladistctapp1", jurisdiction="SA")
        super().setUp()

    def test_florida_document_create_and_delete(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Is a new FloridaDocument indexed with its floridad_ _id and florida_ uids, along with its Docket, and removed from ES when deleted?"""
        florida_document = FloridaDocumentFactory(
            docket_entry__docket__court=self.court,
            docket_entry__docket__source=Docket.SCRAPER,
        )
        es_id = ES_CHILD_ID(florida_document.pk).FLORIDA

        hit = ESRECAPDocument.get(id=es_id)
        self.assertEqual(hit.uid, f"florida_{florida_document.pk}")
        self.assertEqual(
            hit.docket_entry_uid,
            f"florida_{florida_document.docket_entry_id}",
        )
        self.assertTrue(
            DocketDocument.exists(florida_document.docket_entry.docket_id)
        )

        florida_document.delete()

        self.assertFalse(ESRECAPDocument.exists(id=es_id))

    def test_changes_propagate_to_the_document(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Do changes to the document, its entry and its Docket, saved the way FloridaDocketMerger saves them, reach its ES document through the prepare methods?"""
        entry = FloridaDocketEntryFactory(
            docket__court=self.court, docket__source=Docket.SCRAPER
        )
        named = FloridaDocumentFactory(
            docket_entry=entry, document_name="Initial Brief on the Merits"
        )
        nameless = FloridaDocumentFactory(docket_entry=entry, document_name="")

        named.filepath_local = "florida/1D2025-0011/brief.pdf"
        named.save()
        entry.date_submitted = datetime.datetime(
            2025, 1, 3, 3, tzinfo=datetime.UTC
        )
        entry.status = FloridaDocketEntry.STATUS_VACATED
        entry.entry_name = "Amended Brief"
        entry.save()
        docket = Docket.objects.get(pk=entry.docket_id)
        docket._index_in_es = True
        docket.case_name = "Edited Case Name"
        docket.save()

        named_hit = ESRECAPDocument.get(id=ES_CHILD_ID(named.pk).FLORIDA)
        self.assertIs(named_hit.is_available, True)
        self.assertEqual(
            named_hit.entry_date_filed.date(), datetime.date(2025, 1, 2)
        )
        self.assertEqual(named_hit.entry_status, "Vacated")
        self.assertEqual(
            named_hit.short_description, "Initial Brief on the Merits"
        )
        self.assertEqual(named_hit.caseName, "Edited Case Name")
        nameless_hit = ESRECAPDocument.get(id=ES_CHILD_ID(nameless.pk).FLORIDA)
        self.assertEqual(nameless_hit.short_description, "Amended Brief")

        named.document_name = ""
        named.save()

        named_hit = ESRECAPDocument.get(id=ES_CHILD_ID(named.pk).FLORIDA)
        self.assertEqual(named_hit.short_description, "Amended Brief")

    def test_docket_saved_outside_merger_updates_its_es_document(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Does a Docket with Florida entries, saved outside FloridaDocketMerger (e.g. an admin edit), update its ES document along with its documents' copy?"""
        florida_document = FloridaDocumentFactory(
            docket_entry__docket__court=self.court,
            docket_entry__docket__source=Docket.SCRAPER,
        )
        docket = Docket.objects.get(pk=florida_document.docket_entry.docket_id)

        docket.case_name = "Edited Case Name"
        docket.save()

        self.assertEqual(
            DocketDocument.get(id=docket.pk).caseName, "Edited Case Name"
        )
        es_id = ES_CHILD_ID(florida_document.pk).FLORIDA
        self.assertEqual(
            ESRECAPDocument.get(id=es_id).caseName, "Edited Case Name"
        )

    def test_opinion_only_docket_is_not_indexed(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Does a Docket in an ACIS court that only holds scraped opinions stay out of the RECAP index?"""
        docket = DocketFactory(court=self.court, source=Docket.SCRAPER)
        docket.case_name = "Edited Case Name"
        docket.save()

        self.assertFalse(DocketDocument.exists(docket.pk))

    def test_merged_docket_is_indexed_with_its_parties(
        self, mock_download: mock.MagicMock
    ) -> None:
        """Does fl_ingest_docket_task index a new Docket, and an existing opinion-only one, with the parties it merges, even with no entries, and add the parties a later scrape brings?"""
        existing_number = "1D2025-0011"
        existing_docket = DocketFactory(
            court=self.court,
            source=Docket.SCRAPER,
            docket_number=existing_number,
            docket_number_core=make_docket_number_core(
                existing_number, court_id=self.court.pk
            ),
            pacer_case_id=None,
        )
        new_case_uuid = uuid.uuid4()
        # The third scrape hits the Docket the first one indexed. Saving it
        # only updates the changed fields in ES, so its new party gets there
        # only through index_docket_parties_in_es.
        cases = [
            ("new", "1D2025-0099", new_case_uuid, "Sunshine Holdings"),
            (
                "opinion only",
                existing_number,
                uuid.uuid4(),
                "Sunshine Holdings",
            ),
            ("rescrape", "1D2025-0099", new_case_uuid, "Gulf Coast Partners"),
        ]
        for name, docket_number, case_uuid, party_name in cases:
            with self.subTest(name):
                case = FloridaCaseFactory(
                    case_uuid=case_uuid,
                    court_id=FloridaCourtID.FIRST_COA.value,
                    docket_number=docket_number,
                    originating_cases=[],
                    transfers=[],
                    entries=[],
                    parties=[
                        FloridaCasePartyFactory(
                            name=party_name, representatives=[]
                        )
                    ],
                )

                result = fl_ingest_docket_task(
                    (case, "", ""), download_attachments=False
                )

                (docket_pk,) = result.creates.get(
                    "Docket", set()
                ) | result.updates.get("Docket", set())
                if docket_number == existing_number:
                    self.assertEqual(docket_pk, existing_docket.pk)
                hit = DocketDocument.get(id=docket_pk)
                self.assertIn(party_name, hit.party)


@override_settings(WAFFLE_CACHE_PREFIX="TexasRECAPSearchTest")
@override_flag("texas_docket_page", active=True)
class TexasRECAPSearchTest(
    AuthenticatedClientMixin, ESIndexTestCase, TestCase
):
    """Do RECAP searches show indexed Texas content only behind the texas_docket_page flag, and never in the search APIs?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Index one Texas docket and one RECAP docket, each with a document matching "Tied"."""
        cls.rebuild_index("search.Docket")
        with cls.captureOnCommitCallbacks(execute=True):
            texas_document = TexasDocumentFactory(
                docket_entry__docket__court=CourtFactory(
                    id="tex", jurisdiction="S"
                ),
                docket_entry__docket__source=Docket.SCRAPER,
                description="Tied",
            )
            recap_document = RECAPDocumentFactory(
                docket_entry__docket__court=CourtFactory(
                    id="ca1", jurisdiction="F"
                ),
                docket_entry__docket__source=Docket.RECAP,
                description="Tied",
            )
        cls.texas_docket_path = (
            f"/docket/{texas_document.docket_entry.docket_id}/"
        )
        cls.recap_docket_path = (
            f"/docket/{recap_document.docket_entry.docket_id}/"
        )

    def test_search_page_shows_texas_only_with_the_flag(self) -> None:
        """Does the search page show Texas content only to requests with the texas_docket_page flag?"""
        for q in ["Tied", ""]:
            with self.subTest(q=q):
                params = {"type": SEARCH_TYPES.RECAP, "q": q}
                with override_flag("texas_docket_page", active=False):
                    hidden = self.client.get(
                        reverse("show_results"), params
                    ).content.decode()
                shown = self.client.get(
                    reverse("show_results"), params
                ).content.decode()

                self.assertIn(self.recap_docket_path, hidden)
                self.assertNotIn(self.texas_docket_path, hidden)
                self.assertIn(self.texas_docket_path, shown)

    def test_search_apis_never_show_texas(self) -> None:
        """Do the v3 and v4 search APIs leave Texas out, even for requests with the texas_docket_page flag?"""
        for version, search_type in [
            ("v3", SEARCH_TYPES.RECAP),
            ("v4", SEARCH_TYPES.RECAP),
            ("v4", SEARCH_TYPES.DOCKETS),
        ]:
            with self.subTest(version=version, type=search_type):
                r = self.client.get(
                    reverse("search-list", kwargs={"version": version}),
                    {"type": search_type, "q": "Tied"},
                )

                self.assertIn(self.recap_docket_path, r.content.decode())
                self.assertNotIn(self.texas_docket_path, r.content.decode())


@override_settings(WAFFLE_CACHE_PREFIX="FloridaRECAPSearchTest")
@override_flag("florida_docket_page", active=True)
class FloridaRECAPSearchTest(
    AuthenticatedClientMixin, ESIndexTestCase, TestCase
):
    """Do RECAP searches show indexed Florida content only behind the florida_docket_page flag, and never in the search APIs?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Index one Florida docket and one RECAP docket, each with a document matching "Tied"."""
        cls.rebuild_index("search.Docket")
        with cls.captureOnCommitCallbacks(execute=True):
            florida_document = FloridaDocumentFactory(
                docket_entry__docket__court=CourtFactory(
                    id="fla", jurisdiction="S"
                ),
                docket_entry__docket__source=Docket.SCRAPER,
                document_name="Tied",
            )
            recap_document = RECAPDocumentFactory(
                docket_entry__docket__court=CourtFactory(
                    id="ca1", jurisdiction="F"
                ),
                docket_entry__docket__source=Docket.RECAP,
                description="Tied",
            )
        cls.florida_docket_path = (
            f"/docket/{florida_document.docket_entry.docket_id}/"
        )
        cls.recap_docket_path = (
            f"/docket/{recap_document.docket_entry.docket_id}/"
        )

    def test_search_page_shows_florida_only_with_the_flag(self) -> None:
        """Does the search page show Florida content only to requests with the florida_docket_page flag?"""
        for q in ["Tied", ""]:
            with self.subTest(q=q):
                params = {"type": SEARCH_TYPES.RECAP, "q": q}
                with override_flag("florida_docket_page", active=False):
                    hidden = self.client.get(
                        reverse("show_results"), params
                    ).content.decode()
                shown = self.client.get(
                    reverse("show_results"), params
                ).content.decode()

                self.assertIn(self.recap_docket_path, hidden)
                self.assertNotIn(self.florida_docket_path, hidden)
                self.assertIn(self.florida_docket_path, shown)

    def test_search_apis_never_show_florida(self) -> None:
        """Do the v3 and v4 search APIs leave Florida out, even for requests with the florida_docket_page flag?"""
        for version, search_type in [
            ("v3", SEARCH_TYPES.RECAP),
            ("v4", SEARCH_TYPES.RECAP),
            ("v4", SEARCH_TYPES.DOCKETS),
        ]:
            with self.subTest(version=version, type=search_type):
                r = self.client.get(
                    reverse("search-list", kwargs={"version": version}),
                    {"type": search_type, "q": "Tied"},
                )

                self.assertIn(self.recap_docket_path, r.content.decode())
                self.assertNotIn(self.florida_docket_path, r.content.decode())


@override_settings(WAFFLE_CACHE_PREFIX="SCOTUSRECAPSearchTest")
@override_flag("scotus_docket_page", active=True)
class SCOTUSRECAPSearchTest(
    AuthenticatedClientMixin, ESIndexTestCase, TestCase
):
    """Confirm RECAP search shows SCOTUS content only behind its flag, and that the search page's counts include SCOTUS documents, which have a uid instead of an id."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Index one dated SCOTUS docket and one dated RECAP docket, each with a document matching "Tied"."""
        cls.rebuild_index("search.Docket")
        # The RSS feed skips entries without a filing date, and the alert
        # estimate counts by filing date, so both need dates.
        filed = datetime.date(2024, 1, 2)
        with cls.captureOnCommitCallbacks(execute=True):
            scotus_entry = SCOTUSDocketEntryFactory(
                docket__court=CourtFactory(id="scotus", jurisdiction="F"),
                docket__date_filed=filed,
                date_filed=filed,
            )
            recap_entry = DocketEntryFactory(
                docket__court=CourtFactory(id="ca1", jurisdiction="F"),
                docket__source=Docket.RECAP,
                docket__date_filed=filed,
                date_filed=filed,
            )
            # Every docket and document URL of a docket starts with this.
            cls.scotus_docket_path = f"/docket/{scotus_entry.docket_id}/"
            cls.recap_docket_path = f"/docket/{recap_entry.docket_id}/"
            # Several SCOTUS documents, so the counts tests can tell them
            # apart from a docket count.
            cls.scotus_documents = [
                SCOTUSDocumentFactory(
                    docket_entry=scotus_entry,
                    attachment_number=n,
                    description="Tied",
                )
                for n in range(1, 6)
            ]
            cls.recap_document = RECAPDocumentFactory(
                docket_entry=recap_entry, description="Tied"
            )

    def test_search_frontend_shows_scotus_only_with_the_flag(self) -> None:
        """Until launch, the search page and the RSS search feed show SCOTUS content only to requests with the scotus_docket_page flag."""
        feed = reverse("search_feed", args=["search"])
        endpoints = [
            ("search page", reverse("show_results")),
            ("RSS search feed", feed),
        ]
        # An empty q runs the match-all query, which builds its queries
        # differently.
        for (endpoint, url), q in product(endpoints, ["Tied", ""]):
            with self.subTest(endpoint=endpoint, q=q):
                params = {"type": SEARCH_TYPES.RECAP, "q": q}
                with override_flag("scotus_docket_page", active=False):
                    hidden = self.client.get(url, params).content.decode()
                shown = self.client.get(url, params).content.decode()

                self.assertIn(self.recap_docket_path, hidden)
                self.assertNotIn(self.scotus_docket_path, hidden)
                self.assertIn(self.scotus_docket_path, shown)

    def _create_numberless_documents(self) -> list[str]:
        """Create RECAP and SCOTUS documents without a number, matching the query "Numberless", and return the links to their entries on the docket page that search results should use for them."""
        filed = datetime.date(2024, 1, 3)
        with self.captureOnCommitCallbacks(execute=True):
            recap_minute_entry = DocketEntryFactory(
                docket__court=CourtFactory(id="cand", jurisdiction="FD"),
                docket__source=Docket.RECAP,
                date_filed=filed,
                description="Numberless",
            )
            scotus_numbered_entry = SCOTUSDocketEntryFactory(
                docket__court=Court.objects.get(pk="scotus"),
                entry_number=7,
                date_filed=filed,
                description="Numberless",
            )
            scotus_minute_entry = SCOTUSDocketEntryFactory(
                docket=scotus_numbered_entry.docket,
                entry_number=None,
                date_filed=filed,
                description="Numberless",
            )
            # build() skips the factories' fixups, which would give each
            # document its entry's number.
            for document in [
                RECAPDocumentFactory.build(
                    docket_entry=recap_minute_entry, document_number=""
                ),
                SCOTUSDocumentFactory.build(
                    docket_entry=scotus_numbered_entry, document_number=None
                ),
                SCOTUSDocumentFactory.build(
                    docket_entry=scotus_minute_entry, document_number=None
                ),
            ]:
                document.save()

        recap_docket_url = recap_minute_entry.docket.get_absolute_url()
        scotus_docket_url = scotus_numbered_entry.docket.get_absolute_url()
        return [
            f"{recap_docket_url}#minute-entry-{recap_minute_entry.pk}",
            f"{scotus_docket_url}#entry-7",
            f"{scotus_docket_url}#minute-entry-{scotus_minute_entry.pk}",
        ]

    def test_search_feed_links_numberless_documents_to_their_entry(
        self,
    ) -> None:
        """RSS search feed items for RECAP and SCOTUS documents without a number, which have no page of their own, link to their entry on the docket page instead of the homepage."""
        expected = self._create_numberless_documents()

        r = self.client.get(
            reverse("search_feed", args=["search"]),
            {"type": SEARCH_TYPES.RECAP, "q": "Numberless"},
        )

        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        tree = etree.fromstring(r.content)
        hrefs = tree.xpath(
            "//atom:entry/atom:link/@href", namespaces=namespaces
        )
        # The feed makes item links absolute; compare their path and anchor.
        links = [
            urllib.parse.urlsplit(href)._replace(scheme="", netloc="").geturl()
            for href in hrefs
        ]
        self.assertCountEqual(links, expected)
        # Each summary's "Original document" link gets the same fallback.
        summary_links = [
            html.fromstring(summary).xpath("//a/@href")[0]
            for summary in tree.xpath(
                "//atom:entry/atom:summary/text()", namespaces=namespaces
            )
        ]
        self.assertCountEqual(summary_links, expected)

    def test_search_page_links_numberless_documents_to_their_entry(
        self,
    ) -> None:
        """Search page results for RECAP and SCOTUS documents without a number link to their entry on the docket page, the same as the RSS search feed."""
        expected = self._create_numberless_documents()

        r = self.client.get(
            reverse("show_results"),
            {"type": SEARCH_TYPES.RECAP, "q": "Numberless"},
        )

        links = html.fromstring(r.content.decode()).xpath(
            "//a[contains(@href, 'entry-')]/@href"
        )
        self.assertCountEqual(links, expected)

    def test_search_apis_never_show_scotus(self) -> None:
        """The v3 and v4 search APIs leave SCOTUS out even for requests with the scotus_docket_page flag, until their own launch."""
        api_v3 = reverse("search-list", kwargs={"version": "v3"})
        api_v4 = reverse("search-list", kwargs={"version": "v4"})
        endpoints = [
            ("API v3 r", api_v3, SEARCH_TYPES.RECAP),
            ("API v4 r", api_v4, SEARCH_TYPES.RECAP),
            ("API v4 d", api_v4, SEARCH_TYPES.DOCKETS),
            ("API v4 rd", api_v4, SEARCH_TYPES.RECAP_DOCUMENT),
        ]
        for (endpoint, url, search_type), q in product(
            endpoints, ["Tied", ""]
        ):
            with self.subTest(endpoint=endpoint, q=q):
                r = self.client.get(url, {"type": search_type, "q": q})

                self.assertIn(self.recap_docket_path, r.content.decode())
                self.assertNotIn(self.scotus_docket_path, r.content.decode())

    def test_alert_estimate_counts_scotus_only_with_the_flag(self) -> None:
        """The create-alert modal's estimate counts SCOTUS content only for requests with the scotus_docket_page flag, like the search page it belongs to."""
        url = reverse(
            "alert_frequency", kwargs={"version": "4", "day_count": 100}
        )
        params = {"type": SEARCH_TYPES.RECAP, "q": "Tied"}

        # The estimate counts back from today, so pin today near the
        # 2024-01-02 filing date.
        with time_machine.travel(datetime.date(2024, 2, 1), tick=False):
            with override_flag("scotus_docket_page", active=False):
                hidden = self.client.get(url, params).json()
            shown = self.client.get(url, params).json()

        # Each docket counts once as a case and once with its document.
        self.assertEqual(hidden["count_case_only"], 1)
        self.assertEqual(shown["count_case_only"], 2)

    def test_count_query_drops_inner_hits_when_hiding_scotus(self) -> None:
        """clean_count_query still strips the has_child inner_hits from a query that leaves SCOTUS, Texas and Florida out."""
        search_query, *_ = build_es_main_query(
            DocketDocument.search(),
            {"type": SEARCH_TYPES.RECAP, "q": "Tied"},
        )

        count_query = clean_count_query(search_query).to_dict()["query"][
            "bool"
        ]

        self.assertEqual(
            count_query["must_not"],
            [
                {"term": {"court_id.raw": court_id}}
                for court_id in sorted(
                    SCOTUS_COURT_IDS | TAMES_COURT_IDS | ACIS_COURT_IDS
                )
            ],
        )
        for clause in count_query["should"]:
            self.assertNotIn("inner_hits", clause.get("has_child", {}))

    @mock.patch(
        "cl.lib.search_utils.get_micro_cache_key",
        return_value="search_results_cache_scotus_test:",
    )
    @override_settings(ELASTICSEARCH_MICRO_CACHE_ENABLED=True)
    def test_search_page_cache_is_separate_per_flag(
        self, _mock: mock.MagicMock
    ) -> None:
        """A search page cached for one scotus_docket_page value is never served to a request with the other value."""
        r = get_redis_interface("CACHE")
        params = {"type": SEARCH_TYPES.RECAP, "q": "Tied"}
        for first_flag in [True, False]:
            with self.subTest(first_flag=first_flag):
                if keys := r.keys(":1:search_results_cache_scotus_test:*"):
                    r.delete(*keys)
                with override_flag("scotus_docket_page", active=first_flag):
                    self.client.get(reverse("show_results"), params)
                with override_flag(
                    "scotus_docket_page", active=not first_flag
                ):
                    second = self.client.get(reverse("show_results"), params)

                self.assertEqual(
                    self.scotus_docket_path in second.content.decode(),
                    not first_flag,
                )

    @override_settings(ELASTICSEARCH_MAX_RESULT_COUNT=1)
    def test_document_counts_include_scotus_only_on_the_search_page(
        self,
    ) -> None:
        """The search page's document count includes SCOTUS documents. The API counts leave them out, like the API results, until the API launch. ELASTICSEARCH_MAX_RESULT_COUNT=1 makes the type=rd API use its approximate count."""
        params = {"q": "Tied", "court": "scotus"}

        page = self.client.get(
            reverse("show_results"), {"type": SEARCH_TYPES.RECAP, **params}
        )
        api_r = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            {"type": SEARCH_TYPES.RECAP, **params},
        )
        api_rd = self.client.get(
            reverse("search-list", kwargs={"version": "v4"}),
            {"type": SEARCH_TYPES.RECAP_DOCUMENT, **params},
        )

        # results_details is [query time, parent count, limit, child count].
        self.assertEqual(page.context["results_details"][3], 5)
        self.assertEqual(api_r.data["document_count"], 0)
        self.assertEqual(api_rd.data["count"], 0)

    def test_notes_search_url_finds_the_noted_documents(self) -> None:
        """The "Search Notes" link for documents finds the noted RECAP and SCOTUS documents, and none of the other SCOTUS documents."""
        for document in [self.scotus_documents[0], self.recap_document]:
            NoteFactory(content_object=document, user=self.api_user)
        search_url = self.client.get(reverse("profile_notes")).context[
            "recap_search_url"
        ]
        # Users replace the "xxx" placeholder with their own terms.
        params = urllib.parse.parse_qs(
            urllib.parse.urlsplit(search_url.replace("xxx", "Tied")).query
        )

        r = self.client.get(reverse("show_results"), params)

        # results_details is [query time, parent count, limit, child count].
        self.assertEqual(r.context["results_details"][3], 2)
        content = r.content.decode()
        self.assertIn(self.recap_docket_path, content)
        self.assertIn(self.scotus_docket_path, content)


class RECAPFeedTest(RECAPSearchTestCase, ESIndexTestCase, TestCase):
    """Tests for RECAP Search Feed."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.rebuild_index("search.Docket")
        super().setUpTestData()
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    def setUp(self):
        r = get_redis_interface("CACHE")
        keys = r.keys("*search_feed_cache:*")
        if keys:
            r.delete(*keys)

    def test_do_recap_search_feed_have_content(self) -> None:
        """Can we make a RECAP Search Feed?"""
        with self.captureOnCommitCallbacks(execute=True):
            # Docket entry without date_filed it should be excluded from feed.
            de_1 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Lorem Ipsum",
                    case_name_full="Jackson & Sons Holdings vs. Bank",
                    date_filed=None,
                    date_argued=datetime.date(2013, 5, 20),
                    docket_number="1:21-bk-1234",
                    assigned_to=self.judge,
                    referred_to=self.judge_2,
                    nature_of_suit="440",
                    source=Docket.RECAP,
                ),
                date_filed=None,
                description="MOTION for Leave to File Document attachment",
            )
            RECAPDocumentFactory(
                docket_entry=de_1,
                description="Leave to File",
                document_number="1",
                is_available=True,
                page_count=5,
            )

        # Text query case.
        params = {
            "q": "Leave to File",
            "type": SEARCH_TYPES.RECAP,
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            200, response.status_code, msg="Did not get a 200 OK status code."
        )
        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        node_tests = (
            ("//atom:feed/atom:title", 1),
            ("//atom:feed/atom:link", 2),
            ("//atom:entry", 3),
            ("//atom:entry/atom:title", 3),
            ("//atom:entry/atom:link", 3),
            ("//atom:entry/atom:published", 3),
            ("//atom:entry/atom:author/atom:name", 3),
            ("//atom:entry/atom:id", 3),
            ("//atom:entry/atom:summary", 3),
        )
        xml_tree = self.assert_es_feed_content(
            node_tests, response, namespaces
        )

        # Confirm items are ordered by entry_date_filed desc
        published_format = "%Y-%m-%dT%H:%M:%S%z"
        first_item_published_str = str(
            xml_tree.xpath(
                "//atom:entry[2]/atom:published", namespaces=namespaces
            )[0].text
        )
        second_item_published_str = str(
            xml_tree.xpath(
                "//atom:entry[3]/atom:published", namespaces=namespaces
            )[0].text
        )
        first_item_published_dt = datetime.datetime.strptime(
            first_item_published_str, published_format
        )
        second_item_published_dt = datetime.datetime.strptime(
            second_item_published_str, published_format
        )
        self.assertGreater(
            first_item_published_dt,
            second_item_published_dt,
            msg="The first item should be newer than the second item.",
        )

        # Filter case.
        params = {
            "court": self.court.pk,
            "type": SEARCH_TYPES.RECAP,
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            200, response.status_code, msg="Did not get a 200 OK status code."
        )
        node_tests = (
            ("//atom:feed/atom:title", 1),
            ("//atom:feed/atom:link", 2),
            ("//atom:entry", 2),
            ("//atom:entry/atom:title", 2),
            ("//atom:entry/atom:link", 2),
            ("//atom:entry/atom:published", 2),
            ("//atom:entry/atom:author/atom:name", 2),
            ("//atom:entry/atom:id", 2),
            ("//atom:entry/atom:summary", 2),
        )
        self.assert_es_feed_content(node_tests, response, namespaces)

        # Match all case.
        params = {
            "type": SEARCH_TYPES.RECAP,
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            200, response.status_code, msg="Did not get a 200 OK status code."
        )
        node_tests = (
            ("//atom:feed/atom:title", 1),
            ("//atom:feed/atom:link", 2),
            ("//atom:entry", 3),
            ("//atom:entry/atom:title", 3),
            ("//atom:entry/atom:link", 3),
            ("//atom:entry/atom:published", 3),
            ("//atom:entry/atom:author/atom:name", 3),
            ("//atom:entry/atom:id", 3),
            ("//atom:entry/atom:summary", 3),
        )
        self.assert_es_feed_content(node_tests, response, namespaces)

        # Parent Filter + Child Filter + Query string + Parties
        params = {
            "type": SEARCH_TYPES.RECAP,
            "court": self.court.pk,
            "document_number": 1,
            "q": "Document attachment",
            "party_name": "Defendant Jane Roe",
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            200, response.status_code, msg="Did not get a 200 OK status code."
        )
        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        node_tests = (
            ("//atom:feed/atom:title", 1),
            ("//atom:feed/atom:link", 2),
            ("//atom:entry", 1),
            ("//atom:entry/atom:title", 1),
            ("//atom:entry/atom:link", 1),
            ("//atom:entry/atom:published", 1),
            ("//atom:entry/atom:author/atom:name", 1),
            ("//atom:entry/atom:id", 1),
            ("//atom:entry/atom:summary", 1),
        )
        self.assert_es_feed_content(node_tests, response, namespaces)

        # Only party filters. Return all the RECAPDocuments where parent dockets
        # match the party filters.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "party_name": "Defendant Jane Roe",
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            200, response.status_code, msg="Did not get a 200 OK status code."
        )
        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        node_tests = (
            ("//atom:feed/atom:title", 1),
            ("//atom:feed/atom:link", 2),
            ("//atom:entry", 2),
            ("//atom:entry/atom:title", 2),
            ("//atom:entry/atom:link", 2),
            ("//atom:entry/atom:published", 2),
            ("//atom:entry/atom:author/atom:name", 2),
            ("//atom:entry/atom:id", 2),
            ("//atom:entry/atom:summary", 2),
        )
        self.assert_es_feed_content(node_tests, response, namespaces)

    def test_cleanup_control_characters_for_xml_rendering(self) -> None:
        """Can we remove control characters in the plain_text for a proper XML rendering?"""
        with (
            mock.patch(
                "cl.search.documents.escape",
                return_value="Lorem ipsum control chars \x07\x08\x0b.",
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            de_1 = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.court,
                    case_name="Lorem Ipsum",
                    date_filed=datetime.date(2020, 5, 20),
                    source=Docket.RECAP,
                ),
                date_filed=datetime.date(2020, 5, 20),
                description="MOTION for Leave to File Document attachment",
            )
            RECAPDocumentFactory(
                docket_entry=de_1,
                description="Control chars test",
                document_number="1",
                is_available=True,
                plain_text="Lorem ipsum control chars \x07\x08\x0b.",
            )

        params = {
            "q": "Lorem ipsum control chars",
            "type": SEARCH_TYPES.RECAP,
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            200, response.status_code, msg="Did not get a 200 OK status code."
        )
        xml_tree = etree.fromstring(response.content)
        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        entry_summary = "//atom:entry/atom:summary"

        # Confirm the summary is properly rendered without control chars.
        # And without highlighting
        expected_summary = "Lorem ipsum control chars ."
        actual_summary = xml_tree.xpath(entry_summary, namespaces=namespaces)[
            0
        ].text
        self.assertIn(expected_summary, actual_summary)
        with self.captureOnCommitCallbacks(execute=True):
            de_1.delete()

    def test_catch_es_errors(self) -> None:
        """Can we catch es errors and just render an empty feed?"""
        # Bad syntax error.
        params = {
            "q": "Leave /:",
            "type": SEARCH_TYPES.RECAP,
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            400, response.status_code, msg="Did not get a 400 OK status code."
        )
        self.assertEqual(
            "Invalid search syntax. Please check your request and try again.",
            response.content.decode(),
        )
        # Unbalanced parentheses
        params = {
            "q": "(Leave ",
            "type": SEARCH_TYPES.RECAP,
        }
        response = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(
            400, response.status_code, msg="Did not get a 400 OK status code."
        )
        self.assertEqual(
            "Invalid search syntax. Please check your request and try again.",
            response.content.decode(),
        )

    @override_settings(ELASTICSEARCH_FEED_MICRO_CACHE_ENABLED=True)
    @mock.patch("cl.lib.elasticsearch_utils.build_search_feed_query")
    def test_recap_feed_cache_hit(self, mock_build_query: mock.Mock) -> None:
        """Can we cache RECAP feed results and retrieve them on subsequent requests?"""
        mock_build_query.side_effect = build_search_feed_query

        params = {
            "type": SEARCH_TYPES.RECAP,
            "court": self.court.pk,
        }

        # First request - results will be cached
        response_1 = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(200, response_1.status_code)
        # build_search_feed_query should be called on first request
        self.assertEqual(mock_build_query.call_count, 1)

        # Second request with same parameters should return cached results
        response_2 = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(200, response_2.status_code)
        # build_search_feed_query should NOT be called again (cache hit)
        self.assertEqual(
            mock_build_query.call_count,
            1,
            msg="build_search_feed_query should only be called once when cache hits",
        )

        # Responses should be identical
        self.assertEqual(response_1.content, response_2.content)

        # Verify content is valid feed XML
        xml_tree = etree.fromstring(response_2.content)
        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        entries = xml_tree.xpath("//atom:entry", namespaces=namespaces)
        self.assertGreater(len(entries), 0, msg="Feed should contain entries")

    @override_settings(ELASTICSEARCH_FEED_MICRO_CACHE_ENABLED=True)
    @mock.patch("cl.lib.elasticsearch_utils.build_search_feed_query")
    def test_recap_feed_cache_miss_on_different_params(
        self, mock_build_query: mock.Mock
    ) -> None:
        """Does cache miss when parameters change?"""
        # Set up the mock to call the real function
        mock_build_query.side_effect = build_search_feed_query

        params_1 = {
            "type": SEARCH_TYPES.RECAP,
            "court": self.court.pk,
        }
        params_2 = {
            "type": SEARCH_TYPES.RECAP,
            "q": "Leave to File",
        }

        # First request
        response_1 = self.client.get(
            reverse("search_feed", args=["search"]),
            params_1,
        )
        self.assertEqual(200, response_1.status_code)
        # build_search_feed_query should be called on first request
        self.assertEqual(mock_build_query.call_count, 1)

        # Second request with different parameters should not hit same cache
        response_2 = self.client.get(
            reverse("search_feed", args=["search"]),
            params_2,
        )
        self.assertEqual(200, response_2.status_code)
        # build_search_feed_query should be called again (cache miss)
        self.assertEqual(
            mock_build_query.call_count,
            2,
            msg="build_search_feed_query should be called twice for different parameters",
        )

        # Responses should be different
        self.assertNotEqual(response_1.content, response_2.content)

    @override_settings(ELASTICSEARCH_FEED_MICRO_CACHE_ENABLED=False)
    @mock.patch("cl.lib.elasticsearch_utils.build_search_feed_query")
    def test_recap_feed_no_cache_when_disabled(
        self, mock_build_query: mock.Mock
    ) -> None:
        """Does caching not occur when ELASTICSEARCH_API_MICRO_CACHE_ENABLED is False?"""
        # Set up the mock to call the real function
        mock_build_query.side_effect = build_search_feed_query

        params = {
            "type": SEARCH_TYPES.RECAP,
            "court": self.court.pk,
        }

        # Make two requests - caching should be disabled
        response_1 = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(200, response_1.status_code)
        # build_search_feed_query should be called on first request
        self.assertEqual(mock_build_query.call_count, 1)

        response_2 = self.client.get(
            reverse("search_feed", args=["search"]),
            params,
        )
        self.assertEqual(200, response_2.status_code)
        # build_search_feed_query should be called again (no cache)
        self.assertEqual(
            mock_build_query.call_count,
            2,
            msg="build_search_feed_query should be called twice when caching disabled",
        )

        # Both responses should still be identical (same query)
        # but they are generated independently without cache
        self.assertEqual(response_1.content, response_2.content)

        # Verify content is valid feed XML
        xml_tree = etree.fromstring(response_2.content)
        namespaces = {"atom": "http://www.w3.org/2005/Atom"}
        entries = xml_tree.xpath("//atom:entry", namespaces=namespaces)
        self.assertGreater(len(entries), 0, msg="Feed should contain entries")


class IndexDocketRECAPDocumentsCommandTest(
    ESIndexTestCase, TransactionTestCase
):
    """cl_index_parent_and_child_docs command tests for Elasticsearch."""

    def setUp(self):
        self.factory = RequestFactory()
        self.site = admin.site
        self.rebuild_index("search.Docket")
        self.court = CourtFactory(id="canb", jurisdiction="FB")
        # Non-recap Docket
        DocketFactory(
            court=self.court,
            date_filed=datetime.date(2016, 8, 16),
            date_argued=datetime.date(2012, 6, 23),
            source=Docket.HARVARD,
        )
        self.de = DocketEntryFactory(
            docket=DocketFactory(
                court=self.court,
                date_filed=datetime.date(2015, 8, 16),
                docket_number="1:21-bk-1234",
                nature_of_suit="440",
                source=Docket.RECAP,
            ),
            entry_number=1,
            date_filed=datetime.date(2015, 8, 19),
        )
        self.rd = RECAPDocumentFactory(
            docket_entry=self.de,
            document_number="1",
        )
        self.rd_att = RECAPDocumentFactory(
            docket_entry=self.de,
            document_number="1",
            attachment_number=2,
            document_type=RECAPDocument.ATTACHMENT,
        )
        self.de_1 = DocketEntryFactory(
            docket=DocketFactory(
                court=self.court,
                date_filed=datetime.date(2016, 8, 16),
                date_argued=datetime.date(2012, 6, 23),
                source=Docket.RECAP,
            ),
            entry_number=None,
            date_filed=datetime.date(2014, 7, 19),
        )
        self.rd_2 = RECAPDocumentFactory(
            docket_entry=self.de_1,
            document_number="",
        )
        self.delete_index("search.Docket")
        self.create_index("search.Docket")

        self.r = get_redis_interface("CACHE")
        keys = self.r.keys(compose_redis_key(SEARCH_TYPES.RECAP))
        if keys:
            self.r.delete(*keys)

    def test_cl_index_parent_and_child_docs_command(self):
        """Confirm the command can properly index Dockets and their RECAPDocuments into the ES."""
        s = DocketDocument.search().query("match_all")
        self.assertEqual(s.count(), 0)
        # Call cl_index_parent_and_child_docs command.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
        )

        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="docket"))
        self.assertEqual(s.count(), 2, msg="Wrong number of Dockets returned.")

        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="recap_document"))
        self.assertEqual(
            s.count(), 3, msg="Wrong number of RECAPDocuments returned."
        )

        # RECAPDocuments are indexed.
        rds_pks = [
            self.rd.pk,
            self.rd_att.pk,
            self.rd_2.pk,
        ]
        for rd_pk in rds_pks:
            self.assertTrue(
                ESRECAPDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP)
            )

        s = DocketDocument.search()
        s = s.query("parent_id", type="recap_document", id=self.de.docket.pk)
        self.assertEqual(
            s.count(), 2, msg="Wrong number of RECAPDocuments returned."
        )

        s = DocketDocument.search()
        s = s.query("parent_id", type="recap_document", id=self.de_1.docket.pk)
        self.assertEqual(
            s.count(), 1, msg="Wrong number of RECAPDocuments returned."
        )

    def test_log_and_get_last_document_id(self):
        """Can we log and get the last docket indexed to/from redis?"""
        last_values = log_last_document_indexed(
            1001, compose_redis_key(SEARCH_TYPES.RECAP)
        )
        self.assertEqual(last_values["last_document_id"], 1001)

        last_values = log_last_document_indexed(
            2001, compose_redis_key(SEARCH_TYPES.RECAP)
        )
        self.assertEqual(last_values["last_document_id"], 2001)

        last_document_id = get_last_parent_document_id_processed(
            compose_redis_key(SEARCH_TYPES.RECAP)
        )
        self.assertEqual(last_document_id, 2001)

        keys = self.r.keys(compose_redis_key(SEARCH_TYPES.RECAP))
        if keys:
            self.r.delete(*keys)

    def test_index_dockets_in_bulk_task(self):
        """Confirm the command can properly index dockets in bulk from the ready_mix_cases_project command."""
        court = CourtFactory(id="canb", jurisdiction="FB")
        d_1 = DocketFactory(
            court=court,
            date_filed=datetime.date(2019, 8, 16),
            source=Docket.RECAP,
        )
        BankruptcyInformationFactory(docket=d_1, chapter="7")

        d_2 = DocketFactory(
            court=court,
            date_filed=datetime.date(2020, 8, 16),
            source=Docket.RECAP,
        )
        BankruptcyInformationFactory(docket=d_2, chapter="7")

        d_3 = DocketFactory(
            court=court,
            date_filed=datetime.date(2021, 8, 16),
            source=Docket.RECAP,
        )
        BankruptcyInformationFactory(docket=d_3, chapter="7")

        d_4 = DocketFactory(
            court=court,
            date_filed=datetime.date(2021, 8, 16),
            source=Docket.RECAP,
        )
        BankruptcyInformationFactory(docket=d_4, chapter="13")

        self.delete_index("search.Docket")
        self.create_index("search.Docket")

        s = DocketDocument.search().query("match_all")
        self.assertEqual(s.count(), 0)
        # Call cl_index_parent_and_child_docs command.
        call_command(
            "ready_mix_cases_project",
            task="re-index-dockets",
            court_type="bankruptcy",
            queue="celery",
        )

        s = DocketDocument.search().query("match_all")
        self.assertEqual(s.count(), 3)

        d_1.delete()
        d_2.delete()
        d_3.delete()
        d_4.delete()

    def test_cl_index_only_parent_or_child_documents_command(self):
        """Confirm the command can properly index only RECAPDocuments or only Dockets into ES."""
        s = DocketDocument.search().query("match_all")
        self.assertEqual(s.count(), 0)
        # Call cl_index_parent_and_child_docs command for dockets.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            document_type="parent",
        )
        # Two dockets should be indexed.
        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="docket"))
        self.assertEqual(s.count(), 2, msg="Wrong number of Dockets returned.")
        # No RECAPDocuments should be indexed.
        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="recap_document"))
        self.assertEqual(
            s.count(), 0, msg="Wrong number of RECAPDocuments returned."
        )
        # Now index only RECAPDocuments.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            document_type="child",
        )
        s = DocketDocument.search()
        # 3 RECAPDocuments should be indexed.
        s = s.query(Q("match", docket_child="recap_document"))
        self.assertEqual(
            s.count(), 3, msg="Wrong number of RECAPDocuments returned."
        )
        # RECAPDocuments are indexed.
        rds_pks = [
            self.rd.pk,
            self.rd_att.pk,
            self.rd_2.pk,
        ]
        for rd_pk in rds_pks:
            self.assertTrue(
                ESRECAPDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP)
            )

        # Confirm parent-child relation.
        s = DocketDocument.search()
        s = s.query("parent_id", type="recap_document", id=self.de.docket.pk)
        self.assertEqual(
            s.count(), 2, msg="Wrong number of RECAPDocuments returned."
        )
        s = DocketDocument.search()
        s = s.query("parent_id", type="recap_document", id=self.de_1.docket.pk)
        self.assertEqual(
            s.count(), 1, msg="Wrong number of RECAPDocuments returned."
        )

    def test_index_only_child_docs_when_parent_docs_are_missed(self):
        """Confirm that the command can index only RECAP Documents when the parent Docket is missed. Afterward, when the Docket is indexed, the RDs are properly linked to the Docket."""
        s = DocketDocument.search().query("match_all")
        self.assertEqual(s.count(), 0)
        # Call cl_index_parent_and_child_docs command for RECAPDocuments.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            document_type="child",
        )

        # Dockets are not indexed yet.
        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="docket"))
        self.assertEqual(s.count(), 0, msg="Wrong number of Dockets returned.")

        # RECAPDocuments should be indexed.
        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="recap_document"))
        self.assertEqual(
            s.count(), 3, msg="Wrong number of RECAPDocuments returned."
        )

        # RECAPDocuments are indexed.
        rds_pks = [
            self.rd.pk,
            self.rd_att.pk,
            self.rd_2.pk,
        ]
        for rd_pk in rds_pks:
            self.assertTrue(
                ESRECAPDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP)
            )

        s = DocketDocument.search()
        s = s.query("parent_id", type="recap_document", id=self.de.docket.pk)
        self.assertEqual(
            s.count(), 2, msg="Wrong number of RECAPDocuments returned."
        )
        s = DocketDocument.search()
        s = s.query("parent_id", type="recap_document", id=self.de_1.docket.pk)
        self.assertEqual(
            s.count(), 1, msg="Wrong number of RECAPDocuments returned."
        )

        # Call cl_index_parent_and_child_docs command for RECAPDocuments.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            document_type="parent",
        )

        # Confirm parent-child relation.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": f"docket_id:{self.de.docket.pk}",
        }
        r = self.client.get("/", params)
        tree = html.fromstring(r.content.decode())
        article = tree.xpath("//article")
        parent_count = len(article)
        self.assertEqual(1, parent_count)
        child_count = len(article[0].xpath(".//h4"))
        self.assertEqual(2, child_count)

    @mock.patch("cl.search.deletion_utils.delete_from_ia")
    @mock.patch("cl.search.deletion_utils.invalidate_cloudfront")
    def test_re_index_recap_documents_sealed(
        self, mock_delete_from_ia, mock_invalidate_cloudfront
    ):
        """Test cl_re_index_rds_sealed to confirm that it properly re-indexes sealed RECAPDocuments from the provided start_date."""
        rd_1 = RECAPDocumentFactory(
            docket_entry=self.de,
            document_number="1",
            attachment_number=3,
            document_type=RECAPDocument.ATTACHMENT,
            is_sealed=False,
            filepath_local="test.pdf",
            plain_text="Lorem Ipsum dolor",
        )
        rd_2 = RECAPDocumentFactory(
            docket_entry=self.de_1,
            document_number="2",
            attachment_number=4,
            is_sealed=False,
            filepath_local="test.pdf",
            document_type=RECAPDocument.ATTACHMENT,
            plain_text="Lorem Ipsum dolor not sealed",
        )

        # Call cl_index_parent_and_child_docs command for RECAPDocuments.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            document_type="child",
        )

        # RECAPDocuments should be indexed.
        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="recap_document"))
        self.assertEqual(
            s.count(), 5, msg="Wrong number of RECAPDocuments returned."
        )

        es_rd_1 = ESRECAPDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertEqual(es_rd_1.plain_text, rd_1.plain_text)
        self.assertEqual(es_rd_1.filepath_local, rd_1.filepath_local)

        es_rd_2 = ESRECAPDocument.get(id=ES_CHILD_ID(rd_2.pk).RECAP)
        self.assertEqual(es_rd_2.plain_text, rd_2.plain_text)
        self.assertEqual(es_rd_2.filepath_local, rd_2.filepath_local)

        # Call seal_documents action.
        recap_admin = RECAPDocumentAdmin(RECAPDocument, self.site)
        recap_admin.message_user = mock.Mock()
        url = reverse("admin:search_recapdocument_changelist")
        request = self.factory.post(url)
        queryset = RECAPDocument.objects.filter(pk__in=[rd_1.pk])
        mock_date = now().replace(day=15, hour=0)
        with (
            mock.patch("cl.lib.es_signal_processor.update_es_documents"),
            time_machine.travel(mock_date, tick=False),
        ):
            recap_admin.seal_documents(request, queryset)

        recap_admin.message_user.assert_called_once_with(
            request,
            "Successfully sealed and removed 1 document(s).",
            messages.SUCCESS,
        )

        # Re-index RDs sealed documents.
        rd_1.refresh_from_db()
        with time_machine.travel(mock_date, tick=False):
            call_command(
                "cl_re_index_rds_sealed",
                queue="celery",
                start_date=rd_1.date_modified,
                testing_mode=True,
            )

        # Confirm that only the sealed document "rd_1" was cleaned in ES.
        es_rd_1 = ESRECAPDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertEqual(es_rd_1.plain_text, "")
        self.assertEqual(es_rd_1.filepath_local, None)

        es_rd_2 = ESRECAPDocument.get(id=ES_CHILD_ID(rd_2.pk).RECAP)
        self.assertEqual(es_rd_2.plain_text, rd_2.plain_text)
        self.assertEqual(es_rd_2.filepath_local, rd_2.filepath_local)


class IndexSCOTUSCommandTest(ESIndexTestCase, TestCase):
    """cl_index_parent_and_child_docs --source tests: indexing a non-RECAP docket source (SCOTUS) must pick the same Dockets and documents the ES signal processor would."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create one SCOTUS Docket per data shape the signals index or skip, plus a RECAP Docket to check sources don't leak into each other."""
        court = CourtFactory(id="scotus", jurisdiction="F")
        cls.full_docket = ScotusDocketMetadataFactory(
            docket__court=court, docket__source=Docket.SCRAPER
        ).docket
        entry = SCOTUSDocketEntryFactory(docket=cls.full_docket)
        cls.sd_1 = SCOTUSDocumentFactory(
            docket_entry=entry, attachment_number=1
        )
        cls.sd_2 = SCOTUSDocumentFactory(
            docket_entry=entry, attachment_number=2
        )
        # Metadata but no entries, as merge_scotus_docket does for a docket
        # without entries.
        cls.metadata_only_docket = ScotusDocketMetadataFactory(
            docket__court=court, docket__source=Docket.SCRAPER
        ).docket
        # No metadata, but signals still index it through its document.
        cls.sd_3 = SCOTUSDocumentFactory(
            docket_entry__docket__court=court,
            docket_entry__docket__source=Docket.SCRAPER,
        )
        cls.document_only_docket = cls.sd_3.docket_entry.docket
        # A scotus Docket with no SCOTUS content (like one created only for a
        # scraped opinion) and an entry-only one aren't indexed by signals.
        DocketFactory(court=court, source=Docket.SCRAPER)
        SCOTUSDocketEntryFactory(
            docket__court=court, docket__source=Docket.SCRAPER
        )
        cls.rd = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=DocketFactory(
                    court=CourtFactory(id="canb", jurisdiction="FB"),
                    source=Docket.RECAP,
                )
            )
        )

    def setUp(self) -> None:
        """Start every test from an empty Docket index and no auto-resume offsets logged in Redis."""
        # rebuild_index would populate the index from the DB.
        self.delete_index("search.Docket")
        self.create_index("search.Docket")
        self.r = get_redis_interface("CACHE")
        self.redis_keys = [
            compose_redis_key(SEARCH_TYPES.RECAP),
            *[
                compose_redis_key(
                    SEARCH_TYPES.RECAP,
                    source_name="scotus",
                    document_type=document_type,
                )
                for document_type in [None, "parent", "child"]
            ],
        ]
        self.r.delete(*self.redis_keys)

    def tearDown(self) -> None:
        """Remove the auto-resume offsets the test logged in Redis."""
        self.r.delete(*self.redis_keys)
        super().tearDown()

    def _index(self, source: str = "scotus", **options) -> None:
        """Run the command for a docket source with the given options."""
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            source=source,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
            **options,
        )

    def _indexed_docket_ids(self) -> set[int]:
        """Return the pks of the Dockets currently in the index."""
        s = DocketDocument.search().query(Q("match", docket_child="docket"))
        return {hit.docket_id for hit in s.extra(size=100).execute()}

    def assertSCOTUSDocumentsIndexed(self) -> None:
        """Assert every SCOTUSDocument is indexed under its scotusd_ id with its uid fields instead of the RECAP-only ids, routed and joined to its own Docket, and that no RECAPDocument was indexed."""
        for sd in [self.sd_1, self.sd_2, self.sd_3]:
            docket_id = sd.docket_entry.docket_id
            with self.subTest(sd=sd.pk):
                doc = ESRECAPDocument.get(
                    id=ES_CHILD_ID(sd.pk).SCOTUS, routing=docket_id
                )
                self.assertIsNone(doc.id)
                self.assertIsNone(doc.docket_entry_id)
                self.assertEqual(doc.uid, f"scotus_{sd.pk}")
                self.assertEqual(
                    doc.docket_entry_uid, f"scotus_{sd.docket_entry_id}"
                )
                self.assertEqual(doc.meta.routing, str(docket_id))
                self.assertEqual(doc.docket_child.parent, docket_id)
        s = DocketDocument.search().query(
            Q("match", docket_child="recap_document")
        )
        self.assertEqual(s.count(), 3)

    def test_parent_then_child(self) -> None:
        """Dockets with metadata or a document are indexed, opinion-only and entry-only ones aren't, and children land under their parents."""
        self._index(document_type="parent")
        self.assertEqual(
            self._indexed_docket_ids(),
            {
                self.full_docket.pk,
                self.metadata_only_docket.pk,
                self.document_only_docket.pk,
            },
        )

        self._index(document_type="child")
        self.assertSCOTUSDocumentsIndexed()

    def test_child_only(self) -> None:
        """Children can be indexed before their parents, routed by their own docket."""
        self._index(document_type="child")
        self.assertSCOTUSDocumentsIndexed()

    def test_recap_source_is_unchanged(self) -> None:
        """The default source still indexes only RECAP content."""
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )
        self.assertEqual(
            self._indexed_docket_ids(), {self.rd.docket_entry.docket_id}
        )
        self.assertTrue(
            ESRECAPDocument.exists(id=ES_CHILD_ID(self.rd.pk).RECAP)
        )
        # The RECAPDocument is the only child: no SCOTUSDocument leaked in.
        s = DocketDocument.search().query(
            Q("match", docket_child="recap_document")
        )
        self.assertEqual(s.count(), 1)

    def test_auto_resume_uses_its_own_redis_key(self) -> None:
        """A SCOTUS run resumes from the SCOTUS key, not from RECAP's, and the RECAP key keeps its existing name."""
        self.assertEqual(
            compose_redis_key(SEARCH_TYPES.RECAP), "es_r_indexing:log"
        )
        self.assertEqual(
            compose_redis_key(SEARCH_TYPES.RECAP, source_name="scotus"),
            "es_r_scotus_indexing:log",
        )
        self.assertEqual(
            compose_redis_key(
                SEARCH_TYPES.RECAP,
                source_name="scotus",
                document_type="parent",
            ),
            "es_r_scotus_parent_indexing:log",
        )
        log_last_document_indexed(
            10_000_000, compose_redis_key(SEARCH_TYPES.RECAP)
        )
        log_last_document_indexed(
            self.document_only_docket.pk,
            compose_redis_key(
                SEARCH_TYPES.RECAP,
                source_name="scotus",
                document_type="parent",
            ),
        )

        self._index(document_type="parent", auto_resume=True)

        # full_docket and metadata_only_docket were created before it, so
        # they're below the logged offset.
        self.assertEqual(
            self._indexed_docket_ids(), {self.document_only_docket.pk}
        )

    def test_child_auto_resume_ignores_the_parent_offset(self) -> None:
        """A child run doesn't resume from a parent run's offset: parent runs log Docket pks, child runs walk document pks."""
        log_last_document_indexed(
            10_000_000,
            compose_redis_key(
                SEARCH_TYPES.RECAP,
                source_name="scotus",
                document_type="parent",
            ),
        )

        self._index(document_type="child", auto_resume=True)

        self.assertSCOTUSDocumentsIndexed()

    def test_each_scotus_mode_logs_and_resumes_from_its_own_key(
        self,
    ) -> None:
        """Every SCOTUS mode logs its progress to its own Redis key once it reaches the 1,000-item logging point, and a resumed run starts from the logged pk."""
        court = Court.objects.get(pk="scotus")
        # The command only logs every 1,000 items, so add enough Dockets and
        # documents for every mode to reach that point. bulk_create skips the
        # ES signals, and the tasks are mocked below.
        new_dockets = Docket.objects.bulk_create(
            DocketFactory.build(
                court=court, appeal_from=None, source=Docket.SCRAPER
            )
            for _ in range(1000)
        )
        ScotusDocketMetadata.objects.bulk_create(
            ScotusDocketMetadataFactory.build(docket=docket)
            for docket in new_dockets
        )
        entry = SCOTUSDocketEntryFactory(docket=self.full_docket)
        new_documents = SCOTUSDocument.objects.bulk_create(
            SCOTUSDocumentFactory.build(
                docket_entry=entry, document_number=1, attachment_number=i
            )
            for i in range(1, 1001)
        )
        docket_pks = sorted(
            [
                self.full_docket.pk,
                self.metadata_only_docket.pk,
                self.document_only_docket.pk,
                *[docket.pk for docket in new_dockets],
            ]
        )
        document_pks = sorted(
            [
                self.sd_1.pk,
                self.sd_2.pk,
                self.sd_3.pk,
                *[document.pk for document in new_documents],
            ]
        )
        cases = [
            (None, index_parent_and_child_docs, docket_pks),
            ("parent", index_parent_or_child_docs_in_es, docket_pks),
            ("child", index_parent_or_child_docs_in_es, document_pks),
        ]
        for document_type, task, pks in cases:
            with self.subTest(document_type=document_type):
                self.r.delete(*self.redis_keys)
                key = compose_redis_key(
                    SEARCH_TYPES.RECAP,
                    source_name="scotus",
                    document_type=document_type,
                )

                with mock.patch.object(task, "si"):
                    self._index(document_type=document_type)

                # The 1,000th pk is logged, to this mode's key only.
                self.assertEqual(
                    [k for k in self.redis_keys if self.r.exists(k)], [key]
                )
                self.assertEqual(
                    get_last_parent_document_id_processed(key), pks[999]
                )

                with mock.patch.object(task, "si") as mock_si:
                    self._index(document_type=document_type, auto_resume=True)

                scheduled = [
                    pk
                    for call in mock_si.call_args_list
                    for pk in call.args[0]
                ]
                self.assertEqual(scheduled, pks[999:])

    def test_missing_checks_each_source_document_id(self) -> None:
        """--missing looks documents up by their source's _id prefix, so only the one actually missing from ES is scheduled again, with its source passed to the task."""
        cases = [
            ("recap", self.rd, ES_CHILD_ID(self.rd.pk).RECAP),
            ("scotus", self.sd_2, ES_CHILD_ID(self.sd_2.pk).SCOTUS),
        ]
        for source, document, es_id in cases:
            with self.subTest(source=source):
                self._index(source=source)
                ESRECAPDocument.get(
                    id=es_id, routing=document.docket_entry.docket_id
                ).delete(refresh=True)

                with mock.patch.object(
                    index_parent_or_child_docs_in_es, "si"
                ) as mock_si:
                    self._index(
                        source=source, document_type="child", missing=True
                    )

                scheduled = [
                    pk
                    for call in mock_si.call_args_list
                    for pk in call.args[0]
                ]
                self.assertEqual(scheduled, [document.pk])
                self.assertEqual(
                    {
                        call.kwargs.get("source_name")
                        for call in mock_si.call_args_list
                    },
                    {source},
                )

    def test_rejects_unsupported_combinations(self) -> None:
        """Unknown sources are rejected, and non-RECAP sources only work with the RECAP search type and without the event-table mode."""
        cases = [
            {"source": "unknown", "search_type": SEARCH_TYPES.RECAP},
            {"source": "scotus", "search_type": SEARCH_TYPES.OPINION},
            {
                "source": "scotus",
                "search_type": SEARCH_TYPES.RECAP,
                "update_from_event_tables": EventTable.DOCKET,
            },
        ]
        for options in cases:
            with (
                self.subTest(options=options),
                self.assertRaises(CommandError),
            ):
                call_command(
                    "cl_index_parent_and_child_docs", queue="celery", **options
                )


class SCOTUSIndexingParityTest(ESIndexTestCase, TestCase):
    """A backfill with cl_index_parent_and_child_docs must index exactly what the ES signal processor indexes for the same SCOTUS data."""

    def _indexed_docs(self) -> dict[str, tuple[str | None, dict]]:
        """Return every document in the index as {_id: (_routing, _source)}, without the indexing timestamp, which differs between runs."""
        hits = DocketDocument.search().extra(size=100).execute()
        return {
            hit.meta.id: (
                getattr(hit.meta, "routing", None),
                {k: v for k, v in hit.to_dict().items() if k != "timestamp"},
            )
            for hit in hits
        }

    def test_command_indexes_what_signals_index(self) -> None:
        """For every real SCOTUS data shape, both a single run and a parent then child run index the same documents, with the same routing and content, as the signals."""
        court = CourtFactory(id="scotus", jurisdiction="F")
        with self.captureOnCommitCallbacks(execute=True):
            # capital_case=True, so its propagation to the Docket and its
            # documents is compared too.
            full_docket = ScotusDocketMetadataFactory(
                docket__court=court,
                docket__source=Docket.SCRAPER,
                capital_case=True,
            ).docket
            SCOTUSDocumentFactory(docket_entry__docket=full_docket)
            ScotusDocketMetadataFactory(
                docket__court=court, docket__source=Docket.SCRAPER
            )
            SCOTUSDocumentFactory(
                docket_entry__docket__court=court,
                docket_entry__docket__source=Docket.SCRAPER,
            )
            DocketFactory(court=court, source=Docket.SCRAPER)
            SCOTUSDocketEntryFactory(
                docket__court=court, docket__source=Docket.SCRAPER
            )
        signal_docs = self._indexed_docs()

        for document_types in [[None], ["parent", "child"]]:
            with self.subTest(document_types=document_types):
                self.delete_index("search.Docket")
                self.create_index("search.Docket")
                for document_type in document_types:
                    call_command(
                        "cl_index_parent_and_child_docs",
                        search_type=SEARCH_TYPES.RECAP,
                        source="scotus",
                        document_type=document_type,
                        queue="celery",
                        pk_offset=0,
                        testing_mode=True,
                    )
                self.assertEqual(self._indexed_docs(), signal_docs)


class IndexFloridaCommandTest(ESIndexTestCase, TestCase):
    """Does cl_index_parent_and_child_docs --source florida backfill the Florida Dockets and documents that were never indexed, like the ones merged before Florida was an ES source?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create one Docket per Florida data shape. The signals don't index them, since a TestCase never commits."""
        court = CourtFactory(id="fladistctapp1", jurisdiction="SA")
        entry = FloridaDocketEntryFactory(
            docket__court=court, docket__source=Docket.SCRAPER
        )
        cls.docket_with_documents = entry.docket
        cls.fd_1 = FloridaDocumentFactory(docket_entry=entry)
        cls.fd_2 = FloridaDocumentFactory(docket_entry=entry)
        # An ACIS docket with no entries yet.
        cls.docket_without_entries = DocketFactory(
            court=court, source=Docket.SCRAPER
        )
        # A docket that only holds a scraped opinion.
        OpinionClusterFactory(
            docket=DocketFactory(court=court, source=Docket.SCRAPER)
        )

    def setUp(self) -> None:
        """Start every test from an empty Docket index."""
        self.delete_index("search.Docket")
        self.create_index("search.Docket")

    def _index(self, **options) -> None:
        """Run the command for the Florida source with the given options."""
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            source="florida",
            queue="celery",
            pk_offset=0,
            testing_mode=True,
            **options,
        )

    def _indexed_docket_ids(self) -> set[int]:
        """Return the pks of the Dockets currently in the index."""
        s = DocketDocument.search().query(Q("match", docket_child="docket"))
        return {hit.docket_id for hit in s.extra(size=100).execute()}

    def assertFloridaDocumentsIndexed(self) -> None:
        """Assert every FloridaDocument is indexed under its floridad_ id with its uid fields, routed and joined to its own Docket."""
        docket_id = self.docket_with_documents.pk
        for fd in [self.fd_1, self.fd_2]:
            with self.subTest(fd=fd.pk):
                doc = ESRECAPDocument.get(
                    id=ES_CHILD_ID(fd.pk).FLORIDA, routing=docket_id
                )
                self.assertIsNone(doc.id)
                self.assertEqual(doc.uid, f"florida_{fd.pk}")
                self.assertEqual(
                    doc.docket_entry_uid, f"florida_{fd.docket_entry_id}"
                )
                self.assertEqual(
                    doc.entry_status, fd.docket_entry.get_status_display()
                )
                self.assertEqual(doc.docket_child.parent, docket_id)
        s = DocketDocument.search().query(
            Q("match", docket_child="recap_document")
        )
        self.assertEqual(s.count(), 2)

    def test_parent_then_child(self) -> None:
        """Are the Dockets with entries or without opinions indexed, the opinion-only one left out, and the documents indexed under their Docket?"""
        self._index(document_type="parent")
        self.assertEqual(
            self._indexed_docket_ids(),
            {self.docket_with_documents.pk, self.docket_without_entries.pk},
        )

        self._index(document_type="child")
        self.assertFloridaDocumentsIndexed()

    def test_child_only(self) -> None:
        """Can the documents be indexed before their Dockets, routed by their own Docket?"""
        self._index(document_type="child")
        self.assertFloridaDocumentsIndexed()

    def test_missing_schedules_only_the_missing_document(self) -> None:
        """Does --missing look documents up by their floridad_ id, so only the one missing from ES is scheduled again, with the Florida source?"""
        self._index()
        ESRECAPDocument.get(
            id=ES_CHILD_ID(self.fd_2.pk).FLORIDA,
            routing=self.docket_with_documents.pk,
        ).delete(refresh=True)

        with mock.patch.object(index_parent_or_child_docs_in_es, "si") as si:
            self._index(document_type="child", missing=True)

        scheduled = [pk for call in si.call_args_list for pk in call.args[0]]
        self.assertEqual(scheduled, [self.fd_2.pk])
        self.assertEqual(
            {call.kwargs["source_name"] for call in si.call_args_list},
            {"florida"},
        )

    def test_auto_resume_uses_the_florida_key(self) -> None:
        """Does a Florida run resume from the offset logged in its own key?"""
        key = compose_redis_key(
            SEARCH_TYPES.RECAP, source_name="florida", document_type="parent"
        )
        self.assertEqual(key, "es_r_florida_parent_indexing:log")
        self.addCleanup(get_redis_interface("CACHE").delete, key)
        log_last_document_indexed(self.docket_without_entries.pk, key)

        self._index(document_type="parent", auto_resume=True)

        # docket_with_documents was created before it, so it's below the
        # logged offset.
        self.assertEqual(
            self._indexed_docket_ids(), {self.docket_without_entries.pk}
        )


class FloridaIndexingParityTest(ESIndexTestCase, TransactionTestCase):
    """Does a backfill with cl_index_parent_and_child_docs index exactly what the ES signals index when fl_ingest_docket_task merges the same dockets?"""

    def _indexed_docs(self) -> dict[str, tuple[str | None, dict]]:
        """Return every document in the index as {_id: (_routing, _source)}, without the indexing timestamp, which differs between runs."""
        hits = DocketDocument.search().extra(size=100).execute()
        return {
            hit.meta.id: (
                getattr(hit.meta, "routing", None),
                {k: v for k, v in hit.to_dict().items() if k != "timestamp"},
            )
            for hit in hits
        }

    def test_command_indexes_what_signals_index(self) -> None:
        """For a merged docket with documents, one without entries and an opinion-only one, do a single run and a parent then child run index the same documents as the signals?"""
        court = CourtFactory(id="fladistctapp1", jurisdiction="SA")
        for docket_number, entries in [
            (
                "1D2025-0011",
                [
                    ScrapedFloridaDocketEntryFactory(
                        attachments=[
                            ScrapedFloridaDocumentFactory(),
                            ScrapedFloridaDocumentFactory(),
                        ]
                    )
                ],
            ),
            ("1D2025-0012", []),
        ]:
            case = FloridaCaseFactory(
                court_id=FloridaCourtID.FIRST_COA.value,
                docket_number=docket_number,
                originating_cases=[],
                transfers=[],
                entries=entries,
                parties=[FloridaCasePartyFactory(representatives=[])],
            )
            fl_ingest_docket_task((case, "", ""), download_attachments=False)
        OpinionClusterFactory(
            docket=DocketFactory(court=court, source=Docket.SCRAPER)
        )
        signal_docs = self._indexed_docs()
        # The merged dockets and the documents of the one with entries.
        self.assertEqual(len(signal_docs), 4)

        for document_types in [[None], ["parent", "child"]]:
            with self.subTest(document_types=document_types):
                self.delete_index("search.Docket")
                self.create_index("search.Docket")
                for document_type in document_types:
                    call_command(
                        "cl_index_parent_and_child_docs",
                        search_type=SEARCH_TYPES.RECAP,
                        source="florida",
                        document_type=document_type,
                        queue="celery",
                        pk_offset=0,
                        testing_mode=True,
                    )
                self.assertEqual(self._indexed_docs(), signal_docs)


class RECAPIndexingTest(
    CountESTasksTestCase, ESIndexTestCase, TransactionTestCase
):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")

    def setUp(self):
        self.court = CourtFactory(id="canb", jurisdiction="FB")
        self.factory = RequestFactory()
        self.site = admin.site
        super().setUp()

    def _compare_response_child_value(
        self,
        response,
        parent_index,
        child_index,
        expected_value,
        field_name,
    ):
        self.assertEqual(
            expected_value,
            response["hits"]["hits"][parent_index]["inner_hits"][
                "filter_query_inner_recap_document"
            ]["hits"]["hits"][child_index]["_source"][field_name],
            msg=f"Did not get the right {field_name} value.",
        )

    def _test_main_es_query(self, cd, parent_expected, field_name):
        search_query = DocketDocument.search()
        (s, child_docs_count_query, *_) = build_es_main_query(search_query, cd)
        hits, _, _, total_query_results, child_total = fetch_es_results(
            cd,
            s,
            child_docs_count_query,
            1,
        )
        self.assertEqual(
            total_query_results,
            parent_expected,
            msg=f"Did not get the right number of parent documents {field_name}\n"
            f"Expected: {parent_expected}\n"
            f"     Got: {total_query_results}\n\n",
        )
        return hits.to_dict()

    def test_minute_entry_indexing(self) -> None:
        """Confirm a minute entry can be properly indexed."""
        de_1 = DocketEntryFactory(
            docket=DocketFactory(court=self.court, source=Docket.RECAP),
            date_filed=datetime.date(2015, 8, 19),
            description="MOTION for Leave to File Amicus Curiae Lorem",
            entry_number=None,
        )
        rd_1 = RECAPDocumentFactory(
            docket_entry=de_1,
            description="Leave to File",
            document_number="",
            is_available=True,
            page_count=5,
        )

        self.assertTrue(DocketDocument.exists(id=ES_CHILD_ID(rd_1.pk).RECAP))
        de_1.docket.delete()

    def test_unnumbered_entry_indexing(self) -> None:
        """Confirm an unnumbered entry which uses the pacer_doc_id as number can be properly indexed."""
        de_1 = DocketEntryFactory(
            docket=DocketFactory(court=self.court, source=Docket.RECAP),
            date_filed=datetime.date(2015, 8, 19),
            description="MOTION for Leave to File Amicus Curiae Lorem",
            entry_number=3010113237867,
        )
        rd_1 = RECAPDocumentFactory(
            docket_entry=de_1,
            description="Leave to File",
            document_number="3010113237867",
            is_available=True,
            page_count=5,
        )

        self.assertTrue(DocketDocument.exists(id=ES_CHILD_ID(rd_1.pk).RECAP))
        de_1.docket.delete()

    def test_index_recap_parent_and_child_objects(self) -> None:
        """Confirm Dockets and RECAPDocuments are properly indexed in ES."""
        non_recap_docket = DocketFactory(
            court=self.court,
            case_name="SUBPOENAS SERVED ON",
            case_name_full="Jackson & Sons Holdings vs. Bank",
            date_filed=datetime.date(2015, 8, 16),
            date_argued=datetime.date(2013, 5, 20),
            docket_number="1:21-bk-1234",
            nature_of_suit="440",
            source=Docket.HARVARD,
        )

        docket_entry_1 = DocketEntryFactory(
            docket=DocketFactory(
                court=self.court,
                case_name="SUBPOENAS SERVED ON",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="1:21-bk-1234",
                nature_of_suit="440",
                source=Docket.RECAP,
            ),
            entry_number=1,
            date_filed=datetime.date(2015, 8, 19),
            description="MOTION for Leave to File Amicus Curiae Lorem",
        )

        rd = RECAPDocumentFactory(
            docket_entry=docket_entry_1,
            description="Leave to File",
            document_number="1",
            is_available=True,
            page_count=5,
            pacer_doc_id="018036652435",
        )

        rd_att = RECAPDocumentFactory(
            docket_entry=docket_entry_1,
            description="Document attachment",
            document_type=RECAPDocument.ATTACHMENT,
            document_number="1",
            attachment_number=2,
            is_available=False,
            page_count=7,
            pacer_doc_id="018036652436",
        )

        docket_entry_2 = DocketEntryFactory(
            docket=DocketFactory(
                docket_number="12-1235",
                court=self.court,
                case_name="SUBPOENAS SERVED OFF",
                case_name_full="The State of Franklin v. Solutions LLC",
                date_filed=datetime.date(2016, 8, 16),
                date_argued=datetime.date(2012, 6, 23),
                source=Docket.HARVARD_AND_RECAP,
            ),
            entry_number=3,
            date_filed=datetime.date(2014, 7, 19),
            description="MOTION for Leave to File Amicus Discharging Debtor",
        )
        rd_2 = RECAPDocumentFactory(
            docket_entry=docket_entry_2,
            description="Leave to File",
            document_number="3",
            page_count=10,
            plain_text="Mauris iaculis, leo sit amet hendrerit vehicula, Maecenas nunc justo. Integer varius sapien arcu, quis laoreet lacus consequat vel.",
            pacer_doc_id="016156723121",
        )

        # The non-recap docket shouldn't be indexed.
        self.assertFalse(DocketDocument.exists(id=non_recap_docket.pk))

        s = DocketDocument.search()
        s = s.query(Q("match", docket_child="docket"))
        self.assertEqual(s.count(), 2)

        # RECAPDocuments are indexed.
        rd_pks = [
            rd.pk,
            rd_att.pk,
            rd_2.pk,
        ]
        for rd_pk in rd_pks:
            self.assertTrue(DocketDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP))

    def test_update_and_remove_parent_child_objects_in_es(self) -> None:
        """Confirm child documents can be updated and removed properly."""
        non_recap_docket = DocketFactory(
            court=self.court,
            date_filed=datetime.date(2013, 8, 16),
            date_argued=datetime.date(2010, 5, 20),
            docket_number="1:21-bk-0000",
            nature_of_suit="440",
            source=Docket.HARVARD,
        )
        de_1 = DocketEntryFactory(
            docket=DocketFactory(
                court=self.court,
                case_name="Lorem Ipsum",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="1:21-bk-1234",
                assigned_to=None,
                referred_to=None,
                nature_of_suit="440",
                source=Docket.COLUMBIA_AND_SCRAPER_AND_HARVARD,
                pacer_case_id="973390",
            ),
            date_filed=datetime.date(2015, 8, 19),
            description="MOTION for Leave to File Amicus Curiae Lorem",
        )
        # The Docket is not indexed yet here because it doesn't belong to RECAP
        self.assertFalse(DocketDocument.exists(id=de_1.docket.pk))

        rd_1 = RECAPDocumentFactory(
            docket_entry=de_1,
            description="Leave to File",
            document_number="1",
            is_available=True,
            page_count=5,
        )
        firm = AttorneyOrganizationFactory(
            lookup_key="280kingofprussiaroadradnorkesslertopazmeltzercheck19087",
            name="Law Firm LLP",
        )
        attorney = AttorneyFactory(
            name="Emily Green",
            organizations=[firm],
            docket=de_1.docket,
        )
        party_type = PartyTypeFactory.create(
            party=PartyFactory(
                name="Mary Williams Corp.",
                docket=de_1.docket,
                attorneys=[attorney],
            ),
            docket=de_1.docket,
        )

        docket_pk = de_1.docket.pk
        rd_pk = rd_1.pk
        # After adding a RECAPDocument. The docket is automatically indexed.
        self.assertTrue(DocketDocument.exists(id=docket_pk))
        self.assertTrue(DocketDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP))

        # The non-recap Docket is not indexed.
        self.assertFalse(DocketDocument.exists(id=non_recap_docket.pk))

        # Confirm parties fields are indexed into DocketDocument.
        # Index docket parties using index_docket_parties_in_es task.
        index_docket_parties_in_es.delay(de_1.docket.pk)

        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertIn(party_type.party.pk, docket_doc.party_id)
        self.assertIn(party_type.party.name, docket_doc.party)
        self.assertIn(attorney.pk, docket_doc.attorney_id)
        self.assertIn(attorney.name, docket_doc.attorney)
        self.assertIn(firm.pk, docket_doc.firm_id)
        self.assertIn(firm.name, docket_doc.firm)
        self.assertEqual(None, docket_doc.assignedTo)
        self.assertEqual(None, docket_doc.referredTo)
        self.assertEqual(None, docket_doc.assigned_to_id)
        self.assertEqual(None, docket_doc.referred_to_id)
        self.assertEqual(de_1.docket.date_created, docket_doc.date_created)
        self.assertEqual(de_1.docket.pacer_case_id, docket_doc.pacer_case_id)

        # Confirm assigned_to and referred_to are properly updated in Docket.
        judge = PersonFactory.create(name_first="Thalassa", name_last="Miller")
        judge_2 = PersonFactory.create(
            name_first="Persephone", name_last="Sinclair"
        )

        # Update docket fields:
        de_1.docket.source = Docket.RECAP
        de_1.docket.case_name = "USA vs Bank"
        de_1.docket.assigned_to = judge
        de_1.docket.referred_to = judge_2

        de_1.docket.docket_number = "21-0000"
        de_1.docket.nature_of_suit = "Test nature of suit"
        de_1.docket.cause = "Test Cause"
        de_1.docket.jury_demand = "50,000"
        de_1.docket.jurisdiction_type = "U.S. Government Defendant"
        de_1.docket.date_argued = datetime.date(2021, 8, 19)
        de_1.docket.date_filed = datetime.date(2022, 8, 19)
        de_1.docket.date_terminated = datetime.date(2023, 8, 19)
        de_1.docket.pacer_case_id = "288700"

        de_1.docket.save()

        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertIn(de_1.docket.case_name, docket_doc.caseName)
        self.assertEqual(de_1.docket.docket_number, docket_doc.docketNumber)
        self.assertEqual(de_1.docket.nature_of_suit, docket_doc.suitNature)
        self.assertEqual(de_1.docket.cause, docket_doc.cause)
        self.assertEqual(de_1.docket.jury_demand, docket_doc.juryDemand)
        self.assertEqual(
            de_1.docket.jurisdiction_type, docket_doc.jurisdictionType
        )
        self.assertEqual(de_1.docket.date_argued, docket_doc.dateArgued.date())
        self.assertEqual(de_1.docket.date_filed, docket_doc.dateFiled.date())
        self.assertEqual(
            de_1.docket.date_terminated, docket_doc.dateTerminated.date()
        )
        self.assertEqual(de_1.docket.pacer_case_id, docket_doc.pacer_case_id)
        self.assertIn(judge.name_full, docket_doc.assignedTo)
        self.assertIn(judge_2.name_full, docket_doc.referredTo)
        self.assertEqual(judge.pk, docket_doc.assigned_to_id)
        self.assertEqual(judge_2.pk, docket_doc.referred_to_id)

        # Track source changes in a non-recap Docket.
        # First update to a different non-recap source.
        non_recap_docket.source = Docket.COLUMBIA
        non_recap_docket.save()
        # The non-recap Docket shouldn't be indexed yet.
        self.assertFalse(DocketDocument.exists(id=non_recap_docket.pk))

        # Update it to a RECAP Source.
        non_recap_docket.source = Docket.COLUMBIA_AND_RECAP
        non_recap_docket.save()
        # The non-recap Docket is now indexed.
        self.assertTrue(DocketDocument.exists(id=non_recap_docket.pk))

        # Confirm docket best case name and slug.
        de_1.docket.case_name = ""
        de_1.docket.case_name_full = ""
        de_1.docket.case_name_short = "USA vs Bank Short"
        de_1.docket.save()
        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertEqual(de_1.docket.case_name_short, docket_doc.caseName)

        de_1.docket.case_name = ""
        de_1.docket.case_name_full = "USA vs Bank Full"
        de_1.docket.save()
        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertEqual(de_1.docket.case_name_full, docket_doc.caseName)
        self.assertEqual(de_1.docket.case_name_full, docket_doc.case_name_full)
        self.assertEqual("usa-vs-bank-full", docket_doc.docket_slug)
        self.assertEqual(
            de_1.docket.get_absolute_url(), docket_doc.docket_absolute_url
        )

        # Update judges name.
        judge.name_first = "William"
        judge.name_last = "Anderson"
        judge.save()

        judge_2.name_first = "Emily"
        judge_2.name_last = "Clark"
        judge_2.save()

        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertIn(judge.name_full, docket_doc.assignedTo)
        self.assertIn(judge_2.name_full, docket_doc.referredTo)

        # Update docket entry field:
        de_1.description = "Notification to File Ipsum"
        de_1.entry_number = 99
        de_1.save()

        rd_doc = DocketDocument.get(id=ES_CHILD_ID(rd_pk).RECAP)
        self.assertEqual("Notification to File Ipsum", rd_doc.description)
        self.assertEqual(99, rd_doc.entry_number)
        self.assertEqual(rd_1.date_created, rd_doc.date_created)

        # Update RECAPDocument fields.
        f = SimpleUploadedFile("recap_filename", b"file content more content")
        rd_1.description = "RD short description"
        rd_1.document_type = RECAPDocument.ATTACHMENT
        rd_1.document_number = "5"
        rd_1.pacer_doc_id = "103005"
        rd_1.plain_text = "Plain text testing"
        rd_1.attachment_number = "1"
        rd_1.is_available = True
        rd_1.page_count = 5
        rd_1.filepath_local = f
        rd_1.save()
        rd_doc = DocketDocument.get(id=ES_CHILD_ID(rd_pk).RECAP)
        self.assertEqual(rd_1.description, rd_doc.short_description)
        self.assertEqual(
            rd_1.get_document_type_display(), rd_doc.document_type
        )
        self.assertEqual(rd_1.document_number, rd_doc.document_number)
        self.assertEqual(rd_1.pacer_doc_id, rd_doc.pacer_doc_id)
        self.assertEqual(rd_1.plain_text, rd_doc.plain_text)
        self.assertEqual(rd_1.attachment_number, str(rd_doc.attachment_number))
        self.assertEqual(rd_1.is_available, rd_doc.is_available)
        self.assertEqual(rd_1.page_count, rd_doc.page_count)
        self.assertEqual(rd_1.filepath_local, rd_doc.filepath_local)
        self.assertEqual(rd_1.get_absolute_url(), rd_doc.absolute_url)

        # Confirm Docket fields are updated in RDDocument:
        self.assertIn(de_1.docket.case_name, rd_doc.caseName)
        self.assertEqual(de_1.docket.docket_number, rd_doc.docketNumber)
        self.assertEqual(de_1.docket.nature_of_suit, rd_doc.suitNature)
        self.assertEqual(de_1.docket.cause, rd_doc.cause)
        self.assertEqual(de_1.docket.jury_demand, rd_doc.juryDemand)
        self.assertEqual(
            de_1.docket.jurisdiction_type, rd_doc.jurisdictionType
        )
        self.assertEqual(de_1.docket.date_argued, rd_doc.dateArgued.date())
        self.assertEqual(de_1.docket.date_filed, rd_doc.dateFiled.date())
        self.assertEqual(
            de_1.docket.date_terminated, rd_doc.dateTerminated.date()
        )
        self.assertIn(judge.name_full, rd_doc.assignedTo)
        self.assertIn(judge_2.name_full, rd_doc.referredTo)
        self.assertEqual(judge.pk, rd_doc.assigned_to_id)
        self.assertEqual(judge_2.pk, rd_doc.referred_to_id)

        # Update docket entry ID.
        de_2 = DocketEntryFactory(
            docket=de_1.docket,
            description="Notification docket entry 2",
        )
        rd_1.docket_entry = de_2
        rd_1.save()
        rd_doc = DocketDocument.get(id=ES_CHILD_ID(rd_pk).RECAP)
        self.assertEqual(de_2.description, rd_doc.description)

        # Add a Bankruptcy document.
        bank = BankruptcyInformationFactory(docket=de_1.docket)
        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertEqual(str(bank.chapter), docket_doc.chapter)
        self.assertEqual(str(bank.trustee_str), docket_doc.trustee_str)

        # Update Bankruptcy document.
        bank.chapter = "98"
        bank.trustee_str = "Victoria, Sherline"
        bank.save()

        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertEqual("98", docket_doc.chapter)
        self.assertEqual("Victoria, Sherline", docket_doc.trustee_str)

        # Remove Bankruptcy document and confirm it gets removed from Docket.
        bank.delete()
        docket_doc = DocketDocument.get(id=docket_pk)
        self.assertEqual(None, docket_doc.chapter)
        self.assertEqual(None, docket_doc.trustee_str)

        # Add another RD:
        rd_2 = RECAPDocumentFactory(
            docket_entry=de_1,
            description="Notification to File",
            document_number="2",
            is_available=True,
            page_count=2,
        )

        rd_2_pk = rd_2.pk
        self.assertTrue(DocketDocument.exists(id=ES_CHILD_ID(rd_2_pk).RECAP))
        rd_2.delete()
        self.assertFalse(DocketDocument.exists(id=ES_CHILD_ID(rd_2_pk).RECAP))

        self.assertTrue(DocketDocument.exists(id=docket_pk))
        self.assertTrue(DocketDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP))

        de_1.docket.delete()
        self.assertFalse(DocketDocument.exists(id=docket_pk))
        self.assertFalse(DocketDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP))

    def test_update_docket_fields_in_recap_documents(self) -> None:
        """Confirm all the docket fields in RECAPDocuments that belong to a case are updated in bulk when the docket changes."""
        judge = PersonFactory.create(name_first="Thalassa", name_last="Miller")
        judge_2 = PersonFactory.create(
            name_first="Persephone", name_last="Sinclair"
        )
        de = DocketEntryFactory(
            docket=DocketFactory(
                court=self.court,
                case_name="USA vs Bank Lorem",
                case_name_full="Jackson & Sons Holdings vs. Bank",
                date_filed=datetime.date(2015, 8, 16),
                date_argued=datetime.date(2013, 5, 20),
                docket_number="1:21-bk-1234",
                assigned_to=judge,
                nature_of_suit="440",
                source=Docket.RECAP,
            ),
            date_filed=datetime.date(2015, 8, 19),
            description="MOTION for Leave to File Amicus Curiae Lorem",
        )

        # Create two RECAPDocuments within the same case.
        rd_created_pks = []
        for i in range(2):
            rd = RECAPDocumentFactory(
                docket_entry=de,
                description=f"Leave to File {i}",
                document_number=f"{i}",
                is_available=True,
                page_count=5,
            )
            rd_created_pks.append(rd.pk)

        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "USA vs Bank Lorem",
        }

        # Query the parent docket and confirm is indexed with the right content
        response = self._test_main_es_query(params, 1, "q")
        for i in range(2):
            self._compare_response_child_value(
                response, 0, i, judge.name_full, "assignedTo"
            )
            self._compare_response_child_value(response, 0, i, None, "chapter")
            self._compare_response_child_value(
                response, 0, i, None, "trustee_str"
            )

        # Add BankruptcyInformation and confirm is indexed with the right content
        bank_data = BankruptcyInformationFactory(docket=de.docket)

        response = self._test_main_es_query(params, 1, "q")
        for i in range(2):
            self._compare_response_child_value(
                response, 0, i, bank_data.chapter, "chapter"
            )
            self._compare_response_child_value(
                response, 0, i, bank_data.trustee_str, "trustee_str"
            )

        rd_absolute_url = ESRECAPDocument.get(
            id=ES_CHILD_ID(rd_created_pks[0]).RECAP
        ).absolute_url

        # Update some docket fields.
        de.docket.case_name = "America vs Doe Enterprise"
        de.docket.docket_number = "21-45632"
        de.docket.case_name_full = "Teachers Union v. Board of Education"
        de.docket.nature_of_suit = "500"
        de.docket.cause = "Civil Rights Act"
        de.docket.jury_demand = "1300"
        de.docket.jurisdiction_type = "U.S. Government Lorem"
        de.docket.date_filed = datetime.date(2020, 4, 19)
        de.docket.date_argued = datetime.date(2020, 4, 18)
        de.docket.date_terminated = datetime.date(2022, 6, 10)
        de.docket.assigned_to = judge_2
        de.docket.referred_to = judge
        de.docket.pacer_case_id = "3456783"
        de.docket.save()

        # Query the parent docket by its updated name.
        params = {
            "type": SEARCH_TYPES.RECAP,
            "q": "America vs Doe Enterprise",
        }
        response = self._test_main_es_query(params, 1, "q")

        # Confirm all docket fields in the RDs were updated.
        for i in range(2):
            self._compare_response_child_value(
                response, 0, i, "America vs Doe Enterprise", "caseName"
            )
            self._compare_response_child_value(
                response, 0, i, "21-45632", "docketNumber"
            )

            self._compare_response_child_value(
                response,
                0,
                i,
                "Teachers Union v. Board of Education",
                "case_name_full",
            )

            self._compare_response_child_value(
                response, 0, i, "500", "suitNature"
            )

            self._compare_response_child_value(
                response, 0, i, "Civil Rights Act", "cause"
            )
            self._compare_response_child_value(
                response, 0, i, "1300", "juryDemand"
            )
            self._compare_response_child_value(
                response, 0, i, "U.S. Government Lorem", "jurisdictionType"
            )
            self._compare_response_child_value(
                response,
                0,
                i,
                de.docket.date_argued.strftime("%Y-%m-%d"),
                "dateArgued",
            )
            self._compare_response_child_value(
                response,
                0,
                i,
                de.docket.date_filed.strftime("%Y-%m-%d"),
                "dateFiled",
            )
            self._compare_response_child_value(
                response,
                0,
                i,
                de.docket.date_terminated.strftime("%Y-%m-%d"),
                "dateTerminated",
            )

            self._compare_response_child_value(
                response, 0, i, de.docket.referred_to.name_full, "referredTo"
            )
            self._compare_response_child_value(
                response, 0, i, de.docket.assigned_to.name_full, "assignedTo"
            )
            self._compare_response_child_value(
                response, 0, i, de.docket.referred_to.pk, "referred_to_id"
            )
            self._compare_response_child_value(
                response, 0, i, de.docket.assigned_to.pk, "assigned_to_id"
            )
            self._compare_response_child_value(
                response, 0, i, de.docket.pacer_case_id, "pacer_case_id"
            )

        # Confirm that the RD absolute_url didn’t change after the docket case
        # name was changed.
        rd_absolute_url_after = ESRECAPDocument.get(
            id=ES_CHILD_ID(rd_created_pks[0]).RECAP
        ).absolute_url
        self.assertEqual(rd_absolute_url, rd_absolute_url_after)

        # Update judge name.
        judge.name_first = "William"
        judge.name_last = "Anderson"
        judge.save()

        judge_2.name_first = "Emily"
        judge_2.name_last = "Clark"
        judge_2.save()

        response = self._test_main_es_query(params, 1, "q")
        # Confirm all docket fields in the RDs were updated.
        for i in range(2):
            self._compare_response_child_value(
                response, 0, i, judge.name_full, "referredTo"
            )
            self._compare_response_child_value(
                response, 0, i, judge_2.name_full, "assignedTo"
            )

        bank_data.chapter = "15"
        bank_data.trustee_str = "Jessica Taylor"
        bank_data.save()

        response = self._test_main_es_query(params, 1, "q")
        # Confirm all docket fields in the RDs were updated.
        for i in range(2):
            self._compare_response_child_value(response, 0, i, "15", "chapter")
            self._compare_response_child_value(
                response, 0, i, "Jessica Taylor", "trustee_str"
            )

        # Remove BankruptcyInformation and confirm it's removed from RDs.
        bank_data.delete()
        response = self._test_main_es_query(params, 1, "q")
        # Confirm all docket fields in the RDs were updated.
        for i in range(2):
            self._compare_response_child_value(response, 0, i, None, "chapter")
            self._compare_response_child_value(
                response, 0, i, None, "trustee_str"
            )

        # Also confirm the assigned_to_str and referred_to_str are being
        # tracked for changes in case assigned_to and referred_to are None.
        de.docket.assigned_to = None
        de.docket.referred_to = None
        de.docket.assigned_to_str = "Sarah Williams"
        de.docket.referred_to_str = "Laura Davis"
        de.docket.save()

        response = self._test_main_es_query(params, 1, "q")
        for i in range(2):
            self._compare_response_child_value(
                response, 0, i, "Laura Davis", "referredTo"
            )
            self._compare_response_child_value(
                response, 0, i, "Sarah Williams", "assignedTo"
            )
            self._compare_response_child_value(
                response, 0, i, None, "referred_to_id"
            )
            self._compare_response_child_value(
                response, 0, i, None, "assigned_to_id"
            )

        de.docket.delete()
        # After the docket is removed all the RECAPDocuments are also removed
        # from ES.
        for rd_pk in rd_created_pks:
            self.assertFalse(
                DocketDocument.exists(id=ES_CHILD_ID(rd_pk).RECAP)
            )

    def test_docket_indexing_and_tasks_count(self) -> None:
        """Confirm a Docket is properly indexed in ES with the right number of indexing tasks."""
        # Avoid calling es_save_document for a non-recap docket.
        with mock.patch(
            "cl.lib.es_signal_processor.es_save_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                es_save_document, True, *args, **kwargs
            ),
        ):
            non_recap_docket = DocketFactory(
                court=self.court,
                pacer_case_id="asdf0",
                docket_number="12-cv-02354",
                case_name="Vargas v. Wilkins",
                source=Docket.COLUMBIA,
            )

        # No es_save_document task should be called on a non-recap docket creation
        self.reset_and_assert_task_count(expected=0)
        self.assertFalse(DocketDocument.exists(id=non_recap_docket.pk))

        # Update a non-recap docket to a different non-recap source
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            non_recap_docket.source = Docket.HARVARD
            non_recap_docket.save()
        # No update_es_document task should be called on a non-recap source change
        self.reset_and_assert_task_count(expected=0)
        self.assertFalse(DocketDocument.exists(id=non_recap_docket.pk))

        # Update a non-recap docket to a recap source
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            non_recap_docket.source = Docket.RECAP_AND_IDB_AND_HARVARD
            non_recap_docket.save()
        # update_es_document task should be called 1 time
        self.reset_and_assert_task_count(expected=1)
        # The docket should now be indexed.
        self.assertTrue(DocketDocument.exists(id=non_recap_docket.pk))

        # Index docket on creation.
        with mock.patch(
            "cl.lib.es_signal_processor.es_save_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                es_save_document, True, *args, **kwargs
            ),
        ):
            docket = DocketFactory(
                court=self.court,
                pacer_case_id="asdf",
                docket_number="12-cv-02354",
                case_name="Vargas v. Wilkins",
                source=Docket.RECAP,
            )

        # Only one es_save_document task should be called on creation.
        self.reset_and_assert_task_count(expected=1)
        self.assertTrue(DocketDocument.exists(id=docket.pk))

        # Restart task counter.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            docket_2 = DocketFactory(
                court=self.court,
                pacer_case_id="aaaaa",
                docket_number="12-cv-02358",
                source=Docket.RECAP,
            )

        # No update_es_document task should be called on creation.
        self.reset_and_assert_task_count(expected=0)
        self.assertTrue(DocketDocument.exists(id=docket_2.pk))

        # Update a Docket without changes.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            docket.save()

        # update_es_document task shouldn't be called on save() without changes
        self.reset_and_assert_task_count(expected=0)

        with mock.patch(
            "cl.lib.es_signal_processor.es_save_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                es_save_document, True, *args, **kwargs
            ),
        ):
            docket.save()

        # es_save_document task shouldn't be called on save() without changes
        self.reset_and_assert_task_count(expected=0)

        # Update a Docket untracked field.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            docket.blocked = True
            docket.save()
        # update_es_document task shouldn't be called on save() for untracked
        # fields
        self.reset_and_assert_task_count(expected=0)

        # Update a Docket tracked field.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            docket.docket_number = "21-43434"
            docket.case_name = "Vargas v. Lorem"
            docket.save()

        # update_es_document task should be called 1 on tracked fields updates
        self.reset_and_assert_task_count(expected=1)
        d_doc = DocketDocument.get(id=docket.pk)
        self.assertEqual(d_doc.docketNumber, "21-43434")

        # Confirm a Docket is indexed if it doesn't exist in the
        # index on a tracked field update.
        self.delete_index("search.Docket")
        self.create_index("search.Docket")

        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            docket.docket_number = "21-43435"
            docket.save()

        # update_es_document task should be called 1 on tracked fields update
        self.reset_and_assert_task_count(expected=1)
        d_doc = DocketDocument.get(id=docket.pk)
        self.assertEqual(d_doc.docketNumber, "21-43435")
        self.assertEqual(d_doc.caseName, "Vargas v. Lorem")

        docket.delete()
        docket_2.delete()

    def test_recap_document_indexing_and_tasks_count(self) -> None:
        """Confirm a RECAPDocument is properly indexed in ES with the right number of indexing tasks."""
        docket = DocketFactory(
            court=self.court,
            pacer_case_id="asdf",
            docket_number="12-cv-02354",
            case_name="Vargas v. Wilkins",
            source=Docket.RECAP,
        )

        # RECAP Document creation:
        with mock.patch(
            "cl.lib.es_signal_processor.es_save_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                es_save_document, True, *args, **kwargs
            ),
        ):
            de_1 = DocketEntryFactory(
                docket=docket,
                date_filed=datetime.date(2015, 8, 19),
                description="MOTION for Leave to File Amicus Curiae Lorem",
                entry_number=None,
            )
            rd_1 = RECAPDocumentFactory(
                docket_entry=de_1,
                description="Leave to File",
                document_number="",
                is_available=True,
                page_count=5,
            )
        # Only 1 es_save_document task should be called on creation.
        self.reset_and_assert_task_count(expected=1)
        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)

        self.assertEqual(r_doc.docket_child["parent"], docket.pk)

        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            de_2 = DocketEntryFactory(
                docket=docket,
            )
            RECAPDocumentFactory(
                docket_entry=de_2,
            )

        # No update_es_document task should be called on creation.
        self.reset_and_assert_task_count(expected=0)

        # Update a RECAPDocument without changes.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            rd_1.save()
        # update_es_document task shouldn't be called on save() without changes
        self.reset_and_assert_task_count(expected=0)

        # Update a RECAPDocument untracked field.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            rd_1.is_sealed = True
            rd_1.save()
        # update_es_document task shouldn't be called on save() for untracked
        # fields
        self.reset_and_assert_task_count(expected=0)

        # Update a RECAPDocument tracked field.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            rd_1.description = "Lorem Ipsum"
            rd_1.page_count = 5
            rd_1.save()

        # update_es_document task should be called 1 on tracked fields updates
        self.reset_and_assert_task_count(expected=1)
        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertEqual(r_doc.short_description, "Lorem Ipsum")
        self.assertEqual(r_doc.page_count, 5)

        with mock.patch(
            "cl.lib.es_signal_processor.es_save_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                es_save_document, True, *args, **kwargs
            ),
        ):
            rd_1.page_count = 6
            rd_1.save()

        # es_save_document task shouldn't be called on document updates.
        self.reset_and_assert_task_count(expected=0)

        # Create a new Docket and DocketEntry.
        docket_2 = DocketFactory(
            court=self.court, docket_number="21-0000", source=Docket.RECAP
        )
        de_2 = DocketEntryFactory(
            docket=docket_2,
            date_filed=datetime.date(2016, 8, 19),
            description="Notification for Lorem Ipsum",
            entry_number=2,
        )
        # Update the RECAPDocument docket_entry.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            rd_1.docket_entry = de_2
            rd_1.save()

        # update_es_document task should be called 1 on tracked fields updates
        self.reset_and_assert_task_count(expected=1)
        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertEqual(r_doc.description, de_2.description)
        self.assertEqual(r_doc.entry_number, de_2.entry_number)
        self.assertEqual(r_doc.docketNumber, docket_2.docket_number)

        # Confirm a RECAPDocument is indexed if it doesn't exist in the
        # index on a tracked field update.
        # Clean the RECAP index.
        self.delete_index("search.Docket")
        self.create_index("search.Docket")

        # Index Docket
        docket_2.docket_number = "21-43436"
        docket_2.save()

        self.assertFalse(DocketDocument.exists(id=ES_CHILD_ID(rd_1.pk).RECAP))
        # RECAP Document creation on update.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            rd_1.pacer_doc_id = "99999999"
            rd_1.save()

        # update_es_document task should be called 1 on tracked fields update
        self.reset_and_assert_task_count(expected=1)
        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertEqual(r_doc.pacer_doc_id, "99999999")
        self.assertEqual(r_doc.docket_child["parent"], docket_2.pk)

        # Add cites to RECAPDocument.
        opinion = OpinionWithParentsFactory()
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            OpinionsCitedByRECAPDocument.objects.bulk_create(
                [
                    OpinionsCitedByRECAPDocument(
                        citing_document=rd_1,
                        cited_opinion=opinion,
                        depth=1,
                    )
                ]
            )
            # No update_es_document task should be called on bulk creation or update
            self.reset_and_assert_task_count(expected=0)

        # Update changes in ES using index_related_cites_fields
        index_related_cites_fields.delay(
            OpinionsCitedByRECAPDocument.__name__, rd_1.pk
        )

        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertIn(opinion.pk, r_doc.cites)

        # Confirm OpinionsCitedByRECAPDocument delete doesn't trigger a update.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            OpinionsCitedByRECAPDocument.objects.filter(
                citing_document=rd_1.pk
            ).delete()

        self.reset_and_assert_task_count(expected=0)
        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertIn(opinion.pk, r_doc.cites)

        opinion = OpinionWithParentsFactory()
        opinion_2 = OpinionWithParentsFactory()
        # Update cites to RECAPDocument.
        with mock.patch(
            "cl.lib.es_signal_processor.update_es_document.si",
            side_effect=lambda *args, **kwargs: self.count_task_calls(
                update_es_document, True, *args, **kwargs
            ),
        ):
            o_cited = OpinionsCitedByRECAPDocument(
                citing_document=rd_1,
                cited_opinion=opinion,
                depth=1,
            )
            o_cited_2 = OpinionsCitedByRECAPDocument(
                citing_document=rd_1,
                cited_opinion=opinion_2,
                depth=1,
            )
            OpinionsCitedByRECAPDocument.objects.bulk_create(
                [o_cited, o_cited_2]
            )

        self.reset_and_assert_task_count(expected=0)
        # Update changes in ES using index_related_cites_fields
        index_related_cites_fields.delay(
            OpinionsCitedByRECAPDocument.__name__, rd_1.pk
        )
        r_doc = DocketDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertIn(opinion.pk, r_doc.cites)
        self.assertIn(opinion_2.pk, r_doc.cites)

        docket_2.delete()

    def test_search_pagination_results_limit(self) -> None:
        """Confirm that the last page in the pagination is properly computed based on the number of results returned by Elasticsearch."""
        # Test pagination requests.
        search_params = {
            "type": SEARCH_TYPES.RECAP,
        }

        results_per_page = settings.RECAP_SEARCH_PAGE_SIZE
        # 100 results, 10 pages.
        total_results = 100
        with mock.patch(
            "cl.lib.search_utils.fetch_es_results",
            side_effect=lambda *x: (
                [],
                1,
                False,
                total_results,
                1000,
            ),
        ):
            r = self.client.get(
                reverse("show_results"),
                search_params,
            )
        expected_page = math.ceil(total_results / results_per_page)
        self.assertIn("100 Results", r.content.decode())
        self.assertIn(f"1 of {expected_page:,}", r.content.decode())

        # 101 results, 11 pages.
        total_results = 101
        with mock.patch(
            "cl.lib.search_utils.fetch_es_results",
            side_effect=lambda *x: (
                [],
                1,
                False,
                total_results,
                1000,
            ),
        ):
            r = self.client.get(
                reverse("show_results"),
                search_params,
            )
        expected_page = math.ceil(total_results / results_per_page)
        self.assertIn("101 Results", r.content.decode())
        self.assertIn(f"1 of {expected_page:,}", r.content.decode())

        # 20,000 results, 2,000 pages.
        total_results = 20_000
        with mock.patch(
            "cl.lib.search_utils.fetch_es_results",
            side_effect=lambda *x: (
                [],
                1,
                False,
                total_results,
                1000,
            ),
        ):
            r = self.client.get(
                reverse("show_results"),
                search_params,
            )
        expected_page = math.ceil(total_results / results_per_page)
        self.assertIn("20,000 Results", r.content.decode())
        self.assertIn(f"1 of {expected_page:,}", r.content.decode())

    def test_remove_control_chars_on_plain_text_indexing(self) -> None:
        """Confirm control chars are removed at indexing time."""
        de_1 = DocketEntryFactory(
            docket=DocketFactory(court=self.court, source=Docket.RECAP),
            date_filed=datetime.date(2024, 8, 19),
            entry_number=1,
        )
        rd_1 = RECAPDocumentFactory(
            docket_entry=de_1,
            description="Leave to File",
            document_number="1",
            plain_text="Lorem ipsum control chars \x07\x08\x0b.",
        )

        r_doc = ESRECAPDocument.get(id=ES_CHILD_ID(rd_1.pk).RECAP)
        self.assertEqual(r_doc.plain_text, "Lorem ipsum control chars .")
        de_1.docket.delete()

    def test_prepare_parties(self) -> None:
        """Confirm prepare_parties return the expected values."""
        d = docket = DocketFactory(court=self.court, source=Docket.RECAP)
        firm = AttorneyOrganizationFactory(
            lookup_key="00kingofprussiaroadradnorkesslertopazmeltzercheck1908",
            name="Law Firm LLP",
        )
        attorney = AttorneyFactory(
            name="Emily Green",
            organizations=[firm],
            docket=d,
        )
        firm_2 = AttorneyOrganizationFactory(
            lookup_key="280kingofprussiaroadradnorkesslertopazmeltzercheck000",
            name="Law Firm LLP 2",
        )
        firm_2_1 = AttorneyOrganizationFactory(
            lookup_key="280kingofprussiaroadradnorkesslertopazmeltzercheck111",
            name="Law Firm LLP 2_1",
        )
        attorney_2 = AttorneyFactory(
            name="Atty Lorem",
            organizations=[firm_2, firm_2_1],
            docket=d,
        )
        party_type = PartyTypeFactory.create(
            party=PartyFactory(
                name="Mary Williams Corp.",
                docket=d,
                attorneys=[attorney, attorney_2],
            ),
            docket=d,
        )

        firm_1_2 = AttorneyOrganizationFactory(
            lookup_key="280kingofprussiaroadradnorkesslertopazmeltzercheck1908",
            name="Law Firm LLP",
        )
        attorney_1_2 = AttorneyFactory(
            name="Emily Green",
            organizations=[firm_1_2],
            docket=d,
        )
        party_type_1_2 = PartyTypeFactory.create(
            party=PartyFactory(
                name="Mary Williams Corp.",
                docket=d,
                attorneys=[attorney_1_2],
            ),
            docket=d,
        )

        parties_prepared = DocketDocument().prepare_parties(docket)
        self.assertEqual(
            parties_prepared["party_id"],
            {party_type.party.pk, party_type_1_2.party.pk},
        )
        self.assertEqual(
            parties_prepared["party"],
            {party_type.party.name, party_type_1_2.party.name},
        )
        self.assertEqual(
            parties_prepared["attorney_id"],
            {attorney.pk, attorney_2.pk, attorney_1_2.pk},
        )
        self.assertEqual(
            parties_prepared["attorney"],
            {attorney.name, attorney_2.name, attorney_1_2.name},
        )
        self.assertEqual(
            parties_prepared["firm_id"],
            {firm.pk, firm_2.pk, firm_2_1.pk, firm_1_2.pk},
        )
        self.assertEqual(
            parties_prepared["firm"],
            {firm.name, firm_2.name, firm_2_1.name, firm_1_2.name},
        )

    @mock.patch(
        "cl.search.documents.get_parties_from_case_name_bankr",
        wraps=get_parties_from_case_name_bankr,
    )
    @mock.patch(
        "cl.search.tasks.get_parties_from_case_name_bankr",
        wraps=get_parties_from_case_name_bankr,
    )
    def test_index_party_from_bankr_case_name(
        self, mock_party_parser_task, mock_party_parser_document
    ):
        """Confirm that the party field is populated by splitting the case_name of a bankruptcy case when a valid separator is present."""
        docket_with_no_parties = DocketFactory(
            court=self.court,
            case_name="Lorem v. Dolor",
            docket_number="1:21-bk-4444",
            source=Docket.RECAP,
        )
        docket_doc_no_parties = DocketDocument.get(docket_with_no_parties.pk)
        # Assert party on initial indexing.
        self.assertEqual(docket_doc_no_parties.party, ["Lorem", "Dolor"])
        mock_party_parser_document.assert_called_once()

        # Modify the docket case_name. Assert that parties are updated if the
        # docket does not contain normalized parties.
        docket_with_no_parties.case_name = "America v. Smith"
        docket_with_no_parties.save()
        docket_doc_no_parties = DocketDocument.get(docket_with_no_parties.pk)
        self.assertEqual(docket_doc_no_parties.party, ["America", "Smith"])
        mock_party_parser_task.assert_called_once()

        docket_with_no_parties.delete()

    @mock.patch(
        "cl.search.documents.get_parties_from_case_name",
        wraps=get_parties_from_case_name,
    )
    @mock.patch(
        "cl.search.tasks.get_parties_from_case_name",
        wraps=get_parties_from_case_name,
    )
    def test_index_party_from_case_name_when_parties_are_not_available(
        self, mock_party_parser_task, mock_party_parser_document
    ) -> None:
        """Confirm that the party field is populated by splitting the case_name when a valid separator is present."""
        district_court = CourtFactory(id="akd", jurisdiction="FD")
        docket_with_parties = DocketFactory(
            court=district_court,
            case_name="Lorem v. Dolor",
            docket_number="1:21-bk-4444",
            source=Docket.RECAP,
        )
        firm = AttorneyOrganizationFactory(
            lookup_key="280kingofprussiaroadradnorkesslertopazmeltzercheck1536",
            name="Law Firm LLP",
        )
        attorney = AttorneyFactory(
            name="Emily Green",
            organizations=[firm],
            docket=docket_with_parties,
        )
        PartyTypeFactory.create(
            party=PartyFactory(
                name="Mary Williams Corp.",
                docket=docket_with_parties,
                attorneys=[attorney],
            ),
            docket=docket_with_parties,
        )
        index_docket_parties_in_es.delay(docket_with_parties.pk)
        mock_party_parser_document.reset_mock()
        docket_with_no_parties = DocketFactory(
            court=district_court,
            case_name="Bank v. Smith",
            docket_number="1:21-bk-4445",
            source=Docket.RECAP,
        )

        docket_doc_parties = DocketDocument.get(docket_with_parties.pk)
        docket_doc_no_parties = DocketDocument.get(docket_with_no_parties.pk)

        # Assert party on initial indexing.
        self.assertEqual(docket_doc_parties.party, ["Mary Williams Corp."])
        self.assertEqual(docket_doc_no_parties.party, ["Bank", "Smith"])
        mock_party_parser_document.assert_called_once()

        # Modify the docket case_name. Assert that parties are not overwritten
        # in a docket with normalized parties and also check the helper to
        # parse parties is not called.
        docket_with_parties.case_name = "Lorem v. Ipsum"
        docket_with_parties.save()
        docket_doc_parties = DocketDocument.get(docket_with_parties.pk)
        self.assertEqual(docket_doc_parties.party, ["Mary Williams Corp."])
        mock_party_parser_task.assert_not_called()

        # Modify the docket case_name. Assert that parties are updated if the
        # docket does not contain normalized parties.
        docket_with_no_parties.case_name = "America v. Smith"
        docket_with_no_parties.save()
        docket_doc_no_parties = DocketDocument.get(docket_with_no_parties.pk)
        self.assertEqual(docket_doc_no_parties.party, ["America", "Smith"])
        mock_party_parser_task.assert_called_once()

        # Test that parties are not extracted from the case_name if the case
        # originates from a district court and lacks a valid separator.
        docket_with_no_parties_no_separator = DocketFactory(
            court=district_court,
            case_name="In re: Bank Smith",
            docket_number="1:21-bk-4446",
            source=Docket.RECAP,
        )
        docket_with_no_parties_no_separator = DocketDocument.get(
            docket_with_no_parties_no_separator.pk
        )
        self.assertEqual(docket_with_no_parties_no_separator.party, [])

        # Confirm that normalized parties can overwrite the case_name parties.
        attorney_2 = AttorneyFactory(
            name="John Green",
            organizations=[firm],
            docket=docket_with_no_parties,
        )
        PartyTypeFactory.create(
            party=PartyFactory(
                name="Bank Corp.",
                docket=docket_with_no_parties,
                attorneys=[attorney_2],
            ),
            docket=docket_with_no_parties,
        )
        index_docket_parties_in_es.delay(docket_with_no_parties.pk)
        docket_doc_no_parties = DocketDocument.get(docket_with_no_parties.pk)
        self.assertEqual(docket_doc_no_parties.party, ["Bank Corp."])

        docket_with_parties.delete()
        docket_doc_no_parties.delete()
        docket_with_no_parties_no_separator.delete()


class RECAPHistoryTablesIndexingTest(
    RECAPSearchTestCase, ESIndexTestCase, TestCase
):
    """RECAP Document indexing from history tables events."""

    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("people_db.Person")
        cls.rebuild_index("search.Docket")
        super().setUpTestData()
        # Non-RECAP Docket.
        cls.non_recap_docket = DocketFactory(
            court=cls.court,
            date_filed=datetime.date(2010, 8, 16),
            docket_number="45-bk-2632",
            nature_of_suit="440",
            source=Docket.HARVARD,
        )

    def setUp(self):
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )
        self.r = get_redis_interface("CACHE")
        keys = self.r.keys(compose_redis_key(SEARCH_TYPES.RECAP))
        if keys:
            self.r.delete(*keys)

    def test_docket_history_table_indexing(self) -> None:
        """Confirm that dockets and their child documents are properly updated based on events from their history tables."""
        # Trigger docket events based on changes.
        docket_instance = self.de.docket
        docket_instance.case_name = "SUBPOENAS SERVED LOREM"
        docket_instance.docket_number = "1:21-bk-0000"
        docket_instance.save()

        docket_instance_2 = self.de_1.docket
        docket_instance_2.cause = "Test cause"
        docket_instance_2.save()

        # Data remains the same after update.
        docket_doc = DocketDocument.get(id=docket_instance.pk)
        self.assertEqual(docket_doc.caseName, "SUBPOENAS SERVED ON")
        self.assertEqual(docket_doc.docketNumber, "1:21-bk-1234")
        rd_1_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd.pk).RECAP)
        self.assertEqual(rd_1_doc.caseName, "SUBPOENAS SERVED ON")
        self.assertEqual(rd_1_doc.docketNumber, "1:21-bk-1234")
        rd_2_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_att.pk).RECAP)
        self.assertEqual(rd_2_doc.caseName, "SUBPOENAS SERVED ON")
        self.assertEqual(rd_2_doc.docketNumber, "1:21-bk-1234")

        docket_doc_2 = DocketDocument.get(id=docket_instance_2.pk)
        self.assertEqual(docket_doc_2.cause, "")
        rd_3_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_2.pk).RECAP)
        self.assertEqual(rd_3_doc.cause, "")

        with self.captureOnCommitCallbacks(execute=True):
            # Trigger a change in a non-recap Docket.
            self.non_recap_docket.docket_number = "12-45324"
            self.non_recap_docket.save()

        # The docket shouldn't be indexed.
        self.assertFalse(DocketDocument.exists(id=self.non_recap_docket.pk))

        # Call the indexing command for "docket" to update documents based on
        # events within the specified date range.
        start_date = datetime.datetime.now() - datetime.timedelta(days=2)
        end_date = datetime.datetime.now() + datetime.timedelta(days=2)
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            testing_mode=True,
            update_from_event_tables=EventTable.DOCKET.value,
            start_date=start_date.date().isoformat(),
            end_date=end_date.date().isoformat(),
        )

        # The non-recap docket shouldn't be indexed.
        self.assertFalse(DocketDocument.exists(id=self.non_recap_docket.pk))

        # New data should now be updated in the docket and its child documents
        docket_doc = DocketDocument.get(id=docket_instance.pk)
        self.assertEqual(docket_doc.caseName, "SUBPOENAS SERVED LOREM")
        self.assertEqual(docket_doc.docketNumber, "1:21-bk-0000")

        rd_1_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd.pk).RECAP)
        self.assertEqual(rd_1_doc.caseName, "SUBPOENAS SERVED LOREM")
        self.assertEqual(rd_1_doc.docketNumber, "1:21-bk-0000")
        rd_2_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_att.pk).RECAP)
        self.assertEqual(rd_2_doc.caseName, "SUBPOENAS SERVED LOREM")
        self.assertEqual(rd_2_doc.docketNumber, "1:21-bk-0000")

        docket_doc_2 = DocketDocument.get(id=docket_instance_2.pk)
        self.assertEqual(docket_doc_2.cause, "Test cause")

        rd_3_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_2.pk).RECAP)
        self.assertEqual(rd_3_doc.cause, "Test cause")

        # Deletion of docket.
        docket_instance_id = docket_instance.pk
        with mock.patch(
            "cl.lib.es_signal_processor.remove_document_from_es_index"
        ):
            docket_instance.delete()
            docket_instance_2.delete()

        # Documents should still exist in the index at this stage.
        docket_doc_exists = DocketDocument.exists(id=docket_instance_id)
        self.assertTrue(docket_doc_exists)
        rd_1_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd.pk).RECAP
        )
        rd_2_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd_att.pk).RECAP
        )
        self.assertTrue(rd_1_doc_exists)
        self.assertTrue(rd_2_doc_exists)

        # Call the indexing command for "docket" to update documents based on
        # events within the specified date range.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            testing_mode=True,
            update_from_event_tables=EventTable.DOCKET.value,
            start_date=start_date.date().isoformat(),
            end_date=end_date.date().isoformat(),
        )
        # The docket should be removed from the index.
        docket_doc_exists = DocketDocument.exists(id=docket_instance_id)
        self.assertFalse(docket_doc_exists)

        # RECAPDocuments should be also removed from the index.
        rd_1_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd.pk).RECAP
        )
        rd_2_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd_att.pk).RECAP
        )
        self.assertFalse(rd_1_doc_exists)
        self.assertFalse(rd_2_doc_exists)

        # Clean up last_pk indexed.
        keys = self.r.keys(
            compose_redis_key(SEARCH_TYPES.RECAP, EventTable.DOCKET)
        )
        if keys:
            self.r.delete(*keys)

    def test_docket_entry_history_table_indexing(self) -> None:
        """Confirm that docket entries changes are properly updated into ESRECAPDocuments based on events from their history tables."""
        # Trigger docket entry events based on changes.
        de_instance = self.de
        de_instance.description = "Hearing for Leave to File Amicus"
        de_instance.entry_number = 10
        de_instance.save()

        # Data remains the same after update.
        rd_1_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd.pk).RECAP)
        rd_2_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_att.pk).RECAP)
        self.assertEqual(
            rd_1_doc.description,
            "MOTION for Leave to File Amicus Curiae Lorem Served",
        )
        self.assertEqual(rd_1_doc.entry_number, 1)
        self.assertEqual(
            rd_2_doc.description,
            "MOTION for Leave to File Amicus Curiae Lorem Served",
        )
        self.assertEqual(rd_2_doc.entry_number, 1)

        # Call the indexing command for "de" to update documents based on
        # events within the specified date range.
        start_date = datetime.datetime.now() - datetime.timedelta(days=2)
        end_date = datetime.datetime.now() + datetime.timedelta(days=2)
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            testing_mode=True,
            update_from_event_tables=EventTable.DOCKET_ENTRY.value,
            start_date=start_date.date().isoformat(),
            end_date=end_date.date().isoformat(),
        )
        # New data should now be updated in the RECAP Documents.
        rd_1_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd.pk).RECAP)
        rd_2_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_att.pk).RECAP)
        self.assertEqual(
            rd_1_doc.description, "Hearing for Leave to File Amicus"
        )
        self.assertEqual(rd_1_doc.entry_number, 10)
        self.assertEqual(
            rd_2_doc.description, "Hearing for Leave to File Amicus"
        )
        self.assertEqual(rd_2_doc.entry_number, 10)

        # Deletion of docket entry.
        with mock.patch(
            "cl.lib.es_signal_processor.remove_document_from_es_index"
        ):
            de_instance.delete()

        # Documents should still exist in the index at this stage.
        rd_1_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd.pk).RECAP
        )
        rd_2_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd_att.pk).RECAP
        )
        self.assertTrue(rd_1_doc_exists)
        self.assertTrue(rd_2_doc_exists)
        # Call the indexing command for "de" to update documents based on
        # events within the specified date range.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            testing_mode=True,
            update_from_event_tables=EventTable.DOCKET_ENTRY.value,
            start_date=start_date.date().isoformat(),
            end_date=end_date.date().isoformat(),
        )
        # RECAPDocuments should be from the index.
        rd_1_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd.pk).RECAP
        )
        rd_2_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(self.rd_att.pk).RECAP
        )
        self.assertFalse(rd_1_doc_exists)
        self.assertFalse(rd_2_doc_exists)

        # Clean up last_pk indexed.
        keys = self.r.keys(
            compose_redis_key(SEARCH_TYPES.RECAP, EventTable.DOCKET_ENTRY)
        )
        if keys:
            self.r.delete(*keys)

    def test_recap_history_table_indexing(self) -> None:
        """Confirm that RECAPDocument changes are properly updated into ESRECAPDocuments based on events from their history tables."""
        # Trigger RECAPDocument events based on changes.
        rd_instance = self.rd
        rd_instance.description = "Leave to File Amicus"
        rd_instance.document_number = "5"
        rd_instance.save()

        rd_instance_2 = self.rd_att
        rd_instance_2.description = "Leave Attachment"
        rd_instance_2.plain_text = "Lorem ipsum attachment text"
        rd_instance_2.save()

        # Data remains the same after update.
        rd_1_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd.pk).RECAP)
        self.assertEqual(
            rd_1_doc.short_description,
            "Leave to File",
        )
        self.assertEqual(rd_1_doc.document_number, 1)

        rd_2_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_att.pk).RECAP)
        self.assertEqual(
            rd_2_doc.short_description,
            "Document attachment",
        )
        self.assertEqual(rd_2_doc.plain_text, "")

        # Call the indexing command for "rd" to update documents based on
        # events within the specified date range.
        start_date = datetime.datetime.now() - datetime.timedelta(days=2)
        end_date = datetime.datetime.now() + datetime.timedelta(days=2)
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            testing_mode=True,
            update_from_event_tables=EventTable.RECAP_DOCUMENT.value,
            start_date=start_date.date().isoformat(),
            end_date=end_date.date().isoformat(),
        )
        # New data should now be updated in the RECAP Documents.
        rd_1_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd.pk).RECAP)
        self.assertEqual(rd_1_doc.short_description, "Leave to File Amicus")
        self.assertEqual(rd_1_doc.document_number, 5)
        rd_2_doc = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_att.pk).RECAP)
        self.assertEqual(rd_2_doc.short_description, "Leave Attachment")
        self.assertEqual(rd_2_doc.plain_text, "Lorem ipsum attachment text")

        rd_instance_id = rd_instance.pk
        rd_instance_2_id = rd_instance_2.pk
        # Deletion of RECAPDocument.
        with mock.patch(
            "cl.lib.es_signal_processor.remove_document_from_es_index"
        ):
            rd_instance.delete()
            rd_instance_2.delete()

        # Documents should still exist in the index at this stage.
        rd_1_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(rd_instance_id).RECAP
        )
        rd_2_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(rd_instance_2_id).RECAP
        )
        self.assertTrue(rd_1_doc_exists)
        self.assertTrue(rd_2_doc_exists)

        # Call the indexing command for "rd" to update documents based on
        # events within the specified date range.
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            testing_mode=True,
            update_from_event_tables=EventTable.RECAP_DOCUMENT.value,
            start_date=start_date.date().isoformat(),
            end_date=end_date.date().isoformat(),
        )

        # RECAPDocuments should be from the index.
        rd_1_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(rd_instance_id).RECAP
        )
        rd_2_doc_exists = ESRECAPDocument.exists(
            id=ES_CHILD_ID(rd_instance_2_id).RECAP
        )
        self.assertFalse(rd_1_doc_exists)
        self.assertFalse(rd_2_doc_exists)

        # Clean up last_pk indexed.
        keys = self.r.keys(
            compose_redis_key(SEARCH_TYPES.RECAP, EventTable.RECAP_DOCUMENT)
        )
        if keys:
            self.r.delete(*keys)


class RECAPFixBrokenRDLinksTest(ESIndexTestCase, TestCase):
    """Test fix RECAPDocument broken links by leveraging history table events."""

    @classmethod
    def setUpTestData(cls):
        cls.court = CourtFactory(id="canb", jurisdiction="FB")

        cls.old_date = now().replace(year=2024, month=3, day=15, hour=0)
        with time_machine.travel(cls.old_date, tick=False):
            cls.old_docket = DocketFactory(
                court=cls.court,
                date_filed=datetime.date(2010, 8, 16),
                docket_number="45-bk-2632",
                source=Docket.RECAP,
            )
            # Update the case_name in order to trigger a pgh event.
            cls.old_docket.case_name = "America vs Lorem"
            cls.old_docket.save()

            # time_machine is unable to mock pgh_created_at due to is assigned
            # within the DB operation. Update pgh_created_at manually to simulate
            # and old pgh_created_at for this factory.
            old_docket_event = DocketEvent.objects.filter(
                id=cls.old_docket.pk
            ).last()
            old_docket_event.pgh_created_at = cls.old_docket.date_modified
            old_docket_event.save()
            cls.rd_old = RECAPDocumentFactory(
                docket_entry=DocketEntryFactory(
                    docket=cls.old_docket,
                ),
                document_number="1",
            )

        cls.docket_1 = DocketFactory(
            court=cls.court,
            case_name="Lorem Ipsum",
            case_name_short="",
            case_name_full="",
            date_filed=datetime.date(2024, 8, 16),
            docket_number="45-bk-2633",
            source=Docket.RECAP,
        )
        cls.rd_1 = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_1,
            ),
            document_number="1",
        )

        cls.docket_2 = DocketFactory(
            court=cls.court,
            case_name="Ipsum Dolor",
            case_name_short="",
            case_name_full="",
            date_filed=datetime.date(2024, 9, 16),
            docket_number="45-bk-2634",
            source=Docket.RECAP,
        )
        cls.rd_2 = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_2,
            ),
            document_number="2",
        )

        cls.docket_3 = DocketFactory(
            court=cls.court,
            case_name="Ipsum Dolor Test",
            case_name_short="",
            case_name_full="",
            date_filed=datetime.date(2025, 9, 16),
            docket_number="45-bk-2630",
            source=Docket.RECAP,
        )
        cls.rd_3 = RECAPDocumentFactory(
            docket_entry=DocketEntryFactory(
                docket=cls.docket_3,
            ),
            document_number="3",
        )

        cls.docket_4 = DocketFactory(
            court=cls.court,
            case_name="Ipsum to Ignore",
            case_name_short="",
            case_name_full="",
            date_filed=datetime.date(2025, 9, 16),
            docket_number="45-bk-2639",
            source=Docket.RECAP,
        )

        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.RECAP,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )

    def test_get_docket_events_and_docket_to_fix(self) -> None:
        """Confirm that get_docket_events_and_slug_count can effectively retrieve the slug count for dockets that match the cut_off_date and ensure that their related slugs are properly annotated.

        Also, confirm that get_dockets_to_fix correctly filters out dockets
        that need to be fixed based on the slug count and the slugs in the
        Docket and DocketEvent tables.
        """
        # Change slug with two different values.
        self.docket_2.case_name = "Dolor Ipsum"
        self.docket_2.save()
        self.docket_2.case_name = "Dolor Ipsum 2"
        self.docket_2.save()

        # Change slug only one time.
        d3_last_slug_in_event_table = self.docket_3.slug
        self.docket_3.case_name = "Test Ipsum dolor"
        self.docket_3.save()

        # Slug didn't change.
        self.docket_1.docket_number = "46-bk-2633"
        self.docket_1.save()

        # The slug changed, but it should be ignored since the docket
        # doesn't have any entries.
        self.docket_4.case_name = "Changed Ipsum dolor"
        self.docket_4.save()

        cut_off_date = self.old_date + datetime.timedelta(days=10)
        # self.old_docket event's should be ignored for this cut_off_date
        dockets_and_slug_count = get_docket_events_and_slug_count(
            cut_off_date, pk_offset=0, docket_ids=None
        )

        self.assertEqual(
            dockets_and_slug_count.count(),
            3,
            msg="Wrong number of dockets returned.",
        )
        expected_results = {
            self.docket_1.pk: {
                "slug_count": 1,  # slug didn't change
                "event_table_slug": self.docket_1.slug,
                "docket_table_slug": self.docket_1.slug,
            },
            self.docket_2.pk: {
                "slug_count": 2,  # slug changed twice, we don't need to compare slugs.
                "event_table_slug": None,
                "docket_table_slug": None,
            },
            self.docket_3.pk: {
                "slug_count": 1,  # slug changed once, final value is not in the event table.
                "event_table_slug": d3_last_slug_in_event_table,
                "docket_table_slug": self.docket_3.slug,
            },
        }
        for docket in dockets_and_slug_count:
            with self.subTest(docket=docket):
                self.assertEqual(
                    expected_results[docket["pgh_obj_id"]]["slug_count"],
                    docket["slug_count"],
                    msg="Slug count didn't match.",
                )
                if docket["slug_count"] == 1:
                    # We only need to compare slugs if the slug_count in the
                    # event table is equal to 1.
                    self.assertEqual(
                        expected_results[docket["pgh_obj_id"]][
                            "event_table_slug"
                        ],
                        docket["event_table_slug"],
                        msg="Event table slug didn't match.",
                    )
                    self.assertEqual(
                        expected_results[docket["pgh_obj_id"]][
                            "docket_table_slug"
                        ],
                        docket["docket_table_slug"],
                        msg="Docket table slug didn't match.",
                    )

        # Now get_dockets_to_fix to filter out dockets that require re-indexing.
        dockets_to_fix = get_dockets_to_fix(
            cut_off_date, pk_offset=0, docket_ids=None
        )
        self.assertEqual(2, dockets_to_fix.count())
        dockets_to_fix = set(docket_id for docket_id in dockets_to_fix)
        self.assertEqual({self.docket_2.pk, self.docket_3.pk}, dockets_to_fix)

    @mock.patch("cl.search.management.commands.fix_rd_broken_links.logger")
    def test_fix_broken_recap_document_links(self, mock_logger) -> None:
        """Confirm fix_rd_broken_links properly fixes broken RECAPDocuments links."""
        self.docket_2.case_name = "Dolor Ipsum"
        self.docket_2.save()

        self.docket_2.case_name = "Ipsum Dolor"
        self.docket_2.save()

        self.docket_1.docket_number = "46-bk-2633"
        self.docket_1.save()

        es_rd_2 = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_2.pk).RECAP)
        # Simulate a wrong absolute_url value for es_rd_2
        es_rd_2.absolute_url = self.docket_2.slug
        es_rd_2.save()
        self.assertEqual(es_rd_2.absolute_url, self.docket_2.slug)

        cut_off_date = self.old_date + datetime.timedelta(days=10)
        call_command(
            "fix_rd_broken_links",
            queue="celery",
            start_date=cut_off_date.date(),
            testing_mode=True,
        )
        mock_logger.info.assert_any_call(
            "Processing chunk: %s", [self.rd_2.pk]
        )
        # Confirm rd_2 absolute_url is fixed after the command runs
        es_rd_2 = ESRECAPDocument.get(id=ES_CHILD_ID(self.rd_2.pk).RECAP)
        self.assertEqual(es_rd_2.absolute_url, self.rd_2.get_absolute_url())
