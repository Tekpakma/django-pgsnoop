from wagtail.models import Page

from pgsnoop import KeywordField, SearchIndex, StoredField, TextField, search


@search.register(Page)
class PublicPageIndex(SearchIndex[Page]):
    dependencies = ("locale",)

    title = TextField("title", boost=8)
    slug = KeywordField("slug")
    description = TextField("search_description")
    language = StoredField("locale__language_code")

    def scope_queryset(self, queryset, context):
        # Match wagtail.org's public search visibility policy.
        return Page.objects.using(queryset.db).live().public()
