from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.contrib import messages
from django.db.models import Count, Prefetch, Q, prefetch_related_objects
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action, display
from unfold.widgets import UnfoldAdminEmailInputWidget, UnfoldAdminNullBooleanSelectWidget

from accounts.roles import ALL_REGIONS, Role, has_role, region_scope
from teams import services
from teams.models import TeamMember

from .csv_specs import EventCsv, RegionCsv, RegionScheduleCsv
from .csv_tools import CsvAdminMixin
from .region_owned import RegionOwnedAdminMixin
from .models import (
    AuditEvent,
    CustomField,
    EmailLog,
    Event,
    EventCategory,
    PaymentPage,
    PortalSettings,
    PresentationRole,
    Region,
    RegionSchedule,
    Season,
    TeamState,
    TeamTransition,
    site_url,
)
from .views import feed_links


def _lock_admin_seasons():
    # Teams can enter a state in any season, so lock before binding either admin form.
    services.lock_seasons(Season.objects.values_list("pk", flat=True))


@admin.register(Season)
class SeasonAdmin(ModelAdmin):
    list_display = ["name", "code", "is_current", "registration_open"]
    list_editable = ["is_current", "registration_open"]

    def changelist_view(self, request, extra_context=None):
        if request.method == "POST" and "_save" in request.POST and self.has_change_permission(request):
            with transaction.atomic():
                _lock_admin_seasons()
                return super().changelist_view(request, extra_context)
        return super().changelist_view(request, extra_context)

    def save_model(self, request, obj, form, change):
        if change and "code" not in form.fields:
            obj.save(update_fields=form.changed_data)
        else:
            super().save_model(request, obj, form, change)


def registration_link(region, *, full=False):
    if not region.pk:
        return "Save the region to get its link."
    if not (region.active and region.selectable_at_registration):
        return "None: teams can't pick this region."
    url = region.registration_url()
    if not full:
        return format_html('<a href="{}" target="_blank" rel="noopener">Open</a>', url)
    return format_html(
        '<code>{0}</code><br><a href="{0}" target="_blank" rel="noopener">Open</a> · '
        '<a href="#" onclick="navigator.clipboard.writeText(\'{0}\');this.textContent=\'Copied\';return false;">Copy</a>'
        "<br><small>Opens team registration with this region already picked. Share it with "
        "the region's schools.</small>",
        url,
    )


@admin.register(Region)
class RegionAdmin(CsvAdminMixin, ModelAdmin):
    csv_spec = RegionCsv
    list_display = ["name", "states", "active", "selectable_at_registration", "order", "link", "edit"]
    list_display_links = ["name"]
    list_editable = ["active", "selectable_at_registration", "order"]
    prepopulated_fields = {"code": ["name"]}
    readonly_fields = ["full_link"]
    fieldsets = [
        (None, {"fields": ["full_link", "name", "code", "states"]}),
        ("Registration", {"fields": ["active", "selectable_at_registration", "order"]}),
    ]

    def changelist_view(self, request, extra_context=None):
        if request.method == "POST" and "_save" in request.POST:
            with transaction.atomic():
                return super().changelist_view(request, extra_context)
        return super().changelist_view(request, extra_context)

    def _get_list_editable_queryset(self, request, prefix):
        # Lock before binding in the same order as region and team CSVs. Django
        # matches posted forms by PK, independently of the display order.
        edited = super()._get_list_editable_queryset(request, prefix)
        return edited.order_by("pk").select_for_update()

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None:  # adding: no link yet
            fieldsets = [(None, {"fields": ["name", "code", "states"]}), *fieldsets[1:]]
        return fieldsets

    def get_deleted_objects(self, objs, request):
        from accounts.models import RoleMapping

        deleted, counts, missing_perms, protected = super().get_deleted_objects(objs, request)
        mappings = RoleMapping.objects.filter(regions__in=[obj.pk for obj in objs]).distinct()
        protected.extend(f"Role mapping: {mapping}" for mapping in mappings)
        return deleted, counts, missing_perms, protected

    @admin.display(description="Registration link")
    def link(self, obj):
        return registration_link(obj)

    @admin.display(description="Registration link")
    def full_link(self, obj):
        return registration_link(obj, full=True)

    @admin.display(description="")
    def edit(self, obj):
        return format_html(
            '<a href="{}" class="border border-base-200 rounded-default px-3 py-1.5 font-medium '
            'portal-link whitespace-nowrap">Edit</a>',
            reverse("admin:core_region_change", args=[obj.pk]),
        )


class TransitionInline(TabularInline):
    model = TeamTransition
    fk_name = "from_state"
    extra = 0
    fields = [
        "to_state", "label", "min_role", "require_reason",
        "check_verified", "check_payment", "check_roster", "notify_team", "order",
    ]


class TeamStateForm(forms.ModelForm):
    def clean_blocks_emails(self):
        blocks_emails = self.cleaned_data["blocks_emails"]
        if blocks_emails and self.instance.pk and not self.instance.blocks_emails:
            in_state = Q(team__state_id=self.instance.pk)
            conflicts = (
                TeamMember.objects.filter(in_state | Q(team__state__blocks_emails=True))
                .filter(declined_at__isnull=True)
                .order_by()
                .values("team__season_id", "email")
                .annotate(teams=Count("team_id", distinct=True), in_state=Count("pk", filter=in_state))
                .filter(teams__gt=1, in_state__gt=0)
            )
            if conflicts.exists():
                raise ValidationError(
                    "This state cannot block emails while its teams share an email with "
                    "another active team in the same season."
                )
        return blocks_emails


@admin.register(TeamState)
class TeamStateAdmin(ModelAdmin):
    form = TeamStateForm
    list_display = ["name", "team_label", "order", "is_initial", "blocks_emails", "roster_locked"]
    list_editable = ["order"]
    prepopulated_fields = {"slug": ["name"]}
    inlines = [TransitionInline]

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "POST" and object_id is not None and self.has_change_permission(request):
            with transaction.atomic():
                _lock_admin_seasons()
                return super().changeform_view(request, object_id, form_url, extra_context)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if change and "blocks_emails" not in form.fields:
            obj.save(update_fields=["order"])
        else:
            super().save_model(request, obj, form, change)


@admin.register(TeamTransition)
class TeamTransitionAdmin(ModelAdmin):
    list_display = ["from_state", "to_state", "label", "min_role", "check_verified", "check_payment"]
    list_filter = ["from_state", "to_state"]


@admin.register(PresentationRole)
class PresentationRoleAdmin(ModelAdmin):
    list_display = ["name", "order"]
    list_editable = ["order"]


@admin.register(CustomField)
class CustomFieldAdmin(RegionOwnedAdminMixin, ModelAdmin):
    """Questions for every region (administrators) and each region's own (its organizers)."""

    list_display = ["label", "asked_in", "key", "applies_to", "field_type", "required", "sensitive", "active",
                    "order"]
    list_editable = ["required", "active", "order"]
    list_filter = ["applies_to", "active", "regions"]
    search_fields = ["label", "key"]
    fieldsets = [
        (None, {"fields": ["label", "key", "help_text", "regions"]}),
        ("Answer", {"fields": ["field_type", "choices"]}),
        ("Who answers", {"fields": ["applies_to", "ask_coach", "required"]}),
        ("Visibility", {"fields": ["sensitive", "active", "order"]}),
    ]

    class Media:
        js = ["admin/js/question_choices.js"]  # Choices only for Pick one / Pick any

    @display(description="Asked in")
    def asked_in(self, obj):
        return self.region_label(obj)

    def get_readonly_fields(self, request, obj=None):
        # Answers are stored under the key, so it's fixed once created.
        return ["key"] if obj else []


@admin.register(RegionSchedule)
class RegionScheduleAdmin(CsvAdminMixin, ModelAdmin):
    """Deadlines and team rules per region. Region leaders edit their own regions."""

    csv_spec = RegionScheduleCsv

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "require_school_email":
            widget = UnfoldAdminNullBooleanSelectWidget()
            widget.choices = [("unknown", "Portal default"), ("true", "Yes"), ("false", "No")]
            kwargs["widget"] = widget
        return super().formfield_for_dbfield(db_field, request, **kwargs)
    list_display = ["region", "season", "registration_opens", "registration_closes", "roster_deadline", "rules",
                    "documents", "competitions", "link"]
    readonly_fields = ["reminder_tools"]
    list_filter = ["season", "region"]
    fieldsets = [
        (None, {"fields": ["season", "region"]}),
        ("Deadlines", {"fields": ["registration_opens", "registration_closes", "roster_deadline"]}),
        ("Team rules", {
            "description": "Leave blank to use the portal defaults (Portal settings).",
            "fields": ["min_members", "max_members", "max_alternates", "max_graduates", "require_school_email", "min_coaches", "max_coaches"],
        }),
        ("Reminders", {"fields": ["reminder_tools"]}),
    ]

    def get_inlines(self, request, obj):
        from documents.admin import DocumentRequirementInline

        return [DocumentRequirementInline]

    def get_urls(self):
        from django.urls import path

        return [
            path("<int:pk>/remind/", self.admin_site.admin_view(self.remind_view), name="core_regionschedule_remind"),
            *super().get_urls(),
        ]

    @admin.display(description="Documents")
    def documents(self, obj):
        return ", ".join(r.doc_type.name for r in obj.document_requirements.all()) or "—"

    @admin.display(description="Remind teams")
    def reminder_tools(self, obj):
        if not obj.pk:
            return "Save the schedule first."
        return format_html("<a class='portal-link' href='{}'>Send a reminder</a> about this region's documents, "
                           "with your own message.", reverse("admin:core_regionschedule_remind", args=[obj.pk]))

    def remind_view(self, request, pk):
        from django.contrib import messages
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404, redirect

        from documents.admin import reminder_page
        from teams.models import Team

        schedule = get_object_or_404(RegionSchedule.objects.select_related("region", "season"), pk=pk)
        if not has_role(request.user, Role.ORGANIZER, schedule.region):
            raise PermissionDenied
        back = reverse("admin:core_regionschedule_change", args=[schedule.pk])
        items = [(f"doc:{r.pk}", r.doc_type.name) for r in schedule.document_requirements.select_related("doc_type")]
        if not items:
            messages.warning(request, f"{schedule.region} doesn't ask for any documents yet (Documents requested).")
            return redirect(back)
        return reminder_page(
            self, request, title=f"Send a reminder: {schedule}", items=items,
            teams=Team.objects.filter(season=schedule.season, region=schedule.region), back_url=back,
            intro=f"Emails {schedule.region} teams in {schedule.season}: the captain and coaches get the team's "
                  "status for the documents you pick, with due dates and links.",
            subject=f"Reminder from {schedule.region}",
        )

    def get_changelist_instance(self, request):
        from documents.models import DocumentRequirement

        listing = super().get_changelist_instance(request)
        if listing.result_list:
            defaults = PortalSettings.load()
            for schedule in listing.result_list:
                schedule.portal_defaults = defaults
            events = Event.objects.filter(category__name__in=["Qualifier", "Wildcard", "Regional"]).select_related(
                "category"
            ).only("starts_at", "ends_at", "all_day", "category__name")
            prefetch_related_objects(
                listing.result_list,
                Prefetch("region__events", queryset=events, to_attr="competition_dates"),
                Prefetch("document_requirements", queryset=DocumentRequirement.objects.select_related("doc_type")),
            )
        return listing

    @admin.display(description="Team rules")
    def rules(self, obj):
        from .rules import rules_for

        return rules_for(obj.season, obj.region, schedule=obj, portal=obj.portal_defaults).summary()

    @admin.display(description="Registration link")
    def link(self, obj):
        return registration_link(obj.region)

    @admin.display(description="Qualifiers, wildcards & regionals")
    def competitions(self, obj):
        from .templatetags.events import event_when

        return "; ".join(f"{e.category.name} {event_when(e)}" for e in obj.region.competition_dates) or "—"

    def _scope(self, request):
        return region_scope(request.user, Role.ORGANIZER)

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related("season", "region")
        scope = self._scope(request)
        return qs if scope is ALL_REGIONS else qs.filter(region_id__in=scope)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "region":
            scope = self._scope(request)
            regions = Region.objects.filter(active=True)
            kwargs["queryset"] = regions if scope is ALL_REGIONS else regions.filter(id__in=scope)
        if db_field.name == "season" and "initial" not in kwargs:
            kwargs["initial"] = Season.current()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def _allowed(self, request, obj):
        return obj is None or has_role(request.user, Role.ORGANIZER, obj.region)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._allowed(request, obj)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and self._allowed(request, obj)


class PaymentPageForm(forms.ModelForm):
    def clean_region(self):
        region = self.cleaned_data.get("region")
        if region is None and not self.all_regions:
            raise ValidationError("Choose your region. The season's default page is set by administrators.")
        return region


@admin.register(PaymentPage)
class PaymentPageAdmin(ModelAdmin):
    """Each region writes its own payment instructions; teams see their region's page,
    or the season's default page if their region has none."""

    form = PaymentPageForm
    list_display = ["season", "page_for", "amount"]
    list_filter = ["season", "region"]
    fields = ["season", "region", "amount", "body"]

    @admin.display(description="Region", ordering="region__name")
    def page_for(self, obj):
        return obj.region or "Default (regions without their own page)"

    def _scope(self, request):
        return region_scope(request.user, Role.ORGANIZER)

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related("season", "region")
        scope = self._scope(request)
        return qs if scope is ALL_REGIONS else qs.filter(region_id__in=scope)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form.all_regions = self._scope(request) is ALL_REGIONS
        return form

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "region":
            scope = self._scope(request)
            regions = Region.objects.filter(active=True)
            kwargs["queryset"] = regions if scope is ALL_REGIONS else regions.filter(id__in=scope)
        if db_field.name == "season" and "initial" not in kwargs:
            kwargs["initial"] = Season.current()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def _allowed(self, request, obj):
        if obj is None:
            return True
        if obj.region_id is None:
            return self._scope(request) is ALL_REGIONS
        return has_role(request.user, Role.ORGANIZER, obj.region)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._allowed(request, obj)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and self._allowed(request, obj)


@admin.register(PortalSettings)
class PortalSettingsAdmin(ModelAdmin):
    fieldsets = [
        ("Default team rules", {
            "description": "Every region uses these unless its region schedule says otherwise.",
            "fields": ["min_team_members", "max_team_members", "max_alternates", "max_graduates", "min_coaches", "max_coaches", "require_school_email", "school_email_domains"],
        }),
        ("Links", {
            "description": "The address used in every link the portal generates: emails, registration and join links.",
            "fields": ["base_url"],
        }),
        ("Notifications", {"fields": ["staff_notification_email"]}),
        ("Home page", {"fields": ["home_intro", "home_events_count"]}),
        ("Privacy", {
            "description": "The public privacy policy at /privacy/, linked from every page and registration form.",
            "fields": ["organization_name", "privacy_contact_email", "privacy_policy_updated", "privacy_policy"],
        }),
        ("Events page", {"fields": ["events_page_title", "events_intro"]}),
    ]

    def has_add_permission(self, request):
        return not PortalSettings.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditEvent)
class AuditEventAdmin(ModelAdmin):
    list_display = ["created_at", "kind", "team_display", "actor_display", "message"]
    # Joined, so a link to a deleted team or user comes back empty instead of failing.
    list_select_related = ["team", "actor"]
    list_filter = ["kind"]
    search_fields = ["message", "team__team_id", "team_label", "actor__email"]
    readonly_fields = [f.name for f in AuditEvent._meta.fields]

    @admin.display(description="Team", ordering="team_label")
    def team_display(self, obj):
        if obj.team_id is not None and obj.team is None:
            return f"{obj.team_label or 'Team'} (deleted)"
        return obj.team or "–"

    @admin.display(description="Actor", ordering="actor__email")
    def actor_display(self, obj):
        if obj.actor_id is not None and obj.actor is None:
            return "(deleted user)"
        return obj.actor or "–"

    def get_object(self, request, object_id, from_field=None):
        # The detail page shows every field; load the links the same forgiving way.
        queryset = self.get_queryset(request).select_related("team", "actor")
        try:
            return queryset.get(pk=object_id)
        except (AuditEvent.DoesNotExist, ValueError):
            return None

    # The audit log is append-only.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class TestEmailForm(forms.Form):
    to = forms.EmailField(label="Send to", widget=UnfoldAdminEmailInputWidget)


@admin.register(EmailLog)
class EmailLogAdmin(ModelAdmin):
    """Every system email and whether the mail server took it. Read-only, like the audit log."""

    list_display = ["created_at", "status_label", "template", "to", "subject", "team_display"]
    list_filter = ["status", "template"]
    search_fields = ["to", "subject", "team_label", "error"]
    readonly_fields = [f.name for f in EmailLog._meta.fields]
    actions_list = ["send_test"]

    @display(description="Status", ordering="status",
              label={"Accepted by the mail server": "success", "Failed": "danger"})
    def status_label(self, obj):
        return obj.get_status_display()

    @admin.display(description="Team", ordering="team_label")
    def team_display(self, obj):
        return obj.team_label or "–"

    @action(description="Send a Test Email", url_path="send-test", icon="send")
    def send_test(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        form = TestEmailForm(request.POST or None, initial={"to": request.user.email})
        if request.method == "POST" and form.is_valid():
            from core.emails import send_system_email

            to = form.cleaned_data["to"]
            try:
                send_system_email(to, "Test email", "test", {"sender": request.user.email})
            except Exception as exc:  # shown to the admin and kept in the log
                messages.error(request, f"The mail server refused the test email to {to}: {exc}")
            else:
                messages.success(request, f"The mail server accepted the test email to {to}. "
                                          "If it doesn't arrive, check spam, then the mail provider's activity log.")
            return redirect("admin:core_emaillog_changelist")
        return TemplateResponse(request, "admin/core/emaillog/test.html", {
            **self.admin_site.each_context(request), "title": "Send a test email", "opts": self.model._meta,
            "form": form, "change_url": reverse("admin:core_emaillog_changelist"),
        })

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EventCategory)
class EventCategoryAdmin(ModelAdmin):
    list_display = ["name", "color", "is_competition_type", "order"]
    list_editable = ["is_competition_type", "order"]


@admin.register(Event)
class EventAdmin(CsvAdminMixin, ModelAdmin):
    csv_spec = EventCsv
    list_display = ["title", "category", "starts_at", "ends_at", "region_list", "competition_link",
                    "is_published", "is_featured"]
    list_filter = ["is_published", "is_featured", "category", "regions", ("competition", admin.EmptyFieldListFilter)]
    list_editable = ["is_published", "is_featured"]
    search_fields = ["title", "summary", "location"]
    date_hierarchy = "starts_at"
    filter_horizontal = ["regions"]
    fieldsets = [
        (None, {"fields": ["title", "category", "summary", "body"]}),
        ("When and where", {"fields": ["starts_at", "ends_at", "all_day", "location", "regions"]}),
        ("Link", {"fields": ["link_url", "link_label"]}),
        ("Visibility", {"fields": ["is_published", "is_featured"]}),
    ]
    list_before_template = "admin/core/event/feed_links.html"

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {}), "calendar_feeds": feed_links(),
                         "calendar_page": site_url() + reverse("event_list")}
        return super().changelist_view(request, extra_context)

    @admin.display(description="Regions")
    def region_list(self, obj):
        return ", ".join(r.name for r in obj.regions.all()) or "All"

    # A competition's calendar entry takes these from the competition.
    COMPETITION_FIELDS = ["title", "category", "starts_at", "ends_at", "regions"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("category", "competition").prefetch_related("regions")

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.linked_competition is not None:
            fields += [*self.COMPETITION_FIELDS, "competition_link"]
        return fields

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is not None and obj.linked_competition is not None:
            fieldsets = [("Competition", {
                "description": "This is a competition's calendar entry. Change its name, dates, type and "
                               "regions on the competition; the public text, link and visibility are set here. "
                               "Published or not, it stays off the public calendar while the competition is a draft.",
                "fields": ["competition_link"],
            }), *fieldsets]
        return fieldsets

    @admin.display(description="Competition")
    def competition_link(self, obj):
        competition = obj.linked_competition
        if competition is None:
            return "–"
        return format_html('<a class="portal-link" href="{}">{}</a>',
                           reverse("admin:competitions_competition_change", args=[competition.pk]), competition)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        competition = form.instance.linked_competition
        if competition is not None:
            from competitions.services import sync_calendar

            sync_calendar(competition)
