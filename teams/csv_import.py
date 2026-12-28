"""Bulk team import from a CSV file, for organizers.

One row per person. Rows with the same `team` value make up one team (blank
`team` falls back to the school name). School and region only need to be on
one of a team's rows.
"""

from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q

from accounts.roles import Role, has_role
from core.csv_rows import YES, import_batch, read_rows
from core.models import Region, Season
from core.us_states import CODES, STATES

from . import services
from .models import Team, TeamMember
from .services import Registration, TeamRuleError

COLUMNS = ["team", "school_name", "school_city", "school_state", "region", "role", "name", "email", "student_status"]
REQUIRED = {"role", "name", "email"}
ROLES = {"captain", "coach", "member", "alternate"}
STATE_BY_NAME = {name.lower(): code for code, name in STATES}
PREVIEW_EXPIRED = "The preview does not match the current season. Check the file again before importing."
SCHOOL_NAME_LIMIT = Team._meta.get_field("school_name").max_length
SCHOOL_CITY_LIMIT = Team._meta.get_field("school_city").max_length
PERSON_NAME_LIMIT = TeamMember._meta.get_field("full_name").max_length
EMAIL_LIMIT = TeamMember._meta.get_field("email").max_length

TEMPLATE = (
    ",".join(COLUMNS) + "\n"
    "lincoln,Lincoln University,Portland,OR,Pacific Rim,captain,Robin Lee,robin@lincoln.edu,undergraduate\n"
    "lincoln,,,,,coach,Dr. Sam Park,spark@lincoln.edu,\n"
    "lincoln,,,,,member,Ana Ruiz,ana@lincoln.edu,graduate\n"
    "lincoln,,,,,alternate,Ben Ito,ben@lincoln.edu,\n"
)
STATUSES = {value.replace("_", "-"): value for value in TeamMember.StudentStatus.values}


def student_status(row):
    """The row's status value, "" for blank (they choose it themselves), or None if unknown.
    Files from before the status column have `graduate` (yes or blank)."""
    if "student_status" not in row and "graduate" in row:
        return TeamMember.StudentStatus.GRADUATE if row["graduate"].lower() in YES else ""
    value = row.get("student_status", "").strip().lower().replace("_", "-").replace(" ", "-")
    return STATUSES.get(value.removesuffix("-student")) if value else ""


@dataclass
class TeamResult:
    key: str
    lines: list = field(default_factory=list)
    school: str = ""
    region: object = None
    people: int = 0
    errors: list = field(default_factory=list)
    team: object = None

    @property
    def ok(self):
        return not self.errors


def read(text):
    """CSV text -> {team key: [(line number, row dict)]}, in file order."""
    groups = {}
    for line, row in read_rows(text, REQUIRED):
        key = row.get("team") or row.get("school_name") or f"(row {line})"
        groups.setdefault(key, []).append((line, row))
    return groups


def _first(rows, column):
    return next((row.get(column, "") for _, row in rows if row.get(column)), "")


def _region(value):
    if not value:
        return None
    return Region.objects.filter(Q(code__iexact=value) | Q(name__iexact=value), active=True).first()


def _state(value):
    value = value.strip()
    if value.upper() in CODES:
        return value.upper()
    return STATE_BY_NAME.get(value.lower())


def build(key, rows):
    """One team's rows -> (TeamResult, Registration or None)."""
    result = TeamResult(key=key, lines=[line for line, _ in rows], people=len(rows))
    errors = result.errors
    result.school = _first(rows, "school_name")
    if not result.school:
        errors.append("No school_name.")
    elif len(result.school) > SCHOOL_NAME_LIMIT:
        errors.append(f"School name must be at most {SCHOOL_NAME_LIMIT} characters.")
    city = _first(rows, "school_city")
    if len(city) > SCHOOL_CITY_LIMIT:
        errors.append(f"School city must be at most {SCHOOL_CITY_LIMIT} characters.")
    state_value = _first(rows, "school_state")
    state = _state(state_value) if state_value else ""
    if state is None:
        errors.append(f"Unknown state {state_value!r}; use a two-letter code like OR.")
    region_value = _first(rows, "region")
    result.region = _region(region_value)
    if result.region is None:
        errors.append(f"Unknown region {region_value!r}." if region_value else "No region.")

    captain = None
    coaches, members = [], []
    for line, row in rows:
        role = row.get("role", "").lower()
        name, email = row.get("name", ""), row.get("email", "").lower()
        if role not in ROLES:
            errors.append(f"Row {line}: role must be captain, coach, member or alternate.")
            continue
        if not name:
            errors.append(f"Row {line}: no name.")
        elif len(name) > PERSON_NAME_LIMIT:
            errors.append(f"Row {line}: name must be at most {PERSON_NAME_LIMIT} characters.")
        if len(email) > EMAIL_LIMIT:
            errors.append(f"Row {line}: email must be at most {EMAIL_LIMIT} characters.")
        else:
            try:
                validate_email(email)
            except ValidationError:
                errors.append(f"Row {line}: {email or 'blank'} isn't an email address.")
        status = student_status(row)
        if status is None:
            errors.append(f"Row {line}: student_status must be undergraduate, graduate, part-time or blank.")
        if role == "captain":
            if captain:
                errors.append(f"Row {line}: a second captain.")
            captain = (name, email, status)
        elif role == "coach":
            coaches.append((name, email))
        else:
            members.append((name, email, None, {}, role == "alternate", status))
    if captain is None:
        errors.append("No captain.")
    if errors:
        return result, None
    return result, Registration(
        school_name=result.school,
        school_city=city,
        school_state=state or "",
        region=result.region,
        captain_name=captain[0],
        captain_email=captain[1],
        captain_student_status=captain[2],
        coaches=tuple(coaches),
        members=tuple(members),
    )


def run(season, text, *, staff, commit=False, send_invites=True):
    """Check (and with `commit`, create) every team in the file.

    Teams with errors are skipped; the others are created. A preview runs the
    same checks, including clashes between teams in the file, then rolls back.
    """
    results = []
    candidates = []
    for key, rows in read(text).items():
        result, reg = build(key, rows)
        results.append(result)
        if result.region and not has_role(staff, Role.ORGANIZER, result.region):
            result.errors.insert(0, f"You can't add teams to {result.region}.")
        elif reg is not None:
            candidates.append((result, reg))

    current = Season.objects.filter(pk=season.pk, is_current=True)
    if not candidates:
        if not current.exists():
            raise TeamRuleError(PREVIEW_EXPIRED)
        return results

    with import_batch(commit=commit):
        # The season and regions may have closed during screening or while waiting.
        season = current.select_for_update().first()
        if season is None:
            raise TeamRuleError(PREVIEW_EXPIRED)
        region_ids = {reg.region.pk for _, reg in candidates}
        active_regions = set(
            Region.objects.select_for_update(no_key=True).filter(pk__in=region_ids, active=True)
            .order_by("pk").values_list("pk", flat=True)
        )
        for result, reg in candidates:
            if reg.region.pk not in active_regions:
                result.errors.append(f"{reg.region} is no longer available. Choose an active region.")
                continue
            try:
                team = services.register_team(season, reg, staff=staff, send_invites=commit and send_invites)
                if commit:
                    result.team = team
            except TeamRuleError as exc:
                result.errors.append(str(exc))
    return results
