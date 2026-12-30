BEGIN;
--
-- Alter field link_uuid on floridadocument
--
ALTER TABLE "search_floridadocument" ALTER COLUMN "link_uuid" DROP NOT NULL;
--
-- Alter field url on floridadocument
--
-- (no-op)
--
-- Alter field link_uuid on floridadocumentevent
--
ALTER TABLE "search_floridadocumentevent" ALTER COLUMN "link_uuid" DROP NOT NULL;
--
-- Alter field url on floridadocumentevent
--
-- (no-op)
COMMIT;
