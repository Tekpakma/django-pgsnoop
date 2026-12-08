from django.db.models import Q

from pgsnoop import (
    AccessKey,
    KeywordField,
    RenderedDocument,
    SearchIndex,
    StoredField,
    TextField,
    search,
)

from .models import (
    Address,
    Article,
    Contract,
    Customer,
    Network,
    Pool,
    PrivateNote,
    Server,
    Shipment,
    Subnet,
    VirtualAddress,
)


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


class GroupScoped(SearchIndex):
    """Visible to members of the object's group: `groups` lists the member's groups, None
    allows every group. `group` optionally narrows the search to one of them."""

    group_paths: tuple[str, ...] = ()
    group: AccessKey

    def scope_queryset(self, queryset, context):
        groups = context.attributes.get("groups", ())
        if groups is None:
            return queryset
        allowed = Q(pk__in=[])
        for path in self.group_paths:
            allowed |= Q(**{f"{path}__in": groups})
        return queryset.filter(allowed)

    def access_keys(self, context):
        groups = context.attributes.get("groups", ())
        return None if groups is None else {self.group.key(pk) for pk in groups}

    def required_access_keys(self, context):
        chosen = context.attributes.get("group")
        return () if chosen is None else {self.group.key(chosen)}


@search.register(Network)
class NetworkIndex(GroupScoped):
    title = TextField("name", boost=5)
    group = AccessKey("group_id")
    group_paths = ("group",)


@search.register(Subnet)
class SubnetIndex(GroupScoped):
    dependencies = ("network",)
    title = TextField("name", boost=5)
    group = AccessKey("network__group_id")
    group_paths = ("network__group",)


@search.register(Server)
class ServerIndex(GroupScoped):
    dependencies = ("stack",)
    title = TextField("name", boost=5)
    stack_name = StoredField("stack__name")
    group = AccessKey("stack__group_id")
    stack = AccessKey("stack_id")
    group_paths = ("stack__group",)


@search.register(Address)
class AddressIndex(GroupScoped):
    dependencies = ("server__stack", "subnet__network")
    title = TextField("address", boost=5)
    identifier = KeywordField("address", boost=10)
    server = TextField("server__name")
    group = AccessKey("server__stack__group_id", "subnet__network__group_id")
    stack = AccessKey("server__stack_id")
    group_paths = ("server__stack__group", "subnet__network__group")


@search.register(Pool)
class PoolIndex(GroupScoped):
    dependencies = ("subnet__network",)
    title = TextField("name", boost=5)
    group = AccessKey("subnet__network__group_id")
    group_paths = ("subnet__network__group",)


@search.register(VirtualAddress)
class VirtualAddressIndex(GroupScoped):
    synchronization = "outbox"
    dependencies = ("pool__subnet__network",)
    title = TextField("name", boost=5)
    group = AccessKey("pool__subnet__network__group_id")
    group_paths = ("pool__subnet__network__group",)
