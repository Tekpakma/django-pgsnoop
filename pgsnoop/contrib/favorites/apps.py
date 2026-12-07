from django.apps import AppConfig


class FavoritesConfig(AppConfig):
    name = "pgsnoop.contrib.favorites"
    label = "pgsnoop_favorites"
    verbose_name = "Search favourites"
    default_auto_field = "django.db.models.BigAutoField"
