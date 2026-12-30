"""REST API viewsets for search models and search queries."""

from dataclasses import dataclass
from http import HTTPStatus
from typing import cast

from django.db.models import Prefetch, QuerySet
from django.http.response import Http404
from django.urls import reverse
from rest_framework import pagination, permissions, response, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import (
    DjangoModelPermissions,
    DjangoModelPermissionsOrAnonReadOnly,
)
from rest_framework.renderers import BrowsableAPIRenderer, JSONRenderer
from rest_framework.response import Response
from rest_framework.serializers import ValidationError

from cl.api.api_permissions import V3APIPermission
from cl.api.pagination import ESCursorPagination
from cl.api.utils import (
    DeferredFieldsMixin,
    LoggingMixin,
    NoFilterCacheListMixin,
    WaffleFlagMixin,
)
from cl.lib.elasticsearch_utils import do_es_api_query
from cl.lib.search_utils import scotus_search_api_enabled
from cl.search import api_utils
from cl.search.api_renderers import SafeXMLRenderer
from cl.search.api_serializers import (
    BankruptcyInformationSerializer,
    CourtSerializer,
    DocketEntrySerializer,
    DocketESResultSerializer,
    DocketSerializer,
    ExtendedPersonESSerializer,
    FloridaDocketEntrySerializer,
    FloridaDocumentListSerializer,
    FloridaDocumentSerializer,
    OAESResultSerializer,
    OpinionClusterESResultSerializer,
    OpinionClusterSerializer,
    OpinionsCitedSerializer,
    OpinionSerializer,
    OriginalCourtInformationSerializer,
    PersonESResultSerializer,
    RECAPDocumentESResultSerializer,
    RECAPDocumentSerializer,
    RECAPESResultSerializer,
    SCOTUSDocketEntrySerializer,
    ScotusDocketMetadataSerializer,
    SCOTUSDocumentListSerializer,
    SCOTUSDocumentSerializer,
    TagSerializer,
    TexasDocketEntrySerializer,
    TexasDocumentListSerializer,
    TexasDocumentSerializer,
    V3OAESResultSerializer,
    V3OpinionESResultSerializer,
    V3RECAPDocumentESResultSerializer,
    VectorSerializer,
)
from cl.search.constants import SEARCH_HL_TAG
from cl.search.documents import (
    AudioDocument,
    DocketDocument,
    OpinionClusterDocument,
    PersonDocument,
)
from cl.search.es_docket_sources import SCOTUS_ES_SOURCE
from cl.search.filters import (
    CourtFilter,
    DocketEntryFilter,
    DocketFilter,
    FloridaDocketEntryFilter,
    FloridaDocumentFilter,
    OpinionClusterFilter,
    OpinionFilter,
    OpinionsCitedFilter,
    RECAPDocumentFilter,
    SCOTUSDocketEntryFilter,
    ScotusDocketMetadataFilter,
    SCOTUSDocumentFilter,
    TexasDocketEntryFilter,
    TexasDocumentFilter,
)
from cl.search.forms import SearchForm
from cl.search.models import (
    SEARCH_TYPES,
    BankruptcyInformation,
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


class OriginatingCourtInformationViewSet(
    DeferredFieldsMixin, viewsets.ModelViewSet
):
    """API endpoint for originating court information."""

    serializer_class = OriginalCourtInformationSerializer
    permission_classes = [
        DjangoModelPermissions,
        V3APIPermission,
    ]
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = OriginatingCourtInformation.objects.all().order_by("-id")


class BankruptcyInformationViewSet(
    NoFilterCacheListMixin, DeferredFieldsMixin, viewsets.ModelViewSet
):
    """API endpoint for bankruptcy information."""

    serializer_class = BankruptcyInformationSerializer
    permission_classes = [
        DjangoModelPermissions,
        V3APIPermission,
    ]
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = (
        BankruptcyInformation.objects.select_related("docket")
        .only(
            "id",
            "date_created",
            "date_modified",
            "date_converted",
            "date_last_to_file_claims",
            "date_last_to_file_govt",
            "date_debtor_dismissed",
            "chapter",
            "trustee_str",
            "docket__id",
        )
        .order_by("-id")
    )


class DocketViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ModelViewSet,
):
    """API endpoint for dockets."""

    serializer_class = DocketSerializer
    filterset_class = DocketFilter
    permission_classes = [
        DjangoModelPermissions,
        V3APIPermission,
    ]
    ordering_fields = (
        "id",
        "date_created",
        "date_modified",
        "date_blocked",
        "date_filed",
        "date_terminated",
        "date_last_filing",
    )
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = (
        Docket.objects.select_related(
            "court",
            "assigned_to",
            "referred_to",
            "originating_court_information",
            "idb_data",
            "bankruptcy_information",
        )
        .prefetch_related("panel", "clusters", "audio_files", "tags")
        .order_by("-id")
    )


class DocketEntryViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ModelViewSet,
):
    """API endpoint for docket entries, with their RECAP documents."""

    permission_classes = (DjangoModelPermissions, V3APIPermission)
    serializer_class = DocketEntrySerializer
    filterset_class = DocketEntryFilter
    ordering_fields = (
        "id",
        "date_created",
        "date_modified",
        "date_filed",
        "recap_sequence_number",
        "entry_number",
    )
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = (
        DocketEntry.objects.select_related(
            "docket",  # For links back to dockets
        )
        .prefetch_related(
            "recap_documents",  # Sub items
            "recap_documents__tags",  # Sub-sub items
            "tags",  # Tags on docket entries
        )
        .order_by("-id")
    )


class RECAPDocumentViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ModelViewSet,
):
    """API endpoint for RECAP documents."""

    permission_classes = (DjangoModelPermissions, V3APIPermission)
    serializer_class = RECAPDocumentSerializer
    filterset_class = RECAPDocumentFilter
    ordering_fields = ("id", "date_created", "date_modified", "date_upload")
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = (
        RECAPDocument.objects.select_related(
            "docket_entry", "docket_entry__docket"
        )
        .prefetch_related("tags")
        .order_by("-id")
    )


class BaseSourceReadOnlyViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ReadOnlyModelViewSet,
):
    """Base read-only viewset for models of a single docket source."""

    permission_classes = (DjangoModelPermissions,)
    ordering = "-id"
    ordering_fields: tuple[str, ...] = ("id", "date_created", "date_modified")
    cursor_ordering_fields = ["id", "date_created", "date_modified"]


class ScotusDocketMetadataViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """SCOTUS-specific docket metadata, hidden until its flag is enabled."""

    waffle_flag = "scotus-api"
    serializer_class = ScotusDocketMetadataSerializer
    filterset_class = ScotusDocketMetadataFilter
    queryset = ScotusDocketMetadata.objects.order_by("-id")


class SCOTUSDocketEntryViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """SCOTUS docket entries, with their documents nested."""

    waffle_flag = "scotus-api"
    serializer_class = SCOTUSDocketEntrySerializer
    filterset_class = SCOTUSDocketEntryFilter
    # The nested documents' absolute_url needs the docket's slug, so only it
    # is read from the docket; the entry's own columns are left to
    # DeferredFieldsMixin. Entries without attachments keep an empty
    # placeholder document for ES, which isn't a real document, so it's left
    # out. The nested documents never include plain_text, so it isn't read
    # either.
    queryset = (
        SCOTUSDocketEntry.objects.select_related("docket")
        .only(
            *(field.name for field in SCOTUSDocketEntry._meta.concrete_fields),
            "docket__slug",
        )
        .prefetch_related(
            Prefetch(
                "scotus_documents",
                queryset=SCOTUSDocument.objects.exclude(url="").defer(
                    "plain_text"
                ),
            )
        )
        .order_by("-id")
    )


class SCOTUSDocumentViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """Documents filed in SCOTUS docket entries."""

    waffle_flag = "scotus-api"
    serializer_class = SCOTUSDocumentSerializer
    filterset_class = SCOTUSDocumentFilter
    ordering_fields = (
        *BaseSourceReadOnlyViewSet.ordering_fields,
        "document_number",
    )
    # absolute_url needs the entry's docket_id and the docket's slug, so only
    # those are read from the joined tables; the document's own columns are
    # left to DeferredFieldsMixin. Placeholders, the empty documents of
    # entries without attachments, are left out.
    queryset = (
        SCOTUSDocument.objects.exclude(url="")
        .select_related("docket_entry__docket")
        .only(
            *(field.name for field in SCOTUSDocument._meta.concrete_fields),
            "docket_entry__docket__slug",
        )
        .order_by("-id")
    )

    def get_serializer_class(self) -> type[SCOTUSDocumentSerializer]:
        """Return a serializer without plain_text for list pages."""
        if self.action == "list":
            return SCOTUSDocumentListSerializer
        return SCOTUSDocumentSerializer

    def get_queryset(self) -> QuerySet[SCOTUSDocument]:
        """Return the documents, not loading plain_text for list pages."""
        queryset = super().get_queryset()
        if self.action == "list":
            return queryset.defer("plain_text")
        return queryset


class TexasDocketEntryViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """Texas docket entries, with their documents nested."""

    waffle_flag = "texas-api"
    serializer_class = TexasDocketEntrySerializer
    filterset_class = TexasDocketEntryFilter
    # The nested documents' absolute_url needs the docket's slug, so only it
    # is read from the docket; the entry's own columns are left to
    # DeferredFieldsMixin. The nested documents never include plain_text, so
    # it isn't read either. Ordering by id overrides the model's
    # sequence_number ordering, which has no index.
    queryset = (
        TexasDocketEntry.objects.select_related("docket")
        .only(
            *(field.name for field in TexasDocketEntry._meta.concrete_fields),
            "docket__slug",
        )
        .prefetch_related(
            Prefetch(
                "texasdocument_set",
                queryset=TexasDocument.objects.defer("plain_text").order_by(
                    "id"
                ),
            )
        )
        .order_by("-id")
    )


class TexasDocumentViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """Documents filed in Texas docket entries."""

    waffle_flag = "texas-api"
    serializer_class = TexasDocumentSerializer
    filterset_class = TexasDocumentFilter
    # absolute_url needs the entry's docket_id and the docket's slug, so only
    # those are read from the joined tables; the document's own columns are
    # left to DeferredFieldsMixin.
    queryset = (
        TexasDocument.objects.select_related("docket_entry__docket")
        .only(
            *(field.name for field in TexasDocument._meta.concrete_fields),
            "docket_entry__docket__slug",
        )
        .order_by("-id")
    )

    def get_serializer_class(self) -> type[TexasDocumentSerializer]:
        """Return a serializer without plain_text for list pages."""
        if self.action == "list":
            return TexasDocumentListSerializer
        return TexasDocumentSerializer

    def get_queryset(self) -> QuerySet[TexasDocument]:
        """Return the documents, not loading plain_text for list pages."""
        queryset = super().get_queryset()
        if self.action == "list":
            return queryset.defer("plain_text")
        return queryset


class FloridaDocketEntryViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """Florida docket entries, with their documents nested."""

    waffle_flag = "florida-api"
    serializer_class = FloridaDocketEntrySerializer
    filterset_class = FloridaDocketEntryFilter
    # The nested documents' absolute_url needs the docket's slug, so only it
    # is read from the docket; the entry's own columns are left to
    # DeferredFieldsMixin. The nested documents never include plain_text, so
    # it isn't read either. Placeholders, the empty documents of entries
    # without attachments, are left out. Ordering by id overrides the model's
    # date_filed ordering, which has no index.
    queryset = (
        FloridaDocketEntry.objects.select_related("docket")
        .only(
            *(
                field.name
                for field in FloridaDocketEntry._meta.concrete_fields
            ),
            "docket__slug",
        )
        .prefetch_related(
            Prefetch(
                "documents",
                queryset=FloridaDocument.objects.exclude(url="")
                .defer("plain_text")
                .order_by("id"),
            )
        )
        .order_by("-id")
    )


class FloridaDocumentViewSet(WaffleFlagMixin, BaseSourceReadOnlyViewSet):
    """Documents filed in Florida docket entries, without the placeholders of entries that have none."""

    waffle_flag = "florida-api"
    serializer_class = FloridaDocumentSerializer
    filterset_class = FloridaDocumentFilter
    # absolute_url needs the entry's docket_id and the docket's slug, so only
    # those are read from the joined tables; the document's own columns are
    # left to DeferredFieldsMixin.
    queryset = (
        FloridaDocument.objects.select_related("docket_entry__docket")
        .only(
            *(field.name for field in FloridaDocument._meta.concrete_fields),
            "docket_entry__docket__slug",
        )
        .exclude(url="")
        .order_by("-id")
    )

    def get_serializer_class(self) -> type[FloridaDocumentSerializer]:
        """Return a serializer without plain_text for list pages."""
        if self.action == "list":
            return FloridaDocumentListSerializer
        return FloridaDocumentSerializer

    def get_queryset(self) -> QuerySet[FloridaDocument]:
        """Return the documents, not loading plain_text for list pages."""
        queryset = super().get_queryset()
        if self.action == "list":
            return queryset.defer("plain_text")
        return queryset


class CourtViewSet(LoggingMixin, DeferredFieldsMixin, viewsets.ModelViewSet):
    """API endpoint for courts other than testing courts, allowing deep pagination."""

    serializer_class = CourtSerializer
    filterset_class = CourtFilter
    permission_classes = [
        DjangoModelPermissionsOrAnonReadOnly,
        V3APIPermission,
    ]
    ordering_fields = (
        "id",
        "date_modified",
        "position",
        "start_date",
        "end_date",
    )
    queryset = Court.objects.exclude(
        jurisdiction=Court.TESTING_COURT
    ).order_by("position")
    # Our default pagination blocks deep pagination by overriding
    # PageNumberPagination. Allow deep pagination, by overriding our default
    # with this base class.
    pagination_class = PageNumberPagination


class OpinionClusterViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ModelViewSet,
):
    """API endpoint for opinion clusters, redirecting deleted clusters."""

    serializer_class = OpinionClusterSerializer
    filterset_class = OpinionClusterFilter
    permission_classes = [
        DjangoModelPermissions,
        V3APIPermission,
    ]
    ordering_fields = (
        "id",
        "date_created",
        "date_modified",
        "date_filed",
        "citation_count",
        "date_blocked",
    )
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = OpinionCluster.objects.prefetch_related(
        Prefetch(
            "sub_opinions", queryset=Opinion.objects.order_by("ordering_key")
        ),
        "panel",
        "non_participating_judges",
        "citations",
        "merged_clusters",
    ).order_by("-id")

    def retrieve(self, request, *args, **kwargs):
        """Get a cluster, or follow the redirection for a deleted cluster.

        Clusters deleted because they were sealed get a 410 response, and
        other redirected clusters get a 301 to their new cluster.

        Raises:
            Http404: If the cluster doesn't exist and has no redirection.
        """
        try:
            # First, try to get the object normally
            return super().retrieve(request, *args, **kwargs)
        except Http404 as exc:
            pk = kwargs.get("pk")
            try:
                redirection = ClusterRedirection.objects.get(
                    deleted_cluster_id=int(pk)
                )
            except ValueError, TypeError, ClusterRedirection.DoesNotExist:
                raise exc

            if redirection.reason == ClusterRedirection.SEALED:
                message = dict(ClusterRedirection.REDIRECTION_REASON)[
                    ClusterRedirection.SEALED
                ]
                return Response({"detail": message}, status=HTTPStatus.GONE)

            cluster_id = redirection.cluster_id
            redirect_kwargs = kwargs.copy()
            redirect_kwargs["pk"] = cluster_id
            redirection_url = reverse(
                "opinioncluster-detail",
                kwargs=redirect_kwargs,
            )
            absolute_new_url = request.build_absolute_uri(redirection_url)

            return Response(
                status=HTTPStatus.MOVED_PERMANENTLY,
                headers={"Location": absolute_new_url},
            )


class OpinionViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ModelViewSet,
):
    """API endpoint for opinions."""

    serializer_class = OpinionSerializer
    filterset_class = OpinionFilter
    permission_classes = [
        DjangoModelPermissions,
        V3APIPermission,
    ]
    # keep the order as in `settings.rest_framework.DEFAULT_RENDERER_CLASSES`
    # but using `SafeXMLRenderer` to handle invalid characters
    renderer_classes = [JSONRenderer, BrowsableAPIRenderer, SafeXMLRenderer]
    ordering_fields = (
        "id",
        "date_created",
        "date_modified",
    )
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = (
        Opinion.objects.select_related("cluster", "author")
        .prefetch_related(
            "joined_by",
            Prefetch("opinions_cited", queryset=Opinion.objects.only("id")),
        )
        .order_by("-id")
    )


class OpinionsCitedViewSet(
    LoggingMixin,
    NoFilterCacheListMixin,
    DeferredFieldsMixin,
    viewsets.ModelViewSet,
):
    """API endpoint for citations between opinions."""

    serializer_class = OpinionsCitedSerializer
    filterset_class = OpinionsCitedFilter
    permission_classes = [
        DjangoModelPermissions,
        V3APIPermission,
    ]
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = ["id"]
    queryset = OpinionsCited.objects.all().order_by("-id")


class TagViewSet(LoggingMixin, DeferredFieldsMixin, viewsets.ModelViewSet):
    """API endpoint for tags."""

    permission_classes = (DjangoModelPermissions, V3APIPermission)
    serializer_class = TagSerializer
    # Default cursor ordering key
    ordering = "-id"
    # Additional cursor ordering fields
    cursor_ordering_fields = [
        "id",
        "date_created",
        "date_modified",
    ]
    queryset = Tag.objects.all().order_by("-id")


class SearchViewSet(LoggingMixin, viewsets.ViewSet):
    """V3 search API endpoint."""

    # Default permissions use Django permissions, so here we AllowAny,
    # but folks will need to log in to get past the thresholds.
    permission_classes = (permissions.AllowAny, V3APIPermission)

    def list(self, request, *args, **kwargs):
        """Search and return a page of results, or the form's errors with a 400 status."""
        search_form = SearchForm(request.GET)
        if search_form.is_valid():
            cd = search_form.cleaned_data
            search_type = cd["type"]
            paginator = pagination.PageNumberPagination()
            sl = api_utils.get_object_list(
                request,
                cd=cd,
                paginator=paginator,
            )
            result_page = paginator.paginate_queryset(sl, request)
            match search_type:
                case SEARCH_TYPES.ORAL_ARGUMENT:
                    serializer = V3OAESResultSerializer(result_page, many=True)
                case SEARCH_TYPES.PEOPLE:
                    serializer = ExtendedPersonESSerializer(
                        result_page, many=True
                    )
                case SEARCH_TYPES.RECAP | SEARCH_TYPES.DOCKETS:
                    serializer = V3RECAPDocumentESResultSerializer(
                        result_page, many=True
                    )
                case _:
                    # Default to Opinion type.
                    serializer = V3OpinionESResultSerializer(
                        result_page, many=True
                    )

            return paginator.get_paginated_response(serializer.data)
        # Invalid search.
        return response.Response(
            search_form.errors, status=HTTPStatus.BAD_REQUEST
        )


@dataclass(kw_only=True, frozen=True)
class _ESResultSerializer[Document, Serializer]:
    document: type[Document]
    serializer: type[Serializer]


@dataclass(kw_only=True, frozen=True)
class _ESResultSerializers:
    recap: _ESResultSerializer[
        DocketDocument,
        RECAPESResultSerializer,
    ]
    docket: _ESResultSerializer[
        DocketDocument,
        DocketESResultSerializer,
    ]
    recap_document: _ESResultSerializer[
        DocketDocument,
        RECAPDocumentESResultSerializer,
    ]
    opinion: _ESResultSerializer[
        OpinionClusterDocument,
        OpinionClusterESResultSerializer,
    ]
    person: _ESResultSerializer[
        PersonDocument,
        PersonESResultSerializer,
    ]
    oral_argument: _ESResultSerializer[
        AudioDocument,
        OAESResultSerializer,
    ]


class SearchV4ViewSet(LoggingMixin, viewsets.ViewSet):
    """V4 search API endpoint, with semantic search for posted embeddings."""

    # Search results aren't backed by a model, so the project-wide
    # DjangoModelPermissions default doesn't apply. Require authentication
    # to prevent anonymous crawlers from spreading expensive queries across
    # multiple IPs and overloading Elasticsearch.
    permission_classes = (permissions.IsAuthenticated,)

    search_serializers = _ESResultSerializers(
        recap=_ESResultSerializer(
            document=DocketDocument,
            serializer=RECAPESResultSerializer,
        ),
        docket=_ESResultSerializer(
            document=DocketDocument,
            serializer=DocketESResultSerializer,
        ),
        recap_document=_ESResultSerializer(
            document=DocketDocument,
            serializer=RECAPDocumentESResultSerializer,
        ),
        opinion=_ESResultSerializer(
            document=OpinionClusterDocument,
            serializer=OpinionClusterESResultSerializer,
        ),
        person=_ESResultSerializer(
            document=PersonDocument,
            serializer=PersonESResultSerializer,
        ),
        oral_argument=_ESResultSerializer(
            document=AudioDocument,
            serializer=OAESResultSerializer,
        ),
    )

    def execute_es_search(self, cleaned_data, request) -> Response:
        """Execute Elasticsearch search for the given cleaned data and request object.

        Args:
            cleaned_data: Validated and cleaned data from the request query
                parameters.
            request: The request object.

        Returns:
            Response object with paginated search results or validation
            errors.
        """
        search_type = cleaned_data["type"]
        match search_type:
            case SEARCH_TYPES.RECAP:
                result_serializer = self.search_serializers.recap
            case SEARCH_TYPES.DOCKETS:
                result_serializer = self.search_serializers.docket
            case SEARCH_TYPES.RECAP_DOCUMENT:
                result_serializer = self.search_serializers.recap_document
            case SEARCH_TYPES.OPINION:
                result_serializer = self.search_serializers.opinion
            case SEARCH_TYPES.PEOPLE:
                result_serializer = self.search_serializers.person
            case SEARCH_TYPES.ORAL_ARGUMENT:
                result_serializer = self.search_serializers.oral_argument
            case _:
                raise NotFound(
                    detail="Search type not found or not supported."
                )

        search_query = result_serializer.document.search()

        paginator = ESCursorPagination()
        cleaned_data["request_date"] = (
            paginator.initialize_context_from_request(request, search_type)
        )
        include_scotus = scotus_search_api_enabled(request)
        cleaned_data["include_sources"] = (
            (SCOTUS_ES_SOURCE.name,) if include_scotus else ()
        )
        highlighting_fields = {}
        main_query, child_docs_query = do_es_api_query(
            search_query,
            cleaned_data,
            highlighting_fields,
            SEARCH_HL_TAG,
            request.version,
        )
        es_list_instance = api_utils.CursorESList(
            main_query, child_docs_query, None, None, cleaned_data, request
        )
        results_page, cached_response = paginator.paginate_es_list(
            es_list_instance, request
        )

        # Avoid displaying the extra document used to determine if more
        # documents remain.
        results_page = api_utils.limit_api_results_to_page(
            results_page, paginator.cursor, cached_response
        )

        serializer_class = result_serializer.serializer
        serializer = serializer_class(
            results_page,
            many=True,
            context={
                "request": request,
                "include_scotus": include_scotus,
            },
        )
        # Because of `many=True`, above, the serializer produces a `list[dict]`
        # Note: this isn't precisely a `list[dict]` it is actually a
        # `ReturnList[ReturnDict]`
        result_list = cast("list[dict]", serializer.data)
        return paginator.get_es_paginated_response(
            result_list, cached_response
        )

    def list(self, request, *args, **kwargs):
        """Search and return a page of results, or the form's errors with a 400 status."""
        search_form = SearchForm(request.GET, request=request)
        if search_form.is_valid():
            cd = search_form.cleaned_data
            return self.execute_es_search(cd, request)

        # Invalid search.
        return response.Response(
            search_form.errors, status=HTTPStatus.BAD_REQUEST
        )

    def create(self, request, *args, **kwargs):
        """Run a semantic opinion search with the posted embedding.

        Invalid query parameters or body return their errors with a 400
        status.

        Raises:
            ValidationError: If the search type isn't opinions, ``semantic``
                isn't set, or no embedding was posted.
        """
        # Validate query parameters (from URL) and request body (JSON)
        query_params = SearchForm(request.GET, request=request)
        request_body = VectorSerializer(data=request.data)
        if not all([query_params.is_valid(), request_body.is_valid()]):
            # Merge validation errors from both sources
            combined_errors = query_params.errors | request_body.errors
            return response.Response(
                combined_errors, status=HTTPStatus.BAD_REQUEST
            )

        # Extract validated data
        cd = query_params.cleaned_data
        data = request_body.validated_data
        # Restrict semantic search to supported types (currently only OPINION).
        if cd["type"] not in [SEARCH_TYPES.OPINION]:
            raise ValidationError(
                {
                    "type": [
                        f"Unsupported search type '{cd['type']}'. "
                        f"Semantic search is only supported for type '{SEARCH_TYPES.OPINION}'."
                    ]
                }
            )
        # Enforce semantic search flag in query params
        if not cd["semantic"]:
            raise ValidationError(
                {
                    "semantic": [
                        "Semantic search requires `semantic=true` in the query string."
                    ]
                }
            )
        # Ensure the request body includes a valid embedding/vector
        if not data:
            raise ValidationError(
                {
                    "embedding": [
                        (
                            "You must provide an embedding vector in the request body when "
                            "using semantic search."
                        )
                    ]
                }
            )

        # Attach embedding to query params and run the actual ES query
        cd["embedding"] = data["embedding"]
        return self.execute_es_search(cd, request)
