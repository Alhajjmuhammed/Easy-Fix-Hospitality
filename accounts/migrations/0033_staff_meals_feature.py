"""
Add the "Staff Meals" permission. Owners and managers can always record staff meals (in code);
this permission is what the owner switches on for cashiers and/or customer care. It starts OFF
for cashiers and customer care; it is ticked on existing manager sets so the permissions page
shows what managers can already do. Purely additive.
"""
from django.db import migrations

FEATURE = ('staff_meals', 'Staff Meals',
           'Record food given to staff (not paid, not in sales; owner and manager always can)', 'orders')


def add_feature(apps, schema_editor):
    Feature = apps.get_model('accounts', 'Feature')
    slug, name, description, category = FEATURE
    feature, _ = Feature.objects.get_or_create(slug=slug, defaults={'name': name, 'description': description,
                                                                    'category': category})
    RolePermissionSet = apps.get_model('accounts', 'RolePermissionSet')
    for rps in RolePermissionSet.objects.filter(role_name='manager'):
        rps.features.add(feature)


def remove_feature(apps, schema_editor):
    apps.get_model('accounts', 'Feature').objects.filter(slug=FEATURE[0]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0032_assign_riders_feature'),
    ]

    operations = [
        migrations.RunPython(add_feature, remove_feature),
    ]
