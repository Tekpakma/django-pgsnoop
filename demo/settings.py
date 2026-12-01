"""Local settings for the command palette demonstration."""

import os
from pathlib import Path

SECRET_KEY = "local-pgsnoop-demo"
DEBUG = True
ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
ROOT_URLCONF = "demo.urls"
INSTALLED_APPS = [
    "django.contrib.postgres",
    "django.contrib.staticfiles",
    "pgsnoop",
    "tests.catalog",
    "demo",
]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "pgsnoop_playground",
        "USER": "pgsnoop_demo",
        "HOST": os.environ["PGSNOOP_DEMO_SOCKET"],
        "PORT": "5432",
    }
}

STATIC_URL = "/static/"
FRONTEND_BUILD = Path(__file__).parent / "frontend" / "dist"
STATICFILES_DIRS = [("playground", FRONTEND_BUILD)] if FRONTEND_BUILD.is_dir() else []
PGSNOOP_OPTIONS = {"jit": False}
DEMO_GENERATED_ROWS = int(os.environ.get("PGSNOOP_DEMO_ROWS", "150000"))

DEMO_WORKERS_AI = (
    os.environ.get("PGSNOOP_DEMO_CF_ACCOUNT_ID", ""),
    os.environ.get("PGSNOOP_DEMO_CF_API_TOKEN", ""),
    os.environ.get("PGSNOOP_DEMO_CF_MODEL", ""),
)
