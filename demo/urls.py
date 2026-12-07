from django.urls import path

from . import views

urlpatterns = [
    path("", views.playground, name="playground"),
    path("help", views.playground, name="playground-help"),
    path("shipments/manifest", views.playground, name="playground-manifest"),
    path("api/search/", views.search_results, name="playground-search"),
    path("api/search/favourites/", views.favourites, name="playground-favourites"),
    path("api/search/ask/", views.ask_ai, name="playground-ask"),
    path("api/shipments/manifest/", views.shipment_manifest, name="playground-manifest-data"),
]
