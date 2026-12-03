from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import views, views_feedback, views_sms, views_day_summary
from cashier import views_loyalty as loyalty_views
from cashier import views_mobile_money as mm_views
from .api_printjob import PrintJobViewSet

app_name = 'orders'

# API Router for print jobs
router = DefaultRouter()
router.register(r'print-jobs', PrintJobViewSet, basename='printjob')

urlpatterns = [
    # Print Job API
    path('api/', include(router.urls)),
    
    # Bar management
    path('bar/', views.bar_dashboard, name='bar_dashboard'),
    path('bar/reports/', views.bar_reports, name='bar_reports'),
    
    # Buffet management
    path('buffet/', views.buffet_dashboard, name='buffet_dashboard'),
    path('buffet/reports/', views.buffet_reports, name='buffet_reports'),

    # Service management
    path('service/', views.service_dashboard, name='service_dashboard'),
    path('service/reports/', views.service_reports, name='service_reports'),
    
    path('', views.order_list, name='order_list'),
    path('create/', views.create_order, name='create_order'),
    
    # QR code scanner for dine-in
    path('scan/', views.scan_qr, name='scan_qr'),

    # Customer ordering flow
    path('table/', views.select_table, name='select_table'),
    path('table/choose-action/', views.choose_order_action, name='choose_order_action'),
    path('menu/', views.browse_menu, name='browse_menu'),
    path('cart/', views.view_cart, name='view_cart'),
    path('place-order/', views.place_order, name='place_order'),
    path('add-to-existing/', views.add_to_existing_order, name='add_to_existing_order'),
    path('confirmation/<int:order_id>/', views.order_confirmation, name='order_confirmation'),
    
    # Cart management (AJAX)
    path('cart/add/', views.add_to_cart, name='add_to_cart'),
    path('cart/remove/', views.remove_from_cart, name='remove_from_cart'),
    path('cart/update/', views.update_cart_quantity, name='update_cart_quantity'),
    
    # Customer order management
    path('my-orders/', views.my_orders, name='my_orders'),
    path('order/<int:order_id>/', views.order_detail, name='order_detail'),
    path('order/<int:order_id>/rate/', views_feedback.rate_order, name='rate_order'),
    path('feedback/', views_feedback.feedback_list, name='feedback'),
    path('my-points/', loyalty_views.my_points_web, name='my_points'),
    path('sms-settings/', views_sms.sms_settings, name='sms_settings'),
    path('order/<int:order_id>/mobile-money/', mm_views.start_web, name='mobile_money_start'),
    path('mobile-money/<int:charge_id>/', mm_views.charge_status_web, name='mobile_money_status'),
    path('feedback/<int:rating_id>/reply/', views_feedback.feedback_reply, name='feedback_reply'),
    path('receipt/<int:order_id>/', views.view_receipt, name='view_receipt'),
    path('track/<str:order_number>/', views.track_order, name='track_order'),
    path('customer-cancel/<int:order_id>/', views.customer_cancel_order, name='customer_cancel_order'),
    
    # Kitchen management
    path('kitchen/', views.kitchen_dashboard, name='kitchen_dashboard'),
    path('kitchen/reports/', views.kitchen_reports, name='kitchen_reports'),
    path('kitchen/order/<int:order_id>/', views.kitchen_order_detail, name='kitchen_order_detail'),
    path('confirm-order/<int:order_id>/', views.confirm_order, name='confirm_order'),
    path('update-status/<int:order_id>/', views.update_order_status, name='update_order_status'),
    path('cancel-order/<int:order_id>/', views.cancel_order, name='cancel_order'),
    path('cancel-item/<int:item_id>/', views.cancel_order_item, name='cancel_order_item'),
    
    # KOT (Kitchen Order Ticket) printing
    path('kot/<int:order_id>/', views.print_kot, name='print_kot'),
    path('kot/reprint/<int:order_id>/', views.reprint_kot, name='reprint_kot'),
    
    # BOT (Bar Order Ticket) printing
    path('bot/<int:order_id>/', views.print_bot, name='print_bot'),
    path('bot/reprint/<int:order_id>/', views.reprint_bot, name='reprint_bot'),
    
    # BUFFET (Buffet Order Ticket) printing
    path('buffet/<int:order_id>/', views.print_buffet, name='print_buffet'),
    path('buffet/reprint/<int:order_id>/', views.reprint_buffet, name='reprint_buffet'),
    
    # SERVICE (Service Order Ticket) printing
    path('service/<int:order_id>/', views.print_service, name='print_service'),
    path('service/reprint/<int:order_id>/', views.reprint_service, name='reprint_service'),
    
    # Customer care management
    path('customer-care/', views.customer_care_dashboard, name='customer_care_dashboard'),
    path('customer-care/payments/', views.customer_care_payments, name='customer_care_payments'),
    path('day-summary/', views_day_summary.day_summary_page, name='day_summary_page'),
    path('day-summary/print/', views_day_summary.print_day_summary, name='print_day_summary'),
    path('customer-care/receipt/<int:payment_id>/', views.customer_care_receipt, name='customer_care_receipt'),
    path('customer-care/reprint/<int:payment_id>/', views.customer_care_reprint_receipt, name='customer_care_reprint_receipt'),
    path('customer-care/receipts/', views.customer_care_receipt_management, name='customer_care_receipt_management'),
    path('customer-care/reports/', views.customer_care_reports, name='customer_care_reports'),
    
    # Bill Request URLs
    path('request-bill/<int:table_id>/', views.request_bill, name='request_bill'),
    path('mark-bill-completed/<int:request_id>/', views.mark_bill_request_completed, name='mark_bill_completed'),
]
