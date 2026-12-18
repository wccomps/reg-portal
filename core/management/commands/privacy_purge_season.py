from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from core.models import Season
from core.privacy import RetentionError, purge_season
from documents.models import has_pending_file_deletions


class Command(BaseCommand):
    help = "Retention: delete a past season's uploaded documents and sensitive answers. Dry run unless --yes."

    def add_arguments(self, parser):
        parser.add_argument("season", help="Season code or name")
        parser.add_argument("--yes", action="store_true")

    def handle(self, season, yes=False, **options):
        found = Season.objects.filter(Q(code__iexact=season) | Q(name__iexact=season)).first()
        if found is None:
            raise CommandError(f"No season {season!r}.")
        try:
            docs, people = purge_season(found, dry_run=not yes)
        except RetentionError as exc:
            raise CommandError(str(exc)) from exc
        verb = "Removed" if yes else "Would remove"
        self.stdout.write(f"{verb} {docs} upload records and sensitive answers for {people} people/teams in {found}.")
        if yes and has_pending_file_deletions():
            self.stderr.write("File cleanup is pending on this portal. Run manage.py retry_file_deletions.")
        if not yes:
            self.stdout.write("Dry run: run again with --yes to delete.")
