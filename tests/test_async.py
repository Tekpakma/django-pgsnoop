from dataclasses import dataclass
from functools import wraps
from unittest.mock import patch

from django.db.models import BooleanField, F, FloatField, Q, Window
from django.db.models.expressions import RawSQL
from django.db.models.functions import RowNumber
from django.test import TransactionTestCase, tag

from pgsnoop import LookupTimeout, ProviderHit, SearchContext, SearchOptions, Tier, search
from pgsnoop.aio import aclose
from pgsnoop.strategies import DEFAULT_STRATEGIES, FuzzyMatch, IdentifierMatch, Match

from .catalog.models import Contract, Customer, Permission

CONTEXT = SearchContext(attributes={"principal": 1})


def mode(name):
    """Send settings with each statement ("combined") or use an explicit transaction."""
    return patch("pgsnoop.aio.client_side_binding", return_value=name == "combined")


def closing_pools(test):
    @wraps(test)
    async def run(self):
        try:
            await test(self)
        finally:
            await aclose()

    return run


def keys(results):
    return [(row.model, row.object_id, row.tier, row.score) for row in results]


@dataclass
class SlowMatch:
    tier: int = 80

    def match(self, query, documents, *, limit):
        return Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(1))", [], FloatField()))


class AsyncSearchTests(TransactionTestCase):
    def setUp(self):
        self.exact = Customer.objects.create(
            name="Northern Shipping", owner=1, business_id="NORDWIND"
        )
        self.prefix = Customer.objects.create(name="Lines", owner=1, business_id="NORDWIND-001")
        self.contract = Contract.objects.create(title="Nordwind", owner=1, number="888")
        self.text = Customer.objects.create(
            name="Importer", owner=1, description="north sea nordwind bulk freight"
        )
        self.fuzzy = Customer.objects.create(name="Old Nordwiind", owner=1)
        self.hidden = Customer.objects.create(name="Nordwind secret", owner=8, business_id="CX-9")

    @closing_pools
    async def test_matches_synchronous_search_for_every_tier_and_option(self):
        filters = {Customer: Customer.objects.exclude(pk=self.prefix.pk)}
        for arguments in [
            {"query": "nordwind"},
            {"query": "nordwind", "limit": 2},
            {
                "query": "nordwind",
                "strategies": (IdentifierMatch(stop_on_unique=True), *DEFAULT_STRATEGIES[1:]),
            },
            {
                "query": "nordwind",
                "strategies": (*DEFAULT_STRATEGIES[:-1], FuzzyMatch(fallback_only=True)),
            },
            {"query": "nordwind", "models": [Customer], "filters": filters},
            {"query": "CX", "strategies": [DEFAULT_STRATEGIES[1]]},
            {"query": "freight nordwind"},
            {"query": "Orthogonal Quasar"},
        ]:
            for name in ("combined", "transaction"):
                with self.subTest(**arguments, mode=name), mode(name):
                    expected = await self.sync_search(**arguments)
                    self.assertEqual(
                        keys(await search.asearch(context=CONTEXT, **arguments)), keys(expected)
                    )
        self.assertEqual(
            [row.tier for row in await search.asearch(query="nordwind", context=CONTEXT)],
            [Tier.IDENTIFIER, Tier.IDENTIFIER_PREFIX, Tier.TITLE, Tier.FULL_TEXT, Tier.FUZZY],
        )

    async def sync_search(self, **arguments):
        from asgiref.sync import sync_to_async

        return await sync_to_async(search.search)(context=CONTEXT, **arguments)

    async def test_lookup_applies_the_async_policy(self):
        references = [(Customer, self.hidden.pk), ("catalog.customer", self.exact.pk)]
        rows = await search.alookup(references=references, context=CONTEXT)
        self.assertEqual([row.object_id for row in rows], [str(self.exact.pk)])
        await Permission.objects.acreate(customer=self.hidden, principal=1)
        rows = await search.alookup(references=references, context=CONTEXT)
        self.assertEqual([row.title for row in rows], ["Nordwind secret", "Northern Shipping"])

    @closing_pools
    async def test_window_policy_is_applied_before_document_matching(self):
        async def scope(queryset, context):
            return queryset.alias(position=Window(RowNumber(), order_by=F("pk").asc())).filter(
                position=1
            )

        with patch.object(search.indexes[Customer], "ascope_queryset", side_effect=scope):
            results = await search.asearch(query="CX-9", context=CONTEXT, models=[Customer])
            references = [(Customer, self.exact.pk), (Customer, self.hidden.pk)]
            hits = await search.alookup(references=references, context=CONTEXT)
            self.assertEqual(results, [])
            self.assertEqual([hit.object_id for hit in hits], [str(self.exact.pk)])

    @closing_pools
    async def test_hydrates_instances_natively_and_sees_permission_changes(self):
        rows = await search.asearch(
            query="nordwind", context=CONTEXT, models=[Customer, Contract], hydrate=True
        )
        self.assertEqual(
            [row.instance for row in rows],
            [self.exact, self.prefix, self.contract, self.text, self.fuzzy],
        )
        self.assertEqual(rows[2].instance.number, "888")
        self.assertEqual(await search.asearch(query="CX-9", context=CONTEXT), [])
        await Permission.objects.acreate(customer=self.hidden, principal=1)
        self.assertEqual(
            (await search.asearch(query="CX-9", context=CONTEXT))[0].object_id,
            str(self.hidden.pk),
        )

    @closing_pools
    async def test_timeout_keeps_completed_tiers(self):
        for name in ("combined", "transaction"):
            with mode(name):
                # Open the pooled connection first; its setup counts against the budget.
                await search.asearch(query="NORDWIND", context=CONTEXT)
                response = await search.asearch_response(
                    query="NORDWIND",
                    context=CONTEXT,
                    strategies=[DEFAULT_STRATEGIES[0], SlowMatch()],
                    limit=2,
                    options=SearchOptions(timeout_ms=600, jit=False),
                )
                self.assertEqual(
                    keys(response.results), [(Customer, str(self.exact.pk), Tier.IDENTIFIER, 10)]
                )
                self.assertFalse(response.complete)

    @closing_pools
    async def test_supplemental_fuzzy_timeout_allows_hydration_in_both_modes(self):
        slow = Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(0.2))", [], FloatField()))
        for name in ("combined", "transaction"):
            await aclose()
            with (
                self.subTest(mode=name),
                mode(name),
                patch.object(FuzzyMatch, "match", return_value=slow),
            ):
                response = await search.asearch_response(
                    query="NORDWIND",
                    context=CONTEXT,
                    models=[Customer],
                    strategies=[IdentifierMatch(), FuzzyMatch()],
                    options=SearchOptions(timeout_ms=1000, fuzzy_supplement_timeout_ms=10),
                    hydrate=True,
                )
                self.assertEqual([hit.instance for hit in response.results], [self.exact])
                self.assertFalse(response.complete)

    async def test_async_lookup_uses_the_database_deadline_and_can_retry(self):
        async def scope(queryset, context):
            return queryset.filter(RawSQL("(SELECT true FROM pg_sleep(0.5))", [], BooleanField()))

        arguments = {"references": [(Customer, self.exact.pk)], "context": CONTEXT}
        with patch.object(search.indexes[Customer], "ascope_queryset", side_effect=scope):
            with self.assertRaises(LookupTimeout):
                await search.alookup(**arguments)
        self.assertEqual(
            [hit.title for hit in await search.alookup(**arguments)], [self.exact.name]
        )

    # Terminates the backends of the test database, which needs direct PostgreSQL sessions.
    @tag("direct_connection")
    @closing_pools
    async def test_retries_once_when_a_pooled_connection_was_closed(self):
        from asgiref.sync import sync_to_async
        from django.db import connection

        self.assertEqual(len(await search.asearch(query="NORDWIND", context=CONTEXT, limit=1)), 1)

        def terminate_others():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
                return cursor.fetchone()[0]

        self.assertGreaterEqual(await sync_to_async(terminate_others)(), 1)
        # The retry reconnects within the original budget; allow for a slow connection setup.
        rows = await search.asearch(
            query="NORDWIND", context=CONTEXT, limit=1, options=SearchOptions(timeout_ms=2000)
        )
        self.assertEqual(rows[0].object_id, str(self.exact.pk))

    @closing_pools
    async def test_async_policies_and_providers(self):
        class Pages:
            key, tier, deferred = "pages", Tier.TITLE, False

            def search(self, query, context, *, limit):
                yield ProviderHit("settings", "Settings", url="/settings")

        class Actions(Pages):
            key = "actions"

            async def asearch(self, query, context, *, limit):
                yield ProviderHit("new", "New ticket", score=2)
                yield ProviderHit("old", "Old ticket", score=1)

        class Assistant(Pages):
            key, deferred = "assistant", True

            async def asearch(self, query, context, *, limit):
                return [ProviderHit("answer", f"About {query}")]

        index = search.indexes[Customer]

        async def hidden_owner(queryset, context):
            hidden = await Customer.objects.aget(pk=self.hidden.pk)
            return queryset.filter(owner=hidden.owner)

        providers = {p.key: p for p in (Pages(), Actions(), Assistant())}
        with patch.dict(search.providers, providers, clear=True):
            hits = await search.asearch(query="Settings", context=CONTEXT, limit=3)
            self.assertEqual(
                [(row.provider, row.object_id) for row in hits],
                [("actions", "new"), ("actions", "old"), ("pages", "settings")],
            )
            deferred = await search.asearch_deferred(query="tickets", context=CONTEXT)
            self.assertEqual([row.title for row in deferred], ["About tickets"])
        with patch.object(index, "ascope_queryset", side_effect=hidden_owner):
            rows = await search.asearch(query="CX-9", context=CONTEXT, models=[Customer])
        self.assertEqual([row.object_id for row in rows], [str(self.hidden.pk)])
