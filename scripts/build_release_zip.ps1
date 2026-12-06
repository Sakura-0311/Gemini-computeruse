param(
    [string]$Version,
    [string]$ProjectName = 'Gemini-Computer-Use-MCP',
    [string]$OutputDir,
    [string[]]$Locales = @('zh-CN', 'zh-TW', 'en-US', 'ja-JP', 'ko-KR', 'fr-FR', 'de-DE', 'it-IT', 'ru-RU')
)

$ErrorActionPreference = 'Stop'

$SupportedLocales = @('zh-CN', 'zh-TW', 'en-US', 'ja-JP', 'ko-KR', 'fr-FR', 'de-DE', 'it-IT', 'ru-RU')
$ResolvedLocales = New-Object System.Collections.Generic.List[string]
foreach ($item in $Locales) {
    foreach ($part in ($item -split ',')) {
        $trimmed = $part.Trim()
        if (-not $trimmed) { continue }
        $canonical = $SupportedLocales | Where-Object { $_.Equals($trimmed, [System.StringComparison]::OrdinalIgnoreCase) } | Select-Object -First 1
        if (-not $canonical) {
            throw "Unsupported locale '$trimmed'. Supported locales: $($SupportedLocales -join ', ')"
        }
        if (-not ($ResolvedLocales -contains $canonical)) {
            $ResolvedLocales.Add($canonical)
        }
    }
}
if ($ResolvedLocales.Count -eq 0) {
    throw 'At least one locale must be specified via -Locales.'
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PyProjectPath = Join-Path $RepoRoot 'pyproject.toml'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$Utf8Bom = New-Object System.Text.UTF8Encoding($true)

if (-not $Version) {
    if (-not (Test-Path -LiteralPath $PyProjectPath)) {
        throw "pyproject.toml not found at $PyProjectPath"
    }
    $pyProjectText = [System.IO.File]::ReadAllText($PyProjectPath, $Utf8NoBom)
    $match = [regex]::Match($pyProjectText, '(?m)^\s*version\s*=\s*"([^"]+)"')
    if (-not $match.Success) {
        throw 'Could not parse version from pyproject.toml'
    }
    $Version = $match.Groups[1].Value.Trim()
}

$SafeVersion = $Version.TrimStart('v', 'V')
if (-not $OutputDir) {
    $OutputDir = Join-Path $RepoRoot 'dist'
}
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

# Explicit allowlist of runtime directories and root files
$IncludeDirs = @('src', 'desktop', 'extension', 'native_host', 'scripts', 'docs')
$IncludeFiles = @(
    'pyproject.toml',
    'uv.lock',
    'install.ps1',
    'uninstall.ps1',
    'start.cmd',
    'start-public.cmd',
    'start-public.py',
    'tunnel.ps1',
    'policy_loader.py',
    'config.example.toml',
    'server.json',
    'glama.json',
    'smithery.yaml',
    'llms.txt',
    'Gemini MCP.exe'
)

# Strict denylist for secrets, local state, caches, and build artifacts
$ExcludedDirNames = @(
    '.git', '.venv', '.venv-external-attempt', '.state', '.pytest_cache',
    '__pycache__', 'dist', 'work', 'bin', 'obj', 'node_modules'
)
$ExcludedFileNames = @(
    '.env', 'policy.json', 'mcp-endpoint.json', 'oauth-clients.json', 'known_hosts'
)
$ExcludedExtensions = @(
    '.pyc', '.pyo', '.log', '.dpapi', '.key', '.pem', '.sqlite', '.sqlite3', '.db', '.tmp'
)

function Test-ExcludedFile([System.IO.FileInfo]$File) {
    if ($ExcludedFileNames -contains $File.Name) { return $true }
    if ($File.Name -like 'id_ed25519*' -or $File.Name -like 'id_rsa*') { return $true }
    if ($ExcludedExtensions -contains $File.Extension.ToLowerInvariant()) { return $true }
    return $false
}

function Copy-FilteredTree([string]$SourceDir, [string]$DestDir) {
    New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
    foreach ($entry in Get-ChildItem -LiteralPath $SourceDir -Force) {
        if ($entry.PSIsContainer) {
            if ($ExcludedDirNames -contains $entry.Name) { continue }
            Copy-FilteredTree -SourceDir $entry.FullName -DestDir (Join-Path $DestDir $entry.Name)
        } else {
            if (Test-ExcludedFile $entry) { continue }
            Copy-Item -LiteralPath $entry.FullName -Destination (Join-Path $DestDir $entry.Name) -Force
        }
    }
}

function Convert-MarkdownToQuickStart([string]$MarkdownText) {
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($raw in ($MarkdownText -split "`r?`n")) {
        $line = $raw.TrimEnd()
        if ($line -match '^```') { continue }
        $line = [regex]::Replace($line, '^#{1,6}\s*', '')
        $line = [regex]::Replace($line, '^>\s*', '')
        $line = $line -replace '\*\*([^*]+)\*\*', '$1'
        $lines.Add($line)
    }
    return (($lines.ToArray()) -join "`r`n").Trim() + "`r`n"
}

$StagingRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("gcu-release-" + [System.Guid]::NewGuid().ToString('N'))
$BaseDir = Join-Path $StagingRoot 'base'

try {
    New-Item -ItemType Directory -Force -Path $BaseDir | Out-Null

    foreach ($dirName in $IncludeDirs) {
        $srcDir = Join-Path $RepoRoot $dirName
        if (Test-Path -LiteralPath $srcDir) {
            Copy-FilteredTree -SourceDir $srcDir -DestDir (Join-Path $BaseDir $dirName)
        }
    }

    foreach ($fileName in $IncludeFiles) {
        $srcFile = Join-Path $RepoRoot $fileName
        if (Test-Path -LiteralPath $srcFile) {
            $item = Get-Item -LiteralPath $srcFile -Force
            if (-not (Test-ExcludedFile $item)) {
                Copy-Item -LiteralPath $srcFile -Destination (Join-Path $BaseDir $fileName) -Force
            }
        }
    }

    $BuiltArchives = New-Object System.Collections.Generic.List[string]
    foreach ($locale in $ResolvedLocales) {
        $localeDocPath = Join-Path $RepoRoot (Join-Path 'docs\locales' "README.$locale.md")
        if (-not (Test-Path -LiteralPath $localeDocPath)) {
            throw "Missing localized doc for '$locale' at $localeDocPath"
        }
        $readmeText = [System.IO.File]::ReadAllText($localeDocPath, $Utf8NoBom)
        $readmeText = [regex]::Replace($readmeText, '\(v\d+\.\d+\.\d+(?:[-+][^)]+)?\)', "(v$SafeVersion)")
        $quickStartText = Convert-MarkdownToQuickStart $readmeText

        $packageFolderName = "$ProjectName-v$SafeVersion-win64-$locale"
        $packageDir = Join-Path $StagingRoot $packageFolderName
        New-Item -ItemType Directory -Force -Path $packageDir | Out-Null
        Copy-Item -Path (Join-Path $BaseDir '*') -Destination $packageDir -Recurse -Force

        $packageLocaleJson = "{`n  `"schema_version`": 1,`n  `"locale`": `"$locale`"`n}`n"
        [System.IO.File]::WriteAllText((Join-Path $packageDir 'package-locale.json'), $packageLocaleJson, $Utf8NoBom)
        [System.IO.File]::WriteAllText((Join-Path $packageDir 'README.md'), $readmeText, $Utf8NoBom)
        [System.IO.File]::WriteAllText((Join-Path $packageDir 'QuickStart.txt'), $quickStartText, $Utf8Bom)

        $zipName = "$ProjectName-v$SafeVersion-win64-$locale.zip"
        $zipPath = Join-Path $OutputDir $zipName
        $shaPath = "$zipPath.sha256"
        if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
        if (Test-Path -LiteralPath $shaPath) { Remove-Item -LiteralPath $shaPath -Force }

        Compress-Archive -Path $packageDir -DestinationPath $zipPath -CompressionLevel Optimal -Force

        $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        $shaLine = "$hash  $zipName"
        [System.IO.File]::WriteAllText($shaPath, "$shaLine`n", $Utf8NoBom)
        $BuiltArchives.Add($zipName)
        Write-Output "Built release archive [$locale]: $zipPath ($hash)"

        Remove-Item -LiteralPath $packageDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    # Build unified SHA256SUMS.txt covering all built locale ZIPs + Python packages in OutputDir
    $sumLines = New-Object System.Collections.Generic.List[string]
    $sumTargets = Get-ChildItem -LiteralPath $OutputDir -File | Where-Object {
        ($_.Name -like "$ProjectName-v$SafeVersion-win64-*.zip") -or
        ($_.Extension -eq '.whl') -or
        ($_.Name -like '*.tar.gz')
    } | Sort-Object Name

    foreach ($artifact in $sumTargets) {
        $artifactHash = (Get-FileHash -LiteralPath $artifact.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $sumLines.Add("$artifactHash  $($artifact.Name)")
    }

    $SumsPath = Join-Path $OutputDir 'SHA256SUMS.txt'
    [System.IO.File]::WriteAllText($SumsPath, (($sumLines.ToArray()) -join "`n") + "`n", $Utf8NoBom)
    Write-Output "SHA256SUMS.txt updated ($($sumLines.Count) artifacts): $SumsPath"
} finally {
    if (Test-Path -LiteralPath $StagingRoot) {
        Remove-Item -LiteralPath $StagingRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
