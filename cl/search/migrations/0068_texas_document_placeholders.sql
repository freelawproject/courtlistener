BEGIN;
--
-- Alter field media_id on texasdocument
--
ALTER TABLE "search_texasdocument" ALTER COLUMN "media_id" DROP NOT NULL;
--
-- Alter field media_version_id on texasdocument
--
ALTER TABLE "search_texasdocument" ALTER COLUMN "media_version_id" DROP NOT NULL;
--
-- Alter field url on texasdocument
--
-- (no-op)
--
-- Alter field media_id on texasdocumentevent
--
ALTER TABLE "search_texasdocumentevent" ALTER COLUMN "media_id" DROP NOT NULL;
--
-- Alter field media_version_id on texasdocumentevent
--
ALTER TABLE "search_texasdocumentevent" ALTER COLUMN "media_version_id" DROP NOT NULL;
--
-- Alter field url on texasdocumentevent
--
-- (no-op)
COMMIT;
