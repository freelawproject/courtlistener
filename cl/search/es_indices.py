"""Elasticsearch index definitions and settings."""

from typing import TYPE_CHECKING

from django.conf import settings
from django_elasticsearch_dsl import Index

# Define parenthetical elasticsearch index
parenthetical_group_index = Index("parenthetical_group")
parenthetical_group_index.settings(
    number_of_shards=settings.ELASTICSEARCH_NUMBER_OF_SHARDS,
    number_of_replicas=settings.ELASTICSEARCH_NUMBER_OF_REPLICAS,
    analysis=settings.ELASTICSEARCH_DSL["analysis"],
)

if TYPE_CHECKING:

    class parenthetical_group_index:
        """Typecheck-only shadow to ensure `parenthetical_group_index.document` outputs the correct type."""

        def document[T](_: T) -> T:
            """Typecheck-only."""


# Define oral arguments elasticsearch index
oral_arguments_index = Index("oral_arguments_vectors")
oral_arguments_index.settings(
    number_of_shards=settings.ELASTICSEARCH_OA_NUMBER_OF_SHARDS,
    number_of_replicas=settings.ELASTICSEARCH_OA_NUMBER_OF_REPLICAS,
    analysis=settings.ELASTICSEARCH_DSL["analysis"],
)

if TYPE_CHECKING:

    class oral_arguments_index:
        """Typecheck-only shadow to ensure `oral_arguments_index.document` outputs the correct type."""

        def document[T](_: T) -> T:
            """Typecheck-only."""


# Define oral arguments alerts elasticsearch index
oral_arguments_percolator_index = Index("oral_arguments_percolator_vectors")
oral_arguments_percolator_index.settings(
    number_of_shards=settings.ELASTICSEARCH_OA_ALERTS_NUMBER_OF_SHARDS,
    number_of_replicas=settings.ELASTICSEARCH_OA_ALERTS_NUMBER_OF_REPLICAS,
    analysis=settings.ELASTICSEARCH_DSL["analysis"],
)

if TYPE_CHECKING:

    class oral_arguments_percolator_index:
        """Typecheck-only shadow to ensure `oral_arguments_percolator_index.document` outputs the correct type."""

        def document[T](_: T) -> T:
            """Typecheck-only."""


# Define people elasticsearch index
people_db_index = Index("people_vectors")
people_db_index.settings(
    number_of_shards=settings.ELASTICSEARCH_PEOPLE_NUMBER_OF_SHARDS,
    number_of_replicas=settings.ELASTICSEARCH_PEOPLE_NUMBER_OF_REPLICAS,
    analysis=settings.ELASTICSEARCH_DSL["analysis"],
    max_inner_result_window=settings.PEOPLE_HITS_PER_RESULT + 1,
)

if TYPE_CHECKING:

    class people_db_index:
        """Typecheck-only shadow to ensure `people_db_index.document` outputs the correct type."""

        def document[T](_: T) -> T:
            """Typecheck-only."""


# Define RECAP elasticsearch index
recap_index = Index("recap_vectors")
recap_index.settings(
    number_of_shards=settings.ELASTICSEARCH_RECAP_NUMBER_OF_SHARDS,
    number_of_replicas=settings.ELASTICSEARCH_RECAP_NUMBER_OF_REPLICAS,
    analysis=settings.ELASTICSEARCH_DSL["analysis"],
)

if TYPE_CHECKING:

    class recap_index:
        """Typecheck-only shadow to ensure `recap_index.document` outputs the correct type."""

        def document[T](_: T) -> T:
            """Typecheck-only."""


# Define people elasticsearch index
# Define opinion elasticsearch index
opinion_index = Index("case_law_index")
opinion_index.settings(
    number_of_shards=settings.ELASTICSEARCH_OPINION_NUMBER_OF_SHARDS,
    number_of_replicas=settings.ELASTICSEARCH_OPINION_NUMBER_OF_REPLICAS,
    analysis=settings.ELASTICSEARCH_DSL["analysis"],
)
if settings.TESTING:
    # Elasticsearch 9.2 changed the default behavior for `dense_vector` fields:
    # they are now excluded from `_source` in search/get responses to reduce
    # response size and improve performance. Additionally, when vectors are
    # rehydrated from internal storage, they are restored at float precision,
    # meaning higher-precision values (e.g., double) lose precision.
    #
    # We have tests that assert embeddings are indexed correctly by comparing
    # the stored array of floats against the input. Setting
    # `exclude_source_vectors: false` restores the pre-9.2 behavior in tests,
    # keeping vectors in `_source` at their original precision. This avoids
    # having to explicitly request the `dense_vector` field in every test query
    # and working around the precision loss that comes with rehydration.
    opinion_index.settings(mapping={"exclude_source_vectors": False})

if TYPE_CHECKING:

    class opinion_index:
        """Typecheck-only shadow to ensure `opinion_index.document` outputs the correct type."""

        def document[T](_: T) -> T:
            """Typecheck-only."""
