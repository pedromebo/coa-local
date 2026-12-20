# shellcheck shell=bash
# Shared helpers for load-pagila.sh and load-ifrs9.sh (sourced, not run).
# SQL goes in as a file copied into the sample-db container, so nothing depends on stdin
# forwarding or on the host shell's encoding.
export MSYS_NO_PATHCONV=1  # Git Bash: keep container paths (/tmp/load.sql) as they are

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
local_dir="$(dirname "$here")"
root="$(dirname "$local_dir")"
# Host paths as Docker expects them: Windows form under Git Bash (its own cygpath, not another one on PATH)
hp() {
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) if [ -x /usr/bin/cygpath ]; then /usr/bin/cygpath -m "$1"; else printf '%s' "$1"; fi ;;
    *) printf '%s' "$1" ;;
  esac
}

compose=(compose -f "$(hp "$local_dir/docker-compose.yml")" --env-file "$(hp "$root/priv/.env")")

sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

# psql_file DB PATH [query]: runs a SQL file; with "query", prints the result unaligned
psql_file() {
  local db="$1" path="$2" flags="-q"
  [ "${3:-}" = "query" ] && flags="-tA"
  local out
  out="$(docker "${compose[@]}" cp "$(hp "$path")" sample-db:/tmp/load.sql 2>&1)" \
    || { echo "$out" >&2; echo "could not copy $path into sample-db" >&2; return 1; }
  docker "${compose[@]}" exec -T sample-db psql -v ON_ERROR_STOP=1 $flags -U sample -d "$db" -f /tmp/load.sql \
    || { echo "psql failed on database $db" >&2; return 1; }
}

# psql_sql DB SQL [query]
psql_sql() {
  local tmp; tmp="$(mktemp)"
  printf '%s\n' "$2" >"$tmp"
  local rc=0
  psql_file "$1" "$tmp" "${3:-}" | tr -d '\r' || rc=$?
  rm -f "$tmp"
  return $rc
}

# Reader password from priv/.env (init-priv.sh generates it), single quotes doubled for SQL
reader_password() {
  bash "$here/init-priv.sh" >/dev/null
  local pw; pw="$(grep -E '^PAGILA_READER_PASSWORD=' "$root/priv/.env" | head -n 1 | cut -d= -f2- | tr -d '\r')"
  printf '%s' "${pw//\'/\'\'}"
}

# grant_reader DB: read-only login coa_reader on DB, re-applied every run so a changed password takes effect.
# information_schema only shows key constraints to a role with a privilege other than SELECT, so COA
# would see no primary/foreign keys: REFERENCES adds that and no write access.
grant_reader() {
  local db="$1" pw; pw="$(reader_password)"
  psql_sql "$db" "DO \$\$BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='coa_reader') THEN CREATE ROLE coa_reader LOGIN; END IF;
END\$\$;
ALTER ROLE coa_reader WITH LOGIN PASSWORD '$pw';
GRANT CONNECT ON DATABASE $db TO coa_reader;
GRANT USAGE ON SCHEMA public TO coa_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO coa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO coa_reader;
GRANT REFERENCES ON ALL TABLES IN SCHEMA public TO coa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT REFERENCES ON TABLES TO coa_reader;"
}
