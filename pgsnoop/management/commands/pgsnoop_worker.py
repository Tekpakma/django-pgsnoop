from django.core.management.base import CommandError

from pgsnoop.management.base import IndexCommand
from pgsnoop.outbox import process_batch


class Command(IndexCommand):
    help = "Process due Python indexing revisions. Safe to run from cron or concurrently."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--batches", type=int, default=10)

    def handle(self, *args, **options):
        if not 1 <= options["batches"] <= 10000 or not 1 <= options["batch_size"] <= 1000:
            raise CommandError("Use 1 to 10000 batches and a batch size of 1 to 1000.")
        labels = {model._meta.label_lower for model, _ in self.registrations(options["models"])}
        processed = failed = 0
        for _ in range(options["batches"]):
            batch = process_batch(
                using=options["database"],
                batch_size=options["batch_size"],
                content_types=labels,
            )
            processed += batch.processed
            failed += batch.failed
            if not batch.processed and not batch.failed:
                break
        self.stdout.write(f"Processed {processed}, failed {failed}")
