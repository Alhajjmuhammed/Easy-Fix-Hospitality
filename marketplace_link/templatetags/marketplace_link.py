"""
Template helpers for the order screens. All of them render nothing for normal orders
and for restaurants without the add-on.

    {% load marketplace_link %}
    {% mp_badge order %}            MARKETPLACE badge, customer, delivery/pickup, rider
    {% mp_handover_button order %}  "Hand over" button (ready marketplace orders)
    {% if order|mp_is_marketplace %}...{% endif %}
    {% mp_dashboard_assets %}       hand-over dialog + 10 s poll (once per page)
"""
from django import template
from django.template.loader import render_to_string

from ..models import MARKETPLACE_TABLE_NO
from ..services import link_for_user, marketplace_info

register = template.Library()


def _info(order):
    """MarketplaceOrder or None; normal orders cost no query when table_info is loaded."""
    if order is None or not getattr(order, "pk", None):
        return None
    table = getattr(order, "table_info", None)
    if table is not None and table.tbl_no != MARKETPLACE_TABLE_NO:
        return None
    return marketplace_info(order)


@register.filter
def mp_is_marketplace(order) -> bool:
    return _info(order) is not None


@register.simple_tag
def mp_badge(order, compact=False):
    info = _info(order)
    if not info:
        return ""
    return render_to_string("marketplace_link/_badge.html", {"info": info, "order": order, "compact": compact})


@register.simple_tag(takes_context=True)
def mp_handover_button(context, order, size="sm"):
    info = _info(order)
    if not info or order.status != "ready":
        return ""
    return render_to_string("marketplace_link/_handover_button.html", {"info": info, "order": order, "size": size})


@register.simple_tag(takes_context=True)
def mp_dashboard_assets(context):
    request = context.get("request")
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return ""
    if not link_for_user(user):
        return ""
    return render_to_string("marketplace_link/_dashboard_assets.html", {}, request=request)
