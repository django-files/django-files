import json
import logging
from fractions import Fraction
from urllib.parse import quote, urlparse

from api.views import auth_from_token, ip_rate_limit, parse_expire, process_file_upload
from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.http import (
    HttpResponse,
    HttpResponseNotFound,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render, reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import cache_control, cache_page
from django.views.decorators.common import no_append_slash
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_cookie
from home.models import Albums, Files, ShortURLs, Stream
from home.tasks import clear_shorts_cache, process_stats
from home.util.file import album_allows_public_upload
from home.util.markdown import render_markdown
from home.util.misc import redact_log
from home.util.nginx import set_hls_cookies
from home.util.s3 import use_s3
from home.util.storage import fetch_file, fetch_raw_file
from home.util.stream_access import remember_password_grant
from home.util.tags import tag_names
from oauth.forms import UserForm
from oauth.models import CustomUser, UserInvites
from oauth.providers.discord import DiscordOauth
from oauth.providers.github import GithubOauth
from oauth.providers.google import GoogleOauth
from oauth.views import NATIVE_AUTH_SESSION_KEY
from settings.context_processors import site_settings_processor
from settings.models import SiteSettings
from webpush.models import PushInformation

log = logging.getLogger("app")
cache_seconds = 60 * 60 * 4
OAUTH_LOGIN_URL_NAME = "oauth:login"
_ORDERING_LABELS = {
    "created": "Upload Date",
    "-created": "Upload Date",
    "name": "Name",
    "-name": "Name",
    "size": "Size",
    "-size": "Size",
    "exif_date": "Taken",
    "-exif_date": "Taken",
}
_404_TEMPLATE = "error/404.html"
_403_TEMPLATE = "error/403.html"

CODE_MIMES = frozenset(
    [
        "application/json",
        "application/javascript",
        "application/x-perl",
        "application/x-sh",
    ]
)


def get_rtmp_host(request, site_settings=None):
    """
    Return (rtmp_host, is_custom) for RTMP URL generation.

    Priority:
      1. RTMP_HOST env var — explicit admin override (is_custom=True)
      2. site_settings.site_url hostname
      3. request.get_host() stripped of port
    """
    if django_settings.RTMP_HOST:
        return django_settings.RTMP_HOST, True
    if site_settings and site_settings.site_url:
        return urlparse(site_settings.site_url).hostname, False
    return request.get_host().split(":")[0], False


def rtmp_authority(host):
    """host:port string for RTMP URLs; omits :1935 (the default RTMP port)."""
    port = django_settings.RTMP_PORT
    return f"{host}:{port}" if port != 1935 else host


def detect_cdn(request):
    """Return CDN name if a known CDN proxy is detected via request headers, else None."""
    if request.META.get("HTTP_CF_RAY"):
        return "Cloudflare"
    if request.META.get("HTTP_X_AMZ_CF_ID"):
        return "CloudFront"
    return None


@cache_control(no_cache=True)
@login_required
@cache_page(cache_seconds, key_prefix="files.stats.shorts")
@vary_on_cookie
def home_view(request):
    """
    View  /
    """
    log.debug("%s - home_view: is_secure: %s", request.method, request.is_secure())
    # home.html embeds the Go Live modal, which expects rtmp_host/rtmp_authority/
    # cdn_detected. Populate them here so the modal can render without a live stream.
    site_settings = SiteSettings.objects.settings()
    rtmp_host, rtmp_host_is_custom = get_rtmp_host(request, site_settings)
    context = {
        "full_context": True,
        "rtmp_host": rtmp_host,
        "rtmp_authority": rtmp_authority(rtmp_host),
        "rtmp_host_is_custom": rtmp_host_is_custom,
        "cdn_detected": None if rtmp_host_is_custom else detect_cdn(request),
    }
    return render(request, "home.html", context)


def _stream_password_gate(request, stream, is_owner):
    if not stream.password or is_owner:
        return None
    supplied = request.GET.get("password")
    if _password_matches(supplied, stream.password):
        return None
    if supplied is not None:
        messages.warning(request, "Invalid Password!")
    return render(request, "embed/password.html", context={"stream": stream}, status=403)


def _chat_user_info(request, stream):
    if not request.user.is_authenticated:
        return {}
    avatar_user = stream.user if stream.user_id == request.user.id else request.user
    return {
        "user_id": request.user.id,
        "username": request.user.username,
        "display_name": request.user.get_name(),
        "avatar_url": avatar_user.get_avatar_url(),
    }


@vary_on_cookie
def live_view(request, key):
    """
    View  /live/:key/
    """
    log.debug("%s - live_view: is_secure: %s", request.method, request.is_secure())
    stream = get_object_or_404(
        Stream.objects.select_related("user", "user__discord", "user__github", "user__google"), name=key
    )
    if not stream.public and not request.user.is_authenticated:
        return render(request, _404_TEMPLATE, status=404)
    is_owner = request.user.is_authenticated and (stream.user_id == request.user.id or request.user.is_superuser)
    if gate := _stream_password_gate(request, stream, is_owner):
        return gate
    if stream.password and not is_owner:
        # lets this browser's WebSocket join the stream chat (see HomeConsumer)
        remember_password_grant(request.session, stream)
    chat_user_info = _chat_user_info(request, stream)
    site_url = site_settings_processor(request)["site_settings"]["site_url"]
    context = {
        "key": key,
        "webpush": {"group": key},
        "stream": stream,
        "stream_tags_json": json.dumps(tag_names(stream)),
        "is_owner": is_owner,
        "chat_user_info": chat_user_info,
        "subscriber_count": PushInformation.objects.filter(group__name=key).count(),
        "native_app_arg": (
            f"djangofiles://stream/?url={site_url}"
            f"&name={quote(stream.name)}" + (f"&password={quote(stream.password)}" if stream.password else "")
        ),
    }
    if is_owner:
        site_settings = SiteSettings.objects.settings()
        rtmp_host, rtmp_host_is_custom = get_rtmp_host(request, site_settings)
        context["rtmp_host"] = rtmp_host
        context["rtmp_authority"] = rtmp_authority(rtmp_host)
        context["rtmp_host_is_custom"] = rtmp_host_is_custom
        context["cdn_detected"] = None if rtmp_host_is_custom else detect_cdn(request)
        context["stream_token"] = stream.stream_token
    elif stream.playback_token:
        # Viewer has already passed the access gate above (private-stream auth and/or
        # _stream_password_gate) — surface the raw HLS link so they can copy it from
        # the context menu. Owners get this from the API endpoint; embedding here
        # keeps the viewer flow gate-free.
        base = site_url.rstrip("/") if site_url else request.build_absolute_uri("/").rstrip("/")
        context["viewer_vlc_url"] = f"{base}/hls/{stream.name}.m3u8?token={stream.playback_token}"
    response = render(request, "live.html", context)
    set_hls_cookies(response, stream.name)
    return response


@vary_on_cookie
def live_manifest_view(request, key):
    """
    View  /live/:key/manifest.json
    """
    log.debug("%s - live_manifest_view: is_secure: %s", request.method, request.is_secure())
    stream = get_object_or_404(Stream, name=key)
    if not stream.public and not request.user.is_authenticated:
        return render(request, _404_TEMPLATE, status=404)
    data = {
        "name": stream.title,
        "short_name": stream.name,
        "start_url": f"/live/{key}/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#003366",
        "icons": [{"src": "/static/images/logo.png", "sizes": "192x192", "type": "image/png"}],
        "scope": "/",
        "id": stream.name,
    }
    return JsonResponse(data)


@cache_control(no_cache=True)
@login_required
@vary_on_cookie
def stats_view(request):
    """
    View  /stats/
    """
    log.debug("%s - stats_view: is_secure: %s", request.method, request.is_secure())
    return render(request, "stats.html")


def _password_matches(supplied, expected) -> bool:
    """Constant-time check of a user-supplied password; a missing value never matches."""
    return supplied is not None and constant_time_compare(supplied, expected or "")


def _album_reachable_by_name(request, album, supplied) -> bool:
    """
    Whether a non-owner may resolve someone else's album by name. Mirrors the
    album gate (api.views._album_files_queryset): private albums need a password
    and a logged-in viewer, and password albums need the right password, so a
    name lookup never reveals an album id the caller could not open anyway.
    """
    if request.user.is_superuser:
        return True
    if album.private and (not request.user.is_authenticated or not album.password):
        return False
    return not album.password or _password_matches(supplied, album.password)


def _album_name_redirect(request, name):
    """
    /files/?album=<name> deep link: redirect to the album id. Album names are
    only unique per user, so the requesting user's own album wins; otherwise
    the name must identify exactly one album the caller can open.
    """
    supplied = request.GET.get("password")
    album = None
    if request.user.is_authenticated:
        album = Albums.objects.filter(user=request.user, name=name).first()
    if album is None:
        matches = [a for a in Albums.objects.filter(name=name) if _album_reachable_by_name(request, a, supplied)]
        if len(matches) != 1:
            return render(request, _404_TEMPLATE, status=404)
        album = matches[0]
    url = f"{request.path}?album={album.id}"
    if supplied and album.password and album.user_id != request.user.id:
        # carry the password through so handle_lock doesn't prompt again
        url += f"&password={quote(supplied)}"
    return HttpResponseRedirect(url)


def files_view(request):
    """
    View  /files/ or /gallery/
    """
    album = request.GET.get("album")
    view_mode = request.GET.get("view", "list")
    if view_mode not in {"list", "gallery", "map"}:
        view_mode = "list"
    ordering = request.GET.get("ordering", "-created")
    active_types = request.GET.get("types", "")
    ordering_label = _ORDERING_LABELS.get(ordering, "Sort")
    ctx = {
        "full_context": False,
        "album_can_upload": False,
        "view_mode": view_mode,
        "ordering": ordering,
        "ordering_label": ordering_label,
        "active_types": active_types,
    }
    if album:
        try:
            album = int(album)
        except ValueError:
            pass
        if isinstance(album, int):
            album = get_object_or_404(Albums.objects.select_related("user"), id=album)
        elif isinstance(album, str):
            return _album_name_redirect(request, album)
        else:
            return HttpResponseNotFound()
        if (request.user.is_authenticated and request.user == album.user) or request.user.is_superuser:
            ctx.update({"full_context": True})
        album_public_upload_enabled = bool(
            album.public_uploads and SiteSettings.objects.settings().per_album_public_uploads
        )
        ctx.update(
            {
                "album": album,
                "album_file_count": album.files_set.count(),
                "album_can_upload": ctx["full_context"] or album_public_upload_enabled,
            }
        )
        site_url = site_settings_processor(request)["site_settings"]["site_url"]
        ctx.update(
            {
                "native_app_arg": (
                    f"djangofiles://album/?url={site_url}&album_id={album.id}&album_name={quote(album.name)}"
                )
            }
        )
        if lock := handle_lock(request, ctx):
            return lock
        session_view = request.session.get(f"view_album_{album.id}", True)
        log.debug(f"User {request.user} has not viewed album {album.name}: {session_view}")
        # owners/superusers are exempt from max views and don't use them up
        if session_view and not is_owner_or_superuser(request, album):
            if album.maxv and album.maxv <= album.view:
                return render(request, "error/403.html", status=403)
            request.session[f"view_album_{album.id}"] = False
            Albums.objects.filter(pk=album.id).update(view=F("view") + 1)
    else:
        if request.user.is_authenticated or request.user.is_superuser:
            ctx.update({"full_context": True, "album_can_upload": True})
    if not request.user.is_authenticated and (not album or album.private):
        return HttpResponseRedirect(reverse(OAUTH_LOGIN_URL_NAME))
    elif request.user.is_superuser:
        users = list(CustomUser.objects.all().only("id", "username"))
        ctx.update({"users": users})
    log.debug("%s - gallery_view: is_secure: %s", request.method, request.is_secure())
    return render(request, "gallery.html", ctx)


@cache_control(no_cache=True)
@login_required
@cache_page(cache_seconds, key_prefix="shorts")
@vary_on_cookie
def shorts_view(request):
    """
    View  /shorts/
    """
    log.debug("%s - shorts_view: is_secure: %s", request.method, request.is_secure())
    context = {}
    if request.user.is_superuser:
        context["users"] = CustomUser.objects.all()
    return render(request, "shorts.html", context)


@cache_control(no_cache=True)
@login_required
@cache_page(cache_seconds, key_prefix="albums")
@vary_on_cookie
def albums_view(request):
    """
    View  /albums/
    """
    log.debug("%s - albums_view: is_secure: %s", request.method, request.is_secure())
    context = {}
    if request.user.is_superuser:
        context["users"] = CustomUser.objects.all()
    return render(request, "albums.html", context)


@cache_control(no_cache=True)
@login_required
@cache_page(cache_seconds, key_prefix="streams")
@vary_on_cookie
def streams_view(request):
    """
    View  /streams/
    """
    log.debug("%s - streams_view: is_secure: %s", request.method, request.is_secure())
    site_settings = SiteSettings.objects.settings()
    rtmp_host, rtmp_host_is_custom = get_rtmp_host(request, site_settings)
    cdn_detected = None if rtmp_host_is_custom else detect_cdn(request)
    authority = rtmp_authority(rtmp_host)
    if request.user.is_superuser:
        users = CustomUser.objects.all()
        context = {
            "users": users,
            "full_context": True,
            "rtmp_host": rtmp_host,
            "rtmp_authority": authority,
            "rtmp_host_is_custom": rtmp_host_is_custom,
            "cdn_detected": cdn_detected,
        }
    else:
        context = {
            "full_context": True,
            "rtmp_host": rtmp_host,
            "rtmp_authority": authority,
            "rtmp_host_is_custom": rtmp_host_is_custom,
            "cdn_detected": cdn_detected,
        }
    return render(request, "streams.html", context)


@csrf_exempt
@cache_control(no_cache=True)
def uppy_view(request):
    """
    View  /uppy/
    """
    public_album = None
    if not request.user.is_authenticated:
        public_album = album_allows_public_upload(request.GET.get("album"))
        if not public_album:
            return HttpResponseRedirect(reverse(OAUTH_LOGIN_URL_NAME) + "?next=" + request.get_full_path())
    return render(request, "uppy.html", {"public_album": public_album})


@csrf_exempt
@cache_control(no_cache=True)
@login_required
def paste_view(request):
    """
    View  /paste/
    """
    context = {
        "default_upload_name_formats": CustomUser.UploadNameFormats.choices,
    }
    return render(request, "paste.html", context=context)


@csrf_exempt
@cache_control(no_cache=True)
def pub_uppy_view(request):
    """
    View  /public/
    """
    log.debug("%s - pub_uppy_view", request.method)
    log.debug("request.user: %s", request.user)
    try:
        site_settings = SiteSettings.objects.settings()
        log.debug("site_settings: %s", site_settings)
        if not site_settings.pub_load:
            if request.user.is_authenticated:
                messages.warning(request, "You Must Enable Public Uploads.")
                return HttpResponseRedirect(reverse("settings:site"))
            return HttpResponseRedirect(reverse(OAUTH_LOGIN_URL_NAME) + "?next=" + reverse("home:public-uppy"))

        if request.method == "POST":
            if not (f := request.FILES.get("file")):
                return JsonResponse({"error": "No File Found at Key: file"}, status=400)
            kwargs = {"expr": parse_expire(request), "info": request.POST.get("info", "")}
            if not request.user.is_authenticated:
                request.user, _ = CustomUser.objects.get_or_create(
                    username="anonymous", defaults={"first_name": "Anonymous"}
                )
            return process_file_upload(f, request.user.id, **kwargs)

        return render(request, "uppy.html")
    except Exception as error:
        log.exception(error)
        return JsonResponse({"error": str(error)}, status=500)


@csrf_exempt
def invite_view(request, invite=None):
    """
    View  /i/
    """
    log.debug("request.method: %s", request.method)
    if request.user.is_authenticated:
        log.debug("request.user.is_authenticated: %s", request.user.is_authenticated)
        return redirect("home:index")
    if request.method == "POST":
        log.debug("request.POST: %s", redact_log(request.POST))
        invite = UserInvites.objects.get_invite(invite)
        log.debug("invite: %s", invite)
        if not invite or not invite.is_valid():
            return HttpResponse(status=400)

        form = UserForm(request.POST)
        if not form.is_valid():
            return JsonResponse(form.errors, status=400)
        log.debug("username: %s", form.cleaned_data["username"])
        if invite.super_user:
            user = CustomUser.objects.create_superuser(
                username=form.cleaned_data["username"],
                password=form.cleaned_data["password"],
                storage_quota=invite.storage_quota,
            )
        else:
            user = CustomUser.objects.create_user(
                username=form.cleaned_data["username"],
                password=form.cleaned_data["password"],
                storage_quota=invite.storage_quota,
            )
        log.debug("user: %s", user)
        if not invite.use_invite(user.id):
            return JsonResponse(form.errors, status=400)
        login(request, user)
        request.session["login_redirect_url"] = reverse("settings:user")
        messages.info(request, f"Welcome to Django Files {request.user.get_name()}.")
        return HttpResponse(status=200)

    log.debug("request.GET: %s", request.GET)
    context = {}
    if invite := UserInvites.objects.get_invite(invite):
        log.debug("invite: %s", invite)
        if invite.is_valid():
            context = {"invite": invite}
    log.debug("context: %s", context)
    return render(request, "invite.html", context=context)


_invite_provider_map = {
    "discord": DiscordOauth,
    "github": GithubOauth,
    "google": GoogleOauth,
}


def invite_oauth_view(request, invite: str, provider: str):
    """
    View  /i/<invite>/oauth/<provider>/
    Stores the invite code in the session then redirects to the OAuth provider.
    """
    if request.user.is_authenticated:
        return redirect("home:index")
    site_settings = SiteSettings.objects.settings()
    invite_obj = UserInvites.objects.get_invite(invite)
    if not invite_obj or not invite_obj.is_valid():
        return HttpResponse(status=400)
    provider_cls = _invite_provider_map.get(provider)
    if not provider_cls:
        return HttpResponse(status=400)
    request.session["oauth_invite"] = invite
    # An invite signup is never a native handoff. Drop any marker an earlier
    # login-page visit left, or the nonce below would be issued as iOSApp.<nonce>.
    request.session.pop(NATIVE_AUTH_SESSION_KEY, None)
    return provider_cls.redirect_login(request, site_settings)


def shorten_short_view(_request, short):
    """
    View  /s/{short}
    """
    q = get_object_or_404(ShortURLs, short=short)
    url = q.url
    q.views += 1
    if q.max and q.views >= q.max:
        q.delete()
    else:
        q.save()
    clear_shorts_cache.delay()
    return HttpResponseRedirect(url)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def update_stats_ajax(request):
    """
    View  /ajax/update/stats/
    """
    log.debug("update_stats_ajax")
    process_stats.delay()
    messages.success(request, "Stats Processing Queued.")
    return HttpResponse(status=204)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def delete_file_ajax(request, pk):
    """
    View  /ajax/delete/file/<int:pk>/
    TODO: Implement into /files/ using DELETE method
    """
    log.debug("del_hook_view_a: %s", pk)
    file = get_object_or_404(Files, pk=pk)
    if file.user != request.user:
        return HttpResponse(status=401)
    log.debug(file)
    file.delete()
    return HttpResponse(status=204)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def set_password_file_ajax(request, pk):
    """
    View  /ajax/set_password/file/<int:pk>/
    """
    log.debug("password_hook_view_a: %s", pk)
    file = get_object_or_404(Files, pk=pk)
    if file.user != request.user:
        return HttpResponse(status=401)
    log.debug(file)
    file.password = request.POST.get("password")
    file.save()
    return HttpResponse(status=200)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def set_expr_file_ajax(request, pk):
    """
    View  /ajax/set_expr/file/<int:pk>/
    """
    log.debug("expr_hook_view_a: %s", pk)
    file = get_object_or_404(Files, pk=pk)
    if file.user != request.user:
        return HttpResponse(status=401)
    log.debug(file)
    file.expr = request.POST.get("expr")
    file.save()
    return HttpResponse(status=200)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def toggle_private_file_ajax(request, pk):
    """
    View  /ajax/toggle_private/file/<int:pk>/
    """
    log.debug("toggle_private_hook_view_a: %s", pk)
    file = get_object_or_404(Files, pk=pk)
    if file.user != request.user:
        return HttpResponse(status=401)
    log.debug(file)
    if file.private:
        file.private = False
    else:
        file.private = True
    file.save()
    return HttpResponse(file.private, status=200)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def toggle_private_album_ajax(request, pk):
    """
    View  /ajax/toggle_private/album/<int:pk>/
    """
    log.debug("toggle_private_album_ajax: %s", pk)
    album = get_object_or_404(Albums, pk=pk)
    if album.user != request.user and not request.user.is_superuser:
        return HttpResponse(status=401)
    album.private = not album.private
    album.save()
    return HttpResponse(album.private, status=200)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def toggle_public_uploads_album_ajax(request, pk):
    """
    View  /ajax/toggle_public_uploads/album/<int:pk>/
    """
    log.debug("toggle_public_uploads_album_ajax: %s", pk)
    album = get_object_or_404(Albums, pk=pk)
    if album.user != request.user and not request.user.is_superuser:
        return HttpResponse(status=401)
    album.public_uploads = not album.public_uploads
    album.save()
    return HttpResponse(album.public_uploads, status=200)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def delete_short_ajax(request, pk):
    """
    View  /ajax/delete/short/<int:pk>/
    TODO: Implement into /short/ using DELETE method
    """
    log.debug("del_hook_view_a: %s", pk)
    short = get_object_or_404(ShortURLs, pk=pk)
    if short.user != request.user:
        return HttpResponse(status=401)
    log.debug(short)
    short.delete()
    return HttpResponse(status=204)


def _check_password_response(request, obj):
    if not _password_matches(request.POST.get("password"), obj.password):
        return HttpResponse(status=401)
    return HttpResponse(status=200)


# Unlock forms submit once per attempt; 10/min per IP leaves room for typos
# while making guessing impractical. Each endpoint has its own counter.
UNLOCK_ATTEMPT_RATE = "10/m"


@require_http_methods(["POST"])
@ip_rate_limit(UNLOCK_ATTEMPT_RATE)
def check_password_file_ajax(request, pk):
    """
    View  /ajax/check_password/file/<int:pk>/
    """
    log.debug("check_password_file_ajax: %s", pk)
    return _check_password_response(request, get_object_or_404(Files, pk=pk))


@require_http_methods(["POST"])
@ip_rate_limit(UNLOCK_ATTEMPT_RATE)
def check_password_album_ajax(request, pk):
    """
    View  /ajax/check_password/album/<int:pk>/
    """
    log.debug("check_password_album_ajax: %s", pk)
    return _check_password_response(request, get_object_or_404(Albums, pk=pk))


@require_http_methods(["POST"])
@ip_rate_limit(UNLOCK_ATTEMPT_RATE)
def check_password_stream_ajax(request, name):
    """
    View  /ajax/check_password/stream/<str:name>/
    """
    log.debug("check_password_stream_ajax: %s", name)
    return _check_password_response(request, get_object_or_404(Stream, name=name))


@no_append_slash
@require_http_methods(["GET", "HEAD"])
@auth_from_token(no_fail=True)
def raw_redirect_view(request, filename):
    """
    View /raw/<path:filename>
    """
    # TODO: Fully Outline/Document what this does
    log.debug("url_route_raw: %s", filename)
    file = get_object_or_404(Files, name=filename)
    ctx = {"file": file}
    response = HttpResponse(status=302)
    if lock := handle_lock(request, ctx):
        return lock
    if request.GET.get("thumb", False):
        # use site settings context processor for caching
        site_settings = site_settings_processor(None)["site_settings"]
        if use_s3():
            response["Location"] = file.get_gallery_url()
        else:
            response["Location"] = site_settings["site_url"] + file.get_gallery_url()
        return response
    session_view = request.session.get(f"view_{file.name}", True)
    if file_views_exhausted(request, file, session_view):
        return render(request, _403_TEMPLATE, status=403)
    url = file.get_url(counts_as_view(request, file, session_view), request.GET.get("download", False))
    if session_view:
        request.session[f"view_{file.name}"] = False
    response["Location"] = url
    return response


def _read_file_text(file, max_bytes=None, errors="strict"):
    if use_s3():
        raw = file.file.read(max_bytes) if max_bytes else file.file.read()
        return raw.decode("utf-8", errors=errors)
    with open(file.file.path, "r", errors=errors) as f:
        return f.read(max_bytes) if max_bytes else f.read()


def _build_code_snippet(file):
    try:
        raw = _read_file_text(file, max_bytes=512, errors="replace")
        snippet = raw.strip()[:240]
        if not snippet:
            return None
        local_date = timezone.localtime(file.date)
        date_str = local_date.strftime("%-d %b %Y %-I:%M %p %Z")
        footer = f"{file.user.get_name()} • {date_str}"
        return f"{snippet}\n\n{footer}"
    except Exception:
        log.exception("Failed to read code snippet for unfurl: %s", file.name)
        return None


@require_http_methods(["GET"])
def url_route_view(request, filename):
    """
    View  /u/<path:filename>
    """
    # TODO: Fix Type Hinting on file.exif ?
    site_url = site_settings_processor(request)["site_settings"]["site_url"]
    is_panel = bool(request.GET.get("panel"))
    log.debug("url_route_view: %s", filename)
    file = get_object_or_404(
        Files.objects.select_related("user", "user__discord", "user__github", "user__google").prefetch_related(
            "albums", "tags__tag"
        ),
        name=filename,
    )
    log.debug("file.mime: %s", file.mime)
    session_view = request.session.get(f"view_{file.name}", True)
    log.debug(f"User {request.user} has not viewed file {file.name}: {session_view}")
    ctx = {
        "file": file,
        "render": file.mime.split("/", 1)[0],
        "static_meta_url": file.get_meta_static_url(site_url),
        "file_avatar_url": file.user.get_avatar_url(),
        "full_context": request.user.is_authenticated and (request.user == file.user or request.user.is_superuser),
        # no password here: the locked/unlock page renders this ctx too
        "native_app_arg": f"djangofiles://preview/?url={site_url}&file_name={quote(file.name)}&file_id={file.id}",
    }
    if lock := handle_lock(request, ctx=ctx):
        return lock
    if file_views_exhausted(request, file, session_view):
        return render(request, _403_TEMPLATE, status=403)
    # only count the view (and sign the content URL) once access is granted
    ctx["static_url"] = file.get_url(view=counts_as_view(request, file, session_view))
    if session_view:
        request.session[f"view_{file.name}"] = False
    if file.password:
        # past the lock: viewer is the owner or already supplied the password
        ctx["native_app_arg"] += f"&file_password={quote(file.password)}"
    gps_info = file.exif.get("GPSInfo", {}) if isinstance(file.exif, dict) else {}
    gps_lat, gps_lon = extract_gps_decimal(gps_info)
    ctx["gps_lat"] = gps_lat
    ctx["gps_lon"] = gps_lon
    log.debug("ctx: %s", ctx)
    embed_template = "embed/preview_panel.html" if is_panel else "embed/preview.html"
    return render(request, embed_template, context=_preview_render_ctx(file, ctx))


def _preview_render_ctx(file, ctx: dict) -> dict:
    """Add the per-type preview context (image meta, markdown, code snippet)."""
    if file.mime.startswith("image"):
        log.debug("IMAGE")
        return {**ctx, **handle_image_meta(file.exif)}
    if file.mime == "text/markdown" or file.name.lower().endswith((".md", ".markdown")):
        log.debug("MARKDOWN")
        md_text = _read_file_text(file)
        ctx["markdown"] = render_markdown(md_text)
        ctx["render"] = "markdown"
    elif file.mime.startswith("text/") or file.mime in CODE_MIMES:
        log.debug("CODE")
        ctx["render"] = "code"
        if snippet := _build_code_snippet(file):
            ctx["code_snippet"] = snippet
    else:
        log.debug("UNKNOWN")
    return ctx


@require_http_methods(["GET"])
def proxy_route_view(request, filename):
    """
    View  /r/<path:filename>
    This is presently only used in test to serve static files without nginx.
    """
    log.info(f"proxying file {filename}")
    raw_fetch = None
    if "thumbs" in filename:
        # thumbs does not have a file object so we use raw fetch to grab
        raw_fetch = filename
        filename = filename.replace("thumbs/", "")
    file = get_object_or_404(Files, name=filename)
    session_view = request.session.get(f"view_{file.name}", True)
    log.debug(f"User {request.user} has not viewed file {file.name}: {session_view}")
    ctx = {"file": file}
    if session_view:
        request.session[f"view_{file.name}"] = False
    if lock := handle_lock(request, ctx=ctx):
        return lock
    if raw_fetch:
        return HttpResponse(fetch_raw_file(raw_fetch), content_type=file.mime)
    return HttpResponse(fetch_file(file), content_type=file.mime)


def handle_lock(request, ctx):
    """Returns a not allowed if private or file pw page if password set."""
    obj = ctx.get("file") or ctx.get("album")
    if obj.private and (request.user != obj.user) and (obj.password is None or obj.password == ""):  # nosec
        return render(request, _404_TEMPLATE, context=ctx, status=404)
    if obj.password and (request.user != obj.user):
        supplied_password = request.GET.get("password")
        if not _password_matches(supplied_password, obj.password):
            if supplied_password is not None:
                messages.warning(request, "Invalid Password!")
            return render(request, "embed/password.html", context=ctx, status=403)


def is_owner_or_superuser(request, obj) -> bool:
    return request.user.is_superuser or (request.user.is_authenticated and request.user.id == obj.user_id)


def counts_as_view(request, file, session_view) -> bool:
    """A view is counted once per session, and never for the owner or a superuser."""
    return bool(session_view) and not is_owner_or_superuser(request, file)


def file_views_exhausted(request, file, session_view) -> bool:
    """
    True when a non-owner may no longer open the file because its max views
    (Files.maxv, 0 = unlimited) are used up. Like the album gallery, a session
    that already counted its view keeps access, and owners/superusers are exempt.
    """
    if not file.maxv or file.view < file.maxv or not session_view:
        return False
    return not is_owner_or_superuser(request, file)


def extract_gps_decimal(gps_info: dict):
    """Convert GPS IFD dict (string or int keys) to decimal degrees (lat, lon)."""
    if not isinstance(gps_info, dict):
        return None, None
    try:
        lat_dms = gps_info.get("2") or gps_info.get(2)
        lon_dms = gps_info.get("4") or gps_info.get(4)
        lat_ref = gps_info.get("1") or gps_info.get(1, "N")
        lon_ref = gps_info.get("3") or gps_info.get(3, "E")
        if not lat_dms or not lon_dms or len(lat_dms) < 3 or len(lon_dms) < 3:
            return None, None
        lat = lat_dms[0] + lat_dms[1] / 60 + lat_dms[2] / 3600
        lon = lon_dms[0] + lon_dms[1] / 60 + lon_dms[2] / 3600
        if str(lat_ref).upper() == "S":
            lat = -lat
        if str(lon_ref).upper() == "W":
            lon = -lon
        return round(lat, 6), round(lon, 6)
    except Exception:
        return None, None


def handle_image_meta(exif: dict) -> dict:
    """Parses XMP from exif and handles exif formatting for clients."""
    if not isinstance(exif, dict):
        return {}
    resp = {}
    ptr = exif
    try:
        for key in ["xmpmeta", "RDF", "Description", "subject", "Bag", "li"]:
            if isinstance(ptr, dict):
                ptr = ptr[key]
            elif isinstance(ptr, list):
                ptr = {k: v for d in ptr for k, v in d.items()}[key]
    except (KeyError, IndexError):
        log.debug("No image tags or failed to parse image tags.")
        ptr = []
    resp["tags"] = ptr
    resp["software"] = exif.get("Software")
    if exposure_time := exif.get("ExposureTime"):
        exif["ExposureTime"] = str(Fraction(exposure_time).limit_denominator(5000))
    if lens_model := exif.get("LensModel"):
        # handle cases where lensmodel is relevant but some values are redundant
        lm_f_stripped = lens_model.replace(f"f/{exif.get('FNumber', '')}", "")
        lm_model_stripped = lm_f_stripped.replace(f"{exif.get('Model')}", "")
        exif["LensModel"] = lm_model_stripped
    resp["exif"] = exif
    return resp
