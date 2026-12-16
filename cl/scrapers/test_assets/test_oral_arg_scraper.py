from datetime import date, datetime
from pathlib import Path
from typing import override

from django.conf import settings
from juriscraper.OralArgumentSite import OralArgumentSite


class Site(OralArgumentSite):
    def __init__(self):
        super().__init__()
        self.court_id = self.__module__
        self.url = "http://test"
        self.mock_url = str(
            settings.INSTALL_ROOT
            / "cl/scrapers/test_assets/test_oral_arg_site.xml"
        )
        self.method = "LOCAL"

    @override
    def _get_download_urls(self) -> list[str]:
        path = "//url/text()"
        return [
            str(Path(settings.MEDIA_ROOT) / "test" / "audio" / url)
            for url in self.html.xpath(path)
        ]

    @override
    def _get_case_names(self) -> list[str]:
        path = "//name/text()"
        return list(self.html.xpath(path))

    @override
    def _get_case_dates(self) -> list[date | None]:
        path = "//date/text()"
        return [
            datetime.strptime(date_string, "%Y/%m/%d").date()
            for date_string in self.html.xpath(path)
        ]

    @override
    def _get_docket_numbers(self) -> list[str] | None:
        path = "//docket_number/text()"
        return list(self.html.xpath(path))
