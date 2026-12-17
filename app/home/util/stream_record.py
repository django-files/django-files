import hmac
import logging
import os
import re
from typing import Optional

from django.conf import settings

log = logging.getLogger("app")

# Must match nginx/record.conf's record_path — the shared media_dir volume
# mounted at /data/media in the nginx, app, and worker containers.
RECORD_DIR = "/data/media/record"
# nginx-rtmp names files `{name}{record_suffix}` and record_suffix is
# `-%y%m%d-%T.flv`. Require that exact suffix so a callback for one stream
# cannot delete or import another stream's file (`a` must not match `a-victim-...`).
# Do not also restrict the stream name: RTMP publish auto-creates streams whose
# names are not limited to the web create-form charset, and a rejected name
# would leave the .flv in RECORD_DIR forever.
_RECORD_SUFFIX = re.compile(r"-\d{6}-\d{2}:\d{2}:\d{2}\.flv$")


def record_hook_secret() -> str:
    """Shared secret nginx-rtmp puts in the on_record_done path.

    RECORD_HOOK_SECRET overrides the file the nginx entrypoint writes on the
    shared media volume. Empty means fail closed.
    """
    if settings.RECORD_HOOK_SECRET:
        return settings.RECORD_HOOK_SECRET
    try:
        with open(settings.RECORD_HOOK_SECRET_FILE) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def record_hook_secret_valid(provided: str) -> bool:
    secret = record_hook_secret()
    if not secret or not provided:
        return False
    return hmac.compare_digest(secret, provided)


def recording_for_stream(path: str, name: str) -> Optional[str]:
    """Resolved recording path, or None unless it is this stream's own file."""
    if not name or "/" in name or "\\" in name or "\x00" in name:
        return None
    resolved = validate_recording_path(path)
    if not resolved:
        return None
    base = os.path.basename(resolved)
    prefix = f"{name}-"
    if not base.startswith(prefix) or not _RECORD_SUFFIX.fullmatch(base[len(name) :]):
        log.warning("recording_for_stream: path %s does not belong to stream %s", path, name)
        return None
    return resolved


def validate_recording_path(path: str) -> Optional[str]:
    """Resolve `path` and confirm it is confined to RECORD_DIR before it's opened
    or deleted. `path` originates from nginx's on_record_done HTTP callback."""
    if not path:
        return None
    resolved = os.path.realpath(path)
    record_dir = os.path.realpath(RECORD_DIR) + os.sep
    if not resolved.startswith(record_dir):
        log.warning("validate_recording_path: rejected path outside RECORD_DIR: %s", path)
        return None
    return resolved


def delete_recording_file(path: str) -> None:
    resolved = validate_recording_path(path)
    if resolved and os.path.exists(resolved):
        try:
            os.remove(resolved)
        except OSError:
            log.exception("delete_recording_file: failed to remove %s", resolved)
