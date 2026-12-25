import io
import os
import re
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest import mock
lazy from collections.abc import Collection
lazy from contextlib import AbstractContextManager

import time_machine
from bs4 import BeautifulSoup
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection, transaction
from django.db.models.fields.files import FieldFile, FileField
from django.test import override_settings
from eyecite import get_citations
from eyecite.models import FullCaseCitation
from override_storage.storage import LocMemStorage
lazy from django.core.files.base import File

from cl.corpus_importer.management.commands.import_scanned_opinions import (
    REPLICA_DB_ALIAS,
    ScanCase,
    docket_numbers_disagree,
    drop_caption_period,
    drop_party_role,
    find_court_ids,
    find_existing_cluster,
    find_full_citations,
    get_case_names,
    get_citation_strings,
    get_date_argued,
    get_date_filed,
    get_docket_number,
    get_headmatter,
    get_party_name,
    get_precedential_status,
    make_opinion,
    normalize_case_name_caps,
    normalize_case_name_form,
    pair_opinions,
    parse_citations,
    parse_scan_xml,
    s3_xml_keys,
    scan_lock_keys,
    update_docket_from_scan,
)
from cl.lib.model_helpers import make_docket_number_core
from cl.lib.storage import ScanningFinalXmlStorage, get_name_by_incrementing
from cl.lib.url_utils import BASE_URL
from cl.people_db.factories import PersonFactory, PositionFactory
from cl.people_db.models import GRANULARITY_DAY, Person
from cl.search.cluster_sources import ClusterSources
from cl.search.documents import ES_CHILD_ID, OpinionDocument
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    OpinionClusterFactory,
    OpinionFactory,
    OpinionsCitedByRECAPDocumentFactory,
    OpinionWithParentsFactory,
    ParentheticalFactory,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    Citation,
    Court,
    Docket,
    Opinion,
    OpinionCluster,
    OpinionContent,
    OpinionJoinedBy,
    OpinionsCited,
    ParentheticalGroup,
)
from cl.tests.cases import SimpleTestCase, TestCase

COMMAND_MODULE = (
    "cl.corpus_importer.management.commands.import_scanned_opinions"
)
IMPORT_TASK = f"{COMMAND_MODULE}.import_scanned_opinion_file"
CITATIONS_TASK = (
    f"{COMMAND_MODULE}.find_citations_and_parentheticals_for_opinion_by_pks"
)
SCAN_XML_PATH = Path(__file__).parent / "test_assets" / "scanned_opinion.xml"


def make_soup(xml: str) -> BeautifulSoup:
    """Parse XML the same way the importer does."""
    return BeautifulSoup(xml, "lxml-xml")


def empty_scan_storage() -> AbstractContextManager[Any]:
    """Empty the stored scan XML files, and restore them on exit.

    The in-memory storage of the test runner keeps files between tests, and
    after a database rollback, and a name that is taken gets a number added.

    Returns:
        The context manager.
    """
    field = cast(
        "FileField", OpinionCluster._meta.get_field("filepath_xml_scan")
    )
    return mock.patch.dict(
        cast("LocMemStorage", field.storage).cache, clear=True
    )


LOCMEM_OPEN = LocMemStorage._open


def open_like_s3(storage: LocMemStorage, name: str, mode: str = "rb") -> File:
    """Open a file of the in-memory storage, failing like S3 when it's missing.

    The in-memory storage raises an AttributeError instead of the
    FileNotFoundError of S3, which the import expects.
    """
    if "r" in mode and not storage.exists(name):
        raise FileNotFoundError(name)
    return LOCMEM_OPEN(storage, name, mode)


class ScanXmlHelpersTest(SimpleTestCase):
    """Tests for the scanning project final XML parsing helpers."""

    def test_normalize_case_name_caps(self) -> None:
        """Are words printed in caps titlecased, keeping acronyms?"""
        cases = [
            (
                "Larry B. MERRITT v. STATE of Florida",
                "Larry B. Merritt v. State of Florida",
            ),
            ("In re ESTATE OF John SMITH", "In re Estate of John Smith"),
            ("IN RE ESTATE OF John SMITH", "In re Estate of John Smith"),
            ("Robert LEE v. Bobby COX", "Robert Lee v. Bobby Cox"),
            ("ACME LLC v. John DOE", "Acme LLC v. John Doe"),
            ("USA v. ONE 1990 FORD", "USA v. One 1990 Ford"),
            (
                "Mary O'BRIEN v. STATE'S ATTORNEY",
                "Mary O'Brien v. State's Attorney",
            ),
            (
                "Ann SMITH-JONES v. John McDONALD",
                "Ann Smith-Jones v. John McDonald",
            ),
            ("Jane Roe v. Richard Roe", "Jane Roe v. Richard Roe"),
            ("Mary JONES, JR. v. STATE", "Mary Jones, Jr. v. State"),
            (
                "ST. PAUL FIRE & MARINE INS. CO. v. SMITH",
                "St. Paul Fire & Marine Ins. Co. v. Smith",
            ),
            ("MRS. SMITH v. JONES", "Mrs. Smith v. Jones"),
            ("MR. SMITH v. DR. JONES", "Mr. Smith v. Dr. Jones"),
            ("MS. SMITH v. ACME CO., LTD.", "Ms. Smith v. Acme Co., Ltd."),
            (
                "CITY OF FT. LAUDERDALE v. MT. SINAI",
                "City of Ft. Lauderdale v. Mt. Sinai",
            ),
            ("STATE ex rel. SMITH v. JONES", "State ex rel. Smith v. Jones"),
            ("STATE EX REL. SMITH v. JONES", "State ex rel. Smith v. Jones"),
            ("HENRY VIII v. John DOE", "Henry VIII v. John Doe"),
            ("CIVIL SERVICE v. DOE", "Civil Service v. Doe"),
            ("Betzaida SANTOS-PAGÁN v. DOE", "Betzaida Santos-Pagán v. Doe"),
            # A capital "A" that ends or starts a party isn't the article
            (
                "STUDENT A v. SAN FRANCISCO UNIFIED SCHOOL DISTRICT",
                "Student A v. San Francisco Unified School District",
            ),
            (
                "STATE EX REL. RELATORS LISTED IN EXHIBIT A v. KUBICKI",
                "State ex rel. Relators Listed in Exhibit A v. Kubicki",
            ),
            (
                "STUDENT A, BY AND THROUGH PARENT A, her Guardian",
                "Student A, by and Through Parent A, Her Guardian",
            ),
            (
                "BANDY v. A PERFECT FIT FOR YOU, INC.",
                "Bandy v. A Perfect Fit for You, Inc.",
            ),
            (
                "STUDENT A V. STATE OF FLORIDA",
                "Student A v. State of Florida",
            ),
            (
                "STUDENT A Appellant v. STATE OF FLORIDA",
                "Student A Appellant v. State of Florida",
            ),
            # nor is one printed after a word that isn't in capitals
            (
                "Gregory A Marx, Jr. v. ARTISAN CAPITAL GROUP, LLC",
                "Gregory A Marx, Jr. v. Artisan Capital Group, LLC",
            ),
            # Between words in capitals it is
            ("In the MATTER OF A MINOR", "In the Matter of a Minor"),
            (
                "JUST A GARDEN CENTER LLC v. John DOE",
                "Just a Garden Center LLC v. John Doe",
            ),
            # The initial after a hyphen
            ("Z.S. v. L.G.-S.", "Z.S. v. L.G.-S."),
            ("M.L.-S.F. v. J.S.F.", "M.L.-S.F. v. J.S.F."),
            # Abbreviations without vowels, only before a period
            (
                "STATE EX REL. TJADEN v. GEAUGA CTY. BD. OF ELECTIONS",
                "State ex rel. Tjaden v. Geauga Cty. Bd. of Elections",
            ),
            (
                "STATE EX REL. CTR. FOR MEDIA & DEMOCRACY v. YOST",
                "State ex rel. Ctr. for Media & Democracy v. Yost",
            ),
            (
                "Pastori M. BALELE v. CT SYSTEMS CORPORATION",
                "Pastori M. Balele v. CT Systems Corporation",
            ),
            # Acronyms stay, and so do New York's doubled initials
            (
                "RICHMOND AMERICAN HOMES OF MD. v. MARC",
                "Richmond American Homes of MD. v. Marc",
            ),
            (
                "In the Matter of MARIO W.W. v. KRISTIN XX.",
                "In the Matter of Mario W.W. v. Kristin XX.",
            ),
            (
                "GEICO INS. CO. v. GLENDALE BODY SHOP, INC.",
                "GEICO Ins. Co. v. Glendale Body Shop, Inc.",
            ),
            ("KRAUSE v. UCBR", "Krause v. UCBR"),
            # A name that is only acronyms and initials
            ("PLCB v. UCBR", "PLCB v. UCBR"),
            ("LLC v. USA", "LLC v. USA"),
            ("LLC V. USA", "LLC v. USA"),
            ("S.B. v. L.M.-H.", "S.B. v. L.M.-H."),
        ]
        for case_name, expected in cases:
            with self.subTest(case_name=case_name):
                self.assertEqual(normalize_case_name_caps(case_name), expected)

    def test_pair_opinions(self) -> None:
        """Are opinions paired by author and text, and only one-to-one?"""
        with SCAN_XML_PATH.open(encoding="utf-8") as f:
            lead_opinion = make_soup(f.read()).select_one("opinion")
        if lead_opinion is None:
            self.fail("The test XML must have an opinion")
        lead_text = lead_opinion.get_text(" ")
        dissent_text = (
            "I respectfully dissent. The record shows the trial court "
            "attached the portions of the record that refute each claim, "
            "and the state's confession of error does not bind this court. "
            "I would affirm the summary denial of the motion."
        )

        def opinion(author_str: str, text: str) -> Opinion:
            return Opinion(author_str=author_str, plain_text=text)

        lead, dissent = (
            opinion("Gerber", lead_text),
            opinion("Warner", dissent_text),
        )
        # OCR text with small differences from the court's text
        scan_lead = opinion("Gerber", lead_text.replace("the", "tbe", 10))
        scan_dissent = opinion("Warner", dissent_text)
        cases = [
            (
                "by author and text",
                [lead, dissent],
                [scan_dissent, scan_lead],
                [(lead, scan_lead), (dissent, scan_dissent)],
            ),
            (
                "same text, other author",
                [lead, dissent],
                [opinion("Klein", lead_text), scan_dissent],
                None,
            ),
            (
                "same author, other text",
                [lead, dissent],
                [opinion("Gerber", dissent_text), scan_dissent],
                None,
            ),
            (
                "unknown author",
                [opinion("", lead_text), dissent],
                [opinion("", lead_text), scan_dissent],
                None,
            ),
            (
                "per curiam",
                [opinion("Per Curiam", lead_text), dissent],
                [opinion("Per Curiam", lead_text), scan_dissent],
                [
                    (
                        opinion("Per Curiam", ""),
                        opinion("Per Curiam", lead_text),
                    ),
                    (dissent, scan_dissent),
                ],
            ),
            ("missing opinion", [lead, dissent], [scan_lead], None),
        ]
        for message, cl_opinions, scan_opinions, expected in cases:
            with self.subTest(message):
                pairs = pair_opinions(cl_opinions, scan_opinions)
                if expected is None:
                    self.assertIsNone(pairs)
                    continue
                self.assertIsNotNone(pairs)
                self.assertEqual(
                    [
                        (cl.author_str, scan.author_str, scan.plain_text[:20])
                        for cl, scan in pairs or []
                    ],
                    [
                        (cl.author_str, scan.author_str, scan.plain_text[:20])
                        for cl, scan in expected
                    ],
                )

    def test_drop_caption_period(self) -> None:
        """Is only the period that ends a caption dropped from a name?"""
        dropped = [
            "United States.",
            "John F. Kennedy.",
            "Provident Life and Accident Insurance Company.",
            "Cuyahoga Cty. Court of Common Pleas.",
            "Hee W. Kim & Others.",
            # A word, not the plural of "Corp."
            "United States Marine Corps.",
            # An acronym without periods isn't an abbreviation
            "Seaport Capital Partners, LLC.",
            "Smith & Jones, LLP.",
            "Smith Law, PLLC.",
        ]
        # Abbreviations and initials keep their period
        kept = [
            "Seaport Capital Partners, L.L.C.",
            "Theodore Koss, Jr.",
            "Acme, Inc.",
            "Acme Ltd.",
            "Acme Corp.",
            "M. L.",
            "Kristin XX.",
            "Lucas Cty. Bd. of Commrs.",
            "Ohio Dept. of Rehab. & Corr.",
            "Trumbull Cty. Corr. Inst.",
            "Bur. of Workers' Comp.",
            "Ashtabula Cty. Democratic Party Executive Commt.",
            "Lorain Cty. Pros. Atty.",
            "Ohio Dept. of Transp.",
            "Cleveland Clinic Found.",
            "Aramark Food Serv.",
        ]
        cases = [(name, name[:-1]) for name in dropped] + [
            (name, name) for name in kept
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(drop_caption_period(name), expected)

    def test_normalize_case_name_form(self) -> None:
        """Is a case name rewritten in the form CourtListener uses?"""
        cases = [
            # The colon that reporters print after the opening words
            ("In re: Kelly Rae Englert", "In re Kelly Rae Englert"),
            ("In the Matter Of: J.C.", "In the Matter of J.C."),
            (
                "Ex parte: Rush Miller Herrington",
                "Ex parte Rush Miller Herrington",
            ),
            # and in the middle of the name
            (
                "In re the Termination of the Parent-Child Relationship Of: "
                "L.G. v. Indiana Department of Child Services",
                "In re Termination of the Parent-Child Relationship of L.G. "
                "v. Indiana Department of Child Services",
            ),
            (
                "Termination of Parental Rights To: M.A.M., Jr.",
                "Termination of Parental Rights to M.A.M., Jr.",
            ),
            (
                "In the Matter of the Parental Rights as To: I. M. H. v. "
                "Clark County Department of Family Services",
                "In the Matter of the Parental Rights as to I. M. H. v. "
                "Clark County Department of Family Services",
            ),
            (
                "In the Matter of the Vulnerable Adult Petition For: Harold "
                "Malnes",
                "In the Matter of the Vulnerable Adult Petition for Harold "
                "Malnes",
            ),
            ("In re: Adopt. Of: K.R.G.", "In re Adopt. of K.R.G."),
            # `titlecase` capitalizes the word after a colon
            (
                "In the Matter Of: The Adoption Of: O.J.B.",
                "In the Matter of the Adoption of O.J.B.",
            ),
            ("In re: The McClatchy Co., LLC", "In re McClatchy Co., LLC"),
            # A colon that ends a side
            (
                "In the Matter of the Mental Commitment of T.A.L.: v. T.A.L.",
                "In the Matter of the Mental Commitment of T.A.L. v. T.A.L.",
            ),
            ("Youssef Hoballah v. Virginia:", "Youssef Hoballah v. Virginia"),
            # Other colons stay
            (
                "Termination: P.P. v. Indiana Department of Child Services",
                "Termination: P.P. v. Indiana Department of Child Services",
            ),
            ("In-Re: Olander R. Bynum", "In re Olander R. Bynum"),
            ("In-Re Smith", "In re Smith"),
            (
                "Maria Caridad Negrin v. in Re: Estate of Rafaela Gonzalez",
                "Maria Caridad Negrin v. In re Estate of Rafaela Gonzalez",
            ),
            (
                "In re the Marriage of Lauren Ashley Deery and John James "
                "Deery",
                "In re Marriage of Lauren Ashley Deery and John James Deery",
            ),
            # California's habeas corpus captions
            ("Kowalczyk on H.C.", "In re Kowalczyk"),
            ("Howerton on H.C. S261157", "In re Howerton"),
            ("L.D. v. H.C. and J.C.", "L.D. v. H.C. and J.C."),
            # Alabama prints the case below after an "Ex parte" caption
            (
                "Ex parte State (In re: State v. Toriano Neely)",
                "Ex parte State",
            ),
            (
                "Ex parte State of Alabama (In re: Ex parte John Grant (In "
                "re: State of Alabama v. John Grant))",
                "Ex parte State of Alabama",
            ),
            (
                "Ex parte Se Property Holdings, LLC v. David L. Harrell)",
                "Ex parte Se Property Holdings, LLC",
            ),
            (
                "Ex parte Michael Robert Burns",
                "Ex parte Michael Robert Burns",
            ),
            ("Ex parte Richard V. Spencer", "Ex parte Richard V. Spencer"),
            # A name in CourtListener's form stays as it is
            (
                "Cody Allan Kotrc v. State of Wyoming",
                "Cody Allan Kotrc v. State of Wyoming",
            ),
            (
                "State ex rel. Smith v. Trustee for Jones",
                "State ex rel. Smith v. Trustee for Jones",
            ),
        ]
        for case_name, expected in cases:
            with self.subTest(case_name=case_name):
                self.assertEqual(normalize_case_name_form(case_name), expected)

    def test_drop_party_role(self) -> None:
        """Is the role after a party's name dropped, without a comma too?"""
        cases = [
            (
                "Larry D. BLANTON, Jr. Appellant-Defendant",
                "Larry D. BLANTON, Jr.",
            ),
            ("Frank ROSSOTTO Appellant/Petitioner", "Frank ROSSOTTO"),
            ("STATE of Indiana Appellee-Plaintiff.", "STATE of Indiana"),
            ("STATE of New Jersey Plaintiff", "STATE of New Jersey"),
            (
                "Rodney Fitzgerald JACKSON Applicant-Appellant",
                "Rodney Fitzgerald JACKSON",
            ),
            ("Steven DOWDY Appellant/ Cross-Appellee", "Steven DOWDY"),
            ("Lual Marko DENG Plaintiff—Appellant", "Lual Marko DENG"),
            ("John SMITH Appellant / Petitioner", "John SMITH"),
            ("Zachary Scott REED Plaintiff- Appellant", "Zachary Scott REED"),
            (
                "IN RE: Donald F. WELLINGTON Debtor.",
                "IN RE: Donald F. WELLINGTON",
            ),
            (
                "IN RE: EMERALD CASINO, INC. Debtor.",
                "IN RE: EMERALD CASINO, INC.",
            ),
            (
                "Tammy Lee TAYLOR Appellee {Petitioner below}.",
                "Tammy Lee TAYLOR",
            ),
            (
                "SCHOOL BOARD OF CONCORDIA PARISH Defendant—Intervenor "
                "Defendant—Appellant",
                "SCHOOL BOARD OF CONCORDIA PARISH",
            ),
            # Not at the end, so part of the name
            ("PETITIONER CORP.", "PETITIONER CORP."),
            (
                "In re Petitioner: The People of the State of Colorado",
                "In re Petitioner: The People of the State of Colorado",
            ),
            (
                "Plaintiffs' Steering Committee",
                "Plaintiffs' Steering Committee",
            ),
            # A party that is only a role
            ("PETITIONER", "PETITIONER"),
            ("Plaintiff-Respondent", "Plaintiff-Respondent"),
            ("Applicant / Counter-Applicant", "Applicant / Counter-Applicant"),
            (
                "PETITIONER Petitioner-Respondent",
                "PETITIONER Petitioner-Respondent",
            ),
            # The role completes the name
            (
                "In the MATTER OF a Permit to Carry a Handgun by Applicant",
                "In the MATTER OF a Permit to Carry a Handgun by Applicant",
            ),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(drop_party_role(name), expected)

    def test_get_case_names_with_a_side_that_is_only_a_role(self) -> None:
        """Is the case name the other side alone, with an error logged?"""
        cases = [
            (
                "<parties><party>PETITIONER, Petitioner-Respondent,</party> "
                "<separator>v.</separator> <party>Michael K. GARLAND, "
                "Respondent-Appellant.</party></parties>",
                "Michael K. Garland",
            ),
            (
                "<parties><party>PETITIONER</party> <separator>v."
                "</separator> <party>Leigh A. GRINAGE</party></parties>",
                "Leigh A. Grinage",
            ),
            # Roles without a comma between them
            (
                "<parties><party>PETITIONER Petitioner-Respondent</party> "
                "<separator>v.</separator> <party>Sam RAHDER, Respondent-"
                "Appellant.</party></parties>",
                "Sam Rahder",
            ),
            (
                "<parties><party>WILMINGTON SAVINGS FUND SOCIETY</party> "
                "<separator>V,</separator> <party>Plaintiff-Respondent,"
                "</party> <party>Mitchell MINCHELLO, Defendant-Petitioner."
                "</party></parties>",
                "Wilmington Savings Fund Society",
            ),
            (
                "<parties><party>Edythe RICHBURG-HOLLIDAY, etc., "
                "Appellant(s)/Petitioner(s),</party> <separator>v."
                "</separator> <party>Appellee(s)/Respondent(s),</party>"
                "</parties>",
                "Edythe Richburg-Holliday",
            ),
        ]
        for xml, case_name in cases:
            with (
                self.subTest(xml=xml),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.assertEqual(
                    get_case_names(make_soup(xml), "1/2.xml")[0], case_name
                )
                mock_logger.error.assert_called_once()
                self.assertIn("1/2.xml", mock_logger.error.call_args.args)

        # The caption logged has the "V." initial as printed
        xml = (
            "<parties><party>PETITIONER</party> <separator>v.</separator> "
            "<party>Richard V. SPENCER</party></parties>"
        )
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.assertEqual(
                get_case_names(make_soup(xml))[0], "Richard V. Spencer"
            )
            self.assertEqual(
                mock_logger.error.call_args.args[-1],
                "PETITIONER v. Richard V. SPENCER",
            )

        # A real "V." initial is a name, and nothing is logged
        xml = (
            "<parties><party>V. M.</party> <separator>v.</separator> "
            "<party>TEXAS DEPARTMENT OF FAMILY AND PROTECTIVE SERVICES"
            "</party></parties>"
        )
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.assertEqual(
                get_case_names(make_soup(xml))[0],
                "V. M. v. Texas Department of Family and Protective Services",
            )
            mock_logger.error.assert_not_called()

    def test_get_case_names(self) -> None:
        """Is the case name made of the first party on each side?"""
        cases = [
            (
                "<parties><party>Cody Allan KOTRC, Appellant (Defendant),"
                "</party> <separator>v.</separator> <party>The STATE of "
                "Wyoming, Appellee (Plaintiff).</party></parties>",
                "Cody Allan Kotrc v. State of Wyoming",
                "Cody Allan Kotrc, Appellant (Defendant), v. the State of "
                "Wyoming, Appellee (Plaintiff)",
            ),
            (
                "<parties><party>Ashton ORR; Zaya Perysian, Plaintiffs,"
                "</party> <separator>v.</separator> <party>Donald J. TRUMP, "
                "in the Official Capacity as President; U.S. Department of "
                "State, Defendants.</party></parties>",
                "Ashton Orr v. Donald J. Trump",
                "Ashton Orr; Zaya Perysian, Plaintiffs, v. Donald J. Trump, "
                "in the Official Capacity as President; U.S. Department of "
                "State, Defendants",
            ),
            (
                "<parties><party>UNITED STATES of America, Plaintiff,</party>"
                " <separator>v.</separator> <party>Raef HAMAED, Registered "
                "Pharmacist (25-1056); Tarek Fakhuri, Defendants.</party>"
                "</parties>",
                "United States v. Raef Hamaed",
                "United States of America, Plaintiff, v. Raef Hamaed, "
                "Registered Pharmacist (25-1056); Tarek Fakhuri, Defendants",
            ),
            (
                "<parties><party>STATE of Oklahoma, EX REL. OKLAHOMA BAR "
                "ASSOCIATION, Complainant,</party> <separator>v.</separator> "
                "<party>Theodore KOSS, Jr., Respondent.</party></parties>",
                "State of Oklahoma, ex rel. Oklahoma Bar Association v. "
                "Theodore Koss, Jr.",
                "State of Oklahoma, ex rel. Oklahoma Bar Association, "
                "Complainant, v. Theodore Koss, Jr., Respondent",
            ),
            (
                "<casebody><p><party>Julie HALBOWER, TRUSTEE OF HALBOWER "
                "TRUST, Plaintiff-Appellant,</party> <separator>v.</separator>"
                " <party>ACME SERVICES, LLC, Defendant.</party></p>"
                "<opinion><party>Not a caption</party></opinion></casebody>",
                "Julie Halbower v. Acme Services, LLC",
                "Julie Halbower, Trustee of Halbower Trust, Plaintiff-"
                "Appellant, v. Acme Services, LLC, Defendant",
            ),
            (
                "<casebody><p><party><strong>UNITED STATES of America, "
                "Appellee</strong></party> <separator>v.</separator></p>"
                "<parties><party><strong>Jonathan JOHNSON, also known as "
                "Johnathan Johnson, Appellant</strong></party></parties>"
                "<opinion><p>Text</p></opinion></casebody>",
                "United States v. Jonathan Johnson",
                "United States of America, Appellee v. Jonathan Johnson, "
                "Also Known as Johnathan Johnson, Appellant",
            ),
            (
                "<parties><party>In re ESTATE OF John SMITH</party></parties>",
                "In re Estate of John Smith",
                "In re Estate of John Smith",
            ),
            # The end of the caption can be tagged inside the opinion
            (
                "<casebody><parties><party>COMMONWEALTH of Pennsylvania"
                "</party> <separator>v.</separator></parties><opinion><p>"
                "<party><strong>Freedom BEY, Appellant</strong></party></p>"
                "</opinion><opinion><party>Jane DOE</party></opinion>"
                "</casebody>",
                "Commonwealth of Pennsylvania v. Freedom Bey",
                "Commonwealth of Pennsylvania v. Freedom Bey, Appellant",
            ),
            # A party in the opinion isn't read when the side has one
            (
                "<casebody><parties><party>In re ESTATE OF John SMITH"
                "</party></parties><opinion><party>Jane DOE</party>"
                "</opinion></casebody>",
                "In re Estate of John Smith",
                "In re Estate of John Smith",
            ),
            # The separator and the other party are in the opinion
            (
                "<casebody><parties><party>BLAIR</party></parties><opinion>"
                "<p><separator>v.</separator> <party>HAMILTON CTY.</party>"
                "</p></opinion></casebody>",
                "Blair v. Hamilton Cty.",
                "Blair v. Hamilton Cty.",
            ),
            # Footnote marks and the caption's last period aren't names
            (
                "<parties><party>Julia COLE<footnotemark>1</footnotemark>"
                "</party> <separator>v.</separator> <party>Cathleen "
                "FREDERICK.<footnotemark>2</footnotemark></party></parties>",
                "Julia Cole v. Cathleen Frederick",
                "Julia Cole v. Cathleen Frederick",
            ),
            (
                "<parties><party>James RYDER, Petitioner</party> <separator>"
                "v.</separator> <party>ACME Corp.</party></parties>",
                "James Ryder v. Acme Corp.",
                "James Ryder, Petitioner v. Acme Corp.",
            ),
            (
                "<parties><party>STATE EX REL. US BANK TRUST</party> "
                "<separator>v.</separator> <party>LUCAS CTY. BD. OF COMMRS."
                "</party></parties>",
                "State ex rel. US Bank Trust v. Lucas Cty. Bd. of Commrs.",
                "State ex rel. US Bank Trust v. Lucas Cty. Bd. of Commrs.",
            ),
            (
                "<parties><party>Sheri SPEER, Petitioner</party> <separator>"
                "v.</separator> <party>SEAPORT CAPITAL PARTNERS, LLC."
                "</party></parties>",
                "Sheri Speer v. Seaport Capital Partners, LLC",
                "Sheri Speer, Petitioner v. Seaport Capital Partners, LLC",
            ),
            (
                "<parties><party>Jane DOE, Plaintiff,</party> <separator>v."
                "</separator> <party>SMITH LAW, PLLC.</party></parties>",
                "Jane Doe v. Smith Law, PLLC",
                "Jane Doe, Plaintiff, v. Smith Law, PLLC",
            ),
            # Roles without a comma before them
            (
                "<parties><party>Larry D. BLANTON, Jr. Appellant-Defendant,"
                "</party> <separator>v.</separator> <party>STATE of Indiana, "
                "Appellee-Plaintiff.</party></parties>",
                "Larry D. Blanton, Jr. v. State of Indiana",
                "Larry D. Blanton, Jr. Appellant-Defendant, v. State of "
                "Indiana, Appellee-Plaintiff",
            ),
            (
                "<parties><party>Luis DELGADO Appellant(s)/Petitioner(s),"
                "</party> <separator>v.</separator> <party>The STATE of "
                "Florida Appellee(s)/Respondent(s),</party></parties>",
                "Luis Delgado v. State of Florida",
                "Luis Delgado Appellant(s)/Petitioner(s), v. the State of "
                "Florida Appellee(s)/Respondent(s),",
            ),
            (
                "<parties><party>STATE of New Mexico Plaintiff-Petitioner,"
                "</party> <separator>v.</separator> <party>Millard Doyle "
                "YANCEY Defendant-Respondent.</party></parties>",
                "State of New Mexico v. Millard Doyle Yancey",
                "State of New Mexico Plaintiff-Petitioner, v. Millard Doyle "
                "Yancey Defendant-Respondent",
            ),
            (
                "<parties><party>James C. PARKS, Appellant {Respondent "
                "below},</party> <separator>v.</separator> <party>Tammy Lee "
                "TAYLOR Appellee {Petitioner below}.</party></parties>",
                "James C. Parks v. Tammy Lee Taylor",
                "James C. Parks, Appellant {Respondent Below}, v. Tammy Lee "
                "Taylor Appellee {Petitioner Below}",
            ),
            (
                "<parties><party>IN RE: Donald F. WELLINGTON Debtor.</party>"
                "</parties>",
                "In re Donald F. Wellington",
                "In re: Donald F. Wellington Debtor",
            ),
            # A "V." initial isn't the separator
            (
                "<parties><party>Roxann J. FRANKLIN-MASON</party> <separator>"
                "v.</separator> <party>Richard V. SPENCER</party></parties>",
                "Roxann J. Franklin-Mason v. Richard V. Spencer",
                "Roxann J. Franklin-Mason v. Richard V. Spencer",
            ),
            # A middle initial tagged as a separator
            (
                "<parties><party>Richard</party> <separator>V.</separator> "
                "<party>MOORE</party> <separator>v.</separator> <party>Tina "
                "Pendleton SHEARER</party></parties>",
                "Richard V. Moore v. Tina Pendleton Shearer",
                "Richard V. Moore v. Tina Pendleton Shearer",
            ),
            # An initial before the party's role
            (
                "<parties><party>D. V., Appellant</party> <separator>v."
                "</separator> <party>TEXAS DEPARTMENT OF FAMILY AND "
                "PROTECTIVE SERVICES, Appellee</party></parties>",
                "D. V. v. Texas Department of Family and Protective Services",
                "D. V., Appellant v. Texas Department of Family and "
                "Protective Services, Appellee",
            ),
            (
                "<parties><party>ING BANK N.V., Plaintiff,</party> "
                "<separator>v.</separator> <party>M/V TEMARA, Defendant."
                "</party></parties>",
                "Ing Bank N.V. v. M/V Temara",
                "Ing Bank N.V., Plaintiff, v. M/V Temara, Defendant",
            ),
            # The docket number of a table entry
            (
                "<parties><party>STATE</party> <separator>v.</separator> "
                "<party>Jimmy A. SEVILLA-BRIONES 254P18-4</party></parties>",
                "State v. Jimmy A. Sevilla-Briones",
                "State v. Jimmy A. Sevilla-Briones 254P18-4",
            ),
            (
                "<parties><party>TEAMSTERS LOCAL 421</party> <separator>v."
                "</separator> <party>John DOE 1</party></parties>",
                "Teamsters Local 421 v. John Doe 1",
                "Teamsters Local 421 v. John Doe 1",
            ),
            (
                "<casebody><parties><party>STATE</party> <separator>v."
                "</separator> <party>ACME HOLDINGS 2007-12345</party>"
                "</parties><docketnumber>No. 19-1234</docketnumber>"
                "</casebody>",
                "State v. Acme Holdings 2007-12345",
                "State v. Acme Holdings 2007-12345",
            ),
            (
                "<parties><party>U.S. BANK</party> <separator>v.</separator>"
                " <party>Acme Mortgage Trust 2007-12</party></parties>",
                "U.S. Bank v. Acme Mortgage Trust 2007-12",
                "U.S. Bank v. Acme Mortgage Trust 2007-12",
            ),
            # A capital "V." tagged as a separator before an empty party
            (
                "<parties><party>Richard</party> <separator>V.</separator> "
                "<party></party> <separator>v.</separator> <party>Tina "
                "SHEARER</party></parties>",
                "Richard v. Tina Shearer",
                "Richard v. Tina Shearer",
            ),
            # One-sided captions
            (
                "<parties><party>IN RE: GRAND JURY SUBPOENAS</party>"
                "</parties>",
                "In re Grand Jury Subpoenas",
                "In re: Grand Jury Subpoenas",
            ),
            (
                "<parties><party>In the MATTER OF: K.L.A. (Minor Child)"
                "</party></parties>",
                "In the Matter of K.L.A.",
                "In the Matter of: K.L.A. (Minor Child)",
            ),
            (
                "<parties><party>IN RE the MARRIAGE OF Melinda Paige "
                "BOCHNER, Appellee, and</party> <party>Eric Andrew Bochner, "
                "Appellant.</party></parties>",
                "In re Marriage of Melinda Paige Bochner",
                "In re the Marriage of Melinda Paige Bochner, Appellee, and "
                "Eric Andrew Bochner, Appellant",
            ),
            (
                "<casebody><parties><party>EX PARTE S.H.</party></parties>"
                "<p>(In re: <party>K.G.</party></p><parties><separator>v."
                "</separator> <party>S.H.)</party></parties></casebody>",
                "Ex parte S.H.",
                "Ex parte S.H. K.G. v. S.H.)",
            ),
            # An untagged separator in capitals is still the separator
            (
                "<parties><party>John DOE V. STATE of Florida</party>"
                "</parties>",
                "John Doe v. State of Florida",
                "John Doe v. State of Florida",
            ),
            (
                "<parties><party>In the Matter of DAVID V., Respondent"
                "</party></parties>",
                "In the Matter of David V.",
                "In the Matter of David V., Respondent",
            ),
            # A word hyphenated at a line break
            (
                "<parties><party>James ROMAN</party> <separator>v."
                "</separator> <party>Workers' Compensation Ap- peal Board"
                "</party></parties>",
                "James Roman v. Workers' Compensation Appeal Board",
                "James Roman v. Workers' Compensation Appeal Board",
            ),
            (
                "<parties><party>EX PARTE Dennis Wayne GREER</party>"
                "</parties>",
                "Ex parte Dennis Wayne Greer",
                "Ex parte Dennis Wayne Greer",
            ),
            # The first party left untagged before the caption
            (
                "<casebody><citation>543 P.3d 641</citation><p>COE</p>"
                "<parties><separator>v.</separator> <party>COE</party>"
                "</parties></casebody>",
                "Coe v. Coe",
                "Coe v. Coe",
            ),
            # A parallel citation before the caption isn't a party
            (
                "<casebody><p>167 Ohio St.3d 1501</p><parties><separator>v."
                "</separator> <party>ROE</party></parties></casebody>",
                "",
                "",
            ),
            # A title that stands for the parties of an Ohio table
            (
                "<casebody><p>172 Ohio St.3d 1406</p><heading>ADMINISTRATIVE "
                "ACTIONS</heading><court>Supreme Court of Ohio.</court>"
                "</casebody>",
                "Administrative Actions",
                "Administrative Actions",
            ),
            # An abbreviation that ends a party keeps its period
            (
                "<parties><party>ACME BLDGS.</party> <separator>v."
                "</separator> <party>John SMITH</party></parties>",
                "Acme Bldgs. v. John Smith",
                "Acme Bldgs. v. John Smith",
            ),
            # A "V." initial before a hyphen
            (
                "<parties><party>H.V. Appellant</party> <separator>v."
                "</separator> <party>J.V.-L.</party></parties>",
                "H.V. v. J.V.-L.",
                "H.V. Appellant v. J.V.-L.",
            ),
            # A "V." initial in an "Ex parte" caption
            (
                "<parties><party>EX PARTE Richard V. SPENCER</party>"
                "</parties>",
                "Ex parte Richard V. Spencer",
                "Ex parte Richard V. Spencer",
            ),
            # The case below is in the party of the "Ex parte" caption
            (
                "<parties><party>Ex parte State (In re: STATE</party> "
                "<separator>v.</separator> <party>Toriano NEELY)</party>"
                "</parties>",
                "Ex parte State",
                "Ex parte State (In re: State v. Toriano Neely)",
            ),
            # A colon in the middle of the name
            (
                "<parties><party>IN RE the Termination of the Parent-Child "
                "Relationship of: L.G. (Minor Child), and</party> <party>"
                "L.P.N. (Father), Appellant-Respondent,</party> <separator>"
                "v.</separator> <party>Indiana Department of Child Services,"
                " Appellee-Petitioner,</party></parties>",
                "In re Termination of the Parent-Child Relationship of L.G. "
                "v. Indiana Department of Child Services",
                "In re the Termination of the Parent-Child Relationship of: "
                "L.G. (Minor Child), and L.P.N. (Father), Appellant-"
                "Respondent, v. Indiana Department of Child Services, "
                "Appellee-Petitioner,",
            ),
            (
                "<parties><party>IN RE: ADOPT. OF: K.R.G., a Minor</party> "
                "<party>Appeal of: B.M.L., Natural Mother</party></parties>",
                "In re Adopt. of K.R.G.",
                "In re: Adopt. of: K.R.G., a Minor Appeal of: B.M.L., "
                "Natural Mother",
            ),
            # and one that ends the title printed before the parties
            (
                "<parties><party>In the MATTER OF the Mental COMMITMENT OF "
                "T.A.L.:</party> <party>Jackson County, Petitioner-"
                "Respondent,</party> <separator>v.</separator> <party>"
                "T.A.L., Respondent-Appellant.</party></parties>",
                "In the Matter of the Mental Commitment of T.A.L. v. T.A.L.",
                "In the Matter of the Mental Commitment of T.A.L.: Jackson "
                "County, Petitioner-Respondent, v. T.A.L., Respondent-"
                "Appellant",
            ),
            (
                "<parties><party>IN-RE: Olander R. BYNUM</party></parties>",
                "In re Olander R. Bynum",
                "In-Re: Olander R. Bynum",
            ),
            # California's habeas corpus captions
            (
                "<parties><party>KOWALCZYK (Gerald John) ON H.C.</party>"
                "</parties>",
                "In re Kowalczyk",
                "Kowalczyk (Gerald John) on H.C.",
            ),
            ("<casebody><heading>ORDER</heading></casebody>", "", ""),
            ("<casebody/>", "", ""),
        ]
        for xml, case_name, case_name_full in cases:
            with self.subTest(xml=xml):
                self.assertEqual(
                    get_case_names(make_soup(xml)), (case_name, case_name_full)
                )

    def test_trailing_party_roles_are_dropped(self) -> None:
        """Is a role at the end of a party dropped when no comma precedes it?

        A role word that is not at the end of the party stays.
        """
        parties = [
            (
                "Larry D. Blanton, Jr. Appellant-Defendant",
                "Larry D. Blanton, Jr.",
            ),
            ("Frank Rossotto Appellant/Petitioner", "Frank Rossotto"),
            ("Luis Delgado Appellant/Petitioner", "Luis Delgado"),
            ("State of Florida Appellee/Respondent", "State of Florida"),
            ("State of Indiana Appellee-Plaintiff", "State of Indiana"),
            ("State of New Jersey Plaintiff", "State of New Jersey"),
            (
                "State of New Mexico Plaintiff-Petitioner",
                "State of New Mexico",
            ),
            (
                "Millard Doyle Yancey Defendant-Respondent.",
                "Millard Doyle Yancey",
            ),
            (
                "Rodney Fitzgerald Jackson Applicant-Appellant",
                "Rodney Fitzgerald Jackson",
            ),
            ("Tammy Lee Taylor {Petitioner Below}.", "Tammy Lee Taylor"),
            ("Tammy Lee Taylor (Petitioner Below).", "Tammy Lee Taylor"),
            ("Jane Doe Appellants", "Jane Doe"),
            ("Jane Doe Appellant(s)", "Jane Doe"),
            ("Jane Doe Appellant/Petitioner(s)", "Jane Doe"),
            ("Jane Doe Movants", "Jane Doe"),
            ("Jane Doe Claimant", "Jane Doe"),
            ("Jane Doe Appellee\u2014Plaintiff", "Jane Doe"),
            ("Petitioner Corp.", "Petitioner Corp."),
            (
                "In re Petitioner: The People of the State of Colorado",
                "In re Petitioner: The People of the State of Colorado",
            ),
            ("Appellant-Defendant", "Appellant-Defendant"),
            ("PETITIONER", "PETITIONER"),
        ]
        for party, expected in parties:
            with self.subTest(party=party):
                self.assertEqual(get_party_name(party), expected)

        captions = [
            (
                "<parties><party>Larry D. Blanton, Jr. Appellant-Defendant"
                "</party> <separator>v.</separator> <party>State of Indiana"
                "</party></parties>",
                "Larry D. Blanton, Jr. v. State of Indiana",
            ),
            (
                "<parties><party>Frank Rossotto Appellant/Petitioner</party> "
                "<separator>v.</separator> <party>Wachovia Bank National "
                "Assoc</party></parties>",
                "Frank Rossotto v. Wachovia Bank National Assoc",
            ),
            (
                "<parties><party>Luis Delgado Appellant/Petitioner</party> "
                "<separator>v.</separator> <party>State of Florida "
                "Appellee/Respondent</party></parties>",
                "Luis Delgado v. State of Florida",
            ),
            (
                "<parties><party>Darin M. Haberkorn</party> <separator>v."
                "</separator> <party>State of Indiana Appellee-Plaintiff"
                "</party></parties>",
                "Darin M. Haberkorn v. State of Indiana",
            ),
            (
                "<parties><party>State of New Jersey Plaintiff</party> "
                "<separator>v.</separator> <party>Timothy L. Ross</party>"
                "</parties>",
                "State of New Jersey v. Timothy L. Ross",
            ),
            (
                "<parties><party>State of New Mexico Plaintiff-Petitioner"
                "</party> <separator>v.</separator> <party>Millard Doyle "
                "Yancey Defendant-Respondent.</party></parties>",
                "State of New Mexico v. Millard Doyle Yancey",
            ),
            (
                "<parties><party>Rodney Fitzgerald Jackson "
                "Applicant-Appellant</party> <separator>v.</separator> "
                "<party>State of Iowa</party></parties>",
                "Rodney Fitzgerald Jackson v. State of Iowa",
            ),
            (
                "<parties><party>James C. Parks</party> <separator>v."
                "</separator> <party>Tammy Lee Taylor {Petitioner Below}."
                "</party></parties>",
                "James C. Parks v. Tammy Lee Taylor",
            ),
            (
                "<parties><party>Petitioner Corp.</party> <separator>v."
                "</separator> <party>Acme</party></parties>",
                "Petitioner Corp. v. Acme",
            ),
            (
                "<parties><party>In re Petitioner: The People of the State "
                "of Colorado</party></parties>",
                "In re Petitioner: The People of the State of Colorado",
            ),
            # Role words inside a party name must survive ``harmonize``
            (
                "<parties><party>Brenda Garner</party> <separator>v."
                "</separator> <party>Defendant 1 and Defendant 2</party>"
                "</parties>",
                "Brenda Garner v. Defendant 1 and Defendant 2",
            ),
            (
                "<parties><party>P. Doe</party> <separator>v.</separator> "
                "<party>Unnamed Defendant No. 1</party></parties>",
                "P. Doe v. Unnamed Defendant No. 1",
            ),
        ]
        for xml, case_name in captions:
            with self.subTest(case_name=case_name):
                self.assertEqual(get_case_names(make_soup(xml))[0], case_name)

    def test_find_court_ids(self) -> None:
        """Is the court found in a text with more than its name?"""
        fifth = "United States Court of Appeals, Fifth Circuit."
        for court_text, reporter, expected in [
            # The court below is printed before the Supreme Court
            (
                "Court of Appeal of Louisiana, First Circuit. Supreme Court "
                "of the United States.",
                "S. Ct.",
                ["scotus"],
            ),
            # A page number and stray punctuation
            (
                "United States Court of Appeals, *1351 Federal Circuit.",
                "F.4th",
                ["cafc"],
            ),
            (
                "United States Court of Appeals, /Third Circuit.",
                "F.4th",
                ["ca3"],
            ),
            # A court of the caption, in caps
            (
                f"{fifth} UNITED STATES DISTRICT COURT DISTRICT OF LOUISIANA",
                "F.4th",
                ["ca5"],
            ),
            (fifth, "F.4th", ["ca5"]),
        ]:
            with self.subTest(court_text=court_text):
                self.assertEqual(
                    find_court_ids(court_text, reporter), expected
                )
        # Two courts printed alike can't be told apart
        self.assertNotEqual(
            len(
                find_court_ids(
                    "Court of Appeals of New York. Supreme Court of Ohio.",
                    "N.E.3d",
                )
            ),
            1,
        )

    def test_get_headmatter(self) -> None:
        """Is the head matter the elements before the opinions?"""
        cases = [
            (
                "<casebody><citation>1 So. 3d 1</citation>"
                '<court>A <page-number label="2">*2</page-number>Court'
                "</court><opinion><p>Text</p></opinion><p>After</p>"
                "</casebody>",
                "<headmatter>\n<citation>1 So. 3d 1</citation>\n"
                '<court>A <page-number label="2">*2</page-number>Court'
                "</court>\n</headmatter>",
            ),
            (
                "<casebody><citation>1 So. 3d 1</citation>"
                "<syllabus>Shown from its field</syllabus>"
                "<opinion><p>Text</p></opinion></casebody>",
                "<headmatter>\n<citation>1 So. 3d 1</citation>\n</headmatter>",
            ),
            (
                # The heading of the syllabus is left out, not its page
                "<casebody><citation>1 So. 3d 1</citation>"
                '<heading><page-number label="2">*2</page-number>'
                "<em>Syllabus by the Court</em></heading>"
                "<syllabus>Shown from its field</syllabus>"
                "<heading>Appeal from the Circuit Court</heading>"
                "<opinion><p>Text</p></opinion></casebody>",
                "<headmatter>\n<citation>1 So. 3d 1</citation>\n"
                '<page-number label="2">*2</page-number>\n'
                "<heading>Appeal from the Circuit Court</heading>\n"
                "</headmatter>",
            ),
            (
                # Nor the mark of the syllabus note
                "<casebody><heading>Syllabus <footnotemark>*</footnotemark>"
                "</heading><syllabus>Shown from its field</syllabus>"
                "<opinion><p>Text</p></opinion></casebody>",
                "<headmatter>\n<footnotemark>*</footnotemark>\n</headmatter>",
            ),
            (
                # A page that starts inside the syllabus is still marked
                "<casebody><citation>1 So. 3d 1</citation>"
                "<syllabus>First point</syllabus>"
                '<syllabus>Second <page-number label="2">*2</page-number>'
                "point</syllabus>"
                "<opinion><p>Text</p></opinion></casebody>",
                "<headmatter>\n<citation>1 So. 3d 1</citation>\n"
                '<page-number label="2">*2</page-number>\n</headmatter>',
            ),
            (
                # A heading with other words before the syllabus is kept
                "<casebody><heading>On Motion for Rehearing</heading>"
                "<syllabus>Shown from its field</syllabus>"
                "<opinion><p>Text</p></opinion></casebody>",
                "<headmatter>\n<heading>On Motion for Rehearing</heading>\n"
                "</headmatter>",
            ),
            (
                # So is a "Syllabus" heading with no syllabus after it
                "<casebody><heading>Syllabus</heading><court>A Court</court>"
                "<opinion><p>Text</p></opinion></casebody>",
                "<headmatter>\n<heading>Syllabus</heading>\n"
                "<court>A Court</court>\n</headmatter>",
            ),
            ("<casebody><opinion><p>Text</p></opinion></casebody>", ""),
            ("<court>No casebody</court>", ""),
        ]
        for xml, expected in cases:
            with self.subTest(xml=xml):
                self.assertEqual(get_headmatter(make_soup(xml)), expected)

    def test_get_precedential_status(self) -> None:
        """Are opinions with an unpublished reporter or notice unpublished?"""
        far_notice = "x " * 1500 + "See the unpublished opinion in Doe."
        cases = [
            (
                "<casebody><opinion><p>Text</p></opinion></casebody>",
                "1 F.4th 1",
            ),
            (
                "<casebody><opinion><p>Text</p></opinion></casebody>",
                "1 F. App'x 1",
            ),
            (
                "<casebody><heading>NOT PRECEDENTIAL</heading>"
                "<opinion><p>Text</p></opinion></casebody>",
                "1 F.4th 1",
            ),
            (
                "<casebody><opinion><p>SUMMARY ORDER</p><p>Rulings by "
                "summary order do not have precedential effect.</p>"
                "</opinion></casebody>",
                "1 F.4th 1",
            ),
            (
                "<casebody><opinion><p>We review the district court's "
                "summary order de novo.</p></opinion></casebody>",
                "1 F.4th 1",
            ),
            (
                "<casebody><opinion><p>Not for publication.</p></opinion>"
                "</casebody>",
                "1 So. 3d 1",
            ),
            (
                f"<casebody><opinion><p>{far_notice}</p></opinion></casebody>",
                "1 F.4th 1",
            ),
        ]
        expected = [
            PRECEDENTIAL_STATUS.PUBLISHED,
            PRECEDENTIAL_STATUS.UNPUBLISHED,
            PRECEDENTIAL_STATUS.UNPUBLISHED,
            PRECEDENTIAL_STATUS.UNPUBLISHED,
            PRECEDENTIAL_STATUS.PUBLISHED,
            PRECEDENTIAL_STATUS.UNPUBLISHED,
            PRECEDENTIAL_STATUS.PUBLISHED,
        ]
        for (xml, cite), status in zip(cases, expected, strict=True):
            with self.subTest(xml=xml[:80], cite=cite):
                citations = [
                    c
                    for c in get_citations(cite)
                    if isinstance(c, FullCaseCitation)
                ]
                self.assertEqual(
                    get_precedential_status(make_soup(xml), citations), status
                )

    def test_get_date_filed(self) -> None:
        """Can we parse complete decision dates and reject partial ones?"""
        cases = [
            ("<decisiondate>[May 22, 2024]</decisiondate>", date(2024, 5, 22)),
            (
                "<decisiondate>Decided Dec. 18, 2009.</decisiondate>",
                date(2009, 12, 18),
            ),
            (
                "<decisiondate>Opinion filed Sept. 3, 2024</decisiondate>",
                date(2024, 9, 3),
            ),
            ("<decisiondate>5/22/2024</decisiondate>", date(2024, 5, 22)),
            ("<decisiondate>05-22-2024</decisiondate>", date(2024, 5, 22)),
            (
                "<casebody><decisiondate>Filed:</decisiondate><otherdate>"
                "11/17/2021</otherdate><otherdate>Closed: 01/27/2022"
                "</otherdate></casebody>",
                date(2022, 1, 27),
            ),
            (
                "<casebody><disposition>Argued: January 30, 2020 Decided: "
                "July 15, 2020 Amended: July 16, 2020</disposition></casebody>",
                date(2020, 7, 15),
            ),
            (
                "<casebody><decisiondate>Signed</decisiondate><otherdate>"
                "September 23, 2024</otherdate><decisiondate>As"
                "</decisiondate><otherdate>Amended</otherdate><decisiondate>"
                "September</decisiondate><otherdate>25,</otherdate>"
                "<decisiondate>2024</decisiondate></casebody>",
                date(2024, 9, 23),
            ),
            (
                "<casebody><otherdate>FEBRUARY 14, 2020; 10:00 A.M."
                "</otherdate><decisiondate>Ordered</decisiondate><otherdate>"
                "Published: March 20,</otherdate><decisiondate>2020"
                "</decisiondate></casebody>",
                date(2020, 2, 14),
            ),
            (
                "<casebody><otherdate>Date of Accident: August 28, 2020 "
                "January 10, 2025</otherdate></casebody>",
                date(2025, 1, 10),
            ),
            ("<decisiondate>FILED 9-3-2020</decisiondate>", date(2020, 9, 3)),
            (
                "<decisiondate>Decided: 17 February 2023</decisiondate>",
                date(2023, 2, 17),
            ),
            (
                "<decisiondate>FILED, Clerk the Supreme Court, 18 Jul 2024"
                "</decisiondate>",
                date(2024, 7, 18),
            ),
            (
                "<decisiondate>DATED at Olympia, Washington, this 12th day "
                "of July, 2023.</decisiondate>",
                date(2023, 7, 12),
            ),
            (
                "<decisiondate>May 22, 2024. Rehearing Denied "
                "June 30, 2024.</decisiondate>",
                date(2024, 5, 22),
            ),
            (
                "<casebody><decisiondate>[May 22, 2024]</decisiondate>"
                "<decisiondate>[June 30, 2024]</decisiondate></casebody>",
                date(2024, 5, 22),
            ),
            (
                "<casebody><decisiondate>Undated</decisiondate>"
                "<decisiondate>June 30, 2024</decisiondate></casebody>",
                date(2024, 6, 30),
            ),
            (
                "<decisiondate>Argued Oct. 3, 2023. Decided May 22, "
                "2024.</decisiondate>",
                date(2024, 5, 22),
            ),
            (
                "<decisiondate>Rehearing Denied Jan. 5, 2010. Decided "
                "Dec. 18, 2009</decisiondate>",
                date(2009, 12, 18),
            ),
            (
                "<decisiondate>Motion for rehearing filed June 5, 2024. "
                "Decided May 22, 2024.</decisiondate>",
                date(2024, 5, 22),
            ),
            (
                "<decisiondate>Argued Oct. 3, 2023. Decided on May 22, "
                "2024.</decisiondate>",
                date(2024, 5, 22),
            ),
            (
                "<decisiondate>Submitted Oct. 3, 2023 - Decided - May 22, "
                "2024</decisiondate>",
                date(2024, 5, 22),
            ),
            (
                "<casebody><decisiondate>Argued Oct. 3, 2023</decisiondate>"
                "<decisiondate>Decided May 22, 2024</decisiondate>"
                "</casebody>",
                date(2024, 5, 22),
            ),
            ("<decisiondate>Not a date</decisiondate>", None),
            # The latest decision of a caption that prints an earlier one
            (
                "<decisiondate>Originally Argued: June 8, 2016 Originally "
                "Decided: November 20, 2017 Argued upon remand from the "
                "Supreme Court: May 27, 2020 Decided upon remand from the "
                "Supreme Court: June 22, 2020</decisiondate>",
                date(2020, 6, 22),
            ),
            (
                "<decisiondate>Argued: September 7, 2018 Decided: December "
                "10, 2018 Vacated: January 14, 2020 Reinstated: June 22, "
                "2020</decisiondate>",
                date(2020, 6, 22),
            ),
            # The date after another event's
            (
                "<decisiondate>Argued and Submitted December 14, 2023 "
                "November 21, 2024</decisiondate>",
                date(2024, 11, 21),
            ),
            # A date line tagged as something else in the caption
            (
                "<casebody><court>A Court</court><p>Argued: January 30, "
                "2020 Decided: July 15, 2020 Amended: July 16, 2020</p>"
                "<opinion><p>Decided: May 1, 1999</p></opinion></casebody>",
                date(2020, 7, 15),
            ),
            # The end of a caption in the opinion
            (
                "<casebody><opinion><p><court>Supreme Court of Ohio.</court>"
                " <decisiondate>December 26, 2023</decisiondate></p>"
                "</opinion></casebody>",
                date(2023, 12, 26),
            ),
            (
                "<casebody><heading>Signed 05/16/2022</heading></casebody>",
                date(2022, 5, 16),
            ),
            # The history has the lower court's dates
            (
                "<casebody><history>Complaint filed May 3, 2019</history>"
                "</casebody>",
                None,
            ),
            # The day a decision was released is its date
            (
                "<casebody><otherdate>Argued Oct. 3, 2023</otherdate>"
                "<otherdate>Released for Publication May 22, 2024"
                "</otherdate></casebody>",
                date(2024, 5, 22),
            ),
            (
                "<decisiondate>Argued Oct. 3, 2023. Officially released "
                "May 22, 2024</decisiondate>",
                date(2024, 5, 22),
            ),
            # The syllabus tells the events of the case
            (
                "<casebody><syllabus>The claim was filed May 3, 2019 and "
                "decided June 4, 2020 by the board.</syllabus><summary>"
                "Decided: June 4, 2020</summary><headnotes>Filed May 3, "
                "2019</headnotes></casebody>",
                None,
            ),
            # Louisiana's public domain citation has the date
            (
                "<casebody><citation>330 So. 3d 663</citation><p>2021-0202 "
                "(La.App. 1 Cir. 10/4/21)</p></casebody>",
                date(2021, 10, 4),
            ),
            # The date line run into the disposition
            (
                "<casebody><disposition>July 14, 2025 Case below, 139 F.4th "
                "63. The May 22, 2025 preliminary injunction is stayed."
                "</disposition></casebody>",
                date(2025, 7, 14),
            ),
            (
                "<casebody><disposition>The May 22, 2025 preliminary "
                "injunction is stayed.</disposition></casebody>",
                None,
            ),
            ("<court>No date here</court>", None),
        ]
        for xml, expected in cases:
            with self.subTest(xml=xml):
                self.assertEqual(
                    get_date_filed(make_soup(xml)), (expected, None)
                )

    def test_get_date_filed_approximate(self) -> None:
        """Is a caption without the decision's date given an approximate one?

        Its margin tells how far the decision can be: half a month from a
        date that stands for a month, else half a year.
        """
        month, year = timedelta(days=16), timedelta(days=184)
        cases = [
            (
                "<decisiondate>May 2019</decisiondate>",
                date(2019, 5, 15),
                month,
            ),
            (
                "<decisiondate>Signed</decisiondate><otherdate>As September "
                "2024</otherdate>",
                date(2024, 9, 15),
                month,
            ),
            (
                "<decisiondate>Feb. 30, 2024</decisiondate>",
                date(2024, 2, 15),
                month,
            ),
            (
                "<decisiondate>Ordered 2020</decisiondate>",
                date(2020, 7, 1),
                year,
            ),
            ("<decisiondate>26, 2024</decisiondate>", date(2024, 7, 1), year),
            # Only another event's date is better than none
            (
                "<decisiondate>Argued Oct. 3, 2023</decisiondate>",
                date(2023, 10, 3),
                year,
            ),
            (
                "<otherdate>Argued September 16, 2020</otherdate>",
                date(2020, 9, 16),
                year,
            ),
            (
                "<otherdate>Rehearing Granted March 3, 2020</otherdate>",
                date(2020, 3, 3),
                year,
            ),
            (
                "<otherdate>Submitted Under Third Circuit L.A.R. 34.1(a) "
                "September 26, 2024</otherdate>",
                date(2024, 9, 26),
                year,
            ),
            (
                "<decisiondate>Submitted 17, 2020</decisiondate>",
                date(2020, 7, 1),
                year,
            ),
            # Part of the decision's date comes before another event's date
            (
                "<decisiondate>Decided May 2024</decisiondate><otherdate>"
                "Argued April 30, 2024</otherdate>",
                date(2024, 5, 15),
                month,
            ),
            # A term of the court, in a date or anywhere in the caption
            (
                "<decisiondate>March Term, 2020</decisiondate>",
                date(2020, 3, 15),
                year,
            ),
            (
                "<court>Supreme Court</court><p>March Term, 2020</p>",
                date(2020, 3, 15),
                year,
            ),
            # A footnote on an earlier filing of the decision
            (
                "<opinion><footnote>This decision was originally filed as "
                "an unpublished opinion on September 16, 2020.</footnote>"
                "</opinion>",
                date(2020, 9, 16),
                year,
            ),
        ]
        for xml, expected, margin in cases:
            with self.subTest(xml=xml):
                soup = make_soup(f"<casebody>{xml}</casebody>")
                self.assertEqual(get_date_filed(soup), (expected, margin))
        for xml in [
            "<decisiondate>Filed:</decisiondate>",
            "<court>No date here</court>",
            # A footnote on another filing
            "<opinion><footnote>Plaintiff filed a lawsuit on August 7, 2019."
            "</footnote></opinion>",
        ]:
            with self.subTest(xml=xml):
                soup = make_soup(f"<casebody>{xml}</casebody>")
                self.assertEqual(get_date_filed(soup), (None, None))

    def test_get_date_argued(self) -> None:
        """Can we parse the argued date from the date elements?"""
        cases = [
            (
                "<otherdate>Argued September 18, 2025</otherdate>",
                date(2025, 9, 18),
            ),
            (
                "<otherdate>Argued and Submitted Sept. 3, 2024</otherdate>",
                date(2024, 9, 3),
            ),
            (
                "<decisiondate>Argued Oct. 3, 2023. Decided May 22, "
                "2024.</decisiondate>",
                date(2023, 10, 3),
            ),
            (
                "<casebody><otherdate>Submitted Oct. 3, 2023</otherdate>"
                "<otherdate>Argued: Nov. 6, 2023</otherdate></casebody>",
                date(2023, 11, 6),
            ),
            (
                "<casebody><otherdate>Argued Feb. 30, 2024</otherdate>"
                "<otherdate>Argued March 1, 2024</otherdate></casebody>",
                date(2024, 3, 1),
            ),
            ("<otherdate>Reargued Oct. 3, 2023</otherdate>", None),
            ("<otherdate>Re-argued Oct. 3, 2023</otherdate>", None),
            ("<otherdate>Re argued Oct. 3, 2023</otherdate>", None),
            ("<otherdate>Re- argued Oct. 3, 2023</otherdate>", None),
            (
                "<otherdate>Argued Jan. 5 and 6, 2024. Re-argued Oct. 3, "
                "2024.</otherdate>",
                None,
            ),
            (
                "<otherdate>Argued Jan. 5, 2024. Reargued Oct. 3, "
                "2024.</otherdate>",
                date(2024, 1, 5),
            ),
            ("<otherdate>Argued May 2024</otherdate>", None),
            ("<decisiondate>Decided May 22, 2024</decisiondate>", None),
            ("<history>Argued Oct. 3, 2023</history>", None),
        ]
        for xml, expected in cases:
            with self.subTest(xml=xml):
                self.assertEqual(get_date_argued(make_soup(xml)), expected)

    def test_get_citation_strings(self) -> None:
        """Are citations read from the citation elements?

        And from the caption paragraphs that are only citations, which the
        portal can leave untagged. Not from one with other words, from a
        tagged caption in a paragraph, or from the opinion.
        """
        cases = [
            (
                "<casebody><citation>388 So. 3d 7</citation>"
                "<citation>12 Fla. L. Weekly 3</citation></casebody>",
                ["388 So. 3d 7", "12 Fla. L. Weekly 3"],
            ),
            (
                "<casebody><citation>141 N.E.3d 251</citation>"
                "<p>158 Ohio St.3d 1436 2020-Ohio-877</p>"
                "<opinion><p>159 Ohio St.3d 1</p></opinion></casebody>",
                ["141 N.E.3d 251", "158 Ohio St.3d 1436 2020-Ohio-877"],
            ),
            (
                "<casebody><citation>141 N.E.3d 251</citation>"
                "<p>Affirming 123 N.E.3d 45</p>"
                "<p>2020 <party>MT 231N</party></p></casebody>",
                ["141 N.E.3d 251"],
            ),
            ("<casebody><citation> </citation></casebody>", []),
            ('<casebody firstpage="7"></casebody>', []),
        ]
        for xml, expected in cases:
            with self.subTest(xml=xml):
                self.assertEqual(
                    get_citation_strings(make_soup(xml)), expected
                )

    def test_parse_citations(self) -> None:
        """Are unparsed parts of a citation element logged as errors?"""
        cases = [
            (["388 So. 3d 1, 2024 WL 2312345"], 2, None),
            (["578 P.3d 40 (Wyo. 2025)"], 1, None),
            (["388 So. 3d 1, 5 Foo. Rptr. 9"], 1, "5 Foo. Rptr. 9"),
            (["5 Foo. Rptr. 9"], 0, "5 Foo. Rptr. 9"),
        ]
        for cite_strings, count, unparsed in cases:
            with (
                self.subTest(cite_strings=cite_strings),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                cites = parse_citations(cite_strings, "scan.xml")

                self.assertEqual(len(cites), count)
                if unparsed is None:
                    mock_logger.error.assert_not_called()
                else:
                    self.assertEqual(
                        mock_logger.error.call_args.args[-1], unparsed
                    )

    def test_get_docket_number(self) -> None:
        """Is the printed "No." prefix removed from docket numbers?"""
        cases = [
            ("<docketnumber>No. 4D2023-2459.</docketnumber>", "4D2023-2459"),
            (
                "<docketnumber>Nos. 1D22-1, 1D22-2</docketnumber>",
                "1D22-1, 1D22-2",
            ),
            ("<docketnumber>Case No. SC2024-1</docketnumber>", "SC2024-1"),
            ("<docketnumber>NOV-123</docketnumber>", "NOV-123"),
            (
                "<casebody><docketnumber>No. 1</docketnumber>"
                "<docketnumber>No. 2</docketnumber></casebody>",
                "1; 2",
            ),
            ("<casebody/>", ""),
        ]
        for xml, expected in cases:
            with self.subTest(xml=xml):
                self.assertEqual(get_docket_number(make_soup(xml)), expected)

    def test_docket_numbers_disagree(self) -> None:
        """Are docket numbers that can't be the same case told apart?

        Leniently: other formats of a number, a consolidated case that
        lists it, and a missing number aren't disagreements.
        """
        cases = [
            ("2021-0032", "2020-0032", True),
            ("4D2023-2459", "4D2023-2460", True),
            ("12", "123", True),
            ("4D2023-2459", "4D2023-2459", False),
            ("1D2019-0123", "1D19-123", False),
            ("12-01954", "12-1954", False),
            ("SC2005-7", "SC05-7", False),
            ("2021-0032; 2021-0033", "2021-0033", False),
            ("2021-0032; 2021-0033", "2021-0033, 2021-0032", False),
            (
                "2021-0032, 2021-0034",
                "2021-0031; 2021-0034 & 2021-0040",
                False,
            ),
            ("2021-0032 and 2021-0033", "2021-0040; 2021-0041", True),
            ("A-1234-19", "A-1234-19T2", False),
            # A comma inside a number
            ("121,881", "121881", False),
            ("Case No: 120,023", "120023", False),
            ("103394-0", "103,394-0", False),
            ("120,747 121,048", "120747", False),
            # Maryland's and New Jersey's terms
            ("14, Sept. Term, 2024", "14/24", False),
            ("AG No. 21, September Term, 2025", "21ag/25", False),
            ("0588 & 1253, Sept. Term, 2020", "0588/20", False),
            ("A-8 September Term 2024 089665", "A-8-24", False),
            ("15, Sept. Term, 2024", "14/24", True),
            # Digits run together, keeping a zero
            ("A23-0590", "A230590", False),
            ("A23-0373; A23-0621", "a230373", False),
            # The Florida district
            ("4D23-0002", "23-0002", False),
            ("3D21-1905", "21-1905", False),
            # A slash between numbers, not before a term
            ("19-4042/4088", "19-4088", False),
            ("18-6023/6101/6102", "18-6102", False),
            ("14/2024", "14/24", False),
            ("14/2024", "15/2024", True),
            # A lowercase Florida district
            ("1d22-1", "1D22-1", False),
            # Leading zeros don't make a short number long enough
            ("A-0001", "A-10001", True),
            # A case's own number that looks like a year
            ("A24-2030", "a242030", False),
            ("Civil Action No. 18-1907-RGA", "1:18-cv-01907", False),
            ("24-1846/1971", "24-1971", False),
            ("A24-2030", "a242031", True),
            ("1D19-3622", "4D19-2036", True),
            ("Civil Action No. RDB-21-2008", "1:21-cv-02008", False),
            # Labels between the numbers of related cases
            (
                "Civil No. 17-1619 (FAB) Criminal No. 15-748 (FAB)",
                "3:17-cv-01619",
                False,
            ),
            (
                "23-70447 (REG) Adv. Pro. No.: 24-08007 (REG)",
                "8-24-08007",
                False,
            ),
            ("22-127 c/w 22-574", "2:22-cv-00127", False),
            (
                "16-3331 Consolidated with Case No. 17-3278",
                "3:16-cv-03331",
                False,
            ),
            # The office of a federal court
            ("18 C 3", "1:18-cv-00003", False),
            ("19-42127-nhl Adv. Pro. No. 19-1098-nhl", "1-19-01098", False),
            (
                "17-11375 (BLS) Adv. Pro. 20-51004 (BLS) Civ. No. 22-009-RGA",
                "1:22-cv-00009",
                False,
            ),
            ("4:19-CV-8-FL", "4:19-cv-00007", True),
            ("1-19-0051", "1-19-0679", True),
            # A number cut after its year
            ("20 Civ", "1:20-cv-06261", False),
            ("19 Civ", "1:20-cv-06261", True),
            # A term without a space, and one that isn't in the number
            ("0137, Sept.Term, 2023", "0137/23", False),
            ("16-6-cr August Term 2019", "16-6", False),
            # A lower court's number in parentheses
            ("2021-2-Appeal. (P 17-2555)", "21-2", False),
            # A related number isn't compared with another related number
            (
                "Case No. 20-10553 Adv. No. 20-50548",
                "Case No. 20-10553 Adv. No. 20-50999",
                True,
            ),
            ("23AP-602 (C.P.C. No. 21CV-1234)", "23AP-610 (21CV-1234)", True),
            # A term never stands alone, or without it against another term
            (
                "AG No. 21, September Term, 2025",
                "AG No. 22, September Term, 2025",
                True,
            ),
            ("14, Sept. Term, 2023", "14, Sept. Term, 2024", True),
            ("14, Sept. Term, 2023", "14/24", True),
            # Real mismatches
            ("19-6528", "19-6614", True),
            ("2009-1918", "2022-0716", True),
            ("4D2023-2459", "", False),
            ("4D2023-2459", None, False),
            ("", "4D2023-2459", False),
        ]
        for scan_number, cluster_number, expected in cases:
            with self.subTest(scan=scan_number, cluster=cluster_number):
                self.assertEqual(
                    docket_numbers_disagree(scan_number, cluster_number),
                    expected,
                )

    def test_citation_as_docket_number(self) -> None:
        """Is a citation stored as the docket number compared as one?

        Oklahoma's clusters can have the neutral citation as the docket
        number, which is the scan's case only when the scan prints it too.
        """
        citations, _ = find_full_citations("548 P.3d 11, 2024 OK CIV APP 2")
        for message, cluster_number, expected in [
            ("the scan's citation", "2024 OK CIV APP 2", False),
            ("another case's citation", "2024 OK CIV APP 3", True),
        ]:
            with self.subTest(message):
                self.assertEqual(
                    docket_numbers_disagree(
                        "121,212", cluster_number, citations
                    ),
                    expected,
                )
        self.assertTrue(docket_numbers_disagree("121,212", "2024 OK 4"))

    def test_make_opinion(self) -> None:
        """Are the author, per curiam and type read from the opinion?

        An opinion without a type that a single judge wrote is a lead one.
        """
        cases = [
            (
                "<opinion><author>Gerber, J.</author></opinion>",
                "Gerber",
                False,
                Opinion.LEAD,
            ),
            (
                "<opinion><author>PER CURIAM.</author></opinion>",
                "Per Curiam",
                True,
                Opinion.COMBINED,
            ),
            (
                "<opinion><author>Per Curiam:</author></opinion>",
                "Per Curiam",
                True,
                Opinion.COMBINED,
            ),
            (
                '<opinion type="dissent"><author>WARNER, J.</author></opinion>',
                "Warner",
                False,
                Opinion.DISSENT,
            ),
            (
                "<opinion><author>Klein and Stone, JJ.</author></opinion>",
                "Klein, Stone",
                False,
                Opinion.COMBINED,
            ),
            (
                "<opinion><p>No author.</p></opinion>",
                "",
                False,
                Opinion.COMBINED,
            ),
        ]
        for xml, author_str, per_curiam, op_type in cases:
            with self.subTest(xml=xml):
                op = make_soup(xml).select_one("opinion")
                if op is None:
                    self.fail(f"No opinion in {xml}")
                opinion = make_opinion(op, cluster_id=1)
                self.assertEqual(opinion.author_str, author_str)
                self.assertEqual(opinion.per_curiam, per_curiam)
                self.assertEqual(opinion.type, op_type)
                self.assertEqual(opinion.xml_scan, xml)


class ImportScannedOpinionsTest(TestCase):
    """Tests for the import_scanned_opinions command."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(
            id="fladistctapp4", jurisdiction=Court.STATE_APPELLATE
        )
        with SCAN_XML_PATH.open(encoding="utf-8") as f:
            opinion = make_soup(f.read()).select_one("opinion")
        if opinion is None:
            raise ValueError("The test XML must have an opinion")
        cls.opinion_text = opinion.get_text(" ")
        with SCAN_XML_PATH.open(encoding="utf-8") as f:
            cls.scan_xml = f.read()

    def setUp(self) -> None:
        """Make the test storage number its files, like the scan XML's.

        The in-memory storage of the test runner adds a random suffix to a
        name that exists instead of `_1`, `_2`, etc. It also opens a missing
        file like S3 (see `open_like_s3`).
        """
        self.enterContext(
            mock.patch.object(
                LocMemStorage, "get_available_name", get_name_by_incrementing
            )
        )
        self.enterContext(
            mock.patch.object(LocMemStorage, "_open", open_like_s3)
        )
        self.enterContext(empty_scan_storage())

    def import_scan(self, **kwargs: str | bool | None) -> None:
        """Run the command over the test XML."""
        options = {
            "court_id": self.court.pk,
            "path": str(SCAN_XML_PATH),
        } | kwargs
        call_command("import_scanned_opinions", **options)

    def import_xml(self, xml: str, **kwargs: str | bool | None) -> None:
        """Run the command over an XML written to a temporary directory."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            Path(tmp_dir, "scan.xml").write_text(xml, encoding="utf-8")
            self.import_scan(path=tmp_dir, **kwargs)

    def make_matching_cluster(self, opinion_count: int = 1) -> OpinionCluster:
        """Make a court website cluster that matches the test XML."""
        docket = DocketFactory.create(
            court=self.court,
            source=Docket.SCRAPER,
            docket_number="4D2023-2459",
            case_name="Merritt v. State",
        )
        cluster = OpinionClusterFactory.create(
            docket=docket,
            case_name="Merritt v. State",
            date_filed=date(2024, 5, 22),
            source=ClusterSources.COURT_WEBSITE,
            attorneys="",
            judges="",
        )
        Citation.objects.create(
            cluster=cluster,
            volume=388,
            reporter="So. 3d",
            page="1",
            type=Citation.STATE_REGIONAL,
        )
        OpinionFactory.create_batch(
            opinion_count,
            cluster=cluster,
            plain_text=self.opinion_text,
            html="",
        )
        return cluster

    def test_scan_lock_keys(self) -> None:
        """Does an import lock its opinion, citations and docket?

        Two files sharing any of them can be the same case. The court and
        its months aren't locked, so its other imports don't wait.
        """
        scan_case = parse_scan_xml(self.scan_xml, "12.xml", self.court.pk)
        if scan_case is None:
            raise ValueError("The test XML must parse")
        self.assertEqual(
            scan_lock_keys(scan_case),
            [
                "scan_import:citation:388 So. 3d 1",
                "scan_import:docket:fladistctapp4:4D2023-2459",
                "scan_import:opinion:3593-12-",
            ],
        )

    def test_merge_checks_the_cluster_again_under_its_lock(self) -> None:
        """Is a cluster that got another scan's XML after matching skipped?

        Another import that shares no lock key with this one can merge into
        the same cluster while this one is matching.
        """
        cluster = self.make_matching_cluster()
        matched = OpinionCluster.objects.get(pk=cluster.pk)
        OpinionCluster.objects.filter(pk=cluster.pk).update(
            filepath_xml_scan="scan_xml/other.xml"
        )
        with (
            mock.patch(
                f"{COMMAND_MODULE}.find_existing_cluster", return_value=matched
            ),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
        ):
            self.import_scan()
        mock_logger.warning.assert_any_call(
            "%s (%s) matched cluster %s, which already has scan XML %s",
            str(SCAN_XML_PATH),
            "388 So. 3d 1",
            cluster.pk,
            "scan_xml/other.xml",
        )
        self.assertEqual(cluster.sub_opinions.count(), 1)

    def test_replica_match_is_read_again_from_the_default_database(
        self,
    ) -> None:
        """Is a cluster matched in the replica returned from the default?

        Saving or refreshing the replica's instance would use the replica.
        """
        cluster = self.make_matching_cluster()
        replica_cluster = OpinionCluster.objects.get(pk=cluster.pk)
        replica_cluster._state.db = REPLICA_DB_ALIAS
        scan_case = parse_scan_xml(
            self.scan_xml, str(SCAN_XML_PATH), self.court.pk
        )
        if scan_case is None:
            self.fail("The test XML must be valid")
        with mock.patch(
            f"{COMMAND_MODULE}.find_previously_imported_cases",
            return_value=replica_cluster,
        ) as mock_match:
            found = find_existing_cluster(scan_case, REPLICA_DB_ALIAS)
        self.assertEqual(mock_match.call_args.args[-1], REPLICA_DB_ALIAS)
        if found is None:
            self.fail("The cluster wasn't read from the default database")
        self.assertEqual(found, cluster)
        self.assertIsNot(found, replica_cluster)
        self.assertEqual(found._state.db, "default")

    def test_another_docket_number_is_added_as_new(self) -> None:
        """Is a scan added as new when its match has another docket number?

        The cluster may be another case, so it's left alone, the matching
        goes on without it, and an error is logged to check for duplicates.
        """
        cluster = self.make_matching_cluster()
        Docket.objects.filter(pk=cluster.docket_id).update(
            docket_number="4D2020-2459"
        )
        matched = OpinionCluster.objects.get(pk=cluster.pk)

        def find_cluster(
            scan_case: ScanCase,
            database: str,
            excluded_ids: Collection[int] = (),
        ) -> OpinionCluster | None:
            return None if matched.pk in excluded_ids else matched

        with (
            mock.patch(
                f"{COMMAND_MODULE}.find_existing_cluster",
                side_effect=find_cluster,
            ) as mock_find,
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
        ):
            self.import_scan()
        self.assertEqual(mock_find.call_count, 2)
        mock_logger.error.assert_called_once()
        self.assertIn(
            "disagrees with the clusters it matched",
            mock_logger.error.call_args.args[0],
        )
        self.assertEqual(OpinionCluster.objects.count(), 2)
        self.assertEqual(cluster.sub_opinions.count(), 1)
        cluster.refresh_from_db()
        self.assertFalse(cluster.filepath_xml_scan)

    def test_disposition_is_the_opinion_of_a_table_entry(self) -> None:
        """Is the disposition imported as the opinion when it has no text?

        A table entry prints the caption and the disposition alone. The
        disposition moves into the opinion, out of the head matter.
        """
        xml = re.sub(
            r"<opinion>.*</opinion>",
            "<disposition>Affirmed in part.</disposition>"
            "<opinion>\n  </opinion>",
            re.sub(
                r"<disposition>.*?</disposition>",
                "",
                self.scan_xml,
                flags=re.S,
            ),
            flags=re.S,
        )
        self.import_xml(xml)
        cluster = OpinionCluster.objects.get()
        self.assertIn(
            "<disposition>Affirmed in part.</disposition>",
            cluster.sub_opinions.get().xml_scan,
        )
        self.assertNotIn("Affirmed in part.", cluster.headmatter)
        self.assertEqual(cluster.disposition, "Affirmed in part.")

    def test_end_of_the_head_matter_is_the_opinion(self) -> None:
        """Is the end of the head matter the opinion when it has no text?

        A book can print an order as its caption and one more line, which
        the portal can tag as the history, the judges or a second
        `<parties>`. It moves into the opinion, out of the head matter, and
        a caption that ends with its attorneys is still skipped.
        """
        caption = re.sub(
            r"<(disposition|heading|history|attorneys)>.*?</\1>",
            "",
            self.scan_xml,
            flags=re.S,
        )
        for message, end, opinion_xml in [
            (
                "history",
                "<history>Former decision, 143 S.Ct. 354.</history>",
                "<history>Former decision, 143 S.Ct. 354.</history>",
            ),
            (
                "an order tagged as judges",
                "<p><judges>Rehearing denied. Justice Alito took</judges> "
                "no part.</p>",
                "<p><judges>Rehearing denied. Justice Alito took</judges> "
                "no part.</p>",
            ),
            (
                "an order tagged as parties",
                "<parties><party>ADMINISTRATIVELY CLOSING CASE.</party>"
                "</parties>",
                "<p>ADMINISTRATIVELY CLOSING CASE.</p>",
            ),
        ]:
            xml = re.sub(
                r"<opinion>.*</opinion>",
                f"{end}<opinion>\n  </opinion>",
                caption,
                flags=re.S,
            )
            with (
                self.subTest(message),
                transaction.atomic(),
                empty_scan_storage(),
            ):
                self.import_xml(xml)
                cluster = OpinionCluster.objects.get()
                self.assertIn(opinion_xml, cluster.sub_opinions.get().xml_scan)
                self.assertNotIn(
                    BeautifulSoup(opinion_xml, "lxml-xml").get_text(),
                    cluster.headmatter,
                )
                self.assertEqual(
                    cluster.case_name, "Larry B. Merritt v. State of Florida"
                )
                transaction.set_rollback(True)

    def test_disposition_in_a_paragraph_is_the_opinion(self) -> None:
        """Is a disposition wrapped in a paragraph imported as the opinion?

        The portal can tag only part of an order as its disposition, so the
        whole paragraph moves into the opinion.
        """
        xml = re.sub(
            r"<opinion>.*</opinion>",
            "<p><disposition>Certiorari denied.</disposition> See Rule "
            "39.8.</p><opinion>\n  </opinion>",
            re.sub(
                r"<disposition>.*?</disposition>",
                "",
                self.scan_xml,
                flags=re.S,
            ),
            flags=re.S,
        )
        self.import_xml(xml)
        cluster = OpinionCluster.objects.get()
        self.assertIn(
            "<p><disposition>Certiorari denied.</disposition> See Rule "
            "39.8.</p>",
            cluster.sub_opinions.get().xml_scan,
        )
        self.assertNotIn("Certiorari denied.", cluster.headmatter)
        self.assertEqual(cluster.disposition, "Certiorari denied.")

    def test_date_in_the_paragraph_of_a_disposition_is_read(self) -> None:
        """Is the date read from a paragraph that moves into the opinion?"""
        xml = re.sub(
            r"<opinion>.*</opinion>",
            "<opinion>\n  </opinion>",
            re.sub(
                r"<disposition>.*?</disposition>",
                "",
                self.scan_xml,
                flags=re.S,
            ),
            flags=re.S,
        ).replace(
            "<decisiondate>[May 22, 2024]</decisiondate>",
            "<p>Decided May 22, 2024. <disposition>Affirmed.</disposition>"
            "</p>",
        )
        self.import_xml(xml)
        cluster = OpinionCluster.objects.get()
        self.assertEqual(cluster.date_filed, date(2024, 5, 22))
        self.assertFalse(cluster.date_filed_is_approximate)

    def test_disposition_in_a_caption_paragraph_moves_alone(self) -> None:
        """Does a paragraph with the date stay in the head matter?

        Only its disposition becomes the opinion, so the date is still read
        and shown with the caption.
        """
        xml = re.sub(
            r"<opinion>.*</opinion>",
            "<opinion>\n  </opinion>",
            re.sub(
                r"<disposition>.*?</disposition>",
                "",
                self.scan_xml,
                flags=re.S,
            ),
            flags=re.S,
        ).replace(
            "<decisiondate>[May 22, 2024]</decisiondate>",
            "<p><decisiondate>[May 22, 2024]</decisiondate> <disposition>"
            "Affirmed.</disposition></p>",
        )
        self.import_xml(xml)
        cluster = OpinionCluster.objects.get()
        self.assertEqual(cluster.date_filed, date(2024, 5, 22))
        opinion_xml = cluster.sub_opinions.get().xml_scan
        self.assertIn("<disposition>Affirmed.</disposition>", opinion_xml)
        self.assertNotIn("decisiondate", opinion_xml)
        self.assertIn("May 22, 2024", cluster.headmatter)

    def test_import_new_case(self) -> None:
        """Does a new scanned opinion create its docket, cluster and opinion?"""
        self.import_scan()

        cluster = OpinionCluster.objects.get()
        self.assertEqual(
            cluster.case_name, "Larry B. Merritt v. State of Florida"
        )
        self.assertEqual(cluster.source, ClusterSources.SCANNING_PROJECT)
        self.assertEqual(cluster.date_filed, date(2024, 5, 22))
        self.assertIn("pro se", cluster.attorneys)
        self.assertIn("Reversed and remanded", cluster.disposition)
        self.assertIn("Palm Beach County", cluster.history)
        self.assertIn("Gerber", cluster.judges)
        self.assertRegex(
            cluster.filepath_xml_scan.name,
            r"/3593-12-388-so-3d-1(_[A-Za-z0-9]+)?\.xml$",
        )
        self.assertTrue(cluster.headmatter.startswith("<headmatter>"))
        self.assertIn("<docketnumber>", cluster.headmatter)
        self.assertIn("pro se", cluster.headmatter)
        self.assertNotIn("<opinion", cluster.headmatter)

        docket = cluster.docket
        self.assertEqual(docket.source, Docket.SCANNING_PROJECT)
        self.assertEqual(docket.court_id, self.court.pk)
        self.assertEqual(docket.docket_number, "4D2023-2459")
        # Without the printed "No.", which docket_number_core can't parse
        self.assertEqual(docket.docket_number_raw, "4D2023-2459")

        citation = Citation.objects.get(cluster=cluster)
        self.assertEqual(
            (citation.volume, citation.reporter, citation.page),
            ("388", "So. 3d", "1"),
        )

        opinion = Opinion.objects.get(cluster=cluster)
        self.assertTrue(opinion.xml_scan.startswith("<opinion>"))
        self.assertIn("confession of error", opinion.xml_scan)
        self.assertEqual(opinion.author_str, "Gerber")
        self.assertEqual(opinion.type, Opinion.LEAD)
        self.assertTrue(opinion.extracted_by_ocr)

        content = OpinionContent.objects.get(opinion=opinion)
        self.assertEqual(content.content, opinion.xml_scan)
        self.assertEqual(content.source, OpinionContent.FLP_SCANNING)
        self.assertEqual(content.extraction_type, OpinionContent.OCR_ENSEMBLE)
        self.assertTrue(content.is_main_version)
        self.assertEqual(len(content.sha1), 40)
        self.assertEqual(content.page_count, 4)

    def make_judges(self) -> dict[str, Person]:
        """Make the judges named in the test XML, sitting in its court."""
        judges = {}
        for last_name in ["Gerber", "Conner", "Forst"]:
            judges[last_name] = PersonFactory.create(
                name_last=last_name, date_dob=None, date_dod=None
            )
            PositionFactory.create(
                person=judges[last_name],
                court=self.court,
                date_start=date(2010, 1, 1),
                date_granularity_start=GRANULARITY_DAY,
            )
        return judges

    def test_judges_are_linked(self) -> None:
        """Are the author and the panel linked to people in the court?"""
        judges = self.make_judges()

        self.import_scan()

        cluster = OpinionCluster.objects.get()
        self.assertEqual(cluster.sub_opinions.get().author, judges["Gerber"])
        self.assertEqual(set(cluster.panel.all()), set(judges.values()))

    def test_logs_the_cluster_url(self) -> None:
        """Is the full URL of the new cluster logged?"""
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_scan()

        cluster = OpinionCluster.objects.get()
        message, *args = mock_logger.info.call_args[0]
        self.assertIn(
            f"{BASE_URL}{cluster.get_absolute_url()}", message % tuple(args)
        )

    def test_unpublished_scan(self) -> None:
        """Is a scan with an unpublished notice imported as unpublished?"""
        xml = self.scan_xml.replace(
            "<court>", "<heading>NOT FOR PUBLICATION</heading><court>", 1
        )

        self.import_xml(xml)

        self.assertEqual(
            OpinionCluster.objects.get().precedential_status,
            PRECEDENTIAL_STATUS.UNPUBLISHED,
        )

    def test_syllabus_is_not_in_the_headmatter(self) -> None:
        """Is the syllabus stored in its field and not in the head matter?"""
        xml = self.scan_xml.replace(
            "<court>", "<syllabus>The syllabus.</syllabus><court>", 1
        )

        self.import_xml(xml)

        cluster = OpinionCluster.objects.get()
        self.assertIn("The syllabus.", cluster.syllabus)
        self.assertNotIn("syllabus", cluster.headmatter)

    def test_import_schema_2(self) -> None:
        """Is a schema 2 file, with its syllabus under a heading, imported?"""
        xml = self.scan_xml.replace('schema="1"', 'schema="2"').replace(
            "<court>",
            '<heading><page-number label="1">*1</page-number>'
            "<em>Syllabus by the Court</em></heading>"
            "<syllabus>1. The first point.</syllabus>"
            "<syllabus>2. The second point.</syllabus><court>",
            1,
        )

        self.import_xml(xml)

        cluster = OpinionCluster.objects.get()
        self.assertEqual(
            cluster.syllabus,
            "<p>1. The first point.</p> <p>2. The second point.</p>",
        )
        self.assertNotIn("syllabus", cluster.headmatter.lower())
        self.assertIn(
            '<page-number label="1">*1</page-number>', cluster.headmatter
        )

    def test_merge_links_the_judges_it_fills(self) -> None:
        """Are the judges a merge fills in linked, keeping set authors?"""
        judges = self.make_judges()
        cluster = self.make_matching_cluster()
        opinion = cluster.sub_opinions.get()
        author = opinion.author

        self.import_scan()

        cluster.refresh_from_db()
        opinion.refresh_from_db()
        self.assertEqual(set(cluster.panel.all()), set(judges.values()))
        self.assertEqual(opinion.author, author)

        other = self.make_matching_cluster()
        OpinionCluster.objects.filter(pk=other.pk).update(judges="Klein")
        cluster.delete()
        self.import_scan()

        other.refresh_from_db()
        self.assertFalse(other.panel.exists())

    def test_overwrite(self) -> None:
        """Does --overwrite replace the XML of a scan that changed?"""
        corrected = self.scan_xml.replace(
            "confession of error", "confession of an error"
        )
        # A schema change can reorganize the head matter alone
        reorganized = self.scan_xml.replace(
            "<attorneys>Larry B. Merritt", "<attorneys> Larry B. Merritt"
        )
        # A head matter field is a case field, which the opinions lack
        new_syllabus = self.scan_xml.replace(
            "<court>", "<syllabus>The syllabus.</syllabus><court>", 1
        )
        cases = [
            ("opinion corrected", corrected, True, False, True),
            ("head matter reorganized", reorganized, False, True, True),
            ("syllabus added", new_syllabus, False, False, True),
            ("unchanged", self.scan_xml, False, False, False),
        ]
        imported_at = datetime(2026, 3, 16, 12, tzinfo=UTC)
        overwritten_at = datetime(2026, 3, 17, 12, tzinfo=UTC)
        for (
            message,
            xml,
            opinion_changed,
            headmatter_changed,
            file_changed,
        ) in cases:
            with (
                self.subTest(message),
                transaction.atomic(),
                empty_scan_storage(),
                mock.patch(
                    f"{CITATIONS_TASK}.apply_async"
                ) as mock_find_citations,
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                with time_machine.travel(imported_at, tick=False):
                    self.import_scan()
                cluster = OpinionCluster.objects.get()
                name = cluster.filepath_xml_scan.name
                opinion = cluster.sub_opinions.get()
                headmatter = cluster.headmatter
                mock_find_citations.reset_mock()

                with (
                    time_machine.travel(overwritten_at, tick=False),
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    self.import_xml(xml, overwrite=True)

                cluster.refresh_from_db()
                opinion.refresh_from_db()
                contents = opinion.contents.order_by("pk")
                self.assertEqual(
                    "an error" in opinion.xml_scan, opinion_changed
                )
                self.assertEqual(contents.count(), 2 if opinion_changed else 1)
                self.assertEqual(
                    [c.is_main_version for c in contents],
                    [False, True] if opinion_changed else [True],
                )
                # The replaced content and its opinion show the change
                changed_at = overwritten_at if opinion_changed else imported_at
                self.assertEqual(
                    [c.date_modified for c in contents],
                    [changed_at] * len(contents),
                )
                self.assertEqual(opinion.date_modified, changed_at)
                self.assertEqual(
                    opinion.contents.get(is_main_version=True).content,
                    opinion.xml_scan,
                )
                self.assertEqual(
                    cluster.headmatter != headmatter, headmatter_changed
                )
                self.assertEqual(
                    "The syllabus." in cluster.syllabus, xml == new_syllabus
                )
                self.assertEqual(
                    cluster.filepath_xml_scan.read().decode(), xml
                )
                self.assertEqual(
                    cluster.date_modified,
                    overwritten_at if file_changed else imported_at,
                )
                # A changed file is a new version, next to the previous one
                self.assertEqual(
                    cluster.filepath_xml_scan.name,
                    name.replace(".xml", "_1.xml") if file_changed else name,
                )
                with cluster.filepath_xml_scan.storage.open(name) as f:
                    self.assertEqual(f.read().decode(), self.scan_xml)
                if opinion_changed:
                    mock_find_citations.assert_called_once_with(
                        args=([opinion.pk],), queue="celery"
                    )
                else:
                    mock_find_citations.assert_not_called()
                if not file_changed:
                    self.assertIn(
                        "unchanged", mock_logger.info.call_args[0][0]
                    )
                transaction.set_rollback(True)

    def test_overwrite_without_citation_finding_clears_the_old_html(
        self,
    ) -> None:
        """Does an overwrite drop the stale html when citations are skipped?

        The opinion page shows `html_with_citations` instead of the scan
        XML, so the old one would hide the correction. Clearing it and
        saving the modification date also lets `find_citations` select the
        opinion with --no-html-with-citations and --modified-after.

        With citation finding, the html is left for the task to rebuild.
        """
        imported_at = datetime(2026, 3, 16, 12, tzinfo=UTC)
        overwritten_at = datetime(2026, 3, 17, 12, tzinfo=UTC)
        corrected = self.scan_xml.replace(
            "confession of error", "confession of an error"
        )
        for skip, expected_html in [(True, ""), (False, "<p>old text</p>")]:
            with (
                self.subTest(skip_citation_finding=skip),
                transaction.atomic(),
                empty_scan_storage(),
                mock.patch(f"{CITATIONS_TASK}.apply_async"),
            ):
                with time_machine.travel(imported_at, tick=False):
                    self.import_scan()
                    opinion = Opinion.objects.get()
                    opinion.html_with_citations = "<p>old text</p>"
                    opinion.save()

                with time_machine.travel(overwritten_at, tick=False):
                    self.import_xml(
                        corrected, overwrite=True, skip_citation_finding=skip
                    )

                opinion.refresh_from_db()
                self.assertIn("an error", opinion.xml_scan)
                self.assertEqual(opinion.html_with_citations, expected_html)
                # The date doesn't wait for the citation-finding task
                self.assertEqual(opinion.date_modified, overwritten_at)
                transaction.set_rollback(True)

    def test_overwrite_finds_the_scan_after_a_citation_correction(
        self,
    ) -> None:
        """Is a scan whose citation page was corrected found, not added?

        The cluster's citations aren't updated, so a warning names the
        corrected one for review, also when it's one of parallel citations.
        """
        parallel = self.scan_xml.replace(
            "<citation>388 So. 3d 1</citation>",
            "<citation>388 So. 3d 1</citation>"
            "<citation>2024 WL 2312345</citation>",
        )
        self.import_xml(parallel)
        cases = [
            (
                "citation corrected",
                parallel.replace("388 So. 3d 1<", "388 So. 3d 2<"),
                "388 So. 3d 2",
            ),
            (
                "parallel citation corrected",
                parallel.replace("2312345", "2312346"),
                "2024 WL 2312346",
            ),
        ]
        for label, xml, missing in cases:
            for overwrite in [False, True]:
                with (
                    self.subTest(label, overwrite=overwrite),
                    mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
                ):
                    self.import_xml(xml, overwrite=overwrite)

                    self.assertEqual(OpinionCluster.objects.count(), 1)
                    self.assertEqual(
                        sorted(str(c) for c in Citation.objects.all()),
                        ["2024 WL 2312345", "388 So. 3d 1"],
                    )
                    warned = [
                        c.args[2]
                        for c in mock_logger.warning.call_args_list
                        if "doesn't have the citations" in c.args[0]
                    ]
                    self.assertEqual(warned, [missing])

    def test_overwrites_keep_the_previous_files(self) -> None:
        """Does each overwrite store a numbered file and keep the others?

        The previous versions allow rolling a cluster back.
        """
        versions = [
            self.scan_xml,
            self.scan_xml.replace(
                "confession of error", "confession of an error"
            ),
            self.scan_xml.replace("confession of error", "confessed error"),
        ]
        self.import_scan()
        cluster = OpinionCluster.objects.get()
        name = cluster.filepath_xml_scan.name
        for xml in versions[1:]:
            self.import_xml(xml, overwrite=True)

        cluster.refresh_from_db()
        names = [name, *(name.replace(".xml", f"_{i}.xml") for i in (1, 2))]
        self.assertEqual(cluster.filepath_xml_scan.name, names[-1])
        for stored_name, xml in zip(names, versions, strict=True):
            with cluster.filepath_xml_scan.storage.open(stored_name) as f:
                self.assertEqual(f.read().decode(), xml)

    def test_overwrite_needs_the_flag_and_writes_nothing_in_dry_run(
        self,
    ) -> None:
        """Is a changed scan only overwritten with --overwrite, not dry?"""
        self.import_scan()
        corrected = self.scan_xml.replace(
            "confession of error", "confession of an error"
        )
        for options in [{}, {"overwrite": True, "dry_run": True}]:
            with (
                self.subTest(options=options),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_xml(corrected, **options)

                self.assertEqual(OpinionContent.objects.count(), 1)
                self.assertNotIn("an error", Opinion.objects.get().xml_scan)
                self.assertIn(
                    "would overwrite" if options else "already imported",
                    mock_logger.info.call_args[0][0],
                )

    def test_overwrite_keeps_head_matter_from_another_source(self) -> None:
        """Is the head matter of a merged cluster kept when it isn't the scan's?"""
        self.import_scan()
        OpinionCluster.objects.update(headmatter="<p>Harvard head matter</p>")
        reorganized = self.scan_xml.replace(
            "<attorneys>Larry B. Merritt", "<attorneys> Larry B. Merritt"
        )

        self.import_xml(reorganized, overwrite=True)

        self.assertEqual(
            OpinionCluster.objects.get().headmatter,
            "<p>Harvard head matter</p>",
        )

    def test_overwrite_adds_and_removes_the_scan_head_matter(self) -> None:
        """Does a correction add head matter to a cluster without any?

        And clear the scan's when the correction removes it. An empty head
        matter is the scan's, since the import fills it from the scan.
        """
        self.import_scan()
        scan_headmatter = OpinionCluster.objects.get().headmatter
        OpinionCluster.objects.update(headmatter="")

        with mock.patch(f"{COMMAND_MODULE}.logger"):
            self.import_scan(overwrite=True)
        self.assertEqual(
            OpinionCluster.objects.get().headmatter, scan_headmatter
        )

        with (
            mock.patch(f"{COMMAND_MODULE}.logger"),
            mock.patch(f"{COMMAND_MODULE}.get_headmatter", return_value=""),
        ):
            self.import_scan(overwrite=True)
        self.assertEqual(OpinionCluster.objects.get().headmatter, "")

    def test_overwrite_logs_a_changed_byline_for_review(self) -> None:
        """Is a corrected byline logged for review instead of applied?

        An overwrite only replaces the opinion's XML and contents.
        """
        self.import_scan()
        opinion = Opinion.objects.get()
        corrected = self.scan_xml.replace(
            "confession of error", "confession of an error"
        )
        cases = [
            ("text corrected", corrected, []),
            (
                "byline corrected",
                corrected.replace(
                    "<author>Gerber, J.</author>", "<author>Klein, J.</author>"
                ),
                ["author_str"],
            ),
        ]
        for label, xml, fields in cases:
            with (
                self.subTest(label),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_xml(xml, overwrite=True)
                warnings = [
                    c.args[1]
                    for c in mock_logger.warning.call_args_list
                    if c.args[0].startswith("The %s of opinion")
                ]
                self.assertEqual(
                    warnings, [", ".join(fields)] if fields else []
                )
                opinion.refresh_from_db()
                self.assertEqual(opinion.author_str, "Gerber")

    def test_overwrite_skipped_when_opinions_count_changed(self) -> None:
        """Is a scan whose number of opinions changed left for review?"""
        self.import_scan()

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(self.scan_with_dissent(), overwrite=True)

        self.assertEqual(Opinion.objects.count(), 1)
        self.assertEqual(OpinionContent.objects.count(), 1)
        self.assertIn("Not overwriting", mock_logger.warning.call_args[0][0])

    def test_overwrite_updates_the_corrected_case_fields(self) -> None:
        """Does an overwrite update the case fields that a correction changed?

        A case the scan made alone takes them in its cluster and docket, and
        the fields the correction didn't change keep their values.
        """
        self.import_scan()
        cluster = OpinionCluster.objects.get()
        old_core = cluster.docket.docket_number_core
        OpinionCluster.objects.update(summary="Kept summary")
        corrected = (
            self.scan_xml.replace("Larry B. MERRITT", "Larry B. MERRILL")
            .replace("No. 4D2023-2459", "No. 4D2023-2460")
            .replace("[May 22, 2024]", "[May 23, 2024]")
            .replace("Crawfordville, pro se", "Raiford, pro se")
        )

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(corrected, overwrite=True)

        cluster.refresh_from_db()
        docket = cluster.docket
        self.assertEqual(
            cluster.case_name, "Larry B. Merrill v. State of Florida"
        )
        self.assertEqual(cluster.date_filed, date(2024, 5, 23))
        self.assertIn("Raiford", cluster.attorneys)
        self.assertEqual(cluster.summary, "Kept summary")
        self.assertEqual(
            docket.case_name, "Larry B. Merrill v. State of Florida"
        )
        self.assertEqual(docket.docket_number, "4D2023-2460")
        self.assertEqual(docket.docket_number_raw, "4D2023-2460")
        # The core is derived again from the new number
        self.assertNotIn(docket.docket_number_core, ("", old_core))
        mock_logger.warning.assert_not_called()
        summaries = [
            c.args[1]
            for c in mock_logger.info.call_args_list
            if c.args[0].startswith("Overwriting")
        ]
        self.assertEqual(
            summaries,
            [
                (
                    "the head matter and the attorneys, case_name, "
                    "case_name_full, date_filed, docket_number"
                )
            ],
        )

    def test_overwrite_skips_a_merged_case_whose_match_changed(self) -> None:
        """Is a merged case left for review when its match may be wrong?

        The merge matched the scan's case name, docket number and date, so a
        correction of one, or a date the matching wouldn't accept, means the
        scan may be in another case. A smaller date correction is applied to
        the opinions, but the cluster keeps the date of its other source,
        which the merge never takes from the scan.
        """
        self.make_matching_cluster()
        self.import_scan()
        cluster = OpinionCluster.objects.get()
        OpinionCluster.objects.update(case_name="Merritt v. Florida")
        corrected_text = self.scan_xml.replace(
            "confession of error", "confession of an error"
        )
        cases = [
            (
                "case name",
                corrected_text.replace("Larry B. MERRITT", "Larry MERRILL"),
            ),
            (
                "docket number",
                corrected_text.replace("4D2023-2459", "4D2023-2460"),
            ),
            (
                "date filed",
                corrected_text.replace("[May 22, 2024]", "[May 22, 2025]"),
            ),
        ]
        for label, xml in cases:
            with (
                self.subTest(label),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_xml(xml, overwrite=True)

                self.assertEqual(
                    mock_logger.warning.call_args[0][3],
                    label.replace(" ", "_"),
                )
                self.assertIn(
                    "Not overwriting", mock_logger.warning.call_args[0][0]
                )
                self.assertNotIn(
                    "an error",
                    Opinion.objects.exclude(xml_scan="").get().xml_scan,
                )

        # A merge by citation can join a cluster with a farther date, which
        # a small correction doesn't make worse
        OpinionCluster.objects.update(date_filed=date(2024, 2, 1))
        with mock.patch(f"{COMMAND_MODULE}.logger"):
            self.import_xml(
                corrected_text.replace("[May 22, 2024]", "[May 23, 2024]"),
                overwrite=True,
            )

        cluster.refresh_from_db()
        self.assertIn(
            "an error", Opinion.objects.exclude(xml_scan="").get().xml_scan
        )
        self.assertEqual(cluster.date_filed, date(2024, 2, 1))
        self.assertEqual(cluster.case_name, "Merritt v. Florida")

    def test_overwrite_keeps_the_values_of_another_source(self) -> None:
        """Does a merged cluster keep the values the merge didn't take?

        A correction only changes the fields that still hold the scan's old
        value, or are empty, so it never writes over another source's.
        """
        self.make_matching_cluster()
        OpinionCluster.objects.update(judges="Harvard judges")
        self.import_scan()
        corrected = self.scan_xml.replace(
            "Conner and Forst", "Conner and Klein"
        ).replace("Crawfordville, pro se", "Raiford, pro se")

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(corrected, overwrite=True)

        cluster = OpinionCluster.objects.get()
        self.assertEqual(cluster.judges, "Harvard judges")
        self.assertIn("Raiford", cluster.attorneys)
        self.assertEqual(
            [c.args[1] for c in mock_logger.debug.call_args_list],
            ["judges"],
        )

        # Another source's value can equal the scan's, so a merged cluster's
        # isn't cleared, and a date the merge kept keeps its exactness
        OpinionCluster.objects.update(date_filed=date(2024, 5, 21))
        removed = re.sub(r"<attorneys>.*?</attorneys>\s*", "", corrected)
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(
                removed.replace("[May 22, 2024]", "[2024]"), overwrite=True
            )

        cluster.refresh_from_db()
        self.assertIn("Raiford", cluster.attorneys)
        self.assertEqual(cluster.date_filed, date(2024, 5, 21))
        self.assertFalse(cluster.date_filed_is_approximate)
        self.assertEqual(
            [c.args[1] for c in mock_logger.debug.call_args_list],
            ["attorneys"],
        )

    def test_overwrite_corrects_an_approximate_date(self) -> None:
        """Does an exact date clear the approximation flag of the scan's case?"""
        self.import_xml(self.scan_xml.replace("[May 22, 2024]", "[May 2024]"))
        self.assertTrue(OpinionCluster.objects.get().date_filed_is_approximate)

        with mock.patch(f"{COMMAND_MODULE}.logger"):
            self.import_scan(overwrite=True)

        cluster = OpinionCluster.objects.get()
        self.assertEqual(cluster.date_filed, date(2024, 5, 22))
        self.assertFalse(cluster.date_filed_is_approximate)

    def test_overwrite_keeps_an_edit_made_in_courtlistener(self) -> None:
        """Does a correction keep a case name staff fixed, and log it?

        The cluster and its docket keep the edit, so they agree, and each
        kept value is a warning, since the scan's case expects none.
        """
        self.import_scan()
        OpinionCluster.objects.update(case_name="Merritt v. Florida")
        Docket.objects.update(case_name="Merritt v. Florida")
        corrected = self.scan_xml.replace(
            "Larry B. MERRITT", "Larry B. MERRILL"
        )

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(corrected, overwrite=True)

        cluster = OpinionCluster.objects.get()
        self.assertEqual(cluster.case_name, "Merritt v. Florida")
        self.assertEqual(cluster.docket.case_name, "Merritt v. Florida")
        self.assertEqual(
            [
                c.args[1]
                for c in mock_logger.warning.call_args_list
                if "holds another value" in c.args[0]
            ],
            ["case_name", "case_name"],
        )

    def test_a_corrected_court_derives_the_docket_number_core_again(
        self,
    ) -> None:
        """Is the docket number core derived again when only the court changed?

        The core depends on the court, like a Florida court's.
        """
        docket = DocketFactory.create(
            court=self.court,
            docket_number="4D2023-2459",
            docket_number_raw="4D2023-2459",
            docket_number_core="",
        )
        florida_core = docket.docket_number_core
        other_court = CourtFactory.create(
            id="ca1", jurisdiction=Court.FEDERAL_APPELLATE
        )

        update_docket_from_scan(docket, {"court": other_court})

        docket.refresh_from_db()
        self.assertEqual(docket.court_id, "ca1")
        self.assertEqual(
            docket.docket_number_core, make_docket_number_core("4D2023-2459")
        )
        self.assertNotEqual(docket.docket_number_core, florida_core)

    def test_overwrite_leaves_a_shared_docket_for_review(self) -> None:
        """Is a docket with another case left alone, and logged for review?

        The cluster still takes its corrected fields.
        """
        self.import_scan()
        cluster = OpinionCluster.objects.get()
        docket_name = cluster.docket.case_name
        OpinionClusterFactory.create(docket=cluster.docket)
        corrected = self.scan_xml.replace(
            "Larry B. MERRITT", "Larry B. MERRILL"
        ).replace("No. 4D2023-2459", "No. 4D2023-2460")

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(corrected, overwrite=True)

        cluster.refresh_from_db()
        self.assertEqual(
            cluster.case_name, "Larry B. Merrill v. State of Florida"
        )
        self.assertEqual(cluster.docket.case_name, docket_name)
        self.assertEqual(cluster.docket.docket_number, "4D2023-2459")
        self.assertIn(
            "docket %s has other", mock_logger.warning.call_args[0][0]
        )

    def test_overwrite_without_the_stored_xml_keeps_the_case_fields(
        self,
    ) -> None:
        """Is a scan whose stored XML is missing overwritten without its case?

        Nothing tells which case fields the correction changed, so they are
        logged for review and only the opinions are replaced.
        """
        self.import_scan()
        cluster = OpinionCluster.objects.get()
        cluster.filepath_xml_scan.delete(save=False)
        corrected = self.scan_xml.replace(
            "confession of error", "confession of an error"
        ).replace("Larry B. MERRITT", "Larry B. MERRILL")

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(corrected, overwrite=True)

        cluster.refresh_from_db()
        self.assertIn("an error", Opinion.objects.get().xml_scan)
        self.assertEqual(
            cluster.case_name, "Larry B. Merritt v. State of Florida"
        )
        self.assertIn("Can't compare", mock_logger.warning.call_args[0][0])

    def test_reimport_is_skipped(self) -> None:
        """Is an already imported scanned opinion skipped?"""
        self.import_scan()
        self.import_scan()
        self.assertEqual(OpinionCluster.objects.count(), 1)
        self.assertEqual(Opinion.objects.count(), 1)

    def test_merge_into_existing_cluster(self) -> None:
        """Is a scanned opinion merged into a matching cluster?"""
        cluster = self.make_matching_cluster()

        self.import_scan()

        self.assertEqual(OpinionCluster.objects.count(), 1)
        self.assertEqual(Opinion.objects.count(), 2)
        self.assertEqual(Citation.objects.count(), 1)
        cluster.refresh_from_db()
        self.assertEqual(
            cluster.source,
            ClusterSources.merge_sources(
                ClusterSources.COURT_WEBSITE, ClusterSources.SCANNING_PROJECT
            ),
        )
        self.assertTrue(cluster.headmatter.startswith("<headmatter>"))
        self.assertIn("pro se", cluster.attorneys)
        self.assertIn("Gerber", cluster.judges)
        self.assertRegex(
            cluster.filepath_xml_scan.name,
            r"/3593-12-388-so-3d-1(_[A-Za-z0-9]+)?\.xml$",
        )
        self.assertEqual(
            cluster.docket.source, Docket.SCRAPER_AND_SCANNING_PROJECT
        )
        # The scan is the published version of the court website's opinion
        opinion = cluster.sub_opinions.get(main_version=None)
        self.assertEqual(
            (opinion.type, opinion.author_str), (Opinion.LEAD, "Gerber")
        )
        self.assertIn("confession of error", opinion.xml_scan)
        self.assertEqual(
            cluster.sub_opinions.exclude(pk=opinion.pk).get().main_version,
            opinion,
        )
        content = OpinionContent.objects.get(opinion=opinion)
        self.assertEqual(content.content, opinion.xml_scan)
        self.assertTrue(content.is_main_version)

    def test_merge_updates_date_modified(self) -> None:
        """Do the rows a merge changes get a new date_modified?

        Those who sync by that date, like replication partners, would
        miss the changes otherwise.
        """
        created_at = datetime(2026, 3, 16, 12, tzinfo=UTC)
        merged_at = datetime(2026, 3, 17, 12, tzinfo=UTC)
        for message, docket_source, docket_modified in [
            ("docket gets the scanning source", Docket.SCRAPER, merged_at),
            (
                "docket already has the scanning source",
                Docket.SCRAPER_AND_SCANNING_PROJECT,
                created_at,
            ),
        ]:
            with self.subTest(message), transaction.atomic():
                with time_machine.travel(created_at, tick=False):
                    cluster = self.make_matching_cluster()
                    Docket.objects.filter(pk=cluster.docket_id).update(
                        source=docket_source
                    )
                    old = cluster.sub_opinions.get()
                    older = OpinionFactory.create(
                        cluster=cluster, main_version=old
                    )
                    # Drop the docket cached with its source from before
                    cluster = OpinionCluster.objects.get(pk=cluster.pk)

                with (
                    time_machine.travel(merged_at, tick=False),
                    mock.patch(
                        f"{COMMAND_MODULE}.find_existing_cluster",
                        return_value=cluster,
                    ),
                ):
                    self.import_scan()

                scanned = cluster.sub_opinions.get(main_version=None)
                for version in (old, older):
                    version.refresh_from_db()
                    self.assertEqual(version.main_version, scanned)
                    self.assertEqual(version.date_modified, merged_at)
                cluster.refresh_from_db()
                self.assertEqual(cluster.date_modified, merged_at)
                docket = Docket.objects.get(pk=cluster.docket_id)
                self.assertEqual(
                    docket.source, Docket.SCRAPER_AND_SCANNING_PROJECT
                )
                self.assertEqual(docket.date_modified, docket_modified)
                transaction.set_rollback(True)

    def test_discarded_match_is_logged(self) -> None:
        """Is a candidate cluster that doesn't match logged with the reason?"""
        cluster = self.make_matching_cluster()
        OpinionCluster.objects.filter(pk=cluster.pk).update(
            case_name="Johnson v. Department of Revenue"
        )

        with mock.patch("cl.corpus_importer.utils.logger") as mock_logger:
            self.import_scan()

        self.assertEqual(OpinionCluster.objects.count(), 2)
        self.assertIn(
            ("Cluster %s is not a match: the %s check failed", cluster.pk),
            [call.args[:2] for call in mock_logger.debug.call_args_list],
        )

    def test_merge_sets_unknown_precedential_status(self) -> None:
        """Is only an unknown precedential status set from the scan?"""
        xml = self.scan_xml.replace(
            "<court>", "<heading>NOT FOR PUBLICATION</heading><court>", 1
        )
        for current, expected in [
            (PRECEDENTIAL_STATUS.UNKNOWN, PRECEDENTIAL_STATUS.UNPUBLISHED),
            (PRECEDENTIAL_STATUS.PUBLISHED, PRECEDENTIAL_STATUS.PUBLISHED),
        ]:
            with (
                self.subTest(current=current),
                transaction.atomic(),
                empty_scan_storage(),
            ):
                cluster = self.make_matching_cluster()
                OpinionCluster.objects.filter(pk=cluster.pk).update(
                    precedential_status=current
                )
                self.import_xml(xml)

                cluster.refresh_from_db()
                self.assertEqual(cluster.precedential_status, expected)
                transaction.set_rollback(True)

    def test_merge_logs_differing_metadata(self) -> None:
        """Are cluster values that differ from the scan kept and logged?"""
        cluster = self.make_matching_cluster()
        OpinionCluster.objects.filter(pk=cluster.pk).update(
            judges="Klein", headmatter="<p>Harvard head matter</p>"
        )

        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_scan()

        cluster.refresh_from_db()
        self.assertEqual(cluster.judges, "Klein")
        self.assertEqual(cluster.headmatter, "<p>Harvard head matter</p>")
        self.assertIn(
            "judges",
            [call.args[2] for call in mock_logger.debug.call_args_list],
        )

    def test_date_argued_is_imported(self) -> None:
        """Is the argued date of a new scanned case saved on its docket?"""
        xml = self.scan_xml.replace(
            "<decisiondate>",
            "<otherdate>Argued May 1, 2024</otherdate><decisiondate>",
            1,
        )

        self.import_xml(xml)

        docket = OpinionCluster.objects.get().docket
        self.assertEqual(docket.date_argued, date(2024, 5, 1))
        self.assertIn("Argued May 1, 2024", docket.clusters.get().other_dates)

    def test_reused_docket_keeps_its_date_argued(self) -> None:
        """Is only an empty date_argued of a reused docket filled?"""
        xml = self.scan_xml.replace(
            "<decisiondate>",
            "<otherdate>Argued May 1, 2024</otherdate><decisiondate>",
            1,
        )
        for current, expected in [
            (None, date(2024, 5, 1)),
            (date(2024, 4, 2), date(2024, 4, 2)),
        ]:
            with self.subTest(current=current), transaction.atomic():
                docket = DocketFactory.create(
                    court=self.court,
                    source=Docket.SCRAPER,
                    docket_number="4D2023-2459",
                    docket_number_raw="4D2023-2459",
                    case_name="Merritt v. State",
                    date_argued=current,
                )
                self.import_xml(xml)

                self.assertEqual(OpinionCluster.objects.get().docket, docket)
                docket.refresh_from_db()
                self.assertEqual(docket.date_argued, expected)
                transaction.set_rollback(True)

    def test_merge_fills_empty_date_argued(self) -> None:
        """Is only an empty docket date_argued filled from the scan?"""
        xml = self.scan_xml.replace(
            "<decisiondate>",
            "<otherdate>Argued May 1, 2024</otherdate><decisiondate>",
            1,
        )
        for current, expected in [
            (None, date(2024, 5, 1)),
            (date(2024, 4, 2), date(2024, 4, 2)),
        ]:
            with self.subTest(current=current), transaction.atomic():
                cluster = self.make_matching_cluster()
                Docket.objects.filter(pk=cluster.docket_id).update(
                    date_argued=current
                )
                self.import_xml(xml)

                cluster.docket.refresh_from_db()
                self.assertEqual(cluster.docket.date_argued, expected)
                transaction.set_rollback(True)

    def test_merge_keeps_the_version_author_of_the_byline(self) -> None:
        """Is the version's author kept only when the scan names that judge?"""
        for last_name, kept in [("Gerber", True), ("Klein", False)]:
            with (
                self.subTest(last_name=last_name),
                transaction.atomic(),
                empty_scan_storage(),
            ):
                cluster = self.make_matching_cluster()
                author = PersonFactory.create(name_last=last_name)
                cluster.sub_opinions.update(
                    author=author, joined_by_str="Ciklin"
                )

                self.import_scan()

                scanned = cluster.sub_opinions.get(main_version=None)
                self.assertEqual(scanned.author == author, kept)
                self.assertEqual(scanned.author_str, "Gerber")
                self.assertEqual(scanned.joined_by_str, "Ciklin")
                transaction.set_rollback(True)

    def test_merge_ignores_opinion_versions(self) -> None:
        """Are the main opinion and its versions made versions of the scan?"""
        cluster = self.make_matching_cluster()
        main_opinion = cluster.sub_opinions.get()
        version = OpinionFactory.create(
            cluster=cluster,
            plain_text=self.opinion_text,
            html="",
            main_version=main_opinion,
        )

        self.import_scan()

        scanned = cluster.sub_opinions.get(main_version=None)
        main_opinion.refresh_from_db()
        version.refresh_from_db()
        self.assertIn("confession of error", scanned.xml_scan)
        self.assertEqual(main_opinion.main_version, scanned)
        self.assertEqual(version.main_version, scanned)
        self.assertEqual(
            list(OpinionContent.objects.values_list("opinion_id", flat=True)),
            [scanned.pk],
        )

    def test_merge_skipped_when_opinions_cant_be_paired(self) -> None:
        """Is nothing merged when the opinions can't be paired?"""
        cluster = self.make_matching_cluster(opinion_count=2)
        source = cluster.source
        docket_source = cluster.docket.source

        for dry_run in [True, False]:
            with (
                self.subTest(dry_run=dry_run),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_scan(dry_run=dry_run)

                cluster.refresh_from_db()
                self.assertFalse(cluster.filepath_xml_scan)
                self.assertEqual(cluster.source, source)
                self.assertEqual(cluster.attorneys, "")
                self.assertEqual(cluster.docket.source, docket_source)
                self.assertFalse(
                    cluster.sub_opinions.exclude(xml_scan="").exists()
                )
                self.assertFalse(OpinionContent.objects.exists())
                self.assertIn(
                    "can't be paired", mock_logger.warning.call_args[0][0]
                )

    def test_import_multiple_opinions(self) -> None:
        """Is each opinion element imported as an opinion with its type?"""
        xml = self.scan_xml.replace(
            "</opinion>",
            '</opinion><opinion type="dissent"><author>WARNER, J.</author>'
            "<p>I respectfully dissent.</p></opinion>",
        )

        self.import_xml(xml)

        opinions = Opinion.objects.order_by("pk")
        self.assertEqual(
            [(o.type, o.author_str) for o in opinions],
            [(Opinion.LEAD, "Gerber"), (Opinion.DISSENT, "Warner")],
        )

    def scan_with_dissent(self) -> str:
        """The test XML with a dissent after its majority opinion."""
        return self.scan_xml.replace(
            "</opinion>",
            '</opinion><opinion type="dissent"><author>WARNER, J.</author>'
            "<p>I respectfully dissent.</p></opinion>",
        )

    def test_multiple_opinions_are_ordered(self) -> None:
        """Do the opinions of a new case get ordering keys, so they show?"""
        self.import_xml(self.scan_with_dissent())

        cluster = OpinionCluster.objects.get()
        self.assertEqual(
            [(o.ordering_key, o.type) for o in cluster.ordered_opinions],
            [(1, Opinion.LEAD), (2, Opinion.DISSENT)],
        )

    def test_merge_makes_the_combined_opinion_a_version(self) -> None:
        """Does a single cluster opinion become a version of the scan's lead?"""
        cluster = self.make_matching_cluster()
        old = cluster.sub_opinions.get()
        Opinion.objects.filter(pk=old.pk).update(
            ordering_key=1, html_with_citations="<p>Linked</p>"
        )
        joined_by = PersonFactory.create()
        OpinionJoinedBy.objects.create(opinion=old, person=joined_by)
        citing = OpinionWithParentsFactory.create()
        OpinionsCited.objects.create(citing_opinion=citing, cited_opinion=old)
        parenthetical = ParentheticalFactory.create(
            describing_opinion=citing, described_opinion=old
        )
        recap_citation = OpinionsCitedByRECAPDocumentFactory.create(
            cited_opinion=old
        )
        # An older version, e.g. merged by text similarity, keeping its key
        older = OpinionFactory.create(
            cluster=cluster, main_version=old, ordering_key=2
        )

        with (
            mock.patch(
                f"{COMMAND_MODULE}.find_existing_cluster", return_value=cluster
            ),
            mock.patch(
                f"{COMMAND_MODULE}.remove_document_from_es_index"
            ) as mock_remove,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.import_xml(self.scan_with_dissent())

        old.refresh_from_db()
        lead, dissent = cluster.ordered_opinions
        self.assertEqual(
            [
                (lead.ordering_key, lead.type),
                (dissent.ordering_key, dissent.type),
            ],
            [(1, Opinion.LEAD), (2, Opinion.DISSENT)],
        )
        self.assertEqual(old.main_version, lead)
        self.assertIsNone(old.ordering_key)
        self.assertEqual(old.html_with_citations, "")
        self.assertEqual(list(lead.joined_by.all()), [joined_by])
        self.assertEqual(
            list(
                OpinionsCited.objects.values_list(
                    "citing_opinion", "cited_opinion"
                )
            ),
            [(citing.pk, lead.pk)],
        )
        parenthetical.refresh_from_db()
        self.assertEqual(parenthetical.described_opinion, lead)
        self.assertEqual(
            list(ParentheticalGroup.objects.values_list("opinion", flat=True)),
            [lead.pk],
        )
        recap_citation.refresh_from_db()
        self.assertEqual(recap_citation.cited_opinion, lead)
        older.refresh_from_db()
        self.assertEqual(older.main_version, lead)
        self.assertIsNone(older.ordering_key)
        self.assertTrue(lead.contents.get().is_main_version)
        mock_remove.delay.assert_called_once_with(
            OpinionDocument.__name__,
            ES_CHILD_ID(old.pk).OPINION,
            cluster.pk,
        )

    def test_merge_pairs_multiple_opinions(self) -> None:
        """Does each cluster opinion become a version of its scanned one?"""
        cluster = self.make_matching_cluster()
        lead = cluster.sub_opinions.get()
        Opinion.objects.filter(pk=lead.pk).update(
            type=Opinion.COMBINED, author_str="Gerber", ordering_key=1
        )
        dissent = OpinionFactory.create(
            cluster=cluster,
            type=Opinion.DISSENT,
            author_str="Warner",
            plain_text="WARNER, J. I respectfully dissent.",
            ordering_key=2,
        )

        with mock.patch(
            f"{COMMAND_MODULE}.find_existing_cluster", return_value=cluster
        ):
            self.import_xml(self.scan_with_dissent())

        lead.refresh_from_db()
        dissent.refresh_from_db()
        scan_lead, scan_dissent = cluster.ordered_opinions
        self.assertIn("confession of error", scan_lead.xml_scan)
        self.assertIn("I respectfully dissent", scan_dissent.xml_scan)
        self.assertEqual(lead.main_version, scan_lead)
        self.assertEqual(dissent.main_version, scan_dissent)
        self.assertEqual(
            OpinionContent.objects.filter(is_main_version=True).count(), 2
        )

    def test_merge_skipped_when_multiple_opinions_dont_pair(self) -> None:
        """Is nothing merged when some cluster opinions don't pair?"""
        cluster = self.make_matching_cluster()
        OpinionFactory.create(
            cluster=cluster, type=Opinion.DISSENT, author_str="Combs"
        )

        with (
            mock.patch(
                f"{COMMAND_MODULE}.find_existing_cluster", return_value=cluster
            ),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
        ):
            self.import_xml(self.scan_with_dissent())

        self.assertEqual(cluster.sub_opinions.count(), 2)
        self.assertFalse(cluster.sub_opinions.exclude(xml_scan="").exists())
        self.assertFalse(OpinionContent.objects.exists())
        self.assertIn("can't be paired", mock_logger.warning.call_args[0][0])

    def test_reuse_existing_docket(self) -> None:
        """Is an existing docket without a matching cluster reused?"""
        docket = DocketFactory.create(
            court=self.court,
            source=Docket.SCRAPER,
            docket_number="4D2023-2459",
            docket_number_raw="4D2023-2459",
            case_name="Merritt v. State",
        )

        self.import_scan()

        self.assertEqual(Docket.objects.count(), 1)
        docket.refresh_from_db()
        self.assertEqual(docket.source, Docket.SCRAPER_AND_SCANNING_PROJECT)
        self.assertEqual(OpinionCluster.objects.get().docket_id, docket.pk)

    def test_reimport_is_found_by_scan_ids(self) -> None:
        """Is a scanned opinion found by its ids even if its text changed?"""
        self.import_scan()
        xml = self.scan_xml.replace("confession of error", "confession")
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(xml)

        self.assertEqual(OpinionCluster.objects.count(), 1)
        self.assertIn("already imported", mock_logger.info.call_args[0][0])

    def test_reuse_docket_of_a_scan(self) -> None:
        """Does another opinion of a scanned case reuse the scan's docket?"""
        self.import_scan()
        xml = (
            self.scan_xml.replace("388 So. 3d 1<", "388 So. 3d 9<")
            .replace('opinion-id="12"', 'opinion-id="13"')
            .replace("confession of error", "motion for rehearing")
        )
        with mock.patch(
            f"{COMMAND_MODULE}.find_existing_cluster", return_value=None
        ):
            self.import_xml(xml)

        self.assertEqual(OpinionCluster.objects.count(), 2)
        self.assertEqual(Docket.objects.count(), 1)

    def test_scan_from_another_reporter_is_not_duplicated(self) -> None:
        """Is a scan matching a cluster that already has scan XML skipped?"""
        self.import_scan()
        xml = (
            self.scan_xml.replace("388 So. 3d 1", "49 Fla. L. Weekly D1100")
            .replace('scan-id="3593"', 'scan-id="4000"')
            .replace('opinion-id="12"', 'opinion-id="1"')
        )
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_xml(xml)

        self.assertEqual(OpinionCluster.objects.count(), 1)
        self.assertIn(
            "which already has scan XML", mock_logger.warning.call_args[0][0]
        )

    def test_another_case_of_the_page_is_added(self) -> None:
        """Is a case that shares its page with an imported one added?

        Short orders share a page and its citation, which the matching
        finds first. The same case scanned again is still skipped, and the
        matching goes on without the other case of the page, since
        CourtListener may have the scan's own case from another source.
        Without a docket number, the names tell the cases apart.
        """
        self.import_scan()
        cluster = OpinionCluster.objects.select_related("docket").get()
        next_opinion = self.scan_xml.replace(
            'opinion-id="12"', 'opinion-id="13"'
        )

        def find_cluster(
            scan_case: ScanCase,
            database: str,
            excluded_ids: Collection[int] = (),
        ) -> OpinionCluster | None:
            return None if cluster.pk in excluded_ids else cluster

        # Tables of orders print no docket number
        no_docket_number = re.sub(
            r"<docketnumber>.*?</docketnumber>", "", next_opinion
        )
        for message, xml, cluster_count, searches in [
            ("the same docket number", next_opinion, 1, 1),
            (
                "another docket number",
                next_opinion.replace("4D2023-2459", "4D2023-1187").replace(
                    "Larry B. MERRITT", "William T. WILBURN"
                ),
                2,
                2,
            ),
            (
                "no docket number, the same name",
                no_docket_number.replace('opinion-id="13"', 'opinion-id="15"'),
                2,
                1,
            ),
            (
                "no docket number, another name",
                no_docket_number.replace(
                    "Larry B. MERRITT", "Karlos CULBERSON"
                ).replace('opinion-id="13"', 'opinion-id="14"'),
                3,
                2,
            ),
        ]:
            with (
                self.subTest(message),
                mock.patch(
                    f"{COMMAND_MODULE}.find_existing_cluster",
                    side_effect=find_cluster,
                ) as mock_find,
            ):
                self.import_xml(xml)
                self.assertEqual(OpinionCluster.objects.count(), cluster_count)
                self.assertEqual(mock_find.call_count, searches)

    def test_approximate_date_widens_the_matching(self) -> None:
        """Is a scan dated by its year matched over a wider range?

        The decision can be half a year from the date that stands for the
        year. The matching's own margin of a month covers an exact date,
        which sources can print a few days apart, and an approximate month.
        """
        for message, date_xml, kwargs in [
            ("exact date", "[May 22, 2024]", {}),
            ("approximate month", "May 2024", {}),
            ("year", "2024", {"date_margin": timedelta(days=184)}),
        ]:
            xml = self.scan_xml.replace(
                "<decisiondate>[May 22, 2024]</decisiondate>",
                f"<decisiondate>{date_xml}</decisiondate>",
            )
            scan_case = parse_scan_xml(xml, "12.xml", self.court.pk)
            if scan_case is None:
                raise ValueError("The test XML must parse")
            with (
                self.subTest(message),
                mock.patch(
                    f"{COMMAND_MODULE}.find_previously_imported_cases",
                    return_value=None,
                ) as mock_find,
            ):
                find_existing_cluster(scan_case, excluded_ids=[7])
                self.assertEqual(
                    mock_find.call_args.kwargs,
                    {"excluded_ids": [7]} | kwargs,
                )

    def test_same_opinion_text_in_other_cases_is_imported(self) -> None:
        """Are cases with identical boilerplate opinions all imported?"""
        xml = """<?xml version="1.0" encoding="utf-8"?>
<casebody firstpage="{page}" lastpage="{page}" scan-id="1" opinion-id="{page}"
  schema="1">
  <citation>388 So. 3d {page}</citation>
  <parties><party>John {name}, Appellant,</party> <separator>v.</separator>
  <party>STATE of Florida, Appellee.</party></parties>
  <docketnumber>No. {docket_number}</docketnumber>
  <court>District Court of Appeal of Florida, Fourth District.</court>
  <decisiondate>[May 22, 2024]</decisiondate>
  <opinion><author>PER CURIAM.</author><p>Affirmed.</p></opinion>
</casebody>"""
        self.import_xml(
            xml.format(page="5", name="DOE", docket_number="4D2023-1111")
        )
        self.import_xml(
            xml.format(page="6", name="ROE", docket_number="4D2023-2222")
        )

        self.assertEqual(
            sorted(
                OpinionCluster.objects.values_list(
                    "docket__docket_number", flat=True
                )
            ),
            ["4D2023-1111", "4D2023-2222"],
        )

    def test_opinions_without_docket_numbers_on_same_page(self) -> None:
        """Are two docket-less opinions on a page with similar names kept?"""
        xml = """<?xml version="1.0" encoding="utf-8"?>
<casebody firstpage="1" lastpage="1" scan-id="1" opinion-id="{name}"
  schema="1">
  <citation>388 So. 3d 1</citation>
  <parties><party>STATE of Florida, Appellant,</party>
  <separator>v.</separator> <party>John {name}, Appellee.</party></parties>
  <court>District Court of Appeal of Florida, Fourth District.</court>
  <decisiondate>[May 22, 2024]</decisiondate>
  <opinion><author>PER CURIAM.</author><p>{text}</p></opinion>
</casebody>"""
        self.import_xml(xml.format(name="SMITH", text="Affirmed."))
        self.import_xml(
            xml.format(name="SMITHSON", text="Reversed and remanded.")
        )

        self.assertEqual(
            sorted(OpinionCluster.objects.values_list("case_name", flat=True)),
            [
                "State of Florida v. John Smith",
                "State of Florida v. John Smithson",
            ],
        )

    def test_parallel_citations_are_saved(self) -> None:
        """Is every citation of a citation element saved?"""
        xml = self.scan_xml.replace(
            "388 So. 3d 1<", "388 So. 3d 1, 2024 WL 2312345<"
        )

        self.import_xml(xml)

        self.assertEqual(
            sorted(Citation.objects.values_list("volume", "reporter", "page")),
            [("2024", "WL", "2312345"), ("388", "So. 3d", "1")],
        )

    def test_unrelated_docket_with_same_number_is_not_reused(self) -> None:
        """Is a new docket made when the docket number's case differs?"""
        docket = DocketFactory.create(
            court=self.court,
            source=Docket.SCRAPER,
            docket_number="4D2023-2459",
            docket_number_raw="4D2023-2459",
            case_name="Johnson v. Department of Revenue",
        )

        self.import_scan()

        self.assertEqual(Docket.objects.count(), 2)
        docket.refresh_from_db()
        self.assertEqual(docket.source, Docket.SCRAPER)
        self.assertNotEqual(OpinionCluster.objects.get().docket_id, docket.pk)

    def test_federal_appellate_docket_with_other_caption_is_reused(
        self,
    ) -> None:
        """Is a federal appellate docket reused when its caption differs?"""
        court = CourtFactory.create(
            id="ca9", jurisdiction=Court.FEDERAL_APPELLATE
        )
        names = {
            "case_name": "R-CALF USA v. Sonny Perdue",
            "case_name_short": "R-CALF USA",
            "case_name_full": "R-CALF USA, Appellant, v. Sonny Perdue",
        }
        docket = DocketFactory.create(
            court=court,
            source=Docket.SCRAPER,
            docket_number="20-35453",
            ia_needs_upload=True,
            **names,
        )

        self.import_xml(
            self.scan_xml.replace("4D2023-2459", "20-35453"),
            court_id=court.pk,
        )

        self.assertEqual(Docket.objects.count(), 1)
        self.assertEqual(OpinionCluster.objects.get().docket_id, docket.pk)
        docket.refresh_from_db()
        # The caption is kept whole, not mixed with the scan's names
        self.assertEqual(
            {field: getattr(docket, field) for field in names}, names
        )
        self.assertTrue(docket.ia_needs_upload)

    def test_merge_into_cluster_with_other_caption(self) -> None:
        """Is a differently captioned cluster only matched by docket number?

        Only in the federal appellate court of the scan.
        """
        ca5 = CourtFactory.create(
            id="ca5", jurisdiction=Court.FEDERAL_APPELLATE
        )
        ca9 = CourtFactory.create(
            id="ca9", jurisdiction=Court.FEDERAL_APPELLATE
        )
        district = CourtFactory.create(
            id="lamd", jurisdiction=Court.FEDERAL_DISTRICT
        )
        # The court and docket number of the cluster, the court of the scan,
        # and the clusters after importing the scan of docket 20-30019
        cases = [
            ("Same docket", ca5, "20-30019", ca5, 1),
            ("Other docket number", ca5, "20-30020", ca5, 2),
            ("Other court", ca5, "20-30019", ca9, 2),
            ("District court", district, "20-30019", district, 2),
        ]
        for name, court, docket_number, scan_court, cluster_count in cases:
            with self.subTest(name), transaction.atomic():
                cluster = self.make_matching_cluster()
                cluster.case_name = "Shell Chem v. Genesis Mrne"
                cluster.save()
                docket = cluster.docket
                docket.court = court
                docket.docket_number = docket.docket_number_raw = docket_number
                # Made again from the new number when saving
                docket.docket_number_core = ""
                docket.case_name = cluster.case_name
                docket.save()

                self.import_xml(
                    self.scan_xml.replace("4D2023-2459", "20-30019"),
                    court_id=scan_court.pk,
                )

                self.assertEqual(OpinionCluster.objects.count(), cluster_count)
                transaction.set_rollback(True)

    def test_merge_into_cluster_with_unaccented_name(self) -> None:
        """Is a cluster matched when only the scan prints the accents?"""
        cluster = self.make_matching_cluster()
        cluster.case_name = "Maria Lopez v. Jose Perez"
        cluster.save()

        self.import_xml(
            self.scan_xml.replace("Larry B. MERRITT", "María LÓPEZ").replace(
                "STATE of Florida", "José PÉREZ"
            )
        )

        self.assertEqual(OpinionCluster.objects.get().pk, cluster.pk)

    def test_dry_run(self) -> None:
        """Does a dry run leave the database and storage untouched?"""
        cluster = self.make_matching_cluster()
        for message, setup in [
            ("would merge", lambda: None),
            ("would add", cluster.delete),
        ]:
            with (
                self.subTest(message=message),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
                mock.patch.object(FieldFile, "save") as mock_file_save,
            ):
                setup()
                before = self.database_rows()
                self.import_scan(dry_run=True)

                mock_file_save.assert_not_called()
                self.assertEqual(self.database_rows(), before)
                self.assertIn(message, mock_logger.info.call_args[0][0])

    def database_rows(self) -> dict[str, list[tuple]]:
        """Snapshot the rows an import can create or change."""
        return {
            "dockets": list(
                Docket.objects.order_by("pk").values_list(
                    "pk", "source", "case_name"
                )
            ),
            "clusters": list(
                OpinionCluster.objects.order_by("pk").values_list(
                    "pk", "source", "attorneys", "judges", "filepath_xml_scan"
                )
            ),
            "citations": list(
                Citation.objects.order_by("pk").values_list(
                    "cluster_id", "volume", "reporter", "page"
                )
            ),
            "opinions": list(
                Opinion.objects.order_by("pk").values_list("pk", "xml_scan")
            ),
            "contents": list(
                OpinionContent.objects.order_by("pk").values_list("pk")
            ),
        }

    def test_other_opinion_on_same_page_is_imported(self) -> None:
        """Is a different case with the same citation imported?"""
        self.import_scan()
        xml = """<?xml version="1.0" encoding="utf-8"?>
<casebody firstpage="1" lastpage="1" scan-id="3593" opinion-id="13"
  schema="1">
  <citation>388 So. 3d 1</citation>
  <parties><party>John DOEWELL, Appellant,</party> <separator>v.</separator>
  <party>STATE of Florida, Appellee.</party></parties>
  <docketnumber>No. 4D2023-9999</docketnumber>
  <court>District Court of Appeal of Florida, Fourth District.</court>
  <decisiondate>[May 22, 2024]</decisiondate>
  <opinion><author>PER CURIAM.</author><p>Affirmed.</p></opinion>
</casebody>"""
        self.import_xml(xml)

        self.assertEqual(OpinionCluster.objects.count(), 2)
        new_cluster = OpinionCluster.objects.get(
            docket__docket_number="4D2023-9999"
        )
        self.assertEqual(
            new_cluster.case_name, "John Doewell v. State of Florida"
        )
        self.assertTrue(
            Citation.objects.filter(
                cluster=new_cluster, volume="388", reporter="So. 3d", page="1"
            ).exists()
        )

    def test_citation_finding_is_queued(self) -> None:
        """Are citations found for new and merged opinions after commit?

        In the given queue, and without percolating the opinions, which
        would send search alerts for old cases.
        """
        cluster = self.make_matching_cluster()
        merged_opinion = cluster.sub_opinions.get()
        new_case_xml = (
            self.scan_xml.replace("388 So. 3d 1", "390 So. 3d 5")
            .replace("MERRITT", "HOLLOWAY")
            .replace("4D2023-2459", "4D2023-1")
        )
        cases = [
            (
                "merged opinion",
                self.scan_xml,
                lambda: [
                    cluster.sub_opinions.exclude(pk=merged_opinion.pk).get().pk
                ],
            ),
            (
                "new case",
                new_case_xml,
                lambda: [
                    Opinion.objects.get(cluster__citations__volume="390").pk
                ],
            ),
        ]
        for label, xml, expected_pks in cases:
            with (
                self.subTest(label),
                mock.patch(
                    f"{CITATIONS_TASK}.apply_async"
                ) as mock_find_citations,
                self.captureOnCommitCallbacks(execute=True),
            ):
                self.import_xml(xml, queue="scans")
            mock_find_citations.assert_called_once_with(
                args=(expected_pks(),), queue="scans"
            )

    def test_citation_finding_can_be_skipped(self) -> None:
        """Does --skip-citation-finding import without queueing the task?

        For a new case and a merged one. The opinions keep their scan XML,
        which is what the opinion page shows until `find_citations` runs.
        """
        self.make_matching_cluster()
        new_case_xml = (
            self.scan_xml.replace("388 So. 3d 1", "390 So. 3d 5")
            .replace("MERRITT", "HOLLOWAY")
            .replace("4D2023-2459", "4D2023-1")
        )
        for label, xml, volume in [
            ("merged opinion", self.scan_xml, "388"),
            ("new case", new_case_xml, "390"),
        ]:
            with (
                self.subTest(label),
                mock.patch(
                    f"{CITATIONS_TASK}.apply_async"
                ) as mock_find_citations,
                self.captureOnCommitCallbacks(execute=True),
            ):
                self.import_xml(xml, skip_citation_finding=True)
            mock_find_citations.assert_not_called()
            opinion = Opinion.objects.get(
                cluster__citations__volume=volume, main_version__isnull=True
            )
            self.assertTrue(opinion.xml_scan)
            self.assertEqual(opinion.html_with_citations, "")

    def test_failed_citation_queue_keeps_the_import(self) -> None:
        """Is an import kept and not reported failed when queuing fails?"""
        with (
            mock.patch(
                f"{CITATIONS_TASK}.apply_async", side_effect=ValueError("boom")
            ),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            mock.patch.object(FieldFile, "save"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.import_scan()

        self.assertEqual(OpinionCluster.objects.count(), 1)
        mock_logger.exception.assert_called_once()
        self.assertEqual(
            mock_logger.exception.call_args.args[0],
            "Could not queue citation finding for opinions %s",
        )

    def test_failed_import_is_rolled_back(self) -> None:
        """Is a failed import rolled back without uploading the XML?"""
        with (
            mock.patch(
                f"{COMMAND_MODULE}.make_opinion",
                side_effect=ValueError("boom"),
            ),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            mock.patch.object(FieldFile, "save") as mock_file_save,
            mock.patch(f"{CITATIONS_TASK}.apply_async") as mock_find_citations,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.import_scan()

        self.assertEqual(OpinionCluster.objects.count(), 0)
        self.assertEqual(Docket.objects.count(), 0)
        mock_file_save.assert_not_called()
        mock_find_citations.assert_not_called()
        mock_logger.exception.assert_called_once()

    def test_failed_xml_path_save_deletes_the_upload(self) -> None:
        """Is the upload deleted when saving its path fails?

        Also on an overwrite, where the upload is a new numbered file.
        """
        cluster_save = OpinionCluster.save

        def fail_path_save(
            cluster: OpinionCluster, *args: Any, **kwargs: Any
        ) -> None:
            """Fail the cluster save that stores the XML path."""
            if "filepath_xml_scan" in (kwargs.get("update_fields") or []):
                raise ValueError("boom")
            cluster_save(cluster, *args, **kwargs)

        def save_file(
            field_file: FieldFile, name: str, content: File, save: bool = True
        ) -> None:
            """Set the uploaded file's name without storing it."""
            field_file.name = f"xml/2024/05/22/{name}"

        corrected = self.scan_xml.replace(
            "confession of error", "confession of an error"
        )
        for message, imported_before in [
            ("new import", False),
            ("overwrite", True),
        ]:
            with (
                self.subTest(message),
                transaction.atomic(),
                empty_scan_storage(),
            ):
                if imported_before:
                    with mock.patch.object(
                        FieldFile, "save", autospec=True, side_effect=save_file
                    ):
                        self.import_scan()
                with (
                    mock.patch.object(
                        OpinionCluster,
                        "save",
                        autospec=True,
                        side_effect=fail_path_save,
                    ),
                    mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
                    mock.patch.object(
                        FieldFile, "save", autospec=True, side_effect=save_file
                    ) as mock_file_save,
                    mock.patch.object(FieldFile, "delete") as mock_file_delete,
                ):
                    self.import_xml(corrected, overwrite=imported_before)

                self.assertEqual(
                    OpinionCluster.objects.count(), int(imported_before)
                )
                mock_file_save.assert_called_once()
                mock_file_delete.assert_called_once()
                mock_logger.exception.assert_called_once()
                transaction.set_rollback(True)

    def test_failed_file_does_not_stop_the_run(self) -> None:
        """Does the command continue with the next file after a failure?"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            for name in ["1.xml", "2.xml"]:
                Path(tmp_dir, name).write_text("<casebody/>", encoding="utf-8")
            with (
                mock.patch(
                    f"{COMMAND_MODULE}.parse_scan_xml",
                    side_effect=[ValueError("boom"), None],
                ) as mock_parse,
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_scan(path=tmp_dir)

        self.assertEqual(mock_parse.call_count, 2)
        mock_logger.exception.assert_called_once()

    def test_court_not_in_use_uses_its_parent(self) -> None:
        """Is a scan of a court not in use imported into its parent court?"""
        parent = CourtFactory.create(id="fladistctapp", in_use=True)
        Court.objects.filter(pk=self.court.pk).update(
            in_use=False, parent_court=parent
        )

        self.import_scan(court_id=None)

        self.assertEqual(
            OpinionCluster.objects.get().docket.court_id, parent.pk
        )

    def test_court_lookup(self) -> None:
        """Is the court found from the court element when not given?"""
        self.import_scan(court_id=None)
        self.assertEqual(
            OpinionCluster.objects.get().docket.court_id, self.court.pk
        )

    def test_skip_invalid_files(self) -> None:
        """Are files lacking required data skipped with a warning?"""
        cases = [
            (
                "No valid citation",
                self.scan_xml.replace("<citation>388 So. 3d 1</citation>", ""),
                self.court.pk,
            ),
            (
                "No parties",
                re.sub(r"<parties>.*?</parties>", "", self.scan_xml),
                self.court.pk,
            ),
            (
                "No opinion",
                re.sub(
                    r"<opinion>.*</opinion>", "", self.scan_xml, flags=re.S
                ),
                self.court.pk,
            ),
            (
                "No opinion text",
                re.sub(
                    r"<opinion>.*</opinion>",
                    "<opinion>\n  </opinion>",
                    re.sub(
                        r"<(disposition|heading)>.*?</\1>",
                        "",
                        self.scan_xml,
                        flags=re.S,
                    ),
                    flags=re.S,
                ),
                self.court.pk,
            ),
            (
                "Can't parse date",
                self.scan_xml.replace("[May 22, 2024]", "Undated"),
                self.court.pk,
            ),
            (
                "Court not found",
                self.scan_xml.replace("Fourth District", "Tenth Circuit"),
                None,
            ),
            (
                "Unsupported schema",
                self.scan_xml.replace('schema="1"', 'schema="99"'),
                self.court.pk,
            ),
            (
                "Unsupported schema",
                self.scan_xml.replace(' schema="1"', ""),
                self.court.pk,
            ),
            (
                "Missing scan-id or opinion-id",
                self.scan_xml.replace(' opinion-id="12"', ""),
                self.court.pk,
            ),
        ]
        for message, xml, court_id in cases:
            with (
                self.subTest(message=message),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_xml(xml, court_id=court_id)
                self.assertEqual(OpinionCluster.objects.count(), 0)
                self.assertIn(message, mock_logger.warning.call_args[0][0])

    def test_existing_docket_is_not_percolated(self) -> None:
        """Is a reused docket saved without sending search alerts?

        A RECAP docket is percolated on update, and alerts for an old case
        would only be noise.
        """
        docket = DocketFactory.create(
            court=self.court,
            source=Docket.RECAP,
            docket_number="4D2023-2459",
            case_name="Merritt v. State",
        )
        saves: list[tuple[int | None, bool]] = []
        original_save = Docket.save

        def save(instance: Docket, *args: Any, **kwargs: Any) -> None:
            """Record whether the save skips the percolator."""
            saves.append(
                (
                    instance.pk,
                    getattr(instance, "skip_percolator_request", False),
                )
            )
            original_save(instance, *args, **kwargs)

        with mock.patch.object(
            Docket, "save", autospec=True, side_effect=save
        ):
            self.import_scan()

        self.assertEqual(OpinionCluster.objects.get().docket_id, docket.pk)
        self.assertIn((docket.pk, True), saves)
        self.assertNotIn((docket.pk, False), saves)


class FakeScanningStorage:
    """An in-memory stand-in for the scanning portal's bucket."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        dirs, names = set(), []
        for key in self.files:
            if not key.startswith(path):
                continue
            rest = key[len(path) :]
            if "/" in rest:
                dirs.add(rest.split("/", 1)[0])
            else:
                names.append(rest)
        return sorted(dirs), names

    def open(self, key: str):
        if key not in self.files:
            raise FileNotFoundError(key)
        return io.BytesIO(self.files[key].encode())


class ScanningFinalXmlStorageTest(SimpleTestCase):
    """Tests for the credentials of the scanning portal's bucket."""

    @override_settings(
        SCANNING_AWS_ACCESS_KEY_ID="AKIASCANNING",
        SCANNING_AWS_SECRET_ACCESS_KEY="secret",
    )
    @mock.patch.dict(os.environ, {"AWS_SESSION_TOKEN": "default-session"})
    def test_own_keys_skip_the_session_token(self) -> None:
        """Is the default keys' session token left out with the bucket's keys?"""
        storage = ScanningFinalXmlStorage()

        self.assertEqual(storage.access_key, "AKIASCANNING")
        self.assertIsNone(storage.security_token)

    @override_settings(SCANNING_AWS_ACCESS_KEY_ID="")
    @mock.patch.dict(os.environ, {"AWS_SESSION_TOKEN": "default-session"})
    def test_default_keys_keep_the_session_token(self) -> None:
        """Is the session token kept when the default keys are used?"""
        self.assertEqual(
            ScanningFinalXmlStorage().security_token, "default-session"
        )


class ScanningBucketKeysTest(SimpleTestCase):
    """Tests for listing the final XML keys of the scanning bucket."""

    storage = cast(
        "ScanningFinalXmlStorage",
        FakeScanningStorage(
            {
                "export/15343/3.xml": "",
                "export/15343/10.xml": "",
                "export/15343/notes.txt": "",
                "export/9/1.xml": "",
            }
        ),
    )

    def test_keys_of_scans(self) -> None:
        """Are the XML keys of the given scans listed in human order?"""
        self.assertEqual(
            s3_xml_keys(self.storage, ["15343"]),
            ["export/15343/3.xml", "export/15343/10.xml"],
        )

    def test_keys_of_every_scan(self) -> None:
        """Are the keys of every scan listed when no scan is given?"""
        self.assertEqual(
            s3_xml_keys(self.storage, None),
            [
                "export/9/1.xml",
                "export/15343/3.xml",
                "export/15343/10.xml",
            ],
        )

    def test_key_of_one_opinion(self) -> None:
        """Is a single opinion's key built from the two ids?"""
        self.assertEqual(
            s3_xml_keys(self.storage, ["15343"], "3"),
            ["export/15343/3.xml"],
        )


class ImportFromScanningBucketTest(TestCase):
    """Tests for importing the final XML from the scanning bucket."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.court = CourtFactory.create(
            id="fladistctapp4", jurisdiction=Court.STATE_APPELLATE
        )
        with SCAN_XML_PATH.open(encoding="utf-8") as f:
            cls.scan_xml = f.read()

    def setUp(self) -> None:
        """Start with no scan XML files stored."""
        self.enterContext(empty_scan_storage())

    def import_from_bucket(
        self, files: dict[str, str], **options: object
    ) -> None:
        """Run the command over a fake scanning bucket."""
        with mock.patch(
            f"{COMMAND_MODULE}.ScanningFinalXmlStorage",
            return_value=FakeScanningStorage(files),
        ):
            call_command(
                "import_scanned_opinions", court_id=self.court.pk, **options
            )

    def test_import_scan(self) -> None:
        """Is the XML of a scan imported from the bucket?"""
        self.import_from_bucket(
            {"export/3593/12.xml": self.scan_xml}, scan_id=["3593"]
        )
        cluster = OpinionCluster.objects.get()
        self.assertEqual(
            cluster.case_name, "Larry B. Merritt v. State of Florida"
        )
        self.assertEqual(cluster.sub_opinions.count(), 1)

    def test_import_every_scan(self) -> None:
        """Does --all import the XML of every scan?"""
        self.import_from_bucket(
            {"export/3593/12.xml": self.scan_xml}, all=True
        )
        self.assertEqual(OpinionCluster.objects.count(), 1)

    def test_import_one_opinion(self) -> None:
        """Does --opinion-id import that opinion alone?"""
        other = self.scan_xml.replace("388 So. 3d 1<", "388 So. 3d 9<")
        self.import_from_bucket(
            {
                "export/3593/12.xml": self.scan_xml,
                "export/3593/13.xml": other,
            },
            scan_id=["3593"],
            opinion_id="12",
        )
        self.assertEqual(
            OpinionCluster.objects.get().citations.get().page, "1"
        )

    def test_opinion_id_needs_one_scan(self) -> None:
        """Is --opinion-id refused without exactly one --scan-id?"""
        for options in [
            {"all": True, "opinion_id": "12"},
            {"scan_id": ["1", "2"], "opinion_id": "12"},
        ]:
            with self.subTest(options=options):
                with self.assertRaises(CommandError):
                    self.import_from_bucket({}, **options)

    def test_failed_read_does_not_stop_the_run(self) -> None:
        """Does a missing key log the failure and leave the run going?"""
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_from_bucket(
                {"export/3593/13.xml": self.scan_xml},
                scan_id=["3593"],
                opinion_id="12",
            )
        mock_logger.exception.assert_called_once()
        self.assertEqual(OpinionCluster.objects.count(), 0)

    def other_case_xml(self, opinion_id: str, name: str, volume: int) -> str:
        """Make the XML of another case in scan 3593.

        Args:
            opinion_id: The scan's opinion id.
            name: The upper case party name that replaces "MERRITT".
            volume: The reporter volume of the case's citation.

        Returns:
            The XML.
        """
        return (
            self.scan_xml.replace(
                'opinion-id="12"', f'opinion-id="{opinion_id}"'
            )
            .replace("388 So. 3d 1", f"{volume} So. 3d 5")
            .replace("MERRITT", name)
            .replace("4D2023-2459", f"4D2023-{volume}")
        )

    def test_limit_counts_only_imported_files(self) -> None:
        """Does --limit stop after that many imports, not counting skips?

        So running it again continues with the next files.
        """
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.other_case_xml("13", "HOLLOWAY", 390),
            "export/3593/14.xml": self.other_case_xml("14", "CARVER", 391),
        }
        for run, expected_count in enumerate([1, 2], start=1):
            with (
                self.subTest(run=run),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_from_bucket(files, scan_id=["3593"], limit=1)
                self.assertEqual(
                    OpinionCluster.objects.count(), expected_count
                )
                mock_logger.info.assert_any_call(
                    "Stopping after %s files, the --limit", 1
                )

    def test_limit_counts_dry_runs_and_overwrites(self) -> None:
        """Does --limit count what a dry run would import, and queued files?

        A dry run runs in this process and knows what it would import. An
        overwrite queues every file, since a worker decides whether it
        changed, so an unchanged file counts.
        """
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.other_case_xml("13", "HOLLOWAY", 390),
            "export/3593/14.xml": self.other_case_xml("14", "CARVER", 391),
        }
        with mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger:
            self.import_from_bucket(
                files, scan_id=["3593"], dry_run=True, limit=2
            )
        self.assertEqual(OpinionCluster.objects.count(), 0)
        would_add = [
            c
            for c in mock_logger.info.call_args_list
            if c.args[0].startswith("Dry run: would add")
        ]
        self.assertEqual(len(would_add), 2)

        self.import_from_bucket(files, scan_id=["3593"])
        corrected = {
            key: xml.replace("confession of error", "confession of an error")
            for key, xml in files.items()
        }
        corrected["export/3593/12.xml"] = self.scan_xml
        for limit, expected in [(1, []), (2, ["export/3593/13.xml"])]:
            with (
                self.subTest(limit=limit),
                transaction.atomic(),
                mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
            ):
                self.import_from_bucket(
                    corrected, scan_id=["3593"], overwrite=True, limit=limit
                )
                overwritten = [
                    c.args[2]
                    for c in mock_logger.info.call_args_list
                    if c.args[0].startswith("Overwriting")
                ]
                self.assertEqual(overwritten, expected)
                transaction.set_rollback(True)

    @override_settings(CELERY_ETL_TASK_QUEUE="etl_tasks")
    def test_throttles_the_queues(self) -> None:
        """Does the run wait for the queues after each queued file?

        The ETL queue is watched too, since the search index tasks go there
        whatever the --queue. The file already imported isn't queued, and a
        dry run queues nothing to wait for.
        """
        self.import_from_bucket(
            {"export/3593/12.xml": self.scan_xml}, scan_id=["3593"]
        )
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.other_case_xml("13", "HOLLOWAY", 390),
            "export/3593/14.xml": self.other_case_xml("14", "CARVER", 391),
            "export/3593/15.xml": "not xml",
        }
        cases: list[tuple[str, dict[str, Any], list[str]]] = [
            ("default queue", {}, ["celery", "etl_tasks"]),
            ("ETL queue", {"queue": "etl_tasks"}, ["etl_tasks"]),
            ("dry run", {"dry_run": True}, []),
        ]
        for label, options, queues in cases:
            with (
                self.subTest(label),
                transaction.atomic(),
                empty_scan_storage(),
                mock.patch(f"{COMMAND_MODULE}.logger"),
                mock.patch(
                    f"{COMMAND_MODULE}.CeleryThrottle"
                ) as mock_throttle,
            ):
                self.import_from_bucket(
                    files, scan_id=["3593"], throttle_min_items=5, **options
                )
                self.assertEqual(
                    [c.kwargs for c in mock_throttle.call_args_list],
                    [{"min_items": 5, "queue_name": q} for q in queues],
                )
                # Three files queued, each followed by a wait on every queue
                self.assertEqual(
                    mock_throttle.return_value.maybe_wait.call_count,
                    3 * len(queues),
                )
                transaction.set_rollback(True)

    def test_limits_must_be_positive(self) -> None:
        """Are a --limit or a --throttle-min-items below 1 refused?

        A throttle below 1 would wait forever after the first file.
        """
        for option in ["limit", "throttle_min_items"]:
            for value in [0, -1]:
                with self.subTest(option=option, value=value):
                    with self.assertRaises(CommandError):
                        self.import_from_bucket(
                            {}, all=True, **{option: value}
                        )

    def test_queues_a_task_per_file(self) -> None:
        """Is each file queued as an import task on --queue?

        A file already imported is left out, unless it's an overwrite.
        """
        self.import_from_bucket(
            {"export/3593/12.xml": self.scan_xml}, scan_id=["3593"]
        )
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.other_case_xml("13", "HOLLOWAY", 390),
        }
        cases: list[tuple[dict[str, Any], list[str]]] = [
            ({}, ["export/3593/13.xml"]),
            (
                {"overwrite": True},
                ["export/3593/12.xml", "export/3593/13.xml"],
            ),
        ]
        for options, expected in cases:
            with (
                self.subTest(options=options),
                mock.patch(IMPORT_TASK) as mock_task,
            ):
                self.import_from_bucket(
                    files, scan_id=["3593"], queue="batch0", **options
                )
                overwrite = options.get("overwrite", False)
                self.assertEqual(
                    mock_task.apply_async.call_args_list,
                    [
                        mock.call(
                            args=(
                                key,
                                self.court.pk,
                                "batch0",
                                overwrite,
                                "default",
                            ),
                            queue="batch0",
                        )
                        for key in expected
                    ],
                )

    def test_skipping_citation_finding_reaches_the_tasks(self) -> None:
        """Do the import tasks get no citation queue with the skip flag?

        They still go to the --queue themselves.
        """
        with mock.patch(IMPORT_TASK) as mock_task:
            self.import_from_bucket(
                {"export/3593/12.xml": self.scan_xml},
                scan_id=["3593"],
                queue="batch0",
                skip_citation_finding=True,
            )
        mock_task.apply_async.assert_called_once_with(
            args=("export/3593/12.xml", self.court.pk, None, False, "default"),
            queue="batch0",
        )

    def test_use_replica_reaches_the_listing_and_the_tasks(self) -> None:
        """Do the listing and the tasks get the scanning replica?"""
        # The name is spelled out, rather than read from REPLICA_DB_ALIAS, so
        # the test fails if the command is pointed at another replica again
        with (
            mock.patch.dict(
                settings.DATABASES,
                {"scanning-replica": settings.DATABASES["default"]},
            ),
            mock.patch(
                f"{COMMAND_MODULE}.imported_scan_opinions", return_value=set()
            ) as mock_imported,
            mock.patch(IMPORT_TASK) as mock_task,
        ):
            self.import_from_bucket(
                {"export/3593/12.xml": self.scan_xml},
                scan_id=["3593"],
                queue="batch0",
                use_replica=True,
            )
        mock_imported.assert_called_once_with("scanning-replica")
        mock_task.apply_async.assert_called_once_with(
            args=(
                "export/3593/12.xml",
                self.court.pk,
                "batch0",
                False,
                "scanning-replica",
            ),
            queue="batch0",
        )

    def test_use_replica_needs_the_replica_database(self) -> None:
        """Is --use-replica refused where no replica is set up?"""
        with mock.patch.dict(settings.DATABASES):
            settings.DATABASES.pop(REPLICA_DB_ALIAS, None)
            with self.assertRaises(CommandError):
                self.import_from_bucket({}, all=True, use_replica=True)

    def test_queues_the_files_of_each_scan_in_turn(self) -> None:
        """Are the files queued one scan at a time, in turn?

        So the workers aren't all reading the clusters of one volume.
        """
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.scan_xml,
            "export/3593/14.xml": self.scan_xml,
            "export/3600/1.xml": self.scan_xml,
        }
        with mock.patch(IMPORT_TASK) as mock_task:
            self.import_from_bucket(files, all=True)
        self.assertEqual(
            [
                c.kwargs["args"][0]
                for c in mock_task.apply_async.call_args_list
            ],
            [
                "export/3593/12.xml",
                "export/3600/1.xml",
                "export/3593/13.xml",
                "export/3593/14.xml",
            ],
        )

    def test_start_after_continues_from_a_file(self) -> None:
        """Does --start-after queue the files after it, in queue order?

        The last file queued is logged, to pass it to the next run.
        """
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.scan_xml,
            "export/3600/1.xml": self.scan_xml,
        }
        with (
            mock.patch(IMPORT_TASK) as mock_task,
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
        ):
            self.import_from_bucket(
                files, all=True, start_after="export/3600/1.xml", limit=5
            )
        self.assertEqual(
            [
                c.kwargs["args"][0]
                for c in mock_task.apply_async.call_args_list
            ],
            ["export/3593/13.xml"],
        )
        mock_logger.info.assert_any_call(
            "Queued %s files, up to %s", 1, "export/3593/13.xml"
        )

    def test_limit_logs_the_last_queued_file(self) -> None:
        """Is the last file queued logged, not the next one, at the limit?"""
        files = {
            "export/3593/12.xml": self.scan_xml,
            "export/3593/13.xml": self.scan_xml,
        }
        with (
            mock.patch(IMPORT_TASK),
            mock.patch(f"{COMMAND_MODULE}.logger") as mock_logger,
        ):
            self.import_from_bucket(files, all=True, limit=1)
        mock_logger.info.assert_any_call(
            "Queued %s files, up to %s", 1, "export/3593/12.xml"
        )

    def test_start_after_must_be_a_file_to_import(self) -> None:
        """Is an unknown --start-after file refused?"""
        with self.assertRaises(CommandError):
            self.import_from_bucket(
                {"export/3593/12.xml": self.scan_xml},
                all=True,
                start_after="export/9999/1.xml",
            )

    def test_dry_run_and_path_run_in_process(self) -> None:
        """Do a dry run and a --path import queue no import tasks?

        The workers can't read local files, and a dry run is read in its
        log.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            Path(tmp_dir, "12.xml").write_text(self.scan_xml, "utf-8")
            cases: list[tuple[str, dict[str, Any], int]] = [
                ("dry run", {"scan_id": ["3593"], "dry_run": True}, 0),
                ("path", {"path": tmp_dir}, 1),
            ]
            for label, options, cluster_count in cases:
                with (
                    self.subTest(label),
                    transaction.atomic(),
                    empty_scan_storage(),
                    mock.patch(IMPORT_TASK) as mock_task,
                ):
                    self.import_from_bucket(
                        {"export/3593/12.xml": self.scan_xml}, **options
                    )
                    mock_task.apply_async.assert_not_called()
                    self.assertEqual(
                        OpinionCluster.objects.count(), cluster_count
                    )
                    transaction.set_rollback(True)

    def test_reconnects_after_a_dropped_connection(self) -> None:
        """Does the next file get a new connection after one drops?

        Otherwise every file left in the run fails on the closed
        connection. The first file fails twice, since it is tried again.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            Path(tmp_dir, "12.xml").write_text(self.scan_xml, "utf-8")
            Path(tmp_dir, "13.xml").write_text(
                self.other_case_xml("13", "HOLLOWAY", 390), "utf-8"
            )
            with (
                mock.patch(f"{COMMAND_MODULE}.logger"),
                mock.patch(
                    f"{COMMAND_MODULE}.parse_scan_xml",
                    side_effect=[
                        OperationalError("connection closed"),
                        OperationalError("connection closed"),
                        None,
                    ],
                ) as mock_parse,
                mock.patch(
                    f"{COMMAND_MODULE}.connections"
                ) as mock_connections,
            ):
                dropped, working = mock.Mock(), mock.Mock()
                dropped.is_usable.return_value = False
                working.is_usable.return_value = True
                # The default database and the replica each have their own
                mock_connections.all.return_value = [dropped, working, dropped]
                call_command(
                    "import_scanned_opinions",
                    court_id=self.court.pk,
                    path=tmp_dir,
                )
        self.assertEqual(mock_parse.call_count, 3)
        mock_connections.all.assert_called_with(initialized_only=True)
        self.assertEqual(mock_connections.all.call_count, 2)
        self.assertEqual(dropped.close.call_count, 4)
        working.close.assert_not_called()

    def test_retries_a_file_after_a_database_error(self) -> None:
        """Is a file imported on its second try after the database fails?

        A deadlock, a dropped connection or a query the replica cancelled
        is temporary, and the file would otherwise wait for the next run.
        """
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            mock.patch(
                f"{COMMAND_MODULE}.find_existing_cluster",
                side_effect=[OperationalError("deadlock detected"), None],
            ),
        ):
            Path(tmp_dir, "12.xml").write_text(self.scan_xml, "utf-8")
            call_command(
                "import_scanned_opinions",
                court_id=self.court.pk,
                path=tmp_dir,
            )
        self.assertTrue(
            OpinionCluster.objects.exclude(filepath_xml_scan="").exists()
        )

    def test_import_holds_its_locks(self) -> None:
        """Does an import take every lock of its case before matching?

        They're held until its transaction ends, so a test can't see them
        freed.
        """
        scan_case = parse_scan_xml(self.scan_xml, "12.xml", self.court.pk)
        if scan_case is None:
            raise ValueError("The test XML must parse")
        held: list[int] = []

        def count_advisory_locks(*args: object) -> bool:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid()"
                )
                held.append(cursor.fetchone()[0])
            return True

        with mock.patch(
            f"{COMMAND_MODULE}.import_scan_case",
            side_effect=count_advisory_locks,
        ):
            self.import_from_bucket(
                {"export/3593/12.xml": self.scan_xml}, scan_id=["3593"]
            )
        self.assertEqual(held, [len(scan_lock_keys(scan_case))])
