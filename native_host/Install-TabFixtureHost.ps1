param([Parameter(Mandatory)][string]$Directory, [ValidateSet('chrome','edge','both')][string]$Browser='chrome')
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $Directory).Path
$manifest = Join-Path $root 'host.json'
$descriptor = Join-Path $root 'instance.json'
if (-not (Test-Path -LiteralPath $descriptor -PathType Leaf)) { throw 'Start the private fixture first.' }
$name = 'com.gemini_mcp.tab_fixture'
$keyNames = @()
if ($Browser -in 'chrome','both') { $keyNames += "Software\Google\Chrome\NativeMessagingHosts\$name" }
if ($Browser -in 'edge','both') { $keyNames += "Software\Microsoft\Edge\NativeMessagingHosts\$name" }
foreach ($view in ('Registry32', 'Registry64')) {
    $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser', $view)
    try {
        foreach ($keyName in $keyNames) {
            $key = $base.OpenSubKey($keyName)
            if ($null -ne $key) {
                try { if ($key.GetValue('') -ne $manifest) { throw "Conflicting Native Messaging registration in $view for $keyName." } }
                finally { $key.Dispose() }
            }
        }
    } finally { $base.Dispose() }
}
$exe = Join-Path $root 'TabFixtureHost.exe'
$framework = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319'
$compiler = Join-Path $framework 'csc.exe'
$reference = Join-Path $framework 'System.Web.Extensions.dll'
& $compiler /nologo /target:exe /platform:x64 "/out:$exe" "/reference:$reference" (Join-Path $PSScriptRoot 'TabFixtureHost.cs')
if ($LASTEXITCODE -ne 0) { throw 'Native Host compilation failed.' }
$extension = Get-Content -LiteralPath (Join-Path $PSScriptRoot '..\extension\manifest.json') -Raw | ConvertFrom-Json
$sha = [Security.Cryptography.SHA256]::Create()
try { $bytes = $sha.ComputeHash([Convert]::FromBase64String($extension.key)) }
finally { $sha.Dispose() }
$extensionId = -join ($bytes[0..15] | ForEach-Object {[char](97 + ($_ -shr 4)); [char](97 + ($_ -band 15))})
if ($extensionId -cne 'mlpbfolfbhdcgikodafakfpgbcghgmgf') { throw 'Unexpected companion extension ID.' }
$json = @{
    name = $name
    description = 'Gemini MCP Chromium companion'
    path = $exe
    type = 'stdio'
    allowed_origins = @("chrome-extension://$extensionId/")
} | ConvertTo-Json
[IO.File]::WriteAllText($manifest, $json, [Text.UTF8Encoding]::new($false))
$base = [Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser', 'Registry32')
try {
    foreach ($keyName in $keyNames) {
        $key = $base.CreateSubKey($keyName)
        try { $key.SetValue('', $manifest, [Microsoft.Win32.RegistryValueKind]::String) }
        finally { $key.Dispose() }
    }
} finally { $base.Dispose() }
