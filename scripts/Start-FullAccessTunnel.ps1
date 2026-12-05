$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$stateDirectory = Join-Path $projectRoot '.state/ssh-v2'
$settingsPath = Join-Path $stateDirectory 'gateway.json'
$identityPath = Join-Path $stateDirectory 'id_ed25519'
$knownHostsPath = Join-Path $stateDirectory 'known_hosts'
$localPort = 19451
$remotePort = 19451
$publicPath = '/full-access/mcp'
$sshProcess = $null
$processStarted = $false
$handlerInstalled = $false
$failureMessage = $null
$logPath = Join-Path $env:TEMP ("Gemini-FullAccessTunnel-{0}.log" -f [guid]::NewGuid().ToString('N'))

$listener = Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $localPort -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($null -eq $listener) {
    Write-Host '请先在控制台切换到完全访问并启动独立实例。' -ForegroundColor Yellow
    exit 1
}

foreach ($path in @($settingsPath, $identityPath, $knownHostsPath)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "V2 SSH configuration is incomplete: $path"
    }
}

$settings = Get-Content -LiteralPath $settingsPath -Raw | ConvertFrom-Json
if ($settings.account -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$' -or $settings.port -ne 22 -or
    $settings.origin -notmatch '^https://[a-z0-9.-]+$' -or
    [string]::IsNullOrWhiteSpace($settings.host)) {
    throw 'The V2 SSH gateway settings do not match the expected dedicated endpoint.'
}
$publicEndpoint = $settings.origin.TrimEnd('/') + $publicPath

function Get-UnauthenticatedPublicProbe {
    $request = [System.Net.HttpWebRequest]::Create($publicEndpoint)
    $request.Method = 'GET'
    $request.Timeout = 3000
    $request.ReadWriteTimeout = 3000
    $request.KeepAlive = $false
    $request.AllowAutoRedirect = $false
    $request.Proxy = $null
    $response = $null
    try {
        $response = $request.GetResponse()
    }
    catch [System.Net.WebException] {
        $response = $_.Exception.Response
    }
    if ($null -eq $response) {
        return $null
    }
    try {
        return [pscustomobject]@{
            StatusCode = [int]$response.StatusCode
            Challenge = $response.Headers['WWW-Authenticate']
        }
    }
    finally {
        $response.Close()
    }
}

$sshPath = Join-Path $env:SystemRoot 'System32/OpenSSH/ssh.exe'
if (-not (Test-Path -LiteralPath $sshPath -PathType Leaf)) {
    throw "OpenSSH client was not found: $sshPath"
}

$hostField = if ($settings.port -eq 22) { $settings.host } else { "[$($settings.host)]:$($settings.port)" }
$pins = @(Get-Content -LiteralPath $knownHostsPath | Where-Object { $_.Trim() -and -not $_.TrimStart().StartsWith('#') })
if ($pins.Count -ne 1 -or $pins[0] -notmatch ('^' + [regex]::Escape($hostField) + '\s+ssh-ed25519\s+')) {
    throw 'The V2 known_hosts file must contain the single pinned ED25519 host key.'
}
$pinFields = $pins[0] -split '\s+'
$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $fingerprintBytes = $sha.ComputeHash([Convert]::FromBase64String($pinFields[2]))
}
finally {
    $sha.Dispose()
}
$observedFingerprint = 'SHA256:' + [Convert]::ToBase64String($fingerprintBytes).TrimEnd('=' )
if ($observedFingerprint -ne $settings.fingerprint) {
    throw 'The SSH host key does not match the fingerprint in gateway.json.'
}

$arguments = @(
    '-F', 'NUL', '-p', [string]$settings.port, '-i', $identityPath,
    '-v', '-E', $logPath, '-N', '-T',
    '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
    '-o', 'PreferredAuthentications=publickey', '-o', 'ForwardAgent=no',
    '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=3',
    '-o', 'ConnectTimeout=8', '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
    '-o', 'CheckHostIP=no', '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'GlobalKnownHostsFile=NUL',
    '-o', "UserKnownHostsFile=$knownHostsPath",
    '-R', "127.0.0.1:${remotePort}:127.0.0.1:${localPort}",
    "$($settings.account)@$($settings.host)"
)

$startInfo = [System.Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = $sshPath
$startInfo.Arguments = $arguments -join ' '
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $false
$sshProcess = [System.Diagnostics.Process]::new()
$sshProcess.StartInfo = $startInfo

if (-not ('FullAccessTunnelConsoleControl' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class FullAccessTunnelConsoleControl
{
    private delegate bool HandlerRoutine(uint controlType);
    private static readonly HandlerRoutine Handler = HandleControlEvent;
    public static volatile bool StopRequested;

    public static bool Install()
    {
        StopRequested = false;
        return SetConsoleCtrlHandler(Handler, true);
    }

    public static void Uninstall()
    {
        SetConsoleCtrlHandler(Handler, false);
    }

    private static bool HandleControlEvent(uint controlType)
    {
        if (controlType == 0 || controlType == 1 || controlType == 2 || controlType == 5 || controlType == 6)
        {
            StopRequested = true;
            return true;
        }
        return false;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetConsoleCtrlHandler(HandlerRoutine handler, bool add);
}
'@
}

try {
    if (-not [FullAccessTunnelConsoleControl]::Install()) {
        throw 'Could not install the tunnel console exit handler.'
    }
    $handlerInstalled = $true
    if (-not $sshProcess.Start()) {
        throw 'Could not start the SSH tunnel process.'
    }
    $processStarted = $true

    Write-Host '正在建立完全访问独立隧道…'
    $connected = $false
    $connectDeadline = [DateTime]::UtcNow.AddSeconds(30)
    while (-not $sshProcess.HasExited -and -not [FullAccessTunnelConsoleControl]::StopRequested) {
        try {
            $probe = Get-UnauthenticatedPublicProbe
        }
        catch {
            $probe = $null
        }
        if ($probe -and $probe.StatusCode -eq 401 -and $probe.Challenge -eq 'Bearer') {
            $connected = $true
            break
        }
        if ($probe -and $probe.StatusCode -ne 502) {
            throw "The public HTTPS route returned unexpected HTTP $($probe.StatusCode)."
        }
        if ([DateTime]::UtcNow -ge $connectDeadline) {
            throw 'Timed out waiting for the public HTTPS route to return 401 with a Bearer challenge.'
        }
        Start-Sleep -Milliseconds 500
        $sshProcess.Refresh()
    }

    if (-not $connected -and $sshProcess.HasExited -and -not [FullAccessTunnelConsoleControl]::StopRequested) {
        throw "SSH tunnel exited with code $($sshProcess.ExitCode). Check the SSH configuration and forwarding permission."
    }

    if ($connected) {
        Write-Host ''
        Write-Host "云端 Gemini MCP 地址：$publicEndpoint" -ForegroundColor Cyan
        Write-Host '请从完全访问弹窗复制本次的一次性 Bearer 凭据。' -ForegroundColor Yellow
        Write-Host '使用完毕后直接按 Ctrl+C 关闭此窗口，公网入口将立即失效。' -ForegroundColor Yellow
        Write-Host ''

        while (-not $sshProcess.HasExited -and -not [FullAccessTunnelConsoleControl]::StopRequested) {
            Start-Sleep -Milliseconds 250
            $sshProcess.Refresh()
        }
        if ($sshProcess.HasExited -and -not [FullAccessTunnelConsoleControl]::StopRequested) {
            throw "SSH tunnel exited with code $($sshProcess.ExitCode)."
        }
    }
}
catch {
    $failureMessage = $_.Exception.Message
}
finally {
    if ($sshProcess -and $processStarted) {
        $sshProcess.Refresh()
        if (-not $sshProcess.HasExited) {
            $sshProcess.Kill()
            $sshProcess.WaitForExit()
        }
        $sshProcess.Dispose()
    }
    if ($handlerInstalled) {
        [FullAccessTunnelConsoleControl]::Uninstall()
    }
}

if ($failureMessage) {
    [Console]::Error.WriteLine("Full Access SSH tunnel failed: $failureMessage")
    if (Test-Path -LiteralPath $logPath -PathType Leaf) {
        Get-Content -LiteralPath $logPath -Tail 8 | ForEach-Object { Write-Host $_ }
    }
    Remove-Item -LiteralPath $logPath -Force -ErrorAction SilentlyContinue
    exit 1
}

Remove-Item -LiteralPath $logPath -Force -ErrorAction SilentlyContinue
if ([FullAccessTunnelConsoleControl]::StopRequested) {
    Write-Host '完全访问隧道已关闭。' -ForegroundColor Green
}
