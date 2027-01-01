#!/bin/bash
set -e

echo "Installing utilities"

# Make sure the sudo package is installed
apt-get update && apt-get install -y sudo

# Set up Sentry
curl -sL https://sentry.io/get-cli/ | bash
eval "$(sentry-cli bash-hook)"

# Set up AWS tools and gnupg (needed for apt-key add, below)
apt install -y awscli gnupg

# Install latest version of pg_dump (else we get an error about version mismatch
install -d /etc/apt/keyrings

curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
  | gpg --dearmor \
  -o /etc/apt/keyrings/postgresql.gpg

# Load the system codename
source /etc/os-release
CODENAME="$VERSION_CODENAME"

echo "deb [signed-by=/etc/apt/keyrings/postgresql.gpg] http://apt.postgresql.org/pub/repos/apt ${CODENAME}-pgdg main" \
  > /etc/apt/sources.list.d/pgdg.list

apt-get update
apt-get install -y postgresql-client

# We only need to set PGPASSWORD once
export PGPASSWORD=$DB_PASSWORD

# search_court
court_fields='(
	       id, pacer_court_id, pacer_has_rss_feed, pacer_rss_entry_types, date_last_pacer_contact,
	       fjc_court_id, date_modified, in_use, has_opinion_scraper,
	       has_oral_argument_scraper, position, citation_string, short_name, full_name,
	       url, start_date, end_date, jurisdiction, notes, parent_court_id
	       )'
court_csv_filename="courts-$(date -I).csv"

# search_courthouse
courthouse_fields='(id, court_seat, building_name, address1, address2, city, county,
state, zip_code, country_code, court_id)'
courthouse_csv_filename="courthouses-$(date -I).csv"

# Through table for courts m2m field: appeals_to
# search_court_appeals_to
court_appeals_to_fields='(id, from_court_id, to_court_id)'
court_appeals_to_csv_filename="court-appeals-to-$(date -I).csv"

# search_docket
docket_fields='(id, date_created, date_modified, source, appeal_from_str,
	       assigned_to_str, referred_to_str, panel_str, date_last_index, date_cert_granted,
	       date_cert_denied, date_argued, date_reargued,
	       date_reargument_denied, date_filed, date_terminated,
	       date_last_filing, case_name_short, case_name, case_name_full, slug,
	       docket_number, docket_number_core, pacer_case_id, cause,
	       nature_of_suit, jury_demand, jurisdiction_type,
	       appellate_fee_status, appellate_case_type_information, mdl_status,
	       filepath_local, filepath_ia, filepath_ia_json, ia_upload_failure_count, ia_needs_upload,
	       ia_date_first_change, view_count, date_blocked, blocked, appeal_from_id, assigned_to_id,
	       court_id, idb_data_id, originating_court_information_id, referred_to_id,
	       federal_dn_case_type, federal_dn_office_code, federal_dn_judge_initials_assigned,
	       federal_dn_judge_initials_referred, federal_defendant_number, parent_docket_id,
           docket_number_raw, docket_number_source
	       )'
dockets_csv_filename="dockets-$(date -I).csv"

# search_originatingcourtinformation
originatingcourtinformation_fields='(
	       id, date_created, date_modified, docket_number, assigned_to_str,
	       ordering_judge_str, court_reporter, date_disposed, date_filed, date_judgment,
	       date_judgment_eod, date_filed_noa, date_received_coa, assigned_to_id,
	       ordering_judge_id, docket_number_raw
	       )'
originatingcourtinformation_csv_filename="originating-court-information-$(date -I).csv"

# recap_fjcintegrateddatabase
fjcintegrateddatabase_fields='(
	       id, date_created, date_modified, dataset_source, office,
	       docket_number, origin, date_filed, jurisdiction, nature_of_suit,
	       title, section, subsection, diversity_of_residence, class_action,
	       monetary_demand, county_of_residence, arbitration_at_filing,
	       arbitration_at_termination, multidistrict_litigation_docket_number,
	       plaintiff, defendant, date_transfer, transfer_office,
	       transfer_docket_number, transfer_origin, date_terminated,
	       termination_class_action_status, procedural_progress, disposition,
	       nature_of_judgement, amount_received, judgment, pro_se,
	       year_of_tape, nature_of_offense, version, circuit_id, district_id
	   )'
fjcintegrateddatabase_csv_filename="fjc-integrated-database-$(date -I).csv"

# search_opinioncluster
opinioncluster_fields='(
       id, date_created, date_modified, judges, date_filed,
       date_filed_is_approximate, slug, case_name_short, case_name,
       case_name_full, scdb_id, scdb_decision_direction, scdb_votes_majority,
       scdb_votes_minority, source, procedural_history, attorneys,
       nature_of_suit, posture, syllabus, headnotes, summary, disposition,
       history, other_dates, cross_reference, correction, citation_count,
       precedential_status, date_blocked, blocked, filepath_json_harvard,
	       filepath_pdf_harvard, filepath_xml_scan, docket_id, arguments,
	       headmatter
   )'
opinioncluster_csv_filename="opinion-clusters-$(date -I).csv"

# search_clusterredirection
clusterredirection_fields='(
       id, date_created, deleted_cluster_id, cluster_id, reason
   )'
clusterredirection_csv_filename="cluster-redirections-$(date -I).csv"

search_opinion_joined_by_fields='(
			id, opinion_id, person_id
)'
search_opinion_joined_by_csv_filename="search_opinion_joined_by-$(date -I).csv"


# search_opinion
opinion_fields='(
	       id, date_created, date_modified, author_str, per_curiam, joined_by_str,
	       type, sha1, page_count, download_url, local_path, plain_text, html,
	       html_lawbox, html_columbia, html_anon_2020, xml_harvard, xml_scan,
	       html_with_citations, extracted_by_ocr, author_id, cluster_id,
	       ordering_key, main_version_id
	   )'
opinions_csv_filename="opinions-$(date -I).csv"

# search_opinioncontent
opinioncontent_fields='(
	       id, date_created, date_modified, content, source, extraction_type,
	       is_main_version, sha1, page_count, download_url, local_path,
	       opinion_id
	   )'
opinioncontent_csv_filename="opinion-contents-$(date -I).csv"

# search_opinionscited
opinionscited_fields='(
	       id, depth, cited_opinion_id, citing_opinion_id
	   )'
opinionscited_csv_filename="citation-map-$(date -I).csv"

# search_citation
citation_fields='(
	       id, volume, reporter, page, type, cluster_id, date_created,
           date_modified
	   )'
citations_csv_filename="citations-$(date -I).csv"

# search_parenthetical
parentheticals_fields='(
	       id, text, score, described_opinion_id, describing_opinion_id, group_id
	   )'
parentheticals_csv_filename="parentheticals-$(date -I).csv"

# search_parentheticalgroup
parentheticalgroups_fields='(
	       id, score, size, opinion_id, representative_id
	   )'
parentheticalgroups_csv_filename="parenthetical-groups-$(date -I).csv"

# audio_audio
oralarguments_fields='(
	       id, date_created, date_modified, source, case_name_short,
	       case_name, case_name_full, judges, sha1, download_url, local_path_mp3,
	       local_path_original_file, filepath_ia, ia_upload_failure_count, duration,
	       processing_complete, date_blocked, blocked, stt_status, stt_transcript,
	       stt_source, docket_id
	   )'
oralarguments_csv_filename="oral-arguments-$(date -I).csv"

# people_db_person
people_db_person_fields='(
	       id, date_created, date_modified, date_completed, fjc_id, slug, name_first,
	       name_middle, name_last, name_suffix, date_dob, date_granularity_dob,
	       date_dod, date_granularity_dod, dob_city, dob_state, dob_country,
	       dod_city, dod_state, dod_country, gender, religion, ftm_total_received,
	       ftm_eid, has_photo, is_alias_of_id
	   )'
people_db_person_csv_filename="people-db-people-$(date -I).csv"

# people_db_school
people_db_school_fields='(
	       id, date_created, date_modified, name, ein, is_alias_of_id
	   )'
people_db_school_csv_filename="people-db-schools-$(date -I).csv"

# people_db_position
people_db_position_fields='(
	       id, date_created, date_modified, position_type, job_title,
	       sector, organization_name, location_city, location_state,
	       date_nominated, date_elected, date_recess_appointment,
	       date_referred_to_judicial_committee, date_judicial_committee_action,
	       judicial_committee_action, date_hearing, date_confirmation, date_start,
	       date_granularity_start, date_termination, termination_reason,
	       date_granularity_termination, date_retirement, nomination_process, vote_type,
	       voice_vote, votes_yes, votes_no, votes_yes_percent, votes_no_percent, how_selected,
	       has_inferred_values, appointer_id, court_id, person_id, predecessor_id, school_id,
	       supervisor_id
	   )'
people_db_position_csv_filename="people-db-positions-$(date -I).csv"

# people_db_retentionevent
people_db_retentionevent_fields='(
	       id, date_created, date_modified, retention_type, date_retention,
	       votes_yes, votes_no, votes_yes_percent, votes_no_percent, unopposed,
	       won, position_id
	   )'
people_db_retentionevent_csv_filename="people-db-retention-events-$(date -I).csv"

# people_db_education
people_db_education_fields='(
	       id, date_created, date_modified, degree_level, degree_detail,
	       degree_year, person_id, school_id
	   )'
people_db_education_csv_filename="people-db-educations-$(date -I).csv"

# people_db_politicalaffiliation
politicalaffiliation_fields='(
	       id, date_created, date_modified, political_party, source,
	       date_start, date_granularity_start, date_end,
	       date_granularity_end, person_id
	   )'
politicalaffiliation_csv_filename="people-db-political-affiliations-$(date -I).csv"

# people_db_race
people_db_race_fields='(id, race)'
people_db_race_csv_filename="people_db_race-$(date -I).csv"

# people_db_person_race
people_db_person_race_fields='(
	       id, person_id, race_id
	   )'
people_db_person_race_csv_filename="people-db-races-$(date -I).csv"


search_opinioncluster_panel_fields='(
	       id, opinioncluster_id, person_id
	   )'
search_opinioncluster_panel_csv_filename="search_opinioncluster_panel-$(date -I).csv"


search_opinioncluster_non_participating_judges_fields='(
	       id, opinioncluster_id, person_id
	   )'
search_opinioncluster_non_participating_judges_csv_filename="search_opinioncluster_non_participating_judges-$(date -I).csv"

# disclosures_financialdisclosure
financialdisclosure_fields='(
	       id, date_created, date_modified, year, download_filepath, filepath, thumbnail,
	       thumbnail_status, page_count, sha1, report_type, is_amended, addendum_content_raw,
	       addendum_redacted, has_been_extracted, person_id
	   )'
financialdisclosure_csv_filename="financial-disclosures-$(date -I).csv"

# disclosures_investment
investment_fields='(
	       id, date_created, date_modified, page_number, description, redacted,
	       income_during_reporting_period_code, income_during_reporting_period_type,
	       gross_value_code, gross_value_method,
	       transaction_during_reporting_period, transaction_date_raw,
	       transaction_date, transaction_value_code, transaction_gain_code,
	       transaction_partner, has_inferred_values, financial_disclosure_id
	   )'
investment_csv_filename="financial-disclosure-investments-$(date -I).csv"

# disclosures_position
disclosures_position_fields='(
	       id, date_created, date_modified, position, organization_name,
	       redacted, financial_disclosure_id
	   )'
disclosures_position_csv_filename="financial-disclosures-positions-$(date -I).csv"

# disclosures_agreement
disclosures_agreement_fields='(
	       id, date_created, date_modified, date_raw, parties_and_terms,
	       redacted, financial_disclosure_id
	   )'
disclosures_agreement_csv_filename="financial-disclosures-agreements-$(date -I).csv"

# disclosures_noninvestmentincome
noninvestmentincome_fields='(
	       id, date_created, date_modified, date_raw, source_type,
	       income_amount, redacted, financial_disclosure_id
	   )'
noninvestmentincome_csv_filename="financial-disclosures-non-investment-income-$(date -I).csv"

# disclosures_spouseincome
spouseincome_fields='(
	       id, date_created, date_modified, source_type, date_raw, redacted,
	       financial_disclosure_id
	   )'
spouseincome_csv_filename="financial-disclosures-spousal-income-$(date -I).csv"

# disclosures_reimbursement
disclosures_reimbursement_fields='(
	       id, date_created, date_modified, source, date_raw, location,
	       purpose, items_paid_or_provided, redacted, financial_disclosure_id
	   )'
disclosures_reimbursement_csv_filename="financial-disclosures-reimbursements-$(date -I).csv"

# disclosures_gift
disclosures_gift_fields='(
	       id, date_created, date_modified, source, description, value,
	       redacted, financial_disclosure_id
	   )'
disclosures_gift_csv_filename="financial-disclosures-gifts-$(date -I).csv"

# disclosures_debt
disclosures_debt_fields='(
	       id, date_created, date_modified, creditor_name, description,
	       value_code, redacted, financial_disclosure_id
	   )'
disclosures_debt_csv_filename="financial-disclosures-debts-$(date -I).csv"

# citations_unmatchedcitation
unmatchedcitations_fields='(
	       id, volume, reporter, page, type, status, citation_string,
	       court_id, year, citing_opinion_id, case_name, docket_number
	   )'
unmatchedcitations_csv_filename="unmatched-citations-$(date -I).csv"

# If you add or remove a table, you need to update this number
NUM_TABLES=36

# Every new table added to bulk script should be added as an associative array
# This ordering is important. Tables with foreign key constraints must be loaded in order.
declare -a t_1=("people_db_person" "$people_db_person_fields" "$people_db_person_csv_filename")
declare -a t_2=("people_db_race" "$people_db_race_fields" "$people_db_race_csv_filename")
declare -a t_3=("people_db_school" "$people_db_school_fields" "$people_db_school_csv_filename")
declare -a t_4=("search_court" "$court_fields" "$court_csv_filename")
declare -a t_5=("people_db_position" "$people_db_position_fields" "$people_db_position_csv_filename")
declare -a t_6=("recap_fjcintegrateddatabase" "$fjcintegrateddatabase_fields" "$fjcintegrateddatabase_csv_filename")
declare -a t_7=("search_originatingcourtinformation" "$originatingcourtinformation_fields" "$originatingcourtinformation_csv_filename")

declare -a t_8=("search_docket" "$docket_fields" "$dockets_csv_filename")
declare -a t_9=("search_opinioncluster" "$opinioncluster_fields" "$opinioncluster_csv_filename")
declare -a t_10=("search_opinioncluster_panel" "$search_opinioncluster_panel_fields" "$search_opinioncluster_panel_csv_filename")
declare -a t_11=("search_opinioncluster_non_participating_judges" "$search_opinioncluster_non_participating_judges_fields" "$search_opinioncluster_non_participating_judges_csv_filename")

declare -a t_12=("search_opinion" "$opinion_fields" "$opinions_csv_filename")
declare -a t_13=("search_opinion_joined_by" "$search_opinion_joined_by_fields" "$search_opinion_joined_by_csv_filename")
declare -a t_14=("search_courthouse" "$courthouse_fields" "$courthouse_csv_filename")
declare -a t_15=("search_court_appeals_to" "$court_appeals_to_fields" "$court_appeals_to_csv_filename")
declare -a t_16=("search_opinionscited" "$opinionscited_fields" "$opinionscited_csv_filename")
declare -a t_17=("search_citation" "$citation_fields" "$citations_csv_filename")
declare -a t_18=("search_parenthetical" "$parentheticals_fields" "$parentheticals_csv_filename")
declare -a t_19=("audio_audio" "$oralarguments_fields" "$oralarguments_csv_filename")
declare -a t_20=("people_db_retentionevent" "$people_db_retentionevent_fields" "$people_db_retentionevent_csv_filename")
declare -a t_21=("people_db_education" "$people_db_education_fields" "$people_db_education_csv_filename")
declare -a t_22=("people_db_politicalaffiliation" "$politicalaffiliation_fields" "$politicalaffiliation_csv_filename")
declare -a t_23=("people_db_person_race" "$people_db_person_race_fields" "$people_db_person_race_csv_filename")

declare -a t_24=("disclosures_financialdisclosure" "$financialdisclosure_fields" "$financialdisclosure_csv_filename")
declare -a t_25=("disclosures_investment" "$investment_fields" "$investment_csv_filename")
declare -a t_26=("disclosures_position" "$disclosures_position_fields" "$disclosures_position_csv_filename")
declare -a t_27=("disclosures_agreement" "$disclosures_agreement_fields" "$disclosures_agreement_csv_filename")
declare -a t_28=("disclosures_noninvestmentincome" "$noninvestmentincome_fields" "$noninvestmentincome_csv_filename")
declare -a t_29=("disclosures_spouseincome" "$spouseincome_fields" "$spouseincome_csv_filename")
declare -a t_30=("disclosures_reimbursement" "$disclosures_reimbursement_fields" "$disclosures_reimbursement_csv_filename")
declare -a t_31=("disclosures_gift" "$disclosures_gift_fields" "$disclosures_gift_csv_filename")
declare -a t_32=("disclosures_debt" "$disclosures_debt_fields" "$disclosures_debt_csv_filename")

declare -a t_33=("citations_unmatchedcitation" "$unmatchedcitations_fields" "$unmatchedcitations_csv_filename")
declare -a t_34=("search_clusterredirection" "$clusterredirection_fields" "$clusterredirection_csv_filename")

# After search_opinion (t_12), which its opinion_id references
declare -a t_35=("search_opinioncontent" "$opinioncontent_fields" "$opinioncontent_csv_filename")

# Exported and loaded together with search_parenthetical (t_18), see
# stream_parentheticals_to_s3 and the load loop below
declare -a t_36=("search_parentheticalgroup" "$parentheticalgroups_fields" "$parentheticalgroups_csv_filename")

# Create a new array with the data of each associative array
declare -a listOfLists
for (( i=1; i<=$NUM_TABLES; i++ )); do
    declare -n table_array="t_$i"
    listOfLists+=("(${table_array[*]@Q})")
done

# search_parenthetical.group_id and search_parentheticalgroup.representative_id
# reference each other, and citation processing deletes and recreates groups
# while the export runs. Exported in separate psql sessions, the two files come
# from different moments, and the load fails on rows that point at a group or
# a parenthetical the other file does not have. So both are exported inside one
# REPEATABLE READ transaction, where every statement sees the same snapshot.
# psql's \copy ... TO PROGRAM runs the program on this client, so the data
# still streams to S3 the same way as the loop below.
stream_parentheticals_to_s3() {
	# \copy must fit on one line, so flatten the multi-line field lists
	local group_fields="${parentheticalgroups_fields//[$'\n\t']/ }"
	local parenthetical_fields="${parentheticals_fields//[$'\n\t']/ }"
	echo "Streaming search_parentheticalgroup and search_parenthetical to S3 from one snapshot"
	psql \
		--no-psqlrc \
		--set ON_ERROR_STOP=1 \
		--quiet \
		--host "$DB_HOST" \
		--username "$DB_USER" \
		--dbname courtlistener <<- EOF
	set statement_timeout to 0;
	BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
	\copy search_parentheticalgroup $group_fields TO PROGRAM 'bzip2 | aws s3 cp - s3://com-courtlistener-storage/bulk-data/$parentheticalgroups_csv_filename.bz2 --acl public-read' WITH (FORMAT csv, ENCODING utf8, HEADER, ESCAPE '\', FORCE_QUOTE *)
	\copy search_parenthetical $parenthetical_fields TO PROGRAM 'bzip2 | aws s3 cp - s3://com-courtlistener-storage/bulk-data/$parentheticals_csv_filename.bz2 --acl public-read' WITH (FORMAT csv, ENCODING utf8, HEADER, ESCAPE '\', FORCE_QUOTE *)
	COMMIT;
	EOF
}

# Stream to S3
for group in "${listOfLists[@]}"; do
declare -a lst="$group"
# Exported together with search_parenthetical, see stream_parentheticals_to_s3
if [[ "${lst[0]}" == "search_parentheticalgroup" ]]; then
	continue
fi
if [[ "${lst[0]}" == "search_parenthetical" ]]; then
	stream_parentheticals_to_s3
	continue
fi
echo "Streaming ${lst[0]} to S3"
psql \
	--command \
	  "set statement_timeout to 0;
	   COPY ${lst[0]} ${lst[1]} TO STDOUT WITH (FORMAT csv, ENCODING utf8, HEADER, ESCAPE '\\', FORCE_QUOTE *)" \
	--quiet \
	--host "$DB_HOST" \
	--username "$DB_USER" \
	--dbname courtlistener | \
	bzip2 | \
	aws s3 cp - s3://com-courtlistener-storage/bulk-data/"${lst[2]}".bz2 --acl public-read
done

echo "Exporting schema to S3"
schema_filename="schema-$(date -I).sql"
pg_dump \
    --host "$DB_HOST" \
    --username "$DB_USER" \
    --create \
    --schema-only \
    --table 'search_*' \
    --table 'people_db_*' \
    --table 'audio_*' \
	--table 'recap_*' \
	--table 'disclosures_*' \
	--table 'citations_unmatchedcitation' \
    --no-privileges \
    --no-publications \
    --no-subscriptions courtlistener | \
	aws s3 cp - s3://com-courtlistener-storage/bulk-data/"$schema_filename" --acl public-read

echo "Generating and streaming load bulk data script to S3"
BULK_SCRIPT_FILENAME="load-bulk-data-$(date -I).sh"
# Create a temp file to store the script
OUT="$(mktemp /tmp/temp_load_bulk_load_data.XXXXXXXXXX)" || { echo "Failed to create temp file"; exit 1; }
# Start creating the script to load bulk data
cat > "$OUT" <<- EOF
#!/bin/bash
set -e
# You must place all uncompressed bulk files in the same directory and set
# environment variable BULK_DIR, BULK_DB_HOST, BULK_DB_USER, BULK_DB_PASSWORD
# NOTES:
# 1. If you have your postgresql instance on a docker service, you need to mount
# the directory where the bulk files are, otherwise you will get this error:
# ERROR:  could not open file No such file or directory
# 2. You may need to grant execute permissions to this file

if [[ -z \${BULK_DIR} ]];
then
echo "Variable having name 'BULK_DIR' is not set. BULK_DIR is where all the unzipped files are."
exit
fi

if [[ -z \${BULK_DB_HOST} ]];
then
echo "Variable having name 'BULK_DB_HOST' is not set."
exit
fi

if [[ -z \${BULK_DB_USER} ]];
then
echo "Variable having name 'BULK_DB_USER' is not set."
exit
fi

if [[ -z \${BULK_DB_PASSWORD} ]];
then
echo "Variable having name 'BULK_DB_PASSWORD' is not set."
exit
fi

# Default from schema is 'courtlistener'
export BULK_DB_NAME=courtlistener
export PGPASSWORD=\$BULK_DB_PASSWORD

# The foreign keys are dropped while loading, and their definitions are kept in
# this file until they are re-added. If the file is still here, an earlier load
# failed in between. Running again on that database would save an incomplete
# set of definitions over it, so stop before touching anything.
FK_FILE="\$PWD/courtlistener-foreign-keys-$(date -I).sql"
if [[ -e "\$FK_FILE" ]];
then
echo "\$FK_FILE already exists, so an earlier load failed while the foreign keys were dropped. This script must start from a fresh database: recreate the database, delete that file and run this script again." >&2
exit 1
fi

echo "Loading schema to database: $schema_filename"
psql --no-psqlrc -f "\$BULK_DIR"/$schema_filename --host "\$BULK_DB_HOST" --username "\$BULK_DB_USER" --dbname "\$BULK_DB_NAME"

# filepath_pdf_scan is not exported since it points to private files, but its
# column is NOT NULL without a default, so loading the clusters would fail
psql --no-psqlrc --command "ALTER TABLE public.search_opinioncluster ALTER COLUMN filepath_pdf_scan SET DEFAULT ''" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME"

# The tables are exported one at a time, not from a single snapshot, so a few
# rows can reference rows that were created after the referenced table was
# exported. With the foreign keys in place, one such row rolls back the load of
# its whole table. So the foreign keys are dropped while loading, and re-added
# at the end of this script.
ADD_FOREIGN_KEYS=\$(psql --no-psqlrc --tuples-only --no-align --command "SELECT format('ALTER TABLE %s ADD CONSTRAINT %I %s NOT VALID;', conrelid::regclass, conname, pg_get_constraintdef(oid)) FROM pg_constraint WHERE contype = 'f' AND connamespace = 'public'::regnamespace" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME")
DROP_FOREIGN_KEYS=\$(psql --no-psqlrc --tuples-only --no-align --command "SELECT format('ALTER TABLE %s DROP CONSTRAINT %I;', conrelid::regclass, conname) FROM pg_constraint WHERE contype = 'f' AND connamespace = 'public'::regnamespace" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME")
# Keep the ADD statements on disk before dropping anything. If a later step
# fails, the foreign keys stay dropped, and this file is how to restore them.
echo "\$ADD_FOREIGN_KEYS" > "\$FK_FILE"
echo "Saved the foreign key definitions to \$FK_FILE"
trap 'status=\$?; if [[ \$status -ne 0 ]]; then echo "The load failed while the foreign keys were dropped. Their definitions are in \$FK_FILE. Restart from a fresh database, or re-add them with: psql --no-psqlrc -f \$FK_FILE (plus your --host, --username and --dbname)" >&2; fi' EXIT
echo "Dropping foreign keys while loading"
psql --no-psqlrc --command "\$DROP_FOREIGN_KEYS" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME"

EOF

# Start adding the code to the script to load the tables
for group in "${listOfLists[@]}"; do
declare -a lst="$group"
# search_parenthetical.group_id and search_parentheticalgroup.representative_id
# reference each other. Both FKs are DEFERRABLE INITIALLY DEFERRED, so they are
# only checked at commit: loaded in separate transactions, whichever table is
# loaded first fails. Load both in one transaction, after search_opinion.
if [[ "${lst[0]}" == "search_parentheticalgroup" ]]; then
	continue
fi
if [[ "${lst[0]}" == "search_parenthetical" ]]; then
cat >> "$OUT" <<- EOF
echo "Loading $parentheticalgroups_csv_filename and ${lst[2]} to database"
psql --no-psqlrc --single-transaction --set ON_ERROR_STOP=1 \
--command \
"\COPY public.search_parentheticalgroup $parentheticalgroups_fields FROM '\$BULK_DIR/$parentheticalgroups_csv_filename' WITH (FORMAT csv, ENCODING utf8, ESCAPE '\\', HEADER)" \
--command \
"\COPY public.${lst[0]} ${lst[1]} FROM '\$BULK_DIR/${lst[2]}' WITH (FORMAT csv, ENCODING utf8, ESCAPE '\\', HEADER)" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME"

EOF
continue
fi
cat >> "$OUT" <<- EOF
echo "Loading ${lst[2]} to database"
psql --no-psqlrc --command \
"\COPY public.${lst[0]} ${lst[1]} FROM '\$BULK_DIR/${lst[2]}' WITH (FORMAT csv, ENCODING utf8, ESCAPE '\\', HEADER)" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME"

EOF
done

# Re-add the foreign keys dropped before loading, then validate them one by one.
# A foreign key with rows whose referenced row is missing from the bulk files is
# reported and left NOT VALID: PostgreSQL still enforces it for new rows, but
# not for the rows already loaded. No loaded row is changed or deleted.
cat >> "$OUT" <<- EOF
echo "Re-adding foreign keys"
psql --no-psqlrc --command "\$ADD_FOREIGN_KEYS" \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME"

# The foreign keys are back (NOT VALID), so the restore hint and the saved
# definitions are no longer needed
trap - EXIT
rm -f "\$FK_FILE"

echo "Validating foreign keys"
psql --no-psqlrc --set ON_ERROR_STOP=1 \
--host "\$BULK_DB_HOST" \
--username "\$BULK_DB_USER" \
--dbname "\$BULK_DB_NAME" <<'SQL'
DO \$\$
DECLARE
    fk record;
    orphans bigint;
    samples text;
BEGIN
    FOR fk IN
        SELECT c.conrelid::regclass AS tbl, c.conname, c.confrelid::regclass AS ref,
               a.attname AS col, r.attname AS ref_col,
               (SELECT p.attname FROM pg_index i
                JOIN pg_attribute p ON p.attrelid = i.indrelid AND p.attnum = i.indkey[0]
                WHERE i.indrelid = c.conrelid AND i.indisprimary AND i.indnatts = 1) AS pk
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        JOIN pg_attribute r ON r.attrelid = c.confrelid AND r.attnum = c.confkey[1]
        WHERE c.contype = 'f' AND NOT c.convalidated
          AND c.connamespace = 'public'::regnamespace
        ORDER BY c.conrelid::regclass::text, c.conname
    LOOP
        BEGIN
            EXECUTE format('ALTER TABLE %s VALIDATE CONSTRAINT %I', fk.tbl, fk.conname);
        EXCEPTION WHEN foreign_key_violation THEN
            -- The samples are the lowest missing keys: the first rows created
            -- after the referenced table was exported, which date that export
            EXECUTE format(
                'WITH o AS (SELECT t.%I AS row_id, t.%I AS missing FROM %s t'
                ' WHERE t.%I IS NOT NULL'
                ' AND NOT EXISTS (SELECT 1 FROM %s r WHERE r.%I = t.%I))'
                ' SELECT count(*), (SELECT string_agg(row_id || '' -> '' || missing, '', '' ORDER BY missing, row_id)'
                ' FROM (SELECT * FROM o ORDER BY missing, row_id LIMIT 5) s) FROM o',
                coalesce(fk.pk, fk.col), fk.col, fk.tbl, fk.col, fk.ref, fk.ref_col, fk.col
            ) INTO orphans, samples;
            RAISE WARNING '% rows of % have a % that is not in %, so % is left NOT VALID. Lowest missing keys (row % -> missing %): %',
                orphans, fk.tbl, fk.col, fk.ref, fk.conname, coalesce(fk.pk, fk.col), fk.col, samples;
        END;
        -- One transaction per constraint, so an error other than a violation
        -- (a timeout, a cancel) keeps the validations that already passed
        COMMIT;
    END LOOP;
END
\$\$;
SQL

EOF

# Upload generated file to S3
aws s3 cp "$OUT" s3://com-courtlistener-storage/bulk-data/"$BULK_SCRIPT_FILENAME" --acl public-read

# Remove the temp file when script ends to execute
trap "rm -f $OUT" EXIT

echo "Done."
