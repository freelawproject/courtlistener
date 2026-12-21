BEGIN;
--
-- Raw SQL operation
--
SET LOCAL lock_timeout = '5s';
--
-- Add field case_name to unmatchedcitation
--
ALTER TABLE "citations_unmatchedcitation" ADD COLUMN "case_name" text DEFAULT '' NOT NULL;
--
-- Add field docket_number to unmatchedcitation
--
ALTER TABLE "citations_unmatchedcitation" ADD COLUMN "docket_number" text DEFAULT '' NOT NULL;
COMMIT;
