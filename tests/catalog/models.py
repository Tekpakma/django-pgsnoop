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
