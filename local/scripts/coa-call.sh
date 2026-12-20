#!/usr/bin/env bash
# Calls the local COA API as COA_ADMIN_EMAIL:
#   ./local/scripts/coa-call.sh GET /namespaces
#   ./local/scripts/coa-call.sh POST /namespaces/<id>/induce '{"datasource_ids": ["..."]}'
set -euo pipefail
export MSYS_NO_PATHCONV=1

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
# Host paths as Docker expects them: Windows form under Git Bash (its own cygpath, not another one on PATH)
hp() {
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) if [ -x /usr/bin/cygpath ]; then /usr/bin/cygpath -m "$1"; else printf '%s' "$1"; fi ;;
    *) printf '%s' "$1" ;;
  esac
}

method="${1:-GET}"; path="${2:-/namespaces}"; body="${3:-}"
args=("$method" "$path")
if [ -n "$body" ]; then args+=("$body"); fi

docker run --rm --network coa-local_default --env-file "$(hp "$root/priv/.env")" \
  -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1 \
  -e AWS_ENDPOINT_URL=http://floci:4566 \
  -v coa-local_coa-runtime:/runtime:ro -v "$(hp "$here"):/scripts:ro" \
  --entrypoint python coa-local-coa-api /scripts/coa_call.py "${args[@]}"
