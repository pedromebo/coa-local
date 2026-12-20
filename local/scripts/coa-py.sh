#!/usr/bin/env bash
# Runs a script from local/scripts inside the coa-api image, on the stack's network, with the
# private env file, the AWS emulator settings and the usual mounts:
#   /scripts  local/scripts (read-only)      /runtime  stack runtime volume (read-only)
#   /certs    stack CA (read-only)           /fibo     local/data/fibo
#   /data     local/data/<NAME>, with --data NAME
# Options (before the script name):
#   --data NAME      mount local/data/NAME at /data
#   --detach NAME    run in the background as container NAME (docker logs -f NAME to follow)
#   --port N         publish 127.0.0.1:N -> N
#   --env K=V        extra environment variable (repeatable)
# Examples:
#   ./local/scripts/coa-py.sh register_pagila.py
#   ./local/scripts/coa-py.sh --data ifrs9 eval_ifrs9.py --label claude
set -euo pipefail
export MSYS_NO_PATHCONV=1

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
hp() {
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) if [ -x /usr/bin/cygpath ]; then /usr/bin/cygpath -m "$1"; else printf '%s' "$1"; fi ;;
    *) printf '%s' "$1" ;;
  esac
}

mode=(--rm)
extra=()
while [ $# -gt 0 ]; do
  case "$1" in
    --data) mkdir -p "$root/local/data/$2"; extra+=(-v "$(hp "$root/local/data/$2"):/data"); shift 2 ;;
    --detach) mode=(-d --name "$2" --no-healthcheck); shift 2 ;;
    --port) extra+=(-p "127.0.0.1:$2:$2"); shift 2 ;;
    --env) extra+=(-e "$2"); shift 2 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) break ;;
  esac
done
[ $# -ge 1 ] || { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
script="$1"; shift

mkdir -p "$root/local/data/fibo"
exec docker run "${mode[@]}" ${extra[@]+"${extra[@]}"} --network coa-local_default --add-host host.docker.internal:host-gateway \
  --env-file "$(hp "$root/priv/.env")" \
  -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1 \
  -e AWS_ENDPOINT_URL=http://floci:4566 \
  -v coa-local_coa-runtime:/runtime:ro -v coa-local_coa-certs:/certs:ro \
  -v "$(hp "$here"):/scripts:ro" -v "$(hp "$root/local/data/fibo"):/fibo" \
  --entrypoint python coa-local-coa-api -u "/scripts/$script" "$@"
