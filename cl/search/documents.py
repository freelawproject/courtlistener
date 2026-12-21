"""Elasticsearch documents and percolators for CourtListener's search indices."""

from collections.abc import Callable
from datetime import date, datetime
from functools import partial
from typing import Any, TypedDict

from django.conf import settings
from django.http import QueryDict
from django.utils.html import escape, strip_tags
from django_elasticsearch_dsl import Document, fields
from elasticsearch.dsl import DenseVector
from elasticsearch.dsl import Document as DSLDocument

from cl.alerts.models import Alert
from cl.audio.audio_sources import AudioSources
from cl.audio.models import Audio
from cl.corpus_importer.utils import is_bankruptcy_court
from cl.custom_filters.templatetags.extras import render_string_or_list
from cl.custom_filters.templatetags.text_filters import (
    best_case_name,
    html_decode,
)
from cl.lib.command_utils import logger
from cl.lib.elasticsearch_utils import (
    CSVSerializableDocumentMixin,
    build_es_base_query,
)
from cl.lib.fields import JoinField, PercolatorField
from cl.lib.search_index_utils import (
    get_parties_from_case_name,
    get_parties_from_case_name_bankr,
    null_map,
)
from cl.lib.utils import deepgetattr
from cl.people_db.models import (
    DATE_GRANULARITIES,
    Attorney,
    AttorneyOrganization,
    Person,
    Position,
    Role,
)
from cl.search.cluster_sources import ClusterSources
from cl.search.constants import (
    PEOPLE_ES_HL_FIELDS,
    PEOPLE_ES_HL_KEYWORD_FIELDS,
    SEARCH_OPINION_CHILD_HL_FIELDS,
    SEARCH_OPINION_HL_FIELDS,
    SEARCH_ORAL_ARGUMENT_ES_HL_FIELDS,
    SEARCH_RECAP_CHILD_HL_FIELDS,
    SEARCH_RECAP_HL_FIELDS,
    o_type_index_map,
)
from cl.search.es_docket_sources import SourceDocument, es_uid
from cl.search.es_indices import (
    opinion_index,
    oral_arguments_index,
    oral_arguments_percolator_index,
    parenthetical_group_index,
    people_db_index,
    recap_index,
)
from cl.search.forms import SearchForm
from cl.search.models import (
    PRECEDENTIAL_STATUS,
    BankruptcyInformation,
    Citation,
    Docket,
    FloridaDocument,
    Opinion,
    OpinionCluster,
    ParentheticalGroup,
    RECAPDocument,
    SCOTUSDocument,
)
from cl.search.state.florida.models import florida_local_date


class PreparePercolatorQueryMixin:
    """Mixin that prepares a percolator document's timestamp and query from an alert."""

    def prepare_timestamp(self, instance):
        """Use the current UTC time as the timestamp."""
        return datetime.utcnow()

    def prepare_percolator_query(self, instance):
        """Build the percolator query from the alert's query string.

        Returns:
            The query as a dict, or None if the alert's query is invalid or
            builds no query.
        """
        from cl.alerts.utils import build_plain_percolator_query

        qd = QueryDict(instance.query.encode(), mutable=True)
        # For RECAP/Opinions percolator queries, we use
        # build_plain_percolator_query to build the query. It does not add a
        # custom function_score, so there is no need to remove the
        # order_by sorting key as it is ignored.
        search_form = SearchForm(qd)
        if not search_form.is_valid():
            logger.warning(
                f"The query {qd} associated with Alert ID {instance.pk} is "
                "invalid and was not indexed."
            )
            return None

        cd = search_form.cleaned_data
        query = build_plain_percolator_query(cd)
        return query.to_dict() if query else None


@parenthetical_group_index.document
class ParentheticalGroupDocument(CSVSerializableDocumentMixin, Document):
    """Search document for a parenthetical group, with its opinion's cluster details."""

    author_id = fields.IntegerField(attr="opinion.author_id")
    caseName = fields.TextField(attr="opinion.cluster.case_name")
    citeCount = fields.IntegerField(attr="opinion.cluster.citation_count")
    citation = fields.ListField(
        fields.KeywordField(),
    )
    cites = fields.ListField(
        fields.IntegerField(),
    )
    cluster_id = fields.IntegerField(attr="opinion.cluster_id")
    court_id = fields.KeywordField(attr="opinion.cluster.docket.court.pk")
    dateFiled = fields.DateField(attr="opinion.cluster.date_filed")
    describing_opinion_cluster_id = fields.KeywordField(
        attr="representative.describing_opinion.cluster.id"
    )
    describing_opinion_cluster_slug = fields.KeywordField(
        attr="representative.describing_opinion.cluster.slug"
    )
    docket_id = fields.IntegerField(attr="opinion.cluster.docket_id")
    docketNumber = fields.TextField(
        attr="opinion.cluster.docket.docket_number",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="opinion.cluster.docket.docket_number",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    judge = fields.TextField(
        attr="opinion.cluster.judges",
    )
    lexisCite = fields.ListField(
        fields.KeywordField(),
    )
    neutralCite = fields.ListField(
        fields.KeywordField(),
    )
    opinion_cluster_slug = fields.KeywordField(attr="opinion.cluster.slug")
    opinion_extracted_by_ocr = fields.BooleanField(
        attr="opinion.extracted_by_ocr"
    )
    panel_ids = fields.ListField(
        fields.IntegerField(),
    )
    representative_score = fields.KeywordField(attr="representative.score")
    representative_text = fields.TextField(
        attr="representative.text",
    )
    status = fields.KeywordField()
    suitNature = fields.TextField(
        attr="opinion.cluster.nature_of_suit",
    )

    class Django:
        model = ParentheticalGroup
        fields = ["score"]
        ignore_signals = True

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "author_id",
            "citation",
            "cite_count",
            "cites",
            "cluster_id",
            "docket_id",
            "court_id",
            "docket_number",
            "case_name",
            "date_filed",
            "describing_opinion_cluster_id",
            "describing_opinion_cluster_slug",
            "judge",
            "lexis_cite",
            "neutral_cite",
            "opinion_cluster_slug",
            "opinion_extracted_by_ocr",
            "panel_ids",
            "representative_score",
            "representative_text",
            "status",
            "suit_nature",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map the highlighted fields to functions that render them for CSV export."""
        hl_fields = ["representative_text", "docketNumber"]
        return {key: lambda x: render_string_or_list(x) for key in hl_fields}

    def prepare_citation(self, instance):
        """List the opinion's cluster citations as strings."""
        return [str(cite) for cite in instance.opinion.cluster.citations.all()]

    def prepare_cites(self, instance):
        """List the IDs of the opinions the opinion cites."""
        return list(
            instance.opinion.opinions_cited.all().values_list("id", flat=True)
        )

    def prepare_lexisCite(self, instance):
        """Get the cluster's first Lexis citation as a string, or None if it has none."""
        try:
            return str(
                instance.opinion.cluster.citations.filter(type=Citation.LEXIS)[
                    0
                ]
            )
        except IndexError:
            pass

    def prepare_neutralCite(self, instance):
        """Get the cluster's first neutral citation as a string, or None if it has none."""
        try:
            return str(
                instance.opinion.cluster.citations.filter(
                    type=Citation.NEUTRAL
                )[0]
            )
        except IndexError:
            pass

    def prepare_panel_ids(self, instance):
        """List the IDs of the cluster's panel."""
        return list(
            instance.opinion.cluster.panel.all().values_list("id", flat=True)
        )

    def prepare_status(self, instance):
        """Get the cluster's precedential status."""
        return instance.opinion.cluster.precedential_status


class AudioDocumentBase(Document):
    """Fields shared by oral argument audio documents and percolators."""

    absolute_url = fields.KeywordField(index=False)
    caseName = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    case_name_full = fields.TextField(
        attr="case_name_full",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="case_name_full",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    court = fields.TextField(
        attr="docket.court.full_name",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="docket.court.full_name",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    court_exact = fields.KeywordField(attr="docket.court.pk", index=False)
    court_id = fields.KeywordField(attr="docket.court.pk")
    court_id_text = fields.TextField(
        attr="docket.court.pk",
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
    )
    court_citation_string = fields.TextField(
        attr="docket.court.citation_string",
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        term_vector="with_positions_offsets",
    )
    docket_id = fields.IntegerField(attr="docket.pk")
    dateArgued = fields.DateField(attr="docket.date_argued")
    dateReargued = fields.DateField(attr="docket.date_reargued")
    dateReargumentDenied = fields.DateField(
        attr="docket.date_reargument_denied"
    )
    dateArgued_text = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    dateReargued_text = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    dateReargumentDenied_text = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    docketNumber = fields.TextField(
        attr="docket.docket_number",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="docket.docket_number",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    docket_slug = fields.KeywordField(attr="docket.slug", index=False)
    duration = fields.IntegerField(attr="duration", index=False)
    download_url = fields.KeywordField(attr="download_url", index=False)
    file_size_mp3 = fields.IntegerField(index=False)
    id = fields.IntegerField(attr="pk")
    judge = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    local_path = fields.KeywordField(index=False)
    pacer_case_id = fields.KeywordField(attr="docket.pacer_case_id")
    panel_ids = fields.ListField(
        fields.IntegerField(),
    )
    sha1 = fields.TextField(attr="sha1")
    source = fields.KeywordField(attr="source", index=False)
    text = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    timestamp = fields.DateField()
    date_created = fields.DateField(attr="date_created")


@oral_arguments_index.document
class AudioDocument(CSVSerializableDocumentMixin, AudioDocumentBase):
    """Search document for oral argument audio."""

    class Django:
        model = Audio
        ignore_signals = True

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "id",
            "court_id",
            "court_citation_string",
            "docket_id",
            "docket_number",
            "docket_slug",
            "case_name",
            "case_name_full",
            "pacer_case_id",
            "judge",
            "local_path",
            "absolute_url",
            "duration",
            "file_size_mp3",
            "download_url",
            "panel_ids",
            "sha1",
            "source",
            "text",
            "date_argued",
            "date_argued_text",
            "date_reargued",
            "date_reargued_text",
            "date_reargument_denied",
            "date_reargument_denied_text",
            "date_created",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map fields to functions that render them for CSV export.

        Highlighted fields are rendered as text, URLs and paths are made
        absolute, and the source code is replaced with its name.
        """
        transformations = {
            key: lambda x: render_string_or_list(x)
            for key in SEARCH_ORAL_ARGUMENT_ES_HL_FIELDS.keys()
        }
        transformations["absolute_url"] = lambda x: (
            f"https://www.courtlistener.com{x}"
        )
        transformations["local_path"] = lambda x: (
            f"https://storage.courtlistener.com/{x}" if x else ""
        )
        _audio_names = dict(AudioSources.NAMES)
        transformations["source"] = lambda x: _audio_names.get(x, x)
        return transformations

    def prepare_absolute_url(self, instance):
        """Get the audio's absolute URL."""
        return instance.get_absolute_url()

    def prepare_caseName(self, instance):
        """Get the audio's best case name."""
        return best_case_name(instance)

    def prepare_panel_ids(self, instance):
        """List the IDs of the audio's panel."""
        return list(instance.panel.all().values_list("id", flat=True))

    def prepare_file_size_mp3(self, instance):
        """Get the size of the audio's MP3 file.

        Returns:
            The size, or None if there is no MP3 file or it is missing from
            storage.
        """
        if instance.local_path_mp3:
            if not instance.local_path_mp3.storage.exists(
                instance.local_path_mp3.name
            ):
                logger.warning(
                    f"The file {instance.local_path_mp3.name} associated with "
                    f"Audio ID {instance.pk} not found in S3. "
                )
                return None
            return deepgetattr(instance, "local_path_mp3.size", None)
        return None

    def prepare_local_path(self, instance):
        """Get the storage path of the audio's MP3 file.

        Returns:
            The path, or None if there is no MP3 file or it is missing from
            storage.
        """
        if instance.local_path_mp3:
            if not instance.local_path_mp3.storage.exists(
                instance.local_path_mp3.name
            ):
                logger.warning(
                    f"The file {instance.local_path_mp3.name} associated with "
                    f"Audio ID {instance.pk} not found in S3. "
                )
                return None
            return deepgetattr(instance, "local_path_mp3.name", None)
        return None

    def prepare_judge(self, instance):
        """Get the audio's judges, or an empty string if there are none."""
        if instance.judges:
            return instance.judges
        return ""

    def prepare_text(self, instance):
        """Get the transcript if transcription is complete, otherwise an empty string."""
        if instance.stt_status == Audio.STT_COMPLETE:
            return instance.transcript
        return ""

    def prepare_dateArgued_text(self, instance):
        """Format the docket's argument date as text, if it has one."""
        if instance.docket.date_argued:
            return instance.docket.date_argued.strftime("%-d %B %Y")
        return None

    def prepare_dateReargued_text(self, instance):
        """Format the docket's reargument date as text, if it has one."""
        if instance.docket.date_reargued:
            return instance.docket.date_reargued.strftime("%-d %B %Y")
        return None

    def prepare_dateReargumentDenied_text(self, instance):
        """Format the docket's reargument denial date as text, if it has one."""
        if instance.docket.date_reargument_denied:
            return instance.docket.date_reargument_denied.strftime("%-d %B %Y")
        return None

    def prepare_timestamp(self, instance):
        """Use the current UTC time as the timestamp."""
        return datetime.utcnow()


@oral_arguments_percolator_index.document
class AudioPercolator(AudioDocumentBase):
    """Percolator document for oral argument search alerts."""

    rate = fields.KeywordField(attr="rate")
    percolator_query = PercolatorField()

    class Django:
        model = Alert
        ignore_signals = True

    def prepare_timestamp(self, instance):
        """Use the current UTC time as the timestamp."""
        return datetime.utcnow()

    def prepare_percolator_query(self, instance):
        """Build the percolator query from the alert's query string, ignoring its ordering.

        Returns:
            The query as a dict, or None if the alert's query is invalid.
        """
        qd = QueryDict(instance.query.encode(), mutable=True)
        if "order_by" in qd:
            # sorting key is not required in percolator queries. Adding it
            # generates a custom function score for decay relevance, which breaks
            # percolator queries.
            del qd["order_by"]
        search_form = SearchForm(qd)
        if not search_form.is_valid():
            logger.warning(
                f"The query {qd} associated with Alert ID {instance.pk} is "
                "invalid and was not indexed."
            )
            return None

        cd = search_form.cleaned_data
        search_query = AudioDocument.search()
        es_queries = build_es_base_query(search_query, cd)
        return es_queries.search_query.to_dict()["query"]


class ES_CHILD_ID:
    """Returns an ID for its use in ES child documents."""

    def __init__(self, instance_id: int):
        """Store the ID of the child's instance."""
        self.instance_id = instance_id

    @property
    def POSITION(self) -> str:
        """The ID of a position child document."""
        return f"po_{self.instance_id}"

    @property
    def RECAP(self) -> str:
        """The ID of a RECAP document child document."""
        return f"rd_{self.instance_id}"

    @property
    def SCOTUS(self) -> str:
        """The ID of a SCOTUS document child document."""
        # Own prefix because SCOTUSDocument's pk sequence is independent
        # from RECAPDocument's -- sharing one could collide on the same _id.
        return f"scotusd_{self.instance_id}"

    @property
    def TEXAS(self) -> str:
        """The ID of a Texas document child document."""
        return f"texasd_{self.instance_id}"

    @property
    def FLORIDA(self) -> str:
        """The ID of a Florida document child document."""
        return f"floridad_{self.instance_id}"

    @property
    def OPINION(self) -> str:
        """The ID of an opinion child document."""
        return f"o_{self.instance_id}"


class PersonBaseDocument(Document):
    """Fields shared by person documents and their position child documents."""

    id = fields.IntegerField(attr="pk")
    alias_ids = fields.ListField(
        fields.IntegerField(multi=True),
    )
    races = fields.ListField(
        fields.KeywordField(multi=True),
    )
    political_affiliation_id = fields.ListField(
        fields.KeywordField(multi=True),
    )
    fjc_id = fields.TextField()
    name = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    gender = fields.TextField()
    religion = fields.TextField()
    alias = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    dob = fields.DateField(attr="date_dob")
    dod = fields.DateField(attr="date_dod")
    dob_city = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    dob_state = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    dob_state_id = fields.KeywordField(attr="dob_state")
    political_affiliation = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            term_vector="with_positions_offsets",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                    term_vector="with_positions_offsets",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    aba_rating = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    school = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            term_vector="with_positions_offsets",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                    term_vector="with_positions_offsets",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    person_child = JoinField(relations={"person": ["position"]})
    timestamp = fields.DateField()
    date_created = fields.DateField(attr="date_created")

    class Django:
        model = Person
        ignore_signals = True

    def prepare_timestamp(self, instance):
        """Use the current UTC time as the timestamp."""
        return datetime.utcnow()

    def prepare_name(self, instance):
        """Get the person's full name."""
        return instance.name_full

    def prepare_religion(self, instance):
        """Get the person's religion."""
        return instance.religion

    def prepare_gender(self, instance):
        """Get the display name of the person's gender."""
        return instance.get_gender_display()

    def prepare_dob_city(self, instance):
        """Get the person's city of birth."""
        return instance.dob_city

    def prepare_fjc_id(self, instance):
        """Get the person's FJC ID as a string."""
        return str(instance.fjc_id)

    def prepare_political_affiliation(self, instance):
        """List the display names of the person's political parties."""
        return [
            pa.get_political_party_display()
            for pa in instance.political_affiliations.all()
            if pa
        ]

    def prepare_dob_state(self, instance):
        """Get the display name of the person's state of birth."""
        return instance.get_dob_state_display()

    def prepare_alias(self, instance):
        """List the full names of the person's aliases."""
        return [r.name_full for r in instance.aliases.all()]

    def prepare_aba_rating(self, instance):
        """List the display names of the person's ABA ratings."""
        return [
            r.get_rating_display() for r in instance.aba_ratings.all() if r
        ]

    def prepare_school(self, instance):
        """List the names of the schools the person attended."""
        return [e.school.name for e in instance.educations.all()]

    def prepare_races(self, instance):
        """List the display names of the person's races."""
        return [r.get_race_display() for r in instance.race.all()]

    def prepare_alias_ids(self, instance):
        """List the IDs of the person's aliases."""
        return [alias.pk for alias in instance.aliases.all()]

    def prepare_political_affiliation_id(self, instance):
        """List the codes of the person's political parties."""
        return [
            pa.political_party
            for pa in instance.political_affiliations.all()
            if pa
        ]


@people_db_index.document
class PositionDocument(PersonBaseDocument):
    """Search document for a judge's position, indexed as a child of the person."""

    court = fields.TextField(
        attr="court.short_name",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="court.short_name",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    court_full_name = fields.TextField(
        attr="court.full_name",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="court.full_name",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    court_exact = fields.TextField(
        attr="court.pk",
        analyzer="text_en_splitting_cl",
        fields={"raw": fields.KeywordField(attr="court.pk")},
        search_analyzer="search_analyzer",
    )
    court_citation_string = fields.TextField(
        attr="court.citation_string",
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
    )
    organization_name = fields.TextField(attr="organization_name")
    job_title = fields.TextField(
        attr="job_title",
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
    )
    position_type = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={"raw": fields.KeywordField()},
    )
    appointer = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    supervisor = fields.TextField(
        attr="supervisor.name_full_reverse",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="supervisor.name_full_reverse",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    predecessor = fields.TextField(
        attr="predecessor.name_full_reverse",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="predecessor.name_full_reverse",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    date_nominated = fields.DateField(attr="date_nominated")
    date_elected = fields.DateField(attr="date_elected")
    date_recess_appointment = fields.DateField(attr="date_recess_appointment")
    date_referred_to_judicial_committee = fields.DateField(
        attr="date_referred_to_judicial_committee"
    )
    date_judicial_committee_action = fields.DateField(
        attr="date_judicial_committee_action"
    )
    date_hearing = fields.DateField(attr="date_hearing")
    date_confirmation = fields.DateField(attr="date_confirmation")
    date_start = fields.DateField(attr="date_start")
    date_granularity_start = fields.KeywordField(attr="date_granularity_start")
    date_retirement = fields.DateField(attr="date_retirement")
    date_termination = fields.DateField(attr="date_termination")
    date_granularity_termination = fields.KeywordField(
        attr="date_granularity_termination"
    )
    judicial_committee_action = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={"raw": fields.KeywordField()},
    )

    nomination_process = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={"raw": fields.KeywordField()},
    )
    selection_method = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={"raw": fields.KeywordField()},
    )
    selection_method_id = fields.KeywordField(attr="how_selected")

    termination_reason = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={"raw": fields.KeywordField()},
    )

    class Django:
        model = Position
        ignore_signals = True

    def prepare_appointer(self, instance):
        """Get the appointer's reversed full name, if the position has an appointer."""
        if instance.appointer:
            return instance.appointer.person.name_full_reverse
        return None

    def prepare_predecessor(self, instance):
        """Get the predecessor's reversed full name, if the position has a predecessor."""
        if instance.predecessor:
            return instance.predecessor.name_full_reverse
        return None

    def prepare_supervisor(self, instance):
        """Get the supervisor's reversed full name, if the position has a supervisor."""
        if instance.supervisor:
            return instance.supervisor.name_full_reverse
        return None

    def prepare_position_type(self, instance):
        """Get the display name of the position type."""
        return instance.get_position_type_display()

    def prepare_judicial_committee_action(self, instance):
        """Get the display name of the judicial committee action."""
        return instance.get_judicial_committee_action_display()

    def prepare_nomination_process(self, instance):
        """Get the display name of the nomination process."""
        return instance.get_nomination_process_display()

    def prepare_selection_method(self, instance):
        """Get the display name of how the person was selected."""
        return instance.get_how_selected_display()

    def prepare_termination_reason(self, instance):
        """Get the display name of the termination reason."""
        return instance.get_termination_reason_display()

    def prepare_person_child(self, instance):
        """Join the position to its person as a child document."""
        parent_id = getattr(instance.person, "pk", None)
        return {"name": "position", "parent": parent_id}

    def prepare_name(self, instance):
        """Get the person's full name."""
        return instance.person.name_full

    def prepare_religion(self, instance):
        """Get the person's religion."""
        return instance.person.religion

    def prepare_dob_city(self, instance):
        """Get the person's city of birth."""
        return instance.person.dob_city

    def prepare_gender(self, instance):
        """Get the display name of the person's gender."""
        return instance.person.get_gender_display()

    def prepare_fjc_id(self, instance):
        """Get the person's FJC ID as a string."""
        return str(instance.person.fjc_id)

    def prepare_dob_state(self, instance):
        """Get the display name of the person's state of birth."""
        return instance.person.get_dob_state_display()

    def prepare_id(self, instance):
        """Get the person's ID."""
        return instance.person.pk

    def prepare_dob_state_id(self, instance):
        """Get the code of the person's state of birth."""
        return instance.person.dob_state

    def prepare_dob(self, instance):
        """Get the person's date of birth."""
        return instance.person.date_dob

    def prepare_dod(self, instance):
        """Get the person's date of death."""
        return instance.person.date_dod

    def prepare_political_affiliation(self, instance):
        """List the display names of the person's political parties."""
        return [
            pa.get_political_party_display()
            for pa in instance.person.political_affiliations.all()
            if pa
        ]

    def prepare_alias(self, instance):
        """List the full names of the person's aliases."""
        return [r.name_full for r in instance.person.aliases.all()]

    def prepare_aba_rating(self, instance):
        """List the display names of the person's ABA ratings."""
        return [
            r.get_rating_display()
            for r in instance.person.aba_ratings.all()
            if r
        ]

    def prepare_school(self, instance):
        """List the names of the schools the person attended."""
        return [e.school.name for e in instance.person.educations.all()]

    def prepare_races(self, instance):
        """List the display names of the person's races."""
        return [r.get_race_display() for r in instance.person.race.all()]

    def prepare_alias_ids(self, instance):
        """List the IDs of the person's aliases."""
        return [alias.pk for alias in instance.person.aliases.all()]

    def prepare_political_affiliation_id(self, instance):
        """List the codes of the person's political parties."""
        return [
            pa.political_party
            for pa in instance.person.political_affiliations.all()
            if pa
        ]


@people_db_index.document
class PersonDocument(CSVSerializableDocumentMixin, PersonBaseDocument):
    """Search document for a person, the parent of their position documents."""

    name_reverse = fields.KeywordField()
    date_granularity_dob = fields.KeywordField(attr="date_granularity_dob")
    date_granularity_dod = fields.KeywordField(attr="date_granularity_dod")
    absolute_url = fields.KeywordField()

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "id",
            "name",
            "name_reverse",
            "court",
            "absolute_url",
            "gender",
            "religion",
            "alias",
            "races",
            "political_affiliation",
            "selection_method",
            "fjc_id",
            "dob",
            "dob_city",
            "dob_state",
            "dob_state_id",
            "date_granularity_dob",
            "dod",
            "date_granularity_dod",
            "aba_rating",
            "school",
            "appointer",
            "supervisor",
            "predecessor",
            "date_created",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map fields to functions that render them for CSV export.

        Highlighted and list fields are rendered as text, the URL is made
        absolute, and coded values are replaced with their display names.
        """
        list_fields = [
            "races",
            "aba_rating",
            "alias",
            "selection_method",
            "appointer",
            "supervisor",
            "predecessor",
            "court",
        ]
        hl_fields = (
            list(PEOPLE_ES_HL_FIELDS.keys()) + PEOPLE_ES_HL_KEYWORD_FIELDS
        )
        transformations = {
            key: lambda x: render_string_or_list(x)
            for key in (hl_fields + list_fields)
        }

        # Adds transformation for relative URL and compute human-readable values
        transformations["absolute_url"] = lambda x: (
            f"https://www.courtlistener.com{x}"
        )
        transformations["religion"] = lambda x: dict(Person.RELIGIONS).get(
            x, x
        )
        transformations["date_granularity_dob"] = lambda x: dict(
            DATE_GRANULARITIES
        ).get(x, x)
        transformations["date_granularity_dod"] = lambda x: dict(
            DATE_GRANULARITIES
        ).get(x, x)
        return transformations

    def prepare_name_reverse(self, instance):
        """Get the person's reversed full name."""
        return instance.name_full_reverse

    def prepare_person_child(self, instance):
        """Return ``person`` as the document's ``person_child`` join value."""
        return "person"

    def prepare_absolute_url(self, instance):
        """Get the person's absolute URL."""
        return instance.get_absolute_url()


# RECAP
class RECAPBaseDocument(Document):
    """Docket fields shared by docket documents and their child documents in the RECAP index."""

    docket_child = JoinField(relations={"docket": ["recap_document"]})
    timestamp = fields.DateField()

    # Docket Fields
    docket_id = fields.IntegerField(attr="pk")
    caseName = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    case_name_full = fields.TextField(
        attr="case_name_full",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="case_name_full",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    docketNumber = fields.TextField(
        attr="docket_number",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="docket_number",
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    suitNature = fields.TextField(
        attr="nature_of_suit",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="nature_of_suit",
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    cause = fields.TextField(
        attr="cause",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="cause",
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    juryDemand = fields.TextField(
        attr="jury_demand",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="jury_demand",
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    jurisdictionType = fields.TextField(
        attr="jurisdiction_type",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="jurisdiction_type",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    dateArgued = fields.DateField(attr="date_argued")
    dateFiled = fields.DateField(attr="date_filed")
    dateTerminated = fields.DateField(attr="date_terminated")
    assignedTo = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    assigned_to_id = fields.KeywordField(attr="assigned_to.pk")
    referredTo = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    referred_to_id = fields.KeywordField(attr="referred_to.pk")
    court = fields.TextField(
        attr="court.full_name",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                attr="court.full_name",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    court_id = fields.TextField(
        attr="court.pk",
        analyzer="text_en_splitting_cl",
        fields={"raw": fields.KeywordField(attr="court.pk")},
        search_analyzer="search_analyzer",
    )
    court_citation_string = fields.TextField(
        attr="court.citation_string",
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        term_vector="with_positions_offsets",
    )
    chapter = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
    )
    trustee_str = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    date_created = fields.DateField(attr="date_created")
    pacer_case_id = fields.KeywordField(attr="pacer_case_id")
    capital_case = fields.BooleanField()

    class Django:
        model = Docket
        ignore_signals = True

    def prepare_timestamp(self, instance):
        """Use the current UTC time as the timestamp."""
        return datetime.utcnow()


class ESRECAPBaseDocument(DSLDocument):
    """Fields of a document filed in a docket entry."""

    # id and docket_entry_id hold RECAP pks only. Other sources' pks would
    # collide with them, so those documents use uid and docket_entry_uid,
    # prefixed with their ESDocketSource.uid_namespace (e.g. "scotus_123").
    id = fields.IntegerField()
    docket_entry_id = fields.IntegerField()
    uid = fields.KeywordField()
    docket_entry_uid = fields.KeywordField()
    description = fields.TextField(
        attr="docket_entry.description",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="docket_entry.description",
                term_vector="with_positions_offsets",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    disposition = fields.TextField(
        attr="docket_entry.disposition",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="docket_entry.disposition",
                term_vector="with_positions_offsets",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    entry_status = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                term_vector="with_positions_offsets",
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    entry_number = fields.LongField(attr="docket_entry.entry_number")
    entry_date_filed = fields.DateField(attr="docket_entry.date_filed")
    short_description = fields.TextField(
        attr="description",
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                attr="description",
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    document_type = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    document_number = fields.LongField()
    pacer_doc_id = fields.KeywordField(attr="pacer_doc_id")
    plain_text = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                term_vector="with_positions_offsets",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    attachment_number = fields.IntegerField(attr="attachment_number")
    is_available = fields.BooleanField()
    page_count = fields.IntegerField(attr="page_count")
    filepath_local = fields.KeywordField(index=False)
    absolute_url = fields.KeywordField(index=False)
    cites = fields.ListField(
        fields.IntegerField(multi=True),
    )


@recap_index.document
class ESRECAPDocument(
    CSVSerializableDocumentMixin, RECAPBaseDocument, ESRECAPBaseDocument
):
    """Search document for a filed document, indexed as a child of its docket."""

    class Django:
        model = RECAPDocument
        ignore_signals = True

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "docket_entry_description",
            "docket_entry_number",
            "docket_entry_date_filed",
            "rd_absolute_url",
            "pacer_doc_id",
            "document_type",
            "rd_description",
            "rd_is_available",
            "rd_page_count",
            "rd_filepath_local",
            "rd_plain_text",
            "cites",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map columns to functions that read them from a document for CSV export.

        Highlighted fields are rendered as text, URLs and paths are made
        absolute, and renamed columns read their source keys.
        """
        transformations = {
            key: partial(
                lambda key, val: render_string_or_list(
                    val.get(key) if isinstance(val, dict) else val
                ),
                key,
            )
            for key in SEARCH_RECAP_CHILD_HL_FIELDS.keys()
        }

        # Add a transformation for relative URLs.
        transformations["rd_filepath_local"] = lambda x: (
            f"https://storage.courtlistener.com/{x['filepath_local']}"
            if x.get("filepath_local")
            else ""
        )
        transformations["rd_absolute_url"] = lambda x: (
            f"https://www.courtlistener.com{x['absolute_url']}"
            if x.get("absolute_url")
            else ""
        )

        # Define a mapping of new CSV column names to the corresponding source
        # keys in the data. This allows renaming specific fields for the CSV
        # output.
        new_keys_mapping = {
            "docket_entry_description": "description",
            "docket_entry_number": "entry_number",
            "docket_entry_date_filed": "entry_date_filed",
            "rd_id": "id",
            "rd_description": "short_description",
            "rd_document_number": "document_number",
            "rd_attachment_number": "attachment_number",
            "rd_is_available": "is_available",
            "rd_page_count": "page_count",
            "rd_plain_text": "plain_text",
        }
        # Add transformations to rename fields. Each transformation extracts
        # the value from the source key in the input data.
        for new_key, source in new_keys_mapping.items():
            transformations[new_key] = partial(
                lambda origin_key, document: document.get(origin_key, ""),
                source,
            )
        return transformations

    def prepare_document_number(self, instance):
        """Get the document number, or None if it is empty."""
        # Texas documents have no document number.
        return getattr(instance, "document_number", None) or None

    def prepare_document_type(self, instance):
        """Get the display name of the document type, or None for documents without one."""
        # SCOTUS documents have no document_type attribute, so no
        # get_document_type_display() either.
        get_display = getattr(instance, "get_document_type_display", None)
        return get_display() if get_display else None

    def prepare_filepath_local(self, instance):
        """Get the name of the document's local file, if it has one."""
        if instance.filepath_local:
            return instance.filepath_local.name
        return None

    def prepare_is_available(self, instance: SourceDocument) -> bool | None:
        """Index whether the document's file is available."""
        # SCOTUS maps filepath_local changes to is_available. Without a
        # prepare method, partial updates would copy the filepath_local
        # value into is_available.
        return instance.is_available

    def prepare_absolute_url(self, instance):
        """Get the document's absolute URL, or None for documents without a page."""
        # Texas documents have no page yet.
        get_url = getattr(instance, "get_absolute_url", None)
        return get_url() if get_url else None

    def prepare_docket_child(self, instance):
        """Join the document to its docket as a child document."""
        parent_id = getattr(instance.docket_entry.docket, "pk", None)
        return {"name": "recap_document", "parent": parent_id}

    def prepare_caseName(self, instance):
        """Get the docket's best case name."""
        return best_case_name(instance.docket_entry.docket)

    def prepare_assignedTo(self, instance):
        """Get the full name of the docket's assigned judge, falling back to the assigned-to string."""
        if instance.docket_entry.docket.assigned_to:
            return instance.docket_entry.docket.assigned_to.name_full
        if instance.docket_entry.docket.assigned_to_str:
            return instance.docket_entry.docket.assigned_to_str
        return None

    def prepare_referredTo(self, instance):
        """Get the full name of the docket's referred judge, falling back to the referred-to string."""
        if instance.docket_entry.docket.referred_to:
            return instance.docket_entry.docket.referred_to.name_full
        if instance.docket_entry.docket.referred_to_str:
            return instance.docket_entry.docket.referred_to_str
        return None

    def prepare_docket_id(self, instance):
        """Get the docket's ID."""
        return instance.docket_entry.docket.pk

    def prepare_case_name_full(self, instance):
        """Get the docket's full case name."""
        return instance.docket_entry.docket.case_name_full

    def prepare_docketNumber(self, instance):
        """Get the docket number."""
        return instance.docket_entry.docket.docket_number

    def prepare_suitNature(self, instance):
        """Get the docket's nature of suit."""
        return instance.docket_entry.docket.nature_of_suit

    def prepare_cause(self, instance):
        """Get the docket's cause."""
        return instance.docket_entry.docket.cause

    def prepare_juryDemand(self, instance):
        """Get the docket's jury demand."""
        return instance.docket_entry.docket.jury_demand

    def prepare_jurisdictionType(self, instance):
        """Get the docket's jurisdiction type."""
        return instance.docket_entry.docket.jurisdiction_type

    def prepare_dateArgued(self, instance):
        """Get the docket's argument date."""
        return instance.docket_entry.docket.date_argued

    def prepare_dateFiled(self, instance):
        """Get the docket's filing date."""
        return instance.docket_entry.docket.date_filed

    def prepare_dateTerminated(self, instance):
        """Get the docket's termination date."""
        return instance.docket_entry.docket.date_terminated

    def prepare_assigned_to_id(self, instance):
        """Get the ID of the docket's assigned judge, if it has one."""
        if instance.docket_entry.docket.assigned_to:
            return instance.docket_entry.docket.assigned_to.pk
        return None

    def prepare_referred_to_id(self, instance):
        """Get the ID of the docket's referred judge, if it has one."""
        if instance.docket_entry.docket.referred_to:
            return instance.docket_entry.docket.referred_to.pk
        return None

    def prepare_court(self, instance):
        """Get the full name of the docket's court."""
        return instance.docket_entry.docket.court.full_name

    def prepare_court_id(self, instance):
        """Get the ID of the docket's court."""
        return instance.docket_entry.docket.court.pk

    def prepare_court_citation_string(self, instance):
        """Get the citation string of the docket's court."""
        return instance.docket_entry.docket.court.citation_string

    def prepare_chapter(self, instance):
        """Get the docket's bankruptcy chapter, if it has bankruptcy information."""
        if hasattr(instance.docket_entry.docket, "bankruptcy_information"):
            return instance.docket_entry.docket.bankruptcy_information.chapter
        return None

    def prepare_trustee_str(self, instance):
        """Get the docket's bankruptcy trustee, if it has bankruptcy information."""
        if hasattr(instance.docket_entry.docket, "bankruptcy_information"):
            return (
                instance.docket_entry.docket.bankruptcy_information.trustee_str
            )
        return None

    def prepare_plain_text(self, instance):
        """Get the document's plain text, HTML-escaped with null characters removed."""
        return escape(instance.plain_text.translate(null_map))

    def prepare_disposition(self, instance: SourceDocument) -> str | None:
        """Get the entry's disposition HTML-escaped, since results render it as HTML, or None for sources whose entries have none."""
        disposition = getattr(instance.docket_entry, "disposition", None)
        return None if disposition is None else escape(disposition)

    def prepare_cites(self, instance):
        """List the IDs of the opinions the document cites, or an empty list for documents with no ``cited_opinions`` relation."""
        # SCOTUSDocument has no cited_opinions relation yet -- citation
        # matching isn't built for SCOTUS content yet, but is planned.
        cited_opinions = getattr(instance, "cited_opinions", None)
        if cited_opinions is None:
            return []
        return list(
            cited_opinions.all().values_list("cited_opinion_id", flat=True)
        )

    def prepare_pacer_case_id(self, instance):
        """Get the docket's PACER case ID."""
        return instance.docket_entry.docket.pacer_case_id

    def prepare_entry_date_filed(
        self, instance: SourceDocument
    ) -> date | None:
        """Get the entry's filing date; for Florida, the local day its entry was submitted."""
        if isinstance(instance, FloridaDocument):
            return florida_local_date(instance.docket_entry.date_submitted)
        return instance.docket_entry.date_filed

    def prepare_short_description(self, instance: SourceDocument) -> str:
        """Get the document's description."""
        return instance.description

    def prepare_entry_status(self, instance: SourceDocument) -> str | None:
        """Return the Florida entry's status label; empty for other sources."""
        if not isinstance(instance, FloridaDocument):
            return None
        return instance.docket_entry.get_status_display()

    def prepare_capital_case(self, instance: SourceDocument) -> bool | None:
        """Return the SCOTUS docket's capital_case flag; empty for other sources."""
        if not isinstance(instance, SCOTUSDocument):
            return None
        scotus_metadata = getattr(
            instance.docket_entry.docket, "scotus_metadata", None
        )
        return scotus_metadata.capital_case if scotus_metadata else None

    def prepare_id(self, instance: SourceDocument) -> int | None:
        """Return the RECAPDocument pk; empty for other sources (see prepare_uid)."""
        if not isinstance(instance, RECAPDocument):
            return None
        return instance.pk

    def prepare_docket_entry_id(self, instance: SourceDocument) -> int | None:
        """Return the DocketEntry pk; empty for other sources (see prepare_docket_entry_uid)."""
        if not isinstance(instance, RECAPDocument):
            return None
        return instance.docket_entry_id

    def prepare_uid(self, instance: SourceDocument) -> str | None:
        """Return the pk prefixed with the source's uid_namespace, e.g. "scotus_123"; empty for sources without one, like RECAP."""
        return es_uid(type(instance), instance.pk)

    def prepare_docket_entry_uid(self, instance: SourceDocument) -> str | None:
        """Return the docket entry pk prefixed with the source's uid_namespace, e.g. "scotus_321"; empty for sources without one, like RECAP."""
        return es_uid(type(instance), instance.docket_entry_id)


class DocketBaseDocument(DSLDocument):
    """Docket fields that only docket parent documents have, including parties, attorneys, and firms."""

    docket_slug = fields.KeywordField(attr="slug", index=False)
    docket_absolute_url = fields.KeywordField(index=False)
    court_exact = fields.KeywordField(attr="court.pk", index=False)

    # Parties
    party_id = fields.ListField(fields.IntegerField(multi=True))
    party = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    attorney_id = fields.ListField(fields.IntegerField(multi=True))
    attorney = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    firm_id = fields.ListField(fields.IntegerField(multi=True))
    firm = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )


class _DocketDocumentPartyDict(TypedDict):
    party_id: set
    party: set[str] | list[str]
    attorney_id: set
    attorney: set[str]
    firm_id: set
    firm: set


@recap_index.document
class DocketDocument(
    CSVSerializableDocumentMixin, DocketBaseDocument, RECAPBaseDocument
):
    """Search document for a docket, the parent of its filed documents in the RECAP index."""

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "docket_id",
            "docket_entry_id",
            "rd_id",
            "docket_number",
            "rd_document_number",
            "rd_attachment_number",
            "docket_slug",
            "docket_absolute_url",
            "court_id",
            "court",
            "court_citation_string",
            "pacer_case_id",
            "case_name",
            "case_name_full",
            "suit_nature",
            "cause",
            "jury_demand",
            "jurisdiction_type",
            "date_argued",
            "date_filed",
            "date_terminated",
            "assigned_to",
            "assigned_to_id",
            "referred_to",
            "referred_to_id",
            "chapter",
            "trustee_str",
            "party_id",
            "party",
            "attorney_id",
            "attorney",
            "firm_id",
            "firm",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map fields to functions that render them for CSV export.

        Highlighted fields and party lists are rendered as text, and the docket
        URL is made absolute.
        """
        list_fields = ["party", "attorney", "firm"]
        hl_fields = list(SEARCH_RECAP_HL_FIELDS.keys())
        transformations = {
            key: lambda x: render_string_or_list(x)
            for key in (hl_fields + list_fields)
        }
        # Add a transformation for relative URLs.
        transformations["docket_absolute_url"] = lambda x: (
            f"https://www.courtlistener.com{x}"
        )
        return transformations

    def prepare_caseName(self, instance):
        """Get the docket's best case name."""
        return best_case_name(instance)

    def prepare_assignedTo(self, instance):
        """Get the full name of the assigned judge, falling back to the assigned-to string."""
        if instance.assigned_to:
            return instance.assigned_to.name_full
        if instance.assigned_to_str:
            return instance.assigned_to_str
        return None

    def prepare_referredTo(self, instance):
        """Get the full name of the referred judge, falling back to the referred-to string."""
        if instance.referred_to:
            return instance.referred_to.name_full
        if instance.referred_to_str:
            return instance.referred_to_str
        return None

    def prepare_chapter(self, instance):
        """Get the bankruptcy chapter, if the docket has bankruptcy information."""
        if BankruptcyInformation.objects.filter(docket=instance).exists():
            return instance.bankruptcy_information.chapter
        return None

    def prepare_trustee_str(self, instance):
        """Get the bankruptcy trustee, if the docket has bankruptcy information."""
        if BankruptcyInformation.objects.filter(docket=instance).exists():
            return instance.bankruptcy_information.trustee_str
        return None

    def prepare_capital_case(self, instance: Docket) -> bool | None:
        """Return the docket's SCOTUS capital_case flag; empty for dockets without SCOTUS metadata."""
        if instance.court_id != "scotus":
            return None
        scotus_metadata = getattr(instance, "scotus_metadata", None)
        return scotus_metadata.capital_case if scotus_metadata else None

    def prepare_docket_child(self, instance):
        """Mark the document as a docket parent document."""
        return "docket"

    def prepare_docket_absolute_url(self, instance):
        """Get the docket's absolute URL."""
        return instance.get_absolute_url()

    def prepare_parties(self, instance) -> _DocketDocumentPartyDict:
        """Collect the IDs and names of the docket's parties, attorneys, and firms.

        If the docket has no parties, party names are parsed from its case name
        instead.
        """
        parties = set()
        out: _DocketDocumentPartyDict = {
            "party_id": set(),
            "party": parties,
            "attorney_id": set(),
            "attorney": set(),
            "firm_id": set(),
            "firm": set(),
        }

        # Extract only required parties values.
        party_values = instance.parties.values_list("pk", "name")
        for pk, name in party_values.iterator():
            out["party_id"].add(pk)
            parties.add(name)

        if not out["party"]:
            # Get party from docket case_name if no normalized parties are
            # available.
            party_from_case_name = (
                get_parties_from_case_name_bankr(instance.case_name)
                if is_bankruptcy_court(instance.court_id)
                else get_parties_from_case_name(instance.case_name)
            )
            out["party"] = (
                party_from_case_name if party_from_case_name else list[str]()
            )

        # Extract only required attorney values.
        atty_values = (
            Attorney.objects.filter(roles__docket=instance)
            .distinct()
            .values_list("pk", "name")
        )
        for pk, name in atty_values.iterator():
            out["attorney_id"].add(pk)
            out["attorney"].add(name)

        # Extract only required firm values.
        firms_values = (
            AttorneyOrganization.objects.filter(
                attorney_organization_associations__docket=instance
            )
            .distinct()
            .values_list("pk", "name")
        )
        for pk, name in firms_values.iterator():
            out["firm_id"].add(pk)
            out["firm"].add(name)

        return out

    def prepare(self, instance):
        """Prepare the document, adding the docket's parties, attorneys, and firms as lists."""
        data = super().prepare(instance)
        parties_prepared = self.prepare_parties(instance)
        data["party_id"] = list(parties_prepared["party_id"])
        data["party"] = list(parties_prepared["party"])
        data["attorney_id"] = list(parties_prepared["attorney_id"])
        data["attorney"] = list(parties_prepared["attorney"])
        data["firm_id"] = list(parties_prepared["firm_id"])
        data["firm"] = list(parties_prepared["firm"])
        return data


class DocketDocumentPlain(DocketDocument):
    """This class is used for Docket document percolation.

    Here, we can control whether to include parties based on the
    MAX_ATTORNEYS_TO_PERCOLATE setting.
    """

    def prepare_parties(self, instance: Docket) -> _DocketDocumentPartyDict:
        """Collect the docket's parties, attorneys, and firms.

        Returns empty collections if the docket has more distinct roles than
        ``MAX_ATTORNEYS_TO_PERCOLATE``.
        """
        out = {
            "party_id": set(),
            "party": set(),
            "attorney_id": set(),
            "attorney": set(),
            "firm_id": set(),
            "firm": set(),
        }
        atty_count = Role.objects.filter(docket=instance).distinct().count()
        if atty_count > settings.MAX_ATTORNEYS_TO_PERCOLATE:
            return out

        return super().prepare_parties(instance)


# Opinions
class OpinionBaseDocument(Document):
    """Opinion cluster fields shared by cluster documents and their opinion child documents."""

    absolute_url = fields.KeywordField(index=False)
    cluster_id = fields.IntegerField(
        attr="pk", fields={"raw": fields.KeywordField(attr="pk")}
    )
    docket_id = fields.IntegerField(
        attr="docket.pk", fields={"raw": fields.KeywordField(attr="docket.pk")}
    )
    docketNumber = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    caseName = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    caseNameFull = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    dateFiled = fields.DateField()
    dateArgued = fields.DateField()
    dateReargued = fields.DateField()
    dateReargumentDenied = fields.DateField()
    court_id = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
            "raw": fields.KeywordField(),
        },
    )
    court = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    court_citation_string = fields.TextField(
        attr="docket.court.citation_string",
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        term_vector="with_positions_offsets",
    )
    court_jurisdiction = fields.KeywordField()
    judge = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    panel_names = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            search_analyzer="search_analyzer",
            multi=True,
        ),
    )
    attorney = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    suitNature = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    citation = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            term_vector="with_positions_offsets",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                    term_vector="with_positions_offsets",
                    multi=True,
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    status = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
            "raw": fields.KeywordField(),
        },
    )
    procedural_history = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    posture = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    syllabus = fields.TextField(
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )
    scdb_id = fields.KeywordField(attr="scdb_id")
    sibling_ids = fields.ListField(
        fields.IntegerField(multi=True),
    )
    panel_ids = fields.ListField(
        fields.IntegerField(multi=True),
    )
    neutralCite = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
    )
    lexisCite = fields.TextField(
        analyzer="text_en_splitting_cl",
        search_analyzer="search_analyzer",
    )
    citeCount = fields.IntegerField(attr="citation_count")
    cluster_child = JoinField(relations={"opinion_cluster": ["opinion"]})
    timestamp = fields.DateField()
    date_created = fields.DateField(attr="date_created")

    class Django:
        model = OpinionCluster
        ignore_signals = True

    def prepare_absolute_url(self, instance):
        """Get the cluster's absolute URL."""
        return instance.get_absolute_url()

    def prepare_docketNumber(self, instance):
        """Get the docket number."""
        return instance.docket.docket_number

    def prepare_caseName(self, instance):
        """Get the cluster's best case name."""
        return best_case_name(instance)

    def prepare_caseNameFull(self, instance):
        """Get the cluster's full case name."""
        return instance.case_name_full

    def prepare_court_id(self, instance):
        """Get the ID of the docket's court."""
        return instance.docket.court.pk

    def prepare_court(self, instance):
        """Get the full name of the docket's court."""
        return instance.docket.court.full_name

    def prepare_court_citation_string(self, instance):
        """Get the citation string of the docket's court."""
        return instance.docket.court.citation_string

    def prepare_court_jurisdiction(self, instance):
        """Get the jurisdiction of the docket's court."""
        return instance.docket.court.jurisdiction

    def prepare_judge(self, instance):
        """Get the cluster's judges."""
        return instance.judges

    def prepare_panel_names(self, instance):
        """List the full names of the cluster's panel."""
        return [judge.name_full for judge in instance.panel.all()]

    def prepare_citation(self, instance):
        """List the cluster's citations as strings."""
        return [str(cite) for cite in instance.citations.all()]

    def prepare_attorney(self, instance):
        """Get the cluster's attorneys."""
        return instance.attorneys

    def prepare_suitNature(self, instance):
        """Get the cluster's nature of suit."""
        return instance.nature_of_suit

    def prepare_status(self, instance):
        """Get the cluster's precedential status."""
        return instance.precedential_status

    def prepare_procedural_history(self, instance):
        """Get the cluster's procedural history."""
        return instance.procedural_history

    def prepare_posture(self, instance):
        """Get the cluster's posture."""
        return instance.posture

    def prepare_syllabus(self, instance):
        """Get the cluster's syllabus."""
        return instance.syllabus

    def prepare_sibling_ids(self, instance):
        """List the IDs of the cluster's opinions."""
        return list(instance.sub_opinions.all().values_list("id", flat=True))

    def prepare_panel_ids(self, instance):
        """List the IDs of the cluster's panel."""
        return list(instance.panel.all().values_list("id", flat=True))

    def prepare_dateFiled(self, instance):
        """Get the cluster's filing date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.date_filed is None:
            return None

        if isinstance(instance.date_filed, str):
            return datetime.strptime(instance.date_filed, "%Y-%m-%d")

        return instance.date_filed

    def prepare_dateArgued(self, instance):
        """Get the docket's argument date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.docket.date_argued is None:
            return None

        if isinstance(instance.docket.date_argued, str):
            return datetime.strptime(instance.docket.date_argued, "%Y-%m-%d")

        return instance.docket.date_argued

    def prepare_dateReargued(self, instance):
        """Get the docket's reargument date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.docket.date_reargued is None:
            return None

        if isinstance(instance.docket.date_reargued, str):
            return datetime.strptime(instance.docket.date_reargued, "%Y-%m-%d")

        return instance.docket.date_reargued

    def prepare_dateReargumentDenied(self, instance):
        """Get the docket's reargument denial date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.docket.date_reargument_denied is None:
            return None

        if isinstance(instance.docket.date_reargument_denied, str):
            return datetime.strptime(
                instance.docket.date_reargument_denied, "%Y-%m-%d"
            )

        return instance.docket.date_reargument_denied

    def prepare_neutralCite(self, instance):
        """Get the cluster's first neutral citation as a string, or an empty string if it has none."""
        neutral_citations = instance.citations.filter(type=Citation.NEUTRAL)
        if neutral_citations.count():
            return str(neutral_citations[0])
        return ""

    def prepare_lexisCite(self, instance):
        """Get the cluster's first Lexis citation as a string, or an empty string if it has none."""
        lexis_citations = instance.citations.filter(type=Citation.LEXIS)
        if lexis_citations.count():
            return str(lexis_citations[0])
        return ""

    def prepare_timestamp(self, instance):
        """Use the current UTC time as the timestamp."""
        return datetime.utcnow()


@opinion_index.document
class OpinionDocument(CSVSerializableDocumentMixin, OpinionBaseDocument):
    """Search document for an opinion, indexed as a child of its cluster."""

    id = fields.IntegerField(
        attr="pk",
        fields={
            "raw": fields.KeywordField(attr="pk"),
        },
    )
    author_id = fields.IntegerField()
    type = fields.KeywordField()
    per_curiam = fields.BooleanField(attr="per_curiam")
    type_text = fields.TextField(index=False)
    download_url = fields.KeywordField(attr="download_url", index=False)
    local_path = fields.KeywordField(index=False)
    text = fields.TextField(
        analyzer="text_en_splitting_cl",
        term_vector="with_positions_offsets",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
                term_vector="with_positions_offsets",
            ),
        },
        search_analyzer="search_analyzer",
    )
    sha1 = fields.TextField(attr="sha1", index=False)
    cites = fields.ListField(
        fields.IntegerField(multi=True),
    )
    joined_by_ids = fields.ListField(
        fields.IntegerField(multi=True),
    )
    ordering_key = fields.IntegerField(attr="ordering_key")
    embeddings = fields.Nested(
        properties={
            "chunk_number": fields.IntegerField(),
            "chunk": fields.TextField(
                analyzer="text_en_splitting_cl",
                term_vector="with_positions_offsets",
                fields={
                    "exact": fields.TextField(
                        analyzer="english_exact",
                        search_analyzer="search_analyzer_exact",
                        term_vector="with_positions_offsets",
                    ),
                },
                search_analyzer="search_analyzer",
            ),
            "embedding": DenseVector(
                dims=settings.EMBEDDING_DIMENSIONS,
                index=True,
                similarity="dot_product",
                # Explicitly set to `int8_hnsw` to match the index type used when
                # this field was originally created under Elasticsearch 9.0, where
                # `int8_hnsw` was the default for all float vectors regardless of
                # dimensions.
                index_options={"type": "int8_hnsw"},
            ),
        }
    )

    class Django:
        model = Opinion
        ignore_signals = True

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "author_id",
            "type",
            "per_curiam",
            "type_text",
            "download_url",
            "local_path",
            "text",
            "sha1",
            "cites",
            "joined_by_ids",
            "date_created",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map fields to functions that render them for CSV export.

        Highlighted fields are rendered as text, and the local path is made an
        absolute URL.
        """
        transformations = {
            key: lambda x: render_string_or_list(x)
            for key in SEARCH_OPINION_CHILD_HL_FIELDS.keys()
        }
        # Add a transformation for relative URLs.
        transformations["local_path"] = lambda x: (
            f"https://storage.courtlistener.com/{x}" if x else ""
        )
        return transformations

    def prepare_absolute_url(self, instance):
        """Get the cluster's absolute URL."""
        return instance.cluster.get_absolute_url()

    def prepare_author_id(self, instance):
        """Get the ID of the opinion's author, or None if it has none."""
        return getattr(instance.author, "pk", None)

    def prepare_type_text(self, instance):
        """Get the display name of the opinion type."""
        return instance.get_type_display()

    def prepare_type(self, instance):
        """Get the index value for the opinion type."""
        return o_type_index_map.get(instance.type)

    def prepare_local_path(self, instance):
        """Get the name of the opinion's local file, if it has one."""
        if instance.local_path:
            return instance.local_path.name
        return None

    def prepare_cites(self, instance):
        """List the IDs of the opinions this opinion cites."""
        return list(
            instance.cited_opinions.all().values_list(
                "cited_opinion_id", flat=True
            )
        )

    def prepare_joined_by_ids(self, instance):
        """List the IDs of the judges who joined the opinion."""
        return list(instance.joined_by.all().values_list("id", flat=True))

    def prepare_text(self, instance):
        """Get the opinion's text from its first non-empty HTML or XML version, stripped of tags.

        Falls back to the plain text, HTML-escaped. Null characters are removed
        either way.
        """
        if instance.html_columbia:
            return html_decode(
                strip_tags(instance.html_columbia.translate(null_map))
            )
        if instance.html_lawbox:
            return html_decode(
                strip_tags(instance.html_lawbox.translate(null_map))
            )
        if instance.xml_harvard:
            return html_decode(
                strip_tags(instance.xml_harvard.translate(null_map))
            )
        if instance.xml_scan:
            return html_decode(
                strip_tags(instance.xml_scan.translate(null_map))
            )
        if instance.html_anon_2020:
            return html_decode(
                strip_tags(instance.html_anon_2020.translate(null_map))
            )
        if instance.html:
            return html_decode(strip_tags(instance.html.translate(null_map)))
        return escape(instance.plain_text.translate(null_map))

    def prepare_cluster_id(self, instance):
        """Get the cluster's ID."""
        return instance.cluster.pk

    def prepare_docket_id(self, instance):
        """Get the docket's ID."""
        return instance.cluster.docket.pk

    def prepare_scdb_id(self, instance):
        """Get the cluster's SCDB ID."""
        return instance.cluster.scdb_id

    def prepare_sibling_ids(self, instance):
        """List the IDs of the opinions in the opinion's cluster."""
        return list(
            instance.cluster.sub_opinions.all().values_list("id", flat=True)
        )

    def prepare_panel_ids(self, instance):
        """List the IDs of the cluster's panel."""
        return list(instance.cluster.panel.all().values_list("id", flat=True))

    def prepare_dateFiled(self, instance):
        """Get the cluster's filing date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.cluster.date_filed is None:
            return None

        if isinstance(instance.cluster.date_filed, str):
            return datetime.strptime(instance.cluster.date_filed, "%Y-%m-%d")

        return instance.cluster.date_filed

    def prepare_dateArgued(self, instance):
        """Get the docket's argument date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.cluster.docket.date_argued is None:
            return None

        if isinstance(instance.cluster.docket.date_argued, str):
            return datetime.strptime(
                instance.cluster.docket.date_argued, "%Y-%m-%d"
            )

        return instance.cluster.docket.date_argued

    def prepare_dateReargued(self, instance):
        """Get the docket's reargument date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.cluster.docket.date_reargued is None:
            return None

        if isinstance(instance.cluster.docket.date_reargued, str):
            return datetime.strptime(
                instance.cluster.docket.date_reargued, "%Y-%m-%d"
            )

        return instance.cluster.docket.date_reargued

    def prepare_dateReargumentDenied(self, instance):
        """Get the docket's reargument denial date, parsing it if it is a ``YYYY-MM-DD`` string."""
        if instance.cluster.docket.date_reargument_denied is None:
            return None

        if isinstance(instance.cluster.docket.date_reargument_denied, str):
            return datetime.strptime(
                instance.cluster.docket.date_reargument_denied, "%Y-%m-%d"
            )

        return instance.cluster.docket.date_reargument_denied

    def prepare_neutralCite(self, instance):
        """Get the cluster's first neutral citation as a string, or an empty string if it has none."""
        neutral_citations = instance.cluster.citations.filter(
            type=Citation.NEUTRAL
        )
        if neutral_citations.count():
            return str(neutral_citations[0])
        return ""

    def prepare_lexisCite(self, instance):
        """Get the cluster's first Lexis citation as a string, or an empty string if it has none."""
        lexis_citations = instance.cluster.citations.filter(
            type=Citation.LEXIS
        )
        if lexis_citations.count():
            return str(lexis_citations[0])
        return ""

    def prepare_citeCount(self, instance):
        """Get the cluster's citation count."""
        return instance.cluster.citation_count

    def prepare_docketNumber(self, instance):
        """Get the docket number."""
        return instance.cluster.docket.docket_number

    def prepare_caseName(self, instance):
        """Get the cluster's best case name."""
        return best_case_name(instance.cluster)

    def prepare_caseNameFull(self, instance):
        """Get the cluster's full case name."""
        return instance.cluster.case_name_full

    def prepare_court_id(self, instance):
        """Get the ID of the docket's court."""
        return instance.cluster.docket.court.pk

    def prepare_court(self, instance):
        """Get the full name of the docket's court."""
        return instance.cluster.docket.court.full_name

    def prepare_court_citation_string(self, instance):
        """Get the citation string of the docket's court."""
        return instance.cluster.docket.court.citation_string

    def prepare_court_jurisdiction(self, instance):
        """Get the jurisdiction of the docket's court."""
        return instance.cluster.docket.court.jurisdiction

    def prepare_judge(self, instance):
        """Get the cluster's judges."""
        return instance.cluster.judges

    def prepare_panel_names(self, instance):
        """List the full names of the cluster's panel."""
        return [judge.name_full for judge in instance.cluster.panel.all()]

    def prepare_citation(self, instance):
        """List the cluster's citations as strings."""
        return [str(cite) for cite in instance.cluster.citations.all()]

    def prepare_attorney(self, instance):
        """Get the cluster's attorneys."""
        return instance.cluster.attorneys

    def prepare_suitNature(self, instance):
        """Get the cluster's nature of suit."""
        return instance.cluster.nature_of_suit

    def prepare_status(self, instance):
        """Get the cluster's precedential status."""
        return instance.cluster.precedential_status

    def prepare_procedural_history(self, instance):
        """Get the cluster's procedural history."""
        return instance.cluster.procedural_history

    def prepare_posture(self, instance):
        """Get the cluster's posture."""
        return instance.cluster.posture

    def prepare_syllabus(self, instance):
        """Get the cluster's syllabus."""
        return instance.cluster.syllabus

    def prepare_cluster_child(self, instance):
        """Join the opinion to its cluster as a child document."""
        parent_id = getattr(instance.cluster, "pk", None)
        return {"name": "opinion", "parent": parent_id}


@opinion_index.document
class OpinionClusterDocument(
    CSVSerializableDocumentMixin, OpinionBaseDocument
):
    """Search document for an opinion cluster, the parent of its opinion documents."""

    court_exact = fields.KeywordField(attr="docket.court_id")
    non_participating_judge_ids = fields.ListField(
        fields.IntegerField(multi=True),
    )
    source = fields.TextField(
        attr="source",
        analyzer="text_en_splitting_cl",
        fields={
            "exact": fields.TextField(
                analyzer="english_exact",
                search_analyzer="search_analyzer_exact",
            ),
        },
        search_analyzer="search_analyzer",
    )

    @classmethod
    def get_csv_headers(cls) -> list[str]:
        """List the header names for a CSV export."""
        return [
            "id",
            "cluster_id",
            "court_id",
            "court",
            "court_citation_string",
            "docket_id",
            "docket_number",
            "case_name",
            "case_name_full",
            "source",
            "absolute_url",
            "date_filed",
            "date_argued",
            "date_reargued",
            "date_reargument_denied",
            "judge",
            "non_participating_judge_ids",
            "panel_names",
            "attorney",
            "suit_nature",
            "citation",
            "status",
            "procedural_history",
            "posture",
            "syllabus",
            "scdb_id",
            "sibling_ids",
            "panel_ids",
            "neutral_cite",
            "lexis_cite",
            "cite_count",
        ]

    @classmethod
    def get_csv_transformations(cls) -> dict[str, Callable[..., Any]]:
        """Map fields to functions that render them for CSV export.

        Highlighted and list fields are rendered as text, the URL is made
        absolute, and the source and status are replaced with their display
        names.
        """
        list_fields = ["panel_names", "citation"]
        hl_fields = list(SEARCH_OPINION_HL_FIELDS.keys())
        transformations: dict[str, Callable[..., Any]] = {
            key: lambda x: render_string_or_list(x)
            for key in (hl_fields + list_fields)
        }

        # Add a transformation for relative URL
        transformations["absolute_url"] = lambda x: (
            f"https://www.courtlistener.com{x}"
        )

        # Add a transformation to compute Human-readable values
        transformations["source"] = ClusterSources.get_display_name
        transformations["status"] = lambda x: dict(
            PRECEDENTIAL_STATUS.NAMES
        ).get(x, x)
        return transformations

    def prepare_non_participating_judge_ids(self, instance):
        """List the IDs of the cluster's non-participating judges."""
        return list(
            instance.non_participating_judges.all().values_list(
                "id", flat=True
            )
        )

    def prepare_cluster_child(self, instance):
        """Return ``opinion_cluster`` as the document's ``cluster_child`` join value."""
        return "opinion_cluster"


class RECAPSweepDocument(DocketDocument, ESRECAPDocument):
    """Docket and filed document fields in the ``recap_sweep`` index."""

    class Index:
        name = "recap_sweep"
        settings = {
            "number_of_shards": settings.ELASTICSEARCH_RECAP_NUMBER_OF_SHARDS,
            "number_of_replicas": settings.ELASTICSEARCH_RECAP_NUMBER_OF_REPLICAS,
            "analysis": settings.ELASTICSEARCH_DSL["analysis"],
        }


class ESRECAPSweepDocument(ESRECAPBaseDocument):
    """Filed document fields in the ``recap_document_sweep`` index."""

    class Index:
        name = "recap_document_sweep"
        settings = {
            "number_of_shards": settings.ELASTICSEARCH_RECAP_NUMBER_OF_SHARDS,
            "number_of_replicas": settings.ELASTICSEARCH_RECAP_NUMBER_OF_REPLICAS,
            "analysis": settings.ELASTICSEARCH_DSL["analysis"],
        }


class ESRECAPDocumentPlain(ESRECAPDocument):
    """Filed document with its docket's parties, attorneys, and firms, for percolation."""

    docket_absolute_url = fields.KeywordField(index=False)

    # Parties
    party_id = fields.ListField(fields.IntegerField(multi=True))
    party = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    attorney_id = fields.ListField(fields.IntegerField(multi=True))
    attorney = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )
    firm_id = fields.ListField(fields.IntegerField(multi=True))
    firm = fields.ListField(
        fields.TextField(
            analyzer="text_en_splitting_cl",
            fields={
                "exact": fields.TextField(
                    analyzer="english_exact",
                    search_analyzer="search_analyzer_exact",
                ),
            },
            search_analyzer="search_analyzer",
            multi=True,
        )
    )

    def prepare_parties(self, instance):
        """Collect the IDs and names of the docket's parties, attorneys, and firms.

        Returns empty collections if the docket has more roles than
        ``MAX_ATTORNEYS_TO_PERCOLATE``.
        """
        out = {
            "party_id": set(),
            "party": set(),
            "attorney_id": set(),
            "attorney": set(),
            "firm_id": set(),
            "firm": set(),
        }

        docket = instance.docket_entry.docket
        atty_count = Role.objects.filter(docket=docket).count()
        if atty_count > settings.MAX_ATTORNEYS_TO_PERCOLATE:
            return out

        # Extract only required parties values.
        party_values = docket.parties.values_list("pk", "name")
        for pk, name in party_values.iterator():
            out["party_id"].add(pk)
            out["party"].add(name)

        # Extract only required attorney values.
        atty_values = (
            Attorney.objects.filter(roles__docket=docket)
            .distinct()
            .values_list("pk", "name")
        )
        for pk, name in atty_values.iterator():
            out["attorney_id"].add(pk)
            out["attorney"].add(name)

        # Extract only required firm values.
        firms_values = (
            AttorneyOrganization.objects.filter(
                attorney_organization_associations__docket=docket
            )
            .distinct()
            .values_list("pk", "name")
        )
        for pk, name in firms_values.iterator():
            out["firm_id"].add(pk)
            out["firm"].add(name)
        return out

    def prepare_docket_absolute_url(self, instance):
        """Get the docket's absolute URL."""
        return instance.docket_entry.docket.get_absolute_url()

    def prepare(self, instance):
        """Prepare the document, adding the docket's parties, attorneys, and firms as lists."""
        data = super().prepare(instance)
        parties_prepared = self.prepare_parties(instance)
        data["party_id"] = list(parties_prepared["party_id"])
        data["party"] = list(parties_prepared["party"])
        data["attorney_id"] = list(parties_prepared["attorney_id"])
        data["attorney"] = list(parties_prepared["attorney"])
        data["firm_id"] = list(parties_prepared["firm_id"])
        data["firm"] = list(parties_prepared["firm"])
        return data


class RECAPPercolator(
    DocketDocument, ESRECAPDocument, PreparePercolatorQueryMixin
):
    """Percolator document for RECAP search alerts, in the ``recap_percolator_index`` index."""

    rate = fields.KeywordField(attr="rate")
    percolator_query = PercolatorField()

    class Index:
        name = "recap_percolator_index"
        settings = {
            "number_of_shards": settings.ELASTICSEARCH_RECAP_ALERTS_NUMBER_OF_SHARDS,
            "number_of_replicas": settings.ELASTICSEARCH_RECAP_ALERTS_NUMBER_OF_REPLICAS,
            "analysis": settings.ELASTICSEARCH_DSL["analysis"],
        }


class OpinionPercolator(
    OpinionClusterDocument, OpinionDocument, PreparePercolatorQueryMixin
):
    """Opinions Percolator index."""

    rate = fields.KeywordField(attr="rate")
    percolator_query = PercolatorField()

    class Index:
        name = "opinions_percolator_index"
        settings = {
            "number_of_shards": settings.ELASTICSEARCH_OPINIONS_ALERTS_NUMBER_OF_SHARDS,
            "number_of_replicas": settings.ELASTICSEARCH_OPINIONS_ALERTS_NUMBER_OF_REPLICAS,
            "analysis": settings.ELASTICSEARCH_DSL["analysis"],
        }


class ESOpinionDocumentPlain(OpinionClusterDocument, OpinionDocument):
    """Document class for preparing Opinions to be percolated into the OpinionPercolator index."""

    def prepare_non_participating_judge_ids(self, instance):
        """List the IDs of the cluster's non-participating judges."""
        return list(
            instance.cluster.non_participating_judges.all().values_list(
                "id", flat=True
            )
        )

    def prepare_source(self, instance):
        """Get the cluster's source."""
        return instance.cluster.source

    def prepare_court_exact(self, instance):
        """Get the ID of the docket's court."""
        return instance.cluster.docket.court_id
