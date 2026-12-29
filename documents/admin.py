import tempfile
import zipfile

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import BaseInlineFormSet
from django.http import FileResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin
from unfold.admin import StackedInline
from unfold.decorators import action, display
from unfold.widgets import (
    UnfoldAdminCheckboxSelectMultipleWidget,
    UnfoldAdminRadioSelectWidget,
    UnfoldAdminTextareaWidget,
)

from accounts.roles import ALL_REGIONS, Role, region_scope
from core.region_owned import RegionOwnedAdminMixin

from . import services
from .models import Document, DocumentRequirement, DocumentType


class DocumentRequirementFormSet(BaseInlineFormSet):
    """Every-region document types can't be removed; a region asks only for those or its own."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        allowed = DocumentType.objects.for_region(getattr(self.instance, "region_id", None) or set())
        for form in self.forms + [self.empty_form]:
            field = form.fields.get("doc_type")
            if field is not None:
                field.queryset = allowed
            if form.instance.pk and form.instance.doc_type.is_global:
                if field is not None:
                    field.disabled = True
                    field.help_text = "Asked for in every region, so it can't be removed."

    def clean(self):
        super().clean()
        for form in self.forms:
            if not form.instance.pk or not self.can_delete or not self._should_delete_form(form):
                continue
            if form.instance.doc_type.is_global:
                raise ValidationError(
                    f"{form.instance.doc_type} is asked for in every region, so it can't be removed. "
                    "You can change its due date, form and instructions."
                )


class DocumentRequirementInline(StackedInline):
    """On a region schedule: the documents that region's teams provide this season."""

    model = DocumentRequirement
    formset = DocumentRequirementFormSet
    extra = 0
    fields = ["doc_type", ("required", "due_by_registration", "due_at"), "template", "instructions"]
    verbose_name_plural = "Documents requested"
    tab = True

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "instructions":
            field.widget.attrs["rows"] = 2
        return field


class ReminderForm(forms.Form):
    AUDIENCE = [("missing", "Only teams still missing something"), ("all", "Every team")]

    items = forms.MultipleChoiceField(
        widget=UnfoldAdminCheckboxSelectMultipleWidget, label="About",
        help_text="Each team's email lists its own status for these, with due dates and links.",
    )
    audience = forms.ChoiceField(choices=AUDIENCE, initial="missing", widget=UnfoldAdminRadioSelectWidget,
                                 label="Send to")
    message = forms.CharField(
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 5}), required=False, max_length=4000,
        help_text="Your message, at the top of the email. Captains and coaches get the team's list; students "
        "get a private link for outstanding documents they can still upload.",
    )

    def __init__(self, *args, items, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["items"].choices = items
        self.fields["items"].initial = [key for key, _ in items]


def reminder_page(model_admin, request, *, title, items, teams, back_url, intro, subject, on_sent=None):
    """Pick what to remind about, preview who gets it, then send. items: [("doc:<id>"|"slot:<id>", label)]."""
    form = ReminderForm(request.POST or None, items=items)
    preview = None
    if request.method == "POST" and form.is_valid():
        teams = teams.select_related("region", "season", "state").order_by("team_id")
        plans = services.plan_reminders(teams, keys=set(form.cleaned_data["items"]),
                                        missing_only=form.cleaned_data["audience"] == "missing")
        if "send" in request.POST:
            sent = services.send_reminders(plans, message=form.cleaned_data["message"], actor=request.user,
                                           subject=subject)
            if on_sent:
                on_sent()
            messages.success(request, f"Sent {sent} email{'s' if sent != 1 else ''} to {len(plans)} "
                                      f"team{'s' if len(plans) != 1 else ''}.")
            return redirect(back_url)
        preview = plans
    return TemplateResponse(request, "admin/documents/remind.html", {
        **model_admin.admin_site.each_context(request),
        "title": title, "opts": model_admin.model._meta, "change_url": back_url, "intro": intro,
        "form": form, "preview": preview,
    })


class DocumentTypeForm(forms.ModelForm):
    """Regions can change, but not out from under a schedule that chose to ask for the type.

    A type for every region was asked for automatically, so narrowing it takes those requests back."""

    narrowed = False

    class Meta:
        model = DocumentType
        fields = "__all__"

    def clean_regions(self):
        regions = self.cleaned_data.get("regions")
        if not self.instance.pk or not regions:
            return regions  # new, or now for every region (requested everywhere)
        if self.instance.is_global:
            self.narrowed = True
            return regions
        picked = {r.pk for r in regions}
        asking = (DocumentRequirement.objects.filter(doc_type=self.instance)
                  .exclude(schedule__region_id__in=picked)
                  .values_list("schedule__region__name", flat=True).distinct())
        if asking:
            raise ValidationError(
                f"{', '.join(sorted(asking))} still ask for it on their schedule. "
                "Remove it there first, or keep those regions.")
        return regions


@admin.register(DocumentType)
class DocumentTypeAdmin(RegionOwnedAdminMixin, ModelAdmin):
    """The kinds of document. Those for every region are requested in every region's schedule;
    a region's own only where its organizers ask for them. Each request has its own due date and
    may have the region's own blank form."""

    list_display = ["name", "applies_to", "asked_by", "blank_form", "viewers_can_see", "max_size_mb", "active",
                    "order"]
    list_editable = ["active", "order"]
    list_filter = ["regions", "active"]
    fieldsets = [
        (None, {"fields": ["name", "regions", "instructions", "template"]}),
        ("Who uploads", {"fields": ["applies_to", "ask_coach", "include_alternates"]}),
        ("Limits and visibility", {"fields": ["max_size_mb", "viewers_can_see", "active", "order"]}),
    ]

    form = DocumentTypeForm

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if not form.narrowed:
            return
        removed, kept = services.withdraw_type(form.instance, {r.pk for r in form.cleaned_data["regions"]})
        if removed:
            messages.info(request, f"Removed it from {removed} other region schedule{'s' if removed != 1 else ''}.")
        if kept:
            messages.warning(request, f"{', '.join(kept)} still ask for it, because teams there have uploaded "
                                      "one. Remove it on their schedule if they shouldn't.")

    @display(description="Asked for by")
    def asked_by(self, obj):
        return self.region_label(obj)

    @display(description="Blank form", boolean=True)
    def blank_form(self, obj):
        return bool(obj.template)


STATUS_LABELS = {"Submitted": "info", "Accepted": "success", "Needs a new upload": "danger"}


@admin.register(Document)
class DocumentAdmin(ModelAdmin):
    """Review and export uploads. Region leaders see their regions; Viewers only shared types."""

    list_display = ["team_link", "person", "doc_type", "own_form", "status_label", "uploaded_at", "download"]
    list_filter = ["doc_type", "status", "is_current", "team__region", "team__season",
                   "requirement__schedule__region"]
    search_fields = ["team__team_id", "team__school_name", "member__full_name", "member__email"]
    actions = ["download_zip", "mark_accepted"]
    list_per_page = 100
    fields = [
        "team", "member", "doc_type", "requirement", "download", "original_name", "size", "uploaded_at",
        "uploaded_via", "uploaded_by", "is_current", "status", "review_note", "reviewed_by", "reviewed_at",
    ]
    readonly_fields = [f for f in fields if f not in ("status", "review_note")]

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related(
            "team__region", "team__season", "member", "doc_type", "requirement__schedule__region")
        organizer = region_scope(request.user, Role.ORGANIZER)
        viewer = region_scope(request.user, Role.VIEWER)
        if organizer is ALL_REGIONS:
            return qs
        # Organizers: everything in their regions (and their regions' own forms from teams that moved),
        # and from teams in competitions they manage.
        # Viewers: shared types in theirs.
        from django.db.models import Q

        from competitions.services import manageable_ids

        shared = Q(doc_type__viewers_can_see=True) & (
            Q() if viewer is ALL_REGIONS else Q(team__region_id__in=viewer)
        )
        managed = Q(team__competition_entries__competition_id__in=manageable_ids(request.user))
        own_forms = Q(requirement__schedule__region_id__in=organizer)
        return qs.filter(pk__in=qs.filter(Q(team__region_id__in=organizer) | own_forms | managed | shared).values("pk"))

    def has_add_permission(self, request):
        return False  # uploads go through the documents page

    def has_change_permission(self, request, obj=None):
        allowed = super().has_change_permission(request, obj)
        return allowed and (obj is None or services.can_review(request.user, obj))

    @display(description="Team", ordering="team__team_id", header=True)
    def team_link(self, obj):
        return obj.team.team_id, obj.team.school_name

    @display(description="Person", ordering="member__full_name")
    def person(self, obj):
        return obj.member.full_name if obj.member else "Team"

    @display(description="For")
    def own_form(self, obj):
        return f"{obj.requirement.schedule.region}'s form" if obj.requirement_id else "Every region"

    @display(description="Status", ordering="status", label=STATUS_LABELS)
    def status_label(self, obj):
        return obj.get_status_display() if obj.is_current else "Replaced"

    @display(description="File")
    def download(self, obj):
        return format_html('<a href="{}" class="portal-link">Download</a>',
                           reverse("documents:download", args=[obj.pk]))

    def save_model(self, request, obj, form, change):
        # All other fields are read-only. A no-op save must not overwrite a concurrent upload or review.
        if change and {"status", "review_note"} & set(form.changed_data):
            services.review(obj, obj.status, note=obj.review_note, actor=request.user)

    @action(description="Download selected as ZIP", icon="folder_zip")
    def download_zip(self, request, queryset):
        """e.g. filter by Resume and region, select all, download: a resume book."""
        docs = [d for d in queryset.filter(is_current=True) if services.can_view_document(request.user, d)]
        if not docs:
            messages.warning(request, "None of the selected documents are current uploads you can download.")
            return None
        spool = tempfile.TemporaryFile()
        names = set()
        with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as archive:
            for doc in docs:
                name = f"{doc.team.region.name}/{doc.download_name}"
                base, n = name, 2
                while name in names:
                    name, n = base.replace(".pdf", f" ({n}).pdf"), n + 1
                names.add(name)
                with doc.file.open("rb") as handle:
                    archive.writestr(name, handle.read())
        spool.seek(0)
        return FileResponse(spool, as_attachment=True, filename="documents.zip", content_type="application/zip")

    @action(description="Mark selected as accepted", icon="check")
    def mark_accepted(self, request, queryset):
        count = 0
        for doc in queryset.filter(is_current=True):
            if services.can_review(request.user, doc) and doc.status != Document.Status.ACCEPTED:
                services.review(doc, Document.Status.ACCEPTED, actor=request.user)
                count += 1
        messages.success(request, f"Accepted {count} document(s).")
