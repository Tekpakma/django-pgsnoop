from ipaddress import ip_address

from django.http import HttpRequest, HttpResponseForbidden

from pgsnoop import SearchContext

PERSONAS = {"operations": 1, "finance": 2, "guest": None}


def loopback_only(get_response):
    def middleware(request):
        try:
            local = ip_address(request.META.get("REMOTE_ADDR", "")).is_loopback
        except ValueError:
            local = False
        if not local:
            return HttpResponseForbidden("The search playground is only available on loopback.")
        request.get_host()  # Apply ALLOWED_HOSTS to every route, including search GET requests.
        return get_response(request)

    return middleware


def context_for(request: HttpRequest, persona: str) -> SearchContext:
    return SearchContext(request=request, attributes={"principal": PERSONAS[persona]})


def can_view_manifest(context: SearchContext) -> bool:
    return context.attributes.get("principal") == PERSONAS["operations"]
