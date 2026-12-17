import hmac
import logging
import os
import re
from typing import Optional
from urllib.parse import quote

from django.conf import settings

log = logging.getLogger("app")

# Must match nginx/record.conf's record_path — the shared media_dir volume
# mounted at /data/media in the nginx, app, and worker containers.
RECORD_DIR = "/data/media/record"
# nginx-rtmp names files `{escaped name}{record_suffix}` and record_suffix is
# `-%y%m%d-%T.flv` (nginx/record.conf), always 20 characters. Require exactly
# that suffix so a callback for one stream cannot delete or import another
# stream's file (`a` must not match `a-victim-...`): the basename minus the
# fixed-length suffix must equal the whole escaped name.
# Do not also restrict the stream name: RTMP publish auto-creates streams whose
# names are not limited to the web create-form charset, and a rejected name
# would leave the .flv in RECORD_DIR forever. That holds only if the name is
# compared the way nginx-rtmp writes it: it percent-escapes the name in the
# filename (every byte except alphanumerics and `-._~`, as uppercase %XX,
# UTF-8 bytes included) but passes the raw name in the callback, so `a:b` is
# recorded as `a%3Ab-...` and `my%20stream` as `my%2520stream-...`.
# urllib.parse.quote(name, safe="") produces the same escaping.
# ASCII digits only: `\d` would also accept other Unicode digits.
_RECORD_SUFFIX = re.compile(r"-[0-9]{6}-[0-9]{2}:[0-9]{2}:[0-9]{2}\.flv")
_RECORD_SUFFIX_LEN = len("-yymmdd-HH:MM:SS.flv")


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


def _is_recording_of(base: str, name: str) -> bool:
    """True if `base` is exactly nginx-rtmp's file name for stream `name`:
    the percent-escaped name followed by the fixed-width record suffix."""
    stem, suffix = base[:-_RECORD_SUFFIX_LEN], base[-_RECORD_SUFFIX_LEN:]
    return stem == quote(name, safe="") and _RECORD_SUFFIX.fullmatch(suffix) is not None


def recording_for_stream(path: str, name: str) -> Optional[str]:
    """Resolved recording path, or None unless it is this stream's own file.

    Path separators in `name` need no check of their own: the escaped name
    cannot contain them (`a/b` is recorded as `a%2Fb-...`), so the basename
    comparison already rules out traversal. NUL is still refused up front
    because `name` goes on to a database lookup.
    """
    if not name or "\x00" in name:
        return None
    resolved = validate_recording_path(path)
    if not resolved:
        return None
    if not _is_recording_of(os.path.basename(resolved), name):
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
