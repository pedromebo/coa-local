# Runs a script from local/scripts inside the coa-api image, on the stack's network, with the
# private env file, the AWS emulator settings and the usual mounts (same as coa-py.sh):
#   /scripts  local/scripts (read-only)      /runtime  stack runtime volume (read-only)
#   /certs    stack CA (read-only)           /fibo     local/data/fibo
#   /data     local/data/<NAME>, with -Data NAME
# Options (before the script name): -Data NAME, -Detach NAME (background container), -Port N,
# -Env K=V (repeatable). Everything after the script name goes to the script.
#   .\local\scripts\coa-py.ps1 register_pagila.py
#   .\local\scripts\coa-py.ps1 -Data ifrs9 eval_ifrs9.py --label claude
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

$mode = @("--rm")
$extra = @()
$i = 0
while ($i -lt $args.Count -and "$($args[$i])".StartsWith("-") -and "$($args[$i])" -match '^-(Data|Detach|Port|Env)$') {
    $name = $Matches[1]; $value = "$($args[$i + 1])"; $i += 2
    switch ($name) {
        "Data" {
            $dir = Join-Path $root "local\data\$value"
            New-Item -ItemType Directory -Force $dir | Out-Null
            $extra += @("-v", "${dir}:/data")
        }
        "Detach" { $mode = @("-d", "--name", $value, "--no-healthcheck") }
        "Port" { $extra += @("-p", "127.0.0.1:${value}:${value}") }
        "Env" { $extra += @("-e", $value) }
    }
}
if ($i -ge $args.Count) { Get-Content $PSCommandPath -TotalCount 9 | ForEach-Object { $_ -replace '^# ?', '' }; exit 2 }
$script = $args[$i]
$rest = @()
if ($i + 1 -lt $args.Count) { $rest = $args[($i + 1)..($args.Count - 1)] }

$fibo = Join-Path $root "local\data\fibo"
New-Item -ItemType Directory -Force $fibo | Out-Null
docker run @mode @extra --network coa-local_default --add-host host.docker.internal:host-gateway `
    --env-file (Join-Path $root "priv\.env") `
    -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1 `
    -e AWS_ENDPOINT_URL=http://floci:4566 `
    -v coa-local_coa-runtime:/runtime:ro -v coa-local_coa-certs:/certs:ro `
    -v "${PSScriptRoot}:/scripts:ro" -v "${fibo}:/fibo" `
    --entrypoint python coa-local-coa-api -u "/scripts/$script" @rest
exit $LASTEXITCODE
