"""Cancelling native async search while PostgreSQL runs one of its statements."""

import asyncio
from dataclasses import dataclass
from time import monotonic

import psycopg
from asgiref.sync import sync_to_async
from django.db import connection
from django.db.models import FloatField, Q
from django.db.models.expressions import RawSQL
from django.test import TransactionTestCase, override_settings

from pgsnoop import SearchContext, SearchOptions, search
from pgsnoop.aio import _pools, aclose
from pgsnoop.strategies import DEFAULT_STRATEGIES, Match

from .catalog.models import Customer
from .test_async import closing_pools, mode

CONTEXT = SearchContext(attributes={"principal": 1})
# Long enough that only a cancellation, not the budget, can stop a sleeping statement.
OPTIONS = SearchOptions(timeout_ms=10_000, jit=False, work_mem_kb=2048)


@dataclass(frozen=True)
class Sleep:
    """A strategy whose statement sleeps in PostgreSQL before it returns its rows."""

    seconds: float
    tier: int = 80

    def match(self, query, documents, *, limit):
        score = RawSQL("(SELECT 1.0 FROM pg_sleep(%s))", [self.seconds], FloatField())
        return Match(Q(), score)


def sleeping_backends():
    """Backends of the test database that are still running a pg_sleep() statement."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND state = 'active' AND query LIKE %s",
            ["%pg_sleep%"],
        )
        return [row[0] for row in cursor.fetchall()]


async def session_state(pooled):
    async with pooled.cursor() as cursor:
        await cursor.execute(
            "SELECT current_setting('statement_timeout'), current_setting('jit'), "
            "current_setting('work_mem')"
        )
        return await cursor.fetchone()


def loop_pool(alias="default"):
    return _pools[asyncio.get_running_loop()][alias][0]


@override_settings(PGSNOOP_ASYNC_POOL={"max_size": 1})
class AsyncCancellationTests(TransactionTestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name="Harbor depot", owner=1, business_id="HB-1")
        Customer.objects.create(name="Harbor secret", owner=8, business_id="HB-2")
        # Left for the sleeping tier after the identifier tier has found the depot.
        self.office = Customer.objects.create(name="Harbor office", owner=1, business_id="OF-1")

    async def wait_until_sleeping(self):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if await sync_to_async(sleeping_backends)():
                return
            await asyncio.sleep(0.02)
        self.fail("The slow search statement did not start.")

    async def assert_search_works(self):
        response = await search.asearch_response(query="HB", context=CONTEXT, options=OPTIONS)
        self.assertTrue(response.complete)
        self.assertEqual([hit.object_id for hit in response.results], [str(self.customer.pk)])

    @closing_pools
    async def test_cancelling_a_running_statement_leaves_the_pooled_connection_clean(self):
        for name in ("combined", "transaction"):
            await aclose()
            with self.subTest(mode=name), mode(name):
                await self.assert_search_works()
                pool = loop_pool()
                ((pooled, _),) = pool.idle
                before = await session_state(pooled)

                task = asyncio.create_task(
                    search.asearch(
                        query="HB",
                        context=CONTEXT,
                        strategies=[DEFAULT_STRATEGIES[1], Sleep(5)],
                        limit=5,
                        options=OPTIONS,
                    )
                )
                await self.wait_until_sleeping()
                cancelled_at = monotonic()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                # psycopg cancels the statement on the server instead of waiting for it.
                self.assertLess(monotonic() - cancelled_at, 2)
                self.assertEqual(await sync_to_async(sleeping_backends)(), [])

                # Any connection the pool kept is open, outside a transaction, and has
                # none of the search's transaction-local settings.
                for idle, _ in pool.idle:
                    self.assertFalse(idle.closed)
                    self.assertEqual(
                        idle.info.transaction_status, psycopg.pq.TransactionStatus.IDLE
                    )
                    self.assertEqual(await session_state(idle), before)
                # With a single slot, this only finishes if the cancelled search released it.
                await self.assert_search_works()
                for idle, _ in pool.idle:
                    self.assertEqual(await session_state(idle), before)

    @closing_pools
    async def test_cancelling_a_search_that_waits_for_a_connection_keeps_the_slot_count(self):
        slow = asyncio.create_task(
            search.asearch_response(
                query="HB", context=CONTEXT, strategies=[Sleep(0.5)], options=OPTIONS
            )
        )
        await self.wait_until_sleeping()
        waiting = asyncio.create_task(search.asearch(query="HB", context=CONTEXT, options=OPTIONS))
        await asyncio.sleep(0.05)
        self.assertFalse(waiting.done())
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        response = await slow
        self.assertTrue(response.complete)
        self.assertCountEqual(
            [hit.object_id for hit in response.results],
            [str(self.customer.pk), str(self.office.pk)],
        )

        # A lost or doubly released slot would let these open more than one connection.
        await asyncio.gather(*(self.assert_search_works() for _ in range(3)))
        self.assertEqual(len(loop_pool().idle), 1)
