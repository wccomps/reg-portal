import os
import shutil
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RoleMapping
from competitions.models import Competition, CompetitionEntry, SubmissionSlot
from core.models import AuditEvent, PortalSettings, Region, RegionSchedule, Season, TeamState
from core.privacy import erase_person
from teams import services as team_services
from teams.models import Team, TeamMember
from teams.services import TeamRuleError
from teams.tests import links_in, path_of, registration, staff_user

from . import services
from .models import Document, DocumentRequirement, DocumentType, PendingFileDeletion, private_storage

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"



def ask(*, schedule, doc_type, **fields):
    """Request a document type in a schedule. Every-region types are already requested there."""
    requirement, _ = DocumentRequirement.objects.update_or_create(schedule=schedule, doc_type=doc_type, defaults=fields)
    return requirement

def pdf(name="resume.pdf", content=PDF):
    return SimpleUploadedFile(name, content, content_type="application/pdf")


class PrivateMediaMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        self.media = tempfile.mkdtemp()
        self.override = override_settings(PRIVATE_MEDIA_ROOT=self.media)
        self.override.enable()
        private_storage._setup()

    def tearDown(self):
        self.override.disable()
        private_storage._setup()
        shutil.rmtree(self.media, ignore_errors=True)
        super().tearDown()


def west():
    return Region.objects.get(code="western")


def set_schedule(season, region, **fields):
    """Fill in the region's seeded schedule (every CCDC region has one)."""
    schedule, _ = RegionSchedule.objects.update_or_create(season=season, region=region, defaults=fields)
    return schedule


class RegionRulesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.season = Season.current()
        self.schedule = set_schedule(
            self.season, west(), max_members=8, max_alternates=4,
            max_graduates=2,
        )

    def member(self, n, alternate=False, graduate=False):
        return (f"Student {n}", f"s{n}@example.edu", None, {}, alternate, "graduate" if graduate else "")

    def test_ccdc_limits(self):
        reg = registration(members=tuple(self.member(i) for i in range(7))
                           + tuple(self.member(10 + i, alternate=True) for i in range(4)))
        team = team_services.register_team(self.season, reg)
        self.assertEqual(sum(1 for m in team.roster if m.is_alternate), 4)
        with self.assertRaisesMessage(TeamRuleError, "at most 4 alternates"):
            team_services.add_member(team, full_name="X", email="x@example.edu", is_alternate=True)
        with self.assertRaisesMessage(TeamRuleError, "at most 8 competitors"):
            team_services.add_member(team, full_name="X", email="x@example.edu")

    def test_graduate_limit(self):
        reg = registration(captain_student_status="graduate",
                           members=(self.member(1, graduate=True), self.member(2, graduate=True)))
        with self.assertRaisesMessage(TeamRuleError, "at most 2 graduate"):
            team_services.register_team(self.season, reg)

    def test_school_emails_for_students_only(self):
        PortalSettings.objects.filter(pk=1).update(school_email_domains="*.edu\n*.k12.ca.us")
        self.schedule.require_school_email = True
        self.schedule.save()
        for reg in (
            registration(captain_email="casey@gmail.com"),
            registration(members=(("Mo", "mo@lincoln.org", None),)),
        ):
            with self.assertRaisesMessage(TeamRuleError, "Use a school email address: *.edu, *.k12.ca.us."):
                team_services.register_team(self.season, reg)
        team = team_services.register_team(self.season, registration(
            coach_email="coach@gmail.com", members=(("Mo", "mo@lincoln.k12.ca.us", None),),
        ))
        with self.assertRaisesMessage(TeamRuleError, "Use a school email address"):
            team_services.add_member(team, full_name="X", email="x@example.com")
        # Off by default, and a region can turn it off again.
        self.schedule.require_school_email = False
        self.schedule.save()
        team_services.add_member(team, full_name="X", email="x@example.com")

    def test_closed_region_is_not_offered(self):
        self.schedule.registration_closes = timezone.now() - timedelta(days=1)
        self.schedule.save()
        page = self.client.get(reverse("teams:register"))
        regions = list(page.context["form"].fields["region"].queryset)
        self.assertNotIn(west(), regions)
        with self.assertRaisesMessage(TeamRuleError, "closed"):
            team_services.register_team(self.season, registration())

    def test_region_leader_edits_only_their_schedule(self):
        mapping = RoleMapping.objects.create(group_name="circus-org-west", role="organizer")
        mapping.regions.add(west())
        east = Region.objects.get(code="eastern")
        other = RegionSchedule.objects.create(season=self.season, region=east)
        self.client.force_login(staff_user("west@wccomps.org", "circus-org-west"))
        listing = self.client.get(reverse("admin:core_regionschedule_changelist"))
        self.assertContains(listing, "Western")
        self.assertEqual(
            self.client.get(reverse("admin:core_regionschedule_change", args=[other.pk])).status_code, 302
        )


class RosterOverrideTests(TestCase):
    def setUp(self):
        cache.clear()
        self.season = Season.current()
        self.team = team_services.register_team(self.season, registration())
        self.captain = self.team.captain.user
        self.schedule = set_schedule(
            self.season, west(), roster_deadline=timezone.now() - timedelta(hours=1)
        )

    def test_deadline_locks_and_reopen_unlocks(self):
        self.assertFalse(team_services.can_edit_roster(self.captain, self.team))
        with self.captureOnCommitCallbacks(execute=True):
            team_services.set_roster_override(
                self.team, Team.RosterOverride.OPEN, until=timezone.now() + timedelta(days=2), reason="Late add"
            )
        self.assertTrue(team_services.can_edit_roster(self.captain, self.team))
        self.assertIn("Roster update", mail.outbox[-1].subject)
        self.assertTrue(self.team.events.filter(kind="roster.override", message__contains="Late add").exists())

    def test_reopen_expires(self):
        team_services.set_roster_override(
            self.team, Team.RosterOverride.OPEN, until=timezone.now() - timedelta(minutes=1)
        )
        self.assertFalse(team_services.can_edit_roster(self.captain, self.team))

    def test_lock_beats_open_deadline(self):
        self.schedule.roster_deadline = timezone.now() + timedelta(days=5)
        self.schedule.save()
        self.assertTrue(team_services.can_edit_roster(self.captain, self.team))
        team_services.set_roster_override(self.team, Team.RosterOverride.LOCKED)
        self.assertFalse(team_services.can_edit_roster(self.captain, self.team))

    def test_admin_reopen_page(self):
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        until = timezone.localtime() + timedelta(days=3)
        response = self.client.post(reverse("admin:teams_team_roster", args=[self.team.pk]), {
            "override": "open", "until_0": until.strftime("%Y-%m-%d"), "until_1": until.strftime("%H:%M"),
            "reason": "Swap a student",
        })
        self.assertEqual(response.status_code, 302)
        self.team.refresh_from_db()
        self.assertEqual(self.team.roster_override, "open")
        self.assertIsNotNone(self.team.roster_open_until)


class DocumentCase(PrivateMediaMixin, TestCase):
    """A Western team. Western asks for a resume and a media release (both due by registration close)."""

    def setUp(self):
        super().setUp()
        self.season = Season.current()
        DocumentRequirement.objects.all().delete()  # the ones the migration made for the seeded types
        self.west_schedule = set_schedule(self.season, west())
        self.team = team_services.register_team(self.season, registration(
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        self.ana = self.team.members.get(email="ana@example.edu")
        self.resume = DocumentType.objects.create(name="Resume")
        self.release = DocumentType.objects.create(name="Media release", viewers_can_see=True)
        self.resume_req = ask(schedule=self.west_schedule, doc_type=self.resume)
        self.release_req = ask(schedule=self.west_schedule, doc_type=self.release)
        self.client.force_login(self.team.captain.user)
        self.url = reverse("documents:team", args=[self.team.team_id])

    def req(self, doc_type):
        return self.resume_req if doc_type == self.resume else self.release_req

    def upload(self, doc_type, member, file=None, requirement=None):
        requirement = requirement or self.req(doc_type)
        return self.client.post(self.url, {"requirement": requirement.pk, "member": member.pk if member else "",
                                           "file": file or pdf()})

    def student_link(self):
        return reverse("documents:link", args=[services.make_link_token(self.ana)])

    def upload_during_change(self, change, *, link=None, file=None):
        store = services.store

        def store_after_change(*args, **kwargs):
            # Commit the change outside store's savepoint so it survives rejection.
            change()
            return store(*args, **kwargs)

        with patch.object(services, "store", side_effect=store_after_change):
            if link:
                self.client.logout()
            return self.post_resume(link, file or pdf(content=b"not a pdf"))

    def post_resume(self, link, file):
        if link:
            return self.client.post(link, {"requirement": self.resume_req.pk, "file": file})
        return self.upload(self.resume, self.ana, file)


class DocumentTests(DocumentCase):
    def test_captain_uploads_for_student_and_checklist(self):
        self.assertTrue(any("Required documents" in label and not done
                            for _, label, done in team_services.checklist(self.team)))
        self.upload(self.resume, self.ana)
        doc = Document.objects.get(member=self.ana, doc_type=self.resume)
        self.assertEqual(doc.uploaded_via, "team")
        self.assertTrue(doc.file.name.endswith(".pdf"))
        self.assertNotIn("resume", doc.file.name)  # stored under a random name
        response = self.client.get(reverse("documents:download", args=[doc.pk]))
        self.assertEqual(b"".join(response.streaming_content), PDF)
        self.assertIn("attachment", response["Content-Disposition"])

    def test_rejects_non_pdf_on_the_selected_students_row(self):
        for upload, error in [
            (pdf("resume.pdf", b"MZ\x90\x00 not a pdf"), "This file isn&#x27;t a PDF."),
            (pdf("resume.docx"), "Upload a PDF file."),
        ]:
            with self.subTest(filename=upload.name):
                response = self.upload(self.resume, self.ana, upload)
                self.assertContains(response, "Upload not saved: Resume (Ana Ruiz).")
                self.assertContains(response, error)
                self.assertContains(response, "select your file again")
                self.assertContains(response, 'aria-invalid="true"', count=1)
                self.assertNotContains(response, upload.name)
        self.assertFalse(Document.objects.exists())

    def test_invalid_target_cannot_fall_back_to_a_team_document(self):
        team_type = DocumentType.objects.create(name="Team form", applies_to=DocumentType.AppliesTo.TEAM)
        requirement = ask(schedule=self.west_schedule, doc_type=team_type)
        response = self.client.post(self.url, {"requirement": requirement.pk, "member": "invalid", "file": pdf()})
        self.assertContains(response, "Choose a document from this checklist")
        self.assertNotContains(response, "Upload not saved: Team form")
        self.assertFalse(Document.objects.exists())

    def test_slot_anchors_survive_document_type_reordering(self):
        DocumentType.objects.update(order=1)
        team_type = DocumentType.objects.create(name="Team form", applies_to=DocumentType.AppliesTo.TEAM)
        requirement = ask(schedule=self.west_schedule, doc_type=team_type)
        anchors = (
            f"document-{requirement.pk}-team",
            f"document-{self.resume_req.pk}-{self.team.captain.pk}",
            f"document-{self.resume_req.pk}-{self.ana.pk}",
        )
        for order in (2, 0):
            with self.subTest(order=order):
                DocumentType.objects.filter(pk=team_type.pk).update(order=order)
                page = self.client.get(self.url)
                for anchor in anchors:
                    self.assertContains(page, f'id="{anchor}"', count=1)
                    self.assertContains(page, f'id="{anchor}-file"', count=1)

    def test_member_removed_during_upload_is_not_offered_for_retry(self):
        response = self.upload_during_change(
            lambda: team_services.remove_member(TeamMember.objects.get(pk=self.ana.pk)), file=pdf(),
        )
        self.assertContains(response, "This person was removed from the team or their email changed.")
        self.assertNotContains(response, "Ana Ruiz")
        self.assertFalse(Document.objects.exists())
        self.assertFalse(os.listdir(self.media))

    def test_member_email_change_during_upload_is_not_offered_for_retry(self):
        link = self.student_link()
        members = TeamMember.objects.filter(pk=self.ana.pk)

        def change_email():
            members.update(email="ana.new@example.edu")

        team_page = self.upload_during_change(change_email, file=pdf())
        self.assertContains(team_page, "This person was removed from the team or their email changed.")
        self.assertNotContains(team_page, 'aria-invalid="true"')
        members.update(email=self.ana.email)
        link_page = self.upload_during_change(change_email, link=link, file=pdf())
        self.assertContains(link_page, "This upload link is no longer valid.", status_code=400)
        self.assertNotContains(link_page, "Ana Ruiz", status_code=400)
        self.assertNotContains(link_page, 'name="file"', status_code=400)
        self.assertFalse(Document.objects.exists())

    def test_slot_removed_during_invalid_upload_is_not_offered_for_retry(self):
        for target in (None, self.student_link()):
            with self.subTest(link=bool(target)):
                DocumentType.objects.filter(pk=self.resume.pk).update(active=True)
                response = self.upload_during_change(
                    lambda: DocumentType.objects.filter(pk=self.resume.pk).update(active=False), link=target,
                )
                self.assertContains(response, "That document is no longer on this checklist.")
                self.assertNotContains(response, f'id="document-{self.resume_req.pk}-{self.ana.pk}"')
                self.assertContains(response, f'id="document-{self.release_req.pk}-{self.ana.pk}-file"')
        self.assertFalse(Document.objects.exists())

    def test_changed_document_type_neither_replaces_the_other_pdf_nor_targets_it_for_retry(self):
        current = services.store(self.team, self.release_req, self.ana, pdf("release.pdf"))
        self.release_req.delete()  # The shared release PDF remains, but its type is free for the edited requirement.
        for link in (None, self.student_link()):
            with self.subTest(link=bool(link)):
                response = self.upload_during_change(
                    lambda: DocumentRequirement.objects.filter(pk=self.resume_req.pk).update(doc_type=self.release),
                    link=link, file=pdf("resume.pdf"),
                )
                self.assertContains(response, "The requested document type changed.")
                self.assertNotContains(response, 'aria-invalid="true"')
                self.assert_only_current_pdf(current)
                DocumentRequirement.objects.filter(pk=self.resume_req.pk).update(doc_type=self.resume)

    def assert_only_current_pdf(self, document):
        self.assertEqual(Document.objects.get(is_current=True), document)
        folder, name = os.path.split(document.file.path)
        self.assertEqual(os.listdir(folder), [name])

    def test_changed_size_limit_or_blank_form_preserves_pdf_and_targets_retry(self):
        self.resume_req.template.save("old-form.pdf", pdf(), save=True)
        current = services.store(self.team, self.resume_req, self.ana, pdf("old.pdf"))

        def change_template():
            requirement = DocumentRequirement.objects.get(pk=self.resume_req.pk)
            requirement.template.save("new-form.pdf", pdf(), save=True)

        resume = DocumentType.objects.filter(pk=self.resume.pk)
        for change, upload, error in (
            (lambda: resume.update(max_size_mb=1), pdf(content=PDF + b" " * (1024 * 1024)),
             "The file is too large. The limit is 1 MB."),
            (change_template, pdf(), "The blank form changed."),
        ):
            with self.subTest(error=error):
                response = self.upload_during_change(change, file=upload)
                self.assertContains(response, error)
                self.assertContains(response, 'aria-invalid="true"', count=1)
                self.assert_only_current_pdf(current)

    def test_uploads_admitted_before_the_roster_deadline_can_finish_at_it(self):
        admitted_at = timezone.now()
        deadline = admitted_at + timedelta(minutes=1)
        set_schedule(self.season, west(), roster_deadline=deadline)
        now = admitted_at

        def reach_deadline():
            nonlocal now
            now = deadline

        for link, via in ((None, Document.Via.TEAM), (self.student_link(), Document.Via.LINK)):
            with self.subTest(via=via), patch("django.utils.timezone.now", side_effect=lambda: now):
                now = admitted_at
                response = self.upload_during_change(reach_deadline, link=link, file=pdf(f"{via}.pdf"))
                self.assertRedirects(response, link or self.url, fetch_redirect_response=False)
                self.assertContains(self.post_resume(link, pdf("too-late.pdf")), "The roster deadline passed")
                saved = Document.objects.get(is_current=True)
                self.assertEqual(saved.original_name, f"{via}.pdf")
                self.assertEqual(saved.uploaded_via, via)

    def test_roster_deadline_blocks_team_and_student_uploads_and_retries(self):
        now = timezone.now()
        region = west()

        def close_roster():
            set_schedule(self.season, region, roster_deadline=now - timedelta(hours=1))

        for link in (None, self.student_link()):
            for content in (PDF, b"not a pdf"):
                with self.subTest(link=bool(link), valid_pdf=content == PDF):
                    set_schedule(self.season, region, roster_deadline=now + timedelta(hours=1))
                    racing = self.upload_during_change(close_roster, link=link, file=pdf(content=content))
                    for response in (racing, self.post_resume(link, pdf())):
                        self.assertContains(response, "The roster deadline passed")
                        self.assertNotContains(response, 'name="file"')
                    self.assertFalse(Document.objects.exists())

    def test_organizer_can_retry_after_roster_locks_during_upload(self):
        self.client.force_login(staff_user("organizer@wccomps.org", "circus-organizers"))
        response = self.upload_during_change(
            lambda: Team.objects.filter(pk=self.team.pk).update(roster_override=Team.RosterOverride.LOCKED),
        )
        self.assertContains(response, "Upload not saved: Resume (Ana Ruiz).")
        self.assertContains(response, 'aria-invalid="true"', count=1)
        self.upload(self.resume, self.ana)
        self.assertEqual(Document.objects.get().uploaded_via, Document.Via.STAFF)

    def test_staff_permission_loss_during_upload_refreshes_visible_slots(self):
        mapping = RoleMapping.objects.create(group_name="upload-staff", role=RoleMapping.Role.ORGANIZER)
        mapping.regions.add(self.team.region)
        self.client.force_login(staff_user("organizer@wccomps.org", mapping.group_name))
        response = self.upload_during_change(
            lambda: RoleMapping.objects.filter(pk=mapping.pk).update(role=RoleMapping.Role.VIEWER),
        )
        self.assertContains(response, "You no longer have permission to upload documents for this team.")
        self.assertNotContains(response, f'id="document-{self.resume_req.pk}-{self.ana.pk}"')
        self.assertContains(response, f'id="document-{self.release_req.pk}-{self.ana.pk}"')
        self.assertNotContains(response, 'name="file"')
        self.assertFalse(Document.objects.exists())

    def test_team_access_revoked_during_upload_does_not_render_checklist(self):
        response = self.upload_during_change(
            lambda: TeamMember.objects.filter(pk=self.team.captain.pk).update(user=None),
        )
        self.assertNotContains(response, "Document checklist", status_code=403)
        self.assertFalse(Document.objects.exists())

    def test_student_links_require_an_applicable_open_slot_even_for_staff(self):
        alternate = team_services.add_member(self.team, full_name="Ben Fox", email="ben@example.edu", is_alternate=True)
        DocumentType.objects.update(include_alternates=False)
        DocumentRequirement.objects.update(required=False)
        send = reverse("documents:send_link", args=[self.team.team_id, self.ana.pk])
        other = reverse("documents:send_link", args=[self.team.team_id, alternate.pk])
        page = self.client.get(self.url)
        self.assertContains(page, f'action="{send}"', count=1)  # Several optional slots, one link.
        self.assertNotContains(page, f'action="{other}"')

        self.client.force_login(staff_user("organizer@wccomps.org", "circus-organizers"))
        set_schedule(self.season, west(), roster_deadline=timezone.now() - timedelta(hours=1))
        page = self.client.get(self.url)
        self.assertContains(page, f'id="document-{self.resume_req.pk}-{self.ana.pk}-file"')
        self.assertNotContains(page, f'action="{send}"')
        self.assertContains(self.client.post(send, follow=True), "Uploads are closed for this student&#x27;s documents.")
        self.assertFalse(mail.outbox)

    def test_replace_keeps_history(self):
        self.upload(self.resume, self.ana)
        self.upload(self.resume, self.ana)
        self.assertEqual(Document.objects.filter(member=self.ana).count(), 2)
        self.assertEqual(Document.objects.filter(member=self.ana, is_current=True).count(), 1)

    def test_database_rejects_second_current_document_in_each_slot(self):
        team_type = DocumentType.objects.create(name="Team form", applies_to=DocumentType.AppliesTo.TEAM)
        team_req = ask(schedule=self.west_schedule, doc_type=team_type)
        own_form = ask(
            schedule=set_schedule(self.season, Region.objects.get(code="nationals")), doc_type=self.resume)
        own_form.template.save("form.pdf", pdf(), save=True)
        for requirement, member in [(self.resume_req, self.ana), (team_req, None)]:
            with self.subTest(doc_type=requirement.doc_type):
                current = services.store(self.team, requirement, member, pdf())
                current.pk = None
                with self.assertRaises(IntegrityError), transaction.atomic():
                    current.save(force_insert=True)
        # Another region's own form is its own slot, so both stay current.
        Document.objects.create(team=self.team, doc_type=self.resume, member=self.ana, requirement=own_form,
                                file="documents/x.pdf", original_name="x.pdf", size=1, sha256="0")
        self.assertEqual(Document.objects.filter(member=self.ana, doc_type=self.resume, is_current=True).count(), 2)

    def test_upload_link_for_student(self):
        self.client.post(reverse("documents:send_link", args=[self.team.team_id, self.ana.pk]))
        link = path_of(links_in(mail.outbox[-1])[0])
        self.client.logout()
        self.assertContains(self.client.get(link), "Ana Ruiz")
        response = self.client.post(link, {"requirement": self.release_req.pk, "file": pdf(content=b"not a pdf")})
        self.assertContains(response, "Upload not saved: Media release.")
        self.assertContains(response, "This file isn&#x27;t a PDF.")
        self.assertContains(response, 'aria-invalid="true"', count=1)
        self.assertFalse(Document.objects.exists())

        response = self.client.post(link, {"requirement": self.release_req.pk, "file": pdf()}, follow=True)
        self.assertRedirects(response, link, fetch_redirect_response=False)
        self.assertContains(response, "Uploaded Media release: resume.pdf.")
        doc = Document.objects.get(member=self.ana, doc_type=self.release)
        self.assertEqual(doc.uploaded_via, "link")
        # The link can't upload for someone else.
        response = self.client.post(link, {
            "requirement": self.resume_req.pk, "member": self.team.captain.pk, "file": pdf(),
        })
        self.assertContains(response, "Choose a document from this checklist")
        self.assertNotContains(response, "Upload not saved: Resume")
        self.assertEqual(Document.objects.count(), 1)
        # A changed email kills the link.
        self.ana.email = "ana.new@example.edu"
        self.ana.save()
        self.assertEqual(self.client.get(link).status_code, 400)

    def test_student_post_skips_checklist_reads_and_get_reads_only_their_pdfs(self):
        other = services.store(self.team, self.resume_req, self.team.captain, pdf("captain-only.pdf"))
        link = self.student_link()
        self.client.logout()

        def document_reads(captured):
            table = connections["default"].ops.quote_name(Document._meta.db_table)
            return [sql for query in captured.captured_queries if (sql := query["sql"]).startswith("SELECT ")
                    and sql.partition(" FROM ")[2].startswith(f"{table} ")]

        with CaptureQueriesContext(connections["default"]) as post_queries:
            response = self.client.post(link, {"requirement": self.resume_req.pk, "file": pdf("student.pdf")})
        self.assertRedirects(response, link, fetch_redirect_response=False)
        self.assertEqual(document_reads(post_queries), [])

        with CaptureQueriesContext(connections["default"]) as get_queries:
            page = self.client.get(link)
        self.assertContains(page, "student.pdf")
        self.assertNotContains(page, other.original_name)
        current_read, = document_reads(get_queries)
        self.assertIn(f'"member_id" = {self.ana.pk}', current_read)

    def test_staff_visibility_and_review(self):
        self.upload(self.resume, self.ana)
        self.upload(self.release, self.ana)
        resume = Document.objects.get(doc_type=self.resume)
        self.client.force_login(staff_user("view@wccomps.org", "circus-viewers"))
        self.assertEqual(self.client.get(reverse("documents:download", args=[resume.pk])).status_code, 403)
        team_record = reverse("admin:teams_team_change", args=[self.team.pk])
        self.assertContains(self.client.get(self.url), f'href="{team_record}">Back to Team Record</a>')
        listing = self.client.get(reverse("admin:documents_document_changelist"))
        self.assertContains(listing, "Media release")
        self.assertNotContains(listing, ">Resume<")
        admin = staff_user("admin@wccomps.org", "circus-admins")
        with self.captureOnCommitCallbacks(execute=True):
            services.review(resume, Document.Status.REJECTED, note="Use your full name", actor=admin)
            self.assertFalse(mail.outbox)
        team_mail, student_mail = mail.outbox
        self.assertCountEqual(team_mail.to, ["captain@example.edu", "coach@example.edu"])
        self.assertEqual([path_of(link) for link in links_in(team_mail)], [self.url])
        self.assertEqual(student_mail.to, [self.ana.email])
        for message in mail.outbox:
            self.assertIn("needs a new upload", message.subject)
            self.assertIn("Use your full name", message.body)
        student_link, = links_in(student_mail)
        self.client.logout()
        self.assertContains(self.client.get(path_of(student_link)), "Ana Ruiz")

    def test_student_rejection_advice_links_only_to_an_open_matching_slot(self):
        resume = services.store(self.team, self.resume_req, self.ana, pdf())
        TeamMember.objects.filter(pk=self.ana.pk).update(is_alternate=True)
        defaults = {"active": True, "applies_to": DocumentType.AppliesTo.PERSON, "include_alternates": True}
        for change in ({"active": False}, {"applies_to": DocumentType.AppliesTo.TEAM}, {"include_alternates": False}, {}):
            with self.subTest(change=change):
                if not change:
                    set_schedule(self.season, west(), roster_deadline=timezone.now() - timedelta(hours=1))
                with self.captureOnCommitCallbacks(execute=True):
                    services.review(resume, Document.Status.REJECTED, note="Use your full name")
                    DocumentType.objects.filter(pk=self.resume.pk).update(**(defaults | change))
                team_mail, student_mail = mail.outbox
                self.assertEqual(student_mail.to, [self.ana.email])
                self.assertIn("Ask your team captain or coach", student_mail.body)
                self.assertIn("Contact your regional organizers", team_mail.body)
                self.assertEqual([path_of(link) for link in links_in(team_mail)], [] if change else [self.url])
                self.assertFalse(links_in(student_mail))
                for message in (team_mail, student_mail):
                    self.assertIn("Use your full name", message.body)
                    self.assertIn("This document can no longer be replaced" if change else
                                  "Uploads are currently closed", message.body)
                mail.outbox.clear()

    def test_team_and_coach_rejections_only_link_while_the_slot_exists(self):
        team_type = DocumentType.objects.create(name="Team form", applies_to=DocumentType.AppliesTo.TEAM)
        requirement = ask(schedule=self.west_schedule, doc_type=team_type)
        self.resume.ask_coach = True
        self.resume.save(update_fields=["ask_coach"])
        coach = self.team.coach
        for req, member in ((requirement, None), (self.resume_req, coach)):
            with self.subTest(member=member):
                document = services.store(self.team, req, member, pdf())
                with self.captureOnCommitCallbacks(execute=True):
                    services.review(document, Document.Status.REJECTED)
                message, = mail.outbox
                self.assertCountEqual(message.to, [self.team.captain.email, coach.email])
                self.assertIn("Upload a new PDF here", message.body)
                self.assertEqual([path_of(link) for link in links_in(message)], [self.url])
                mail.outbox.clear()
                with self.captureOnCommitCallbacks(execute=True):
                    services.review(document, Document.Status.REJECTED)
                    if member is None:
                        DocumentType.objects.filter(pk=team_type.pk).update(applies_to=DocumentType.AppliesTo.PERSON)
                    else:
                        TeamMember.objects.filter(pk=coach.pk).update(declined_at=timezone.now())
                message, = mail.outbox
                self.assertCountEqual(message.to, [self.team.captain.email] if member else
                                      [self.team.captain.email, coach.email])
                self.assertIn("Contact your regional organizers", message.body)
                self.assertFalse(links_in(message))
                mail.outbox.clear()

    def test_failed_contact_email_does_not_suppress_student_link(self):
        resume = services.store(self.team, self.resume_req, self.ana, pdf())
        send = services.send_system_email

        def deliver(recipients, *args):
            if self.team.captain.email in recipients:
                raise ConnectionError("Contact delivery failed")
            return send(recipients, *args)

        with patch.object(services, "send_system_email", deliver), self.assertLogs(level="ERROR"):
            with self.captureOnCommitCallbacks(execute=True):
                services.review(resume, Document.Status.REJECTED)
        message, = mail.outbox
        self.assertEqual(message.to, [self.ana.email])
        self.assertContains(self.client.get(path_of(links_in(message)[0])), "Ana Ruiz")

    def test_rejection_of_captains_document_only_sends_team_link(self):
        resume = services.store(self.team, self.resume_req, self.team.captain, pdf())
        with self.captureOnCommitCallbacks(execute=True):
            services.review(resume, Document.Status.REJECTED)
        message, = mail.outbox
        self.assertCountEqual(message.to, ["captain@example.edu", "coach@example.edu"])
        self.assertEqual([path_of(link) for link in links_in(message)], [self.url])

    def test_review_of_replaced_upload_does_not_email(self):
        old = services.store(self.team, self.resume_req, self.ana, pdf())
        current = services.store(self.team, self.resume_req, self.ana, pdf())
        with self.captureOnCommitCallbacks(execute=True):
            services.review(old, Document.Status.REJECTED)
        self.assertFalse(mail.outbox)
        old.refresh_from_db()
        current.refresh_from_db()
        self.assertFalse(old.is_current)
        self.assertEqual(old.status, Document.Status.REJECTED)
        self.assertTrue(current.is_current)
        self.assertEqual(current.status, Document.Status.SUBMITTED)

    def test_replacement_before_commit_suppresses_queued_rejection(self):
        original = services.store(self.team, self.resume_req, self.ana, pdf())
        with self.captureOnCommitCallbacks(execute=True):
            services.review(original, Document.Status.REJECTED)
            services.store(self.team, self.resume_req, self.ana, pdf())
        self.assertFalse(mail.outbox)

    def test_rolled_back_review_does_not_email(self):
        original = services.store(self.team, self.resume_req, self.ana, pdf())
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            services.review(original, Document.Status.REJECTED)
            transaction.set_rollback(True)
        self.assertFalse(mail.outbox)
        original.refresh_from_db()
        self.assertEqual(original.status, Document.Status.SUBMITTED)

    def test_resume_book_zip(self):
        self.upload(self.resume, self.ana)
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        response = self.client.post(reverse("admin:documents_document_changelist"), {
            "action": "download_zip", "_selected_action": list(Document.objects.values_list("pk", flat=True)),
        })
        import io
        import zipfile

        archive = zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content)))
        self.assertEqual(len(archive.namelist()), 1)
        self.assertIn("Ana Ruiz - Resume.pdf", archive.namelist()[0])

    def test_files_deleted_with_member(self):
        self.upload(self.resume, self.ana)
        path = Document.objects.get().file.path
        with self.captureOnCommitCallbacks(execute=True):
            team_services.remove_member(self.ana)
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(path))

    def test_storage_failure_is_retryable_after_commit(self):
        from django.core.management import call_command

        self.upload(self.resume, self.ana)
        doc = Document.objects.get()
        path = doc.file.path
        with patch("documents.models.Path.unlink", side_effect=OSError("Unavailable")), self.assertLogs(level="ERROR"):
            with self.captureOnCommitCallbacks(execute=True):
                doc.delete()
        self.assertFalse(Document.objects.exists())
        self.assertTrue(os.path.exists(path))
        self.assertEqual(PendingFileDeletion.objects.get().name, doc.file.name)
        call_command("retry_file_deletions")
        self.assertFalse(os.path.exists(path))
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_missing_volume_preserves_one_retry_for_duplicate_deletions(self):
        from django.core.management import call_command

        doc = services.store(self.team, self.resume_req, self.ana, pdf())
        path = doc.file.path
        offline = self.media + ".offline"
        os.rename(self.media, offline)
        try:
            with self.assertLogs(level="ERROR"), self.captureOnCommitCallbacks(execute=True):
                doc.delete()
                PendingFileDeletion.schedule(doc.file, "default")
            self.assertEqual(PendingFileDeletion.objects.get().name, doc.file.name)
        finally:
            os.rename(offline, self.media)
        self.assertTrue(os.path.exists(path))
        call_command("retry_file_deletions")
        self.assertFalse(os.path.exists(path))
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_files_kept_when_member_removal_rolls_back(self):
        doc = services.store(self.team, self.resume_req, self.ana, pdf())
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            team_services.remove_member(self.ana)
            transaction.set_rollback(True)
        doc.refresh_from_db()
        with doc.file.open("rb") as handle:
            self.assertEqual(handle.read(), PDF)


@skipUnlessDBFeature("has_select_for_update_nowait", "has_select_for_no_key_update")
class ConcurrentUploadTests(PrivateMediaMixin, TransactionTestCase):
    serialized_rollback = True

    def test_erasing_contact_blocks_upload_until_anonymized(self):
        from core.testing import submit_blocked

        team = team_services.register_team(Season.current(), registration())
        member = team.captain
        requirement = ask(
            schedule=set_schedule(team.season, team.region), doc_type=DocumentType.objects.create(name="Resume"))
        save = TeamMember.save

        with ThreadPoolExecutor(max_workers=1) as pool:
            def upload_before_anonymizing(contact, *args, **kwargs):
                nonlocal upload
                upload = submit_blocked(pool, services.store, team, requirement, member, pdf())
                return save(contact, *args, **kwargs)

            upload = None
            with patch.object(TeamMember, "save", upload_before_anonymizing):
                erase_person(member.email)
            with self.assertRaisesMessage(ValidationError, "This person was removed"):
                upload.result(timeout=5)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(os.listdir(self.media))

    def test_privacy_erasure_during_hash_rejects_stale_membership(self):
        team = team_services.register_team(Season.current(), registration(
            members=(("Ana Ruiz", "ana@example.edu", None, {}),)))
        requirement = ask(
            schedule=set_schedule(team.season, team.region), doc_type=DocumentType.objects.create(name="Resume"))

        def erase(email):
            try:
                erase_person(email)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            for member in (team.members.get(kind=TeamMember.Kind.MEMBER), team.captain):
                with self.subTest(kind=member.kind):
                    upload = pdf()
                    original_chunks = upload.chunks

                    def erase_during_hash():
                        pool.submit(erase, member.email).result(timeout=5)
                        yield from original_chunks()

                    with patch.object(upload, "chunks", erase_during_hash):
                        with self.assertRaisesMessage(ValidationError, "This person was removed"):
                            services.store(team, requirement, member, upload)
                    self.assertFalse(Document.objects.exists())
                    self.assertFalse(os.listdir(self.media))

    def test_upload_shares_requirement_with_other_teams_but_blocks_deletion(self):
        team = team_services.register_team(Season.current(), registration())
        other = team_services.register_team(team.season, registration(
            school_name="Another School", captain_email="another@example.edu", coach_email="coach2@example.edu",
        ))
        requirement = ask(
            schedule=set_schedule(team.season, team.region), doc_type=DocumentType.objects.create(name="Resume"))
        requirement.template.save("form.pdf", pdf(), save=True)
        original = services.store(team, requirement, team.captain, pdf("original.pdf"))

        def delete_requirement():
            DocumentRequirement.objects.get(pk=requirement.pk).delete()

        def with_lock_timeout(action):
            try:
                with transaction.atomic(), connections["default"].cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '250ms'")
                    return action()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                replacement = services.store(team, requirement, team.captain, pdf("replacement.pdf"))
                other_doc = pool.submit(with_lock_timeout, lambda: services.store(
                    other, requirement, other.captain, pdf(),
                )).result(timeout=5)

                def edit_requirement():
                    DocumentRequirement.objects.filter(pk=requirement.pk).update(instructions="New instructions")

                for change in (edit_requirement, delete_requirement):
                    with self.assertRaises(DatabaseError) as blocked:
                        pool.submit(with_lock_timeout, change).result(timeout=5)
                    cause = blocked.exception.__cause__
                    self.assertEqual(getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None), "55P03")

            stale = pdf("stale.pdf")
            original_chunks = stale.chunks

            def delete_during_hash():
                pool.submit(with_lock_timeout, delete_requirement).result(timeout=5)
                yield from original_chunks()

            with patch.object(stale, "chunks", delete_during_hash), self.assertRaisesMessage(
                ValidationError, "This team isn't asked for that document.",
            ):
                services.store(team, requirement, team.captain, stale)

        self.assertCountEqual(Document.objects.filter(is_current=True), [replacement, other_doc])
        original.refresh_from_db()
        self.assertIsNone(original.requirement_id)
        self.assertCountEqual(os.listdir(os.path.dirname(original.file.path)), [
            os.path.basename(original.file.path), os.path.basename(replacement.file.path),
        ])

    def test_first_team_upload_serializes_a_competing_upload(self):
        team = team_services.register_team(Season.current(), registration())
        requirement = ask(
            schedule=set_schedule(team.season, team.region),
            doc_type=DocumentType.objects.create(name="Team form", applies_to=DocumentType.AppliesTo.TEAM))
        team_locked = Future()

        def upload_second():
            try:
                # Verify the first upload holds the stable row lock without relying on sleeps.
                try:
                    with transaction.atomic():
                        Team.objects.select_for_update(nowait=True, no_key=True).get(pk=team.pk)
                except DatabaseError:
                    team_locked.set_result(True)
                else:
                    team_locked.set_result(False)
                return services.store(team, requirement, None, pdf("second.pdf"))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                first = services.store(team, requirement, None, pdf("first.pdf"))
                second_upload = pool.submit(upload_second)
                self.assertTrue(team_locked.result(timeout=5))
            second = second_upload.result(timeout=5)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.is_current)
        self.assertTrue(second.is_current)


class RegionDocumentTests(DocumentCase):
    """Documents asked for by regions: own forms, moves, due dates, What's due, reminders."""

    def setUp(self):
        super().setUp()
        self.nationals = Region.objects.get(code="nationals")
        self.national_schedule = set_schedule(self.season, self.nationals)
        self.national = Competition.objects.create(name="National CCDC", season=self.season,
                                                   status=Competition.Status.PUBLISHED)
        self.national.regions.add(self.nationals)
        self.admin = staff_user("admin@wccomps.org", "circus-admins")

    def own_form(self, schedule, doc_type, **fields):
        requirement = ask(schedule=schedule, doc_type=doc_type, **fields)
        requirement.template.save("form.pdf", pdf(), save=True)
        return requirement

    def move_to_nationals(self):
        with self.captureOnCommitCallbacks(execute=True):
            team_services.move_team(self.team, self.nationals, actor=self.admin)
        self.team.refresh_from_db()

    def test_a_team_owes_its_regions_documents(self):
        self.assertEqual({r.pk for r in services.requirements_for(self.team)},
                         {self.resume_req.pk, self.release_req.pk})
        ask(schedule=self.national_schedule, doc_type=self.resume)
        self.assertEqual(len(services.requirements_for(self.team)), 2)  # not Nationals' until it moves there

    def test_one_upload_counts_for_every_region_without_its_own_form(self):
        national_resume = ask(schedule=self.national_schedule, doc_type=self.resume)
        self.upload(self.resume, self.ana)
        self.move_to_nationals()
        done = {s.requirement.pk for s in services.slots(self.team) if s.member == self.ana and s.done}
        self.assertEqual(done, {national_resume.pk})

    def test_each_regions_own_form_needs_its_own_upload_and_both_stay_after_a_move(self):
        self.release_req.delete()
        western_release = self.own_form(self.west_schedule, self.release)
        national_release = self.own_form(self.national_schedule, self.release)
        self.upload(self.release, self.ana, requirement=western_release)
        self.move_to_nationals()
        releases = {s.requirement.pk: s for s in services.slots(self.team)
                    if s.member == self.ana and s.doc_type == self.release}
        self.assertTrue(releases[western_release.pk].done)  # still listed, under Western
        self.assertFalse(releases[national_release.pk].done)
        self.assertEqual(services.upload_window(western_release, self.team)[0], False)
        self.client.force_login(self.admin)
        self.upload(self.release, self.ana, requirement=national_release)
        self.assertEqual(Document.objects.filter(member=self.ana, doc_type=self.release, is_current=True).count(), 2)
        page = self.client.get(self.url)
        self.assertContains(page, "Download Western's blank form")
        self.assertContains(page, "Download National CCDC's blank form")
        for requirement in (western_release, national_release):
            self.assertContains(page, f'id="document-{requirement.pk}-{self.ana.pk}"', count=1)
        # Only Nationals' missing documents count now.
        self.assertTrue(all(s.requirement.schedule == self.national_schedule
                            for s in services.missing_required(self.team)))

    def test_western_organizers_keep_their_own_form_after_a_move(self):
        self.release_req.delete()
        western_release = self.own_form(self.west_schedule, self.release)
        self.upload(self.release, self.ana, requirement=western_release)
        self.move_to_nationals()
        doc = Document.objects.get()
        from teams.tests import west_organizer

        self.client.force_login(west_organizer())
        self.assertEqual(self.client.get(reverse("documents:download", args=[doc.pk])).status_code, 200)
        self.assertContains(self.client.get(reverse("admin:documents_document_changelist")), self.team.team_id)
        with self.captureOnCommitCallbacks(execute=True):
            services.review(doc, Document.Status.REJECTED)
        contacts, student = mail.outbox
        self.assertIn("Contact the Western organizers", contacts.body)
        self.assertIn("contact the Western organizers", student.body)
        self.assertFalse(links_in(student))

    def test_moved_teams_regional_competition_staff_have_no_team_record_link(self):
        from teams.tests import west_organizer

        regional = Competition.objects.create(name="Western Regional", season=self.season)
        regional.regions.add(west())
        CompetitionEntry.objects.create(competition=regional, team=self.team)
        self.move_to_nationals()
        national_resume = ask(schedule=self.national_schedule, doc_type=self.resume)

        self.client.force_login(west_organizer())
        page = self.client.get(self.url)
        self.assertContains(page, f'id="document-{national_resume.pk}-{self.ana.pk}-file"')
        self.assertNotContains(page, reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertRedirects(self.upload(self.resume, self.ana, requirement=national_resume), self.url)
        self.assertEqual(Document.objects.get().uploaded_via, Document.Via.STAFF)

    def test_due_dates_come_from_the_regions_schedule(self):
        deadline = timezone.now() + timedelta(days=9)
        set_schedule(self.season, west(), roster_deadline=deadline)
        self.assertEqual({s.due for s in services.slots(self.team)}, {deadline})

    def test_own_due_date_is_separate_from_the_roster_deadline(self):
        set_schedule(self.season, west(), roster_deadline=timezone.now() - timedelta(hours=1))
        later = ask(schedule=self.west_schedule, doc_type=DocumentType.objects.create(
            name="Photo consent"), due_by_registration=False, due_at=timezone.now() + timedelta(days=3))
        self.upload(self.release, self.ana)  # due by registration close: closed
        self.assertFalse(Document.objects.filter(doc_type=self.release).exists())
        self.upload(later.doc_type, self.ana, requirement=later)  # its own date: still open
        self.assertTrue(Document.objects.filter(doc_type=later.doc_type).exists())
        later.due_at = timezone.now() - timedelta(minutes=1)
        later.save()
        self.upload(later.doc_type, self.ana, requirement=later)
        self.assertEqual(Document.objects.filter(doc_type=later.doc_type).count(), 1)
        self.client.force_login(self.admin)  # organizers can still upload
        self.upload(later.doc_type, self.ana, requirement=later)
        self.assertEqual(Document.objects.filter(doc_type=later.doc_type).count(), 2)

    def test_student_can_retry_an_independent_requirement_after_registration_closes(self):
        set_schedule(self.season, west(), roster_deadline=timezone.now() - timedelta(hours=1))
        self.resume_req.due_by_registration = False
        self.resume_req.due_at = timezone.now() + timedelta(days=1)
        self.resume_req.save(update_fields=["due_by_registration", "due_at"])
        document = services.store(self.team, self.resume_req, self.ana, pdf())
        with self.captureOnCommitCallbacks(execute=True):
            services.review(document, Document.Status.REJECTED)
        _, student_mail = mail.outbox
        student_link, = links_in(student_mail)
        link = path_of(student_link)

        self.client.logout()
        response = self.client.post(link, {"requirement": self.resume_req.pk, "file": pdf(content=b"not a pdf")})
        self.assertContains(response, "Upload not saved: Resume.")
        self.assertContains(response, f'id="document-{self.resume_req.pk}-{self.ana.pk}-file"')
        self.assertNotContains(response, f'id="document-{self.release_req.pk}-{self.ana.pk}-file"')
        response = self.client.post(link, {"requirement": self.resume_req.pk, "file": pdf("corrected.pdf")})
        self.assertRedirects(response, link)
        self.assertEqual(Document.objects.get(is_current=True).original_name, "corrected.pdf")

    def test_checklist_counts_only_registration_documents(self):
        self.resume_req.required = False
        self.resume_req.save()
        ask(schedule=self.west_schedule, doc_type=DocumentType.objects.create(
            name="Photo consent"), due_by_registration=False, due_at=timezone.now() + timedelta(days=30))
        for member in self.team.roster:
            self.upload(self.release, member)
        completion = {key: done for key, _, done in team_services.checklist(self.team)}
        self.assertTrue(completion["documents"])

    def test_dashboard_shows_whats_due_for_documents_and_submissions(self):
        self.team.state = TeamState.objects.get(slug="registered")
        self.team.save()
        CompetitionEntry.objects.create(competition=self.national, team=self.team)
        self.national.deadline = timezone.now() + timedelta(days=5)
        self.national.save()
        SubmissionSlot.objects.create(competition=self.national, name="Report")
        services.store(self.team, self.resume_req, self.ana, pdf(), actor=self.admin)
        page = self.client.get(reverse("teams:dashboard"))
        self.assertContains(page, "What's due")
        groups = {group: items for group, items in page.context["whats_due"]}
        resume_url = f"{self.url}#document-{self.resume_req.pk}-{self.ana.pk}"
        report_url = reverse("competitions:team_detail", args=[self.team.team_id, self.national.pk])
        self.assertIn(("Resume", resume_url), [(item.name, item.url) for item in groups[west()]])
        self.assertIn(("Report", report_url), [(item.name, item.url) for item in groups[self.national]])
        self.assertContains(page, f'href="{resume_url}"')
        self.assertContains(page, f'href="{report_url}"')
        self.assertContains(page, "Missing")
        self.assertContains(page, "waiting for review")

    def test_region_reminder_with_free_text(self):
        self.client.force_login(self.admin)
        url = reverse("admin:core_regionschedule_remind", args=[self.west_schedule.pk])
        data = {"items": [f"doc:{self.release_req.pk}"], "audience": "missing",
                "message": "Please send these by Friday & thanks!"}
        preview = self.client.post(url, {**data, "preview": "1"})
        self.assertContains(preview, self.team.team_id)
        self.assertEqual(len(mail.outbox), 0)
        self.client.post(url, {**data, "send": "1"})
        to_contacts = [m for m in mail.outbox if self.team.captain.email in m.to]
        self.assertEqual(len(to_contacts), 1)
        self.assertIn("Please send these by Friday & thanks!", to_contacts[0].body)
        self.assertIn("Western: Media release", to_contacts[0].body)
        self.assertNotIn("Resume", to_contacts[0].body)
        to_ana = [m for m in mail.outbox if m.to == ["ana@example.edu"]]
        self.assertEqual(len(to_ana), 1)
        self.assertIn("/documents/u/", to_ana[0].body)
        self.assertTrue(AuditEvent.objects.filter(team_id=self.team.pk, kind="team.reminded").exists())
        for member in [*self.team.roster, *self.team.active_coaches]:
            if self.release.applies_to_member(member):
                services.store(self.team, self.release_req, member, pdf(), actor=self.admin)
        mail.outbox.clear()
        self.client.post(url, {**data, "send": "1"})
        self.assertEqual(len(mail.outbox), 0)  # nothing missing any more

    def test_region_reminder_preview_and_delivery_exclude_closed_student_uploads(self):
        self.client.force_login(self.admin)
        now = timezone.now()
        set_schedule(self.season, west(), roster_deadline=now - timedelta(hours=1))
        url = reverse("admin:core_regionschedule_remind", args=[self.west_schedule.pk])
        data = {"items": [f"doc:{self.resume_req.pk}", f"doc:{self.release_req.pk}"], "audience": "missing"}

        for resume_open in (False, True):
            with self.subTest(resume_open=resume_open):
                if resume_open:
                    DocumentRequirement.objects.filter(pk=self.resume_req.pk).update(
                        due_by_registration=False, due_at=now + timedelta(days=1),
                    )
                preview = self.client.post(url, {**data, "preview": "1"})
                self.assertContains(preview, "Resume (Ana Ruiz)")
                self.assertContains(preview, "Media release (Ana Ruiz)")
                self.assertEqual("· 1 student" in preview.content.decode(), resume_open)
                self.assertFalse(mail.outbox)

                self.client.post(url, {**data, "send": "1"})
                contacts, = [m for m in mail.outbox if self.team.captain.email in m.to]
                students = [m for m in mail.outbox if m is not contacts]
                self.assertIn("Resume for Ana Ruiz", contacts.body)
                self.assertIn("Media release for Ana Ruiz", contacts.body)
                self.assertEqual("can get upload links" in contacts.body, resume_open)
                self.assertEqual([m.to for m in students], [[self.ana.email]] if resume_open else [])
                for student in students:
                    self.assertIn("Resume", student.body)
                    self.assertNotIn("Media release", student.body)
                    self.assertIn("/documents/u/", student.body)
                mail.outbox.clear()

    def test_student_reminders_recheck_each_window_during_delivery(self):
        ben = team_services.add_member(self.team, full_name="Ben Fox", email="ben@example.edu")
        now = timezone.now()
        resume_deadline = now + timedelta(minutes=1)
        release_deadline = now + timedelta(minutes=2)
        for requirement, deadline in ((self.resume_req, resume_deadline), (self.release_req, release_deadline)):
            DocumentRequirement.objects.filter(pk=requirement.pk).update(due_by_registration=False, due_at=deadline)
        send = services.send_system_email

        def send_and_advance(to, subject, template, context):
            nonlocal now
            send(to, subject, template, context)
            if template == "reminder_member":
                now = release_deadline

        with patch("django.utils.timezone.now", side_effect=lambda: now), \
                patch.object(services, "send_system_email", side_effect=send_and_advance):
            plans = services.plan_reminders([self.team])
            now = resume_deadline
            sent = services.send_reminders(plans, message="", actor=self.admin)

        self.assertEqual(sent, 2)
        contacts, = [m for m in mail.outbox if self.team.captain.email in m.to]
        student, = [m for m in mail.outbox if m.to == [self.ana.email]]
        self.assertFalse(any(ben.email in m.to for m in mail.outbox))
        self.assertIn("Resume for Ana Ruiz", contacts.body)
        self.assertIn("Media release", student.body)
        self.assertNotIn("Resume", student.body)

    def test_competition_reminder_only_considers_selected_submissions(self):
        self.team.state = TeamState.objects.get(slug="registered")
        self.team.save()
        self.move_to_nationals()
        CompetitionEntry.objects.create(competition=self.national, team=self.team)
        report = SubmissionSlot.objects.create(competition=self.national, name="Report")
        appendix = SubmissionSlot.objects.create(competition=self.national, name="Appendix", required=False)
        self.client.force_login(self.admin)
        url = reverse("admin:competitions_competition_remind", args=[self.national.pk])
        data = {"audience": "missing", "message": "", "send": "1"}
        self.client.post(url, {**data, "items": [f"slot:{appendix.pk}"]})
        self.assertFalse(mail.outbox)
        self.client.post(url, {**data, "items": [f"slot:{report.pk}"], "audience": "all"})
        reminder, = mail.outbox
        self.assertIn("National CCDC: Report", reminder.body)
        self.assertNotIn("Appendix", reminder.body)
        self.national.refresh_from_db()
        self.assertIsNotNone(self.national.reminded_at)

    def test_organizers_of_other_regions_cant_send_reminders(self):
        mapping = RoleMapping.objects.create(group_name="east-org", role="organizer")
        mapping.regions.add(Region.objects.exclude(code__in=["western", "nationals"]).first())
        self.client.force_login(staff_user("east@wccomps.org", "east-org"))
        url = reverse("admin:core_regionschedule_remind", args=[self.west_schedule.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_team_list_reminder_action(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("admin:teams_team_changelist"), {
            "action": "bulk_remind", "_selected_action": [self.team.pk], "apply": "1", "message": "Hi",
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(any(self.team.captain.email in m.to and "Resume" in m.body for m in mail.outbox))

    def test_region_schedule_page_has_documents_requested(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse("admin:core_regionschedule_change", args=[self.west_schedule.pk]))
        self.assertContains(page, "Documents requested")
        self.assertContains(page, "document_requirements-TOTAL_FORMS")


class GradingTests(DocumentCase):
    def setUp(self):
        super().setUp()
        self.team.state = TeamState.objects.get(slug="registered")
        self.team.save()
        self.competition = Competition.objects.create(name="Western Regional", season=self.season,
                                                      status=Competition.Status.PUBLISHED)
        self.competition.regions.add(west())
        CompetitionEntry.objects.create(competition=self.competition, team=self.team)
        self.report = SubmissionSlot.objects.create(competition=self.competition, name="Report")
        from competitions import services as competition_services

        with self.captureOnCommitCallbacks(execute=True):
            self.submission = competition_services.submit(self.competition, self.team, self.report, pdf(),
                                                          actor=self.team.captain.user, ai_used=False)
        services.store(self.team, self.resume_req, self.ana, pdf())
        mapping = RoleMapping.objects.create(group_name="graders-west", role="grader")
        mapping.regions.add(west())
        self.grader = staff_user("judge@wccomps.org", "graders-west")

    def test_grader_landing_page_does_not_grant_access_to_teams_or_admin(self):
        self.client.force_login(self.grader)
        self.assertRedirects(self.client.get(reverse("staff:home")), reverse("competitions:grading"))
        listing = self.client.get(reverse("competitions:grading"))
        self.assertContains(listing, "Western Regional")
        self.assertEqual(self.client.get(reverse("documents:download", args=[Document.objects.get().pk])).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertNotEqual(self.client.get(reverse("admin:index")).status_code, 200)

    def test_listed_graders_replace_the_region_rule(self):
        other = staff_user("judge2@wccomps.org", "graders-west")
        self.competition.graders.add(other)
        self.client.force_login(self.grader)
        self.assertEqual(self.client.get(reverse("competitions:grading_detail", args=[self.competition.pk])).status_code, 403)
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("competitions:grading_detail", args=[self.competition.pk])).status_code, 200)

    def test_no_grading_for_drafts(self):
        self.competition.status = Competition.Status.DRAFT
        self.competition.save()
        self.client.force_login(self.grader)
        self.assertEqual(self.client.get(reverse("competitions:download", args=[self.submission.pk])).status_code, 403)


class BlankFormFileTests(DocumentCase):
    def test_shared_blank_form_stays_until_its_last_request_goes(self):
        import os

        self.resume_req.template.save("form.pdf", pdf(), save=True)
        copy = ask(schedule=set_schedule(self.season, Region.objects.get(
            code="nationals")), doc_type=self.resume, template=self.resume_req.template.name)
        path = self.resume_req.template.path
        with self.captureOnCommitCallbacks(execute=True):
            self.resume_req.delete()
        self.assertTrue(os.path.exists(path))
        with self.captureOnCommitCallbacks(execute=True):  # files go once the deletion commits
            copy.delete()
        self.assertFalse(os.path.exists(path))
        DocumentRequirement.objects.filter(doc_type=self.resume).delete()
        self.resume.delete()  # a type with no requests left can go


class TeamPageDocumentsCardTests(DocumentCase):
    def test_team_page_shows_whats_missing(self):
        self.upload(self.resume, self.ana)
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        page = self.client.get(reverse("admin:teams_team_change", args=[self.team.pk]))
        self.assertContains(page, "missing or rejected")
        self.assertContains(page, "waiting for review")
        self.assertContains(page, reverse("admin:documents_document_change", args=[Document.objects.get().pk]))


class EveryRegionDocumentTests(DocumentCase):
    """Document types for every region are requested in every region; a region's own only where it asks."""

    def schedules(self):
        return RegionSchedule.objects.filter(season=self.season)

    def test_every_region_type_is_requested_in_every_schedule(self):
        with self.captureOnCommitCallbacks(execute=True):
            waiver = DocumentType.objects.create(name="Waiver")
        self.assertEqual(DocumentRequirement.objects.filter(doc_type=waiver).count(), self.schedules().count())
        with self.captureOnCommitCallbacks(execute=True):  # as the admin saves: the type, its regions, commit
            west_form = DocumentType.objects.create(name="West travel form")
            west_form.regions.set([west()])
        self.assertFalse(DocumentRequirement.objects.filter(doc_type=west_form).exists())
        with self.captureOnCommitCallbacks(execute=True):  # made for every region later
            west_form.regions.clear()
        self.assertEqual(DocumentRequirement.objects.filter(doc_type=west_form).count(), self.schedules().count())
        west_form.regions.set([west()])
        later = Season.objects.create(name="Later season", code="S99")  # creates its regions' schedules
        schedule = RegionSchedule.objects.get(season=later, region=west())
        self.assertEqual(set(schedule.document_requirements.values_list("doc_type__name", flat=True)),
                         {"Resume", "Media release", "Waiver"})
        past = Season.objects.create(name="Past season", code="S20")
        with self.captureOnCommitCallbacks(execute=True):
            DocumentType.objects.create(name="New this season")  # not added to a past season's schedules
        self.assertFalse(DocumentRequirement.objects.filter(
            schedule__season=past, doc_type__name="New this season").exists())

    def test_a_region_asks_only_for_every_region_types_or_its_own(self):
        other = Region.objects.exclude(code__in=["western", "nationals"]).first()
        theirs = DocumentType.objects.create(name="Their form")
        theirs.regions.set([other])
        with self.assertRaises(ValidationError):
            DocumentRequirement(schedule=self.west_schedule, doc_type=theirs).full_clean()
        ours = DocumentType.objects.create(name="Our form")
        ours.regions.set([west(), other])  # shared by both
        DocumentRequirement(schedule=self.west_schedule, doc_type=ours).full_clean()

    def test_schedule_page_cant_remove_every_region_requests(self):
        from django.contrib import admin as django_admin
        from django.test import RequestFactory

        from .admin import DocumentRequirementInline

        ours = DocumentType.objects.create(name="Our form")
        ours.regions.set([west()])
        own_req = ask(schedule=self.west_schedule, doc_type=ours)
        request = RequestFactory().post("/")
        request.user = staff_user("admin@wccomps.org", "circus-admins")
        FormSet = DocumentRequirementInline(RegionSchedule, django_admin.site).get_formset(request, self.west_schedule)
        rows = list(self.west_schedule.document_requirements.order_by("pk"))

        def data(delete):
            fields = {"document_requirements-TOTAL_FORMS": str(len(rows)),
                      "document_requirements-INITIAL_FORMS": str(len(rows))}
            for i, row in enumerate(rows):
                fields.update({f"document_requirements-{i}-id": row.pk,
                               f"document_requirements-{i}-schedule": self.west_schedule.pk,
                               f"document_requirements-{i}-doc_type": row.doc_type_id,
                               f"document_requirements-{i}-required": "on",
                               f"document_requirements-{i}-due_by_registration": "on"})
                if row.pk == delete.pk:
                    fields[f"document_requirements-{i}-DELETE"] = "on"
            return fields

        formset = FormSet(data(self.resume_req), instance=self.west_schedule, prefix="document_requirements")
        self.assertFalse(formset.is_valid())
        self.assertIn("asked for in every region", str(formset.non_form_errors()))
        formset = FormSet(data(own_req), instance=self.west_schedule, prefix="document_requirements")
        self.assertTrue(formset.is_valid(), formset.errors)
        choices = set(formset.forms[0].fields["doc_type"].queryset.values_list("name", flat=True))
        self.assertIn("Our form", choices)

    def test_season_wide_blank_form_unless_the_region_has_its_own(self):
        self.release.template.save("release.pdf", pdf(), save=True)
        page = self.client.get(self.url)
        url = reverse("documents:template", args=[self.release_req.pk])
        self.assertContains(page, "Download the blank form (PDF)")
        self.assertContains(page, url)
        self.assertIn("Media release (blank).pdf", self.client.get(url)["Content-Disposition"])
        self.release_req.template.save("west.pdf", pdf(), save=True)
        self.assertContains(self.client.get(self.url), "Download Western's blank form (PDF)")
        self.assertIn("Western - Media release (blank).pdf", self.client.get(url)["Content-Disposition"])

    def test_regions_cant_change_out_from_under_a_schedule_that_asks(self):
        from .admin import DocumentTypeForm

        other = Region.objects.exclude(code__in=["western", "nationals"]).first()
        ours = DocumentType.objects.create(name="Our form")
        ours.regions.set([west()])
        ask(schedule=self.west_schedule, doc_type=ours)
        data = {"name": "Our form", "instructions": "", "applies_to": ours.applies_to, "max_size_mb": 10,
                "order": 0, "active": "on"}
        form = DocumentTypeForm({**data, "regions": [other.pk]}, instance=ours)
        self.assertFalse(form.is_valid())
        self.assertIn("Western still ask", str(form.errors["regions"]))
        self.assertTrue(DocumentTypeForm({**data, "regions": [west().pk, other.pk]}, instance=ours).is_valid())


class NarrowAndDeleteTypeTests(DocumentCase):
    """A type for every region was requested automatically, so it can be narrowed or deleted."""

    def setUp(self):
        super().setUp()
        with self.captureOnCommitCallbacks(execute=True):
            self.waiver = DocumentType.objects.create(name="Waiver")
        self.other, self.third = [s.region for s in RegionSchedule.objects.filter(season=self.season)
                                  .exclude(region=west()).select_related("region")[:2]]
        self.admin = staff_user("admin@wccomps.org", "circus-admins")

    def request_in(self, region, season=None):
        return DocumentRequirement.objects.filter(
            doc_type=self.waiver, schedule__region=region, schedule__season=season or self.season).first()

    def uploaded_to(self, requirement):
        return Document.objects.create(
            team=self.team, member=self.ana, doc_type=self.waiver, requirement=requirement, file=pdf(),
            original_name="waiver.pdf", size=len(PDF), sha256="0" * 64, uploaded_via=Document.Via.TEAM)

    def test_narrowing_an_every_region_type_takes_back_its_requests(self):
        past = Season.objects.create(name="Past season", code="S20")  # its schedules ask for it too
        self.assertIsNotNone(self.request_in(self.other, past))
        self.uploaded_to(self.request_in(self.third))
        self.client.force_login(self.admin)
        response = self.client.post(reverse("admin:documents_documenttype_change", args=[self.waiver.pk]), {
            "name": "Waiver", "regions": [west().pk], "instructions": "", "applies_to": "person",
            "include_alternates": "on", "max_size_mb": 10, "active": "on", "order": 0,
        }, follow=True)
        self.assertEqual(self.waiver.region_ids, {west().pk})
        self.assertIsNotNone(self.request_in(west()))
        self.assertIsNone(self.request_in(self.other))
        self.assertIsNotNone(self.request_in(self.third))  # a team there has uploaded one
        self.assertIsNotNone(self.request_in(self.other, past))  # past seasons keep theirs
        self.assertContains(response, f"{self.third.name} still ask for it")

    def test_a_region_chose_to_ask_for_a_regional_type(self):
        from .admin import DocumentTypeForm

        self.waiver.regions.set([west(), self.other])
        data = {"name": "Waiver", "instructions": "", "applies_to": "person", "max_size_mb": 10, "order": 0,
                "active": "on"}
        form = DocumentTypeForm({**data, "regions": [west().pk]}, instance=self.waiver)
        self.assertFalse(form.is_valid())  # other's request isn't automatic any more
        self.assertIn("still ask for it", str(form.errors["regions"]))
        self.assertIn(self.other.name, str(form.errors["regions"]))

    def test_deleting_a_type_nobody_uploaded_removes_its_requests(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("admin:documents_documenttype_delete", args=[self.waiver.pk]), {"post": "yes"})
        self.assertFalse(DocumentType.objects.filter(pk=self.waiver.pk).exists())
        self.assertFalse(DocumentRequirement.objects.filter(doc_type_id=self.waiver.pk).exists())

    def test_a_type_with_uploads_cant_be_deleted(self):
        self.uploaded_to(self.request_in(west()))
        self.client.force_login(self.admin)
        page = self.client.get(reverse("admin:documents_documenttype_delete", args=[self.waiver.pk]))
        self.assertContains(page, "protected")
        self.client.post(reverse("admin:documents_documenttype_delete", args=[self.waiver.pk]), {"post": "yes"})
        self.assertTrue(DocumentType.objects.filter(pk=self.waiver.pk).exists())
