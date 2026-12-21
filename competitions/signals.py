from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from documents.models import PendingFileDeletion

from .models import Competition, Submission


@receiver(pre_delete, sender=Submission)
def delete_submission_file(sender, instance, using, **kwargs):
    PendingFileDeletion.schedule_for_delete(sender, instance, "file", using)


@receiver(post_delete, sender=Competition)
def unpublish_calendar_entry(sender, instance, **kwargs):
    """A deleted competition's calendar entry stays (with its text) but leaves the public calendar."""
    from core.models import Event

    if instance.calendar_event_id:
        Event.objects.filter(pk=instance.calendar_event_id).update(is_published=False, is_featured=False)
