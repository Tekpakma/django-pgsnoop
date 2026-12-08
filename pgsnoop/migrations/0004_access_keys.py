from django.contrib.postgres.fields import ArrayField
from django.db import migrations, models

from pgsnoop.operations import PostgreSQLOnly


class Migration(migrations.Migration):
    dependencies = [("pgsnoop", "0003_related_event")]

    # The column has a constant default, so adding it rewrites no rows.
    operations = [
        PostgreSQLOnly(
            [
                migrations.AddField(
                    model_name="searchdocument",
                    name="access_keys",
                    field=ArrayField(
                        base_field=models.TextField(db_collation="C"),
                        db_default=models.Value(
                            [],
                            output_field=ArrayField(base_field=models.TextField(db_collation="C")),
                        ),
                    ),
                ),
            ]
        ),
    ]
