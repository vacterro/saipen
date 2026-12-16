# Builds one ZAICODE commit on the test machine from its `git archive` zip
# (zaicode_build.sh sends it) into a tree of its own, <Root>\zcode-<Commit>:
# pnpm install from the lockfile without scripts, the CLI bundle with every
# package it depends on, then the bootstrap typecheck. Nothing of ours is laid
# over it: what builds here is the commit as committed.
[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true)][string]$Commit,
  [string]$Root = 'C:\saipen-test\zaicode',
  [string]$ZNode = 'C:\saipen-test\node\node-v24.14.0-win-x64'
)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$env:PATH = "$ZNode;" + [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
$zip = Join-Path $Root "zcode-$Commit.zip"
$d = Join-Path $Root "zcode-$Commit"
if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force }
$t0 = Get-Date
Expand-Archive -Path $zip -DestinationPath $d -Force
"expand: $([int]((Get-Date) - $t0).TotalSeconds) s"
Set-Location -LiteralPath $d
function Invoke-Step([string]$name, [string]$cmd) {
  $t0 = Get-Date
  $o = cmd /c "$cmd 2>&1"
  $rc = $LASTEXITCODE
  [IO.File]::WriteAllLines((Join-Path $Root "zcode-$Commit.$name.log"), [string[]]$o)
  "$name exit $rc in $([int]((Get-Date) - $t0).TotalSeconds) s"
  $o | Where-Object { $_ -match 'error TS|ERR_|ERROR|failed|No matching export|is not exported' } | Select-Object -First 8
}
Invoke-Step 'install' 'pnpm install --frozen-lockfile --ignore-scripts'
Invoke-Step 'build' 'pnpm --filter "@zcode/cli..." run build'
Set-Location -LiteralPath (Join-Path $d 'apps\zcode-cli\packages\bootstrap')
Invoke-Step 'typecheck' 'node ..\..\..\..\node_modules\typescript\bin\tsc --noEmit -p .'
$cjs = Join-Path $d 'apps\zcode-cli\packages\cli\dist\zcode.cjs'
if (Test-Path -LiteralPath $cjs) { "bundle: $cjs" } else { 'bundle: none' }
