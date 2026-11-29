from django.contrib import admin

from .models import MarketplaceLink, MarketplaceOrder, OutboxEvent


@admin.register(MarketplaceLink)
class MarketplaceLinkAdmin(admin.ModelAdmin):
    list_display = ("restaurant", "owner", "enabled", "link_id", "mode", "busy_until", "updated_at")
    list_filter = ("enabled", "mode")
    readonly_fields = ("api_key_hash", "api_key_hint", "table", "system_user", "last_inbound_at",
                       "last_test_at", "last_test_result", "created_at", "updated_at")
    exclude = ("inbound_secret",)


@admin.register(MarketplaceOrder)
class MarketplaceOrderAdmin(admin.ModelAdmin):
    list_display = ("marketplace_order", "order", "link", "customer_name", "fulfilment", "collected_by",
                    "items_total", "received_at", "collected_at", "cancelled_at")
    list_filter = ("fulfilment", "collected_by", "cancelled_by")
    search_fields = ("marketplace_order", "order__order_number", "customer_name")
    exclude = ("pickup_code",)


@admin.register(OutboxEvent)
class OutboxEventAdmin(admin.ModelAdmin):
    list_display = ("event_id", "link", "type", "status", "attempts", "next_try_at", "sent_at", "created_at")
    list_filter = ("status", "type")
    readonly_fields = ("event_id",)
