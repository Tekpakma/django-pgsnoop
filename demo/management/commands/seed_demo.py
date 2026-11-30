from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from demo.generated_records import seed_generated_records
from pgsnoop.outbox import process_batch
from tests.catalog.models import Article, Contract, Country, Customer, Permission

COUNTRIES = (
    "Norway",
    "Netherlands",
    "Germany",
    "Canada",
    "Singapore",
    "Ireland",
    "Sweden",
    "Finland",
)
CUSTOMERS = (
    (
        1,
        "CP-1234",
        "Nordwind Engineering",
        "Expedited biopharmaceutical handling and cold-chain transport.",
    ),
    (1, "CP-1234-B", "Nordwind Supply", "Regional warehousing and inventory consolidation."),
    (
        1,
        "CP-7718",
        "Aurora Logistics",
        "A distribution partner for ports and intermodal terminals.",
    ),
    (1, "CP-6020", "Harbor & Pine", "Ocean freight forwarding for specialty manufacturers."),
    (2, "CP-2048", "Quarterly Freight", "Finance account for budget and accrual reviews."),
    (2, "CP-5805", "Seabrook Partners", "Billing contact for the coastal shipping portfolio."),
)
CONTRACTS = (
    (1, "CO-4821", "Nordwind Freight Agreement"),
    (1, "CO-4822", "Aurora Distribution Agreement"),
    (2, "CO-0914", "Quarterly Freight Reconciliation"),
)
ARTICLES = (
    (
        1,
        "Nordwind Handling Guide",
        "Instructions for loading, monitoring, and documenting cold-chain shipments.",
    ),
    (1, "Port Operations Handbook", "Arrival and dispatch procedures for incoming ocean freight."),
    (2, "Quarterly Forecast", "Confidential finance guidance for forecast and budget revisions."),
)


class Command(BaseCommand):
    help = "Seed the local command palette with synthetic search records."

    def handle(self, *args, **options):
        with transaction.atomic():
            countries = [Country.objects.get_or_create(name=name)[0] for name in COUNTRIES]
            for owner, identifier, name, description in CUSTOMERS:
                Customer.objects.update_or_create(
                    business_id=identifier,
                    defaults={
                        "owner": owner,
                        "name": name,
                        "description": description,
                        "country": countries[0],
                    },
                )
            for owner, identifier, title in CONTRACTS:
                Contract.objects.update_or_create(
                    number=identifier, defaults={"owner": owner, "title": title}
                )
            for owner, name, body in ARTICLES:
                Article.objects.update_or_create(name=name, defaults={"owner": owner, "body": body})
            Permission.objects.get_or_create(
                customer=Customer.objects.get(business_id="CP-1234"), principal=2
            )
        rows = settings.DEMO_GENERATED_ROWS
        self.stdout.write(f"Generating {rows:,} searchable records…")
        seed_generated_records(rows, [country.pk for country in countries])
        while True:
            batch = process_batch(batch_size=500, content_types={"catalog.article"})
            if batch.failed:
                raise CommandError("A demo article failed to index.")
            if not batch.processed:
                break
        with connection.cursor() as cursor:
            cursor.execute(
                "VACUUM (ANALYZE) catalog_customer, catalog_contract, catalog_article, "
                "catalog_permission, pgsnoop_searchdocument, pgsnoop_searchkeyword, "
                "pgsnoop_outboxevent"
            )
        self.stdout.write(
            "Indexed generated records and the Operations, Finance, and Guest examples."
        )
