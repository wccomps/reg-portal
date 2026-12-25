"""Subscribable feeds of the public calendar: iCalendar, RSS, and one event as an .ics download.

Both feeds take the calendar page's filters: ?region=<code> and ?category=<id>. An unknown or
inactive region, or an unknown category, is a 404 rather than an empty feed. They list the same
published events the calendar does, past and upcoming, so subscribers keep past entries.
"""

from django.conf import settings
from django.contrib.syndication.views import Feed
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.http import require_safe

from core import ical
from core.models import EventCategory, Region, site_url
from core.templatetags.events import event_when
from core.views import _event_number, _public_events, filtered_events

RSS_ITEMS = 100


def feed_filters(query):
    """(region, category) from ?region= and ?category=. Blank means all; unknown is a 404."""
    region = category = None
    if code := query.get("region", ""):
        region = Region.objects.filter(active=True, code=code).first()
        if region is None:
            raise Http404("No such region.")
    if value := query.get("category", ""):
        number = _event_number(value)
        category = EventCategory.objects.filter(pk=number).first() if number else None
        if category is None:
            raise Http404("No such event type.")
    return region, category


def _query(region, category):
    return {k: v for k, v in (("region", region and region.code), ("category", category and category.pk)) if v} or None


def feed_title(region, category):
    parts = [f"{settings.SITE_NAME} events"]
    parts += [str(x) for x in (region, category) if x]
    return " · ".join(parts)


def _ics_response(body, filename, *, download):
    response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
    disposition = "attachment" if download else "inline"
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    return response


@require_safe
def calendar_feed(request):
    region, category = feed_filters(request.GET)
    events = filtered_events(region, category).order_by("starts_at", "pk")
    name = "-".join(x for x in ("events", region and region.code, category and slugify(category.name)) if x)
    return _ics_response(ical.calendar(events, feed_title(region, category)), f"{name}.ics", download=False)


@require_safe
def event_ics(request, pk):
    event = get_object_or_404(_public_events(), pk=pk)
    filename = f"{slugify(event.title) or 'event'}.ics"
    return _ics_response(ical.calendar([event]), filename, download=True)


class EventsRssFeed(Feed):
    """The calendar as RSS, newest start first. Links use the portal's base URL."""

    def get_object(self, request):
        return feed_filters(request.GET)

    def title(self, obj):
        return feed_title(*obj)

    def link(self, obj):
        return site_url() + reverse("event_list", query=_query(*obj))

    def feed_url(self, obj):
        return site_url() + reverse("events_rss", query=_query(*obj))

    def description(self, obj):
        return f"Competition dates, deadlines and information sessions from {settings.SITE_NAME}."

    def items(self, obj):
        return filtered_events(*obj).defer("body").order_by("-starts_at", "-pk")[:RSS_ITEMS]

    def item_title(self, item):
        # Feed readers list titles and the publish date (when the event was added), not the event's date.
        return f"{item.title} · {event_when(item)}"

    def item_description(self, item):
        when = event_when(item) + (f" · {item.location}" if item.location else "")
        return f"{when}\n\n{item.summary}" if item.summary else when

    def item_link(self, item):
        return site_url() + reverse("event_detail", args=[item.pk])

    def item_guid(self, item):
        return ical.uid(item)

    item_guid_is_permalink = False

    def item_pubdate(self, item):
        return item.created_at

    def item_updateddate(self, item):
        return item.updated_at

    def item_categories(self, item):
        names = [item.category.name] if item.category else []
        return names + [r.name for r in item.regions.all()]
