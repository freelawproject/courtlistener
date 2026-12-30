import re
from datetime import UTC, datetime
from http import HTTPStatus
from unittest import mock

from asgiref.sync import sync_to_async
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils.timezone import localtime
from waffle.testutils import override_flag

from cl.api.utils import LoggingMixin
from cl.people_db.models import Party
from cl.search.factories import CourtFactory, DocketFactory
from cl.search.models import Docket, FloridaDocketEntry, FloridaDocument
from cl.search.state.florida.factories import (
    FloridaDocketEntryFactory,
    FloridaDocumentFactory,
)
from cl.tests.cases import TestCase
from cl.users.factories import UserFactory

BASENAMES = ["floridadocketentry", "floridadocument"]
PREFIXES = ["florida-docket-entries", "florida-documents"]

# The keys of a serialized Florida docket entry.
ENTRY_KEYS = {
    "resource_uri",
    "id",
    "docket",
    "florida_documents",
    "date_created",
    "date_modified",
    "date_filed",
    "date_submitted",
    "entry_type",
    "entry_type_raw",
    "entry_name",
    "description",
    "submitted_by",
    "submitted_by_name",
    "status",
    "docket_entry_uuid",
}

# The keys of a serialized Florida document, without its docket_entry link.
DOCUMENT_KEYS = {
    "resource_uri",
    "id",
    "absolute_url",
    "is_available",
    "date_created",
    "date_modified",
    "sha1",
    "page_count",
    "file_size",
    "filepath_local",
    "filepath_ia",
    "ia_upload_failure_count",
    "thumbnail",
    "thumbnail_status",
    "plain_text",
    "ocr_status",
    "url",
    "processing_error",
    "content_type",
    "document_name",
    "document_type",
    "link_uuid",
}

# The keys of a Florida document on list pages and nested in its entry, which
# leave out plain_text.
LISTED_DOCUMENT_KEYS = DOCUMENT_KEYS - {"plain_text"}


class FloridaAPITestCase(TestCase):
    """Shared Florida data for the API tests, with the endpoints' flag on.

    The flag is enabled in setUp, so subclasses that override setUp must
    call super().setUp().
    """

    def setUp(self) -> None:
        """Turn on the endpoints' flag in a waffle cache of this test's own.

        Tests run in parallel and share the cache, so a common prefix would
        let a test that turns the flag off leak its cached value into others.
        The flag is set here rather than with a decorator because async tests
        can't write it to the database.
        """
        super().setUp()
        self.enterContext(override_settings(WAFFLE_CACHE_PREFIX=self.id()))
        self.enterContext(override_flag("florida-api", active=True))

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the users, dockets, entries and documents shared by tests.

        The entry's first document gets its file after the second document is
        created, as downloads do in production. That moves its row past the
        second one's, so tests can tell id order apart from storage order.
        """
        cls.user = UserFactory()
        cls.superuser = UserFactory(is_staff=True, is_superuser=True)
        cls.court = CourtFactory(id="fla", jurisdiction="S")
        cls.docket = DocketFactory(court=cls.court, source=Docket.SCRAPER)
        cls.docket_2 = DocketFactory(court=cls.court, source=Docket.SCRAPER)
        cls.entry = cls.make_entry(
            cls.docket, datetime(2025, 1, 10, tzinfo=UTC)
        )
        cls.entry_no_docs = cls.make_entry(
            cls.docket, datetime(2025, 2, 20, tzinfo=UTC)
        )
        cls.entry_other_docket = cls.make_entry(
            cls.docket_2, datetime(2025, 1, 5, tzinfo=UTC)
        )
        cls.document = FloridaDocumentFactory(
            docket_entry=cls.entry, sha1="a" * 40
        )
        cls.document_no_file = FloridaDocumentFactory(docket_entry=cls.entry)
        cls.document.filepath_local = "recap/gov.uscourts.fla.1/brief.pdf"
        cls.document.save()
        cls.document_other_docket = FloridaDocumentFactory(
            docket_entry=cls.entry_other_docket
        )

    @staticmethod
    def make_entry(
        docket: Docket, filed: datetime | None = None
    ) -> FloridaDocketEntry:
        """Return a new entry submitted by a party of its own.

        The party is made directly because PartyFactory also makes an
        attorney organization, whose blank lookup_key must be unique, so it
        can't be used twice.
        """
        return FloridaDocketEntryFactory(
            docket=docket,
            date_filed=filed,
            date_submitted=filed,
            submitted_by=Party.objects.create(name=f"Party of {docket.pk}"),
        )

    @staticmethod
    def list_path(basename: str) -> str:
        """Return the v4 list URL for an endpoint basename."""
        return reverse(f"{basename}-list", kwargs={"version": "v4"})

    @staticmethod
    def detail_path(basename: str, pk: int) -> str:
        """Return the v4 detail URL for an endpoint basename and pk."""
        return reverse(
            f"{basename}-detail", kwargs={"version": "v4", "pk": pk}
        )

    @staticmethod
    def document_url(document: FloridaDocument, docket: Docket) -> str:
        """Return the URL of a Florida document's page."""
        return reverse(
            "view_recap_document",
            kwargs={
                "docket_id": docket.pk,
                "doc_num": str(document.link_uuid),
                "slug": docket.slug,
            },
        )


class FloridaAPIRoutingTest(FloridaAPITestCase):
    """The Florida endpoints exist in v4 only."""

    async def test_endpoints_are_absent_from_v3(self) -> None:
        """Are the endpoints missing from v3, both as routes and URLs?"""
        for basename in BASENAMES:
            with self.subTest(basename=basename):
                with self.assertRaises(NoReverseMatch):
                    reverse(f"{basename}-list", kwargs={"version": "v3"})
                path = self.list_path(basename).replace("/v4/", "/v3/")
                r = await self.async_client.get(path)
                self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)


class FloridaAPIFlagTest(FloridaAPITestCase):
    """The Florida endpoints stay hidden until the florida-api flag is on."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.client.force_login(self.user)

    def get_root_prefixes(self) -> set[str]:
        """Return the route prefixes the v4 API root lists."""
        r = self.client.get(reverse("api-root", kwargs={"version": "v4"}))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return set(r.json())

    def test_endpoints_are_hidden_when_flag_is_off(self) -> None:
        """Do the endpoints 404 and drop out of the API root?"""
        detail_pks = {
            "floridadocketentry": self.entry.pk,
            "floridadocument": self.document.pk,
        }
        with override_flag("florida-api", active=False):
            for basename in BASENAMES:
                with self.subTest(basename=basename):
                    r = self.client.get(self.list_path(basename))
                    self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)
                    r = self.client.get(
                        self.detail_path(basename, detail_pks[basename])
                    )
                    self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)
            root_prefixes = self.get_root_prefixes()
        self.assertTrue(root_prefixes.isdisjoint(PREFIXES), root_prefixes)
        # Unflagged routes are still listed.
        self.assertIn("dockets", root_prefixes)

    def test_anonymous_users_get_404_when_flag_is_off(self) -> None:
        """Does the flag hide the endpoints before asking for credentials?"""
        self.client.logout()
        with override_flag("florida-api", active=False):
            for basename in BASENAMES:
                with self.subTest(basename=basename):
                    r = self.client.get(self.list_path(basename))
                    self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

    def test_endpoints_are_listed_when_flag_is_on(self) -> None:
        """Does the API root list the endpoints once the flag is on?"""
        root_prefixes = self.get_root_prefixes()
        self.assertTrue(set(PREFIXES) <= root_prefixes, root_prefixes)


class FloridaAPIPermissionTest(FloridaAPITestCase):
    """The Florida endpoints require an account and are read only."""

    async def test_anonymous_users_are_rejected(self) -> None:
        """Do anonymous requests get a 401?"""
        for basename in BASENAMES:
            with self.subTest(basename=basename):
                r = await self.async_client.get(self.list_path(basename))
                self.assertEqual(r.status_code, HTTPStatus.UNAUTHORIZED)

    async def test_write_methods_are_rejected(self) -> None:
        """Are writes refused, even for superusers?

        Plain users fail the model permission check first (403); superusers
        pass it and then hit the read-only viewset (405).
        """
        targets = {
            "floridadocketentry": (FloridaDocketEntry, self.entry.pk),
            "floridadocument": (FloridaDocument, self.document.pk),
        }
        counts_before = {
            name: await model.objects.acount()
            for name, (model, _) in targets.items()
        }
        for user, expected in (
            (self.user, HTTPStatus.FORBIDDEN),
            (self.superuser, HTTPStatus.METHOD_NOT_ALLOWED),
        ):
            await self.async_client.aforce_login(user)
            for name, (_, pk) in targets.items():
                requests = [
                    ("post", self.list_path(name)),
                    ("put", self.detail_path(name, pk)),
                    ("patch", self.detail_path(name, pk)),
                    ("delete", self.detail_path(name, pk)),
                ]
                for method, path in requests:
                    with self.subTest(
                        user=user.username, endpoint=name, method=method
                    ):
                        r = await getattr(self.async_client, method)(path)
                        self.assertEqual(r.status_code, expected)
        for name, (model, _) in targets.items():
            with self.subTest(endpoint=name):
                self.assertEqual(
                    await model.objects.acount(), counts_before[name]
                )


class FloridaAPISerializationTest(FloridaAPITestCase):
    """The Florida endpoints return Florida fields and links."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.async_client.force_login(self.user)

    @staticmethod
    def absolute(path: str) -> str:
        """Return the absolute URL the test client's host gives a path."""
        return f"http://testserver{path}"

    async def test_docket_entry(self) -> None:
        """Does an entry link its docket and nest its documents in id order?"""
        r = await self.async_client.get(
            self.detail_path("floridadocketentry", self.entry.pk)
        )
        data = r.json()
        self.assertEqual(set(data), ENTRY_KEYS)
        self.assertEqual(
            data["docket"],
            self.absolute(self.detail_path("docket", self.docket.pk)),
        )
        nested = data["florida_documents"]
        self.assertEqual(
            [doc["id"] for doc in nested],
            [self.document.pk, self.document_no_file.pk],
        )
        for doc in nested:
            with self.subTest(document=doc["id"]):
                self.assertEqual(set(doc), LISTED_DOCUMENT_KEYS)

        r = await self.async_client.get(
            self.detail_path("floridadocketentry", self.entry_no_docs.pk)
        )
        self.assertEqual(r.json()["florida_documents"], [])

    async def test_submitted_by(self) -> None:
        """Does an entry link the party that submitted it, or give null?

        ACIS names a submitter for some entries that match no party in the
        case, so those have a name but no link.
        """
        await FloridaDocketEntry.objects.filter(
            pk=self.entry_no_docs.pk
        ).aupdate(submitted_by=None, submitted_by_name="Clerk")
        cases = [
            (
                self.entry,
                self.absolute(
                    self.detail_path("party", self.entry.submitted_by_id)
                ),
                "",
            ),
            (self.entry_no_docs, None, "Clerk"),
        ]
        for entry, expected_link, expected_name in cases:
            with self.subTest(entry=entry.pk):
                r = await self.async_client.get(
                    self.detail_path("floridadocketentry", entry.pk)
                )
                data = r.json()
                self.assertEqual(data["submitted_by"], expected_link)
                self.assertEqual(data["submitted_by_name"], expected_name)

    async def test_entry_timestamps(self) -> None:
        """Do filing dates keep the moment ACIS gives, in the server's timezone?

        Like every datetime in the API, they carry the server's offset, not
        Florida's, so their date part can be a day before the filing day.
        """
        expected = localtime(datetime(2025, 1, 10, tzinfo=UTC)).isoformat()
        r = await self.async_client.get(
            self.detail_path("floridadocketentry", self.entry.pk)
        )
        data = r.json()
        for key in ("date_filed", "date_submitted"):
            with self.subTest(field=key):
                self.assertEqual(data[key], expected)

    async def test_document(self) -> None:
        """Does a document link its entry and its page, and expose its file?"""
        r = await self.async_client.get(
            self.detail_path("floridadocument", self.document.pk)
        )
        data = r.json()
        self.assertEqual(set(data), DOCUMENT_KEYS | {"docket_entry"})
        self.assertEqual(
            data["docket_entry"],
            self.absolute(
                self.detail_path("floridadocketentry", self.entry.pk)
            ),
        )
        self.assertEqual(
            data["absolute_url"],
            self.document_url(self.document, self.docket),
        )
        self.assertEqual(data["link_uuid"], str(self.document.link_uuid))
        self.assertTrue(data["is_available"])
        self.assertEqual(
            data["filepath_local"], self.document.filepath_local.name
        )

    async def test_document_without_file(self) -> None:
        """Does a document without a file come back as unavailable?"""
        r = await self.async_client.get(
            self.detail_path("floridadocument", self.document_no_file.pk)
        )
        data = r.json()
        self.assertIsNone(data["filepath_local"])
        self.assertFalse(data["is_available"])
        # The page still exists, so it still gets a URL.
        self.assertEqual(
            data["absolute_url"],
            self.document_url(self.document_no_file, self.docket),
        )


class FloridaAPIPlaceholderTest(FloridaAPITestCase):
    """The API doesn't show placeholders, the empty documents of entries without attachments."""

    async def test_placeholders_are_hidden(self) -> None:
        """Is a placeholder missing from the documents list, a 404 on its own, and left out of its entry, which is still returned?"""
        await self.async_client.aforce_login(self.user)
        placeholder = await FloridaDocument.objects.acreate(
            docket_entry=self.entry_no_docs
        )

        r = await self.async_client.get(self.list_path("floridadocument"))
        self.assertEqual(
            {doc["id"] for doc in r.json()["results"]},
            {
                self.document.pk,
                self.document_no_file.pk,
                self.document_other_docket.pk,
            },
        )

        r = await self.async_client.get(
            self.detail_path("floridadocument", placeholder.pk)
        )
        self.assertEqual(r.status_code, HTTPStatus.NOT_FOUND)

        r = await self.async_client.get(
            self.detail_path("floridadocketentry", self.entry_no_docs.pk)
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(r.json()["florida_documents"], [])


class FloridaAPIFilterTest(FloridaAPITestCase):
    """The Florida endpoints only filter on indexed columns."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.async_client.force_login(self.user)

    async def assert_filter_counts(
        self, basename: str, cases: list[tuple[dict, int]]
    ) -> None:
        """Check the number of results each set of query params returns."""
        for params, expected in cases:
            with self.subTest(endpoint=basename, params=params):
                r = await self.async_client.get(
                    self.list_path(basename), params
                )
                self.assertEqual(r.status_code, HTTPStatus.OK, r.json())
                self.assertEqual(len(r.json()["results"]), expected)

    async def test_docket_entry_filters(self) -> None:
        """Can entries be filtered by their id, dates and docket?"""
        await self.assert_filter_counts(
            "floridadocketentry",
            [
                ({"id": self.entry.pk}, 1),
                ({"id__gt": self.entry.pk}, 2),
                ({"date_created__gte": "2000-01-01T00:00:00Z"}, 3),
                ({"docket": self.docket.pk}, 2),
                ({"docket__id": self.docket_2.pk}, 1),
                (
                    {"docket__id__in": f"{self.docket.pk},{self.docket_2.pk}"},
                    3,
                ),
            ],
        )

    async def test_document_filters(self) -> None:
        """Can documents be filtered by their id, dates, entry, link UUID and file?"""
        await self.assert_filter_counts(
            "floridadocument",
            [
                ({"id__gt": self.document.pk}, 2),
                ({"date_created__gte": "2000-01-01T00:00:00Z"}, 3),
                ({"date_modified__lt": "2000-01-01T00:00:00Z"}, 0),
                (
                    {
                        "docket_entry__date_created__gte": "2000-01-01T00:00:00Z"
                    },
                    3,
                ),
                ({"docket_entry__id__gt": self.entry.pk}, 1),
                ({"docket_entry": self.entry.pk}, 2),
                ({"docket_entry": self.entry_no_docs.pk}, 0),
                ({"docket_entry__docket": self.docket.pk}, 2),
                ({"docket_entry__docket__id": self.docket_2.pk}, 1),
                ({"link_uuid": str(self.document.link_uuid)}, 1),
                ({"is_available": "true"}, 1),
                ({"is_available": "false"}, 2),
            ],
        )

    async def test_link_uuid_can_match_several_entries(self) -> None:
        """Does link_uuid return every document that has it?

        It is only unique within an entry, so two entries can hold the same
        document.
        """
        copy = await sync_to_async(FloridaDocumentFactory)(
            docket_entry=self.entry_other_docket,
            link_uuid=self.document.link_uuid,
        )
        r = await self.async_client.get(
            self.list_path("floridadocument"),
            {"link_uuid": str(self.document.link_uuid)},
        )
        self.assertEqual(
            [document["id"] for document in r.json()["results"]],
            [copy.pk, self.document.pk],
        )

    async def test_invalid_filter_values_are_rejected(self) -> None:
        """Do bad values in filters return a 400?"""
        cases = [
            ("floridadocketentry", "docket", "abc"),
            ("floridadocument", "link_uuid", "not-a-uuid"),
            ("floridadocument", "docket_entry", "abc"),
        ]
        for basename, param, value in cases:
            with self.subTest(endpoint=basename, param=param):
                r = await self.async_client.get(
                    self.list_path(basename), {param: value}
                )
                self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
                self.assertIn(param, r.json())

    def test_unindexed_filters_are_rejected(self) -> None:
        """Do filters on unindexed columns or other tables return a 400?

        They would scan whole tables, so the endpoints don't offer them until
        those columns get an index. The test is sync so it can capture the
        queries.
        """
        self.client.force_login(self.user)
        cases = [
            ("floridadocketentry", "date_filed"),
            ("floridadocketentry", "date_filed__gte"),
            ("floridadocketentry", "date_submitted__gte"),
            ("floridadocketentry", "entry_type"),
            ("floridadocketentry", "status"),
            ("floridadocketentry", "florida_documents__id"),
            ("floridadocketentry", "docket__court"),
            ("floridadocketentry", "docket__docket_number"),
            ("floridadocketentry", "docket__court__dockets__source"),
            ("floridadocument", "sha1"),
            ("floridadocument", "ocr_status"),
            ("floridadocument", "docket_entry__date_filed"),
            ("floridadocument", "docket_entry__docket__court"),
        ]
        for basename, param in cases:
            with self.subTest(endpoint=basename, param=param):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(self.list_path(basename), {param: "1"})
                self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
                self.assertEqual(r.json()["unknown_params"], [param])
                for query in ctx.captured_queries:
                    self.assertNotIn('"search_docket"', query["sql"])

    async def test_unindexed_sort_keys_are_ignored(self) -> None:
        """Do entries ignore sort keys their table has no index for?

        Sorting the whole table on them would be slow, so the view doesn't
        offer them and the default -id order applies. Each key here would
        change the order if it were honored.
        """
        for order_by in ("date_filed", "date_submitted"):
            with self.subTest(order_by=order_by):
                r = await self.async_client.get(
                    self.list_path("floridadocketentry"),
                    {"docket": self.docket.pk, "order_by": order_by},
                )
                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(
                    [entry["id"] for entry in r.json()["results"]],
                    [self.entry_no_docs.pk, self.entry.pk],
                )


class FloridaAPIDynamicFieldsTest(FloridaAPITestCase):
    """The fields and omit params work on the nested documents."""

    async def test_nested_fields_and_omit(self) -> None:
        """Do fields and omit trim the nested documents and keep their order?"""
        await self.async_client.aforce_login(self.user)
        expected_ids = {
            self.entry.pk: [self.document.pk, self.document_no_file.pk],
            self.entry_no_docs.pk: [],
        }
        cases = [
            (
                {"fields": "id,florida_documents__id"},
                {"id", "florida_documents"},
                {"id"},
            ),
            (
                {"omit": "florida_documents__document_name"},
                ENTRY_KEYS,
                LISTED_DOCUMENT_KEYS - {"document_name"},
            ),
        ]
        for params, entry_keys, document_keys in cases:
            for entry_pk, ids in expected_ids.items():
                with self.subTest(params=params, entry=entry_pk):
                    r = await self.async_client.get(
                        self.detail_path("floridadocketentry", entry_pk),
                        params,
                    )
                    self.assertEqual(r.status_code, HTTPStatus.OK)
                    data = r.json()
                    self.assertEqual(set(data), entry_keys)
                    nested = data["florida_documents"]
                    self.assertEqual([doc["id"] for doc in nested], ids)
                    for doc in nested:
                        self.assertEqual(set(doc), document_keys)

    def test_documents_are_read_in_one_query(self) -> None:
        """Do fields and omit read all the documents in a single query?

        absolute_url and is_available read link_uuid and filepath_local, so
        those columns must be loaded even when the params leave them out. The
        other columns left out must still not be read. The test is sync so it
        can capture the queries.
        """
        self.client.force_login(self.user)
        expected = {
            self.document.pk: {
                "absolute_url": self.document_url(self.document, self.docket),
                "is_available": True,
            },
            self.document_no_file.pk: {
                "absolute_url": self.document_url(
                    self.document_no_file, self.docket
                ),
                "is_available": False,
            },
        }
        cases = [
            ("floridadocument", {"fields": "id,absolute_url,is_available"}),
            (
                "floridadocument",
                {"omit": "link_uuid,filepath_local,document_name"},
            ),
            (
                "floridadocketentry",
                {
                    "fields": "id,florida_documents__id,"
                    "florida_documents__absolute_url,"
                    "florida_documents__is_available"
                },
            ),
            (
                "floridadocketentry",
                {
                    "omit": "florida_documents__link_uuid,"
                    "florida_documents__filepath_local,"
                    "florida_documents__document_name"
                },
            ),
        ]
        for basename, params in cases:
            with self.subTest(endpoint=basename, params=params):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(
                        self.list_path(basename), {**params, "id__gt": 0}
                    )
                self.assertEqual(r.status_code, HTTPStatus.OK)
                documents = {
                    doc["id"]: doc
                    for row in r.json()["results"]
                    for doc in row.get("florida_documents", [row])
                }
                for pk, values in expected.items():
                    for key, value in values.items():
                        self.assertEqual(documents[pk][key], value)
                    self.assertNotIn("link_uuid", documents[pk])
                    self.assertNotIn("filepath_local", documents[pk])

                document_sql = [
                    q["sql"]
                    for q in ctx.captured_queries
                    if 'FROM "search_floridadocument"' in q["sql"]
                ]
                self.assertEqual(len(document_sql), 1, document_sql)
                self.assertNotIn(
                    '"search_floridadocument"."document_name"', document_sql[0]
                )


class FloridaAPIRelatedColumnsTest(FloridaAPITestCase):
    """The endpoints read only the related columns they use."""

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.client.force_login(self.user)

    def test_documents_read_only_docket_slug(self) -> None:
        """Do documents read just the entry and docket columns they need?

        absolute_url needs the entry's docket_id and the docket's slug; the
        rest of the docket row is wide and unused.
        """
        expected_url = self.document_url(self.document, self.docket)
        cases = [
            (self.list_path("floridadocument"), {"id": self.document.pk}),
            (self.detail_path("floridadocument", self.document.pk), {}),
        ]
        for path, params in cases:
            with self.subTest(path=path):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(path, params)
                self.assertEqual(r.status_code, HTTPStatus.OK)
                data = r.json()
                document = data["results"][0] if "results" in data else data
                self.assertEqual(document["absolute_url"], expected_url)

                selects = [
                    q["sql"].split(" FROM ")[0]
                    for q in ctx.captured_queries
                    if 'FROM "search_floridadocument"' in q["sql"]
                ]
                self.assertEqual(len(selects), 1, selects)
                for table, columns in (
                    ("search_floridadocketentry", {"id", "docket_id"}),
                    ("search_docket", {"id", "slug"}),
                ):
                    selected = set(
                        re.findall(rf'"{table}"\."(\w+)"', selects[0])
                    )
                    self.assertEqual(selected, columns)

    def test_entries_read_only_docket_slug(self) -> None:
        """Do entries read just the docket columns their documents need?

        The nested documents' absolute_url needs the docket's slug; the rest
        of the docket row is wide and unused.
        """
        expected_url = self.document_url(self.document, self.docket)
        cases = [
            (self.list_path("floridadocketentry"), {"id": self.entry.pk}),
            (self.detail_path("floridadocketentry", self.entry.pk), {}),
        ]
        for path, params in cases:
            with self.subTest(path=path, params=params):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(path, params)
                self.assertEqual(r.status_code, HTTPStatus.OK)
                data = r.json()
                entry = data["results"][0] if "results" in data else data
                urls = {
                    doc["id"]: doc["absolute_url"]
                    for doc in entry["florida_documents"]
                }
                self.assertEqual(urls[self.document.pk], expected_url)

                selects = [
                    q["sql"].split(" FROM ")[0]
                    for q in ctx.captured_queries
                    if 'FROM "search_floridadocketentry"' in q["sql"]
                ]
                self.assertEqual(len(selects), 1, selects)
                selected = set(
                    re.findall(r'"search_docket"\."(\w+)"', selects[0])
                )
                self.assertEqual(selected, {"id", "slug"})

    def test_related_filter_lookups_read_only_ids(self) -> None:
        """Do related filters look up their object by reading only its id?

        A related filter's exact value is checked by fetching that object,
        and only its pk is used afterwards.
        """
        cases = [
            ("floridadocument", {"docket_entry": self.entry.pk}, 2),
            ("floridadocketentry", {"docket": self.docket.pk}, 2),
        ]
        tables = {
            "docket_entry": "search_floridadocketentry",
            "docket": "search_docket",
        }
        for basename, params, expected_count in cases:
            with self.subTest(endpoint=basename, params=params):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.client.get(self.list_path(basename), params)
                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(len(r.json()["results"]), expected_count)

                table = tables[next(iter(params))]
                lookups = [
                    q["sql"]
                    for q in ctx.captured_queries
                    if re.search(rf'"{table}"\."id" = \d+\)? LIMIT', q["sql"])
                ]
                self.assertEqual(len(lookups), 1, lookups)
                selected = set(
                    re.findall(
                        rf'"{table}"\."(\w+)"', lookups[0].split(" FROM ")[0]
                    )
                )
                self.assertEqual(selected, {"id"})


class FloridaAPIPlainTextTest(FloridaAPITestCase):
    """Only the document detail endpoint returns, or reads, plain_text.

    plain_text can be a whole document's text, so a page of documents with
    it can exhaust the server's memory.
    """

    def setUp(self) -> None:
        """Log in as a plain user."""
        super().setUp()
        self.client.force_login(self.user)

    def get_documents(
        self, path: str, params: dict[str, str]
    ) -> tuple[list[dict], list[str]]:
        """Return the documents a request serializes and the SQL it ran.

        Documents may be top-level or nested in entries; the SQL is limited
        to the queries against the Florida documents table.
        """
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(path, params)
        self.assertEqual(r.status_code, HTTPStatus.OK)
        data = r.json()
        rows = data.get("results", [data])
        documents = [
            document
            for row in rows
            for document in row.get("florida_documents", [row])
        ]
        sql = [
            query["sql"]
            for query in ctx.captured_queries
            if '"search_floridadocument"' in query["sql"]
        ]
        return documents, sql

    def test_lists_and_nested_documents_leave_out_plain_text(self) -> None:
        """Do lists and nested documents leave out plain_text?

        It must stay out even when the fields param asks for it, and it must
        not be read from the database.
        """
        entry_path = self.detail_path("floridadocketentry", self.entry.pk)
        cases = [
            (self.list_path("floridadocument"), {}),
            (self.list_path("floridadocketentry"), {}),
            (entry_path, {}),
            (entry_path, {"omit": "florida_documents__document_name"}),
            (
                entry_path,
                {
                    "fields": "id,florida_documents__id,florida_documents__plain_text"
                },
            ),
        ]
        for path, params in cases:
            with self.subTest(path=path, params=params):
                documents, sql = self.get_documents(path, params)
                self.assertTrue(documents)
                for document in documents:
                    self.assertNotIn("plain_text", document)
                for query in sql:
                    self.assertNotIn('"plain_text"', query)

    def test_document_detail_returns_plain_text(self) -> None:
        """Does the document detail endpoint still return plain_text?"""
        FloridaDocument.objects.filter(pk=self.document.pk).update(
            plain_text="The text of the brief."
        )
        documents, _ = self.get_documents(
            self.detail_path("floridadocument", self.document.pk), {}
        )
        self.assertEqual(documents[0]["plain_text"], "The text of the brief.")


class FloridaAPIPaginationTest(FloridaAPITestCase):
    """The cursor links walk every row exactly once."""

    def test_cursor_links_walk_every_row(self) -> None:
        """Do the next and previous links cover more than a page of rows?

        The default page holds 20 rows, so 21 more documents, each on its own
        entry, make both endpoints span two pages.
        """
        self.client.force_login(self.user)
        for _ in range(21):
            FloridaDocumentFactory(docket_entry=self.make_entry(self.docket))
        for basename, model in (
            ("floridadocketentry", FloridaDocketEntry),
            ("floridadocument", FloridaDocument),
        ):
            with self.subTest(endpoint=basename):
                expected = list(
                    model.objects.order_by("-id").values_list("id", flat=True)
                )
                first = self.client.get(self.list_path(basename)).json()
                self.assertIsNone(first["previous"])
                second = self.client.get(first["next"]).json()
                self.assertIsNone(second["next"])
                seen = [row["id"] for row in first["results"]] + [
                    row["id"] for row in second["results"]
                ]
                self.assertEqual(seen, expected)

                back = self.client.get(second["previous"]).json()
                self.assertEqual(
                    [row["id"] for row in back["results"]],
                    [row["id"] for row in first["results"]],
                )


# The usage stats write milestone events when their request counters reach
# certain values. Those counters live in Redis and other tests reset them, so
# the events are turned off to keep them from adding queries at random.
@mock.patch.object(LoggingMixin, "_handle_events")
@mock.patch(
    "cl.api.utils.get_logging_prefix",
    return_value="api:test_counts",
)
class FloridaAPIQueryCountTest(FloridaAPITestCase):
    """The number of queries doesn't grow with the number of results."""

    def count_queries(self, basename: str) -> int:
        """Return the queries a filtered list request runs.

        The filter keeps NoFilterCacheListMixin from serving a cached
        response.
        """
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(self.list_path(basename), {"id__gt": 0})
        self.assertEqual(r.status_code, HTTPStatus.OK)
        return len(ctx.captured_queries)

    def test_queries_are_flat(
        self,
        mock_logging_prefix: mock.MagicMock,
        mock_handle_events: mock.MagicMock,
    ) -> None:
        """Does adding entries with documents add no queries?

        Each new entry gets its own docket and submitting party, so reading
        either per row would show up as extra queries.
        """
        # Warm up process-level caches that other tests may have cleared,
        # so the first measurement doesn't count one-time lookups.
        for name in BASENAMES:
            self.count_queries(name)
        before = {name: self.count_queries(name) for name in BASENAMES}
        for _ in range(3):
            entry = self.make_entry(DocketFactory(court=self.court))
            FloridaDocumentFactory.create_batch(2, docket_entry=entry)
        for name in BASENAMES:
            with self.subTest(endpoint=name):
                self.assertEqual(self.count_queries(name), before[name])
