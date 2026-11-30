from unittest import skipUnless

from django.apps import apps
from django.test import TestCase

from pgsnoop.models import SearchDocument

from .catalog.models import Customer
from .test_search import find


@skipUnless(apps.is_installed("pgsnoop.vector"), "pgvector integration is opt-in")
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
