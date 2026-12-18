"""Signal handlers that keep search indices, caches, and related records in sync with search models."""

import logging

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Model, QuerySet
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from cl.audio.models import Audio
from cl.citations.models import (
    UnmatchedCitation,
    UnmatchedCitationFromRECAPDocument,
)
from cl.citations.tasks import (
    find_citations_and_parantheticals_for_recap_documents,
)
from cl.favorites.utils import send_prayer_emails
from cl.lib.courts import get_cache_key_for_court_list
from cl.lib.es_signal_processor import DocumentModelMapping, ESSignalProcessor
from cl.people_db.models import (
    ABARating,
    Education,
    Person,
    PoliticalAffiliation,
    Position,
    School,
)
from cl.search.docket_number_cleaner import (
    clean_docket_number_raw_and_update_redis_cache,
)
from cl.search.documents import (
    AudioDocument,
    DocketDocument,
    ESRECAPDocument,
    OpinionClusterDocument,
    OpinionDocument,
    ParentheticalGroupDocument,
    PersonDocument,
    PositionDocument,
)
from cl.search.models import (
    BankruptcyInformation,
    Citation,
    Court,
    Docket,
    DocketEntry,
    FloridaDocketEntry,
    FloridaDocument,
    Opinion,
    OpinionCluster,
    OpinionsCited,
    Parenthetical,
    ParentheticalGroup,
    RECAPDocument,
    SCOTUSDocketEntry,
    ScotusDocketMetadata,
    SCOTUSDocument,
    TexasDocketEntry,
    TexasDocument,
)
from cl.search.state.shared import AbstractStateDocument
from cl.settings import DEVELOPMENT, TESTING

logger = logging.getLogger(__name__)
# This field mapping is used to define which fields should be updated in the
# Elasticsearch index document when they change in the DB. The outer keys
# represent the actions that will trigger signals:
# save: On model save
# delete: On model delete
# m2m: On many-to-many field changes
# reverse: On ForeignKey reverse relation changes
# For every action key, a dict for each Model that needs to be tracked should
# be added, where the key for these child dicts is the Model.
# In each Model dict, another dict should be added for every query relation
# (relative to the main model) that needs to be tracked. The key for these
# dicts is the query path relative to the main model:
# e.g: opinion__cluster__docket relative to ParentheticalGroup.
# Within each of these dicts, an additional dict containing tracked fields
# should be added. Keys should be the field name on the Model and values
# should be the field name in the ES document.


pa_field_mapping: DocumentModelMapping = {
    "save": {
        Docket: {
            "opinion__cluster__docket": {
                "docket_number": ["docketNumber"],
                "court_id": ["court_id"],
            }
        },
        Opinion: {
            "opinion": {
                "author_id": ["author_id"],
                "cluster_id": ["cluster_id"],
                "extracted_by_ocr": ["opinion_extracted_by_ocr"],
            },
        },
        OpinionCluster: {
            "representative__describing_opinion__cluster": {
                "slug": ["describing_opinion_cluster_slug"],
            },
            "opinion__cluster": {
                "case_name": ["caseName"],
                "citation_count": ["citeCount"],
                "date_filed": ["dateFiled"],
                "slug": ["opinion_cluster_slug"],
                "docket_id": ["docket_id"],
                "judges": ["judge"],
                "nature_of_suit": ["suitNature"],
                "precedential_status": ["status"],
            },
        },
        Parenthetical: {
            "representative": {
                "score": ["representative_score"],
                "text": ["representative_text"],
            },
        },
        ParentheticalGroup: {
            "self": {
                "representative_id": ["prepare"],
                "opinion_id": ["prepare"],
            },
        },
    },
    "delete": {ParentheticalGroup: {}},  # Delete action, this only applies to
    # the main model, no field mapping is required.
    "m2m": {
        OpinionCluster.panel.through: {
            "opinion__cluster": {
                "panel_ids": "panel_ids",
            },
        },
        OpinionsCited: {
            "opinion": {
                "cites": "cites",
            },
        },
    },
    "reverse": {
        Citation: {
            "opinion__cluster": {
                "all": ["citation"],
                Citation.NEUTRAL: ["citation", "neutralCite"],
                Citation.LEXIS: ["citation", "lexisCite"],
            },
        }
    },
    "reverse-delete": {
        Citation: {
            "opinion__cluster": {
                "all": ["citation"],
                Citation.NEUTRAL: ["citation", "neutralCite"],
                Citation.LEXIS: ["citation", "lexisCite"],
            },
        }
    },
}

oa_field_mapping: DocumentModelMapping = {
    "save": {
        Docket: {
            "docket": {
                "date_argued": ["dateArgued", "dateArgued_text"],
                "date_reargued": ["dateReargued", "dateReargued_text"],
                "date_reargument_denied": [
                    "dateReargumentDenied",
                    "dateReargumentDenied_text",
                ],
                "docket_number": ["docketNumber"],
                "slug": ["docket_slug", "absolute_url"],
            }
        },
        Audio: {
            "self": {
                "case_name": ["caseName"],
                "case_name_short": ["caseName"],
                "case_name_full": ["case_name_full"],
                "duration": ["duration"],
                "download_url": ["download_url"],
                "local_path_mp3": ["file_size_mp3", "local_path"],
                "judges": ["judge"],
                "sha1": ["sha1"],
                "source": ["source"],
                "stt_transcript": ["prepare"],
                "docket_id": ["prepare"],
            },
        },
    },
    "delete": {Audio: {}},
    "m2m": {Audio.panel.through: {"audio": {"panel_ids": "panel_ids"}}},
    "reverse": {},
    "reverse-delete": {},
}

p_field_mapping: DocumentModelMapping = {
    "save": {
        Person: {
            "self": {
                "name_first": ["name", "name_reverse"],
                "name_middle": ["name", "name_reverse"],
                "name_last": ["name", "name_reverse"],
                "name_suffix": ["name", "name_reverse"],
                "religion": ["religion"],
                "gender": ["gender"],
                "dob_city": ["dob_city"],
                "dob_state": ["dob_state", "dob_state_id"],
                "fjc_id": ["fjc_id"],
                "date_dob": ["dob"],
                "date_dod": ["dod"],
                "date_granularity_dob": ["date_granularity_dob"],
                "date_granularity_dod": ["date_granularity_dod"],
                "slug": ["absolute_url"],
            },
        },
    },
    "delete": {Person: {}},
    "m2m": {Person.race.through: {"person": {"races": "races"}}},
    "reverse": {
        Education: {"educations": {"all": ["school"]}},
        ABARating: {"aba_ratings": {"all": ["aba_rating"]}},
        PoliticalAffiliation: {
            "political_affiliations": {
                "all": ["political_affiliation", "political_affiliation_id"]
            }
        },
    },
    "reverse-delete": {
        Education: {"person": {"all": ["school"]}},
        ABARating: {"person": {"all": ["aba_rating"]}},
        PoliticalAffiliation: {
            "person": {
                "all": ["political_affiliation", "political_affiliation_id"]
            }
        },
    },
}

position_field_mapping: DocumentModelMapping = {
    "save": {
        Person: {
            "appointer__person": {
                "name_first": ["appointer"],
                "name_middle": ["appointer"],
                "name_last": ["appointer"],
                "name_suffix": ["appointer"],
            },
            "predecessor": {
                "name_first": ["predecessor"],
                "name_middle": ["predecessor"],
                "name_last": ["predecessor"],
                "name_suffix": ["predecessor"],
            },
            "supervisor": {
                "name_first": ["supervisor"],
                "name_middle": ["supervisor"],
                "name_last": ["supervisor"],
                "name_suffix": ["supervisor"],
            },
            "person": {
                "name_first": ["name"],
                "name_middle": ["name"],
                "name_last": ["name"],
                "name_suffix": ["name"],
                "religion": ["religion"],
                "gender": ["gender"],
                "dob_city": ["dob_city"],
                "dob_state": ["dob_state", "dob_state_id"],
                "fjc_id": ["fjc_id"],
                "date_dob": ["dob"],
                "date_dod": ["dod"],
            },
        },
        School: {"educations__school": {"name": ["school"]}},
        Position: {
            "self": {
                "organization_name": ["organization_name"],
                "job_title": ["job_title"],
                "position_type": ["position_type"],
                "date_nominated": ["date_nominated"],
                "date_elected": ["date_elected"],
                "date_recess_appointment": ["date_recess_appointment"],
                "date_referred_to_judicial_committee": [
                    "date_referred_to_judicial_committee"
                ],
                "date_judicial_committee_action": [
                    "date_judicial_committee_action"
                ],
                "date_hearing": ["date_hearing"],
                "date_confirmation": ["date_confirmation"],
                "date_start": ["date_start"],
                "date_granularity_start": ["date_granularity_start"],
                "date_retirement": ["date_retirement"],
                "date_termination": ["date_termination"],
                "date_granularity_termination": [
                    "date_granularity_termination"
                ],
                "judicial_committee_action": ["judicial_committee_action"],
                "nomination_process": ["nomination_process"],
                "how_selected": ["selection_method", "selection_method_id"],
                "termination_reason": ["termination_reason"],
                "court_id": ["prepare"],
                "person_id": ["prepare"],
                "appointer_id": ["prepare"],
                "supervisor_id": ["prepare"],
                "predecessor_id": ["prepare"],
            },
        },
    },
    "delete": {Position: {}},
    "m2m": {Person.race.through: {"person": {"races": "races"}}},
    "reverse": {},
    "reverse-delete": {},
}

docket_field_mapping: DocumentModelMapping = {
    "save": {
        Docket: {
            "self": {
                "case_name": ["caseName", "party"],
                "case_name_short": ["caseName"],
                "case_name_full": ["case_name_full", "caseName"],
                "docket_number": ["docketNumber"],
                "nature_of_suit": ["suitNature"],
                "cause": ["cause"],
                "jury_demand": ["juryDemand"],
                "jurisdiction_type": ["jurisdictionType"],
                "date_argued": ["dateArgued"],
                "date_filed": ["dateFiled"],
                "date_terminated": ["dateTerminated"],
                "assigned_to_id": ["assigned_to_id", "assignedTo"],
                "referred_to_id": ["referred_to_id", "referredTo"],
                "assigned_to_str": ["assignedTo"],
                "referred_to_str": ["referredTo"],
                "slug": ["docket_slug", "docket_absolute_url"],
                "pacer_case_id": ["pacer_case_id"],
                "source": [""],  # Not indexed field.
            },
        },
        Person: {
            "assigned_to": {
                "name_first": ["assignedTo"],
                "name_middle": ["assignedTo"],
                "name_last": ["assignedTo"],
                "get_name_suffix_display": ["assignedTo"],
            },
            "referred_to": {
                "name_first": ["referredTo"],
                "name_middle": ["referredTo"],
                "name_last": ["referredTo"],
                "get_name_suffix_display": ["referredTo"],
            },
        },
    },
    "delete": {Docket: {}},
    "m2m": {},
    "reverse": {
        BankruptcyInformation: {
            "bankruptcy_information": {
                "chapter": ["chapter"],
                "trustee_str": ["trustee_str"],
            }
        },
        ScotusDocketMetadata: {
            "scotus_metadata": {
                "capital_case": ["capital_case"],
            }
        },
    },
    "reverse-delete": {
        BankruptcyInformation: {"docket": {"all": ["chapter", "trustee_str"]}},
        ScotusDocketMetadata: {"docket": {"all": ["capital_case"]}},
    },
}

recap_document_field_mapping: DocumentModelMapping = {
    "save": {
        RECAPDocument: {
            "self": {
                "description": ["short_description"],
                "document_type": ["document_type", "absolute_url"],
                "document_number": ["document_number", "absolute_url"],
                "pacer_doc_id": ["pacer_doc_id"],
                "plain_text": ["plain_text"],
                "attachment_number": ["attachment_number", "absolute_url"],
                "is_available": ["is_available"],
                "page_count": ["page_count"],
                "filepath_local": ["filepath_local"],
                "docket_entry_id": ["prepare"],
            },
        },
        DocketEntry: {
            "docket_entry": {
                "description": ["description"],
                "entry_number": ["entry_number"],
                "date_filed": ["entry_date_filed"],
            }
        },
        Docket: {
            "docket_entry__docket": {
                "case_name": ["caseName"],
                "case_name_full": ["case_name_full"],
                "docket_number": ["docketNumber"],
                "nature_of_suit": ["suitNature"],
                "cause": ["cause"],
                "jury_demand": ["juryDemand"],
                "jurisdiction_type": ["jurisdictionType"],
                "date_argued": ["dateArgued"],
                "date_filed": ["dateFiled"],
                "date_terminated": ["dateTerminated"],
                "assigned_to_id": ["assigned_to_id", "assignedTo"],
                "referred_to_id": ["referred_to_id", "referredTo"],
                "assigned_to_str": ["assignedTo"],
                "referred_to_str": ["referredTo"],
                "pacer_case_id": ["pacer_case_id"],
            }
        },
        Person: {
            "assigned_to": {
                "name_first": ["assignedTo"],
                "name_middle": ["assignedTo"],
                "name_last": ["assignedTo"],
                "get_name_suffix_display": ["assignedTo"],
            },
            "referred_to": {
                "name_first": ["referredTo"],
                "name_middle": ["referredTo"],
                "name_last": ["referredTo"],
                "get_name_suffix_display": ["referredTo"],
            },
        },
    },
    "delete": {RECAPDocument: {}},
    "m2m": {},
    "reverse": {},
    "reverse-delete": {},
}

scotus_document_field_mapping: DocumentModelMapping = {
    "save": {
        SCOTUSDocument: {
            "self": {
                "description": ["short_description"],
                "document_number": ["document_number", "absolute_url"],
                "attachment_number": ["attachment_number", "absolute_url"],
                "plain_text": ["plain_text"],
                "page_count": ["page_count"],
                "filepath_local": ["filepath_local", "is_available"],
                "docket_entry_id": ["prepare"],
            },
        },
        SCOTUSDocketEntry: {
            "docket_entry": {
                "description": ["description"],
                "entry_number": ["entry_number"],
                "date_filed": ["entry_date_filed"],
            }
        },
        Docket: {
            "docket_entry__docket": {
                "case_name": ["caseName"],
                "case_name_full": ["case_name_full"],
                "docket_number": ["docketNumber"],
                "nature_of_suit": ["suitNature"],
                "cause": ["cause"],
                "jury_demand": ["juryDemand"],
                "jurisdiction_type": ["jurisdictionType"],
                "date_argued": ["dateArgued"],
                "date_filed": ["dateFiled"],
                "date_terminated": ["dateTerminated"],
                "assigned_to_id": ["assigned_to_id", "assignedTo"],
                "referred_to_id": ["referred_to_id", "referredTo"],
                "assigned_to_str": ["assignedTo"],
                "referred_to_str": ["referredTo"],
            }
        },
        Person: {
            "assigned_to": {
                "name_first": ["assignedTo"],
                "name_middle": ["assignedTo"],
                "name_last": ["assignedTo"],
                "get_name_suffix_display": ["assignedTo"],
            },
            "referred_to": {
                "name_first": ["referredTo"],
                "name_middle": ["referredTo"],
                "name_last": ["referredTo"],
                "get_name_suffix_display": ["referredTo"],
            },
        },
    },
    "delete": {SCOTUSDocument: {}},
    "m2m": {},
    "reverse": {},
    "reverse-delete": {},
}

texas_document_field_mapping: DocumentModelMapping = {
    "save": {
        TexasDocument: {
            "self": {
                "description": ["short_description"],
                "plain_text": ["plain_text"],
                "page_count": ["page_count"],
                "filepath_local": ["filepath_local", "is_available"],
                "docket_entry_id": ["prepare"],
            },
        },
        TexasDocketEntry: {
            "docket_entry": {
                # The entry's text is in entry_type; see prepare_description.
                "entry_type": ["description"],
                "disposition": ["disposition"],
                "date_filed": ["entry_date_filed"],
            }
        },
        Docket: {
            "docket_entry__docket": {
                "case_name": ["caseName"],
                "case_name_full": ["case_name_full"],
                "docket_number": ["docketNumber"],
                "nature_of_suit": ["suitNature"],
                "cause": ["cause"],
                "jury_demand": ["juryDemand"],
                "jurisdiction_type": ["jurisdictionType"],
                "date_argued": ["dateArgued"],
                "date_filed": ["dateFiled"],
                "date_terminated": ["dateTerminated"],
                "assigned_to_id": ["assigned_to_id", "assignedTo"],
                "referred_to_id": ["referred_to_id", "referredTo"],
                "assigned_to_str": ["assignedTo"],
                "referred_to_str": ["referredTo"],
            }
        },
        Person: {
            "assigned_to": {
                "name_first": ["assignedTo"],
                "name_middle": ["assignedTo"],
                "name_last": ["assignedTo"],
                "get_name_suffix_display": ["assignedTo"],
            },
            "referred_to": {
                "name_first": ["referredTo"],
                "name_middle": ["referredTo"],
                "name_last": ["referredTo"],
                "get_name_suffix_display": ["referredTo"],
            },
        },
    },
    "delete": {TexasDocument: {}},
    "m2m": {},
    "reverse": {},
    "reverse-delete": {},
}

florida_document_field_mapping: DocumentModelMapping = {
    "save": {
        FloridaDocument: {
            "self": {
                "document_name": ["short_description"],
                "plain_text": ["plain_text"],
                "page_count": ["page_count"],
                "filepath_local": ["filepath_local", "is_available"],
                "docket_entry_id": ["prepare"],
            },
        },
        FloridaDocketEntry: {
            "docket_entry": {
                "description": ["description"],
                "date_submitted": ["entry_date_filed"],
                "status": ["entry_status"],
                "entry_name": ["short_description"],
            }
        },
        Docket: {
            "docket_entry__docket": {
                "case_name": ["caseName"],
                "case_name_full": ["case_name_full"],
                "docket_number": ["docketNumber"],
                "nature_of_suit": ["suitNature"],
                "cause": ["cause"],
                "jury_demand": ["juryDemand"],
                "jurisdiction_type": ["jurisdictionType"],
                "date_argued": ["dateArgued"],
                "date_filed": ["dateFiled"],
                "date_terminated": ["dateTerminated"],
                "assigned_to_id": ["assigned_to_id", "assignedTo"],
                "referred_to_id": ["referred_to_id", "referredTo"],
                "assigned_to_str": ["assignedTo"],
                "referred_to_str": ["referredTo"],
            }
        },
        Person: {
            "assigned_to": {
                "name_first": ["assignedTo"],
                "name_middle": ["assignedTo"],
                "name_last": ["assignedTo"],
                "get_name_suffix_display": ["assignedTo"],
            },
            "referred_to": {
                "name_first": ["referredTo"],
                "name_middle": ["referredTo"],
                "name_last": ["referredTo"],
                "get_name_suffix_display": ["referredTo"],
            },
        },
    },
    "delete": {FloridaDocument: {}},
    "m2m": {},
    "reverse": {},
    "reverse-delete": {},
}

o_field_mapping: DocumentModelMapping = {
    "save": {
        Docket: {
            "docket": {
                "docket_number": ["docketNumber"],
                "date_argued": ["dateArgued"],
                "date_reargued": ["dateReargued"],
                "date_reargument_denied": ["dateReargumentDenied"],
            }
        },
        OpinionCluster: {
            "sub_opinions": {
                "case_name": ["caseName"],
                "case_name_full": ["caseName", "caseNameFull"],
                "case_name_short": ["caseName"],
                "date_filed": ["dateFiled"],
                "judges": ["judge"],
                "attorneys": ["attorney"],
                "nature_of_suit": ["suitNature"],
                "precedential_status": ["status"],
                "procedural_history": ["procedural_history"],
                "posture": ["posture"],
                "syllabus": ["syllabus"],
                "scdb_id": ["scdb_id"],
                "citation_count": ["citeCount"],
                "slug": ["absolute_url"],
            }
        },
        Opinion: {
            "self": {
                "author_id": ["author_id"],
                "type": ["type", "type_text"],
                "per_curiam": ["per_curiam"],
                "download_url": ["download_url"],
                "local_path": ["local_path"],
                "html_columbia": ["text"],
                "html_lawbox": ["text"],
                "xml_harvard": ["text"],
                "xml_scan": ["text"],
                "html_anon_2020": ["text"],
                "html": ["text"],
                "plain_text": ["text"],
                "html_with_citations": ["text"],
                "sha1": ["sha1"],
                "ordering_key": ["ordering_key"],
            },
        },
    },
    "delete": {Opinion: {}},
    "m2m": {
        Opinion.joined_by.through: {
            "opinion": {
                "joined_by_ids": "joined_by_ids",
            },
        },
    },
    "reverse": {
        OpinionsCited: {"cited_opinions": {"all": ["cites"]}},
    },  # For handling OpinionsCited.save() in add_manual_citations command
    "reverse-delete": {},
}

o_cluster_field_mapping: DocumentModelMapping = {
    "save": {
        Docket: {
            "docket": {
                "court_id": ["court_exact"],
                "docket_number": ["docketNumber"],
                "date_argued": ["dateArgued"],
                "date_reargued": ["dateReargued"],
                "date_reargument_denied": ["dateReargumentDenied"],
            }
        },
        OpinionCluster: {
            "self": {
                "docket_id": ["prepare"],
                "case_name": ["caseName"],
                "case_name_short": ["caseName"],
                "case_name_full": ["caseNameFull", "caseName"],
                "date_filed": ["dateFiled"],
                "judges": ["judge"],
                "attorneys": ["attorney"],
                "nature_of_suit": ["suitNature"],
                "precedential_status": ["status"],
                "procedural_history": ["procedural_history"],
                "posture": ["posture"],
                "syllabus": ["syllabus"],
                "scdb_id": ["scdb_id"],
                "citation_count": ["citeCount"],
                "slug": ["absolute_url"],
                "source": ["source"],
            },
        },
    },
    "delete": {OpinionCluster: {}},
    "m2m": {
        OpinionCluster.panel.through: {
            "opinioncluster": {
                "panel_ids": "panel_ids",
            },
        },
        OpinionCluster.non_participating_judges.through: {
            "opinioncluster": {
                "non_participating_judge_ids": "non_participating_judge_ids",
            },
        },
    },
    "reverse": {
        Opinion: {"sub_opinions": {"cluster_id": ["sibling_ids"]}},
        Citation: {
            "citations": {"all": ["citation", "neutralCite", "lexisCite"]}
        },
    },
    "reverse-delete": {
        Opinion: {"cluster": {"all": ["sibling_ids"]}},
        Citation: {
            "cluster": {"all": ["citation", "neutralCite", "lexisCite"]}
        },
    },
}


# Instantiate a new ESSignalProcessor() for each Model/Document that needs to
# be tracked. The arguments are: main model, ES document mapping, and field mapping dict.
pa_signal_processor = ESSignalProcessor(
    ParentheticalGroup,
    ParentheticalGroupDocument,
    pa_field_mapping,
)

_oa_signal_processor = ESSignalProcessor(
    Audio,
    AudioDocument,
    oa_field_mapping,
)

_p_signal_processor = ESSignalProcessor(
    Person, PersonDocument, p_field_mapping
)

_position_signal_processor = ESSignalProcessor(
    Position, PositionDocument, position_field_mapping
)

# Temporarily disable ES indexing signals for RECAP documents.
if not settings.ELASTICSEARCH_RECAP_DOCS_SIGNALS_DISABLED:
    _recap_document_signal_processor = ESSignalProcessor(
        RECAPDocument, ESRECAPDocument, recap_document_field_mapping
    )
    _scotus_document_signal_processor = ESSignalProcessor(
        SCOTUSDocument, ESRECAPDocument, scotus_document_field_mapping
    )
    _texas_document_signal_processor = ESSignalProcessor(
        TexasDocument, ESRECAPDocument, texas_document_field_mapping
    )
    _florida_document_signal_processor = ESSignalProcessor(
        FloridaDocument, ESRECAPDocument, florida_document_field_mapping
    )
if not settings.ELASTICSEARCH_DOCKETS_SIGNALS_DISABLED:
    _docket_signal_processor = ESSignalProcessor(
        Docket, DocketDocument, docket_field_mapping
    )
if settings.ELASTICSEARCH_OPINIONS_SIGNALS_ENABLED:
    _o_signal_processor = ESSignalProcessor(
        Opinion, OpinionDocument, o_field_mapping
    )
if settings.ELASTICSEARCH_CLUSTERS_SIGNALS_ENABLED:
    _o_cluster_signal_processor = ESSignalProcessor(
        OpinionCluster, OpinionClusterDocument, o_cluster_field_mapping
    )


DEFAULT_RD_CITATION_QUEUE = "celery"


@receiver(
    post_save,
    sender=RECAPDocument,
    dispatch_uid="handle_recap_doc_change_uid",
)
def handle_recap_doc_change(
    sender, instance: RECAPDocument, update_fields=None, **kwargs
):
    """Right now, this receiver exists to enqueue the task to parse RECAPDocuments for caselaw citations. More functionality can be put here later. There may be things currently in the save function of RECAPDocument that would be better placed here for reasons of maintainability and testability."""
    # Whenever pdf text is processed, it will update the plain_text field.
    # When we get updated text for a doc, we want to parse it for citations.
    if update_fields is not None and "plain_text" in update_fields:
        # Even though the task itself filters for qualifying ocr_status,
        # we don't want to clog the TQ with unnecessary items.
        if instance.ocr_status in (
            RECAPDocument.OCR_COMPLETE,
            RECAPDocument.OCR_UNNECESSARY,
        ):
            # Batch jobs may set ``citation_queue`` on the instance to route
            # this task off the default queue and avoid clogging it.
            queue = (
                getattr(instance, "citation_queue", None)
                or DEFAULT_RD_CITATION_QUEUE
            )
            find_citations_and_parantheticals_for_recap_documents.apply_async(
                args=([instance.pk],), queue=queue
            )

    if (
        instance.es_rd_field_tracker.has_changed("is_available")
        and instance.is_available
    ):
        send_prayer_emails(instance)


@receiver(
    post_save,
    sender=Citation,
    dispatch_uid="handle_citation_save_uid",
)
def update_unmatched_citation(
    sender, instance: Citation, created: bool, **kwargs
):
    """Updates the status of matching UnmatchedCitation and UnmatchedCitationFromRECAPDocument rows to FOUND."""
    if not created:
        return
    query = {
        "volume": instance.volume,
        "reporter": instance.reporter,
        "page": instance.page,
    }
    UnmatchedCitation.objects.filter(**query).update(
        status=UnmatchedCitation.FOUND
    )
    UnmatchedCitationFromRECAPDocument.objects.filter(**query).update(
        status=UnmatchedCitationFromRECAPDocument.FOUND
    )


@receiver(
    post_save,
    sender=Court,
    dispatch_uid="handle_court_changes_uid",
)
def update_court_cache(sender, instance: Court, created: bool, **kwargs):
    """Invalidates the cached court list to ensure data consistency when a Court instance is created or updated."""
    cache.delete(get_cache_key_for_court_list())


@receiver(
    post_save,
    sender=Court,
    dispatch_uid="handle_new_court_needs_courthouse",
)
def warn_new_court_needs_courthouse(
    sender, instance: Court, created: bool, **kwargs
):
    """A new courthouse should be created alongside a new court.

    Send a warning to Sentry for someone to look at it.
    """
    if TESTING or DEVELOPMENT:
        return

    if created:
        logger.error("Create a courthouse for new court '%s'", instance.id)


@receiver(
    post_save,
    sender=Docket,
    dispatch_uid="handle_docket_number_raw_cleaning",
)
def handle_docket_number_raw_cleaning(
    sender, instance: Docket, created=False, update_fields=None, **kwargs
):
    """Clean a saved non-RECAP docket's raw docket number when it is new or changed.

    Only runs when docket number cleaning is enabled, and skips saves whose
    ``update_fields`` don't include ``docket_number_raw``.
    """
    if not settings.DOCKET_NUMBER_CLEANING_ENABLED:
        # Only perform cleaning if enabled
        return

    if instance.source == Docket.RECAP:
        return

    # handle explicit updates. Otherwise, `clean_docket_number_raw_and_update_redis_cache`
    # below will create infinite recursion
    if update_fields and "docket_number_raw" not in update_fields:
        return

    if created or instance.docket_number_raw_tracker.changed():
        clean_docket_number_raw_and_update_redis_cache(instance)


@receiver(post_delete)
def cleanup_document_storage[M: Model](
    sender: type[M],
    instance: M,
    origin: M | QuerySet[M],
    **kwargs,
):
    """Deletes files stored in S3 after a state document is deleted.

    Django does not delete associated files when a row is deleted so without
    this a docket entry's attachments would linger in storage with nothing
    pointing to them. This is a post-delete signal which schedules files to be
    deleted once the current transaction is commited since otherwise if a file
    deletion failed it would raise and cancel the whole transaction.
    """
    if not isinstance(instance, AbstractStateDocument):
        return

    files = [f for f in (instance.filepath_local, instance.thumbnail) if f]

    def delete_files() -> None:
        for f in files:
            try:
                f.delete(save=False)
            except Exception:
                logger.exception(
                    "Failed to delete %s for %r", f.name, instance
                )

    transaction.on_commit(delete_files, robust=True)
