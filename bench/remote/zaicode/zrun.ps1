# Runs one headless ZAICODE session (`zcode --prompt ... --output-format
# stream-json`) in a project, with the sandbox home of zsetup.ps1. The event
# stream goes to -ZOut as UTF-8 (cmd redirection: Windows PowerShell 5.1 would
# re-encode it), stderr to -ZOut.err. Arguments after the named ones go to zcode.
[CmdletBinding(PositionalBinding = $false)]
param(
  [string]$ZProj,
  [string]$ZOut,
  [string]$ZPromptFile = '',
  [string]$ZCjs = 'C:\saipen-test\zaicode\zcode\apps\zcode-cli\packages\cli\dist\zcode.cjs',
  [string]$ZRoot = 'C:\saipen-test\zlive',
  [string]$ZNode = 'C:\saipen-test\node\node-v24.14.0-win-x64',
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest
)
$ErrorActionPreference = 'Continue'
$env:PATH = "$ZNode;" + [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
$env:USERPROFILE = Join-Path $ZRoot 'home'
$env:HOME = $env:USERPROFILE
$env:ZCODE_PERSONAL_PROVIDER_CONFIG_FILE = Join-Path $ZRoot 'provider_config.json'
Remove-Item Env:CLAUDE_CODE_SESSION_ID -ErrorAction SilentlyContinue
Set-Location -LiteralPath $ZProj
$a = @()
if ($ZPromptFile) { $a += @('--prompt', ([IO.File]::ReadAllText($ZPromptFile).Trim())) }
$a += $Rest
$t0 = Get-Date
$p = Start-Process -FilePath (Join-Path $ZNode 'node.exe') -ArgumentList (@($ZCjs) + $a | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } }) `
  -RedirectStandardOutput $ZOut -RedirectStandardError "$ZOut.err" -NoNewWindow -Wait -PassThru
"exit $($p.ExitCode) in $([int]((Get-Date) - $t0).TotalSeconds) s"
