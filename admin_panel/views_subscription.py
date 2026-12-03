"""The owner's own Easy Fix subscription: plan, end date, payments and invoices (read only)."""
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from accounts.billing import notice_for, paying_owner
from accounts.models import RestaurantSubscription, SubscriptionPayment


def _owner_subscription(user):
    """Owners and main owners only: they are the ones who pay Easy Fix."""
    role = getattr(getattr(user, 'role', None), 'name', None)
    if role not in ('owner', 'main_owner'):
        return False, None
    return True, RestaurantSubscription.objects.filter(restaurant_owner=paying_owner(user)).first()


@login_required
def my_subscription(request):
    allowed, sub = _owner_subscription(request.user)
    if not allowed:
        messages.error(request, _('Only the restaurant owner can see the subscription.'))
        return redirect('admin_panel:admin_dashboard')
    return render(request, 'admin_panel/my_subscription.html', {
        'sub': sub,
        'notice': notice_for(sub),
        'days_left': (sub.subscription_end_date - date.today()).days if sub else None,
        'payments': sub.payments.all() if sub else [],
    })


@login_required
def my_invoice(request, payment_id):
    allowed, sub = _owner_subscription(request.user)
    if not allowed or sub is None:
        raise Http404
    payment = get_object_or_404(SubscriptionPayment.objects.select_related('subscription__restaurant_owner'),
                                id=payment_id, subscription=sub)
    from system_admin.views_account import invoice_context
    return render(request, 'billing/invoice.html', invoice_context(payment))
