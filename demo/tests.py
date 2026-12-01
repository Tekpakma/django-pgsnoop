import json
from io import BytesIO
from unittest.mock import patch

from django.test import Client, TestCase, override_settings

from tests.catalog.models import Customer


@override_settings(DEMO_WORKERS_AI=("", "", ""))
class PlaygroundIntegrationTests(TestCase):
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
    @patch("demo.assistant.urlopen")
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
