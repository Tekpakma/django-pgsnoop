import os

SECRET_KEY = "pgsnoop-integration-tests"
INSTALLED_APPS = ["django.contrib.postgres", "pgsnoop", "tests.catalog"]
if os.environ.get("PGSNOOP_TEST_VECTOR") == "1":
    INSTALLED_APPS += ["pgsnoop.vector"]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("PGDATABASE", "pgsnoop"),
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "127.0.0.1"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
}
DATABASES["search"] = {**DATABASES["default"], "TEST": {"MIRROR": "default"}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
PGSNOOP_OPTIONS = {"timeout_ms": 2000, "jit": False}
