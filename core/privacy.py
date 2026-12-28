"""Personal-data requests (CCPA/CPRA "right to know" and "right to delete") and retention.

Used by the `privacy_export`, `privacy_erase` and `privacy_purge_season`
management commands and the Users admin's "Export personal data" action.
"""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q

from core.models import AuditEvent, CustomField, EmailLog, Season, log_event

REMOVED_NAME = "Removed person"


def _iso(value):
    return value.isoformat() if value else None


def export_person(email):
    """Everything the portal holds about one email address, as JSON-ready data."""
    from documents.models import Document
    from teams.models import TeamMember

    email = email.strip().lower()
    User = get_user_model()
    user = User.objects.filter(email=email).first()
    members = TeamMember.objects.filter(email=email).select_related("team__season", "team__region", "presentation_role")
    data = {"email": email, "account": None, "team_memberships": [], "documents": [], "activity": []}
    if user:
        data["account"] = {
            "email": user.email,
            "full_name": user.full_name,
            "sign_in": user.auth_source,
            "joined": _iso(user.date_joined),
            "last_login": _iso(user.last_login),
            "email_verified": _iso(user.email_verified_at),
        }
    questions = {q.key: q.label for q in CustomField.objects.all()}
    for m in members:
        data["team_memberships"].append({
            "team_id": m.team.team_id,
            "school": m.team.school_name,
            "region": str(m.team.region),
            "season": str(m.team.season),
            "role": m.get_kind_display(),
            "full_name": m.full_name,
            "alternate": m.is_alternate,
            "student_status": m.get_student_status_display(),
            "presentation_role": str(m.presentation_role or ""),
            "email_verified": _iso(m.email_verified_at),
            "answers": {questions.get(k, k): v for k, v in (m.answers or {}).items()},
            "added": _iso(m.created_at),
        })
    for doc in Document.objects.filter(member__in=members).select_related("doc_type", "member__team"):
        data["documents"].append({
            "team_id": doc.member.team.team_id,
            "type": doc.doc_type.name,
            "file_name": doc.original_name,
            "uploaded": _iso(doc.uploaded_at),
            "status": doc.get_status_display(),
        })
    mentions = Q(message__icontains=email)
    events = AuditEvent.objects.filter((Q(actor=user) | mentions) if user else mentions)
    for e in events.select_related("team").order_by("created_at"):
        data["activity"].append({
            "when": _iso(e.created_at), "team": e.team.team_id if e.team else None, "event": e.message,
        })
    return data


def erase_plan(email):
    """What erase_person would do, as human-readable lines (nothing is changed)."""
    from teams.models import TeamMember

    email = email.strip().lower()
    user = get_user_model().objects.filter(email=email).first()
    members = TeamMember.objects.filter(email=email).select_related("team")
    return _erase_plan(email, user, members)


def _erase_plan(email, user, members):
    from teams.models import TeamMember

    lines = []
    if user:
        lines.append(f"Delete the account {email}" + (" (staff)" if user.is_staff or user.is_sso else ""))
    for m in members:
        if m.kind == TeamMember.Kind.MEMBER:
            lines.append(f"Remove {m.full_name} from {m.team.team_id} and delete their documents")
        else:
            lines.append(
                f"Anonymize the {m.get_kind_display().lower()} of {m.team.team_id} (name, email, answers) "
                "and delete their documents; the team keeps the slot"
            )
    count = AuditEvent.objects.filter(message__icontains=email).count()
    if count:
        lines.append(f"Remove the email from {count} timeline entr{'y' if count == 1 else 'ies'}")
    sent = EmailLog.objects.filter(to__icontains=email).count()
    if sent:
        lines.append(f"Delete {sent} email log entr{'y' if sent == 1 else 'ies'}")
    return lines


@transaction.atomic
def erase_person(email, *, actor=None):
    """Delete or anonymize everything held about this email. Returns erase_plan's lines."""
    from teams.models import TeamMember
    from teams.services import lock_seasons

    email = email.strip().lower()
    # Roster writers can claim the email in any season. Uploads lock the
    # team, so acquire those locks before collecting the documents to erase.
    lock_seasons(Season.objects.values_list("pk", flat=True))
    members = list(
        TeamMember.objects.filter(email=email).select_related("team")
        .select_for_update(of=("team",), no_key=True).order_by("team_id", "pk")
    )
    user = get_user_model().objects.filter(email=email).first()
    plan = _erase_plan(email, user, members)
    names = set()
    for m in members:
        names.add(m.full_name)
        m.documents.all().delete()  # files are removed by documents.signals
        team = m.team
        if m.kind == TeamMember.Kind.MEMBER:
            m.delete()
        else:
            m.full_name = REMOVED_NAME
            m.email = f"removed-{m.pk}@invalid.invalid"
            m.answers = {}
            m.user = None
            m.save()
        log_event("privacy.erased", "A person's data was erased at their request.", team=team, actor=actor)
    if user:
        names.add(user.full_name)
        user.delete()
    EmailLog.objects.filter(to__icontains=email).delete()
    for event in AuditEvent.objects.filter(message__icontains=email):
        message = event.message.replace(email, "[removed]")
        for name in filter(None, names):
            message = message.replace(name, "[removed]")
        event.message = message
        event.save(update_fields=["message"])
    return plan


class RetentionError(Exception):
    """The selected season cannot be purged."""


@transaction.atomic
def purge_season(season, *, dry_run=True):
    """Retention: delete a past season's uploaded documents, competition submissions and sensitive answers.

    Teams, names and emails stay (for history and next season's checks);
    resumes, media releases and answers marked sensitive (e.g. medical) go.
    Returns (documents, people_with_sensitive_answers).
    """
    from documents.models import Document
    from teams.models import Team, TeamMember

    from competitions.models import Submission

    seasons = Season.objects.filter(pk=season.pk)
    if not dry_run:
        seasons = seasons.select_for_update()
    if not seasons.filter(is_current=False).exists():
        raise RetentionError("Purge only past seasons. The selected season is current or no longer exists.")

    season_teams = Team.objects.filter(season=season)
    if not dry_run:
        # Acquire parent locks in the same order as bulk team deletion before removing files.
        season_teams = season_teams.select_for_update(no_key=True).order_by("pk")
    documents = Document.objects.filter(team__season=season)
    submissions = Submission.objects.filter(team__season=season)
    sensitive = list(CustomField.objects.filter(sensitive=True).values_list("key", flat=True))
    teams = [t for t in season_teams if any(k in (t.answers or {}) for k in sensitive)]
    people = [
        m for m in TeamMember.objects.filter(team__season=season)
        if any(k in (m.answers or {}) for k in sensitive)
    ]
    answer_count = len(people) + len(teams)
    if dry_run:
        return documents.count() + submissions.count(), answer_count
    _, deleted_documents = documents.delete()
    _, deleted_submissions = submissions.delete()
    upload_count = deleted_documents.get(Document._meta.label, 0) + deleted_submissions.get(Submission._meta.label, 0)
    for obj in [*people, *teams]:
        obj.answers = {k: v for k, v in obj.answers.items() if k not in sensitive}
        obj.save(update_fields=["answers"])
    log_event("privacy.purged", f"Removed {upload_count} upload records and sensitive answers for {season}.")
    return upload_count, answer_count
