--
-- Concurrently create index search_scotus_sequence_number_idx on field(s) sequence_number of model scotusdocketentry
--
CREATE INDEX CONCURRENTLY "search_scotus_sequence_number_idx" ON "search_scotusdocketentry" ("sequence_number");
