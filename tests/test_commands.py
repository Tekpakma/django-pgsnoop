"""The pgsnoop_sql and pgsnoop_makemigrations commands, run in-process."""

import importlib.util
import tempfile
from io import StringIO
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import migrations
from django.db.migrations.writer import MigrationWriter
from django.test import SimpleTestCase

from pgsnoop import SearchIndex, TextField, search
from pgsnoop.operations import SearchTriggers
from pgsnoop.trigger_sql import trigger_migration

from .catalog.models import Contract, Customer

COMMAND = "pgsnoop.management.commands.pgsnoop_makemigrations"


class InvalidIndex(SearchIndex[Customer]):
    title = TextField("country")


def run(*args, **options):
    out = StringIO()
    call_command(*args, stdout=out, stderr=StringIO(), **options)
    return out.getvalue()


def words(sql):
    return " ".join(sql.split())


class SqlCommandTests(SimpleTestCase):
    def test_prints_copyable_run_sql_operations_with_the_frozen_sql(self):
        output = run("pgsnoop_sql", "catalog.Customer")
        header, operation = output.split("\n", 1)
        self.assertEqual(header, "# catalog.Customer")
        (run_sql,) = eval(operation, {"migrations": migrations})  # noqa: S307 - our own output
        self.assertIsInstance(run_sql, migrations.RunSQL)
        generated = trigger_migration(Customer, search.indexes[Customer])
        self.assertEqual(run_sql.sql, [dedent(sql).strip() for sql in generated.forward])
        self.assertEqual(run_sql.reverse_sql, [sql.strip() for sql in generated.reverse])
        self.assertTrue(any("CREATE TRIGGER" in sql for sql in run_sql.sql))

    def test_prints_every_registered_model_in_label_order(self):
        output = run("pgsnoop_sql")
        headers = [line for line in output.splitlines() if line.startswith("# ")]
        self.assertEqual(
            headers,
            [f"# {model._meta.label}" for model in sorted(search.indexes, key=_label)],
        )

    def test_renders_postgresql_sql_from_another_database_without_connecting(self):
        # SimpleTestCase forbids queries, so neither alias may connect.
        self.assertEqual(
            run("pgsnoop_sql", "catalog.contract", database="sqlite"),
            run("pgsnoop_sql", "catalog.Contract"),
        )

    def test_rejects_unregistered_models_and_invalid_indexes(self):
        with self.assertRaisesMessage(CommandError, "Unregistered models: catalog.country"):
            run("pgsnoop_sql", "catalog.Customer", "catalog.Country")
        with (
            patch.dict(search.indexes, {Customer: InvalidIndex()}),
            self.assertRaisesMessage(CommandError, "scalar database column"),
        ):
            run("pgsnoop_sql", "catalog.Customer")


def _label(model):
    return model._meta.label_lower


class MakeMigrationsCommandTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = self.directory

        class TemporaryWriter(MigrationWriter):
            @property
            def basedir(self):
                return str(directory)

        self.enterContext(patch("pgsnoop.migration_plan.MigrationWriter", TemporaryWriter))
        self.formatters = self.enterContext(patch(f"{COMMAND}.run_formatters"))

    def changed_contract(self):
        """Contract gets new trigger SQL; Customer is no longer registered."""
        self.enterContext(patch.object(search.indexes[Contract], "schema_version", 2))
        removed = search.indexes.pop(Customer)
        self.addCleanup(search.indexes.__setitem__, Customer, removed)

    def test_reports_no_changes_when_migrations_match_the_registrations(self):
        for options in ({}, {"check": True}, {"dry_run": True}):
            with self.subTest(**options):
                self.assertEqual(
                    run("pgsnoop_makemigrations", **options),
                    "No search trigger changes detected.\n",
                )
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_check_and_dry_run_describe_changes_without_writing(self):
        self.changed_contract()
        expected = [
            "catalog.0013_search_triggers",
            "  - Remove search synchronization triggers for catalog.contract",
            "  - Install search synchronization triggers for catalog.contract",
            "  - Remove search synchronization triggers for catalog.customer",
        ]
        self.assertEqual(run("pgsnoop_makemigrations", dry_run=True).splitlines(), expected)
        out = StringIO()
        with self.assertRaises(SystemExit) as exited:
            call_command("pgsnoop_makemigrations", check=True, stdout=out)
        self.assertEqual(exited.exception.code, 1)
        self.assertEqual(out.getvalue().splitlines(), expected)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.formatters.assert_not_called()

    def test_app_labels_limit_the_changes(self):
        self.changed_contract()
        self.assertEqual(
            run("pgsnoop_makemigrations", "pgsnoop", check=True),
            "No search trigger changes detected.\n",
        )

    def test_writes_a_loadable_migration_that_removes_and_installs_the_frozen_sql(self):
        self.changed_contract()
        output = run("pgsnoop_makemigrations", "catalog", name="contract_v2")
        path = self.directory / "0013_contract_v2.py"
        self.assertEqual(list(self.directory.iterdir()), [path])
        self.assertIn(f"    {path}", output.splitlines())
        self.formatters.assert_called_once_with([str(path)])

        spec = importlib.util.spec_from_file_location("written_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        migration = module.Migration
        self.assertIn(("catalog", "0012_search_triggers"), migration.dependencies)
        self.assertIn(("pgsnoop", "0005_access_keys_index"), migration.dependencies)
        self.assertTrue(all(isinstance(op, SearchTriggers) for op in migration.operations))
        self.assertEqual(
            [(op.model, op.install) for op in migration.operations],
            [("catalog.contract", False), ("catalog.contract", True), ("catalog.customer", False)],
        )

        removed, installed, _ = migration.operations
        generated = trigger_migration(Contract, search.indexes[Contract])
        self.assertEqual(installed.signature, generated.signature)
        self.assertNotEqual(removed.signature, generated.signature)
        self.assertEqual(
            [words(sql) for sql in installed.forward], [words(sql) for sql in generated.forward]
        )
        self.assertEqual(
            [words(sql) for sql in installed.reverse], [words(sql) for sql in generated.reverse]
        )
        # A removal runs the installed version's reverse SQL forwards and vice versa.
        self.assertEqual(removed.sql, removed.reverse)
        self.assertEqual(removed.reverse_sql, removed.forward)
        self.assertEqual(
            migration.operations[2].describe(),
            "Remove search synchronization triggers for catalog.customer",
        )

    def test_invalid_indexes_raise_a_command_error(self):
        with (
            patch.dict(search.indexes, {Customer: InvalidIndex()}),
            self.assertRaisesMessage(CommandError, "scalar database column"),
        ):
            run("pgsnoop_makemigrations", check=True)
