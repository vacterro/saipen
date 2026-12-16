# The SAIPEN side of a live ZAICODE run: saipen.v1 JSON on one line, then the
# project's own checks.
[CmdletBinding(PositionalBinding = $false)]
param(
  [string]$Proj,
  [string]$Exe = 'C:\saipen-test\zaicode-installer\saipen-pin-91fb79c8.exe'
)
$env:PATH = [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
Set-Location -LiteralPath $Proj
& $Exe json
python -m unittest -q 2>&1 | Select-Object -Last 1
"unittest exit $LASTEXITCODE"
