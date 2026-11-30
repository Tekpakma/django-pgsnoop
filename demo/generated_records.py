"""Repeatable bulk data for the local search playground."""

from django.db import connection, transaction

BATCH_SIZE = 5_000
GENERATED_PK_OFFSET = 1_000_000

SEEDS = """
    SELECT n,
           CASE
               WHEN mod(n, 25) < 18 THEN 1
               WHEN mod(n, 25) < 24 THEN 2
               ELSE 3
           END AS owner,
           (ARRAY['Meridian', 'Atlas', 'Cedar', 'Harbor', 'Kestrel', 'Evergreen',
                  'Redwood', 'Pioneer', 'Summit', 'Silverline', 'Beacon', 'Tern',
                  'Bluewater', 'Juniper', 'Compass', 'Oakbridge'])[1 + mod(n, 16)] AS name,
           (ARRAY['Rail Logistics', 'Ocean Freight', 'Industrial Supply', 'Intermodal Services',
                  'Packaging', 'Marine Engineering', 'Port Services', 'Distribution',
                  'Commercial Vehicles', 'Cold Storage', 'Customs Brokerage',
                  'Export Finance'])[1 + mod(n / 16, 12)] AS service,
           (ARRAY['Oslo', 'Rotterdam', 'Hamburg', 'Vancouver', 'Singapore', 'Dublin',
                  'Gothenburg', 'Helsinki'])[1 + mod(n / 192, 8)] AS hub,
           (ARRAY['Intermodal freight and rail scheduling', 'Cold-chain routing for perishables',
                  'Customs clearance and border documentation', 'Warehouse inventory and packing',
                  'Port operations and vessel maintenance', 'Freight insurance and claims handling',
                  'Sustainable packaging and reuse', 'Ocean shipping and container allocation',
                  'Regional distribution and road transport', 'Air cargo and expedited delivery',
                  'Billing, invoicing and payment processing',
                  'Equipment servicing and parts procurement'])[1 + mod(n / 7, 12)] AS topic
    FROM generate_series(%s::bigint, %s::bigint) AS n
"""

INSERT_CUSTOMERS = f"""
    WITH seeds AS ({SEEDS})
    INSERT INTO catalog_customer (id, owner, name, business_id, alternate_id, description, country_id)
    SELECT {GENERATED_PK_OFFSET} + n, owner,
           name || ' ' || service || ' — ' || hub || ' · Branch ' || (1 + n / 1536),
           'CX-' || n, 'EXT-' || n,
           topic || ' for customers served by the ' || hub || ' office.',
           (%s::bigint[])[1 + mod(n / 192, 8)]
    FROM seeds
    ON CONFLICT (id) DO NOTHING
"""

INSERT_CONTRACTS = f"""
    WITH seeds AS ({SEEDS})
    INSERT INTO catalog_contract (id, owner, title, number)
    SELECT md5('pgsnoop-demo-contract-' || n)::uuid, owner,
           name || ' ' || service || ' Agreement — ' || hub || ' ' || n,
           'CT-' || n
    FROM seeds
    ON CONFLICT (id) DO NOTHING
"""

INSERT_ARTICLES = f"""
    WITH seeds AS ({SEEDS})
    INSERT INTO catalog_article (id, owner, name, body, country_id)
    SELECT {GENERATED_PK_OFFSET} + n, owner, service || ' Handbook — ' || hub || ' ' || n,
           topic || ' in the ' || hub || ' region. Consult the ' || name
               || ' team for schedules, escalation contacts, and operating procedures.',
           (%s::bigint[])[1 + mod(n / 192, 8)]
    FROM seeds
    ON CONFLICT (id) DO NOTHING
"""


def seed_generated_records(total: int, country_ids: list[int]) -> None:
    article_count = total // 100
    contract_count = total * 29 // 100
    customer_count = total - article_count - contract_count
    for statement, count, params in (
        (INSERT_CUSTOMERS, customer_count, [country_ids]),
        (INSERT_CONTRACTS, contract_count, []),
        (INSERT_ARTICLES, article_count, [country_ids]),
    ):
        for start in range(1, count + 1, BATCH_SIZE):
            with transaction.atomic(), connection.cursor() as cursor:
                # The trigger's cached plan for small writes underestimates bulk ID arrays.
                cursor.execute("SET LOCAL plan_cache_mode = force_custom_plan")
                cursor.execute(statement, [start, min(count, start + BATCH_SIZE - 1), *params])
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO catalog_permission (principal, customer_id)
            SELECT 2, id FROM catalog_customer
            WHERE id > %s AND id <= %s AND owner = 1 AND mod(id - %s, 97) = 0
            ON CONFLICT (principal, customer_id) DO NOTHING
            """,
            [GENERATED_PK_OFFSET, GENERATED_PK_OFFSET + customer_count, GENERATED_PK_OFFSET],
        )
