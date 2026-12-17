import hashlib
import inspect
import json
import logging
import time
from io import BytesIO
from typing import List, Optional
from urllib.parse import urlsplit

from asgiref.sync import async_to_sync, sync_to_async
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.db.models import Q
from django.forms.models import model_to_dict
from django.utils.crypto import constant_time_compare
from django_redis import get_redis_connection
from home.models import Albums, Files, FileTag, Stream, Tag
from home.tasks import (
    album_tag_websocket,
    clear_files_cache,
    debounce,
    dispatch_webhook_event,
    file_album_websocket,
    file_tag_websocket,
    stream_tag_websocket,
    version_check,
)
from home.util import stream_access
from home.util.auth import hash_token
from home.util.client_ip import trusted_client_ip
from home.util.file import process_file, upload_options
from home.util.misc import redact_log
from home.util.storage import file_name_error, file_rename
from home.util.tags import add_entity_tag, clean_tag_names, remove_entity_tag
from home.util.webhooks import EVENT_ALBUM_UPDATED, build_album_payload
from oauth.models import ApiToken, CustomUser
from pytimeparse2 import parse
from settings.models import SiteSettings

log = logging.getLogger("app")

_ERR_NO_STREAM_NAME = "No stream name provided."
_ERR_STREAM_NOT_FOUND = "Stream not found."
_ERR_STREAM_OWNED_BY_OTHER = "Stream owned by another user."
_ERR_SESSION_NOT_READY = "Session not ready."
_ERR_ALBUM_NOT_FOUND = "Album not found."
_ERR_FILE_NOT_FOUND = "File not found."
_ERR_FILE_OWNED_BY_OTHER = "File owned by another user."
_ERR_NO_TAG_SPECIFIED = "No tag specified."
_ERR_AUTH_REQUIRED = "Authentication Required!"
_ERR_PERMISSION_DENIED = "Permission Denied."
_ERR_CHAT_UNAVAILABLE = "Chat is not available."
_ERR_RATE_LIMITED = "Slow down. Too many messages."
_WS_SEND = "websocket.send"

# Anonymous chat actions allowed per client IP per window (on top of the
# per-viewer message limit); override with settings.WS_ANON_CHAT_RATE_LIMIT.
_ANON_CHAT_RATE_LIMIT = 300
_ANON_CHAT_RATE_WINDOW = 60

# Explicit allowlist of methods callable via WebSocket.
# Any name not in this set is rejected before getattr is called.
_ALLOWED_METHODS = frozenset(
    {
        "authorize",
        "paste_text",
        "delete_files",
        "delete_albums",
        "private_albums",
        "public_uploads_albums",
        "set_album_password",
        "toggle_private_file",
        "private_files",
        "private_streams",
        "set_expr_files",
        "set_password_file",
        "set_file_name",
        "set_file_description",
        "delete_streams",
        "set_stream_title",
        "set_stream_description",
        "set_stream_password",
        "set_stream_record",
        "set_stream_recording_retention",
        "set_stream_live_chat",
        "set_stream_anonymous_chat",
        "join_stream_chat",
        "leave_stream_chat",
        "send_chat_message",
        "set_chat_name",
        "ban_chat_user",
        "ban_message_cleanup",
        "set_file_albums",
        "remove_file_album",
        "add_file_album",
        "bulk_edit_file_albums",
        "add_file_tag",
        "remove_file_tag",
        "add_album_tag",
        "remove_album_tag",
        "add_stream_tag",
        "remove_stream_tag",
        "bulk_edit_file_tags",
        "bulk_edit_album_tags",
        "bulk_edit_stream_tags",
        "check_for_update",
        "watch_stream",
    }
)

# Methods a connection without an authenticated, active user may call: stream
# viewing and live chat (each applies the stream's own access rules) and the
# token handshake used by native clients.
_ANONYMOUS_METHODS = frozenset(
    {
        "authorize",
        "watch_stream",
        "join_stream_chat",
        "leave_stream_chat",
        "send_chat_message",
        "set_chat_name",
    }
)
_SUPERUSER_METHODS = frozenset({"check_for_update"})


def _origin_netloc(value: str) -> str:
    """Normalize a URL or bare host[:port] to lowercase host[:port], dropping default ports."""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value if "//" in value else f"//{value}")
        host, port = parsed.hostname or "", parsed.port
    except ValueError:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if host and port and port not in (80, 443) else host


def _netloc_matches(allowed: str, origin: str) -> bool:
    if allowed.startswith("*."):
        return origin.endswith(allowed[1:])
    return allowed == origin


def origin_allowed(headers: dict, extra_origins=()) -> bool:
    """
    Cross-site WebSocket check. Browsers always send Origin; native clients
    usually omit it, so a missing Origin is allowed (they authenticate with an
    API token, not ambient cookies). A present Origin must match the handshake
    Host (or X-Forwarded-Host when USE_X_FORWARDED_HOST), SITE_URL,
    CSRF_TRUSTED_ORIGINS, or ``extra_origins``.
    """
    raw = headers.get(b"origin")
    if raw is None:
        return True
    origin = _origin_netloc(raw.decode("latin-1"))
    if not origin:
        return False
    candidates = [headers.get(b"host", b"").decode("latin-1")]
    if getattr(settings, "USE_X_FORWARDED_HOST", False):
        candidates.append(headers.get(b"x-forwarded-host", b"").decode("latin-1").split(",")[0])
    candidates.append(getattr(settings, "SITE_URL", None) or "")
    candidates.extend(getattr(settings, "CSRF_TRUSTED_ORIGINS", []))
    candidates.extend(extra_origins)
    return any(_netloc_matches(allowed, origin) for allowed in map(_origin_netloc, candidates) if allowed)


class HomeConsumer(AsyncWebsocketConsumer):
    _stream_chat_group = None
    _watch_group = None
    _accepted = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # stream name -> password grant proven on this connection
        self._chat_grants = {}

    async def websocket_connect(self, event):
        log.debug("websocket_connect")
        log.debug(event)
        if self._accepted:
            # Duplicate 'websocket.connect' dispatch on an already-accepted
            # connection; calling accept() again raises a RuntimeError from
            # the ASGI protocol's state machine, so bail out instead.
            log.warning("websocket_connect: duplicate connect event, ignoring")
            return
        if not await self._origin_ok():
            log.warning("websocket_connect: rejected cross-origin handshake from %s", self.scope.get("client"))
            await self.close()
            return
        await self.channel_layer.group_add("home", self.channel_name)
        user = self.scope["user"]
        if not (hasattr(user, "id") and user.id):
            # AuthMiddlewareStack only handles session auth; fall back to token
            # from the Authorization header so the iOS client (which sends the
            # API token as an HTTP header on the WS upgrade) joins the user group.
            headers = dict(self.scope.get("headers", []))
            raw_token = headers.get(b"authorization", b"").decode()
            token = raw_token.removeprefix("Bearer ").strip()
            if token:
                token_user = await database_sync_to_async(self._token_user)(token)
                if token_user is not None:
                    self.scope["user"] = token_user
                    user = token_user
        if hasattr(user, "id") and user.id:
            await self.channel_layer.group_add(f"user-{user.id}", self.channel_name)
        session = self.scope.get("session")
        if session and not session.session_key:
            await database_sync_to_async(session.save)()
        self._accepted = True
        await self.accept()

    async def _origin_ok(self) -> bool:
        headers = dict(self.scope.get("headers", []))
        if origin_allowed(headers):
            return True
        site_settings = await database_sync_to_async(SiteSettings.objects.settings)()
        return origin_allowed(headers, [site_settings.site_url or ""])

    @staticmethod
    def _token_user(token: Optional[str]):
        """Return the active user owning a valid API token, else None."""
        if not token:
            return None
        api_token_obj = ApiToken.objects.select_related("user").filter(token_hash=hash_token(token)).first()
        if not api_token_obj or not api_token_obj.is_valid() or not api_token_obj.user.is_active:
            return None
        return api_token_obj.user

    async def websocket_disconnect(self, event):
        log.debug("websocket_disconnect")
        if self._stream_chat_group:
            await self._leave_chat_group(hard=False)
        if self._watch_group:
            await self._unwatch()
        await self.channel_layer.group_discard("home", self.channel_name)
        user = self.scope["user"]
        if hasattr(user, "id") and user.id:
            await self.channel_layer.group_discard(f"user-{user.id}", self.channel_name)
        await super().websocket_disconnect(event)

    async def websocket_send(self, event):
        log.debug("websocket_send")
        log.debug(event)
        log.debug("client: %s", self.scope["client"])
        log.debug("user: %s", self.scope["user"])
        if self.scope["client"][1] is None:
            return log.debug("client 1 is None")
        try:
            await self.send(text_data=event["text"])
        except Exception:
            log.debug("websocket_send: connection already closed, dropping message")

    async def stream_event(self, event):
        """Stream metadata broadcast on ``home``; forwarded only to viewers allowed to see the stream."""
        if self._may_see_stream_event(event):
            await self.websocket_send(event)

    def _may_see_stream_event(self, event) -> bool:
        visibility = event.get("visibility")
        if visibility == stream_access.VISIBILITY_PUBLIC:
            return True
        if self._watch_group == stream_access.watch_group(event.get("name")):
            return True
        user = self._authed_user()
        if user is None:
            return False
        if user.id == event.get("owner_id") or user.is_superuser:
            return True
        return visibility == stream_access.VISIBILITY_MEMBERS

    async def chat_revalidate(self, event):
        """Re-check stream access after its privacy or password changed; drop viewers who no longer qualify."""
        name = event.get("name")
        if self._watch_group != stream_access.watch_group(name):
            return
        stream = await self._fetch_stream(name)
        if stream and await self._stream_access_allowed(stream):
            return
        log.debug("chat_revalidate: removing %s from stream %s", self.channel_name, name)
        await self._unwatch()
        if self._stream_chat_group == f"stream-chat-{name}":
            await self._leave_chat_group(hard=True)
        # chat.js and the iOS client hide the chat when live_chat is off
        data = {"event": "chat-settings", "name": name, "live_chat": False, "anonymous_chat": False}
        await self.websocket_send({"text": json.dumps(data)})

    async def websocket_receive(self, event):
        log.debug("websocket_receive")
        log.debug(event)
        log.debug("client: %s", self.scope["client"])
        log.debug("user: %s", self.scope["user"])

        # handle text messages
        if "ping" == event["text"]:
            log.debug("ping->pong")
            if self._stream_chat_group:
                name = self._stream_chat_group.replace("stream-chat-", "")
                identity = self._get_chat_identity()
                if identity:
                    await sync_to_async(self._redis_ping_presence)(name, identity)
            return await self.send(text_data="pong")

        # handle json messages
        try:
            request = json.loads(event["text"])
        except Exception as error:
            log.debug(error)
            return self._error(f"Error: {error}")
        if "method" not in request:
            return self._error("Unknown Request.")
        data = await self.process_message(request)
        if data:
            await self.send(text_data=json.dumps(data))

    async def process_message(self, request: dict) -> Optional[dict]:
        # Validate method against allowlist before calling getattr
        method_name = str(request.get("method", "")).replace("-", "_")
        if method_name not in _ALLOWED_METHODS:
            return self._error("No Method Provided!")

        # Only an authenticated, active user may call anything beyond viewing
        # and chat; AnonymousUser is always truthy, so test is_authenticated.
        user = self._authed_user()
        if user is None and method_name not in _ANONYMOUS_METHODS:
            return self._error(_ERR_AUTH_REQUIRED)
        if method_name in _SUPERUSER_METHODS and not (user and user.is_superuser):
            return self._error(_ERR_PERMISSION_DENIED)

        # Merge client params, then overwrite user_id with the server-side value
        # so the client cannot impersonate another user.
        data = {k: v for k, v in request.items() if k != "method"}
        data["user_id"] = user.id if user else None

        log.debug("process_message: user_id: %s", data["user_id"])
        log.debug(redact_log(data))

        method = getattr(self, method_name)
        if inspect.iscoroutinefunction(method):
            response = await method(**data)
        else:
            response = await database_sync_to_async(method)(**data)
        log.debug(response)
        return response

    # -------------------------------------------------------------------------
    # Caller identity / permissions (always read from the connection scope)
    # -------------------------------------------------------------------------

    def _authed_user(self):
        """The connection's user if authenticated and active, else None."""
        user = (getattr(self, "scope", None) or {}).get("user")
        if getattr(user, "is_authenticated", False) and getattr(user, "is_active", False):
            return user
        return None

    def _may_modify(self, owner_id, allow_superuser: bool = True) -> bool:
        """True if the connection's user owns the object (or is a superuser, when allowed)."""
        user = self._authed_user()
        if user is None:
            return False
        if owner_id is not None and owner_id == user.id:
            return True
        return allow_superuser and user.is_superuser

    def _owned_rows(self, model, pks):
        """Rows from pks the caller may modify: all for superusers, own rows otherwise, none if anonymous."""
        qs = model.objects.filter(pk__in=pks or [])
        user = self._authed_user()
        if user is None:
            return qs.none()
        if not user.is_superuser:
            qs = qs.filter(user_id=user.id)
        return qs

    def _own_albums(self):
        """Albums owned by the caller (none if anonymous)."""
        user = self._authed_user()
        return Albums.objects.filter(user_id=user.id) if user else Albums.objects.none()

    @staticmethod
    def _error(message, **kwargs) -> dict:
        # TODO: Look Into This Functionality
        response = {
            "success": False,
            "bsClass": "danger",
            "event": "message",
            "message": message,
        }
        response.update(**kwargs)
        log.debug(response)
        return response

    # @staticmethod
    # def _success(data: Optional[Union[str, dict]] = None, **kwargs) -> dict:
    #     # TODO: Look Into This Functionality
    #     response = {'success': True, 'bsClass': 'success'}
    #     if isinstance(data, str):
    #         response['message'] = data
    #     if isinstance(data, dict):
    #         response.update(data)
    #     response.update(**kwargs)
    #     return response

    def authorize(self, *, authorization: str = None, **kwargs):
        log.debug("authorize")
        user = self._token_user(authorization)
        if user is None:
            return self._error("Invalid Authorization.")
        previous = self._authed_user()
        if previous is not None and previous.id != user.id:
            # switching identity: stop receiving the previous user's events
            async_to_sync(self.channel_layer.group_discard)(f"user-{previous.id}", self.channel_name)
            if self._stream_chat_group:
                async_to_sync(self._leave_chat_group)(hard=False)
        self.scope["user"] = user
        async_to_sync(self.channel_layer.group_add)(f"user-{user.id}", self.channel_name)
        return {"username": user.username, "first_name": user.first_name}

    def paste_text(self, *, user_id: int = None, text_data: str = None, **kwargs):
        log.debug("paste_text user_id: %s", user_id)
        log.debug("text_data: %s", text_data)
        log.debug("kwargs: %s", kwargs)
        user = self._authed_user()
        if user is None:
            return self._error(_ERR_AUTH_REQUIRED, **kwargs)
        if not text_data:
            return self._error("Text Data is Required.", **kwargs)
        name = kwargs.pop("name", None)
        log.debug("name: %s", name)
        if name:
            kwargs.pop("format", None)
        else:
            name = "text.txt"
        f = BytesIO(bytes(text_data, "utf-8"))
        # only upload options may reach process_file, which passes leftovers to Files(**kwargs)
        file = process_file(name, f, user.id, **upload_options(kwargs))
        log.debug("file.name: %s", file.name)

    def delete_files(self, *, user_id: int = None, pks: List[List[int]] = None, **kwargs) -> Optional[dict]:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pks: List of Integers - File IDs
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("delete_files user_id: %s pks: %s", user_id, pks)
        pks = pks[0]
        files = self._owned_rows(Files, pks)
        if len(files) > 0:
            files.delete()
        else:
            return self._error(_ERR_FILE_NOT_FOUND, **kwargs)

    def delete_albums(self, *, user_id: int = None, pks: List[int] = None, **kwargs) -> Optional[dict]:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pks: List of Integers - Album IDs
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("delete_albums user_id: %s pks: %s", user_id, pks)
        albums = self._owned_rows(Albums, pks)
        if len(albums) > 0:
            albums.delete()
        else:
            return self._error(_ERR_ALBUM_NOT_FOUND, **kwargs)

    def private_albums(self, *, user_id: int = None, pks: List[int] = None, private: bool, **kwargs) -> None:
        log.debug("private_albums: user_id=%s pks=%s private=%s", user_id, pks, private)
        albums = list(self._owned_rows(Albums, pks))
        if not albums:
            return self._error("Album(s) not found.", **kwargs)
        for a in albums:
            a.private = private
            a.save(update_fields=["private"])  # triggers post_save signal → album-update WS broadcast

    def public_uploads_albums(
        self, *, user_id: int = None, pks: List[int] = None, public_uploads: bool, **kwargs
    ) -> None:
        log.debug("public_uploads_albums: user_id=%s pks=%s public_uploads=%s", user_id, pks, public_uploads)
        albums = list(self._owned_rows(Albums, pks))
        if not albums:
            return self._error("Album(s) not found.", **kwargs)
        for a in albums:
            a.public_uploads = public_uploads
            a.save(update_fields=["public_uploads"])  # triggers post_save signal → album-update WS broadcast

    def set_album_password(self, *, user_id: int = None, pk: int = None, password: str = None, **kwargs) -> dict:
        # Owner-gated; superusers may also pass any pk. The plaintext is emitted
        # only via the user-scoped album-update broadcast (see signals), which
        # itself filters to owner-only consumers.
        log.debug("set_album_password: user_id=%s pk=%s", user_id, pk)
        if pk is None:
            return self._error("No album pk provided.", **kwargs)
        album = Albums.objects.filter(pk=pk).first()
        if not album:
            return self._error(_ERR_ALBUM_NOT_FOUND, **kwargs)
        if not self._may_modify(album.user_id):
            return self._error("Album owned by another user.", **kwargs)
        album.password = password or ""
        album.save(update_fields=["password"])  # triggers post_save signal → album-update WS broadcast

    def toggle_private_file(self, *, user_id: int = None, pk: int = None, **kwargs) -> dict:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("toggle_private_file user_id: %s pk: %s", user_id, pk)
        if file := Files.objects.filter(pk=pk):
            if not self._may_modify(file[0].user_id, allow_superuser=False):
                return self._error(_ERR_FILE_OWNED_BY_OTHER, **kwargs)
            file[0].private = not file[0].private
            file[0].save(update_fields=["private"])
            response = model_to_dict(file[0], exclude=["file", "thumb", "albums"])
            response.update({"event": "toggle-private-file"})
            log.debug("toggle_private_file response: %s", response)
            return response
        return self._error(_ERR_FILE_NOT_FOUND, **kwargs)

    def private_files(self, *, user_id: int = None, pks: List[int] = None, private: bool, **kwargs) -> dict:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pks: List of Integers - File IDs
        :param private: Bool, False Make Public, True Make Private
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("private_files user_id: %s pks: %s", user_id, pks)
        files = list(self._owned_rows(Files, pks))
        if not files:
            return self._error("File(s) not found.", **kwargs)
        for f in files:
            f.private = private
        Files.objects.bulk_update(files, ["private"])
        # bulk_update fires no post_save, so the cached file listings would
        # keep showing newly private files
        debounce(clear_files_cache, "debounce.clear_files_cache")
        return {
            "objects": [model_to_dict(f, exclude=["file", "thumb", "albums"]) for f in files],
            "event": "toggle-private-file",
        }

    def set_expr_files(self, *, user_id: int = None, pks: List[int] = None, expr: str = None, **kwargs) -> dict:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pks: List of Integer - File ID
        :param expr: String - File Expire String
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("set_expr_file user_id: %s pks: %s", user_id, pks)
        log.debug("expr: %s", expr)
        log.debug("kwargs: %s", kwargs)
        if expr and not parse(expr):
            return self._error(f"Invalid Expire: {expr}", **kwargs)
        files = list(self._owned_rows(Files, pks))
        if not files:
            return self._error("File(s) not found.", **kwargs)
        for f in files:
            f.expr = expr or ""
        Files.objects.bulk_update(files, ["expr"])
        response = {
            "objects": [model_to_dict(f, exclude=["file", "thumb", "albums"]) for f in files],
            "event": "set-expr-file",
        }
        log.debug("set_expr_files response: %s", response)
        return response

    def set_password_file(self, *, user_id: int = None, pk: int = None, password: str = None, **kwargs) -> dict:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :param password: String - File Password String
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("set_password_file user_id: %s pk: %s", user_id, pk)
        if file := Files.objects.filter(pk=pk):
            if not self._may_modify(file[0].user_id, allow_superuser=False):
                return self._error(_ERR_FILE_OWNED_BY_OTHER, **kwargs)
            file[0].password = password or ""
            file[0].save(update_fields=["password"])
            response = model_to_dict(file[0], exclude=["file", "thumb", "albums"])
            response.update({"event": "set-password-file"})
            log.debug("set_password_file response: %s", response)
            return response
        return self._error(_ERR_FILE_NOT_FOUND, **kwargs)

    def set_file_name(self, *, user_id: int = None, pk: int = None, name: str = None, **kwargs) -> dict:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :param name: String - File Name String
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("set_file_name user_id: %s pk: %s", user_id, pk)
        if not name:
            return self._error("No filename provided.", **kwargs)
        if error := file_name_error(name):
            return self._error(error, **kwargs)
        if file := Files.objects.filter(pk=pk).first():
            if not self._may_modify(file.user_id, allow_superuser=False):
                return self._error(_ERR_FILE_OWNED_BY_OTHER, **kwargs)
            if Files.objects.filter(name=name).exists():
                return self._error("Filename already taken!", **kwargs)
            old_name = file.name
            if file := file_rename(file, name):
                response = model_to_dict(file, exclude=["file", "thumb", "albums"])
                response.update(
                    {
                        "event": "set-file-name",
                        "uri": file.preview_uri(),
                        "raw_uri": file.raw_path,
                        "old_name": old_name,
                    }
                )
                return response
        return self._error(_ERR_FILE_NOT_FOUND, **kwargs)

    def set_file_description(
        self, *, user_id: int = None, pk: int = None, description: str = None, **kwargs
    ) -> Optional[dict]:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :param description: String - File Description String
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("set_file_description user_id: %s pk: %s", user_id, pk)
        if description is None:
            return self._error("No description provided.", **kwargs)
        file, err = self._check_file_permission(pk, user_id, **kwargs)
        if err:
            return err
        file.info = description.strip()[:255]
        file.save(update_fields=["info"])
        return {"event": "set-file-description", "id": file.id, "description": file.info}

    # -------------------------------------------------------------------------
    # Stream CRUD
    # -------------------------------------------------------------------------

    def delete_streams(self, *, user_id: int = None, pks: List[int] = None, **kwargs) -> Optional[dict]:
        log.debug("delete_streams: user_id=%s pks=%s", user_id, pks)
        streams = self._owned_rows(Stream, pks)
        if len(streams) > 0:
            streams.delete()
        else:
            return self._error("Stream not found.", **kwargs)

    def private_streams(self, *, user_id: int = None, pks: List[int] = None, public: bool, **kwargs) -> Optional[dict]:
        log.debug("private_streams: user_id=%s pks=%s public=%s", user_id, pks, public)
        streams = list(self._owned_rows(Stream, pks))
        if not streams:
            return self._error("Stream(s) not found.", **kwargs)
        for s in streams:
            s.public = public
        Stream.objects.bulk_update(streams, ["public"])
        if not public:
            for s in streams:
                stream_access.notify_stream_access_changed(s.name)
        data = {
            "event": "toggle-public-stream",
            "objects": [{"name": s.name, "public": s.public} for s in streams],
        }
        async_to_sync(self.channel_layer.group_send)(f"user-{user_id}", {"type": _WS_SEND, "text": json.dumps(data)})
        return None

    # -------------------------------------------------------------------------
    # Stream metadata — title & description
    # -------------------------------------------------------------------------

    async def set_stream_title(self, *, user_id: int = None, name: str = None, title: str = None, **kwargs):
        log.debug("set_stream_title: user_id=%s, name=%s", user_id, name)
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        if not title:
            return self._error("No title provided.", **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(stream, user_id, _ERR_STREAM_OWNED_BY_OTHER, **kwargs)
        if err:
            return err
        stream.title = title
        await database_sync_to_async(stream.save)()
        data = {"event": "set-stream-title", "name": name, "title": title}
        await self._broadcast_stream_event(stream, data)

    async def set_stream_description(
        self, *, user_id: int = None, name: str = None, description: str = None, **kwargs
    ):
        log.debug("set_stream_description: user_id=%s, name=%s", user_id, name)
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        if description is None:
            return self._error("No description provided.", **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(stream, user_id, _ERR_STREAM_OWNED_BY_OTHER, **kwargs)
        if err:
            return err
        stream.description = description
        await database_sync_to_async(stream.save)()
        data = {"event": "set-stream-description", "name": name, "description": description}
        await self._broadcast_stream_event(stream, data)

    async def set_stream_password(self, *, user_id: int = None, name: str = None, password: str = None, **kwargs):
        # The plaintext password is broadcast only to the owner's own user group, not the
        # public stream/home channel — viewers only learn that a password exists, never its value.
        log.debug("set_stream_password: user_id=%s, name=%s", user_id, name)
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(stream, user_id, _ERR_STREAM_OWNED_BY_OTHER, **kwargs)
        if err:
            return err
        password_changed = stream.password != (password or "")
        stream.password = password or ""
        await database_sync_to_async(stream.save)(update_fields=["password"])
        has_password = bool(stream.password)
        # Viewer broadcast: just the boolean, and only to viewers allowed to see the stream.
        public_data = {"event": "set-stream-password", "name": name, "has_password": has_password}
        await self._broadcast_stream_event(stream, public_data)
        if password_changed:
            # earlier password grants no longer match; drop viewers relying on them
            await self.channel_layer.group_send(
                stream_access.watch_group(name), {"type": stream_access.REVALIDATE_EVENT_TYPE, "name": name}
            )
        # Owner-scoped echo with the value so the owner's other tabs can refresh their UI
        # without re-fetching the stream row.
        if user_id:
            owner_data = {**public_data, "password": stream.password}
            await self.channel_layer.group_send(f"user-{user_id}", {"type": _WS_SEND, "text": json.dumps(owner_data)})

    async def set_stream_record(self, *, user_id: int = None, name: str = None, record: bool = None, **kwargs):
        log.debug("set_stream_record: user_id=%s, name=%s, record=%s", user_id, name, record)
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(stream, user_id, _ERR_STREAM_OWNED_BY_OTHER, **kwargs)
        if err:
            return err
        stream.record = bool(record)
        await database_sync_to_async(stream.save)(update_fields=["record"])
        data = {"event": "set-stream-record", "name": name, "record": stream.record}
        await self._broadcast_stream_event(stream, data)

    async def set_stream_recording_retention(
        self,
        *,
        user_id: int = None,
        name: str = None,
        retention_days: int = None,
        retention_count: int = None,
        **kwargs,
    ):
        log.debug(
            "set_stream_recording_retention: user_id=%s, name=%s, days=%s, count=%s",
            user_id,
            name,
            retention_days,
            retention_count,
        )
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(stream, user_id, _ERR_STREAM_OWNED_BY_OTHER, **kwargs)
        if err:
            return err
        stream.recording_retention_days = retention_days
        stream.recording_retention_count = retention_count
        await database_sync_to_async(stream.save)(
            update_fields=["recording_retention_days", "recording_retention_count"]
        )
        data = {
            "event": "set-stream-recording-retention",
            "name": name,
            "recording_retention_days": stream.recording_retention_days,
            "recording_retention_count": stream.recording_retention_count,
        }
        await self._broadcast_stream_event(stream, data)

    # -------------------------------------------------------------------------
    # Chat identity helpers (no I/O — safe to call in async context)
    # -------------------------------------------------------------------------

    @staticmethod
    def _anon_number(session_key: str) -> int:
        return int(hashlib.sha256(session_key.encode()).hexdigest(), 16) % 100000

    def _anon_name(self, session_key: str) -> str:
        return f"Anonymous#{self._anon_number(session_key):05d}"

    def _get_chat_identity(self):
        user = self.scope["user"]
        if hasattr(user, "id") and user.id:
            return {
                "viewer_key": str(user.id),
                "user_id": user.id,
                "username": user.username,
            }
        session = self.scope.get("session")
        session_key = session.session_key if session else None
        if not session_key:
            return None
        return {
            "viewer_key": f"anon-{session_key}",
            "user_id": None,
            "username": self._anon_name(session_key),
        }

    async def _get_chat_display(self):
        user = self.scope["user"]
        session = self.scope.get("session")
        custom_name = session.get("chat_custom_name") if session else None
        if hasattr(user, "id") and user.id:
            avatar_url = await database_sync_to_async(user.get_avatar_url)()
            display_name = custom_name if custom_name else await database_sync_to_async(user.get_name)()
            return display_name, avatar_url
        session_key = session.session_key if session else None
        if not session_key:
            return None, None
        if custom_name:
            display_name = f"{custom_name}#{self._anon_number(session_key):05d}"
        else:
            display_name = self._anon_name(session_key)
        site_settings = await database_sync_to_async(SiteSettings.objects.settings)()
        base = site_settings.site_url.rstrip("/") if site_settings.site_url else ""
        return display_name, f"{base}/static/images/default_avatar.png"

    # -------------------------------------------------------------------------
    # Chat — join / leave
    # -------------------------------------------------------------------------

    async def join_stream_chat(self, *, user_id: int = None, name: str = None, password: str = None, **kwargs):
        log.debug("join_stream_chat: user_id=%s, name=%s", user_id, name)
        stream, err = await self._gated_chat_stream(name, password, **kwargs)
        if err:
            return err
        if not stream.live_chat:
            return self._error(_ERR_CHAT_UNAVAILABLE, **kwargs)
        identity = self._get_chat_identity()
        if identity is None:
            if self._stream_chat_group:
                await self._leave_chat_group()
            return {"event": "chat-retry", "name": name}

        display_name, avatar_url = await self._get_chat_display()
        viewer_data_dict = {
            "viewer_id": identity["viewer_key"],
            "user_id": identity["user_id"],
            "username": identity["username"],
            "display_name": display_name,
            "avatar_url": avatar_url,
        }

        # All Redis I/O in one sync call to avoid blocking the event loop
        banned, reconnecting, stale, viewers, recent = await sync_to_async(self._redis_join_chat)(
            name, identity, viewer_data_dict
        )

        if banned:
            if self._stream_chat_group:
                await self._leave_chat_group()
            return {"event": "chat-banned", "name": name}

        await self._enter_chat_group(name, reconnecting, stale, viewer_data_dict)
        return {
            "event": "chat-history",
            "name": name,
            "messages": recent,
            "viewers": viewers,
            "viewer_id": identity["viewer_key"],
        }

    async def _enter_chat_group(self, name: str, reconnecting: bool, stale: list, viewer_data_dict: dict):
        if self._stream_chat_group:
            if reconnecting:
                old_group = self._stream_chat_group
                self._stream_chat_group = None
                await self.channel_layer.group_discard(old_group, self.channel_name)
            else:
                await self._leave_chat_group()

        chat_group = f"stream-chat-{name}"
        for stale_viewer_id in stale:
            await self.channel_layer.group_send(
                chat_group,
                {
                    "type": _WS_SEND,
                    "text": json.dumps({"event": "chat-viewer-left", "name": name, "viewer_id": stale_viewer_id}),
                },
            )

        self._stream_chat_group = chat_group
        await self.channel_layer.group_add(self._stream_chat_group, self.channel_name)

        if not reconnecting:
            await self.channel_layer.group_send(
                self._stream_chat_group,
                {
                    "type": _WS_SEND,
                    "text": json.dumps({"event": "chat-viewer-joined", "name": name, "viewer": viewer_data_dict}),
                },
            )

    async def watch_stream(self, *, name: str = None, password: str = None, **kwargs):
        """
        Subscribe to metadata/status events for a stream the viewer may see
        (sent by the live page). Silent: never reveals whether the stream exists.
        """
        log.debug("watch_stream: name=%s", name)
        if name and not await self._anon_rate_limited():
            await self._enter_stream(name, password)

    # -------------------------------------------------------------------------
    # Stream access gate (mirrors live_view / stream_hls_token_view)
    # -------------------------------------------------------------------------

    async def _gated_chat_stream(self, name: Optional[str], password: Optional[str] = None, **kwargs):
        """Shared entry for chat methods. Returns (stream, error_dict); exactly one is non-None."""
        if not name:
            return None, self._error(_ERR_NO_STREAM_NAME, **kwargs)
        if await self._anon_rate_limited():
            return None, self._error(_ERR_RATE_LIMITED, **kwargs)
        stream = await self._enter_stream(name, password)
        if stream is None:
            # same answer for missing and forbidden streams
            return None, self._error(_ERR_CHAT_UNAVAILABLE, **kwargs)
        return stream, None

    async def _enter_stream(self, name: str, password: Optional[str] = None):
        """Fetch the stream and apply the access gate; on success watch it and return it, else None."""
        stream = await self._fetch_stream(name)
        if stream is None or not await self._stream_access_allowed(stream, password):
            return None
        await self._watch(name)
        return stream

    async def _stream_access_allowed(self, stream, password: Optional[str] = None) -> bool:
        user = self._authed_user()
        if user is not None and (user.id == stream.user_id or user.is_superuser):
            return True
        if not stream.public and user is None:
            return False
        if not stream.password:
            return True
        return await self._has_password_grant(stream, password)

    async def _has_password_grant(self, stream, password: Optional[str]) -> bool:
        """Proof of the current password: cached on this connection, given explicitly, or granted by the live page."""
        token = stream_access.password_grant(stream)
        cached = self._chat_grants.get(stream.name)
        if cached and constant_time_compare(cached, token):
            return True
        if not stream_access.password_matches(stream, password):
            session = self.scope.get("session")
            session_key = getattr(session, "session_key", None) if session is not None else None
            if not await database_sync_to_async(stream_access.session_grant_matches)(session_key, stream):
                return False
        self._chat_grants[stream.name] = token
        return True

    async def _watch(self, name: str) -> None:
        group = stream_access.watch_group(name)
        if self._watch_group == group:
            return
        if self._watch_group:
            await self._unwatch()
        self._watch_group = group
        await self.channel_layer.group_add(group, self.channel_name)

    async def _unwatch(self) -> None:
        group = self._watch_group
        self._watch_group = None
        if group:
            await self.channel_layer.group_discard(group, self.channel_name)

    async def _anon_rate_limited(self) -> bool:
        """Per-client-IP limit on anonymous chat actions (sessions are free to mint)."""
        if self._authed_user() is not None:
            return False
        return await sync_to_async(self._redis_ip_rate_hit)(self._client_ip())

    def _client_ip(self) -> str:
        client = self.scope.get("client") or (None, None)
        headers = dict(self.scope.get("headers", []))
        forwarded_for = headers.get(b"x-forwarded-for", b"").decode("latin-1")
        return trusted_client_ip(client[0] or "unknown", forwarded_for)

    @staticmethod
    def _redis_ip_rate_hit(ip: str) -> bool:
        limit = getattr(settings, "WS_ANON_CHAT_RATE_LIMIT", _ANON_CHAT_RATE_LIMIT)
        redis = get_redis_connection("default")
        key = f"ws:anon_chat_rate:{ip}"
        pipe = redis.pipeline()
        pipe.set(key, 0, nx=True, ex=_ANON_CHAT_RATE_WINDOW)
        pipe.incr(key)
        _, count = pipe.execute()
        return count > limit

    async def set_stream_live_chat(self, *, user_id: int = None, name: str = None, enabled: bool = None, **kwargs):
        return await self._set_stream_chat_flag("live_chat", name, user_id, enabled, **kwargs)

    async def set_stream_anonymous_chat(
        self, *, user_id: int = None, name: str = None, enabled: bool = None, **kwargs
    ):
        return await self._set_stream_chat_flag("anonymous_chat", name, user_id, enabled, **kwargs)

    async def _set_stream_chat_flag(self, field: str, name, user_id, enabled, **kwargs):
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(stream, user_id, _ERR_STREAM_OWNED_BY_OTHER, **kwargs)
        if err:
            return err
        setattr(stream, field, bool(enabled))
        await database_sync_to_async(stream.save)()
        data = {
            "event": "chat-settings",
            "name": name,
            "live_chat": stream.live_chat,
            "anonymous_chat": stream.anonymous_chat,
        }
        await self._broadcast_stream_event(stream, data)

    async def leave_stream_chat(self, **kwargs):
        log.debug("leave_stream_chat")
        if self._stream_chat_group:
            await self._leave_chat_group(hard=True)

    async def _leave_chat_group(self, hard: bool = True):
        group = self._stream_chat_group
        self._stream_chat_group = None
        name = group.replace("stream-chat-", "")
        identity = self._get_chat_identity()
        await self.channel_layer.group_discard(group, self.channel_name)
        if hard and identity:
            await sync_to_async(self._redis_leave_chat)(name, identity)
            await self.channel_layer.group_send(
                group,
                {
                    "type": _WS_SEND,
                    "text": json.dumps(
                        {"event": "chat-viewer-left", "name": name, "viewer_id": identity["viewer_key"]}
                    ),
                },
            )
        # Soft disconnect: just leave the channel group. The presence key expires on its
        # own TTL; _prune_stale_viewers cleans up the hash on the next join.

    # -------------------------------------------------------------------------
    # Chat — messaging
    # -------------------------------------------------------------------------

    async def send_chat_message(self, *, user_id: int = None, name: str = None, message: str = None, **kwargs):
        log.debug("send_chat_message: user_id=%s, name=%s", user_id, name)
        if not message or not message.strip():
            return self._error("Empty message.", **kwargs)
        message = message.strip()[:500]

        # re-checked per message: privacy or password may have changed since join
        stream, err = await self._gated_chat_stream(name, **kwargs)
        if err:
            return err
        if not stream.live_chat:
            return self._error("Chat is not enabled for this stream.", **kwargs)

        identity = self._get_chat_identity()
        if identity is None:
            return self._error(_ERR_SESSION_NOT_READY, **kwargs)
        if not identity["user_id"] and not stream.anonymous_chat:
            return self._error("Anonymous chat is not enabled for this stream.", **kwargs)

        display_name, avatar_url = await self._get_chat_display()
        msg_data = {
            "user_id": identity["user_id"],
            "username": identity["username"],
            "display_name": display_name,
            "avatar_url": avatar_url,
            "message": message,
            "timestamp": time.time(),
        }

        # Rate limit, ban check, and history push in one sync call
        error = await sync_to_async(self._redis_send_message)(name, identity, msg_data)
        if error == "rate_limited":
            return self._error(_ERR_RATE_LIMITED, **kwargs)
        if error == "banned":
            return self._error("You are banned from this chat.", **kwargs)

        broadcast = {"event": "chat-message", "name": name}
        broadcast.update(msg_data)
        await self.channel_layer.group_send(
            f"stream-chat-{name}",
            {"type": _WS_SEND, "text": json.dumps(broadcast)},
        )

    # -------------------------------------------------------------------------
    # Chat — name change
    # -------------------------------------------------------------------------

    async def set_chat_name(self, *, user_id: int = None, name: str = None, custom_name: str = None, **kwargs):
        log.debug("set_chat_name: user_id=%s, name=%s, custom_name=%s", user_id, name, custom_name)
        _, err = await self._gated_chat_stream(name, **kwargs)
        if err:
            return err
        identity = self._get_chat_identity()
        if identity is None:
            return self._error(_ERR_SESSION_NOT_READY, **kwargs)
        if not custom_name or not custom_name.strip():
            return self._error("Name cannot be empty.", **kwargs)
        custom_name = custom_name.strip()[:32].replace("#", "")
        if not custom_name:
            return self._error("Invalid name.", **kwargs)

        user = self.scope["user"]
        is_admin = getattr(user, "is_superuser", False)

        if not is_admin:
            rate_key = f"chat:name_change:{identity['viewer_key']}"
            ttl = await sync_to_async(self._redis_check_name_rate)(rate_key)
            if ttl > 0:
                mins, secs = divmod(ttl, 60)
                wait = f"{mins}m {secs}s" if mins else f"{secs}s"
                return self._error(f"Name change on cooldown. Try again in {wait}.", **kwargs)

        # Block names that match any registered username or display name to prevent impersonation.
        name_lower = custom_name.lower()
        user_name_matches = hasattr(user, "username") and user.username.lower() == name_lower
        first_name_matches = (
            hasattr(user, "first_name") and bool(user.first_name) and user.first_name.lower() == name_lower
        )
        is_own_name = identity["user_id"] is not None and (user_name_matches or first_name_matches)
        if not is_own_name and await self._is_name_taken(custom_name):
            return self._error("That name is already used by a registered user.", **kwargs)

        session = self.scope.get("session")
        display_name = custom_name
        if identity["user_id"] is None:
            display_name, err = self._build_anonymous_display_name(custom_name, session)
            if err:
                return self._error(err, **kwargs)

        if session:
            session["chat_custom_name"] = custom_name
            await database_sync_to_async(session.save)()

        rate_key = f"chat:name_change:{identity['viewer_key']}" if not is_admin else None
        viewers = await sync_to_async(self._redis_apply_name_change)(name, identity, display_name, rate_key)
        if viewers is not None:
            await self.channel_layer.group_send(
                self._stream_chat_group,
                {"type": _WS_SEND, "text": json.dumps({"event": "chat-viewers", "name": name, "viewers": viewers})},
            )

        return {"event": "chat-name-set", "name": name, "display_name": display_name}

    # -------------------------------------------------------------------------
    # Chat — moderation
    # -------------------------------------------------------------------------

    async def ban_chat_user(self, *, user_id: int = None, name: str = None, target: str = None, **kwargs):
        log.debug("ban_chat_user: user_id=%s, name=%s, target=%s", user_id, name, target)
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        if not target or not target.strip():
            return self._error("No ban target provided.", **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(
            stream, user_id, "Only the stream owner can ban users.", **kwargs
        )
        if err:
            return err

        identity = self._get_chat_identity()
        error, target_viewer_key, viewers = await sync_to_async(self._redis_ban_user)(name, identity, target.strip())
        if error:
            return self._error(error, **kwargs)

        chat_group = f"stream-chat-{name}"
        await self.channel_layer.group_send(
            chat_group,
            {
                "type": _WS_SEND,
                "text": json.dumps({"event": "chat-banned", "name": name, "viewer_id": target_viewer_key}),
            },
        )
        await self.channel_layer.group_send(
            chat_group,
            {
                "type": _WS_SEND,
                "text": json.dumps({"event": "chat-viewers", "name": name, "viewers": viewers}),
            },
        )
        return None

    async def ban_message_cleanup(self, *, user_id: int = None, name: str = None, target: str = None, **kwargs):
        log.debug("ban_message_cleanup: user_id=%s, name=%s, target=%s", user_id, name, target)
        if not name:
            return self._error(_ERR_NO_STREAM_NAME, **kwargs)
        if not target or not target.strip():
            return self._error("No target provided.", **kwargs)
        stream = await self._fetch_stream(name)
        if not stream:
            return self._error(_ERR_STREAM_NOT_FOUND, **kwargs)
        err = await self._check_stream_owner_permission(
            stream, user_id, "Only the stream owner can clean up messages.", **kwargs
        )
        if err:
            return err

        target_username, target_user_id = await sync_to_async(self._redis_cleanup_history)(
            name, target.strip().lower()
        )
        if target_username is None:
            return self._error(f"No messages found from '{target.strip()}'.", **kwargs)

        await self.channel_layer.group_send(
            f"stream-chat-{name}",
            {
                "type": _WS_SEND,
                "text": json.dumps(
                    {
                        "event": "chat-message-cleanup",
                        "name": name,
                        "username": target_username,
                        "user_id": target_user_id,
                    }
                ),
            },
        )
        return None

    # -------------------------------------------------------------------------
    # Async helper methods (DB access)
    # -------------------------------------------------------------------------

    async def _fetch_stream(self, name: str):
        """Fetch a Stream by name, or return None."""
        return await Stream.objects.filter(name=name).afirst()

    async def _check_stream_owner_permission(self, stream, user_id: int, error_msg: str, **kwargs):
        """Return an error dict if the caller is not a superuser or the stream owner, else None."""
        if not self._may_modify(stream.user_id):
            return self._error(error_msg, **kwargs)
        return None

    async def _broadcast_stream_event(self, stream, data: dict) -> None:
        """Send stream metadata on ``home``; consumers forward it only to viewers allowed to see the stream."""
        await self.channel_layer.group_send("home", stream_access.stream_event(stream, data))

    async def _is_name_taken(self, custom_name: str) -> bool:
        """Return True if custom_name conflicts with any registered username or first name."""
        qs = CustomUser.objects.filter(Q(username__iexact=custom_name) | Q(first_name__iexact=custom_name))
        return await database_sync_to_async(qs.exists)()

    def _build_anonymous_display_name(self, custom_name: str, session):
        """Build a discriminated display name for an anonymous user. Returns (name, error) tuple."""
        session_key = session.session_key if session else None
        if not session_key:
            return None, _ERR_SESSION_NOT_READY
        return f"{custom_name}#{self._anon_number(session_key):05d}", None

    # -------------------------------------------------------------------------
    # Sync Redis helpers — called via sync_to_async to avoid blocking the loop
    # -------------------------------------------------------------------------

    def _redis_ping_presence(self, name: str, identity: dict) -> None:
        """Refresh presence key and extend the viewer hash TTL on each heartbeat ping."""
        redis = get_redis_connection("default")
        viewer_key = f"stream:{name}:chat_viewers"
        pipe = redis.pipeline()
        pipe.set(f"stream:{name}:chat_presence:{identity['viewer_key']}", 1, ex=60)
        pipe.expire(viewer_key, 3600)
        pipe.execute()

    def _redis_join_chat(self, name: str, identity: dict, viewer_data_dict: dict) -> tuple:
        """
        Ban check, presence detection, stale-viewer pruning, viewer registration,
        and history + viewer-list fetch — all in one sync call.

        Returns (banned, reconnecting, stale_ids, viewers, recent_messages).
        """
        redis = get_redis_connection("default")

        ban_key = f"stream:{name}:chat_banned"
        if redis.sismember(ban_key, identity["viewer_key"]):
            return True, False, [], [], []

        viewer_key = f"stream:{name}:chat_viewers"
        presence_key = f"stream:{name}:chat_presence:{identity['viewer_key']}"

        in_hash = redis.hexists(viewer_key, identity["viewer_key"])
        # Reconnecting = already in hash AND presence key still alive
        reconnecting = in_hash and bool(redis.exists(presence_key))

        stale = self._prune_stale_viewers(redis, name, viewer_key)

        # Register/refresh presence and viewer data in a single pipeline
        pipe = redis.pipeline()
        pipe.set(presence_key, 1, ex=60)
        pipe.hset(viewer_key, identity["viewer_key"], json.dumps(viewer_data_dict))
        pipe.expire(viewer_key, 3600)  # long TTL; refreshed on every ping
        pipe.execute()

        viewers = self._get_chat_viewers(redis, viewer_key)
        recent = self._get_recent_messages(redis, name)
        return False, reconnecting, stale, viewers, recent

    def _redis_leave_chat(self, name: str, identity: dict) -> None:
        """Hard-leave: remove viewer from hash and delete presence key atomically."""
        redis = get_redis_connection("default")
        pipe = redis.pipeline()
        pipe.hdel(f"stream:{name}:chat_viewers", identity["viewer_key"])
        pipe.delete(f"stream:{name}:chat_presence:{identity['viewer_key']}")
        pipe.execute()

    def _redis_send_message(self, name: str, identity: dict, msg_data: dict) -> Optional[str]:
        """
        Fixed-window rate limit (max 3 msgs/s), ban check, and history push.

        Returns 'rate_limited', 'banned', or None on success.
        The rate-limit window TTL is set only on window creation (SET NX EX),
        so sending multiple messages does not reset the 1-second window.
        """
        redis = get_redis_connection("default")

        rate_key = f"stream:{name}:rate:{identity['viewer_key']}"
        pipe = redis.pipeline()
        pipe.set(rate_key, 0, nx=True, ex=1)  # initialize window only if key is new
        pipe.incr(rate_key)
        _, count = pipe.execute()
        if count > 3:
            return "rate_limited"

        ban_key = f"stream:{name}:chat_banned"
        if redis.sismember(ban_key, identity["viewer_key"]):
            return "banned"

        history_key = f"stream:{name}:chat_history"
        pipe = redis.pipeline()
        pipe.lpush(history_key, json.dumps(msg_data))
        pipe.ltrim(history_key, 0, 49)
        pipe.expire(history_key, 3600)
        pipe.execute()

        return None

    def _redis_check_name_rate(self, rate_key: str) -> int:
        """Return the TTL (seconds) of the name-change rate-limit key, or -2 if unset."""
        redis = get_redis_connection("default")
        return redis.ttl(rate_key)

    def _redis_apply_name_change(
        self, name: str, identity: dict, display_name: str, rate_key: Optional[str]
    ) -> Optional[list]:
        """
        Set the name-change rate limit (if rate_key given) and update the viewer's
        display_name in the hash. Returns the refreshed viewer list, or None if
        the viewer is not currently in the hash.
        """
        redis = get_redis_connection("default")
        if rate_key:
            redis.set(rate_key, 1, ex=300)
        if not self._stream_chat_group:
            return None
        viewer_key = f"stream:{name}:chat_viewers"
        raw = redis.hget(viewer_key, identity["viewer_key"])
        if not raw:
            return None
        try:
            viewer_data = json.loads(raw)
            viewer_data["display_name"] = display_name
            redis.hset(viewer_key, identity["viewer_key"], json.dumps(viewer_data))
            return self._get_chat_viewers(redis, viewer_key)
        except (json.JSONDecodeError, TypeError):
            return None

    def _redis_ban_user(self, name: str, identity: Optional[dict], target: str) -> tuple:
        """
        Find target viewer by display name or username, add to the ban set,
        and remove from the viewer hash.

        Returns (error_str, target_viewer_key, viewers).
        On failure error_str is set and the other two are None.
        """
        redis = get_redis_connection("default")
        viewer_key = f"stream:{name}:chat_viewers"
        target_viewer_key = self._find_viewer_by_name(redis, viewer_key, target.lower())
        if not target_viewer_key:
            return f"No viewer found matching '{target}'.", None, None
        if identity and target_viewer_key == identity["viewer_key"]:
            return "You cannot ban yourself.", None, None

        ban_key = f"stream:{name}:chat_banned"
        pipe = redis.pipeline()
        pipe.sadd(ban_key, target_viewer_key)
        pipe.expire(ban_key, 86400)
        pipe.hdel(viewer_key, target_viewer_key)
        pipe.execute()

        viewers = self._get_chat_viewers(redis, viewer_key)
        return None, target_viewer_key, viewers

    def _redis_cleanup_history(self, name: str, target_lower: str) -> tuple:
        """
        Remove messages from target user from the history list.

        Returns (target_username, target_user_id), or (None, None) if no messages found.
        """
        redis = get_redis_connection("default")
        history_key = f"stream:{name}:chat_history"
        raw_history = redis.lrange(history_key, 0, -1)
        kept, target_username, target_user_id = self._filter_chat_history(raw_history, target_lower)
        if target_username is None:
            return None, None
        pipe = redis.pipeline()
        pipe.delete(history_key)
        if kept:
            pipe.rpush(history_key, *kept)
            pipe.expire(history_key, 3600)
        pipe.execute()
        return target_username, target_user_id

    # -------------------------------------------------------------------------
    # Static Redis utility methods
    # -------------------------------------------------------------------------

    @staticmethod
    def _prune_stale_viewers(redis, name: str, viewer_key: str) -> list:
        """
        Remove viewers whose presence key has expired (closed browser / missed two
        30s heartbeats). Uses a single pipelined batch of EXISTS calls instead of
        one round-trip per viewer.

        Returns list of pruned viewer_ids for leave broadcasts.
        """
        fields = [f.decode() if isinstance(f, bytes) else f for f in redis.hkeys(viewer_key)]
        if not fields:
            return []
        pipe = redis.pipeline()
        for field in fields:
            pipe.exists(f"stream:{name}:chat_presence:{field}")
        results = pipe.execute()
        stale = [f for f, alive in zip(fields, results, strict=True) if not alive]
        if stale:
            redis.hdel(viewer_key, *stale)
        return stale

    @staticmethod
    def _find_viewer_by_name(redis, viewer_key: str, target_lower: str) -> Optional[str]:
        """Return the viewer key matching target display_name or username (case-insensitive), or None."""
        raw_viewers = redis.hgetall(viewer_key)
        for vk, vraw in raw_viewers.items():
            try:
                v = json.loads(vraw)
            except (json.JSONDecodeError, TypeError):
                continue
            vk_str = vk.decode() if isinstance(vk, bytes) else vk
            if v.get("display_name", "").lower() == target_lower or v.get("username", "").lower() == target_lower:
                return vk_str
        return None

    @staticmethod
    def _filter_chat_history(raw_history, target_lower: str):
        """Filter history entries removing messages from target. Returns (kept, username, user_id)."""
        kept = []
        target_username = None
        target_user_id = None
        for raw in raw_history:
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                kept.append(raw)
                continue
            if msg.get("display_name", "").lower() == target_lower or msg.get("username", "").lower() == target_lower:
                target_username = target_username or msg.get("username")
                target_user_id = target_user_id or msg.get("user_id")
            else:
                kept.append(raw)
        return kept, target_username, target_user_id

    @staticmethod
    def _get_chat_viewers(redis, viewer_key: str) -> list:
        raw = redis.hgetall(viewer_key)
        viewers = []
        for v in raw.values():
            try:
                viewers.append(json.loads(v))
            except (json.JSONDecodeError, TypeError):
                pass
        return viewers

    @staticmethod
    def _get_recent_messages(redis, stream_name: str) -> list:
        history_key = f"stream:{stream_name}:chat_history"
        raw = redis.lrange(history_key, 0, 49)
        messages = []
        for item in reversed(raw):
            try:
                messages.append(json.loads(item))
            except (json.JSONDecodeError, TypeError):
                pass
        return messages

    # -------------------------------------------------------------------------
    # File / album management
    # -------------------------------------------------------------------------

    def _check_file_permission(self, pk: int, user_id: int, **kwargs):
        """Return (file_instance, error_dict). Exactly one will be non-None."""
        file = Files.objects.filter(pk=pk).first()
        if file is None:
            return None, self._error(_ERR_FILE_NOT_FOUND, **kwargs)
        if not self._may_modify(file.user_id):
            return None, self._error(_ERR_FILE_OWNED_BY_OTHER, **kwargs)
        return file, None

    def set_file_albums(
        self, *, user_id: int = None, pk: int = None, albums: List[int] = None, **kwargs
    ) -> Optional[dict]:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :param albums: List - List of Album IDs
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("set_file_albums user_id: %s pk: %s", user_id, pk)
        log.debug("albums: %s", albums)
        file, err = self._check_file_permission(pk, user_id, **kwargs)
        if err:
            return err
        file_albums = dict(Albums.objects.filter(files__id=pk).values_list("id", "name"))
        if not albums:
            albums = []
        if not isinstance(albums, list):
            albums = [albums]
        albums = [int(album) for album in albums]
        log.debug(f"Sent albums: {albums}")
        log.debug(f"Current Albums: {file_albums}")
        added = {}
        # only albums the caller owns may be attached (superusers: any album)
        allowed = Albums.objects.all() if self._authed_user().is_superuser else self._own_albums()
        for album_id in albums:
            if album_id not in file_albums:
                album = allowed.filter(id=album_id).first()
                if album is None:
                    log.warning("set_file_albums: user %s may not add to album %s", user_id, album_id)
                    continue
                file.albums.add(album)
                added[album.id] = album.name
                log.debug(f"Adding file {pk} to album {album.name}")
            else:
                del file_albums[album_id]
                log.debug(f"Keeping file {pk} in album {album_id}")
        for album_id in file_albums:
            log.debug(f"removing {pk} from {album_id}")
            file.albums.remove(Albums.objects.get(id=album_id))
        file_album_websocket.apply_async(
            args=[
                {"event": "set-file-albums", "file_id": pk, "added_to": added, "removed_from": file_albums},
                user_id,
            ],
            priority=0,
        )
        return None

    def remove_file_album(self, *, user_id: int = None, pk: int = None, album: int = None, **kwargs) -> Optional[dict]:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :param album: Integer = Album ID
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("remove_file_album user_id: %s pk: %s", user_id, pk)
        if not album:
            return self._error("No album specified.", **kwargs)
        file, err = self._check_file_permission(pk, user_id, **kwargs)
        if err:
            return err
        album = Albums.objects.filter(id=album).first()
        if album is None:
            return self._error(_ERR_ALBUM_NOT_FOUND, **kwargs)
        file.albums.remove(album)
        file_album_websocket.apply_async(
            args=[{"event": "set-file-albums", "file_id": pk, "removed_from": {album.id: album.name}}, user_id],
            priority=0,
        )
        return None

    def add_file_album(
        self,
        *,
        user_id: int = None,
        pk: int = None,
        album: int = None,
        album_name: str = None,
        create_if_absent: bool = True,
        **kwargs,
    ) -> Optional[dict]:
        """
        :param user_id: Integer - self.scope['user'].id - User ID
        :param pk: Integer - File ID
        :param album: Integer = Album ID
        :param album_name: String = Name of Album
        :param create_if_absent: Bool = Bool if to create album if cannot find matching album with name.
        :return: Dictionary - With Key: 'success': bool
        """
        log.debug("add_file_album user_id: %s pk: %s", user_id, pk)
        log.debug("name: %s", album_name)
        log.debug("create: %s", create_if_absent)
        if not album and not album_name:
            return self._error("No album specified.", **kwargs)
        file, err = self._check_file_permission(pk, user_id, **kwargs)
        if err:
            return err
        own_albums = self._own_albums()
        if album:
            qalbum = own_albums.filter(pk=album)
        else:
            qalbum = own_albums.filter(name=album_name)
        if qalbum:
            selected_album = qalbum[0]
        elif create_if_absent and album_name:
            selected_album = Albums.objects.create(user_id=self._authed_user().id, name=album_name)
        else:
            return self._error(_ERR_ALBUM_NOT_FOUND, **kwargs)
        file.albums.add(selected_album)
        file_album_websocket.apply_async(
            args=[
                {"event": "set-file-albums", "file_id": pk, "added_to": {selected_album.id: selected_album.name}},
                user_id,
            ],
            priority=0,
        )
        return None

    def bulk_edit_file_albums(
        self,
        *,
        user_id: int = None,
        pks: List[int] = None,
        albums: List[int] = None,
        album_name: str = None,
        action: str = None,
        **kwargs,
    ) -> Optional[dict]:
        if not pks:
            return self._error("No file IDs specified.", **kwargs)
        if not albums and not album_name:
            return self._error("No albums specified.", **kwargs)
        if action not in ("add", "remove"):
            return self._error("Action must be 'add' or 'remove'.", **kwargs)
        user = self._authed_user()
        if user is None:
            return self._error(_ERR_AUTH_REQUIRED, **kwargs)
        own_albums = self._own_albums()
        if album_name and action == "add":
            qalbum = own_albums.filter(name=album_name)
            album_objs = list(qalbum) if qalbum else [Albums.objects.create(user_id=user.id, name=album_name)]
        else:
            album_objs = list(own_albums.filter(id__in=albums or []))
            if not album_objs:
                return self._error("Albums not found.", **kwargs)
        files = self._owned_rows(Files, pks)
        count = 0
        for file in files:
            getattr(file.albums, action)(*album_objs)
            count += 1
        result = {"event": f"bulk-{action}-file-albums", "count": count}
        result["albums"] = [{"id": a.id, "name": a.name} for a in album_objs]
        result["pks"] = list(files.values_list("id", flat=True))
        file_album_websocket.apply_async(args=[result, user_id], priority=0)
        return None

    # ── Tags ──
    # File, album, and stream tag editing share the primitives in
    # home.util.tags. Files broadcast one (bulk-)set-file-tags event keyed by
    # id; albums and streams notify per entity, and albums additionally
    # dispatch album.updated (tagging never saves the row, so the post_save
    # signal that normally fires it does not).

    def _check_entity_permission(self, model, pk, user_id: int, label: str, **kwargs):
        """Return (instance, error_dict). Exactly one will be non-None."""
        entity = model.objects.filter(pk=pk).first()
        if entity is None:
            return None, self._error(f"{label} not found.", **kwargs)
        if not self._may_modify(entity.user_id):
            return None, self._error(f"{label} owned by another user.", **kwargs)
        return entity, None

    def _validate_bulk_tags(self, tags, action: str, **kwargs) -> tuple:
        names = clean_tag_names(tags)
        if not names:
            return None, self._error("No tags specified.", **kwargs)
        if action not in ("add", "remove"):
            return None, self._error("Invalid action.", **kwargs)
        return names, None

    def _file_tags_changed(self, event: dict, user_id: int) -> None:
        file_tag_websocket.apply_async(args=[event, user_id], priority=0)

    def _album_tags_changed(self, album, changed: dict, user_id: int) -> None:
        album_tag_websocket.apply_async(
            args=[{"event": "set-album-tags", "album_id": album.pk, **changed}, user_id],
            priority=0,
        )
        dispatch_webhook_event.delay(EVENT_ALBUM_UPDATED, album.user_id, build_album_payload(album))

    def _stream_tags_changed(self, stream, changed: dict, user_id: int) -> None:
        stream_tag_websocket.apply_async(
            args=[{"event": "set-stream-tags", "stream_name": stream.pk, **changed}, user_id],
            priority=0,
        )

    def add_file_tag(self, *, user_id: int = None, pk: int = None, tag: str = None, **kwargs) -> Optional[dict]:
        log.debug("add_file_tag: user_id=%s pk=%s tag=%s", user_id, pk, tag)
        if not tag or not tag.strip():
            return self._error(_ERR_NO_TAG_SPECIFIED, **kwargs)
        file, err = self._check_file_permission(pk, user_id, **kwargs)
        if err:
            return err
        name, created = add_entity_tag(file, tag, xmp=False)
        if created:
            self._file_tags_changed({"event": "set-file-tags", "file_id": pk, "added": [name]}, user_id)
        return None

    def remove_file_tag(self, *, user_id: int = None, pk: int = None, tag: str = None, **kwargs) -> Optional[dict]:
        log.debug("remove_file_tag: user_id=%s pk=%s tag=%s", user_id, pk, tag)
        if not tag:
            return self._error(_ERR_NO_TAG_SPECIFIED, **kwargs)
        file, err = self._check_file_permission(pk, user_id, **kwargs)
        if err:
            return err
        if not remove_entity_tag(file, tag, xmp=False):
            return self._error("Tag not found or cannot remove XMP-sourced tags.", **kwargs)
        self._file_tags_changed({"event": "set-file-tags", "file_id": pk, "removed": [tag]}, user_id)
        return None

    def _add_tag_handler(self, model, label: str, notify, *, user_id=None, pk=None, tag=None, **kwargs):
        log.debug("add_%s_tag: user_id=%s pk=%s tag=%s", label.lower(), user_id, pk, tag)
        if not tag or not tag.strip():
            return self._error(_ERR_NO_TAG_SPECIFIED, **kwargs)
        entity, err = self._check_entity_permission(model, pk, user_id, label, **kwargs)
        if err:
            return err
        name, created = add_entity_tag(entity, tag)
        if created:
            notify(entity, {"added": [name]}, user_id)
        return None

    def _remove_tag_handler(self, model, label: str, notify, *, user_id=None, pk=None, tag=None, **kwargs):
        log.debug("remove_%s_tag: user_id=%s pk=%s tag=%s", label.lower(), user_id, pk, tag)
        if not tag:
            return self._error(_ERR_NO_TAG_SPECIFIED, **kwargs)
        entity, err = self._check_entity_permission(model, pk, user_id, label, **kwargs)
        if err:
            return err
        if not remove_entity_tag(entity, tag):
            return self._error("Tag not found.", **kwargs)
        notify(entity, {"removed": [tag]}, user_id)
        return None

    def add_album_tag(self, **kwargs) -> Optional[dict]:
        return self._add_tag_handler(Albums, "Album", self._album_tags_changed, **kwargs)

    def remove_album_tag(self, **kwargs) -> Optional[dict]:
        return self._remove_tag_handler(Albums, "Album", self._album_tags_changed, **kwargs)

    def add_stream_tag(self, **kwargs) -> Optional[dict]:
        return self._add_tag_handler(Stream, "Stream", self._stream_tags_changed, **kwargs)

    def remove_stream_tag(self, **kwargs) -> Optional[dict]:
        return self._remove_tag_handler(Stream, "Stream", self._stream_tags_changed, **kwargs)

    def bulk_edit_file_tags(
        self, *, user_id: int = None, pks: List[int] = None, tags: List[str] = None, action: str = "add", **kwargs
    ) -> Optional[dict]:
        log.debug("bulk_edit_file_tags: user_id=%s pks=%s tags=%s action=%s", user_id, pks, tags, action)
        names, err = self._validate_bulk_tags(tags, action, **kwargs)
        if err:
            return err
        files = list(self._owned_rows(Files, pks))
        if not files:
            # nothing the caller may edit: create no tags, send no event
            return None
        file_pks = [file.pk for file in files]
        if action == "add":
            tag_objs = [Tag.objects.get_or_create_tag(name) for name in names]
            for file in files:
                for tag_obj in tag_objs:
                    file.tags.get_or_create(tag=tag_obj, defaults={"xmp": False})
            changed = {"added": [tag_obj.name for tag_obj in tag_objs]}
        else:
            removed_qs = FileTag.objects.filter(file_id__in=file_pks, tag__name__in=names, xmp=False)
            removed_pks = list(removed_qs.values_list("tag_id", flat=True).distinct())
            removed_qs.delete()
            Tag.objects.prune_orphans(removed_pks)
            changed = {"removed": names}
        self._file_tags_changed(
            {"event": "bulk-set-file-tags", "pks": file_pks, **changed},
            user_id,
        )
        return None

    def _bulk_edit_entity_tags(self, entities, names: list, action: str, notify, user_id: int) -> None:
        entities = list(entities)
        if not entities:
            # nothing the caller may edit: create no tags
            return
        if action == "add":
            # resolve canonical tags once, not per entity
            tag_objs = [Tag.objects.get_or_create_tag(name) for name in names]
            for entity in entities:
                added = [tag_obj.name for tag_obj in tag_objs if entity.tags.get_or_create(tag=tag_obj)[1]]
                if added:
                    notify(entity, {"added": added}, user_id)
        else:
            for entity in entities:
                removed = [name for name in names if remove_entity_tag(entity, name)]
                if removed:
                    notify(entity, {"removed": removed}, user_id)

    def bulk_edit_album_tags(
        self, *, user_id: int = None, pks: List[int] = None, tags: List[str] = None, action: str = "add", **kwargs
    ) -> Optional[dict]:
        log.debug("bulk_edit_album_tags: user_id=%s pks=%s tags=%s action=%s", user_id, pks, tags, action)
        names, err = self._validate_bulk_tags(tags, action, **kwargs)
        if err:
            return err
        albums = self._owned_rows(Albums, pks)
        self._bulk_edit_entity_tags(albums, names, action, self._album_tags_changed, user_id)
        return None

    def bulk_edit_stream_tags(
        self, *, user_id: int = None, pks: List[str] = None, tags: List[str] = None, action: str = "add", **kwargs
    ) -> Optional[dict]:
        log.debug("bulk_edit_stream_tags: user_id=%s pks=%s tags=%s action=%s", user_id, pks, tags, action)
        names, err = self._validate_bulk_tags(tags, action, **kwargs)
        if err:
            return err
        streams = self._owned_rows(Stream, pks)
        self._bulk_edit_entity_tags(streams, names, action, self._stream_tags_changed, user_id)
        return None

    async def check_for_update(self, *args, **kwargs) -> dict:
        log.debug("async - check_for_update")
        user = self._authed_user()
        if not (user and user.is_superuser):
            return self._error(_ERR_PERMISSION_DENIED)
        data = {"event": "message", "bsclass": "info", "delay": "2000", "message": "Checking for Update..."}
        await self.send(text_data=json.dumps(data))
        result = await sync_to_async(version_check)()
        log.debug("result: %s", result)
        site_settings = await database_sync_to_async(SiteSettings.objects.settings)()
        if site_settings.latest_version:
            message = f"Update Available: {site_settings.latest_version}"
            bsclass, delay = "warning", "6000"
        else:
            message = f"{site_settings.site_title} is Up-to-Date."
            bsclass, delay = "success", "6000"
        return {"event": "message", "bsclass": bsclass, "delay": delay, "message": message}
