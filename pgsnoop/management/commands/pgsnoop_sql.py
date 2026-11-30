from pprint import pformat
from textwrap import dedent

from django.core.exceptions import FieldDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from pgsnoop import search
from pgsnoop.trigger_sql import trigger_migration


class Command(BaseCommand):
    help = "Print frozen RunSQL operations to copy into an explicit migration."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("models", nargs="*", metavar="app.Model")
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)

    def handle(self, *args, **options):
        requested = {label.lower() for label in options["models"]}
        registered = {model._meta.label_lower: model for model in search.indexes}
        unknown = requested - registered.keys()
        if unknown:
            raise CommandError(f"Unregistered models: {', '.join(sorted(unknown))}")
        for label in sorted(requested or registered):
            model = registered[label]
            try:
                migration = trigger_migration(
                    model, search.indexes[model], using=options["database"]
                )
            except (ValueError, FieldDoesNotExist) as error:
                raise CommandError(str(error)) from error
            forward = [dedent(sql).strip() for sql in migration.forward]
            reverse = [sql.strip() for sql in migration.reverse]
            self.stdout.write(f"# {model._meta.label}")
            self.stdout.write(
                f"migrations.RunSQL(\n    {pformat(forward)},\n    {pformat(reverse)},\n),"
            )
