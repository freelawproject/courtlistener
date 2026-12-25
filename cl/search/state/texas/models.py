"""Models unique to Texas dockets."""

import logging
from pathlib import PurePosixPath
from typing import IO, TYPE_CHECKING
lazy from collections.abc import Callable

import pghistory
from django.db import models
from django.urls import reverse
from model_utils import FieldTracker

from cl.corpus_importer.state.texas.utils import is_missing_file_page
from cl.lib.decorators import document_model
from cl.lib.model_helpers import CSVExportMixin
from cl.lib.models import AbstractDateTimeModel
from cl.search.state.shared import (
    AbstractStateDocument,
    ProcessingError,
)
lazy from cl.lib.types import NonEmptyTuple

__all__ = ["TexasDocketEntry", "TexasDocument"]

logger = logging.getLogger(__name__)


@pghistory.track()
@document_model
class TexasDocketEntry(AbstractDateTimeModel, CSVExportMixin):
    """Represents a docket entry in a Texas docket.

    Attributes:
        docket: The Docket this entry is associated with.
        appellate_brief: Whether this entry appears in the
            "Appellate Brief" table in TAMES.
        description: For appellate brief events, a short description of
            the brief.
        remarks: Field unique to the Texas Supreme Court allowing
            commentary and notes on the entry.
        disposition: Text indicating whether a motion was dismissed, denied,
            or granted.
        date_filed: The date that TAMES indicates this entry was filed.
        entry_type: The type of entry from TAMES.
        sequence_number: CL-generated field to keep entries in the same
            order they appear in TAMES. Concatenation of filing date (in ISO format)
            and the index in the TAMES table.
    """

    docket = models.ForeignKey(
        "search.Docket",
        on_delete=models.CASCADE,
    )
    appellate_brief = models.BooleanField(default=False)
    description = models.TextField(blank=True)
    remarks = models.TextField(blank=True)
    disposition = models.TextField(blank=True)
    date_filed = models.DateField(
        null=True,
        blank=True,
    )
    entry_type = models.TextField()
    sequence_number = models.CharField(
        max_length=16,
    )
    es_rd_field_tracker = FieldTracker(
        fields=[
            "entry_type",
            "disposition",
            "date_filed",
        ]
    )

    if TYPE_CHECKING:
        # pyrefly can't resolve the "search.Docket" string from this
        # submodule, so it doesn't add the docket_id column Django creates.
        docket_id: int

    class Meta:
        # Django can't reliably determine what app a model belongs to if it's
        # in a submodule
        # See: https://stackoverflow.com/a/20283983/22035917
        app_label = "search"
        ordering = ["-sequence_number"]
        # verbose_name_plural = "Texas Docket Entries"

    csv_columns = [
        "id",
        "date_filed",
        "sequence_number",
        "entry_type",
        "description",
        "disposition",
        "remarks",
        "appellate_brief",
    ]

    @property
    def display_lines(self) -> list[str]:
        """Return the lines that show this entry: its type, its description, and its disposition and remarks when TAMES lists them.

        The docket page and the docket alert emails both show an entry this
        way. Every line is plain text from the court, so callers rendering
        HTML MUST escape it.
        """
        lines = [self.entry_type, self.description]
        if self.disposition:
            lines.append(f"Disposition: {self.disposition}")
        if self.remarks:
            lines.append(f"Remarks: {self.remarks}")
        return [line for line in lines if line]


@pghistory.track()
@document_model
class TexasDocument(
    AbstractDateTimeModel, AbstractStateDocument, CSVExportMixin
):
    """Represents an attachment to a Texas docket entry.

    Attributes:
        docket_entry: The Docket this document is associated with.
        description: The description of this file in TAMES.
        media_id: The MediaID parameter from the download URL that TAMES
            provided. Used to perform document merging.
        media_version_id: The MediaVersionID parameter from the download
            URL that TAMES provided. Used to perform document merging.
        url: The download URL that TAMES provided for this document.
    """

    # Not a model field - merge_texas_document sets this transiently on a
    # document whose file will be downloaded, so the ES signal processor
    # doesn't percolate it before its text is extracted. Declared here only
    # so the type checker knows the attribute exists.
    skip_percolator_request: bool

    docket_entry = models.ForeignKey(
        TexasDocketEntry, on_delete=models.CASCADE
    )
    description = models.TextField(blank=True)
    media_id = models.UUIDField()
    media_version_id = models.UUIDField()
    es_rd_field_tracker = FieldTracker(
        fields=[
            "docket_entry_id",
            "description",
            "plain_text",
            "page_count",
            "filepath_local",
        ]
    )

    csv_columns = [
        "id",
        "description",
        "url",
        "sha1",
        "page_count",
        "file_size",
        "filepath_local",
        "filepath_ia",
        "ocr_status",
    ]

    def _get_readable_ocr_status(self, field: str) -> str:
        """Return the OCR status label for the CSV export."""
        return self.get_ocr_status_display()

    def _get_full_filepath_local(self, field: str) -> str:
        """Return the file's full storage URL for the CSV export, or an empty string when there's no file."""
        if self.filepath_local:
            return f"https://storage.courtlistener.com/{self.filepath_local}"
        return ""

    def get_column_function(self) -> dict[str, Callable[[str], str]]:
        """Return the CSV export's formatter for each column that needs one.

        Formats the file path and OCR status the same way the RECAP and
        SCOTUS exports do.
        """
        return {
            "ocr_status": self._get_readable_ocr_status,
            "filepath_local": self._get_full_filepath_local,
        }

    def get_absolute_url(self) -> str:
        """Get the URL of the document's page.

        TAMES numbers neither documents nor attachments, so the page is keyed
        by media_id, which stays the same when TAMES posts a new version of
        the file. Callers should load docket_entry__docket to avoid a query.

        Documents without a media_id get an empty string.
        """
        if not self.media_id:
            return ""
        return reverse(
            "view_recap_document",
            kwargs={
                "docket_id": self.docket_entry.docket_id,
                # Rows built in memory can still hold the UUID as a string.
                "doc_num": str(self.media_id),
                "slug": self.docket_entry.docket.slug,
            },
        )

    @property
    def is_available(self) -> bool:
        """Whether the document has a local file."""
        return bool(self.filepath_local)

    @property
    def file_extension(self) -> str:
        """Return the stored file's extension in lowercase, like ".pdf", or an empty string when there's no file."""
        return PurePosixPath(self.filepath_local.name or "").suffix.lower()

    @property
    def has_valid_pdf(self) -> bool:
        """Whether the document has a local file that is a PDF.

        TAMES also serves HTML, WordPerfect and MP3 files, which can't be
        shown as a PDF or thumbnailed.
        """
        return self.is_available and self.file_extension == ".pdf"

    @classmethod
    def tmp_prefix(cls) -> str:
        """Prefix for temporary download files."""
        return "texas_"

    @classmethod
    def expected_extensions(cls) -> NonEmptyTuple[str]:
        """File extensions TAMES is known to serve."""
        return ".pdf", ".html", ".wpd", ".mp3"

    @classmethod
    def extractable_extensions(cls) -> NonEmptyTuple[str]:
        """Extensions that can be sent to text extraction."""
        return ".pdf", ".html", ".wpd"

    def validate_file(self, content: IO[bytes], extension: str) -> int | None:
        """Flag downloads where TAMES returned its "missing file" HTML page instead of the document, so the bad URL isn't retried."""
        if extension == ".html":
            content.seek(0, 2)
            file_size = content.tell()
            content.seek(0)
            if file_size <= 25_000:
                full_content = content.read()
                content.seek(0)
                if is_missing_file_page(full_content):
                    logger.warning(
                        "Texas document download: TexasDocument %s at %s returned a missing file page.",
                        self.pk,
                        self.url,
                    )
                    return ProcessingError.BAD_URL
        return None

    class Meta:
        app_label = "search"
        indexes = [
            models.Index(fields=["media_id"]),
            models.Index(fields=["filepath_local"]),
        ]
        unique_together = [["docket_entry", "media_id"]]
