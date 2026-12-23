"""Documents teams upload: resumes, media releases and the like (PDF only).

A DocumentType is the kind of document (who provides it, size limit, who can see it). Each
region asks for the types it needs in a season (DocumentRequirement, on its region schedule),
with its own due date and, optionally, its own blank form. One upload of a type covers every
request for that type, except a request with its own form: that needs an upload of its own,
which stays with the team (under that region) if the team moves, e.g. to Nationals.
"""

import os
import uuid
from pathlib import Path
from threading import Lock

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.db import connections, models, transaction
from django.utils.functional import LazyObject

from core.models import RegionScoped


class PrivateStorage(LazyObject):
    """Local disk outside the web root. Files are only served by documents.views."""

    def _setup(self):
        self._wrapped = FileSystemStorage(location=settings.PRIVATE_MEDIA_ROOT, base_url=None)


private_storage = PrivateStorage()
_memory_cleanup_lock = Lock()


def get_private_storage():
    """Passed to FileFields as a callable, so migrations record this function
    rather than the storage's absolute path (which differs per machine)."""
    return private_storage


class PendingFileDeletion(models.Model):
    """Private upload paths are unique and never reused; unlink them after commit."""

    name = models.CharField(max_length=255, primary_key=True)

    @classmethod
    def schedule_for_delete(cls, sender, instance, field, using):
        # The collector may have loaded this row before another delete committed.
        # Lock and read the live path before touching the queue; the collector
        # holds the lock through deletion and commits both changes together.
        name = (
            sender._base_manager.using(using).select_for_update()
            .filter(pk=instance.pk).order_by("pk").values_list(field, flat=True).first()
        )
        cls.schedule(name, using)

    @classmethod
    def schedule(cls, file, using):
        if file:
            pending, created = cls.objects.using(using).get_or_create(name=str(file))
            if created:
                transaction.on_commit(pending.remove_file, using=using, robust=True)

    def remove_file(self, *, confirm_storage_online=False):
        using = self._state.db
        pending = PendingFileDeletion.objects.using(using).filter(pk=self.pk)
        if connections[using].vendor == "sqlite":
            import fcntl

            db = connections[using]
            memory = db.is_in_memory_db()
            # An in-memory database (tests) fails at once instead of waiting when
            # another thread is writing, so only check outside the lock on disk.
            if not memory and not pending.exists():
                return
            # Coordinate beside the database, without requiring list permission
            # on the media volume or holding SQLite's writer during storage I/O.
            with _memory_cleanup_lock if memory else open(f"{db.settings_dict['NAME']}.cleanup.lock", "a") as lock:
                if not memory:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                if pending.exists():
                    self._unlink(confirm_storage_online)
                    pending.delete()
        else:
            with transaction.atomic(using=using):
                deleted, _ = pending.delete()
                if deleted:
                    self._unlink(confirm_storage_online)

    def _unlink(self, confirm_storage_online):
        try:
            Path(private_storage.path(self.name)).unlink()
        except FileNotFoundError:
            if not confirm_storage_online:
                raise
            # Resolving "." requires search access to the root as a directory.
            os.stat(os.path.join(private_storage.location, "."))


class PendingTemplateDeletion(models.Model):
    """One candidate per deleted requirement, without locking sharing rows."""

    requirement_id = models.BigIntegerField(primary_key=True)
    name = models.CharField(max_length=255, db_index=True)

    @classmethod
    def schedule(cls, requirement_id, name, using):
        candidate = cls.objects.using(using).create(requirement_id=requirement_id, name=name)
        transaction.on_commit(candidate._remove_file, using=using, robust=True)

    def queue_file(self):
        using = self._state.db
        candidates = PendingTemplateDeletion.objects.using(using).filter(name=self.name)
        with transaction.atomic(using=using):
            if connections[using].vendor == "postgresql":
                # Serialize handoff for this path only, after the deletion commits.
                with connections[using].cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                                   [f"template cleanup:{self.name}"])
            deleted, _ = candidates.filter(pk=self.pk).delete()
            if not deleted or DocumentRequirement.objects.using(using).filter(template=self.name).exists():
                return None

            # No references remain, so all candidates for this path are committed.
            # Hand them off atomically to the ordinary, deduplicated unlink queue.
            candidates.delete()
            pending, _ = PendingFileDeletion.objects.using(using).get_or_create(name=self.name)
            return pending

    def _remove_file(self):
        pending = self.queue_file()
        if pending is not None:
            pending.remove_file()


def has_pending_file_deletions():
    # A candidate can move to the file queue between reads, never the reverse.
    return PendingTemplateDeletion.objects.exists() or PendingFileDeletion.objects.exists()


def document_path(instance, filename):
    team = instance.team
    return f"documents/{team.season.code}/{team.team_id}/{uuid.uuid4().hex}.pdf"


def template_path(instance, filename):
    return f"templates/{uuid.uuid4().hex}.pdf"


class DocumentType(RegionScoped):
    class AppliesTo(models.TextChoices):
        PERSON = "person", "Each person"
        TEAM = "team", "Once per team"

    name = models.CharField(max_length=100, help_text="e.g. Resume, Media release.")
    instructions = models.TextField(blank=True, help_text="Shown with every competition's request for it.")
    template = models.FileField(
        "Blank form", storage=get_private_storage, upload_to=template_path, blank=True,
        help_text="A form for teams to download, fill in and upload (PDF), e.g. the media release. "
        "A region's own blank form replaces it for that region's teams.",
    )
    applies_to = models.CharField(max_length=10, choices=AppliesTo.choices, default=AppliesTo.PERSON)
    ask_coach = models.BooleanField(
        default=False, help_text="Person documents are for every student; tick to ask the coach too."
    )
    include_alternates = models.BooleanField(default=True, help_text="Ask alternates too.")
    max_size_mb = models.PositiveIntegerField("Max size (MB)", default=10)
    viewers_can_see = models.BooleanField(
        default=False,
        help_text="Viewers can open these. Otherwise only Organizers for the region and Administrators.",
    )
    active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.name

    def clean(self):
        if self.applies_to == self.AppliesTo.TEAM and self.ask_coach:
            raise ValidationError({"ask_coach": "Only applies to person documents."})
        if self.template and not self.template.name.lower().endswith(".pdf"):
            raise ValidationError({"template": "Upload the blank form as a PDF."})

    def applies_to_member(self, member):
        if self.applies_to != self.AppliesTo.PERSON:
            return False
        if member.kind == "coach":
            return self.ask_coach
        return self.include_alternates or not member.is_alternate


class DocumentRequirement(models.Model):
    """A region asking its teams for a type of document in one season."""

    schedule = models.ForeignKey(
        "core.RegionSchedule", on_delete=models.CASCADE, related_name="document_requirements",
        verbose_name="region schedule",
    )
    doc_type = models.ForeignKey(
        DocumentType, on_delete=models.PROTECT, related_name="requirements", verbose_name="document"
    )
    required = models.BooleanField(default=True, help_text="Untick to ask for it as optional.")
    due_by_registration = models.BooleanField(
        "Due by registration close", default=True,
        help_text="Due at this schedule's roster deadline (or registration close). These count toward "
        "the team's registration checklist. Untick to set a date instead.",
    )
    due_at = models.DateTimeField(
        "Due", null=True, blank=True,
        help_text="When it isn't due by registration close. Blank: no due date. Teams can't upload after it.",
    )
    template = models.FileField(
        "Blank form", storage=get_private_storage, upload_to=template_path, blank=True,
        help_text="This region's own form to fill in or sign (PDF). Teams upload one just for this "
        "region, separate from the same document for other regions.",
    )
    instructions = models.TextField(blank=True, help_text="Shown with the document type's own instructions.")

    class Meta:
        ordering = ["doc_type__order", "doc_type__name"]
        constraints = [
            models.UniqueConstraint(fields=["schedule", "doc_type"], name="one_requirement_per_type")
        ]
        verbose_name = "document requested"
        verbose_name_plural = "documents requested"

    def __str__(self):
        return f"{self.doc_type} for {self.schedule.region}"

    @property
    def region(self):
        return self.schedule.region

    def clean(self):
        if self.doc_type_id and self.schedule_id and not self.doc_type.applies_in(self.schedule.region_id):
            raise ValidationError({"doc_type": "That document type isn't for this region."})
        if self.due_by_registration and self.due_at:
            raise ValidationError({"due_at": "Untick \"Due by registration close\" to set a date."})
        if self.template and not self.template.name.lower().endswith(".pdf"):
            raise ValidationError({"template": "Upload the blank form as a PDF."})

    @property
    def has_own_form(self):
        return bool(self.template)

    @property
    def blank_form(self):
        """What teams download: the region's own form, otherwise the document type's."""
        return self.template or self.doc_type.template

    def due_for(self, team=None):
        if self.due_by_registration:
            return self.schedule.roster_deadline or self.schedule.registration_closes
        return self.due_at


class Document(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        ACCEPTED = "accepted", "Accepted"
        REJECTED = "rejected", "Needs a new upload"

    class Via(models.TextChoices):
        TEAM = "team", "Captain or coach"
        LINK = "link", "Upload link"
        STAFF = "staff", "Staff"

    doc_type = models.ForeignKey(DocumentType, on_delete=models.PROTECT, related_name="documents", verbose_name="type")
    requirement = models.ForeignKey(
        DocumentRequirement, on_delete=models.SET_NULL, null=True, blank=True, related_name="documents",
        verbose_name="region's own form",
        help_text="Set when the upload is for a region's own form; otherwise it counts for every "
        "region asking for this type.",
    )
    team = models.ForeignKey("teams.Team", on_delete=models.CASCADE, related_name="documents")
    member = models.ForeignKey(
        "teams.TeamMember", on_delete=models.CASCADE, null=True, blank=True, related_name="documents",
        verbose_name="person",
    )
    file = models.FileField(storage=get_private_storage, upload_to=document_path)
    original_name = models.CharField(max_length=255)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    is_current = models.BooleanField(default=True, help_text="False once a newer upload replaces it.")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    uploaded_via = models.CharField(max_length=10, choices=Via.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SUBMITTED)
    review_note = models.TextField(blank=True, help_text="Sent to the team when a document is rejected.")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-uploaded_at"]
        indexes = [models.Index(fields=["team", "doc_type", "member", "is_current"])]
        constraints = [
            # One current upload per slot: a person (or the team) and a document, kept apart for each
            # region's own form; shared uploads (no own form) have no requirement.
            models.UniqueConstraint(
                fields=["team", "doc_type", "member"],
                condition=models.Q(is_current=True, member__isnull=False, requirement__isnull=True),
                name="documents_one_current_per_member",
            ),
            models.UniqueConstraint(
                fields=["team", "doc_type"],
                condition=models.Q(is_current=True, member__isnull=True, requirement__isnull=True),
                name="documents_one_current_per_team",
            ),
            models.UniqueConstraint(
                fields=["team", "requirement", "member"],
                condition=models.Q(is_current=True, member__isnull=False, requirement__isnull=False),
                name="documents_one_current_per_member_form",
            ),
            models.UniqueConstraint(
                fields=["team", "requirement"],
                condition=models.Q(is_current=True, member__isnull=True, requirement__isnull=False),
                name="documents_one_current_per_team_form",
            ),
        ]

    def __str__(self):
        who = self.member.full_name if self.member else self.team.team_id
        return f"{self.doc_type} · {who}"

    @property
    def download_name(self):
        """A readable filename for downloads, e.g. 'C26-ABCDE - Ana Ruiz - Resume.pdf'."""
        who = self.member.full_name if self.member else self.team.school_name
        name = f"{self.team.team_id} - {who} - {self.doc_type.name}.pdf"
        return "".join(c for c in name if c.isalnum() or c in " .-_,()").strip()
