from django.apps import AppConfig
from django.utils.module_loading import autodiscover_modules


class PGSnoopConfig(AppConfig):
    name = "pgsnoop"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import checks  # noqa: F401

        autodiscover_modules("search_indexes")
