BEGIN;
--
-- Remove field citation_count from opinionclusterevent
--
ALTER TABLE "search_opinionclusterevent" DROP COLUMN "citation_count" CASCADE;
COMMIT;
