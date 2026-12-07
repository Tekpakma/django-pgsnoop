"""The search time budget running out while results are hydrated."""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from time import monotonic
from unittest.mock import patch

import psycopg
from asgiref.sync import sync_to_async
from django.db import connection, connections, transaction
from django.test import TransactionTestCase

from pgsnoop import SearchContext, SearchOptions, search
from pgsnoop.aio import aclose
from pgsnoop.statements import instances_statement

from .catalog.models import Contract, Customer
from .test_async import closing_pools, mode
from .test_binding import server_side_binding, session_state
from .test_cancellation import loop_pool
from .test_cancellation import session_state as async_session_state

CONTEXT = SearchContext(attributes={"principal": 1})
OPTIONS = SearchOptions(timeout_ms=1000, jit=False, work_mem_kb=2048)
ARGUMENTS = {"query": "harbor", "context": CONTEXT, "models": [Customer, Contract]}


@contextmanager
def slow_hydration(seconds=5):
    """Hydration statements sleep in PostgreSQL until the statement timeout cancels them."""

    def build(queryset):
        statement = instances_statement(queryset)
        return replace(
            statement,
            sql=f"SELECT pgsnoop_slow.* FROM ({statement.sql}) AS pgsnoop_slow, pg_sleep(%s)",
            params=(*statement.params, seconds),
        )

    with patch("pgsnoop.engine.instances_statement", side_effect=build) as built:
        yield built


@contextmanager
def budget_spent_after_first_hydration():
    """The budget runs out once the first model's instances have been fetched."""
    spent = False

    def build(queryset):
        nonlocal spent
        spent = True
        return instances_statement(queryset)

    def clock():
        return monotonic() + (3600 if spent else 0)

    with ExitStack() as stack:
        built = stack.enter_context(patch("pgsnoop.engine.instances_statement", side_effect=build))
        stack.enter_context(patch("pgsnoop.engine.monotonic", side_effect=clock))
        yield built


SITUATIONS = {"slow statement": slow_hydration, "spent budget": budget_spent_after_first_hydration}


class HydrationBudgetTests(TransactionTestCase):
    databases = {"default", "server_binding"}

    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(server_side_binding())
        super().setUpClass()

    def setUp(self):
        self.depot = Customer.objects.create(name="Harbor depot", owner=1, business_id="HB-1")
        self.dock = Customer.objects.create(name="Harbor dock", owner=1, business_id="HB-2")
        self.terms = Contract.objects.create(title="Harbor terms", owner=1, number="HB-3")
        self.hidden = Customer.objects.create(name="Harbor secret", owner=8, business_id="HB-4")
        self.foreign = Contract.objects.create(title="Harbor lease", owner=8, number="HB-5")
        self.visible = {
            (type(row), str(row.pk)): row for row in (self.depot, self.dock, self.terms)
        }

    def expected(self, using="default"):
        response = search.search_response(**ARGUMENTS, options=OPTIONS, using=using)
        self.assertTrue(response.complete)
        self.assertEqual(
            {(hit.model, hit.object_id) for hit in response.results}, set(self.visible)
        )
        return response.results

    def assert_incomplete_and_authorized(self, response, expected):
        self.assertFalse(response.complete)
        # The ranked results stay, in order and authorized, possibly without instances.
        self.assertEqual(
            [(hit.model, hit.object_id, hit.tier) for hit in response.results],
            [(hit.model, hit.object_id, hit.tier) for hit in expected],
        )
        for hit in response.results:
            self.assertIn(hit.instance, (None, self.visible[(hit.model, hit.object_id)]))

    def test_hydration_out_of_time_outside_a_transaction(self):
        for alias in ("default", "server_binding"):
            database = connections[alias]
            expected = self.expected(alias)
            before = session_state(database)
            for name, situation in SITUATIONS.items():
                with self.subTest(alias=alias, situation=name), situation() as built:
                    response = search.search_response(
                        **ARGUMENTS, options=OPTIONS, using=alias, hydrate=True
                    )
                    built.assert_called()
                    self.assert_incomplete_and_authorized(response, expected)
                    self.assertFalse(database.in_atomic_block)
                    self.assertEqual(
                        database.connection.info.transaction_status,
                        psycopg.pq.TransactionStatus.IDLE,
                    )
                    self.assertEqual(session_state(database), before)
            hydrated = search.search(**ARGUMENTS, options=OPTIONS, using=alias, hydrate=True)
            self.assertEqual(
                [hit.instance for hit in hydrated],
                [self.visible[(hit.model, hit.object_id)] for hit in expected],
            )

    def test_hydration_out_of_time_inside_the_callers_transaction(self):
        expected = self.expected()
        for name, situation in SITUATIONS.items():
            with (
                self.subTest(situation=name),
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute("SET LOCAL statement_timeout = '30s'")
                cursor.execute("SET LOCAL work_mem = '1MB'")
                with situation():
                    response = search.search_response(**ARGUMENTS, options=OPTIONS, hydrate=True)
                self.assert_incomplete_and_authorized(response, expected)
                # The caller's transaction is usable and keeps its own settings.
                cursor.execute("SHOW statement_timeout")
                self.assertEqual(cursor.fetchone()[0], "30s")
                cursor.execute("SHOW work_mem")
                self.assertEqual(cursor.fetchone()[0], "1MB")
                self.assertEqual(Customer.objects.count(), 3)

    @closing_pools
    async def test_async_hydration_out_of_time(self):
        expected = await sync_to_async(self.expected)()
        for name in ("combined", "transaction"):
            await aclose()
            for situation_name, situation in SITUATIONS.items():
                with self.subTest(mode=name, situation=situation_name), mode(name):
                    with situation() as built:
                        response = await search.asearch_response(
                            **ARGUMENTS, options=OPTIONS, hydrate=True
                        )
                    built.assert_called()
                    self.assert_incomplete_and_authorized(response, expected)
                    ((pooled, _),) = loop_pool().idle
                    self.assertEqual(
                        pooled.info.transaction_status, psycopg.pq.TransactionStatus.IDLE
                    )
                    self.assertEqual(
                        await async_session_state(pooled), await self.server_defaults()
                    )
                    hydrated = await search.asearch(**ARGUMENTS, options=OPTIONS, hydrate=True)
                    self.assertEqual(
                        [hit.instance for hit in hydrated],
                        [self.visible[(hit.model, hit.object_id)] for hit in expected],
                    )

    async def server_defaults(self):
        return await sync_to_async(session_state)(connection)
