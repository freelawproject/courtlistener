"""Import the downloaded Harvard Caselaw Access Project corpus."""

import difflib
import itertools
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict, cast
lazy from collections.abc import Collection

import requests
from bs4 import BeautifulSoup
from courts_db import find_court
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.utils import OperationalError
from eyecite.find import get_citations
from eyecite.models import FullCaseCitation
from eyecite.tokenizers import HyperscanTokenizer
from juriscraper.lib.diff_tools import normalize_phrase
from juriscraper.lib.string_utils import CaseNameTweaker, harmonize, titlecase

from cl.corpus_importer.utils import (
    add_citations_to_cluster,
    clean_body_content,
    match_based_text,
)
from cl.lib.argparse_types import _argparse_volumes
from cl.lib.command_utils import VerboseCommand
from cl.lib.string_utils import trunc
from cl.lib.utils import glob_files, human_sort
from cl.people_db.lookup_utils import extract_judge_last_name
from cl.scrapers.utils import update_or_create_docket
from cl.search.cluster_sources import ClusterSources
from cl.search.models import Court, Docket, Opinion, OpinionCluster

logger = logging.getLogger(__name__)

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")

cnt = CaseNameTweaker()


def validate_dt(date_str: str) -> tuple[date | None, bool]:
    """Check if the date string is only year-month or year.

    If partial date string, make date string the first of the month and mark
    the date as an estimate.

    If unable to validate date return an empty string, True tuple.

    Args:
        date_str: a date string we receive from the harvard corpus

    Returns:
        Tuple of date obj or date obj estimate
        and boolean indicating estimated date or actual date.
    """
    date_obj, date_approx = None, False
    add_ons = ["", "-15", "-07-01"]
    for add_on in add_ons:
        try:
            date_obj = datetime.strptime(date_str + add_on, "%Y-%m-%d").date()
            break
        except ValueError as msg:
            date_approx = True
            # We discovered that dates like 1913-02-29 killed this method.
            # In this instance, revert back one day and continue
            if (
                str(msg) == "day is out of range for month"
                and "02-29" in date_str
            ):
                date_str = date_str.replace("29", "28")
                date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
                break
    return date_obj, date_approx


def _make_glob_from_args(
    reporter: str | None,
    volumes: range | None,
    page: str | None,
) -> list[str]:
    """Make list of glob patterns relative to the Harvard corpus directory.

    Args:
        reporter: The reporter to filter if any
        volumes: The volumes of the reporter to filter to, if any
        page: The page to filter to, if any

    Returns:
        A list of glob patterns
    """
    if reporter and volumes and page:
        return [f"law.free.cap.{reporter}.{volumes[0]}/{page}.*.json"]
    if reporter and volumes:
        return [
            f"law.free.cap.{reporter}.{volume}/*.json" for volume in volumes
        ]
    if reporter:
        reporter_key = ".".join(["law.free.cap", reporter])
        return [f"{reporter_key}.*/*.json"]
    return ["law.free.cap.*/*.json"]


def filepath_list(
    reporter: str,
    volumes: range | None,
    page: str | None,
) -> list[str]:
    """Given a reporter and volume, return a sorted list of files to process.

    Make a list of file paths accordingly:
     - If neither a reporter nor a volume are given, do all cases from all
       volumes of all reporters.
     - If a only reporter is given, do all cases in all volumes for that
       reporter.
     - If a reporter and volume are both given, only do cases from that volume
       of that reporter.

    Args:
        reporter: The reporter to filter to (optional)
        volumes: The volumes of the reporter to filter to (optional)
        page: The page of the reporter's volume to filter to (optional)

    Returns:
        A sorted list of file paths
    """
    files = []
    corpus_dir = Path(settings.MEDIA_ROOT) / "harvard_corpus"
    for glob_pattern in _make_glob_from_args(reporter, volumes, page):
        files.extend(
            str(path) for path in glob_files(corpus_dir, glob_pattern)
        )
    return human_sort(files, key=None)


def check_for_match(new_case: str, possibilities: list[str]) -> bool:
    """Check for matches based on case names.

    This code is a variation of get_closest_match_index used in juriscraper.
    It checks if the case name we are trying to add matches any duplicate
    citation cases already in the system.

    Args:
        new_case: The importing case name
        possibilities: The array of cases already in the
            system with the same citation

    Returns:
        Returns the match if any, otherwise returns None.
    """
    new_case = normalize_phrase(new_case)
    possibilities = [normalize_phrase(x) for x in possibilities]
    try:
        match = difflib.get_close_matches(
            new_case, possibilities, n=1, cutoff=0.7
        )[0]
        return True if match else False
    except IndexError:
        # No good matches.
        return False


def map_opinion_type(harvard_opinion_type: str) -> str:
    """Map Harvard opinion types to CL ones.

    Args:
        harvard_opinion_type: The type field of the Harvard opinion

    Returns:
        The type field from our schema
    """
    type_map: dict[str, str] = {
        "unanimous": Opinion.UNANIMOUS,
        "majority": Opinion.LEAD,
        "plurality": Opinion.PLURALITY,
        "concurrence": Opinion.CONCURRENCE,
        "concurring-in-part-and-dissenting-in-part": Opinion.CONCUR_IN_PART,
        "dissent": Opinion.DISSENT,
        "remittitur": Opinion.REMITTUR,
        "rehearing": Opinion.REHEARING,
        "on-the-merits": Opinion.ON_THE_MERITS,
        "on-motion-to-strike-cost-bill": Opinion.ON_MOTION_TO_STRIKE,
    }
    return type_map.get(harvard_opinion_type, Opinion.COMBINED)


def parse_extra_fields(soup, fields, long_field=False) -> dict:
    """Parse the remaining extra fields into long or short strings returned as dict.

    Args:
        soup: The bs4 representation of the case data xml
        fields: An array of strings names for fields to parse
        long_field: A boolean decides to parse the field into <p> or simple
            text.

    Returns:
        Returns dictionary of string values to be stored in opinion
    """
    data_set = {}
    for field in fields:
        elements = []
        # We look for the matching tag name or matching data-type attribute
        for elem in soup.find_all(
            lambda tag: (
                (tag.name == field and tag.get("data-type") is None)
                or tag.get("data-type") == field
            )
        ):
            [x.extract() for x in elem.find_all("page-number")]
            if long_field:
                elements.append(f"<p>{elem.text}</p>")
            else:
                elements.append(elem.text)

        if long_field:
            data_set[field] = " ".join(elements)
        else:
            data_set[field] = ", ".join(elements)

    return data_set


class OptionsType(TypedDict):
    """The command options used when parsing Harvard opinions."""

    reporter: str
    volumes: range | None
    page: str
    court_id: str | None
    location: str | None
    bankruptcy: bool


def get_fix_list() -> list[str]:
    """Download the fix list for harvard data.

    Returns:
        List of files to fix
    """
    data = requests.get(
        "https://raw.githubusercontent.com/freelawproject/opinionated/main/data/harvard/missing-files.json",
        timeout=10,
    ).json()
    return data["files"]


def merge_fixes(data: dict[str, Any], identifier: str) -> dict[str, Any]:
    """Merge fixes into the data.

    Args:
        data: The Harvard data
        identifier: The filepath of the data to fix.

    Returns:
        a dict with updated data
    """
    fix = requests.get(
        f"https://raw.githubusercontent.com/freelawproject/opinionated/main/data/harvard/{identifier}",
        timeout=10,
    ).json()
    data.update(fix)
    return data


def read_json(file_path: str, ia_download_url: str) -> Any | None:
    """Read JSON file and throw a warning if exceptions occur.

    Args:
        file_path: Filepath to JSON
        ia_download_url: URL of file

    Returns:
        JSON object if available
    """
    try:
        with Path(file_path).open() as f:
            data = json.load(f)
    except ValueError:
        logger.warning("Empty json: missing case at: %s", ia_download_url)
        return None
    except Exception as e:
        logger.warning("Unknown error %s for: %s", e, ia_download_url)
        return None
    return data


def parse_harvard_opinions(options: OptionsType) -> None:
    """Parse Harvard Opinions.

    Parse downloaded CaseLaw Corpus from internet archive and add them to our
    database.

    Optionally uses a reporter abbreviation to identify cases to download as
    used by IA.  (Ex. T.C. => tc)

    Optionally uses a volumes integer.

    If neither is provided, code will cycle through all downloaded files.

    Args:
        options: The command line options including (reporter,
            volume and court_id)
    """
    reporter = options["reporter"]
    volumes = options["volumes"]
    page = options["page"]
    court_id = options["court_id"]
    is_bankruptcy = options["bankruptcy"]

    if not reporter and volumes:
        logger.error("You provided volume(s) but no reporter. Exiting.")
        return

    filepaths = filepath_list(reporter, volumes, page)
    fix_list = get_fix_list()

    for file_path in filepaths:
        logger.info("Processing opinion at %s", file_path)

        ia_download_url = "/".join(
            ["https://archive.org/download", file_path.split("/", 9)[-1]]
        )

        oc = OpinionCluster.objects.filter(filepath_json_harvard=file_path)
        if len(oc) > 0:
            logger.info(
                "Skipping %s - already in system %s", oc[0].id, ia_download_url
            )
            continue

        data = read_json(file_path, ia_download_url)
        if not data:
            continue

        identifier = "/".join(file_path.rsplit("/", 2)[1:])
        if identifier in fix_list:
            logger.info("Fetching fixes and merging data at %s", file_path)
            data = merge_fixes(data, identifier)

        # Cleanup whitespace on citations
        clean_cite = re.sub(r"\s+", " ", data["citations"][0]["cite"])
        cites = get_citations(clean_cite, tokenizer=HYPERSCAN_TOKENIZER)
        cites = [cite for cite in cites if isinstance(cite, FullCaseCitation)]
        if not cites:
            logger.warning("No citation found for %s", clean_cite)
            continue

        case_name = harmonize(data["name_abbreviation"])
        case_name_short = cnt.make_case_name_short(case_name)
        case_name_full = harmonize(data["name"])

        citation = cites[0]

        # TODO: Generalize this to handle all court types somehow.
        if not options["court_id"]:
            # Sometimes the court string doesn't match just one court
            # This is used to alleviate certain circumstances.
            found_court = find_court(
                data["court"]["name"],
                bankruptcy=is_bankruptcy,
                location=options["location"],
            )
            if len(found_court) != 1:
                logger.warning(
                    "Court not found for %s at %s",
                    data["court"]["name"],
                    file_path,
                )
                continue
            court_id = found_court[0]

        if not Court.objects.filter(id=court_id).exists():
            logger.warning("Court not found in Courtlistener: %r", court_id)
            continue

        # Handle partial dates by adding -01 to YYYY-MM dates
        date_filed, is_approximate = validate_dt(data["decision_date"])
        if not date_filed:
            logger.warning(
                "No date found for %s at %s", data["decision_date"], file_path
            )
            continue
        case_body = data["casebody"]["data"]
        harvard_characters = clean_body_content(case_body, harvard_file=True)

        if not harvard_characters:
            # Unfortunately, some harvard cases have no opinions.
            # See: https://cite.case.law/pdf/1305086/Vinson%20v.%20Cox,%2099%20Fla.%201373%20(1930).pdf
            logger.warning("No opinion in Harvard XML at %s", file_path)
            continue

        previously_imported_case = find_previously_imported_cases(
            data,
            court_id,
            date_filed,
            harvard_characters,
            case_name_full,
            citation,
        )
        if previously_imported_case:
            # Simply add citations to our matched case for now. Later, we'll
            # upgrade this to do a full merge.

            with transaction.atomic():
                add_citations_to_cluster(
                    [c.get("cite") for c in data.get("citations", [])],
                    cluster_id=previously_imported_case.id,
                )
                logger.info(
                    "Adding citations for case at https://www.courtlistener.com/opinion/%s/%s",
                    previously_imported_case.id,
                    previously_imported_case.slug,
                )
                # Add the filepath to the harvard file for the associated opinion
                previously_imported_case.filepath_json_harvard = file_path
                previously_imported_case.save()
            continue

        logger.info("Adding case %s", case_name_full)
        add_new_case(
            data,
            case_body,
            case_name,
            case_name_full,
            case_name_short,
            date_filed,
            is_approximate,
            citation,
            court_id,
            file_path,
        )


def add_new_case(
    data: dict[str, Any],
    case_body: str,
    case_name: str,
    case_name_full: str,
    case_name_short: str,
    date_filed: date | None,
    is_approximate: bool,
    citation: FullCaseCitation,
    court_id: str | None,
    file_path: str,
) -> None:
    """Add new case to Courtlistener.com.

    Args:
        data: The Harvard data JSON object
        case_body: The Harvard Case body
        case_name: The case name
        case_name_full: The full case name
        case_name_short: The case name abbreviation
        date_filed: The date the case was filed
        is_approximate: Is the case date filed approximate
        citation: The citation we use in logging and first citation parsed
        court_id: The CL Court ID
        file_path: The path to the Harvard JSON
    """
    soup = BeautifulSoup(case_body, "lxml")

    # Some documents contain images in the HTML
    # Flag them for a later crawl by using the placeholder '[[Image]]'
    judge_list = [
        extract_judge_last_name(x.text)
        for x in soup.find_all(
            lambda tag: (
                (tag.name == "judges" and tag.get("data-type") is None)
                or tag.get("data-type") == "judges"
            )
        )
    ]
    author_list = [
        extract_judge_last_name(x.text)
        for x in soup.find_all(
            lambda tag: (
                (tag.name == "author" and tag.get("data-type") is None)
                or tag.get("data-type") == "author"
            )
        )
    ]
    # Flatten and dedupe list of judges
    judges = ", ".join(
        sorted(set(itertools.chain.from_iterable(judge_list + author_list)))
    )
    judges = titlecase(judges)
    docket_string = data["docket_number"].strip()

    short_fields = ["attorneys", "disposition", "otherdate", "seealso"]

    long_fields = [
        "syllabus",
        "summary",
        "history",
        "headnotes",
        "correction",
    ]

    short_data = parse_extra_fields(soup, short_fields, False)
    long_data = parse_extra_fields(soup, long_fields, True)

    with transaction.atomic():
        logger.info(
            "Adding docket for %s: %s",
            case_name,
            citation.corrected_citation(),
        )
        docket = update_or_create_docket(
            case_name,
            case_name_short,
            Court.objects.get(id=court_id),
            docket_string,
            Docket.HARVARD,
            from_harvard=True,
            case_name_full=case_name_full,
            ia_needs_upload=False,
        )
        try:
            with transaction.atomic():
                docket.save()
        except OperationalError as e:
            if "exceeds maximum" in str(e):
                # need to populate the docket number for tests to pass until we
                # activate the docket_number_raw cleaning flag
                docket.docket_number = (
                    "{}, See Corrections for full Docket Number".format(
                        trunc(docket_string, length=5000, ellipsis="...")
                    )
                )
                docket.docket_number_raw = data["docket_number"]
                docket.save()
                long_data["correction"] = (
                    f"{data['docket_number']} <br> {long_data['correction']}"
                )

        cluster = OpinionCluster(
            case_name=case_name,
            case_name_short=case_name_short,
            case_name_full=case_name_full,
            precedential_status="Published",
            docket_id=docket.id,
            source=ClusterSources.HARVARD_CASELAW,
            date_filed=date_filed,
            date_filed_is_approximate=is_approximate,
            attorneys=short_data["attorneys"],
            disposition=short_data["disposition"],
            syllabus=long_data["syllabus"],
            summary=long_data["summary"],
            history=long_data["history"],
            other_dates=short_data["otherdate"],
            cross_reference=short_data["seealso"],
            headnotes=long_data["headnotes"],
            correction=long_data["correction"],
            judges=judges,
            filepath_json_harvard=file_path,
        )
        cluster.save()
        logger.info("Saving cluster for: %s", cluster.id)

        logger.info("Adding citation for: %s", citation.corrected_citation())
        add_citations_to_cluster(
            [c.get("cite") for c in data.get("citations", [])], cluster.id
        )
        add_opinions(soup, cluster.id, citation)

    logger.info("Finished: %s", citation.corrected_citation())
    logger.info(
        "Finished adding case at https://www.courtlistener.com/opinion/%s/%s",
        cluster.id,
        cluster.slug,
    )


def add_opinions(
    soup: BeautifulSoup, cluster_id: int, citation: FullCaseCitation
) -> list[int]:
    """Add opinions to Cluster.

    Args:
        soup: The bs4 representation of the case data xml
        cluster_id: The cluster ID
        citation: Citation object

    Returns:
        Opinion IDs in a list
    """
    new_op_pks = []
    # We look for opinion tags without data-type or tags with data-type == "opinion"
    for op in soup.find_all(
        lambda tag: (
            (tag.name == "opinion" and tag.get("data-type") is None)
            or tag.get("data-type") == "opinion"
        )
    ):
        # This code cleans author tags for processing.
        # It is particularly useful for identifying Per curiam
        for elem in [op.find("author")]:
            if elem is not None:
                [x.extract() for x in elem.find_all("page-number")]

        auth = op.find("author")
        if auth is not None:
            author_tag_str = titlecase(auth.text.strip(":"))
            author_str = titlecase(
                "".join(extract_judge_last_name(author_tag_str))
            )
        else:
            author_str = ""
            author_tag_str = ""

        per_curiam = True if author_tag_str == "Per Curiam" else False
        # If Per Curiam is True set author string to Per Curiam
        if per_curiam:
            author_str = "Per Curiam"

        op_type = map_opinion_type(cast("str", op.get("type")))
        opinion_xml = str(op)
        logger.info("Adding opinion for: %s", citation.corrected_citation())
        op = Opinion(
            cluster_id=cluster_id,
            type=op_type,
            author_str=author_str,
            xml_harvard=opinion_xml,
            per_curiam=per_curiam,
            extracted_by_ocr=True,
        )
        op.save()
        new_op_pks.append(op.pk)
    return new_op_pks


def find_previously_imported_cases(
    data: dict[str, Any],
    court_id: str | None,
    date_filed: date,
    harvard_characters: str,
    case_name_full: str,
    citation: FullCaseCitation,
    database: str = DEFAULT_DB_ALIAS,
    excluded_ids: Collection[int] = (),
    date_margin: timedelta = timedelta(days=31),
) -> OpinionCluster | None:
    """Check if opinion is in Courtlistener.

    Caveat: a cluster matched in another database is read from it, so read
    it again from the default one before saving it.

    Args:
        data: The harvard data
        court_id: Court ID
        date_filed: The date filed
        harvard_characters: Harvard stripped down characters
        case_name_full: The full case name from Harvard
        citation: CL Citation object
        database: The database of the court and date matching, which reads
            the text of every cluster of the court filed near that date.
            The citation matching always reads the default one.
        excluded_ids: Clusters that aren't the opinion, though they may
            match it, e.g. another case printed on its page.
        date_margin: How far from the date filed a cluster of the court
            can be. Pass a wider one when the date is approximate.

    Returns:
        The matching opinion cluster in CL or None
    """
    # Match against known citations.
    for cite in data["citations"]:
        found_cite = get_citations(cite["cite"], tokenizer=HYPERSCAN_TOKENIZER)
        if (
            found_cite
            and isinstance(found_cite[0], FullCaseCitation)
            and found_cite[0].groups.get("volume", False)
        ):
            possible_cases = OpinionCluster.objects.filter(
                citations__reporter=found_cite[0].corrected_reporter(),
                citations__volume=found_cite[0].groups["volume"],
                citations__page=found_cite[0].groups["page"],
            ).order_by("id")
            if excluded_ids:
                possible_cases = possible_cases.exclude(id__in=excluded_ids)
            match = match_based_text(
                harvard_characters,
                data["docket_number"],
                case_name_full,
                possible_cases,
                data["name_abbreviation"],
                citation,
                court_id,
            )
            # If a match is found - return it.  Else keep searching.
            if match:
                return match

    # Filtering on docket ids lets the planner read the court's docket ids
    # from the (court_id, id) index and probe the (docket_id, date_filed)
    # cluster index, instead of fetching every docket row of the court
    # before joining.
    court_dockets = (
        Docket.objects.using(database).filter(court_id=court_id).values("id")
    )
    possible_cases = (
        OpinionCluster.objects.using(database)
        .filter(
            date_filed=date_filed,
            docket_id__in=court_dockets,
        )
        .exclude(citations__reporter=citation.corrected_reporter())
        .order_by("id")
    )
    if excluded_ids:
        possible_cases = possible_cases.exclude(id__in=excluded_ids)
    docket_number = data["docket_number"]
    match = match_based_text(
        harvard_characters,
        docket_number,
        case_name_full,
        possible_cases,
        data["name_abbreviation"],
        citation,
        court_id,
    )
    if not match:
        possible_cases = (
            OpinionCluster.objects.using(database)
            .filter(
                date_filed__range=[
                    date_filed - date_margin,
                    date_filed + date_margin,
                ],
                docket_id__in=court_dockets,
            )
            .exclude(citations__reporter=citation.corrected_reporter())
            .exclude(date_filed=date_filed)
            .order_by("id")
        )
        if excluded_ids:
            possible_cases = possible_cases.exclude(id__in=excluded_ids)
        match = match_based_text(
            harvard_characters,
            docket_number,
            case_name_full,
            possible_cases,
            data["name_abbreviation"],
            citation,
            court_id,
        )
    return match


class Command(VerboseCommand):
    """Parse downloaded Harvard opinions into the database."""

    help = "Download and save Harvard corpus on IA to disk."

    def add_arguments(self, parser):
        """Add the volume, reporter, page, court, location, bankruptcy, and debug options."""
        parser.add_argument(
            "--volumes",
            required=False,
            type=_argparse_volumes,
            help="Ex. '2:10' will fetch volumes 2 to 10 inclusive;"
            "'1:' will start at 1 and to 2000; '5' will do volume 5",
        )
        parser.add_argument(
            "--reporter",
            type=str,
            help="Reporter abbreviation as saved on IA.",
            required=False,
        )
        parser.add_argument(
            "--page",
            type=str,
            help="Opinion page as saved on IA.",
            required=False,
            default=None,
        )
        parser.add_argument(
            "--court-id",
            type=str,
            help="The CL Court ID",
            required=False,
        )
        parser.add_argument(
            "--location",
            type=str,
            help="The location of the court (if applicable) ex. Florida"
            "for courts-db differentiation.",
            required=False,
            default=None,
        )
        parser.add_argument(
            "--bankruptcy",
            action="store_true",
            help="Tells function to use bankruptcy courts for bankruptcy "
            "cases.",
        )
        parser.add_argument(
            "--no-debug",
            action="store_true",
            help="Turn off debug logging",
        )

    def handle(self, *args, **options):
        """Parse the selected Harvard opinions."""
        if options["no_debug"]:
            logging.disable(logging.DEBUG)
        parse_harvard_opinions(options)
