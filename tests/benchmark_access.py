"""Compare compiled policies with stored access keys on an inventory-like workload.

Six models reach a group through paths of up to four foreign keys. Users see the objects of
the groups they are members of; an administrator sees everything. Each case runs the same
search once through indexes without keys, which embed the compiled policies in every tier
statement, and once through the registered indexes, which filter on the stored keys and
verify the final page against the same policies.

    python -m tests.benchmark_access --groups 200 --addresses 50000

Use a disposable database: the script loads it unless --reuse is given.
"""

import argparse
import json
import os
from collections import defaultdict
from statistics import median, quantiles
from time import perf_counter

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")


def load(groups, addresses):
    from django.db import connection

    from pgsnoop.models import SearchDocument
    from pgsnoop.outbox import drain
    from tests.catalog.models import Address

    if Address.objects.exists() or SearchDocument.objects.exists():
        raise SystemExit("Use an empty, migrated benchmark database. Existing data was preserved.")
    cities = ["frankfurt", "hamburg", "munich", "berlin", "cologne", "leipzig", "bremen", "essen"]
    scale = addresses // 50
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO catalog_group (id, name) SELECT n, 'group ' || n "
            "FROM generate_series(1, %s) n",
            [groups],
        )
        cursor.execute(
            "INSERT INTO catalog_stack (id, name, group_id) SELECT n, 'stack ' || n, "
            "1 + n %% %s FROM generate_series(1, %s) n",
            [groups, scale * 2],
        )
        cursor.execute(
            "INSERT INTO catalog_network (id, name, group_id) SELECT n, 'network ' || n || ' ' "
            "|| (%s::text[])[1 + n %% 8], 1 + (n * 7) %% %s FROM generate_series(1, %s) n",
            [cities, groups, scale // 2],
        )
        cursor.execute(
            "INSERT INTO catalog_server (id, name, stack_id) SELECT n, 'srv' || n || ' ' "
            "|| (%s::text[])[1 + n %% 8], 1 + n %% %s FROM generate_series(1, %s) n",
            [cities, scale * 2, scale * 8],
        )
        cursor.execute(
            "INSERT INTO catalog_subnet (id, name, network_id) SELECT n, 'subnet ' || n || ' ' "
            "|| (%s::text[])[1 + n %% 8], 1 + n %% %s FROM generate_series(1, %s) n",
            [cities, scale // 2, scale * 4],
        )
        cursor.execute(
            "INSERT INTO catalog_pool (id, name, subnet_id) SELECT n, 'pool ' || n || ' ' "
            "|| (%s::text[])[1 + n %% 8], 1 + n %% %s FROM generate_series(1, %s) n",
            [cities, scale * 4, scale * 4],
        )
        for start in range(1, addresses + 1, 10_000):
            cursor.execute(
                """
                INSERT INTO catalog_address (id, address, server_id, subnet_id)
                SELECT n, '10.' || (n / 65536) || '.' || (n / 256 %% 256) || '.' || (n %% 256),
                    CASE WHEN n %% 10 <> 1 THEN 1 + n %% %s END,
                    CASE WHEN n %% 10 IN (1, 2) THEN 1 + n %% %s END
                FROM generate_series(%s, %s) n
                """,
                [scale * 8, scale * 4, start, min(start + 9_999, addresses)],
            )
        cursor.execute(
            "INSERT INTO catalog_virtualaddress (id, name, pool_id) "
            "SELECT md5('va' || n)::uuid, 'vip' || n || ' ' || (%s::text[])[1 + n %% 8], "
            "1 + n %% %s FROM generate_series(1, %s) n",
            [cities, scale * 4, addresses // 10],
        )
        for table in ("group", "stack", "network", "server", "subnet", "pool", "address"):
            cursor.execute(
                f"SELECT setval(pg_get_serial_sequence('catalog_{table}', 'id'), "
                f"(SELECT max(id) FROM catalog_{table}))"
            )
    drain(batch_size=1000)
    with connection.cursor() as cursor:
        cursor.execute("VACUUM (ANALYZE)")


def unkeyed_registry():
    """The registered inventory indexes without their access keys."""
    from pgsnoop import SearchRegistry, search
    from tests.catalog.models import Address, Network, Pool, Server, Subnet, VirtualAddress

    registry = SearchRegistry()
    for model in (Network, Subnet, Server, Address, Pool, VirtualAddress):
        index = type(search.indexes[model])
        attributes = {name: None for name in index.access_key_fields()}
        registry.register(model)(type(f"Unkeyed{index.__name__}", (index,), attributes))
    return registry


class Recorder:
    """Times statements and keeps them for EXPLAIN."""

    def __init__(self):
        self.database = 0.0
        self.statements = []

    def __call__(self, execute, sql, params, many, context):
        started = perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            self.database += perf_counter() - started
            self.statements.append((sql, params))


def search_statements(statements):
    """The search statements, without settings, savepoints and transaction control."""
    return [
        (sql, params)
        for sql, params in statements
        if "; " in sql
        or (
            sql.lstrip().startswith(("SELECT", "WITH"))
            and not sql.startswith(("SELECT set_config(", "SELECT current_setting("))
        )
    ]


def planning_ms(statements):
    """Planning time of each search statement as a custom plan, without running it."""
    from django.db import connection

    times = []
    with connection.cursor() as cursor:
        for sql, params in search_statements(statements):
            if sql.startswith("SELECT set_config("):
                settings_sql, _, query_sql = sql.partition("; ")
                prefix = settings_sql + "; "
            else:
                prefix, query_sql = "", sql
            cursor.execute(f"{prefix}EXPLAIN (SUMMARY, FORMAT JSON) {query_sql}", params)
            while cursor.nextset():
                pass
            plan = cursor.fetchone()[0]
            plan = json.loads(plan) if isinstance(plan, str) else plan
            times.append(plan[0]["Planning Time"])
    return times


def prepared_plans():
    """Generic and custom plans of this session's prepared statements so far."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT coalesce(sum(generic_plans), 0), coalesce(sum(custom_plans), 0) "
            "FROM pg_prepared_statements"
        )
        return cursor.fetchone()


def benchmark(repeats, members):
    from django.db import connection

    from pgsnoop import SearchContext, SearchOptions, search
    from tests.catalog.models import Address, Network, Pool, Server, Subnet, VirtualAddress

    models = [Network, Subnet, Server, Address, Pool, VirtualAddress]
    groups = list(range(1, members + 1))
    member = SearchContext(attributes={"groups": groups})
    admin = SearchContext(attributes={"groups": None})
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pgsnoop_searchdocument")
        documents = cursor.fetchone()[0]
    print(f"{documents} documents, member of {members} groups, {repeats} repetitions")
    cases = {
        "identifier": "10.0.0.198",
        "identifier_prefix": "10.0.3",
        "full_text": "frankfurt",
        "two_words": "srv12 hamburg",
        "fuzzy": "frankfrut",
        "miss": "zzqx quasar",
    }
    registries = {"compiled": unkeyed_registry(), "keys": search}
    options = SearchOptions(timeout_ms=100, jit=False)
    rows = []
    for name, query in cases.items():
        for who, ctx in (("member", member), ("admin", admin)):
            results = {}
            for path, registry in registries.items():
                samples = defaultdict(list)
                plans_before = prepared_plans()
                for repeat in range(repeats + 1):
                    recorder = Recorder()
                    started = perf_counter()
                    with connection.execute_wrapper(recorder):
                        response = registry.search_response(
                            query=query, context=ctx, models=models, options=options
                        )
                    total = perf_counter() - started
                    if not repeat:
                        continue  # warm-up
                    samples["total"].append(total * 1000)
                    samples["python"].append((total - recorder.database) * 1000)
                    samples["incomplete"].append(not response.complete)
                generic, custom = (
                    after - before
                    for after, before in zip(prepared_plans(), plans_before, strict=True)
                )
                plans = planning_ms(recorder.statements)
                results[path] = (
                    [(r.model, r.object_id) for r in response.results]
                    if response.complete
                    else None
                )
                rows.append(
                    {
                        "case": name,
                        "context": who,
                        "path": path,
                        "results": len(response.results),
                        "statements": len(search_statements(recorder.statements)),
                        "executes": len(recorder.statements),
                        "generic_plans": f"{generic}/{generic + custom}",
                        "planning_ms_per_statement": round(median(plans), 2),
                        "planning_ms_total": round(sum(plans), 2),
                        "python_ms_p50": round(median(samples["python"]), 2),
                        "total_ms_p50": round(median(samples["total"]), 2),
                        "total_ms_p95": round(
                            quantiles(samples["total"], n=20, method="inclusive")[18], 2
                        ),
                        "incomplete": sum(samples["incomplete"]),
                    }
                )
            if None not in results.values() and results["compiled"] != results["keys"]:
                raise RuntimeError(f"{name}/{who}: the paths returned different results.")
    header = (
        "case", "context", "path", "results", "statements", "executes", "generic_plans",
        "planning_ms_per_statement", "planning_ms_total", "python_ms_p50", "total_ms_p50",
        "total_ms_p95", "incomplete",
    )  # fmt: skip
    print("| " + " | ".join(header) + " |")
    print("|" + "---|" * len(header))
    for row in rows:
        print("| " + " | ".join(str(row[column]) for column in header) + " |")
    compile_policies(models, member)


def compile_policies(models, ctx, repeats=200):
    """Python time to build the authorization predicate once per search."""
    from pgsnoop import search
    from pgsnoop.authorization import (
        authorized_documents,
        compiled_filter,
        resolve_access,
        resolve_scopes,
    )
    from pgsnoop.models import SearchDocument

    sources = {model: search.indexes[model].source_queryset(model, "default") for model in models}
    access = resolve_access(search, sources, ctx, "default")
    policies = resolve_scopes(search, sources, ctx, "default")
    scopes = {model: (search.indexes[model], policy) for model, policy in policies.items()}
    documents = SearchDocument.objects.all()
    for path, keys in (("compiled", None), ("keys", access)):
        started = perf_counter()
        for _ in range(repeats):
            compiled_filter(authorized_documents(documents, scopes, {}, keys))
        elapsed = (perf_counter() - started) / repeats * 1000
        print(f"Compiling the predicate of {len(models)} models ({path}): {elapsed:.2f} ms")


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--groups", type=int, default=200)
    parser.add_argument("--addresses", type=int, default=50_000)
    parser.add_argument("--members", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--reuse", action="store_true")
    parser.add_argument(
        "--random-page-cost", type=float, help="Set random_page_cost for the searches."
    )
    parser.add_argument(
        "--server-side-binding",
        action="store_true",
        help="Bind parameters on the server; psycopg then prepares repeated statements.",
    )
    parser.add_argument(
        "--prepare-threshold",
        type=int,
        help="psycopg's prepare_threshold with --server-side-binding; -1 never prepares.",
    )
    parser.add_argument(
        "--statement-cache-size",
        type=int,
        default=512,
        help="PGSNOOP_STATEMENT_CACHE_SIZE; 0 compiles every statement.",
    )
    args = parser.parse_args()
    if args.addresses < 1000 or args.repeats < 2:
        parser.error("Use at least 1,000 addresses and two repetitions.")
    django.setup()
    from django.conf import settings

    settings.PGSNOOP_STATEMENT_CACHE_SIZE = args.statement_cache_size
    settings.PGSNOOP_STATEMENT_CACHE_VERIFY = False
    if args.server_side_binding:
        options = settings.DATABASES["default"].setdefault("OPTIONS", {})
        options["server_side_binding"] = True
        if args.prepare_threshold is not None:
            threshold = None if args.prepare_threshold < 0 else args.prepare_threshold
            options["prepare_threshold"] = threshold
    if not args.reuse:
        load(args.groups, args.addresses)
    if args.random_page_cost is not None:
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('random_page_cost', %s, false)", [str(args.random_page_cost)]
            )
    benchmark(args.repeats, args.members)


if __name__ == "__main__":
    main()
