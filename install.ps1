$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$environment = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '.venv'))
$config = Join-Path $environment 'pyvenv.cfg'
if (Test-Path -LiteralPath $environment) {
    if ((Get-Item -LiteralPath $environment -Force).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
        throw 'The V2 environment directory is redirected.'
    }
    if (Test-Path -LiteralPath $config) {
        $settings = Get-Content -LiteralPath $config -Raw
        $pythonHome = [regex]::Match($settings, '(?im)^home\s*=\s*(.+)$').Groups[1].Value.Trim()
        if (-not $pythonHome -or [IO.Path]::GetPathRoot($pythonHome).TrimEnd('\') -eq $pythonHome.TrimEnd('\')) {
            throw 'The existing V2 environment references an unsafe Python installation.'
        }
    }
}
$oldEnvironment = $env:UV_PROJECT_ENVIRONMENT
$oldBrowserPath = $env:PLAYWRIGHT_BROWSERS_PATH
try {
    $env:UV_PROJECT_ENVIRONMENT = $environment
    uv sync --frozen --managed-python --python 3.13 --extra browser --extra ocr --extra capture --link-mode copy
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $PSScriptRoot '.state/playwright'
    & (Join-Path $environment 'Scripts/python.exe') -m playwright install chromium
    exit $LASTEXITCODE
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $oldEnvironment
    $env:PLAYWRIGHT_BROWSERS_PATH = $oldBrowserPath
}
