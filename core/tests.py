from datetime import datetime, timedelta, timezone as dt_timezone
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core.custom_fields import format_answer
from core.models import CustomField, Event, EventCategory, PortalSettings, Region, Season, TeamState
from core.rules import open_regions, registration_available
from core.templatetags.events import event_when
from teams.models import Team


def make_event(title, days, *, length_days=None, **extra):
    start = timezone.now() + timedelta(days=days)
    end = start + timedelta(days=length_days) if length_days is not None else None
    defaults = {"is_published": True}
    defaults.update(extra)
    return Event.objects.create(title=title, starts_at=start, ends_at=end, **defaults)


def make_team(team_id, *, season=None, state=None, **extra):
    return Team.objects.create(
        team_id=team_id, school_name="Example University", region=Region.objects.get(code="western"),
        season=season or Season.current(), state=state or TeamState.initial(), **extra,
    )


class SeasonRegistrationTests(TestCase):
    def test_open_regions_does_not_mix_schedule_versions(self):
        season = Season.current()
        season.registration_open = True
        region = Region.objects.create(name="Snapshot Region", code="snapshot")
        now = timezone.now()
        schedule = season.region_schedules.create(region=region, registration_closes=now, max_coaches=1)
        filter_regions = Region.objects.filter

        def reopen_region(*args, **kwargs):
            season.region_schedules.filter(pk=schedule.pk).update(registration_closes=None, max_coaches=2)
            return filter_regions(*args, **kwargs)

        with patch.object(Region.objects, "filter", side_effect=reopen_region):
            snapshot = dict(open_regions(season, now=now))
        self.assertNotIn(region, snapshot)
        self.assertEqual(dict(open_regions(season, now=now))[region].max_coaches, 2)

    def test_open_regions_uses_one_time_at_window_boundaries(self):
        season = Season.current()
        season.registration_open = True
        Region.objects.update(selectable_at_registration=False)
        opening = Region.objects.create(name="Opening", code="opening", order=10)
        closing = Region.objects.create(name="Closing", code="closing", order=20)
        unscheduled = Region.objects.create(name="Unscheduled", code="unscheduled", order=0)
        now = timezone.now()
        season.region_schedules.create(region=opening, registration_opens=now, max_coaches=3)
        season.region_schedules.create(region=closing, registration_closes=now)

        with patch("core.rules.timezone.now", return_value=now) as clock:
            regions = open_regions(season)
        clock.assert_called_once_with()
        self.assertEqual([region for region, _ in regions], [unscheduled, opening])
        self.assertEqual(regions[1][1].max_coaches, 3)

        with patch("core.rules.timezone.now", return_value=now), self.assertNumQueries(1):
            self.assertTrue(registration_available(season))
        Region.objects.filter(pk__in=[unscheduled.pk, opening.pk]).update(selectable_at_registration=False)
        with patch("core.rules.timezone.now", return_value=now), self.assertNumQueries(1):
            self.assertFalse(registration_available(season))

    def test_registration_links_follow_regional_windows(self):
        season = Season.current()
        west = Region.objects.get(code="western")
        Region.objects.exclude(pk=west.pk).update(selectable_at_registration=False)
        schedule, _ = season.region_schedules.update_or_create(
            region=west, defaults={"registration_closes": timezone.now()}
        )
        link = f'href="{reverse("teams:register")}"'
        for page in ("home", "event_list", "accounts:login"):
            self.assertNotContains(self.client.get(reverse(page)), link)
        schedule.delete()
        self.assertContains(self.client.get(reverse("home")), link)

    def test_legacy_code_is_allowed_unchanged_but_cannot_accept_registrations(self):
        season = Season.current()
        url = reverse("teams:register")
        Season.objects.filter(pk=season.pk).update(code="C-1", registration_open=True)
        season.refresh_from_db()
        season.full_clean()

        self.assertNotContains(self.client.get(reverse("home")), f'href="{url}"')
        self.assertNotContains(self.client.get(reverse("event_list")), f'href="{url}"')
        for code in ("2", "１２", "2-x", "1234567"):
            season.code = code
            for candidate in (season, Season(name="New season", code=code)):
                with self.subTest(code=code, existing=candidate.pk), self.assertRaises(ValidationError) as caught:
                    candidate.full_clean()
                self.assertIn("code", caught.exception.message_dict)
        season.code = "0027"
        season.full_clean()
        season.save(update_fields=["code"])
        self.assertContains(self.client.get(reverse("home")), f'href="{url}"')


class TeamIDMigrationTests(TestCase):
    def test_normalization_checks_all_ids_before_writing(self):
        normalize = import_module("teams.migrations.0005_normalize_team_ids").normalize_team_ids
        lower = make_team("Cab-2f3kq")
        other = make_team("C26-2f3kr")
        collision = make_team("CAB-2F3KQ")
        with self.assertRaisesRegex(RuntimeError, "both normalize to 'CAB-2F3KQ'"):
            normalize(apps, connection.schema_editor())
        for team in (lower, other):
            self.assertEqual(Team.objects.get(pk=team.pk).team_id, team.team_id)
        collision.delete()
        normalize(apps, connection.schema_editor())
        self.assertEqual(Team.objects.get(pk=lower.pk).team_id, "CAB-2F3KQ")


class AuditMigrationTests(TestCase):
    def test_rollback_clears_only_orphan_references(self):
        from accounts.models import User
        from core.models import AuditEvent

        team = make_team("C26-2F3KQ")
        actor = User.objects.create_user(email="staff@example.org")
        active = AuditEvent.objects.create(team=team, actor=actor, kind="active")
        orphan = AuditEvent.objects.create(team_id=team.pk + 1, actor_id=actor.pk + 1, kind="deleted")
        migration = import_module("core.migrations.0018_audit_events_outlive_teams")
        migration.clear_deleted_references(apps, connection.schema_editor())
        active.refresh_from_db()
        orphan.refresh_from_db()
        self.assertEqual((active.team_id, active.actor_id), (team.pk, actor.pk))
        self.assertEqual((orphan.team_id, orphan.actor_id), (None, None))


class TeamStateAdminTests(TestCase):
    def test_rejects_enabling_claims_only_for_live_same_season_conflicts(self):
        from accounts.models import User

        self.client.force_login(User.objects.create_superuser(email="root@example.org"))
        inactive = TeamState.objects.create(name="Inactive", slug="inactive", blocks_emails=False)
        other_season = Season.objects.create(name="Another season", code="27")
        for team in (make_team("C26-2F3KQ", state=inactive), make_team("C27-2F3KR", season=other_season)):
            team.members.create(kind="captain", full_name="Casey", email="casey@example.edu")
        duplicate = make_team("C26-2F3KS").members.create(
            kind="coach", full_name="Casey", email="casey@example.edu",
        )
        url = reverse("admin:core_teamstate_change", args=[inactive.pk])
        data = {
            "name": inactive.name, "slug": inactive.slug, "color": inactive.color, "order": inactive.order,
            "blocks_emails": "on", "transitions_out-TOTAL_FORMS": "0", "transitions_out-INITIAL_FORMS": "0",
        }
        self.assertContains(self.client.post(url, data), "share an email with another active team")
        duplicate.declined_at = timezone.now()
        duplicate.save(update_fields=["declined_at"])
        self.assertRedirects(self.client.post(url, data), reverse("admin:core_teamstate_changelist"))
        inactive.refresh_from_db()
        self.assertTrue(inactive.blocks_emails)


class EventListTests(TestCase):
    def setUp(self):
        Event.objects.all().delete()  # start without the seeded CCDC calendar

    def test_upcoming_hides_past_drafts_and_finished(self):
        make_event("Western Regional", 10)
        make_event("Last year", -30)
        make_event("Draft", 5, is_published=False)
        make_event("Running now", -1, length_days=2)

        response = self.client.get(reverse("event_list"))
        self.assertContains(response, "Western Regional")
        self.assertContains(response, "Running now")
        self.assertContains(response, "Happening now")
        self.assertNotContains(response, "Last year")
        self.assertNotContains(response, "Draft")

        past = self.client.get(reverse("event_list") + "?when=past")
        self.assertContains(past, "Last year")
        self.assertNotContains(past, "Western Regional")

    def test_upcoming_sorted_by_start(self):
        make_event("Later", 20)
        make_event("Sooner", 2)
        titles = [e.title for e in Event.objects.published().upcoming()]
        self.assertEqual(titles, ["Sooner", "Later"])

    def test_region_filter_includes_all_region_events(self):
        west, east = Region.objects.get(code="western"), Region.objects.get(code="eastern")
        make_event("West only", 3).regions.add(west)
        make_event("East only", 3).regions.add(east)
        make_event("Everyone", 3)

        response = self.client.get(reverse("event_list") + "?region=western")
        self.assertContains(response, "West only")
        self.assertContains(response, "Everyone")
        self.assertNotContains(response, "East only")

    def test_category_filter(self):
        deadline = EventCategory.objects.get(name="Deadline")
        make_event("Registration closes", 3, category=deadline)
        make_event("Info night", 3, category=EventCategory.objects.get(name="Info session"))
        response = self.client.get(reverse("event_list") + f"?category={deadline.pk}")
        self.assertContains(response, "Registration closes")
        self.assertNotContains(response, "Info night")

    def test_invalid_category_filter_is_ignored(self):
        make_event("Info night", 3)
        for category in ("deadline", str(2**63), "9" * 5000):
            with self.subTest(category=category[:20]):
                self.assertContains(self.client.get(reverse("event_list"), {"category": category}), "Info night")

    def test_past_pagination_is_stable_and_preserves_calendar_context(self):
        Event.objects.update(is_published=False)
        category = EventCategory.objects.get(name="Deadline")
        west = Region.objects.get(code="western")
        east = Region.objects.get(code="eastern")
        start = timezone.now() - timedelta(days=30)
        events = Event.objects.bulk_create(
            Event(title=f"Archive record {i:02d}", starts_at=start, is_published=True, category=category)
            for i in range(21)
        )
        events[-1].regions.add(west)
        excluded = make_event("Other region", -1, category=category)
        excluded.regions.add(east)
        make_event("Other category", -1)
        filters = {"when": "past", "region": west.code, "category": category.pk}
        url = reverse("event_list")
        second_page_url = reverse("event_list", query={**filters, "page": 2})

        first = self.client.get(url, {**filters, "page": "-1", "next": "//elsewhere.test"})
        self.assertContains(first, "Page 1 of 2")
        self.assertContains(first, f'href="{escape(second_page_url.removeprefix(url))}"')
        self.assertContains(first, events[1].title)
        for excluded in (events[0].title, "Other category", "Other region", "elsewhere.test"):
            self.assertNotContains(first, excluded)

        second = self.client.get(url, {**filters, "page": 99})
        detail_url = reverse("event_detail", args=[events[0].pk], query={**filters, "page": 2})
        self.assertContains(second, "Page 2 of 2")
        self.assertContains(second, f'href="{escape(detail_url)}"')
        self.assertNotContains(second, events[1].title)
        self.assertNotContains(second, "Next page")
        detail = self.client.get(detail_url)
        self.assertContains(detail, f'href="{escape(second_page_url)}"')
        upcoming = reverse("event_list", query={"region": west.code, "category": category.pk})
        self.assertContains(second, f'href="{escape(upcoming)}">Upcoming Events</a>')

    def test_empty_past_archive_with_out_of_range_page_has_no_pagination(self):
        response = self.client.get(reverse("event_list"), {"when": "past", "page": 2})
        self.assertContains(response, "No past events")
        self.assertNotContains(response, 'aria-label="Past events pagination"')

    def test_configurable_title_and_intro_are_sanitized(self):
        portal = PortalSettings.load()
        portal.events_page_title = "Season calendar"
        portal.events_intro = "**Mark your calendars.** <script>alert(1)</script>"
        portal.save()
        response = self.client.get(reverse("event_list"))
        self.assertContains(response, "Season calendar")
        self.assertContains(response, "<strong>Mark your calendars.</strong>")
        self.assertNotContains(response, "<script>")


class EventDetailTests(TestCase):
    def test_published_detail_renders_markdown_and_link(self):
        event = make_event(
            "Nationals", 40, body="## Schedule\n\n- Day 1", link_url="https://example.test/rsvp",
            link_label="RSVP",
        )
        response = self.client.get(reverse("event_detail", args=[event.pk]))
        self.assertContains(response, "<h2>Schedule</h2>", html=True)
        self.assertContains(
            response,
            '<a href="https://example.test/rsvp" role="button" rel="noopener noreferrer"><span class="entered">RSVP</span></a>',
            html=True,
        )

    def test_detail_return_link_ignores_invalid_and_unrelated_parameters(self):
        event = make_event("Info night", 4)
        category = EventCategory.objects.get(name="Info session")
        url = reverse("event_detail", args=[event.pk])
        for params, kept, label in (
            ({"when": "//elsewhere.test", "region": "\x00western", "category": category.pk,
              "page": 2, "next": "//elsewhere.test"}, {"category": category.pk}, "Back to Events"),
            ({"when": "past", "page": "2&next=//elsewhere.test"}, {"when": "past"}, "Back to Past Events"),
        ):
            with self.subTest(params=params):
                detail = self.client.get(url, params)
                expected = reverse("event_list", query=kept)
                self.assertContains(detail, f'href="{escape(expected)}">{label}</a>')
                self.assertNotContains(detail, "elsewhere.test")

    def test_unpublished_is_404(self):
        event = make_event("Secret", 4, is_published=False)
        self.assertEqual(self.client.get(reverse("event_detail", args=[event.pk])).status_code, 404)

    def test_end_before_start_is_invalid(self):
        event = Event(title="Bad", starts_at=timezone.now(), ends_at=timezone.now() - timedelta(hours=1))
        with self.assertRaises(ValidationError):
            event.clean()


class HomePageEventTests(TestCase):
    def test_home_shows_featured_upcoming_up_to_limit(self):
        for i in range(4):
            make_event(f"Featured {i}", i + 1, is_featured=True)
        make_event("Not featured", 1)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Featured 0")
        self.assertContains(response, "Featured 2")
        self.assertNotContains(response, "Featured 3")
        self.assertNotContains(response, "Not featured")

    def test_zero_hides_section(self):
        make_event("Featured", 1, is_featured=True)
        portal = PortalSettings.load()
        portal.home_events_count = 0
        portal.save()
        self.assertNotContains(self.client.get(reverse("home")), "Upcoming events")


class EventWhenTests(TestCase):
    def at(self, *args):
        return datetime(*args, tzinfo=dt_timezone.utc)

    def test_formats(self):
        same_day = Event(starts_at=self.at(2027, 3, 14, 9), ends_at=self.at(2027, 3, 14, 17))
        self.assertEqual(event_when(same_day), "Sun, Mar 14, 2027 · 9:00 AM – 5:00 PM UTC")
        all_day = Event(all_day=True, starts_at=self.at(2027, 3, 14), ends_at=self.at(2027, 3, 16))
        self.assertEqual(event_when(all_day), "Mar 14 – 16, 2027")
        deadline = Event(all_day=True, starts_at=self.at(2027, 1, 31))
        self.assertEqual(event_when(deadline), "Sun, Jan 31, 2027")


class CcdcCalendarTests(TestCase):
    def test_2026_27_calendar_is_seeded(self):
        from core.models import Event

        national = Event.objects.get(title="National CCDC")
        self.assertEqual((national.starts_at.date().isoformat(), national.ends_at.date().isoformat()),
                         ("2027-05-07", "2027-05-08"))
        self.assertIn("Lucas Oil Stadium", national.location)
        # Now National CCDC's calendar entry: in the Nationals region (every region's view still lists it).
        self.assertEqual([r.code for r in national.regions.all()], ["nationals"])
        wr = Event.objects.get(title="WRCCDC Regionals")
        self.assertEqual([r.code for r in wr.regions.all()], ["western"])
        shared = Event.objects.get(title="MA/MW/RM Invitational 1")
        self.assertEqual(sorted(r.code for r in shared.regions.all()),
                         ["mid-atlantic", "mid-west", "rocky-mountain"])
        self.assertEqual(Event.objects.filter(category__name="Invitational").count(), 11)
        self.assertEqual(Event.objects.filter(category__name="Qualifier").count(), 6)
        self.assertEqual(Event.objects.filter(category__name="Wildcard").count(), 1)  # MWCCDC Wildcard
        self.assertEqual(Event.objects.filter(category__name="Regional").count(), 5)

    def test_calendar_competitions_become_a_tree(self):
        from competitions.models import Competition

        self.assertEqual(Competition.objects.filter(calendar_event__isnull=False).count(), 24)
        national = Competition.objects.get(name="National CCDC")
        self.assertIsNone(national.parent)
        wr = Competition.objects.get(name="WRCCDC Regionals")
        self.assertEqual(wr.parent, national)
        self.assertEqual(Competition.objects.get(name="WRCCDC Invitational 3").parent, wr)
        self.assertEqual(Competition.objects.get(name="MWCCDC Wildcard").category.name, "Wildcard")
        # Shared by three regions, so it's part of National CCDC rather than one region's Regionals.
        self.assertEqual(Competition.objects.get(name="MA/MW/RM Invitational 2").parent, national)
        self.assertTrue(all(c.status == Competition.Status.DRAFT for c in Competition.objects.all()))
        self.assertFalse(Competition.objects.filter(entries__isnull=False).exists())

    def test_region_view_lists_what_its_competitions_lead_to(self):
        from competitions.models import Competition

        Competition.objects.update(status=Competition.Status.PUBLISHED)  # seeded as drafts
        national = Event.objects.get(title="National CCDC")
        western = Event.objects.get(title="WRCCDC Regionals")
        pacific = Event.objects.get(title="PRCCDC Regionals")
        with patch("core.models.timezone.now", return_value=datetime(2026, 12, 1, tzinfo=dt_timezone.utc)):
            listing = self.client.get(reverse("event_list"), {"region": "western"})
        self.assertContains(listing, western.title)
        self.assertContains(listing, national.title)
        self.assertNotContains(listing, pacific.title)

        pacific.is_published = False
        pacific.save(update_fields=["is_published"])
        query = {"when": "past", "region": "western", "page": 2}
        national_url = reverse("event_detail", args=[national.pk], query=query)
        western_url = reverse("event_detail", args=[western.pk], query=query)
        calendar_url = reverse("event_list", query=query)
        detail = self.client.get(national_url)
        self.assertContains(detail, "Leading up to it")
        self.assertContains(detail, f'href="{escape(western_url)}">{western.title}</a>')
        self.assertNotContains(detail, pacific.title)
        detail = self.client.get(western_url)
        self.assertContains(detail, f'Part of <a href="{escape(national_url)}">{national.title}</a>')
        self.assertContains(detail, f'href="{escape(calendar_url)}">Back to Past Events</a>')

        national.is_published = False
        national.save(update_fields=["is_published"])
        self.assertNotContains(self.client.get(western_url), "Part of")


class RegionScheduleSeedTests(TestCase):
    def test_every_ccdc_region_has_a_schedule(self):
        from core.models import RegionSchedule, Season

        names = sorted(RegionSchedule.objects.filter(season=Season.current()).values_list("region__name", flat=True))
        self.assertEqual(len(names), 9)
        self.assertIn("Pacific Rim", names)

    def test_new_season_gets_schedules(self):
        from core.models import RegionSchedule, Season

        season = Season.objects.create(name="2027–2028", code="27")
        self.assertEqual(RegionSchedule.objects.filter(season=season).count(), 9)



class RegionRegistrationLinkTests(TestCase):
    def test_link_uses_a_code_hashed_from_the_name(self):
        from core.models import region_code

        west = Region.objects.get(code="western")
        self.assertEqual(west.registration_code, region_code("Western"))
        self.assertTrue(west.registration_url().endswith(f"/register/{west.registration_code}/"))
        self.assertNotIn("western", west.registration_url())

    def test_code_is_kept_when_renamed_and_made_for_new_regions(self):
        west = Region.objects.get(code="western")
        before = west.registration_code
        west.name = "Western CCDC"
        west.save()
        self.assertEqual(Region.objects.get(pk=west.pk).registration_code, before)
        new = Region.objects.create(name="Test Region", code="test-region")
        self.assertIsNotNone(new.registration_code)

    def test_link_picks_the_region(self):
        west = Region.objects.get(code="western")
        page = self.client.get(west.registration_url().removeprefix("http://localhost:8000"))
        self.assertEqual(page.context["form"].initial["region"], west.pk)

    def test_closed_or_unknown_code_picks_nothing(self):
        nationals = Region.objects.get(code="nationals")
        page = self.client.get(reverse("teams:register_region", args=[nationals.registration_code]))
        self.assertEqual(page.context["form"].initial, {})
        page = self.client.get(reverse("teams:register_region", args=["00000000-0000-0000-0000-000000000000"]))
        self.assertEqual(page.context["form"].initial, {})


class HealthCheckTests(TestCase):
    def test_header_uses_collected_logo_and_omits_missing_logo(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as root, self.settings(DEBUG=False, STATIC_ROOT=root, SITE_LOGO="custom.png"):
            self.assertNotContains(self.client.get(reverse("home")), "custom.png")
            Path(root, "custom.png").touch()
            self.assertContains(self.client.get(reverse("home")), 'src="/static/custom.png"')

    def test_missing_page_needs_no_database(self):
        with self.settings(DEBUG=False), self.assertNumQueries(0):
            response = self.client.get("/missing-page/")
        self.assertContains(response, "Page not found", status_code=404)

    def test_server_error_survives_missing_static_manifest(self):
        from tempfile import TemporaryDirectory

        from django.test import RequestFactory
        from django.views.defaults import server_error

        storage = {"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"}}
        with TemporaryDirectory() as root, self.settings(DEBUG=False, STATIC_ROOT=root, STORAGES=storage):
            response = server_error(RequestFactory().get("/"))
        self.assertContains(response, "Try again in a few minutes", status_code=500)

    def test_database_outage_affects_readiness_only(self):
        with patch("core.middleware.connection.cursor", side_effect=ConnectionError):
            self.assertEqual(self.client.get("/livez", HTTP_HOST="10.1.2.3:8000").status_code, 200)
            self.assertEqual(self.client.get("/healthz").status_code, 503)

    def test_healthz_answers_any_host(self):
        response = self.client.get("/healthz", HTTP_HOST="10.1.2.3:8000")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


class CsvToolTests(TestCase):
    """Import/export CSV for regions, region schedules and events."""

    def setUp(self):
        from accounts.models import User

        self.admin = User.objects.create_superuser(email="root@example.org", password="x" * 20)
        self.client.force_login(self.admin)

    def upload(self, model, text, step="preview"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        url = reverse(f"admin:core_{model}_csv_import")
        return self.client.post(url, {"step": step, "file": SimpleUploadedFile("x.csv", text.encode())})

    def confirm_import(self, model, text):
        return self.client.post(reverse(f"admin:core_{model}_csv_import"), {"step": "import", "csv_text": text})

    def export(self, model):
        return self.client.get(reverse(f"admin:core_{model}_csv_export")).content.decode()

    def test_region_round_trip_and_upsert(self):
        text = self.export("region")
        self.assertIn("pacific-rim,Pacific Rim,\"WA, OR, ID\"", text)
        text = text.replace("Pacific Rim,", "Pacific Rim CCDC,", 1) + "test-reg,Test Region,\"HI\",50,yes,no,\n"
        preview = self.upload("region", text)
        self.assertFalse(Region.objects.filter(code="test-reg").exists())
        actions = {r.label: r.action for r in preview.context["results"]}
        self.assertEqual(actions["Test Region"], "create")
        self.assertEqual(actions["Pacific Rim CCDC"], "update")
        self.confirm_import("region", preview.context["csv_text"])
        self.assertEqual(Region.objects.get(code="pacific-rim").name, "Pacific Rim CCDC")
        self.assertFalse(Region.objects.get(code="test-reg").selectable_at_registration)

    def test_region_import_preserves_row_order_and_validation(self):
        lower = Region.objects.create(code="csv-lower", name="Lower")
        higher = Region.objects.create(code="csv-higher", name="Higher")
        text = (
            "code,name,active\n"
            "CSV-HIGHER,Higher first,no\n"
            "csv-lower,Lower updated,\n"
            "csv-higher,,yes\n"
            "csv-higher,Higher final,\n"
            "csv-new,New Region,\n"
        )
        expected = [
            (2, "Higher first", "update"),
            (3, "Lower updated", "update"),
            (4, "csv-higher", ""),
            (5, "Higher final", "update"),
            (6, "New Region", "create"),
        ]
        for step, saved in (
            ("preview", ("Lower", "Higher", True, False)),
            ("import", ("Lower updated", "Higher final", False, True)),
        ):
            with self.subTest(step=step):
                results = self.upload("region", text, step=step).context["results"]
                self.assertEqual([(r.line, r.label, r.action) for r in results], expected)
                self.assertEqual([r.errors for r in results], [[], [], ["name is required."], [], []])
                lower.refresh_from_db()
                higher.refresh_from_db()
                created = Region.objects.filter(code="csv-new").exists()
                self.assertEqual((lower.name, higher.name, higher.active, created), saved)

    def test_oversized_csv_field_rejects_entire_file(self):
        import csv

        text = "code,name\nnew-region,New Region\ntoo-big," + "x" * (csv.field_size_limit() + 1)
        for step in ("preview", "import"):
            with self.subTest(step=step):
                response = self.upload("region", text, step=step)
                self.assertContains(response, "Check field sizes and quoting")
                self.assertFalse(Region.objects.filter(code="new-region").exists())

    def test_region_errors(self):
        results = self.upload("region", "code,name,states\nx,,\ny,Y,ZZ\n").context["results"]
        self.assertEqual(results[0].errors, ["name is required."])
        self.assertIn("ZZ", results[1].errors[0])

    def test_schedule_import_sets_deadlines(self):
        from core.models import RegionSchedule, Season

        season = Season.current()
        text = (
            "season,region,registration_opens,registration_closes,roster_deadline,max_competitors,require_school_email\n"
            f"{season.code},Pacific Rim,2026-12-15,2027-03-19,,10,no\n"
            f"{season.code},nowhere,,,,,\n"
        )
        preview = self.upload("regionschedule", text)
        self.assertEqual([r.ok for r in preview.context["results"]], [True, False])
        self.confirm_import("regionschedule", preview.context["csv_text"])
        s = RegionSchedule.objects.get(season=season, region__code="pacific-rim")
        self.assertEqual(timezone.localtime(s.registration_closes).strftime("%Y-%m-%d %H:%M"), "2027-03-19 23:59")
        self.assertEqual(timezone.localtime(s.registration_opens).strftime("%H:%M"), "00:00")
        self.assertEqual((s.max_members, s.require_school_email, s.roster_deadline), (10, False, None))
        self.assertIn("pacific-rim", self.export("regionschedule"))

    def test_organizer_only_edits_own_region_schedule(self):
        from accounts.models import RoleMapping, User
        from core.models import Season

        mapping = RoleMapping.objects.create(group_name="org-west", role="organizer")
        mapping.regions.add(Region.objects.get(code="western"))
        user = User.objects.create_user(email="w@example.org", password=None)
        user.auth_source, user.oidc_sub, user.oidc_groups = User.Source.OIDC, "w", ["org-west"]
        user.save()
        self.client.force_login(user)
        code = Season.current().code
        results = self.upload("regionschedule", f"season,region,max_competitors\n{code},western,9\n{code},southwest,9\n").context["results"]
        self.assertTrue(results[0].ok)
        self.assertEqual(results[1].errors, ["You can't edit Southwest's schedule."])
        exported = self.export("regionschedule")
        self.assertIn("western", exported)
        self.assertNotIn("southwest", exported)
        # Regions and events stay admin-only.
        self.assertEqual(self.client.get(reverse("admin:core_region_csv_import")).status_code, 403)

    def test_multibyte_event_csv_can_be_confirmed_from_preview(self):
        # Below 2 MiB, but over the request limit if percent-encoded. The test
        # client defaults to multipart even if the browser form omits enctype.
        body = "界" * 40_000
        text = "title,starts_at,body\n" + "".join(f"Forum {i},2027-03-23,{body}\n" for i in range(17))
        preview = self.upload("event", text)
        self.assertEqual(preview.context["ok_count"], 17)
        self.assertRegex(
            preview.content.decode(),
            r'<form\b(?=[^>]*\bportal-import-confirm\b)[^>]*enctype="multipart/form-data"',
        )
        response = self.confirm_import("event", preview.context["csv_text"])
        self.assertRedirects(response, reverse("admin:core_event_changelist"))
        self.assertEqual(Event.objects.filter(title__startswith="Forum ", body=body).count(), 17)

    def test_event_import_one_region_and_update_by_id(self):
        text = (
            "id,title,category,starts_at,ends_at,region,summary\n"
            ",Spring Invitational,Invitational,2027-02-13,,western,Practice round\n"
            ",Shared Invitational,Invitational,2027-02-20,,mid-west; rocky-mountain,\n"
            ",Bad,Nope,2027-02-20,,,\n"
        )
        preview = self.upload("event", text)
        results = preview.context["results"]
        self.assertEqual([r.ok for r in results], [True, True, False])
        self.assertIn("only the first region", results[1].warnings[0])
        self.confirm_import("event", preview.context["csv_text"])
        spring = Event.objects.get(title="Spring Invitational")
        self.assertTrue(spring.all_day and spring.is_published)
        self.assertEqual([r.code for r in spring.regions.all()], ["western"])
        self.assertEqual([r.code for r in Event.objects.get(title="Shared Invitational").regions.all()], ["mid-west"])

        # Re-import an export: the multi-region seeded events keep all their regions.
        exported = self.export("event").replace("Spring Invitational", "Spring Invitational (moved)")
        shared = Event.objects.get(title="MA/MW/RM Invitational 1")
        self.confirm_import("event", exported)
        self.assertEqual(shared.regions.count(), 3)
        self.assertEqual(Event.objects.get(pk=spring.pk).title, "Spring Invitational (moved)")
        self.assertEqual(Event.objects.filter(title__startswith="Spring").count(), 1)

    def test_linked_event_import_edits_public_content_not_competition_fields(self):
        event = Event.objects.get(title="WRCCDC Regionals")
        schedule = event.title, event.category_id, event.starts_at, event.ends_at
        regions = set(event.regions.values_list("pk", flat=True))
        text = (
            "id,title,category,starts_at,ends_at,region,summary,featured\n"
            f"{event.pk},Renamed,Unknown,not a date,not a date,unknown,New public summary,yes\n"
        )
        preview = self.upload("event", text)
        result, = preview.context["results"]
        self.assertTrue(result.ok, result.errors)
        self.assertIn("come from the competition", result.warnings[0])
        response = self.confirm_import("event", preview.context["csv_text"])
        self.assertRedirects(response, reverse("admin:core_event_changelist"))
        event.refresh_from_db()
        self.assertEqual((event.title, event.category_id, event.starts_at, event.ends_at), schedule)
        self.assertEqual(set(event.regions.values_list("pk", flat=True)), regions)
        self.assertEqual((event.summary, event.is_featured), ("New public summary", True))

    def test_all_day_round_trip_preserves_times(self):
        start = datetime(2027, 4, 16, 15, 30, 42, tzinfo=dt_timezone.utc)
        end = start + timedelta(hours=3)
        event = Event.objects.create(title="Practice day", starts_at=start, ends_at=end, all_day=True)
        text = self.export("event").replace("Practice day", "Revised practice day")
        self.confirm_import("event", text)
        event.refresh_from_db()
        self.assertEqual((event.title, event.starts_at, event.ends_at), ("Revised practice day", start, end))

    def test_template_downloads(self):
        for model in ("region", "regionschedule", "event"):
            response = self.client.get(reverse(f"admin:core_{model}_csv_import") + "?template=1")
            self.assertEqual(response["Content-Type"], "text/csv")


class QuestionChoicesTests(TestCase):
    def test_type_cannot_change_if_answers_exist_in_either_store(self):
        team = make_team("C26-2F3KQ", answers={"team_shirt": ["M"]})
        team.members.create(
            kind="captain", full_name="Casey", email="casey@example.edu", answers={"person_shirt": ["M"]},
        )
        for key, scope in (("team_shirt", "person"), ("person_shirt", "team")):
            question = CustomField.objects.create(
                label="Shirt", key=key, applies_to=scope, field_type="multi", choices="S\nM",
            )
            question.field_type = "yes_no"
            with self.subTest(key=key), self.assertRaisesMessage(ValidationError, "already has answers"):
                question.full_clean()
            self.assertEqual(format_answer(question, {key: ["M", 1]}), "M, 1")

    def test_choices_only_kept_for_choice_types(self):
        q = CustomField(label="Shirt", key="shirt", field_type="multi", choices="S\nM")
        q.full_clean()
        self.assertEqual(q.choices, "S\nM")
        q.field_type = "text"
        q.full_clean()
        self.assertEqual(q.choices, "")

    def test_admin_form_loads_the_toggle(self):
        from accounts.models import User

        self.client.force_login(User.objects.create_superuser(email="root@example.org", password="x" * 20))
        page = self.client.get(reverse("admin:core_customfield_add")).content.decode()
        self.assertIn("admin/js/question_choices", page)


class HomeIntroTests(TestCase):
    def test_intro_comes_from_portal_settings(self):
        from core.models import PortalSettings, Season

        PortalSettings.objects.filter(pk=1).update(home_intro="Sign up for **{{season}}** <script>x</script>")
        response = self.client.get(reverse("home"))
        self.assertContains(response, f"<strong>{Season.current().name}</strong>")
        self.assertNotContains(response, "<script>x")
        self.assertNotContains(response, "region leaders")

    def test_blank_intro_shows_nothing(self):
        from core.models import PortalSettings

        PortalSettings.objects.filter(pk=1).update(home_intro="")
        response = self.client.get(reverse("home"))
        self.assertNotContains(response, "Team registration for")


class SecurityHeaderTests(TestCase):
    def test_public_pages_send_csp_and_permissions_policy(self):
        response = self.client.get(reverse("home"))
        csp = response["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertIn("camera=()", response["Permissions-Policy"])
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response["Referrer-Policy"], "same-origin")

    def test_admin_gets_its_own_policy(self):
        response = self.client.get("/admin/login/")
        self.assertIn("unsafe-eval", response.get("Content-Security-Policy", ""))

    def test_private_links_are_not_cached_or_indexed(self):
        response = self.client.get("/invite/not-a-real-token/")
        self.assertEqual(response["Cache-Control"], "no-store, private")
        self.assertIn("noindex", response["X-Robots-Tag"])

    def test_signed_in_pages_are_not_cached(self):
        from accounts.models import User

        self.client.force_login(User.objects.create_user(email="p@example.edu", password=None))
        self.assertEqual(self.client.get(reverse("event_list"))["Cache-Control"], "no-store, private")


class LogRedactionTests(TestCase):
    def test_tokens_and_query_strings_are_removed(self):
        from registration.redact import redact

        self.assertEqual(redact("GET /verify/abc:def/ HTTP/1.1"), "GET /verify/[redacted] HTTP/1.1")
        self.assertEqual(redact("GET /oidc/callback/?code=secret HTTP/1.1"), "GET /oidc/callback/?[redacted] HTTP/1.1")
        self.assertEqual(redact("GET /join/1234/ HTTP/1.1"), "GET /join/[redacted] HTTP/1.1")
        self.assertEqual(redact("GET /events/ HTTP/1.1"), "GET /events/ HTTP/1.1")


class PrivacyPolicyTests(TestCase):
    def test_policy_page_fills_in_contact_and_organization(self):
        from core.models import PortalSettings

        PortalSettings.objects.filter(pk=1).update(
            organization_name="WCCOMPS", privacy_contact_email="privacy@example.org"
        )
        response = self.client.get(reverse("privacy"))
        self.assertContains(response, "run by WCCOMPS")
        self.assertContains(response, 'href="mailto:privacy@example.org"')
        self.assertContains(response, "do not sell or share")
        self.assertNotContains(response, "{{")

    def test_every_page_links_the_policy_and_registration_has_a_notice(self):
        self.assertContains(self.client.get(reverse("home")), reverse("privacy"))
        self.assertContains(self.client.get(reverse("teams:register")), "We collect the names")


from core.models import Season as CoreSeason  # noqa: E402


class PrivacyRequestTests(TestCase):
    def setUp(self):
        from teams import services
        from teams.tests import registration

        self.team = services.register_team(CoreSeason.current(), registration(
            members=(("Mo Member", "mo@example.edu", None, {"cf_x": "y"}),)))

    def test_export_includes_memberships_and_activity(self):
        from core.privacy import export_person

        data = export_person("captain@example.edu")
        self.assertEqual(data["account"]["email"], "captain@example.edu")
        self.assertEqual(data["team_memberships"][0]["team_id"], self.team.team_id)
        self.assertTrue(data["activity"])

    def test_erase_member_removes_them_and_scrubs_the_timeline(self):
        from core.models import AuditEvent
        from core.privacy import erase_person
        from teams.models import TeamMember

        AuditEvent.objects.create(team=self.team, kind="x", message="Added Mo Member (mo@example.edu).")
        erase_person("mo@example.edu")
        self.assertFalse(TeamMember.objects.filter(email="mo@example.edu").exists())
        self.assertFalse(AuditEvent.objects.filter(message__icontains="mo@example.edu").exists())
        self.assertFalse(AuditEvent.objects.filter(message__icontains="Mo Member").exists())

    def test_erase_captain_anonymizes_and_deletes_account(self):
        from accounts.models import User
        from core.privacy import REMOVED_NAME, erase_person

        erase_person("captain@example.edu")
        self.team.refresh_from_db()
        self.assertEqual(self.team.captain.full_name, REMOVED_NAME)
        self.assertFalse(User.objects.filter(email="captain@example.edu").exists())

    def test_erase_command_is_a_dry_run_without_yes(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("privacy_erase", "mo@example.edu", stdout=out)
        self.assertIn("Dry run", out.getvalue())
        self.assertTrue(self.team.members.filter(email="mo@example.edu").exists())

    def test_purge_only_past_seasons(self):
        from django.core.management import CommandError, call_command

        with self.assertRaises(CommandError):
            call_command("privacy_purge_season", CoreSeason.current().code, "--yes")


class SiteUrlCacheTests(TestCase):
    def test_links_dont_query_portal_settings_each_time(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from core.models import PortalSettings, site_url

        site_url()
        with CaptureQueriesContext(connection) as queries:
            for _ in range(5):
                site_url()
        self.assertFalse([q for q in queries.captured_queries if "portalsettings" in q["sql"]])
        portal = PortalSettings.load()
        portal.base_url = "https://example.test"
        with self.settings(ALLOWED_HOSTS=["example.test"]):
            portal.save()
            self.assertEqual(site_url(), "https://example.test")


class AdminHelpTextTests(TestCase):
    def test_no_hold_down_control_hint_on_multi_selects(self):
        from django.urls import reverse

        from teams.tests import staff_user

        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        for name in ["admin:competitions_competition_add", "admin:core_event_add", "admin:accounts_rolemapping_add"]:
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "Hold down")


class EmailLogTests(TestCase):
    def setUp(self):
        from teams.tests import staff_user

        self.admin = staff_user("admin@wccomps.org", "circus-admins")

    def test_every_send_is_logged_with_its_team(self):
        from django.core import mail

        from core.emails import send_system_email
        from core.models import EmailLog
        from teams import services as team_services
        from teams.tests import registration

        team = team_services.register_team(Season.current(), registration())
        mail.outbox.clear()
        EmailLog.objects.all().delete()
        send_system_email(["a@example.edu"], "Hello", "test", {"team": team, "sender": "x"})
        log = EmailLog.objects.get()
        self.assertEqual((log.to, log.status, log.template, log.team_id), ("a@example.edu", "sent", "test", team.pk))
        self.assertIn("Hello", log.subject)

    def test_failures_are_logged_and_still_raised(self):
        from smtplib import SMTPAuthenticationError

        from core.emails import send_system_email
        from core.models import EmailLog

        with patch("core.emails.send_mail", side_effect=SMTPAuthenticationError(535, b"Bad credentials")):
            with self.assertRaises(SMTPAuthenticationError):
                send_system_email("a@example.edu", "Hello", "test", {"sender": "x"})
        log = EmailLog.objects.get()
        self.assertEqual(log.status, "failed")
        self.assertIn("Bad credentials", log.error)

    def test_admins_see_the_log_and_send_a_test(self):
        from django.core import mail

        from core.models import EmailLog

        self.client.force_login(self.admin)
        self.client.post(reverse("admin:core_emaillog_send_test"), {"to": "joe@example.org"})
        self.assertEqual(mail.outbox[-1].to, ["joe@example.org"])
        self.assertTrue(EmailLog.objects.filter(to="joe@example.org", template="test", status="sent").exists())
        listing = self.client.get(reverse("admin:core_emaillog_changelist"))
        self.assertContains(listing, "joe@example.org")
        self.assertContains(listing, "Accepted by the mail server")
        self.assertContains(self.client.get(reverse("admin:index")), 'href="/admin/core/emaillog/"')

    def test_organizers_dont_see_it(self):
        from teams.tests import west_organizer

        self.client.force_login(west_organizer())
        self.assertEqual(self.client.get(reverse("admin:core_emaillog_changelist")).status_code, 403)

    def test_erasing_a_person_removes_their_email_log(self):
        from core.models import EmailLog
        from core.privacy import erase_person

        EmailLog.objects.create(to="gone@example.edu", subject="s", template="t", status="sent")
        erase_person("gone@example.edu")
        self.assertFalse(EmailLog.objects.exists())


class AdminStylesTests(TestCase):
    def test_portal_css_is_loaded_for_the_related_field_menu(self):
        from teams.tests import staff_user

        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.assertContains(self.client.get(reverse("admin:index")), "admin/css/portal.css")
