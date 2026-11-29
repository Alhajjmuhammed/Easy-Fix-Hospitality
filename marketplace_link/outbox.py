"""
Outbox of webhooks for the marketplace (contract §4).

Events are stored first, then sent right after the surrounding transaction commits
(in a short background thread) and retried with backoff by the management command
`marketplace_send_outbox` (systemd timer). A repeated event id is ignored by the
marketplace, so resending is always safe. 422 = can't be applied: logged, not retried.

Catalog / stock changes made inside one transaction (e.g. an order lowering the stock
of five products) are coalesced into one event per link, built from the database
after the commit so the marketplace always gets the committed values.
"""
import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.db.models import Q
from django.utils import timezone

from .client import MarketplaceError, post_event
from .models import MarketplaceLink, OutboxEvent

log = logging.getLogger(__name__)

BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600
CLAIM_SECONDS = 120          # an event being sent is not picked up again for this long
CATALOG_CHUNK = 500          # products per catalog.upsert event
HEAD_OF_LINE_ATTEMPTS = 5    # after this many failures an event stops holding back newer ones
PERMANENT_STATUSES = {400, 422}  # bad data / can't be applied: resending won't help

_local = threading.local()


def send_immediately() -> bool:
    return getattr(settings, "MARKETPLACE_LINK_SEND_IMMEDIATELY", True)


# --------------------------------------------------------------------------- queueing

def enqueue(link: MarketplaceLink, type_: str, data: dict) -> OutboxEvent:
    """Store one event and send it after the current transaction commits."""
    event = OutboxEvent.objects.create(link=link, type=type_, data=data)
    kick_after_commit(link.pk)
    return event


def _buffer() -> dict:
    if not hasattr(_local, "buffer"):
        _local.buffer = {}
    return _local.buffer


def queue_products(link_id: int, product_ids, *, stock_only: bool) -> None:
    """
    Remember that these products changed; one catalog.upsert / stock.update per link is
    created when the transaction commits (or immediately outside a transaction).
    """
    buf = _buffer().setdefault(link_id, {"catalog": set(), "stock": set()})
    buf["stock" if stock_only else "catalog"].update(int(p) for p in product_ids)
    # Registering more than once is harmless: the first callback empties the buffer.
    transaction.on_commit(flush_product_buffer)


def flush_product_buffer() -> None:
    from .services import catalog_items  # local import: services imports this module

    pending, _local.buffer = _buffer(), {}
    for link_id, refs in pending.items():
        link = MarketplaceLink.objects.filter(pk=link_id, enabled=True).select_related("restaurant").first()
        if not link:
            continue
        catalog_ids = refs["catalog"]
        stock_ids = refs["stock"] - catalog_ids  # a catalog upsert already carries the stock
        try:
            if catalog_ids:
                products = catalog_items(link, product_ids=catalog_ids)
                if products:
                    OutboxEvent.objects.create(link=link, type="catalog.upsert",
                                               data={"products": products, "full": False})
            if stock_ids:
                items = stock_items(link, stock_ids)
                if items:
                    OutboxEvent.objects.create(link=link, type="stock.update", data={"items": items})
        except Exception:  # noqa: BLE001 - never break the user's action over a webhook
            log.exception("Marketplace: could not queue catalog changes for link %s", link_id)
            continue
        kick(link.pk)


def stock_items(link, product_ids) -> list:
    from .services import products_for_link

    return [
        {"ref": f"P-{p.pk}", "stock": None}   # not counted for selling
        for p in products_for_link(link).filter(pk__in=product_ids)
    ]


def queue_full_catalog(link: MarketplaceLink) -> int:
    """"Resend catalog": every product, in chunks. Returns the number of products."""
    from .services import catalog_items

    products = catalog_items(link)
    if len(products) <= CATALOG_CHUNK:
        # One event can say full=True: the marketplace hides products not in the list.
        OutboxEvent.objects.create(link=link, type="catalog.upsert", data={"products": products, "full": True})
    else:
        for i in range(0, len(products), CATALOG_CHUNK):
            OutboxEvent.objects.create(link=link, type="catalog.upsert",
                                       data={"products": products[i:i + CATALOG_CHUNK], "full": False})
    kick_after_commit(link.pk)
    return len(products)


# --------------------------------------------------------------------------- sending

def kick_after_commit(link_id: int) -> None:
    transaction.on_commit(lambda: kick(link_id))


def kick(link_id: int) -> None:
    """Try to send a link's due events now, without making the user wait."""
    if not send_immediately():
        return
    thread = threading.Thread(target=_send_in_thread, args=(link_id,), daemon=True,
                              name=f"marketplace-outbox-{link_id}")
    thread.start()


def _send_in_thread(link_id: int) -> None:
    close_old_connections()
    try:
        send_due(link_id=link_id)
    except Exception:  # noqa: BLE001
        log.exception("Marketplace: background send failed for link %s", link_id)
    finally:
        connection.close()


def may_send(link, event) -> bool:
    """While switched off only the "closed" notice goes out."""
    return link.enabled or (event.type == "outlet.status" and event.data.get("mode") == "closed")


def backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_BASE_SECONDS * 2 ** max(attempts - 1, 0), BACKOFF_MAX_SECONDS))


def _claim(event: OutboxEvent, now) -> bool:
    return bool(
        OutboxEvent.objects.filter(pk=event.pk, status=OutboxEvent.STATUS_PENDING, next_try_at__lte=now)
        .update(next_try_at=now + timedelta(seconds=CLAIM_SECONDS))
    )


def deliver(event: OutboxEvent) -> bool:
    """Send one event; record the outcome. True = done (sent or refused for good)."""
    link = event.link
    now = timezone.now()
    try:
        status, error = post_event(link, event.body())
    except MarketplaceError as exc:
        status, error = None, str(exc)
    if status is not None and 200 <= status < 300:
        OutboxEvent.objects.filter(pk=event.pk).update(
            status=OutboxEvent.STATUS_SENT, sent_at=now, attempts=event.attempts + 1, last_error="")
        return True
    if status in PERMANENT_STATUSES:
        log.warning("Marketplace refused %s %s: %s", event.type, event.event_id, error)
        OutboxEvent.objects.filter(pk=event.pk).update(
            status=OutboxEvent.STATUS_FAILED, attempts=event.attempts + 1, last_error=error[:2000])
        return True
    attempts = event.attempts + 1
    OutboxEvent.objects.filter(pk=event.pk).update(
        attempts=attempts, next_try_at=now + backoff(attempts), last_error=(error or "Unknown error")[:2000])
    log.info("Marketplace: %s %s not delivered (attempt %s): %s", event.type, event.event_id, attempts, error)
    return False


def send_due(link_id=None, limit: int = 200) -> dict:
    """
    Send due events, oldest first. Per link we stop at the first failure so the
    marketplace receives order statuses in the order they happened.
    """
    now = timezone.now()
    # Switched-off links still send their pending "closed" notice (see may_send()).
    links = MarketplaceLink.objects.filter(Q(enabled=True) | Q(outbox__status=OutboxEvent.STATUS_PENDING,
                                                               outbox__type="outlet.status")).distinct()
    if link_id is not None:
        links = links.filter(pk=link_id)
    result = {"sent": 0, "failed": 0, "refused": 0}
    for link in links:
        if not link.has_credentials:
            continue
        pending = OutboxEvent.objects.filter(link=link, status=OutboxEvent.STATUS_PENDING).order_by("id")[:limit]
        for event in pending:
            if not may_send(link, event):
                continue  # kept until the add-on is switched on again
            if event.next_try_at > now:
                if event.attempts >= HEAD_OF_LINE_ATTEMPTS:
                    continue  # long-failing event: don't let it hold back newer ones
                break  # waiting for its retry (or being sent): keep the order
            if not _claim(event, now):
                break  # another worker is sending this link's events
            event.link = link
            if deliver(event):
                event.refresh_from_db(fields=["status"])
                result["sent" if event.status == OutboxEvent.STATUS_SENT else "refused"] += 1
            else:
                result["failed"] += 1
                break  # later events wait for the next run (keeps the order of statuses)
    return result


def health(link: MarketplaceLink) -> dict:
    qs = OutboxEvent.objects.filter(link=link)
    pending = qs.filter(status=OutboxEvent.STATUS_PENDING)
    last_problem = qs.exclude(last_error="").order_by("-id").first()
    return {
        "pending": pending.count(),
        "retrying": pending.filter(attempts__gt=0).count(),
        "refused": qs.filter(status=OutboxEvent.STATUS_FAILED).count(),
        "last_sent_at": qs.filter(status=OutboxEvent.STATUS_SENT).order_by("-sent_at")
                          .values_list("sent_at", flat=True).first(),
        "last_error": last_problem.last_error if last_problem else "",
        "last_error_at": last_problem.created_at if last_problem else None,
    }
