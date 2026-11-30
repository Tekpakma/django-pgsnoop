from django.apps import AppConfig
from django.conf import settings
from django.core.checks import Error, Tags, register
from django.db import connections, router


@register(Tags.database, deploy=True)
def check_vector(app_configs, **kwargs):
    from .models import SearchEmbedding

    errors = []
    for alias in kwargs.get("databases") or ():
        if alias != getattr(settings, "PGSNOOP_SEARCH_ALIAS", "default") and not (
            router.allow_migrate_model(alias, SearchEmbedding)
        ):
            continue
        connection = connections[alias]
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'vector')")
                if not cursor.fetchone()[0]:
                    errors.append(
                        Error(
                            f"{alias} is missing the vector extension.",
                            hint="Install pgvector on the server and run the vector app migrations.",
                            id="pgsnoop.E005",
                        )
                    )
    return errors


class VectorConfig(AppConfig):
    name = "pgsnoop.vector"
    label = "pgsnoop_vector"
    default_auto_field = "django.db.models.BigAutoField"
