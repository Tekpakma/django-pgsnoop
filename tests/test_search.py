from dataclasses import dataclass
from unittest.mock import patch
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from django.db.models import (
    BooleanField,
    Count,
    Exists,
    F,
    FloatField,
    Func,
    IntegerField,
    OuterRef,
    Q,
    Value,
    Window,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Lower, RowNumber
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from pgsnoop import (
    LookupTimeout,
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
from pgsnoop.strategies import (
    DEFAULT_STRATEGIES,
    FullTextMatch,
    FullTextPrefixMatch,
    FuzzyMatch,
    IdentifierMatch,
    Match,
    TitleMatch,
)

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

    def test_progressive_search_stops_when_authorized_lexical_tiers_fill_the_page(self):
        exact = self.customer("Atlas", "ATLAS", alternate_id="ATLAS-ALT")
        prefix = self.customer("Atlas", "ATLAS-1")
        title = self.customer("Atlas")
        self.customer("Atlas logistics")
        self.customer("Atlas private", "ATLAS-2", owner=8)
        filtered = self.customer("Atlas filtered", "ATLAS-3")
        with CaptureQueriesContext(connection) as captured:
            hits = find(
                "atlas",
                models=[Customer],
                filters={Customer: Customer.objects.exclude(pk=filtered.pk)},
                limit=3,
            )
        self.assertEqual(
            [hit.object_id for hit in hits],
            [str(row.pk) for row in (exact, prefix, title)],
        )
        self.assertEqual(
            [hit.tier for hit in hits],
            [Tier.IDENTIFIER, Tier.IDENTIFIER_PREFIX, Tier.TITLE],
        )
        queries = [q["sql"] for q in captured if 'FROM "pgsnoop_searchdocument"' in q["sql"]]
        self.assertEqual(len(queries), 3)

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

    def test_scope_first_preserves_ranking_filters_and_live_access(self):
        visible = self.customer("Rail cargo manual")
        shared = self.customer("Rail cargo inspection", owner=8)
        self.customer("Rail cargo private register", owner=8, description="Private text")
        filtered = self.customer("Rail cargo excluded")
        contract = Contract.objects.create(title="Rail cargo agreement", owner=1)
        pending = Article.objects.create(name="Rail cargo update", owner=1)
        self.assertEqual(process_batch().processed, 1)
        Article.objects.filter(pk=pending.pk).update(body="Pending text")
        grant = Permission.objects.create(customer=shared, principal=1)
        Permission.objects.bulk_create(
            [Permission(customer=visible, principal=principal) for principal in (2, 3)]
        )
        arguments = {
            "models": [Customer, Contract, Article],
            "filters": {Customer: Customer.objects.exclude(pk=filtered.pk)},
            "strategies": [FullTextMatch(), FullTextPrefixMatch(), FuzzyMatch()],
        }
        with patch("pgsnoop.engine.scope_keys", return_value=None):
            expected = find("rail cargo", **arguments)
        with CaptureQueriesContext(connection) as captured:
            hits = find("rail cargo", **arguments)
        self.assertTrue(any("WITH pgsnoop_scope_keys" in query["sql"] for query in captured))
        self.assertEqual(hits, expected)
        self.assertCountEqual(
            [(hit.model, hit.object_id) for hit in hits],
            [(type(record), str(record.pk)) for record in (visible, shared, contract)],
        )

        grant.delete()
        self.assertNotIn(str(shared.pk), [hit.object_id for hit in find("rail cargo", **arguments)])

    def test_scope_first_uses_indexed_ranking_once_the_probe_overflows(self):
        self.customer("Unrelated first record")
        self.customer("Unrelated second record")
        tail = self.customer("Signal routing workshop")
        with patch("pgsnoop.scope_first._SCOPE_LIMIT", 2), CaptureQueriesContext(connection) as sql:
            hits = find(
                "routing worksho",
                models=[Customer, Contract],
                strategies=[FullTextMatch(), FullTextPrefixMatch()],
            )
        self.assertEqual(
            [(hit.object_id, hit.tier) for hit in hits], [(str(tail.pk), Tier.FULL_TEXT_PREFIX)]
        )
        self.assertEqual(sum("WITH pgsnoop_scope_keys" in query["sql"] for query in sql), 1)

    def test_scope_first_filters_can_read_the_complete_document_table(self):
        self.customer("Rail cargo manual")
        self.customer("Index access marker", owner=8)
        filters = {
            Customer: Customer.objects.filter(
                ~Exists(SearchDocument.objects.filter(title="Index access marker"))
            )
        }
        with CaptureQueriesContext(connection) as sql:
            hits = find(
                "rail cargo",
                models=[Customer, Contract],
                filters=filters,
                strategies=[FullTextMatch()],
            )
        self.assertTrue(any("WITH pgsnoop_scope_keys" in query["sql"] for query in sql))
        self.assertEqual(hits, [])

    def test_scope_first_leaves_set_sensitive_scopes_to_the_existing_query(self):
        denied = self.customer("Rail cargo private")
        allowed = self.customer("Rail cargo public")
        scope = Customer.objects.exclude(pk=denied.pk).order_by("pk")[:1]
        with (
            patch.object(search.indexes[Customer], "scope_queryset", return_value=scope),
            CaptureQueriesContext(connection) as sql,
        ):
            hits = find("rail cargo", models=[Customer, Contract], strategies=[FullTextMatch()])
        self.assertEqual([hit.object_id for hit in hits], [str(allowed.pk)])
        self.assertFalse(any("WITH pgsnoop_scope_keys" in query["sql"] for query in sql))

    def test_scope_first_is_charged_to_the_search_deadline(self):
        customer = self.customer("Rail cargo manual")
        slow_keys = (
            "SELECT 'catalog.customer'::text, %s::text FROM (SELECT pg_sleep(0.5)) AS delay",
            (str(customer.pk),),
        )
        with patch("pgsnoop.engine.scope_keys", return_value=slow_keys):
            response = search.search_response(
                query="rail cargo",
                context=CONTEXT,
                models=[Customer, Contract],
                strategies=[FullTextMatch()],
                options=SearchOptions(timeout_ms=100),
            )
        self.assertFalse(response.complete)
        self.assertEqual(response.results, [])
        self.assertEqual(Customer.objects.count(), 1)

    def test_word_prefix_keeps_tiers_priorities_and_authorization_before_limit(self):
        self.customer("Private Vancouver dock", owner=8)
        filtered = self.customer("Vancouver freight agent")
        customer = self.customer("Visible Vancouver depot")
        whole_word = self.customer("Warehouse equipment", description="Operates a delivery van")
        contract = Contract.objects.create(
            title="Dock agreement — Vancouver", owner=1, number="DC-1"
        )

        hits = find(
            "van",
            models=[Customer, Contract],
            filters={Customer: Customer.objects.exclude(pk=filtered.pk)},
            strategies=[FullTextMatch(), FullTextPrefixMatch()],
            limit=3,
        )
        self.assertEqual(
            [(hit.model, hit.object_id, hit.tier) for hit in hits],
            [
                (Customer, str(whole_word.pk), Tier.FULL_TEXT),
                (Contract, str(contract.pk), Tier.FULL_TEXT_PREFIX),
                (Customer, str(customer.pk), Tier.FULL_TEXT_PREFIX),
            ],
        )

    def test_bounded_word_prefix_checks_higher_priority_matches_outside_the_window(self):
        Contract.objects.bulk_create(
            [Contract(pk=UUID(int=number), owner=1, title="Unrelated") for number in range(1, 257)]
        )
        self.customer("Vancouver private sale", owner=8)
        public = [self.customer("Vancouver depot"), self.customer("Vancouver freight agent")]
        contract = Contract.objects.create(
            pk=UUID(int=257), owner=1, title="Late Vancouver agreement"
        )
        hits = find(
            "vanc", models=[Customer, Contract], strategies=[FullTextPrefixMatch()], limit=2
        )
        self.assertEqual(
            [hit.object_id for hit in hits], [str(contract.pk), min(str(c.pk) for c in public)]
        )

    def test_short_final_word_with_an_authorized_completion_skips_fuzzy_supplement(self):
        self.customer("Northern Rail terminal Oslo")
        self.customer("Private terminal Vancouver", owner=8)
        strategies = [FullTextPrefixMatch(), FuzzyMatch()]
        with patch.object(FuzzyMatch, "match", return_value=None) as fuzzy:
            hits = find("terminal osl", models=[Customer], strategies=strategies)
            self.assertEqual([hit.tier for hit in hits], [Tier.FULL_TEXT_PREFIX])
            fuzzy.assert_not_called()
            self.assertEqual(find("terminal van", models=[Customer], strategies=strategies), [])
            fuzzy.assert_called_once()

    def test_fallback_only_word_prefix_runs_without_earlier_model_hits(self):
        titled = self.customer("Harbor terminal")
        completion = self.customer("Importer", description="harbor terminals overview")
        strategies = [TitleMatch(), FullTextPrefixMatch(fallback_only=True)]
        hits = find("harbor terminal", models=[Customer], strategies=strategies)
        self.assertEqual([hit.object_id for hit in hits], [str(titled.pk)])
        hits = find("harbor termin", models=[Customer], strategies=strategies)
        self.assertCountEqual([hit.object_id for hit in hits], [str(titled.pk), str(completion.pk)])
        self.assertEqual({hit.tier for hit in hits}, {Tier.FULL_TEXT_PREFIX})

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

    def test_prefix_ranges_match_exactly_the_keys_with_the_prefix(self):
        from pgsnoop.models import SearchKeyword
        from pgsnoop.strategies import normalized

        document = SearchDocument.objects.get(
            content_type="catalog.customer", object_id=self.customer("Range", "RANGE").pk
        )
        top = chr(0x10FFFF)
        values = [
            "cp",
            "cp-0",
            "cp-00003",
            "cp-00003" + top,
            "cp-00003" + top * 3 + "z",
            "cp-0000" + top,
            "cp-00004",
            "cp-0000/",
            "cp-0000_",
            "cp-0000%",
            "cq",
            "cp-ä" + "x" * 300,
            "cp-" + top * 509,
            top * 512,
            "é" * 512,
            "a%_7-123",
            "abx7-123",
        ]
        SearchKeyword.objects.bulk_create(
            SearchKeyword(document=document, value=value, boost=1) for value in values
        )
        stored = list(SearchKeyword.objects.values_list("value", flat=True))
        prefixes = ["c", "cp-", "CP-0000", "cp-00003", "cp-0000" + top, top, top * 2, "é", "a%_"]
        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                matched = SearchKeyword.objects.filter(value__pgsnoop_prefix=normalized(prefix))
                expected = [value for value in stored if value.startswith(prefix.lower())]
                self.assertCountEqual(matched.values_list("value", flat=True), expected)
        title = SearchDocument.objects.filter(title_key__pgsnoop_prefix=normalized("RAN"))
        self.assertEqual(list(title.values_list("pk", flat=True)), [document.pk])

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

    def test_window_policy_preserves_the_allowed_rows_in_all_search_paths(self):
        allowed = self.customer("Vessel first", "SHIP-1")
        denied = self.customer("Vessel second", "SHIP-2", description="Private cargo")

        def scope(queryset, context):
            return queryset.alias(position=Window(RowNumber(), order_by=F("pk").asc())).filter(
                position=1
            )

        with patch.object(search.indexes[Customer], "scope_queryset", side_effect=scope):
            self.assertEqual(find("SHIP-2", models=[Customer], strategies=[IdentifierMatch()]), [])
            hits = find("ves", models=[Customer], strategies=[FullTextPrefixMatch()], hydrate=True)
            self.assertEqual([hit.instance for hit in hits], [allowed])
            references = [(Customer, denied.pk), (Customer, allowed.pk)]
            hits = search.lookup(references=references, context=CONTEXT)
            self.assertEqual([hit.object_id for hit in hits], [str(allowed.pk)])

    def test_set_operations_apply_before_policy_primary_key_projection(self):
        self.customer("Vessel first", "SHIP-1")
        self.customer("Vessel second", "SHIP-2")
        queryset = Customer.objects.order_by()
        intersection = queryset.annotate(marker=Value(1)).intersection(
            queryset.annotate(marker=Value(2))
        )
        self.assertEqual(list(intersection), [])
        with patch.object(search.indexes[Customer], "scope_queryset", return_value=intersection):
            self.assertEqual(find("SHIP-1", models=[Customer]), [])

    def test_scalar_annotations_use_exists_and_set_returning_ones_keep_their_rows(self):
        owned = self.customer("Vessel owned", "SHIP-1")
        shared = self.customer("Vessel shared", "SHIP-2", owner=8)
        self.customer("Vessel hidden", "SHIP-3", owner=8)
        Permission.objects.create(customer=shared, principal=1)

        def annotated(queryset, context):
            grant = Permission.objects.filter(customer=OuterRef("pk"), principal=1)
            return queryset.annotate(shared=Exists(grant), label=Lower("name")).filter(
                Q(owner=1) | Q(shared=True)
            )

        def set_returning(queryset, context):
            empty = Func(
                Value("{}"),
                function="unnest",
                template="unnest(%(expressions)s::int[])",
                output_field=IntegerField(),
            )
            return queryset.annotate(member=empty)

        index = search.indexes[Customer]
        with patch.object(index, "scope_queryset", side_effect=annotated):
            with CaptureQueriesContext(connection) as captured:
                hits = find("vessel", models=[Customer], hydrate=True)
            self.assertCountEqual([hit.instance for hit in hits], [owned, shared])
            self.assertFalse(any("pgsnoop_scope" in query["sql"] for query in captured))
        with patch.object(index, "scope_queryset", side_effect=set_returning):
            self.assertEqual(find("vessel", models=[Customer], hydrate=True), [])
            self.assertEqual(find("SHIP-1", models=[Customer]), [])

    def test_grouped_policy_without_primary_keys_fails_closed(self):
        self.customer("Vessel first", "SHIP-1")
        grouped = Customer.objects.values("owner").annotate(total=Count("pk")).filter(total=1)
        with patch.object(search.indexes[Customer], "scope_queryset", return_value=grouped):
            with self.assertRaisesMessage(ImproperlyConfigured, "must select the model's PK"):
                find("SHIP-1", models=[Customer])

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
        self.customer("Slow-tier candidate")

        @dataclass
        class SlowMatch:
            tier: int = 80

            def match(self, query, documents, *, limit):
                return Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(1))", [], FloatField()))

        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            before = cursor.fetchone()[0]
        response = search.search_response(
            query="CP-1234",
            context=CONTEXT,
            strategies=[DEFAULT_STRATEGIES[0], SlowMatch()],
            limit=2,
            options=SearchOptions(timeout_ms=200, jit=False),
        )
        self.assertEqual(len(response.results), 1)
        self.assertFalse(response.complete)
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], before)
        self.assertEqual(Customer.objects.count(), 2)

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '35ms'")
            self.assertEqual(
                find("CP-1234", strategies=[SlowMatch()], options=SearchOptions(timeout_ms=1500)),
                [],
            )
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "35ms")

    def test_supplemental_fuzzy_timeout_preserves_later_tiers_and_hydration(self):
        exact = self.customer("Exact", "CP-1234")
        later = self.customer("Later")
        self.customer("Hidden", owner=8)

        class LaterMatch:
            tier = Tier.SEMANTIC

            def match(self, query, documents, *, limit):
                return Match(Q(title__in=["Later", "Hidden"]), Value(1.0))

        slow = Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(0.2))", [], FloatField()))
        with (
            transaction.atomic(),
            connection.cursor() as cursor,
            patch.object(FuzzyMatch, "match", return_value=slow),
        ):
            cursor.execute("SET LOCAL statement_timeout = '1s'")
            response = search.search_response(
                query="CP-1234",
                context=CONTEXT,
                models=[Customer],
                strategies=[IdentifierMatch(), FuzzyMatch(), LaterMatch()],
                options=SearchOptions(timeout_ms=1000, fuzzy_supplement_timeout_ms=10),
                hydrate=True,
            )
            hits = response.results
            self.assertFalse(response.complete)
            self.assertEqual([hit.instance for hit in hits], [exact, later])
            self.assertEqual([hit.tier for hit in hits], [Tier.IDENTIFIER, Tier.SEMANTIC])
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "1s")

    def test_fuzzy_only_search_retains_the_normal_budget(self):
        fuzzy = self.customer("Fuzzy result")
        slow = Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(0.05))", [], FloatField()))
        with patch.object(FuzzyMatch, "match", return_value=slow):
            hits = find(
                "fuzzy typo",
                models=[Customer],
                strategies=[FuzzyMatch()],
                options=SearchOptions(timeout_ms=1000, fuzzy_supplement_timeout_ms=10),
            )
        self.assertEqual([(hit.object_id, hit.tier) for hit in hits], [(str(fuzzy.pk), Tier.FUZZY)])

    def test_long_word_typo_can_match_by_whole_word_without_bypassing_permissions(self):
        self.customer("Vancouver private rail depot", owner=8)
        public = self.customer("Rail depot Vancouver")
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL pg_trgm.word_similarity_threshold = '0.6'")
            cursor.execute("SET LOCAL pg_trgm.strict_word_similarity_threshold = '0.5'")
            self.assertEqual(
                find("vandouver", strategies=[FuzzyMatch(whole_word_fallback=False)]), []
            )
            hits = find("vandouver", strategies=[FuzzyMatch()])
        self.assertEqual(
            [(hit.object_id, hit.tier) for hit in hits], [(str(public.pk), Tier.FUZZY)]
        )

    def test_long_word_typo_uses_only_the_ordinary_match_when_it_finds_a_hit(self):
        public = self.customer("Nordwind Engineering")
        with patch.object(FuzzyMatch, "_whole_word_match") as fallback:
            hits = find("nordwnd", models=[Customer], strategies=[FuzzyMatch()])
        self.assertEqual(
            [(hit.object_id, hit.tier) for hit in hits], [(str(public.pk), Tier.FUZZY)]
        )
        fallback.assert_not_called()

    def test_completion_distinguishes_an_exhausted_budget_from_a_miss(self):
        self.customer("Atlas")
        arguments = {"query": "absent", "context": CONTEXT, "models": [Customer]}
        response = search.search_response(**arguments)
        self.assertEqual(response.results, [])
        self.assertTrue(response.complete)
        with patch("pgsnoop.engine.monotonic", side_effect=[0, 100]):
            response = search.search_response(**arguments)
        self.assertEqual(response.results, [])
        self.assertFalse(response.complete)

    def test_lookup_timeout_preserves_the_callers_transaction_and_timeout(self):
        customer = self.customer("Shortcut")
        slow = RawSQL("(SELECT true FROM pg_sleep(0.5))", [], BooleanField())
        arguments = {"references": [(Customer, customer.pk)], "context": CONTEXT}
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '35ms'")
            with patch.object(
                search.indexes[Customer], "scope_queryset", side_effect=lambda q, c: q.filter(slow)
            ):
                with self.assertRaises(LookupTimeout):
                    search.lookup(**arguments)
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "35ms")
            self.assertEqual(search.lookup(**arguments)[0].title, "Shortcut")

    def test_eager_policy_timeout_fails_closed_and_keeps_the_callers_transaction(self):
        page = self.customer("Scoped result", "SCOPE-1")

        def scope(queryset, context):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(0.5)")
            return queryset

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '35ms'")
            with patch.object(search.indexes[Customer], "scope_queryset", side_effect=scope):
                response = search.search_response(
                    query="SCOPE-1", context=CONTEXT, models=[Customer]
                )
                self.assertEqual(response.results, [])
                self.assertFalse(response.complete)
                with self.assertRaises(LookupTimeout):
                    search.lookup(references=[(Customer, page.pk)], context=CONTEXT)
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "35ms")
            self.assertEqual(find("SCOPE-1", models=[Customer], limit=1)[0].object_id, str(page.pk))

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
        for reference_model in (Customer, "catalog.unknown"):
            with self.assertRaises(ValueError):
                search.lookup(references=[(reference_model, mine.pk)] * 201, context=CONTEXT)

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
