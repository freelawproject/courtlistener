"""Tests for the repercolate_documents command."""

import datetime
from unittest import mock

import time_machine
from django.core import mail
from django.core.management import call_command
from django.test import override_settings

from cl.alerts.factories import AlertFactory
from cl.alerts.models import Alert
from cl.donate.models import (
    MembershipPaymentStatus,
    NeonMembership,
    NeonMembershipLevel,
)
from cl.lib.redis_utils import get_redis_interface
from cl.search.documents import (
    DocketDocument,
    ESRECAPDocument,
    OpinionDocument,
    OpinionPercolator,
)
from cl.search.factories import (
    DocketFactory,
    OpinionClusterWithParentsFactory,
    OpinionFactory,
    RECAPDocumentFactory,
    SCOTUSDocumentFactory,
)
from cl.search.models import PRECEDENTIAL_STATUS, SEARCH_TYPES
from cl.tests.cases import ESIndexTestCase, TestCase
from cl.users.factories import UserProfileWithParentsFactory

COMMAND = "cl.alerts.management.commands.repercolate_documents"

BEFORE = datetime.datetime(2026, 12, 10, 14, 0, tzinfo=datetime.UTC)
DURING = datetime.datetime(2026, 12, 10, 17, 0, tzinfo=datetime.UTC)
AFTER = datetime.datetime(2026, 12, 10, 22, 0, tzinfo=datetime.UTC)
START = datetime.datetime(2026, 12, 10, 15, 0, tzinfo=datetime.UTC)
END = datetime.datetime(2026, 12, 10, 21, 0, tzinfo=datetime.UTC)


@mock.patch(f"{COMMAND}.CeleryThrottle")
@mock.patch(f"{COMMAND}.percolate_document")
class RepercolateDocumentsSelectionTest(TestCase):
    """Which documents the command percolates again."""

    def _run(self, **kwargs) -> None:
        """Run the command over the outage window."""
        call_command("repercolate_documents", start=START, end=END, **kwargs)

    @staticmethod
    def _percolated(mock_percolate: mock.MagicMock) -> set[tuple[type, int]]:
        """Return the (ES document class, document id) pairs percolated."""
        return {(c.args[0], c.args[1]) for c in mock_percolate.call_args_list}

    def test_selects_documents_created_in_window(
        self, mock_percolate, mock_throttle
    ) -> None:
        """Only documents created in [start, end) are percolated, for each type."""
        with time_machine.travel(BEFORE, tick=False):
            DocketFactory()
        with time_machine.travel(DURING, tick=False):
            docket = DocketFactory()
        with time_machine.travel(AFTER, tick=False):
            DocketFactory()
        with time_machine.travel(END, tick=False):
            # end is exclusive
            DocketFactory()

        self._run(types=["docket"])

        self.assertEqual(
            self._percolated(mock_percolate), {(DocketDocument, docket.pk)}
        )

    def test_skips_sealed_recap_documents(
        self, mock_percolate, mock_throttle
    ) -> None:
        """A sealed RECAP document must not trigger alerts."""
        with time_machine.travel(DURING, tick=False):
            rd = RECAPDocumentFactory()
            RECAPDocumentFactory(is_sealed=True)

        self._run(types=["recap-document"])

        self.assertEqual(
            self._percolated(mock_percolate), {(ESRECAPDocument, rd.pk)}
        )

    def test_percolates_scotus_documents_with_recap_document_class(
        self, mock_percolate, mock_throttle
    ) -> None:
        """SCOTUS documents share the RECAP document class for percolation."""
        with time_machine.travel(DURING, tick=False):
            scotus_document = SCOTUSDocumentFactory()

        self._run(types=["scotus-document"])

        self.assertEqual(
            self._percolated(mock_percolate),
            {(ESRECAPDocument, scotus_document.pk)},
        )

    def test_only_scraped_opinions(
        self, mock_percolate, mock_throttle
    ) -> None:
        """Opinions from bulk imports must not start alerting users."""
        with time_machine.travel(DURING, tick=False):
            scraped = OpinionFactory(
                cluster=OpinionClusterWithParentsFactory(source="C")
            )
            merged = OpinionFactory(
                cluster=OpinionClusterWithParentsFactory(source="CU")
            )
            for source in ("S", "U", "R"):
                OpinionFactory(
                    cluster=OpinionClusterWithParentsFactory(source=source)
                )

        self._run(types=["opinion"])

        self.assertEqual(
            self._percolated(mock_percolate),
            {(OpinionDocument, scraped.pk), (OpinionDocument, merged.pk)},
        )

    def test_dry_run_queues_nothing(
        self, mock_percolate, mock_throttle
    ) -> None:
        """--dry-run only counts."""
        with time_machine.travel(DURING, tick=False):
            DocketFactory()

        self._run(types=["docket"], dry_run=True)

        mock_percolate.assert_not_called()

    def test_rejects_empty_window(self, mock_percolate, mock_throttle) -> None:
        """A start at or after the end percolates nothing."""
        with time_machine.travel(DURING, tick=False):
            DocketFactory()

        call_command(
            "repercolate_documents", start=END, end=START, types=["docket"]
        )

        mock_percolate.assert_not_called()


@mock.patch(
    "cl.alerts.utils.get_alerts_set_prefix",
    return_value="alert_hits_repercolate_documents",
)
@override_settings(PERCOLATOR_OPINIONS_SEARCH_ALERTS_ENABLED=True)
class RepercolateDocumentsAlertsTest(ESIndexTestCase, TestCase):
    """Percolating again sends missed alerts once, and only once."""

    @classmethod
    def setUpClass(cls) -> None:
        # The percolator indices aren't in the registry, so ESIndexTestCase
        # doesn't give them a per-class name. Use our own, or another test
        # class running in parallel can delete our alerts mid-test.
        cls.percolator_index_name = OpinionPercolator._index._name
        OpinionPercolator._index._name = "opinions_percolator_repercolate"
        super().setUpClass()

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        OpinionPercolator._index.delete(ignore=404)
        OpinionPercolator._index._name = cls.percolator_index_name

    @classmethod
    def setUpTestData(cls) -> None:
        cls.rebuild_index("alerts.Alert")
        cls.rebuild_index("search.OpinionCluster")
        cls.user_profile = UserProfileWithParentsFactory()
        NeonMembership.objects.create(
            level=NeonMembershipLevel.LEGACY,
            user=cls.user_profile.user,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
        )

    def setUp(self) -> None:
        OpinionPercolator._index.delete(ignore=404)
        OpinionPercolator.init()
        r = get_redis_interface("CACHE")
        if keys := r.keys("alert_hits_repercolate_documents:*"):
            r.delete(*keys)

    def test_sends_missed_alert_once(self, mock_prefix) -> None:
        """A document whose percolation was missed alerts once, even if the command runs twice."""
        with self.captureOnCommitCallbacks(execute=True):
            AlertFactory(
                user=self.user_profile.user,
                rate=Alert.REAL_TIME,
                name="Missed alert",
                query='q="Quixotic Pelican"&type=o',
                alert_type=SEARCH_TYPES.OPINION,
            )

        # Opinions aren't percolated on save, so creating one stands in for
        # a document whose percolation failed during an outage.
        with (
            time_machine.travel(DURING, tick=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            OpinionFactory(
                cluster=OpinionClusterWithParentsFactory(
                    source="C",
                    case_name="Quixotic Pelican v. Heron",
                    # Opinion alerts only match published opinions by
                    # default; the factory picks a status at random.
                    precedential_status=PRECEDENTIAL_STATUS.PUBLISHED,
                ),
                plain_text="Lorem ipsum",
            )

        call_command("cl_send_rt_percolator_alerts", testing_mode=True)
        self.assertEqual(
            len(mail.outbox), 0, msg="Alert sent before recovery."
        )

        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                call_command(
                    "repercolate_documents",
                    start=START,
                    end=END,
                    types=["opinion"],
                )
                call_command("cl_send_rt_percolator_alerts", testing_mode=True)
                self.assertEqual(
                    len(mail.outbox), 1, msg="Expected exactly one alert."
                )
