"""The per-event-loop connection pool of native async search."""

import asyncio
import sys
from time import monotonic
from unittest import skipUnless
from unittest.mock import patch

import psycopg
from asgiref.sync import sync_to_async
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.test import TransactionTestCase, override_settings

from pgsnoop import ProviderHit, SearchContext, SearchOptions, Tier, search
from pgsnoop.aio import _pools, aclose

from .catalog.models import Customer
from .test_async import closing_pools
from .test_cancellation import Sleep, loop_pool, sleeping_backends

CONTEXT = SearchContext(attributes={"principal": 1})


class Numbers:
    """An async generator provider that would yield more hits than requested."""

    key, tier, deferred = "numbers", Tier.TITLE, False

    def __init__(self):
        self.closed = False

    async def asearch(self, query, context, *, limit):
        try:
            for number in range(100):
                yield ProviderHit(f"n{number:03}", f"Number {number}", score=100 - number)
        finally:
            self.closed = True


class PoolTests(TransactionTestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name="Harbor depot", owner=1, business_id="HB-1")

    async def wait_until_sleeping(self):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if await sync_to_async(sleeping_backends)():
                return
            await asyncio.sleep(0.02)
        self.fail("The slow search statement did not start.")

    @override_settings(PGSNOOP_ASYNC_POOL={"max_size": 1})
    @closing_pools
    async def test_a_search_without_a_free_connection_in_time_is_incomplete(self):
        slow = asyncio.create_task(
            search.asearch_response(
                query="HB",
                context=CONTEXT,
                strategies=[Sleep(2)],
                options=SearchOptions(timeout_ms=5000),
            )
        )
        await self.wait_until_sleeping()
        started = monotonic()
        response = await search.asearch_response(
            query="HB-1", context=CONTEXT, options=SearchOptions(timeout_ms=100)
        )
        # It gave up at its own budget instead of waiting for the slow search's connection.
        self.assertLess(monotonic() - started, 1)
        self.assertEqual((response.results, response.complete), ([], False))
        self.assertTrue((await slow).complete)
        hits = await search.asearch(query="HB-1", context=CONTEXT)
        self.assertEqual([hit.object_id for hit in hits], [str(self.customer.pk)])

    @override_settings(PGSNOOP_ASYNC_POOL={"max_idle": 0.01})
    @closing_pools
    async def test_idle_connections_are_replaced_after_max_idle(self):
        await search.asearch(query="HB-1", context=CONTEXT)
        ((first, _),) = loop_pool().idle
        # Longer than max_idle and than the coarsest monotonic clock tick (Windows: ~16 ms).
        await asyncio.sleep(0.05)
        await search.asearch(query="HB-1", context=CONTEXT)
        ((second, _),) = loop_pool().idle
        self.assertIsNot(second, first)
        self.assertTrue(first.closed)

    @closing_pools
    async def test_pool_connections_are_closed_by_aclose(self):
        await search.asearch(query="HB-1", context=CONTEXT)
        ((pooled, _),) = loop_pool().idle
        await aclose()
        self.assertTrue(pooled.closed)
        self.assertNotIn(asyncio.get_running_loop(), _pools)
        # A new pool opens on demand.
        self.assertEqual(len(await search.asearch(query="HB-1", context=CONTEXT)), 1)

    @override_settings(PGSNOOP_ASYNC_POOL={"max_size": 2, "min_size": 1, "max_connections": 3})
    async def test_unknown_pool_options_are_rejected(self):
        with self.assertRaisesMessage(
            ImproperlyConfigured, "Unknown PGSNOOP_ASYNC_POOL options: max_connections."
        ):
            await search.asearch(query="HB-1", context=CONTEXT)
        await aclose()

    @closing_pools
    async def test_provider_only_search_opens_no_connection(self):
        numbers = Numbers()
        with patch.dict(search.providers, {"numbers": numbers}, clear=True):
            response = await search.asearch_response(
                query="number", context=CONTEXT, models=[], include_providers=True, limit=3
            )
        self.assertTrue(response.complete)
        self.assertEqual([hit.object_id for hit in response.results], ["n000", "n001", "n002"])
        # The async generator is closed once the limit is reached.
        self.assertTrue(numbers.closed)
        self.assertNotIn(asyncio.get_running_loop(), _pools)

    async def test_blank_queries_return_a_complete_empty_response(self):
        response = await search.asearch_response(query="   ", context=CONTEXT)
        self.assertEqual((response.results, response.complete), ([], True))
        self.assertEqual(await search.asearch_deferred(query=" ", context=CONTEXT), [])
        self.assertEqual(search.search_deferred(query=" ", context=CONTEXT), [])
        self.assertNotIn(asyncio.get_running_loop(), _pools)

    async def test_a_scope_without_any_visible_model_needs_no_connection(self):
        response = await search.asearch_response(
            query="HB-1", context=SearchContext(), models=[Customer]
        )
        self.assertEqual((response.results, response.complete), ([], True))
        self.assertNotIn(asyncio.get_running_loop(), _pools)

    @skipUnless(sys.platform == "win32", "Windows only")
    def test_a_proactor_event_loop_is_rejected_with_a_clear_error(self):
        loop = asyncio.ProactorEventLoop()
        try:
            with self.assertRaisesMessage(RuntimeError, "selector event loop"):
                loop.run_until_complete(search.asearch(query="HB-1", context=CONTEXT))
        finally:
            loop.close()

    @override_settings(PGSNOOP_ASYNC_POOL={"max_size": 1})
    @closing_pools
    async def test_isolation_level_of_the_alias_applies_to_pool_connections(self):
        options = connections["default"].settings_dict["OPTIONS"]
        level = psycopg.IsolationLevel.REPEATABLE_READ
        with patch.dict(options, {"isolation_level": level}):
            hits = await search.asearch(query="HB-1", context=CONTEXT)
        ((pooled, _),) = loop_pool().idle
        self.assertEqual([hit.object_id for hit in hits], [str(self.customer.pk)])
        self.assertEqual(pooled.isolation_level, level)
