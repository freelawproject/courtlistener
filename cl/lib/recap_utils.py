"""Helpers for RECAP file names, storage paths, and Internet Archive URLs."""

import logging
import re
from pathlib import Path
lazy from collections.abc import Sequence
lazy from datetime import date

from django.conf import settings

logger: logging.Logger = logging.getLogger(__name__)

BASE_DOWNLOAD_URL = "https://www.archive.org/download"

# Path segment used in place of a filing date when the entry has none, so
# undated documents still get a stable, predictable storage path.
UNDATED_PATH_SEGMENT = "undated"


def get_bucket_name(court: str, pacer_case_id: str | int | None) -> str:
    """Make a case's Internet Archive bucket name, prefixed with ``dev`` in debug mode."""
    bucketlist = ["gov", "uscourts", court, str(pacer_case_id)]
    if settings.DEBUG is True:
        bucketlist.insert(0, "dev")
    return ".".join(bucketlist)


def format_path_date(value: date | None) -> str:
    """Render a filing date as a storage path segment.

    Args:
        value: The filing date, or None when the entry is undated.

    Returns:
        The ISO date (YYYY-MM-DD), or `UNDATED_PATH_SEGMENT` when None.
    """
    return value.isoformat() if value else UNDATED_PATH_SEGMENT


def make_recap_style_path(
    court_id: str,
    docket_id: int,
    segments: Sequence[str],
    ext: str,
    thumbs: bool = False,
) -> str:
    """Build a storage path in the RECAP layout for a non-PACER document.

    Courts that aren't in PACER (SCOTUS, state courts) have no pacer_case_id,
    so the CourtListener docket id takes its place in the bucket name:

        recap/gov.uscourts.<court_id>.<docket_id>/gov.uscourts.<court_id>.<docket_id>.<segments...><ext>

    Args:
        court_id: The court the docket belongs to.
        docket_id: The CourtListener docket id.
        segments: The dot-separated segments that follow the bucket name in
            the filename, e.g. the filing date and document number.
        ext: The file extension, including the leading dot.
        thumbs: Whether to build the thumbnail path instead.

    Returns:
        The path, relative to the bucket root.
    """
    root = "recap-thumbnails" if thumbs else "recap"
    bucket = get_bucket_name(court_id, docket_id)
    filename = ".".join([bucket, *segments]) + ext
    return str(Path(root) / bucket / filename)


def scotus_document_number_segments(
    document_number: int | None,
    attachment_number: int | None,
    document_pk: int | None,
) -> list[str]:
    """Render a SCOTUS document's numbers as path segments.

    Follows the RECAP convention: a missing document number becomes an empty
    segment and a missing attachment number becomes `0`. Either is unexpected
    for SCOTUS documents, so both are logged as errors for follow-up.

    Args:
        document_number: The document number on the SCOTUS docket page.
        attachment_number: The attachment number on the SCOTUS docket page.
        document_pk: The SCOTUSDocument pk, for the log message.

    Returns:
        The two segments, document number first.
    """
    if document_number is None:
        logger.error(
            "SCOTUSDocument %s has no document_number; using an empty "
            "segment in its storage path.",
            document_pk,
        )
    if attachment_number is None:
        logger.error(
            "SCOTUSDocument %s has no attachment_number; using 0 in its "
            "storage path.",
            document_pk,
        )
    return [
        "" if document_number is None else str(document_number),
        str(attachment_number or 0),
    ]


def get_docketxml_url(court: str, pacer_case_id: str) -> str:
    """Make the download URL of a case's docket XML."""
    return "{}/{}/{}".format(
        BASE_DOWNLOAD_URL,
        get_bucket_name(court, pacer_case_id),
        get_docket_filename(court, pacer_case_id, "xml"),
    )


def get_docketxml_url_from_path(path: str) -> str:
    """Similar to above, but uses path of single file to figure out the rest.

    E.g. this:
        /home/mlissner/Programming/intellij/courtlistener/cl/assets/media/recap/gov.uscourts.wyd.16083.docket.xml
    Becomes this:
        https://www.archive.org/download/gov.uscourts.wyd.16083/gov.uscourts.wyd.16083.docket.xml
        https://www.archive.org/download/gov/gov.uscourts.akd.23118.docket.xml
    """
    filename = path.rsplit("/", 1)[-1]
    bucket = ".".join(filename.split(".")[0:4])
    return f"{BASE_DOWNLOAD_URL}/{bucket}/{filename}"


def get_ia_document_url_from_path(
    path: str, document_number: int, attachment_number: int
) -> str:
    """Make an IA URL based on the download path of an item."""
    filename = path.rsplit("/", 1)[-1]
    bucket = ".".join(filename.split(".")[0:4])
    return f"{BASE_DOWNLOAD_URL}/{bucket}/{bucket}.{document_number}.{attachment_number}.pdf"


def get_local_document_url_from_path(
    path: str, document_number: int, attachment_number: int
) -> str:
    """Make a path to a local copy of a PDF."""
    filename = path.rsplit("/", 1)[-1]
    bucket = ".".join(filename.split(".")[0:4])
    return f"{bucket}.{document_number}.{attachment_number}.pdf"


def get_pdf_url(court: str, pacer_case_id: str, filename: str) -> str:
    """Make the download URL of a file in a case's bucket."""
    return f"{BASE_DOWNLOAD_URL}/{get_bucket_name(court, pacer_case_id)}/{filename}"


def get_docket_filename(
    court: str, pacer_case_id: str | None, ext: str
) -> str:
    """Make a case's docket file name with the given extension."""
    return ".".join(
        [
            "gov",
            "uscourts",
            court,
            str(pacer_case_id),
            f"docket.{ext}",
        ]
    )


def get_document_filename(
    court: str,
    pacer_case_id: str | None,
    document_number: str,
    attachment_number: int | None,
) -> str:
    """Make a document's PDF file name, using 0 when there is no attachment number."""
    return ".".join(
        [
            "gov",
            "uscourts",
            court,
            str(pacer_case_id),
            str(document_number),
            str(attachment_number or 0),
            "pdf",
        ]
    )


PAGINATION_RE: re.Pattern[str] = re.compile(r"\b(?:Page|Pg)\s+\d+", re.I)
PAGINATION_COLON_RE: re.Pattern[str] = re.compile(r"\bPage:\s*\d+\b", re.I)
PAGINATION_PAGE_ID_RE: re.Pattern[str] = re.compile(
    r"\bPageID\s+#:\s*\d+\b", re.I
)
PAGINATION_OF: re.Pattern[str] = re.compile(r"^\d+\s+of\s+\d+$", re.I)


def is_page_line(line: str) -> bool:
    """Detect if a line is a page-number marker.

    Args:
        line: A single textual line extracted from a PDF.

    Returns:
        True if the line matches "Page X of Y" or "Page: X"; False otherwise.
    """
    return bool(
        PAGINATION_RE.search(line)
        or PAGINATION_COLON_RE.search(line)
        or PAGINATION_PAGE_ID_RE.search(line)
        or PAGINATION_OF.search(line)
    )


def is_doc_common_header(line: str) -> bool:
    """Identify common header/footer lines that should be ignored.

    Args:
        line: A line extracted from a PDF.

    Returns:
        True if the line is empty, begins with common header starters, or
        matches pagination, filing, date/time, or "Received" patterns. False otherwise.
    """
    bad_starters = (
        "Appellate",
        "Appeal",
        "Case",
        "Desc",
        "Document",
        "Entered",
        "Main Document",
        "Page",
        "Received:",
        "USCA",
    )
    doc_filed_re = re.compile(r"\b(Filed|Date Filed)\b")
    date_re = re.compile(r"\b\d{2}/\d{2}/(?:\d{2}|\d{4})\b")
    time_re = re.compile(r"\b\d{2}:\d{2}:\d{2}\b")
    received_re = re.compile(r"\bReceived:\s*\d{2}/\d{2}/\d{2}(?:\d{2})?\b")

    if not line:
        return True
    if line.startswith(bad_starters):
        return True
    if (
        PAGINATION_RE.search(line)
        or PAGINATION_COLON_RE.search(line)
        or doc_filed_re.search(line)
        or date_re.search(line)
        or time_re.search(line)
        or received_re.search(line)
    ):
        return True
    return False


def needs_ocr(content: str, page_count: int | None = None) -> bool:
    """Determines if OCR is needed for a PACER PDF.

    Every document in PACER (pretty much) has the case number written on the
    top of every page. This is a great practice, but it means that to test if
    OCR is needed, we need to remove this text and see if anything is left. The
    line usually looks something like:

        Case 2:06-cv-00376-SRW Document 1-2 Filed 04/25/2006 Page 1 of 1
        Appeal: 15-1504 Doc: 6 Filed: 05/12/2015 Pg: 1 of 4
        Appellate Case: 14-3253 Page: 1 Date Filed: 01/14/2015 Entry ID: 4234486
        USCA Case #16-1062 Document #1600692 Filed: 02/24/2016 Page 1 of 3
        USCA11 Case: 21-12355 Date Filed: 07/13/202 Page: 1 of 2

    Some bankruptcy cases also have two-line headers due to the document
    description being in the header. That means the second line often looks
    like:

        Page 1 of 90
        Main Document Page 1 of 16
        Document     Page 1 of 12
        Invoices Page 1 of 57
        A - RLF Invoices Page 1 of 83
        Final Distribution Report Page 1 of 5

    This function first checks for valid content lines between pages. If there
    is no content, or it’s too short, we can say that at least that page
    requires OCR, so this method returns True.

    For example, with a CHARS_THRESHOLD_OCR_PER_PAGE of 200, the following document will
    return True.

    Case: 08-9007   Document: 00115928542   Page: 1   Date Filed: 07/30/2009   Entry ID: 5364336
    Line 1
    Case: 08-9007   Document: 00115928542   Page: 2   Date Filed: 07/30/2009   Entry ID: 5364336
    Line 1

    - Character-per-page threshold: If `page_count` is provided,
    normalize the content (remove extra spaces/newlines) and divide the
    character count by the number of pages. If the result is less than
    `CHARS_THRESHOLD_OCR_PER_PAGE`, OCR is needed.

    As a fallback it removes these common headers so that if no text remains,
    we can be sure that the PDF needs OCR.

    Args:
        content: The text content to check if OCR is needed.
        page_count: The number of pages of the document.

    Returns:
        True if OCR is needed, False otherwise.
    """
    lines = (ln.strip() for ln in content.splitlines())
    in_page = False
    other_content_chars_count = 0
    saw_any_page = False
    content_in_page = ""
    for line in lines:
        if is_page_line(line):
            if (
                in_page
                and other_content_chars_count
                < settings.CHARS_THRESHOLD_OCR_PER_PAGE
                and "Exhibit" not in content_in_page
            ):
                # If we reached the end of a page and the amount of non-header
                # content is below the configured threshold, then this page
                # likely needs OCR.
                # Exception: if the page contains the word "Exhibit", we assume
                # it may be a valid exhibit cover page with little text, so we
                # do not flag it for OCR.
                return True
            in_page = True
            saw_any_page = True
            other_content_chars_count = 0
            content_in_page = ""
            continue

        if not in_page:
            continue

        # inside a page, count only non-common header lines
        if not is_doc_common_header(line):
            cleaned_line = "".join(line.split())
            content_in_page += " " + cleaned_line
            chars_in_line = len(cleaned_line)
            other_content_chars_count += chars_in_line

    # end of document, close the trailing page
    if (
        in_page
        and other_content_chars_count < settings.CHARS_THRESHOLD_OCR_PER_PAGE
    ):
        return True

    # If page_count is provided, use it to evaluate whether the document
    # requires OCR. If the average number of characters per page is less than
    # CHARS_THRESHOLD_OCR_PER_PAGE, then OCR may be required.
    if page_count is not None:
        cleaned_content = "".join(content.split())
        avg_chars_per_page = len(cleaned_content) / max(page_count, 1)
        if avg_chars_per_page < settings.CHARS_THRESHOLD_OCR_PER_PAGE:
            return True

    # If no pages were found, fall back to the regular behavior of checking whether
    # any content remains after removing common headers.
    if not saw_any_page:
        for line in content.splitlines():
            if not is_doc_common_header(line.strip()):
                return False
        return True

    return False
