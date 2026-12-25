import re
from html import unescape
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import jwt
from django.core import mail
from django.core.exceptions import SuspiciousOperation
from django.db import transaction
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import include, path, reverse

from core.models import Region

from .backends import LocalBackend, StaffOIDCBackend
from .models import RoleMapping, User
from .roles import ALL_REGIONS, Role, has_role, region_scope, role_scopes

# Include the real OIDC routes regardless of whether the project's settings enable SSO.
urlpatterns = [
    path("oidc/", include("mozilla_django_oidc.urls")),
    path("", include("registration.urls")),
]

OIDC_SETTINGS = dict(
    OIDC_RP_CLIENT_ID="portal",
    OIDC_RP_CLIENT_SECRET="oidc-test-signing-key-for-hs256-only",
    OIDC_RP_SIGN_ALGO="HS256",
    OIDC_GROUPS_CLAIM="groups",
    OIDC_OP_TOKEN_ENDPOINT="https://idp.test/token",
    OIDC_OP_USER_ENDPOINT="https://idp.test/userinfo",
    OIDC_OP_JWKS_ENDPOINT="https://idp.test/jwks",
    OIDC_OP_ISSUER="https://idp.test/application/o/circus/",
)


def claims(**overrides):
    data = {
        "iss": OIDC_SETTINGS["OIDC_OP_ISSUER"],
        "aud": OIDC_SETTINGS["OIDC_RP_CLIENT_ID"],
        "nonce": "test-nonce",
        "sub": "abc123",
        "email": "Pat@WCComps.org",
        "name": "Pat Organizer",
        "groups": ["circus-organizers", "unrelated"],
    }
    data.update(overrides)
    return data


@override_settings(**OIDC_SETTINGS)
class StaffOIDCBackendTests(TestCase):
    def setUp(self):
        self.backend = StaffOIDCBackend()

    def login(self, *, userinfo=None, omit=(), **overrides):
        signed = claims(**overrides)
        for name in omit:
            del signed[name]
        token = jwt.encode(signed, self.backend.OIDC_RP_CLIENT_SECRET, algorithm="HS256")
        payload = self.backend.verify_token(token, nonce="test-nonce")
        with patch("mozilla_django_oidc.auth.requests.get") as get:
            get.return_value.headers = {"content-type": "application/json"}
            get.return_value.json.return_value = {"sub": "abc123"} if userinfo is None else userinfo
            return self.backend.get_or_create_user("access-token", token, payload)

    def test_creates_staff_user_with_groups(self):
        user = self.login()
        self.assertEqual(user.email, "pat@wccomps.org")
        self.assertEqual(user.full_name, "Pat Organizer")
        self.assertTrue(user.is_sso)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.oidc_groups, ["circus-organizers", "unrelated"])
        self.assertTrue(has_role(user, Role.ORGANIZER))
        self.assertTrue(has_role(user, Role.VIEWER))
        self.assertFalse(has_role(user, Role.ADMINISTRATOR))

    def test_matches_on_sub_not_email(self):
        first = self.login()
        second = self.login(email="pat.new@wccomps.org", groups=["circus-admins"])
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.email, "pat.new@wccomps.org")
        refreshed = User.objects.get(pk=first.pk)
        self.assertTrue(has_role(refreshed, Role.ADMINISTRATOR))

    def test_removed_group_loses_role_at_next_login(self):
        self.login()
        user = self.login(groups=[])
        user = User.objects.get(pk=user.pk)
        self.assertFalse(has_role(user, Role.VIEWER))

    def test_rejects_invalid_signed_binding_even_with_matching_userinfo_claims(self):
        userinfo = claims(azp="portal")
        for overrides in (
            {"iss": "https://other.test/"},
            {"omit": ("iss",)},
            {"aud": "another-client"},
            {"omit": ("aud",)},
            {"aud": ["portal", "other"]},
            {"aud": ["portal", "other"], "azp": "other"},
            {"azp": "other"},
            {"omit": ("sub",)},
        ):
            with self.subTest(**overrides), self.assertRaises(SuspiciousOperation):
                self.login(userinfo=userinfo, **overrides)

    def test_userinfo_must_match_signed_subject(self):
        for userinfo in ({}, {"sub": "different-user"}):
            with self.subTest(userinfo=userinfo), self.assertRaises(SuspiciousOperation):
                self.login(userinfo=userinfo)

    def test_signed_groups_win_but_userinfo_can_fill_gaps(self):
        userinfo = claims(iss="https://other.test/", groups=["circus-admins"])
        user = self.login(aud=["portal", "other"], azp="portal", groups=[], userinfo=userinfo)
        self.assertEqual(user.oidc_issuer, OIDC_SETTINGS["OIDC_OP_ISSUER"])
        self.assertFalse(has_role(user, Role.ADMINISTRATOR))
        self.assertTrue(has_role(self.login(omit=("groups",), userinfo=userinfo), Role.ADMINISTRATOR))

    def test_refuses_to_take_over_team_account(self):
        User.objects.create_user(email="pat@wccomps.org", password="x" * 14)
        with self.assertRaises(SuspiciousOperation):
            self.login()

    def test_single_string_group_claim(self):
        user = self.login(groups="circus-admins")
        self.assertEqual(user.oidc_groups, ["circus-admins"])

    def test_sso_user_cannot_use_password_login(self):
        user = self.login()
        user.set_password("some-long-password")
        user.save()
        self.assertIsNone(
            LocalBackend().authenticate(None, username=user.email, password="some-long-password")
        )


class RoleScopeTests(TestCase):
    def user(self, *groups):
        return User(email="s@wccomps.org", auth_source=User.Source.OIDC, oidc_groups=list(groups))

    def test_region_scope_union(self):
        west = Region.objects.get(code="western")
        east = Region.objects.get(code="eastern")
        a = RoleMapping.objects.create(group_name="org-west", role="organizer")
        a.regions.add(west)
        b = RoleMapping.objects.create(group_name="org-east", role="organizer")
        b.regions.add(east)

        user = self.user("org-west")
        self.assertTrue(has_role(user, Role.ORGANIZER, west))
        self.assertFalse(has_role(user, Role.ORGANIZER, east))

        both = self.user("org-west", "org-east")
        self.assertEqual(region_scope(both, Role.ORGANIZER), {west.id, east.id})

        every_region = self.user("org-west", "circus-organizers")  # seeded with every region
        self.assertEqual(region_scope(every_region, Role.ORGANIZER), set(Region.objects.values_list("pk", flat=True)))

    def test_no_regions_grants_nothing_but_administrators_cover_every_region(self):
        RoleMapping.objects.create(group_name="org-none", role="organizer")
        self.assertEqual(role_scopes(self.user("org-none")), {})
        admins = RoleMapping.objects.create(group_name="listed-admins", role=Role.ADMINISTRATOR)
        admins.regions.add(Region.objects.get(code="western"))  # ignored: administrators are global
        self.assertIs(region_scope(self.user("listed-admins"), Role.ADMINISTRATOR), ALL_REGIONS)

    def test_role_mapping_prevents_single_and_bulk_region_deletion(self):
        region = Region.objects.create(name="Temporary", code="temporary")
        other = Region.objects.create(name="Other temporary", code="other-temporary")
        mapping = RoleMapping.objects.create(group_name="regional-organizers", role=Role.ORGANIZER)
        mapping.regions.add(region)
        for delete in (region.delete, Region.objects.filter(pk__in=[region.pk, other.pk]).delete):
            with self.assertRaises(ProtectedError), transaction.atomic():
                delete()
        self.assertEqual(region_scope(self.user(mapping.group_name), Role.ORGANIZER), {region.pk})
        self.assertTrue(Region.objects.filter(pk=other.pk).exists())

    def test_role_mapping_form_needs_regions_except_for_administrators(self):
        from .admin import RoleMappingForm

        west = Region.objects.get(code="western")
        cases = (
            ({"role": "organizer", "regions": []}, False),
            ({"role": "organizer", "regions": [west.pk]}, True),
            ({"role": "administrator", "regions": [west.pk]}, False),
            ({"role": "administrator", "regions": []}, True),
        )
        for data, valid in cases:
            with self.subTest(**data):
                form = RoleMappingForm({"group_name": f"form-{data['role']}", "note": "", **data})
                self.assertEqual(form.is_valid(), valid, form.errors)

    def test_grader_is_not_viewer(self):
        user = self.user("circus-graders")
        self.assertTrue(has_role(user, Role.GRADER))
        self.assertFalse(has_role(user, Role.VIEWER))

    def test_superuser_is_administrator(self):
        user = User(email="root@wccomps.org", is_superuser=True)
        self.assertTrue(has_role(user, Role.ADMINISTRATOR))
        self.assertFalse(has_role(user, Role.GRADER))


class PortalConfigTests(TestCase):
    def write(self, text):
        import tempfile
        from pathlib import Path

        handle = tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False)
        handle.write(text)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return handle.name

    def test_reads_sections_by_setting_name(self):
        from registration.config import Config

        config = Config(self.write("[auth]\nstaff_login = local\n[email]\npassword = p%ss\n"))
        self.assertEqual(config.get("STAFF_LOGIN"), "local")
        self.assertEqual(config.get("EMAIL_HOST_PASSWORD"), "p%ss")
        self.assertIsNone(config.get("OIDC_RP_CLIENT_ID"))

    def test_unknown_key_is_an_error(self):
        from registration.config import Config

        with self.assertRaisesMessage(RuntimeError, "[auth] staff_logn"):
            Config(self.write("[auth]\nstaff_logn = local\n"))

    def test_missing_file_is_fine(self):
        from registration.config import Config

        self.assertFalse(Config("/nonexistent/portal.ini").loaded)


class LocalStaffTests(TestCase):
    PASSWORD = "correct-horse-battery-staple"

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.west = Region.objects.get(code="western")
        mapping = RoleMapping.objects.create(group_name="circus-org-west", role="organizer")
        mapping.regions.add(self.west)
        self.user = User.objects.create_user(
            email="lead@wccomps.org", password=self.PASSWORD, staff_groups=["circus-org-west"],
        )

    def login(self):
        return self.client.post(reverse("accounts:login"), {"username": "lead@wccomps.org", "password": self.PASSWORD})

    @override_settings(LOCAL_STAFF_LOGIN=True)
    def test_local_staff_gets_roles_from_groups(self):
        self.assertTrue(has_role(self.user, Role.ORGANIZER, self.west))
        self.assertFalse(has_role(self.user, Role.ADMINISTRATOR))
        response = self.login()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    @override_settings(LOCAL_STAFF_LOGIN=False, OIDC_ENABLED=False)
    def test_emergency_only_is_distinct_from_unavailable_staff_sign_in(self):
        for name in ("accounts:login", "accounts:staff_login"):
            for enabled in (False, True):
                with self.subTest(page=name, emergency=enabled), self.settings(BREAK_GLASS_LOGIN=enabled):
                    response = self.client.get(reverse(name))
                    self.assertNotContains(response, "Log in with a password")
                    if enabled:
                        self.assertContains(response, "Only emergency administrator login is available")
                        self.assertContains(response, "Emergency Administrator Login")
                        self.assertNotContains(response, "Staff sign-in is unavailable")
                    else:
                        self.assertContains(response, "Staff sign-in is unavailable")
                        self.assertNotContains(response, "Emergency Administrator Login")

    @override_settings(LOCAL_STAFF_LOGIN=True)
    def test_inactive_only_region_hides_creation_actions(self):
        self.client.force_login(self.user)
        links = [reverse("admin:teams_team_add"), reverse("admin:teams_team_import_csv")]
        dashboard = reverse("admin:index")
        active = self.client.get(dashboard)
        self.west.active = False
        self.west.save(update_fields=["active"])
        inactive = self.client.get(dashboard)
        for link in links:
            self.assertContains(active, f'href="{link}"')
            self.assertNotContains(inactive, f'href="{link}"')

    def test_first_time_password_recovery_explains_admin_resend(self):
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        response = self.client.post(reverse("accounts:password_reset"), {"email": self.user.email}, follow=True)
        self.assertFalse(mail.outbox)
        self.assertContains(response, "Email a set-password link")
        self.assertNotContains(response, self.user.email)

    @override_settings(LOCAL_STAFF_LOGIN=False)
    def test_sso_only_refuses_local_staff(self):
        self.assertFalse(has_role(User.objects.get(pk=self.user.pk), Role.ORGANIZER))
        self.assertEqual(self.login().status_code, 200)  # form redisplayed with an error

    @override_settings(BREAK_GLASS_LOGIN=False)
    def test_break_glass_can_be_disabled(self):
        User.objects.create_superuser(email="root@localhost.test", password=self.PASSWORD)
        response = self.client.post(reverse("accounts:login"),
                                    {"username": "root@localhost.test", "password": self.PASSWORD})
        self.assertEqual(response.status_code, 200)

    @override_settings(LOCAL_STAFF_LOGIN=True)
    def test_admin_created_staff_receives_setup_link_only_after_commit(self):
        self.client.force_login(User.objects.create_superuser(email="root@localhost.test"))
        data = {"email": "new@wccomps.org", "full_name": "New Lead", "staff_groups": ["circus-org-west"]}
        url = reverse("admin:accounts_user_add")
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            self.assertEqual(self.client.post(url, data).status_code, 302)
            transaction.set_rollback(True)
        self.assertFalse(mail.outbox)
        self.assertFalse(User.objects.filter(email=data["email"]).exists())

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(url, data).status_code, 302)
            self.assertFalse(mail.outbox)
        new = User.objects.get(email=data["email"])
        self.assertEqual(new.staff_groups, data["staff_groups"])
        self.assertFalse(new.has_usable_password())
        self.assertIn("/password/reset/", mail.outbox[-1].body)

    def test_resend_counts_only_sent_links_and_skips_sso(self):
        self.client.force_login(User.objects.create_superuser(email="root@localhost.test"))
        failed = User.objects.create_user(email="failed@wccomps.org")
        delivered = User.objects.create_user(email="delivered@wccomps.org")
        sso = User.objects.create_user(email="sso@wccomps.org", auth_source=User.Source.OIDC)

        def send_mail(**kwargs):
            if kwargs["recipient_list"] == [failed.email]:
                return 0
            return mail.send_mail(**kwargs)

        with patch("core.emails.send_mail", side_effect=send_mail):
            response = self.client.post(reverse("admin:accounts_user_changelist"), {
                "action": "resend_welcome",
                "_selected_action": [failed.pk, delivered.pk, sso.pk],
            }, follow=True)

        self.assertContains(response, f"The password setup email for {failed.email} could not be sent.")
        self.assertContains(response, "Sent 1 link(s).")
        self.assertContains(response, "SSO accounts were skipped.")
        self.assertEqual([email.to for email in mail.outbox], [[delivered.email]])

    def test_user_page_resends_the_invite_and_gives_a_link(self):
        from core.models import AuditEvent

        self.client.force_login(User.objects.create_superuser(email="root@localhost.test"))
        new = User.objects.create_user(email="new@wccomps.org", full_name="Amelia Example")
        page = self.client.get(reverse("admin:accounts_user_change", args=[new.pk]))
        resend_url = reverse("admin:accounts_user_resend_invite", args=[new.pk])
        link_url = reverse("admin:accounts_user_get_link", args=[new.pk])
        self.assertContains(page, resend_url)
        self.assertContains(page, link_url)

        self.assertEqual(self.client.get(resend_url).status_code, 200)  # asks first
        self.assertEqual(len(mail.outbox), 0)
        self.client.post(resend_url)
        self.assertEqual([email.to for email in mail.outbox], [[new.email]])
        self.assertIn("48 hours", mail.outbox[0].body)

        link = self.client.post(link_url).context_data["link"]
        self.assertIn("/password/reset/", link)
        self.assertEqual(self.client.get(link[link.index("/", 8):]).status_code, 302)  # opens the set-password form
        kinds = set(AuditEvent.objects.filter(message__contains=new.email).values_list("kind", flat=True))
        self.assertEqual(kinds, {"staff.invited", "staff.link_shared"})

    def test_admin_can_mark_a_staff_account_verified(self):
        from core.models import AuditEvent

        self.client.force_login(User.objects.create_superuser(email="root@localhost.test"))
        new = User.objects.create_user(email="new@wccomps.org")
        url = reverse("admin:accounts_user_mark_verified", args=[new.pk])
        self.assertContains(self.client.get(reverse("admin:accounts_user_change", args=[new.pk])), url)
        self.client.post(url)
        new.refresh_from_db()
        self.assertIsNotNone(new.email_verified_at)
        self.assertTrue(AuditEvent.objects.filter(kind="staff.verified", message__contains=new.email).exists())
        self.assertNotContains(self.client.get(reverse("admin:accounts_user_change", args=[new.pk])), url)

    def test_only_administrators_can_use_the_user_page_buttons(self):
        peer = User.objects.create_user(email="peer@wccomps.org", staff_groups=["circus-org-west"])
        self.client.force_login(self.user)  # an organizer for the same region
        for name in ("admin:accounts_user_mark_verified", "admin:accounts_user_resend_invite", "admin:accounts_user_get_link"):
            response = self.client.post(reverse(name, args=[peer.pk]))
            self.assertIn(response.status_code, (302, 403, 404))
            self.assertNotIn("link", getattr(response, "context_data", None) or {})
        peer.refresh_from_db()
        self.assertIsNone(peer.email_verified_at)
        self.assertEqual(len(mail.outbox), 0)

    def test_addstaff_command(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("addstaff", "cmd@wccomps.org", "--group", "circus-org-west", "--no-email", stdout=out, stderr=StringIO())
        self.assertIn("/password/reset/", out.getvalue())
        self.assertEqual(User.objects.get(email="cmd@wccomps.org").staff_groups, ["circus-org-west"])

    def test_ensureadmin_command(self):
        from io import StringIO

        from django.core.management import call_command

        def run(**env):
            out = StringIO()
            with patch.dict("os.environ", env, clear=False):
                call_command("ensureadmin", stdout=out)
            return out.getvalue()

        first = "first-break-glass-password"
        self.assertIn("skipping", run(ADMIN_EMAIL="", ADMIN_PASSWORD=first))
        self.assertIn("Created admin", run(ADMIN_EMAIL=" Root@WCComps.org ", ADMIN_PASSWORD=first))
        admin = User.objects.get(email="root@wccomps.org")
        self.assertTrue(admin.is_superuser and admin.check_password(first))
        self.assertIn("up to date", run(ADMIN_EMAIL="root@wccomps.org", ADMIN_PASSWORD=first))
        User.objects.filter(pk=admin.pk).update(is_active=False, email_verified_at=None)
        self.assertIn("Reset admin", run(ADMIN_EMAIL="root@wccomps.org", ADMIN_PASSWORD="second-break-glass-password"))
        admin.refresh_from_db()
        self.assertTrue(admin.is_active and admin.check_password("second-break-glass-password"))
        self.assertIsNotNone(admin.email_verified_at)
        self.assertEqual(User.objects.filter(email__iexact="root@wccomps.org").count(), 1)

    def test_ensureadmin_refuses_staff_accounts_and_removes_superuser(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        sso = User.objects.create_user(
            email="sso.admin@wccomps.org", auth_source=User.Source.OIDC, is_superuser=True, is_staff=True
        )
        local = User.objects.create_user(
            email="local.org@wccomps.org", password="their-own-password", staff_groups=["circus-org-west"]
        )
        for account, kind in ((sso, "staff SSO"), (local, "local staff")):
            env = {"ADMIN_EMAIL": account.email, "ADMIN_PASSWORD": "break-glass-pw"}
            with patch.dict("os.environ", env), self.assertRaisesMessage(CommandError, kind):
                call_command("ensureadmin")
            account.refresh_from_db()
            self.assertFalse(account.is_superuser or account.is_staff)
        self.assertFalse(sso.has_usable_password())
        self.assertTrue(local.check_password("their-own-password"))
        from core.models import AuditEvent

        self.assertEqual(
            list(AuditEvent.objects.filter(kind="staff.superuser_removed").values_list("message", flat=True)),
            ["sso.admin@wccomps.org lost superuser access: a staff SSO account can't be the break-glass admin."],
        )

    def test_superuser_change_page_has_no_staff_groups(self):
        from django.contrib import admin

        user_admin = admin.site._registry[User]
        root = User.objects.create_superuser("root@wccomps.org", "break-glass-pw")
        member = User.objects.create_user(email="member@wccomps.org")
        self.assertNotIn("staff_groups", user_admin.get_fields(None, root))
        self.assertIn("staff_groups", user_admin.get_fields(None, member))


class RegistrationLoginTests(TestCase):
    PASSWORD = "correct-horse-battery-staple"

    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.get(code="western")
        RoleMapping.objects.create(group_name="registration-viewers", role=Role.VIEWER).regions.add(cls.region)

    def setUp(self):
        self.regional = reverse("teams:register_region", args=[self.region.registration_code])
        self.admin = reverse("admin:index")
        self.staff_landing = [reverse("staff:home"), self.admin]

    def login(self, user, next_url):
        return self.client.post(reverse("accounts:login"), {
            "username": user.email, "password": self.PASSWORD, "next": next_url,
        }, follow=True)

    @override_settings(LOCAL_STAFF_LOGIN=True)
    def test_local_staff_bypasses_registration_but_keeps_other_next(self):
        user = User.objects.create_user(
            email="local-staff@example.test", password=self.PASSWORD, staff_groups=["registration-viewers"],
        )
        admin_next = f"{self.admin}?source=menu"
        for next_url, expected in (
            (reverse("teams:register"), self.staff_landing),
            (self.regional, self.staff_landing),
            (self.regional.rstrip("/"), self.staff_landing),
            (f"http://testserver{self.regional}?source=menu#registration-heading", self.staff_landing),
            (admin_next, [admin_next]),
            ("https://example.test/admin/", [reverse("teams:dashboard"), *self.staff_landing]),
        ):
            with self.subTest(next_url=next_url):
                self.client.logout()
                response = self.login(user, next_url)
                self.assertEqual([url for url, _ in response.redirect_chain], expected)
                self.assertEqual(response.status_code, 200)

    def test_team_password_login_returns_to_preselected_region(self):
        user = User.objects.create_user(email="captain@example.test", password=self.PASSWORD)
        response = self.login(user, self.regional)
        self.assertRedirects(response, self.regional)
        self.assertEqual(response.context["form"]["region"].initial, self.region.pk)

    @override_settings(
        ROOT_URLCONF=__name__, OIDC_ENABLED=True,
        OIDC_OP_AUTHORIZATION_ENDPOINT="https://idp.test/authorize",
        AUTHENTICATION_BACKENDS=["accounts.backends.StaffOIDCBackend", "accounts.backends.RolePermissionBackend"],
        **OIDC_SETTINGS,
    )
    def test_staff_sso_bypasses_registration_but_keeps_other_next(self):
        user = User.objects.create_user(
            email="sso-staff@example.test", auth_source=User.Source.OIDC, oidc_groups=["registration-viewers"],
        )
        preserves_next = f"{self.admin}?source=menu&tab=teams"
        oidc_path = re.escape(reverse("oidc_authentication_init"))
        for page, next_url, expected in (
            ("accounts:login", reverse("teams:register"), self.staff_landing),
            ("accounts:login", self.regional, self.staff_landing),
            ("accounts:staff_login", self.regional, self.staff_landing),
            ("accounts:login", preserves_next, [preserves_next]),
            ("accounts:staff_login", preserves_next, [preserves_next]),
        ):
            with self.subTest(page=page, next_url=next_url):
                self.client.logout()
                response = self.client.get(reverse(page, query={"next": next_url}))
                response_link = re.search(rf'href="({oidc_path}\?[^"]+)"', response.content.decode())
                self.assertIsNotNone(response_link)
                provider_redirect = self.client.get(unescape(response_link.group(1)))
                state = parse_qs(urlsplit(provider_redirect["Location"]).query)["state"][0]
                with patch.object(StaffOIDCBackend, "authenticate", return_value=user):
                    result = self.client.get(
                        reverse("oidc_authentication_callback"), {"code": "test-code", "state": state}, follow=True,
                    )
                self.assertEqual([url for url, _ in result.redirect_chain], expected)
                self.assertEqual(result.status_code, 200)


@override_settings(LOCAL_STAFF_LOGIN=True)
class AdminStaffWelcomeTests(TransactionTestCase):
    serialized_rollback = True

    def test_admin_sees_resend_guidance_when_delivery_fails_after_commit(self):
        self.client.force_login(User.objects.create_superuser(email="root@localhost.test"))
        with patch("core.emails.send_mail", side_effect=OSError("SMTP unavailable")), \
                self.assertLogs("accounts.admin", "ERROR"):
            response = self.client.post(reverse("admin:accounts_user_add"), {
                "email": "new@wccomps.org", "full_name": "New Lead", "staff_groups": ["circus-organizers"],
            }, follow=True)

        self.assertContains(response, "The password setup email for new@wccomps.org could not be sent.")
        self.assertContains(response, "choose “Email a set-password link”")
        self.assertNotContains(response, "Sent a password setup email")
        self.assertFalse(User.objects.get(email="new@wccomps.org").has_usable_password())


@override_settings(**OIDC_SETTINGS, OIDC_OP_AUTHORIZATION_ENDPOINT="https://idp.test/authorize")
class OIDCProviderErrorTests(TestCase):
    def test_token_error_shows_failed_page_not_500(self):
        from unittest import mock

        import requests

        backend = StaffOIDCBackend()
        error = requests.HTTPError("Get Token Error (status: 400, body: invalid_client)")
        with mock.patch("mozilla_django_oidc.auth.OIDCAuthenticationBackend.authenticate", side_effect=error), \
                self.assertLogs("accounts.backends", "ERROR") as logs:
            self.assertIsNone(backend.authenticate(None, code="x", state="y"))
        self.assertIn("invalid_client", logs.output[0])
