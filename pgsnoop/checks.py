from django.conf import settings
from django.core.checks import Error, Tags, register
from django.core.exceptions import FieldDoesNotExist
from django.db import DEFAULT_DB_ALIAS, connections, router

from . import search
from .indexing import definition
from .models import SearchDocument
from .trigger_sql import trigger_migration


@register(Tags.models)
def check_registrations(app_configs, **kwargs):
    errors = []
    for model, index in search.indexes.items():
        try:
            definition(model, index)
        except (ValueError, FieldDoesNotExist, TypeError) as error:
            errors.append(Error(str(error), obj=model, id="pgsnoop.E001"))
    return errors


@register(Tags.models, deploy=True)
def check_trigger_migrations(app_configs, **kwargs):
    from .migration_plan import pending_changes

    try:
        changes, _ = pending_changes()
    except (ValueError, FieldDoesNotExist, TypeError):
        return []  # check_registrations reports invalid indexes.
    if not changes:
        return []
    return [
        Error(
            "Search trigger migrations are missing or out of date for: "
            + ", ".join(sorted(changes)),
            hint="Run manage.py pgsnoop_makemigrations.",
            id="pgsnoop.E005",
        )
    ]


@register(Tags.database, deploy=True)
def check_database(app_configs, **kwargs):
    errors = []
    search_alias = getattr(settings, "PGSNOOP_SEARCH_ALIAS", DEFAULT_DB_ALIAS)
    for alias in kwargs.get("databases") or ():
        if alias != search_alias and not router.allow_migrate_model(alias, SearchDocument):
            continue
        connection = connections[alias]
        # pg_version exists on PostgreSQL connections only; the vendor check comes first.
        version = getattr(connection, "pg_version", 0)
        if connection.vendor != "postgresql" or version < 140000:
            errors.append(Error(f"{alias} requires PostgreSQL 14 or newer.", id="pgsnoop.E002"))
            continue
        with connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'pg_trgm')")
            if not cursor.fetchone()[0]:
                errors.append(
                    Error(
                        f"{alias} is missing the pg_trgm extension.",
                        hint="Run the pgsnoop migrations.",
                        id="pgsnoop.E003",
                    )
                )
            cursor.execute("SELECT current_setting('server_encoding')")
            if cursor.fetchone()[0] != "UTF8":
                errors.append(
                    Error(f"{alias} must use the UTF8 database encoding.", id="pgsnoop.E006")
                )
            for model, index in search.indexes.items():
                if not router.allow_migrate_model(alias, model) and alias != search_alias:
                    continue
                try:
                    migration = trigger_migration(model, index, using=alias)
                except (ValueError, FieldDoesNotExist, TypeError):
                    continue
                tables, names = zip(*migration.triggers, strict=True)
                cursor.execute(
                    """
                    SELECT expected.name FROM unnest(%s::text[], %s::text[]) expected(rel, name)
                    WHERE NOT EXISTS (
                        SELECT FROM pg_trigger
                        WHERE tgrelid = to_regclass(expected.rel) AND tgname = expected.name
                          AND tgenabled IN ('O', 'A')
                          AND obj_description(oid, 'pg_trigger') = %s
                    )
                """,
                    [list(tables), list(names), migration.signature],
                )
                if missing := cursor.fetchall():
                    errors.append(
                        Error(
                            f"{alias} has missing, disabled or out-of-date synchronization triggers: "
                            + ", ".join(sorted(row[0] for row in missing)),
                            obj=model,
                            hint="Generate and apply a migration with pgsnoop_makemigrations.",
                            id="pgsnoop.E004",
                        )
                    )
    return errors
