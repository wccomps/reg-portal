from itertools import chain

from django import forms
from django.contrib.auth import password_validation
from django.utils.html import format_html

from core import custom_fields
from core.models import PresentationRole, Region
from core.us_states import STATES as US_STATES

from . import services
from .models import TeamMember

TEAM_MEMBER_EMAIL_MAX_LENGTH = TeamMember._meta.get_field("email").max_length

SCHOOL_REGISTERED = (
    "A team from this school is already registered this season. If you're on that team, "
    "ask its captain or coach to add you instead. Schools may register more than one team, "
    "each with its own captain."
)
STUDENT_STATUS_CHOICES = [("", "Choose…"), *TeamMember.StudentStatus.choices]


def student_status_field(**kwargs):
    return forms.ChoiceField(label="Student status", choices=STUDENT_STATUS_CHOICES, **kwargs)


def _check_passwords(form):
    password = form.cleaned_data.get("password")
    if not password:
        return
    confirm = form.cleaned_data.get("password_confirm")
    if confirm and password != confirm:
        form.add_error("password_confirm", "Passwords don't match.")
        return
    try:
        password_validation.validate_password(password)
    except forms.ValidationError as exc:
        form.add_error("password", exc)


class RegistrationForm(forms.Form):
    school_name = forms.CharField(max_length=200)
    school_city = forms.CharField(label="City", max_length=100)
    school_state = forms.ChoiceField(label="State", choices=[("", "Choose a state"), *US_STATES])
    region = forms.ModelChoiceField(
        queryset=Region.objects.none(),
        label="Regional",
        help_text="Picked from your school's state. Staff may adjust it when they review your registration.",
    )
    registering_as = forms.ChoiceField(
        label="I'm registering as", choices=[("captain", "Team captain"), ("coach", "Coach")],
        initial="captain", required=False, widget=forms.RadioSelect,
    )
    # The registrant: the captain, or a coach who then invites the captain (below).
    captain_name = forms.CharField(label="Your name", max_length=200)
    captain_email = forms.EmailField(label="Your email", max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH)
    captain_student_status = student_status_field(required=False)
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=password_validation.password_validators_help_text_html(),
    )
    password_confirm = forms.CharField(
        label="Confirm password",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    invite_captain_name = forms.CharField(label="Captain's name", max_length=200, required=False)
    invite_captain_email = forms.EmailField(
        label="Captain's email", max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH, required=False,
        help_text="We'll email them a link to set up their account. You can resend it from your team page.",
    )

    def __init__(self, *args, season=None, user=None, open_regions=None, login_url,
                 question_region=custom_fields.ALL_REGIONS, **kwargs):
        super().__init__(*args, **kwargs)
        self.season = season
        self.user = user
        self.login_url = login_url
        # Only regions whose registration window is open right now.
        self.region_rules = dict(open_regions or [])
        self.fields["region"].queryset = Region.objects.filter(
            id__in=[r.id for r in self.region_rules]
        )
        # State -> region ID, for suggesting the regional on the register page.
        self.state_regions = {
            code: region.id for region in self.region_rules for code in region.state_codes
        }
        # Fields the register page checks live as the user leaves them.
        for name in ("school_name", "captain_email"):
            self.fields[name].widget.attrs["data-check"] = name
        if user is not None:
            # Logged in: the account is already the captain.
            for name in ("captain_email", "password", "password_confirm"):
                del self.fields[name]
            self.fields["captain_name"].initial = user.full_name
        self.team_questions = custom_fields.team_questions(region=question_region)
        self.captain_questions = custom_fields.person_questions("captain", region=question_region)
        self.team_question_names = custom_fields.add_fields(self, self.team_questions, required=True)
        # A coach registering skips the captain's questions: the captain answers them on accepting.
        self.as_coach = self.is_bound and self.data.get("registering_as") == "coach"
        self.captain_question_names = custom_fields.add_fields(
            self, self.captain_questions, prefix="captain_", required=not self.as_coach
        )
        self.fields["captain_student_status"].required = not self.as_coach

    @property
    def team_question_fields(self):
        return [self[name] for name in self.team_question_names]

    @property
    def captain_question_fields(self):
        return [self[name] for name in self.captain_question_names]

    @property
    def team_answers(self):
        return custom_fields.collect(self.cleaned_data, self.team_questions)

    @property
    def captain_answers(self):
        if self.as_coach:
            return {}
        return custom_fields.collect(self.cleaned_data, self.captain_questions, prefix="captain_")

    def clean_captain_email(self):
        email = self.cleaned_data["captain_email"].strip().lower()
        problem = services.email_problem(email, self.season, as_captain=True, as_coach=self.as_coach)
        if problem == services.ACCOUNT_EXISTS:
            raise forms.ValidationError(
                format_html(
                    'An account already exists for this email. <a href="{}">Log in</a> '
                    "first, then register your team.",
                    self.login_url,
                ),
                code="registration_email_conflict",
            )
        if problem:
            raise forms.ValidationError(problem, code="registration_email_conflict")
        return email

    @property
    def captain_email_value(self):
        if self.user is not None:
            return self.user.email
        return self.cleaned_data.get("captain_email")

    def clean(self):
        data = super().clean()
        if self.user is not None:
            problem = services.email_problem(self.user.email, self.season, as_coach=self.as_coach)
            if problem:
                self.add_error(None, f"Your account can't register this team. {problem}")
        rules = self.region_rules.get(data.get("region"))
        if rules and not self.as_coach and self.captain_email_value:
            problem = services.school_email_problem(rules, self.captain_email_value)
            if problem:
                self.add_error("captain_email" if self.user is None else None, problem)
        if self.as_coach:
            for name in ("invite_captain_name", "invite_captain_email"):
                if not data.get(name):
                    self.add_error(name, "Enter the team captain's name and email.")
            invited = data.get("invite_captain_email", "").strip().lower()
            if invited:
                problem = services.email_problem(invited, self.season) or (
                    rules and services.school_email_problem(rules, invited)
                )
                if problem:
                    self.add_error("invite_captain_email", problem)
                elif invited == (self.captain_email_value or "").lower():
                    self.add_error("invite_captain_email", "The captain needs a different email from yours.")
        if self.user is None:
            _check_passwords(self)
        return data


class _PersonRowForm(forms.Form):
    def clean(self):
        data = super().clean()
        if bool(data.get("full_name")) != bool(data.get("email")) and not self.errors:
            raise forms.ValidationError("Enter both a name and an email, or leave both blank.")
        return data

    @property
    def is_blank(self):
        return not (self.cleaned_data.get("full_name") or self.cleaned_data.get("email"))


class MemberForm(_PersonRowForm):
    full_name = forms.CharField(label="Name", max_length=200, required=False)
    email = forms.EmailField(
        required=False,
        max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH,
        widget=forms.EmailInput(attrs={"data-check": "member_email"}),
    )
    presentation_role = forms.ModelChoiceField(
        queryset=PresentationRole.objects.all(), required=False, label="Presentation role"
    )
    is_alternate = forms.BooleanField(label="Alternate", required=False)
    student_status = student_status_field(required=False)

    def __init__(self, *args, require=False, questions=None, answers=None,
                 show_alternate=False, show_status=False, contact_only=False, **kwargs):
        """`contact_only`: just the name, email and alternate, for adding someone else. They
        give their own status and answers from their verification link."""
        super().__init__(*args, **kwargs)
        if not show_alternate:
            del self.fields["is_alternate"]
        if contact_only or not show_status:
            del self.fields["student_status"]
        if contact_only or not PresentationRole.objects.exists():
            del self.fields["presentation_role"]
        self.require = require
        if require:
            self.fields["full_name"].required = True
            self.fields["email"].required = True
            if "student_status" in self.fields:
                self.fields["student_status"].required = True
        # Registration questions for this person. Required ones are enforced in
        # clean(), so blank optional rows on the register page stay valid.
        if contact_only:
            questions = []
        elif questions is None:
            raise TypeError("Pass the questions for the team's region.")
        self.questions = questions
        self.answers = answers or {}
        self.question_names = custom_fields.add_fields(self, self.questions, self.answers)

    @property
    def question_fields(self):
        return [self[name] for name in self.question_names]

    def clean(self):
        data = super().clean()
        if self.require or not self.is_blank:
            for field in custom_fields.required_missing(data, self.questions):
                self.add_error(field, "This field is required.")
        return data

    @property
    def details(self):
        """The fields this form shows, for services.add_member / update_member."""
        details = {k: self.cleaned_data.get(k) for k in ("full_name", "email")}
        for name in ("presentation_role", "is_alternate", "student_status"):
            if name in self.fields:
                details[name] = self.cleaned_data.get(name)
        return details

    @property
    def collected_answers(self):
        return custom_fields.collect(self.cleaned_data, self.questions, self.answers)


class RequiredMemberForm(MemberForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, require=True, **kwargs)


class RegistrationCoachForm(_PersonRowForm):
    """A coach row on the register page. Blank rows are ignored."""

    full_name = forms.CharField(label="Coach's name", max_length=200, required=False)
    email = forms.EmailField(
        label="Coach's email",
        required=False,
        max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH,
        widget=forms.EmailInput(attrs={"data-check": "coach_email"}),
        help_text="We'll email them an invitation to confirm.",
    )


def check_member_emails(form, coaches, members):
    """Per-row errors for coach and member emails: taken this season, not a school email
    where the region requires one, or repeated on the form."""
    seen = {form.captain_email_value}
    rules = form.region_rules.get(form.cleaned_data.get("region"))
    ok = True
    for member in chain(coaches, members):
        value = member.cleaned_data.get("email")
        if not value:
            continue
        email = value.strip().lower()
        as_coach = isinstance(member, RegistrationCoachForm)
        problem = services.email_problem(email, form.season, as_coach=as_coach)
        if not problem and rules and not as_coach:
            problem = services.school_email_problem(rules, email)
        if problem:
            member.add_error("email", forms.ValidationError(problem, code="registration_email_conflict"))
            ok = False
        elif email in seen:
            member.add_error("email", forms.ValidationError(
                "This email is already used elsewhere on this form.", code="registration_duplicate"
            ))
            ok = False
        seen.add(email)
    return ok


class CoachForm(forms.Form):
    full_name = forms.CharField(label="Coach's name", max_length=200)
    email = forms.EmailField(label="Coach's email", max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH)


class AcceptInviteForm(forms.Form):
    full_name = forms.CharField(label="Your name", max_length=200)
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=password_validation.password_validators_help_text_html(),
    )
    password_confirm = forms.CharField(
        label="Confirm password", widget=forms.PasswordInput(attrs={"autocomplete": "new-password"})
    )

    student_status = student_status_field()
    field_order = ["full_name", "student_status", "password", "password_confirm"]

    def __init__(self, *args, region, needs_password=True, answers=None, kind="coach", ask_status=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.needs_password = needs_password
        if not needs_password:
            del self.fields["password"]
            del self.fields["password_confirm"]
        if not ask_status:
            del self.fields["student_status"]
        self.questions = custom_fields.person_questions(kind, region=region)
        self.answers = answers or {}
        custom_fields.add_fields(self, self.questions, self.answers, required=True)

    @property
    def collected_answers(self):
        return custom_fields.collect(self.cleaned_data, self.questions, self.answers)

    def clean(self):
        if self.needs_password:
            _check_passwords(self)
        return super().clean()


class TeamDetailsForm(forms.Form):
    """The team's answers to team registration questions."""

    def __init__(self, *args, team, **kwargs):
        super().__init__(*args, **kwargs)
        self.team = team
        self.questions = custom_fields.team_questions(region=team.region_id)
        custom_fields.add_fields(self, self.questions, team.answers, required=True)

    @property
    def collected_answers(self):
        return custom_fields.collect(self.cleaned_data, self.questions, self.team.answers)
