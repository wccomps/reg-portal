"""Competition rules: who takes part, who manages what, the calendar, file checks and uploads."""

import hashlib
import zipfile
from collections import defaultdict
from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Exists, FilteredRelation, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from accounts.roles import ALL_REGIONS, Role, has_role, region_scope
from core.emails import absolute_url
from core.models import Event, RegionSchedule, TeamState, log_event
from teams import services as team_services
from teams.models import Team

from .models import FILE_TYPES, Competition, CompetitionEntry, Submission, SubmissionSlot

DEFAULT_STATES = ("registered", "playing")
SLOT_REMOVED_MESSAGE = "The organizers have removed that upload slot."

# (name, instructions, required, types, max MB). The rubric's compliance section
# grades the MSA, SOW and final invoice alongside the report.
DEFAULT_SLOTS = [
    ("Report", "", True, "pdf", 25),
    ("Presentation", "Slides for the presentation, if this competition has one.", False, "pdf,pptx", 50),
    ("MSA", "Master services agreement.", True, "pdf", 10),
    ("SOW", "Statement of work.", True, "pdf", 10),
    ("Final invoice", "", True, "pdf", 10),
]

# The first bytes of each kind of file, and for Office files a folder their ZIP must contain.
_OFFICE_FOLDERS = {"pptx": "ppt/", "docx": "word/", "xlsx": "xl/"}


def add_default_slots(competition):
    for order, (name, instructions, required, types, size) in enumerate(DEFAULT_SLOTS):
        SubmissionSlot.objects.create(
            competition=competition, name=name, instructions=instructions, required=required,
            file_types=types, max_size_mb=size, order=order,
        )


# Who takes part ---------------------------------------------------------------------


def _eligible_state_ids(competition):
    ids = list(competition.eligible_states.values_list("pk", flat=True))
    return ids or list(TeamState.objects.filter(slug__in=DEFAULT_STATES).values_list("pk", flat=True))


def eligible_teams(competition):
    """Entered teams in a state that takes part."""
    return (
        Team.objects.filter(competition_entries__competition=competition, season_id=competition.season_id,
                            state_id__in=_eligible_state_ids(competition))
        .select_related("region", "state")
        .distinct()
        .order_by("region__name", "school_name")
    )


def is_eligible(competition, team):
    return eligible_teams(competition).filter(pk=team.pk).exists()


def competitions_for_team(team):
    """Published or archived competitions the team is entered in and eligible for.

    Each has `due`: the team's submission deadline (see Competition.deadline_for)."""
    eligible = Q(eligible_states=team.state_id)
    if team.state.slug in DEFAULT_STATES:
        eligible |= Q(eligible_states__isnull=True)
    region_closes = RegionSchedule.objects.filter(season=OuterRef("season"), region_id=team.region_id)
    return Competition.objects.filter(
        eligible, entries__team=team, season_id=team.season_id,
        status__in=[Competition.Status.PUBLISHED, Competition.Status.ARCHIVED],
    ).annotate(due=Coalesce("deadline", Subquery(region_closes.values("registration_closes")[:1])))


def competition_summaries(team):
    """Count active slots and current uploads, without loading upload history."""
    active_slot = Q(slots__retired=False)
    return competitions_for_team(team).select_related("category").defer("instructions").annotate(
        current_upload=FilteredRelation(
            "slots__submissions",
            condition=Q(slots__submissions__team_id=team.pk, slots__submissions__is_current=True),
        ),
        total=Count("slots", filter=active_slot),
        uploaded=Count("current_upload", filter=active_slot),
    ).order_by("tree_path")


def teams_to_enter(competition):
    """Teams from the competition's regions, in a state that takes part, not entered yet."""
    return (
        Team.objects.filter(season=competition.season, region__in=competition.regions.all(),
                            state_id__in=_eligible_state_ids(competition))
        .exclude(competition_entries__competition=competition)
        .select_related("region", "state")
        .distinct()
        .order_by("region__name", "school_name")
    )


@transaction.atomic
def enter_teams(competition, teams, *, actor, advanced_from=None):
    """Enter teams (skipping any already entered). Returns the new entries."""
    entries = []
    for team in teams:
        entry = CompetitionEntry(competition=competition, team=team, advanced_from=advanced_from, added_by=actor)
        entry.full_clean(exclude=["added_by", "advanced_from"], validate_unique=False, validate_constraints=False)
        saved, created = CompetitionEntry.objects.get_or_create(
            competition=competition, team=team,
            defaults={"advanced_from": advanced_from, "added_by": actor},
        )
        if created:
            entries.append(saved)
            how = f" (advanced from {advanced_from})" if advanced_from else ""
            log_event("competition.entered", f"Entered in {competition}{how}.", team=team, actor=actor,
                      competition=competition.pk)
    return entries


def advance_plan(child, teams):
    """[(team, region to move it to or None, problem or "")] for advancing teams into child's parent."""
    parent = child.parent
    regions = list(parent.regions.all()) if parent else []
    plan = []
    for team in teams:
        if parent is None:
            plan.append((team, None, "This competition isn't part of another one."))
        elif CompetitionEntry.objects.filter(competition=parent, team=team).exists():
            plan.append((team, None, f"Already entered in {parent}."))
        elif any(r.pk == team.region_id for r in regions):
            plan.append((team, None, ""))
        elif len(regions) == 1:
            plan.append((team, regions[0], ""))  # e.g. Nationals: the team moves to that region
        else:
            plan.append((team, None, f"{parent} isn't for {team.region}, and it has "
                                     f"{'no regions' if not regions else 'several'}: move the team first."))
    return plan


@transaction.atomic
def advance(child, teams, *, actor):
    """Enter teams from `child` in its parent, moving them to the parent's region if needed."""
    parent = child.parent
    plan = advance_plan(child, teams)
    problems = [f"{team.team_id}: {problem}" for team, _, problem in plan if problem]
    if problems:
        raise ValidationError(problems)
    for team, region, _ in plan:
        if region is not None:
            team_services.move_team(team, region, actor=actor, note=f"Advanced from {child} to {parent}")
            team.refresh_from_db()
    return enter_teams(parent, [team for team, _, _ in plan], actor=actor, advanced_from=child)


# The public calendar ---------------------------------------------------------------------


def sync_calendar(competition, *, create=False):
    """Copy name, dates, type and regions onto the competition's calendar entry.

    create=True makes an entry if it has none and it has a start date.
    """
    event = competition.calendar_event
    if event is None:
        if not (create and competition.starts_at):
            return None
        event = Event(is_published=True, all_day=True)  # public once the competition is published
    event.title = competition.name
    event.category = competition.category
    if competition.starts_at:  # without one, the entry keeps the dates it has
        event.starts_at = competition.starts_at
        event.ends_at = competition.ends_at
    event.save()
    event.regions.set(competition.regions.all())
    if competition.calendar_event_id != event.pk:
        competition.calendar_event = event
        Competition.objects.filter(pk=competition.pk).update(calendar_event=event)
    return event


# Access ------------------------------------------------------------------------------


def _manages_directly(scope, competition):
    regions = set(competition.regions.values_list("pk", flat=True)) if competition.pk else set()
    return bool(regions) and regions <= set(scope)


def can_manage(user, competition):
    """Organizers for every region the competition covers, or for one it's part of
    (managing National CCDC means managing everything under it). Also all-region organizers."""
    scope = region_scope(user, Role.ORGANIZER)
    if scope is ALL_REGIONS:
        return True
    return any(_manages_directly(scope, c) for c in [competition, *competition.ancestors()])


def manageable_ids(user, competitions=None):
    """Ids of the competitions the user manages (all of them, or of `competitions`)."""
    scope = region_scope(user, Role.ORGANIZER)
    every = list((competitions if competitions is not None else Competition.objects.all())
                 .prefetch_related("regions"))
    if scope is ALL_REGIONS:
        return {c.pk for c in every}
    scope = set(scope)
    direct = [c for c in Competition.objects.prefetch_related("regions")
              if {r.pk for r in c.regions.all()} and {r.pk for r in c.regions.all()} <= scope]
    prefixes = [c.tree_path for c in direct]
    return {c.pk for c in every
            if any(c.tree_path == p or c.tree_path.startswith(p + "/") for p in prefixes)}


def can_view_submissions(user, competition, team):
    """The team's captain and coaches, Organizers for the team's region, whoever manages the
    competition (so a Regionals' organizers keep its uploads after a team advances to Nationals).
    Graders download current submissions through the grading page (see can_grade)."""
    return (bool(team_services.member_role_for(user, team)) or has_role(user, Role.ORGANIZER, team.region)
            or (competition is not None and can_manage(user, competition)))


# Grading ----------------------------------------------------------------------------------


def can_grade(user, competition):
    """Its listed graders, or (if it lists none) Graders for one of its regions. Never drafts."""
    if not getattr(user, "is_authenticated", False) or competition.status == Competition.Status.DRAFT:
        return False
    if competition.graders.exists():
        return competition.graders.filter(pk=user.pk).exists()
    scope = region_scope(user, Role.GRADER)
    if scope is ALL_REGIONS:
        return True
    return competition.regions.filter(pk__in=scope).exists()


def grading_competitions(user):
    if not has_role(user, Role.GRADER) and not Competition.objects.filter(graders=user).exists():
        return []
    candidates = Competition.objects.exclude(status=Competition.Status.DRAFT).select_related("season")
    return [c for c in candidates if can_grade(user, c)]


def grading_overview(competition):
    """Like overview(), for graders: team IDs and current submissions only."""
    slots, rows = overview(competition)
    return slots, [(team.team_id, cells) for team, cells in rows]


def can_submit(user, competition, team, *, now=None):
    """(allowed?, explanation). Staff may upload for participating teams outside the window."""
    staff = has_role(user, Role.ORGANIZER, team.region)
    if not staff and not team_services.member_role_for(user, team):
        return False, "Only the captain and coaches can submit."
    if not competition.visible_to_teams:
        return False, "This competition is no longer available to your team."
    if not is_eligible(competition, team):
        return False, "Your team isn't taking part in this competition."
    return (True, "") if staff else competition.window(team, now)


# Uploads ------------------------------------------------------------------------------


def validate_upload(upload, slot):
    """Check the extension, the size and that the content really is that kind of file."""
    name = upload.name or ""
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension not in slot.extensions or extension not in FILE_TYPES:
        raise ValidationError(f"Upload a {slot.types_label} file.")
    if upload.size == 0:
        raise ValidationError("The file is empty.")
    if upload.size > slot.max_size_mb * 1024 * 1024:
        raise ValidationError(f"The file is too large. The limit is {slot.max_size_mb} MB.")
    upload.seek(0)
    head = upload.read(1024)
    upload.seek(0)
    label = FILE_TYPES[extension][0]
    if extension == "pdf":
        ok = b"%PDF-" in head
    else:
        ok = head.startswith(b"PK\x03\x04") and zipfile.is_zipfile(upload)
        upload.seek(0)
        folder = _OFFICE_FOLDERS.get(extension)
        if ok and folder:
            with zipfile.ZipFile(upload) as archive:
                ok = any(n.startswith(folder) for n in archive.namelist())
            upload.seek(0)
    if not ok:
        raise ValidationError(f"This file isn't a real {label} file. Save or export it as {label} and try again.")
    return extension


class TeamDeleted(ValidationError):
    """The team disappeared while the request was being processed."""


def validate_ai_description(description):
    if not description.strip():
        raise ValidationError("Describe how you used AI tools.")


def _validate_submission_actor(actor, competition, team, now, ai_used, ai_description):
    allowed, message = can_submit(actor, competition, team, now=now)
    if not allowed:
        raise PermissionDenied(message)
    staff = not team_services.member_role_for(actor, team)
    if competition.require_ai_disclosure and not staff:
        if ai_used is None:
            raise ValidationError("Say whether you used AI tools.")
        if ai_used:
            validate_ai_description(ai_description)
    return staff


def submit(competition, team, slot, upload, *, actor, ai_used=None, ai_description="", now=None):
    """Store an upload and mark it current if no newer upload was admitted."""
    now = timezone.now() if now is None else now
    if slot.competition_id != competition.pk:
        raise ValidationError("That upload slot belongs to another competition.")
    if slot.retired:
        raise ValidationError(SLOT_REMOVED_MESSAGE)
    _validate_submission_actor(actor, competition, team, now, ai_used, ai_description)
    extension = validate_upload(upload, slot)
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    with transaction.atomic():
        team_services.lock_seasons([team.season_id])
        # Recheck access and the slot before writing the file; hashing can take time.
        try:
            team.refresh_from_db(from_queryset=Team.objects.select_for_update(no_key=True))
        except Team.DoesNotExist as exc:
            raise TeamDeleted("This team no longer exists.") from exc
        try:
            competition.refresh_from_db(from_queryset=Competition.objects.select_for_update(no_key=True))
        except Competition.DoesNotExist as exc:
            raise PermissionDenied("This competition is no longer available to your team.") from exc
        staff = _validate_submission_actor(actor, competition, team, now, ai_used, ai_description)
        active_slot = SubmissionSlot.objects.select_for_update(no_key=True).filter(
            pk=slot.pk, competition=competition, retired=False,
        ).first()
        if active_slot is None:
            raise ValidationError(SLOT_REMOVED_MESSAGE)
        if (active_slot.file_types, active_slot.max_size_mb) != (slot.file_types, slot.max_size_mb):
            extension = validate_upload(upload, active_slot)
        slot = active_slot
        late = competition.is_late(team, now)
        # Admission order, not hashing speed, decides which version counts.
        # For equal timestamps the new row wins, matching Submission's -id tie-break.
        current = Submission.objects.filter(competition=competition, team=team, slot=slot, is_current=True)
        is_current = not current.filter(uploaded_at__gt=now).exists()
        if is_current:
            current.update(is_current=False)
        submission = Submission(
            competition=competition, slot=slot, team=team, original_name=upload.name[:255], extension=extension,
            size=upload.size, sha256=digest.hexdigest(), is_late=late, uploaded_at=now, is_current=is_current,
            ai_used=ai_used, ai_description=ai_description.strip() if ai_used else "",
            uploaded_by=actor, uploaded_via=Submission.Via.STAFF if staff else Submission.Via.TEAM,
        )
        submission.file.save(f"upload.{extension}", upload, save=False)
        submission.save()
        log_event(
            "submission.uploaded",
            f"{competition.name}: uploaded {slot.name}{' (late)' if late else ''}{' for the team' if staff else ''}.",
            team=team, actor=actor, competition=competition.pk, submission=submission.pk, sha256=submission.sha256,
        )
        recipients = sorted({m.email for m in team.contacts if not m.declined_at})
        if recipients:
            team_services.notify(
                recipients,
                f"{slot.name} received for {competition.name} ({team.team_id})",
                "submission_received",
                {
                    "team": team, "competition": competition, "slot": slot, "submission": submission,
                    "link": absolute_url(reverse("competitions:team_detail", args=[team.team_id, competition.pk])),
                },
            )
    return submission


# What the team has handed in -------------------------------------------------------------


def active_submission_checks(team, competition_ids, *, slot_ids=None):
    """Map competition IDs to (slot ID, name, required, uploaded) rows in slot order."""
    slots = SubmissionSlot.objects.filter(competition_id__in=competition_ids, retired=False)
    if slot_ids is not None:
        slots = slots.filter(pk__in=slot_ids)
    current = Submission.objects.filter(
        competition_id=OuterRef("competition_id"), team=team, slot_id=OuterRef("pk"), is_current=True,
    )
    checks = defaultdict(list)
    for competition_id, slot_id, name, required, uploaded in slots.annotate(uploaded=Exists(current)).values_list(
        "competition_id", "pk", "name", "required", "uploaded",
    ):
        checks[competition_id].append((slot_id, name, required, uploaded))
    return checks


@dataclass
class SlotStatus:
    slot: SubmissionSlot
    current: Submission | None
    history: list

    @property
    def done(self):
        return self.current is not None


def slot_status(competition, team):
    statuses = {slot.pk: SlotStatus(slot, None, []) for slot in competition.slots.filter(retired=False)}
    if statuses:
        uploads = Submission.objects.filter(competition=competition, team=team, slot_id__in=statuses)
        for submission in uploads.select_related("uploaded_by"):
            status = statuses[submission.slot_id]
            status.history.append(submission)
            if submission.is_current:
                status.current = submission
    return list(statuses.values())


def overview(competition):
    """[(team, [current submission or None per slot])] for every eligible team."""
    slots = list(competition.slots.filter(retired=False))
    current = {
        (s.team_id, s.slot_id): s
        for s in Submission.objects.filter(competition=competition, is_current=True, slot__retired=False)
    }
    return slots, [(team, [current.get((team.pk, slot.pk)) for slot in slots]) for team in eligible_teams(competition)]
