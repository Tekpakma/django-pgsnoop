from django.core.management.base import CommandError

from pgsnoop.management.commands.pgsnoop_reconcile import Command as ReconcileCommand
from pgsnoop.models import OutboxEvent
from pgsnoop.outbox import process_batch


class Command(ReconcileCommand):
    help = "Rebuild in place and drain due outbox revisions for the selected indexes."

    def handle(self, *args, **options):
        super().handle(*args, **{**options, "full": True})
        labels = {
            model._meta.label_lower
            for model, index in self.registrations(options["models"])
            if index.synchronization == "outbox"
        }
        using = options["database"]
        queue = OutboxEvent.objects.using(using).filter(content_type__in=labels)
        cutoff = queue.order_by("-pk").values_list("pk", flat=True).first()
        while cutoff is not None:
            batch = process_batch(
                using=using,
                batch_size=min(options["batch_size"], 1000),
                content_types=labels,
                max_event_id=cutoff,
            )
            if batch.failed:
                raise CommandError("Some documents failed to render. Inspect the outbox and retry.")
            if not batch.processed:
                break
        if labels:
            self.stdout.write(f"Remaining outbox revisions: {queue.count()}")
