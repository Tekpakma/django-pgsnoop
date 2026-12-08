from uuid import uuid4

from django.db import models


class Region(models.Model):
    name = models.CharField(max_length=100)


class Country(models.Model):
    name = models.CharField(max_length=100)
    region = models.ForeignKey(Region, null=True, on_delete=models.SET_NULL)


class Customer(models.Model):
    owner = models.IntegerField(db_index=True)
    name = models.CharField(max_length=200)
    business_id = models.CharField(max_length=80)
    alternate_id = models.CharField(max_length=80, blank=True)
    description = models.TextField(blank=True)
    country = models.ForeignKey(Country, null=True, on_delete=models.SET_NULL)


class Contract(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4)
    owner = models.IntegerField(db_index=True)
    title = models.CharField(max_length=200)
    number = models.CharField(max_length=80)
    address = models.GenericIPAddressField(null=True, blank=True)


class Permission(models.Model):
    principal = models.IntegerField()
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["principal", "customer"], name="catalog_permission_uq"),
        ]


class Article(models.Model):
    owner = models.IntegerField(db_index=True)
    name = models.CharField(max_length=200)
    body = models.TextField()
    country = models.ForeignKey(Country, null=True, on_delete=models.SET_NULL)


class PrivateNote(models.Model):
    title = models.CharField(max_length=200)


class Supplier(models.Model):
    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=100)
    country = models.ForeignKey(Country, null=True, on_delete=models.SET_NULL)


class Shipment(models.Model):
    owner = models.IntegerField(db_index=True)
    title = models.CharField(max_length=200)
    # References a unique column other than the primary key.
    supplier = models.ForeignKey(Supplier, to_field="code", null=True, on_delete=models.SET_NULL)


# Objects belong to groups through foreign key paths of different lengths, as in an
# inventory where users see the objects of the groups they are members of.
class Group(models.Model):
    name = models.CharField(max_length=100)


class Network(models.Model):
    name = models.CharField(max_length=100)
    group = models.ForeignKey(Group, on_delete=models.CASCADE)


class Subnet(models.Model):
    name = models.CharField(max_length=100)
    network = models.ForeignKey(Network, on_delete=models.CASCADE)


class Stack(models.Model):
    name = models.CharField(max_length=100)
    group = models.ForeignKey(Group, on_delete=models.CASCADE)


class Server(models.Model):
    name = models.CharField(max_length=100)
    stack = models.ForeignKey(Stack, on_delete=models.CASCADE)


class Address(models.Model):
    address = models.CharField(max_length=64)
    server = models.ForeignKey(Server, null=True, on_delete=models.SET_NULL)
    subnet = models.ForeignKey(Subnet, null=True, on_delete=models.SET_NULL)


class Pool(models.Model):
    name = models.CharField(max_length=100)
    subnet = models.ForeignKey(Subnet, on_delete=models.CASCADE)


class VirtualAddress(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4)
    name = models.CharField(max_length=100)
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE)
