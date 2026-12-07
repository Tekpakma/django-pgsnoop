"""Compare registered search indexes with the trigger SQL frozen in project migrations."""

from collections import defaultdict
from textwrap import dedent

from django.db import DEFAULT_DB_ALIAS
from django.db.migrations import Migration
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.serializer import BaseSerializer
from django.db.migrations.writer import MigrationWriter

from .indexing import definition
from .operations import SearchTriggers
from .registry import search
from .trigger_sql import trigger_migration


class _SQL:
    """A statement written to the migration as a readable block. Used only for writing."""

    def __init__(self, text):
        self.text = text


class _SQLSerializer(BaseSerializer):
    def serialize(self):
        text = self.value.text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
        return f'"""\n{text}\n"""', set()


def _readable(sql):
    lines = (line.rstrip() for line in dedent(sql).strip().splitlines())
    return _SQL("\n".join(line for line in lines if line))


def installed_triggers(loader):
    """Return the latest installed SearchTriggers operation per model label."""
    current, seen = {}, set()
    for leaf in sorted(loader.graph.leaf_nodes()):
        for node in loader.graph.forwards_plan(leaf):
            if node in seen:
                continue
            seen.add(node)
            for operation in loader.graph.nodes[node].operations:
                if isinstance(operation, SearchTriggers):
                    if operation.install:
                        current[operation.model] = operation
                    else:
                        current.pop(operation.model, None)
    return current


def pending_changes(*, registry=search, using=DEFAULT_DB_ALIAS, loader=None):
    """Return ({app_label: operations}, {app_label: related app labels}) still to migrate."""
    loader = loader or MigrationLoader(None, ignore_no_migrations=True)
    current = installed_triggers(loader)
    changes: defaultdict[str, list] = defaultdict(list)
    related: defaultdict[str, set[str]] = defaultdict(set)
    registered = set()
    for model, index in sorted(registry.indexes.items(), key=lambda item: item[0]._meta.label):
        label, app_label = model._meta.label_lower, model._meta.app_label
        registered.add(label)
        generated = trigger_migration(model, index, using=using)
        previous = current.get(label)
        if previous is not None and previous.signature == generated.signature:
            continue
        if previous is not None:
            changes[app_label].append(_removal(previous))
        changes[app_label].append(
            SearchTriggers(
                label,
                generated.signature,
                [_readable(sql) for sql in generated.forward],
                [_readable(sql) for sql in generated.reverse],
            )
        )
        related[app_label].update(
            relation.related_model._meta.app_label
            for relation in definition(model, index).relations.values()
        )
    for label, previous in sorted(current.items()):
        if label not in registered:
            changes[label.split(".", 1)[0]].append(_removal(previous))
    return dict(changes), dict(related)


def _removal(operation):
    return SearchTriggers(
        operation.model,
        operation.signature,
        [_SQL(sql) for sql in operation.forward],
        [_SQL(sql) for sql in operation.reverse],
        install=False,
    )


def build_migrations(changes, related, *, loader, name=None):
    """Create unsaved Migration objects that depend on every table their SQL reads."""
    migrations = []
    pgsnoop = sorted(loader.graph.leaf_nodes("pgsnoop"))
    for app_label, operations in sorted(changes.items()):
        leaves = sorted(loader.graph.leaf_nodes(app_label))
        if not leaves:
            raise ValueError(f"{app_label} has no migrations. Run makemigrations first.")
        dependencies = [*leaves, *pgsnoop]
        for other in sorted(related.get(app_label, set()) - {app_label}):
            dependencies.extend(sorted(loader.graph.leaf_nodes(other)))
        number = (MigrationAutodetector.parse_number(leaves[-1][1]) or 0) + 1
        migration = Migration(f"{number:04d}_{name or 'search_triggers'}", app_label)
        migration.dependencies = dependencies
        migration.operations = operations
        migrations.append(migration)
    return migrations


def write_migration(migration):
    MigrationWriter.register_serializer(_SQL, _SQLSerializer)
    writer = MigrationWriter(migration)
    with open(writer.path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(writer.as_string())
    return writer.path
