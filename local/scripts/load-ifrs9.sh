#!/usr/bin/env bash
# Loads the synthetic IFRS 9 dataset (scripts/generate_ifrs9.py) into the sample-db container as
# database "ifrs9", and gives the read-only login "coa_reader" SELECT on it. Generates the data
# first if data/ifrs9 does not exist. Idempotent: an existing ifrs9 database is left as it is
# unless --reset is given. Same behaviour as load-ifrs9.ps1.
#   ./local/scripts/load-ifrs9.sh [--reset]
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/sample-db.sh"

reset=""; [ "${1:-}" = "--reset" ] && reset=1
data_dir="$local_dir/data/ifrs9"  # git-ignored

if [ ! -f "$data_dir/ifrs9.sql" ]; then
  echo "Generating the dataset ..."
  docker run --rm -v "$(hp "$local_dir"):/w" -w /w python:3.12-slim python scripts/generate_ifrs9.py >/dev/null
fi

bash "$local_dir/coa.sh" up -d --wait sample-db >/dev/null

exists="$(psql_sql sample "SELECT 1 FROM pg_database WHERE datname='ifrs9'" query)"
if [ "$exists" = "1" ] && [ -n "$reset" ]; then
  psql_sql sample "DROP DATABASE ifrs9 WITH (FORCE);"
  exists=""
fi
if [ "$exists" != "1" ]; then
  psql_sql sample "CREATE DATABASE ifrs9;"
  echo "Loading ifrs9.sql ..."
  psql_file ifrs9 "$data_dir/ifrs9.sql"
else
  echo "Database ifrs9 already exists (use --reset to reload)."
fi

grant_reader ifrs9
count="$(psql_sql ifrs9 "SELECT count(*) FROM exposure_snapshot" query)"
echo "ifrs9 ready: $count exposure snapshots; login coa_reader (read-only), host sample-db:5432 inside the stack."
