from django.core.management.base import BaseCommand

from core.privacy import erase_person, erase_plan
from documents.models import has_pending_file_deletions


class Command(BaseCommand):
    help = "Erase an email address's personal data (a 'right to delete' request). Shows the plan unless --yes."

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--yes", action="store_true", help="Actually erase (can't be undone).")

    def handle(self, email, yes=False, **options):
        plan = erase_person(email) if yes else erase_plan(email)
        for line in plan:
            self.stdout.write(f"- {line}")
        if not plan:
            self.stdout.write(f"No matching database records for {email}.")
        elif yes:
            self.stdout.write(self.style.SUCCESS("Database records erased."))
        else:
            self.stdout.write("Dry run: nothing changed. Run again with --yes to erase.")
        if has_pending_file_deletions():
            self.stderr.write("File cleanup is pending on this portal. Run manage.py retry_file_deletions.")
