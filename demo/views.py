from time import perf_counter

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from pgsnoop import SearchContext, search
from pgsnoop.strategies import DEFAULT_STRATEGIES, FuzzyMatch
from tests.catalog.models import Article, Contract, Customer

PERSONAS = {"operations": 1, "finance": 2, "guest": None}
SOURCES = {
    "all": (Customer, Contract, Article),
    "customers": (Customer,),
    "contracts": (Contract,),
    "articles": (Article,),
    "commands": (),
}
LEXICAL_STRATEGIES = tuple(
    strategy for strategy in DEFAULT_STRATEGIES if not isinstance(strategy, FuzzyMatch)
)


@require_GET
def playground(request: HttpRequest) -> HttpResponse:
    index = settings.FRONTEND_BUILD / "index.html"
    if not index.is_file():
        return HttpResponse("Build the playground with demo/run.sh.", status=503)
    page = index.read_text(encoding="utf-8").replace(
        "__PGSNOOP_DEMO_ROWS__", str(settings.DEMO_GENERATED_ROWS)
    )
    return HttpResponse(page)


@never_cache
@require_GET
def search_results(request: HttpRequest) -> JsonResponse:
    query = request.GET.get("q", "")
    persona = request.GET.get("persona", "operations")
    source = request.GET.get("source", "all")
    fuzzy = request.GET.get("fuzzy", "1")
    if persona not in PERSONAS or source not in SOURCES or fuzzy not in {"0", "1"}:
        return JsonResponse({"error": "Choose a valid user, source and fuzzy setting."}, status=400)
    if len(query) > 256 or "\x00" in query:
        return JsonResponse({"error": "Enter a search term of up to 256 characters."}, status=400)
    started = perf_counter()
    results = search.search(
        query=query,
        context=SearchContext(request=request, attributes={"principal": PERSONAS[persona]}),
        models=SOURCES[source],
        include_providers=source in {"all", "commands"},
        strategies=DEFAULT_STRATEGIES if fuzzy == "1" else LEXICAL_STRATEGIES,
    )
    return JsonResponse(
        {
            "results": [result.as_dict() for result in results],
            "elapsed_ms": round((perf_counter() - started) * 1000, 1),
        }
    )
