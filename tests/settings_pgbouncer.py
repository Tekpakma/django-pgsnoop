"""Test settings that connect through PgBouncer in transaction pooling mode.

Consecutive transactions of one client can run on different server connections, so the
settings follow Django's guidance for transaction pooling: client-side parameter binding,
no prepared statements and no server-side cursors. Run the suite with --keepdb, because
PgBouncer keeps server connections to the test database open and DROP DATABASE would fail,
and with --exclude-tag direct_connection for tests that inspect their own PostgreSQL session.
"""

import os

from .settings import *  # noqa: F403
from .settings import DATABASES

PGBOUNCER = {
    "HOST": os.environ.get("PGSNOOP_PGBOUNCER_HOST", "127.0.0.1"),
    "PORT": os.environ.get("PGSNOOP_PGBOUNCER_PORT", "6432"),
}

for database in DATABASES.values():
    if database["ENGINE"] == "django.db.backends.postgresql":
        database.update(PGBOUNCER)
        database["DISABLE_SERVER_SIDE_CURSORS"] = True
        # A new dict: aliases built with {**DATABASES["default"]} share the default's OPTIONS.
        # The server_binding alias keeps its server-side binding; its unnamed statements
        # stay within one transaction.
        database["OPTIONS"] = {
            "server_side_binding": False,
            **database.get("OPTIONS", {}),
            "prepare_threshold": None,
        }
