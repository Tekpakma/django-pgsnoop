"""Exercise the installed search wheel with Wagtail's public Page policy at scale."""

import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from random import Random
from statistics import median, quantiles
from threading import Barrier, Event
from time import perf_counter

from benchmark import (
    database_work_delta,
    database_work_snapshot,
    enable_database_work,
    explain_search,
)
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, connection, transaction
from django.test.runner import DiscoverRunner
from wagtail.models import Page, PageViewRestriction

from pgsnoop import SearchContext, SearchOptions, Tier, search
from pgsnoop.models import SearchDocument
from pgsnoop.strategies import DEFAULT_STRATEGIES, FullTextPrefixMatch

from ...contract import new_page


@dataclass(frozen=True)
class QueryCase:
    category: str
    query: str
    target: str | None = None


@dataclass(frozen=True)
class Sample:
    case: QueryCase
    elapsed_ms: float
    complete: bool
    top_three: bool | None
    uncaught_timeout: bool = False


CASES = (
    QueryCase("identifier", "ops-04821", "ops-04821"),
    QueryCase("identifier", "net-02104", "net-02104"),
    QueryCase("identifier_prefix", "ops-048", "ops-04821"),
    QueryCase("title_prefix", "asset main", "ops-04821"),
    QueryCase("title_prefix", "northbridge net", "net-02104"),
    QueryCase("word_prefix", "vanc", "rail-vancouver"),
    QueryCase("word_prefix", "terminal osl", "rail-oslo"),
    QueryCase("full_text", "preventive servicing", "ops-04821"),
    QueryCase("full_text", "refrigerated cargo", "cold-chain"),
    QueryCase("typo", "northbrdge", "net-02104"),
    QueryCase("typo", "vandouver", "rail-vancouver"),
    QueryCase("broad_text", "intermodal freight"),
    QueryCase("short_prefix", "op"),
    QueryCase("miss", "xyqz unlisted canal"),
    QueryCase("restricted", "vault-77319"),
    QueryCase("draft", "singleuse-draft-7928"),
)

PAGES = (
    ("ops-04821", "Asset Maintenance Handbook", "Preventive servicing schedules"),
    ("net-02104", "Northbridge Network Control", "Network monitoring and failover"),
    ("rail-vancouver", "Rail depot Vancouver", "Depot arrival procedures"),
    ("rail-oslo", "Rail terminal Oslo", "Terminal departure procedures"),
    ("cold-chain", "Cold Chain Handling", "Refrigerated cargo handling"),
)

TOPICS = (
    "Intermodal freight",
    "Intermodal freight",
    "Operations bulletin",
    "Warehouse distribution",
    "Terminal engineering",
    "Shipment documentation",
    "Fleet maintenance",
    "Supplier onboarding",
)

STRATEGIES = (*DEFAULT_STRATEGIES, FullTextPrefixMatch())
OPTIONS = SearchOptions(timeout_ms=100, jit=False)
REFERENCE = SearchOptions(timeout_ms=3000, jit=False, fuzzy_supplement_timeout_ms=None)
LIMIT = 10
MAX_P95_MS = 100
MAX_INCOMPLETE_RATE = 0.01


def seed(rows):
    """Use Wagtail's page API for real editorial pages and bulk-load background pages."""
    public = new_page("Public operations", "benchmark-public")
    internal = new_page("Internal operations", "benchmark-internal")
    # Give the restricted duplicate the earlier PK, so authorization decides the exact hit.
    new_page("Private asset maintenance", "ops-04821", parent=internal)
    targets = {
        slug: str(new_page(title, slug, parent=public, description=description).pk)
        for slug, title, description in PAGES
    }
    vault = new_page("Internal vault", "vault-77319", parent=internal)
    draft = new_page("Editorial preview", "singleuse-draft-7928", parent=public, live=False)
    editor = new_page("Editorial status board", "editorial-status-board", parent=public)
    restriction = PageViewRestriction.objects.create(
        page=internal, restriction_type=PageViewRestriction.LOGIN
    )
    page_type = ContentType.objects.get_for_model(Page)
    for offset in range(0, rows, 1000):
        group = offset // 1000
        count = min(rows - offset, 1000)
        topic = TOPICS[group % len(TOPICS)]
        with transaction.atomic():
            section = new_page(
                f"Library section {group:03d}",
                f"library-section-{group:03d}",
                parent=public,
            )
            if group % 5 == 0:
                PageViewRestriction.objects.create(
                    page=section, restriction_type=PageViewRestriction.LOGIN
                )
            # The disposable tree uses numbered leaf paths under empty sections created by Wagtail.
            Page.objects.bulk_create(
                [
                    Page(
                        title=f"{topic} reference {offset + position:06d}",
                        draft_title=f"{topic} reference {offset + position:06d}",
                        slug=f"kb-{offset + position:06d}",
                        url_path=f"{section.url_path}kb-{offset + position:06d}/",
                        search_description=f"{topic} procedures and background information",
                        path=f"{section.path}{position:0{Page.steplen}d}",
                        depth=section.depth + 1,
                        content_type=page_type,
                        locale_id=section.locale_id,
                        live=(offset + position) % 19 != 0,
                    )
                    for position in range(1, count + 1)
                ]
            )
            Page.objects.filter(pk=section.pk).update(numchild=count)
        # Keep PostgreSQL's estimates current while the initially empty index grows.
        if (group + 1) % 5 == 0:
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE pgsnoop_searchdocument, pgsnoop_searchkeyword")

    with connection.cursor() as cursor:
        cursor.execute(
            "VACUUM (ANALYZE) wagtailcore_page, wagtailcore_pageviewrestriction, "
            "pgsnoop_searchdocument, pgsnoop_searchkeyword"
        )
    return targets, restriction, vault, draft, editor


def find(case, options):
    return search.search_response(
        query=case.query,
        context=SearchContext(),
        models=[Page],
        options=options,
        strategies=STRATEGIES,
        limit=LIMIT,
    )


def validate(response, allowed):
    results = [hit.object_id for hit in response.results]
    if not allowed.issuperset(results):
        raise CommandError("Search returned a page excluded by Wagtail's public policy.")
    return results


def check_revocation(restriction, vault, draft):
    vault_case, draft_case = CASES[-2:]
    references = [(Page, vault.pk), (Page, draft.pk)]
    if find(vault_case, REFERENCE).results or find(draft_case, REFERENCE).results:
        raise CommandError("Restricted or draft Wagtail content was searchable.")
    if search.lookup(references=references, context=SearchContext()):
        raise CommandError("Restricted or draft Wagtail content resolved by reference.")
    restriction.delete()
    hits = find(vault_case, REFERENCE).results
    if not hits or hits[0].object_id != str(vault.pk):
        raise CommandError("Removing the Wagtail restriction did not restore visibility.")
    PageViewRestriction.objects.create(
        page_id=restriction.page_id, restriction_type=PageViewRestriction.LOGIN
    )
    if find(vault_case, REFERENCE).results or search.lookup(
        references=references, context=SearchContext()
    ):
        raise CommandError("Revoking Wagtail access left search results or shortcuts visible.")


def judge(targets, allowed):
    judgments = []
    for case in CASES:
        response = find(case, REFERENCE)
        results = validate(response, allowed)
        if not response.complete:
            raise CommandError(f"Reference ranking timed out for {case.query!r}.")
        target = targets.get(case.target)
        rank = results.index(target) + 1 if target in results else None
        if case.category == "identifier" and (
            rank != 1 or response.results[0].tier != Tier.IDENTIFIER
        ):
            raise CommandError(f"Exact identifier {case.query!r} did not rank first.")
        judgments.append(
            {
                "query": case.query,
                "category": case.category,
                "expected_slug": case.target,
                "expected_rank": rank,
                "returned_titles": [hit.title for hit in response.results],
            }
        )
    labeled = [row for row in judgments if row["expected_slug"]]
    top_three = sum(
        row["expected_rank"] is not None and row["expected_rank"] <= 3 for row in labeled
    )
    return {"top_three": top_three, "labeled_queries": len(labeled), "judgments": judgments}


def summarize(samples):
    durations = [sample.elapsed_ms for sample in samples]
    percentiles = quantiles(durations, n=100, method="inclusive")
    ranked = [sample.top_three for sample in samples if sample.top_three is not None]
    return {
        "requests": len(samples),
        "p50_ms": round(median(durations), 2),
        "p95_ms": round(percentiles[94], 2),
        "p99_ms": round(percentiles[98], 2),
        "incomplete": sum(
            not sample.complete and not sample.uncaught_timeout for sample in samples
        ),
        "uncaught_timeouts": sum(sample.uncaught_timeout for sample in samples),
        "top_three": sum(ranked),
        "labeled_requests": len(ranked),
    }


def measure(allowed, targets, clients, repeats, editor=None, *, database_work=False):
    start = Barrier(clients + (editor is not None), timeout=30)
    stop = Event()

    def reader(number):
        try:
            connection.ensure_connection()
            cases = list(CASES)
            rng = Random(5400 + number)
            start.wait()
            samples = []
            for _ in range(repeats):
                rng.shuffle(cases)
                for case in cases:
                    now = perf_counter()
                    try:
                        response = find(case, OPTIONS)
                    except OperationalError as error:
                        if getattr(error.__cause__, "sqlstate", None) != "57014":
                            raise
                        # Wagtail can issue a restriction query while constructing the scope.
                        elapsed = (perf_counter() - now) * 1000
                        samples.append(
                            Sample(case, elapsed, False, False if case.target else None, True)
                        )
                        continue
                    elapsed = (perf_counter() - now) * 1000
                    results = validate(response, allowed)
                    top_three = targets[case.target] in results[:3] if case.target else None
                    samples.append(Sample(case, elapsed, response.complete, top_three))
            return samples
        finally:
            connection.close()

    def publish_edits():
        try:
            page = Page.objects.get(pk=editor.pk).specific
            count = 0
            start.wait()
            while not stop.is_set():
                count += 1
                page.search_description = f"Published editing pulse {count}"
                page.save_revision().publish()
                stop.wait(0.1)
            return count
        finally:
            connection.close()

    before = database_work_snapshot() if database_work else None
    began = perf_counter()
    with ThreadPoolExecutor(max_workers=start.parties) as workers:
        writer = workers.submit(publish_edits) if editor is not None else None
        try:
            samples = [sample for batch in workers.map(reader, range(clients)) for sample in batch]
        finally:
            stop.set()
        edits = writer.result() if writer is not None else 0
    elapsed = perf_counter() - began
    overall = summarize(samples)
    completed = sum(sample.complete for sample in samples)
    result = {
        "clients": clients,
        "editorial_writes": edits,
        "wall_seconds": round(elapsed, 3),
        "completed_searches_per_second": round(completed / elapsed, 2),
        "overall": overall,
    }
    if before is not None:
        result["database_work"] = database_work_delta(before, database_work_snapshot(), completed)
    if editor is not None:
        hit = search.lookup(references=[(Page, editor.pk)], context=SearchContext())[0]
        if not edits or hit.description != f"Published editing pulse {edits}":
            raise CommandError(
                "The editorial workload did not publish an up-to-date search document."
            )
    categories = defaultdict(list)
    for sample in samples:
        categories[sample.case.category].append(sample)
    result["by_category"] = {name: summarize(group) for name, group in sorted(categories.items())}
    return result


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--rows", type=int, default=150_000)
        parser.add_argument("--repeats", type=int, default=12)
        parser.add_argument("--output", type=Path)
        parser.add_argument(
            "--database-work", action="store_true", help="Sample pg_stat_statements."
        )
        parser.add_argument("--enforce-objectives", action="store_true")

    def handle(self, *, rows, repeats, output, database_work, enforce_objectives, **options):
        if rows < 1 or repeats < 2:
            raise CommandError("Use a positive number of rows and at least two repetitions.")
        runner = DiscoverRunner(verbosity=0, interactive=False)
        databases = runner.setup_databases(aliases={"default"})
        try:
            if database_work:
                enable_database_work()
            targets, restriction, vault, draft, editor = seed(rows)
            check_revocation(restriction, vault, draft)
            allowed = {str(pk) for pk in Page.objects.live().public().values_list("pk", flat=True)}
            report = {
                "postgres_version": connection.pg_version,
                "documents": SearchDocument.objects.count(),
                "public_pages": len(allowed),
                "private_sections": PageViewRestriction.objects.count(),
                "timeout_ms": OPTIONS.timeout_ms,
                "limit": LIMIT,
                "quality": judge(targets, allowed),
                "workloads": [],
            }
            quality = report["quality"]
            self.stdout.write(
                f"{report['documents']:,} documents, {len(allowed):,} public pages, "
                f"top 3 for {quality['top_three']}/{quality['labeled_queries']} labeled queries"
            )
            for clients, editing in ((1, False), (8, False), (8, True)):
                result = measure(
                    allowed,
                    targets,
                    clients,
                    repeats,
                    editor if editing else None,
                    database_work=database_work,
                )
                report["workloads"].append(result)
                stats = result["overall"]
                self.stdout.write(
                    f"{clients} client(s), {result['editorial_writes']} publishes: "
                    f"p95 {stats['p95_ms']:.2f} ms, p99 {stats['p99_ms']:.2f} ms, "
                    f"{stats['incomplete']}/{stats['requests']} incomplete, "
                    f"{stats['uncaught_timeouts']} uncaught timeouts, "
                    f"top 3 for {stats['top_three']}/{stats['labeled_requests']} labeled requests"
                )
            misses = []
            for workload in report["workloads"]:
                stats = workload["overall"]
                rate = (stats["incomplete"] + stats["uncaught_timeouts"]) / stats["requests"]
                if (
                    stats["p95_ms"] >= MAX_P95_MS
                    or rate >= MAX_INCOMPLETE_RATE
                    or stats["uncaught_timeouts"]
                ):
                    misses.append(
                        f"{workload['clients']} client(s), {workload['editorial_writes']} publishes "
                        f"({stats['p95_ms']:.2f} ms p95, {rate:.2%} incomplete)"
                    )
            report["objectives"] = {
                "p95_ms_below": MAX_P95_MS,
                "incomplete_rate_below": MAX_INCOMPLETE_RATE,
                "uncaught_timeouts": 0,
                "met": not misses,
                "misses": misses,
            }
            if output is not None:
                report["plans"] = {
                    case.query: explain_search(lambda: find(case, REFERENCE))
                    for case in CASES
                    if case.query
                    in {
                        "ops-04821",
                        "northbrdge",
                        "vandouver",
                        "vanc",
                        "terminal osl",
                        "intermodal freight",
                        "op",
                    }
                }
                output.write_text(json.dumps(report, indent=2) + "\n")
            if misses:
                message = "Wagtail objectives missed: " + ", ".join(misses)
                if enforce_objectives:
                    raise CommandError(message)
                self.stderr.write(message)
        finally:
            runner.teardown_databases(databases)
