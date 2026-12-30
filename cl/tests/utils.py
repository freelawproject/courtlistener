from datetime import date, datetime

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.http import (
    HttpHeaders,  # type: ignore[attr-defined]
    HttpResponse,
)
from django.test import AsyncClient
from django.utils.encoding import force_bytes
from django.utils.http import urlencode
from requests import Response
from rest_framework.authtoken.models import Token
from rest_framework.test import APIRequestFactory
from selenium.webdriver.support import expected_conditions as EC
lazy from selenium.webdriver.remote.webelement import WebElement
lazy from selenium.webdriver.support.wait import WebDriverWait

from cl.recap.factories import (
    ACMSAttachmentFactory,
    ACMSAttachmentPageFactory,
    DocketDataFactory,
    DocketEntryDataFactory,
)


class AsyncAPIClient(AsyncClient, APIRequestFactory):
    def credentials(self, **kwargs):
        """Sets headers that will be used on every outgoing request."""
        self._credentials = [
            (k.encode("latin1"), v.encode("latin1"))
            for k, v in HttpHeaders(kwargs).items()
        ]

    async def get(self, path, data=None, **extra):
        r = {
            "QUERY_STRING": urlencode(data or {}, doseq=True),
        }
        if not data and "?" in path:
            # Fix to support old behavior where you have the arguments in the
            # url. See #1461.
            query_string = force_bytes(path.split("?")[1])
            query_string = query_string.decode("iso-8859-1")
            r["QUERY_STRING"] = query_string
        r.update(extra)
        return await self.generic("GET", path, **r)

    async def post(
        self, path, data=None, format=None, content_type=None, **extra
    ):
        data, content_type = self._encode_data(data, format, content_type)
        return await self.generic("POST", path, data, content_type, **extra)

    async def put(
        self, path, data=None, format=None, content_type=None, **extra
    ):
        data, content_type = self._encode_data(data, format, content_type)
        return await self.generic("PUT", path, data, content_type, **extra)

    async def patch(
        self, path, data=None, format=None, content_type=None, **extra
    ):
        data, content_type = self._encode_data(data, format, content_type)
        return await self.generic("PATCH", path, data, content_type, **extra)

    async def delete(
        self, path, data=None, format=None, content_type=None, **extra
    ):
        data, content_type = self._encode_data(data, format, content_type)
        return await self.generic("DELETE", path, data, content_type, **extra)

    async def options(
        self, path, data=None, format=None, content_type=None, **extra
    ):
        data, content_type = self._encode_data(data, format, content_type)
        return await self.generic("OPTIONS", path, data, content_type, **extra)

    async def generic(
        self,
        method,
        path,
        data="",
        content_type="application/octet-stream",
        secure=False,
        **extra,
    ):
        # Only set CONTENT_TYPE in extra when the body is empty. When data is
        # non-empty, AsyncRequestFactory.generic already adds the content-type
        # header from the positional argument; passing it again via extra
        # would duplicate the header since Django 6.0.4 normalizes
        # ``CONTENT_TYPE`` → ``content-type`` (CVE-2026-3902 patch), producing
        # ``application/json,application/json`` and a DRF 415 response and some
        # tests to fail.
        if content_type is not None and not data:
            extra["CONTENT_TYPE"] = str(content_type)

        return await super().generic(
            method, path, data, content_type, secure, **extra
        )

    async def request(self, **kwargs):
        # Ensure that any credentials set get added to every request.
        if hasattr(self, "_credentials"):
            kwargs.get("headers", []).extend(self._credentials)
        return await super().request(**kwargs)


def make_client(user_pk: int) -> AsyncAPIClient:
    user = User.objects.get(pk=user_pk)
    token, created = Token.objects.get_or_create(user=user)  # type: ignore[attr-defined]
    token_header = f"Token {token}"
    client = AsyncAPIClient()
    client.credentials(HTTP_AUTHORIZATION=token_header)
    return client


def make_session_client(user_pk: int) -> AsyncAPIClient:
    # Use for endpoints that only accept session authentication
    user = User.objects.get(pk=user_pk)
    client = AsyncAPIClient()
    client.force_login(user)
    return client


def parse_csp(response: HttpResponse) -> dict[str, list[str]]:
    """Parses a response's CSP header into a dict of directives.

    Args:
        response: A response carrying a Content-Security-Policy header.

    Returns:
        A dict mapping each directive name to its list of values. A
        valueless directive, like upgrade-insecure-requests, maps to an empty list.
    """
    header = response.headers["Content-Security-Policy"]
    directives = {}
    for directive in header.split(";"):
        name, _, values = directive.strip().partition(" ")
        directives[name] = values.split()
    return directives


def get_with_wait(
    wait: WebDriverWait,
    locator: tuple[str, str],
) -> WebElement:
    """Get an element from a selenium browser without all the rigamarole.

    Args:
        wait: A webdriver wait for a bparticular browser instance
        locator: A two-string tuple that identifies the type of lookup and
            the lookup string for the lookup. For example, it might be:
            (By.TAG_NAME, "body")

    Returns:
        A webelement if it can be found during the wait.
    """
    return wait.until(EC.presence_of_element_located(locator))


class MockResponse(Response):
    """Mock a Request Response."""

    def __init__(
        self,
        status_code,
        content=None,
        reason=None,
        url=None,
        mock_raw=None,
        raw=None,
    ):
        self.status_code = status_code
        self._content = content
        self.reason = reason
        self.url = url
        self.encoding = None
        self._content_consumed = None
        self.raw = raw
        # Mock response raw content if not provided for stream=True requests.
        if mock_raw is True:
            file_stream = ContentFile("OK")
            self.raw = file_stream


class MockACMSDocketReport:
    def __init__(self, court_id):
        pass

    def _parse_text(self, json):
        acms_data = DocketDataFactory(
            court_id="ca2",
            appeal_from="Department of Justice",
            case_name="Ascent Pharmaceuticals, Inc. v. United States Drug Enforcement Administration",
            case_type_information="Agency, Non-Immigration Petition for Review",
            date_filed=date(2023, 10, 2),
            docket_number="23-6364",
            fee_status="IFP Granted",
            originating_court_information={
                "identifier": "DOJ",
                "name": "Department of Justice",
            },
            pacer_case_id="9f5ae37f-c44e-4194-b075-3f8f028559c4",
            parties=[
                {
                    "attorneys": [
                        {
                            "contact": "Email: won.shin@usdoj.gov\nUnited States Attorney's Office for the Southern District of New York\nOne Saint Andrew's Plaza\nNew York, NY 10007",
                            "name": "Won S. Shin, Assistant U.S. Attorney",
                            "roles": ["US Attorney"],
                        }
                    ],
                    "name": "UNITED STATES OF AMERICA",
                    "type": "AppelleeUSA",
                },
                {
                    "attorneys": [
                        {
                            "contact": "Direct: 212-571-5500\nEmail: jschneider@rssslaaw.com\nRothman, Schneider, Soloway & Stern, LLP\n100 Lafayette Street\nSuite 501\nNew York, NY 10013",
                            "name": "Jeremy Schneider, -",
                            "roles": ["CJA Appointment"],
                        }
                    ],
                    "name": "MUSTAPHA RAJI",
                    "type": "Appellant",
                    "unparsed": [
                        "\u00a0\u00a0\u00a0\u00a0AKA Sealed Defendant 1, "
                    ],
                },
            ],
            docket_entries=[
                DocketEntryDataFactory(
                    date_filed=datetime(2023, 10, 2, 0, 0, 0),
                    date_entered=datetime(2023, 10, 2, 11, 20, 0),
                    description="<p>DISTRICT COURT JUDGMENT, dated 09/19/2023, RECEIVED. [Entered: 10/02/2023 11:20 AM]</p>",
                    pacer_doc_id="0d24550b-3761-ee11-be6e-001dd804e087",
                    document_number=2,
                    page_count=8,
                ),
                DocketEntryDataFactory(
                    date_filed=datetime(2023, 10, 3, 0, 0, 0),
                    date_entered=datetime(2023, 10, 3, 11, 21, 0),
                    description="<p><strong>Emergency MOTION</strong> Circuit Rule 27-3 Certificate [Entered: 10/02/2023 11:21 PM]</p>",
                    pacer_doc_id="69e338d7-f947-f011-877a-001dd803d7d3",
                    document_number=3,
                    page_count=5,
                ),
                DocketEntryDataFactory(
                    date_filed=datetime(2023, 10, 2, 0, 0, 0),
                    date_entered=datetime(2023, 10, 2, 11, 17, 0),
                    description="<p>NOTICE OF CRIMINAL APPEAL, with district court docket, on behalf of Appellant Mustapha Raji, FILED. [Entered: 10/02/2023 11:17 AM]</p>",
                    pacer_doc_id="46de54cd-3561-ee11-be6e-001dd804e087",
                    document_number=1,
                    page_count=18,
                ),
                DocketEntryDataFactory(
                    date_filed=datetime(2023, 10, 1, 0, 0, 0),
                    date_entered=datetime(2023, 10, 1, 0, 0, 0),
                    description="<p><strong>MOTION</strong> [Entered: 10/01/2023 11:17 AM]</p>",
                    pacer_doc_id="b7607114-058e-ee11-8179-001dd804e4bd",
                    document_number=None,
                    page_count=0,
                ),
                DocketEntryDataFactory(
                    date_filed=datetime(2023, 10, 2, 0, 0, 0),
                    date_entered=datetime(2023, 10, 2, 0, 0, 0),
                    description="<p><strong>MOTION</strong> [Entered: 10/02/2023 11:17 AM]</p>",
                    pacer_doc_id="c5f76179-dd92-ee11-8179-001dd804e087",
                    document_number=None,
                    page_count=0,
                ),
                DocketEntryDataFactory(
                    date_filed=datetime(2023, 10, 4, 0, 0, 0),
                    date_entered=datetime(2023, 10, 4, 0, 0, 0),
                    description="<p><strong>MOTION</strong> [Entered: 10/04/2023 11:17 AM]</p>",
                    pacer_doc_id="f50a3a31-dc92-ee11-8179-001dd804ed2e",
                    document_number=None,
                    page_count=0,
                ),
            ],
        )
        self.data = acms_data


class MockACMSAttachmentPage:
    def __init__(self, court_id):
        pass

    def _parse_text(self, json):
        self.data = ACMSAttachmentPageFactory(
            entry_number=3,
            description="NOTICE OF CRIMINAL APPEAL, on behalf of Appellant Mustapha Raji, OPENED. [Entered: 10/02/2023 11:23 AM]",
            pacer_case_id="9f5ae37f-c44e-4194-b075-3f8f028559c4",
            pacer_doc_id="7fae3c58-1ced-ee11-904c-001dd83058b7",
            date_filed=date(2023, 10, 2),
            date_end=date(2023, 10, 2),
            attachments=[
                ACMSAttachmentFactory(
                    attachment_number=1,
                    description="T-1080 Form",
                    pacer_doc_id="7fae3c58-1ced-ee11-904c-001dd83058b7",
                    page_count=1,
                    acms_document_guid="ea52cd72-1ced-ee11-904d-001dd8306e7a",
                    cost=0.1,
                    permission="Public",
                    file_size=1330,
                    date_filed=date(2024, 3, 28),
                ),
                ACMSAttachmentFactory(
                    attachment_number=2,
                    description="Affidavit",
                    pacer_doc_id="7fae3c58-1ced-ee11-904c-001dd83058b7",
                    page_count=3,
                    acms_document_guid="d1f94280-1ced-ee11-904d-001dd83065dd",
                    cost=0.3,
                    permission="Public",
                    file_size=337,
                    date_filed=date(2024, 3, 28),
                ),
                ACMSAttachmentFactory(
                    attachment_number=3,
                    description="Exhibit",
                    pacer_doc_id="7fae3c58-1ced-ee11-904c-001dd83058b7",
                    page_count=2,
                    acms_document_guid="b6a2a618-1ded-ee11-904d-001dd830668f",
                    cost=0.2,
                    permission="Public",
                    file_size=112,
                    date_filed=date(2024, 3, 28),
                ),
            ],
        )
