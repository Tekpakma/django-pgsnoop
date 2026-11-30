"""Compile a frozen, reversible migration for a search index."""

from dataclasses import dataclass
from hashlib import sha256

from django.db import DEFAULT_DB_ALIAS, connections

from .fields import KeywordField
from .indexing import definition

DOCUMENT = '"pgsnoop_searchdocument"'
KEYWORD = '"pgsnoop_searchkeyword"'
OUTBOX = '"pgsnoop_outboxevent"'

# Shared by writes and maintenance for indexes with relational dependencies.
RELATION_LOCK = 1641264776325833383
LOCK_FUNCTION = '"pgsnoop_lock_relations"'


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def table(name):
    # Django PostgreSQL models may use an explicitly quoted schema and table.
    return ".".join(quote(part.strip('"')) for part in name.split('"."'))


def names(model):
    return "pgsn_" + sha256(model._meta.label_lower.encode()).hexdigest()[:20]


def enqueue_sql(label, ids):
    return f"""
        INSERT INTO {OUTBOX} AS queued
            (content_type, object_id, revision, attempts, available_at, last_error)
        SELECT {label}, object_id, 1, 0, statement_timestamp(), ''
        FROM ({ids}) AS dirty(object_id)
        WHERE object_id IS NOT NULL
        ORDER BY object_id COLLATE "C"
        ON CONFLICT (content_type, object_id) DO UPDATE SET
            revision = queued.revision + 1, attempts = 0,
            available_at = EXCLUDED.available_at, last_error = '';
    """


def vector_sql(parts):
    if not parts:
        return "''::tsvector"
    return " || ".join(
        f"setweight(to_tsvector('pg_catalog.simple', left({value}, 4096)), '{weight}')"
        for value, weight in parts
    )


def document_update_sql():
    return """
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
    """


def sync_function(spec, connection):
    model, index = spec.model, spec.index
    label = literal(model._meta.label_lower)
    source = table(model._meta.db_table)
    pk = quote(model._meta.pk.column)
    pk_type = model._meta.pk.db_type(connection)
    pk_type = {"smallserial": "smallint", "serial": "integer", "bigserial": "bigint"}.get(
        pk_type, pk_type
    )
    joins = []
    aliases = {}
    for number, (name, field) in enumerate(spec.relations.items()):
        alias = f"related_{number}"
        aliases[name] = alias
        joins.append(
            f"LEFT JOIN {table(field.related_model._meta.db_table)} {alias} "
            f"ON {alias}.{quote(field.target_field.column)} = root.{quote(field.column)}"
        )
    fields = {}
    weights = []
    keywords = []
    projections = []
    for number, column in enumerate(spec.columns):
        source_alias = aliases.get(column.relation, "root")
        alias = f"field_{number}"
        projections.append(f"coalesce({source_alias}.{quote(column.column)}::text, '') AS {alias}")
        fields[column.name] = alias
        weights.append((alias, column.field.weight))
        if isinstance(column.field, KeywordField):
            keywords.append(
                f'(left(lower({alias} COLLATE "default"), 512) COLLATE "C", {column.field.boost})'
            )
    select_rows = f"""
        SELECT root.{pk}::text AS object_id, {", ".join(projections)}
        FROM {source} root {" ".join(joins)}
        WHERE root.{pk} = ANY (p_ids::{pk_type}[])
    """
    keyword_sql = ""
    if keywords:
        keyword_sql = f"""
        INSERT INTO {KEYWORD} (document_id, value, boost)
        SELECT indexed.id, tokens.value, max(tokens.boost)
        FROM ({select_rows}) AS fields
        JOIN {DOCUMENT} indexed ON indexed.content_type = {label}
            AND indexed.object_id = fields.object_id
        CROSS JOIN LATERAL (VALUES {", ".join(keywords)}) AS tokens(value, boost)
        WHERE tokens.value <> ''
        GROUP BY indexed.id, tokens.value;
        """
    return f"""
    CREATE OR REPLACE FUNCTION {quote(names(model) + "_sync")}(p_ids text[]) RETURNS void
    LANGUAGE plpgsql AS $pgsnoop$
    BEGIN
        DELETE FROM {DOCUMENT} indexed
        WHERE indexed.content_type = {label} AND indexed.object_id = ANY (p_ids)
          AND NOT EXISTS (
            SELECT FROM {source} root WHERE root.{pk} = indexed.object_id::{pk_type}
          );
        INSERT INTO {DOCUMENT} AS indexed
            (content_type, object_id, title, description, searchable_text, vector,
             metadata, schema_version, revision)
        SELECT {label}, object_id, {fields["title"]}, {fields.get("description", "''")},
               left(concat_ws(' ', {", ".join(fields.values())}), 16384), {vector_sql(weights)},
               '{{}}'::jsonb, {index.schema_version}, 1
        FROM ({select_rows}) AS fields
        ORDER BY object_id COLLATE "C"
        {document_update_sql()};
        DELETE FROM {KEYWORD} keyword USING {DOCUMENT} indexed
        WHERE keyword.document_id = indexed.id AND indexed.content_type = {label}
          AND indexed.object_id = ANY (p_ids);
        {keyword_sql}
    END;
    $pgsnoop$;
    """


def _events(spec, root, related):
    root_pk = quote(spec.model._meta.pk.column)
    for event, rows in (
        ("insert", ("new_rows",)),
        ("update", ("old_rows", "new_rows")),
        ("delete", ("old_rows",)),
    ):
        for number, (source, references) in enumerate([(root, ())] + list(related.items())):
            dirty = []
            if not references:
                dirty = [f"SELECT {root_pk}::text FROM {row}" for row in rows]
            else:
                for reference in references:
                    column, target = quote(reference.column), quote(reference.target_field.column)
                    dirty.extend(
                        f"SELECT root.{root_pk}::text FROM {root} root "
                        f"JOIN {row} AS changed ON changed.{target} = root.{column}"
                        for row in rows
                    )
            ids = (
                " UNION ".join(dirty)
                if len(dirty) > 1
                else dirty[0].replace("SELECT ", "SELECT DISTINCT ", 1)
            )
            yield event, rows, number, source, ids


@dataclass(frozen=True, slots=True)
class TriggerMigration:
    forward: tuple[str, ...]
    reverse: tuple[str, ...]
    triggers: tuple[tuple[str, str], ...]
    signature: str


def trigger_migration(model, index, *, using=DEFAULT_DB_ALIAS):
    spec = definition(model, index)
    connection = connections[using]
    if connection.vendor != "postgresql":
        raise ValueError("Trigger migrations require PostgreSQL.")
    prefix = names(model)
    root = table(model._meta.db_table)
    related = {}
    for relation in spec.relations.values():
        related.setdefault(table(relation.related_model._meta.db_table), []).append(relation)
    forward, reverse, triggers = [], [], []
    if related:
        for number, source in enumerate((root, *related)):
            trigger = f"{prefix}_guard_{number}"
            forward.append(
                f"CREATE TRIGGER {quote(trigger)} BEFORE INSERT OR UPDATE OR DELETE ON {source} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION {LOCK_FUNCTION}();"
            )
            reverse.append(f"DROP TRIGGER IF EXISTS {quote(trigger)} ON {source};")
            triggers.append((source, trigger))
    if index.synchronization == "trigger":
        forward.append(sync_function(spec, connection))
    for event, rows, number, source, ids in _events(spec, root, related):
        name = f"{prefix}_{event}_{number}"
        aliases = " ".join(f"{row.split('_')[0].upper()} TABLE AS {row}" for row in rows)
        if index.synchronization == "outbox":
            action = enqueue_sql(literal(model._meta.label_lower), ids)
        else:
            action = (
                f"PERFORM {quote(prefix + '_sync')}"
                f"(ARRAY(SELECT object_id FROM ({ids}) AS dirty(object_id)));"
            )
        forward.extend(
            [
                f"""
            CREATE OR REPLACE FUNCTION {quote(name)}() RETURNS trigger
            LANGUAGE plpgsql AS $pgsnoop$
            BEGIN
                {action}
                RETURN NULL;
            END;
            $pgsnoop$;
            """,
                f"CREATE TRIGGER {quote(name)} AFTER {event.upper()} ON {source} "
                f"REFERENCING {aliases} FOR EACH STATEMENT EXECUTE FUNCTION {quote(name)}();",
            ]
        )
        reverse.extend(
            [
                f"DROP TRIGGER IF EXISTS {quote(name)} ON {source};",
                f"DROP FUNCTION IF EXISTS {quote(name)}();",
            ]
        )
        triggers.append((source, name))
    if index.synchronization == "trigger":
        reverse.append(f"DROP FUNCTION IF EXISTS {quote(prefix + '_sync')}(text[]);")
    signature = "django-pgsnoop:" + sha256("\n".join(forward).encode()).hexdigest()
    forward.extend(
        f"COMMENT ON TRIGGER {quote(name)} ON {source} IS {literal(signature)};"
        for source, name in triggers
    )
    return TriggerMigration(tuple(forward), tuple(reverse), tuple(triggers), signature)
