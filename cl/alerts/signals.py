"""Signal handlers that keep search alerts in sync with their percolator index."""

from functools import partial

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from cl.alerts.models import Alert
from cl.alerts.tasks import es_save_alert_document, remove_alert_hits_set_task
from cl.search.documents import (
    AudioPercolator,
    OpinionPercolator,
    RECAPPercolator,
)
from cl.search.es_docket_sources import ALL_ES_SOURCES, percolator_enabled
from cl.search.models import SEARCH_TYPES
from cl.search.tasks import remove_document_from_es_index


@receiver(
    post_save,
    sender=Alert,
    dispatch_uid="create_or_update_alert_in_es_index",
)
def create_or_update_alert_in_es_index(
    sender, instance: Alert, **kwargs
) -> None:
    """Receiver function that gets called after an Alert instance is saved.

    This method creates or updates an Alert object in the Percolator index.
    """
    if settings.ELASTICSEARCH_DISABLED:
        return

    match instance.alert_type:
        case SEARCH_TYPES.ORAL_ARGUMENT:
            transaction.on_commit(
                partial(
                    es_save_alert_document.delay,
                    instance.pk,
                    AudioPercolator.__name__,
                )
            )
        # RECAP and SCOTUS content share the RECAP percolator index, so the
        # alerts are needed there if either is percolated.
        case SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS if any(
            percolator_enabled(source) for source in ALL_ES_SOURCES
        ):
            transaction.on_commit(
                partial(
                    es_save_alert_document.delay,
                    instance.pk,
                    RECAPPercolator.__name__,
                )
            )

        case SEARCH_TYPES.OPINION if (
            settings.PERCOLATOR_OPINIONS_SEARCH_ALERTS_ENABLED
        ):
            transaction.on_commit(
                partial(
                    es_save_alert_document.delay,
                    instance.pk,
                    OpinionPercolator.__name__,
                )
            )
        case _:
            pass


@receiver(
    post_delete,
    sender=Alert,
    dispatch_uid="remove_alert_from_es_index",
)
def remove_alert_from_es_index(sender, instance: Alert, **kwargs) -> None:
    """Receiver function that gets called after an Alert instance is deleted.

    This function removes Alert from the Percolator index and cleans up the
    Redis sets that store its document hits.
    """
    # Clean up the Redis sets tracking document hits for this alert in a worker.
    # These are independent from Elasticsearch, so this runs even when ES is
    # disabled. instance.pk is still populated on the in-memory instance here.
    remove_alert_hits_set_task.delay(instance.pk)

    if settings.ELASTICSEARCH_DISABLED:
        return

    match instance.alert_type:
        case SEARCH_TYPES.ORAL_ARGUMENT:
            # Check if the document exists before deleting it
            remove_document_from_es_index.delay(
                AudioPercolator.__name__, instance.pk, None
            )
        case SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS:
            remove_document_from_es_index.delay(
                RECAPPercolator.__name__, instance.pk, None
            )
        case SEARCH_TYPES.OPINION:
            remove_document_from_es_index.delay(
                OpinionPercolator.__name__, instance.pk, None
            )
        case _:
            pass
