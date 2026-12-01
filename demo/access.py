from django.http import HttpRequest

from pgsnoop import SearchContext

PERSONAS = {"operations": 1, "finance": 2, "guest": None}


def context_for(request: HttpRequest, persona: str) -> SearchContext:
    return SearchContext(request=request, attributes={"principal": PERSONAS[persona]})


def can_view_manifest(context: SearchContext) -> bool:
    return context.attributes.get("principal") == PERSONAS["operations"]
