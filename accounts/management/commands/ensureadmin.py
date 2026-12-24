import os

from django.core.management.base import BaseCommand, CommandError

from accounts.models import User

MESSAGES = {
    "created": "Created admin {email}",
    "reset": "Reset admin {email} to the stored password",
    "current": "Admin {email} is up to date",
}


class Command(BaseCommand):
    help = (
        "Create the break-glass admin from ADMIN_EMAIL and ADMIN_PASSWORD, or restore its password, "
        "full access and verified email. Skips if either is unset; fails if the address belongs "
        "to a staff account (SSO or local staff)."
    )

    def handle(self, **options):
        email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not email or not password:
            self.stdout.write("ADMIN_EMAIL or ADMIN_PASSWORD not set; skipping the break-glass admin")
            return
        try:
            result = User.objects.ensure_break_glass(email, password)
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(MESSAGES[result].format(email=email))
