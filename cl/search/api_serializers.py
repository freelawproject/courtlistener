"""REST API serializers for search models and Elasticsearch search results."""

from datetime import UTC
from typing import Any, ClassVar

from django.conf import settings
from rest_framework import serializers
from rest_framework.serializers import ModelSerializer
lazy from django.db.models import Model
lazy from elasticsearch.dsl.response import Hit

from cl.api.utils import (
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
    NestedDynamicFieldsMixin,
    RetrieveFilteredFieldsMixin,
)
from cl.audio.models import Audio
from cl.custom_filters.templatetags.extras import (
    get_highlight,
    render_string_or_list,
)
from cl.lib.document_serializer import (
    CoerceDateField,
    CoerceDateTimeField,
    DocumentSerializer,
    HighlightedField,
    NoneToListField,
    NullableListField,
    SuppressHighlightsField,
    TimeStampField,
)
from cl.people_db.models import PartyType, Person
from cl.recap.api_serializers import FjcIntegratedDatabaseSerializer
from cl.search.constants import o_type_index_map
from cl.search.documents import (
    AudioDocument,
    DocketDocument,
    ESRECAPDocument,
    OpinionClusterDocument,
    OpinionDocument,
    PersonDocument,
    PositionDocument,
)
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    BankruptcyInformation,
    Citation,
    ClusterRedirection,
    Court,
    Docket,
    DocketEntry,
    FloridaDocketEntry,
    FloridaDocument,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    OriginatingCourtInformation,
    RECAPDocument,
    SCOTUSDocketEntry,
    ScotusDocketMetadata,
    SCOTUSDocument,
    Tag,
    TexasDocketEntry,
    TexasDocument,
)
lazy from cl.search.types import ESDictDocument

inverted_o_type_index_map = {
    value: key for key, value in o_type_index_map.items()
}


def get_value_from_es_obj(obj: dict | ESDictDocument | Hit, field: str) -> Any:
    """Retrieve a value field from an ES object or dict.

    Args:
        obj: The object or dict to access.
        field: The field name to retrieve.

    Returns:
        The value of the field, or None if not present.
    """
    if isinstance(obj, dict):
        return obj.get(field, None)
    return getattr(obj, field, None)


class PartyTypeSerializer(
    DynamicFieldsMixin, HyperlinkedModelSerializerWithId
):
    """Serializer for a party's type, as its party and type name."""

    party_type = serializers.CharField(source="name")

    class Meta:
        model = PartyType
        fields = (
            "party",
            "party_type",
        )


class OriginalCourtInformationSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for originating court information."""

    class Meta:
        model = OriginatingCourtInformation
        fields = "__all__"


class BankruptcyInformationSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for bankruptcy information."""

    class Meta:
        model = BankruptcyInformation
        fields = "__all__"


class DocketSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for dockets, linking their court, clusters, audio, and judges."""

    court = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="court-detail",
        queryset=Court.objects.exclude(jurisdiction=Court.TESTING_COURT),
    )
    court_id = serializers.ReadOnlyField()
    original_court_info = OriginalCourtInformationSerializer(
        source="originating_court_information",
    )
    idb_data = FjcIntegratedDatabaseSerializer()
    clusters = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="opinioncluster-detail",
        queryset=OpinionCluster.objects.all(),
        style={"base_template": "input.html"},
    )
    audio_files = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="audio-detail",
        queryset=Audio.objects.all(),
        style={"base_template": "input.html"},
    )
    assigned_to = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="person-detail",
        queryset=Person.objects.all(),
        style={"base_template": "input.html"},
    )
    referred_to = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="person-detail",
        queryset=Person.objects.all(),
        style={"base_template": "input.html"},
    )
    bankruptcy_information = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="bankruptcyinformation-detail",
    )
    absolute_url = serializers.CharField(
        source="get_absolute_url", read_only=True
    )

    class Meta:
        model = Docket
        exclude = (
            "view_count",
            "parties",
            "originating_court_information",
            "filepath_local",
        )


class RECAPDocumentSerializer(
    RetrieveFilteredFieldsMixin,
    NestedDynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for RECAP documents, without their docket entry."""

    tags = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="tag-detail",
        queryset=Tag.objects.all(),
        style={"base_template": "input.html"},
    )
    absolute_url = serializers.CharField(
        source="get_absolute_url", read_only=True
    )

    class Meta:
        model = RECAPDocument
        exclude = ("docket_entry",)


class DocketEntrySerializer(
    RetrieveFilteredFieldsMixin,
    NestedDynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for docket entries, with their RECAP documents nested."""

    docket = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="docket-detail",
        queryset=Docket.objects.all(),
        style={"base_template": "input.html"},
    )
    recap_documents = RECAPDocumentSerializer(many=True, read_only=True)

    class Meta:
        model = DocketEntry
        fields = "__all__"


class FullDocketSerializer(DocketSerializer):
    """Serializer for dockets, with their docket entries nested."""

    docket_entries = DocketEntrySerializer(many=True, read_only=True)


class BaseSourceDocumentSerializer(
    RetrieveFilteredFieldsMixin,
    NestedDynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Base serializer for the documents of a docket source.

    The model must inherit AbstractPDF and provide an is_available property
    and get_absolute_url(). Subclasses list the columns those two read in
    property_columns, so the fields and omit params never defer them, which
    would add a query per document.
    """

    property_columns: ClassVar[frozenset[str]] = frozenset()

    absolute_url = serializers.CharField(
        source="get_absolute_url", read_only=True
    )
    is_available = serializers.BooleanField(read_only=True)

    def get_deferred_model_fields(
        self,
    ) -> tuple[list[str], dict[str, tuple[type[Model], list[str]]]]:
        """Return the fields to defer, keeping the property_columns."""
        top_fields, nested_fields = super().get_deferred_model_fields()
        return [
            name for name in top_fields if name not in self.property_columns
        ], nested_fields


class BaseSourceDocketEntrySerializer(
    RetrieveFilteredFieldsMixin,
    NestedDynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Base serializer for the docket entries of a docket source.

    The property_columns of the nested document serializers are never
    deferred.
    """

    docket = serializers.HyperlinkedRelatedField(
        view_name="docket-detail", read_only=True
    )

    def get_deferred_model_fields(
        self,
    ) -> tuple[list[str], dict[str, tuple[type[Model], list[str]]]]:
        """Return the fields to defer, keeping the nested documents' property_columns."""
        top_fields, nested_fields = super().get_deferred_model_fields()
        # The nested fields are keyed by source, the relation they read, which
        # can differ from the field's name, like texas_documents.
        kept_columns = {
            field.source: child.property_columns
            for field in self.fields.values()
            if isinstance(
                child := getattr(field, "child", field),
                BaseSourceDocumentSerializer,
            )
        }
        return top_fields, {
            source: (
                model,
                [
                    name
                    for name in names
                    if name not in kept_columns.get(source, frozenset())
                ],
            )
            for source, (model, names) in nested_fields.items()
        }


class ScotusDocketMetadataSerializer(
    RetrieveFilteredFieldsMixin,
    NestedDynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """SCOTUS-specific metadata of a docket."""

    class Meta:
        model = ScotusDocketMetadata
        fields = "__all__"


class SCOTUSDocumentSerializer(BaseSourceDocumentSerializer):
    """A SCOTUS document, with a link to its docket entry."""

    property_columns = frozenset(
        {"document_number", "attachment_number", "filepath_local"}
    )

    class Meta:
        model = SCOTUSDocument
        fields = "__all__"


class SCOTUSDocumentListSerializer(SCOTUSDocumentSerializer):
    """A SCOTUS document for list pages.

    It leaves out plain_text, which can be a whole PDF's text; only the
    document detail endpoint returns it.
    """

    class Meta:
        model = SCOTUSDocument
        exclude = ("plain_text",)


class NestedSCOTUSDocumentSerializer(SCOTUSDocumentSerializer):
    """A SCOTUS document nested in its entry.

    It leaves out the entry link and plain_text, which only the document
    detail endpoint returns.
    """

    class Meta:
        model = SCOTUSDocument
        exclude = ("docket_entry", "plain_text")


class SCOTUSDocketEntrySerializer(BaseSourceDocketEntrySerializer):
    """A SCOTUS docket entry with its documents nested."""

    scotus_documents = NestedSCOTUSDocumentSerializer(
        many=True, read_only=True
    )

    class Meta:
        model = SCOTUSDocketEntry
        fields = "__all__"


class TexasDocumentSerializer(BaseSourceDocumentSerializer):
    """A Texas document, with a link to its docket entry."""

    property_columns = frozenset({"media_id", "filepath_local"})

    class Meta:
        model = TexasDocument
        fields = "__all__"


class TexasDocumentListSerializer(TexasDocumentSerializer):
    """A Texas document for list pages.

    It leaves out plain_text, which can be a whole document's text; only the
    document detail endpoint returns it.
    """

    class Meta:
        model = TexasDocument
        exclude = ("plain_text",)


class NestedTexasDocumentSerializer(TexasDocumentSerializer):
    """A Texas document nested in its entry.

    It leaves out the entry link and plain_text, which only the document
    detail endpoint returns.
    """

    class Meta:
        model = TexasDocument
        exclude = ("docket_entry", "plain_text")


class TexasDocketEntrySerializer(BaseSourceDocketEntrySerializer):
    """A Texas docket entry with its documents nested."""

    # The documents' foreign key has no related_name, so the reverse accessor
    # is texasdocument_set; the field gets the same kind of name as
    # scotus_documents and recap_documents.
    texas_documents = NestedTexasDocumentSerializer(
        source="texasdocument_set", many=True, read_only=True
    )

    class Meta:
        model = TexasDocketEntry
        fields = "__all__"


class FloridaDocumentSerializer(BaseSourceDocumentSerializer):
    """A Florida document, with a link to its docket entry."""

    property_columns = frozenset({"link_uuid", "filepath_local"})

    class Meta:
        model = FloridaDocument
        fields = "__all__"


class FloridaDocumentListSerializer(FloridaDocumentSerializer):
    """A Florida document for list pages.

    It leaves out plain_text, which can be a whole document's text; only the
    document detail endpoint returns it.
    """

    class Meta:
        model = FloridaDocument
        exclude = ("plain_text",)


class NestedFloridaDocumentSerializer(FloridaDocumentSerializer):
    """A Florida document nested in its entry.

    It leaves out the entry link and plain_text, which only the document
    detail endpoint returns.
    """

    class Meta:
        model = FloridaDocument
        exclude = ("docket_entry", "plain_text")


class FloridaDocketEntrySerializer(BaseSourceDocketEntrySerializer):
    """A Florida docket entry with its documents nested."""

    # The reverse accessor is documents; the field gets the same kind of name
    # as scotus_documents and texas_documents.
    florida_documents = NestedFloridaDocumentSerializer(
        source="documents", many=True, read_only=True
    )

    class Meta:
        model = FloridaDocketEntry
        fields = "__all__"


class CourtSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for courts, without their notes."""

    class Meta:
        model = Court
        exclude = ("notes",)


class OpinionSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for opinions, linking their cluster and judges."""

    absolute_url = serializers.CharField(
        source="get_absolute_url", read_only=True
    )
    cluster_id = serializers.ReadOnlyField()
    cluster = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="opinioncluster-detail",
        queryset=OpinionCluster.objects.all(),
        style={"base_template": "input.html"},
    )
    author_id = serializers.ReadOnlyField()
    author = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="person-detail",
        queryset=Person.objects.all(),
        style={"base_template": "input.html"},
    )
    joined_by = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="person-detail",
        queryset=Person.objects.all(),
        style={"base_template": "input.html"},
    )

    class Meta:
        model = Opinion
        fields = "__all__"


class OpinionsCitedSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for citations between opinions."""

    # These attributes seem unnecessary and this endpoint serializes the same
    # data without them, but when they're not here the API does a query that
    # pulls back ALL Opinions.
    citing_opinion = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="opinion-detail",
        queryset=Opinion.objects.all(),
        style={"base_template": "input.html"},
    )
    cited_opinion = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="opinion-detail",
        queryset=Opinion.objects.all(),
        style={"base_template": "input.html"},
    )

    class Meta:
        model = OpinionsCited
        fields = "__all__"


class CitationSerializer(ModelSerializer):
    """Serializer for citations, without their ID or cluster."""

    class Meta:
        model = Citation
        exclude = (
            "id",
            "cluster",
        )


class ClusterRedirectionSerializer(ModelSerializer):
    """Serializer for cluster redirections, without their ID or cluster."""

    class Meta:
        model = ClusterRedirection
        exclude = (
            "id",
            "cluster",
        )


class OpinionClusterSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for opinion clusters, with their citations and redirections nested."""

    absolute_url = serializers.CharField(
        source="get_absolute_url", read_only=True
    )
    panel = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="person-detail",
        queryset=Person.objects.all(),
        style={"base_template": "input.html"},
    )
    non_participating_judges = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="person-detail",
        queryset=Person.objects.all(),
        style={"base_template": "input.html"},
    )
    docket_id = serializers.ReadOnlyField()
    docket = serializers.HyperlinkedRelatedField(
        many=False,
        view_name="docket-detail",
        queryset=Docket.objects.all(),
        style={"base_template": "input.html"},
    )
    sub_opinions = serializers.HyperlinkedRelatedField(
        many=True,
        view_name="opinion-detail",
        queryset=Opinion.objects.all(),
        style={"base_template": "input.html"},
    )
    citations = CitationSerializer(many=True)
    cluster_redirections = ClusterRedirectionSerializer(
        many=True, read_only=True, source="merged_clusters"
    )

    class Meta:
        model = OpinionCluster
        fields = "__all__"


class TagSerializer(
    RetrieveFilteredFieldsMixin,
    DynamicFieldsMixin,
    HyperlinkedModelSerializerWithId,
):
    """Serializer for tags."""

    class Meta:
        model = Tag
        fields = "__all__"


class V3OAESResultSerializer(DocumentSerializer):
    """The serializer for Oral argument results."""

    snippet = serializers.SerializerMethodField(read_only=True)
    panel_ids = NullableListField(read_only=True)
    timestamp = TimeStampField(read_only=True)

    def get_snippet(self, obj):
        """Get the result's highlighted text."""
        # If the snippet has not yet been set upstream, set it here.
        return get_highlight(obj, "text")

    class Meta:
        document = AudioDocument
        exclude = (
            "text",
            "docket_slug",
            "percolator_query",
            "case_name_full",
            "dateArgued_text",
            "dateReargued_text",
            "dateReargumentDenied_text",
            "court_id_text",
        )


class V3PersonESResultSerializer(DocumentSerializer):
    """The serializer for Person results."""

    class Meta:
        document = PersonDocument
        exclude = ("text", "person_child")


class ExtendedPersonESSerializer(V3PersonESResultSerializer):
    """Extends the Person serializer with all the field we get from the db."""

    snippet = serializers.SerializerMethodField(read_only=True)
    appointer = serializers.ListField(read_only=True)
    court = serializers.ListField(read_only=True)
    court_exact = serializers.ListField(read_only=True)
    position_type = serializers.ListField(read_only=True)
    supervisor = serializers.ListField(read_only=True)
    predecessor = serializers.ListField(read_only=True)
    date_nominated = serializers.ListField(read_only=True)
    date_elected = serializers.ListField(read_only=True)
    date_recess_appointment = serializers.ListField(read_only=True)
    date_referred_to_judicial_committee = serializers.ListField(read_only=True)
    date_judicial_committee_action = serializers.ListField(read_only=True)
    date_hearing = serializers.ListField(read_only=True)
    date_confirmation = serializers.ListField(read_only=True)
    date_start = serializers.ListField(read_only=True)
    date_granularity_start = serializers.ListField(read_only=True)
    date_retirement = serializers.ListField(read_only=True)
    date_termination = serializers.ListField(read_only=True)
    date_granularity_termination = serializers.ListField(read_only=True)
    judicial_committee_action = serializers.ListField(read_only=True)
    nomination_process = serializers.ListField(read_only=True)
    selection_method = serializers.ListField(read_only=True)
    selection_method_id = serializers.ListField(read_only=True)
    termination_reason = serializers.ListField(read_only=True)

    def get_snippet(self, obj):
        """Get the result's highlighted text."""
        # If the snippet has not yet been set upstream, set it here.
        return get_highlight(obj, "text")


class V3OpinionESResultSerializer(DocumentSerializer):
    """The serializer for V3 Opinion Search API results."""

    cluster_id = serializers.IntegerField(read_only=True)

    # Fields from the opinion child
    id = serializers.IntegerField(read_only=True)
    snippet = serializers.SerializerMethodField(read_only=True)
    author_id = serializers.IntegerField(read_only=True)
    type = serializers.SerializerMethodField(read_only=True)
    download_url = serializers.CharField(read_only=True)
    local_path = serializers.CharField(read_only=True)
    cites = NullableListField(read_only=True)
    joined_by_ids = NullableListField(read_only=True)
    panel_ids = NullableListField(read_only=True)
    sibling_ids = NullableListField(read_only=True)
    citation = NullableListField(read_only=True)
    per_curiam = serializers.BooleanField(read_only=True)
    court_exact = serializers.CharField(read_only=True, source="court_id")
    timestamp = TimeStampField(read_only=True)
    status = serializers.SerializerMethodField(read_only=True)

    # Datetime fields for V3
    dateFiled = CoerceDateTimeField(read_only=True)
    dateArgued = CoerceDateTimeField(read_only=True)
    dateReargued = CoerceDateTimeField(read_only=True)
    dateReargumentDenied = CoerceDateTimeField(read_only=True)

    caseName = SuppressHighlightsField(read_only=True)
    court_citation_string = SuppressHighlightsField(read_only=True)
    docketNumber = SuppressHighlightsField(read_only=True)
    suitNature = SuppressHighlightsField(read_only=True)

    def get_type(self, obj):
        """Map the result's opinion type to its V3 value."""
        return inverted_o_type_index_map.get(
            get_value_from_es_obj(obj, "type")
        )

    def get_status(self, obj):
        """Map the result's precedential status to its V3 value."""
        return PRECEDENTIAL_STATUS.get_status_value_reverse(
            get_value_from_es_obj(obj, "status")
        )

    def get_snippet(self, obj):
        """Get the result's highlighted text."""
        # If the snippet has not yet been set upstream, set it here.
        return get_highlight(render_string_or_list(obj), "text")

    class Meta:
        document = OpinionDocument
        exclude = (
            "text",
            "caseNameFull",
            "dateFiled_text",
            "dateArgued_text",
            "dateReargued_text",
            "type_text",
            "dateReargumentDenied_text",
            "posture",
            "syllabus",
            "procedural_history",
            "panel_names",
            "sha1",
        )


class ScoreDataSerializer(serializers.Serializer):
    """Serializer for a result's BM25 score."""

    bm25 = serializers.FloatField(read_only=True, source="bm25_score")


class SemanticSearchScoreSerializer(serializers.Serializer):
    """Serializer for a result's BM25 and semantic scores."""

    bm25 = serializers.FloatField(read_only=True, source="bm25_score")
    semantic = serializers.FloatField(read_only=True, source="semantic_score")


class BaseMetaDataSerializer(serializers.Serializer):
    """The metadata serializer V4 Search API."""

    timestamp = TimeStampField(read_only=True, default_timezone=UTC)
    date_created = TimeStampField(read_only=True, default_timezone=UTC)


class MainDocumentMetaDataSerializer(BaseMetaDataSerializer):
    """The metadata serializer V4 Search API for main documents.

    Includes the score field.
    """

    score = serializers.SerializerMethodField(source="*", read_only=True)

    def get_score(self, obj):
        """Returns the appropriate score serialization for a given result object.

        If the `semantic` keyword is included in the query string with a truthy value,
        this method uses `SemanticSearchScoreSerializer`, which includes both semantic
        and BM25 scores. Otherwise, it defaults to `ScoreDataSerializer`. If the request
        context is not available, it also falls back to `ScoreDataSerializer`.
        """
        request = self.context.get("request", None)
        if not request:
            return ScoreDataSerializer(obj).data

        semantic = request.GET.get("semantic", False)
        serializer_class = (
            SemanticSearchScoreSerializer if semantic else ScoreDataSerializer
        )
        return serializer_class(obj).data


class RECAPMetaDataSerializer(MainDocumentMetaDataSerializer):
    """The metadata serializer for the RECAP search type includes the additional more_docs field."""

    more_docs = serializers.BooleanField(
        read_only=True, source="child_remaining", default=False
    )


class RECAPWebhookMetaDataSerializer(BaseMetaDataSerializer):
    """The metadata serializer for the RECAP search Webhook that includes the additional more_docs field without the score field."""

    more_docs = serializers.BooleanField(
        read_only=True, source="child_remaining", default=False
    )


class MainMetaMixin(serializers.Serializer):
    """Mixin to add nested metadata serializer for main documents."""

    meta = MainDocumentMetaDataSerializer(source="*", read_only=True)


class ChildMetaMixin(serializers.Serializer):
    """Mixin to add nested metadata serializer for child documents."""

    meta = BaseMetaDataSerializer(source="*", read_only=True)


class SCOTUSFieldsMixin(serializers.Serializer):
    """Leave out scotus_fields unless the serializer context sets include_scotus, as the v4 Search API does behind scotus_search_api."""

    scotus_fields: tuple[str, ...] = ()

    def get_fields(self) -> dict[str, serializers.Field]:
        """Return the serializer's fields, without scotus_fields unless the context sets include_scotus."""
        fields = super().get_fields()
        if not self.context.get("include_scotus"):
            for name in self.scotus_fields:
                fields.pop(name, None)
        return fields


class BaseRECAPDocumentESResultSerializer(
    SCOTUSFieldsMixin, DocumentSerializer
):
    """The base serializer class for RECAP_DOCUMENT search type results."""

    scotus_fields = ("uid", "docket_entry_uid")

    # Fields from the RECAPDocument
    cites = NoneToListField(read_only=True, required=False)
    description = HighlightedField(read_only=True)
    short_description = HighlightedField(read_only=True)
    snippet = HighlightedField(read_only=True, source="plain_text")

    class Meta:
        document = ESRECAPDocument
        exclude: tuple[str, ...] = (
            "caseName",
            "case_name_full",
            "docketNumber",
            "suitNature",
            "cause",
            "juryDemand",
            "jurisdictionType",
            "dateArgued",
            "dateFiled",
            "dateTerminated",
            "assignedTo",
            "assigned_to_id",
            "referredTo",
            "referred_to_id",
            "court",
            "court_id",
            "court_citation_string",
            "chapter",
            "trustee_str",
            "date_created",
            "timestamp",
            "pacer_case_id",
            "plain_text",
            "docket_id",
            "capital_case",
            # Texas fields aren't exposed until Texas content is searchable.
            "disposition",
        )


class NestedRECAPDocumentESResultSerializer(
    BaseRECAPDocumentESResultSerializer, ChildMetaMixin
):
    """Mixin to add nested metadata serializer for nested Recap documents."""


class BaseDocketESResultSerializer(SCOTUSFieldsMixin, DocumentSerializer):
    """The serializer class for DOCKETS Search type results."""

    scotus_fields = ("capital_case",)

    # Fields from the Docket.
    referred_to_id = serializers.IntegerField(read_only=True)
    assigned_to_id = serializers.IntegerField(read_only=True)
    dateArgued = CoerceDateField(read_only=True)
    dateFiled = CoerceDateField(read_only=True)
    dateTerminated = CoerceDateField(read_only=True)
    assignedTo = HighlightedField(read_only=True)
    caseName = HighlightedField(read_only=True)
    cause = HighlightedField(read_only=True)
    court_citation_string = HighlightedField(read_only=True)
    docketNumber = HighlightedField(read_only=True)
    juryDemand = HighlightedField(read_only=True)
    referredTo = HighlightedField(read_only=True)
    suitNature = HighlightedField(read_only=True)
    party_id = NoneToListField(read_only=True, required=False)
    party = NoneToListField(read_only=True, required=False)
    attorney_id = NoneToListField(read_only=True, required=False)
    attorney = NoneToListField(read_only=True, required=False)
    firm_id = NoneToListField(read_only=True, required=False)
    firm = NoneToListField(read_only=True, required=False)

    class Meta:
        document = DocketDocument
        exclude: tuple[str, ...] = (
            "_related_instance_to_ignore",
            "docket_child",
            "docket_slug",
            "court_exact",
            "timestamp",
            "date_created",
        )


class RECAPDocumentESResultSerializer(
    BaseRECAPDocumentESResultSerializer, MainMetaMixin
):
    """The serializer for RECAP_DOCUMENT search type results."""

    docket_id = serializers.IntegerField(read_only=True)


class DocketESResultSerializer(MainMetaMixin, BaseDocketESResultSerializer):
    """The serializer class for DOCKETS Search type results."""


class RECAPESResultSerializer(BaseDocketESResultSerializer):
    """The serializer class for RECAP search type results."""

    recap_documents = NestedRECAPDocumentESResultSerializer(
        many=True, read_only=True, source="child_docs"
    )
    meta = RECAPMetaDataSerializer(source="*", read_only=True)


class NestedRECAPDocumentESWebhookSerializer(
    NestedRECAPDocumentESResultSerializer
):
    """The serializer for the documents nested in RECAP webhook results.

    It leaves out the SCOTUS fields, as RECAPESWebhookResultSerializer does.
    """

    class Meta(NestedRECAPDocumentESResultSerializer.Meta):
        exclude = NestedRECAPDocumentESResultSerializer.Meta.exclude + (
            "uid",
            "docket_entry_uid",
        )


class RECAPESWebhookResultSerializer(BaseDocketESResultSerializer):
    """The serializer class for RECAP search Webhooks results."""

    recap_documents = NestedRECAPDocumentESWebhookSerializer(
        many=True, read_only=True, source="child_docs"
    )
    meta = RECAPWebhookMetaDataSerializer(source="*", read_only=True)

    class Meta(BaseDocketESResultSerializer.Meta):
        # SCOTUS fields stay out of webhooks until SCOTUS gets its own
        # webhook version.
        exclude = BaseDocketESResultSerializer.Meta.exclude + ("capital_case",)


class RECAPESWebhookV3ResultSerializer(BaseDocketESResultSerializer):
    """The serializer class for v3 RECAP search Webhooks results.

    Pass include_scotus in the context to send the SCOTUS fields, as the v4
    Search API does.
    """

    recap_documents = NestedRECAPDocumentESResultSerializer(
        many=True, read_only=True, source="child_docs"
    )
    meta = RECAPWebhookMetaDataSerializer(source="*", read_only=True)


class OpinionDocumentESResultSerializer(ChildMetaMixin, DocumentSerializer):
    """The serializer for OpinionDocument results."""

    snippet = HighlightedField(read_only=True, source="text")
    joined_by_ids = NoneToListField(read_only=True, required=False)

    class Meta:
        document = OpinionDocument
        fields = (
            "id",
            "author_id",
            "type",
            "per_curiam",
            "download_url",
            "local_path",
            "sha1",
            "cites",
            "ordering_key",
        )


class OpinionClusterBaseESResultSerializer(DocumentSerializer):
    """The serializer for OpinionCluster Search results."""

    opinions = OpinionDocumentESResultSerializer(
        many=True, read_only=True, source="child_docs"
    )
    dateArgued = CoerceDateField(read_only=True)
    dateFiled = CoerceDateField(read_only=True)
    dateReargued = CoerceDateField(read_only=True)
    dateReargumentDenied = CoerceDateField(read_only=True)
    caseName = HighlightedField(read_only=True)
    court_citation_string = HighlightedField(read_only=True)
    docketNumber = HighlightedField(read_only=True)
    suitNature = HighlightedField(read_only=True)
    panel_names = NoneToListField(read_only=True, required=False)
    citation = NoneToListField(read_only=True, required=False)
    sibling_ids = NoneToListField(read_only=True, required=False)
    panel_ids = NoneToListField(read_only=True, required=False)

    class Meta:
        document = OpinionClusterDocument
        exclude = (
            "court_exact",
            "_related_instance_to_ignore",
            "cluster_child",
            "date_created",
            "timestamp",
        )


class OpinionClusterESResultSerializer(
    OpinionClusterBaseESResultSerializer, MainMetaMixin
):
    """The serializer for OpinionCluster Search results."""


class OpinionClusterWebhookResultSerializer(
    OpinionClusterBaseESResultSerializer
):
    """The serializer class for OpinionCluster search Webhooks results."""

    meta = BaseMetaDataSerializer(source="*", read_only=True)


class PositionESResultSerializer(ChildMetaMixin, DocumentSerializer):
    """The serializer for Positions Search results."""

    class Meta:
        document = PositionDocument
        exclude = (
            "absolute_url",
            "absolute_url",
            "date_granularity_dob",
            "date_granularity_dod",
            "id",
            "alias_ids",
            "races",
            "political_affiliation_id",
            "fjc_id",
            "name",
            "gender",
            "religion",
            "alias",
            "dob",
            "dod",
            "dob_city",
            "dob_state",
            "dob_state_id",
            "political_affiliation",
            "positions",
            "aba_rating",
            "school",
            "_related_instance_to_ignore",
            "person_child",
            "date_created",
            "timestamp",
        )


class PersonESResultSerializer(MainMetaMixin, DocumentSerializer):
    """The serializer for Person Search results."""

    name = HighlightedField(read_only=True)
    dob_city = HighlightedField(read_only=True)
    dob_state_id = HighlightedField(read_only=True)
    dob = CoerceDateField(read_only=True)
    dod = CoerceDateField(read_only=True)
    political_affiliation = NoneToListField(read_only=True, required=False)
    political_affiliation_id = NoneToListField(read_only=True, required=False)
    aba_rating = NoneToListField(read_only=True, required=False)
    school = NoneToListField(read_only=True, required=False)
    races = NoneToListField(read_only=True, required=False)
    alias = NoneToListField(read_only=True, required=False)
    alias_ids = NoneToListField(read_only=True, required=False)
    positions = PositionESResultSerializer(
        many=True, read_only=True, source="child_docs"
    )

    class Meta:
        document = PersonDocument
        exclude = (
            "_related_instance_to_ignore",
            "person_child",
            "name_reverse",
            "date_created",
            "timestamp",
        )


class OAESResultSerializer(MainMetaMixin, DocumentSerializer):
    """The serializer for V4 Oral argument results."""

    snippet = HighlightedField(read_only=True, source="text")
    dateArgued = CoerceDateField(read_only=True)
    dateReargued = CoerceDateField(read_only=True)
    dateReargumentDenied = CoerceDateField(read_only=True)
    panel_ids = NoneToListField(read_only=True)
    caseName = HighlightedField(read_only=True)
    judge = HighlightedField(read_only=True)
    docketNumber = HighlightedField(read_only=True)
    court_citation_string = HighlightedField(read_only=True)

    class Meta:
        document = AudioDocument
        exclude = (
            "court_exact",
            "text",
            "docket_slug",
            "percolator_query",
            "dateArgued_text",
            "dateReargued_text",
            "dateReargumentDenied_text",
            "court_id_text",
            "timestamp",
            "date_created",
        )


class V3RECAPDocumentESResultSerializer(DocumentSerializer):
    """The V3 serializer class for RECAP search type results."""

    referred_to_id = serializers.IntegerField(read_only=True)
    assigned_to_id = serializers.IntegerField(read_only=True)
    description = HighlightedField(read_only=True)
    short_description = HighlightedField(read_only=True)
    snippet = serializers.SerializerMethodField(read_only=True)
    court_exact = serializers.CharField(read_only=True, source="court_id")
    timestamp = TimeStampField(read_only=True)

    def get_snippet(self, obj):
        """Get the result's highlighted plain text."""
        # If the snippet has not yet been set upstream, set it here.
        return get_highlight(obj, "plain_text")

    class Meta:
        document = ESRECAPDocument
        exclude = (
            "case_name_full",
            "date_created",
            "pacer_case_id",
            "plain_text",
            "docket_absolute_url",
            "chapter",
            "cites",
            "pacer_doc_id",
            "trustee_str",
            "capital_case",
            "uid",
            "docket_entry_uid",
            "disposition",
        )


class VectorSerializer(serializers.Serializer):
    """Serializer for an optional embedding of exactly ``EMBEDDING_DIMENSIONS`` floats."""

    embedding = serializers.ListField(
        child=serializers.FloatField(),
        min_length=settings.EMBEDDING_DIMENSIONS,
        max_length=settings.EMBEDDING_DIMENSIONS,
        required=False,
    )
