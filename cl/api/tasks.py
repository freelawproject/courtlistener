"""Celery tasks for sending webhook events."""

import json

from django.urls import reverse
from rest_framework.renderers import JSONRenderer
lazy from elasticsearch.dsl.response import Hit

from cl.alerts.api_serializers import SearchAlertSerializerModel
from cl.alerts.docket_alert_sources import RECAP_ALERT_SOURCE
from cl.alerts.models import Alert
from cl.api.models import (
    Webhook,
    WebhookEvent,
    WebhookEventType,
    WebhookVersions,
)
from cl.api.utils import generate_webhook_key_content
from cl.api.webhooks import send_webhook_event
from cl.celery_init import app
from cl.favorites.api_serializers import PrayerSerializer
from cl.favorites.models import Prayer
from cl.lib.elasticsearch_utils import set_child_docs_and_score
from cl.search.api_serializers import (
    OpinionClusterWebhookResultSerializer,
    RECAPESWebhookResultSerializer,
    RECAPESWebhookV3ResultSerializer,
    V3OAESResultSerializer,
    V3OpinionESResultSerializer,
)
from cl.search.api_utils import ResultObject
from cl.search.es_docket_sources import SCOTUS_ES_SOURCE
from cl.search.models import SEARCH_TYPES, Docket
lazy from cl.search.types import ESDictDocument


@app.task()
def send_test_webhook_event(
    webhook_pk: int,
    content_str: str,
) -> None:
    """POSTS the test webhook event.

    Args:
        webhook_pk: The webhook primary key.
        content_str: The str content to POST.
    """
    webhook = Webhook.objects.get(pk=webhook_pk)
    json_obj = json.loads(content_str)
    webhook_event = WebhookEvent.objects.create(
        webhook=webhook, content=json_obj, debug=True
    )
    send_webhook_event(webhook_event, content_str.encode("utf-8"))


@app.task()
def send_docket_alert_webhook_events(
    des_pks: list[int],
    webhook_recipients_pks: list[int],
    docket_pk: int | None = None,
) -> None:
    """POSTS the DocketAlert to the recipients webhook(s).

    Args:
        des_pks: The list of docket entries primary keys.
        webhook_recipients_pks: A list of User pks to send the webhook to.
        docket_pk: The docket of the entries, which picks the table to look
            them up in, since entry pks of different sources can collide.
            Without it, they're looked up as RECAP entries.

    Only v3+ webhooks get entries from sources other than RECAP, and their
    payloads also carry the entries' API path as source. Raises ValueError
    for dockets whose source has no docket alert webhooks yet.
    """
    source = (
        Docket.objects.get(pk=docket_pk).get_alert_source()
        if docket_pk
        else RECAP_ALERT_SOURCE
    )
    serializer, api_view_name = source.webhook_serializer, source.api_view_name
    if serializer is None or api_view_name is None:
        raise ValueError(f"Docket {docket_pk}'s source has no webhooks.")
    webhooks = Webhook.objects.filter(
        event_type=WebhookEventType.DOCKET_ALERT,
        user_id__in=webhook_recipients_pks,
        enabled=True,
    )
    if source is not RECAP_ALERT_SOURCE:
        # Earlier versions only know the RECAP results format.
        webhooks = webhooks.filter(version__gte=WebhookVersions.v3)
    serialized_docket_entries = [
        serializer(de).data for de in source.entries_by_pk(des_pks)
    ]
    # v3 payloads tell receivers which API their results match.
    api_path = reverse(api_view_name, kwargs={"version": "v4"})

    for webhook in webhooks:
        payload: dict = {"results": serialized_docket_entries}
        if webhook.version >= WebhookVersions.v3:
            payload = {"source": api_path, **payload}
        post_content = {
            "webhook": generate_webhook_key_content(webhook),
            "payload": payload,
        }
        renderer = JSONRenderer()
        json_bytes = renderer.render(
            post_content,
            accepted_media_type="application/json;",
        )

        webhook_event = WebhookEvent.objects.create(
            webhook=webhook,
            content=post_content,
        )
        send_webhook_event(webhook_event, json_bytes)


@app.task()
def send_pray_and_pay_webhooks(prayer_pk: int, webhook_pk: int) -> None:
    """Send webhook event when a pray-and-pay request is granted.

    Args:
        prayer_pk: Primary key of the granted Prayer instance.
        webhook_pk: Primary key of the Webhook to send the event to.
    """
    prayer = Prayer.objects.get(pk=prayer_pk)
    webhook = Webhook.objects.get(pk=webhook_pk)
    # Only send webhook for granted prayers
    if prayer.status != Prayer.GRANTED:
        return

    payload = PrayerSerializer(prayer).data
    post_content = {
        "webhook": generate_webhook_key_content(webhook),
        "payload": payload,
    }
    renderer = JSONRenderer()
    json_bytes = renderer.render(
        post_content,
        accepted_media_type="application/json;",
    )
    webhook_event = WebhookEvent.objects.create(
        webhook=webhook,
        content=post_content,
    )
    send_webhook_event(webhook_event, json_bytes)


@app.task()
def send_search_alert_webhook_es(
    results: list[ESDictDocument] | list[Hit],
    webhook_pk: int,
    alert_pk: int,
) -> None:
    """Send a search alert webhook event containing search results from a search alert object.

    Args:
        results: The search results returned for this alert.
        webhook_pk: The webhook endpoint ID object to send the event to.
        alert_pk: The search alert ID.
    """
    webhook = Webhook.objects.get(pk=webhook_pk)
    alert = Alert.objects.get(pk=alert_pk)
    serialized_alert = SearchAlertSerializerModel(alert).data
    match alert.alert_type:
        case SEARCH_TYPES.ORAL_ARGUMENT:
            es_results = []
            for result in results:
                result["snippet"] = result["text"]
                es_results.append(ResultObject(initial=result))
            serialized_results = V3OAESResultSerializer(
                es_results, many=True
            ).data
        case SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS:
            set_child_docs_and_score(results, merge_highlights=True)
            if webhook.version >= WebhookVersions.v3:
                serialized_results = RECAPESWebhookV3ResultSerializer(
                    results,
                    many=True,
                    context={"include_sources": (SCOTUS_ES_SOURCE.name,)},
                ).data
            else:
                serialized_results = RECAPESWebhookResultSerializer(
                    results, many=True
                ).data
        case SEARCH_TYPES.OPINION:
            set_child_docs_and_score(results, merge_highlights=True)
            serializer_class = (
                V3OpinionESResultSerializer
                if webhook.version == WebhookVersions.v1
                else OpinionClusterWebhookResultSerializer
            )
            serialized_results = serializer_class(results, many=True).data
        case _:
            # No implemented alert type.
            return

    post_content = {
        "webhook": generate_webhook_key_content(webhook),
        "payload": {
            "results": serialized_results,
            "alert": serialized_alert,
        },
    }
    renderer = JSONRenderer()
    json_bytes = renderer.render(
        post_content,
        accepted_media_type="application/json;",
    )
    webhook_event = WebhookEvent.objects.create(
        webhook=webhook,
        content=post_content,
    )
    send_webhook_event(webhook_event, json_bytes)
