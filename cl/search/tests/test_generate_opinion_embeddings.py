import datetime
import json
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
from django.conf import settings
from django.core.management import CommandError, call_command

from cl.lib.indexing_utils import get_last_parent_document_id_processed
from cl.lib.redis_utils import get_redis_interface
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
)
from cl.search.management.commands.generate_opinion_embeddings import (
    Command,
    compose_redis_key,
)
from cl.search.models import PRECEDENTIAL_STATUS, Docket, Opinion
from cl.search.tasks import get_embedding_path, request_embeddings_for_batch
from cl.tests.cases import SimpleTestCase, TestCase


class FakeS3IntelligentTieringStorage:
    """A fake storage class that simulates saving files to S3 by storing them locally."""

    def __init__(self):
        self.saved_files = {}

    def save(self, file_path, content):
        file_data = content.read()
        if isinstance(file_data, bytes):
            file_data = file_data.decode("utf-8")
        self.saved_files[file_path] = file_data


def expected_embedding_path(record_id: int) -> str:
    """Storage path where an opinion's embedding file is expected to be saved."""
    return str(
        Path("embeddings")
        / "opinions"
        / settings.NLP_EMBEDDING_MODEL
        / f"{record_id}.json"
    )


def inception_batch_request_mock(opinions_to_vectorize):
    documents = opinions_to_vectorize["documents"]
    return [
        {
            "id": opinion_data["id"],
            "embeddings": [
                {
                    "chunk_number": 1,
                    "chunk": f"search_document: {opinion_data['text']}",
                    "embedding": [0.03163226321339607],
                },
            ],
        }
        for opinion_data in documents
    ]


@patch(
    "cl.search.tasks.embeddings_cache_key",
    return_value="test_embeddings:",
)
class GenerateOpinionEmbeddingTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        court = CourtFactory(
            id="canb",
            jurisdiction="FB",
        )
        cls.opinion_cluster_1 = OpinionClusterFactory(
            docket=DocketFactory(
                court=court,
                docket_number="1:21-cv-1234",
                source=Docket.HARVARD,
            ),
            date_filed=datetime.date(2020, 8, 15),
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
        )
        cls.opinion_1 = OpinionFactory(
            cluster=cls.opinion_cluster_1,
            html_columbia=(
                "<p>Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
                "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
                "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
                "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
                "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa unde omnis iste</p>"
            ),  # roughly ~104 tokens
        )
        cls.opinion_ignored_min_size = OpinionFactory(
            cluster=cls.opinion_cluster_1,
            html_columbia=(
                "<p>Sed ut perspiciatis unde omnis iste natus error sit voluptatem</p>"
            ),  # roughly ~18 tokens
        )

        cls.opinion_cluster_2 = OpinionClusterFactory(
            date_filed=datetime.date(2020, 8, 15),
            docket=DocketFactory(
                court=court,
                docket_number="123456",
                source=Docket.HARVARD,
            ),
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
        )
        cls.opinion_2 = OpinionFactory(
            cluster=cls.opinion_cluster_2,
            plain_text="Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
            "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa  ",
        )  # roughly ~100 tokens
        cls.opinion_cluster_3 = OpinionClusterFactory(
            date_filed=datetime.date(2020, 8, 15),
            docket=DocketFactory(
                court=court,
                docket_number="123457",
                source=Docket.HARVARD,
            ),
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
        )
        cls.opinion_3 = OpinionFactory(
            cluster=cls.opinion_cluster_3,
            plain_text="Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
            "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa ",
        )  # roughly ~100 tokens

        cls.opinion_cluster_4 = OpinionClusterFactory(
            date_filed=datetime.date(2020, 8, 15),
            docket=DocketFactory(
                court=court,
                docket_number="123458",
                source=Docket.HARVARD,
            ),
            precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
        )
        cls.opinion_4 = OpinionFactory(
            cluster=cls.opinion_cluster_4,
            plain_text="Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
            "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
            "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa "
            "quae ab illo inventore veritatis et quasi architecto beatae vitae dicta "
            "sunt explicabo. Sed ut perspiciatis unde omnis iste natus error sit voluptatem "
            "accusantium doloremque laudantium, totam rem aperiam, eaque ipsa ",
        )  # roughly ~296 tokens

    def setUp(self) -> None:
        """Remove the checkpoint that runs over the whole table leave in Redis."""
        super().setUp()
        self.addCleanup(
            get_redis_interface("CACHE").delete, compose_redis_key()
        )

    @staticmethod
    def _get_opinions_to_vectorize(batch):
        opinions = Opinion.objects.filter(id__in=batch).with_best_text()
        opinions_to_vectorize = [
            {"id": opinion.pk, "text": opinion.clean_text}
            for opinion in opinions
        ]
        return {"documents": opinions_to_vectorize}

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_embed_opinions(
        self,
        mock_inception_batch_request,
        mock_aws_media_storage,
        mock_embeddings_cache_key,
    ):
        """Test the generate_opinion_embeddings command's behavior.

        - Calls the inception service to get text embeddings.
        - Saves each embedding record to S3 (using mock).
        """
        # Create an instance of fake S3IntelligentTieringStorage.
        fake_storage = FakeS3IntelligentTieringStorage()
        mock_aws_media_storage.return_value = fake_storage
        call_command(
            "generate_opinion_embeddings",
            token_count=10000,
            start_id=0,
            count=3,
        )

        # Verify that inception_batch_request was called once.
        mock_inception_batch_request.assert_called_once()

        # For each embedding record, verify that a file was saved with the expected content.
        documents_embedded_count = len(fake_storage.saved_files)
        # Only two opinions should be requested: opinion_1 and opinion_2,
        # since the count is set to 2.
        expected_embeddings = inception_batch_request_mock(
            self._get_opinions_to_vectorize(
                [self.opinion_1.pk, self.opinion_2.pk]
            )
        )

        self.assertEqual(
            documents_embedded_count,
            len(expected_embeddings),
            "Wrong number of documents.",
        )
        for path, embedding in fake_storage.saved_files.items():
            with self.subTest(embedding):
                embedding_dict = json.loads(embedding)
                record_id = embedding_dict["id"]
                expected_path = expected_embedding_path(record_id)
                self.assertEqual(expected_path, path)
                self.assertIn(embedding_dict, expected_embeddings)

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    def test_limit_batch_size(
        self, mock_aws_media_storage, mock_embeddings_cache_key
    ):
        """Test generate_opinion_embeddings limit the batch size properly."""
        # Create an instance of fake S3IntelligentTieringStorage.
        fake_storage = FakeS3IntelligentTieringStorage()
        mock_aws_media_storage.return_value = fake_storage

        with patch(
            "cl.search.tasks.inception_batch_request",
            side_effect=inception_batch_request_mock,
        ) as mock_inception_batch_request:
            call_command(
                "generate_opinion_embeddings",
                token_count=250,
                start_id=0,
                count=4,
            )
            # The embedding generation should be split into two inception
            # requests due to the specified batch size.
            # Verify that inception_batch_request was called twice.
            self.assertEqual(mock_inception_batch_request.call_count, 2)

        # For each embedding record, verify that a file was saved with the expected content.
        documents_embedded_count = len(fake_storage.saved_files)
        expected_embeddings_1 = inception_batch_request_mock(
            self._get_opinions_to_vectorize(
                [self.opinion_1.pk, self.opinion_2.pk]
            )
        )
        expected_embeddings_2 = inception_batch_request_mock(
            self._get_opinions_to_vectorize([self.opinion_3.pk])
        )

        expected_embeddings = expected_embeddings_1 + expected_embeddings_2
        self.assertEqual(documents_embedded_count, len(expected_embeddings))
        for path, embedding in fake_storage.saved_files.items():
            with self.subTest(embedding):
                embedding_dict = json.loads(embedding)
                record_id = embedding_dict["id"]
                expected_path = expected_embedding_path(record_id)
                self.assertEqual(expected_path, path)
                self.assertIn(embedding_dict, expected_embeddings)

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    @patch(
        "cl.search.tasks.inception_cpu_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_can_pick_cpu_inception_using_argument(
        self,
        mock_inception_cpu_batch_request,
        mock_inception_batch_request,
        mock_aws_media_storage,
        mock_embeddings_cache_key,
    ):
        """The command uses the CPU version of inception when --device=cpu is passed."""
        # Setup: replace S3IntelligentTieringStorage with a fake implementation
        mock_aws_media_storage.return_value = FakeS3IntelligentTieringStorage()

        # Execute the command with device="cpu"
        call_command(
            "generate_opinion_embeddings",
            token_count=10000,
            start_id=0,
            count=3,
            device="cpu",
        )

        # Verify that the CPU-specific batch request was used
        mock_inception_cpu_batch_request.assert_called_once()
        mock_inception_batch_request.assert_not_called()

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch("cl.search.management.commands.generate_opinion_embeddings.logger")
    def test_log_long_documents(
        self, mock_logger, mock_aws_media_storage, mock_embeddings_cache_key
    ):
        """Test log documents that individually exceed the batch size."""
        # Create an instance of fake S3IntelligentTieringStorage.
        fake_storage = FakeS3IntelligentTieringStorage()
        mock_aws_media_storage.return_value = fake_storage

        with patch(
            "cl.search.tasks.inception_batch_request",
            side_effect=inception_batch_request_mock,
        ) as mock_inception_batch_request:
            call_command(
                "generate_opinion_embeddings",
                token_count=250,
                start_id=0,
            )
            # The embedding generation should be split into two inception
            # requests due to the specified batch size.
            # Verify that inception_batch_request was called twice.
            self.assertEqual(mock_inception_batch_request.call_count, 2)

        mock_logger.error.assert_called_with(
            "The opinion ID:%s exceeds the batch size limit.",
            self.opinion_4.pk,
        )

    def _make_ids_file(self, opinion_ids: list[int]) -> str:
        """Write an IDs file and return its path.

        The file and the checkpoint of its runs are removed after the test.
        """
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as ids_file:
            ids_file.write("\n".join(str(pk) for pk in opinion_ids))
        self.addCleanup(Path(ids_file.name).unlink)
        self.addCleanup(
            get_redis_interface("CACHE").delete,
            compose_redis_key(ids_file.name),
        )
        return ids_file.name

    @staticmethod
    def _saved_ids(fake_storage: FakeS3IntelligentTieringStorage) -> set[int]:
        """Get the IDs of the opinions whose embeddings were saved."""
        return {
            json.loads(embedding)["id"]
            for embedding in fake_storage.saved_files.values()
        }

    # A chunk size of 1 makes the command query the IDs in several chunks.
    @patch(
        "cl.search.management.commands.generate_opinion_embeddings"
        ".IDS_QUERY_CHUNK_SIZE",
        1,
    )
    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_embed_opinions_from_ids_file(
        self,
        mock_inception_batch_request: MagicMock,
        mock_aws_media_storage: MagicMock,
        mock_embeddings_cache_key: MagicMock,
    ) -> None:
        """Only the opinions in the IDs file are embedded, and the run can be resumed."""
        # The IDs are unsorted and repeated on purpose.
        ids_file = self._make_ids_file(
            [self.opinion_3.pk, self.opinion_1.pk, self.opinion_3.pk]
        )
        checkpoint_key = compose_redis_key(ids_file)

        with self.subTest("Embeds only the opinions in the file"):
            fake_storage = FakeS3IntelligentTieringStorage()
            mock_aws_media_storage.return_value = fake_storage
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                opinion_ids_file=ids_file,
            )
            self.assertEqual(
                self._saved_ids(fake_storage),
                {self.opinion_1.pk, self.opinion_3.pk},
            )
            # The file's own checkpoint points past its last opinion.
            self.assertEqual(
                get_last_parent_document_id_processed(checkpoint_key),
                self.opinion_3.pk + 1,
            )

        with self.subTest("--start-id skips the IDs below it"):
            fake_storage = FakeS3IntelligentTieringStorage()
            mock_aws_media_storage.return_value = fake_storage
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                opinion_ids_file=ids_file,
                start_id=self.opinion_3.pk,
            )
            self.assertEqual(
                self._saved_ids(fake_storage), {self.opinion_3.pk}
            )

        with self.subTest("--auto-resume has nothing left to do"):
            fake_storage = FakeS3IntelligentTieringStorage()
            mock_aws_media_storage.return_value = fake_storage
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                opinion_ids_file=ids_file,
                auto_resume=True,
            )
            self.assertEqual(self._saved_ids(fake_storage), set())

        with self.subTest("--count ignores the IDs that are versions"):
            opinion_version = OpinionFactory(
                cluster=self.opinion_cluster_1, main_version=self.opinion_1
            )
            fake_storage = FakeS3IntelligentTieringStorage()
            mock_aws_media_storage.return_value = fake_storage
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                opinion_ids=[
                    opinion_version.pk,
                    self.opinion_1.pk,
                    self.opinion_3.pk,
                ],
                count=2,
            )
            self.assertEqual(
                self._saved_ids(fake_storage),
                {self.opinion_1.pk, self.opinion_3.pk},
            )

        with self.subTest("A file with other IDs has its own checkpoint"):
            # The file is overwritten, as when the missing IDs are
            # exported again to the same path.
            Path(ids_file).write_text(f"{self.opinion_1.pk}\n")
            self.addCleanup(
                get_redis_interface("CACHE").delete,
                compose_redis_key(ids_file),
            )
            fake_storage = FakeS3IntelligentTieringStorage()
            mock_aws_media_storage.return_value = fake_storage
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                opinion_ids_file=ids_file,
                auto_resume=True,
            )
            self.assertEqual(
                self._saved_ids(fake_storage), {self.opinion_1.pk}
            )

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_resume_after_crash_keeps_unsent_opinions(
        self,
        mock_inception_batch_request: MagicMock,
        mock_aws_media_storage: MagicMock,
        mock_embeddings_cache_key: MagicMock,
    ) -> None:
        """A resumed run embeds the opinions of the batch that wasn't sent."""
        ids_file = self._make_ids_file(
            [self.opinion_1.pk, self.opinion_2.pk, self.opinion_3.pk]
        )
        fake_storage = FakeS3IntelligentTieringStorage()
        mock_aws_media_storage.return_value = fake_storage

        # With this token limit the first batch holds opinion_1 and
        # opinion_2, and the second one opinion_3. The command dies when
        # sending the second batch.
        original_send_batch = Command.send_batch
        calls = 0

        def send_first_batch_only(*args: Any, **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            if calls > 1:
                raise RuntimeError("The pod was terminated.")
            return original_send_batch(*args, **kwargs)

        with (
            patch.object(
                Command,
                "send_batch",
                autospec=True,
                side_effect=send_first_batch_only,
            ),
            self.assertRaises(RuntimeError),
        ):
            call_command(
                "generate_opinion_embeddings",
                token_count=250,
                opinion_ids_file=ids_file,
            )
        self.assertEqual(
            self._saved_ids(fake_storage),
            {self.opinion_1.pk, self.opinion_2.pk},
        )
        self.assertEqual(
            get_last_parent_document_id_processed(compose_redis_key(ids_file)),
            self.opinion_3.pk,
        )

        call_command(
            "generate_opinion_embeddings",
            token_count=250,
            opinion_ids_file=ids_file,
            auto_resume=True,
        )
        self.assertEqual(
            self._saved_ids(fake_storage),
            {self.opinion_1.pk, self.opinion_2.pk, self.opinion_3.pk},
        )
        # The resumed run sent only the batch that was missing.
        self.assertEqual(mock_inception_batch_request.call_count, 2)

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_whole_table_checkpoint(
        self,
        mock_inception_batch_request: MagicMock,
        mock_aws_media_storage: MagicMock,
        mock_embeddings_cache_key: MagicMock,
    ) -> None:
        """A run over the whole table checkpoints the first opinion not sent."""
        fake_storage = FakeS3IntelligentTieringStorage()
        mock_aws_media_storage.return_value = fake_storage

        # The first batch holds opinion_1 and opinion_2. The command dies
        # when sending the second one, which holds opinion_3.
        with (
            patch.object(
                Command,
                "send_batch",
                autospec=True,
                side_effect=[None, RuntimeError("The pod was terminated.")],
            ),
            self.assertRaises(RuntimeError),
        ):
            call_command("generate_opinion_embeddings", token_count=250)
        self.assertEqual(
            get_last_parent_document_id_processed(compose_redis_key()),
            self.opinion_3.pk,
        )

        call_command(
            "generate_opinion_embeddings", token_count=250, auto_resume=True
        )
        self.assertEqual(self._saved_ids(fake_storage), {self.opinion_3.pk})
        # A finished run points past the last opinion it went through,
        # which is opinion_4, skipped for being too long.
        self.assertEqual(
            get_last_parent_document_id_processed(compose_redis_key()),
            self.opinion_4.pk + 1,
        )

    def test_ids_file_and_opinion_ids_are_exclusive(
        self, mock_embeddings_cache_key: MagicMock
    ) -> None:
        """The command refuses --opinion-ids together with --opinion-ids-file."""
        ids_file = self._make_ids_file([self.opinion_1.pk])
        with self.assertRaises(CommandError):
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                opinion_ids_file=ids_file,
                opinion_ids=[self.opinion_1.pk],
            )

    def _make_output_path(self) -> Path:
        """Get the path of an empty file that is removed after the test."""
        with tempfile.NamedTemporaryFile(
            suffix=".txt", delete=False
        ) as output_file:
            pass
        path = Path(output_file.name)
        self.addCleanup(path.unlink)
        return path

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_skipped_ids_are_written_to_files(
        self,
        mock_inception_batch_request: MagicMock,
        mock_aws_media_storage: MagicMock,
        mock_embeddings_cache_key: MagicMock,
    ) -> None:
        """The IDs of the opinions that are too short or too long are saved."""
        mock_aws_media_storage.return_value = FakeS3IntelligentTieringStorage()
        too_long_path = self._make_output_path()
        too_short_path = self._make_output_path()
        # Each file already has an ID, as left by a run that was resumed.
        too_long_path.write_text("1\n", encoding="utf-8")
        too_short_path.write_text("2\n", encoding="utf-8")

        call_command(
            "generate_opinion_embeddings",
            token_count=250,
            too_long_ids_file=str(too_long_path),
            too_short_ids_file=str(too_short_path),
        )

        self.assertEqual(
            too_long_path.read_text(encoding="utf-8"),
            f"1\n{self.opinion_4.pk}\n",
        )
        self.assertEqual(
            too_short_path.read_text(encoding="utf-8"),
            f"2\n{self.opinion_ignored_min_size.pk}\n",
        )

    @patch("cl.search.tasks.S3IntelligentTieringStorage")
    @patch(
        "cl.search.tasks.inception_batch_request",
        side_effect=inception_batch_request_mock,
    )
    def test_limit_opinions_per_batch(
        self,
        mock_inception_batch_request: MagicMock,
        mock_aws_media_storage: MagicMock,
        mock_embeddings_cache_key: MagicMock,
    ) -> None:
        """--max-batch-opinions splits batches that are under the token limit."""
        fake_storage = FakeS3IntelligentTieringStorage()
        mock_aws_media_storage.return_value = fake_storage

        call_command(
            "generate_opinion_embeddings",
            token_count=10000,
            max_batch_opinions=1,
            opinion_ids=[
                self.opinion_1.pk,
                self.opinion_2.pk,
                self.opinion_3.pk,
            ],
        )

        self.assertEqual(mock_inception_batch_request.call_count, 3)
        self.assertEqual(
            self._saved_ids(fake_storage),
            {self.opinion_1.pk, self.opinion_2.pk, self.opinion_3.pk},
        )

    def test_max_batch_opinions_must_be_positive(
        self, mock_embeddings_cache_key: MagicMock
    ) -> None:
        """The command refuses a --max-batch-opinions below 1."""
        with self.assertRaises(CommandError):
            call_command(
                "generate_opinion_embeddings",
                token_count=10000,
                max_batch_opinions=0,
            )

    def test_find_missing_opinion_embeddings_keeps_no_partial_output(
        self, mock_embeddings_cache_key: MagicMock
    ) -> None:
        """A check that fails halfway leaves the output file as it was."""
        ids_file = self._make_ids_file([self.opinion_1.pk, self.opinion_2.pk])
        output_path = self._make_output_path()
        output_path.write_text("previous\n", encoding="utf-8")
        self.addCleanup(
            output_path.with_name(f"{output_path.name}.partial").unlink,
            missing_ok=True,
        )

        with (
            patch(
                "cl.search.management.commands"
                ".find_missing_opinion_embeddings.AWSMediaStorage.exists",
                side_effect=[False, ConnectionError("S3 is slowing down")],
            ),
            # One ID per chunk, so the first one is written before the
            # second one fails.
            patch(
                "cl.search.management.commands"
                ".find_missing_opinion_embeddings.CHUNK_SIZE",
                1,
            ),
            self.assertRaises(ConnectionError),
        ):
            call_command(
                "find_missing_opinion_embeddings",
                opinion_ids_file=ids_file,
                output_file=str(output_path),
                target="s3",
                threads=1,
            )

        self.assertEqual(output_path.read_text(encoding="utf-8"), "previous\n")

    def test_find_missing_opinion_embeddings_in_s3(
        self, mock_embeddings_cache_key: MagicMock
    ) -> None:
        """The opinions of the IDs file without a file in S3 are reported."""
        opinion_version = OpinionFactory(
            cluster=self.opinion_cluster_1, main_version=self.opinion_1
        )
        deleted_opinion_id = opinion_version.pk + 1000
        ids_file = self._make_ids_file(
            [
                self.opinion_1.pk,
                self.opinion_ignored_min_size.pk,
                self.opinion_2.pk,
                self.opinion_3.pk,
                opinion_version.pk,
                deleted_opinion_id,
            ]
        )
        too_short_file = self._make_ids_file(
            [self.opinion_ignored_min_size.pk]
        )
        output_path = self._make_output_path()
        # Only opinion_1 has a file in S3.
        saved_paths = {get_embedding_path(self.opinion_1.pk)}

        with patch(
            "cl.search.management.commands.find_missing_opinion_embeddings"
            ".AWSMediaStorage.exists",
            side_effect=lambda path: path in saved_paths,
        ):
            call_command(
                "find_missing_opinion_embeddings",
                opinion_ids_file=ids_file,
                exclude_ids_file=[too_short_file],
                output_file=str(output_path),
                target="s3",
            )

        # The opinion that is too short, the version and the one that isn't
        # in the DB never get embeddings, so they aren't reported.
        self.assertEqual(
            output_path.read_text(encoding="utf-8"),
            f"{self.opinion_2.pk}\n{self.opinion_3.pk}\n",
        )


class RequestEmbeddingsForBatchTest(SimpleTestCase):
    """Test the request to the Inception batch microservice."""

    def test_error_response_raises(self) -> None:
        """Is an error status raised, so the task retries the batch?"""
        error_response = httpx.Response(
            500,
            json={"detail": "Out of memory"},
            request=httpx.Request("POST", "http://inception/"),
        )
        with (
            patch("cl.search.tasks.microservice", return_value=error_response),
            self.assertRaises(httpx.HTTPStatusError),
        ):
            request_embeddings_for_batch({"documents": []}, "inception-batch")
