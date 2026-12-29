import re
from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Season(models.Model):
    """A competition year. Teams and the email-uniqueness rule are per season."""

    name = models.CharField(max_length=50, unique=True, help_text="e.g. 2026–2027")
    code = models.CharField(
        max_length=6,
        unique=True,
        help_text="2 to 6 letters or numbers, used in Team IDs: CD27 gives CCD27-XXXXX.",
    )
    is_current = models.BooleanField(
        default=False, help_text="The season new registrations go into."
    )
    registration_open = models.BooleanField(default=False)

    class Meta:
        ordering = ["-name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_current"],
                condition=Q(is_current=True),
                name="one_current_season",
            )
        ]

    def __str__(self):
        return self.name

    @property
    def has_valid_code(self):
        return (
            isinstance(self.code, str)
            and 2 <= len(self.code) <= 6
            and self.code.isascii()
            and self.code.isalnum()
        )

    @property
    def can_register(self):
        return self.is_current and self.registration_open and self.has_valid_code

    def clean_fields(self, exclude=None):
        super().clean_fields(exclude=exclude)
        if (exclude and "code" in exclude) or self.has_valid_code:
            return
        # Keep historical codes, but don't allow assigning a new invalid code.
        if not self._state.adding and type(self).objects.filter(pk=self.pk, code=self.code).exists():
            return
        raise ValidationError({"code": "Use 2 to 6 letters (A–Z) or numbers (0–9)."})

    @classmethod
    def current(cls):
        return cls.objects.filter(is_current=True).first()


def region_code(name):
    """A UUID hashed from the region's name (UUIDv5), salted with the site's
    secret key so the links can't be worked out from the region names."""
    import uuid

    from django.conf import settings

    namespace = uuid.uuid5(uuid.NAMESPACE_URL, "region-registration:" + settings.SECRET_KEY)
    return uuid.uuid5(namespace, name.strip().lower())


class Region(models.Model):
    name = models.CharField(max_length=100, unique=True)
    code = models.SlugField(max_length=30, unique=True)
    order = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)
    selectable_at_registration = models.BooleanField(
        default=True,
        help_text="Teams can pick this as their home region. Turn off for Nationals.",
    )
    states = models.CharField(
        max_length=200,
        blank=True,
        help_text="Two-letter state codes whose schools belong here, e.g. WA, OR, ID. "
        "Registration suggests the region from the school's state.",
    )
    registration_code = models.UUIDField(
        unique=True,
        null=True,
        editable=False,
        help_text="Opaque code in the region's registration link. Made from the region's name "
        "when the region is created, and kept if the region is renamed.",
    )

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.registration_code is None:
            self.registration_code = region_code(self.name)
        super().save(*args, **kwargs)

    def clean(self):
        from .us_states import CODES, parse_codes

        unknown = [c for c in parse_codes(self.states) if c not in CODES]
        if unknown:
            raise ValidationError({"states": f"Not US state codes: {', '.join(unknown)}."})
        self.states = ", ".join(parse_codes(self.states))

    def registration_url(self):
        """Shareable link to team registration with this region already picked."""
        from django.urls import reverse

        return site_url() + reverse("teams:register_region", args=[self.registration_code])

    @property
    def state_codes(self):
        from .us_states import parse_codes

        return parse_codes(self.states)


class RegionScopedQuerySet(models.QuerySet):
    """For things that are for every region (no regions picked) or only for some."""

    def global_only(self):
        return self.filter(regions__isnull=True)

    def for_region(self, region):
        """Those for every region, plus those for `region`: a Region, an id, several, or
        ALL_REGIONS (None) for everything."""
        if region is None:
            return self.all()
        if isinstance(region, (list, tuple, set, frozenset)):
            ids = {getattr(r, "pk", r) for r in region}
        else:
            ids = {getattr(region, "pk", region)}
        matching = self.model.regions.through.objects.filter(region_id__in=ids)
        field = f"{self.model._meta.model_name}_id"
        return self.filter(Q(regions__isnull=True) | Q(pk__in=matching.values(field))).distinct()


class RegionScoped(models.Model):
    """Shared by registration questions and document types: blank regions means every region."""

    regions = models.ManyToManyField(
        Region, blank=True, related_name="+",
        help_text="Blank: every region. Otherwise only these regions' teams.",
    )

    objects = RegionScopedQuerySet.as_manager()

    class Meta:
        abstract = True

    @property
    def region_ids(self):
        return {r.pk for r in self.regions.all()}

    @property
    def is_global(self):
        return self.pk is None or not self.region_ids

    def applies_in(self, region):
        ids = self.region_ids
        return not ids or getattr(region, "pk", region) in ids

    @property
    def regions_label(self):
        names = [r.name for r in self.regions.all()]
        return ", ".join(sorted(names)) if names else "Every region"


class TeamState(models.Model):
    """One state in the configurable team lifecycle."""

    name = models.CharField(max_length=50, unique=True)
    slug = models.SlugField(max_length=50, unique=True)
    team_label = models.CharField(
        max_length=100,
        blank=True,
        help_text="What teams see for this state. Defaults to the name.",
    )
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default="#6b7280", help_text="Hex color.")
    order = models.PositiveIntegerField(default=0)
    is_initial = models.BooleanField(
        default=False, help_text="New registrations start in this state."
    )
    blocks_emails = models.BooleanField(
        default=True,
        help_text="People on a team in this state can't join another team this season.",
    )
    roster_locked = models.BooleanField(
        default=False,
        help_text="Teams can't edit their own roster in this state.",
    )

    class Meta:
        ordering = ["order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_initial"],
                condition=Q(is_initial=True),
                name="one_initial_team_state",
            )
        ]

    def __str__(self):
        return self.name

    @property
    def label_for_team(self):
        return self.team_label or self.name

    @classmethod
    def initial(cls):
        return cls.objects.get(is_initial=True)


class TeamTransition(models.Model):
    """An allowed move between two team states, with optional checks and effects."""

    class MinRole(models.TextChoices):
        ORGANIZER = "organizer", "Organizer"
        ADMINISTRATOR = "administrator", "Administrator"

    from_state = models.ForeignKey(
        TeamState, on_delete=models.CASCADE, related_name="transitions_out"
    )
    to_state = models.ForeignKey(
        TeamState, on_delete=models.CASCADE, related_name="transitions_in"
    )
    label = models.CharField(max_length=100, help_text="Button text, e.g. Approve.")
    min_role = models.CharField(
        max_length=20, choices=MinRole.choices, default=MinRole.ORGANIZER
    )
    require_reason = models.BooleanField(default=False)
    check_verified = models.BooleanField(
        default=False,
        help_text="Warn unless the captain and coach have both verified their emails.",
    )
    check_payment = models.BooleanField(
        default=False, help_text="Warn unless payment is Paid or Waived."
    )
    check_roster = models.BooleanField(
        default=False, help_text="Warn unless the roster has at least the minimum size."
    )
    notify_team = models.BooleanField(
        default=False, help_text="Email the coach and captain when this happens."
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["from_state__order", "order", "to_state__order"]
        constraints = [
            models.UniqueConstraint(
                fields=["from_state", "to_state"], name="unique_team_transition"
            )
        ]

    def __str__(self):
        return f"{self.from_state} → {self.to_state} ({self.label})"


class PresentationRole(models.Model):
    """Roles a team member can hold in the presentation/deposition."""

    name = models.CharField(max_length=100, unique=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class PaymentPage(models.Model):
    """Markdown payment instructions. A region-specific page wins over the default."""

    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="payment_pages")
    region = models.ForeignKey(
        Region,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text="Leave blank for the season's default page.",
    )
    amount = models.CharField(
        max_length=50, blank=True, help_text="Shown as {{amount}}, e.g. $150."
    )
    body = models.TextField(
        help_text=(
            "Markdown. Merge fields: {{team_id}}, {{school_name}}, {{amount}}, "
            "{{region}}, {{season}}."
        )
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["season", "region"], name="unique_payment_page"
            ),
            models.UniqueConstraint(
                fields=["season"],
                condition=Q(region__isnull=True),
                name="one_default_payment_page",
            ),
        ]

    def __str__(self):
        return f"{self.season} – {self.region or 'Default'}"

    @classmethod
    def for_team(cls, team):
        pages = cls.objects.filter(season=team.season)
        return pages.filter(region=team.region).first() or pages.filter(
            region__isnull=True
        ).first()


class EventCategory(models.Model):
    """Kinds of public event, e.g. Regional, Deadline, Info session.

    Categories marked as a competition type are also the types competitions pick from
    (Invitational, Qualifier, Wildcard, Regional, Nationals, Practice).
    """

    name = models.CharField(max_length=50, unique=True)
    color = models.CharField(max_length=7, default="#6b7280", help_text="Hex color.")
    order = models.PositiveIntegerField(default=0)
    is_competition_type = models.BooleanField(
        "Competition type", default=False,
        help_text="Offered as a type on competitions. Their calendar entries use this category.",
    )

    class Meta:
        ordering = ["order", "name"]
        verbose_name_plural = "event categories"

    def __str__(self):
        return self.name


class EventQuerySet(models.QuerySet):
    def published(self):
        """Public: published, and for a competition's entry, the competition isn't a draft."""
        return self.filter(is_published=True).exclude(competition__status="draft")

    def upcoming(self, now=None):
        """Events that haven't finished yet (multi-day events stay while running)."""
        now = now or timezone.now()
        return self.filter(
            Q(ends_at__gte=now) | Q(ends_at__isnull=True, starts_at__gte=now)
        ).order_by("starts_at")

    def past(self, now=None):
        now = now or timezone.now()
        return self.filter(
            Q(ends_at__lt=now) | Q(ends_at__isnull=True, starts_at__lt=now)
        ).order_by("-starts_at")


class Event(models.Model):
    """A public calendar entry: competitions, deadlines, info sessions.

    A competition's own entry (event.competition) takes its title, dates, category and
    regions from the competition; only the public text, link and visibility are set here.
    It stays off the public calendar while the competition is a draft.
    """

    title = models.CharField(max_length=200)
    category = models.ForeignKey(
        EventCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name="events"
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    all_day = models.BooleanField(default=False, help_text="Show dates only, no times.")
    location = models.CharField(
        max_length=200, blank=True, help_text="A venue, or 'Online'."
    )
    regions = models.ManyToManyField(
        Region, blank=True, related_name="events", help_text="Leave empty for all regions."
    )
    summary = models.CharField(
        max_length=300, blank=True, help_text="One or two sentences for the listing."
    )
    body = models.TextField(blank=True, help_text="Markdown, shown on the event's own page.")
    link_url = models.URLField(blank=True, help_text="Optional button, e.g. a sign-up form.")
    link_label = models.CharField(max_length=50, blank=True, default="More information")
    is_published = models.BooleanField(
        default=False, help_text="Visible on the public site."
    )
    is_featured = models.BooleanField(
        default=False, help_text="Also shown on the home page."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = EventQuerySet.as_manager()

    class Meta:
        ordering = ["starts_at"]

    def __str__(self):
        return f"{self.title} ({self.starts_at:%Y-%m-%d})"

    def clean(self):
        if self.ends_at and self.starts_at and self.ends_at < self.starts_at:
            raise ValidationError({"ends_at": "The end must be after the start."})

    @property
    def linked_competition(self):
        """The competition this is the calendar entry of, or None."""
        try:
            return self.competition
        except ObjectDoesNotExist:
            return None

    @property
    def is_public(self):
        """See EventQuerySet.published."""
        competition = self.linked_competition
        return self.is_published and (competition is None or competition.visible_to_teams)

    @property
    def is_multi_day(self):
        if not self.ends_at:
            return False
        local = timezone.localtime
        return local(self.ends_at).date() != local(self.starts_at).date()

    @property
    def is_happening(self):
        now = timezone.now()
        return self.starts_at <= now and (self.ends_at or self.starts_at) >= now


key_validator = RegexValidator(
    r"^[a-z][a-z0-9_]*$", "Use lowercase letters, numbers and underscores, starting with a letter."
)


class CustomField(RegionScoped):
    """An extra question on the registration forms, e.g. dietary restrictions.

    Answers live in a JSON `answers` dict on Team or TeamMember, keyed by `key`,
    so adding a question needs no migration and retiring one keeps old answers.
    """

    class AppliesTo(models.TextChoices):
        PERSON = "person", "Each person"
        TEAM = "team", "Once per team"

    class Type(models.TextChoices):
        TEXT = "text", "Short text"
        LONG_TEXT = "long_text", "Long text"
        YES_NO = "yes_no", "Yes / no"
        CHOICE = "choice", "Pick one"
        MULTI = "multi", "Pick any"
        NUMBER = "number", "Number"
        DATE = "date", "Date"

    CHOICE_TYPES = {Type.CHOICE, Type.MULTI}

    label = models.CharField(max_length=200, help_text="The question, e.g. Dietary restrictions.")
    key = models.CharField(
        max_length=50,
        unique=True,
        validators=[key_validator],
        help_text="Stored name for the answers and the CSV column, e.g. dietary. Can't be changed later.",
    )
    help_text = models.CharField(max_length=300, blank=True, help_text="Shown under the field.")
    applies_to = models.CharField(max_length=10, choices=AppliesTo.choices, default=AppliesTo.PERSON)
    field_type = models.CharField("Type", max_length=20, choices=Type.choices, default=Type.TEXT)
    choices = models.TextField(blank=True, help_text="For Pick one / Pick any: one option per line.")
    ask_coach = models.BooleanField(
        default=False, help_text="Person questions are asked of every player; tick to ask the coach too."
    )
    required = models.BooleanField(
        default=False,
        help_text="Must be answered on the team's forms. Missing answers show on the team's checklist.",
    )
    sensitive = models.BooleanField(
        default=False,
        help_text="Medical or similar. Viewers don't see the answers, in the portal or in exports.",
    )
    active = models.BooleanField(default=True, help_text="Turn off to stop asking. Answers are kept.")
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "registration question"

    def __str__(self):
        return self.label

    @property
    def choice_list(self):
        return [line.strip() for line in self.choices.splitlines() if line.strip()]

    def clean(self):
        if self.field_type in self.CHOICE_TYPES and not self.choice_list:
            raise ValidationError({"choices": "List at least one option, one per line."})
        if self.field_type not in self.CHOICE_TYPES:
            self.choices = ""  # e.g. left over from switching Pick any to Short text
        if self.applies_to == self.AppliesTo.TEAM and self.ask_coach:
            raise ValidationError({"ask_coach": "Only applies to person questions."})
        if self._state.adding:
            return
        original = type(self).objects.filter(pk=self.pk).values_list("field_type", "key").first()
        if not original:
            return
        old_type, key = original
        if old_type == self.field_type or (old_type, self.field_type) == (self.Type.TEXT, self.Type.LONG_TEXT):
            return
        from teams.models import Team, TeamMember

        # Questions may have changed scope since these answers were recorded.
        if any(model.objects.filter(answers__has_key=key).exists() for model in (Team, TeamMember)):
            raise ValidationError({
                "field_type": "This question already has answers. Turn it off and add a new "
                "question instead of changing its type."
            })


class RegionSchedule(models.Model):
    """A region's deadlines and team rules for one season. Set by region leaders.

    Blank rules fall back to the portal settings.
    """

    season = models.ForeignKey(Season, on_delete=models.CASCADE, related_name="region_schedules")
    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="schedules")
    registration_opens = models.DateTimeField(
        null=True, blank=True, help_text="Blank: open as soon as the season's registration opens."
    )
    registration_closes = models.DateTimeField(
        null=True, blank=True, help_text="New teams can't pick this region afterwards."
    )
    roster_deadline = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Teams can't change their roster, answers or documents afterwards. "
        "Blank: same as registration closes.",
    )
    min_members = models.PositiveIntegerField("Min competitors", null=True, blank=True)
    max_members = models.PositiveIntegerField(
        "Max competitors", null=True, blank=True, help_text="Including the captain."
    )
    max_alternates = models.PositiveIntegerField(null=True, blank=True)
    max_graduates = models.PositiveIntegerField(
        "Max graduate students", null=True, blank=True, help_text="Across competitors and alternates."
    )
    require_school_email = models.BooleanField(
        "Require school emails",
        null=True,
        blank=True,
        help_text="Students' emails must match the school email domains in the portal settings. "
        "Coaches can use any email. Blank: the portal default.",
    )
    min_coaches = models.PositiveIntegerField(
        null=True, blank=True, help_text="0 makes coaches optional."
    )
    max_coaches = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["season", "region__order", "region__name"]
        constraints = [
            models.UniqueConstraint(fields=["season", "region"], name="one_schedule_per_region_season")
        ]
        verbose_name = "region schedule"

    def __str__(self):
        return f"{self.region} · {self.season}"

    def clean(self):
        if self.registration_opens and self.registration_closes and self.registration_closes <= self.registration_opens:
            raise ValidationError({"registration_closes": "Must be after registration opens."})
        if self.min_members and self.max_members and self.min_members > self.max_members:
            raise ValidationError({"min_members": "Can't be more than the maximum."})
        if (self.min_coaches is not None and self.max_coaches is not None
                and self.min_coaches > self.max_coaches):
            raise ValidationError({"min_coaches": "Can't be more than the maximum."})


def default_privacy_policy():
    return (Path(__file__).parent / "defaults" / "privacy_policy.md").read_text()


# A domain or a pattern like *.edu: letters, digits, hyphens, dots and *.
SCHOOL_DOMAIN = re.compile(r"[a-z0-9*]([a-z0-9*-]*[a-z0-9*])?(\.[a-z0-9*]([a-z0-9*-]*[a-z0-9*])?)+")


class PortalSettings(models.Model):
    """Singleton for settings admins change without a deploy."""

    # Team rules. Defaults for every region; a region schedule can override them.
    max_team_members = models.PositiveIntegerField(
        "Max competitors", default=8, help_text="Including the captain; not the coach or alternates."
    )
    min_team_members = models.PositiveIntegerField(
        "Min competitors", default=1, help_text="Used by the roster check on transitions."
    )
    max_alternates = models.PositiveIntegerField(default=4, help_text="0 means no alternates.")
    max_graduates = models.PositiveIntegerField(
        "Max graduate students",
        default=2,
        null=True,
        blank=True,
        help_text="Across competitors and alternates. Blank means no limit.",
    )
    require_school_email = models.BooleanField(
        "Require school emails",
        default=False,
        help_text="Default for every region: students' emails must match the domains below. "
        "Coaches can use any email.",
    )
    school_email_domains = models.TextField(
        blank=True,
        default="*.edu",
        help_text="Domains that count as school emails, separated by spaces or new lines. "
        "* matches anything, e.g. *.edu or *.k12.ca.us.",
    )
    min_coaches = models.PositiveIntegerField(default=1, help_text="0 makes coaches optional.")
    max_coaches = models.PositiveIntegerField(default=2)
    staff_notification_email = models.EmailField(
        blank=True, help_text="Gets an email when a team is ready for review."
    )
    home_intro = models.TextField(
        "Home page intro",
        blank=True,
        default=(
            "Welcome to the Competition Registration Portal. If you have a direct registration "
            "link, please use it, otherwise team captains can begin registration for their team. "
            "Further information may be requested once initial registration is processed. "
            "Ensure you're using valid email addresses to complete registration."
        ),
        help_text="Markdown shown under the site name on the home page. {{season}} becomes the "
        "current season's name. Blank shows nothing.",
    )
    organization_name = models.CharField(
        max_length=200,
        default="the competition organizers",
        help_text="Who runs the portal, as named in the privacy policy.",
    )
    privacy_contact_email = models.EmailField(
        blank=True,
        help_text="Where people send privacy requests (access, correction, deletion). "
        "Shown in the privacy policy.",
    )
    privacy_policy = models.TextField(
        blank=True,
        default=default_privacy_policy,
        help_text="Markdown for /privacy/. {{organization}}, {{contact}}, {{site}} and {{updated}} "
        "are filled in. Have someone with legal knowledge review it for your organization.",
    )
    privacy_policy_updated = models.DateField(
        "Privacy policy last updated", default=date.today,
        help_text="Change this whenever you change the policy.",
    )
    events_page_title = models.CharField(max_length=100, default="Upcoming events")
    events_intro = models.TextField(
        blank=True, help_text="Markdown shown at the top of the public events page."
    )
    home_events_count = models.PositiveIntegerField(
        default=3,
        help_text="How many featured upcoming events the home page shows. 0 hides the section.",
    )
    base_url = models.URLField(
        "Base URL",
        blank=True,
        help_text="Where links in emails and on the site point, e.g. https://registration.ccdc.io. "
        "Its hostname must be one the portal answers on. Blank uses the server's SITE_URL.",
    )

    class Meta:
        verbose_name = "portal settings"
        verbose_name_plural = "portal settings"

    def __str__(self):
        return "Portal settings"

    def clean(self):
        from urllib.parse import urlsplit

        from django.http.request import validate_host

        bad = [d for d in self.school_email_patterns if not SCHOOL_DOMAIN.fullmatch(d)]
        if bad:
            raise ValidationError({"school_email_domains": f"Not a domain: {', '.join(bad)}. Use e.g. *.edu."})
        self.school_email_domains = "\n".join(self.school_email_patterns)
        if self.require_school_email and not self.school_email_patterns:
            raise ValidationError({"school_email_domains": "List at least one domain to require school emails."})

        self.base_url = self.base_url.strip().rstrip("/")
        if not self.base_url:
            return
        parts = urlsplit(self.base_url)
        if parts.path or parts.query or parts.fragment:
            raise ValidationError({"base_url": "Just the scheme and hostname, e.g. https://registration.ccdc.io."})
        if not validate_host(parts.hostname or "", settings.ALLOWED_HOSTS):
            raise ValidationError({"base_url": f"The portal doesn't answer on {parts.hostname}. Allowed hostnames: "
                                               f"{', '.join(settings.ALLOWED_HOSTS)} (DJANGO_ALLOWED_HOSTS)."})

    @property
    def school_email_patterns(self):
        return tuple(dict.fromkeys(self.school_email_domains.lower().split()))

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def save(self, *args, **kwargs):
        from django.core.cache import cache

        super().save(*args, **kwargs)
        cache.delete(BASE_URL_CACHE_KEY)


BASE_URL_CACHE_KEY = "portal-base-url"


def site_url():
    """The base of every absolute link: Portal settings' Base URL, else SITE_URL. No trailing slash.

    The setting is cached (PortalSettings.save clears it), so building many links doesn't query each time.
    """
    from django.core.cache import cache

    base = cache.get(BASE_URL_CACHE_KEY)
    if base is None:
        base = PortalSettings.load().base_url
        cache.set(BASE_URL_CACHE_KEY, base, 300)
    return (base or settings.SITE_URL).rstrip("/")


class AuditEvent(models.Model):
    """Append-only log. Team events make up the team timeline.

    Deleting a team or user leaves its events exactly as they were. The links have no database
    constraint, so they keep the deleted row's id; team_label still says which team it was.
    """

    team = models.ForeignKey(
        "teams.Team",
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        null=True,
        blank=True,
        related_name="events",
    )
    # The team as it was named when the event was logged, e.g. "CCD27-GQDXH – Example High".
    team_label = models.CharField(max_length=250, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        null=True,
        blank=True,
        related_name="+",
    )
    kind = models.CharField(max_length=50, db_index=True)
    message = models.TextField()
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.kind}"


def log_event(kind, message, *, team=None, actor=None, **data):
    if actor is not None and not getattr(actor, "is_authenticated", False):
        actor = None
    return AuditEvent.objects.create(
        team=team, team_label=str(team) if team is not None else "",
        actor=actor, kind=kind, message=message, data=data,
    )


class EmailLog(models.Model):
    """Every system email the portal tried to send, and whether the mail server accepted it.

    Accepted means handed to the mail server (e.g. SendGrid); delivery to the inbox happens after.
    """

    class Status(models.TextChoices):
        SENT = "sent", "Accepted by the mail server"
        FAILED = "failed", "Failed"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    to = models.TextField(help_text="Recipients, comma-separated.")
    subject = models.CharField(max_length=300)
    template = models.CharField(max_length=100, help_text="Which email it was, e.g. verify or reminder.")
    status = models.CharField(max_length=10, choices=Status.choices)
    error = models.TextField(blank=True)
    team = models.ForeignKey(
        "teams.Team", on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True, related_name="+",
    )
    team_label = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "email"
        verbose_name_plural = "email log"

    def __str__(self):
        return f"{self.subject} → {self.to}"
