"""The newest staff app the system admin uploaded, so the app can offer the update."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response


@api_view(['GET'])
@permission_classes([AllowAny])
def latest_app(request):
    from system_admin.models import MobileAppRelease
    release = MobileAppRelease.objects.filter(is_active=True).first()
    if release is None or not release.apk_file:
        return Response({'version': None, 'download_url': None, 'release_notes': ''})
    return Response({
        'version': release.version,
        'download_url': request.build_absolute_uri(release.apk_file.url),
        'release_notes': release.release_notes,
        'published_at': release.created_at,
    })
