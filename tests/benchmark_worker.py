"""Measure how fast outbox workers render documents, and `pgsnoop_rebuild` with them.

Loads virtual addresses, which reach their group through three foreign keys and store it
as an access key, and articles with a Python renderer, then reports documents per second,
statements and transactions per document for:

- draining the events the inserts queued,
- a fan-out: repointing every network to another group re-renders every address,
- `pgsnoop_rebuild` of both indexes with unchanged and with changed documents.

    python -m tests.benchmark_worker --objects 10000

Use an empty, migrated, disposable database.
"""

import argparse
import os
from io import StringIO
from time import perf_counter

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")


def load(objects):
    from django.db import connection

    from pgsnoop.models import OutboxEvent, SearchDocument
    from tests.catalog.models import Article, VirtualAddress

    if (
        VirtualAddress.objects.exists()
        or Article.objects.exists()
        or SearchDocument.objects.exists()
    ):
        raise SystemExit("Use an empty, migrated benchmark database. Existing data was preserved.")
    groups = max(10, objects // 500)
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO catalog_group (id, name) SELECT n, 'group ' || n "
            "FROM generate_series(1, %s) n",
            [groups],
        )
        cursor.execute(
            "INSERT INTO catalog_network (id, name, group_id) SELECT n, 'network ' || n, "
            "1 + n %% %s FROM generate_series(1, %s) n",
            [groups, groups * 2],
        )
        cursor.execute(
            "INSERT INTO catalog_subnet (id, name, network_id) SELECT n, 'subnet ' || n, "
            "1 + n %% %s FROM generate_series(1, %s) n",
            [groups * 2, groups * 8],
        )
        cursor.execute(
            "INSERT INTO catalog_pool (id, name, subnet_id) SELECT n, 'pool ' || n, "
            "1 + n %% %s FROM generate_series(1, %s) n",
            [groups * 8, groups * 16],
        )
        cursor.execute(
            "INSERT INTO catalog_region (id, name) SELECT n, 'region ' || n "
            "FROM generate_series(1, 8) n",
            [],
        )
        cursor.execute(
            "INSERT INTO catalog_country (id, name, region_id) SELECT n, 'country ' || n, "
            "1 + n %% 8 FROM generate_series(1, 50) n",
            [],
        )
        for table in ("group", "network", "subnet", "pool", "region", "country"):
            cursor.execute(
                f"SELECT setval(pg_get_serial_sequence('catalog_{table}', 'id'), "
                f"(SELECT max(id) FROM catalog_{table}))"
            )
        cursor.execute(
            "INSERT INTO catalog_virtualaddress (id, name, pool_id) "
            "SELECT md5('va' || n)::uuid, 'vip' || n || ' frankfurt', 1 + n %% %s "
            "FROM generate_series(1, %s) n",
            [groups * 16, objects],
        )
        cursor.execute(
            "INSERT INTO catalog_article (owner, name, body, country_id) "
            "SELECT n %% 32, 'Article ' || n || ' on freight', "
            "'Intermodal freight, transport and warehouse operations ' || n, 1 + n %% 50 "
            "FROM generate_series(1, %s) n",
            [objects],
        )
        cursor.execute("VACUUM (ANALYZE)")
    return OutboxEvent.objects.count()


class Counter:
    """Counts statements and transactions on the default connection."""

    def __init__(self):
        self.statements = 0
        self.transactions = 0

    def __call__(self, execute, sql, params, many, context):
        self.statements += 1
        return execute(sql, params, many, context)

    def __enter__(self):
        from django.db import connection

        self._wrapper = connection.execute_wrapper(self)
        self._wrapper.__enter__()
        commit, rollback = connection._commit, connection._rollback

        def counted(method):
            def wrapper(*args, **kwargs):
                self.transactions += 1
                return method(*args, **kwargs)

            return wrapper

        connection._commit, connection._rollback = counted(commit), counted(rollback)
        self._restore = (commit, rollback)
        return self

    def __exit__(self, *exc):
        from django.db import connection

        del connection._commit, connection._rollback
        self._wrapper.__exit__(*exc)


def report(name, documents, elapsed, counter):
    per_document = (lambda value: value / documents) if documents else (lambda value: 0)
    print(
        f"{name:28s} {documents:7d} documents in {elapsed:7.2f} s = "
        f"{documents / elapsed:7.0f}/s; {per_document(counter.statements):5.2f} statements and "
        f"{per_document(counter.transactions):5.2f} transactions per document"
    )


def measure(name, run, documents=None):
    with Counter() as counter:
        started = perf_counter()
        result = run()
        elapsed = perf_counter() - started
    report(name, documents if documents is not None else result.processed, elapsed, counter)
    return result


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--objects", type=int, default=10_000, help="Objects per model.")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    if args.objects < 100:
        parser.error("Use at least 100 objects.")
    django.setup()
    from unittest.mock import patch

    from django.core.management import call_command
    from django.db import connection
    from django.db.models import F

    from pgsnoop import search
    from pgsnoop.models import SearchDocument
    from pgsnoop.outbox import drain
    from tests.catalog.models import Article, Network, VirtualAddress

    queued = load(args.objects)
    print(f"Queued {queued} events; batch size {args.batch_size}.")
    measure("drain after inserts", lambda: drain(batch_size=args.batch_size))
    groups = Network.objects.values("group").distinct().count()
    Network.objects.update(group_id=1 + F("group_id") % groups)
    measure("drain after group change", lambda: drain(batch_size=args.batch_size))
    with connection.cursor() as cursor:
        cursor.execute("VACUUM (ANALYZE)")
    documents = SearchDocument.objects.filter(
        content_type__in=["catalog.virtualaddress", "catalog.article"]
    ).count()

    def rebuild():
        call_command(
            "pgsnoop_rebuild",
            "catalog.VirtualAddress",
            "catalog.Article",
            f"--batch-size={max(args.batch_size, 500)}",
            stdout=StringIO(),
        )

    measure("rebuild, unchanged", rebuild, documents)
    indexes = [type(search.indexes[model]) for model in (VirtualAddress, Article)]
    with (
        patch.object(indexes[0], "schema_version", 2),
        patch.object(indexes[1], "schema_version", 2),
    ):
        measure("rebuild, all changed", rebuild, documents)


if __name__ == "__main__":
    main()
