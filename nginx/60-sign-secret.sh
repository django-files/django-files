#!/usr/bin/env sh

set -e

echo "$0 - Starting as: $(whoami)"

mkdir -p /data/media/record
# nginx (uid 101, `user nginx;`) writes the .flv here; the app/worker
# containers (uid 1000, group 1000 there) read it, remux it, and delete it.
# Neither side owns the other's files, so make the directory group-writable
# by gid 1000 with setgid so files nginx creates are still deletable/writable
# by the app/worker containers (and vice versa) regardless of which side
# reused an inode first.
chown nginx:1000 /data/media/record
chmod 2775 /data/media/record

# tusd sidecar (uid 1000, same as the app/worker containers) writes partial
# uploads here; the worker imports and deletes them. Created here as well as
# in the app image so bind-mounted media dirs (swarm) get it too.
mkdir -p /data/media/tus
chown 1000:1000 /data/media/tus

# Shared secret for the tusd -> app hook endpoint (defense in depth on top of
# the nginx 404 + internal-network containment). Single writer: generated here
# as root; the tusd entrypoint wrapper and the app (both uid 1000) read it
# from the shared volume. TUS_HOOK_SECRET env overrides it on both sides.
mkdir -p /data/media/db
if [ ! -s "/data/media/db/tus-hook.secret" ];then
    echo "Created tus hook secret: /data/media/db/tus-hook.secret"
    tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 50 > "/data/media/db/tus-hook.secret"
fi
chown 1000:1000 /data/media/db/tus-hook.secret
chmod 600 /data/media/db/tus-hook.secret

# Shared secret for nginx-rtmp's on_record_done callback. Same containment as
# the tus hook: the public server 404s /api/hooks/stream-record/, and the app rejects
# a call that does not carry this secret. Alphanumeric so it is safe in the
# notify URL path and in the sed substitution below.
#
# Validate before writing: an invalid RECORD_HOOK_SECRET must not be persisted,
# or every later start (even without the variable) would fail on the bad file.
# This script is sourced under `set -x` by nginx/docker-entrypoint.sh, which
# would print the secret into the container log, so tracing is paused for the
# block below and restored afterwards only if it was on.
record_xtrace=""
case $- in
    *x*)
        record_xtrace=1
        ;;
    *)
        ;;
esac
set +x

# Succeeds for a non-empty value made of ASCII letters and digits only.
record_secret_ok() {
    case "$1" in
        *[!A-Za-z0-9]*|'')
            return 1
            ;;
        *)
            return 0
            ;;
    esac
}

record_secret_file="/data/media/db/record-hook.secret"
if [ -n "${RECORD_HOOK_SECRET}" ]; then
    if ! record_secret_ok "${RECORD_HOOK_SECRET}"; then
        echo "RECORD_HOOK_SECRET must be alphanumeric only (A-Z, a-z, 0-9); ${record_secret_file} was not changed"
        exit 1
    fi
    printf '%s' "${RECORD_HOOK_SECRET}" > "${record_secret_file}"
elif [ ! -s "${record_secret_file}" ]; then
    echo "Created record hook secret: ${record_secret_file}"
    tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 50 > "${record_secret_file}"
fi
chown 1000:1000 "${record_secret_file}"
chmod 600 "${record_secret_file}"
record_secret=$(cat "${record_secret_file}")
if ! record_secret_ok "${record_secret}"; then
    echo "Invalid record hook secret in ${record_secret_file}: it must be non-empty and alphanumeric only (A-Z, a-z, 0-9)."
    echo "Delete ${record_secret_file} to have a new one generated, or replace its content."
    exit 1
fi
sed "s/{{record_hook_secret}}/${record_secret}/g" -i /opt/nginx/record.conf
unset record_secret

if [ -n "${record_xtrace}" ]; then
    set -x
fi

if [ -n "${SECRET}" ] || [ -n "${SECRET_KEY}" ];then
    echo "Writing Secret Key Variable to File: /data/media/db/secret.key"
    printf "%s" "${SECRET}${SECRET_KEY}" > /data/media/db/secret.key
else
    if [ ! -f "/data/media/db/secret.key" ];then
        echo "Created Secret Key File: /data/media/db/secret.key"
        tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 50 > "/data/media/db/secret.key"
    else
        # TODO: Verify Key is Valid?
        echo "Using Secret Key File: /data/media/db/secret.key"
    fi
fi

while [ ! -f "/data/media/db/secret.key" ]; do
    echo "Waiting for secret.key to be set by app..."
    sleep 1
done

secret=$(cat /data/media/db/secret.key)
sed "s/{{nginx_signing_secret}}/${secret}/g" -i /etc/nginx/nginx.conf

# Template the shared upload cap into client_max_body_size. Same env var the
# app reads (UPLOAD_MAX_SIZE in settings.py) so nginx and Django always agree.
upload_max="${UPLOAD_MAX_SIZE:-5G}"
case "${upload_max}" in
    ''|*[!0-9kKmMgG]*)
        echo "Invalid UPLOAD_MAX_SIZE: '${upload_max}' - using default: 5G"
        upload_max="5G";;
    *)
        ;;
esac
echo "client_max_body_size: ${upload_max}"
sed "s/{{upload_max_size}}/${upload_max}/g" -i /etc/nginx/nginx.conf

# Template the tusd upstream. Defaults to the sidecar's service name for the
# standalone nginx image used by every compose stack; the all-in-one image's
# Dockerfile overrides TUSD_UPSTREAM to a literal 127.0.0.1:8080 (tusd runs
# as a local supervisord process there, not a separately-resolvable host).
tusd_upstream="${TUSD_UPSTREAM:-tusd:8080}"
echo "tusd_upstream: ${tusd_upstream}"
sed "s/{{tusd_upstream}}/${tusd_upstream}/g" -i /etc/nginx/nginx.conf

# Template the app upstream. Defaults to the app container's service name for
# the standalone nginx image used by every compose stack, resolvable via
# Docker's embedded DNS (127.0.0.11) at request time; the all-in-one image's
# Dockerfile overrides APP_UPSTREAM to a literal 127.0.0.1:9000 (app runs as a
# local supervisord process there, and the `resolver` directive only queries
# real DNS servers — it never falls back to /etc/hosts, so the "app" alias
# added there for other tools doesn't help here).
app_upstream="${APP_UPSTREAM:-app:9000}"
echo "app_upstream: ${app_upstream}"
sed "s/{{app_upstream}}/${app_upstream}/g" -i /etc/nginx/nginx.conf

echo "$0 - Finished"
