# The SAIPEN side of a live ZAICODE run, as JSON lines: saipen.v1 (what SAIPEN
# recorded), the sha256 of the SAIPEN binary, then zref.py's independent
# judgement of the project (reference cases, the project's tests, mutants).
[CmdletBinding(PositionalBinding = $false)]
param(
  [string]$Proj,
  [string]$Exe = 'C:\saipen-test\zaicode-installer\saipen-pin-91fb79c8.exe'
)
$env:PATH = [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
Set-Location -LiteralPath $Proj
& $Exe json
'{"saipen_sha256": "' + (Get-FileHash -LiteralPath $Exe -Algorithm SHA256).Hash.ToLowerInvariant() + '"}'
python -I (Join-Path $PSScriptRoot 'zref.py') $Proj
