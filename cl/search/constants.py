"""Constants for building search queries, highlighting, boosts, and scopes."""

# fields that are used for highlighting or other output in the search results
import re

from cl.search.models import SEARCH_TYPES, Court, Opinion

# Courts served by each docket source other than RECAP, declared once and
# read by cl.opinion_page.docket_entry_sources and
# cl.search.es_docket_sources. Future sources may cover many courts, and
# listing them in both modules makes it easy to miss one.
SCOTUS_COURT_IDS: frozenset[str] = frozenset({"scotus"})

# Texas courts whose dockets come from TAMES (search.txcourts.gov), mapped to
# the court code TAMES uses in its case URLs: the Supreme Court, the Court of
# Criminal Appeals and the fifteen Courts of Appeals. The ids match the ones
# texas_js_court_id_to_court_id gives the merged dockets.
TAMES_COURT_CODES: dict[str, str] = {
    "tex": "cossup",
    "texcrimapp": "coscca",
    **{f"txctapp{n}": f"coa{n:02}" for n in range(1, 16)},
}
TAMES_COURT_IDS: frozenset[str] = frozenset(TAMES_COURT_CODES)

# The federal district and bankruptcy courts in each circuit (28 U.S.C. § 41),
# in the order the court picker shows the circuits. Court.appeals_to could hold
# this, but it isn't populated for these courts.
CIRCUIT_COURT_IDS: dict[str, frozenset[str]] = {
    "First Circuit": frozenset(
        "mad med nhd prd rid mab meb nhb prb rib".split()
    ),
    "Second Circuit": frozenset(
        "ctd nyed nynd nysd nywd vtd ctb nyeb nynb nysb nywb vtb".split()
    ),
    "Third Circuit": frozenset(
        "ded njd paed pamd pawd vid deb njb paeb pamb pawb vib".split()
    ),
    "Fourth Circuit": frozenset(
        "mdd nced ncmd ncwd scd vaed vawd wvnd wvsd "
        "mdb nceb ncmb ncwb scb vaeb vawb wvnb wvsb".split()
    ),
    "Fifth Circuit": frozenset(
        "laed lamd lawd msnd mssd txed txnd txsd txwd "
        "laeb lamb lawb msnb mssb txeb txnb txsb txwb".split()
    ),
    "Sixth Circuit": frozenset(
        "kyed kywd mied miwd ohnd ohsd tned tnmd tnwd "
        "kyeb kywb mieb miwb ohnb ohsb tneb tnmb tnwb".split()
    ),
    "Seventh Circuit": frozenset(
        "ilcd ilnd ilsd innd insd wied wiwd "
        "ilcb ilnb ilsb innb insb wieb wiwb".split()
    ),
    "Eighth Circuit": frozenset(
        "ared arwd iand iasd mnd moed mowd ndd ned sdd "
        "areb arwb ianb iasb mnb moeb mowb ndb nebraskab sdb".split()
    ),
    "Ninth Circuit": frozenset(
        "akd azd cacd caed cand casd gud hid idd mtd nmid nvd ord waed wawd "
        "akb arb cacb caeb canb casb gub hib idb mtb nmib nvb orb waeb "
        "wawb".split()
    ),
    "Tenth Circuit": frozenset(
        "cod ksd nmd oked oknd okwd utd wyd "
        "cob ksb nmb okeb oknb okwb utb wyb".split()
    ),
    "Eleventh Circuit": frozenset(
        "almd alnd alsd flmd flnd flsd gamd gand gasd "
        "almb alnb alsb flmb flnb flsb gamb ganb gasb".split()
    ),
    "D.C. Circuit": frozenset({"dcd", "dcb"}),
}

PEOPLE_ES_HL_FIELDS = {
    "name": 0,
    "dob_city": 0,
    "political_affiliation": 0,
    "school": 0,
}
PEOPLE_ES_HL_KEYWORD_FIELDS = [
    "dob_state_id",
]

# ES fields that are used in the search queries
SEARCH_ORAL_ARGUMENT_QUERY_FIELDS = [
    "court",
    "court_citation_string",
    "judge",
    "dateArgued_text",
    "dateReargued_text",
    "dateReargumentDenied_text",
    "court_id_text",
    "sha1",
]
SEARCH_PEOPLE_CHILD_QUERY_FIELDS = [
    "gender",
    "alias",
    "dob_city",
    "political_affiliation",
    "religion",
    "fjc_id",
    "aba_rating",
    "school",
    "position_type",
    "nomination_process",
    "judicial_committee_action",
    "selection_method",
    "termination_reason",
    "court_full_name",
    "court_citation_string",
    "court_exact",
    "organization_name",
    "job_title",
]
SEARCH_PEOPLE_PARENT_QUERY_FIELDS = [
    "gender",
    "alias",
    "dob_city",
    "political_affiliation",
    "religion",
    "fjc_id",
    "aba_rating",
    "school",
]
SEARCH_RECAP_CHILD_QUERY_FIELDS = [
    "case_name_full",
    "suitNature",
    "juryDemand",
    "cause",
    "assignedTo",
    "referredTo",
    "court",
    "court_id",
    "court_citation_string",
    "chapter",
    "trustee_str",
    "short_description",
    "plain_text",
    "document_type",
]
SEARCH_RECAP_PARENT_QUERY_FIELDS = [
    "case_name_full",
    "suitNature",
    "cause",
    "juryDemand",
    "assignedTo",
    "referredTo",
    "court",
    "court_id",
    "court_citation_string",
    "chapter",
    "trustee_str",
]
SEARCH_OPINION_QUERY_FIELDS = [
    "court",
    "court_id",
    "citation",
    "judge",
    "caseNameFull",
    "status",
    "suitNature",
    "attorney",
    "procedural_history",
    "posture",
    "syllabus",
]
SEARCH_MLT_OPINION_QUERY_FIELDS = [
    "text.exact",
]

# ES fields that are used for highlighting
SEARCH_HL_TAG = "mark"
ALERTS_HL_TAG = "strong"
SEARCH_ORAL_ARGUMENT_ES_HL_FIELDS = {
    "caseName": 0,
    "judge": 0,
    "docketNumber": 0,
    "court_citation_string": 0,
    "text": 100,
}
SEARCH_ALERTS_ORAL_ARGUMENT_ES_HL_FIELDS = {
    "caseName": 0,
    "text": 100,
    "docketNumber": 0,
    "judge": 0,
}
SEARCH_RECAP_HL_FIELDS = {
    "assignedTo": 0,
    "caseName": 0,
    "cause": 0,
    "court_citation_string": 0,
    "docketNumber": 0,
    "juryDemand": 0,
    "referredTo": 0,
    "suitNature": 0,
}
SEARCH_OPINION_HL_FIELDS = {
    "caseName": 0,
    "citation": 0,
    "court_citation_string": 0,
    "docketNumber": 0,
    "suitNature": 0,
}

SEARCH_ALERTS_OPINION_HL_FIELDS = {
    "caseName": 0,
    "docketNumber": 0,
    "text": 500,
}


# In RECAP Search, it is necessary to display 'plain_text' as a truncated snippet,
# where the snippet length is determined by 'fragment_size'.
# For all other fields, the complete content should be returned.
# To specify the 'fragment_size', set its value to 0 for no truncation,
# or provide a different integer to limit the snippet length.
SEARCH_RECAP_CHILD_HL_FIELDS = {
    "short_description": 0,
    "description": 0,
    "plain_text": 100,
}
SEARCH_OPINION_CHILD_HL_FIELDS = {
    "text": 100,
}
SEARCH_RECAP_CHILD_EXCLUDE_FIELDS = {
    "plain_text": 100,
}
SEARCH_OPINION_CHILD_EXCLUDE_FIELDS = {
    "text": 100,
}

api_child_highlight_map = {
    (True, SEARCH_TYPES.OPINION): SEARCH_OPINION_CHILD_HL_FIELDS,
    (True, SEARCH_TYPES.RECAP): SEARCH_RECAP_CHILD_HL_FIELDS,
    (True, SEARCH_TYPES.RECAP_DOCUMENT): SEARCH_RECAP_CHILD_HL_FIELDS,
    (True, SEARCH_TYPES.DOCKETS): SEARCH_RECAP_CHILD_HL_FIELDS,
    (False, SEARCH_TYPES.OPINION): SEARCH_OPINION_CHILD_EXCLUDE_FIELDS,
    (False, SEARCH_TYPES.RECAP): SEARCH_RECAP_CHILD_EXCLUDE_FIELDS,
    (False, SEARCH_TYPES.RECAP_DOCUMENT): SEARCH_RECAP_CHILD_EXCLUDE_FIELDS,
    (False, SEARCH_TYPES.DOCKETS): SEARCH_RECAP_CHILD_EXCLUDE_FIELDS,
}

# Search query for related items
RELATED_PATTERN = re.compile(
    r"""
    (^|\s)                      # beginning of string or whitespace
    (?P<pfx>related:            # "related:" query prefix
        (?P<pks>(               # find related items for these IDs
            ([0-9]+)(,[0-9]+)*  # one or more integers (comma separated)
            )
        )
    )
    ($|\s)                      # end of string or whitespace
    """,
    re.VERBOSE,
)

# Search Boosts
recap_boosts_qf = {
    "text": 1.0,
    "caseName": 4.0,
    "docketNumber": 3.0,
    "description": 2.0,
}
recap_boosts_es = {
    # Docket fields
    "caseName.exact": 4.0,
    "docketNumber": 3.0,
    # RECAPDocument fields:
    "description": 2.0,
}
recap_boosts_pf = {"text": 3.0, "caseName": 3.0, "description": 3.0}
opinion_boosts_es = {
    "text": 1.0,
    "type": 1.0,
    # Cluster fields
    "caseName.exact": 4.0,
    "docketNumber": 2.0,
}
BOOSTS: dict[str, dict[str, dict[str, float]]] = {
    "qf": {
        SEARCH_TYPES.OPINION: {
            "text": 1.0,
            "type": 1.0,
            # Cluster fields
            "caseName": 4.0,
            "docketNumber": 2.0,
        },
        SEARCH_TYPES.RECAP: recap_boosts_qf,
        SEARCH_TYPES.DOCKETS: recap_boosts_qf,
        SEARCH_TYPES.RECAP_DOCUMENT: recap_boosts_qf,
        SEARCH_TYPES.ORAL_ARGUMENT: {
            "text": 1.0,
            "caseName.exact": 4.0,
            "docketNumber": 2.0,
        },
        SEARCH_TYPES.PEOPLE: {
            # Was previously 4, but that had bad results for the name "William"
            # due to Williams and Mary College.
            "name": 8,
            # Suppress these fields b/c a match on them returns the wrong
            # person.
            "appointer": 0.3,
            "supervisor": 0.3,
            "predecessor": 0.3,
        },
    },
    "es": {
        SEARCH_TYPES.RECAP: recap_boosts_es,
        SEARCH_TYPES.DOCKETS: recap_boosts_es,
        SEARCH_TYPES.RECAP_DOCUMENT: recap_boosts_es,
        SEARCH_TYPES.OPINION: opinion_boosts_es,
    },
}


o_type_index_map = {
    Opinion.COMBINED: "combined-opinion",
    Opinion.UNANIMOUS: "unanimous-opinion",
    Opinion.LEAD: "lead-opinion",
    Opinion.PLURALITY: "plurality-opinion",
    Opinion.CONCURRENCE: "concurrence-opinion",
    Opinion.CONCUR_IN_PART: "in-part-opinion",
    Opinion.DISSENT: "dissent",
    Opinion.ADDENDUM: "addendum",
    Opinion.REMITTUR: "remittitur",
    Opinion.REHEARING: "rehearing",
    Opinion.ON_THE_MERITS: "on-the-merits",
    Opinion.ON_MOTION_TO_STRIKE: "on-motion-to-strike",
    Opinion.TRIAL_COURT: "trial-court-document",
}


cardinality_query_unique_ids = {
    SEARCH_TYPES.RECAP: "docket_id",
    SEARCH_TYPES.DOCKETS: "docket_id",
    SEARCH_TYPES.RECAP_DOCUMENT: "id",
    SEARCH_TYPES.OPINION: "cluster_id",
    SEARCH_TYPES.PEOPLE: "id",
    SEARCH_TYPES.ORAL_ARGUMENT: "id",
    SEARCH_TYPES.PARENTHETICAL: "id",
}

# SCOTUS documents have no id, so document counts also count their uid,
# and the v4 API cursor uses it to break ties. Each pair needs matching
# keys in build_sort_results' order_by_map.
cardinality_query_extra_unique_ids = {
    SEARCH_TYPES.RECAP_DOCUMENT: "uid",
}


date_decay_relevance_types = {
    SEARCH_TYPES.OPINION: {
        "field": "dateFiled",
        "scale": 50,
        "decay": 0.2,
        "min_score": 0.1,
    },
    SEARCH_TYPES.RECAP: {
        "field": "dateFiled",
        "scale": 20,
        "decay": 0.2,
        "min_score": 0.1,
    },
    SEARCH_TYPES.DOCKETS: {
        "field": "dateFiled",
        "scale": 20,
        "decay": 0.2,
        "min_score": 0.1,
    },
    SEARCH_TYPES.RECAP_DOCUMENT: {
        "field": "dateFiled",
        "scale": 20,
        "decay": 0.2,
        "min_score": 0.1,
    },
    SEARCH_TYPES.ORAL_ARGUMENT: {
        "field": "dateArgued",
        "scale": 50,
        "decay": 0.2,
        "min_score": 0.1,
    },
}


jurisdiction_relevance_multipliers = {
    # 0.8
    Court.FEDERAL_APPELLATE: 0.8,
    Court.STATE_SUPREME: 0.8,
    Court.TRIBAL_SUPREME: 0.8,
    Court.TERRITORY_SUPREME: 0.8,
    # 0.6
    Court.FEDERAL_DISTRICT: 0.6,
    Court.FEDERAL_BANKRUPTCY_PANEL: 0.6,
    Court.STATE_APPELLATE: 0.6,
    Court.TRIBAL_APPELLATE: 0.6,
    Court.TERRITORY_APPELLATE: 0.6,
    Court.STATE_ATTORNEY_GENERAL: 0.6,
    Court.MILITARY_APPELLATE: 0.6,
    # 0.4
    Court.FEDERAL_SPECIAL: 0.4,
    Court.FEDERAL_BANKRUPTCY: 0.4,
    Court.STATE_TRIAL: 0.4,
    Court.STATE_SPECIAL: 0.4,
    Court.TRIBAL_TRIAL: 0.4,
    Court.TRIBAL_SPECIAL: 0.4,
    Court.TERRITORY_TRIAL: 0.4,
    Court.TERRITORY_SPECIAL: 0.4,
    Court.MILITARY_TRIAL: 0.4,
    Court.COMMITTEE: 0.4,
    # 0.2
    Court.INTERNATIONAL: 0.2,
}


# Homepage corpus search tabs.
# Server-rendered so tabs appear before Alpine initializes (see #7035).
CORPUS_SEARCH_SCOPES = (
    {
        "label": "Case Law",
        "type": "o",
        "short_description": "10M+ Opinions",
    },
    {
        "label": "RECAP Archive",
        "type": "r",
        "short_description": "500M+ Records",
    },
    {
        "label": "Oral Arguments",
        "type": "oa",
        "short_description": "90k+ Audio Files",
    },
    {
        "label": "Judges",
        "type": "p",
        "short_description": "15k+ Profiles",
    },
)
