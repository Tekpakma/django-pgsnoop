"""Failure isolation, transaction safety, resource cleanup and input validation."""

import asyncio
import time
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.db import connection, models, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pgsnoop import ProviderHit, SearchContext, SearchIndex, SearchOptions, Tier, search
from pgsnoop.aio import _pools
from pgsnoop.engine import _large_scopes
from pgsnoop.maintenance import refresh_index
from pgsnoop.models import OutboxEvent
from pgsnoop.outbox import process_batch
from pgsnoop.strategies import FullTextMatch

from .catalog.models import Article, Contract, Customer

CONTEXT = SearchContext(attributes={"principal": 1})


class Pages:
    key = "pages"
    tier = Tier.TITLE
    deferred = False

    def search(self, query, context, *, limit):
        yield ProviderHit("settings", "Settings", url="/settings")


class Broken(Pages):
    key = "broken"

    def search(self, query, context, *, limit):
        raise RuntimeError("provider is down")


class OddScores(Pages):
    key = "odd"

    def search(self, query, context, *, limit):
        yield ProviderHit("none", "No score", score=None)
        yield ProviderHit("text", "Text score", score="high")
        yield ProviderHit("flag", "Flag score", score=True)
        yield ProviderHit("nan", "Not a number", score=float("nan"))
        yield ProviderHit("good", "Good score", score=0.5)


class SlowAsync(Pages):
    key = "slow"
    # After the database tiers, so their results are in before the provider runs out of time.
    tier = Tier.FUZZY + 1

    async def asearch(self, query, context, *, limit):
        await asyncio.sleep(5)
        return [ProviderHit("late", "Too late")]


class ProviderIsolationTests(TestCase):
    def setUp(self):
        Customer.objects.create(name="Settings Logistics", business_id="SET-1", owner=1)

    def test_a_failing_provider_keeps_database_results_and_marks_the_response_incomplete(self):
        providers = {"broken": Broken(), "pages": Pages()}
        with (
            patch.dict(search.providers, providers, clear=True),
            self.assertLogs("pgsnoop", "ERROR") as logs,
        ):
            response = search.search_response(query="settings", context=CONTEXT)
        self.assertEqual({row.provider for row in response.results}, {None, "pages"})
        self.assertFalse(response.complete)
        self.assertIn("'broken' failed", logs.output[0])

    def test_hits_without_a_finite_numeric_score_are_skipped(self):
        with patch.dict(search.providers, {"odd": OddScores()}, clear=True):
            hits = search.search(query="score", context=CONTEXT)
        self.assertEqual([row.object_id for row in hits], ["good"])

    def test_deferred_providers_fail_independently(self):
        broken, pages = Broken(), Pages()
        broken.deferred = pages.deferred = True
        with (
            patch.dict(search.providers, {"broken": broken, "pages": pages}, clear=True),
            self.assertLogs("pgsnoop", "ERROR"),
        ):
            hits = search.search_deferred(query="settings", context=CONTEXT)
        self.assertEqual([row.provider for row in hits], ["pages"])


class AsyncProviderIsolationTests(TransactionTestCase):
    def setUp(self):
        Customer.objects.create(name="Settings Logistics", business_id="SET-1", owner=1)

    async def test_a_slow_provider_is_cut_off_at_the_search_budget(self):
        options = SearchOptions(timeout_ms=800)
        started = time.monotonic()
        with (
            patch.dict(search.providers, {"slow": SlowAsync(), "pages": Pages()}, clear=True),
            self.assertLogs("pgsnoop", "WARNING"),
        ):
            response = await search.asearch_response(
                query="settings", context=CONTEXT, options=options
            )
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual({row.provider for row in response.results}, {None, "pages"})
        self.assertFalse(response.complete)

    async def test_async_deferred_providers_fail_independently(self):
        broken, pages = Broken(), Pages()
        broken.deferred = pages.deferred = True
        with (
            patch.dict(search.providers, {"broken": broken, "pages": pages}, clear=True),
            self.assertLogs("pgsnoop", "ERROR"),
        ):
            hits = await search.asearch_deferred(query="settings", context=CONTEXT)
        self.assertEqual([row.provider for row in hits], ["pages"])


class TransactionSafetyTests(TransactionTestCase):
    def test_search_with_autocommit_off_restores_the_callers_settings(self):
        Customer.objects.create(name="Manual transaction", business_id="MAN-1", owner=1)
        transaction.set_autocommit(False)
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '35s'")
                self.assertEqual(
                    search.search(query="MAN-1", context=CONTEXT)[0].title, "Manual transaction"
                )
                cursor.execute("SHOW statement_timeout")
                self.assertEqual(cursor.fetchone()[0], "35s")
            transaction.rollback()
        finally:
            transaction.set_autocommit(True)


class PoolLifecycleTests(TransactionTestCase):
    def connections_to_this_database(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
            return cursor.fetchone()[0]

    # Counts PostgreSQL backends, so the client's connections must be server sessions.
    @tag("direct_connection")
    def test_pools_of_short_lived_event_loops_close_with_their_loop(self):
        Customer.objects.create(name="Pooled", business_id="POOL-1", owner=1)
        before = self.connections_to_this_database()

        async def find():
            return await search.asearch(query="POOL-1", context=CONTEXT)

        for _ in range(2):
            self.assertEqual([row.title for row in asyncio.run(find())], ["Pooled"])
            # asgiref's async_to_sync, as used by Django's sync views and task workers.
            self.assertEqual([row.title for row in async_to_sync(find)()], ["Pooled"])
        # Backends exit shortly after their client closes the connection.
        deadline = time.monotonic() + 5
        while self.connections_to_this_database() > before and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.connections_to_this_database(), before)
        self.assertFalse(any(entry for entry in _pools.values()))


class HiddenDrafts(models.Manager):
    def get_queryset(self):
        return super().get_queryset().exclude(name__startswith="Draft")


class ManagerTests(TestCase):
    def test_policies_start_from_the_default_manager(self):
        visible = Customer.objects.create(name="Published plan", business_id="PLAN-1", owner=1)
        Customer.objects.create(name="Draft plan", business_id="PLAN-2", owner=1)
        hidden = HiddenDrafts()
        hidden.model = Customer
        hidden.name = "objects"
        with patch.object(Customer._meta, "default_manager", hidden):
            hits = search.search(query="plan", context=CONTEXT, models=[Customer])
            self.assertEqual([row.object_id for row in hits], [str(visible.pk)])
            index = search.indexes[Customer]
            with patch.object(index, "manager", "_base_manager"):
                self.assertEqual(
                    len(search.search(query="plan", context=CONTEXT, models=[Customer])), 2
                )

    def test_distinct_policies_keep_their_rows(self):
        Customer.objects.create(name="Distinct partner", business_id="DIS-1", owner=1)
        index = search.indexes[Customer]
        with patch.object(
            index, "scope_queryset", lambda queryset, context: queryset.filter(owner=1).distinct()
        ):
            self.assertEqual(
                [row.title for row in search.search(query="DIS-1", context=CONTEXT)],
                ["Distinct partner"],
            )


class LargeScopeTests(TestCase):
    def setUp(self):
        _large_scopes.clear()
        self.addCleanup(_large_scopes.clear)

    def test_a_scope_too_large_for_the_probe_is_remembered(self):
        Customer.objects.bulk_create(
            [Customer(name=f"Harbor freight {n}", business_id=f"HF-{n}", owner=1) for n in range(3)]
        )
        Contract.objects.create(title="Harbor freight terms", owner=1, number="HF")
        arguments = {"models": [Customer, Contract], "strategies": [FullTextMatch()]}

        def run():
            with CaptureQueriesContext(connection) as captured:
                hits = search.search(query="harbor freight", context=CONTEXT, **arguments)
            probed = any("WITH pgsnoop_scope_keys" in query["sql"] for query in captured)
            return hits, probed

        with patch("pgsnoop.scope_first._SCOPE_LIMIT", 1):
            first, probed_first = run()
            second, probed_second = run()
        self.assertTrue(probed_first)
        self.assertFalse(probed_second)
        self.assertEqual(second, first)
        self.assertEqual(len(first), 4)


class ReconcileTests(TransactionTestCase):
    def test_reconcile_keeps_the_backoff_of_failing_outbox_events(self):
        Article.objects.create(name="Broken render", owner=1, body="text")
        index = search.indexes[Article]
        with (
            patch.object(index, "render", side_effect=ValueError("bad data")),
            self.assertLogs("pgsnoop", "WARNING"),
        ):
            process_batch()
        event = OutboxEvent.objects.get()
        self.assertEqual(event.attempts, 1)
        refresh_index(Article, index)
        refreshed = OutboxEvent.objects.get()
        self.assertEqual((refreshed.attempts, refreshed.revision), (1, event.revision))
        self.assertGreater(refreshed.available_at, timezone.now())


class InputTests(TestCase):
    def test_invalid_input_is_rejected_with_a_clear_error(self):
        with self.assertRaises(TypeError):
            search.search(query=b"bytes", context=CONTEXT)
        with self.assertRaisesMessage(ValueError, "Invalid search text"):
            search.search(query="broken \ud800 surrogate", context=CONTEXT)
        with self.assertRaisesMessage(ValueError, "Not registered for search: Country"):
            from .catalog.models import Country

            search.search(query="anything", context=CONTEXT, models=[Country])


class UrlTests(SimpleTestCase):
    def test_object_ids_are_url_encoded(self):
        class Index(SearchIndex):
            url_pattern = "/items/{object_id}/"

        self.assertEqual(Index().url_for("a/b?c=1"), "/items/a%2Fb%3Fc%3D1/")
        self.assertEqual(Index().url_for("42"), "/items/42/")
        self.assertEqual(search.indexes[Contract].url_for("7"), "/contracts/7")
