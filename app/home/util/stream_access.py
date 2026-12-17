"""
Stream visibility helpers shared by the live page, the WebSocket consumer and
Celery broadcasts.

Access rules mirror ``home.views.live_view``: the owner and superusers always
pass; a private stream requires an authenticated user; a password-protected
stream additionally requires proof of the current password. The live page
records that proof in the session as an HMAC bound to the stream's *current*
password, so changing the password invalidates every earlier grant.
"""

import json
import logging
from importlib import import_module

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.utils.crypto import constant_time_compare, salted_hmac

log = logging.getLogger("app")

SESSION_GRANTS_KEY = "stream_access_grants"
_GRANT_SALT = "home.stream_access.password_grant"
_MAX_SESSION_GRANTS = 50

VISIBILITY_PUBLIC = "public"
VISIBILITY_MEMBERS = "members"
VISIBILITY_PROTECTED = "protected"

STREAM_EVENT_TYPE = "stream.event"
REVALIDATE_EVENT_TYPE = "chat.revalidate"


def watch_group(name: str) -> str:
    """Channel group of consumers that passed the access gate for a stream."""
    return f"stream-watch-{name}"


def stream_visibility(stream) -> str:
    if stream.password:
        return VISIBILITY_PROTECTED
    if not stream.public:
        return VISIBILITY_MEMBERS
    return VISIBILITY_PUBLIC


def password_grant(stream) -> str:
    """HMAC proving knowledge of the stream's current password."""
    return salted_hmac(_GRANT_SALT, f"{stream.name}\x00{stream.password}").hexdigest()


def password_matches(stream, supplied) -> bool:
    return bool(stream.password) and isinstance(supplied, str) and constant_time_compare(supplied, stream.password)


def remember_password_grant(session, stream) -> None:
    """Record in the session that the visitor passed the stream's password gate."""
    grants = session.get(SESSION_GRANTS_KEY) or {}
    token = password_grant(stream)
    if grants.get(stream.name) == token:
        return
    grants.pop(stream.name, None)
    grants[stream.name] = token
    while len(grants) > _MAX_SESSION_GRANTS:
        grants.pop(next(iter(grants)))
    session[SESSION_GRANTS_KEY] = grants


def session_grant_matches(session_key: str, stream) -> bool:
    """Load the session fresh by key and check it holds a grant for the current password."""
    if not session_key:
        return False
    store = import_module(settings.SESSION_ENGINE).SessionStore(session_key=session_key)
    grant = (store.get(SESSION_GRANTS_KEY) or {}).get(stream.name)
    return isinstance(grant, str) and constant_time_compare(grant, password_grant(stream))


def stream_event(stream, data: dict) -> dict:
    """
    Channel-layer message for stream metadata sent to the shared ``home``
    group. Each consumer forwards it only when its viewer may see the stream
    (see ``HomeConsumer.stream_event``).
    """
    return {
        "type": STREAM_EVENT_TYPE,
        "name": stream.name,
        "owner_id": stream.user_id,
        "visibility": stream_visibility(stream),
        "text": json.dumps(data),
    }


def notify_stream_access_changed(name: str) -> None:
    """Ask every consumer watching the stream to re-check its access (sync callers)."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(watch_group(name), {"type": REVALIDATE_EVENT_TYPE, "name": name})
    except Exception:
        log.exception("stream access revalidation failed for %s", name)
