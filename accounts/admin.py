import json
import logging

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.urls import reverse
from unfold.admin import ModelAdmin
from unfold.decorators import action
from unfold.widgets import UnfoldAdminCheckboxSelectMultipleWidget

from core.emails import lifetime
from core.models import log_event
from core.privacy import export_person

from .models import RoleMapping, User
from .roles import Role, has_role
from .staff import group_choices, send_welcome, set_password_link


logger = logging.getLogger(__name__)
_SET_PASSWORD_ACTION = "Email a set-password link"


def _send_password_setup(request, user):
    try:
        if send_welcome(user):
            return True
    except Exception:
        logger.exception("Could not send password setup email to %s", user.email)

    messages.warning(
        request,
        f"The password setup email for {user.email} could not be sent. "
        f"To retry, select the account in the Users list and choose “{_SET_PASSWORD_ACTION}”.",
    )
    return False


class RoleMappingForm(forms.ModelForm):
    class Meta:
        model = RoleMapping
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        role, regions = cleaned.get("role"), cleaned.get("regions")
        if role == RoleMapping.Role.ADMINISTRATOR and regions:
            self.add_error("regions", "Administrators always cover every region. Leave this empty.")
        elif role and role != RoleMapping.Role.ADMINISTRATOR and not regions:
            self.add_error("regions", "Pick at least one region.")
        return cleaned


@admin.register(RoleMapping)
class RoleMappingAdmin(ModelAdmin):
    form = RoleMappingForm
    list_display = ["group_name", "role", "region_list", "note"]
    list_filter = ["role"]
    filter_horizontal = ["regions"]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("regions")

    @admin.display(description="Regions")
    def region_list(self, obj):
        if obj.role == RoleMapping.Role.ADMINISTRATOR:
            return "Every region"
        return ", ".join(r.name for r in obj.regions.all()) or "None (grants nothing)"


class UserForm(forms.ModelForm):
    """Local staff get their groups (and so their roles) here."""

    staff_groups = forms.MultipleChoiceField(
        required=False,
        widget=UnfoldAdminCheckboxSelectMultipleWidget,
        help_text="Local staff accounts get their roles from these groups, through Role mappings.",
    )

    class Meta:
        model = User
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "staff_groups" in self.fields:
            choices = group_choices()
            current = set(self.instance.staff_groups or []) - {c for c, _ in choices}
            self.fields["staff_groups"].choices = choices + [(g, f"{g} (no role mapping)") for g in sorted(current)]


@admin.register(User)
class UserAdmin(ModelAdmin):
    form = UserForm
    list_display = ["email", "full_name", "auth_source", "staff_groups", "is_active", "last_login"]
    list_filter = ["auth_source", "is_active"]
    search_fields = ["email", "full_name"]
    actions = ["resend_welcome", "export_personal_data"]
    actions_detail = ["mark_verified", "resend_invite", "get_link"]

    def get_fields(self, request, obj=None):
        if obj is None:
            return ["email", "full_name", "staff_groups"]
        fields = ["email", "full_name", "is_active", "auth_source", "email_verified_at"]
        if obj.is_sso:
            fields += ["oidc_issuer", "oidc_sub", "oidc_groups", "oidc_synced_at"]
        elif not obj.is_superuser:
            # Groups would make the break-glass superuser local staff, which ensureadmin refuses.
            fields += ["staff_groups"]
        return fields + ["last_login", "date_joined"]

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return []
        return ["auth_source", "oidc_issuer", "oidc_sub", "oidc_groups", "oidc_synced_at",
                "last_login", "date_joined"]

    def save_model(self, request, obj, form, change):
        if not change:
            # New local staff: no password yet; they choose one from the emailed link.
            obj.set_unusable_password()
        super().save_model(request, obj, form, change)
        if change:
            return

        def send_password_setup():
            if _send_password_setup(request, obj):
                messages.success(request, f"Sent a password setup email to {obj.email}.")

        transaction.on_commit(send_password_setup, using=obj._state.db, robust=True)
        if not settings.LOCAL_STAFF_LOGIN:
            messages.warning(
                request,
                "Staff login is set to SSO only, so this account can't sign in until staff "
                "login is local or both (STAFF_LOGIN, or [auth] staff_login in portal.ini).",
            )

    @admin.action(description="Export personal data (privacy request)")
    def export_personal_data(self, request, queryset):
        """JSON of everything held about each selected person (a CCPA "right to know" request)."""
        data = [export_person(user.email) for user in queryset]
        for user in queryset:
            log_event("privacy.exported", f"Personal data exported for {user.email}.", actor=request.user)
        response = HttpResponse(json.dumps(data, indent=2, ensure_ascii=False), content_type="application/json")
        response["Content-Disposition"] = 'attachment; filename="personal-data.json"'
        return response

    # Buttons on a staff account's page: administrators only ---------------------

    def has_staff_access_permission(self, request, object_id=None):
        return has_role(request.user, Role.ADMINISTRATOR)

    def has_unverified_permission(self, request, object_id=None):
        return object_id is None or User.objects.filter(pk=object_id, email_verified_at__isnull=True).exists()

    def _invite_page(self, request, object_id, *, title, intro, submit, link=None, sends_link=True):
        if not self.has_staff_access_permission(request):
            raise PermissionDenied
        user = get_object_or_404(User, pk=object_id)
        change_url = reverse("admin:accounts_user_change", args=[user.pk])
        if user.is_sso:
            messages.error(request, "This account signs in with SSO, so it has no password to set.")
            return None, redirect(change_url)
        return user, TemplateResponse(request, "admin/accounts/user/invite.html", {
            **self.admin_site.each_context(request),
            "title": title, "intro": intro, "submit_label": submit, "link": link, "subject": user,
            "change_url": change_url, "lifetime": lifetime(settings.PASSWORD_RESET_TIMEOUT) if sends_link else None,
            "opts": self.model._meta, "original": user,
        })

    @action(description="Mark Verified", url_path="mark-verified", icon="verified",
            permissions=["staff_access", "unverified"])
    def mark_verified(self, request, object_id):
        intro = ("Mark this email address as verified without them clicking a link. "
                 "Only do this if you know the address is theirs. It's recorded in the audit log.")
        user, page = self._invite_page(request, object_id, title="Mark Verified", intro=intro, submit="Mark Verified",
                                         sends_link=False)
        if user is None or request.method != "POST":
            return page
        if User.objects.filter(pk=user.pk, email_verified_at__isnull=True).update(email_verified_at=timezone.now()):
            log_event("staff.verified", f"{user.email} marked verified by staff.", actor=request.user)
            messages.success(request, f"Marked {user.email} as verified.")
        return redirect(page.context_data["change_url"])

    @action(description="Resend Invite", url_path="resend-invite", icon="forward_to_inbox", permissions=["staff_access"])
    def resend_invite(self, request, object_id):
        user, page = self._invite_page(
            request, object_id, title="Resend Invite",
            intro="Email this person a new link to set their password.", submit="Send Invite",
        )
        if user is None or request.method != "POST":
            return page
        if _send_password_setup(request, user):
            log_event("staff.invited", f"Password setup email sent to {user.email}.", actor=request.user)
            messages.success(request, f"Sent a password setup email to {user.email}.")
        return redirect(page.context_data["change_url"])

    @action(description="Get Link", url_path="get-link", icon="link", permissions=["staff_access"])
    def get_link(self, request, object_id):
        intro = ("Show a link that lets this person set their password, to send them yourself when "
                 "the email isn't arriving. Anyone who has it can set the password, so send it only to them. "
                 "Getting it is recorded in the audit log.")
        user, page = self._invite_page(request, object_id, title="Get Link", intro=intro, submit="Show Link")
        if user is None or request.method != "POST":
            return page
        log_event("staff.link_shared", f"Staff took a set-password link for {user.email} to send themselves.",
                  actor=request.user)
        page.context_data["link"] = set_password_link(user)
        return page

    @admin.action(description=_SET_PASSWORD_ACTION)
    def resend_welcome(self, request, queryset):
        sent = 0
        skipped = False
        for user in queryset.iterator():
            if user.is_sso:
                skipped = True
            elif _send_password_setup(request, user):
                sent += 1
        if sent:
            messages.success(request, f"Sent {sent} link(s).")
        if skipped:
            messages.info(request, "SSO accounts were skipped.")


# Portal roles come from IdP groups via RoleMapping; Django's own groups are unused.
admin.site.unregister(Group)

