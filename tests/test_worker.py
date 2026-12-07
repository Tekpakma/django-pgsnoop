import json
import os
import signal
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from pathlib import Path
from threading import Event, Thread
from time import monotonic, time
from unittest.mock import patch

import psycopg
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TransactionTestCase, tag
from django.utils import timezone

from pgsnoop import search
from pgsnoop.management.commands import pgsnoop_worker
from pgsnoop.management.commands.pgsnoop_worker import Command as Worker
from pgsnoop.models import OutboxEvent, SearchDocument
from pgsnoop.outbox import process_batch

from .catalog.models import Article
from .test_sync import in_thread


def listeners():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pid FROM pg_stat_activity "
            "WHERE query = 'LISTEN \"pgsnoop_outbox\"' AND datname = current_database()"
        )
        return [row[0] for row in cursor.fetchall()]


class WorkerServiceTests(TransactionTestCase):
    def setUp(self):
        self.heartbeat = Path(self.enterContext(tempfile.TemporaryDirectory())) / "beat"
        self.idle = Event()
        idle = Worker._idle

        def notice(worker, *args):
            self.idle.set()
            return idle(worker, *args)

        self.enterContext(patch.object(Worker, "_idle", notice))

    def run_worker(self, *args, worker=None):
        out = StringIO()
        call_command(worker or Worker(), *args, stdout=out)
        return out.getvalue()

    def start_worker(self, pool, *args):
        worker = Worker()
        return worker, pool.submit(in_thread, lambda: self.run_worker(*args, worker=worker))

    # LISTEN needs a session of its own.
    @tag("direct_connection")
    def test_listening_worker_wakes_up_on_commit_and_stops_on_request(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker, result = self.start_worker(
                pool, "--listen", "--poll-interval=30", f"--heartbeat-file={self.heartbeat}"
            )
            self.assertTrue(self.idle.wait(5))
            self.assertEqual(len(listeners()), 1)
            committed = monotonic()
            article = Article.objects.create(owner=1, name="Woken", body="text")
            published = SearchDocument.objects.filter(object_id=article.pk)
            while not published.exists():
                # Without a notification the worker would sleep for its poll interval.
                self.assertLess(monotonic() - committed, 2)
                Event().wait(0.01)
            stopped = monotonic()
            worker.stop()
            self.assertEqual(result.result(timeout=5), "Processed 1, failed 0, expanded 0\n")
        self.assertLess(monotonic() - stopped, 2)
        self.assertTrue(self.heartbeat.exists())
        self.assertEqual(listeners(), [])

    @tag("direct_connection")
    def test_stopping_finishes_the_current_batch_and_claims_nothing_more(self):
        first = Article.objects.create(owner=1, name="First", body="text")
        second = Article.objects.create(owner=1, name="Second", body="text")
        started, release = Event(), Event()
        render = search.indexes[Article].render

        def block(instance):
            started.set()
            if not release.wait(10):
                raise RuntimeError("Renderer was not released.")
            return render(instance)

        with (
            patch.object(search.indexes[Article], "render", side_effect=block),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            worker, result = self.start_worker(
                pool, "--listen", "--batch-size=1", "--poll-interval=30"
            )
            self.assertTrue(started.wait(5))
            worker.stop()
            release.set()
            self.assertEqual(result.result(timeout=5), "Processed 1, failed 0, expanded 0\n")
        self.assertTrue(SearchDocument.objects.filter(object_id=first.pk).exists())
        event = OutboxEvent.objects.get()
        self.assertEqual(event.object_id, str(second.pk))
        self.assertLessEqual(event.available_at, timezone.now())
        self.assertEqual(listeners(), [])

    def test_signals_stop_the_worker_gracefully(self):
        signals = [signal.SIGINT] if sys.platform == "win32" else [signal.SIGINT, signal.SIGTERM]
        for number in signals:
            with self.subTest(signal=number):
                self.idle.clear()
                previous = signal.getsignal(number)

                def interrupt():
                    if self.idle.wait(5):
                        if sys.platform == "win32":
                            signal.raise_signal(number)
                        else:
                            os.kill(os.getpid(), number)

                sender = Thread(target=interrupt)
                sender.start()
                started = monotonic()
                with self.assertLogs("pgsnoop", "INFO") as logs:
                    output = self.run_worker("--poll-interval=30", "--listen", "--max-seconds=20")
                sender.join()
                self.assertLess(monotonic() - started, 10)
                self.assertEqual(output, "Processed 0, failed 0, expanded 0\n")
                self.assertTrue(any("received signal" in line for line in logs.output))
                self.assertIs(signal.getsignal(number), previous)

    def test_heartbeat_is_touched_while_idle(self):
        self.heartbeat.touch()
        os.utime(self.heartbeat, (0, 0))
        started = time()
        with patch.object(pgsnoop_worker, "HEARTBEAT_SECONDS", 0.1):
            self.run_worker(
                "--listen",
                "--poll-interval=30",
                "--max-seconds=1",
                f"--heartbeat-file={self.heartbeat}",
            )
        # One idle wait of up to 30 s still touched the file every 0.1 s.
        self.assertGreater(self.heartbeat.stat().st_mtime, started + 0.6)

    def test_a_failing_listen_falls_back_to_polling_with_one_warning(self):
        Article.objects.create(owner=1, name="Polled first", body="text")

        def write_later():
            if self.idle.wait(5):
                Article.objects.create(owner=1, name="Polled later", body="text")

        writer = Thread(target=in_thread, args=(write_later,))
        connect = psycopg.connect
        attempts = []

        def refuse_listen(*args, **kwargs):
            # Only the worker's own LISTEN connection asks for autocommit.
            if kwargs.get("autocommit"):
                attempts.append(kwargs)
                raise psycopg.OperationalError("LISTEN is not supported here")
            return connect(*args, **kwargs)

        with (
            patch.object(psycopg, "connect", side_effect=refuse_listen),
            self.assertLogs("pgsnoop", "WARNING") as logs,
        ):
            writer.start()
            output = self.run_worker("--listen", "--poll-interval=0.2", "--max-seconds=1.5")
            writer.join()
        self.assertEqual(output, "Processed 2, failed 0, expanded 0\n")
        self.assertGreater(len(attempts), 1)
        self.assertEqual(len([line for line in logs.output if "cannot LISTEN" in line]), 1)

    @tag("direct_connection")
    def test_a_lost_listen_connection_falls_back_to_polling(self):
        with (
            self.assertLogs("pgsnoop", "WARNING") as logs,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            worker, result = self.start_worker(pool, "--listen", "--poll-interval=0.3")
            try:
                self.assertTrue(self.idle.wait(5))
                (lost,) = listeners()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_terminate_backend(%s)", [lost])
                deadline = monotonic() + 5
                # The worker polls and then listens again on a new connection.
                while listeners() in ([], [lost]):
                    self.assertLess(monotonic(), deadline)
                    Event().wait(0.05)
            finally:
                worker.stop()
            result.result(timeout=5)
        self.assertTrue(any("lost its LISTEN connection" in line for line in logs.output))

    def test_batch_errors_are_logged_and_the_worker_keeps_running(self):
        Article.objects.create(owner=1, name="After an error", body="text")
        calls = []

        def flaky(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("database went away")
            return process_batch(**kwargs)

        with (
            patch.object(pgsnoop_worker, "process_batch", side_effect=flaky),
            self.assertLogs("pgsnoop", "DEBUG") as logs,
        ):
            output = self.run_worker("--listen", "--poll-interval=0.2", "--max-seconds=1")
        self.assertEqual(output, "Processed 1, failed 0, expanded 0\n")
        errors = [record for record in logs.records if record.levelname == "ERROR"]
        self.assertEqual(len(errors), 1)
        self.assertIsNotNone(errors[0].exc_info)
        self.assertTrue(any("worker started" in line for line in logs.output))
        self.assertTrue(any("worker batch: processed=1" in line for line in logs.output))
        self.assertTrue(any("worker stopped" in line for line in logs.output))

        # A single run logs the error and ends normally.
        with (
            patch.object(pgsnoop_worker, "process_batch", side_effect=RuntimeError),
            self.assertLogs("pgsnoop", "ERROR"),
        ):
            self.assertEqual(self.run_worker(), "Processed 0, failed 0, expanded 0\n")

    def test_configuration_errors_exit_with_an_error(self):
        for args, message in (
            (["--poll-interval=0"], "positive poll interval"),
            (["--max-seconds=-1"], "positive poll interval"),
            (["--listen-database=missing"], "Unknown database alias: missing"),
            ([f"--heartbeat-file={self.heartbeat}/missing/beat"], "heartbeat file"),
        ):
            with self.subTest(args=args), self.assertRaisesMessage(CommandError, message):
                self.run_worker(*args)

    def test_inspect_fails_when_the_lag_exceeds_the_limit(self):
        Article.objects.create(owner=1, name="Waiting", body="text")
        OutboxEvent.objects.update(queued_at=timezone.now() - timedelta(minutes=5))
        out = StringIO()
        with self.assertRaisesMessage(CommandError, "exceeds --max-lag 60 s"):
            call_command("pgsnoop_inspect", "--json", "--max-lag=60", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["catalog.article"]["pending"], 1)
        call_command("pgsnoop_inspect", "--max-lag=600", stdout=StringIO())
        call_command("pgsnoop_inspect", "catalog.Contract", "--max-lag=60", stdout=StringIO())
