import re
from datetime import date
from http import HTTPStatus
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from waffle.testutils import override_flag

from cl.api.utils import LoggingMixin
from cl.people_db.factories import PersonFactory
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    TrialCourtDataFactory,
)
from cl.search.models import Court, TrialCourtData
from cl.tests.cases import TestCase
from cl.users.factories import UserFactory

BASENAME = "trialcourtdata"
PREFIX = "trial-court-data"
FLAG = "trial-court-data-api"

# The keys of a serialized trial court data record.
TRIAL_COURT_DATA_KEYS = {
    "resource_uri",
    "id",
    "date_created",
    "date_modified",
    "docket",
    "docket_number_trial",
    "docket_number_raw_trial",
    "judge_str",
    "judge",
    "reporter",
    "date_filed",
    "court_name",
    "court",
    "punishment",
    "county",
}

# The tables the endpoint links to, which listing records shouldn't read.
LINKED_TABLES = ('"search_docket"', '"search_court"', '"people_db_person"')


class TrialCourtDataAPITestCase(TestCase):
    """Shared trial court data for the API tests, with the endpoint's flag on.

    The flag is enabled in setUp, so subclasses that override setUp must
    call super().setUp().

    There are three records: two with their court and judge in
    CourtListener, and one without either.
    """

    def setUp(self) -> None:
        """Turn on the endpoint's flag in a waffle cache of this test's own.

        Tests run in parallel and share the cache, so a common prefix would
        let a test that turns the flag off leak its cached value into others.
        The flag is set here rather than with a decorator because async tests
        can't write it to the database.
        """
        super().setUp()
        self.enterContext(override_settings(WAFFLE_CACHE_PREFIX=self.id()))
        self.enterContext(override_flag(FLAG, active=True))

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the users, courts, dockets and records shared by tests."""
        cls.user = UserFactory()
        cls.superuser = UserFactory(is_staff=True, is_superuser=True)
        supreme_court = CourtFactory(jurisdiction=Court.STATE_SUPREME)
        cls.trial_court = CourtFactory(jurisdiction=Court.STATE_TRIAL)
        cls.trial_court_2 = CourtFactory(jurisdiction=Court.STATE_TRIAL)
        cls.judge = PersonFactory()
        cls.judge_2 = PersonFactory()
        cls.docket = DocketFactory(court=supreme_court)
        cls.docket_2 = DocketFactory(court=supreme_court)
        cls.docket_3 = DocketFactory(court=supreme_court)

        # date_filed and county are set so that sorting on either one, in
        # either direction, gives a different order than -id.
        cls.full = TrialCourtDataFactory(
            docket=cls.docket,
            docket_number_trial="2023-CR-0001",
            docket_number_raw_trial="No. 2023-CR-0001",
            judge_str="Jane Smith",
            judge=cls.judge,
            reporter="John Doe",
            date_filed=date(2023, 6, 1),
            court_name="187th District Court",
            court=cls.trial_court,
            punishment="10 years",
            county="Bexar",
        )
        cls.no_court_or_judge = TrialCourtDataFactory(
            docket=cls.docket_2,
            docket_number_trial="2021-CR-0002",
            judge_str="Ana Torres",
            judge=None,
            date_filed=None,
            court_name="County Court at Law No. 1",
            court=None,
            punishment="",
            county="Travis",
        )
        cls.other = TrialCourtDataFactory(
            docket=cls.docket_3,
            judge=cls.judge_2,
            date_filed=date(2022, 1, 1),
            court=cls.trial_court_2,
            county="Harris",
        )

    @staticmethod
    def list_path() -> str:
        """Return the v4 list URL of the endpoint."""
        return reverse(f"{BASENAME}-list", kwargs={"version": "v4"})

    @staticmethod
    def detail_path(pk: int) -> str:
        """Return the v4 detail URL of a trial court data record."""
        return reverse(
            f"{BASENAME}-detail", kwargs={"version": "v4", "pk": pk}
        )


class TrialCourtDataAPIRoutingTest(TrialCourtDataAPITestCase):
    """The trial court data endpoint exists in v4 only."""

    async def test_endpoint_is_absent_from_v3(self) -> None:
        """Is the endpoint missing from v3, both as a route and a URL?"""
        with self.assertRaises(NoReverseMatch):
            reverse(f"{BASENAME}-list", kwargs={"version": "v3"})
        await self.async_client.aforce_login(self.user)
        r = await self.async_client.get(
            self.list_path().replace("/v4/", "/v3/")
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)


class TrialCourtDataAPIFlagTest(TrialCourtDataAPITestCase):
    """The endpoint stays hidden until its flag is on."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.client.force_login(self.user)

    def get_root_prefixes(self) -> set[str]:
        """Return the route prefixes the v4 API root lists."""
        r = self.client.get(reverse("api-root", kwargs={"version": "v4"}))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return set(r.json())

    def test_endpoint_is_hidden_when_flag_is_off(self) -> None:
        """Does the endpoint 404 and drop out of the API root?"""
        with override_flag(FLAG, active=False):
            for path in (self.list_path(), self.detail_path(self.full.pk)):
                with self.subTest(path=path):
                    r = self.client.get(path)
                    self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)
            root_prefixes = self.get_root_prefixes()
        self.assertNotIn(PREFIX, root_prefixes)
        # Unflagged routes are still listed.
        self.assertIn("dockets", root_prefixes)

    def test_anonymous_users_get_404_when_flag_is_off(self) -> None:
        """Does the flag hide the endpoint before asking for credentials?"""
        self.client.logout()
        with override_flag(FLAG, active=False):
            r = self.client.get(self.list_path())
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_endpoint_is_listed_when_flag_is_on(self) -> None:
        """Does the API root list the endpoint once the flag is on?"""
        self.assertIn(PREFIX, self.get_root_prefixes())


class TrialCourtDataAPIPermissionTest(TrialCourtDataAPITestCase):
    """The endpoint requires an account and is read only."""

    async def test_anonymous_users_are_rejected(self) -> None:
        """Do anonymous requests get a 401?"""
        r = await self.async_client.get(self.list_path())
        self.assertEqual(r.status_code, HTTPStatus.UNAUTHORIZED)

    async def test_write_methods_are_rejected(self) -> None:
        """Are writes refused, even for superusers?

        Plain users fail the model permission check first (403); superusers
        pass it and then hit the read-only viewset (405).
        """
        count_before = await TrialCourtData.objects.acount()
        requests = [
            ("post", self.list_path()),
            ("put", self.detail_path(self.full.pk)),
            ("patch", self.detail_path(self.full.pk)),
            ("delete", self.detail_path(self.full.pk)),
        ]
        for user, expected in (
            (self.user, HTTPStatus.FORBIDDEN),
            (self.superuser, HTTPStatus.METHOD_NOT_ALLOWED),
        ):
            await self.async_client.aforce_login(user)
            for method, path in requests:
                with self.subTest(user=user.username, method=method):
                    r = await getattr(self.async_client, method)(path)
                    self.assertEqual(r.status_code, expected)
        self.assertEqual(await TrialCourtData.objects.acount(), count_before)


class TrialCourtDataAPISerializationTest(TrialCourtDataAPITestCase):
    """The endpoint returns the record's fields and links."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.async_client.force_login(self.user)

    @staticmethod
    def absolute_url(basename: str, pk: int | str) -> str:
        """Return the absolute v4 detail URL of an object in another endpoint."""
        path = reverse(
            f"{basename}-detail", kwargs={"version": "v4", "pk": pk}
        )
        return f"http://testserver{path}"

    async def test_full_record(self) -> None:
        """Does a record return all its fields, linking its docket, court and judge?"""
        r = await self.async_client.get(self.detail_path(self.full.pk))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = r.json()
        self.assertEqual(set(data), TRIAL_COURT_DATA_KEYS)
        expected = {
            "resource_uri": self.absolute_url(BASENAME, self.full.pk),
            "id": self.full.pk,
            "docket": self.absolute_url("docket", self.docket.pk),
            "docket_number_trial": "2023-CR-0001",
            "docket_number_raw_trial": "No. 2023-CR-0001",
            "judge_str": "Jane Smith",
            "judge": self.absolute_url("person", self.judge.pk),
            "reporter": "John Doe",
            "date_filed": "2023-06-01",
            "court_name": "187th District Court",
            "court": self.absolute_url("court", self.trial_court.pk),
            "punishment": "10 years",
            "county": "Bexar",
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(data[key], value)

    async def test_record_without_court_or_judge(self) -> None:
        """Are missing values null while the names from the source remain?"""
        r = await self.async_client.get(
            self.detail_path(self.no_court_or_judge.pk)
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = r.json()
        self.assertEqual(set(data), TRIAL_COURT_DATA_KEYS)
        expected = {
            "court": None,
            "judge": None,
            "date_filed": None,
            "court_name": "County Court at Law No. 1",
            "judge_str": "Ana Torres",
            "punishment": "",
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(data[key], value)


class TrialCourtDataAPIFilterTest(TrialCourtDataAPITestCase):
    """The endpoint filters and sorts on its indexed columns only."""

    async def test_filters(self) -> None:
        """Can records be filtered by id, dates, docket, court and judge?"""
        await self.async_client.aforce_login(self.user)
        full, missing, other = (
            self.full.pk,
            self.no_court_or_judge.pk,
            self.other.pk,
        )
        cases: list[tuple[dict[str, int | str], set[int]]] = [
            ({"id": full}, {full}),
            ({"id__gt": full}, {missing, other}),
            ({"date_created__year": 1990}, set()),
            ({"date_created__gte": "1990-01-01"}, {full, missing, other}),
            ({"date_modified__lt": "1990-01-01"}, set()),
            ({"docket": self.docket.pk}, {full}),
            ({"docket__id": self.docket_2.pk}, {missing}),
            (
                {"docket__id__in": f"{self.docket.pk},{self.docket_3.pk}"},
                {full, other},
            ),
            ({"court": self.trial_court.pk}, {full}),
            ({"court__id": self.trial_court_2.pk}, {other}),
            (
                {
                    "court__id__in": (
                        f"{self.trial_court.pk},{self.trial_court_2.pk}"
                    )
                },
                {full, other},
            ),
            ({"court__isnull": "true"}, {missing}),
            ({"court__isnull": "false"}, {full, other}),
            ({"judge": self.judge.pk}, {full}),
            ({"judge__id": self.judge_2.pk}, {other}),
            (
                {"judge__id__in": f"{self.judge.pk},{self.judge_2.pk}"},
                {full, other},
            ),
            ({"judge__isnull": "true"}, {missing}),
            ({"judge__isnull": "false"}, {full, other}),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                r = await self.async_client.get(self.list_path(), params)
                self.assertEqual(r.status_code, HTTPStatus.OK, r.json())
                self.assertEqual(
                    {record["id"] for record in r.json()["results"]}, expected
                )

    async def test_invalid_filter_values_are_rejected(self) -> None:
        """Do bad filter values return a 400 naming the parameter?"""
        await self.async_client.aforce_login(self.user)
        cases = [
            ("id", "abc"),
            ("docket", "999999999"),
            ("court", "nonexistent"),
            ("judge", "999999999"),
            ("judge__id", "abc"),
        ]
        for param, value in cases:
            with self.subTest(param=param, value=value):
                r = await self.async_client.get(
                    self.list_path(), {param: value}
                )
                self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
                self.assertIn(param, r.json())

    async def test_unindexed_filters_are_rejected(self) -> None:
        """Do filters on unindexed columns return a 400?

        They would scan the whole table, so the endpoint doesn't offer them
        until those columns get an index.
        """
        await self.async_client.aforce_login(self.user)
        for param in (
            "date_filed",
            "date_filed__gte",
            "docket_number_trial",
            "docket_number_raw_trial",
            "judge_str",
            "reporter",
            "court_name",
            "punishment",
            "county",
        ):
            with self.subTest(param=param):
                r = await self.async_client.get(self.list_path(), {param: "1"})
                self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
                self.assertEqual(r.json()["unknown_params"], [param])

    async def test_unindexed_sort_keys_are_ignored(self) -> None:
        """Are sort keys without an index ignored, keeping the -id order?

        Each key here would change the order if it were honored.
        """
        await self.async_client.aforce_login(self.user)
        expected = [self.other.pk, self.no_court_or_judge.pk, self.full.pk]
        for order_by in ("date_filed", "-date_filed", "county", "-county"):
            with self.subTest(order_by=order_by):
                r = await self.async_client.get(
                    self.list_path(), {"order_by": order_by}
                )
                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(
                    [record["id"] for record in r.json()["results"]],
                    expected,
                )


class TrialCourtDataAPIDynamicFieldsTest(TrialCourtDataAPITestCase):
    """The fields and omit params trim the response."""

    async def test_fields_and_omit(self) -> None:
        """Do fields and omit return only the requested keys?"""
        await self.async_client.aforce_login(self.user)
        cases = [
            ({"fields": "id,county"}, {"id", "county"}),
            (
                {"omit": "punishment,judge"},
                TRIAL_COURT_DATA_KEYS - {"punishment", "judge"},
            ),
        ]
        for params, expected_keys in cases:
            with self.subTest(params=params):
                r = await self.async_client.get(
                    self.detail_path(self.full.pk), params
                )
                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(set(r.json()), expected_keys)


class TrialCourtDataAPIRelatedFilterTest(TrialCourtDataAPITestCase):
    """Related filters read only the ids of the objects they look up."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.client.force_login(self.user)

    def test_related_filter_lookups_read_only_ids(self) -> None:
        """Do related filters look up their object by reading only its id?

        A related filter's exact value is checked by fetching that object,
        and only its pk is used afterwards.
        """
        cases = [
            ({"docket": self.docket.pk}, "search_docket"),
            ({"court": self.trial_court.pk}, "search_court"),
            ({"judge": self.judge.pk}, "people_db_person"),
        ]
        for params, table in cases:
            with self.subTest(params=params):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(self.list_path(), params)
                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(len(r.json()["results"]), 1)

                # Court ids are strings and the others are integers.
                lookups = [
                    q["sql"]
                    for q in ctx.captured_queries
                    if re.search(
                        rf""""{table}"\."id" = ('[^']+'|\d+)\)? LIMIT""",
                        q["sql"],
                    )
                ]
                self.assertEqual(len(lookups), 1, lookups)
                selected = set(
                    re.findall(
                        rf'"{table}"\."(\w+)"', lookups[0].split(" FROM ")[0]
                    )
                )
                self.assertEqual(selected, {"id"})

    def test_filters_never_leave_the_linked_objects(self) -> None:
        """Are filters that reach other fields or tables refused?

        Paths like a court's dockets or a judge's opinions would scan tables
        far bigger than this one, so none may be offered.
        """
        for param in (
            "docket__docket_number",
            "docket__court__dockets__source",
            "docket__docket_entries__entry_number",
            "court__jurisdiction",
            "court__dockets__source",
            "judge__name_last",
            "judge__positions__court",
            "judge__opinions_written__type",
        ):
            with self.subTest(param=param):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(self.list_path(), {param: 0})
                self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
                self.assertEqual(r.json()["unknown_params"], [param])
                for query in ctx.captured_queries:
                    for table in LINKED_TABLES:
                        self.assertNotIn(table, query["sql"])


class TrialCourtDataAPIPaginationTest(TrialCourtDataAPITestCase):
    """Cursor links walk through every record."""

    def test_cursor_links_cover_every_record(self) -> None:
        """Do the next and previous links go through all pages and back?"""
        self.client.force_login(self.user)
        # Enough records for a second page of the default size, 20.
        TrialCourtDataFactory.create_batch(20)
        # The filter keeps NoFilterCacheListMixin from serving a cached
        # response.
        first = self.client.get(self.list_path(), {"id__gt": 0}).json()
        self.assertEqual(len(first["results"]), 20)
        self.assertIsNone(first["previous"])

        second = self.client.get(first["next"]).json()
        self.assertIsNone(second["next"])
        ids = [r["id"] for r in first["results"] + second["results"]]
        self.assertEqual(
            ids,
            list(
                TrialCourtData.objects.order_by("-id").values_list(
                    "id", flat=True
                )
            ),
        )

        back = self.client.get(second["previous"]).json()
        self.assertEqual(
            [r["id"] for r in back["results"]],
            [r["id"] for r in first["results"]],
        )


# The usage stats write milestone events when their request counters reach
# certain values. Those counters live in Redis and other tests reset them, so
# the events are turned off to keep them from adding queries at random.
@mock.patch.object(LoggingMixin, "_handle_events")
@mock.patch(
    "cl.api.utils.get_logging_prefix",
    return_value="api:test_counts",
)
class TrialCourtDataAPIQueryCountTest(TrialCourtDataAPITestCase):
    """Listing records runs a fixed number of queries and no joins."""

    def capture_list_queries(self, params: dict[str, str]) -> list[str]:
        """Return the SQL of the queries a filtered list request runs.

        The filter keeps NoFilterCacheListMixin from serving a cached
        response.
        """
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(self.list_path(), {"id__gt": 0, **params})
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return [q["sql"] for q in ctx.captured_queries]

    def test_queries_are_flat_and_read_no_linked_tables(
        self,
        mock_logging_prefix: mock.MagicMock,
        mock_handle_events: mock.MagicMock,
    ) -> None:
        """Does adding records add no queries, and are no links fetched?

        The links are built from the record's own columns, so the tables
        they point to shouldn't be read at all, whatever fields are asked
        for.
        """
        for params in (
            {},
            {"fields": "docket,court,judge"},
            {"omit": "punishment,court"},
        ):
            with self.subTest(params=params):
                # Warm up process-level caches that other tests may have
                # cleared, so the first measurement doesn't count one-time
                # lookups.
                self.capture_list_queries(params)
                before = len(self.capture_list_queries(params))
                # Each record gets its own docket, court and judge, so
                # fetching them per row would show up as extra queries.
                TrialCourtDataFactory.create_batch(3)
                queries = self.capture_list_queries(params)
                self.assertEqual(len(queries), before)
                for sql in queries:
                    for table in LINKED_TABLES:
                        self.assertNotIn(table, sql)

    def test_omitted_columns_are_not_read(
        self,
        mock_logging_prefix: mock.MagicMock,
        mock_handle_events: mock.MagicMock,
    ) -> None:
        """Are columns left out by fields and omit not read either?"""
        for params in ({"fields": "id,county"}, {"omit": "punishment"}):
            with self.subTest(params=params):
                queries = [
                    sql
                    for sql in self.capture_list_queries(params)
                    if 'FROM "search_trialcourtdata"' in sql
                ]
                self.assertEqual(len(queries), 1, queries)
                self.assertIn('"county"', queries[0])
                self.assertNotIn('"punishment"', queries[0])
