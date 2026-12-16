# Installs a ZAICODE package with its own NSIS installer, silently and for the
# current user, into a folder of its own (removed first), or uninstalls it with
# the uninstaller that install wrote. Prints one JSON line.
[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true)][string]$Dir,
  [string]$Installer,
  [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
# The NSIS installer crashes (0xC0000005) in the ssh service session; like an
# operator's, it runs in the signed-in user's desktop session: a one-shot
# interactive scheduled task, waited for. Returns its exit code.
function Invoke-Interactive([string]$Exe, [string]$Arguments) {
  $name = 'saipen-zinstall'
  $work = Join-Path $env:TEMP "saipen-zinstall-$PID"
  New-Item -ItemType Directory -Force $work | Out-Null
  $done = Join-Path $work 'done'
  $cmd = Join-Path $work 'run.cmd'
  [IO.File]::WriteAllText($cmd, "@echo off`r`n`"$Exe`" $Arguments`r`necho %ERRORLEVEL% > `"$done`"`r`n")
  Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
  $principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $name -Action (New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$cmd`"") -Principal $principal | Out-Null
  Start-ScheduledTask -TaskName $name
  $deadline = (Get-Date).AddMinutes(10)
  while (-not (Test-Path -LiteralPath $done) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 3 }
  Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
  $code = if (Test-Path -LiteralPath $done) { [int]((Get-Content -LiteralPath $done -Raw).Trim()) } else { -1 }
  cmd /c rmdir /s /q "$work"
  return $code
}
function Stop-Installed {
  Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
if ($Uninstall) {
  Stop-Installed
  $u = Get-ChildItem -LiteralPath $Dir -Filter 'Uninstall*.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $u) { '{"uninstall": "no uninstaller"}'; exit 1 }
  $code = Invoke-Interactive $u.FullName '/S /currentuser'
  # the NSIS uninstaller copies itself to TEMP and returns at once; wait for the files to go
  $t = (Get-Date).AddMinutes(3)
  while ((Test-Path -LiteralPath (Join-Path $Dir 'ZAICODE.exe')) -and (Get-Date) -lt $t) { Start-Sleep -Seconds 3 }
  $left = Test-Path -LiteralPath (Join-Path $Dir 'ZAICODE.exe')
  if (-not $left -and (Test-Path -LiteralPath $Dir)) { cmd /c rmdir /s /q "$Dir" }
  @{ uninstall = $code; exe_left = $left } | ConvertTo-Json -Compress
  exit [int]($code -ne 0 -or $left)
}
if (Test-Path -LiteralPath $Dir) { Stop-Installed; cmd /c rmdir /s /q "$Dir" }
if (Test-Path -LiteralPath $Dir) { '{"error": "cannot clear the install folder"}'; exit 1 }
$sha = (Get-FileHash -LiteralPath $Installer -Algorithm SHA256).Hash.ToLower()
# NSIS: /D= must be the last argument and is not quoted
$code = Invoke-Interactive $Installer "/S /currentuser /D=$Dir"
Start-Sleep -Seconds 5
Stop-Installed  # an installer may start the app; the run starts its own
$exe = Join-Path $Dir 'ZAICODE.exe'
$exeSha = if (Test-Path -LiteralPath $exe) { (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLower() } else { $null }
$asar = Join-Path $Dir 'resources\app.asar'
$asarSha = if (Test-Path -LiteralPath $asar) { (Get-FileHash -LiteralPath $asar -Algorithm SHA256).Hash.ToLower() } else { $null }
$un = Get-ChildItem -LiteralPath $Dir -Filter 'Uninstall*.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
@{ installer_sha256 = $sha; exit = $code; dir = $Dir; exe_sha256 = $exeSha; asar_sha256 = $asarSha; uninstaller = [bool]$un } | ConvertTo-Json -Compress
exit [int]($code -ne 0 -or -not $exeSha)
