import asyncio
import csv
import datetime
import io
import json
import re
import shutil
import threading
import uuid
from collections import Counter
from dataclasses import replace
from datetime import date
from hashlib import md5
from http import HTTPStatus
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from urllib.parse import parse_qs, quote, urlencode, urlparse

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import AnonymousUser, Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.staticfiles.finders import find
from django.core.cache import caches
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import connection
from django.db.models import Q
from django.http import HttpResponse, QueryDict
from django.middleware.csrf import CSRF_TOKEN_LENGTH
from django.template import TemplateDoesNotExist
from django.template.loader import get_template, render_to_string
from django.test import (
    AsyncRequestFactory,
    RequestFactory,
    override_settings,
)
from django.test.client import AsyncClient
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from django.utils.safestring import SafeString
from factory import RelatedFactory
from lxml.html import fragments_fromstring, fromstring
from waffle.models import Flag
from waffle.testutils import override_flag
lazy from django import forms
lazy from django.template.response import TemplateResponse

if TYPE_CHECKING:
    from django.test.client import (
        _MonkeyPatchedASGIResponse,
        _MonkeyPatchedWSGIResponse,
    )
    from lxml.etree import _Attrib, _Element
    from lxml.html import HtmlElement

from cl.alerts.factories import DocketAlertFactory
from cl.alerts.models import DocketAlert
from cl.audio.factories import AudioFactory
from cl.citations.utils import slugify_reporter
from cl.favorites import forms_v2 as favorites_forms_v2
from cl.favorites.factories import NoteFactory, UserTagFactory
from cl.favorites.forms import NoteForm
from cl.favorites.models import DocketTag, GenericCount
from cl.lib.file_validation import (
    NOT_A_PDF_MESSAGE,
    file_too_large_message,
)
from cl.lib.models import THUMBNAIL_STATUSES
from cl.lib.redis_utils import get_redis_interface
from cl.lib.storage import clobbering_get_name
from cl.lib.test_helpers import (
    CottonComponentMixin,
    SearchTestCase,
    SimpleUserDataMixin,
    SitemapTest,
)
from cl.opinion_page import docket_entry_sources, forms_v2
from cl.opinion_page.docket_entry_sources import (
    DocumentMenuRow,
    MetadataItem,
    _recap_document_detail_url,
    _scotus_document_detail_url,
    _texas_document_detail_url,
    attach_display_fields,
    build_scotus_metadata,
    document_url,
)
from cl.opinion_page.forms import (
    DocketEntryFilterForm,
    MeCourtUploadForm,
    MissCourtUploadForm,
    MoCourtUploadForm,
    TennWorkCompAppUploadForm,
    TennWorkCompClUploadForm,
)
from cl.opinion_page.sitemap import BlockedOpinionSitemap, OpinionSitemap
from cl.opinion_page.utils import (
    PartyGroup,
    build_case_transfer_metadata,
    build_citation_string,
    build_docket_metadata,
    build_docket_tabs,
    build_idb_rows,
    build_originating_court_metadata,
    build_trial_court_metadata,
    es_cited_case_count,
    es_get_cited_clusters_with_cache,
    es_get_related_clusters_with_cache,
    generate_docket_entries_csv_data,
    is_source_hidden,
    make_docket_title,
    user_docket_tags,
)
from cl.opinion_page.views import (
    fetch_docket_entries,
    get_attachment_values,
    get_downloads_context,
    get_prev_next_volumes,
    make_rd_title,
    view_recap_document,
)
from cl.people_db.factories import (
    AttorneyFactory,
    AttorneyOrganizationFactory,
    PartyFactory,
    PartyTypeFactory,
    PersonFactory,
    PersonWithChildrenFactory,
    PositionFactory,
    RoleFactory,
)
from cl.people_db.models import (
    CriminalCount,
    Party,
    PartyType,
    Person,
    Role,
)
from cl.recap.factories import (
    AppellateAttachmentFactory,
    AppellateAttachmentPageFactory,
    DocketEntriesDataFactory,
    DocketEntryDataFactory,
    FjcIntegratedDatabaseFactory,
)
from cl.recap.mergers import add_docket_entries, merge_attachment_page_data
from cl.recap.models import FjcIntegratedDatabase
from cl.search.constants import ACIS_COURT_IDS, TAMES_COURT_IDS
from cl.search.es_docket_sources import ALL_ES_SOURCES
from cl.search.factories import (
    CaseTransferFactory,
    CitationWithParentsFactory,
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionClusterWithChildrenAndParentsFactory,
    OpinionClusterWithParentsFactory,
    OpinionFactory,
    OpinionsCitedByRECAPDocumentFactory,
    OpinionsCitedWithParentsFactory,
    OpinionWithParentsFactory,
    RECAPAttachmentFactory,
    RECAPDocumentFactory,
    SCOTUSDocketEntryFactory,
    ScotusDocketMetadataFactory,
    SCOTUSDocumentFactory,
    TrialCourtDataFactory,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    SEARCH_TYPES,
    CaseTransfer,
    Citation,
    ClusterRedirection,
    Docket,
    DocketEntry,
    FloridaDocketEntry,
    FloridaDocument,
    Opinion,
    OpinionCluster,
    OriginatingCourtInformation,
    RECAPDocument,
    SCOTUSDocument,
    TexasDocketEntry,
    TexasDocument,
)
from cl.search.state.florida.factories import (
    FloridaDocketEntryFactory,
    FloridaDocumentFactory,
)
from cl.search.state.texas.factories import (
    TexasDocketEntryFactory,
    TexasDocumentFactory,
)
from cl.sitemaps_infinite.sitemap_generator import generate_urls_chunk
from cl.tests.cases import ESIndexTestCase, SimpleTestCase, TestCase
from cl.tests.providers import fake
from cl.users.factories import (
    UserFactory,
    UserProfileWithParentsFactory,
    UserWithChildProfileFactory,
)


class TitleTest(SimpleTestCase):
    def test_make_title_no_docket_number(self) -> None:
        """Can we make titles?"""
        # No docket number
        d = Docket(case_name="foo", docket_number=None)
        self.assertEqual(make_docket_title(d), "foo")


class GetDownloadsContextTest(TestCase):
    """Test get_downloads_context filters out superseded opinion versions.

    See: https://github.com/freelawproject/courtlistener/issues/7179
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.cluster = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            date_filed=datetime.date.today(),
        )
        # Old version opinion with a PDF
        cls.old_opinion = OpinionFactory.create(
            cluster=cls.cluster,
            type=Opinion.COMBINED,
            local_path="pdf/old_version.pdf",
        )
        # New (main) version opinion with a PDF
        cls.new_opinion = OpinionFactory.create(
            cluster=cls.cluster,
            type=Opinion.COMBINED,
            local_path="pdf/new_version.pdf",
        )
        # Mark old opinion as superseded by pointing to the new one
        cls.old_opinion.main_version = cls.new_opinion
        cls.old_opinion.save()

    async def test_pdf_path_uses_main_version(self) -> None:
        """Does get_downloads_context return the main version PDF?"""
        context = await get_downloads_context(self.cluster)
        self.assertTrue(context["has_downloads"])
        self.assertIn("new_version", context["download_file_path"])
        self.assertNotIn("old_version", context["download_file_path"])


class OpinionAuthoritiesViewTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.cluster = OpinionClusterWithParentsFactory.create()
        citing_opinion = OpinionFactory.create(cluster=cls.cluster)
        authority = OpinionClusterWithParentsFactory.create()
        cited_opinion = OpinionFactory.create(cluster=authority)
        OpinionsCitedWithParentsFactory.create(
            citing_opinion=citing_opinion,
            cited_opinion=cited_opinion,
        )

    async def test_authorities_page_loads_with_lightweight_opinions(
        self,
    ) -> None:
        path = reverse(
            "view_case_authorities",
            kwargs={"pk": self.cluster.pk, "_": "asdf"},
        )
        response = await self.async_client.get(path)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, "Table of Authorities")


class UpdateOpinionTabsTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.cluster = OpinionClusterWithParentsFactory.create()
        OpinionFactory.create(cluster=cls.cluster)

    async def test_es_counts_run_concurrently(self) -> None:
        both_started = asyncio.Event()
        started_count = 0

        async def wait_for_other_count(result: int, *_args: Any) -> int:
            nonlocal started_count
            started_count += 1
            if started_count == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return result

        async def get_cited_count(*args: Any) -> int:
            return await wait_for_other_count(3, *args)

        async def get_related_count(*args: Any) -> int:
            return await wait_for_other_count(7, *args)

        cited_count = AsyncMock(side_effect=get_cited_count)
        related_count = AsyncMock(side_effect=get_related_count)
        downloads_context: dict[str, object] = {
            "has_downloads": False,
            "download_file_path": None,
            "embeddable_pdfs": [],
        }

        with (
            mock.patch("cl.opinion_page.views.is_bot", return_value=False),
            mock.patch(
                "cl.opinion_page.views.waffle.flag_is_active",
                return_value=True,
            ),
            mock.patch(
                "cl.opinion_page.views.get_downloads_context",
                new=AsyncMock(return_value=downloads_context),
            ),
            mock.patch(
                "cl.opinion_page.views.es_cited_case_count", new=cited_count
            ),
            mock.patch(
                "cl.opinion_page.views.es_related_case_count",
                new=related_count,
            ),
            mock.patch(
                "cl.opinion_page.views.render",
                return_value=HttpResponse("tabs"),
            ) as render_mock,
        ):
            response = await self.async_client.get(
                reverse("update_opinion_tabs", args=[self.cluster.pk]),
                headers={"HX-Request": "true"},
            )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        context = render_mock.call_args.args[2]
        self.assertEqual(context["cited_by_count"], 3)
        self.assertEqual(context["related_cases_count"], 7)


class ESCountAsyncTest(SimpleTestCase):
    async def test_search_executes_off_the_event_loop_thread(self) -> None:
        event_loop_thread = threading.get_ident()
        execute_thread = None

        response = MagicMock()
        response.aggregations.unique_documents.value = 9
        search = MagicMock()
        query = MagicMock()
        search.query.return_value = query

        def execute_search() -> MagicMock:
            nonlocal execute_thread
            execute_thread = threading.get_ident()
            return response

        query.execute.side_effect = execute_search
        cache = MagicMock()
        cache.aget = AsyncMock(return_value=None)
        cache.aset = AsyncMock()

        with (
            mock.patch(
                "cl.opinion_page.utils.get_s3_cache", return_value=cache
            ),
            mock.patch(
                "cl.opinion_page.utils.make_s3_cache_key", return_value="key"
            ),
            mock.patch(
                "cl.opinion_page.utils.OpinionClusterDocument.search",
                return_value=search,
            ),
            mock.patch(
                "cl.opinion_page.utils.build_cardinality_count",
                return_value=query,
            ),
        ):
            result = await es_cited_case_count(1, ["2"])

        self.assertEqual(result, 9)
        self.assertNotEqual(execute_thread, event_loop_thread)


class ESClusterSearchAsyncTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.cluster = OpinionClusterWithParentsFactory.create()
        OpinionFactory.create(cluster=cls.cluster)

    async def test_related_search_executes_off_event_loop_thread(self) -> None:
        event_loop_thread = threading.get_ident()
        execute_thread: int | None = None
        response = MagicMock()
        query = MagicMock()
        query.params.return_value = query
        query.extra.return_value = query

        def execute_search() -> MagicMock:
            nonlocal execute_thread
            execute_thread = threading.get_ident()
            return response

        query.execute.side_effect = execute_search
        cache = MagicMock()
        cache.aset = AsyncMock()

        with (
            self.settings(RELATED_USE_CACHE=False),
            mock.patch(
                "cl.opinion_page.utils.get_s3_cache", return_value=cache
            ),
            mock.patch(
                "cl.opinion_page.utils.make_s3_cache_key", return_value="key"
            ),
            mock.patch("cl.opinion_page.utils.is_bot", return_value=False),
            mock.patch(
                "cl.opinion_page.utils.waffle.flag_is_active",
                return_value=True,
            ),
            mock.patch("cl.opinion_page.utils.OpinionClusterDocument.search"),
            mock.patch(
                "cl.opinion_page.utils.build_related_clusters_query",
                new=AsyncMock(return_value=query),
            ),
        ):
            await es_get_related_clusters_with_cache(
                self.cluster, RequestFactory().get("/")
            )

        self.assertNotEqual(execute_thread, event_loop_thread)

    async def test_cited_search_executes_off_event_loop_thread(self) -> None:
        event_loop_thread = threading.get_ident()
        execute_thread: int | None = None
        response = MagicMock()
        response.hits.total.value = 1
        query = MagicMock()

        def execute_search() -> MagicMock:
            nonlocal execute_thread
            execute_thread = threading.get_ident()
            return response

        query.execute.side_effect = execute_search
        cache = MagicMock()
        cache.aset = AsyncMock()

        with (
            self.settings(RELATED_USE_CACHE=False),
            mock.patch(
                "cl.opinion_page.utils.get_s3_cache", return_value=cache
            ),
            mock.patch(
                "cl.opinion_page.utils.make_s3_cache_key", return_value="key"
            ),
            mock.patch("cl.opinion_page.utils.is_bot", return_value=False),
            mock.patch(
                "cl.opinion_page.utils.waffle.flag_is_active",
                return_value=True,
            ),
            mock.patch("cl.opinion_page.utils.OpinionClusterDocument.search"),
            mock.patch(
                "cl.opinion_page.utils.build_cites_clusters_query",
                new=AsyncMock(return_value=query),
            ),
        ):
            await es_get_cited_clusters_with_cache(
                self.cluster, RequestFactory().get("/")
            )

        self.assertNotEqual(execute_thread, event_loop_thread)


class ScannedOpinionPageTest(TestCase):
    """Is the text of scanned opinions displayed?"""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.cluster = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
        )
        cls.opinion = OpinionFactory.create(
            cluster=cls.cluster,
            type=Opinion.COMBINED,
            plain_text="",
            html_with_citations="",
            xml_scan=(
                "<opinion><p>Text from the scanned reporter"
                '<page-number label="3">*3</page-number> continues</p>'
                "</opinion>"
            ),
        )
        CitationWithParentsFactory.create(
            cluster=cls.cluster,
            volume="388",
            reporter="So. 3d",
            page="1",
            type=Citation.STATE_REGIONAL,
        )

    def test_scanned_opinion_text_is_displayed(self) -> None:
        """Is the opinion XML shown when the opinion only has xml_scan?"""
        path = reverse("view_case", args=[self.cluster.pk, self.cluster.slug])
        response = self.client.get(path)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(
            response,
            '<div class="serif-text harvard"><opinion><p>Text from the '
            "scanned reporter",
            html=False,
        )

    async def test_link_to_page_in_scanned_opinion(self) -> None:
        """Is a citation to an inner page found by its star pagination?"""
        response = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "so-3d", "volume": "388", "page": "3"},
            )
        )
        self.assertEqual(response.url, self.cluster.get_absolute_url())


class SimpleLoadTest(TestCase):
    fixtures = [
        "test_objects_search.json",
        "judge_judy.json",
        "recap_docs.json",
    ]

    async def test_simple_rd_page(self) -> None:
        path = reverse(
            "view_recap_document",
            kwargs={"docket_id": 1, "doc_num": "1", "slug": "asdf"},
        )
        response = await self.async_client.get(path)
        self.assertEqual(response.status_code, HTTPStatus.OK)


@override_flag("citing_and_related_enabled", True)
class OpinionPageLoadTest(ESIndexTestCase, SearchTestCase, TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.o_cluster_1 = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=1,
            date_filed=datetime.date.today(),
        )
        cls.o_1 = OpinionFactory.create(
            cluster=cls.o_cluster_1,
            type=Opinion.COMBINED,
        )
        cls.o_cluster_2 = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=4,
            date_filed=datetime.date.today(),
        )
        cls.o_2 = OpinionFactory.create(
            cluster=cls.o_cluster_2,
            type=Opinion.COMBINED,
        )
        cls.o_cluster_3 = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=0,
            date_filed=datetime.date.today(),
        )
        cls.o_3 = OpinionFactory.create(
            cluster=cls.o_cluster_3,
            type=Opinion.COMBINED,
        )
        cls.o_3_1 = OpinionFactory.create(
            cluster=cls.o_cluster_3,
            type=Opinion.COMBINED,
        )
        cls.o_cluster_4 = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=5,
            date_filed=datetime.date.today(),
        )
        cls.o_4 = OpinionFactory.create(
            cluster=cls.o_cluster_4,
            type=Opinion.COMBINED,
        )
        OpinionsCitedWithParentsFactory.create(
            cited_opinion=cls.o_3,
            citing_opinion=cls.o_1,
        )
        OpinionsCitedWithParentsFactory.create(
            cited_opinion=cls.o_3,
            citing_opinion=cls.o_2,
        )
        OpinionsCitedWithParentsFactory.create(
            cited_opinion=cls.o_3_1,
            citing_opinion=cls.o_4,
        )
        call_command(
            "cl_index_parent_and_child_docs",
            search_type=SEARCH_TYPES.OPINION,
            queue="celery",
            pk_offset=0,
            testing_mode=True,
        )
        super().setUpTestData()

    async def test_simple_opinion_page(self) -> None:
        """Does the page load properly?"""
        path = reverse(
            "view_case", kwargs={"pk": self.opinion_cluster_1.pk, "_": "asdf"}
        )
        response = await self.async_client.get(path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("33 state 1", response.content.decode())


class ViewRecapDocumentTest(TestCase):
    """Tests for view_recap_document."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory()

    async def get(
        self,
        follow: bool = False,
        params: dict | None = None,
        **kwargs: int | str,
    ) -> _MonkeyPatchedASGIResponse:
        kwargs["slug"] = ""
        if "att_num" in kwargs:
            path = reverse(
                "view_recap_attachment",
                kwargs=kwargs,
            )
        else:
            path = reverse(
                "view_recap_document",
                kwargs=kwargs,
            )
        if params:
            path += f"?{urlencode(params)}"

        return await self.async_client.get(path, follow=follow)

    async def test_invalid_docket(self) -> None:
        r = await self.get(docket_id=0, doc_num=0)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_invalid_document(self) -> None:
        r = await self.get(docket_id=self.docket.id, doc_num=0)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_valid_document(self) -> None:
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__docket=self.docket
        )
        r = await self.get(
            docket_id=self.docket.id, doc_num=rd.document_number
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        c = r.context
        self.assertEqual(rd, c["rd"])
        self.assertIsNotNone(c["title"])
        self.assertIsNone(c["og_file_path"])
        self.assertIsNotNone(c["note_form"])
        self.assertTrue(c["private"])
        self.assertIsNotNone(c["timezone"])
        self.assertFalse(c["redirect_to_pacer_modal"])
        self.assertFalse(c["authorities"])
        self.assertFalse(c["attachments"])

    async def test_invalid_attachment(self) -> None:
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__docket=self.docket
        )
        r = await self.get(
            docket_id=self.docket.id, doc_num=rd.document_number, att_num=1
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_attachment(self) -> None:
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__docket=self.docket
        )
        ra = await sync_to_async(RECAPAttachmentFactory)(
            docket_entry=rd.docket_entry
        )
        r = await self.get(
            docket_id=self.docket.id,
            doc_num=ra.document_number,
            att_num=ra.attachment_number,
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        c = r.context
        self.assertEqual(ra, c["rd"])
        self.assertEqual(
            set([rd.attachment_number, ra.attachment_number]),
            {x["attachment_number"] for x in c["attachments"]},
        )
        self.assertEqual(
            set([rd.description, ra.description]),
            {x["description"] for x in c["attachments"]},
        )
        self.assertEqual(
            set([rd.get_absolute_url(), ra.get_absolute_url()]),
            {x["url"] for x in c["attachments"]},
        )

    async def test_redirect_to_attachment(self) -> None:
        # Check redirect if main doc converted to attachment
        ra_nodoc = await sync_to_async(RECAPAttachmentFactory)(
            attachment_number=1, docket_entry__docket=self.docket
        )
        r = await self.get(
            docket_id=self.docket.id,
            doc_num=ra_nodoc.document_number,
            follow=True,
        )
        self.assertEqual(r.redirect_chain[0][1], HTTPStatus.FOUND)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        c = r.context
        self.assertEqual(ra_nodoc, c["rd"])

    async def test_download_redirect(self) -> None:
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__docket=self.docket
        )
        rd.is_available = True
        rd.filepath_local = "/tmp/test.pdf"
        await sync_to_async(rd.save)()
        with self.subTest("Check download_redirect download"):
            r = await self.get(
                docket_id=self.docket.id,
                doc_num=rd.document_number,
                params={"redirect_to_download": True},
            )
            self.assertEqual(r.status_code, HTTPStatus.FOUND)
            self.assertEqual(
                r["Location"], cast("RECAPDocument", rd).filepath_local.url
            )

        with self.subTest("Check redirect_or_modal download"):
            r = await self.get(
                docket_id=self.docket.id,
                doc_num=rd.document_number,
                params={"redirect_or_modal": True},
            )
            self.assertEqual(r.status_code, HTTPStatus.FOUND)
            self.assertEqual(
                r["Location"], cast("RECAPDocument", rd).filepath_local.url
            )

        rd.is_available = False
        await sync_to_async(rd.save)()
        with self.subTest("Check download_redirect to PACER"):
            r = await self.get(
                docket_id=self.docket.id,
                doc_num=rd.document_number,
                params={"redirect_to_download": True},
            )
            self.assertEqual(r.status_code, HTTPStatus.FOUND)
            self.assertEqual(r["Location"], rd.pacer_url)

        with self.subTest("Check redirect_or_modal flag"):
            r = await self.get(
                docket_id=self.docket.id,
                doc_num=rd.document_number,
                params={"redirect_or_modal": True},
            )
            self.assertEqual(r.status_code, HTTPStatus.OK)
            c = r.context
            self.assertEqual(rd, c["rd"])
            self.assertTrue(c["redirect_to_pacer_modal"])

    async def test_og_override(self) -> None:
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__docket=self.docket
        )
        req = AsyncRequestFactory().get(
            reverse(
                "view_recap_document",
                kwargs={"docket_id": 1, "doc_num": 1, "slug": ""},
            )
        )
        req.user = AnonymousUser()
        req.auser = AsyncMock(return_value=req.user)
        r = await view_recap_document(
            req, self.docket.id, rd.document_number, is_og_bot=True
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        c = cast("TemplateResponse", r).context_data
        self.assertIsNotNone(c)
        self.assertEqual(rd, c["rd"])
        self.assertIsNotNone(c["og_file_path"])

    async def test_appellate_redirect_to_attachment_page(self) -> None:
        """Test to make sure the document page of appellate entries redirect users to the attachment page if the main document got converted into an attachment."""
        court = await sync_to_async(CourtFactory)(id="ca1", jurisdiction="F")
        docket = await sync_to_async(DocketFactory)(
            court=court, source=Docket.RECAP, pacer_case_id="104490"
        )
        de_data = cast(
            "dict[str, Any]",
            await sync_to_async(DocketEntriesDataFactory)(
                docket_entries=[
                    DocketEntryDataFactory(
                        pacer_doc_id="288651",
                        document_number=1,
                    )
                ],
            ),
        )
        await add_docket_entries(docket, de_data["docket_entries"])

        att_data = await sync_to_async(AppellateAttachmentPageFactory)(
            attachments=[
                AppellateAttachmentFactory(
                    attachment_number=1, pacer_doc_id="288651"
                ),
                AppellateAttachmentFactory(),
            ],
            pacer_doc_id="288651",
            pacer_case_id="104490",
        )
        await merge_attachment_page_data(
            court,
            att_data["pacer_case_id"],
            att_data["pacer_doc_id"],
            None,
            "",
            att_data["attachments"],
        )

        r = await self.get(
            docket_id=docket.pk, doc_num=1, slug=docket.slug, follow=True
        )
        self.assertEqual(r.redirect_chain[0][1], HTTPStatus.FOUND)
        self.assertEqual(r.status_code, HTTPStatus.OK)

    def test_title_refers_to_the_document_and_attachment_numbers(
        self,
    ) -> None:
        """Does the title still refer to a RECAP document by its number, and to an attachment by both numbers?"""
        rd = RECAPDocumentFactory(
            docket_entry__docket=self.docket,
            description="Motion",
            document_number="5",
        )
        attachment = RECAPAttachmentFactory(
            docket_entry=rd.docket_entry,
            description="Exhibit",
            document_number="5",
            attachment_number=2,
        )
        docket = self.docket
        suffix = (
            f" in {docket.case_name} ({docket.court.citation_string}, "
            f"{docket.docket_number})"
        )
        cases = [
            (rd, f"Motion – #5{suffix}"),
            (attachment, f"Exhibit – #5, Att. #2{suffix}"),
        ]
        for document, expected in cases:
            with self.subTest(document=document.description):
                self.assertEqual(
                    make_rd_title(document, docket_entry_sources.RECAP),
                    expected,
                )

    async def test_entry_description_is_escaped(self) -> None:
        """Is the entry's description still escaped on the document page?"""
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry__docket=self.docket,
            docket_entry__description="<b>Order</b>",
        )
        r = await self.get(
            docket_id=self.docket.id, doc_num=rd.document_number
        )
        self.assertContains(r, "<p>&lt;b&gt;Order&lt;/b&gt;</p>")
        self.assertNotContains(r, "<p><b>Order</b></p>")

    def test_attachment_window_finds_the_document_by_pk(self) -> None:
        """Does the attachments window center on the document by its pk, so it also works for documents without an attachment number?"""
        rd_values: list[DocumentMenuRow] = [
            (pk, None, f"Doc {pk}", f"uuid-{pk}") for pk in range(30)
        ]
        # TexasDocument has no attachment_number attribute at all.
        attachments = get_attachment_values(
            TexasDocument(pk=15), rd_values, self.docket.pk, "slug"
        )
        self.assertEqual(attachments[0]["description"], "...and 9 previous")
        self.assertEqual(
            [a["description"] for a in attachments[1:]],
            [f"Doc {pk}" for pk in range(9, 30)],
        )
        # Each row links to its own doc_num, and the summary item has no pk.
        self.assertIsNone(attachments[0]["pk"])
        self.assertEqual(
            [(a["pk"], a["url"]) for a in attachments[1:3]],
            [
                (pk, document_url(self.docket.pk, "slug", f"uuid-{pk}", None))
                for pk in (9, 10)
            ],
        )


@override_settings(WAFFLE_CACHE_PREFIX="test_scotus_document_page_waffle")
@override_flag("scotus_docket_page", active=True)
class ViewSCOTUSDocumentTest(TestCase):
    """Tests for view_recap_document rendering SCOTUSDocument records."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(court=cls.court, source=Docket.SCRAPER)

    async def get(
        self, follow: bool = False, **kwargs: int | str
    ) -> _MonkeyPatchedASGIResponse:
        kwargs.setdefault("slug", self.docket.slug)
        if "att_num" in kwargs:
            path = reverse("view_recap_attachment", kwargs=kwargs)
        else:
            path = reverse("view_recap_document", kwargs=kwargs)
        return await self.async_client.get(path, follow=follow)

    async def test_invalid_docket(self) -> None:
        r = await self.get(docket_id=0, doc_num=0)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_invalid_document(self) -> None:
        r = await self.get(docket_id=self.docket.id, doc_num=0)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_non_numeric_doc_num_returns_404(self) -> None:
        """SCOTUSDocument.document_number is an IntegerField, so a non-numeric doc_num used to raise an uncaught ValueError instead of the usual 404."""
        r = await self.get(docket_id=self.docket.id, doc_num="abc")
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_valid_document_with_local_file(self) -> None:
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        document = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry,
            attachment_number=1,
            filepath_local="recap_documents/test.pdf",
        )
        r = await self.get(
            docket_id=self.docket.id,
            doc_num=document.document_number,
            att_num=document.attachment_number,
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        c = r.context
        self.assertEqual(document, c["rd"])
        self.assertIs(c["docket_source"], docket_entry_sources.SCOTUS)
        self.assertFalse(c["authorities"])
        self.assertContains(r, "Download PDF")
        self.assertContains(
            r, f'href="/?type=r&amp;q=uid%3Ascotus_{document.pk}"'
        )
        self.assertNotIn("pray_and_pay.js", r.content.decode())

    async def test_get_absolute_url_builds_main_document_url_without_attachment_number(
        self,
    ) -> None:
        """A SCOTUSDocument with a document_number but no attachment_number is still served at the main view_recap_document URL by recap_document_context()."""
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        document = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry, document_number=7, attachment_number=None
        )
        self.assertEqual(
            document.get_absolute_url(),
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": 7,
                    "slug": self.docket.slug,
                },
            ),
        )
        r = await self.get(docket_id=self.docket.id, doc_num=7)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(r.context["rd"], document)

    async def test_download_dropdown_excludes_ia_and_pacer(self) -> None:
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        document = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry,
            attachment_number=1,
            filepath_local="recap_documents/test.pdf",
            url="https://www.supremecourt.gov/DocketPDF/test.pdf",
        )
        r = await self.get(
            docket_id=self.docket.id,
            doc_num=document.document_number,
            att_num=document.attachment_number,
        )
        content = r.content.decode()
        self.assertNotIn("Internet Archive", content)
        self.assertNotIn("Buy on PACER", content)
        self.assertIn("From the Supreme Court", content)

    async def test_admin_toolbar_links_to_scotus_admin_pages(self) -> None:
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        document = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry, attachment_number=1
        )
        staff_user = await sync_to_async(UserFactory)(
            is_staff=True, is_superuser=True
        )
        await self.async_client.aforce_login(staff_user)
        r = await self.get(
            docket_id=self.docket.id,
            doc_num=document.document_number,
            att_num=document.attachment_number,
        )
        content = r.content.decode()
        self.assertIn(
            reverse("admin:search_scotusdocketentry_change", args=[entry.pk]),
            content,
        )
        self.assertIn(
            reverse("admin:search_scotusdocument_change", args=[document.pk]),
            content,
        )
        self.assertNotIn("search_docketentry_change", content)
        self.assertNotIn("search_recapdocument_change", content)

    async def test_entry_row_links_to_document_page(self) -> None:
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        document = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry,
            attachment_number=1,
            filepath_local="recap_documents/test.pdf",
        )
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertContains(r, document.get_absolute_url())

    def test_scotus_document_detail_urls_are_internal(self) -> None:
        """Mirrors DocketEntryRowsV2Test.test_document_detail_urls_are_internal for SCOTUS: _scotus_document_detail_url returns the document's own CourtListener page when we have the file, and None otherwise -- never an externally-sourced URL."""
        entry = SCOTUSDocketEntryFactory(docket=self.docket)
        with_file = SCOTUSDocumentFactory(
            docket_entry=entry,
            attachment_number=1,
            filepath_local="recap_documents/test.pdf",
        )
        without_file = SCOTUSDocumentFactory(
            docket_entry=entry, attachment_number=2, filepath_local=""
        )
        self.assertEqual(
            _scotus_document_detail_url(with_file),
            with_file.get_absolute_url(),
        )
        self.assertIsNone(_scotus_document_detail_url(without_file))

    async def test_download_redirect_to_source_court_website(self) -> None:
        """redirect_to_download falls back to the source's own external URL when we don't have the file."""
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        document = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry,
            attachment_number=1,
            filepath_local="",
            url="https://www.supremecourt.gov/DocketPDF/test.pdf",
        )
        path = reverse(
            "view_recap_attachment",
            kwargs={
                "docket_id": self.docket.id,
                "doc_num": document.document_number,
                "att_num": document.attachment_number,
                "slug": self.docket.slug,
            },
        )
        r = await self.async_client.get(path, {"redirect_to_download": True})
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertEqual(r["Location"], document.url)


@override_settings(WAFFLE_CACHE_PREFIX="test_scotus_document_flag_waffle")
@override_flag("scotus_docket_page", active=False)
class ScotusDocumentFlagDisabledTest(TestCase):
    """With the flag off, a SCOTUS document page must 404."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(court=cls.court, source=Docket.RECAP)
        cls.entry = SCOTUSDocketEntryFactory(docket=cls.docket)
        cls.document = SCOTUSDocumentFactory(
            docket_entry=cls.entry, attachment_number=None
        )
        cls.other_court = CourtFactory(id="cadc", jurisdiction="F")
        cls.other_docket = DocketFactory(
            court=cls.other_court, source=Docket.RECAP
        )
        cls.other_entry = DocketEntryFactory(docket=cls.other_docket)
        cls.other_document = RECAPDocumentFactory(docket_entry=cls.other_entry)

    async def test_scotus_document_returns_404_when_flag_disabled(
        self,
    ) -> None:
        r = await self.async_client.get(
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": self.document.document_number,
                    "slug": self.docket.slug,
                },
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_other_court_document_unaffected_by_scotus_flag(
        self,
    ) -> None:
        r = await self.async_client.get(
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": self.other_docket.pk,
                    "doc_num": self.other_document.document_number,
                    "slug": self.other_docket.slug,
                },
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)


@override_settings(WAFFLE_CACHE_PREFIX="test_texas_document_page_waffle")
@override_flag("texas_docket_page", active=True)
class ViewTexasDocumentTest(TestCase):
    """Does view_recap_document render TexasDocument records, keyed by media_id, with each kind of file TAMES serves?"""

    TAMES_URL = "https://search.txcourts.gov/SearchMedia.aspx?MediaID=1"

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Texas docket whose entry has a stored PDF, MP3 and WordPerfect file, plus a document we don't have yet."""
        cls.court = CourtFactory(id="tex", jurisdiction="S")
        cls.docket = DocketFactory(
            court=cls.court, source=Docket.SCRAPER, docket_number="26-0999"
        )
        cls.entry = TexasDocketEntryFactory(
            docket=cls.docket,
            entry_type="Brief filed",
            description="",
            disposition="Granted",
            remarks="<script>alert(1)</script>",
            date_filed=date(2026, 10, 1),
            sequence_number="2026-10-01.001",
        )
        cls.pdf, cls.mp3, cls.wpd, cls.missing = (
            TexasDocumentFactory(
                docket_entry=cls.entry,
                description=description,
                filepath_local=path,
                url=cls.TAMES_URL,
            )
            for description, path in (
                ("Brief", "texas/brief.pdf"),
                ("Oral argument", "texas/argument.mp3"),
                ("Order", "texas/order.wpd"),
                ("Response", ""),
            )
        )

    def get(self, document: TexasDocument, params: str = "") -> HttpResponse:
        """Request a document's page, with an optional query string."""
        return self.client.get(f"{document.get_absolute_url()}{params}")

    def test_pdf_document_renders_on_its_page(self) -> None:
        """Is a stored PDF shown in the viewer, with its entry's text escaped, a TAMES download option, a search button for its uid, and none of RECAP's PACER parts?"""
        r = self.get(self.pdf)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIs(r.context["docket_source"], docket_entry_sources.TEXAS)
        self.assertEqual(r.context["rd"], self.pdf)
        self.assertNotIn("#None", r.context["title"])
        self.assertContains(r, 'type="application/pdf"')
        self.assertContains(r, "Download PDF")
        self.assertContains(r, f'href="{self.TAMES_URL}"')
        self.assertContains(r, "From TAMES")
        self.assertContains(r, "Brief filed<br>Disposition: Granted")
        self.assertContains(r, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(r, "<script>alert(1)</script>")
        self.assertContains(
            r,
            f"{self.docket.get_absolute_url()}?filed_after=10/01/2026&amp;order_by=asc"
            f"#minute-entry-{self.entry.pk}",
        )
        self.assertContains(r, "Oct 01, 2026")
        self.assertContains(
            r, f'href="/?type=r&amp;q=uid%3Atexas_{self.pdf.pk}"'
        )
        self.assertNotContains(r, "Document #")
        self.assertNotContains(r, "pray_and_pay.js")

    def test_heading_link_reaches_an_entry_past_the_first_page(self) -> None:
        """On a docket longer than one page, does the heading's link open a page holding the document's entry, in both stacks?"""
        docket = DocketFactory(court=self.court, source=Docket.SCRAPER)
        entries = TexasDocketEntry.objects.bulk_create(
            TexasDocketEntry(
                docket=docket,
                entry_type=f"Event {i}",
                date_filed=date(2026, 1, 1) + datetime.timedelta(days=i),
                sequence_number=f"{i:03}",
            )
            for i in range(130)
        )
        entry = entries[120]
        document = TexasDocumentFactory(docket_entry=entry)
        anchor = f'id="minute-entry-{entry.pk}"'
        link = (
            f"{docket.get_absolute_url()}"
            f"?filed_after={entry.date_filed:%m/%d/%Y}&order_by=asc"
        )
        self.assertContains(
            self.get(document), f"{escape(link)}#minute-entry-"
        )
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("use_new_design", active=new_design),
            ):
                self.assertNotContains(
                    self.client.get(docket.get_absolute_url()), anchor
                )
                self.assertContains(self.client.get(link), anchor)

    def test_heading_link_of_an_undated_entry_has_no_date_filter(self) -> None:
        """Does the heading skip the date filter for an entry with no filing date, which that filter would hide?"""
        entry = TexasDocketEntryFactory(
            docket=self.docket, date_filed=None, sequence_number="undated.001"
        )
        document = TexasDocumentFactory(docket_entry=entry)
        self.assertContains(
            self.get(document),
            f'href="{self.docket.get_absolute_url()}#minute-entry-{entry.pk}"',
        )

    def test_mp3_gets_an_audio_player(self) -> None:
        """Is a stored MP3 played in the oral argument page's audio player, with its CSS and JS, and downloaded as an MP3, never put in the PDF viewer?"""
        r = self.get(self.mp3)
        self.assertContains(r, 'id="jquery_jplayer_1"')
        self.assertContains(
            r, f'data-mp3-url="{escape(self.mp3.filepath_local.url)}"'
        )
        self.assertContains(r, '<span class="jp-title">Oral argument</span>')
        for asset in (
            "skin/jplayer.blue.monday.css",
            "js/jquery.jplayer.min.js",
            "js/audio-player.js",
        ):
            with self.subTest(asset=asset):
                self.assertContains(r, asset)
        self.assertContains(r, "Download MP3")
        self.assertNotContains(r, 'type="application/pdf"')

    def test_search_button_depends_on_the_file(self) -> None:
        """Do PDFs get "Search this PDF", HTML and WordPerfect files, whose text is extracted too, get "Search this document", and MP3s, unexpected formats that are stored but never extracted, and documents we have no file for get no search button?"""
        html, image = (
            TexasDocumentFactory(docket_entry=self.entry, filepath_local=path)
            for path in ("texas/opinion.html", "texas/scan.jpg")
        )
        cases = (
            (self.pdf, "Search this PDF"),
            (self.wpd, "Search this document"),
            (html, "Search this document"),
            (self.mp3, None),
            (image, None),
            (self.missing, None),
        )
        for document, label in cases:
            with self.subTest(file=document.filepath_local.name):
                r = self.get(document)
                search_url = f'href="/?type=r&amp;q=uid%3Atexas_{document.pk}"'
                if label is None:
                    self.assertNotContains(r, "Search this")
                    self.assertNotContains(r, search_url)
                    continue
                self.assertContains(r, search_url)
                self.assertContains(r, label)
                other = (
                    "Search this document"
                    if label == "Search this PDF"
                    else "Search this PDF"
                )
                self.assertNotContains(r, other)

    def test_only_mp3_pages_load_the_audio_player(self) -> None:
        """Do the pages of other files leave out the audio player and its CSS and JS?"""
        for document in (self.pdf, self.wpd, self.missing):
            with self.subTest(document=document.description):
                r = self.get(document)
                self.assertNotContains(r, 'id="jquery_jplayer_1"')
                self.assertNotContains(r, "jplayer")
                self.assertNotContains(r, "audio-player.js")

    def test_other_files_can_only_be_downloaded(self) -> None:
        """Can a WordPerfect file, which browsers can't show, only be downloaded?"""
        r = self.get(self.wpd)
        self.assertContains(r, "This WPD file can't be shown in your browser")
        self.assertContains(r, "Download WPD")
        self.assertNotContains(r, 'type="application/pdf"')

    def test_document_we_dont_have_yet_links_to_tames(self) -> None:
        """Does a document without a stored file say we don't have it yet and offer it on TAMES?"""
        r = self.get(self.missing)
        self.assertContains(r, "have a copy of this document yet")
        self.assertContains(r, "View on TAMES")
        self.assertContains(r, f'href="{self.TAMES_URL}"')
        self.assertNotContains(r, 'role="tablist"')

    def test_other_urls_on_the_docket_return_404(self) -> None:
        """Do a malformed media_id, another spelling of a real one and the attachment route all answer 404?"""
        media_id = str(self.pdf.media_id)
        urls = [
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": doc_num,
                    "slug": self.docket.slug,
                },
            )
            for doc_num in ("not-a-uuid", media_id.upper())
        ] + [
            reverse(
                "view_recap_attachment",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": media_id,
                    "att_num": 1,
                    "slug": self.docket.slug,
                },
            )
        ]
        for url in urls:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_redirect_to_download_falls_back_to_tames(self) -> None:
        """Does redirect_to_download send a stored file's page to the file, and a missing one's to TAMES?"""
        cases = [
            (self.pdf, self.pdf.filepath_local.url),
            (self.missing, self.TAMES_URL),
        ]
        for document, expected in cases:
            with self.subTest(document=document.description):
                r = self.get(document, "?redirect_to_download=True")
                self.assertRedirects(
                    r, expected, fetch_redirect_response=False
                )

    def test_admin_toolbar_links_to_texas_admin_pages(self) -> None:
        """Does the staff toolbar link to the Texas entry and document admin pages, not RECAP's?"""
        self.client.force_login(UserFactory(is_staff=True, is_superuser=True))
        content = self.get(self.pdf).content.decode()
        self.assertIn(
            reverse(
                "admin:search_texasdocketentry_change", args=[self.entry.pk]
            ),
            content,
        )
        self.assertIn(
            reverse("admin:search_texasdocument_change", args=[self.pdf.pk]),
            content,
        )
        self.assertNotIn("search_recapdocument_change", content)

    def test_user_note_shows_on_the_document_page(self) -> None:
        """Does a user's note on a Texas document fill the notes sidebar and the note form, keyed to the TexasDocument?"""
        user = UserFactory()
        NoteFactory(
            content_object=self.pdf, user=user, notes="Check the brief"
        )
        self.client.force_login(user)

        r = self.get(self.pdf)

        note_form = cast("_MonkeyPatchedWSGIResponse", r).context["note_form"]
        self.assertEqual(
            note_form.instance.content_type,
            ContentType.objects.get_for_model(TexasDocument),
        )
        self.assertEqual(note_form.instance.object_id, self.pdf.pk)
        self.assertContains(r, "Check the brief")

    def menu_html(self, r: HttpResponse) -> str:
        """Return the attachments menu of a document page, since the rest of the page isn't valid enough HTML for assertContains(html=True)."""
        content = r.content.decode()
        start = content.index('<ul class="dropdown-menu pull-left medium"')
        return content[start : content.index("</ul>", start) + len("</ul>")]

    def menu_item(
        self, document: TexasDocument, label: str, current: bool
    ) -> str:
        """Return the attachments menu item expected for a document: a link to its page, or a disabled one for the page being shown."""
        if current:
            return (
                f'<li class="disabled"><a href="#" title="{label}" '
                'style="overflow: hidden; text-overflow: ellipsis;">'
                f"{label}</a></li>"
            )
        return (
            f'<li><a href="{document.get_absolute_url()}" title="{label}" '
            'style="overflow: hidden; text-overflow: ellipsis;">'
            f"{label}</a></li>"
        )

    def test_attachments_menu_lists_the_entrys_documents(self) -> None:
        """Does the menu list every document of the entry by pk, link each to its own page, including one we don't have yet, and mark the current one?"""
        other_entry = TexasDocketEntryFactory(
            docket=self.docket, sequence_number="2026-10-02.001"
        )
        TexasDocumentFactory(docket_entry=other_entry, description="Motion")
        # A changed media_id is written as a new row version, which an
        # unordered query returns last.
        self.pdf.media_id = uuid.uuid4()
        self.pdf.save()
        documents = [self.pdf, self.mp3, self.wpd, self.missing]
        for current in documents:
            with self.subTest(current=current.description):
                r = self.get(current)
                menu = self.menu_html(r)
                self.assertEqual(
                    re.findall(r'title="([^"]*)"', menu),
                    [d.description for d in documents],
                )
                for document in documents:
                    self.assertInHTML(
                        self.menu_item(
                            document,
                            document.description,
                            document == current,
                        ),
                        menu,
                    )
                self.assertNotContains(r, "Motion")

    def test_entry_with_one_document_has_no_attachments_menu(self) -> None:
        """Is the menu left out for an entry holding only the document shown?"""
        entry = TexasDocketEntryFactory(
            docket=self.docket, sequence_number="2026-10-03.001"
        )
        r = self.get(TexasDocumentFactory(docket_entry=entry))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertNotContains(r, "Attachments <span")

    def test_attachments_menu_escapes_and_labels_descriptions(self) -> None:
        """Are TAMES descriptions escaped in the menu, and is a document without one called "Document"?"""
        entry = TexasDocketEntryFactory(
            docket=self.docket, sequence_number="2026-10-04.001"
        )
        scripted = TexasDocumentFactory(
            docket_entry=entry, description="<script>alert(1)</script>"
        )
        blank = TexasDocumentFactory(docket_entry=entry, description="")
        r = self.get(scripted)
        self.assertInHTML(
            self.menu_item(blank, "Document", current=False),
            self.menu_html(r),
        )
        self.assertContains(
            r,
            'title="&lt;script&gt;alert(1)&lt;/script&gt;"',
        )
        self.assertNotContains(r, "<script>alert(1)</script>")

    def test_attachments_menu_takes_the_same_queries_for_any_entry_size(
        self,
    ) -> None:
        """Does the page take as many queries for an entry of four documents as for one of two, so the menu doesn't query once per document?"""
        entry = TexasDocketEntryFactory(
            docket=self.docket, sequence_number="2026-10-05.001"
        )
        small = TexasDocumentFactory(
            docket_entry=entry, filepath_local="texas/small.pdf"
        )
        TexasDocumentFactory(docket_entry=entry)
        # The first request caches the launch flag, so it's left uncounted.
        self.get(small)
        counts = []
        for document in (small, self.pdf):
            with CaptureQueriesContext(connection) as queries:
                self.get(document)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])


@override_settings(WAFFLE_CACHE_PREFIX="test_texas_document_flag_waffle")
@override_flag("texas_docket_page", active=False)
class TexasDocumentFlagDisabledTest(TestCase):
    """With texas_docket_page off, does a Texas document page answer 404, both the page and its download redirect?"""

    def test_document_page_returns_404(self) -> None:
        """Is the page of a real Texas document hidden while the flag is off?"""
        document = TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(
                docket=DocketFactory(court=CourtFactory(id="tex"))
            ),
            filepath_local="texas/brief.pdf",
        )
        for params in ("", "?redirect_to_download=True"):
            with self.subTest(params=params):
                r = self.client.get(f"{document.get_absolute_url()}{params}")
                self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)


class ReporterNavigationTest(TestCase):
    """Check links between a reporter's index and its volume pages."""

    def test_volume_links_preserve_the_reporter(self) -> None:
        """VT and Vt. must each link to their own index and volumes."""
        for reporter, slug, volumes in (
            ("VT", "vt-neutral", ("2019", "2020", "2021")),
            ("Vt.", "vt", ("98", "99", "100")),
        ):
            with self.subTest(reporter=reporter):
                for volume in volumes:
                    CitationWithParentsFactory.create(
                        reporter=reporter, volume=volume, page="1"
                    )

                index_url = reverse("citation_redirector", args=[slug])
                previous_url, current_url, next_url = (
                    reverse("citation_redirector", args=[slug, volume])
                    for volume in volumes
                )
                current = self.client.get(current_url)
                self.assertEqual(current.status_code, HTTPStatus.OK)
                self.assertEqual(
                    fromstring(current.content).xpath("//h1/a/@href"),
                    [previous_url, next_url, index_url],
                )
                index = self.client.get(index_url)
                self.assertContains(index, f'href="{current_url}"')


class CitationRedirectorTest(TestCase):
    """Tests to make sure that the basic citation redirector is working."""

    fixtures = ["test_objects_search.json", "judge_judy.json"]
    citation = {"reporter": "F.2d", "volume": "56", "page": "9"}

    def assertStatus(self, r: HttpResponse, status: HTTPStatus) -> None:
        self.assertEqual(
            r.status_code,
            status,
            msg=f"Didn't get a {status} status code. Got {r.status_code} instead.",
        )

    async def test_citation_homepage(self) -> None:
        r = await self.async_client.get(reverse("citation_homepage"))
        self.assertStatus(r, HTTPStatus.OK)

    def test_volume_page_uses_bounded_queries(self) -> None:
        citation = CitationWithParentsFactory.create(
            reporter="F.2d", volume="56", page="9"
        )
        citation.cluster.blocked = True
        citation.cluster.save(update_fields=["blocked"])
        CitationWithParentsFactory.create(
            cluster=citation.cluster,
            reporter=citation.reporter,
            volume=citation.volume,
            page="999",
        )

        with self.assertNumQueries(5):
            response = self.client.get(
                reverse(
                    "citation_redirector",
                    kwargs={"reporter": "f2d", "volume": "56"},
                )
            )

        self.assertStatus(response, HTTPStatus.OK)
        self.assertTrue(response.context["private"])
        cases = list(response.context["cases"])
        self.assertEqual(
            len({case.pk for case in cases}),
            len(cases),
        )
        with self.assertNumQueries(0):
            display_data = [
                (case.docket.docket_number, case.citation_string)
                for case in cases
            ]
        self.assertTrue(display_data)

    def test_with_a_citation(self) -> None:
        """Make sure that the url paths are working properly."""
        # Are we redirected to the correct place when we use GET or POST?
        r = self.client.get(
            reverse("citation_redirector", kwargs=self.citation), follow=True
        )
        self.assertEqual(r.redirect_chain[0][1], HTTPStatus.FOUND)

    async def test_multiple_results(self) -> None:
        """Do we return a 300 status code when there are multiple results?"""
        # Duplicate the citation and add it to another cluster instead.
        f2_cite = await Citation.objects.aget(**self.citation)
        f2_cite.pk = None
        f2_cite.cluster_id = 3
        await f2_cite.asave()

        self.citation["reporter"] = slugify_reporter(self.citation["reporter"])
        r = await self.async_client.get(
            reverse("citation_redirector", kwargs=self.citation)
        )
        self.assertStatus(r, HTTPStatus.MULTIPLE_CHOICES)
        # The page is displaying the expected message
        self.assertIn("Found More than One Result", r.content.decode())
        # the list of citations is showing the court names
        self.assertIn("Testing Supreme Court |", r.content.decode())

        # Test the search bar input
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {"reporter": "56 F.2d 9 (1st Cir. 2015)"},
            follow=True,
        )
        self.assertStatus(r, HTTPStatus.MULTIPLE_CHOICES)
        # The page is displaying the expected message
        self.assertIn("Found More than One Result", r.content.decode())
        # the list of citations is showing the court names
        self.assertIn("Testing Supreme Court |", r.content.decode())

        await f2_cite.adelete()

    async def test_handle_ambiguous_reporter_variations(self) -> None:
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    "reporter": "bailey",
                },
            ),
        )
        self.assertStatus(r, HTTPStatus.MULTIPLE_CHOICES)
        self.assertIn(
            "Found More Than One Possible Reporter", r.content.decode()
        )

    async def test_unknown_citation(self) -> None:
        """Do we get a 404 message if we don't know the citation?"""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    "reporter": "bad-reporter",
                    "volume": "1",
                    "page": "1",
                },
            ),
        )
        self.assertStatus(r, HTTPStatus.NOT_FOUND)

        # Test the search bar input
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {"reporter": "1 bad-reporter 1"},
            follow=True,
        )
        self.assertStatus(r, HTTPStatus.BAD_REQUEST)
        self.assertIn("No Citations Detected", r.content.decode())

        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    "reporter": "Maryland Code, Criminal Law § 11-208",
                },
            ),
            follow=True,
        )
        self.assertStatus(r, HTTPStatus.NOT_FOUND)
        self.assertIn("Unable to Find Reporter", r.content.decode())

        # Test the search bar input
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {"reporter": "Maryland Code, Criminal Law § 11-208"},
            follow=True,
        )
        self.assertStatus(r, HTTPStatus.BAD_REQUEST)
        self.assertIn("No Citations Detected", r.content.decode())

        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    "reporter": "§ 97-29-63",
                },
            ),
            follow=True,
        )
        self.assertStatus(r, HTTPStatus.NOT_FOUND)
        self.assertIn("Unable to Find Reporter", r.content.decode())

        # Test the search bar input
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {"reporter": "§ 97-29-63"},
            follow=True,
        )
        self.assertStatus(r, HTTPStatus.BAD_REQUEST)
        self.assertIn("No Citations Detected", r.content.decode())

    async def test_invalid_page_number_1918(self) -> None:
        """Do we fail gracefully with invalid page numbers?"""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    "reporter": "f2d",
                    "volume": "1",
                    "page": "asdf",  # <-- Nasty, nasty hobbits
                },
            ),
        )
        self.assertStatus(r, HTTPStatus.NOT_FOUND)

    async def test_long_numbers(self) -> None:
        """Do really long WL citations work?"""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "wl", "volume": "2012", "page": "2995064"},
            ),
        )
        self.assertStatus(r, HTTPStatus.NOT_FOUND)

    async def test_volume_page(self) -> None:
        r = await self.async_client.get(
            reverse("citation_redirector", kwargs={"reporter": "f2d"})
        )
        self.assertStatus(r, HTTPStatus.OK)

    async def test_case_page(self) -> None:
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "f2d", "volume": "56"},
            )
        )
        self.assertStatus(r, HTTPStatus.OK)

    async def test_handle_volume_pagination_properly(self) -> None:
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "f2d", "volume": "56"},
            ),
            {"page": 0},
        )
        self.assertStatus(r, HTTPStatus.OK)
        self.assertEqual(r.context["cases"].number, 1)

        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "f2d", "volume": "56"},
            ),
            {"page": "a"},
        )
        self.assertStatus(r, HTTPStatus.OK)
        self.assertEqual(r.context["cases"].number, 1)

    async def test_link_to_page_in_citation(self) -> None:
        """Test link to page with star pagination."""
        # Here opinion cluster 2 has the citation 56 F.2d 9, but the
        # HTML with citations contains star pagination for pages 9 and 10.
        # This tests if we can find opinion cluster 2 with page 9 and 10
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "f2d", "volume": "56", "page": "9"},
            )
        )
        self.assertEqual(r.url, "/opinion/2/case-name-cluster/")

        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "f2d", "volume": "56", "page": "10"},
            )
        )
        self.assertEqual(r.url, "/opinion/2/case-name-cluster/")

    async def test_slugifying_reporters(self) -> None:
        """Test reporter slugification."""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={"reporter": "F.2d", "volume": "56", "page": "9"},
            )
        )
        self.assertEqual(r.url, "/c/f2d/56/9/")

    async def test_slugifying_reporters_collision(self) -> None:
        """Test reporter collision-aware slugification."""
        test_pairs = [("Vt.", "VT"), ("La.", "LA"), ("MSPB", "M.S.P.B.")]
        for r1, r2 in test_pairs:
            response1 = await self.async_client.get(
                reverse(
                    "citation_redirector",
                    kwargs={"reporter": r1},
                )
            )
            response2 = await self.async_client.get(
                reverse(
                    "citation_redirector",
                    kwargs={"reporter": r2},
                )
            )
            self.assertNotEqual(response1.url, response2.url)

    async def test_reporter_variation_just_reporter(self) -> None:
        """Do we redirect properly when we get reporter variations?"""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    # Introduce a space (slugified to a dash) into the reporter
                    "reporter": "f-2d",
                },
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertEqual(r.url, "/c/f2d/")

    async def test_reporter_variation_just_reporter_and_volume(self) -> None:
        """Do we redirect properly when we get reporter variations?"""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    # Introduce a space (slugified to a dash) into the reporter
                    "reporter": "f-2d",
                    "volume": "56",
                },
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertEqual(r.url, "/c/f2d/56/")

    async def test_reporter_variation_full_citation(self) -> None:
        """Do we redirect properly when we get reporter variations?"""
        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    # Introduce a space (slugified to a dash) into the reporter
                    "reporter": "f-2d",
                    "volume": "56",
                    "page": "9",
                },
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertEqual(r.url, "/c/f2d/56/9/")

    async def test_volume_pagination(self) -> None:
        """Can we properly paginate reporter volume numbers?"""
        # Create test data using factories
        test_obj = await sync_to_async(CitationWithParentsFactory.create)(
            volume="2016",
            reporter="COA",
            page="1",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="coloctapp")
                ),
                case_name="In re the Marriage of Morton",
                date_filed=datetime.date(2016, 1, 14),
            ),
        )

        await sync_to_async(CitationWithParentsFactory.create)(
            volume="2017",
            reporter="COA",
            page="3",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="coloctapp")
                ),
                case_name="Begley v. Ireson",
                date_filed=datetime.date(2017, 1, 12),
            ),
        )

        await sync_to_async(CitationWithParentsFactory.create)(
            volume="2018",
            reporter="COA",
            page="1",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="coloctapp")
                ),
                case_name="People v. Sparks",
                date_filed=datetime.date(2018, 1, 11),
            ),
        )

        await sync_to_async(CitationWithParentsFactory.create)(
            volume="2018",
            reporter="COA",
            page="1",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="coloctapp")
                ),
                case_name="People v. Sparks",
                date_filed=datetime.date(2018, 1, 11),
            ),
        )

        # Get previous and next volume for "2017 COA"
        volume_next, volume_previous = await get_prev_next_volumes(
            "COA", "2017"
        )
        self.assertEqual(volume_previous, "2016")
        self.assertEqual(volume_next, "2018")

        # Delete previous
        await test_obj.adelete()

        # Only get next volume for "2017 COA"
        volume_next, volume_previous = await get_prev_next_volumes(
            "COA", "2017"
        )
        self.assertEqual(volume_previous, None)
        self.assertEqual(volume_next, "2018")

        # Create new test data
        await sync_to_async(CitationWithParentsFactory.create)(
            volume="454",
            reporter="U.S.",
            page="1",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="scotus")
                ),
                case_name="Duckworth v. Serrano",
                date_filed=datetime.date(1981, 10, 19),
            ),
        )

        # No next or previous volume for "454 U.S."
        volume_next, volume_previous = await get_prev_next_volumes(
            "U.S.", "454"
        )
        self.assertEqual(volume_previous, None)
        self.assertEqual(volume_next, None)

        # Create new test data
        await sync_to_async(CitationWithParentsFactory.create)(
            volume="71",
            reporter="A.F.T.R.2d (RIA)",
            page="4114",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="mowd")
                ),
                case_name="Jane v. Doe",
                date_filed=datetime.date(1991, 2, 5),
            ),
        )

        await sync_to_async(CitationWithParentsFactory.create)(
            volume="71A",
            reporter="A.F.T.R.2d (RIA)",
            page="3011",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="mowd")
                ),
                case_name="Foo v. Bar",
                date_filed=datetime.date(1991, 2, 5),
            ),
        )

        await sync_to_async(CitationWithParentsFactory.create)(
            volume="72",
            reporter="A.F.T.R.2d (RIA)",
            page="6029",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=await sync_to_async(DocketFactory)(
                    court=await sync_to_async(CourtFactory)(id="mowd")
                ),
                case_name="Bar v. Foo",
                date_filed=datetime.date(1991, 2, 5),
            ),
        )

        volume_next, volume_previous = await get_prev_next_volumes(
            "A.F.T.R.2d (RIA)", "71A"
        )
        self.assertEqual(volume_previous, "71")
        self.assertEqual(volume_next, "72")

    def test_full_citation_redirect(self) -> None:
        """Do we get redirected to the correct URL when we pass in a full citation?"""
        r = self.client.post(
            reverse("citation_homepage"),
            {
                "reporter": "Reference to Lissner v. Saad, 56 F.2d 9 11 (1st Cir. 2015)",
            },
            follow=True,
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "opinions.html")
        self.assertEqual(
            r.context["cluster"].get_absolute_url(),
            "/opinion/2/case-name-cluster/",
        )

    async def test_avoid_exception_possible_matches_page_with_letter(
        self,
    ) -> None:
        """Can we order the possible matches when page number contains a letter without getting a DataError exception?"""
        # See: freelawproject/courtlistener#2474

        # Create the citation that contains 40M as page number and was
        # causing the exception
        cf = await sync_to_async(CourtFactory)(id="coloctapp")
        df = await sync_to_async(DocketFactory)(court=cf)
        await sync_to_async(CitationWithParentsFactory.create)(
            volume="2017",
            reporter="COA",
            page="40M",
            cluster=await sync_to_async(
                OpinionClusterWithChildrenAndParentsFactory
            )(
                docket=df,
                case_name="People v. Davis",
                date_filed=datetime.date(2017, 5, 4),
            ),
        )

        r = await self.async_client.get(
            reverse(
                "citation_redirector",
                kwargs={
                    "reporter": "coa",
                    "volume": "2017",
                    "page": "157",
                },
            ),
        )
        self.assertStatus(r, HTTPStatus.NOT_FOUND)

    async def test_can_handle_text_with_slashes(self) -> None:
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {"reporter": "ARB/11/20/"},
            follow=True,
        )
        self.assertTemplateUsed(r, "volumes_for_reporter.html")
        self.assertIn("No Citations Detected", r.content.decode())
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)

        r = await self.async_client.post(
            reverse("citation_homepage"),
            {
                "reporter": "https://dockets.justia.com/docket/circuit-courts/ca5/20-10820"
            },
            follow=True,
        )
        self.assertTemplateUsed(r, "volumes_for_reporter.html")
        self.assertIn("No Citations Detected", r.content.decode())
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)

    async def test_can_filter_out_non_case_law_citation(self) -> None:
        chests_of_tea = await sync_to_async(CitationWithParentsFactory.create)(
            volume="22", reporter="U.S.", page="444", type=1
        )
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {
                "reporter": "§102 USC 222 is the statute that was discussed in 22 U.S. 444"
            },
            follow=True,
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "opinions.html")
        self.assertIn(str(chests_of_tea), r.content.decode())

    async def test_show_error_for_non_opinion_citations(self) -> None:
        r = await self.async_client.post(
            reverse("citation_homepage"),
            {"reporter": "44 Vand. L. Rev. 1041"},
            follow=True,
        )

        self.assertIn("No Citations Detected", r.content.decode())
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)

    async def test_disambiguated_reporter_variants_redirect_properly(
        self,
    ) -> None:
        """Can we resolve correctly some reporter variants with collisions to slug?"""
        test_pairs = [
            ("Vr.", "vroom"),
            ("V.R.", "vt"),
            ("Black Rep.", "black"),
            ("Black. Rep.", "blackf"),
            ("Cal. App. 2d Supp", "cal-app-2d"),
            ("Cal. App. 2d Supp.", "cal-app-supp-2d"),
            ("CLR", "conn-l-rptr"),
            ("Cl.R.", "cl-ch"),
            ("Dec. Commr. Pat.", "dec-com-pat"),
            ("Dec. Comm'r Pat.", "dec-commr-pat"),
            ("Hayw. & H.", "hayw-hdc"),
            ("Hayw.& H.", "hay-haz"),
            ("Johns.(N.Y.)", "johns-ch"),
            ("Johns.N.Y.", "johns"),
            ("Mt.", "mont"),
            ("mt", "mt"),
            ("Pa.C.", "pa-commw"),
            ("Pac.", "p"),
            ("Sc.", "scam"),
        ]

        for variation, expected_slug in test_pairs:
            with self.subTest(variation=variation):
                r = await self.async_client.get(
                    reverse(
                        "citation_redirector",
                        kwargs={"reporter": variation},
                    ),
                    follow=True,
                )
                if r.redirect_chain:
                    # Get path from the redirection from string to slug reporter
                    path = r.redirect_chain[-1][0]
                else:
                    # No redirect, mt is a variation but matches its slug
                    path = r.asgi_request.path
                expected_path = f"/c/{expected_slug}/"
                self.assertEqual(
                    expected_path,
                    path,
                    msg=f"Expected path: {expected_path} is different from the obtained path: {path}",
                )

    async def test_too_ambiguous_reporter_variations(self) -> None:
        """Some abbreviations are too ambiguous to resolve safely."""
        test_pairs = [
            ("B.R.", "br"),
            ("BR", "br"),
            ("Wash.", "wash"),
            ("WASH", "wash"),
            ("HOW", "how"),
            ("How.", "how"),
            ("OKla.", "okla"),
            ("Okla.", "okla"),
            ("S.C.", "sc"),
        ]

        for variation, expected_slug in test_pairs:
            with self.subTest(variation=variation):
                r = await self.async_client.get(
                    reverse(
                        "citation_redirector",
                        kwargs={"reporter": variation},
                    ),
                    follow=True,
                )
                # Get path from the redirection from string to slug reporter
                path = r.redirect_chain[-1][0] if r.redirect_chain else None

                expected_path = f"/c/{expected_slug}/"
                self.assertEqual(
                    expected_path,
                    path,
                    msg=f"Expected path: {expected_path} is different from the obtained path: {path}",
                )


class ViewRecapDocketTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
        )
        cls.de_1 = DocketEntryFactory(
            docket=cls.docket,
            entry_number=11,
            date_filed=date(2025, 1, 15),
            description="Lorem ipsum description.",
        )
        cls.de_2 = DocketEntryFactory(
            docket=cls.docket,
            entry_number=11,
            date_filed=date(2025, 1, 17),
            description="Entry outside the range.",
        )
        RECAPDocumentFactory(
            docket_entry=cls.de_1,
            pacer_doc_id="005065812111",
            document_number="005065281111",
            document_type=RECAPDocument.PACER_DOCUMENT,
        )
        cls.court_appellate = CourtFactory(id="ca1", jurisdiction="F")
        cls.og_info_appellate = OriginatingCourtInformation.objects.create(
            docket_number="1:23-cv-456"
        )
        cls.docket_appellate = DocketFactory(
            court=cls.court_appellate,
            source=Docket.RECAP,
            appeal_from=cls.court,
            originating_court_information=cls.og_info_appellate,
        )

    async def test_regular_docket_url(self) -> None:
        """Can we load a regular docket sheet?"""
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_pray_and_pay_script_present_for_recap_docket(self) -> None:
        """pray_and_pay.js has to load for a RECAP dockets."""
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIn("pray_and_pay.js", r.content.decode())

    async def test_appellate_docket_with_appeal_from_loads(self) -> None:
        """Regression for #7306: appellate docket loads in async view."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket_appellate.pk, self.docket_appellate.slug],
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_recap_docket_url(self) -> None:
        """Can we redirect to a regular docket URL from a recap/uscourts.* URL?"""
        r = await self.async_client.get(
            reverse(
                "redirect_docket_recap",
                kwargs={
                    "court": self.court.pk,
                    "pacer_case_id": self.docket.pacer_case_id,
                },
            ),
            follow=True,
        )
        self.assertEqual(r.redirect_chain[0][1], HTTPStatus.FOUND)

    async def test_pagination_returns_last_page_if_page_out_of_range(
        self,
    ) -> None:
        """Verify that the Docket view handles out-of-range page requests by returning the last valid page."""
        entries = cast(
            "dict[str, Any]",
            DocketEntriesDataFactory(
                docket_entries=DocketEntryDataFactory.create_batch(50)
            ),
        )
        await add_docket_entries(self.docket, entries["docket_entries"])
        response = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug]),
            {"page": 0},
        )

        self.assertEqual(
            response.context["docket_entries"].number,
            response.context["docket_entries"].paginator.num_pages,
        )

    async def test_recap_docket_entry_filed_filter(self) -> None:
        """Can we properly filter docket entries by date filed?"""
        params = {
            "filed_after": "01/15/2025",
            "filed_before": "01/16/2025",
            "order_by": "asc",
        }
        url = reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        r = await self.async_client.get(url, query_params=params)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIn(self.de_1.description, r.content.decode())
        self.assertNotIn(self.de_2.description, r.content.decode())

    async def test_recap_docket_invalid_entry_filed_filter(self) -> None:
        """Confirm that invalid date values in the docket entry filed filter produce a validation error for users."""
        params = {
            "filed_after": "02/10/2025",
            "filed_before": ".",
            "order_by": "asc",
        }
        url = reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        r = await self.async_client.get(url, query_params=params)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIn(
            "There were errors applying your filters", r.content.decode()
        )


class DocketEntrySourceTest(TestCase):
    """The per-court DocketEntrySource config: which source serves each court and what each source returns."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        cls.scotus_docket = DocketFactory(
            court=cls.scotus_court, source=Docket.SCRAPER
        )
        cls.recap_court = CourtFactory(id="canb", jurisdiction="FB")
        cls.recap_docket = DocketFactory(
            court=cls.recap_court, source=Docket.RECAP
        )

    def test_resolves_scotus_source_for_scotus_court(self) -> None:
        self.assertIs(
            self.scotus_docket.get_entry_source(), docket_entry_sources.SCOTUS
        )

    def test_resolves_recap_source_for_other_courts(self) -> None:
        self.assertIs(
            self.recap_docket.get_entry_source(), docket_entry_sources.RECAP
        )

    def test_every_es_source_court_has_a_display_source(self) -> None:
        """Courts listed by a non-RECAP ES source don't fall back to the RECAP display, and no court is listed by two ES sources."""
        court_ids = [c for s in ALL_ES_SOURCES for c in s.court_ids]
        for court_id in court_ids:
            with self.subTest(court_id=court_id):
                self.assertIsNot(
                    docket_entry_sources.source_for_court_id(court_id),
                    docket_entry_sources.RECAP,
                )
        duplicates = [c for c, n in Counter(court_ids).items() if n > 1]
        self.assertEqual([], duplicates)

    def test_initial_document_buttons_use_one_query_per_source(self) -> None:
        """Each source answers for several dockets with one query."""
        recap_ids, scotus_ids = [], []
        for n in range(3):
            entry = DocketEntryFactory(
                docket=DocketFactory(
                    court=self.recap_court, source=Docket.RECAP
                ),
                entry_number=1,
            )
            RECAPDocumentFactory(
                docket_entry=entry,
                document_number="1",
                document_type=RECAPDocument.PACER_DOCUMENT,
                pacer_doc_id=f"98765{n}",
            )
            recap_ids.append(entry.docket_id)
            document = SCOTUSDocumentFactory(
                docket_entry__docket__court=self.scotus_court,
                attachment_number=1,
                url="https://www.supremecourt.gov/DocketPDF/24/24-1/a.pdf",
            )
            scotus_ids.append(document.docket_entry.docket_id)
        for source, docket_ids in [
            (docket_entry_sources.RECAP, recap_ids),
            (docket_entry_sources.SCOTUS, scotus_ids),
        ]:
            with self.subTest(source=source.component):
                with self.assertNumQueries(1):
                    buttons = source.initial_document_buttons(docket_ids)
                self.assertEqual(set(docket_ids), set(buttons))

    def test_scotus_initial_document_is_first_attachment_of_earliest_entry(
        self,
    ) -> None:
        """The SCOTUS initial document is the first attachment of the earliest entry, linked to our copy when we have it. A docket with no documents gets no button."""
        sample_file = SimpleUploadedFile("scotus_filename.pdf", b"file")
        docket = DocketFactory(court=self.scotus_court)
        # Create the later entry and the second attachment first, so a lower
        # pk can't make them the initial document.
        later_entry = SCOTUSDocketEntryFactory(
            docket=docket,
            sequence_number="2024-02-01.001",
            date_filed=datetime.date(2024, 2, 1),
        )
        SCOTUSDocumentFactory(
            docket_entry=later_entry,
            attachment_number=1,
            filepath_local=sample_file,
        )
        first_entry = SCOTUSDocketEntryFactory(
            docket=docket,
            sequence_number="2024-01-01.001",
            date_filed=datetime.date(2024, 1, 1),
        )
        SCOTUSDocumentFactory(
            docket_entry=first_entry,
            attachment_number=2,
            filepath_local=sample_file,
        )
        initial_document = SCOTUSDocumentFactory(
            docket_entry=first_entry,
            attachment_number=1,
            filepath_local=sample_file,
        )
        empty_docket = DocketFactory(court=self.scotus_court)

        buttons = docket_entry_sources.SCOTUS.initial_document_buttons(
            [docket.pk, empty_docket.pk]
        )

        self.assertEqual(
            {
                docket.pk: docket_entry_sources.InitialDocumentButton(
                    initial_document.get_absolute_url(),
                    None,
                    "Initial Document",
                )
            },
            buttons,
        )

    def test_scotus_source_callables_execute_without_raising(self) -> None:
        entry = SCOTUSDocketEntryFactory(docket=self.scotus_docket)
        document = SCOTUSDocumentFactory(docket_entry=entry)
        source = self.scotus_docket.get_entry_source()
        entries = list(source.entries_queryset(self.scotus_docket))
        self.assertIn(entry, entries)
        documents = list(source.documents_for_entry(entry))
        self.assertIn(document, documents)

    def test_recap_source_callables_execute_without_raising(self) -> None:
        entry = DocketEntryFactory(docket=self.recap_docket)
        document = RECAPDocumentFactory(docket_entry=entry)
        source = self.recap_docket.get_entry_source()
        entries = list(source.entries_queryset(self.recap_docket))
        self.assertIn(entry, entries)
        documents = list(source.documents_for_entry(entry))
        self.assertIn(document, documents)

    def test_scotus_source_document_callables_execute_without_raising(
        self,
    ) -> None:
        entry = SCOTUSDocketEntryFactory(docket=self.scotus_docket)
        document = SCOTUSDocumentFactory(
            docket_entry=entry, attachment_number=None
        )
        source = self.scotus_docket.get_entry_source()
        documents = list(
            source.documents_for_docket_and_number(
                self.scotus_docket.pk, document.document_number
            )
        )
        self.assertIn(document.pk, [d.pk for d in documents])
        rendered = async_to_sync(source.get_document_for_render)(document.pk)
        self.assertEqual(rendered.pk, document.pk)

    def test_recap_source_document_callables_execute_without_raising(
        self,
    ) -> None:
        entry = DocketEntryFactory(docket=self.recap_docket)
        document = RECAPDocumentFactory(docket_entry=entry)
        source = self.recap_docket.get_entry_source()
        documents = list(
            source.documents_for_docket_and_number(
                self.recap_docket.pk, document.document_number
            )
        )
        self.assertIn(document.pk, [d.pk for d in documents])
        rendered = async_to_sync(source.get_document_for_render)(document.pk)
        self.assertEqual(rendered.pk, document.pk)


class DocumentUrlTest(SimpleTestCase):
    def test_builds_main_document_url(self) -> None:
        url = document_url(1, "some-slug", "3", None)
        self.assertEqual(url, "/docket/1/3/some-slug/")

    def test_builds_attachment_url(self) -> None:
        url = document_url(1, "some-slug", "3", 2)
        self.assertEqual(url, "/docket/1/3/2/some-slug/")


class DocumentSearchButtonTest(SimpleTestCase):
    """Does each source's "Search this PDF" button query the index field that holds its documents' ids?"""

    def test_button_queries_the_source_id_field(self) -> None:
        """Do RECAP documents keep the integer id query, while SCOTUS and Texas documents use their prefixed uid, since the id field only holds RECAP pks?"""
        rd = SimpleNamespace(
            pk=7,
            is_available=True,
            file_extension=".pdf",
            has_valid_pdf=True,
            extractable_extensions=TexasDocument.extractable_extensions,
            docket_entry=SimpleNamespace(docket=SimpleNamespace(pk=3)),
        )
        cases = (
            (docket_entry_sources.RECAP, "id%3A7"),
            (docket_entry_sources.SCOTUS, "uid%3Ascotus_7"),
            (docket_entry_sources.TEXAS, "uid%3Atexas_7"),
        )
        for source, query in cases:
            with self.subTest(component=source.component):
                html = render_to_string(
                    "includes/document_search_button/index.html",
                    {"docket_source": source, "rd": rd},
                )
                self.assertIn(f'href="/?type=r&amp;q={query}"', html)
                self.assertIn('href="/?type=r&amp;q=docket_id%3A3"', html)


class DocketSourceComponentTest(SimpleTestCase):
    """Every DocketEntrySource needs a file in each per-source component folder of both template stacks, or the dispatch (c-component on the cotton side, {% include %} on the legacy side) only fails at render time."""

    FOLDERS = {
        "cotton": (
            "docket_source_button",
            "docket_source_attribution",
            "document_source_link",
        ),
        "includes": (
            "docket_source_button",
            "docket_source_attribution",
            "document_source_link",
            "docket_empty_cta",
            "docket_source_li",
            "document_download_button",
            "document_unavailable_message",
            "document_heading",
            "document_search_button",
            "document_embed",
        ),
    }

    def test_every_source_resolves_its_components(self) -> None:
        sources = {
            docket_entry_sources.RECAP,
            *docket_entry_sources.BY_COURT_ID.values(),
        }
        for prefix, folders in self.FOLDERS.items():
            for source, folder in product(sources, folders):
                path = f"{prefix}/{folder}/{source.component}.html"
                with self.subTest(path=path):
                    try:
                        get_template(path)
                    except TemplateDoesNotExist:
                        self.fail(
                            f"Source component {source.component!r} has no "
                            f"{path}. A component needs a file in each of "
                            f"{', '.join(folders)} under {prefix}/."
                        )


class DocketSourceEmptyMessageTest(SimpleTestCase):
    """Every DocketEntrySource must write its empty-state sentence.

    The field is required, but an empty string would still render a blank
    paragraph.
    """

    def test_every_source_has_an_empty_message(self) -> None:
        sources = {
            docket_entry_sources.RECAP,
            *docket_entry_sources.BY_COURT_ID.values(),
        }
        for source in sources:
            with self.subTest(component=source.component):
                self.assertTrue(source.empty_message.strip())


@override_settings(WAFFLE_CACHE_PREFIX="test_is_source_hidden_waffle")
class IsSourceHiddenTest(TestCase):
    """Does is_source_hidden hide a source only while its own flag is off?"""

    def setUp(self) -> None:
        """Build an anonymous request to check each source's flag against."""
        self.request = RequestFactory().get("/")
        self.request.user = AnonymousUser()

    def test_source_without_flag_is_never_hidden(self) -> None:
        """Is a source with no launch_flag, like RECAP, always shown?"""
        self.assertIsNone(docket_entry_sources.RECAP.launch_flag)
        self.assertFalse(
            async_to_sync(is_source_hidden)(
                self.request, docket_entry_sources.RECAP
            )
        )

    def test_source_with_flag_follows_the_flag(self) -> None:
        """Is SCOTUS hidden while scotus_docket_page is off and shown once it's on?"""
        for active in (False, True):
            with (
                self.subTest(flag_active=active),
                override_flag("scotus_docket_page", active=active),
            ):
                self.assertEqual(
                    async_to_sync(is_source_hidden)(
                        self.request, docket_entry_sources.SCOTUS
                    ),
                    not active,
                )


class TexasDocketUrlTest(SimpleTestCase):
    """Does Docket.texas_docket_url build the case page on TAMES for every TAMES court, and nothing for anything else?"""

    def test_texas_docket_url(self) -> None:
        """Is each court mapped to its TAMES court code, and is the URL left empty when it can't be built?"""
        base = "https://search.txcourts.gov/Case.aspx"
        cases = [
            ("tex", "26-0999", f"{base}?cn=26-0999&coa=cossup"),
            ("texcrimapp", "PD-0123-26", f"{base}?cn=PD-0123-26&coa=coscca"),
            (
                "txctapp3",
                "03-24-00123-CV",
                f"{base}?cn=03-24-00123-CV&coa=coa03",
            ),
            (
                "txctapp15",
                "15-25-00001-CV",
                f"{base}?cn=15-25-00001-CV&coa=coa15",
            ),
            ("tex", "", ""),
            ("scotus", "26-101", ""),
        ]
        for court_id, docket_number, expected in cases:
            with self.subTest(court_id=court_id, docket_number=docket_number):
                docket = Docket(court_id=court_id, docket_number=docket_number)
                self.assertEqual(docket.texas_docket_url, expected)


class TexasDocumentModelTest(TestCase):
    """Does TexasDocument know its page URL and what kind of file it stores?"""

    def test_get_absolute_url_is_keyed_by_media_id(self) -> None:
        """Is the page URL the main document route with the media_id in place of a document number?"""
        docket = DocketFactory(court=CourtFactory(id="tex"))
        document = TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(docket=docket)
        )
        self.assertEqual(
            document.get_absolute_url(),
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": docket.pk,
                    "doc_num": str(document.media_id),
                    "slug": docket.slug,
                },
            ),
        )

    def test_get_absolute_url_is_empty_without_media_id(self) -> None:
        """Does a document without a media_id, like a placeholder, get an empty URL instead of one keyed by "None"?"""
        entry = TexasDocketEntryFactory(
            docket=DocketFactory(court=CourtFactory(id="tex"))
        )
        document = TexasDocument(docket_entry=entry, media_id=None)
        self.assertEqual(document.get_absolute_url(), "")

    def test_has_valid_pdf_only_for_stored_pdfs(self) -> None:
        """Is a document a valid PDF only when its stored file is a PDF, whatever the extension's case?"""
        cases = [
            ("texas/brief.pdf", True, ".pdf", True),
            ("texas/brief.PDF", True, ".pdf", True),
            ("texas/argument.mp3", True, ".mp3", False),
            ("texas/order.wpd", True, ".wpd", False),
            ("", False, "", False),
        ]
        for path, available, extension, valid_pdf in cases:
            with self.subTest(path=path):
                document = TexasDocument(filepath_local=path)
                self.assertEqual(document.is_available, available)
                self.assertEqual(document.file_extension, extension)
                self.assertEqual(document.has_valid_pdf, valid_pdf)


class TexasDocumentLookupTest(TestCase):
    """Does the Texas source find a document page's document by media_id, and name and cite it without numbers?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Texas docket with one document, and a second docket of the same court."""
        cls.court = CourtFactory(id="tex", jurisdiction="S")
        cls.docket = DocketFactory(
            court=cls.court,
            case_name="Smith v. Texas",
            docket_number="26-0999",
        )
        cls.entry = TexasDocketEntryFactory(
            docket=cls.docket,
            date_filed=date(2026, 10, 1),
            sequence_number="2026-10-01.001",
        )
        cls.document = TexasDocumentFactory(
            docket_entry=cls.entry, description="Brief"
        )
        cls.document.refresh_from_db()
        cls.other_docket = DocketFactory(court=cls.court)

    def lookup(self, docket_id: int, doc_num: str) -> list[TexasDocument]:
        """Return the rows the document page would read for this URL."""
        return list(
            docket_entry_sources.TEXAS.documents_for_docket_and_number(
                docket_id, doc_num
            ).order_by("pk")
        )

    def test_finds_the_document_by_its_canonical_media_id(self) -> None:
        """Is the document found by its media_id, with no attachment number, as the page's main document route expects?"""
        rows = self.lookup(self.docket.pk, str(self.document.media_id))
        self.assertEqual(rows, [self.document])
        self.assertIsNone(rows[0].attachment_number)

    def test_other_spellings_and_dockets_find_nothing(self) -> None:
        """Do a malformed UUID, other spellings of the right one and the right one on another docket all find nothing, so the page answers 404?"""
        media_id = str(self.document.media_id)
        cases = {
            "not a uuid": (self.docket.pk, "1"),
            "uppercase": (self.docket.pk, media_id.upper()),
            "no hyphens": (self.docket.pk, media_id.replace("-", "")),
            "braces": (self.docket.pk, f"{{{media_id}}}"),
            "other docket": (self.other_docket.pk, media_id),
        }
        for name, (docket_id, doc_num) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.lookup(docket_id, doc_num), [])

    def test_a_media_id_shared_by_two_entries_returns_the_newest_row(
        self,
    ) -> None:
        """When two entries of a docket hold the same media_id, is only the newest row returned, in one query, so the page shows its latest entry and file?"""
        duplicate = TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(
                docket=self.docket, sequence_number="2026-10-02.001"
            ),
            media_id=self.document.media_id,
        )
        with self.assertNumQueries(1):
            rows = self.lookup(self.docket.pk, str(self.document.media_id))
        self.assertEqual(rows, [duplicate])

    def test_title_refers_to_the_document_without_a_number(self) -> None:
        """Does the page title call it "Document" rather than a number TAMES doesn't have?"""
        self.assertEqual(
            make_rd_title(self.document, docket_entry_sources.TEXAS),
            "Brief – Document in Smith v. Texas "
            f"({self.court.citation_string}, 26-0999)",
        )

    def test_format_label_follows_the_stored_file(self) -> None:
        """Is the format named after the stored file, and "File" when there's none?"""
        cases = [
            ("texas/brief.pdf", "PDF"),
            ("texas/argument.mp3", "MP3"),
            ("", "File"),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(
                    docket_entry_sources.TEXAS.document_format_label(
                        TexasDocument(filepath_local=path)
                    ),
                    expected,
                )

    def test_citation_has_a_date_but_no_entry_number(self) -> None:
        """Is a Texas entry cited with its filing date and no ECF number, while RECAP entries keep theirs?"""
        recap_entry = DocketEntryFactory(
            docket=DocketFactory(
                court=self.court,
                case_name="Doe v. Roe",
                docket_number="1:26-cv-1",
            ),
            date_filed=date(2026, 10, 1),
            entry_number=7,
        )
        court = self.court.citation_string
        cases = [
            (self.entry, f"Smith v. Texas, 26-0999, ({court} Oct 01, 2026)"),
            (
                recap_entry,
                f"Doe v. Roe, 1:26-cv-1, ({court} Oct 01, 2026) ECF No. 7",
            ),
        ]
        for entry, expected in cases:
            with self.subTest(entry=type(entry).__name__):
                self.assertEqual(build_citation_string(entry), expected)


class TexasEntryDisplayTextTest(SimpleTestCase):
    """Does the Texas source build each entry's text from its TAMES fields, one per line, escaped?"""

    def test_display_text(self) -> None:
        """Are the type, description, disposition and remarks each on their own line, with empty ones left out and scraped markup escaped?"""
        cases = [
            (
                "every field",
                TexasDocketEntry(
                    entry_type="Brief filed",
                    description="Brief on the merits",
                    disposition="Granted",
                    remarks="Oral argument set",
                ),
                "Brief filed<br>Brief on the merits<br>Disposition: Granted"
                "<br>Remarks: Oral argument set",
            ),
            (
                "only the type",
                TexasDocketEntry(entry_type="Motion filed"),
                "Motion filed",
            ),
            (
                "scraped markup",
                TexasDocketEntry(
                    entry_type="<b>Notice</b>", disposition="<i>Denied</i>"
                ),
                "&lt;b&gt;Notice&lt;/b&gt;<br>Disposition: "
                "&lt;i&gt;Denied&lt;/i&gt;",
            ),
        ]
        for name, entry, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    docket_entry_sources.TEXAS.entry_display_text(entry),
                    expected,
                )

    def test_display_lines_are_shared_as_plain_text(self) -> None:
        """Does display_lines, which the alert emails also render, list the same lines unescaped, leaving escaping to each caller?"""
        entry = TexasDocketEntry(
            entry_type="<b>Notice</b>",
            description="",
            disposition="Denied",
            remarks="Oral argument set",
        )
        self.assertEqual(
            entry.display_lines,
            [
                "<b>Notice</b>",
                "Disposition: Denied",
                "Remarks: Oral argument set",
            ],
        )


class TrialCourtMetadataTest(TestCase):
    """Does the Texas source build a Trial Court Information section from a docket's TrialCourtData?"""

    def test_every_field(self) -> None:
        """Are all the trial court fields listed in order, with the judge linked to their page?"""
        trial_court = TrialCourtDataFactory(
            court=CourtFactory(short_name="Travis County District Court"),
            docket_number_trial="D-1-GN-24-001234",
            county="Travis",
            reporter="Ann Smith",
            date_filed=date(2024, 3, 1),
            punishment="Five years",
        )
        items = build_trial_court_metadata(trial_court)
        self.assertEqual(
            [(item["label"], item["value"]) for item in items],
            [
                ("Court", "Travis County District Court"),
                ("Docket Number", "D-1-GN-24-001234"),
                ("County", "Travis"),
                ("Judge", trial_court.judge.name_full),
                ("Court Reporter", "Ann Smith"),
                ("Date Filed", "March 1, 2024"),
                ("Punishment", "Five years"),
            ],
        )
        self.assertEqual(items[3]["url"], trial_court.judge.get_absolute_url())

    def test_falls_back_to_scraped_names(self) -> None:
        """Without a matched court or judge, are the names from the source shown, with no link for the judge?"""
        trial_court = TrialCourtDataFactory(
            court=None,
            court_name="261st District Court",
            judge=None,
            judge_str="Jane Roe",
        )
        items = {
            item["label"]: item
            for item in build_trial_court_metadata(trial_court)
        }
        self.assertEqual(items["Court"]["value"], "261st District Court")
        self.assertEqual(items["Judge"]["value"], "Jane Roe")
        self.assertNotIn("url", items["Judge"])

    def test_no_trial_court_data(self) -> None:
        """Is there nothing to show for a docket without trial court data?"""
        self.assertEqual(build_trial_court_metadata(None), [])

    def test_sections_load_in_two_queries(self) -> None:
        """Does the Texas source load the trial court and every case transfer, with their courts, judge and dockets, in two queries?"""
        trial_court = TrialCourtDataFactory()
        docket = trial_court.docket
        for _ in range(3):
            CaseTransferFactory(destination_docket=docket)
        with CaptureQueriesContext(connection) as queries:
            sections = docket_entry_sources.TEXAS.metadata_sections(docket)
        self.assertEqual(len(queries), 2)
        # The joined court and judge rows bring only the columns shown.
        sql = queries[0]["sql"]
        self.assertNotIn('"search_court"."notes"', sql)
        self.assertNotIn('"people_db_person"."date_dob"', sql)
        self.assertEqual(
            [section["title"] for section in sections],
            [
                "Originating Court Information",
                "Trial Court Information",
                "Case Transfers",
            ],
        )
        self.assertEqual(len(sections[1]["items"]), 7)
        self.assertEqual(len(sections[2]["items"]), 3)


class CaseTransferMetadataTest(TestCase):
    """Does the case transfers section list every transfer of a docket from that docket's point of view?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the docket whose transfers are listed, and a court of appeals docket on the other end."""
        cls.docket = DocketFactory(docket_number="26-0999")
        cls.coa = CourtFactory(short_name="Tex. App. - Houston [1st Dist.]")
        cls.coa_docket = DocketFactory(
            court=cls.coa, docket_number="01-24-00123-CV"
        )

    def items_for(self) -> list[MetadataItem]:
        """Build the section the docket's page would show."""
        return build_case_transfer_metadata(
            self.docket,
            CaseTransfer.objects.filter(
                Q(origin_docket=self.docket)
                | Q(destination_docket=self.docket)
            ),
        )

    def test_appeal_from_a_docket_we_have_links_to_it(self) -> None:
        """Does an appeal into the docket name the lower court and its date, and link its docket number to that docket's page?"""
        CaseTransferFactory(
            origin_court=self.coa,
            origin_docket=self.coa_docket,
            destination_docket=self.docket,
            transfer_date=date(2026, 1, 5),
            transfer_type=CaseTransfer.APPEAL,
        )
        [item] = self.items_for()
        self.assertEqual(item["label"], "Appealed From")
        self.assertEqual(
            item["value"], "Tex. App. - Houston [1st Dist.], Jan. 5, 2026"
        )
        self.assertEqual(item["suffix_text"], "01-24-00123-CV")
        self.assertEqual(
            item["suffix_url"], self.coa_docket.get_absolute_url()
        )

    def test_transfer_without_the_other_docket_has_no_link(self) -> None:
        """When the other court's docket isn't in CourtListener, is its docket number shown without a link?"""
        CaseTransferFactory(
            origin_court=self.coa,
            origin_docket=None,
            origin_docket_number="01-24-00999-CV",
            destination_docket=self.docket,
            transfer_type=CaseTransfer.WORKLOAD,
        )
        [item] = self.items_for()
        self.assertEqual(item["label"], "Transferred From")
        self.assertEqual(item["suffix_text"], "01-24-00999-CV")
        self.assertNotIn("suffix_url", item)

    def test_arrivals_come_before_departures_in_date_order(self) -> None:
        """Are transfers into the docket listed first, then the ones out of it, each by date, with labels for their direction?"""
        later_court = CourtFactory(short_name="Later Court")
        CaseTransferFactory(
            origin_docket=self.docket,
            destination_court=later_court,
            transfer_date=date(2026, 3, 1),
            transfer_type=CaseTransfer.MERGE,
        )
        CaseTransferFactory(
            origin_court=self.coa,
            destination_docket=self.docket,
            transfer_date=date(2026, 2, 1),
            transfer_type=CaseTransfer.JURISDICTION,
        )
        CaseTransferFactory(
            origin_court=self.coa,
            destination_docket=self.docket,
            transfer_date=date(2026, 1, 1),
            transfer_type=CaseTransfer.APPEAL,
        )
        self.assertEqual(
            [item["label"] for item in self.items_for()],
            ["Appealed From", "Transferred From", "Merged Into"],
        )

    def test_no_transfers(self) -> None:
        """Is the section empty for a docket that was never transferred?"""
        self.assertEqual(self.items_for(), [])


class TexasDocketEntrySourceTest(TestCase):
    """Is every TAMES court served by the Texas source, and does that source load a page of entries in a fixed number of queries?"""

    def test_every_tames_court_uses_the_texas_source(self) -> None:
        """Do the Supreme Court, the Court of Criminal Appeals and the fifteen Courts of Appeals all map to TEXAS?"""
        self.assertEqual(len(TAMES_COURT_IDS), 17)
        for court_id in TAMES_COURT_IDS:
            with self.subTest(court_id=court_id):
                self.assertIs(
                    docket_entry_sources.source_for_court_id(court_id),
                    docket_entry_sources.TEXAS,
                )

    def test_download_label_follows_the_stored_format(self) -> None:
        """Is a Texas file's download button named after its stored format, since TAMES also serves HTML, WordPerfect and MP3 files, while RECAP keeps "Download PDF"?"""
        cases = [
            ("recap/texas.pdf", "Download PDF"),
            ("recap/texas.mp3", "Download MP3"),
            ("recap/texas.wpd", "Download WPD"),
            ("recap/texas", "Download File"),
        ]
        for path, label in cases:
            with self.subTest(path=path):
                document = TexasDocument(filepath_local=path)
                self.assertEqual(
                    docket_entry_sources.TEXAS.document_download_label(
                        document
                    ),
                    label,
                )
        self.assertEqual(
            docket_entry_sources.RECAP.document_download_label(
                RECAPDocument(filepath_local="recap/doc.pdf")
            ),
            "Download PDF",
        )

    def test_entries_and_documents_load_in_two_queries(self) -> None:
        """Do the docket page's entries and their documents, links included, take two queries, however many entries there are?"""
        docket = DocketFactory(court=CourtFactory(id="tex"))
        for n in (1, 2, 3):
            TexasDocumentFactory(
                docket_entry=TexasDocketEntryFactory(
                    docket=docket, sequence_number=f"2026-10-0{n}.001"
                ),
                filepath_local=f"texas/{n}.pdf",
            )
        source = docket_entry_sources.TEXAS
        with self.assertNumQueries(2):
            documents = [
                document
                for entry in source.entries_queryset(docket)
                for document in source.documents_for_entry(entry)
            ]
            for document in documents:
                attach_display_fields(source, document)
        self.assertEqual(len(documents), 3)
        self.assertTrue(all(document.detail_url for document in documents))

    def test_entry_documents_follow_the_attachments_menu_order(self) -> None:
        """Does the docket page list an entry's documents by pk, the order of the document page's attachments menu, even after one of them is updated?"""
        entry = TexasDocketEntryFactory(
            docket=DocketFactory(court=CourtFactory(id="tex"))
        )
        first, second, third = (
            TexasDocumentFactory(docket_entry=entry) for _ in range(3)
        )
        # A changed media_id is written as a new row version, which an
        # unordered query returns last.
        first.media_id = uuid.uuid4()
        first.save()
        source = docket_entry_sources.TEXAS
        [listed_entry] = source.entries_queryset(entry.docket)
        self.assertEqual(
            [d.pk for d in source.documents_for_entry(listed_entry)],
            [first.pk, second.pk, third.pk],
        )

    def test_texas_document_detail_urls_are_internal(self) -> None:
        """Does a document link to its own CourtListener page once we have its file, and to no page before?"""
        entry = TexasDocketEntryFactory(
            docket=DocketFactory(court=CourtFactory(id="tex"))
        )
        with_file = TexasDocumentFactory(
            docket_entry=entry, filepath_local="texas/brief.pdf"
        )
        without_file = TexasDocumentFactory(docket_entry=entry)
        self.assertEqual(
            _texas_document_detail_url(with_file), with_file.get_absolute_url()
        )
        self.assertIsNone(_texas_document_detail_url(without_file))

    def test_entries_reuse_their_docket(self) -> None:
        """Do the entries come with their docket already loaded, so reading entry.docket, as the RSS feed does for each item, takes no extra query?"""
        docket = DocketFactory(court=CourtFactory(id="tex"))
        for n in (1, 2, 3):
            TexasDocketEntryFactory(
                docket=docket, sequence_number=f"2026-10-0{n}.001"
            )
        entries = list(
            docket_entry_sources.TEXAS.entries_queryset(
                docket
            ).prefetch_related(None)
        )
        with self.assertNumQueries(0):
            urls = {entry.docket.get_absolute_url() for entry in entries}
        self.assertEqual(urls, {docket.get_absolute_url()})

    def test_initial_document_buttons_prefer_our_page(self) -> None:
        """Does the initial-document button point at the first document of the earliest entry, on its CourtListener page when we have the file and on TAMES otherwise, in one query for every docket?"""
        court = CourtFactory(id="tex")
        docket = DocketFactory(court=court)
        later = TexasDocketEntryFactory(
            docket=docket, sequence_number="2026-10-02.001"
        )
        earliest = TexasDocketEntryFactory(
            docket=docket, sequence_number="2026-10-01.001"
        )
        TexasDocumentFactory(docket_entry=later, url="https://example.com/b")
        TexasDocumentFactory(
            docket_entry=earliest, url="https://example.com/a"
        )
        stored = TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(
                docket=DocketFactory(court=court)
            ),
            filepath_local="texas/petition.pdf",
            url="https://example.com/c",
        )
        stored_docket_id = stored.docket_entry.docket_id
        with self.assertNumQueries(1):
            buttons = docket_entry_sources.TEXAS.initial_document_buttons(
                [docket.pk, stored_docket_id]
            )
        self.assertEqual(
            buttons,
            {
                docket.pk: docket_entry_sources.InitialDocumentButton(
                    None, "https://example.com/a", "Initial Document"
                ),
                stored_docket_id: docket_entry_sources.InitialDocumentButton(
                    stored.get_absolute_url(), None, "Initial Document"
                ),
            },
        )


def clear_docket_feed_cache(docket: Docket) -> None:
    """Delete the cached response of the docket's feed.

    The feed view is cached by URL path (cache_page_ignore_params, keyed on
    md5(url_path)), and dockets in other test classes or parallel workers
    can get the same id, so a stale response would leak between tests.
    Only this key is deleted: deleting everything would wipe a parallel
    worker's unrelated entry, since they share one Redis.
    """
    url_path = reverse("docket_feed", kwargs={"docket_id": docket.id})
    hash_key = md5(url_path.encode("ascii"), usedforsecurity=False)
    caches["default"].delete(
        f"custom.views.decorator.cache:{hash_key.hexdigest()}"
    )


@override_settings(WAFFLE_CACHE_PREFIX="test_texas_docket_page_waffle")
class TexasDocketPageTest(TestCase):
    """Does a Texas docket stay hidden behind texas_docket_page, and once the flag is on, render its entries and TAMES links in both stacks?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Texas Supreme Court docket with one entry and document, trial court data and an appeal from a court of appeals."""
        cls.docket = DocketFactory(
            court=CourtFactory(id="tex", jurisdiction="S"),
            docket_number="26-0999",
        )
        cls.document = TexasDocumentFactory(
            docket_entry=TexasDocketEntryFactory(
                docket=cls.docket,
                sequence_number="2026-10-01.001",
                entry_type="Petition for Review filed",
                description="Petition for review",
                disposition="Granted",
                # Scraped text must never reach the page unescaped.
                remarks="<script>alert(1)</script>",
            ),
            url="https://search.txcourts.gov/SearchMedia.aspx?MediaID=1",
        )
        TrialCourtDataFactory(
            docket=cls.docket,
            court=None,
            court_name="261st District Court",
            county="Travis",
        )
        cls.coa_docket = DocketFactory(
            court=CourtFactory(
                id="txctapp3",
                jurisdiction="SA",
                short_name="Tex. App. - Austin",
            ),
            docket_number="03-25-00042-CV",
        )
        CaseTransferFactory(
            origin_court=cls.coa_docket.court,
            origin_docket=cls.coa_docket,
            destination_court=cls.docket.court,
            destination_docket=cls.docket,
            transfer_type=CaseTransfer.APPEAL,
        )
        cls.url = reverse("view_docket", args=[cls.docket.pk, cls.docket.slug])

    def test_case_transfers_section_in_both_stacks(self) -> None:
        """Does each stack show the Case Transfers section, linking the lower court's docket number to its page?"""
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("Case Transfers", content)
                self.assertIn("Tex. App. - Austin", content)
                self.assertIn(self.coa_docket.get_absolute_url(), content)
                self.assertIn("03-25-00042-CV", content)

    def test_appeal_from_a_court_of_appeals_shows_in_both_sections(
        self,
    ) -> None:
        """On a Supreme Court docket appealed from a court of appeals, does each stack list the appeal under both Originating Court Information and Case Transfers, and show that court's justice under their own label rather than as the trial judge?"""
        self.docket.appeal_from = self.coa_docket.court
        self.docket.originating_court_information = (
            OriginatingCourtInformation.objects.create(
                docket_number="03-25-00042-CV",
                assigned_to_str="Darlene Byrne",
            )
        )
        self.docket.save()
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertEqual(content.count("Appealed From"), 2)
                self.assertIn("Court of Appeals Justice", content)
                self.assertIn("Darlene Byrne", content)
                self.assertNotIn("Trial Judge", content)

    def test_sections_order_in_both_stacks(self) -> None:
        """Does each stack show Originating Court Information first, then Trial Court Information, then Case Transfers, so the section that can grow to any length comes last?"""
        self.docket.appeal_from = self.coa_docket.court
        self.docket.originating_court_information = (
            OriginatingCourtInformation.objects.create(
                docket_number="03-25-00042-CV"
            )
        )
        self.docket.save()
        titles = (
            "Originating Court Information",
            "Trial Court Information",
            "Case Transfers",
        )
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                for title in titles:
                    self.assertEqual(content.count(title), 1, title)
                positions = [content.index(title) for title in titles]
                self.assertEqual(positions, sorted(positions))

    def test_appeal_from_a_trial_court_keeps_the_trial_judge(self) -> None:
        """When the appeal comes straight from a trial court, as death penalty cases do, does each stack keep the common section, with the judge as the trial judge?"""
        trial_court = CourtFactory(
            id="texdistct262", jurisdiction="ST", short_name="Tex. Dist. Ct."
        )
        CaseTransferFactory(
            origin_court=trial_court,
            origin_docket=None,
            origin_docket_number="D-1-DC-25-000042",
            destination_court=self.docket.court,
            destination_docket=self.docket,
            transfer_type=CaseTransfer.APPEAL,
        )
        self.docket.appeal_from = trial_court
        self.docket.originating_court_information = (
            OriginatingCourtInformation.objects.create(
                docket_number="D-1-DC-25-000042",
                assigned_to_str="Karen Sage",
            )
        )
        self.docket.save()
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("Trial Judge", content)
                self.assertIn("Karen Sage", content)
                self.assertNotIn("Court of Appeals Justice", content)

    def test_trial_court_section_in_both_stacks(self) -> None:
        """Does each stack show the Trial Court Information section with the docket's trial court data?"""
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("Trial Court Information", content)
                self.assertIn("261st District Court", content)
                self.assertIn("Travis", content)

    def test_entry_shows_type_disposition_and_escaped_remarks(self) -> None:
        """Does each stack show the entry's type and disposition, and escape scraped remarks even where the legacy stack renders the text unescaped?"""
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("Petition for Review filed", content)
                self.assertIn("Disposition: Granted", content)
                self.assertIn(
                    "Remarks: &lt;script&gt;alert(1)&lt;/script&gt;", content
                )
                self.assertNotIn("<script>alert(1)</script>", content)

    def test_document_urls_return_404(self) -> None:
        """Texas document pages are keyed by media_id: does a numbered document or attachment URL on a Texas docket answer 404 rather than fail?"""
        urls = [
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": "1",
                    "slug": self.docket.slug,
                },
            ),
            reverse(
                "view_recap_attachment",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": "1",
                    "att_num": 1,
                    "slug": self.docket.slug,
                },
            ),
        ]
        with override_flag("texas_docket_page", active=True):
            for url in urls:
                with self.subTest(url=url):
                    r = self.client.get(url)
                    self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_entry_row_links_to_the_document_page(self) -> None:
        """Does each stack link a document we have the file of to its CourtListener page?"""
        TexasDocument.objects.filter(pk=self.document.pk).update(
            filepath_local="texas/petition.pdf"
        )
        document_url = TexasDocument.objects.get(
            pk=self.document.pk
        ).get_absolute_url()
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn(f'href="{document_url}"', content)

    def test_document_description_is_escaped(self) -> None:
        """Does each stack escape a scraped document description, even where the legacy stack renders descriptions unescaped?"""
        TexasDocumentFactory(
            docket_entry=self.document.docket_entry,
            description="<img src=x onerror=alert(1)>",
            url="https://search.txcourts.gov/SearchMedia.aspx?MediaID=2",
        )
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("&lt;img src=x onerror=alert(1)&gt;", content)
                self.assertNotIn("<img src=x onerror=alert(1)>", content)

    def test_docket_returns_404_while_flag_is_off(self) -> None:
        """Is the page a 404, like SCOTUS before its launch, while texas_docket_page is off?"""
        with override_flag("texas_docket_page", active=False):
            r = self.client.get(self.url)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_docket_renders_entries_and_tames_links(self) -> None:
        """With the flag on, does each stack list the entry, link the docket and the document to TAMES and the attribution to our Texas coverage page, and leave out the PACER-only controls?"""
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                r = self.client.get(self.url)
                self.assertEqual(r.status_code, HTTPStatus.OK)
                content = r.content.decode()
                self.assertIn("Petition for review", content)
                self.assertIn("View on TAMES", content)
                self.assertIn(
                    "https://search.txcourts.gov/Case.aspx?cn=26-0999&amp;coa=cossup",
                    content,
                )
                self.assertIn(
                    "https://search.txcourts.gov/SearchMedia.aspx?MediaID=1",
                    content,
                )
                self.assertIn(settings.WIKI_COVERAGE_TEXAS_URL, content)
                self.assertNotIn('name="entry_gte"', content)
                self.assertNotIn("Buy on PACER", content)

    def test_alerts_menu_and_search_box_show_in_both_stacks(self) -> None:
        """Does each stack show the alerts menu and "Search this docket" on a Texas docket, as for RECAP and SCOTUS? The page stays behind texas_docket_page until both work."""
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("Get Alerts", content)
                self.assertIn("Share Alert Link", content)
                self.assertIn('placeholder="Search this docket"', content)

    def test_download_button_names_the_stored_format(self) -> None:
        """Does each stack label a stored MP3 "Download MP3" rather than promise a PDF?"""
        TexasDocument.objects.filter(pk=self.document.pk).update(
            filepath_local="recap/gov.uscourts.tex.1.mp3"
        )
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("texas_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                content = self.client.get(self.url).content.decode()
                self.assertIn("Download MP3", content)
                self.assertNotIn("Download PDF", content)

    def test_docket_feed_lists_entries_without_numbers(self) -> None:
        """Does the docket feed list Texas entries, which have no entry number, as "Entry from <date>" rather than RECAP's "Minute entry", with the text the docket page shows, linking each to its row on the page?"""
        TexasDocketEntry.objects.filter(
            pk=self.document.docket_entry_id
        ).update(date_filed=date(2026, 10, 1))
        clear_docket_feed_cache(self.docket)
        r = self.client.get(reverse("docket_feed", args=[self.docket.pk]))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        content = r.content.decode()
        self.assertIn("Entry from 2026-10-01", content)
        self.assertNotIn("Minute entry", content)
        self.assertIn(
            f"#minute-entry-{self.document.docket_entry_id}", content
        )
        # The entry's type and disposition aren't in its description field.
        self.assertIn("Petition for Review filed", content)
        self.assertIn("Disposition: Granted", content)
        self.assertNotIn("<script>alert(1)</script>", content)


def florida_entry(docket: Docket, **kwargs: Any) -> FloridaDocketEntry:
    """Create a Florida entry on the docket, submitted by a party with no attorneys.

    FloridaDocketEntryFactory otherwise gives each entry a party with an
    attorney organization, and AttorneyOrganizationFactory leaves the unique
    lookup_key empty, so a second organization fails to save.
    """
    return FloridaDocketEntryFactory(
        docket=docket,
        submitted_by=Party.objects.create(name=fake.name()),
        **kwargs,
    )


def florida_time(*args: int) -> datetime.datetime:
    """Build a UTC timestamp, the way ACIS gives and FloridaDocketEntry stores filing times."""
    return datetime.datetime(*args, tzinfo=datetime.UTC)


class FloridaDocketUrlTest(SimpleTestCase):
    """Does Docket.florida_docket_url build the case page on ACIS for every ACIS court, and nothing for anything else?"""

    CASE_UUID = "0f441d64-1d3c-45ed-a587-02a55dcbb577"

    def test_florida_docket_url(self) -> None:
        """Is each court mapped to its ACIS court UUID, and is the URL left empty when it can't be built?"""
        base = "https://acis.flcourts.gov/portal/court"
        cases = [
            (
                "fla",
                self.CASE_UUID,
                f"{base}/68f021c4-6a44-4735-9a76-5360b2e8af13"
                f"/case/{self.CASE_UUID}",
            ),
            (
                "fladistctapp1",
                self.CASE_UUID,
                f"{base}/b82b30d5-bd3c-46d7-9451-1cb05e470873"
                f"/case/{self.CASE_UUID}",
            ),
            (
                "fladistctapp6",
                self.CASE_UUID,
                f"{base}/082fc14d-02f3-4240-a353-241b8c0d9a8f"
                f"/case/{self.CASE_UUID}",
            ),
            ("fla", None, ""),
            ("fla", "", ""),
            # Anything but a UUID must stay out of the URL path.
            ("fla", "../../evil", ""),
            # The aggregate court of the district courts has no ACIS UUID.
            ("fladistctapp", self.CASE_UUID, ""),
            ("tex", self.CASE_UUID, ""),
        ]
        for court_id, pacer_case_id, expected in cases:
            with self.subTest(court_id=court_id, pacer_case_id=pacer_case_id):
                docket = Docket(court_id=court_id, pacer_case_id=pacer_case_id)
                self.assertEqual(docket.florida_docket_url, expected)


class FloridaEntryDisplayTextTest(SimpleTestCase):
    """Does the Florida source build each entry's text from its ACIS fields, one per line, escaped?"""

    def test_display_text(self) -> None:
        """Are the name, description, status and party each on their own line, with repeated or empty ones left out and scraped markup escaped?"""
        cases = [
            (
                "description repeats the subtype",
                FloridaDocketEntry(
                    entry_name="Order - Order to Show Cause",
                    description="Order to Show Cause",
                    status=FloridaDocketEntry.STATUS_DOCKETED,
                ),
                "Order - Order to Show Cause",
            ),
            (
                "description of its own",
                FloridaDocketEntry(
                    entry_name="Notice - Notice",
                    description="Notice & pending matters",
                ),
                "Notice - Notice<br>Notice &amp; pending matters",
            ),
            (
                "description over several lines",
                FloridaDocketEntry(
                    entry_name="Disposition by Opinion - Dismissed",
                    description="Dismissed\r\n415 So. 3d 246",
                ),
                "Disposition by Opinion - Dismissed<br>Dismissed"
                "<br>415 So. 3d 246",
            ),
            (
                "stricken, with a party",
                FloridaDocketEntry(
                    entry_name="Brief - Initial Brief",
                    status=FloridaDocketEntry.STATUS_STRICKEN,
                    submitted_by_name="Jane Roe",
                ),
                "Brief - Initial Brief<br>Status: Stricken"
                "<br>On behalf of: Jane Roe",
            ),
            (
                "no name",
                FloridaDocketEntry(
                    entry_type_raw="Letter",
                    description="Acknowledgment Letter",
                ),
                "Letter<br>Acknowledgment Letter",
            ),
            (
                "scraped markup",
                FloridaDocketEntry(
                    entry_name="<b>Order</b>",
                    submitted_by_name="<i>Roe</i>",
                ),
                "&lt;b&gt;Order&lt;/b&gt;<br>On behalf of: "
                "&lt;i&gt;Roe&lt;/i&gt;",
            ),
        ]
        for name, entry, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(
                    docket_entry_sources.FLORIDA.entry_display_text(entry),
                    expected,
                )

    def test_display_lines_are_plain_text(self) -> None:
        """Does display_lines list the lines unescaped, leaving escaping to each caller?"""
        entry = FloridaDocketEntry(
            entry_name="<b>Order</b>",
            status=FloridaDocketEntry.STATUS_VACATED,
        )
        self.assertEqual(
            entry.display_lines, ["<b>Order</b>", "Status: Vacated"]
        )


class FloridaDocketEntrySourceTest(TestCase):
    """Is every ACIS court served by the Florida source, and does that source load, sort and filter a docket's entries correctly?"""

    def test_every_acis_court_uses_the_florida_source(self) -> None:
        """Do the Supreme Court and the six District Courts of Appeal map to FLORIDA, while the aggregate district court stays on RECAP?"""
        self.assertEqual(len(ACIS_COURT_IDS), 7)
        for court_id in ACIS_COURT_IDS:
            with self.subTest(court_id=court_id):
                self.assertIs(
                    docket_entry_sources.source_for_court_id(court_id),
                    docket_entry_sources.FLORIDA,
                )
        self.assertIs(
            docket_entry_sources.source_for_court_id("fladistctapp"),
            docket_entry_sources.RECAP,
        )

    def test_download_label_follows_the_stored_format(self) -> None:
        """Is a Florida file's download button named after its stored format, since ACIS also serves TIFFs?"""
        cases = [
            ("recap/florida.pdf", "Download PDF"),
            ("recap/florida.tiff", "Download TIFF"),
            ("recap/florida", "Download File"),
        ]
        for path, label in cases:
            with self.subTest(path=path):
                document = FloridaDocument(filepath_local=path)
                self.assertEqual(
                    docket_entry_sources.FLORIDA.document_download_label(
                        document
                    ),
                    label,
                )

    def test_entries_and_documents_load_in_two_queries(self) -> None:
        """Do the docket page's entries and their documents take two queries, however many entries there are?"""
        docket = DocketFactory(court=CourtFactory(id="fla"))
        for day in (1, 2, 3):
            FloridaDocumentFactory(
                docket_entry=florida_entry(
                    docket=docket, date_filed=florida_time(2026, 1, day, 15)
                )
            )
        source = docket_entry_sources.FLORIDA
        with self.assertNumQueries(2):
            documents = [
                document
                for entry in source.entries_queryset(docket)
                for document in source.documents_for_entry(entry)
            ]
        self.assertEqual(len(documents), 3)

    def test_entries_reuse_their_docket(self) -> None:
        """Do the entries come with their docket already loaded, so reading entry.docket, as the RSS feed does for each item, takes no extra query?"""
        docket = DocketFactory(court=CourtFactory(id="fla"))
        for day in (1, 2, 3):
            florida_entry(
                docket=docket, date_filed=florida_time(2026, 1, day, 15)
            )
        entries = list(
            docket_entry_sources.FLORIDA.entries_queryset(
                docket
            ).prefetch_related(None)
        )
        with self.assertNumQueries(0):
            urls = {entry.docket.get_absolute_url() for entry in entries}
        self.assertEqual(urls, {docket.get_absolute_url()})

    def test_entries_are_sorted_by_filing_time(self) -> None:
        """Are entries sorted by when they were filed, with entries filed at the same moment kept in the order they were stored?"""
        docket = DocketFactory(court=CourtFactory(id="fla"))
        third = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 3, 15)
        )
        first = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 1, 15)
        )
        second = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 1, 15)
        )
        source = docket_entry_sources.FLORIDA
        entries = source.entries_queryset(docket)
        self.assertEqual(
            list(entries.order_by(*source.order_by_asc)),
            [first, second, third],
        )
        self.assertEqual(
            list(entries.order_by(*source.order_by_desc)),
            [third, second, first],
        )

    def test_date_filter_uses_florida_days(self) -> None:
        """Does the date filter keep the entries filed on the given days in Florida, though their UTC timestamps fall on another day?"""
        docket = DocketFactory(court=CourtFactory(id="fla"))
        # 11:30 PM on Jan. 4 in Florida, already Jan. 5 in UTC.
        late_jan_4 = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 5, 4, 30)
        )
        # 12:30 AM on Jan. 5 in Florida.
        early_jan_5 = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 5, 5, 30)
        )
        # 11:30 PM on Jan. 5 in Florida, already Jan. 6 in UTC.
        late_jan_5 = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 6, 4, 30)
        )
        source = docket_entry_sources.FLORIDA
        cases = [
            (date(2026, 1, 5), None, {early_jan_5, late_jan_5}),
            (None, date(2026, 1, 4), {late_jan_4}),
            (date(2026, 1, 5), date(2026, 1, 5), {early_jan_5, late_jan_5}),
            (None, None, {late_jan_4, early_jan_5, late_jan_5}),
            # The last valid day must not overflow when it is turned into
            # moments in Florida.
            (None, date.max, {late_jan_4, early_jan_5, late_jan_5}),
            (date.max, None, set()),
        ]
        for filed_after, filed_before, expected in cases:
            with self.subTest(after=filed_after, before=filed_before):
                entries = source.filter_date_filed(
                    source.entries_queryset(docket), filed_after, filed_before
                )
                self.assertEqual(set(entries), expected)

    def test_initial_document_buttons_link_to_the_document_page(self) -> None:
        """Does the initial-document button link to the page of the first document of the earliest entry, in one query, and is there no button when that document isn't stored?"""
        docket = DocketFactory(court=CourtFactory(id="fla"))
        later = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 2, 15)
        )
        earliest = florida_entry(
            docket=docket, date_filed=florida_time(2026, 1, 1, 15)
        )
        FloridaDocumentFactory(
            docket_entry=later, filepath_local="recap/later.pdf"
        )
        first = FloridaDocumentFactory(
            docket_entry=earliest, filepath_local="recap/first.pdf"
        )
        unstored_docket = DocketFactory(court=docket.court)
        FloridaDocumentFactory(
            docket_entry=florida_entry(docket=unstored_docket)
        )
        with self.assertNumQueries(1):
            buttons = docket_entry_sources.FLORIDA.initial_document_buttons(
                [docket.pk, unstored_docket.pk]
            )
        self.assertEqual(
            buttons,
            {
                docket.pk: docket_entry_sources.InitialDocumentButton(
                    first.get_absolute_url(), None, "Initial Document"
                )
            },
        )

    def test_initial_document_buttons_skip_placeholders(self) -> None:
        """Does the button link to the first real document when an earlier entry only has a placeholder, and does a docket with nothing but placeholders get none?"""
        docket = DocketFactory(court=CourtFactory(id="fla"))
        FloridaDocument.objects.create(
            docket_entry=florida_entry(
                docket=docket, date_filed=florida_time(2026, 1, 1, 15)
            )
        )
        document = FloridaDocumentFactory(
            docket_entry=florida_entry(
                docket=docket, date_filed=florida_time(2026, 1, 2, 15)
            ),
            filepath_local="recap/first.pdf",
        )
        placeholder_docket = DocketFactory(court=docket.court)
        FloridaDocument.objects.create(
            docket_entry=florida_entry(docket=placeholder_docket)
        )

        buttons = docket_entry_sources.FLORIDA.initial_document_buttons(
            [docket.pk, placeholder_docket.pk]
        )

        self.assertEqual(
            {pk: button.url for pk, button in buttons.items()},
            {docket.pk: document.get_absolute_url()},
        )


@override_settings(WAFFLE_CACHE_PREFIX="test_florida_docket_page_waffle")
class FloridaDocketPageTest(TestCase):
    """Does a Florida docket stay hidden behind florida_docket_page, and once the flag is on, render its entries and ACIS links in both stacks?"""

    CASE_UUID = "0f441d64-1d3c-45ed-a587-02a55dcbb577"

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Florida Supreme Court docket with one entry and document, appealed from a district court of appeal."""
        cls.docket = DocketFactory(
            court=CourtFactory(id="fla", jurisdiction="S"),
            docket_number="SC2026-0042",
            pacer_case_id=cls.CASE_UUID,
        )
        cls.entry = florida_entry(
            docket=cls.docket,
            # 12:30 AM on Jan. 5 in Florida, still Jan. 4 in the server's
            # Pacific timezone.
            date_filed=florida_time(2026, 1, 5, 5, 30),
            entry_name="Petition - Petition Review",
            description="Petition for discretionary review",
            submitted_by_name="Jane Roe",
        )
        cls.document = FloridaDocumentFactory(
            docket_entry=cls.entry,
            document_name="Petition for review",
            url="https://acis-api.flcourts.gov/courts/x/cms/case/y/docketentrydocuments/z",
        )
        cls.dca_docket = DocketFactory(
            court=CourtFactory(
                id="fladistctapp4",
                jurisdiction="SA",
                short_name="Fla. Dist. Ct. App. 4th",
            ),
            docket_number="4D2025-0042",
        )
        CaseTransferFactory(
            origin_court=cls.dca_docket.court,
            origin_docket=cls.dca_docket,
            destination_court=cls.docket.court,
            destination_docket=cls.docket,
            transfer_type=CaseTransfer.APPEAL,
        )
        cls.url = reverse("view_docket", args=[cls.docket.pk, cls.docket.slug])

    def get_content(self, new_design: bool, url: str | None = None) -> str:
        """Fetch the docket page with florida_docket_page on, in one stack."""
        with (
            override_flag("florida_docket_page", active=True),
            override_flag("use_new_design", active=new_design),
        ):
            r = self.client.get(url or self.url)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return r.content.decode()

    def test_docket_returns_404_while_flag_is_off(self) -> None:
        """Is the page a 404, like Texas before its launch, while florida_docket_page is off?"""
        with override_flag("florida_docket_page", active=False):
            r = self.client.get(self.url)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_docket_renders_entries_and_acis_links(self) -> None:
        """With the flag on, does each stack list the entry and its document, link the docket to ACIS and the attribution to our Florida coverage page, and leave out the ACIS document URL and the PACER-only controls?"""
        for new_design in (False, True):
            with self.subTest(new_design=new_design):
                content = self.get_content(new_design)
                self.assertIn("Petition - Petition Review", content)
                self.assertIn("Petition for discretionary review", content)
                self.assertIn("On behalf of: Jane Roe", content)
                self.assertIn("Petition for review", content)
                self.assertIn("View on ACIS", content)
                self.assertIn(
                    "https://acis.flcourts.gov/portal/court/"
                    f"68f021c4-6a44-4735-9a76-5360b2e8af13/case/{self.CASE_UUID}",
                    content,
                )
                self.assertIn(settings.WIKI_COVERAGE_FLORIDA_URL, content)
                # ACIS only serves documents with a proof-of-work token.
                self.assertNotIn(self.document.url, content)
                self.assertNotIn('name="entry_gte"', content)
                self.assertNotIn("Buy on PACER", content)

    def test_entry_date_is_the_florida_day(self) -> None:
        """Does each stack show the day the entry was filed in Florida, not the day in the server's timezone?"""
        for new_design in (False, True):
            with self.subTest(new_design=new_design):
                content = self.get_content(new_design)
                self.assertIn("Jan 5, 2026", content)
                self.assertNotIn("Jan 4, 2026", content)

    def test_date_filter_uses_florida_days(self) -> None:
        """Does each stack's date filter keep an entry filed just after midnight in Florida on that day?"""
        for new_design in (False, True):
            for query, shown in (
                ("filed_after=01/05/2026", True),
                ("filed_before=01/04/2026", False),
            ):
                with self.subTest(new_design=new_design, query=query):
                    content = self.get_content(
                        new_design, f"{self.url}?{query}"
                    )
                    self.assertEqual(
                        "Petition for discretionary review" in content, shown
                    )

    def test_sections_order_in_both_stacks(self) -> None:
        """Does each stack show Originating Court Information, then Case Transfers, linking the lower court's docket number to its page?"""
        self.docket.appeal_from = self.dca_docket.court
        self.docket.originating_court_information = (
            OriginatingCourtInformation.objects.create(
                docket_number="4D2025-0042"
            )
        )
        self.docket.save()
        titles = ("Originating Court Information", "Case Transfers")
        for new_design in (False, True):
            with self.subTest(new_design=new_design):
                content = self.get_content(new_design)
                for title in titles:
                    self.assertEqual(content.count(title), 1, title)
                positions = [content.index(title) for title in titles]
                self.assertEqual(positions, sorted(positions))
                self.assertIn("Fla. Dist. Ct. App. 4th", content)
                self.assertIn(self.dca_docket.get_absolute_url(), content)

    def test_scraped_text_is_escaped(self) -> None:
        """Does each stack escape a scraped entry description and document name, even where the legacy stack renders them unescaped?"""
        FloridaDocketEntry.objects.filter(pk=self.entry.pk).update(
            description="<script>alert(1)</script>"
        )
        FloridaDocument.objects.filter(pk=self.document.pk).update(
            document_name="<img src=x onerror=alert(1)>"
        )
        for new_design in (False, True):
            with self.subTest(new_design=new_design):
                content = self.get_content(new_design)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content)
                self.assertNotIn("<script>alert(1)</script>", content)
                self.assertIn("&lt;img src=x onerror=alert(1)&gt;", content)
                self.assertNotIn("<img src=x onerror=alert(1)>", content)

    def test_download_button_names_the_stored_format(self) -> None:
        """Does each stack label a stored TIFF "Download TIFF" rather than promise a PDF?"""
        FloridaDocument.objects.filter(pk=self.document.pk).update(
            filepath_local="recap/gov.uscourts.fla.1.tiff"
        )
        for new_design in (False, True):
            with self.subTest(new_design=new_design):
                content = self.get_content(new_design)
                self.assertIn("Download TIFF", content)
                self.assertNotIn("Download PDF", content)

    def test_stored_documents_link_to_their_page(self) -> None:
        """Does each stack link a stored document to its CourtListener page, and leave one we don't have yet unlinked?"""
        page_url = self.document.get_absolute_url()
        for path, linked in (("recap/petition.pdf", True), ("", False)):
            FloridaDocument.objects.filter(pk=self.document.pk).update(
                filepath_local=path
            )
            for new_design in (False, True):
                with self.subTest(path=path, new_design=new_design):
                    content = self.get_content(new_design)
                    self.assertEqual(f'href="{page_url}"' in content, linked)

    def test_placeholder_documents_are_not_listed(self) -> None:
        """Does each stack list an entry whose only document is a placeholder, without the placeholder under it, while real documents are still listed?"""
        placeholder_entry = florida_entry(
            docket=self.docket, entry_name="Notice of Appearance"
        )
        FloridaDocument.objects.create(docket_entry=placeholder_entry)
        for new_design in (False, True):
            with (
                self.subTest(new_design=new_design),
                override_flag("florida_docket_page", active=True),
                override_flag("use_new_design", active=new_design),
            ):
                r = self.client.get(self.url)
                self.assertContains(r, "Notice of Appearance")
                self.assertEqual(
                    {
                        entry.pk: entry.listed_documents
                        for entry in r.context["docket_entries"]
                    },
                    {
                        self.entry.pk: [self.document],
                        placeholder_entry.pk: [],
                    },
                )

    def test_docket_feed_lists_entries_by_their_florida_day(self) -> None:
        """Does the docket feed title Florida entries "Entry from <day in Florida>", publish them at their filing time, and show the text the docket page shows?"""
        # 11:30 PM on Jan. 4 in Florida, already Jan. 5 in UTC.
        FloridaDocketEntry.objects.filter(pk=self.entry.pk).update(
            date_filed=florida_time(2026, 1, 5, 4, 30)
        )
        clear_docket_feed_cache(self.docket)
        r = self.client.get(reverse("docket_feed", args=[self.docket.pk]))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        content = r.content.decode()
        self.assertIn("Entry from 2026-01-04", content)
        self.assertNotIn("Minute entry", content)
        self.assertIn("2026-01-05T04:30:00", content)
        self.assertIn(f"#minute-entry-{self.entry.pk}", content)
        self.assertIn("On behalf of: Jane Roe", content)

    def test_docket_feed_skips_placeholders(self) -> None:
        """Does the docket feed enclose an entry's real document when an older placeholder was left behind next to it?"""
        entry = florida_entry(
            docket=self.docket, date_filed=florida_time(2026, 1, 6, 15)
        )
        FloridaDocument.objects.create(docket_entry=entry)
        FloridaDocumentFactory(
            docket_entry=entry, filepath_local="florida/order.pdf"
        )
        clear_docket_feed_cache(self.docket)
        r = self.client.get(reverse("docket_feed", args=[self.docket.pk]))
        self.assertContains(r, "storage.courtlistener.com/florida/order.pdf")


@override_settings(WAFFLE_CACHE_PREFIX="test_florida_document_page_waffle")
@override_flag("florida_docket_page", active=True)
class ViewFloridaDocumentTest(TestCase):
    """Does view_recap_document render FloridaDocument records, keyed by link_uuid, on the days of Florida and without ACIS's token-protected URLs?"""

    ACIS_URL = "https://acis-api.flcourts.gov/courts/x/cms/case/y/docketentrydocuments/z"
    CASE_UUID = "0f441d64-1d3c-45ed-a587-02a55dcbb577"

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Florida docket whose entry has a stored PDF and TIFF, plus a document we don't have yet."""
        cls.docket = DocketFactory(
            court=CourtFactory(id="fla", jurisdiction="S"),
            source=Docket.SCRAPER,
            case_name="Roe v. Florida",
            docket_number="SC2026-0042",
            pacer_case_id=cls.CASE_UUID,
        )
        cls.entry = florida_entry(
            docket=cls.docket,
            date_filed=florida_time(2026, 1, 5, 15),
            entry_name="Petition - Petition Review",
            description="<script>alert(1)</script>",
        )
        cls.pdf, cls.tiff, cls.missing = (
            FloridaDocumentFactory(
                docket_entry=cls.entry,
                document_name=name,
                filepath_local=path,
                url=cls.ACIS_URL,
            )
            for name, path in (
                ("Petition", "florida/petition.pdf"),
                ("Exhibit", "florida/exhibit.tiff"),
                ("Response", ""),
            )
        )

    def get(
        self, document: FloridaDocument, params: str = ""
    ) -> _MonkeyPatchedWSGIResponse:
        """Request a document's page, with an optional query string."""
        return self.client.get(f"{document.get_absolute_url()}{params}")

    def test_pdf_document_renders_on_its_page(self) -> None:
        """Is a stored PDF shown in the viewer, with its entry's text escaped, one download button, a search button for its uid, and none of PACER's parts or the ACIS document URL?"""
        r = self.get(self.pdf)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIs(r.context["docket_source"], docket_entry_sources.FLORIDA)
        self.assertEqual(r.context["rd"], self.pdf)
        self.assertContains(r, 'type="application/pdf"')
        self.assertContains(r, "Download PDF")
        self.assertContains(r, "Petition - Petition Review")
        self.assertContains(r, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(r, "<script>alert(1)</script>")
        self.assertContains(
            r, f'href="/?type=r&amp;q=uid%3Aflorida_{self.pdf.pk}"'
        )
        self.assertContains(r, "Search this PDF")
        self.assertNotContains(r, "Document #")
        self.assertNotContains(r, "pray_and_pay.js")
        self.assertNotContains(r, "View case on ACIS")
        self.assertNotContains(r, self.ACIS_URL)

    def test_other_files_can_only_be_downloaded(self) -> None:
        """Can files browsers can't show only be downloaded, with a search button for a TIFF, whose text is extracted, but not for a format we never extract?"""
        unexpected = FloridaDocumentFactory(
            docket_entry=self.entry, filepath_local="florida/scan.jpg"
        )
        for document, label, searchable in (
            (self.tiff, "TIFF", True),
            (unexpected, "JPG", False),
        ):
            with self.subTest(label=label):
                r = self.get(document)
                self.assertContains(
                    r, f"This {label} file can't be shown in your browser"
                )
                self.assertContains(r, f"Download {label}")
                self.assertNotContains(r, 'type="application/pdf"')
                self.assertNotContains(r, "Search this PDF")
                content = r.content.decode()
                self.assertEqual("Search this document" in content, searchable)
                self.assertEqual(
                    f"uid%3Aflorida_{document.pk}" in content, searchable
                )

    def test_document_we_dont_have_yet_links_to_the_case(self) -> None:
        """Does a document without a stored file say we don't have it yet and link to its case on ACIS from both the toolbar and the message, never to the document, or to nothing when the docket has no case UUID?"""
        case_url = (
            "https://acis.flcourts.gov/portal/court/"
            f"68f021c4-6a44-4735-9a76-5360b2e8af13/case/{self.CASE_UUID}"
        )
        for case_uuid, links in ((self.CASE_UUID, 2), ("", 0)):
            with self.subTest(case_uuid=case_uuid):
                Docket.objects.filter(pk=self.docket.pk).update(
                    pacer_case_id=case_uuid
                )
                r = self.get(self.missing)
                self.assertContains(r, "have a copy of this document yet")
                self.assertContains(r, "View case on ACIS", count=links)
                self.assertContains(r, f'href="{case_url}"', count=links)
                self.assertNotContains(r, self.ACIS_URL)
                self.assertNotContains(r, 'role="tablist"')

    def test_other_urls_on_the_docket_return_404(self) -> None:
        """Do a number, a malformed link_uuid, another spelling of a real one, the right one on another docket and the attachment route all answer 404?"""
        link_uuid = str(self.pdf.link_uuid)
        other_docket = DocketFactory(court=self.docket.court)
        cases = (
            (self.docket, "1", None),
            (self.docket, "not-a-uuid", None),
            (self.docket, link_uuid.upper(), None),
            (other_docket, link_uuid, None),
            (self.docket, link_uuid, 1),
        )
        for docket, doc_num, att_num in cases:
            kwargs = {
                "docket_id": docket.pk,
                "doc_num": doc_num,
                "slug": docket.slug,
            }
            view_name = "view_recap_document"
            if att_num:
                kwargs["att_num"] = att_num
                view_name = "view_recap_attachment"
            url = reverse(view_name, kwargs=kwargs)
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_redirect_to_download(self) -> None:
        """Does redirect_to_download send a stored file's page to the file, and show the page of a missing one, since ACIS documents can't be linked?"""
        params = "?redirect_to_download=True"
        self.assertRedirects(
            self.get(self.pdf, params),
            self.pdf.filepath_local.url,
            fetch_redirect_response=False,
        )
        self.assertContains(
            self.get(self.missing, params), "have a copy of this document yet"
        )

    def test_dates_are_florida_days(self) -> None:
        """Do the citation and the heading's link use the day the entry was filed in Florida, not the UTC day or the server's?"""
        cases = (
            # 11:30 PM on Jan. 4 in Florida, already Jan. 5 in UTC.
            (florida_time(2026, 1, 5, 4, 30), "Jan 04, 2026", "01/04/2026"),
            # 12:30 AM on Jan. 5 in Florida, still Jan. 4 in the server's
            # Pacific timezone.
            (florida_time(2026, 1, 5, 5, 30), "Jan 05, 2026", "01/05/2026"),
        )
        for date_filed, cited_day, filter_day in cases:
            with self.subTest(date_filed=date_filed):
                FloridaDocketEntry.objects.filter(pk=self.entry.pk).update(
                    date_filed=date_filed
                )
                r = self.get(self.pdf)
                self.assertContains(r, cited_day)
                self.assertContains(
                    r,
                    f"{self.docket.get_absolute_url()}"
                    f"?filed_after={filter_day}&amp;order_by=asc"
                    f"#minute-entry-{self.entry.pk}",
                )

    def test_heading_link_reaches_an_entry_past_the_first_page(self) -> None:
        """On a docket longer than one page, does the heading's link open a page holding the document's entry, in both stacks, whether the reader sees the oldest or the newest entries first by default?"""
        docket = DocketFactory(court=self.docket.court, source=Docket.SCRAPER)
        entries = FloridaDocketEntry.objects.bulk_create(
            FloridaDocketEntry(
                docket=docket,
                entry_name=f"Event {i}",
                # 12:30 AM in Florida, or 1:30 AM in summer.
                date_filed=florida_time(2026, 1, 1, 5, 30)
                + datetime.timedelta(days=i),
                date_submitted=florida_time(2026, 1, 1, 5, 30),
                docket_entry_uuid=uuid.uuid4(),
            )
            for i in range(130)
        )
        newest_first = UserProfileWithParentsFactory(
            docket_default_order_desc=True
        ).user
        # Each entry is past the first page in its reader's default order.
        for reader, entry, filter_day in (
            (None, entries[120], "05/01/2026"),
            (newest_first, entries[5], "01/06/2026"),
        ):
            if reader:
                self.client.force_login(reader)
            document = FloridaDocumentFactory(docket_entry=entry)
            anchor = f'id="minute-entry-{entry.pk}"'
            link = (
                f"{docket.get_absolute_url()}"
                f"?filed_after={filter_day}&order_by=asc"
            )
            self.assertContains(
                self.get(document), f"{escape(link)}#minute-entry-"
            )
            for new_design in (False, True):
                with (
                    self.subTest(reader=reader, new_design=new_design),
                    override_flag("use_new_design", active=new_design),
                ):
                    self.assertNotContains(
                        self.client.get(docket.get_absolute_url()), anchor
                    )
                    self.assertContains(self.client.get(link), anchor)

    def test_page_title_escapes_names(self) -> None:
        """Can a quote in an ACIS document name not close the og:title attribute, and are its tags left out of both titles?"""
        document = FloridaDocumentFactory(
            docket_entry=self.entry, document_name='<i>x</i>" data-injected="1'
        )
        r = self.get(document)
        self.assertNotContains(r, 'x" data-injected="1')
        page = fromstring(r.content.decode())
        for xpath in (
            "//title/text()",
            "//meta[@property='og:title']/@content",
        ):
            with self.subTest(xpath=xpath):
                titles = cast("list[str]", page.xpath(xpath))
                self.assertEqual(len(titles), 1)
                self.assertIn(
                    'x" data-injected="1 – Document in Roe v. Florida',
                    titles[0],
                )

    def test_admin_toolbar_links_to_florida_admin_pages(self) -> None:
        """Does the staff toolbar link to the Florida entry and document admin pages, not RECAP's?"""
        self.client.force_login(UserFactory(is_staff=True, is_superuser=True))
        r = self.get(self.pdf)
        for url_name, pk in (
            ("admin:search_floridadocketentry_change", self.entry.pk),
            ("admin:search_floridadocument_change", self.pdf.pk),
        ):
            with self.subTest(url_name=url_name):
                self.assertContains(r, reverse(url_name, args=[pk]))
        self.assertNotContains(r, "search_recapdocument_change")

    def menu_links(
        self, r: _MonkeyPatchedWSGIResponse
    ) -> list[tuple[str | None, str | None]]:
        """Return the (title, href) of each item in a document page's attachments menu."""
        links = cast(
            "list[_Element]",
            fromstring(r.content.decode()).xpath(
                "//ul[contains(@class, 'dropdown-menu pull-left')]//a"
            ),
        )
        return [(link.get("title"), link.get("href")) for link in links]

    def test_attachments_menu_follows_the_docket_page(self) -> None:
        """Does the menu list the entry's documents in the docket page's order, by when they were stored and not by pk, link each to its own page, and mark the current one?"""
        FloridaDocument.objects.filter(pk=self.missing.pk).update(
            date_created=florida_time(2020, 1, 1)
        )
        FloridaDocumentFactory(
            docket_entry=florida_entry(docket=self.docket),
            document_name="Other entry",
        )
        documents = [self.missing, self.pdf, self.tiff]
        docket_entry = docket_entry_sources.FLORIDA.entries_queryset(
            self.docket
        ).get(pk=self.entry.pk)
        self.assertEqual(
            list(
                docket_entry_sources.FLORIDA.documents_for_entry(docket_entry)
            ),
            documents,
        )
        for current in documents:
            with self.subTest(current=current.document_name):
                self.assertEqual(
                    self.menu_links(self.get(current)),
                    [
                        (
                            d.document_name,
                            "#" if d == current else d.get_absolute_url(),
                        )
                        for d in documents
                    ],
                )

    def test_attachments_menu_leaves_out_placeholders(self) -> None:
        """Is a placeholder left behind next to real documents kept out of the menu, since it has no page to link to?"""
        FloridaDocument.objects.create(docket_entry=self.entry)
        self.assertEqual(
            [title for title, _ in self.menu_links(self.get(self.pdf))],
            ["Petition", "Exhibit", "Response"],
        )

    def test_attachments_menu_escapes_and_labels_names(self) -> None:
        """Are ACIS document names escaped across the page, and does a document without one go by its entry's name, or by "Document" when that is empty too?"""
        scripted_name = "<script>alert(2)</script>"
        for entry_name, label in (("Order", "Order"), ("", "Document")):
            with self.subTest(entry_name=entry_name):
                entry = florida_entry(
                    docket=self.docket, entry_name=entry_name
                )
                scripted = FloridaDocumentFactory(
                    docket_entry=entry, document_name=scripted_name
                )
                blank = FloridaDocumentFactory(
                    docket_entry=entry, document_name=""
                )
                r = self.get(scripted)
                self.assertNotContains(r, scripted_name)
                self.assertEqual(
                    self.menu_links(r),
                    [
                        (scripted_name, "#"),
                        (label, blank.get_absolute_url()),
                    ],
                )

    def test_attachments_menu_takes_the_same_queries_for_any_entry_size(
        self,
    ) -> None:
        """Does the page take as many queries for an entry of four documents as for one of two, so the menu doesn't query once per document?"""
        entry = florida_entry(docket=self.docket)
        small = FloridaDocumentFactory(
            docket_entry=entry, filepath_local="florida/small.pdf"
        )
        FloridaDocumentFactory(docket_entry=entry)
        FloridaDocumentFactory(docket_entry=self.entry)
        # The first request caches the launch flag, so it's left uncounted.
        self.get(small)
        counts = []
        for document in (small, self.pdf):
            with CaptureQueriesContext(connection) as queries:
                self.get(document)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])


@override_settings(WAFFLE_CACHE_PREFIX="test_florida_document_flag_waffle")
@override_flag("florida_docket_page", active=False)
class FloridaDocumentFlagDisabledTest(TestCase):
    """With florida_docket_page off, does a Florida document page answer 404, both the page and its download redirect?"""

    def test_document_page_returns_404(self) -> None:
        """Is the page of a real Florida document hidden while the flag is off?"""
        document = FloridaDocumentFactory(
            docket_entry=florida_entry(
                docket=DocketFactory(court=CourtFactory(id="fla"))
            ),
            filepath_local="florida/petition.pdf",
        )
        for params in ("", "?redirect_to_download=True"):
            with self.subTest(params=params):
                r = self.client.get(f"{document.get_absolute_url()}{params}")
                self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)


class FloridaDocumentLookupTest(TestCase):
    """Does FloridaDocument know its page URL and name, and does the Florida source find it by link_uuid and title it without numbers?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a Florida docket with one document."""
        cls.court = CourtFactory(id="fla", jurisdiction="S")
        cls.docket = DocketFactory(
            court=cls.court,
            case_name="Roe v. Florida",
            docket_number="SC2026-0042",
        )
        cls.entry = florida_entry(docket=cls.docket, entry_name="Order")
        cls.document = FloridaDocumentFactory(
            docket_entry=cls.entry, document_name="Petition"
        )
        cls.document.refresh_from_db()

    def test_get_absolute_url_is_keyed_by_link_uuid(self) -> None:
        """Is the page URL the main document route with the link_uuid in place of a document number, and empty without one?"""
        self.assertEqual(
            self.document.get_absolute_url(),
            reverse(
                "view_recap_document",
                kwargs={
                    "docket_id": self.docket.pk,
                    "doc_num": str(self.document.link_uuid),
                    "slug": self.docket.slug,
                },
            ),
        )
        self.assertEqual(
            FloridaDocument(
                docket_entry=self.entry, link_uuid=None
            ).get_absolute_url(),
            "",
        )

    def test_description_falls_back_to_the_entry_name(self) -> None:
        """Is a document described by its own name, or by its entry's when it has none?"""
        for name, expected in (("Petition", "Petition"), ("", "Order")):
            with self.subTest(name=name):
                self.assertEqual(
                    FloridaDocument(
                        docket_entry=self.entry, document_name=name
                    ).description,
                    expected,
                )

    def test_a_link_uuid_shared_by_two_entries_returns_the_newest_row(
        self,
    ) -> None:
        """When two entries of a docket hold the same link_uuid, is only the newest row returned, in one query, with the columns the page reads?"""
        duplicate = FloridaDocumentFactory(
            docket_entry=florida_entry(docket=self.docket),
            document_name="Amended petition",
            link_uuid=self.document.link_uuid,
        )
        with self.assertNumQueries(1):
            rows = list(
                docket_entry_sources.FLORIDA.documents_for_docket_and_number(
                    self.docket.pk, str(self.document.link_uuid)
                )
                .order_by("pk")
                .values_list("pk", "attachment_number", "description")
            )
        self.assertEqual(rows, [(duplicate.pk, None, "Amended petition")])

    def test_title_refers_to_the_document_without_a_number(self) -> None:
        """Does the page title call it "Document" rather than a number ACIS doesn't have?"""
        self.assertEqual(
            make_rd_title(self.document, docket_entry_sources.FLORIDA),
            "Petition – Document in Roe v. Florida "
            f"({self.court.citation_string}, SC2026-0042)",
        )


@override_settings(WAFFLE_CACHE_PREFIX="test_scotus_docket_disabled_waffle")
@override_flag("scotus_docket_page", active=False)
class ScotusDocketFlagDisabledTest(TestCase):
    """With the flag off, a SCOTUS docket must 404 so the public can't tell the page exists yet."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(court=cls.court, source=Docket.RECAP)
        cls.other_court = CourtFactory(id="canb", jurisdiction="FB")
        cls.other_docket = DocketFactory(
            court=cls.other_court, source=Docket.RECAP
        )

    async def test_scotus_docket_returns_404_when_flag_disabled(
        self,
    ) -> None:
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_other_court_docket_unaffected_by_scotus_flag(
        self,
    ) -> None:
        """The flag is scoped to SCOTUS; every other court must render as usual regardless of its state."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.other_docket.pk, self.other_docket.slug],
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_sibling_tab_views_also_404_when_flag_disabled(
        self,
    ) -> None:
        """The flag check lives in core_docket_data(), so every view that shares it must 404 (not only view_docket)."""
        # view_download_docket requires login.
        user = await sync_to_async(UserFactory)()
        await self.async_client.aforce_login(user)
        for url_name, kwargs in (
            (
                "docket_parties",
                {"docket_id": self.docket.pk, "slug": self.docket.slug},
            ),
            (
                "docket_idb_data",
                {"docket_id": self.docket.pk, "slug": self.docket.slug},
            ),
            (
                "docket_authorities",
                {"docket_id": self.docket.pk, "slug": self.docket.slug},
            ),
            ("view_download_docket", {"docket_id": self.docket.pk}),
        ):
            with self.subTest(url_name=url_name):
                r = await self.async_client.get(
                    reverse(url_name, kwargs=kwargs)
                )
                self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)


@override_settings(WAFFLE_CACHE_PREFIX="test_scotus_docket_enabled_waffle")
@override_flag("scotus_docket_page", active=True)
class ScotusDocketFlagEnabledTest(TestCase):
    """Users with the flag on should see the normal docket page flow for SCOTUS dockets."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(court=cls.court, source=Docket.SCRAPER)

    async def test_scotus_docket_renders_when_flag_enabled(self) -> None:
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)

    async def test_docket_toolbar_renders_on_non_entries_tabs(self) -> None:
        """The docket toolbar (notes/tags/alerts/source button) is gated on docket_source_url or docket_entries. docket_entries is only in context on the entries tab, and pacer_docket_url is None for SCOTUS, so tabs like Parties must gate on the source-agnostic docket_source_url or the toolbar silently disappears there."""
        r = await self.async_client.get(
            reverse(
                "docket_parties",
                kwargs={
                    "docket_id": self.docket.pk,
                    "slug": self.docket.slug,
                },
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIn("View in SCOTUS", r.content.decode())

    async def test_scotus_entries_and_documents_render(self) -> None:
        """SCOTUSDocketEntry/SCOTUSDocument content shows up on the docket page template, and PACER-only UI is hidden. Docket alerts are not PACER-only, so that button stays."""
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket,
            description="Petition for a writ of certiorari filed.",
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry,
            document_number=1,
            description="Petition for certiorari",
        )
        await sync_to_async(ScotusDocketMetadataFactory)(
            docket=self.docket,
            capital_case=True,
            linked_with="No. 23-999",
        )

        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        content = r.content.decode()

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertIn("Petition for a writ of certiorari filed.", content)
        self.assertIn("Petition for certiorari", content)
        self.assertIn("Capital Case", content)
        self.assertIn("No. 23-999", content)
        self.assertIn("Export CSV", content)
        self.assertNotIn("Buy on PACER", content)
        self.assertNotIn("Buy Docket on PACER", content)
        self.assertIn("Get Alerts", content)
        self.assertNotIn("prayer-button", content)
        self.assertNotIn("pray_and_pay.js", content)
        self.assertIn("View in SCOTUS", content)
        self.assertNotIn(
            'sourced from <a href="https://www.pacer.gov">PACER</a>',
            content,
        )
        self.assertIn(
            "sourced from the Supreme Court of the United States", content
        )

    async def test_scotus_placeholder_documents_are_not_listed(self) -> None:
        """An entry's placeholder document isn't listed under it on the docket page, while real attachments are."""
        placeholder_entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, entry_number=None
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=placeholder_entry,
            url="",
            document_number=None,
            attachment_number=None,
        )
        attachment_entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket
        )
        attachment = await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=attachment_entry
        )

        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        listed = {
            entry.pk: [document.pk for document in entry.listed_documents]
            for entry in r.context["docket_entries"]
        }
        self.assertEqual(
            listed,
            {placeholder_entry.pk: [], attachment_entry.pk: [attachment.pk]},
        )

    async def test_scotus_docket_entry_filters_still_work(self) -> None:
        """Filters must work against SCOTUSDocketEntry field names (entry_number/date_filed), not just DocketEntry's."""
        entry1 = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, entry_number=1
        )
        entry2 = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, entry_number=99
        )

        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug]),
            {"entry_gte": 50},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        entries = list(r.context["docket_entries"])
        self.assertEqual([e.pk for e in entries], [entry2.pk])
        self.assertNotIn(entry1.pk, [e.pk for e in entries])

    async def test_scotus_docket_default_order_matches_sort_flag(
        self,
    ) -> None:
        """SCOTUSDocketEntry.Meta.ordering defaults to descending (opposite of DocketEntry's ascending), so without an explicit order_by the queryset must not silently contradict the sort_order_asc flag rendered in the template."""
        entry_a = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, sequence_number="00000001"
        )
        entry_b = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, sequence_number="00000002"
        )

        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTrue(r.context["sort_order_asc"])
        entries = list(r.context["docket_entries"])
        self.assertEqual([e.pk for e in entries], [entry_a.pk, entry_b.pk])

    async def test_scotus_docket_explicit_descending_order(self) -> None:
        entry_a = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, sequence_number="00000001"
        )
        entry_b = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket, sequence_number="00000002"
        )

        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug]),
            {"order_by": "desc"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertFalse(r.context["sort_order_asc"])
        entries = list(r.context["docket_entries"])
        self.assertEqual([e.pk for e in entries], [entry_b.pk, entry_a.pk])


@override_settings(WAFFLE_CACHE_PREFIX="test_scotus_docket_v2_waffle")
@override_flag("scotus_docket_page", active=True)
@override_flag("use_new_design", active=True)
class ScotusDocketV2ContentRenderTest(TestCase):
    """The v2/Cotton docket page must get the same SCOTUS treatment as the legacy template - entries/documents/metadata render, PACER-only UI is hidden. Docket alerts are not PACER-only, so that button stays."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(court=cls.court, source=Docket.SCRAPER)
        cls.user = UserWithChildProfileFactory.create()

    async def test_scotus_entries_and_documents_render_in_v2(self) -> None:
        await self.async_client.aforce_login(self.user)
        entry = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.docket,
            description="Petition for a writ of certiorari filed.",
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=entry,
            document_number=1,
            description="Petition for certiorari",
        )
        await sync_to_async(ScotusDocketMetadataFactory)(
            docket=self.docket,
            capital_case=True,
            linked_with="No. 23-999",
        )

        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        content = r.content.decode()

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket.html")
        self.assertIn("Petition for a writ of certiorari filed.", content)
        self.assertIn("Petition for certiorari", content)
        self.assertIn("Capital Case", content)
        self.assertIn("No. 23-999", content)
        self.assertIn("Export entries CSV", content)
        self.assertNotIn("Buy on PACER", content)
        self.assertIn("Get Alerts", content)
        self.assertIn("View in SCOTUS", content)
        self.assertIn(
            "sourced from the Supreme Court of the United States", content
        )
        self.assertIn(settings.WIKI_COVERAGE_SCOTUS_URL, content)

    async def test_scotus_empty_state_uses_scotus_copy_in_v2(self) -> None:
        """An unfiltered SCOTUS docket with no entries gets SCOTUS's own "no entries yet" sentence, not RECAP's."""
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        content = r.content.decode()

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket.html")
        self.assertIn(
            escape(docket_entry_sources.SCOTUS.empty_message), content
        )
        self.assertNotIn(
            escape(docket_entry_sources.RECAP.empty_message), content
        )


class OgRedirectLookupViewTest(TestCase):
    fixtures = ["recap_docs.json"]

    def setUp(self) -> None:
        self.async_client = AsyncClient()
        self.url = reverse("redirect_og_lookup")

    async def test_do_we_404_no_param(self) -> None:
        """Does the view return 404 when no parameters given?"""
        r = await self.async_client.get(self.url)
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    async def test_unknown_doc(self) -> None:
        """Do we redirect to S3 when unknown file path?"""
        r = await self.async_client.get(self.url, {"file_path": "xxx"})
        self.assertEqual(r.status_code, HTTPStatus.FOUND)

    @mock.patch("cl.opinion_page.views.make_png_thumbnail_for_instance")
    async def test_success_goes_to_view(self, mock: MagicMock) -> None:
        path = (
            "recap/dev.gov.uscourts.txnd.28766/gov.uscourts.txnd.28766.1.0.pdf"
        )
        r = await self.async_client.get(
            self.url, {"file_path": path}, USER_AGENT="facebookexternalhit"
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        mock.assert_called_once()

    @mock.patch("cl.lib.thumbnails.microservice")
    async def test_creates_thumbnail_successfully(
        self, microservice_mock: MagicMock
    ) -> None:
        path = (
            "recap/dev.gov.uscourts.txnd.28766/gov.uscourts.txnd.28766.1.0.pdf"
        )

        # Create a fake response object
        response_mock = MagicMock()
        type(response_mock).is_success = PropertyMock(return_value=True)
        type(response_mock).content = PropertyMock(return_value=fake.binary(8))

        microservice_mock.return_value = response_mock

        r = await self.async_client.get(
            self.url, {"file_path": path}, USER_AGENT="facebookexternalhit"
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        microservice_mock.assert_called_once()

        recap_doc = await RECAPDocument.objects.aget(pk=1)
        self.assertEqual(
            recap_doc.thumbnail_status, THUMBNAIL_STATUSES.COMPLETE
        )


class NewDocketAlertTest(SimpleUserDataMixin, TestCase):
    """The page that shares a docket alert.

    It finds the docket by its ID, or by its PACER case and court IDs.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a RECAP docket and a SCOTUS docket.

        Only the RECAP docket has a PACER case ID.
        """
        super().setUpTestData()
        cls.recap_docket = DocketFactory(
            court=CourtFactory(id="test", jurisdiction="FD"),
            source=Docket.RECAP,
            pacer_case_id="666666",
        )
        cls.scotus_docket = DocketFactory(
            court=CourtFactory(id="scotus", jurisdiction="F"),
            source=Docket.SCRAPER,
            pacer_case_id=None,
        )
        cls.texas_docket = DocketFactory(
            court=CourtFactory(id="tex", jurisdiction="S"),
            source=Docket.SCRAPER,
            pacer_case_id=None,
            docket_number="26-0999",
        )

    @async_to_sync
    async def setUp(self) -> None:
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )

    async def test_bad_parameters(self) -> None:
        """If we omit the pacer_case_id and court_id params, do things fail?"""
        r = await self.async_client.get(reverse("new_docket_alert"))
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)

    async def test_unknown_docket(self) -> None:
        """What happens if no docket?"""
        r = await self.async_client.get(
            reverse("new_docket_alert"),
            data={"pacer_case_id": "blah", "court_id": "blah"},
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)
        self.assertIn("Refresh this Page", r.content.decode())

    async def test_all_systems_go(self) -> None:
        """Does everything work with good parameters and good data?"""
        r = await self.async_client.get(
            reverse("new_docket_alert"),
            data={"pacer_case_id": "666666", "court_id": "test"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertInHTML("Get Docket Alerts", r.content.decode())

    async def test_docket_found_by_id(self) -> None:
        """A RECAP docket can also be found by its ID, with its alerts button."""
        r = await self.async_client.get(
            reverse("new_docket_alert_by_id", args=[self.recap_docket.pk])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertInHTML("Get Docket Alerts", r.content.decode())
        self.assertIn('data-enable-message="Get Alerts"', r.content.decode())

    async def test_unknown_docket_id(self) -> None:
        """An unknown docket ID is a 404, like its docket page."""
        r = await self.async_client.get(
            reverse("new_docket_alert_by_id", args=[999_999_999])
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    @override_settings(
        WAFFLE_CACHE_PREFIX="NewDocketAlertTest.test_scotus_docket_needs_its_flag"
    )
    def test_scotus_docket_needs_its_flag(self) -> None:
        """A SCOTUS docket needs the scotus_docket_page flag.

        Without it, it's a 404, like its docket page.
        """
        # Sync, since override_flag queries the DB when it's entered.
        self.client.login(username="pandora", password="password")
        url = reverse("new_docket_alert_by_id", args=[self.scotus_docket.pk])
        for active, status in (
            (True, HTTPStatus.OK),
            (False, HTTPStatus.NOT_FOUND),
        ):
            with (
                self.subTest(flag_active=active),
                override_flag("scotus_docket_page", active=active),
            ):
                r = self.client.get(url)
                self.assertEqual(r.status_code, status)

    @override_settings(
        WAFFLE_CACHE_PREFIX="NewDocketAlertTest.test_texas_docket_needs_its_flag"
    )
    def test_texas_docket_needs_its_flag(self) -> None:
        """Is a Texas docket a 404 without texas_docket_page, like its docket page, and, with it, shown with the alerts button?"""
        # Sync, since override_flag queries the DB when it's entered.
        self.client.login(username="pandora", password="password")
        url = reverse("new_docket_alert_by_id", args=[self.texas_docket.pk])
        with override_flag("texas_docket_page", active=False):
            r = self.client.get(url)
            self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)
        with override_flag("texas_docket_page", active=True):
            r = self.client.get(url)
            self.assertEqual(r.status_code, HTTPStatus.OK)
            self.assertIn(
                'data-enable-message="Get Alerts"', r.content.decode()
            )

    @override_settings(
        WAFFLE_CACHE_PREFIX="NewDocketAlertTest.test_share_link_on_the_docket_page"
    )
    @override_flag("scotus_docket_page", active=True)
    def test_share_link_on_the_docket_page(self) -> None:
        """The docket page shares dockets without a PACER case ID by ID.

        RECAP dockets keep the PACER case ID link they had.
        """
        self.client.login(username="pandora", password="password")
        recap_link = (
            f"{reverse('new_docket_alert')}?pacer_case_id=666666&court_id=test"
        )
        scotus_link = reverse(
            "new_docket_alert_by_id", args=[self.scotus_docket.pk]
        )
        for docket, link in (
            (self.recap_docket, recap_link),
            (self.scotus_docket, scotus_link),
        ):
            with self.subTest(court=docket.court_id):
                r = self.client.get(docket.get_absolute_url())
                self.assertIn(f'href="{link}"', r.content.decode())


class OpinionSitemapTest(SitemapTest):
    @classmethod
    def setUpTestData(cls) -> None:
        # Included b/c so new
        OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=0,
            date_filed=datetime.date.today(),
        )
        # Included b/c cited
        OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=1,
            date_filed=datetime.date.today() - datetime.timedelta(365 * 15),
        )
        # Excluded because no cites
        OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=0,
            date_filed=datetime.date.today() - datetime.timedelta(365 * 15),
        )
        # Excluded because blocked
        OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=100,
            blocked=True,
        )

    def setUp(self) -> None:
        super().setUp()
        self.sitemap_url = reverse(
            "sitemaps", kwargs={"section": SEARCH_TYPES.OPINION}
        )
        self.expected_item_count = 2

    def test_does_the_sitemap_have_content(self) -> None:
        super().assert_sitemap_has_content()

    def test_latest_lastmod_comes_from_one_query(self) -> None:
        """Does the section's lastmod come from one query rather than every item?"""
        sitemap = OpinionSitemap()
        with self.assertNumQueries(1):
            latest = sitemap.get_latest_lastmod()
        self.assertEqual(
            latest, max(item.date_modified for item in sitemap.items())
        )

    def test_page_count_is_cached(self) -> None:
        """Is the section counted once, then paginated from the cache?"""
        with self.assertNumQueries(1):
            first = OpinionSitemap().paginator.num_pages
        with self.assertNumQueries(0):
            self.assertEqual(OpinionSitemap().paginator.num_pages, first)


class DocketSitemapTest(SitemapTest):
    @classmethod
    def setUpTestData(cls) -> None:
        # Included b/c so new
        DocketFactory.create(
            source=Docket.RECAP,
            blocked=False,
            view_count=0,
            date_filed=datetime.date.today(),
        )
        # Included b/c many views
        docket = DocketFactory.create(
            source=Docket.RECAP,
            blocked=False,
            date_filed=datetime.date.today() - datetime.timedelta(days=60),
        )
        label = f"d.{docket.pk}:view"
        GenericCount.objects.create(label=label, value=50)
        # Excluded b/c blocked
        DocketFactory.create(
            source=Docket.RECAP,
            blocked=True,
        )

    def setUp(self) -> None:
        self.setUpSiteDomain()

        self.sitemap_url = reverse(
            "sitemaps-pregenerated", kwargs={"section": SEARCH_TYPES.RECAP}
        )
        self.expected_item_count = 2

    def test_is_the_sitemap_generated_and_have_content(self) -> None:
        """Is content generated and read properly from the cache into the sitemap?"""
        with self.assertRaises(
            NotImplementedError,
            msg="Did not get a NotImplementedError exception before generating the sitemap.",
        ):
            _ = self.client.get(self.sitemap_url)

        generate_urls_chunk()

        response = self.client.get(self.sitemap_url)
        self.assertEqual(
            200,
            response.status_code,
            msg="Did not get a 200 OK status code after generating the sitemap.",
        )

    def test_does_the_sitemap_have_content(self) -> None:
        generate_urls_chunk()
        super().assert_sitemap_has_content()


class DocketEmptySitemapTest(SitemapTest):
    @classmethod
    def setUpTestData(cls) -> None:
        # Excluded b/c old
        DocketFactory.create(
            source=Docket.RECAP,
            blocked=False,
            view_count=0,
            date_filed=datetime.date.today() - datetime.timedelta(days=60),
        )
        # Excluded b/c blocked
        DocketFactory.create(
            source=Docket.RECAP,
            blocked=True,
            view_count=50,
            date_filed=datetime.date.today(),
        )
        DocketFactory.create(
            source=Docket.RECAP,
            blocked=True,
        )

    def setUp(self) -> None:
        self.setUpSiteDomain()

        self.sitemap_url = reverse(
            "sitemaps-pregenerated", kwargs={"section": SEARCH_TYPES.RECAP}
        )

    def test_is_the_sitemap_generated_and_have_content(self) -> None:
        """Is content generated and read properly from the cache into the sitemap?"""
        with self.assertRaises(
            NotImplementedError,
            msg="Did not get a NotImplementedError exception before generating the sitemap.",
        ):
            _ = self.client.get(self.sitemap_url)

        generate_urls_chunk()

        response = self.client.get(self.sitemap_url)
        self.assertEqual(
            200,
            response.status_code,
            msg="Did not get a 200 OK status code after generating the sitemap.",
        )


class BlockedSitemapTest(SitemapTest):
    """Do we create sitemaps of recently blocked opinions?"""

    @classmethod
    def setUpTestData(cls) -> None:
        # Included b/c recently blocked
        OpinionClusterWithParentsFactory.create(
            blocked=True,
            date_blocked=datetime.date.today(),
        )
        # Excluded b/c blocked too long ago
        OpinionClusterWithParentsFactory.create(
            blocked=True,
            date_blocked=datetime.date.today() - datetime.timedelta(days=60),
        )

    def setUp(self) -> None:
        super().setUp()
        self.sitemap_url = reverse(
            "sitemaps", kwargs={"section": "blocked-opinions"}
        )
        self.expected_item_count = 1

    def test_does_the_sitemap_have_content(self) -> None:
        super().assert_sitemap_has_content()

    def test_latest_lastmod_comes_from_one_query(self) -> None:
        """Does the section's lastmod come from one query rather than every item?"""
        sitemap = BlockedOpinionSitemap()
        with self.assertNumQueries(1):
            latest = sitemap.get_latest_lastmod()
        self.assertEqual(
            latest, max(item.date_modified for item in sitemap.items())
        )

    def test_page_count_is_cached(self) -> None:
        """Is the section counted once, then paginated from the cache?"""
        with self.assertNumQueries(1):
            first = BlockedOpinionSitemap().paginator.num_pages
        with self.assertNumQueries(0):
            self.assertEqual(
                BlockedOpinionSitemap().paginator.num_pages, first
            )


@override_settings(
    MEDIA_ROOT=Path(settings.INSTALL_ROOT) / "cl/assets/media/test"
)
@mock.patch(
    "cl.lib.storage.get_name_by_incrementing",
    side_effect=clobbering_get_name,
)
class UploadPublication(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        # Create courts
        court_cl = CourtFactory.create(id="tennworkcompcl")
        court_app = CourtFactory.create(id="tennworkcompapp")
        court_mo = CourtFactory.create(id="mo")
        court_miss = CourtFactory.create(id="miss")
        court_me = CourtFactory.create(id="me")

        # Create judges
        people = PersonFactory.create_batch(4)
        for person in people[:3]:
            PositionFactory.create(court=court_app, person=person)
        PositionFactory.create(court=court_cl, person=people[3])
        people_me = PersonFactory.create_batch(3)
        for person in people_me:
            PositionFactory.create(
                court=court_me, person=person, position_type="c-jus"
            )
        PersonWithChildrenFactory(
            positions=RelatedFactory(
                PositionFactory, factory_related_name="person", court=court_mo
            )
        )
        PersonWithChildrenFactory(
            positions=RelatedFactory(
                PositionFactory,
                factory_related_name="person",
                court=court_miss,
            )
        )

        # Create users
        cls.tenn_user = UserFactory.create(
            username="learned",
            email="learnedhand@scotus.gov",
        )
        Group.objects.create(name="uploaders_tennworkcompcl")
        Group.objects.create(name="uploaders_tennworkcompapp")
        tenn_cl_group = Group.objects.get(name="uploaders_tennworkcompcl")
        tenn_app_group = Group.objects.get(name="uploaders_tennworkcompapp")
        cls.tenn_user.groups.add(tenn_cl_group)
        cls.tenn_user.groups.add(tenn_app_group)

        cls.reg_user = UserFactory.create(
            username="test_user",
            email="test_user@scotus.gov",
        )

        # Other stuff
        cls.pdf = SimpleUploadedFile(
            "file.pdf",
            b"%PDF-1.trailer<</Root<</Pages<</Kids[<</MediaBox[0 0 3 3]>>]>>>>>>",
            content_type="application/pdf",
        )
        cls.png = SimpleUploadedFile(
            "file.png", b"file_content", content_type="image/png"
        )

    def setUp(self) -> None:
        self.async_client = AsyncClient()

        qs = Person.objects.filter(positions__court_id="tennworkcompapp")
        self.work_comp_app_data: dict[str, str | int | date | None] = {
            "case_title": "A Sample Case",
            "lead_author": qs[0].id,
            "second_judge": qs[1].id,
            "third_judge": qs[2].id,
            "docket_number": "2016-231-12332",
            "court_str": "tennworkcompapp",
            "pk": "tennworkcompapp",
            "cite_volume": "2020",
            "cite_reporter": "TN WC App.",
            "cite_page": "1",
            "publication_date": datetime.date(2019, 4, 13),
        }

        self.work_comp_data = {
            "lead_author": Person.objects.filter(
                positions__court_id="tennworkcompcl"
            )[0].id,
            "case_title": "A Sample Case",
            "docket_number": "2016-231-12332",
            "court_str": "tennworkcompcl",
            "pk": "tennworkcompcl",
            "cite_volume": "2020",
            "cite_reporter": "TN WC",
            "cite_page": "1",
            "publication_date": datetime.date(2019, 4, 13),
        }

        self.me_data = {
            "case_title": "A Sample Case",
            "docket_number": "Pen-23-123",
            "court_str": "me",
            "pk": "me",
            "date_argued": datetime.date(2024, 5, 12),
            "date_reargued": datetime.date(2024, 6, 12),
            "author_str": "Sample",
            "publication_date": datetime.date(2024, 4, 12),
            "cite_volume": "2024",
            "cite_reporter": "ME",
            "cite_page": "1",
            "panel": Person.objects.filter(
                positions__court_id="me"
            ).values_list("pk", flat=True),
        }

        # mo and moctapp have the same fields
        self.mo_data = {
            "lead_author": Person.objects.filter(positions__court_id="mo")[
                0
            ].id,
            "case_title": "A Sample Case",
            "docket_number": "SC123456",
            "court_str": "mo",
            "pk": "mo",
            "disposition": "Lorem ipsum dolor sit amet",
            "author_str": "Sample",
            "publication_date": datetime.date(2024, 6, 12),
        }

        # miss and missctapp have the same fields
        self.miss_data = {
            "lead_author": Person.objects.filter(positions__court_id="miss")[
                0
            ].id,
            "case_title": "A Sample Case",
            "docket_number": "2021-CT-123456-SCT",
            "court_str": "miss",
            "pk": "miss",
            "disposition": "Lorem ipsum dolor sit amet",
            "summary": "Lorem ipsum dolor sit amet",
            "author_str": "Sample",
            "publication_date": datetime.date(2024, 6, 12),
        }

    def tearDown(self) -> None:
        pdf_dir = Path(settings.MEDIA_ROOT) / "pdf/2019"
        if pdf_dir.exists():
            shutil.rmtree(pdf_dir)
        Docket.objects.all().delete()

    async def test_access_upload_page(self, mock: MagicMock) -> None:
        """Can we successfully access upload page with access?"""
        await self.async_client.alogin(username="learned", password="password")
        response = await self.async_client.get(
            reverse("court_publish_page", args=["tennworkcompcl"])
        )
        self.assertEqual(response.status_code, 200)

    async def test_redirect_without_access(self, mock: MagicMock) -> None:
        """Can we successfully redirect individuals without proper access?"""
        await self.async_client.alogin(
            username="test_user", password="password"
        )
        response = await self.async_client.get(
            reverse("court_publish_page", args=["tennworkcompcl"])
        )
        self.assertEqual(response.status_code, 302)

    def test_pdf_upload(self, mock: MagicMock) -> None:
        """Can we upload a PDF and form?"""
        form = TennWorkCompClUploadForm(
            self.work_comp_data,
            pk="tennworkcompcl",
            files={"pdf_upload": self.pdf},
        )
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = Person.objects.filter(
            positions__court_id="tennworkcompcl"
        )

        # Validate that no citations exist
        count = OpinionCluster.objects.all().count()
        cite_count = Citation.objects.all().count()
        self.assertEqual(
            0, count, msg=f"The opinion count should be zero not {count}"
        )
        self.assertEqual(
            0,
            cite_count,
            msg=f"The citation count should be zero not {cite_count}",
        )

        self.assertEqual(form.is_valid(), True, msg=form.errors)

        if form.is_valid():
            form.save()

        # Validate that citations were created on upload.
        count = OpinionCluster.objects.all().count()
        cite_count = Citation.objects.all().count()
        self.assertEqual(
            1, count, msg=f"The opinion count should be zero not {count}"
        )
        self.assertEqual(
            1,
            cite_count,
            msg=f"The citation count should be zero not {cite_count}",
        )

    def test_pdf_validation_failure(self, mock: MagicMock) -> None:
        """Can we fail upload documents that are not PDFs?"""
        form = TennWorkCompClUploadForm(
            self.work_comp_data,
            pk="tennworkcompcl",
            files={"pdf_upload": self.png},
        )
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = Person.objects.filter(
            positions__court_id="tennworkcompcl"
        )
        self.assertFalse(form.is_valid(), form.errors)
        self.assertEqual(
            form.errors["pdf_upload"],
            [
                "File extension “png” is not allowed. Allowed "
                "extensions are: pdf."
            ],
        )

    def test_pdf_content_validation_failure(self, mock: MagicMock) -> None:
        """Can we fail files that only claim to be PDFs?

        The extension validator trusts the uploader's filename, so a file
        with a .pdf extension has to be checked for a PDF header too.
        """
        disguised_png = SimpleUploadedFile(
            "file.pdf", b"\x89PNG\r\n\x1a\n", content_type="application/pdf"
        )
        form = TennWorkCompClUploadForm(
            self.work_comp_data,
            pk="tennworkcompcl",
            files={"pdf_upload": disguised_png},
        )
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = Person.objects.filter(
            positions__court_id="tennworkcompcl"
        )
        self.assertFalse(form.is_valid(), form.errors)
        self.assertEqual(form.errors["pdf_upload"], [NOT_A_PDF_MESSAGE])

    def test_pdf_size_validation_failure(self, mock: MagicMock) -> None:
        """Can we fail uploads that are over the size limit?

        The limit is patched down rather than tested at its real value, so
        that the test doesn't have to build a 500 MB file to trip it.
        """
        form = TennWorkCompClUploadForm(
            self.work_comp_data,
            pk="tennworkcompcl",
            files={"pdf_upload": self.pdf},
        )
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = Person.objects.filter(
            positions__court_id="tennworkcompcl"
        )
        with patch("cl.lib.file_validation.MAX_UPLOAD_SIZE", 10):
            self.assertFalse(form.is_valid(), form.errors)
            # Asserted under the patch: the message names the live limit.
            self.assertEqual(
                form.errors["pdf_upload"], [file_too_large_message()]
            )

    def test_tn_wc_app_upload(self, mock: MagicMock) -> None:
        """Can we test appellate uploading?"""
        form = TennWorkCompAppUploadForm(
            self.work_comp_app_data,
            pk="tennworkcompapp",
            files={"pdf_upload": self.pdf},
        )
        qs = Person.objects.filter(positions__court_id="tennworkcompapp")
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["second_judge"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["third_judge"]
        ).queryset = qs

        # Check no citations exist before upload
        count = OpinionCluster.objects.all().count()
        cite_count = Citation.objects.all().count()
        self.assertEqual(
            0, count, msg=f"The opinion count should be zero not {count}"
        )
        self.assertEqual(
            0,
            cite_count,
            msg=f"The citation count should be zero not {cite_count}",
        )
        self.assertEqual(form.is_valid(), True, msg=form.errors)

        if form.is_valid():
            form.save()

        # Check that citations were created on upload.
        count = OpinionCluster.objects.all().count()
        cite_count = Citation.objects.all().count()
        self.assertEqual(
            1, count, msg=f"The opinion count should be zero not {count}"
        )
        self.assertEqual(
            1,
            cite_count,
            msg=f"The citation count should be zero not {cite_count}",
        )

    def test_required_case_title(self, mock: MagicMock) -> None:
        """Can we validate required testing field case title?"""
        self.work_comp_app_data.pop("case_title")

        form = TennWorkCompAppUploadForm(
            self.work_comp_app_data,
            pk="tennworkcompapp",
            files={"pdf_upload": self.pdf},
        )
        qs = Person.objects.filter(positions__court_id="tennworkcompapp")
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["second_judge"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["third_judge"]
        ).queryset = qs
        form.is_valid()
        self.assertEqual(
            form.errors["case_title"], ["This field is required."]
        )

    def test_form_save(self, mock: MagicMock) -> None:
        """Can we save successfully to db?"""
        pre_count = Opinion.objects.all().count()

        form = TennWorkCompAppUploadForm(
            self.work_comp_app_data,
            pk="tennworkcompapp",
            files={"pdf_upload": self.pdf},
        )
        qs = Person.objects.filter(positions__court_id="tennworkcompapp")
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["second_judge"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["third_judge"]
        ).queryset = qs

        self.assertEqual(form.is_valid(), True, msg=form.errors)

        if form.is_valid():
            form.save()

        self.assertEqual(pre_count + 1, Opinion.objects.all().count())

    def test_me_form_save(self, mock: MagicMock) -> None:
        """Can we save maine form successfully to db?"""
        pre_count = Opinion.objects.all().count()

        form = MeCourtUploadForm(
            self.me_data,
            pk="me",
            files={"pdf_upload": self.pdf},
        )

        self.assertEqual(form.is_valid(), True, msg=form.errors)

        if form.is_valid():
            form.save()

        self.assertEqual(pre_count + 1, Opinion.objects.all().count())

    def test_mo_form_save(self, mock: MagicMock) -> None:
        """Can we save missouri form successfully to db?"""
        pre_count = Opinion.objects.filter(
            cluster__docket__court__id="mo"
        ).count()

        form = MoCourtUploadForm(
            self.mo_data,
            pk="mo",
            files={"pdf_upload": self.pdf},
        )

        self.assertEqual(form.is_valid(), True, msg=form.errors)

        if form.is_valid():
            form.save()

        post_save_count = Opinion.objects.filter(
            cluster__docket__court__id="mo"
        ).count()
        self.assertEqual(pre_count + 1, post_save_count)

    def test_miss_form_save(self, mock: MagicMock) -> None:
        """Can we save mississippi form successfully to db?"""
        pre_count = Opinion.objects.filter(
            cluster__docket__court__id="miss"
        ).count()

        form = MissCourtUploadForm(
            self.miss_data,
            pk="miss",
            files={"pdf_upload": self.pdf},
        )

        self.assertEqual(form.is_valid(), True, msg=form.errors)

        if form.is_valid():
            form.save()

        post_save_count = Opinion.objects.filter(
            cluster__docket__court__id="miss"
        ).count()
        self.assertEqual(pre_count + 1, post_save_count)

    def test_court_upload_strips_html_from_free_text_fields(
        self, mock: MagicMock
    ) -> None:
        """Are case_title/disposition/summary stripped of HTML on upload (GHSA-cvh7-rv7v-wx2j-class)?"""
        payload = "</script><script>alert(1)</script>"
        self.miss_data["case_title"] = f"Some Case {payload}"
        self.miss_data["disposition"] = payload
        self.miss_data["summary"] = payload

        form = MissCourtUploadForm(
            self.miss_data,
            pk="miss",
            files={"pdf_upload": self.pdf},
        )
        self.assertEqual(form.is_valid(), True, msg=form.errors)
        cluster = form.save()

        self.assertNotIn("<script>", cluster.case_name)
        self.assertNotIn("<script>", cluster.disposition)
        self.assertNotIn("<script>", cluster.summary)
        self.assertNotIn("<script>", cluster.docket.case_name)

    def test_form_two_judges_2042(self, mock: MagicMock) -> None:
        """Can we still save if there's only one or two judges on the panel?"""
        pre_count = Opinion.objects.all().count()

        # Remove a judge from the data
        self.work_comp_app_data["third_judge"] = None

        form = TennWorkCompAppUploadForm(
            self.work_comp_app_data,
            pk="tennworkcompapp",
            files={"pdf_upload": self.pdf},
        )
        qs = Person.objects.filter(positions__court_id="tennworkcompapp")
        cast(
            "forms.ModelChoiceField", form.fields["lead_author"]
        ).queryset = qs
        cast(
            "forms.ModelChoiceField", form.fields["second_judge"]
        ).queryset = qs
        # form.fields["third_judge"].queryset = qs

        if form.is_valid():
            form.save()

        self.assertEqual(pre_count + 1, Opinion.objects.all().count())

    def test_handle_duplicate_pdf(self, mock: MagicMock) -> None:
        """Can we validate PDF not in system?"""
        d = Docket.objects.create(
            source=Docket.DIRECT_INPUT,
            court_id="tennworkcompcl",
            pacer_case_id=None,
            docket_number="1234123",
            docket_number_raw="1234123",
            case_name="One v. Two",
        )
        oc = OpinionCluster.objects.create(
            case_name="One v. Two",
            docket=d,
            date_filed=datetime.date(2010, 1, 1),
        )
        Opinion.objects.create(
            cluster=oc,
            type="Lead Opinion",
            sha1="ffe0ec472b16e4e573aa1bbaf2ae358460b5d72c",
        )

        form2 = TennWorkCompClUploadForm(
            self.work_comp_data,
            pk="tennworkcompcl",
            files={"pdf_upload": self.pdf},
        )
        cast(
            "forms.ModelChoiceField", form2.fields["lead_author"]
        ).queryset = Person.objects.filter(
            positions__court_id="tennworkcompcl"
        )
        if form2.is_valid():
            form2.save()

        self.assertIn(
            "Document already in database", form2.errors["pdf_upload"][0]
        )


class TestBlockSearchItemAjax(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        # User admin (superuser)
        cls.admin = UserProfileWithParentsFactory.create(
            user__username="admin",
            user__password=make_password("password"),
        )
        cls.admin.user.is_superuser = True
        cls.admin.user.is_staff = True
        cls.admin.user.save()

        # Courts
        court_ca2 = CourtFactory(id="ca2")
        # cluster
        cls.cluster = OpinionClusterWithChildrenAndParentsFactory(
            docket=DocketFactory(court=court_ca2),
            case_name="Fisher v. SD Protection Inc.",
            date_filed=date(2020, 1, 1),
        )

        # User with only view permissions
        cls.viewer = UserProfileWithParentsFactory(
            user__username="block_viewer",
            user__password=make_password("password"),
            user__is_staff=True,
        )
        view_perms = Permission.objects.filter(
            codename__in=["view_docket", "view_opinioncluster"]
        )
        cls.viewer.user.user_permissions.add(*view_perms)

        # User with only change_docket, no change_opinioncluster permission
        cls.docket_only = UserProfileWithParentsFactory(
            user__username="block_docket_only",
            user__password=make_password("password"),
            user__is_staff=True,
        )
        docket_perms = Permission.objects.filter(
            codename__in=["view_docket", "change_docket"]
        )
        cls.docket_only.user.user_permissions.add(*docket_perms)

    async def test_return_404_for_invalid_type(self) -> None:
        """Is it returning 404 for invalid types?"""
        self.assertFalse(self.cluster.blocked)
        self.assertFalse(self.cluster.docket.blocked)

        client = AsyncClient()
        await client.aforce_login(user=self.admin.user)

        response = await client.post(
            reverse("block_item"),
            data={"id": self.cluster.pk, "type": "recap"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

        self.assertEqual(response.status_code, 400)

    async def test_block_docket_via_ajax_view(self) -> None:
        """Can a super_user block a docket?"""
        self.assertFalse(self.cluster.docket.blocked)

        client = AsyncClient()
        await client.aforce_login(user=self.admin.user)

        response = await client.post(
            reverse("block_item"),
            data={"id": self.cluster.docket.pk, "type": "docket"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

        self.assertEqual(response.status_code, 200)

        await self.cluster.docket.arefresh_from_db()
        self.assertTrue(self.cluster.docket.blocked)

    async def test_block_cluster_and_docket_via_ajax_view(self) -> None:
        """Can a super_user block an opinion cluster?"""
        self.assertFalse(self.cluster.blocked)
        self.assertFalse(self.cluster.docket.blocked)

        client = AsyncClient()
        await client.aforce_login(user=self.admin.user)

        response = await client.post(
            reverse("block_item"),
            data={"id": self.cluster.pk, "type": "cluster"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

        self.assertEqual(response.status_code, 200)

        await self.cluster.docket.arefresh_from_db()
        self.assertTrue(self.cluster.docket.blocked)

        await self.cluster.arefresh_from_db()
        self.assertTrue(self.cluster.blocked)

    async def test_block_item_denied_without_permission(self) -> None:
        """Users without change_docket should get a 403 when trying to block."""
        client = AsyncClient()
        await client.aforce_login(user=self.viewer.user)
        response = await client.post(
            reverse("block_item"),
            data={"id": self.cluster.docket.pk, "type": "docket"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

    async def test_block_cluster_denied_without_cluster_permission(
        self,
    ) -> None:
        """Users with change_docket but not change_opinioncluster should get a 403 when trying to block a cluster using Block Cluster and Docket button."""
        client = AsyncClient()
        await client.aforce_login(user=self.docket_only.user)
        response = await client.post(
            reverse("block_item"),
            data={"id": self.cluster.pk, "type": "cluster"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

    async def test_block_docket_allowed_with_permission(self) -> None:
        """Users with change_docket should be able to block a docket."""
        client = AsyncClient()
        await client.aforce_login(user=self.docket_only.user)
        response = await client.post(
            reverse("block_item"),
            data={"id": self.cluster.docket.pk, "type": "docket"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

    async def _block_docket_with_htmx(
        self, user: User
    ) -> _MonkeyPatchedASGIResponse:
        """Posts an htmx request to block the fixture docket as user."""
        client = AsyncClient()
        await client.aforce_login(user=user)
        return await client.post(
            reverse("block_item"),
            data={"id": self.cluster.docket.pk, "type": "docket"},
            headers={"HX-Request": "true"},
        )

    async def test_htmx_request_blocks_docket(self) -> None:
        """An htmx request from a user with change_docket blocks the docket."""
        await self._block_docket_with_htmx(self.docket_only.user)

        await self.cluster.docket.arefresh_from_db()
        self.assertTrue(self.cluster.docket.blocked)

    async def test_htmx_response_fills_the_docket_swap_targets(self) -> None:
        """An htmx request is answered with out-of-band swaps for the badge and status nodes of the blocked docket."""
        response = await self._block_docket_with_htmx(self.docket_only.user)

        docket_pk = self.cluster.docket.pk
        swaps = {
            el.get("id"): el.get("hx-swap-oob")
            for el in fragments_fromstring(response.content.decode())
        }
        self.assertEqual(
            swaps,
            {
                f"docket-block-{docket_pk}": "innerHTML",
                f"docket-block-status-{docket_pk}": "innerHTML",
            },
        )

    async def test_htmx_response_badge_takes_the_button_id(self) -> None:
        """The badge swapped in carries the Block button's id and is focusable from script, so htmx can move focus to it."""
        response = await self._block_docket_with_htmx(self.docket_only.user)

        docket_pk = self.cluster.docket.pk
        target, _ = fragments_fromstring(response.content.decode())
        self.assertEqual(
            [
                (el.get("id"), el.get("tabindex"))
                for el in target.iterdescendants()
            ],
            [(f"docket-block-control-{docket_pk}", "-1")],
        )

    async def test_htmx_request_must_be_a_post(self) -> None:
        """An htmx request with another method gets a 405."""
        client = AsyncClient()
        await client.aforce_login(user=self.docket_only.user)
        response = await client.get(
            reverse("block_item"), headers={"HX-Request": "true"}
        )

        self.assertEqual(response.status_code, HTTPStatus.METHOD_NOT_ALLOWED)

    async def test_htmx_request_denied_without_permission(self) -> None:
        """An htmx request from a user without change_docket gets a 403 and leaves the docket unblocked."""
        response = await self._block_docket_with_htmx(self.viewer.user)

        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        await self.cluster.docket.arefresh_from_db()
        self.assertFalse(self.cluster.docket.blocked)


class TestAdminButtonsVisibility(TestCase):
    """Test that admin buttons are shown or hidden based on user permissions across the opinion, docket, and RECAP document pages."""

    @classmethod
    def setUpTestData(cls) -> None:
        court = CourtFactory(id="ca3")
        cls.docket = DocketFactory(
            court=court, source=Docket.RECAP, case_name="Foo v. Bar"
        )
        cls.de = DocketEntryFactory(docket=cls.docket)
        cls.rd = RECAPDocumentFactory(docket_entry=cls.de)
        cls.cluster = OpinionClusterWithChildrenAndParentsFactory(
            docket=DocketFactory(court=court, case_name="Jane v. Doe"),
            case_name="Jane v. Doe",
            date_filed=date(2020, 1, 1),
        )

        # User with view only permissions
        cls.viewer = UserProfileWithParentsFactory(
            user__username="viewer",
            user__password=make_password("password"),
            user__is_staff=True,
        )
        view_perms = Permission.objects.filter(
            codename__in=[
                "view_docket",
                "view_opinioncluster",
                "view_opinion",
                "view_docketentry",
                "view_recapdocument",
            ]
        )
        cls.viewer.user.user_permissions.add(*view_perms)

        # User with view + change permissions
        cls.editor = UserProfileWithParentsFactory(
            user__username="editor",
            user__password=make_password("password"),
            user__is_staff=True,
        )
        change_perms = Permission.objects.filter(
            codename__in=[
                "view_docket",
                "change_docket",
                "view_opinioncluster",
                "change_opinioncluster",
                "view_opinion",
                "change_opinion",
                "view_docketentry",
                "change_docketentry",
                "view_recapdocument",
                "change_recapdocument",
            ]
        )
        cls.editor.user.user_permissions.add(*change_perms)

        # User with only docket permissions
        cls.docket_only = UserProfileWithParentsFactory(
            user__username="docket_only",
            user__password=make_password("password"),
            user__is_staff=True,
        )
        docket_perms = Permission.objects.filter(
            codename__in=["view_docket", "change_docket"]
        )
        cls.docket_only.user.user_permissions.add(*docket_perms)

    def _get_opinion_url(self) -> str:
        return reverse(
            "view_case",
            args=[self.cluster.pk, self.cluster.slug],
        )

    def _get_docket_url(self) -> str:
        return reverse(
            "view_docket",
            args=[self.docket.pk, self.docket.slug],
        )

    def _get_recap_doc_url(self) -> str:
        return reverse(
            "view_recap_document",
            kwargs={
                "docket_id": self.docket.pk,
                "doc_num": self.rd.document_number,
                "slug": self.docket.slug,
            },
        )

    def _admin_url(self, route: str, pk: int) -> str:
        """Build a resolved admin URL for assertion checks."""
        return reverse(f"admin:{route}", args=[pk])

    async def test_opinion_page_viewer_sees_admin_buttons(self) -> None:
        """Users with view permissions should see Docket, Cluster, and Opinion buttons but not the Block button."""
        await self.async_client.aforce_login(self.viewer.user)
        r = await self.async_client.get(self._get_opinion_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.cluster.docket.pk
        )
        cluster_edit_url = self._admin_url(
            "search_opinioncluster_change", self.cluster.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertContains(r, cluster_edit_url)
        self.assertContains(r, "/admin/search/opinion/")
        self.assertNotContains(r, "block-item")

    async def test_opinion_page_editor_sees_block_button(self) -> None:
        """Users with change permissions should see the Block button."""
        await self.async_client.aforce_login(self.editor.user)
        r = await self.async_client.get(self._get_opinion_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.cluster.docket.pk
        )
        cluster_edit_url = self._admin_url(
            "search_opinioncluster_change", self.cluster.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertContains(r, cluster_edit_url)
        self.assertContains(r, "block-item")

    async def test_opinion_page_docket_only_sees_docket_button(self) -> None:
        """Users with only docket permissions should see the Docket button but not Cluster, Opinion, or Block buttons."""
        await self.async_client.aforce_login(self.docket_only.user)
        r = await self.async_client.get(self._get_opinion_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.cluster.docket.pk
        )
        cluster_edit_url = self._admin_url(
            "search_opinioncluster_change", self.cluster.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertNotContains(r, cluster_edit_url)
        self.assertNotContains(r, "/admin/search/opinion/")
        self.assertNotContains(r, "block-item")

    async def test_docket_page_viewer_sees_edit_no_block(self) -> None:
        """Users with view-only permissions should see Edit Docket but not the Block button."""
        await self.async_client.aforce_login(self.viewer.user)
        r = await self.async_client.get(self._get_docket_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.docket.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertNotContains(r, "block-item")

    async def test_docket_page_editor_sees_block_button(self) -> None:
        """Users with change_docket should see the Block button."""
        await self.async_client.aforce_login(self.editor.user)
        r = await self.async_client.get(self._get_docket_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.docket.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertContains(r, "block-item")

    async def test_recap_page_viewer_sees_admin_buttons(self) -> None:
        """Users with view permissions should see Docket, Docket Entry, and RECAP Document buttons."""
        await self.async_client.aforce_login(self.viewer.user)
        r = await self.async_client.get(self._get_recap_doc_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.docket.pk
        )
        de_edit_url = self._admin_url("search_docketentry_change", self.de.pk)
        rd_edit_url = self._admin_url(
            "search_recapdocument_change", self.rd.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertContains(r, de_edit_url)
        self.assertContains(r, rd_edit_url)

    async def test_recap_page_editor_sees_all_buttons(self) -> None:
        """Users with change permissions should see all buttons."""
        await self.async_client.aforce_login(self.editor.user)
        r = await self.async_client.get(self._get_recap_doc_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.docket.pk
        )
        de_edit_url = self._admin_url("search_docketentry_change", self.de.pk)
        rd_edit_url = self._admin_url(
            "search_recapdocument_change", self.rd.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertContains(r, de_edit_url)
        self.assertContains(r, rd_edit_url)

    async def test_recap_page_docket_only_sees_docket_button(self) -> None:
        """Users with only docket permissions should see the Docket button but not Docket Entry or RECAP Document buttons."""
        await self.async_client.aforce_login(self.docket_only.user)
        r = await self.async_client.get(self._get_recap_doc_url())
        docket_edit_url = self._admin_url(
            "search_docket_change", self.docket.pk
        )
        de_edit_url = self._admin_url("search_docketentry_change", self.de.pk)
        rd_edit_url = self._admin_url(
            "search_recapdocument_change", self.rd.pk
        )
        self.assertContains(r, docket_edit_url)
        self.assertNotContains(r, de_edit_url)
        self.assertNotContains(r, rd_edit_url)


class DocketEntryFileDownload(TestCase):
    """Test Docket entries File Download and required functions."""

    def setUp(self) -> None:
        court = CourtFactory(id="ca5", jurisdiction="F")
        # Main docket to test
        docket = DocketFactory(
            court=court,
            case_name="Foo v. Bar",
            docket_number="12-11111",
            pacer_case_id="12345",
        )

        de1 = DocketEntryFactory(
            docket=docket,
            entry_number=506581111,
        )
        RECAPDocumentFactory(
            docket_entry=de1,
            pacer_doc_id="00506581111",
            document_number="00506581111",
            document_type=RECAPDocument.PACER_DOCUMENT,
        )
        de1_2 = DocketEntryFactory(
            docket=docket,
            entry_number=1,
        )
        RECAPDocumentFactory(
            docket_entry=de1_2,
            pacer_doc_id="00506581111",
            document_number="1",
            document_type=RECAPDocument.PACER_DOCUMENT,
        )

        de2 = DocketEntryFactory(
            docket=docket,
            entry_number=2,
            description="Lorem ipsum dolor sit amet",
        )
        RECAPDocumentFactory(
            docket_entry=de2,
            pacer_doc_id="",
            document_number="2",
            document_type=RECAPDocument.PACER_DOCUMENT,
        )

        de3 = DocketEntryFactory(
            docket=docket,
            entry_number=506582222,
        )
        RECAPDocumentFactory(
            docket_entry=de3,
            pacer_doc_id="00506582222",
            document_number="3",
            document_type=RECAPDocument.ATTACHMENT,
            attachment_number=1,
        )
        RECAPDocumentFactory(
            docket_entry=de3,
            description="Document attachment",
            document_type=RECAPDocument.ATTACHMENT,
            document_number="3",
            attachment_number=2,
        )
        # Create extra docket and docket entries to make sure it only fetch
        # required docket_entries
        docket1 = DocketFactory(
            court=court,
            case_name="Test v. Test1",
            docket_number="12-222222",
            pacer_case_id="12345",
        )
        de4 = DocketEntryFactory(
            docket=docket1,
            entry_number=506582222,
        )
        RECAPDocumentFactory(
            docket_entry=de4,
            pacer_doc_id="00506582222",
            document_number="005506582222",
            document_type=RECAPDocument.PACER_DOCUMENT,
        )
        self.mocked_docket = docket
        self.mocked_extra_docket = docket1
        self.mocked_docket_entries = [de1, de1_2, de2, de3]
        self.mocked_extra_docket_entries = [de4]

        request_factory = RequestFactory()
        self.request = request_factory.get("/mock-url/")
        self.user = UserFactory.create(
            username="learned",
            email="learnedhand@scotus.gov",
        )
        self.request.auser = AsyncMock(return_value=self.user)

    def tearDown(self) -> None:
        # Clear all test data
        Docket.objects.all().delete()
        DocketEntry.objects.all().delete()
        RECAPDocument.objects.all().delete()
        User.objects.all().delete()

    async def test_fetch_docket_entries(self) -> None:
        """Verify that fetch entries function returns right docket_entries."""
        res = await fetch_docket_entries(self.mocked_docket)
        self.assertEqual(await res.acount(), len(self.mocked_docket_entries))
        self.assertTrue(await res.acontains(self.mocked_docket_entries[0]))
        self.assertFalse(
            await res.acontains(self.mocked_extra_docket_entries[0])
        )

    def test_generate_docket_entries_csv_data(self) -> None:
        """Verify str with csv data is created. Check column and data entry."""
        res = generate_docket_entries_csv_data(self.mocked_docket_entries)
        res_lines = res.split("\r\n")
        res_line_data = res_lines[1].split(",")
        self.assertEqual(res[:16], '"docketentry_id"')
        self.assertEqual(res_line_data[1], '"506581111"')

        # Checks if the number of values in each CSV row matches the expected
        # number of columns.

        # Compute the expected number of columns by combining the columns from
        # the docket entry and recap documents
        docket_entry = self.mocked_docket_entries[0]
        de_columns = docket_entry.get_csv_columns(get_column_name=True)
        rd_columns = docket_entry.recap_documents.first().get_csv_columns(
            get_column_name=True
        )
        column_count = len(de_columns + rd_columns)

        # Iterate over each line in the generated CSV data and count the number
        # of values.
        rows = [
            len(re.findall('"([^"]*)"', line)) == column_count
            for line in res_lines
            if line
        ]
        # Assert that all rows have the expected number of values.
        self.assertTrue(
            all(rows),
            "One or more rows of the CSV file has more values than expected",
        )

    @mock.patch("cl.opinion_page.utils.user_has_alert")
    @mock.patch("cl.opinion_page.utils.core_docket_data")
    @mock.patch("cl.opinion_page.utils.generate_docket_entries_csv_data")
    def test_view_download_docket_entries_csv(
        self,
        mock_download_function: MagicMock,
        mock_core_docket_data: MagicMock,
        mock_user_has_alert: MagicMock,
    ) -> None:
        """Test download_docket_entries_csv returns csv content."""
        mock_download_function.return_value = (
            '"col1","col2","col3"\r\n"value1","value2","value3"'
        )
        mock_user_has_alert.return_value = False
        mock_core_docket_data.return_value = (
            self.mocked_docket,
            {
                "docket": self.mocked_docket,
                "title": "title",
                "note_form": "note_form",
                "has_alert": mock_user_has_alert.return_value,
                "timezone": "EST",
                "private": True,
            },
        )

        self.client.login(username=self.user.username, password="password")

        response = self.client.get(
            reverse(
                "view_download_docket",
                kwargs={"docket_id": self.mocked_docket.id},
            )
        )
        self.assertEqual(response["Content-Type"], "text/csv")

    def test_redirect_anonymous_users(self) -> None:
        download_path = reverse(
            "view_download_docket", kwargs={"docket_id": self.mocked_docket.id}
        )
        redirect_path = f"{reverse('sign-in')}?next={download_path}"
        response = self.client.get(download_path)
        self.assertRedirects(response, redirect_path)

    @mock.patch(
        "django_ratelimit.decorators.is_ratelimited", return_value=False
    )
    def test_anonymous_requests_do_not_count_against_limit(
        self, mock_is_ratelimited: MagicMock
    ) -> None:
        """Only signed-in requests may count against the shared export limit.

        Anonymous requests are sent to sign in first.
        """
        download_path = reverse(
            "view_download_docket", kwargs={"docket_id": self.mocked_docket.id}
        )
        response = self.client.get(download_path)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        mock_is_ratelimited.assert_not_called()

        self.client.login(username=self.user.username, password="password")
        self.client.get(download_path)
        mock_is_ratelimited.assert_called_once()

    def test_csv_export_keeps_entries_without_documents(self) -> None:
        """Does an entry without documents get its own row, with empty document columns, for RECAP and SCOTUS too, with the header taken from the first entry that has a document?"""
        cases = {
            "RECAP": (
                "cand",
                Docket.RECAP,
                DocketEntryFactory,
                RECAPDocumentFactory,
                "recapdocument_id",
            ),
            "SCOTUS": (
                "scotus",
                Docket.SCRAPER,
                SCOTUSDocketEntryFactory,
                SCOTUSDocumentFactory,
                "scotusdocument_id",
            ),
        }
        for name, (
            court_id,
            source,
            entry_factory,
            document_factory,
            document_id_column,
        ) in cases.items():
            with self.subTest(source=name):
                docket = DocketFactory(
                    court=CourtFactory(id=court_id, jurisdiction="F"),
                    source=source,
                )
                empty_entry = entry_factory(docket=docket)
                entry = entry_factory(docket=docket)
                document = document_factory(docket_entry=entry)

                header, *rows = csv.reader(
                    io.StringIO(
                        generate_docket_entries_csv_data([empty_entry, entry])
                    )
                )

                self.assertEqual(
                    [row[0] for row in rows],
                    [str(empty_entry.pk), str(entry.pk)],
                )
                empty_row, entry_row = rows
                self.assertEqual(len(empty_row), len(header))
                self.assertEqual(
                    empty_row[header.index(document_id_column)], ""
                )
                self.assertEqual(
                    entry_row[header.index(document_id_column)],
                    str(document.pk),
                )

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_csv_export_scotus_docket_waffle"
    )
    @override_flag("scotus_docket_page", active=True)
    def test_csv_export_for_scotus_docket(self) -> None:
        """A SCOTUS docket exports its entries and their documents."""
        scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        scotus_docket = DocketFactory(
            court=scotus_court, source=Docket.SCRAPER
        )
        entry = SCOTUSDocketEntryFactory(docket=scotus_docket)
        document = SCOTUSDocumentFactory(
            docket_entry=entry,
            filepath_local="scotus/test.pdf",
            ocr_status=SCOTUSDocument.OCR_COMPLETE,
            sha1="a" * 40,
        )
        self.client.login(username=self.user.username, password="password")

        response = self.client.get(
            reverse(
                "view_download_docket",
                kwargs={"docket_id": scotus_docket.id},
            )
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        header, row = csv.reader(io.StringIO(response.content.decode()))
        self.assertEqual(header[0], "scotusdocketentry_id")
        self.assertEqual(row[0], str(entry.pk))
        self.assertEqual(row[header.index("scotusdocument_url")], document.url)
        self.assertEqual(
            row[header.index("scotusdocument_filepath_local")],
            "https://storage.courtlistener.com/scotus/test.pdf",
        )
        self.assertEqual(
            row[header.index("scotusdocument_ocr_status")], "OCR Complete"
        )
        self.assertEqual(row[header.index("scotusdocument_sha1")], "a" * 40)

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_csv_export_scotus_docket_order_waffle"
    )
    @override_flag("scotus_docket_page", active=True)
    def test_csv_export_for_scotus_docket_is_oldest_first(self) -> None:
        """SCOTUS entries export oldest first, like RECAP entries, even though SCOTUSDocketEntry's default ordering is newest first."""
        scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        scotus_docket = DocketFactory(
            court=scotus_court, source=Docket.SCRAPER
        )
        older = SCOTUSDocketEntryFactory(
            docket=scotus_docket, sequence_number="2024-01-01.001"
        )
        newer = SCOTUSDocketEntryFactory(
            docket=scotus_docket, sequence_number="2024-01-02.001"
        )
        SCOTUSDocumentFactory(docket_entry=newer)
        SCOTUSDocumentFactory(docket_entry=older)
        self.client.login(username=self.user.username, password="password")

        response = self.client.get(
            reverse(
                "view_download_docket",
                kwargs={"docket_id": scotus_docket.id},
            )
        )

        _, *rows = csv.reader(io.StringIO(response.content.decode()))
        self.assertEqual(
            [row[0] for row in rows], [str(older.pk), str(newer.pk)]
        )

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_csv_export_texas_docket_waffle"
    )
    @override_flag("texas_docket_page", active=True)
    def test_csv_export_for_texas_docket(self) -> None:
        """A Texas docket exports its entries oldest first, with the TAMES fields and the documents' formatted file path and OCR status."""
        texas_docket = DocketFactory(
            court=CourtFactory(id="tex", jurisdiction="S"),
            source=Docket.SCRAPER,
        )
        newer = TexasDocketEntryFactory(
            docket=texas_docket,
            sequence_number="2026-10-02.001",
            entry_type="Motion disposed",
            disposition="Granted",
        )
        older = TexasDocketEntryFactory(
            docket=texas_docket, sequence_number="2026-10-01.001"
        )
        TexasDocumentFactory(docket_entry=newer)
        document = TexasDocumentFactory(
            docket_entry=older,
            url="https://search.txcourts.gov/SearchMedia.aspx?MediaID=1",
            filepath_local="recap/texas.pdf",
            ocr_status=TexasDocument.OCR_COMPLETE,
        )
        self.client.login(username=self.user.username, password="password")

        response = self.client.get(
            reverse(
                "view_download_docket",
                kwargs={"docket_id": texas_docket.id},
            )
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        header, *rows = csv.reader(io.StringIO(response.content.decode()))
        self.assertEqual(header[0], "texasdocketentry_id")
        self.assertEqual(
            [row[0] for row in rows], [str(older.pk), str(newer.pk)]
        )
        first, second = rows
        self.assertEqual(
            first[header.index("texasdocument_url")], document.url
        )
        self.assertEqual(
            first[header.index("texasdocument_filepath_local")],
            "https://storage.courtlistener.com/recap/texas.pdf",
        )
        self.assertEqual(
            first[header.index("texasdocument_ocr_status")], "OCR Complete"
        )
        self.assertEqual(
            second[header.index("texasdocketentry_entry_type")],
            "Motion disposed",
        )
        self.assertEqual(
            second[header.index("texasdocketentry_disposition")], "Granted"
        )

    def test_csv_export_keeps_texas_entries_without_documents(self) -> None:
        """Most TAMES entries have no attachment: does each still get a row, with empty document columns, next to the entries that have documents?"""
        texas_docket = DocketFactory(
            court=CourtFactory(id="tex", jurisdiction="S"),
            source=Docket.SCRAPER,
        )
        notice = TexasDocketEntryFactory(
            docket=texas_docket,
            sequence_number="2026-10-01.001",
            entry_type="Notice of appearance",
        )
        brief = TexasDocketEntryFactory(
            docket=texas_docket, sequence_number="2026-10-02.001"
        )
        document = TexasDocumentFactory(docket_entry=brief)

        header, *rows = csv.reader(
            io.StringIO(generate_docket_entries_csv_data([notice, brief]))
        )

        self.assertEqual(
            [row[0] for row in rows], [str(notice.pk), str(brief.pk)]
        )
        notice_row, brief_row = rows
        self.assertEqual(len(notice_row), len(header))
        self.assertEqual(
            notice_row[header.index("texasdocketentry_entry_type")],
            "Notice of appearance",
        )
        self.assertEqual(notice_row[header.index("texasdocument_id")], "")
        self.assertEqual(
            brief_row[header.index("texasdocument_id")], str(document.pk)
        )

    @override_settings(
        WAFFLE_CACHE_PREFIX="test_csv_export_florida_docket_waffle"
    )
    @override_flag("florida_docket_page", active=True)
    def test_csv_export_for_florida_docket(self) -> None:
        """A Florida docket exports every entry oldest first, with its Florida filing day and status label, and the documents' formatted file path, without the ACIS URL that needs a token."""
        florida_docket = DocketFactory(
            court=CourtFactory(id="fla", jurisdiction="S"),
            source=Docket.SCRAPER,
        )
        stricken = florida_entry(
            docket=florida_docket,
            # 12:30 AM on Jan. 6 in Florida, 5:30 AM in UTC.
            date_filed=florida_time(2026, 1, 6, 5, 30),
            status=FloridaDocketEntry.STATUS_STRICKEN,
        )
        # 11:30 PM on Jan. 4 in Florida, already Jan. 5 in UTC.
        notice = florida_entry(
            docket=florida_docket,
            date_filed=florida_time(2026, 1, 5, 4, 30),
            entry_name="Notice - Notice",
        )
        document = FloridaDocumentFactory(
            docket_entry=stricken,
            filepath_local="recap/florida.pdf",
            ocr_status=FloridaDocument.OCR_COMPLETE,
        )
        self.client.login(username=self.user.username, password="password")

        response = self.client.get(
            reverse(
                "view_download_docket",
                kwargs={"docket_id": florida_docket.id},
            )
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        header, *rows = csv.reader(io.StringIO(response.content.decode()))
        self.assertEqual(header[0], "floridadocketentry_id")
        self.assertNotIn("floridadocument_url", header)
        self.assertEqual(
            [row[0] for row in rows], [str(notice.pk), str(stricken.pk)]
        )
        notice_row, stricken_row = rows
        self.assertEqual(
            notice_row[header.index("floridadocketentry_date_filed")],
            "2026-01-04",
        )
        self.assertEqual(
            notice_row[header.index("floridadocketentry_entry_name")],
            "Notice - Notice",
        )
        self.assertEqual(notice_row[header.index("floridadocument_id")], "")
        self.assertEqual(
            stricken_row[header.index("floridadocketentry_status")],
            "Stricken",
        )
        self.assertEqual(
            stricken_row[header.index("floridadocument_id")], str(document.pk)
        )
        self.assertEqual(
            stricken_row[header.index("floridadocument_filepath_local")],
            "https://storage.courtlistener.com/recap/florida.pdf",
        )
        self.assertEqual(
            stricken_row[header.index("floridadocument_ocr_status")],
            "OCR Complete",
        )

    def test_csv_export_is_the_same_with_placeholders(self) -> None:
        """Does giving placeholders to the entries without documents leave the export as it was, whether or not another entry has a real document?"""
        docket = DocketFactory(
            court=CourtFactory(id="fla", jurisdiction="S"),
            source=Docket.SCRAPER,
        )
        empty_entry = florida_entry(docket=docket)
        entry = florida_entry(docket=docket)
        FloridaDocumentFactory(docket_entry=entry)
        cases = {
            "only empty entries": [empty_entry],
            "with a real document": [empty_entry, entry],
        }
        before = {
            name: generate_docket_entries_csv_data(entries)
            for name, entries in cases.items()
        }

        FloridaDocument.objects.create(docket_entry=empty_entry)

        for name, entries in cases.items():
            with self.subTest(name):
                self.assertEqual(
                    generate_docket_entries_csv_data(entries), before[name]
                )


class DocketFeedTest(TestCase):
    """Does the docket RSS feed render the right content for RECAP, SCOTUS and Texas?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a RECAP, a SCOTUS and a Texas docket, plus an empty SCOTUS docket."""
        cls.texas_docket = DocketFactory(
            court=CourtFactory(id="tex", jurisdiction="S"),
            docket_number="26-0999",
        )
        cls.recap_court = CourtFactory(id="ca5", jurisdiction="F")
        cls.recap_docket = DocketFactory(
            court=cls.recap_court, docket_number="1:23-cv-456"
        )
        cls.scotus_court = CourtFactory(id="scotus", jurisdiction="F")
        cls.scotus_docket = DocketFactory(
            court=cls.scotus_court, docket_number="23-456"
        )
        # A SCOTUS docket that never gets entries, for the empty-feed test.
        cls.empty_scotus_docket = DocketFactory(
            court=cls.scotus_court, docket_number="23-457"
        )

    def setUp(self) -> None:
        """Clear the cached feed of every docket the tests read."""
        for docket in (
            self.recap_docket,
            self.scotus_docket,
            self.empty_scotus_docket,
            self.texas_docket,
        ):
            clear_docket_feed_cache(docket)

    async def get_feed(self, docket: Docket):
        return await self.async_client.get(
            reverse("docket_feed", kwargs={"docket_id": docket.id})
        )

    async def test_recap_entry_with_main_document_renders_full_entry(
        self,
    ) -> None:
        de = await sync_to_async(DocketEntryFactory)(
            docket=self.recap_docket,
            entry_number=5,
            date_filed="2024-01-01",
            description="",
        )
        await sync_to_async(RECAPDocumentFactory)(
            docket_entry=de,
            document_number="5",
            description="Motion to dismiss",
            filepath_local="recap/test.pdf",
        )
        r = await self.get_feed(self.recap_docket)
        body = r.content.decode()
        self.assertIn("Entry #5", body)
        self.assertIn("Motion to dismiss", body)
        self.assertIn("storage.courtlistener.com/recap/test.pdf", body)
        self.assertIn('type="application/pdf"', body)

    async def test_texas_entry_enclosure_names_the_stored_format(
        self,
    ) -> None:
        """Does a Texas entry, which has no entry number, link its stored document as an enclosure, typed by the file's format rather than as a PDF?"""
        for filepath_local, mime_type in (
            ("texas/test.mp3", "audio/mpeg"),
            ("texas/test.html", "application/octet-stream"),
        ):
            with self.subTest(filepath_local=filepath_local):
                # Every subtest reads the same docket's cached feed.
                clear_docket_feed_cache(self.texas_docket)
                await TexasDocketEntry.objects.filter(
                    docket=self.texas_docket
                ).adelete()
                await sync_to_async(TexasDocumentFactory)(
                    docket_entry=await sync_to_async(TexasDocketEntryFactory)(
                        docket=self.texas_docket, date_filed=date(2026, 10, 1)
                    ),
                    filepath_local=filepath_local,
                )
                body = (
                    await self.get_feed(self.texas_docket)
                ).content.decode()
                self.assertIn(
                    f"storage.courtlistener.com/{filepath_local}", body
                )
                self.assertIn(f'type="{mime_type}"', body)
                self.assertNotIn('type="None"', body)

    async def test_texas_document_without_local_file_uses_tames_url(
        self,
    ) -> None:
        """Without a stored file, does a Texas entry's enclosure link to the document on TAMES?"""
        await sync_to_async(TexasDocumentFactory)(
            docket_entry=await sync_to_async(TexasDocketEntryFactory)(
                docket=self.texas_docket, date_filed=date(2026, 10, 2)
            ),
            filepath_local="",
            url="https://search.txcourts.gov/SearchMedia.aspx?MediaID=1",
        )
        body = (await self.get_feed(self.texas_docket)).content.decode()
        self.assertIn(
            'href="https://search.txcourts.gov/SearchMedia.aspx?MediaID=1"',
            body,
        )
        self.assertIn('rel="enclosure"', body)

    async def test_texas_entry_without_documents_has_no_enclosure(
        self,
    ) -> None:
        """Does a Texas entry without documents get no enclosure?"""
        await sync_to_async(TexasDocketEntryFactory)(
            docket=self.texas_docket, date_filed=date(2026, 10, 3)
        )
        body = (await self.get_feed(self.texas_docket)).content.decode()
        self.assertIn("Entry from 2026-10-03", body)
        self.assertNotIn('rel="enclosure"', body)

    async def test_recap_attachment_only_entry_falls_back_to_entry_description(
        self,
    ) -> None:
        de = await sync_to_async(DocketEntryFactory)(
            docket=self.recap_docket,
            entry_number=6,
            date_filed="2024-01-02",
            description="Attachment-only entry",
        )
        await sync_to_async(RECAPDocumentFactory)(
            docket_entry=de,
            document_type=RECAPDocument.ATTACHMENT,
            attachment_number=1,
            document_number="6",
        )
        r = await self.get_feed(self.recap_docket)
        body = r.content.decode()
        self.assertIn("Attachment-only entry", body)
        self.assertNotIn('rel="enclosure"', body)

    async def test_recap_minute_entry_has_no_enclosure(self) -> None:
        de = await sync_to_async(DocketEntryFactory)(
            docket=self.recap_docket,
            entry_number=None,
            date_filed="2024-01-03",
        )
        r = await self.get_feed(self.recap_docket)
        body = r.content.decode()
        self.assertIn(f"Minute entry from {de.date_filed}", body)
        self.assertNotIn('rel="enclosure"', body)

    async def test_recap_main_document_without_local_file_uses_pacer_fallback(
        self,
    ) -> None:
        de = await sync_to_async(DocketEntryFactory)(
            docket=self.recap_docket, entry_number=7, date_filed="2024-01-04"
        )
        rd = await sync_to_async(RECAPDocumentFactory)(
            docket_entry=de,
            document_number="7",
            filepath_local="",
            pacer_doc_id="998877",
        )
        r = await self.get_feed(self.recap_docket)
        self.assertIn(rd.pacer_url, r.content.decode())

    async def test_recap_entry_without_date_filed_is_excluded(self) -> None:
        await sync_to_async(DocketEntryFactory)(
            docket=self.recap_docket,
            entry_number=8,
            date_filed=None,
            description="Should not appear",
        )
        r = await self.get_feed(self.recap_docket)
        self.assertNotIn("Should not appear", r.content.decode())

    async def test_scotus_entry_with_one_document_renders_full_entry(
        self,
    ) -> None:
        de = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.scotus_docket,
            entry_number=1,
            date_filed="2024-02-01",
            description="",
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=de,
            document_number=1,
            attachment_number=1,
            description="Petition for writ of certiorari",
            filepath_local="scotus/test.pdf",
        )
        r = await self.get_feed(self.scotus_docket)
        body = r.content.decode()
        self.assertIn("Entry #1", body)
        self.assertIn("Petition for writ of certiorari", body)
        self.assertIn("storage.courtlistener.com/scotus/test.pdf", body)

    async def test_scotus_entry_with_multiple_documents_uses_lowest_attachment_number(
        self,
    ) -> None:
        de = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.scotus_docket,
            entry_number=2,
            date_filed="2024-02-02",
            description="",
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=de,
            document_number=2,
            attachment_number=2,
            description="Second document",
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=de,
            document_number=2,
            attachment_number=1,
            description="First document",
        )
        r = await self.get_feed(self.scotus_docket)
        body = r.content.decode()
        self.assertIn("First document", body)
        self.assertNotIn("Second document", body)

    async def test_scotus_entry_with_zero_documents_falls_back_to_entry_description(
        self,
    ) -> None:
        await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.scotus_docket,
            entry_number=3,
            date_filed="2024-02-03",
            description="DISTRIBUTED for Conference",
        )
        r = await self.get_feed(self.scotus_docket)
        body = r.content.decode()
        self.assertIn("DISTRIBUTED for Conference", body)
        self.assertNotIn('rel="enclosure"', body)

    async def test_scotus_document_without_local_file_uses_external_url_fallback(
        self,
    ) -> None:
        de = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.scotus_docket, entry_number=4, date_filed="2024-02-04"
        )
        await sync_to_async(SCOTUSDocumentFactory)(
            docket_entry=de,
            document_number=4,
            attachment_number=1,
            filepath_local="",
            url="https://www.supremecourt.gov/DocketPDF/test.pdf",
        )
        r = await self.get_feed(self.scotus_docket)
        self.assertIn(
            "https://www.supremecourt.gov/DocketPDF/test.pdf",
            r.content.decode(),
        )

    async def test_scotus_entry_without_entry_number_has_no_enclosure(
        self,
    ) -> None:
        de = await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.scotus_docket,
            entry_number=None,
            date_filed="2024-02-06",
        )
        r = await self.get_feed(self.scotus_docket)
        body = r.content.decode()
        self.assertIn(f"Minute entry from {de.date_filed}", body)
        self.assertNotIn('rel="enclosure"', body)

    async def test_scotus_entry_without_date_filed_is_excluded(self) -> None:
        await sync_to_async(SCOTUSDocketEntryFactory)(
            docket=self.scotus_docket,
            entry_number=10,
            date_filed=None,
            description="Should not appear",
        )
        r = await self.get_feed(self.scotus_docket)
        self.assertNotIn("Should not appear", r.content.decode())

    async def test_empty_scotus_docket_renders_valid_empty_feed(self) -> None:
        r = await self.get_feed(self.empty_scotus_docket)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertNotIn("<entry>", r.content.decode())


class CachePageIgnoreParamsTest(TestCase):
    """Test the cache_page_ignore_params decorator."""

    @classmethod
    def setUpTestData(cls) -> None:
        court = CourtFactory(id="ca5", jurisdiction="F")
        cls.docket = DocketFactory(
            court=court,
            case_name="Foo v. Bar",
            docket_number="12-11111",
            pacer_case_id="12345",
        )

    def setUp(self) -> None:
        r = get_redis_interface("CACHE")
        keys_to_delete = r.keys(":1:custom.views.decorator.cache*")
        if keys_to_delete:
            r.delete(*keys_to_delete)

    def test_cache_view_docket_feed(self) -> None:
        """Confirm that cache_page_ignore_params can cache a view while ignoring the GET params from the URL."""
        base_url = reverse(
            "docket_feed",
            kwargs={"docket_id": self.docket.id},
        )

        # Request docket/<int:docket_id>/feed/
        # Response returned from DB.
        with CaptureQueriesContext(connection) as queries:
            response = async_to_sync(self.async_client.get)(base_url)
            self.assertGreater(
                len(queries), 0, "Expected more than 0 queries."
            )
        self.assertEqual(
            200,
            response.status_code,
            msg="Did not get 200 OK status code for podcasts.",
        )

        # Request docket/<int:docket_id>/feed/?ts=12345
        # Response returned from cache.
        with CaptureQueriesContext(connection) as queries:
            response = async_to_sync(self.async_client.get)(
                base_url, {"ts": 12345}
            )
            self.assertEqual(
                len(queries), 0, "Expected 0 queries for cached response."
            )
        self.assertEqual(
            200,
            response.status_code,
            msg="Did not get 200 OK status code for podcasts.",
        )
        self.assertIn("Cache-Control", response.headers)
        self.assertEqual(response.headers["Cache-Control"], "max-age=300")
        self.assertIn("Expires", response.headers)
        self.assertIn(self.docket.case_name, response.content.decode())


class ClusterRedirectionTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.deleted_cluster_id = 99999999
        cls.redirected_cluster = OpinionClusterWithParentsFactory.create(
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            citation_count=1,
            date_filed=datetime.date.today(),
        )
        ClusterRedirection.objects.create(
            cluster=cls.redirected_cluster,
            deleted_cluster_id=cls.deleted_cluster_id,
            reason=ClusterRedirection.DUPLICATE,
        )

    def test_cluster_redirection(self) -> None:
        """Can we permanently redirect a deleted cluster to an existing one?"""
        deleted_cluster_url = reverse(
            "view_case", kwargs={"pk": self.deleted_cluster_id, "_": "test"}
        )

        response = self.client.get(deleted_cluster_url)

        expected_redirect_url = reverse(
            "view_case",
            kwargs={"pk": self.redirected_cluster.pk, "_": "test"},
        )

        self.assertRedirects(
            response,
            expected_redirect_url,
            status_code=301,
        )


class BuildIdbRowsTest(SimpleTestCase):
    """Test the build_idb_rows helper function."""

    def test_every_field_gets_a_row(self) -> None:
        """One row per IDB field, Office Number first and Pro Se last."""
        rows = build_idb_rows(FjcIntegratedDatabaseFactory.build())
        self.assertEqual(len(rows), 28)
        self.assertEqual(rows[0]["label"], "Office Number")
        self.assertEqual(rows[-1]["label"], "Pro Se")

    def test_values_are_display_ready(self) -> None:
        """Dates use the site format, choice fields show their label, coded fields show code and label, False and 0 are values, and unset fields fall back."""
        idb_data = FjcIntegratedDatabaseFactory.build(
            office="3",
            origin=FjcIntegratedDatabase.ORIG,
            date_filed=date(2016, 4, 21),
            jurisdiction=None,
            class_action=False,
            monetary_demand=0,
            pro_se=FjcIntegratedDatabase.PRO_SE_NONE,
        )
        values = {
            row["label"]: row["value"] for row in build_idb_rows(idb_data)
        }
        self.assertEqual(values["Office Number"], "3")
        self.assertEqual(values["Origin"], "(1) Original Proceeding")
        self.assertEqual(values["Date Filed"], "April 21, 2016")
        self.assertEqual(values["Jurisdiction"], "Not Provided")
        self.assertEqual(values["Class Action Status"], "False")
        self.assertEqual(values["Monetary Demand"], "0")
        self.assertEqual(values["Date Terminated"], "Not Provided")
        self.assertEqual(
            values["Pro Se"], "No pro se plaintiffs or defendants"
        )

    def test_judgment_missing_codes_fall_back(self) -> None:
        """Judgment shows "Not Provided" for the FJC missing-data codes, the label for a known choice and the raw number for an unknown code."""
        cases = [
            (0, "Not Provided"),
            (-8, "Not Provided"),
            (FjcIntegratedDatabase.PLAINTIFF, "Plaintiff"),
            (9, "9"),
        ]
        for judgment, expected in cases:
            with self.subTest(judgment=judgment):
                idb_data = FjcIntegratedDatabaseFactory.build(
                    judgment=judgment
                )
                values = {
                    row["label"]: row["value"]
                    for row in build_idb_rows(idb_data)
                }
                self.assertEqual(values["Judgment"], expected)

    def test_hints_are_safe_markup_with_the_choices(self) -> None:
        """Hints carry their links unescaped and list the field's choices."""
        hints = {
            row["label"]: row.get("hint")
            for row in build_idb_rows(FjcIntegratedDatabaseFactory.build())
        }
        self.assertIsInstance(hints["Office Number"], SafeString)
        self.assertIn("<a ", hints["Office Number"])
        self.assertIn(
            "Denied or Granted", hints["Termination Class Action Status"]
        )
        self.assertIn(
            "Formal Arbitration Program", hints["Arbitration at Filing"]
        )
        self.assertIsNone(hints["Date Filed"])


class BuildDocketMetadataTest(TestCase):
    """Test the build_docket_metadata helper function."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="metd", jurisdiction="FB")

    def test_empty_docket_returns_citation_only(self) -> None:
        """A minimal docket should still return a citation item."""
        docket = DocketFactory(
            court=self.court,
            source=Docket.COLUMBIA,
            assigned_to=None,
            referred_to=None,
        )
        items = build_docket_metadata(docket, "US/Eastern")
        labels = [item["label"] for item in items]
        self.assertIn("Citation", labels)

    def test_metadata_with_judge_link(self) -> None:
        """A docket with an assigned judge should produce a linked item."""
        judge = PersonFactory()
        docket = DocketFactory(
            court=self.court,
            source=Docket.COLUMBIA,
            assigned_to=judge,
        )
        items = build_docket_metadata(docket, "US/Eastern")
        assigned = next(i for i in items if i["label"] == "Assigned To")
        self.assertEqual(assigned["value"], judge.name_full)
        self.assertIn("url", assigned)

    def test_metadata_with_search_link(self) -> None:
        """Fields like cause should produce a nofollow search link."""
        docket = DocketFactory(
            court=self.court,
            source=Docket.COLUMBIA,
            cause="28:1331",
            assigned_to=None,
            referred_to=None,
        )
        items = build_docket_metadata(docket, "US/Eastern")
        cause = next(i for i in items if i["label"] == "Cause")
        self.assertEqual(cause["value"], "28:1331")
        self.assertIn("cause", cause["url"])
        self.assertTrue(cause.get("nofollow"))

        with self.subTest("special characters are URL-encoded"):
            docket_special = DocketFactory(
                court=self.court,
                source=Docket.COLUMBIA,
                cause="Civil Rights & Liberties",
                assigned_to=None,
                referred_to=None,
            )
            items = build_docket_metadata(docket_special, "US/Eastern")
            cause = next(i for i in items if i["label"] == "Cause")
            self.assertIn("%26", cause["url"])
            parsed = parse_qs(urlparse(cause["url"]).query)
            self.assertEqual(parsed["cause"][0], '"Civil Rights & Liberties"')

    def test_recap_docket_explains_last_updated(self) -> None:
        """A RECAP docket's Last Updated item carries a tooltip message.

        The message is safe HTML explaining why the date can lag the latest filing.
        """
        docket = DocketFactory(
            court=self.court,
            source=Docket.RECAP,
            assigned_to=None,
            referred_to=None,
        )
        items = build_docket_metadata(docket, "US/Eastern")
        last_updated = next(i for i in items if i["label"] == "Last Updated")
        message = last_updated["tooltip_message"]
        self.assertIsInstance(message, SafeString)
        self.assertIn("<strong>not</strong>", message)
        self.assertNotIn("has_tooltip", last_updated)


class BuildOriginatingCourtMetadataTest(TestCase):
    """Test the build_originating_court_metadata helper function."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.appellate_court = CourtFactory(id="ca1", jurisdiction="F")
        cls.lower_court = CourtFactory(id="dmd", jurisdiction="FD")

    def test_returns_empty_when_no_og_info(self) -> None:
        """No originating court information yields an empty list."""
        docket = DocketFactory(court=self.appellate_court, source=Docket.RECAP)
        items = build_originating_court_metadata(docket, None)
        self.assertEqual(items, [])

    def test_appealed_from_links_lower_court_docket_number(self) -> None:
        """When the lower court is known, the lower-court docket number renders as a nofollow RECAP search link via data fields — never as a raw HTML string in the value."""
        og_info = OriginatingCourtInformation.objects.create(
            docket_number="1:23-cv-456"
        )
        docket = DocketFactory(
            court=self.appellate_court,
            source=Docket.RECAP,
            appeal_from=self.lower_court,
            originating_court_information=og_info,
        )
        items = build_originating_court_metadata(docket, og_info)
        appealed_from = next(i for i in items if i["label"] == "Appealed From")

        # The displayed value is the lower court name only — no embedded HTML.
        self.assertEqual(appealed_from["label"], "Appealed From")
        self.assertEqual(appealed_from["value"], self.lower_court.short_name)
        self.assertNotIn("<", appealed_from["value"])

        # The lower-court docket number travels as data, not as HTML.
        self.assertEqual(appealed_from["suffix_text"], "1:23-cv-456")
        self.assertIn("docket_number=1:23-cv-456", appealed_from["suffix_url"])
        self.assertIn(
            f"court={self.lower_court.pk}", appealed_from["suffix_url"]
        )
        self.assertTrue(appealed_from["suffix_nofollow"])
        self.assertNotIn("suffix_is_external", appealed_from)

        # An accessible name describes the link's purpose for assistive tech
        # (rendered as aria-label, replacing the prior title attribute).
        self.assertIn("1:23-cv-456", appealed_from["suffix_aria_label"])
        self.assertIn("RECAP", appealed_from["suffix_aria_label"])

        # The message alone turns on the tooltip explaining the search link.
        self.assertIn("RECAP Archive", appealed_from["suffix_tooltip_message"])
        self.assertIn("1:23-cv-456", appealed_from["suffix_tooltip_label"])
        self.assertNotIn("suffix_has_tooltip", appealed_from)

    def test_appealed_from_renders_lower_court_docket_number_as_plain_text(
        self,
    ) -> None:
        """When only the lower court name is known (no FK, no admin link), the lower-court docket number is plain text with no link fields."""
        og_info = OriginatingCourtInformation.objects.create(
            docket_number="42"
        )
        docket = DocketFactory(
            court=self.appellate_court,
            source=Docket.RECAP,
            appeal_from=None,
            appeal_from_str="Some State Court",
            originating_court_information=og_info,
        )
        items = build_originating_court_metadata(docket, og_info)
        appealed_from = next(i for i in items if i["label"] == "Appealed From")

        self.assertEqual(appealed_from["label"], "Appealed From")
        self.assertEqual(appealed_from["value"], "Some State Court")
        self.assertEqual(appealed_from["suffix_text"], "42")
        self.assertNotIn("suffix_url", appealed_from)
        # No link means no search to explain.
        self.assertNotIn("suffix_tooltip_message", appealed_from)


class BuildScotusMetadataTest(TestCase):
    """Test the build_scotus_metadata helper function."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="scotus", jurisdiction="F")
        cls.docket = DocketFactory(court=cls.court, source=Docket.SCRAPER)

    def test_returns_empty_when_no_scotus_metadata(self) -> None:
        self.assertEqual(build_scotus_metadata(None), [])

    def test_renders_capital_case(self) -> None:
        scotus_metadata = ScotusDocketMetadataFactory(
            docket=self.docket, capital_case=True
        )
        items = build_scotus_metadata(scotus_metadata)
        capital_case = next(i for i in items if i["label"] == "Capital Case")
        self.assertEqual(capital_case["value"], "Yes")

    def test_omits_capital_case_when_false(self) -> None:
        scotus_metadata = ScotusDocketMetadataFactory(
            docket=self.docket, capital_case=False
        )
        items = build_scotus_metadata(scotus_metadata)
        self.assertFalse(any(i["label"] == "Capital Case" for i in items))

    def test_renders_linked_with(self) -> None:
        scotus_metadata = ScotusDocketMetadataFactory(
            docket=self.docket, linked_with="No. 23-456"
        )
        items = build_scotus_metadata(scotus_metadata)
        linked_with = next(i for i in items if i["label"] == "Linked With")
        self.assertEqual(linked_with["value"], "No. 23-456")

    def test_renders_questions_presented_url_as_external_link(self) -> None:
        scotus_metadata = ScotusDocketMetadataFactory(
            docket=self.docket,
            questions_presented_url="https://example.com/qp.pdf",
        )
        items = build_scotus_metadata(scotus_metadata)
        qp = next(i for i in items if i["label"] == "Questions Presented")
        self.assertEqual(qp["url"], "https://example.com/qp.pdf")
        self.assertTrue(qp["is_external"])
        # The label itself is the link -- no separate "View" text.
        self.assertTrue(qp.get("is_label_link"))

    def test_renders_questions_presented_file_as_internal_link(self) -> None:
        scotus_metadata = ScotusDocketMetadataFactory(
            docket=self.docket,
            questions_presented_file=SimpleUploadedFile(
                "qp.pdf", b"%PDF-1.4", content_type="application/pdf"
            ),
        )
        items = build_scotus_metadata(scotus_metadata)
        qp = next(i for i in items if i["label"] == "Questions Presented")
        self.assertTrue(qp["url"])
        self.assertTrue(qp.get("is_label_link"))
        self.assertNotIn("is_external", qp)

    def test_omits_questions_presented_url_with_unsafe_scheme(self) -> None:
        """questions_presented_url is ingested straight from the SCOTUS scraper. A invalid URL must never reach the rendered href."""
        scotus_metadata = ScotusDocketMetadataFactory(
            docket=self.docket,
            questions_presented_url="javascript:alert(1)",
        )
        items = build_scotus_metadata(scotus_metadata)
        self.assertFalse(
            any(i["label"] == "Questions Presented" for i in items)
        )


class DocketEntryFilterFormHasFiltersTest(SimpleTestCase):
    """has_filters() tells narrowing params apart from sorting and paging."""

    def test_has_filters(self) -> None:
        cases = {
            "": False,
            "order_by=desc": False,
            "page=2": False,
            "entry_gte=": False,
            "entry_gte=1": True,
            "entry_lte=10": True,
            "filed_after=01/01/2024": True,
            "filed_before=01/01/2024": True,
            # q is not a docket filter: the docket's search boxes submit to
            # the search page.
            "q=motion": False,
            # An invalid value still counts: the user asked for a filter.
            "entry_gte=abc": True,
            "order_by=desc&page=2&filed_after=01/01/2024": True,
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                form = DocketEntryFilterForm(QueryDict(query))
                self.assertEqual(form.has_filters(), expected)


class DocketEntryFilterFormEntryNumbersTest(SimpleTestCase):
    """Do both filter forms drop the "Documents" range for sources whose entries have no entry number?"""

    form_classes = {
        "legacy": DocketEntryFilterForm,
        "v2": forms_v2.DocketEntryFilterForm,
    }

    def test_range_fields_dropped_without_entry_numbers(self) -> None:
        """Are entry_gte/entry_lte gone, and their params ignored, when has_entry_numbers is False?"""
        data = QueryDict("entry_gte=5&entry_lte=10")
        for stack, form_class in self.form_classes.items():
            with self.subTest(stack=stack):
                form = form_class(data, has_entry_numbers=False)
                self.assertTrue(form.is_valid())
                for name in ("entry_gte", "entry_lte"):
                    self.assertNotIn(name, form.fields)
                    self.assertNotIn(name, form.cleaned_data)
                # Ignored params don't count as a filter either, so an
                # empty docket still shows its "no entries yet" message.
                self.assertFalse(form.has_filters())

    def test_range_fields_kept_by_default(self) -> None:
        """Do sources with entry numbers keep the "Documents" range?"""
        for stack, form_class in self.form_classes.items():
            with self.subTest(stack=stack):
                form = form_class(QueryDict("entry_gte=5"))
                self.assertTrue(form.is_valid())
                self.assertEqual(form.cleaned_data["entry_gte"], 5)


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_without_entry_numbers")
class DocketWithoutEntryNumbersTest(TestCase):
    """Does the docket page ignore and hide the "Documents" filter for a source whose entries have no entry number?"""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a docket with three numbered entries, so a filter on entry numbers would visibly drop some."""
        cls.court = CourtFactory(id="nonumbers", jurisdiction="S")
        cls.docket = DocketFactory(court=cls.court)
        DocketEntry.objects.bulk_create(
            [
                DocketEntry(
                    docket=cls.docket,
                    entry_number=n,
                    date_filed=date(2024, 1, n),
                )
                for n in range(1, 4)
            ]
        )

    def test_documents_filter_ignored_and_hidden(self) -> None:
        """Does ?entry_gte=3 leave every entry on the page, with no "Documents" inputs, in both stacks?"""
        # A copy of RECAP without entry numbers stands in for a source like
        # Texas, whose entries have none.
        source = replace(docket_entry_sources.RECAP, has_entry_numbers=False)
        url = reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        with mock.patch.dict(
            docket_entry_sources.BY_COURT_ID, {self.court.pk: source}
        ):
            for new_design in (False, True):
                with (
                    self.subTest(new_design=new_design),
                    override_flag("use_new_design", active=new_design),
                ):
                    r = self.client.get(url, {"entry_gte": "3"})
                    self.assertEqual(r.status_code, HTTPStatus.OK)
                    self.assertEqual(len(r.context["docket_entries"]), 3)
                    content = r.content.decode()
                    self.assertNotIn('name="entry_gte"', content)
                    self.assertNotIn('name="entry_lte"', content)

    def test_entry_number_column_unlabeled(self) -> None:
        """Does each stack drop or hide the "Document Number" label, which would head an always-empty column, only for a source without entry numbers?"""
        url = reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        for has_entry_numbers in (True, False):
            source = replace(
                docket_entry_sources.RECAP,
                has_entry_numbers=has_entry_numbers,
            )
            for new_design in (False, True):
                with (
                    self.subTest(
                        has_entry_numbers=has_entry_numbers,
                        new_design=new_design,
                    ),
                    mock.patch.dict(
                        docket_entry_sources.BY_COURT_ID,
                        {self.court.pk: source},
                    ),
                    override_flag("use_new_design", active=new_design),
                ):
                    content = self.client.get(url).content.decode()
                    # The v2 header's site search also has a "Document
                    # Number" field, so look for the entry list's markup.
                    labels = [
                        '<p class="hidden-xs">Document Number</p>',
                        'shrink-0">Document Number</div>',
                        '<dt class="sr-only">Document Number</dt>',
                    ]
                    self.assertEqual(
                        any(label in content for label in labels),
                        has_entry_numbers,
                    )


class BuildDocketTabsTest(SimpleTestCase):
    """Test the build_docket_tabs helper function."""

    def test_entries_tab_always_present(self) -> None:
        """The entries tab should always be in the list."""
        docket = MagicMock()
        docket.get_absolute_url.return_value = "/docket/1/test/"
        docket.pk = 1
        docket.slug = "test"

        tabs = build_docket_tabs(docket, False, False, False)
        self.assertEqual(len(tabs), 1)
        self.assertEqual(tabs[0]["key"], "entries")

    def test_all_tabs_present(self) -> None:
        """All four tabs should appear when all data exists."""
        docket = MagicMock()
        docket.get_absolute_url.return_value = "/docket/1/test/"
        docket.pk = 1
        docket.slug = "test"

        tabs = build_docket_tabs(docket, True, True, True)
        keys = [t["key"] for t in tabs]
        self.assertEqual(keys, ["entries", "parties", "idb", "authorities"])

    def test_every_tab_has_an_existing_icon(self) -> None:
        """Each tab names an SVG the {% svg %} tag can find, mapped by key."""
        docket = MagicMock()
        docket.get_absolute_url.return_value = "/docket/1/test/"
        docket.pk = 1
        docket.slug = "test"

        tabs = build_docket_tabs(docket, True, True, True)
        icons = {t["key"]: t["icon"] for t in tabs}
        self.assertEqual(
            icons,
            {
                "entries": "square_checklist",
                "parties": "people",
                "idb": "circle_info",
                "authorities": "court",
            },
        )
        for key, icon in icons.items():
            with self.subTest(tab=key):
                self.assertIsNotNone(
                    find(f"svg/{icon}.svg"),
                    msg=f"svg/{icon}.svg is not a static file.",
                )

    def test_conditional_tabs(self) -> None:
        """Only tabs with data should appear."""
        docket = MagicMock()
        docket.get_absolute_url.return_value = "/docket/1/test/"
        docket.pk = 1
        docket.slug = "test"

        with self.subTest("parties only"):
            tabs = build_docket_tabs(docket, True, False, False)
            keys = [t["key"] for t in tabs]
            self.assertEqual(keys, ["entries", "parties"])

        with self.subTest("idb only"):
            tabs = build_docket_tabs(docket, False, True, False)
            keys = [t["key"] for t in tabs]
            self.assertEqual(keys, ["entries", "idb"])


class DocketTabViewsTest(TestCase):
    """Context every tab view of a docket shares, whichever stack renders it."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
            idb_data=FjcIntegratedDatabaseFactory(),
        )
        party = PartyFactory.build()
        party.save()
        PartyTypeFactory(docket=cls.docket, party=party)
        OpinionsCitedByRECAPDocumentFactory(
            citing_document=RECAPDocumentFactory(
                docket_entry=DocketEntryFactory(docket=cls.docket)
            ),
            cited_opinion=OpinionWithParentsFactory(),
        )

    async def test_every_tab_view_gets_the_full_tab_list(self) -> None:
        """Each tab view hands the template the same navigation, so a tab never disappears depending on which one is active."""
        for url_name in (
            "view_docket",
            "docket_parties",
            "docket_idb_data",
            "docket_authorities",
        ):
            with self.subTest(view=url_name):
                r = await self.async_client.get(
                    reverse(url_name, args=[self.docket.pk, self.docket.slug])
                )
                self.assertEqual(r.status_code, HTTPStatus.OK)
                keys = [tab["key"] for tab in r.context["tabs"]]
                self.assertEqual(
                    keys, ["entries", "parties", "idb", "authorities"]
                )


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_idb_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketIdbV2TemplateTest(TestCase):
    """The v2 FJC Integrated Database tab.

    `WAFFLE_CACHE_PREFIX` isolates the flag cache from parallel workers, as
    in DocketPageV2TemplateTest.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
            idb_data=FjcIntegratedDatabaseFactory(
                office="3",
                origin=FjcIntegratedDatabase.ORIG,
                date_filed=date(2016, 4, 21),
            ),
        )

    async def get_page(self) -> HttpResponse:
        """Requests the IDB tab and checks it rendered through the v2 template."""
        r = await self.async_client.get(
            reverse(
                "docket_idb_data",
                args=[self.docket.pk, self.docket.slug],
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket_idb_data.html")
        return r

    async def test_renders_the_idb_values(self) -> None:
        """Set fields, choice displays and the fallback for unset fields all come through the table."""
        content = (await self.get_page()).content.decode()
        self.assertIn("(1) Original Proceeding", content)
        self.assertIn("April 21, 2016", content)
        self.assertIn("Not Provided", content)

    async def test_idb_tab_is_current(self) -> None:
        """The tab navigation marks the IDB tab as the current page."""
        content = (await self.get_page()).content.decode()
        current = [
            el
            for el in fromstring(content).iter("a")
            if el.get("aria-current") == "page"
        ]
        self.assertEqual(len(current), 1)
        self.assertIn("FJC Integrated Database", current[0].text_content())


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_parties_context_waffle")
@override_flag("use_new_design", active=True)
class DocketPartiesContextTest(TestCase):
    """The party groups the parties tab hands the v2 template.

    Built from the view's prefetched party types.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory(
            court=CourtFactory(id="canb", jurisdiction="FB"),
            source=Docket.RECAP,
        )
        # lookup_key is unique, so every firm sets its own.
        cls.firm = AttorneyOrganizationFactory(
            lookup_key="relman",
            name="Relman Colfax",
            address1="1225 19th St. NW",
            address2="",
            city="Washington",
            state="DC",
            zip_code="20036",
        )
        cls.lead = AttorneyFactory(
            name="Sasha Samberg-Champion",
            phone="(202) 728-1888",
            fax="(202) 728-0000",
            docket=cls.docket,
            organizations=[cls.firm],
        )
        cls.other = AttorneyFactory(
            name="Bruce D. Brown",
            docket=cls.docket,
            organizations=[AttorneyOrganizationFactory(lookup_key="rcfp")],
        )
        # Inserted before the plaintiff that sorts first, so a name-ordered
        # result can only come from the view. PACER names carry HTML entities.
        PartyTypeFactory(
            docket=cls.docket,
            party=PartyFactory(
                name="M&amp;B CAPITAL ADVISERS",
                docket=cls.docket,
                attorneys=[cls.other],
            ),
            name="Plaintiff",
        )
        # PartyFactory links each attorney through a role with no type.
        plaintiff = PartyFactory(
            name="AMERICAN ASSOCIATION OF LAW LIBRARIES",
            docket=cls.docket,
            attorneys=[cls.lead, cls.other],
        )
        for role, role_raw, date_action in (
            (Role.ATTORNEY_LEAD, "", None),
            (Role.PRO_HAC_VICE, "PRO HAC VICE", None),
            (Role.TERMINATED, "TERMINATED: 06/03/2021", date(2021, 6, 3)),
        ):
            RoleFactory(
                party=plaintiff,
                attorney=cls.lead,
                docket=cls.docket,
                role=role,
                role_raw=role_raw,
                date_action=date_action,
            )
        RoleFactory(
            party=plaintiff,
            attorney=cls.other,
            docket=cls.docket,
            role=Role.UNKNOWN,
        )
        PartyTypeFactory(
            docket=cls.docket,
            party=plaintiff,
            name="Plaintiff",
            date_terminated=date(2016, 4, 21),
        )
        defendant_type = PartyTypeFactory(
            docket=cls.docket,
            party=PartyFactory(
                name="UNITED STATES OF AMERICA", docket=cls.docket
            ),
            name="Defendant",
            highest_offense_level_opening="Felony",
        )
        CriminalCount.objects.create(
            party_type=defendant_type,
            name="18:1001 False Statements",
            disposition="",
            status=CriminalCount.PENDING,
        )

    async def get_party_groups(self) -> list[PartyGroup]:
        """Requests the parties tab and returns its party groups."""
        r = await self.async_client.get(
            reverse("docket_parties", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return r.context["party_groups"]

    async def test_parties_group_by_type_in_name_order(self) -> None:
        """One group per party type, types and parties in name order.

        Names come unescaped.
        """
        groups = await self.get_party_groups()
        self.assertEqual(
            [group["name"] for group in groups], ["Defendant", "Plaintiff"]
        )
        self.assertEqual(
            [party["name"] for party in groups[1]["parties"]],
            ["AMERICAN ASSOCIATION OF LAW LIBRARIES", "M&B CAPITAL ADVISERS"],
        )

    async def test_termination_date_is_formatted_or_empty(self) -> None:
        """A terminated party carries its date in the site format.

        An active one carries an empty string.
        """
        groups = await self.get_party_groups()
        defendant, plaintiff = (group["parties"][0] for group in groups)
        self.assertEqual(plaintiff["date_terminated"], "April 21, 2016")
        self.assertEqual(defendant["date_terminated"], "")

    async def test_attorneys_are_display_ready(self) -> None:
        """Attorneys come sorted by name with their firm's address as lines.

        Role lines use the raw PACER value when set and the choice label
        otherwise, followed by the action date; a role with neither reads
        "None" and unknown roles are left out.
        """
        groups = await self.get_party_groups()
        attorneys = groups[1]["parties"][0]["attorneys"]
        self.assertEqual(
            [attorney["name"] for attorney in attorneys],
            ["Bruce D. Brown", "Sasha Samberg-Champion"],
        )
        other, lead = attorneys
        self.assertEqual(lead["phone"], "(202) 728-1888")
        self.assertEqual(lead["fax"], "(202) 728-0000")
        self.assertEqual(
            lead["roles"],
            [
                "Lead attorney",
                "PRO HAC VICE",
                "TERMINATED: 06/03/2021 (June 3, 2021)",
                "None",
            ],
        )
        self.assertEqual(
            lead["firms"],
            [
                {
                    "pk": self.firm.pk,
                    "name": "Relman Colfax",
                    "label": "Relman Colfax",
                    "address_lines": [
                        "1225 19th St. NW",
                        "Washington, DC 20036",
                    ],
                }
            ],
        )
        self.assertEqual(other["roles"], ["None"])

    async def test_criminal_data_only_for_parties_that_have_it(self) -> None:
        """A party with any criminal data gets the criminal table.

        Counts, complaints or offense levels all qualify; the table carries
        "None" rows for the kinds the party lacks.
        """
        groups = await self.get_party_groups()
        defendant, plaintiff = (group["parties"][0] for group in groups)
        self.assertNotIn("criminal", plaintiff)
        criminal = defendant["criminal"]
        self.assertEqual(
            criminal["rows"],
            [
                {
                    "label": "Pending Count",
                    "name": "18:1001 False Statements",
                    "disposition": "None",
                },
                {"label": "Complaint", "name": "None", "disposition": "None"},
            ],
        )
        self.assertEqual(criminal["highest_offense_level_opening"], "Felony")
        self.assertEqual(criminal["highest_offense_level_terminated"], "None")


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_parties_pages_waffle")
class DocketPartiesPaginationTest(TestCase):
    """Both designs of the parties tab serve 1,000 party types per page."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory(
            court=CourtFactory(id="canb", jurisdiction="FB"),
            source=Docket.RECAP,
        )
        # Bulk inserts: the factories would create an attorney and a firm
        # per party, far more than a page boundary needs.
        parties = Party.objects.bulk_create(
            Party(name=f"PARTY {i:04d}") for i in range(1001)
        )
        PartyType.objects.bulk_create(
            PartyType(
                docket=cls.docket,
                party=party,
                name="Defendant" if i < 1000 else "Plaintiff",
            )
            for i, party in enumerate(parties)
        )

    def get_page(self, page: int) -> HttpResponse:
        """Requests one page of the parties tab."""
        url = reverse(
            "docket_parties", args=[self.docket.pk, self.docket.slug]
        )
        r = self.client.get(url, {"page": page})
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return r

    @override_flag("use_new_design", active=True)
    def test_v2_pages_the_party_types(self) -> None:
        """The v2 tab renders one page of parties and its pager."""
        r = self.get_page(1)
        self.assertTemplateUsed(r, "v2_docket_parties.html")
        groups = r.context["party_groups"]
        self.assertEqual([group["name"] for group in groups], ["Defendant"])
        self.assertEqual(len(groups[0]["parties"]), 1000)
        self.assertEqual(r.context["parties_paginator"].paginator.num_pages, 2)

        r = self.get_page(2)
        groups = r.context["party_groups"]
        self.assertEqual([group["name"] for group in groups], ["Plaintiff"])
        self.assertEqual(groups[0]["parties"][0]["name"], "PARTY 1000")

    @override_flag("use_new_design", active=False)
    def test_legacy_pages_the_party_types(self) -> None:
        """The legacy tab gets its parties grouped by type for one page."""
        r = self.get_page(2)
        self.assertTemplateUsed(r, "docket_parties.html")
        self.assertTemplateNotUsed(r, "v2_docket_parties.html")
        self.assertEqual(list(r.context["parties"]), ["Plaintiff"])
        self.assertEqual(
            [pt.party.name for pt in r.context["parties"]["Plaintiff"]],
            ["PARTY 1000"],
        )
        self.assertEqual(r.context["parties_paginator"].number, 2)


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_parties_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketPartiesV2TemplateTest(TestCase):
    """The v2 Parties and Attorneys tab.

    `WAFFLE_CACHE_PREFIX` isolates the flag cache from parallel workers, as
    in DocketPageV2TemplateTest.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory(
            court=CourtFactory(id="canb", jurisdiction="FB"),
            source=Docket.RECAP,
        )
        cls.firm = AttorneyOrganizationFactory(
            name="Relman Colfax",
            city="Washington",
            state="DC",
            zip_code="20036",
        )
        # PACER contact blocks without a recipient line leave the firm nameless.
        cls.nameless_firm = AttorneyOrganizationFactory(
            lookup_key="nameless", name="", address1="625 Indiana Avenue, NW"
        )
        cls.attorney = AttorneyFactory(
            name="Sasha Samberg-Champion",
            docket=cls.docket,
            organizations=[cls.firm, cls.nameless_firm],
        )
        cls.party = PartyFactory(
            name="AMERICAN ASSOCIATION OF LAW LIBRARIES",
            docket=cls.docket,
            attorneys=[cls.attorney],
        )
        PartyTypeFactory(docket=cls.docket, party=cls.party, name="Amicus")
        RoleFactory(
            party=cls.party,
            docket=cls.docket,
            attorney=AttorneyFactory(
                name="Thomas &lt;Unknown&gt; &amp; Sons",
                docket=cls.docket,
                organizations=[
                    AttorneyOrganizationFactory(
                        lookup_key="mb", name="M&amp;B Capital"
                    )
                ],
            ),
        )
        charged = PartyTypeFactory(
            docket=cls.docket,
            party=PartyFactory(
                name="UNITED STATES OF AMERICA",
                docket=cls.docket,
                attorneys=[cls.attorney],
            ),
            name="Defendant",
            highest_offense_level_opening="Felony",
        )
        CriminalCount.objects.create(
            party_type=charged,
            name="18:1001 False Statements",
            disposition="",
            status=CriminalCount.PENDING,
        )
        cls.editor = UserProfileWithParentsFactory(
            user__username="parties_editor",
            user__password=make_password("password"),
            user__is_staff=True,
        )
        change_perms = Permission.objects.filter(
            content_type__app_label="people_db",
            codename__in=[
                "change_party",
                "change_attorney",
                "change_attorneyorganization",
            ],
        )
        cls.editor.user.user_permissions.add(*change_perms)

    async def get_page(self) -> HttpResponse:
        """Requests the parties tab and checks it rendered through v2."""
        r = await self.async_client.get(
            reverse("docket_parties", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket_parties.html")
        return r

    async def test_renders_groups_parties_and_attorneys(self) -> None:
        """Party types are h3 headings and parties h4 headings.

        They sit under the tab's own h2. Each party with attorneys gets one
        "Represented By:" heading and each charged party one "Criminal
        Charges:" heading with its data.
        """
        content = (await self.get_page()).content.decode()
        card = fromstring(content).get_element_by_id("tab-content")
        self.assertEqual(
            [h.text_content().strip() for h in card.iter("h3")],
            ["Amicus", "Defendant"],
        )
        self.assertIn(
            "AMERICAN ASSOCIATION OF LAW LIBRARIES",
            [h.text_content().strip() for h in card.iter("h4")],
        )
        self.assertEqual(content.count("Represented By:"), 2)
        self.assertEqual(content.count("Criminal Charges:"), 1)
        self.assertIn("Sasha Samberg-Champion", content)
        self.assertIn("Washington, DC 20036", content)
        self.assertIn("18:1001 False Statements", content)
        self.assertEqual(
            [dd.text_content().strip() for dd in card.iter("dd")],
            ["Felony", "None"],
        )

    async def test_names_are_decoded_once_then_escaped(self) -> None:
        """Names stored with HTML entities render decoded once, then escaped.

        M&amp;B reads M&B, and a name in angle brackets shows as text
        instead of disappearing as a tag.
        """
        content = (await self.get_page()).content.decode()
        self.assertIn("Thomas &lt;Unknown&gt; &amp; Sons", content)
        self.assertIn("M&amp;B Capital", content)
        self.assertNotIn("<Unknown>", content)
        self.assertNotIn("&amp;amp;", content)
        self.assertNotIn("&amp;lt;", content)

    async def test_party_blocks_are_named_groups(self) -> None:
        """Each party and its sub-blocks are groups named by their headings.

        Assistive technology can then announce and skip them as units.
        """
        tree = fromstring((await self.get_page()).content.decode())
        groups = tree.xpath(
            '//*[@id="tab-content"]//*[@role="group"][@aria-labelledby]'
        )
        headings = [
            tree.get_element_by_id(group.get("aria-labelledby"))
            for group in groups
        ]
        self.assertEqual(
            [
                (h.tag, h.get("aria-label") or h.text_content().strip())
                for h in headings
            ],
            [
                ("h4", "AMERICAN ASSOCIATION OF LAW LIBRARIES"),
                ("h5", "Represented By:"),
                ("h4", "UNITED STATES OF AMERICA"),
                ("h5", "Represented By:"),
                ("h5", "Criminal Charges:"),
            ],
        )
        self.assertIn(groups[1], groups[0].iterdescendants())
        self.assertIn(groups[3], groups[2].iterdescendants())
        self.assertIn(groups[4], groups[2].iterdescendants())

    async def test_parties_tab_is_current(self) -> None:
        """The tab navigation marks the parties tab as the current page."""
        content = (await self.get_page()).content.decode()
        current = [
            el
            for el in fromstring(content).iter("a")
            if el.get("aria-current") == "page"
        ]
        self.assertEqual(len(current), 1)
        self.assertIn("Parties and Attorneys", current[0].text_content())

    async def test_edit_links_follow_the_change_permissions(self) -> None:
        """Only users with the change permissions get the admin links.

        Parties, attorneys and firms each need their own permission;
        nameless firms get a link too.
        """
        admin_urls = [
            reverse("admin:people_db_party_change", args=[self.party.pk]),
            reverse(
                "admin:people_db_attorney_change", args=[self.attorney.pk]
            ),
            reverse(
                "admin:people_db_attorneyorganization_change",
                args=[self.firm.pk],
            ),
            reverse(
                "admin:people_db_attorneyorganization_change",
                args=[self.nameless_firm.pk],
            ),
        ]
        content = (await self.get_page()).content.decode()
        for url in admin_urls:
            self.assertNotIn(url, content)

        await self.async_client.aforce_login(self.editor.user)
        content = (await self.get_page()).content.decode()
        for url in admin_urls:
            self.assertIn(url, content)
        self.assertIn(
            f'aria-label="Edit firm {self.nameless_firm.pk}"', content
        )


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_page_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketPageV2TemplateTest(CottonComponentMixin, TestCase):
    """Test that the v2 docket page renders correctly.

    `WAFFLE_CACHE_PREFIX` isolates this class's `use_new_design` cache
    namespace from parallel test workers. Without it, the shared Redis
    cache key gets `CACHE_EMPTY` poisoned by any worker that calls
    `flag_is_active("use_new_design")` against a DB where this test
    class didn't enable the flag — flipping our renders to v1.
    The setting must precede `@override_flag` so the override's own
    flush/save go through the prefixed key.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
            cause="28:1331",
            nature_of_suit="Contract",
            date_filed=date(2024, 9, 26),
        )
        party = PartyFactory.build()
        party.save()
        PartyTypeFactory(docket=cls.docket, party=party)

    async def test_v2_docket_page_renders(self) -> None:
        """The v2 docket page should render without errors."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket.html")
        content = r.content.decode()
        self.assertIn("28:1331", content)
        self.assertIn("Contract", content)

    async def test_v2_docket_metadata_in_context(self) -> None:
        """The view should pass metadata sections and tabs to the template."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            )
        )
        self.assertTemplateUsed(r, "v2_docket.html")
        self.assertIn("metadata_sections", r.context)
        self.assertIn("tabs", r.context)
        self.assertTrue(len(r.context["metadata_sections"]) > 0)
        self.assertTrue(len(r.context["tabs"]) > 0)

    async def test_title_values_are_single_click_selectable(self) -> None:
        """The case name and docket number each get their own select-all span, so one click selects exactly one value for copying, as on the legacy page."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            )
        )
        self.assertTemplateUsed(r, "v2_docket.html")
        # Walked with iter() rather than xpath(): xpath() is typed as a
        # union of every result kind, so pyrefly rejects element calls on it.
        headings = [
            el
            for el in fromstring(r.content.decode()).iter("h1")
            if el.get("data-type") == "search.Docket"
        ]
        self.assertEqual(len(headings), 1)
        selectable = [
            span
            for span in headings[0].iter("span")
            if "select-all" in (span.get("class") or "")
        ]
        self.assertEqual(len(selectable), 2)
        self.assertEqual(
            "".join(str(t) for t in selectable[1].itertext()).strip(),
            self.docket.docket_number,
        )
        for span in selectable:
            with self.subTest(
                value="".join(str(t) for t in span.itertext()).strip()
            ):
                self.assertIn("cursor-text", span.get("class") or "")

    def test_metadata_section_honors_one_click_select(self) -> None:
        """Only items flagged one_click_select get the select-all treatment."""
        # Rendered through a wrapper string so the component's own c-vars
        # don't shadow the context, as DocketFilterDrawerAttrPropagationTest
        # explains.
        html = self.render_component(
            '<c-metadata-section :items="items" />',
            {
                "items": [
                    {"label": "Cause", "value": "28:1331"},
                    {
                        "label": "Citation",
                        "value": "601 U.S. 416",
                        "one_click_select": True,
                    },
                ]
            },
        )
        details = list(fromstring(html).iter("dd"))
        self.assertEqual(len(details), 2)
        plain, copyable = details
        self.assertNotIn("select-all", plain.get("class") or "")
        self.assertIn("select-all", copyable.get("class") or "")
        self.assertIn("cursor-text", copyable.get("class") or "")
        self.assertEqual(
            "".join(str(t) for t in copyable.itertext()).strip(),
            "601 U.S. 416",
        )

    def test_metadata_section_places_tooltips_from_their_messages(
        self,
    ) -> None:
        """Each tooltip message places a help button next to what it explains.

        tooltip_message puts one after the label, suffix_tooltip_message after
        the suffix link.
        """
        # Rendered through a wrapper string so the component's own c-vars
        # don't shadow the context, as in the one_click_select test above.
        source = '<c-metadata-section :items="items" />'
        label_tooltip = {
            "tooltip_message": SafeString(
                "Not the <strong>latest</strong> filing."
            )
        }
        suffix_tooltip = {
            "suffix_text": "1:23-cv-456",
            "suffix_url": "/?type=r&docket_number=1:23-cv-456",
            "suffix_tooltip_message": "Search for this docket number.",
            "suffix_tooltip_label": "the docket number search for 1:23-cv-456",
        }
        cases = [
            ("label only", label_tooltip, True, False),
            ("suffix only", suffix_tooltip, False, True),
            ("both", {**label_tooltip, **suffix_tooltip}, True, True),
            ("neither", {}, False, False),
        ]
        for name, extra, in_term, in_details in cases:
            with self.subTest(name):
                item = {"label": "Last Updated", "value": "Jan 20", **extra}
                tree = fromstring(
                    self.render_component(source, {"items": [item]})
                )
                term = next(tree.iter("dt"))
                details = next(tree.iter("dd"))
                self.assertEqual(
                    bool(
                        term.xpath(
                            ".//button[@aria-label='More about Last Updated']"
                        )
                    ),
                    in_term,
                )
                # The label row only becomes flex to line up its button.
                self.assertEqual(
                    "flex" in (term.get("class") or "").split(), in_term
                )
                self.assertEqual(
                    bool(
                        details.xpath(
                            ".//button[@aria-label="
                            "'More about the docket number search for 1:23-cv-456']"
                        )
                    ),
                    in_details,
                )
                self.assertEqual(
                    len(tree.xpath("//button")), in_term + in_details
                )

        with self.subTest("HTML in the message is not escaped"):
            html = self.render_component(
                source,
                {
                    "items": [
                        {
                            "label": "Last Updated",
                            "value": "Jan 20",
                            **label_tooltip,
                        }
                    ]
                },
            )
            self.assertIn("<strong>latest</strong>", html)

    async def test_v2_docket_page_loads_htmx(self) -> None:
        """The page loads the vendored htmx under the hardened config."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            )
        )
        self.assertTemplateUsed(r, "v2_docket.html")
        self.assertContains(r, 'name="htmx-config"')
        # require_script emits the build for the current DEBUG setting, with
        # the nonce and the defer flag it was registered with.
        tag = re.search(
            r'<script[^>]*src="[^"]*js/third_party/htmx(\.min)?\.js"[^>]*>',
            r.content.decode(),
        )
        self.assertIsNotNone(tag)
        self.assertIn(" defer", tag.group(0))
        self.assertIn('nonce="', tag.group(0))

    async def test_v2_body_carries_the_htmx_headers(self) -> None:
        """Every htmx request inherits the body's hx-headers.

        They carry the CSRF token, and the design header that gets v2
        partials back from IncrementalNewTemplateMiddleware.
        """
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        body = re.search(r"<body[^>]*>", r.content.decode())
        self.assertIsNotNone(body)
        hx_headers = re.search(r"hx-headers='([^']*)'", body.group(0))
        self.assertIsNotNone(hx_headers)
        headers = json.loads(hx_headers.group(1))
        self.assertEqual(headers["X-CL-Design"], "v2")
        # The length rules out Django's NOTPROVIDED placeholder.
        token = headers["X-CSRFToken"]
        self.assertEqual(len(token), CSRF_TOKEN_LENGTH)
        self.assertTrue(token.isalnum())

    async def test_v2_docket_page_counts_views(self) -> None:
        """A view decorated with track_view_counter hands the body the event label and the increment endpoint, and loads the viewCount store that POSTs them once per page load."""
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertTemplateUsed(r, "new_base.html")
        html = r.content.decode()
        body = next(fromstring(html).iter("body"))
        self.assertEqual(
            body.get("data-view-count-label"), f"d.{self.docket.pk}:view"
        )
        self.assertEqual(
            body.get("data-view-count-url"),
            reverse("increment-event-list", kwargs={"version": "v4"}),
        )
        self.assertRegex(
            html,
            r'<script[^>]*src="[^"]*js/alpine/composables/view_count\.js"',
        )


class LegacyMetadataSectionTooltipTest(SimpleTestCase):
    """The legacy metadata section shows tooltips from the message fields.

    The has_tooltip flags are gone, so a message alone turns its Bootstrap
    tooltip on.
    """

    def render(self, item: dict[str, str]) -> Any:
        """Renders one item through the legacy include and parses it."""
        html = get_template("includes/metadata_section.html").render(
            {"items": [item]}
        )
        return fromstring(html)

    def test_tooltips_follow_their_messages(self) -> None:
        """Each message adds a tooltip where legacy has always shown it.

        An item with neither message has no tooltip at all.
        """
        base = {"label": "Last Updated", "value": "Jan 20"}

        with self.subTest("tooltip_message"):
            tree = self.render({**base, "tooltip_message": "Lags filings."})
            value = tree.xpath("//span[contains(@class, 'meta-data-value')]")[
                0
            ]
            self.assertEqual(value.get("data-toggle"), "tooltip")
            self.assertEqual(value.get("title"), "Lags filings.")
            self.assertIn("cursor-help", value.get("class"))

        with self.subTest("suffix_tooltip_message"):
            tree = self.render(
                {
                    **base,
                    "suffix_text": "1:23-cv-456",
                    "suffix_url": "/search/",
                    "suffix_tooltip_message": "Search for this number.",
                }
            )
            link = tree.xpath("//a[@href='/search/']")[0]
            self.assertEqual(link.get("data-toggle"), "tooltip")
            self.assertEqual(link.get("title"), "Search for this number.")

        with self.subTest("neither"):
            tree = self.render(base)
            self.assertFalse(tree.xpath("//*[@data-toggle]"))


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_staff_links_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketPageV2StaffLinksTest(TestCase):
    """Staff-only admin links on the v2 docket page.

    Each link is gated on the permission its admin target requires, as on
    the legacy page. See DocketPageV2TemplateTest for the cache prefix.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory(
            court=CourtFactory(id="canb", jurisdiction="FB"),
            source=Docket.RECAP,
        )
        cls.recordings = AudioFactory.create_batch(2, docket=cls.docket)
        cls.no_perms_user = UserProfileWithParentsFactory(
            user__is_staff=True
        ).user

    @staticmethod
    def _user_with(*perms: str) -> User:
        """Builds a staff user holding exactly the given permissions, named as has_perm() takes them, e.g. "search.view_docket"."""
        user = UserProfileWithParentsFactory(user__is_staff=True).user
        for perm in perms:
            app_label, codename = perm.split(".")
            user.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label=app_label, codename=codename
                )
            )
        return user

    async def _get_docket_page(
        self, user: User | None = None, docket: Docket | None = None
    ) -> _MonkeyPatchedASGIResponse:
        """Loads the v2 page of docket, the fixture docket by default, logged in as user when given and anonymously otherwise, whatever the client's previous login."""
        docket = docket or self.docket
        if user is None:
            await self.async_client.alogout()
        else:
            await self.async_client.aforce_login(user)
        r = await self.async_client.get(
            reverse("view_docket", args=[docket.pk, docket.slug])
        )
        self.assertTemplateUsed(r, "v2_docket.html")
        return r

    @staticmethod
    def _admin_links(html: str) -> list[_Element]:
        """Anchors on the page that point into the Django admin."""
        admin_prefix = reverse("admin:index")
        return [
            a
            for a in fromstring(html).iter("a")
            if (a.get("href") or "").startswith(admin_prefix)
        ]

    async def test_docket_permissions_show_the_edit_docket_link(
        self,
    ) -> None:
        """Any one of view, change or delete on dockets shows a link to the docket's admin change page."""
        expected_href = reverse(
            "admin:search_docket_change", args=[self.docket.pk]
        )
        for perm in (
            "search.view_docket",
            "search.change_docket",
            "search.delete_docket",
        ):
            with self.subTest(permission=perm):
                user = await sync_to_async(self._user_with)(perm)
                r = await self._get_docket_page(user)
                links = self._admin_links(r.content.decode())
                self.assertEqual(
                    [a.get("href") for a in links], [expected_href]
                )

    async def test_edit_docket_link_binds_the_view_count(self) -> None:
        """The link shows the count from the viewCount store, hidden until the store has a value."""
        user = await sync_to_async(self._user_with)("search.view_docket")
        r = await self._get_docket_page(user)
        link = self._admin_links(r.content.decode())[0]
        count = [
            el
            for el in link.iter()
            if el.get("x-text") == "$store.viewCount.value"
        ]
        self.assertEqual(len(count), 1)
        gate = next(
            el
            for el in link.iter()
            if el.get("x-show") == "$store.viewCount.loaded"
        )
        self.assertIn(count[0], list(gate.iter()))

    async def test_change_audio_shows_an_edit_link_per_recording(
        self,
    ) -> None:
        """change_audio shows an icon-only Edit link to each recording's admin change page, and nothing else from the admin. Each link names its recording for screen readers."""
        user = await sync_to_async(self._user_with)("audio.change_audio")
        r = await self._get_docket_page(user)
        links = {
            a.get("href"): " ".join(a.text_content().split())
            for a in self._admin_links(r.content.decode())
        }
        self.assertEqual(
            links.keys(),
            {
                reverse("admin:audio_audio_change", args=[audio.pk])
                for audio in self.recordings
            },
        )
        for audio in self.recordings:
            with self.subTest(recording=audio.pk):
                href = reverse("admin:audio_audio_change", args=[audio.pk])
                self.assertIn(audio.case_name, links[href])

    @staticmethod
    def _block_buttons(html: str) -> list[_Element]:
        """Controls on the page that post to the block endpoint."""
        return [
            el
            for el in fromstring(html).iter()
            if el.get("hx-post") == reverse("block_item")
        ]

    async def test_change_docket_shows_the_block_button(self) -> None:
        """change_docket shows one Block button that posts this docket to the block endpoint."""
        user = await sync_to_async(self._user_with)("search.change_docket")
        r = await self._get_docket_page(user)
        buttons = self._block_buttons(r.content.decode())
        self.assertEqual(
            [json.loads(button.get("hx-vals")) for button in buttons],
            [{"id": str(self.docket.pk), "type": "docket"}],
        )

    async def test_failed_block_request_opens_the_error_toast(self) -> None:
        """The Block button sits inside a toast that opens when its htmx request gets an error response or cannot be sent."""
        user = await sync_to_async(self._user_with)("search.change_docket")
        r = await self._get_docket_page(user)
        (button,) = self._block_buttons(r.content.decode())
        toasts = [
            el for el in button.iterancestors() if el.get("x-data") == "toast"
        ]
        self.assertEqual(
            [
                (
                    toast.get("x-on:htmx:response-error"),
                    toast.get("x-on:htmx:send-error"),
                )
                for toast in toasts
            ],
            [("open", "open")],
        )

    async def test_block_button_needs_change_docket(self) -> None:
        """Users who cannot change dockets see no Block button, even with another docket permission."""
        for label, user in (
            ("anonymous", None),
            ("no permissions", self.no_perms_user),
            (
                "view only",
                await sync_to_async(self._user_with)("search.view_docket"),
            ),
        ):
            with self.subTest(user=label):
                r = await self._get_docket_page(user)
                self.assertEqual(self._block_buttons(r.content.decode()), [])

    async def test_blocked_docket_shows_the_badge_instead_of_the_button(
        self,
    ) -> None:
        """A blocked docket shows change_docket users the Blocked badge in the button's place, and no Block button."""
        user = await sync_to_async(self._user_with)("search.change_docket")
        blocked = await sync_to_async(DocketFactory)(
            court=self.docket.court, source=Docket.RECAP, blocked=True
        )
        r = await self._get_docket_page(user, blocked)
        html = r.content.decode()
        self.assertEqual(self._block_buttons(html), [])
        target = fromstring(html).get_element_by_id(
            f"docket-block-{blocked.pk}"
        )
        self.assertEqual(" ".join(target.text_content().split()), "Blocked")

    async def test_users_without_permissions_see_no_admin_links(
        self,
    ) -> None:
        """Anonymous visitors and users without the permissions see no link into the admin at all."""
        for label, user in (
            ("anonymous", None),
            ("no permissions", self.no_perms_user),
        ):
            with self.subTest(user=label):
                r = await self._get_docket_page(user)
                self.assertEqual(self._admin_links(r.content.decode()), [])


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_alert_toggle_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketAlertToggleV2Test(TestCase):
    """The alerts menu of the v2 docket page, for every user state.

    `WAFFLE_CACHE_PREFIX` isolates this class's flag cache namespace from
    parallel test workers, as DocketPageV2TemplateTest explains.
    """

    FRAGMENT = "v2_includes/docket_alerts_htmx/toggle.html"

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="cand", jurisdiction="FD")
        cls.docket = DocketFactory(court=cls.court, source=Docket.RECAP)
        cls.profile = UserProfileWithParentsFactory(
            user__password=make_password("password")
        )

    async def login(self) -> None:
        """Signs the fixture user in on the async client."""
        self.assertTrue(
            await self.async_client.alogin(
                username=self.profile.user.username, password="password"
            )
        )

    async def page(self) -> _MonkeyPatchedASGIResponse:
        """Loads the v2 docket page."""
        return await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )

    def menu(self, html: str) -> str:
        """The alerts menu markup, from the trigger label to the status region."""
        start = html.index(f'id="docket-alert-label-{self.docket.pk}"')
        end = html.index(f'id="docket-alert-status-{self.docket.pk}"')
        return html[start:end]

    def swap_target(self, html: str, name: str) -> str:
        """The inner markup of a swap target ("label" or "toggle"), whitespace-normalised."""
        match = re.search(
            rf'<span id="docket-alert-{name}-{self.docket.pk}"[^>]*>(.*?)</span>',
            html,
            re.S,
        )
        self.assertIsNotNone(match)
        return " ".join(match.group(1).split())

    def quota_count_id(self) -> str:
        """The id attribute of the quota dialog's alert count, shared with the partial."""
        return f'id="docket-alert-quota-count-{self.docket.pk}"'

    async def test_logged_out_item_links_to_sign_in(self) -> None:
        """A visitor gets a plain link back to this docket after signing in."""
        r = await self.page()
        html = r.content.decode()
        menu = self.menu(html)
        docket_path = reverse(
            "view_docket", args=[self.docket.pk, self.docket.slug]
        )
        self.assertIn(f'href="{reverse("sign-in")}?next={docket_path}"', menu)
        self.assertNotIn("hx-post", menu)
        self.assertNotIn(self.quota_count_id(), html)

    async def test_signed_in_item_posts_through_htmx(self) -> None:
        """A signed-in user gets the htmx toggle, which closes the menu on a refusal."""
        await self.login()
        r = await self.page()
        self.assertFalse(r.context["has_alert"])
        menu = self.menu(r.content.decode())
        self.assertIn(f'hx-post="{reverse("toggle_docket_alert")}"', menu)
        self.assertIn(f'id="docket-alert-toggle-{self.docket.pk}"', menu)
        self.assertIn('hx-disabled-elt="this"', menu)
        self.assertIn(
            'x-on:docket-alert-quota-reached="closeAndFocusTrigger"', menu
        )

    @override_settings(MAX_FREE_DOCKET_ALERTS=0)
    async def test_subscribed_user_can_always_disable(self) -> None:
        """An existing alert shows as subscribed and stays removable at quota."""
        await sync_to_async(DocketAlertFactory)(
            docket=self.docket,
            user=self.profile.user,
            alert_type=DocketAlert.SUBSCRIPTION,
        )
        await self.login()
        r = await self.page()
        self.assertTrue(r.context["has_alert"])
        self.assertIn(
            f'hx-post="{reverse("toggle_docket_alert")}"',
            self.menu(r.content.decode()),
        )

    @override_settings(MAX_FREE_DOCKET_ALERTS=0)
    async def test_at_quota_item_still_posts(self) -> None:
        """The page does not judge the quota; the server refuses and answers with the dialog."""
        await self.login()
        r = await self.page()
        self.assertFalse(r.context["has_alert"])
        self.assertIn("hx-post", self.menu(r.content.decode()))

    async def test_quota_dialog_is_on_the_page(self) -> None:
        """The page renders the quota dialog closed, waiting for the refusal event."""
        await self.login()
        r = await self.page()
        page = r.content.decode()
        self.assertIn('x-on:docket-alert-quota-reached.window="open"', page)
        self.assertIn(self.quota_count_id(), page)

    async def test_trigger_has_no_aria_label(self) -> None:
        """The visible label is the trigger's accessible name.

        An aria-label would replace it and could not follow the swap.
        """
        await self.login()
        r = await self.page()
        html = r.content.decode()
        triggers = re.findall(r"<button[^>]*x-menu:button[^>]*>", html)
        label_at = html.index(f'id="docket-alert-label-{self.docket.pk}"')
        ours = [t for t in triggers if html.index(t) < label_at][-1]
        self.assertNotIn("aria-label", ours)

    async def test_swap_targets_match_the_fragment(self) -> None:
        """The page and the fragment render the same label and item for a state."""
        await self.login()
        for has_alert in (False, True):
            with self.subTest(has_alert=has_alert):
                if has_alert:
                    await sync_to_async(DocketAlertFactory)(
                        docket=self.docket,
                        user=self.profile.user,
                        alert_type=DocketAlert.SUBSCRIPTION,
                    )
                r = await self.page()
                fragment = await sync_to_async(render_to_string)(
                    self.FRAGMENT,
                    {
                        "docket": self.docket,
                        "has_alert": has_alert,
                        "message": "",
                    },
                )
                page = r.content.decode()
                for target in ("label", "toggle"):
                    self.assertEqual(
                        self.swap_target(page, target),
                        self.swap_target(fragment, target),
                    )


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_entry_rows_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketEntryRowsV2Test(TestCase):
    """Test that v2 docket entry rows render correctly for all states.

    `WAFFLE_CACHE_PREFIX` isolates this class's `use_new_design` cache
    namespace from parallel test workers. Without it, the shared Redis
    cache key gets `CACHE_EMPTY` poisoned by any worker that calls
    `flag_is_active("use_new_design")` against a DB where this test
    class didn't enable the flag — flipping our renders to v1.
    The setting must precede `@override_flag` so the override's own
    flush/save go through the prefixed key.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
            date_filed=date(2024, 4, 21),
        )

        # Entry 1: regular entry with multiple RECAP document states
        cls.entry_with_docs = DocketEntryFactory(
            docket=cls.docket,
            entry_number=1,
            date_filed=date(2024, 4, 21),
            description="COMPLAINT against All Defendants",
        )
        # Main doc with PDF available locally
        cls.rd_has_pdf = RECAPDocumentFactory(
            docket_entry=cls.entry_with_docs,
            document_number="1",
            document_type=RECAPDocument.PACER_DOCUMENT,
            filepath_local=SimpleUploadedFile("test.pdf", b"pdf content"),
            is_available=True,
            pacer_doc_id="12345",
            page_count=10,
        )
        # Attachment with PACER-only (no local PDF)
        cls.rd_pacer_only = RECAPAttachmentFactory(
            docket_entry=cls.entry_with_docs,
            document_number="1",
            attachment_number=1,
            pacer_doc_id="12346",
            page_count=4,
        )
        # Sealed document
        cls.rd_sealed = RECAPAttachmentFactory(
            docket_entry=cls.entry_with_docs,
            document_number="1",
            attachment_number=2,
            is_sealed=True,
            pacer_doc_id="12347",
        )

        # Entry 2: minute entry (no entry_number)
        cls.minute_entry = DocketEntryFactory(
            docket=cls.docket,
            entry_number=None,
            date_filed=date(2024, 4, 21),
            description="Case Assigned to Judge Smith",
        )
        # Numberless minute-entry document: not individually addressable on
        # PACER, so it gets no action buttons. Built and saved by hand
        # because RECAPDocumentFactory's _create hook backfills a
        # document_number (and an entry_number on the entry) whenever it
        # finds neither, which is exactly the state under test.
        cls.rd_numberless = RECAPDocumentFactory.build(
            docket_entry=cls.minute_entry,
            document_number="",
            document_type=RECAPDocument.PACER_DOCUMENT,
            description="Numberless minute entry document",
            pacer_doc_id="",
        )
        cls.rd_numberless.save()

    async def _get_docket_page(self) -> str:
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            )
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket.html")
        return r.content.decode()

    async def test_entry_number_and_date_render(self) -> None:
        """Entry number and date should appear in the page."""
        content = await self._get_docket_page()
        self.assertIn("Apr 21, 2024", content)
        self.assertIn('id="entry-1"', content)
        # Date is wrapped in <time datetime="..."> for semantic markup
        # and accessible exposure of the full date value. WCAG 1.3.1.
        self.assertIn('<time datetime="2024-04-21"', content)

    async def test_main_document_label(self) -> None:
        """Main Document label should appear for PACER_DOCUMENT type."""
        content = await self._get_docket_page()
        self.assertIn("Main Document", content)

    async def test_attachment_label(self) -> None:
        """Attachment N label should appear for ATTACHMENT type."""
        content = await self._get_docket_page()
        for label in ("Attachment 1", "Attachment 2"):
            with self.subTest(label=label):
                self.assertIn(label, content)

    async def test_download_pdf_for_available_docs(self) -> None:
        """Download PDF button should appear for docs with filepath_local."""
        content = await self._get_docket_page()
        self.assertIn("Download PDF", content)

    async def test_buy_on_pacer_for_pacer_only_docs(self) -> None:
        """Buy on PACER with price should appear for PACER-only docs."""
        content = await self._get_docket_page()
        self.assertIn("Buy on PACER", content)
        self.assertIn("$0.40", content)

    async def test_unavailable_for_sealed_docs(self) -> None:
        """Unavailable button should appear for sealed documents."""
        content = await self._get_docket_page()
        self.assertIn("Unavailable", content)

    async def test_minute_entry_renders(self) -> None:
        """Minute entries without entry_number should render."""
        content = await self._get_docket_page()
        self.assertIn("Case Assigned to Judge Smith", content)
        self.assertIn(f'id="minute-entry-{self.minute_entry.pk}"', content)

    async def test_numberless_document_renders_no_action_buttons(
        self,
    ) -> None:
        """A numberless document should render none of its action buttons."""
        content = await self._get_docket_page()
        # The assertion is on the document's own PACER URL rather than on the
        # string "Buy on PACER", because the other fixture documents
        # legitimately render that button on the same page.
        pacer_url = await sync_to_async(lambda: self.rd_numberless.pacer_url)()
        self.assertNotIn(pacer_url, content)

    async def test_numberless_document_still_renders_its_description(
        self,
    ) -> None:
        """The guard drops a numberless document's buttons, not its row."""
        content = await self._get_docket_page()
        self.assertIn(self.rd_numberless.description, content)

    async def _get_empty_docket_page(self, query: str = "") -> str:
        """Render a docket that has no entries at all, with the given query string, and return its HTML."""
        empty_docket = await sync_to_async(DocketFactory)(
            court=self.court,
            source=Docket.RECAP,
        )
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[empty_docket.pk, empty_docket.slug],
            )
            + query
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket.html")
        return r.content.decode()

    async def test_empty_state_without_filters_uses_source_copy(self) -> None:
        """With no filter or search params, an empty docket explains that the source has no entries yet, and the filter bar stays visible."""
        content = await self._get_empty_docket_page()
        self.assertIn(
            escape(docket_entry_sources.RECAP.empty_message), content
        )
        self.assertNotIn("No docket entries match your filters", content)
        self.assertIn("Search this docket", content)

    async def test_empty_state_with_filters_uses_filter_copy(self) -> None:
        """With a filter param present, an empty page blames the filters rather than the source, and the filter bar stays visible so they can be changed."""
        for query in ("?entry_gte=5", "?filed_after=01/01/2030"):
            with self.subTest(query=query):
                content = await self._get_empty_docket_page(query)
                self.assertIn("No docket entries match your filters", content)
                self.assertNotIn(
                    escape(docket_entry_sources.RECAP.empty_message),
                    content,
                )
                self.assertIn("Search this docket", content)

    async def test_sort_and_page_params_are_not_filters(self) -> None:
        """Sorting and paging narrow nothing, so an empty docket under them still gets the "no entries yet" copy."""
        content = await self._get_empty_docket_page("?order_by=desc&page=1")
        self.assertIn(
            escape(docket_entry_sources.RECAP.empty_message), content
        )

    async def test_filters_that_exclude_every_entry_use_filter_copy(
        self,
    ) -> None:
        """A docket with entries that the filters all exclude gets the filter copy, not the "no entries yet" one."""
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            )
            + "?entry_gte=999"
        )
        self.assertTemplateUsed(r, "v2_docket.html")
        content = r.content.decode()
        self.assertIn("No docket entries match your filters", content)
        self.assertNotIn(
            escape(docket_entry_sources.RECAP.empty_message), content
        )

    def export_link(self, html: str) -> _Element:
        """The Export entries CSV link, rendered for every user state."""
        links = [
            a
            for a in fromstring(html).iter("a")
            if " ".join(a.text_content().split()).startswith(
                "Export entries CSV"
            )
        ]
        self.assertEqual(len(links), 1)
        return links[0]

    async def test_csv_export_for_authenticated_user(self) -> None:
        """A signed-in user gets the download link, fetched in place by Alpine.

        The view answers 429 when rate limited, so the page declares a message
        for it plus a fallback.
        """
        user = await sync_to_async(UserWithChildProfileFactory)()
        await sync_to_async(self.async_client.force_login)(user)
        link = self.export_link(await self._get_docket_page())
        download_path = reverse(
            "view_download_docket", kwargs={"docket_id": self.docket.pk}
        )
        self.assertEqual(link.get("href"), download_path)
        self.assertEqual(link.get("rel"), "nofollow")
        self.assertEqual(link.get("x-on:click.prevent"), "start")
        self.assertEqual(link.get("x-bind:aria-busy"), "busy")
        busy_button = link.xpath("ancestor::*[@x-busy-button]")
        self.assertEqual(len(busy_button), 1)
        status = busy_button[0].xpath('./*[@role="status"]')
        self.assertEqual(len(status), 1)
        self.assertTrue(status[0].get("data-busy-text"))
        self.assertIsNone(link.get("hx-get"))
        self.assertNotIn("sign in required", link.text_content())
        component = link.xpath('ancestor::*[@x-data="download"]')
        self.assertEqual(len(component), 1)
        for key in (
            "data-error-message-429",
            "data-error-message-default",
        ):
            self.assertTrue(component[0].get(key), key)
        alerts = component[0].xpath('.//*[@role="alert"]')
        self.assertEqual(
            [alert.get("x-text") for alert in alerts], ["errorMessage"]
        )

    async def test_csv_export_for_anonymous_user(self) -> None:
        """A visitor gets a plain link to sign in and come back to this docket."""
        content = await self._get_docket_page()
        download_path = reverse(
            "view_download_docket", kwargs={"docket_id": self.docket.pk}
        )
        self.assertNotIn(download_path, content)
        link = self.export_link(content)
        docket_path = reverse(
            "view_docket", args=[self.docket.pk, self.docket.slug]
        )
        self.assertEqual(
            link.get("href"), f"{reverse('sign-in')}?next={docket_path}"
        )
        self.assertEqual(link.get("rel"), "nofollow")
        self.assertIsNone(link.get("x-on:click.prevent"))
        self.assertIsNone(link.get("hx-get"))
        self.assertIn("sign in required", link.text_content())

    async def test_entries_use_option_d_semantic_markup(self) -> None:
        """Entries render as an <ol> of <li>, with <dl> for metadata and a nested <ul> for RECAP documents."""
        content = await self._get_docket_page()
        self.assertIn('aria-label="Docket entries"', content)
        self.assertIn('<li id="entry-1"', content)
        self.assertIn('<dt class="sr-only">Document Number</dt>', content)
        self.assertIn('<dt class="sr-only">Date Filed</dt>', content)
        self.assertIn('<dt class="sr-only">Description</dt>', content)
        self.assertIn('aria-label="Documents for this entry"', content)
        # Both lists carry an explicit role="list" so Safari + VoiceOver
        # don't strip list semantics when list-style: none is applied.
        self.assertIn('<ol role="list"', content)
        self.assertIn('<ul role="list"', content)

    def test_document_detail_urls_are_internal(self) -> None:
        """Detail URLs must be CourtListener paths, since the template renders them unfiltered into an href.

        SCOTUS is covered separately, in ViewSCOTUSDocumentTest's
        test_scotus_document_detail_urls_are_internal.
        """
        documents = [
            self.rd_has_pdf,
            self.rd_pacer_only,
            self.rd_sealed,
            self.rd_numberless,
        ]
        for document in documents:
            with self.subTest(document=document.pk):
                detail_url = _recap_document_detail_url(document)
                if detail_url is not None:
                    self.assertTrue(
                        detail_url.startswith("/"),
                        msg=f"{detail_url} is not an internal path.",
                    )


class DocketFilterRenderTestCase(CottonComponentMixin, TestCase):
    """Renders `<c-docket-filter>` for a RECAP docket with no entries, so subclasses can assert on the toolbar's markup."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(court=cls.court, source=Docket.RECAP)
        cls.empty_page = Paginator([], 100).get_page(1)

    def _render(self, form: forms_v2.DocketEntryFilterForm) -> str:
        # Render via a wrapper template that invokes <c-docket-filter> as a
        # child component, instead of rendering
        # cotton/docket_filter/index.html directly — the latter declares
        # `form` and `docket` as c-vars, which
        # would shadow the context values, defeating the whole point.
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        template_path = (
            Path(settings.INSTALL_ROOT)
            / "cl"
            / "opinion_page"
            / "test_assets"
            / "docket_filter_wrapper.html"
        )
        with template_path.open(encoding="utf-8") as f:
            source = f.read()
        return self.render_component(
            source,
            {
                "docket": self.docket,
                "docket_source": docket_entry_sources.RECAP,
                "form": form,
                "page_obj": self.empty_page,
                "request": request,
            },
        )


class DocketFilterErrorDialogTest(DocketFilterRenderTestCase):
    """The mobile filter dialog auto-opens when a filter submission fails validation.

    That depends on two pieces of plumbing — `data-has-errors` on the
    `docketFilter` root, which `docket_filter.js` reads on init, and the
    dialog listening for the `open-filter-dialog` window event the script
    dispatches. Lock both in.

    Elements are found by attribute instead of XPath because `:` in
    attribute names isn't first-class in XPath.
    """

    def _find_by_attr(self, html: str, name: str) -> _Element | None:
        """Return the first element that has the attribute `name`."""
        for el in fromstring(html).iter():
            if name in cast("_Attrib", el.attrib):
                return el
        return None

    def _render_root(self, query: str) -> _Element | None:
        request = RequestFactory().get(f"/{query}")
        request.user = AnonymousUser()
        form = forms_v2.DocketEntryFilterForm(request.GET, request=request)
        form.is_valid()
        html = self._render(form)
        for el in fromstring(html).iter():
            if cast("_Attrib", el.attrib).get("x-data") == "docketFilter":
                return el
        return None

    def test_root_has_errors_when_form_invalid(self) -> None:
        root = self._render_root("?entry_gte=abc")
        self.assertIsNotNone(root, "docketFilter root not found")
        self.assertIn("data-has-errors", root.attrib)

    def test_root_has_no_errors_when_form_is_clean(self) -> None:
        root = self._render_root("")
        self.assertIsNotNone(root, "docketFilter root not found")
        self.assertNotIn("data-has-errors", root.attrib)

    def test_dialog_opens_on_window_event(self) -> None:
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        form = forms_v2.DocketEntryFilterForm(request.GET, request=request)
        dialog = self._find_by_attr(
            self._render(form), "x-on:open-filter-dialog.window"
        )
        self.assertIsNotNone(
            dialog,
            "the dialog must listen for open-filter-dialog on window, "
            "which docket_filter.js dispatches when the filters have errors",
        )
        self.assertEqual(
            cast("_Attrib", dialog.attrib)["x-on:open-filter-dialog.window"],
            "open",
        )


class DocketFilterSearchScopeTest(DocketFilterRenderTestCase):
    """The "Search this docket" forms carry the docket scope in a hidden `q` and keep the visible input unnamed and empty, so the scope never shows and clearing the box can't widen the search to the whole corpus. Without JavaScript the form still submits a scoped, term-less search."""

    def test_scope_is_hidden_and_visible_input_is_unnamed(self) -> None:
        """Both layouts render the hidden scope, the unnamed empty input, and the submit hook that merges them."""
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        form = forms_v2.DocketEntryFilterForm(request.GET, request=request)

        tree = fromstring(self._render(form))
        # docket_filter.js reads the pristine scope from here on every
        # submit; a hidden input's value can't serve, since assigning it
        # rewrites the attribute and back-navigation restores the mutated DOM.
        roots = [
            el for el in tree.iter() if el.get("x-data") == "docketFilter"
        ]
        self.assertEqual(len(roots), 1)
        self.assertEqual(
            roots[0].get("data-docket-scope"), f"docket_id:{self.docket.pk}"
        )

        search_forms = [
            el
            for el in tree.iter("form")
            if el.get("action") == reverse("show_results")
        ]
        self.assertEqual(len(search_forms), 2, "expected desktop and mobile")
        for layout, search_form in zip(("desktop", "mobile"), search_forms):
            with self.subTest(layout=layout):
                inputs = list(search_form.iter("input"))
                visible = [el for el in inputs if el.get("type") == "search"]
                self.assertEqual(len(visible), 1)
                self.assertIsNone(visible[0].get("name"))
                self.assertFalse(visible[0].get("value"))
                labels = [
                    el
                    for el in search_form.iter("label")
                    if el.get("for") == visible[0].get("id")
                ]
                self.assertEqual(len(labels), 1)
                # docket_filter.js merges the terms into q on submit.
                self.assertEqual(
                    cast("_Attrib", search_form.attrib)["x-on:submit"],
                    "buildScopedQueryOnSubmit($event)",
                )
                self.assertIn(
                    "data-search-terms", cast("_Attrib", visible[0].attrib)
                )
                # Exactly these reach the search page, with or without JS.
                self.assertEqual(
                    {
                        el.get("name"): (el.get("type"), el.get("value"))
                        for el in inputs
                        if el.get("name")
                    },
                    {
                        "type": ("hidden", "r"),
                        "q": ("hidden", f"docket_id:{self.docket.pk}"),
                    },
                )


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_filter_pagination_waffle")
@override_flag("use_new_design", active=True)
class DocketFilterPaginationWiringTest(TestCase):
    """Tests to ensure filter and pagination components appear as intended and that filters are connected to queryset."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
        )
        # Five entries numbered 1–5 for filter assertions.
        DocketEntry.objects.bulk_create(
            [
                DocketEntry(
                    docket=cls.docket,
                    entry_number=n,
                    date_filed=date(2024, 1, n),
                )
                for n in range(1, 6)
            ]
        )

    async def _get_docket_and_verify_v2(
        self, data: dict | None = None
    ) -> TemplateResponse:
        """Fetch the docket page, assert that v2 actually rendered, and return the response."""
        flag = await sync_to_async(Flag.objects.get)(name="use_new_design")
        self.assertTrue(
            flag.everyone,
            f"use_new_design flag is not everyone=True; got {flag.everyone!r}",
        )
        r = await self.async_client.get(
            reverse(
                "view_docket",
                args=[self.docket.pk, self.docket.slug],
            ),
            data,
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, "v2_docket.html")
        return r

    async def test_filter_form_fields_render(self) -> None:
        """Every named filter input must be in the rendered page so users and form submissions both find it."""
        r = await self._get_docket_and_verify_v2()
        content = r.content.decode()
        for field in (
            'name="filed_after"',
            'name="filed_before"',
            'name="entry_gte"',
            'name="entry_lte"',
            'name="order_by"',
        ):
            with self.subTest(field=field):
                self.assertIn(field, content, f"filter field {field} missing")

    async def test_filter_params_narrow_queryset(self) -> None:
        """`?entry_gte=3` must drop entries 1 and 2 from the page's `docket_entries` queryset — proves the filter form is actually wired to the view, not just rendered."""
        r = await self._get_docket_and_verify_v2(data={"entry_gte": "3"})
        numbers = sorted(e.entry_number for e in r.context["docket_entries"])  # type:ignore[attr-defined] Django inserts the context attribute in test envs
        self.assertEqual(numbers, [3, 4, 5])

    async def test_profile_default_order_applies_without_order_by(
        self,
    ) -> None:
        """A signed-in user who saved newest-first as their docket order gets the entries descending when the URL picks no order, and the toolbar checks the Desc radio to match."""
        profile = await sync_to_async(UserProfileWithParentsFactory)(
            docket_default_order_desc=True
        )
        await self.async_client.aforce_login(profile.user)
        r = await self._get_docket_and_verify_v2()
        numbers = [e.entry_number for e in r.context["docket_entries"]]  # type:ignore[attr-defined] Django inserts the context attribute in test envs
        self.assertEqual(numbers, [5, 4, 3, 2, 1])
        checked = [
            el.get("value")
            for el in fromstring(r.content.decode()).iter("input")
            if el.get("type") == "radio"
            and el.get("name") == "order_by"
            and "checked" in cast("_Attrib", el.attrib)
        ]
        self.assertEqual(checked, ["desc"])

    async def test_mobile_dialog_carries_current_order_by(self) -> None:
        """The mobile filter dialog has no sort control, so its hidden order_by input must always carry the current order. Otherwise an ascending view submitted from the dialog falls back to the signed-in user's profile default and silently flips to descending."""
        profile = await sync_to_async(UserProfileWithParentsFactory)(
            docket_default_order_desc=True
        )
        await self.async_client.aforce_login(profile.user)
        for order in ("asc", "desc"):
            with self.subTest(order=order):
                r = await self._get_docket_and_verify_v2(
                    data={"order_by": order}
                )
                hidden = [
                    el.get("value")
                    for el in fromstring(r.content.decode()).iter("input")
                    if el.get("type") == "hidden"
                    and el.get("name") == "order_by"
                ]
                self.assertEqual(hidden, [order])

    async def test_pagination_nav_renders_with_multiple_pages(self) -> None:
        """The bottom <c-pagination> only renders its <nav> when `page_obj.has_other_pages` is truthy. Create enough entries to spill onto a second page and assert the nav landmark and a page=2 link both appear."""
        await sync_to_async(DocketEntry.objects.bulk_create)(
            [
                DocketEntry(
                    docket=self.docket,
                    entry_number=n,
                    date_filed=date(2024, 6, 1),
                    description=f"bulk entry {n}",
                )
                for n in range(100, 311)
            ]
        )
        r = await self._get_docket_and_verify_v2()
        content = r.content.decode()
        self.assertIn('aria-label="Pagination"', content)
        self.assertIn("page=2", content)

    async def test_pagination_links_preserve_filter_params(self) -> None:
        """Paging to page 2 must keep the user's filter params — otherwise page 2 would reset to the unfiltered set. This test catches regressions where the tag stops seeing request.GET (e.g. wrong context)."""
        await sync_to_async(DocketEntry.objects.bulk_create)(
            [
                DocketEntry(
                    docket=self.docket,
                    entry_number=n,
                    date_filed=date(2024, 6, 1),
                    description=f"bulk entry {n}",
                )
                for n in range(100, 311)
            ]
        )
        r = await self._get_docket_and_verify_v2(data={"entry_gte": "1"})
        content = r.content.decode()
        # Find every pagination href and check at least one points at
        # page 2 while also carrying entry_gte=1.
        tree = fromstring(content)
        nav = tree.find('.//nav[@aria-label="Pagination"]')
        assert nav is not None, "pagination nav missing"
        hrefs = [a.get("href", "") for a in nav.findall(".//a")]
        page_two_with_filter = [
            h for h in hrefs if "page=2" in h and "entry_gte=1" in h
        ]
        self.assertTrue(
            page_two_with_filter,
            f"no pagination link carries entry_gte forward; hrefs={hrefs}",
        )

    async def test_filter_form_has_no_page_submit_control(self) -> None:
        """Pressing Enter in a filter field triggers implicit submission, which uses the first submit button in tree order as the submitter. If the desktop Prev/Next controls were submit buttons named `page`, every filter change made via Enter would carry the current page number along with the new filter values and land on a stale page. Assert that no submit control anywhere on the page carries `page`, and that Prev/Next are plain links instead."""
        # Enough entries that page 2 has both a previous and a next page
        # regardless of the paginator's page size.
        await sync_to_async(DocketEntry.objects.bulk_create)(
            [
                DocketEntry(
                    docket=self.docket,
                    entry_number=n,
                    date_filed=date(2024, 6, 1),
                    description=f"bulk entry {n}",
                )
                for n in range(100, 511)
            ]
        )
        r = await self._get_docket_and_verify_v2(data={"page": "2"})
        tree = fromstring(r.content.decode())

        page_controls = [
            el
            for el in tree.iter("button", "input")
            if el.get("name") == "page"
        ]
        self.assertEqual(
            page_controls,
            [],
            "form controls named `page` would be sent as a submitter value "
            "on implicit submission, carrying a stale page number along "
            "with the new filter values",
        )

        prev_hrefs = [
            a.get("href", "")
            for a in tree.iter("a")
            if a.get("title") == "Previous page"
        ]
        next_hrefs = [
            a.get("href", "")
            for a in tree.iter("a")
            if a.get("title") == "Next page"
        ]
        self.assertTrue(prev_hrefs, "no Previous page links rendered")
        self.assertTrue(next_hrefs, "no Next page links rendered")
        for href in prev_hrefs:
            with self.subTest(href=href):
                self.assertIn("page=1", href)
        for href in next_hrefs:
            with self.subTest(href=href):
                self.assertIn("page=3", href)

    async def test_pagination_shows_entry_range(self) -> None:
        """The bottom pagination shows "start–end of total" for the current page. The paginator uses `orphans=10`, so the last page can hold more than the page size; the range must come from the page object's start/end index, not from `number * per_page`. Fill the docket so the last page absorbs the orphans and check its range."""
        # 5 existing + 205 bulk = 210 entries. At 100 per page with
        # orphans=10 that is two pages: 1–100 and 101–210.
        await sync_to_async(DocketEntry.objects.bulk_create)(
            [
                DocketEntry(
                    docket=self.docket,
                    entry_number=n,
                    date_filed=date(2024, 6, 1),
                    description=f"bulk entry {n}",
                )
                for n in range(100, 305)
            ]
        )
        r = await self._get_docket_and_verify_v2(data={"page": "2"})
        tree = fromstring(r.content.decode())
        nav = tree.find('.//nav[@aria-label="Pagination"]')
        self.assertIsNotNone(nav, "pagination nav missing")
        # lxml types itertext() as Iterator[_AnyStr]; stringify for str.join.
        nav_text = " ".join(str(t) for t in nav.itertext()).split()
        self.assertIn("101–210", nav_text)
        self.assertEqual(
            nav_text[nav_text.index("101–210") + 2],
            "210",
            f"range total should be the paginator count; nav text={nav_text}",
        )


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_note_form_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketNoteFormV2Test(TestCase):
    """Test that docket pages get the note form matching their template.

    The legacy modal's JS finds its inputs by id, so a legacy template must
    never receive the v2 form. `WAFFLE_CACHE_PREFIX` isolates this class's
    `use_new_design` cache namespace from parallel test workers, as in
    `DocketPageV2TemplateTest`.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory(
            source=Docket.RECAP, idb_data=FjcIntegratedDatabaseFactory()
        )
        OpinionsCitedByRECAPDocumentFactory(
            citing_document=RECAPDocumentFactory(
                docket_entry=DocketEntryFactory(docket=cls.docket)
            ),
            cited_opinion=OpinionWithParentsFactory(),
        )

    async def test_docket_page_gets_the_v2_note_form(self) -> None:
        """Does the v2 docket page get the v2 note form?"""
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )

        self.assertTemplateUsed(r, "v2_docket.html")
        self.assertIs(
            type(r.context["note_form"]), favorites_forms_v2.NoteForm
        )

    async def test_tabs_with_a_v2_template_get_the_v2_note_form(self) -> None:
        """Do the tabs that have a v2 template get the v2 form?"""
        for url_name, template in (
            ("docket_idb_data", "v2_docket_idb_data.html"),
            ("docket_parties", "v2_docket_parties.html"),
        ):
            with self.subTest(tab=url_name):
                r = await self.async_client.get(
                    reverse(url_name, args=[self.docket.pk, self.docket.slug])
                )

                self.assertTemplateUsed(r, template)
                self.assertIs(
                    type(r.context["note_form"]), favorites_forms_v2.NoteForm
                )

    async def test_tab_without_a_v2_template_keeps_the_v1_form(self) -> None:
        """Does a tab with no v2 template keep the v1 form?

        It must, even with the flag on, since it still renders the legacy
        modal.
        """
        r = await self.async_client.get(
            reverse(
                "docket_authorities", args=[self.docket.pk, self.docket.slug]
            )
        )

        self.assertTemplateUsed(r, "docket_authorities.html")
        self.assertIs(type(r.context["note_form"]), NoteForm)

    async def test_logged_out_user_gets_sign_in_links(self) -> None:
        """Does a logged-out user see sign-in and register links?

        The links return to the docket, and no note form is shown.
        """
        url = reverse("view_docket", args=[self.docket.pk, self.docket.slug])

        r = await self.async_client.get(url)

        content = r.content.decode()
        self.assertIn("Add Note", content)
        self.assertIn(f"{reverse('sign-in')}?next={quote(url)}", content)
        self.assertIn(f"{reverse('register')}?next={quote(url)}", content)
        self.assertNotIn(reverse("save_or_update_note"), content)

    async def test_logged_in_user_gets_the_form_for_their_note(self) -> None:
        """Does a logged-in user get the form for their note?

        They see "Add Note", the save form and no Delete button until they
        have a note, and then "Edit Note", their saved values and a Delete
        button.
        """
        user = await sync_to_async(UserWithChildProfileFactory)()
        await self.async_client.aforce_login(user)
        url = reverse("view_docket", args=[self.docket.pk, self.docket.slug])

        content = (await self.async_client.get(url)).content.decode()
        self.assertIn("Add Note", content)
        self.assertNotIn("Edit Note", content)
        self.assertIn(reverse("save_or_update_note"), content)
        self.assertNotIn(reverse("delete_note"), content)

        await sync_to_async(NoteFactory)(
            content_object=self.docket, user=user, name="My saved note"
        )
        content = (await self.async_client.get(url)).content.decode()
        self.assertIn("Edit Note", content)
        self.assertIn("My saved note", content)
        self.assertIn(reverse("delete_note"), content)


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_note_form_v1_waffle")
@override_flag("use_new_design", active=False)
class DocketNoteFormV1Test(TestCase):
    """Test that the legacy docket page keeps the v1 note form."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory(source=Docket.RECAP)

    async def test_docket_page_gets_the_v1_note_form(self) -> None:
        """Does the legacy docket page keep the v1 note form?"""
        r = await self.async_client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )

        self.assertTemplateUsed(r, "docket.html")
        self.assertTemplateNotUsed(r, "v2_docket.html")
        self.assertIs(type(r.context["note_form"]), NoteForm)


@override_settings(WAFFLE_CACHE_PREFIX="test_docket_tags_button_v2_waffle")
@override_flag("use_new_design", active=True)
class DocketTagsButtonV2Test(CottonComponentMixin, TestCase):
    """The Tags button of the v2 docket page and the tag data behind it.

    `WAFFLE_CACHE_PREFIX` isolates this class's flag cache namespace from
    parallel test workers, as DocketPageV2TemplateTest explains.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates a docket and a user with tags on it and on another docket, plus another user's tag on it."""
        cls.court = CourtFactory(id="cand", jurisdiction="FD")
        cls.docket = DocketFactory(
            court=cls.court,
            source=Docket.RECAP,
            idb_data=FjcIntegratedDatabaseFactory(),
        )
        cls.user = UserProfileWithParentsFactory().user
        # Applied out of name order, so the order asserted isn't the insertion order.
        cls.zoning = UserTagFactory(user=cls.user, name="zoning")
        cls.bankruptcy = UserTagFactory(user=cls.user, name="Bankruptcy")
        cls.associations = {
            tag.pk: DocketTag.objects.create(docket=cls.docket, tag=tag).pk
            for tag in (cls.zoning, cls.bankruptcy)
        }
        # Applied to another docket only, so it must stay out of this one's tags.
        cls.appeals = UserTagFactory(user=cls.user, name="appeals")
        DocketTag.objects.create(
            docket=DocketFactory(court=cls.court), tag=cls.appeals
        )
        # Another user's tag on the same docket, published, which stays out.
        cls.foreign = UserTagFactory(
            user=UserFactory(), name="foreign", published=True
        )
        DocketTag.objects.create(docket=cls.docket, tag=cls.foreign)

    async def page(self, url_name: str = "view_docket") -> HtmlElement:
        """Loads a tab of the v2 docket page and returns its parsed document."""
        r = await self.async_client.get(
            reverse(url_name, args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return fromstring(r.content.decode())

    async def button(self, url_name: str = "view_docket") -> HtmlElement:
        """Loads a tab as the fixture user and returns the Tags button's root."""
        await self.async_client.aforce_login(self.user)
        tree = await self.page(url_name)
        return tree.xpath("//*[@x-data='docketTagsButton']")[0]

    def render_logged_out(self, path: str) -> HtmlElement:
        """Renders the component alone for a visitor at a path and returns its markup."""
        html = self.render_component(
            '<c-docket-tags-button :docket="docket" :docket_tags="docket_tags" />',
            {
                "request": RequestFactory().get(path),
                "user": AnonymousUser(),
                "docket": self.docket,
                "docket_tags": {"options": [], "associations": {}},
            },
        )
        return fromstring(f"<div>{html}</div>")

    async def test_options_are_ordered_by_name_ignoring_case(self) -> None:
        """The applied tags come back alphabetically whatever their case or the order they were applied in."""
        tags = await user_docket_tags(self.user, self.docket)
        self.assertEqual(
            [option["label"] for option in tags["options"]],
            ["Bankruptcy", "zoning"],
        )

    async def test_options_carry_the_tag_ids(self) -> None:
        """Each option's value is the id of its tag."""
        tags = await user_docket_tags(self.user, self.docket)
        self.assertEqual(
            [option["value"] for option in tags["options"]],
            [self.bankruptcy.pk, self.zoning.pk],
        )

    async def test_only_tags_on_the_docket_are_options(self) -> None:
        """A tag of the user that is applied elsewhere, or nowhere, is left for the search to find."""
        tags = await user_docket_tags(self.user, self.docket)
        self.assertNotIn(
            self.appeals.pk, [option["value"] for option in tags["options"]]
        )

    async def test_every_option_is_selected(self) -> None:
        """The options are the combobox's selection on load."""
        tags = await user_docket_tags(self.user, self.docket)
        self.assertEqual(
            [option["selected"] for option in tags["options"]], [True, True]
        )

    async def test_associations_map_applied_tags_to_their_docket_tag(
        self,
    ) -> None:
        """Each applied tag points at the row that applies it, the one a detach deletes."""
        tags = await user_docket_tags(self.user, self.docket)
        self.assertEqual(tags["associations"], self.associations)

    async def test_other_users_tags_stay_out(self) -> None:
        """A tag another user applied to the docket is not among the options."""
        tags = await user_docket_tags(self.user, self.docket)
        self.assertNotIn(
            self.foreign.pk, [option["value"] for option in tags["options"]]
        )

    def test_tags_take_one_query(self) -> None:
        """The options and the associations come from a single query."""
        with self.assertNumQueries(1):
            async_to_sync(user_docket_tags)(self.user, self.docket)

    async def test_anonymous_users_have_no_tags(self) -> None:
        """A visitor gets empty tag data."""
        tags = await user_docket_tags(AnonymousUser(), self.docket)
        self.assertEqual(tags, {"options": [], "associations": {}})

    @override_flag("use_new_design", active=False)
    def test_legacy_page_gathers_no_tags(self) -> None:
        """Without the new design, the page's context holds no tags for a user who has some."""
        self.client.force_login(self.user)
        r = self.client.get(
            reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        )
        self.assertEqual(
            r.context["docket_tags"], {"options": [], "associations": {}}
        )

    def test_logged_out_button_links_to_sign_in(self) -> None:
        """A visitor's button is a link that returns to the current page after signing in."""
        path = reverse("view_docket", args=[self.docket.pk, self.docket.slug])
        link = self.render_logged_out(path).xpath("./a")[0]
        self.assertEqual(link.get("href"), f"{reverse('sign-in')}?next={path}")

    def test_logged_out_button_has_no_popover(self) -> None:
        """A visitor gets none of the markup that edits tags."""
        root = self.render_logged_out("/")
        self.assertEqual(len(root.xpath(".//*[@x-data or @popover]")), 0)

    async def test_every_tab_embeds_the_users_tags(self) -> None:
        """Each docket tab hands the combobox the tags applied to the docket as its options."""
        for url_name in ("view_docket", "docket_idb_data", "docket_parties"):
            with self.subTest(url_name=url_name):
                root = await self.button(url_name)
                script = root.xpath(
                    ".//*[@x-data='combobox']/template[@data-options]/script"
                )[0]
                self.assertEqual(
                    [option["label"] for option in json.loads(script.text)],
                    ["Bankruptcy", "zoning"],
                )

    async def test_button_embeds_the_associations(self) -> None:
        """The button's root holds the associations as JSON, keyed by tag id."""
        root = await self.button()
        script = root.xpath("./template[@data-associations]/script")[0]
        self.assertEqual(
            json.loads(script.text),
            {str(tag): pk for tag, pk in self.associations.items()},
        )

    async def test_combobox_searches_through_the_button(self) -> None:
        """The combobox leaves its options to the button, which listens for its searches."""
        root = await self.button()
        combobox = root.xpath(".//*[@x-data='combobox']")[0]
        self.assertIsNotNone(combobox.get("data-remote"))
        self.assertEqual(root.get("x-on:combobox-search"), "search")

    async def test_button_hands_the_script_its_settings(self) -> None:
        """The root carries what the script searches and saves with: the user, the docket, the v4 API URLs and a CSRF token."""
        root = await self.button()
        expected = {
            "data-user": str(self.user.pk),
            "data-docket": str(self.docket.pk),
            "data-tags-url": reverse("UserTag-list", kwargs={"version": "v4"}),
            "data-docket-tags-url": reverse(
                "DocketTag-list", kwargs={"version": "v4"}
            ),
        }
        for attribute, value in expected.items():
            with self.subTest(attribute=attribute):
                self.assertEqual(root.get(attribute), value)
        with self.subTest(attribute="data-csrf-token"):
            self.assertTrue(root.get("data-csrf-token"))

    async def test_button_toggles_its_popover(self) -> None:
        """The button names the popover it opens."""
        root = await self.button()
        target = root.xpath(".//button[@popovertarget]")[0].get(
            "popovertarget"
        )
        self.assertEqual(
            len(root.xpath(".//*[@popover][@id=$id]", id=target)), 1
        )

    async def test_popover_links_to_the_users_tag_list(self) -> None:
        """The popover links to the page listing all the user's tags."""
        root = await self.button()
        self.assertEqual(
            len(
                root.xpath(
                    ".//*[@popover]//a[@href=$href]",
                    href=reverse("tag_list", args=[self.user.username]),
                )
            ),
            1,
        )
