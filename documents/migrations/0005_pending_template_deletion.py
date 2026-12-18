from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def require_empty_queues(apps, schema_editor):
    # Migrations reverse in separate transactions. Refuse before dropping
    # either queue, so the current release can still drain both.
    for model, kind in (("PendingTemplateDeletion", "template"), ("PendingFileDeletion", "file")):
        queue = apps.get_model("documents", model)
        if schema_editor.connection.vendor == "postgresql":
            table = schema_editor.quote_name(queue._meta.db_table)
            schema_editor.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
        if queue.objects.using(schema_editor.connection.alias).exists():
            raise IrreversibleError(
                f"Cannot reverse documents.0005 while {kind} deletions are queued. "
                "Run manage.py retry_file_deletions before retrying the migration."
            )


class Migration(migrations.Migration):
    dependencies = [("documents", "0004_pending_file_deletion")]

    operations = [
        migrations.CreateModel(
            name="PendingTemplateDeletion",
            fields=[
                ("requirement_id", models.BigIntegerField(primary_key=True, serialize=False)),
                ("name", models.CharField(db_index=True, max_length=255)),
            ],
        ),
        migrations.RunPython(migrations.RunPython.noop, require_empty_queues),
    ]
