from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.roles import Role, has_role
from core.markdown import render_markdown
from teams import services as team_services
from teams.views import load_team

from . import services
from .models import Competition, Submission, SubmissionSlot

AI_CHOICES = [("no", "No"), ("yes", "Yes")]


class SubmissionForm(forms.Form):
    slot = forms.ModelChoiceField(queryset=SubmissionSlot.objects.none(), widget=forms.HiddenInput)
    file = forms.FileField(error_messages={"required": "Choose a file to upload."})
    ai_used = forms.ChoiceField(
        choices=AI_CHOICES, widget=forms.RadioSelect,
        error_messages={"required": "Say whether you used AI tools.", "invalid_choice": "Choose Yes or No."},
    )
    ai_description = forms.CharField(required=False)
    confirm = forms.BooleanField(
        label="This is our team's own work, it follows the competition rules, and any AI use is disclosed.",
        error_messages={"required": "Tick the box to confirm the upload follows the rules."},
    )

    def __init__(self, *args, competition, is_team, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slot"].queryset = competition.slots.filter(retired=False)
        if not is_team:
            del self.fields["confirm"]
        if not (is_team and competition.require_ai_disclosure):
            del self.fields["ai_used"]
            del self.fields["ai_description"]
        elif self.data.get("ai_used") != "yes":
            self.fields["ai_description"].disabled = True

    def clean_ai_description(self):
        description = self.cleaned_data["ai_description"]
        if self.cleaned_data.get("ai_used") == "yes":
            services.validate_ai_description(description)
        return description


def _competition_for(team, pk):
    competition = get_object_or_404(Competition.objects.select_related("season"), pk=pk)
    if not services.competitions_for_team(team).contains(competition):
        raise PermissionDenied
    return competition


def still_to_do(team):
    """What the team still owes before it's ready: the Team Info checklist items not done yet."""
    return [label for _, label, done in team_services.checklist(team) if not done]


@login_required
def team_list(request, team_id):
    team = load_team(team_id)
    if not team_services.can_view_team(request.user, team):
        raise PermissionDenied
    competitions = list(services.competition_summaries(team))
    show_readiness = any(not c.total and c.status == Competition.Status.PUBLISHED for c in competitions)
    return render(request, "competitions/team_list.html", {
        "team": team,
        "competitions": competitions,
        "is_team": bool(team_services.member_role_for(request.user, team)),
        "can_view_submissions": services.can_view_submissions(request.user, None, team),
        "still_to_do": still_to_do(team) if show_readiness else (),
    })


@login_required
def team_detail(request, team_id, pk):
    team = load_team(team_id)
    if not services.can_view_submissions(request.user, None, team):
        raise PermissionDenied
    competition = _competition_for(team, pk)
    now = timezone.now()
    can_submit, window_message = services.can_submit(request.user, competition, team, now=now)
    is_team = bool(team_services.member_role_for(request.user, team))
    failed_form = failed_slot = denied = None
    if request.method == "POST":
        if not can_submit:
            raise PermissionDenied
        failed_form = SubmissionForm(request.POST, request.FILES, competition=competition, is_team=is_team)
        if failed_form.is_valid():
            data = failed_form.cleaned_data
            ai_used = {"yes": True, "no": False}.get(data.get("ai_used"))
            try:
                submission = services.submit(competition, team, data["slot"], data["file"], actor=request.user,
                                             ai_used=ai_used, ai_description=data.get("ai_description", ""), now=now)
            except services.TeamDeleted as exc:
                messages.error(request, exc.messages[0])
                return redirect("home")
            except ValidationError as exc:
                failed_form.add_error("file", exc)
            except PermissionDenied as exc:
                denied = str(exc)
            else:
                result = ("This was the current submission when saved." if submission.is_current else
                          "This upload was saved in history only. A newer upload was already current.")
                if submission.is_late:
                    result += " This upload arrived after the deadline and is marked late."
                    if competition.late_policy == Competition.LatePolicy.PENALTY:
                        result += f" {competition.late_penalty}"
                messages.success(request, f"Uploaded {submission.slot.name}: {submission.original_name}. {result}")
                return redirect("competitions:team_detail", team.team_id, competition.pk)

        failed_slot = failed_form.cleaned_data.get("slot")
        # A failed upload can be retried only if the user still has access now.
        try:
            team = load_team(team_id)
        except Http404:
            messages.error(request, "This team no longer exists.")
            return redirect("home")
        if denied is None:
            competition = Competition.objects.select_related("season").filter(pk=pk).first()
            if competition is None or not competition.visible_to_teams:
                denied = "This competition is no longer available to your team."
            else:
                can_submit, window_message = services.can_submit(request.user, competition, team)
                if not can_submit:
                    denied = window_message
        if denied is not None:
            messages.error(request, f"Upload not saved. {denied}")
            return (redirect("competitions:team_list", team.team_id)
                    if team_services.can_view_team(request.user, team) else redirect("home"))
        is_team = bool(team_services.member_role_for(request.user, team))
    statuses = services.slot_status(competition, team)
    upload_error = None
    if failed_slot is not None:
        if not any(s.slot == failed_slot for s in statuses):
            failed_slot = None
            upload_error = services.SLOT_REMOVED_MESSAGE
        elif "ai_used" in failed_form.fields and not (is_team and competition.require_ai_disclosure):
            messages.info(request, "AI disclosure is no longer required for this upload.")
    elif failed_form is not None:
        upload_error = ("Choose a submission item on this page and select your file again." if statuses
                        else "There are no submission items available.")
    deadline = competition.deadline_for(team)
    dates = [("Submission deadline", deadline)] if statuses else []
    dates.extend((label, date) for label, date in (
        ("Submissions open", competition.submissions_open_at if statuses else None),
        ("Competition starts", competition.starts_at),
        ("Competition ends", competition.ends_at),
    ) if date)
    return render(request, "competitions/team_detail.html", {
        "team": team,
        "competition": competition,
        "instructions": render_markdown(competition.instructions) if statuses else "",
        "statuses": statuses,
        "dates": dates,
        "deadline": deadline,
        "required": any(s.slot.required for s in statuses),
        "missing": [s.slot for s in statuses if s.slot.required and not s.done],
        "can_submit": can_submit,
        "window_message": window_message,
        "is_team": is_team,
        "still_to_do": still_to_do(team) if not statuses and competition.status == Competition.Status.PUBLISHED else (),
        "failed_form": failed_form,
        "failed_slot": failed_slot,
        "upload_error": upload_error,
        "ai_choices": AI_CHOICES,
        "confirmation_label": SubmissionForm.base_fields["confirm"].label,
    })


@login_required
def grading(request):
    """Graders: the competitions they grade."""
    competitions = services.grading_competitions(request.user)
    if not competitions and not has_role(request.user, Role.GRADER):
        raise PermissionDenied
    return render(request, "competitions/grading.html", {"competitions": competitions})


@login_required
def grading_detail(request, pk):
    """One competition's current submissions by team ID: no schools, people or team documents."""
    competition = get_object_or_404(Competition, pk=pk)
    if not services.can_grade(request.user, competition):
        raise PermissionDenied
    slots, rows = services.grading_overview(competition)
    return render(request, "competitions/grading_detail.html", {
        "competition": competition, "slots": slots, "rows": rows,
    })


@login_required
def download(request, pk):
    submission = get_object_or_404(
        Submission.objects.select_related("team__region", "team__season", "competition", "slot"), pk=pk
    )
    grader_only = False
    if not services.can_view_submissions(request.user, submission.competition, submission.team):
        if not (submission.is_current and not submission.slot.retired
                and services.can_grade(request.user, submission.competition)
                and services.is_eligible(submission.competition, submission.team)):
            raise PermissionDenied
        grader_only = True
    name = submission.grading_name if grader_only else submission.download_name
    response = FileResponse(submission.file.open("rb"), as_attachment=True, filename=name,
                            content_type=submission.content_type)
    response["X-Content-Type-Options"] = "nosniff"
    return response
