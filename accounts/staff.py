"""Local staff accounts: created by administrators, password set by the person."""

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from core.emails import absolute_url, lifetime, send_system_email

from .models import RoleMapping, User


def group_choices():
    """[(group, "group — Role: regions")] for every group in the role mappings."""
    labels = {}
    for mapping in RoleMapping.objects.prefetch_related("regions").order_by("group_name"):
        if mapping.role == RoleMapping.Role.ADMINISTRATOR:
            regions = "every region"
        else:
            regions = ", ".join(r.name for r in mapping.regions.all()) or "no regions"
        labels.setdefault(mapping.group_name, []).append(f"{mapping.get_role_display()}: {regions}")
    return [(group, f"{group} — {'; '.join(roles)}") for group, roles in labels.items()]


def set_password_link(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return absolute_url(reverse("accounts:password_reset_confirm", args=[uid, token]))


def create_local_staff(email, *, full_name="", groups=(), send_email=True):
    user = User.objects.create_user(email=email, full_name=full_name, staff_groups=list(groups))
    if send_email:
        send_welcome(user)
    return user


def send_welcome(user):
    return send_system_email(
        user.email,
        "Your staff account",
        "staff_welcome",
        {"user": user, "link": set_password_link(user), "lifetime": lifetime(settings.PASSWORD_RESET_TIMEOUT)},
    )
