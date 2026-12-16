"""Tests for keeping child documents' copies of their parent's fields in sync (#7965)."""

from unittest import mock

from celery.exceptions import Retry
from elastic_transport import ApiResponseMeta, HttpHeaders, NodeConfig
from elasticsearch.dsl import Search, UpdateByQuery, connections
from elasticsearch.dsl.response import UpdateByQueryResponse
from elasticsearch.exceptions import ApiError, ConflictError, NotFoundError

from cl.search.documents import (
    ES_CHILD_ID,
    DocketDocument,
    ESRECAPDocument,
    OpinionDocument,
)
from cl.search.factories import (
    CourtFactory,
    DocketEntryFactory,
    DocketFactory,
    OpinionFactory,
    OpinionWithParentsFactory,
    RECAPDocumentFactory,
    ScotusDocketMetadataFactory,
    SCOTUSDocumentFactory,
)
from cl.search.models import Docket
from cl.search.tasks import (
    handle_incomplete_ubq_update,
    handle_ubq_retries,
    update_children_docs_by_query,
)
from cl.tests.cases import ESIndexTestCase, SimpleTestCase, TestCase

NOS_FIELDS_MAP = {"nature_of_suit": ["suitNature"]}


def make_task(retries: int = 0) -> mock.Mock:
    """Make a stand-in for a bound celery task, whose retry() returns the Retry exception the caller raises."""
    task = mock.Mock(max_retries=5)
    task.request.retries = retries
    task.retry.return_value = Retry()
    return task


def make_ubq_response(
    total: int, version_conflicts: int = 0, failures: list | None = None
) -> UpdateByQueryResponse:
    """Make an UpdateByQuery response with the given counts."""
    return UpdateByQueryResponse(
        Search(),
        {
            "total": total,
            "version_conflicts": version_conflicts,
            "failures": failures or [],
        },
    )


def make_api_error(
    error_class: type[ApiError], status: int, body: object
) -> ApiError:
    """Make an Elasticsearch API error with the given HTTP status and response body."""
    meta = ApiResponseMeta(
        status=status,
        http_version="1.1",
        headers=HttpHeaders(),
        duration=0.0,
        node=NodeConfig("http", "localhost", 9200),
    )
    return error_class("error", meta, body)


class HandleIncompleteUbqUpdateTest(SimpleTestCase):
    """handle_incomplete_ubq_update retries once when an UpdateByQuery didn't update every child."""

    def test_retries_on_a_gap(self) -> None:
        """Missed children, version conflicts and failures each schedule a retry."""
        cases = {
            "missed children": make_ubq_response(total=8),
            "version conflicts": make_ubq_response(
                total=10, version_conflicts=2
            ),
            "failures": make_ubq_response(
                total=10, failures=[{"status": 409}]
            ),
        }
        for name, response in cases.items():
            with self.subTest(name):
                task = make_task()
                with self.assertRaises(Retry):
                    handle_incomplete_ubq_update(
                        task, response, 10, "ESRECAPDocument", 1
                    )
                task.retry.assert_called_once()

    def test_no_retry(self) -> None:
        """A complete pass, a surplus of indexed children, or a gap left after the retry don't retry."""
        cases = {
            "complete": (make_ubq_response(total=10), 0),
            "surplus": (make_ubq_response(total=12), 0),
            "already retried": (make_ubq_response(total=8), 1),
        }
        for name, (response, retries) in cases.items():
            with self.subTest(name):
                task = make_task(retries=retries)
                handle_incomplete_ubq_update(
                    task, response, 10, "ESRECAPDocument", 1
                )
                task.retry.assert_not_called()


class HandleUbqRetriesTest(SimpleTestCase):
    """handle_ubq_retries retries the errors the task can recover from and raises the rest."""

    def test_retried_errors(self) -> None:
        """Version conflicts, missing documents and expired search contexts are retried."""
        cases = {
            "conflict": make_api_error(
                ConflictError,
                409,
                {"error": {"type": "version_conflict_engine_exception"}},
            ),
            "not found": make_api_error(NotFoundError, 404, {}),
            "search context missing": make_api_error(
                ApiError,
                404,
                {"error": {"type": "search_context_missing_exception"}},
            ),
        }
        for name, exc in cases.items():
            with self.subTest(name):
                task = make_task()
                with self.assertRaises(Retry):
                    handle_ubq_retries(task, exc, count_query=None)
                task.retry.assert_called_once()

    def test_raised_errors(self) -> None:
        """Other API errors are raised, including ones whose body isn't JSON."""
        cases = {
            "other error type": make_api_error(
                ApiError, 400, {"error": {"type": "parsing_exception"}}
            ),
            "plain text body": make_api_error(ApiError, 502, "Bad Gateway"),
        }
        for name, exc in cases.items():
            with self.subTest(name):
                task = make_task()
                with self.assertRaises(ApiError):
                    handle_ubq_retries(task, exc, count_query=None)
                task.retry.assert_not_called()


class UpdateChildrenDocsByQueryTest(ESIndexTestCase, TestCase):
    """update_children_docs_by_query brings every child document up to date, including ones that weren't searchable yet when it ran."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory(id="canb", jurisdiction="FB")
        cls.scotus = CourtFactory(id="scotus", jurisdiction="F")

    def make_recap_docket(self) -> tuple[Docket, list[str]]:
        """Index a RECAP docket with two documents, returning it with its children's ES IDs."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = DocketFactory(
                court=self.court, source=Docket.RECAP, nature_of_suit=""
            )
            documents = [
                RECAPDocumentFactory(
                    docket_entry=DocketEntryFactory(docket=docket)
                )
                for _ in range(2)
            ]
        return docket, [ES_CHILD_ID(rd.pk).RECAP for rd in documents]

    def make_scotus_docket(self) -> tuple[Docket, list[str]]:
        """Index a SCOTUS docket with two documents, returning it with its children's ES IDs."""
        with self.captureOnCommitCallbacks(execute=True):
            docket = ScotusDocketMetadataFactory(
                docket__court=self.scotus,
                docket__source=Docket.SCRAPER,
            ).docket
            documents = [
                SCOTUSDocumentFactory(docket_entry__docket=docket)
                for _ in range(2)
            ]
        return docket, [ES_CHILD_ID(doc.pk).SCOTUS for doc in documents]

    def hide_until_refresh(self, es_id: str) -> None:
        """Rewrite a child as a new document that searches can't see until the next refresh, like a child indexed moments before the update runs."""
        client = connections.get_connection()
        index_name = ESRECAPDocument._index._name
        hit = client.get(index=index_name, id=es_id)
        client.delete(
            index=index_name, id=es_id, routing=hit["_routing"], refresh=True
        )
        # Stop the periodic refresh, so the rewrite stays hidden until the
        # task refreshes the index itself.
        client.indices.put_settings(
            index=index_name, settings={"index": {"refresh_interval": "-1"}}
        )
        self.addCleanup(
            client.indices.put_settings,
            index=index_name,
            settings={"index": {"refresh_interval": None}},
        )
        client.index(
            index=index_name,
            id=es_id,
            routing=hit["_routing"],
            document=hit["_source"],
            refresh=False,
        )

    def test_updates_a_child_that_was_not_searchable_yet(self) -> None:
        """A child hidden from the first pass is updated by the retry, for every source's children."""
        # A docket field each source really has: SCOTUS dockets have no
        # nature of suit.
        cases = [
            (
                self.make_recap_docket,
                "nature_of_suit",
                "suitNature",
                "830 Patent",
            ),
            (
                self.make_scotus_docket,
                "case_name",
                "caseName",
                "Smith v. Jones",
            ),
        ]
        for make_docket, field, es_field, value in cases:
            with self.subTest(make_docket.__name__):
                docket, es_ids = make_docket()
                self.hide_until_refresh(es_ids[0])
                Docket.objects.filter(pk=docket.pk).update(**{field: value})

                with mock.patch("cl.search.tasks.logger.warning") as warning:
                    update_children_docs_by_query.delay(
                        ESRECAPDocument.__name__,
                        docket.pk,
                        [field],
                        {field: [es_field]},
                    )

                # Logged once, by the first pass: matched 1 of 2 children.
                warning.assert_called_once()
                self.assertEqual(warning.call_args.args[3:5], (1, 2))
                for es_id in es_ids:
                    self.assertEqual(
                        getattr(ESRECAPDocument.get(id=es_id), es_field), value
                    )

    def test_retries_once_when_the_parent_is_not_indexed_yet(self) -> None:
        """A parent missing from ES is looked up again once, and its children are updated if it's there by then."""
        docket, es_ids = self.make_recap_docket()
        Docket.objects.filter(pk=docket.pk).update(nature_of_suit="830 Patent")

        with mock.patch.object(
            DocketDocument, "exists", side_effect=[False, True]
        ):
            update_children_docs_by_query.delay(
                ESRECAPDocument.__name__,
                docket.pk,
                ["nature_of_suit"],
                NOS_FIELDS_MAP,
            )

        for es_id in es_ids:
            self.assertEqual(
                ESRECAPDocument.get(id=es_id).suitNature, "830 Patent"
            )

    def test_gives_up_when_the_parent_stays_missing(self) -> None:
        """A parent still missing after the retry ends the task without an error."""
        docket, es_ids = self.make_recap_docket()
        Docket.objects.filter(pk=docket.pk).update(nature_of_suit="830 Patent")

        with mock.patch.object(
            DocketDocument, "exists", return_value=False
        ) as exists:
            update_children_docs_by_query.delay(
                ESRECAPDocument.__name__,
                docket.pk,
                ["nature_of_suit"],
                NOS_FIELDS_MAP,
            )

        self.assertEqual(exists.call_count, 2)
        self.assertEqual(ESRECAPDocument.get(id=es_ids[0]).suitNature, "")

    def test_proceeds_past_version_conflicts(self) -> None:
        """The UpdateByQuery is told to proceed on version conflicts instead of aborting the pass."""
        docket, _ = self.make_recap_docket()

        with mock.patch.object(
            UpdateByQuery,
            "params",
            autospec=True,
            side_effect=UpdateByQuery.params,
        ) as params:
            update_children_docs_by_query.delay(
                ESRECAPDocument.__name__,
                docket.pk,
                ["nature_of_suit"],
                NOS_FIELDS_MAP,
            )

        self.assertEqual(params.call_args.kwargs["conflicts"], "proceed")

    def test_opinion_versions_are_not_expected_children(self) -> None:
        """Opinion versions, which aren't indexed, don't make a complete pass look incomplete."""
        with self.captureOnCommitCallbacks(execute=True):
            opinion = OpinionWithParentsFactory(
                cluster__docket__court=self.court
            )
            OpinionFactory(cluster=opinion.cluster, main_version=opinion)

        with mock.patch("cl.search.tasks.logger.warning") as warning:
            update_children_docs_by_query.delay(
                OpinionDocument.__name__,
                opinion.cluster.pk,
                ["case_name"],
                {"case_name": ["caseName"]},
            )

        warning.assert_not_called()
