"""Search metrics: the search_completed signal and OpenTelemetry spans."""

from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import TestCase, TransactionTestCase, override_settings

from pgsnoop import SearchContext, observability, search
from pgsnoop.observability import search_completed

from .catalog.models import Customer
from .test_hardening import Broken, Pages

CONTEXT = SearchContext(attributes={"principal": 1})


class DeferredBroken(Broken):
    deferred = True


class DeferredPages(Pages):
    deferred = True


class Received:
    def __init__(self):
        self.stats = []

    def __call__(self, sender, stats, **kwargs):
        self.stats.append(stats)

    def __enter__(self):
        search_completed.connect(self)
        return self

    def __exit__(self, *exc_info):
        search_completed.disconnect(self)


class SignalTests(TransactionTestCase):
    def setUp(self):
        Customer.objects.create(name="Settings Logistics", business_id="SET-1", owner=1)
        Customer.objects.create(name="Hidden Settings", business_id="SET-2", owner=2)

    def test_a_sync_search_reports_its_statements_tiers_and_results(self):
        with Received() as received, patch.dict(search.providers, {}, clear=True):
            response = search.search_response(query="settings", context=CONTEXT)
        (stats,) = received.stats
        self.assertEqual(stats.kind, "search")
        self.assertFalse(stats.asynchronous)
        self.assertEqual(stats.results, len(response.results), 1)
        self.assertTrue(stats.complete)
        self.assertGreaterEqual(stats.statements, 1)
        self.assertTrue(stats.tier_ms)
        self.assertTrue(all(elapsed >= 0 for elapsed in stats.tier_ms.values()))
        self.assertGreater(stats.duration_ms, 0)
        self.assertEqual(stats.failed_providers, [])
        self.assertIsNone(observability._current.get())

    def test_failed_providers_are_reported_by_key(self):
        providers = {"broken": Broken(), "pages": Pages()}
        with (
            Received() as received,
            patch.dict(search.providers, providers, clear=True),
            self.assertLogs("pgsnoop", "ERROR"),
        ):
            search.search_response(query="settings", context=CONTEXT)
            async_to_sync(search.asearch_response)(query="settings", context=CONTEXT)
        self.assertEqual([stats.failed_providers for stats in received.stats], [["broken"]] * 2)
        self.assertEqual([stats.complete for stats in received.stats], [False, False])

    def test_an_async_search_reports_like_a_sync_one(self):
        with Received() as received, patch.dict(search.providers, {}, clear=True):
            sync = search.search_response(query="settings", context=CONTEXT)
            native = async_to_sync(search.asearch_response)(query="settings", context=CONTEXT)
            with override_settings(PGSNOOP_ASYNC_MODE="thread"):
                threaded = async_to_sync(search.asearch_response)(query="settings", context=CONTEXT)
        self.assertEqual(sync.results, native.results)
        self.assertEqual(sync.results, threaded.results)
        self.assertEqual([stats.asynchronous for stats in received.stats], [False, True, True])
        self.assertEqual(len({stats.statements for stats in received.stats}), 1)
        self.assertEqual(len({tuple(stats.tier_ms) for stats in received.stats}), 1)

    def test_deferred_searches_report_failed_providers(self):
        providers = {"broken": DeferredBroken(), "pages": DeferredPages()}
        with (
            Received() as received,
            patch.dict(search.providers, providers, clear=True),
            self.assertLogs("pgsnoop", "ERROR"),
        ):
            sync = search.search_deferred(query="settings", context=CONTEXT)
            native = async_to_sync(search.asearch_deferred)(query="settings", context=CONTEXT)
        self.assertEqual([hit.provider for hit in sync], ["pages"])
        self.assertEqual(sync, native)
        for stats, asynchronous in zip(received.stats, [False, True], strict=True):
            self.assertEqual(stats.kind, "search_deferred")
            self.assertEqual(stats.asynchronous, asynchronous)
            self.assertEqual(stats.results, 1)
            self.assertFalse(stats.complete)
            self.assertEqual(stats.failed_providers, ["broken"])
            self.assertEqual(stats.statements, 0)

    def test_a_failing_receiver_is_logged_and_does_not_affect_the_search(self):
        def broken(sender, stats, **kwargs):
            raise RuntimeError("metrics backend is down")

        search_completed.connect(broken)
        try:
            with self.assertLogs("pgsnoop", "ERROR") as logs:
                hits = search.search(query="settings", context=CONTEXT)
        finally:
            search_completed.disconnect(broken)
        self.assertEqual([hit.title for hit in hits], ["Settings Logistics"])
        self.assertIn("receiver", logs.output[0])

    def test_a_search_that_raises_sends_nothing_and_resets_the_context(self):
        with Received() as received, self.assertRaises(ValueError):
            search.search(query="settings", context=CONTEXT, limit=0)
        self.assertEqual(received.stats, [])
        self.assertIsNone(observability._current.get())


class SpanTests(TestCase):
    def setUp(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        Customer.objects.create(name="Settings Logistics", business_id="SET-1", owner=1)
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        patcher = patch.object(observability._trace, "get_tracer", provider.get_tracer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_search_records_a_span_with_its_figures_but_not_the_query(self):
        with patch.dict(search.providers, {"broken": Broken()}, clear=True):
            with self.assertLogs("pgsnoop", "ERROR"):
                hits = search.search(query="settings", context=CONTEXT)
        (span,) = self.exporter.get_finished_spans()
        self.assertEqual(span.name, "pgsnoop.search")
        attributes = dict(span.attributes)
        self.assertEqual(attributes["pgsnoop.results"], len(hits))
        self.assertFalse(attributes["pgsnoop.complete"])
        self.assertEqual(attributes["pgsnoop.failed_providers"], ("broken",))
        self.assertGreaterEqual(attributes["pgsnoop.statements"], 1)
        for tier in attributes["pgsnoop.tiers"]:
            self.assertGreaterEqual(attributes[f"pgsnoop.tier.{tier}.ms"], 0)
        self.assertNotIn("settings", repr(attributes).lower())

    def test_an_error_is_recorded_on_the_span(self):
        with self.assertRaises(ValueError):
            search.search(query="settings", context=CONTEXT, limit=0)
        (span,) = self.exporter.get_finished_spans()
        self.assertEqual(span.status.status_code.name, "ERROR")
        self.assertEqual(span.events[0].name, "exception")
