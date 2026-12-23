import os

from django.core.management.base import BaseCommand
from django.db import transaction

from accounts.models import User


class Command(BaseCommand):
    help = (
        "Create or repair the break-glass admin from ADMIN_EMAIL and ADMIN_PASSWORD. "
        "Run after migrating on every deploy: creates the superuser if missing, resets it to the "
        "stored password if that changed or it lost superuser/active, otherwise does nothing. "
        "Skips (exit 0) if either variable is unset, so the admin is optional."
    )

    def handle(self, **options):
        email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not email or not password:
            self.stdout.write("ADMIN_EMAIL or ADMIN_PASSWORD not set; skipping the break-glass admin")
            return
        with transaction.atomic():
            user = User.objects.select_for_update().filter(email__iexact=email).first()
            if user is None:
                User.objects.create_superuser(email, password)
                self.stdout.write(f"Created admin {email}")
            elif not (user.check_password(password) and user.is_superuser and user.is_staff and user.is_active):
                user.set_password(password)
                user.is_superuser = user.is_staff = user.is_active = True
                user.save()
                self.stdout.write(f"Reset admin {email} to the stored password")
            else:
                self.stdout.write(f"Admin {email} is up to date")
