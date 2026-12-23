"""Team management in the admin portal.

Viewers see teams in their regions read-only; Organizers can edit details,
the roster and status; Administrators everything. Every change goes through
the same rules as the team-facing pages (teams.services) and is logged to the
team's timeline.
"""

import re
from collections import Counter
from datetime import timedelta
from itertools import chain

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.forms.models import BaseInlineFormSet
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from unfold.admin import ModelAdmin, StackedInline
from unfold.decorators import action, display
from unfold.widgets import (
    UnfoldAdminEmailInputWidget,
    UnfoldAdminRadioSelectWidget,
    UnfoldAdminSplitDateTimeWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
    UnfoldAdminSelectWidget,
    UnfoldBooleanSwitchWidget,
    UnfoldBooleanWidget,
)

from accounts.roles import ALL_REGIONS, Role, has_role, region_scope
from core import custom_fields, rules as team_rules_mod
from core.emails import absolute_url, lifetime
from core.csv_rows import FileError
from core.csv_tools import CsvUploadForm
from core.models import PortalSettings, Region, RegionSchedule, Season, TeamTransition, log_event
from core.us_states import STATES as US_STATES

from . import services
from . import csv_import
from .exports import people_csv, roster_csv, teams_csv
from .forms import TEAM_MEMBER_EMAIL_MAX_LENGTH
from .models import Team, TeamMember
from .services import TeamRuleError

# Unfold label colours for the default team states; other states show gray.
STATE_LABELS = {
    "Pending": "warning",
    "Registered": "info",
    "Playing": "success",
    "Withdrawn": "danger",
    "Rejected": "danger",
}


class AnswersModelForm(forms.ModelForm):
    """Base for admin forms that also edit registration answers (see with_questions)."""

    questions = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(self.instance, TeamMember) and self.instance.can_log_in and "email" in self.fields:
            self.fields["email"].disabled = True
        answers = self.instance.answers or {}
        for q in self.questions:
            if q.key in answers:
                self.initial.setdefault(custom_fields.field_name(q), answers[q.key])

    def save(self, commit=True):
        self.instance.answers = custom_fields.collect(
            self.cleaned_data, self.questions, self.instance.answers
        )
        return super().save(commit)


def with_questions(question_list):
    """A form class with one admin field per question; staff aren't forced to answer."""
    attrs = custom_fields.build_fields(question_list, admin=True)
    attrs["questions"] = question_list
    return type("AnswersForm", (AnswersModelForm,), attrs)


def hide_sensitive(request, team):
    """Viewers (no Organizer rights over the team) don't see sensitive answers."""
    if team is None:
        return not has_role(request.user, Role.ORGANIZER)
    return not services.can_manage_team(request.user, team)


def question_names(question_list):
    return [custom_fields.field_name(q) for q in question_list]


class MemberFormSet(BaseInlineFormSet):
    """Roster edits from the portal follow the same rules as the team pages."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        team = self.instance
        # Omitted rows are untouched. Only explicit deletions free a slot or email.
        current = {member.pk: member for member in team.members.all()}
        submitted = set()
        stale_roster = "The roster changed. Reload the team before editing it."
        for form in self.initial_forms:
            pk = form.instance.pk
            if pk not in current or pk in submitted:
                raise ValidationError(stale_roster)
            submitted.add(pk)
            if self.can_delete and self._should_delete_form(form):
                if current[pk].can_log_in:
                    raise ValidationError(
                        "The captain and coaches can't be removed here. Use the team's coach pages instead."
                    )
                del current[pk]

        emails = {member.email for member in current.values()}
        flags = [
            (member.is_alternate and not member.can_log_in, member.is_graduate)
            for member in current.values()
            if member.pk not in submitted and member.kind != TeamMember.Kind.COACH
        ]
        # Keep the same write order as save_formset: deletions, additions, edits.
        for form in chain(self.extra_forms, self.initial_forms):
            if not form.cleaned_data or (self.can_delete and self._should_delete_form(form)):
                continue
            member = form.instance
            previous = current.get(member.pk)
            if previous is None and form.cleaned_data.get("id") is not None:
                raise ValidationError(stale_roster)
            if member.kind != TeamMember.Kind.COACH:
                flags.append((member.is_alternate and not member.can_log_in, member.is_graduate))
            email = member.email.strip().lower()
            if previous is not None and email == previous.email:
                continue
            if email in emails:
                form.add_error("email", "This email is already on this team.")
            elif services.email_conflict(email, team.season, exclude_team=team):
                form.add_error("email", services.EMAIL_TAKEN)
            else:
                if previous is not None:
                    emails.remove(previous.email)
                emails.add(email)
        try:
            services.check_roster(team_rules_mod.team_rules(team), flags)
        except TeamRuleError as exc:
            raise ValidationError(str(exc)) from exc


class MemberInline(StackedInline):
    model = TeamMember
    formset = MemberFormSet
    extra = 0
    fields = ["kind", "full_name", "email", "presentation_role", "is_alternate", "is_graduate", "verified"]
    readonly_fields = ["kind", "verified"]
    verbose_name = "member"
    verbose_name_plural = "Team members"

    @display(description="Verified", boolean=True)
    def verified(self, obj):
        if obj.pk is None or obj.kind == TeamMember.Kind.MEMBER:
            return None
        return obj.is_verified

    def _questions(self, request, obj):
        # obj is the team; on the add page any region's questions may apply.
        region = obj.region_id if obj is not None else custom_fields.ALL_REGIONS
        return custom_fields.person_questions(region=region, hide_sensitive=hide_sensitive(request, obj))

    def get_fieldsets(self, request, obj=None):
        # Member details on one line, answers on the line below, so the
        # questions don't squeeze the name and email.
        fieldsets = [(None, {"fields": [tuple(self.fields)]})]
        names = question_names(self._questions(request, obj))
        if names:
            fieldsets.append((None, {"fields": [tuple(names)]}))
        return fieldsets

    def get_formset(self, request, obj=None, **kwargs):
        kwargs["form"] = with_questions(self._questions(request, obj))
        return super().get_formset(request, obj, **kwargs)

    def _can_manage(self, request, obj):
        return obj is None or services.can_manage_team(request.user, obj)

    def has_add_permission(self, request, obj=None):
        return super().has_add_permission(request, obj) and self._can_manage(request, obj)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._can_manage(request, obj)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and self._can_manage(request, obj)


@admin.register(Team)
class TeamAdmin(ModelAdmin):
    list_display = [
        "team_id", "school", "region", "status", "verified", "member_count",
        "payment_status", "created_at",
    ]
    list_display_links = ["team_id", "school"]
    list_filter = ["season", "state", "region", "payment_status"]
    search_fields = ["team_id", "school_name", "members__email", "members__full_name"]
    list_per_page = 50
    actions = ["bulk_status", "bulk_payment", "bulk_move", "bulk_remind", "bulk_resend", "export_csv", "export_people_csv"]
    actions_list = ["export_all_csv", "import_csv"]
    readonly_fields = ["team_id", "season", "state", "created_at"]
    fieldsets = [
        # Team ID, season, status and registration date are shown above the form, in the status panel.
        ("School", {"fields": ["school_name", "school_city", "school_state", "region"]}),
        ("Payment", {"fields": ["payment_status", "payment_amount", "payment_reference"]}),
    ]
    inlines = [MemberInline]
    change_form_outer_before_template = "admin/teams/team/status_panel.html"
    change_form_outer_after_template = "admin/teams/team/timeline.html"

    # List -------------------------------------------------------------------

    def get_queryset(self, request):
        return (
            services.teams_visible_to(request.user)
            .select_related("season", "state", "region")
            .annotate(
                verified_count=Count(
                    "members",
                    filter=Q(
                        members__kind__in=[TeamMember.Kind.CAPTAIN, TeamMember.Kind.COACH],
                        members__email_verified_at__isnull=False,
                    ),
                    distinct=True,
                ),
                contact_count=Count(
                    "members",
                    filter=Q(members__kind=TeamMember.Kind.CAPTAIN)
                    | Q(members__kind=TeamMember.Kind.COACH, members__declined_at__isnull=True),
                    distinct=True,
                ),
                competitor_count=Count(
                    "members", filter=~Q(members__kind=TeamMember.Kind.COACH), distinct=True
                ),
            )
            .order_by("state__order", "-created_at")
        )

    @display(description="School", ordering="school_name", header=True)
    def school(self, obj):
        place = ", ".join(p for p in (obj.school_city, obj.school_state) if p)
        return obj.school_name, place

    @display(description="Status", ordering="state__order", label=STATE_LABELS)
    def status(self, obj):
        return obj.state.name

    @display(description="Captain & coaches verified")
    def verified(self, obj):
        if obj.verified_count >= obj.contact_count:
            return "✓ All"
        return f"{obj.verified_count} of {obj.contact_count}"

    @display(description="Members", ordering="competitor_count")
    def member_count(self, obj):
        return obj.competitor_count

    def _export_questions(self, request, teams, person=False):
        hide = any(hide_sensitive(request, team) for team in teams)
        regions = {team.region_id for team in teams}
        if person:
            return custom_fields.person_questions(region=regions, hide_sensitive=hide)
        return custom_fields.team_questions(region=regions, hide_sensitive=hide)

    # Bulk changes ------------------------------------------------------------------

    def _bulk_page(self, request, queryset, title, form, rows, *, action_name, submit_label, intro="",
                   confirm_state=None):
        return self._admin_page(
            request, "admin/teams/team/bulk_action.html", title, form=form, rows=rows, intro=intro,
            action_name=action_name, submit_label=submit_label, confirm_state=confirm_state,
            selected=list(queryset.values_list("pk", flat=True)),
        )

    @action(description="Change status of selected teams (approve, reject…)", icon="published_with_changes",
            permissions=["change"])
    def bulk_status(self, request, queryset):
        teams = list(queryset.select_related("state", "region", "season").prefetch_related("members"))
        options = {}
        for team in teams:
            for t in services.available_transitions(team, request.user):
                options.setdefault(t.to_state, set()).add(t.label)
        choices = [(s.pk, f"{' / '.join(sorted(labels))} → {s}") for s, labels in
                   sorted(options.items(), key=lambda item: item[0].order)]
        form = BulkStatusForm(request.POST if "to_state" in request.POST else None, choices=choices)
        if not options:
            messages.error(request, "None of the selected teams have a status change you can make.")
            return None
        rows, plan = [], []
        wanted = request.POST.get("to_state", "")
        to_state = next((state for state in options if str(state.pk) == wanted), None)
        if to_state is not None:
            for team in teams:
                transition = services.transition_to(team, to_state, request.user)
                if transition is None:
                    note = ("Already " + str(to_state)) if team.state_id == to_state.pk else (
                        f"Skipped: can't go from {team.state} to {to_state}")
                    rows.append((team, note, []))
                    continue
                warnings = services.transition_warnings(team, transition)
                plan.append((team, transition))
                rows.append((team, f"{team.state} → {to_state}" + (" (emails the team)" if transition.notify_team else ""), warnings))
            form.require(
                reason=any(t.require_reason for _, t in plan) or any(w for _, _, w in rows),
                override=any(w for _, _, w in rows),
            )
        # Apply only once the plan for this status has been shown and submitted.
        confirmed = to_state is not None and request.POST.get("confirm_state") == str(to_state.pk)
        if confirmed and plan and form.is_valid():
            done, failed = 0, []
            for team, transition in plan:
                try:
                    services.apply_transition(
                        team, transition, actor=request.user, reason=form.cleaned_data["reason"],
                        override=form.cleaned_data.get("override", False),
                    )
                    done += 1
                except TeamRuleError as exc:
                    failed.append(f"{team.team_id}: {exc}")
            if done:
                messages.success(request, f"Moved {done} team{'s' if done != 1 else ''} to {to_state}.")
            for line in failed:
                messages.error(request, line)
            skipped = len(teams) - len(plan)
            if skipped:
                messages.warning(request, f"Skipped {skipped} team{'s' if skipped != 1 else ''} that can't move to {to_state}.")
            return None
        if not confirmed:
            # Preview: show the plan and the fields it needs, without errors yet.
            form = BulkStatusForm(
                choices=choices,
                initial={"to_state": to_state.pk if to_state else "", "reason": request.POST.get("reason", "")},
            )
            if to_state:
                form.require(
                    reason=any(t.require_reason for _, t in plan) or any(w for _, _, w in rows),
                    override=any(w for _, _, w in rows),
                )
        if to_state and not plan:
            form.add_error("to_state", f"None of the selected teams can move to {to_state}.")
        label = f"Apply to {len(plan)} Team{'s' if len(plan) != 1 else ''}" if plan else "Continue"
        return self._bulk_page(
            request, queryset, f"Change status of {len(teams)} teams", form, rows,
            action_name="bulk_status", submit_label=label,
            confirm_state=to_state.pk if plan else None,
            intro="Pick the new status, check the list, then apply. Teams that can't make that move are skipped.",
        )

    @action(description="Change payment status of selected teams", icon="payments", permissions=["change"])
    def bulk_payment(self, request, queryset):
        teams = [t for t in queryset.select_related("region") if services.can_manage_team(request.user, t)]
        form = BulkPaymentForm(request.POST if "apply" in request.POST else None)
        if form.is_bound and form.is_valid():
            data = form.cleaned_data
            changed = sum(
                services.set_payment(
                    team, data["payment_status"],
                    amount=data["payment_amount"] or None,
                    reference=data["payment_reference"] or None,
                    actor=request.user,
                )
                for team in teams
            )
            messages.success(request, f"Updated payment for {changed} team{'s' if changed != 1 else ''}.")
            return None
        rows = [(t, f"Payment now {t.get_payment_status_display()}", []) for t in teams]
        return self._bulk_page(
            request, queryset, f"Change payment for {len(teams)} teams", form, rows,
            action_name="bulk_payment", submit_label=f"Update {len(teams)} Team{'s' if len(teams) != 1 else ''}",
            intro="Blank amount or reference leaves each team's current value.",
        )

    @action(description="Resend verification to everyone not yet verified on selected teams", icon="forward_to_inbox",
            permissions=["change"])
    def bulk_resend(self, request, queryset):
        teams = [
            team for team in queryset.select_related("region", "season", "state").prefetch_related("members")
            if services.can_manage_team(request.user, team)
        ]
        waiting = {
            team.pk: [m for m in team.members.all() if not m.is_verified and not m.declined_at] for team in teams
        }
        people = sum(len(v) for v in waiting.values())
        form = BulkResendForm(request.POST if "apply" in request.POST else None)
        if form.is_bound and form.is_valid():
            sent, failed = 0, []
            for team in teams:
                for member in waiting[team.pk]:
                    try:
                        services.resend(member, actor=request.user)
                        sent += 1
                    except TeamRuleError as exc:
                        failed.append(f"{member.email}: {exc}")
            messages.success(request, f"Requested {sent} new link{'s' if sent != 1 else ''}.")
            if failed:
                messages.error(request, "Not resent: " + "; ".join(failed))
            return None
        rows = [
            (team, ", ".join(m.email for m in waiting[team.pk]) if waiting[team.pk] else "Skipped: everyone verified", [])
            for team in teams
        ]
        return self._bulk_page(
            request, queryset, f"Resend verification to {people} {'person' if people == 1 else 'people'}", form, rows,
            action_name="bulk_resend", submit_label=f"Resend to {people}",
            intro="Captains and students get a verification link, coaches their invitation. Each new link "
                  "works on its own; older ones keep working until they expire.",
        )

    @action(description="Remind selected teams about missing documents and submissions", icon="notifications",
            permissions=["change"])
    def bulk_remind(self, request, queryset):
        from documents import services as document_services

        teams = [
            team for team in queryset.select_related("region", "season", "state").prefetch_related("members")
            if services.can_manage_team(request.user, team)
        ]
        plans = document_services.plan_reminders(teams)
        form = BulkReminderForm(request.POST if "apply" in request.POST else None)
        if form.is_bound and form.is_valid():
            sent = document_services.send_reminders(plans, message=form.cleaned_data["message"], actor=request.user)
            messages.success(request, f"Sent {sent} email{'s' if sent != 1 else ''} to {len(plans)} "
                                      f"team{'s' if len(plans) != 1 else ''}.")
            return None
        waiting = {p.team.pk: p for p in plans}
        rows = []
        for team in teams:
            plan = waiting.get(team.pk)
            if plan is None:
                rows.append((team, "Skipped: nothing missing", []))
            else:
                rows.append((team, "; ".join(f"{i.group}: {i.name}" + (f" ({i.who})" if i.who else "")
                                             + f" · {i.status_label}" for i in plan.items), []))
        return self._bulk_page(
            request, queryset, f"Remind {len(plans)} of {len(teams)} teams", form, rows,
            action_name="bulk_remind", submit_label=f"Send to {len(plans)} Team{'s' if len(plans) != 1 else ''}",
            intro="Each team's captain and coaches get its own list of what's missing, rejected or overdue, with "
                  "due dates and links. Students get a link for outstanding documents they can still upload.",
        )

    def has_move_permission(self, request):
        return has_role(request.user, Role.ADMINISTRATOR)

    @action(description="Move selected teams to another region (e.g. Nationals)", icon="move_up",
            permissions=["move"])
    def bulk_move(self, request, queryset):
        teams = list(queryset.select_related("region", "season"))
        form = MoveTeamForm(request.POST if "region" in request.POST else None)
        region = None
        if form.is_bound and form.is_valid():
            region = form.cleaned_data["region"]
        rows, plan = [], []
        if region is not None:
            for team in teams:
                if team.region_id == region.pk:
                    rows.append((team, f"Already in {region}", []))
                elif not services.can_move_team(request.user, team, region):
                    rows.append((team, "Skipped: you can't move teams in this region", []))
                else:
                    plan.append(team)
                    rules = team_rules_mod.rules_for(team.season, region)
                    rows.append((team, f"{team.region} → {region}. Rules there: {rules.summary}.", []))
        confirmed = region is not None and request.POST.get("confirm_state") == str(region.pk)
        if confirmed and plan:
            moved = sum(
                services.move_team(team, region, actor=request.user, note=form.cleaned_data["note"],
                                   notify_team=form.cleaned_data["notify_team"])
                for team in plan
            )
            messages.success(request, f"Moved {moved} team{'s' if moved != 1 else ''} to {region}.")
            return None
        if not confirmed:
            form = MoveTeamForm(initial={
                "region": region.pk if region else "", "note": request.POST.get("note", ""),
                "notify_team": request.POST.get("notify_team") == "on",
            })
        if region and not plan:
            form.add_error("region", f"None of the selected teams can move to {region}.")
        label = f"Move {len(plan)} Team{'s' if len(plan) != 1 else ''}" if plan else "Continue"
        return self._bulk_page(
            request, queryset, f"Move {len(teams)} teams", form, rows,
            action_name="bulk_move", submit_label=label, confirm_state=region.pk if plan else None,
            intro="Pick the region, check the list, then move. The new region's organizers, deadlines and "
                  "rules apply from then on; the move is saved on each team's timeline.",
        )

    @action(description="Export selected teams as CSV", icon="download")
    def export_csv(self, request, queryset):
        teams = list(queryset.prefetch_related("members"))
        return teams_csv(teams, self._export_questions(request, teams))

    @action(description="Export people on selected teams as CSV (one row each)", icon="groups")
    def export_people_csv(self, request, queryset):
        teams = list(queryset.prefetch_related("members__presentation_role"))
        return people_csv(teams, self._export_questions(request, teams, person=True))

    # Registration questions ----------------------------------------------------

    def _questions(self, request, obj):
        region = obj.region_id if obj is not None else custom_fields.ALL_REGIONS
        return custom_fields.team_questions(region=region, hide_sensitive=hide_sensitive(request, obj))

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        names = question_names(self._questions(request, obj))
        if names:
            # Right under School, above Payment.
            at = next((i + 1 for i, (title, _) in enumerate(fieldsets) if title == "School"), len(fieldsets))
            fieldsets.insert(at, ("Team details", {"fields": names}))
        return fieldsets

    def get_form(self, request, obj=None, **kwargs):
        kwargs["form"] = with_questions(self._questions(request, obj))
        return super().get_form(request, obj, **kwargs)

    # Permissions -------------------------------------------------------------

    def has_add_permission(self, request):
        return super().has_add_permission(request) and self._organizer_regions(request).exists()

    def _organizer_regions(self, request):
        scope = region_scope(request.user, Role.ORGANIZER)
        regions = Region.objects.filter(active=True)
        return regions if scope is ALL_REGIONS else regions.filter(id__in=scope)

    def _admin_page(self, request, template, title, *, team=None, **context):
        if team is None:
            change_url = reverse("admin:teams_team_changelist")
        else:
            change_url = reverse("admin:teams_team_change", args=[team.pk])
            context.update(original=team, team=team)
        return TemplateResponse(request, template, {
            **self.admin_site.each_context(request),
            "title": title,
            "opts": self.model._meta,
            "change_url": change_url,
            **context,
        })

    def add_view(self, request, form_url="", extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied
        season = Season.current()
        if season is None:
            return self._admin_page(
                request, "admin/teams/team/add.html", "Add team", form=None, season=None,
            )

        regions = self._organizer_regions(request)
        portal = PortalSettings.load()
        schedules = {
            schedule.region_id: schedule
            for schedule in RegionSchedule.objects.filter(season=season, region__in=regions)
        }
        region_rules = [
            (region, team_rules_mod.rules_for(
                season, region, schedule=schedules.get(region.pk), portal=portal,
            ))
            for region in regions
        ]
        max_coaches = max((rules.max_coaches for _, rules in region_rules), default=0)
        form = StaffTeamForm(
            request.POST if request.method == "POST" else None, regions=regions, max_coaches=max_coaches,
        )
        if form.is_bound and form.is_valid():
            data = form.cleaned_data
            reg = services.Registration(
                school_name=data["school_name"], school_city=data["school_city"],
                school_state=data["school_state"], region=data["region"],
                captain_name=data["captain_name"], captain_email=data["captain_email"],
                captain_is_graduate=data["captain_is_graduate"],
                coaches=data["coaches"],
            )
            try:
                team = services.register_team(
                    season, reg, staff=request.user,
                    send_invites=data["send_invites"], allow_same_school=data["allow_same_school"],
                )
            except TeamRuleError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"Created {team.team_id}. Add the rest of the roster below.")
                return redirect("admin:teams_team_change", team.pk)
        return self._admin_page(
            request, "admin/teams/team/add.html", "Add team", form=form, season=season, region_rules=region_rules,
        )

    @action(description="Export CSV", url_path="export-csv", icon="download", permissions=["view"])
    def export_all_csv(self, request):
        """Every team this user can see in the current season, in the import's format."""
        season = Season.current()
        if season is None:
            messages.error(request, "Select a current season before exporting teams.")
            return redirect("admin:teams_team_changelist")
        teams = self.get_queryset(request).filter(season=season).prefetch_related("members")
        return roster_csv(teams.order_by("region__order", "school_name"), f"teams-{season.code}.csv")

    def roster_csv_view(self, request, team_pk):
        team = get_object_or_404(self.get_queryset(request), pk=team_pk)
        if not self.has_view_permission(request, team):
            raise PermissionDenied
        return roster_csv([team], f"{team.team_id}-roster.csv")

    @action(description="Import CSV", url_path="import-csv", icon="upload", permissions=["add"])
    def import_csv(self, request):
        if request.GET.get("template"):
            response = HttpResponse(csv_import.TEMPLATE, content_type="text/csv")
            response["Content-Disposition"] = 'attachment; filename="teams-template.csv"'
            return response
        season = Season.current()
        form = ImportForm(request.POST or None, request.FILES or None)
        results = text = None
        commit = request.POST.get("step") == "import"
        if request.method == "POST" and form.is_valid():
            text = form.cleaned_data["csv_text"]
            try:
                if commit and (season is None or request.POST.get("preview_season") != str(season.pk)):
                    raise TeamRuleError(csv_import.PREVIEW_EXPIRED)
                if season is None:
                    raise TeamRuleError("Select a current season before checking the file.")
                results = csv_import.run(
                    season, text, staff=request.user, commit=commit,
                    send_invites=form.cleaned_data["send_invites"],
                )
            except FileError as exc:
                form.add_error("file", str(exc))
            except TeamRuleError as exc:
                form.add_error(None, str(exc))
            else:
                if commit:
                    created = sum(r.team is not None for r in results)
                    skipped = len(results) - created
                    messages.success(
                        request,
                        f"Imported {created} team{'s' * (created != 1)}"
                        + (f"; skipped {skipped} with errors." if skipped else "."),
                    )
                    log_event(
                        "teams.imported",
                        f"Imported {created} teams from CSV ({skipped} skipped).",
                        actor=request.user,
                    )
                    if not skipped:
                        return redirect("admin:teams_team_changelist")
        return self._admin_page(
            request, "admin/teams/team/import.html", "Import teams from CSV",
            form=form, results=results, ok_count=sum(r.ok for r in results or ()), csv_text=text,
            committed=commit,
            columns=csv_import.COLUMNS, season=season,
        )

    def has_view_permission(self, request, obj=None):
        allowed = super().has_view_permission(request, obj)
        return allowed and (obj is None or has_role(request.user, Role.VIEWER, obj.region))

    def has_change_permission(self, request, obj=None):
        allowed = super().has_change_permission(request, obj)
        return allowed and (obj is None or services.can_manage_team(request.user, obj))

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and has_role(
            request.user, Role.ADMINISTRATOR, obj.region_id if obj is not None else None
        )

    def get_deleted_objects(self, objs, request):
        # A team's members, documents and submissions are part of the team: whoever may delete
        # the team may delete them with it (their files go too), even without permission to
        # delete them one by one. Audit events aren't deleted at all; they outlive the team.
        from competitions.models import CompetitionEntry, Submission
        from documents.models import Document

        deleted, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        owned = {str(model._meta.verbose_name) for model in (TeamMember, Document, Submission, CompetitionEntry)}
        return deleted, counts, perms_needed - owned, protected

    @transaction.atomic
    def delete_model(self, request, obj):
        services.lock_seasons([obj.season_id])
        # Match document review's team-before-document order before cascading.
        team = Team.objects.select_for_update().filter(pk=obj.pk).first()
        if team is not None:
            if not self.has_delete_permission(request, team):
                raise PermissionDenied
            self._log_deleted(request, [team])
            super().delete_model(request, team)

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        # Use the exact selection Django logged, even if filters match new rows later.
        candidates = {team.pk: team.season_id for team in queryset}
        services.lock_seasons(set(candidates.values()))
        teams = Team.objects.select_for_update().filter(pk__in=candidates).order_by("pk")
        if any(not self.has_delete_permission(request, team) for team in teams):
            raise PermissionDenied
        self._log_deleted(request, teams)
        super().delete_queryset(request, teams)

    def _log_deleted(self, request, teams):
        # Logged before the delete; the team's events, this one included, are left as they are.
        for team in teams:
            log_event(
                "team.deleted", f"Deleted team {team} ({team.region}, {team.season}).",
                team=team, actor=request.user, team_id=team.team_id,
            )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "region":
            scope = region_scope(request.user, Role.ORGANIZER)
            regions = Region.objects.filter(active=True)
            kwargs["queryset"] = regions if scope is ALL_REGIONS else regions.filter(id__in=scope)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    # Saving (logged to the team timeline) -----------------------------------------

    def save_model(self, request, obj, form, change):
        before = {f: form.initial.get(f) for f in form.changed_data}
        super().save_model(request, obj, form, change)
        if change and form.changed_data:
            parts = []
            for field in form.changed_data:
                if field.startswith(custom_fields.PREFIX):
                    # Label only: answers may be sensitive and Viewers see the timeline.
                    parts.append(f"{form.fields[field].label}: updated")
                    continue
                old = before[field]
                if field == "region" and old:
                    old = Region.objects.filter(pk=old).first()
                parts.append(f"{form.fields[field].label}: {old or '—'} → {getattr(obj, field) or '—'}")
            log_event("team.updated", "Updated " + "; ".join(parts) + ".", team=obj, actor=request.user)

    def save_formset(self, request, form, formset, change):
        if formset.model is not TeamMember:
            return super().save_formset(request, form, formset, change)
        team = form.instance
        formset.save(commit=False)  # fills new/changed/deleted_objects; validated in MemberFormSet
        for member in formset.deleted_objects:
            log_event(
                "roster.removed", f"Removed {member.full_name} ({member.email}).",
                team=team, actor=request.user,
            )
            member.delete()
        for member in formset.new_objects:
            member.team = team
            member.kind = TeamMember.Kind.MEMBER
            member.save()
            log_event(
                "roster.added", f"Added {member.full_name} ({member.email}).",
                team=team, actor=request.user,
            )
        for member, changed in formset.changed_objects:
            member.save()
            fields = ", ".join(str(formset.form.base_fields[f].label or f).lower() for f in changed)
            log_event(
                "roster.updated", f"Updated {member.full_name}: {fields}.",
                team=team, actor=request.user,
            )

    # Change page: status, contacts and timeline -------------------------------------

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method == "POST":
            with transaction.atomic():
                team = self.get_object(request, object_id)
                if team is not None:
                    services.lock_seasons([team.season_id])
                return self._team_change(request, object_id, form_url, extra_context)
        return self._team_change(request, object_id, form_url, extra_context)

    def _team_change(self, request, object_id, form_url, extra_context):
        team = self.get_object(request, object_id)
        extra_context = extra_context or {}
        if team is not None:
            can_manage = services.can_manage_team(request.user, team)
            transitions = services.available_transitions(team, request.user) if can_manage else []
            extra_context.update({
                "team": team,
                "can_manage": can_manage,
                "can_move": services.can_move_team(request.user, team),
                "checklist": services.checklist(team),
                "transitions": [(t, services.transition_warnings(team, t)) for t in transitions],
                "people": [*team.contacts, *(m for m in team.roster if m.kind == m.Kind.MEMBER)],
                "join_url": (
                    absolute_url(reverse("teams:join", args=[team.join_code])) if team.join_code else None
                ),
                "roster_open": services.roster_status(team, for_staff=True),
                "rules": team_rules_mod.team_rules(team),
                "events": team.events.select_related("actor")[:200],
                **self._documents_context(request, team),
            })
        return super().change_view(request, object_id, form_url, extra_context)

    def _documents_context(self, request, team):
        """Visible document requirements and their upload and review statuses."""
        from documents import services as document_services

        slots = document_services.slots(team, types=document_services.visible_types(request.user, team))
        counts = Counter(slot.status for slot in slots)
        return {
            "document_slots": slots,
            "documents_outstanding": counts["missing"] + counts["overdue"] + counts["rejected"],
            "documents_waiting": counts["waiting"],
            "documents_done": counts["done"],
        }

    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path(
                "<int:team_pk>/status/<int:transition_pk>/",
                view(self.transition_view),
                name="teams_team_transition",
            ),
            path(
                "<int:team_pk>/verify/<int:member_pk>/",
                view(self.verify_view),
                name="teams_team_verify",
            ),
            path(
                "<int:team_pk>/resend/<int:member_pk>/",
                view(self.resend_view),
                name="teams_team_resend",
            ),
            path(
                "<int:team_pk>/link/<int:member_pk>/",
                view(self.link_view),
                name="teams_team_link",
            ),
            path("<int:team_pk>/join-link/", view(self.join_link_view), name="teams_team_join_link"),
            path("<int:team_pk>/coach/", view(self.coach_view), name="teams_team_coach"),
            path("<int:team_pk>/captain/", view(self.captain_view), name="teams_team_captain"),
            path(
                "<int:team_pk>/coach/<int:member_pk>/remove/",
                view(self.coach_remove_view),
                name="teams_team_coach_remove",
            ),
            path("<int:team_pk>/roster/", view(self.roster_view), name="teams_team_roster"),
            path("<int:team_pk>/move/", view(self.move_view), name="teams_team_move"),
            path("<int:team_pk>/roster.csv", view(self.roster_csv_view), name="teams_team_roster_csv"),
        ] + super().get_urls()

    def _managed_team(self, request, team_pk):
        team = get_object_or_404(self.get_queryset(request), pk=team_pk)
        if not services.can_manage_team(request.user, team):
            raise PermissionDenied
        return team

    def transition_view(self, request, team_pk, transition_pk):
        team = self._managed_team(request, team_pk)
        transition = get_object_or_404(TeamTransition, pk=transition_pk, from_state=team.state)
        warnings = services.transition_warnings(team, transition)
        form = TransitionForm(
            request.POST or None,
            require_reason=bool(warnings or transition.require_reason),
            has_warnings=bool(warnings),
        )
        if request.method == "POST" and form.is_valid():
            try:
                services.apply_transition(
                    team, transition, actor=request.user,
                    reason=form.cleaned_data["reason"],
                    override=form.cleaned_data.get("override", False),
                )
            except TeamRuleError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"{team.team_id} is now {team.state}.")
                return redirect("admin:teams_team_change", team.pk)
        return self._admin_page(
            request, "admin/teams/team/transition.html",
            f"{transition.label}: {team.school_name}", team=team,
            transition=transition, warnings=warnings, form=form,
        )

    def resend_view(self, request, team_pk, member_pk):
        team = self._managed_team(request, team_pk)
        if request.method != "POST":
            return redirect("admin:teams_team_change", team.pk)
        member = get_object_or_404(TeamMember, team=team, pk=member_pk)
        try:
            services.resend(member, actor=request.user)
            messages.success(request, f"Requested a new link for {member.email}.")
        except TeamRuleError as exc:
            messages.error(request, str(exc))
        return redirect("admin:teams_team_change", team.pk)

    def verify_view(self, request, team_pk, member_pk):
        team = self._managed_team(request, team_pk)
        if request.method != "POST":
            return redirect("admin:teams_team_change", team.pk)
        member = get_object_or_404(TeamMember, team=team, pk=member_pk)
        try:
            services.staff_verify(member, actor=request.user)
            messages.success(request, f"Marked {member.email} verified. It's recorded on the team's timeline.")
        except TeamRuleError as exc:
            messages.error(request, str(exc))
        return redirect("admin:teams_team_change", team.pk)

    def link_view(self, request, team_pk, member_pk):
        """Show a fresh invitation or verification link for staff to send another way."""
        team = self._managed_team(request, team_pk)
        if request.method != "POST":
            return redirect("admin:teams_team_change", team.pk)
        member = get_object_or_404(TeamMember, team=team, pk=member_pk)
        try:
            link, what = services.staff_link(member, actor=request.user)
        except TeamRuleError as exc:
            messages.error(request, str(exc))
            return redirect("admin:teams_team_change", team.pk)
        return self._admin_page(
            request, "admin/teams/team/link.html", f"Link for {member.full_name or member.email}",
            team=team, member=member, link=link, what=what,
            lifetime=lifetime(settings.VERIFICATION_MAX_AGE),
        )

    def join_link_view(self, request, team_pk):
        team = self._managed_team(request, team_pk)
        if request.method == "POST":
            enabled = request.POST.get("action") != "disable"
            services.set_join_link(team, enabled=enabled, actor=request.user)
            if enabled:
                messages.success(request, "New join link created. Any older link no longer works.")
            else:
                messages.success(request, "Join link turned off.")
        return redirect(reverse("admin:teams_team_change", args=[team.pk]) + "#team-roster")

    def roster_view(self, request, team_pk):
        team = self._managed_team(request, team_pk)
        initial = {"override": team.roster_override or "open", "until": team.roster_open_until}
        if not team.roster_override:
            initial["until"] = (timezone.localtime() + timedelta(days=7)).replace(second=0, microsecond=0)
        form = RosterOverrideForm(request.POST or None, initial=initial)
        if request.method == "POST" and form.is_valid():
            services.set_roster_override(
                team, form.cleaned_data["override"],
                until=form.cleaned_data.get("until"),
                reason=form.cleaned_data["reason"], actor=request.user,
            )
            messages.success(request, services.roster_status(team, for_staff=True)[1] or "Roster updated.")
            return redirect("admin:teams_team_change", team.pk)
        return self._admin_page(
            request, "admin/teams/team/roster.html", f"Roster: {team.school_name}", team=team,
            form=form, roster_open=services.roster_status(team, for_staff=True),
        )

    def move_view(self, request, team_pk):
        team = get_object_or_404(self.get_queryset(request).select_related("region"), pk=team_pk)
        if not services.can_move_team(request.user, team):
            raise PermissionDenied
        form = MoveTeamForm(request.POST or None, exclude=team.region)
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            try:
                services.move_team(team, data["region"], actor=request.user, note=data["note"],
                                   notify_team=data["notify_team"])
            except (TeamRuleError, PermissionDenied) as exc:
                form.add_error("region", str(exc) or "You can't move teams to that region.")
            else:
                messages.success(request, f"{team.team_id} moved to {data['region']}.")
                return redirect("admin:teams_team_change", team.pk)
        return self._admin_page(
            request, "admin/teams/team/move.html", f"Move {team.team_id}: {team.school_name}", team=team, form=form,
        )

    def coach_view(self, request, team_pk):
        """Add a coach, or with ?replace=<member id> replace that coach."""
        team = self._managed_team(request, team_pk)
        old = None
        if request.GET.get("replace"):
            old = get_object_or_404(
                TeamMember, team=team, pk=request.GET["replace"], kind=TeamMember.Kind.COACH
            )
        form = CoachForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            try:
                if old:
                    services.change_coach(team, actor=request.user, old=old, **form.cleaned_data)
                else:
                    services.add_coach(team, actor=request.user, **form.cleaned_data)
            except TeamRuleError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(
                    request, f"Coach {'changed' if old else 'added'}. An invitation was requested."
                )
                return redirect("admin:teams_team_change", team.pk)
        title = f"{'Change' if old else 'Add'} coach: {team.school_name}"
        return self._admin_page(request, "admin/teams/team/coach.html", title, team=team, form=form, old=old)

    def captain_view(self, request, team_pk):
        """Replace the captain with a team member or a new person."""
        team = self._managed_team(request, team_pk)
        old = team.captain
        form = CaptainForm(request.POST or None, team=team, has_captain=old is not None)
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            try:
                captain = services.change_captain(
                    team, actor=request.user, member=data["member"], full_name=data["full_name"],
                    email=data["email"], keep_old=data["old_captain"] != "remove",
                )
            except TeamRuleError as exc:
                form.add_error(None, str(exc))
            else:
                invited = " An invitation to set up their account was requested." if captain.user_id is None else ""
                messages.success(request, f"{captain.full_name} is now the captain.{invited}")
                return redirect("admin:teams_team_change", team.pk)
        return self._admin_page(
            request, "admin/teams/team/captain.html", f"Change captain: {team.school_name}",
            team=team, form=form, old=old,
        )

    def coach_remove_view(self, request, team_pk, member_pk):
        if request.method != "POST":
            return redirect("admin:teams_team_change", team_pk)
        team = self._managed_team(request, team_pk)
        coach = get_object_or_404(TeamMember, team=team, pk=member_pk, kind=TeamMember.Kind.COACH)
        try:
            services.remove_coach(coach, actor=request.user)
            messages.success(request, f"Removed coach {coach.full_name}.")
        except TeamRuleError as exc:
            messages.error(request, str(exc))
        return redirect("admin:teams_team_change", team.pk)


class RosterOverrideForm(forms.Form):
    override = forms.ChoiceField(
        label="Roster",
        choices=[
            ("open", "Reopen for the team until a date"),
            ("locked", "Lock now"),
            ("", "Follow the region's roster deadline"),
        ],
        widget=UnfoldAdminRadioSelectWidget,
        required=False,
    )
    until = forms.SplitDateTimeField(
        label="Open until",
        required=False,
        widget=UnfoldAdminSplitDateTimeWidget,
        help_text="Leave blank to keep it open until you lock it.",
    )
    reason = forms.CharField(
        required=False,
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 2}),
        help_text="Shown on the team's timeline and in the email to the coach and captain.",
    )

    def clean(self):
        data = super().clean()
        until = data.get("until")
        if data.get("override") == "open" and until and until <= timezone.now():
            self.add_error("until", "Pick a time in the future.")
        return data


class TransitionForm(forms.Form):
    override = forms.BooleanField(
        required=False,
        label="I've reviewed the warnings and want to continue",
        widget=UnfoldBooleanWidget,
    )
    reason = forms.CharField(required=False, widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}))

    def __init__(self, *args, require_reason=False, has_warnings=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reason"].required = require_reason
        self.fields["reason"].label = "Reason" if require_reason else "Note (optional)"
        if has_warnings:
            self.fields["override"].required = True
        else:
            del self.fields["override"]


class BulkStatusForm(forms.Form):
    to_state = forms.TypedChoiceField(label="New status", coerce=int, widget=UnfoldAdminSelectWidget)
    override = forms.BooleanField(
        required=False, label="I've reviewed the warnings and want to continue", widget=UnfoldBooleanWidget,
    )
    reason = forms.CharField(
        label="Note (optional)", required=False, widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text="Saved on each team's timeline.",
    )

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["to_state"].choices = [("", "Choose a status"), *choices]
        self.has_choice = False
        del self.fields["override"]  # shown only once there are warnings
        self._override_field = forms.BooleanField(
            required=True, label="I've reviewed the warnings and want to continue", widget=UnfoldBooleanWidget,
        )

    def require(self, *, reason, override):
        self.has_choice = True
        if reason:
            self.fields["reason"].required = True
            self.fields["reason"].label = "Reason"
        if override:
            self.fields["override"] = self._override_field


class MoveTeamForm(forms.Form):
    region = forms.ModelChoiceField(
        label="Move to", queryset=Region.objects.none(), empty_label="Choose a region",
        widget=UnfoldAdminSelectWidget,
    )
    note = forms.CharField(
        label="Note (optional)", required=False, widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}),
        help_text="Saved on the team's timeline, and in the email if you send one.",
    )
    notify_team = forms.BooleanField(
        label="Email the captain and coaches", required=False, widget=UnfoldBooleanWidget,
    )

    def __init__(self, *args, exclude=None, **kwargs):
        super().__init__(*args, **kwargs)
        regions = Region.objects.filter(active=True).order_by("order", "name")
        if exclude is not None:
            regions = regions.exclude(pk=exclude.pk)
        self.fields["region"].queryset = regions


class BulkPaymentForm(forms.Form):
    payment_status = forms.ChoiceField(
        label="Payment status", choices=Team.Payment.choices, widget=UnfoldAdminSelectWidget
    )
    payment_amount = forms.CharField(
        label="Amount", max_length=50, required=False, widget=UnfoldAdminTextInputWidget
    )
    payment_reference = forms.CharField(
        label="Reference", max_length=200, required=False, widget=UnfoldAdminTextInputWidget
    )


class BulkResendForm(forms.Form):
    """Nothing to fill in; the page lists who gets a new link."""


class BulkReminderForm(forms.Form):
    message = forms.CharField(
        label="Your message", required=False, max_length=4000, widget=UnfoldAdminTextareaWidget(attrs={"rows": 5}),
        help_text="At the top of the email, above the team's list.",
    )


class StaffTeamForm(forms.Form):
    school_name = forms.CharField(max_length=200, widget=UnfoldAdminTextInputWidget)
    school_city = forms.CharField(label="City", max_length=100, required=False, widget=UnfoldAdminTextInputWidget)
    school_state = forms.ChoiceField(
        label="State", required=False, choices=[("", "—"), *US_STATES], widget=UnfoldAdminSelectWidget
    )
    region = forms.ModelChoiceField(queryset=Region.objects.none(), widget=UnfoldAdminSelectWidget)
    captain_name = forms.CharField(max_length=200, widget=UnfoldAdminTextInputWidget)
    captain_email = forms.EmailField(
        max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH, widget=UnfoldAdminEmailInputWidget,
    )
    captain_is_graduate = forms.BooleanField(
        label="Captain is a graduate student", required=False, widget=UnfoldBooleanSwitchWidget
    )
    send_invites = forms.BooleanField(
        label="Email the captain and coaches now",
        required=False,
        initial=True,
        widget=UnfoldBooleanSwitchWidget,
        help_text="They get links to set up their accounts. If off, use Resend on the team page later.",
    )
    allow_same_school = forms.BooleanField(
        label="Allow another team from this school",
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text="Overrides the region's one-team-per-school rule.",
    )

    def __init__(self, data=None, *, regions, max_coaches):
        super().__init__(data)
        self.fields["region"].queryset = regions
        self.coach_fields = []
        suffixes = {f"_{row}" if row > 1 else "" for row in range(1, max_coaches + 1)}
        # Keep only the submitted extra rows when a region lowers its limit.
        if data is not None:
            for key in data:
                match = re.fullmatch(r"coach_(?:name|email)(_(?:[2-9]|[1-9][0-9]+))?", key)
                if match:
                    suffixes.add(match[1] or "")
        for suffix in sorted(suffixes, key=lambda value: (len(value), value)):
            name, email = f"coach_name{suffix}", f"coach_email{suffix}"
            self.coach_fields.append((name, email))
            label = f"Coach {suffix[1:]}" if suffix else "Coach"
            self.fields[name] = forms.CharField(
                label=f"{label} name", max_length=200, required=False, widget=UnfoldAdminTextInputWidget,
            )
            self.fields[email] = forms.EmailField(
                label=f"{label} email", max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH,
                required=False, widget=UnfoldAdminEmailInputWidget,
            )
        for name in ("send_invites", "allow_same_school"):
            self.fields[name] = self.fields.pop(name)

    def clean(self):
        data = super().clean()
        coaches = []
        for name, email in self.coach_fields:
            if name not in data or email not in data:
                continue
            if data[name] and not data[email]:
                self.add_error(email, "Enter an email for this coach.")
            elif data[email] and not data[name]:
                self.add_error(name, "Enter a name for this coach.")
            elif data[email]:
                coaches.append((data[name], data[email]))

        data["coaches"] = tuple(coaches)
        return data


class ImportForm(CsvUploadForm):
    send_invites = forms.BooleanField(
        label="Email captains and coaches when importing",
        required=False,
        initial=True,
        widget=UnfoldBooleanSwitchWidget,
    )


class CaptainForm(forms.Form):
    member = forms.ModelChoiceField(
        label="New captain", queryset=TeamMember.objects.none(), required=False,
        empty_label="Someone new (enter their name and email)", widget=UnfoldAdminSelectWidget,
        help_text="Pick a team member on the roster, or leave this and enter a new person.",
    )
    full_name = forms.CharField(label="New captain's name", required=False, widget=UnfoldAdminTextInputWidget)
    email = forms.EmailField(
        label="New captain's email", required=False, max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH,
        widget=UnfoldAdminEmailInputWidget,
    )
    old_captain = forms.ChoiceField(
        label="Current captain",
        choices=[("keep", "Keep them on the roster as a team member"), ("remove", "Remove them from the team")],
        initial="keep", widget=UnfoldAdminRadioSelectWidget,
    )

    def __init__(self, *args, team, has_captain=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["member"].queryset = team.members.filter(kind=TeamMember.Kind.MEMBER).order_by("full_name")
        self.fields["member"].label_from_instance = lambda m: f"{m.full_name} ({m.email})"
        if not has_captain:
            del self.fields["old_captain"]

    def clean(self):
        data = super().clean()
        data.setdefault("old_captain", "keep")
        if data.get("member"):
            if data.get("full_name") or data.get("email"):
                raise forms.ValidationError("Pick a team member or enter a new person, not both.")
        elif not (data.get("full_name", "").strip() and data.get("email")):
            raise forms.ValidationError("Pick a team member, or enter the new captain's name and email.")
        return data


class CoachForm(forms.Form):
    full_name = forms.CharField(label="Coach's name", widget=UnfoldAdminTextInputWidget)
    email = forms.EmailField(
        label="Coach's email", max_length=TEAM_MEMBER_EMAIL_MAX_LENGTH, widget=UnfoldAdminEmailInputWidget,
    )
