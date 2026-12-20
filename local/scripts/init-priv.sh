#!/usr/bin/env bash
# Creates priv/.env (git-ignored) with generated local secrets. Existing keys are never
# changed: on a re-run only the keys the file lacks are appended. Same keys as init-priv.ps1.
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
priv="$root/priv"
env_file="$priv/.env"
mkdir -p "$priv"

secret() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24; }
# Cognito policy of the upstream pool: 12+ chars with upper, lower, digit and symbol.
user_password() { printf 'Coa-%s-9a' "$(secret)"; }

block() {
  # shellcheck disable=SC2016  # backticks below are literal text
  case "$1" in
    ANTHROPIC_API_KEY) printf '\n# Claude API key (https://console.anthropic.com). Leave empty to serve every model from Ollama.\nANTHROPIC_API_KEY=' ;;
    CLAUDE_CODE_OAUTH_TOKEN) printf '\n# Cloud profile (COA_PROFILE=cloud): token of your Claude seat, from `claude setup-token` on the host.\nCOA_PROFILE=\nCLAUDE_CODE_OAUTH_TOKEN=' ;;
    FUSEKI_ADMIN_PASSWORD) printf '\n# Generated passwords for the local stores\nFUSEKI_ADMIN_PASSWORD=%s' "$(secret)" ;;
    NEO4J_PASSWORD) printf 'NEO4J_PASSWORD=%s' "$(secret)" ;;
    SAMPLE_DB_PASSWORD) printf 'SAMPLE_DB_PASSWORD=%s' "$(secret)" ;;
    PAGILA_READER_PASSWORD) printf '# Read-only login COA uses to scan the sample databases (scripts/load-pagila.*)\nPAGILA_READER_PASSWORD=%s' "$(secret)" ;;
    COA_ADMIN_EMAIL) printf '\n# First web user (group Admin -> platform-admin). Used by the bootstrap; change before the first start if you like.\nCOA_ADMIN_EMAIL=admin@coa.local' ;;
    COA_ADMIN_PASSWORD) printf 'COA_ADMIN_PASSWORD=%s' "$(user_password)" ;;
  esac
}

if [ ! -f "$env_file" ]; then
  printf '# Private settings for the local COA stack. This folder is git-ignored.\n' >"$env_file"
fi

added=""
for key in ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN FUSEKI_ADMIN_PASSWORD NEO4J_PASSWORD \
           SAMPLE_DB_PASSWORD PAGILA_READER_PASSWORD COA_ADMIN_EMAIL COA_ADMIN_PASSWORD; do
  if ! grep -q "^$key=" "$env_file"; then
    # keep the file ending in a newline before appending
    if [ -s "$env_file" ] && [ "$(tail -c 1 "$env_file" | od -An -c | tr -d ' ')" != '\n' ]; then echo >>"$env_file"; fi
    { block "$key"; echo; } >>"$env_file"
    added="$added${added:+, }$key"
  fi
done

if [ -z "$added" ]; then echo "priv/.env is complete; not touching it."; else echo "priv/.env: added $added"; fi
