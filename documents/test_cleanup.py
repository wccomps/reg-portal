import shutil
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import patch

from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from competitions.models import Competition, Submission
from core.models import Region, RegionSchedule, Season, TeamState
from teams.models import Team

from .models import Document, DocumentRequirement, DocumentType, PendingFileDeletion, PendingTemplateDeletion
from .tests import PrivateMediaMixin



def ask(*, schedule, doc_type, **fields):
    """Request a document type in a schedule. Every-region types are already requested there."""
    requirement, _ = DocumentRequirement.objects.update_or_create(schedule=schedule, doc_type=doc_type, defaults=fields)
    return requirement

def requirement_for_template(name):
    return ask(
        schedule=RegionSchedule.objects.get(season=Season.current(), region__code="western"),
        doc_type=DocumentType.objects.create(name="Release"),
        template=name,
    )


class FileCleanupTests(PrivateMediaMixin, TestCase):
    def test_stale_document_and_submission_delete_after_team_cascade(self):
        season = Season.current()
        team = Team.objects.create(
            team_id="CLEANUP", school_name="Cleanup School", season=season,
            region=Region.objects.get(code="western"), state=TeamState.objects.get(slug="registered"),
        )
        doc_type = DocumentType.objects.create(name="Release", applies_to=DocumentType.AppliesTo.TEAM)
        competition = Competition.objects.create(name="Practice", season=season)
        slot = competition.slots.create(name="Report")
        document = Document.objects.create(
            team=team, doc_type=doc_type, file="release.pdf", size=6, uploaded_via=Document.Via.TEAM,
        )
        submission = Submission.objects.create(
            team=team, competition=competition, slot=slot, file="report.pdf", size=6, extension="pdf",
        )
        paths = [Path(document.file.path), Path(submission.file.path)]
        for path in paths:
            path.write_bytes(b"upload")

        with self.captureOnCommitCallbacks(execute=True):
            team.delete()
        for path in paths:
            self.assertFalse(path.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

        with self.captureOnCommitCallbacks(execute=True):
            document.delete()
            submission.delete()
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_template_delete_uses_live_path_and_does_not_requeue_it(self):
        old_path = Path(self.media, "old.pdf")
        current_path = Path(self.media, "current.pdf")
        for path in (old_path, current_path):
            path.write_bytes(b"upload")
        requirement = requirement_for_template(old_path.name)
        DocumentRequirement.objects.filter(pk=requirement.pk).update(template=current_path.name)
        duplicate = DocumentRequirement.objects.get(pk=requirement.pk)

        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            DocumentRequirement.objects.filter(pk=requirement.pk).delete()
            transaction.set_rollback(True)
        self.assertTrue(current_path.exists())
        self.assertFalse(PendingTemplateDeletion.objects.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

        # The first delete has an out-of-date template path; the second still
        # holds the actual path after that file has already been unlinked.
        with self.captureOnCommitCallbacks(execute=True):
            requirement.delete()
        self.assertTrue(old_path.exists())
        self.assertFalse(current_path.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

        with self.captureOnCommitCallbacks(execute=True):
            duplicate.delete()
        self.assertFalse(PendingTemplateDeletion.objects.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_retry_checks_for_survivors_and_recovers_lost_template_callbacks(self):
        path = Path(self.media, "shared.pdf")
        path.write_bytes(b"upload")
        first = requirement_for_template(path.name)
        last = requirement_for_template(path.name)

        first.delete()  # The TestCase does not run on-commit callbacks automatically.
        call_command("retry_file_deletions")
        self.assertTrue(path.exists())
        self.assertFalse(PendingTemplateDeletion.objects.exists())

        last.delete()
        call_command("retry_file_deletions")
        self.assertFalse(path.exists())
        self.assertFalse(PendingTemplateDeletion.objects.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_delayed_callbacks_for_shared_template_unlink_only_once(self):
        path = Path(self.media, "shared.pdf")
        path.write_bytes(b"upload")
        first = requirement_for_template(path.name)
        last = requirement_for_template(path.name)
        with self.captureOnCommitCallbacks(execute=True):
            first.delete()
            last.delete()
            self.assertTrue(path.exists())
        self.assertFalse(path.exists())
        self.assertFalse(PendingTemplateDeletion.objects.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_bulk_deletion_removes_shared_template_after_commit(self):
        path = Path(self.media, "shared.pdf")
        path.write_bytes(b"upload")
        for _ in range(2):
            requirement_for_template(path.name)
        with self.captureOnCommitCallbacks(execute=True):
            DocumentRequirement.objects.filter(template=path.name).delete()
            self.assertTrue(path.exists())
        self.assertFalse(path.exists())

    def test_queued_callback_after_successful_retry_does_not_unlink_again(self):
        path = Path(self.media, "document.pdf")
        path.write_bytes(b"upload")
        pending = PendingFileDeletion.objects.create(name=path.name)
        call_command("retry_file_deletions")
        self.assertFalse(path.exists())
        pending.remove_file()
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_wrong_volume_with_expected_directories_keeps_pending_file(self):
        name = "documents/season/team/document.pdf"
        root = Path(self.media)
        path = root / name
        path.parent.mkdir(parents=True)
        path.write_bytes(b"upload")
        PendingFileDeletion.objects.create(name=name)

        with TemporaryDirectory(dir=root.parent) as backup:
            volume = Path(backup, "volume")
            root.rename(volume)
            try:
                path.parent.mkdir(parents=True)
                with self.assertRaisesMessage(CommandError, "--confirm-storage-online"):
                    call_command("retry_file_deletions", stderr=StringIO())
                self.assertTrue(PendingFileDeletion.objects.filter(pk=name).exists())
            finally:
                shutil.rmtree(root)
                volume.rename(root)

        call_command("retry_file_deletions")
        self.assertFalse(path.exists())
        self.assertFalse(PendingFileDeletion.objects.filter(pk=name).exists())

    def test_confirmation_requires_accessible_storage_root(self):
        name = "documents/season/team/document.pdf"
        root = Path(self.media)
        PendingFileDeletion.objects.create(name=name)
        root.rmdir()

        with self.assertRaisesMessage(CommandError, "1 file deletion(s) failed"):
            call_command("retry_file_deletions", "--confirm-storage-online", stderr=StringIO())
        self.assertTrue(PendingFileDeletion.objects.filter(pk=name).exists())

        root.mkdir()
        Path(root, name).parent.mkdir(parents=True)
        call_command("retry_file_deletions", "--confirm-storage-online")
        self.assertFalse(PendingFileDeletion.objects.filter(pk=name).exists())


@skipUnless(connection.vendor == "sqlite", "SQLite writer-lock regression")
class SQLiteCleanupTests(PrivateMediaMixin, TransactionTestCase):
    serialized_rollback = True

    def test_unrelated_writer_can_commit_while_unlink_is_stalled(self):
        path = Path(self.media, "document.pdf")
        path.write_bytes(b"upload")
        pending = PendingFileDeletion.objects.create(name=path.name)
        entered, release = Event(), Event()
        unlink = Path.unlink

        def stall_unlink(file):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            unlink(file)

        def cleanup():
            try:
                pending.remove_file()
            finally:
                connection.close()

        with patch.object(Path, "unlink", autospec=True, side_effect=stall_unlink):
            with ThreadPoolExecutor(max_workers=1) as pool:
                worker = pool.submit(cleanup)
                try:
                    self.assertTrue(entered.wait(timeout=5))
                    DocumentType.objects.create(name="Unrelated document type")
                finally:
                    release.set()
                worker.result(timeout=5)

        self.assertFalse(path.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())


@skipUnlessDBFeature("has_select_for_no_key_update")
class ConcurrentCleanupTests(PrivateMediaMixin, TransactionTestCase):
    serialized_rollback = True

    def test_opposite_deletion_order_for_shared_templates(self):
        paths = [Path(self.media, name) for name in ("first.pdf", "second.pdf")]
        for path in paths:
            path.write_bytes(b"template")
        left = [requirement_for_template(path.name).pk for path in paths]
        right = [requirement_for_template(path.name).pk for path in reversed(paths)]
        ready = Barrier(2, timeout=5)

        def delete_requirements(pks):
            try:
                with transaction.atomic():
                    for i, pk in enumerate(pks):
                        DocumentRequirement.objects.filter(pk=pk).delete()
                        if i == 0:
                            ready.wait()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(delete_requirements, pks) for pks in (left, right)]
            for worker in workers:
                worker.result(timeout=10)
        for path in paths:
            self.assertFalse(path.exists())
        self.assertFalse(PendingTemplateDeletion.objects.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())

    def test_template_capture_allows_deferred_upload_foreign_key_check(self):
        path = Path(self.media, "template.pdf")
        path.write_bytes(b"template")
        requirement = requirement_for_template(path.name)
        team = Team.objects.create(
            team_id="REPLACE", school_name="Replacement School", season=Season.current(),
            region=Region.objects.get(code="western"), state=TeamState.objects.get(slug="registered"),
        )
        slot = dict(team=team, doc_type=requirement.doc_type, requirement=requirement,
                    size=6, uploaded_via=Document.Via.TEAM)
        original = Document.objects.create(file="original.pdf", **slot)
        captured, uploaded = Event(), Event()
        schedule = PendingTemplateDeletion.schedule

        def signal_capture(*args):
            schedule(*args)
            captured.set()
            self.assertTrue(uploaded.wait(timeout=5))

        def delete_requirement():
            try:
                DocumentRequirement.objects.filter(pk=requirement.pk).delete()
            finally:
                connection.close()

        with patch.object(PendingTemplateDeletion, "schedule", side_effect=signal_capture):
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL lock_timeout = '2s'")
                        Document.objects.filter(pk=original.pk).update(is_current=False)
                        replacement = Document.objects.create(file="replacement.pdf", **slot)
                        worker = pool.submit(delete_requirement)
                        self.assertTrue(captured.wait(timeout=5))
                finally:
                    uploaded.set()
                worker.result(timeout=5)

        for document in (original, replacement):
            document.refresh_from_db()
            self.assertIsNone(document.requirement_id)
        self.assertFalse(path.exists())

    def test_bulk_account_deletion_waits_for_purge_before_clearing_references(self):
        from accounts.models import User
        from core.privacy import purge_season
        from core.testing import submit_blocked

        season = Season.objects.create(name="Previous", code="PREV")
        team = Team.objects.create(
            team_id="PREVIOUS", school_name="Previous School", season=season,
            region=Region.objects.get(code="western"), state=TeamState.objects.get(slug="registered"),
        )
        uploader = User.objects.create(email="uploader@example.edu")
        reviewer = User.objects.create(email="reviewer@example.edu")
        accounts = User.objects.filter(pk__in=[uploader.pk, reviewer.pk])
        for name, roles in (("older.pdf", {"reviewed_by": reviewer}), ("newer.pdf", {"uploaded_by": uploader})):
            Path(self.media, name).write_bytes(b"upload")
            Document.objects.create(team=team, file=name, size=6, doc_type=DocumentType.objects.create(name=name),
                                    uploaded_via=Document.Via.TEAM, **roles)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Season.objects.select_for_update().get(pk=season.pk)
                Document.objects.select_for_update().get(reviewed_by=reviewer)
                deletion = submit_blocked(pool, accounts.delete)
                self.assertEqual(purge_season(season, dry_run=False), (2, 0))
            deletion.result(timeout=5)
        self.assertFalse(Document.objects.filter(team=team).exists())
        self.assertFalse(PendingFileDeletion.objects.exists())


class CleanupWorkerTests(PrivateMediaMixin, TransactionTestCase):
    serialized_rollback = True

    def test_two_workers_claim_the_same_file(self):
        path = Path(self.media, "document.pdf")
        path.write_bytes(b"upload")
        PendingFileDeletion.objects.create(name=path.name)
        ready = Barrier(2, timeout=5)

        def cleanup():
            try:
                pending = PendingFileDeletion.objects.get(pk=path.name)
                ready.wait()
                pending.remove_file()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(cleanup) for _ in range(2)]
            for worker in workers:
                worker.result(timeout=10)
        self.assertFalse(path.exists())
        self.assertFalse(PendingFileDeletion.objects.exists())


class FileCleanupMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_reversal_refuses_to_drop_template_candidates(self):
        PendingTemplateDeletion.objects.create(requirement_id=1, name="shared.pdf")
        executor = MigrationExecutor(connection)
        previous = [("documents", "0004_pending_file_deletion")]
        current = executor.loader.graph.leaf_nodes()

        try:
            with self.assertRaisesMessage(IrreversibleError, "while template deletions are queued"):
                executor.migrate(previous)
            self.assertTrue(PendingTemplateDeletion.objects.filter(pk=1).exists())
        finally:
            # Later migrations reverse before this one refuses; put them back.
            MigrationExecutor(connection).migrate(current)

    def test_reversal_refuses_to_drop_queued_paths(self):
        name = "documents/season/team/document.pdf"
        PendingFileDeletion.objects.create(name=name)
        executor = MigrationExecutor(connection)
        previous = [("documents", "0003_current_document_constraints")]
        current = executor.loader.graph.leaf_nodes()

        try:
            with self.assertRaisesMessage(IrreversibleError, "while file deletions are queued"):
                executor.migrate(previous)
            self.assertTrue(PendingFileDeletion.objects.filter(pk=name).exists())
            self.assertIn(PendingTemplateDeletion._meta.db_table, connection.introspection.table_names())

            with TemporaryDirectory() as root, patch("documents.models.private_storage", FileSystemStorage(root)):
                call_command("retry_file_deletions", "--confirm-storage-online")
            self.assertFalse(PendingFileDeletion.objects.exists())
            MigrationExecutor(connection).migrate(previous)
            self.assertNotIn(PendingFileDeletion._meta.db_table, connection.introspection.table_names())
        finally:
            MigrationExecutor(connection).migrate(current)
