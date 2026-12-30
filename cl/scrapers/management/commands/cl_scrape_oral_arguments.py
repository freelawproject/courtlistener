"""Scrape and save new oral argument audio from court sites with Juriscraper."""

from datetime import date
from typing import TypedDict

from asgiref.sync import async_to_sync, sync_to_async
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils.encoding import force_bytes
from juriscraper.lib.string_utils import CaseNameTweaker
lazy from juriscraper.AbstractSite import AbstractSite
lazy from juriscraper.OralArgumentSite import OralArgumentSiteItem

from cl import settings
from cl.audio.dispatch import dispatch_process_audio_file
from cl.audio.models import Audio
from cl.lib.command_utils import logger
from cl.lib.crypto import sha1
from cl.lib.import_lib import get_scotus_judges
from cl.lib.string_utils import trunc
from cl.people_db.lookup_utils import lookup_judges_by_messy_str
from cl.scrapers.management.commands import cl_scrape_opinions
from cl.scrapers.utils import (
    check_duplicate_ingestion,
    get_extension,
    update_or_create_docket,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.models import Court, Docket
lazy from cl.scrapers.DupChecker import DupChecker

cnt = CaseNameTweaker()


class _OAItemDict(TypedDict):
    docket: Docket
    audio_file: Audio


@transaction.atomic
def save_everything(
    items: _OAItemDict,
    backscrape: bool = False,
) -> None:
    """Save a scraped docket and its audio file, then add the matching judges to the panel.

    SCOTUS panels come from the justices sitting on the argument date;
    other panels are looked up from the audio's judges string.
    """
    docket, af = items["docket"], items["audio_file"]
    docket.save()
    af.docket = docket
    af.save()
    candidate_judges = []
    if af.docket.court_id != "scotus":
        if af.judges:
            candidate_judges = async_to_sync(lookup_judges_by_messy_str)(
                af.judges, docket.court.pk, af.docket.date_argued
            )
    else:
        candidate_judges = get_scotus_judges(af.docket.date_argued)

    for candidate in candidate_judges:
        af.panel.add(candidate)


@transaction.atomic
def make_objects(
    item: OralArgumentSiteItem,
    court: Court,
    sha1_hash: str,
    content: bytes,
) -> tuple[Docket, Audio]:
    """Build a docket and an unsaved audio file from a scraped item.

    The docket is updated or created, and the audio's content is stored in
    its original file field without saving the audio.

    Returns:
        The docket and the audio file.
    """
    blocked = item["blocked_statuses"]
    if blocked:
        date_blocked = date.today()
    else:
        date_blocked = None

    case_name_short = item.get("case_name_shorts") or cnt.make_case_name_short(
        item["case_names"]
    )

    docket = update_or_create_docket(
        case_name=item["case_names"],
        case_name_short=case_name_short,
        court=court,
        docket_number=item.get("docket_numbers", ""),
        source=Docket.SCRAPER,
        from_harvard=False,
        blocked=blocked,
        date_blocked=date_blocked,
        date_argued=item["case_dates"],
    )

    audio_file = Audio(
        docket=docket,
        judges=item.get("judges", ""),
        source=item.get("cluster_source") or ClusterSources.COURT_WEBSITE,
        case_name=item["case_names"],
        case_name_short=case_name_short,
        sha1=sha1_hash,
        download_url=item["download_urls"],
        blocked=blocked,
        date_blocked=date_blocked,
    )

    cf = ContentFile(content)
    extension = get_extension(content)
    if extension not in [".mp3", ".wma"]:
        extension = f".{item['download_urls'].lower().rsplit('.', 1)[1]}"
    file_name = trunc(item["case_names"].lower(), 75) + extension
    audio_file.local_path_original_file.save(file_name, cf, save=False)
    check_duplicate_ingestion(audio_file.local_path_original_file.name)
    return docket, audio_file


class Command(cl_scrape_opinions.Command):
    """Scrape new oral arguments from one or more courts, once or in a loop."""

    scrape_target_descr = "oral arguments"
    juriscraper_module_type = "oral_args"

    async def ingest_a_case(
        self,
        item,  # TODO: Adopt a generic type in parent
        next_case_date: date | None,
        ocr_available: bool,
        site: AbstractSite,  # TODO: Adopt a generic type in parent
        dup_checker: DupChecker,
        court: Court,
        backscrape: bool = False,
    ):
        """Download, save, and queue processing of a scraped oral argument.

        Raises:
            SingleDuplicateError: If the audio is a duplicate.
            ConsecutiveDuplicatesError: If the scraper should stop because
                of duplicates.
        """
        content = await site.download_content(
            item["download_urls"], media_root=settings.MEDIA_ROOT
        )
        # request.content is sometimes a str, sometimes unicode, so
        # force it all to be bytes, pleasing hashlib.
        sha1_hash = sha1(force_bytes(content))

        await sync_to_async(dup_checker.press_on)(
            Audio,
            item["case_dates"],
            next_case_date,
            lookup_value=sha1_hash,
            lookup_by="sha1",
        )

        logger.info(
            "Adding new %s found at: %s",
            self.scrape_target_descr,
            item["download_urls"].encode(),
        )
        dup_checker.reset()

        docket, audio_file = await sync_to_async(make_objects)(
            item, court, sha1_hash, content
        )

        await sync_to_async(save_everything)(
            items={"docket": docket, "audio_file": audio_file},
            backscrape=backscrape,
        )
        # Kick off the audio standardization stage through the lock-protected
        # dispatcher. Transcription is not chained from here — once the
        # standardization task sets duration, reenqueue_pending_audio_tasks_
        # daemon picks the audio up on a future cycle and paces the OpenAI
        # call across the cluster.
        await sync_to_async(dispatch_process_audio_file)(audio_file.pk)

        logger.info(
            "Successfully added audio file %s: %s",
            audio_file.pk,
            item["case_names"].encode(),
        )
