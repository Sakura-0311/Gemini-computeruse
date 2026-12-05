param([Parameter(Mandatory = $true)][ValidateSet('version', 'utc_time')][string] $Operation)

$ErrorActionPreference = 'Stop'
$buffer = [char[]]::new(81)
$count = [Console]::In.ReadBlock($buffer, 0, $buffer.Length)
if ($count -eq $buffer.Length) { exit 3 }
$source = [string]::new($buffer, 0, $count)

$prefix = @('ScriptBlockAst', 'NamedBlockAst', 'PipelineAst', 'CommandExpressionAst',
    'InvokeMemberExpressionAst', 'MemberExpressionAst')
switch ($Operation) {
    'version' {
        $expected = '$PSVersionTable.PSVersion.ToString()'
        $shape = $prefix + @('VariableExpressionAst', 'StringConstantExpressionAst', 'StringConstantExpressionAst')
    }
    'utc_time' {
        $expected = '[DateTime]::UtcNow.ToString(''o'')'
        $shape = $prefix + @('TypeExpressionAst', 'StringConstantExpressionAst',
            'StringConstantExpressionAst', 'StringConstantExpressionAst')
    }
}

$tokens = $null
$parseErrors = $null
$tree = [System.Management.Automation.Language.Parser]::ParseInput($source, [ref] $tokens, [ref] $parseErrors)
if ($parseErrors.Count -ne 0 -or -not [string]::Equals($source, $expected, [StringComparison]::Ordinal)) { exit 3 }
$nodes = $tree.FindAll({ param($node) $true }, $true)
if ($nodes.Count -ne $shape.Count) { exit 3 }
for ($index = 0; $index -lt $nodes.Count; $index++) {
    if ($nodes[$index].GetType().Name -cne $shape[$index]) { exit 3 }
}

[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
& ($tree.GetScriptBlock())
