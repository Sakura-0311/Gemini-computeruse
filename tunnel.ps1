param([switch]$PlanOnly)
$ErrorActionPreference = 'Stop'
if ($PlanOnly) {
    [pscustomobject]@{
        Forward = '127.0.0.1:18001:127.0.0.1:8001'
        HostKeyVerification = 'Strict ED25519'
        AccountSource = '.state/ssh-v2/gateway.json'
        Connects = $false
    }
    return
}
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Run install.ps1 first.'
}
& $python (Join-Path $PSScriptRoot 'start-public.py') --tunnel-only
exit $LASTEXITCODE
