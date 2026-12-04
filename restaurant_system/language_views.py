from urllib.parse import urlsplit

from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .language_middleware import SESSION_KEY, SUPPORTED


def _from_another_site(request):
    """True when the browser says the click came from another website (a link or hidden image
    there must not change anyone's language). No Origin/Referer at all (strict browsers) is
    allowed, as before."""
    source = request.META.get('HTTP_ORIGIN') or request.META.get('HTTP_REFERER') or ''
    if not source or source == 'null':
        return False
    return urlsplit(source).netloc.lower() != request.get_host().lower()


@csrf_exempt  # a forged switch only changes the language; strict browsers send no Referer and got 403
@require_http_methods(['GET', 'POST'])
def set_language(request):
    """English / Kiswahili switch: saved on the account (logged in) or in the session."""
    data = request.POST if request.method == 'POST' else request.GET
    lang = data.get('language')
    if lang in SUPPORTED and not _from_another_site(request):
        if request.user.is_authenticated:
            request.user.language = lang
            request.user.save(update_fields=['language'])
        request.session[SESSION_KEY] = lang
    nxt = data.get('next') or request.META.get('HTTP_REFERER') or '/'
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        nxt = '/'
    return redirect(nxt)
