"""Load a disposable PostgreSQL database and benchmark the public search entry point."""

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")


def workload(rows):
    from django.db import connection

    from pgsnoop.models import SearchDocument
    from tests.catalog.models import Contract, Customer, Permission

    if Customer.objects.exists() or Contract.objects.exists() or SearchDocument.objects.exists():
        raise SystemExit("Use an empty, migrated benchmark database. Existing data was preserved.")
    with connection.cursor() as cursor:
        for start in range(1, rows // 2 + 1, 5000):
            end = min(start + 4999, rows // 2)
            cursor.execute(
                """
                INSERT INTO catalog_customer (owner, name, business_id, alternate_id, description)
                SELECT (n %% 32), 'Company ' || n || ' ' ||
                    CASE WHEN n %% 10 = 0 THEN 'Specialty engineering' ELSE 'Regional distribution' END,
                    'CP-' || lpad(n::text, 7, '0'), '',
                    'North European industrial freight, transport and warehouse operations'
                FROM generate_series(%s, %s) AS n
            """,
                [start, end],
            )
            cursor.execute(
                """
                INSERT INTO catalog_contract (id, owner, title, number)
                SELECT gen_random_uuid(), n %% 32, 'Contract ' || n || ' intermodal freight',
                    'CO-' || lpad(n::text, 7, '0')
                FROM generate_series(%s, %s) AS n
            """,
                [start, end],
            )
    Customer.objects.create(
        owner=7,
        name="Nordwind Engineering",
        business_id="CP-REFERENCE",
        description="Expedited biopharmaceutical handling",
    )
    Customer.objects.create(owner=7, name="Supply partner", business_id="CP-SECONDARY")
    Customer.objects.create(owner=30, name="Restricted private company", business_id="CP-REFERENCE")
    foreign_customers = (
        Customer.objects.filter(owner=30).values_list("pk", flat=True).order_by("pk")
    )
    Permission.objects.bulk_create(
        [Permission(principal=7, customer_id=pk) for pk in foreign_customers[:1000]]
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "VACUUM (ANALYZE) catalog_customer, catalog_contract, catalog_permission, "
            "pgsnoop_searchdocument, pgsnoop_searchkeyword, pgsnoop_outboxevent"
        )


def benchmark(repeats, plan_dir):
    from django.db import connection

    from pgsnoop import SearchContext, SearchOptions, Tier, search
    from tests.catalog.models import Contract, Customer

    context = SearchContext(attributes={"principal": 7})
    opts = SearchOptions(timeout_ms=100, jit=False)
    cases = {
        "identifier": ("CP-REFERENCE", 1, Tier.IDENTIFIER),
        "identifier_prefix": ("CP-00003", 5, Tier.IDENTIFIER_PREFIX),
        "wide_id_prefix": ("CP", 20, Tier.IDENTIFIER_PREFIX),
        "title_prefix": ("nordwind eng", 1, Tier.TITLE_PREFIX),
        "full_text": ("biopharmaceutical handling", 1, Tier.FULL_TEXT),
        "fuzzy": ("nordwnd", 1, Tier.FUZZY),
        "broad": ("regional distribution", 20, Tier.FULL_TEXT),
        "miss": ("Orthogonal Quasar", 20, None),
    }
    durations = defaultdict(list)

    def perform(query, limit, expected):
        hits = search.search(
            query=query,
            context=context,
            models=[Customer, Contract],
            limit=limit,
            options=opts,
        )
        observed = hits[0].tier if hits else None
        if observed != expected or len(hits) != (limit if expected is not None else 0):
            raise RuntimeError(
                f"{query!r}: expected {expected} and {limit}, got {observed} and {len(hits)}."
            )

    for query, limit, expected in cases.values():
        perform(query, limit, expected)
    for _ in range(repeats):
        for name, args in cases.items():
            start = perf_counter()
            perform(*args)
            durations[name].append((perf_counter() - start) * 1000)
    for name, samples in durations.items():
        p95 = quantiles(samples, n=100, method="inclusive")[94]
        print(f"{name:18s} p50={median(samples):7.2f} ms  p95={p95:7.2f} ms")

    if plan_dir is None:
        return
    plan_dir.mkdir(parents=True, exist_ok=True)
    for name, args in cases.items():
        stages = []

        def capture(execute, sql, params, many, context):
            if 'FROM "pgsnoop_searchdocument"' in sql:
                stages.append((sql, params))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(capture):
            perform(*args)
        plans = []
        with connection.cursor() as cursor:
            cursor.execute("SET jit TO off")
            try:
                for sql, params in stages:
                    cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
                    plan = cursor.fetchone()[0]
                    plans.extend(json.loads(plan) if isinstance(plan, str) else plan)
            finally:
                cursor.execute("RESET jit")
        (plan_dir / f"{name}.json").write_text(json.dumps(plans, indent=2) + "\n")


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=120_000)
    parser.add_argument("--repeats", type=int, default=50)
    parser.add_argument("--reuse", action="store_true")
    parser.add_argument("--plans", type=Path)
    args = parser.parse_args()
    if args.rows < 10_000 or args.repeats < 2:
        parser.error("Use at least 10,000 rows and two repetitions.")
    django.setup()
    if not args.reuse:
        workload(args.rows)
    benchmark(args.repeats, args.plans)


if __name__ == "__main__":
    main()
