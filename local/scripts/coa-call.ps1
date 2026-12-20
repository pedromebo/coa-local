# Calls the local COA API as COA_ADMIN_EMAIL: .\local\scripts\coa-call.ps1 GET /namespaces
#   .\local\scripts\coa-call.ps1 POST /namespaces/<id>/induce '{"datasource_ids": ["..."]}'
param(
    [Parameter(Position = 0)][string]$Method = "GET",
    [Parameter(Position = 1)][string]$Path = "/namespaces",
    [Parameter(Position = 2)][string]$Body = ""
)
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$envFile = Join-Path $repo "priv\.env"
# PowerShell 5.1 drops the inner quotes of a JSON argument to a native program: send it encoded.
$bodyB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Body))
docker run --rm --network coa-local_default --env-file $envFile -e COA_BODY_B64=$bodyB64 `
    -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1 `
    -e AWS_ENDPOINT_URL=http://floci:4566 `
    -v coa-local_coa-runtime:/runtime:ro -v "$PSScriptRoot`:/scripts:ro" `
    --entrypoint python coa-local-coa-api /scripts/coa_call.py $Method $Path
