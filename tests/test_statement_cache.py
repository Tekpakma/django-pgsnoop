"""The statement cache must yield exactly the statements a fresh compilation yields.

The test settings set PGSNOOP_STATEMENT_CACHE_VERIFY, so every statement taken from the cache
anywhere in the suite is compiled again and compared. These tests also run each search with
the cache disabled and twice with it enabled, and compare every statement's SQL and parameters
and the responses across many query shapes, options and users, including randomized ones.
"""

import asyncio
import inspect
import random
import threading
from dataclasses import dataclass
from unittest.mock import patch

import psycopg
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import BooleanField, Q, Value
from django.db.models.expressions import RawSQL
from django.test import TestCase, TransactionTestCase, override_settings

from pgsnoop import SearchContext, SearchOptions, search, statement_cache
from pgsnoop import aio as aio_module
from pgsnoop import engine as engine_module
from pgsnoop.aio import aclose
from pgsnoop.observability import SearchStats, _attributes, search_completed
from pgsnoop.outbox import drain
from pgsnoop.statements import Statement
from pgsnoop.strategies import (
    DEFAULT_STRATEGIES,
    FullTextMatch,
    FullTextPrefixMatch,
    FuzzyMatch,
    IdentifierMatch,
    Match,
    TitleMatch,
)

from .catalog.models import (
    Address,
    Article,
    Contract,
    Customer,
    Group,
    Network,
    Permission,
    Pool,
    Server,
    Stack,
    Subnet,
    VirtualAddress,
)

KEYED = [Network, Subnet, Server, Address, Pool, VirtualAddress]
OPTIONS = SearchOptions(timeout_ms=60_000, fuzzy_supplement_timeout_ms=None)


@dataclass(frozen=True)
class DescriptionMatch:
    """A custom strategy that opts in: the text reaches the SQL unchanged."""

    tier: int = 45

    def match(self, query, documents, *, limit):
        return Match(Q(description__iexact=query.text), Value(0.0))

    def statement_cache_key(self, query):
        return ()


@dataclass(frozen=True)
class ContainsMatch:
    """Opts in, but derives a pattern from the text, so its statements are not cached."""

    tier: int = 46

    def match(self, query, documents, *, limit):
        return Match(Q(title__icontains=query.text), Value(0.0))

    def statement_cache_key(self, query):
        return ()


@dataclass(frozen=True)
class DocumentsMatch:
    """Opts in, but embeds the authorized documents, so its statements are not cached."""

    tier: int = 47

    def match(self, query, documents, *, limit):
        titled = documents.filter(title__iexact=query.text).values("pk")
        return Match(Q(pk__in=titled), Value(0.0))

    def statement_cache_key(self, query):
        return ()


@dataclass(frozen=True)
class InlineMatch:
    """Opts in, but writes the text into the SQL, so its statements are not cached."""

    tier: int = 49

    def match(self, query, documents, *, limit):
        literal = query.text.replace("'", "''")
        return Match(Q(RawSQL(f"title = '{literal}'", (), BooleanField())), Value(0.0))

    def statement_cache_key(self, query):
        return ()


@dataclass(frozen=True)
class PlainTextMatch:
    """Opts in, but applies only to plain strings, so its statements are not cached."""

    tier: int = 50

    def match(self, query, documents, *, limit):
        if type(query.text) is not str:
            return None
        return Match(Q(title=query.text), Value(0.0))

    def statement_cache_key(self, query):
        return ()


@dataclass(frozen=True)
class WordsMatch:
    """Does not opt in: its SQL depends on the number of words."""

    tier: int = 48

    def match(self, query, documents, *, limit):
        predicate = Q()
        for word in query.text.split():
            predicate &= Q(searchable_text__contains=word)
        return Match(predicate, Value(0.0))


STRATEGY_SETS = [
    None,
    (*DEFAULT_STRATEGIES, FullTextPrefixMatch()),
    (*DEFAULT_STRATEGIES[:-1], FuzzyMatch(fallback_only=True), FullTextPrefixMatch(min_length=3)),
    (*DEFAULT_STRATEGIES[:-1], FullTextPrefixMatch(fallback_only=True), FuzzyMatch(min_length=3)),
    (IdentifierMatch(stop_on_unique=True), *DEFAULT_STRATEGIES[1:]),
    (IdentifierMatch(prefix=True),),
    (TitleMatch(prefix=True), FullTextMatch(weights=(0.2, 0.2, 0.5, 1.0))),
    (FuzzyMatch(whole_word_fallback=False), FuzzyMatch(min_length=2)),
    (*DEFAULT_STRATEGIES, DescriptionMatch(), ContainsMatch(), DocumentsMatch(), WordsMatch()),
]

QUERIES = [
    "NORDWIND",
    "nordwind",
    "NORDWIND-0",
    "Nordwind Shipping",
    "nordwind sh",
    "freight nordwind",
    "north sea",
    "nordwiind",
    "nordwnd",
    "northernn",
    "cx",
    "CX-01",
    "c",
    "10.1",
    "10.1.1.2",
    "edge",
    "edge srv",
    "edge server alpha",
    "srv hamburg",
    "zzqx quasar",
    "quasarzz",
    "GrÃ¼ÃŸe straÃŸe",
    "o'brien & co",
    "catalog.customer",
]


def record(module):
    """Patch a runner's _perform() to keep (sql, params) of every statement it runs."""
    statements = []
    original = module._perform

    def perform(operation, *args):
        if isinstance(operation, Statement):
            statements.append((operation.sql, operation.params, operation.optional_timeout_ms))
        return original(operation, *args)

    async def aperform(operation, *args):
        if isinstance(operation, Statement):
            statements.append((operation.sql, operation.params, operation.optional_timeout_ms))
        return await original(operation, *args)

    function = aperform if inspect.iscoroutinefunction(original) else perform
    return patch.object(module, "_perform", function), statements


def outcome(response):
    return (
        response.complete,
        [
            (
                result.model,
                result.provider,
                result.object_id,
                int(result.tier),
                round(result.score, 9),
                result.title,
                dict(result.metadata),
                None if result.instance is None else result.instance.pk,
            )
            for result in response.results
        ],
    )


def inventory():
    groups = [Group.objects.create(name=f"group {n}") for n in range(3)]
    stacks = [Stack.objects.create(name=f"stack {n}", group=groups[n % 3]) for n in range(4)]
    names = ["alpha", "hamburg", "frankfurt", "nordwind"]
    servers = [
        Server.objects.create(name=f"edge srv{n} {names[n % 4]}", stack=stacks[n % 4])
        for n in range(12)
    ]
    networks = [
        Network.objects.create(name=f"edge network {names[n % 4]}", group=groups[n % 3])
        for n in range(4)
    ]
    subnets = [
        Subnet.objects.create(name=f"edge subnet {n}", network=networks[n % 4]) for n in range(6)
    ]
    for n in range(30):
        Address.objects.create(
            address=f"10.1.{n % 3}.{n}",
            server=servers[n % 12] if n % 5 else None,
            subnet=subnets[n % 6] if n % 3 == 0 else None,
        )
    pools = [Pool.objects.create(name=f"edge pool {n}", subnet=subnets[n % 6]) for n in range(5)]
    for n in range(8):
        VirtualAddress.objects.create(name=f"edge vip {names[n % 4]}", pool=pools[n % 5])
    return groups, stacks


def catalog():
    def customer(name, business_id="", owner=1, **fields):
        return Customer.objects.create(name=name, business_id=business_id, owner=owner, **fields)

    customer("Northern Shipping", "NORDWIND", alternate_id="Nordwind")
    customer("Southern Lines", "NORDWIND-001")
    customer("Nordwind", "876")
    customer("Nordwind Shipping", "777", description="Nordwind Shipping")
    customer("Importer", description="north sea nordwind bulk freight")
    customer("Old Nordwiind")
    customer("Northernn Freight", description="catalog.customer")
    shared = customer("Shared Nordwind", "CX-099", owner=5)
    Permission.objects.create(principal=2, customer=shared)
    for n in range(25):
        customer(f"Edge customer {n}", f"CX-{n:03}", owner=1 + n % 2, alternate_id=f"cx{n}")
    Contract.objects.create(title="Nordwind", owner=1, number="888")
    for n in range(12):
        Contract.objects.create(
            title=f"Edge contract {n} freight", owner=1 + n % 2, number=f"CO-{n}",
            address=f"10.1.9.{n}",
        )  # fmt: skip
    for n in range(4):
        Article.objects.create(owner=1, name=f"Edge article {n}", body="north sea freight")


def contexts(groups, stacks):
    g = [group.pk for group in groups]
    return [
        SearchContext(attributes={"principal": 1, "groups": [g[0]]}),
        SearchContext(attributes={"principal": 2, "groups": [g[0], g[1]]}),
        SearchContext(attributes={"principal": 1, "groups": None}),
        SearchContext(attributes={"principal": 1, "groups": g, "group": g[1]}),
        SearchContext(attributes={"principal": 7, "groups": []}),
    ]


class Harness:
    def compare(self, **arguments):
        """Run a search without the cache and twice with it; the statements and responses
        must be identical."""
        arguments.setdefault("options", OPTIONS)
        runs = []
        for size in (0, statement_cache.DEFAULT_SIZE, statement_cache.DEFAULT_SIZE):
            engine_module._large_scopes.clear()
            recorder, statements = record(engine_module)
            with override_settings(PGSNOOP_STATEMENT_CACHE_SIZE=size), recorder:
                response = search.search_response(**arguments)
            runs.append((statements, outcome(response)))
        fresh, *cached = runs
        for run in cached:
            self.assertEqual(len(run[0]), len(fresh[0]))
            for (sql, params, timeout), (expected_sql, expected_params, expected_timeout) in zip(
                run[0], fresh[0], strict=True
            ):
                self.assertEqual(sql, expected_sql)
                self.assertEqual(params, expected_params)
                self.assertEqual([type(p) for p in params], [type(p) for p in expected_params])
                self.assertEqual(timeout, expected_timeout)
            self.assertEqual(run[1], fresh[1])
        return fresh[1]


class StatementCacheTests(Harness, TestCase):
    @classmethod
    def setUpTestData(cls):
        catalog()
        cls.groups, cls.stacks = inventory()
        drain()
        cls.contexts = contexts(cls.groups, cls.stacks)

    def setUp(self):
        statement_cache.cache.clear()

    def test_every_query_shape_and_user_matches_fresh_compilation(self):
        for query in QUERIES:
            for ctx in self.contexts:
                with self.subTest(query=query, context=ctx.attributes):
                    self.compare(query=query, context=ctx)
        self.assertGreater(statement_cache.cache.info()["hits"], 0)

    def test_strategies_models_filters_limits_and_hydration_match_fresh_compilation(self):
        model_sets = [
            None,
            [Customer, Contract],
            KEYED,
            [Customer, Address, Server],
            [Address],
            [Article, Contract],
        ]
        filter_sets = [
            None,
            {Customer: Customer.objects.filter(owner=1)},
            {Address: Address.objects.exclude(server=None)},
        ]
        for strategies in STRATEGY_SETS:
            for models in model_sets:
                for filters in filter_sets:
                    if filters and models is not None and not filters.keys() & set(models):
                        continue
                    for query in ("nordwind", "edge s", "cx", "10.1.1", "freight nordwind"):
                        arguments = {
                            "query": query,
                            "context": self.contexts[(len(query) + len(models or ())) % 5],
                            "models": models,
                            "filters": filters,
                            "strategies": strategies,
                            "limit": (1, 3, 20)[len(query) % 3],
                            "hydrate": query == "nordwind",
                        }
                        with self.subTest(**{k: str(v) for k, v in arguments.items()}):
                            self.compare(**arguments)

    def test_randomized_searches_match_fresh_compilation(self):
        generator = random.Random(20261208)
        words = [
            "nordwind", "nord", "no", "n", "freight", "edge", "srv", "srv1", "hamburg", "alpha",
            "network", "pool", "vip", "cx", "CX-0", "CX-01", "10.1", "10.1.2", "10.1.2.5",
            "north", "sea", "shipping", "nordwnd", "frankfrt", "zz", "quasar", "co-1", "Ã¼",
        ]  # fmt: skip
        model_sets = [None, [Customer, Contract], KEYED, [Customer, *KEYED], [Server, Address]]
        for number in range(120):
            query = " ".join(generator.choice(words) for _ in range(generator.randint(1, 3)))
            models = generator.choice(model_sets)
            filters = None
            if generator.random() < 0.3:
                filters = {Customer: Customer.objects.filter(owner__in=[1, 5])}
                if models is not None and Customer not in models:
                    filters = {Address: Address.objects.filter(subnet=None)}
                    if Address not in models:
                        filters = None
            arguments = {
                "query": query,
                "context": generator.choice(self.contexts),
                "models": models,
                "filters": filters,
                "strategies": generator.choice(STRATEGY_SETS),
                "limit": generator.choice([1, 2, 5, 20]),
                "hydrate": generator.random() < 0.2,
            }
            with self.subTest(number=number, query=query):
                self.compare(**arguments)

    def test_scope_first_probe_and_large_scope_fallback_match_fresh_compilation(self):
        ctx = self.contexts[0]
        for limit in (1, 128):
            with patch("pgsnoop.scope_first._SCOPE_LIMIT", limit):
                for query in ("freight nordwind", "edge freight", "north shipping"):
                    with self.subTest(limit=limit, query=query):
                        self.compare(query=query, context=ctx, models=[Customer, Contract])

    def test_hits_bind_the_values_of_each_request(self):
        ctx = self.contexts[2]
        first = self.compare(query="edge srv", context=ctx, models=KEYED, limit=3)
        hits = statement_cache.cache.info()["hits"]
        second = self.compare(query="edge pool", context=ctx, models=KEYED, limit=3)
        self.assertGreater(statement_cache.cache.info()["hits"], hits)
        self.assertNotEqual(first, second)

    def test_stats_count_hits_and_misses(self):
        seen = []

        def receive(sender, stats, **kwargs):
            seen.append(stats)

        search_completed.connect(receive)
        try:
            for _ in range(2):
                search.search(query="zzqx quasar", context=self.contexts[0], options=OPTIONS)
        finally:
            search_completed.disconnect(receive)
        first, second = seen
        self.assertEqual(first.statement_cache_hits, 0)
        self.assertGreater(first.statement_cache_misses, 0)
        self.assertEqual(second.statement_cache_hits, first.statement_cache_misses)
        self.assertEqual(second.statement_cache_misses, 0)
        attributes = _attributes(second)
        self.assertEqual(attributes["pgsnoop.statement_cache.hits"], second.statement_cache_hits)
        self.assertNotIn("pgsnoop.statement_cache.hits", _attributes(SearchStats()))

    def test_size_zero_disables_the_cache_and_the_cache_stays_bounded(self):
        with override_settings(PGSNOOP_STATEMENT_CACHE_SIZE=0):
            search.search(query="nordwind", context=self.contexts[0], options=OPTIONS)
        self.assertEqual(statement_cache.cache.info(), {"hits": 0, "misses": 0, "entries": 0})
        with override_settings(PGSNOOP_STATEMENT_CACHE_SIZE=2):
            search.search(query="zzqx quasar", context=self.contexts[0], options=OPTIONS)
        self.assertEqual(statement_cache.cache.info()["entries"], 2)
        for size in (-1, "1", None, True):
            with override_settings(PGSNOOP_STATEMENT_CACHE_SIZE=size), self.subTest(size=size):
                with self.assertRaises(ImproperlyConfigured):
                    search.search(query="nordwind", context=self.contexts[0])

    def test_custom_strategies_are_cached_only_when_their_sql_cannot_vary(self):
        def misses(strategy):
            statement_cache.cache.clear()
            seen = []

            def collect(sender, stats, **kwargs):
                seen.append(stats.statement_cache_misses)

            search_completed.connect(collect)
            try:
                self.compare(
                    query="Nordwind Shipping",
                    context=self.contexts[0],
                    models=[Customer],
                    strategies=[strategy],
                )
            finally:
                search_completed.disconnect(collect)
            return seen

        self.assertEqual(misses(DescriptionMatch()), [0, 1, 0])
        for strategy in (
            ContainsMatch(),
            DocumentsMatch(),
            WordsMatch(),
            InlineMatch(),
            PlainTextMatch(),
        ):
            with self.subTest(strategy=type(strategy).__name__):
                self.assertEqual(misses(strategy), [0, 0, 0])

    def test_unhashable_configuration_and_texts_that_equal_constants_are_compiled(self):
        weights = FullTextMatch(weights=[0.1, 0.2, 0.4, 1.0])  # type: ignore[arg-type]
        self.compare(query="north sea", context=self.contexts[0], strategies=[weights])
        # The text equals a model label, a constant of the tier statements.
        self.compare(query="catalog.customer", context=self.contexts[0], models=[Customer])
        self.assertEqual(statement_cache.cache.info()["entries"], 0)

    def test_policies_and_priorities_with_the_same_parameters_get_their_own_entries(self):
        index = search.indexes[Customer]
        arguments = {"query": "edge", "context": self.contexts[0]}
        by_owner = self.compare(**arguments)

        def by_key(queryset, ctx):
            principal = ctx.attributes["principal"]
            return queryset.filter(Q(pk=principal) | Q(permission__principal=principal))

        # Another policy with as many parameters.
        with patch.object(index, "scope_queryset", by_key):
            self.assertNotEqual(self.compare(**arguments), by_owner)
        with patch.object(search.indexes[Contract], "priority", -3):
            self.assertNotEqual(self.compare(**arguments), by_owner)
        self.assertEqual(self.compare(**arguments), by_owner)

    def test_entries_keep_no_values_of_the_search_that_compiled_them(self):
        secret = "Qzxv nordwind"
        search.search(query=secret, context=self.contexts[0], options=OPTIONS)
        # Without access keys, the two words use the small-scope probe.
        search.search(
            query=secret, context=self.contexts[0], models=[Customer, Contract], options=OPTIONS
        )
        search.search(query="CX-012", context=self.contexts[2], options=OPTIONS)
        ids = {str(pk) for pk in Customer.objects.values_list("pk", flat=True)}
        seen = set()

        kept_connections: list[type] = []

        def strings(value, depth=0):
            if id(value) in seen or depth > 40:
                return
            seen.add(id(value))
            if isinstance(
                value, (BaseDatabaseWrapper, psycopg.Connection, psycopg.AsyncConnection)
            ):
                kept_connections.append(type(value))
                return
            if isinstance(value, str):
                yield value
            elif isinstance(value, (tuple, list, set, frozenset)):
                for item in value:
                    yield from strings(item, depth + 1)
            elif isinstance(value, dict):
                for key, item in value.items():
                    yield from strings(key, depth + 1)
                    yield from strings(item, depth + 1)
            elif callable(value) and hasattr(value, "__closure__"):
                for cell in value.__closure__ or ():
                    yield from strings(cell.cell_contents, depth + 1)
            elif hasattr(value, "__dict__") and not isinstance(value, type):
                yield from strings(vars(value), depth + 1)
            elif hasattr(value, "__slots__"):
                for name in value.__slots__:
                    yield from strings(getattr(value, name, None), depth + 1)

        kept = set(strings(list(statement_cache.cache._entries.items())))
        self.assertFalse(kept_connections, f"Cached entries keep connections: {kept_connections}")
        self.assertGreater(len(statement_cache.cache._entries), 5)
        self.assertTrue(any("pgsnoop_scope_keys" in text for text in kept))
        self.assertFalse(secret in kept, "The search text is kept.")
        self.assertFalse("CX-012" in kept, "The search text is kept.")
        self.assertFalse(kept & ids - {"1", "2", "3"}, "Excluded IDs are kept.")

    def test_exclusions_share_one_cache_entry_regardless_of_count_or_model(self):
        # Different numbers of earlier hits across different models must reuse the same
        # cached later-tier SQL instead of multiplying cache entries.
        ctx = self.contexts[2]
        for query in ("CX-012", "nordwind", "CX-01"):
            self.compare(query=query, context=ctx, limit=5)
        seen = []

        def record(sender, stats, **kwargs):
            seen.append(stats)

        search_completed.connect(record, weak=False)
        try:
            search.search(query="CX-00", context=ctx, limit=5, options=OPTIONS)
        finally:
            search_completed.disconnect(record)
        self.assertEqual(seen[-1].statement_cache_misses, 0)
        self.assertGreater(seen[-1].statement_cache_hits, 0)

    def test_patched_strategy_methods_get_their_own_entries(self):
        ctx = self.contexts[0]
        arguments = {"query": "nordwnd", "context": ctx, "models": [Customer]}
        expected = self.compare(**arguments)
        with patch.object(FuzzyMatch, "match", return_value=Match(Q(), Value(0.5))):
            self.assertNotEqual(self.compare(**arguments), expected)
        self.assertEqual(self.compare(**arguments), expected)

    def test_verification_reports_a_differing_statement(self):
        statement = Statement("SELECT %s", ("a",), list)
        statement_cache.verify(statement, Statement("SELECT %s", ("a",), list))
        statement_cache.verify(None, None)
        self.assertEqual(repr(statement_cache.Slot(("a", 0))), "Slot(('a', 0))")
        for fresh in (
            None,
            Statement("SELECT %s", ("b",), list),
            Statement("SELECT %s ", ("a",), list),
            Statement("SELECT %s", (1,), list),
        ):
            with self.subTest(fresh=fresh), self.assertRaises(AssertionError):
                statement_cache.verify(statement, fresh)


class ConcurrentStatementCacheTests(Harness, TransactionTestCase):
    def setUp(self):
        statement_cache.cache.clear()
        catalog()
        self.groups, self.stacks = inventory()
        drain()
        self.contexts = contexts(self.groups, self.stacks)

    async def _compare_async(self, **arguments):
        arguments.setdefault("options", OPTIONS)
        runs = []
        for size in (0, statement_cache.DEFAULT_SIZE, statement_cache.DEFAULT_SIZE):
            engine_module._large_scopes.clear()
            recorder, statements = record(aio_module)
            with override_settings(PGSNOOP_STATEMENT_CACHE_SIZE=size), recorder:
                response = await search.asearch_response(**arguments)
            runs.append((statements, outcome(response)))
        fresh, *cached = runs
        for run in cached:
            self.assertEqual([s[:2] for s in run[0]], [s[:2] for s in fresh[0]])
            self.assertEqual(run[1], fresh[1])
        return fresh[1]

    def test_async_searches_match_fresh_compilation(self):
        cases = [
            {"query": query, "context": ctx, "models": models}
            for query in ("nordwind", "edge srv", "cx", "freight nordwind", "nordwnd")
            for ctx in self.contexts
            for models in (None, KEYED, [Customer, Contract])
        ]
        expected = [self.compare(**arguments) for arguments in cases]

        async def run():
            try:
                return [await self._compare_async(**arguments) for arguments in cases]
            finally:
                await aclose()

        self.assertEqual(asyncio.run(run()), expected)

    def test_threads_share_the_cache(self):
        from django.db import connection

        errors = []
        expected = {
            query: [(r.model, r.object_id) for r in self.search(query)]
            for query in ("edge srv", "nordwind", "edge pool", "10.1.2")
        }

        def work(offset):
            try:
                for number in range(20):
                    query = list(expected)[(number + offset) % len(expected)]
                    found = [(r.model, r.object_id) for r in self.search(query)]
                    if found != expected[query]:
                        errors.append((query, found))
            except BaseException as error:  # pragma: no cover - reported below
                errors.append(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertGreater(statement_cache.cache.info()["hits"], 0)

    def search(self, query):
        return search.search(query=query, context=self.contexts[1], options=OPTIONS)
