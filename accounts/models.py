from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone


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


class User(AbstractBaseUser, PermissionsMixin):
    class Source(models.TextChoices):
        LOCAL = "local", "Local password"
        OIDC = "oidc", "Staff SSO"

    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)
    # Django admin access. Kept for the break-glass superuser; SSO
    # administrators get admin access from their groups instead (see roles.py).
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
