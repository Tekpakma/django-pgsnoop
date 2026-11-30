from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from pgsnoop import search


class IndexCommand(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("models", nargs="*", metavar="app.Model")
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)

    def registrations(self, models):
        requested = {label.lower() for label in models}
        known = {model._meta.label_lower: (model, index) for model, index in search.indexes.items()}
        if unknown := requested - known.keys():
            raise CommandError(f"Unregistered models: {', '.join(sorted(unknown))}")
        for label in sorted(requested or known):
            yield known[label]
