param([switch]$RemoveState)
$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath $PSScriptRoot).ProviderPath
if (Get-NetTCPConnection -State Listen -LocalPort 8001 -ErrorAction SilentlyContinue) {
    throw 'Stop the V2 listener on 8001 before removal.'
}
$relativeTargets = @('.venv', '.state/playwright')
if ($RemoveState) { $relativeTargets = @('.venv', '.state') }
$stateParent = Get-Item -LiteralPath (Join-Path $project '.state') -Force -ErrorAction SilentlyContinue
if ($stateParent -and $stateParent.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
    throw 'The V2 state directory is redirected.'
}
foreach ($relative in $relativeTargets) {
    $expected = [IO.Path]::GetFullPath((Join-Path $project $relative))
    if (-not (Test-Path -LiteralPath $expected)) { continue }
    $item = Get-Item -LiteralPath $expected -Force
    $prefix = $project.TrimEnd('\') + '\'
    if (-not $item.FullName.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -or
        $item.FullName -ne $expected -or $item.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
        (Get-ChildItem -LiteralPath $item.FullName -Force -Recurse -Attributes ReparsePoint | Select-Object -First 1)) {
        throw "Unexpected V2 removal target $relative"
    }
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
}
