param([string]$OutputPath = (Join-Path $PSScriptRoot '../Gemini MCP.exe'))
$ErrorActionPreference = 'Stop'
$framework = Join-Path $env:SystemRoot 'Microsoft.NET/Framework64/v4.0.30319'
$csc = Join-Path $framework 'csc.exe'
$wpf = Join-Path $framework 'WPF'
$assemblyPaths = @(
    (Join-Path $wpf 'WindowsBase.dll'),
    (Join-Path $wpf 'PresentationCore.dll'),
    (Join-Path $wpf 'PresentationFramework.dll'),
    (Join-Path $framework 'System.Xaml.dll'),
    (Join-Path $framework 'System.Security.dll'),
    (Join-Path $framework 'System.Web.Extensions.dll')
)
$icon = Join-Path $PSScriptRoot 'App.ico'
$view = Join-Path $PSScriptRoot 'View.xaml'
$manifest = Join-Path $PSScriptRoot 'application.manifest'
$output = [IO.Path]::GetFullPath($OutputPath)
$sources = Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.cs' -File | ForEach-Object FullName
$references = foreach ($assembly in $assemblyPaths) { "/reference:$assembly" }
$options = @(
    '/nologo', '/target:winexe', '/platform:x64', '/optimize+', '/langversion:5', '/codepage:65001', '/utf8output',
    "/out:$output", "/win32manifest:$manifest", "/win32icon:$icon",
    "/resource:$view,GeminiMcpDesktop.View.xaml", "/resource:$icon,GeminiMcpDesktop.App.ico"
)
& $csc @options @references @sources
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Get-Item -LiteralPath $output
