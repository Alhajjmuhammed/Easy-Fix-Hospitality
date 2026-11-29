"""
EasyFix Marketplace add-on ("Sell on EasyFix Marketplace").

Everything here is inert until an owner switches the add-on on for a restaurant
(MarketplaceLink.enabled). Contract: Delivery-System docs/integration-api.md (v2).

- MarketplaceLink:  one per Restaurant; credentials and the Open/Closed/Busy switch.
- MarketplaceOrder: the marketplace side of an orders.Order (customer, pickup code, rider...).
- OutboxEvent:      webhooks waiting to be sent to the marketplace (retried with backoff).
"""
import hashlib
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

# Virtual table every marketplace order is placed on (hidden from table pickers).
# TableInfo.tbl_no allows 10 characters: letters, digits, "-" and "_".
MARKETPLACE_TABLE_NO = "EF-MARKET"
SYSTEM_USERNAME_PREFIX = "easyfix-marketplace-"
SYSTEM_USER_FIRST_NAME = "EasyFix"
SYSTEM_USER_LAST_NAME = "Marketplace"
DEFAULT_MARKETPLACE_URL = "https://easyfixsoft.com"


def hash_key(raw_key: str) -> str:
    return hashlib.sha256((raw_key or "").encode()).hexdigest()


class MarketplaceLink(models.Model):
    MODE_AUTO = "auto"
    MODE_OPEN = "open"
    MODE_CLOSED = "closed"
    MODE_CHOICES = [
        (MODE_AUTO, "Normal"),
        (MODE_OPEN, "Open"),
        (MODE_CLOSED, "Closed"),
    ]

    restaurant = models.OneToOneField(
        "restaurant.Restaurant", on_delete=models.CASCADE, related_name="marketplace_link"
    )
    # Denormalised: the user operational data (tables, categories, staff) is keyed by.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="marketplace_links"
    )
    enabled = models.BooleanField(default=False)
    link_id = models.CharField(
        max_length=32, blank=True, help_text="Link id shown by EasyFix when the branch was connected"
    )
    marketplace_url = models.URLField(default=DEFAULT_MARKETPLACE_URL)
    # The marketplace sends this key as "Bearer"; only its SHA-256 is stored.
    api_key_hash = models.CharField(max_length=64, blank=True, db_index=True)
    api_key_hint = models.CharField(max_length=8, blank=True)
    # We sign everything we send to the marketplace with this secret.
    inbound_secret = models.CharField(max_length=128, blank=True)

    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default=MODE_AUTO)
    busy_until = models.DateTimeField(null=True, blank=True)

    table = models.OneToOneField(
        "restaurant.TableInfo", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="marketplace_link",
    )
    system_user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="marketplace_system_link",
    )

    last_inbound_at = models.DateTimeField(null=True, blank=True)
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_test_result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Marketplace link"

    def __str__(self):
        return f"{self.restaurant} → EasyFix Marketplace ({'on' if self.enabled else 'off'})"

    # ---- credentials
    def set_api_key(self, raw_key: str):
        raw_key = (raw_key or "").strip()
        self.api_key_hash = hash_key(raw_key) if raw_key else ""
        self.api_key_hint = raw_key[-4:] if raw_key else ""

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key_hash and self.inbound_secret and self.link_id)

    @property
    def location_id(self) -> str:
        return str(self.restaurant_id)

    # ---- open / closed
    def is_busy(self) -> bool:
        return bool(self.busy_until and self.busy_until > timezone.now())

    def accepting_orders(self) -> bool:
        return (
            self.enabled and self.restaurant.is_active
            and self.mode != self.MODE_CLOSED and not self.is_busy()
        )

    def status_label(self) -> str:
        if not self.enabled:
            return "Switched off"
        if self.mode == self.MODE_CLOSED:
            return "Closed"
        if self.is_busy():
            return f"Busy until {timezone.localtime(self.busy_until):%H:%M}"
        return "Open"

    # ---- marketplace URLs
    def hook_path(self, suffix: str = "") -> str:
        return f"/integrations/hooks/{self.link_id}/{suffix}"

    def hook_url(self, suffix: str = "") -> str:
        return self.marketplace_url.rstrip("/") + self.hook_path(suffix)


class MarketplaceOrder(models.Model):
    FULFILMENT_CHOICES = [("delivery", "Delivery"), ("pickup", "Pickup")]
    COLLECTED_BY_CHOICES = [("marketplace", "EasyFix Marketplace"), ("seller", "At the counter")]
    CANCELLED_BY_CHOICES = [("marketplace", "Customer / EasyFix"), ("restaurant", "Restaurant")]

    order = models.OneToOneField("orders.Order", on_delete=models.CASCADE, related_name="marketplace_order")
    link = models.ForeignKey(MarketplaceLink, on_delete=models.CASCADE, related_name="orders")
    marketplace_order = models.CharField(max_length=32)
    idempotency_key = models.CharField(max_length=64, blank=True)
    # Shown by the rider / customer at the counter; staff type it in. Never displayed or printed.
    pickup_code = models.CharField(max_length=12, blank=True)

    customer_name = models.CharField(max_length=150, blank=True)
    customer_phone = models.CharField(max_length=32, blank=True)
    fulfilment = models.CharField(max_length=10, choices=FULFILMENT_CHOICES, default="delivery")
    notes = models.TextField(blank=True)
    substitution = models.CharField(max_length=20, blank=True)
    scheduled_for = models.CharField(max_length=40, blank=True)

    payment_method = models.CharField(max_length=20, blank=True)
    payment_status = models.CharField(max_length=10, blank=True)
    collected_by = models.CharField(max_length=12, choices=COLLECTED_BY_CHOICES, default="marketplace")
    items_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    commission = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    seller_net = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))

    # Rider / delivery news from the marketplace (POST .../update/).
    rider = models.JSONField(default=dict, blank=True)
    delivery_event = models.CharField(max_length=30, blank=True)
    delivery_status = models.CharField(max_length=30, blank=True)
    delivery_status_label = models.CharField(max_length=60, blank=True)
    delivery_updated_at = models.DateTimeField(null=True, blank=True)

    # Highest status already reported to the marketplace (accepted < preparing < ready < collected).
    last_status_sent = models.CharField(max_length=12, blank=True)
    handover_failures = models.PositiveSmallIntegerField(default=0)
    handover_failed_at = models.DateTimeField(null=True, blank=True)

    # Timestamps for reports.
    received_at = models.DateTimeField(default=timezone.now, db_index=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=12, choices=CANCELLED_BY_CHOICES, blank=True)
    cancel_reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["link", "marketplace_order"], name="uniq_marketplace_order_per_link"),
        ]
        ordering = ["-received_at"]

    def __str__(self):
        return f"Marketplace {self.marketplace_order} → {self.order.order_number}"

    @property
    def external_ref(self) -> str:
        return str(self.order_id)

    @property
    def rider_name(self) -> str:
        return (self.rider or {}).get("name") or ""


class OutboxEvent(models.Model):
    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"  # the marketplace answered 422: can't be applied, not retried
    STATUS_CHOICES = [(STATUS_PENDING, "Waiting"), (STATUS_SENT, "Sent"), (STATUS_FAILED, "Refused")]

    link = models.ForeignKey(MarketplaceLink, on_delete=models.CASCADE, related_name="outbox")
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    type = models.CharField(max_length=32)
    data = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    attempts = models.PositiveIntegerField(default=0)
    next_try_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["link", "status", "next_try_at"], name="mpl_outbox_due_idx")]

    def __str__(self):
        return f"{self.type} {self.event_id} ({self.status})"

    def body(self) -> dict:
        return {"id": str(self.event_id), "type": self.type, "data": self.data}
