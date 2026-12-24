import logging

import requests

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend, ModelBackend
from django.core.exceptions import SuspiciousOperation
from django.utils import timezone
from mozilla_django_oidc.auth import OIDCAuthenticationBackend

from .roles import Role, has_role

logger = logging.getLogger(__name__)
User = get_user_model()


class LocalBackend(ModelBackend):
    """Email + password, for team accounts, local staff and the break-glass superuser.

    SSO accounts never authenticate here, so registering a local account can't
    be used to get into a staff identity.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        if username:
            username = username.strip().lower()
        user = super().authenticate(request, username=username, password=password, **kwargs)
        if user is None or user.is_sso:
            return None
        if user.is_superuser and not settings.BREAK_GLASS_LOGIN:
            return None
        if user.is_local_staff and not settings.LOCAL_STAFF_LOGIN:
            return None
        return user


# Admin portal permissions for roles below Administrator. Region limits are
# applied per team by TeamAdmin, not here.
ROLE_PERMISSIONS = {
    Role.ORGANIZER: {
        "teams.add_team",
        "teams.view_team",
        "teams.change_team",
        "teams.view_teammember",
        "teams.add_teammember",
        "teams.change_teammember",
        "teams.delete_teammember",
        "core.view_regionschedule",
        "core.add_regionschedule",
        "core.change_regionschedule",
        "core.view_paymentpage",
        "core.add_paymentpage",
        "core.change_paymentpage",
        "competitions.view_competition",
        "competitions.add_competition",
        "competitions.change_competition",
        "competitions.delete_competition",
        "competitions.view_competitionentry",
        "competitions.add_competitionentry",
        "competitions.change_competitionentry",
        "competitions.delete_competitionentry",
        "competitions.view_submissionslot",
        "competitions.add_submissionslot",
        "competitions.change_submissionslot",
        "competitions.delete_submissionslot",
        "competitions.view_submission",
        "documents.view_document",
        "documents.change_document",
        "documents.view_documentrequirement",
        "documents.add_documentrequirement",
        "documents.change_documentrequirement",
        "documents.delete_documentrequirement",
        # Every-region ones read-only; their regions' own to manage (see core.region_owned).
        "documents.view_documenttype",
        "documents.add_documenttype",
        "documents.change_documenttype",
        "documents.delete_documenttype",
        "core.view_customfield",
        "core.add_customfield",
        "core.change_customfield",
        "core.delete_customfield",
    },
    Role.VIEWER: {"teams.view_team", "teams.view_teammember", "documents.view_document"},
}


class RolePermissionBackend(BaseBackend):
    """Model permissions from portal roles (which come from SSO groups).

    Administrators get everything. Organizers and Viewers only get team pages.
    """

    def _perms(self, user_obj):
        perms = set()
        for role, granted in ROLE_PERMISSIONS.items():
            if has_role(user_obj, role):
                perms |= granted
        return perms

    def has_perm(self, user_obj, perm, obj=None):
        return has_role(user_obj, Role.ADMINISTRATOR) or perm in self._perms(user_obj)

    def has_module_perms(self, user_obj, app_label):
        if has_role(user_obj, Role.ADMINISTRATOR):
            return True
        return any(perm.startswith(f"{app_label}.") for perm in self._perms(user_obj))


def display_name(claims):
    name = claims.get("name")
    if not name:
        name = " ".join(
            part for part in (claims.get("given_name"), claims.get("family_name")) if part
        )
    return name or claims.get("preferred_username") or ""


def extract_groups(claims):
    groups = claims.get(settings.OIDC_GROUPS_CLAIM) or []
    if isinstance(groups, str):
        groups = [groups]
    return sorted({str(g) for g in groups})


class StaffOIDCBackend(OIDCAuthenticationBackend):
    """Generic OIDC login for staff, keyed on the (issuer, sub) pair."""

    def authenticate(self, request, **kwargs):
        try:
            return super().authenticate(request, **kwargs)
        except requests.RequestException as exc:
            # e.g. a wrong client secret (invalid_client) or the provider being down: send the
            # user to the "staff login failed" page instead of a 500, and log why.
            logger.error("OIDC login failed talking to the provider: %s", exc)
            return None

    def get_userinfo(self, access_token, id_token, payload):
        # The base backend verifies the ID token's signature and nonce, not issuer or audience.
        issuer = settings.OIDC_OP_ISSUER
        if not isinstance(issuer, str) or not issuer or payload.get("iss") != issuer:
            raise SuspiciousOperation("ID token issuer does not match the configured issuer.")

        client_id = self.OIDC_RP_CLIENT_ID
        audiences = payload.get("aud")
        if not isinstance(audiences, list):
            audiences = [audiences]
        if client_id not in audiences or not all(isinstance(a, str) and a for a in audiences):
            raise SuspiciousOperation("ID token audience does not include this client.")
        if (len(audiences) > 1 or "azp" in payload) and payload.get("azp") != client_id:
            raise SuspiciousOperation("ID token authorized party does not match this client.")

        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise SuspiciousOperation("ID token has no subject.")
        userinfo = super().get_userinfo(access_token, id_token, payload)
        if not isinstance(userinfo, dict) or userinfo.get("sub") != subject:
            raise SuspiciousOperation("UserInfo subject does not match the ID token.")
        # Subject-bound UserInfo can fill gaps, but cannot override signed claims.
        return {**userinfo, **payload}

    def verify_claims(self, claims):
        email = claims.get("email")
        return isinstance(email, str) and bool(email.strip())

    def filter_users_by_claims(self, claims):
        return User.objects.filter(oidc_issuer=claims["iss"], oidc_sub=claims["sub"])

    def create_user(self, claims):
        email = claims["email"].strip().lower()
        if User.objects.filter(email=email).exists():
            # A team account already owns this address. Don't merge: an SSO
            # identity must never take over a local account, or vice versa.
            raise SuspiciousOperation(
                f"SSO email {email} already belongs to a portal account."
            )
        user = User(
            email=email,
            auth_source=User.Source.OIDC,
            oidc_issuer=claims["iss"],
            oidc_sub=claims["sub"],
            email_verified_at=timezone.now(),
        )
        user.set_unusable_password()
        return self._sync(user, claims, update_email=False)

    def update_user(self, user, claims):
        return self._sync(user, claims, update_email=True)

    def _sync(self, user, claims, *, update_email):
        if update_email:
            email = claims["email"].strip().lower()
            if email != user.email:
                if User.objects.filter(email=email).exclude(pk=user.pk).exists():
                    logger.warning(
                        "Not changing %s to %s: address belongs to another account.",
                        user.email,
                        email,
                    )
                else:
                    user.email = email
        user.full_name = display_name(claims) or user.full_name
        user.oidc_groups = extract_groups(claims)
        user.oidc_synced_at = timezone.now()
        user.save()
        logger.info("Staff SSO login: %s groups=%s", user.email, user.oidc_groups)
        return user
