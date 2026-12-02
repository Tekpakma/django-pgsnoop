from dataclasses import dataclass
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from django.db.models import FloatField, Q
from django.db.models.expressions import RawSQL
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from pgsnoop import (
    ProviderHit,
    SearchContext,
    SearchIndex,
    SearchOptions,
    StoredField,
    TextField,
    Tier,
    search,
)
from pgsnoop.models import SearchDocument
from pgsnoop.outbox import process_batch
from pgsnoop.strategies import DEFAULT_STRATEGIES, FuzzyMatch, IdentifierMatch, Match

from .catalog.models import Article, Contract, Customer, Permission, PrivateNote

CONTEXT = SearchContext(attributes={"principal": 1})


def find(query, **options):
    return search.search(query=query, context=CONTEXT, **options)


class SearchTests(TestCase):
    def customer(self, name, business_id="", owner=1, **fields):
        return Customer.objects.create(name=name, business_id=business_id, owner=owner, **fields)

    def test_strict_tiers_across_models_and_stable_deduplication(self):
        exact = self.customer("Northern Shipping", "NORDWIND", alternate_id="Nordwind")
        prefix = self.customer("Southern Lines", "NORDWIND-001")
        contract = Contract.objects.create(title="Nordwind", owner=1, number="888")
        title = self.customer("Nordwind", "876")
        title_prefix = self.customer("Nordwind Shipping", "777")
        fts = self.customer("Importer", description="north sea nordwind bulk freight")
        fuzzy = self.customer("Old Nordwiind")
        expected = [exact, prefix, contract, title, title_prefix, fts, fuzzy]
        for _ in range(2):
            rows = find("nordwind", models=[Customer, Contract])
            self.assertEqual(
                [(result.model, result.object_id) for result in rows],
                [(type(instance), str(instance.pk)) for instance in expected],
            )
            self.assertEqual(
                [r.tier for r in rows],
                [
                    Tier.IDENTIFIER,
                    Tier.IDENTIFIER_PREFIX,
                    Tier.TITLE,
                    Tier.TITLE,
                    Tier.TITLE_PREFIX,
                    Tier.FULL_TEXT,
                    Tier.FUZZY,
                ],
            )
        self.assertEqual(rows[0].score, 10)

    def test_short_prefix_uses_maximum_boost_after_authorization_and_filtering(self):
        denied = self.customer("Denied", "CX-1", owner=8)
        self.customer("Filtered out", "CX-2")
        first = self.customer("First", "CX-3", alternate_id="CX-30")
        second = self.customer("Second", "CX-4")
        Contract.objects.create(title="Contract", owner=1, number="CX-0")
        filters = {Customer: Customer.objects.filter(pk__in=[denied.pk, first.pk, second.pk])}

        with CaptureQueriesContext(connection) as captured:
            hits = find(
                "cx",
                models=[Customer, Contract],
                filters=filters,
                limit=2,
                strategies=[IdentifierMatch(prefix=True)],
            )
        self.assertEqual(
            [hit.object_id for hit in hits],
            sorted([str(first.pk), str(second.pk)]),
        )
        self.assertEqual([hit.score for hit in hits], [10, 10])
        self.assertFalse(any('MAX("pgsnoop_searchkeyword"' in q["sql"] for q in captured))

    def test_short_prefix_falls_back_to_lower_boost_and_deduplicates_keywords(self):
        self.customer("Denied", "CX-1", owner=8)
        high = self.customer("High", "CX-2", alternate_id="CX-22")
        lower = self.customer("Lower", "other", alternate_id="CX-3")
        contract = Contract.objects.create(title="Contract", owner=1, number="CX-4")

        hits = find(
            "CX",
            models=[Customer, Contract],
            limit=3,
            strategies=[IdentifierMatch(prefix=True)],
        )
        self.assertEqual(
            [(hit.model, hit.object_id, hit.score) for hit in hits],
            [
                (Customer, str(high.pk), 10),
                (Customer, str(lower.pk), 8),
                (Contract, str(contract.pk), 1),
            ],
        )

    def test_field_weights_and_nondefault_strategies(self):
        ordinary = self.customer("Freight trader", description="falcon")
        boosted = self.customer("Northern Falcon vessel")
        hits = find("falcon", strategies=[DEFAULT_STRATEGIES[4]])
        self.assertEqual([hit.object_id for hit in hits], [str(boosted.pk), str(ordinary.pk)])
        self.assertGreater(hits[0].score, hits[1].score)

    def test_query_is_plain_text_and_prefix_wildcards_are_literals(self):
        literal = self.customer("Percent", "A%_7-123")
        self.customer("Unrelated", "ABX7-123")
        self.assertEqual([r.object_id for r in find("a%_7", models=[Customer])], [str(literal.pk)])
        self.assertEqual(find("' OR 1 = 1 --", models=[Customer]), [])
        self.assertEqual(find("   "), [])
        with self.assertRaises(ValueError):
            find("a" * 257)
        with self.assertRaises(ValueError):
            find("a", limit=101)

    def test_authorization_applied_before_limit_and_permission_revocation_is_live(self):
        visible = self.customer("Nordwind Airlines", description="public")
        hidden_id = self.customer("Secret customer", "Nordwind", owner=8, description="sensitive")
        hidden_article = Article.objects.create(
            name="Nordwind",
            owner=8,
            body="secret outbox body",
        )
        PrivateNote.objects.create(title="Nordwind")
        self.assertEqual(process_batch().processed, 1)
        first = find("Nordwind", limit=1)
        self.assertEqual(
            [(r.model, r.object_id, r.description, r.metadata) for r in first],
            [
                (Customer, str(visible.pk), "public", {}),
            ],
        )
        self.assertEqual(find("sensitive"), [])
        self.assertEqual(find("secret outbox body"), [])
        self.assertEqual(find("secrt customr", strategies=[FuzzyMatch()]), [])
        grant = Permission.objects.create(customer=hidden_id, principal=1)
        before = SearchDocument.objects.get(content_type="catalog.customer", object_id=hidden_id.pk)
        results = find("Nordwind", limit=1)
        self.assertEqual(results[0].object_id, str(hidden_id.pk))
        grant.delete()
        after = SearchDocument.objects.get(pk=before.pk)
        self.assertEqual(before.revision, after.revision)
        self.assertEqual(find("Nordwind", limit=1)[0].object_id, str(visible.pk))
        self.assertFalse(
            any(
                row.model is Article and row.object_id == str(hidden_article.pk)
                for row in find("Nordwind")
            )
        )
        self.assertEqual(search.search(query="Nordwind", context=SearchContext()), [])

    def test_model_specific_filters_are_intersections_and_hydration_is_batched(self):
        permitted = self.customer("Harbor road", "ZONE-A")
        filtered = self.customer("Harbor road", "ZONE-B")
        denied = self.customer("Harbor road", "ZONE-C", owner=3)
        contract = Contract.objects.create(title="Harbor road", owner=1, number="ZONE-A")
        filters = {Customer: Customer.objects.filter(pk__in=[permitted.pk, denied.pk])}
        with CaptureQueriesContext(connection) as captured:
            rows = find(
                "ZONE-A", models=[Customer, Contract], filters=filters, limit=2, hydrate=True
            )
        self.assertEqual([r.instance for r in rows], [permitted, contract])
        serialized = rows[0].as_dict()
        self.assertEqual(serialized["model"], "catalog.customer")
        self.assertNotIn("instance", serialized)
        selects = [q["sql"] for q in captured if q["sql"].startswith("SELECT")]
        self.assertEqual(sum('FROM "pgsnoop_searchdocument"' in sql for sql in selects), 1)
        self.assertEqual(sum('SELECT "catalog_customer"."id"' in sql for sql in selects), 1)
        self.assertEqual(sum('SELECT "catalog_contract"."id"' in sql for sql in selects), 1)
        self.assertEqual(
            find("ZONE-B", models=[Customer], filters=filters, strategies=[DEFAULT_STRATEGIES[0]]),
            [],
        )
        self.assertEqual(
            find("ZONE-C", models=[Customer], filters=filters, strategies=[DEFAULT_STRATEGIES[0]]),
            [],
        )
        self.assertEqual(find("ZONE-B", models=[Customer])[0].object_id, str(filtered.pk))

    def test_policy_can_use_sliced_queryset_and_must_return_correct_model(self):
        first = self.customer("Vessel first")
        self.customer("Vessel second")
        index = search.indexes[Customer]
        with patch.object(index, "scope_queryset", side_effect=lambda q, c: q.order_by("pk")[:1]):
            self.assertEqual(
                [r.object_id for r in find("Vessel", models=[Customer])], [str(first.pk)]
            )
        with patch.object(index, "scope_queryset", return_value=Contract.objects.all()):
            with self.assertRaises(ImproperlyConfigured):
                find("Vessel", models=[Customer])

    def test_progressive_search_touches_one_document_query_and_skips_short_fuzzy(self):
        self.customer("Visible", "CP-1234")
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(find("CP-1234", limit=1)[0].tier, Tier.IDENTIFIER)
        document_queries = [q for q in captured if 'FROM "pgsnoop_searchdocument"' in q["sql"]]
        self.assertEqual(len(document_queries), 1)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(find("ab", strategies=[FuzzyMatch()]), [])
        self.assertFalse(any('FROM "pgsnoop_searchdocument"' in q["sql"] for q in captured))

    def test_timeout_keeps_completed_tiers_and_restores_connection_settings(self):
        self.customer("Visible", "CP-1234")

        @dataclass
        class SlowMatch:
            tier: int = 80

            def match(self, query, documents, *, limit):
                return Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(1))", [], FloatField()))

        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            before = cursor.fetchone()[0]
        hits = find(
            "CP-1234",
            strategies=[DEFAULT_STRATEGIES[0], SlowMatch()],
            limit=2,
            options=SearchOptions(timeout_ms=200, jit=False),
        )
        self.assertEqual(len(hits), 1)
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], before)
        self.assertEqual(Customer.objects.count(), 1)

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '35ms'")
            self.assertEqual(
                find("CP-1234", strategies=[SlowMatch()], options=SearchOptions(timeout_ms=1500)),
                [],
            )
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "35ms")

    def test_providers_participate_in_tiers_but_deferred_providers_need_explicit_execution(self):
        class Pages:
            key = "pages"
            tier = Tier.TITLE
            deferred = False

            def search(self, query, context, *, limit):
                if context.attributes.get("principal") == 1:
                    yield ProviderHit("settings", "Settings", url="/settings", group="Navigation")

        class Assistant(Pages):
            key = "assistant"
            deferred = True

        self.customer("Billing", "SETTINGS")
        page, assistant = Pages(), Assistant()
        with patch.dict(search.providers, {"pages": page, "assistant": assistant}, clear=True):
            with patch.object(assistant, "search", wraps=assistant.search) as deferred:
                hits = find("settings")
                self.assertEqual([row.provider for row in hits], [None, "pages"])
                self.assertEqual(find("settings", models=[Customer])[0].provider, None)
                deferred.assert_not_called()
                self.assertEqual(
                    search.search_deferred(query="settings", context=CONTEXT)[0].provider,
                    "assistant",
                )
                deferred.assert_called_once()
            self.assertEqual(search.search(query="settings", context=SearchContext()), [])

    def test_no_session_setting_changes_after_success(self):
        self.customer("Settings", "SETTING-1")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('jit'), current_setting('work_mem')")
            before = cursor.fetchone()
        with transaction.atomic():
            find("SETTING-1", limit=1, options=SearchOptions(jit=False, work_mem_kb=1024))
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('jit'), current_setting('work_mem')")
                self.assertEqual(cursor.fetchone(), before)

    def test_lookup_returns_visible_references_in_order_with_current_data(self):
        mine = self.customer("Saved Logistics", "SAVED-1")
        hidden = self.customer("Saved secret", "SAVED-2", owner=8)
        contract = Contract.objects.create(title="Saved contract", owner=1, number="S-1")
        gone = self.customer("Saved and deleted", "SAVED-3")
        gone_id = gone.pk
        gone.delete()
        references = [
            ("catalog.contract", contract.pk),
            (Customer, hidden.pk),
            ("catalog.customer", mine.pk),
            ("catalog.customer", gone_id),
            ("catalog.unknown", 1),
            ("catalog.customer", mine.pk),
        ]
        rows = search.lookup(references=references, context=CONTEXT)
        self.assertEqual(
            [(row.model, row.object_id) for row in rows],
            [(Contract, str(contract.pk)), (Customer, str(mine.pk))],
        )
        self.assertEqual(
            (rows[0].group, rows[0].url), ("catalog.contract", f"/contracts/{contract.pk}")
        )
        Customer.objects.filter(pk=mine.pk).update(name="Renamed Logistics")
        self.assertEqual(
            search.lookup(references=[(Customer, mine.pk)], context=CONTEXT)[0].title,
            "Renamed Logistics",
        )
        Permission.objects.create(customer=hidden, principal=1)
        self.assertEqual(len(search.lookup(references=references, context=CONTEXT)), 3)
        self.assertEqual(search.lookup(references=[], context=CONTEXT), [])
        with self.assertRaises(ValueError):
            search.lookup(references=[(Customer, n) for n in range(201)], context=CONTEXT)

    def test_registration_checks_report_missing_dependencies_and_invalid_columns(self):
        from pgsnoop.checks import check_registrations

        class MissingDependency(SearchIndex[Customer]):
            title = TextField("country__name")

        class UnsupportedColumn(SearchIndex[Customer]):
            title = TextField("country")

        class MissingChain(SearchIndex[Customer]):
            dependencies = ("country",)
            title = TextField("name")
            region = StoredField("country__region__name")

        class TooDeep(SearchIndex[Customer]):
            dependencies = ("country__region__a__b__c__d__e",)
            title = TextField("name")

        for index, expected in [
            (MissingDependency(), "relational dependency"),
            (UnsupportedColumn(), "scalar database column"),
            (MissingChain(), "relational dependency 'country__region'"),
            (TooDeep(), "more than 6 foreign keys"),
        ]:
            with patch.dict(search.indexes, {Customer: index}):
                messages = check_registrations(None)
                self.assertEqual(len(messages), 1)
                self.assertEqual(messages[0].id, "pgsnoop.E001")
                self.assertIn(expected, messages[0].msg)

    def test_obsolete_schema_version_does_not_expose_document(self):
        article = Article.objects.create(owner=1, name="Obsolete version", body="A private field")
        self.assertEqual(process_batch().processed, 1)
        self.assertEqual(find("Obsolete version")[0].object_id, str(article.pk))
        index = search.indexes[Article]
        with patch.object(index, "schema_version", 2):
            self.assertEqual(find("Obsolete version"), [])
