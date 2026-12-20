# Wrapper for docker compose with the private env file: .\local\coa.ps1 up -d / ps / logs -f bedrock-gateway / down
$here = $PSScriptRoot
$envFile = Join-Path (Split-Path -Parent $here) "priv\.env"
& (Join-Path $here "scripts\init-priv.ps1") | Out-Null  # creates priv/.env or appends missing keys
# COA_PROFILE=cloud (environment or priv/.env): Claude instead of local models, no GPU (docker-compose.cloud.yml)
$coaProfile = $env:COA_PROFILE
if (-not $coaProfile -and (Test-Path $envFile)) {
    $m = Select-String -Path $envFile -Pattern '^\s*COA_PROFILE\s*=\s*(\S+)' | Select-Object -First 1
    if ($m) { $coaProfile = $m.Matches[0].Groups[1].Value }
}
$files = @("-f", (Join-Path $here "docker-compose.yml"))
if ($coaProfile -eq "cloud") { $files += @("-f", (Join-Path $here "docker-compose.cloud.yml")) }
docker compose @files --env-file $envFile @args
