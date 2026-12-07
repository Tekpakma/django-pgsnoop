import unittest
from io import StringIO

from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory, TestCase
from wagtail.models import Locale, Page, PageViewRestriction
from wagtailio.search.views import search as site_search
from wagtailio.standardpage.models import StandardPage

from pgsnoop import LookupTimeout, SearchContext, Tier, search


def new_page(title, slug, *, parent=None, live=True, description=""):
    parent = parent if parent is not None else Page.get_first_root_node()
    return parent.add_child(
        instance=StandardPage(
            title=title,
            slug=slug,
            search_description=description,
            introduction=title,
            body=[],
            live=live,
        )
    )


def find(query, *, limit=20):
    return search.search(query=query, context=SearchContext(), models=[Page], limit=limit)


def lookup(page):
    return search.lookup(references=[(Page, page.pk)], context=SearchContext())


class PublicSearchTests(TestCase):
    def test_exact_restricted_page_does_not_prevent_public_typo_fallback(self):
        private = new_page("Private notes", "private-notes")
        new_page("Vandouver", "vandouver", parent=private)
        PageViewRestriction.objects.create(page=private, restriction_type=PageViewRestriction.LOGIN)
        public = new_page("Rail depot Vancouver", "rail-vancouver")

        self.assertEqual(
            [(hit.object_id, hit.tier) for hit in find("vandouver")],
            [(str(public.pk), Tier.FUZZY)],
        )

    def test_timeout_during_wagtails_eager_restriction_query_fails_closed(self):
        page = new_page("Public handbook", "public-handbook")

        def delay_restrictions(execute, sql, params, many, context):
            if 'FROM "wagtailcore_pageviewrestriction"' in sql:
                execute("SELECT pg_sleep(0.5)", None, False, context)
            return execute(sql, params, many, context)

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '35ms'")
            with connection.execute_wrapper(delay_restrictions):
                response = search.search_response(
                    query=page.slug, context=SearchContext(), models=[Page], limit=1
                )
                self.assertFalse(response.complete)
                self.assertEqual(response.results, [])
                with self.assertRaises(LookupTimeout):
                    lookup(page)
            self.assertEqual(find(page.slug, limit=1)[0].object_id, str(page.pk))

    def test_inherited_restriction_updates_search_and_lookup_before_limit(self):
        parent = new_page("Internal section", "internal-section")
        restricted = new_page(
            "Internal turbine",
            "turbine",
            parent=parent,
            description="Restricted maintenance procedure",
        )
        visible = new_page("Turbine", "public-turbine")
        self.assertEqual([hit.object_id for hit in find("turbine", limit=1)], [str(restricted.pk)])
        self.assertIsNotNone(lookup(restricted)[0].metadata["language"])

        restriction = PageViewRestriction.objects.create(
            page=parent, restriction_type=PageViewRestriction.LOGIN
        )
        hits = find("turbine", limit=1)
        self.assertEqual(
            [(hit.object_id, hit.tier) for hit in hits], [(str(visible.pk), Tier.TITLE)]
        )
        self.assertEqual(find("Restricted maintenance procedure"), [])
        self.assertEqual(lookup(restricted), [])
        response = site_search(RequestFactory().get("/search/", {"query": "turbine"}))
        self.assertEqual(
            [page.pk for page in response.context_data["search_results"]], [visible.pk]
        )

        restriction.delete()
        self.assertEqual([hit.object_id for hit in lookup(restricted)], [str(restricted.pk)])

    def test_publishing_and_unpublishing_follow_wagtail_workflow(self):
        page = new_page("Editorial draft", "editorial-draft", live=False)
        self.assertEqual(find("editorial-draft"), [])

        page.save_revision().publish()
        self.assertEqual([hit.object_id for hit in find("editorial-draft")], [str(page.pk)])

        page.refresh_from_db()
        page.unpublish()
        self.assertEqual(find("editorial-draft"), [])

    def test_bulk_raw_and_related_writes_are_consistent_with_rollback(self):
        page = new_page("Original headline", "headline")
        base = Page.objects.get(pk=page.pk)
        base.title = "Bulk headline"
        Page.objects.bulk_update([base], ["title"])
        self.assertEqual(lookup(page)[0].title, "Bulk headline")

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE wagtailcore_page SET title = %s WHERE id = %s",
                    ["Raw headline", page.pk],
                )
            Locale.objects.filter(pk=page.locale_id).update(language_code="de")
            hit = lookup(page)[0]
            self.assertEqual((hit.title, hit.metadata["language"]), ("Raw headline", "de"))
            transaction.set_rollback(True)

        hit = lookup(page)[0]
        self.assertEqual(hit.title, "Bulk headline")
        self.assertEqual(hit.metadata["language"], page.locale.language_code)


class ExistingSiteTests(unittest.TestCase):
    # Django allocates a test database for this alias. Maintenance needs autocommit,
    # and Wagtail's legacy tables preclude the regular TransactionTestCase flush.
    databases = {"default"}

    def test_install_and_rebuild_an_existing_site(self):
        self.assertEqual(connection.settings_dict["NAME"], connection.settings_dict["TEST"]["NAME"])
        loader = MigrationLoader(connection)
        (installed,) = loader.graph.leaf_nodes("wagtailcore")
        output = StringIO()
        call_command("migrate", "pgsnoop", "zero", interactive=False, stdout=output)
        page = new_page("Pre-existing page", "pre-existing-page")
        call_command("migrate", *installed, interactive=False, stdout=output)
        self.assertEqual(lookup(page), [])

        call_command("check", database=["default"], deploy=True, tags=["database"], stdout=output)
        call_command("pgsnoop_rebuild", "wagtailcore.Page", stdout=output)
        hit = lookup(page)[0]
        self.assertEqual((hit.object_id, hit.title), (str(page.pk), page.title))
