from django.urls import path

from . import api, reporting, views

app_name = "marketplace_link"

urlpatterns = [
    # Called by EasyFix Marketplace (contract v2, docs/integration-api.md §3)
    path("v1/ping/", api.ping, name="api_ping"),
    path("v1/catalog/", api.catalog, name="api_catalog"),
    path("v1/orders/", api.orders, name="api_orders"),
    path("v1/orders/<str:ref>/update/", api.order_update, name="api_order_update"),
    path("v1/orders/<str:ref>/cancel/", api.order_cancel, name="api_order_cancel"),
    # Owner / staff pages
    path("settings/", views.settings_page, name="settings"),
    path("report/", reporting.marketplace_report, name="report"),
    path("orders/<int:order_id>/handover/", views.handover, name="handover"),
    path("poll/", views.poll, name="poll"),
]
