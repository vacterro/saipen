# Runs zgui.cjs in the interactive desktop session of the signed-in test user,
# so the packaged ZAICODE opens a real window on the console, not in the ssh
# service session: a one-shot scheduled task (LogonType Interactive), started
# now, waited for (done marker), then removed. Prints zgui's summary line.
[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true)][string]$Exe,
  [Parameter(Mandatory = $true)][string]$Proj,
  [Parameter(Mandatory = $true)][string]$Out,
  [Parameter(Mandatory = $true)][string]$Cli,
  [Parameter(Mandatory = $true)][string]$Saipen,
  [string]$Sessions = 'cc,cc',
  [int]$Minutes = 40,
  [string]$Label = 'g',
  [string]$ZNode = 'C:\saipen-test\node\node-v24.14.0-win-x64\node.exe',
  [switch]$PwDebug
)
$ErrorActionPreference = 'Stop'
$name = "saipen-zgui-$Label"
# nothing from an earlier run may be judged as this one's
if (Test-Path -LiteralPath $Out) { cmd /c rmdir /s /q "$Out" }
if (Test-Path -LiteralPath $Out) { '{"error": "cannot clear the output folder of an earlier run"}'; exit 1 }
New-Item -ItemType Directory -Force $Out | Out-Null
$done = Join-Path $Out 'zgui.done'
$cmd = Join-Path $Out 'zgui.cmd'
$line = '"{0}" "{1}" --exe "{2}" --proj "{3}" --out "{4}" --cli "{5}" --saipen "{11}" --sessions {6} --minutes {7} --label {8}{10} > "{9}" 2>&1' -f $ZNode, (Join-Path $PSScriptRoot 'zgui.cjs'), $Exe, $Proj, $Out, $Cli, $Sessions, $Minutes, $Label, (Join-Path $Out 'zgui.log'), $(if ($PwDebug) { ' --debug' } else { '' }), $Saipen
[IO.File]::WriteAllText($cmd, "@echo off`r`n$line`r`necho %ERRORLEVEL% > `"$done`"`r`n")
Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action (New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$cmd`"") -Principal $principal | Out-Null
Start-ScheduledTask -TaskName $name
$deadline = (Get-Date).AddMinutes($Minutes * 2 + 10)
while (-not (Test-Path -LiteralPath $done) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 15 }
Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
if (-not (Test-Path -LiteralPath $done)) { '{"error": "zgui did not finish in time"}'; exit 1 }
Get-Content -LiteralPath (Join-Path $Out 'zgui.log') -Encoding UTF8 | Where-Object { $_ -match '^\{' } | Select-Object -Last 1
