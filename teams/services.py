"""Team registration, verification, roster rules and state transitions."""

import re
import uuid
from dataclasses import dataclass, field
from functools import wraps

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from accounts.roles import ALL_REGIONS, Role, has_role, region_scope
from core import custom_fields, rules as team_rules_mod
from core.emails import absolute_url, lifetime, send_system_email
from core.models import CustomField, PortalSettings, Season, TeamState, TeamTransition, log_event

from . import team_ids
from .models import Team, TeamMember

User = get_user_model()
TOKEN_SALT = "teams.member-email"


class TeamRuleError(Exception):
    """A registration or roster rule was broken. The message is user-facing."""


def lock_seasons(season_ids):
    """Serialize email claims across teams, in a consistent order for bulk edits."""
    list(Season.objects.select_for_update().filter(pk__in=season_ids).order_by("pk").values_list("pk", flat=True))


def _lock_team(team, actor=None):
    lock_seasons([team.season_id])
    try:
        # Roster changes can cascade to documents. Lock the team before its children.
        team.refresh_from_db(from_queryset=Team.objects.select_for_update(no_key=True))
    except Team.DoesNotExist as exc:
        raise PermissionDenied from exc
    if actor is not None and not can_edit_roster(actor, team):
        raise PermissionDenied


def _lock_member(member, actor=None):
    team = member.team
    _lock_team(team, actor)
    try:
        member.refresh_from_db()
    except TeamMember.DoesNotExist as exc:
        raise TeamRuleError("This person is no longer on the team.") from exc
    member.team = team


def _after_commit(send):
    """Keep SMTP outside write transactions, including CSV imports and previews."""
    @wraps(send)
    def queue(*args, **kwargs):
        transaction.on_commit(lambda: send(*args, **kwargs), robust=True)
    return queue


notify = _after_commit(send_system_email)


# Marks an argument the caller left out, where None is a real value.
KEEP = object()


# Email uniqueness ---------------------------------------------------------


def email_conflict(email, season, *, exclude_team=None, as_coach=False):
    """The team that already holds this email this season, if any.

    A coach can coach several teams, but a student is on one team and coaches none.
    Only teams in a state that blocks emails count (everything but Archived,
    by default). Coaches who declined don't hold the address.
    """
    members = TeamMember.objects.filter(
        email=email.strip().lower(),
        team__season=season,
        team__state__blocks_emails=True,
        declined_at__isnull=True,
    ).select_related("team")
    if exclude_team is not None:
        members = members.exclude(team=exclude_team)
    if as_coach:
        members = members.exclude(kind=TeamMember.Kind.COACH)
    member = members.first()
    return member.team if member else None


EMAIL_TAKEN = (
    "This email is already on a team this season. Students can be on one team per season, "
    "and can't also coach."
)
ACCOUNT_EXISTS = "An account already exists for this email. Log in first, then register your team."


def email_problem(email, season, *, as_captain=False, as_coach=False, user=None):
    """User-facing reason this email can't be used to register, or None.

    Shared by the registration form and the live field check, so both say
    the same thing.
    """
    email = (email or "").strip().lower()
    if not email:
        return None
    if email_conflict(email, season, as_coach=as_coach):
        return EMAIL_TAKEN
    if as_captain and user is None and User.objects.filter(email=email).exists():
        return ACCOUNT_EXISTS
    return None


_SCHOOL_NOISE = re.compile(r"[^a-z0-9 ]+")


def normalize_school(name):
    """'The Lincoln University.' and 'lincoln  university' compare equal."""
    name = _SCHOOL_NOISE.sub(" ", (name or "").lower().replace("&", " and "))
    words = name.split()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def school_registered(name, season):
    """True if an active team this season has a school name matching `name`."""
    wanted = normalize_school(name)
    if not wanted:
        return False
    names = Team.objects.filter(season=season, state__blocks_emails=True).values_list(
        "school_name", flat=True
    )
    return any(normalize_school(existing) == wanted for existing in names)


def ensure_email_available(email, season, *, exclude_team=None, as_coach=False):
    if email_conflict(email, season, exclude_team=exclude_team, as_coach=as_coach):
        raise TeamRuleError(f"{email}: {EMAIL_TAKEN}")


def school_email_problem(rules, email):
    """Why a student can't use this email in a region that requires school emails, or None."""
    if rules.is_school_email(email):
        return None
    return f"Use a school email address: {', '.join(rules.school_email_domains)}."


def ensure_school_email(rules, email):
    problem = school_email_problem(rules, email)
    if problem:
        raise TeamRuleError(f"{email}: {problem}")


def _check_new_email(team, email, *, as_coach=False):
    if team.members.filter(email=email).exists():
        raise TeamRuleError(f"{email} is already on this team.")
    ensure_email_available(email, team.season, exclude_team=team, as_coach=as_coach)
    if not as_coach:
        ensure_school_email(team_rules_mod.team_rules(team), email)


# Tokens --------------------------------------------------------------------


def make_member_token(member, *, from_staff=False):
    # The email is part of the token so replacing a coach's address
    # invalidates links sent to the old one. Links staff hand out themselves
    # are marked, so using one shows in the audit log.
    data = {"m": member.pk, "e": member.email}
    if from_staff:
        data["s"] = 1
    return signing.dumps(data, salt=TOKEN_SALT)


def member_from_token(token):
    """The TeamMember a link was sent to, or None if invalid or expired."""
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=settings.VERIFICATION_MAX_AGE)
    except signing.BadSignature:
        return None
    member = TeamMember.objects.select_related("team").filter(pk=data.get("m")).first()
    if member is None or member.email != data.get("e"):
        return None
    member.via_staff_link = bool(data.get("s"))
    return member


# Registration ---------------------------------------------------------------


def new_team_id(season):
    for _ in range(20):
        candidate = team_ids.make_team_id(season.code)
        if not Team.objects.filter(team_id=candidate).exists():
            return candidate
    raise RuntimeError("Could not generate a unique Team ID.")


@dataclass
class Registration:
    school_name: str
    school_city: str
    school_state: str
    region: object
    captain_name: str
    captain_email: str
    # A single coach (staff add-team form). Registration passes `coaches` instead.
    coach_name: str = ""
    coach_email: str = ""
    password: str | None = None
    # (full_name, email, presentation_role or None[, answers dict[, is_alternate, student_status]])
    members: tuple = ()
    captain_student_status: str = ""
    team_answers: dict = field(default_factory=dict)
    captain_answers: dict = field(default_factory=dict)
    # ((full_name, email), ...)
    coaches: tuple = ()
    # A coach registered the team: coach_name/coach_email are theirs (and the account's), and
    # the captain is emailed an invitation to set up their account.
    by_coach: bool = False

    @property
    def all_coaches(self):
        coaches = list(self.coaches)
        if self.coach_email:
            coaches.insert(0, (self.coach_name, self.coach_email))
        return [(name.strip(), email.strip().lower()) for name, email in coaches]


@transaction.atomic
def register_team(season, reg, *, user=None, staff=None, send_invites=True):
    """Create a team in the initial state with its captain, coaches and optional members.

    `user` is the logged-in captain if they already have an account (e.g.
    from an archived team last season); otherwise one is created.

    `staff` is the organizer creating the team on the team's behalf. Then the
    registration window doesn't apply, no password is needed, and the captain
    is emailed an invitation to set up their account (like the coach).
    """
    season = Season.objects.select_for_update().get(pk=season.pk)
    if not season.has_valid_code:
        raise TeamRuleError("Set a season code of 2 to 6 letters or numbers before registering teams.")
    coaches = reg.all_coaches
    if reg.by_coach:
        # The registering coach is the first coach and owns the account; the captain is invited.
        account_name, account_email = reg.coach_name.strip(), reg.coach_email.strip().lower()
        if not account_email or (user is not None and user.email.lower() != account_email):
            raise TeamRuleError("A coach registering the team needs their own email.")
        captain_email = reg.captain_email.strip().lower()
    else:
        captain_email = (user.email if user else reg.captain_email).strip().lower()
        account_name, account_email = reg.captain_name, captain_email
    member_emails = [m[1].strip().lower() for m in reg.members]
    all_emails = [captain_email, *(email for _, email in coaches), *member_emails]

    if len(set(all_emails)) != len(all_emails):
        raise TeamRuleError("Each person on the team needs a different email address.")
    rules = team_rules_mod.rules_for(season, reg.region)
    if staff is None and (not season.can_register or not team_rules_mod.registration_open(rules)):
        raise TeamRuleError(f"Registration for {reg.region} is closed.")
    if staff is not None and not has_role(staff, Role.ORGANIZER, reg.region):
        raise TeamRuleError(f"You can't add teams to {reg.region}.")
    check_roster(
        rules,
        [(False, reg.captain_student_status)]
        + [(bool(m[4]) if len(m) > 4 else False, m[5] if len(m) > 5 else "") for m in reg.members],
    )
    check_coaches(rules, len(coaches))
    coach_emails = {email for _, email in coaches}
    for email in all_emails:
        ensure_email_available(email, season, as_coach=email in coach_emails)
        if email not in coach_emails:
            ensure_school_email(rules, email)

    if staff is not None:
        # Link an existing account (e.g. last season's); otherwise the captain
        # creates one from their invitation.
        user = User.objects.filter(email=captain_email).first()
    elif user is None:
        if User.objects.filter(email=account_email).exists():
            raise TeamRuleError(
                "An account already exists for your email. Log in first, then register the team."
            )
        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    email=account_email, password=reg.password, full_name=account_name
                )
        except IntegrityError as exc:
            # The same form submitted twice: the first request created the account
            # (and team) a moment ago.
            raise TeamRuleError(
                "An account for the captain's email was just created, so this form may have "
                "been sent twice. Log in to see your team before registering again."
            ) from exc

    team = Team.objects.create(
        season=season,
        team_id=new_team_id(season),
        school_name=reg.school_name.strip(),
        school_city=reg.school_city.strip(),
        school_state=reg.school_state.strip(),
        region=reg.region,
        state=TeamState.initial(),
        answers=reg.team_answers,
    )
    # Already proven if they logged in with a verified account.
    verified_at = user.email_verified_at if user and staff is None else None
    captain_user = User.objects.filter(email=captain_email).first() if reg.by_coach else user
    captain = TeamMember.objects.create(
        team=team,
        kind=TeamMember.Kind.CAPTAIN,
        full_name=reg.captain_name.strip(),
        email=captain_email,
        user=captain_user,
        answers=reg.captain_answers,
        student_status=reg.captain_student_status,
        email_verified_at=None if reg.by_coach else verified_at,
    )
    coach_members = [
        TeamMember.objects.create(team=team, kind=TeamMember.Kind.COACH, full_name=name, email=email)
        for name, email in coaches
    ]
    registrant = captain
    if reg.by_coach:
        registrant = coach_members.pop(0)  # the others are invited as usual
        registrant.user, registrant.email_verified_at = user, verified_at
        registrant.save(update_fields=["user", "email_verified_at"])
    students = []
    for name, email, role, *rest in reg.members:
        students.append(TeamMember.objects.create(
            team=team,
            kind=TeamMember.Kind.MEMBER,
            full_name=name.strip(),
            email=email,
            presentation_role=role,
            answers=rest[0] if rest else {},
            is_alternate=bool(rest[1]) if len(rest) > 1 else False,
            student_status=rest[2] if len(rest) > 2 else "",
        ))

    if staff is not None:
        log_event("team.created", f"Team created by organizer {staff.email}.", team=team, actor=staff)
        if send_invites:
            send_captain_invite(captain, actor=staff)
            for coach in coach_members:
                send_coach_invite(coach, actor=staff)
            for student in students:
                send_verification(student, actor=staff)
        return team

    log_event(
        "team.registered",
        f"Team registered by {'coach ' if reg.by_coach else ''}{registrant.full_name} ({registrant.email}).",
        team=team,
        actor=user,
    )
    if not registrant.is_verified:
        send_verification(registrant, actor=user)
    if reg.by_coach:
        send_captain_invite(captain, actor=user)
    for coach in coach_members:
        send_coach_invite(coach, actor=user)
    for student in students:
        send_verification(student, actor=user)
    return team


@_after_commit
def send_captain_invite(captain, *, actor=None):
    """For a team the organizers created: the captain confirms and sets up their account."""
    team = captain.team
    link = absolute_url(reverse("teams:invite", args=[make_member_token(captain)]))
    if send_system_email(
        captain.email,
        f"Your team {team.team_id} is registered: set up your account",
        "captain_invite",
        {"captain": captain, "team": team, "link": link, "lifetime": lifetime(settings.VERIFICATION_MAX_AGE)},
    ):
        _record_delivery(captain, actor, "captain.invited", "Captain invitation")


@_after_commit
def send_verification(member, *, actor=None):
    link = absolute_url(reverse("teams:verify", args=[make_member_token(member)]))
    if send_system_email(
        member.email,
        f"Verify your email for team {member.team.team_id}",
        "verify_email",
        {"member": member, "team": member.team, "link": link,
         "lifetime": lifetime(settings.VERIFICATION_MAX_AGE)},
    ):
        _record_delivery(member, actor, "member.verification_sent", "Verification email")


@_after_commit
def send_coach_invite(coach, *, actor=None):
    team = coach.team
    link = absolute_url(reverse("teams:invite", args=[make_member_token(coach)]))
    if send_system_email(
        coach.email,
        f"You've been listed as coach for team {team.team_id}",
        "coach_invite",
        {"coach": coach, "team": team, "captain": team.captain, "link": link,
         "lifetime": lifetime(settings.VERIFICATION_MAX_AGE)},
    ):
        _record_delivery(coach, actor, "coach.invited", "Coach invitation")


@transaction.atomic
def _record_delivery(member, actor, kind, label):
    lock_seasons([member.team.season_id])
    if TeamMember.objects.filter(pk=member.pk, email=member.email).update(invited_at=timezone.now()):
        log_event(kind, f"{label} sent to {member.email}.", team=member.team, actor=actor)


@transaction.atomic
def can_resend(user, member):
    """Organizers and administrators: any link. The team: its coaches' invitations, and a coach
    their captain's invitation (a captain without an account yet, e.g. a coach registered the
    team). Other verification links come only from organizers and administrators."""
    team = member.team
    if can_manage_team(user, team):
        return True
    role = member_role_for(user, team)
    if member.kind == TeamMember.Kind.COACH:
        return role is not None
    return (member.kind == TeamMember.Kind.CAPTAIN and member.user_id is None
            and role == TeamMember.Kind.COACH)


def resend(member, *, actor=None):
    _lock_member(member)
    team = member.team
    if actor and not can_resend(actor, member):
        raise PermissionDenied
    if member.is_verified:
        raise TeamRuleError(f"{member.email} is already verified.")
    if member.kind == TeamMember.Kind.COACH:
        if member.declined_at:
            ensure_email_available(member.email, team.season, exclude_team=team, as_coach=True)
            _check_coach_capacity(team_rules_mod.team_rules(team), len(team.active_coaches) + 1)
            member.declined_at = None
            member.save(update_fields=["declined_at"])
        send_coach_invite(member, actor=actor)
    elif member.kind == TeamMember.Kind.CAPTAIN:
        if member.user is None:  # created by organizers, no account yet
            send_captain_invite(member, actor=actor)
        else:
            send_verification(member, actor=actor)
    else:
        send_verification(member, actor=actor)


@transaction.atomic
def mark_verified(member, user=None):
    """Record that the person proved control of the address."""
    _lock_member(member)
    if member.declined_at:
        raise TeamRuleError("This invitation was declined.")
    if not member.is_verified:
        _mark_verified(member, user)


@transaction.atomic
def staff_verify(member, *, actor):
    """An organizer or administrator confirms the address themselves (e.g. the link email never
    arrived). Works for anyone on the team; the person's account isn't touched."""
    _lock_member(member)
    if member.declined_at:
        raise TeamRuleError("This invitation was declined.")
    if member.is_verified:
        raise TeamRuleError(f"{member.email} is already verified.")
    _mark_verified(member, None, actor=actor)


@transaction.atomic
def staff_link(member, *, actor):
    """A fresh link that staff pass on themselves (text, chat) when email isn't getting through.

    Coaches and captains only. The same link the email would carry: a coach, or a captain with
    no account yet, gets the invitation to set up their account; a captain with one, the
    verification link. Recorded on the
    timeline, since whoever holds it can act as that person until it expires."""
    _lock_member(member)
    if member.kind == TeamMember.Kind.MEMBER:
        raise TeamRuleError("Links are only for coaches and captains. Resend the email or mark them verified instead.")
    if member.declined_at:
        raise TeamRuleError("This coach declined the invitation. Reinvite them first.")
    if member.is_verified:
        raise TeamRuleError(f"{member.email} is already verified.")
    if member.kind == TeamMember.Kind.COACH or (member.kind == TeamMember.Kind.CAPTAIN and member.user is None):
        link = absolute_url(reverse("teams:invite", args=[make_member_token(member, from_staff=True)]))
        what = "invitation"
    else:
        link = absolute_url(reverse("teams:verify", args=[make_member_token(member, from_staff=True)]))
        what = "verification"
    log_event(
        "member.link_shared",
        f"Staff took {'an' if what == 'invitation' else 'a'} {what} link for {member.email} to send themselves.",
        team=member.team, actor=actor, link=what,
    )
    return link, what


def _mark_verified(member, user, *, actor=None):
    now = timezone.now()
    member.email_verified_at = now
    if user is not None:
        member.user = user
        if user.email_verified_at is None and user.email == member.email:
            user.email_verified_at = now
            user.save(update_fields=["email_verified_at"])
    member.save()
    via_staff_link = getattr(member, "via_staff_link", False)
    if actor is not None:
        message = f"{member.get_kind_display()} {member.email} was marked verified by staff."
    elif via_staff_link:
        message = f"{member.get_kind_display()} {member.email} verified their email with a link from staff."
    else:
        message = f"{member.get_kind_display()} {member.email} verified their email."
    log_event(
        "member.verified", message, team=member.team, actor=actor or user,
        by_staff=actor is not None, via_staff_link=via_staff_link,
    )
    notify_if_ready(member.team)


def needs_details(member):
    """A team member someone else added who hasn't given their own details yet: their student
    status and the required person questions. They do it from their verification link."""
    if member.kind != TeamMember.Kind.MEMBER or member.is_verified:
        return False
    if not member.student_status:
        return True
    return any(
        q.required and not custom_fields.is_answered(member.answers, q.key)
        for q in custom_fields.person_questions("member", region=member.team.region_id)
    )


def _set_student_status(member, student_status):
    if student_status == member.student_status:
        return
    team = member.team
    limit = team_rules_mod.team_rules(team).max_graduates
    if student_status == TeamMember.StudentStatus.GRADUATE and limit is not None:
        # Only the graduate limit: the roster's size doesn't change.
        graduates = sum(status == student_status for _, status in roster_flags(team, exclude=member.pk))
        if graduates >= limit:
            raise TeamRuleError(
                f"This team already has {graduates} graduate students, the most it can have. "
                "Ask your captain or coach."
            )
    member.student_status = student_status


@transaction.atomic
def confirm_member_details(member, *, full_name, student_status, answers):
    """A team member gives their own details from their verification link, which verifies them."""
    _lock_member(member)
    if member.declined_at:
        raise TeamRuleError("This invitation was declined.")
    if member.is_verified:
        raise TeamRuleError("You've already confirmed your details.")
    _set_student_status(member, student_status)
    member.full_name = full_name.strip()
    member.answers = answers
    _mark_verified(member, None)


@transaction.atomic
def accept_invite(coach, *, full_name, password=None, answers=None, student_status=None):
    """Return the account and whether this invitation created it. A captain also gives their
    `student_status`."""
    _lock_member(coach)
    if coach.is_verified:
        raise TeamRuleError("This invitation was already accepted.")
    if coach.declined_at:
        raise TeamRuleError("This invitation was declined. Ask the captain to resend it.")
    ensure_email_available(
        coach.email, coach.team.season, exclude_team=coach.team, as_coach=coach.kind == TeamMember.Kind.COACH
    )
    if password:
        user, created = User.objects.get_or_create(
            email=coach.email, defaults={"password": lambda: make_password(password), "full_name": full_name}
        )
    else:
        user = User.objects.filter(email=coach.email).first()
        if user is None:
            raise TeamRuleError("Reload this page to set a password.")
        created = False
    if full_name:
        coach.full_name = full_name
    if answers is not None:
        coach.answers = answers
    if student_status is not None and coach.kind == TeamMember.Kind.CAPTAIN:
        _set_student_status(coach, student_status)
    _mark_verified(coach, user)
    return user, created


@transaction.atomic
def decline_coach_invite(coach):
    _lock_member(coach)
    if coach.is_verified:
        raise TeamRuleError("This invitation was already accepted.")
    coach.declined_at = timezone.now()
    coach.save(update_fields=["declined_at"])
    log_event("coach.declined", f"{coach.email} declined the coach invitation.", team=coach.team)
    captain = coach.team.captain
    if captain:
        notify(
            captain.email,
            f"Coach invitation declined for team {coach.team.team_id}",
            "coach_declined",
            {"coach": coach, "team": coach.team},
        )


def notify_if_ready(team):
    """Tell staff once the captain and coaches have all verified (once only)."""
    if team.ready_notified_at or not all_verified(team):
        return
    team.ready_notified_at = timezone.now()
    team.save(update_fields=["ready_notified_at"])
    log_event("team.ready_for_review", "Captain and coaches verified. Ready for review.", team=team)
    address = PortalSettings.load().staff_notification_email
    if address:
        notify(
            address,
            f"Team {team.team_id} is ready for review",
            "team_ready",
            {
                "team": team,
                "link": absolute_url(reverse("admin:teams_team_change", args=[team.pk])),
            },
        )


# Roster ----------------------------------------------------------------------


def coaches_verified(team):
    """Enough coaches for the region, and every one who hasn't declined has verified."""
    coaches = team.active_coaches
    enough = len(coaches) >= team_rules_mod.team_rules(team).min_coaches
    return enough and all(c.is_verified for c in coaches)


def all_verified(team):
    captain = team.captain
    return bool(captain and captain.is_verified and coaches_verified(team))


def member_role_for(user, team):
    """'coach', 'captain' or None for the logged-in user on this team."""
    for member in team.members.all():
        if member.user_id == user.id and member.can_log_in:
            return member.kind
    return None


def can_view_team(user, team):
    return member_role_for(user, team) is not None or has_role(user, Role.VIEWER, team.region)


def can_manage_team(user, team):
    """Staff with Organizer rights over the team's region."""
    return has_role(user, Role.ORGANIZER, team.region)


def roster_status(team, now=None, *, for_staff=False):
    """(open to the team?, explanation) after overrides, the state lock and the deadline."""
    open_, message = _roster_status(team, now or timezone.now())
    if for_staff:
        message = message.replace(" Contact the organizers to change it.", "").replace(
            "Contact them to change it.", "").replace("your roster", "the roster").strip()
    return open_, message


def _roster_status(team, now):
    when = lambda dt: timezone.localtime(dt).strftime("%b %-d, %Y %-I:%M %p")  # noqa: E731
    if team.roster_override == Team.RosterOverride.LOCKED:
        return False, "The organizers have locked your roster. Contact them to change it."
    if team.roster_override == Team.RosterOverride.OPEN and (
        team.roster_open_until is None or now < team.roster_open_until
    ):
        until = f" until {when(team.roster_open_until)}" if team.roster_open_until else ""
        return True, f"The organizers have reopened your roster{until}."
    if team.state.roster_locked:
        return False, (
            f"The roster is locked because the team is {team.state.label_for_team.lower()}. "
            "Contact the organizers to change it."
        )
    deadline = team_rules_mod.team_rules(team).roster_deadline
    if deadline and now >= deadline:
        return False, f"The roster deadline passed on {when(deadline)}. Contact the organizers to change it."
    if deadline:
        return True, f"You can change the roster until {when(deadline)}."
    return True, ""


def can_edit_roster(user, team):
    if can_manage_team(user, team):
        return True
    return member_role_for(user, team) is not None and roster_status(team)[0]


@transaction.atomic
def set_roster_override(team, override, *, until=None, reason="", actor=None):
    """Region leaders reopen a team's roster until a date, lock it, or clear the override."""
    _lock_team(team)
    if actor and not can_manage_team(actor, team):
        raise PermissionDenied
    team.roster_override = override
    team.roster_open_until = until if override == Team.RosterOverride.OPEN else None
    team.save(update_fields=["roster_override", "roster_open_until", "updated_at"])
    if override == Team.RosterOverride.OPEN:
        until_text = f" until {timezone.localtime(until):%b %-d, %Y %-I:%M %p}" if until else ""
        message = f"Roster reopened{until_text}."
    elif override == Team.RosterOverride.LOCKED:
        message = "Roster locked."
    else:
        message = "Roster override cleared; the deadline applies again."
    if reason:
        message += f" Reason: {reason}"
    log_event("roster.override", message, team=team, actor=actor)
    recipients = [m.email for m in team.contacts if not m.declined_at]
    if recipients:
        notify(
            recipients,
            f"Roster update for team {team.team_id}",
            "roster_override",
            {
                "team": team,
                "message": message,
                "link": absolute_url(f"{reverse('teams:dashboard')}?team={team.team_id}"),
            },
        )


def check_roster(rules, students):
    """Enforce team size rules. `students` is [(is_alternate, student_status)], coach excluded."""
    students = list(students)
    competitors = sum(1 for alternate, _ in students if not alternate)
    alternates = len(students) - competitors
    graduates = sum(1 for _, status in students if status == TeamMember.StudentStatus.GRADUATE)
    if competitors > rules.max_members:
        raise TeamRuleError(f"A team can have at most {rules.max_members} competitors (members).")
    if alternates > rules.max_alternates:
        if rules.max_alternates == 0:
            raise TeamRuleError("This region doesn't allow alternates.")
        raise TeamRuleError(f"A team can have at most {rules.max_alternates} alternates.")
    if rules.max_graduates is not None and graduates > rules.max_graduates:
        raise TeamRuleError(f"A team can have at most {rules.max_graduates} graduate students.")


def roster_flags(team, *, exclude=None, extra=()):
    flags = [(m.is_alternate, m.student_status) for m in team.members.all()
             if m.kind != TeamMember.Kind.COACH and m.pk != exclude]
    return flags + list(extra)


def _check_coach_capacity(rules, count):
    """Let an incomplete roster recover one active coach at a time."""
    if count > rules.max_coaches:
        if rules.max_coaches == 0:
            raise TeamRuleError("This region doesn't have coaches on teams.")
        raise TeamRuleError(
            f"A team can have at most {rules.max_coaches} coach{'es' if rules.max_coaches != 1 else ''}."
        )


def check_coaches(rules, count):
    """Enforce both coach limits for a full registration."""
    _check_coach_capacity(rules, count)
    if count < rules.min_coaches:
        raise TeamRuleError(
            f"A team needs at least {rules.min_coaches} coach{'es' if rules.min_coaches != 1 else ''}."
        )


def can_change_coach(user, team, coach=None):
    """Teams can replace a coach who hasn't accepted yet; staff always can."""
    if can_manage_team(user, team):
        return True
    coach = coach or team.coach
    return can_edit_roster(user, team) and not (coach and coach.is_verified)


def can_add_coach(user, team):
    rules = team_rules_mod.team_rules(team)
    return can_edit_roster(user, team) and len(team.active_coaches) < rules.max_coaches


def can_remove_coach(user, team, coach):
    """Teams can remove a coach who hasn't accepted, if enough coaches remain; staff any."""
    if not can_edit_roster(user, team):
        return False
    if coach.declined_at:
        return True
    if not can_manage_team(user, team) and coach.is_verified:
        return False
    return len(team.active_coaches) - 1 >= team_rules_mod.team_rules(team).min_coaches


def coach_rows(user, team):
    """[(coach, can_change, can_remove)] for the roster table."""
    return [
        (c, can_change_coach(user, team, c), can_remove_coach(user, team, c)) for c in team.coaches
    ]


@transaction.atomic
def add_member(team, *, full_name, email, presentation_role=None, answers=None,
               is_alternate=False, student_status="", actor=None, via_join_link=False):
    code = team.join_code
    _lock_team(team, actor)
    if via_join_link:
        if not code or team.join_code != code:
            raise TeamRuleError("This join link is no longer active.")
        if not roster_status(team)[0]:
            raise TeamRuleError("This team's roster is closed, so new members can't join right now.")
    email = email.strip().lower()
    check_roster(team_rules_mod.team_rules(team), roster_flags(team, extra=[(is_alternate, student_status)]))
    _check_new_email(team, email)
    member = TeamMember.objects.create(
        team=team,
        kind=TeamMember.Kind.MEMBER,
        full_name=full_name.strip(),
        email=email,
        presentation_role=presentation_role,
        answers=answers or {},
        is_alternate=is_alternate,
        student_status=student_status,
    )
    log_event("roster.added", f"Added {member.full_name} ({email}).", team=team, actor=actor)
    if via_join_link:
        log_event("roster.joined", f"{member.full_name} joined using the team's join link.", team=team)
    send_verification(member, actor=actor)
    return member


@transaction.atomic
def update_member(member, *, full_name, email, presentation_role=KEEP, answers=None,
                  is_alternate=None, student_status=None, actor=None):
    """Change a person's details. Arguments left out (None, or KEEP for the role) keep their value."""
    _lock_member(member, actor)
    email = email.strip().lower()
    team = member.team
    if member.kind == TeamMember.Kind.CAPTAIN:
        is_alternate = False  # the captain always competes
    is_alternate = member.is_alternate if is_alternate is None else is_alternate
    student_status = member.student_status if student_status is None else student_status
    if presentation_role is KEEP:
        presentation_role = member.presentation_role
    if member.kind != TeamMember.Kind.COACH and (
        is_alternate != member.is_alternate or student_status != member.student_status
    ):
        check_roster(
            team_rules_mod.team_rules(team),
            roster_flags(team, exclude=member.pk, extra=[(is_alternate, student_status)]),
        )
    if email != member.email:
        if member.can_log_in:
            raise TeamRuleError(
                "The captain's and coach's emails are their logins. Change the coach "
                "instead, or ask staff to update the captain."
            )
        _check_new_email(team, email)
    changes = []
    if member.full_name != full_name.strip():
        changes.append(f"name {member.full_name!r} → {full_name.strip()!r}")
    if member.email != email:
        changes.append(f"email {member.email} → {email}")
    if member.presentation_role != presentation_role:
        changes.append(f"role {member.presentation_role or '—'} → {presentation_role or '—'}")
    if member.kind != TeamMember.Kind.COACH:
        if is_alternate != member.is_alternate:
            changes.append("now an alternate" if is_alternate else "now a competitor")
        if student_status != member.student_status:
            label = TeamMember.StudentStatus(student_status).label.lower() if student_status else "no status"
            changes.append(f"now {label}")
        member.is_alternate, member.student_status = is_alternate, student_status
    if answers is not None and answers != member.answers:
        # Labels only: answers may be sensitive and the timeline is visible to Viewers.
        changed = changed_labels(member.answers, answers, custom_fields.person_questions(region=custom_fields.ALL_REGIONS))
        changes.append("answered " + ", ".join(changed) if changed else "answers")
        member.answers = answers
    new_address = member.email != email
    member.full_name, member.email, member.presentation_role = (
        full_name.strip(),
        email,
        presentation_role,
    )
    if new_address:
        # Verification was for the old address; the new one has to be confirmed.
        member.email_verified_at = None
        member.invited_at = None
    member.save()
    if new_address:
        send_verification(member, actor=actor)
    if changes:
        log_event(
            "roster.updated",
            f"Updated {member.full_name}: " + "; ".join(changes) + ".",
            team=team,
            actor=actor,
        )
    return member


def changed_labels(old, new, question_list):
    return [q.label.lower() for q in question_list if (old or {}).get(q.key) != (new or {}).get(q.key)]


@transaction.atomic
def update_team_answers(team, answers, *, actor=None):
    _lock_team(team, actor)
    if answers == team.answers:
        return
    changed = changed_labels(team.answers, answers, custom_fields.team_questions(region=custom_fields.ALL_REGIONS))
    team.answers = answers
    team.save(update_fields=["answers", "updated_at"])
    log_event(
        "team.updated",
        "Updated team details: " + (", ".join(changed) or "answers") + ".",
        team=team,
        actor=actor,
    )


@transaction.atomic
def remove_member(member, *, actor=None):
    _lock_member(member, actor)
    if member.kind != TeamMember.Kind.MEMBER:
        raise TeamRuleError("The captain and coaches can't be removed from the roster here.")
    log_event(
        "roster.removed",
        f"Removed {member.full_name} ({member.email}).",
        team=member.team,
        actor=actor,
    )
    member.delete()


@transaction.atomic
def add_coach(team, *, full_name, email, actor=None):
    _lock_team(team, actor)
    email = email.strip().lower()
    _check_coach_capacity(team_rules_mod.team_rules(team), len(team.active_coaches) + 1)
    _check_new_email(team, email, as_coach=True)
    coach = TeamMember.objects.create(
        team=team, kind=TeamMember.Kind.COACH, full_name=full_name.strip(), email=email
    )
    log_event("coach.added", f"Added coach {coach.full_name} ({email}).", team=team, actor=actor)
    send_coach_invite(coach, actor=actor)
    return coach


@transaction.atomic
def remove_coach(coach, *, actor=None):
    _lock_member(coach, actor)
    team = coach.team
    if actor and not can_remove_coach(actor, team, coach):
        raise PermissionDenied
    if coach.kind != TeamMember.Kind.COACH:
        raise TeamRuleError("That person isn't a coach.")
    if not coach.declined_at:
        remaining = len([c for c in team.active_coaches if c.pk != coach.pk])
        rules = team_rules_mod.team_rules(team)
        if remaining < rules.min_coaches:
            raise TeamRuleError(
                f"A team needs at least {rules.min_coaches} coach{'es' if rules.min_coaches != 1 else ''}. "
                "Use Change instead to replace this one."
            )
    log_event("coach.removed", f"Removed coach {coach.full_name} ({coach.email}).", team=team, actor=actor)
    coach.delete()
    notify_if_ready(Team.objects.get(pk=team.pk))


@transaction.atomic
def change_coach(team, *, full_name, email, old=None, actor=None):
    """Replace a coach (the first one unless `old` is given) and invite the new one."""
    email = email.strip().lower()
    _lock_team(team, actor)
    if old is not None:
        old = team.members.filter(pk=old.pk, kind=TeamMember.Kind.COACH).first()
        if old is None:
            raise TeamRuleError("That coach is no longer on the team.")
    else:
        old = team.coach
    if actor and not can_change_coach(actor, team, old):
        raise PermissionDenied
    if not old or old.declined_at:
        _check_coach_capacity(team_rules_mod.team_rules(team), len(team.active_coaches) + 1)
    if old and old.email == email:
        raise TeamRuleError("That's already the coach's email.")
    _check_new_email(team, email, as_coach=True)
    if old:
        old.delete()
    try:
        coach = TeamMember.objects.create(
            team=team, kind=TeamMember.Kind.COACH, full_name=full_name.strip(), email=email
        )
    except IntegrityError as exc:
        raise TeamRuleError("Could not change the coach. Please try again.") from exc
    team.ready_notified_at = None
    team.save(update_fields=["ready_notified_at"])
    log_event(
        "coach.changed",
        f"Coach changed from {old.email if old else '—'} to {email}.",
        team=team,
        actor=actor,
    )
    send_coach_invite(coach, actor=actor)
    return coach


@transaction.atomic
def change_captain(team, *, actor, member=None, full_name="", email="", keep_old=True):
    """Staff replace the captain with someone on the roster (`member`) or a new person.

    The current captain stays on the roster as a team member, or leaves the team. A new
    captain without an account gets the captain invitation to set one up."""
    _lock_team(team, actor)
    if actor is not None and not can_manage_team(actor, team):
        raise PermissionDenied
    old = team.members.filter(kind=TeamMember.Kind.CAPTAIN).first()
    rules = team_rules_mod.team_rules(team)
    if member is not None:
        member = team.members.filter(pk=member.pk, kind=TeamMember.Kind.MEMBER).first()
        if member is None:
            raise TeamRuleError("That person is no longer a team member on the roster.")
        if not keep_old and old is not None:
            check_roster(rules, roster_flags(team, exclude=old.pk))
    else:
        email = email.strip().lower()
        _check_new_email(team, email)
        extra = [(False, "")] if (keep_old and old is not None) else []
        check_roster(rules, roster_flags(team, exclude=None if keep_old else getattr(old, "pk", None), extra=extra))

    if old is not None:
        if keep_old:
            old.kind = TeamMember.Kind.MEMBER
            old.save(update_fields=["kind"])
        else:
            old.delete()
    if member is not None:
        member.kind = TeamMember.Kind.CAPTAIN
        fields = ["kind"]
        if member.user_id is None and member.email_verified_at is not None:
            # A captain's verification is setting up their account, so they accept the invitation.
            member.email_verified_at = None
            fields.append("email_verified_at")
        member.save(update_fields=fields)
        captain = member
    else:
        try:
            captain = TeamMember.objects.create(
                team=team, kind=TeamMember.Kind.CAPTAIN, full_name=full_name.strip(), email=email,
            )
        except IntegrityError as exc:
            raise TeamRuleError("Could not change the captain. Please try again.") from exc
    team.ready_notified_at = None
    team.save(update_fields=["ready_notified_at"])
    if old is None:
        outcome = ""
    elif keep_old:
        outcome = f" {old.email} stays on the roster as a team member."
    else:
        outcome = f" {old.email} was removed from the team."
    log_event(
        "captain.changed",
        f"Captain changed from {old.email if old else '—'} to {captain.email}.{outcome}",
        team=team, actor=actor, kept_old=bool(old and keep_old), promoted=member is not None,
    )
    if captain.user_id is None:
        send_captain_invite(captain, actor=actor)
    elif not captain.is_verified:
        send_verification(captain, actor=actor)
    notify_if_ready(team)
    return captain


# Join links ----------------------------------------------------------------------


@transaction.atomic
def set_join_link(team, *, enabled, actor=None):
    """Turn the team's private join link on (a fresh one each time) or off."""
    _lock_team(team, actor)
    team.join_code = uuid.uuid4() if enabled else None
    team.save(update_fields=["join_code", "updated_at"])
    if enabled:
        log_event("roster.join_link", "Created a new member join link. Older links stop working.", team=team, actor=actor)
    else:
        log_event("roster.join_link", "Turned off the member join link.", team=team, actor=actor)


def team_for_join_code(code):
    return (
        Team.objects.select_related("season", "state", "region")
        .prefetch_related("members")
        .filter(join_code=code)
        .first()
    )


# Checklist & transitions ---------------------------------------------------


def checklist(team):
    rules = team_rules_mod.team_rules(team)
    captain, coaches = team.captain, team.active_coaches
    count = sum(1 for m in team.roster if not m.is_alternate)
    items = [("captain", "Captain email verification", bool(captain and captain.is_verified))]
    if len(coaches) < rules.min_coaches:
        items.append(("coach", f"Coaches: {len(coaches)} (minimum {rules.min_coaches})", False))
    elif coaches:
        verified = sum(1 for c in coaches if c.is_verified)
        label = "Coach email verification" if len(coaches) == 1 else f"Coach emails verified ({verified} of {len(coaches)})"
        items.append(("invite", label, verified == len(coaches)))
    items.append(("roster", f"Competitors: {count} (minimum {rules.min_members})", count >= rules.min_members))
    if CustomField.objects.for_region(team.region_id).filter(active=True, required=True).exists():
        missing = custom_fields.missing_for_team(team)
        label = "Registration questions"
        if missing:
            label += f" ({len(missing)} missing: {', '.join(missing[:3])}{'…' if len(missing) > 3 else ''})"
        items.append(("questions", label, not missing))
    from documents.services import has_registration_documents, missing_required  # documents builds on teams

    if has_registration_documents(team):
        missing_docs = missing_required(team)
        label = "Required documents"
        if missing_docs:
            names = ", ".join(s.label for s in missing_docs[:3])
            label += f" ({len(missing_docs)} missing or rejected: {names}{'…' if len(missing_docs) > 3 else ''})"
        items.append(("documents", label, not missing_docs))
    items.append(("payment", f"Payment: {team.get_payment_status_display()}", team.is_paid))
    return items


def can_move_team(user, team, region=None):
    """Moving teams between regions (e.g. to Nationals) is for Administrators of both regions."""
    return has_role(user, Role.ADMINISTRATOR, team.region) and (
        region is None or has_role(user, Role.ADMINISTRATOR, region)
    )


@transaction.atomic
def move_team(team, region, *, actor, note="", notify_team=False):
    """Move a team to another region, e.g. a regional winner to Nationals. Returns False if already there."""
    _lock_team(team)
    if not can_move_team(actor, team, region):
        raise PermissionDenied
    if not region.active:
        raise TeamRuleError(f"{region} is turned off.")
    if team.region_id == region.pk:
        return False
    old = team.region
    team.region = region
    team.save(update_fields=["region", "updated_at"])
    note = note.strip()
    log_event(
        "team.moved", f"Moved from {old} to {region}." + (f" Note: {note}" if note else ""),
        team=team, actor=actor, from_region=old.pk, to_region=region.pk,
    )
    if notify_team:
        recipients = sorted({m.email for m in team.contacts if not m.declined_at})
        if recipients:
            notify(
                recipients,
                f"Team {team.team_id} moved to {region}",
                "team_moved",
                {"team": team, "old_region": old, "region": region, "note": note,
                 "link": absolute_url(f"{reverse('teams:dashboard')}?team={team.team_id}")},
            )
    return True


def set_payment(team, status, *, amount=None, reference=None, actor=None):
    """Staff record a payment change. None for amount/reference keeps the current value."""
    changes = []
    if status != team.payment_status:
        old = team.get_payment_status_display()
        team.payment_status = status
        changes.append(f"Payment: {old} → {team.get_payment_status_display()}")
    for attr, label, value in (("payment_amount", "Amount", amount), ("payment_reference", "Reference", reference)):
        if value is not None and value != (old := getattr(team, attr)):
            changes.append(f"{label}: {old or '—'} → {value or '—'}")
            setattr(team, attr, value)
    if not changes:
        return False
    team.save(update_fields=["payment_status", "payment_amount", "payment_reference", "updated_at"])
    log_event("team.updated", "Updated " + "; ".join(changes) + ".", team=team, actor=actor)
    return True


def transition_to(team, to_state, user):
    """The transition this user may use to move the team to `to_state`, or None."""
    for transition in available_transitions(team, user):
        if transition.to_state_id == to_state.pk:
            return transition
    return None


def transition_warnings(team, transition):
    warnings = []
    if transition.check_verified and not all_verified(team):
        warnings.append("The captain and coaches haven't all verified their emails.")
    if transition.check_payment and not team.is_paid:
        warnings.append(f"Payment is {team.get_payment_status_display()}, not Paid or Waived.")
    competitors = sum(1 for m in team.roster if not m.is_alternate)
    if transition.check_roster and competitors < team_rules_mod.team_rules(team).min_members:
        warnings.append("The roster is below the minimum size.")
    return warnings


def available_transitions(team, user):
    transitions = TeamTransition.objects.filter(from_state=team.state).select_related("to_state")
    allowed = []
    for t in transitions:
        role = Role.ADMINISTRATOR if t.min_role == t.MinRole.ADMINISTRATOR else Role.ORGANIZER
        if has_role(user, role, team.region):
            allowed.append(t)
    return allowed


@transaction.atomic
def apply_transition(team, transition, *, actor, reason="", override=False):
    """Move a team to a new state. Returns the warnings that were overridden.

    Unmet checks don't block outright (approval is always a human call), but
    the actor has to acknowledge them and give a reason.
    """
    _lock_team(team)
    if transition.from_state_id != team.state_id:
        raise TeamRuleError("The team's state changed since you loaded the page.")
    transition = next((current for current in available_transitions(team, actor) if current == transition), None)
    if transition is None:
        raise TeamRuleError("You can't make that change.")
    reason = reason.strip()
    warnings = transition_warnings(team, transition)
    if warnings and not override:
        raise TeamRuleError("Confirm the warnings to continue: " + " ".join(warnings))
    if (transition.require_reason or warnings) and not reason:
        raise TeamRuleError("A reason is required for this change.")

    if transition.to_state.blocks_emails and not team.state.blocks_emails:
        # Re-activating an archived team: its people must not have joined
        # another team in the meantime.
        for member in team.members.filter(declined_at__isnull=True):
            ensure_email_available(
                member.email, team.season, exclude_team=team, as_coach=member.kind == TeamMember.Kind.COACH
            )

    old_state = team.state
    team.state = transition.to_state
    team.save(update_fields=["state", "updated_at"])
    message = f"State changed from {old_state} to {team.state} ({transition.label})."
    if reason:
        message += f" Reason: {reason}"
    log_event(
        "team.state_changed",
        message,
        team=team,
        actor=actor,
        from_state=old_state.slug,
        to_state=team.state.slug,
        overridden_warnings=warnings,
    )
    if transition.notify_team:
        recipients = [m.email for m in team.contacts if m.is_verified]
        if recipients:
            notify(
                recipients,
                f"Team {team.team_id} is now {team.state.label_for_team}",
                "state_changed",
                {"team": team, "state": team.state, "link": absolute_url(reverse("teams:dashboard"))},
            )
    return warnings


# Queries -----------------------------------------------------------------------


def teams_for_user(user):
    """Teams this person can log in to as captain or coach, newest first."""
    return (
        Team.objects.filter(
            members__user=user,
            members__kind__in=[TeamMember.Kind.COACH, TeamMember.Kind.CAPTAIN],
        )
        .select_related("season", "state", "region")
        .distinct()
        .order_by("-season__name", "-state__blocks_emails", "-created_at")
    )


def teams_visible_to(user):
    """Team queryset limited to the regions the user's Viewer role covers."""
    scope = region_scope(user, Role.VIEWER)
    teams = Team.objects.select_related("season", "state", "region")
    if scope is ALL_REGIONS:
        return teams
    return teams.filter(region_id__in=scope)
