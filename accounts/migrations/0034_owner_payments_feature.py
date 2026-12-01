"""
Add the "Owner Panel Payments" permission: the Payments page in the owner/manager panel.
- The system admin can switch it off for a restaurant (Module access), which hides the page
  from that restaurant's owner and managers.
- The owner can switch it off for managers (Roles & Permissions).
Customer care's own payment page does not depend on it.

Nobody loses access: it is ticked on every existing manager permission set and on every
custom role that can already take payments. Purely additive.
"""
from django.db import migrations

FEATURE = ('owner_payments', 'Owner Panel Payments',
           'Payments page in the owner/manager panel: take payment for any order, receipt only when ticked',
           'payments')


def add_feature(apps, schema_editor):
    Feature = apps.get_model('accounts', 'Feature')
    slug, name, description, category = FEATURE
    feature, _ = Feature.objects.get_or_create(slug=slug, defaults={'name': name, 'description': description,
                                                                    'category': category})
    for rps in apps.get_model('accounts', 'RolePermissionSet').objects.filter(role_name='manager'):
        rps.features.add(feature)
    for role in apps.get_model('accounts', 'CustomRole').objects.filter(features__slug='process_payments').distinct():
        role.features.add(feature)


def remove_feature(apps, schema_editor):
    apps.get_model('accounts', 'Feature').objects.filter(slug=FEATURE[0]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0033_staff_meals_feature'),
    ]

    operations = [
        migrations.RunPython(add_feature, remove_feature),
    ]
