from unittest.mock import patch

from asgiref.sync import sync_to_async
from django.db import connection
from django.test import TestCase, override_settings

from pgsnoop import LookupTimeout, SearchContext, SearchOptions, Tier, search

from .catalog.models import Customer

CONTEXT = SearchContext(attributes={"principal": 1})


@override_settings(PGSNOOP_ASYNC_MODE="thread")
class ThreadModeTests(TestCase):
    """Async search on Django's connection sees the test's uncommitted transaction."""

    async def test_async_search_sees_uncommitted_rows(self):
        customer = await sync_to_async(Customer.objects.create)(
            name="Uncommitted", owner=1, business_id="TX-1"
        )
        rows = await search.asearch(
            query="TX-1",
            context=CONTEXT,
            # A generous budget: the first search in the thread may set up its connection.
            options=SearchOptions(jit=False, work_mem_kb=1024, timeout_ms=2000),
        )
        self.assertEqual(
            [(row.object_id, row.tier) for row in rows], [(str(customer.pk), Tier.IDENTIFIER)]
        )

    async def test_policy_timeout_rolls_back_the_django_savepoint(self):
        def execute(sql):
            with connection.cursor() as cursor:
                cursor.execute(sql)

        async def scope(queryset, context):
            await sync_to_async(execute)("SELECT pg_sleep(0.5)")
            return queryset

        customer = await Customer.objects.acreate(name="Scoped", owner=1, business_id="POL-1")
        await sync_to_async(execute)("SET LOCAL statement_timeout = '35ms'")
        try:
            with patch.object(search.indexes[Customer], "ascope_queryset", side_effect=scope):
                response = await search.asearch_response(
                    query="POL-1", context=CONTEXT, models=[Customer]
                )
                self.assertFalse(response.complete)
                self.assertEqual(response.results, [])
                with self.assertRaises(LookupTimeout):
                    await search.alookup(references=[(Customer, customer.pk)], context=CONTEXT)
            self.assertTrue(await Customer.objects.filter(pk=customer.pk).aexists())
        finally:
            await sync_to_async(execute)("SET LOCAL statement_timeout = '0'")
