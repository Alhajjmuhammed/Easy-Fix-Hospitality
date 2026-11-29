"""
Reports: the "Sales channel" filter for the existing reports app, the payment-method
breakdown (shows "EasyFix Marketplace") and the Marketplace report page with CSV/Excel export.
"""
import csv
from collections import OrderedDict
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Sum
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from orders.models import Order, OrderItem

from .client import MarketplaceError, fetch_statement
from .models import MarketplaceLink, MarketplaceOrder
from .services import REJECT_STATUSES

CHANNEL_CHOICES = [("all", "All"), ("in_store", "In-store"), ("marketplace", "EasyFix Marketplace")]
CHANNEL_LABELS = dict(CHANNEL_CHOICES)


# --------------------------------------------------------------------------- existing reports

def get_channel(request) -> str:
    value = request.GET.get("sales_channel", "all")
    return value if value in CHANNEL_LABELS else "all"


def apply_sales_channel(orders, channel: str):
    """Sales channel filter used by reports dashboard and its CSV / PDF exports."""
    if channel == "marketplace":
        return orders.filter(marketplace_order__isnull=False)
    if channel == "in_store":
        return orders.filter(marketplace_order__isnull=True)
    return orders


def payment_breakdown(orders) -> list:
    """Payments (not voided) of these orders per method; marketplace shows as "EasyFix Marketplace"."""
    from cashier.models import Payment

    labels = dict(Payment.PAYMENT_METHOD_CHOICES)
    rows = (Payment.objects.filter(order__in=orders.order_by().values("pk"), is_voided=False)
            .values("payment_method").annotate(count=Count("id"), total=Sum("amount")).order_by("-total"))
    return [{"method": r["payment_method"], "label": labels.get(r["payment_method"], r["payment_method"].title()),
             "count": r["count"], "total": r["total"] or Decimal("0")} for r in rows]


# --------------------------------------------------------------------------- Marketplace report

def _period(request):
    today = timezone.localdate()
    try:
        start = date.fromisoformat(request.GET.get("from", ""))
    except ValueError:
        start = today.replace(day=1)
    try:
        end = date.fromisoformat(request.GET.get("to", ""))
    except ValueError:
        end = today
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end - timedelta(days=366)
    return start, end


def _minutes(deltas):
    deltas = [d.total_seconds() / 60 for d in deltas if d is not None and d.total_seconds() >= 0]
    return round(sum(deltas) / len(deltas), 1) if deltas else None


def build_report(link: MarketplaceLink, start: date, end: date) -> dict:
    mp = (MarketplaceOrder.objects.filter(link=link, received_at__date__gte=start, received_at__date__lte=end)
          .select_related("order"))
    rows = list(mp)
    lost_statuses = REJECT_STATUSES
    good = [r for r in rows if r.order.status not in lost_statuses]
    sales = sum((r.order.total_amount for r in good), Decimal("0"))
    all_orders = Order.objects.filter(table_info__owner=link.owner, created_at__date__gte=start,
                                      created_at__date__lte=end).exclude(status__in=lost_statuses).exclude(
        payment_status='staff_meal')   # staff meals are not sales
    all_sales = all_orders.aggregate(t=Sum("total_amount"))["t"] or Decimal("0")

    daily = OrderedDict()
    day = start
    while day <= end:
        daily[day] = {"date": day, "orders": 0, "sales": Decimal("0"), "rejected": 0, "cancelled": 0}
        day += timedelta(days=1)
    for r in rows:
        d = daily.get(timezone.localtime(r.received_at).date())
        if d is None:
            continue
        if r.order.status in lost_statuses:
            d["rejected" if r.cancelled_by == "restaurant" else "cancelled"] += 1
        else:
            d["orders"] += 1
            d["sales"] += r.order.total_amount

    line_total = ExpressionWrapper(F("quantity") * F("unit_price"),
                                   output_field=DecimalField(max_digits=14, decimal_places=2))
    best = (OrderItem.objects.filter(order__marketplace_order__in=[r.pk for r in good])
            .values("product__name").annotate(qty=Sum("quantity"), revenue=Sum(line_total))
            .order_by("-qty", "product__name")[:10])

    return {
        "orders": len(rows),
        "completed": sum(1 for r in good if r.order.status == "served"),
        "sales": sales,
        "all_sales": all_sales,
        "share": round(float(sales / all_sales * 100), 1) if all_sales else 0.0,
        "accepted": sum(1 for r in rows if r.accepted_at),
        "rejected": sum(1 for r in rows if r.order.status in lost_statuses and r.cancelled_by == "restaurant"),
        "cancelled": sum(1 for r in rows if r.order.status in lost_statuses and r.cancelled_by != "restaurant"),
        "avg_accept": _minutes([r.accepted_at - r.received_at for r in rows if r.accepted_at]),
        "avg_ready": _minutes([r.ready_at - r.received_at for r in rows if r.ready_at]),
        "delivery": sum(1 for r in rows if r.fulfilment == "delivery"),
        "pickup": sum(1 for r in rows if r.fulfilment == "pickup"),
        "commission": sum((r.commission for r in good), Decimal("0")),
        "best_sellers": list(best),
        "daily": [d for d in daily.values() if d["orders"] or d["rejected"] or d["cancelled"]],
    }


def _export(report, money, restaurant, start, end, fmt):
    header = ["Date", "Orders", "Sales", "Rejected by restaurant", "Cancelled by customer / EasyFix"]
    title = f"EasyFix Marketplace report - {restaurant.name} - {start} to {end}"
    summary = [
        ["Orders", report["orders"]], ["Sales", report["sales"]], ["Share of total sales (%)", report["share"]],
        ["Accepted", report["accepted"]], ["Rejected", report["rejected"]], ["Cancelled", report["cancelled"]],
        ["Average minutes to accept", report["avg_accept"] or ""],
        ["Average minutes to ready", report["avg_ready"] or ""],
    ]
    if money:
        summary += [["Marketplace commission", money.get("totals", {}).get("commission", "")],
                    ["Marketplace net", money.get("totals", {}).get("net", "")],
                    ["Balance due from EasyFix", money.get("balance_due", "")]]
    best = [[b["product__name"], b["qty"], b["revenue"]] for b in report["best_sellers"]]
    daily = [[d["date"].isoformat(), d["orders"], d["sales"], d["rejected"], d["cancelled"]] for d in report["daily"]]
    filename = f"marketplace_report_{start}_{end}"

    if fmt == "xlsx":
        try:
            from openpyxl import Workbook
        except ImportError:
            fmt = "csv"
        else:
            wb = Workbook()
            ws = wb.active
            ws.title = "Summary"
            ws.append([title])
            for row in summary:
                ws.append([row[0], float(row[1]) if isinstance(row[1], Decimal) else row[1]])
            ws2 = wb.create_sheet("Daily")
            ws2.append(header)
            for row in daily:
                ws2.append([row[0], row[1], float(row[2]), row[3], row[4]])
            ws3 = wb.create_sheet("Best sellers")
            ws3.append(["Product", "Quantity", "Sales"])
            for row in best:
                ws3.append([row[0], row[1], float(row[2] or 0)])
            buf = BytesIO()
            wb.save(buf)
            resp = HttpResponse(buf.getvalue(),
                                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            resp["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'
            return resp

    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
    w = csv.writer(resp)
    w.writerow([title])
    w.writerow([])
    w.writerows(summary)
    w.writerow([])
    w.writerow(header)
    w.writerows(daily)
    w.writerow([])
    w.writerow(["Best sellers", "Quantity", "Sales"])
    w.writerows(best)
    return resp


@login_required
def marketplace_report(request):
    from .views import is_owner_user, selected_restaurant

    if not is_owner_user(request.user):
        messages.error(request, "Only restaurant owners can see the Marketplace report.")
        return redirect("admin_panel:admin_dashboard")
    restaurant, restaurants = selected_restaurant(request)
    link = MarketplaceLink.objects.filter(restaurant=restaurant).first() if restaurant else None
    start, end = _period(request)
    report = build_report(link, start, end) if link else None

    money, money_error = None, ""
    if link and link.link_id and link.inbound_secret:
        try:
            money = fetch_statement(link, start, end)
        except MarketplaceError as exc:
            money_error = str(exc)
    elif link:
        money_error = "Enter the EasyFix keys on the Marketplace settings page to see payouts."

    fmt = request.GET.get("export")
    if report and fmt in ("csv", "xlsx"):
        return _export(report, money, restaurant, start, end, fmt)

    return render(request, "marketplace_link/report.html", {
        "restaurant": restaurant, "restaurants": restaurants, "link": link, "report": report,
        "money": money, "money_error": money_error, "start": start, "end": end,
    })
