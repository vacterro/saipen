$env:PATH = "$env:USERPROFILE\.cargo\bin;" + [Environment]::GetEnvironmentVariable('PATH','Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH','User')
$fails = 0
function Check($what, $ok, $detail) { if (-not $ok) { $script:fails++ }; "{0} {1} {2}" -f ($(if ($ok) { 'PASS' } else { 'FAIL' })), $what, $detail }
function Hook($p, $event, $session, $prompt) {
  $j = @{ session_id = $session; hook_event_name = $event; cwd = $p; prompt = $prompt; stop_hook_active = $false } | ConvertTo-Json -Compress
  ($j | saipen hook claude) -join "`n"
}
$p = Join-Path $env:USERPROFILE 'проекты\мой проект'
if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Recurse -Force }
New-Item -ItemType Directory -Force -Path $p | Out-Null; Set-Location -LiteralPath $p
git init -q; git config user.email t@example.invalid; git config user.name t
$null = saipen init --claude
Check 'init --claude' (Test-Path -LiteralPath '.claude\settings.local.json') ((Get-Content -Raw '.claude\settings.local.json') -replace '\s+', ' ').Substring(0, 120)
$objective = "Сделать отчёт R1 и R2.`nR1: файл отчёт.txt со словом «готово».`nR2: тест проверяет R1."
$null = $objective | saipen goal set - --accept 'тест зелёный'
$null = saipen checkpoint --next 'R2: тест' --done 'R1 сделан'
Set-Content -LiteralPath 'отчёт.txt' 'готово' -Encoding utf8
$null = saipen remember 'Кодировка отчёта' --body 'UTF-8 с BOM, PowerShell 5.1 пишет так'
# CLEAR: a new, empty session sends only cc
$start = Hook $p 'SessionStart' 'clear-1' ''
$cc = Hook $p 'UserPromptSubmit' 'clear-1' 'cc'
Check 'brief after clear' ($start -match 'R1: файл отчёт' -and $start -match 'R2: тест') 'objective verbatim, Unicode intact'
Check 'cc resumes' ($cc -match 'resume the goal' -and $cc -match 'reconcile') 'resume + reconcile'
Check 'memory recall' ((saipen recall 'отчёт' | Out-String) -match 'UTF-8 с BOM') 'Unicode memory found'
# uninstall: the project keeps everything, hooks go quiet, reinstall picks it up
$before = (Get-ChildItem -LiteralPath $(if (Test-Path -LiteralPath .saipen\format) { '.saipen' } else { '.saipen0' }) -Recurse -File | Get-FileHash | ForEach-Object Hash) -join ''
cargo uninstall saipen 2>&1 | Select-Object -Last 1
Check 'uninstall' (-not (Test-Path "$env:USERPROFILE\.cargo\bin\saipen.exe")) 'binary gone'
$after = (Get-ChildItem -LiteralPath $(if (Test-Path -LiteralPath .saipen\format) { '.saipen' } else { '.saipen0' }) -Recurse -File | Get-FileHash | ForEach-Object Hash) -join ''
Check 'memory kept' ($before -eq $after) 'store untouched by uninstall'
Set-Location -LiteralPath (Join-Path $env:USERPROFILE 'исходники с пробелом\saipen')
cargo install --path . 2>&1 | Select-Object -Last 1
# repair: a damaged binary is replaced by reinstalling
[IO.File]::WriteAllBytes("$env:USERPROFILE\.cargo\bin\saipen.exe", [byte[]](1..100))
# Process.Start without the shell: a broken file must fail here, not open a dialog.
$broken = try { $psi = [Diagnostics.ProcessStartInfo]::new("$env:USERPROFILE\.cargo\bin\saipen.exe", 'version'); $psi.UseShellExecute = $false; [Diagnostics.Process]::Start($psi).WaitForExit(); 'ran' } catch { 'cannot run: ' + $_.Exception.InnerException.Message }
cargo install --path . --force 2>&1 | Select-Object -Last 1
Set-Location -LiteralPath $p
Check 'repair' ((saipen version) -eq 'saipen 0.0.1') "damaged binary: $broken; after --force: $(saipen version)"
$cc2 = Hook $p 'UserPromptSubmit' 'restart-1' 'cc'
Check 'cc after reinstall' ($cc2 -match 'resume the goal') 'goal continues'
# the old session after a goal replacement is let go
# another live session replaces the goal; the old one is let go at its Stop
$null = Hook $p 'SessionStart' 'old' ''
$null = Hook $p 'UserPromptSubmit' 'old' 'cc'
$null = Hook $p 'SessionStart' 'new' ''
$null = Hook $p 'UserPromptSubmit' 'new' 'cc другая цель: R9'
Set-Content -LiteralPath 'прогресс.txt' 'новая работа'
$stop = Hook $p 'Stop' 'old' ''
Check 'stale session' (-not ($stop -match '"decision":"block"') -and -not ($stop -match 'R9')) "old session: $($stop.Substring(0, [Math]::Min(90, $stop.Length)))"
$stop2 = Hook $p 'Stop' 'new' ''
Check 'new session' ($stop2 -match '"decision":"block"' -and $stop2 -match 'R9') 'the replacing session carries its goal'
"failures: $fails"
