import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections, transaction
from django.templatetags.static import static
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse

from accounts.models import RoleMapping, User
from core.models import (
    AuditEvent, PaymentPage, PortalSettings, PresentationRole, Region, RegionSchedule, Season, TeamState,
    TeamTransition,
)

from . import csv_import, services, team_ids
from .models import Team, TeamMember
from .services import Registration, TeamRuleError

PASSWORD = "correct-horse-battery-staple"
OVERLONG_TEAM_EMAIL = f"{'a' * 64}@{'b' * 63}.{'c' * 63}.{'d' * 58}.edu"


def registration(**overrides):
    data = dict(
        school_name="Lincoln University",
        school_city="Portland",
        school_state="OR",
        region=Region.objects.get(code="western"),
        captain_name="Casey Captain",
        captain_email="captain@example.edu",
        coach_name="Cory Coach",
        coach_email="coach@example.edu",
        password=PASSWORD,
        members=(),
    )
    data.update(overrides)
    return Registration(**data)


def links_in(message):
    return re.findall(r"https?://\S+", message.body)


def path_of(url):
    return re.sub(r"^https?://[^/]+", "", url)


def staff_user(email, *groups):
    user = User.objects.create_user(email=email, password=None)
    user.auth_source = User.Source.OIDC
    user.oidc_sub = email
    user.oidc_groups = list(groups)
    user.save()
    return user


class TeamIdTests(TestCase):
    def test_generated_ids_validate(self):
        for _ in range(200):
            team_id = team_ids.make_team_id("26")
            self.assertTrue(team_ids.is_valid(team_id), team_id)
            self.assertRegex(team_id, r"^C26-[2-9A-HJKMNP-Z]{5}$")

    def test_single_typo_is_rejected(self):
        team_id = team_ids.make_team_id("26")
        body = team_id[4:]
        for i in range(5):
            for ch in team_ids.ALPHABET:
                if ch != body[i]:
                    typo = team_id[:4] + body[:i] + ch + body[i + 1:]
                    self.assertFalse(team_ids.is_valid(typo), typo)

    def test_find_in_subject(self):
        team_id = team_ids.make_team_id("26")
        subject = f"Re: question about scoring ({team_id.lower()})"
        self.assertEqual(team_ids.find_in_text(subject), [team_id])
        self.assertEqual(team_ids.find_in_text("C26-22223"), [])  # bad check char

    def test_letter_season_codes(self):
        for code in ("CD27", "cd27", "AB12CD"):
            team_id = team_ids.make_team_id(code)
            self.assertTrue(team_id.startswith(f"C{code.upper()}-"), team_id)
            self.assertTrue(team_ids.is_valid(team_id), team_id)
            self.assertEqual(team_ids.find_in_text(f"Re: {team_id} roster"), [team_id])


class SeasonCodeTests(TestCase):
    def test_codes_are_two_to_six_letters_or_numbers(self):
        from django.core.exceptions import ValidationError

        for code in ("27", "CD27", "C25O", "AB12CD", "WRCCDC"):
            Season(name=f"Season {code}", code=code).full_clean()
        for code in ("C", "CD-27", "CD 27", "ABCDEFG", "CD27É"):
            with self.subTest(code=code), self.assertRaises(ValidationError):
                Season(name=f"Season {code}", code=code).full_clean()

    def test_letter_code_season_can_register(self):
        season = Season.current()
        season.code = "CD27"
        season.save()
        self.assertTrue(season.can_register)
        team = services.register_team(season, registration())
        self.assertTrue(team.team_id.startswith("CCD27-"))


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentRegistrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_only_one_team_can_claim_the_same_coach(self):
        start = Barrier(2)

        def register(n):
            try:
                reg = registration(school_name=f"School {n}", captain_email=f"{n}@example.edu")
                start.wait(timeout=5)
                services.register_team(Season.current(), reg)
                return "registered"
            except TeamRuleError as exc:
                return str(exc)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(register, (1, 2)))
        self.assertEqual(results.count("registered"), 1)
        self.assertIn("already on a team", " ".join(results))
        self.assertEqual(TeamMember.objects.filter(email="coach@example.edu").count(), 1)


class RegistrationTests(TestCase):
    def setUp(self):
        self.season = Season.current()

    def test_registers_pending_team_and_emails_captain_and_coach(self):
        with self.captureOnCommitCallbacks(execute=True):
            team = services.register_team(self.season, registration())
            self.assertFalse(mail.outbox)
        self.assertIsNotNone(team.coach.invited_at)
        self.assertEqual(team.state.slug, "pending")
        self.assertTrue(team_ids.is_valid(team.team_id))
        self.assertEqual(team.captain.user.email, "captain@example.edu")
        self.assertIsNone(team.coach.user)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["captain@example.edu", "coach@example.edu"])
        self.assertTrue(AuditEvent.objects.filter(team=team, kind="team.registered").exists())

    def test_registration_rollback_sends_no_links(self):
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            services.register_team(self.season, registration())
            transaction.set_rollback(True)
        self.assertFalse(mail.outbox)

    def test_student_email_used_once_per_season_until_archived(self):
        first = services.register_team(self.season, registration())
        # A student can't be on a second team, or coach one.
        for reg in (
            registration(members=(("Casey", "captain@example.edu", None),), captain_email="other@example.edu",
                         coach_email="coach2@example.edu"),
            registration(captain_email="other@example.edu", coach_email="captain@example.edu"),
            registration(captain_email="coach@example.edu", coach_email="coach2@example.edu"),
        ):
            with self.assertRaisesMessage(TeamRuleError, "already on a team"):
                services.register_team(self.season, reg)
        first.state = TeamState.objects.get(slug="archived")
        first.save()
        second = services.register_team(
            self.season, registration(captain_email="coach@example.edu", coach_email="coach2@example.edu"),
        )
        self.assertEqual(second.captain.email, "coach@example.edu")

    def test_school_can_register_more_teams_with_the_same_coach(self):
        first = services.register_team(self.season, registration())
        second = services.register_team(self.season, registration(captain_email="other@example.edu"))
        self.assertEqual(first.school_name, second.school_name)
        self.assertEqual(second.coach.email, "coach@example.edu")

    def test_member_limit(self):
        # CCDC default: 8 competitors including the captain.
        members = tuple((f"M{i}", f"m{i}@example.edu", None) for i in range(8))
        with self.assertRaisesMessage(TeamRuleError, "at most 8"):
            services.register_team(self.season, registration(members=members))

    def test_duplicate_emails_within_team(self):
        with self.assertRaisesMessage(TeamRuleError, "different email"):
            services.register_team(self.season, registration(coach_email="captain@example.edu"))


class VerificationFlowTests(TestCase):
    def setUp(self):
        self.season = Season.current()
        with self.captureOnCommitCallbacks(execute=True):
            self.team = services.register_team(self.season, registration())
        self.captain_link, self.coach_link = None, None
        for message in mail.outbox:
            link = path_of(links_in(message)[0])
            if message.to == ["captain@example.edu"]:
                self.captain_link = link
            else:
                self.coach_link = link
        mail.outbox.clear()

    def test_captain_verifies(self):
        self.client.get(self.captain_link)
        self.team.refresh_from_db()
        self.assertTrue(self.team.captain.is_verified)
        self.assertIsNotNone(User.objects.get(email="captain@example.edu").email_verified_at)

    def test_coach_accepts_and_staff_are_notified_once_both_verified(self):
        from core.models import PortalSettings

        settings = PortalSettings.load()
        settings.staff_notification_email = "staff@wccomps.org"
        settings.save()

        self.client.get(self.captain_link)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.coach_link,
                {"action": "accept", "full_name": "Cory Coach", "password": PASSWORD,
                 "password_confirm": PASSWORD},
            )
        self.assertRedirects(response, f"/team/?team={self.team.team_id}", fetch_redirect_response=False)
        self.team.refresh_from_db()
        self.assertTrue(self.team.coach.is_verified)
        self.assertEqual(self.team.coach.user.email, "coach@example.edu")
        self.assertIsNotNone(self.team.ready_notified_at)
        self.assertEqual([m.to for m in mail.outbox], [["staff@wccomps.org"]])

    def test_concurrent_account_creation_does_not_sign_in_existing_user(self):
        accept = services.accept_invite

        def create_account_then_accept(coach, **kwargs):
            staff_user(coach.email, "circus-organizers")
            return accept(coach, **kwargs)

        with patch.object(services, "accept_invite", create_account_then_accept):
            response = self.client.post(self.coach_link, {
                "action": "accept", "full_name": "Coach", "password": PASSWORD, "password_confirm": PASSWORD,
            })
        self.assertRedirects(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(self.team.coach.user.is_sso)

    def test_coach_declines_and_captain_is_told(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.coach_link, {"action": "decline"})
        self.team.refresh_from_db()
        self.assertIsNotNone(self.team.coach.declined_at)
        self.assertEqual(mail.outbox[0].to, ["captain@example.edu"])

    def test_resend_cannot_reclaim_email_from_another_team(self):
        coach = self.team.coach
        services.decline_coach_invite(coach)
        services.register_team(self.season, registration(
            school_name="Other", captain_email=coach.email, coach_email="other-coach@example.edu",
        ))
        with self.assertRaisesMessage(TeamRuleError, "already on a team"):
            services.resend(coach)
        self.assertIsNotNone(self.team.coach.declined_at)

    def test_changing_coach_invalidates_old_link(self):
        services.change_coach(self.team, full_name="New Coach", email="new@example.edu")
        response = self.client.get(self.coach_link)
        self.assertEqual(response.status_code, 400)

    def test_tampered_token_rejected(self):
        response = self.client.get(self.captain_link.rstrip("/") + "x/")
        self.assertEqual(response.status_code, 400)


class RosterTests(TestCase):
    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.captain = self.team.captain.user

    def test_captain_can_edit_until_approved(self):
        self.client.force_login(self.captain)
        url = reverse("teams:member_add", args=[self.team.team_id])
        response = self.client.post(url, {"full_name": "Ann", "email": "ann@example.edu"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.team.roster), 2)

        self.team.state = TeamState.objects.get(slug="registered")
        self.team.save()
        response = self.client.post(url, {"full_name": "Bob", "email": "bob@example.edu"})
        self.assertEqual(response.status_code, 403)

    def test_team_form_back_links_match_the_actors_team_access(self):
        from core.models import CustomField

        team_id = self.team.team_id
        CustomField.objects.create(key="hotel", label="Hotel", applies_to="team")
        pages = (
            ("member_add", (team_id,), "team-roster"),
            ("member_edit", (team_id, self.team.captain.pk), "team-roster"),
            ("coach_add", (team_id,), "team-roster"),
            ("coach_change", (team_id, self.team.coach.pk), "team-roster"),
            ("team_details", (team_id,), "team-details"),
            ("payment", (team_id,), "team-payment"),
        )
        for user in (west_organizer(), self.captain):
            self.client.force_login(user)
            for name, args, section in pages:
                with self.subTest(name=name, user=user.email):
                    if user == self.captain:
                        back = f"{reverse('teams:dashboard')}?team={team_id}#{section}"
                    else:
                        back = reverse("admin:teams_team_change", args=[self.team.pk])
                    self.assertContains(
                        self.client.get(reverse(f"teams:{name}", args=args)),
                        f'class="back-link" href="{back}"',
                    )

    def test_other_teams_cannot_edit(self):
        other = services.register_team(
            Season.current(),
            registration(school_name="Other College", captain_email="x@example.edu", coach_email="y@example.edu"),
        )
        self.client.force_login(other.captain.user)
        response = self.client.post(
            reverse("teams:member_add", args=[self.team.team_id]),
            {"full_name": "Eve", "email": "eve@example.edu"},
        )
        self.assertEqual(response.status_code, 403)

    def test_captain_email_cannot_be_changed_by_team(self):
        captain = self.team.captain
        with self.assertRaises(TeamRuleError):
            services.update_member(captain, full_name="Casey", email="new@example.edu")


class TransitionTests(TestCase):
    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.approve = TeamTransition.objects.get(from_state__slug="pending", to_state__slug="registered")
        self.organizer = staff_user("org@wccomps.org", "circus-organizers")

    def test_unmet_checks_need_override_and_reason(self):
        with self.assertRaisesMessage(TeamRuleError, "Confirm the warnings"):
            services.apply_transition(self.team, self.approve, actor=self.organizer)
        with self.assertRaisesMessage(TeamRuleError, "reason is required"):
            services.apply_transition(self.team, self.approve, actor=self.organizer, override=True)
        warnings = services.apply_transition(
            self.team, self.approve, actor=self.organizer, override=True, reason="Paying on site"
        )
        self.assertTrue(warnings)
        self.team.refresh_from_db()
        self.assertEqual(self.team.state.slug, "registered")
        event = AuditEvent.objects.get(team=self.team, kind="team.state_changed")
        self.assertIn("Paying on site", event.message)

    def test_stale_transition_and_roster_are_rechecked(self):
        stale = Team.objects.select_related("state").get(pk=self.team.pk)
        TeamTransition.objects.filter(pk=self.approve.pk).update(
            check_verified=False, check_payment=False, check_roster=False, require_reason=True,
        )
        with self.assertRaisesMessage(TeamRuleError, "reason is required"):
            services.apply_transition(self.team, self.approve, actor=self.organizer, override=True)
        services.apply_transition(self.team, self.approve, actor=self.organizer, reason="Reviewed")
        with self.assertRaises(PermissionDenied):
            services.add_member(stale, full_name="Late", email="late@example.edu", actor=stale.captain.user)

    def test_clean_approval(self):
        for member in (self.team.captain, self.team.coach):
            services.mark_verified(member)
        self.team.payment_status = Team.Payment.PAID
        self.team.save()
        self.assertEqual(services.apply_transition(self.team, self.approve, actor=self.organizer), [])

    def test_viewer_cannot_transition(self):
        viewer = staff_user("view@wccomps.org", "circus-viewers")
        self.assertEqual(services.available_transitions(self.team, viewer), [])
        with self.assertRaises(TeamRuleError):
            services.apply_transition(self.team, self.approve, actor=viewer, override=True, reason="x")

    def test_admin_only_transition(self):
        withdrawn = TeamState.objects.get(slug="withdrawn")
        self.team.state = withdrawn
        self.team.save()
        self.assertEqual(services.available_transitions(self.team, self.organizer), [])
        admin = staff_user("admin@wccomps.org", "circus-admins")
        self.assertEqual(len(services.available_transitions(self.team, admin)), 1)

    def test_unarchive_blocked_if_people_moved_on(self):
        archived = TeamState.objects.get(slug="archived")
        self.team.state = archived
        self.team.save()
        services.register_team(
            Season.current(),
            registration(captain_email="coach@example.edu", coach_email="new-coach@example.edu"),
        )
        admin = staff_user("admin@wccomps.org", "circus-admins")
        unarchive = TeamTransition.objects.get(from_state=archived)
        with self.assertRaisesMessage(TeamRuleError, "coach@example.edu"):
            services.apply_transition(self.team, unarchive, actor=admin, reason="mistake")


class AdminPortalTeamTests(TestCase):
    """Team management in the admin portal, by role."""

    def setUp(self):
        self.west = services.register_team(Season.current(), registration())
        self.east = services.register_team(
            Season.current(),
            registration(
                school_name="Eastern Tech",
                region=Region.objects.get(code="eastern"),
                captain_email="e1@example.edu",
                coach_email="e2@example.edu",
            ),
        )
        self.changelist = reverse("admin:teams_team_changelist")

    def change_url(self, team):
        return reverse("admin:teams_team_change", args=[team.pk])

    def west_organizer(self):
        mapping = RoleMapping.objects.create(group_name="circus-org-west", role="organizer")
        mapping.regions.add(Region.objects.get(code="western"))
        return staff_user("west@wccomps.org", "circus-org-west")

    def roster_post(self, team, rows):
        """POST the team change form with the given member rows (dicts)."""
        data = {
            "school_name": team.school_name, "school_city": team.school_city,
            "school_state": team.school_state, "region": team.region_id,
            "payment_status": team.payment_status, "payment_amount": "", "payment_reference": "",
            "members-TOTAL_FORMS": str(len(rows)), "members-INITIAL_FORMS": str(sum(1 for r in rows if r.get("id"))),
            "members-MIN_NUM_FORMS": "0", "members-MAX_NUM_FORMS": "1000",
        }
        for i, row in enumerate(rows):
            for key, value in row.items():
                data[f"members-{i}-{key}"] = value
            data[f"members-{i}-team"] = team.pk
        return self.client.post(self.change_url(team), data)

    def existing_rows(self, team):
        return [
            {"id": m.pk, "full_name": m.full_name, "email": m.email, "presentation_role": ""}
            for m in team.members.order_by("id")
        ]

    def test_region_scoped_organizer(self):
        self.client.force_login(self.west_organizer())
        response = self.client.get(self.changelist)
        self.assertContains(response, self.west.team_id)
        self.assertNotContains(response, self.east.team_id)
        # Teams outside the region don't exist as far as this user is concerned.
        self.assertEqual(self.client.get(self.change_url(self.east)).status_code, 302)
        self.assertFalse(Team.objects.filter(pk=self.east.pk, school_name="Hacked").exists())

    def test_viewer_is_read_only(self):
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        response = self.client.get(self.change_url(self.west))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_change_permission"])
        self.assertFalse(response.context["can_manage"])
        approve = TeamTransition.objects.get(from_state__slug="pending", to_state__slug="registered")
        url = reverse("admin:teams_team_transition", args=[self.west.pk, approve.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_viewer_cannot_open_configuration(self):
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        self.assertEqual(self.client.get("/admin/core/teamstate/").status_code, 403)
        self.assertNotContains(self.client.get("/admin/"), 'href="/admin/core/teamstate/"')

    def test_grader_and_team_user_kept_out(self):
        self.client.force_login(staff_user("grader@wccomps.org", "circus-graders"))
        self.assertEqual(self.client.get(self.changelist, follow=True).status_code, 403)
        self.client.force_login(self.west.captain.user)
        self.assertEqual(self.client.get("/admin/", follow=True).status_code, 403)

    def test_search_by_member_email(self):
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        response = self.client.get(self.changelist, {"q": "e2@example.edu"})
        self.assertContains(response, self.east.team_id)
        self.assertNotContains(response, self.west.team_id)

    def test_csv_export_action(self):
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        response = self.client.post(self.changelist, {
            "action": "export_csv", "_selected_action": [self.west.pk, self.east.pk],
        })
        body = response.content.decode()
        self.assertIn(self.west.team_id, body)
        self.assertIn(self.east.team_id, body)

    def test_transition_page_with_warnings(self):
        self.client.force_login(staff_user("org@wccomps.org", "circus-organizers"))
        approve = TeamTransition.objects.get(from_state__slug="pending", to_state__slug="registered")
        url = reverse("admin:teams_team_transition", args=[self.west.pk, approve.pk])
        self.assertContains(self.client.get(url), "Payment is Unpaid")
        response = self.client.post(url, {"reason": "PO coming"})
        self.assertEqual(response.status_code, 200)  # override box not ticked
        response = self.client.post(url, {"reason": "PO coming", "override": "on"})
        self.assertRedirects(response, self.change_url(self.west))
        self.west.refresh_from_db()
        self.assertEqual(self.west.state.slug, "registered")

    def test_roster_add_member_is_logged(self):
        self.client.force_login(staff_user("org@wccomps.org", "circus-organizers"))
        rows = self.existing_rows(self.west) + [{"full_name": "Ann", "email": "ANN@example.edu", "presentation_role": ""}]
        response = self.roster_post(self.west, rows)
        self.assertEqual(response.status_code, 302, response.context and response.context.get("errors"))
        added = self.west.members.get(email="ann@example.edu")
        self.assertEqual(added.kind, TeamMember.Kind.MEMBER)
        self.assertTrue(AuditEvent.objects.filter(team=self.west, kind="roster.added").exists())

    def test_roster_rejects_email_on_another_team(self):
        self.client.force_login(staff_user("org@wccomps.org", "circus-organizers"))
        rows = self.existing_rows(self.west) + [{"full_name": "Dup", "email": "e1@example.edu", "presentation_role": ""}]
        response = self.roster_post(self.west, rows)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.west.members.filter(email="e1@example.edu").exists())

    def test_roster_cannot_remove_captain(self):
        self.client.force_login(staff_user("org@wccomps.org", "circus-organizers"))
        rows = self.existing_rows(self.west)
        captain_row = next(r for r in rows if r["id"] == self.west.captain.pk)
        captain_row["DELETE"] = "on"
        self.assertEqual(self.roster_post(self.west, rows).status_code, 200)
        self.assertIsNotNone(Team.objects.get(pk=self.west.pk).captain)

    def test_change_coach_page(self):
        self.client.force_login(staff_user("org@wccomps.org", "circus-organizers"))
        old = self.west.coach
        url = reverse("admin:teams_team_coach", args=[self.west.pk]) + f"?replace={old.pk}"
        response = self.client.post(url, {"full_name": "New Coach", "email": "newcoach@example.edu"})
        self.assertRedirects(response, self.change_url(self.west))
        self.assertEqual(Team.objects.get(pk=self.west.pk).coach.email, "newcoach@example.edu")

    def test_admins_add_teams_through_the_staff_form(self):
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.assertContains(self.client.get(reverse("admin:teams_team_add")), "Create Team")

    def test_dashboard_cards(self):
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        response = self.client.get("/admin/")
        self.assertContains(response, "Teams pending review")
        self.assertContains(response, f"{self.changelist}?season__id__exact=")
        self.assertContains(response, 'href="/admin/core/teamstate/"')
        self.assertContains(response, "Settings and Access")
        self.assertEqual(response.context["stats"][0]["value"], 2)  # both setUp teams are pending

    def test_dashboard_counts_follow_region_scope(self):
        self.client.force_login(self.west_organizer())
        response = self.client.get("/admin/")
        self.assertEqual(response.context["stats"][0]["value"], 1)
        self.assertNotContains(response, "Upcoming events")

    def test_admin_can_open_configuration(self):
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.assertEqual(self.client.get("/admin/core/teamstate/").status_code, 200)

    def test_staff_land_in_portal(self):
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        self.assertRedirects(self.client.get("/"), reverse("staff:home"), target_status_code=302)
        self.assertRedirects(self.client.get(reverse("staff:home")), "/admin/")


class PaymentPageTests(TestCase):
    def test_merge_fields_are_escaped(self):
        team = services.register_team(
            Season.current(), registration(school_name="<script>alert(1)</script> U")
        )
        self.client.force_login(team.captain.user)
        response = self.client.get(reverse("teams:payment", args=[team.team_id]))
        self.assertContains(response, team.team_id)
        self.assertNotContains(response, "<script>")

    def test_region_page_overrides_default(self):
        team = services.register_team(Season.current(), registration())
        PaymentPage.objects.create(
            season=team.season, region=team.region, amount="$99", body="West pays {{amount}}"
        )
        self.client.force_login(team.captain.user)
        self.assertContains(self.client.get(reverse("teams:payment", args=[team.team_id])), "West pays $99")


class RegisterViewTests(TestCase):
    def test_full_form(self):
        TeamState.objects.filter(is_initial=True).update(team_label="Awaiting screening")
        url = reverse("teams:register")
        self.assertNotContains(self.client.get(url), "Registration starts as")
        data = {
            "school_name": "Lincoln University", "school_city": "Portland", "school_state": "OR",
            "region": Region.objects.get(code="western").id,
            "captain_name": "Casey", "captain_email": "casey@example.edu",
            "password": PASSWORD, "password_confirm": PASSWORD, "captain_student_status": "undergraduate",
            "coaches-TOTAL_FORMS": "1", "coaches-INITIAL_FORMS": "0",
            "coaches-0-full_name": "Cory", "coaches-0-email": "cory@example.edu",
            "members-TOTAL_FORMS": "5", "members-INITIAL_FORMS": "0",
            "members-0-full_name": "Ann", "members-0-email": "ann@example.edu",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get()
        self.assertEqual(len(team.roster), 2)
        # Logged in as the captain afterwards and shown the configured team-facing status.
        self.assertContains(
            self.client.get(response["Location"]),
            f"Team {team.team_id} created. Registration status: Awaiting screening.",
        )

    def test_captain_only_registration_from_rendered_form(self):
        PortalSettings.objects.update(
            min_team_members=1, max_team_members=1, max_alternates=0, min_coaches=0, max_coaches=0,
        )
        Season.current().region_schedules.update(
            min_members=1, max_members=1, max_alternates=0, min_coaches=0, max_coaches=0,
        )
        url = reverse("teams:register")
        page = self.client.get(url)
        self.assertNotContains(page, 'id="coaches-section"')
        self.assertNotContains(page, 'id="members-section"')
        management = dict(re.findall(
            r'<input type="hidden" name="((?:coaches|members)-[^"]+)" value="([^"]*)"',
            page.content.decode(),
        ))
        response = self.client.post(url, {
            **management,
            "school_name": "Lincoln University", "school_city": "Portland", "school_state": "OR",
            "region": Region.objects.get(code="western").pk,
            "captain_name": "Casey", "captain_email": "casey@example.edu",
            "password": PASSWORD, "password_confirm": PASSWORD, "captain_student_status": "undergraduate",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(Team.objects.get().members.values_list("kind", flat=True)), ["captain"])

    def test_closed_registration(self):
        Season.objects.update(registration_open=False)
        self.assertContains(self.client.get(reverse("teams:register")), "Registration is closed")

    def test_nationals_not_selectable(self):
        response = self.client.get(reverse("teams:register"))
        self.assertNotContains(response, ">Nationals<")


class LoginThrottleTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_lockout_after_failures(self):
        services.register_team(Season.current(), registration())
        for _ in range(5):
            self.client.post(reverse("accounts:login"), {"username": "captain@example.edu", "password": "wrong"})
        response = self.client.post(
            reverse("accounts:login"), {"username": "captain@example.edu", "password": PASSWORD}
        )
        self.assertContains(response, "Too many failed attempts")


def _register_data(coaches=(), members=(), **overrides):
    data = {
        "school_name": "Riverside College", "school_city": "Austin", "school_state": "TX",
        "region": Region.objects.get(code="western").id,
        "captain_name": "Robin", "captain_email": "robin@example.edu",
        "password": PASSWORD, "password_confirm": PASSWORD, "captain_student_status": "undergraduate",
    }
    for prefix, rows in (("coaches", coaches), ("members", members)):
        data[f"{prefix}-TOTAL_FORMS"] = str(len(rows))
        data[f"{prefix}-INITIAL_FORMS"] = "0"
        for i, (name, email) in enumerate(rows):
            data[f"{prefix}-{i}-full_name"] = name
            data[f"{prefix}-{i}-email"] = email
    data.update(overrides)
    return data


class RegistrationValidationTests(TestCase):
    def setUp(self):
        self.existing = services.register_team(Season.current(), registration())
        cache.clear()

    def form_data(self, **overrides):
        overrides.setdefault("members-TOTAL_FORMS", "5")
        return _register_data(coaches=(("Sam", "sam@example.edu"),), **overrides)

    def post(self, **overrides):
        return self.client.post(reverse("teams:register"), self.form_data(**overrides))

    def test_taken_coach_and_member_emails_are_field_errors(self):
        response = self.post(**{
            "coaches-0-email": "captain@example.edu",
            "members-1-full_name": "Ann", "members-1-email": "CAPTAIN@example.edu",
        })
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context["coaches"][0], "email", services.EMAIL_TAKEN)
        self.assertFormError(response.context["members"][1], "email", services.EMAIL_TAKEN)

    def test_coach_of_another_team_can_coach_this_one(self):
        response = self.post(**{"coaches-0-email": "coach@example.edu"})
        self.assertEqual(response.status_code, 302)

    def test_login_links_keep_the_regional_registration_path(self):
        region = Region.objects.get(code="western")
        url = reverse("teams:register_region", args=[region.registration_code])
        login_url = reverse("accounts:login", query={"next": url})
        page = self.client.get(f"{url}?unrelated=1")
        self.assertContains(page, f'href="{login_url}" id="registration-login"')
        self.assertEqual(page.context["form"]["region"].initial, region.pk)

        User.objects.create_user(email="robin@example.edu", password=PASSWORD)
        response = self.client.post(url, self.form_data())
        self.assertContains(response, "An account already exists for this email.")
        self.assertContains(response, f'<a href="{login_url}">Log in</a> first,')
        self.assertContains(response, 'href="#id_captain_email"')

    def test_closed_regional_login_uses_default_team_info_destination(self):
        region = Region.objects.get(code="western")
        url = reverse("teams:register_region", args=[region.registration_code])
        Season.objects.update(registration_open=False)
        login_url = reverse("accounts:login")
        page = self.client.get(url)
        self.assertContains(page, f'href="{login_url}" role="button" class="secondary outline"')
        self.assertNotContains(page, reverse("accounts:login", query={"next": url}))
        response = self.client.post(login_url, {"username": self.existing.captain.email, "password": PASSWORD})
        self.assertRedirects(response, reverse("teams:dashboard"), fetch_redirect_response=False)

    def test_summary_links_to_school_member_and_coach_errors(self):
        response = self.post(school_name="", **{
            "coaches-0-email": "",
            "members-1-full_name": "Ann",
            "members-1-email": "not-an-email",
        })
        self.assertContains(response, 'id="registration-errors" tabindex="-1"')
        for target in ("id_school_name", "coaches-0-heading", "id_members-1-email"):
            self.assertContains(response, f'href="#{target}"')
            self.assertContains(response, f'id="{target}"')
        self.assertContains(response, 'id="id_members-1-email_error"')
        self.assertContains(response, "Enter both a name and an email")
        self.assertFormError(
            response.context["coaches"][0], None, "Enter both a name and an email, or leave both blank.",
        )

    def test_correcting_format_error_preserves_unrelated_email_errors(self):
        data = {
            "members-0-full_name": "Invalid", "members-0-email": "bad-email",
            "members-1-full_name": "Repeated", "members-1-email": "sam@example.edu",
            "members-2-full_name": "Taken", "members-2-email": "coach@example.edu",
        }
        draft = self.post(**data)
        self.assertContains(draft, 'href="#id_members-0-email"')
        retry = self.post(**{**data, "members-0-email": "corrected@example.edu"})
        self.assertNotContains(retry, 'href="#id_members-0-email"')
        for response in (draft, retry):
            self.assertContains(response, 'href="#id_members-1-email"')
            self.assertContains(response, 'href="#id_members-2-email"')
            members = response.context["members"]
            self.assertIn("already used elsewhere", members[1].errors["email"][0])
            self.assertFormError(members[2], "email", services.EMAIL_TAKEN)

    def test_coach_same_as_captain(self):
        response = self.post(**{"coaches-0-email": "robin@example.edu"})
        self.assertIn("already used elsewhere", response.context["coaches"][0].errors["email"][0])

    def test_school_registers_another_team_with_its_own_captain(self):
        response = self.post(school_name="the lincoln university.")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Team.objects.count(), 2)

    def test_archived_school_does_not_warn(self):
        self.existing.state = TeamState.objects.get(slug="archived")
        self.existing.save()
        self.assertEqual(self.post(school_name="Lincoln University").status_code, 302)

    def test_normalize_school(self):
        self.assertEqual(services.normalize_school("The Lincoln  University."), "lincoln university")
        self.assertEqual(services.normalize_school("Texas A&M"), "texas a and m")


class RegisterCheckTests(TestCase):
    def setUp(self):
        services.register_team(Season.current(), registration())
        cache.clear()

    def check(self, field, value):
        return self.client.get(reverse("teams:register_check"), {"field": field, "value": value})

    def test_email_checks(self):
        self.assertEqual(self.check("coach_email", "new@example.edu").json()["status"], "ok")
        taken = self.check("member_email", "Coach@Example.edu").json()
        self.assertEqual((taken["status"], taken["code"]), ("error", "email_taken"))
        account = self.check("captain_email", "captain@example.edu").json()
        self.assertEqual(account["code"], "email_taken")

    def test_live_email_format_validation_matches_submit(self):
        for value in ("not-an-email", OVERLONG_TEAM_EMAIL):
            with self.subTest(value=value):
                response = self.check("member_email", value)
                self.assertEqual(response.json()["code"], "email_format")
        self.assertEqual(self.check("member_email", "corrected@example.edu").json()["status"], "ok")

    def test_account_exists_for_captain_only(self):
        User.objects.create_user(email="old@example.edu", password=PASSWORD)
        self.assertEqual(self.check("captain_email", "old@example.edu").json()["code"], "account_exists")
        self.assertEqual(self.check("coach_email", "old@example.edu").json()["status"], "ok")

    def test_school_warning(self):
        self.assertEqual(self.check("school_name", "Lincoln University").json()["status"], "warning")
        self.assertEqual(self.check("school_name", "Other U").json()["status"], "ok")

    def test_rate_limited(self):
        from teams.views import LIVE_CHECK_LIMIT

        for _ in range(LIVE_CHECK_LIMIT):
            self.check("school_name", "x")
        self.assertEqual(self.check("school_name", "x").status_code, 429)


class CustomFieldTests(TestCase):
    """Configurable registration questions, e.g. dietary restrictions per person."""

    def setUp(self):
        from core.models import CustomField

        cache.clear()
        self.diet = CustomField.objects.create(
            label="Dietary restrictions", key="dietary", applies_to="person",
            field_type="multi", choices="Vegetarian\nVegan\nGluten-free", ask_coach=True,
        )
        self.medical = CustomField.objects.create(
            label="Medical conditions", key="medical", applies_to="person",
            field_type="long_text", sensitive=True,
        )
        self.hotel = CustomField.objects.create(
            label="Needs a hotel", key="hotel", applies_to="team", field_type="yes_no", required=True,
        )

    def form_data(self, **overrides):
        data = {
            "school_name": "Riverside College", "school_city": "Austin", "school_state": "TX",
            "region": Region.objects.get(code="western").id,
            "captain_name": "Robin", "captain_email": "robin@example.edu",
            "password": PASSWORD, "password_confirm": PASSWORD, "captain_student_status": "undergraduate",
            "coaches-TOTAL_FORMS": "1", "coaches-INITIAL_FORMS": "0",
            "coaches-0-full_name": "Sam", "coaches-0-email": "sam@example.edu",
            "members-TOTAL_FORMS": "2", "members-INITIAL_FORMS": "0",
            "cf_hotel": "yes",
            "captain_cf_dietary": ["Vegan"],
            "members-0-full_name": "Mo", "members-0-email": "mo@example.edu",
        }
        data.update(overrides)
        return data

    def confirm_mo(self, **overrides):
        """Mo gives their own details from their verification link."""
        mo = TeamMember.objects.get(email="mo@example.edu")
        data = {
            "full_name": "Mo", "student_status": "part_time",
            "cf_dietary": ["Vegetarian", "Gluten-free"], "cf_medical": "Peanut allergy",
        }
        data.update(overrides)
        return self.client.post(reverse("teams:verify", args=[services.make_member_token(mo)]), data)

    def register_and_confirm_mo(self):
        self.client.post(reverse("teams:register"), self.form_data())
        self.confirm_mo()
        return Team.objects.get(school_name="Riverside College")

    def test_registration_stores_answers(self):
        response = self.client.post(reverse("teams:register"), self.form_data())
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get(school_name="Riverside College")
        self.assertEqual(team.answers, {"hotel": "yes"})
        self.assertEqual(team.captain.answers, {"dietary": ["Vegan"]})
        self.assertEqual(team.captain.student_status, "undergraduate")
        mo = team.members.get(email="mo@example.edu")
        self.assertEqual((mo.answers, mo.student_status), ({}, ""))
        page = self.client.get(reverse("teams:dashboard"))
        self.assertContains(page, "Details not confirmed yet")

        self.assertContains(self.confirm_mo(), "You're on the team")
        mo.refresh_from_db()
        self.assertEqual(mo.answers, {"dietary": ["Vegetarian", "Gluten-free"], "medical": "Peanut allergy"})
        self.assertEqual(mo.student_status, "part_time")
        self.assertTrue(mo.is_verified)
        page = self.client.get(reverse("teams:dashboard"))
        self.assertContains(page, "Part-time student")
        self.assertContains(page, "Dietary restrictions: Vegetarian, Gluten-free")
        self.assertContains(page, "Needs a hotel")

    def test_required_team_question_is_enforced(self):
        response = self.client.post(reverse("teams:register"), self.form_data(cf_hotel=""))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Team.objects.filter(school_name="Riverside College").exists())

    def test_members_answer_required_questions_themselves(self):
        self.diet.required = True
        self.diet.save()
        self.assertNotContains(self.client.get(reverse("teams:register")), 'name="members-0-cf_dietary"')
        # The register page asks members only for their name and email.
        self.assertEqual(self.client.post(reverse("teams:register"), self.form_data()).status_code, 302)
        response = self.confirm_mo(cf_dietary=[], student_status="")
        self.assertEqual(set(response.context["form"].errors), {"cf_dietary", "student_status"})
        self.assertFalse(TeamMember.objects.get(email="mo@example.edu").is_verified)

    def test_checklist_reports_missing_answers(self):
        team = services.register_team(Season.current(), registration())
        labels = [label for _, label, done in services.checklist(team) if not done]
        self.assertTrue(any("Needs a hotel" in label for label in labels))
        services.update_team_answers(team, {"hotel": "no"})
        labels = [label for _, label, done in services.checklist(team) if not done]
        self.assertFalse(any("Registration questions" in label for label in labels))

    def test_member_edit_and_team_details(self):
        self.client.post(reverse("teams:register"), self.form_data())
        team = Team.objects.get(school_name="Riverside College")
        mo = team.members.get(email="mo@example.edu")
        url = reverse("teams:member_edit", args=[team.team_id, mo.pk])
        self.client.post(url, {"full_name": "Mo", "email": "mo@example.edu", "cf_dietary": ["Vegan"]})
        mo.refresh_from_db()
        self.assertEqual(mo.answers, {"dietary": ["Vegan"]})
        # Timeline gets labels, never the (possibly sensitive) values.
        event = team.events.filter(kind="roster.updated").first()
        self.assertIn("dietary restrictions", event.message)
        self.assertNotIn("Vegan", event.message)
        self.client.post(reverse("teams:team_details", args=[team.team_id]), {"cf_hotel": "no"})
        team.refresh_from_db()
        self.assertEqual(team.answers, {"hotel": "no"})

    def test_edit_coach_answers_without_presentation_roles(self):
        PresentationRole.objects.all().delete()
        team = services.register_team(Season.current(), registration())
        coach = team.coach
        self.client.force_login(team.captain.user)
        url = reverse("teams:member_edit", args=[team.team_id, coach.pk])
        self.assertContains(self.client.get(url), "Dietary restrictions")
        response = self.client.post(url, {
            "full_name": "Not the coach", "email": "other@example.edu", "cf_dietary": ["Vegan"],
        })
        self.assertEqual(response.status_code, 302)
        coach.refresh_from_db()
        self.assertEqual(coach.answers, {"dietary": ["Vegan"]})
        self.assertEqual((coach.full_name, coach.email), ("Cory Coach", "coach@example.edu"))

    def test_coach_answers_on_invite(self):
        team = services.register_team(Season.current(), registration())
        token = services.make_member_token(team.coach)
        self.client.post(reverse("teams:invite", args=[token]), {
            "action": "accept", "full_name": "Cory Coach", "password": PASSWORD,
            "password_confirm": PASSWORD, "cf_dietary": ["Vegetarian"],
        })
        coach = TeamMember.objects.get(team=team, kind=TeamMember.Kind.COACH)
        self.assertEqual(coach.answers, {"dietary": ["Vegetarian"]})

    def test_admin_shows_and_hides_sensitive_answers(self):
        team = self.register_and_confirm_mo()
        self.client.logout()
        url = reverse("admin:teams_team_change", args=[team.pk])
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.assertContains(self.client.get(url), "Peanut allergy")
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        page = self.client.get(url)
        self.assertContains(page, "Vegetarian, Gluten-free")
        self.assertNotContains(page, "Peanut allergy")

    def test_people_csv(self):
        team = self.register_and_confirm_mo()
        self.client.logout()
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        response = self.client.post(reverse("admin:teams_team_changelist"), {
            "action": "export_people_csv", "_selected_action": [team.pk],
        })
        body = response.content.decode()
        self.assertIn("Dietary restrictions,Medical conditions", body)
        self.assertIn("Mo,Member,mo@example.edu,,\"Vegetarian, Gluten-free\",Peanut allergy", body)


class CcdcRegionTests(TestCase):
    def test_nine_regionals_cover_every_state_once(self):
        from core.us_states import CODES

        regions = Region.objects.filter(active=True, selectable_at_registration=True)
        self.assertEqual(
            sorted(r.name for r in regions),
            ["At Large", "Mid-Atlantic", "Mid-West", "Northeast", "Pacific Rim",
             "Rocky Mountain", "Southeast", "Southwest", "Western"],
        )
        codes = [c for r in regions for c in r.state_codes]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(set(codes), CODES)

    def test_register_page_maps_states_to_regions(self):
        page = self.client.get(reverse("teams:register"))
        self.assertEqual(page.context["form"].state_regions["TX"], Region.objects.get(code="southwest").id)
        self.assertContains(page, 'id="state-regions"')


def west_organizer():
    mapping, _ = RoleMapping.objects.get_or_create(group_name="circus-org-west", role="organizer")
    mapping.regions.add(Region.objects.get(code="western"))
    return staff_user("west@wccomps.org", "circus-org-west")


CSV = (
    "team,school_name,school_city,school_state,region,role,name,email,graduate\n"
    "a,Alpha College,Fresno,CA,Western,captain,Ann Cap,ann@alpha.edu,\n"
    "a,,,,,coach,Al Coach,al@alpha.edu,\n"
    "a,,,,,member,Amy M,amy@alpha.edu,yes\n"
    "a,,,,,alternate,Abe Alt,abe@alpha.edu,\n"
    "b,Beta University,Reno,Nevada,western,captain,Bo Cap,bo@beta.edu,\n"
    "b,,,,,coach,Bea Coach,bea@beta.edu,\n"
    "c,Gamma Tech,Austin,TX,Southwest,captain,Gus,gus@gamma.edu,\n"
    "d,Delta College,Mesa,AZ,Western,captain,Dee,dee@delta.edu,\n"
)


class StaffCreateTeamTests(TestCase):
    def setUp(self):
        self.organizer = west_organizer()
        self.client.force_login(self.organizer)
        # Registration closed: staff can still add teams.
        Season.objects.filter(pk=Season.current().pk).update(registration_open=False)

    def post_add(self, **overrides):
        data = {
            "school_name": "Lincoln University", "school_city": "Portland", "school_state": "CA",
            "region": Region.objects.get(code="western").pk,
            "captain_name": "Casey Captain", "captain_email": "captain@example.edu",
            "coach_name": "Cory Coach", "coach_email": "coach@example.edu", "send_invites": "on",
        }
        data.update(overrides)
        return self.client.post(reverse("admin:teams_team_add"), data)

    def test_organizer_creates_team_and_captain_sets_up_account(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.post_add()
        team = Team.objects.get()
        self.assertRedirects(response, reverse("admin:teams_team_change", args=[team.pk]))
        self.assertEqual(team.state.slug, "pending")
        self.assertIsNone(team.captain.user)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["captain@example.edu", "coach@example.edu"])
        self.assertTrue(AuditEvent.objects.filter(team=team, kind="team.created").exists())

        captain_mail = next(m for m in mail.outbox if m.to == ["captain@example.edu"])
        self.client.logout()
        link = path_of(links_in(captain_mail)[0])
        page = self.client.get(link)
        self.assertContains(page, "Captain invitation")
        self.assertNotContains(page, "decline")
        self.client.post(link, {"action": "accept", "full_name": "Casey Captain", "student_status": "graduate",
                                "password": PASSWORD, "password_confirm": PASSWORD})
        captain = Team.objects.get().captain
        self.assertTrue(captain.is_verified)
        self.assertEqual(captain.student_status, "graduate")
        self.assertEqual(captain.user.email, "captain@example.edu")

    def test_other_region_is_refused(self):
        response = self.post_add(region=Region.objects.get(code="southwest").pk)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Team.objects.exists())

    def test_no_emails_when_switched_off(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.post_add(send_invites="")
        self.assertEqual(len(mail.outbox), 0)

    def test_viewer_cannot_add(self):
        RoleMapping.objects.create(group_name="circus-viewers-x", role="viewer").regions.add(
            Region.objects.get(code="western")
        )
        self.client.force_login(staff_user("v@wccomps.org", "circus-viewers-x"))
        self.assertEqual(self.client.get(reverse("admin:teams_team_add")).status_code, 403)


class CsvImportTests(TestCase):
    def setUp(self):
        self.organizer = west_organizer()
        self.client.force_login(self.organizer)
        self.url = reverse("admin:teams_team_import_csv")

    def upload(self, text):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return self.client.post(self.url, {
            "step": "preview", "file": SimpleUploadedFile("teams.csv", text.encode()),
            "send_invites": "on",
        })

    def confirm(self, preview, *, include_season=True):
        data = {"step": "import", "csv_text": preview.context["csv_text"], "send_invites": "on"}
        if include_season:
            data["preview_season"] = preview.context["season"].pk
        return self.client.post(self.url, data)

    def switch_seasons(self, old):
        Season.objects.filter(pk=old.pk).update(is_current=False)
        Season.objects.create(name="Next season", code="NEXT", is_current=True)

    def assert_preview_rejected(self, response):
        self.assertContains(response, "Check the file again before importing.")
        self.assertFalse(Team.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(kind="teams.imported").exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_template_download(self):
        response = self.client.get(self.url + "?template=1")
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn(b"role,name,email", response.content)

    def test_preview_creates_nothing_and_reports_errors(self):
        response = self.upload(CSV)
        self.assertEqual(Team.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        results = {r.key: r for r in response.context["results"]}
        self.assertTrue(results["a"].ok)
        self.assertTrue(results["b"].ok)  # state name and region code accepted
        self.assertIn("You can't add teams to Southwest.", results["c"].errors)
        self.assertIn("A team needs at least 1 coach.", results["d"].errors)
        self.assertEqual(response.context["ok_count"], 2)
        self.assertContains(
            response, f'name="preview_season" value="{Season.current().pk}"',
        )

    def test_import_creates_valid_teams(self):
        preview = self.upload(CSV)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm(preview)
        self.assertEqual(response.status_code, 200)  # stays on the page: some were skipped
        alpha = Team.objects.get(school_name="Alpha College")
        self.assertEqual(alpha.school_state, "CA")
        roster = {m.email: m for m in alpha.members.all()}
        self.assertTrue(roster["amy@alpha.edu"].is_graduate)
        self.assertTrue(roster["abe@alpha.edu"].is_alternate)
        self.assertEqual(Team.objects.get(school_name="Beta University").school_state, "NV")
        self.assertEqual(Team.objects.count(), 2)
        # Captains and coaches get invitations; students get a verification email.
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), [
            "abe@alpha.edu", "al@alpha.edu", "amy@alpha.edu", "ann@alpha.edu", "bea@beta.edu", "bo@beta.edu",
        ])

    def test_csv_parser_limit_is_a_file_error(self):
        import csv

        response = self.upload(CSV.replace("Alpha College", "A" * (csv.field_size_limit() + 1)))
        self.assertContains(response, "Could not read CSV. Check field sizes and quoting")
        self.assertFalse(Team.objects.exists())

    def test_overlong_values_only_block_their_team(self):
        email = f"{'a' * 64}@{'b' * 63}.{'c' * 63}.{'d' * 60}.edu"
        text = (CSV.replace("Alpha College", "A" * 201).replace("Fresno", "F" * 101)
                .replace("Al Coach", "C" * 201).replace("amy@alpha.edu", email))
        preview = self.upload(text)
        self.assertFalse(Team.objects.exists())
        results = {r.key: r for r in preview.context["results"]}
        self.assertEqual(results["a"].errors, [
            "School name must be at most 200 characters.",
            "School city must be at most 100 characters.",
            "Row 3: name must be at most 200 characters.",
            "Row 4: email must be at most 254 characters.",
        ])
        self.assertTrue(results["b"].ok)
        self.confirm(preview)
        self.assertEqual(Team.objects.get().school_name, "Beta University")

    def test_confirmation_requires_preview_season(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm(self.upload(CSV), include_season=False)
        self.assert_preview_rejected(response)

    def test_confirmation_rejects_a_stale_preview(self):
        preview = self.upload(CSV)
        self.switch_seasons(preview.context["season"])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm(preview)
        self.assert_preview_rejected(response)

    def test_confirmation_rechecks_season_before_writing(self):
        preview = self.upload(CSV)
        read_csv = csv_import.read

        def read_after_switch(text):
            self.switch_seasons(preview.context["season"])
            return read_csv(text)

        with patch.object(csv_import, "read", side_effect=read_after_switch):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.confirm(preview)
        self.assert_preview_rejected(response)

    def test_same_person_on_two_teams_in_one_file(self):
        text = CSV.replace("bo@beta.edu", "amy@alpha.edu")
        results = {r.key: r for r in self.upload(text).context["results"]}
        self.assertTrue(any("already on a team" in e for e in results["b"].errors))
        # One coach for both teams is fine.
        results = {r.key: r for r in self.upload(CSV.replace("bea@beta.edu", "al@alpha.edu")).context["results"]}
        self.assertEqual(results["b"].errors, [])

    def test_missing_columns(self):
        response = self.upload("school,person\nx,y\n")
        self.assertIn("Missing columns", str(response.context["form"].errors))


class AdminAddTeamTests(TestCase):
    def test_all_region_admin_can_add_and_import(self):
        admin = User.objects.create_superuser(email="root@example.org", password=PASSWORD)
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("admin:teams_team_add")).status_code, 200)
        listing = self.client.get(reverse("admin:teams_team_changelist"))
        self.assertContains(listing, reverse("admin:teams_team_import_csv"))


class ExportTests(TestCase):
    def setUp(self):
        self.organizer = west_organizer()
        self.client.force_login(self.organizer)
        self.team = services.register_team(Season.current(), registration(members=(
            ("Ana", "ana@example.edu", None, {}, False, "graduate"),
            ("Ben", "ben@example.edu", None, {}, True, ""),
        )))

    def test_app_index_goes_to_team_list(self):
        self.assertRedirects(self.client.get("/admin/teams/"), reverse("admin:teams_team_changelist"))

    def test_roster_export_round_trips_through_import(self):
        response = self.client.get(reverse("admin:teams_team_roster_csv", args=[self.team.pk]))
        text = response.content.decode()
        self.assertIn(f'{self.team.team_id}-roster.csv', response["Content-Disposition"])
        self.assertIn("captain,Casey Captain,captain@example.edu", text)
        self.assertIn("member,Ana,ana@example.edu,graduate", text)
        self.assertIn("alternate,Ben,ben@example.edu", text)
        # The same file imports as a team (here it clashes, as the people are already registered).
        result, reg = csv_import.build(self.team.team_id, list(csv_import.read(text).values())[0])
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(reg.coaches, (("Cory Coach", "coach@example.edu"),))
        self.assertEqual([m[4:] for m in reg.members], [(False, "graduate"), (True, "")])

    def test_export_all_is_region_scoped(self):
        services.register_team(Season.current(), registration(
            school_name="Texas Tech", region=Region.objects.get(code="southwest"),
            captain_email="tx@example.edu", coach_email="txc@example.edu"))
        text = self.client.get(reverse("admin:teams_team_export_all_csv")).content.decode()
        self.assertIn("Lincoln University", text)
        self.assertNotIn("Texas Tech", text)
        self.assertEqual(text.splitlines()[0].split(",")[:3], ["team", "school_name", "school_city"])


def set_coach_rules(min_coaches, max_coaches):
    PortalSettings.objects.filter(pk=1).update(min_coaches=min_coaches, max_coaches=max_coaches)


class RegisterPageRowsTests(TestCase):
    """Coach rows are usable without JS; buttons can add either kind of row."""

    def post(self, **kwargs):
        return self.client.post(reverse("teams:register"), _register_data(**kwargs))

    @override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=64)
    def test_regional_override_and_optional_choices_preserve_coaches_on_retry(self):
        from core.models import CustomField

        region = Region.objects.get(code="southwest")
        RegionSchedule.objects.update_or_create(
            season=Season.current(), region=region, defaults={"min_coaches": 17, "max_coaches": 17},
        )
        CustomField.objects.create(
            label="Diet", key="diet", applies_to="person", field_type="multi",
            choices="\n".join(f"Choice {i}" for i in range(80)),
        )
        page = self.client.get(reverse("teams:register"))
        self.assertContains(page, 'name="coaches-TOTAL_FORMS" value="17"')
        self.assertContains(page, 'name="coaches-16-email"')
        rows = [(f"Coach {i}", f"coach{i}@example.edu") for i in range(17)]
        data = {"coaches": rows, "region": region.pk, "members": [("Ann", "ann@example.edu")],
                "captain_cf_diet": ["Choice 0", "Choice 79"]}
        invalid = self.post(school_name="", **data)
        self.assertContains(invalid, 'name="coaches-16-email" value="coach16@example.edu"')
        self.assertContains(invalid, 'name="members-0-email" value="ann@example.edu"')
        for choice in data["captain_cf_diet"]:
            self.assertRegex(invalid.content.decode(), rf'name="captain_cf_diet" value="{choice}"[^>]+checked')
        self.assertEqual(self.post(**data).status_code, 302)
        self.assertCountEqual([coach.email for coach in Team.objects.get().coaches], [email for _, email in rows])

    def test_overlong_captain_coach_and_member_emails_are_field_errors(self):
        response = self.post(
            captain_email=OVERLONG_TEAM_EMAIL,
            coaches=[("Sam", OVERLONG_TEAM_EMAIL)],
            members=[("Ann", OVERLONG_TEAM_EMAIL)],
        )
        error = "Ensure this value has at most 254 characters (it has 255)."
        self.assertFormError(response.context["form"], "captain_email", error)
        self.assertFormError(response.context["coaches"][0], "email", error)
        self.assertFormError(response.context["members"][0], "email", error)
        self.assertFalse(Team.objects.exists())

    def test_no_javascript_registration_can_add_missing_coach_on_retry(self):
        set_coach_rules(2, 2)
        url = reverse("teams:register")
        page = self.client.get(url)
        for index in range(2):
            self.assertContains(page, f'name="coaches-{index}-email"')
        self.assertNotContains(page, 'name="members-0-email"')
        rows = [("Sam", "sam@example.edu")]
        invalid = self.post(coaches=rows)
        self.assertContains(invalid, 'href="#coaches-heading"')
        self.assertContains(invalid, 'name="coaches-0-email" value="sam@example.edu"')
        self.assertContains(invalid, 'name="coaches-1-email"')
        self.assertContains(invalid, 'name="coaches-TOTAL_FORMS" value="2"')

        with self.captureOnCommitCallbacks(execute=True):
            response = self.post(coaches=[*rows, ("Pat", "pat@example.edu")], members=[("Ann", "ann@example.edu")])
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get()
        self.assertCountEqual([coach.email for coach in team.coaches], ["sam@example.edu", "pat@example.edu"])
        self.assertEqual(len(team.roster), 2)
        self.assertTrue({"sam@example.edu", "pat@example.edu"} <= {m.to[0] for m in mail.outbox})

    def test_too_many_coaches(self):
        response = self.post(coaches=[("A", "a@example.edu"), ("B", "b@example.edu"), ("C", "c@example.edu")])
        self.assertEqual(response.status_code, 200)
        self.assertIn("at most 2 coaches", response.context["coach_error"])

    def test_stale_coach_row_survives_when_region_stops_allowing_coaches(self):
        region = Region.objects.get(code="western")
        schedule, _ = RegionSchedule.objects.update_or_create(
            season=Season.current(), region=region, defaults={"min_coaches": 0, "max_coaches": 2},
        )
        schedule.max_coaches = 0
        schedule.save(update_fields=["max_coaches"])

        response = self.post(region=region.pk, coaches=[("", ""), ("Sam", "sam@example.edu")])
        self.assertContains(response, "This region doesn&#x27;t have coaches on teams.")
        self.assertContains(response, 'name="coaches-1-email" value="sam@example.edu"')
        self.assertFalse(Team.objects.exists())

        corrected = self.post(region=region.pk, coaches=[("", ""), ("", "")])
        self.assertEqual(corrected.status_code, 302)
        self.assertFalse(Team.objects.get().coaches)

    def test_coach_required_by_default(self):
        response = self.post(coaches=[("", "")])
        self.assertEqual(response.status_code, 200)
        self.assertIn("at least 1 coach", response.context["coach_error"])
        self.assertFalse(Team.objects.exists())

    def test_coach_optional_when_region_allows(self):
        set_coach_rules(0, 2)
        response = self.post(coaches=[])
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get()
        self.assertEqual(team.coaches, [])
        # No coach to verify, so the captain alone completes verification.
        labels = [label for _, label, _ in services.checklist(team)]
        self.assertFalse(any("Coach" in label for label in labels))


class CoachRulesTests(TestCase):
    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.captain = self.team.captain.user

    def test_captain_adds_a_second_coach(self):
        self.client.force_login(self.captain)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("teams:coach_add", args=[self.team.team_id]),
                {"full_name": "Second Coach", "email": "second@example.edu"},
            )
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get(pk=self.team.pk)
        self.assertEqual(len(team.coaches), 2)
        self.assertEqual(mail.outbox[-1].to, ["second@example.edu"])
        # At the limit (2 by default) the page refuses another.
        response = self.client.get(reverse("teams:coach_add", args=[self.team.team_id]))
        self.assertEqual(response.status_code, 403)

    def test_cannot_remove_the_only_required_coach(self):
        coach = self.team.coach
        self.assertFalse(services.can_remove_coach(self.captain, self.team, coach))
        with self.assertRaises(TeamRuleError):
            services.remove_coach(coach)

    def test_team_removes_an_unverified_extra_coach(self):
        extra = services.add_coach(self.team, full_name="Extra", email="extra@example.edu")
        team = Team.objects.get(pk=self.team.pk)
        self.assertTrue(services.can_remove_coach(self.captain, team, extra))
        self.client.force_login(self.captain)
        response = self.client.post(reverse("teams:coach_remove", args=[team.team_id, extra.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(Team.objects.get(pk=team.pk).coaches), 1)

    def test_team_cannot_remove_a_verified_coach(self):
        extra = services.add_coach(self.team, full_name="Extra", email="extra@example.edu")
        services.mark_verified(extra)
        team = Team.objects.get(pk=self.team.pk)
        self.assertFalse(services.can_remove_coach(self.captain, team, team.coaches[1]))

    def test_every_coach_must_verify(self):
        services.mark_verified(self.team.captain)
        services.mark_verified(self.team.coach)
        self.assertTrue(services.all_verified(Team.objects.get(pk=self.team.pk)))
        services.add_coach(self.team, full_name="Extra", email="extra@example.edu")
        team = Team.objects.get(pk=self.team.pk)
        self.assertFalse(services.all_verified(team))
        self.assertIn(("invite", "Coach emails verified (1 of 2)", False), services.checklist(team))

    def test_change_a_specific_coach(self):
        extra = services.add_coach(self.team, full_name="Extra", email="extra@example.edu")
        self.client.force_login(self.captain)
        response = self.client.post(
            reverse("teams:coach_change", args=[self.team.team_id, extra.pk]),
            {"full_name": "Replacement", "email": "replacement@example.edu"},
        )
        self.assertEqual(response.status_code, 302)
        emails = [c.email for c in Team.objects.get(pk=self.team.pk).coaches]
        self.assertEqual(emails, ["coach@example.edu", "replacement@example.edu"])

    def test_dashboard_lists_every_coach(self):
        services.add_coach(self.team, full_name="Extra Coach", email="extra@example.edu")
        self.client.force_login(self.captain)
        response = self.client.get(reverse("teams:dashboard"))
        self.assertContains(response, "Cory Coach")
        self.assertContains(response, "Extra Coach")
        self.assertNotContains(response, ">Add coach<")  # at the limit


class CoachRecoveryTests(TestCase):
    def test_recover_from_multiple_declines_one_coach_at_a_time(self):
        set_coach_rules(4, 4)
        team = services.register_team(Season.current(), registration(coaches=(
            ("Second Coach", "second@example.edu"), ("Third Coach", "third@example.edu"),
            ("Fourth Coach", "fourth@example.edu"),
        )))
        original, to_replace, to_reinvite, abandoned = team.coaches
        for coach in (original, to_replace, to_reinvite, abandoned):
            services.decline_coach_invite(coach)

        services.mark_verified(team.captain)
        captain = team.captain.user
        added = services.add_coach(team, full_name="New Coach", email="new@example.edu", actor=captain)
        with self.assertRaisesMessage(TeamRuleError, "at least 4 coaches"):
            services.remove_coach(added)
        services.mark_verified(added)
        self.assertFalse(services.all_verified(team))
        self.assertIn(("coach", "Coaches: 1 (minimum 4)", False), services.checklist(team))

        with self.captureOnCommitCallbacks(execute=True):
            replacement = services.change_coach(
                team, old=to_replace, full_name="Replacement", email="replacement@example.edu", actor=captain,
            )
            services.resend(to_reinvite, actor=captain)
        self.assertEqual([m.to[0] for m in mail.outbox], [replacement.email, to_reinvite.email])
        # All three recovery paths succeeded below the minimum. Fill the final slot.
        services.resend(original, actor=captain)

        extra = {"full_name": "Extra", "email": "extra@example.edu", "actor": captain}
        with self.assertRaisesMessage(TeamRuleError, "at most 4 coaches"):
            services.add_coach(team, **extra)
        with self.assertRaisesMessage(TeamRuleError, "at most 4 coaches"):
            services.change_coach(team, old=abandoned, **extra)
        with self.assertRaisesMessage(TeamRuleError, "at most 4 coaches"):
            services.resend(abandoned, actor=captain)

        for coach in (replacement, to_reinvite, original):
            services.mark_verified(coach)
        team.refresh_from_db()
        self.assertTrue(services.all_verified(team))
        self.assertIsNotNone(team.ready_notified_at)


class JoinLinkTests(TestCase):
    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.captain = self.team.captain.user
        self.client.force_login(self.captain)
        self.client.post(reverse("teams:join_link", args=[self.team.team_id]), {"action": "create"})
        self.team.refresh_from_db()
        self.url = reverse("teams:join", args=[self.team.join_code])
        self.client.logout()

    def test_dashboard_shows_the_link(self):
        self.client.force_login(self.captain)
        response = self.client.get(reverse("teams:dashboard"))
        self.assertContains(response, self.url)

    @override_settings(SITE_URL="https://registration.ccdc.io", ALLOWED_HOSTS=["reg.wccomps.org"])
    def test_link_uses_site_url_not_the_visited_host(self):
        self.client.force_login(self.captain)
        response = self.client.get(reverse("teams:dashboard"), HTTP_HOST="reg.wccomps.org", secure=True)
        self.assertContains(response, "https://registration.ccdc.io" + self.url)
        self.assertNotContains(response, "https://reg.wccomps.org" + self.url)

    @override_settings(SITE_URL="https://reg.wccomps.org", ALLOWED_HOSTS=["reg.wccomps.org", "registration.ccdc.io"])
    def test_base_url_setting_wins_over_site_url(self):
        portal = PortalSettings.load()
        portal.base_url = "https://registration.ccdc.io/"
        portal.full_clean()
        portal.save()
        self.assertEqual(portal.base_url, "https://registration.ccdc.io")
        self.client.force_login(self.captain)
        response = self.client.get(reverse("teams:dashboard"), HTTP_HOST="reg.wccomps.org", secure=True)
        self.assertContains(response, "https://registration.ccdc.io" + self.url)
        self.assertTrue(Region.objects.first().registration_url().startswith("https://registration.ccdc.io/"))
        portal.base_url = ""
        portal.save()
        self.assertTrue(Region.objects.first().registration_url().startswith("https://reg.wccomps.org/"))

    @override_settings(ALLOWED_HOSTS=["reg.wccomps.org"])
    def test_base_url_must_be_a_host_the_portal_answers_on(self):
        portal = PortalSettings.load()
        for bad in ("https://elsewhere.example", "https://reg.wccomps.org/path"):
            portal.base_url = bad
            with self.assertRaises(ValidationError):
                portal.full_clean()

    def test_member_joins_with_their_answers(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Join Team")
        response = self.client.post(self.url, {"full_name": "Jo Joiner", "email": "Jo@Example.edu"})
        self.assertFormError(response.context["form"], "student_status", "This field is required.")
        response = self.client.post(
            self.url, {"full_name": "Jo Joiner", "email": "Jo@Example.edu", "student_status": "graduate"},
        )
        self.assertContains(response, "You're on the team")
        member = self.team.members.get(email="jo@example.edu")
        self.assertEqual((member.kind, member.student_status), (TeamMember.Kind.MEMBER, "graduate"))
        # They gave their details here, so their verification link just verifies.
        self.client.get(reverse("teams:verify", args=[services.make_member_token(member)]))
        member.refresh_from_db()
        self.assertTrue(member.is_verified)
        self.assertTrue(AuditEvent.objects.filter(team=self.team, kind="roster.joined").exists())

    def test_email_already_on_a_team(self):
        response = self.client.post(
            self.url, {"full_name": "Copy", "email": "coach@example.edu", "student_status": "undergraduate"},
        )
        self.assertFormError(response.context["form"], None, "coach@example.edu is already on this team.")
        # A coach of another team can't join as a student either.
        services.register_team(Season.current(), registration(
            school_name="Other", captain_email="other@example.edu", coach_email="other-coach@example.edu",
        ))
        response = self.client.post(
            self.url, {"full_name": "Copy", "email": "other-coach@example.edu", "student_status": "undergraduate"},
        )
        self.assertFormError(response.context["form"], None, f"other-coach@example.edu: {services.EMAIL_TAKEN}")
        self.assertEqual(len(self.team.roster), 1)

    def test_new_link_replaces_the_old_one(self):
        self.client.force_login(self.captain)
        self.client.post(reverse("teams:join_link", args=[self.team.team_id]), {"action": "create"})
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_turned_off(self):
        self.client.force_login(self.captain)
        self.client.post(reverse("teams:join_link", args=[self.team.team_id]), {"action": "disable"})
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_closed_roster_shows_no_form(self):
        Team.objects.filter(pk=self.team.pk).update(roster_override=Team.RosterOverride.LOCKED)
        response = self.client.get(self.url)
        self.assertContains(response, "roster is closed")
        self.client.post(self.url, {"full_name": "Late", "email": "late@example.edu"})
        self.assertFalse(self.team.members.filter(email="late@example.edu").exists())

    def test_only_the_team_can_make_links(self):
        other = services.register_team(
            Season.current(),
            registration(school_name="Other College", captain_email="x@example.edu", coach_email="y@example.edu"),
        )
        self.client.force_login(other.captain.user)
        response = self.client.post(reverse("teams:join_link", args=[self.team.team_id]), {"action": "create"})
        self.assertEqual(response.status_code, 403)


class BulkActionTests(TestCase):
    def setUp(self):
        season = Season.current()
        self.a = services.register_team(season, registration())
        self.b = services.register_team(season, registration(
            school_name="Second College", captain_email="b1@example.edu", coach_email="b2@example.edu"))
        self.changelist = reverse("admin:teams_team_changelist")
        self.client.force_login(staff_user("org@wccomps.org", "circus-organizers"))

    def post(self, action, teams, **data):
        return self.client.post(self.changelist, {
            "action": action, "_selected_action": [t.pk for t in teams], **data,
        })

    def state(self, slug):
        return TeamState.objects.get(slug=slug)

    def test_bulk_payment(self):
        response = self.post("bulk_payment", [self.a, self.b])
        self.assertContains(response, "Change payment for 2 teams")
        response = self.post("bulk_payment", [self.a, self.b], apply="1",
                             payment_status="paid", payment_amount="$100", payment_reference="")
        self.assertRedirects(response, self.changelist)
        for team in Team.objects.all():
            self.assertEqual(team.payment_status, "paid")
            self.assertEqual(team.payment_amount, "$100")
        self.assertEqual(AuditEvent.objects.filter(kind="team.updated").count(), 2)

    def test_bulk_approve_previews_first(self):
        registered = self.state("registered")
        # Choosing a status shows the plan (with warnings) and changes nothing yet.
        response = self.post("bulk_status", [self.a, self.b], apply="1", to_state=registered.pk)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pending → Registered")
        self.assertEqual(Team.objects.filter(state=registered).count(), 0)
        # Approve warns (unverified, unpaid), so a reason and the override are needed.
        response = self.post("bulk_status", [self.a, self.b], apply="1", to_state=registered.pk,
                             confirm_state=registered.pk)
        self.assertEqual(Team.objects.filter(state=registered).count(), 0)
        response = self.post("bulk_status", [self.a, self.b], apply="1", to_state=registered.pk,
                             confirm_state=registered.pk, override="on", reason="Approved at review meeting")
        self.assertRedirects(response, self.changelist)
        self.assertEqual(Team.objects.filter(state=registered).count(), 2)

    def test_mark_as_playing_skips_teams_that_cannot_move(self):
        Team.objects.filter(pk=self.a.pk).update(state=self.state("registered"))
        playing = self.state("playing")
        response = self.post("bulk_status", [self.a, self.b], apply="1", to_state=playing.pk)
        self.assertContains(response, "Skipped: can&#x27;t go from Pending to Playing")
        self.post("bulk_status", [self.a, self.b], apply="1", to_state=playing.pk, confirm_state=playing.pk)
        self.assertEqual(Team.objects.get(pk=self.a.pk).state, playing)
        self.assertEqual(Team.objects.get(pk=self.b.pk).state.slug, "pending")

    def test_other_regions_are_not_changed(self):
        mapping = RoleMapping.objects.create(group_name="org-east", role="organizer")
        mapping.regions.add(Region.objects.get(code="eastern"))
        self.client.force_login(staff_user("east@wccomps.org", "org-east"))
        self.post("bulk_payment", [self.a], apply="1", payment_status="paid")
        self.assertEqual(Team.objects.get(pk=self.a.pk).payment_status, "unpaid")


class DoubleSubmitTests(TestCase):
    def test_second_copy_of_a_registration_is_a_form_error_not_a_500(self):
        from unittest import mock

        services.register_team(Season.current(), registration())
        # The second request passed the "account exists?" check before the
        # first one committed, so the insert itself collides.
        with mock.patch("django.db.models.query.QuerySet.exists", return_value=False), \
                mock.patch.object(services, "ensure_email_available"):
            with self.assertRaisesMessage(TeamRuleError, "sent twice"):
                services.register_team(
                    Season.current(),
                    registration(school_name="Another School", coach_email="other.coach@example.edu"),
                )
        self.assertEqual(Team.objects.count(), 1)

    def test_pages_block_a_second_submit(self):
        response = self.client.get(reverse("teams:register"))
        self.assertContains(response, static("js/forms.js"))


class RegionPaymentPageTests(TestCase):
    """Region organizers write their own region's payment instructions."""

    def setUp(self):
        from core.models import PaymentPage

        self.season = Season.current()
        self.west = Region.objects.get(code="western")
        self.east = Region.objects.get(code="eastern")
        PaymentPage.objects.filter(season=self.season).delete()
        self.default = PaymentPage.objects.create(season=self.season, body="Default instructions")
        self.east_page = PaymentPage.objects.create(season=self.season, region=self.east, body="Pay Eastern")
        self.client.force_login(west_organizer())

    def post_page(self, region, body="Pay Western by check to WRCCDC, {{amount}}."):
        return self.client.post(reverse("admin:core_paymentpage_add"), {
            "season": self.season.pk, "region": region.pk if region else "", "amount": "$150", "body": body,
        })

    def test_organizer_adds_their_region_page_and_teams_see_it(self):
        from core.models import PaymentPage

        self.assertEqual(self.post_page(self.west).status_code, 302)
        page = PaymentPage.objects.get(season=self.season, region=self.west)
        team = services.register_team(self.season, registration())
        self.assertEqual(team.region, self.west)
        self.assertEqual(PaymentPage.for_team(team), page)
        self.client.force_login(team.captain.user)
        self.assertContains(self.client.get(reverse("teams:payment", args=[team.team_id])), "by check to WRCCDC, $150")

    def test_organizer_cannot_touch_other_regions_or_the_default(self):
        from core.models import PaymentPage

        listing = self.client.get(reverse("admin:core_paymentpage_changelist"))
        self.assertEqual(listing.status_code, 200)
        self.assertNotContains(listing, "Pay Eastern")
        self.assertNotContains(listing, "Default (regions")
        for page in (self.east_page, self.default):
            url = reverse("admin:core_paymentpage_change", args=[page.pk])
            response = self.client.post(url, {"season": self.season.pk, "body": "hijacked"})
            self.assertNotEqual(response.get("Location"), reverse("admin:core_paymentpage_changelist"))
            page.refresh_from_db()
            self.assertNotEqual(page.body, "hijacked")
        self.assertEqual(self.post_page(self.east).status_code, 200)  # not a choice for them
        self.assertContains(self.post_page(None), "set by administrators")
        self.assertFalse(PaymentPage.objects.filter(body__startswith="Pay Western").exists())

    def test_admin_still_edits_the_default(self):
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        url = reverse("admin:core_paymentpage_change", args=[self.default.pk])
        response = self.client.post(url, {"season": self.season.pk, "region": "", "amount": "", "body": "New default"})
        self.assertEqual(response.status_code, 302)
        self.default.refresh_from_db()
        self.assertEqual(self.default.body, "New default")


class MoveTeamTests(TestCase):
    """Administrators move teams between regions, e.g. regional winners to Nationals."""

    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.nationals = Region.objects.get(code="nationals")
        self.admin = staff_user("admin@wccomps.org", "circus-admins")

    def test_admin_moves_a_team_from_its_page(self):
        self.client.force_login(self.admin)
        change = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(change, reverse("admin:teams_team_move", args=[self.team.pk]))
        url = reverse("admin:teams_team_move", args=[self.team.pk])
        self.assertContains(self.client.get(url), "National CCDC")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"region": self.nationals.pk, "note": "Won Western", "notify_team": "on"})
        self.assertEqual(response.status_code, 302)
        self.team.refresh_from_db()
        self.assertEqual(self.team.region, self.nationals)
        event = self.team.events.get(kind="team.moved")
        self.assertIn("Moved from Western to National CCDC. Note: Won Western", event.message)
        self.assertIn("moved to National CCDC", mail.outbox[-1].subject)

    def test_bulk_move_previews_then_moves(self):
        other = services.register_team(Season.current(), registration(
            school_name="Second College", captain_email="cap2@example.edu",
            coach_email="coach2@example.edu",
        ))
        self.client.force_login(self.admin)
        url = reverse("admin:teams_team_changelist")
        selected = {"action": "bulk_move", "_selected_action": [self.team.pk, other.pk]}
        self.assertContains(self.client.post(url, selected), "Move to")
        preview = self.client.post(url, {**selected, "apply": "1", "region": self.nationals.pk})
        self.assertContains(preview, "Western → National CCDC")
        self.team.refresh_from_db()
        self.assertNotEqual(self.team.region, self.nationals)  # nothing moves before confirming
        self.client.post(url, {**selected, "apply": "1", "region": self.nationals.pk,
                               "confirm_state": self.nationals.pk})
        for team in (self.team, other):
            team.refresh_from_db()
            self.assertEqual(team.region, self.nationals)

    def test_only_administrators_can_move(self):
        organizer = west_organizer()
        self.client.force_login(organizer)
        self.assertNotContains(self.client.get(reverse("admin:teams_team_change", args=[self.team.pk])), "Move region")
        response = self.client.post(reverse("admin:teams_team_move", args=[self.team.pk]), {"region": self.nationals.pk})
        self.assertEqual(response.status_code, 403)
        listing = self.client.get(reverse("admin:teams_team_changelist"))
        self.assertNotContains(listing, "bulk_move")
        with self.assertRaises(PermissionDenied):
            services.move_team(self.team, self.nationals, actor=organizer)
        self.team.refresh_from_db()
        self.assertEqual(self.team.region.code, "western")


class DeleteTeamKeepsAuditTests(TestCase):
    """Deleting a team keeps its audit trail: staff can't delete audit events, and shouldn't."""

    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.label = str(self.team)
        self.team_pk = self.team.pk
        self.admin = staff_user("admin@wccomps.org", "circus-admins")
        self.assertFalse(self.admin.is_superuser)
        self.client.force_login(self.admin)

    def assert_kept(self, label):
        events = AuditEvent.objects.filter(team_label=label)
        self.assertTrue(events.filter(kind="team.registered").exists())
        deleted = events.get(kind="team.deleted")
        self.assertIsNotNone(deleted.team_id)  # left as it was, pointing at the deleted team
        self.assertFalse(Team.objects.filter(pk=deleted.team_id).exists())
        self.assertEqual(deleted.actor, self.admin)
        self.assertIn(label, deleted.message)

    def test_delete_from_the_team_page(self):
        url = reverse("admin:teams_team_delete", args=[self.team.pk])
        confirm = self.client.get(url)
        self.assertNotContains(confirm, "doesn't have permission")
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 302)
        self.assertFalse(Team.objects.filter(pk=self.team.pk).exists())
        self.assert_kept(self.label)

    def test_bulk_delete(self):
        other = services.register_team(Season.current(), registration(
            school_name="Second College", captain_email="cap2@example.edu",
            coach_email="coach2@example.edu",
        ))
        url = reverse("admin:teams_team_changelist")
        selected = {"action": "delete_selected", "_selected_action": [self.team.pk, other.pk]}
        confirm = self.client.post(url, selected)
        self.assertNotContains(confirm, "doesn't have permission")
        self.client.post(url, {**selected, "post": "yes"})
        self.assertFalse(Team.objects.filter(pk__in=[self.team.pk, other.pk]).exists())
        self.assert_kept(self.label)
        self.assert_kept(str(other))

    def test_audit_admin_shows_deleted_teams(self):
        self.client.post(reverse("admin:teams_team_delete", args=[self.team.pk]), {"post": "yes"})
        superuser = staff_user("root@wccomps.org", "circus-admins")
        superuser.is_superuser = True
        superuser.save()
        self.client.force_login(superuser)
        page = self.client.get(reverse("admin:core_auditevent_changelist"), {"q": self.team.team_id})
        self.assertContains(page, f"{self.label} (deleted)")
        event = AuditEvent.objects.get(team_label=self.label, kind="team.deleted")
        self.assertEqual(event.team_id, self.team_pk)
        detail = self.client.get(reverse("admin:core_auditevent_change", args=[event.pk]))
        self.assertEqual(detail.status_code, 200)

    def test_deleting_a_user_leaves_their_events(self):
        event = AuditEvent.objects.create(team=self.team, actor=self.admin, kind="x", message="Did a thing.")
        admin_pk = self.admin.pk
        self.admin.delete()
        event.refresh_from_db()
        self.assertEqual(event.actor_id, admin_pk)
        superuser = staff_user("root@wccomps.org", "circus-admins")
        superuser.is_superuser = True
        superuser.save()
        self.client.force_login(superuser)
        self.assertContains(self.client.get(reverse("admin:core_auditevent_changelist")), "(deleted user)")
        self.assertEqual(self.client.get(reverse("admin:core_auditevent_change", args=[event.pk])).status_code, 200)
        timeline = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(timeline, "Did a thing.")


class TeamDetailsPlacementTests(TestCase):
    def test_team_questions_come_right_after_school(self):
        from core.models import CustomField

        CustomField.objects.create(label="T-shirt sizes", key="shirts", applies_to="team", field_type="text")
        team = services.register_team(Season.current(), registration())
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        page = self.client.get(reverse("admin:teams_team_change", args=[team.pk])).content.decode()
        self.assertLess(page.index("T-shirt sizes"), page.index("Payment status"))
        self.assertLess(page.index("School name"), page.index("T-shirt sizes"))


class StaffVerifyTests(TestCase):
    """Organizers of the team's region and administrators can mark anyone on the team verified."""

    def setUp(self):
        self.team = services.register_team(Season.current(), registration())
        self.captain = self.team.captain
        self.url = reverse("admin:teams_team_verify", args=[self.team.pk, self.captain.pk])

    def test_region_organizer_marks_the_captain_verified(self):
        self.assertFalse(self.captain.is_verified)
        self.client.force_login(west_organizer())
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(page, "Mark Verified")
        self.client.post(self.url)
        self.captain.refresh_from_db()
        self.assertTrue(self.captain.is_verified)
        event = self.team.events.get(kind="member.verified")
        self.assertIn("marked verified by staff", event.message)
        self.assertTrue(event.data["by_staff"])
        # Labels on the checklist follow.
        self.assertTrue({key: done for key, _label, done in services.checklist(self.team)}["captain"])

    def test_administrators_can_too_and_other_regions_cant(self):
        mapping = RoleMapping.objects.create(group_name="east-org", role="organizer")
        mapping.regions.add(Region.objects.exclude(code__in=["western", "nationals"]).first())
        self.client.force_login(staff_user("east@wccomps.org", "east-org"))
        self.assertIn(self.client.post(self.url).status_code, (403, 404))
        self.captain.refresh_from_db()
        self.assertFalse(self.captain.is_verified)
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.client.post(self.url)
        self.captain.refresh_from_db()
        self.assertTrue(self.captain.is_verified)

    def test_viewers_cant(self):
        mapping = RoleMapping.objects.create(group_name="west-view", role="viewer")
        mapping.regions.add(Region.objects.get(code="western"))
        self.client.force_login(staff_user("view@wccomps.org", "west-view"))
        self.assertIn(self.client.post(self.url).status_code, (403, 404))
        self.captain.refresh_from_db()
        self.assertFalse(self.captain.is_verified)

    def test_any_team_member_can_be_marked_verified(self):
        team = services.register_team(Season.current(), registration(
            school_name="Other College", captain_email="cap2@example.edu", coach_email="coach2@example.edu",
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        student = team.members.get(email="ana@example.edu")
        self.client.force_login(west_organizer())
        page = self.client.get(reverse("admin:teams_team_change", args=[team.pk]))
        verify_url = reverse("admin:teams_team_verify", args=[team.pk, student.pk])
        self.assertContains(page, verify_url)
        self.client.post(verify_url)
        student.refresh_from_db()
        self.assertTrue(student.is_verified)
        with self.assertRaises(TeamRuleError):
            services.staff_verify(student, actor=None)  # already verified


class RegionQuestionTests(TestCase):
    """A region's own questions are asked only of its teams; questions without one, everywhere."""

    form_data = CustomFieldTests.form_data

    def setUp(self):
        from core.models import CustomField

        cache.clear()
        self.west = Region.objects.get(code="western")
        self.other = Region.objects.exclude(code__in=["western", "nationals"]).first()
        CustomField.objects.create(label="Needs a hotel", key="hotel", applies_to="team", field_type="yes_no")
        self.west_q = CustomField.objects.create(
            label="West shirt size", key="west_shirt", applies_to="team", required=True)
        self.west_q.regions.set([self.west])
        self.other_q = CustomField.objects.create(
            label="Other region bus", key="other_bus", applies_to="team", required=True)
        self.other_q.regions.set([self.other])

    def test_register_page_maps_questions_to_regions(self):
        response = self.client.get(reverse("teams:register"))
        self.assertEqual(response.context["question_regions"],
                         {"west_shirt": [self.west.pk], "other_bus": [self.other.pk]})
        self.assertContains(response, 'id="question-regions"')
        self.assertContains(response, 'id="id_cf_hotel"')

    def test_a_question_shared_by_several_regions(self):
        from core import custom_fields

        third = Region.objects.exclude(pk__in=[self.west.pk, self.other.pk]).exclude(code="nationals").first()
        self.other_q.regions.add(self.west)
        for region, expected in ((self.west, True), (self.other, True), (third, False)):
            keys = {q.key for q in custom_fields.team_questions(region=region.pk)}
            self.assertEqual("other_bus" in keys, expected, region)
        self.assertEqual(len(custom_fields.team_questions(region=self.west.pk)), 3)  # no duplicates
        self.assertEqual(custom_fields.question_regions()["other_bus"], sorted([self.west.pk, self.other.pk]))

    def test_registration_asks_only_the_chosen_regions(self):
        response = self.client.post(reverse("teams:register"), self.form_data(cf_hotel="", cf_west_shirt=""))
        self.assertEqual(response.status_code, 200)  # West's required question is missing
        self.assertIn("cf_west_shirt", response.context["form"].errors)
        self.assertNotIn("cf_other_bus", response.context["form"].fields)
        response = self.client.post(reverse("teams:register"), self.form_data(cf_west_shirt="L"))
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get(school_name="Riverside College")
        self.assertEqual(team.answers.get("west_shirt"), "L")
        self.assertNotIn("other_bus", team.answers)

    def test_tampered_page_cant_answer_or_skip_by_region(self):
        # Answers for another region's question are ignored, not stored.
        self.client.post(reverse("teams:register"), self.form_data(cf_west_shirt="L", cf_other_bus="yes"))
        team = Team.objects.get(school_name="Riverside College")
        self.assertNotIn("other_bus", team.answers)
        # A region that isn't open fails validation, and asks every region's required questions meanwhile.
        response = self.client.post(reverse("teams:register"), self.form_data(
            school_name="Hill College", captain_email="hill@example.edu", region="999999"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("region", response.context["form"].errors)
        self.assertIn("cf_other_bus", response.context["form"].errors)
        self.assertFalse(Team.objects.filter(school_name="Hill College").exists())

    def test_team_forms_checklist_and_exports_follow_the_region(self):
        from core import custom_fields
        from teams.forms import TeamDetailsForm

        team = services.register_team(Season.current(), registration())  # Western
        fields = TeamDetailsForm(team=team).fields
        self.assertIn("cf_west_shirt", fields)
        self.assertNotIn("cf_other_bus", fields)
        missing = custom_fields.missing_for_team(team)
        self.assertEqual(missing, ["West shirt size"])
        keys = {q.key for q in custom_fields.team_questions(region={self.west.pk, self.other.pk})}
        self.assertEqual(keys, {"hotel", "west_shirt", "other_bus"})


class RegionOwnedAdminTests(TestCase):
    """Organizers see every-region questions and document types read-only and manage their own region's."""

    def setUp(self):
        from core.models import CustomField
        from documents.models import DocumentType

        self.west = Region.objects.get(code="western")
        self.other = Region.objects.exclude(code__in=["western", "nationals"]).first()
        self.organizer = west_organizer()
        self.global_q = CustomField.objects.create(label="Hotel", key="hotel", applies_to="team")
        self.other_q = CustomField.objects.create(label="Bus", key="bus", applies_to="team")
        self.other_q.regions.set([self.other])
        self.global_type = DocumentType.objects.create(name="Waiver")
        self.client.force_login(self.organizer)

    def test_every_region_items_are_read_only(self):
        from core.models import CustomField

        changelist = self.client.get(reverse("admin:core_customfield_changelist"))
        self.assertContains(changelist, "Hotel")
        self.assertNotContains(changelist, "Bus")  # another region's own
        self.assertNotContains(changelist, 'name="form-0-order"')  # no inline editing in a mixed list
        url = reverse("admin:core_customfield_change", args=[self.global_q.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {"label": "Changed", "help_text": "", "applies_to": "team", "field_type": "text",
                               "order": 0, "active": "on"})
        self.assertEqual(CustomField.objects.get(pk=self.global_q.pk).label, "Hotel")
        self.assertEqual(self.client.get(reverse("admin:documents_documenttype_change", args=[self.global_type.pk]))
                         .status_code, 200)

    def test_organizer_adds_a_question_for_their_region_only(self):
        from core.models import CustomField

        data = {"label": "Shirt size", "key": "shirt", "help_text": "", "applies_to": "team",
                "field_type": "text", "choices": "", "order": 0, "active": "on"}
        self.client.post(reverse("admin:core_customfield_add"), {**data, "regions": [self.west.pk, self.other.pk]})
        self.assertFalse(CustomField.objects.filter(key="shirt").exists())  # Pacific Rim isn't theirs
        self.client.post(reverse("admin:core_customfield_add"), {**data, "regions": [self.west.pk]})
        self.assertEqual(list(CustomField.objects.get(key="shirt").regions.all()), [self.west])
        self.client.post(reverse("admin:core_customfield_add"), {**data, "key": "shirt2"})
        self.assertFalse(CustomField.objects.filter(key="shirt2").exists())  # every-region ones are for admins

    def test_a_question_shared_with_another_region_is_read_only(self):
        from core.models import CustomField

        self.other_q.regions.add(self.west)
        changelist = self.client.get(reverse("admin:core_customfield_changelist"))
        self.assertContains(changelist, "Bus")  # shared with West, so listed
        url = reverse("admin:core_customfield_change", args=[self.other_q.pk])
        self.client.post(url, {"label": "Changed", "help_text": "", "applies_to": "team", "field_type": "text",
                               "order": 0, "active": "on", "regions": [self.west.pk]})
        self.assertEqual(CustomField.objects.get(pk=self.other_q.pk).label, "Bus")
        self.assertEqual(self.other_q.region_ids, {self.west.pk, self.other.pk})

    def test_organizer_for_every_region_still_cant_change_every_region_items(self):
        from core.region_owned import own_regions
        from accounts.roles import ALL_REGIONS

        mapping = RoleMapping.objects.create(group_name="all-org", role="organizer")
        user = staff_user("all@wccomps.org", "all-org")
        self.assertIsNot(own_regions(user), ALL_REGIONS)
        self.client.force_login(user)
        url = reverse("admin:core_customfield_change", args=[self.global_q.pk])
        self.client.post(url, {"label": "Changed", "help_text": "", "applies_to": "team", "field_type": "text",
                               "order": 0, "active": "on"})
        self.global_q.refresh_from_db()
        self.assertEqual(self.global_q.label, "Hotel")
        self.assertTrue(mapping.pk)

    def test_administrators_manage_every_region_items(self):
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        changelist = self.client.get(reverse("admin:core_customfield_changelist"))
        self.assertContains(changelist, "Bus")
        self.assertContains(changelist, 'name="form-0-order"')

    def test_administrators_mapped_to_every_region_by_name_manage_every_region_items(self):
        from core.models import CustomField

        mapping = RoleMapping.objects.create(group_name="named-admins", role="administrator")
        mapping.regions.set(Region.objects.all())
        self.client.force_login(staff_user("named@wccomps.org", "named-admins"))
        url = reverse("admin:core_customfield_change", args=[self.global_q.pk])
        self.client.post(url, {"label": "Changed", "help_text": "", "applies_to": "team", "field_type": "text",
                               "order": 0, "active": "on"})
        self.assertEqual(CustomField.objects.get(pk=self.global_q.pk).label, "Changed")
        delete = self.client.get(reverse("admin:core_customfield_delete", args=[self.global_q.pk]))
        self.assertEqual(delete.context["perms_lacking"], set())

    def test_any_administrator_manages_every_region_items(self):
        from core.region_owned import manages_everything

        mapping = RoleMapping.objects.create(group_name="west-admins", role="administrator")
        mapping.regions.set([self.west])
        self.assertTrue(manages_everything(staff_user("westadmin@wccomps.org", "west-admins")))


class CoachRegistrationTests(TestCase):
    """A coach can register the team; the captain is then emailed an invitation."""

    def data(self, **overrides):
        data = {
            "school_name": "Lincoln University", "school_city": "Portland", "school_state": "OR",
            "region": Region.objects.get(code="western").id, "registering_as": "coach",
            "captain_name": "Dr. Sam Park", "captain_email": "sam@example.edu",
            "password": PASSWORD, "password_confirm": PASSWORD,
            "invite_captain_name": "Casey", "invite_captain_email": "casey@example.edu",
            "coaches-TOTAL_FORMS": "1", "coaches-INITIAL_FORMS": "0",
            "members-TOTAL_FORMS": "1", "members-INITIAL_FORMS": "0",
            "members-0-full_name": "Ann", "members-0-email": "ann@example.edu",
        }
        data.update(overrides)
        return data

    def test_coach_registers_and_the_captain_is_invited(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("teams:register"), self.data())
        self.assertEqual(response.status_code, 302)
        team = Team.objects.get()
        coach = team.members.get(kind="coach")
        self.assertEqual((coach.email, coach.user.email), ("sam@example.edu", "sam@example.edu"))
        self.assertEqual(team.captain.email, "casey@example.edu")
        self.assertIsNone(team.captain.user)
        self.assertEqual(response.wsgi_request.user, coach.user)  # signed in as the coach
        subjects = {m.to[0]: m.subject for m in mail.outbox}
        self.assertIn("set up your account", subjects["casey@example.edu"])
        self.assertIn("Verify your email", subjects["sam@example.edu"])
        self.assertIn("Verify your email", subjects["ann@example.edu"])
        self.assertTrue(AuditEvent.objects.filter(team=team, message__contains="registered by coach Dr. Sam Park"))

    def test_coach_needs_a_captain_with_another_email(self):
        response = self.client.post(reverse("teams:register"), self.data(invite_captain_email=""))
        self.assertIn("invite_captain_email", response.context["form"].errors)
        response = self.client.post(reverse("teams:register"), self.data(invite_captain_email="sam@example.edu"))
        self.assertIn("invite_captain_email", response.context["form"].errors)
        self.assertFalse(Team.objects.exists())

    def test_registering_coach_counts_toward_the_coach_limit(self):
        schedule = RegionSchedule.objects.get(season=Season.current(), region__code="western")
        schedule.max_coaches = 1
        schedule.save()
        response = self.client.post(reverse("teams:register"), self.data(**{
            "coaches-0-full_name": "Cory", "coaches-0-email": "cory@example.edu"}))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Team.objects.exists())

    def test_coach_resends_the_captains_invitation_but_captain_cant_resend_students(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("teams:register"), self.data())
        team = Team.objects.get()
        dashboard = self.client.get(reverse("teams:dashboard"))
        self.assertContains(dashboard, "Resend invite to Casey")
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("teams:member_resend", args=[team.team_id, team.captain.pk]))
        self.assertEqual([m.to for m in mail.outbox], [["casey@example.edu"]])
        ann = team.members.get(email="ann@example.edu")
        self.assertEqual(
            self.client.post(reverse("teams:member_resend", args=[team.team_id, ann.pk])).status_code, 403)


class SecondTeamTests(TestCase):
    """A school can register more teams, each with its own captain. The same coach can register
    and coach them, and gives only the name and email of everyone else."""

    def data(self, invited, **overrides):
        return CoachRegistrationTests.data(self, invite_captain_email=invited, **overrides)

    def test_coach_registers_a_second_team_from_the_same_school(self):
        self.client.post(reverse("teams:register"), self.data("casey@example.edu"))
        # Signed in as the coach now: no email or password on the form.
        second = self.data("drew@example.edu", **{"members-0-email": "bo@example.edu"})
        for name in ("captain_email", "password", "password_confirm"):
            second.pop(name)
        response = self.client.post(reverse("teams:register"), second)
        self.assertEqual(response.status_code, 302)
        first, other = Team.objects.order_by("id")
        self.assertEqual(first.school_name, other.school_name)
        self.assertEqual(other.coach.email, "sam@example.edu")
        dashboard = self.client.get(reverse("teams:dashboard"))
        self.assertEqual(len(dashboard.context["teams"]), 2)
        # The invited captain gives their own status when accepting.
        token = services.make_member_token(other.captain)
        page = self.client.get(reverse("teams:invite", args=[token]))
        self.assertContains(page, 'name="student_status"')

    def test_captain_of_one_team_cant_captain_another(self):
        self.client.post(reverse("teams:register"), self.data("casey@example.edu"))
        response = self.client.post(reverse("teams:register"), self.data("casey@example.edu"))
        self.assertIn("invite_captain_email", response.context["form"].errors)

    def test_school_emails_on_the_form(self):
        RegionSchedule.objects.filter(region__code="western").update(require_school_email=True)
        response = self.client.post(reverse("teams:register"), self.data(
            "casey@gmail.com", captain_email="sam@gmail.com", **{"members-0-email": "ann@gmail.com"},
        ))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Use a school email address: *.edu.", response.context["form"].errors["invite_captain_email"])
        self.assertFormError(response.context["members"][0], "email", "Use a school email address: *.edu.")
        self.assertNotIn("captain_email", response.context["form"].errors)  # the coach can use any email

    def test_adding_a_member_asks_only_name_and_email(self):
        team = services.register_team(Season.current(), registration())
        self.client.force_login(team.captain.user)
        url = reverse("teams:member_add", args=[team.team_id])
        page = self.client.get(url)
        self.assertNotContains(page, 'name="student_status"')
        self.assertEqual(self.client.post(url, {"full_name": "Mo", "email": "mo@example.edu"}).status_code, 302)
        self.assertTrue(services.needs_details(team.members.get(email="mo@example.edu")))


class SchoolEmailSettingsTests(TestCase):
    def test_domains_are_checked_and_tidied(self):
        settings = PortalSettings.load()
        settings.school_email_domains = "*.EDU  *.k12.ca.us\n*.edu"
        settings.full_clean()
        self.assertEqual(settings.school_email_domains, "*.edu\n*.k12.ca.us")
        settings.school_email_domains = "@gmail.com"
        with self.assertRaisesMessage(ValidationError, "Not a domain: @gmail.com"):
            settings.full_clean()
        settings.school_email_domains, settings.require_school_email = "", True
        with self.assertRaisesMessage(ValidationError, "List at least one domain"):
            settings.full_clean()

    def test_patterns(self):
        from core.rules import rules_for

        rules = rules_for(Season.current(), Region.objects.get(code="western"))
        self.assertTrue(rules.is_school_email("anyone@gmail.com"))  # off by default
        RegionSchedule.objects.filter(region__code="western").update(require_school_email=True)
        rules = rules_for(Season.current(), Region.objects.get(code="western"))
        self.assertTrue(rules.is_school_email("Ann@CS.Lincoln.EDU"))
        self.assertFalse(rules.is_school_email("ann@lincoln.edu.example.com"))
        self.assertIn("school emails for students", rules.summary())


class StudentVerificationEmailTests(TestCase):
    """Every way a student lands on a roster emails them a verification link."""

    def outbox_for(self, email):
        return [m for m in mail.outbox if m.to == [email]]

    def assert_verification_sent(self, email):
        sent = self.outbox_for(email)
        self.assertEqual(len(sent), 1, f"expected one email to {email}")
        self.assertIn("/verify/", sent[0].body)
        self.assertIn("roster", sent[0].body)

    def test_students_listed_at_registration(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.register_team(Season.current(), registration(
                members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        self.assert_verification_sent("ana@example.edu")

    def test_students_on_a_team_staff_create(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.register_team(Season.current(), registration(
                members=(("Ana Ruiz", "ana@example.edu", None, {}),)), staff=west_organizer())
        self.assert_verification_sent("ana@example.edu")

    def test_student_the_team_adds(self):
        team = services.register_team(Season.current(), registration())
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            services.add_member(team, full_name="Ben Ng", email="ben@example.edu", actor=team.captain.user)
        self.assert_verification_sent("ben@example.edu")

    def test_student_who_joins_with_the_link(self):
        team = services.register_team(Season.current(), registration())
        services.set_join_link(team, enabled=True)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            services.add_member(Team.objects.get(pk=team.pk), full_name="Jo Joiner", email="jo@example.edu",
                                via_join_link=True)
        self.assert_verification_sent("jo@example.edu")

    def test_new_address_must_be_verified_again(self):
        team = services.register_team(Season.current(), registration(
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        student = team.members.get(email="ana@example.edu")
        services.staff_verify(student, actor=None)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            services.update_member(student, full_name="Ana Ruiz", email="ana.ruiz@example.edu",
                                   actor=team.captain.user)
        student.refresh_from_db()
        self.assertFalse(student.is_verified)
        self.assert_verification_sent("ana.ruiz@example.edu")
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):  # other edits send nothing
            services.update_member(student, full_name="Ana R. Ruiz", email="ana.ruiz@example.edu",
                                   actor=team.captain.user)
        self.assertEqual(mail.outbox, [])


class ChangeCaptainTests(TestCase):
    """Organizers of the team's region and administrators can replace the captain."""

    def setUp(self):
        self.team = services.register_team(Season.current(), registration(
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        self.captain = self.team.captain
        self.student = self.team.members.get(email="ana@example.edu")
        self.url = reverse("admin:teams_team_captain", args=[self.team.pk])
        mail.outbox.clear()

    def test_change_button_on_the_captains_row(self):
        self.client.force_login(west_organizer())
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(page, self.url)
        self.assertContains(page, "Change<span class=\"sr-only\"> captain")

    def test_promote_a_team_member_and_keep_the_old_captain(self):
        self.client.force_login(west_organizer())
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, {"member": self.student.pk, "old_captain": "keep"})
        self.assertRedirects(response, reverse("admin:teams_team_change", args=[self.team.pk]))
        self.captain.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(self.student.kind, TeamMember.Kind.CAPTAIN)
        self.assertEqual(self.captain.kind, TeamMember.Kind.MEMBER)
        self.assertIsNone(services.member_role_for(self.captain.user, self.team))  # no longer manages the team
        self.assertEqual([m.to for m in mail.outbox], [[self.student.email]])
        self.assertIn("/invite/", mail.outbox[0].body)
        event = self.team.events.get(kind="captain.changed")
        self.assertIn("stays on the roster as a team member", event.message)

    def test_new_person_and_remove_the_old_captain(self):
        self.client.force_login(west_organizer())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, {
                "full_name": "Nia New", "email": "Nia@Example.edu", "old_captain": "remove",
            })
        captain = self.team.members.get(kind=TeamMember.Kind.CAPTAIN)
        self.assertEqual((captain.full_name, captain.email), ("Nia New", "nia@example.edu"))
        self.assertFalse(self.team.members.filter(pk=self.captain.pk).exists())
        self.assertEqual([m.to for m in mail.outbox], [["nia@example.edu"]])
        # The invitation sets up their account and makes them captain of the team.
        token = mail.outbox[0].body.split("/invite/")[1].split("/")[0]
        self.assertEqual(services.member_from_token(token), captain)

    def test_form_needs_exactly_one_new_captain(self):
        self.client.force_login(west_organizer())
        both = self.client.post(self.url, {"member": self.student.pk, "full_name": "X", "email": "x@example.edu"})
        self.assertContains(both, "not both")
        neither = self.client.post(self.url, {"old_captain": "keep"})
        self.assertContains(neither, "Pick a team member, or enter")
        taken = self.client.post(self.url, {"full_name": "Dup", "email": self.student.email, "old_captain": "keep"})
        self.assertContains(taken, "already on this team")
        self.assertEqual(self.team.members.get(kind=TeamMember.Kind.CAPTAIN), self.captain)

    def test_only_the_regions_staff(self):
        mapping = RoleMapping.objects.create(group_name="east-org", role="organizer")
        mapping.regions.add(Region.objects.exclude(code__in=["western", "nationals"]).first())
        for user in (staff_user("east@wccomps.org", "east-org"), self.captain.user):
            self.client.force_login(user)
            self.assertIn(self.client.post(self.url, {"member": self.student.pk}).status_code, (302, 403, 404))
        with self.assertRaises(PermissionDenied):
            services.change_captain(self.team, actor=self.captain.user, member=self.student)
        self.assertEqual(self.team.members.get(kind=TeamMember.Kind.CAPTAIN), self.captain)
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.client.post(self.url, {"member": self.student.pk, "old_captain": "keep"})
        self.assertEqual(self.team.members.get(kind=TeamMember.Kind.CAPTAIN), self.student)


class StaffLinkTests(TestCase):
    """Organizers of the team's region and administrators can take a link to send another way."""

    def setUp(self):
        self.team = services.register_team(Season.current(), registration(
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        self.coach = self.team.coaches[0]
        self.student = self.team.members.get(email="ana@example.edu")

    def link_url(self, member):
        return reverse("admin:teams_team_link", args=[self.team.pk, member.pk])

    def test_coach_gets_an_invitation_that_works(self):
        self.client.force_login(west_organizer())
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(page, self.link_url(self.coach))
        response = self.client.post(self.link_url(self.coach))
        link = response.context["link"]
        self.assertIn("/invite/", link)
        self.assertEqual(services.member_from_token(link.rstrip("/").rsplit("/", 1)[1]), self.coach)
        event = self.team.events.get(kind="member.link_shared")
        self.assertIn(self.coach.email, event.message)
        self.assertEqual(len(mail.outbox), 0)  # nothing emailed

    def test_captain_link_verifies_them(self):
        captain = self.team.captain
        self.client.force_login(west_organizer())
        link = self.client.post(self.link_url(captain)).context["link"]
        self.client.logout()
        self.client.get(link[link.index("/", 8):])
        captain.refresh_from_db()
        self.assertTrue(captain.is_verified)
        used = self.team.events.get(kind="member.verified")
        self.assertIn("with a link from staff", used.message)
        self.assertTrue(used.data["via_staff_link"])

    def test_students_get_no_link(self):
        self.client.force_login(west_organizer())
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertNotContains(page, self.link_url(self.student))
        self.assertContains(page, reverse("admin:teams_team_verify", args=[self.team.pk, self.student.pk]))
        self.assertNotIn("link", getattr(self.client.post(self.link_url(self.student)), "context", None) or {})
        with self.assertRaises(TeamRuleError):
            services.staff_link(self.student, actor=None)
        self.assertFalse(self.team.events.filter(kind="member.link_shared").exists())

    def test_audit_log_shows_taking_and_using_a_link(self):
        organizer = west_organizer()
        self.client.force_login(organizer)
        self.client.post(self.link_url(self.coach))
        self.client.post(reverse("admin:teams_team_join_link", args=[self.team.pk]), {"action": "create"})
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        log = self.client.get(reverse("admin:core_auditevent_changelist"))
        self.assertContains(log, f"Staff took an invitation link for {self.coach.email}")
        self.assertContains(log, "Created a new member join link")

    def test_links_expire_after_48_hours(self):
        self.assertEqual(settings.VERIFICATION_MAX_AGE, 48 * 3600)
        self.assertEqual(settings.PASSWORD_RESET_TIMEOUT, 48 * 3600)
        self.assertEqual(settings.DOCUMENT_LINK_MAX_AGE, 48 * 3600)
        token = services.make_member_token(self.student, from_staff=True)
        with patch("django.core.signing.time.time", return_value=time.time() + 48 * 3600 + 60):
            self.assertIsNone(services.member_from_token(token))
        self.assertEqual(services.member_from_token(token), self.student)

    def test_other_regions_and_viewers_cant(self):
        mapping = RoleMapping.objects.create(group_name="east-org", role="organizer")
        mapping.regions.add(Region.objects.exclude(code__in=["western", "nationals"]).first())
        self.client.force_login(staff_user("east@wccomps.org", "east-org"))
        self.assertIn(self.client.post(self.link_url(self.coach)).status_code, (403, 404))
        viewers = RoleMapping.objects.create(group_name="west-view", role="viewer")
        viewers.regions.add(Region.objects.get(code="western"))
        self.client.force_login(staff_user("view@wccomps.org", "west-view"))
        self.assertIn(self.client.post(self.link_url(self.coach)).status_code, (403, 404))
        self.assertFalse(self.team.events.filter(kind="member.link_shared").exists())
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.assertEqual(self.client.post(self.link_url(self.coach)).status_code, 200)

    def test_not_for_people_already_verified(self):
        services.staff_verify(self.team.captain, actor=None)
        with self.assertRaises(TeamRuleError):
            services.staff_link(self.team.captain, actor=None)

    def test_staff_can_create_and_turn_off_the_join_link(self):
        self.client.force_login(west_organizer())
        url = reverse("admin:teams_team_join_link", args=[self.team.pk])
        self.client.post(url, {"action": "create"})
        self.team.refresh_from_db()
        self.assertIsNotNone(self.team.join_code)
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(page, str(self.team.join_code))
        self.client.post(url, {"action": "disable"})
        self.team.refresh_from_db()
        self.assertIsNone(self.team.join_code)


class ResendVerificationTests(TestCase):
    """Anyone on the team who isn't verified can be sent a new link: captain, coaches and students."""

    def setUp(self):
        self.team = services.register_team(Season.current(), registration(
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        self.student = self.team.members.get(email="ana@example.edu")
        mail.outbox.clear()

    def test_student_gets_a_verification_email_that_works(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.resend(self.student, actor=None)
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn("on the roster of team", body)
        self.assertIn("48 hours", body)
        self.assertIn("confirm your email address and your details", body)
        path = re.search(r"https?://[^/\s]+(/\S+)", body).group(1)
        self.assertContains(self.client.get(path), "Confirm your details")
        self.student.refresh_from_db()
        self.assertFalse(self.student.is_verified)
        self.client.post(path, {"full_name": "Ana Ruiz", "student_status": "undergraduate"})
        self.student.refresh_from_db()
        self.assertTrue(self.student.is_verified)

    def test_confirming_details_keeps_the_graduate_limit(self):
        PortalSettings.objects.filter(pk=1).update(max_graduates=0)
        path = reverse("teams:verify", args=[services.make_member_token(self.student)])
        response = self.client.post(path, {"full_name": "Ana Ruiz", "student_status": "graduate"})
        self.assertContains(response, "already has 0 graduate students")
        self.student.refresh_from_db()
        self.assertFalse(self.student.is_verified)

    def test_staff_see_resend_for_students(self):
        self.client.force_login(west_organizer())
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(page, reverse("admin:teams_team_resend", args=[self.team.pk, self.student.pk]))

    def test_bulk_resend_reaches_everyone_unverified(self):
        self.client.force_login(west_organizer())
        url = reverse("admin:teams_team_changelist")
        data = {"action": "bulk_resend", "_selected_action": [self.team.pk]}
        page = self.client.post(url, data)
        self.assertContains(page, self.student.email)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {**data, "apply": "1"})
        unverified = [m.email for m in self.team.members.all() if not m.is_verified]
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), sorted(unverified))

    def test_only_staff_resend_verification_and_the_team_can_still_reinvite_coaches(self):
        captain = self.team.captain
        self.client.force_login(captain.user)
        for member in (captain, self.student):
            url = reverse("teams:member_resend", args=[self.team.team_id, member.pk])
            self.assertEqual(self.client.post(url).status_code, 403)
        page = self.client.get(reverse("teams:dashboard") + f"?team={self.team.team_id}")
        self.assertNotContains(page, "Resend Verification")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("teams:member_resend", args=[self.team.team_id, self.team.coaches[0].pk]))
        self.assertEqual([m.to[0] for m in mail.outbox], [self.team.coaches[0].email])
