# Creates priv/.env (git-ignored) with generated local secrets. Existing keys are never
# changed: on a re-run only the keys the file lacks are appended.
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$priv = Join-Path $root "priv"
$envFile = Join-Path $priv ".env"
New-Item -ItemType Directory -Force $priv | Out-Null

function New-Secret { -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ }) }
# Cognito policy of the upstream pool: 12+ chars with upper, lower, digit and symbol.
function New-UserPassword { "Coa-" + (New-Secret) + "-9a" }

$blocks = [ordered]@{
    "ANTHROPIC_API_KEY"     = "`n# Claude API key (https://console.anthropic.com). Leave empty to serve every model from Ollama.`nANTHROPIC_API_KEY="
    "CLAUDE_CODE_OAUTH_TOKEN" = "`n# Cloud profile (COA_PROFILE=cloud): token of your Claude seat, from ``claude setup-token`` on the host.`nCOA_PROFILE=`nCLAUDE_CODE_OAUTH_TOKEN="
    "FUSEKI_ADMIN_PASSWORD" = "`n# Generated passwords for the local stores`nFUSEKI_ADMIN_PASSWORD=$(New-Secret)"
    "NEO4J_PASSWORD"        = "NEO4J_PASSWORD=$(New-Secret)"
    "SAMPLE_DB_PASSWORD"    = "SAMPLE_DB_PASSWORD=$(New-Secret)"
    "PAGILA_READER_PASSWORD" = "# Read-only login COA uses to scan the Pagila sample database (scripts/load-pagila.ps1)`nPAGILA_READER_PASSWORD=$(New-Secret)"
    "COA_ADMIN_EMAIL"       = "`n# First web user (group Admin -> platform-admin). Used by the bootstrap; change before the first start if you like.`nCOA_ADMIN_EMAIL=admin@coa.local"
    "COA_ADMIN_PASSWORD"    = "COA_ADMIN_PASSWORD=$(New-UserPassword)"
}

$existing = ""
if (Test-Path $envFile) { $existing = [IO.File]::ReadAllText($envFile) }
else { $existing = "# Private settings for the local COA stack. This folder is git-ignored.`n" }

$added = @()
foreach ($key in $blocks.Keys) {
    if ($existing -notmatch "(?m)^$key=") {
        if ($existing.Length -gt 0 -and -not $existing.EndsWith("`n")) { $existing += "`n" }
        $existing += $blocks[$key] + "`n"
        $added += $key
    }
}
if ($added.Count -eq 0) { Write-Host "priv/.env is complete; not touching it."; exit 0 }
[IO.File]::WriteAllText($envFile, $existing, (New-Object Text.UTF8Encoding $false))
Write-Host "priv/.env: added $($added -join ', ')"
