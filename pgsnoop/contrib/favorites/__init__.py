"""Search favourites: objects a user saved, listed in their order with current data.

Add ``"pgsnoop.contrib.favorites"`` to ``INSTALLED_APPS`` and migrate. A favourite is a
``(target, object_id)`` pair. The target is a registered model label such as
``"customers.customer"``, a provider key, or a name listed in
``PGSNOOP_FAVORITES["targets"]``, for example ``"page"`` for application routes::

    from pgsnoop.contrib.favorites import favorites, save_favorites

    save_favorites(user, [("customers.customer", "42"), ("page", "/monitoring")])
    for favorite in favorites(user, context=context):
        ...

``favorites()`` reads model favourites through ``search.lookup()``: they come back with the
object's current title and metadata, and only while the context may see the object. Other
targets come back as saved. ``PGSNOOP_FAVORITES["max"]`` caps the number per user (50).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import DEFAULT_DB_ALIAS, transaction

from pgsnoop import SearchContext, SearchRegistry, SearchResult, search

__all__ = ["Favorite", "afavorites", "asave_favorites", "favorites", "save_favorites"]

MAX_OBJECT_ID_LENGTH = 255
# search.lookup() reads at most this many references at once.
MAX_FAVORITES = 200


@dataclass(frozen=True, slots=True)
class Favorite:
    """A saved favourite. ``result`` holds the current search result of a model favourite."""

    target: str
    object_id: str
    result: SearchResult | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "object_id": self.object_id,
            "result": None if self.result is None else self.result.as_dict(),
        }


def _options() -> tuple[int, frozenset[str]]:
    options = getattr(settings, "PGSNOOP_FAVORITES", {})
    if unknown := set(options) - {"max", "targets"}:
        raise ImproperlyConfigured(f"Unknown PGSNOOP_FAVORITES options: {sorted(unknown)}.")
    limit = options.get("max", 50)
    if type(limit) is not int or not 1 <= limit <= MAX_FAVORITES:
        raise ImproperlyConfigured(f"PGSNOOP_FAVORITES['max'] must be 1 to {MAX_FAVORITES}.")
    return limit, frozenset(options.get("targets", ()))


def _labels(registry: SearchRegistry) -> set[str]:
    return {model._meta.label_lower for model in registry.indexes}


def _checked(references: Iterable[tuple[str, str]], registry: SearchRegistry) -> list:
    limit, extra = _options()
    labels, other = _labels(registry), extra | set(registry.providers)
    checked: list[tuple[str, str]] = []
    for target, object_id in references:
        if not isinstance(target, str) or not isinstance(object_id, str):
            raise ValidationError("A favourite is a pair of strings: target and object ID.")
        if target not in labels and target not in other:
            raise ValidationError(f"Unknown favourite target {target!r}.")
        if not 0 < len(object_id) <= MAX_OBJECT_ID_LENGTH:
            raise ValidationError(f"Object IDs have 1 to {MAX_OBJECT_ID_LENGTH} characters.")
        if (target, object_id) in checked:
            raise ValidationError("Favourites must not repeat.")
        if len(checked) == limit:
            raise ValidationError(f"Save at most {limit} favourites.")
        checked.append((target, object_id))
    return checked


def _user_id(user) -> object:
    if user is None or not user.is_authenticated:
        raise ValueError("Favourites belong to an authenticated user.")
    return user.pk


def save_favorites(
    user,
    references: Iterable[tuple[str, str]],
    *,
    registry: SearchRegistry = search,
    using: str = DEFAULT_DB_ALIAS,
) -> None:
    """Replace the user's favourites with ``references``, in this order.

    Raises ``ValidationError`` for unknown targets, empty or overlong IDs, repeats, or more
    favourites than allowed. Whether the user may see an object is checked when listing.
    """
    from .models import SearchFavorite

    user_id = _user_id(user)
    checked = _checked(references, registry)
    with transaction.atomic(using=using):
        SearchFavorite.objects.using(using).filter(user_id=user_id).delete()
        SearchFavorite.objects.using(using).bulk_create(
            SearchFavorite(user_id=user_id, target=target, object_id=object_id, position=position)
            for position, (target, object_id) in enumerate(checked)
        )


async def asave_favorites(
    user,
    references: Iterable[tuple[str, str]],
    *,
    registry: SearchRegistry = search,
    using: str = DEFAULT_DB_ALIAS,
) -> None:
    """Async ``save_favorites()``."""
    await sync_to_async(save_favorites)(user, list(references), registry=registry, using=using)


def _saved(user_id, using):
    from .models import SearchFavorite

    return (
        SearchFavorite.objects.using(using)
        .filter(user_id=user_id)
        .order_by("position")
        .values_list("target", "object_id")
    )


def _listed(saved, found, registry) -> list[Favorite]:
    _, extra = _options()
    labels, other = _labels(registry), extra | set(registry.providers)
    by_reference = {(result.model._meta.label_lower, result.object_id): result for result in found}
    listed = []
    for target, object_id in saved:
        if target in labels:
            if (result := by_reference.get((target, object_id))) is not None:
                listed.append(Favorite(target, object_id, result))
        elif target in other:
            listed.append(Favorite(target, object_id))
    return listed


def _model_references(saved, registry):
    labels = _labels(registry)
    return [(target, object_id) for target, object_id in saved if target in labels]


def favorites(
    user,
    *,
    context: SearchContext,
    registry: SearchRegistry = search,
    using: str = DEFAULT_DB_ALIAS,
) -> list[Favorite]:
    """The user's favourites in their saved order. Model favourites carry their current search
    result; objects the context may not see, deleted objects and unregistered targets are left
    out but stay saved. Raises ``LookupTimeout`` like ``search.lookup()``."""
    saved = list(_saved(_user_id(user), using))
    found = registry.lookup(references=_model_references(saved, registry), context=context)
    return _listed(saved, found, registry)


async def afavorites(
    user,
    *,
    context: SearchContext,
    registry: SearchRegistry = search,
    using: str = DEFAULT_DB_ALIAS,
) -> list[Favorite]:
    """Async ``favorites()``."""
    saved = [row async for row in _saved(_user_id(user), using)]
    found = await registry.alookup(references=_model_references(saved, registry), context=context)
    return _listed(saved, found, registry)
