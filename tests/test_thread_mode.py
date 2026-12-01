from asgiref.sync import sync_to_async
from django.test import TestCase, override_settings

from pgsnoop import SearchContext, SearchOptions, Tier, search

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
            query="TX-1", context=CONTEXT, options=SearchOptions(jit=False, work_mem_kb=1024)
        )
        self.assertEqual(
            [(row.object_id, row.tier) for row in rows], [(str(customer.pk), Tier.IDENTIFIER)]
        )
