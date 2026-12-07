from django.db import migrations, models
from django.db.models.functions import Now

from pgsnoop.operations import PostgreSQLOnly


class Migration(migrations.Migration):
    dependencies = [("pgsnoop", "0001_initial")]

    operations = [
        PostgreSQLOnly(
            [
                migrations.AddField(
                    model_name="outboxevent",
                    name="queued_at",
                    field=models.DateTimeField(db_default=Now()),
                ),
            ]
        ),
    ]
