import asyncio
import os
import sys

if sys.platform == "win32":
    # psycopg's async connections cannot use the default Proactor loop.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
elif os.environ.get("PGSNOOP_TEST_UVLOOP") == "1":
    # Every loop the tests create, including asyncio.run() and async_to_sync(), is a uvloop.
    import uvloop

    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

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
# Search runs in a transaction instead of combined messages. Tests point it at the test
# database themselves (tests/test_binding.py), since a TEST MIRROR replaces its OPTIONS.
DATABASES["server_binding"] = {
    **DATABASES["default"],
    "OPTIONS": {"server_side_binding": True},
    "TEST": {"MIRROR": "default"},
}
# Migrations must apply on other databases without creating PostgreSQL-only schema.
DATABASES["sqlite"] = {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
PGSNOOP_OPTIONS = {"timeout_ms": 2000, "jit": False}
