# Loads the Pagila sample database (https://github.com/devrimgunduz/pagila, PostgreSQL license)
# into the sample-db container as database "pagila", plus a read-only login "coa_reader" that
# COA's JDBC connector uses. Idempotent: an existing pagila database is left as it is unless
# -Reset is given.
#   .\local\scripts\load-pagila.ps1 [-Reset]
param([switch]$Reset)
$ErrorActionPreference = "Stop"

$here = $PSScriptRoot
$local = Split-Path -Parent $here
$root = Split-Path -Parent $local
$dataDir = Join-Path $local "data\pagila"          # git-ignored
$coa = Join-Path $local "coa.ps1"

# Pinned upstream commit and the SHA-256 of each file at that commit.
$commit = "6ea53f812254c91a602f61c0ef62beca3fa676b1"
$files = [ordered]@{
    "pagila-schema.sql" = "071ee940a73c8f4fad2997185788065291607e2c55559e3747959e8275391536"
    "pagila-data.sql"   = "a88efa94c7ae8bc9cf55def4efc9f164d064d5b9cd93f11719ba3b5ace1602f7"
}

New-Item -ItemType Directory -Force $dataDir | Out-Null
foreach ($name in $files.Keys) {
    $target = Join-Path $dataDir $name
    if (-not (Test-Path $target)) {
        $url = "https://raw.githubusercontent.com/devrimgunduz/pagila/$commit/$name"
        Write-Host "Downloading $name ..."
        Invoke-WebRequest -Uri $url -OutFile $target -UseBasicParsing
    }
    $hash = (Get-FileHash -Algorithm SHA256 $target).Hash.ToLower()
    if ($hash -ne $files[$name]) {
        Remove-Item $target
        throw "$name has SHA-256 $hash, expected $($files[$name]); file removed"
    }
}

# Reader password from priv/.env (init-priv.ps1 generates it).
& (Join-Path $here "init-priv.ps1") | Out-Null
$envLine = Select-String -Path (Join-Path $root "priv\.env") -Pattern "^PAGILA_READER_PASSWORD=(.+)$"
$readerPassword = $envLine.Matches[0].Groups[1].Value

$compose = @("compose", "-f", (Join-Path $local "docker-compose.yml"), "--env-file", (Join-Path $root "priv\.env"))
# SQL goes in as a file copied into the container: piping text to a native command from
# Windows PowerShell 5.1 re-encodes it, and the wrapper script would not forward stdin.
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

$exists = Invoke-Psql "sample" "SELECT 1 FROM pg_database WHERE datname='pagila'" -Query
if ($exists -eq "1" -and $Reset) {
    Invoke-Psql "sample" "DROP DATABASE pagila WITH (FORCE);"
    $exists = ""
}
if ($exists -ne "1") {
    # The dump assigns ownership to "postgres", which this image does not create.
    Invoke-Psql "sample" "DO `$`$BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='postgres') THEN CREATE ROLE postgres NOLOGIN; END IF; END`$`$; CREATE DATABASE pagila;"
    Write-Host "Loading schema ..."
    Invoke-PsqlFile "pagila" (Join-Path $dataDir "pagila-schema.sql")
    Write-Host "Loading data (about a minute) ..."
    Invoke-PsqlFile "pagila" (Join-Path $dataDir "pagila-data.sql")
} else {
    Write-Host "Database pagila already exists (use -Reset to reload)."
}

# Read-only login, re-applied every run so a changed password in priv/.env takes effect.
$pw = $readerPassword.Replace("'", "''")
Invoke-Psql "pagila" @"
DO `$`$BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='coa_reader') THEN CREATE ROLE coa_reader LOGIN; END IF;
END`$`$;
ALTER ROLE coa_reader WITH LOGIN PASSWORD '$pw';
GRANT CONNECT ON DATABASE pagila TO coa_reader;
GRANT USAGE ON SCHEMA public TO coa_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO coa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO coa_reader;
-- information_schema only shows key constraints to a role with a privilege other than SELECT,
-- so COA would see no primary/foreign keys. REFERENCES adds no write access (the role cannot
-- create tables anywhere to point a foreign key from).
GRANT REFERENCES ON ALL TABLES IN SCHEMA public TO coa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT REFERENCES ON TABLES TO coa_reader;
"@

$count = Invoke-Psql "pagila" "SELECT count(*) FROM rental" -Query
Write-Host "pagila ready: $count rentals; login coa_reader (read-only), host sample-db:5432 inside the stack, localhost:5433 from Windows."
