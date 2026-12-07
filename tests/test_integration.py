from types import SimpleNamespace
from unittest.mock import patch

import strawberry
from django.db import connections
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from pgsnoop import SearchContext, Tier, search
from pgsnoop.aio import aclose
from pgsnoop.checks import check_trigger_migrations
from pgsnoop.contrib.strawberry import request_context, search_field, search_response_field
from pgsnoop.migration_plan import build_migrations, pending_changes
from pgsnoop.operations import SearchTriggers

from .catalog.models import Contract, Customer
from .test_search import find


class SQLiteMigrationTests(TransactionTestCase):
    databases = {"sqlite"}

    def test_migrations_apply_without_postgresql_schema(self):
        tables = connections["sqlite"].introspection.table_names()
        self.assertIn("catalog_customer", tables)
        # Favourites are an ordinary table; only search itself needs PostgreSQL.
        self.assertFalse(
            [
                table
                for table in tables
                if table.startswith("pgsnoop_") and not table.startswith("pgsnoop_favorites_")
            ]
        )


class TriggerMigrationPlanTests(SimpleTestCase):
    def test_project_migrations_match_registrations(self):
        self.assertEqual(pending_changes(), ({}, {}))
        self.assertEqual(check_trigger_migrations(None), [])

    def test_changed_and_removed_indexes_get_ordered_migrations(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        index = search.indexes[Contract]
        removed = search.indexes.pop(Customer)
        try:
            with patch.object(index, "schema_version", 2):
                changes, related = pending_changes(loader=loader)
                errors = check_trigger_migrations(None)
        finally:
            search.indexes[Customer] = removed
        operations = changes["catalog"]
        self.assertEqual(
            [(op.model, op.install) for op in operations],
            [
                ("catalog.contract", False),
                ("catalog.contract", True),
                ("catalog.customer", False),
            ],
        )
        self.assertTrue(all(isinstance(op, SearchTriggers) for op in operations))
        self.assertNotEqual(operations[0].signature, operations[1].signature)
        self.assertEqual([error.id for error in errors], ["pgsnoop.E005"])
        (migration,) = build_migrations(changes, related, loader=loader)
        self.assertEqual(migration.name, "0009_search_triggers")
        self.assertIn(("catalog", "0008_search_triggers"), migration.dependencies)
        self.assertTrue(set(loader.graph.leaf_nodes("pgsnoop")).issubset(migration.dependencies))


class AddressAndUrlTests(TestCase):
    def test_ip_addresses_are_identifiers_and_results_link_to_objects(self):
        contract = Contract.objects.create(
            title="Data center", owner=1, number="DC-1", address="10.20.30.40"
        )
        exact = find("10.20.30.40", models=[Contract])
        self.assertEqual([(row.object_id, row.tier) for row in exact], [(str(contract.pk), 10)])
        self.assertEqual(exact[0].score, 9)
        self.assertEqual(exact[0].url, f"/contracts/{contract.pk}")
        prefix = find("10.20.30", models=[Contract])
        self.assertEqual(prefix[0].tier, Tier.IDENTIFIER_PREFIX)


async def _principal(info):
    return SearchContext(attributes={"principal": info.context.principal})


@strawberry.type
class Query:
    search = search_field(context=_principal)
    search_response = search_response_field(context=_principal)


SCHEMA = strawberry.Schema(query=Query)
QUERY = "query($q: String!) { search(query: $q, limit: 5) { objectId title tier model url } }"
RESPONSE_QUERY = (
    "query($q: String!) { searchResponse(query: $q, limit: 5) { complete hits { objectId } } }"
)


class StrawberryTests(TransactionTestCase):
    async def test_search_field_returns_authorized_hits(self):
        try:
            from asgiref.sync import sync_to_async

            contract = await sync_to_async(Contract.objects.create)(
                title="Harbor crane", owner=1, number="HC-7"
            )
            await sync_to_async(Contract.objects.create)(title="Harbor crane", owner=2, number="X")
            result = await SCHEMA.execute(
                QUERY,
                variable_values={"q": "harbor crane"},
                context_value=SimpleNamespace(principal=1),
            )
            self.assertIsNone(result.errors)
            self.assertEqual(
                result.data["search"],
                [
                    {
                        "objectId": str(contract.pk),
                        "title": "Harbor crane",
                        "tier": Tier.TITLE,
                        "model": "catalog.contract",
                        "url": f"/contracts/{contract.pk}",
                    }
                ],
            )
            response = await SCHEMA.execute(
                RESPONSE_QUERY,
                variable_values={"q": "harbor crane"},
                context_value=SimpleNamespace(principal=1),
            )
            self.assertIsNone(response.errors)
            self.assertEqual(
                response.data["searchResponse"],
                {"complete": True, "hits": [{"objectId": str(contract.pk)}]},
            )
            with self.assertRaisesMessage(TypeError, "limit are arguments of the field itself"):
                search_field(limit=3)
        finally:
            await aclose()

    async def test_request_context_uses_a_resolved_user_and_loads_lazy_ones(self):
        resolved = SimpleNamespace(pk=7)
        info = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(user=resolved)))
        self.assertIs((await request_context(info)).attributes["user"], resolved)

        from django.utils.functional import SimpleLazyObject

        loaded = SimpleNamespace(pk=8)

        async def auser():
            return loaded

        lazy = SimpleNamespace(user=SimpleLazyObject(lambda: None), auser=auser)
        info = SimpleNamespace(context={"request": lazy})
        self.assertIs((await request_context(info)).attributes["user"], loaded)
