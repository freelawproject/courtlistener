BEGIN;
--
-- Alter field link_uuid on floridadocument
--
ALTER TABLE "search_floridadocument" ALTER COLUMN "link_uuid" DROP NOT NULL;
--
-- Alter field url on floridadocument
--
-- (no-op)
COMMIT;
