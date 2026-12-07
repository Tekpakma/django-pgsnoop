"""Compile a frozen, reversible migration for a search index."""

from dataclasses import dataclass
from hashlib import sha256

from django.db import DEFAULT_DB_ALIAS, connections

from .fields import KeywordField
from .indexing import definition, parent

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


def _postgresql_types(connection):
    """Render column types for PostgreSQL without connecting, e.g. from SQLite settings."""
    if connection.vendor == "postgresql":
        return connection
    from django.db.backends.postgresql.base import DatabaseWrapper

    return DatabaseWrapper({**connection.settings_dict, "OPTIONS": {}}, alias=connection.alias)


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
            f"ON {alias}.{quote(field.target_field.column)} = "
            f"{aliases.get(parent(name), 'root')}.{quote(field.column)}"
        )
    fields = {}
    weights = []
    keywords = []
    projections = []
    metadata: list[str] = []
    for number, column in enumerate(spec.columns):
        source_alias = aliases.get(column.relation, "root")
        alias = f"field_{number}"
        value = f"{source_alias}.{quote(column.column)}"
        value = f"host({value})" if column.address else f"{value}::text"
        if column.stored:
            # Null stays null so jsonb_strip_nulls leaves the key out.
            projections.append(f"{value} AS {alias}")
            metadata.extend((literal(column.name), alias))
            continue
        projections.append(f"coalesce({value}, '') AS {alias}")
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
    keyword_sql = f"""
        DELETE FROM {KEYWORD} keyword USING {DOCUMENT} indexed
        WHERE keyword.document_id = indexed.id AND indexed.content_type = {label}
          AND indexed.object_id = ANY (p_ids);
    """
    if keywords:
        # Apply only the difference so unchanged keywords leave no dead tuples behind.
        keyword_sql = f"""
        WITH desired AS (
            SELECT indexed.id AS document_id, tokens.value, max(tokens.boost) AS boost
            FROM ({select_rows}) AS fields
            JOIN {DOCUMENT} indexed ON indexed.content_type = {label}
                AND indexed.object_id = fields.object_id
            CROSS JOIN LATERAL (VALUES {", ".join(keywords)}) AS tokens(value, boost)
            WHERE tokens.value <> ''
            GROUP BY indexed.id, tokens.value
        ), removed AS (
            DELETE FROM {KEYWORD} keyword USING {DOCUMENT} indexed
            WHERE keyword.document_id = indexed.id AND indexed.content_type = {label}
              AND indexed.object_id = ANY (p_ids)
              AND NOT EXISTS (
                SELECT FROM desired
                WHERE desired.document_id = keyword.document_id AND desired.value = keyword.value
              )
        )
        INSERT INTO {KEYWORD} AS keyword (document_id, value, boost)
        SELECT document_id, value, boost FROM desired
        WHERE NOT EXISTS (
            SELECT FROM {KEYWORD} current
            WHERE current.document_id = desired.document_id AND current.value = desired.value
              AND current.boost = desired.boost
        )
        ORDER BY document_id, value
        ON CONFLICT (document_id, value) DO UPDATE SET boost = EXCLUDED.boost;
        """
    metadata_sql = (
        f"jsonb_strip_nulls(jsonb_build_object({', '.join(metadata)}))"
        if metadata
        else "'{}'::jsonb"
    )
    # A cached generic plan assumes a handful of IDs; bulk writes pass thousands and then get
    # nested loops that are many times slower than a plan for the actual array.
    return f"""
    CREATE OR REPLACE FUNCTION {quote(names(model) + "_sync")}(p_ids text[]) RETURNS void
    LANGUAGE plpgsql SET plan_cache_mode = force_custom_plan AS $pgsnoop$
    BEGIN
        IF cardinality(p_ids) = 0 THEN
            RETURN;
        END IF;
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
               {metadata_sql}, {index.schema_version}, 1
        FROM ({select_rows}) AS fields
        ORDER BY object_id COLLATE "C"
        {document_update_sql()};
        {keyword_sql}
    END;
    $pgsnoop$;
    """


def _text(alias, columns):
    # Compare the text projection the index stores, byte for byte.
    return ", ".join(f'{alias}.{quote(column)}::text COLLATE "C"' for column in columns)


def _changed_keys(key, columns, outputs):
    """Select outputs from updated rows whose key disappeared or whose columns changed."""
    changed = f"({_text('old_row', columns)}) IS DISTINCT FROM ({_text('new_row', columns)})"
    key = quote(key)
    return [
        f"SELECT {output.replace('{row}', this)} FROM {this}_rows {this}_row "
        f"LEFT JOIN {other}_rows {other}_row ON {other}_row.{key} = {this}_row.{key} "
        f"WHERE {other}_row.{key} IS NULL" + (f" OR {changed}" if columns else "")
        for this, other in (("new", "old"), ("old", "new"))
        for output in outputs
    ]


def _root_columns(spec):
    """Columns of the root table that can change its own document."""
    columns = [spec.model._meta.pk.column]
    columns += [column.column for column in spec.columns if column.relation is None]
    columns += [
        relation.column for path, relation in spec.relations.items() if parent(path) is None
    ]
    return list(dict.fromkeys(columns))


def _path_columns(spec, path):
    """Columns of the table a relation path reaches that can change a root document: the
    referenced key, projected columns, and foreign keys followed further."""
    columns = [spec.relations[path].target_field.column]
    columns += [column.column for column in spec.columns if column.relation == path]
    columns += [
        relation.column for child, relation in spec.relations.items() if parent(child) == path
    ]
    return columns


def _related_columns(spec, paths):
    return list(dict.fromkeys(column for path in paths for column in _path_columns(spec, path)))


def _hops(spec, path):
    """Joins from the root to the row a path's last foreign key is stored on, and its alias."""
    parts = path.split("__")
    joins, alias = [], "root"
    for depth in range(1, len(parts)):
        relation = spec.relations["__".join(parts[:depth])]
        hop = f"hop_{depth}"
        joins.append(
            f"JOIN {table(relation.related_model._meta.db_table)} {hop} "
            f"ON {hop}.{quote(relation.target_field.column)} = {alias}.{quote(relation.column)}"
        )
        alias = hop
    return "".join(join + " " for join in joins), alias


def _events(spec, root, related):
    root_pk = quote(spec.model._meta.pk.column)
    selective = spec.index.synchronization == "trigger"
    for event, rows in (
        ("insert", ("new_rows",)),
        ("update", ("old_rows", "new_rows")),
        ("delete", ("old_rows",)),
    ):
        for number, (source, paths) in enumerate([(root, ()), *related.items()]):
            dirty = []
            if event == "update" and selective and not paths:
                # Unchanged projections cannot change the document or its keywords.
                dirty = _changed_keys(
                    spec.model._meta.pk.column,
                    [c for c in _root_columns(spec) if c != spec.model._meta.pk.column],
                    [f"{{row}}_row.{root_pk}::text"],
                )
            elif event == "update" and selective:
                for path in paths:
                    reference = spec.relations[path]
                    related_pk = reference.related_model._meta.pk.column
                    joins, alias = _hops(spec, path)
                    column, target = quote(reference.column), quote(reference.target_field.column)
                    keys = " UNION ALL ".join(
                        _changed_keys(
                            related_pk, _path_columns(spec, path), [f"{{row}}_row.{target}"]
                        )
                    )
                    dirty.append(
                        f"SELECT root.{root_pk}::text FROM {root} root {joins}"
                        f"JOIN ({keys}) AS changed(key) ON changed.key = {alias}.{column}"
                    )
            elif not paths:
                dirty = [f"SELECT {root_pk}::text FROM {row}" for row in rows]
            else:
                for path in paths:
                    reference = spec.relations[path]
                    joins, alias = _hops(spec, path)
                    column, target = quote(reference.column), quote(reference.target_field.column)
                    dirty.extend(
                        f"SELECT root.{root_pk}::text FROM {root} root {joins}"
                        f"JOIN {row} AS changed ON changed.{target} = {alias}.{column}"
                        for row in rows
                    )
            ids = (
                " UNION ".join(dirty)
                if len(dirty) > 1
                else dirty[0].replace("SELECT ", "SELECT DISTINCT ", 1)
            )
            yield event, rows, number, source, ids


def _guard_columns(spec, source, root, related):
    """Columns whose update must serialize with related writes, or None for every update."""
    if source == root:
        if spec.index.synchronization == "trigger":
            return _root_columns(spec)
        # Python renderers can read any root column; only references to related rows race.
        return [spec.model._meta.pk.column] + [
            relation.column for path, relation in spec.relations.items() if parent(path) is None
        ]
    if spec.index.synchronization == "trigger":
        return _related_columns(spec, related[source])
    return None


@dataclass(frozen=True, slots=True)
class TriggerMigration:
    forward: tuple[str, ...]
    reverse: tuple[str, ...]
    triggers: tuple[tuple[str, str], ...]
    signature: str


def trigger_migration(model, index, *, using=DEFAULT_DB_ALIAS):
    spec = definition(model, index)
    connection = _postgresql_types(connections[using])
    prefix = names(model)
    root = table(model._meta.db_table)
    related: dict[str, list[str]] = {}
    for path, relation in spec.relations.items():
        related.setdefault(table(relation.related_model._meta.db_table), []).append(path)
    forward, reverse, triggers = [], [], []
    if related:
        for number, source in enumerate((root, *related)):
            trigger = f"{prefix}_guard_{number}"
            columns = _guard_columns(spec, source, root, related)
            update = "UPDATE" if columns is None else f"UPDATE OF {', '.join(map(quote, columns))}"
            forward.append(
                f"CREATE TRIGGER {quote(trigger)} BEFORE INSERT OR {update} OR DELETE ON {source} "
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
