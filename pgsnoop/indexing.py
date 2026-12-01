"""Validate declarative rules and resolve them to concrete database columns."""

from dataclasses import dataclass

from django.db import models

from .fields import KeywordField, TextField
from .registry import SearchIndex


@dataclass(frozen=True, slots=True)
class Column:
    field: TextField
    name: str
    column: str
    relation: str | None = None
    # inet columns render as the bare address, matching str() of the Python value.
    address: bool = False


@dataclass(frozen=True, slots=True)
class Definition:
    model: type[models.Model]
    index: SearchIndex
    columns: tuple[Column, ...]
    relations: dict[str, models.ForeignKey]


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
    if len(fields) > 32:
        raise ValueError("Declare at most 32 fields per search index.")
    if "title" not in fields or isinstance(fields["title"], KeywordField):
        raise ValueError("Declare title as a TextField.")
    if isinstance(fields.get("description"), KeywordField):
        raise ValueError("Declare description as a TextField.")
    relations = {}
    for name in index.dependencies:
        relation = opts.get_field(name)
        if (
            not isinstance(relation, models.ForeignKey)
            or not relation.concrete
            or not relation.db_constraint
            or relation.related_model is model
            or relation.related_model._meta.proxy
            or relation.related_model._meta.parents
            or not relation.related_model._meta.managed
        ):
            raise ValueError(
                f"{name!r} must be a constrained forward foreign key to another managed table."
            )
        relations[name] = relation

    columns = []
    for name, field in fields.items():
        path = field.source.split("__")
        if index.synchronization == "outbox":
            if len(path) > 1 and path[0] not in relations:
                raise ValueError(f"Declare relational dependency {path[0]!r} for {name!r}.")
            if len(path) > 2:
                raise ValueError(
                    "Automatic synchronization supports one forward relation per field."
                )
            continue
        if len(path) > 2:
            raise ValueError("SQL fields support only local columns and one-hop foreign keys.")
        opts_for_field = opts
        relation_name = None
        if len(path) == 2:
            relation_name = path[0]
            if relation_name not in relations:
                raise ValueError(f"Declare relational dependency {relation_name!r} for {name!r}.")
            opts_for_field = relations[relation_name].related_model._meta
        source = opts_for_field.pk if path[-1] == "pk" else opts_for_field.get_field(path[-1])
        if not source.concrete or (source.is_relation and path[-1] != source.attname):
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
    return Definition(model, index, tuple(columns), relations)
