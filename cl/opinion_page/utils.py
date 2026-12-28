"""Helpers for building opinion cluster and docket pages."""

import csv
import html
import logging
import traceback
from dataclasses import dataclass, field
from datetime import date
from io import StringIO
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo
lazy from collections.abc import Iterable

import waffle
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.humanize.templatetags.humanize import intcomma
from django.db.models.functions import Lower
from django.http import Http404, HttpRequest
from django.shortcuts import aget_object_or_404
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.http import urlencode
from django.utils.safestring import SafeString, mark_safe
from django.utils.timezone import localtime
from elasticsearch.dsl import Q
from elasticsearch.exceptions import ApiError, ConnectionTimeout, RequestError
lazy from django.db.models import QuerySet
lazy from django_elasticsearch_dsl.search import Search
lazy from elasticsearch.dsl.response import Response
lazy from elasticsearch.dsl.response.hit import Hit

from cl.alerts.models import DocketAlert
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.favorites.forms import NoteForm, get_note_form_for
from cl.favorites.models import DocketTag
from cl.lib.bot_detector import is_bot
from cl.lib.elasticsearch_utils import (
    build_cardinality_count,
    build_join_es_filters,
    build_more_like_this_query,
)
from cl.lib.model_helpers import choices_to_csv
from cl.lib.s3_cache import get_s3_cache, make_s3_cache_key
from cl.lib.string_utils import trunc
from cl.people_db.models import (
    AttorneyOrganization,
    Party,
    PartyType,
    Person,
    Role,
)
from cl.recap.constants import COURT_TIMEZONES
from cl.search.documents import OpinionClusterDocument
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    SEARCH_TYPES,
    BankruptcyInformation,
    CaseTransfer,
    Docket,
    DocketEntry,
    Opinion,
    OpinionCluster,
    OriginatingCourtInformation,
    Parenthetical,
    SCOTUSDocketEntry,
    TexasDocketEntry,
    TrialCourtData,
)
lazy from cl.lib.types import CleanData
lazy from cl.recap.models import FjcIntegratedDatabase

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

    from cl.opinion_page.docket_entry_sources import (
        DocketEntrySource,
        MetadataItem,
        MetadataSection,
        SourceDocketEntry,
    )

logger: logging.Logger = logging.getLogger(__name__)


def _person_item(
    label: str,
    person: Person | None,
    person_str: str,
    search_param: str = "assigned_to",
) -> MetadataItem | None:
    """Build a metadata item for a person field with both a FK and a string fallback. Returns a linked item when the person FK is set, a nofollow search-link item when only the string is set, or None when both are empty."""
    if person:
        return {
            "label": label,
            "value": person.name_full,
            "url": person.get_absolute_url(),
        }
    if person_str:
        return {
            "label": label,
            "value": person_str,
            "url": f"/?{urlencode({'type': 'r', search_param: f'"{person_str}"'})}",
            "nofollow": True,
        }
    return None


def build_citation_string(
    obj: Docket | DocketEntry | SCOTUSDocketEntry | TexasDocketEntry,
) -> str:
    """Build a Bluebook-style citation string for a docket or docket entry.

    For dockets: name, docket_number, (court)
    For docket entries: name, docket_number, (court date) ECF No. N
    For Texas entries, which have no number: name, docket_number, (court date)
    """
    if isinstance(obj, Docket):
        docket = obj
        date_of_interest = None
        ecf = ""
    elif isinstance(obj, DocketEntry | SCOTUSDocketEntry):
        docket = obj.docket
        date_of_interest = obj.date_filed
        ecf = obj.entry_number
    elif isinstance(obj, TexasDocketEntry):
        docket = obj.docket
        date_of_interest = obj.date_filed
        ecf = ""
    else:
        raise NotImplementedError(f"Object not recognized in {__name__}")

    result = f"{docket.case_name}, {docket.docket_number}, ("
    result = result + docket.court.citation_string
    if date_of_interest:
        result = f"{result} {date_of_interest.strftime('%b %d, %Y')}"
    result = f"{result})"
    if ecf:
        result = f"{result} ECF No. {ecf}"
    return result


def build_docket_metadata(
    docket: Docket, timezone_str: str
) -> list[MetadataItem]:
    """Build metadata items for the docket page description list."""
    items: list[MetadataItem] = []

    if docket.source in docket.RECAP_SOURCES():
        items.append(
            {
                "label": "Last Updated",
                "value": date_format(
                    localtime(docket.date_modified, ZoneInfo(timezone_str)),
                    "DATETIME_FORMAT",
                ),
                # Explains why this date can lag the docket's real
                # last-filing date.
                "tooltip_message": mark_safe(
                    "This docket was collected as part of the RECAP "
                    "Project. Therefore, it is updated when users of the "
                    "RECAP Extension download the docket from PACER. To "
                    "see the most up to date version of this docket, "
                    "click the button above to &quot;View on PACER.&quot; "
                    "The date shown here is <strong>not</strong> the date "
                    "of the latest filing in this case."
                ),
            }
        )

    if docket.panel_str:
        items.append({"label": "Panel", "value": docket.panel_str})

    if assigned := _person_item(
        "Assigned To", docket.assigned_to, docket.assigned_to_str
    ):
        items.append(assigned)

    if referred := _person_item(
        "Referred To",
        docket.referred_to,
        docket.referred_to_str,
        search_param="referred_to",
    ):
        items.append(referred)

    if docket.date_cert_granted:
        items.append(
            {
                "label": "Date Certiorari Granted",
                "value": date_format(docket.date_cert_granted),
            }
        )

    if docket.date_cert_denied:
        items.append(
            {
                "label": "Date Certiorari Denied",
                "value": date_format(docket.date_cert_denied),
            }
        )

    if docket.date_argued:
        items.append(
            {"label": "Date Argued", "value": date_format(docket.date_argued)}
        )

    items.append(
        {
            "label": "Citation",
            "value": build_citation_string(docket),
            # Matches the select-all convenience old citation.html had.
            "one_click_select": True,
        }
    )

    if docket.date_reargued:
        items.append(
            {
                "label": "Date Reargued",
                "value": date_format(docket.date_reargued),
            }
        )

    if docket.date_reargument_denied:
        items.append(
            {
                "label": "Date Reargument Denied",
                "value": date_format(docket.date_reargument_denied),
            }
        )

    if docket.date_filed:
        items.append(
            {"label": "Date Filed", "value": date_format(docket.date_filed)}
        )

    if docket.date_terminated:
        items.append(
            {
                "label": "Date Terminated",
                "value": date_format(docket.date_terminated),
            }
        )

    if docket.date_last_filing:
        items.append(
            {
                "label": "Date of Last Known Filing",
                "value": date_format(docket.date_last_filing),
            }
        )

    if docket.cause:
        items.append(
            {
                "label": "Cause",
                "value": docket.cause,
                "url": f"/?{urlencode({'type': 'r', 'cause': f'"{docket.cause}"'})}",
                "nofollow": True,
            }
        )

    if docket.nature_of_suit:
        items.append(
            {
                "label": "Nature of Suit",
                "value": docket.nature_of_suit,
                "url": f"/?{urlencode({'type': 'r', 'nature_of_suit': f'"{docket.nature_of_suit}"'})}",
                "nofollow": True,
            }
        )

    if docket.jury_demand:
        items.append(
            {
                "label": "Jury Demand",
                "value": docket.jury_demand,
                "url": f"/?{urlencode({'type': 'r', 'q': f'juryDemand:"{docket.jury_demand}"'})}",
                "nofollow": True,
            }
        )

    if docket.jurisdiction_type:
        items.append(
            {"label": "Jurisdiction Type", "value": docket.jurisdiction_type}
        )

    if docket.mdl_status:
        items.append({"label": "MDL Status", "value": docket.mdl_status})

    if docket.appellate_fee_status:
        items.append(
            {"label": "Fee Status", "value": docket.appellate_fee_status}
        )

    if docket.appellate_case_type_information:
        items.append(
            {
                "label": "Case Type Information",
                "value": docket.appellate_case_type_information,
            }
        )

    return items


def build_bankruptcy_metadata(
    bankr_info: BankruptcyInformation | None,
) -> list[MetadataItem]:
    """Build metadata items for the bankruptcy information section."""
    if not bankr_info:
        return []

    items: list[MetadataItem] = []

    if bankr_info.date_converted:
        items.append(
            {
                "label": "Date Converted",
                "value": bankr_info.date_converted.strftime("%b. %d, %Y"),
            }
        )

    if bankr_info.date_last_to_file_claims:
        items.append(
            {
                "label": "Last Date to File Claims",
                "value": bankr_info.date_last_to_file_claims.strftime(
                    "%b. %d, %Y"
                ),
            }
        )

    if bankr_info.date_last_to_file_govt:
        items.append(
            {
                "label": "Last Date to File Claims (Gov't)",
                "value": bankr_info.date_last_to_file_govt.strftime(
                    "%b. %d, %Y"
                ),
            }
        )

    if bankr_info.date_debtor_dismissed:
        items.append(
            {
                "label": "Date Debtor Dismissed",
                "value": bankr_info.date_debtor_dismissed.strftime(
                    "%b. %d, %Y"
                ),
            }
        )

    if bankr_info.chapter:
        items.append({"label": "Chapter", "value": bankr_info.chapter})

    if bankr_info.trustee_str:
        items.append({"label": "Trustee", "value": bankr_info.trustee_str})

    return items


def build_originating_court_metadata(
    docket: Docket, og_info: OriginatingCourtInformation | None
) -> list[MetadataItem]:
    """Build metadata items for the originating court information section."""
    if not og_info:
        return []

    items: list[MetadataItem] = []

    if docket.appeal_from or docket.appeal_from_str:
        if docket.appeal_from:
            appeal_value = docket.appeal_from.short_name
        else:
            appeal_value = docket.appeal_from_str

        item: MetadataItem = {
            "label": "Appealed From",
            "value": appeal_value,
        }
        if og_info.docket_number:
            item["suffix_text"] = og_info.docket_number
            if docket.appeal_from:
                item["suffix_url"] = (
                    f"/?type=r&docket_number={og_info.docket_number}"
                    f"&court={docket.appeal_from.pk}"
                )
                item["suffix_nofollow"] = True
                item["suffix_aria_label"] = (
                    f"Search the RECAP Archive for docket number "
                    f"{og_info.docket_number}"
                )
                item["suffix_tooltip_message"] = (
                    "Search for this docket number in the RECAP Archive."
                )
                item["suffix_tooltip_label"] = (
                    f"the docket number search for {og_info.docket_number}"
                )
            elif og_info.administrative_link:
                item["suffix_url"] = og_info.administrative_link
                item["suffix_is_external"] = True
        items.append(item)

    if og_info.court_reporter:
        items.append(
            {"label": "Court Reporter", "value": og_info.court_reporter}
        )

    if trial_judge := _person_item(
        "Trial Judge", og_info.assigned_to, og_info.assigned_to_str
    ):
        items.append(trial_judge)

    if ordering_judge := _person_item(
        "Ordering Judge",
        og_info.ordering_judge,
        og_info.ordering_judge_str,
    ):
        items.append(ordering_judge)

    if og_info.date_filed:
        items.append(
            {"label": "Date Filed", "value": date_format(og_info.date_filed)}
        )

    if og_info.date_judgment:
        items.append(
            {
                "label": "Date Order/Judgment",
                "value": date_format(og_info.date_judgment),
            }
        )

    if og_info.date_judgment_eod:
        items.append(
            {
                "label": "Date Order/Judgment EOD",
                "value": date_format(og_info.date_judgment_eod),
            }
        )

    if og_info.date_filed_noa:
        items.append(
            {
                "label": "Date NOA Filed",
                "value": date_format(og_info.date_filed_noa),
            }
        )

    if og_info.date_received_coa:
        items.append(
            {
                "label": "Date Rec'd COA",
                "value": date_format(og_info.date_received_coa),
            }
        )

    return items


def build_trial_court_metadata(
    trial_court: TrialCourtData | None,
) -> list[MetadataItem]:
    """Build metadata items for the trial court information section.

    Callers SHOULD load the trial court data with its court and judge
    (select_related) so building the items adds no queries.

    Args:
        trial_court: The docket's trial court data, or None if it has none.
    """
    if not trial_court:
        return []

    items: list[MetadataItem] = []

    if court_name := (
        trial_court.court.short_name
        if trial_court.court
        else trial_court.court_name
    ):
        items.append({"label": "Court", "value": court_name})

    if docket_number := (
        trial_court.docket_number_trial or trial_court.docket_number_raw_trial
    ):
        items.append({"label": "Docket Number", "value": docket_number})

    if trial_court.county:
        items.append({"label": "County", "value": trial_court.county})

    # Unlike _person_item, a judge known only by name isn't linked to a
    # RECAP search: state trial court cases aren't in the RECAP Archive.
    if trial_court.judge:
        items.append(
            {
                "label": "Judge",
                "value": trial_court.judge.name_full,
                "url": trial_court.judge.get_absolute_url(),
            }
        )
    elif trial_court.judge_str:
        items.append({"label": "Judge", "value": trial_court.judge_str})

    if trial_court.reporter:
        items.append(
            {"label": "Court Reporter", "value": trial_court.reporter}
        )

    if trial_court.date_filed:
        items.append(
            {
                "label": "Date Filed",
                "value": date_format(trial_court.date_filed),
            }
        )

    if trial_court.punishment:
        items.append({"label": "Punishment", "value": trial_court.punishment})

    return items


# Labels for a transfer seen from the docket it arrived at, and from the
# docket it left.
_TRANSFER_LABELS: dict[int, tuple[str, str]] = {
    CaseTransfer.APPEAL: ("Appealed From", "Appealed To"),
    CaseTransfer.WORKLOAD: ("Transferred From", "Transferred To"),
    CaseTransfer.JURISDICTION: ("Transferred From", "Transferred To"),
    CaseTransfer.MERGE: ("Merged From", "Merged Into"),
}


def build_case_transfer_metadata(
    docket: Docket, transfers: Iterable[CaseTransfer]
) -> list[MetadataItem]:
    """Build metadata items for the case transfers section: one per transfer, naming the other court and linking to its docket when we have it.

    Transfers that arrived at the docket come first, then the ones that
    left it, each in date order. Callers SHOULD load the transfers with
    their courts and dockets (select_related) so this adds no queries.

    Args:
        docket: The docket whose page shows the section.
        transfers: The transfers whose origin or destination is the docket.
    """
    rows = []
    for transfer in transfers:
        arrived = transfer.destination_docket_id == docket.pk
        if arrived:
            court = transfer.origin_court
            other_docket = transfer.origin_docket
            other_docket_number = transfer.origin_docket_number
        else:
            court = transfer.destination_court
            other_docket = transfer.destination_docket
            other_docket_number = transfer.destination_docket_number
        from_label, to_label = _TRANSFER_LABELS[transfer.transfer_type]
        item: MetadataItem = {
            "label": from_label if arrived else to_label,
            "value": f"{court.short_name}, {date_format(transfer.transfer_date)}",
        }
        if other_docket_number:
            item["suffix_text"] = other_docket_number
            if other_docket:
                item["suffix_url"] = other_docket.get_absolute_url()
        rows.append((not arrived, transfer.transfer_date, item))
    return [item for *_, item in sorted(rows, key=lambda row: row[:2])]


class IdbRow(TypedDict):
    """One Field / Value / Hints row of the FJC Integrated Database tab.

    hint is HTML-safe: static copy with links plus the field's choice labels.
    Rows without a hint omit it.
    """

    label: str
    value: str
    hint: NotRequired[SafeString]


def build_idb_rows(idb_data: FjcIntegratedDatabase) -> list[IdbRow]:
    """Build the Field / Value / Hints rows of the FJC IDB tab.

    Values are display-ready: dates in the site's date format, choice fields
    as their label, Origin and Jurisdiction as the code followed by the
    label, and unset fields as "Not Provided".
    """
    not_provided = "Not Provided"
    codebook = "https://www.fjc.gov/research/idb/"

    def show(value: object) -> str:
        """Formats a value for display, with the fallback for unset ones."""
        if value is None or value == "":
            return not_provided
        if isinstance(value, date):
            return date_format(value)
        return str(value)

    def coded(code: object, label: str) -> str:
        """Formats a choice as its code followed by its label."""
        return f"({code}) {label}" if code is not None else not_provided

    def possible_values(field_name: str, intro: str = "") -> SafeString:
        """Lists the field's choices, after an optional intro paragraph."""
        csv = choices_to_csv(idb_data, field_name)
        if not intro:
            return format_html("Possible values: {}.", csv)
        return format_html("<p>{}</p><p>Possible values: {}.</p>", intro, csv)

    def codebook_link(text: str) -> SafeString:
        """Links text to the FJC codebook."""
        return format_html(
            '<a class="links-external" href="{}">{}</a>', codebook, text
        )

    return [
        {
            "label": "Office Number",
            "value": show(idb_data.office),
            "hint": mark_safe(
                "Office codes are listed in the "
                '<a class="links-external" href="https://free.law/xlsx/fjc/integrated-database/office-codes.xlsx">'
                "Guide to Judiciary Policies and Procedures, Appendix A</a>."
            ),
        },
        {
            "label": "Origin",
            "value": coded(idb_data.origin, idb_data.get_origin_display()),
            "hint": possible_values("origin"),
        },
        {"label": "Date Filed", "value": show(idb_data.date_filed)},
        {"label": "Date Terminated", "value": show(idb_data.date_terminated)},
        {
            "label": "Jurisdiction",
            "value": coded(
                idb_data.jurisdiction, idb_data.get_jurisdiction_display()
            ),
            "hint": possible_values(
                "jurisdiction",
                "The basis for U.S. district court jurisdiction in the case.",
            ),
        },
        {
            "label": "Nature of Suit",
            "value": show(idb_data.get_nature_of_suit_display()),
        },
        {
            "label": "Title",
            "value": show(idb_data.title),
            "hint": mark_safe(
                "The title in the U.S.C. for the cause of this case."
            ),
        },
        {
            "label": "Section",
            "value": show(idb_data.section),
            "hint": mark_safe(
                "The section in the U.S.C. for the cause of this case."
            ),
        },
        {
            "label": "Subsection",
            "value": show(idb_data.subsection),
            "hint": mark_safe(
                "The subsection in the U.S.C. for the cause of this case."
            ),
        },
        {
            "label": "Diversity of Residence",
            "value": show(idb_data.diversity_of_residence),
        },
        {
            "label": "Class Action Status",
            "value": show(idb_data.class_action),
            "hint": mark_safe(
                "If true, designates that the case involves an allegation by "
                "the plaintiff that the complaint meets the prerequisites of "
                '"Class Action" as provided in Rule 23.'
            ),
        },
        {
            "label": "Termination Class Action Status",
            "value": show(
                idb_data.get_termination_class_action_status_display()
            ),
            "hint": possible_values("termination_class_action_status"),
        },
        {
            "label": "Monetary Demand",
            "value": show(idb_data.monetary_demand),
            "hint": format_html(
                "The monetary amount sought by the plaintiff (in thousands). "
                "Amounts less than $500 appear as 1 and amounts over $10k "
                "appear as 9999. See notes {} for details.",
                codebook_link("in codebook on FJC website"),
            ),
        },
        {
            "label": "County of Residence",
            "value": show(idb_data.county_of_residence),
            "hint": format_html(
                "The code for the county of residence for the first listed "
                "plaintiff (see notes in {}).",
                codebook_link("codebook on FJC website"),
            ),
        },
        {
            "label": "Arbitration at Filing",
            "value": show(idb_data.get_arbitration_at_filing_display()),
            "hint": possible_values(
                "arbitration_at_filing",
                "Only used by courts participating in the Formal Arbitration "
                "Program.",
            ),
        },
        {
            "label": "Arbitration at Termination",
            "value": show(idb_data.get_arbitration_at_termination_display()),
            "hint": possible_values("arbitration_at_termination"),
        },
        {
            "label": "Multidistrict Litigation Number",
            "value": show(idb_data.multidistrict_litigation_docket_number),
            "hint": mark_safe("A four digit multidistrict litigation number."),
        },
        {
            "label": "Plaintiff",
            "value": show(idb_data.plaintiff),
            "hint": mark_safe(
                "The first listed plaintiff in the case. Field truncated to "
                "30 characters upon extraction by the AOUSC source system."
            ),
        },
        {
            "label": "Defendant",
            "value": show(idb_data.defendant),
            "hint": mark_safe(
                "The first listed defendant in the case. Field truncated to "
                "30 characters upon extraction by the AOUSC source system."
            ),
        },
        {
            "label": "Date of Transfer",
            "value": show(idb_data.date_transfer),
            "hint": mark_safe(
                "The date when the papers for the case were received by the "
                "receiving district for a transferred case."
            ),
        },
        {
            "label": "Transfer Docket Number",
            "value": show(idb_data.transfer_docket_number),
            "hint": mark_safe(
                "The docket number of the case in the source district."
            ),
        },
        {
            "label": "Transfer Origin",
            "value": show(idb_data.transfer_origin),
            "hint": mark_safe(
                "The origin number of the case in the source district."
            ),
        },
        {
            "label": "Procedural Progress",
            "value": show(idb_data.get_procedural_progress_display()),
            "hint": possible_values(
                "procedural_progress",
                format_html(
                    "The point to which the case had progressed when it was "
                    "disposed of (see notes in {}).",
                    codebook_link("codebook on FJC website"),
                ),
            ),
        },
        {
            "label": "Disposition",
            "value": show(idb_data.get_disposition_display()),
            "hint": possible_values(
                "disposition", "The manner in which the case was disposed of."
            ),
        },
        {
            "label": "Nature of Judgment",
            "value": show(idb_data.get_nature_of_judgement_display()),
            "hint": possible_values(
                "nature_of_judgement",
                "Cases disposed of by an entry of a final judgment.",
            ),
        },
        {
            "label": "Amount Received",
            "value": show(idb_data.amount_received),
            "hint": format_html(
                "Dollar amount received (in thousands) when appropriate. "
                "Field not uniformally used; {}.",
                codebook_link("see codebook"),
            ),
        },
        {
            "label": "Judgment",
            # The FJC codebook uses 0 and -8 for missing judgment data.
            "value": (
                not_provided
                if idb_data.judgment in (0, -8)
                else show(idb_data.get_judgment_display())
            ),
            "hint": possible_values(
                "judgment", "Which party the case was disposed in favor of."
            ),
        },
        {
            "label": "Pro Se",
            "value": show(idb_data.get_pro_se_display()),
            "hint": possible_values(
                "pro_se",
                format_html(
                    "The parties that filed pro se in the case. See {} for "
                    "more details.",
                    codebook_link("codebook on IDB website"),
                ),
            ),
        },
    ]


class AuthorityPill(TypedDict):
    """One labeled value in the metadata of an authority.

    A pill with datetime is a date, with the ISO form for <time>. A pill
    with link_url opens with a link reading link_label, followed by value.
    """

    label: str
    value: str
    datetime: NotRequired[str]
    link_url: NotRequired[str]
    link_label: NotRequired[str]


class AuthorityRow(TypedDict):
    """One authority of the docket Authorities tab.

    caption is plain text for the template to escape; its non-breaking
    spaces are characters, not entities. pills lists the metadata in display
    order, leaving out what the authority lacks. Rows without a summary omit
    summary and summaries_url; authorities whose cluster is blocked never
    get one.
    """

    caption: str
    url: str
    blocked: bool
    pills: list[AuthorityPill]
    summary: NotRequired[str]
    summaries_url: NotRequired[str]


def _counted(count: int, noun: str) -> str:
    """Formats a count followed by its noun, pluralized with a trailing s."""
    return f"{intcomma(count)} {noun}{pluralize(count)}"


def get_top_parentheticals(opinion_ids: list[int]) -> dict[int, str]:
    """Map each opinion to the text of its highest scoring parenthetical.

    Runs two queries whatever the number of opinions, so callers SHOULD
    pass one page of authorities rather than an unbounded list. Opinions no
    one has described are left out of the map. When parentheticals tie on
    score, the oldest one wins, so the text is the same on every request.

    The text is an excerpt of the opinion that wrote it, so an opinion whose
    top parenthetical comes from a blocked cluster is left out too, rather
    than given its next best one.
    """
    top = list(
        Parenthetical.objects.filter(described_opinion_id__in=opinion_ids)
        # DISTINCT ON keeps the first row of each opinion in this ordering,
        # i.e. its top-scored parenthetical.
        .order_by("described_opinion_id", "-score", "pk")
        .distinct("described_opinion_id")
        .values_list("described_opinion_id", "text", "describing_opinion_id")
    )
    # Checked after picking the winners, on at most one source per opinion:
    # filtering first would join every candidate parenthetical to its
    # source's cluster, in what is already the page's slowest query.
    blocked_sources = set(
        Opinion.objects.filter(
            pk__in={source_id for _, _, source_id in top},
            cluster__blocked=True,
        ).values_list("pk", flat=True)
    )
    return {
        described_id: text
        for described_id, text, source_id in top
        if source_id not in blocked_sources
    }


def build_authority_rows(
    docket: Docket, authorities: Iterable[Opinion]
) -> list[AuthorityRow]:
    """Build the rows of the docket Authorities tab.

    authorities MUST come from Docket.authority_opinions, whose annotations
    (num_filings, total_depth) and prefetches this relies on; pass one page
    of it, as each call runs one more query for the summaries.
    """
    authorities = list(authorities)
    # A parenthetical describes its opinion, and this page is indexable
    # unless the docket itself is blocked, so blocked clusters get no summary.
    summaries = get_top_parentheticals(
        [o.pk for o in authorities if not o.cluster.blocked]
    )
    rows: list[AuthorityRow] = []
    for opinion in authorities:
        cluster = opinion.cluster
        sub_opinions = " OR ".join(
            str(o.pk) for o in cluster.sub_opinions.all()
        )
        pills: list[AuthorityPill] = [
            {
                "label": "Date Filed",
                "value": date_format(cluster.date_filed),
                "datetime": cluster.date_filed.isoformat(),
            },
            # The raw value ("Published"), as the opinion Authorities tab
            # shows, rather than the display label ("Precedential").
            {"label": "Status", "value": cluster.precedential_status},
            {"label": "Court", "value": str(cluster.docket.court)},
        ]
        if citations := cluster.citation_string:
            pills.append({"label": "Citations", "value": citations})
        pills.append(
            {
                "label": "Cited in this docket",
                # num_filings and total_depth are annotations of
                # build_authority_opinions_query, which the type checker
                # can't see.
                "value": _counted(
                    opinion.total_depth,  # pyrefly:ignore[missing-attribute]
                    "reference",
                ),
                "link_label": _counted(
                    opinion.num_filings,  # pyrefly:ignore[missing-attribute]
                    "filing",
                ),
                # Lists the filings of this docket that cite any opinion of
                # the authority's cluster, as the legacy tab does.
                "link_url": "{}?{}".format(
                    reverse("show_results"),
                    urlencode(
                        {
                            "type": SEARCH_TYPES.RECAP,
                            "q": f"docket_id:{docket.pk} AND cites:({sub_opinions})",
                        }
                    ),
                ),
            }
        )
        row: AuthorityRow = {
            # The cluster caption interpolates case names unescaped and
            # joins its court and year with &nbsp; entities. Decoding the
            # entities ("&nbsp;", or "&amp;" in a stored case name) gives
            # plain text that autoescaping handles, instead of trusting the
            # whole string as legacy's |safe does. Tags are not decoded, so
            # a case name that holds one shows it as text.
            "caption": html.unescape(cluster.caption),
            "url": cluster.get_absolute_url(),
            "blocked": cluster.blocked,
            "pills": pills,
        }
        if summary := summaries.get(opinion.pk):
            row["summary"] = summary
            row["summaries_url"] = reverse(
                "view_case_summaries", args=[cluster.pk, cluster.slug]
            )
        rows.append(row)
    return rows


class PartyFirm(TypedDict):
    """One firm of an attorney on the Parties tab.

    address_lines holds one line per address part that is set. label names
    the firm in its edit link: the name, or "firm <pk>" for a firm stored
    without one.
    """

    pk: int
    name: str
    label: str
    address_lines: list[str]


class PartyAttorney(TypedDict):
    """One attorney of a party on the Parties tab.

    roles are display-ready lines, the raw PACER role when known and the
    choice label otherwise, each followed by its action date in parentheses.
    A role with neither reads "None". Roles of unknown type are left out.
    """

    pk: int
    name: str
    phone: str
    fax: str
    roles: list[str]
    firms: list[PartyFirm]


class CriminalRow(TypedDict):
    """One count or complaint row of a party's criminal table."""

    label: str
    name: str
    disposition: str


class PartyCriminalInfo(TypedDict):
    """The criminal table of a party.

    Counts and complaints come as rows, with a "None" placeholder row for
    each kind without records, plus the highest offense levels.
    """

    rows: list[CriminalRow]
    highest_offense_level_opening: str
    highest_offense_level_terminated: str


class PartyItem(TypedDict):
    """One party on the Parties tab.

    pk is the Party; party_type_pk is the PartyType row, unique per party
    and type on the docket, so a party listed under two types gets distinct
    element ids. date_terminated is in the site's date format and empty
    when unset. criminal is only present for parties with criminal data.
    """

    pk: int
    party_type_pk: int
    name: str
    date_terminated: str
    attorneys: list[PartyAttorney]
    criminal: NotRequired[PartyCriminalInfo]


class PartyGroup(TypedDict):
    """The parties sharing one party type (Plaintiff, Defendant, ...)."""

    name: str
    parties: list[PartyItem]


def build_party_groups(party_types: Iterable[PartyType]) -> list[PartyGroup]:
    """Build the party groups of the Parties and Attorneys tab.

    party_types must be ordered by type name and carry the view's prefetches:
    the party's roles on this docket with their attorney and the attorney's
    firms_in_docket, plus the criminal counts and complaints. Attorneys are
    listed by name; parties keep the order they come in. Party, attorney and
    firm names are HTML-unescaped, since PACER stores entities such as &amp;
    in them.
    """
    none = "None"

    def address_lines(firm: AttorneyOrganization) -> list[str]:
        """Lists the set parts of the firm's mailing address."""
        locality = " ".join(
            part for part in (firm.state, firm.zip_code) if part
        )
        city_line = ", ".join(part for part in (firm.city, locality) if part)
        return [
            line for line in (firm.address1, firm.address2, city_line) if line
        ]

    def role_line(role: Role) -> str:
        """Formats a role as its name followed by the action date, if any."""
        name = role.role_raw or role.get_role_display() or none
        if role.date_action:
            return f"{name} ({date_format(role.date_action)})"
        return name

    def attorneys(party: Party) -> list[PartyAttorney]:
        """Groups the party's roles by attorney, attorneys sorted by name."""
        by_attorney: dict[int, PartyAttorney] = {}
        roles = sorted(party.roles.all(), key=lambda role: role.attorney.name)
        for role in roles:
            attorney = role.attorney
            if attorney.pk not in by_attorney:
                by_attorney[attorney.pk] = {
                    "pk": attorney.pk,
                    "name": html.unescape(attorney.name),
                    "phone": attorney.phone,
                    "fax": attorney.fax,
                    "roles": [],
                    "firms": [
                        {
                            "pk": firm.pk,
                            "name": html.unescape(firm.name),
                            "label": html.unescape(firm.name)
                            or f"firm {firm.pk}",
                            "address_lines": address_lines(firm),
                        }
                        # Set by the view's prefetch to_attr.
                        for firm in attorney.firms_in_docket  # pyrefly:ignore[missing-attribute]
                    ],
                }
            if role.role != Role.UNKNOWN:
                by_attorney[attorney.pk]["roles"].append(role_line(role))
        return list(by_attorney.values())

    def criminal_info(party_type: PartyType) -> PartyCriminalInfo | None:
        """Builds the criminal table.

        Returns None when the party has no criminal data at all.
        """
        counts = list(party_type.criminal_counts.all())
        complaints = list(party_type.criminal_complaints.all())
        if not (
            counts
            or complaints
            or party_type.highest_offense_level_opening
            or party_type.highest_offense_level_terminated
        ):
            return None
        rows: list[CriminalRow] = [
            {
                "label": f"{count.get_status_display()} Count",
                "name": count.name,
                "disposition": count.disposition or none,
            }
            for count in counts
        ] or [
            {"label": "Pending Count", "name": none, "disposition": none},
            {"label": "Terminated Count", "name": none, "disposition": none},
        ]
        rows += [
            {
                "label": "Complaint",
                "name": complaint.name,
                "disposition": complaint.disposition or none,
            }
            for complaint in complaints
        ] or [{"label": "Complaint", "name": none, "disposition": none}]
        return {
            "rows": rows,
            "highest_offense_level_opening": (
                party_type.highest_offense_level_opening or none
            ),
            "highest_offense_level_terminated": (
                party_type.highest_offense_level_terminated or none
            ),
        }

    groups: dict[str, PartyGroup] = {}
    for party_type in party_types:
        party = party_type.party
        item: PartyItem = {
            "pk": party.pk,
            "party_type_pk": party_type.pk,
            "name": html.unescape(party.name),
            "date_terminated": (
                date_format(party_type.date_terminated)
                if party_type.date_terminated
                else ""
            ),
            "attorneys": attorneys(party),
        }
        if criminal := criminal_info(party_type):
            item["criminal"] = criminal
        group = groups.setdefault(
            party_type.name, {"name": party_type.name, "parties": []}
        )
        group["parties"].append(item)
    return list(groups.values())


def build_docket_tabs(
    docket: Docket,
    parties: bool,
    has_idb_data: bool,
    has_authorities: bool,
) -> list[dict[str, str]]:
    """Build the tab navigation items for the docket page.

    Each item is a dict with 'label', 'url', 'key' and 'icon'. 'icon' names a
    file in cl/assets/static-global/svg/ for the <c-icon> component; the
    mobile dropdown ignores it.
    """
    tabs = [
        {
            "label": "Docket Entries",
            "url": docket.get_absolute_url(),
            "key": "entries",
            "icon": "square_checklist",
        }
    ]

    if parties:
        tabs.append(
            {
                "label": "Parties and Attorneys",
                "url": reverse(
                    "docket_parties",
                    kwargs={
                        "docket_id": docket.pk,
                        "slug": docket.slug,
                    },
                ),
                "key": "parties",
                "icon": "people",
            }
        )

    if has_idb_data:
        tabs.append(
            {
                "label": "FJC Integrated Database",
                "url": reverse(
                    "docket_idb_data",
                    kwargs={
                        "docket_id": docket.pk,
                        "slug": docket.slug,
                    },
                ),
                "key": "idb",
                "icon": "circle_info",
            }
        )

    if has_authorities:
        tabs.append(
            {
                "label": "Authorities",
                "url": reverse(
                    "docket_authorities",
                    kwargs={
                        "docket_id": docket.pk,
                        "slug": docket.slug,
                    },
                ),
                "key": "authorities",
                "icon": "court",
            }
        )

    return tabs


def separate_syllabus(cluster: OpinionCluster) -> bool:
    """Whether the opinion page should show the syllabus after the headmatter.

    The page shows a cluster's headmatter instead of its other front matter,
    since Harvard's headmatter already holds the syllabus. Other sources,
    such as Centralia's structured extraction, store the cover in headmatter
    and the syllabus on its own, so it has to be shown as well.

    :param cluster: The cluster shown on the page.
    :return: True when the cluster has headmatter and a syllabus, and does
    not come from Harvard.
    """
    return bool(
        cluster.headmatter
        and cluster.syllabus
        and not cluster.filepath_json_harvard
    )


async def get_case_title(cluster: OpinionCluster) -> str:
    """Title a cluster with its case name, truncated to 100 characters, and its citations."""
    return f"{trunc(best_case_name(cluster), 100)}, {await cluster.acitation_string()}"


def make_docket_title(docket: Docket) -> str:
    """Title a docket with its case name, truncated to 100 characters, and its docket number.

    Blank parts are left out.
    """
    return ", ".join(
        [
            s
            for s in [
                trunc(best_case_name(docket), 100, ellipsis="..."),
                docket.docket_number,
            ]
            if s and s.strip()
        ]
    )


async def _common_metadata_sections(
    docket: Docket, og_info: OriginatingCourtInformation | None
) -> list[MetadataSection]:
    """Build the metadata sections that apply across every docket source, not just one. build_originating_court_metadata() already returns [] when there's nothing to show."""
    return [
        {
            "items": await sync_to_async(build_originating_court_metadata)(
                docket, og_info
            ),
            "title": "Originating Court Information",
        },
    ]


class TagOption(TypedDict):
    """A tag as an option of the c-combobox component."""

    value: int
    label: str
    selected: bool


class DocketTagsDict(TypedDict):
    """The tags a user applied to a docket, as the docket page's Tags button takes them."""

    options: list[TagOption]
    associations: dict[int, int]


class CoreDocketDataDict(TypedDict):
    """Template context shared by every tab view of a docket."""

    docket: Docket
    title: str
    note_form: NoteForm
    has_alert: bool
    docket_tags: DocketTagsDict
    timezone: str
    private: bool
    docket_source: DocketEntrySource
    docket_source_url: str | None
    metadata_sections: list[MetadataSection]
    parties: bool
    has_authorities: bool
    tabs: list[dict[str, str]]


async def is_source_hidden(
    request: HttpRequest, source: DocketEntrySource
) -> bool:
    """Return whether a docket source is still hidden for this request.

    Sources that haven't launched yet name a waffle flag in
    ``DocketEntrySource.launch_flag``. Views MUST answer 404 for their
    dockets and documents while this returns True.

    Args:
        request: The request being served.
        source: The source of the docket being shown.
    """
    if not source.launch_flag:
        return False
    return not await sync_to_async(waffle.flag_is_active)(
        request, source.launch_flag
    )


async def core_docket_data(
    request: HttpRequest, pk: int, note_form_class: type[NoteForm] = NoteForm
) -> tuple[Docket, CoreDocketDataDict]:
    """Gather the core data shared by every tab view of a docket.

    The tab navigation is built here so every tab lists the same set,
    whichever one is active.

    Args:
        request: The request, used for the user and feature flags.
        pk: The primary key of the docket.
        note_form_class: The NoteForm subclass to build the note form
            with. Only pages that render the form with the matching widgets
            should change it; the legacy modal depends on the default's ids.

    Returns:
        The docket and a dict of the data shared by docket pages.
    """
    docket: Docket = await aget_object_or_404(Docket, pk=pk)
    source = docket.get_entry_source()

    # Every docket-related view shares this helper, so access control for
    # sources that haven't launched yet resides here.
    if await is_source_hidden(request, source):
        raise Http404("Docket not found.")

    title = make_docket_title(docket)

    note_form = await get_note_form_for(
        docket,
        await request.auser(),  # type: ignore[arg-type]
        trunc(best_case_name(docket), 100, ellipsis="..."),
        form_class=note_form_class,
    )

    has_alert = await user_has_alert(
        cast("User | AnonymousUser", await request.auser()), docket
    )

    # Only the new design's docket page shows the tags.
    # TODO(v2-rollout): Remove this flag check. Keep gathering the tags, for
    # every request.
    docket_tags: DocketTagsDict = {"options": [], "associations": {}}
    if await sync_to_async(waffle.flag_is_active)(request, "use_new_design"):
        docket_tags = await user_docket_tags(
            cast("User | AnonymousUser", await request.auser()), docket
        )

    timezone_str = COURT_TIMEZONES.get(docket.court_id, "US/Eastern")
    docket_source = docket.get_entry_source()

    @sync_to_async
    def _get_og_info(d: Docket) -> OriginatingCourtInformation | None:
        return getattr(d, "originating_court_information", None)

    og_info = await _get_og_info(docket)

    docket_metadata = await sync_to_async(build_docket_metadata)(
        docket, timezone_str
    )
    # metadata_sections is the source-agnostic shape both docket_tabs.html
    # and the c-docket-page cotton component render. The core docket
    # metadata is first by construction, with the source's own items
    # (e.g. SCOTUS docket metadata) merged into it so they render as one
    # undivided block; each stack styles that section itself.
    # Source sections come before the common ones to preserve the
    # long-standing order: Bankruptcy Information, then Originating
    # Court Information. A source section replaces the common section
    # with the same title.
    source_sections = await sync_to_async(docket_source.metadata_sections)(
        docket
    )
    source_titles = {section.get("title") for section in source_sections}
    metadata_sections: list[MetadataSection] = [
        {
            "items": docket_metadata
            + await sync_to_async(docket_source.metadata_items)(docket)
        },
        *source_sections,
        *[
            section
            for section in await _common_metadata_sections(docket, og_info)
            if section.get("title") not in source_titles
        ],
    ]

    parties = await docket.parties.aexists()
    has_authorities = await docket.ahas_authorities()
    return (
        docket,
        {
            "docket": docket,
            "title": title,
            "note_form": note_form,
            "has_alert": has_alert,
            "docket_tags": docket_tags,
            "timezone": timezone_str,
            "private": docket.blocked,
            "docket_source": docket_source,
            # Resolved here because templates can't call the single-arg
            # source callable; gates the docket toolbar on every tab.
            "docket_source_url": await sync_to_async(docket_source.docket_url)(
                docket
            ),
            "metadata_sections": metadata_sections,
            "parties": parties,
            "has_authorities": has_authorities,
            "tabs": build_docket_tabs(
                docket,
                parties,
                # Reads the FK id to avoid fetching the row in async code.
                bool(docket.idb_data_id),  # pyrefly:ignore[missing-attribute]
                has_authorities,
            ),
        },
    )


async def user_has_alert(user: AnonymousUser | User, docket: Docket) -> bool:
    """Check if the user is subscribed to the docket's alerts."""
    has_alert = False
    if user.is_authenticated:
        has_alert = await DocketAlert.objects.filter(
            docket=docket, user=user, alert_type=DocketAlert.SUBSCRIPTION
        ).aexists()
    return has_alert


async def user_docket_tags(
    user: AnonymousUser | User, docket: Docket
) -> DocketTagsDict:
    """Gather the tags a user applied to a docket, for the docket page's Tags button.

    ``options`` lists them by name, ignoring case, all selected: the user's
    other tags reach the button through its searches. ``associations`` maps the
    id of each tag to the id of the DocketTag applying it. Both are empty for
    anonymous users.
    """
    tags: DocketTagsDict = {"options": [], "associations": {}}
    if not user.is_authenticated:
        return tags
    rows = (
        DocketTag.objects.filter(docket=docket, tag__user=user)
        .order_by(Lower("tag__name"))
        .values_list("tag_id", "tag__name", "pk")
    )
    async for tag, name, association in rows:
        tags["options"].append({"value": tag, "label": name, "selected": True})
        tags["associations"][tag] = association
    return tags


def generate_docket_entries_csv_data(
    docket_entries: QuerySet[SourceDocketEntry] | list[SourceDocketEntry],
) -> str:
    """Get str representing in memory file from docket_entries.

    Args:
        docket_entries: List of DocketEntry that implements CSVExportMixin.

    Returns:
        str with csv in memory content
    """
    output: StringIO = StringIO()
    csvwriter = csv.writer(output, quotechar='"', quoting=csv.QUOTE_ALL)
    columns = []

    # Each docket source keeps its documents under its own related name.
    source = docket_entries[0].docket.get_entry_source()
    columns = docket_entries[0].get_csv_columns(get_column_name=True)
    document_columns: list[str] = []
    # The first entry may have no documents, so take the document columns
    # from the first document found.
    for docket_entry in docket_entries:
        if documents := list(source.documents_for_entry(docket_entry)):
            document_columns = documents[0].get_csv_columns(
                get_column_name=True
            )
            break
    csvwriter.writerow(columns + document_columns)

    for docket_entry in docket_entries:
        documents = list(source.documents_for_entry(docket_entry))
        # An entry without documents still gets a row, with empty document
        # columns, so the export lists every entry the docket page shows.
        if not documents:
            csvwriter.writerow(
                docket_entry.to_csv_row() + [""] * len(document_columns)
            )
        for document in documents:
            csvwriter.writerow(
                docket_entry.to_csv_row() + document.to_csv_row()
            )

    csv_content: str = output.getvalue()
    output.close()
    return csv_content


async def build_cites_clusters_query(
    cluster_search: Search, sub_opinion_pks: list[str]
) -> Search:
    """Build the ES cites clusters query to find clusters citing specific sub-opinions.

    Args:
        cluster_search: The Elasticsearch DSL Search object
        sub_opinion_pks: A list of ids of sub-opinions to search for in
            the 'cites' field.

    Returns:
        The ES DSL Search object representing the query to find clusters
        citing the specified sub-opinions.
    """
    cites_query = Q(
        "bool",
        filter=[
            Q("match", cluster_child="opinion"),
            Q("terms", cites=sub_opinion_pks),
        ],
    )
    cluster_cites_query = cluster_search.query(cites_query)
    return (
        cluster_cites_query.sort({"citeCount": {"order": "desc"}})
        .source(
            includes=[
                "absolute_url",
                "caseName",
                "cluster_id",
                "docketNumber",
                "citation",
                "status",
                "dateFiled",
                "court",
            ]
        )
        .extra(size=20, track_total_hits=True)
        .collapse(field="cluster_id")
    )


async def build_related_clusters_query(
    cluster_search: Search,
    sub_opinion_pks: list[str],
) -> Search:
    """Build the ES related clusters query based on sub-opinion IDs.

    Args:
        cluster_search: The Elasticsearch DSL Search object
        sub_opinion_pks: A list of IDs representing sub-opinions to be queried.

    Returns:
        The ES DSL Search object representing the query to find the
        related clusters.
    """
    mlt_query = await build_more_like_this_query(sub_opinion_pks)
    parent_filters = await sync_to_async(build_join_es_filters)(
        {"type": SEARCH_TYPES.OPINION, "stat_published": True}
    )
    default_parent_filter = [Q("match", cluster_child="opinion")]
    parent_filters.extend(default_parent_filter)
    main_query = Q(
        "bool",
        filter=default_parent_filter,
        should=mlt_query,
        minimum_should_match=1,
    )

    cluster_related_query = cluster_search.query(main_query)
    return (
        cluster_related_query.sort({"_score": {"order": "desc"}})
        .source(
            includes=[
                "absolute_url",
                "caseName",
                "cluster_id",
                "docketNumber",
                "citation",
                "status",
                "dateFiled",
                "court",
            ]
        )
        .extra(size=20)
        .collapse(field="cluster_id")
    )


@dataclass
class RelatedCitingResults:
    """Clusters citing a cluster, with the search parameters used to find them."""

    related_clusters: list[OpinionClusterDocument] = field(
        default_factory=list
    )
    sub_opinion_pks: list[int] = field(default_factory=list)
    url_search_params: dict[str, str] = field(default_factory=dict)
    citing_clusters: list[Hit] = field(default_factory=list)
    citing_cluster_count: int = 0
    timeout: bool = False


@dataclass
class RelatedClusterResults:
    """Clusters related to a cluster, with the search parameters used to find them."""

    related_clusters: Response | list[OpinionClusterDocument] = field(
        default_factory=list
    )
    sub_opinion_pks: list[int] = field(default_factory=list)
    url_search_params: dict[str, str] = field(default_factory=dict)
    timeout: bool = False


async def es_get_related_clusters_with_cache(
    cluster: OpinionCluster,
    request: HttpRequest,
) -> RelatedClusterResults:
    """Elastic Related Clusters Search or Cache.

    Args:
        cluster: The cluster to use
        request: The user request

    Returns:
        Related Cluster Data
    """
    cache = await sync_to_async(get_s3_cache)("db_cache")
    mlt_cache_key = await sync_to_async(make_s3_cache_key)(
        f"clusters-mlt-es:{cluster.pk}", settings.RELATED_CACHE_TIMEOUT
    )
    # By default, all statuses are included. Retrieve the PRECEDENTIAL_STATUS
    # attributes (since they're indexed in ES) instead of the NAMES values.
    search_params: CleanData = {}
    url_search_params = {
        f"stat_{v[0]}": "on" for v in PRECEDENTIAL_STATUS.NAMES
    }
    sub_opinion_pks = [
        str(pk)
        async for pk in cluster.sub_opinions.values_list("pk", flat=True)
    ]
    if settings.RELATED_FILTER_BY_STATUS:
        # Filter results by status (e.g., Precedential)
        # Update URL parameters accordingly
        search_params[
            f"stat_{PRECEDENTIAL_STATUS.get_status_value(settings.RELATED_FILTER_BY_STATUS)}"
        ] = True
        url_search_params = {
            f"stat_{PRECEDENTIAL_STATUS.get_status_value(settings.RELATED_FILTER_BY_STATUS)}": "on"
        }

    related_cluster_result = RelatedClusterResults(
        url_search_params=url_search_params
    )

    if is_bot(request) or not sub_opinion_pks:
        return related_cluster_result

    if not await sync_to_async(waffle.flag_is_active)(
        request, "citing_and_related_enabled"
    ):
        # Don't perform any queries if citing_and_related_enabled is disabled.
        # Return True for timeout to display buttons for users to click.
        return RelatedClusterResults(
            url_search_params=url_search_params, timeout=True
        )

    cached_related_clusters, timeout_related = (
        await cache.aget(mlt_cache_key) or (None, False)
        if settings.RELATED_USE_CACHE
        else (None, False)
    )

    # Prepare related cluster query if not cached results.
    cluster_search = OpinionClusterDocument.search()

    if cached_related_clusters is not None:
        related_cluster_result.related_clusters = cached_related_clusters
        related_cluster_result.timeout = timeout_related
        related_cluster_result.sub_opinion_pks = list(
            map(int, sub_opinion_pks)
        )
        related_cluster_result.url_search_params = url_search_params
        return related_cluster_result

    related_query = await build_related_clusters_query(
        cluster_search, sub_opinion_pks
    )

    related_query = related_query.params(
        timeout=f"{settings.ELASTICSEARCH_FAST_QUERIES_TIMEOUT}s"
    )
    related_query = related_query.extra(
        size=settings.RELATED_COUNT, track_total_hits=False
    )
    try:
        # Execute the Related Query if needed
        response = await sync_to_async(
            related_query.execute, thread_sensitive=False
        )()
        timeout_related = False
    except (ConnectionError, RequestError, ApiError) as e:
        logger.warning("Error getting cited and related clusters: %s", e)
        if settings.DEBUG is True:
            traceback.print_exc()
        return related_cluster_result
    except ConnectionTimeout as e:
        logger.warning(
            "ConnectionTimeout getting cited and related clusters: %s", e
        )
        response = None
        timeout_related = True

    related_cluster_result.related_clusters = (
        response if response is not None else cached_related_clusters or []
    )
    related_cluster_result.timeout = False
    related_cluster_result.sub_opinion_pks = list(map(int, sub_opinion_pks))

    if not timeout_related:
        await cache.aset(
            mlt_cache_key,
            (related_cluster_result.related_clusters, timeout_related),
            settings.RELATED_CACHE_TIMEOUT,
        )
    return related_cluster_result


async def es_get_cited_clusters_with_cache(
    cluster: OpinionCluster,
    request: HttpRequest,
) -> RelatedCitingResults:
    """Elastic cited by cluster search or cache.

    Args:
        cluster: The cluster to check
        request: The user request

    Returns:
        The cited by data
    """
    cache = await sync_to_async(get_s3_cache)("db_cache")
    cache_citing_key = await sync_to_async(make_s3_cache_key)(
        f"clusters-cited-es:{cluster.pk}", settings.RELATED_CACHE_TIMEOUT
    )

    sub_opinion_pks = [
        str(pk)
        async for pk in cluster.sub_opinions.values_list("pk", flat=True)
    ]
    cluster_results = RelatedCitingResults()
    if is_bot(request) or not sub_opinion_pks:
        return cluster_results

    if not await sync_to_async(waffle.flag_is_active)(
        request, "citing_and_related_enabled"
    ):
        # Don't perform any queries if citing_and_related_enabled is disabled.
        # Return True for timeout to display buttons for users to click.
        url_search_params = {
            f"stat_{PRECEDENTIAL_STATUS.get_status_value(settings.RELATED_FILTER_BY_STATUS)}": "on"
        }
        return RelatedCitingResults(
            url_search_params=url_search_params, timeout=True
        )

    cached_citing_results, cached_citing_clusters_count, timeout_cited = (
        await cache.aget(cache_citing_key) or (None, False, False)
        if settings.RELATED_USE_CACHE
        else (None, False, False)
    )

    if cached_citing_results is not None:
        cluster_results.citing_clusters = cached_citing_results
        cluster_results.citing_cluster_count = cached_citing_clusters_count
        cluster_results.timeout = timeout_cited
        return cluster_results

    cluster_search = OpinionClusterDocument.search()
    cited_query = await build_cites_clusters_query(
        cluster_search, sub_opinion_pks
    )
    try:
        # Execute the Related Query if needed
        response = await sync_to_async(
            cited_query.execute, thread_sensitive=False
        )()
        timeout_cited = False
    except (ConnectionError, RequestError, ApiError) as e:
        logger.warning("Error getting cited and related clusters: %s", e)
        if settings.DEBUG is True:
            traceback.print_exc()
        return cluster_results
    except ConnectionTimeout as e:
        logger.warning(
            "ConnectionTimeout getting cited and related clusters: %s", e
        )
        response = None
        timeout_cited = True

    citing_clusters: list[Hit] = list(response) if response is not None else []
    cluster_results.citing_clusters = citing_clusters
    cluster_results.citing_cluster_count = (
        cast("Any", response.hits).total.value if response is not None else 0
    )
    cluster_results.timeout = False if citing_clusters else timeout_cited
    if not cluster_results.timeout:
        await cache.aset(
            cache_citing_key,
            (
                cluster_results.citing_clusters,
                cluster_results.citing_cluster_count,
                cluster_results.timeout,
            ),
            settings.RELATED_CACHE_TIMEOUT,
        )
    return cluster_results


async def es_cited_case_count(
    cluster_id: int, sub_opinion_pks: list[str]
) -> int:
    """Elastic quick cited by count query.

    Args:
        cluster_id: The cluster id to search with
        sub_opinion_pks: The subopinion ids of the cluster

    Returns:
        Opinion Cited Count
    """
    cache = await sync_to_async(get_s3_cache)("db_cache")
    cache_cited_by_key = await sync_to_async(make_s3_cache_key)(
        f"cited-by-count-es:{cluster_id}", settings.RELATED_CACHE_TIMEOUT
    )
    cached_cited_by_count = await cache.aget(cache_cited_by_key) or None
    if cached_cited_by_count is not None:
        return cached_cited_by_count

    cluster_search = OpinionClusterDocument.search()
    cites_query = Q(
        "bool",
        filter=[
            Q("match", cluster_child="opinion"),
            Q("terms", cites=sub_opinion_pks),
        ],
    )
    cluster_cites_query = cluster_search.query(cites_query)
    cluster_cites_query = build_cardinality_count(
        cluster_cites_query, "cluster_id"
    )
    response = await sync_to_async(
        cluster_cites_query.execute, thread_sensitive=False
    )()
    cited_by_count = response.aggregations.unique_documents.value

    await cache.aset(
        cache_cited_by_key,
        cited_by_count,
        settings.RELATED_CACHE_TIMEOUT,
    )

    return cited_by_count


async def es_related_case_count(
    cluster_id: int, sub_opinion_pks: list[str]
) -> int:
    """Elastic quick related cases count.

    Args:
        cluster_id: The cluster id of the object
        sub_opinion_pks: The sub opinion ids of the cluster

    Returns:
        The count of related cases in elastic
    """
    if not sub_opinion_pks:
        # Early abort if the cluster doesn't have sub opinions. e.g. cluster id: 3561702
        return 0

    cache = await sync_to_async(get_s3_cache)("db_cache")
    cache_related_cases_key = await sync_to_async(make_s3_cache_key)(
        f"related-cases-count-es:{cluster_id}", settings.RELATED_CACHE_TIMEOUT
    )
    cached_related_cases_count = (
        await cache.aget(cache_related_cases_key) or None
    )
    if cached_related_cases_count is not None:
        return cached_related_cases_count

    cluster_search = OpinionClusterDocument.search()
    mlt_query = await build_more_like_this_query(sub_opinion_pks)
    parent_filters = await sync_to_async(build_join_es_filters)(
        {"type": SEARCH_TYPES.OPINION, "stat_published": True}
    )
    default_parent_filter = [Q("match", cluster_child="opinion")]
    parent_filters.extend(default_parent_filter)
    main_query = Q(
        "bool",
        filter=default_parent_filter,
        should=mlt_query,
        minimum_should_match=1,
    )
    cluster_related_query = cluster_search.query(main_query)
    cluster_related_query = build_cardinality_count(
        cluster_related_query, "cluster_id"
    )
    response = await sync_to_async(
        cluster_related_query.execute, thread_sensitive=False
    )()
    related_cases_count = response.aggregations.unique_documents.value

    await cache.aset(
        cache_related_cases_key,
        related_cases_count,
        settings.RELATED_CACHE_TIMEOUT,
    )

    return related_cases_count
