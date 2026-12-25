"""iCalendar (RFC 5545) output for the public calendar: the subscription feed and single-event downloads.

Small on purpose: VCALENDAR with VEVENTs only. Timed events are written in UTC, so no VTIMEZONE
is needed; all-day events are DATE values in the portal's time zone (TIME_ZONE), the same days
the calendar page shows.
"""

from datetime import UTC, timedelta
from urllib.parse import urlsplit

from django.urls import reverse
from django.utils import timezone

from core.models import site_url

PRODID = "-//CIRCUS registration portal//Competition calendar//EN"


def escape_text(value):
    """A TEXT value: backslash, semicolon, comma and newlines escaped (RFC 5545 3.3.11)."""
    value = str(value).replace("\r\n", "\n").replace("\r", "\n")
    for char, escaped in (("\\", "\\\\"), (";", "\\;"), (",", "\\,"), ("\n", "\\n")):
        value = value.replace(char, escaped)
    return value


def fold(line):
    """Fold a content line at 75 octets, never inside a UTF-8 character (RFC 5545 3.1)."""
    parts, current, size = [], [], 0
    limit = 75
    for char in line:
        width = len(char.encode())
        if size + width > limit:
            parts.append("".join(current))
            current, size, limit = [], 0, 74  # continuation lines start with a space
        current.append(char)
        size += width
    parts.append("".join(current))
    return "\r\n ".join(parts)


def _utc(value):
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _date(value):
    return value.strftime("%Y%m%d")


def uid(event):
    """Stable per event, so a changed event replaces the old copy in subscribers' calendars."""
    return f"event-{event.pk}@{urlsplit(site_url()).hostname or 'localhost'}"


def event_lines(event):
    base = site_url()
    page = base + reverse("event_detail", args=[event.pk])
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid(event)}",
        # No METHOD, so DTSTAMP is when the event last changed (RFC 5545 3.8.7.2).
        f"DTSTAMP:{_utc(event.updated_at)}",
        f"CREATED:{_utc(event.created_at)}",
        f"LAST-MODIFIED:{_utc(event.updated_at)}",
    ]
    if event.all_day:
        start = timezone.localdate(event.starts_at)
        end = timezone.localdate(event.ends_at) if event.ends_at else start
        lines += [
            f"DTSTART;VALUE=DATE:{_date(start)}",
            f"DTEND;VALUE=DATE:{_date(max(end, start) + timedelta(days=1))}",  # DTEND is exclusive
        ]
    else:
        lines.append(f"DTSTART:{_utc(event.starts_at)}")
        if event.ends_at:
            lines.append(f"DTEND:{_utc(event.ends_at)}")
    lines.append(f"SUMMARY:{escape_text(event.title)}")
    description = [event.summary] if event.summary else []
    if event.link_url:
        description.append(f"{event.link_label or 'More information'}: {event.link_url}")
    description.append(f"Details: {page}")
    lines.append(f"DESCRIPTION:{escape_text(chr(10).join(description))}")
    if event.location:
        lines.append(f"LOCATION:{escape_text(event.location)}")
    if event.category:
        lines.append(f"CATEGORIES:{escape_text(event.category.name)}")
    lines += [f"URL:{page}", "TRANSP:TRANSPARENT", "END:VEVENT"]
    return lines


def calendar(events, name=None):
    """A VCALENDAR. With a name it's a subscription feed, with a refresh interval; without, a one-off import."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN"]
    if name:
        lines += [
            f"NAME:{escape_text(name)}",
            f"X-WR-CALNAME:{escape_text(name)}",
            "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
            "X-PUBLISHED-TTL:PT6H",
        ]
    for event in events:
        lines += event_lines(event)
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)
