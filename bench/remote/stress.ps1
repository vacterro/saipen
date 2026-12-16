# Inbox, memory and checkpoint stress on one laptop, three kinds of storage.
# Prints one line per check: PASS/FAIL <where> <what> <detail>.
$ErrorActionPreference = 'Continue'
$env:PATH = [Environment]::GetEnvironmentVariable('PATH','Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH','User')
$exe = if ($env:SAIPEN_TEST_EXE) { $env:SAIPEN_TEST_EXE } else { "$env:USERPROFILE\.cargo\bin\saipen.exe" }
$script:fails = 0

function Check($where, $what, $ok, $detail) {
  if (-not $ok) { $script:fails++ }
  "{0} {1,-10} {2} {3}" -f ($(if ($ok) { 'PASS' } else { 'FAIL' })), $where, $what, $detail
}

function S([string]$dir) { Push-Location -LiteralPath $dir; try { & $exe @args 2>&1 | ForEach-Object { "$_" } } finally { Pop-Location } }

# N copies of one saipen command at once; returns the exit codes and outputs.
function Store([string]$dir) { if (Test-Path -LiteralPath (Join-Path $dir '.saipen\format')) { Join-Path $dir '.saipen' } else { Join-Path $dir '.saipen0' } }
function Invoke-Many([string]$dir, [int]$n, [string[]]$cmd) {
  $procs = @()
  for ($i = 0; $i -lt $n; $i++) {
    $out = Join-Path $env:TEMP "saipen-par-$i-$PID.txt"
    $a = ($cmd | ForEach-Object { if ($_ -match '\s') { '"' + ($_ -replace '{i}', $i) + '"' } else { $_ -replace '{i}', $i } }) -join ' '
    $proc = Start-Process -FilePath $exe -ArgumentList $a -WorkingDirectory $dir -NoNewWindow -PassThru -RedirectStandardOutput $out
    $null = $proc.Handle  # Windows PowerShell keeps ExitCode only when the handle was taken early
    $procs += [pscustomobject]@{ P = $proc; Out = $out }
  }
  foreach ($p in $procs) { $p.P.WaitForExit() }
  $procs | ForEach-Object { [pscustomobject]@{ Code = $_.P.ExitCode; Text = (Get-Content -LiteralPath $_.Out -Raw); } ; Remove-Item -LiteralPath $_.Out -ErrorAction SilentlyContinue }
}

function Suite([string]$where, [string]$base) {
  $p = Join-Path $base 'stress proj'
  if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Recurse -Force }
  New-Item -ItemType Directory -Force -Path $p | Out-Null
  $null = S $p init
  # hard links available here?
  $probe = Join-Path $p 'probe.txt'; Set-Content -LiteralPath $probe 'x'
  $linked = $true; try { New-Item -ItemType HardLink -Path (Join-Path $p 'probe2.txt') -Target $probe -ErrorAction Stop | Out-Null } catch { $linked = $false }
  Remove-Item -LiteralPath $probe, (Join-Path $p 'probe2.txt') -ErrorAction SilentlyContinue
  Check $where 'storage' $true "hard links: $linked"

  $null = S $p goal set 'stress goal'
  # 8 agents claim one handoff at once: exactly one wins, nothing lost
  $text = "# shared task`r`nkeep these bytes  `r`n"
  $f = Join-Path $p 'audit\ingest'; New-Item -ItemType Directory -Force -Path $f | Out-Null
  [IO.File]::WriteAllText((Join-Path $f 'shared.md'), $text)
  $r = Invoke-Many $p 8 @('handoff', 'take', 'shared')
  $won = @($r | Where-Object Code -eq 0).Count
  $names = (Get-ChildItem -LiteralPath $f -Name -File | Where-Object { -not $_.StartsWith('.') }) -join ','
  Check $where 'claim race' ($won -eq 1 -and $names -eq 'shared.taken.md') "winners=$won files=$names"

  # 8 agents complete it at once: one archive entry, original bytes intact
  $r = Invoke-Many $p 8 @('handoff', 'done', 'shared', '--result', 'by agent {i}')
  $arch = @(Get-ChildItem -LiteralPath (Join-Path $p 'audit\archive') -Name -File)
  $bytes = [IO.File]::ReadAllText((Join-Path $p 'audit\archive\shared.md'))
  $ok = ($r | Where-Object Code -ne 0).Count -eq 0 -and $arch.Count -eq 1 -and $bytes.StartsWith($text) -and @(Get-ChildItem -LiteralPath $f -Name -File | Where-Object { -not $_.StartsWith('.') }).Count -eq 0
  Check $where 'done race' $ok "exit codes=$(($r.Code | Sort-Object -Unique) -join '/') archive=$($arch -join ',') original kept=$($bytes.StartsWith($text))"

  # 20 deliveries at once with one title: 20 distinct files, none overwritten
  $r = Invoke-Many $p 20 @('handoff', 'send', $p, 'note {i}', '--title', 'same title')
  $got = @(Get-ChildItem -LiteralPath $f -Name -File -Filter '*.md')
  $bodies = @($got | ForEach-Object { [IO.File]::ReadAllText((Join-Path $f $_)) } | Sort-Object -Unique)
  Check $where 'send race' ($got.Count -eq 20 -and $bodies.Count -eq 20) "files=$($got.Count) distinct bodies=$($bodies.Count)"

  # crash residue: one handoff under both names (a copy where links are missing):
  # the move never returned, nobody holds it, it waits
  $one = $got[0] -replace '\.md$', ''
  Copy-Item -LiteralPath (Join-Path $f "$one.md") -Destination (Join-Path $f "$one.taken.md")
  $list = (S $p handoff) -join "`n"
  Check $where 'residue view' (($list -match "waiting  audit/ingest/$one.md") -and -not ($list -match "taken    audit/ingest/$one")) 'shown once, as waiting'
  $null = S $p handoff done $one --result 'handled'
  Check $where 'residue done' (-not (Test-Path -LiteralPath (Join-Path $f "$one.md")) -and -not (Test-Path -LiteralPath (Join-Path $f "$one.taken.md"))) 'no copy comes back as pending'

  # 30 memories and 30 checkpoints written at once: all kept
  $null = Invoke-Many $p 30 @('remember', 'fact number {i}', '--body', 'body {i}')
  $mem = @(Get-ChildItem -LiteralPath (Join-Path (Store $p) 'memory') -File).Count
  Check $where 'memory race' ($mem -eq 30) "memories=$mem of 30"
  # 12 checkpoints at once (the Done list keeps the 12 newest by design): all kept
  $null = Invoke-Many $p 12 @('checkpoint', '--done', 'step {i}')
  $state = [IO.File]::ReadAllText((Join-Path (Store $p) 'state.md'))
  $kept = @(0..11 | Where-Object { $state -match "step $_\b" }).Count
  Check $where 'checkpoint race' ($kept -eq 12) "done items kept=$kept of 12"

  # hook cost with a large store
  1..300 | ForEach-Object { $null = S $p remember "bulk fact $_ about module $_" --body "detail $_" }
  $j = '{"session_id":"x","hook_event_name":"SessionStart","cwd":' + (ConvertTo-Json $p) + '}'
  $times = 1..10 | ForEach-Object { $sw = [Diagnostics.Stopwatch]::StartNew(); $null = $j | & $exe hook claude; $sw.ElapsedMilliseconds }
  $med = ($times | Sort-Object)[5]
  $brief = ($j | & $exe hook claude | Out-String).Length
  Check $where 'hook cost' ($med -lt 1500) "SessionStart median ${med} ms over 10 runs, 330 memories, output $brief chars"
}

Suite 'NTFS' 'C:\saipen-test\проект с пробелом'
Suite 'UNC' '\\localhost\C$\saipen-test\проект с пробелом\unc'
$fat = Get-Volume -FileSystemLabel 'SAIFAT' -ErrorAction SilentlyContinue
if ($fat) { Suite 'FAT32' "$($fat.DriveLetter):\" } else { Check 'FAT32' 'volume' $false 'no SAIFAT volume' }
"failures: $script:fails"
