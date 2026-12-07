import json
from io import BytesIO
from unittest.mock import patch

from django.db.models import BooleanField, FloatField, Q
from django.db.models.expressions import RawSQL
from django.test import Client, TestCase, override_settings

from pgsnoop import Tier, search
from pgsnoop.strategies import FuzzyMatch, Match
from tests.catalog.models import Contract, Customer, Permission


@override_settings(DEMO_WORKERS_AI=("", "", ""))
class PlaygroundIntegrationTests(TestCase):
    def test_direct_identifier_resolution_respects_duplicates_sources_and_live_visibility(self):
        customer = Customer.objects.create(name="Nordwind", owner=1, business_id="CP-1234")
        private = Customer.objects.create(name="Private account", owner=2, business_id="CP-1234")
        suffix = Customer.objects.create(name="Supply", owner=1, business_id="CP-1234-B")

        def find(source="all"):
            payload = self.client.get("/api/search/", {"q": " cp-1234 ", "source": source}).json()
            self.assertTrue(payload["complete"])
            return [(hit["model"], hit["object_id"], hit["tier"]) for hit in payload["results"]]

        exact = ("catalog.customer", str(customer.pk), Tier.IDENTIFIER)
        self.assertEqual(find(), [exact])
        grant = Permission.objects.create(customer=private, principal=1)
        self.assertEqual(
            find(),
            [
                *sorted([exact, ("catalog.customer", str(private.pk), Tier.IDENTIFIER)]),
                ("catalog.customer", str(suffix.pk), Tier.IDENTIFIER_PREFIX),
            ],
        )
        grant.delete()
        self.assertEqual(find(), [exact])

        duplicate = Contract.objects.create(title="Public agreement", owner=1, number="CP-1234")
        self.assertEqual(find("customers"), [exact])
        self.assertEqual(
            find("contracts"), [("catalog.contract", str(duplicate.pk), Tier.IDENTIFIER)]
        )
        self.assertEqual(len(find()), 3)

        duplicate.delete()
        Customer.objects.filter(pk=customer.pk).update(owner=2)
        self.assertEqual(find(), [("catalog.customer", str(suffix.pk), Tier.IDENTIFIER_PREFIX)])

    def test_unfinished_declared_ids_return_prefixes_and_variable_length_ids_keep_matches(self):
        Customer.objects.create(name="Main", owner=1, business_id="CP-1234")
        Customer.objects.create(name="Branch", owner=1, business_id="CP-1234-B")
        Customer.objects.create(name="CP-12 manual", owner=1, business_id="DOC-1")
        Customer.objects.create(name="Generated first", owner=1, business_id="CX-1")
        Customer.objects.create(name="Generated tenth", owner=1, business_id="CX-10")

        def find(query):
            payload = self.client.get("/api/search/", {"q": query, "fuzzy": "0"}).json()
            return [(hit["title"], hit["tier"]) for hit in payload["results"]]

        self.assertEqual(
            find("CP-12"), [("Main", Tier.IDENTIFIER_PREFIX), ("Branch", Tier.IDENTIFIER_PREFIX)]
        )
        self.assertEqual(find("CP-1234-"), [("Branch", Tier.IDENTIFIER_PREFIX)])
        self.assertEqual(find("CP-1234-B"), [("Branch", Tier.IDENTIFIER)])
        self.assertEqual(
            find("CX-1"),
            [("Generated first", Tier.IDENTIFIER), ("Generated tenth", Tier.IDENTIFIER_PREFIX)],
        )

    def test_fuzzy_search_runs_when_earlier_tiers_find_no_authorized_record(self):
        customer = Customer.objects.create(name="Nordwind Engineering", owner=1)
        Contract.objects.create(title="Nordwind Freight Agreement", owner=1)
        Customer.objects.create(name="Nordwnd", owner=2)

        with patch.object(FuzzyMatch, "match") as fuzzy:
            payload = self.client.get("/api/search/", {"q": "Nordwind"}).json()
        fuzzy.assert_not_called()
        self.assertEqual(
            {hit["title"] for hit in payload["results"]},
            {"Nordwind Engineering", "Nordwind Freight Agreement"},
        )

        payload = self.client.get("/api/search/", {"q": "nordwnd"}).json()
        self.assertIn(str(customer.pk), [hit["object_id"] for hit in payload["results"]])
        self.assertTrue(all(hit["tier"] == Tier.FUZZY for hit in payload["results"]))

    def test_api_rejects_nonlocal_clients_and_unexpected_hosts(self):
        url = "/api/search/?q=Atlas"
        response = self.client.get(
            url, REMOTE_ADDR="192.0.2.1", headers={"X-Forwarded-For": "127.0.0.1"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(url, headers={"Host": "demo.example"}).status_code, 400)
        self.assertEqual(self.client.get(url, REMOTE_ADDR="::1").status_code, 200)

    def test_partial_city_matches_inside_titles_and_respects_the_current_persona(self):
        Customer.objects.create(name="Rail depot — Vancouver", owner=1, business_id="RD-1")
        Customer.objects.create(name="Railway branch — Vancouver", owner=1, business_id="RD-2")
        Customer.objects.create(name="Rail warehouse — Oslo", owner=1, business_id="RD-3")
        Customer.objects.create(
            name="Rail depot — Vancouver (private)", owner=2, business_id="RD-4"
        )

        def find(query):
            response = self.client.get(
                "/api/search/", {"q": query, "persona": "operations", "fuzzy": "0"}
            )
            self.assertEqual(response.status_code, 200)
            return [(hit["title"], hit["tier"]) for hit in response.json()["results"]]

        self.assertEqual(find("os"), [("Rail warehouse — Oslo", Tier.FULL_TEXT_PREFIX)])
        self.assertEqual(find("rail vanc"), [("Rail depot — Vancouver", Tier.FULL_TEXT_PREFIX)])
        self.assertEqual(find("rail | ! vanc"), [("Rail depot — Vancouver", Tier.FULL_TEXT_PREFIX)])
        self.assertEqual(find("missing | vanc"), [])
        self.assertEqual(find("rail vancouver"), [("Rail depot — Vancouver", Tier.FULL_TEXT)])
        self.assertEqual(find("RD-3")[0], ("Rail warehouse — Oslo", Tier.IDENTIFIER))
        self.assertEqual(find("v"), [])

    def test_prefix_search_returns_authorized_fast_tiers_before_full_text(self):
        Customer.objects.create(name="Atlas", owner=1, business_id="AT-1")
        Customer.objects.create(name="Atlas Finance", owner=2, business_id="AT-2")
        Contract.objects.create(title="Atlas Agreement", owner=1, number="AT-3")
        Customer.objects.create(
            name="Cargo Services", owner=1, business_id="CS-1", description="Atlas integration"
        )
        params = {"q": "Atlas", "persona": "operations"}

        preview = self.client.get("/api/search/", {**params, "stage": "prefix"}).json()
        self.assertFalse(preview["complete"])
        self.assertEqual(
            [(hit["title"], hit["tier"]) for hit in preview["results"]],
            [("Atlas", Tier.TITLE), ("Atlas Agreement", Tier.TITLE_PREFIX)],
        )
        full = self.client.get("/api/search/", params).json()
        self.assertTrue(full["complete"])
        self.assertEqual(full["results"][:2], preview["results"])
        self.assertEqual([hit["title"] for hit in full["results"]][2:], ["Cargo Services"])

    def test_prefix_search_can_finish_with_a_full_page_or_a_page_provider(self):
        for number in range(22):
            Customer.objects.create(name=f"Atlas {number:02}", owner=1, business_id=f"AT-{number}")
        params = {"q": "Atlas", "persona": "operations", "stage": "prefix"}
        preview = self.client.get("/api/search/", params).json()
        self.assertTrue(preview["complete"])
        self.assertEqual(len(preview["results"]), 20)
        for persona, visible in (("operations", True), ("finance", False)):
            pages = self.client.get(
                "/api/search/",
                {**params, "q": "manifest", "source": "commands", "persona": persona},
            ).json()
            self.assertTrue(pages["complete"])
            self.assertEqual(bool(pages["results"]), visible)
        self.assertEqual(
            self.client.get("/api/search/", {**params, "stage": "invalid"}).status_code, 400
        )

    @override_settings(PGSNOOP_OPTIONS={"timeout_ms": 50})
    def test_search_distinguishes_a_timeout_from_no_matches(self):
        Customer.objects.create(name="Atlas", owner=1)
        url = "/api/search/"
        params = {"q": "No match", "source": "customers"}

        class SlowMatch:
            tier = Tier.TITLE

            def match(self, query, documents, *, limit):
                return Match(Q(), RawSQL("(SELECT 1.0 FROM pg_sleep(0.5))", [], FloatField()))

        with patch("demo.views.DEFAULT_STRATEGIES", (SlowMatch(),)):
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])
        self.assertEqual(response.json()["status"], "budget_exhausted")
        self.assertFalse(response.json()["complete"])

        with self.settings(PGSNOOP_OPTIONS={"timeout_ms": 1000}):
            payload = self.client.get(url, params).json()
        self.assertEqual(payload["results"], [])
        self.assertEqual(payload["status"], "complete")
        self.assertTrue(payload["complete"])

    @override_settings(PGSNOOP_LOOKUP_TIMEOUT_MS=30)
    def test_shortcut_timeout_is_a_retryable_error(self):
        customer = Customer.objects.create(name="Atlas", owner=1)
        payload = {
            "persona": "operations",
            "references": [{"source": "catalog.customer", "object_id": str(customer.pk)}],
        }
        url = "/api/search/favourites/"
        slow = RawSQL("(SELECT true FROM pg_sleep(0.5))", [], BooleanField())
        with patch.object(
            search.indexes[Customer], "scope_queryset", side_effect=lambda q, c: q.filter(slow)
        ):
            response = self.client.post(url, payload, content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "budget_exhausted")
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_favourites_resolve_live_records_and_pages_in_saved_order(self):
        customer = Customer.objects.create(name="Shared customer", owner=1, business_id="SH-1")
        contract = Contract.objects.create(title="Finance contract", owner=2, number="FC-1")
        grant = Permission.objects.create(customer=customer, principal=2)
        references = [
            {"source": "workspace", "object_id": "manifest"},
            {"source": "catalog.contract", "object_id": str(contract.pk)},
            {"source": "workspace", "object_id": "search-help"},
            {"source": "catalog.customer", "object_id": str(customer.pk)},
        ]
        params = {"persona": "finance", "references": [*references, references[1]]}

        def find(**overrides):
            response = self.client.post(
                "/api/search/favourites/", {**params, **overrides}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            return [hit["title"] for hit in response.json()["results"]]

        self.assertEqual(find(), ["Finance contract", "Search help", "Shared customer"])
        self.assertEqual(find(source="commands"), ["Search help"])
        self.assertEqual(
            find(persona="operations"), ["Open shipment manifest", "Search help", "Shared customer"]
        )
        Contract.objects.filter(pk=contract.pk).update(title="Renamed contract")
        grant.delete()
        self.assertEqual(find(), ["Renamed contract", "Search help"])
        contract.delete()
        self.assertEqual(find(), ["Search help"])

    def test_favourites_reject_malformed_or_oversized_requests_and_require_csrf(self):
        url = "/api/search/favourites/"
        client = Client(enforce_csrf_checks=True)
        reference = {"source": "workspace", "object_id": "search-help"}
        payload = {"persona": "operations", "references": [reference]}
        self.assertEqual(
            client.post(url, payload, content_type="application/json").status_code, 403
        )
        for invalid in (
            {**payload, "references": [reference] * 51},
            {**payload, "preview": True, "references": [reference] * 179},
            {**payload, "preview": "true"},
            {**payload, "references": [{"source": "catalog.customer", "object_id": "\x00"}]},
            {**payload, "source": []},
        ):
            self.assertEqual(
                self.client.post(url, invalid, content_type="application/json").status_code, 400
            )

    def test_shortcut_preview_batch_is_authorized_and_keeps_details_out(self):
        rows = Customer.objects.bulk_create(
            [
                Customer(
                    name=f"Operations partner {number}", owner=1, description="Customer details"
                )
                for number in range(177)
            ]
        )
        restricted = Customer.objects.create(name="Finance partner", owner=2)
        references = [
            {"source": "catalog.customer", "object_id": str(customer.pk)}
            for customer in (restricted, *rows)
        ]
        url = "/api/search/favourites/"
        response = self.client.post(
            url,
            {"persona": "operations", "references": references, "preview": True},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        payload = response.json()["results"]
        self.assertEqual([hit["object_id"] for hit in payload], [str(row.pk) for row in rows])
        self.assertTrue(all(hit["description"] == "" and hit["metadata"] == {} for hit in payload))

        result = self.client.post(
            url,
            {"persona": "operations", "references": references[-1:]},
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["results"][0]["description"], "Customer details")

    def test_route_suggestion_and_destination_use_the_same_policy(self):
        params = {"q": "manifest", "source": "commands"}
        visible = self.client.get("/api/search/", {**params, "persona": "operations"})
        self.assertEqual(
            [hit["url"] for hit in visible.json()["results"]],
            ["/shipments/manifest"],
        )
        restricted = self.client.get("/api/search/", {**params, "persona": "finance"})
        self.assertEqual(restricted.json()["results"], [])

        self.assertEqual(self.client.get("/api/shipments/manifest/").status_code, 403)
        self.assertEqual(
            self.client.get("/api/shipments/manifest/", {"persona": "operations"}).json()[
                "reference"
            ],
            "SHP-4821",
        )

    @override_settings(DEMO_WORKERS_AI=("a" * 32, "demo-token", "demo-model"))
    @patch("demo.assistant._open_workers_ai")
    def test_ai_is_explicit_and_receives_only_authorized_excerpts(self, workers_ai):
        Customer.objects.create(
            name="Finance Northstar",
            owner=2,
            business_id="FN-42",
            description="Finance excerpt",
        )
        Customer.objects.create(
            name="Operations Northstar",
            owner=1,
            business_id="ON-42",
            description="Restricted operations excerpt",
        )
        workers_ai.return_value.__enter__.return_value = BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": "The catalog has a finance match."}}]}
            ).encode()
        )

        client = Client(enforce_csrf_checks=True)
        params = {"q": "Northstar", "persona": "finance"}
        self.assertEqual(client.get("/api/search/", params).status_code, 200)
        workers_ai.assert_not_called()

        self.assertEqual(
            client.post("/api/search/ask/", params, content_type="application/json").status_code,
            403,
        )
        workers_ai.assert_not_called()

        client.cookies["csrftoken"] = "b" * 32
        response = client.post(
            "/api/search/ask/",
            params,
            content_type="application/json",
            headers={"X-CSRFToken": "b" * 32},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mode"], "workers-ai")
        self.assertEqual(response.json()["sources"], ["Finance Northstar"])

        request = workers_ai.call_args.args[0]
        self.assertEqual(
            json.loads(json.loads(request.data)["messages"][1]["content"]),
            {
                "question": "Northstar",
                "excerpts": [{"title": "Finance Northstar", "excerpt": "Finance excerpt"}],
            },
        )

    @override_settings(DEMO_WORKERS_AI=("a" * 32, "demo-token", "demo-model"))
    @patch("demo.assistant._open_workers_ai")
    def test_ai_rejects_oversized_provider_responses(self, workers_ai):
        workers_ai.return_value.__enter__.return_value = BytesIO(b"x" * (64 * 1024 + 1))
        response = self.client.post(
            "/api/search/ask/", {"q": "Atlas"}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"error": "Workers AI returned an oversized response."})
