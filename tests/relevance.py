"""Compare PostgreSQL text configurations against labeled queries and concurrent reads."""

import argparse
import json
import os
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from math import log2
from pathlib import Path
from random import Random
from statistics import fmean, quantiles
from threading import Barrier
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db import connection, transaction
from django.db.models import F, Q

from pgsnoop import SearchContext, SearchOptions, Tier, search

from .benchmark import explain_search, require_empty_catalog, workload
from .relevance_cases import (
    CASES,
    CMDK_CASES,
    CMDK_CONTRACTS,
    CMDK_CUSTOMERS,
    CMDK_LOAD_ONLY,
    CONTRACTS,
    CUSTOMERS,
    LOAD_ONLY,
    RESTRICTED_CUSTOMER,
    SHARED_CUSTOMER,
    Case,
)

LIMIT = 10
REFERENCE_OPTIONS = SearchOptions(timeout_ms=3000, jit=False, fuzzy_supplement_timeout_ms=None)


def configure_english_index(models):
    from pgsnoop.indexing import definition
    from pgsnoop.trigger_sql import sync_function

    require_empty_catalog()
    with transaction.atomic(), connection.cursor() as cursor:
        for model in models:
            sql = sync_function(definition(model, search.indexes[model]), connection)
            english_sql = sql.replace("'pg_catalog.simple'", "'pg_catalog.english'")
            if english_sql == sql:
                raise RuntimeError(f"No text vector configuration found for {model._meta.label}.")
            cursor.execute(english_sql)


def strategies_for(configuration):
    from pgsnoop.strategies import DEFAULT_STRATEGIES, FullTextMatch, Match

    if configuration == "simple":
        return DEFAULT_STRATEGIES

    class EnglishFullText(FullTextMatch):
        def match(self, query, documents, *, limit):
            tsquery = SearchQuery(query.text, config="pg_catalog.english", search_type="plain")
            return Match(
                Q(vector=tsquery), SearchRank(F("vector"), tsquery, weights=list(self.weights))
            )

    return tuple(
        EnglishFullText() if isinstance(strategy, FullTextMatch) else strategy
        for strategy in DEFAULT_STRATEGIES
    )


def seed_judged_records(*, cmdk=False):
    from .catalog.models import Contract, Customer, Permission

    labels = {}
    with transaction.atomic():
        for owner, records in (
            (7, CUSTOMERS),
            (19, (SHARED_CUSTOMER,)),
            (30, (RESTRICTED_CUSTOMER,)),
        ):
            for code, name, description in records:
                customer = Customer.objects.create(
                    owner=owner, name=name, business_id=code, description=description
                )
                labels[(Customer._meta.label_lower, str(customer.pk))] = code
                if code == SHARED_CUSTOMER[0]:
                    Permission.objects.create(principal=7, customer=customer)
        if cmdk:
            for owner, code, name, alias in CMDK_CUSTOMERS:
                customer = Customer.objects.create(
                    owner=owner, name=name, business_id=code, alternate_id=alias
                )
                labels[(Customer._meta.label_lower, str(customer.pk))] = code
        contracts = [(7, code, title) for code, title in CONTRACTS]
        if cmdk:
            contracts.extend(CMDK_CONTRACTS)
        for owner, code, title in contracts:
            contract = Contract.objects.create(
                pk=uuid5(NAMESPACE_URL, f"pgsnoop-relevance/{code}"),
                owner=owner,
                title=title,
                number=code,
            )
            labels[(Contract._meta.label_lower, str(contract.pk))] = code
    with connection.cursor() as cursor:
        cursor.execute("VACUUM (ANALYZE) pgsnoop_searchdocument, pgsnoop_searchkeyword")
        cursor.execute("ANALYZE catalog_customer, catalog_contract, catalog_permission")
    return labels


def authorized_keys(models, principals):
    visibility = {}
    for principal in principals:
        context = SearchContext(attributes={"principal": principal})
        visibility[principal] = {
            (model._meta.label_lower, str(pk))
            for model in models
            for pk in search.indexes[model]
            .scope_queryset(model._base_manager.all(), context)
            .values_list("pk", flat=True)
        }
    return visibility


def measure_search(run, case, options, allowed):
    cancelled = False

    def observe(execute, sql, params, many, context):
        nonlocal cancelled
        try:
            return execute(sql, params, many, context)
        except Exception as error:
            sqlstate = getattr(error, "sqlstate", None) or getattr(
                error.__cause__, "sqlstate", None
            )
            if sqlstate == "57014":
                cancelled = True
            raise

    with connection.execute_wrapper(observe):
        start = perf_counter()
        response = run(case, options)
        elapsed_ms = (perf_counter() - start) * 1000
    hits = response.results
    keys = tuple((hit.model._meta.label_lower, hit.object_id) for hit in hits)
    if not allowed[case.principal].issuperset(keys):
        raise RuntimeError(
            f"Unauthorized search result for {case.query!r}, principal {case.principal}."
        )
    return keys, hits, elapsed_ms, cancelled, response.complete


def quality(expected, returned):
    grades = {code: 2 if rank == 0 else 1 for rank, code in enumerate(expected)}
    relevant = [rank for rank, code in enumerate(returned, 1) if code in grades]
    dcg = sum(
        (2 ** grades.get(code, 0) - 1) / log2(rank + 1) for rank, code in enumerate(returned, 1)
    )
    ideal = sum((2**grade - 1) / log2(rank + 1) for rank, grade in enumerate(grades.values(), 1))
    return {
        "ndcg": dcg / ideal,
        "mrr": 1 / relevant[0] if relevant else 0.0,
        "recall": len(set(expected).intersection(returned)) / len(expected),
        "top_three": bool(relevant and relevant[0] <= 3),
    }


def judge(run, allowed, labels, cases, load_only):
    reference, results, failures = {}, [], []
    for case in (*cases, *load_only):
        keys, hits, _, cancelled, complete = measure_search(run, case, REFERENCE_OPTIONS, allowed)
        if cancelled or not complete:
            raise RuntimeError(f"Reference search timed out for {case.query!r}.")
        reference[case] = keys
        if case in load_only:
            continue
        returned = [labels.get(key, "/".join(key)) for key in keys]
        if case.category == "exact_id" and (
            returned[:1] != [case.expected[0]] or hits[0].tier != Tier.IDENTIFIER
        ):
            failures.append(f"Exact identifier {case.query!r} did not rank first.")
        scores = quality(case.expected, returned) if case.expected else None
        if case in CMDK_CASES:
            if case.category == "duplicate_title" and returned[:1] != [case.expected[0]]:
                failures.append(f"Preferred source did not rank first for {case.query!r}.")
            if (scores is not None and not scores["top_three"]) or (scores is None and returned):
                failures.append(
                    f"Command palette judgment failed for {case.query!r}, principal {case.principal}."
                )
        results.append(
            {
                "query": case.query,
                "category": case.category,
                "principal": case.principal,
                "expected": case.expected,
                "returned": returned,
                "scores": scores,
            }
        )
    judged = [result["scores"] for result in results if result["scores"] is not None]
    summary = {metric: fmean(result[metric] for result in judged) for metric in judged[0]}
    summary["positive_cases"] = len(judged)
    summary["negative_cases"] = len(results) - len(judged)
    summary["false_positive_cases"] = sum(
        not result["expected"] and bool(result["returned"]) for result in results
    )
    categories = defaultdict(list)
    for result in results:
        if result["scores"] is not None:
            categories[result["category"]].append(result["scores"]["top_three"])
    summary["top_three_by_category"] = {
        name: {"hits": sum(hits), "judged": len(hits)} for name, hits in sorted(categories.items())
    }
    summary["failures"] = failures
    return reference, summary, results


@dataclass(frozen=True, slots=True)
class Sample:
    case: Case
    elapsed_ms: float
    sql_cancelled: bool
    differs: bool
    complete: bool
    top_three: bool | None


def latency_summary(samples):
    percentiles = quantiles([sample.elapsed_ms for sample in samples], n=100, method="inclusive")
    ranked = [sample.top_three for sample in samples if sample.top_three is not None]
    return {
        "requests": len(samples),
        "p50_ms": percentiles[49],
        "p95_ms": percentiles[94],
        "p99_ms": percentiles[98],
        "sql_cancellations": sum(sample.sql_cancelled for sample in samples),
        "incomplete": sum(not sample.complete for sample in samples),
        "different_results": sum(sample.differs for sample in samples),
        "top_three": sum(ranked),
        "labeled_requests": len(ranked),
    }


def load_test(run, allowed, reference, labels, options, *, clients, repeats):
    start = Barrier(clients, timeout=30)

    def worker(number):
        rng = Random(5400 + number)
        cases = list(reference)
        try:
            connection.ensure_connection()
            start.wait()
            samples = []
            for _ in range(repeats):
                rng.shuffle(cases)
                for case in cases:
                    keys, _, elapsed_ms, cancelled, complete = measure_search(
                        run, case, options, allowed
                    )
                    top_three = None
                    if case.expected:
                        top_three = any(labels.get(key) in case.expected for key in keys[:3])
                    samples.append(
                        Sample(
                            case,
                            elapsed_ms,
                            cancelled,
                            keys != reference[case],
                            complete,
                            top_three,
                        )
                    )
            return samples
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=clients) as workers:
        samples = [sample for batch in workers.map(worker, range(clients)) for sample in batch]
    categories = defaultdict(list)
    for sample in samples:
        categories[sample.case.category].append(sample)
    return {
        "clients": clients,
        "overall": latency_summary(samples),
        "cancelled_queries": dict(
            Counter(sample.case.query for sample in samples if sample.sql_cancelled)
        ),
        "by_category": {name: latency_summary(batch) for name, batch in sorted(categories.items())},
    }


def benchmark(args):
    from demo.search_strategies import palette_strategies
    from pgsnoop.models import SearchDocument

    from .catalog.models import Contract, Customer

    models = (Customer, Contract)
    if args.configuration == "english":
        configure_english_index(models)
    workload(args.rows)
    labels = seed_judged_records(cmdk=args.cmdk)
    strategies = strategies_for(args.configuration)
    cases = (*CASES, *CMDK_CASES) if args.cmdk else CASES
    load_only = (*LOAD_ONLY, *CMDK_LOAD_ONLY) if args.cmdk else LOAD_ONLY
    case_strategies = {
        case: palette_strategies(case.query, strategies) if args.cmdk else strategies
        for case in (*cases, *load_only)
    }

    def run(case, options):
        return search.search_response(
            query=case.query,
            context=SearchContext(attributes={"principal": case.principal}),
            models=models,
            limit=LIMIT,
            options=options,
            strategies=case_strategies[case],
        )

    allowed = authorized_keys(models, {case.principal for case in (*cases, *load_only)})
    reference, summary, judgments = judge(run, allowed, labels, cases, load_only)
    print(
        f"{args.configuration}: nDCG@{LIMIT}={summary['ndcg']:.3f}, "
        f"MRR@{LIMIT}={summary['mrr']:.3f}, Recall@{LIMIT}={summary['recall']:.3f}, "
        f"false positives={summary['false_positive_cases']}/{summary['negative_cases']}",
        flush=True,
    )
    options = SearchOptions(
        timeout_ms=args.timeout_ms,
        jit=False,
        fuzzy_supplement_timeout_ms=args.fuzzy_supplement_timeout_ms or None,
    )
    load = []
    for clients in args.clients:
        result = load_test(
            run, allowed, reference, labels, options, clients=clients, repeats=args.repeats
        )
        load.append(result)
        overall = result["overall"]
        print(
            f"{clients} client(s): {overall['requests']} searches, "
            f"p95={overall['p95_ms']:.2f} ms, p99={overall['p99_ms']:.2f} ms, "
            f"incomplete={overall['incomplete']}, SQL cancellations={overall['sql_cancellations']}, "
            f"different results={overall['different_results']}",
            flush=True,
        )
    cancelled_queries = {query for phase in load for query in phase["cancelled_queries"]}
    plan_cases = (*load_only, *(case for case in cases if case.query in cancelled_queries))
    return {
        "configuration": args.configuration,
        "cmdk": args.cmdk,
        "postgres_version": connection.pg_version,
        "documents": SearchDocument.objects.count(),
        "visible_documents_by_principal": {
            principal: len(keys) for principal, keys in allowed.items()
        },
        "limit": LIMIT,
        "timeout_ms": args.timeout_ms,
        "fuzzy_supplement_timeout_ms": options.fuzzy_supplement_timeout_ms,
        "quality": summary,
        "judgments": judgments,
        "load": load,
        "plans": {
            f"{case.query} (principal {case.principal})": explain_search(
                lambda: run(case, REFERENCE_OPTIONS)
            )
            for case in plan_cases
        },
    }


def main():
    import django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configuration", choices=("simple", "english"), required=True)
    parser.add_argument(
        "--cmdk", action="store_true", help="Use and grade the command palette strategies."
    )
    parser.add_argument("--rows", type=int, default=120_000)
    parser.add_argument("--clients", type=int, nargs="+", default=(1, 8))
    parser.add_argument("--repeats", type=int, default=3, help="Workload repetitions per client.")
    parser.add_argument("--timeout-ms", type=int, default=100)
    parser.add_argument(
        "--fuzzy-supplement-timeout-ms",
        type=int,
        default=SearchOptions().fuzzy_supplement_timeout_ms,
        help="Budget for fuzzy matches after a stronger model hit. Use 0 to disable the cap.",
    )
    parser.add_argument(
        "--output", type=Path, help="Write judgments, latency breakdowns and plans as JSON."
    )
    args = parser.parse_args()
    if args.cmdk and args.configuration != "simple":
        parser.error("The command palette uses PostgreSQL's simple text configuration.")
    if args.rows < 10_000 or args.repeats < 2:
        parser.error("Use at least 10,000 rows and two repetitions.")
    if any(clients < 1 for clients in args.clients) or args.timeout_ms < 1:
        parser.error("Client counts and timeout must be positive.")
    if args.fuzzy_supplement_timeout_ms < 0:
        parser.error("The supplemental fuzzy timeout cannot be negative.")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
    django.setup()
    report = benchmark(args)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    if failures := report["quality"]["failures"]:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
