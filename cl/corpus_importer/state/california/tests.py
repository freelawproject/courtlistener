from cl.corpus_importer.state.california.utils import (
    CACourtID,
    make_docket_number_core,
)
from cl.tests.cases import TestCase


class CaliforniaUtilsTest(TestCase):
    """Test California docket-number normalization."""

    def test_docket_number_core(self) -> None:
        """Check accepted numbers, court prefixes, and invalid input."""
        self.assertEqual(make_docket_number_core("S192014"), "s192014")
        self.assertEqual(
            make_docket_number_core(
                "S192014", court_id=CACourtID.SUPREME_COURT
            ),
            "s192014",
        )
        self.assertEqual(
            make_docket_number_core(
                "C200145", court_id=CACourtID.SUPREME_COURT
            ),
            "",
        )
        self.assertEqual(
            # pyrefly:ignore[bad-argument-type]
            make_docket_number_core("Meowdy, partner", court_id="tx"),
            "",
        )
        self.assertEqual(
            make_docket_number_core("C200145", court_id=CACourtID.THIRD_COA),
            "c200145",
        )
        self.assertEqual(
            make_docket_number_core("S198314", court_id=CACourtID.SECOND_COA),
            "",
        )
        self.assertEqual(make_docket_number_core("WR-70,849-04"), "")

        self.assertEqual(
            make_docket_number_core("Case Number: S123456"),
            "s123456",
        )
        self.assertEqual(
            make_docket_number_core(
                "Case Number: G201137; E200145",
                court_id=CACourtID.FIFTH_COA,
            ),
            "g201137",
        )

        self.assertEqual(make_docket_number_core("garbage text"), "")
