from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations

from pgsnoop.operations import PostgreSQLOnly


class Migration(migrations.Migration):
    # Build the index without blocking writes to the document table, which needs a
    # migration outside a transaction.
    atomic = False

    dependencies = [("pgsnoop", "0004_access_keys")]

    operations = [
        PostgreSQLOnly(
            [
                AddIndexConcurrently(
                    model_name="searchdocument",
                    index=GinIndex(fields=["access_keys"], name="pgsnoop_access_gin"),
                ),
            ]
        ),
    ]
