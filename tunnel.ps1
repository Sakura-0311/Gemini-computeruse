param([switch]$PlanOnly)
$ErrorActionPreference = 'Stop'
if ($PlanOnly) {
    $endpoint = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'mcp-endpoint.json') -Raw | ConvertFrom-Json
    $forward = '{0}:{1}:{2}:{3}' -f $endpoint.tunnel_host, $endpoint.tunnel_port, $endpoint.bind_host, $endpoint.bind_port
    [pscustomobject]@{
        Forward = $forward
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
