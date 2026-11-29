"""restaurant_system URL Configuration"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.views.generic import RedirectView
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET
from django.shortcuts import render
from django.db import connection
import os
from accounts.views import qr_code_access
from restaurant_system.language_views import set_language


@require_GET
def health_check(request):
    """Health check endpoint for load balancers — minimal response, no internal details."""
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        return HttpResponse('OK', content_type='text/plain')
    except Exception:
        return HttpResponse('Service Unavailable', status=503, content_type='text/plain')

# Import security views
try:
    from restaurant_system.security_decorators import rate_limited_view
except ImportError:
    # Fallback if django-ratelimit not installed
    def rate_limited_view(request, exception=None):
        return render(request, 'accounts/rate_limited.html', {'retry_after': 60}, status=429)

# Import view functions
from accounts.views import qr_code_access, menu_qr_access

@require_GET
def service_worker(request):
    """Serve the service worker with proper headers"""
    service_worker_path = os.path.join(settings.BASE_DIR, 'service-worker.js')
    
    try:
        with open(service_worker_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        response = HttpResponse(content, content_type='application/javascript')
        response['Service-Worker-Allowed'] = '/'
        response['Cache-Control'] = 'no-cache'
        return response
    except FileNotFoundError:
        return HttpResponse('Service worker not found', status=404)

urlpatterns = [
    path('', RedirectView.as_view(url='/accounts/login/', permanent=False), name='root'),
    path('service-worker.js', service_worker, name='service_worker'),
    path('health-check/', health_check, name='health_check'),
    path('language/', set_language, name='set_language'),  # English / Kiswahili switch
    # Security endpoints
    path('rate-limited/', rate_limited_view, name='rate_limited'),
    # QR Code access - short URLs for restaurant access
    path('r/<str:qr_code>/', qr_code_access, name='qr_code_access'),  # Ordering QR (login required)
    path('menu-view/<str:menu_qr_code>/', menu_qr_access, name='menu_qr_access'),  # View-only menu QR (no login)
    path('secure-management-portal/', admin.site.urls),  # Obscured admin URL for security
    path('admin-panel/', include('admin_panel.urls')),
    path('system-admin/', include('system_admin.urls')),
    path('cashier/', include('cashier.urls')),
    path('waste-management/', include('waste_management.urls')),
    path('inventory/', include('inventory.urls')),
    path('reports/', include('reports.urls')),
    path('accounts/', include('accounts.urls')),
    path('orders/', include('orders.urls')),
    path('restaurant/', include('restaurant.urls')),
    path('api/v1/', include('mobile_api.urls')),  # Mobile REST API
    path('admin-panel/attendance/', include(('attendance.urls', 'attendance'), namespace='attendance')),
    path('marketplace-link/', include('marketplace_link.urls')),  # EasyFix Marketplace add-on
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
