"""Models for Florida docket entries and documents, and the ALTCHA challenge types for Florida's site."""

import base64
import hashlib
import logging
import struct
import time
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo
lazy from collections.abc import Callable

import httpx
import pghistory
from django.db import models
from django.urls import reverse
from juriscraper.state.florida.scraper import FLORIDA_API_BASE
from pydantic import BaseModel, Field

from cl.lib.decorators import document_model, retry
from cl.lib.model_helpers import CSVExportMixin
from cl.lib.models import AbstractDateTimeModel
from cl.search.state.shared import (
    AbstractStateDocument,
    CourtRefused,
    DocketEntryType,
)
from cl.settings import COURT_REQUEST_USER_AGENT
lazy from cl.lib.types import NonEmptyTuple

if TYPE_CHECKING:
    from datetime import date, datetime

logger = logging.getLogger(__name__)

__all__ = ["FloridaDocketEntry", "FloridaDocument"]

# Florida ACIS timestamps are stored in UTC; filing dates in storage paths
# should reflect the court's local calendar day.
# The Florida Supreme Court and all six appellate courts are located in cities
# that use Eastern Time as of 09/17/2026
FLORIDA_TIMEZONE = ZoneInfo("America/New_York")


def florida_local_date(value: datetime | None) -> date | None:
    """Convert a Florida ACIS timestamp to the court's local filing date.

    Args:
        value: A timezone-aware datetime as stored on FloridaDocketEntry,
            or None when the entry is undated.

    Returns:
        The date in Florida's timezone, or None.
    """
    if value is None:
        return None
    return value.astimezone(FLORIDA_TIMEZONE).date()


CHALLENGE_URL: str = urljoin(FLORIDA_API_BASE, "/altcha/challenge")
CHALLENGE_TIMEOUT: float = 30.0
SLOW_SOLVE_THRESHOLD_MS: float = 5_000


class AltchaData(BaseModel):
    """The API path of the document being requested.

    A solved token is only accepted for this path.

    Attributes:
        resource: The URL path of the document, without host or query.
    """

    resource: str

    @retry(
        (httpx.ConnectError, httpx.TimeoutException),
        tries=3,
        delay=1,
        backoff=2,
        logger=logger,
    )
    def fetch(self) -> AltchaChallenge | None:
        """Request a fresh challenge for `resource` from ACIS.

        Returns `None` when the endpoint answers 204, which means the gate is
        switched off and the document can be fetched with its bare URL.
        """
        response = httpx.get(
            CHALLENGE_URL,
            params={"resource": self.resource},
            headers={"User-Agent": COURT_REQUEST_USER_AGENT},
            timeout=CHALLENGE_TIMEOUT,
        )

        response.raise_for_status()

        if response.status_code == HTTPStatus.NO_CONTENT:
            return None

        return AltchaChallenge.model_validate_json(response.text)


class AltchaChallengeSolution(BaseModel):
    """The solution to an altcha proof-of-work challenge.

    Attributes:
        counter: The counter value whose derived key matched the prefix.
        derived_key: The full derived key for that counter, hex encoded.
        time: How long solving took, in milliseconds.
    """

    counter: int
    derived_key: str = Field(alias="derivedKey")
    time: float


class AltchaChallengeParameters(BaseModel):
    """Parameters of a proof-of-work challenge as issued by the ACIS API.

    Fields are declared in the order the server serializes them. The server's
    signature covers this object, so the token we send back has to reproduce
    it byte for byte.
    """

    algorithm: str
    cost: int
    data: AltchaData
    expiry: int = Field(alias="expiresAt")
    key_length: int = Field(alias="keyLength")
    key_prefix: str = Field(alias="keyPrefix")
    key_signature: str = Field(alias="keySignature")
    nonce: str
    salt: str


MAX_ATTEMPT_TIME: float = 30.0


class AltchaChallenge(BaseModel):
    """A proof-of-work challenge as returned by the ACIS challenge endpoint.

    Attributes:
        parameters: The challenge to solve.
        signature: The server's signature over `parameters`, echoed back
            unchanged in the token.
    """

    parameters: AltchaChallengeParameters
    signature: str

    def solve(self) -> AltchaChallengeSolution | None:
        """Brute-force the counter whose PBKDF2 key starts with the challenge's key prefix, the way the ACIS frontend does.

        The server chose the counter, so there is no bound to search up to;
        the loop gives up after `MAX_ATTEMPT_TIME` seconds and returns `None`.
        Only `PBKDF2/SHA-256` is supported; any other algorithm raises
        `NotImplementedError`.
        """
        if self.parameters.algorithm != "PBKDF2/SHA-256":
            raise NotImplementedError
        nonce_bytes = bytes.fromhex(self.parameters.nonce)
        salt_bytes = bytes.fromhex(self.parameters.salt)
        prefix_bytes = bytes.fromhex(self.parameters.key_prefix)
        start = time.monotonic()
        solution = None
        i = 0
        while time.monotonic() - start < MAX_ATTEMPT_TIME:
            candidate = hashlib.pbkdf2_hmac(
                "sha256",
                nonce_bytes + struct.pack(">I", i),
                salt_bytes,
                self.parameters.cost,
                self.parameters.key_length,
            )
            if candidate.startswith(prefix_bytes):
                solution = candidate
                break
            i += 1

        if solution is None:
            return None

        return AltchaChallengeSolution(
            counter=i,
            derivedKey=solution.hex(),
            time=(time.monotonic() - start) * 1_000,
        )


class AltchaChallengeResponse(BaseModel):
    """A solved challenge, ready to be encoded into the `altcha` query parameter of a document URL.

    Attributes:
        challenge: The challenge as received from the server.
        solution: Our answer to it.
    """

    challenge: AltchaChallenge
    solution: AltchaChallengeSolution

    def encode(self) -> str:
        """Serialize to the token the server expects: base64 of the compact JSON, using the server's own key names and key order so its signature over the challenge parameters still verifies."""
        return base64.b64encode(
            self.model_dump_json(by_alias=True).encode()
        ).decode()


@pghistory.track()
@document_model
class FloridaDocketEntry(AbstractDateTimeModel, CSVExportMixin):
    """Represents a docket entry in a Florida docket.

    Attributes:
        docket: The Docket this entry is associated with.
        date_filed: The filing date indicated by Florida ACIS
        date_submitted: Pulled directly from Florida results
        entry_type: Mirror of Juriscraper `DocketEntryType` enum.
        entry_type_raw: Value of `entry_type_raw` in Juriscraper results. Pulled from Florida API with no modification.
        entry_name: Pulled directly from Florida results
        description: Pulled directly from Florida results
        submitted_by: FK to the case party that submitted this document may be null if the party cannot be found.
        submitted_by_name: The name of the party that submitted this entry.
        status: Mapped from Florida's `entry_status` field. Can be "stricken",
            "vacated", or "docketed", or "unknown".
        docket_entry_uuid: Pulled directly from Florida results
    """

    STATUS_STRICKEN = 0
    STATUS_VACATED = 1
    STATUS_DOCKETED = 2
    STATUS_UNKNOWN = 3
    STATUS_CHOICES = (
        (STATUS_STRICKEN, "Stricken"),
        (STATUS_VACATED, "Vacated"),
        (STATUS_DOCKETED, "Docketed"),
        (STATUS_UNKNOWN, "Unknown"),
    )

    docket = models.ForeignKey(
        "search.Docket",
        on_delete=models.CASCADE,
        related_name="florida_docket_entries",
    )
    date_filed = models.DateTimeField(
        null=True,
        blank=True,
    )
    date_submitted = models.DateTimeField(
        null=True,
        blank=True,
    )
    entry_type = models.SmallIntegerField(
        choices=DocketEntryType.CHOICES, default=DocketEntryType.UNKNOWN
    )
    entry_type_raw = models.TextField(blank=True)
    entry_name = models.TextField(blank=True)
    description = models.TextField(blank=True)
    submitted_by = models.ForeignKey(
        "people_db.Party",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    submitted_by_name = models.TextField(blank=True)
    status = models.SmallIntegerField(
        choices=STATUS_CHOICES, default=STATUS_UNKNOWN
    )
    docket_entry_uuid = models.UUIDField()

    if TYPE_CHECKING:
        # pyrefly can't resolve the "search.Docket" string from this
        # submodule, so it doesn't add the docket_id column Django creates.
        docket_id: int

    class Meta:
        app_label = "search"
        ordering = ["-date_filed"]
        verbose_name_plural = "Florida Docket Entries"
        constraints = [
            models.UniqueConstraint(
                fields=["docket_entry_uuid", "docket"],
                name="unique_docket_entry_uuid_per_docket",
            )
        ]

    csv_columns = [
        "id",
        "date_filed",
        "date_submitted",
        "entry_type_raw",
        "entry_name",
        "description",
        "status",
        "submitted_by_name",
    ]

    @property
    def datetime_filed(self) -> datetime | None:
        """Return when the entry was filed, as ACIS timestamps it.

        date_filed already holds the time, so this only gives it the name
        the docket page reads for entries with a filing time: the page then
        shows it in the court's timezone, as it does for RECAP. Rendering
        date_filed directly would show the date in the server's timezone,
        a day early for entries filed shortly after midnight in Florida.
        """
        return self.date_filed

    @property
    def display_lines(self) -> list[str]:
        """Return the lines that show this entry: its name, its description, its status when it was stricken or vacated, and the party it was filed for.

        ACIS names an entry by its type and subtype, e.g. "Order - Order to
        Show Cause", and its description often repeats the subtype, so a
        description the name already ends with is left out. Every line is
        plain text from the court, so callers rendering HTML MUST escape it.
        """
        name = self.entry_name or self.entry_type_raw
        lines = [name]
        description = self.description.strip()
        if description and not name.endswith(description):
            # ACIS descriptions can span several lines, e.g. a disposition
            # followed by its citation.
            lines.extend(description.splitlines())
        if self.status in (self.STATUS_STRICKEN, self.STATUS_VACATED):
            lines.append(f"Status: {self.get_status_display()}")
        if self.submitted_by_name:
            lines.append(f"On behalf of: {self.submitted_by_name}")
        return [line.strip() for line in lines if line.strip()]

    def _get_local_date(self, field: str) -> str:
        """Return a timestamp field as Florida's calendar day, for the CSV export, matching the date the docket page shows."""
        local_date = florida_local_date(getattr(self, field))
        return local_date.isoformat() if local_date else ""

    def _get_readable_status(self, field: str) -> str:
        """Return the status label for the CSV export."""
        return self.get_status_display()

    def get_column_function(self) -> dict[str, Callable[[str], str]]:
        """Return the CSV export's formatter for each column that needs one.

        Timestamps are exported as Florida's calendar day, and the status by
        its label rather than its stored number.
        """
        return {
            "date_filed": self._get_local_date,
            "date_submitted": self._get_local_date,
            "status": self._get_readable_status,
        }


@pghistory.track()
@document_model
class FloridaDocument(
    AbstractDateTimeModel, AbstractStateDocument, CSVExportMixin
):
    """Represents an attachment to a Florida docket entry.

    An entry without attachments gets one empty placeholder document (no
    url or link_uuid), so its metadata can be indexed in ES, which indexes
    entries through their documents. See is_placeholder.

    Attributes:
        docket_entry: The Docket entry this document is associated with.
        content_type: The MIME type indicated by Florida ACIS
        document_name: The name of the document in Florida ACIS
        document_type: The type of the document in Florida ACIS
        link_uuid: The attachment link UUID retrieved from Florida ACIS. Used to generate document download URL.
        url: Download URL for attachment. Derived from uuid and link_uuid. Stored for safety.
    """

    docket_entry = models.ForeignKey(
        FloridaDocketEntry,
        on_delete=models.CASCADE,
        related_name="documents",
    )
    content_type = models.CharField(max_length=255, blank=True)
    document_name = models.TextField(blank=True)
    document_type = models.TextField(blank=True)
    link_uuid = models.UUIDField(null=True, blank=True)
    # Blank for placeholders, so model forms like the admin's can save them.
    url = models.URLField(max_length=250, blank=True)

    # url is left out: ACIS only serves it with a proof-of-work token, so it
    # is of no use to someone reading the export.
    csv_columns = [
        "id",
        "document_name",
        "document_type",
        "content_type",
        "sha1",
        "page_count",
        "file_size",
        "filepath_local",
        "filepath_ia",
        "ocr_status",
    ]

    @property
    def is_placeholder(self) -> bool:
        """Whether this is the empty document of an entry without attachments. Placeholders have no file to download and no page of their own; to find them in a query, filter on url=""."""
        return not self.url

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

        Formats the file path and OCR status the same way the RECAP, SCOTUS
        and Texas exports do.
        """
        return {
            "ocr_status": self._get_readable_ocr_status,
            "filepath_local": self._get_full_filepath_local,
        }

    def get_absolute_url(self) -> str:
        """Get the URL of the document's page.

        ACIS numbers neither documents nor attachments, so the page is keyed
        by link_uuid. The merger updates link_uuid when ACIS replaces a
        document's file, and the document's page moves with it. Callers should
        load docket_entry__docket to avoid a query.

        Documents without a link_uuid get an empty string.
        """
        if not self.link_uuid:
            return ""
        return reverse(
            "view_recap_document",
            kwargs={
                "docket_id": self.docket_entry.docket_id,
                # Rows built in memory can still hold the UUID as a string.
                "doc_num": str(self.link_uuid),
                "slug": self.docket_entry.docket.slug,
            },
        )

    def build_url(self) -> str | None:
        """Requests parameters for and computes the altcha proof-of-work token for Florida documents, returning the URL with the token appended.

        Raises:
            CourtRefused: When ACIS answers the challenge request with 403. A
                block on the shared challenge endpoint is the same transient
                refusal as one on the document, and is retried the same way.
        """
        scheme, netloc, path, params, query, fragment = urlparse(self.url)

        try:
            challenge = AltchaData(resource=path).fetch()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != HTTPStatus.FORBIDDEN:
                raise
            raise CourtRefused(
                type(self).__name__, self.pk, str(exc.request.url)
            ) from exc
        if challenge is None:
            return self.url
        solution = challenge.solve()
        if solution is None:
            logger.error(
                "Failed to solve Florida challenge within time limit for %s",
                self.url,
            )
            return None

        if solution.time > SLOW_SOLVE_THRESHOLD_MS:
            logger.warning(
                "Slow Florida challenge for %s: counter=%d cost=%d took %.0f ms",
                self.pk,
                solution.counter,
                challenge.parameters.cost,
                solution.time,
            )
        else:
            logger.info(
                "Solved Florida challenge for %s: counter=%d cost=%d in %.0f ms",
                self.pk,
                solution.counter,
                challenge.parameters.cost,
                solution.time,
            )

        token = AltchaChallengeResponse(
            challenge=challenge, solution=solution
        ).encode()

        query_dict = parse_qs(query)
        query_dict["altcha"] = [token]

        return urlunparse(
            (
                scheme,
                netloc,
                path,
                params,
                urlencode(query_dict, doseq=True),
                fragment,
            )
        )

    @classmethod
    def tmp_prefix(cls) -> str:
        """Prefix for temporary download files."""
        return "fl_"

    @classmethod
    def expected_extensions(cls) -> NonEmptyTuple[str]:
        """File extensions Florida ACIS is known to serve."""
        return ".pdf", ".tiff"

    @classmethod
    def extractable_extensions(cls) -> NonEmptyTuple[str]:
        """Extensions that can be sent to text extraction."""
        return (
            ".pdf",
            ".html",
            ".wpd",
            ".txt",
            ".tiff",
        )

    async def fetch_page_count(self) -> int | None:
        """Florida ACIS gives us the page count directly, so skip sending to the microservice."""
        return self.page_count

    class Meta:
        app_label = "search"
        ordering = ["link_uuid"]
        indexes = [
            models.Index(fields=["filepath_local"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["link_uuid", "docket_entry"],
                name="unique_link_uuid_per_docket_entry",
            )
        ]

    def path_date_filed(self) -> date | None:
        """ACIS entry timestamps are stored in UTC, so convert to Florida's local calendar day before it goes into the storage path."""
        return florida_local_date(self.docket_entry.date_filed)

    @property
    def description(self) -> str:
        """The document's short description: its name, or its entry's name when it has none. Not a database column, so it can't be used in queries."""
        return self.document_name or self.docket_entry.entry_name
