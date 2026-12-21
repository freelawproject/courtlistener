"""Shared helpers for importing and merging dockets, opinions, and PACER data."""

from __future__ import annotations

import itertools
import math
import random
import re
from collections import defaultdict
from datetime import date
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from asgiref.sync import async_to_sync
from bs4 import BeautifulSoup
from courts_db import find_court
from django.conf import settings
from django.db import transaction
from django.db.utils import IntegrityError
from django.utils.timezone import now
from eyecite import get_citations
from eyecite.models import FullCaseCitation
from eyecite.tokenizers import HyperscanTokenizer
from juriscraper.lib.string_utils import harmonize, titlecase
from juriscraper.state.texas.common import (
    CourtID,
    CourtType,
    TexasOriginatingCourt,
)
from unidecode import unidecode
lazy from django.db.models import QuerySet

from cl.citations.utils import map_reporter_db_cite_type
from cl.lib.command_utils import logger
from cl.lib.model_helpers import make_docket_number_core
from cl.lib.string_diff import get_cosine_similarity
from cl.people_db.lookup_utils import (
    find_all_judges,
    lookup_judges_by_last_name_list,
)
from cl.people_db.models import Person
from cl.search.models import Citation, Court, Docket, Opinion, OpinionCluster

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Generator,
        Iterator,
        Mapping,
        Sequence,
    )

    import numpy as np
    from numpy import NDArray
    from scipy.sparse import csr_matrix

HYPERSCAN_TOKENIZER = HyperscanTokenizer(cache_dir=".hyperscan")

PAGINATION_BATCH_SIZE = 2000


def paginate_docs_queryset(
    queryset: QuerySet,
    batch_size: int = PAGINATION_BATCH_SIZE,
    desc: bool = False,
) -> Generator:
    """Paginate a queryset using pk-based keyset pagination.

    Uses pk-based filtering to avoid server-side cursors that hold
    open DB connections (which time out during long celery waits).

    Args:
        queryset: A .values_list("pk", flat=True) queryset.
        batch_size: Number of rows to fetch per query.
        desc: If True, iterate in descending pk order.

    Returns:
        Yields individual pk values.
    """
    if desc:
        # No upper-bound sentinel exists for PKs, so None means
        # "first page, no filter yet"; subsequent pages use pk__lt.
        last_pk: int | None = None
        while True:
            page = queryset.order_by("-pk")
            if last_pk is not None:
                page = page.filter(pk__lt=last_pk)
            batch = list(page[:batch_size])
            if not batch:
                break
            yield from batch
            last_pk = batch[-1]
    else:
        last_pk_asc = 0
        while True:
            batch = list(
                queryset.filter(pk__gt=last_pk_asc).order_by("pk")[:batch_size]
            )
            if not batch:
                break
            yield from batch
            last_pk_asc = batch[-1]


def extract_file_name_from_url(url: str) -> str:
    """Extract the filename from a URL.

    Args:
        url: The URL to extract the filename from.

    Returns:
        The filename extracted from the URL path.
    """
    parsed_url = urlparse(url)
    return parsed_url.path.split("/")[-1]


class OpinionMatchingException(Exception):
    """An exception for wrong matching opinions."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


class AuthorException(Exception):
    """Error found in author merger."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


class JudgeException(Exception):
    """An exception for wrong judges."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


class OpinionTypeException(Exception):
    """An exception for incorrect opinion types."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


class DocketSourceException(Exception):
    """An exception for wrong docket source."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


class DateException(Exception):
    """Error found in date merger."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


class EmptyOpinionException(Exception):
    """An exception for opinions that raise a ZeroDivisionError Exception due empty opinion tag or empty opinion content in cl."""

    def __init__(self, message: str) -> None:
        """Store the error message."""
        self.message = message


async def mark_ia_upload_needed(d: Docket, save_docket: bool) -> None:
    """Mark the docket as needing upload if it's not already marked.

    The point here is that we need to know the first time an item was updated,
    not the *most recent* time it was updated. This way, we know how long it
    has been since it was last uploaded to Internet Archive, and whether it's
    time for us to do so.

    Args:
        d: The docket to mark
        save_docket: Whether to save the docket or just modify it in place
    """
    if not d.ia_needs_upload:
        d.ia_needs_upload = True
        d.ia_date_first_change = now()
    if save_docket:
        await d.asave()


def is_bankruptcy_court(court_id: str) -> bool:
    """Checks if a given court ID corresponds to a bankruptcy court.

    This function queries the database to determine if the provided court
    ID is associated with a federal bankruptcy court.

    Args:
        court_id: The ID of the court to check (string).

    Returns:
        True if the court ID corresponds to a bankruptcy court, False otherwise
        (boolean).
    """
    bankr_court_ids = Court.federal_courts.bankruptcy_pacer_courts()
    return bankr_court_ids.filter(pk=court_id).exists()


async def is_appellate_court(court_id: str) -> bool:
    """Checks if the given court_id belongs to an appellate court.

    Args:
        court_id: The unique identifier of the court.

    Returns:
        True if the court_id corresponds to an appellate court,
        False otherwise.
    """
    appellate_court_ids = Court.federal_courts.appellate_courts()
    return await appellate_court_ids.filter(pk=court_id).aexists()


def should_check_acms_court(court_id: str) -> bool:
    """Checks whether the given court_id should be checked using ACMS-specific logic.

    This helper is used to identify courts that require special handling,
    currently limited to a known set of appellate courts.

    Args:
        court_id: The unique identifier of the court.

    Returns:
        True if the court_id is one that uses ACMS; False otherwise.
    """
    return court_id in ["ca2", "ca9"]


def get_start_of_quarter(d: date | None = None) -> date:
    """Get the start date of the  calendar quarter requested.

    Args:
        d: The date to get the start date for. If None, then use current
            date/time.
    """
    if d is None:
        d = now().date()

    d_year = d.year
    quarter_dates = [
        date(d_year, 1, 1),
        date(d_year, 4, 1),
        date(d_year, 7, 1),
        date(d_year, 10, 1),
    ]
    return max([q for q in quarter_dates if q <= d])


def make_subset_range(cl_characters: str, max_string: str) -> list[int]:
    """Find indices for matching max_string in CL opinion.

    Args:
        cl_characters: The stripped down CL characters
        max_string: The current largest identified substring

    Returns:
        Range of indices of match to CL as list
    """
    string_index_start = cl_characters.find(max_string)
    string_index_end = string_index_start + len(max_string)
    return list(range(string_index_start, string_index_end))


def filter_subsets(lists: list[list[int]]) -> Iterator[list[int]]:
    """Filter subsets from matches.

    Given list of lists, return new list of lists without subsets

    Args:
        lists: List of matched lists ranges

    Returns:
        Reduced list of matches
    """
    for match in lists:
        if not any(
            is_subset(match, other_matches)
            for other_matches in lists
            if match is not other_matches
        ):
            yield match


def is_subset(match: list[int], other_match: list[int]) -> bool:
    """Check if match is a subset of other matches.

    Check if needle is ordered subset of haystack in O(n)

    Args:
        match: Matching range of text as the indices
        other_match: Other matching range of text as indices

    Returns:
        Is match a subset of other match
    """
    if len(other_match) < len(match):
        return False
    index = 0
    for element in match:
        try:
            index = other_match.index(element, index) + 1
        except ValueError:
            return False
    else:
        return True


def compare_documents(file_characters: str, cl_characters: str) -> int:
    """Compare text from file/source to CL opinion text.

    This code iterates over two opinions logging similar stretches and then
    returns a percentage of the total overlapping characters

    Args:
        file_characters: The stripped down opinion text from file/source
        cl_characters: The stripped down opinion text on Courtlistener

    Returns:
        Percentage (as integer) overlapping content
    """
    start, stop, count = 0, 0, 0
    matched_substring = ""
    found_overlaps = []
    while stop < len(file_characters):
        stop += 1
        source_substring = file_characters[start:stop]
        if source_substring in cl_characters:
            matched_substring = source_substring
        else:
            if len(matched_substring) > 5:
                subset = make_subset_range(cl_characters, matched_substring)
                found_overlaps.append(subset)
            matched_substring = ""
            start = stop - 1
    if len(matched_substring) > 5:
        subset = make_subset_range(cl_characters, matched_substring)
        found_overlaps.append(subset)

    # If we checked our subsets as we parsed-we wouldn't need to do this
    # filtering here. This is a good candidate for refactoring.
    filtered_subset = list(filter_subsets(found_overlaps))
    for overlap in filtered_subset:
        count += len(overlap)

    return int(100 * (count / min([len(file_characters), len(cl_characters)])))


def similarity_scores(
    texts_to_compare_1: list[str], texts_to_compare_2: list[str]
) -> NDArray[np.float64]:
    """Get similarity scores between two sets of lists.

    Using TF-IDF/Term Frequency-Inverse Document Frequency
    we use word frequency to generate a similarity score between the corpora

    Args:
        texts_to_compare_1: List of text to compare
        texts_to_compare_2: List of text to compare

    Returns:
        Return similarity scores
    """
    # We import the library inside the function to avoid loading it if it is
    # not required
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity

    # Weights the word counts by a measure of how often they appear in the
    # documents, and it returns a sparse matrix. TfidfVectorizer always
    # returns a csr_matrix, but pyrefly infers the abstract spmatrix base
    # class, which doesn't declare __getitem__.
    X = cast(
        "csr_matrix",
        TfidfVectorizer().fit_transform(
            texts_to_compare_1 + texts_to_compare_2
        ),
    )

    # Calculate cosine similarity between weight of words for each text in list
    return cosine_similarity(
        X[: len(texts_to_compare_1)], X[len(texts_to_compare_1) :]
    )


def match_opinion_lists(
    file_opinions_list: list[Any], cl_opinions_list: list[Any]
) -> dict[int, int]:
    """Match opinions on two lists from different sources.

    Try to match the opinions on two lists and generate a dict with position of
    matching opinions

    Remove non-alphanumeric and non-whitespace characters from lowercased text,
    this tries to make both texts in equal conditions to prove if both are similar or
    equal

    get_cosine_similarity works great when both texts are almost the same with very
    small variations

    Sometimes cosine similarity fails when there are small variations in text,
    such as parties, attorneys, case name, or court that are included in the content
    of the opinion, compare_documents() checks the percentage of the file opinion
    text that it is in courtlistener opinion, having a large percentage means that
    almost all the file opinion is in courtlistener opinion, but there is a
    possibility that the courtlistener opinion contains some additional data in que
    opinion content (such as case name, parties, etc.)

    compare_documents works good when the opinion from the file is a subset of the
    opinion in CL, the percentage represents how much of the opinion of the file is
    in the opinion from cl (content in cl opinion can have other data in the body
    like posture, attorneys, etc. e.g. in cluster id: 7643871 we have the posture and
    the opinion text but in the xml file we only have the opinion text, cosine_sim:
    0.1639075094124459 and percent_match: 73)

    Sometimes one algorithm performs better than the other, this is due to some
    additional text, such as editor's notes, or the author, page number or posture
    added to the opinion

    Key is opinion position from file, Value is opinion position from cl opinion e.g.
    matches {0: 1, 1: 2} 0 is file opinion and 1 in cl opinion, 1 is file opinion and
    2 is cl opinion

    Args:
        file_opinions_list: Opinions from file
        cl_opinions_list: CL opinions

    Returns:
        Matches if found or empty dict
    """
    scores = similarity_scores(file_opinions_list, cl_opinions_list)

    matches = {}
    for i, row in enumerate(scores):
        j = row.argmax()
        file_opinion = re.sub(
            r"[^a-zA-Z0-9 ]", "", file_opinions_list[i].lower()
        )
        cl_opinion = re.sub(r"[^a-zA-Z0-9 ]", "", cl_opinions_list[j].lower())

        cosine_sim = get_cosine_similarity(file_opinion, cl_opinion)

        percent_match = compare_documents(file_opinion, cl_opinion)

        if cosine_sim < 0.60 and percent_match < 60:
            continue

        matches[i] = j

    return matches


def clean_docket_number(docket_number: str) -> str:
    """Strip non-numeric content from docket numbers.

    Args:
        docket_number: Case docket number

    Returns:
        A stripped down docket number.
    """
    docket_number = re.sub("Department.*", "", docket_number)
    return re.sub("Nos?. ", "", docket_number)


def merge_docket_numbers(
    cluster: OpinionCluster, docket_number: str
) -> str | None:
    """Merge docket number.

    Args:
        cluster: The cluster of the merging item
        docket_number: The docket number from file
    """
    cl_docket = cluster.docket
    file_cleaned_docket = clean_docket_number(docket_number)

    if cl_docket.docket_number_raw:
        # Check if docket number exists
        # e.g. CL docket id #3952066 doesn't have
        cl_clean_docket = clean_docket_number(cl_docket.docket_number_raw)
        if (
            cl_clean_docket in file_cleaned_docket
            and cl_docket.docket_number_raw != file_cleaned_docket
        ):
            return file_cleaned_docket
        # Check if their relatively similar and if so save the one from file
        # if its longer
        similarity = get_cosine_similarity(
            cl_clean_docket, file_cleaned_docket
        )
        if similarity > 0.8:
            if len(file_cleaned_docket) > len(cl_clean_docket):
                return file_cleaned_docket
    else:
        # CL docket doesn't have a docket number, add the one from  file
        return file_cleaned_docket

    return None


def merge_case_names(
    cluster: OpinionCluster,
    file_data: dict[str, Any],
    case_name_key: str,
    case_name_full_key: str,
) -> dict[str, Any]:
    """Merge case names.

    Args:
        cluster: The cluster of the merging item
        file_data: json data from file(columbia, harvard, etc.)
        case_name_key: dict key that contains case_name value from file
        case_name_full_key: dict key that contains case_name_key value from file

    Returns:
        empty dict or dict with new value for field
    """
    file_case_name = titlecase(harmonize(file_data[case_name_key]))
    file_case_name_full = titlecase(file_data[case_name_full_key])
    cluster_case_name = titlecase(harmonize(cluster.case_name))
    cluster_case_name_full = titlecase(cluster.case_name_full)

    update_dict = {}
    # Case with full case names
    if not cluster_case_name_full and file_case_name_full:
        update_dict["case_name_full"] = file_case_name_full
        # Change stored value to new
        cluster_case_name_full = file_case_name_full
    elif cluster_case_name_full and file_case_name_full:
        if len(file_case_name_full) > len(cluster_case_name_full):
            # Select best case name based on string length
            update_dict["case_name_full"] = file_case_name_full
            # Change stored value to new
            cluster_case_name_full = file_case_name_full
    else:
        # We don't care if data is empty or both are empty
        pass

    # Case with abbreviated case names
    if not cluster_case_name and file_case_name:
        update_dict["case_name"] = file_case_name
        # Change stored value to new
        cluster_case_name = file_case_name
    elif cluster_case_name and file_case_name:
        if len(file_case_name) > len(cluster_case_name):
            # Select best case name based on string length
            update_dict["case_name"] = file_case_name
            # Change stored value to new
            cluster_case_name = file_case_name
    else:
        # We don't care if data is empty or both are empty
        pass

    if cluster_case_name_full and cluster_case_name:
        if len(cluster_case_name) > len(cluster_case_name_full):
            # Swap field values
            update_dict["case_name"] = cluster_case_name_full
            update_dict["case_name_full"] = cluster_case_name

    return update_dict


def merge_strings(
    field_name: str, overlapping_data: tuple[str, str]
) -> dict[str, Any]:
    """Compare two strings and choose the largest.

    Args:
        field_name: field name to update in opinion cluster
        overlapping_data: data to compare from file and courtlistener

    Returns:
        empty dict or dict with new value for field
    """
    if not overlapping_data:
        return {}

    file_data, cl_data = overlapping_data
    if len(file_data) > len(cl_data):
        return {field_name: file_data}

    return {}


def merge_long_fields(
    field_name: str,
    overlapping_data: tuple[str, str] | None,
    cluster_id: int,
) -> dict[str, Any]:
    """Merge two long text fields.

    Args:
        field_name: Field name to update in opinion cluster
        overlapping_data: data to compare from columbia and courtlistener
        cluster_id: cluster id

    Returns:
        empty dict or dict with new value for field
    """
    if not overlapping_data:
        return {}

    file_data, cl_data = overlapping_data
    # Do some text comparison
    similarity = get_cosine_similarity(file_data, cl_data)
    if similarity < 0.9:
        # they are not too similar, choose the larger one
        if len(file_data) > len(cl_data):
            return {field_name: file_data}

    else:
        if similarity <= 0.5:
            logger.info(
                f"The content compared is very different. Cluster id: {cluster_id}"
            )
    return {}


def merge_judges(
    overlapping_data: tuple[str, str] | None,
    cluster_id: int,
    is_columbia: bool = False,
    skip_judge_merger: bool = False,
) -> dict[str, Any]:
    """Merge overlapping judge values.

    Args:
        overlapping_data: data to compare from file and courtlistener
        cluster_id: opinion cluster id
        is_columbia: True if merging judges from columbia
        skip_judge_merger: skip judge merger instead of raise exception

    Returns:
        empty dict or dict with new value for field
    """
    if not overlapping_data:
        return {}

    file_data, cl_data = overlapping_data
    # We check if any word in the string is uppercase
    cl_data_upper = any(s.isupper() for s in cl_data.split(","))

    # Get last names keeping case and cleaning the string (We could have
    # the judge names in capital letters)
    cl_clean = set(find_all_judges(cl_data))
    # Lowercase courtlistener judge names for set operations
    temp_cl_clean = {c.lower() for c in cl_clean}
    # Get last names in lowercase and cleaned
    file_data_cleaned = set(find_all_judges(file_data))
    # Lowercase file judge names for set operations
    temp_file_data_clean = {h.lower() for h in file_data_cleaned}
    # Prepare judges string
    judges = titlecase(", ".join(find_all_judges(file_data)))
    if (
        temp_file_data_clean.issuperset(temp_cl_clean) or cl_data_upper
    ) and file_data_cleaned != cl_clean:
        return {"judges": judges}
    if not temp_file_data_clean.intersection(temp_cl_clean):
        # Last resort, use distance between words to solve typos
        cl_data_clean_list = list(cl_clean)
        file_data_clean_list = list(file_data_cleaned)
        judge_pairs = list(
            itertools.product(cl_data_clean_list, file_data_clean_list)
        )
        success = False
        for pair in judge_pairs:
            s = SequenceMatcher(None, pair[0].lower(), pair[1].lower())
            if s.ratio() >= 0.7:
                # We found a match
                try:
                    if is_columbia:
                        # we assume that the data in columbia is better, we keep the
                        # one from file and remove the one from cl
                        cl_data_clean_list.remove(pair[0])
                    else:
                        # we assume that the data in CL is better, we keep the one from
                        # CL and remove the one from file
                        file_data_clean_list.remove(pair[1])
                except ValueError:
                    # The value was removed in an earlier iteration, but we still
                    # have the value in the remaining pairs to match, we simply
                    # ignore it
                    pass
                success = True

        if success:
            # At least one success that matches the names, we can create a new judges
            # list
            new_judges_list = sorted(
                set(cl_data_clean_list + file_data_clean_list)
            )
            return {"judges": titlecase(", ".join(new_judges_list))}
        if skip_judge_merger:
            # Fail silently but continue to merge
            logger.info(
                f"Can't merge judges, something failed, cluster id: {cluster_id}"
            )
            return {}
        # Stop merge raising an exception
        raise JudgeException("Judges are completely different.")

    return {}


def merge_overlapping_data(
    cluster: OpinionCluster,
    long_fields,
    changed_values_dictionary: dict,
    skip_judge_merger: bool = False,
    is_columbia: bool = False,
) -> dict[str, Any]:
    """Merge overlapping data.

    Args:
        cluster: the cluster object
        long_fields: skip judge merger
        changed_values_dictionary: the dictionary of data to merge
        skip_judge_merger: skip judge merger
        is_columbia: skip judge merger

    Returns:
        empty dict or dict with new values for fields
    """
    if not changed_values_dictionary:
        # Empty dictionary means that we don't have overlapping data
        return {}

    data_to_update = {}

    for field_name in changed_values_dictionary.keys():
        if field_name in long_fields:
            data_to_update.update(
                merge_long_fields(
                    field_name,
                    changed_values_dictionary.get(field_name),
                    cluster.id,
                )
            )
        elif field_name == "attorneys":
            data_to_update.update(
                merge_strings(
                    field_name,
                    changed_values_dictionary.get(field_name, ""),
                )
            )
        elif field_name == "judges":
            data_to_update.update(
                merge_judges(
                    changed_values_dictionary.get(field_name, ""),
                    cluster.id,
                    is_columbia=is_columbia,
                    skip_judge_merger=skip_judge_merger,
                )
            )
        else:
            logger.info(f"Field not considered in the process: {field_name}")

    return data_to_update


def add_citations_to_cluster(
    cites: list[str], cluster_id: int, save_again_if_exists: bool = False
) -> None:
    """Add string citations to OpinionCluster if it has not yet been added.

    Args:
        cites: citation list
        cluster_id: cluster id related to citations
        save_again_if_exists: force save citation if it already exists
    """
    for cite in cites:
        clean_cite = re.sub(r"\s+", " ", cite)
        citation = get_citations(clean_cite, tokenizer=HYPERSCAN_TOKENIZER)
        if (
            not citation
            or not isinstance(citation[0], FullCaseCitation)
            or not citation[0].groups.get("volume", False)
        ):
            logger.warning(f"Citation parsing failed for {clean_cite}")
            continue

        if not citation[0].corrected_reporter():
            reporter_type = Citation.STATE
        else:
            cite_type_str = citation[0].all_editions[0].reporter.cite_type
            reporter_type = map_reporter_db_cite_type(cite_type_str)

        citation_params = {
            "volume": citation[0].groups["volume"],
            "reporter": citation[0].corrected_reporter(),
            "page": citation[0].groups["page"],
            "type": reporter_type,
            "cluster_id": cluster_id,
        }
        citation_obj = Citation.objects.filter(**citation_params).first()
        if citation_obj:
            if save_again_if_exists:
                # We already have the citation for the cluster and want to reindex it
                citation_obj.save()
                logger.info(
                    f"Reindexing: {cite} added to cluster id: {cluster_id}"
                )
            else:
                # Ignore and go to the next citation in the list
                continue
        else:
            if Citation.objects.filter(
                cluster_id=cluster_id,
                reporter=citation[0].corrected_reporter(),
            ).exists():
                # Avoid adding a citation if we already have a citation from the
                # citation's reporter.
                logger.info(
                    f"Can't add: {cite} to cluster id: {cluster_id}. There is already "
                    f"a citation from that reporter."
                )
                continue
            try:
                # We don't have the citation or any citation from the reporter.
                # The savepoint keeps a caught IntegrityError from aborting an
                # outer transaction.
                with transaction.atomic():
                    Citation.objects.create(**citation_params)
                logger.info(
                    f"New citation: {cite} added to cluster id: {cluster_id}"
                )
            except IntegrityError:
                logger.warning(
                    f"Reporter mismatch for cluster: {cluster_id} on cite: {cite}"
                )


def update_cluster_panel(
    cluster: OpinionCluster,
    panel_list: list[str],
    panel_date: date | None = None,
) -> None:
    """Update cluster's panel.

    This is done independently since it is a m2m relationship, we collect the
    corrected names, find the Person ids and then add them to the relation

    Args:
        cluster: the cluster object
        panel_list: list with people names
        panel_date: date used to find people
    """
    panel_list = [titlecase(p) for p in panel_list]
    panel = async_to_sync(lookup_judges_by_last_name_list)(
        panel_list, cluster.docket.court.id, panel_date, True
    )
    if panel:
        cluster.panel.add(*Person.objects.filter(id__in=[p.id for p in panel]))


def get_opinion_text(cluster: OpinionCluster) -> str:
    """Get the opinions text for a cluster object.

    The opinions are read from the database the cluster was read from, so
    matching the clusters of a replica reads their text there too.

    Args:
        cluster: Cluster ID for a set of opinions

    Returns:
        Combined opinion text
    """
    opinions = []
    for op in Opinion.objects.using(cluster._state.db).filter(
        cluster_id=cluster.id
    ):
        if len(op.html_with_citations) > 1:
            opinions.append(op.html_with_citations)
        elif len(op.html_columbia) > 1:
            opinions.append(op.html_columbia)
        elif len(op.html_lawbox) > 1:
            opinions.append(op.html_lawbox)
        elif len(op.plain_text) > 1:
            opinions.append(op.plain_text)
        elif len(op.html) > 1:
            opinions.append(op.html)
        elif len(op.xml_harvard) > 1:
            opinions.append(op.xml_harvard)
        elif len(op.xml_scan) > 1:
            opinions.append(op.xml_scan)
    op = " ".join(opinions)
    soup = BeautifulSoup(op, features="html.parser")
    return soup.getText(separator=" ", strip=True)


def winnow_case_name(case_name: str) -> set:
    """Reduce each case title to a set of words worth comparing.

    Args:
        case_name: The name of a case or combination of case names

    Returns:
        A set of words worth comparing
    """
    false_positive_set = {
        "and",
        "personal",
        "restraint",
        "matter",
        "florida",
        "county",
        "city",
        "of",
        "the",
        "estate",
        "in",
        "inc",
        "st",
        "ex",
        "rel",
    }

    # strings where order matters
    false_positive_strings = ["united states"]

    false_positive_strings_regex = re.compile(
        "|".join(map(re.escape, false_positive_strings))
    )

    # Fix case name to be cleaner. Accents are dropped because sources
    # disagree on them, e.g. "Dejesús" in a reporter and "DeJesus" in a scrape
    case_name = unidecode(harmonize(case_name))

    # Join abbreviations/acronyms
    # e.g.
    # "D.L.M. v. T.J.S." -> "DLM v. TJS"
    # "In the Matter of E. B." -> "In the Matter of EB"
    # "R. L. C. R. v. L. Z. S." -> "RLCR v. LZS"
    # "J. B. v. C. E." -> "JB v. CE"
    # "County v. A. D. B. County" -> "County v. ADB County"
    # Only runs of single letters are joined, so names printed in capitals
    # like "JAMES SMITH v. THE STATE" keep their words
    case_name = re.sub(
        r"\b[A-Z]\b(?:\.?\s*\b[A-Z]\b)+\.?",
        lambda m: m.group().replace(".", "").replace(" ", ""),
        case_name,
    )

    # Remove all non-alphanumeric characters
    case_title = re.sub(r"[^a-z0-9 ]", " ", case_name.lower())

    # Remove strings that can cause an unnecessary overlap
    case_title = false_positive_strings_regex.sub("", case_title)

    # Remove one-letter words, initials etc.
    case_title = re.sub(r"\b[^ ]\b", "", case_title)

    if not case_title:
        # Log case name if the process reduce it to blank
        logger.warning(f"Case name: {case_name} reduced to blank.")

    # Convert case name to set of words
    cleaned_set = set(case_title.split())

    # Lastly remove our ever-growing set of false positive words
    # This is different from bad words, but may have some overlap.
    return cleaned_set - (cleaned_set & false_positive_set)


def clean_body_content(case_body: str, harvard_file: bool = False) -> str:
    """Strip all non-alphanumeric characters.

    Args:
        case_body: Opinion text
        harvard_file: is this a harvard json file or not

    Returns:
        Opinion text with only alphanumeric characters
    """
    soup = BeautifulSoup(case_body, "lxml")
    if not harvard_file:
        opinion_text = soup.getText(separator=" ", strip=True)
    else:
        opinion_text = "".join(
            [
                op.text
                for op in soup.find_all(
                    lambda tag: (
                        (
                            tag.name == "opinion"
                            and tag.get("data-type") is None
                        )
                        or tag.get("data-type") == "opinion"
                    )
                )
            ]
        )

    return re.sub(r"[^a-zA-Z0-9 ]", "", opinion_text.lower())


def length_too_different(
    case: OpinionCluster, file_characters: str, cl_characters: str
) -> bool:
    """Check if length is too different between texts.

    Args:
        case: The opinion cluster for the case
        file_characters: The opinion content characters
        cl_characters: The CL opinion content characters

    Returns:
        Whether the content is too different in length
    """
    if len(cl_characters) == 0:
        logger.info(f"Empty Courtlistener opinion cluster: {case.id}")
        return True

    diff = len(file_characters) / len(cl_characters)
    if not (0.3 < diff < 3):
        # Content too dissimilar in length to compare
        return True
    return False


def content_too_different(
    case: OpinionCluster,
    file_characters: str,
    cl_characters: str,
    docket: str,
) -> bool:
    """Is the content too different.

    Check the percentage overlap of two blocks of text

    Florida uses some pretty rote language in the ~650 character
    length that requires a bump in the length for stricter checking.

    This also means the matching threshold has to go for small cases
    completely so a 98% match in washington is not the
    same as a 99% match in Florida

    Require a very close match - with name overlap and
    docket number for very small cases.

    Args:
        case: Opinion cluster for case
        file_characters: The opinion content characters
        cl_characters: The CL opinion content characters
        docket: The docket number from file/source to compare

    Returns:
        Whether the opinion content is too dissimilar
    """
    if len(file_characters) > 10000:
        cosine_sim = get_cosine_similarity(file_characters, cl_characters)
        if cosine_sim > 0.97:
            return False
        return True

    percent_match = compare_documents(file_characters, cl_characters)
    if percent_match < 60:
        return True

    if len(file_characters) > 1000:
        return False

    if percent_match < 90:
        return True

    # If a docket number exists: check against it.
    if case.docket.docket_number_raw is not None:
        clean_docket = clean_docket_number(docket)
        if clean_docket not in case.docket.docket_number_raw:
            return True
    return False


def case_names_dont_overlap(
    case: OpinionCluster, case_name_full: str, case_name_abbreviation: str
) -> bool:
    """Case names not overlap.

    Check if the case names have quality overlapping case name words.
    Excludes 'bad words' and other common words.

    Args:
        case: The case opinion cluster
        case_name_full: The case name full from file/source to compare
        case_name_abbreviation: The case name abbreviation from file/source
            to compare

    Returns:
        Do the case names share quality overlapping words
    """
    file_case = f"{case_name_full} {case_name_abbreviation}"
    overlap = winnow_case_name(case.case_name) & winnow_case_name(file_case)

    if not overlap:
        return True
    return False


def cosine_similarity_too_different(
    case: OpinionCluster, case_name_full: str, case_name_abbreviation: str
) -> bool:
    """Cosine similarity comparison between case names.

    Checks the cosine similarity between a case in CL and file/source data

    Args:
        case: The case opinion cluster
        case_name_full: The case name full from file/source to compare
        case_name_abbreviation: The case name abbreviation from file/source
            to compare

    Returns:
        Is the cosine similarity too different
    """
    similarities = []
    for title in [case_name_full, case_name_abbreviation]:
        # Lowercased: scrapers can store names in capitals. Without
        # accents, since sources disagree on them
        similarity = get_cosine_similarity(
            unidecode(title.lower()), unidecode(case.case_name.lower())
        )
        similarities.append(similarity)
    max_similarity = max(similarities)

    if max_similarity < 0.3:
        return True
    return False


def has_same_docket_number_core(
    case: OpinionCluster, docket_number: str, court_id: str | None
) -> bool:
    """Check if a cluster's docket has the docket number of a file/source.

    Only true in federal appellate courts, where a docket number like
    "20-30019" identifies a case within the court. Elsewhere different
    cases can share a core docket number, e.g. the civil and criminal
    cases of a district court.

    Args:
        case: The case opinion cluster
        docket_number: The docket number from file/source to compare
        court_id: The court of the file/source, or None if unknown

    Returns:
        Whether both are in the same federal appellate court and have the
        same, non-empty, core docket number
    """
    docket = case.docket
    if (
        docket.court_id != court_id
        or docket.court.jurisdiction != Court.FEDERAL_APPELLATE
    ):
        return False
    core = make_docket_number_core(docket_number)
    return bool(core) and core == docket.docket_number_core


def has_too_similar_citation(
    case: OpinionCluster, citation: FullCaseCitation
) -> bool:
    """Has a citation associated with cluster in same volume.

    If you make it this far - we should check if this small case has
    an identical volume reporter citation attached to it already.
    I think this may help us with the wilder v. state issue of having
    four identical opinions only differentiated by page number

    Args:
        case: The case opinion cluster
        citation: The citation of a potential matching

    Returns:
        Whether the citation matches to the reporter and volume.
    """
    return (
        Citation.objects.filter(
            cluster_id=case.id,
            reporter=citation.corrected_reporter(),
        )
        .exclude(
            page=citation.groups["page"], volume=citation.groups["volume"]
        )
        .exists()
    )


def match_based_text(
    file_characters: str,
    docket_number: str,
    case_name_full: str,
    possible_clusters: QuerySet[OpinionCluster],
    case_name_abbreviation: str,
    citation: FullCaseCitation,
    court_id: str | None = None,
) -> OpinionCluster | None:
    """Compare CL text to file content to establish duplicates.

    Args:
        file_characters: stripped characters to compare from file/source
        possible_clusters: Candidate clusters to compare against; the
            first one that passes every check is returned
        docket_number: The docket number
        case_name_full: The full case name
        case_name_abbreviation: The case name abbreviation
        citation: The citation obtained from file/source to compare
        court_id: The court of the file/source. When given, case names
            aren't compared with a cluster of that court that has the
            file's docket number, if it's a federal appellate court

    Returns:
        OpinionCluster or None
    """
    # The checks read the id, the case name, the docket number and the
    # docket's court. The cluster's text columns are deferred: they are
    # TOASTed, so selecting them costs a read per candidate, and holding
    # them for every candidate of a two-month window pushed the import
    # workers past their memory limit. Opinion text is still read, by
    # get_opinion_text, for the candidates that pass the name checks.
    # iterator() keeps the candidates from being cached on the queryset
    # for the whole loop.
    candidates = (
        possible_clusters.select_related("docket__court")
        .only(
            "id",
            "case_name",
            "docket",
            "docket__docket_number_raw",
            # Read by the docket number check; deferred, each would cost
            # a query per candidate
            "docket__docket_number_core",
            "docket__court",
            "docket__court__jurisdiction",
        )
        .iterator(chunk_size=200)
    )
    for case in candidates:
        # Courts and reporters can caption a case with different parties,
        # e.g. consolidated appeals or a substituted public official, so the
        # names aren't compared when the docket number already ties the
        # cluster to the file. The content still has to match.
        same_docket = has_same_docket_number_core(
            case, docket_number, court_id
        )

        # A court and date search has many candidates, and nearly all of
        # them are other cases. Loading and parsing a candidate's opinions
        # is by far the slowest step, so the checks that don't need the
        # text come first.
        checks: list[tuple[str, Callable[[], bool]]] = [
            (
                "case name overlap",
                lambda: (
                    not same_docket
                    and case_names_dont_overlap(
                        case, case_name_full, case_name_abbreviation
                    )
                ),
            ),
            (
                "case name similarity",
                lambda: (
                    not same_docket
                    and cosine_similarity_too_different(
                        case, case_name_full, case_name_abbreviation
                    )
                ),
            ),
            ("citation", lambda: has_too_similar_citation(case, citation)),
        ]
        failed = next((name for name, check in checks if check()), None)
        if not failed:
            cl_characters = clean_body_content(get_opinion_text(case))
            if len(cl_characters) == 0:
                logger.warning(f"Empty opinion in cluster id: {case.id}")
                continue
            if length_too_different(case, file_characters, cl_characters):
                failed = "text length"
            elif content_too_different(
                case, file_characters, cl_characters, docket_number
            ):
                failed = "content"
        if failed:
            # Helps tune the matching, so duplicates aren't created
            logger.debug(
                "Cluster %s is not a match: the %s check failed",
                case.id,
                failed,
            )
            continue
        # Reload the match with every field, from the database it came
        # from, so callers get a full instance rather than a deferred one.
        return OpinionCluster.objects.using(case._state.db).get(pk=case.pk)
    return None


def get_court_id(raw_court: str) -> list[str]:
    """Get court id using courts-db.

    Args:
        raw_court: Court name

    Returns:
        The ids of the courts found, or an empty list
    """
    # Replace double spaces,
    court_text = re.sub(" +", " ", raw_court)
    # Replace \n and remove dot at end
    court_text = court_text.replace("\n", "").strip(".")

    # Some courts-db patterns don't allow the comma that reporters print,
    # e.g. "United States Court of Appeals, Eleventh Circuit", so the name
    # is tried again without commas when nothing is found
    for text in dict.fromkeys([court_text, court_text.replace(",", "")]):
        for bankruptcy in [False, True]:
            # Try to get a partial string match, try with and without
            # bankruptcy flag
            found_court = find_court(
                text,
                bankruptcy=bankruptcy,
                location=None,
                allow_partial_matches=True,
            )
            if found_court:
                return found_court

    return []


def make_iquery_probing_key(court_id: str) -> str:
    """Small wrapper to centralize iquery probing key semaphore generation.

    Args:
        court_id: A CL court ID

    Returns:
        The semaphore iquery probing key.
    """
    return f"iquery.probing.enqueued:{court_id}"


def compute_binary_probe_jitter(
    testing: bool, max_probe: int | None = None
) -> int:
    """Compute the jitter for binary probes.

    Args:
        testing: A boolean flag indicating whether the function is being
            executed in a testing environment. If True, jitter is disabled and returns 0.
        max_probe: Optional override for the geometric step cap. Defaults to
            ``settings.IQUERY_MAX_PROBE``. Callers with a smaller search range (e.g.
            the SCOTUS daemon) pass their own cap so the jitter scales accordingly.

    Returns:
        An integer representing the jitter value for binary probes.
    """
    if max_probe is None:
        max_probe = cast("int", settings.IQUERY_MAX_PROBE)
    # The jitter will be a random value between 1 and half of max_probe.
    return random.randint(1, round(max_probe * 0.5)) if not testing else 0


def compute_next_binary_probe(
    highest_known_pacer_case_id: int,
    iteration: int,
    jitter: int,
    max_probe: int | None = None,
) -> tuple[int, int]:
    """Compute the next binary probe target for a given PACER case ID.

    This computes the next probe target using a geometric sequence
    based on the current iteration (2 ** (iteration - 1)), with the increase
    capped by ``max_probe``. Once the geometric value reaches this cap,
    subsequent increments grow linearly by the cap value. In non-testing mode,
    and except for the first iteration, a jitter is added to the next value to
    ensure that probing values are not the same as in the previous iteration,
    increasing the chances of getting a hit.

    Args:
        highest_known_pacer_case_id: The final PACER case ID.
        iteration: The current probe iteration number.
        jitter: The jitter value to apply.
        max_probe: Optional override for the geometric step cap. Defaults
            to ``settings.IQUERY_MAX_PROBE``. Callers with a smaller search range
            (e.g. the SCOTUS daemon) pass their own cap.

    Returns:
        The updated probe_iteration and the PACER case ID to lookup and
        the probe offset + jitter computed.
    """
    # Avoid applying jitter on the first iteration to speed up
    # the detection of new cases once courts catch up.
    jitter = 0 if iteration == 1 else jitter
    if max_probe is None:
        max_probe = cast("int", settings.IQUERY_MAX_PROBE)
    cap_iteration = int(math.log2(max_probe)) + 1
    if iteration < cap_iteration:
        offset = 2 ** (iteration - 1)
    else:
        offset = ((iteration - cap_iteration) + 1) * max_probe
    pacer_case_id_to_lookup = highest_known_pacer_case_id + offset + jitter
    return pacer_case_id_to_lookup, offset + jitter


def compute_blocked_court_wait(
    court_blocked_attempts: int,
    base_wait: int | None = None,
) -> tuple[int, int]:
    """Compute the wait time for the current attempt and the total accumulated seconds from previous attempts.

    Args:
        court_blocked_attempts: The current number of blocked attempts.
        base_wait: Base wait in seconds for the exponential backoff.
            Defaults to ``settings.IQUERY_COURT_BLOCKED_WAIT``.

    Returns:
        A tuple containing the wait time for the current attempt and the
        total accumulated seconds.
    """
    if base_wait is None:
        base_wait = settings.IQUERY_COURT_BLOCKED_WAIT  # type: ignore[assignment]

    current_wait_time = int(base_wait * 2 ** (court_blocked_attempts - 1))
    total_accumulated_time = base_wait * (2**court_blocked_attempts - 1)
    return current_wait_time, total_accumulated_time


class CycleChecker:
    """Keep track of a cycling list to determine each time it starts over.

    We plan to iterate over dockets that are ordered by a cycling court ID, so
    imagine if we had two courts, ca1 and ca2, we'd have rows like:

        docket: 1, court: ca1
        docket: 14, court: ca2
        docket: 15, court: ca1
        docket: xx, court: ca2

    In other words, they'd just go back and forth. In reality, we have about
    200 courts, but the idea is the same. This code lets us detect each time
    the cycle has started over, even if courts stop being part of the cycle,
    as will happen towards the end of the queryset.. For example, maybe ca1
    finishes, and now we just have:

        docket: x, court: ca2
        docket: y, court: ca2
        docket: z, court: ca2

    That's considered cycling each time we get to a new row.

    The way to use this is to just create an instance and then send it a
    cycling list of court_id's.

    Other fun requirements this hits:
     - No need to know the length of the cycle
     - No need to externally track the iteration count
    """

    def __init__(self) -> None:
        """Start on the first iteration with no courts seen."""
        self.court_counts: defaultdict = defaultdict(int)
        self.current_iteration: int = 1
        self.count_prev_iteration_courts: int = 0
        self.prev_iteration_courts: set = set()

    def check_if_cycled(self, court_id: str) -> bool:
        """Check if the cycle repeated.

        Args:
            court_id: The ID of the court

        Returns:
            True if the cycle started over, else False
        """
        self.court_counts[court_id] += 1

        if self.court_counts[court_id] == self.current_iteration:
            # Keep track of processed courts in last cycle
            self.prev_iteration_courts.add(court_id)
            return False
        # Finished cycle and court has been seen more times than the
        # iteration count. Bump the iteration count and return True.
        self.current_iteration += 1
        self.count_prev_iteration_courts = len(self.prev_iteration_courts)
        # Clear set of previous courts processed
        self.prev_iteration_courts.clear()
        # Add the first item for the new iteration,
        # when self.court_counts[court_id] != self.current_iteration
        self.prev_iteration_courts.add(court_id)
        return True


def is_long_appellate_document_number(
    document_number: str | int | None,
) -> bool:
    """Check whether this docket_number is longer than 9 digits, indicating that it comes from a court that doesn't use regular numbering.

    Args:
        document_number: The document number

    Returns:
        A boolean indicating whether this is a long appellate document number.
    """
    return isinstance(document_number, str) and len(document_number) >= 9


def get_iquery_pacer_courts_to_scrape() -> list[str]:
    """Retrieve all district and bankruptcy PACER courts for the iquery scraper.

    Returns:
        A list of Court IDs.
    """
    return list(
        Court.federal_courts.district_or_bankruptcy_pacer_courts()
        .exclude(
            in_use=False,
        )
        .values_list("pk", flat=True)
    )


def create_docket_entry_sequence_numbers(
    docket_entries: Sequence[Mapping[str, Any]], date_field: str = "date"
) -> list[str]:
    """Calculates the sequence numbers for a list of docket entries to allow consistent matching and merging.

    Args:
        docket_entries: A list of dictionaries, which must all include a
            "date" field with the `date` type.
        date_field: The date field to use for calculating the sequence numbers.

    Returns:
        A list of sequence numbers corresponding to the list of docket
        entries.
    """
    dates = [d[date_field].isoformat() for d in docket_entries]
    date_counts: dict[str, int] = {}
    sequence_numbers = []
    for entry_date in dates:
        i = date_counts.get(entry_date, 1)
        sequence_numbers.append(f"{entry_date}.{i:0>3}")
        date_counts[entry_date] = i + 1

    return sequence_numbers


def texas_js_court_id_to_court_id(js_court_id: str) -> str | None:
    """Translates a Juriscraper Texas court ID to a CourtListener Court ID.

    Args:
        js_court_id: The court ID extracted from Juriscraper.

    Returns:
        The corresponding Court ID or None if invalid.
    """
    if js_court_id == CourtID.SUPREME_COURT.value:
        return "tex"
    if js_court_id == CourtID.COURT_OF_CRIMINAL_APPEALS.value:
        return "texcrimapp"
    if js_court_id == CourtID.UNKNOWN.value:
        logger.error("Unknown court ID: %s", js_court_id)
        return None
    # Court of appeals
    appellate_number = str(int(js_court_id.removeprefix("texas_coa")))
    return f"txctapp{appellate_number}"


def texas_originating_court_to_court_id(
    court_data: TexasOriginatingCourt,
) -> str | None:
    """Attempts to translate Juriscraper Texas originating court data to a CourtListener Court ID.

    Args:
        court_data: The originating court data from Juriscraper.

    Returns:
        The matching Court ID or None if no court could be found.
    """
    match court_data["court_type"]:
        case CourtType.APPELLATE:
            return texas_js_court_id_to_court_id(court_data["court_id"])
        case CourtType.DISTRICT:
            district_number = court_data["district"]
            if district_number:
                if district_number > 1:
                    district_number = district_number + 1
                return f"texdistct{district_number}"
            return "texdistct"
        case CourtType.BUSINESS:
            return "texbizct"
        case CourtType.MUNICIPAL:
            return "texctyct"
        case CourtType.PROBATE:
            return "texprobct"
        case (
            CourtType.COUNTY
            | CourtType.JUSTICE
            | CourtType.SUPREME
            | CourtType.UNKNOWN
        ):
            return None
