from pgsnoop.maintenance import refresh_index
from pgsnoop.management.base import IndexCommand


class Command(IndexCommand):
    help = "Repair missing, obsolete and orphaned documents in batches."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument("--full", action="store_true", help="Refresh all documents.")

    def handle(self, *args, **options):
        for model, index in self.registrations(options["models"]):
            result = refresh_index(
                model,
                index,
                using=options["database"],
                batch_size=options["batch_size"],
                full=options["full"],
            )
            self.stdout.write(
                f"{model._meta.label}: refreshed or queued {result.source_rows}, "
                f"orphan candidates {result.orphan_candidates}"
            )
