from django.urls import path
from . import views, views_loyalty, views_mobile_money

app_name = 'cashier'

urlpatterns = [
    path('', views.cashier_dashboard, name='dashboard'),
    path('my-orders/', views.my_orders, name='my_orders'),
    path('process-payment/<int:order_id>/', views.process_payment, name='process_payment'),
    path('process-bulk-payment/', views.process_bulk_payment, name='process_bulk_payment'),
    path('void-payment/<int:payment_id>/', views.void_payment, name='void_payment'),
    path('cancel-order/<int:order_id>/', views.cancel_order, name='cancel_order'),
    path('transfer-table/<int:order_id>/', views.transfer_table, name='transfer_table'),
    path('payment-history/<int:order_id>/', views.payment_history, name='payment_history'),
    path('receipt/<int:payment_id>/', views.generate_receipt, name='generate_receipt'),
    path('reprint/<int:payment_id>/', views.reprint_receipt, name='reprint_receipt'),
    path('receipts/', views.receipt_management, name='receipt_management'),
    path('print-bill/<int:order_id>/', views.print_bill, name='print_bill'),
    path('reports/', views.cashier_reports, name='cashier_reports'),
    path('order-loyalty/<int:order_id>/', views_loyalty.order_loyalty_web, name='order_loyalty'),
    path('loyalty/', views_loyalty.loyalty_settings, name='loyalty_settings'),
    path('mobile-money/settings/', views_mobile_money.mobile_money_settings, name='mobile_money_settings'),
    path('mobile-money/order/<int:order_id>/', views_mobile_money.start_web, name='mobile_money_start'),
    path('mobile-money/charge/<int:charge_id>/', views_mobile_money.charge_status_web, name='mobile_money_status'),
    path('mm-callback/<str:provider>/<str:token>/', views_mobile_money.provider_callback, name='mm_callback'),
]