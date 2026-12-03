"""
Print Day Summary on the website (same permission and numbers as the app):
  POST /orders/day-summary/print/  -> straight to the receipt printer when the restaurant's
                                      Print Client is running; otherwise says so and the page
                                      opens the printable view instead
  GET  /orders/day-summary/        -> printable view (the computer's print window)
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from accounts.models import get_owner_filter

DENIED = "You don't have permission to print the day summary. Ask the owner to allow it in Roles & Permissions."


def _summary(request):
    from orders.day_summary import build_day_summary, can_print_day_summary, summary_text
    user = request.user
    if not can_print_day_summary(user):
        return None, None, None
    owner = get_owner_filter(user)
    if owner is None:
        return None, None, None
    summary = build_day_summary(owner)
    from accounts.templatetags.restaurant_tags import get_user_currency_info
    code, sym = get_user_currency_info(user, request)       # the restaurant's currency, as on every page
    sym = sym if (sym or '').isascii() else (code or '')     # printers print plain letters only
    text = summary_text(summary, printed_by=user.get_full_name() or user.username,
                        currency=(sym + ' ') if sym else '')
    return owner, summary, text


@login_required
@require_POST
def print_day_summary(request):
    from orders.day_summary import queue_day_summary
    owner, _summary_data, text = _summary(request)
    if owner is None:
        return JsonResponse({'success': False, 'message': DENIED}, status=403)
    try:
        sent, _running = queue_day_summary(owner, text, only_if_running=True)
    except Exception:
        sent = False
    if sent:
        return JsonResponse({'success': True, 'sent': True, 'message': 'Day summary sent to the receipt printer.'})
    return JsonResponse({'success': True, 'sent': False})          # the page opens the print view


@login_required
def day_summary_page(request):
    owner, summary, text = _summary(request)
    if owner is None:
        messages.error(request, DENIED)
        return redirect('restaurant:home')
    return render(request, 'orders/day_summary_print.html', {'text': text, 'summary': summary})
