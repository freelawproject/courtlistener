import json
import tempfile
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import MagicMock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from elasticsearch.dsl import Document, MultiSearch
from lxml import html as lhtml
from waffle.testutils import override_flag
lazy from django.http import HttpResponse

from cl.lib.elasticsearch_utils import has_semantic_params
from cl.lib.indexing_utils import get_last_parent_document_id_processed
from cl.lib.redis_utils import get_redis_interface
from cl.lib.search_index_utils import index_documents_in_bulk
from cl.search.documents import ES_CHILD_ID, OpinionDocument
from cl.search.exception import UnbalancedQuotesQuery
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    EmbeddingsDataFactory,
    OpinionClusterFactory,
    OpinionFactory,
)
from cl.search.forms import SearchForm
from cl.search.management.commands.cl_index_embeddings import (
    Command as IndexEmbeddingsCommand,
)
from cl.search.management.commands.cl_index_embeddings import (
    compose_redis_key,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    SEARCH_TYPES,
    Docket,
    Opinion,
    SearchQuery,
)
from cl.tests.cases import AuthenticatedClientMixin, ESIndexTestCase, TestCase


def mock_read_from_s3(file_path, r):
    """Mock bucket.open() to return fake embeddings JSON content for a given opinion ID."""
    opinion_id_str = Path(file_path).stem.split("_")[-1]
    opinion_id = int(opinion_id_str)
    fake_embedding_data = EmbeddingsDataFactory.build(id=opinion_id)
    fake_json = json.dumps(fake_embedding_data).encode("utf-8")
    return BytesIO(fake_json)


class OpinionEmbeddingIndexingTests(ESIndexTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.rebuild_index("search.OpinionCluster")
        cls.court = CourtFactory(
            id="canb",
            jurisdiction="FB",
        )
        with cls.captureOnCommitCallbacks(execute=True):
            cls.opinion_cluster_2 = OpinionClusterFactory(
                docket=DocketFactory(
                    court=cls.court,
                    docket_number="1:21-cv-1235",
                    source=Docket.HARVARD,
                ),
                precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            )

    def setUp(self) -> None:
        """Remove the checkpoint that runs over the whole table leave in Redis."""
        super().setUp()
        self.addCleanup(
            get_redis_interface("CACHE").delete, compose_redis_key()
        )

    def test_opinion_embeddings_field(self) -> None:
        """Test index embeddings into an opinion document."""
        with self.captureOnCommitCallbacks(execute=True):
            opinion_cluster_1 = OpinionClusterFactory(
                docket=DocketFactory(
                    court=self.court,
                    docket_number="1:21-cv-1234",
                    source=Docket.HARVARD,
                ),
                precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
            )
            opinion_1 = OpinionFactory(
                cluster=opinion_cluster_1,
                html_columbia=(
                    "<p>Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
                    "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
                    "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
                    "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
                    "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa unde omnis iste</p>"
                ),
            )

        es_opinion_1 = OpinionDocument.get(
            id=ES_CHILD_ID(opinion_1.pk).OPINION
        )
        self.assertEqual(es_opinion_1.embeddings, [])

        test_dir = (
            Path(settings.INSTALL_ROOT) / "cl" / "search" / "test_assets"
        )
        with (test_dir / "opinion_1_embeddings.json").open(
            encoding="utf-8"
        ) as embeddings_file:
            opinion_1_embeddings = json.load(embeddings_file)
            Document.update(
                es_opinion_1,
                embeddings=opinion_1_embeddings["embeddings"],
                refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
            )

        # Opinion embedding should be now indexed into the document.
        es_opinion_1 = OpinionDocument.get(
            id=ES_CHILD_ID(opinion_1.pk).OPINION
        )
        self.assertEqual(
            es_opinion_1.embeddings, opinion_1_embeddings["embeddings"]
        )

    def test_cl_index_embeddings(self) -> None:
        """Test cl_index_embeddings command."""
        with self.captureOnCommitCallbacks(execute=True):
            opinion_2 = OpinionFactory(
                cluster=self.opinion_cluster_2,
                html_columbia=("<p>Sed ut perspiciatis</p>"),
            )
            opinion_3 = OpinionFactory(
                cluster=self.opinion_cluster_2,
                html_columbia=("<p>Sed ut perspiciatis</p>"),
            )

        for opinion in (opinion_2, opinion_3):
            self.assertEqual(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings,
                [],
            )

        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                indexing_queue="celery",
                start_id=0,
            )

        for opinion in (opinion_2, opinion_3):
            self.assertTrue(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings
            )

    @mock.patch(
        "cl.search.tasks.index_documents_in_bulk",
        wraps=index_documents_in_bulk,
    )
    def test_cl_index_embeddings_skip_versioned_opinion(
        self, bulk_index_mock
    ) -> None:
        """Ensure versioned opinions are skipped during embeddings indexing."""
        # Create two opinions: one main and one versioned
        with self.captureOnCommitCallbacks(execute=True):
            opinion_2 = OpinionFactory(
                cluster=self.opinion_cluster_2,
                html_columbia=("<p>Sed ut perspiciatis</p>"),
            )
            opinion_3 = OpinionFactory(
                cluster=self.opinion_cluster_2,
                html_columbia=("<p>Sed ut perspiciatis</p>"),
                main_version=opinion_2,
            )

        # Assert initial state
        self.assertEqual(
            OpinionDocument.get(
                id=ES_CHILD_ID(opinion_2.pk).OPINION
            ).embeddings,
            [],
        )
        # Versioned opinion should not exist in Elasticsearch
        self.assertFalse(
            OpinionDocument.exists(id=ES_CHILD_ID(opinion_3.pk).OPINION)
        )

        # Single opinion processing: versioned opinion should NOT trigger bulk
        # indexing
        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=1,
                indexing_queue="celery",
                start_id=opinion_3.id,
            )

        bulk_index_mock.assert_not_called()

        # processing a batch including a versioned opinion should trigger bulk
        # indexing but the versioned opinion itself should not be added to
        # Elasticsearch
        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                indexing_queue="celery",
                start_id=0,
            )

        # Assert main opinion now has embeddings
        self.assertTrue(
            OpinionDocument.get(
                id=ES_CHILD_ID(opinion_2.pk).OPINION
            ).embeddings,
        )

        # Assert versioned opinion is still not indexed
        self.assertFalse(
            OpinionDocument.exists(id=ES_CHILD_ID(opinion_3.pk).OPINION)
        )

    def test_cl_index_embeddings_from_inventory(self):
        """Test cl_index_embeddings command using an S3 inventory file."""
        with self.captureOnCommitCallbacks(execute=True):
            opinion_4 = OpinionFactory(
                cluster=self.opinion_cluster_2,
                html_columbia=("<p>Sed ut perspiciatis</p>"),
            )
            opinion_5 = OpinionFactory(
                cluster=self.opinion_cluster_2,
                html_columbia=("<p>Sed ut perspiciatis</p>"),
            )
        for opinion in (opinion_4, opinion_5):
            self.assertEqual(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings,
                [],
            )

        csv_lines = [
            f'"com-courtlistener-storage","embeddings/opinions/freelawproject/'
            f'modernbert-embed-base_finetune_512/{opinion_4.pk}.json","2025-06-24T00:00:00.000Z"',
            f'"com-courtlistener-storage","embeddings/opinions/freelawproject/'
            f'modernbert-embed-base_finetune_512/{opinion_5.pk}.json","2025-06-24T00:00:00.000Z"',
        ]
        mock_csv_content = "\n".join(csv_lines) + "\n"
        with (
            mock.patch(
                "cl.search.tasks.AWSMediaStorage.open",
                side_effect=mock_read_from_s3,
            ),
            mock.patch("pathlib.Path.exists", return_value=True),
            mock.patch(
                "pathlib.Path.open", mock.mock_open(read_data=mock_csv_content)
            ),
        ):
            # --start-id skips the first row of the inventory.
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                inventory_file="test_inventory.csv",
                inventory_rows=len(csv_lines),
                start_id=1,
            )
            self.assertFalse(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion_4.pk).OPINION
                ).embeddings
            )
            self.assertTrue(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion_5.pk).OPINION
                ).embeddings
            )

            call_command(
                "cl_index_embeddings",
                batch_size=2,
                inventory_file="test_inventory.csv",
                inventory_rows=len(csv_lines),
            )

        # Confirm embeddings are indexed.
        for opinion in (opinion_4, opinion_5):
            self.assertTrue(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings
            )

    def test_cl_index_embeddings_from_ids_file(self) -> None:
        """Test cl_index_embeddings command using a file of opinion IDs."""
        with self.captureOnCommitCallbacks(execute=True):
            opinions = [
                OpinionFactory(
                    cluster=self.opinion_cluster_2,
                    html_columbia=("<p>Sed ut perspiciatis</p>"),
                )
                for _ in range(4)
            ]
        not_in_file, first, below_start_id, last = opinions

        def has_embeddings(opinion: Opinion) -> bool:
            """Check whether the opinion's ES document has embeddings."""
            return bool(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings
            )

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as ids_file:
            ids_file.write(f"{last.pk}\n{first.pk}\n")
        self.addCleanup(Path(ids_file.name).unlink)
        checkpoint_key = compose_redis_key(ids_file.name)
        self.addCleanup(get_redis_interface("CACHE").delete, checkpoint_key)

        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            with self.subTest("--start-id skips the IDs below it"):
                call_command(
                    "cl_index_embeddings",
                    batch_size=1,
                    indexing_queue="celery",
                    opinion_ids_file=ids_file.name,
                    start_id=below_start_id.pk,
                    delay=0,
                )
                self.assertTrue(has_embeddings(last))
                self.assertFalse(has_embeddings(first))

            with self.subTest("Indexes only the opinions in the file"):
                call_command(
                    "cl_index_embeddings",
                    batch_size=1,
                    indexing_queue="celery",
                    opinion_ids_file=ids_file.name,
                    delay=0,
                )
                self.assertTrue(has_embeddings(first))
                for opinion in (not_in_file, below_start_id):
                    self.assertFalse(has_embeddings(opinion))
                # The file's own checkpoint points past its last opinion.
                self.assertEqual(
                    get_last_parent_document_id_processed(checkpoint_key),
                    last.pk + 1,
                )

    def test_cl_index_embeddings_resume_keeps_unscheduled_ids(self) -> None:
        """A resumed run indexes the IDs of the chunk that wasn't scheduled."""
        with self.captureOnCommitCallbacks(execute=True):
            opinions = [
                OpinionFactory(
                    cluster=self.opinion_cluster_2,
                    html_columbia=("<p>Sed ut perspiciatis</p>"),
                )
                for _ in range(4)
            ]

        def ids_with_embeddings() -> set[int]:
            """Get the IDs of the opinions that have embeddings in ES."""
            return {
                opinion.pk
                for opinion in opinions
                if OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings
            }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as ids_file:
            ids_file.write("\n".join(str(opinion.pk) for opinion in opinions))
        self.addCleanup(Path(ids_file.name).unlink)
        checkpoint_key = compose_redis_key(ids_file.name)
        self.addCleanup(get_redis_interface("CACHE").delete, checkpoint_key)

        # With chunks of two IDs, the command dies when the third ID is
        # waiting in a chunk that hasn't been scheduled.
        with (
            mock.patch(
                "cl.search.tasks.AWSMediaStorage.open",
                side_effect=mock_read_from_s3,
            ),
            mock.patch.object(
                IndexEmbeddingsCommand,
                "maybe_log_progress",
                side_effect=[None, None, RuntimeError("Pod terminated.")],
            ),
            self.assertRaises(RuntimeError),
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                indexing_queue="celery",
                opinion_ids_file=ids_file.name,
                delay=0,
            )
        self.assertEqual(
            ids_with_embeddings(), {opinions[0].pk, opinions[1].pk}
        )
        self.assertEqual(
            get_last_parent_document_id_processed(checkpoint_key),
            opinions[1].pk + 1,
        )

        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                indexing_queue="celery",
                opinion_ids_file=ids_file.name,
                auto_resume=True,
                delay=0,
            )
        self.assertEqual(
            ids_with_embeddings(), {opinion.pk for opinion in opinions}
        )

    def test_cl_index_embeddings_whole_table_checkpoint(self) -> None:
        """A run over the whole table checkpoints the first ID not scheduled."""
        with self.captureOnCommitCallbacks(execute=True):
            opinions = [
                OpinionFactory(
                    cluster=self.opinion_cluster_2,
                    html_columbia=("<p>Sed ut perspiciatis</p>"),
                )
                for _ in range(4)
            ]

        # With chunks of two IDs, the command dies when the third ID is
        # waiting in a chunk that hasn't been scheduled.
        with (
            mock.patch(
                "cl.search.tasks.AWSMediaStorage.open",
                side_effect=mock_read_from_s3,
            ),
            mock.patch.object(
                IndexEmbeddingsCommand,
                "maybe_log_progress",
                side_effect=[None, None, RuntimeError("Pod terminated.")],
            ),
            self.assertRaises(RuntimeError),
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                indexing_queue="celery",
                delay=0,
            )
        self.assertEqual(
            get_last_parent_document_id_processed(compose_redis_key()),
            opinions[1].pk + 1,
        )

        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=2,
                indexing_queue="celery",
                auto_resume=True,
                delay=0,
            )
        for opinion in opinions:
            self.assertTrue(
                OpinionDocument.get(
                    id=ES_CHILD_ID(opinion.pk).OPINION
                ).embeddings
            )
        self.assertEqual(
            get_last_parent_document_id_processed(compose_redis_key()),
            opinions[3].pk + 1,
        )

    def test_find_missing_opinion_embeddings_in_es(self) -> None:
        """Test find_missing_opinion_embeddings reports opinions without embeddings in ES."""
        with self.captureOnCommitCallbacks(execute=True):
            indexed, not_indexed = (
                OpinionFactory(
                    cluster=self.opinion_cluster_2,
                    html_columbia=("<p>Sed ut perspiciatis</p>"),
                )
                for _ in range(2)
            )

        paths = []
        for content in (
            f"{indexed.pk}\n",
            f"{indexed.pk}\n{not_indexed.pk}\n",
            "",
        ):
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", delete=False, encoding="utf-8"
            ) as temp_file:
                temp_file.write(content)
            paths.append(temp_file.name)
            self.addCleanup(Path(temp_file.name).unlink)
        indexed_ids_file, all_ids_file, output_file = paths
        self.addCleanup(
            get_redis_interface("CACHE").delete,
            compose_redis_key(indexed_ids_file),
        )

        with mock.patch(
            "cl.search.tasks.AWSMediaStorage.open",
            side_effect=mock_read_from_s3,
        ):
            call_command(
                "cl_index_embeddings",
                batch_size=1,
                indexing_queue="celery",
                opinion_ids_file=indexed_ids_file,
                delay=0,
            )

        call_command(
            "find_missing_opinion_embeddings",
            opinion_ids_file=all_ids_file,
            output_file=output_file,
            target="es",
        )

        self.assertEqual(
            Path(output_file).read_text(encoding="utf-8"),
            f"{not_indexed.pk}\n",
        )


@override_settings(KNN_SIMILARITY=0.3)
@override_settings(KNN_SEARCH_ENABLED=True)
@override_settings(WAFFLE_CACHE_PREFIX="test_semantic_search_opinion")
@mock.patch("cl.lib.elasticsearch_utils.microservice")
class SemanticSearchTests(AuthenticatedClientMixin, ESIndexTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        """Set up test index and test data."""
        cls.rebuild_index("search.OpinionCluster")
        cls.ohio_court = CourtFactory(
            id="ohioctapp",
            jurisdiction="SA",
            full_name="Ohio Court of Appeals",
        )
        cls.vermont_court = CourtFactory(
            id="vt", jurisdiction="S", full_name="Supreme Court of Vermont"
        )
        cls.situational_query = (
            "Can a tenant break a lease due to uninhabitable conditions?"
        )
        cls.hybrid_query = (
            'Can a tenant break a lease due to "uninhabitable conditions"?'
        )

        # Create opinions and clusters
        with cls.captureOnCommitCallbacks(execute=True):
            cls.opinion_2 = OpinionFactory(
                cluster=OpinionClusterFactory(
                    docket=DocketFactory(
                        court=cls.ohio_court,
                        docket_number="30274",
                        source=Docket.SCRAPER,
                    ),
                    precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                    citation_count=5,
                )
            )

            cls.opinion_3 = OpinionFactory(
                cluster=OpinionClusterFactory(
                    docket=DocketFactory(
                        court=cls.vermont_court,
                        docket_number="24-AP-118",
                        source=Docket.SCRAPER,
                    ),
                    precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                    citation_count=1,
                )
            )
            cls.opinion_4 = OpinionFactory(
                cluster=OpinionClusterFactory(
                    docket=DocketFactory(),
                    precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                )
            )
            # Opinion without embeddings; should match keyword-only queries.
            cls.opinion_5 = OpinionFactory(
                plain_text="...which the then owner maintained in an uninhabitable conditions",
                cluster=OpinionClusterFactory(
                    docket=DocketFactory(),
                    precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                ),
            )
            # Cluster with no opinions; should not match any queries.
            cls.cluster = OpinionClusterFactory(
                docket=DocketFactory(
                    source=Docket.SCRAPER,
                ),
                precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                case_name="Uninhabitable Conditions Corp v. Washington.",
                case_name_full="Uninhabitable Conditions Corp v. Washington.",
            )

        # Fetch Elasticsearch document representations
        es_opinions = {
            "opinion_2": OpinionDocument.get(
                id=ES_CHILD_ID(cls.opinion_2.pk).OPINION
            ),
            "opinion_3": OpinionDocument.get(
                id=ES_CHILD_ID(cls.opinion_3.pk).OPINION
            ),
            "opinion_4": OpinionDocument.get(
                id=ES_CHILD_ID(cls.opinion_4.pk).OPINION
            ),
            "opinion_5": OpinionDocument.get(
                id=ES_CHILD_ID(cls.opinion_5.pk).OPINION
            ),
        }

        cls.test_dir = (
            Path(settings.INSTALL_ROOT) / "cl" / "search" / "test_assets"
        )
        # Load embeddings for query
        with (cls.test_dir / "situational_query_embeddings.json").open(
            encoding="utf-8"
        ) as f:
            cls.situational_query_vectors = json.load(f)

        # Update documents with precomputed embeddings
        for key, opinion in es_opinions.items():
            filename = f"{key}_embeddings.json"
            with (cls.test_dir / filename).open(encoding="utf-8") as f:
                embeddings = json.load(f)
                Document.update(
                    opinion,
                    embeddings=embeddings["embeddings"],
                    refresh=settings.ELASTICSEARCH_DSL_AUTO_REFRESH,
                )

    def _get_mock_for_inception(self, vectors: dict[str, Any] | None = None):
        """Return a mocked Inception response with the given vectors."""
        inception_response = MagicMock()
        inception_response.json.return_value = vectors
        return inception_response

    async def _test_api_results_count(
        self, params, expected_count, field_name
    ):
        """Get the result count in a API query response."""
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

    @override_flag("store-search-api-queries", active=True)
    @async_to_sync
    async def test_can_perform_a_regular_semantic_query(
        self, inception_mock
    ) -> None:
        """Can we perform a semantic search using the API?"""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )

        # Perform search and check that exactly two results are returned
        search_params = {"q": self.situational_query, "semantic": True}
        r = await self._test_api_results_count(
            search_params, 2, "semantic query"
        )

        # Ensure a SearchQuery row was logged with SEMANTIC querymode
        last_query = await SearchQuery.objects.alast()
        self.assertEqual(last_query.query_mode, SearchQuery.SEMANTIC)

        content = r.content.decode()
        # Check that the expected clusters appear in the results
        self.assertIn(f'"cluster_id":{self.opinion_2.cluster.id}', content)
        self.assertIn(f'"cluster_id":{self.opinion_3.cluster.id}', content)

        # Check that the snippet does not default to the start of the plain
        # text, but instead uses the semantically relevant chunk
        for cluster in r.data["results"]:
            with self.subTest(
                cluster_id=cluster["cluster_id"], msg="Snippet content test."
            ):
                for opinion in cluster["opinions"]:
                    record = await Opinion.objects.aget(id=opinion["id"])
                    self.assertNotEqual(
                        opinion["snippet"],
                        record.plain_text[: settings.NO_MATCH_HL_SIZE],
                    )

        # Ensure that other clusters are not erroneously included
        self.assertNotIn(f'"cluster_id":{self.opinion_4.cluster.id}', content)
        self.assertNotIn(f'"cluster_id":{self.opinion_5.cluster.id}', content)

    async def test_can_apply_filter_to_semantic_query(
        self, inception_mock
    ) -> None:
        """Can we apply filtering to semantic search results?"""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )

        # Filter by court ID
        search_params = {
            "q": self.situational_query,
            "semantic": True,
            "court": self.ohio_court.id,
        }

        # Should return only the opinion from the Ohio court
        r = await self._test_api_results_count(
            search_params, 1, "semantic query with court filter"
        )
        content = r.content.decode()
        self.assertIn(f'"cluster_id":{self.opinion_2.cluster.id}', content)
        self.assertNotIn(f'"cluster_id":{self.opinion_3.cluster.id}', content)

        # Filter by docket number
        search_params = {
            "q": self.situational_query,
            "semantic": True,
            "docket_number": "24-AP-118",
        }

        # Should return only the result matching the docket number
        r = await self._test_api_results_count(
            search_params, 1, "semantic query with docket number filter"
        )
        content = r.content.decode()
        self.assertNotIn(f'"cluster_id":{self.opinion_2.cluster.id}', content)
        self.assertIn(f'"cluster_id":{self.opinion_3.cluster.id}', content)

    async def test_can_sort_semantic_search_results(
        self, inception_mock
    ) -> None:
        """Can we sort semantic search results by cite count?"""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )

        # Sort by citation count descending
        search_params = {
            "q": self.situational_query,
            "semantic": True,
            "order_by": "citeCount desc",
        }
        r = await self._test_api_results_count(
            search_params, 2, "citeCount desc"
        )
        content = r.content.decode()

        # Opinion with higher cite count should appear first
        self.assertTrue(
            content.index(f'"cluster_id":{self.opinion_2.cluster_id}')
            < content.index(f'"cluster_id":{self.opinion_3.cluster_id}'),
            msg=f"'{self.opinion_2}' should come BEFORE '{self.opinion_3}' when"
            " ordered by descending citeCount.",
        )

        # Sort by citation count ascending
        search_params = {
            "q": self.situational_query,
            "semantic": True,
            "order_by": "citeCount asc",
        }
        r = await self._test_api_results_count(
            search_params, 2, "citeCount asc"
        )
        content = r.content.decode()

        # Opinion with lower cite count should appear first
        self.assertTrue(
            content.index(f'"cluster_id":{self.opinion_3.cluster_id}')
            < content.index(f'"cluster_id":{self.opinion_2.cluster_id}'),
            msg=f"'{self.opinion_3}' should come BEFORE '{self.opinion_2}' when"
            " ordered by ascending citeCount.",
        )

    async def test_is_semantic_score_standarized(self, inception_mock) -> None:
        """Ensure that semantic scores are consistently returned as floats."""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )

        search_params = {"q": self.hybrid_query, "semantic": True}
        r = await self._test_api_results_count(
            search_params, 3, "hybrid semantic search query"
        )

        # Validate semantic scores:
        # - Should be 0.0 for keyword-only matches
        # - Should be > 0.0 for clusters matched semantically
        for cluster in r.data["results"]:
            with self.subTest(
                cluster_id=cluster["cluster_id"], msg="Semantic score test."
            ):
                semantic_score = cluster["meta"]["score"]["semantic"]
                if cluster["cluster_id"] in [
                    self.opinion_2.cluster_id,
                    self.opinion_3.cluster_id,
                ]:
                    self.assertNotEqual(semantic_score, 0.0)
                else:
                    self.assertEqual(semantic_score, 0.0)

    async def test_can_do_hybrid_search_query(self, inception_mock) -> None:
        """Can we combine semantic and keyword matches in hybrid search?"""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )

        # Hybrid query should return semantic and keyword matches (3 total)
        search_params = {"q": self.hybrid_query, "semantic": True}
        r = await self._test_api_results_count(
            search_params, 3, "hybrid semantic search query"
        )
        content = r.content.decode()

        # Should include the two opinions with embeddings
        self.assertIn(f'"cluster_id":{self.opinion_2.cluster.id}', content)
        self.assertIn(f'"cluster_id":{self.opinion_3.cluster.id}', content)

        # Should also include the keyword-only match (no embeddings)
        self.assertIn(f'"cluster_id":{self.opinion_5.cluster.id}', content)

        # Verify the cluster with no opinion is not included.
        self.assertNotIn(f'"cluster_id":{self.cluster.id}', content)

        # Verify snippet behavior:
        # - For keyword-only matches, snippet should default to plain text
        # - For semantic matches, snippet should come from the relevant chunk
        for cluster in r.data["results"]:
            with self.subTest(
                cluster_id=cluster["cluster_id"], msg="Snippet content test."
            ):
                for opinion in cluster["opinions"]:
                    record = await Opinion.objects.aget(id=opinion["id"])
                    if record.id == self.opinion_5.id:
                        self.assertEqual(
                            opinion["snippet"],
                            record.plain_text[: settings.NO_MATCH_HL_SIZE],
                        )
                    else:
                        self.assertNotEqual(
                            opinion["snippet"],
                            record.plain_text[: settings.NO_MATCH_HL_SIZE],
                        )

    def test_can_reject_post_request_when_semantic_flag_missing(
        self, inception_mock
    ) -> None:
        """Should reject POST request if `semantic=true` is not in query params."""
        r = self.client.post(
            reverse("search-list", kwargs={"version": "v4"}),
            data=self.situational_query_vectors,
            format="json",
        )
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
        data = r.json()
        self.assertIn("semantic", data)
        self.assertEqual(
            data["semantic"][0],
            "Semantic search requires `semantic=true` in the query string.",
        )

    def test_can_reject_post_request_when_embedding_missing(
        self, inception_mock
    ):
        """Should reject request if semantic search is requested without an embedding."""
        api_url = reverse("search-list", kwargs={"version": "v4"})
        r = self.client.post(
            f"{api_url}",
            data={},
            format="json",
            query_params={"semantic": True},
        )
        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
        data = r.json()
        self.assertIn("embedding", data)
        self.assertEqual(
            data["embedding"][0],
            "You must provide an embedding vector in the request body when using semantic search.",
        )

    def test_rejects_request_with_unsupported_type(self, inception_mock):
        """Should return an error if semantic search is requested with an unsupported type."""
        api_url = reverse("search-list", kwargs={"version": "v4"})

        # Send a valid vector but with an unsupported type
        r = self.client.post(
            f"{api_url}",
            data=self.situational_query_vectors,
            format="json",
            query_params={"semantic": True, "type": "r"},
        )

        self.assertEqual(r.status_code, HTTPStatus.BAD_REQUEST)
        data = r.json()
        self.assertIn("type", data)
        error_message = data["type"][0]
        self.assertIn("Unsupported search type 'r'", error_message)
        self.assertIn(
            "Semantic search is only supported for type", error_message
        )

    def test_valid_post_request_skips_computing_embeddings(
        self, inception_mock
    ):
        """Should pass query params and embedding to Elasticsearch query runner."""
        api_url = reverse("search-list", kwargs={"version": "v4"})
        r = self.client.post(
            f"{api_url}",
            data=self.situational_query_vectors,
            format="json",
            query_params={"semantic": True},
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(r.data["results"]), 2)

        content = r.content.decode()
        # Check that the expected clusters appear in the results
        self.assertIn(f'"cluster_id":{self.opinion_2.cluster.id}', content)
        self.assertIn(f'"cluster_id":{self.opinion_3.cluster.id}', content)

        # Check the inception microservice was not called
        inception_mock.assert_not_called()

        # mock a hybrid search query
        r = self.client.post(
            f"{api_url}",
            data=self.situational_query_vectors,
            format="json",
            query_params={"semantic": True, "q": self.hybrid_query},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(len(r.data["results"]), 3)

        content = r.content.decode()
        # Should include the two opinions with embeddings
        self.assertIn(f'"cluster_id":{self.opinion_2.cluster.id}', content)
        self.assertIn(f'"cluster_id":{self.opinion_3.cluster.id}', content)

        # Should also include the keyword-only match (no embeddings)
        self.assertIn(f'"cluster_id":{self.opinion_5.cluster.id}', content)

    def _test_frontend_article_count(
        self,
        inception_mock: MagicMock,
        expected_count: int,
        field_name: str,
        extra_params: dict | None = None,
    ) -> HttpResponse:
        """Perform a frontend semantic search and assert article count."""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )
        params = {
            "q": self.situational_query,
            "type": SEARCH_TYPES.OPINION,
            "semantic": "true",
        }
        if extra_params:
            params.update(extra_params)
        r = self.client.get(reverse("show_results"), params)
        tree = lhtml.fromstring(r.content.decode())
        got = len(tree.xpath("//article"))
        self.assertEqual(
            got,
            expected_count,
            msg=f"Did not get the right number of search results in "
            f"frontend semantic search with {field_name} filter applied.\n"
            f"Expected: {expected_count}\n"
            f"     Got: {got}\n\n"
            f"Params were: {params}",
        )
        return r

    @override_flag("semantic_search_frontend", active=True)
    def test_frontend_semantic_search_returns_results(
        self, inception_mock
    ) -> None:
        """Frontend semantic search returns matching opinions."""
        r = self._test_frontend_article_count(
            inception_mock, 2, "semantic query"
        )
        content = r.content.decode()
        self.assertIn(self.opinion_2.cluster.case_name, content)
        self.assertIn(self.opinion_3.cluster.case_name, content)

    @override_flag("semantic_search_frontend", active=False)
    def test_frontend_flag_off_disables_semantic(self, inception_mock) -> None:
        """Semantic search is disabled on the frontend when the waffle flag is inactive, even if semantic=true is in the URL."""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )
        params = {
            "q": self.situational_query,
            "type": SEARCH_TYPES.OPINION,
            "semantic": "true",
        }
        self.client.get(reverse("show_results"), params)
        inception_mock.assert_not_called()

    @override_flag("semantic_search_frontend", active=True)
    def test_frontend_can_apply_court_filter(self, inception_mock) -> None:
        """Frontend court filter narrows semantic results."""
        r = self._test_frontend_article_count(
            inception_mock,
            1,
            "court filter",
            {"court": self.ohio_court.id},
        )
        content = r.content.decode()
        self.assertIn(self.opinion_2.cluster.case_name, content)
        self.assertNotIn(self.opinion_3.cluster.case_name, content)

    @override_flag("semantic_search_frontend", active=True)
    def test_frontend_can_apply_docket_number_filter(
        self, inception_mock
    ) -> None:
        """Frontend docket number filter narrows semantic results."""
        r = self._test_frontend_article_count(
            inception_mock,
            1,
            "docket number filter",
            {"docket_number": "24-AP-118"},
        )
        content = r.content.decode()
        self.assertNotIn(self.opinion_2.cluster.case_name, content)
        self.assertIn(self.opinion_3.cluster.case_name, content)

    @override_flag("semantic_search_frontend", active=True)
    def test_frontend_can_sort_by_cite_count(self, inception_mock) -> None:
        """Frontend semantic results can be sorted by citation count."""
        r = self._test_frontend_article_count(
            inception_mock,
            2,
            "citeCount desc",
            {"order_by": "citeCount desc"},
        )
        content = r.content.decode()
        pos_2 = content.index(self.opinion_2.cluster.case_name)
        pos_3 = content.index(self.opinion_3.cluster.case_name)
        self.assertLess(
            pos_2,
            pos_3,
            msg="Higher cite-count opinion should appear first "
            "when sorted by citeCount desc.",
        )

        r = self._test_frontend_article_count(
            inception_mock,
            2,
            "citeCount asc",
            {"order_by": "citeCount asc"},
        )
        content = r.content.decode()
        pos_2 = content.index(self.opinion_2.cluster.case_name)
        pos_3 = content.index(self.opinion_3.cluster.case_name)
        self.assertLess(
            pos_3,
            pos_2,
            msg="Lower cite-count opinion should appear first "
            "when sorted by citeCount asc.",
        )

    @override_flag("semantic_search_frontend", active=True)
    def test_frontend_hybrid_search(self, inception_mock) -> None:
        """Frontend hybrid search returns semantic and keyword matches."""
        r = self._test_frontend_article_count(
            inception_mock,
            3,
            "hybrid search",
            {"q": self.hybrid_query},
        )
        content = r.content.decode()
        self.assertIn(self.opinion_2.cluster.case_name, content)
        self.assertIn(self.opinion_3.cluster.case_name, content)
        self.assertIn(self.opinion_5.cluster.case_name, content)

    def _search_and_capture_msearch(
        self, url: str, params: dict[str, Any]
    ) -> tuple[HttpResponse, list[dict[str, Any]]]:
        """Run a search and return its response and the bodies of the sub-requests of the one msearch it sent to ES."""
        with mock.patch.object(
            MultiSearch,
            "execute",
            autospec=True,
            side_effect=MultiSearch.execute,
        ) as execute_mock:
            r = self.client.get(url, params)
        execute_mock.assert_called_once()
        multi_search = execute_mock.call_args.args[0]
        return r, [search.to_dict() for search in multi_search._searches]

    @override_flag("semantic_search_frontend", active=True)
    def test_semantic_search_counts_hits_in_the_results_query(
        self, inception_mock
    ) -> None:
        """Semantic searches run the kNN once: they send only the results query, which tracks every hit, and take the frontend and API counts from it."""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )
        cases = [
            ("semantic", {"q": self.situational_query}, 2),
            (
                "court filter",
                {"q": self.situational_query, "court": self.ohio_court.id},
                1,
            ),
            ("hybrid", {"q": self.hybrid_query}, 3),
        ]
        for name, query_params, expected_count in cases:
            params = {
                "type": SEARCH_TYPES.OPINION,
                "semantic": True,
                **query_params,
            }
            with self.subTest(case=name, surface="frontend"):
                r, bodies = self._search_and_capture_msearch(
                    reverse("show_results"), params
                )
                self.assertEqual(len(bodies), 1)
                self.assertIn('"knn"', json.dumps(bodies[0]))
                self.assertIs(bodies[0]["track_total_hits"], True)
                result_count = lhtml.fromstring(r.content.decode()).xpath(
                    "//h2[@id='result-count']"
                )[0]
                self.assertEqual(
                    " ".join(result_count.text_content().split()),
                    f"{expected_count} Opinion{'s' if expected_count > 1 else ''}",
                )

            with self.subTest(case=name, surface="api"):
                r, bodies = self._search_and_capture_msearch(
                    reverse("search-list", kwargs={"version": "v4"}), params
                )
                self.assertEqual(len(bodies), 1)
                self.assertIn('"knn"', json.dumps(bodies[0]))
                self.assertIs(bodies[0]["track_total_hits"], True)
                self.assertEqual(r.data["count"], expected_count)

    def test_keyword_search_keeps_the_cardinality_count_query(
        self, inception_mock
    ) -> None:
        """Keyword searches still skip the hit count in the results query and estimate it in a separate cardinality query."""
        params = {
            "q": "uninhabitable conditions",
            "type": SEARCH_TYPES.OPINION,
        }
        for surface, url, results_track_total_hits in [
            ("frontend", reverse("show_results"), False),
            ("api", reverse("search-list", kwargs={"version": "v4"}), None),
        ]:
            with self.subTest(surface=surface):
                r, bodies = self._search_and_capture_msearch(url, params)
                self.assertEqual(len(bodies), 2)
                self.assertNotIn('"knn"', json.dumps(bodies))
                self.assertEqual(
                    bodies[0].get("track_total_hits"), results_track_total_hits
                )
                self.assertIn(
                    "cardinality", bodies[1]["aggs"]["unique_documents"]
                )
                self.assertEqual(bodies[1]["size"], 0)
                if surface == "api":
                    self.assertEqual(r.data["count"], len(r.data["results"]))
        inception_mock.assert_not_called()

    @override_settings(ELASTICSEARCH_API_MICRO_CACHE_ENABLED=True)
    def test_semantic_api_results_are_cached_under_their_own_prefix(
        self, inception_mock
    ) -> None:
        """Semantic API results, which have no cardinality count response, are cached apart from keyword results so workers that expect one never read them."""
        inception_mock.return_value = self._get_mock_for_inception(
            self.situational_query_vectors
        )
        for name, params, expected_prefix in [
            (
                "semantic",
                {"q": self.situational_query, "semantic": True},
                "search_results_cache_api_semantic:",
            ),
            (
                "keyword",
                {"q": "uninhabitable conditions"},
                "search_results_cache_api:",
            ),
        ]:
            with (
                self.subTest(case=name),
                mock.patch("cl.lib.search_utils.cache") as read_cache,
                mock.patch("cl.search.api_utils.cache") as write_cache,
            ):
                read_cache.get.return_value = None
                self.client.get(
                    reverse("search-list", kwargs={"version": "v4"}),
                    {"type": SEARCH_TYPES.OPINION, **params},
                )
                cache_key = write_cache.set.call_args.args[0]
                self.assertTrue(
                    cache_key.startswith(expected_prefix),
                    msg=f"Cache key {cache_key} doesn't start with {expected_prefix}",
                )


@override_settings(KNN_SEARCH_ENABLED=True)
class SemanticFormCleanTest(TestCase):
    """Tests that SearchForm preserves the semantic field correctly when used from the frontend (without a request object)."""

    def test_semantic_preserved_when_knn_enabled(self) -> None:
        """semantic=True survives clean() when KNN_SEARCH_ENABLED=True and the frontend flag is active."""
        form = SearchForm(
            {
                "q": "free speech",
                "type": SEARCH_TYPES.OPINION,
                "semantic": True,
            },
            is_semantic_frontend_active=True,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.cleaned_data["semantic"])

    def test_semantic_disabled_when_flag_inactive(self) -> None:
        """Semantic is forced to False on the frontend when the flag is inactive, even if KNN_SEARCH_ENABLED=True."""
        form = SearchForm(
            {
                "q": "free speech",
                "type": SEARCH_TYPES.OPINION,
                "semantic": True,
            },
            is_semantic_frontend_active=False,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data["semantic"])

    @override_settings(KNN_SEARCH_ENABLED=False)
    def test_semantic_disabled_when_knn_disabled(self) -> None:
        """Semantic is forced to False when KNN_SEARCH_ENABLED=False."""
        form = SearchForm(
            {
                "q": "free speech",
                "type": SEARCH_TYPES.OPINION,
                "semantic": True,
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data["semantic"])


class HasSemanticParamsTest(TestCase):
    """Tests for the has_semantic_params gate function."""

    def test_empty_quotes_not_semantic(self) -> None:
        """A query with only empty quotes has no embeddable text."""
        params = {
            "q": '""',
            "type": SEARCH_TYPES.OPINION,
            "semantic": True,
        }
        self.assertFalse(has_semantic_params(params))

    def test_whitespace_quotes_not_semantic(self) -> None:
        """A query with only whitespace inside quotes has no embeddable text."""
        params = {
            "q": '" "',
            "type": SEARCH_TYPES.OPINION,
            "semantic": True,
        }
        self.assertFalse(has_semantic_params(params))

    def test_quoted_with_unquoted_text_is_semantic(self) -> None:
        """A query with quoted phrases plus unquoted text is valid."""
        params = {
            "q": '"fair use" copyright',
            "type": SEARCH_TYPES.OPINION,
            "semantic": True,
        }
        self.assertTrue(has_semantic_params(params))

    def test_unquoted_text_only_is_semantic(self) -> None:
        """A plain query without quotes is valid for semantic search."""
        params = {
            "q": "copyright infringement",
            "type": SEARCH_TYPES.OPINION,
            "semantic": True,
        }
        self.assertTrue(has_semantic_params(params))

    def test_precomputed_embedding_bypasses_text_check(self) -> None:
        """A precomputed embedding is valid even without query text."""
        params = {
            "q": '""',
            "type": SEARCH_TYPES.OPINION,
            "semantic": True,
            "embedding": [0.1, 0.2],
        }
        self.assertTrue(has_semantic_params(params))


class BuildSemanticQueryValidationTest(TestCase):
    """Tests for query validation in build_semantic_query."""

    def test_unbalanced_quotes_raises(self) -> None:
        """Unbalanced quotes raise UnbalancedQuotesQuery."""
        from cl.lib.elasticsearch_utils import build_semantic_query

        with self.assertRaises(UnbalancedQuotesQuery):
            build_semantic_query('"foo bar" baz"', [])
