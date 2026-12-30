"""Unit tests for Visualizations."""

import datetime
from http import HTTPStatus
from typing import ClassVar

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Permission, User
from django.urls import reverse
lazy from rest_framework.response import Response

from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    OpinionClusterWithParentsFactory,
    OpinionFactory,
    OpinionsCitedWithParentsFactory,
)
from cl.search.models import PRECEDENTIAL_STATUS, Opinion, OpinionCluster
from cl.tests.cases import APITestCase, SimpleTestCase, TestCase
from cl.tests.utils import make_client, make_session_client
from cl.users.factories import UserProfileWithParentsFactory
from cl.visualizations.factories import VisualizationFactory
from cl.visualizations.models import JSONVersion, SCOTUSMap
from cl.visualizations.network_utils import reverse_endpoints_if_needed


def create_scotus_test_clusters() -> tuple[OpinionCluster, OpinionCluster]:
    scotus = CourtFactory(
        id="scotus",
        full_name="Supreme Court of the United States",
        short_name="SCOTUS",
    )
    marsh_date = datetime.date(1983, 1, 17)
    town_date = datetime.date(2014, 5, 5)
    marsh_docket = DocketFactory(
        court=scotus,
        case_name="Marsh v. Chambers",
        case_name_full="Marsh v. Chambers",
        date_filed=marsh_date,
    )
    town_docket = DocketFactory(
        court=scotus,
        case_name="Town of Greece v. Galloway",
        case_name_full="Town of Greece v. Galloway",
        date_filed=town_date,
    )
    marsh_cluster = OpinionClusterWithParentsFactory(
        docket=marsh_docket,
        case_name="Marsh v. Chambers",
        case_name_full="Marsh v. Chambers",
        date_filed=marsh_date,
        precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
    )
    town_cluster = OpinionClusterWithParentsFactory(
        docket=town_docket,
        case_name="Town of Greece v. Galloway",
        case_name_full="Town of Greece v. Galloway",
        date_filed=town_date,
        precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
    )
    marsh_opinion = OpinionFactory(
        cluster=marsh_cluster,
        type=Opinion.COMBINED,
    )
    town_opinion = OpinionFactory(
        cluster=town_cluster,
        type=Opinion.COMBINED,
    )
    OpinionsCitedWithParentsFactory(
        citing_opinion=town_opinion,
        cited_opinion=marsh_opinion,
    )
    return marsh_cluster, town_cluster


class TestVizUtils(TestCase):
    """Tests for Visualization app utils."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        create_scotus_test_clusters()

    async def test_reverse_endpoints_does_not_reverse_good_inputs(
        self,
    ) -> None:
        """Test the utility function does not change the order of endpoints that are already in correct order."""
        start = await OpinionCluster.objects.aget(
            case_name="Marsh v. Chambers"
        )
        end = await OpinionCluster.objects.aget(
            case_name="Town of Greece v. Galloway"
        )
        new_start, new_end = reverse_endpoints_if_needed(start, end)
        self.assertEqual(new_start, start)
        self.assertEqual(new_end, end)

    async def test_reverse_endpoints_reverses_backwards_inputs(self) -> None:
        """Test the utility function for properly ordering visualization endpoints."""
        real_end = await OpinionCluster.objects.aget(
            case_name="Town of Greece v. Galloway"
        )
        real_start = await OpinionCluster.objects.aget(
            case_name="Marsh v. Chambers"
        )
        reversed_start, reversed_end = reverse_endpoints_if_needed(
            real_end, real_start
        )
        self.assertEqual(real_start, reversed_start)
        self.assertEqual(real_end, reversed_end)


class TestVizModels(TestCase):
    """Tests for Visualization models."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        create_scotus_test_clusters()

    async def test_SCOTUSMap_builds_nx_digraph(self) -> None:
        """Tests build_nx_digraph method to see how it works."""
        start = await OpinionCluster.objects.aget(
            case_name="Marsh v. Chambers"
        )
        end = await OpinionCluster.objects.aget(
            case_name="Town of Greece v. Galloway"
        )
        viz = await sync_to_async(VisualizationFactory.create)(
            cluster_start=start,
            cluster_end=end,
            title="Test SCOTUSMap",
            notes="Test Notes",
        )

        build_kwargs = {
            "parent_authority": end,
            "visited_nodes": {},
            "good_nodes": {},
            "max_hops": 3,
        }

        g = await viz.build_nx_digraph(**build_kwargs)
        self.assertTrue(len(g.edges()) > 0)

    def test_SCOTUSMap_deletes_cascade(self) -> None:
        """Make sure we delete JSONVersion instances when deleted SCOTUSMaps."""
        viz = VisualizationFactory.create(
            title="Test SCOTUSMap",
            notes="Test Notes",
        )
        self.assertGreater(viz.json_versions.all().count(), 0)
        self.assertIsNotNone(viz.pk, None)
        viz.delete()
        self.assertIsNone(viz.pk, None)

    async def test_embed_view_escapes_json_data(self) -> None:
        """Is json_data safely escaped in the embed view (GHSA-cvh7-rv7v-wx2j)?"""
        payload = "</script><script>alert(1)</script>"
        viz = await sync_to_async(VisualizationFactory.create)(
            title="Test SCOTUSMap",
            published=True,
            deleted=False,
            json_versions__json_data=payload,
        )
        response = await self.async_client.get(
            reverse("view_embedded_visualization", kwargs={"pk": viz.pk})
        )
        content = response.content.decode()
        self.assertNotIn(
            "<script>alert(1)</script>",
            content,
            msg="Malicious json_data was rendered unescaped inside a script block.",
        )
        self.assertIn("JSON.parse(", content)


class VisualizationAccessTest(APITestCase):
    """Are private and deleted visualizations hidden from those who shouldn't see them?"""

    # Alphanumeric only, so that it's the same after going through escapejs
    json_marker = "SecretVizData"
    title = "SecretVizTitle"
    owner: ClassVar[User]
    non_owner: ClassVar[User]
    public_viz: ClassVar[SCOTUSMap]
    private_viz: ClassVar[SCOTUSMap]
    deleted_viz: ClassVar[SCOTUSMap]
    deleted_private_viz: ClassVar[SCOTUSMap]

    @classmethod
    def setUpTestData(cls) -> None:
        """Make an owner with one visualization per state, and a non-owner."""
        super().setUpTestData()
        cls.owner = UserProfileWithParentsFactory.create().user
        cls.non_owner = UserProfileWithParentsFactory.create().user
        cls.public_viz = cls.make_viz(published=True, deleted=False)
        cls.private_viz = cls.make_viz(published=False, deleted=False)
        cls.deleted_viz = cls.make_viz(published=True, deleted=True)
        cls.deleted_private_viz = cls.make_viz(published=False, deleted=True)

    @classmethod
    def make_viz(cls, published: bool, deleted: bool) -> SCOTUSMap:
        """Make a visualization of the owner's that has recognizable JSON."""
        return VisualizationFactory.create(
            user=cls.owner,
            title=cls.title,
            published=published,
            deleted=deleted,
            json_versions__json_data=f'{{"marker": "{cls.json_marker}"}}',
        )

    async def test_embed_page(self) -> None:
        """Does the embed page only include the JSON for allowed viewers?"""
        clients = {
            "anonymous": self.async_client,
            "non-owner": await sync_to_async(make_session_client)(
                self.non_owner.pk
            ),
            "owner": await sync_to_async(make_session_client)(self.owner.pk),
        }
        # viz, status for the owner, status for everybody else
        cases = {
            "public": (self.public_viz, HTTPStatus.OK, HTTPStatus.OK),
            "private": (
                self.private_viz,
                HTTPStatus.OK,
                HTTPStatus.UNAUTHORIZED,
            ),
            "deleted": (self.deleted_viz, HTTPStatus.GONE, HTTPStatus.GONE),
            "deleted private": (
                self.deleted_private_viz,
                HTTPStatus.GONE,
                HTTPStatus.GONE,
            ),
        }
        for state, (viz, owner_status, other_status) in cases.items():
            url = reverse("view_embedded_visualization", kwargs={"pk": viz.pk})
            for viewer, client in clients.items():
                with self.subTest(state=state, viewer=viewer):
                    expected = (
                        owner_status if viewer == "owner" else other_status
                    )
                    response = await client.get(url)
                    self.assertEqual(response.status_code, expected)
                    content = response.content.decode()
                    if expected == HTTPStatus.OK:
                        self.assertIn(self.json_marker, content)
                    else:
                        self.assertNotIn(self.json_marker, content)
                        self.assertNotIn(self.title, content)

    async def test_api_endpoints(self) -> None:
        """Do both API endpoints hide others' private and deleted visualizations?"""
        vizzes = {
            "public": self.public_viz,
            "private": self.private_viz,
            "deleted": self.deleted_viz,
            "deleted private": self.deleted_private_viz,
        }
        viewers = {
            "owner": (self.owner, set(vizzes)),
            "non-owner": (self.non_owner, {"public"}),
        }
        for basename in ("scotusmap", "jsonversion"):
            pks = {
                state: viz.pk
                if basename == "scotusmap"
                else (await viz.json_versions.aget()).pk
                for state, viz in vizzes.items()
            }
            for viewer, (user, visible) in viewers.items():
                client = await sync_to_async(make_client)(user.pk)
                with self.subTest("list", basename=basename, viewer=viewer):
                    response = await client.get(
                        reverse(f"{basename}-list", kwargs={"version": "v4"})
                    )
                    self.assertEqual(response.status_code, HTTPStatus.OK)
                    self.assertEqual(
                        {item["id"] for item in response.json()["results"]},
                        {pks[state] for state in visible},
                    )
                for state, pk in pks.items():
                    with self.subTest(
                        "detail", basename=basename, viewer=viewer, state=state
                    ):
                        response = await client.get(
                            reverse(
                                f"{basename}-detail",
                                kwargs={"version": "v4", "pk": pk},
                            )
                        )
                        self.assertEqual(
                            response.status_code,
                            HTTPStatus.OK
                            if state in visible
                            else HTTPStatus.NOT_FOUND,
                        )

    async def test_restore_and_purge_deleted(self) -> None:
        """Can only the owner restore or permanently delete a deleted visualization?"""
        path = reverse(
            "scotusmap-detail",
            kwargs={"version": "v4", "pk": self.deleted_viz.pk},
        )
        owner_client = await sync_to_async(make_client)(self.owner.pk)
        non_owner_client = await sync_to_async(make_client)(self.non_owner.pk)

        response = await non_owner_client.patch(
            path, {"deleted": False}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        response = await non_owner_client.delete(path)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        await self.deleted_viz.arefresh_from_db()
        self.assertTrue(self.deleted_viz.deleted)

        response = await owner_client.patch(
            path, {"deleted": False}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        await self.deleted_viz.arefresh_from_db()
        self.assertFalse(self.deleted_viz.deleted)

        # Delete it again, to check purging a visualization that's in the trash
        response = await owner_client.patch(
            path, {"deleted": True}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        response = await owner_client.delete(path)
        self.assertEqual(response.status_code, HTTPStatus.NO_CONTENT)
        self.assertFalse(
            await SCOTUSMap.objects.filter(pk=self.deleted_viz.pk).aexists()
        )

    async def test_anonymous_api_requests(self) -> None:
        """Are anonymous users rejected by both API endpoints?"""
        for basename in ("scotusmap", "jsonversion"):
            with self.subTest(basename=basename):
                response = await self.async_client.get(
                    reverse(f"{basename}-list", kwargs={"version": "v4"})
                )
                self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)


class TestVisualizationRedirects(SimpleTestCase):
    """Test that deprecated visualization URLs redirect properly."""

    def test_deprecated_urls_redirect_to_wiki_docs(self) -> None:
        """Test all deprecated visualization URLs redirect to wiki docs."""
        expected_redirect = f"{settings.WIKI_API_BASE_URL}/rest/v4/visualizations#deprecation-notice"
        # Raw URLs for visualization paths (catch-all handles these)
        urls = [
            "/visualizations/scotus-mapper/",
            "/visualizations/scotus-mapper/new/",
            "/visualizations/gallery/",
            "/visualizations/scotus-mapper/1/test/",
            "/visualizations/scotus-mapper/1/edit/",
            "/visualizations/anything/else/",
            # Named URLs still defined in users/urls.py
            reverse("view_visualizations"),
            reverse("view_deleted_visualizations"),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(
                    response.status_code,
                    HTTPStatus.MOVED_PERMANENTLY,
                    msg=f"{url} should return 301",
                )
                self.assertEqual(
                    response.url,
                    expected_redirect,
                    msg=f"{url} should redirect to wiki docs",
                )


class APIVisualizationTestCase(APITestCase):
    """Check that visualizations are created properly through the API."""

    cluster_start: ClassVar[OpinionCluster]
    cluster_end: ClassVar[OpinionCluster]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        marsh_cluster, town_cluster = create_scotus_test_clusters()
        cls.cluster_start = town_cluster
        cls.cluster_end = marsh_cluster

        # Add the permissions to the user.
        cls.up = UserProfileWithParentsFactory.create(
            user__username="recap-user",
            user__password=make_password("password"),
        )
        cls.ps = Permission.objects.filter(codename="has_recap_api_access")
        cls.up.user.user_permissions.add(*cls.ps)

        cls.pandora = UserProfileWithParentsFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
        )

    def setUp(self) -> None:
        super().setUp()
        self.path = reverse("scotusmap-list", kwargs={"version": "v3"})
        self.client = make_client(self.up.user.pk)
        self.rando_client = make_client(self.pandora.user.pk)

    def tearDown(self) -> None:
        SCOTUSMap.objects.all().delete()
        JSONVersion.objects.all().delete()
        super().tearDown()

    async def make_good_visualization(self, title: str) -> Response:
        data = {
            "title": title,
            "cluster_start": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_start.pk},
            ),
            "cluster_end": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_end.pk},
            ),
        }
        return await self.client.post(self.path, data, format="json")

    async def test_no_title_visualization_post(self) -> None:
        data = {
            "title": "",
            "cluster_start": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_start.pk},
            ),
            "cluster_end": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_end.pk},
            ),
        }
        response = await self.client.post(self.path, data, format="json")
        res = response.json()
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(res["title"][0], "This field may not be blank.")

    async def test_no_cluster_start_visualization_post(self) -> None:
        data = {
            "title": "My Invalid Visualization - No Cluster Start Provided",
            "cluster_start": "",
            "cluster_end": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_end.pk},
            ),
        }
        response = await self.client.post(self.path, data, format="json")
        res = response.json()
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(
            res["cluster_start"][0], "This field may not be null."
        )

    async def test_no_cluster_end_visualization_post(self) -> None:
        data = {
            "title": "My Invalid Visualization - No Cluster End Provided",
            "cluster_start": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_start.pk},
            ),
            "cluster_end": "",
        }
        response = await self.client.post(self.path, data, format="json")
        res = response.json()
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(res["cluster_end"][0], "This field may not be null.")

    async def test_invalid_cluster_start_visualization_post(self) -> None:
        data = {
            "title": "My Invalid Visualization - No Cluster Exists",
            "cluster_start": reverse(
                "opinioncluster-detail", kwargs={"version": "v3", "pk": 999}
            ),
            "cluster_end": reverse(
                "opinioncluster-detail",
                kwargs={"version": "v3", "pk": self.cluster_end.pk},
            ),
        }
        response = await self.client.post(self.path, data, format="json")
        res = response.json()
        self.assertEqual(
            response.status_code,
            HTTPStatus.BAD_REQUEST,
            msg=f"Got {response.status_code} instead of {HTTPStatus.BAD_REQUEST}. JSON was:\n{res}",
        )
        self.assertEqual(
            res["cluster_start"][0],
            "Invalid hyperlink - Object does not exist.",
        )

    async def test_valid_visualization_post(self) -> None:
        title = "My Valid Visualization"
        response = await self.make_good_visualization(title)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)
        res = response.json()
        self.assertEqual(res["title"], title)

        # cluster_start and cluster_end are reversed
        self.assertEqual(
            res["cluster_start"],
            f"http://testserver{reverse('opinioncluster-detail', kwargs={'version': 'v3', 'pk': self.cluster_end.pk})}",
        )
        self.assertEqual(
            res["cluster_end"],
            f"http://testserver{reverse('opinioncluster-detail', kwargs={'version': 'v3', 'pk': self.cluster_start.pk})}",
        )

    async def test_visualization_permissions(self) -> None:
        """Are some non-owners rejected from editing visualizations?"""
        response = await self.make_good_visualization("Some title")

        # Try to edit it as the current user; should work
        j = response.json()
        path = j["resource_uri"]
        response = await self.client.patch(
            path, {"published": True}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Try to edit it as a different user; should fail
        response = await self.rando_client.patch(
            path, {"published": True}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

    async def test_json_data_is_read_only(self) -> None:
        """Is the visualization JSON API read-only, for owners and non-owners alike (GHSA-cvh7-rv7v-wx2j)?"""
        response = await self.make_good_visualization("some title")
        j = response.json()
        json_path = j["json_versions"][0]["resource_uri"]
        jsonversion_list_path = reverse(
            "jsonversion-list", kwargs={"version": "v3"}
        )

        # The owner has no write action available either -- there isn't one.
        response = await self.client.patch(
            json_path, {"json_data": "immaterial"}, format="json"
        )
        self.assertEqual(response.status_code, HTTPStatus.METHOD_NOT_ALLOWED)
        response = await self.client.post(
            jsonversion_list_path,
            {"map": j["resource_uri"], "json_data": "immaterial"},
            format="json",
        )
        self.assertEqual(response.status_code, HTTPStatus.METHOD_NOT_ALLOWED)

        # Nor does a different user, e.g. attempting to attach a JSONVersion
        # to someone else's map by pointing `map` at it.
        response = await self.rando_client.post(
            jsonversion_list_path,
            {"map": j["resource_uri"], "json_data": "malicious"},
            format="json",
        )
        self.assertEqual(response.status_code, HTTPStatus.METHOD_NOT_ALLOWED)

        # Reading it, as the owner, still works.
        response = await self.client.get(json_path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
