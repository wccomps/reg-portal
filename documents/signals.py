from django.conf import settings
from django.db import connections, transaction
from django.db.models.signals import m2m_changed, post_save, pre_delete, pre_save
from django.dispatch import receiver

from .models import Document, DocumentRequirement, DocumentType, PendingFileDeletion, PendingTemplateDeletion


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL)
def lock_account_seasons(sender, instance, using, **kwargs):
    # Account deletion clears membership, uploader and reviewer references in
    # separate updates across seasons. Serialize before any of those writes,
    # in the same order as privacy erasure, including for a bulk deletion.
    if connections[using].features.has_select_for_update:
        from core.models import Season

        list(Season.objects.using(using).select_for_update().order_by("pk").values_list("pk", flat=True))


@receiver(pre_delete, sender=Document)
def delete_document_file(sender, instance, using, **kwargs):
    PendingFileDeletion.schedule_for_delete(sender, instance, "file", using)


@receiver(pre_delete, sender=DocumentRequirement)
def capture_template_path(sender, instance, using, **kwargs):
    # Lock only the live requirement, without blocking upload FK checks before
    # the collector's SET_NULL update. The committed candidate handles sharing.
    path = (sender._base_manager.using(using)
            .select_for_update(no_key=connections[using].features.has_select_for_no_key_update)
            .filter(pk=instance.pk).order_by().values_list("template", flat=True).first())
    if path:
        PendingTemplateDeletion.schedule(instance.pk, path, using)


@receiver(pre_save, sender=DocumentType)
def replace_type_template(sender, instance, using, **kwargs):
    # A new season-wide blank form replaces the old file, which nothing else uses.
    if instance.pk is None:
        return
    old = sender._base_manager.using(using).filter(pk=instance.pk).values_list("template", flat=True).first()
    if old and old != str(instance.template or ""):
        PendingFileDeletion.schedule(old, using)


@receiver(pre_delete, sender=DocumentType)
def delete_type_template(sender, instance, using, **kwargs):
    PendingFileDeletion.schedule_for_delete(sender, instance, "template", using)


def _request_everywhere(doc_type_pk):
    from .services import request_global_types

    doc_type = DocumentType.objects.filter(pk=doc_type_pk).first()
    if doc_type is not None:
        request_global_types(doc_type=doc_type)  # does nothing unless it's for every region and active


@receiver(post_save, sender=DocumentType)
def request_global_type_everywhere(sender, instance, created, raw=False, **kwargs):
    # After the commit: the admin saves a new type's regions after the type itself, and a type
    # made for some regions must not be requested everywhere in between.
    if not raw:
        transaction.on_commit(lambda pk=instance.pk: _request_everywhere(pk))


@receiver(m2m_changed, sender=DocumentType.regions.through)
def request_type_made_global(sender, instance, action, reverse, **kwargs):
    if action in ("post_remove", "post_clear") and not reverse:
        transaction.on_commit(lambda pk=instance.pk: _request_everywhere(pk))


@receiver(post_save, sender="core.RegionSchedule")
def request_global_types_for_schedule(sender, instance, created, raw=False, **kwargs):
    if not raw:
        from .services import request_global_types

        request_global_types(schedule=instance)
