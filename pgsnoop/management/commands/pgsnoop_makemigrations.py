import sys

from django.core.exceptions import FieldDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.core.management.utils import run_formatters
from django.db import DEFAULT_DB_ALIAS
from django.db.migrations.loader import MigrationLoader

from pgsnoop.migration_plan import build_migrations, pending_changes, write_migration


class Command(BaseCommand):
    help = "Create migrations that install, update or remove search synchronization triggers."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("app_label", nargs="*", help="Limit to these apps.")
        parser.add_argument("--name", help="Migration name suffix (default: search_triggers).")
        parser.add_argument(
            "--check", action="store_true", help="Exit with status 1 if migrations are missing."
        )
        parser.add_argument("--dry-run", action="store_true", help="Show changes only.")
        parser.add_argument(
            "--database", default=DEFAULT_DB_ALIAS, help="Alias whose settings name the tables."
        )

    def handle(self, *args, **options):
        app_labels = options["app_label"]
        loader = MigrationLoader(None, ignore_no_migrations=True)
        try:
            changes, related = pending_changes(using=options["database"], loader=loader)
            if app_labels:
                changes = {app: ops for app, ops in changes.items() if app in app_labels}
            migrations = build_migrations(changes, related, loader=loader, name=options["name"])
        except (ValueError, FieldDoesNotExist) as error:
            raise CommandError(str(error)) from error
        if not migrations:
            self.stdout.write("No search trigger changes detected.")
            return
        for migration in migrations:
            self.stdout.write(self.style.MIGRATE_HEADING(f"{migration.app_label}.{migration.name}"))
            for operation in migration.operations:
                self.stdout.write(f"  - {operation.describe()}")
            if not options["check"] and not options["dry_run"]:
                path = write_migration(migration)
                run_formatters([path])
                self.stdout.write(f"    {path}")
        if options["check"]:
            sys.exit(1)
