# Favourites

`pgsnoop.contrib.favorites` stores the objects a user marks as favourites, for example with a star in a command palette, and lists them in their saved order with current titles and metadata. Listing runs through [`lookup()`](search.md), so a favourite is only returned while the user may see the object.

## Setup

Add the app after `pgsnoop` and migrate:

```python
INSTALLED_APPS = [
    # ...
    "django.contrib.auth",
    "pgsnoop",
    "pgsnoop.contrib.favorites",
]

PGSNOOP_FAVORITES = {
    "max": 50,  # favourites per user, 1 to 200
    "targets": ["page"],  # extra targets besides registered models and providers
}
```

The app creates one table, `pgsnoop_favorites_searchfavorite`, with a foreign key to `AUTH_USER_MODEL`; a user's favourites are deleted with the user. Unlike the search tables it is an ordinary table on every database. Listing model favourites needs PostgreSQL, like search.

## Saving and listing

A favourite is a `(target, object_id)` pair of strings. The target is one of:

- a registered model label such as `"customers.customer"`,
- the key of a registered [provider](providers.md),
- a name from `PGSNOOP_FAVORITES["targets"]`, for example `"page"` for application routes.

```python
from pgsnoop.contrib.favorites import favorites, save_favorites

save_favorites(request.user, [("customers.customer", "42"), ("page", "/monitoring")])

for favorite in favorites(request.user, context=context):
    favorite.target, favorite.object_id  # as saved
    favorite.result  # the current SearchResult of a model favourite, None otherwise
```

`save_favorites()` replaces the user's whole list in the given order, which also covers reordering and removing. It raises `ValidationError` for an unknown target, an empty object ID or one longer than 255 characters, a repeated favourite, or more than `max` favourites, and then leaves the saved list unchanged. It does not check whether the user may see the objects; that happens when listing.

`favorites()` returns the saved favourites in order:

- Model favourites carry their current `SearchResult`. Objects the context may not see, deleted objects, and IDs that match no indexed object are left out, but stay saved, so a favourite returns when access is granted again.
- Provider and extra targets come back as saved, without a result.
- Favourites whose target is no longer registered or allowed are left out.

`Favorite.as_dict()` serializes a favourite with its result, for a JSON response. The async variants `afavorites()` and `asave_favorites()` take the same arguments.

A REST view in an application can be this small:

```python
class SearchFavoritesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        listed = favorites(request.user, context=search_context(request))
        return Response([favorite.as_dict() for favorite in listed])

    def put(self, request):
        try:
            save_favorites(request.user, [(item["target"], item["object_id"]) for item in request.data])
        except (KeyError, TypeError, ValidationError) as error:
            raise DRFValidationError(str(error)) from None
        return self.get(request)
```
