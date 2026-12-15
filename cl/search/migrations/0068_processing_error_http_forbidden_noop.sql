DEBUG 2026-12-15 12:38:01,729 (/opt/venv/lib/python3.15/site-packages/django/db/backends/utils.py debug_sql): "(0.001) SELECT oid, typarray FROM pg_type WHERE typname = 'hstore'; args=('hstore',); alias=default"
DEBUG 2026-12-15 12:38:01,729 (/opt/venv/lib/python3.15/site-packages/django/db/backends/utils.py debug_sql): "(0.000) SELECT oid, typarray FROM pg_type WHERE typname = 'citext'; args=('citext',); alias=default"
DEBUG 2026-12-15 12:38:01,738 (/opt/venv/lib/python3.15/site-packages/django/db/backends/utils.py debug_sql): "(0.009) 
            SELECT
                c.relname,
                CASE
                    WHEN c.relispartition THEN 'p'
                    WHEN c.relkind IN ('m', 'v') THEN 'v'
                    ELSE 't'
                END,
                obj_description(c.oid, 'pg_class')
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('f', 'm', 'p', 'r', 'v')
                AND n.nspname NOT IN ('pg_catalog', 'pg_toast')
                AND pg_catalog.pg_table_is_visible(c.oid)
        ; args=None; alias=default"
DEBUG 2026-12-15 12:38:01,740 (/opt/venv/lib/python3.15/site-packages/django/db/backends/utils.py debug_sql): "(0.000) SELECT "django_migrations"."id", "django_migrations"."app", "django_migrations"."name", "django_migrations"."applied" FROM "django_migrations"; args=(); alias=default"
DEBUG 2026-12-15 12:38:01,745 (/opt/venv/lib/python3.15/site-packages/django/db/backends/utils.py debug_transaction): "(0.000) BEGIN; args=None; alias=default"
DEBUG 2026-12-15 12:38:02,097 (/opt/venv/lib/python3.15/site-packages/django/db/backends/utils.py debug_transaction): "(0.000) COMMIT; args=None; alias=default"
BEGIN;
--
-- Alter field processing_error on californiadocument
--
-- (no-op)
--
-- Alter field processing_error on californiadocumentevent
--
-- (no-op)
--
-- Alter field processing_error on floridadocument
--
-- (no-op)
--
-- Alter field processing_error on floridadocumentevent
--
-- (no-op)
--
-- Alter field processing_error on nycoadocument
--
-- (no-op)
--
-- Alter field processing_error on nycoadocumentevent
--
-- (no-op)
--
-- Alter field processing_error on texasdocument
--
-- (no-op)
--
-- Alter field processing_error on texasdocumentevent
--
-- (no-op)
COMMIT;
