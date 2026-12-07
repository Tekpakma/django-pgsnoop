"""Local settings for the command palette demonstration."""

import os
from pathlib import Path
from secrets import token_urlsafe

SECRET_KEY = token_urlsafe(48)
DEBUG = False
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "demo.access.loopback_only",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
DATA_UPLOAD_MAX_MEMORY_SIZE = 512 * 1024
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

DEMO_SOCKET = os.environ.get("PGSNOOP_DEMO_SOCKET")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "pgsnoop_playground" if DEMO_SOCKET else os.environ.get("PGDATABASE", "pgsnoop"),
        "USER": "pgsnoop_demo" if DEMO_SOCKET else os.environ.get("PGUSER", ""),
        "PASSWORD": "" if DEMO_SOCKET else os.environ.get("PGPASSWORD", ""),
        "HOST": DEMO_SOCKET or os.environ.get("PGHOST", "127.0.0.1"),
        "PORT": "5432" if DEMO_SOCKET else os.environ.get("PGPORT", "5432"),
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
