import logging
import select
import signal
import socket
import threading
from pathlib import Path
from time import monotonic
from typing import Any

import psycopg
from django.core.management.base import CommandError
from django.db import connections

from pgsnoop.management.base import IndexCommand
from pgsnoop.outbox import process_batch
from pgsnoop.trigger_sql import CHANNEL, quote

logger = logging.getLogger("pgsnoop")

# The longest idle wait between heartbeats.
HEARTBEAT_SECONDS = 30.0


class Command(IndexCommand):
    help = (
        "Process due Python indexing revisions, once or as a long-running service. "
        "Safe to run concurrently."
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stopping = threading.Event()
        self._wake: socket.socket | None = None
        self._listen_warned = False
        self._listen_retry_at = 0.0

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument(
            "--batches",
            type=int,
            default=10,
            help="Without --listen, the most batches to process before exiting.",
        )
        parser.add_argument(
            "--listen",
            action="store_true",
            help="Keep running and wake up on notifications from writes.",
        )
        parser.add_argument(
            "--listen-database",
            default=None,
            help="Database alias for the LISTEN connection; use one that bypasses connection "
            "poolers. Defaults to --database.",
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
        parser.add_argument(
            "--heartbeat-file",
            default=None,
            help="Touch this file at start, after every batch and while idle.",
        )

    def stop(self):
        """Finish the current batch, then exit. Safe from signal handlers and other threads."""
        self._stopping.set()
        wake = self._wake
        if wake is not None:
            try:
                wake.send(b"\0")
            except OSError:
                pass

    def handle(self, *args, **options):
        if not 1 <= options["batches"] <= 10000 or not 1 <= options["batch_size"] <= 1000:
            raise CommandError("Use 1 to 10000 batches and a batch size of 1 to 1000.")
        if options["poll_interval"] <= 0 or (
            options["max_seconds"] is not None and options["max_seconds"] <= 0
        ):
            raise CommandError("Use a positive poll interval and maximum duration.")
        using = options["database"]
        listen_alias = options["listen_database"] or using
        for alias in {using, listen_alias}:
            if alias not in connections.settings:
                raise CommandError(f"Unknown database alias: {alias}")
        labels = {model._meta.label_lower for model, _ in self.registrations(options["models"])}
        heartbeat = Path(options["heartbeat_file"]) if options["heartbeat_file"] else None
        try:
            self._beat(heartbeat)
        except OSError as error:
            raise CommandError(f"Cannot write the heartbeat file: {error}") from error
        logger.info(
            "pgsnoop worker started: models=%s database=%s listen=%s poll_interval=%s "
            "batch_size=%s max_seconds=%s",
            ",".join(sorted(labels)),
            using,
            listen_alias if options["listen"] else "off",
            options["poll_interval"],
            options["batch_size"],
            options["max_seconds"],
        )
        deadline = None if options["max_seconds"] is None else monotonic() + options["max_seconds"]
        totals = [0, 0, 0, 0]
        wake, self._wake = socket.socketpair()
        writer = self._wake
        restore = self._handle_signals(writer)
        listener = None
        try:
            batches = 0
            while not self._stopping.is_set():
                if options["listen"] and listener is None:
                    listener = self._listen(listen_alias, options["poll_interval"])
                busy = False
                try:
                    batch = process_batch(
                        using=using, batch_size=options["batch_size"], content_types=labels
                    )
                except Exception:
                    logger.error("pgsnoop worker batch failed.", exc_info=True)
                    # Reconnect on the next batch if the connection broke.
                    connections[using].close()
                else:
                    counts = (batch.processed, batch.failed, batch.expanded, batch.superseded)
                    totals = [total + count for total, count in zip(totals, counts)]
                    busy = any(counts)
                    logger.debug(
                        "pgsnoop worker batch: processed=%d failed=%d expanded=%d superseded=%d",
                        *counts,
                    )
                batches += 1
                self._beat(heartbeat)
                if deadline is not None and monotonic() >= deadline:
                    break
                if not options["listen"]:
                    if not busy or batches >= options["batches"]:
                        break
                elif not busy:
                    listener = self._idle(
                        listener, wake, heartbeat, options["poll_interval"], deadline
                    )
        finally:
            restore()
            self._wake = None
            wake.close()
            writer.close()
            if listener is not None:
                listener.close()
        processed, failed, expanded, superseded = totals
        logger.info(
            "pgsnoop worker stopped: processed=%d failed=%d expanded=%d superseded=%d",
            *totals,
        )
        self.stdout.write(f"Processed {processed}, failed {failed}, expanded {expanded}")

    def _beat(self, heartbeat):
        if heartbeat is not None:
            heartbeat.touch()

    def _handle_signals(self, writer):
        """Stop gracefully on SIGTERM and SIGINT; a second signal acts as usual."""
        if threading.current_thread() is not threading.main_thread():
            return lambda: None
        previous: dict[int, Any] = {}

        def handle(signum, frame):
            signal.signal(signum, previous[signum])
            logger.info("pgsnoop worker received signal %d; stopping after this batch.", signum)
            self.stop()

        for name in ("SIGTERM", "SIGINT"):
            if (number := getattr(signal, name, None)) is not None:
                previous[number] = signal.signal(number, handle)
        # Wakes an idle wait on Windows too, where signals do not interrupt select().
        writer.setblocking(False)
        wakeup = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)

        def restore():
            signal.set_wakeup_fd(wakeup)
            for number, handler in previous.items():
                signal.signal(number, handler)

        return restore

    def _listen(self, alias, poll_interval):
        """Open a dedicated LISTEN connection, or return None to poll instead."""
        if monotonic() < self._listen_retry_at:
            return None
        params = connections[alias].get_connection_params()
        params.pop("cursor_factory", None)
        try:
            listener = psycopg.connect(**params, autocommit=True)
            listener.execute(f"LISTEN {quote(CHANNEL)}")
        except Exception:
            self._listen_retry_at = monotonic() + poll_interval
            if not self._listen_warned:
                self._listen_warned = True
                logger.warning(
                    "pgsnoop worker cannot LISTEN on database %s; polling every %s s.",
                    alias,
                    poll_interval,
                    exc_info=True,
                )
            return None
        return listener

    def _idle(self, listener, wake, heartbeat, poll_interval, deadline):
        """Wait for a notification, a stop request, the poll interval or the deadline."""
        until = monotonic() + poll_interval
        if deadline is not None:
            until = min(until, deadline)
        while not self._stopping.is_set():
            remaining = until - monotonic()
            if remaining <= 0:
                break
            sockets: list = [wake] if listener is None else [wake, listener.pgconn.socket]
            ready = select.select(sockets, [], [], min(remaining, HEARTBEAT_SECONDS))[0]
            self._beat(heartbeat)
            if wake in ready:
                wake.recv(64)
            elif ready:
                try:
                    listener.pgconn.consume_input()
                    notified = False
                    while listener.pgconn.notifies() is not None:
                        notified = True
                except Exception:
                    self._listen_retry_at = monotonic() + poll_interval
                    if not self._listen_warned:
                        self._listen_warned = True
                        logger.warning(
                            "pgsnoop worker lost its LISTEN connection; polling every %s s.",
                            poll_interval,
                            exc_info=True,
                        )
                    listener.close()
                    return None
                if notified:
                    break
        return listener
