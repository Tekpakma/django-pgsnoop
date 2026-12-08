from unittest.mock import patch
from uuid import UUID

from asgiref.sync import sync_to_async
from django.db import transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from pgsnoop import (
    AccessKey,
    SearchContext,
    SearchIndex,
    SearchOptions,
    SearchRegistry,
    TextField,
    search,
)
from pgsnoop.aio import aclose
from pgsnoop.authorization import verification_statement
from pgsnoop.engine import _Budget
from pgsnoop.indexing import definition
from pgsnoop.models import RelatedEvent, SearchDocument
from pgsnoop.observability import SearchStats, _attributes, search_completed
from pgsnoop.outbox import drain
from pgsnoop.statements import Statement
from pgsnoop.trigger_sql import trigger_migration

from .catalog.models import (
    Address,
    Contract,
    Customer,
    Group,
    Network,
    Pool,
    Server,
    Stack,
    Subnet,
    VirtualAddress,
)
from .catalog.search_indexes import AddressIndex

KEYED = [Network, Subnet, Server, Address, Pool, VirtualAddress]


def inventory():
    """Objects in groups reached through paths of up to four foreign keys:

    a1 via server (g1), a2 via subnet (g3), a3 via server (g2) and subnet (g1), a4 none.
    """
    g1, g2, g3 = (Group.objects.create(name=f"group {n}") for n in (1, 2, 3))
    st1 = Stack.objects.create(name="edge-st1", group=g1)
    st2 = Stack.objects.create(name="edge-st2", group=g2)
    sv1 = Server.objects.create(name="edge-sv1", stack=st1)
    sv2 = Server.objects.create(name="edge-sv2", stack=st2)
    n1 = Network.objects.create(name="edge-n1", group=g1)
    n3 = Network.objects.create(name="edge-n3", group=g3)
    sn1 = Subnet.objects.create(name="edge-sn1", network=n1)
    sn3 = Subnet.objects.create(name="edge-sn3", network=n3)
    objects = {
        "g1": g1,
        "g2": g2,
        "g3": g3,
        "st1": st1,
        "st2": st2,
        "n1": n1,
        "n3": n3,
        "a1": Address.objects.create(address="edge-a1", server=sv1),
        "a2": Address.objects.create(address="edge-a2", subnet=sn3),
        "a3": Address.objects.create(address="edge-a3", server=sv2, subnet=sn1),
        "a4": Address.objects.create(address="edge-a4"),
        "p1": Pool.objects.create(name="edge-p1", subnet=sn1),
        "p3": Pool.objects.create(name="edge-p3", subnet=sn3),
    }
    objects["v1"] = VirtualAddress.objects.create(name="edge-v1", pool=objects["p1"])
    objects["v3"] = VirtualAddress.objects.create(name="edge-v3", pool=objects["p3"])
    drain()
    return objects


def context(groups=(), group=None):
    attributes = {"groups": groups}
    if group is not None:
        attributes["group"] = group
    return SearchContext(attributes=attributes)


def found(results):
    return {(result.model, result.object_id) for result in results}


def stored_keys(obj):
    return SearchDocument.objects.get(
        content_type=obj._meta.label_lower, object_id=str(obj.pk)
    ).access_keys


def live(ctx):
    """What the live policies allow, narrowed by the stored keys like search narrows."""
    visible = set()
    for model in KEYED:
        index = search.indexes[model]
        any_of = index.access_keys(ctx)
        if any_of is not None and not any_of:
            continue
        required = set(index.required_access_keys(ctx))
        scope = index.scope_queryset(index.source_queryset(model, "default"), ctx)
        for pk in scope.values_list("pk", flat=True):
            if required and not required <= set(stored_keys(model.objects.get(pk=pk))):
                continue
            visible.add((model, str(pk)))
    return visible


def edge(ctx, **options):
    return search.search_response(query="edge", context=ctx, models=KEYED, limit=100, **options)


class AccessKeyStorageTests(TestCase):
    def test_trigger_and_outbox_documents_store_sorted_namespaced_keys(self):
        objects = inventory()
        g1, g2, g3 = (objects[name].pk for name in ("g1", "g2", "g3"))
        st1, st2 = objects["st1"].pk, objects["st2"].pk
        self.assertEqual(stored_keys(objects["a1"]), [f"group:{g1}", f"stack:{st1}"])
        self.assertEqual(stored_keys(objects["a2"]), [f"group:{g3}"])
        self.assertEqual(
            stored_keys(objects["a3"]), sorted([f"group:{g1}", f"group:{g2}", f"stack:{st2}"])
        )
        self.assertEqual(stored_keys(objects["a4"]), [])
        self.assertEqual(stored_keys(objects["n1"]), [f"group:{g1}"])
        self.assertEqual(stored_keys(objects["v1"]), [f"group:{g1}"])
        self.assertEqual(stored_keys(objects["v3"]), [f"group:{g3}"])
        # Documents of indexes without keys keep the column's empty default.
        customer = Customer.objects.create(name="Plain", owner=1, business_id="P-1")
        self.assertEqual(stored_keys(customer), [])

    def test_trigger_keys_follow_related_updates_in_the_same_transaction(self):
        objects = inventory()
        g1, g2 = objects["g1"].pk, objects["g2"].pk
        with transaction.atomic():
            Stack.objects.filter(pk=objects["st1"].pk).update(group=objects["g2"])
            self.assertEqual(
                stored_keys(objects["a1"]), [f"group:{g2}", f"stack:{objects['st1'].pk}"]
            )
            self.assertIn((Address, str(objects["a1"].pk)), found(edge(context([g2])).results))
            self.assertNotIn((Address, str(objects["a1"].pk)), found(edge(context([g1])).results))
            # Repointing the root's own foreign key and clearing a path.
            Address.objects.filter(pk=objects["a3"].pk).update(subnet=None)
            self.assertEqual(
                stored_keys(objects["a3"]), [f"group:{g2}", f"stack:{objects['st2'].pk}"]
            )
            transaction.set_rollback(True)
        self.assertEqual(stored_keys(objects["a1"]), [f"group:{g1}", f"stack:{objects['st1'].pk}"])

    def test_the_document_table_has_an_indexed_key_column(self):
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'pgsnoop_access_gin'")
            (indexdef,) = cursor.fetchone()
        self.assertIn("USING gin (access_keys)", indexdef)

    def test_indexes_without_keys_keep_their_trigger_sql(self):
        for model in (Customer, Contract):
            generated = trigger_migration(model, search.indexes[model])
            self.assertNotIn("access_keys", "\n".join(generated.forward))
        self.assertIn(
            "access_keys", "\n".join(trigger_migration(Address, search.indexes[Address]).forward)
        )


class AccessKeySearchTests(TestCase):
    def setUp(self):
        self.objects = inventory()

    def contexts(self):
        g1, g2, g3 = (self.objects[name].pk for name in ("g1", "g2", "g3"))
        return [
            context(None),
            context(()),
            context([g1]),
            context([g2]),
            context([g3]),
            context([g1, g3]),
            context([g1, g2, g3]),
            context([987654]),
            context([g1, g2], group=g1),
            context([g1, g2], group=g2),
            context(None, group=g3),
            context([g2], group=g1),
        ]

    def test_visibility_equals_the_live_policy(self):
        for ctx in self.contexts():
            with self.subTest(attributes=ctx.attributes):
                response = edge(ctx)
                self.assertTrue(response.complete)
                self.assertEqual(found(response.results), live(ctx))

    def test_multiple_key_paths(self):
        a3 = (Address, str(self.objects["a3"].pk))
        for name in ("g1", "g2"):
            self.assertIn(a3, found(edge(context([self.objects[name].pk])).results))
        self.assertNotIn(a3, found(edge(context([self.objects["g3"].pk])).results))
        a4 = (Address, str(self.objects["a4"].pk))
        self.assertIn(a4, found(edge(context(None)).results))
        self.assertNotIn(a4, found(edge(context([self.objects["g1"].pk])).results))

    def test_no_visible_key_skips_the_models_without_a_query_or_policy(self):
        with (
            patch.object(AddressIndex, "scope_queryset") as policy,
            CaptureQueriesContext(transaction.get_connection()) as queries,
        ):
            response = search.search_response(query="edge", context=context(()), models=[Address])
        self.assertEqual(response.results, [])
        self.assertTrue(response.complete)
        # Only the savepoint that isolates the key lookup inside the test's transaction.
        self.assertTrue(all("SAVEPOINT" in query["sql"] for query in queries), queries)
        policy.assert_not_called()

    def test_tier_statements_use_the_keys_and_one_statement_verifies(self):
        with CaptureQueriesContext(transaction.get_connection()) as queries:
            results = edge(context([self.objects["g1"].pk])).results
        self.assertTrue(results)
        statements = [query["sql"] for query in queries]
        uses_policy = [sql for sql in statements if '"catalog_stack"' in sql]
        self.assertEqual(len(uses_policy), 1)
        self.assertNotIn("pgsnoop_searchdocument", uses_policy[0])
        self.assertTrue(
            all("access_keys" in sql for sql in statements if "pgsnoop_searchdocument" in sql)
        )

    def test_filters_and_mixed_indexes(self):
        g1 = self.objects["g1"].pk
        customer = Customer.objects.create(name="edge-customer", owner=1, business_id="E-1")
        ctx = SearchContext(attributes={"groups": [g1], "principal": 1})
        filters = {Address: Address.objects.filter(server__isnull=False)}
        results = search.search(
            query="edge", context=ctx, models=[Address, Customer], filters=filters, limit=100
        )
        self.assertEqual(
            found(results),
            {
                (Address, str(self.objects["a1"].pk)),
                (Address, str(self.objects["a3"].pk)),
                (Customer, str(customer.pk)),
            },
        )

    def test_hydration_and_lookup_use_the_live_policy(self):
        g1 = self.objects["g1"].pk
        results = edge(context([g1]), hydrate=True).results
        self.assertTrue(results)
        self.assertTrue(all(str(result.instance.pk) == result.object_id for result in results))
        references = [(Address, self.objects[name].pk) for name in ("a1", "a2", "a3", "a4")]
        looked_up = search.lookup(references=references, context=context([g1]))
        self.assertEqual(
            [result.object_id for result in looked_up],
            [str(self.objects["a1"].pk), str(self.objects["a3"].pk)],
        )

    def test_keys_never_grant_what_the_policy_denies(self):
        g1 = self.objects["g1"].pk
        policies = {
            "nothing": lambda queryset, context: queryset.filter(pk__in=[]),
            "sliced": lambda queryset, context: queryset.filter(server__isnull=False).order_by(
                "pk"
            )[:1],
            "locking": lambda queryset, context: queryset.filter(
                server__isnull=False
            ).select_for_update(),
        }
        expected = {
            "nothing": set(),
            "sliced": {(Address, str(self.objects["a1"].pk))},
            "locking": {
                (Address, str(self.objects["a1"].pk)),
                (Address, str(self.objects["a3"].pk)),
            },
        }
        for name, policy in policies.items():
            with (
                self.subTest(policy=name),
                patch.object(AddressIndex, "scope_queryset", side_effect=policy),
            ):
                response = search.search_response(
                    query="edge", context=context([g1]), models=[Address]
                )
                self.assertEqual(found(response.results), expected[name])
                self.assertTrue(response.complete)

    def test_invalid_allowed_keys_are_rejected(self):
        for value in ("group:1", [1]):
            with (
                self.subTest(value=value),
                patch.object(AddressIndex, "access_keys", return_value=value),
                self.assertRaises(TypeError),
            ):
                edge(context([1]))


class StaleKeyTests(TestCase):
    """Outbox keys lag until a worker re-renders; the live policy decides meanwhile."""

    def setUp(self):
        self.objects = inventory()

    def move_network(self):
        """Moves n1 from g1 to g3 without draining: v1 keeps the key group:g1."""
        Network.objects.filter(pk=self.objects["n1"].pk).update(group=self.objects["g3"])
        self.assertTrue(RelatedEvent.objects.exists())

    def test_a_moved_object_never_leaks_and_appears_for_its_new_group_after_draining(self):
        g1, g3 = self.objects["g1"].pk, self.objects["g3"].pk
        v1 = (VirtualAddress, str(self.objects["v1"].pk))
        self.move_network()
        self.assertEqual(stored_keys(self.objects["v1"]), [f"group:{g1}"])
        seen = []

        def receiver(sender, stats, **kwargs):
            seen.append(stats)

        search_completed.connect(receiver)
        try:
            response = search.search_response(
                query="edge", context=context([g1]), models=[VirtualAddress]
            )
        finally:
            search_completed.disconnect(receiver)
        self.assertEqual(found(response.results), set())
        self.assertTrue(response.complete)
        self.assertIsInstance(seen[0], SearchStats)
        self.assertEqual(seen[0].denied, 1)
        self.assertEqual(_attributes(seen[0])["pgsnoop.denied"], 1)
        # Not yet found by its new group: the keys lag like other indexed values.
        self.assertNotIn(v1, found(edge(context([g3])).results))
        # Lookups read the live policy and see the move at once.
        self.assertEqual(
            [r.object_id for r in search.lookup(references=[v1], context=context([g3]))],
            [v1[1]],
        )
        self.assertEqual(search.lookup(references=[v1], context=context([g1])), [])

        drain()
        self.assertEqual(stored_keys(self.objects["v1"]), [f"group:{g3}"])
        self.assertIn(v1, found(edge(context([g3])).results))
        self.assertNotIn(v1, found(edge(context([g1])).results))
        for ctx in (context([g1]), context([g3]), context(None)):
            self.assertEqual(found(edge(ctx).results), live(ctx))

    def test_spares_replace_dropped_results(self):
        g1 = self.objects["g1"].pk
        pool = self.objects["p1"]
        # Stale rows rank first by object ID; the allowed one comes after them.
        for n in range(3):
            VirtualAddress.objects.create(id=UUID(int=n + 1), name="spare", pool=pool)
        kept = Pool.objects.create(
            name="kept",
            subnet=Subnet.objects.create(
                name="other", network=Network.objects.create(name="x", group=self.objects["g1"])
            ),
        )
        allowed = VirtualAddress.objects.create(id=UUID(int=2**127), name="spare", pool=kept)
        drain()
        self.move_network()
        response = search.search_response(
            query="spare", context=context([g1]), models=[VirtualAddress], limit=1
        )
        self.assertEqual(found(response.results), {(VirtualAddress, str(allowed.pk))})
        self.assertTrue(response.complete)

    def test_a_page_shortened_by_more_stale_rows_than_spares_is_incomplete(self):
        g1 = self.objects["g1"].pk
        for n in range(8):
            VirtualAddress.objects.create(id=UUID(int=n + 1), name="stale", pool=self.objects["p1"])
        drain()
        self.move_network()
        response = search.search_response(
            query="stale", context=context([g1]), models=[VirtualAddress], limit=2
        )
        self.assertEqual(response.results, [])
        self.assertFalse(response.complete)
        # A page that was not full lost nothing that could have replaced the stale rows.
        response = search.search_response(
            query="stale", context=context([g1]), models=[VirtualAddress], limit=20
        )
        self.assertEqual(response.results, [])
        self.assertTrue(response.complete)


def slow_verification(scopes, wanted, using):
    return Statement("SELECT 'x', 'y' FROM pg_sleep(1)", (), lambda rows: list(rows))


class VerificationFailureTests(TestCase):
    def setUp(self):
        self.objects = inventory()
        self.customer = Customer.objects.create(name="edge-customer", owner=1, business_id="E-2")
        self.ctx = SearchContext(attributes={"groups": [self.objects["g1"].pk], "principal": 1})

    def run_search(self):
        return search.search_response(
            query="edge",
            context=self.ctx,
            models=[Address, Customer],
            options=SearchOptions(timeout_ms=200, jit=False),
        )

    def test_unverified_results_are_never_returned(self):
        # The budget cancels the verification, which ends the search.
        with patch("pgsnoop.engine.verification_statement", slow_verification):
            response = self.run_search()
        self.assertFalse(response.complete)
        self.assertEqual(found(response.results), {(Customer, str(self.customer.pk))})

    def test_verification_after_the_budget_gets_a_short_grace_timeout(self):
        verifying = []
        real_arm, real_statement = _Budget.arm, verification_statement

        def arm(budget):
            return None if verifying else real_arm(budget)

        def statement(*arguments):
            verifying.append(True)
            return real_statement(*arguments)

        with (
            patch.object(_Budget, "arm", arm),
            patch("pgsnoop.engine.verification_statement", statement),
        ):
            response = self.run_search()
        self.assertFalse(response.complete)
        self.assertEqual(
            found(response.results),
            {
                (Address, str(self.objects["a1"].pk)),
                (Address, str(self.objects["a3"].pk)),
                (Customer, str(self.customer.pk)),
            },
        )
        # A verification that outlasts its grace timeout drops the unverified results.
        verifying.clear()

        def slow(*arguments):
            statement(*arguments)
            return slow_verification(*arguments)

        with (
            patch.object(_Budget, "arm", arm),
            patch("pgsnoop.engine.verification_statement", slow),
        ):
            response = self.run_search()
        self.assertFalse(response.complete)
        self.assertEqual(found(response.results), {(Customer, str(self.customer.pk))})


class DeclarationTests(TestCase):
    def index(self, **attributes):
        attributes.setdefault("title", TextField("address"))
        attributes.setdefault("access_keys", lambda self, context: None)
        return type("Index", (SearchIndex,), attributes)()

    def test_invalid_declarations(self):
        cases = [
            ({"group": AccessKey("server__stack__group_id")}, "Declare relational dependency"),
            (
                {"dependencies": ("server",), "group": AccessKey("server__name")},
                None,
            ),
            ({"group": AccessKey("server")}, "integer, UUID or character column"),
            (
                {"group": AccessKey("address"), "access_keys": SearchIndex.access_keys},
                "override access_keys",
            ),
        ]
        for attributes, message in cases:
            with self.subTest(attributes=attributes):
                if message is None:
                    self.assertEqual(
                        definition(Address, self.index(**attributes)).access[0].column, "name"
                    )
                else:
                    with self.assertRaisesMessage(ValueError, message):
                        definition(Address, self.index(**attributes))
        too_many = {f"key{n}": AccessKey("address") for n in range(17)}
        with self.assertRaisesMessage(ValueError, "at most 16"):
            definition(Address, self.index(**too_many))
        with self.assertRaisesMessage(ValueError, "integer, UUID or character"):
            definition(Contract, self.index(title=TextField("title"), ip=AccessKey("address")))

    def test_access_key_fields(self):
        for arguments in ((), ("",), (1,)):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                AccessKey(*arguments)
        for namespace in ("", "a:b", "x" * 65, "grüppe"):
            with self.subTest(namespace=namespace), self.assertRaises(ValueError):
                AccessKey("id", namespace=namespace)
        with self.assertRaises(ValueError):
            AccessKey("id").key(1)
        self.assertEqual(AccessKey("id", namespace="svc").key(34), "svc:34")
        self.assertEqual(AddressIndex.group.key(12), "group:12")
        self.assertEqual(
            repr(AddressIndex.stack), "AccessKey('server__stack_id', namespace='stack')"
        )
        self.assertEqual(list(AddressIndex.access_key_fields()), ["group", "stack"])

        class Unkeyed(AddressIndex):
            group = None  # type: ignore[assignment]
            stack = None  # type: ignore[assignment]

        self.assertEqual(Unkeyed.access_key_fields(), {})
        self.assertEqual(SearchIndex().access_keys(context()), ())

    def test_an_index_without_keys_in_another_registry_uses_the_compiled_policy(self):
        class Plain(AddressIndex):
            group = None  # type: ignore[assignment]
            stack = None  # type: ignore[assignment]

        registry = SearchRegistry()
        registry.register(Address)(Plain)
        objects = inventory()
        ctx = context([objects["g1"].pk])
        with CaptureQueriesContext(transaction.get_connection()) as queries:
            plain = registry.search(query="edge", context=ctx, limit=100)
        self.assertTrue(all("access_keys" not in query["sql"] for query in queries))
        self.assertEqual(found(plain), {r for r in live(ctx) if r[0] is Address})


class AsyncAccessKeyTests(TransactionTestCase):
    async def test_async_search_equals_sync_search(self):
        objects = await sync_to_async(inventory)()
        g1, g3 = objects["g1"].pk, objects["g3"].pk
        await sync_to_async(Network.objects.filter(pk=objects["n1"].pk).update)(group=objects["g3"])
        try:
            for ctx in (context(None), context([g1]), context([g3]), context([g1, g3], group=g3)):
                for limit in (1, 3, 100):
                    with self.subTest(attributes=ctx.attributes, limit=limit):
                        arguments = {
                            "query": "edge",
                            "context": ctx,
                            "models": KEYED,
                            "limit": limit,
                        }
                        expected = await sync_to_async(search.search_response)(**arguments)
                        response = await search.asearch_response(**arguments)
                        self.assertEqual(
                            [(r.model, r.object_id) for r in response.results],
                            [(r.model, r.object_id) for r in expected.results],
                        )
                        self.assertEqual(response.complete, expected.complete)
                        if ctx.attributes["groups"] == [g1]:
                            self.assertNotIn(
                                (VirtualAddress, str(objects["v1"].pk)), found(response.results)
                            )
        finally:
            await aclose()
