from django.conf import settings
from django.db import models


class SearchFavorite(models.Model):
    """One saved favourite: a registered model's object, or an ID under another allowed target."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    target = models.CharField(max_length=100)
    object_id = models.CharField(max_length=255)
    position = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "target", "object_id"], name="pgsnoop_favorite_uq"
            ),
        ]
        indexes = [models.Index(fields=["user", "position"], name="pgsnoop_favorite_order")]
