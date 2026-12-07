from django.db import migrations, models
from django.db.models.functions import Now

from pgsnoop.operations import PostgreSQLOnly


class Migration(migrations.Migration):
    dependencies = [("pgsnoop", "0002_outbox_queued_at")]

    # A new table: existing outbox events and the triggers that write them keep working.
    operations = [
        PostgreSQLOnly(
            [
                migrations.CreateModel(
                    name="RelatedEvent",
                    fields=[
                        (
                            "id",
                            models.BigAutoField(
                                auto_created=True,
                                primary_key=True,
                                serialize=False,
                                verbose_name="ID",
                            ),
                        ),
                        ("content_type", models.CharField(db_collation="C", max_length=255)),
                        ("relation", models.TextField(db_collation="C")),
                        ("object_id", models.TextField(db_collation="C")),
                        ("queued_at", models.DateTimeField(db_default=Now())),
                    ],
                    options={
                        "indexes": [
                            models.Index(
                                fields=["content_type", "relation", "id"],
                                name="pgsnoop_related_due",
                            )
                        ],
                    },
                ),
            ]
        ),
    ]
