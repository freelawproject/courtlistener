"""Import opinions from the scanning project's final XML files."""

import copy
import hashlib
import itertools
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup, Tag
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import CommandError, CommandParser
from django.db import (
    DEFAULT_DB_ALIAS,
    InterfaceError,
    OperationalError,
    connection,
    connections,
    transaction,
)
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify
from eyecite.find import get_citations
from eyecite.models import FullCaseCitation
from juriscraper.lib.string_utils import (
    SMALL_WORD_INLINE,
    CaseNameTweaker,
    convert_date_string,
    harmonize,
    titlecase,
)

from cl.citations.parenthetical_utils import create_parenthetical_groups
from cl.citations.tasks import (
    find_citations_and_parentheticals_for_opinion_by_pks,
)
from cl.corpus_importer.management.commands.harvard_opinions import (
    find_previously_imported_cases,
    map_opinion_type,
    parse_extra_fields,
)
from cl.corpus_importer.tasks import import_scanned_opinion_file
from cl.corpus_importer.utils import (
    HYPERSCAN_TOKENIZER,
    add_citations_to_cluster,
    clean_body_content,
    get_court_id,
    winnow_case_name,
)
from cl.lib.celery_utils import CeleryThrottle
from cl.lib.command_utils import VerboseCommand, logger
from cl.lib.crypto import sha1
from cl.lib.model_helpers import make_docket_number_core
from cl.lib.storage import ScanningFinalXmlStorage
from cl.lib.url_utils import BASE_URL
from cl.lib.utils import glob_files, human_sort
from cl.people_db.lookup_utils import (
    extract_judge_last_name,
)
from cl.scrapers.management.commands.merge_opinion_versions import (
    delete_version_related_objects,
    get_text_similarity,
    passes_length_ratio_check,
    update_referencing_objects,
)
from cl.scrapers.utils import (
    case_names_are_too_different,
    link_judges,
    update_or_create_docket,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.documents import ES_CHILD_ID, OpinionDocument
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    Citation,
    Court,
    Docket,
    Opinion,
    OpinionCluster,
    OpinionContent,
    OpinionsCited,
    OpinionsCitedByRECAPDocument,
    Parenthetical,
)
from cl.search.tasks import remove_document_from_es_index

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

cnt = CaseNameTweaker()

# The scanning portal stores one XML per approved opinion at
# export/{scan id}/{opinion id}.xml in its private bucket
FINAL_XML_PREFIX = "export/"
# The `schema` attribute values of `<casebody>` this command knows how to
# read. The portal raises it when its output changes shape.
SUPPORTED_SCHEMAS = {"1", "2"}
# Celery's default queue, used for the import and citation-finding tasks
# by default
DEFAULT_QUEUE = "celery"

# The database that --use-replica reads: the replica reserved for the
# scanning import, set up by the DB_SCANNING_REPLICA_* settings
REPLICA_DB_ALIAS = "scanning-replica"
# The "{scan id}-{opinion id}" that starts a stored scan XML file name
STORED_SCAN_NAME_RE = re.compile(r"^(\d+-\d+)-")

PER_CURIAM_RE = re.compile(r"per\s+curiam", re.IGNORECASE)
MONTH_PATTERN = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
# A complete date as printed in reporters: "May 22, 2024", "Dec. 18, 2009",
# "Sept. 3, 2024", "5/22/2024" or "05-22-2024". Military and some state
# courts print the day first: "22 May 2024" or "this 22nd day of May, 2024".
FULL_DATE_PATTERN = (
    rf"\b(?:{MONTH_PATTERN}\s+\d{{1,2}},?\s+\d{{4}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?(?:\s+day\s+of)?\s+{MONTH_PATTERN},?\s+\d{{4}}"
    r"|\d{1,2}/\d{1,2}/\d{4}|\d{1,2}-\d{1,2}-\d{4})\b"
)
FULL_DATE_RE = re.compile(FULL_DATE_PATTERN, re.IGNORECASE)
# What comes between the label of a date and the date, e.g. "Decided on May
# 22, 2024", "Decided - May 22, 2024" or "Opinion filed: May 22, 2024"
DATE_LABEL_SEPARATOR = r"[\s.:,\-\u2013\u2014]*(?:on\s+)?"
# The labels of the caption's dates that aren't the decision's, e.g. "Argued
# Oct. 3, 2023", "Rehearing Denied June 30, 2024" or "Date of Accident:
# August 28, 2020"
OTHER_EVENT_LABEL = (
    r"\b(?:argued|reargued|submitted|heard|accident|denied|granted|amended"
    r"|published|modified|corrected|withdrawn|vacated|dismissed|transferred"
    r"|rehearing|reconsideration|certiorari|review|mandate)\b"
)
# Such a label with its date, and the words between them, e.g. "Submitted
# Under Third Circuit L.A.R. 34.1(a) September 26, 2024"
OTHER_EVENT_DATE_RE = re.compile(
    rf"{OTHER_EVENT_LABEL}.{{0,80}}?{FULL_DATE_PATTERN}",
    re.IGNORECASE | re.DOTALL,
)
# The date of the decision, or of its reinstatement. Words that aren't
# another event's label may come between, e.g. "Decided upon remand from the
# Supreme Court: June 22, 2020".
DECIDED_DATE_RE = re.compile(
    rf"\b(?:decided|reinstated)\b(?:(?!{OTHER_EVENT_LABEL})\D){{0,60}}?"
    rf"({FULL_DATE_PATTERN})",
    re.IGNORECASE,
)
FILED_DATE_RE = re.compile(
    rf"\bfiled\b{DATE_LABEL_SEPARATOR}({FULL_DATE_PATTERN})", re.IGNORECASE
)
# Dates labeled as the oral argument date, e.g. "Argued September 18, 2025"
# or "Argued and Submitted Oct. 3, 2023". Reargument dates, spelled
# "Reargued", "Re-argued", "Re argued" or "Re- argued" when OCR splits the
# word, don't match.
ARGUED_DATE_RE = re.compile(
    r"\b(?<!re[\s\-\u2013])(?<!re[\-\u2013]\s)argued"
    rf"(?:\s+and\s+submitted)?\b{DATE_LABEL_SEPARATOR}"
    rf"({FULL_DATE_PATTERN})",
    re.IGNORECASE,
)
CLOSED_DATE_RE = re.compile(
    rf"\bclosed\b{DATE_LABEL_SEPARATOR}({FULL_DATE_PATTERN})", re.IGNORECASE
)
SIGNED_DATE_RE = re.compile(
    rf"\bsigned\b{DATE_LABEL_SEPARATOR}({FULL_DATE_PATTERN})", re.IGNORECASE
)
# "Released for Publication May 22, 2024" or "Officially released May 22,
# 2024", the day a decision took effect
RELEASED_DATE_RE = re.compile(
    rf"\breleased\b(?:\s+for\s+publication)?{DATE_LABEL_SEPARATOR}"
    rf"({FULL_DATE_PATTERN})",
    re.IGNORECASE,
)
# A date without its day, e.g. "May 2019", or with one that the month doesn't
# have, e.g. "Feb. 30, 2024", a term of the court, e.g. "March Term, 2020",
# and a date without its month, e.g. "2019"
MONTH_YEAR_RE = re.compile(
    rf"\b({MONTH_PATTERN}),?\s+(term,?\s+)?(?:\d{{1,2}},?\s+)?(\d{{4}})\b",
    re.IGNORECASE,
)
YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
# The decision date in Louisiana's public domain citation, e.g. "2021-0202
# (La.App. 1 Cir. 10/4/21)" or "2019-01234 (La. 5/20/19)"
LOUISIANA_CITATION_DATE_RE = re.compile(
    r"\(La\.\s*(?:App\.\s*\d\s*Cir\.)?\s*(\d{1,2}/\d{1,2}/\d{2})\)"
)
# A term of the court, e.g. "March Term, 2020"
COURT_TERM_RE = re.compile(
    rf"\b{MONTH_PATTERN},?\s+term,?\s+\d{{4}}\b", re.IGNORECASE
)
# The parties that many cases of a page share, so they don't tell two
# cases apart: "People v. France" and "People v. Cochrane"
GENERIC_PARTY_WORDS = {
    "people",
    "state",
    "commonwealth",
    "united",
    "states",
    "america",
    "re",
    "parte",
    "vs",
}
# How far the decision can be from an approximate date: half a month from
# the 15th that stands for "May 2019", and half a year from the July 1 that
# stands for "2019" or from the date of another event, like the argument
MONTH_DATE_MARGIN = timedelta(days=16)
YEAR_DATE_MARGIN = timedelta(days=184)
# The elements of a caption that a paragraph can wrap with a disposition
CAPTION_ELEMENTS = [
    "party",
    "separator",
    "docketnumber",
    "court",
    "decisiondate",
    "otherdate",
    "history",
    "attorneys",
    "judges",
    "citation",
]
# The elements of a caption that are never the text of an order, when the
# end of the head matter stands for an opinion without text
CAPTION_ONLY_ELEMENTS = [
    "citation",
    "docketnumber",
    "court",
    "decisiondate",
    "otherdate",
    "attorneys",
]
# The longest paragraph that can be a party the portal left untagged
MAX_UNTAGGED_PARTY_LENGTH = 200
# A footnote on the decision's own filing, e.g. "This decision was
# originally filed as an unpublished opinion on September 16, 2020."
FOOTNOTE_DECISION_DATE_RE = re.compile(
    r"\bthis\s+(?:decision|opinion|disposition|memorandum)\b[^.;]{0,120}?"
    r"\b(?:filed|issued|decided|released|published|entered)\b[^.;]{0,60}?"
    rf"({FULL_DATE_PATTERN})",
    re.IGNORECASE,
)
# The reporters of one court, whatever courts a caption names: an order of
# the Supreme Court can print the court below before it
REPORTER_COURTS = {"S. Ct.": "scotus"}
# A caption's title when it has no parties, e.g. Ohio's tables of orders
PARTYLESS_CAPTION_TITLES = {"administrative actions"}
# The elements of a caption that print no date of the decision
DATELESS_CAPTION_ELEMENTS = {
    "citation",
    "parties",
    "docketnumber",
    "court",
    "attorneys",
    "judges",
    "history",
    # Their text tells the case, with the dates of its events
    "syllabus",
    "summary",
    "headnotes",
}
# What separates the docket numbers of a consolidated case
DOCKET_NUMBER_SEPARATOR_RE = re.compile(
    r"[;,&]|\b(?:and|c/w|consolidated with)\b", re.IGNORECASE
)
# What starts a related number, like a lower court's: a "No." label or a
# parenthesis, e.g. "Adv. Pro. 20-51004 Civ. No. 22-009" and
# "2021-2-Appeal. (P 17-2555)"
DOCKET_NUMBER_LABEL_RE = re.compile(r"\(|\b(?:nos?|number)\b", re.IGNORECASE)
# A slash between digit groups. It only separates two numbers when both
# groups have the same length, e.g. "19-4042/4088", since "14/24" and
# "14/2024" are a number and its term.
DOCKET_NUMBER_SLASH_RE = re.compile(r"(\d{3,})/(?=(\d{3,}))")
# A comma inside a number, e.g. "121,881", isn't a separator
DOCKET_NUMBER_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# The term printed after Maryland and New Jersey docket numbers, e.g.
# "14, Sept. Term, 2024", which other sources write as "14/24"
DOCKET_NUMBER_TERM_RE = re.compile(
    r",?\s*\b[a-z]+\.?\s*term\b,?\s*((?:19|20)\d{2})\b", re.IGNORECASE
)
# The district of a Florida District Court of Appeal, e.g. "4D23-0002",
# which other sources leave out
FLORIDA_DISTRICT_PREFIX_RE = re.compile(r"\b[1-6]D(?=\d)", re.IGNORECASE)
# The office of a federal district or bankruptcy court, e.g. "1:18-cv-00003"
# and "1-21-01002", which the reporters leave out: "18 C 3"
FEDERAL_OFFICE_PREFIX_RE = re.compile(
    r"\b\d(?::(?=\d{2}-)|-(?=\d{2}-\d{5}\b))"
)
# The year of a federal district court docket number, e.g. "1:20-cv-06261"
FEDERAL_DOCKET_NUMBER_YEAR_RE = re.compile(r"\d:(\d{2})-[a-z]{2}-\d", re.I)
# The "No." or "Case No." printed before docket numbers
DOCKET_NUMBER_PREFIX_RE = re.compile(
    r"^(?:case\s+)?nos?(?:\.\s*|\s+)", re.IGNORECASE
)

# Words that should stay lowercase in case names when printed in caps.
LOWERCASE_CASE_NAME_WORDS = {
    "a",
    "an",
    "and",
    "for",
    "in",
    "of",
    "on",
    "re",
    "the",
    "to",
}
# Acronyms with vowels that should stay in caps. Words without vowels, like
# "LLC", are always taken as acronyms.
CASE_NAME_ACRONYMS = {
    "AAA",
    "ABC",
    "AFL",
    "AFSCME",
    "AG",
    "AIG",
    "AMC",
    "BAC",
    "BMO",
    "CCMSI",
    "CIO",
    "EPA",
    "EQT",
    "FBI",
    "GEICO",
    "HOA",
    "IV",
    "LSU",
    "NA",
    "NAACP",
    "NCAA",
    "PA",
    "PUC",
    "SEIU",
    "UAW",
    "UBS",
    "UCBR",
    "UMB",
    "UPMC",
    "USA",
    "USAA",
    "WCAB",
}
# Abbreviations without vowels that are not acronyms, e.g. "JR." -> "Jr."
CASE_NAME_ABBREVIATIONS = {
    "DR",
    "FT",
    "JR",
    "LTD",
    "MR",
    "MRS",
    "MS",
    "MT",
    "SR",
    "ST",
}
# Abbreviations without vowels that are only taken as such before a period,
# e.g. "BD. of Elections" -> "Bd. of Elections". Without one they can be an
# acronym, e.g. "CT Systems Corporation".
CASE_NAME_DOTTED_ABBREVIATIONS = {
    "BD",
    "BLDG",
    "BLDGS",
    "BLVD",
    "CNCL",
    "CT",
    "CTR",
    "CTRS",
    "GRP",
    "HTS",
    "MFG",
    "MGMT",
    "MGT",
    "PVT",
    "RD",
    "SCH",
    "TR",
    "TWP",
}
# Roman numerals up to 39, e.g. "VIII". `titlecase` only keeps II and III.
ROMAN_NUMERAL_RE = re.compile(r"(?=[IVX])X{0,3}(?:IX|IV|V?I{0,3})")
# Vowels, including the accented capitals of names like "PAGÁN"
CAPITAL_VOWEL_RE = re.compile(r"[AEIOUYÀ-ÆÈ-ÏÒ-ÖØ-Ý]")
# Comma-separated parts of a caption party that are still its name, like
# "ex rel. Oklahoma Bar Association", "Jr." or "LLC". Other parts are the
# party's role or a description: "Appellant (Defendant)", "Trustee of ...".
PARTY_NAME_PART_RE = re.compile(
    r"^(?:ex\s+rel\.|jr\.?|sr\.?|[ivx]+|inc\.?|l\.?l\.?c\.?|l\.?l\.?p\.?"
    r"|ltd\.?|corp\.?|co\.?|n\.a\.|p\.a\.|p\.c\.|pllc\.?)(?:\s|$)",
    re.IGNORECASE,
)
# A role a reporter prints on a party. Plurals and "(s)" count, and so
# does a chain of them joined by "-", "/" or an em dash, e.g.
# "Appellant-Defendant" or "Appellant/Petitioner(s)".
PARTY_ROLE_WORD = (
    "appellant|appellee|applicant|petitioner|respondent|plaintiff|"
    "defendant|movant|claimant"
)
PARTY_ROLE = rf"(?:{PARTY_ROLE_WORD})(?:\(s\)|s)?"
PARTY_ROLE_PHRASE = rf"{PARTY_ROLE}(?:\s*[-/\u2014]\s*{PARTY_ROLE})*"
PARTY_ROLE_BELOW = rf"[{{\(]\s*{PARTY_ROLE_PHRASE}\s+below\s*[}}\)]"
# The whole party is a role, so removing it would leave nothing.
PARTY_ROLE_ONLY_RE = re.compile(
    rf"^(?:{PARTY_ROLE_BELOW}|{PARTY_ROLE_PHRASE})\.?\s*$",
    re.IGNORECASE,
)
PARTY_ROLE_WORD_RE = re.compile(
    rf"(?<!\w){PARTY_ROLE}(?!\w)",
    re.IGNORECASE,
)

# Reporters of opinions that are never precedential
UNPUBLISHED_REPORTERS = {"F. App'x"}
# Notices printed on opinions without precedential effect, e.g. "NOT
# PRECEDENTIAL", "Not for publication" or "Rulings by summary order do not
# have precedential effect"
UNPUBLISHED_NOTICE_RE = re.compile(
    r"\bnot\s+(?:designated\s+)?for\s+(?:official\s+)?publication"
    r"|\b(?:not|non)[\s-]precedential"
    r"|\bunpublished\s+(?:opinion|decision|disposition|order)\b"
    r"|\bdo(?:es)?\s+not\s+have\s+precedential\s+(?:effect|value)",
    re.IGNORECASE,
)
# How much of the start of the first opinion is searched for the notice.
# Further in, "unpublished" is likely a citation to another opinion.
UNPUBLISHED_NOTICE_SPAN = 2000

# Head matter elements kept out of `OpinionCluster.headmatter`, since the
# opinion page shows them from their own field
HEADMATTER_EXCLUDED = {"syllabus"}
# The words of the heading the books print above the syllabus, lowercase
# and without punctuation. The same headings open a syllabus in the portal.
SYLLABUS_HEADINGS = {"syllabus", "syllabus by the court"}

# Cluster fields that come from the head matter of the XML. When merging
# into an existing cluster, only empty values are filled from the scan.
SHORT_FIELDS = {
    "attorneys": "attorneys",
    "disposition": "disposition",
    "otherdate": "other_dates",
}
LONG_FIELDS = {
    "syllabus": "syllabus",
    "summary": "summary",
    "history": "history",
    "headnotes": "headnotes",
}


@dataclass
class ScanCase:
    """Metadata and opinions parsed from a scanning project final XML."""

    xml: str
    scan_id: str
    scan_opinion_id: str
    case_name: str
    case_name_short: str
    case_name_full: str
    docket_number: str
    court: Court
    date_filed: date
    date_filed_margin: timedelta | None
    date_argued: date | None
    parsed_citations: list[FullCaseCitation]
    judges: str
    body_characters: str
    precedential_status: str = PRECEDENTIAL_STATUS.PUBLISHED
    page_count: int | None = None
    cluster_fields: dict[str, str] = field(default_factory=dict)
    opinions: list[Tag] = field(default_factory=list)

    @property
    def date_filed_is_approximate(self) -> bool:
        """Whether the caption lacks the decision's full date."""
        return self.date_filed_margin is not None

    @property
    def citation(self) -> FullCaseCitation:
        """The first citation of the scanned opinion."""
        return self.parsed_citations[0]

    @property
    def citations(self) -> list[str]:
        """Every citation of the scanned opinion, one per string.

        A `<citation>` element can hold parallel citations, e.g.
        "388 So. 3d 1, 2024 WL 2312345", but helpers like
        `add_citations_to_cluster` only read the first citation of a string.
        """
        return [cite.corrected_citation() for cite in self.parsed_citations]

    @property
    def file_name_prefix(self) -> str:
        """The start of the stored XML file name, unique to the opinion.

        e.g. "3593-12-" for opinion 12 of scan 3593
        """
        return f"{self.scan_id}-{self.scan_opinion_id}-"

    @property
    def file_name(self) -> str:
        """The name used to store the XML in `filepath_xml_scan`.

        e.g. "3593-12-388-so-3d-1.xml" for opinion 12 of scan 3593, at
        388 So. 3d 1. The ids identify the scanned opinion when it's imported
        again, and keep opinions that share a page from sharing a name.
        """
        citation_slug = slugify(self.citation.corrected_citation())
        return f"{self.file_name_prefix}{citation_slug}.xml"


def xml_file_paths(path: str) -> list[str]:
    """List the XML files to import, sorted the way humans expect.

    Args:
        path: A single XML file, or a directory searched recursively.

    Returns:
        A list of XML file paths.
    """
    if Path(path).is_file():
        return [path]
    return human_sort(
        [
            str(xml)
            for xml in glob_files(Path(path), "**/*.xml", recursive=True)
        ]
    )


def s3_xml_keys(
    storage: ScanningFinalXmlStorage,
    scan_ids: list[str] | None,
    opinion_id: str | None = None,
) -> list[str]:
    """List the keys of the final XML files to import from the bucket.

    Args:
        storage: The scanning portal's bucket.
        scan_ids: The scans to import. When empty, every scan with an
            exported XML.
        opinion_id: A single opinion of the only scan in `scan_ids`.

    Returns:
        A list of S3 keys, e.g. "export/15343/3.xml".
    """
    if opinion_id and scan_ids:
        return [f"{FINAL_XML_PREFIX}{scan_ids[0]}/{opinion_id}.xml"]
    if not scan_ids:
        scan_ids, _ = storage.listdir(FINAL_XML_PREFIX)
    keys = []
    for scan_id in human_sort(scan_ids):
        _, file_names = storage.listdir(f"{FINAL_XML_PREFIX}{scan_id}/")
        keys.extend(
            f"{FINAL_XML_PREFIX}{scan_id}/{name}"
            for name in human_sort(file_names)
            if name.endswith(".xml")
        )
    return keys


def read_s3_xml(storage: ScanningFinalXmlStorage, key: str) -> str:
    """Read a final XML file from the scanning portal's bucket.

    Args:
        storage: The scanning portal's bucket.
        key: The S3 key of the file.

    Returns:
        The XML content.
    """
    with storage.open(key) as f:
        return f.read().decode("utf-8")


def read_local_xml(file_path: str) -> str:
    """Read a final XML file from the local disk.

    Args:
        file_path: The path of the file.

    Returns:
        The XML content.
    """
    return Path(file_path).read_text(encoding="utf-8")


def imported_scan_opinions(database: str = DEFAULT_DB_ALIAS) -> set[str]:
    """Get the scanned opinions already imported into a cluster.

    Used to skip their files before queueing them, so a run started again
    continues with the files left. It reads the stored XML name of every
    cluster that has one, in a single query.

    Args:
        database: The database to read. One that is behind only misses the
            latest imports, whose files are queued and then skipped.

    Returns:
        A set of "{scan id}-{opinion id}", e.g. "3593-12".
    """
    names = (
        OpinionCluster.objects.using(database)
        .exclude(filepath_xml_scan="")
        .exclude(filepath_xml_scan__isnull=True)
        .values_list("filepath_xml_scan", flat=True)
        .iterator()
    )
    return {
        m.group(1)
        for name in names
        if (m := STORED_SCAN_NAME_RE.match(Path(name).name))
    }


def interleave_scans(keys: list[str]) -> list[str]:
    """Order bucket keys taking one file of each scan in turn.

    A scan is usually a reporter volume, whose cases share a court and
    nearby dates, so its imports read the same clusters to match them, and
    can share a docket, whose lock they wait for (see `scan_lock_keys`).
    Taking the files of different scans in turn spreads them out.

    Args:
        keys: The S3 keys, in the order of `s3_xml_keys`.

    Returns:
        The same keys, e.g. the first file of every scan, then the second.
    """
    by_scan: dict[str, list[str]] = {}
    for key in keys:
        by_scan.setdefault(Path(key).parent.name, []).append(key)
    return [
        key
        for keys_in_turn in itertools.zip_longest(*by_scan.values())
        for key in keys_in_turn
        if key is not None
    ]


def s3_key_scan_opinion(key: str) -> str:
    """Get the "{scan id}-{opinion id}" of a bucket key.

    Args:
        key: An S3 key, e.g. "export/3593/12.xml".

    Returns:
        e.g. "3593-12"
    """
    path = Path(key)
    return f"{path.parent.name}-{path.stem}"


def find_full_citations(
    text: str, with_context: bool = True
) -> tuple[list[FullCaseCitation], str]:
    """Find the full case citations of a text, and what is left of it.

    Args:
        text: The text, with single spaces.
        with_context: Blank out what eyecite reads around a citation too,
            e.g. the court and year after it, or a case name before it.

    Returns:
        The citations, and the text with each citation blanked out.
    """
    found = [
        cite
        for cite in get_citations(text, tokenizer=HYPERSCAN_TOKENIZER)
        if isinstance(cite, FullCaseCitation)
    ]
    unparsed = list(text)
    for cite in found:
        start, end = cite.full_span() if with_context else cite.span()
        unparsed[start:end] = " " * (end - start)
    return found, "".join(unparsed)


def get_citation_strings(soup: BeautifulSoup) -> list[str]:
    """Get the citations of a scanned opinion.

    They are the `<citation>` elements, and the paragraphs of the caption
    that are only citations: the portal can leave the parallel citations
    untagged, e.g. `<p>158 Ohio St.3d 1436 2020-Ohio-877</p>`. A paragraph
    with any other word isn't read, since it may cite another case.

    Args:
        soup: The parsed XML.

    Returns:
        A list of citation strings.
    """
    cite_strings = [
        cite
        for element in soup.select("citation")
        if (cite := element.get_text(" ", strip=True))
    ]
    for element in soup.find_all(["p", "opinion"]):
        if element.name == "opinion":
            break
        if element.find(True):
            # Tagged content, e.g. a caption the portal wrapped in a <p>
            continue
        text = re.sub(r"\s+", " ", element.get_text(" ", strip=True))
        found, leftover = find_full_citations(text, with_context=False)
        if found and not re.search(r"\w", leftover):
            cite_strings.append(text)
    return cite_strings


def parse_citations(
    cite_strings: list[str], file_path: str
) -> list[FullCaseCitation]:
    """Parse the full case citations of the citation strings.

    Logs an error when part of a string isn't parsed, e.g. a reporter
    variation eyecite doesn't know, so it can be added. Such a part is left
    out of the citations.

    Args:
        cite_strings: The citation strings (see `get_citation_strings`).
        file_path: The path of the XML file, used for logging.

    Returns:
        The parsed citations.
    """
    cites = []
    for cite_str in cite_strings:
        found, leftover = find_full_citations(re.sub(r"\s+", " ", cite_str))
        # Separators and spaces may be left, but not a volume or a page
        if re.search(r"\d", leftover):
            logger.error(
                "Citation %r in %s was not fully parsed. Unparsed: %r",
                cite_str,
                file_path,
                leftover.strip(" ,;"),
            )
        cites.extend(found)
    return cites


def get_element_text(soup: BeautifulSoup, selector: str, sep: str) -> str:
    """Join the text of all elements matching a selector.

    Args:
        soup: The parsed XML.
        selector: CSS selector of the elements.
        sep: The separator used to join the texts of multiple elements.

    Returns:
        The joined text, or an empty string.
    """
    texts = [e.get_text(" ", strip=True) for e in soup.select(selector)]
    return sep.join(t for t in texts if t)


def get_docket_number(soup: BeautifulSoup) -> str:
    """Get the docket number without the printed prefix.

    e.g. "No. 4D2023-2459." becomes "4D2023-2459", which is the format
    scrapers store, so existing dockets can be found.

    Args:
        soup: The parsed XML.

    Returns:
        The docket numbers joined by "; ", or an empty string.
    """
    numbers = [
        DOCKET_NUMBER_PREFIX_RE.sub("", e.get_text(" ", strip=True)).strip(
            " ."
        )
        for e in soup.select("docketnumber")
    ]
    return "; ".join(n for n in numbers if n)


def _cut_year(digits: str) -> str:
    """Cut a four digit year to its last two digits, e.g. "2019" -> "19"."""
    if len(digits) == 4 and digits[:2] in ("19", "20"):
        return digits[2:]
    return digits


def _condense_docket_number(number: str) -> set[str]:
    """Condense one docket number to its digits, without and with zeros.

    Leading zeros are dropped from each group of digits, so "1D19-0123"
    and "1D19-123" are the same. A source can also run the groups
    together, e.g. "A230590" for "A23-0590", so the digits with their
    zeros are kept too.

    Only the first group or a group after a slash is read as a year,
    e.g. "2019-0123" or "14/2024", and only when the number has another
    group. A later group is a sequence number that can look like one, e.g.
    "A24-2030" or "18-1907".

    Args:
        number: A single docket number.

    Returns:
        Both condensed forms, or nothing if the number has no digits.
    """
    found = re.findall(r"(/?)(\d+)", number)
    groups = [
        (digits, len(found) > 1 and (i == 0 or bool(slash)))
        for i, (slash, digits) in enumerate(found)
    ]
    # Before the year cut too, so "02019" and "2019" are the same
    stripped = "".join(
        (_cut_year(digits.lstrip("0")) if is_year else digits).lstrip("0")
        for digits, is_year in groups
    )
    if not stripped:
        return set()
    kept = "".join(
        _cut_year(digits) if is_year else digits for digits, is_year in groups
    )
    return {stripped, kept}


def condense_docket_numbers(
    docket_number: str | None, related: bool = False, with_term: bool = True
) -> set[str]:
    """Condense each docket number of a text to its digits, to compare them.

    Courts and sources print the same number differently, so a year is
    cut to two digits, e.g. "1D2019-0123" and "No. 1D19-123" both become
    "19123". The Florida district and the federal office are dropped,
    and a term printed after the numbers is added to each of them, e.g.
    "14, Sept. Term, 2024" and "14/24" both become "1424". A consolidated
    case lists several numbers, which are condensed one by one.

    Args:
        docket_number: The docket number, or several of them.
        related: Condense the related numbers one by one too, e.g. a lower
            court's number in parentheses, instead of with their number.
        with_term: Add the term to the numbers. Some courts print the term
            of the argument, which isn't part of the number.

    Returns:
        The condensed forms of each number that has digits.
    """
    text = DOCKET_NUMBER_THOUSANDS_RE.sub("", docket_number or "")
    text = FLORIDA_DISTRICT_PREFIX_RE.sub("", text)
    text = FEDERAL_OFFICE_PREFIX_RE.sub("", text)
    text = DOCKET_NUMBER_SLASH_RE.sub(
        lambda m: f"{m[1]};" if len(m[1]) == len(m[2]) else m[0], text
    )
    # The numbers before each term alternate with the term's year
    pieces = DOCKET_NUMBER_TERM_RE.split(text)
    numbers = set()
    for i in range(0, len(pieces), 2):
        # Cut here, since only the first group of a number is cut
        year = pieces[i + 1][2:] if with_term and i + 1 < len(pieces) else ""
        for number in DOCKET_NUMBER_SEPARATOR_RE.split(pieces[i]):
            parts = (
                DOCKET_NUMBER_LABEL_RE.split(number) if related else [number]
            )
            for part in parts:
                # Or the term alone would be read as a number
                if re.search(r"\d", part):
                    numbers |= _condense_docket_number(f"{part} {year}")
    return numbers


def _can_be_same_docket_number(numbers: set[str], others: set[str]) -> bool:
    """Tell whether any condensed number is one of the others, or in it.

    Args:
        numbers: The condensed docket numbers of one side.
        others: Those of the other side.

    Returns:
        Whether two of them are equal, or one contains the other. Short
        numbers must be equal, since a few digits are found in most longer
        numbers.
    """
    for number, other in itertools.product(numbers, others):
        shorter, longer = sorted((number, other), key=len)
        # Leading zeros don't count toward the minimum, or "0001" would
        # be found in "10001"
        if shorter == longer or (
            len(shorter.lstrip("0")) >= 4 and shorter in longer
        ):
            return True
    return False


def docket_numbers_disagree(
    scan_docket_number: str,
    cluster_docket_number: str | None,
    scan_citations: Collection[FullCaseCitation] = (),
) -> bool:
    """Tell whether a scan and a cluster clearly have other docket numbers.

    They agree when a number of one is a number of the other, or its
    digits contain the other's, since either side can add a suffix or run
    the numbers of a consolidated case together. Short numbers must be
    equal, since a few digits are found in most longer numbers.

    A related number, like a lower court's, and a number without its term
    are only compared with a side that prints no related number or no
    term, since two cases can share a lower court's number, or have the
    same number in two terms.

    Caveat: it only compares digits, so it's lenient. A missing number on
    either side isn't a disagreement, and neither is a scan number cut
    after the year of the cluster's federal number. A citation stored as
    the cluster's docket number, e.g. Oklahoma's "2024 OK CIV APP 2",
    disagrees unless it's one of the scan's citations.

    Args:
        scan_docket_number: The docket number printed in the scan.
        cluster_docket_number: The docket number of the cluster's docket.
        scan_citations: The citations of the scan.

    Returns:
        Whether both have a docket number and none of them can be the same.
    """
    cluster_text = re.sub(r"\s+", " ", cluster_docket_number or "").strip()
    if not cluster_text:
        return False
    found, leftover = find_full_citations(cluster_text, with_context=False)
    if found and not re.search(r"\w", leftover):
        return {cite.corrected_citation() for cite in found}.isdisjoint(
            cite.corrected_citation() for cite in scan_citations
        )
    # The tagging can cut a number after its year, e.g. "20 Civ" for
    # "20 Civ. 6261", which is no number to compare
    if (
        year := FEDERAL_DOCKET_NUMBER_YEAR_RE.match(cluster_text)
    ) and re.findall(r"\d+", scan_docket_number) == [year[1]]:
        return False
    scan_numbers = condense_docket_numbers(scan_docket_number)
    cluster_numbers = condense_docket_numbers(cluster_text)
    if not scan_numbers or not cluster_numbers:
        return False
    comparisons = [(scan_numbers, cluster_numbers)]
    scan_parts = condense_docket_numbers(scan_docket_number, related=True)
    cluster_parts = condense_docket_numbers(cluster_text, related=True)
    # A side prints no related number when splitting them changes nothing
    if cluster_parts == cluster_numbers:
        comparisons.append((scan_parts, cluster_numbers))
    if scan_parts == scan_numbers:
        comparisons.append((scan_numbers, cluster_parts))
    scan_has_term = bool(DOCKET_NUMBER_TERM_RE.search(scan_docket_number))
    cluster_has_term = bool(DOCKET_NUMBER_TERM_RE.search(cluster_text))
    if scan_has_term and not cluster_has_term:
        comparisons.append(
            (
                condense_docket_numbers(scan_docket_number, with_term=False),
                cluster_numbers,
            )
        )
    if cluster_has_term and not scan_has_term:
        comparisons.append(
            (
                scan_numbers,
                condense_docket_numbers(cluster_text, with_term=False),
            )
        )
    return not any(
        _can_be_same_docket_number(numbers, others)
        for numbers, others in comparisons
    )


# A name that ends with an abbreviation or an initial, whose period stays:
# a short word, e.g. "Inc.", "Co.", "Jr.", "al.", one with another period,
# e.g. "U.S.", "L.L.C.", or one of the longer abbreviations of captions,
# e.g. Ohio's "Bd. of Commrs."
PARTY_NAME_ENDING_ABBREVIATION_RE = re.compile(
    r"(?:\b[^\W\d_]{1,3}|\.[^\W\d_]+|\b(?:corp|bros|assns?|ass'n|depts?"
    r"|dep't|dists?|univs?|hosps?|servs?|svcs|auths?|comm|comm'n|commrs?"
    r"|commts?|assocs?|admin|adms|natl|nat'l|intl|int'l|esq|cnty|cmty|supp"
    r"|corr|inst|comp|transp|found|treas|atty|mgmt|mngmt|ltda|enters|tech"
    r"|props|schs|ctrs|bldgs?|constr|indus|educ|prods|elec|rehab|emps|dirs"
    r"|govt|fed'n|litig|hldgs|exch|blvd|cncl))\.$",
    re.IGNORECASE,
)
# An acronym written without periods isn't an abbreviation, so a period after
# it is the caption's: "Seaport Capital Partners, LLC." but not "L.L.C."
PARTY_NAME_ENDING_ACRONYM_RE = re.compile(
    r"\b(?:LLC|LLP|PLLC)\.$", re.IGNORECASE
)
# A role word of a caption, e.g. "Appellant", "Cross-Appellees", "Debtors"
_PARTY_ROLE_WORD = (
    r"(?:cross-?|counter-?)?(?:appellant|appellee|applicant|petitioner"
    r"|respondent|plaintiff|defendant|movant|claimant|debtor|intervenor)s?"
)
# Role words joined by a hyphen, a slash or a dash, e.g. "Appellee-Plaintiff",
# "Appellant/ Cross-Appellee", "Plaintiff—Appellant"
_PARTY_ROLE = rf"{_PARTY_ROLE_WORD}(?:\s*[-/—–]\s*{_PARTY_ROLE_WORD})*"
# The role that a caption prints after a party's name without a comma, e.g.
# "Luis DELGADO Appellant/Petitioner", "STATE of Indiana Appellee-Plaintiff.",
# "IN RE: Donald F. WELLINGTON Debtor." and "Tammy Lee TAYLOR {Petitioner
# below}.", with the period that ends it, and with the separator that a
# caption can print with spaces around it: "Appellant / Petitioner"
_PARTY_ROLE_GROUP = rf"\{{?{_PARTY_ROLE}(?:\s+below)?\}}?"
PARTY_NAME_ROLE_RE = re.compile(
    rf"\s+(?:[-/—–]\s*)?{_PARTY_ROLE_GROUP}\.?$", re.IGNORECASE
)
# A name that is only roles, e.g. "PETITIONER Petitioner-Respondent"
PARTY_NAME_ONLY_ROLE_RE = re.compile(
    rf"{_PARTY_ROLE_GROUP}(?:\s+(?:[-/—–]\s*)?{_PARTY_ROLE_GROUP})*\.?",
    re.IGNORECASE,
)
# A name that ends with a word a role word completes, so it isn't the party's
# role: "... a Permit to Carry a Handgun by Applicant"
PARTY_NAME_ROLE_OBJECT_RE = re.compile(
    r"\b(?:by|of|the|for|and|to|an?|v\.?)$", re.IGNORECASE
)
# The docket number that a table entry prints after a party: a last word
# with five digits or more, e.g. "254P18-4", "2023-0290" or "S261157".
# Shorter numbers can be part of a name, like "Local 421", and so can the
# number of a union local or of a trust: "Local 12345", "Trust 2007-HE2".
PARTY_NAME_DOCKET_NUMBER_RE = re.compile(
    r"(?<!\bLocal)(?<!\bTrust)(?<!\bSeries)(?<!\bNo\.)\s+(?=(?:\D*\d){5})\S+$",
    re.IGNORECASE,
)
# What stands for a "V." initial while a case name is normalized
V_INITIAL_PLACEHOLDER = "Vinitialplaceholder"
# Stands for a capital "A" that isn't the article, which `titlecase` would
# lowercase
CAPITAL_A_PLACEHOLDER = "Acapitalplaceholder"
# The words that reporters print a colon after in a one-sided caption, e.g.
# "In re:", "In the Matter of:" and "Parental Rights as to:", with the
# "the" that `titlecase` capitalizes after the colon
CASE_NAME_COLON_RE = re.compile(
    r"\b(re|parte|of|to|for):\s*(?:(the)\s+)?", re.IGNORECASE
)
# California's habeas corpus captions, e.g. "Kowalczyk on H.C.", which can
# have their docket number after
HABEAS_CORPUS_CASE_NAME_RE = re.compile(
    r"(.+?)\s+on\s+H\.\s?C\.(?:\s+\S*\d\S*)?", re.IGNORECASE
)


def _capitalize_caps_word(word: str) -> str:
    """Capitalize a word printed in caps, keeping its punctuation.

    e.g. "O'BRIEN" -> "O'Brien", "SMITH-JONES," -> "Smith-Jones,",
    "STATE'S" -> "State's"

    Args:
        word: A word in capital letters.

    Returns:
        The capitalized word.
    """
    word = re.sub(r"[^\W\d_]+", lambda m: m.group().capitalize(), word)
    return re.sub(r"'S\b", "'s", word)


def normalize_case_name_caps(case_name: str) -> str:
    """Titlecase the words a reporter printed in capital letters.

    Reporters print party names in small caps, so the OCR text looks like
    "Larry B. MERRITT v. STATE of Florida". `titlecase` treats all-caps words
    as acronyms and keeps them, so they are fixed here first.

    A single capital "A" is the article only between words in capitals,
    e.g. "In the MATTER OF A MINOR". It stays as printed when it starts or
    ends a party, e.g. "STUDENT A v. ...", or comes after a word that isn't
    in capitals, e.g. "Gregory A Marx". The initial after a hyphen stays
    in capitals too, e.g. "L.G.-S.".

    Caveat: an all-caps word is kept as an acronym only when it has no
    vowels (LLC) or is in CASE_NAME_ACRONYMS, so other acronyms like "UMG"
    become "Umg".

    Args:
        case_name: The case name.

    Returns:
        The case name with normalized capitalization.
    """
    words: list[str] = []
    printed_words = case_name.split()
    for index, word in enumerate(printed_words):
        letters = "".join(filter(str.isalpha, word))
        before = printed_words[index - 1] if index else "v."
        after = (printed_words[index + 1 :] or ["v."])[0]
        if re.fullmatch(r"A[,;]?", word) and (
            word != "A"
            or "v." in (before, after.lower())
            # A role printed after the party without a comma
            or PARTY_NAME_ONLY_ROLE_RE.fullmatch(after.rstrip(",;"))
            or not before.isupper()
        ):
            word = word.replace("A", CAPITAL_A_PLACEHOLDER)
        elif mc_name := re.fullmatch(r"(Mc|Mac)([A-Z]{2,})", letters):
            # e.g. McDONALD
            word = word.replace(
                mc_name.group(2), mc_name.group(2).capitalize(), 1
            )
        elif letters.isupper():
            is_acronym = (
                letters in CASE_NAME_ACRONYMS
                or ROMAN_NUMERAL_RE.fullmatch(letters)
                or not CAPITAL_VOWEL_RE.search(letters)
            )
            if letters.lower() in LOWERCASE_CASE_NAME_WORDS:
                word = word.lower()
            elif (
                letters in CASE_NAME_ABBREVIATIONS
                or (
                    letters in CASE_NAME_DOTTED_ABBREVIATIONS
                    and word.rstrip(",;").endswith(".")
                )
                or not is_acronym
            ):
                word = _capitalize_caps_word(word)
        words.append(word)
    # titlecase capitalizes "re", "parte" and "ex rel.", but CL uses "In re",
    # "Ex parte" and "ex rel."
    case_name = " ".join(words)
    # `titlecase` lowercases a name that is all in capitals, which by now
    # is only acronyms and initials, e.g. "PLCB v. UCBR"
    if not SMALL_WORD_INLINE.sub("", case_name).isupper():
        case_name = titlecase(case_name)
    else:
        # as `titlecase` does, e.g. "<party>LLC V. USA</party>"
        case_name = re.sub(r"\sV\.\s", " v. ", case_name)
    case_name = re.sub(r"\bIn Re\b", "In re", case_name)
    case_name = re.sub(
        CAPITAL_A_PLACEHOLDER, "A", case_name, flags=re.IGNORECASE
    )
    # titlecase lowercases the initial after a hyphen, e.g. "L.G.-s."
    case_name = re.sub(
        r"(?<=\.-)[a-z](?=\.)", lambda match: match[0].upper(), case_name
    )
    case_name = re.sub(r"\bEx Parte\b", "Ex parte", case_name)
    # titlecase also capitalizes the word before a colon, e.g. "In the
    # Interest Of: K.M."
    case_name = re.sub(r"\bOf:", "of:", case_name)
    return re.sub(r"\bEx Rel\b", "ex rel", case_name)


def normalize_case_name_form(case_name: str) -> str:
    """Rewrite a case name in the form CourtListener uses for its kind.

    Reporters print one-sided captions in their own forms, e.g.:

    - "In re: Smith" -> "In re Smith", "In the Matter Of: The Adoption
      Of: O.J.B." -> "In the Matter of the Adoption of O.J.B." and
      "Parental Rights as To: I.M.H." -> "Parental Rights as to I.M.H."
    - "In-Re: Olander R. Bynum" -> "In re Olander R. Bynum" and "Maria
      Negrin v. in Re: Estate of Rafaela Gonzalez" -> "Maria Negrin v. In
      re Estate of Rafaela Gonzalez"
    - "In re the Marriage of Smith" -> "In re Marriage of Smith"
    - "Kowalczyk on H.C." -> "In re Kowalczyk"
    - "Ex parte S.H. (In re: K.G. v. S.H.)" -> "Ex parte S.H.", since
      Alabama prints the case below after an "Ex parte" caption.

    Only these forms are rewritten, so the function can also be used on
    the name of a case that was already imported.

    Caveat: every "Ex parte" name is cut at its " v. ", so the name of the
    other side is lost when the caption isn't one of Alabama's.

    Args:
        case_name: The case name, with its capital letters normalized.

    Returns:
        The case name in CourtListener's form.
    """
    case_name = re.sub(r"\bIn[- ]Re\b", "In re", case_name, flags=re.I)
    case_name = CASE_NAME_COLON_RE.sub(
        lambda match: (
            f"{match[1].lower() if match.start() else match[1]} "
            f"{'the ' if match[2] else ''}"
        ),
        case_name,
    )
    # A colon that ends a side, e.g. "In the Matter of the Condition of
    # J.B.: v. J.B."
    case_name = re.sub(r"\s*:(?=\s+v\.\s|$)", "", case_name).strip()
    case_name = re.sub(r"^In re the\s+", "In re ", case_name, flags=re.I)
    if match := HABEAS_CORPUS_CASE_NAME_RE.fullmatch(case_name):
        return f"In re {match[1]}"
    if re.match(r"ex\s+parte\b", case_name, re.IGNORECASE):
        # Not at a "V." initial, e.g. "Ex parte Richard V. Spencer"
        case_name = re.split(r"\s+v\.\s|\s*\((?i:in\s+re)\b", case_name)[0]
    return case_name


def get_untagged_first_party(separator: Tag) -> list[str]:
    """Get the first party of a caption that starts with its separator.

    It is the paragraph right before the caption, when it has no tagged
    content, isn't a citation, e.g. the parallel citations of Ohio's
    tables, and is short enough to be a name and not text of an opinion.

    Args:
        separator: The separator that no party comes before.

    Returns:
        The text of the paragraph in a list, or an empty list.
    """
    caption = separator.find_parent("parties") or separator
    paragraph = caption.find_previous_sibling(True)
    if paragraph is None or paragraph.name != "p" or paragraph.find(True):
        return []
    text = re.sub(r"\s+", " ", paragraph.get_text(" ", strip=True))
    if (
        not re.search(r"[^\W\d_]{2}", text)
        or len(text) > MAX_UNTAGGED_PARTY_LENGTH
        or find_full_citations(text, with_context=False)[0]
    ):
        return []
    return [text]


def get_party_sides(soup: BeautifulSoup) -> tuple[list[str], list[str]]:
    """Get the caption's parties on each side of its "v." separator.

    The `<party>` and `<separator>` elements before the first opinion are
    read in document order, whatever wraps them: usually `<parties>`, but
    the portal can put a caption in a `<p>`, or split it between a `<p>`
    and `<parties>`. It can also put the end of a caption in the opinion,
    so the opinion is read too while the side being read has no party, or
    when the opinion starts with the separator that the caption lacks.

    The footnote marks and page numbers inside a party aren't part of its
    text, and a word hyphenated at a line break is joined. A capital "V."
    tagged as a separator before the caption's "v." is a middle initial, so
    it joins the names around it, e.g. "Richard" "V." "MOORE" "v." ...

    The portal can leave the first party untagged, in a paragraph before a
    caption that starts with its separator, e.g. `<p>COE</p><parties>
    <separator>v.</separator> <party>COE</party></parties>`.

    Args:
        soup: The parsed XML.

    Returns:
        The texts of the parties before and after the separator.
    """
    sides: tuple[list[str], list[str]] = ([], [])
    side = 0
    elements = soup.find_all(["party", "separator", "opinion"])
    joins_names = False
    for index, element in enumerate(elements):
        if element.name == "opinion":
            first = element.find(["party", "separator"])
            starts_with_separator = (
                side == 0 and first is not None and first.name == "separator"
            )
            if sides[side] and not starts_with_separator:
                break
            continue
        if element.name == "separator":
            is_initial = (
                side == 0
                and bool(sides[0])
                and element.get_text(strip=True) == "V."
                and any(
                    later.name == "separator"
                    and later.get_text(strip=True).startswith("v")
                    for later in elements[index + 1 :]
                )
            )
            joins_names = is_initial
            if not is_initial:
                if side == 0 and not sides[0]:
                    sides[0].extend(get_untagged_first_party(element))
                side = 1
            continue
        texts = [
            text
            for text in element.find_all(string=True)
            if not text.find_parent(["footnotemark", "page-number"])
        ]
        text = re.sub(r"\s+", " ", " ".join(texts)).strip()
        # e.g. "Workers' Compensation Ap- peal Board"
        if not (text := re.sub(r"(?<=[a-z])- (?=[a-z])", "", text)):
            continue
        if joins_names and sides[side]:
            sides[side][-1] = f"{sides[side][-1]} V. {text}"
            joins_names = False
        else:
            sides[side].append(text)
    return sides


def drop_caption_period(name: str) -> str:
    """Drop the period that ends a caption from the end of a name.

    e.g. "United States." -> "United States" and "Acme, LLC." -> "Acme,
    LLC", but "Acme Corp.", "John D." and "Acme, L.L.C." stay, since their
    period belongs to an abbreviation or an initial.

    Caveat: an abbreviation of four letters or more keeps its period only
    when it is in PARTY_NAME_ENDING_ABBREVIATION_RE.

    Args:
        name: The name of a party, or a one-sided case name.

    Returns:
        The name without the caption's period.
    """
    if PARTY_NAME_ENDING_ACRONYM_RE.search(
        name
    ) or not PARTY_NAME_ENDING_ABBREVIATION_RE.search(name):
        return name.rstrip(".")
    return name


def drop_party_role(name: str) -> str:
    """Drop the role printed after a party's name without a comma.

    e.g. "Luis DELGADO Appellant/Petitioner" -> "Luis DELGADO", "STATE of
    Indiana Appellee-Plaintiff." -> "STATE of Indiana" and "Tammy Lee
    TAYLOR Appellee {Petitioner below}." -> "Tammy Lee TAYLOR". Only roles
    at the end are dropped: "Petitioner Corp." stays.

    Caveat: a name that is only a role, e.g. "PETITIONER", is returned as
    it is, and so is a role that completes the name, e.g. "... a Permit to
    Carry a Handgun by Applicant".

    Args:
        name: The name of a party, or a side of a case name.

    Returns:
        The name without the role.
    """
    # e.g. "Applicant / Counter-Applicant"
    if PARTY_NAME_ONLY_ROLE_RE.fullmatch(name):
        return name
    # A caption can print several, e.g. "Appellee {Petitioner below}"
    while match := PARTY_NAME_ROLE_RE.search(name):
        without_role = name[: match.start()]
        if PARTY_NAME_ROLE_OBJECT_RE.search(without_role):
            break
        name = without_role
    return name


def _shield_embedded_roles(name: str, saved: list[str]) -> str:
    """Hide role words that are part of the name from ``harmonize``.

    ``harmonize`` drops a role word wherever it stands. One that is not
    the whole party is part of the name, so it is put back afterwards.

    Args:
        name: One side's party name.
        saved: Role words already hidden. The new ones are appended.

    Returns:
        The name with those words replaced by placeholders.
    """
    if PARTY_ROLE_ONLY_RE.match(name.strip()):
        return name

    def replace(match: re.Match[str]) -> str:
        saved.append(match.group(0))
        return f"Rolehold{len(saved) - 1}end"

    return PARTY_ROLE_WORD_RE.sub(replace, name)


def _restore_embedded_roles(text: str, saved: list[str]) -> str:
    """Put role words hidden from ``harmonize`` back into a case name.

    Args:
        text: The case name ``harmonize`` returned.
        saved: The role words, in placeholder order.

    Returns:
        The case name with those words restored.
    """
    for index, word in enumerate(saved):
        text = text.replace(f"Rolehold{index}end", word)
    return text


def get_party_name(party: str, docket_number: str = "") -> str:
    """Get the name of the first party in a caption party's text.

    e.g. "Cody Allan KOTRC, Appellant (Defendant)," -> "Cody Allan KOTRC",
    "Luis DELGADO Appellant/Petitioner(s)," -> "Luis DELGADO",
    "Ashton ORR; Zaya Perysian, Plaintiffs," -> "Ashton ORR", and
    "STATE of Oklahoma, EX REL. OKLAHOMA BAR ASSOCIATION, Complainant," ->
    "STATE of Oklahoma, EX REL. OKLAHOMA BAR ASSOCIATION". A role at the
    end is dropped even when no comma precedes it, e.g. "Larry D.
    Blanton, Jr. Appellant-Defendant" -> "Larry D. Blanton, Jr."

    A caption's last party ends with a period, which is dropped unless it
    belongs to an abbreviation or an initial, e.g. "Florida." -> "Florida"
    but "Acme Corp." and "John D." stay. A docket number printed after the
    party is dropped too, e.g. "Jimmy A. SEVILLA-BRIONES 254P18-4", unless
    the caption has another docket number, since the number is then part
    of the name.

    Args:
        party: The text of a `<party>` element.
        docket_number: The docket number of the caption, if it has one.

    Returns:
        The party's name, without its role or description.
    """
    first = re.sub(r"\([^)]*\)", "", party.split(";")[0])
    name, *parts = [part.strip() for part in first.split(",")]
    for part in parts:
        if not PARTY_NAME_PART_RE.match(part):
            break
        name = f"{name}, {part}"
    name = re.sub(r"^the\s+", "", name.strip(" ,"), flags=re.IGNORECASE)
    name = drop_party_role(name)
    # A table entry prints the docket number after the party
    if match := PARTY_NAME_DOCKET_NUMBER_RE.search(name):
        caption_digits = re.sub(r"\D", "", docket_number)
        if (
            not caption_digits
            or re.sub(r"\D", "", match.group()) in caption_digits
        ):
            name = name[: match.start()]
    return drop_caption_period(name).strip()


def get_partyless_caption_title(soup: BeautifulSoup) -> str:
    """Get the title of a caption that has one for its parties.

    Ohio's tables print orders without parties under a title, e.g.
    "ADMINISTRATIVE ACTIONS", which is then the name of the case.

    Args:
        soup: The parsed XML.

    Returns:
        The title in title case, or an empty string when the caption has
        none of the known titles.
    """
    casebody = soup.select_one("casebody")
    for element in casebody.find_all(recursive=False) if casebody else []:
        if element.name == "opinion":
            break
        text = " ".join(element.get_text(" ", strip=True).split())
        if (
            element.name in ("heading", "p")
            and text.lower() in PARTYLESS_CAPTION_TITLES
        ):
            return text.title()
    return ""


def get_case_names(
    soup: BeautifulSoup, file_path: str = ""
) -> tuple[str, str]:
    """Get the case name and the full case name from the caption.

    The case name uses the first party on each side, e.g. "Cheri Lynn
    Marler v. State of Wyoming"; the full name is the whole caption.

    The case name follows the forms CourtListener uses for one-sided
    captions, e.g. "In re Smith" without the colon that reporters print:
    see `normalize_case_name_form`. The full name keeps the caption's.

    Caveat: when a side of the caption is only a role, e.g. "PETITIONER,
    Petitioner-Respondent, v. Michael K. GARLAND", the case name is the
    other side alone, and an error is logged so that the name is fixed by
    hand.

    Args:
        soup: The parsed XML.
        file_path: The path of the XML file, to tell which case it is in
            the error logged.

    Returns:
        The case name and the full case name, or empty strings when
        the XML has no parties and no title that stands for them.
    """
    left, right = get_party_sides(soup)
    if not left:
        title = get_partyless_caption_title(soup)
        return title, title
    # `harmonize` and `titlecase` read a "V." initial, as in "Richard V.
    # Spencer", as the "v." between the parties, so it is put back after.
    # Without a tagged separator, a "V." before a word can be the caption's
    # own, e.g. "<party>Doe V. State</party>", so only one that ends a name
    # is an initial, e.g. "DAVID V., Respondent". An "Ex parte" caption has
    # no "v." of its own, and its name is cut at one.
    is_ex_parte = re.match(r"ex\s+parte\b", left[0], re.IGNORECASE)
    initial_re = (
        r"\bV\.(?=[\s,;)-]|$)"
        if right or is_ex_parte
        else r"\bV\.(?=[,;)-]|$)"
    )
    left, right = (
        [re.sub(initial_re, V_INITIAL_PLACEHOLDER, party) for party in side]
        for side in (left, right)
    )
    docket_number = get_docket_number(soup)
    names = [
        get_party_name(side[0], docket_number)
        for side in (left, right)
        if side
    ]
    caption = " ".join(left)
    if right:
        caption = f"{caption} v. {' '.join(right)}"
    named = [
        name
        for name in names
        if name and not PARTY_NAME_ONLY_ROLE_RE.fullmatch(name)
    ]
    # `harmonize` drops a name that is only a role, which would leave a
    # name like "v. Michael K. Garland"
    if named and len(named) < len(names):
        logger.error(
            "A side of the caption of %s is only a role, so its case name "
            "has the other side alone and needs to be fixed by hand: %s",
            file_path,
            re.sub(V_INITIAL_PLACEHOLDER, "V.", caption),
        )
        names = named
    saved_roles: list[str] = []
    shielded = [_shield_embedded_roles(name, saved_roles) for name in names]
    case_name, case_name_full = (
        re.sub(V_INITIAL_PLACEHOLDER, "V.", name, flags=re.IGNORECASE)
        for name in (
            normalize_case_name_caps(
                _restore_embedded_roles(
                    harmonize(" v. ".join(shielded)), saved_roles
                )
            ),
            normalize_case_name_caps(drop_caption_period(caption.strip())),
        )
    )
    return normalize_case_name_form(case_name), case_name_full


def is_syllabus_heading(element: Tag) -> bool:
    """Tell whether an element is the heading printed above the syllabus.

    Only a `<heading>` right before a `<syllabus>` element, with the words
    of SYLLABUS_HEADINGS, is one. Any other heading before a syllabus, like
    "On Motion for Rehearing", is not.

    Args:
        element: An element of the head matter.

    Returns:
        True if it is the heading of the syllabus.
    """
    if element.name != "heading":
        return False
    following = element.find_next_sibling()
    if not isinstance(following, Tag) or following.name != "syllabus":
        return False
    words = re.sub(r"[^a-z]+", " ", element.get_text(" ").lower()).split()
    return " ".join(words) in SYLLABUS_HEADINGS


def get_headmatter(soup: BeautifulSoup) -> str:
    """Get the head matter: the `<casebody>` elements before its opinions.

    Wrapped in `<headmatter>` for `OpinionCluster.headmatter`, so the
    citation, parties, docket number, court, dates, attorneys and the rest
    can be shown above the opinions. Their values are also stored in their
    own fields. Elements in HEADMATTER_EXCLUDED are left out, and so is the
    heading of the syllabus, since the opinion page titles the syllabus
    itself. Their page numbers are kept in their place, and so is the
    footnote mark of the heading, since the page links both.

    Caveat: call it before `parse_extra_fields`, which removes the page
    numbers from the elements it reads.

    Args:
        soup: The parsed XML.

    Returns:
        The head matter XML, or an empty string if there is none.
    """
    if (casebody := soup.select_one("casebody")) is None:
        return ""
    elements = []
    for element in casebody.find_all(recursive=False):
        if element.name == "opinion":
            break
        if element.name in HEADMATTER_EXCLUDED:
            # The field of the element has no page numbers, and the pages
            # that start in it still have to be marked
            elements.extend(str(p) for p in element.select("page-number"))
            continue
        if is_syllabus_heading(element):
            # Besides its page, keep the mark of the syllabus note: the
            # note stays in the opinion, and the page only links the notes
            # when it finds as many marks as notes
            elements.extend(
                str(kept)
                for kept in element.select("page-number, footnotemark")
            )
            continue
        elements.append(str(element))
    if not elements:
        return ""
    return "<headmatter>\n{}\n</headmatter>".format("\n".join(elements))


def get_precedential_status(
    soup: BeautifulSoup, citations: list[FullCaseCitation]
) -> str:
    """Tell whether the scanned opinion is published or unpublished.

    Unpublished when its reporter only prints unpublished opinions, like
    F. App'x, or when the head matter or the start of the first opinion
    prints a notice like "NOT PRECEDENTIAL" or "Not for publication".

    Caveat: a notice deep in the opinion is not found, so that a
    published opinion citing an "unpublished opinion" stays published.

    Args:
        soup: The parsed XML.
        citations: The parsed citations of the opinion.

    Returns:
        A PRECEDENTIAL_STATUS value.
    """
    if any(c.corrected_reporter() in UNPUBLISHED_REPORTERS for c in citations):
        return PRECEDENTIAL_STATUS.UNPUBLISHED
    casebody = soup.select_one("casebody")
    head = []
    if casebody is not None:
        for element in casebody.find_all(recursive=False):
            if element.name == "opinion":
                head.append(element.get_text(" ")[:UNPUBLISHED_NOTICE_SPAN])
                break
            head.append(element.get_text(" "))
    if UNPUBLISHED_NOTICE_RE.search(" ".join(head)):
        return PRECEDENTIAL_STATUS.UNPUBLISHED
    return PRECEDENTIAL_STATUS.PUBLISHED


def read_dates(text: str, date_re: re.Pattern[str], group: int) -> list[date]:
    """Read the dates that a pattern finds in a text.

    Args:
        text: The text to search.
        date_re: The pattern of a date.
        group: Its group with the date.

    Returns:
        The real dates, in the order of the text.
    """
    dates = []
    for match in date_re.finditer(text):
        # Normalize "Sept." since dateutil only knows "Sep", and "22nd day
        # of May", which it can't read with the "day"
        date_text = re.sub(r"(?i)\bsept\b", "Sep", match.group(group))
        date_text = re.sub(r"(?i)\s+day\s+of\b", " of", date_text)
        try:
            parsed = convert_date_string(date_text)
        except ValueError, OverflowError:
            # e.g. an OCR error like "Feb. 30, 2024"
            continue
        if parsed:
            dates.append(parsed)
    return dates


def get_date_argued(soup: BeautifulSoup) -> date | None:
    """Parse the oral argument date of the scanned opinion.

    Books print it labeled "Argued", usually in an `<otherdate>` element,
    e.g. "Argued September 18, 2025", or with the decision date, e.g.
    "Argued Oct. 3, 2023. Decided May 22, 2024."

    Args:
        soup: The parsed XML.

    Returns:
        The first valid argued date, or None if there is none.
    """
    for element in soup.select("otherdate, decisiondate"):
        if dates := read_dates(element.get_text(" "), ARGUED_DATE_RE, 1):
            return dates[0]
    return None


def find_labeled_date(
    texts: list[str], labels: tuple[re.Pattern[str], ...]
) -> date | None:
    """Find the decision date that a label names in the texts.

    The latest date labeled "Decided" or "Reinstated" comes first, since a
    caption can print an earlier decision too, e.g. "Originally Decided:
    November 20, 2017 ... Decided upon remand from the Supreme Court: June
    22, 2020". Then the first date of each of the other labels, in order.

    Args:
        texts: The texts to search, in order.
        labels: The patterns of the other labels, e.g. FILED_DATE_RE.

    Returns:
        The date, or None when no label has a real one.
    """
    if decided := [
        d for t in texts for d in read_dates(t, DECIDED_DATE_RE, 1)
    ]:
        return max(decided)
    for label_re in labels:
        for text in texts:
            if dates := read_dates(text, label_re, 1):
                return dates[0]
    return None


def find_unlabeled_date(texts: list[str]) -> date | None:
    """Find the first date in the texts that isn't another event's.

    e.g. "November 21, 2024" in "Argued and Submitted December 14, 2023
    November 21, 2024".

    Args:
        texts: The texts to search, in order.

    Returns:
        The date, or None when every date is labeled as another event.
    """
    for text in texts:
        if dates := read_dates(
            OTHER_EVENT_DATE_RE.sub(" ", text), FULL_DATE_RE, 0
        ):
            return dates[0]
    return None


def find_partial_date(texts: list[str]) -> tuple[date, timedelta] | None:
    """Make an approximate date from part of a date in the texts.

    Args:
        texts: The texts to search, in order.

    Returns:
        The 15th of the month for "May 2019" or "March Term, 2020", or July
        1 for "2019", and how far the real date can be from it: half a
        year for a term, which lasts for months. None when the texts have
        no year.
    """
    for text in texts:
        if match := MONTH_YEAR_RE.search(text):
            month = re.sub(r"(?i)\bsept\b", "Sep", match.group(1))
            try:
                parsed = convert_date_string(f"{month} 15, {match.group(3)}")
            except ValueError, OverflowError:
                # e.g. "Mayor 2019" starts like a month
                parsed = None
            if parsed:
                return parsed, (
                    YEAR_DATE_MARGIN if match.group(2) else MONTH_DATE_MARGIN
                )
        if match := YEAR_RE.search(text):
            return date(int(match.group(1)), 7, 1), YEAR_DATE_MARGIN
    return None


def get_date_filed(
    soup: BeautifulSoup,
) -> tuple[date | None, timedelta | None]:
    """Parse the decision date of the scanned opinion.

    Books print it in brackets, e.g. "[May 22, 2024]", or with other dates,
    e.g. "Argued Oct. 3, 2023. Decided May 22, 2024." The date labeled
    "Decided" is used, else the first one labeled "Filed", since a motion
    can be filed after the decision, else "Released for Publication", else
    the first date that isn't labeled as another event, like "Argued",
    "Amended" or "Rehearing Granted".

    The portal doesn't always tag the date as the decision date, so the
    caption is searched in steps until one has a date:

    1. The `<decisiondate>` elements.
    2. Those and the `<otherdate>` elements as one text, since a date line
       can be split between them, e.g. `<decisiondate>Filed:</decisiondate>
       <otherdate>11/17/2021</otherdate><otherdate>Closed: 01/27/2022
       </otherdate>`. "Closed", the day such an order was made, comes before
       "Filed" here, and "Signed" and "Released for Publication" after it.
    3. The rest of the caption, e.g. a date line tagged as the disposition,
       but only for a labeled date. The syllabus, summary and headnotes
       aren't read, since they tell the events of the case. The history is
       read last, and only for "Decided", since it has the dates of the
       lower court.
    4. A date that starts an element of the rest of the caption, which is
       the date line run into it, e.g. `<disposition>July 14, 2025 Case
       below, 139 F.4th 63. The application ...</disposition>`.
    5. The date of Louisiana's public domain citation, which is the
       decision's, e.g. "2021-0202 (La.App. 1 Cir. 10/4/21)".

    When none has the decision's date, the date is approximate:

    6. Part of a date in the `<decisiondate>` elements, as in the Harvard
       importer: the 15th for "May 2019", and July 1 for "2019".
    7. The first date of the date elements, though it is another event's,
       e.g. "Argued September 16, 2020".
    8. Part of a date in the `<otherdate>` elements.
    9. The date a footnote gives for an earlier filing of the decision,
       e.g. "This decision was originally filed as an unpublished opinion
       on September 16, 2020."
    10. A term of the court printed anywhere in the caption, e.g. "March
        Term, 2020".

    Args:
        soup: The parsed XML.

    Returns:
        The decision date, or None if it can't be parsed, and how far the
        decision can be from it when the date is approximate, else None.
    """
    # Anywhere, since the portal can put the end of a caption in the opinion
    date_elements = soup.select("decisiondate, otherdate")
    decision_dates = [
        e.get_text(" ") for e in date_elements if e.name == "decisiondate"
    ]
    date_line = " ".join(e.get_text(" ") for e in date_elements)
    caption, history, head = [], [], []
    casebody = soup.select_one("casebody")
    for element in casebody.find_all(recursive=False) if casebody else []:
        if element.name == "opinion":
            break
        head.append(element.get_text(" "))
        if element.name == "history":
            history.append(element.get_text(" "))
        elif element.name not in DATELESS_CAPTION_ELEMENTS:
            caption.append(element.get_text(" "))
    labels = (
        CLOSED_DATE_RE,
        FILED_DATE_RE,
        SIGNED_DATE_RE,
        RELEASED_DATE_RE,
    )

    if found := (
        find_labeled_date(decision_dates, (FILED_DATE_RE, RELEASED_DATE_RE))
        or find_unlabeled_date(decision_dates)
        or find_labeled_date([date_line], labels)
        or find_unlabeled_date([date_line])
        or find_labeled_date([" ".join(caption)], labels)
        or find_labeled_date([" ".join(caption + history)], ())
        or next(
            (
                found_date
                for text in caption
                if (
                    start := re.match(
                        rf"\W*{FULL_DATE_PATTERN}", text, re.IGNORECASE
                    )
                )
                for found_date in read_dates(start[0], FULL_DATE_RE, 0)
            ),
            None,
        )
        or next(
            iter(read_dates(" ".join(head), LOUISIANA_CITATION_DATE_RE, 1)),
            None,
        )
    ):
        return found, None

    # A part of the decision's date is closer to it than another event's
    unlabeled = [
        text
        for text in decision_dates
        if not re.search(OTHER_EVENT_LABEL, text, re.IGNORECASE)
    ]
    if approximate := find_partial_date(unlabeled):
        return approximate
    if other_events := [
        d
        for text in [*decision_dates, date_line]
        for d in read_dates(text, FULL_DATE_RE, 0)
    ]:
        return other_events[0], YEAR_DATE_MARGIN
    if partial := find_partial_date([date_line]):
        return partial
    footnotes = " ".join(e.get_text(" ") for e in soup.select("footnote"))
    if earlier := read_dates(footnotes, FOOTNOTE_DECISION_DATE_RE, 1):
        return earlier[0], YEAR_DATE_MARGIN
    terms = [
        match[0] for text in head if (match := COURT_TERM_RE.search(text))
    ]
    return find_partial_date(terms[:1]) or (None, None)


def get_page_count(soup: BeautifulSoup) -> int | None:
    """Get the number of printed pages of the casebody.

    Args:
        soup: The parsed XML.

    Returns:
        The page count, or None if the page attributes are missing.
    """
    casebody = soup.select_one("casebody")
    if not casebody:
        return None
    first_page, last_page = casebody.get("firstpage"), casebody.get("lastpage")
    if not (
        isinstance(first_page, str)
        and isinstance(last_page, str)
        and first_page.isdigit()
        and last_page.isdigit()
    ):
        return None
    return int(last_page) - int(first_page) + 1


def get_judges(soup: BeautifulSoup) -> str:
    """Get the judges names from the `judges` and `author` elements.

    Args:
        soup: The parsed XML.

    Returns:
        A comma separated, deduplicated and sorted list of last names.
    """
    names = [
        extract_judge_last_name(e.get_text(" ", strip=True))
        for e in soup.select("judges, author")
    ]
    return titlecase(
        ", ".join(sorted(set(itertools.chain.from_iterable(names))))
    )


def find_court_ids(court_text: str, reporter: str) -> list[str]:
    """Find the court of a scanned opinion with courts-db.

    The portal can leave a page number or stray punctuation in the court,
    e.g. "United States Court of Appeals, *1351 Federal Circuit.", or tag a
    court of the case's caption with it, e.g. "United States Court of
    Appeals, Fifth Circuit. UNITED STATES DISTRICT COURT DISTRICT OF
    LOUISIANA". A caption prints its court in caps or after "In the", so
    when the text finds no single court, its other sentences are tried.

    Args:
        court_text: The text of the `<court>` elements.
        reporter: The reporter of the scan's citation.

    Returns:
        The court ids found: only one when the court is known.
    """
    if court_id := REPORTER_COURTS.get(reporter):
        return [court_id]
    text = re.sub(r"\*\d+\s*", "", court_text)
    text = re.sub(r"(?<=\w)-(?=Circuit\b)|/", " ", text)
    found = get_court_id(text)
    if len(found) == 1:
        return found
    sentence_courts = {
        courts[0]
        for sentence in re.split(r"(?<=[a-z)])\.\s+", text)
        if sentence.strip()
        and not sentence.isupper()
        and not re.match(r"\s*in the\b", sentence, re.IGNORECASE)
        and len(courts := get_court_id(sentence)) == 1
    }
    return sorted(sentence_courts) or found


def get_order_text_element(casebody: Tag) -> Tag | None:
    """Get the end of the head matter, to stand for an opinion without text.

    A book can print an order as its caption and one more line, which the
    portal can tag as anything: the history, e.g. "Former decision, 143
    S.Ct. 354.", the judges, e.g. "Petition for rehearing denied. Justice
    Alito took no part ...", or a second `<parties>`, e.g.
    "ADMINISTRATIVELY CLOSING CASE."

    Args:
        casebody: The `<casebody>` element.

    Returns:
        The last element with text before the first opinion, or None when
        it is part of the caption itself: its citation, docket number,
        court, dates, attorneys or first parties. A second `<parties>` is
        returned as a paragraph.
    """
    last = None
    for element in casebody.find_all(recursive=False):
        if element.name == "opinion":
            break
        if element.get_text(strip=True):
            last = element
    if last is None or last.name in CAPTION_ONLY_ELEMENTS:
        return None
    if last.name == "parties":
        if last is casebody.find("parties"):
            return None
        # Not parties, so they don't read as some in the opinion
        for element in last.find_all(["party", "separator"]):
            element.unwrap()
        last.name = "p"
        return last
    # e.g. a caption that the portal wrapped in a paragraph
    if last.find([*CAPTION_ONLY_ELEMENTS, "party"]):
        return None
    return last


def parse_scan_xml(
    xml: str,
    file_path: str,
    court_id: str | None,
) -> ScanCase | None:
    """Parse a scanning project final XML into a ScanCase.

    Logs a warning and returns None when the XML lacks data required to
    import it: opinion, parties, date, court or citation.

    A table entry prints only the caption and the disposition, so its
    opinion has no text. The disposition is then the opinion, with the
    paragraph around it if it has one. Without a disposition, the end of
    the head matter is the opinion (see `get_order_text_element`). Without
    one either, the file is skipped: with no text to match a cluster, it
    would always be added as a new, empty one.

    Args:
        xml: The XML content.
        file_path: The path of the XML file, used for logging.
        court_id: The CL court id. When None, it is looked up with
            courts-db from the `court` element.

    Returns:
        A ScanCase, or None if the file can't be imported.
    """
    soup = BeautifulSoup(xml, "lxml-xml")

    casebody = soup.select_one("casebody")
    schema = casebody.get("schema") if casebody else None
    if casebody is None or schema not in SUPPORTED_SCHEMAS:
        logger.warning(
            "Unsupported schema %s in %s. Supported: %s",
            schema,
            file_path,
            sorted(SUPPORTED_SCHEMAS),
        )
        return None

    scan_id, scan_opinion_id = (
        casebody.get("scan-id"),
        casebody.get("opinion-id"),
    )
    if not (
        isinstance(scan_id, str)
        and scan_id
        and isinstance(scan_opinion_id, str)
        and scan_opinion_id
    ):
        logger.warning("Missing scan-id or opinion-id in %s", file_path)
        return None

    opinion_elements = soup.select("opinion")
    if not opinion_elements:
        logger.warning("No opinion found in %s", file_path)
        return None
    # Read before a disposition moves into an empty opinion, since its
    # paragraph can have the date: "<p>Decided May 22, 2024. <disposition>
    # Affirmed.</disposition></p>"
    date_filed, date_filed_margin = get_date_filed(soup)
    if not any(op.get_text(strip=True) for op in opinion_elements):
        # The portal can wrap the disposition in a paragraph with the words
        # around it, e.g. "<p>Writ <disposition>denied.</disposition> See
        # Rule 39.8.</p>", which then moves whole. From a paragraph with
        # other parts of the caption, like the date, only the disposition
        # moves, so they stay in the head matter.
        dispositions = []
        for element in casebody.find_all(
            ["disposition", "p"], recursive=False
        ):
            if element.name == "p" and element.find(CAPTION_ELEMENTS):
                dispositions.extend(element.find_all("disposition"))
            elif element.name == "disposition" or element.find("disposition"):
                dispositions.append(element)
        dispositions = [d for d in dispositions if d.get_text(strip=True)]
        if not dispositions and (order := get_order_text_element(casebody)):
            dispositions = [order]
        if not dispositions:
            logger.warning("No opinion text in %s", file_path)
            return None
        # Moved, so it isn't in the head matter too
        for disposition in dispositions:
            opinion_elements[0].append(disposition.extract())
    # Copy the opinion XML before `parse_extra_fields` mutates the soup
    opinions = [copy.copy(op) for op in opinion_elements]
    headmatter = get_headmatter(soup)

    case_name, case_name_full = get_case_names(soup, file_path)
    if not case_name:
        logger.warning("No parties found in %s", file_path)
        return None

    if not date_filed:
        logger.warning(
            "Can't parse date '%s' in %s",
            get_element_text(soup, "decisiondate", " "),
            file_path,
        )
        return None

    # Before the court, which the reporter of the citation can tell
    cite_strings = get_citation_strings(soup)
    cites = parse_citations(cite_strings, file_path)
    if not cites:
        logger.warning("No valid citation %s in %s", cite_strings, file_path)
        return None

    if not court_id:
        court_text = get_element_text(soup, "court", " ")
        found_courts = find_court_ids(
            court_text, cites[0].corrected_reporter()
        )
        if len(found_courts) != 1:
            logger.warning(
                "Court not found for '%s' in %s. Found: %s",
                court_text,
                file_path,
                found_courts,
            )
            return None
        court_id = found_courts[0]
    court = (
        Court.objects.filter(id=court_id)
        .select_related("parent_court")
        .first()
    )
    if not court:
        logger.warning("Court not found in CourtListener: %s", court_id)
        return None
    if not court.in_use and court.parent_court:
        # Courts not in use keep their opinions in their parent court, e.g.
        # the Florida district courts of appeal in "fladistctapp", where
        # scraped cases are found and new ones belong
        logger.info(
            "Using court %s, the parent of %s, which is not in use",
            court.parent_court.pk,
            court.pk,
        )
        court = court.parent_court

    short_data = parse_extra_fields(soup, list(SHORT_FIELDS), False)
    long_data = parse_extra_fields(soup, list(LONG_FIELDS), True)
    cluster_fields = {
        SHORT_FIELDS.get(name) or LONG_FIELDS[name]: value
        for name, value in {**short_data, **long_data}.items()
        if value
    }
    if headmatter:
        cluster_fields["headmatter"] = headmatter

    return ScanCase(
        xml=xml,
        scan_id=scan_id,
        scan_opinion_id=scan_opinion_id,
        case_name=case_name,
        case_name_short=cnt.make_case_name_short(case_name),
        case_name_full=case_name_full,
        docket_number=get_docket_number(soup),
        court=court,
        date_filed=date_filed,
        date_filed_margin=date_filed_margin,
        date_argued=get_date_argued(soup),
        parsed_citations=cites,
        judges=get_judges(soup),
        precedential_status=get_precedential_status(soup, cites),
        page_count=get_page_count(soup),
        # The whole casebody, like a scraped PDF that prints the caption,
        # docket number and dates above the opinion. With the opinions
        # alone, short ones fail the length check against scraped texts.
        body_characters=clean_body_content(
            str(soup.select_one("casebody") or "")
        ),
        cluster_fields=cluster_fields,
        opinions=opinions,
    )


def find_imported_scan(scan_case: ScanCase) -> int | None:
    """Find the id of the cluster this scanned opinion was imported into.

    The stored XML file name starts with the scan and opinion ids, so it is
    looked for in the clusters with the volume and reporter of one of the
    opinion's citations, which are indexed, unlike the file path. The page
    is left out, since a correction in the portal can change it. The
    cluster's citations aren't updated then, so a warning names the scan's
    citations that the cluster lacks, for review. It also names one that the
    import skipped because the cluster had another from that reporter.

    Caveat: a merged cluster that didn't get any of the scan's citations
    isn't found here; `find_existing_cluster` matches it again, and the
    import is skipped because the cluster already has a scan XML.

    A scanned opinion should be imported into a single cluster. If several
    clusters have it, an error is logged for review and the lowest id is
    returned, so no further cluster is created.

    Args:
        scan_case: The parsed scanned opinion.

    Returns:
        The cluster id, or None if it was not imported yet.
    """
    volumes = Q()
    for cite in scan_case.parsed_citations:
        volumes |= Q(
            citations__volume=cite.groups["volume"],
            citations__reporter=cite.corrected_reporter(),
        )
    # The citations join returns a cluster once per matching citation
    cluster_ids = list(
        OpinionCluster.objects.filter(
            volumes,
            filepath_xml_scan__contains=f"/{scan_case.file_name_prefix}",
        )
        .order_by("pk")
        .values_list("pk", flat=True)
        .distinct()
    )
    if len(cluster_ids) > 1:
        logger.error(
            "Scanned opinion %s was imported into several clusters: %s",
            scan_case.file_name_prefix,
            cluster_ids,
        )
    if not cluster_ids:
        return None
    cluster_id = cluster_ids[0]
    # Check each citation, since a correction can change one of several
    # parallel citations
    if missing := [
        cite.corrected_citation()
        for cite in scan_case.parsed_citations
        if not Citation.objects.filter(
            cluster_id=cluster_id,
            volume=cite.groups["volume"],
            reporter=cite.corrected_reporter(),
            page=cite.groups["page"],
        ).exists()
    ]:
        logger.warning(
            "Cluster %s doesn't have the citations %s of scanned opinion %s. "
            "Review it: %s%s",
            cluster_id,
            "; ".join(missing),
            scan_case.file_name_prefix,
            BASE_URL,
            OpinionCluster.objects.get(pk=cluster_id).get_absolute_url(),
        )
    return cluster_id


def find_existing_cluster(
    scan_case: ScanCase,
    database: str = DEFAULT_DB_ALIAS,
    excluded_ids: Collection[int] = (),
) -> OpinionCluster | None:
    """Find a cluster from another source that matches the scanned opinion.

    Uses the Harvard importer's matching: first by citation, then by court
    and date, comparing case names, docket numbers and opinion text.

    The court and date matching reads the text of every cluster of the court
    filed within a month of the scan, so it can read a replica instead. The
    citation matching always reads the default database.

    Caveat: a replica is behind the default database, so the court and date
    matching misses the latest clusters there, e.g. the same case imported
    moments ago from the scan of another reporter, which is then added
    twice.

    The court and date matching reads the clusters filed within a month of
    the scan's date. A date that stands for a year, or is another event's,
    can be further from the cluster's, so its own margin is used.

    Args:
        scan_case: The parsed scanned opinion.
        database: The database of the court and date matching.
        excluded_ids: Clusters that matched but are other cases, e.g. the
            ones printed on the page of the scan.

    Returns:
        The matching cluster, read from the default database, or None.
    """
    # `find_previously_imported_cases` expects Harvard-shaped data
    data = {
        "citations": [{"cite": cite} for cite in scan_case.citations],
        "docket_number": scan_case.docket_number,
        "name_abbreviation": scan_case.case_name,
    }
    # The matching's own margin already covers an approximate month
    date_margin = {}
    if scan_case.date_filed_margin == YEAR_DATE_MARGIN:
        date_margin["date_margin"] = YEAR_DATE_MARGIN
    cluster = find_previously_imported_cases(
        data,
        scan_case.court.pk,
        scan_case.date_filed,
        scan_case.body_characters,
        scan_case.case_name_full,
        scan_case.citation,
        database,
        excluded_ids=excluded_ids,
        **date_margin,
    )
    if cluster is None or cluster._state.db == DEFAULT_DB_ALIAS:
        return cluster
    # Saving or refreshing a cluster read from the replica would use the
    # replica, so read it again
    return (
        OpinionCluster.objects.using(DEFAULT_DB_ALIAS)
        .select_related("docket")
        .filter(pk=cluster.pk)
        .first()
    )


def make_opinion(op: Tag, cluster_id: int) -> Opinion:
    """Build an unsaved Opinion from an `<opinion>` element.

    Args:
        op: The opinion element.
        cluster_id: The id of the cluster the opinion belongs to.

    Returns:
        The unsaved Opinion.
    """
    opinion_xml = str(op)
    author_str = ""
    per_curiam = False
    if author := op.select_one("author"):
        for page_number in author.select("page-number"):
            page_number.extract()
        author_text = author.get_text(" ", strip=True)
        # Check the raw text: extract_judge_last_name drops "Per Curiam"
        per_curiam = bool(PER_CURIAM_RE.search(author_text))
        # A byline can name several judges ("Klein and Stone, JJ.")
        author_str = titlecase(
            ", ".join(
                extract_judge_last_name(titlecase(author_text.strip(":")))
            )
        )
    op_type = op.get("type")
    opinion_type = map_opinion_type(
        op_type if isinstance(op_type, str) else ""
    )
    if (
        opinion_type == Opinion.COMBINED
        and not per_curiam
        and author_str
        and "," not in author_str
    ):
        # An opinion without a type that a single judge wrote is the
        # opinion of the court, not a combined one
        opinion_type = Opinion.LEAD
    return Opinion(
        cluster_id=cluster_id,
        type=opinion_type,
        author_str="Per Curiam" if per_curiam else author_str,
        per_curiam=per_curiam,
        xml_scan=opinion_xml,
        extracted_by_ocr=True,
    )


def queue_citation_finding(opinion_pks: list[int], queue: str | None) -> None:
    """Find the citations of the opinions once the import is committed.

    This builds `html_with_citations` from the scanned XML, replacing the
    one of a merged opinion, which came from the court's text.

    The import is committed when the task is queued, so a failure to queue
    it is logged with the opinion ids instead of failing the import.

    The opinions aren't percolated, since search alerts for old cases would
    only be noise.

    Caveat: without a queue nothing is done, and `html_with_citations` stays
    empty until `find_citations` is run. An overwrite clears it then (see
    `replace_opinion_content`).

    Args:
        opinion_pks: The ids of the imported opinions.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
    """
    if queue is None:
        return

    def queue_task() -> None:
        try:
            find_citations_and_parentheticals_for_opinion_by_pks.apply_async(
                args=(opinion_pks,), queue=queue
            )
        except Exception:
            logger.exception(
                "Could not queue citation finding for opinions %s",
                opinion_pks,
            )

    transaction.on_commit(queue_task)


def store_scan_xml(
    cluster: OpinionCluster,
    scan_case: ScanCase,
    update_fields: list[str],
) -> None:
    """Upload the scanned XML to the cluster's `filepath_xml_scan` and save.

    Call it as the last step of the import transaction, so a failed database
    write rolls back before the file is uploaded. The upload comes before the
    cluster save that stores its path, so the file is deleted if that save
    fails, and no orphan is left.

    The storage never overwrites: when the name is taken, it adds `_1`,
    `_2`, etc. A scan imported again gets a new file, and the previous ones
    are kept, so the cluster can be rolled back to an earlier version.

    Args:
        cluster: A cluster with a pk.
        scan_case: The parsed scanned opinion.
        update_fields: The other cluster fields to save with the path.
    """
    cluster.filepath_xml_scan.save(
        scan_case.file_name,
        ContentFile(scan_case.xml.encode()),
        save=False,
    )
    try:
        cluster.save(update_fields=["filepath_xml_scan", *update_fields])
    except Exception:
        cluster.filepath_xml_scan.delete(save=False)
        raise


def add_opinion_content(
    opinion: Opinion, scan_case: ScanCase
) -> OpinionContent:
    """Store the XML of a new scanned opinion in OpinionContent.

    The XML is also kept in `Opinion.xml_scan` until the site reads from
    OpinionContent.

    Args:
        opinion: The saved scanned opinion.
        scan_case: The parsed scanned opinion.

    Returns:
        The new OpinionContent, its main version.
    """
    return OpinionContent.objects.create(
        opinion=opinion,
        content=opinion.xml_scan,
        source=OpinionContent.FLP_SCANNING,
        extraction_type=OpinionContent.OCR_ENSEMBLE,
        is_main_version=True,
        sha1=sha1(opinion.xml_scan),
        page_count=scan_case.page_count,
    )


# Opinion fields with the text of the writing, in the order they are read
# to compare two opinions
OPINION_TEXT_FIELDS = (
    "xml_scan",
    "xml_harvard",
    "html_columbia",
    "html_lawbox",
    "html_anon_2020",
    "html",
    "plain_text",
    "html_with_citations",
)

# Opinion types of the main writing of a case. The scan's first opinion of
# one of these types is the one the single opinion of a cluster becomes a
# version of.
LEAD_OPINION_TYPES = {
    Opinion.COMBINED,
    Opinion.UNANIMOUS,
    Opinion.LEAD,
    Opinion.PLURALITY,
}


@dataclass
class OpinionMergePlan:
    """How the scanned opinions go into an existing cluster.

    The scanned opinions are always created in the cluster, as the main
    versions: a scan is the published version of a case, like the advance
    sheet after the slip opinion. Each cluster opinion in `versions`
    becomes a version of the scanned opinion paired with it.
    """

    new_opinions: list[Opinion]
    versions: list[tuple[Opinion, Opinion]] = field(default_factory=list)

    def describe(self) -> str:
        """Describe the plan for the logs, e.g. "2 new opinions, ..."."""
        pairs = ", ".join(
            f"{version.pk} as a version of {describe_opinions([main])}"
            for version, main in self.versions
        )
        count = len(self.new_opinions)
        return f"{count} new opinion{'s' if count > 1 else ''}, with {pairs}"


def get_lead_opinion(opinions: list[Opinion]) -> Opinion:
    """Get the main writing of a case among its opinions.

    Args:
        opinions: The opinions, in the order they are printed.

    Returns:
        The first lead-type opinion, or the first opinion.
    """
    return next(
        (o for o in opinions if o.type in LEAD_OPINION_TYPES), opinions[0]
    )


def get_author_names(opinion: Opinion) -> set[str]:
    """Get the lowercased last names of an opinion's author.

    Per curiam opinions are named "per curiam", so they match each other.

    Args:
        opinion: The opinion.

    Returns:
        The names from `author_str`, or from `author`, or an empty set.
    """
    if opinion.per_curiam or PER_CURIAM_RE.search(opinion.author_str):
        return {"per curiam"}
    if opinion.author_str:
        return {n.lower() for n in extract_judge_last_name(opinion.author_str)}
    if opinion.author:
        return {opinion.author.name_last.lower()}
    return set()


def get_opinion_words(opinion: Opinion) -> str:
    """Get the words of an opinion's text, to compare it with another one.

    Args:
        opinion: The opinion.

    Returns:
        Its first text field with content, without markup, lowercased
        and with single spaces.
    """
    text = next(
        (
            value
            for name in OPINION_TEXT_FIELDS
            if (value := getattr(opinion, name))
        ),
        "",
    )
    words = BeautifulSoup(text, "lxml").get_text(" ")
    return re.sub(r"\s+", " ", words).strip().lower()


def is_same_writing(cl_opinion: Opinion, scan_opinion: Opinion) -> bool:
    """Check whether a cluster opinion and a scanned one are the same writing.

    They need the same author, known on both sides, and similar text: the
    loose thresholds of `merge_opinion_versions`, since OCR and court text
    differ in punctuation, page numbers and headers.

    Args:
        cl_opinion: A cluster opinion.
        scan_opinion: An unsaved scanned opinion.

    Returns:
        True if they are the same writing.
    """
    authors = get_author_names(cl_opinion)
    if not (authors and authors & get_author_names(scan_opinion)):
        return False
    cl_words = get_opinion_words(cl_opinion)
    scan_words = get_opinion_words(scan_opinion)
    if not passes_length_ratio_check(cl_words, scan_words)[0]:
        return False
    return get_text_similarity(cl_words, scan_words)[1]


def describe_opinions(opinions: list[Opinion]) -> str:
    """Describe opinions for the logs, e.g. "[Lead Opinion (Gerber)]".

    Args:
        opinions: The opinions.

    Returns:
        Their types and authors.
    """
    return "[{}]".format(
        ", ".join(
            f"{o.get_type_display()} ({o.author_str or 'no author'})"
            for o in opinions
        )
    )


def pair_opinions(
    cl_opinions: list[Opinion], scan_opinions: list[Opinion]
) -> list[tuple[Opinion, Opinion]] | None:
    """Pair each cluster opinion with the scanned opinion of the same writing.

    Each pair must be the same writing (see `is_same_writing`), and each
    cluster opinion must pair with exactly one scanned opinion.

    Args:
        cl_opinions: The cluster's main-version opinions.
        scan_opinions: The unsaved scanned opinions.

    Returns:
        The (cluster opinion, scanned opinion) pairs, or None unless
        every opinion pairs one-to-one.
    """
    if len(cl_opinions) != len(scan_opinions):
        return None
    pairs = []
    unpaired = list(scan_opinions)
    for cl_opinion in cl_opinions:
        matches = [o for o in unpaired if is_same_writing(cl_opinion, o)]
        if len(matches) != 1:
            return None
        unpaired.remove(matches[0])
        pairs.append((cl_opinion, matches[0]))
    return pairs


def plan_opinion_merge(
    cluster: OpinionCluster, scan_case: ScanCase
) -> OpinionMergePlan | None:
    """Plan how the scanned opinions go into an existing cluster.

    The scanned opinions are always created. The cluster's opinions become
    their versions:
    - A single cluster opinion, like a scraped combined one, becomes a
      version of the scan's lead opinion, whatever their types.
    - Several cluster opinions each become a version of the scanned opinion
      with the same author and text (see `pair_opinions`).

    Versions of an opinion are kept in its cluster, so they are ignored.

    Caveat: it reads the scanned opinions with `make_opinion`, which
    removes the page numbers from their `<author>` elements.

    Args:
        cluster: The matching cluster.
        scan_case: The parsed scanned opinion.

    Returns:
        The plan, or None if the cluster has no opinions or its
        opinions can't be paired.
    """
    cl_opinions = list(
        cluster.sub_opinions.filter(main_version__isnull=True).order_by(
            "ordering_key", "pk"
        )
    )
    scan_opinions = [make_opinion(op, cluster.id) for op in scan_case.opinions]
    if len(cl_opinions) == 1:
        return OpinionMergePlan(
            new_opinions=scan_opinions,
            versions=[(cl_opinions[0], get_lead_opinion(scan_opinions))],
        )
    if pairs := pair_opinions(cl_opinions, scan_opinions):
        return OpinionMergePlan(new_opinions=scan_opinions, versions=pairs)
    return None


def make_version(version: Opinion, main_opinion: Opinion) -> None:
    """Make an opinion a version of another opinion of its cluster.

    Like `merge_opinion_versions`, the objects that reference the version
    are moved to the main opinion, its citation data is deleted, its own
    versions are moved to the main opinion, and it's removed from search
    once the import is committed. Unlike it, both opinions are in the same
    cluster, so no cluster or docket is merged, and what other opinions and
    RECAP documents say about the version moves to the main opinion, since
    they refer to the same case: their citations and parentheticals.

    The version and its own versions get a new `date_modified`, so those
    who sync by that date see them change. The moved citations have no
    such date.

    Args:
        version: The saved opinion that becomes a version.
        main_opinion: The saved opinion it is a version of.
    """
    update_referencing_objects(main_opinion, version)
    # delete_version_related_objects deletes what refers to the version,
    # so move first what refers to the case
    already_citing = OpinionsCited.objects.filter(
        cited_opinion=main_opinion
    ).values("citing_opinion_id")
    OpinionsCited.objects.filter(cited_opinion=version).exclude(
        citing_opinion_id__in=already_citing
    ).update(cited_opinion=main_opinion)
    already_citing_documents = OpinionsCitedByRECAPDocument.objects.filter(
        cited_opinion=main_opinion
    ).values("citing_document_id")
    OpinionsCitedByRECAPDocument.objects.filter(cited_opinion=version).exclude(
        citing_document_id__in=already_citing_documents
    ).update(cited_opinion=main_opinion)
    moved_parentheticals = Parenthetical.objects.filter(
        described_opinion=version
    ).update(described_opinion=main_opinion)
    # A version points to a main opinion, not to another version
    Opinion.objects.filter(main_version=version).update(
        main_version=main_opinion, date_modified=timezone.now()
    )
    version.main_version = main_opinion
    version.html_with_citations = ""
    version.save(
        update_fields=["main_version", "html_with_citations", "date_modified"]
    )
    delete_version_related_objects(version)
    if moved_parentheticals:
        # The groups of the moved parentheticals still name the version
        create_parenthetical_groups(main_opinion.cluster)
    es_id = ES_CHILD_ID(version.pk).OPINION
    transaction.on_commit(
        lambda: remove_document_from_es_index.delay(
            OpinionDocument.__name__, es_id, version.cluster_id
        )
    )


def fill_from_version(opinion: Opinion, version: Opinion) -> None:
    """Fill the empty author fields of a scanned opinion from its version.

    The version's author is only taken when the scan's byline names no one
    or names that judge, so a scraped opinion attributed to another judge
    doesn't override the printed byline. The texts of the version, like its
    HTML, stay on the version, so the scanned text is the one shown.

    Args:
        opinion: The unsaved scanned opinion.
        version: The cluster opinion that becomes its version.
    """
    if (
        not opinion.author
        and version.author
        and (
            not opinion.author_str
            or version.author.name_last.lower() in get_author_names(opinion)
        )
    ):
        opinion.author = version.author
    for field_name in ("author_str", "joined_by_str"):
        if not getattr(opinion, field_name) and (
            value := getattr(version, field_name)
        ):
            setattr(opinion, field_name, value)


def add_scanned_opinions(
    cluster: OpinionCluster, plan: OpinionMergePlan, scan_case: ScanCase
) -> list[Opinion]:
    """Create the plan's scanned opinions, and make its versions point to them.

    Args:
        cluster: The cluster.
        plan: The merge plan.
        scan_case: The parsed scanned opinion.

    Returns:
        The created opinions.
    """
    # The ordering key is unique in the cluster, versions included, and the
    # new opinions take 1 to N
    cluster.sub_opinions.exclude(ordering_key=None).update(ordering_key=None)
    link_judges(cluster, plan.new_opinions)
    for version, opinion in plan.versions:
        version.ordering_key = None
        fill_from_version(opinion, version)
    for ordering_key, opinion in enumerate(plan.new_opinions, start=1):
        opinion.ordering_key = ordering_key
        opinion.save()
        add_opinion_content(opinion, scan_case)
    for version, opinion in plan.versions:
        make_version(version, opinion)
    return plan.new_opinions


def fill_date_argued(docket: Docket, scan_case: ScanCase) -> bool:
    """Set the docket's date_argued from the scan, if the docket has none.

    A differing date already on the docket is kept and logged.

    Args:
        docket: The docket of the cluster the scan is merged into.
        scan_case: The parsed scanned opinion.

    Returns:
        True if the docket's date_argued was set, so it must be saved.
    """
    if not scan_case.date_argued:
        return False
    if docket.date_argued:
        if docket.date_argued != scan_case.date_argued:
            logger.debug(
                "Docket %s keeps its date_argued %s instead of the scan's %s",
                docket.pk,
                docket.date_argued,
                scan_case.date_argued,
            )
        return False
    logger.info("Filling empty date_argued of docket %s", docket.pk)
    docket.date_argued = scan_case.date_argued
    return True


def merge_into_cluster(
    cluster: OpinionCluster,
    plan: OpinionMergePlan,
    scan_case: ScanCase,
    queue: str | None,
) -> None:
    """Merge a scanned opinion into an existing cluster.

    Adds missing citations, fills empty cluster fields and the docket's
    date_argued, creates the scanned opinions and makes the cluster's
    opinions their versions as the plan says, stores the XML, and updates
    the cluster and docket sources.

    Args:
        cluster: The matching cluster.
        plan: How the scanned opinions go into the cluster, from
            `plan_opinion_merge`.
        scan_case: The parsed scanned opinion.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
    """
    with transaction.atomic():
        add_citations_to_cluster(scan_case.citations, cluster.id)

        # Only save the changed fields, since the cluster was loaded before
        # the slow matching and other processes may have changed it since
        update_fields = ["source", "date_modified"]
        for field_name, value in {
            **scan_case.cluster_fields,
            "judges": scan_case.judges,
        }.items():
            if not value:
                continue
            if current := getattr(cluster, field_name):
                if current != value:
                    logger.debug(
                        "Cluster %s keeps its %s %r instead of the scan's %r",
                        cluster.id,
                        field_name,
                        current,
                        value,
                    )
                continue
            logger.info(
                "Filling empty %s of cluster %s", field_name, cluster.id
            )
            setattr(cluster, field_name, value)
            update_fields.append(field_name)
        if cluster.precedential_status in ("", PRECEDENTIAL_STATUS.UNKNOWN):
            cluster.precedential_status = scan_case.precedential_status
            update_fields.append("precedential_status")
        cluster.source = ClusterSources.merge_sources(
            cluster.source, ClusterSources.SCANNING_PROJECT
        )

        docket = cluster.docket
        docket_update_fields = []
        if (
            source := Docket.merge_sources(
                docket.source, Docket.SCANNING_PROJECT
            )
        ) != docket.source:
            docket.source = source
            docket_update_fields.append("source")
        if fill_date_argued(docket, scan_case):
            docket_update_fields.append("date_argued")
        if docket_update_fields:
            docket.save(update_fields=[*docket_update_fields, "date_modified"])

        opinions = add_scanned_opinions(cluster, plan, scan_case)
        queue_citation_finding([opinion.pk for opinion in opinions], queue)

        # Saves the cluster changes above too
        store_scan_xml(cluster, scan_case, update_fields)


def add_new_case(scan_case: ScanCase, queue: str | None) -> OpinionCluster:
    """Create the docket, cluster, citations and opinions of a scanned case.

    Args:
        scan_case: The parsed scanned opinion.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.

    Returns:
        The new cluster.
    """
    with transaction.atomic():
        docket = update_or_create_docket(
            scan_case.case_name,
            scan_case.case_name_short,
            scan_case.court,
            scan_case.docket_number,
            Docket.SCANNING_PROJECT,
            from_harvard=False,
            case_name_full=scan_case.case_name_full,
        )
        if not docket.pk:
            # Only set on new dockets: a reused RECAP docket can be waiting
            # for its upload
            docket.ia_needs_upload = False
        # A federal appellate docket number like "20-35453" identifies the
        # case, even when the docket has another caption, e.g. after a
        # public official is substituted
        number_identifies_case = bool(
            docket.docket_number_core
            and scan_case.court.jurisdiction == Court.FEDERAL_APPELLATE
        )
        if (
            docket.pk
            and not number_identifies_case
            and case_names_are_too_different(
                docket.case_name, scan_case.case_name
            )
        ):
            # Old reporters reuse short docket numbers like "No. 12", so a
            # docket found by number alone can be an unrelated case
            logger.info(
                "Docket %s has the docket number of %s but is a different "
                "case. Creating a new docket.",
                docket.pk,
                scan_case.citation.corrected_citation(),
            )
            docket = Docket(
                case_name=scan_case.case_name,
                case_name_short=scan_case.case_name_short,
                case_name_full=scan_case.case_name_full,
                source=Docket.SCANNING_PROJECT,
                docket_number=scan_case.docket_number,
                docket_number_raw=scan_case.docket_number,
                court=scan_case.court,
                date_argued=scan_case.date_argued,
                ia_needs_upload=False,
            )
        elif docket.pk:
            logger.info("Using existing docket %s", docket.pk)
            # Keep the date of a docket from another source, like a merge
            fill_date_argued(docket, scan_case)
        else:
            docket.date_argued = scan_case.date_argued
        # An existing RECAP docket is percolated on update, and search alerts
        # for an old case would only be noise
        docket.skip_percolator_request = True
        docket.save()

        cluster = OpinionCluster(
            docket=docket,
            case_name=scan_case.case_name,
            case_name_short=scan_case.case_name_short,
            case_name_full=scan_case.case_name_full,
            precedential_status=scan_case.precedential_status,
            source=ClusterSources.SCANNING_PROJECT,
            date_filed=scan_case.date_filed,
            date_filed_is_approximate=scan_case.date_filed_is_approximate,
            judges=scan_case.judges,
            **scan_case.cluster_fields,
        )
        cluster.save()
        add_citations_to_cluster(scan_case.citations, cluster.id)
        opinions = [make_opinion(op, cluster.id) for op in scan_case.opinions]
        link_judges(cluster, opinions)
        # The opinion page only shows the opinions of a cluster with several
        # of them that have an ordering key
        for ordering_key, opinion in enumerate(opinions, start=1):
            opinion.ordering_key = ordering_key
            opinion.save()
            add_opinion_content(opinion, scan_case)
        store_scan_xml(cluster, scan_case, update_fields=[])
        queue_citation_finding([opinion.pk for opinion in opinions], queue)
    return cluster


def read_stored_scan_xml(cluster: OpinionCluster) -> str:
    """Read the scan XML stored for a cluster.

    Args:
        cluster: A cluster imported from a scan.

    Returns:
        The stored XML, or an empty string if the file is missing.
    """
    if not cluster.filepath_xml_scan:
        return ""
    try:
        with cluster.filepath_xml_scan.open("rb") as f:
            return f.read().decode("utf-8")
    except FileNotFoundError:
        return ""


def get_overwrite_changes(
    cluster: OpinionCluster, scanned: list[Opinion], scan_case: ScanCase
) -> tuple[list[tuple[Opinion, str]], str | None] | None:
    """Get what changed in a scan imported before, to overwrite it.

    The new XML's opinions are paired with the cluster's scanned opinions
    by order, since it is the same scanned opinion of the portal. The head
    matter is only compared when the cluster's came from a scan, since a
    merged cluster can keep the head matter of another source, like
    Harvard's. An empty one counts as the scan's, since an import fills it
    when the scan has head matter, so a correction can add or remove it.

    Args:
        cluster: The cluster the scan was imported into.
        scanned: The cluster's scanned opinions, in order.
        scan_case: The parsed scanned opinion.

    Returns:
        The (opinion, new XML) pairs whose XML changed, and the new head
        matter, which is empty when the correction removed it, or None if
        it's unchanged or not the scan's. None instead of both if the number
        of opinions changed, which needs a review.
    """
    new_xmls = [str(op) for op in scan_case.opinions]
    if len(scanned) != len(new_xmls):
        return None
    changed = [
        (opinion, xml)
        for opinion, xml in zip(scanned, new_xmls, strict=True)
        if opinion.xml_scan != xml
    ]
    headmatter: str | None = scan_case.cluster_fields.get("headmatter", "")
    current = cluster.headmatter
    if (current and not current.startswith("<headmatter>")) or (
        current == headmatter
    ):
        headmatter = None
    return changed, headmatter


# The cluster fields that an import takes from the scan, besides the head
# matter, which `get_overwrite_changes` compares
CLUSTER_SCAN_FIELDS = (
    "case_name",
    "case_name_short",
    "case_name_full",
    "date_filed",
    "date_filed_is_approximate",
    "judges",
    "precedential_status",
    *SHORT_FIELDS.values(),
    *LONG_FIELDS.values(),
)
# The docket fields that an import takes from the scan
DOCKET_SCAN_FIELDS = (
    "case_name",
    "case_name_short",
    "case_name_full",
    "docket_number",
    "court",
)
# The cluster fields that `merge_into_cluster` can fill, so the only ones a
# correction can reach in a cluster of another source: the others hold that
# source's values, even when they agree with the scan's
MERGED_CLUSTER_SCAN_FIELDS = {
    "judges",
    *SHORT_FIELDS.values(),
    *LONG_FIELDS.values(),
}
# The fields that `find_existing_cluster` compares, so a correction of one
# means that a cluster the scan was merged into may be another case
MATCHING_FIELDS = {"case_name", "docket_number", "court"}
# How far from a scan's date `find_existing_cluster` matches a cluster,
# unless the scan only prints a year
MATCHING_DATE_MARGIN = timedelta(days=31)


def get_scan_values(scan_case: ScanCase) -> dict[str, Any]:
    """Get the values that an import takes from a scan for its case.

    Args:
        scan_case: The parsed scanned opinion.

    Returns:
        The values by field name, those of CLUSTER_SCAN_FIELDS and
        DOCKET_SCAN_FIELDS. An empty head matter field is an empty string.
    """
    head_matter_fields = {*SHORT_FIELDS.values(), *LONG_FIELDS.values()}
    return {
        name: scan_case.cluster_fields.get(name, "")
        if name in head_matter_fields
        else getattr(scan_case, name)
        for name in (*CLUSTER_SCAN_FIELDS, *DOCKET_SCAN_FIELDS)
    }


def get_metadata_changes(
    stored_xml: str,
    scan_case: ScanCase,
    court_id: str | None,
    cluster_id: int,
) -> dict[str, tuple[Any, Any]] | None:
    """Get the case fields that a correction changed in a scan imported before.

    Both the stored XML and the new one are parsed with the current parser,
    and only the fields whose values differ are returned.

    Args:
        stored_xml: The XML stored at the scan's last import, or an empty
            string if the file is missing.
        scan_case: The parsed new XML.
        court_id: The CL court id that the new XML was parsed with, or None
            if its court was looked up in the XML.
        cluster_id: The id of the cluster the scan was imported into, used
            for logging.

    Returns:
        The changed fields and their (old, new) values, by name (see
        `get_scan_values`), or None if the stored XML is missing or can't
        be parsed anymore, so nothing can be compared.
    """
    if not stored_xml:
        return None
    stored = parse_scan_xml(
        stored_xml, f"the stored XML of cluster {cluster_id}", court_id
    )
    if stored is None:
        return None
    old, new = get_scan_values(stored), get_scan_values(scan_case)
    return {
        name: (old[name], value)
        for name, value in new.items()
        if old[name] != value
    }


def get_matching_changes(
    metadata: dict[str, tuple[Any, Any]], scan_case: ScanCase
) -> list[str]:
    """Get the corrected fields that make a merged cluster another case.

    The fields of MATCHING_FIELDS, and a date that moved by more than the
    matching's margin. The move is measured from the scan's old date, not
    the cluster's: a merge by citation can join a cluster whose date was
    already farther away, which a small correction doesn't make worse.

    Args:
        metadata: The changed fields and their (old, new) values (see
            `get_metadata_changes`).
        scan_case: The parsed new XML.

    Returns:
        The names of those fields.
    """
    fields = sorted(MATCHING_FIELDS & metadata.keys())
    if "date_filed" in metadata:
        margin = (
            YEAR_DATE_MARGIN
            if scan_case.date_filed_margin == YEAR_DATE_MARGIN
            else MATCHING_DATE_MARGIN
        )
        old, new = metadata["date_filed"]
        if abs(new - old) > margin:
            fields.append("date_filed")
    return fields


def get_corrections(
    record: OpinionCluster | Docket,
    fields: Collection[str],
    metadata: dict[str, tuple[Any, Any]],
    scan_case: ScanCase,
    merged: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split the corrected fields of a cluster or docket into kept and changed.

    A field only changes when it still holds the scan's old value or is
    empty, so it keeps an edit made in CourtListener, or a value that the
    parser of the import read differently. A merged cluster's text is never
    cleared either, since its value may be another source's that equals the
    scan's. The approximation flag of the date only changes with a date of
    the scan.

    Args:
        record: The cluster the scan was imported into, or its docket.
        fields: The fields of the record that a correction can reach.
        metadata: The changed fields and their (old, new) values (see
            `get_metadata_changes`).
        scan_case: The parsed new XML.
        merged: Whether the scan was merged into a cluster of another source.

    Returns:
        The new values of the fields to save, and the current values of
        the fields kept, by name.
    """
    old_date = metadata.get("date_filed", (scan_case.date_filed,))[0]
    changes, kept = {}, {}
    for name, (old, new) in metadata.items():
        if name not in fields:
            continue
        current = getattr(record, name)
        if (
            (current and current != old)
            or (merged and current and new == "")
            or (
                name == "date_filed_is_approximate"
                and getattr(record, "date_filed", None) != old_date
            )
        ):
            kept[name] = current
            continue
        changes[name] = new
    return changes, kept


def scan_owns_docket(cluster: OpinionCluster) -> bool:
    """Whether the docket of a scan's cluster holds only that scan's case.

    An import can put a new cluster in an existing docket with its docket
    number, which then holds other cases or the data of other sources, so
    a correction must not change it.

    Args:
        cluster: The cluster the scan was imported into.

    Returns:
        True if the docket came only from this scan.
    """
    docket = cluster.docket
    return (
        docket.source == Docket.SCANNING_PROJECT
        and not docket.clusters.exclude(pk=cluster.pk).exists()
    )


def update_docket_from_scan(docket: Docket, changes: dict[str, Any]) -> None:
    """Save the corrected scan values of a docket that only the scan made.

    Args:
        docket: The docket of the scan's cluster (see `scan_owns_docket`).
        changes: The changed docket fields and their new values.
    """
    update_fields = ["date_modified"]
    for name, value in changes.items():
        setattr(docket, name, value)
        update_fields.append(name)
    if "docket_number" in changes:
        docket.docket_number_raw = changes["docket_number"]
        update_fields.append("docket_number_raw")
    if "docket_number" in changes or "court" in changes:
        # The docket's save only derives the core of a docket without one,
        # and the core depends on the court too
        docket.docket_number_core = ""
    # Search alerts for an old case would only be noise
    docket.skip_percolator_request = True
    docket.save(update_fields=update_fields)


# The opinion fields that `make_opinion` takes from the `<opinion>` element,
# which an overwrite doesn't update
BYLINE_FIELDS = ("type", "author_str", "per_curiam")


def get_byline_changes(
    old_xml: str, new_xml: str, cluster_id: int
) -> list[str]:
    """Get the byline fields that a corrected `<opinion>` derives differently.

    The fields are derived from both XMLs, not read from the opinion, since a
    merge can keep the author of the court's version.

    Args:
        old_xml: The opinion's stored `<opinion>` XML.
        new_xml: Its corrected `<opinion>` XML.
        cluster_id: The id of the opinion's cluster.

    Returns:
        The names of the fields in BYLINE_FIELDS that differ.
    """
    derived = []
    for xml in (old_xml, new_xml):
        if (
            op := BeautifulSoup(xml, "lxml-xml").select_one("opinion")
        ) is None:
            return []
        derived.append(make_opinion(op, cluster_id))
    old, new = derived
    return [
        name
        for name in BYLINE_FIELDS
        if getattr(old, name) != getattr(new, name)
    ]


def replace_opinion_content(
    opinion: Opinion, xml: str, scan_case: ScanCase, finding_citations: bool
) -> None:
    """Store the corrected XML of a scanned opinion as its main version.

    The previous contents are kept as older versions, so the corrections
    can be followed. The opinion and its previous main content get a new
    `date_modified`.

    Args:
        opinion: The saved scanned opinion.
        xml: Its new `<opinion>` XML.
        scan_case: The parsed scanned opinion.
        finding_citations: Whether a citation-finding task is queued for
            the opinion, which rebuilds `html_with_citations` from the new
            XML. When it isn't, that field is cleared, since the opinion
            page shows it instead of the XML and it has the old text. It
            also makes the opinion one that `find_citations` picks up with
            --no-html-with-citations and --modified-after.
    """
    opinion.xml_scan = xml
    # The citation-finding task saves the opinion again, but it runs after
    # the commit and may fail, so the date doesn't wait for it
    update_fields = ["xml_scan", "date_modified"]
    if not finding_citations:
        opinion.html_with_citations = ""
        update_fields.append("html_with_citations")
    opinion.save(update_fields=update_fields)
    opinion.contents.filter(is_main_version=True).update(
        is_main_version=False, date_modified=timezone.now()
    )
    add_opinion_content(opinion, scan_case)


def overwrite_scan(
    cluster: OpinionCluster,
    scan_case: ScanCase,
    file_path: str,
    queue: str | None,
    dry_run: bool = False,
    court_id: str | None = None,
) -> bool:
    """Overwrite a scan imported before with its new XML.

    For a portal schema change or a correction upstream, like a missed
    footnote or a case name: the opinions' XML and contents, and the head
    matter when it came from the scan or is empty, are replaced, the case
    fields that the correction changed are updated when they still hold the
    scan's old value or are empty (see `get_corrections`), the XML is stored
    as a new numbered file next to the previous ones (see `store_scan_xml`),
    and the citations are found again. Nothing is written when the XML
    didn't change.

    Skipped for review, with nothing written, when the number of opinions
    changed, or when a field that the matching compared changed in a
    cluster the scan was merged into (see `get_matching_changes`), since
    the scan may be in another case.

    Caveats: a cluster the scan was merged into only takes the fields that
    the merge could fill (MERGED_CLUSTER_SCAN_FIELDS). The docket's fields
    are only updated when the scan made the docket alone (see
    `scan_owns_docket`). A kept value of a scan's own case, and a changed
    byline, opinion type or citation, are only logged for review.

    Args:
        cluster: The cluster the scan was imported into.
        scan_case: The parsed scanned opinion.
        file_path: The local path or the S3 key of the XML, used for
            logging.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        dry_run: Only log what would be overwritten.
        court_id: The CL court id that the XML was parsed with, or None if
            its court was looked up in the XML.

    Returns:
        Whether the scan was overwritten, or would be on a dry run.
    """
    citation = scan_case.citation.corrected_citation()
    scanned = list(
        cluster.sub_opinions.filter(main_version__isnull=True)
        .exclude(xml_scan="")
        .order_by("ordering_key", "pk")
    )
    if (changes := get_overwrite_changes(cluster, scanned, scan_case)) is None:
        logger.warning(
            "Not overwriting %s (%s): cluster %s has %s scanned opinions "
            "and the scan has %s. Skipping it for review: %s%s",
            file_path,
            citation,
            cluster.pk,
            len(scanned),
            len(scan_case.opinions),
            BASE_URL,
            cluster.get_absolute_url(),
        )
        return False
    changed, headmatter = changes
    stored_xml = read_stored_scan_xml(cluster)
    if not changed and headmatter is None and stored_xml == scan_case.xml:
        logger.info(
            "Skipping %s (%s), unchanged since its import in cluster %s",
            file_path,
            citation,
            cluster.pk,
        )
        return False
    metadata = get_metadata_changes(
        stored_xml, scan_case, court_id, cluster.pk
    )
    if metadata is None:
        logger.warning(
            "Can't compare %s (%s) with the XML stored in cluster %s, so its "
            "case fields aren't updated. Review them: %s%s",
            file_path,
            citation,
            cluster.pk,
            BASE_URL,
            cluster.get_absolute_url(),
        )
        metadata = {}
    merged = cluster.source != ClusterSources.SCANNING_PROJECT
    if merged and (matched := get_matching_changes(metadata, scan_case)):
        logger.warning(
            "Not overwriting %s (%s): its %s changed, so cluster %s, which "
            "it was merged into, may be another case. Skipping it for "
            "review: %s%s",
            file_path,
            citation,
            " and ".join(matched),
            cluster.pk,
            BASE_URL,
            cluster.get_absolute_url(),
        )
        return False
    cluster_changes, cluster_kept = get_corrections(
        cluster,
        MERGED_CLUSTER_SCAN_FIELDS if merged else CLUSTER_SCAN_FIELDS,
        metadata,
        scan_case,
        merged,
    )
    if cluster_kept:
        # In a merged cluster, keeping the other source's values is expected
        (logger.debug if merged else logger.warning)(
            "The %s of %s (%s) changed, but cluster %s holds another value, "
            "so an overwrite keeps it. Review it: %s%s",
            ", ".join(sorted(cluster_kept)),
            file_path,
            citation,
            cluster.pk,
            BASE_URL,
            cluster.get_absolute_url(),
        )
    docket_changes: dict[str, Any] = {}
    if docket_fields := sorted(metadata.keys() & DOCKET_SCAN_FIELDS):
        if not scan_owns_docket(cluster):
            logger.warning(
                "The %s of %s (%s) changed, but docket %s has other cases or "
                "sources, so an overwrite doesn't update it. Review it: %s%s",
                ", ".join(docket_fields),
                file_path,
                citation,
                cluster.docket_id,
                BASE_URL,
                cluster.docket.get_absolute_url(),
            )
        else:
            docket_changes, docket_kept = get_corrections(
                cluster.docket, docket_fields, metadata, scan_case, merged
            )
            if docket_kept:
                logger.warning(
                    "The %s of %s (%s) changed, but docket %s holds another "
                    "value, so an overwrite keeps it. Review it: %s%s",
                    ", ".join(sorted(docket_kept)),
                    file_path,
                    citation,
                    cluster.docket_id,
                    BASE_URL,
                    cluster.docket.get_absolute_url(),
                )
    count = len(changed)
    parts = [f"{count} opinion{'s' if count != 1 else ''}"] if changed else []
    if headmatter is not None:
        parts.append("the head matter")
    if fields := sorted(cluster_changes.keys() | docket_changes.keys()):
        parts.append(f"the {', '.join(fields)}")
    # Other parts of the XML, like a citation's page, only change the file
    summary = " and ".join(parts) or "the stored XML"
    for opinion, xml in changed:
        if fields := get_byline_changes(opinion.xml_scan, xml, cluster.pk):
            logger.warning(
                "The %s of opinion %s changed in %s (%s), but an overwrite "
                "doesn't update them. Review them: %s%s",
                ", ".join(fields),
                opinion.pk,
                file_path,
                citation,
                BASE_URL,
                cluster.get_absolute_url(),
            )
    if dry_run:
        logger.info(
            "Dry run: would overwrite %s of %s (%s) in cluster %s: %s%s",
            summary,
            file_path,
            citation,
            cluster.pk,
            BASE_URL,
            cluster.get_absolute_url(),
        )
        return True
    logger.info(
        "Overwriting %s of %s (%s) in cluster %s: %s%s",
        summary,
        file_path,
        citation,
        cluster.pk,
        BASE_URL,
        cluster.get_absolute_url(),
    )
    with transaction.atomic():
        for opinion, xml in changed:
            replace_opinion_content(
                opinion, xml, scan_case, finding_citations=queue is not None
            )
        # The stored XML always changes, so date_modified is always saved
        update_fields = ["date_modified"]
        if headmatter is not None:
            cluster.headmatter = headmatter
            update_fields.append("headmatter")
        for name, value in cluster_changes.items():
            setattr(cluster, name, value)
            update_fields.append(name)
        if docket_changes:
            update_docket_from_scan(cluster.docket, docket_changes)
        store_scan_xml(cluster, scan_case, update_fields)
        if changed:
            queue_citation_finding(
                [opinion.pk for opinion, _ in changed], queue
            )
    return True


def scan_lock_keys(scan_case: ScanCase) -> list[str]:
    """Get the lock keys of a scanned opinion's import.

    Imports running at the same time in several workers could each find no
    match and create the same case twice. Two files can be the same case
    when they share the scanned opinion, a citation or the court and docket
    number, so each of those is locked. A matched cluster is locked on its
    own before merging into it (see `import_scan_case`).

    Caveat: `find_existing_cluster` also matches by court and date, which
    isn't locked: the imports of a court would wait for each other, and
    the scans don't print a case twice. Two files of a case that share no
    citation or docket number, imported at once, are both added.

    Args:
        scan_case: The parsed scanned opinion.

    Returns:
        The keys, sorted so that every import acquires them in the same
        order and two imports can't deadlock.
    """
    keys = {f"scan_import:opinion:{scan_case.file_name_prefix}"}
    keys.update(f"scan_import:citation:{cite}" for cite in scan_case.citations)
    if docket_number := (
        make_docket_number_core(scan_case.docket_number)
        or scan_case.docket_number
    ):
        keys.add(f"scan_import:docket:{scan_case.court.pk}:{docket_number}")
    return sorted(keys)


def acquire_scan_import_locks(keys: list[str]) -> None:
    """Take the locks of a scan import, waiting for other imports to free them.

    They are Postgres advisory locks held until the transaction ends, so
    the next import of the same case sees this one's changes, and they're
    freed if the worker dies, since its connection closes.

    Caveat: call it inside `transaction.atomic()`.

    Args:
        keys: The lock keys, in the order to acquire them.
    """
    with connection.cursor() as cursor:
        for key in keys:
            # Advisory locks take a 64-bit integer, so use part of a hash
            lock_id = int.from_bytes(
                hashlib.sha1(key.encode()).digest()[:8], signed=True
            )
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def import_scanned_opinion(
    xml: str,
    file_path: str,
    court_id: str | None,
    queue: str | None,
    dry_run: bool = False,
    overwrite: bool = False,
    database: str = DEFAULT_DB_ALIAS,
) -> bool:
    """Import a scanning project final XML into CourtListener.

    Skips opinions already imported from the scanning project. Merges into
    a matching cluster from another source when one exists; otherwise
    creates a new docket, cluster, citations and opinions.

    Safe to run in several workers at once: the matching and saving wait
    for any other import of the same case (see `scan_lock_keys`).

    Args:
        xml: The XML content.
        file_path: The local path or the S3 key of the XML, used for
            logging.
        court_id: The CL court id, or None to look it up in the XML.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        dry_run: Only log whether the opinion would be skipped, merged or
            added, without writing to the database or uploading files.
        overwrite: Overwrite opinions already imported whose XML changed,
            instead of skipping them (see `overwrite_scan`).
        database: The database that the court and date matching reads (see
            `find_existing_cluster`). Everything else uses the default one.

    Returns:
        Whether the scan was added, merged or overwritten, or would be on
        a dry run. False when it was skipped.
    """
    logger.info("Processing %s", file_path)
    if not (scan_case := parse_scan_xml(xml, file_path, court_id)):
        return False
    if dry_run:
        return import_scan_case(
            scan_case, file_path, queue, True, overwrite, database, court_id
        )
    with transaction.atomic():
        acquire_scan_import_locks(scan_lock_keys(scan_case))
        return import_scan_case(
            scan_case, file_path, queue, False, overwrite, database, court_id
        )


def merge_scan_case(
    cluster: OpinionCluster,
    scan_case: ScanCase,
    file_path: str,
    queue: str | None,
    dry_run: bool,
) -> bool:
    """Merge a scanned opinion into the cluster it matched, if it can be.

    Skips a cluster that already has a scan XML, or whose opinions can't be
    paired with the scan's, logging a warning for review.

    Args:
        cluster: The matching cluster.
        scan_case: The parsed scanned opinion.
        file_path: The local path or the S3 key of the XML, used for
            logging.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        dry_run: Only log what would be done.

    Returns:
        Whether the scan was merged, or would be on a dry run.
    """
    citation = scan_case.citation.corrected_citation()
    if cluster.filepath_xml_scan:
        # Two scanned opinions matched the same cluster; needs review
        logger.warning(
            "%s (%s) matched cluster %s, which already has scan XML %s",
            file_path,
            citation,
            cluster.id,
            cluster.filepath_xml_scan.name,
        )
        return False
    if not (plan := plan_opinion_merge(cluster, scan_case)):
        # Skip it instead of merging only the cluster metadata, which
        # would be hard to clean up afterwards
        logger.warning(
            "%s (%s) matched cluster %s, but its opinions %s can't be "
            "paired with the scan's %s. Skipping it for review: %s%s",
            file_path,
            citation,
            cluster.id,
            describe_opinions(
                list(cluster.sub_opinions.filter(main_version__isnull=True))
            ),
            describe_opinions(
                [make_opinion(op, cluster.id) for op in scan_case.opinions]
            ),
            BASE_URL,
            cluster.get_absolute_url(),
        )
        return False
    if dry_run:
        logger.info(
            "Dry run: would merge %s (%s) into cluster %s (%s): %s%s",
            file_path,
            citation,
            cluster.id,
            plan.describe(),
            BASE_URL,
            cluster.get_absolute_url(),
        )
        return True
    logger.info(
        "Merging %s (%s) into cluster %s (%s): %s%s",
        file_path,
        citation,
        cluster.id,
        plan.describe(),
        BASE_URL,
        cluster.get_absolute_url(),
    )
    merge_into_cluster(cluster, plan, scan_case, queue)
    return True


def is_another_case_of_the_page(
    cluster: OpinionCluster, scan_case: ScanCase
) -> bool:
    """Check whether a matched cluster is another case printed on the page.

    Short orders share a page, and so a citation, which is what the
    matching finds first. The cluster is another case when it was imported
    from the same scan as a different opinion, and its docket number
    disagrees with the scan's. Tables of orders print no docket number, so
    without one on either side the names decide: it is another case when
    they share no party, e.g. "People v. France" and "People v. Cochrane".
    A cluster of another scan isn't one, since the same case can be scanned
    twice; `import_scan_case` compares its docket number.

    Args:
        cluster: The cluster that the matching found, with its docket.
        scan_case: The parsed scanned opinion.

    Returns:
        Whether the scan is a different case that needs its own cluster.
    """
    if not cluster.filepath_xml_scan:
        return False
    stored = STORED_SCAN_NAME_RE.match(
        Path(cluster.filepath_xml_scan.name).name
    )
    if not stored or stored.group(1).split("-")[0] != scan_case.scan_id:
        return False
    cluster_docket_number = cluster.docket.docket_number
    if scan_case.docket_number and cluster_docket_number:
        return docket_numbers_disagree(
            scan_case.docket_number,
            cluster_docket_number,
            scan_case.parsed_citations,
        )
    names = [
        winnow_case_name(name) - GENERIC_PARTY_WORDS
        for name in (scan_case.case_name, cluster.case_name)
    ]
    # A name with only generic words can't tell the cases apart
    return all(names) and names[0].isdisjoint(names[1])


def import_scan_case(
    scan_case: ScanCase,
    file_path: str,
    queue: str | None,
    dry_run: bool,
    overwrite: bool,
    database: str = DEFAULT_DB_ALIAS,
    court_id: str | None = None,
) -> bool:
    """Import a parsed scanned opinion; see `import_scanned_opinion`.

    Args:
        scan_case: The parsed scanned opinion.
        file_path: The local path or the S3 key of the XML, used for
            logging.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        dry_run: Only log what would be done.
        overwrite: Overwrite the opinion if it was imported already.
        database: The database that the court and date matching reads.
        court_id: The CL court id that the XML was parsed with, or None if
            its court was looked up in the XML.

    Returns:
        Whether the scan was added, merged or overwritten, or would be.
    """
    citation = scan_case.citation.corrected_citation()

    if cluster_id := find_imported_scan(scan_case):
        if overwrite:
            return overwrite_scan(
                OpinionCluster.objects.get(pk=cluster_id),
                scan_case,
                file_path,
                queue,
                dry_run,
                court_id,
            )
        logger.info(
            "Skipping %s (%s), already imported in cluster %s",
            file_path,
            citation,
            cluster_id,
        )
        return False

    # A page of short orders has several cases with the scan's citation, and
    # the matching can return any of them, so the ones already imported from
    # the scan are left out until it finds the scan's own case or nothing.
    # A cluster with another docket number is left out too: it's never
    # merged into, since a duplicate is easier to fix than a wrong merge.
    other_cases: set[int] = set()
    other_docket_numbers: list[int] = []
    while cluster := find_existing_cluster(scan_case, database, other_cases):
        if not dry_run:
            # Another import that shares no lock key with this one can match
            # the same cluster, so lock it and check its scan XML again. The
            # lock is held until `import_scanned_opinion` commits.
            acquire_scan_import_locks([f"scan_import:cluster:{cluster.pk}"])
            cluster.refresh_from_db(fields=["filepath_xml_scan"])
        if is_another_case_of_the_page(cluster, scan_case):
            logger.info(
                "%s (%s) shares its page with cluster %s, a different case. "
                "Looking for its own.",
                file_path,
                citation,
                cluster.pk,
            )
        elif docket_numbers_disagree(
            scan_case.docket_number,
            cluster.docket.docket_number,
            scan_case.parsed_citations,
        ):
            logger.info(
                "%s (%s) matched cluster %s, but its docket number %s "
                "disagrees with the cluster's %s. Looking for its own.",
                file_path,
                citation,
                cluster.pk,
                scan_case.docket_number,
                cluster.docket.docket_number,
            )
            other_docket_numbers.append(cluster.pk)
        else:
            return merge_scan_case(
                cluster, scan_case, file_path, queue, dry_run
            )
        other_cases.add(cluster.pk)

    if dry_run:
        logger.info(
            "Dry run: would add %s (%s) as a new cluster",
            scan_case.case_name,
            citation,
        )
        return True
    cluster = add_new_case(scan_case, queue)
    logger.info(
        "Added %s (%s) as cluster %s: %s%s",
        scan_case.case_name,
        citation,
        cluster.id,
        BASE_URL,
        cluster.get_absolute_url(),
    )
    if other_docket_numbers:
        # They may be the same case with a misprinted number; needs review
        logger.error(
            "%s (%s) was added as cluster %s, since its docket number %s "
            "disagrees with the clusters it matched: %s. Check whether "
            "they are duplicates.",
            file_path,
            citation,
            cluster.id,
            scan_case.docket_number,
            ", ".join(map(str, other_docket_numbers)),
        )
    return True


def import_xml_file(
    read: Callable[[str], str],
    file_path: str,
    court_id: str | None,
    queue: str | None,
    dry_run: bool = False,
    overwrite: bool = False,
    database: str = DEFAULT_DB_ALIAS,
) -> bool:
    """Read and import a final XML file, logging any failure.

    A failure is logged instead of raised, so one bad file doesn't stop a
    volume import. The database connections broken by the failure are
    closed, so the next file reconnects instead of failing too. A file that
    fails on the database is tried once more, since a deadlock, a dropped
    connection or a query the replica cancelled usually works the second
    time.

    Args:
        read: Reads the XML of `file_path`.
        file_path: The local path or the S3 key of the XML.
        court_id: The CL court id, or None to look it up in the XML.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        dry_run: Only log what would be done.
        overwrite: Overwrite the opinion if it was imported already.
        database: The database that the court and date matching reads.

    Returns:
        Whether the scan was added, merged or overwritten, or would be on
        a dry run. False when it was skipped or failed.
    """
    for attempt in (1, 2):
        try:
            return import_scanned_opinion(
                read(file_path),
                file_path,
                court_id,
                queue,
                dry_run,
                overwrite,
                database,
            )
        except Exception as error:
            retrying = attempt == 1 and isinstance(
                error, (OperationalError, InterfaceError)
            )
            if retrying:
                logger.warning("Retrying %s after %r", file_path, error)
            else:
                logger.exception("Failed to import %s", file_path)
            # A command keeps its connections for the whole run, so a
            # dropped one would fail every file left. Closing it makes the
            # next query reconnect. The replica has its own connection.
            for used in connections.all(initialized_only=True):
                if used.connection is not None and not used.is_usable():
                    used.close()
            if not retrying:
                break
    return False


def import_s3_xml_file(
    key: str,
    court_id: str | None,
    queue: str | None,
    overwrite: bool,
    database: str = DEFAULT_DB_ALIAS,
) -> bool:
    """Read and import a final XML file from the scanning portal's bucket.

    Used by the import task; see `import_xml_file`.

    Args:
        key: The S3 key of the file.
        court_id: The CL court id, or None to look it up in the XML.
        queue: The Celery queue of the citation-finding task, or None to
            leave citation finding to the `find_citations` command.
        overwrite: Overwrite the opinion if it was imported already.
        database: The database that the court and date matching reads.

    Returns:
        Whether the scan was added, merged or overwritten.
    """
    return import_xml_file(
        partial(read_s3_xml, ScanningFinalXmlStorage()),
        key,
        court_id,
        queue,
        overwrite=overwrite,
        database=database,
    )


class Command(VerboseCommand):
    """Import scanning project final XML files into CourtListener."""

    help = (
        "Import opinions from the scanning project final XML files, merging "
        "them into existing clusters when possible."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the command arguments.

        Args:
            parser: The command parser.
        """
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument(
            "--path",
            type=str,
            help="An XML file, or a directory searched recursively for XML "
            "files.",
        )
        source.add_argument(
            "--scan-id",
            nargs="+",
            type=str,
            help="Import the XML files of these scans from the scanning "
            "portal's bucket.",
        )
        source.add_argument(
            "--all",
            action="store_true",
            help="Import every XML file in the scanning portal's bucket.",
        )
        parser.add_argument(
            "--opinion-id",
            type=str,
            help="Import a single opinion of the scan given in --scan-id.",
        )
        parser.add_argument(
            "--court-id",
            type=str,
            help="The CL court id. If not given, it is looked up from the "
            "court element of each XML.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log what would be skipped, merged or added without "
            "changing anything.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Overwrite the opinions already imported whose XML changed, "
            "e.g. after a schema change or a correction in the portal, "
            "instead of skipping them, with the case fields that changed. "
            "A merged case whose case name, docket number, court or date "
            "changed enough to break its match is skipped for review.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Stop after this many files. A bucket import counts the "
            "files it queues, and logs the last one: pass it to "
            "--start-after to continue with the next files. A dry run or a "
            "--path import counts the files it would add, merge or "
            "overwrite.",
        )
        parser.add_argument(
            "--start-after",
            type=str,
            help="Leave out the files up to this one, in the order they're "
            "queued, e.g. export/3593/12.xml. Files already imported are "
            "left out anyway unless --overwrite is given, so a run without "
            "it only queues again the files that were skipped or failed.",
        )
        parser.add_argument(
            "--queue",
            type=str,
            default=DEFAULT_QUEUE,
            help="The Celery queue of the import tasks, one per file, and "
            "of the citation-finding tasks they queue.",
        )
        parser.add_argument(
            "--throttle-min-items",
            type=int,
            default=20,
            help="Wait before queueing the next file while the Celery "
            "queues have more than this many tasks, which controls how fast "
            "the workers import. The queues are first measured after twice "
            "this many files.",
        )
        parser.add_argument(
            "--skip-citation-finding",
            action="store_true",
            help="Don't queue a citation-finding task for each imported "
            "file, which is much slower than the import itself. The "
            "opinions are shown from their scan XML, without linked "
            "citations, until the find_citations command is run over them, "
            "e.g. with --no-html-with-citations and --modified-after.",
        )
        parser.add_argument(
            "--use-replica",
            action="store_true",
            help="Read the scanning replica database to list the files "
            "already imported, and to match each file with the clusters of "
            "its court filed near its date, which reads their text. "
            "Everything else, and every write, uses the default database. A "
            "case can be added twice while the replica is behind, if it was "
            "imported moments before from the scan of another reporter.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Import the XML files of the given path or scans.

        A bucket import queues one Celery task per file, so the workers
        import them in parallel. A --path import and a dry run run in this
        process, one file at a time, since the workers can't read local
        files and a dry run is read in its log.
        """
        super().handle(*args, **options)
        scan_ids, opinion_id = options["scan_id"], options["opinion_id"]
        if opinion_id and (not scan_ids or len(scan_ids) != 1):
            raise CommandError("--opinion-id needs a single --scan-id.")
        if (limit := options["limit"]) is not None and limit < 1:
            raise CommandError("--limit must be at least 1.")
        if options["throttle_min_items"] < 1:
            raise CommandError("--throttle-min-items must be at least 1.")
        database = DEFAULT_DB_ALIAS
        if options["use_replica"]:
            if REPLICA_DB_ALIAS not in settings.DATABASES:
                raise CommandError(
                    "--use-replica needs the scanning replica database, "
                    "which isn't set up here."
                )
            database = REPLICA_DB_ALIAS

        court_id, overwrite = options["court_id"], options["overwrite"]
        dry_run, queue = options["dry_run"], options["queue"]
        in_process = bool(options["path"]) or dry_run
        citation_queue = queue
        if options["skip_citation_finding"]:
            citation_queue = None
            if not dry_run:
                logger.warning(
                    "The imported opinions won't have html_with_citations. "
                    "Run find_citations over them afterwards."
                )
        if options["path"]:
            file_paths = xml_file_paths(options["path"])
            read = read_local_xml
        else:
            storage = ScanningFinalXmlStorage()
            file_paths = s3_xml_keys(storage, scan_ids, opinion_id)
            read = partial(read_s3_xml, storage)
            if not in_process:
                file_paths = interleave_scans(file_paths)
        if start_after := options["start_after"]:
            try:
                file_paths = file_paths[file_paths.index(start_after) + 1 :]
            except ValueError:
                raise CommandError(
                    f"--start-after {start_after} isn't one of the files "
                    "to import."
                ) from None
        if not options["path"] and not overwrite:
            imported_scans = imported_scan_opinions(database)
            file_count = len(file_paths)
            file_paths = [
                key
                for key in file_paths
                if s3_key_scan_opinion(key) not in imported_scans
            ]
            logger.info(
                "Leaving out %s XML files already imported",
                file_count - len(file_paths),
            )
        logger.info("Found %s XML files to import", len(file_paths))

        throttles = []
        if not dry_run:
            # The imports also send search index tasks to the ETL queue, so
            # watch it too
            throttles = [
                CeleryThrottle(
                    min_items=options["throttle_min_items"], queue_name=name
                )
                for name in dict.fromkeys(
                    [queue, settings.CELERY_ETL_TASK_QUEUE]
                )
            ]
        count = 0
        last_queued = None
        for file_path in file_paths:
            if limit is not None and count >= limit:
                logger.info("Stopping after %s files, the --limit", limit)
                break
            if in_process:
                if not import_xml_file(
                    read,
                    file_path,
                    court_id,
                    citation_queue,
                    dry_run,
                    overwrite,
                    database,
                ):
                    continue
            else:
                import_scanned_opinion_file.apply_async(
                    args=(
                        file_path,
                        court_id,
                        citation_queue,
                        overwrite,
                        database,
                    ),
                    queue=queue,
                )
                last_queued = file_path
            count += 1
            if not in_process and count % 1000 == 0:
                logger.info(
                    "Queued %s of %s files, up to %s",
                    count,
                    len(file_paths),
                    file_path,
                )
            for throttle in throttles:
                throttle.maybe_wait()
        if not in_process:
            logger.info("Queued %s files, up to %s", count, last_queued)
