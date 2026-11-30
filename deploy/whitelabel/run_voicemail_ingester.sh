#!/bin/bash
set -e

env_file=/etc/pbx-voicemail-ingester.env
worker_dir=/opt/pbx-whitelable/deploy/whitelabel/voicemail_ingester

[ -r "$env_file" ] || { echo "Cannot read $env_file" >&2; exit 1; }
command -v setpriv >/dev/null || { echo "setpriv is required for voicemail-ingester" >&2; exit 1; }

set -a
source "$env_file"
set +a

exec setpriv --reuid=pbx-voicemail --regid=freeswitch --init-groups \
  "$worker_dir/.venv/bin/python" "$worker_dir/worker.py"
