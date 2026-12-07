"""Search with server-side parameter binding in the database OPTIONS.

The setting makes search run in a transaction with separate set_config() statements instead
of sending the settings with each statement in one message.
"""

from contextlib import contextmanager
from copy import deepcopy

import psycopg
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from pgsnoop import SearchContext, SearchOptions, Tier, search
from pgsnoop.engine import client_side_binding
from pgsnoop.strategies import DEFAULT_STRATEGIES, FuzzyMatch, IdentifierMatch

from .catalog.models import Contract, Customer
from .test_async import SlowMatch, closing_pools, keys
from .test_cancellation import loop_pool

CONTEXT = SearchContext(attributes={"principal": 1})
OPTIONS = SearchOptions(timeout_ms=2000, jit=False, work_mem_kb=2048)


@contextmanager
def server_side_binding(alias="server_binding"):
    """Point the settings' server-side binding alias at the test database for a test class.

    Its TEST MIRROR makes the test runner replace its settings, OPTIONS included, with the
    default alias's. Other threads, such as the async pool's, also see this replacement.
    """
    original, configured = connections[alias], connections.settings[alias]
    settings_dict = deepcopy(connections[DEFAULT_DB_ALIAS].settings_dict)
    settings_dict["OPTIONS"] = deepcopy(configured["OPTIONS"])
    settings_dict["TEST"] = {**settings_dict["TEST"], "MIRROR": DEFAULT_DB_ALIAS}
    connections.settings[alias] = settings_dict
    del connections[alias]
    try:
        yield alias
    finally:
        connections[alias].close()
        connections.settings[alias] = configured
        connections[alias] = original


def session_state(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('statement_timeout'), current_setting('jit'), "
            "current_setting('work_mem')"
        )
        return cursor.fetchone()


class ServerSideBindingTests(TransactionTestCase):
    databases = {"default", "server_binding"}

    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(server_side_binding())
        super().setUpClass()

    def setUp(self):
        self.bound = connections["server_binding"]
        self.exact = Customer.objects.create(
            name="Northern Shipping", owner=1, business_id="NORDWIND"
        )
        self.prefix = Customer.objects.create(name="Lines", owner=1, business_id="NORDWIND-001")
        self.contract = Contract.objects.create(title="Nordwind", owner=1, number="888")
        Customer.objects.create(name="Importer", owner=1, description="north sea nordwind freight")
        Customer.objects.create(name="Old Nordwiind", owner=1)
        self.hidden = Customer.objects.create(name="Nordwind secret", owner=8, business_id="CX-9")

    def assert_outside_a_transaction(self, before):
        bound = self.bound
        self.assertFalse(bound.in_atomic_block)
        self.assertTrue(bound.get_autocommit())
        self.assertEqual(
            bound.connection.info.transaction_status, psycopg.pq.TransactionStatus.IDLE
        )
        self.assertEqual(session_state(bound), before)

    def test_results_equal_client_side_binding_and_settings_are_restored(self):
        bound = self.bound
        self.assertFalse(client_side_binding(bound.settings_dict))
        self.assertTrue(client_side_binding(connections[DEFAULT_DB_ALIAS].settings_dict))
        before = session_state(bound)
        self.assertNotIsInstance(bound.connection.cursor(), psycopg.ClientCursor)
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
            {"query": "nordwind", "models": [Customer], "hydrate": True},
            {"query": "CX", "strategies": [DEFAULT_STRATEGIES[1]]},
            {"query": "freight nordwind"},
            {"query": "Orthogonal Quasar"},
        ]:
            with self.subTest(**arguments):
                expected = search.search(context=CONTEXT, options=OPTIONS, **arguments)
                with CaptureQueriesContext(bound) as captured:
                    response = search.search_response(
                        context=CONTEXT, options=OPTIONS, using=bound.alias, **arguments
                    )
                self.assertTrue(response.complete)
                self.assertEqual(keys(response.results), keys(expected))
                self.assertEqual(
                    [hit.instance for hit in response.results],
                    [hit.instance for hit in expected],
                )
                self.assertNotIn(str(self.hidden.pk), [hit.object_id for hit in response.results])
                if expected:
                    # The settings go in their own statement of an explicit transaction.
                    statements = [
                        query["sql"]
                        for query in captured
                        if query["sql"] not in ("BEGIN", "COMMIT")
                    ]
                    self.assertTrue(statements[0].startswith("SELECT set_config("))
                    self.assertNotIn("pgsnoop_searchdocument", statements[0])
                self.assert_outside_a_transaction(before)

        filters = {Customer: Customer.objects.using(bound.alias).exclude(pk=self.prefix.pk)}
        hits = search.search(
            query="nordwind", context=CONTEXT, models=[Customer], filters=filters, using=bound.alias
        )
        self.assertNotIn(str(self.prefix.pk), [hit.object_id for hit in hits])
        self.assertEqual(hits[0].object_id, str(self.exact.pk))
        self.assert_outside_a_transaction(before)

    def test_timeout_keeps_completed_tiers_and_restores_settings(self):
        before = session_state(self.bound)
        response = search.search_response(
            query="NORDWIND",
            context=CONTEXT,
            strategies=[DEFAULT_STRATEGIES[0], SlowMatch()],
            limit=2,
            options=SearchOptions(timeout_ms=200, jit=False, work_mem_kb=2048),
            using=self.bound.alias,
        )
        self.assertFalse(response.complete)
        self.assertEqual(
            keys(response.results), [(Customer, str(self.exact.pk), Tier.IDENTIFIER, 10)]
        )
        self.assert_outside_a_transaction(before)
        self.assertEqual(
            search.search(query="888", context=CONTEXT, using=self.bound.alias)[0].object_id,
            str(self.contract.pk),
        )

    def test_search_in_the_callers_transaction_restores_its_settings(self):
        bound = self.bound
        with transaction.atomic(using=bound.alias), bound.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '35s'")
            hits = search.search(
                query="NORDWIND", context=CONTEXT, options=OPTIONS, using=bound.alias, limit=1
            )
            self.assertEqual([hit.object_id for hit in hits], [str(self.exact.pk)])
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "35s")
            cursor.execute("SHOW work_mem")
            self.assertNotEqual(cursor.fetchone()[0], "2MB")

    # The first lookup prepares its statements on a fresh connection; allow more than 100 ms.
    @override_settings(PGSNOOP_LOOKUP_TIMEOUT_MS=2000)
    def test_lookup_applies_policies_and_restores_settings(self):
        before = session_state(self.bound)
        references = [(Customer, self.hidden.pk), ("catalog.contract", self.contract.pk)]
        hits = search.lookup(references=references, context=CONTEXT, using=self.bound.alias)
        self.assertEqual([hit.object_id for hit in hits], [str(self.contract.pk)])
        self.assert_outside_a_transaction(before)

    @closing_pools
    async def test_async_search_uses_server_side_binding_from_the_options(self):
        expected = await search.asearch(query="nordwind", context=CONTEXT, options=OPTIONS)
        hits = await search.asearch(
            query="nordwind", context=CONTEXT, options=OPTIONS, using=self.bound.alias
        )
        self.assertEqual(keys(hits), keys(expected))
        ((pooled, _),) = loop_pool(self.bound.alias).idle
        self.assertIs(pooled.cursor_factory, psycopg.AsyncCursor)
        self.assertEqual(pooled.info.transaction_status, psycopg.pq.TransactionStatus.IDLE)
