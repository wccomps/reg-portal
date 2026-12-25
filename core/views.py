from urllib.parse import urlencode

import nh3
from django.conf import settings
from django.core.paginator import Paginator
from django.core.validators import slug_re
from django.db.models import Q
from django.http import QueryDict
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render

from accounts.roles import is_staff_member
from core.markdown import render_markdown
from core.models import Event, EventCategory, PortalSettings, Region, Season, site_url
from core.rules import registration_available


def home(request):
    if request.user.is_authenticated:
        if is_staff_member(request.user):
            return redirect("staff:home")  # sends Viewers and up on to the admin portal
        return redirect("teams:dashboard")
    portal = PortalSettings.load()
    season = Season.current()
    events = []
    if portal.home_events_count:
        events = _public_events().defer("body").filter(is_featured=True).upcoming()[: portal.home_events_count]
    return render(
        request,
        "home.html",
        {"registration_available": registration_available(season), "events": events,
         "intro": home_intro(portal.home_intro, season)},
    )


def privacy(request):
    portal = PortalSettings.load()
    contact = portal.privacy_contact_email or portal.staff_notification_email
    fields = {
        "organization": portal.organization_name,
        "contact": f"[{contact}](mailto:{contact})" if contact else "the competition organizers",
        "site": settings.SITE_NAME,
        "updated": portal.privacy_policy_updated.strftime("%B %-d, %Y"),
    }
    text = portal.privacy_policy
    for key, value in fields.items():
        if key != "contact":
            value = nh3.clean_text(value)
        text = text.replace("{{" + key + "}}", value)
    return render(request, "privacy.html", {"body": render_markdown(text)})


def home_intro(text, season):
    """The home page intro, with {{season}} filled in (escaped, like payment pages)."""
    if not text.strip():
        return ""
    text = text.replace("{{season}}", nh3.clean_text(season.name) if season else "")
    return render_markdown(text)


def _public_events():
    return Event.objects.published().select_related("category").prefetch_related("regions")


def _leads_to(region):
    """Ids of competitions above any competition held in `region`."""
    from competitions.models import Competition

    ids = set()
    for path in Competition.objects.filter(regions=region).order_by().values_list("tree_path", flat=True):
        ids.update(int(part) for part in path.split("/")[:-1])
    return ids


def filtered_events(region=None, category=None):
    """Public events as the calendar shows them for `region` and `category` (None: all).

    Events with no regions apply to everyone. A region also sees the competitions it leads to:
    Western sees National CCDC, which WRCCDC Regionals is part of.
    """
    events = _public_events()
    if region:
        events = events.filter(
            Q(regions=region) | Q(regions__isnull=True) | Q(competition__in=_leads_to(region))
        ).distinct()
    if category:
        events = events.filter(category=category)
    return events


def feed_links(region=None, category=None):
    """Absolute subscribe links for the calendar feeds with these filters."""
    query = {k: v for k, v in (("region", region and region.code), ("category", category and category.pk)) if v}
    ics = site_url() + reverse("events_ics", query=query or None)
    webcal = "webcal://" + ics.split("://", 1)[1]
    return {
        "ics": ics,
        "webcal": webcal,
        "google": "https://calendar.google.com/calendar/render?" + urlencode({"cid": webcal}),
        "rss": site_url() + reverse("events_rss", query=query or None),
    }


def _event_number(value):
    try:
        number = int(value)
    except ValueError:
        return None
    return number if 0 < number <= 2**63 - 1 else None  # BigAutoField range


def _event_filters(query):
    """Carry only calendar parameters. Resolve them against the listing's options."""
    filters = QueryDict(mutable=True)
    if query.get("when") == "past":
        filters["when"] = "past"
    if slug_re.fullmatch(code := query.get("region", "")):
        filters["region"] = code
    if category_id := _event_number(query.get("category", "")):
        filters["category"] = str(category_id)
    return filters


def event_list(request):
    portal = PortalSettings.load()
    filters = _event_filters(request.GET)
    regions = Region.objects.filter(active=True)
    categories = EventCategory.objects.all()
    region = category = None
    if code := filters.get("region"):
        region = next((r for r in regions if r.code == code), None)
        if not region:
            del filters["region"]
    if category_id := filters.get("category"):
        category = next((c for c in categories if str(c.pk) == category_id), None)
        if not category:
            del filters["category"]
    show_past = "when" in filters
    events = filtered_events(region, category).defer("body")

    page = None
    if show_past:
        paginator = Paginator(events.past().order_by("-starts_at", "-pk"), 20)
        page = paginator.get_page(_event_number(request.GET.get("page", "")) or 1)
        events = page.object_list
        if page.number > 1:
            filters["page"] = str(page.number)
    else:
        events = events.upcoming()

    return render(
        request,
        "events/list.html",
        {
            "events": events,
            "title": "Past events" if show_past else portal.events_page_title,
            "intro": render_markdown(portal.events_intro) if portal.events_intro and not show_past else "",
            "show_past": show_past,
            "page": page,
            "calendar_query": filters,
            "regions": regions,
            "categories": categories,
            "selected_region": region,
            "selected_category": category,
            "feeds": feed_links(region, category),
            "region_feeds": [(r, feed_links(r)) for r in regions],
        },
    )


def event_detail(request, pk):
    event = get_object_or_404(
        _public_events().select_related("competition__parent__calendar_event")
        .defer("competition__parent__calendar_event__body"),
        pk=pk,
    )
    competition = event.linked_competition
    part_of, includes = None, ()
    if competition is not None:
        # Show this competition's place in the tree only as far as entries are public.
        parent_event = competition.parent.calendar_event if competition.parent_id else None
        if parent_event is not None and parent_event.is_published:
            part_of = parent_event
        includes = (
            Event.objects.published().filter(competition__parent=competition)
            .only("title", "starts_at", "ends_at", "all_day").order_by("starts_at", "pk")
        )
    calendar_query = _event_filters(request.GET)
    show_past = "when" in calendar_query
    if show_past and (page := _event_number(request.GET.get("page", ""))) and page > 1:
        calendar_query["page"] = str(page)
    return render(
        request,
        "events/detail.html",
        {
            "event": event,
            "body": render_markdown(event.body) if event.body else "",
            "part_of": part_of,
            "includes": includes,
            "show_past": show_past,
            "calendar_query": calendar_query,
        },
    )
