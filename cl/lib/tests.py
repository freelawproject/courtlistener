import datetime
import json
import logging
import pickle
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, cast
from unittest import mock
from unittest.mock import MagicMock, patch

import httpx
import instructor
import sentry_sdk
import time_machine
from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.auth.tokens import default_token_generator
from django.contrib.sessions.backends.base import SessionBase
from django.contrib.sites.requests import RequestSite
from django.core.cache import cache, caches
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.handlers.wsgi import WSGIHandler
from django.core.management import CommandError, call_command
from django.core.signals import got_request_exception
from django.db import models
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase
from django.template.response import TemplateResponse
from django.test import RequestFactory, override_settings
from django.urls import ResolverMatch, resolve, reverse
from django.utils.functional import SimpleLazyObject
from django.views.decorators.debug import (
    sensitive_post_parameters,
    sensitive_variables,
)
from django_ratelimit.exceptions import Ratelimited
from django_ratelimit.middleware import RatelimitMiddleware
from instructor.core.exceptions import IncompleteOutputException
from openai.resources.chat.completions import Completions
from openai.types.chat import ChatCompletion
from pydantic import BaseModel
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import (
    OutOfMemoryError,  # pyrefly:ignore[missing-module-attribute] Missing from the types-redis stubs, but redis-py has it
)
from requests.cookies import RequestsCookieJar
from sentry_sdk.consts import DEFAULT_OPTIONS as SENTRY_DEFAULT_OPTIONS
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.wsgi import SentryWsgiMiddleware
from sentry_sdk.transport import Transport
from sentry_sdk.utils import event_from_exception
from waffle.testutils import override_flag
lazy from sentry_sdk.envelope import Envelope

from cl.lib.auth import filter_by_email
from cl.lib.command_utils import read_ids_file
from cl.lib.courts import (
    get_active_court_from_cache,
    get_minimal_list_of_courts,
    lookup_child_courts_cache,
)
from cl.lib.date_time import midnight_pt
from cl.lib.decorators import (
    _memory_cache,
    clear_tiered_cache,
    document_model,
    tiered_cache,
)
from cl.lib.elasticsearch_utils import append_query_conjunctions
from cl.lib.file_validation import (
    PDF_HEADER_SEARCH_BYTES,
    content_is_pdf,
    is_too_large,
    validate_file_size,
)
from cl.lib.filesizes import convert_size_to_bytes
from cl.lib.llm import (
    call_llm,
    is_content_filter_error,
    is_token_limit_error,
)
from cl.lib.middleware import (
    V2_PARTIALS_PREFIX,
    WIP_PROPS,
    IncrementalNewTemplateMiddleware,
    SentryRequestMiddleware,
)
from cl.lib.mime_types import lookup_mime_type
from cl.lib.model_helpers import (
    choices_to_csv,
    clean_docket_number,
    clean_scotus_docket_number,
    clean_texas_docket_number,
    is_docket_number,
    is_texas_court,
    linkify_orig_docket_number,
    make_docket_number_core,
    make_scotus_docket_number_core,
    make_texas_docket_number_core,
    make_upload_path,
    normalize_texas_appellate_docket_number,
)
from cl.lib.pacer import (
    get_blocked_status,
    make_address_lookup_key,
    normalize_attorney_contact,
    normalize_attorney_role,
    normalize_us_state,
)
from cl.lib.pacer_session import (
    ProxyPacerSession,
    SessionData,
    get_or_cache_pacer_cookies,
    session_key,
)
from cl.lib.privacy_tools import anonymize
from cl.lib.ratelimiter import parse_rate
from cl.lib.recap_utils import needs_ocr
from cl.lib.redis_utils import (
    BestEffortWriteRedisCache,
    acquire_redis_lock,
    create_redis_semaphore,
    get_redis_interface,
    hset_if_lock_held,
    release_redis_lock,
    suppress_redis_write_errors,
)
from cl.lib.s3_cache import get_s3_cache, make_s3_cache_key
from cl.lib.search_index_utils import get_parties_from_case_name_bankr
from cl.lib.sentry import (
    before_send,
    redact_url_secrets,
    scrub_sensitive_data,
    sentry_request,
)
from cl.lib.sqlcommenter import QueryWrapper, SqlCommenter, add_sql_comment
from cl.lib.string_utils import normalize_dashes, trunc
from cl.lib.utils import (
    check_for_proximity_tokens,
    check_unbalanced_parenthesis,
    check_unbalanced_quotes,
    glob_files,
    resolve_active_tab,
    sanitize_unbalanced_parenthesis,
    sanitize_unbalanced_quotes,
)
from cl.people_db.models import Role
from cl.recap.models import UPLOAD_TYPE, FjcIntegratedDatabase, PacerHtmlFiles
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    OpinionClusterWithMultipleOpinionsFactory,
)
from cl.search.models import Court, Docket, Opinion, OpinionCluster
from cl.tests.cases import SimpleTestCase, TestCase
from cl.users.factories import UserFactory
from cl.users.models import UserProfile
from cl.users.tasks import send_new_account_emails
lazy from cl.lib.types import TabItem

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class TestPacerUtils(TestCase):
    fixtures = ["court_data.json"]

    def test_auto_blocking_small_bankr_docket(self) -> None:
        """Do we properly set small bankruptcy dockets to private?"""
        d = Docket()
        d.court = Court.objects.get(pk="akb")
        blocked, date_blocked = async_to_sync(get_blocked_status)(d)
        self.assertTrue(
            blocked,
            msg="Bankruptcy dockets with few entries should be blocked.",
        )
        blocked, date_blocked = async_to_sync(get_blocked_status)(
            d, count_override=501
        )
        self.assertFalse(
            blocked,
            msg="Bankruptcy dockets with many entries should not be blocked",
        )
        # This should stay blocked even though it's a big bankruptcy docket.
        d.blocked = True
        blocked, date_blocked = async_to_sync(get_blocked_status)(
            d, count_override=501
        )
        self.assertTrue(
            blocked,
            msg="Bankruptcy dockets that start blocked should stay blocked.",
        )


@mock.patch(
    "cl.lib.courts.get_cache_key_for_court_list",
    return_value="lib_test:minimal-court-list",
)
class TestCachedCourtUtils(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.parent_court = CourtFactory(id="parent_court")
        cls.child_court_1 = CourtFactory(
            id="child_1", jurisdiction="FB", parent_court=cls.parent_court
        )
        cls.child_court_2 = CourtFactory(
            id="child_2",
            jurisdiction="FB",
            parent_court=cls.parent_court,
        )
        cls.court_not_in_use = CourtFactory(in_use=False)

        cls.self_referencing_court = CourtFactory(
            id="self_ref", parent_court_id="self_ref"
        )
        cls.self_referencing_child_1 = CourtFactory(
            parent_court=cls.self_referencing_court
        )
        cls.self_referencing_child_1_1 = CourtFactory(
            parent_court=cls.self_referencing_court
        )
        cls.self_referencing_child_2 = CourtFactory(
            parent_court=cls.self_referencing_court
        )

    def setUp(self):
        # Pre-populate the cache with the court list
        with patch(
            "cl.lib.courts.get_cache_key_for_court_list",
            return_value="lib_test:minimal-court-list",
        ):
            get_minimal_list_of_courts()

    def test_can_get_active_courts_from_cache(self, mock_cache_key):
        with self.assertNumQueries(0):
            in_use_courts = get_active_court_from_cache()

        court_count = Court.objects.filter(in_use=True).count()
        self.assertEqual(len(in_use_courts), court_count)

    def test_can_handle_empty_inputs(self, mock_cache_key):
        with self.assertNumQueries(0):
            child_ids = lookup_child_courts_cache([])

        self.assertEqual(child_ids, set())

    def test_can_return_empty_set_for_court_w_no_child(self, mock_cache_key):
        with self.assertNumQueries(0):
            child_ids = lookup_child_courts_cache([self.court_not_in_use.pk])

        self.assertEqual(child_ids, set())

    def test_can_return_set_with_child_court_ids(self, mock_cache_key):
        with self.assertNumQueries(0):
            child_ids = lookup_child_courts_cache([self.parent_court.pk])

        self.assertSetEqual(
            {
                self.parent_court.pk,
                self.child_court_1.pk,
                self.child_court_2.pk,
            },
            child_ids,
        )

    def test_can_handle_self_referencing_courts(self, mock_cache_key):
        with self.assertNumQueries(0):
            child_ids = lookup_child_courts_cache(
                [self.self_referencing_court.pk]
            )

        self.assertSetEqual(
            {
                self.self_referencing_court.pk,
                self.self_referencing_child_1.pk,
                self.self_referencing_child_1_1.pk,
                self.self_referencing_child_2.pk,
            },
            child_ids,
        )

    @mock.patch("cl.lib.redis_utils.logger")
    @mock.patch("cl.lib.courts.cache")
    def test_a_full_redis_still_returns_the_court_list(
        self,
        mock_cache: MagicMock,
        mock_logger: MagicMock,
        mock_cache_key: MagicMock,
    ) -> None:
        """Does a refused cache write still return the courts from the DB?

        The court list is built on every search form, so a full Redis
        (#8254) must not turn it into an error.
        """
        mock_cache.get.return_value = None
        mock_cache.set.side_effect = OutOfMemoryError("full")

        courts = get_minimal_list_of_courts()

        self.assertEqual(len(courts), Court.objects.count())
        mock_logger.warning.assert_called_once()

    def tearDown(self):
        cache.delete("lib_test:minimal-court-list")
        return super().tearDown()


@override_settings(
    EGRESS_PROXY_HOSTS=["http://proxy_1:9090", "http://proxy_2:9090"]
)
class TestPacerSessionUtils(TestCase):
    def setUp(self) -> None:
        r = get_redis_interface("CACHE", decode_responses=False)
        # Clear cached session keys to prevent data inconsistencies.
        key = r.keys(session_key % "test_user_new_cookie")
        if key:
            r.delete(*key)
        self.test_cookies = httpx.Cookies()
        self.test_cookies.set("PacerSession", "this-is-a-test")
        r.set(
            session_key % "test_user_new_format",
            pickle.dumps(
                SessionData(self.test_cookies, "http://proxy_1:9090")
            ),
            ex=60 * 60,
        )
        r.set(
            session_key % "test_new_format_almost_expired",
            pickle.dumps(
                SessionData(self.test_cookies, "http://proxy_1:9090")
            ),
            ex=60,
        )

    def test_pick_random_proxy_when_list_is_available(self):
        """Does ProxyPacerSession choose a random proxy from the available list?"""
        session = ProxyPacerSession(username="test", password="password")
        self.assertIn(
            session.proxy_address,
            ["http://proxy_1:9090", "http://proxy_2:9090"],
        )

    @patch("cl.lib.pacer_session.log_into_pacer")
    def test_compute_new_cookies_with_new_format(self, mock_log_into_pacer):
        """Are we using the dataclass for new cookies?"""
        mock_log_into_pacer.return_value = SessionData(
            self.test_cookies,
            "http://proxy_1:9090",
        )
        session_data = async_to_sync(get_or_cache_pacer_cookies)(
            "test_user_new_cookie", username="test", password="password"
        )
        self.assertEqual(mock_log_into_pacer.call_count, 1)
        self.assertIsInstance(session_data, SessionData)
        self.assertEqual(session_data.proxy_address, "http://proxy_1:9090")

    @patch("cl.lib.pacer_session.log_into_pacer")
    def test_parse_cookie_proxy_pair_properly(self, mock_log_into_pacer):
        """Can we parse the dataclass from cache properly?"""
        session_data = async_to_sync(get_or_cache_pacer_cookies)(
            "test_user_new_format", username="test", password="password"
        )
        self.assertEqual(mock_log_into_pacer.call_count, 0)
        self.assertIsInstance(session_data, SessionData)
        self.assertEqual(session_data.proxy_address, "http://proxy_1:9090")

    @patch("cl.lib.pacer_session.log_into_pacer")
    def test_compute_cookies_for_almost_expired_data(
        self, mock_log_into_pacer
    ):
        """Are we using the dataclass when re-computing session?"""
        mock_log_into_pacer.return_value = SessionData(
            self.test_cookies, "http://proxy_2:9090"
        )

        # Attempts to get almost expired cookies with the new format from cache
        # Expects refresh.
        session_data = async_to_sync(get_or_cache_pacer_cookies)(
            "test_new_format_almost_expired",
            username="test",
            password="password",
        )
        self.assertIsInstance(session_data, SessionData)
        self.assertEqual(mock_log_into_pacer.call_count, 1)
        self.assertEqual(session_data.proxy_address, "http://proxy_2:9090")


@override_settings(EGRESS_PROXY_HOSTS=["http://proxy_1:9090"])
class TestPacerCookieTransport(SimpleTestCase):
    """Check PACER proxy cookies and cache serialization without services."""

    async def test_proxy_session_keeps_secure_cookies_set_by_responses(
        self,
    ) -> None:
        """Does ProxyPacerSession keep sending cookies PACER marks Secure?"""

        def respond(request: httpx.Request) -> httpx.Response:
            """Refresh the session cookie before redirecting to a document."""
            self.assertEqual(request.url.scheme, "http")
            self.assertEqual(request.headers["X-WhSentry-TLS"], "true")
            if request.url.path == "/start":
                return httpx.Response(
                    HTTPStatus.FOUND,
                    headers={
                        "Location": "https://ecf.miwd.uscourts.gov/doc1/1",
                        "Set-Cookie": (
                            "NextGenCSO=refreshed; Domain=.uscourts.gov; "
                            "Path=/; Secure"
                        ),
                    },
                )
            self.assertIn("NextGenCSO=refreshed", request.headers["Cookie"])
            return httpx.Response(HTTPStatus.OK)

        async with ProxyPacerSession(
            proxy="http://proxy_1:9090",
            mounts={"http://": httpx.MockTransport(respond)},
        ) as session:
            response = await session.get(
                "https://ecf.miwd.uscourts.gov/start", auto_login=False
            )
            self.assertEqual(len(response.history), 1)
            await session.post(
                "https://ecf.miwd.uscourts.gov/doc1/1", auto_login=False
            )

    @patch.object(ProxyPacerSession, "_prepare_login_request")
    async def test_proxy_session_keeps_cookies_after_login(
        self, mock_login_request: mock.AsyncMock
    ) -> None:
        """Does async login leave cookies usable by proxy-rewritten requests?"""
        mock_login_request.return_value = httpx.Response(
            HTTPStatus.OK,
            json={"loginResult": "0", "nextGenCSO": "token"},
        )
        async with ProxyPacerSession(
            username="test", password="password", proxy="http://proxy_1:9090"
        ) as session:
            await session.login()
            mock_login_request.assert_awaited_once()
            request = session.build_request(
                "POST", "http://ecf.miwd.uscourts.gov/doc1/1"
            )
            self.assertIn("NextGenCSO=token", request.headers["Cookie"])

    def test_session_data_pickles_without_project_classes(self) -> None:
        """Can HTTPX cookies round-trip through the Redis pickle format?"""
        response = httpx.Response(
            HTTPStatus.OK,
            request=httpx.Request("GET", "https://ecf.miwd.uscourts.gov/"),
            headers={
                "Set-Cookie": "NextGenCSO=x; Domain=.uscourts.gov; Path=/; Secure"
            },
        )
        session_data = SessionData(response.cookies, "http://proxy_1:9090")

        pickled = pickle.dumps(session_data)
        self.assertNotIn(b"InsecureCookieJar", pickled)
        restored = pickle.loads(pickled)
        self.assertIs(type(restored.cookies), httpx.Cookies)
        self.assertEqual(restored.proxy_address, "http://proxy_1:9090")
        cookie = next(iter(restored.cookies.jar))
        self.assertEqual(cookie.value, "x")
        self.assertEqual(cookie.domain, ".uscourts.gov")
        self.assertEqual(cookie.path, "/")
        self.assertFalse(cookie.secure)

    def test_session_data_restores_legacy_cookie_jar(self) -> None:
        """Can cached Requests cookies still be used after the migration?"""
        jar = RequestsCookieJar()
        jar.set("NextGenCSO", "legacy", domain=".uscourts.gov", secure=True)
        session_data = SessionData(None)
        session_data.__setstate__(
            {"cookies": jar, "proxy_address": "http://proxy_1:9090"}
        )
        self.assertIsInstance(session_data.cookies, httpx.Cookies)
        restored = pickle.loads(pickle.dumps(session_data))
        cookie = next(iter(restored.cookies.jar))
        self.assertEqual(cookie.value, "legacy")
        self.assertFalse(cookie.secure)

    def test_session_data_accepts_missing_cookies(self) -> None:
        """Can SessionData still be built without cookies?"""
        session_data = pickle.loads(pickle.dumps(SessionData(None)))
        self.assertIsNone(session_data.cookies)
        self.assertEqual(session_data.proxy_address, "http://proxy_1:9090")


class TestStringUtils(SimpleTestCase):
    def test_trunc(self) -> None:
        """Does trunc give us the results we expect?"""

        class TestType(TypedDict, total=False):
            length: int
            result: str
            ellipsis: str

        s = "Henry wants apple."
        tests: tuple[TestType, ...] = (
            # Simple case
            {"length": 13, "result": "Henry wants"},
            # Off by one cases
            {"length": 4, "result": "Henr"},
            {"length": 5, "result": "Henry"},
            {"length": 6, "result": "Henry"},
            # Do we include the length of the ellipsis when measuring?
            {"length": 12, "ellipsis": "...", "result": "Henry..."},
            # What happens when an alternate ellipsis is used instead?
            {"length": 15, "ellipsis": "....", "result": "Henry wants...."},
            # Do we cut properly when no spaces are found?
            {"length": 2, "result": "He"},
            # Do we cut properly when ellipsizing if no spaces found?
            {"length": 6, "ellipsis": "...", "result": "Hen..."},
            # Do we return the whole s when length >= s?
            {"length": 50, "result": s},
        )
        for test_dict in tests:
            result = trunc(
                s=s,
                length=test_dict["length"],
                ellipsis=test_dict.get("ellipsis", None),
            )
            self.assertEqual(
                result,
                test_dict["result"],
                msg="Failed with dict: {}.\n{} != {}".format(
                    test_dict, result, test_dict["result"]
                ),
            )
            self.assertTrue(
                len(result) <= test_dict["length"],
                msg="Failed with dict: {}.\n{} is longer than {}".format(
                    test_dict, result, test_dict["length"]
                ),
            )

    def test_anonymize(self) -> None:
        """Can we properly anonymize SSNs, EINs, and A-Numbers?"""
        # Simple cases. Anonymize them.
        self.assertEqual(anonymize("111-11-1111"), ("XXX-XX-XXXX", True))
        self.assertEqual(anonymize("11-1111111"), ("XX-XXXXXXX", True))
        self.assertEqual(anonymize("A11111111"), ("AXXXXXXXX", True))
        self.assertEqual(anonymize("A111111111"), ("AXXXXXXXX", True))

        # Starting or ending with letters isn't an SSN
        self.assertEqual(anonymize("A111-11-1111"), ("A111-11-1111", False))
        self.assertEqual(anonymize("111-11-1111A"), ("111-11-1111A", False))

        # Matches in a sentence
        self.assertEqual(
            anonymize("Term 111-11-1111 Term"),
            ("Term XXX-XX-XXXX Term", True),
        )
        self.assertEqual(
            anonymize("Term 11-1111111 Term"), ("Term XX-XXXXXXX Term", True)
        )
        self.assertEqual(
            anonymize("Term A11111111 Term"), ("Term AXXXXXXXX Term", True)
        )

        # Multiple matches
        self.assertEqual(
            anonymize("Term 111-11-1111 Term 111-11-1111 Term"),
            ("Term XXX-XX-XXXX Term XXX-XX-XXXX Term", True),
        )

    def test_dash_handling(self) -> None:
        """Can we convert dashes nicely?"""
        tests = {
            "en dash –": "en dash -",  # En-dash
            "em dash —": "em dash -",  # Em-dash
            "dash -": "dash -",  # Regular dash
        }
        for test, answer in tests.items():
            computed = normalize_dashes(test)
            self.assertEqual(computed, answer)


class TestModelHelpers(TestCase):
    """Test the model_utils helper functions."""

    fixtures = ["test_court.json"]

    def setUp(self) -> None:
        self.court = Court.objects.get(pk="test")
        self.docket = Docket(case_name="Docket", court=self.court)
        self.opinioncluster = OpinionCluster(
            case_name="Hotline Bling",
            docket=self.docket,
            date_filed=datetime.date(2015, 12, 14),
        )
        self.opinion = Opinion(
            cluster=self.opinioncluster, type="Lead Opinion"
        )

    def test_make_upload_path_works_with_opinions(self) -> None:
        expected = "mp3/2015/12/14/hotline_bling.mp3"
        self.opinion.file_with_date = datetime.date(2015, 12, 14)
        path = make_upload_path(self.opinion, "hotline_bling.mp3")
        self.assertEqual(expected, path)

    def test_making_docket_number_core(self) -> None:
        expected = "1201032"
        self.assertEqual(
            make_docket_number_core("2:12-cv-01032-JKG-MJL"), expected
        )
        self.assertEqual(
            make_docket_number_core("12-cv-01032-JKG-MJL"), expected
        )
        self.assertEqual(make_docket_number_core("2:12-cv-01032"), expected)
        self.assertEqual(make_docket_number_core("12-cv-01032"), expected)
        self.assertEqual(
            make_docket_number_core(
                "CIVIL ACTION NO. 7:17\u2013CV\u201300426"
            ),
            "1700426",
        )
        self.assertEqual(
            make_docket_number_core("Case No.1:19-CV-00118-MRB"), "1900118"
        )

        # Do we automatically zero-pad short docket numbers?
        self.assertEqual(make_docket_number_core("12-cv-1032"), expected)

        # Case type up to 5 letters.
        self.assertEqual(
            make_docket_number_core("4:25-crcor-00029"), "2500029"
        )

        # bankruptcy numbers
        self.assertEqual(make_docket_number_core("12-33112"), "12033112")
        self.assertEqual(make_docket_number_core("12-00001"), "12000001")
        self.assertEqual(make_docket_number_core("12-0001"), "12000001")
        self.assertEqual(make_docket_number_core("06-10672-DHW"), "06010672")

        # docket_number fields can be null. If so, the core value should be
        # an empty string.
        self.assertEqual(make_docket_number_core(None), "")

    def test_is_texas_court(self) -> None:
        """Can we identify Texas courts?"""
        test_cases = [
            ("tex", True),
            ("texcrimapp", True),
            ("txctapp01", True),
            ("texdistct127", True),
            ("texcrimdistct127", True),
            ("texctyct001", True),
            ("scotus", False),
            ("ca5", False),
            ("txwd", False),  # Federal district in Texas
        ]
        for court_id, expected in test_cases:
            with self.subTest(court_id=court_id):
                self.assertEqual(is_texas_court(court_id), expected)

    def test_clean_texas_docket_number(self) -> None:
        """Can we extract Texas docket numbers from dirty input?"""
        test_cases = [
            ("Case Number: AP-77,129; 04-97-00972-CV", "04-97-00972-CV"),
            ("Case Number: 04-97-00972-CV", "04-97-00972-CV"),
            ("Case Number: 04-97-00972-CV; AP-77,129", "04-97-00972-CV"),
            ("AP-77,129, 04-97-00972-CV, and WR-70,849-04", "04-97-00972-CV"),
            ("04-97-00972-CV", "04-97-00972-CV"),
            ("AP-77,129", "AP-77,129"),
            ("WR-70,849-04", "WR-70,849-04"),
            ("A-4369-A", "A-4369-A"),
            (None, ""),
            ("", ""),
            ("garbage text", ""),
        ]
        for i, (input_dn, expected) in enumerate(test_cases):
            with self.subTest(input_dn=input_dn):
                self.assertEqual(
                    clean_texas_docket_number(input_dn),
                    expected,
                    f"Failed test case {i}",
                )

    def test_texas_docket_number_core(self) -> None:
        """Can we correctly normalize Texas docket numbers?"""
        self.assertEqual(
            make_texas_docket_number_core("04-97-00972-CV"), "049700972cv"
        )
        self.assertEqual(
            make_texas_docket_number_core("01-18-00277-CR"), "011800277cr"
        )
        self.assertEqual(make_texas_docket_number_core("AP-77,129"), "ap77129")
        self.assertEqual(
            make_texas_docket_number_core("WR-70,849-04"), "wr7084904"
        )
        self.assertEqual(make_texas_docket_number_core("A-4369-A"), "a4369a")
        self.assertEqual(make_texas_docket_number_core("C-2302"), "c2302")

        # Dirty input should be cleaned first, then normalized
        self.assertEqual(
            make_texas_docket_number_core("Case Number: 04-97-00972-CV"),
            "049700972cv",
        )

        # Invalid input returns empty string
        self.assertEqual(make_texas_docket_number_core("garbage text"), "")
        self.assertEqual(make_texas_docket_number_core(None), "")

    def test_normalize_texas_appellate_docket_number(self) -> None:
        test_cases = [
            ("01-00-0387-CV", "01-00-00387-cv"),
            ("04-97-00972-CV", "04-97-00972-cv"),
            ("0199-01326-CR", "01-99-01326-cr"),
            ("09-01-404-CR", "09-01-00404-cr"),
            ("10-11-196-CR", "10-11-00196-cr"),
            ("09-11-717-R", "09-11-00717-cr"),
            ("12-14438", "12-14438"),
            ("AP-77,129", "ap-77,129"),
            ("WR-70,849-04", "wr-70,849-04"),
            ("A-4369-A", "a-4369-a"),
        ]
        for i, (input_dn, expected) in enumerate(test_cases):
            with self.subTest(input_dn=input_dn):
                self.assertEqual(
                    normalize_texas_appellate_docket_number(input_dn),
                    expected,
                    f"Failed test case {i}",
                )

    def test_avoid_generating_docket_number_core(self) -> None:
        """Can we avoid generating docket_number_core when the docket number format doesn't match a valid format or if a string contains more than one docket number?"""
        # Not valid docket number formats for district, bankruptcy or appellate
        self.assertEqual(make_docket_number_core("Nos. C 123-80-123-82"), "")
        self.assertEqual(make_docket_number_core("Nos. C 123-80-123"), "")
        self.assertEqual(
            make_docket_number_core("Nos. 212-213, Dockets 27264, 27265"), ""
        )

        # Multiple valid docket numbers
        self.assertEqual(
            make_docket_number_core(
                "Nos. 14-13542, 14-13657, 15-10967, 15-11166"
            ),
            "",
        )
        self.assertEqual(make_docket_number_core("12-33112, 12-33112"), "")
        self.assertEqual(
            make_docket_number_core(
                "CIVIL ACTION NO. 7:17-CV-00426,  7:17-CV-00426"
            ),
            "",
        )

    def test_clean_docket_number(self) -> None:
        """Can we clean and return a docket number if it has a valid format?"""
        test_cases = {
            # Not valid docket number formats for district, bankruptcy or appellate
            # no docket number returned
            "Nos. C 123-80-123-82": "",
            "Nos. C 123-80-123": "",
            "Nos. 212-213": "",
            # Multiple valid docket numbers, no docket number returned
            "Nos. 14-13542, 14-13657, 15-10967, 15-11166": "",
            "12-33112, 12-33112": "",
            # One valid docket number, return the cleaned number
            "CIVIL ACTION NO. 7:17-CV-00426": "7:17-cv-00426",
            "Case No.1:19-CV-00118-MRB": "1:19-cv-00118",
            "Case 12-33112": "12-33112",
            "12-33112": "12-33112",
            "12-cv-01032-JKG-MJL": "12-cv-01032",
            "Nos. 212-213, Dockets 27264, 27265": "",
            "Nos. 12-213, Dockets 27264, 27265": "12-213",
        }

        for raw, expected in test_cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_docket_number(raw), expected)

    def test_is_docket_number(self) -> None:
        """Test is_docket_number method correctly detects a docket number."""
        self.assertEqual(is_docket_number("1:21-cv-1234-ABC"), True)
        self.assertEqual(is_docket_number("1:21-cv-1234"), True)
        self.assertEqual(is_docket_number("1:21-bk-1234"), True)
        self.assertEqual(is_docket_number("21-1234"), True)
        self.assertEqual(is_docket_number("21-cv-1234"), True)
        self.assertEqual(is_docket_number("21 1234"), False)
        self.assertEqual(is_docket_number("14 august"), False)
        self.assertEqual(is_docket_number("21-string"), False)
        self.assertEqual(is_docket_number("string-2134"), False)
        self.assertEqual(is_docket_number("21"), False)

    def test_making_scotus_docket_number_core(self) -> None:
        """Test make_scotus_docket_number_core method correctly creates docket number core for scotus dockets."""
        test_cases = [
            # None or empty inputs
            (None, ""),
            ("", ""),
            # SCOTUS A dockets
            ("16A985", "16A00985"),
            ("16a985", "16A00985"),
            ("22A1", "22A00001"),
            ("22A12345", "22A12345"),
            # SCOTUS appellate style docket numbers (YY-NNNNNN)
            ("12-33112", "12033112"),
            ("12-000001", "12000001"),
            ("06-10672", "06010672"),
            # Non-matching SCOTUS docket numbers
            ("23-cv-001", ""),
            # Mixed formats: NN-NNNN is prioritized over NNA
            ("No. 01A576 (01-8099)", "01008099"),
            ("No. 01-8148 (01A587)", "01008148"),
            # Single NN-NNNN with multiple NNA is still valid
            ("No. 01-8148 01A578 01A578", "01008148"),
            # Multiple NN-NNNN: picks lexicographically smallest
            ("No. 01-8149 01-8148", "01008148"),
            # Multiple NNA: picks lexicographically smallest
            ("No. 01A578 01A576", "01A00576"),
        ]

        for input_value, expected in test_cases:
            with self.subTest(input=input_value, expected=expected):
                self.assertEqual(
                    make_scotus_docket_number_core(input_value), expected
                )

    @mock.patch("cl.lib.model_helpers.logger")
    def test_making_scotus_docket_number_core_logs_multiple(
        self, mock_logger: mock.MagicMock
    ) -> None:
        """Test that multiple docket numbers of the same type log a warning and return the lexicographically smallest match."""
        warning_cases = [
            ("No. 01A578 01A576", "01A00576"),
            ("No. 01-8149 01-8148", "01008148"),
        ]
        for input_value, expected in warning_cases:
            with self.subTest(input=input_value):
                mock_logger.reset_mock()
                result = make_scotus_docket_number_core(input_value)
                self.assertEqual(result, expected)
                mock_logger.warning.assert_called_once()

    def test_clean_scotus_docket_number(self) -> None:
        """Test clean_scotus_docket_number prioritizes NN-NNNN format."""
        test_cases = {
            # Empty/None inputs
            None: "",
            "": "",
            # Single NN-NNNN format
            "No. 01-8148": "01-8148",
            "12-33112": "12-33112",
            # Single NNA format
            "16A985": "16a985",
            "Docket: 01A576": "01a576",
            # Mixed: NN-NNNN takes priority
            "No. 01A576 (01-8099)": "01-8099",
            "No. 01-8148 (01A587)": "01-8148",
            # Single NN-NNNN with multiple NNA is valid
            "No. 01-8148 01A578 01A579": "01-8148",
            # Multiple NN-NNNN: picks lexicographically smallest
            "No. 01-8149 01-8148": "01-8148",
            "01-8200, 01-8100": "01-8100",
            # Lexicographic sort picks "01-10" over "01-9" (not numerically
            # smaller, but deterministic regardless of input order)
            "01-9, 01-10": "01-10",
            "01-10, 01-9": "01-10",
            # Multiple NNA: picks lexicographically smallest
            "No. 01A578 01A576": "01a576",
            # No matches
            "23-cv-001": "",
        }
        for raw, expected in test_cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_scotus_docket_number(raw), expected)

    @mock.patch("cl.lib.model_helpers.logger")
    def test_clean_scotus_docket_number_logs_multiple(
        self, mock_logger: mock.MagicMock
    ) -> None:
        """Test that multiple same-type docket numbers log a warning and return the lexicographically smallest match."""
        warning_cases = [
            ("No. 01A578 01A576", "01a576"),
            ("No. 01-8149 01-8148", "01-8148"),
            ("01-8148, 01-8149 01A578", "01-8148"),
        ]
        for raw, expected in warning_cases:
            with self.subTest(raw=raw):
                mock_logger.reset_mock()
                result = clean_scotus_docket_number(raw)
                self.assertEqual(result, expected)
                mock_logger.warning.assert_called_once()


class S3PrivateUUIDStorageTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.docket = DocketFactory.create()

    def test_file_save_with_path(self) -> None:
        """Does saving a file create directories and filenames correctly?"""
        pf = PacerHtmlFiles(
            content_object=self.docket,
            upload_type=UPLOAD_TYPE.DOCKET,
        )
        pf.filepath.save("test.html", ContentFile(b"asdf"))
        self.assertIn("recap-data/", pf.filepath.name)
        self.assertIn(".html", pf.filepath.name)


class TestMimeLookup(SimpleTestCase):
    """Test the Mime type lookup function(s)."""

    def test_unsupported_extension_returns_octetstream(self) -> None:
        """For a bad extension, do we return the proper default?"""
        tests = [
            "/var/junk/filename.something.xyz",
            "../var/junk/~filename_something",
            "../../junk.junk.xxx",
        ]
        for test in tests:
            self.assertEqual(
                "application/octet-stream", lookup_mime_type(test)
            )

    def test_known_good_mimetypes(self) -> None:
        """For known good mimetypes, make sure we return the right value."""
        tests = {
            "mp3/2015/1/1/something_v._something_else.mp3": "audio/mpeg",
            "doc/2015/1/1/voutila_v._bonvini.doc": "application/msword",
            "pdf/2015/1/1/voutila_v._bonvini.pdf": "application/pdf",
            "txt/2015/1/1/voutila_v._bonvini.txt": "text/plain",
        }
        for test_path in tests.keys():
            self.assertEqual(tests.get(test_path), lookup_mime_type(test_path))


class TestPACERPartyParsing(SimpleTestCase):
    """Various tests for the PACER party parsers."""

    def test_attorney_role_normalization(self) -> None:
        """Can we normalize the attorney roles into a small number of roles?"""
        pairs = [
            {
                "q": "(Inactive)",
                "a": {
                    "role": Role.INACTIVE,
                    "date_action": None,
                    "role_raw": "(Inactive)",
                },
            },
            {
                "q": "ATTORNEY IN SEALED GROUP",
                "a": {
                    "role": Role.ATTORNEY_IN_SEALED_GROUP,
                    "date_action": None,
                    "role_raw": "ATTORNEY IN SEALED GROUP",
                },
            },
            {
                "q": "ATTORNEY TO BE NOTICED",
                "a": {
                    "role": Role.ATTORNEY_TO_BE_NOTICED,
                    "date_action": None,
                    "role_raw": "ATTORNEY TO BE NOTICED",
                },
            },
            {
                "q": "Bar Status: ACTIVE",
                "a": {
                    "role": None,
                    "date_action": None,
                    "role_raw": "Bar Status: ACTIVE",
                },
            },
            {
                "q": "DISBARRED 02/19/2010",
                "a": {
                    "role": Role.DISBARRED,
                    "date_action": datetime.date(2010, 2, 19),
                    "role_raw": "DISBARRED 02/19/2010",
                },
            },
            {
                "q": "Designation: ADR Pro Bono Limited Scope Counsel",
                "a": {
                    "role": None,
                    "date_action": None,
                    "role_raw": "Designation: ADR Pro Bono Limited Scope "
                    "Counsel",
                },
            },
            {
                "q": "LEAD ATTORNEY",
                "a": {
                    "role": Role.ATTORNEY_LEAD,
                    "date_action": None,
                    "role_raw": "LEAD ATTORNEY",
                },
            },
            {
                "q": "PRO HAC VICE",
                "a": {
                    "role": Role.PRO_HAC_VICE,
                    "date_action": None,
                    "role_raw": "PRO HAC VICE",
                },
            },
            {
                "q": "SELF- TERMINATED: 01/14/2013",
                "a": {
                    "role": Role.SELF_TERMINATED,
                    "date_action": datetime.date(2013, 1, 14),
                    "role_raw": "SELF- TERMINATED: 01/14/2013",
                },
            },
            {
                "q": "SUSPENDED 01/22/2016",
                "a": {
                    "role": Role.SUSPENDED,
                    "date_action": datetime.date(2016, 1, 22),
                    "role_raw": "SUSPENDED 01/22/2016",
                },
            },
            {
                "q": "TERMINATED: 01/01/2007",
                "a": {
                    "role": Role.TERMINATED,
                    "date_action": datetime.date(2007, 1, 1),
                    "role_raw": "TERMINATED: 01/01/2007",
                },
            },
            {
                "q": "Blagger jabber",
                "a": {
                    "role": None,
                    "date_action": None,
                    "role_raw": "Blagger jabber",
                },
            },
        ]
        for pair in pairs:
            print(
                f"Normalizing PACER role of '{pair['q']}' to '{pair['a']}'...",
                end="",
            )
            result = normalize_attorney_role(cast("str", pair["q"]))
            self.assertEqual(result, pair["a"])
            print("✓")

    def test_state_normalization(self) -> None:
        pairs = [
            {"q": "CA", "a": "CA"},
            {"q": "ca", "a": "CA"},
            {"q": "California", "a": "CA"},
            {"q": "california", "a": "CA"},
        ]
        for pair in pairs:
            print(
                f"Normalizing state of '{pair['q']}' to '{pair['a']}'...",
                end="",
            )
            result = normalize_us_state(pair["q"])
            self.assertEqual(result, pair["a"])
            print("✓")

    def test_normalize_atty_contact(self) -> None:
        pairs = [
            {
                # Email and phone number
                "q": "Landye Bennett Blumstein LLP\n"
                "701 West Eighth Avenue, Suite 1200\n"
                "Anchorage, AK 99501\n"
                "907-276-5152\n"
                "Email: brucem@lbblawyers.com",
                "a": (
                    {
                        "name": "Landye Bennett Blumstein LLP",
                        "address1": "701 West Eighth Ave.",
                        "address2": "Suite 1200",
                        "city": "Anchorage",
                        "state": "AK",
                        "zip_code": "99501",
                        "lookup_key": "701westeighthavesuite1200anchoragelandyebennettblumsteinak99501",
                    },
                    {
                        "email": "brucem@lbblawyers.com",
                        "phone": "(907) 276-5152",
                        "fax": "",
                    },
                ),
            },
            {
                # PO Box
                "q": "Sands Anderson PC\n"
                "P.O. Box 2188\n"
                "Richmond, VA 23218-2188\n"
                "(804) 648-1636",
                "a": (
                    {
                        "name": "Sands Anderson PC",
                        "address1": "P.O. Box 2188",
                        "city": "Richmond",
                        "state": "VA",
                        "zip_code": "23218-2188",
                        "lookup_key": "pobox2188richmondsandsandersonva232182188",
                    },
                    {
                        "phone": "(804) 648-1636",
                        "fax": "",
                        "email": "",
                    },
                ),
            },
            {
                # Lowercase state (needs normalization)
                "q": "Sands Anderson PC\n"
                "P.O. Box 2188\n"
                "Richmond, va 23218-2188\n"
                "(804) 648-1636",
                "a": (
                    {
                        "name": "Sands Anderson PC",
                        "address1": "P.O. Box 2188",
                        "city": "Richmond",
                        "state": "VA",
                        "zip_code": "23218-2188",
                        "lookup_key": "pobox2188richmondsandsandersonva232182188",
                    },
                    {
                        "phone": "(804) 648-1636",
                        "fax": "",
                        "email": "",
                    },
                ),
            },
            {
                # Phone, fax, and email -- the whole package.
                "q": "Susman Godfrey, LLP\n"
                "1201 Third Avenue, Suite 3800\n"
                "Seattle, WA 98101\n"
                "206-373-7381\n"
                "Fax: 206-516-3883\n"
                "Email: fshort@susmangodfrey.com",
                "a": (
                    {
                        "name": "Susman Godfrey, LLP",
                        "address1": "1201 Third Ave.",
                        "address2": "Suite 3800",
                        "city": "Seattle",
                        "state": "WA",
                        "zip_code": "98101",
                        "lookup_key": "1201thirdavesuite3800seattlesusmangodfreywa98101",
                    },
                    {
                        "phone": "(206) 373-7381",
                        "fax": "(206) 516-3883",
                        "email": "fshort@susmangodfrey.com",
                    },
                ),
            },
            {
                # No recipient name
                "q": "211 E. Livingston Ave\n"
                "Columbus, OH 43215\n"
                "(614) 228-3727\n"
                "Email:",
                "a": (
                    {
                        "address1": "211 E. Livingston Ave",
                        "city": "Columbus",
                        "state": "OH",
                        "zip_code": "43215",
                        "lookup_key": "211elivingstonavecolumbusoh43215",
                    },
                    {
                        "phone": "(614) 228-3727",
                        "email": "",
                        "fax": "",
                    },
                ),
            },
            {
                # Weird ways of doing phone numbers
                "q": """1200 Boulevard Tower
                    1018 Kanawha Boulevard, E
                    Charleston, WV 25301
                    304/342-3174
                    Fax: 304/342-0448
                    Email: caglelaw@aol.com
                """,
                "a": (
                    {
                        "address1": "1018 Kanawha Blvd., E",
                        "address2": "1200 Blvd. Tower",
                        "city": "Charleston",
                        "state": "WV",
                        "zip_code": "25301",
                        "lookup_key": "1018kanawhablvde1200blvdtowercharlestonwv25301",
                    },
                    {
                        "phone": "(304) 342-3174",
                        "fax": "(304) 342-0448",
                        "email": "caglelaw@aol.com",
                    },
                ),
            },
            {
                # Empty fax numbers (b/c PACER).
                "q": """303 E 17th Ave
                    Suite 300
                    Denver, CO 80203
                    303-861-1764
                    Fax:
                    Email: jeff@dyerberens.com
            """,
                "a": (
                    {
                        "address1": "303 E 17th Ave",
                        "address2": "Suite 300",
                        "city": "Denver",
                        "state": "CO",
                        "zip_code": "80203",
                        "lookup_key": "303e17thavesuite300denverco80203",
                    },
                    {
                        "phone": "(303) 861-1764",
                        "fax": "",
                        "email": "jeff@dyerberens.com",
                    },
                ),
            },
            {
                # Funky phone number
                "q": """Guerrini Law Firm
                    106 SOUTH MENTOR AVE. #150
                    Pasadena, CA 91106
                    626-229-9611-202
                    Fax: 626-229-9615
                    Email: guerrini@guerrinilaw.com
                """,
                "a": (
                    {
                        "name": "Guerrini Law Firm",
                        "address1": "106 South Mentor Ave.",
                        "address2": "# 150",
                        "city": "Pasadena",
                        "state": "CA",
                        "zip_code": "91106",
                        "lookup_key": "106southmentorave150pasadenaguerrinilawfirmca91106",
                    },
                    {
                        "phone": "",
                        "fax": "(626) 229-9615",
                        "email": "guerrini@guerrinilaw.com",
                    },
                ),
            },
            {
                "q": """Duncan & Sevin, LLC
                    400 Poydras St.
                    Suite 1200
                    New Orleans, LA 70130
                """,
                "a": (
                    {
                        "name": "Duncan & Sevin, LLC",
                        "address1": "400 Poydras St.",
                        "address2": "Suite 1200",
                        "city": "New Orleans",
                        "state": "LA",
                        "zip_code": "70130",
                        "lookup_key": "400poydrasstsuite1200neworleansduncansevinllcla70130",
                    },
                    {
                        "phone": "",
                        "fax": "",
                        "email": "",
                    },
                ),
            },
            {
                # Ambiguous address. Returns empty dict.
                "q": """Darden, Koretzky, Tessier, Finn, Blossman & Areaux
                    Energy Centre
                    1100 Poydras Street
                    Suite 3100
                    New Orleans, LA 70163
                    504-585-3800
                    Email: darden@carverdarden.com
                """,
                "a": (
                    {},
                    {
                        "phone": "(504) 585-3800",
                        "email": "darden@carverdarden.com",
                        "fax": "",
                    },
                ),
            },
            {
                # Ambiguous address with unicode that triggers
                # https://github.com/datamade/probableparsing/issues/2
                "q": """Darden, Koretzky, Tessier, Finn, Blossman & Areaux
                    Energy Centre
                    1100 Poydras Street
                    Suite 3100
                    New Orléans, LA 70163
                    504-585-3800
                    Email: darden@carverdarden.com
                """,
                "a": (
                    {},
                    {
                        "phone": "(504) 585-3800",
                        "email": "darden@carverdarden.com",
                        "fax": "",
                    },
                ),
            },
            {
                # Missing zip code, phone number ambiguously used instead.
                "q": """NSB - Department of Law
                    POB 69
                    Barrow, AK 907-852-0300
                """,
                "a": (
                    {
                        "name": "NSB Department of Law",
                        "address1": "Pob 69",
                        "city": "Barrow",
                        "state": "AK",
                        "zip_code": "",
                        "lookup_key": "pob69barrownsbdepartmentoflawak",
                    },
                    {
                        "phone": "",
                        "fax": "",
                        "email": "",
                    },
                ),
            },
            {
                # Unknown/invalid state.
                "q": """Kessler Topaz Meltzer Check LLP
                    280 King of Prussia Road
                    Radnor, OA 19087
                    (610) 667-7706
                    Fax: (610) 667-7056
                    Email: jneumann@ktmc.com
                """,
                "a": (
                    {
                        "name": "Kessler Topaz Meltzer Check LLP",
                        "city": "Radnor",
                        "address1": "280 King of Prussia Road",
                        "lookup_key": "280kingofprussiaroadradnorkesslertopazmeltzercheck19087",
                        "state": "",
                        "zip_code": "19087",
                    },
                    {
                        "phone": "(610) 667-7706",
                        "fax": "(610) 667-7056",
                        "email": "jneumann@ktmc.com",
                    },
                ),
            },
        ]
        for i, pair in enumerate(pairs):
            print(f"Normalizing address {i}...", end="")
            result = normalize_attorney_contact(pair["q"])
            self.maxDiff = None
            self.assertEqual(result, pair["a"])
            print("✓")

    def test_making_a_lookup_key(self) -> None:
        self.assertEqual(
            make_address_lookup_key(
                {
                    "address1": "400 Poydras St.",
                    "address2": "Suite 1200",
                    "city": "New Orleans",
                    "name": "Duncan and Sevin, LLC",
                    "state": "LA",
                    "zip_code": "70130",
                }
            ),
            "400poydrasstsuite1200neworleansduncansevinllcla70130",
        )
        self.assertEqual(
            make_address_lookup_key(
                {"name": "Offices of Lissner AND Strook & Levin, LLP"}
            ),
            "officeoflissnerstrooklevin",
        )


class TestFileValidation(SimpleTestCase):
    def test_pdf_detection(self) -> None:
        """Can we tell PDFs from files that merely claim to be PDFs?"""
        qa_pairs = [
            (b"%PDF-1.4\nlorem ipsum", True),
            (b"%PDF-", True),
            # Extension and content type are the uploader's to pick, so
            # neither is enough on its own.
            (b"<html><body>Hello</body></html>", False),
            (b"\x89PNG\r\n\x1a\n", False),
            (b"", False),
            (b"%PDF", False),
            # Junk ahead of the header is tolerated, the way Acrobat and
            # doctor tolerate it.
            (b"lorem ipsum %PDF-1.4", True),
            (b"\n\n%PDF-1.7", True),
            # ...but only within the window we read.
            (b"a" * PDF_HEADER_SEARCH_BYTES + b"%PDF-1.4", False),
        ]
        for content, expected in qa_pairs:
            with self.subTest(content=content):
                f = SimpleUploadedFile("file.pdf", content)
                self.assertEqual(content_is_pdf(f), expected)

    def test_pdf_detection_leaves_the_file_where_it_found_it(self) -> None:
        """Can the file still be read in full after checking it?"""
        content = b"%PDF-1.4\nlorem ipsum"
        f = SimpleUploadedFile("file.pdf", content)
        self.assertTrue(content_is_pdf(f))
        self.assertEqual(f.read(), content)

    def test_pdf_detection_restores_position_after_a_failed_read(
        self,
    ) -> None:
        """Is the file put back even when reading it blows up?"""

        class ExplodingFile(ContentFile):
            def read(self, *args, **kwargs):
                raise OSError("disk gone")

        f = ExplodingFile(b"%PDF-1.4 lorem ipsum")
        f.seek(3)
        with self.assertRaises(OSError):
            content_is_pdf(f)
        self.assertEqual(f.tell(), 3)

    def test_file_size_validation(self) -> None:
        """Do we reject files that are over the size limit?

        The limit is patched down rather than tested at its real value, so
        that the test doesn't have to build a 500 MB file to trip it.
        """
        small_file = SimpleUploadedFile("file.pdf", b"%PDF-1.4 small")
        self.assertFalse(is_too_large(small_file))
        validate_file_size(small_file)

        with mock.patch("cl.lib.file_validation.MAX_UPLOAD_SIZE", 10):
            big_file = SimpleUploadedFile("file.pdf", b"%PDF-1.4 too big")
            self.assertTrue(is_too_large(big_file))
            with self.assertRaises(ValidationError):
                validate_file_size(big_file)


class TestFilesizeConversions(SimpleTestCase):
    def test_filesize_conversions(self) -> None:
        """Can we convert human filesizes to bytes?"""
        qa_pairs = [
            ("58 kb", 59392),
            ("117 kb", 119808),
            ("117kb", 119808),
            ("1 byte", 1),
            ("117 bytes", 117),
            ("117  bytes", 117),
            ("  117 bytes  ", 117),
            ("117b", 117),
            ("117bytes", 117),
            ("1 kilobyte", 1024),
            ("117 kilobytes", 119808),
            ("0.7 mb", 734003),
            ("1mb", 1048576),
            ("5.2 mb", 5452595),
        ]
        for qa in qa_pairs:
            print(f"Converting '{qa[0]}' to bytes...", end="")
            self.assertEqual(convert_size_to_bytes(qa[0]), qa[1])
            print("✓")


class TestRateLimiters(SimpleTestCase):
    def test_parsing_rates(self) -> None:
        qa_pairs = [
            # Single-letter unit
            ("1/s", (1, 1)),
            ("1/m", (1, 60)),
            # Multiplier + single-letter unit
            ("10/10s", (10, 10)),
            ("1/5m", (1, 300)),
            # Word-form unit
            ("10/second", (10, 1)),
            ("60/minute", (60, 60)),
            ("5000/hour", (5000, 3600)),
            ("100/day", (100, 86400)),
            # abbreviated word-form unit
            ("10/sec", (10, 1)),
            ("60/min", (60, 60)),
            ("5000/hr", (5000, 3600)),
            ("100/d", (100, 86400)),
        ]
        for q, a in qa_pairs:
            with self.subTest("Parsing rates...", rate=q):
                self.assertEqual(parse_rate(q), a)


class TestFactoriesClasses(TestCase):
    def test_related_factory_variable_list(self):
        court_scotus = CourtFactory(id="scotus")

        # Create 3 opinions by default
        cluster_1 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=court_scotus,
                case_name="Foo v. Bar",
                case_name_full="Foo v. Bar",
            ),
            case_name="Foo v. Bar",
            date_filed=datetime.date.today(),
        )

        # Check that 3 opinions were created
        self.assertEqual(cluster_1.sub_opinions.all().count(), 3)

        # Create 3 opinions specifying type for each one
        cluster_2 = OpinionClusterWithMultipleOpinionsFactory(
            docket=DocketFactory(
                court=court_scotus,
                case_name="Lorem v. Ipsum",
                case_name_full="Lorem v. Ipsum",
            ),
            case_name="Lorem v. Ipsum",
            date_filed=datetime.date.today(),
            sub_opinions__data=[
                {"type": "010combined"},
                {"type": "025plurality"},
                {"type": "070rehearing"},
            ],
        )

        # Check that 3 opinions were created
        self.assertEqual(cluster_2.sub_opinions.all().count(), 3)

        # Check that each created opinion matches the specified type
        self.assertEqual(
            cluster_2.sub_opinions.all().order_by("type")[0].type,
            "010combined",
        )
        self.assertEqual(
            cluster_2.sub_opinions.all().order_by("type")[1].type,
            "025plurality",
        )
        self.assertEqual(
            cluster_2.sub_opinions.all().order_by("type")[2].type,
            "070rehearing",
        )


class TestDateTimeHelpers(SimpleTestCase):
    def test_midnight_pt(self) -> None:
        # Date in PSD time -8 hours UTC offset
        pst_date = datetime.date(2023, 1, 3)
        pst_date_time = midnight_pt(pst_date)
        pst_utc_offset_hours = pst_date_time.utcoffset().total_seconds() / 3600
        self.assertEqual(pst_utc_offset_hours, -8.0)

        # Date in PDT time -7 hours UTC offset
        pdt_date = datetime.date(2023, 5, 3)
        pdt_date_time = midnight_pt(pdt_date)
        pdt_utc_offset_hours = pdt_date_time.utcoffset().total_seconds() / 3600
        self.assertEqual(pdt_utc_offset_hours, -7.0)


class TestElasticsearchUtils(SimpleTestCase):
    def test_can_add_conjunction(self) -> None:
        tests = [
            {"input": "a", "output": "a"},
            {"input": "a b", "output": "a AND b"},
            {"input": "a b (c d)", "output": "a AND b AND (c d)"},
            {
                "input": "caseName:Loretta AND docketNumber:(ASBCA No. 59126)",
                "output": "caseName:Loretta AND docketNumber:(ASBCA No. 59126)",
            },
            {
                "input": "a b (c d) [a b]",
                "output": "a AND b AND (c d) AND [a b]",
            },
            {
                "input": 'a b (c d) [a b] "a c"',
                "output": 'a AND b AND (c d) AND [a b] AND "a c"',
            },
            {
                "input": "a b (c d) [a b] NOT word1",
                "output": "a AND b AND (c d) AND [a b] AND NOT word1",
            },
            {
                "input": 'a b NOT word1 (c d) [a b] NOT (word1 word2) "a z" NOT [word3 word4]',
                "output": 'a AND b AND NOT word1 AND (c d) AND [a b] AND NOT (word1 word2) AND "a z" AND NOT [word3 word4]',
            },
            {
                "input": 'a b NOT a (c d) [a b] NOT (a w) "a z" word1 AND word2',
                "output": 'a AND b AND NOT a AND (c d) AND [a b] AND NOT (a w) AND "a z" AND word1 AND word2',
            },
            {
                "input": 'a b NOT a (c d) [a b] AND (a w) "a z" word1 OR word2',
                "output": 'a AND b AND NOT a AND (c d) AND [a b] AND (a w) AND "a z" AND word1 OR word2',
            },
            {
                "input": "(A AND B) (a bc (a b)) and word1",
                "output": "(A AND B) AND (a bc (a b)) and word1",
            },
            {
                "input": 'field:"a w c" (a bc (a b) and w) and docket:"word1 word3"',
                "output": 'field:"a w c" AND (a bc (a b) and w) and docket:"word1 word3"',
            },
        ]

        for test in tests:
            ouput_str = append_query_conjunctions(test["input"])
            self.assertEqual(ouput_str, test["output"])

    def test_check_and_sanitize_queries_bad_syntax(self) -> None:
        """Tests for methods that check and sanitize queries with a bad search syntax."""
        # Check for bad proximity tokens.
        tests = [
            {
                "input_str": "This is a range /p query",
                "output": True,
            },
            {
                "input_str": "This is a range /s query",
                "output": True,
            },
            {
                "input_str": "This is a range/s query",
                "output": True,
            },
            {
                "input_str": "This is a range/p query",
                "output": True,
            },
            {
                "input_str": "This is a /s range /p query",
                "output": True,
            },
            {
                "input_str": "This is not a range query",
                "output": False,
            },
            {
                "input_str": "This is no proximity /short query",
                "output": False,
            },
            {
                "input_str": "This is no proximity /parent query",
                "output": False,
            },
            {
                "input_str": "This is no proximity long/short query",
                "output": False,
            },
            {
                "input_str": "This is no proximity long/parent query",
                "output": False,
            },
        ]
        for test in tests:
            output = check_for_proximity_tokens(cast("str", test["input_str"]))
            self.assertEqual(output, test["output"])

        # Check for Unbalanced parentheses.
        tests = [
            {
                "input_str": "This is (unbalanced",
                "output": True,
                "sanitized": "This is unbalanced",
            },
            {
                "input_str": "This is unbalanced)",
                "output": True,
                "sanitized": "This is unbalanced",
            },
            {
                "input_str": "This is (unbalanced)(",
                "output": True,
                "sanitized": "This is (unbalanced)",
            },
            {
                "input_str": "This (is (unbalanced)(",
                "output": True,
                "sanitized": "This (is unbalanced)",
            },
            {
                "input_str": "This (is (unbalanced)()",
                "output": True,
                "sanitized": "This (is (unbalanced))",
            },
            {
                "input_str": "(This) (is (balanced))",
                "output": False,
                "sanitized": "(This) (is (balanced))",
            },
        ]
        for test in tests:
            output = check_unbalanced_parenthesis(
                cast("str", test["input_str"])
            )
            self.assertEqual(output, test["output"])

        for test in tests:
            output = sanitize_unbalanced_parenthesis(
                cast("str", test["input_str"])
            )
            self.assertEqual(output, test["sanitized"])

        # Check for Unbalanced quotes.
        tests = [
            {
                "input_str": 'This is "unbalanced',
                "output": True,
                "sanitized": "This is unbalanced",
            },
            {
                "input_str": "This is “unbalanced",
                "output": True,
                "sanitized": "This is unbalanced",
            },
            {
                "input_str": 'This is "unbalanced""',
                "output": True,
                "sanitized": 'This is "unbalanced"',
            },
            {
                "input_str": "This is “unbalanced””",
                "output": True,
                "sanitized": 'This is "unbalanced"',
            },
            {
                "input_str": 'This "is" unbalanced"',
                "output": True,
                "sanitized": 'This "is" unbalanced',
            },
            {
                "input_str": 'This "is” unbalanced"',
                "output": True,
                "sanitized": 'This "is" unbalanced',
            },
            {
                "input_str": 'This "is" unbalanced"""',
                "output": True,
                "sanitized": 'This "is" unbalanced""',
            },
            {
                "input_str": '"This is" "balanced"',
                "output": False,
                "sanitized": '"This is" "balanced"',
            },
        ]
        for test in tests:
            output = check_unbalanced_quotes(cast("str", test["input_str"]))
            self.assertEqual(output, test["output"])

        for test in tests:
            output = sanitize_unbalanced_quotes(cast("str", test["input_str"]))
            self.assertEqual(output, test["sanitized"])

    def test_can_get_parties_from_bankruptcy_case_name(self) -> None:
        class PartiesNameTestType(TypedDict):
            case_name: str
            output: list[str]

        tests: list[PartiesNameTestType] = [
            {
                "case_name": "Mendelsohn. Singh",
                "output": ["Mendelsohn. Singh"],
            },
            {
                "case_name": "Cadle Co. v Matos",
                "output": ["Cadle Co.", "Matos"],
            },
            {
                "case_name": "Cadle Co. v Matos",
                "output": ["Cadle Co.", "Matos"],
            },
            {
                "case_name": "Cadle Co. v. Matos",
                "output": ["Cadle Co.", "Matos"],
            },
            {
                "case_name": "Cadle Co. vs Matos",
                "output": ["Cadle Co.", "Matos"],
            },
            {
                "case_name": "Cadle Co. vs. Matos",
                "output": ["Cadle Co.", "Matos"],
            },
            {
                "case_name": "Paul Thomas Presbury, Jr. and Lisa Rae Presbury",
                "output": ["Paul Thomas Presbury, Jr.", "Lisa Rae Presbury"],
            },
            {
                "case_name": "Ma Margarita Bernal Sosa -ABOVE MED",
                "output": ["Ma Margarita Bernal Sosa"],
            },
            {
                "case_name": "Jennifer Renee' Abbott and Quentin Andrew Abbott -ABOVE MED",
                "output": ["Jennifer Renee' Abbott", "Quentin Andrew Abbott"],
            },
            {
                "case_name": "Aiesha Renee -BELOW MED",
                "output": ["Aiesha Renee"],
            },
            {
                "case_name": "Justin Kaiser and Belinda Kaiser -BELOW MED",
                "output": ["Justin Kaiser", "Belinda Kaiser"],
            },
            {
                "case_name": "Cosmorex Ltd. (in Liquidation)",
                "output": ["Cosmorex Ltd."],
            },
            {
                "case_name": "Cowen & Co. v. Zagar (In re Zagar)",
                "output": ["Cowen & Co.", "Zagar"],
            },
            {
                "case_name": 'Advantage LLC <b><font color="red">Jointly Administered under 23-90886.</font></b>',
                "output": ["Advantage LLC"],
            },
            {
                "case_name": 'Sather v. Carlson<b><font color="red">DO NOT DOCKET. CASE TRANSFERRED OUT.</font></b>',
                "output": ["Sather", "Carlson"],
            },
            {
                "case_name": 'Saucedo and Green Dream International, LLC <b> <font color="red"> Case Consolidated under 23-03142 </font> </b>',
                "output": ["Saucedo", "Green Dream International, LLC"],
            },
            {
                "case_name": "In re: Matter of Nicholas M. Wajda",
                "output": [],
            },
            {
                "case_name": "In re Matter of Proof of Claim Replacement Filings",
                "output": [],
            },
            {
                "case_name": "In re T.H.",
                "output": [],
            },
            {
                "case_name": "In Re: Dempsey Clay Ward",
                "output": [],
            },
            {
                "case_name": "In re: Receivership of Horses and Equipment v. Gabriel",
                "output": [],
            },
            {
                "case_name": "In Re: Appearances of Attorney James G. ORourke in Pending Bankruptcy Cases",
                "output": [],
            },
            {
                "case_name": "In the matter of Attorney Rodney D. Shepherd",
                "output": [],
            },
            {
                "case_name": "Rochester Drug Cooperative, Inc. - Adversary Proceeding",
                "output": ["Rochester Drug Cooperative, Inc."],
            },
            {
                "case_name": "Ronald W. Howland, Jr and Marilee R Howland - Adversary Proceeding",
                "output": ["Ronald W. Howland, Jr", "Marilee R Howland"],
            },
            {
                "case_name": "Derrick D. Thomas v Kacy L. Thomas - Adversary Proceeding",
                "output": ["Derrick D. Thomas", "Kacy L. Thomas"],
            },
            {
                "case_name": "Unknown Case Title",
                "output": [],
            },
            {
                "case_name": "Unknown Case Title - Adversary Proceeding",
                "output": [],
            },
        ]
        for test in tests:
            with self.subTest(
                input=test["case_name"], msg="get parties names from case name"
            ):
                parties: list[str] = get_parties_from_case_name_bankr(
                    test["case_name"]
                )
                self.assertEqual(
                    parties,
                    test["output"],
                )


class TestRedisUtils(SimpleTestCase):
    """Test Redis utils functions."""

    def test_redis_lock(self) -> None:
        """Test acquiring and releasing a Redis lock."""
        lock_key = "test_lock"
        r = get_redis_interface("CACHE")
        identifier = acquire_redis_lock(r, lock_key, 2000)
        self.assertTrue(identifier)

        result = release_redis_lock(r, lock_key, identifier)
        self.assertEqual(result, 1)

    def test_redis_semaphore_has_single_winner(self) -> None:
        """Concurrent callers get exactly one winner, and the key keeps its TTL.

        Each round releases many threads at once with a barrier so their
        Redis calls interleave. A check-then-set implementation lets several
        of them win.
        """
        key = "test_semaphore"
        threads = 16
        r = get_redis_interface("CACHE")
        self.addCleanup(r.delete, key)

        barrier = threading.Barrier(threads)

        def contend(_: int) -> bool:
            barrier.wait()
            return create_redis_semaphore(r, key, ttl=60)

        with ThreadPoolExecutor(max_workers=threads) as pool:
            for round_number in range(20):
                r.delete(key)
                winners = sum(pool.map(contend, range(threads)))
                self.assertEqual(winners, 1, msg=f"round {round_number}")
        self.assertGreater(r.ttl(key), 0)

    def test_hset_if_lock_held(self) -> None:
        """Writes apply only while the caller still holds the lock."""
        lock_key = "test_fenced_lock"
        hash_name = "test_fenced_hash"
        r = get_redis_interface("CACHE")
        r.delete(lock_key, hash_name)
        self.addCleanup(r.delete, lock_key, hash_name)

        identifier = acquire_redis_lock(r, lock_key, 60_000)
        self.assertTrue(
            hset_if_lock_held(
                r,
                lock_key,
                identifier,
                [(hash_name, "a", 2), (hash_name, "b", 3)],
            )
        )
        self.assertEqual(r.hgetall(hash_name), {"a": "2", "b": "3"})

        # Simulate the lease expiring and another process taking the lock.
        r.set(lock_key, "someone-else")
        self.assertFalse(
            hset_if_lock_held(r, lock_key, identifier, [(hash_name, "a", 1)])
        )
        self.assertEqual(r.hget(hash_name, "a"), "2")

    @mock.patch("cl.lib.redis_utils.logger")
    def test_suppress_redis_write_errors_skips_redis_errors(
        self, mock_logger: MagicMock
    ) -> None:
        """Does a failed best-effort write log a warning instead of raising?

        A full Redis raises OutOfMemoryError and a dropped connection raises
        ConnectionError; neither should reach the caller.
        """
        for error in (OutOfMemoryError, RedisConnectionError):
            with self.subTest(error=error.__name__):
                mock_logger.reset_mock()
                with suppress_redis_write_errors("test write"):
                    raise error("refused")

                mock_logger.warning.assert_called_once()
                self.assertIn("test write", mock_logger.warning.call_args.args)

    def test_suppress_redis_write_errors_lets_other_errors_raise(
        self,
    ) -> None:
        """Does an error that isn't from Redis still reach the caller?"""
        with (
            self.assertRaises(ValueError),
            suppress_redis_write_errors("test write"),
        ):
            raise ValueError("not a Redis error")


class BestEffortWriteRedisCacheTest(SimpleTestCase):
    """Does the non_essential cache alias skip the writes Redis refuses?

    A full Redis refuses every write with OutOfMemoryError (#8254). Callers of
    this alias, such as waffle, already hold the value they are caching, so a
    refused write must not raise. Reads and deletes must still raise.
    """

    @staticmethod
    def _refusing_client() -> MagicMock:
        """Return a Redis client stand-in that is full: every command fails."""
        client = MagicMock()
        full = OutOfMemoryError("full")
        client.set.side_effect = full
        client.get.side_effect = full
        client.delete.side_effect = full
        client.pipeline.return_value.execute.side_effect = full
        return client

    @mock.patch("cl.lib.redis_utils.logger")
    def test_writes_are_skipped_when_redis_refuses_them(
        self, mock_logger: MagicMock
    ) -> None:
        """Do add, set and set_many report the failure instead of raising?"""
        cache_ = cast("BestEffortWriteRedisCache", caches["non_essential"])
        writes: list[tuple[str, Callable[[], Any], Any]] = [
            ("add", lambda: cache_.add("k", "v"), False),
            ("set", lambda: cache_.set("k", "v"), None),
            (
                "set_many",
                lambda: cache_.set_many({"a": 1, "b": 2}),
                ["a", "b"],
            ),
        ]
        for name, write, expected in writes:
            with (
                self.subTest(write=name),
                mock.patch.object(
                    cache_._cache,
                    "get_client",
                    return_value=self._refusing_client(),
                ),
            ):
                mock_logger.reset_mock()
                self.assertEqual(write(), expected)
                mock_logger.warning.assert_called_once()

    @mock.patch("cl.lib.redis_utils.logger")
    async def test_async_writes_are_skipped_when_redis_refuses_them(
        self, mock_logger: MagicMock
    ) -> None:
        """Do the async writes skip a refused write too?"""
        cache_ = cast("BestEffortWriteRedisCache", caches["non_essential"])
        with mock.patch.object(
            cache_._cache, "get_client", return_value=self._refusing_client()
        ):
            self.assertFalse(await cache_.aadd("k", "v"))
            await cache_.aset("k", "v")
        self.assertEqual(mock_logger.warning.call_count, 2)

    def test_reads_and_deletes_still_raise(self) -> None:
        """Do get and delete still raise, so invalidation fails loudly?"""
        cache_ = cast("BestEffortWriteRedisCache", caches["non_essential"])
        reads: list[tuple[str, Callable[[], Any]]] = [
            ("get", lambda: cache_.get("k")),
            ("delete", lambda: cache_.delete("k")),
        ]
        for name, call in reads:
            with (
                self.subTest(call=name),
                mock.patch.object(
                    cache_._cache,
                    "get_client",
                    return_value=self._refusing_client(),
                ),
                self.assertRaises(OutOfMemoryError),
            ):
                call()

    def test_alias_shares_keys_with_default(self) -> None:
        """Does the alias read what "default" wrote, under the same key?

        Waffle moves to this alias. During a rolling deploy, old pods use
        "default" and new pods use this alias, so both must see and
        invalidate the same entries.
        """
        key = f"non-essential-test:{self.id()}"
        self.assertEqual(
            caches["non_essential"].make_key(key),
            caches["default"].make_key(key),
        )
        try:
            caches["default"].set(key, "shared", 60)
            self.assertEqual(caches["non_essential"].get(key), "shared")
            caches["non_essential"].delete(key)
            self.assertIsNone(caches["default"].get(key))
        finally:
            caches["default"].delete(key)


class TestLinkifyOrigDocketNumber(SimpleTestCase):
    def test_linkify_orig_docket_number(self):
        test_pairs = [
            (
                "National Labor Relations Board",
                "19-CA-289275",
                "https://www.nlrb.gov/case/19-CA-289275",
            ),
            (
                "National Labor Relations Board",
                "NLRB-09CA110508",
                "https://www.nlrb.gov/case/09-CA-110508",
            ),
            (
                "EPA",
                "85 FR 20688",
                "https://www.federalregister.gov/citation/85-FR-20688",
            ),
            (
                "Other Agency",
                "85 Fed. Reg. 12345",
                "https://www.federalregister.gov/citation/85-FR-12345",
            ),
            (
                "National Labor Relations Board",
                "85 Fed. Reg. 12345",
                "https://www.federalregister.gov/citation/85-FR-12345",
            ),
            (
                "Bureau of Land Management",
                "88FR20688",
                "https://www.federalregister.gov/citation/88-FR-20688",
            ),
            (
                "Bureau of Land Management",
                "88 Fed Reg 34523",
                "https://www.federalregister.gov/citation/88-FR-34523",
            ),
            (
                "Department of Transportation",
                "89 Fed. Reg. 34,620",
                "https://www.federalregister.gov/citation/89-FR-34,620",
            ),
            (
                "Animal and Plant Health Inspection Service",
                "89 FR 106981",
                "https://www.federalregister.gov/citation/89-FR-106981",
            ),
            (
                "Animal and Plant Health Inspection Service",
                "89 Fed. Reg. 106,981",
                "https://www.federalregister.gov/citation/89-FR-106,981",
            ),
            (
                "Environmental Protection Agency",
                "EPA-HQ-OW-2020-0005",
                "https://www.regulations.gov/docket/EPA-HQ-OW-2020-0005",
            ),
            (
                "United States Tax Court",
                "USTC-2451-13",
                "https://dawson.ustaxcourt.gov/case-detail/02451-13",
            ),
            (
                "United States Tax Court",
                "6837-20",
                "https://dawson.ustaxcourt.gov/case-detail/06837-20",
            ),
            (
                "United States Tax Court",
                "USTC-5903-19W",
                "https://dawson.ustaxcourt.gov/case-detail/05903-19W",
            ),
            ("Federal Communications Commission", "19-CA-289275", ""),
            (
                "National Labor Relations Board",
                "This is not an NLRB case",
                "",
            ),
            ("Other Agency", "This is not a Federal Register citation", ""),
        ]

        for i, (agency, docket_number, expected_output) in enumerate(
            test_pairs
        ):
            with self.subTest(
                f"Testing description text cleaning for {agency, docket_number}...",
                i=i,
            ):
                self.assertEqual(
                    linkify_orig_docket_number(agency, docket_number),
                    expected_output,
                    f"Got incorrect result from clean_parenthetical_text for text: {agency, docket_number}",
                )


class TestChoicesToCsv(SimpleTestCase):
    def test_choices_to_csv_lists_model_field_choices(self):
        """Are a model field's choice labels joined into a CSV?"""
        csv = choices_to_csv(FjcIntegratedDatabase(), "origin")
        self.assertTrue(csv.startswith("Original Proceeding; Removed"), csv)


class TestAddSqlComment(SimpleTestCase):
    """Test the add_sql_comment function."""

    def test_no_metadata_returns_unchanged_sql(self) -> None:
        """Does an empty meta dict return the original SQL unchanged?"""
        sql = "SELECT * FROM users"
        result = add_sql_comment(sql)
        self.assertEqual(result, sql)

    def test_with_metadata_appends_comment(self) -> None:
        """Does metadata get appended as a SQL comment?"""
        sql = "SELECT * FROM users"
        result = add_sql_comment(sql, user_id=123, url="/test/path")
        self.assertIn("/* ", result)
        self.assertIn("user_id='123'", result)
        self.assertIn("url='/test/path'", result)
        self.assertIn(" */", result)

    def test_sql_ending_with_semicolon(self) -> None:
        """Is the comment inserted before the semicolon?"""
        sql = "SELECT * FROM users;"
        result = add_sql_comment(sql, user_id=42)
        self.assertTrue(result.endswith(";"))
        self.assertIn("/* user_id='42' */", result)

    def test_sql_not_ending_with_semicolon(self) -> None:
        """Is the comment appended at the end for SQL without semicolon?"""
        sql = "SELECT * FROM users"
        result = add_sql_comment(sql, user_id=42)
        self.assertFalse(result.endswith(";"))
        self.assertTrue(result.startswith("/* user_id='42' */"))

    def test_none_values_filtered_out(self) -> None:
        """Are None values filtered from the comment?"""
        sql = "SELECT * FROM users"
        result = add_sql_comment(sql, user_id=None, url="/test")
        self.assertNotIn("user_id", result)
        self.assertIn("url='/test'", result)

    def test_all_none_values_returns_unchanged(self) -> None:
        """Does all-None metadata return the original SQL unchanged?"""
        sql = "SELECT * FROM users"
        result = add_sql_comment(sql, user_id=None, url=None)
        self.assertEqual(result, sql)

    def test_sql_with_trailing_whitespace(self) -> None:
        """Is trailing whitespace handled correctly?"""
        sql = "SELECT * FROM users   "
        result = add_sql_comment(sql, user_id=1)
        self.assertIn("/* user_id='1' */", result)
        self.assertNotIn("   /*", result)

    def test_add_sql_comment_prevents_comment_closure_injection(self) -> None:
        sql = "SELECT * FROM users"
        malicious_path = "/test*/;DROP TABLE users;--"

        result = add_sql_comment(sql, url=malicious_path)

        # The injected terminator must NOT appear
        self.assertNotIn("*/;DROP TABLE", result)

        # SQL comment must still be intact
        self.assertEqual(result.count("/*"), 1)
        self.assertEqual(result.count("*/"), 1)

    def test_add_sql_comment_handles_newlines_safely(self) -> None:
        sql = "SELECT 1"
        path = "/test\n*/\nDROP TABLE users;"

        result = add_sql_comment(sql, url=path)

        self.assertNotIn("\nDROP TABLE", result)
        self.assertEqual(result.count("/*"), 1)
        self.assertEqual(result.count("*/"), 1)


class TestQueryWrapper(TestCase):
    """Test the QueryWrapper class."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory()
        cls.request_factory = RequestFactory()

    class MockResolverMatch:
        def __init__(self, view_name="test-view"):
            self.view_name = view_name

    def test_get_context_without_resolver_match(self) -> None:
        request = self.request_factory.get("/no-resolver/")

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        self.assertIsNone(result["user_id"])
        self.assertIsNone(result["url"])
        self.assertIsNone(result["url-name"])

    def test_get_context_without_user(self) -> None:
        """Does get_context return None user_id when request has no user?"""
        request = self.request_factory.get("/test/path/")
        request.resolver_match = cast(
            "ResolverMatch", self.MockResolverMatch("test-view")
        )

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        self.assertIsNone(result["user_id"])
        self.assertEqual(result["url"], "/test/path/")
        self.assertEqual(result["url-name"], "test-view")

    def test_get_context_with_authenticated_user(self) -> None:
        """Does get_context return user_id and url for authenticated user?"""
        request = self.request_factory.get("/test/path/")
        request.user = self.user
        request.resolver_match = cast(
            "ResolverMatch", self.MockResolverMatch("test-view")
        )

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        self.assertIn("user_id", result)
        self.assertIn("url", result)
        self.assertEqual(result["url"], "/test/path/")
        self.assertEqual(result["user_id"], self.user.pk)
        self.assertEqual(result["url-name"], "test-view")

    def test_get_context_with_anonymous_user(self) -> None:
        """Does get_context handle anonymous user correctly?"""
        request = self.request_factory.get("/anonymous/path/")
        request.user = AnonymousUser()
        request.resolver_match = cast(
            "ResolverMatch", self.MockResolverMatch("anon-view")
        )

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        self.assertIsNone(result["user_id"])
        self.assertEqual(result["url"], "/anonymous/path/")
        self.assertEqual(result["url-name"], "anon-view")

    @override_settings(SQLCOMMENTER_MAX_PATH_LENGTH=10)
    def test_get_context_truncates_path(self):
        request = self.request_factory.get("/very/long/path/")
        request.user = self.user
        request.resolver_match = cast(
            "ResolverMatch", self.MockResolverMatch(view_name="test-view")
        )

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        self.assertEqual(result["url"], "/very/long…")

    def test_get_context_with_unevaluated_lazy_user(self) -> None:
        """Does get_context handle unevaluated SimpleLazyObject without recursion?

        When request.user is a SimpleLazyObject that hasn't been evaluated,
        accessing is_authenticated would trigger a database query to fetch
        the user. That query would go through the SQL commenter again, causing
        infinite recursion. This test verifies we handle this case correctly.
        """
        request = self.request_factory.get("/lazy/user/path/")
        # Create an unevaluated SimpleLazyObject (simulating Django's lazy user)
        request.user = cast("User", SimpleLazyObject(lambda: self.user))
        request.resolver_match = cast(
            "ResolverMatch", self.MockResolverMatch("lazy-view")
        )

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        # User should be None since the lazy object hasn't been evaluated
        self.assertIsNone(result["user_id"])
        self.assertEqual(result["url"], "/lazy/user/path/")
        self.assertEqual(result["url-name"], "lazy-view")

    def test_get_context_with_evaluated_lazy_user(self) -> None:
        """Does get_context return user_id for an evaluated SimpleLazyObject?"""
        request = self.request_factory.get("/lazy/user/path/")
        lazy_user = SimpleLazyObject(lambda: self.user)
        # Force evaluation of the lazy object
        _ = lazy_user.pk
        request.user = cast("User", lazy_user)
        request.resolver_match = cast(
            "ResolverMatch", self.MockResolverMatch("lazy-view")
        )

        wrapper = QueryWrapper(request)
        result = wrapper.get_context()

        # User should be set since the lazy object has been evaluated
        self.assertEqual(result["user_id"], self.user.pk)
        self.assertEqual(result["url"], "/lazy/user/path/")
        self.assertEqual(result["url-name"], "lazy-view")


class TestSqlCommenterMiddleware(TestCase):
    """Integration tests for SqlCommenter middleware."""

    class MockResolverMatch:
        def __init__(self, view_name="test-view"):
            self.view_name = view_name

    def test_middleware_adds_comment_to_queries(self) -> None:
        """Does the middleware add comments to database queries?"""
        mock_get_response = MagicMock(return_value="response")

        class MockRequest:
            path = "/test/"
            resolver_match = self.MockResolverMatch("test-view")

        middleware = SqlCommenter(mock_get_response)

        with patch("cl.lib.sqlcommenter.connections") as mock_connections:
            mock_db = MagicMock()
            mock_connections.__iter__ = MagicMock(
                return_value=iter(["default"])
            )
            mock_connections.__getitem__ = MagicMock(return_value=mock_db)

            result = middleware(MockRequest())

            self.assertEqual(result, "response")
            mock_get_response.assert_called_once()
            mock_db.execute_wrapper.assert_called_once()

    def test_query_wrapper_modifies_sql(self) -> None:
        """Does QueryWrapper correctly modify SQL before execution?"""

        class MockRequest:
            path = "/api/test/"
            resolver_match = self.MockResolverMatch("test-view")

        wrapper = QueryWrapper(MockRequest())

        mock_execute = MagicMock(return_value="result")
        mock_connection = MagicMock()
        context = {"connection": mock_connection}

        result = wrapper(
            mock_execute,
            "SELECT * FROM test_table",
            (),
            False,
            context,
        )

        self.assertEqual(result, "result")
        call_args = mock_execute.call_args
        modified_sql = call_args[0][0]
        self.assertIn("/* ", modified_sql)
        self.assertIn("url='/api/test/'", modified_sql)
        self.assertIn(" */", modified_sql)


@override_settings(CHARS_THRESHOLD_OCR_PER_PAGE=50)
class TestRecapUtils(SimpleTestCase):
    def test_needs_ocr_cacb_example(self):
        """Test needs_ocr function with multi-line headers from cacb example provided in issue #598.

        This text contains headers like 'Case...', 'Doc...Filed...',
        'Main Document', and 'Desc'. The function should recognize these
        as non-content lines and return True (needs OCR).

        Example: https://storage.courtlistener.com/recap/gov.uscourts.cacb.1466705.1.0.pdf
        """
        cacb_text = """
Case 2:12-bk-17500-TD   Doc 1 Filed 03/01/12 Entered 03/01/12 12:14:26   Desc

Main Document Page 1 of 58


Case 2:12-bk-17500-TD

Doc 1 Filed 03/01/12 Entered 03/01/12 12:14:26
Main Document
Page 58 of 58

Desc


"""
        self.assertTrue(
            needs_ocr(cacb_text), msg="cacb example should need OCR"
        )

    def test_needs_ocr_cacd_example(self):
        """Test needs_ocr function with multi-line headers from cacd example provided in issue #598.

        This text contains headers like 'Case...', 'Doc...Filed...',
        'Main Document', and 'Desc'. The function should recognize these
        as non-content lines and return True (needs OCR).

        Example: https://storage.courtlistener.com/recap/gov.uscourts.cacd.584625.9.0.pdf
        """
        cacd_text = """
Case
 Case9:13-bk-10313-RR
      2:14-cv-01681-DOCDoc
                         Document
                           138 Filed
                                  9 04/10/14
                                     Filed 04/10/14
                                                Entered
                                                     Page
                                                        04/10/14
                                                          1 of 22 15:07:33
                                                                   Page ID #:32
                                                                            Desc
                        Main Document     Page 1 of 22
Case
 Case9:13-bk-10313-RR
      2:14-cv-01681-DOCDoc
                         Document
                           138 Filed
                                  9 04/10/14
                                     Filed 04/10/14
                                                Entered
                                                     Page
                                                        04/10/14
                                                          2 of 22 15:07:33
                                                                   Page ID #:33
                                                                            Desc
                        Main Document     Page 2 of 22
"""
        self.assertTrue(
            needs_ocr(cacd_text), msg="cacd example should need OCR"
        )

    def test_needs_ocr_msnd_example(self):
        """Test needs_ocr function with multi-line headers from msnd example provided in issue #598.

        This text contains headers like 'Case...', 'Doc...Filed...',
        'Main Document', and 'Desc'. The function should recognize these
        as non-content lines and return True (needs OCR).

        Example: https://storage.courtlistener.com/recap/gov.uscourts.msnd.49844/gov.uscourts.msnd.49844.2.0_1.pdf
        """
        msnd_text = """
Case: 3:24-cv-00304-MPM-JMV Doc #: 1 Filed: 09/25/24 1 of 7 PageID #: 1
Case: 3:24-cv-00304-MPM-JMV Doc #: 1 Filed: 09/25/24 2 of 7 PageID #: 2
3:24-cv-304-MPM-JMV
"""
        self.assertTrue(
            needs_ocr(msnd_text), msg="msnd example should need OCR"
        )

    def test_needs_ocr_wvnd_example(self):
        """Test needs_ocr with specific case number format from wvnd example.

        This text contains a case number line ('1:16-CV-107') and a
        'Received:' line. The function should recognize these as
        non-content lines and return True (needs OCR).

        Example: https://storage.courtlistener.com/recap/gov.uscourts.wvnd.38975/gov.uscourts.wvnd.38975.1.3_1.pdf
        """
        wvnd_text = """ 1:16-CV-107 Received: 06/03/2016 """
        self.assertTrue(
            needs_ocr(wvnd_text), msg="wvnd example should need OCR"
        )

    def test_needs_ocr_with_good_content(self):
        """Test needs_ocr returns False when substantive content is present.

        This text includes standard headers but also lines like
        'This is the first line of actual content.', which should cause
        the function to return False (doesn't need OCR).

        Example: https://storage.courtlistener.com/recap/gov.uscourts.flnd.526212/gov.uscourts.flnd.526212.13.0.pdf
        """
        good_text = """
Case 3:24-cv-00304-MCR-ZCB Document 13 Filed 01/27/25 Page 1 of 2

This is the first line of actual content.
Here is another line.
Here is another line.

Case 3:24-cv-00304-MCR-ZCB Document 13 Filed 01/27/25 Page 2 of 2
Some more content here.
Some more content here.
Some more content here.
"""
        self.assertFalse(
            needs_ocr(good_text), msg="Should not need OCR with good content"
        )

    def test_needs_ocr_only_standard_headers(self):
        """Test needs_ocr returns True for text with only basic headers/pagination.

        This tests the original scenario where only 'Case...' lines and
        'Page X of Y' lines are present. Should return True (needs OCR).

        Example: https://storage.courtlistener.com/recap/gov.uscourts.mdb.775852/gov.uscourts.mdb.775852..0.pdf
        """
        header_text = """
Case 23-15304   Doc   Filed 07/25/24   Page 1 of 8
Case 23-15304   Doc   Filed 07/25/24   Page 2 of 8
 0123ÿ567ÿ5859
Case 23-15304   Doc   Filed 07/25/24   Page 4 of 8
Case 23-15304   Doc   Filed 07/25/24   Page 5 of 8
"""
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_page_of_no_content(self):
        """Test needs_ocr returns True for pages with no content.

        This tests the original scenario where only 'Case...' lines and
        'Page X of Y' lines are present and no good content between pages lines.
        Should return True (needs OCR).
        Example: https://storage.courtlistener.com/recap/gov.uscourts.cacb.1850012/gov.uscourts.cacb.1850012..0.pdf
        """
        header_text = """
Case 8:19-bk-10049-TA   Doc    Filed 04/03/24 Entered 04/03/24 10:58:09   Desc Main
                              Document      Page 1 of 9
Case 8:19-bk-10049-TA   Doc    Filed 04/03/24 Entered 04/03/24 10:58:09   Desc Main
                              Document      Page 2 of 9
Case 8:19-bk-10049-TA   Doc    Filed 04/03/24 Entered 04/03/24 10:58:09   Desc Main
                              Document      Page 3 of 9

                                 April 3, 2024

                                             Person Name
Case 8:19-bk-10049-TA   Doc    Filed 04/03/24 Entered 04/03/24 10:58:09   Desc Main
                              Document      Page 4 of 9
"""
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_pg_of_no_content(self):
        """Test needs_ocr returns True for pages with no content.

        This tests the original scenario where only 'Case...' lines and
        'Pg X of Y' lines are present and no good content between pages lines.
        Should return True (needs OCR).
        Example: https://storage.courtlistener.com/recap/gov.uscourts.nysb.312902/gov.uscourts.nysb.312902.78.3.pdf
        """
        header_text = """
22-10964-mg   Doc 78-3   Filed 07/21/22 Entered 07/21/22 09:17:08   Attachment 3
                                     Pg 1 of 2
                                     Bad line 1
                                     Bad line 2
22-10964-mg   Doc 78-3   Filed 07/21/22 Entered 07/21/22 09:17:08   Attachment 3
                                     Pg 2 of 2
                                     Bad line 1
                                     Bad line 2
"""
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_good_content_page_colon(self):
        """Test needs_ocr returns False for pages with good content.

        This tests the original scenario where only 'Case...' lines and
        'Page:Y' lines are present and good content between pages lines is present.
        Should return False (doesn't need OCR).
        Example: https://storage.courtlistener.com/recap/gov.uscourts.ca1.08-9007.00105928542.0.pdf
        """
        header_text = """
Case: 08-9007   Document: 00115928542   Page: 1   Date Filed: 07/30/2009   Entry ID: 5364336
Line 1
Pursuant to Rule 26.1 of the Fed. R. App. P. amici curiae herein state
Line 3
Case: 08-9007   Document: 00115928542   Page: 2   Date Filed: 07/30/2009   Entry ID: 5364336
Line 1
Pursuant to Rule 26.1 of the Fed. R. App. P. amici curiae herein state
Line 3
Case: 08-9007   Document: 00115928542   Page: 3   Date Filed: 07/30/2009   Entry ID: 5364336
Line 1
Pursuant to Rule 26.1 of the Fed. R. App. P. amici curiae herein state
Line 3
"""
        self.assertFalse(
            needs_ocr(header_text),
            msg="Should not need OCR with good content",
        )

    def test_needs_ocr_under_threshold_page_colon(self):
        """Test the original scenario with 'Case...' and 'Page: Y' lines.

        Only 'Case...' lines and 'Page: Y' lines are present and good content
        between pages lines is present. Should return True (needs OCR). Example:
        https://storage.courtlistener.com/recap/gov.uscourts.ca1.08-9007.00105928542.0.pdf
        """
        header_text = """
Case: 08-9007   Document: 00115928542   Page: 1   Date Filed: 07/30/2009   Entry ID: 5364336
Line 1
Line 2
Case: 08-9007   Document: 00115928542   Page: 2   Date Filed: 07/30/2009   Entry ID: 5364336
Case: 08-9007   Document: 00115928542   Page: 3   Date Filed: 07/30/2009   Entry ID: 5364336
"""
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_empty_string(self):
        """Test needs_ocr returns True when the input content is an empty string."""
        self.assertTrue(needs_ocr(""), msg="Empty content should need OCR")

    def test_needs_ocr_only_whitespace(self):
        """Test needs_ocr returns True for content containing only whitespace.

        The function should strip lines, so whitespace-only lines are treated
        as empty, resulting in True (needs OCR).
        """
        self.assertTrue(
            needs_ocr("  \n\t\n  "),
            msg="Whitespace-only content should need OCR",
        )

    def test_needs_ocr_small_text_no_header(self):
        """Test needs_ocr function when the document has minimal text and no meaningful headers.

        When the average number of characters per page
        is below CHARS_THRESHOLD_OCR_PER_PAGE, the function should return True,
        indicating that OCR may be required.

        Example: https://storage.courtlistener.com/recap/gov.uscourts.ca1.51598/gov.uscourts.ca1.51598.108160115.0.pdf
        """
        text = """
        Missing Case Number:
         24-1442
        """
        self.assertTrue(
            needs_ocr(text, page_count=1),
            msg="small text example should need OCR",
        )

    def test_needs_ocr_pg_of_new_line_no_content(self):
        """Test needs_ocr returns True for pages with no content.

        This tests the original scenario where only 'Case...' lines and
        'Pg X of Y' lines are present and no good content between pages lines.
        Should return True (needs OCR).
        Example: https://storage.courtlistener.com/recap/gov.uscourts.nysb.312902/gov.uscourts.nysb.312902.78.3.pdf
        """
        header_text = """
Case No. 1:22-cv-00369-NYW-TPO   Document 1   filed 02/09/22   USDC Colorado   pg
                                    1 of 31
Case No. 1:22-cv-00369-NYW-TPO   Document 1   filed 02/09/22   USDC Colorado   pg
                                    2 of 31
Case No. 1:22-cv-00369-NYW-TPO   Document 1   filed 02/09/22   USDC Colorado   pg
                                    3 of 31
    """
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_caeb(self):
        """Test needs_ocr function with multi-line headers from caeb.

        Example:
        https://storage.courtlistener.com/recap/gov.uscourts.caeb.656273/gov.uscourts.caeb.656273.19.0.pdf
        """
        # Date includes year with 4 digits.
        caeb_text = """
    Filed 11/02/21   Case 21-23295                Doc 19

                                 12/15/2021
Filed 11/02/21   Case 21-23295   Doc 19
Filed 11/02/21   Case 21-23295   Doc 19
        """

        # Date includes year with 2 digits.
        self.assertTrue(
            needs_ocr(caeb_text),
            msg="Should need OCR with only headers/pagination",
        )

        caeb_text = """
            Filed 11/02/21   Case 21-23295                Doc 19

                                         12/15/21
        Filed 11/02/21   Case 21-23295   Doc 19
        Filed 11/02/21   Case 21-23295   Doc 19
                """

        self.assertTrue(
            needs_ocr(caeb_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_pawd(self):
        """Test needs_ocr function with multi-line headers from pawd.

        In this case, the content belongs to a seal whose character count is
        below CHARS_THRESHOLD_OCR_PER_PAGE.

        Example: https://storage.courtlistener.com/recap/gov.uscourts.pawb.358488/gov.uscourts.pawb.358488.28.0.pdf
        """
        caeb_text = """
        Case 18-24646-CMB   Doc 28   Filed 06/13/19 Entered 06/13/19 15:56:16   Desc Main
                                 Document     Page 1 of 1

        FILED
        6/13/19 3:55 pm
        CLERK
        U.S. BANKRUPTCY
        COURT - WDPA
            """

        self.assertTrue(
            needs_ocr(caeb_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_pg_number_line_no_content(self):
        """Test needs_ocr returns True for pages with no content.

        This tests the original scenario where only 'Case...' lines and
        'Pg X of Y' lines are present and no good content between pages lines.
        Should return True (needs OCR).
        Example: https://storage.courtlistener.com/recap/gov.uscourts.cod.243547/gov.uscourts.cod.243547.1.0.pdf
        """
        header_text = """
Case No. 1:25-cv-01340-RTG   Document 1 filed 04/29/25   USDC Colorado   pg 1
                                   of 20
Case No. 1:25-cv-01340-RTG   Document 1 filed 04/29/25   USDC Colorado   pg 2
                                   of 20
Case No. 1:25-cv-01340-RTG   Document 1 filed 04/29/25   USDC Colorado   pg 3
                                   of 20
    """
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_exhibit_exception(self):
        """Test needs_ocr returns False for pages with good content.

        Exception: if the first page contains the word "Exhibit", we assume
        it may be a valid exhibit cover page with little text, so we
        do not flag it for OCR.
        """
        header_text = """
        Case 1:25-cv-02000   Document 1-1   Filed 06/26/25   Page 1 of 7
                     Exhibit
                       A
        Case 1:25-cv-02000   Document 1-1   Filed 06/26/25   Page 2 of 7
        Good content 1
        Pursuant to Rule 26.1 of the Fed. R. App. P. amici curiae herein state
        Line 3
        Case 1:25-cv-02000   Document 1-1   Filed 06/26/25   Page 3 of 7
        Good content 1
        Pursuant to Rule 26.1 of the Fed. R. App. P. amici curiae herein state
        Line 3
            """
        self.assertFalse(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )

    def test_needs_ocr_exhibit_exception_true(self):
        """Test that needs_ocr returns True for pages that require OCR.

        Exception: If the first page contains the word "Exhibit," we assume
        it may be a valid exhibit cover page with little text, so we
        do not flag it for OCR. However, subsequent pages that match
        the criteria should still be flagged.
        """
        header_text = """
        Case 1:25-cv-02000   Document 1-1   Filed 06/26/25   Page 1 of 7
                     Exhibit
                       A
        Case 1:25-cv-02000   Document 1-1   Filed 06/26/25   Page 2 of 7
        Line 3
        Case 1:25-cv-02000   Document 1-1   Filed 06/26/25   Page 3 of 7
        Good content 1
        Pursuant to Rule 26.1 of the Fed. R. App. P. amici curiae herein state
        Line 3
            """
        self.assertTrue(
            needs_ocr(header_text),
            msg="Should need OCR with only headers/pagination",
        )


class TestS3CacheHelpers(TestCase):
    """Tests for the S3 cache helper functions in cl/lib/s3_cache.py."""

    @override_settings(DEVELOPMENT=True, TESTING=False)
    def test_get_s3_cache_returns_fallback_in_development(self) -> None:
        """In development mode, get_s3_cache should return the fallback cache."""
        cache = get_s3_cache("db_cache")
        # In development, should return db_cache, not s3
        # We verify by checking the cache backend class name
        self.assertIn("DatabaseCache", cache.__class__.__name__)

    @override_settings(DEVELOPMENT=False, TESTING=True)
    def test_get_s3_cache_returns_fallback_in_testing(self) -> None:
        """In testing mode, get_s3_cache should return the fallback cache."""
        cache = get_s3_cache("db_cache")
        self.assertIn("DatabaseCache", cache.__class__.__name__)

    @override_settings(DEVELOPMENT=False, TESTING=False)
    def test_get_s3_cache_returns_s3_in_production(self) -> None:
        """In production mode, get_s3_cache should return the S3 cache."""
        mock_s3_cache = MagicMock()
        mock_caches = {"s3": mock_s3_cache, "db_cache": MagicMock()}

        with patch("cl.lib.s3_cache.caches", mock_caches):
            with patch("cl.lib.s3_cache.switch_is_active", return_value=True):
                cache = get_s3_cache("db_cache")
                self.assertEqual(cache, mock_s3_cache)

    @override_settings(DEVELOPMENT=True, TESTING=False)
    def test_make_s3_cache_key_no_prefix_in_development(self) -> None:
        """In development mode, cache key should not have time-based prefix."""
        base_key = "clusters-mlt-es:123"
        timeout = 60 * 60 * 24 * 7  # 7 days

        result = make_s3_cache_key(base_key, timeout)
        self.assertEqual(result, base_key)

    @override_settings(DEVELOPMENT=False, TESTING=True)
    def test_make_s3_cache_key_no_prefix_in_testing(self) -> None:
        """In testing mode, cache key should not have time-based prefix."""
        base_key = "clusters-mlt-es:123"
        timeout = 60 * 60 * 24 * 7  # 7 days

        result = make_s3_cache_key(base_key, timeout)
        self.assertEqual(result, base_key)

    @override_settings(DEVELOPMENT=False, TESTING=False)
    def test_make_s3_cache_key_adds_prefix_in_production(self) -> None:
        """In production mode, cache key should have time-based prefix."""
        base_key = "clusters-mlt-es:123"
        timeout = 60 * 60 * 24 * 7  # 7 days

        with patch("cl.lib.s3_cache.switch_is_active", return_value=True):
            result = make_s3_cache_key(base_key, timeout)
            self.assertEqual(result, f"7-days:{base_key}")

    @override_settings(DEVELOPMENT=False, TESTING=False)
    def test_make_s3_cache_key_rounds_up_days(self) -> None:
        """Days calculation should round up (e.g., 1.5 days -> 2 days)."""
        base_key = "test-key"

        with patch("cl.lib.s3_cache.switch_is_active", return_value=True):
            # 1 day exactly
            self.assertEqual(
                make_s3_cache_key(base_key, 60 * 60 * 24), "1-days:test-key"
            )

            # 1.5 days -> rounds to 2
            self.assertEqual(
                make_s3_cache_key(base_key, 60 * 60 * 36), "2-days:test-key"
            )

            # 6 hours -> rounds to 1
            self.assertEqual(
                make_s3_cache_key(base_key, 60 * 60 * 6), "1-days:test-key"
            )

    @override_settings(DEVELOPMENT=False, TESTING=False)
    def test_make_s3_cache_key_persistent_in_production(self) -> None:
        """In production, timeout=None should use persistent prefix."""
        base_key = "clusters-mlt-es:123"
        with patch("cl.lib.s3_cache.switch_is_active", return_value=True):
            result = make_s3_cache_key(base_key, None)
            self.assertEqual(result, f"persistent:{base_key}")

    @override_settings(DEVELOPMENT=True, TESTING=False)
    def test_make_s3_cache_key_persistent_no_prefix_in_dev(self) -> None:
        """In dev/test, timeout=None should return key unchanged."""
        base_key = "clusters-mlt-es:123"
        result = make_s3_cache_key(base_key, None)
        self.assertEqual(result, base_key)


class TieredCacheTest(SimpleTestCase):
    """Tests for the tiered_cache decorator."""

    def setUp(self) -> None:
        clear_tiered_cache()
        self.call_count = 0

    def tearDown(self) -> None:
        clear_tiered_cache()

    def test_caches_result(self) -> None:
        """Test that tiered_cache caches the result of a function."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def expensive_function(x: int) -> int:
            self.call_count += 1
            return x * 2

        # First call should execute the function
        result1 = expensive_function(5)
        self.assertEqual(result1, 10)
        self.assertEqual(self.call_count, 1)

        # Second call should return cached result
        result2 = expensive_function(5)
        self.assertEqual(result2, 10)
        self.assertEqual(self.call_count, 1)  # Still 1, not called again

    def test_different_args_produce_different_cache_keys(self) -> None:
        """Test that different arguments produce different cache entries."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def multiply(x: int, y: int) -> int:
            self.call_count += 1
            return x * y

        # First call with (2, 3)
        result1 = multiply(2, 3)
        self.assertEqual(result1, 6)
        self.assertEqual(self.call_count, 1)

        # Call with different args (3, 4)
        result2 = multiply(3, 4)
        self.assertEqual(result2, 12)
        self.assertEqual(self.call_count, 2)

        # Call again with (2, 3) - should be cached
        result3 = multiply(2, 3)
        self.assertEqual(result3, 6)
        self.assertEqual(self.call_count, 2)

    def test_memory_cache_is_checked_before_redis(self) -> None:
        """Test that memory cache is checked before Redis cache."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def get_value() -> str:
            self.call_count += 1
            return "value"

        # First call populates both caches
        result1 = get_value()
        self.assertEqual(result1, "value")
        self.assertEqual(self.call_count, 1)

        # Clear Redis cache but leave memory cache (clear only tiered: keys)
        r = get_redis_interface("CACHE")
        keys = list(r.scan_iter(match=":1:tiered:*"))
        if keys:
            r.delete(*keys)

        # Second call should still return cached result from memory
        result2 = get_value()
        self.assertEqual(result2, "value")
        self.assertEqual(self.call_count, 1)

    def test_redis_cache_populates_memory_cache(self) -> None:
        """Test that reading from Redis cache also populates memory cache."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def get_data() -> dict:
            self.call_count += 1
            return {"key": "value"}

        # First call
        result1 = get_data()
        self.assertEqual(result1, {"key": "value"})
        self.assertEqual(self.call_count, 1)

        # Clear only memory cache, leave Redis cache intact
        _memory_cache.clear()

        # Second call should read from Redis and repopulate memory
        result2 = get_data()
        self.assertEqual(result2, {"key": "value"})
        self.assertEqual(self.call_count, 1)  # Still 1, read from Redis

    @mock.patch("cl.lib.redis_utils.logger")
    def test_a_full_redis_still_returns_and_caches_in_memory(
        self, mock_logger: MagicMock
    ) -> None:
        """Does a refused Redis write still return the value and keep it in memory?"""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def get_data() -> str:
            """Count the call and return a value to cache."""
            self.call_count += 1
            return "value"

        with mock.patch.object(
            caches["default"], "set", side_effect=OutOfMemoryError("full")
        ):
            self.assertEqual(get_data(), "value")
            self.assertEqual(get_data(), "value")

        # The second call came from the memory tier.
        self.assertEqual(self.call_count, 1)
        mock_logger.warning.assert_called_once()

    def test_kwargs_affect_cache_key(self) -> None:
        """Test that keyword arguments are included in cache key."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def greet(name: str, greeting: str = "Hello") -> str:
            self.call_count += 1
            return f"{greeting}, {name}!"

        result1 = greet("Alice", greeting="Hello")
        self.assertEqual(result1, "Hello, Alice!")
        self.assertEqual(self.call_count, 1)

        result2 = greet("Alice", greeting="Hi")
        self.assertEqual(result2, "Hi, Alice!")
        self.assertEqual(self.call_count, 2)

        result3 = greet("Alice", greeting="Hello")
        self.assertEqual(result3, "Hello, Alice!")
        self.assertEqual(self.call_count, 2)  # Cached

    def test_rejects_memory_tier_outliving_redis_tier(self) -> None:
        """A memory timeout longer than the Redis one must not be allowed."""
        with self.assertRaises(ValueError) as cm:
            tiered_cache(memory_timeout=301, redis_timeout=300)
        self.assertIn("must not exceed redis_timeout", str(cm.exception))

    def test_rejects_timeouts_under_a_second(self) -> None:
        """Each tier must be given a usable, positive timeout."""
        for memory_timeout, redis_timeout in [(0, 60), (60, 0), (-1, -1)]:
            with self.subTest(memory=memory_timeout, redis=redis_timeout):
                with self.assertRaises(ValueError) as cm:
                    tiered_cache(
                        memory_timeout=memory_timeout,
                        redis_timeout=redis_timeout,
                    )
                self.assertIn("at least 1 second", str(cm.exception))

    def test_allows_equal_timeouts(self) -> None:
        """Equal timeouts keep the memory tier within the Redis tier."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def get_value() -> str:
            self.call_count += 1
            return "value"

        self.assertEqual(get_value(), "value")
        self.assertEqual(self.call_count, 1)

    def test_each_tier_uses_its_own_timeout(self) -> None:
        """The two tiers expire on their own schedules, not a shared one."""

        @tiered_cache(memory_timeout=60, redis_timeout=600)
        def get_value() -> str:
            self.call_count += 1
            return "value"

        start = time.time()
        self.assertEqual(get_value(), "value")

        self.assertEqual(len(_memory_cache), 1)
        cache_key, (expiry, _) = next(iter(_memory_cache.items()))
        self.assertAlmostEqual(expiry - start, 60, delta=5)

        r = get_redis_interface("CACHE")
        self.assertAlmostEqual(r.ttl(f":1:{cache_key}"), 600, delta=5)

    def test_memory_tier_is_clamped_to_the_redis_expiry(self) -> None:
        """A memory entry must never outlive the Redis entry that filled it.

        Filling memory from a nearly-expired Redis entry with a full
        memory_timeout would stretch the effective cache duration to
        redis_timeout + memory_timeout.
        """

        @tiered_cache(memory_timeout=60, redis_timeout=300)
        def get_value() -> str:
            self.call_count += 1
            return "value"

        self.assertEqual(get_value(), "value")
        cache_key = next(iter(_memory_cache))
        redis_expiry, _ = cache.get(cache_key)

        # Drop the memory tier and come back 20 seconds shy of the Redis
        # expiry, where an unclamped memory entry would run 40 seconds past it.
        _memory_cache.clear()
        with time_machine.travel(
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(seconds=280),
            tick=False,
        ):
            self.assertEqual(get_value(), "value")
            self.assertEqual(self.call_count, 1)
            expiry, _ = _memory_cache[cache_key]
            self.assertAlmostEqual(expiry, redis_expiry, delta=1)

    def test_none_return_value_is_cached(self) -> None:
        """None is a real value here, not a stand-in for a cache miss."""

        @tiered_cache(memory_timeout=60, redis_timeout=60)
        def get_nothing() -> None:
            self.call_count += 1
            return

        self.assertIsNone(get_nothing())
        self.assertEqual(self.call_count, 1)

        # Served from memory.
        self.assertIsNone(get_nothing())
        self.assertEqual(self.call_count, 1)

        # And from Redis once the memory tier is gone.
        _memory_cache.clear()
        self.assertIsNone(get_nothing())
        self.assertEqual(self.call_count, 1)

    def test_expired_memory_tier_is_refilled_from_redis(self) -> None:
        """When only the memory tier expires, Redis answers and refills it."""

        @tiered_cache(memory_timeout=60, redis_timeout=600)
        def get_value() -> str:
            self.call_count += 1
            return "value"

        self.assertEqual(get_value(), "value")
        self.assertEqual(self.call_count, 1)

        # Move past the memory timeout but well within the Redis one. Redis
        # expiry is server-side, so the entry there is untouched by the trip.
        with time_machine.travel(
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(seconds=120),
            tick=False,
        ):
            self.assertEqual(get_value(), "value")
            # Served from Redis, not by rerunning the function.
            self.assertEqual(self.call_count, 1)
            self.assertEqual(len(_memory_cache), 1)


@override_flag("use_new_design", True)
@override_settings(WAFFLE_CACHE_PREFIX="test_incremental_template_waffle")
class IncrementalNewTemplateMiddlewareTest(TestCase):
    """Template swapping for pages that are mid-redesign."""

    def process(
        self, template_name: str, headers: dict[str, str] | None = None
    ) -> TemplateResponse:
        """Runs an unrendered TemplateResponse through the middleware.

        Args:
            template_name: The template the view would have rendered.
            headers: Request headers, such as the ones htmx sends.
        """
        middleware = IncrementalNewTemplateMiddleware(lambda request: None)
        request = RequestFactory().get("/", headers=headers)
        response = TemplateResponse(request, template_name, {})
        return middleware.process_template_response(request, response)

    def test_template_without_a_v2_counterpart(self) -> None:
        """Test if a legacy template is left alone when no v2 version of it exists.

        We test against base.html: redesign is done on new_base.html, so
        v2_base.html never exists.
        """
        response = self.process("base.html")
        self.assertEqual(response.template_name, "base.html")

    @override_flag("use_new_design", False)
    def test_legacy_template_served_when_flag_off(self) -> None:
        """A template with a v2 counterpart stays legacy when the flag is off."""
        response = self.process("homepage.html")
        self.assertEqual(response.template_name, "homepage.html")

    @override_flag("use_new_design", False)
    def test_v2_only_template_served_regardless_of_flag(self) -> None:
        """A v2-only template is served even with the flag off."""
        response = self.process("components.html")
        self.assertEqual(response.template_name, "v2_components.html")

    def test_swapped_page_gets_the_search_form(self) -> None:
        """A swapped full page receives the header's search form."""
        response = self.process("components.html")
        self.assertIn("search_form", response.context_data or {})

    def test_swapped_partial_skips_the_search_form(self) -> None:
        """A swapped partial under v2_includes/ is not handed the search form.

        Partials never render the header, so building the form for them is
        wasted work. The decision rests on the template name alone, with no
        htmx header on the request. No legacy/v2 partial pair exists in the
        repo yet, so the template lookup is stubbed to make one.
        """
        with patch.object(
            IncrementalNewTemplateMiddleware,
            "template_exists",
            return_value=True,
        ):
            response = self.process("includes/foo/button.html")
        self.assertEqual(
            response.template_name, f"{V2_PARTIALS_PREFIX}foo/button.html"
        )
        self.assertNotIn("search_form", response.context_data or {})

    def test_template_selection_by_flags(self) -> None:
        """Does each mix of templates and flags pick the right template?

        No WIP template exists in the repo yet, and the ones that do are
        renamed to v2_ once finished, so the template lookup is stubbed to
        decide which versions of the page exist in each case.
        """
        prefix = WIP_PROPS["prefix"]
        legacy, v2, wip = "foo.html", "v2_foo.html", f"{prefix}foo.html"
        # (templates that exist, use_new_design, WIP flag, expected template)
        # An expected template of None means the middleware raises Http404.
        cases: list[tuple[set[str], bool, bool, str | None]] = [
            # Legacy + WIP: only both flags reach the WIP template.
            ({legacy, wip}, True, True, wip),
            ({legacy, wip}, True, False, legacy),
            ({legacy, wip}, False, True, legacy),
            ({legacy, wip}, False, False, legacy),
            # WIP-only: there's no template to fall back to.
            ({wip}, True, True, wip),
            ({wip}, True, False, None),
            ({wip}, False, True, None),
            ({wip}, False, False, None),
            # WIP wins over v2 for opted-in visitors only.
            ({legacy, v2, wip}, True, True, wip),
            ({legacy, v2, wip}, True, False, v2),
            # v2 pages ignore the WIP flag.
            ({legacy, v2}, True, True, v2),
            ({legacy, v2}, False, True, legacy),
            ({v2}, False, True, v2),
        ]
        for existing, new_design, wip_design, expected in cases:
            with (
                self.subTest(
                    existing=sorted(existing),
                    use_new_design=new_design,
                    wip_flag=wip_design,
                ),
                override_flag("use_new_design", active=new_design),
                override_flag(WIP_PROPS["flag"], active=wip_design),
                patch.object(
                    IncrementalNewTemplateMiddleware,
                    "template_exists",
                    side_effect=existing.__contains__,
                ),
            ):
                if expected is None:
                    with self.assertRaises(Http404):
                        self.process(legacy)
                    continue
                response = self.process(legacy)
                self.assertEqual(response.template_name, expected)
                # Only a swapped full page renders the new header and its
                # search form; a page left on legacy isn't handed one.
                self.assertEqual(
                    "search_form" in (response.context_data or {}),
                    expected != legacy,
                )

    @override_flag(WIP_PROPS["flag"], True)
    def test_v2_page_unaffected_by_wip_flag(self) -> None:
        """Does a real v2 page still get its v2 template with both flags on?"""
        response = self.process("homepage.html")
        self.assertEqual(response.template_name, "v2_homepage.html")

    def test_htmx_partial_follows_the_design_header(self) -> None:
        """A flagged htmx request gets the partial for the page that sent it.

        Flagged users can still be on legacy pages, whose htmx code expects
        the legacy partial back. Only v2 pages send the design header.
        """
        cases = [
            (
                "v2 page",
                {"X-CL-Design": "v2"},
                f"{V2_PARTIALS_PREFIX}foo/button.html",
            ),
            ("legacy page", {}, "includes/foo/button.html"),
        ]
        for page, design_header, expected in cases:
            with (
                self.subTest(page=page),
                patch.object(
                    IncrementalNewTemplateMiddleware,
                    "template_exists",
                    return_value=True,
                ),
            ):
                response = self.process(
                    "includes/foo/button.html",
                    headers={"HX-Request": "true", **design_header},
                )
                self.assertEqual(response.template_name, expected)

    @override_flag("use_new_design", False)
    def test_htmx_design_header_wins_over_the_flag(self) -> None:
        """An unflagged htmx request from a v2 page still gets the v2 partial.

        v2-only pages are served to everyone, so the header, not the flag,
        says which partial the page can use.
        """
        with patch.object(
            IncrementalNewTemplateMiddleware,
            "template_exists",
            return_value=True,
        ):
            response = self.process(
                "includes/foo/button.html",
                headers={"HX-Request": "true", "X-CL-Design": "v2"},
            )
        self.assertEqual(
            response.template_name, f"{V2_PARTIALS_PREFIX}foo/button.html"
        )


class FilterByEmailTest(TestCase):
    """Tests for the shared address matcher.

    Sign-in, registration, email confirmation and password reset all match
    addresses through this, so what counts as "the same address" is settled
    here once rather than four times.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory.create(
            username="matcher", email="Matcher@Example.com"
        )
        cls.blank = UserFactory.create(username="blank", email="")

    def matched(self, email: str) -> list[str]:
        """Run the matcher and report who it found.

        Args:
            email: The address to match.

        Returns:
            The usernames of the matching accounts.
        """
        return list(
            filter_by_email(User.objects.all(), email).values_list(
                "username", flat=True
            )
        )

    def test_case_is_ignored(self) -> None:
        """Does a differently-cased address still find the account?"""
        for email in [
            "Matcher@Example.com",
            "matcher@example.com",
            "MATCHER@EXAMPLE.COM",
        ]:
            with self.subTest(email=email):
                self.assertEqual(self.matched(email), ["matcher"])

    def test_an_empty_address_matches_nothing(self) -> None:
        """Does an empty address match nothing at all?

        It must. Accounts are allowed a blank email, so matching "" against
        the column would hand back every one of them — and callers reach here
        straight from submitted form data.
        """
        self.assertEqual(self.matched(""), [])

    def test_a_different_address_does_not_match(self) -> None:
        """Is the match exact, once case is set aside?"""
        self.assertEqual(self.matched("matcher@example.org"), [])

    def test_the_incoming_queryset_still_narrows(self) -> None:
        """Does the caller's own filtering survive?

        Callers each want a different slice — registration wants stubs,
        confirmation wants everybody — so this must only settle the address.
        """
        self.assertEqual(
            list(
                filter_by_email(
                    User.objects.filter(username="somebody-else"),
                    "matcher@example.com",
                ).values_list("username", flat=True)
            ),
            [],
        )

    def test_the_query_folds_case_in_sql(self) -> None:
        """Is the comparison done in Postgres rather than in Python?

        Both sides have to fold under the same rules, and LOWER(email) is
        what the auth_user_email_lower_idx index is built on.
        """
        sql = str(
            filter_by_email(User.objects.all(), "matcher@example.com").query
        )
        self.assertIn("LOWER", sql.upper())
        self.assertNotIn("UPPER", sql.upper())


class RatelimitedViewTest(SimpleTestCase):
    """Does the throttled-request handler return a real 429 page?

    django-ratelimit hands the request to RATELIMIT_VIEW from
    RatelimitMiddleware.process_exception, which Django only ever calls
    synchronously. A coroutine returned from there never gets awaited, so the
    user sees a 500 instead of the 429 we meant to show them.
    """

    def test_the_middleware_gets_a_response_not_a_coroutine(self) -> None:
        request = RequestFactory().get(reverse("sign-in"))
        middleware = RatelimitMiddleware(lambda r: HttpResponse())

        response = middleware.process_exception(request, Ratelimited())

        self.assertIsInstance(response, HttpResponse)
        self.assertEqual(
            cast("HttpResponse", response).status_code,
            HTTPStatus.TOO_MANY_REQUESTS,
        )


class DocumentModelTest(SimpleTestCase):
    """Does @document_model copy Google-style attribute docs onto fields?"""

    def test_attributes_section_populates_field_docs(self) -> None:
        """Each documented field gets its whitespace-normalized description."""

        @document_model
        class Documented(models.Model):
            """A model documented in the project's docstring convention.

            Attributes:
                name: The name of the thing.
                notes: Free-form notes that wrap
                    onto a second line.
            """

            name = models.TextField()
            notes = models.TextField()

            class Meta:
                app_label = "search"
                abstract = True

        expected = {
            "name": "The name of the thing.",
            "notes": "Free-form notes that wrap onto a second line.",
        }
        fields = {f.name: f for f in Documented._meta.local_fields}
        for field_name, doc in expected.items():
            with self.subTest(field=field_name):
                self.assertEqual(fields[field_name].help_text, doc)
                self.assertEqual(fields[field_name].db_comment, doc)


class TestGlobFiles(SimpleTestCase):
    """`glob_files` must match what `glob.glob` returned."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in (
            "a.json",
            ".hidden.json",
            "sub/b.json",
            "sub/deep/c.json",
            ".dot/d.json",
            "sub/.dot/e.json",
        ):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def matches(self, pattern: str, recursive: bool = False) -> set[str]:
        return {
            str(p.relative_to(self.root))
            for p in glob_files(self.root, pattern, recursive=recursive)
        }

    def test_wildcards_skip_hidden_files_and_directories(self) -> None:
        """Wildcards do not match names beginning with a dot."""
        with self.subTest("file"):
            self.assertEqual(self.matches("*.json"), {"a.json"})
        with self.subTest("directory"):
            self.assertEqual(self.matches("*/*.json"), {"sub/b.json"})

    def test_explicit_dot_is_matched(self) -> None:
        """A pattern that names a hidden entry literally still matches it."""
        self.assertEqual(self.matches(".dot/*.json"), {".dot/d.json"})
        self.assertEqual(self.matches(".*.json"), {".hidden.json"})

    def test_double_star_only_recurses_when_recursive(self) -> None:
        """`**` acts like `*` unless `recursive` is set, as in `glob.glob`."""
        with self.subTest(recursive=False):
            self.assertEqual(self.matches("**/*.json"), {"sub/b.json"})
        with self.subTest(recursive=True):
            self.assertEqual(
                self.matches("**/*.json", recursive=True),
                {"a.json", "sub/b.json", "sub/deep/c.json"},
            )


class ResolveActiveTabTest(SimpleTestCase):
    """Tests for resolve_active_tab."""

    tabs: list[TabItem] = [
        {"key": "search", "label": "Search Alerts", "icon": "search"},
        {"key": "docket", "label": "Docket Alerts", "icon": "bell"},
    ]

    def test_resolves_requested_or_first_tab(self) -> None:
        """A known key is kept; an unknown or missing one opens the first."""
        cases = [
            ("docket", "docket"),
            ("unknown", "search"),
            (None, "search"),
        ]
        for requested, expected in cases:
            with self.subTest(requested=requested):
                self.assertEqual(
                    resolve_active_tab(self.tabs, requested), expected
                )


class CallLlmTest(SimpleTestCase):
    """Does call_llm send each provider the parameters it accepts?"""

    def setUp(self) -> None:
        """Replace the Instructor client, so no request is sent."""
        patcher = patch("cl.lib.llm.instructor.from_provider")
        self.from_provider = patcher.start()
        self.addCleanup(patcher.stop)
        self.create = self.from_provider.return_value.chat.completions.create
        self.create.return_value = "reply"

    @staticmethod
    def _stopped(reason: str) -> Exception:
        """Build the error Instructor raises when a completion stops early."""
        completion = MagicMock()
        completion.choices = [MagicMock(finish_reason=reason)]
        error = Exception("Max retries exceeded")
        error.last_completion = completion  # type: ignore[attr-defined]
        return error

    def test_openai_reasoning_model_parameters(self) -> None:
        """Are the parameters the ones OpenAI reasoning models accept?"""
        call_llm(
            system_prompt="system",
            user_prompt="user",
            model="openai/gpt-6-luna",
            temperature=None,
            mode=instructor.Mode.JSON_SCHEMA,
            max_completion_tokens=2000,
            api_key="123",
        )

        self.from_provider.assert_called_once_with(
            "openai/gpt-6-luna",
            async_client=False,
            api_key="123",
            mode=instructor.Mode.JSON_SCHEMA,
        )
        kwargs = self.create.call_args.kwargs
        self.assertEqual(kwargs["max_completion_tokens"], 2000)
        self.assertNotIn("max_tokens", kwargs)
        self.assertNotIn("temperature", kwargs)

    def test_other_provider_parameters(self) -> None:
        """Do other providers still get max_tokens and a temperature?"""
        call_llm(
            system_prompt="system",
            user_prompt="user",
            model="anthropic/claude-haiku-4-5",
            temperature=0.1,
            max_completion_tokens=500,
        )

        self.from_provider.assert_called_once_with(
            "anthropic/claude-haiku-4-5", async_client=False, api_key=None
        )
        kwargs = self.create.call_args.kwargs
        self.assertEqual(kwargs["max_tokens"], 500)
        self.assertEqual(kwargs["temperature"], 0.1)
        self.assertNotIn("max_completion_tokens", kwargs)

    def test_doubles_the_token_limit_once(self) -> None:
        """Is a reply cut off by the limit asked for again with twice it?"""
        self.create.side_effect = [IncompleteOutputException(), "reply"]

        result = call_llm(
            system_prompt="system",
            user_prompt="user",
            max_completion_tokens=2000,
            double_tokens_on_limit=True,
        )

        self.assertEqual(result, "reply")
        limits = [
            c.kwargs["max_completion_tokens"]
            for c in self.create.call_args_list
        ]
        self.assertEqual(limits, [2000, 4000])

    def test_second_cut_off_reply_is_raised(self) -> None:
        """Is the limit doubled only once?"""
        self.create.side_effect = IncompleteOutputException()

        with self.assertRaises(IncompleteOutputException):
            call_llm(
                system_prompt="system",
                user_prompt="user",
                double_tokens_on_limit=True,
            )
        self.assertEqual(self.create.call_count, 2)

    def test_no_second_call_unless_asked(self) -> None:
        """Is the second call made only for a cut-off reply, when asked?"""
        self.create.side_effect = IncompleteOutputException()
        with self.assertRaises(IncompleteOutputException):
            call_llm(system_prompt="system", user_prompt="user")
        self.assertEqual(self.create.call_count, 1)

        self.create.reset_mock()
        self.create.side_effect = self._stopped("content_filter")
        with self.assertRaises(Exception):
            call_llm(
                system_prompt="system",
                user_prompt="user",
                double_tokens_on_limit=True,
            )
        self.assertEqual(self.create.call_count, 1)

    def test_finish_reason_is_read_from_a_wrapped_error(self) -> None:
        """Are the stop reasons found on the error and on its cause?"""
        self.assertTrue(is_token_limit_error(IncompleteOutputException()))
        self.assertTrue(is_token_limit_error(self._stopped("length")))
        self.assertTrue(
            is_content_filter_error(self._stopped("content_filter"))
        )

        wrapper = RuntimeError("wrapped")
        wrapper.__cause__ = self._stopped("content_filter")
        self.assertTrue(is_content_filter_error(wrapper))
        self.assertFalse(is_token_limit_error(wrapper))
        self.assertFalse(is_content_filter_error(ValueError("other")))


class TwoNames(BaseModel):
    """A reply model for the tests that run Instructor's own parsing."""

    case_name_full: str
    case_name: str


class CallLlmThroughInstructorTest(SimpleTestCase):
    """Does call_llm read the stop reason from what Instructor really raises?

    Only the OpenAI SDK's request method is replaced, so Instructor's
    parsing, validation and retries run as they do in production.
    """

    def setUp(self) -> None:
        """Replace the request the OpenAI SDK would send."""
        patcher = patch.object(Completions, "create")
        self.sdk_create = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _completion(content: str, finish_reason: str) -> ChatCompletion:
        """Build the reply OpenAI returns for one chat completion."""
        return ChatCompletion.model_validate(
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-6-luna",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": finish_reason,
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            }
        )

    def _call(self) -> TwoNames:
        """Call the model the way the case name task does."""
        return call_llm(
            system_prompt="system",
            user_prompt="user",
            model="openai/gpt-6-luna",
            response_model=TwoNames,
            temperature=None,
            mode=instructor.Mode.JSON_SCHEMA,
            max_completion_tokens=2000,
            double_tokens_on_limit=True,
            api_key="123",
        )

    def _limits(self) -> list[int]:
        """List the token limit of every request that was sent."""
        return [
            c.kwargs["max_completion_tokens"]
            for c in self.sdk_create.call_args_list
        ]

    def test_cut_off_reply_is_asked_for_again(self) -> None:
        """Is a reply stopped by the limit requested once more at twice it?"""
        self.sdk_create.side_effect = [
            self._completion('{"case_name_full":"Jane Roe v. Jo', "length"),
            self._completion(
                '{"case_name_full":"Jane Roe v. John Doe",'
                '"case_name":"Roe v. Doe"}',
                "stop",
            ),
        ]

        result = self._call()

        self.assertEqual(result.case_name, "Roe v. Doe")
        self.assertEqual(self._limits(), [2000, 4000])
        for request in self.sdk_create.call_args_list:
            self.assertNotIn("temperature", request.kwargs)
            self.assertNotIn("max_tokens", request.kwargs)

    def test_content_filter_stop_is_recognised_and_not_doubled(self) -> None:
        """Is a filtered reply raised with its stop reason, at one limit?"""
        self.sdk_create.return_value = self._completion(
            '{"case_name_full":"Jane Roe v. Jo', "content_filter"
        )

        with self.assertRaises(Exception) as raised:
            self._call()

        self.assertTrue(is_content_filter_error(raised.exception))
        self.assertFalse(is_token_limit_error(raised.exception))
        self.assertEqual(set(self._limits()), {2000})


class MemoryTransport(Transport):
    """A Sentry transport that keeps events in memory instead of sending them."""

    def __init__(self) -> None:
        """Start with no events."""
        super().__init__()
        self.events: list[dict] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        """Keep the events in an envelope."""
        for item in envelope.items:
            if item.type == "event" and item.payload.json:
                self.events.append(item.payload.json)


class SentryScrubTest(SimpleTestCase):
    """Tests for applying Django's sensitive_* decorators to Sentry events."""

    VARIABLES_WRAPPER = (
        "django.views.decorators.debug",
        "sensitive_variables_wrapper",
    )
    POST_WRAPPER = (
        "django.views.decorators.debug",
        "sensitive_post_parameters_wrapper",
    )

    @staticmethod
    def frame(module: str, function: str) -> dict:
        """Make a Sentry stack frame that has local variables."""
        return {"module": module, "function": function, "vars": {"x": "1"}}

    @staticmethod
    def event(key: str, frames: list[dict]) -> dict:
        """Make a Sentry event with one stack and a form submission."""
        return {
            key: {"values": [{"stacktrace": {"frames": frames}}]},
            "request": {"data": {"password1": "hunter2"}},
        }

    def test_scrubs_variables_under_sensitive_variables(self) -> None:
        """Are the marked function, and everything it called, scrubbed?"""
        for key in ("exception", "threads"):
            with self.subTest(key=key):
                frames = [
                    self.frame("django.core.handlers.base", "_get_response"),
                    self.frame(*self.VARIABLES_WRAPPER),
                    self.frame("cl.users.views", "register"),
                    self.frame("django.forms.forms", "full_clean"),
                ]
                event = self.event(key, frames)

                scrub_sensitive_data(event)

                self.assertEqual(
                    ["vars" in frame for frame in frames],
                    [True, False, False, False],
                )
                self.assertEqual(
                    event["request"]["data"], {"password1": "hunter2"}
                )

    def test_scrubs_body_under_sensitive_post_parameters(self) -> None:
        """Is the request body dropped when the view marks POST data?"""
        frames = [
            self.frame(*self.POST_WRAPPER),
            self.frame("cl.users.views", "password_change"),
        ]
        event = self.event("exception", frames)

        scrub_sensitive_data(event)

        self.assertEqual(event["request"]["data"], "[Filtered]")
        self.assertTrue(all("vars" in frame for frame in frames))

    def test_scrubs_chained_exceptions(self) -> None:
        """Is an exception chained under a marked function scrubbed too?"""

        def fail() -> None:
            """Raise an error from a frame with a local for Sentry to read."""
            secret = "x"  # noqa: F841  # read by Sentry, not by us
            raise KeyError

        @sensitive_variables()
        def marked() -> None:
            """Chain a new error to the one fail() raises."""
            try:
                fail()
            except KeyError as err:
                # The KeyError's own stack starts here, below the wrapper.
                raise RuntimeError from err

        try:
            marked()
        except RuntimeError:
            event, _ = event_from_exception(
                sys.exc_info(), client_options=SENTRY_DEFAULT_OPTIONS
            )
        else:
            self.fail("marked() didn't raise")

        scrub_sensitive_data(cast("dict", event))

        frames = {
            frame["function"]: frame
            for value in event["exception"]["values"]
            for frame in value["stacktrace"]["frames"]
        }
        self.assertNotIn("vars", frames["fail"])
        self.assertIn("vars", frames["test_scrubs_chained_exceptions"])

    def test_scrubs_errors_logged_inside_marked_function(self) -> None:
        """Is an error caught and logged inside a marked function scrubbed?

        Its traceback starts where it was caught, below the wrapper, as when
        register logs an IntegrityError.
        """

        def fail() -> None:
            """Raise an error from a frame with a local for Sentry to read."""
            secret = "x"  # noqa: F841  # read by Sentry, not by us
            raise KeyError

        @sensitive_variables()
        def marked() -> dict:
            """Catch fail()'s error and capture it, like logger.exception."""
            try:
                fail()
            except KeyError:
                event, _ = event_from_exception(
                    sys.exc_info(), client_options=SENTRY_DEFAULT_OPTIONS
                )
                # Sentry runs before_send right here, during the capture.
                return scrub_sensitive_data(cast("dict", event))
            raise AssertionError("fail() didn't raise")

        event = marked()

        frames = [
            frame
            for value in event["exception"]["values"]
            for frame in value["stacktrace"]["frames"]
        ]
        self.assertEqual(
            [frame["function"] for frame in frames], ["marked", "fail"]
        )
        self.assertFalse(any("vars" in frame for frame in frames))

    def test_scrubs_error_logged_through_sentry_logging(self) -> None:
        """Does an error logged inside a marked function reach Sentry scrubbed?

        Runs the real path: logger.exception, Sentry's logging integration
        and our before_send hook, which also has to keep fingerprinting.
        """
        transport = MemoryTransport()
        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            transport=transport,
            before_send=before_send,
            attach_stacktrace=True,
            default_integrations=False,
            integrations=[LoggingIntegration()],
        )
        logger = logging.getLogger("cl.lib.tests.sentry")
        # The test runner disables logging unless asked not to.
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)

        def fail() -> None:
            """Raise an error from a frame with a local for Sentry to read."""
            secret = "x"  # noqa: F841  # read by Sentry, not by us
            raise KeyError

        @sensitive_variables()
        def marked() -> None:
            """Catch fail()'s error and log it, like register does."""
            try:
                fail()
            except KeyError:
                logger.exception(
                    "Unexpected error", extra={"fingerprint": ["scrub-test"]}
                )

        with sentry_sdk.new_scope() as scope, self.assertLogs(logger, "ERROR"):
            scope.set_client(client)
            marked()
        client.close()

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        frames = [
            frame
            for value in event["exception"]["values"]
            for frame in value["stacktrace"]["frames"]
        ]
        self.assertEqual(
            [frame["function"] for frame in frames], ["marked", "fail"]
        )
        self.assertFalse(any("vars" in frame for frame in frames))
        self.assertEqual(event["fingerprint"], ["scrub-test"])

    def test_scrubs_marked_frames_in_nested_causes(self) -> None:
        """Is a marked function scrubbed in every exception it shows up in?

        When a marked function catches an error from another marked function
        and raises a new one, the cause holds a copy of the outer function's
        frame that sits before the inner wrapper.
        """

        @sensitive_variables()
        def inner() -> None:
            """Raise an error from a marked function."""
            raise KeyError

        @sensitive_variables("activation_key")
        def outer() -> None:
            """Chain a new error to the one inner() raises."""
            activation_key = "x"  # noqa: F841  # read by Sentry, not by us
            try:
                inner()
            except KeyError as err:
                raise RuntimeError from err

        try:
            outer()
        except RuntimeError:
            event, _ = event_from_exception(
                sys.exc_info(), client_options=SENTRY_DEFAULT_OPTIONS
            )
        else:
            self.fail("outer() didn't raise")

        scrub_sensitive_data(cast("dict", event))

        frames = [
            frame
            for value in event["exception"]["values"]
            for frame in value["stacktrace"]["frames"]
        ]
        outer_frames = [f for f in frames if f["function"] == "outer"]
        self.assertEqual(len(outer_frames), 2)
        self.assertFalse(any("vars" in frame for frame in outer_frames))
        caller = [
            f
            for f in frames
            if f["function"] == "test_scrubs_marked_frames_in_nested_causes"
        ]
        self.assertEqual(len(caller), 1)
        self.assertIn("vars", caller[0])

    def test_scrubs_body_after_marked_view_returns(self) -> None:
        """Is a marked request's body dropped after its view returns?

        Django renders a view's TemplateResponse after the view returns, so a
        rendering error's stack has no wrapper. The middleware lets the hook
        check the mark the decorator leaves on the request instead.
        """

        @sensitive_post_parameters("new_password1")
        def marked_view(request: HttpRequest) -> HttpResponse:
            """Stand in for a view that marks its POST data."""
            return HttpResponse()

        def unmarked_view(request: HttpRequest) -> HttpResponse:
            """Stand in for a view that doesn't mark its POST data."""
            return HttpResponse()

        def capture_after(
            view: Callable[[HttpRequest], HttpResponse],
        ) -> dict:
            """Capture an event after a view returns, as a failed render would.

            The view runs through SentryRequestMiddleware.
            """
            events: list[dict] = []

            def get_response(request: HttpRequest) -> HttpResponse:
                """Call the view, then capture an event."""
                response = view(request)
                events.append(
                    scrub_sensitive_data(self.event("exception", []))
                )
                return response

            request = RequestFactory().post("/", {"new_password1": "x"})
            SentryRequestMiddleware(get_response)(request)
            return events[0]

        with self.subTest("marked view"):
            event = capture_after(marked_view)
            self.assertEqual(event["request"]["data"], "[Filtered]")

        with self.subTest("unmarked view"):
            event = capture_after(unmarked_view)
            self.assertEqual(
                event["request"]["data"], {"password1": "hunter2"}
            )

        with self.subTest("after the request"):
            capture_after(marked_view)
            event = scrub_sensitive_data(self.event("exception", []))
            self.assertEqual(
                event["request"]["data"], {"password1": "hunter2"}
            )

    def test_scrubs_body_when_rate_limiter_fails(self) -> None:
        """Is the body dropped if the rate limiter fails before the view runs?

        A limiter outside @sensitive_post_parameters fails before the request
        is marked, as when Redis is down, so the mark has to go first.
        """
        for name in (
            "register",
            "password_change",
            "reset_api_token",
            "delete_account",
            "take_out",
        ):
            with self.subTest(name):
                events: list[dict] = []

                def fail(*args: Any, **kwargs: Any) -> None:
                    """Capture an event from the limiter, then fail."""
                    events.append(
                        scrub_sensitive_data(self.event("exception", []))
                    )
                    raise RuntimeError("Broken")

                url = reverse(name)
                request = RequestFactory().post(url, {"password1": "hunter2"})
                request.user = User(pk=1)
                middleware = SentryRequestMiddleware(resolve(url).func)

                with (
                    patch(
                        "django_ratelimit.decorators.is_ratelimited",
                        side_effect=fail,
                    ),
                    self.assertRaisesMessage(RuntimeError, "Broken"),
                ):
                    middleware(request)

                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["request"]["data"], "[Filtered]")

    def test_scrubs_body_after_marked_view_returns_async(self) -> None:
        """Does the middleware expose the request in async mode too?

        Production serves requests through ASGI, where the middleware runs
        async.
        """

        @sensitive_post_parameters("new_password1")
        def marked_view(request: HttpRequest) -> HttpResponse:
            """Stand in for a view that marks its POST data."""
            return HttpResponse()

        events: list[dict] = []

        async def get_response(request: HttpRequest) -> HttpResponse:
            """Call the view, then capture an event, as a failed render would."""
            response = marked_view(request)
            events.append(scrub_sensitive_data(self.event("exception", [])))
            return response

        middleware = SentryRequestMiddleware(get_response)
        self.assertTrue(middleware.async_mode)

        async def handle() -> None:
            """Run a request through the middleware, then capture an event."""
            request = RequestFactory().post("/", {"new_password1": "x"})
            await cast("Awaitable[HttpResponseBase]", middleware(request))
            events.append(scrub_sensitive_data(self.event("exception", [])))

        async_to_sync(handle)()

        during, after = events
        self.assertEqual(during["request"]["data"], "[Filtered]")
        self.assertEqual(after["request"]["data"], {"password1": "hunter2"})

    def test_leaves_unmarked_code_alone(self) -> None:
        """Do events from code without the decorators keep their data?"""
        frames = [
            self.frame("cl.users.views", "view_api"),
            self.frame("cl.search.models", "save"),
        ]
        event = self.event("exception", frames)

        scrub_sensitive_data(event)

        self.assertTrue(all("vars" in frame for frame in frames))
        self.assertEqual(event["request"]["data"], {"password1": "hunter2"})


class SentryUrlSecretsTest(SimpleTestCase):
    """Tests for hiding the secrets in a request's URL from Sentry events."""

    KEY = "0123456789abcdef0123456789abcdef01234567"
    # Not spelled out, because Sentry sends lines of this file with the event.
    TOKEN = "cz1abc-" + "0123456789abcdef" * 2
    RATELIMITER = "django_ratelimit.decorators.is_ratelimited"

    def setUp(self) -> None:
        """Make the URLs that carry a secret."""
        self.key_url = reverse("email_confirm", args=[self.KEY])
        self.token_url = reverse(
            "confirm_password", kwargs={"uidb64": "MQ", "token": self.TOKEN}
        )

    @staticmethod
    def fail_request(*args: Any, **kwargs: Any) -> None:
        """Stand in for code that fails while handling a request."""
        raise RuntimeError("Broken")

    def capture(self, broken: str, url: str, **headers: str) -> dict:
        """Request a URL with some code broken, and return the Sentry event.

        Runs the whole middleware stack. Sentry's WSGI middleware adds the
        request's URL and headers to the event, as it does in production.
        Its Django integration would patch Django for the rest of the test
        run, so a signal receiver captures the error instead.

        Args:
            broken: The dotted path of the code to break
            url: The path to request
            headers: The request's headers
        """
        transport = MemoryTransport()
        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            transport=transport,
            before_send=before_send,
            attach_stacktrace=True,
            default_integrations=False,
        )

        def capture_exception(**kwargs: Any) -> None:
            """Send the error being handled to Sentry."""
            sentry_sdk.capture_exception()

        got_request_exception.connect(capture_exception)
        self.addCleanup(got_request_exception.disconnect, capture_exception)
        environ = RequestFactory(headers=headers).get(url).environ
        app = SentryWsgiMiddleware(WSGIHandler())
        with (
            sentry_sdk.new_scope() as scope,
            # The real limiter would block repeated test runs.
            patch(self.RATELIMITER, return_value=False),
            patch(broken, self.fail_request),
        ):
            scope.set_client(client)
            list(app(environ, lambda *args: None))
        client.close()
        got_request_exception.disconnect(capture_exception)

        self.assertEqual(len(transport.events), 1)
        return transport.events[0]

    def test_hides_url_secrets_from_the_whole_event(self) -> None:
        """Is the secret in a URL gone from everywhere in the event?

        The errors come from the view, from the rate limiter around it, and
        from a middleware that runs before Django resolves the URL.
        """
        view = "cl.users.views.UserProfile.objects.filter"
        middleware = (
            "django.middleware.common.CommonMiddleware.process_request"
        )
        for broken, url, secret in (
            (view, self.key_url, self.KEY),
            (self.RATELIMITER, self.key_url, self.KEY),
            (middleware, self.key_url, self.KEY),
            (middleware, self.token_url, self.TOKEN),
        ):
            with self.subTest(broken=broken, url=url):
                event = self.capture(
                    broken, url, referer=f"http://testserver{url}"
                )

                self.assertNotIn(secret, json.dumps(event))
                self.assertIn("[Filtered]", event["request"]["url"])
                self.assertIn(
                    "[Filtered]", event["request"]["headers"]["Referer"]
                )
                self.assertEqual(
                    event["exception"]["values"][-1]["value"], "Broken"
                )

    def test_hides_secrets_in_the_referrer(self) -> None:
        """Is the key gone when it's only in the URL the user came from?"""
        event = self.capture(
            "django.middleware.common.CommonMiddleware.process_request",
            reverse("sign-in"),
            referer=f"http://testserver{self.key_url}",
        )

        self.assertNotIn(self.KEY, json.dumps(event))
        self.assertIn(reverse("sign-in"), event["request"]["url"])

    def test_hides_reset_token_kept_in_the_session(self) -> None:
        """Is the token gone once Django moved it out of the URL?"""
        view = "django.contrib.auth.views.PasswordResetConfirmView"
        url = reverse(
            "confirm_password",
            kwargs={"uidb64": "MQ", "token": "set-password"},
        )
        with (
            patch(f"{view}.get_user", return_value=User()),
            patch.object(SessionBase, "get", return_value=self.TOKEN),
        ):
            event = self.capture(f"{view}.token_generator.check_token", url)

        self.assertNotIn(self.TOKEN, json.dumps(event))
        frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
        self.assertIn("dispatch", [frame["function"] for frame in frames])

    def test_hides_reset_link_when_its_email_fails(self) -> None:
        """Is the reset token gone when sending the reset email fails?

        Django catches the error and logs it, so it reaches Sentry through
        the logging integration, from a frame that holds the email's context
        and body.
        """
        transport = MemoryTransport()
        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            transport=transport,
            before_send=before_send,
            default_integrations=False,
            integrations=[LoggingIntegration()],
        )
        # The test runner disables logging unless asked not to.
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)

        user = User(pk=1, email="reset@example.com")
        url = reverse("password_reset")
        request = RequestFactory().post(url, {"email": user.email})
        # What Django's test client does, so the view skips the CSRF check.
        setattr(request, "_dont_enforce_csrf_checks", True)
        form = "cl.users.forms.CustomPasswordResetForm"
        with (
            patch(f"{form}.accounts_at_address", return_value=[user]),
            patch(
                f"{form}.confirmed_accounts_at_address", return_value=[user]
            ),
            patch(
                "django.contrib.auth.forms.get_current_site",
                side_effect=RequestSite,
            ),
            patch.object(
                default_token_generator, "make_token", return_value=self.TOKEN
            ),
            patch(
                "django.contrib.auth.forms.EmailMultiAlternatives.send",
                self.fail_request,
            ),
            sentry_sdk.new_scope() as scope,
            self.assertLogs("django.contrib.auth", "ERROR"),
        ):
            scope.set_client(client)
            response = resolve(url).func(request)
        client.close()

        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        self.assertNotIn(self.TOKEN, json.dumps(event))
        frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
        self.assertEqual(frames[0]["function"], "send_mail")

    def test_hides_activation_key_when_signup_email_fails(self) -> None:
        """Is the activation key gone when the new account email fails?

        The task raises, and the frame of Django's send_mail holds the email
        body with the key in it.
        """
        transport = MemoryTransport()
        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            transport=transport,
            before_send=before_send,
            default_integrations=False,
        )
        user = User(pk=1, username="new", email="new@example.com")
        # Not spelled out or kept in a variable, because Sentry sends this
        # frame's source lines and variables with the event.
        profile = UserProfile(user=user, activation_key="4c56" * 10)
        users = MagicMock()
        users.select_related.return_value.first.return_value = user
        with (
            patch("cl.users.tasks.User.objects.filter", return_value=users),
            patch("django.core.mail.EmailMessage.send", self.fail_request),
            sentry_sdk.new_scope() as scope,
        ):
            scope.set_client(client)
            try:
                send_new_account_emails(user.pk)
            except RuntimeError:
                sentry_sdk.capture_exception()
        client.close()

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        self.assertNotIn(profile.activation_key, json.dumps(event))
        frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
        self.assertIn("send_mail", [frame["function"] for frame in frames])

    def test_hides_activation_key_when_reminder_email_fails(self) -> None:
        """Is the new activation key gone when the reminder email fails?

        The command saves the new key before sending it, and the frame of
        Django's send_mail holds the email body with the key in it.
        """
        transport = MemoryTransport()
        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            transport=transport,
            before_send=before_send,
            default_integrations=False,
        )
        user = User(pk=1, username="late", email="late@example.com")
        command = "cl.users.management.commands.cl_account_management"
        with (
            patch(
                f"{command}.UserProfile.objects.filter",
                return_value=[UserProfile(user=user)],
            ),
            patch.object(UserProfile, "save"),
            patch(f"{command}.Site.objects.get_current"),
            # Not spelled out, because Sentry sends this frame's source lines
            # with the event.
            patch(
                f"{command}.generate_activation_key", return_value="5d" * 20
            ),
            patch("django.core.mail.EmailMessage.send", self.fail_request),
            sentry_sdk.new_scope() as scope,
        ):
            scope.set_client(client)
            try:
                call_command("cl_account_management", notify=True)
            except RuntimeError:
                sentry_sdk.capture_exception()
        client.close()

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        self.assertNotIn("5d" * 20, json.dumps(event))
        frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
        self.assertIn("send_mail", [frame["function"] for frame in frames])

    def test_hides_new_password_when_changing_it_fails(self) -> None:
        """Is the new password gone when saving it fails?

        The error comes from hashing it, below a frame that holds it in plain
        text.
        """
        transport = MemoryTransport()
        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            transport=transport,
            before_send=before_send,
            default_integrations=False,
        )
        # Not spelled out, because Sentry sends this frame's source lines with
        # the event.
        old, new = "old-" + "Pa55word", "new-" + "Pa55word-K9x"
        user = User(pk=1, username="changer")
        user.set_password(old)
        url = reverse("password_change")
        request = RequestFactory().post(
            url,
            {"old_password": old, "new_password1": new, "new_password2": new},
        )
        request.user = user
        # What Django's test client does, so the view skips the CSRF check.
        setattr(request, "_dont_enforce_csrf_checks", True)
        # The test's own frame calls the marked view, so it keeps its
        # variables. Drop the passwords before the event is captured.
        del old, new
        with (
            # The real limiter would block repeated test runs.
            patch(self.RATELIMITER, return_value=False),
            patch(
                "django.contrib.auth.base_user.make_password",
                self.fail_request,
            ),
            sentry_sdk.new_scope() as scope,
        ):
            scope.set_client(client)
            try:
                resolve(url).func(request)
            except RuntimeError:
                sentry_sdk.capture_exception()
        client.close()

        self.assertEqual(len(transport.events), 1)
        event = json.dumps(transport.events[0])
        self.assertNotIn("new-" + "Pa55word-K9x", event)
        self.assertIn("set_password", event)

    def redact(self, path: str, **headers: str) -> dict:
        """Run an event that repeats a path through the redaction.

        Args:
            path: The path of the current request
            headers: The current request's headers

        Returns:
            The event
        """
        request = RequestFactory(headers=headers).get("/")
        request.path_info = path
        token = sentry_request.set(request)
        self.addCleanup(sentry_request.reset, token)
        return redact_url_secrets({"a": {path: [path, 1, None]}})

    def test_redacts_keys_and_nested_values(self) -> None:
        """Is a secret redacted in dict keys and in nested lists?"""
        redacted = self.key_url.replace(self.KEY, "[Filtered]")

        self.assertEqual(
            self.redact(self.key_url),
            {"a": {redacted: [redacted, 1, None]}},
        )

    def test_leaves_other_data_alone(self) -> None:
        """Do events without a known secret stay the same?"""
        for name, path, headers in (
            ("another URL", reverse("sign-in"), {}),
            ("unknown URL", "/no/such/page/", {}),
            ("short made-up token", "/confirm-password/MQ/e/", {}),
            ("invalid referrer", reverse("sign-in"), {"referer": "http://["}),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self.redact(path, **headers),
                    {"a": {path: [path, 1, None]}},
                )

    def test_skips_paths_too_long_to_hold_a_secret(self) -> None:
        """Are long paths, as in a made-up Referer, left unresolved?"""
        path = reverse("sign-in")
        with patch("cl.lib.sentry.resolve", wraps=resolve) as mock_resolve:
            self.redact(path, referer="http://testserver/c/" + "/" * 1000)

        mock_resolve.assert_called_once_with(path)

    def test_keeps_event_when_urls_cannot_be_resolved(self) -> None:
        """Does a broken URLconf still let the error reach Sentry?"""
        with patch(
            "cl.lib.sentry.resolve", side_effect=ImportError
        ) as mock_resolve:
            event = self.redact(self.key_url)

        mock_resolve.assert_called()
        self.assertIn("a", event)

    def test_does_nothing_outside_of_a_request(self) -> None:
        """Do errors outside of a request, as in Celery, keep their data?"""
        event = {"message": self.key_url}

        self.assertEqual(redact_url_secrets(event), {"message": self.key_url})


class TestReadIdsFile(SimpleTestCase):
    """Test reading the IDs files that management commands take."""

    def write_ids_file(self, content: str) -> str:
        """Write an IDs file that is removed after the test.

        Returns:
            The path of the file.
        """
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as ids_file:
            ids_file.write(content)
        self.addCleanup(Path(ids_file.name).unlink)
        return ids_file.name

    def test_reads_ids_sorted_and_without_duplicates(self) -> None:
        """Are the IDs sorted, deduplicated and free of blank lines?"""
        path = self.write_ids_file("30\n4\n\n 30 \n100\n")

        self.assertEqual(read_ids_file(path), [4, 30, 100])

    def test_refuses_invalid_files(self) -> None:
        """Is a missing file, or a line that isn't an ID, an error?"""
        test_cases = {
            "missing file": "/nonexistent/ids.txt",
            "text line": self.write_ids_file("1\nid\n3\n"),
            "negative number": self.write_ids_file("1\n-2\n"),
            "CSV row": self.write_ids_file("1,2\n"),
        }
        for name, path in test_cases.items():
            with self.subTest(name), self.assertRaises(CommandError):
                read_ids_file(path)
