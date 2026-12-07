import select
from time import monotonic

from django.core.management.base import CommandError
from django.db import connections

from pgsnoop.management.base import IndexCommand
from pgsnoop.outbox import drain
from pgsnoop.trigger_sql import CHANNEL, quote


def _wait(connection, timeout):
    """Block until a notification arrives on the listening connection or timeout passes."""
    pgconn = connection.connection.pgconn
    if select.select([pgconn.socket], [], [], timeout)[0]:
        pgconn.consume_input()
        while pgconn.notifies() is not None:
            pass


class Command(IndexCommand):
    help = "Process due Python indexing revisions. Safe to run from cron or concurrently."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--batches", type=int, default=10)
        parser.add_argument(
            "--listen",
            action="store_true",
            help="Keep running and wake up on notifications from writes.",
        )
        parser.add_argument(
            "--poll-interval",
            type=float,
            default=10.0,
            help="With --listen, the longest wait without a notification, in seconds.",
        )
        parser.add_argument(
            "--max-seconds", type=float, default=None, help="Stop after this many seconds."
        )

    def handle(self, *args, **options):
        if not 1 <= options["batches"] <= 10000 or not 1 <= options["batch_size"] <= 1000:
            raise CommandError("Use 1 to 10000 batches and a batch size of 1 to 1000.")
        if options["poll_interval"] <= 0 or (
            options["max_seconds"] is not None and options["max_seconds"] <= 0
        ):
            raise CommandError("Use a positive poll interval and maximum duration.")
        labels = {model._meta.label_lower for model, _ in self.registrations(options["models"])}
        using = options["database"]
        run = {"using": using, "batch_size": options["batch_size"], "content_types": labels}
        if not options["listen"]:
            totals = drain(
                **run, max_batches=options["batches"], max_seconds=options["max_seconds"]
            )
            self.stdout.write(
                f"Processed {totals.processed}, failed {totals.failed}, expanded {totals.expanded}"
            )
            return
        deadline = None if options["max_seconds"] is None else monotonic() + options["max_seconds"]
        connection = connections[using]
        notified: list[object] = []
        handler = notified.append
        with connection.cursor() as cursor:
            cursor.execute(f"LISTEN {quote(CHANNEL)}")
        listener = connection.connection
        listener.add_notify_handler(handler)
        processed = failed = expanded = 0
        try:
            while True:
                notified.clear()
                remaining = None if deadline is None else deadline - monotonic()
                totals = drain(**run, max_seconds=remaining)
                processed += totals.processed
                failed += totals.failed
                expanded += totals.expanded
                remaining = None if deadline is None else deadline - monotonic()
                if remaining is not None and remaining <= 0:
                    break
                # Notifications that arrived while draining were consumed by its queries.
                if not notified:
                    timeout = options["poll_interval"]
                    _wait(connection, timeout if remaining is None else min(timeout, remaining))
        finally:
            listener.remove_notify_handler(handler)
            with connection.cursor() as cursor:
                cursor.execute(f"UNLISTEN {quote(CHANNEL)}")
        self.stdout.write(f"Processed {processed}, failed {failed}, expanded {expanded}")
