# Loads the synthetic IFRS 9 dataset (scripts/generate_ifrs9.py) into the sample-db container as
# database "ifrs9", and gives the read-only login "coa_reader" (created by load-pagila.ps1, or here
# if missing) SELECT on it. Generates the data first if data/ifrs9 does not exist.
# Idempotent: an existing ifrs9 database is left as it is unless -Reset is given.
#   .\local\scripts\load-ifrs9.ps1 [-Reset]
param([switch]$Reset)
$ErrorActionPreference = "Stop"

$here = $PSScriptRoot
$local = Split-Path -Parent $here
$root = Split-Path -Parent $local
$dataDir = Join-Path $local "data\ifrs9"          # git-ignored
$coa = Join-Path $local "coa.ps1"

if (-not (Test-Path (Join-Path $dataDir "ifrs9.sql"))) {
    Write-Host "Generating the dataset ..."
    docker run --rm -v "${local}:/w" -w /w python:3.12-slim python scripts/generate_ifrs9.py | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "generate_ifrs9.py failed" }
}

& (Join-Path $here "init-priv.ps1") | Out-Null
$envLine = Select-String -Path (Join-Path $root "priv\.env") -Pattern "^PAGILA_READER_PASSWORD=(.+)$"
$readerPassword = $envLine.Matches[0].Groups[1].Value

$compose = @("compose", "-f", (Join-Path $local "docker-compose.yml"), "--env-file", (Join-Path $root "priv\.env"))
function Invoke-Psql([string]$db, [string]$sql, [switch]$Query) {
    $tmp = New-TemporaryFile
    [IO.File]::WriteAllText($tmp, $sql, (New-Object Text.UTF8Encoding $false))
    try { return Invoke-PsqlFile $db $tmp -Query:$Query } finally { Remove-Item $tmp }
}
function Invoke-PsqlFile([string]$db, [string]$path, [switch]$Query) {
    docker @compose cp $path sample-db:/tmp/load.sql | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "could not copy $path into sample-db" }
    [string[]]$flags = if ($Query) { "-tA" } else { "-q" }
    $out = docker @compose exec -T sample-db psql -v ON_ERROR_STOP=1 @flags -U sample -d $db -f /tmp/load.sql
    if ($LASTEXITCODE -ne 0) { throw "psql failed on database $db" }
    if ($Query) { return ($out | Out-String).Trim() }
}

& $coa up -d --wait sample-db | Out-Null

$exists = Invoke-Psql "sample" "SELECT 1 FROM pg_database WHERE datname='ifrs9'" -Query
if ($exists -eq "1" -and $Reset) {
    Invoke-Psql "sample" "DROP DATABASE ifrs9 WITH (FORCE);"
    $exists = ""
}
if ($exists -ne "1") {
    Invoke-Psql "sample" "CREATE DATABASE ifrs9;"
    Write-Host "Loading ifrs9.sql ..."
    Invoke-PsqlFile "ifrs9" (Join-Path $dataDir "ifrs9.sql")
} else {
    Write-Host "Database ifrs9 already exists (use -Reset to reload)."
}

$pw = $readerPassword.Replace("'", "''")
Invoke-Psql "ifrs9" @"
DO `$`$BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='coa_reader') THEN CREATE ROLE coa_reader LOGIN; END IF;
END`$`$;
ALTER ROLE coa_reader WITH LOGIN PASSWORD '$pw';
GRANT CONNECT ON DATABASE ifrs9 TO coa_reader;
GRANT USAGE ON SCHEMA public TO coa_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO coa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO coa_reader;
-- REFERENCES so information_schema shows the keys to COA (see load-pagila.ps1).
GRANT REFERENCES ON ALL TABLES IN SCHEMA public TO coa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT REFERENCES ON TABLES TO coa_reader;
"@

$count = Invoke-Psql "ifrs9" "SELECT count(*) FROM exposure_snapshot" -Query
Write-Host "ifrs9 ready: $count exposure snapshots; login coa_reader (read-only), host sample-db:5432 inside the stack."
