"""
Business logic of the marketplace add-on: switching it on, the catalog, marketplace
orders (create / update / cancel / hand over) and the Open/Closed/Busy switch.
"""
import logging
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from orders.models import Order, OrderItem
from restaurant.models import Product, TableInfo

from . import outbox
from .models import (
    MARKETPLACE_TABLE_NO, SYSTEM_USER_FIRST_NAME, SYSTEM_USER_LAST_NAME, SYSTEM_USERNAME_PREFIX,
    MarketplaceLink, MarketplaceOrder,
)

log = logging.getLogger(__name__)
User = get_user_model()

PAYMENT_METHOD = "marketplace"  # cashier.Payment method choice added by this add-on
MAX_HANDOVER_FAILURES = 5
HANDOVER_LOCK_MINUTES = 5
# Restaurant order status -> marketplace status (contract §4). "served" is sent as
# "collected" only by the hand-over (it needs the pickup code).
STATUS_MAP = {"confirmed": "accepted", "preparing": "preparing", "ready": "ready"}
STATUS_RANK = {"": 0, "accepted": 1, "preparing": 2, "ready": 3, "collected": 4, "rejected": 5, "cancelled": 5}
REJECT_STATUSES = {"cancelled", "customer_refused", "kitchen_error", "quality_issue", "wasted"}
HANDOVER_REQUIRED_MESSAGE = (
    "This is an EasyFix Marketplace order: use \"Hand over\" and type the pickup code "
    "the rider or customer shows you."
)


class OrderRejected(Exception):
    """The order can't be taken (409 for the marketplace)."""


class HandoverError(Exception):
    pass


class HandoverRequired(Exception):
    """Raised when something tries to mark a marketplace order served without the pickup code."""

    def __init__(self, message=HANDOVER_REQUIRED_MESSAGE):
        super().__init__(message)


# --------------------------------------------------------------------------- lookups

def owner_for(restaurant):
    """The user a restaurant's tables, categories and staff are keyed by."""
    return restaurant.branch_owner or restaurant.main_owner


def link_for_owner(owner_id, *, enabled=True):
    if not owner_id:
        return None
    qs = MarketplaceLink.objects.filter(owner_id=owner_id)
    if enabled:
        qs = qs.filter(enabled=True)
    return qs.select_related("restaurant").first()


def link_for_user(user):
    """Enabled link of the restaurant a staff member / owner works for (or None)."""
    try:
        owner = user.get_owner()
    except Exception:  # noqa: BLE001
        return None
    return link_for_owner(getattr(owner, "pk", None))


def is_marketplace_order(order) -> bool:
    return hasattr(order, "marketplace_order")


def marketplace_info(order):
    try:
        return order.marketplace_order
    except MarketplaceOrder.DoesNotExist:
        return None


def products_for_link(link):
    owner = link.owner
    return (Product.objects
            .filter(Q(main_category__owner=owner) | Q(main_category__restaurant=link.restaurant))
            .select_related("main_category", "sub_category"))


def site_url() -> str:
    return getattr(settings, "MARKETPLACE_LINK_SITE_URL", "https://hospitality.easyfixsoft.com").rstrip("/")


# --------------------------------------------------------------------------- switching on

@transaction.atomic
def ensure_setup(link: MarketplaceLink) -> MarketplaceLink:
    """Create the hidden "EF-MARKET" table and the "EasyFix Marketplace" user (idempotent)."""
    from accounts.models import Role

    owner = owner_for(link.restaurant)
    link.owner = owner
    if not link.system_user_id:
        username = f"{SYSTEM_USERNAME_PREFIX}{link.restaurant_id}"
        user = User.objects.filter(username=username).first()
        if not user:
            # A customer-role account: kept out of staff lists, never able to log in.
            role, _ = Role.objects.get_or_create(name="customer", defaults={"description": "Customer"})
            user = User(username=username, first_name=SYSTEM_USER_FIRST_NAME,
                        last_name=SYSTEM_USER_LAST_NAME, role=role, owner=owner, is_active_staff=False)
            user.set_unusable_password()
            user.save()
        link.system_user = user
    elif link.system_user.owner_id != owner.pk:
        User.objects.filter(pk=link.system_user_id).update(owner=owner)
    if not link.table_id:
        table = TableInfo.objects.filter(owner=owner, tbl_no=MARKETPLACE_TABLE_NO).first()
        if not table:
            table = TableInfo.objects.create(owner=owner, restaurant=link.restaurant,
                                             tbl_no=MARKETPLACE_TABLE_NO, capacity=1)
        link.table = table
    link.save()
    return link


# --------------------------------------------------------------------------- catalog

def _image_url(product, request=None) -> str:
    image = product.get_image()
    if not image:
        return ""
    try:
        url = image.url
    except ValueError:
        return ""
    if url.startswith("http"):
        return url
    return request.build_absolute_uri(url) if request else site_url() + url


def product_payload(product, request=None) -> dict:
    category, sub = product.main_category, product.sub_category
    active = bool(product.is_available and category.is_active and (sub is None or sub.is_active))
    ref = f"P-{product.pk}"
    # The price the customer pays (Happy Hour aware). Owner decision: marketplace prices
    # are final, tax included; no tax is added on marketplace orders.
    price = product.get_current_price()
    return {
        "ref": ref,
        "name": product.name,
        "description": product.description or "",
        "image_url": _image_url(product, request),
        "is_active": active,
        "attributes": {
            "category": category.name,
            "subcategory": sub.name if sub else "",
            "station": product.station,
            "preparation_minutes": product.preparation_time,
        },
        "variants": [{
            "ref": ref, "name": "", "sku": "", "price": str(price),
            # Dish stock is not counted for selling (orders always go through, see orders/stock.py):
            # null = always available while the dish is switched on.
            "stock": None, "is_active": active,
        }],
        "option_groups": [],
    }


def removed_product_payload(product) -> dict:
    """A deleted product: hide it on the marketplace."""
    ref = f"P-{product.pk}"
    return {"ref": ref, "name": product.name, "description": "", "image_url": "", "is_active": False,
            "attributes": {}, "variants": [{"ref": ref, "name": "", "sku": "", "price": str(product.price),
                                            "stock": 0, "is_active": False}], "option_groups": []}


def catalog_items(link, product_ids=None, request=None) -> list:
    qs = products_for_link(link).order_by("pk")
    if product_ids is not None:
        qs = qs.filter(pk__in=list(product_ids))
    return [product_payload(p, request) for p in qs]


# --------------------------------------------------------------------------- orders in

def _dec(value, field):
    try:
        d = Decimal(str(value if value not in (None, "") else "0"))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{field} must be a number.")
    if not d.is_finite() or d < 0:
        raise ValueError(f"{field} must be a positive number.")
    return d.quantize(Decimal("0.01"))


def _quantity(value) -> int:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("quantity must be a whole number.")
    if not d.is_finite() or d != d.to_integral_value() or d <= 0:
        raise ValueError("quantity must be a whole number above 0.")
    return int(d)


def parse_order(payload: dict) -> dict:
    """Validate the POST orders/ body (raises ValueError -> 400)."""
    if not isinstance(payload, dict):
        raise ValueError("Body must be a JSON object.")
    number = str(payload.get("marketplace_order") or "").strip()
    if not number or len(number) > 32:
        raise ValueError("marketplace_order is required (at most 32 characters).")
    fulfilment = payload.get("fulfilment") or "delivery"
    if fulfilment not in ("delivery", "pickup"):
        raise ValueError("fulfilment must be delivery or pickup.")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty list.")
    lines = []
    for raw in items:
        if not isinstance(raw, dict) or not raw.get("ref"):
            raise ValueError("Every item needs a ref.")
        lines.append({
            "ref": str(raw["ref"]), "name": str(raw.get("name") or "")[:200],
            "quantity": _quantity(raw.get("quantity", 1)),
            "unit_price": _dec(raw.get("unit_price"), "unit_price"),
        })
    customer = payload.get("customer") or {}
    pay = payload.get("payment") or {}
    collected_by = pay.get("collected_by") or "marketplace"
    if collected_by not in ("marketplace", "seller"):
        raise ValueError("payment.collected_by must be marketplace or seller.")
    items_total = payload.get("items_total")
    return {
        "number": number,
        "fulfilment": fulfilment,
        "pickup_code": str(payload.get("pickup_code") or "").strip()[:12],
        "customer_name": str(customer.get("name") or "")[:150] if isinstance(customer, dict) else "",
        "customer_phone": str(customer.get("phone") or "")[:32] if isinstance(customer, dict) else "",
        "notes": str(payload.get("notes") or "")[:2000],
        "substitution": str(payload.get("substitution") or "")[:20],
        "scheduled_for": str(payload.get("scheduled_for") or "")[:40],
        "payment_method": str(pay.get("method") or "")[:20],
        "payment_status": str(pay.get("status") or "")[:10],
        "collected_by": collected_by,
        "items": lines,
        "items_total": (_dec(items_total, "items_total") if items_total not in (None, "")
                        else sum((l["unit_price"] * l["quantity"] for l in lines), Decimal("0"))),
        "commission": _dec(payload.get("commission"), "commission"),
        "seller_net": _dec(payload.get("seller_net"), "seller_net"),
    }


_REF = re.compile(r"^P-(\d+)$")


def _order_number(marketplace_number: str) -> str:
    base = "MKT-" + re.sub(r"[^A-Za-z0-9]", "", marketplace_number)[:14].upper()
    number, n = base, 1
    while Order.objects.filter(order_number=number).exists():
        n += 1
        number = f"{base[:17]}-{n}"
    return number


def create_order(link: MarketplaceLink, data: dict, idempotency_key: str = ""):
    """
    Create the restaurant order. Returns (MarketplaceOrder, created).
    Raises OrderRejected (409) for unknown / unavailable items, low stock or a closed restaurant.
    """
    existing = MarketplaceOrder.objects.filter(link=link, marketplace_order=data["number"]).first()
    if existing:
        return existing, False
    if not link.accepting_orders():
        raise OrderRejected(f"{link.restaurant.name} is not taking marketplace orders right now "
                            f"({link.status_label().lower()}).")
    link = ensure_setup(link) if not (link.table_id and link.system_user_id) else link

    wanted = {}
    for line in data["items"]:
        m = _REF.match(line["ref"])
        if not m:
            raise OrderRejected(f"Unknown item {line['ref']}.")
        wanted.setdefault(int(m.group(1)), []).append(line)

    try:
        with transaction.atomic():
            # Lock the rows (plain query: FOR UPDATE can't be combined with joins on every DB).
            scoped = products_for_link(link).filter(pk__in=list(wanted)).values_list("pk", flat=True)
            products = {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=list(scoped))}
            for pid, lines in wanted.items():
                product = products.get(pid)
                name = lines[0]["name"] or f"P-{pid}"
                if not product:
                    raise OrderRejected(f"Unknown item {lines[0]['ref']} ({name}).")
                sub = product.sub_category
                if not (product.is_available and product.main_category.is_active and (sub is None or sub.is_active)):
                    raise OrderRejected(f"{product.name} is not available right now.")

            order = Order(
                order_number=_order_number(data["number"]),
                table_info=link.table,
                ordered_by=link.system_user,
                special_instructions=data["notes"],
                status="pending",
                total_amount=data["items_total"],
            )
            order.save()
            from orders.stock import take_for_item

            for pid, lines in wanted.items():
                product = products[pid]
                for line in lines:
                    item = OrderItem.objects.create(order=order, product=product, quantity=line["quantity"],
                                                    unit_price=line["unit_price"] or product.price)
                    take_for_item(item)   # same rule as every other order: never below 0, remembered on the line
            info = MarketplaceOrder.objects.create(
                order=order, link=link, marketplace_order=data["number"],
                idempotency_key=(idempotency_key or data["number"])[:64],
                pickup_code=data["pickup_code"], customer_name=data["customer_name"],
                customer_phone=data["customer_phone"], fulfilment=data["fulfilment"], notes=data["notes"],
                substitution=data["substitution"], scheduled_for=data["scheduled_for"],
                payment_method=data["payment_method"], payment_status=data["payment_status"],
                collected_by=data["collected_by"], items_total=data["items_total"],
                commission=data["commission"], seller_net=data["seller_net"],
            )
            if data["collected_by"] == "marketplace":
                record_marketplace_payment(info)
    except IntegrityError:
        # The same marketplace order arrived twice at the same moment.
        existing = MarketplaceOrder.objects.filter(link=link, marketplace_order=data["number"]).first()
        if existing:
            return existing, False
        raise
    transaction.on_commit(lambda: after_order_created(info.pk))
    return info, True


def record_marketplace_payment(info: MarketplaceOrder):
    """collected_by=marketplace: the customer paid EasyFix; nobody at the counter takes money."""
    from cashier.models import Payment

    order = info.order
    payment = Payment.objects.create(
        order=order, amount=order.total_amount, payment_method=PAYMENT_METHOD,
        processed_by=info.link.system_user, reference_number=info.marketplace_order[:50],
        notes=f"Paid via EasyFix Marketplace ({info.payment_method or 'online'})",
    )
    order.payment_status = "paid"
    order.payment_amount = order.total_amount
    order.save(update_fields=["payment_status", "payment_amount", "updated_at"])
    return payment


def after_order_created(info_id: int) -> None:
    """Print tickets, tell the kitchen screens, write the audit log (after commit, never raises)."""
    info = MarketplaceOrder.objects.select_related("order__table_info", "link").filter(pk=info_id).first()
    if not info:
        return
    order = info.order
    try:
        from orders.printing import auto_print_order

        auto_print_order(order)
    except Exception:  # noqa: BLE001
        log.exception("Marketplace order %s: auto-print failed", order.order_number)
    notify_staff(order, "new_order", f"New EasyFix Marketplace order {info.marketplace_order}")
    try:
        from accounts.security_utils import log_security_event

        log_security_event(
            event_type="order_placed", user=info.link.system_user,
            description=f"Marketplace order {info.marketplace_order} received as {order.order_number}",
            extra_data={"order_id": order.id, "marketplace_order": info.marketplace_order,
                        "total": str(order.total_amount)},
        )
    except Exception:  # noqa: BLE001
        log.exception("Marketplace order %s: audit log failed", order.order_number)


def notify_staff(order, kind: str, message: str) -> None:
    """Same channel groups place_order / update_order_status use."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        if layer is None:
            return
        owner_id = order.table_info.owner_id
        if kind == "new_order":
            event = {
                "type": "new_order", "order_id": str(order.id), "order_number": order.order_number,
                "table_number": str(order.table_info.tbl_no), "customer_name": "EasyFix Marketplace",
                "items_count": order.order_items.count(), "total_amount": str(order.total_amount),
                "message": message, "timestamp": order.created_at.isoformat(),
            }
        else:
            event = {"type": "order_status_update", "message": {
                "order_id": order.id, "order_number": order.order_number, "status": order.status,
                "status_display": order.get_status_display(), "updated_by": "EasyFix Marketplace",
                "timestamp": timezone.now().isoformat(), "text": message}}
        async_to_sync(layer.group_send)(f"restaurant_{owner_id}", event)
    except Exception as exc:  # noqa: BLE001 - live updates are a nicety; the 10 s poll covers it
        log.warning("Marketplace: live notification failed (non-critical): %s", exc)


# --------------------------------------------------------------------------- news / cancel

UPDATE_EVENTS = {"rider_assigned", "picked_up", "delivered", "completed", "failed_delivery"}
COLLECTED_EVENTS = {"picked_up", "delivered", "completed"}


def apply_update(info: MarketplaceOrder, payload: dict) -> None:
    event = str(payload.get("event") or "")
    if event and event not in UPDATE_EVENTS:
        raise ValueError(f"Unknown event '{event}'.")
    rider = payload.get("rider")
    if rider is not None and not isinstance(rider, dict):
        raise ValueError("rider must be an object or null.")
    now = timezone.now()
    with transaction.atomic():
        info = MarketplaceOrder.objects.select_for_update().select_related("order").get(pk=info.pk)
        if rider is not None:
            info.rider = {k: str(rider.get(k) or "")[:80] for k in ("name", "phone", "vehicle", "plate")}
        info.delivery_event = event[:30]
        info.delivery_status = str(payload.get("status") or "")[:30]
        info.delivery_status_label = str(payload.get("status_label") or "")[:60]
        info.delivery_updated_at = now
        info.save()
        order = info.order
        # The rider has the food: tidy the kitchen screens (no "collected" webhook back).
        if event in COLLECTED_EVENTS and order.status in ("pending", "confirmed", "preparing", "ready"):
            order._marketplace_handover_ok = True
            order._marketplace_quiet = True
            order.status = "served"
            order.save()
            MarketplaceOrder.objects.filter(pk=info.pk, collected_at__isnull=True).update(collected_at=now)
    transaction.on_commit(lambda: notify_staff(order, "status", "Marketplace delivery update"))


def cancel_from_marketplace(info: MarketplaceOrder, reason: str) -> bool:
    """Cancelled by the customer or EasyFix. Returns False when it was already cancelled."""
    with transaction.atomic():
        info = MarketplaceOrder.objects.select_for_update().select_related("order").get(pk=info.pk)
        order = info.order
        if order.status in REJECT_STATUSES:
            return False
        if order.status == "served":
            raise HandoverError("The order was already handed over.")
        from orders.stock import give_back_order

        give_back_order(order)   # puts back exactly what each line took
        void_marketplace_payments(order, reason or "Cancelled on EasyFix Marketplace")
        order._marketplace_quiet = True  # don't send "rejected" back for the marketplace's own cancel
        order.status = "cancelled"
        order.reason_if_cancelled = f"EasyFix Marketplace: {reason}".strip()[:2000] if reason else \
            "Cancelled on EasyFix Marketplace"
        order.release_table()
        order.save()
        MarketplaceOrder.objects.filter(pk=info.pk).update(
            cancelled_at=timezone.now(), cancelled_by="marketplace", cancel_reason=reason[:2000])
    transaction.on_commit(lambda: notify_staff(order, "status", f"Marketplace order {info.marketplace_order} cancelled"))
    return True


def void_marketplace_payments(order, reason: str) -> None:
    from cashier.models import Payment

    now = timezone.now()
    n = Payment.objects.filter(order=order, payment_method=PAYMENT_METHOD, is_voided=False).update(
        is_voided=True, void_reason=reason[:500], voided_at=now)
    if n:
        order.payment_status = "unpaid"


# --------------------------------------------------------------------------- hand over

def handover(order, code: str, user) -> MarketplaceOrder:
    """Staff typed the code the rider / customer shows. On a match the order is served + collected."""
    code = re.sub(r"\s+", "", code or "")
    with transaction.atomic():
        info = MarketplaceOrder.objects.select_for_update().select_related("order", "link").get(order=order)
        order = info.order
        now = timezone.now()
        if info.handover_failures >= MAX_HANDOVER_FAILURES and info.handover_failed_at and \
                (now - info.handover_failed_at).total_seconds() < HANDOVER_LOCK_MINUTES * 60:
            raise HandoverError(f"Too many wrong codes. Try again in {HANDOVER_LOCK_MINUTES} minutes "
                                f"or ask EasyFix support.")
        if order.status in REJECT_STATUSES:
            raise HandoverError("This order was cancelled.")
        if order.status == "served":
            raise HandoverError("This order was already handed over.")
        if order.status != "ready":
            raise HandoverError("Mark the order as Ready before handing it over.")
        wrong = not info.pickup_code or not code or not _same(code, info.pickup_code)
        if wrong:
            # Saved (not rolled back with the error below): counts towards the lock.
            MarketplaceOrder.objects.filter(pk=info.pk).update(
                handover_failures=F("handover_failures") + 1, handover_failed_at=now)
        else:
            order._marketplace_handover_ok = True
            order._marketplace_pickup_code = code
            order.status = "served"
            order.save()
            info.handover_failures = 0
            info.collected_at = now
            info.save(update_fields=["handover_failures", "collected_at"])
    if wrong:
        raise HandoverError("Wrong pickup code. Ask the rider or customer to show the code again.")
    return info


def _same(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a.encode(), b.encode())


# --------------------------------------------------------------------------- order status -> webhook

def on_status_change(order, old_status: str) -> None:
    """Called by the Order post_save signal when a marketplace order changes status."""
    info = marketplace_info(order)
    if not info or not info.link.enabled:
        return
    new = order.status
    now = timezone.now()
    stamps = {}
    # Accepted = the first step past "pending", whichever button staff used (some kitchens skip Confirm).
    if new in ("confirmed", "preparing", "ready", "served") and not info.accepted_at:
        stamps["accepted_at"] = now
    if new in ("ready", "served") and not info.ready_at:
        stamps["ready_at"] = now
    if new in REJECT_STATUSES and not info.cancelled_at:
        stamps.update(cancelled_at=now, cancelled_by="marketplace" if getattr(order, "_marketplace_quiet", False)
                      else "restaurant", cancel_reason=(order.reason_if_cancelled or "")[:2000])
    if stamps:
        MarketplaceOrder.objects.filter(pk=info.pk).update(**stamps)
        for k, v in stamps.items():
            setattr(info, k, v)
    if getattr(order, "_marketplace_quiet", False):
        return

    if new == "served":
        status, extra = "collected", {"pickup_code": getattr(order, "_marketplace_pickup_code", "")}
    elif new in REJECT_STATUSES:
        if info.last_status_sent in ("collected", "rejected", "cancelled"):
            return
        # The marketplace only lets a seller "reject" an order it has not accepted yet; after
        # accepting it the same news is "cancelled" (its apply_order_status accepts both).
        status = "rejected" if not info.last_status_sent else "cancelled"
        extra = {"reason": order.reason_if_cancelled or "Cancelled by the restaurant"}
    elif new in STATUS_MAP:
        status, extra = STATUS_MAP[new], {}
        # Only report progress (staff may step back to correct a mistake).
        if STATUS_RANK[status] <= STATUS_RANK.get(info.last_status_sent, 0):
            return
    else:
        return
    data = {"order": info.marketplace_order, "external_ref": info.external_ref, "status": status, "reason": ""}
    data.update(extra)
    MarketplaceOrder.objects.filter(pk=info.pk).update(last_status_sent=status)
    outbox.enqueue(info.link, "order.status", data)


def report_removed(order) -> None:
    """Staff deleted a marketplace order: tell the marketplace it won't be made (pre_delete)."""
    info = MarketplaceOrder.objects.select_related("link").filter(order_id=order.pk).first()
    if not info or not info.link.enabled or info.cancelled_at:
        return
    if order.status == "served" or info.last_status_sent in ("collected", "rejected", "cancelled"):
        return
    data = {
        "order": info.marketplace_order, "external_ref": info.external_ref,
        "status": "rejected" if not info.last_status_sent else "cancelled",
        "reason": "Order removed by the restaurant",
    }
    link_id = info.link_id

    def queue():
        # After the commit: when the whole restaurant (and so the link) was deleted, skip it.
        link = MarketplaceLink.objects.filter(pk=link_id).first()
        if link:
            outbox.enqueue(link, "order.status", data)

    transaction.on_commit(queue)


# --------------------------------------------------------------------------- outlet status

BUSY_MINUTES = 30


def mode_payload(link: MarketplaceLink) -> dict:
    """outlet.status data describing the link's current Open/Closed/Busy state."""
    if not link.enabled or link.mode == link.MODE_CLOSED:
        return {"mode": link.MODE_CLOSED}
    if link.is_busy():
        minutes = max(int((link.busy_until - timezone.now()).total_seconds() // 60) + 1, 1)
        return {"mode": link.mode, "busy_minutes": minutes}
    return {"mode": link.mode, "busy_minutes": 0}


def announce_mode(link: MarketplaceLink) -> None:
    """Switched on / off: the marketplace shows the restaurant open or closed straight away."""
    outbox.enqueue(link, "outlet.status", mode_payload(link))


def set_mode(link: MarketplaceLink, action: str) -> None:
    """Settings page buttons: open / closed / busy (30 min) / auto."""
    now = timezone.now()
    if action == "busy":
        link.busy_until = now + timedelta(minutes=BUSY_MINUTES)
        if link.mode == link.MODE_CLOSED:
            link.mode = link.MODE_OPEN
        data = {"mode": link.mode, "busy_minutes": BUSY_MINUTES}
    elif action in (link.MODE_OPEN, link.MODE_AUTO):
        link.mode, link.busy_until = action, None
        data = {"mode": action, "busy_minutes": 0}
    elif action == link.MODE_CLOSED:
        link.mode, link.busy_until = action, None
        data = {"mode": action}
    else:
        raise ValueError("Unknown action.")
    link.save(update_fields=["mode", "busy_until", "updated_at"])
    outbox.enqueue(link, "outlet.status", data)


# --------------------------------------------------------------------------- small hooks for existing views

def served_block_message(order, new_status):
    """Message when a normal status button tries to mark a marketplace order served (else None)."""
    if new_status != "served" or order.status == "served" or not order.pk:
        return None
    if MarketplaceOrder.objects.filter(order_id=order.pk, link__enabled=True).exists():
        return HANDOVER_REQUIRED_MESSAGE
    return None


def hide_marketplace_tables(tables):
    """Table pickers / table management: leave out the hidden marketplace table."""
    return tables.exclude(marketplace_link__isnull=False)


def hide_system_users(users):
    """Staff / user lists: leave out the "EasyFix Marketplace" system accounts."""
    return users.exclude(marketplace_system_link__isnull=False)
