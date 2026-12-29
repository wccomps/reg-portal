import io
import os
import re
import zipfile
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import localize

from accounts.models import RoleMapping
from core.models import AuditEvent, EventCategory, Region, Season, TeamState
from documents import services as document_services
from documents.tests import PrivateMediaMixin
from teams import services as team_services
from teams.tests import registration, staff_user, west_organizer
from teams.views import load_team

from . import services
from .models import Competition, CompetitionEntry, Submission, SubmissionSlot
from .views import SubmissionForm

PDF = b"%PDF-1.7\n%test\n"


def pdf(name="report.pdf", content=PDF):
    return SimpleUploadedFile(name, content, content_type="application/pdf")


def pptx(name="slides.pptx", folder="ppt/"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(f"{folder}presentation.xml", "<p/>")
    return SimpleUploadedFile(name, buffer.getvalue())


class CompetitionTestCase(PrivateMediaMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.season = Season.current()
        self.west = Region.objects.get(code="western")
        self.east = Region.objects.get(code="eastern")
        self.team = team_services.register_team(self.season, registration())
        self.team.state = TeamState.objects.get(slug="registered")
        self.team.save()
        self.captain = self.team.captain.user
        self.competition = Competition.objects.create(
            name="Western Regional", season=self.season, status=Competition.Status.PUBLISHED,
            deadline=timezone.now() + timedelta(days=1),
        )
        self.competition.regions.add(self.west)
        CompetitionEntry.objects.create(competition=self.competition, team=self.team)
        services.add_default_slots(self.competition)
        self.report = self.competition.slots.get(name="Report")
        self.slides = self.competition.slots.get(name="Presentation")

    def submit(self, slot=None, upload=None, actor=None, **kwargs):
        kwargs.setdefault("ai_used", False)
        with self.captureOnCommitCallbacks(execute=True):
            return services.submit(self.competition, self.team, slot or self.report, upload or pdf(),
                                   actor=actor or self.captain, **kwargs)


class EligibilityTests(CompetitionTestCase):
    def test_entered_teams_in_a_state_that_takes_part(self):
        self.assertQuerySetEqual(services.competitions_for_team(self.team), [self.competition])
        self.team.state = TeamState.objects.get(slug="pending")
        self.team.save()
        self.assertQuerySetEqual(services.competitions_for_team(self.team), [])
        self.team.state = TeamState.objects.get(slug="playing")
        self.team.save()
        self.assertQuerySetEqual(services.competitions_for_team(self.team), [self.competition])
        other = team_services.register_team(self.season, registration(
            school_name="Second College", captain_email="cap2@example.edu", coach_email="coach2@example.edu"))
        other.state = TeamState.objects.get(slug="registered")
        other.save()
        self.assertQuerySetEqual(services.competitions_for_team(other), [])  # same region, not entered
        self.assertQuerySetEqual(services.teams_to_enter(self.competition), [other])
        self.competition.eligible_states.add(TeamState.objects.get(slug="pending"))
        self.assertQuerySetEqual(services.competitions_for_team(self.team), [])

    def test_summary_counts_only_current_uploads_to_active_slots(self):
        self.submit()
        self.submit(upload=pdf("new-report.pdf"))
        self.submit(self.slides, pptx())
        self.slides.retired = True
        self.slides.save(update_fields=["retired"])
        other = Competition.objects.create(
            name="Practice", season=self.season, status=Competition.Status.PUBLISHED,
        )
        CompetitionEntry.objects.create(competition=other, team=self.team)
        # The parent was created later, so tree order differs from primary-key order.
        self.competition.parent = other
        self.competition.save()

        team = load_team(self.team.team_id)
        with self.assertNumQueries(1):
            counts = [(c, c.uploaded, c.total) for c in services.competition_summaries(team)]
        self.assertEqual(counts, [(other, 0, 0), (self.competition, 1, 4)])

    def test_submission_items_load_active_slots_in_bulk_across_competitions_with_history(self):
        other = Competition.objects.create(name="Practice", season=self.season, status=Competition.Status.PUBLISHED)
        CompetitionEntry.objects.create(competition=other, team=self.team)
        other_report = other.slots.create(name="Zulu report", order=1)
        other_optional = other.slots.create(name="Alpha appendix", order=2, required=False)
        for name in ("first.pdf", "second.pdf", "third.pdf"):
            self.submit(upload=pdf(name))
            services.submit(other, self.team, other_report, pdf(name), actor=self.captain, ai_used=False)
        self.submit(self.slides, pptx())
        SubmissionSlot.objects.filter(pk=self.slides.pk).update(retired=True)

        team = load_team(self.team.team_id)
        with self.assertNumQueries(2):
            items = document_services.submission_items(team)
        self.assertEqual(
            [(item.group, item.name, item.status) for item in items],
            [(self.competition, "Report", "done"), (self.competition, "MSA", "missing"),
             (self.competition, "SOW", "missing"), (self.competition, "Final invoice", "missing"),
             (other, "Zulu report", "done"), (other, "Alpha appendix", "optional")],
        )
        slot_ids = {self.report.pk, self.slides.pk, other_report.pk, other_optional.pk}
        # Two: the slots, and Practice's deadline (blank, so the team's region close).
        with self.assertNumQueries(2):
            selected = document_services.submission_items(team, iter([other, self.competition]), slot_ids)
        self.assertEqual([item.key for item in selected],
                         [f"slot:{other_report.pk}", f"slot:{other_optional.pk}", f"slot:{self.report.pk}"])

    def test_viewer_gets_summary_without_restricted_links(self):
        self.client.force_login(staff_user("viewer@example.test", "circus-viewers"))
        response = self.client.get(reverse("competitions:team_list", args=[self.team.team_id]))
        self.assertContains(response, self.competition.name)
        self.assertContains(response, reverse("admin:teams_team_change", args=[self.team.pk]))
        detail = reverse("competitions:team_detail", args=[self.team.team_id, self.competition.pk])
        self.assertNotContains(response, detail)
        self.assertEqual(self.client.get(detail).status_code, 403)

    def test_drafts_are_hidden_from_teams(self):
        self.competition.status = Competition.Status.DRAFT
        self.competition.save()
        self.assertQuerySetEqual(services.competitions_for_team(self.team), [])
        self.client.force_login(self.captain)
        url = reverse("competitions:team_detail", args=[self.team.team_id, self.competition.pk])
        self.assertEqual(self.client.get(url).status_code, 403)


class SubmitTests(CompetitionTestCase):
    def test_upload_rechecks_team_entry_and_slot_after_hashing(self):
        organizer = west_organizer()
        for queryset, actor, error, message in (
            (type(self.team).objects.filter(pk=self.team.pk), organizer, services.TeamDeleted,
             "team no longer exists"),
            (self.competition.entries.filter(team=self.team), organizer, PermissionDenied,
             "Your team isn't taking part in this competition."),
            (self.competition.slots.filter(pk=self.report.pk), self.captain, ValidationError,
             "The organizers have removed that upload slot."),
        ):
            with self.subTest(change=queryset.model.__name__), transaction.atomic():
                upload = pdf()
                chunks = upload.chunks

                def delete_then_read():
                    queryset.delete()
                    yield from chunks()

                # submit() refreshes its model arguments in place.
                with patch.object(upload, "chunks", delete_then_read), self.assertRaisesMessage(error, message):
                    services.submit(self.competition, load_team(self.team.team_id), self.report, upload,
                                    actor=actor, ai_used=False)
                self.assertFalse(Submission.objects.exists())
                self.assertFalse(os.listdir(self.media))
                transaction.set_rollback(True)

    def test_content_is_checked_not_just_the_name(self):
        with self.assertRaisesRegex(ValidationError, "real PDF"):
            self.submit(upload=pdf(content=b"not a pdf"))
        with self.assertRaisesRegex(ValidationError, "PDF or PowerPoint"):
            self.submit(self.slides, pdf("slides.docx"))
        with self.assertRaisesRegex(ValidationError, "real PowerPoint"):
            self.submit(self.slides, pptx(folder="word/"))
        self.assertTrue(self.submit(self.slides, pptx()).is_current)
        self.report.max_size_mb = 0
        self.report.save()
        with self.assertRaisesRegex(ValidationError, "too large"):
            self.submit()

    def test_ai_disclosure(self):
        with self.assertRaisesRegex(ValidationError, "AI tools"):
            self.submit(ai_used=None)
        with self.assertRaisesRegex(ValidationError, "Describe"):
            self.submit(ai_used=True, ai_description=" ")
        upload = self.submit(ai_used=True, ai_description="Grammar check")
        self.assertEqual(upload.ai_description, "Grammar check")

    def test_deadline_policies(self):
        self.competition.deadline = timezone.now() - timedelta(minutes=1)
        self.competition.save()
        with self.assertRaises(PermissionDenied):
            self.submit()
        self.competition.late_policy = Competition.LatePolicy.FLAG
        self.competition.save()
        self.assertTrue(self.submit().is_late)
        # Staff can always upload for a team, e.g. a file the team emailed by mistake.
        self.competition.late_policy = Competition.LatePolicy.BLOCK
        self.competition.save()
        staff = self.submit(actor=west_organizer(), ai_used=None)
        self.assertEqual(staff.uploaded_via, Submission.Via.STAFF)
        self.assertTrue(staff.is_late)

    def test_blank_deadline_is_the_regions_registration_close(self):
        from core.models import RegionSchedule

        schedule = RegionSchedule.objects.get(season=self.season, region=self.team.region)
        closes = timezone.now() + timedelta(days=3)
        RegionSchedule.objects.filter(pk=schedule.pk).update(registration_closes=closes)
        self.competition.deadline = None
        self.competition.save()
        self.assertEqual(self.competition.deadline_for(self.team), closes)
        self.client.force_login(self.captain)
        due = localize(timezone.localtime(closes).date().strftime("%b %-d"))
        for page in (reverse("competitions:team_list", args=[self.team.team_id]),
                     reverse("competitions:team_detail", args=[self.team.team_id, self.competition.pk]),
                     reverse("teams:dashboard")):
            self.assertContains(self.client.get(page), due, msg_prefix=page)
        self.assertFalse(self.submit().is_late)

        RegionSchedule.objects.filter(pk=schedule.pk).update(registration_closes=timezone.now() - timedelta(hours=1))
        with self.assertRaisesRegex(PermissionDenied, "deadline has passed"):
            self.submit()
        self.competition.deadline = timezone.now() + timedelta(days=1)  # its own deadline wins
        self.competition.save()
        self.assertFalse(self.submit().is_late)

    def test_not_open_yet_and_archived(self):
        self.competition.submissions_open_at = timezone.now() + timedelta(hours=1)
        self.competition.save()
        with self.assertRaisesRegex(PermissionDenied, "haven't opened"):
            self.submit()
        self.competition.submissions_open_at = None
        self.competition.status = Competition.Status.ARCHIVED
        self.competition.save()
        with self.assertRaises(PermissionDenied):
            self.submit()

    def test_slot_must_belong_to_the_competition(self):
        other = Competition.objects.create(name="Other", season=self.season, status=Competition.Status.PUBLISHED)
        services.add_default_slots(other)
        with self.assertRaises(ValidationError):
            self.submit(other.slots.first())


class PageTests(CompetitionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.captain)
        self.url = reverse("competitions:team_detail", args=[self.team.team_id, self.competition.pk])

    def post_upload(self, file=None, *, follow=False, **answers):
        data = {"slot": self.report.pk, "file": file if file is not None else pdf(), "ai_used": "no", "confirm": "on"}
        return self.client.post(self.url, {**data, **answers}, follow=follow)

    def change_during_validation(self, change):
        validate = services.validate_upload

        def validate_after_change(upload, slot):
            change()
            return validate(upload, slot)

        return patch.object(services, "validate_upload", validate_after_change)

    def test_no_upload_wording_once_every_slot_is_gone(self):
        self.competition.instructions = "Submit your report as one PDF."
        self.competition.save()
        dashboard = reverse("teams:dashboard")
        self.assertContains(self.client.get(dashboard), " · due ")
        self.competition.slots.update(retired=True)
        page = self.client.get(self.url)
        self.assertContains(page, "nothing to upload for this competition")
        self.assertNotContains(page, "Submit your report")
        self.assertNotContains(page, "Only the latest upload")
        self.assertNotContains(page, "Submission deadline")
        listing = self.client.get(reverse("competitions:team_list", args=[self.team.team_id]))
        self.assertContains(listing, "nothing to upload for this competition")
        self.assertContains(listing, "your team isn")
        self.assertContains(listing, f"Payment: {self.team.get_payment_status_display()}")
        page = self.client.get(dashboard)
        self.assertContains(page, "No files to upload")
        self.assertNotContains(page, " · due ")

    def test_team_uploads_through_the_page(self):
        self.assertContains(self.client.get(reverse("teams:dashboard")), "Western Regional")
        self.assertContains(self.client.get(self.url), "Upload Report")
        response = self.client.post(self.url, {"slot": self.report.pk, "file": pdf(), "ai_used": "no"})
        self.assertContains(response, "Tick the box")
        self.assertFalse(Submission.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            response = self.post_upload(follow=True)
        self.assertContains(response, "Uploaded Report: report.pdf. This was the current submission when saved.")
        self.assertContains(response, "Required files still missing:")
        self.assertEqual([slot.name for slot in response.context["missing"]], ["MSA", "SOW", "Final invoice"])
        submission = Submission.objects.get(team=self.team)
        download = self.client.get(reverse("competitions:download", args=[submission.pk]))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download["Content-Type"], "application/pdf")
        self.assertIn("attachment", download["Content-Disposition"])

    def test_receipt_and_notice_describe_status_when_saved_even_after_replacement(self):
        with self.captureOnCommitCallbacks(execute=True):
            upload_response = self.post_upload(pdf("first.pdf"))
            first = Submission.objects.get()
            replacement = services.submit(
                self.competition, self.team, self.report, pdf("replacement.pdf"),
                actor=self.captain, ai_used=False, now=first.uploaded_at + timedelta(seconds=1),
            )

        self.assertRedirects(upload_response, self.url, fetch_redirect_response=False)
        response = self.client.get(upload_response.url)
        self.assertContains(response, "Uploaded Report: first.pdf. This was the current submission when saved.")
        self.assertEqual(next(s.current for s in response.context["statuses"] if s.slot == self.report), replacement)
        self.assertQuerySetEqual(Submission.objects.filter(team=self.team, is_current=False), [first])
        self.assertTrue(self.team.events.filter(kind="submission.uploaded").exists())
        first_receipt, latest_receipt = mail.outbox[-2:]
        self.assertIn("Report received for Western Regional", latest_receipt.subject)
        self.assertIn(replacement.sha256, latest_receipt.body)
        for text in ("File: first.pdf", "This was the current submission when saved.",
                     "View the latest submissions:\n", self.url):
            self.assertIn(text, first_receipt.body)

    def test_out_of_order_upload_preserves_newest_and_reports_which_file_counts(self):
        admitted_at = timezone.now()
        self.competition.deadline = admitted_at - timedelta(minutes=1)
        self.competition.late_policy = Competition.LatePolicy.PENALTY
        self.competition.late_penalty = "10% of the report score per hour"
        self.competition.save()
        newest = self.submit(now=admitted_at + timedelta(seconds=1), upload=pdf("final.pdf"))
        with patch("django.utils.timezone.now", return_value=admitted_at), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.post_upload(pdf("draft.pdf"), follow=True)
        self.assertContains(
            response, "Uploaded Report: draft.pdf. This upload was saved in history only. "
                      "A newer upload was already current. This upload arrived after the deadline and is marked late. "
                      "10% of the report score per hour",
        )
        older = Submission.objects.get(original_name="draft.pdf")
        self.assertFalse(older.is_current)
        self.assertEqual(Submission.objects.get(is_current=True), newest)
        receipt = mail.outbox[-1].body
        self.assertIn("File: draft.pdf", receipt)
        self.assertIn("This upload was saved in history only. A newer upload was already current.", receipt)
        self.assertIn("marked late", receipt)
        self.assertIn(self.competition.late_penalty, receipt)

        tied = self.submit(now=newest.uploaded_at, upload=pdf("corrected.pdf"))
        self.assertEqual(Submission.objects.get(is_current=True), tied)
        self.assertEqual(list(Submission.objects.all()), [tied, newest, older])
        self.assertIn("This was the current submission when saved.", mail.outbox[-1].body)

    def test_failed_file_keeps_answers_only_on_the_selected_row(self):
        response = self.post_upload(
            pdf("fake.pdf", b"not a pdf"), ai_used="yes", ai_description="Checked <grammar> only.",
        )
        self.assertContains(response, "Upload not saved: Report.")
        self.assertContains(response, "real PDF file")
        self.assertContains(response, "select your file again")
        html = response.content.decode()
        error_id = f'submission-{self.report.pk}-file-error'
        forms = re.findall(r"<form\b.*?</form>", html, re.S)
        [failed] = [form for form in forms if f'id="{error_id}"' in form]
        for form in forms:
            selected = form == failed
            checked = re.findall(r"<input\b[^>]*\bchecked\b[^>]*>", form)
            self.assertEqual(any('name="ai_used"' in tag and 'value="yes"' in tag for tag in checked), selected)
            self.assertEqual(any('name="confirm"' in tag for tag in checked), selected)
            self.assertEqual("Checked &lt;grammar&gt; only." in form, selected)
        self.assertNotContains(response, "fake.pdf")
        self.assertFalse(Submission.objects.exists())

    def test_ai_and_confirmation_errors_render_without_javascript(self):
        response = self.client.post(self.url, {"slot": self.report.pk, "ai_used": "yes", "ai_description": "  "})
        self.assertContains(response, "Choose a file to upload.")
        self.assertContains(response, "Describe how you used AI tools.")
        self.assertContains(response, "Tick the box to confirm the upload follows the rules.")
        self.assertContains(response, f'aria-describedby="submission-{self.report.pk}-ai-error"')
        self.assertContains(response, f'aria-describedby="submission-{self.report.pk}-confirm-error"')
        self.assertFalse(Submission.objects.exists())

    def test_unavailable_slot_does_not_echo_the_slot_or_its_answers(self):
        other = Competition.objects.create(name="Other", season=self.season)
        foreign = other.slots.create(name="Hidden task")
        retired = self.competition.slots.create(name="Removed task", retired=True)
        for slot_id in (foreign.pk, retired.pk, -1):
            with self.subTest(slot_id=slot_id):
                response = self.post_upload(slot=slot_id, ai_used="yes", ai_description="A private answer")
                self.assertContains(response, "Choose a submission item on this page")
                for hidden in (services.SLOT_REMOVED_MESSAGE, foreign.name, retired.name,
                               "A private answer"):
                    self.assertNotContains(response, hidden)
                self.assertNotRegex(response.content.decode(), r'<input\b(?=[^>]*name="confirm")[^>]*\bchecked\b')
        self.assertFalse(Submission.objects.exists())

    def test_slot_removed_during_upload_explains_why_the_target_disappeared(self):
        selected = self.competition.slots.filter(pk=self.report.pk)
        for deleted in (False, True):
            with self.subTest(deleted=deleted), transaction.atomic():
                if deleted:
                    self.competition.slots.exclude(pk=self.report.pk).update(retired=True)
                change = selected.delete if deleted else lambda: selected.update(retired=True)
                with self.change_during_validation(change):
                    response = self.post_upload(pdf(content=PDF if deleted else b"not a pdf"),
                                                ai_used="yes", ai_description="Private answer")
                self.assertContains(response, services.SLOT_REMOVED_MESSAGE)
                for hidden in ("select your file again", f'id="submission-{self.report.pk}"', "Private answer"):
                    self.assertNotContains(response, hidden)
                remaining = ("nothing to upload for this competition" if deleted else
                             f'id="submission-{self.slides.pk}"')
                self.assertContains(response, remaining)
                self.assertFalse(Submission.objects.exists())
                transaction.set_rollback(True)

    def test_retry_explains_why_ai_fields_disappeared(self):
        competition = Competition.objects.filter(pk=self.competition.pk)
        with self.change_during_validation(lambda: competition.update(require_ai_disclosure=False)):
            response = self.post_upload(pdf(content=b"not a pdf"), ai_used="yes", ai_description="Private answer")
        self.assertContains(response, "AI disclosure is no longer required for this upload.")
        self.assertContains(response, "select your file again")
        for hidden in ('name="ai_used"', 'name="ai_description"', "Private answer"):
            self.assertNotContains(response, hidden)

    def test_upload_redirects_instead_of_retrying_when_access_changes(self):
        team = type(self.team).objects.filter(pk=self.team.pk)
        members = self.team.members.filter(user=self.captain)
        pending = TeamState.objects.get(slug="pending")
        competition = Competition.objects.filter(pk=self.competition.pk)
        home = reverse("home")
        team_list = reverse("competitions:team_list", args=[self.team.team_id])
        not_entered = "Your team isn&#x27;t taking part in this competition."
        # Valid files exercise the save-time checks. Invalid files exercise the retry checks.
        for change, valid_file, destination, reason in (
            (team.delete, True, home, "This team no longer exists."),
            (lambda: team.update(state=pending), True, team_list, not_entered),
            (lambda: members.update(user=None), True, home, "Only the captain and coaches can submit."),
            (lambda: competition.update(status=Competition.Status.ARCHIVED), False, team_list, "Submissions are closed."),
            (lambda: competition.update(deadline=timezone.now() - timedelta(minutes=1)),
             False, team_list, "The deadline has passed."),
            (competition.delete, False, team_list, "This competition is no longer available to your team."),
            (self.competition.entries.filter(team=self.team).delete, False, team_list, not_entered),
        ):
            with (
                self.subTest(reason=reason, valid_file=valid_file),
                transaction.atomic(),
                self.change_during_validation(change),
            ):
                response = self.post_upload(pdf(content=PDF if valid_file else b"not a pdf"), follow=True)
                self.assertEqual(response.redirect_chain[0], (destination, 302))
                self.assertContains(response, reason if valid_file else f"Upload not saved. {reason}")
                self.assertNotContains(response, "select your file again")
                self.assertFalse(Submission.objects.exists())
                self.assertFalse(os.listdir(self.media))
                transaction.set_rollback(True)

    def test_upload_crossing_deadline_uses_admission_time(self):
        received_at = timezone.now()
        self.competition.deadline = received_at + timedelta(minutes=1)
        self.competition.save(update_fields=["deadline"])
        now = received_at
        is_valid = SubmissionForm.is_valid

        def validate_form(form):
            nonlocal now
            result = is_valid(form)
            now = self.competition.deadline
            return result

        with patch("django.utils.timezone.now", side_effect=lambda: now), \
                patch.object(SubmissionForm, "is_valid", validate_form), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.post_upload()
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        submission = Submission.objects.get(team=self.team)
        self.assertEqual(submission.uploaded_at, received_at)
        self.assertFalse(submission.is_late)
        self.assertIn(f"Received: {localize(timezone.localtime(received_at))}", mail.outbox[-1].body)
        self.assertNotIn("marked late", mail.outbox[-1].body)

    def test_downloads_are_limited_to_the_team_and_its_region(self):
        submission = self.submit()
        url = reverse("competitions:download", args=[submission.pk])
        mapping = RoleMapping.objects.create(group_name="org-east", role="organizer")
        mapping.regions.add(self.east)
        for user, status in (
            (staff_user("east@wccomps.org", "org-east"), 403),
            (staff_user("view@wccomps.org", "circus-viewers"), 403),
            (west_organizer(), 200),
            (staff_user("admin@wccomps.org", "circus-admins"), 200),
        ):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, status, user.email)


class GradingTests(CompetitionTestCase):
    def test_grader_sees_team_id_and_latest_active_uploads_only(self):
        old = self.submit(upload=pdf("earlier.pdf"))
        current = self.submit(upload=pdf("present.pdf"))
        retired = self.submit(self.slides, pptx())
        self.slides.retired = True
        self.slides.save(update_fields=["retired"])
        mapping = RoleMapping.objects.create(group_name="west-grader", role="grader")
        mapping.regions.add(self.west)
        self.client.force_login(staff_user("grader@example.test", "west-grader"))

        page = self.client.get(reverse("competitions:grading_detail", args=[self.competition.pk]))
        self.assertContains(page, self.team.team_id)
        self.assertNotContains(page, self.team.school_name)
        self.assertNotContains(page, "Presentation")
        url = reverse("competitions:download", args=[current.pk])
        self.assertContains(page, url)
        download = self.client.get(url)
        self.assertEqual(download.status_code, 200)
        self.assertIn(f"{self.team.team_id} - Report.pdf", download["Content-Disposition"])
        self.assertNotIn(current.original_name, download["Content-Disposition"])
        self.assertNotIn(self.competition.name, download["Content-Disposition"])
        for upload in (old, retired):
            url = reverse("competitions:download", args=[upload.pk])
            self.assertNotContains(page, url)
            self.assertEqual(self.client.get(url).status_code, 403)


class AdminTests(CompetitionTestCase):
    def test_new_competition_gets_default_slots_and_organizer_region(self):
        self.client.force_login(west_organizer())
        response = self.client.post(reverse("admin:competitions_competition_add"), {
            "name": "West practice", "season": self.season.pk, "status": "draft",
            "category": EventCategory.objects.get(name="Practice").pk,
            "late_policy": "block", "require_ai_disclosure": "on",
            "slots-TOTAL_FORMS": 0, "slots-INITIAL_FORMS": 0,
            "entries-TOTAL_FORMS": 0, "entries-INITIAL_FORMS": 0,
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        created = Competition.objects.get(name="West practice")
        self.assertEqual(list(created.regions.all()), [self.west])
        self.assertEqual(created.slots.count(), 5)

    def test_organizers_only_see_their_regions(self):
        east = Competition.objects.create(name="Eastern Regional", season=self.season)
        east.regions.add(self.east)
        self.client.force_login(west_organizer())
        listing = self.client.get(reverse("admin:competitions_competition_changelist"))
        self.assertContains(listing, "Western Regional")
        self.assertNotContains(listing, "Eastern Regional")
        change = self.client.get(reverse("admin:competitions_competition_change", args=[self.competition.pk]))
        self.assertContains(change, self.team.team_id)  # the overview lists eligible teams

    def test_only_empty_drafts_can_be_deleted_and_used_slots_stay(self):
        admin_user = staff_user("admin@wccomps.org", "circus-admins")
        self.client.force_login(admin_user)
        self.submit()
        delete = reverse("admin:competitions_competition_delete", args=[self.competition.pk])
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 403)
        draft = Competition.objects.create(name="Draft", season=self.season)
        self.client.post(reverse("admin:competitions_competition_delete", args=[draft.pk]), {"post": "yes"})
        self.assertFalse(Competition.objects.filter(pk=draft.pk).exists())

        form = SlotFormSetHelper(self.competition)
        form.mark_deleted(self.report)
        response = self.client.post(reverse("admin:competitions_competition_change", args=[self.competition.pk]),
                                    form.data, follow=True)
        self.assertContains(response, "already has uploads, so it")
        self.report.refresh_from_db()
        self.assertTrue(self.report.retired)  # kept, with its upload, but gone from the competition
        self.assertTrue(Submission.objects.filter(slot=self.report).exists())
        self.assertNotIn(self.report, [s.slot for s in services.slot_status(self.competition, self.team)])
        empty = SubmissionSlot.objects.create(competition=self.competition, name="Spare")
        form = SlotFormSetHelper(self.competition)
        form.mark_deleted(empty)
        self.client.post(reverse("admin:competitions_competition_change", args=[self.competition.pk]), form.data)
        self.assertFalse(SubmissionSlot.objects.filter(pk=empty.pk).exists())  # no uploads: really deleted

    def test_retention_purge_deletes_submissions(self):
        from core.privacy import purge_season

        upload = self.submit()
        path = upload.file.path
        self.season.is_current = False
        self.season.save(update_fields=["is_current"])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(purge_season(self.season, dry_run=False), (1, 0))
            self.assertFalse(Submission.objects.exists())
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(path))


class SlotFormSetHelper:
    """POST data for the competition change form with its current slots."""

    def __init__(self, competition):
        c = competition
        self.data = {
            "name": c.name, "season": c.season_id, "category": c.category_id or "", "status": c.status,
            "regions": [r.pk for r in c.regions.all()], "late_policy": c.late_policy,
            "deadline_0": "", "deadline_1": "", "require_ai_disclosure": "on",
        }
        entries = list(c.entries.all())
        self.data.update({"entries-TOTAL_FORMS": len(entries), "entries-INITIAL_FORMS": len(entries)})
        for i, e in enumerate(entries):
            self.data.update({f"entries-{i}-id": e.pk, f"entries-{i}-competition": c.pk, f"entries-{i}-team": e.team_id})
        slots = list(c.slots.filter(retired=False))
        self.slots = slots
        self.data.update({"slots-TOTAL_FORMS": len(slots), "slots-INITIAL_FORMS": len(slots)})
        for i, s in enumerate(slots):
            self.data.update({
                f"slots-{i}-id": s.pk, f"slots-{i}-competition": c.pk, f"slots-{i}-name": s.name,
                f"slots-{i}-instructions": s.instructions, f"slots-{i}-file_types": s.file_types,
                f"slots-{i}-max_size_mb": s.max_size_mb, f"slots-{i}-order": s.order,
                **({f"slots-{i}-required": "on"} if s.required else {}),
            })

    def mark_deleted(self, slot):
        self.data[f"slots-{self.slots.index(slot)}-DELETE"] = "on"


class DeleteTeamTests(CompetitionTestCase):
    def test_admin_deletes_a_team_with_submissions(self):
        submission = self.submit()
        path = submission.file.path
        label = str(self.team)
        admin_user = staff_user("admin@wccomps.org", "circus-admins")
        self.client.force_login(admin_user)
        url = reverse("admin:teams_team_delete", args=[self.team.pk])
        self.assertNotContains(self.client.get(url), "doesn't have permission")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"post": "yes"})
            self.assertFalse(Submission.objects.exists())
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(path))
        kept = AuditEvent.objects.filter(team_label=label)
        self.assertTrue(kept.filter(kind="submission.uploaded").exists())
        self.assertTrue(kept.filter(kind="team.deleted").exists())

    def test_rolled_back_deletion_keeps_submission_file(self):
        submission = self.submit()
        pk, path = submission.pk, submission.file.path
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                Submission.objects.filter(pk=pk).delete()
                self.assertFalse(Submission.objects.filter(pk=pk).exists())
                transaction.set_rollback(True)
        self.assertTrue(Submission.objects.filter(pk=pk).exists())
        self.assertTrue(os.path.exists(path))

class TreeCase(CompetitionTestCase):
    """National CCDC > Western Regional (the fixture) > a Western invitational."""

    def setUp(self):
        super().setUp()
        self.nationals_region = Region.objects.get(code="nationals")
        self.national = Competition.objects.create(name="National Test", season=self.season)
        self.national.regions.add(self.nationals_region)
        self.competition.parent = self.national
        self.competition.save()
        self.invitational = Competition.objects.create(name="West Invitational", season=self.season,
                                                       parent=self.competition)
        self.invitational.regions.add(self.west)


class TreeTests(TreeCase):
    def test_paths_follow_the_tree(self):
        self.invitational.refresh_from_db()
        self.assertEqual(self.invitational.depth, 2)
        self.assertEqual(list(self.national.descendants()), [self.competition, self.invitational])
        # Re-parenting moves everything under it.
        self.competition.parent = None
        self.competition.save()
        self.invitational.refresh_from_db()
        self.assertEqual(self.invitational.depth, 1)
        self.assertEqual(list(self.national.descendants()), [])

    def test_no_loops_and_same_season(self):
        self.national.parent = self.invitational
        with self.assertRaises(ValidationError):
            self.national.full_clean()

    def test_managing_a_competition_means_managing_everything_under_it(self):
        west = west_organizer()
        self.assertTrue(services.can_manage(west, self.competition))
        self.assertTrue(services.can_manage(west, self.invitational))
        self.assertFalse(services.can_manage(west, self.national))
        mapping = RoleMapping.objects.create(group_name="nationals-org", role="organizer")
        mapping.regions.add(self.nationals_region)
        national_org = staff_user("nat@wccomps.org", "nationals-org")
        self.assertTrue(all(services.can_manage(national_org, c)
                            for c in (self.national, self.competition, self.invitational)))
        self.assertLessEqual({self.national.pk, self.competition.pk, self.invitational.pk},
                             services.manageable_ids(national_org))
        self.assertNotIn(self.national.pk, services.manageable_ids(west))
        self.client.force_login(national_org)
        listing = self.client.get(reverse("admin:competitions_competition_changelist"))
        self.assertContains(listing, "West Invitational")
        # A Western organizer edits Western Regional but can't change what it's part of.
        self.client.force_login(west)
        change = self.client.get(reverse("admin:competitions_competition_change", args=[self.competition.pk]))
        self.assertEqual(change.status_code, 200)
        self.assertNotContains(change, 'name="parent"')
        listed = self.client.get(reverse("admin:competitions_competition_changelist")).context["cl"].result_list
        self.assertNotIn(self.national, list(listed))  # named as Part of, but not listed itself

    def test_entries_only_from_its_regions(self):
        entry = CompetitionEntry(competition=self.national, team=self.team)
        with self.assertRaises(ValidationError):
            entry.full_clean()

    def test_enter_teams_from_its_regions(self):
        self.client.force_login(west_organizer())
        url = reverse("admin:competitions_competition_enter", args=[self.invitational.pk])
        page = self.client.get(url)
        self.assertContains(page, self.team.team_id)
        self.client.post(url, {"teams": [self.team.pk]})
        self.assertTrue(CompetitionEntry.objects.filter(competition=self.invitational, team=self.team).exists())
        self.assertTrue(AuditEvent.objects.filter(team=self.team, kind="competition.entered").exists())

    def test_advance_within_the_region(self):
        services.enter_teams(self.invitational, [self.team], actor=None)
        CompetitionEntry.objects.filter(competition=self.competition).delete()
        self.client.force_login(west_organizer())
        url = reverse("admin:competitions_competition_advance", args=[self.invitational.pk])
        self.client.post(url, {"teams": [self.team.pk]})
        entry = CompetitionEntry.objects.get(competition=self.competition, team=self.team)
        self.assertEqual(entry.advanced_from, self.invitational)
        self.team.refresh_from_db()
        self.assertEqual(self.team.region, self.west)

    def test_advancing_to_nationals_moves_the_team(self):
        admin_user = staff_user("admin@wccomps.org", "circus-admins")
        self.client.force_login(admin_user)
        url = reverse("admin:competitions_competition_advance", args=[self.competition.pk])
        self.assertContains(self.client.get(url), "moves from Western to")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"teams": [self.team.pk]})
        self.team.refresh_from_db()
        self.assertEqual(self.team.region, self.nationals_region)
        self.assertTrue(CompetitionEntry.objects.filter(competition=self.national, team=self.team).exists())
        self.assertTrue(self.team.events.filter(kind="team.moved").exists())
        self.assertTrue(CompetitionEntry.objects.filter(competition=self.competition, team=self.team).exists())
        self.assertIn(self.competition, services.competitions_for_team(self.team))

    def test_organizers_cant_move_teams_to_nationals(self):
        mapping = RoleMapping.objects.create(group_name="west-and-nat", role="organizer")
        mapping.regions.add(self.west, self.nationals_region)
        self.client.force_login(staff_user("both@wccomps.org", "west-and-nat"))
        url = reverse("admin:competitions_competition_advance", args=[self.competition.pk])
        response = self.client.post(url, {"teams": [self.team.pk]})
        self.assertEqual(response.status_code, 200)  # the form again, with the error
        self.team.refresh_from_db()
        self.assertEqual(self.team.region, self.west)
        self.assertFalse(CompetitionEntry.objects.filter(competition=self.national).exists())


class CalendarTests(CompetitionTestCase):
    def test_competition_keeps_its_calendar_entry_in_step(self):
        regional = EventCategory.objects.get(name="Regional")
        self.competition.category = regional
        self.competition.starts_at = timezone.now() + timedelta(days=30)
        self.competition.save()
        event = services.sync_calendar(self.competition, create=True)
        self.assertTrue(event.is_public)  # the competition is published
        self.assertEqual((event.title, event.category, list(event.regions.all())),
                         ("Western Regional", regional, [self.west]))
        self.competition.name = "WRCCDC Regionals"
        self.competition.regions.add(self.east)
        self.competition.save()
        services.sync_calendar(self.competition)
        event.refresh_from_db()
        self.assertEqual(event.title, "WRCCDC Regionals")
        self.assertEqual({r.code for r in event.regions.all()}, {"western", "eastern"})

    def test_event_admin_leaves_competition_fields_to_the_competition(self):
        self.competition.starts_at = timezone.now() + timedelta(days=30)
        self.competition.save()
        event = services.sync_calendar(self.competition, create=True)
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        page = self.client.get(reverse("admin:core_event_change", args=[event.pk]))
        self.assertContains(page, "calendar entry")
        self.assertNotContains(page, 'name="title"')
        self.assertContains(page, 'name="summary"')

    def test_new_competition_in_admin_gets_a_calendar_entry_public_once_published(self):
        self.client.force_login(west_organizer())
        self.client.post(reverse("admin:competitions_competition_add"), {
            "name": "West Invitational 9", "season": self.season.pk, "status": "draft",
            "category": EventCategory.objects.get(name="Invitational").pk,
            "starts_at_0": "2027-02-20", "starts_at_1": "09:00",
            "late_policy": "block", "require_ai_disclosure": "on",
            "slots-TOTAL_FORMS": 0, "slots-INITIAL_FORMS": 0,
            "entries-TOTAL_FORMS": 0, "entries-INITIAL_FORMS": 0,
        })
        created = Competition.objects.get(name="West Invitational 9")
        self.assertIsNotNone(created.calendar_event)
        self.assertFalse(created.calendar_event.is_public)  # a draft
        self.assertEqual(created.calendar_event.category.name, "Invitational")
        created.status = Competition.Status.PUBLISHED
        created.save()
        created.calendar_event.refresh_from_db()
        self.assertTrue(created.calendar_event.is_public)

    def test_a_draft_competition_stays_off_the_public_calendar(self):
        from core.models import Event

        self.competition.starts_at = timezone.now() + timedelta(days=30)
        self.competition.status = Competition.Status.DRAFT
        self.competition.save()
        event = services.sync_calendar(self.competition, create=True)
        event.is_published = True  # as ticked on the event, in its admin list or by CSV
        event.save()
        hidden = [self.client.get(reverse("event_list")), self.client.get(reverse("events_ics"))]
        for page in hidden:
            self.assertNotContains(page, "Western Regional")
        self.assertEqual(self.client.get(reverse("event_detail", args=[event.pk])).status_code, 404)
        self.assertFalse(Event.objects.published().filter(pk=event.pk).exists())

        self.competition.status = Competition.Status.PUBLISHED
        self.competition.save()
        self.assertContains(self.client.get(reverse("event_list")), "Western Regional")
        event.is_published = False  # a published competition's entry can still be hidden
        event.save()
        self.assertNotContains(self.client.get(reverse("event_list")), "Western Regional")


class ReviewFixTests(TreeCase):
    """Regression tests for the competition-tree review."""

    def test_inherited_manager_can_save_a_competition_in_another_region(self):
        mapping = RoleMapping.objects.create(group_name="nationals-only", role="organizer")
        mapping.regions.add(self.nationals_region)
        self.client.force_login(staff_user("nat-only@wccomps.org", "nationals-only"))
        data = SlotFormSetHelper(self.competition).data
        data["parent"] = self.national.pk
        response = self.client.post(reverse("admin:competitions_competition_change", args=[self.competition.pk]), data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and
                         response.context["adminform"].form.errors)
        self.assertEqual(list(self.competition.regions.all()), [self.west])

    def test_organizers_keep_uploads_of_teams_that_advanced(self):
        upload = self.submit()
        services.advance(self.competition, [self.team], actor=staff_user("admin@wccomps.org", "circus-admins"))
        self.team.refresh_from_db()
        self.assertEqual(self.team.region, self.nationals_region)
        west = west_organizer()
        self.client.force_login(west)
        self.assertEqual(self.client.get(reverse("competitions:download", args=[upload.pk])).status_code, 200)
        listing = self.client.get(reverse("admin:competitions_submission_changelist"))
        self.assertContains(listing, self.team.team_id)

    def test_entries_are_checked_against_the_regions_being_saved(self):
        east_team = team_services.register_team(self.season, registration(
            school_name="East College", captain_email="cap-e@example.edu", coach_email="coach-e@example.edu",
            region=self.east))
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        response = self.client.post(reverse("admin:competitions_competition_add"), {
            "name": "West only", "season": self.season.pk, "status": "draft", "regions": [self.west.pk],
            "late_policy": "block", "require_ai_disclosure": "on",
            "slots-TOTAL_FORMS": 0, "slots-INITIAL_FORMS": 0,
            "entries-TOTAL_FORMS": 1, "entries-INITIAL_FORMS": 0, "entries-0-team": east_team.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "this competition is for Western")
        self.assertFalse(Competition.objects.filter(name="West only").exists())

    def test_entering_twice_skips_teams_already_entered(self):
        services.enter_teams(self.invitational, [self.team], actor=None)
        self.assertEqual(services.enter_teams(self.invitational, [self.team], actor=None), [])

    def test_advance_link_only_for_those_who_can_advance(self):
        url = reverse("admin:competitions_competition_change", args=[self.competition.pk])
        self.client.force_login(west_organizer())
        self.assertNotContains(self.client.get(url), "Advance teams to")
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        self.assertContains(self.client.get(url), "Advance teams to")

    def test_deleting_a_competition_unpublishes_its_calendar_entry(self):
        self.invitational.starts_at = timezone.now() + timedelta(days=10)
        self.invitational.save()
        event = services.sync_calendar(self.invitational, create=True)
        event.is_published = True
        event.save()
        self.invitational.delete()
        event.refresh_from_db()
        self.assertFalse(event.is_published)

    def test_a_type_no_longer_offered_stays_valid_on_its_competitions(self):
        qualifier = EventCategory.objects.get(name="Qualifier")
        self.competition.category = qualifier
        self.competition.save()
        EventCategory.objects.filter(pk=qualifier.pk).update(is_competition_type=False)
        self.client.force_login(staff_user("admin@wccomps.org", "circus-admins"))
        data = SlotFormSetHelper(self.competition).data
        data["parent"] = self.national.pk
        response = self.client.post(reverse("admin:competitions_competition_change", args=[self.competition.pk]), data)
        self.assertEqual(response.status_code, 302)

    def test_calendar_entry_follows_renames_without_a_start_date(self):
        self.competition.starts_at = timezone.now() + timedelta(days=10)
        self.competition.save()
        event = services.sync_calendar(self.competition, create=True)
        self.competition.starts_at = None
        self.competition.name = "Western Regional Round"
        self.competition.save()
        services.sync_calendar(self.competition)
        event.refresh_from_db()
        self.assertEqual(event.title, "Western Regional Round")


class ConversionSeasonTests(TestCase):
    def test_events_before_the_last_finished_nationals_are_left_alone(self):
        import importlib

        from django.apps import apps

        from core.models import Event

        convert = importlib.import_module("competitions.migrations.0003_events_to_competitions").forwards
        nationals = EventCategory.objects.get(name="Nationals")
        regional = EventCategory.objects.get(name="Regional")
        now = timezone.now()
        Event.objects.create(title="Old Nationals", category=nationals, starts_at=now - timedelta(days=200),
                             ends_at=now - timedelta(days=199))
        Event.objects.create(title="Old Regionals", category=regional, starts_at=now - timedelta(days=250))
        Event.objects.create(title="New Regionals", category=regional, starts_at=now + timedelta(days=90))
        convert(apps, None)
        self.assertFalse(Competition.objects.filter(name__in=["Old Nationals", "Old Regionals"]).exists())
        self.assertTrue(Competition.objects.filter(name="New Regionals").exists())
