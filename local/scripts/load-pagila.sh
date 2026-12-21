#!/usr/bin/env bash
# Loads the Pagila sample database (https://github.com/devrimgunduz/pagila, PostgreSQL license)
# into the sample-db container as database "pagila", plus a read-only login "coa_reader" that
# COA's JDBC connector uses. Idempotent: an existing pagila database is left as it is unless
# --reset is given. Same behaviour as load-pagila.ps1.
#   ./local/scripts/load-pagila.sh [--reset]
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/sample-db.sh"

reset=""; [ "${1:-}" = "--reset" ] && reset=1
data_dir="$local_dir/data/pagila"  # git-ignored

# Pinned upstream commit and the SHA-256 of each file at that commit.
commit="6ea53f812254c91a602f61c0ef62beca3fa676b1"
mkdir -p "$data_dir"
for entry in "pagila-schema.sql:071ee940a73c8f4fad2997185788065291607e2c55559e3747959e8275391536" \
             "pagila-data.sql:a88efa94c7ae8bc9cf55def4efc9f164d064d5b9cd93f11719ba3b5ace1602f7"; do
  name="${entry%%:*}"; want="${entry#*:}"; target="$data_dir/$name"
  if [ ! -f "$target" ]; then
    echo "Downloading $name ..."
    curl -fsSL -o "$(hp "$target")" "https://raw.githubusercontent.com/devrimgunduz/pagila/$commit/$name"
  fi
  got="$(sha256 "$target")"
  if [ "$got" != "$want" ]; then rm -f "$target"; echo "$name has SHA-256 $got, expected $want; file removed" >&2; exit 1; fi
done

bash "$local_dir/coa.sh" up -d --wait sample-db >/dev/null

exists="$(psql_sql sample "SELECT 1 FROM pg_database WHERE datname='pagila'" query)"
if [ "$exists" = "1" ] && [ -n "$reset" ]; then
  psql_sql sample "DROP DATABASE pagila WITH (FORCE);"
  exists=""
fi
if [ "$exists" != "1" ]; then
  # The dump assigns ownership to "postgres", which this image does not create.
  psql_sql sample "DO \$\$BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='postgres') THEN CREATE ROLE postgres NOLOGIN; END IF; END\$\$; CREATE DATABASE pagila;"
  echo "Loading schema ..."
  psql_file pagila "$data_dir/pagila-schema.sql"
  echo "Loading data (about a minute) ..."
  psql_file pagila "$data_dir/pagila-data.sql"
else
  echo "Database pagila already exists (use --reset to reload)."
fi

grant_reader pagila
count="$(psql_sql pagila "SELECT count(*) FROM rental" query)"
echo "pagila ready: $count rentals; login coa_reader (read-only), host sample-db:5432 inside the stack, localhost:5433 from the host."
