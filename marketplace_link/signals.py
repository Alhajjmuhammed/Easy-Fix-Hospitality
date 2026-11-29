"""
Signals (connected in MarketplaceLinkConfig.ready):

- Product / category / Happy Hour changes  -> catalog.upsert or stock.update webhooks
- Order status changes of marketplace orders -> order.status webhooks
- Guard: a marketplace order can only become "served" through the pickup-code hand-over

All handlers do nothing (beyond one cheap lookup) for restaurants without the add-on.
"""
import logging

from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_init, post_save, pre_delete, pre_save

from . import outbox
from .models import MarketplaceLink, MarketplaceOrder
from .client import MarketplaceError, post_event
from .services import HandoverRequired, link_for_owner, on_status_change, report_removed

log = logging.getLogger(__name__)

PRODUCT_FIELDS = ("name", "description", "price", "is_available", "main_category_id", "sub_category_id",
                  "station", "preparation_time")


def _snapshot(instance, fields):
    return tuple(instance.__dict__.get(f) for f in fields)


# --------------------------------------------------------------------------- products

def product_post_init(sender, instance, **kwargs):
    instance._mp_snapshot = _snapshot(instance, PRODUCT_FIELDS)
    instance._mp_stock = instance.__dict__.get("available_in_stock")


def _owner_id_of_category(category):
    try:
        owner = category.get_owner()
    except Exception:  # noqa: BLE001
        return None
    return getattr(owner, "pk", None)


def product_post_save(sender, instance, created, **kwargs):
    if kwargs.get("raw"):
        return
    catalog_changed = created or instance._mp_snapshot != _snapshot(instance, PRODUCT_FIELDS)
    stock_changed = False   # dish stock is not sent to the marketplace (not counted for selling)
    instance._mp_snapshot = _snapshot(instance, PRODUCT_FIELDS)
    instance._mp_stock = instance.available_in_stock
    if not (catalog_changed or stock_changed):
        return
    try:
        link = link_for_owner(_owner_id_of_category(instance.main_category))
        if link:
            outbox.queue_products(link.pk, [instance.pk], stock_only=not catalog_changed)
    except Exception:  # noqa: BLE001 - never block saving a product
        log.exception("Marketplace: could not queue product %s", instance.pk)


def product_post_delete(sender, instance, **kwargs):
    from .services import removed_product_payload

    try:
        link = link_for_owner(_owner_id_of_category(instance.main_category))
    except Exception:  # noqa: BLE001 - the category may be going too
        link = None
    if link:
        outbox.enqueue(link, "catalog.upsert", {"products": [removed_product_payload(instance)], "full": False})


def _queue_category_products(owner_id, product_ids):
    link = link_for_owner(owner_id)
    if link and product_ids:
        outbox.queue_products(link.pk, product_ids, stock_only=False)


def main_category_post_init(sender, instance, **kwargs):
    instance._mp_snapshot = _snapshot(instance, ("name", "is_active", "image"))


def main_category_post_save(sender, instance, created, **kwargs):
    if created or kwargs.get("raw") or instance._mp_snapshot == _snapshot(instance, ("name", "is_active", "image")):
        return
    instance._mp_snapshot = _snapshot(instance, ("name", "is_active", "image"))
    try:
        _queue_category_products(_owner_id_of_category(instance),
                                 list(instance.products.values_list("pk", flat=True)))
    except Exception:  # noqa: BLE001
        log.exception("Marketplace: could not queue category %s", instance.pk)


def sub_category_post_init(sender, instance, **kwargs):
    instance._mp_snapshot = _snapshot(instance, ("name", "is_active"))


def sub_category_post_save(sender, instance, created, **kwargs):
    if created or kwargs.get("raw") or instance._mp_snapshot == _snapshot(instance, ("name", "is_active")):
        return
    instance._mp_snapshot = _snapshot(instance, ("name", "is_active"))
    try:
        _queue_category_products(_owner_id_of_category(instance.main_category),
                                 list(instance.products.values_list("pk", flat=True)))
    except Exception:  # noqa: BLE001
        log.exception("Marketplace: could not queue subcategory %s", instance.pk)


def promotion_changed(sender, instance, **kwargs):
    """Happy Hour prices change what customers pay: resend the owner's catalog."""
    if kwargs.get("raw") or not kwargs.get("action", "post_").startswith("post_"):
        return
    try:
        link = link_for_owner(getattr(instance, "owner_id", None))
        if link:
            from .services import products_for_link

            outbox.queue_products(link.pk, list(products_for_link(link).values_list("pk", flat=True)),
                                  stock_only=False)
    except Exception:  # noqa: BLE001
        log.exception("Marketplace: could not queue Happy Hour change")


# --------------------------------------------------------------------------- orders

def order_post_init(sender, instance, **kwargs):
    instance._mp_initial_status = instance.__dict__.get("status")


def order_pre_save(sender, instance, **kwargs):
    """Block "served" for marketplace orders unless it comes from the hand-over."""
    if kwargs.get("raw") or not instance.pk:
        return
    if instance.status != "served" or instance._mp_initial_status == "served":
        return
    if getattr(instance, "_marketplace_handover_ok", False):
        return
    if MarketplaceOrder.objects.filter(order_id=instance.pk, link__enabled=True).exists():
        raise HandoverRequired()


def order_post_save(sender, instance, created, **kwargs):
    if created or kwargs.get("raw"):
        instance._mp_initial_status = instance.status
        return
    old = instance._mp_initial_status
    instance._mp_initial_status = instance.status
    if old == instance.status:
        return
    try:
        on_status_change(instance, old)
    except Exception:  # noqa: BLE001 - the status change itself must not fail
        log.exception("Marketplace: could not queue status of order %s", instance.pk)


def order_pre_delete(sender, instance, **kwargs):
    """A deleted marketplace order is reported as rejected / cancelled (the outbox outlives it)."""
    try:
        report_removed(instance)
    except Exception:  # noqa: BLE001 - never block deleting an order
        log.exception("Marketplace: could not report deleted order %s", instance.pk)


def link_pre_delete(sender, instance, **kwargs):
    """
    The link (and its outbox) is being deleted: tell the marketplace the restaurant is closed,
    once, right after the commit. Best effort - the marketplace admin can also hide the branch.
    """
    if not (instance.enabled and instance.has_credentials):
        return
    import uuid

    body = {"id": str(uuid.uuid4()), "type": "outlet.status", "data": {"mode": "closed"}}

    def farewell():
        try:
            status, error = post_event(instance, body)
            if not 200 <= status < 300:
                log.warning("Marketplace: closed notice for deleted link refused: %s", error)
        except MarketplaceError as exc:
            log.warning("Marketplace: closed notice for deleted link not sent: %s", exc)

    transaction.on_commit(farewell)


def connect():
    from orders.models import Order
    from restaurant.models import HappyHourPromotion, MainCategory, Product, SubCategory

    uid = "marketplace_link"
    post_init.connect(product_post_init, sender=Product, dispatch_uid=f"{uid}.product_init")
    post_save.connect(product_post_save, sender=Product, dispatch_uid=f"{uid}.product_save")
    post_delete.connect(product_post_delete, sender=Product, dispatch_uid=f"{uid}.product_delete")
    post_init.connect(main_category_post_init, sender=MainCategory, dispatch_uid=f"{uid}.maincat_init")
    post_save.connect(main_category_post_save, sender=MainCategory, dispatch_uid=f"{uid}.maincat_save")
    post_init.connect(sub_category_post_init, sender=SubCategory, dispatch_uid=f"{uid}.subcat_init")
    post_save.connect(sub_category_post_save, sender=SubCategory, dispatch_uid=f"{uid}.subcat_save")
    post_save.connect(promotion_changed, sender=HappyHourPromotion, dispatch_uid=f"{uid}.promo_save")
    post_delete.connect(promotion_changed, sender=HappyHourPromotion, dispatch_uid=f"{uid}.promo_delete")
    for field in ("products", "main_categories", "sub_categories"):
        m2m_changed.connect(promotion_changed, sender=getattr(HappyHourPromotion, field).through,
                            dispatch_uid=f"{uid}.promo_m2m_{field}")
    post_init.connect(order_post_init, sender=Order, dispatch_uid=f"{uid}.order_init")
    pre_save.connect(order_pre_save, sender=Order, dispatch_uid=f"{uid}.order_pre_save")
    post_save.connect(order_post_save, sender=Order, dispatch_uid=f"{uid}.order_save")
    pre_delete.connect(order_pre_delete, sender=Order, dispatch_uid=f"{uid}.order_delete")
    pre_delete.connect(link_pre_delete, sender=MarketplaceLink, dispatch_uid=f"{uid}.link_delete")
