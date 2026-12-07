"""Search favourites: validation, order, current data and visibility."""

from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser, User
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase, override_settings

from pgsnoop import ProviderHit, SearchContext, Tier, search
from pgsnoop.contrib.favorites import (
    Favorite,
    afavorites,
    asave_favorites,
    favorites,
    save_favorites,
)
from pgsnoop.contrib.favorites.models import SearchFavorite

from .catalog.models import Contract, Customer

CONTEXT = SearchContext(attributes={"principal": 1})


class Pages:
    key = "pages"
    tier = Tier.TITLE
    deferred = False

    def search(self, query, context, *, limit):
        yield ProviderHit("settings", "Settings")


@override_settings(PGSNOOP_FAVORITES={"targets": ["page"]})
class FavoriteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username="ada")
        cls.mine = Customer.objects.create(name="Northwind", business_id="NW-1", owner=1)
        cls.hidden = Customer.objects.create(name="Contoso", business_id="CO-1", owner=2)
        cls.contract = Contract.objects.create(title="Support", number="C-7", owner=1)

    def test_favorites_come_back_in_saved_order_with_current_data(self):
        save_favorites(
            self.user,
            [
                ("page", "/monitoring"),
                ("catalog.contract", str(self.contract.pk)),
                ("catalog.customer", str(self.mine.pk)),
            ],
        )
        Customer.objects.filter(pk=self.mine.pk).update(name="Northwind Traders")
        listed = favorites(self.user, context=CONTEXT)
        self.assertEqual(
            [(favorite.target, favorite.object_id) for favorite in listed],
            [
                ("page", "/monitoring"),
                ("catalog.contract", str(self.contract.pk)),
                ("catalog.customer", str(self.mine.pk)),
            ],
        )
        self.assertIsNone(listed[0].result)
        self.assertEqual(listed[2].result.title, "Northwind Traders")
        self.assertEqual(
            listed[2].as_dict(),
            {
                "target": "catalog.customer",
                "object_id": str(self.mine.pk),
                "result": listed[2].result.as_dict(),
            },
        )

    def test_hidden_deleted_and_unregistered_favorites_are_left_out_but_stay_saved(self):
        doomed = Customer.objects.create(name="Gone", business_id="GO-1", owner=1)
        save_favorites(
            self.user,
            [
                ("catalog.customer", str(self.hidden.pk)),
                ("catalog.customer", str(doomed.pk)),
                ("catalog.customer", "not-a-number"),
                ("page", "/ops"),
            ],
        )
        doomed.delete()
        with override_settings(PGSNOOP_FAVORITES={}):
            self.assertEqual(favorites(self.user, context=CONTEXT), [])
        self.assertEqual(favorites(self.user, context=CONTEXT), [Favorite("page", "/ops")])
        self.assertEqual(SearchFavorite.objects.filter(user=self.user).count(), 4)
        other = SearchContext(attributes={"principal": 2})
        self.assertEqual(
            [favorite.object_id for favorite in favorites(self.user, context=other)],
            [str(self.hidden.pk), "/ops"],
        )

    def test_saving_replaces_the_list(self):
        save_favorites(self.user, [("page", "/a"), ("page", "/b")])
        save_favorites(self.user, [("page", "/b")])
        self.assertEqual(favorites(self.user, context=CONTEXT), [Favorite("page", "/b")])
        save_favorites(self.user, [])
        self.assertEqual(favorites(self.user, context=CONTEXT), [])

    def test_invalid_favorites_are_rejected_and_nothing_changes(self):
        save_favorites(self.user, [("page", "/kept")])
        for references, message in (
            ([("catalog.unknown", "1")], "Unknown favourite target 'catalog.unknown'."),
            ([("Catalog.Customer", "1")], "Unknown favourite target 'Catalog.Customer'."),
            ([("page", "")], "Object IDs have 1 to 255 characters."),
            ([("page", "x" * 256)], "Object IDs have 1 to 255 characters."),
            ([("page", 1)], "A favourite is a pair of strings: target and object ID."),
            ([("page", "/a"), ("page", "/a")], "Favourites must not repeat."),
            ([("page", str(number)) for number in range(51)], "Save at most 50 favourites."),
        ):
            with self.subTest(message=message), self.assertRaises(ValidationError) as caught:
                save_favorites(self.user, references)
            self.assertEqual(caught.exception.messages, [message])
        self.assertEqual(favorites(self.user, context=CONTEXT), [Favorite("page", "/kept")])

    def test_provider_keys_are_targets(self):
        with patch.dict(search.providers, {"pages": Pages()}):
            save_favorites(self.user, [("pages", "settings")])
            self.assertEqual(favorites(self.user, context=CONTEXT), [Favorite("pages", "settings")])

    def test_favorites_belong_to_authenticated_users(self):
        for user in (None, AnonymousUser()):
            with self.subTest(user=user), self.assertRaises(ValueError):
                favorites(user, context=CONTEXT)

    def test_users_have_their_own_favorites(self):
        other = User.objects.create(username="grace")
        save_favorites(self.user, [("page", "/a")])
        save_favorites(other, [("page", "/b")])
        self.assertEqual(favorites(self.user, context=CONTEXT), [Favorite("page", "/a")])
        other.delete()
        self.assertFalse(SearchFavorite.objects.exclude(user=self.user).exists())

    def test_async_variants_match(self):
        async_to_sync(asave_favorites)(
            self.user, [("catalog.customer", str(self.mine.pk)), ("page", "/a")]
        )
        self.assertEqual(
            async_to_sync(afavorites)(self.user, context=CONTEXT),
            favorites(self.user, context=CONTEXT),
        )

    def test_options_are_checked(self):
        for options in ({"max": 0}, {"max": 201}, {"max": "5"}, {"limit": 5}):
            with (
                self.subTest(options=options),
                override_settings(PGSNOOP_FAVORITES=options),
                self.assertRaises(ImproperlyConfigured),
            ):
                save_favorites(self.user, [])
        with override_settings(PGSNOOP_FAVORITES={"max": 1, "targets": ["page"]}):
            with self.assertRaises(ValidationError):
                save_favorites(self.user, [("page", "/a"), ("page", "/b")])
