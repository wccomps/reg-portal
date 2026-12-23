"""Registration questions (CustomField) as form fields, stored answers and display.

Form fields are named `cf_<key>` (with an optional prefix) and answers are
stored as JSON-friendly values: strings, lists of strings for Pick any.
"""

import datetime
from decimal import Decimal

from django import forms

from accounts.roles import ALL_REGIONS  # noqa: F401  every region's questions, e.g. for exports

from .models import CustomField

PREFIX = "cf_"
Type = CustomField.Type

YES_NO = {"": "—", "yes": "Yes", "no": "No"}


def questions(applies_to, *, region, kind=None, hide_sensitive=False):
    """Active questions for a team in `region`, or for a person of `kind` (coach/captain/member).

    Questions without a region are asked everywhere; a region's own only of its teams."""
    qs = CustomField.objects.for_region(region).filter(active=True, applies_to=applies_to)
    if applies_to == CustomField.AppliesTo.PERSON and kind == "coach":
        qs = qs.filter(ask_coach=True)
    if hide_sensitive:
        qs = qs.exclude(sensitive=True)
    return list(qs)


def question_regions():
    """{key: [region ids]} for the active questions only some regions ask."""
    regions = {}
    for key, region in CustomField.regions.through.objects.filter(customfield__active=True).values_list(
            "customfield__key", "region_id"):
        regions.setdefault(key, []).append(region)
    return {key: sorted(ids) for key, ids in regions.items()}


def team_questions(**kwargs):
    return questions(CustomField.AppliesTo.TEAM, **kwargs)


def person_questions(kind=None, **kwargs):
    return questions(CustomField.AppliesTo.PERSON, kind=kind, **kwargs)


def applies_to_member(question, member):
    return member.kind != "coach" or question.ask_coach


def form_field(question, *, required=False, admin=False):
    """A Django form field for one question; `admin` uses Unfold widgets."""
    kwargs = {"label": question.label, "help_text": question.help_text, "required": required}
    t = question.field_type
    options = [(c, c) for c in question.choice_list]
    if admin:
        from unfold import widgets as w

    if t == Type.LONG_TEXT:
        widget = w.UnfoldAdminTextareaWidget(attrs={"rows": 2}) if admin else forms.Textarea(attrs={"rows": 2})
        return forms.CharField(max_length=5000, widget=widget, **kwargs)
    if t == Type.YES_NO:
        return forms.ChoiceField(choices=YES_NO, widget=w.UnfoldAdminSelectWidget if admin else None, **kwargs)
    if t == Type.CHOICE:
        return forms.ChoiceField(
            choices=[("", "—"), *options], widget=w.UnfoldAdminSelectWidget if admin else None, **kwargs
        )
    if t == Type.MULTI:
        widget = w.UnfoldAdminCheckboxSelectMultipleWidget if admin else forms.CheckboxSelectMultiple
        return forms.MultipleChoiceField(choices=options, widget=widget, **kwargs)
    if t == Type.NUMBER:
        return forms.DecimalField(
            max_digits=12, decimal_places=4, widget=w.UnfoldAdminDecimalFieldWidget if admin else None, **kwargs
        )
    if t == Type.DATE:
        widget = w.UnfoldAdminSingleDateWidget if admin else forms.DateInput(attrs={"type": "date"})
        return forms.DateField(widget=widget, **kwargs)
    widget = w.UnfoldAdminTextInputWidget if admin else None
    return forms.CharField(max_length=500, widget=widget, **kwargs)


def field_name(question, prefix=""):
    return f"{prefix}{PREFIX}{question.key}"


def build_fields(question_list, answers=None, *, prefix="", required=False, admin=False):
    """{field name: form field} with each field's initial set from `answers`."""
    answers = answers or {}
    fields = {}
    for q in question_list:
        field = form_field(q, required=required and q.required, admin=admin)
        if q.key in answers:
            field.initial = answers[q.key]
        fields[field_name(q, prefix)] = field
    return fields


def add_fields(form, question_list, answers=None, *, prefix="", required=False, admin=False):
    """Add question fields to a form instance; returns the field names added."""
    answers = answers or {}
    names = []
    for name, field in build_fields(question_list, answers, prefix=prefix, required=required, admin=admin).items():
        form.fields[name] = field
        if field.initial is not None:
            form.initial.setdefault(name, field.initial)
        names.append(name)
    return names


def to_storage(value):
    if value in (None, "", []):
        return None
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return value


def collect(cleaned_data, question_list, answers=None, *, prefix=""):
    """New answers dict from a form, keeping answers to questions not on the form."""
    result = dict(answers or {})
    for q in question_list:
        name = field_name(q, prefix)
        if name not in cleaned_data:
            continue
        value = to_storage(cleaned_data[name])
        if value is None:
            result.pop(q.key, None)
        else:
            result[q.key] = value
    return result


def is_answered(answers, key):
    return (answers or {}).get(key) not in (None, "", [])


def required_missing(cleaned_data, question_list, *, prefix=""):
    """Names of required question fields left blank (for forms that enforce them in clean)."""
    return [
        field_name(q, prefix)
        for q in question_list
        if q.required and to_storage(cleaned_data.get(field_name(q, prefix))) is None
    ]


def display_value(answers, key):
    """Display text for one stored answer, looked up by key (read-only admin fields)."""
    question = CustomField.objects.filter(key=key).first()
    if question is None:
        value = (answers or {}).get(key)
        return "" if value in (None, "", []) else str(value)
    return format_answer(question, answers)


def answer_rows(question_list, answers):
    """[(label, display value)] for answered questions, for templates."""
    return [(q.label, format_answer(q, answers)) for q in question_list if is_answered(answers, q.key)]


def format_answer(question, answers):
    value = (answers or {}).get(question.key)
    if value in (None, "", []):
        return ""
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    if question.field_type == Type.YES_NO and isinstance(value, str):
        return YES_NO.get(value, value)
    return str(value)


def missing_for_team(team, *, team_qs=None, person_qs=None):
    """Labels of required questions the team hasn't answered, e.g. 'Dietary (Ana Ruiz)'."""
    team_qs = team_questions(region=team.region_id) if team_qs is None else team_qs
    person_qs = person_questions(region=team.region_id) if person_qs is None else person_qs
    missing = [q.label for q in team_qs if q.required and not is_answered(team.answers, q.key)]
    for member in team.members.all():
        for q in person_qs:
            if q.required and applies_to_member(q, member) and not is_answered(member.answers, q.key):
                missing.append(f"{q.label} ({member.full_name})")
    return missing
