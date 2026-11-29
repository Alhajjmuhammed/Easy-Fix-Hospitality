import json
import time
from decimal import Decimal

from django.test import TestCase, override_settings

from accounts.models import Role, User
from marketplace_link import services
from marketplace_link.models import MarketplaceLink
from marketplace_link.signing import sign
from restaurant.models import MainCategory, Product, Restaurant, TableInfo

API_KEY = "test-outbound-key-0123456789"
SECRET = "test-inbound-secret-abcdef"


def role(name):
    return Role.objects.get_or_create(name=name)[0]


@override_settings(MARKETPLACE_LINK_SEND_IMMEDIATELY=False, USE_PRINT_QUEUE=True)
class MarketplaceTestCase(TestCase):
    """A restaurant with the add-on switched on, one product and a normal table."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner1", password="pw-owner-123", role=role("main_owner"),
                                             restaurant_name="Mama Pizza")
        cls.restaurant = Restaurant.objects.create(name="Mama Pizza", address="Dar", main_owner=cls.owner,
                                                   is_main_restaurant=True, tax_rate=Decimal("0.1800"))
        cls.category = MainCategory.objects.create(owner=cls.owner, restaurant=cls.restaurant, name="Food")
        cls.product = Product.objects.create(name="Chicken biryani", description="Spicy", main_category=cls.category,
                                             price=Decimal("15000"), available_in_stock=10, station="kitchen")
        cls.drink = Product.objects.create(name="Mango juice", description="Fresh", main_category=cls.category,
                                           price=Decimal("3000"), available_in_stock=5, station="bar")
        cls.table = TableInfo.objects.create(owner=cls.owner, restaurant=cls.restaurant, tbl_no="T1")
        cls.kitchen = User.objects.create_user("cook1", password="pw-cook-123", role=role("kitchen"), owner=cls.owner)
        cls.cashier = User.objects.create_user("cash1", password="pw-cash-123", role=role("cashier"), owner=cls.owner)
        role("customer")
        link = MarketplaceLink(restaurant=cls.restaurant, owner=cls.owner, enabled=True, link_id="7",
                               marketplace_url="https://market.test", inbound_secret=SECRET)
        link.set_api_key(API_KEY)
        link.save()
        cls.link = services.ensure_setup(link)

    # ---- helpers
    def signed(self, method, path, payload=None, *, key=API_KEY, location=None, ts=None, signature=None,
               headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        ts = str(int(time.time()) if ts is None else ts)
        extra = {
            "HTTP_AUTHORIZATION": f"Bearer {key}",
            "HTTP_X_MARKETPLACE_TIMESTAMP": ts,
            "HTTP_X_MARKETPLACE_SIGNATURE": signature or sign(key, ts, body),
            "HTTP_X_MARKETPLACE_LOCATION": str(self.restaurant.pk if location is None else location),
        }
        extra.update(headers or {})
        url = "/marketplace-link/v1/" + path
        if method == "GET":
            return self.client.get(url, **extra)
        return self.client.post(url, data=body, content_type="application/json", **extra)

    def order_payload(self, number="M7K2QXHP", qty=2, ref=None, collected_by="marketplace", **extra):
        ref = ref or f"P-{self.product.pk}"
        payload = {
            "marketplace_order": number, "location": str(self.restaurant.pk), "fulfilment": "delivery",
            "pickup_code": "4821", "customer": {"name": "Amina", "phone": "+255712000001"},
            "notes": "No onions", "substitution": "call", "scheduled_for": None,
            "payment": {"method": "mobile_money", "status": "paid", "collected_by": collected_by},
            "items": [{"ref": ref, "name": "Chicken biryani", "quantity": str(qty), "unit_price": "15000",
                       "options": [], "line_total": str(15000 * qty)}],
            "items_total": str(15000 * qty), "commission": "3000", "seller_net": str(15000 * qty - 3000),
            "source": "marketplace", "reserve_stock": True,
        }
        payload.update(extra)
        return payload

    def place(self, number="M7K2QXHP", **kw):
        resp = self.signed("POST", "orders/", self.order_payload(number, **kw),
                           headers={"HTTP_IDEMPOTENCY_KEY": number})
        self.assertEqual(resp.status_code, 201, resp.content)
        from orders.models import Order

        return Order.objects.get(pk=int(resp.json()["external_ref"]))
