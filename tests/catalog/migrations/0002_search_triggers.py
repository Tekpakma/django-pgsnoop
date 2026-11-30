from pathlib import Path

from django.db import migrations

SQL = Path(__file__).parent


class Migration(migrations.Migration):
    dependencies = [("catalog", "0001_initial"), ("pgsnoop", "0001_initial")]
    operations = [
        migrations.RunSQL(
            (SQL / "install_search_triggers.sql").read_text(),
            (SQL / "remove_search_triggers.sql").read_text(),
        ),
    ]
