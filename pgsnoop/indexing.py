"""Validate declarative rules and resolve them to concrete database columns."""

from dataclasses import dataclass
from typing import Any

from django.core.exceptions import FieldDoesNotExist
from django.db import models

from .fields import KeywordField, StoredField, TextField
from .registry import SearchIndex

MAX_RELATION_DEPTH = 6


@dataclass(frozen=True, slots=True)
class Column:
    field: TextField | StoredField
    name: str
    column: str
    # The relation path the column is read through, e.g. "stack__businessgroup".
    relation: str | None = None
    # inet columns render as the bare address, matching str() of the Python value.
    address: bool = False

    @property
    def stored(self) -> bool:
        return isinstance(self.field, StoredField)


@dataclass(frozen=True, slots=True)
class KeyColumn:
    """A column whose values become access keys in `namespace`."""

    namespace: str
    source: str
    column: str
    relation: str | None = None


@dataclass(frozen=True, slots=True)
class Definition:
    model: type[models.Model]
    index: SearchIndex
    columns: tuple[Column, ...]
    # Every declared relation path and its prefixes, parents first, mapped to the foreign key
    # of its last hop: "stack" -> Server.stack, "stack__businessgroup" -> Stack.businessgroup.
    relations: dict[str, models.ForeignKey]
    access: tuple[KeyColumn, ...] = ()
    # False when an outbox index may read columns not listed in `columns` (custom render() or
    # a non-column source such as a Python property).
    column_guarded: bool = True

    @property
    def projected(self) -> tuple[Column | KeyColumn, ...]:
        """Every column a document is rendered from."""
        return (*self.columns, *self.access)


def parent(path: str) -> str | None:
    return path.rpartition("__")[0] or None


def _relations(model, index):
    relations: dict[str, models.ForeignKey] = {}
    for name in index.dependencies:
        parts = name.split("__")
        if len(parts) > MAX_RELATION_DEPTH:
            raise ValueError(f"{name!r} follows more than {MAX_RELATION_DEPTH} foreign keys.")
        opts = model._meta
        for depth in range(1, len(parts) + 1):
            relation = opts.get_field(parts[depth - 1])
            if (
                not isinstance(relation, models.ForeignKey)
                or not relation.concrete
                or not relation.db_constraint  # type: ignore[attr-defined]
                or relation.related_model is model
                or relation.related_model is opts.model
                or relation.related_model._meta.proxy
                or relation.related_model._meta.parents
                or not relation.related_model._meta.managed
            ):
                raise ValueError(
                    f"{name!r} must follow constrained forward foreign keys to other managed "
                    "tables."
                )
            relations.setdefault("__".join(parts[:depth]), relation)
            opts = relation.related_model._meta
    return relations


def definition(model: type[models.Model], index: SearchIndex) -> Definition:
    opts = model._meta
    if opts.proxy or opts.parents or not opts.managed or opts.swapped:
        raise ValueError(
            "Search requires managed, concrete models without multi-table inheritance."
        )
    if not isinstance(opts.pk, (models.IntegerField, models.UUIDField, models.CharField)):
        raise ValueError("Search supports integer, UUID and bounded character primary keys.")
    if isinstance(opts.pk, models.CharField) and not 1 <= (opts.pk.max_length or 0) <= 255:
        raise ValueError("Character primary keys must have a maximum length from 1 to 255.")
    if isinstance(opts.pk, models.CharField) and opts.pk.db_collation not in (None, "C", "POSIX"):
        raise ValueError("Character primary keys require the default or a C/POSIX collation.")
    if index.synchronization not in ("trigger", "outbox"):
        raise ValueError("synchronization must be 'trigger' or 'outbox'.")
    if type(index.schema_version) is not int or not 1 <= index.schema_version <= 2147483647:
        raise ValueError("schema_version must be a positive PostgreSQL integer.")
    if type(index.priority) is not int or not -2147483648 <= index.priority <= 2147483647:
        raise ValueError("priority must be a PostgreSQL integer.")
    fields = index.fields()
    stored = index.stored_fields()
    if len(fields) + len(stored) > 32:
        raise ValueError("Declare at most 32 fields per search index.")
    if "title" not in fields or isinstance(fields["title"], KeywordField):
        raise ValueError("Declare title as a TextField.")
    if isinstance(fields.get("description"), KeywordField):
        raise ValueError("Declare description as a TextField.")
    relations = _relations(model, index)

    declared: dict[str, TextField | StoredField] = {**fields, **stored}
    if index.synchronization == "outbox":
        outbox_columns = _outbox_columns(opts, relations, declared, index)
        return Definition(
            model,
            index,
            () if outbox_columns is None else outbox_columns,
            relations,
            _access(opts, relations, index),
            column_guarded=outbox_columns is not None,
        )

    columns = []
    for name, field in declared.items():
        relation_name = _relation_name(relations, field.source, name)
        source = _resolve(opts, relations, relation_name, field.source)
        last = field.source.rpartition("__")[2]
        if not source.concrete or (source.is_relation and last != source.attname):
            raise ValueError(f"{field.source!r} must resolve to a scalar database column.")
        target = source.target_field if source.is_relation else source
        if source.generated or not isinstance(
            target,
            (
                models.CharField,
                models.TextField,
                models.IntegerField,
                models.UUIDField,
                models.BooleanField,
                models.DecimalField,
                models.GenericIPAddressField,
            ),
        ):
            raise ValueError(
                f"{field.source!r} has no supported SQL text representation. Use an outbox."
            )
        address = isinstance(target, models.GenericIPAddressField)
        columns.append(Column(field, name, source.column, relation_name, address))
    return Definition(model, index, tuple(columns), relations, _access(opts, relations, index))


def _outbox_columns(opts, relations, declared, index):
    """Columns a default outbox render() reads, or None if it may read other columns."""
    columns = []
    guardable = type(index).render is SearchIndex.render
    for name, field in declared.items():
        # Always validate that every declared field's relation path is in dependencies.
        relation_name = _relation_name(relations, field.source, name)
        if not guardable:
            continue
        try:
            source = _resolve(opts, relations, relation_name, field.source)
        except FieldDoesNotExist:
            guardable = False
            continue
        last = field.source.rpartition("__")[2]
        if (
            not source.concrete
            or (source.is_relation and last != source.attname)
            or source.generated
        ):
            guardable = False
            continue
        columns.append(Column(field, name, source.column, relation_name))
    return tuple(columns) if guardable else None


def _relation_name(relations, path, name):
    """The declared relation path a field source reads through, or None for the root."""
    relation_name = path.rpartition("__")[0] or None
    if relation_name is not None and relation_name not in relations:
        raise ValueError(f"Declare relational dependency {relation_name!r} for {name!r}.")
    return relation_name


def _resolve(opts, relations, relation_name, path):
    """The model field a source ends at. Reverse relations have no column and fail the
    concrete checks of the callers."""
    last = path.rpartition("__")[2]
    opts_for_field = relations[relation_name].related_model._meta if relation_name else opts
    source: Any = opts_for_field.pk if last == "pk" else opts_for_field.get_field(last)
    return source


def _access(opts, relations, index):
    keys = index.access_key_fields()
    if not keys:
        return ()
    if type(index).access_keys is SearchIndex.access_keys:
        raise ValueError("An index that declares access keys must override access_keys().")
    access = []
    for name, field in keys.items():
        for path in field.sources:
            relation_name = _relation_name(relations, path, name)
            source = _resolve(opts, relations, relation_name, path)
            target = source.target_field if source.is_relation else source
            if (
                not source.concrete
                or (source.is_relation and path.rpartition("__")[2] != source.attname)
                or source.generated
                or not isinstance(
                    target,
                    (models.CharField, models.TextField, models.IntegerField, models.UUIDField),
                )
            ):
                raise ValueError(
                    f"Access key source {path!r} must be an integer, UUID or character column."
                )
            access.append(KeyColumn(field.namespace or name, path, source.column, relation_name))
    if len(access) > 16:
        raise ValueError("Declare at most 16 access key sources per search index.")
    return tuple(access)
