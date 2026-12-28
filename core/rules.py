"""Team rules and deadlines for a region in a season (RegionSchedule over PortalSettings)."""

from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase

from django.db.models import Q
from django.utils import timezone

from .models import PortalSettings, Region, RegionSchedule


@dataclass(frozen=True)
class Rules:
    min_members: int
    max_members: int
    max_alternates: int
    max_graduates: int | None
    min_coaches: int = 1
    max_coaches: int = 2
    registration_opens: datetime | None = None
    registration_closes: datetime | None = None
    roster_deadline: datetime | None = None
    # Domain patterns students' emails must match; empty allows any email.
    school_email_domains: tuple = ()

    @property
    def max_students(self):
        return self.max_members + self.max_alternates

    def summary(self):
        parts = [f"{self.max_members} competitors"]
        if self.max_alternates:
            parts.append(f"{self.max_alternates} alternates")
        if self.max_graduates is not None:
            parts.append(f"at most {self.max_graduates} graduate students")
        if self.school_email_domains:
            parts.append("school emails for students")
        parts.append(self.coach_summary())
        return ", ".join(parts)


    def is_school_email(self, email):
        if not self.school_email_domains:
            return True
        domain = (email or "").rpartition("@")[2].strip().lower()
        return any(fnmatchcase(domain, pattern) for pattern in self.school_email_domains)

    def coach_summary(self):
        if self.max_coaches == 0:
            return "no coaches"
        if self.min_coaches == 0:
            return f"coaches optional (up to {self.max_coaches})"
        if self.min_coaches == self.max_coaches:
            return f"{self.min_coaches} coach{'es' if self.min_coaches > 1 else ''}"
        return f"{self.min_coaches}–{self.max_coaches} coaches"


def _pick(value, default):
    return default if value is None else value


_LOOKUP = object()


def rules_for(season, region, *, schedule=_LOOKUP, portal=None):
    """Rules for a region in a season. Pass `schedule` (or None) to skip the lookup."""
    portal = portal or PortalSettings.load()
    if schedule is _LOOKUP:
        schedule = RegionSchedule.objects.filter(season=season, region=region).first()
    s = schedule
    return Rules(
        min_members=_pick(s and s.min_members, portal.min_team_members),
        max_members=_pick(s and s.max_members, portal.max_team_members),
        max_alternates=_pick(s and s.max_alternates, portal.max_alternates),
        max_graduates=_pick(s and s.max_graduates, portal.max_graduates),
        min_coaches=_pick(s and s.min_coaches, portal.min_coaches),
        max_coaches=max(_pick(s and s.max_coaches, portal.max_coaches),
                        _pick(s and s.min_coaches, portal.min_coaches)),
        registration_opens=s.registration_opens if s else None,
        registration_closes=s.registration_closes if s else None,
        roster_deadline=(s.roster_deadline or s.registration_closes) if s else None,
        school_email_domains=(
            portal.school_email_patterns
            if _pick(s and s.require_school_email, portal.require_school_email) else ()
        ),
    )


def team_rules(team):
    return rules_for(team.season, team.region)


def registration_open(rules, now=None):
    now = now or timezone.now()
    if rules.registration_opens and now < rules.registration_opens:
        return False
    if rules.registration_closes and now >= rules.registration_closes:
        return False
    return True


def _registration_regions():
    return Region.objects.filter(active=True, selectable_at_registration=True)


def registration_available(season):
    if season is None or not season.can_register:
        return False
    # A missing schedule means the region follows the season's open flag.
    now = timezone.now()
    closed = RegionSchedule.objects.filter(season=season).filter(
        Q(registration_opens__gt=now) | Q(registration_closes__lte=now)
    )
    return _registration_regions().exclude(pk__in=closed.values("region_id")).exists()


def open_regions(season, now=None):
    """[(region, rules)] teams can register into right now, in display order."""
    if season is None or not season.can_register:
        return []
    now = now or timezone.now()
    portal = PortalSettings.load()
    schedules = {s.region_id: s for s in RegionSchedule.objects.filter(season=season).order_by()}
    result = []
    for region in _registration_regions():
        rules = rules_for(season, region, schedule=schedules.get(region.id), portal=portal)
        if registration_open(rules, now):
            result.append((region, rules))
    return result
