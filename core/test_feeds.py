from datetime import datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from competitions.models import Competition
from core import ical
from core.models import Event, EventCategory, Region

PACIFIC = ZoneInfo("America/Los_Angeles")


def make(title, start, end=None, *, regions=(), **extra):
    extra.setdefault("is_published", True)
    event = Event.objects.create(title=title, starts_at=start, ends_at=end, **extra)
    event.regions.set(regions)
    return event


def unfold(body):
    return body.replace("\r\n ", "")


def vevents(body):
    """Each VEVENT as {property line name: value}, from an unfolded body."""
    events, current = [], None
    for line in unfold(body).split("\r\n"):
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            events.append(current)
            current = None
        elif current is not None:
            name, _, value = line.partition(":")
            current[name] = value
    return events


@override_settings(SITE_URL="https://portal.example", TIME_ZONE="America/Los_Angeles")
class FeedTestCase(TestCase):
    def setUp(self):
        cache.clear()  # site_url() caches the base URL
        Competition.objects.update(calendar_event=None)
        Event.objects.all().delete()  # start without the seeded CCDC calendar
        self.west = Region.objects.get(code="western")
        self.east = Region.objects.get(code="northeast")

    def ics(self, **query):
        response = self.client.get(reverse("events_ics"), query)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        return response.content.decode()


class ICalWriterTests(TestCase):
    def test_escapes_text(self):
        self.assertEqual(ical.escape_text("a\\b; c, d\r\ne\nf"), "a\\\\b\\; c\\, d\\ne\\nf")

    def test_folds_at_75_octets_without_splitting_characters(self):
        line = "SUMMARY:" + "é" * 100
        folded = ical.fold(line)
        parts = folded.split("\r\n")
        self.assertTrue(all(len(p.encode()) <= 75 for p in parts))
        self.assertTrue(all(p.startswith(" ") for p in parts[1:]))
        self.assertEqual(unfold(folded), line)
        self.assertEqual(ical.fold("SHORT:x"), "SHORT:x")


class CalendarFeedTests(FeedTestCase):
    def test_feed_lists_public_events_with_stable_uids(self):
        published = make("WRCCDC Regionals", datetime(2027, 3, 13, tzinfo=PACIFIC))
        make("Staff planning", datetime(2027, 3, 1, tzinfo=PACIFIC), is_published=False)

        body = self.ics()
        self.assertTrue(body.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"))
        self.assertTrue(body.endswith("END:VCALENDAR\r\n"))
        self.assertNotIn("\n", body.replace("\r\n", ""))  # CRLF only
        self.assertNotIn("Staff planning", body)
        [event] = vevents(body)
        self.assertEqual(event["UID"], f"event-{published.pk}@portal.example")
        self.assertEqual(event["URL"], f"https://portal.example/events/{published.pk}/")
        stamp = published.updated_at.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
        self.assertEqual((event["DTSTAMP"], event["LAST-MODIFIED"]), (stamp, stamp))

        # An edit keeps the UID and moves LAST-MODIFIED, so calendars replace the old copy.
        published.title = "WRCCDC Regionals (moved)"
        published.save()
        [event] = vevents(self.ics())
        self.assertEqual(event["UID"], f"event-{published.pk}@portal.example")
        self.assertEqual(event["SUMMARY"], "WRCCDC Regionals (moved)")

    def test_all_day_events_are_local_dates_with_exclusive_end(self):
        # Midnight-ish Pacific is the next day in UTC: the dates must still be Pacific's.
        make("Regionals", datetime(2027, 3, 13, 23, 0, tzinfo=PACIFIC),
             datetime(2027, 3, 14, 23, 0, tzinfo=PACIFIC), all_day=True)
        make("Deadline day", datetime(2027, 2, 1, 22, 0, tzinfo=PACIFIC), all_day=True)
        deadline, regionals = vevents(self.ics())
        self.assertEqual(deadline["DTSTART;VALUE=DATE"], "20270201")
        self.assertEqual(deadline["DTEND;VALUE=DATE"], "20270202")
        self.assertEqual(regionals["DTSTART;VALUE=DATE"], "20270313")
        self.assertEqual(regionals["DTEND;VALUE=DATE"], "20270315")
        self.assertNotIn("DTSTART", regionals)

    def test_timed_events_are_utc(self):
        make("Info session", datetime(2027, 1, 12, 17, 30, tzinfo=PACIFIC),
             datetime(2027, 1, 12, 18, 30, tzinfo=PACIFIC))
        make("Roster deadline", datetime(2027, 7, 1, 23, 59, tzinfo=PACIFIC))  # daylight time
        session, deadline = vevents(self.ics())
        self.assertEqual((session["DTSTART"], session["DTEND"]), ("20270113T013000Z", "20270113T023000Z"))
        self.assertEqual(deadline["DTSTART"], "20270702T065900Z")
        self.assertNotIn("DTEND", deadline)

    def test_special_characters_are_escaped(self):
        category = EventCategory.objects.create(name="Info, Q&A; live")
        make("Kickoff; teams, coaches \\ mentors", datetime(2027, 1, 5, 9, tzinfo=PACIFIC),
             summary="Line one\nLine two, with; punctuation", location="Room 1, Building B; Online",
             category=category, link_url="https://example.org/sign-up?a=1&b=2", link_label="Sign up")
        body = self.ics()
        [event] = vevents(body)
        self.assertEqual(event["SUMMARY"], "Kickoff\\; teams\\, coaches \\\\ mentors")
        self.assertEqual(event["LOCATION"], "Room 1\\, Building B\\; Online")
        self.assertEqual(event["CATEGORIES"], "Info\\, Q&A\\; live")
        self.assertTrue(event["DESCRIPTION"].startswith(
            "Line one\\nLine two\\, with\\; punctuation\\nSign up: https://example.org/sign-up?a=1&b=2\\n"))
        self.assertTrue(all(len(line.encode()) <= 75 for line in body.split("\r\n")))

    def test_region_filter(self):
        make("West only", datetime(2027, 3, 1, tzinfo=PACIFIC), regions=[self.west])
        make("East only", datetime(2027, 3, 2, tzinfo=PACIFIC), regions=[self.east])
        make("Everyone", datetime(2027, 3, 3, tzinfo=PACIFIC))
        titles = [e["SUMMARY"] for e in vevents(self.ics(region="western"))]
        self.assertEqual(titles, ["West only", "Everyone"])
        everything = [e["SUMMARY"] for e in vevents(self.ics())]
        self.assertEqual(everything, ["West only", "East only", "Everyone"])
        self.assertIn("X-WR-CALNAME:Competition Registration events · Western", unfold(self.ics(region="western")))

    def test_region_feed_includes_the_national_event_it_leads_to(self):
        nationals = Region.objects.get(code="nationals")
        national = make("National CCDC", datetime(2027, 5, 7, tzinfo=PACIFIC), regions=[nationals])
        regional = make("WRCCDC Regionals", datetime(2027, 3, 13, tzinfo=PACIFIC), regions=[self.west])
        Competition.objects.filter(name="National CCDC").update(calendar_event=national)
        Competition.objects.filter(name="WRCCDC Regionals").update(calendar_event=regional)
        Competition.objects.update(status=Competition.Status.PUBLISHED)  # seeded as drafts
        west = [e["SUMMARY"] for e in vevents(self.ics(region="western"))]
        self.assertEqual(west, ["WRCCDC Regionals", "National CCDC"])
        self.assertEqual([e["SUMMARY"] for e in vevents(self.ics(region="northeast"))], [])

    def test_unknown_or_inactive_region_is_404(self):
        self.assertEqual(self.client.get(reverse("events_ics"), {"region": "atlantis"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("events_rss"), {"region": "atlantis"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("events_ics"), {"region": "../x"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("events_ics"), {"category": "99999"}).status_code, 404)
        Region.objects.filter(pk=self.east.pk).update(active=False)
        self.assertEqual(self.client.get(reverse("events_ics"), {"region": "northeast"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("events_ics"), {"region": ""}).status_code, 200)

    def test_category_filter(self):
        deadline = EventCategory.objects.get(name="Deadline")
        make("Rosters due", datetime(2027, 2, 1, tzinfo=PACIFIC), category=deadline)
        make("Regionals", datetime(2027, 3, 1, tzinfo=PACIFIC))
        self.assertEqual([e["SUMMARY"] for e in vevents(self.ics(category=deadline.pk))], ["Rosters due"])


class SingleEventDownloadTests(FeedTestCase):
    def test_download_one_event(self):
        event = make("WRCCDC Regionals", datetime(2027, 3, 13, tzinfo=PACIFIC), all_day=True)
        make("Other", datetime(2027, 3, 14, tzinfo=PACIFIC))
        response = self.client.get(reverse("event_ics", args=[event.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="wrccdc-regionals.ics"')
        [vevent] = vevents(response.content.decode())
        self.assertNotIn("X-WR-CALNAME", response.content.decode())  # an import, not a new calendar
        self.assertEqual(vevent["UID"], f"event-{event.pk}@portal.example")  # same as in the feed

    def test_unpublished_event_is_404(self):
        draft = make("Draft", datetime(2027, 3, 13, tzinfo=PACIFIC), is_published=False)
        self.assertEqual(self.client.get(reverse("event_ics", args=[draft.pk])).status_code, 404)

    def test_pages_link_to_downloads_and_feeds(self):
        event = make("Regionals", datetime(2030, 3, 13, tzinfo=PACIFIC))
        download = reverse("event_ics", args=[event.pk])
        self.assertContains(self.client.get(reverse("event_detail", args=[event.pk])), f'href="{download}"')
        listing = self.client.get(reverse("event_list"), {"region": "western"})
        self.assertContains(listing, f'href="{download}"')
        self.assertContains(listing, 'href="webcal://portal.example/events/feed.ics?region=western"')
        self.assertContains(listing, 'href="https://portal.example/events/feed.rss?region=western"')
        self.assertContains(listing, "https://calendar.google.com/calendar/render?cid=webcal%3A%2F%2Fportal.example")
        self.assertContains(listing, 'href="webcal://portal.example/events/feed.ics?region=northeast"')  # per region
        # The buttons sit in view; only the copyable link and the per-region list fold away.
        page = listing.content.decode()
        self.assertLess(page.index('role="button" href="webcal://'), page.index("<details>"))
        self.assertIn("It also has the national events Western leads to.", page)

    def test_admin_events_list_links_the_feeds(self):
        from accounts.models import User

        self.client.force_login(User.objects.create_superuser("root@example.org", "break-glass-pw"))
        response = self.client.get(reverse("admin:core_event_changelist"))
        self.assertContains(response, 'href="https://portal.example/events/feed.ics"')
        self.assertContains(response, 'href="https://portal.example/events/feed.rss"')
        self.assertContains(response, 'href="https://portal.example/events/"')


class RssFeedTests(FeedTestCase):
    def test_rss_lists_public_events(self):
        event = make("Kickoff <b>& friends</b>", datetime(2027, 1, 5, 9, tzinfo=PACIFIC),
                     summary="Bring a laptop", regions=[self.west])
        make("East only", datetime(2027, 1, 6, tzinfo=PACIFIC), regions=[self.east])
        make("Draft", datetime(2027, 1, 7, tzinfo=PACIFIC), is_published=False)

        response = self.client.get(reverse("events_rss"), {"region": "western"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("application/rss+xml"))
        channel = ElementTree.fromstring(response.content).find("channel")
        self.assertEqual(channel.findtext("link"), "https://portal.example/events/?region=western")
        self_link = channel.find("{http://www.w3.org/2005/Atom}link")
        self.assertEqual(self_link.get("href"), "https://portal.example/events/feed.rss?region=western")
        [item] = channel.findall("item")
        # Escaped in the XML; the date is in the title because readers list titles, not descriptions.
        self.assertEqual(item.findtext("title"), "Kickoff <b>& friends</b> · Tue, Jan 5, 2027 · 9:00 AM PST")
        self.assertEqual(item.findtext("link"), f"https://portal.example/events/{event.pk}/")
        self.assertEqual(item.findtext("guid"), f"event-{event.pk}@portal.example")
        self.assertIn("Bring a laptop", item.findtext("description"))
        self.assertEqual([c.text for c in item.findall("category")], ["Western"])
        everything = ElementTree.fromstring(self.client.get(reverse("events_rss")).content)
        self.assertEqual([i.findtext("title").split(" · ")[0] for i in everything.iter("item")],
                         ["East only", "Kickoff <b>& friends</b>"])  # newest start first
