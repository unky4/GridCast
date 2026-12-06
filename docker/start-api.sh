#!/bin/sh
set -eu
# Validate before expansion; exec delivers SIGTERM directly to Uvicorn.
case "${PORT:-8000}" in ''|*[!0-9]*) echo 'PORT must be numeric' >&2; exit 2;; esac
if [ "${PORT:-8000}" -lt 1 ] || [ "${PORT:-8000}" -gt 65535 ]; then
    echo 'PORT must be in 1..65535' >&2; exit 2
fi
exec uvicorn gridcast.api.main:app --host 0.0.0.0 --port "${PORT:-8000}"
