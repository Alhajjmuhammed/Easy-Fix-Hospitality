"""
Endpoints the marketplace calls — {base_url}/marketplace-link/v1/ (contract §3).

Every request: Authorization: Bearer <outbound_api_key>, X-Marketplace-Timestamp,
X-Marketplace-Signature = HMAC-SHA256(key, "<ts>.<raw body>") and X-Marketplace-Location.
The restaurant always comes from the link found by the key, never from the request.
"""
import functools
import hmac
import json
import logging

from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_date
from django.views.decorators.csrf import csrf_exempt

from . import services
from .models import MarketplaceLink, MarketplaceOrder, hash_key
from .signing import verify

log = logging.getLogger(__name__)

API_VERSION = "2"
CATALOG_PAGE_SIZE = 200


def _error(message, status):
    return JsonResponse({"error": message}, status=status)


def _subscription_ok(link) -> bool:
    """Blocked / expired subscriptions can't take marketplace orders (same rule as the web app)."""
    from accounts.models import RestaurantSubscription

    restaurant = link.restaurant
    payer = restaurant.parent_restaurant.main_owner if restaurant.parent_restaurant_id else restaurant.main_owner
    sub = RestaurantSubscription.objects.filter(restaurant_owner=payer).first()
    if sub is not None and not sub.is_active:
        return False
    # A branch blocked or switched off on its own (main restaurant still fine) takes no
    # marketplace orders either: its staff could not confirm or hand them over.
    return restaurant.open_owner() is not None


def marketplace_api(methods=("GET",), require_enabled=True):
    """Authenticate the marketplace (key + signature + location) and pass the link to the view."""

    def decorator(view):
        @csrf_exempt
        @functools.wraps(view)
        def wrapper(request, *args, **kwargs):
            if request.method not in methods:
                return _error(f"{'/'.join(methods)} only.", 405)
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer ") or not auth[7:].strip():
                return _error("Missing API key.", 401)
            key = auth[7:].strip()
            digest = hash_key(key)
            link = (MarketplaceLink.objects.select_related("restaurant", "owner", "table", "system_user")
                    .filter(api_key_hash=digest).first())
            if not link or not hmac.compare_digest(link.api_key_hash, digest):
                return _error("Unknown API key.", 401)
            if not verify(key, request.headers.get("X-Marketplace-Timestamp", ""),
                          request.headers.get("X-Marketplace-Signature", ""), request.body):
                return _error("Bad or expired signature.", 401)
            body = None
            if request.method == "POST":
                try:
                    body = json.loads(request.body or b"{}")
                except ValueError:
                    return _error("Body must be JSON.", 400)
                if not isinstance(body, dict):
                    return _error("Body must be a JSON object.", 400)
            locations = [request.headers.get("X-Marketplace-Location"), request.GET.get("location"),
                         (body or {}).get("location")]
            locations = [str(v) for v in locations if v not in (None, "")]
            if not locations or any(v != link.location_id for v in locations):
                return _error("Location does not match this link.", 403)
            MarketplaceLink.objects.filter(pk=link.pk).update(last_inbound_at=timezone.now())
            if require_enabled:
                if not link.enabled:
                    return _error("Selling on EasyFix Marketplace is switched off for this restaurant.", 403)
                if not _subscription_ok(link):
                    return _error("This restaurant's EasyFix subscription is not active.", 403)
            request.marketplace_body = body
            return view(request, link, *args, **kwargs)

        return wrapper

    return decorator


@marketplace_api(require_enabled=False)
def ping(request, link):
    return JsonResponse({"ok": True, "system": "restaurant", "location_name": link.restaurant.name,
                         "enabled": link.enabled, "version": API_VERSION})


@marketplace_api()
def catalog(request, link):
    try:
        page = max(int(request.GET.get("page") or 1), 1)
    except ValueError:
        return _error("page must be a number.", 400)
    qs = services.products_for_link(link).order_by("pk")
    since_raw = request.GET.get("since")
    if since_raw:
        since = parse_datetime(since_raw)
        if since is None and parse_date(since_raw):
            since = parse_datetime(since_raw + "T00:00:00")
        if since is None:
            return _error("since must be an ISO date/time.", 400)
        if timezone.is_naive(since):
            since = timezone.make_aware(since)
        qs = qs.filter(updated_at__gte=since)
    start = (page - 1) * CATALOG_PAGE_SIZE
    rows = list(qs[start:start + CATALOG_PAGE_SIZE + 1])
    more = len(rows) > CATALOG_PAGE_SIZE
    products = [services.product_payload(p, request) for p in rows[:CATALOG_PAGE_SIZE]]
    return JsonResponse({"products": products, "next_page": page + 1 if more else None})


@marketplace_api(methods=("POST",))
def orders(request, link):
    try:
        data = services.parse_order(request.marketplace_body)
    except ValueError as exc:
        return _error(str(exc), 400)
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if key and key != data["number"]:
        return _error("Idempotency-Key must be the marketplace order number.", 400)
    try:
        info, created = services.create_order(link, data, idempotency_key=key)
    except services.OrderRejected as exc:
        return _error(str(exc), 409)
    if created:
        log.info("Marketplace order %s received as %s", info.marketplace_order, info.order.order_number)
    return JsonResponse({"external_ref": info.external_ref}, status=201)


def _find(link, ref):
    if not str(ref).isdigit():
        return None
    return MarketplaceOrder.objects.select_related("order", "link").filter(link=link, order_id=int(ref)).first()


@marketplace_api(methods=("POST",))
def order_update(request, link, ref):
    info = _find(link, ref)
    if not info:
        return _error("Unknown order.", 404)
    body = request.marketplace_body
    if body.get("marketplace_order") and str(body["marketplace_order"]) != info.marketplace_order:
        return _error("marketplace_order does not match this order.", 422)
    try:
        services.apply_update(info, body)
    except ValueError as exc:
        return _error(str(exc), 400)
    return JsonResponse({"ok": True})


@marketplace_api(methods=("POST",), require_enabled=False)
def order_cancel(request, link, ref):
    # Allowed while switched off: the marketplace must always be able to release stock.
    info = _find(link, ref)
    if not info:
        return _error("Unknown order.", 404)
    reason = str(request.marketplace_body.get("reason") or "")[:500]
    try:
        cancelled = services.cancel_from_marketplace(info, reason)
    except services.HandoverError as exc:
        return _error(str(exc), 422)
    return JsonResponse({"ok": True, "already_cancelled": not cancelled})
