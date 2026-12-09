import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.writer import MigrationWriter
from django.test import TestCase, TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pgsnoop import (
    KeywordField,
    RenderedDocument,
    SearchContext,
    SearchIndex,
    StoredField,
    TextField,
    search,
)
from pgsnoop.checks import check_database
from pgsnoop.indexing import definition
from pgsnoop.maintenance import refresh_index
from pgsnoop.migration_plan import _SQL, _SQLSerializer, build_migrations, pending_changes
from pgsnoop.models import OutboxEvent, RelatedEvent, SearchDocument, SearchKeyword
from pgsnoop.outbox import BatchResult, OutboxLag, drain, enqueue, lag, process_batch

from .catalog.models import (
    Article,
    Country,
    Customer,
    Group,
    Network,
    Pool,
    Region,
    Shipment,
    Subnet,
    Supplier,
    VirtualAddress,
)
from .catalog.search_indexes import ArticleIndex
from .test_search import find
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

    def test_unindexed_updates_skip_the_outbox_unless_render_is_overridden(self):
        region_a = Region.objects.create(name="North")
        region_b = Region.objects.create(name="South")
        country = Country.objects.create(name="Norway", region=region_a)
        supplier = Supplier.objects.create(code="S-1", name="Fjord", country=country)
        crate = Shipment.objects.create(owner=1, title="Crate", supplier=supplier)
        article = Article.objects.create(owner=1, name="Routes", body="text", country=country)
        drain()

        # Shipment uses the default render() on concrete columns: unindexed writes queue nothing
        # and leave the document visible.
        Shipment.objects.filter(pk=crate.pk).update(owner=2)
        Country.objects.filter(pk=country.pk).update(region=region_b)
        self.assertFalse(OutboxEvent.objects.filter(content_type="catalog.shipment").exists())
        self.assertFalse(RelatedEvent.objects.filter(content_type="catalog.shipment").exists())
        self.assertEqual(
            [
                row.object_id
                for row in search.search(
                    query="Crate", context=SearchContext(attributes={"principal": 2})
                )
            ],
            [str(crate.pk)],
        )

        # Article overrides render(), so any root or related write still queues it.
        self.assertTrue(RelatedEvent.objects.filter(content_type="catalog.article").exists())
        drain()
        Article.objects.filter(pk=article.pk).update(owner=2)
        self.assertTrue(OutboxEvent.objects.filter(content_type="catalog.article").exists())
        drain()

        # Non-column sources (properties or FK objects whose __str__ may read other columns)
        # disable column guards automatically.
        class PropertyIndex(SearchIndex[Shipment]):
            synchronization = "outbox"
            title = TextField("computed_title")

        class RelationObjectIndex(SearchIndex[Shipment]):
            synchronization = "outbox"
            dependencies = ("supplier",)
            title = TextField("title")
            supplier = StoredField("supplier")

        self.assertTrue(definition(Shipment, search.indexes[Shipment]).column_guarded)
        self.assertFalse(definition(Article, search.indexes[Article]).column_guarded)
        self.assertFalse(definition(Shipment, PropertyIndex()).column_guarded)
        self.assertFalse(definition(Shipment, RelationObjectIndex()).column_guarded)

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


class CodeArticleIndex(ArticleIndex):
    code = KeywordField("name", boost=7)


def statements(captured, fragment):
    return [query["sql"] for query in captured if fragment in query["sql"]]


class BatchedPublishingTests(TransactionTestCase):
    def addresses(self, count):
        group = Group.objects.create(name="Operations")
        network = Network.objects.create(name="Core", group=group)
        pool = Pool.objects.create(
            name="Edge", subnet=Subnet.objects.create(name="Lan", network=network)
        )
        VirtualAddress.objects.bulk_create(
            [VirtualAddress(name=f"vip {n}", pool=pool) for n in range(count)]
        )
        return group

    def test_a_batch_reads_its_objects_with_one_query_per_model(self):
        counts = []
        for size in (2, 40):
            with self.subTest(size=size):
                group = self.addresses(size)
                Article.objects.bulk_create(
                    [
                        Article(owner=1, name=f"Article {size}-{n}", body="x" * n)
                        for n in range(size)
                    ]
                )
                with CaptureQueriesContext(connection) as captured:
                    self.assertEqual(process_batch(), BatchResult(2 * size, 0, 0))
                self.assertEqual(len(statements(captured, 'FROM "catalog_article"')), 1)
                self.assertEqual(len(statements(captured, 'FROM "catalog_virtualaddress"')), 1)
                self.assertEqual(len(statements(captured, "pgsnoop_searchdocument")), 2)
                counts.append(len(captured))
                # The index's renderer, select_related paths and access keys still apply.
                article = SearchDocument.objects.get(title=f"Article {size}-1")
                self.assertEqual(article.metadata, {"length": 1})
                keyed = SearchDocument.objects.filter(
                    content_type="catalog.virtualaddress", access_keys=[f"group:{group.pk}"]
                )
                self.assertEqual(keyed.count(), size)
        self.assertEqual(counts[0], counts[1])

    def test_one_failing_render_or_write_leaves_the_others_published(self):
        articles = Article.objects.bulk_create(
            [Article(owner=1, name=f"Article {n}", body="text") for n in range(4)]
        )
        index = search.indexes[Article]
        render = index.render
        broken = {articles[1].pk: "render", articles[2].pk: "write"}

        def flaky(instance):
            if broken.get(instance.pk) == "render":
                raise ValueError("bad data")
            if broken.get(instance.pk) == "write":
                # PostgreSQL text cannot contain NUL, so writing this document fails.
                return RenderedDocument({"title": "Broken\x00title"})
            return render(instance)

        with (
            patch.object(index, "render", side_effect=flaky),
            self.assertLogs("pgsnoop", "WARNING") as logs,
        ):
            self.assertEqual(process_batch(), BatchResult(2, 2, 0))
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(
            set(SearchDocument.objects.values_list("object_id", flat=True)),
            {str(articles[0].pk), str(articles[3].pk)},
        )
        events = {event.object_id: event for event in OutboxEvent.objects.all()}
        self.assertEqual(set(events), {str(articles[1].pk), str(articles[2].pk)})
        self.assertEqual(events[str(articles[1].pk)].last_error, "ValueError")
        self.assertEqual(events[str(articles[2].pk)].attempts, 1)
        self.assertNotEqual(events[str(articles[2].pk)].last_error, "")
        self.assertTrue(all(event.available_at > timezone.now() for event in events.values()))

        OutboxEvent.objects.update(available_at=timezone.now())
        self.assertEqual(process_batch(), BatchResult(2, 0, 0))
        self.assertEqual(SearchDocument.objects.count(), 4)

    def test_unreadable_objects_fail_alone(self):
        article = Article.objects.create(owner=1, name="Readable", body="text")
        enqueue(Article, ["not-a-number", "999999999", "99999999999999999999"])
        enqueue(VirtualAddress, ["not-a-uuid"])
        with self.assertLogs("pgsnoop", "WARNING"):
            self.assertEqual(process_batch(), BatchResult(3, 2, 0))
        self.assertEqual(
            sorted(OutboxEvent.objects.values_list("object_id", "last_error")),
            [("not-a-number", "ValueError"), ("not-a-uuid", "ValidationError")],
        )
        self.assertEqual(
            list(SearchDocument.objects.values_list("object_id", flat=True)), [str(article.pk)]
        )

        # A query that fails fails the events of its model only.
        OutboxEvent.objects.all().delete()
        Article.objects.create(owner=1, name="Second", body="text")
        self.addresses(1)
        with (
            patch.object(type(search.indexes[Article]), "dependencies", ("missing",)),
            self.assertLogs("pgsnoop", "WARNING"),
        ):
            self.assertEqual(process_batch(), BatchResult(1, 1, 0))
        self.assertEqual(OutboxEvent.objects.get().content_type, "catalog.article")

    def test_a_revision_replaced_during_the_batch_is_not_acknowledged(self):
        first, second = Article.objects.bulk_create(
            [
                Article(owner=1, name="First", body="text"),
                Article(owner=1, name="Second", body="text"),
            ]
        )
        index = search.indexes[Article]
        render = index.render

        def write_meanwhile(instance):
            if instance.pk == first.pk:
                # Committed after the batch read the second article.
                Article.objects.filter(pk=second.pk).update(name="Second, revised")
            return render(instance)

        with patch.object(index, "render", side_effect=write_meanwhile):
            self.assertEqual(process_batch(), BatchResult(1, 0, 0, 1))
        self.assertEqual(SearchDocument.objects.get().title, "First")
        self.assertEqual(OutboxEvent.objects.get().object_id, str(second.pk))
        self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        self.assertEqual(SearchDocument.objects.get(object_id=second.pk).title, "Second, revised")

    def test_an_event_a_writer_holds_does_not_hold_back_the_others(self):
        first, second = Article.objects.bulk_create(
            [
                Article(owner=1, name="First", body="text"),
                Article(owner=1, name="Second", body="text"),
            ]
        )
        index = search.indexes[Article]
        render = index.render
        written, finish = Event(), Event()

        def hold():
            with transaction.atomic():
                Article.objects.filter(pk=second.pk).update(name="Second, revised")
                written.set()
                if not finish.wait(10):
                    raise RuntimeError("Writer was not released.")

        with ThreadPoolExecutor(max_workers=1) as pool:

            def start_writer(instance):
                if instance.pk == first.pk and not written.is_set():
                    pool.submit(in_thread, hold)
                    self.assertTrue(written.wait(5))
                return render(instance)

            try:
                with patch.object(index, "render", side_effect=start_writer):
                    self.assertEqual(process_batch(), BatchResult(1, 0, 0, 1))
            finally:
                finish.set()
        self.assertEqual(SearchDocument.objects.get().title, "First")
        self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        self.assertEqual(SearchDocument.objects.get(object_id=second.pk).title, "Second, revised")

    def test_deletions_changes_and_keywords_are_written_together(self):
        with patch.dict(search.indexes, {Article: CodeArticleIndex()}):
            articles = Article.objects.bulk_create(
                [Article(owner=1, name=f"AR-{n}", body="text") for n in range(4)]
            )
            self.assertEqual(process_batch(), BatchResult(4, 0, 0))
            self.assertEqual(SearchKeyword.objects.count(), 4)
            Article.objects.filter(pk__in=[articles[0].pk, articles[1].pk]).delete()
            Article.objects.filter(pk=articles[2].pk).update(name="AR-renamed")
            enqueue(Article, [articles[3].pk])
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(process_batch(), BatchResult(4, 0, 0))
            self.assertEqual(len(statements(captured, "pgsnoop_searchdocument")), 1)
        self.assertEqual(
            sorted(SearchDocument.objects.values_list("object_id", "title")),
            sorted([(str(articles[2].pk), "AR-renamed"), (str(articles[3].pk), "AR-3")]),
        )
        self.assertEqual(
            sorted(SearchKeyword.objects.values_list("value", "boost")),
            [("ar-3", 7), ("ar-renamed", 7)],
        )
        # Without keyword fields, the stored keywords are removed.
        enqueue(Article, [articles[2].pk])
        self.assertEqual(process_batch(), BatchResult(1, 0, 0))
        self.assertEqual(list(SearchKeyword.objects.values_list("value", flat=True)), ["ar-3"])

    def test_documents_are_published_in_groups(self):
        Article.objects.bulk_create(
            [Article(owner=1, name=f"Article {n}", body="text") for n in range(5)]
        )
        with (
            patch("pgsnoop.outbox.PUBLISH_DOCUMENTS", 2),
            CaptureQueriesContext(connection) as captured,
        ):
            self.assertEqual(process_batch(), BatchResult(5, 0, 0))
        self.assertEqual(len(statements(captured, 'DELETE FROM "pgsnoop_outboxevent"')), 3)
        enqueue(Article, Article.objects.values_list("pk", flat=True))
        with (
            patch("pgsnoop.outbox.PUBLISH_SECONDS", 0),
            CaptureQueriesContext(connection) as captured,
        ):
            self.assertEqual(process_batch(), BatchResult(5, 0, 0))
        self.assertEqual(len(statements(captured, 'DELETE FROM "pgsnoop_outboxevent"')), 5)


class DrainInTestCaseTests(TestCase):
    def test_drain_publishes_inside_the_test_transaction(self):
        article = Article.objects.create(owner=1, name="Inside a test", body="text")
        self.assertEqual(drain(), BatchResult(1, 0, 0))
        self.assertEqual(find("Inside a test")[0].object_id, str(article.pk))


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

    def test_full_migration_roundtrip_forward_and_backward(self):
        # Downgrade across all trigger migrations and every pgsnoop migration (including
        # CONCURRENTLY index removal/rebuild in 0005), then migrate back to the leaves.
        self.migrate([("pgsnoop", "0001_initial"), ("catalog", "0002_contract_address")])
        try:
            self.migrate(None)
        finally:
            self.migrate(None)
        self.assertEqual(check_database(None, databases=["default"]), [])
        group = Group.objects.create(name="Alpha")
        network = Network.objects.create(name="Net", group=group)
        subnet = Subnet.objects.create(name="Sub", network=network)
        pool = Pool.objects.create(name="Pool", subnet=subnet)
        vip = VirtualAddress.objects.create(name="vip-roundtrip", pool=pool)
        Customer.objects.create(name="Roundtrip", owner=1, business_id="RT-1")
        self.assertEqual(drain(), BatchResult(1, 0, 0))
        self.assertEqual(find("RT-1")[0].title, "Roundtrip")
        hits = search.search(
            query="vip-roundtrip",
            context=SearchContext(attributes={"groups": [group.pk]}),
            models=[VirtualAddress],
        )
        self.assertEqual([row.object_id for row in hits], [str(vip.pk)])

    def test_index_upgrade_migration_rebuild_and_rollback(self):
        # End-to-end upgrade: bump an existing outbox index (new StoredField + schema_version 2)
        # and register a new model, apply the generated migration, rebuild, verify live triggers,
        # then roll the migration back cleanly.
        region = Region.objects.create(name="Nordics")
        country = Country.objects.create(name="Sweden", region=region)
        supplier = Supplier.objects.create(code="S-UP", name="Baltic", country=country)
        crate = Shipment.objects.create(owner=1, title="Turbine", supplier=supplier)
        drain()
        # Leave one pending event queued before the upgrade migration runs.
        pending = Shipment.objects.create(owner=1, title="Generator", supplier=supplier)

        class ShipmentV2Index(SearchIndex[Shipment]):
            synchronization = "outbox"
            schema_version = 2
            dependencies = ("supplier__country",)
            title = TextField("title", boost=5)
            supplier = TextField("supplier__name")
            country = StoredField("supplier__country__name")
            supplier_code = StoredField("supplier__code")

            def scope_queryset(self, queryset, context):
                return queryset.filter(owner=context.attributes.get("principal"))

        class RegionIndex(SearchIndex[Region]):
            synchronization = "outbox"
            title = TextField("name", boost=5)

            def scope_queryset(self, queryset, context):
                return queryset

        original_shipment = search.indexes[Shipment]
        applied_ops = []
        try:
            search.indexes[Shipment] = ShipmentV2Index()
            search.indexes[Region] = RegionIndex()
            loader = MigrationLoader(None, ignore_no_migrations=True)
            changes, related = pending_changes(loader=loader)
            (planned,) = build_migrations(changes, related, loader=loader)
            MigrationWriter.register_serializer(_SQL, _SQLSerializer)
            with TemporaryDirectory() as directory:
                path = Path(directory) / f"{planned.name}.py"
                path.write_text(MigrationWriter(planned).as_string(), encoding="utf-8")
                spec = importlib.util.spec_from_file_location("upgrade_migration", path)
                assert spec is not None and spec.loader is not None
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                migration_cls = module.Migration

            # Before applying the upgrade migration, deploy checks report outdated/missing triggers.
            errors = check_database(None, databases=["default"])
            self.assertTrue(any(error.id == "pgsnoop.E004" for error in errors))

            with connection.schema_editor() as editor:
                for operation in migration_cls.operations:
                    operation.database_forwards("catalog", editor, None, None)
                    applied_ops.append(operation)

            self.assertEqual(check_database(None, databases=["default"]), [])
            # Existing v1 document is hidden until rebuilt; queued pre-upgrade event survives.
            ctx = SearchContext(attributes={"principal": 1})
            self.assertEqual(search.search(query="Turbine", context=ctx, models=[Shipment]), [])
            self.assertTrue(
                OutboxEvent.objects.filter(
                    content_type="catalog.shipment", object_id=str(pending.pk)
                ).exists()
            )

            out = StringIO()
            call_command("pgsnoop_rebuild", "catalog.Shipment", "catalog.Region", stdout=out)
            doc = SearchDocument.objects.get(
                content_type="catalog.shipment", object_id=str(crate.pk)
            )
            self.assertEqual(doc.schema_version, 2)
            self.assertEqual(doc.metadata["supplier_code"], "S-UP")
            self.assertEqual(
                [
                    r.object_id
                    for r in search.search(query="Turbine", context=ctx, models=[Shipment])
                ],
                [str(crate.pk)],
            )
            self.assertEqual(
                [r.object_id for r in search.search(query="Nordics", context=ctx, models=[Region])],
                [str(region.pk)],
            )

            # Column-guarded triggers work on the upgraded index: unindexed writes queue nothing.
            Shipment.objects.filter(pk=crate.pk).update(owner=2)
            self.assertFalse(OutboxEvent.objects.filter(content_type="catalog.shipment").exists())
            Region.objects.filter(pk=region.pk).update(name="Scandinavia")
            drain()
            self.assertEqual(
                [
                    r.object_id
                    for r in search.search(query="Scandinavia", context=ctx, models=[Region])
                ],
                [str(region.pk)],
            )
        finally:
            if applied_ops:
                with connection.schema_editor() as editor:
                    for operation in reversed(applied_ops):
                        operation.database_backwards("catalog", editor, None, None)
            search.indexes[Shipment] = original_shipment
            search.indexes.pop(Region, None)
        # After rollback and restoring v1 registrations, deploy checks pass again.
        self.assertEqual(check_database(None, databases=["default"]), [])
