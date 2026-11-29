"""
Add the "Staff Meals" permission. Owners and managers can always record staff meals (in code);
this permission is what the owner switches on for cashiers and/or customer care. It starts OFF
for everyone: nothing is attached to existing role permission sets. Purely additive.
"""
from django.db import migrations

FEATURE = ('staff_meals', 'Staff Meals',
           'Record food given to staff (not paid, not in sales; owner and manager always can)', 'orders')


def add_feature(apps, schema_editor):
    Feature = apps.get_model('accounts', 'Feature')
    slug, name, description, category = FEATURE
    Feature.objects.get_or_create(slug=slug, defaults={'name': name, 'description': description,
                                                       'category': category})


def remove_feature(apps, schema_editor):
    apps.get_model('accounts', 'Feature').objects.filter(slug=FEATURE[0]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0032_assign_riders_feature'),
    ]

    operations = [
        migrations.RunPython(add_feature, remove_feature),
    ]
