BEGIN;
--
-- Raw SQL operation
--
SET LOCAL lock_timeout = '5s';
--
-- Add field case_name to unmatchedcitation
--
ALTER TABLE "citations_unmatchedcitation" ADD COLUMN "case_name" text NULL;
--
-- Add field docket_number to unmatchedcitation
--
ALTER TABLE "citations_unmatchedcitation" ADD COLUMN "docket_number" text NULL;
COMMIT;
