from django.db.models import Q

from pgsnoop import KeywordField, RenderedDocument, SearchIndex, StoredField, TextField, search

from .models import Article, Contract, Customer, PrivateNote, Shipment


@search.register(Customer)
class CustomerIndex(SearchIndex[Customer]):
    dependencies = ("country__region",)
    title = TextField("name", boost=5)
    identifier = KeywordField("business_id", boost=10)
    alternate = KeywordField("alternate_id", boost=8)
    description = TextField("description")
    country = TextField("country__name", boost=3)
    country_name = StoredField("country__name")
    region = StoredField("country__region__name")

    def scope_queryset(self, queryset, context):
        principal = context.attributes.get("principal")
        if principal is None:
            return queryset.none()
        return queryset.filter(Q(owner=principal) | Q(permission__principal=principal))


@search.register(Contract)
class ContractIndex(SearchIndex[Contract]):
    title = TextField("title", boost=5)
    number = KeywordField("number")
    address = KeywordField("address", boost=9)
    priority = 1
    url_pattern = "/contracts/{object_id}"

    def scope_queryset(self, queryset, context):
        return queryset.filter(owner=context.attributes.get("principal"))


@search.register(Article)
class ArticleIndex(SearchIndex[Article]):
    synchronization = "outbox"
    dependencies = ("country__region",)
    title = TextField("name", boost=5)
    description = TextField("body")
    country = TextField("country__name")
    region = StoredField("country__region__name")

    def scope_queryset(self, queryset, context):
        return queryset.filter(owner=context.attributes.get("principal"))

    def render(self, instance):
        rendered = super().render(instance)
        return RenderedDocument(
            rendered.values, {**rendered.metadata, "length": len(instance.body)}
        )


@search.register(PrivateNote)
class NoteIndex(SearchIndex[PrivateNote]):
    title = TextField("title")


@search.register(Shipment)
class ShipmentIndex(SearchIndex[Shipment]):
    synchronization = "outbox"
    dependencies = ("supplier__country",)
    title = TextField("title", boost=5)
    supplier = TextField("supplier__name")
    country = StoredField("supplier__country__name")

    def scope_queryset(self, queryset, context):
        return queryset.filter(owner=context.attributes.get("principal"))
