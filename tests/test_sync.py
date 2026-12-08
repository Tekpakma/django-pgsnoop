import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Event
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection, connections, transaction
from django.db.models import F, Value
from django.db.models.functions import Concat
from django.test import TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pgsnoop import SearchOptions, Tier, search
from pgsnoop.maintenance import _pages
from pgsnoop.models import OutboxEvent, RelatedEvent, SearchDocument, SearchKeyword
from pgsnoop.outbox import BatchResult, enqueue, process_batch
from pgsnoop.strategies import DEFAULT_STRATEGIES, IdentifierMatch
from pgsnoop.trigger_sql import names

from .catalog.models import Article, Contract, Country, Customer, Region
from .test_async import SlowMatch
from .test_search import CONTEXT, find


def in_thread(fn):
    try:
        return fn()
    finally:
        connections.close_all()


def wait_for_lock(pid, timeout=5):
    deadline = monotonic() + timeout
    with connection.cursor() as cursor:
        while monotonic() < deadline:
            cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [pid])
            if cursor.fetchone()[0]:
                return True
            Event().wait(0.01)
    return False


class SynchronizationTests(TransactionTestCase):
    def test_statement_triggers_cover_bulk_update_raw_sql_and_delete(self):
        customers = Customer.objects.bulk_create(
            [Customer(name="Before", business_id=f"ID-{n}", owner=1) for n in range(30)]
        )
        self.assertEqual(SearchDocument.objects.count(), 30)
        for instance in customers:
            instance.name = "Bulk changed"
        Customer.objects.bulk_update(customers, ["name"])
        self.assertEqual(SearchDocument.objects.filter(title="Bulk changed").count(), 30)
        Customer.objects.update(name="Whole catalog")
        self.assertEqual(SearchDocument.objects.filter(title="Whole catalog").count(), 30)
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE catalog_customer SET name = %s WHERE id = %s",
                ["Raw change", customers[0].pk],
            )
            cursor.execute("DELETE FROM catalog_customer WHERE id = %s", [customers[1].pk])
        self.assertEqual(find("Raw change")[0].object_id, str(customers[0].pk))
        self.assertFalse(SearchKeyword.objects.filter(value="id-1").exists())
        self.assertEqual(SearchDocument.objects.count(), 29)

    def test_bulk_updates_stay_linear_after_single_row_trigger_plans(self):
        countries = Country.objects.bulk_create([Country(name=f"Land {n}") for n in range(3000)])
        customer = Customer.objects.create(
            name="Linked", owner=1, business_id="LIN-1", country=countries[-1]
        )
        Article.objects.create(name="Linked", owner=1, body="text", country=countries[-1])
        OutboxEvent.objects.all().delete()

        def rename(suffix, **lookup):
            started = monotonic()
            Country.objects.filter(**lookup).update(name=Concat("name", Value(suffix)))
            return monotonic() - started

        # PL/pgSQL keeps each statement's plan from its first call, as long-lived application
        # connections do after many single-row writes.
        for _ in range(6):
            rename("-", pk=countries[0].pk)
        RelatedEvent.objects.all().delete()
        warm = rename("a")
        self.assertEqual(
            RelatedEvent.objects.filter(content_type="catalog.article", relation="country").count(),
            3000,
        )
        self.assertEqual(
            SearchDocument.objects.get(object_id=customer.pk).metadata["country_name"], "Land 2999a"
        )
        RelatedEvent.objects.all().delete()
        Country.objects.update(name=F("name"))
        self.assertFalse(RelatedEvent.objects.exists())

        with connection.cursor() as cursor:
            cursor.execute("DISCARD PLANS")
        fresh = rename("b")
        self.assertLess(warm, fresh * 4 + 0.5)

    def test_updates_outside_the_projection_leave_documents_and_keywords_alone(self):
        customer = Customer.objects.create(
            name="Stable", owner=1, business_id="KEY-A", alternate_id="KEY-B"
        )
        document = SearchDocument.objects.get(object_id=customer.pk)
        keywords = dict(SearchKeyword.objects.values_list("value", "id"))
        with transaction.atomic(), connection.cursor() as cursor:
            Customer.objects.filter(pk=customer.pk).update(owner=2)
            cursor.execute(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
            self.assertEqual(cursor.fetchone()[0], 0)
        Customer.objects.filter(pk=customer.pk).update(name="Stable")
        self.assertEqual(SearchDocument.objects.get(pk=document.pk).revision, document.revision)
        self.assertEqual(dict(SearchKeyword.objects.values_list("value", "id")), keywords)

        Customer.objects.filter(pk=customer.pk).update(business_id="KEY-B", alternate_id="KEY-A")
        self.assertEqual(
            dict(SearchKeyword.objects.values_list("value", "boost")), {"key-a": 8, "key-b": 10}
        )
        Customer.objects.filter(pk=customer.pk).update(alternate_id="")
        self.assertEqual(list(SearchKeyword.objects.values_list("value", flat=True)), ["key-b"])

    def test_rollback_covers_documents_keywords_and_outbox(self):
        with transaction.atomic():
            Customer.objects.create(name="Rolled back", owner=1, business_id="RB-123")
            Article.objects.create(name="Rolled back", owner=1, body="text")
            self.assertEqual(find("RB-123")[0].title, "Rolled back")
            self.assertEqual(OutboxEvent.objects.count(), 1)
            transaction.set_rollback(True)
        self.assertEqual(find("Rolled back"), [])
        self.assertEqual(SearchDocument.objects.count(), 0)
        self.assertEqual(SearchKeyword.objects.count(), 0)
        self.assertEqual(OutboxEvent.objects.count(), 0)

    def test_update_primary_key_removes_old_document_and_related_changes_refresh(self):
        contract = Contract.objects.create(owner=1, title="Original Contract", number="Z09")
        new_id = uuid4()
        Contract.objects.filter(pk=contract.pk).update(id=new_id)
        self.assertEqual(find("Z09")[0].object_id, str(new_id))
        self.assertFalse(SearchDocument.objects.filter(object_id=contract.pk).exists())
        country = Country.objects.create(name="Suriname")
        customer = Customer.objects.create(
            name="Logistics", owner=1, country=country, business_id="0"
        )
        article = Article.objects.create(
            name="Routes", owner=1, country=country, body="Ocean routes"
        )
        process_batch()
        self.assertEqual({row.model for row in find("Suriname")}, {Article, Customer})
        Country.objects.filter(pk=country.pk).update(name="Barbados")
        # The outbox document keeps its content until a worker expands the related change.
        self.assertEqual([row.model for row in find("Suriname")], [Article])
        self.assertEqual(find("Barbados")[0].object_id, str(customer.pk))
        process_batch()
        self.assertEqual({row.model for row in find("Barbados")}, {Article, Customer})
        country.delete()
        self.assertEqual(find("Barbados"), [])
        self.assertTrue(OutboxEvent.objects.filter(object_id=article.pk).exists())

    def test_stored_fields_follow_relation_chains(self):
        caribbean, americas = Region.objects.bulk_create(
            [Region(name="Caribbean"), Region(name="Americas")]
        )
        country = Country.objects.create(name="Suriname", region=caribbean)
        customer = Customer.objects.create(
            name="Logistics", owner=1, business_id="SR-1", country=country
        )
        Article.objects.create(name="Routes", owner=1, country=country, body="Ocean")
        process_batch()

        def documents():
            return {row.model: row.metadata for row in [*find("Logistics"), *find("Routes")]}

        self.assertEqual(
            documents(),
            {
                Customer: {"country_name": "Suriname", "region": "Caribbean"},
                Article: {"region": "Caribbean", "length": 5},
            },
        )
        # Stored values are shown, not searched.
        self.assertEqual(find("Caribbean"), [])

        Region.objects.filter(pk=caribbean.pk).update(name="West Indies")
        process_batch()
        self.assertEqual(documents()[Customer]["region"], "West Indies")
        self.assertEqual(documents()[Article]["region"], "West Indies")

        Country.objects.filter(pk=country.pk).update(region=americas)
        process_batch()
        self.assertEqual(documents()[Customer]["region"], "Americas")
        self.assertEqual(documents()[Article]["region"], "Americas")

        americas.delete()
        process_batch()
        self.assertEqual(documents()[Customer], {"country_name": "Suriname"})
        self.assertEqual(documents()[Article], {"length": 5})

        # Changes to rows no chain reads leave the documents alone.
        document = SearchDocument.objects.get(content_type="catalog.customer")
        Region.objects.create(name="Unrelated")
        Country.objects.create(name="Elsewhere")
        Region.objects.filter(name="West Indies").update(name="West Indies")
        self.assertEqual(SearchDocument.objects.get(pk=document.pk).revision, document.revision)
        self.assertEqual(document.object_id, str(customer.pk))

    def test_outbox_deduplicates_and_retries_and_hides_stale_content_after_transfer(self):
        article = Article.objects.create(owner=2, name="Secret reference", body="Sensitive data")
        self.assertEqual(process_batch().processed, 1)
        Article.objects.filter(pk=article.pk).update(
            owner=1, name="Published reference", body="Public"
        )
        Article.objects.filter(pk=article.pk).update(body="Public data")
        self.assertEqual(OutboxEvent.objects.get().revision, 2)
        self.assertEqual(find("Secret reference"), [])
        self.assertEqual(find("Published reference"), [])
        index = search.indexes[Article]
        with patch.object(index, "render", side_effect=ValueError("private data")):
            self.assertEqual(process_batch().failed, 1)
        event = OutboxEvent.objects.get()
        self.assertEqual((event.attempts, event.last_error), (1, "ValueError"))
        self.assertGreater(event.available_at, timezone.now())
        self.assertEqual(process_batch().processed, 0)
        OutboxEvent.objects.update(available_at=timezone.now())
        self.assertEqual(process_batch().processed, 1)
        row = find("Published reference")[0]
        self.assertEqual((row.description, row.metadata), ("Public data", {"length": 11}))
        revision = SearchDocument.objects.get().revision
        enqueue(Article, [article.pk, article.pk])
        self.assertEqual(process_batch().processed, 1)
        self.assertEqual(SearchDocument.objects.get().revision, revision)
        self.assertEqual(process_batch().processed, 0)
        article.delete()
        self.assertEqual(find("Published reference"), [])
        self.assertEqual(process_batch().processed, 1)
        self.assertFalse(SearchDocument.objects.exists())

    def test_worker_crash_rolls_back_publish_and_ack(self):
        article = Article.objects.create(owner=1, name="Ready", body="Body")
        with self.assertRaises(SystemExit), transaction.atomic():
            self.assertEqual(process_batch().processed, 1)
            self.assertFalse(OutboxEvent.objects.exists())
            raise SystemExit
        self.assertTrue(OutboxEvent.objects.filter(object_id=article.pk).exists())
        self.assertFalse(SearchDocument.objects.exists())
        self.assertEqual(process_batch().processed, 1)

    def test_outbox_age_survives_retries_and_new_revisions(self):
        article = Article.objects.create(owner=1, name="Pending article")
        started = timezone.now() - timedelta(minutes=5)
        OutboxEvent.objects.update(queued_at=started)
        with patch.object(search.indexes[Article], "render", side_effect=ValueError):
            self.assertEqual(process_batch().failed, 1)
        Article.objects.filter(pk=article.pk).update(name="Revised article")
        self.assertEqual(OutboxEvent.objects.get().queued_at, started)

        out = StringIO()
        call_command("pgsnoop_inspect", "catalog.Article", "--json", stdout=out)
        queue = json.loads(out.getvalue())["catalog.article"]
        self.assertEqual((queue["pending"], queue["due"], queue["failed"]), (1, 1, 0))
        self.assertGreaterEqual(queue["oldest_pending_age_seconds"], 300)

        call_command("pgsnoop_worker", "catalog.Article", stdout=StringIO())
        out = StringIO()
        call_command("pgsnoop_inspect", "catalog.Article", "--json", stdout=out)
        queue = json.loads(out.getvalue())["catalog.article"]
        self.assertEqual(queue["pending"], 0)
        self.assertIsNone(queue["oldest_pending_age_seconds"])

    def test_rebuild_recovers_a_worker_backlog_while_source_writes_continue(self):
        article = Article.objects.create(owner=2, name="Private ledger", body="Private text")
        Article.objects.create(owner=1, name="Second article")
        self.assertEqual(process_batch().processed, 2)
        Article.objects.filter(pk=article.pk).update(owner=1, name="Pending ledger")
        references = [(Article, article.pk)]
        self.assertEqual(search.lookup(references=references, context=CONTEXT), [])
        batch_committed, resume = Event(), Event()

        def pause_between_batches(queryset, key, batch_size):
            for ids in _pages(queryset, key, batch_size):
                yield ids
                if queryset.model is Article and not batch_committed.is_set():
                    batch_committed.set()
                    if not resume.wait(10):
                        raise RuntimeError("Rebuild was not released.")

        def rebuild():
            call_command("pgsnoop_rebuild", "catalog.Article", "--batch-size=1", stdout=StringIO())

        with (
            patch("pgsnoop.maintenance._pages", side_effect=pause_between_batches),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            rebuilt = pool.submit(in_thread, rebuild)
            try:
                self.assertTrue(batch_committed.wait(5))
                Article.objects.filter(pk=article.pk).update(
                    name="Current ledger", body="Shareable text"
                )
                self.assertEqual(search.lookup(references=references, context=CONTEXT), [])
            finally:
                resume.set()
            rebuilt.result(timeout=5)

        (hit,) = search.lookup(references=references, context=CONTEXT)
        self.assertEqual((hit.title, hit.description), ("Current ledger", "Shareable text"))
        self.assertFalse(OutboxEvent.objects.exists())

    def test_writes_do_not_wait_for_a_worker_rendering_their_object(self):
        original = Article.objects.create(owner=1, name="First draft", body="one")
        second = Article.objects.create(owner=1, name="Second draft", body="two")
        render_started, unblock = Event(), Event()
        index = search.indexes[Article]
        render = index.render

        def block_first(instance):
            if instance.pk == original.pk:
                render_started.set()
                if not unblock.wait(10):
                    raise RuntimeError("Renderer was not released.")
            return render(instance)

        with patch.object(index, "render", side_effect=block_first):
            with ThreadPoolExecutor(max_workers=1) as pool:
                worker = pool.submit(in_thread, lambda: process_batch(batch_size=1))
                try:
                    self.assertTrue(render_started.wait(5))
                    # Another worker skips the leased event.
                    self.assertEqual(process_batch(), BatchResult(1, 0, 0))
                    self.assertEqual(find("Second draft")[0].object_id, str(second.pk))
                    started = monotonic()
                    Article.objects.filter(pk=original.pk).update(name="Revised draft")
                    waited = monotonic() - started
                finally:
                    unblock.set()
                self.assertLess(waited, 0.1)
                # The render of the replaced revision is discarded.
                self.assertEqual(worker.result(timeout=5), BatchResult(0, 0, 0, 1))
        self.assertEqual(OutboxEvent.objects.get().object_id, str(original.pk))
        self.assertEqual(find("First draft"), [])
        self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        self.assertEqual(find("Revised draft")[0].object_id, str(original.pk))

    @tag("direct_connection")
    def test_related_and_root_writes_do_not_lose_concurrent_changes(self):
        country = Country.objects.create(name="Nepal")
        began, release, update_ready = Event(), Event(), Event()
        writers = {}

        def create_root():
            with transaction.atomic():
                Customer.objects.create(name="Shipping", owner=1, country=country, business_id="C1")
                began.set()
                if not release.wait(10):
                    raise RuntimeError("Insert was not released.")

        def change_relation():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                writers["pid"] = cursor.fetchone()[0]
            update_ready.set()
            Country.objects.filter(pk=country.pk).update(name="Bhutan")

        with ThreadPoolExecutor(max_workers=2) as pool:
            create = pool.submit(in_thread, create_root)
            try:
                self.assertTrue(began.wait(5))
                update = pool.submit(in_thread, change_relation)
                self.assertTrue(update_ready.wait(5))
                self.assertTrue(wait_for_lock(writers["pid"]))
            finally:
                release.set()
            create.result(timeout=5)
            update.result(timeout=5)
        self.assertEqual(find("Nepal"), [])
        self.assertEqual(find("Bhutan")[0].title, "Shipping")

    def test_rebuild_and_reconciliation_repair_orphans_and_missing_documents(self):
        customer = Customer.objects.create(name="Found after repair", owner=1, business_id="R-901")
        article = Article.objects.create(owner=1, name="A page", body="Unprocessed text")
        SearchDocument.objects.all().delete()
        SearchDocument.objects.create(
            content_type="catalog.customer",
            object_id="999999",
            title="Orphan",
            searchable_text="",
            vector="",
            schema_version=1,
        )
        out = StringIO()
        call_command("pgsnoop_reconcile", "catalog.Customer", "--batch-size=1", stdout=out)
        self.assertIn("orphan candidates 1", out.getvalue())
        self.assertEqual(find("R-901")[0].object_id, str(customer.pk))
        self.assertFalse(SearchDocument.objects.filter(object_id="999999").exists())
        call_command("pgsnoop_rebuild", "catalog.Article", stdout=out)
        self.assertEqual(find("A page")[0].object_id, str(article.pk))
        call_command("pgsnoop_inspect", "catalog.Article", stdout=out)
        self.assertIn("expected_version=1", out.getvalue())

    def test_deployment_check_finds_disabled_triggers(self):
        from pgsnoop.checks import check_database

        self.assertEqual(check_database(None, databases=["default"]), [])
        trigger = names(Contract) + "_insert_0"
        with connection.cursor() as cursor:
            cursor.execute(f'ALTER TABLE catalog_contract DISABLE TRIGGER "{trigger}"')
        try:
            errors = check_database(None, databases=["default"])
            self.assertTrue(
                any(error.id == "pgsnoop.E004" and trigger in error.msg for error in errors)
            )
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f'ALTER TABLE catalog_contract ENABLE TRIGGER "{trigger}"')


class AutocommitSearchTests(TransactionTestCase):
    def test_unique_identifier_stops_after_one_statement_at_the_normal_page_size(self):
        customer = Customer.objects.create(name="Visible", owner=1, business_id="CP-1234")
        Contract.objects.create(title="Private duplicate", owner=2, number="CP-1234")
        Customer.objects.create(name="Related", owner=1, business_id="CP-1234-B")
        with CaptureQueriesContext(connection) as captured:
            response = search.search_response(
                query="CP-1234",
                context=CONTEXT,
                strategies=(IdentifierMatch(stop_on_unique=True), *DEFAULT_STRATEGIES[1:]),
            )
        self.assertTrue(response.complete)
        self.assertEqual([hit.object_id for hit in response.results], [str(customer.pk)])
        self.assertEqual(len(captured), 1)

    def test_each_statement_carries_its_settings_in_one_message(self):
        Customer.objects.create(name="Visible", owner=1, business_id="CP-1234")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout'), current_setting('jit')")
            before = cursor.fetchone()
        options = SearchOptions(timeout_ms=500, jit=False, work_mem_kb=2048)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(find("CP-1234", limit=1, options=options)[0].tier, Tier.IDENTIFIER)
        # No BEGIN, separate set_config or COMMIT: one message per search statement.
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["sql"].startswith("SELECT set_config("))
        self.assertIn('FROM "pgsnoop_searchdocument"', captured[0]["sql"])
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout'), current_setting('jit')")
            self.assertEqual(cursor.fetchone(), before)

    def test_timeout_in_the_same_message_cancels_and_keeps_completed_tiers(self):
        customer = Customer.objects.create(name="Visible", owner=1, business_id="CP-1234")
        Customer.objects.create(name="Slow-tier candidate", owner=1)
        response = search.search_response(
            query="CP-1234",
            context=CONTEXT,
            strategies=[DEFAULT_STRATEGIES[0], SlowMatch()],
            limit=2,
            options=SearchOptions(timeout_ms=200, jit=False),
        )
        self.assertEqual([hit.object_id for hit in response.results], [str(customer.pk)])
        self.assertFalse(response.complete)
        self.assertEqual(Customer.objects.count(), 2)

    def test_lookup_carries_the_deadline_in_the_same_message(self):
        customer = Customer.objects.create(name="Visible", owner=1)
        with CaptureQueriesContext(connection) as captured:
            hits = search.lookup(references=[(Customer, customer.pk)], context=CONTEXT)
        self.assertEqual([hit.object_id for hit in hits], [str(customer.pk)])
        self.assertEqual(len(captured), 1)
        self.assertIn("set_config('statement_timeout'", captured[0]["sql"])


class DedicatedAliasTests(TransactionTestCase):
    databases = {"default", "search"}

    @override_settings(PGSNOOP_SEARCH_ALIAS="search")
    def test_search_connection_reads_committed_permissions_and_documents(self):
        customer = Customer.objects.create(name="Dedicated session", owner=1, business_id="DE-1")
        self.assertEqual(find("DE-1", models=[Customer], limit=1)[0].object_id, str(customer.pk))
        Customer.objects.filter(pk=customer.pk).update(owner=9)
        self.assertEqual(find("DE-1", models=[Customer], limit=1), [])
