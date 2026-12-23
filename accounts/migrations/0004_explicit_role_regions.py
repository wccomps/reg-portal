"""Role mappings no longer read "no regions" as "every region".

Administrators always cover every region, so their region lists are cleared (no change in
access). Other roles now cover only the regions picked, so a mapping with none picked gets
every region that exists now, which is what it had before.
"""

from django.db import migrations, models


def explicit_regions(apps, schema_editor):
    RoleMapping = apps.get_model("accounts", "RoleMapping")
    Region = apps.get_model("core", "Region")
    every_region = list(Region.objects.all())
    for mapping in RoleMapping.objects.all():
        if mapping.role == "administrator":
            mapping.regions.clear()
        elif not mapping.regions.exists():
            mapping.regions.set(every_region)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0003_staff_groups"),
        ("core", "0022_region_scoped"),
    ]

    operations = [
        migrations.AlterField(
            model_name="rolemapping",
            name="regions",
            field=models.ManyToManyField(
                blank=True,
                help_text="The regions this group works on. Administrators always cover every region, "
                "so leave it empty for them; other roles need at least one.",
                to="core.region",
            ),
        ),
        migrations.RunPython(explicit_regions, migrations.RunPython.noop),
    ]
