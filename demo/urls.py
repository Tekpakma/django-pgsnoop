from django.urls import path

from . import views

urlpatterns = [
    path("", views.playground, name="playground"),
    path("api/search/", views.search_results, name="playground-search"),
]
