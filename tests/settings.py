import asyncio
import os
import sys
import warnings


def _use_event_loop_policy(policy):
    """Make every event loop the tests create use the policy's loop type.

    Django runs async tests through asgiref's async_to_sync(), whose asyncio.run() takes no
    loop factory, so a policy is the only way to choose the loop there and in the tests'
    own asyncio.run() calls. Python 3.14 deprecates the policy API, with removal planned for
    3.16; until asgiref accepts a loop factory, ignore exactly these warnings here.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            r"'asyncio\.(set_event_loop_policy|\w*EventLoopPolicy)' is deprecated",
            DeprecationWarning,
        )
        asyncio.set_event_loop_policy(policy())


if sys.platform == "win32":
    # psycopg's async connections cannot use the default Proactor loop.
    _use_event_loop_policy(lambda: asyncio.WindowsSelectorEventLoopPolicy())
elif os.environ.get("PGSNOOP_TEST_UVLOOP") == "1":
    # Every loop the tests create, including asyncio.run() and async_to_sync(), is a uvloop.
    import uvloop

    _use_event_loop_policy(lambda: uvloop.EventLoopPolicy())

SECRET_KEY = "pgsnoop-integration-tests"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.postgres",
    "pgsnoop",
    "pgsnoop.contrib.favorites",
    "tests.catalog",
]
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
# Compile every statement taken from the statement cache again and compare.
PGSNOOP_STATEMENT_CACHE_VERIFY = True
