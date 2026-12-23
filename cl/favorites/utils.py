"""Helpers for notes, prayers, and prayer statistics and emails."""

import html
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import urlencode
lazy from collections.abc import Iterable

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.humanize.templatetags.humanize import intcomma
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db.models import (
    Case,
    CharField,
    Count,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Concat, Least
from django.template import loader
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.timezone import localtime
lazy from django.db import models

from cl.api.models import Webhook, WebhookEventType
from cl.api.tasks import send_pray_and_pay_webhooks
from cl.audio.models import Audio
from cl.custom_filters.templatetags.pacer import price
from cl.custom_filters.templatetags.text_filters import best_case_name
from cl.favorites.models import (
    DocketTag,
    GenericCount,
    Note,
    Prayer,
    PrayerAvailability,
    UserTag,
)
from cl.favorites.selectors import prayer_eligible
from cl.opinion_page import docket_entry_sources
from cl.search.models import (
    Docket,
    DocketEntry,
    OpinionCluster,
    RECAPDocument,
    SCOTUSDocument,
    TexasDocument,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser, User

    from cl.people_db.models import Person

# Models that can have a Note attached, mapped to the bucket label the
# profile Notes page groups them under (cl.users.views.view_notes()).
NOTEABLE_MODELS: dict[type[models.Model], str] = {
    Docket: "Dockets",
    OpinionCluster: "Opinions",
    Audio: "Oral Arguments",
    RECAPDocument: "Documents",
    SCOTUSDocument: "Documents",
    TexasDocument: "Documents",
}


def get_notes_for(obj: models.Model) -> QuerySet[Note]:
    """Return the Notes attached to a given object, across all users.

    Args:
        obj: A noteable model instance (see NOTEABLE_MODELS).

    Returns:
        A queryset of matching Note rows.
    """
    content_type = ContentType.objects.get_for_model(type(obj))
    return Note.objects.filter(content_type=content_type, object_id=obj.pk)


def repoint_notes(
    main_object: models.Model, version_object: models.Model
) -> None:
    """Repoint Notes from version_object onto main_object.

    For use when merging two noteable rows into one (e.g.
    merge_opinion_versions).

    A user who already has a Note on main_object keeps that one; the
    version's Note is left pointed at version_object, to be cleaned up by
    delete_orphaned_notes when it's deleted.

    Args:
        main_object: The noteable object absorbing version_object's
            Notes.
        version_object: The noteable object about to be deleted.
    """
    existing_user_ids = get_notes_for(main_object).values_list(
        "user_id", flat=True
    )
    get_notes_for(version_object).exclude(
        user_id__in=existing_user_ids
    ).update(
        content_type=ContentType.objects.get_for_model(type(main_object)),
        object_id=main_object.pk,
    )


def get_note_for_target(
    model_class: type[models.Model],
    object_id: int | str,
    user: AnonymousUser | User,
) -> Note | None:
    """Return the given user's Note for a noted object, identified by its model class and pk, if any.

    Args:
        model_class: The model class object_id belongs to.
        object_id: The pk of the noted object.
        user: The user requesting their Note, possibly anonymous.

    Returns:
        The user's Note for the object, or None if anonymous or not
        found.
    """
    if not user.is_authenticated:
        return None

    content_type = ContentType.objects.get_for_model(model_class)
    return Note.objects.filter(
        content_type=content_type, object_id=object_id, user=user
    ).first()


async def create_prayer(
    user: User,
    recap_document: RECAPDocument,
    is_eligible: bool | None = None,
) -> Prayer | None:
    """Create a waiting prayer for the user on an unavailable document.

    Returns None when the user reached their daily limit, the document is
    already available, or the user already prayed for it.

    :param is_eligible: The result of prayer_eligible() when the caller
        already has it, to avoid querying it twice. Checked here if omitted.
    """
    if is_eligible is None:
        is_eligible, _ = await prayer_eligible(user)

    if not is_eligible or recap_document.is_available:
        return None

    new_prayer, created = await Prayer.objects.aget_or_create(
        user=user, recap_document=recap_document
    )
    if not created:
        return None

    return new_prayer


async def delete_prayer(user: User, recap_document: RECAPDocument) -> bool:
    """Delete a user's waiting prayer for a document.

    Returns:
        Whether a prayer was deleted.
    """
    deleted, _ = await Prayer.objects.filter(
        user=user, recap_document=recap_document, status=Prayer.WAITING
    ).adelete()

    return deleted > 0


async def get_prayer_counts_in_bulk(
    recap_documents: list[RECAPDocument],
) -> dict[int, int]:
    """Retrieve the count of prayers with a status of "WAITING" for a list of recap documents.

    Args:
        recap_documents: A list of RECAPDocument instances to filter prayers.

    Returns:
        A dictionary where keys are RECAPDocument IDs and values are the
        count of "WAITING" prayers for each document.
    """
    prayer_counts = (
        Prayer.objects.filter(
            recap_document__in=recap_documents, status=Prayer.WAITING
        )
        .values("recap_document")
        .annotate(count=Count("id"))
    )
    return {
        prayer_count["recap_document"]: prayer_count["count"]
        async for prayer_count in prayer_counts
    }


async def get_existing_prayers_in_bulk(
    user: User, recap_documents: list[RECAPDocument]
) -> dict[int, bool]:
    """Check if prayers exist for a user and a list of recap documents.

    Args:
        user: The user for whom to check prayer existence.
        recap_documents: A list of RECAPDocument instances to check prayers.

    Returns:
        A dictionary where keys are RECAPDocument IDs and values are True
        if a prayer exists for the user and RD.
    """
    existing_prayers = Prayer.objects.filter(
        user=user, recap_document__in=recap_documents
    ).values_list("recap_document_id", flat=True)
    return {rd_id: True async for rd_id in existing_prayers}


class TagRow(TypedDict):
    """One tag of a user's tag list.

    date_created is in the site's date format.
    """

    pk: int
    name: str
    url: str
    date_created: str
    published: bool


def build_tag_rows(tags: Iterable[UserTag], username: str) -> list[TagRow]:
    """Build the rows of the tag list of the user with the given username."""
    return [
        {
            "pk": tag.pk,
            "name": tag.name,
            "url": reverse("view_tag", args=[username, tag.name]),
            "date_created": date_format(localtime(tag.date_created)),
            "published": tag.published,
        }
        for tag in tags
    ]


class TagDocketFact(TypedDict):
    """One label of a docket's row, such as "Filed: Jan. 7, 2019".

    label is the text before the value and suffix the text after it; either
    can be empty. value is empty for a fact that is only its label. url links
    the value, and nofollow marks a link search engines should not follow.
    term names the fact for assistive technology, and is empty when the
    label already does, as in "Filed:".
    """

    term: str
    label: str
    value: str
    suffix: str
    url: str | None
    nofollow: bool


class TagDocketRow(TypedDict):
    """One docket of a tag's docket list.

    case_name is the docket's best case name, HTML-unescaped, since stored
    names can hold entities such as &amp;. Templates MUST autoescape it.
    facts are the row's labels, in display order.
    source_url is the docket's page at its source, or None without one.
    search_url searches the docket's entries, and is None without entries.
    untag_url removes the tag from the docket, and is None for rows built
    without `untag_from`.
    """

    docket: Docket
    url: str
    case_name: str
    docket_number: str
    facts: list[TagDocketFact]
    source_url: str | None
    search_url: str | None
    untag_url: str | None


def build_tag_docket_rows(
    dockets: Iterable[Docket], untag_from: UserTag | None = None
) -> list[TagDocketRow]:
    """Build the rows of a tag's docket list.

    Counts the entries of all the dockets in one query. Fetch the dockets
    with their court, assigned_to and referred_to: the rows read them.
    Pass the tag as `untag_from` only for its owner: it costs one query and
    gives each row its untag URL.
    """

    def fact(
        label: str = "",
        value: str = "",
        suffix: str = "",
        url: str | None = None,
        nofollow: bool = False,
        term: str = "",
    ) -> TagDocketFact:
        """Returns one fact, with the parts left out set to empty."""
        return {
            "term": term,
            "label": label,
            "value": value,
            "suffix": suffix,
            "url": url,
            "nofollow": nofollow,
        }

    def judge_fact(
        judge: Person | None,
        name: str,
        param: str,
        label: str,
        suffix: str,
        term: str = "",
    ) -> TagDocketFact | None:
        """Returns a judge's fact, or None when the docket names no judge.

        A judge in our database links to their page. One known only by name
        links to a search of the dockets naming them in `param`.
        """
        if judge:
            return fact(
                label,
                judge.name_full,
                suffix,
                judge.get_absolute_url(),
                term=term,
            )
        if not name:
            return None
        query = urlencode({"type": "r", param: f'"{name}"'})
        return fact(
            label,
            name,
            suffix,
            f"{reverse('show_results')}?{query}",
            nofollow=True,
            term=term,
        )

    def docket_facts(
        docket: Docket, entry_count: int | None
    ) -> list[TagDocketFact]:
        """Returns a docket's facts: court, judges, dates and entry count."""
        facts: list[TagDocketFact | None] = [
            fact(value=str(docket.court), term="Court"),
            judge_fact(
                docket.assigned_to,
                docket.assigned_to_str,
                "assigned_to",
                "Hon.",
                "presiding",
                term="Judge",
            ),
            judge_fact(
                docket.referred_to,
                docket.referred_to_str,
                "referred_to",
                "Referred to",
                "",
            ),
        ]
        dates = (
            ("Filed:", docket.date_filed),
            ("Terminated:", docket.date_terminated),
            ("Last Filing:", docket.date_last_filing),
        )
        facts += [
            fact(label, date_format(value)) for label, value in dates if value
        ]
        if entry_count is not None:
            noun = "entry" if entry_count == 1 else "entries"
            facts.append(
                fact(f"{intcomma(entry_count)} {noun}", term="Entries")
            )
        return [item for item in facts if item]

    dockets = list(dockets)
    recap_ids = {
        docket.pk
        for docket in dockets
        if docket.get_entry_source() is docket_entry_sources.RECAP
    }
    entry_counts = dict(
        DocketEntry.objects.filter(docket_id__in=recap_ids)
        .values("docket_id")
        .annotate(entry_count=Count("pk"))
        .values_list("docket_id", "entry_count")
    )
    link_ids: dict[int, int] = {}
    if untag_from:
        link_ids = dict(
            DocketTag.objects.filter(
                tag=untag_from, docket__in=dockets
            ).values_list("docket_id", "pk")
        )
    rows: list[TagDocketRow] = []
    for docket in dockets:
        entry_count = (
            entry_counts.get(docket.pk, 0) if docket.pk in recap_ids else None
        )
        search_url = None
        if entry_count:
            query = urlencode({"type": "r", "q": f"docket_id:{docket.pk}"})
            search_url = f"{reverse('show_results')}?{query}"
        rows.append(
            {
                "docket": docket,
                "url": docket.get_absolute_url(),
                "case_name": html.unescape(best_case_name(docket)),
                "docket_number": docket.docket_number or "",
                "facts": docket_facts(docket, entry_count),
                "source_url": docket.get_entry_source().docket_url(docket),
                "search_url": search_url,
                "untag_url": (
                    reverse(
                        "docket_tag_htmx-detail", args=[link_ids[docket.pk]]
                    )
                    if docket.pk in link_ids
                    else None
                ),
            }
        )
    return rows


async def get_top_prayers() -> QuerySet[RECAPDocument]:
    """Retrieve the most desired documents that have open prayers.

    It first ranks by the number of requests and then by the number of views
    the particular docket has received.

    Returns:
        A queryset of RECAPDocuments in descending order of preference.
    """
    waiting_prayers = Prayer.objects.filter(status=Prayer.WAITING).values(
        "recap_document_id"
    )

    # Subquery to fetch the view_count from GenericCount
    view_count_subquery = Subquery(
        GenericCount.objects.filter(
            label=Concat(
                Value("d."),
                OuterRef("docket_entry__docket_id"),
                Value(":view"),
                output_field=CharField(),
            )
        ).values("value")[:1]
    )

    # Annotate each RECAPDocument with the number of prayers and the number of docket views, plus whether it is currently unavailable
    return (
        RECAPDocument.objects.filter(id__in=Subquery(waiting_prayers))
        .select_related(
            "docket_entry",
            "docket_entry__docket",
            "docket_entry__docket__court",
        )
        .prefetch_related("prayeravailability")
        .only(
            "pk",
            "document_type",
            "document_number",
            "attachment_number",
            "pacer_doc_id",
            "page_count",
            "is_free_on_pacer",
            "description",
            "docket_entry__entry_number",
            "docket_entry__docket_id",
            "docket_entry__docket__slug",
            "docket_entry__docket__case_name",
            "docket_entry__docket__case_name_short",
            "docket_entry__docket__case_name_full",
            "docket_entry__docket__docket_number",
            "docket_entry__docket__pacer_case_id",
            "docket_entry__docket__court__jurisdiction",
            "docket_entry__docket__court__citation_string",
            "docket_entry__docket__court_id",
            "prayeravailability__id",
            "prayeravailability__last_checked",
        )
        .annotate(
            prayer_count=Count(
                "prayers", filter=Q(prayers__status=Prayer.WAITING)
            ),
            view_count=view_count_subquery,
            doc_unavailable=Case(
                When(prayeravailability__id__isnull=False, then=Value(True)),
                default=Value(False),
            ),
            last_checked=F("prayeravailability__last_checked__date"),
        )
        .order_by(
            "doc_unavailable", "last_checked", "-prayer_count", "-view_count"
        )
    )


async def get_user_prayers(
    user: User, status: str | None = None
) -> QuerySet[RECAPDocument]:
    """Get the documents a user prayed for, most recent prayer first.

    Optionally only includes prayers with the given status. Each document
    is annotated with its prayer's status and creation date.
    """
    filters = Q(prayers__user=user)
    if status is not None:
        filters &= Q(prayers__status=status)

    return (
        RECAPDocument.objects.filter(filters)
        .select_related(
            "docket_entry",
            "docket_entry__docket",
            "docket_entry__docket__court",
        )
        .only(
            "pk",
            "document_type",
            "document_number",
            "attachment_number",
            "pacer_doc_id",
            "page_count",
            "filepath_local",
            "filepath_ia",
            "is_free_on_pacer",
            "description",
            "date_upload",
            "date_created",
            "docket_entry__entry_number",
            "docket_entry__docket_id",
            "docket_entry__docket__slug",
            "docket_entry__docket__case_name",
            "docket_entry__docket__case_name_short",
            "docket_entry__docket__case_name_full",
            "docket_entry__docket__docket_number",
            "docket_entry__docket__pacer_case_id",
            "docket_entry__docket__court__jurisdiction",
            "docket_entry__docket__court__citation_string",
            "docket_entry__docket__court_id",
        )
        .annotate(
            prayer_status=F("prayers__status"),
            prayer_date_created=F("prayers__date_created"),
        )
        .order_by("-prayers__date_created")
    )


async def compute_prayer_total_cost(queryset: QuerySet[Prayer]) -> float:
    """Computes the total cost of a given queryset of Prayer objects.

    Args:
        queryset: A QuerySet of Prayer objects.

    Returns:
        The total cost of the prayers in the queryset, as a float.
    """
    cost = await (
        queryset.values("recap_document")
        .distinct()
        .annotate(
            price=Case(
                When(recap_document__is_free_on_pacer=True, then=Value(0.0)),
                When(
                    recap_document__page_count__gt=0,
                    then=Least(
                        Value(3.0),
                        F("recap_document__page_count") * Value(0.10),
                    ),
                ),
                default=Value(0.91),
            )
        )
        .aaggregate(Sum("price", default=0.0))
    )

    return round(cost["price__sum"], 1)


def send_prayer_emails(instance: RECAPDocument) -> None:
    """Grant a document's waiting prayers and notify the users of all its granted prayers.

    Queues each user's enabled pray-and-pay webhooks, clears the document's
    availability record, and emails the users. Does nothing if no prayers
    were waiting.
    """
    # Update prayers to GRANTED status and check if any were updated
    updated_count = Prayer.objects.filter(
        recap_document=instance, status=Prayer.WAITING
    ).update(status=Prayer.GRANTED)

    # Early return if no prayers were granted
    if not updated_count:
        return

    # Fetch granted prayers with related user and their webhooks
    granted_prayers = (
        Prayer.objects.filter(recap_document=instance, status=Prayer.GRANTED)
        .select_related("user")
        .prefetch_related(
            Prefetch(
                "user__webhooks",
                queryset=Webhook.objects.filter(
                    event_type=WebhookEventType.PRAY_AND_PAY, enabled=True
                ),
                to_attr="granted_prayer_webhooks",
            )
        )
    )

    for prayer in granted_prayers:
        # Send webhook for each enabled webhook
        for webhook in prayer.user.granted_prayer_webhooks:
            send_pray_and_pay_webhooks.delay(prayer.pk, webhook.pk)

    # copying code from cl/favorites/tasks.py to account for circumstance where
    # someone buys a document from PACER despite it being marked sealed on RECAP
    PrayerAvailability.objects.filter(recap_document=instance).delete()

    # Send email notifications in bulk.
    subject = "A document you requested is now on CourtListener"
    txt_template = loader.get_template("prayer_email.txt")
    html_template = loader.get_template("prayer_email.html")

    docket = instance.docket_entry.docket
    docket_entry = instance.docket_entry
    document_url = instance.get_absolute_url()
    num_waiting = granted_prayers.count()
    doc_price = price(instance)

    messages = []
    for prayer in granted_prayers:
        context = {
            "docket": docket,
            "docket_entry": docket_entry,
            "rd": instance,
            "document_url": document_url,
            "num_waiting": num_waiting,
            "price": doc_price,
            "date_created": prayer.date_created,
        }
        txt = txt_template.render(context)
        html = html_template.render(context)
        msg = EmailMultiAlternatives(
            subject=subject,
            body=txt,
            from_email=settings.DEFAULT_ALERTS_EMAIL,
            to=[prayer.user.email],
            headers={"X-Entity-Ref-ID": f"prayer.rd.pk:{instance.pk}"},
        )
        msg.attach_alternative(html, "text/html")
        messages.append(msg)
    connection = get_connection()
    connection.send_messages(messages)


@dataclass
class PrayerStats:
    """Counts and total cost of a set of prayers."""

    prayer_count: int
    total_cost: str
    distinct_count: int | None = None
    distinct_users: int | None = None


async def get_user_prayer_history(user: User) -> PrayerStats:
    """Get the count and total cost of a user's granted prayers, cached for a minute."""
    cache_key = f"prayer-stats-{user}"

    data = await cache.aget(cache_key)
    if data is not None:
        return PrayerStats(**data)

    filtered_list = Prayer.objects.filter(
        user=user, status=Prayer.GRANTED
    ).select_related("recap_document")

    count = await filtered_list.acount()

    total_cost = await compute_prayer_total_cost(filtered_list)

    data = {
        "prayer_count": count,
        "total_cost": f"{total_cost:,.2f}",
    }

    one_minute = 60
    await cache.aset(cache_key, data, one_minute)

    return PrayerStats(**data)


async def get_lifetime_prayer_stats(
    status: int,
) -> (
    PrayerStats
):  # status can be only 1 (WAITING) or 2 (GRANTED) based on the Prayer model
    """Get stats for all prayers with a status, cached for a minute.

    Includes the number of prayers, distinct documents, distinct users, and
    the total cost.
    """
    cache_key = f"prayer-stats-{status}"

    data = await cache.aget(cache_key)
    if data is not None:
        return PrayerStats(**data)

    prayer_by_status = Prayer.objects.filter(status=status)

    prayer_count = await prayer_by_status.acount()

    distinct_prayers = (
        await prayer_by_status.values("recap_document").distinct().acount()
    )

    distinct_users = await prayer_by_status.values("user").distinct().acount()

    total_cost = await compute_prayer_total_cost(
        prayer_by_status.select_related("recap_document")
    )

    data = {
        "prayer_count": prayer_count,
        "distinct_count": distinct_prayers,
        "distinct_users": distinct_users,
        "total_cost": f"{total_cost:,.2f}",
    }

    one_minute = 60
    await cache.aset(cache_key, data, one_minute)

    return PrayerStats(**data)


def prayer_unavailable(instance: RECAPDocument, user_pk: int | None) -> None:
    """Email a user that the document they prayed for can't be bought.

    Does nothing if the user has no waiting prayer for the document.
    """
    open_prayers = Prayer.objects.filter(
        recap_document=instance, status=Prayer.WAITING
    ).select_related("user")

    user_prayer = open_prayers.filter(user__pk=user_pk).first()

    if not user_prayer:
        return

    email_recipients = [
        {
            "email": user_prayer.user.email,
            "date_created": user_prayer.date_created,
        }
    ]

    # Send email notification.
    subject = "A document you requested is unavailable for purchase"
    txt_template = loader.get_template("prayer_email_unavailable.txt")
    html_template = loader.get_template("prayer_email_unavailable.html")

    docket = instance.docket_entry.docket
    docket_entry = instance.docket_entry
    document_url = instance.get_absolute_url()
    num_waiting = open_prayers.count()
    doc_price = price(instance)

    messages = []
    for email_recipient in email_recipients:
        context = {
            "docket": docket,
            "docket_entry": docket_entry,
            "rd": instance,
            "document_url": document_url,
            "num_waiting": num_waiting,
            "price": doc_price,
            "date_created": email_recipient["date_created"],
        }
        txt = txt_template.render(context)
        html = html_template.render(context)
        msg = EmailMultiAlternatives(
            subject=subject,
            body=txt,
            from_email=settings.DEFAULT_ALERTS_EMAIL,
            to=[email_recipient["email"]],
            headers={"X-Entity-Ref-ID": f"prayer.rd.pk:{instance.pk}"},
        )
        msg.attach_alternative(html, "text/html")
        messages.append(msg)
    connection = get_connection()
    connection.send_messages(messages)
