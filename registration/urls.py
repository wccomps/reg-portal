from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from core import feeds as core_feeds
from core import views as core_views

urlpatterns = [
    path("", core_views.home, name="home"),
    path("events/", core_views.event_list, name="event_list"),
    path("privacy/", core_views.privacy, name="privacy"),
    path("events/<int:pk>/", core_views.event_detail, name="event_detail"),
    path("events/<int:pk>/event.ics", core_feeds.event_ics, name="event_ics"),
    path("events/feed.ics", core_feeds.calendar_feed, name="events_ics"),
    path("events/feed.rss", core_feeds.EventsRssFeed(), name="events_rss"),
    path("", include("accounts.urls")),
    path("", include("teams.urls")),
    path("", include("documents.urls")),
    path("", include("competitions.urls")),
    path("staff/", include("teams.staff_urls")),
    # The Teams app has one page that matters, so skip Django's app index.
    path("admin/teams/", RedirectView.as_view(pattern_name="admin:teams_team_changelist", query_string=True)),
    path("admin/", admin.site.urls),
]

if settings.OIDC_ENABLED:
    urlpatterns.append(path("oidc/", include("mozilla_django_oidc.urls")))
