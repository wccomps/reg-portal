from concurrent.futures import ThreadPoolExecutor
from io import StringIO

from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from core.models import AuditEvent, Region, Season, TeamState
from core.testing import submit_blocked
from documents.models import PendingFileDeletion
from teams.models import Team, TeamMember
from teams.services import add_member, lock_seasons


class ErasureCommandTests(TestCase):
    def test_confirming_an_unknown_email_reports_nothing_to_erase(self):
        output = StringIO()
        call_command("privacy_erase", "unknown@example.edu", "--yes", stdout=output)
        self.assertEqual(output.getvalue(), "No matching database records for unknown@example.edu.\n")

    def test_empty_retry_still_reports_pending_storage_cleanup(self):
        PendingFileDeletion.objects.create(name="documents/season/team/document.pdf")
        for yes in (False, True):
            output, warnings = StringIO(), StringIO()
            call_command("privacy_erase", "removed@example.edu", yes=yes, stdout=output, stderr=warnings)
            self.assertIn("No matching database records", output.getvalue())
            self.assertIn("retry_file_deletions", warnings.getvalue())


@skipUnlessDBFeature("has_select_for_no_key_update")
class ConcurrentErasureTests(TransactionTestCase):
    serialized_rollback = True

    def test_promotion_while_purge_waits_cancels_deletion(self):
        season = Season.objects.create(name="Promotion test", code="PRO")
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Season.objects.filter(is_current=True).update(is_current=False)
                Season.objects.filter(pk=season.pk).update(is_current=True)
                worker = submit_blocked(
                    pool, call_command, "privacy_purge_season", season.code, "--yes", stdout=StringIO()
                )
            with self.assertRaisesMessage(CommandError, "Purge only past seasons"):
                worker.result(timeout=5)
        self.assertFalse(AuditEvent.objects.filter(kind="privacy.purged").exists())

    def test_account_deletion_waits_for_erasure_before_clearing_membership(self):
        from accounts.models import User
        from core.privacy import erase_person
        from teams.services import register_team
        from teams.tests import registration

        team = register_team(Season.current(), registration(), send_invites=False)
        captain = team.captain
        account = User.objects.get(pk=captain.user_id)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                lock_seasons([team.season_id])
                deletion = submit_blocked(pool, account.delete)
                erase_person(captain.email)
            deletion.result(timeout=5)
        captain.refresh_from_db()
        self.assertIsNone(captain.user_id)
        self.assertNotEqual(captain.email, "captain@example.edu")

    def test_confirmed_erasure_includes_membership_added_while_waiting(self):
        season = Season.objects.create(name="Erasure test historical season", code="ER01")
        team = Team.objects.create(
            season=season,
            team_id="CER01-23456",
            school_name="Erasure test school",
            region=Region.objects.get(code="western"),
            state=TeamState.objects.get(slug="pending"),
        )
        email = "late-member@example.edu"
        output = StringIO()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                lock_seasons([season.pk])
                erasure = submit_blocked(pool, call_command, "privacy_erase", email, "--yes", stdout=output)
                late_member = add_member(team, full_name="Late Member", email=email)
            erasure.result(timeout=5)

        self.assertEqual(output.getvalue().splitlines(), [
            f"- Remove Late Member from {team.team_id} and delete their documents",
            "- Remove the email from 1 timeline entry",
            "Database records erased.",
        ])
        self.assertFalse(TeamMember.objects.filter(pk=late_member.pk).exists())
