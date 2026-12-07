import json
from time import perf_counter

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from pgsnoop import LookupTimeout, SearchResult, Tier, search
from pgsnoop.strategies import DEFAULT_STRATEGIES, FuzzyMatch
from tests.catalog.models import Article, Contract, Customer

from .access import PERSONAS, can_view_manifest, context_for
from .assistant import AssistantUnavailable, answer_question
from .search_indexes import PlaygroundCommands, visible_pages
from .search_strategies import palette_strategies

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
PREFIX_STRATEGIES = tuple(
    strategy for strategy in DEFAULT_STRATEGIES if strategy.tier <= Tier.TITLE_PREFIX
)
SEARCH_LIMIT = 20
MAX_FAVOURITES = 50
MAX_SHORTCUT_PREVIEWS = MAX_FAVOURITES + 128


@never_cache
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


def _search(request, params, *, limit, prefix_only=False, palette=False):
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
    strategies = DEFAULT_STRATEGIES if fuzzy == "1" else LEXICAL_STRATEGIES
    if prefix_only:
        strategies = PREFIX_STRATEGIES
    elif palette:
        strategies = palette_strategies(query, strategies)
    return search.search_response(
        query=query,
        context=context_for(request, persona),
        models=SOURCES[source],
        include_providers=source in {"all", "commands"},
        strategies=strategies,
        limit=limit,
    )


@never_cache
@require_GET
def search_results(request: HttpRequest) -> JsonResponse:
    started = perf_counter()
    stage = request.GET.get("stage", "full")
    if stage not in {"prefix", "full"}:
        return JsonResponse({"error": "Choose a valid search stage."}, status=400)
    try:
        response = _search(
            request,
            request.GET,
            limit=SEARCH_LIMIT,
            prefix_only=stage == "prefix",
            palette=True,
        )
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    complete_scope = (
        stage == "full"
        or len(response.results) == SEARCH_LIMIT
        or request.GET.get("source") == "commands"
        or not request.GET.get("q", "").strip()
    )
    if response.complete:
        status = "complete" if complete_scope else "prefix"
    else:
        status = "budget_exhausted"
    return JsonResponse(
        {
            "results": [result.as_dict() for result in response.results],
            "elapsed_ms": round((perf_counter() - started) * 1000, 1),
            "complete": status == "complete",
            "status": status,
        }
    )


@never_cache
@require_POST
def favourites(request: HttpRequest) -> JsonResponse:
    try:
        params = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Send JSON with favourite references."}, status=400)
    if not isinstance(params, dict):
        return JsonResponse({"error": "Send JSON with favourite references."}, status=400)

    persona, source = params.get("persona"), params.get("source", "all")
    if (
        not isinstance(persona, str)
        or persona not in PERSONAS
        or not isinstance(source, str)
        or source not in SOURCES
    ):
        return JsonResponse({"error": "Choose a valid user and source."}, status=400)

    references = params.get("references")
    preview = params.get("preview", False)
    if type(preview) is not bool:
        return JsonResponse({"error": "Preview must be a boolean."}, status=400)
    limit = MAX_SHORTCUT_PREVIEWS if preview else MAX_FAVOURITES
    if not isinstance(references, list) or len(references) > limit:
        return JsonResponse({"error": f"Send up to {limit} shortcut references."}, status=400)
    keys = {}
    for reference in references:
        if not isinstance(reference, dict):
            return JsonResponse({"error": "Invalid favourite reference."}, status=400)
        namespace, object_id = reference.get("source"), reference.get("object_id")
        if not all(
            isinstance(value, str) and 1 <= len(value) <= 255 and "\x00" not in value
            for value in (namespace, object_id)
        ):
            return JsonResponse({"error": "Invalid favourite reference."}, status=400)
        keys[namespace, object_id] = None

    context = context_for(request, persona)
    labels = {model._meta.label_lower for model in SOURCES[source]}
    try:
        results = search.lookup(
            references=[(label, object_id) for label, object_id in keys if label in labels],
            context=context,
        )
    except LookupTimeout:
        return JsonResponse(
            {"error": "Shortcut lookup timed out. Try again.", "status": "budget_exhausted"},
            status=503,
        )
    found = {(hit.model._meta.label_lower, hit.object_id): hit for hit in results}
    if source in {"all", "commands"}:
        found.update(
            {
                (PlaygroundCommands.key, page.key): SearchResult(
                    object_id=page.key,
                    title=page.title,
                    description=page.description,
                    group=page.group or PlaygroundCommands.key,
                    tier=0,
                    score=0.0,
                    url=page.url,
                    provider=PlaygroundCommands.key,
                )
                for page in visible_pages(context)
            }
        )
    payload = [found[key].as_dict() for key in keys if key in found]
    if preview:
        for item in payload:
            item["description"] = ""
            item["metadata"] = {}
    return JsonResponse({"results": payload})


@never_cache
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
        hits = _search(request, params, limit=5).results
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
