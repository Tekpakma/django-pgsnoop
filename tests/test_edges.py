"""Input validation, error paths and deployment checks."""

from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import strawberry
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import connection, models, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext

from pgsnoop import (
    KeywordField,
    ProviderHit,
    RenderedDocument,
    SearchContext,
    SearchIndex,
    SearchOptions,
    StoredField,
    TextField,
    Tier,
    search,
)
from pgsnoop.checks import check_database, check_registrations, check_trigger_migrations
from pgsnoop.contrib.strawberry import deferred_search_field
from pgsnoop.engine import _known_large_scope, _large_scopes, _remember_large_scope
from pgsnoop.indexing import definition
from pgsnoop.maintenance import refresh_index
from pgsnoop.migration_plan import installed_triggers
from pgsnoop.models import OutboxEvent, SearchDocument, SearchKeyword
from pgsnoop.operations import PostgreSQLOnly, SearchTriggers
from pgsnoop.outbox import enqueue, process_batch
from pgsnoop.registry import SearchRegistry
from pgsnoop.strategies import (
    FullTextMatch,
    FullTextPrefixMatch,
    FuzzyMatch,
    IdentifierMatch,
)
from pgsnoop.trigger_sql import names
from pgsnoop.types import SearchQueryInput

from .catalog.models import Article, Contract, Customer
from .catalog.search_indexes import ArticleIndex

CONTEXT = SearchContext(attributes={"principal": 1})


class InvalidIndex(SearchIndex[Customer]):
    title = TextField("country")


class ValidationTests(SimpleTestCase):
    def test_search_options_are_validated(self):
        for options, message in [
            ({"max_limit": 0}, "must be positive"),
            ({"timeout_ms": 0}, "must be positive"),
            ({"max_query_length": 512}, "limited to 511 characters"),
            ({"work_mem_kb": 32}, "at least 64 kB"),
            ({"fuzzy_supplement_timeout_ms": 0}, "positive integer or None"),
            ({"fuzzy_supplement_timeout_ms": 1.5}, "positive integer or None"),
            ({"fuzzy_supplement_timeout_ms": True}, "positive integer or None"),
        ]:
            with self.subTest(**options), self.assertRaisesMessage(ValueError, message):
                SearchOptions(**options)
        self.assertIsNone(SearchOptions(fuzzy_supplement_timeout_ms=None).work_mem_kb)

    def test_strategy_and_field_options_are_validated(self):
        for build, message in [
            (lambda: IdentifierMatch(prefix=True, stop_on_unique=True), "exact identifier"),
            (lambda: FullTextMatch(weights=(0.1, 0.2, 0.4)), "four values"),
            (lambda: FullTextMatch(weights=(0.1, 0.2, 0.4, 1.5)), "four values"),
            (lambda: FullTextPrefixMatch(min_length=1), "at least two"),
            (lambda: FuzzyMatch(min_length=0), "positive minimum length"),
            (lambda: TextField("name", boost=0), "from 1 to 10"),
            (lambda: KeywordField("name", boost=11), "from 1 to 10"),
            (lambda: TextField("name", boost=True), "from 1 to 10"),
        ]:
            with self.subTest(message), self.assertRaisesMessage(ValueError, message):
                build()

    def test_final_word_prefixes_need_letters(self):
        strategy = FullTextPrefixMatch(min_length=3)
        for text in ("cp 12", "terminal os", "x"):
            with self.subTest(text):
                self.assertIsNone(strategy.match(SearchQueryInput(text), None, limit=1))
        self.assertIsNotNone(strategy.match(SearchQueryInput("terminal osl"), None, limit=1))

    def test_registrations_are_validated(self):
        registry = SearchRegistry()
        with self.assertRaisesMessage(TypeError, "Register a SearchIndex subclass."):
            registry.register(Customer)(object)
        registry.register(Customer)(InvalidIndex)
        with self.assertRaisesMessage(ValueError, "already registered"):
            registry.register(Customer)(InvalidIndex)
        provider = SimpleNamespace(key="pages", tier=Tier.TITLE, deferred=False)
        registry.register_provider(provider)
        for duplicate in (provider, SimpleNamespace(key="", tier=Tier.TITLE, deferred=False)):
            with self.assertRaisesMessage(ValueError, "nonempty and unique"):
                registry.register_provider(duplicate)

    def test_index_definitions_are_validated(self):
        def model_with(pk, **meta):
            options = {"proxy": False, "parents": {}, "managed": True, "swapped": None, "pk": pk}
            return SimpleNamespace(_meta=SimpleNamespace(**{**options, **meta}))

        title = {"title": TextField("name")}
        many = {f"field_{n}": TextField("name") for n in range(32)}
        cases = [
            (model_with(models.AutoField(), proxy=True), {}, "managed, concrete models"),
            (model_with(models.AutoField(), managed=False), {}, "managed, concrete models"),
            (model_with(models.FloatField()), {}, "integer, UUID and bounded character"),
            (model_with(models.CharField(max_length=300)), {}, "maximum length from 1 to 255"),
            (
                model_with(models.CharField(max_length=20, db_collation="und-x-icu")),
                {},
                "C/POSIX collation",
            ),
            (Customer, {**title, "synchronization": "python"}, "synchronization must be"),
            (Customer, {**title, "schema_version": 0}, "schema_version must be"),
            (Customer, {**title, "priority": 2**31}, "priority must be"),
            (Customer, {**many, **title}, "at most 32 fields"),
            (Customer, {"description": TextField("name")}, "Declare title as a TextField."),
            (Customer, {"title": KeywordField("name")}, "Declare title as a TextField."),
            (
                Customer,
                {**title, "description": KeywordField("name")},
                "Declare description as a TextField.",
            ),
            (
                Customer,
                {**title, "dependencies": ("name",)},
                "must follow constrained forward foreign keys",
            ),
            (Customer, {**title, "code": StoredField("country")}, "scalar database column"),
        ]
        for model, attributes, message in cases:
            index = type("Index", (SearchIndex,), attributes)()
            with self.subTest(message), self.assertRaisesMessage(ValueError, message):
                definition(model, index)

    def test_non_postgresql_aliases_are_rejected(self):
        for call in (
            lambda: search.search(query="x", context=CONTEXT, using="sqlite"),
            lambda: search.lookup(references=[(Customer, 1)], context=CONTEXT, using="sqlite"),
        ):
            with self.assertRaisesMessage(RuntimeError, "pgsnoop requires PostgreSQL."):
                call()

    async def test_non_postgresql_aliases_are_rejected_by_async_search(self):
        with self.assertRaisesMessage(RuntimeError, "pgsnoop requires PostgreSQL."):
            await search.asearch(query="x", context=CONTEXT, using="sqlite")

    def test_the_large_scope_memory_expires_and_is_bounded(self):
        _large_scopes.clear()
        self.addCleanup(_large_scopes.clear)
        _remember_large_scope(None)
        self.assertFalse(_known_large_scope(None))
        with patch("pgsnoop.engine._LARGE_SCOPE_SECONDS", -1):
            _remember_large_scope(("default", "expired"))
        self.assertFalse(_known_large_scope(("default", "expired")))
        self.assertNotIn(("default", "expired"), _large_scopes)
        with patch("pgsnoop.engine._LARGE_SCOPE_ENTRIES", 2):
            for key in ("a", "b", "c"):
                _remember_large_scope(key)
        self.assertEqual(list(_large_scopes), ["c"])
        self.assertTrue(_known_large_scope("c"))


class NoPgsnoopOnSqlite:
    def allow_migrate(self, db, app_label, **hints):
        return db != "sqlite" or app_label not in ("pgsnoop", "catalog")


class _NoExtensions:
    """A PostgreSQL connection whose database has no pg_trgm, no triggers and SQL_ASCII."""

    vendor = "postgresql"
    pg_version = 160000

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params=None):
        self.sql = sql

    def fetchone(self):
        return ("SQL_ASCII",) if "server_encoding" in self.sql else (False,)

    def fetchall(self):
        return [("missing_trigger",)]


class DeploymentCheckTests(SimpleTestCase):
    def test_other_databases_and_old_servers_are_reported(self):
        (error,) = check_database(None, databases=["sqlite"])
        self.assertEqual(error.id, "pgsnoop.E002")
        self.assertEqual(error.msg, "sqlite requires PostgreSQL 14 or newer.")
        self.assertEqual(check_database(None), [])

    @override_settings(DATABASE_ROUTERS=["tests.test_edges.NoPgsnoopOnSqlite"])
    def test_aliases_without_the_search_tables_are_skipped(self):
        self.assertEqual(check_database(None, databases=["sqlite"]), [])

    def test_missing_extension_and_triggers_are_reported(self):
        with patch("pgsnoop.checks.connections", {"default": _NoExtensions()}):
            errors = check_database(None, databases=["default"])
        self.assertEqual([error.id for error in errors[:2]], ["pgsnoop.E003", "pgsnoop.E006"])
        self.assertEqual({error.id for error in errors[2:]}, {"pgsnoop.E004"})
        self.assertEqual(len(errors), 2 + len(search.indexes))

    def test_invalid_registrations_are_reported_once(self):
        with patch.dict(search.indexes, {Customer: InvalidIndex()}):
            self.assertEqual([error.id for error in check_registrations(None)], ["pgsnoop.E001"])
            self.assertEqual(check_trigger_migrations(None), [])


class DatabaseCheckTests(TestCase):
    def test_invalid_registrations_are_left_to_the_registration_check(self):
        with patch.dict(search.indexes, {Customer: InvalidIndex()}):
            self.assertEqual(check_database(None, databases=["default"]), [])


class _NoSchemaEditor:
    """A schema editor of another database. Running SQL on it fails the test."""

    def __init__(self, vendor="sqlite"):
        self.connection = SimpleNamespace(vendor=vendor, alias="sqlite")

    def execute(self, *args, **kwargs):
        raise AssertionError("No SQL may run on this database.")


class MigrationOperationTests(TransactionTestCase):
    def operation(self, label):
        return installed_triggers(MigrationLoader(None, ignore_no_migrations=True))[label]

    def test_installed_triggers_can_be_reversed_and_reapplied(self):
        operation = self.operation("catalog.contract")
        trigger = names(Contract) + "_insert_0"
        with connection.schema_editor() as editor:
            operation.database_backwards("catalog", editor, None, None)
        try:
            errors = check_database(None, databases=["default"])
            self.assertTrue(any(e.id == "pgsnoop.E004" and trigger in e.msg for e in errors))
            Contract.objects.create(title="Unindexed", owner=1, number="UN-1")
            self.assertFalse(SearchDocument.objects.filter(content_type="catalog.contract"))
        finally:
            with connection.schema_editor() as editor:
                operation.database_forwards("catalog", editor, None, None)
        self.assertEqual(check_database(None, databases=["default"]), [])
        contract = Contract.objects.create(title="Indexed", owner=1, number="IN-1")
        self.assertEqual(
            [hit.object_id for hit in search.search(query="IN-1", context=CONTEXT)],
            [str(contract.pk)],
        )

    def test_operations_deconstruct_and_skip_other_databases(self):
        installed = self.operation("catalog.customer")
        removal = SearchTriggers(
            installed.model, installed.signature, installed.forward, installed.reverse, False
        )
        for operation in (installed, removal):
            name, args, kwargs = operation.deconstruct()
            self.assertEqual((name, args), ("SearchTriggers", []))
            rebuilt = SearchTriggers(**kwargs)
            self.assertEqual(
                (rebuilt.model, rebuilt.signature, rebuilt.install, rebuilt.sql),
                (operation.model, operation.signature, operation.install, operation.sql),
            )
            self.assertEqual(operation.migration_name_fragment, "search_triggers")
            operation.database_forwards("catalog", _NoSchemaEditor(), None, None)
            operation.database_backwards("catalog", _NoSchemaEditor(), None, None)
        self.assertNotIn("install", installed.deconstruct()[2])
        self.assertEqual(removal.sql, installed.reverse)

        loader = MigrationLoader(None, ignore_no_migrations=True)
        initial = loader.graph.nodes[("pgsnoop", "0001_initial")]
        postgresql_only = [op for op in initial.operations if isinstance(op, PostgreSQLOnly)]
        self.assertTrue(postgresql_only)
        for operation in postgresql_only:
            name, args, kwargs = operation.deconstruct()
            self.assertEqual((name, args), ("PostgreSQLOnly", []))
            self.assertEqual(kwargs["operations"], operation.database_operations)
            self.assertTrue(operation.describe().startswith("PostgreSQL only: "))
            operation.database_forwards("pgsnoop", _NoSchemaEditor(), None, None)
            operation.database_backwards("pgsnoop", _NoSchemaEditor(), None, None)


class EmptyScopeTests(TransactionTestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name="Harbor depot", owner=1, business_id="HB-1")
        self.contract = Contract.objects.create(title="Harbor terms", owner=1, number="HB-2")

    def test_policies_and_filters_that_cannot_match_return_nothing(self):
        def never(queryset, context):
            return queryset.filter(pk__in=[])

        with patch.object(search.indexes[Customer], "scope_queryset", side_effect=never):
            response = search.search_response(query="HB-1", context=CONTEXT, models=[Customer])
            self.assertEqual((response.results, response.complete), ([], True))
            hits = search.lookup(references=[(Customer, self.customer.pk)], context=CONTEXT)
            self.assertEqual(hits, [])
        filters = {Customer: Customer.objects.filter(pk__in=[])}
        hits = search.search(
            query="harbor", context=CONTEXT, models=[Customer, Contract], filters=filters
        )
        self.assertEqual([hit.object_id for hit in hits], [str(self.contract.pk)])

    async def test_async_policies_that_cannot_match_return_nothing(self):
        async def never(queryset, context):
            return queryset.filter(pk__in=[])

        try:
            with patch.object(search.indexes[Customer], "ascope_queryset", side_effect=never):
                response = await search.asearch_response(
                    query="HB-1", context=CONTEXT, models=[Customer]
                )
            self.assertEqual((response.results, response.complete), ([], True))
        finally:
            from pgsnoop.aio import aclose

            await aclose()

    def test_no_visible_model_needs_no_query(self):
        with CaptureQueriesContext(connection) as captured:
            response = search.search_response(
                query="HB-1", context=SearchContext(), models=[Customer]
            )
            self.assertEqual(
                search.lookup(references=[(Customer, self.customer.pk)], context=SearchContext()),
                [],
            )
        self.assertEqual((response.results, response.complete), ([], True))
        self.assertEqual(len(captured), 0)

    async def test_async_lookup_of_unknown_references_returns_nothing(self):
        self.assertEqual(
            await search.alookup(references=[("catalog.unknown", 1)], context=CONTEXT), []
        )

    def test_lookup_timeout_setting_is_validated(self):
        references = [(Customer, self.customer.pk)]
        for value in (0, 2**31, "100", True):
            with (
                self.subTest(value=value),
                override_settings(PGSNOOP_LOOKUP_TIMEOUT_MS=value),
                self.assertRaisesMessage(ImproperlyConfigured, "PGSNOOP_LOOKUP_TIMEOUT_MS"),
            ):
                search.lookup(references=references, context=CONTEXT)

    def test_a_sync_provider_that_outlasts_the_budget_is_skipped(self):
        class Slow:
            key, tier, deferred = "slow", Tier.FUZZY + 1, False

            def search(self, query, context, *, limit):
                from time import sleep

                sleep(1.2)
                yield ProviderHit("late", "Too late")

        with (
            patch.dict(search.providers, {"slow": Slow()}, clear=True),
            self.assertLogs("pgsnoop", "WARNING") as logs,
        ):
            response = search.search_response(
                query="HB-1", context=CONTEXT, options=SearchOptions(timeout_ms=1000)
            )
        self.assertFalse(response.complete)
        self.assertEqual([hit.object_id for hit in response.results], [str(self.customer.pk)])
        self.assertIn("'slow' exceeded the search time budget", logs.output[0])


class CombinedPolicyTests(TestCase):
    def test_combined_policies_must_select_the_primary_key_consistently(self):
        Customer.objects.create(name="Vessel", business_id="SHIP-1", owner=1)
        for policy, message in [
            (
                lambda queryset: queryset.values("pk", "name").union(queryset.values("name", "pk")),
                "must select the PK consistently",
            ),
            (
                lambda queryset: queryset.values("pk").union(Contract.objects.values("pk")),
                "must use the same model",
            ),
        ]:
            with (
                self.subTest(message),
                patch.object(
                    search.indexes[Customer],
                    "scope_queryset",
                    side_effect=lambda queryset, context: policy(queryset),
                ),
            ):
                with self.assertRaisesMessage(ImproperlyConfigured, message):
                    search.search(query="SHIP-1", context=CONTEXT, models=[Customer])
                with self.assertRaisesMessage(ImproperlyConfigured, message):
                    search.lookup(references=[(Customer, 1)], context=CONTEXT)


async def _principal(info):
    return SearchContext(attributes={"principal": info.context.principal})


@strawberry.type
class DeferredQuery:
    ask = deferred_search_field(context=_principal)


class StrawberryDeferredTests(SimpleTestCase):
    async def test_deferred_field_asks_the_deferred_providers(self):
        class Assistant:
            key, tier, deferred = "assistant", Tier.TITLE, True

            async def asearch(self, query, context, *, limit):
                principal = context.attributes["principal"]
                return [ProviderHit(f"a{n}", f"{query} {principal}") for n in range(limit + 2)]

        schema = strawberry.Schema(query=DeferredQuery)
        with patch.dict(search.providers, {"assistant": Assistant()}, clear=True):
            result = await schema.execute(
                'query { ask(query: "tickets", limit: 2) { objectId title provider } }',
                context_value=SimpleNamespace(principal=7),
            )
        self.assertIsNone(result.errors)
        self.assertEqual(
            result.data["ask"],
            [
                {"objectId": "a0", "title": "tickets 7", "provider": "assistant"},
                {"objectId": "a1", "title": "tickets 7", "provider": "assistant"},
            ],
        )


class KeywordArticleIndex(ArticleIndex):
    code = KeywordField("name", boost=7)


class OutboxAndMaintenanceTests(TransactionTestCase):
    def test_renderers_must_return_rendered_documents_with_text_values(self):
        article = Article.objects.create(name="Odd render", owner=1, body="text")
        index = search.indexes[Article]
        for rendered in (
            {"title": "Odd render"},
            RenderedDocument({"title": 42, "description": None}),
        ):
            with (
                self.subTest(rendered=rendered),
                patch.object(index, "render", return_value=rendered),
                self.assertLogs("pgsnoop", "WARNING"),
            ):
                OutboxEvent.objects.update(available_at="2000-01-01T00:00:00Z")
                self.assertEqual(process_batch().failed, 1)
            event = OutboxEvent.objects.get(object_id=article.pk)
            self.assertEqual(event.last_error, "TypeError")
            self.assertFalse(SearchDocument.objects.filter(object_id=article.pk).exists())

    def test_outbox_keyword_fields_are_indexed_as_identifiers(self):
        article = Article.objects.create(name="AR-1234", owner=1, body="text")
        with patch.dict(search.indexes, {Article: KeywordArticleIndex()}):
            self.assertEqual(process_batch().processed, 1)
            hits = search.search(query="ar-1234", context=CONTEXT, strategies=[IdentifierMatch()])
        self.assertEqual([(hit.object_id, hit.score) for hit in hits], [(str(article.pk), 7)])
        self.assertEqual(
            list(SearchKeyword.objects.values_list("value", "boost")), [("ar-1234", 7)]
        )

    def test_enqueue_without_ids_does_nothing(self):
        with CaptureQueriesContext(connection) as captured:
            enqueue(Article, [])
        self.assertEqual(len(captured), 0)

    def test_maintenance_arguments_and_environment_are_validated(self):
        index = search.indexes[Customer]
        with self.assertRaisesMessage(ValueError, "batch_size must be between 1 and 1000"):
            process_batch(batch_size=0)
        with self.assertRaisesMessage(ValueError, "batch_size must be between 1 and 10000"):
            refresh_index(Customer, index, batch_size=0)
        with (
            transaction.atomic(),
            self.assertRaisesMessage(RuntimeError, "outside an existing transaction"),
        ):
            refresh_index(Customer, index)

    @tag("direct_connection")
    def test_maintenance_requires_read_committed(self):
        index = search.indexes[Customer]
        with connection.cursor() as cursor:
            cursor.execute(
                "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL REPEATABLE READ"
            )
        try:
            with self.assertRaisesMessage(RuntimeError, "requires READ COMMITTED"):
                refresh_index(Customer, index)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED"
                )

    def test_commands_validate_their_arguments_and_report_failures(self):
        with self.assertRaisesMessage(CommandError, "Use 1 to 10000 batches"):
            call_command("pgsnoop_worker", batches=0, stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "Unregistered models: catalog.country"):
            call_command("pgsnoop_worker", "catalog.Country", stdout=StringIO())
        Article.objects.create(name="Broken render", owner=1, body="text")
        with (
            patch.object(search.indexes[Article], "render", side_effect=ValueError),
            self.assertLogs("pgsnoop", "WARNING"),
            self.assertRaisesMessage(CommandError, "Some documents failed to render"),
        ):
            call_command("pgsnoop_rebuild", "catalog.Article", stdout=StringIO())
        out = StringIO()
        call_command("pgsnoop_rebuild", "catalog.Customer", stdout=out)
        self.assertNotIn("Remaining outbox revisions", out.getvalue())
