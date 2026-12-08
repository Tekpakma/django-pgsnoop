"""Load a disposable PostgreSQL database and benchmark the public search entry point."""

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")


def require_empty_catalog():
    from pgsnoop.models import SearchDocument
    from tests.catalog.models import Contract, Customer

    if Customer.objects.exists() or Contract.objects.exists() or SearchDocument.objects.exists():
        raise SystemExit("Use an empty, migrated benchmark database. Existing data was preserved.")


def workload(rows):
    from django.db import connection

    from tests.catalog.models import Customer, Permission

    require_empty_catalog()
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
                SELECT md5('pgsnoop-benchmark-contract-' || n::text)::uuid,
                    n %% 32, 'Contract ' || n || ' intermodal freight',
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


def explain_search(run):
    from django.db import connection

    stages = []

    def capture(execute, sql, params, many, context):
        if 'FROM "pgsnoop_searchdocument"' in sql:
            stages.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        run()
    plans = []
    with connection.cursor() as cursor:
        for sql, params in stages:
            if sql.startswith("SELECT set_config("):
                settings_sql, _, query_sql = sql.partition("; ")
                prefix = settings_sql + "; "
            else:
                prefix, query_sql = "", sql
            cursor.execute(f"{prefix}EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {query_sql}", params)
            while cursor.nextset():
                pass
            plan = cursor.fetchone()[0]
            plans.extend(json.loads(plan) if isinstance(plan, str) else plan)
    return plans


def enable_database_work():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('pg_stat_statements.track', true)")
        if cursor.fetchone()[0] in (None, "none"):
            raise RuntimeError("Enable pg_stat_statements on the disposable benchmark server.")
        cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")


def database_work_snapshot():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT coalesce(sum(calls), 0)::bigint AS statement_calls,
                   coalesce(sum(total_exec_time), 0) AS statement_execution_ms,
                   coalesce(sum(shared_blks_hit), 0)::bigint AS shared_blocks_hit,
                   coalesce(sum(shared_blks_read), 0)::bigint AS shared_blocks_read,
                   coalesce(sum(temp_blks_written), 0)::bigint AS temp_blocks_written,
                   coalesce(sum(wal_bytes), 0)::bigint AS wal_bytes
            FROM pg_stat_statements
            WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND toplevel AND strpos(query, 'FROM pg_stat_statements') = 0
        """)
        return dict(zip((column.name for column in cursor.description), cursor.fetchone()))


def database_work_delta(before, after, completed):
    totals = {name: after[name] - value for name, value in before.items()}
    if any(value < 0 for value in totals.values()):
        raise RuntimeError("PostgreSQL statement counters changed during the workload.")
    return {
        "totals": totals,
        "per_completed_search": {
            name: round(value / completed, 3) if completed else None
            for name, value in totals.items()
        },
    }


def benchmark(repeats, plan_dir, timeout_ms=100):
    from unittest.mock import patch

    from django.db.models import Exists, OuterRef, Q

    from pgsnoop import SearchContext, SearchOptions, Tier, search
    from tests.catalog.models import Contract, Customer, Permission

    context = SearchContext(attributes={"principal": 7})
    opts = SearchOptions(timeout_ms=timeout_ms, jit=False)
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

    # The same customer policy as a correlated EXISTS and as an annotation. Annotated
    # policies are checked through a derived table when the annotation can change rows.
    def shared(principal):
        return Exists(Permission.objects.filter(customer=OuterRef("pk"), principal=principal))

    policies = {
        "exists_policy": lambda queryset, context: queryset.filter(
            Q(owner=context.attributes["principal"]) | shared(context.attributes["principal"])
        ),
        "annotated_policy": lambda queryset, context: queryset.annotate(
            shared=shared(context.attributes["principal"])
        ).filter(Q(owner=context.attributes["principal"]) | Q(shared=True)),
    }
    policy_cases = {name: cases[name] for name in ("identifier", "full_text", "broad", "miss")}
    for repeat in range(repeats + 1):
        for policy, scope in policies.items():
            with patch.object(search.indexes[Customer], "scope_queryset", side_effect=scope):
                for name, args in policy_cases.items():
                    start = perf_counter()
                    perform(*args)
                    if repeat:
                        durations[f"{name}/{policy}"].append((perf_counter() - start) * 1000)
    for name, samples in durations.items():
        p95 = quantiles(samples, n=100, method="inclusive")[94]
        print(f"{name:34s} p50={median(samples):7.2f} ms  p95={p95:7.2f} ms")

    if plan_dir is None:
        return
    plan_dir.mkdir(parents=True, exist_ok=True)
    for name, args in cases.items():
        plans = explain_search(lambda: perform(*args))
        (plan_dir / f"{name}.json").write_text(json.dumps(plans, indent=2) + "\n")


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=120_000)
    parser.add_argument("--repeats", type=int, default=50)
    parser.add_argument("--reuse", action="store_true")
    parser.add_argument("--plans", type=Path)
    parser.add_argument("--timeout-ms", type=int, default=100)
    parser.add_argument(
        "--statement-cache-size",
        type=int,
        default=512,
        help="PGSNOOP_STATEMENT_CACHE_SIZE; 0 compiles every statement.",
    )
    args = parser.parse_args()
    if args.rows < 10_000 or args.repeats < 2:
        parser.error("Use at least 10,000 rows and two repetitions.")
    django.setup()
    from django.conf import settings

    settings.PGSNOOP_STATEMENT_CACHE_SIZE = args.statement_cache_size
    settings.PGSNOOP_STATEMENT_CACHE_VERIFY = False
    if not args.reuse:
        workload(args.rows)
    benchmark(args.repeats, args.plans, args.timeout_ms)


if __name__ == "__main__":
    main()
