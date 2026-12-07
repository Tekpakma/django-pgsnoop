import json
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import timedelta
from io import StringIO
from threading import Event
from time import monotonic
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pgsnoop import search
from pgsnoop.maintenance import refresh_index
from pgsnoop.management.commands import pgsnoop_worker
from pgsnoop.models import OutboxEvent, RelatedEvent, SearchDocument
from pgsnoop.outbox import BatchResult, OutboxLag, drain, enqueue, lag, process_batch

from .catalog.models import Article, Country, Customer, Shipment, Supplier
from .test_sync import in_thread


def advisory_locks():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
        return cursor.fetchone()[0]


def related_events():
    return set(RelatedEvent.objects.values_list("content_type", "relation", "object_id"))


def shipment(pk):
    document = SearchDocument.objects.get(content_type="catalog.shipment", object_id=pk)
    return document.searchable_text, document.metadata


class DeferredFanOutTests(TransactionTestCase):
    def test_related_updates_fan_out_only_through_the_worker(self):
        supplier = Supplier.objects.create(code="S-1", name="Fjord Freight")
        other = Supplier.objects.create(code="S-2", name="Other Freight")
        crates = [
            Shipment.objects.create(owner=1, title=f"Crate {n}", supplier=supplier)
            for n in range(3)
        ]
        unrelated = Shipment.objects.create(owner=1, title="Barrel", supplier=other)
        self.assertEqual(process_batch(), BatchResult(4, 0, 0))
        revision = SearchDocument.objects.get(object_id=unrelated.pk).revision

        Supplier.objects.filter(pk=supplier.pk).update(name="Fjord Freight")
        self.assertFalse(RelatedEvent.objects.exists())
        Supplier.objects.filter(pk=supplier.pk).update(name="Harbour Freight")
        # The write queued the referenced key, not the primary key, and rendered nothing.
        self.assertEqual(related_events(), {("catalog.shipment", "supplier", "S-1")})
        self.assertFalse(OutboxEvent.objects.exists())
        self.assertEqual(shipment(crates[0].pk)[0], "Crate 0 Fjord Freight")

        self.assertEqual(process_batch(), BatchResult(3, 0, 1))
        self.assertFalse(RelatedEvent.objects.exists())
        self.assertEqual(
            [shipment(crate.pk)[0] for crate in crates],
            [f"Crate {n} Harbour Freight" for n in range(3)],
        )
        self.assertEqual(SearchDocument.objects.get(object_id=unrelated.pk).revision, revision)

    def test_repointing_foreign_keys_on_the_path_refreshes_the_roots(self):
        norway, chile = Country.objects.bulk_create([Country(name="Norway"), Country(name="Chile")])
        supplier = Supplier.objects.create(code="S-1", name="Fjord", country=norway)
        crate = Shipment.objects.create(owner=1, title="Crate", supplier=supplier)
        drain()
        self.assertEqual(shipment(crate.pk), ("Crate Fjord", {"country": "Norway"}))

        Supplier.objects.filter(pk=supplier.pk).update(country=chile)
        self.assertEqual(related_events(), {("catalog.shipment", "supplier", "S-1")})
        drain()
        self.assertEqual(shipment(crate.pk), ("Crate Fjord", {"country": "Chile"}))

        Country.objects.filter(pk=chile.pk).update(name="Peru")
        self.assertIn(("catalog.shipment", "supplier__country", str(chile.pk)), related_events())
        drain()
        self.assertEqual(shipment(crate.pk), ("Crate Fjord", {"country": "Peru"}))

        # The root's own foreign key queues the root.
        Supplier.objects.create(code="S-9", name="Coastal", country=norway)
        Shipment.objects.filter(pk=crate.pk).update(supplier_id="S-9")
        self.assertEqual(related_events(), set())
        self.assertEqual(
            list(OutboxEvent.objects.values_list("object_id", flat=True)), [str(crate.pk)]
        )
        drain()
        self.assertEqual(shipment(crate.pk), ("Crate Coastal", {"country": "Norway"}))

        # A referenced key can change together with its references in one transaction.
        with transaction.atomic():
            Supplier.objects.filter(code="S-9").update(code="S-10", name="Renamed")
            Shipment.objects.filter(supplier_id="S-9").update(supplier_id="S-10")
        self.assertEqual(
            related_events(),
            {("catalog.shipment", "supplier", "S-9"), ("catalog.shipment", "supplier", "S-10")},
        )
        drain()
        self.assertEqual(shipment(crate.pk), ("Crate Renamed", {"country": "Norway"}))

        # Deferred constraints let a transaction delete a referenced key and insert it again.
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("DELETE FROM catalog_supplier WHERE code = 'S-10'")
            cursor.execute("INSERT INTO catalog_supplier (code, name) VALUES ('S-10', 'Replaced')")
        self.assertEqual(related_events(), {("catalog.shipment", "supplier", "S-10")})
        drain()
        self.assertEqual(shipment(crate.pk), ("Crate Replaced", {}))

        # Deleting a related row clears the reference through the root, which queues it.
        Supplier.objects.filter(code="S-10").delete()
        drain()
        self.assertEqual(shipment(crate.pk)[1], {})

    def test_writes_to_outbox_indexes_take_no_advisory_lock(self):
        with transaction.atomic():
            supplier = Supplier.objects.create(code="S-1", name="Fjord")
            crate = Shipment.objects.create(owner=1, title="Crate", supplier=supplier)
            Supplier.objects.filter(pk=supplier.pk).update(name="Harbour")
            Shipment.objects.filter(pk=crate.pk).update(title="Box")
            article = Article.objects.create(owner=1, name="Routes", body="text")
            Article.objects.filter(pk=article.pk).update(name="Lanes")
            Shipment.objects.filter(pk=crate.pk).delete()
            self.assertEqual(advisory_locks(), 0)
        # Trigger indexes with dependencies still serialize related writes.
        with transaction.atomic():
            Customer.objects.create(name="Shipping", owner=1, business_id="C-1")
            self.assertEqual(advisory_locks(), 1)

        index = search.indexes[Shipment]
        Shipment.objects.create(owner=1, title="Pallet", supplier=supplier)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(refresh_index(Shipment, index, full=True).source_rows, 1)
        self.assertFalse([q for q in captured if "pg_advisory_xact_lock" in q["sql"]])
        self.assertFalse([q for q in captured if "FOR UPDATE" in q["sql"]])

    def test_concurrent_writers_to_related_tables_do_not_wait_for_each_other(self):
        first, second = Supplier.objects.bulk_create(
            [Supplier(code="S-1", name="Fjord"), Supplier(code="S-2", name="Coastal")]
        )
        began, release = Event(), Event()

        def hold():
            with transaction.atomic():
                Supplier.objects.filter(pk=first.pk).update(name="Harbour")
                began.set()
                if not release.wait(10):
                    raise RuntimeError("Writer was not released.")

        with ThreadPoolExecutor(max_workers=2) as pool:
            held = pool.submit(in_thread, hold)
            try:
                self.assertTrue(began.wait(5))
                update = pool.submit(
                    in_thread,
                    lambda: Supplier.objects.filter(pk=second.pk).update(name="Inland"),
                )
                self.assertEqual(update.result(timeout=5), 1)
            finally:
                release.set()
            held.result(timeout=5)

    def test_root_inserts_and_related_updates_race_in_either_order(self):
        supplier = Supplier.objects.create(code="S-1", name="Old name")
        for related_first in (False, True):
            with self.subTest(related_first=related_first):
                Supplier.objects.filter(pk=supplier.pk).update(name="Old name")
                drain()
                began, release = Event(), Event()
                crates = []

                def insert_root():
                    crates.append(
                        Shipment.objects.create(owner=1, title="Crate", supplier=supplier)
                    )

                def update_related():
                    Supplier.objects.filter(pk=supplier.pk).update(name="New name")

                first, second = (
                    (update_related, insert_root)
                    if related_first
                    else (insert_root, update_related)
                )

                def held_open():
                    with transaction.atomic():
                        first()
                        began.set()
                        if not release.wait(10):
                            raise RuntimeError("Writer was not released.")

                with ThreadPoolExecutor(max_workers=2) as pool:
                    held = pool.submit(in_thread, held_open)
                    try:
                        self.assertTrue(began.wait(5))
                        # The second writer commits while the first transaction is open.
                        try:
                            pool.submit(in_thread, second).result(timeout=5)
                        except FutureTimeout:
                            self.fail("The second writer waited for the first.")
                        drain()
                        if related_first:
                            # Rendered before the related update committed.
                            self.assertEqual(shipment(crates[0].pk)[0], "Crate Old name")
                    finally:
                        release.set()
                    held.result(timeout=5)
                self.assertEqual(drain().failed, 0)
                self.assertEqual(shipment(crates[0].pk)[0], "Crate New name")
                self.assertFalse(OutboxEvent.objects.exists() or RelatedEvent.objects.exists())

    def test_drain_runs_batches_until_nothing_is_due(self):
        Article.objects.bulk_create(
            [Article(owner=1, name=f"Article {n}", body="text") for n in range(3)]
        )
        self.assertEqual(drain(batch_size=1, max_batches=2), BatchResult(2, 0, 0))
        self.assertEqual(drain(batch_size=1, max_seconds=0), BatchResult(1, 0, 0))
        self.assertEqual(drain(), BatchResult(0, 0, 0))

        supplier = Supplier.objects.create(code="S-1", name="Fjord")
        Shipment.objects.bulk_create(
            [Shipment(owner=1, title=f"Crate {n}", supplier=supplier) for n in range(2)]
        )
        self.assertEqual(drain(), BatchResult(2, 0, 0))
        Supplier.objects.filter(pk=supplier.pk).update(name="Harbour")
        self.assertEqual(drain(batch_size=1), BatchResult(2, 0, 1))
        self.assertEqual(lag(), OutboxLag(0, 0, None))

    def test_lag_reports_due_work_and_the_oldest_change(self):
        supplier = Supplier.objects.create(code="S-1", name="Fjord")
        Shipment.objects.create(owner=1, title="Crate", supplier=supplier)
        Article.objects.create(owner=1, name="Later", body="text")
        OutboxEvent.objects.filter(content_type="catalog.article").update(
            available_at=timezone.now() + timedelta(hours=1)
        )
        OutboxEvent.objects.filter(content_type="catalog.shipment").update(
            queued_at=timezone.now() - timedelta(minutes=5)
        )
        Supplier.objects.filter(pk=supplier.pk).update(name="Harbour")
        current = lag()
        self.assertEqual((current.due, current.related), (1, 1))
        self.assertGreaterEqual(current.oldest_seconds, 300)

        out = StringIO()
        call_command("pgsnoop_inspect", "catalog.Shipment", "--json", stdout=out)
        queue = json.loads(out.getvalue())["catalog.shipment"]
        self.assertEqual(queue["related_pending"], 1)
        self.assertGreaterEqual(queue["oldest_related_age_seconds"], 0)

        drain()
        self.assertEqual(lag(), OutboxLag(0, 0, None))
        OutboxEvent.objects.update(available_at=timezone.now())
        self.assertEqual(lag().due, 1)

    def test_events_of_undeclared_paths_are_discarded(self):
        RelatedEvent.objects.create(content_type="catalog.shipment", relation="gone", object_id="1")
        self.assertEqual(process_batch(), BatchResult(0, 0, 0))
        self.assertFalse(RelatedEvent.objects.exists())

    # LISTEN needs a session of its own.
    @tag("direct_connection")
    def test_listening_worker_wakes_up_on_commit(self):
        waiting = Event()
        wait = pgsnoop_worker._wait

        def notice(listener, timeout):
            waiting.set()
            wait(listener, timeout)

        out = StringIO()
        with (
            patch.object(pgsnoop_worker, "_wait", side_effect=notice) as waited,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            worker = pool.submit(
                in_thread,
                lambda: call_command(
                    "pgsnoop_worker",
                    "--listen",
                    "--poll-interval=30",
                    "--max-seconds=4",
                    stdout=out,
                ),
            )
            self.assertTrue(waiting.wait(5))
            committed = monotonic()
            article = Article.objects.create(owner=1, name="Woken", body="text")
            published = SearchDocument.objects.filter(object_id=article.pk)
            while not published.exists():
                # Without a notification the worker would sleep until its deadline.
                self.assertLess(monotonic() - committed, 2)
                Event().wait(0.01)
            worker.result(timeout=10)
        self.assertTrue(all(call.args[1] <= 30 for call in waited.call_args_list))
        self.assertEqual(out.getvalue(), "Processed 1, failed 0, expanded 0\n")

    # Session settings and LISTEN need a session of their own.
    @tag("direct_connection")
    def test_notifications_can_be_switched_off(self):
        received = []

        def write_and_receive():
            Article.objects.create(owner=1, name="Notified", body="text")
            enqueue(Article, ["1"])
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")

        with connection.cursor() as cursor:
            cursor.execute('LISTEN "pgsnoop_outbox"')
        connection.connection.add_notify_handler(received.append)
        try:
            write_and_receive()
            self.assertEqual(len(received), 2)
            with connection.cursor() as cursor:
                cursor.execute("SET pgsnoop.notify = off")
            write_and_receive()
            self.assertEqual(len(received), 2)
        finally:
            connection.connection.remove_notify_handler(received.append)
            with connection.cursor() as cursor:
                cursor.execute("RESET pgsnoop.notify")
                cursor.execute('UNLISTEN "pgsnoop_outbox"')


class LeaseTests(TransactionTestCase):
    def blocked_renderer(self, article, started, release, renders):
        index = search.indexes[Article]
        render = index.render

        def block(instance):
            renders.append((instance.pk, instance.name))
            if instance.pk == article.pk and len(renders) == 1:
                started.set()
                if not release.wait(10):
                    raise RuntimeError("Renderer was not released.")
            return render(instance)

        return patch.object(index, "render", side_effect=block)

    def test_two_workers_never_publish_an_older_revision_over_a_newer_one(self):
        article = Article.objects.create(owner=1, name="Old title", body="text")
        started, release, renders = Event(), Event(), []
        with (
            self.blocked_renderer(article, started, release, renders),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            slow = pool.submit(in_thread, process_batch)
            try:
                self.assertTrue(started.wait(5))
                # The leased revision is not due for anyone else.
                self.assertEqual(process_batch(), BatchResult(0, 0, 0))
                Article.objects.filter(pk=article.pk).update(name="New title")
                self.assertEqual(process_batch(), BatchResult(1, 0, 0))
            finally:
                release.set()
            self.assertEqual(slow.result(timeout=5), BatchResult(0, 0, 0, 1))
        self.assertEqual(renders, [(article.pk, "Old title"), (article.pk, "New title")])
        self.assertEqual(SearchDocument.objects.get(object_id=article.pk).title, "New title")
        self.assertFalse(OutboxEvent.objects.exists())

    def test_a_crashed_worker_leaves_its_events_due_after_the_lease(self):
        article = Article.objects.create(owner=1, name="Crashed", body="text")
        with (
            patch("pgsnoop.outbox.LEASE_SECONDS", 0.5),
            patch.object(search.indexes[Article], "render", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            process_batch()
        event = OutboxEvent.objects.get()
        self.assertEqual((event.revision, event.attempts), (1, 0))
        self.assertEqual(process_batch(), BatchResult(0, 0, 0))
        Event().wait(0.6)
        self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        self.assertEqual(SearchDocument.objects.get(object_id=article.pk).title, "Crashed")

    def test_a_writer_holding_the_event_neither_waits_nor_is_waited_for(self):
        article = Article.objects.create(owner=1, name="Draft", body="text")
        started, release, renders = Event(), Event(), []
        written, finish = Event(), Event()

        def write_and_roll_back():
            with transaction.atomic():
                Article.objects.filter(pk=article.pk).update(name="Abandoned")
                written.set()
                if not finish.wait(10):
                    raise RuntimeError("Writer was not released.")
                transaction.set_rollback(True)

        with (
            patch("pgsnoop.outbox.LEASE_SECONDS", 1),
            self.blocked_renderer(article, started, release, renders),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            worker = pool.submit(in_thread, process_batch)
            try:
                self.assertTrue(started.wait(5))
                writer = pool.submit(in_thread, write_and_roll_back)
                self.assertTrue(written.wait(5))
                release.set()
                # The worker cannot tell whether the open write will commit and leaves the
                # event to its lease.
                self.assertEqual(worker.result(timeout=5), BatchResult(0, 0, 0, 1))
            finally:
                release.set()
                finish.set()
            writer.result(timeout=5)
            self.assertEqual(process_batch(), BatchResult(0, 0, 0))
            Event().wait(1.1)
            self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        self.assertEqual(SearchDocument.objects.get(object_id=article.pk).title, "Draft")


class RelatedEventMigrationTests(TransactionTestCase):
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets or executor.loader.graph.leaf_nodes())

    def test_migration_keeps_events_queued_by_earlier_triggers(self):
        self.migrate([("pgsnoop", "0002_outbox_queued_at"), ("catalog", "0006_search_triggers")])
        try:
            country = Country.objects.create(name="Suriname")
            article = Article.objects.create(owner=1, name="Routes", body="Ocean", country=country)
            Country.objects.filter(pk=country.pk).update(name="Guyana")
            with connection.cursor() as cursor:
                cursor.execute("SELECT object_id, revision FROM pgsnoop_outboxevent")
                self.assertEqual(cursor.fetchall(), [(str(article.pk), 2)])
        finally:
            self.migrate(None)
        self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        document = SearchDocument.objects.get(object_id=article.pk)
        self.assertIn("Guyana", document.searchable_text)
        Country.objects.filter(pk=country.pk).update(name="Belize")
        # One related event for each outbox index that reads countries.
        self.assertEqual(process_batch(), BatchResult(1, 0, 2))
