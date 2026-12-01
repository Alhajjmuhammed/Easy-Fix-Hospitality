"""
Add the "Print Day Summary" permission: print the day's orders with the total, paid and unpaid.
Owners always can; it is ticked on existing manager sets (managers can see the reports anyway).
Cashiers and customer care get it only when the owner ticks it in Roles & Permissions.
Purely additive.
"""
from django.db import migrations

FEATURE = ('print_day_summary', 'Print Day Summary',
           'Print all orders of the day with the total, paid and unpaid (cashier / customer care only when allowed here)',
           'reports')


def add_feature(apps, schema_editor):
    Feature = apps.get_model('accounts', 'Feature')
    slug, name, description, category = FEATURE
    feature, _ = Feature.objects.get_or_create(slug=slug, defaults={'name': name, 'description': description,
                                                                    'category': category})
    for rps in apps.get_model('accounts', 'RolePermissionSet').objects.filter(role_name='manager'):
        rps.features.add(feature)


def remove_feature(apps, schema_editor):
    apps.get_model('accounts', 'Feature').objects.filter(slug=FEATURE[0]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0034_owner_payments_feature'),
    ]

    operations = [
        migrations.RunPython(add_feature, remove_feature),
    ]
