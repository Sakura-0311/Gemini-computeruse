param([Parameter(Mandatory)][string]$Directory, [ValidateSet('chrome','edge','both')][string]$Browser='chrome')
$ErrorActionPreference = 'Stop'
$manifest = Join-Path ([IO.Path]::GetFullPath($Directory)) 'host.json'
$name = 'com.gemini_mcp.tab_fixture'
$keyNames = @()
if ($Browser -in 'chrome','both') { $keyNames += "Software\Google\Chrome\NativeMessagingHosts\$name" }
if ($Browser -in 'edge','both') { $keyNames += "Software\Microsoft\Edge\NativeMessagingHosts\$name" }
foreach ($view in ('Registry32', 'Registry64')) {
    $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser', $view)
    try {
        foreach ($keyName in $keyNames) {
            $key = $base.OpenSubKey($keyName)
            if ($null -eq $key) { continue }
            try { $owned = $key.GetValue('') -eq $manifest }
            finally { $key.Dispose() }
            if ($owned) { $base.DeleteSubKey($keyName, $false) }
        }
    } finally { $base.Dispose() }
}
