import json
from time import perf_counter

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from pgsnoop import search
from pgsnoop.strategies import DEFAULT_STRATEGIES, FuzzyMatch
from tests.catalog.models import Article, Contract, Customer

from .access import PERSONAS, can_view_manifest, context_for
from .assistant import AssistantUnavailable, answer_question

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


@never_cache
@csrf_protect
@require_GET
def playground(request: HttpRequest) -> HttpResponse:
    index = settings.FRONTEND_BUILD / "index.html"
    if not index.is_file():
        return HttpResponse("Build the playground with demo/run.sh.", status=503)
    page = (
        index.read_text(encoding="utf-8")
        .replace("__PGSNOOP_DEMO_ROWS__", str(settings.DEMO_GENERATED_ROWS))
        .replace("__PGSNOOP_CSRF_TOKEN__", get_token(request))
    )
    return HttpResponse(page)


def _search(request, params, *, limit):
    query = params.get("q", "")
    persona = params.get("persona", "operations")
    source = params.get("source", "all")
    fuzzy = params.get("fuzzy", "1")
    if not all(isinstance(value, str) for value in (query, persona, source, fuzzy)):
        raise ValueError("Search inputs must be strings.")
    if persona not in PERSONAS or source not in SOURCES or fuzzy not in {"0", "1"}:
        raise ValueError("Choose a valid user, source and fuzzy setting.")
    if len(query) > 256 or "\x00" in query:
        raise ValueError("Enter a search term of up to 256 characters.")
    return search.search(
        query=query,
        context=context_for(request, persona),
        models=SOURCES[source],
        include_providers=source in {"all", "commands"},
        strategies=DEFAULT_STRATEGIES if fuzzy == "1" else LEXICAL_STRATEGIES,
        limit=limit,
    )


@never_cache
@require_GET
def search_results(request: HttpRequest) -> JsonResponse:
    started = perf_counter()
    try:
        results = _search(request, request.GET, limit=20)
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse(
        {
            "results": [result.as_dict() for result in results],
            "elapsed_ms": round((perf_counter() - started) * 1000, 1),
        }
    )


@never_cache
@csrf_protect
@require_POST
def ask_ai(request: HttpRequest) -> JsonResponse:
    try:
        params = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Send a JSON search query."}, status=400)
    if (
        not isinstance(params, dict)
        or not isinstance(query := params.get("q"), str)
        or not query.strip()
    ):
        return JsonResponse({"error": "Enter a question before asking AI."}, status=400)
    try:
        hits = _search(request, params, limit=5)
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    try:
        return JsonResponse(answer_question(query.strip(), hits))
    except AssistantUnavailable as error:
        return JsonResponse({"error": str(error)}, status=502)


@never_cache
@require_GET
def shipment_manifest(request: HttpRequest) -> JsonResponse:
    persona = request.GET.get("persona", "guest")
    if persona not in PERSONAS or not can_view_manifest(context_for(request, persona)):
        return JsonResponse(
            {"error": "The shipment manifest is available to Operations."}, status=403
        )
    return JsonResponse(
        {
            "reference": "SHP-4821",
            "route": "Oslo to Hamburg",
            "status": "Ready for dispatch",
        }
    )
