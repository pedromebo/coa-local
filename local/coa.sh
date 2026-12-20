#!/usr/bin/env bash
# Wrapper for docker compose with the private env file (Linux, macOS, Git Bash on Windows):
#   ./local/coa.sh up -d    ./local/coa.sh ps    ./local/coa.sh logs -f bedrock-gateway    ./local/coa.sh down
# COA_PROFILE=cloud (environment or priv/.env) adds docker-compose.cloud.yml: Claude instead of local models.
set -euo pipefail
export MSYS_NO_PATHCONV=1  # Git Bash: pass container paths (/tmp/...) through untouched

here="$(cd "$(dirname "$0")" && pwd)"
root="$(dirname "$here")"
env_file="$root/priv/.env"
# Host paths as Docker expects them: Windows form under Git Bash (its own cygpath, not another one on PATH)
hp() {
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) if [ -x /usr/bin/cygpath ]; then /usr/bin/cygpath -m "$1"; else printf '%s' "$1"; fi ;;
    *) printf '%s' "$1" ;;
  esac
}

bash "$here/scripts/init-priv.sh" >/dev/null  # creates priv/.env or appends missing keys

profile="${COA_PROFILE:-}"
if [ -z "$profile" ] && [ -f "$env_file" ]; then
  profile="$(grep -E '^[[:space:]]*COA_PROFILE[[:space:]]*=[[:space:]]*[^[:space:]]' "$env_file" | head -n 1 \
    | sed -E 's/^[[:space:]]*COA_PROFILE[[:space:]]*=[[:space:]]*([^[:space:]]+).*/\1/' || true)"
fi

files=(-f "$(hp "$here/docker-compose.yml")")
if [ "$profile" = "cloud" ]; then files+=(-f "$(hp "$here/docker-compose.cloud.yml")"); fi
exec docker compose "${files[@]}" --env-file "$(hp "$env_file")" "$@"
