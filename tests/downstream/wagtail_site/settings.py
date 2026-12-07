import os
from uuid import uuid4

from wagtailio.settings.test import *  # noqa: F403
from wagtailio.settings.test import INSTALLED_APPS as SITE_APPS

SECRET_KEY = "local-pgsnoop-consumer-test"
INSTALLED_APPS = [*SITE_APPS, "pgsnoop", "wagtail_site"]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("PGDATABASE", "postgres"),
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "127.0.0.1"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "TEST": {"NAME": f"test_pgsnoop_wagtail_{uuid4().hex[:12]}"},
    }
}
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
STATICFILES_DIRS = []
WAGTAILADMIN_BASE_URL = "http://testserver"
SCOUT_MONITOR = False
PGSNOOP_OPTIONS = {"jit": False, "timeout_ms": 2000}
