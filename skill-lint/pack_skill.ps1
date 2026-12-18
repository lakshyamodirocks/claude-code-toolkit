# Pack a skill folder into a zip ONLY if skill_lint.py passes (2026-12-05: README was left stale on remix-marketing).
# Usage: pwsh -File pack_skill.ps1 -Skill <skill folder> -Out <zip path> [-KeepNotebooks]
param([Parameter(Mandatory)][string]$Skill, [Parameter(Mandatory)][string]$Out, [switch]$KeepNotebooks)
$ErrorActionPreference = 'Stop'
$lint = & python -I (Join-Path $PSScriptRoot "skill_lint.py") $Skill
$lint
if ($LASTEXITCODE -ne 0) { Write-Error "skill_lint FAILED: fix the docs before packing. Nothing was zipped."; exit 1 }
$name = Split-Path $Skill -Leaf
$tmp = Join-Path $env:TEMP ("pack-" + [guid]::NewGuid())
New-Item -ItemType Directory "$tmp\$name" | Out-Null
Get-ChildItem $Skill -Force | Where-Object { $_.Name -notin '__pycache__', '.git', '.structure' } | ForEach-Object {
    if ($_.Name -eq 'notebooks' -and -not $KeepNotebooks) {   # user data stays home; ship an empty index only
        New-Item -ItemType Directory "$tmp\$name\notebooks" | Out-Null
        Set-Content "$tmp\$name\notebooks\INDEX.md" "# Notebook index (written by the script; do not edit by hand)`n`n(no notebooks yet)" -Encoding utf8
    } else { Copy-Item $_.FullName "$tmp\$name\" -Recurse }
}
Compress-Archive "$tmp\$name" $Out -Force
Remove-Item $tmp -Recurse -Force
"PACKED $Out ($((Get-Item $Out).Length) bytes)"
