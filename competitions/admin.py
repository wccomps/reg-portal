"""Competitions in the admin portal.

Competitions are listed as a tree (National CCDC, its Regionals, their qualifiers and
invitationals). Organizers manage competitions in their own regions and everything under
them; all-region organizers and Administrators manage every competition.
"""

import tempfile
import zipfile

from django import forms
from django.contrib import admin, messages
from django.db.models import Q
from django.core.exceptions import PermissionDenied, ValidationError
from django.forms.models import BaseInlineFormSet
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action, display

from accounts.models import User
from accounts.roles import ALL_REGIONS, Role, has_role, region_scope
from core.models import EventCategory, Region, Season
from documents.admin import reminder_page
from teams.models import Team

from . import services
from .models import Competition, CompetitionEntry, Submission, SubmissionSlot


class SlotFormSet(BaseInlineFormSet):
    """Deleting a slot that has uploads retires it instead: teams stop seeing it, and its uploads
    stay under Submissions."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.retired = []
        for form in self.forms:
            if form.instance.pk and form.instance.submissions.exists():
                form.hand_clean_DELETE = lambda: None  # don't refuse: delete_existing retires it

    def delete_existing(self, obj, commit=True):
        if obj.submissions.exists():
            self.retired.append(obj.name)
            if commit:
                SubmissionSlot.objects.filter(pk=obj.pk).update(retired=True)
            return
        super().delete_existing(obj, commit)


class SlotInline(TabularInline):
    model = SubmissionSlot
    formset = SlotFormSet
    extra = 0
    fields = ["name", "instructions", "required", "file_types", "max_size_mb", "order"]
    tab = True

    def get_queryset(self, request):
        return super().get_queryset(request).filter(retired=False)


class EntryInline(TabularInline):
    """Teams taking part. Add one here, or use Enter teams / Advance teams above."""

    model = CompetitionEntry
    fk_name = "competition"
    extra = 0
    fields = ["team", "team_region", "advanced_from", "added_at", "added_by"]
    readonly_fields = ["team_region", "advanced_from", "added_at", "added_by"]
    autocomplete_fields = ["team"]
    verbose_name_plural = "Teams entered"
    tab = True

    @display(description="Region")
    def team_region(self, obj):
        return obj.team.region if obj.pk else ""


class TeamChoiceForm(forms.Form):
    teams = forms.ModelMultipleChoiceField(
        queryset=Team.objects.none(), widget=forms.CheckboxSelectMultiple, label="Teams",
    )

    def __init__(self, *args, teams, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["teams"].queryset = teams
        self.fields["teams"].label_from_instance = lambda t: f"{t.team_id} – {t.school_name} ({t.region}, {t.state})"
        self.fields["teams"].initial = list(teams)


@admin.register(Competition)
class CompetitionAdmin(ModelAdmin):
    list_display = ["name", "parent_link", "season", "category", "status", "region_list", "starts_at", "entered",
                    "submitted"]
    list_filter = ["season", "category", "status", "regions"]
    search_fields = ["name"]
    filter_horizontal = ["regions", "eligible_states", "graders"]
    inlines = [EntryInline, SlotInline]
    readonly_fields = ["calendar_entry", "children_list", "entry_tools", "reminder_tools", "submission_overview"]
    fieldsets = [
        ("Settings", {"fields": ["name", "season", "category", "parent", "status"]}),
        ("Who takes part", {
            "description": "Teams take part once they're entered (Teams entered tab). They can only be "
                           "entered from this competition's regions; advancing to a competition in "
                           "another region moves the team there.",
            "fields": ["regions", "eligible_states", "entry_tools"],
        }),
        ("Reminders", {"fields": ["reminder_tools"]}),
        ("Dates", {"fields": ["starts_at", "ends_at", "submissions_open_at", "deadline", "late_policy", "late_penalty"]}),
        ("Public calendar", {"fields": ["calendar_entry"]}),
        ("For teams", {"fields": ["instructions", "require_ai_disclosure"]}),
        ("Competitions under this one", {"fields": ["children_list"]}),
        ("Submissions", {"fields": ["submission_overview"]}),
        ("Grading", {"fields": ["graders"]}),
    ]

    def _scope(self, request):
        return region_scope(request.user, Role.ORGANIZER)

    def get_queryset(self, request):
        qs = (super().get_queryset(request)
              .select_related("season", "category", "parent", "calendar_event").prefetch_related("regions"))
        if self._scope(request) is ALL_REGIONS:
            return qs
        return qs.filter(pk__in=services.manageable_ids(request.user))

    def get_urls(self):
        return [
            path("<int:pk>/enter/", self.admin_site.admin_view(self.enter_view), name="competitions_competition_enter"),
            path("<int:pk>/advance/", self.admin_site.admin_view(self.advance_view),
                 name="competitions_competition_advance"),
            path("<int:pk>/remind/", self.admin_site.admin_view(self.remind_view),
                 name="competitions_competition_remind"),
            *super().get_urls(),
        ]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj is None:
            return form
        field = form.base_fields.get("parent")
        if field is not None:
            # Not itself or anything under it, and only its own season.
            field.queryset = field.queryset.exclude(pk=obj.pk).exclude(
                pk__in=obj.descendants().values("pk")).filter(season=obj.season)
        # Its current regions and type stay valid choices, e.g. for a National CCDC organizer
        # editing WRCCDC Regionals, or a type no longer offered for new competitions.
        regions = form.base_fields.get("regions")
        if regions is not None:
            regions.queryset = (regions.queryset | Region.objects.filter(competitions=obj)).distinct()
        category = form.base_fields.get("category")
        if category is not None and obj.category_id:
            category.queryset = (category.queryset | EventCategory.objects.filter(pk=obj.category_id)).distinct()
        return form

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            obj._viewer = request.user  # for entry_tools, which only gets the object
        return obj

    def save_form(self, request, form, change):
        competition = super().save_form(request, form, change)
        # The inline entries are checked before the regions are saved: check them against these.
        if "regions" in form.cleaned_data:
            competition._pending_regions = list(form.cleaned_data["regions"])
        return competition

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        # A Western organizer can edit WRCCDC Regionals, but not which competition it's part of.
        if obj is not None and obj.parent_id and not services.can_manage(request.user, obj.parent):
            fields.append("parent")
        return fields

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "regions":
            scope = self._scope(request)
            regions = Region.objects.filter(active=True)
            kwargs["queryset"] = regions if scope is ALL_REGIONS else regions.filter(id__in=scope)
        if db_field.name == "graders":
            # Staff with the Grader role (they appear once they've signed in), and anyone already listed.
            object_id = request.resolver_match.kwargs.get("object_id") if request.resolver_match else None
            ids = {u.pk for u in User.objects.all() if has_role(u, Role.GRADER)}
            if object_id:
                ids |= set(User.objects.filter(graded_competitions=object_id).values_list("pk", flat=True))
            kwargs["queryset"] = User.objects.filter(pk__in=ids).order_by("email")
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "season" and "initial" not in kwargs:
            kwargs["initial"] = Season.current()
        if db_field.name == "parent":
            kwargs["queryset"] = (Competition.objects.filter(pk__in=services.manageable_ids(request.user))
                                  .select_related("season").order_by("-season__name", "tree_path"))
        if db_field.name == "category":
            kwargs["queryset"] = EventCategory.objects.filter(is_competition_type=True)
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "parent":
            field.label_from_instance = lambda c: f"{c.name} ({c.season})"
        return field

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and (obj is None or services.can_manage(request.user, obj))

    def has_delete_permission(self, request, obj=None):
        # Only drafts: once teams can see a competition, deleting it would lose submissions and history.
        allowed = super().has_delete_permission(request, obj)
        return allowed and (obj is None or (obj.status == Competition.Status.DRAFT and not obj.submissions.exists()
                                            and services.can_manage(request.user, obj)))

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        for formset in formsets:
            for name in getattr(formset, "retired", []):
                messages.info(request, f"{name} already has uploads, so it's removed from the competition instead "
                                       "of deleted. Its uploads stay under Submissions.")
        competition = form.instance
        if self._scope(request) is not ALL_REGIONS and not competition.regions.exists():
            competition.regions.set(self._scope(request))
        if not change and not competition.slots.exists():
            services.add_default_slots(competition)
            messages.info(request, "Added the default upload slots (Report, Presentation, MSA, SOW, Final invoice). "
                                   "Edit or remove the ones this competition doesn't use.")
        had_entry = competition.calendar_event_id is not None
        event = services.sync_calendar(competition, create=True)
        if event is not None and not had_entry:
            messages.info(request, "Added a calendar entry for it. It shows on the public calendar once "
                                   "the competition is published (Public calendar, below).")

    # List ---------------------------------------------------------------------------------

    @display(description="Part of", ordering="parent__name")
    def parent_link(self, obj):
        return obj.parent.name if obj.parent_id else "—"

    @display(description="Regions")
    def region_list(self, obj):
        return ", ".join(r.name for r in obj.regions.all()) or "—"

    @display(description="Entered")
    def entered(self, obj):
        return obj.entries.count()

    @display(description="Teams submitted")
    def submitted(self, obj):
        teams = services.eligible_teams(obj).count()
        done = obj.submissions.filter(is_current=True).values("team").distinct().count()
        return f"{done} of {teams}"

    # Change page --------------------------------------------------------------------------

    @display(description="Calendar entry")
    def calendar_entry(self, obj):
        event = obj.calendar_event if obj.pk else None
        if event is None:
            return "Added when the competition has a start date."
        if not event.is_published:
            state = "Hidden from the public calendar"
        elif not obj.visible_to_teams:
            state = "Shows on the public calendar once this competition is published"
        else:
            state = "On the public calendar"
        return format_html(
            "{} · <a class='text-primary-600' href='{}'>Edit the public text, link and visibility</a>. "
            "Its name, dates, type and regions come from this competition.",
            state, reverse("admin:core_event_change", args=[event.pk]),
        )

    @display(description="Under this one")
    def children_list(self, obj):
        if not obj.pk:
            return "—"
        rows = [(reverse("admin:competitions_competition_change", args=[c.pk]), c.name,
                 c.category or "", "" if c.parent_id == obj.pk else f" · part of {c.parent.name}", c.entries.count())
                for c in obj.descendants().select_related("category", "parent")]
        if not rows:
            return "None yet. Create one and pick this as its Part of."
        return format_html("<ul>{}</ul>", format_html_join(
            "", "<li><a class='text-primary-600' href='{}'>{}</a> · {}{} · {} entered</li>", rows))

    @display(description="Enter or advance teams")
    def entry_tools(self, obj):
        if not obj.pk:
            return "Save the competition first."
        links = []
        waiting = services.teams_to_enter(obj).count()
        if waiting:
            links.append(format_html("<a class='text-primary-600' href='{}'>Enter teams from its regions ({} not entered)</a>",
                                     reverse("admin:competitions_competition_enter", args=[obj.pk]), waiting))
        viewer = getattr(obj, "_viewer", None)
        if obj.parent_id and obj.entries.exists() and viewer is not None and services.can_manage(viewer, obj.parent):
            links.append(format_html("<a class='text-primary-600' href='{}'>Advance teams to {}</a>",
                                     reverse("admin:competitions_competition_advance", args=[obj.pk]), obj.parent))
        return format_html_join(mark_safe(" · "), "{}", ((link,) for link in links)) or "Every team from its regions is entered."

    @display(description="Remind teams")
    def reminder_tools(self, obj):
        if not obj.pk:
            return "Save the competition first."
        last = (f"Last sent {timezone.localtime(obj.reminded_at).strftime('%b %-d, %Y %-I:%M %p')}."
                if obj.reminded_at else "None sent yet.")
        return format_html(
            "<a class='text-primary-600' href='{}'>Send a reminder</a> about its submissions, with your own "
            "message. {}", reverse("admin:competitions_competition_remind", args=[obj.pk]), last)

    @display(description="Team Submissions")
    def submission_overview(self, obj):
        if not obj.pk:
            return "Save the competition first."
        slots, rows = services.overview(obj)
        if not rows:
            return "No teams take part yet: enter teams (Teams entered tab), and check the team states above."
        header = format_html_join("", "<th style='padding:4px 8px;text-align:left'>{}</th>", ((s.name,) for s in slots))
        body = []
        for team, cells in rows:
            tds = []
            for cell in cells:
                if cell is None:
                    tds.append(mark_safe("<td style='padding:4px 8px'>—</td>"))
                else:
                    tds.append(format_html(
                        "<td style='padding:4px 8px'><a class='portal-link' href='{}'>✓ {}</a>{}</td>",
                        reverse("competitions:download", args=[cell.pk]),
                        timezone.localtime(cell.uploaded_at).strftime("%b %-d %H:%M"),
                        mark_safe(" <strong>late</strong>") if cell.is_late else "",
                    ))
            body.append(format_html(
                "<tr><td style='padding:4px 8px'><a class='portal-link' href='{}'>{}</a> {}</td>{}</tr>",
                reverse("admin:teams_team_change", args=[team.pk]), team.team_id, team.school_name,
                format_html_join("", "{}", ((t,) for t in tds)),
            ))
        return format_html(
            "<table><thead><tr><th style='padding:4px 8px;text-align:left'>Team</th>{}</tr></thead><tbody>{}</tbody></table>",
            header, format_html_join("", "{}", ((row,) for row in body)),
        )

    # Enter and advance --------------------------------------------------------------------

    def _managed(self, request, pk):
        competition = get_object_or_404(Competition, pk=pk)
        if not services.can_manage(request.user, competition):
            raise PermissionDenied
        return competition

    def _page(self, request, competition, title, template, **context):
        return TemplateResponse(request, template, {
            **self.admin_site.each_context(request),
            "title": title, "opts": self.model._meta, "original": competition, "competition": competition,
            "change_url": reverse("admin:competitions_competition_change", args=[competition.pk]),
            **context,
        })

    def enter_view(self, request, pk):
        competition = self._managed(request, pk)
        form = TeamChoiceForm(request.POST or None, teams=services.teams_to_enter(competition))
        if request.method == "POST" and form.is_valid():
            try:
                entries = services.enter_teams(competition, form.cleaned_data["teams"], actor=request.user)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, f"Entered {len(entries)} team{'s' if len(entries) != 1 else ''}.")
                return redirect("admin:competitions_competition_change", competition.pk)
        return self._page(request, competition, f"Enter teams: {competition}",
                          "admin/competitions/competition/enter.html", form=form)

    def advance_view(self, request, pk):
        competition = self._managed(request, pk)
        parent = competition.parent
        if parent is None:
            messages.warning(request, f"{competition} isn't part of another competition.")
            return redirect("admin:competitions_competition_change", competition.pk)
        if not services.can_manage(request.user, parent):
            raise PermissionDenied
        teams = Team.objects.filter(competition_entries__competition=competition).select_related("region", "state")
        form = TeamChoiceForm(request.POST or None, teams=teams)
        form.fields["teams"].initial = []
        plan = services.advance_plan(competition, list(teams))
        if request.method == "POST" and form.is_valid():
            try:
                entries = services.advance(competition, form.cleaned_data["teams"], actor=request.user)
            except (ValidationError, PermissionDenied) as exc:
                form.add_error(None, getattr(exc, "messages", None) or str(exc)
                               or "Only Administrators can move teams to another region.")
            else:
                messages.success(request, f"Advanced {len(entries)} team{'s' if len(entries) != 1 else ''} to {parent}.")
                return redirect("admin:competitions_competition_change", competition.pk)
        return self._page(request, competition, f"Advance teams: {competition} → {parent}",
                          "admin/competitions/competition/advance.html", form=form, parent=parent, plan=plan)

    def remind_view(self, request, pk):
        competition = self._managed(request, pk)
        items = [(f"slot:{s.pk}", s.name) for s in competition.slots.filter(retired=False)]
        if not items:
            messages.warning(request, "This competition doesn't have any submission slots yet.")
            return redirect("admin:competitions_competition_change", competition.pk)
        if not competition.visible_to_teams:
            messages.warning(request, "Teams can't see this competition's submissions while it's a draft.")
        teams = Team.objects.filter(competition_entries__competition=competition)
        return reminder_page(
            self, request, title=f"Send a reminder: {competition}", items=items, teams=teams,
            back_url=reverse("admin:competitions_competition_change", args=[competition.pk]),
            intro=f"Emails teams entered in {competition}: the captain and coaches get the team's status for "
                  "the submissions you pick, with the deadline and a link.",
            subject=f"Reminder from {competition}",
            on_sent=lambda: Competition.objects.filter(pk=competition.pk).update(reminded_at=timezone.now()),
        )


@admin.register(Submission)
class SubmissionAdmin(ModelAdmin):
    """Every upload, newest first. Read-only: teams upload on their competition page."""

    list_display = ["team_link", "competition", "slot", "uploaded_at", "late_label", "ai_label", "current_label", "file_link"]
    list_filter = ["competition", "slot__name", "is_current", "is_late", "team__region"]
    search_fields = ["team__team_id", "team__school_name", "original_name", "sha256"]
    actions = ["download_zip"]
    list_per_page = 100
    readonly_fields = [
        "competition", "slot", "team", "file_link", "original_name", "size", "sha256", "uploaded_at",
        "uploaded_by", "uploaded_via", "is_current", "is_late", "ai_used", "ai_description",
    ]
    fields = readonly_fields

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related("team__region", "team__season", "competition", "slot")
        scope = region_scope(request.user, Role.ORGANIZER)
        if scope is ALL_REGIONS:
            return qs
        # Their teams' uploads, and every upload to a competition they manage.
        return qs.filter(Q(team__region_id__in=scope) | Q(competition_id__in=services.manageable_ids(request.user)))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @display(description="Team", ordering="team__team_id", header=True)
    def team_link(self, obj):
        return obj.team.team_id, obj.team.school_name

    @display(description="Late", ordering="is_late", label={"Late": "danger"})
    def late_label(self, obj):
        return "Late" if obj.is_late else ""

    @display(description="AI used")
    def ai_label(self, obj):
        return {True: "Yes", False: "No", None: "—"}[obj.ai_used]

    @display(description="Current", ordering="is_current", label={"Current": "success", "Replaced": "info"})
    def current_label(self, obj):
        return "Current" if obj.is_current else "Replaced"

    @display(description="File")
    def file_link(self, obj):
        return format_html('<a href="{}" class="portal-link">Download</a>',
                           reverse("competitions:download", args=[obj.pk]))

    @action(description="Download selected as ZIP", icon="folder_zip")
    def download_zip(self, request, queryset):
        """e.g. filter by competition and current, select all, download for graders."""
        uploads = [s for s in queryset if services.can_view_submissions(request.user, s.competition, s.team)]
        if not uploads:
            messages.warning(request, "None of the selected uploads are ones you can download.")
            return None
        spool = tempfile.TemporaryFile()
        names = set()
        with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as archive:
            for upload in uploads:
                name = f"{upload.competition.name}/{upload.team.team_id}/{upload.download_name}"
                base, n = name, 2
                while name in names:
                    name, n = base.replace(f".{upload.extension}", f" ({n}).{upload.extension}"), n + 1
                names.add(name)
                with upload.file.open("rb") as handle:
                    archive.writestr(name, handle.read())
        spool.seek(0)
        return FileResponse(spool, as_attachment=True, filename="submissions.zip", content_type="application/zip")
