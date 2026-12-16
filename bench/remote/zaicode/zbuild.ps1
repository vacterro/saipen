# Builds one ZAICODE commit on the test machine from its `git archive` zip
# (zaicode_build.sh sends it) into a tree of its own, <Root>\zcode-<sha9>:
# pnpm install from the lockfile without scripts, the CLI bundle with every
# package it depends on, then the bootstrap typecheck. Nothing of ours is laid
# over it: what builds here is the commit as committed.
# The result is <Root>\zcode-<sha9>.build.json, written first as failed and
# rewritten as ok only when the zip is the one sent (sha256), every step exited
# 0 and the bundle was written by this build. Exit 0 only then, and the last
# line is `result: ok`. A tree, record or log left by an earlier attempt is
# removed first; if it cannot be, the build fails.
[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{40}$')][string]$Commit,
  [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{64}$')][string]$ZipSha256,
  [string]$Root = 'C:\saipen-test\zaicode',
  [string]$ZNode = 'C:\saipen-test\node\node-v24.14.0-win-x64'
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PATH = "$ZNode;" + [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
$short = $Commit.Substring(0, 9)
$zip = Join-Path $Root "zcode-$short.zip"
$d = Join-Path $Root "zcode-$short"
$record = "$d.build.json"
$t0 = Get-Date
$r = [ordered]@{ commit = $Commit; zip_sha256 = $ZipSha256; started = $t0.ToUniversalTime().ToString('o'); steps = [ordered]@{}; bundle = $null; bundle_sha256 = $null; result = 'failed'; failure = $null }
function Save-Record { [IO.File]::WriteAllText($record, ($r | ConvertTo-Json -Depth 5)) }
function Stop-Build([string]$why) { $r.failure = $why; Save-Record; "failure: $why"; 'result: failed'; exit 1 }
try {
  foreach ($old in @($record, $d) + @(Get-ChildItem -Path "$d.*.log" -ErrorAction SilentlyContinue | ForEach-Object FullName)) {
    if (Test-Path -LiteralPath $old -PathType Container) { cmd /c "rmdir /s /q ""$old"" 2>nul" }  # never follows pnpm's junctions
    elseif (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }
    if (Test-Path -LiteralPath $old) { 'failure: an earlier attempt could not be removed: ' + $old; 'result: failed'; exit 1 }
  }
  Save-Record
  if (-not (Test-Path -LiteralPath $zip)) { Stop-Build "no archive at $zip" }
  $h = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($h -ne $ZipSha256) { Stop-Build "the archive is not the one sent (sha256 $h)" }
  try { Expand-Archive -Path $zip -DestinationPath $d } catch { Stop-Build "expand: $($_.Exception.Message)" }
  "expand: $([int]((Get-Date) - $t0).TotalSeconds) s"
  function Invoke-Step([string]$name, [string]$dir, [string]$cmd) {
    $s0 = Get-Date
    Push-Location -LiteralPath $dir
    $o = @(cmd /c "$cmd 2>&1" | ForEach-Object { [string]$_ })
    $rc = $LASTEXITCODE
    Pop-Location
    [IO.File]::WriteAllLines("$d.$name.log", [string[]]$o)  # @() when the step printed nothing
    $r.steps[$name] = $rc
    "$name exit $rc in $([int]((Get-Date) - $s0).TotalSeconds) s"
    $o | Where-Object { $_ -match 'error TS|ERR_|ERROR|failed|No matching export|is not exported' } | Select-Object -First 8
    if ($rc -ne 0) { Stop-Build "$name exit $rc (log $d.$name.log)" }
  }
  Invoke-Step 'install' $d 'pnpm install --frozen-lockfile --ignore-scripts'
  Invoke-Step 'build' $d 'pnpm --filter "@zcode/cli..." run build'
  Invoke-Step 'typecheck' (Join-Path $d 'apps\zcode-cli\packages\bootstrap') 'node ..\..\..\..\node_modules\typescript\bin\tsc --noEmit -p .'
  $cjs = Join-Path $d 'apps\zcode-cli\packages\cli\dist\zcode.cjs'
  if (-not (Test-Path -LiteralPath $cjs)) { Stop-Build 'every step exited 0 but there is no bundle' }
  if ((Get-Item -LiteralPath $cjs).LastWriteTime -lt $t0) { Stop-Build 'the bundle is older than this build' }
  $r.bundle = $cjs
  $r.bundle_sha256 = (Get-FileHash -LiteralPath $cjs -Algorithm SHA256).Hash.ToLowerInvariant()
  $r.result = 'ok'
  Save-Record
  "bundle: $cjs"
  "bundle sha256: $($r.bundle_sha256)"
  'result: ok'
  exit 0
} catch {
  Stop-Build "unexpected: $($_.Exception.Message)"
}
