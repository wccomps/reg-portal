"""System email: verification, invitations, notifications.

Bodies are plain-text templates in templates/emails/. Staff correspondence
mailboxes (IMAP/SMTP per mailbox) arrive in Phase 2 and don't go through here.
"""

import logging

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


def absolute_url(path):
    from core.models import site_url

    return f"{site_url()}{path}"


def _team_of(context):
    team = context.get("team")
    if team is None:
        for key in ("member", "coach", "document"):
            if getattr(context.get(key), "team_id", None):
                return context[key].team
    return team


def _log(recipients, subject, template, context, status, error=""):
    from core.models import EmailLog

    team = _team_of(context)
    try:
        EmailLog.objects.create(
            to=", ".join(recipients)[:5000], subject=subject[:300], template=template[:100], status=status,
            error=error[:2000], team=team, team_label=str(team)[:250] if team is not None else "",
        )
    except Exception:  # the email log must never stop an email
        logger.exception("Couldn't record email %r to %s", template, recipients)


def send_system_email(to, subject, template, context):
    recipients = [to] if isinstance(to, str) else list(to)
    from core.models import EmailLog, site_url

    context = {"site_name": settings.SITE_NAME, "site_url": site_url(), **context}
    body = render_to_string(f"emails/{template}.txt", context)
    full_subject = f"[{settings.SITE_NAME}] {subject}"
    try:
        sent = send_mail(
            subject=full_subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=recipients,
        )
    except Exception as exc:
        logger.exception("System email %r to %s failed", template, recipients)
        _log(recipients, full_subject, template, context, EmailLog.Status.FAILED, f"{type(exc).__name__}: {exc}")
        raise
    logger.info("System email %r to %s (sent=%s)", template, recipients, sent)
    _log(recipients, full_subject, template, context,
         EmailLog.Status.SENT if sent else EmailLog.Status.FAILED, "" if sent else "The mail server accepted nothing.")
    return sent


def lifetime(seconds):
    """How long a link lasts, in words: "48 hours", "30 days"."""
    hours = seconds // 3600
    if hours < 72 or hours % 24:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{hours // 24} days"
