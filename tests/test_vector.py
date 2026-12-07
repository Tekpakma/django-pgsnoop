from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.test import SimpleTestCase, TestCase, override_settings

from pgsnoop import SearchOptions, Tier
from pgsnoop.models import SearchDocument

from .catalog.models import Customer
from .test_search import find

VECTOR = apps.is_installed("pgsnoop.vector")


def unit(*values):
    from pgsnoop.vector.models import DIMENSIONS

    return [*values, *[0.0] * (DIMENSIONS - len(values))]


@skipUnless(VECTOR, "pgvector integration is opt-in")
class VectorTests(TestCase):
    def test_embeddings_respect_authorization_and_document_revision(self):
        from pgsnoop.vector.models import DIMENSIONS, SearchEmbedding
        from pgsnoop.vector.strategies import SemanticMatch, store_embedding

        query_vector = [1.0] + [0.0] * (DIMENSIONS - 1)
        visible = Customer.objects.create(owner=1, name="Container fleet", business_id="100")
        hidden = Customer.objects.create(owner=2, name="Private shipment", business_id="200")
        documents = {doc.object_id: doc for doc in SearchDocument.objects.all()}
        for obj in [visible, hidden]:
            doc = documents[str(obj.pk)]
            self.assertTrue(store_embedding(doc.pk, doc.revision, query_vector))
        params = dict(
            strategies=[SemanticMatch()], embedding=query_vector, models=[Customer], limit=1
        )
        self.assertEqual([hit.object_id for hit in find("maritime", **params)], [str(visible.pk)])
        Customer.objects.filter(pk=visible.pk).update(name="Changed")
        self.assertEqual(find("maritime", **params), [])
        old = documents[str(visible.pk)]
        self.assertFalse(store_embedding(old.pk, old.revision, query_vector))
        old.refresh_from_db()
        self.assertTrue(store_embedding(old.pk, old.revision, query_vector))
        self.assertEqual(len(find("maritime", **params)), 1)
        visible.delete()
        self.assertFalse(SearchEmbedding.objects.filter(document_id=old.pk).exists())

    def test_similarity_threshold_scores_and_shortlist(self):
        from pgsnoop.vector.strategies import SemanticMatch, store_embedding

        close = Customer.objects.create(owner=1, name="Container fleet")
        near = Customer.objects.create(owner=1, name="Bulk carrier")
        orthogonal = Customer.objects.create(owner=1, name="Office chairs")
        Customer.objects.create(owner=1, name="Not embedded")
        vectors = {close: unit(1.0), near: unit(3.0, 4.0), orthogonal: unit(0.0, 1.0)}
        for customer, vector in vectors.items():
            document = SearchDocument.objects.get(object_id=customer.pk)
            # Stored as unit vectors, whatever the input's length.
            self.assertTrue(store_embedding(document.pk, document.revision, vector))

        arguments = {"models": [Customer], "embedding": unit(2.0)}
        hits = find("anything", strategies=[SemanticMatch()], **arguments)
        self.assertEqual(
            [(hit.object_id, hit.tier) for hit in hits],
            [(str(close.pk), Tier.SEMANTIC), (str(near.pk), Tier.SEMANTIC)],
        )
        self.assertAlmostEqual(hits[0].score, 1.0, places=5)
        self.assertAlmostEqual(hits[1].score, 0.6, places=5)
        strict = find("anything", strategies=[SemanticMatch(min_similarity=0.9)], **arguments)
        self.assertEqual([hit.object_id for hit in strict], [str(close.pk)])
        everything = find("anything", strategies=[SemanticMatch(min_similarity=-1)], **arguments)
        self.assertEqual(len(everything), 3)

        # Without a query embedding the strategy does not take part.
        response = self.search_response(strategies=[SemanticMatch()], models=[Customer])
        self.assertEqual((response.results, response.complete), ([], True))

    def search_response(self, **arguments):
        from pgsnoop import search

        from .test_search import CONTEXT

        return search.search_response(query="anything", context=CONTEXT, **arguments)

    def test_store_embedding_ignores_unknown_documents(self):
        from pgsnoop.vector.strategies import store_embedding

        self.assertFalse(store_embedding(987654, 1, unit(1.0)))

    def test_deployment_check_reports_a_missing_extension(self):
        from pgsnoop.vector.apps import check_vector

        self.assertEqual(check_vector(None, databases=["default"]), [])
        self.assertEqual(check_vector(None), [])
        # Other PostgreSQL-free aliases are skipped.
        self.assertEqual(check_vector(None, databases=["sqlite"]), [])

        with patch("pgsnoop.vector.apps.connections", {"default": _MissingVector()}):
            (error,) = check_vector(None, databases=["default"])
        self.assertEqual(error.msg, "default is missing the vector extension.")
        self.assertIn("pgvector", error.hint)

    @override_settings(DATABASE_ROUTERS=["tests.test_vector.NoVectorRouter"])
    def test_deployment_check_skips_aliases_without_the_vector_app(self):
        from pgsnoop.vector.apps import check_vector

        with patch("pgsnoop.vector.apps.connections", {}):
            self.assertEqual(check_vector(None, databases=["sqlite"]), [])


class NoVectorRouter:
    def allow_migrate(self, db, app_label, **hints):
        return app_label != "pgsnoop_vector"


class _MissingVector:
    """A PostgreSQL connection whose database lacks the vector extension."""

    vendor = "postgresql"

    def cursor(self):
        return _NoExtensionCursor()


class _NoExtensionCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql):
        self.sql = sql

    def fetchone(self):
        return (False,)


@skipUnless(VECTOR, "pgvector integration is opt-in")
class VectorValidationTests(SimpleTestCase):
    def test_embeddings_must_be_finite_nonzero_and_of_the_model_dimension(self):
        from pgsnoop.vector.strategies import _unit_vector, store_embedding

        for embedding in (
            [1.0],
            unit(0.0),
            unit(float("nan")),
            unit(float("inf")),
            [*unit(1.0), 1.0],
        ):
            with self.subTest(length=len(embedding), first=embedding[0]):
                with self.assertRaisesMessage(ValueError, "nonzero 384-dimension"):
                    _unit_vector(embedding)
                # Validated before any query.
                with self.assertRaises(ValueError):
                    store_embedding(1, 1, embedding)
        # Large finite values are scaled before the norm, so they do not overflow.
        scaled = _unit_vector(unit(1e300, 1e300))
        self.assertAlmostEqual(scaled[0], 2**-0.5)
        self.assertAlmostEqual(scaled[1], 2**-0.5)
        self.assertEqual(_unit_vector(unit(-4.0))[0], -1.0)

    def test_semantic_match_options_are_validated(self):
        from pgsnoop.vector.strategies import SemanticMatch

        for options in (
            {"min_similarity": 1.5},
            {"min_similarity": -1.5},
            {"shortlist_factor": 0},
            {"shortlist_factor": 11},
        ):
            with self.subTest(**options), self.assertRaises(ValueError):
                SemanticMatch(**options)
        self.assertEqual(SemanticMatch().tier, Tier.SEMANTIC)
        self.assertIsNone(
            SemanticMatch().match(
                SimpleNamespace(embedding=None), None, limit=SearchOptions().max_limit
            )
        )
