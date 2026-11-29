"""
Staff / owner pages of the marketplace add-on:

- settings:  Marketplace → Settings (owners only)
- handover:  staff type the pickup code shown by the rider / customer
- poll:      tiny JSON the order screens poll every 10 s (new order → sound + refresh)
"""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_POST

from orders.models import Order

from . import outbox, services
from .client import MarketplaceError, fetch_status
from .models import DEFAULT_MARKETPLACE_URL, MarketplaceLink, MarketplaceOrder

log = logging.getLogger(__name__)

STAFF_ROLES = {"customer_care", "kitchen", "bar", "buffet", "service", "cashier",
               "owner", "main_owner", "branch_owner"}


def is_owner_user(user) -> bool:
    return bool(user.is_authenticated and (user.is_owner() or user.is_main_owner() or user.is_branch_owner()))


def owner_restaurants(user):
    from admin_panel.restaurant_utils import get_user_restaurants

    return get_user_restaurants(user)


def selected_restaurant(request):
    """?restaurant=<id> among the owner's restaurants, else the current one, else the first."""
    from admin_panel.restaurant_utils import get_restaurant_context

    restaurants = owner_restaurants(request.user)
    wanted = request.GET.get("restaurant") or request.POST.get("restaurant")
    if wanted:
        restaurant = restaurants.filter(pk=wanted).first() if str(wanted).isdigit() else None
        if restaurant is None:
            raise Http404("Restaurant not found.")
        return restaurant, restaurants
    try:
        ctx = get_restaurant_context(request.user, request.session.get("selected_restaurant_id"), request)
        current = ctx.get("current_restaurant")
    except Exception:  # noqa: BLE001
        current = None
    return (current if current and restaurants.filter(pk=current.pk).exists() else restaurants.first()), restaurants


# --------------------------------------------------------------------------- settings page

@login_required
def settings_page(request):
    if not is_owner_user(request.user):
        messages.error(request, "Only restaurant owners can manage EasyFix Marketplace.")
        return redirect("admin_panel:admin_dashboard")
    restaurant, restaurants = selected_restaurant(request)
    if restaurant is None:
        messages.error(request, "Set up your restaurant first.")
        return redirect("admin_panel:admin_dashboard")
    link = MarketplaceLink.objects.filter(restaurant=restaurant).first()

    if request.method == "POST":
        action = request.POST.get("action", "")
        if link is None:
            link = MarketplaceLink(restaurant=restaurant, owner=services.owner_for(restaurant))
        try:
            _handle_action(request, link, action)
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect(f"{reverse('marketplace_link:settings')}?restaurant={restaurant.pk}")

    health = outbox.health(link) if link and link.pk else None
    test = (link.last_test_result if link else {}) or {}
    context = {
        "restaurant": restaurant,
        "restaurants": restaurants,
        "link": link,
        "health": health,
        "default_url": DEFAULT_MARKETPLACE_URL,
        "location_id": restaurant.pk,
        "tenant_id": services.owner_for(restaurant).pk,
        "base_url": request.build_absolute_uri("/").rstrip("/"),
        "test": test,
        "test_sync_at": parse_datetime(test.get("last_catalog_sync_at") or "") if test.get("ok") else None,
        "orders_today": (MarketplaceOrder.objects.filter(link=link, received_at__date=timezone.localdate()).count()
                         if link and link.pk else 0),
    }
    return render(request, "marketplace_link/settings.html", context)


def _handle_action(request, link, action):
    post = request.POST
    if action == "save":
        was_enabled = link.enabled and link.pk
        link.enabled = post.get("enabled") == "on"
        link.link_id = (post.get("link_id") or "").strip()[:32]
        if link.link_id and not link.link_id.isdigit():
            raise ValueError("The link id is the number EasyFix gave you (e.g. 7).")
        url = (post.get("marketplace_url") or "").strip() or DEFAULT_MARKETPLACE_URL
        if not url.startswith(("https://", "http://")):
            raise ValueError("The marketplace address must start with https://")
        link.marketplace_url = url[:200]
        if post.get("api_key", "").strip():
            link.set_api_key(post["api_key"])
        if post.get("inbound_secret", "").strip():
            link.inbound_secret = post["inbound_secret"].strip()[:128]
        link.owner = services.owner_for(link.restaurant)
        link.save()
        if link.enabled:
            services.ensure_setup(link)
            if not was_enabled and link.has_credentials:
                services.announce_mode(link)  # back on: show the current Open/Closed/Busy
                outbox.queue_full_catalog(link)
        elif was_enabled:
            services.announce_mode(link)  # switched off: {"mode": "closed"} (sent even while off)
        messages.success(request, "Marketplace settings saved." if link.enabled else
                         "Saved. Selling on EasyFix Marketplace is switched off.")
    elif action == "test":
        if not link.pk or not (link.link_id and link.inbound_secret):
            raise ValueError("Enter the link id and the signing secret first.")
        try:
            data = fetch_status(link)
            result = {"ok": True, "at": timezone.now().isoformat(), **{k: data.get(k) for k in (
                "link_active", "shown_in_app", "outlet_name", "outlet_status", "closed_reason",
                "seller_approved", "products", "last_catalog_sync_at")}}
            messages.success(request, "Connected to EasyFix Marketplace.")
        except MarketplaceError as exc:
            result = {"ok": False, "at": timezone.now().isoformat(), "error": str(exc)[:300]}
            messages.error(request, f"Test failed: {exc}")
        link.last_test_at, link.last_test_result = timezone.now(), result
        link.save(update_fields=["last_test_at", "last_test_result", "updated_at"])
    elif action in ("open", "closed", "busy", "auto"):
        if not (link.pk and link.enabled):
            raise ValueError("Switch selling on EasyFix Marketplace on first.")
        services.set_mode(link, action)
        messages.success(request, f"EasyFix Marketplace now shows you as: {link.status_label()}.")
    elif action == "resend_catalog":
        if not (link.pk and link.enabled and link.has_credentials):
            raise ValueError("Switch it on and enter the EasyFix keys first.")
        n = outbox.queue_full_catalog(link)
        messages.success(request, f"Sending {n} products to EasyFix Marketplace.")
    elif action == "retry_now":
        if link.pk:
            from .models import OutboxEvent

            OutboxEvent.objects.filter(link=link, status=OutboxEvent.STATUS_PENDING).update(
                next_try_at=timezone.now())
            outbox.kick_after_commit(link.pk)
            messages.success(request, "Retrying waiting messages now.")
    else:
        raise ValueError("Unknown action.")


# --------------------------------------------------------------------------- staff: hand over / poll

def _staff_owner(user):
    if not (user.is_authenticated and user.role and user.role.name in STAFF_ROLES):
        return None
    return user.get_owner()


@login_required
@require_POST
def handover(request, order_id):
    owner = _staff_owner(request.user)
    if owner is None:
        return JsonResponse({"success": False, "message": "Access denied."}, status=403)
    order = get_object_or_404(Order, pk=order_id, table_info__owner=owner)
    if not services.is_marketplace_order(order):
        return JsonResponse({"success": False, "message": "This is not a marketplace order."}, status=400)
    try:
        services.handover(order, request.POST.get("code", ""), request.user)
    except services.HandoverError as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=400)
    services.notify_staff(order, "status", f"Order {order.order_number} handed over")
    return JsonResponse({"success": True, "message": f"Order {order.order_number} handed over. "
                                                     "EasyFix Marketplace has been told."})


@login_required
@require_GET
def poll(request):
    owner = _staff_owner(request.user)
    link = services.link_for_owner(getattr(owner, "pk", None)) if owner else None
    if not link:
        return JsonResponse({"enabled": False})
    qs = MarketplaceOrder.objects.filter(link=link)
    latest = qs.order_by("-pk").values_list("pk", flat=True).first() or 0
    newest_news = qs.exclude(delivery_updated_at=None).order_by("-delivery_updated_at") \
        .values_list("delivery_updated_at", flat=True).first()
    cancelled = qs.filter(cancelled_by="marketplace").count()
    active = qs.filter(order__status__in=["pending", "confirmed", "preparing", "ready"]).count()
    return JsonResponse({
        "enabled": True, "latest": latest, "active": active,
        "version": f"{latest}:{cancelled}:{newest_news.timestamp() if newest_news else 0}",
    })
