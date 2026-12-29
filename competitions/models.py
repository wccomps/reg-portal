"""Competitions (invitationals, qualifiers, regionals, Nationals) and what teams submit for them.

Competitions form a tree: National CCDC, a Regionals under it for each region, and that
region's invitationals and qualifiers under its Regionals. Whoever manages a competition
manages everything under it.

Teams take part by being entered (CompetitionEntry), by hand or by advancing from a
competition under it. A competition lists submission slots (Report, Presentation, MSA, ...).
Teams upload into a slot as often as they like until the deadline; every upload is kept and
the newest is the one that counts.

Each competition can have a calendar entry (calendar_event): the public events page shows it
with the competition's name, dates, type and regions.
"""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from documents.models import get_private_storage

# Extension -> (label, content type). The content is checked too (competitions.services).
FILE_TYPES = {
    "pdf": ("PDF", "application/pdf"),
    "pptx": ("PowerPoint", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "docx": ("Word", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "xlsx": ("Excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "zip": ("ZIP", "application/zip"),
}


def submission_path(instance, filename):
    team = instance.team
    return f"submissions/{team.season.code}/{team.team_id}/{uuid.uuid4().hex}.{instance.extension}"


class Competition(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft (staff only)"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    class LatePolicy(models.TextChoices):
        BLOCK = "block", "Don't accept late submissions"
        FLAG = "flag", "Accept and flag as late"
        PENALTY = "penalty", "Accept with a penalty"

    name = models.CharField(max_length=200)
    season = models.ForeignKey("core.Season", on_delete=models.PROTECT, related_name="competitions")
    category = models.ForeignKey(
        "core.EventCategory", on_delete=models.PROTECT, null=True, blank=True, related_name="competitions",
        verbose_name="type",
        help_text="e.g. Invitational, Qualifier, Regional, Nationals. Add types under Event categories.",
    )
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children",
        verbose_name="part of",
        help_text="The competition this leads to, e.g. a qualifier is part of its Regionals, and "
        "Regionals are part of National CCDC. Its organizers manage this one too.",
    )
    # Ancestors' ids then this one's, e.g. "0003/0007/0012": orders the list as a tree.
    tree_path = models.CharField(max_length=255, editable=False, default="", db_index=True)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT,
        help_text="Entered teams see Published and Archived competitions. Only drafts can be deleted.",
    )
    regions = models.ManyToManyField(
        "core.Region", blank=True, related_name="competitions",
        help_text="Where it's held: these regions' organizers manage it, the calendar lists it under "
        "them, and their teams can be entered.",
    )
    graders = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="graded_competitions",
        help_text="Who grades its submissions. Leave empty for everyone with the Grader role for one of "
        "its regions. Graders see team IDs and submissions only.",
    )
    reminded_at = models.DateTimeField("Last reminder", null=True, blank=True, editable=False)
    eligible_states = models.ManyToManyField(
        "core.TeamState", blank=True, related_name="+",
        help_text="Entered teams in these states take part. Leave empty for Registered and Playing.",
    )
    calendar_event = models.OneToOneField(
        "core.Event", on_delete=models.SET_NULL, null=True, blank=True, related_name="competition",
        editable=False,
        help_text="Its entry on the public calendar, kept in step with the competition.",
    )
    starts_at = models.DateTimeField("Competition starts", null=True, blank=True)
    ends_at = models.DateTimeField("Competition ends", null=True, blank=True)
    submissions_open_at = models.DateTimeField(
        null=True, blank=True, help_text="Blank: teams can submit as soon as it's published.",
    )
    deadline = models.DateTimeField(
        "Submission deadline", null=True, blank=True,
        help_text="Blank: each team's region's registration close, from its region schedule.",
    )
    late_policy = models.CharField(max_length=10, choices=LatePolicy.choices, default=LatePolicy.BLOCK)
    late_penalty = models.CharField(
        max_length=200, blank=True, help_text="Shown to teams, e.g. \"10% of the report score per hour\".",
    )
    instructions = models.TextField(blank=True, help_text="Markdown, shown to teams above the uploads.")
    require_ai_disclosure = models.BooleanField(
        "Ask about AI use", default=True,
        help_text="Each upload asks whether AI tools were used, and how (Rulebook Art. VII).",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-season__name", "tree_path"]

    def __str__(self):
        return self.name

    @property
    def depth(self):
        return self.tree_path.count("/")

    def ancestors(self):
        """Parent, grandparent, ... (nearest first)."""
        result, node, seen = [], self.parent, set()
        while node is not None and node.pk not in seen:
            seen.add(node.pk)
            result.append(node)
            node = node.parent
        return result

    def descendants(self):
        """Every competition under this one, in tree order."""
        if not self.pk:
            return Competition.objects.none()
        return Competition.objects.filter(tree_path__startswith=self.tree_path + "/").order_by("tree_path")

    def _compute_path(self):
        own = f"{self.pk:06d}"
        return f"{self.parent.tree_path}/{own}" if self.parent_id else own

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        path = self._compute_path()
        if path != self.tree_path:
            old = self.tree_path
            Competition.objects.filter(pk=self.pk).update(tree_path=path)
            self.tree_path = path
            if old:  # moved: re-root everything under it
                for child in Competition.objects.filter(tree_path__startswith=old + "/"):
                    child.tree_path = path + child.tree_path[len(old):]
                    Competition.objects.filter(pk=child.pk).update(tree_path=child.tree_path)

    def clean(self):
        if self.parent_id:
            if self.pk and (self.parent_id == self.pk or self.pk in {a.pk for a in self.parent.ancestors()}):
                raise ValidationError({"parent": "A competition can't be part of itself or of one under it."})
            if self.season_id and self.parent.season_id != self.season_id:
                raise ValidationError({"parent": "Pick a competition in the same season."})
        if self.starts_at and self.ends_at and self.ends_at < self.starts_at:
            raise ValidationError({"ends_at": "The competition can't end before it starts."})
        if self.submissions_open_at and self.deadline and self.deadline <= self.submissions_open_at:
            raise ValidationError({"deadline": "The deadline must be after submissions open."})
        if self.late_policy == self.LatePolicy.PENALTY and not self.late_penalty:
            raise ValidationError({"late_penalty": "Describe the penalty so teams know it."})

    @property
    def visible_to_teams(self):
        return self.status in (self.Status.PUBLISHED, self.Status.ARCHIVED)

    def deadline_for(self, team):
        """The submission deadline for `team`. Blank: its region's registration close this season."""
        if "due" in self.__dict__:  # from services.competitions_for_team(team)
            return self.due
        if self.deadline or team is None:
            return self.deadline
        from core.models import RegionSchedule

        return (RegionSchedule.objects.filter(season_id=self.season_id, region_id=team.region_id)
                .values_list("registration_closes", flat=True).first())

    def is_late(self, team, now=None):
        deadline = self.deadline_for(team)
        return bool(deadline and (now or timezone.now()) >= deadline)

    def window(self, team, now=None):
        """(`team` can submit now?, explanation)."""
        now = now or timezone.now()
        if self.status != self.Status.PUBLISHED:
            return False, "Submissions are closed."
        if self.submissions_open_at and now < self.submissions_open_at:
            return False, "Submissions haven't opened yet."
        if self.is_late(team, now):
            if self.late_policy == self.LatePolicy.BLOCK:
                return False, "The deadline has passed."
            penalty = f" {self.late_penalty}" if self.late_policy == self.LatePolicy.PENALTY else ""
            return True, f"The deadline has passed. Uploads now are marked late.{penalty}"
        return True, ""


class CompetitionEntry(models.Model):
    """A team taking part in a competition."""

    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="entries")
    team = models.ForeignKey("teams.Team", on_delete=models.CASCADE, related_name="competition_entries")
    advanced_from = models.ForeignKey(
        Competition, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="The competition under this one the team advanced from, if it did.",
    )
    added_at = models.DateTimeField(default=timezone.now)
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        ordering = ["team__region__name", "team__school_name"]
        constraints = [models.UniqueConstraint(fields=["competition", "team"], name="one_entry_per_team")]
        verbose_name = "team entry"
        verbose_name_plural = "teams entered"

    def __str__(self):
        return f"{self.team.team_id} in {self.competition}"

    def clean(self):
        team, competition = getattr(self, "team", None), getattr(self, "competition", None)
        if team is None or competition is None:
            return
        if team.season_id != competition.season_id:
            raise ValidationError({"team": f"{team.team_id} is in another season."})
        # The admin sets _pending_regions: the regions being saved in the same form.
        regions = getattr(competition, "_pending_regions", None)
        if regions is None:
            regions = list(competition.regions.all()) if competition.pk else []
        if not any(r.pk == team.region_id for r in regions):
            names = ", ".join(r.name for r in regions) or "no regions yet"
            raise ValidationError({"team": f"{team.team_id} is in {team.region}; this competition is for {names}."})


class SubmissionSlot(models.Model):
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="slots")
    name = models.CharField(max_length=100, help_text="e.g. Report, Presentation, MSA.")
    instructions = models.TextField(blank=True, help_text="Shown above the upload button.")
    required = models.BooleanField(default=True)
    file_types = models.CharField(
        max_length=100, default="pdf",
        help_text="Allowed types, comma-separated: " + ", ".join(FILE_TYPES) + ".",
    )
    max_size_mb = models.PositiveIntegerField("Max size (MB)", default=25)
    order = models.PositiveIntegerField(default=0)
    retired = models.BooleanField(
        default=False, editable=False,
        help_text="Removed from the competition after teams had uploaded to it; the uploads are kept.",
    )

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.name

    @property
    def extensions(self):
        return [t.strip().lower().lstrip(".") for t in self.file_types.split(",") if t.strip()]

    @property
    def types_label(self):
        return " or ".join(FILE_TYPES[e][0] for e in self.extensions if e in FILE_TYPES)

    @property
    def accept(self):
        return ",".join(f".{e}" for e in self.extensions)

    def clean(self):
        unknown = [e for e in self.extensions if e not in FILE_TYPES]
        if unknown or not self.extensions:
            raise ValidationError({"file_types": "Use some of: " + ", ".join(FILE_TYPES) + "."})
        self.file_types = ",".join(dict.fromkeys(self.extensions))


class Submission(models.Model):
    """One upload into a slot. The newest per team and slot is current; older ones are kept."""

    class Via(models.TextChoices):
        TEAM = "team", "Team"
        STAFF = "staff", "Staff"

    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="submissions")
    slot = models.ForeignKey(SubmissionSlot, on_delete=models.PROTECT, related_name="submissions")
    team = models.ForeignKey("teams.Team", on_delete=models.CASCADE, related_name="submissions")
    file = models.FileField(storage=get_private_storage, upload_to=submission_path)
    original_name = models.CharField(max_length=255)
    extension = models.CharField(max_length=10)
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    is_current = models.BooleanField(default=True, help_text="False once a newer upload replaces it.")
    is_late = models.BooleanField(default=False)
    ai_used = models.BooleanField("AI tools used", null=True, blank=True)
    ai_description = models.TextField("How AI tools were used", blank=True)
    uploaded_at = models.DateTimeField(default=timezone.now)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    uploaded_via = models.CharField(max_length=10, choices=Via.choices, default=Via.TEAM)

    class Meta:
        ordering = ["-uploaded_at", "-id"]
        indexes = [models.Index(fields=["competition", "team", "slot", "is_current"])]

    def __str__(self):
        return f"{self.team.team_id} · {self.slot.name}"

    @property
    def content_type(self):
        return FILE_TYPES.get(self.extension, ("", "application/octet-stream"))[1]

    @property
    def grading_name(self):
        """e.g. 'CCD27-ABCDE - Report.pdf': nothing but the team ID, for blind grading."""
        return f"{self.team.team_id} - {self.slot.name}".translate({ord(c): None for c in '\\/:*?"<>|'}) + \
            f".{self.extension}"

    @property
    def download_name(self):
        """e.g. 'CCD27-ABCDE - Western Regional - Report.pdf'."""
        stamp = timezone.localtime(self.uploaded_at).strftime("%Y-%m-%d %H%M")
        name = f"{self.team.team_id} - {self.competition.name} - {self.slot.name}"
        if not self.is_current:
            name += f" ({stamp})"
        return "".join(c for c in name if c not in '\\/:*?"<>|') + f".{self.extension}"
