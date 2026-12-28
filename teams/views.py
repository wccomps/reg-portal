import nh3
from django import forms as django_forms
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Prefetch
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from accounts.roles import is_staff_member
from core import custom_fields, rules as team_rules_mod
from core.emails import absolute_url
from core.markdown import render_markdown
from core.models import PaymentPage, Season
from documents import services as document_services

from . import services
from .forms import (
    AcceptInviteForm,
    CoachForm,
    MemberForm,
    RegistrationCoachForm,
    RegistrationForm,
    SCHOOL_REGISTERED,
    RequiredMemberForm,
    TeamDetailsForm,
    check_member_emails,
)
from .models import Team, TeamMember
from .services import TeamRuleError


def load_team(team_id):
    queryset = Team.objects.select_related("season", "state", "region").prefetch_related(
        Prefetch("members", queryset=TeamMember.objects.select_related("presentation_role"))
    )
    return get_object_or_404(queryset, team_id=team_id.upper())


def _team_return_url(request, team, *, section=None):
    if services.member_role_for(request.user, team):
        return reverse("teams:dashboard", query={"team": team.team_id}, fragment=section)
    return reverse("admin:teams_team_change", args=[team.pk])


def back_to_team(request, team):
    return redirect(_team_return_url(request, team))


# Registration ----------------------------------------------------------------


def _registration_errors(form, coaches, members, coach_error):
    errors = []

    def collect(bound_form, heading, row="", non_field_target=None):
        for field in bound_form:
            if not field.errors:
                continue
            code = field.errors.as_data()[0].code if isinstance(field.field, django_forms.EmailField) else None
            errors.append({
                "target": heading if field.is_hidden else (field.id_for_label or field.auto_id),
                "label": field.label,
                "message": " ".join(field.errors),
                "row": row,
                "email_error": "duplicate" if code == "registration_duplicate" else (
                    "lookup" if code in {"registration_email_conflict", "invalid", "max_length"} else ""
                ),
            })
        for message in bound_form.non_field_errors():
            errors.append({"target": non_field_target or heading, "message": message, "row": row})

    collect(form, "registration-heading", non_field_target="registration-form-errors")
    if coach_error:
        errors.append({"target": "coaches-heading", "label": "Coaches", "message": coach_error})
    for formset, label in ((coaches, "Coach"), (members, "Team member")):
        heading = f"{formset.prefix}-heading"
        for message in formset.non_form_errors():
            errors.append({"target": heading, "label": label, "message": message})
        for index, row in enumerate(formset, 1):
            collect(row, f"{row.prefix}-heading", f"{label} {index}")
    return errors


def register(request, code=None):
    season = Season.current()
    open_regions = team_rules_mod.open_regions(season)
    if not open_regions:
        return render(request, "teams/registration_closed.html", {
            "season": season,
            "registration_available": False,
        })
    login_url = reverse("accounts:login", query={"next": request.path})

    user = request.user if request.user.is_authenticated else None
    if user is not None and (user.is_sso or is_staff_member(user)):
        messages.error(request, "Staff accounts can't register teams.")
        return redirect("home")

    all_rules = [rules for _, rules in open_regions]
    max_members = max(max(r.max_students for r in all_rules) - 1, 0)
    max_coaches = max(r.max_coaches for r in all_rules)
    MemberFormSet = django_forms.formset_factory(MemberForm, extra=0, max_num=max_members)
    CoachFormSet = django_forms.formset_factory(
        RegistrationCoachForm, extra=max_coaches, max_num=max_coaches
    )
    region_limits = {
        region.pk: {
            "members": max(rules.max_students - 1, 0),
            "min_coaches": rules.min_coaches,
            "max_coaches": rules.max_coaches,
            "coaches": rules.coach_summary() + ".",
        }
        for region, rules in open_regions
    }
    # A region's registration link (/register/<code>/) picks the region in advance.
    initial = {"region": r.pk for r, _ in open_regions if code and r.registration_code == code}
    data = request.POST if request.method == "POST" else None
    # Questions: everyone's, plus the chosen region's own. Before a region is picked the
    # page carries every region's, and shows only the chosen region's.
    open_ids = {str(r.pk): r.pk for r, _ in open_regions}
    picked = (data or {}).get("region") or str(initial.get("region", ""))
    question_region = open_ids.get(picked, custom_fields.ALL_REGIONS)
    form = RegistrationForm(
        data, season=season, user=user, open_regions=open_regions, initial=initial, login_url=login_url,
        question_region=question_region,
    )
    members = MemberFormSet(
        data,
        prefix="members",
        # Name and email only: each member gives the rest from their verification link.
        form_kwargs={"contact_only": True, "show_alternate": any(r.max_alternates for r in all_rules)},
    )
    coaches = CoachFormSet(data, prefix="coaches")
    if data is not None and coaches.management_form.is_valid() and coaches.total_form_count() < max_coaches:
        # Restore blank rows for a retry without JS, including after a rule change.
        coach_data = data.copy()
        coach_data["coaches-TOTAL_FORMS"] = str(max_coaches)
        coaches = CoachFormSet(coach_data, prefix="coaches")

    form_valid, coaches_valid, members_valid = (item.is_valid() for item in (form, coaches, members))
    coach_error = None
    if form_valid and coaches_valid:
        rules = form.region_rules[form.cleaned_data["region"]]
        coach_rows = tuple(
            (row.cleaned_data["full_name"], row.cleaned_data["email"]) for row in coaches if not row.is_blank
        )
        try:
            services.check_coaches(rules, len(coach_rows) + form.as_coach)  # a registering coach counts
        except TeamRuleError as exc:
            coach_error = str(exc)

    emails_valid = form.is_bound and check_member_emails(form, coaches, members)
    if form_valid and members_valid and coaches_valid and coach_error is None and emails_valid:
        data = form.cleaned_data
        reg = services.Registration(
            school_name=data["school_name"],
            school_city=data["school_city"],
            school_state=data["school_state"],
            region=data["region"],
            captain_name=data["invite_captain_name"] if form.as_coach else data["captain_name"],
            captain_email=data["invite_captain_email"] if form.as_coach else data.get("captain_email", ""),
            coach_name=data["captain_name"] if form.as_coach else "",
            coach_email=form.captain_email_value if form.as_coach else "",
            by_coach=form.as_coach,
            coaches=coach_rows,
            password=data.get("password"),
            members=tuple(
                (m.cleaned_data["full_name"], m.cleaned_data["email"], None, {},
                 m.cleaned_data.get("is_alternate", False))
                for m in members
                if not m.is_blank
            ),
            team_answers=form.team_answers,
            captain_student_status="" if form.as_coach else data["captain_student_status"],
            captain_answers=form.captain_answers,
        )
        try:
            team = services.register_team(season, reg, user=user)
        except TeamRuleError as exc:
            form.add_error(None, str(exc))
        else:
            if user is None:
                account = get_user_model().objects.get(email=form.captain_email_value)  # captain, or registering coach
                login(request, account, backend="accounts.backends.LocalBackend")
            messages.success(
                request,
                f"Team {team.team_id} created. Registration status: {team.state.label_for_team}.",
            )
            return redirect(f"{reverse('teams:dashboard')}?team={team.team_id}")

    return render(
        request,
        "teams/register.html",
        {
            "form": form,
            "members": members,
            "coaches": coaches,
            "coach_error": coach_error,
            "registration_errors": _registration_errors(form, coaches, members, coach_error) if form.is_bound else (),
            "registration_available": True,
            "registration_login_url": login_url,
            "region_limits": region_limits,
            # {question key: [region ids]} for questions only some regions ask.
            "question_regions": custom_fields.question_regions(),
            "season": season,
            "open_regions": open_regions,
        },
    )


LIVE_CHECK_LIMIT = 60  # lookups per visitor per window
LIVE_CHECK_WINDOW = 10 * 60


@require_GET
def register_check(request):
    """Live check for one registration field, called as the user leaves it.

    Returns {"status": "ok" | "error" | "warning", "code", "message"}. It says
    nothing the form wouldn't say on submit, and is rate-limited per IP to
    make bulk lookups of who is registered impractical.
    """
    season = Season.current()
    if season is None or not season.can_register:
        return JsonResponse({"status": "ok"})

    key = "register-check:" + request.META.get("REMOTE_ADDR", "")
    count = cache.get_or_set(key, 0, LIVE_CHECK_WINDOW)
    if count >= LIVE_CHECK_LIMIT:
        return JsonResponse({"status": "ok", "code": "rate_limited"}, status=429)
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, LIVE_CHECK_WINDOW)

    field, value = request.GET.get("field", ""), request.GET.get("value", "").strip()
    if field == "school_name":
        if services.school_registered(value, season):
            return JsonResponse({"status": "warning", "code": "school_registered", "message": SCHOOL_REGISTERED})
        return JsonResponse({"status": "ok"})
    if field in {"captain_email", "coach_email", "member_email"}:
        try:
            value = RegistrationForm.base_fields["captain_email"].clean(value)
        except django_forms.ValidationError as exc:
            return JsonResponse({"status": "error", "code": "email_format", "message": " ".join(exc.messages)})
        problem = services.email_problem(
            value,
            season,
            as_captain=field == "captain_email",
            as_coach=field == "coach_email",
            user=request.user if request.user.is_authenticated else None,
        )
        if problem:
            code = "account_exists" if problem == services.ACCOUNT_EXISTS else "email_taken"
            return JsonResponse({"status": "error", "code": code, "message": problem})
    return JsonResponse({"status": "ok"})


def verify(request, token):
    member = services.member_from_token(token)
    if member is None:
        return render(request, "teams/link_invalid.html", status=400)
    if member.kind == TeamMember.Kind.COACH and member.user is None:
        # A coach without an account needs to set a password first.
        return redirect("teams:invite", token)
    if services.needs_details(member):
        return _confirm_details(request, member)
    try:
        services.mark_verified(member, member.user)
    except TeamRuleError:
        return render(request, "teams/link_invalid.html", status=400)
    messages.success(request, f"Thanks, {member.email} is verified.")
    if request.user.is_authenticated:
        return redirect(f"{reverse('teams:dashboard')}?team={member.team.team_id}")
    return redirect("accounts:login")


def _confirm_details(request, member):
    """A team member someone else added gives their own details, which verifies their email."""
    team = member.team
    form = AcceptInviteForm(
        request.POST or None, needs_password=False, kind="member", ask_status=True, region=team.region_id,
        initial={"full_name": member.full_name, "student_status": member.student_status},
        answers=member.answers,
    )
    if request.method == "POST" and form.is_valid():
        try:
            services.confirm_member_details(
                member, full_name=form.cleaned_data["full_name"],
                student_status=form.cleaned_data["student_status"], answers=form.collected_answers,
            )
        except TeamRuleError as exc:
            form.add_error(None, str(exc))
        else:
            return render(request, "teams/join_done.html", {"team": team, "member": member})
    return render(request, "teams/confirm_details.html", {"team": team, "member": member, "form": form})


def invite(request, token):
    """Coach invitation, or a captain's for a team the organizers created."""
    coach = services.member_from_token(token)
    is_captain = coach is not None and coach.kind == TeamMember.Kind.CAPTAIN
    if coach is None or coach.kind not in (TeamMember.Kind.COACH, TeamMember.Kind.CAPTAIN):
        return render(request, "teams/link_invalid.html", status=400)
    role = "captain" if is_captain else "coach"
    team = coach.team
    if coach.is_verified:
        messages.info(request, "You've already accepted this invitation.")
        return redirect("teams:dashboard" if request.user.is_authenticated else "accounts:login")

    existing = get_user_model().objects.filter(email=coach.email).first()
    form = AcceptInviteForm(
        request.POST or None,
        needs_password=existing is None,
        initial={"full_name": coach.full_name},
        answers=coach.answers,
        kind="member" if is_captain else "coach",
        ask_status=is_captain,
        region=team.region_id,
    )
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "decline" and not is_captain:
                services.decline_coach_invite(coach)
                return render(request, "teams/invite_declined.html", {"team": team})
            if action == "accept" and form.is_valid():
                user, created = services.accept_invite(
                    coach,
                    full_name=form.cleaned_data["full_name"],
                    password=form.cleaned_data.get("password"),
                    answers=form.collected_answers,
                    student_status=form.cleaned_data.get("student_status"),
                )
                if created:
                    login(request, user, backend="accounts.backends.LocalBackend")
                    messages.success(request, f"Welcome! You're now the {role} for {team.team_id}.")
                    return redirect(f"{reverse('teams:dashboard')}?team={team.team_id}")
                messages.success(
                    request, f"You're now the {role} for {team.team_id}. Log in to see the team."
                )
                return redirect("accounts:login")
        except TeamRuleError as exc:
            form.add_error(None, str(exc))

    return render(
        request,
        "teams/invite.html",
        {"coach": coach, "team": team, "form": form, "existing": existing, "is_captain": is_captain},
    )


# Team dashboard --------------------------------------------------------------


@login_required
def dashboard(request):
    from competitions.services import competition_summaries

    teams = list(services.teams_for_user(request.user))
    if not teams:
        if request.user.is_sso or is_staff_member(request.user):
            return redirect("staff:home")
        return render(request, "teams/no_team.html")
    wanted = request.GET.get("team", "").upper()
    team = next((t for t in teams if t.team_id == wanted), teams[0])
    team = load_team(team.team_id)
    team_qs = custom_fields.team_questions(region=team.region_id)
    attach_answers(team)
    slots = document_services.slots(team)
    checklist = services.checklist(team)
    return render(
        request,
        "teams/dashboard.html",
        {
            "team": team,
            "teams": teams,
            "my_role": services.member_role_for(request.user, team),
            "checklist": checklist,
            "remaining": sum(not done for _, _, done in checklist),
            "can_edit_roster": services.can_edit_roster(request.user, team),
            **roster_context(request, team),
            "rules": team_rules_mod.team_rules(team),
            "roster_open": services.roster_status(team),
            "has_payment_page": PaymentPage.for_team(team) is not None,
            "team_questions": team_qs,
            "whats_due": document_services.whats_due(team, document_slots=slots),
            "documents_total": len(slots),
            "documents_uploaded": sum(s.document is not None for s in slots),
            "team_answers": custom_fields.answer_rows(team_qs, team.answers),
            "competitions": competition_summaries(team),
        },
    )


def roster_context(request, team):
    """Coach rows, coach buttons and the join link, for teams/_roster.html."""
    can_edit = services.can_edit_roster(request.user, team)
    return {
        "coach_rows": services.coach_rows(request.user, team),
        "can_add_coach": services.can_add_coach(request.user, team),
        "can_invite_captain": team.captain is not None and team.captain.user_id is None
        and not team.captain.is_verified and services.can_resend(request.user, team.captain),
        "join_url": (
            # The configured Base URL, like every emailed link, whichever hostname the coach is using.
            absolute_url(reverse("teams:join", args=[team.join_code]))
            if can_edit and team.join_code else None
        ),
    }


def attach_answers(team, *, hide_sensitive=False):
    """Give each member `answer_rows` for the roster table."""
    person_qs = custom_fields.person_questions(region=team.region_id, hide_sensitive=hide_sensitive)
    for member in team.members.all():
        member.answer_rows = custom_fields.answer_rows(
            [q for q in person_qs if custom_fields.applies_to_member(q, member)], member.answers
        )
    team.has_coach_questions = any(q.ask_coach for q in person_qs)


@login_required
def team_details(request, team_id):
    team = _roster_team(request, team_id)
    form = TeamDetailsForm(request.POST or None, team=team)
    if not form.questions:
        return back_to_team(request, team)
    if request.method == "POST" and form.is_valid():
        services.update_team_answers(team, form.collected_answers, actor=request.user)
        messages.success(request, "Team details saved.")
        return back_to_team(request, team)
    return render(request, "teams/member_form.html", {
        "team": team, "form": form, "title": "Team details",
        "back_url": _team_return_url(request, team, section="team-details"),
    })


@login_required
def payment(request, team_id):
    team = load_team(team_id)
    if not services.can_view_team(request.user, team):
        raise PermissionDenied
    page = PaymentPage.for_team(team)
    if page is None:
        raise Http404("No payment page has been set up yet.")
    return render(request, "teams/payment.html", {
        "team": team, "body": render_payment(page, team),
        "back_url": _team_return_url(request, team, section="team-payment"),
    })


def render_payment(page, team):
    fields = {
        "team_id": team.team_id,
        "school_name": team.school_name,
        "amount": page.amount,
        "region": team.region.name,
        "season": team.season.name,
    }
    text = page.body
    for key, value in fields.items():
        # Escape merge values so a school name can't inject markup.
        text = text.replace("{{" + key + "}}", nh3.clean_text(value))
    return render_markdown(text)


# Roster ------------------------------------------------------------------------


def _roster_team(request, team_id):
    team = load_team(team_id)
    if not services.can_edit_roster(request.user, team):
        raise PermissionDenied
    return team


@login_required
def member_add(request, team_id):
    team = _roster_team(request, team_id)
    # They give their status and answers from their verification link.
    form = RequiredMemberForm(request.POST or None, contact_only=True, **flag_kwargs(team))
    if request.method == "POST" and form.is_valid():
        try:
            services.add_member(team, actor=request.user, **form.details)
        except TeamRuleError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Member added.")
            return back_to_team(request, team)
    return render(request, "teams/member_form.html", {
        "team": team, "form": form, "title": "Add member",
        "back_url": _team_return_url(request, team, section="team-roster"),
    })


def flag_kwargs(team, member=None):
    """Whether a member form for this team shows the alternate checkbox and student status."""
    rules = team_rules_mod.team_rules(team)
    if member is not None and member.kind == TeamMember.Kind.COACH:
        return {}
    captain = member is not None and member.kind == TeamMember.Kind.CAPTAIN
    return {"show_alternate": bool(rules.max_alternates) and not captain, "show_status": True}


@login_required
def member_edit(request, team_id, member_id):
    team = _roster_team(request, team_id)
    member = get_object_or_404(TeamMember, team=team, pk=member_id)
    initial = {
        "full_name": member.full_name,
        "email": member.email,
        "presentation_role": member.presentation_role,
        "is_alternate": member.is_alternate,
        "student_status": member.student_status,
    }
    form = RequiredMemberForm(
        request.POST or None,
        initial=initial,
        questions=custom_fields.person_questions(member.kind, region=team.region_id),
        answers=member.answers,
        **flag_kwargs(team, member),
    )
    if "student_status" in form.fields and not member.student_status:
        form.fields["student_status"].required = False  # they haven't confirmed their details yet
    if member.can_log_in:
        form.fields["email"].disabled = True
    if member.kind == TeamMember.Kind.COACH:
        # The coach row only edits the coach's answers; Change coach replaces them.
        for name in ("full_name", "email", "presentation_role"):
            if name in form.fields:
                form.fields[name].disabled = True
    if request.method == "POST" and form.is_valid():
        try:
            services.update_member(
                member, actor=request.user, answers=form.collected_answers, **form.details
            )
        except TeamRuleError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Member updated.")
            return back_to_team(request, team)
    return render(request, "teams/member_form.html", {
        "team": team, "form": form, "member": member, "title": f"Edit {member.full_name}",
        "back_url": _team_return_url(request, team, section="team-roster"),
    })


@login_required
@require_POST
def member_remove(request, team_id, member_id):
    team = _roster_team(request, team_id)
    member = get_object_or_404(TeamMember, team=team, pk=member_id)
    try:
        services.remove_member(member, actor=request.user)
        messages.success(request, f"Removed {member.full_name}.")
    except TeamRuleError as exc:
        messages.error(request, str(exc))
    return back_to_team(request, team)


@login_required
@require_POST
def member_resend(request, team_id, member_id):
    team = load_team(team_id)
    member = get_object_or_404(TeamMember, team=team, pk=member_id)
    if not services.can_resend(request.user, member):
        raise PermissionDenied
    try:
        services.resend(member, actor=request.user)
        messages.success(request, f"Requested a new link for {member.email}.")
    except TeamRuleError as exc:
        messages.error(request, str(exc))
    return back_to_team(request, team)


@login_required
def coach_change(request, team_id, member_id):
    team = load_team(team_id)
    old = get_object_or_404(TeamMember, team=team, pk=member_id, kind=TeamMember.Kind.COACH)
    if not services.can_change_coach(request.user, team, old):
        raise PermissionDenied
    return _coach_form(request, team, old=old)


@login_required
def coach_add(request, team_id):
    team = load_team(team_id)
    if not services.can_add_coach(request.user, team):
        raise PermissionDenied
    return _coach_form(request, team)


def _coach_form(request, team, *, old=None):
    form = CoachForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            if old is None:
                services.add_coach(team, actor=request.user, **form.cleaned_data)
            else:
                services.change_coach(team, actor=request.user, old=old, **form.cleaned_data)
        except TeamRuleError as exc:
            form.add_error(None, str(exc))
        else:
            action = "added" if old is None else "changed"
            messages.success(request, f"Coach {action}. An invitation was requested.")
            return back_to_team(request, team)
    context = {
        "team": team, "form": form, "title": "Add coach",
        "back_url": _team_return_url(request, team, section="team-roster"),
    }
    if old is not None:
        context.update(old=old, title=f"Change coach {old.full_name}")
    return render(request, "teams/coach_form.html", context)


@login_required
@require_POST
def coach_remove(request, team_id, member_id):
    team = load_team(team_id)
    coach = get_object_or_404(TeamMember, team=team, pk=member_id, kind=TeamMember.Kind.COACH)
    if not services.can_remove_coach(request.user, team, coach):
        raise PermissionDenied
    try:
        services.remove_coach(coach, actor=request.user)
        messages.success(request, f"Removed coach {coach.full_name}.")
    except TeamRuleError as exc:
        messages.error(request, str(exc))
    return back_to_team(request, team)


# Join links --------------------------------------------------------------------


@login_required
@require_POST
def join_link(request, team_id):
    """Create a new join link (replacing any old one) or turn it off."""
    team = _roster_team(request, team_id)
    enabled = request.POST.get("action") != "disable"
    services.set_join_link(team, enabled=enabled, actor=request.user)
    if enabled:
        messages.success(request, "New join link created. Any older link no longer works.")
    else:
        messages.success(request, "Join link turned off.")
    return back_to_team(request, team)


def join(request, code):
    """Public page behind a team's private join link: a member adds themselves."""
    team = services.team_for_join_code(code)
    if team is None:
        return render(request, "teams/link_invalid.html", {"join": True}, status=404)
    roster_open = services.roster_status(team)[0]
    rules = team_rules_mod.team_rules(team)
    full = len(team.roster) >= rules.max_students
    form = RequiredMemberForm(
        request.POST or None, questions=custom_fields.person_questions("member", region=team.region_id),
        **flag_kwargs(team),
    )
    if request.method == "POST" and roster_open and not full and form.is_valid():
        try:
            member = services.add_member(team, via_join_link=True, answers=form.collected_answers, **form.details)
        except TeamRuleError as exc:
            form.add_error(None, str(exc))
        else:
            return render(request, "teams/join_done.html", {"team": team, "member": member})
    return render(
        request,
        "teams/join.html",
        {"team": team, "form": form, "roster_open": roster_open, "full": full, "rules": rules},
    )
