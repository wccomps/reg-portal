from django.db import migrations, models


def to_status(apps, schema_editor):
    TeamMember = apps.get_model("teams", "TeamMember")
    students = TeamMember.objects.exclude(kind="coach")
    students.filter(is_graduate=True).update(student_status="graduate")
    students.filter(is_graduate=False).update(student_status="undergraduate")


def to_flag(apps, schema_editor):
    TeamMember = apps.get_model("teams", "TeamMember")
    TeamMember.objects.filter(student_status="graduate").update(is_graduate=True)


class Migration(migrations.Migration):
    dependencies = [("teams", "0005_normalize_team_ids")]

    operations = [
        migrations.AddField(
            model_name="teammember",
            name="student_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("undergraduate", "Undergraduate student"),
                    ("graduate", "Graduate student"),
                    ("part_time", "Part-time student"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.RunPython(to_status, to_flag),
        migrations.RemoveField(model_name="teammember", name="is_graduate"),
    ]
