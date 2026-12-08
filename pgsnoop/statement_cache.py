"""Reuse the compiled SQL of search statements across requests.

Building and compiling a tier statement from Django querysets costs about as much time as
PostgreSQL needs to run a selective one, and a typing user repeats the same statement shapes
with other text. The search plan describes in a key everything that decides a statement's
SQL text and constant parameters. On a miss it compiles the statement once with markers in
place of the request values: the search text, the IDs of results that earlier tiers already
returned, and the parameters of the compiled authorization filters. The cache keeps the SQL,
the constant parameters and the positions of the markers; every request binds its own values
to those positions. See TECHNICAL.md, "Statement cache", for why this yields exactly the
statement a fresh compilation would.
"""

import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from .statements import Statement

DEFAULT_SIZE = 512


class Uncacheable(Exception):
    """A statement whose SQL could depend on request values in a way the key cannot see."""


class Copied(Uncacheable):
    """A request string also appears where no marker is, maybe by coincidence, so this one
    compilation cannot become a template."""


class Slot:
    """A query parameter compiled in place of a request value, such as a policy parameter."""

    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"Slot({self.name!r})"


class SlotText(str):
    """A request string, such as the search text, that keeps its slot through compilation.

    It is the string itself for every operation, so strategies make the same decisions with
    it; only parameters that are this exact object, not copies or derived strings, are bound
    to the request's value.
    """

    name: Any

    def __new__(cls, value, name):
        text = super().__new__(cls, value)
        text.name = name
        return text


_MARKERS = (Slot, SlotText)


@dataclass(frozen=True, slots=True)
class Template:
    statement: Statement | None
    slots: tuple[tuple[int, Any], ...] = ()

    def bind(self, values):
        statement = self.statement
        if statement is None or not self.slots:
            return statement
        params = list(statement.params)
        for position, name in self.slots:
            params[position] = values[name]
        return replace(statement, params=tuple(params))


UNCACHEABLE = Template(None)


def template(statement, strings, *, text=None):
    """Split a statement compiled with markers into SQL, constants and slot positions.

    `strings` are the request's marked string values. A constant parameter equal to one of
    them is a copy the markers did not follow, so the statement is not cached. With `text`,
    for strategies outside pgsnoop, neither is a statement whose SQL or constants contain it.
    """
    if statement is None:
        return Template(None)
    params = list(statement.params)
    slots = []
    for position, param in enumerate(params):
        if type(param) in _MARKERS:
            slots.append((position, param.name))
            params[position] = None
        elif isinstance(param, str) and (param in strings or (text and text in param)):
            raise Copied
    if text and text in statement.sql:
        raise Copied
    return Template(replace(statement, params=tuple(params)), tuple(slots))


def verify(cached, fresh):
    """Raise AssertionError unless a cached statement is the freshly compiled one."""
    if (cached is None) != (fresh is None):
        raise AssertionError(f"Cached statement {cached!r} differs from {fresh!r}.")
    if cached is None:
        return
    same = (
        cached.sql == fresh.sql
        and cached.scoped == fresh.scoped
        and len(cached.params) == len(fresh.params)
        and all(
            type(a) is type(b) and a == b for a, b in zip(cached.params, fresh.params, strict=True)
        )
    )
    if not same:
        raise AssertionError(
            f"Cached statement differs from fresh compilation:\n{cached.sql}\n{cached.params!r}"
            f"\n{fresh.sql}\n{fresh.params!r}"
        )


def configuration():
    """The configured cache size and whether to verify cached statements.

    `PGSNOOP_STATEMENT_CACHE_VERIFY`, for tests, compiles every cached statement again and
    raises AssertionError if the SQL or parameters differ.
    """
    size = getattr(settings, "PGSNOOP_STATEMENT_CACHE_SIZE", DEFAULT_SIZE)
    if type(size) is not int or size < 0:
        raise ImproperlyConfigured("PGSNOOP_STATEMENT_CACHE_SIZE must be an integer >= 0.")
    return size, getattr(settings, "PGSNOOP_STATEMENT_CACHE_VERIFY", False) is True


class StatementCache:
    """A thread-safe LRU mapping of statement keys to templates, shared by all searches of
    the process."""

    def __init__(self):
        self._entries: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                if entry is not UNCACHEABLE:
                    self.hits += 1
            return entry

    def put(self, key, entry, size):
        with self._lock:
            if entry is not UNCACHEABLE:
                self.misses += 1
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > size:
                self._entries.popitem(last=False)

    def clear(self):
        with self._lock:
            self._entries.clear()
            self.hits = self.misses = 0

    def info(self):
        """Hits, misses and entries since the process started or the cache was cleared."""
        with self._lock:
            return {"hits": self.hits, "misses": self.misses, "entries": len(self._entries)}


cache = StatementCache()
