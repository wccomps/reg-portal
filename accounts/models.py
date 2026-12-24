from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from core.models import log_event


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create_user(self, email, password, **extra):
        if not email:
            raise ValueError("Email is required.")
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra):
        extra.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra)

    def create_superuser(self, email, password=None, **extra):
        # Superusers are the break-glass admin: local password, full access.
        extra.setdefault("is_superuser", True)
        extra.setdefault("is_staff", True)
        extra.setdefault("email_verified_at", timezone.now())
        return self._create_user(email, password, **extra)

    def ensure_break_glass(self, email, password):
        """Create the break-glass superuser, or restore its password, full access and verified email.

        Returns "created", "reset" or "current". Raises ValueError for a staff account
        (SSO, which BREAK_GLASS_LOGIN can't disable, or local staff, which
        LOCAL_STAFF_LOGIN locks out), first removing any superuser access it was given.
        """
        email = self.normalize_email(email.strip()).lower()
        user = self.filter(email__iexact=email).first()
        if user is None:
            self.create_superuser(email, password)
            return "created"
        if user.is_sso or user.is_local_staff:
            kind = "staff SSO" if user.is_sso else "local staff"
            note = ""
            if user.is_superuser or user.is_staff:
                user.is_superuser = user.is_staff = False
                user.save(update_fields=["is_superuser", "is_staff"])
                note = " Its superuser access was removed."
                log_event("staff.superuser_removed", f"{email} lost superuser access: a {kind} account "
                          "can't be the break-glass admin.")
            raise ValueError(f"{email} is a {kind} account, so it can't be the break-glass admin.{note}")
        if (
            user.check_password(password)
            and user.is_superuser
            and user.is_staff
            and user.is_active
            and user.email_verified_at
        ):
            return "current"
        user.set_password(password)
        user.is_superuser = user.is_staff = user.is_active = True
        user.email_verified_at = user.email_verified_at or timezone.now()
        user.save()
        return "reset"


class User(AbstractBaseUser, PermissionsMixin):
    class Source(models.TextChoices):
        LOCAL = "local", "Local password"
        OIDC = "oidc", "Staff SSO"

    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)
    # Doesn't grant admin portal access (see registration/admin_site.py); set on
    # the break-glass superuser.
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)
    email_verified_at = models.DateTimeField(null=True, blank=True)

    auth_source = models.CharField(
        max_length=10, choices=Source.choices, default=Source.LOCAL
    )
    oidc_issuer = models.CharField(max_length=255, blank=True)
    oidc_sub = models.CharField(max_length=255, blank=True)
    oidc_groups = models.JSONField(
        default=list, blank=True, help_text="Groups from the IdP at last login."
    )
    oidc_synced_at = models.DateTimeField(null=True, blank=True)
    # Local staff accounts (staff login "local" or "both"): the groups an
    # administrator gives them, matched against role mappings like SSO groups.
    staff_groups = models.JSONField(
        "Staff groups", default=list, blank=True,
        help_text="For local staff accounts. Matched against role mappings, like SSO groups.",
    )

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["oidc_issuer", "oidc_sub"],
                condition=~Q(oidc_sub=""),
                name="unique_oidc_identity",
            )
        ]

    def __str__(self):
        return self.full_name or self.email

    def save(self, *args, **kwargs):
        self.email = self.email.lower()
        super().save(*args, **kwargs)

    @property
    def is_sso(self):
        return self.auth_source == self.Source.OIDC

    @property
    def is_local_staff(self):
        return not self.is_sso and bool(self.staff_groups)

    @property
    def groups_for_roles(self):
        return self.oidc_groups if self.is_sso else self.staff_groups


class RoleMapping(models.Model):
    """Maps an IdP group to a portal role. Administrators cover every region; the other roles
    cover the regions picked, and nothing if none are."""

    class Role(models.TextChoices):
        ADMINISTRATOR = "administrator", "Administrator"
        ORGANIZER = "organizer", "Organizer"
        GRADER = "grader", "Grader"
        VIEWER = "viewer", "Viewer"

    group_name = models.CharField(
        max_length=255, help_text="Exactly as it appears in the groups claim."
    )
    role = models.CharField(max_length=20, choices=Role.choices)
    regions = models.ManyToManyField(
        "core.Region",
        blank=True,
        help_text="The regions this group works on. Administrators always cover every region, "
        "so leave it empty for them; other roles need at least one.",
    )
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["group_name", "role"]
        constraints = [
            models.UniqueConstraint(
                fields=["group_name", "role"], name="unique_role_mapping"
            )
        ]

    def __str__(self):
        return f"{self.group_name} → {self.get_role_display()}"

    def scope(self):
        """None (every region) for administrators, otherwise the set of picked region IDs."""
        if self.role == self.Role.ADMINISTRATOR:
            return None
        return {r.id for r in self.regions.all()}


@receiver(pre_delete, sender="core.Region")
def protect_role_mapping_regions(sender, instance, using, **kwargs):
    # Lock against concurrent FK inserts before Django cascades through the join table.
    sender._base_manager.using(using).select_for_update().filter(pk=instance.pk).exists()
    mappings = list(RoleMapping.objects.using(using).filter(regions=instance))
    if mappings:
        raise models.ProtectedError("This region is used by role mappings.", mappings)
