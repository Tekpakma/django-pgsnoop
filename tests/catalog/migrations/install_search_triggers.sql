CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_guard_0" BEFORE INSERT OR UPDATE OR DELETE ON "catalog_article" FOR EACH STATEMENT EXECUTE FUNCTION "pgsnoop_lock_relations"();

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_guard_1" BEFORE INSERT OR UPDATE OR DELETE ON "catalog_country" FOR EACH STATEMENT EXECUTE FUNCTION "pgsnoop_lock_relations"();

CREATE OR REPLACE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_insert_0"() RETURNS trigger
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN

INSERT INTO "pgsnoop_outboxevent" AS queued
    (content_type, object_id, revision, attempts, available_at, last_error)
SELECT 'catalog.article', object_id, 1, 0, statement_timestamp(), ''
FROM (SELECT DISTINCT "id"::text FROM new_rows) AS dirty(object_id)
WHERE object_id IS NOT NULL
ORDER BY object_id COLLATE "C"
ON CONFLICT (content_type, object_id) DO UPDATE SET
    revision = queued.revision + 1, attempts = 0,
    available_at = EXCLUDED.available_at, last_error = '';

        RETURN NULL;
    END;
    $pgsnoop$;

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_insert_0" AFTER INSERT ON "catalog_article" REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_insert_0"();

CREATE OR REPLACE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_insert_1"() RETURNS trigger
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN

INSERT INTO "pgsnoop_outboxevent" AS queued
    (content_type, object_id, revision, attempts, available_at, last_error)
SELECT 'catalog.article', object_id, 1, 0, statement_timestamp(), ''
FROM (SELECT DISTINCT root."id"::text FROM "catalog_article" root JOIN new_rows AS changed ON changed."id" = root."country_id") AS dirty(object_id)
WHERE object_id IS NOT NULL
ORDER BY object_id COLLATE "C"
ON CONFLICT (content_type, object_id) DO UPDATE SET
    revision = queued.revision + 1, attempts = 0,
    available_at = EXCLUDED.available_at, last_error = '';

        RETURN NULL;
    END;
    $pgsnoop$;

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_insert_1" AFTER INSERT ON "catalog_country" REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_insert_1"();

CREATE OR REPLACE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_update_0"() RETURNS trigger
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN

INSERT INTO "pgsnoop_outboxevent" AS queued
    (content_type, object_id, revision, attempts, available_at, last_error)
SELECT 'catalog.article', object_id, 1, 0, statement_timestamp(), ''
FROM (SELECT "id"::text FROM old_rows UNION SELECT "id"::text FROM new_rows) AS dirty(object_id)
WHERE object_id IS NOT NULL
ORDER BY object_id COLLATE "C"
ON CONFLICT (content_type, object_id) DO UPDATE SET
    revision = queued.revision + 1, attempts = 0,
    available_at = EXCLUDED.available_at, last_error = '';

        RETURN NULL;
    END;
    $pgsnoop$;

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_update_0" AFTER UPDATE ON "catalog_article" REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_update_0"();

CREATE OR REPLACE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_update_1"() RETURNS trigger
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN

INSERT INTO "pgsnoop_outboxevent" AS queued
    (content_type, object_id, revision, attempts, available_at, last_error)
SELECT 'catalog.article', object_id, 1, 0, statement_timestamp(), ''
FROM (SELECT root."id"::text FROM "catalog_article" root JOIN old_rows AS changed ON changed."id" = root."country_id" UNION SELECT root."id"::text FROM "catalog_article" root JOIN new_rows AS changed ON changed."id" = root."country_id") AS dirty(object_id)
WHERE object_id IS NOT NULL
ORDER BY object_id COLLATE "C"
ON CONFLICT (content_type, object_id) DO UPDATE SET
    revision = queued.revision + 1, attempts = 0,
    available_at = EXCLUDED.available_at, last_error = '';

        RETURN NULL;
    END;
    $pgsnoop$;

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_update_1" AFTER UPDATE ON "catalog_country" REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_update_1"();

CREATE OR REPLACE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_delete_0"() RETURNS trigger
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN

INSERT INTO "pgsnoop_outboxevent" AS queued
    (content_type, object_id, revision, attempts, available_at, last_error)
SELECT 'catalog.article', object_id, 1, 0, statement_timestamp(), ''
FROM (SELECT DISTINCT "id"::text FROM old_rows) AS dirty(object_id)
WHERE object_id IS NOT NULL
ORDER BY object_id COLLATE "C"
ON CONFLICT (content_type, object_id) DO UPDATE SET
    revision = queued.revision + 1, attempts = 0,
    available_at = EXCLUDED.available_at, last_error = '';

        RETURN NULL;
    END;
    $pgsnoop$;

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_delete_0" AFTER DELETE ON "catalog_article" REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_delete_0"();

CREATE OR REPLACE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_delete_1"() RETURNS trigger
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN

INSERT INTO "pgsnoop_outboxevent" AS queued
    (content_type, object_id, revision, attempts, available_at, last_error)
SELECT 'catalog.article', object_id, 1, 0, statement_timestamp(), ''
FROM (SELECT DISTINCT root."id"::text FROM "catalog_article" root JOIN old_rows AS changed ON changed."id" = root."country_id") AS dirty(object_id)
WHERE object_id IS NOT NULL
ORDER BY object_id COLLATE "C"
ON CONFLICT (content_type, object_id) DO UPDATE SET
    revision = queued.revision + 1, attempts = 0,
    available_at = EXCLUDED.available_at, last_error = '';

        RETURN NULL;
    END;
    $pgsnoop$;

CREATE TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_delete_1" AFTER DELETE ON "catalog_country" REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_c0b9c91bb3f9e03fcedb_delete_1"();

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_guard_0" ON "catalog_article" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_guard_1" ON "catalog_country" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_insert_0" ON "catalog_article" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_insert_1" ON "catalog_country" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_update_0" ON "catalog_article" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_update_1" ON "catalog_country" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_delete_0" ON "catalog_article" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

COMMENT ON TRIGGER "pgsn_c0b9c91bb3f9e03fcedb_delete_1" ON "catalog_country" IS 'django-pgsnoop:b713bf53fba4d9d8b5a728f55086f037a7bbd2edc92a4f401a839370b7ad1504';

CREATE OR REPLACE FUNCTION "pgsn_d83d2b5f635f3e10cc61_sync"(p_ids text[]) RETURNS void
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    DELETE FROM "pgsnoop_searchdocument" indexed
    WHERE indexed.content_type = 'catalog.contract' AND indexed.object_id = ANY (p_ids)
      AND NOT EXISTS (
        SELECT FROM "catalog_contract" root WHERE root."id" = indexed.object_id::uuid
      );
    INSERT INTO "pgsnoop_searchdocument" AS indexed
        (content_type, object_id, title, description, searchable_text, vector,
         metadata, schema_version, revision)
    SELECT 'catalog.contract', object_id, field_0, '',
           left(concat_ws(' ', field_0, field_1), 16384), setweight(to_tsvector('pg_catalog.simple', left(field_0, 4096)), 'B') || setweight(to_tsvector('pg_catalog.simple', left(field_1, 4096)), 'D'),
           '{}'::jsonb, 1, 1
    FROM (
    SELECT root."id"::text AS object_id, coalesce(root."title"::text, '') AS field_0, coalesce(root."number"::text, '') AS field_1
    FROM "catalog_contract" root
    WHERE root."id" = ANY (p_ids::uuid[])
) AS fields
    ORDER BY object_id COLLATE "C"

    ON CONFLICT (content_type, object_id) DO UPDATE SET
        title = EXCLUDED.title, description = EXCLUDED.description,
        searchable_text = EXCLUDED.searchable_text, vector = EXCLUDED.vector,
        metadata = EXCLUDED.metadata, schema_version = EXCLUDED.schema_version,
        revision = indexed.revision + 1
    WHERE (indexed.title, indexed.description, indexed.searchable_text,
           indexed.vector, indexed.metadata, indexed.schema_version)
      IS DISTINCT FROM
          (EXCLUDED.title, EXCLUDED.description, EXCLUDED.searchable_text,
           EXCLUDED.vector, EXCLUDED.metadata, EXCLUDED.schema_version)
;
    DELETE FROM "pgsnoop_searchkeyword" keyword USING "pgsnoop_searchdocument" indexed
    WHERE keyword.document_id = indexed.id AND indexed.content_type = 'catalog.contract'
      AND indexed.object_id = ANY (p_ids);

    INSERT INTO "pgsnoop_searchkeyword" (document_id, value, boost)
    SELECT indexed.id, tokens.value, max(tokens.boost)
    FROM (
    SELECT root."id"::text AS object_id, coalesce(root."title"::text, '') AS field_0, coalesce(root."number"::text, '') AS field_1
    FROM "catalog_contract" root
    WHERE root."id" = ANY (p_ids::uuid[])
) AS fields
    JOIN "pgsnoop_searchdocument" indexed ON indexed.content_type = 'catalog.contract'
        AND indexed.object_id = fields.object_id
    CROSS JOIN LATERAL (VALUES (left(lower(field_1 COLLATE "default"), 512) COLLATE "C", 1)) AS tokens(value, boost)
    WHERE tokens.value <> ''
    GROUP BY indexed.id, tokens.value;

END;
$pgsnoop$;

CREATE OR REPLACE FUNCTION "pgsn_d83d2b5f635f3e10cc61_insert_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_d83d2b5f635f3e10cc61_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT "id"::text FROM new_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_d83d2b5f635f3e10cc61_insert_0" AFTER INSERT ON "catalog_contract" REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_d83d2b5f635f3e10cc61_insert_0"();

CREATE OR REPLACE FUNCTION "pgsn_d83d2b5f635f3e10cc61_update_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_d83d2b5f635f3e10cc61_sync"(ARRAY(SELECT object_id FROM (SELECT "id"::text FROM old_rows UNION SELECT "id"::text FROM new_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_d83d2b5f635f3e10cc61_update_0" AFTER UPDATE ON "catalog_contract" REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_d83d2b5f635f3e10cc61_update_0"();

CREATE OR REPLACE FUNCTION "pgsn_d83d2b5f635f3e10cc61_delete_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_d83d2b5f635f3e10cc61_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT "id"::text FROM old_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_d83d2b5f635f3e10cc61_delete_0" AFTER DELETE ON "catalog_contract" REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_d83d2b5f635f3e10cc61_delete_0"();

COMMENT ON TRIGGER "pgsn_d83d2b5f635f3e10cc61_insert_0" ON "catalog_contract" IS 'django-pgsnoop:ef0dc105d64d53fb0b77dafbb59a8b2ef05e9bbe3508b8915106f9624609e242';

COMMENT ON TRIGGER "pgsn_d83d2b5f635f3e10cc61_update_0" ON "catalog_contract" IS 'django-pgsnoop:ef0dc105d64d53fb0b77dafbb59a8b2ef05e9bbe3508b8915106f9624609e242';

COMMENT ON TRIGGER "pgsn_d83d2b5f635f3e10cc61_delete_0" ON "catalog_contract" IS 'django-pgsnoop:ef0dc105d64d53fb0b77dafbb59a8b2ef05e9bbe3508b8915106f9624609e242';

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_guard_0" BEFORE INSERT OR UPDATE OR DELETE ON "catalog_customer" FOR EACH STATEMENT EXECUTE FUNCTION "pgsnoop_lock_relations"();

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_guard_1" BEFORE INSERT OR UPDATE OR DELETE ON "catalog_country" FOR EACH STATEMENT EXECUTE FUNCTION "pgsnoop_lock_relations"();

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_sync"(p_ids text[]) RETURNS void
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    DELETE FROM "pgsnoop_searchdocument" indexed
    WHERE indexed.content_type = 'catalog.customer' AND indexed.object_id = ANY (p_ids)
      AND NOT EXISTS (
        SELECT FROM "catalog_customer" root WHERE root."id" = indexed.object_id::bigint
      );
    INSERT INTO "pgsnoop_searchdocument" AS indexed
        (content_type, object_id, title, description, searchable_text, vector,
         metadata, schema_version, revision)
    SELECT 'catalog.customer', object_id, field_0, field_3,
           left(concat_ws(' ', field_0, field_1, field_2, field_3, field_4), 16384), setweight(to_tsvector('pg_catalog.simple', left(field_0, 4096)), 'B') || setweight(to_tsvector('pg_catalog.simple', left(field_1, 4096)), 'A') || setweight(to_tsvector('pg_catalog.simple', left(field_2, 4096)), 'A') || setweight(to_tsvector('pg_catalog.simple', left(field_3, 4096)), 'D') || setweight(to_tsvector('pg_catalog.simple', left(field_4, 4096)), 'C'),
           '{}'::jsonb, 1, 1
    FROM (
    SELECT root."id"::text AS object_id, coalesce(root."name"::text, '') AS field_0, coalesce(root."business_id"::text, '') AS field_1, coalesce(root."alternate_id"::text, '') AS field_2, coalesce(root."description"::text, '') AS field_3, coalesce(related_0."name"::text, '') AS field_4
    FROM "catalog_customer" root LEFT JOIN "catalog_country" related_0 ON related_0."id" = root."country_id"
    WHERE root."id" = ANY (p_ids::bigint[])
) AS fields
    ORDER BY object_id COLLATE "C"

    ON CONFLICT (content_type, object_id) DO UPDATE SET
        title = EXCLUDED.title, description = EXCLUDED.description,
        searchable_text = EXCLUDED.searchable_text, vector = EXCLUDED.vector,
        metadata = EXCLUDED.metadata, schema_version = EXCLUDED.schema_version,
        revision = indexed.revision + 1
    WHERE (indexed.title, indexed.description, indexed.searchable_text,
           indexed.vector, indexed.metadata, indexed.schema_version)
      IS DISTINCT FROM
          (EXCLUDED.title, EXCLUDED.description, EXCLUDED.searchable_text,
           EXCLUDED.vector, EXCLUDED.metadata, EXCLUDED.schema_version)
;
    DELETE FROM "pgsnoop_searchkeyword" keyword USING "pgsnoop_searchdocument" indexed
    WHERE keyword.document_id = indexed.id AND indexed.content_type = 'catalog.customer'
      AND indexed.object_id = ANY (p_ids);

    INSERT INTO "pgsnoop_searchkeyword" (document_id, value, boost)
    SELECT indexed.id, tokens.value, max(tokens.boost)
    FROM (
    SELECT root."id"::text AS object_id, coalesce(root."name"::text, '') AS field_0, coalesce(root."business_id"::text, '') AS field_1, coalesce(root."alternate_id"::text, '') AS field_2, coalesce(root."description"::text, '') AS field_3, coalesce(related_0."name"::text, '') AS field_4
    FROM "catalog_customer" root LEFT JOIN "catalog_country" related_0 ON related_0."id" = root."country_id"
    WHERE root."id" = ANY (p_ids::bigint[])
) AS fields
    JOIN "pgsnoop_searchdocument" indexed ON indexed.content_type = 'catalog.customer'
        AND indexed.object_id = fields.object_id
    CROSS JOIN LATERAL (VALUES (left(lower(field_1 COLLATE "default"), 512) COLLATE "C", 10), (left(lower(field_2 COLLATE "default"), 512) COLLATE "C", 8)) AS tokens(value, boost)
    WHERE tokens.value <> ''
    GROUP BY indexed.id, tokens.value;

END;
$pgsnoop$;

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_insert_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_e1ab43ef33ac69dbe987_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT "id"::text FROM new_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_insert_0" AFTER INSERT ON "catalog_customer" REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_e1ab43ef33ac69dbe987_insert_0"();

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_insert_1"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_e1ab43ef33ac69dbe987_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT root."id"::text FROM "catalog_customer" root JOIN new_rows AS changed ON changed."id" = root."country_id") AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_insert_1" AFTER INSERT ON "catalog_country" REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_e1ab43ef33ac69dbe987_insert_1"();

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_update_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_e1ab43ef33ac69dbe987_sync"(ARRAY(SELECT object_id FROM (SELECT "id"::text FROM old_rows UNION SELECT "id"::text FROM new_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_update_0" AFTER UPDATE ON "catalog_customer" REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_e1ab43ef33ac69dbe987_update_0"();

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_update_1"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_e1ab43ef33ac69dbe987_sync"(ARRAY(SELECT object_id FROM (SELECT root."id"::text FROM "catalog_customer" root JOIN old_rows AS changed ON changed."id" = root."country_id" UNION SELECT root."id"::text FROM "catalog_customer" root JOIN new_rows AS changed ON changed."id" = root."country_id") AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_update_1" AFTER UPDATE ON "catalog_country" REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_e1ab43ef33ac69dbe987_update_1"();

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_delete_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_e1ab43ef33ac69dbe987_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT "id"::text FROM old_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_delete_0" AFTER DELETE ON "catalog_customer" REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_e1ab43ef33ac69dbe987_delete_0"();

CREATE OR REPLACE FUNCTION "pgsn_e1ab43ef33ac69dbe987_delete_1"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_e1ab43ef33ac69dbe987_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT root."id"::text FROM "catalog_customer" root JOIN old_rows AS changed ON changed."id" = root."country_id") AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_e1ab43ef33ac69dbe987_delete_1" AFTER DELETE ON "catalog_country" REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_e1ab43ef33ac69dbe987_delete_1"();

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_guard_0" ON "catalog_customer" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_guard_1" ON "catalog_country" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_insert_0" ON "catalog_customer" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_insert_1" ON "catalog_country" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_update_0" ON "catalog_customer" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_update_1" ON "catalog_country" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_delete_0" ON "catalog_customer" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

COMMENT ON TRIGGER "pgsn_e1ab43ef33ac69dbe987_delete_1" ON "catalog_country" IS 'django-pgsnoop:0ef7fab400fef4bf82693c14055f315b4ab1f04e078fd0ed7f171584bcb9594f';

CREATE OR REPLACE FUNCTION "pgsn_b6557a8d33490cb4f1ea_sync"(p_ids text[]) RETURNS void
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    DELETE FROM "pgsnoop_searchdocument" indexed
    WHERE indexed.content_type = 'catalog.privatenote' AND indexed.object_id = ANY (p_ids)
      AND NOT EXISTS (
        SELECT FROM "catalog_privatenote" root WHERE root."id" = indexed.object_id::bigint
      );
    INSERT INTO "pgsnoop_searchdocument" AS indexed
        (content_type, object_id, title, description, searchable_text, vector,
         metadata, schema_version, revision)
    SELECT 'catalog.privatenote', object_id, field_0, '',
           left(concat_ws(' ', field_0), 16384), setweight(to_tsvector('pg_catalog.simple', left(field_0, 4096)), 'D'),
           '{}'::jsonb, 1, 1
    FROM (
    SELECT root."id"::text AS object_id, coalesce(root."title"::text, '') AS field_0
    FROM "catalog_privatenote" root
    WHERE root."id" = ANY (p_ids::bigint[])
) AS fields
    ORDER BY object_id COLLATE "C"

    ON CONFLICT (content_type, object_id) DO UPDATE SET
        title = EXCLUDED.title, description = EXCLUDED.description,
        searchable_text = EXCLUDED.searchable_text, vector = EXCLUDED.vector,
        metadata = EXCLUDED.metadata, schema_version = EXCLUDED.schema_version,
        revision = indexed.revision + 1
    WHERE (indexed.title, indexed.description, indexed.searchable_text,
           indexed.vector, indexed.metadata, indexed.schema_version)
      IS DISTINCT FROM
          (EXCLUDED.title, EXCLUDED.description, EXCLUDED.searchable_text,
           EXCLUDED.vector, EXCLUDED.metadata, EXCLUDED.schema_version)
;
    DELETE FROM "pgsnoop_searchkeyword" keyword USING "pgsnoop_searchdocument" indexed
    WHERE keyword.document_id = indexed.id AND indexed.content_type = 'catalog.privatenote'
      AND indexed.object_id = ANY (p_ids);

END;
$pgsnoop$;

CREATE OR REPLACE FUNCTION "pgsn_b6557a8d33490cb4f1ea_insert_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_b6557a8d33490cb4f1ea_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT "id"::text FROM new_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_b6557a8d33490cb4f1ea_insert_0" AFTER INSERT ON "catalog_privatenote" REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_b6557a8d33490cb4f1ea_insert_0"();

CREATE OR REPLACE FUNCTION "pgsn_b6557a8d33490cb4f1ea_update_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_b6557a8d33490cb4f1ea_sync"(ARRAY(SELECT object_id FROM (SELECT "id"::text FROM old_rows UNION SELECT "id"::text FROM new_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_b6557a8d33490cb4f1ea_update_0" AFTER UPDATE ON "catalog_privatenote" REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_b6557a8d33490cb4f1ea_update_0"();

CREATE OR REPLACE FUNCTION "pgsn_b6557a8d33490cb4f1ea_delete_0"() RETURNS trigger
LANGUAGE plpgsql AS $pgsnoop$
BEGIN
    PERFORM "pgsn_b6557a8d33490cb4f1ea_sync"(ARRAY(SELECT object_id FROM (SELECT DISTINCT "id"::text FROM old_rows) AS dirty(object_id)));
    RETURN NULL;
END;
$pgsnoop$;

CREATE TRIGGER "pgsn_b6557a8d33490cb4f1ea_delete_0" AFTER DELETE ON "catalog_privatenote" REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION "pgsn_b6557a8d33490cb4f1ea_delete_0"();

COMMENT ON TRIGGER "pgsn_b6557a8d33490cb4f1ea_insert_0" ON "catalog_privatenote" IS 'django-pgsnoop:dd7539d08384c1e463157475813aeee9ebcacb9c296507c855ceefd52b8a4f5d';

COMMENT ON TRIGGER "pgsn_b6557a8d33490cb4f1ea_update_0" ON "catalog_privatenote" IS 'django-pgsnoop:dd7539d08384c1e463157475813aeee9ebcacb9c296507c855ceefd52b8a4f5d';

COMMENT ON TRIGGER "pgsn_b6557a8d33490cb4f1ea_delete_0" ON "catalog_privatenote" IS 'django-pgsnoop:dd7539d08384c1e463157475813aeee9ebcacb9c296507c855ceefd52b8a4f5d';
