"""CSV columns for regions, region schedules and events (see csv_tools)."""

from django.db import connection
from django.db.models import Q

from accounts.roles import Role, has_role

from .csv_tools import CsvSpec, RowError, fmt_bool, fmt_when, number, when, yes_no
from .models import Event, EventCategory, Region, RegionSchedule, Season


def find_region(value, column="region"):
    value = (value or "").strip()
    if not value:
        raise RowError(f"{column} is required.")
    region = Region.objects.filter(Q(code__iexact=value) | Q(name__iexact=value)).first()
    if region is None:
        raise RowError(f"Unknown region {value!r}.")
    return region


class RegionCsv(CsvSpec):
    title = "regions"
    filename = "regions.csv"
    key_help = "One row per region. Rows are matched to existing regions by code; new codes add regions."
    columns = [
        ("code", "Required. Short ID, e.g. pacific-rim. Can't be changed by import."),
        ("name", "Required. e.g. Pacific Rim."),
        ("states", "Two-letter state codes, e.g. WA, OR, ID."),
        ("order", "Number; lower comes first."),
        ("active", "yes or no. Blank: yes for new regions, unchanged for existing ones."),
        ("selectable_at_registration", "yes or no: teams can pick it. Blank: as for active."),
        ("registration_link", "Export only; ignored on import."),
    ]
    example = [["pacific-rim", "Pacific Rim", "WA, OR, ID", "5", "yes", "yes", ""]]

    def row(self, region):
        selectable = region.active and region.selectable_at_registration
        return {
            "code": region.code, "name": region.name, "states": region.states,
            "order": region.order, "active": fmt_bool(region.active),
            "selectable_at_registration": fmt_bool(region.selectable_at_registration),
            "registration_link": region.registration_url() if selectable else "",
        }

    def label(self, row):
        return row.get("name") or row.get("code", "")

    def _lock_targets(self, rows):
        if not connection.features.has_select_for_update:
            return
        # Team CSV takes region locks by PK. Match that order without reordering
        # the rows we validate and apply, including during preview.
        codes = {row["code"].lower() for _, row in rows if row.get("code")}
        list(
            Region.objects.filter(code__in=codes).order_by("pk")
            .select_for_update().values_list("pk", flat=True)
        )

    def apply(self, row):
        code = row.get("code", "").lower()
        if not code:
            raise RowError("code is required.")
        if not row.get("name"):
            raise RowError("name is required.")
        region = Region.objects.filter(code=code).first()
        created = region is None
        region = region or Region(code=code)
        region.name = row["name"]
        region.states = row.get("states", "")
        order = number(row.get("order"), column="order")
        if order is not None:
            region.order = order
        region.active = yes_no(row.get("active"), column="active", default=region.active)
        region.selectable_at_registration = yes_no(
            row.get("selectable_at_registration"), column="selectable_at_registration",
            default=region.selectable_at_registration,
        )
        region.full_clean()
        region.save()
        return region, created, []


class RegionScheduleCsv(CsvSpec):
    title = "region schedules"
    filename = "region-schedules.csv"
    key_help = (
        "One row per region and season; rows update that region's schedule. Dates are "
        "2027-01-09 23:59 in the portal's time zone (a date alone means the end of that day). "
        "Blank deadlines and rules fall back to the season and the portal defaults."
    )
    columns = [
        ("season", "Required. Season code or name, e.g. 26 or 2026–2027."),
        ("region", "Required. Region code or name."),
        ("registration_opens", "Date and time, or blank."),
        ("registration_closes", "Date and time, or blank."),
        ("roster_deadline", "Date and time, or blank (same as registration closes)."),
        ("min_competitors", "Number, or blank for the default."),
        ("max_competitors", "Number including the captain, or blank."),
        ("max_alternates", "Number, or blank."),
        ("max_graduates", "Number, or blank."),
        ("require_school_email", "yes, no, or blank for the default."),
        ("min_coaches", "Number (0 makes coaches optional), or blank."),
        ("max_coaches", "Number, or blank."),
    ]

    @property
    def example(self):
        season = Season.current()
        return [[season.code if season else "26", "western", "2026-12-15 00:00", "2027-02-27 23:59",
                 "2027-02-27 23:59", "", "8", "4", "2", "yes", "1", "2"]]

    def row(self, s):
        return {
            "season": s.season.code, "region": s.region.code,
            "registration_opens": fmt_when(s.registration_opens),
            "registration_closes": fmt_when(s.registration_closes),
            "roster_deadline": fmt_when(s.roster_deadline),
            "min_competitors": s.min_members if s.min_members is not None else "",
            "max_competitors": s.max_members if s.max_members is not None else "",
            "max_alternates": s.max_alternates if s.max_alternates is not None else "",
            "max_graduates": s.max_graduates if s.max_graduates is not None else "",
            "require_school_email": fmt_bool(s.require_school_email),
            "min_coaches": s.min_coaches if s.min_coaches is not None else "",
            "max_coaches": s.max_coaches if s.max_coaches is not None else "",
        }

    def label(self, row):
        return f"{row.get('region', '')} · {row.get('season', '')}"

    def apply(self, row):
        value = row.get("season", "")
        season = Season.objects.filter(Q(code__iexact=value) | Q(name__iexact=value)).first() if value else None
        if season is None:
            raise RowError(f"Unknown season {value!r}." if value else "season is required.")
        region = find_region(row.get("region"))
        if not has_role(self.request.user, Role.ORGANIZER, region):
            raise RowError(f"You can't edit {region}'s schedule.")
        schedule, created = RegionSchedule.objects.get_or_create(season=season, region=region)
        schedule.registration_opens = when(row.get("registration_opens"), column="registration_opens")
        schedule.registration_closes = when(row.get("registration_closes"), column="registration_closes", end_of_day=True)
        schedule.roster_deadline = when(row.get("roster_deadline"), column="roster_deadline", end_of_day=True)
        schedule.min_members = number(row.get("min_competitors"), column="min_competitors")
        schedule.max_members = number(row.get("max_competitors"), column="max_competitors")
        schedule.max_alternates = number(row.get("max_alternates"), column="max_alternates")
        schedule.max_graduates = number(row.get("max_graduates"), column="max_graduates")
        schedule.require_school_email = yes_no(
            row.get("require_school_email"), column="require_school_email", allow_blank=True
        )
        schedule.min_coaches = number(row.get("min_coaches"), column="min_coaches")
        schedule.max_coaches = number(row.get("max_coaches"), column="max_coaches")
        schedule.full_clean()
        schedule.save()
        return schedule, created, []


class EventCsv(CsvSpec):
    title = "events"
    filename = "events.csv"
    key_help = (
        "One row per event. Keep the id from an export to update that event; leave id blank to "
        "add one. Dates are 2027-03-26 or 2027-03-26 09:00 in the portal's time zone. "
        "For linked competitions, title, category, start and end dates, and regions are managed "
        "on the competition, not through this import."
    )
    columns = [
        ("id", "Blank to add an event; an exported id to update it."),
        ("title", "Required."),
        ("category", "Category name, e.g. Regional, Qualifier, Wildcard, Invitational. Blank for none."),
        ("starts_at", "Required. Date, or date and time."),
        ("ends_at", "Date, or date and time. Blank for none."),
        ("all_day", "yes or no (default yes): show dates only."),
        ("location", "e.g. Online, or a venue."),
        ("region", "One region code or name; blank for all regions. Exports list every region "
                   "(separated by ;), but import uses only the first: add others in the admin."),
        ("summary", "One or two sentences for the listing."),
        ("body", "Markdown for the event's own page."),
        ("link_url", "Optional button link."),
        ("link_label", "Button text (default: More information)."),
        ("published", "yes or no. Blank: yes for new events, unchanged for existing ones."),
        ("featured", "yes or no: also on the home page. Blank: no / unchanged."),
    ]
    example = [["", "WRCCDC Regionals", "Regional", "2027-04-16", "2027-04-18", "yes", "",
                "western", "", "", "", "", "yes", "yes"]]

    def queryset(self):
        return super().queryset().select_related("category").prefetch_related("regions")

    def row(self, e):
        return {
            "id": e.pk, "title": e.title, "category": e.category.name if e.category else "",
            "starts_at": fmt_when(e.starts_at),
            "ends_at": fmt_when(e.ends_at),
            "all_day": fmt_bool(e.all_day), "location": e.location,
            "region": "; ".join(r.code for r in e.regions.all()),
            "summary": e.summary, "body": e.body, "link_url": e.link_url,
            "link_label": e.link_label, "published": fmt_bool(e.is_published),
            "featured": fmt_bool(e.is_featured),
        }

    def label(self, row):
        return f"{row.get('title', '')} ({row.get('starts_at', '')})"

    def apply(self, row):
        warnings = []
        event = None
        if row.get("id"):
            event = Event.objects.select_related("competition").filter(pk=number(row["id"], column="id")).first()
            if event is None:
                raise RowError(f"No event with id {row['id']}. Leave id blank to add it.")
        created = event is None
        competition = event.linked_competition if event is not None else None
        event = event or Event()
        if competition is None:
            if not row.get("title"):
                raise RowError("title is required.")
            event.title = row["title"]
            name = row.get("category", "")
            event.category = EventCategory.objects.filter(name__iexact=name).first() if name else None
            if name and event.category is None:
                raise RowError(f"Unknown category {name!r}. Add it under Event categories first.")
            event.starts_at = when(row.get("starts_at"), column="starts_at")
            if event.starts_at is None:
                raise RowError("starts_at is required.")
            event.ends_at = when(row.get("ends_at"), column="ends_at", end_of_day=True)
        event.all_day = yes_no(row.get("all_day"), column="all_day", default=True if created else event.all_day)
        for column in ("location", "summary", "body", "link_url"):
            setattr(event, column, row.get(column, ""))
        event.link_label = row.get("link_label") or "More information"
        event.is_published = yes_no(row.get("published"), column="published",
                                    default=True if created else event.is_published)
        event.is_featured = yes_no(row.get("featured"), column="featured",
                                   default=False if created else event.is_featured)
        event.full_clean()

        if competition is not None:
            event.save(update_fields=[
                "all_day", "location", "summary", "body", "link_url", "link_label",
                "is_published", "is_featured", "updated_at",
            ])
            warnings.append(f"This is {competition}'s calendar entry: its title, dates, category and regions "
                            "come from the competition, so only the other columns were used.")
            return event, created, warnings

        event.save()
        codes = [c.strip() for c in row.get("region", "").replace(",", ";").split(";") if c.strip()]
        regions = [find_region(c) for c in codes]
        if not created and {r.pk for r in regions} == set(event.regions.values_list("pk", flat=True)):
            return event, created, warnings  # regions unchanged
        if len(regions) > 1:
            warnings.append(f"Uses only the first region ({regions[0]}); add the others in the admin.")
        event.regions.set(regions[:1])
        return event, created, warnings
