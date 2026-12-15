# saipen scheduled injector -- headless body of the 'saipen-inject' task.
# A background run never updates its development clone. It accepts only a
# clean worktree, snapshots one committed HEAD, rechecks source stability, and
# injects from that immutable snapshot. Refusals leave installed configs alone.

param([string]$CloneRoot = (Split-Path $PSScriptRoot -Parent))

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$logDir = Join-Path $env:LOCALAPPDATA "saipen"
try {
  [System.IO.Directory]::CreateDirectory($logDir) | Out-Null
} catch {
  Write-Host "FATAL: scheduler log directory unavailable: $($_.Exception.Message)"
  exit 1
}
$log = Join-Path $logDir "inject.log"
$runId = [System.Guid]::NewGuid().ToString("N")
$archive = Join-Path $logDir ("source-{0}.zip" -f $runId)
$snapshot = Join-Path $logDir ("source-{0}" -f $runId)
$raw = Join-Path $logDir ("inject-{0}.log" -f $runId)
$published = Join-Path $logDir "scheduled-source"
$previous = Join-Path $logDir "scheduled-source-previous"
$publishedChanged = $false
# T-1951: set once the pre-run binding snapshot exists. Declared here so every
# exit path -- including a refusal before the swap -- can leave without it.
$bindingManifest = $null

function Write-Log([string]$msg) {
  $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
  Add-Content -LiteralPath $log -Value $line -Encoding utf8
}

function Remove-RunFiles {
  $ok = $true
  foreach ($path in @($raw, $archive, $snapshot)) {
    if (Test-Path -LiteralPath $path) {
      try {
        Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop
      } catch {
        Write-Log "cleanup: failed $path -- $($_.Exception.Message)"
        $ok = $false
      }
    }
  }
  return $ok
}

function Get-PublishedState {
  # T-1951: what the published path ACTUALLY holds right now. The rollback
  # removes `published` before it knows whether `previous` exists, so a machine
  # that had not published before keeps NO generation at that path -- while the
  # PATH launcher and every installed hook `--saipen-root` still name it. Both
  # of those are deliberately stable paths, so the question a rollback changes
  # is never the spelling, only whether anything loadable is there.
  if (-not (Test-Path -LiteralPath $published)) { return "absent" }
  if (-not (Test-Path -LiteralPath (Join-Path $published "tools\saipen.py") -PathType Leaf)) {
    return "incomplete"
  }
  return "present"
}

function Get-BindingState {
  # "bound" means the path every launcher and hook config names resolves to a
  # generation. "dangling" means it does not, and a record that does not say so
  # is the tidy name the incident hid behind.
  if ((Get-PublishedState) -eq "present") { return "bound" }
  return "dangling"
}

# T-2243: verification/publication interlock.
#
# Measured live (HUNT-040 F1, 2026-11-26): the full family started at tree
# `3cc5e0b4...`; three minutes later this script published a new generation and
# rewrote the installed guard artifacts and host configs the family reads. The
# record reported 1871 red / 1777 new red against a baseline of 66; a fresh run
# of the SAME verification identity reported 66 red / 0 new red. The red set was
# infrastructure invalidation, not product regression.
#
# The contract is tools/saipen_engine/publication_lease.py: every verifier
# writes a live lease under $LOCALAPPDATA\saipen\leases for the exact lifetime
# of its execution. This publisher consults that directory BEFORE it touches
# the installed state, records a typed deferral, and retries on its next tick.
# Deferral is bounded by SAIPEN_PUBLICATION_DEFERRAL_LIMIT (default 8) so
# continuous verification cannot starve publication; after the limit the
# publisher proceeds and the verifier's generation snapshot types the move as
# infrastructure invalidation instead of product red.
function Resolve-LeaseDir {
  # SAIHANDOFF VIII §4 / IX §6 / X §2: fail-closed canonical cross-account
  # lease namespace matching tools/saipen_engine/publication_lease.py:lease_root():
  #   1. Sibling machine-shared directory (`%ProgramData%\SAI\SAIPEN-leases`)
  #      whenever a registered machine runtime exists (or its registration is
  #      present but invalid) — FAILS CLOSED if missing-and-uncreatable,
  #      ACL-denied, read-only, reparse-point, or invalid registration.
  #      An explicit SAIPEN_LEASE_DIR override is production-admissible there
  #      ONLY when it names that same canonical directory; any other override
  #      is LEASE_NAMESPACE_OVERRIDE_MISMATCH, never a silent local downgrade.
  #      Registration is therefore validated BEFORE the override is honored.
  #   2. Standalone per-user directory (`$LOCALAPPDATA\saipen\leases`) ONLY when
  #      no machine runtime registration exists; there an explicit override
  #      (real, non-reparse, readable, writable) is admissible.
  function Fail-LeaseNamespace([string]$code, [string]$detail) {
    $msg = "REFUSE: {0} {1}" -f $code, $detail
    if (Get-Command Write-Log -ErrorAction SilentlyContinue) {
      Write-Log $msg
    }
    throw $msg
  }

  function Assert-UsableLeaseDir([string]$candidate, [string]$label) {
    if ([string]::IsNullOrWhiteSpace($candidate)) {
      Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("{0} path is empty" -f $label)
    }
    if (Test-Path -LiteralPath $candidate) {
      try {
        $item = Get-Item -LiteralPath $candidate -Force -ErrorAction Stop
      } catch {
        Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("{0} unreadable ({1}): {2}" -f $label, $candidate, $_.Exception.Message)
      }
      if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        Fail-LeaseNamespace "LEASE_NAMESPACE_UNSAFE" ("{0} is a reparse point/symlink ({1})" -f $label, $candidate)
      }
      if (-not $item.PSIsContainer) {
        Fail-LeaseNamespace "LEASE_NAMESPACE_UNSAFE" ("{0} is not a directory ({1})" -f $label, $candidate)
      }
    } else {
      try {
        [System.IO.Directory]::CreateDirectory($candidate) | Out-Null
      } catch {
        Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("{0} cannot be created ({1}): {2}" -f $label, $candidate, $_.Exception.Message)
      }
      try {
        $createdItem = Get-Item -LiteralPath $candidate -Force -ErrorAction Stop
        if (($createdItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
          Fail-LeaseNamespace "LEASE_NAMESPACE_UNSAFE" ("{0} is a reparse point/symlink ({1})" -f $label, $candidate)
        }
      } catch {
        Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("{0} unreadable after create ({1}): {2}" -f $label, $candidate, $_.Exception.Message)
      }
    }
    # Verify actual read capability (catches NTFS ACL read denial).
    try {
      $null = [System.IO.Directory]::GetFileSystemEntries($candidate)
    } catch {
      Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("{0} read denied ({1}): {2}" -f $label, $candidate, $_.Exception.Message)
    }
    # Verify actual write capability (catches NTFS ACL write denial / read-only dir).
    $probeName = ".saipen-probe-{0}-{1}.tmp" -f $PID, ([System.Guid]::NewGuid().ToString("N"))
    $probePath = Join-Path $candidate $probeName
    try {
      $stream = [System.IO.File]::Open(
        $probePath,
        [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::None
      )
      $stream.Dispose()
      Remove-Item -LiteralPath $probePath -Force -ErrorAction SilentlyContinue
    } catch {
      Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("{0} not writable ({1}): {2}" -f $label, $candidate, $_.Exception.Message)
    }
    return $candidate
  }

  $overrideLeaseDir = if (-not [string]::IsNullOrWhiteSpace($env:SAIPEN_LEASE_DIR)) { $env:SAIPEN_LEASE_DIR.Trim() } else { $null }
  $mrRoot = if (-not [string]::IsNullOrWhiteSpace($env:SAIPEN_MACHINE_ROOT)) {
    $env:SAIPEN_MACHINE_ROOT.Trim()
  } else {
    $pd = if (-not [string]::IsNullOrWhiteSpace($env:ProgramData)) { $env:ProgramData } elseif (-not [string]::IsNullOrWhiteSpace($env:ALLUSERSPROFILE)) { $env:ALLUSERSPROFILE } else { "C:\ProgramData" }
    Join-Path (Join-Path $pd "SAI") "SAIPEN"
  }
  if (Test-Path -LiteralPath $mrRoot) {
    try {
      $mrItem = Get-Item -LiteralPath $mrRoot -Force -ErrorAction Stop
      if (($mrItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        Fail-LeaseNamespace "LEASE_NAMESPACE_INVALID_REGISTRATION" ("machine runtime root is a reparse point ({0})" -f $mrRoot)
      }
      if (-not $mrItem.PSIsContainer) {
        Fail-LeaseNamespace "LEASE_NAMESPACE_INVALID_REGISTRATION" ("machine runtime root is not a directory ({0})" -f $mrRoot)
      }
    } catch {
      Fail-LeaseNamespace "LEASE_NAMESPACE_INVALID_REGISTRATION" ("machine runtime root unreadable ({0}): {1}" -f $mrRoot, $_.Exception.Message)
    }
  }
  $mrRootNorm = [System.IO.Path]::GetFullPath($mrRoot).TrimEnd('\', '/')
  $regPath = Join-Path $mrRootNorm "registration.json"
  if (Test-Path -LiteralPath $regPath) {
    $regValid = $false
    try {
      $regItem = Get-Item -LiteralPath $regPath -Force -ErrorAction Stop
      if ((($regItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) -and
          (-not $regItem.PSIsContainer) -and
          ($regItem.Length -le 65536)) {
        $regObj = Get-Content -LiteralPath $regPath -Raw -Encoding utf8 | ConvertFrom-Json
        if ($null -ne $regObj -and
            ([string]$regObj.kind -ceq "saipen-machine-runtime") -and
            (($regObj.schema -is [int]) -or ($regObj.schema -is [long])) -and
            ($regObj.schema -eq 1) -and
            ($regObj.runtime -is [string]) -and
            ($regObj.runtime -cmatch '^runtime/[0-9a-f]{16}$')) {
          $regValid = $true
        }
      }
    } catch {
      $regValid = $false
    }
    if (-not $regValid) {
      Fail-LeaseNamespace "LEASE_NAMESPACE_INVALID_REGISTRATION" ("machine runtime registration at {0} is invalid; refusing silent fallback to account-local leases" -f $regPath)
    }
    $mrParent = Split-Path -Parent $mrRootNorm
    $mrLeaf = Split-Path -Leaf $mrRootNorm
    if (-not $mrParent -or -not $mrLeaf) {
      Fail-LeaseNamespace "LEASE_NAMESPACE_UNAVAILABLE" ("cannot derive sibling lease directory from machine root {0}" -f $mrRoot)
    }
    $shared = Join-Path $mrParent ($mrLeaf + "-leases")
    if ($null -ne $overrideLeaseDir) {
      $overrideFull = [System.IO.Path]::GetFullPath($overrideLeaseDir).TrimEnd('\', '/')
      $sharedFull = [System.IO.Path]::GetFullPath($shared).TrimEnd('\', '/')
      if (-not [string]::Equals($overrideFull, $sharedFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        Fail-LeaseNamespace "LEASE_NAMESPACE_OVERRIDE_MISMATCH" ("explicit SAIPEN_LEASE_DIR ({0}) does not name the canonical shared lease directory ({1}); refusing production publication in a split coordination domain" -f $overrideFull, $sharedFull)
      }
      return (Assert-UsableLeaseDir $overrideFull "explicit SAIPEN_LEASE_DIR (canonical shared)")
    }
    return (Assert-UsableLeaseDir $shared "shared machine lease directory")
  }
  if ($null -ne $overrideLeaseDir) {
    return (Assert-UsableLeaseDir $overrideLeaseDir "explicit SAIPEN_LEASE_DIR (standalone)")
  }
  return (Assert-UsableLeaseDir (Join-Path $logDir "leases") "standalone account-local lease directory")
}
$leaseDir = Resolve-LeaseDir
$deferralStatePath = Join-Path $logDir "publication-deferrals.json"
$deferralRecordPath = Join-Path $logDir "publication-deferral.json"
$schedulerRunLockPath = Join-Path $logDir "schedule-run.lock"
$script:schedulerRunLockHeld = $false
$script:publicationLeasePath = $null
$script:admissionLockPath = $null

function Resolve-SaipenPython {
  if ($env:SAIPEN_PYTHON -and (Test-Path -LiteralPath $env:SAIPEN_PYTHON -PathType Leaf)) {
    return $env:SAIPEN_PYTHON
  }
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if (-not $cmd) { $cmd = Get-Command python3 -ErrorAction SilentlyContinue }
  if ($cmd) { return $cmd.Source }
  return $null
}

function Test-LaunchersPresent([string]$rootDir) {
  foreach ($name in @("saipen.cmd", "saipen")) {
    $p = Join-Path (Join-Path $rootDir "bin") $name
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { return $false }
    try {
      if ((Get-Item -LiteralPath $p -ErrorAction Stop).Length -le 0) { return $false }
    } catch {
      return $false
    }
  }
  return $true
}

function Enter-SchedulerRunLock {
  # Single-instance guard so 15-minute scheduled ticks never pile up concurrent
  # archives or double-count publication deferrals.
  for ($attempt = 0; $attempt -lt 3; $attempt++) {
    try {
      $stream = [System.IO.File]::Open(
        $schedulerRunLockPath, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::None)
      $created = $null
      try { $created = ([DateTimeOffset](Get-Process -Id $PID -ErrorAction Stop).StartTime).ToUnixTimeSeconds() } catch { $created = $null }
      $record = [ordered]@{
        schema      = 1
        kind        = "scheduler-run"
        pid         = $PID
        pid_created = $created
        started     = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        run         = $runId
      }
      $bytes = [System.Text.Encoding]::UTF8.GetBytes(($record | ConvertTo-Json -Depth 4))
      $stream.Write($bytes, 0, $bytes.Length)
      $stream.Dispose()
      $script:schedulerRunLockHeld = $true
      return $true
    } catch {
      $stale = $false
      $holderPid = $null
      try {
        $record = Get-Content -LiteralPath $schedulerRunLockPath -Raw -Encoding utf8 | ConvertFrom-Json
        $holderPid = [int]$record.pid
        $proc = $null
        try {
          $proc = Get-Process -Id $holderPid -ErrorAction Stop
        } catch {
          $missing = $false
          try {
            $null = [System.Diagnostics.Process]::GetProcessById($holderPid)
          } catch [System.ArgumentException] { $missing = $true } catch { $missing = $false }
          if ($missing) { $stale = $true }
        }
        if (-not $stale -and $null -ne $record.pid_created -and $null -ne $proc) {
          try {
            $created = ([DateTimeOffset]$proc.StartTime).ToUnixTimeSeconds()
            if ([Math]::Abs($created - [double]$record.pid_created) -gt 2) { $stale = $true }
          } catch { }
        }
      } catch {
        try {
          $age = (Get-Date).ToUniversalTime() - (Get-Item -LiteralPath $schedulerRunLockPath -ErrorAction Stop).LastWriteTimeUtc
          $stale = $age.TotalSeconds -gt 2
        } catch { $stale = $true }
      }
      if ($stale) {
        Remove-Item -LiteralPath $schedulerRunLockPath -Force -ErrorAction SilentlyContinue
        continue
      }
      Write-Log ("SKIP: RUN_ALREADY_IN_FLIGHT holder_pid={0}" -f $holderPid)
      return $false
    }
  }
  return $false
}

function Exit-SchedulerRunLock {
  if (-not $script:schedulerRunLockHeld) { return }
  $script:schedulerRunLockHeld = $false
  $record = $null
  try { $record = Get-Content -LiteralPath $schedulerRunLockPath -Raw -Encoding utf8 | ConvertFrom-Json } catch { $record = $null }
  if ($null -eq $record -or [int]$record.pid -eq $PID) {
    Remove-Item -LiteralPath $schedulerRunLockPath -Force -ErrorAction SilentlyContinue
  }
}

function Get-DeferralLimit {
  $raw = $env:SAIPEN_PUBLICATION_DEFERRAL_LIMIT
  $value = 0
  if ($raw -and [int]::TryParse($raw, [ref]$value) -and $value -ge 0) { return $value }
  return 8
}

function Get-DrainWaitSeconds {
  $raw = $env:SAIPEN_PUBLICATION_DRAIN_WAIT_S
  $value = 0.0
  if ($raw -and [double]::TryParse(
      $raw,
      [System.Globalization.NumberStyles]::Float,
      [System.Globalization.CultureInfo]::InvariantCulture,
      [ref]$value
    ) -and $value -ge 0) {
    return $value
  }
  return 120.0
}

function Get-DeferralCount {
  if (-not (Test-Path -LiteralPath $deferralStatePath)) { return 0 }
  try {
    $state = Get-Content -LiteralPath $deferralStatePath -Raw -Encoding utf8 | ConvertFrom-Json
    $value = [int]$state.deferrals
    if ($value -lt 0) { return 0 }
    return $value
  } catch {
    return 0
  }
}

function Set-DeferralCount([int]$count, [int]$limit) {
  try {
    $payload = [ordered]@{
      schema    = 1
      deferrals = $count
      limit     = $limit
    }
    [System.IO.File]::WriteAllText(
      $deferralStatePath,
      ($payload | ConvertTo-Json -Depth 4),
      (New-Object System.Text.UTF8Encoding($false))
    )
  } catch {
    Write-Log "defer: counter not written -- $($_.Exception.Message)"
  }
}

function Clear-DeferralState {
  foreach ($path in @($deferralStatePath, $deferralRecordPath)) {
    if (Test-Path -LiteralPath $path) {
      try { Remove-Item -LiteralPath $path -Force -ErrorAction Stop } catch { }
    }
  }
}

function Get-LiveVerificationLeases {
  # Live = the recorded kind, a running pid, and (when recorded) the SAME
  # process creation time -- so a reused pid never wedges publication. A
  # corrupt record is swept only after any atomic write could still be in
  # flight; it is never obeyed.
  if (-not (Test-Path -LiteralPath $leaseDir)) { return @() }
  $live = @()
  $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  foreach ($file in @(Get-ChildItem -LiteralPath $leaseDir -Filter "*.json" -File -ErrorAction SilentlyContinue)) {
    if ($file.Name -eq "publication-attempt.json") { continue }
    if (($file.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
    if ($file.Length -gt 16384) { continue }
    $record = $null
    try { $record = Get-Content -LiteralPath $file.FullName -Raw -Encoding utf8 | ConvertFrom-Json } catch { $record = $null }
    if ($null -eq $record) {
      try {
        # A verification lease is installed atomically by the Python owner, so
        # byte-corrupt `verification-*` content is garbage; a partial
        # `publication-*` file can exist while this or another run writes it.
        if ($file.Name.StartsWith("verification-") -or
            (($now - ([DateTimeOffset]$file.LastWriteTimeUtc).ToUnixTimeSeconds()) -gt 60)) {
          Remove-Item -LiteralPath $file.FullName -Force -ErrorAction SilentlyContinue
        }
      } catch { }
      continue
    }
    if ($record.PSObject.Properties.Name -notcontains "kind") { continue }
    if ([string]$record.kind -ne "verification" -or [int]$record.schema -ne 1) { continue }
    $leasePid = 0
    if (-not [int]::TryParse([string]$record.pid, [ref]$leasePid) -or $leasePid -le 0) { continue }
    $proc = $null
    try { $proc = Get-Process -Id $leasePid -ErrorAction Stop } catch {
      # T-2359: the FIRST probe failing is not proof of death. A successful
      # second probe proves the writer exists even when the first one was
      # transiently denied, and must DEFER -- measured under load: sweeping a
      # live lease at 15 s let a publication swap under a running family and
      # produced a new red (T-2243 family run).
      #
      # Only a provably missing pid is stale at once. An unprovable record is
      # trusted up to the Python owner's HARD_MAX_AGE_S
      # (publication_lease.py, 12 h) -- a verification lease normally lives for
      # the whole run, so a short age bound is exactly the fail-open.
      $missing = $false
      $exists = $false
      try {
        $null = [System.Diagnostics.Process]::GetProcessById($leasePid)
        $exists = $true
      } catch [System.ArgumentException] { $missing = $true } catch { $missing = $false }
      if ($missing) {
        Remove-Item -LiteralPath $file.FullName -Force -ErrorAction SilentlyContinue
      } else {
        $recordedStart = $null
        if ($record.PSObject.Properties.Name -contains "started" -and $null -ne $record.started) {
          try { $recordedStart = [double]$record.started } catch { $recordedStart = $null }
        }
        $age = if ($null -ne $recordedStart) {
          $now - $recordedStart
        } else {
          $now - ([DateTimeOffset]$file.LastWriteTimeUtc).ToUnixTimeSeconds()
        }
        if ((-not $exists) -and $age -gt 43200) {
          Remove-Item -LiteralPath $file.FullName -Force -ErrorAction SilentlyContinue
        } else {
          $live += [pscustomobject]@{
            pid     = $leasePid
            ticket  = [string]$record.ticket
            project = [string]$record.project
            started = [string]$record.started_utc
            command = [string]$record.command
            path    = $file.FullName
          }
        }
      }
      continue
    }
    if ($record.PSObject.Properties.Name -contains "pid_created" -and $null -ne $record.pid_created) {
      try {
        $created = ([DateTimeOffset]$proc.StartTime).ToUnixTimeSeconds()
        if ([Math]::Abs($created - [double]$record.pid_created) -gt 2) {
          Remove-Item -LiteralPath $file.FullName -Force -ErrorAction SilentlyContinue
          continue
        }
      } catch { }
    }
    $live += [pscustomobject]@{
      pid     = $leasePid
      ticket  = [string]$record.ticket
      project = [string]$record.project
      started = [string]$record.started_utc
      command = [string]$record.command
      path    = $file.FullName
    }
  }
  return @($live)
}

function Write-PublicationDeferralRecord([string]$head, $leases, [int]$count, [int]$limit) {
  try {
    $payload = [ordered]@{
      schema       = 1
      code         = "PUBLICATION_DEFERRED_VERIFICATION_IN_FLIGHT"
      generated_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
      head         = $head
      run          = $runId
      deferrals    = $count
      limit        = $limit
      retry        = "scheduled: the next injector tick re-checks the same leases"
      leases       = @($leases | ForEach-Object {
        [ordered]@{ pid = $_.pid; ticket = $_.ticket; project = $_.project; started = $_.started; command = $_.command }
      })
    }
    [System.IO.File]::WriteAllText(
      $deferralRecordPath,
      ($payload | ConvertTo-Json -Depth 6),
      (New-Object System.Text.UTF8Encoding($false))
    )
  } catch {
    Write-Log "defer: record not written -- $($_.Exception.Message)"
  }
}

function New-PublicationLease([string]$head, [string]$Phase = "activating") {
  # Written inside the admission section before draining or swapping and removed
  # only after the run settles. A new verifier that arrives while this lease is
  # live (phase=draining or phase=activating) waits on this record instead of
  # jumping ahead of publication.
  try {
    [System.IO.Directory]::CreateDirectory($leaseDir) | Out-Null
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $created = $null
    try { $created = ([DateTimeOffset](Get-Process -Id $PID -ErrorAction Stop).StartTime).ToUnixTimeSeconds() } catch { $created = $null }
    $record = [ordered]@{
      schema       = 1
      kind         = "publication"
      phase        = $Phase
      pid          = $PID
      pid_created  = $created
      started      = $now
      started_utc  = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
      expires      = $now + 3600
      run          = $runId
      head         = $head
    }
    $path = Join-Path $leaseDir ("publication-{0}-{1}.json" -f $runId, $PID)
    $tmp = $path + ".tmp"
    $enc = (New-Object System.Text.UTF8Encoding($false))
    [System.IO.File]::WriteAllText($tmp, ($record | ConvertTo-Json -Depth 4), $enc)
    Move-Item -LiteralPath $tmp -Destination $path -Force -ErrorAction Stop
    return $path
  } catch {
    Write-Log "lease: publication lease not written -- $($_.Exception.Message)"
    return $null
  }
}

function Set-PublicationLeasePhase([string]$path, [string]$head, [string]$Phase) {
  if ([string]::IsNullOrWhiteSpace($path)) { return $false }
  try {
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $created = $null
    try { $created = ([DateTimeOffset](Get-Process -Id $PID -ErrorAction Stop).StartTime).ToUnixTimeSeconds() } catch { $created = $null }
    $record = [ordered]@{
      schema       = 1
      kind         = "publication"
      phase        = $Phase
      pid          = $PID
      pid_created  = $created
      started      = $now
      started_utc  = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
      expires      = $now + 3600
      run          = $runId
      head         = $head
    }
    $tmp = $path + ".tmp"
    $enc = (New-Object System.Text.UTF8Encoding($false))
    [System.IO.File]::WriteAllText($tmp, ($record | ConvertTo-Json -Depth 4), $enc)
    Move-Item -LiteralPath $tmp -Destination $path -Force -ErrorAction Stop
    return $true
  } catch {
    Write-Log "lease: publication lease phase update failed -- $($_.Exception.Message)"
    return $false
  }
}

function Remove-PublicationLease {
  if ($script:publicationLeasePath -and (Test-Path -LiteralPath $script:publicationLeasePath)) {
    try { Remove-Item -LiteralPath $script:publicationLeasePath -Force -ErrorAction Stop } catch { }
  }
  $script:publicationLeasePath = $null
}

function Enter-AdmissionLock([int]$TimeoutSeconds = 10) {
  # T-2243: the same create-exclusive lock file the Python owner uses. The
  # admission decision (re-read leases then write yours) happens under it, so
  # neither side can act on a stale observation. A dead writer's lock is broken
  # after ADMISSION_STALE_S; a live one is waited out, bounded.
  $path = Join-Path $leaseDir "admission.lock"
  # A missing lease directory is NOT "the lock is held": create it once.
  [System.IO.Directory]::CreateDirectory($leaseDir) | Out-Null
  $deadline = (Get-Date).AddSeconds([Math]::Max(0, $TimeoutSeconds))
  while ($true) {
    try {
      $stream = [System.IO.File]::Open(
        $path, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::None)
      $created = $null
      try { $created = ([DateTimeOffset](Get-Process -Id $PID -ErrorAction Stop).StartTime).ToUnixTimeSeconds() } catch { $created = $null }
      $record = [ordered]@{
        schema      = 1
        kind        = "admission"
        pid         = $PID
        pid_created = $created
        started     = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
      }
      $bytes = [System.Text.Encoding]::UTF8.GetBytes(($record | ConvertTo-Json -Depth 4))
      $stream.Write($bytes, 0, $bytes.Length)
      $stream.Dispose()
      $script:admissionLockPath = $path
      return $path
    } catch {
      $stale = $false
      try {
        $record = Get-Content -LiteralPath $path -Raw -Encoding utf8 | ConvertFrom-Json
        $proc = $null
        try {
          $proc = Get-Process -Id ([int]$record.pid) -ErrorAction Stop
        } catch {
          # T-2359: a failed probe is not proof of death. Only a provably
          # missing pid is stale; an unprovable live writer keeps the section
          # and the caller's deadline bounds the wait (fail CLOSED).
          $missing = $false
          try {
            $null = [System.Diagnostics.Process]::GetProcessById([int]$record.pid)
          } catch [System.ArgumentException] { $missing = $true } catch { $missing = $false }
          if ($missing) { $stale = $true }
        }
        if (-not $stale) {
          # A LIVE writer is never aged out: the admission section is held for
          # milliseconds, and a large binding snapshot may legitimately take
          # longer than any fixed age. Only a dead/mismatched pid is stale.
          if ($null -ne $record.pid_created -and $null -ne $proc) {
            try {
              $created = ([DateTimeOffset]$proc.StartTime).ToUnixTimeSeconds()
              if ([Math]::Abs($created - [double]$record.pid_created) -gt 2) { $stale = $true }
            } catch { }
          }
        }
      } catch {
        try {
          $age = (Get-Date).ToUniversalTime() - (Get-Item -LiteralPath $path -ErrorAction Stop).LastWriteTimeUtc
          $stale = $age.TotalSeconds -gt 2
        } catch { $stale = $true }
      }
      if ($stale) {
        Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        continue
      }
      if ((Get-Date) -ge $deadline) { return $null }
      Start-Sleep -Milliseconds 50
    }
  }
}

function Exit-AdmissionLock([string]$path) {
  if (-not $path) { $path = $script:admissionLockPath }
  if (-not $path) { return }
  $record = $null
  try { $record = Get-Content -LiteralPath $path -Raw -Encoding utf8 | ConvertFrom-Json } catch { $record = $null }
  if ($null -eq $record -or [int]$record.pid -eq $PID) {
    Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
  }
  if ($script:admissionLockPath -eq $path) {
    $script:admissionLockPath = $null
  }
}

function Write-PublicationAttempt(
  [string]$head,
  [bool]$Forced = $false,
  [bool]$Drained = $false,
  [double]$DrainWaitedSeconds = 0.0,
  $InterruptedLeases = @()
) {
  # Durable witness that a publication ATTEMPT began; never removed on a
  # rollback. Endpoint generation snapshots cannot see A->B->A; this can.
  # Kept in $logDir (outside $leaseDir so leases/publication-*.json holds only
  # live leases); publication_lease.py reads both locations.
  try {
    $policy = if ($Forced) {
      "forced_after_drain_exhausted"
    } elseif ($Drained) {
      "drained"
    } else {
      "immediate"
    }
    $record = [ordered]@{
      schema             = 1
      run                = $runId
      head               = $head
      started            = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
      started_utc        = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
      pid                = $PID
      policy             = $policy
      forced             = $Forced
      drained            = $Drained
      drain_waited_s     = [Math]::Round($DrainWaitedSeconds, 3)
      interrupted_leases = @($InterruptedLeases | ForEach-Object {
        [ordered]@{ pid = $_.pid; ticket = $_.ticket; project = $_.project; started = $_.started; command = $_.command }
      })
    }
    $json = ($record | ConvertTo-Json -Depth 5)
    $enc = (New-Object System.Text.UTF8Encoding($false))
    [System.IO.File]::WriteAllText((Join-Path $logDir "publication-attempt.json"), $json, $enc)
    # Cross-account visibility: also publish the durable attempt witness into
    # the shared lease directory when $leaseDir is separate from $logDir\leases.
    $localLeaseDir = Join-Path $logDir "leases"
    if ($leaseDir -and ($leaseDir.ToLowerInvariant() -ne $localLeaseDir.ToLowerInvariant())) {
      try {
        [System.IO.Directory]::CreateDirectory($leaseDir) | Out-Null
        $sharedAttempt = Join-Path $leaseDir "publication-attempt.json"
        $sharedTmp = $sharedAttempt + (".{0}.tmp" -f $PID)
        [System.IO.File]::WriteAllText($sharedTmp, $json, $enc)
        Move-Item -LiteralPath $sharedTmp -Destination $sharedAttempt -Force -ErrorAction Stop
      } catch {
        Write-Log "attempt: shared witness not written -- $($_.Exception.Message)"
      }
    }
  } catch {
    Write-Log "attempt: witness not written -- $($_.Exception.Message)"
  }
}

function Write-PublicationAdmissionBusy([string]$head) {
  try {
    $payload = [ordered]@{
      schema       = 1
      code         = "PUBLICATION_DEFERRED_ADMISSION_BUSY"
      generated_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
      head         = $head
      run          = $runId
      retry        = "scheduled: admission is a millisecond section; the next tick retries"
      leases       = @()
    }
    [System.IO.File]::WriteAllText(
      $deferralRecordPath,
      ($payload | ConvertTo-Json -Depth 6),
      (New-Object System.Text.UTF8Encoding($false))
    )
  } catch { }
}

function Restore-PublishedSource {
  $ok = $true
  try {
    if (Test-Path -LiteralPath $previous) {
      # There IS a known-good generation to go back to, so the rejected tree
      # must not stay where every launcher names it.
      if (Test-Path -LiteralPath $published) {
        Remove-Item -LiteralPath $published -Recurse -Force -ErrorAction Stop
      }
      Move-Item -LiteralPath $previous -Destination $published -ErrorAction Stop
    } elseif (Test-Path -LiteralPath $published) {
      # T-1951: NO previous generation exists (a machine's first publish, or a
      # failure before one was ever kept). Deleting `published` here leaves the
      # PATH launcher and every installed hook `--saipen-root` naming a path
      # with nothing in it, and a host whose hook cannot import answers
      # ENGINE_UNREACHABLE for every operator prompt -- total protocol loss,
      # measured live. A rejected-but-complete generation is strictly better
      # than none: it still loads, and it names its own drift (RUNTIME_DRIFT
      # with the exact recovery) instead of failing silently.
      Write-Log "rollback: no previous generation to restore -- retained the rejected tree; binding stays loadable but is NOT proven current"
    }
    $script:publishedChanged = $false
  } catch {
    Write-Log "rollback: failed published source -- $($_.Exception.Message)"
    $ok = $false
  }
  $state = Get-PublishedState
  $binding = Get-BindingState
  Write-Log ("rollback: published_state={0} binding={1}" -f $state, $binding)
  if (-not $ok) { return $false }
  # The run's own success condition: the path every consumer names resolves.
  # A rollback that could not put anything back is still a rollback; what it
  # must not do is report the same thing as one that did.
  return ($binding -eq "bound")
}

function Get-BindingFiles([string[]]$sourceRoots) {
  # T-1951: every file whose BYTES have to agree with the generation that ends
  # up at the published path. The hook configs are deliberately NOT here: they
  # name the stable published path, so a rollback does not change their
  # spelling, and rewriting a whole host config would clobber whatever a
  # concurrent session wrote into it during the run.
  #
  # The guard ARTIFACT is here, and that is the defect this closes: measured
  # live, the injector writes the new guard while the rollback reverts the tree
  # to the old engine, and the installed hook then answers
  # {"code":"ENGINE_UNREACHABLE","detail":"runtime import failed: ImportError"}
  # for every operator prompt -- the new guard imports modules the reverted
  # engine does not ship.
  #
  # Both generations' registries are read: a hook the NEW generation retires
  # still has live bytes from the OLD one, and a hook the new generation ADDS
  # did not exist before the run -- which is exactly what a restore has to
  # undo.
  $seen = @{}
  $files = New-Object System.Collections.Generic.List[object]
  foreach ($root in @($sourceRoots)) {
    $registryPath = Join-Path $root "extensions\adapters\registry.json"
    if (-not (Test-Path -LiteralPath $registryPath)) { continue }
    try {
      $registry = Get-Content -LiteralPath $registryPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
      Write-Log ("bindings: registry unreadable at {0} -- {1}" -f $root, $_.Exception.Message)
      continue
    }
    foreach ($adapter in @($registry.adapters)) {
      $install = $adapter.install
      if ($null -eq $install) { continue }
      if (-not ($install.PSObject.Properties.Name -contains "hook")) { continue }
      $hookSurface = [string]$install.hook
      if ([string]::IsNullOrWhiteSpace($hookSurface)) { continue }
      $label = "hook:" + [string]$adapter.id
      if ($seen.ContainsKey($label)) { continue }
      $seen[$label] = $true
      # `~` here is the operator's own profile, the same expansion the
      # injector uses, never this script's cwd.
      $live = $hookSurface
      if ($live.StartsWith("~/") -or $live.StartsWith("~\")) { $live = $live.Substring(2) }
      elseif ($live.StartsWith("~")) { $live = $live.Substring(1) }
      $live = (Join-Path $env:USERPROFILE $live.Replace('/', '\'))
      $files.Add([pscustomobject]@{ live = $live; label = $label })
    }
  }
  # The PATH launchers run `<published>\tools\saipen.py`, so their bytes are
  # bound to the generation too. Both platform spellings, both declared dirs.
  foreach ($dir in @((Join-Path $env:USERPROFILE "bin"), (Join-Path $env:USERPROFILE ".local\bin"))) {
    foreach ($name in @("saipen.cmd", "saipen")) {
      $files.Add([pscustomobject]@{ live = (Join-Path $dir $name); label = ("launcher:" + $name) })
    }
  }
  return $files
}

function Backup-Bindings([string[]]$sourceRoots, [string]$backupRoot) {
  # Records BOTH states: the bytes to put back, and the fact that a file was
  # absent. A restore that cannot tell those apart turns "this machine never
  # had a Kiro hook" into "leave whatever is there now".
  #
  # T-1951: an incomplete snapshot refuses the run. A locked or unreadable
  # original used to be logged and skipped, which left `existed=false` in the
  # manifest; a later rollback then treated the file as never-present and could
  # delete a real binding. The caller stops before anything is published when
  # this returns null.
  $manifest = New-Object System.Collections.ArrayList
  $complete = $true
  foreach ($item in (Get-BindingFiles $sourceRoots)) {
    $entry = [ordered]@{ live = $item.live; label = $item.label; existed = $false; backup = $null }
    if (Test-Path -LiteralPath $item.live -PathType Leaf) {
      # The label is not unique across launcher directories (both spell
      # `saipen.cmd`), so the snapshot name carries the entry ordinal as well;
      # keying by label alone let the second copy overwrite the first.
      $safe = ('{0:D3}_{1}' -f $manifest.Count, ($item.label -replace '[^A-Za-z0-9._-]', '_'))
      $target = Join-Path $backupRoot $safe
      try {
        [System.IO.Directory]::CreateDirectory($backupRoot) | Out-Null
        Copy-Item -LiteralPath $item.live -Destination $target -Force -ErrorAction Stop
        $entry.existed = $true
        $entry.backup = $target
      } catch {
        $complete = $false
        Write-Log ("bindings: cannot back up {0} -- {1}" -f $item.live, $_.Exception.Message)
      }
    }
    [void]$manifest.Add($entry)
  }
  if (-not $complete) {
    Write-Log "bindings: incomplete pre-run snapshot; refusing publication"
    return $null
  }
  $path = Join-Path $backupRoot "bindings.json"
  try {
    [System.IO.Directory]::CreateDirectory($backupRoot) | Out-Null
    [System.IO.File]::WriteAllText($path, ($manifest | ConvertTo-Json -Depth 4),
      (New-Object System.Text.UTF8Encoding($false)))
  } catch {
    Write-Log ("bindings: manifest not written -- {0}" -f $_.Exception.Message)
    return $null
  }
  Write-Log ("bindings: snapshotted {0} surface(s) -- {1}" -f $manifest.Count, $path)
  return $path
}

function Restore-Bindings([string]$manifestPath) {
  # Put the pre-run bytes back, so the guard artifact and the launcher agree
  # with the generation the rollback left at the published path. Never raises:
  # a binding that cannot be restored is reported, and the caller's exit code
  # already says the run failed.
  if ([string]::IsNullOrWhiteSpace($manifestPath) -or
      -not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    Write-Log "bindings: nothing to restore (no pre-run snapshot)"
    return $false
  }
  $restored = 0
  $failed = 0
  try {
    $entries = Get-Content -LiteralPath $manifestPath -Raw -Encoding utf8 | ConvertFrom-Json
  } catch {
    Write-Log ("bindings: manifest unreadable -- {0}" -f $_.Exception.Message)
    return $false
  }
  foreach ($entry in @($entries)) {
    try {
      $live = [string]$entry.live
      if ([bool]$entry.existed) {
        $backup = [string]$entry.backup
        if (-not (Test-Path -LiteralPath $backup -PathType Leaf)) {
          throw "backup missing: $backup"
        }
        $parent = Split-Path -Parent $live
        if ($parent -and -not (Test-Path -LiteralPath $parent)) {
          [System.IO.Directory]::CreateDirectory($parent) | Out-Null
        }
        Copy-Item -LiteralPath $backup -Destination $live -Force -ErrorAction Stop
      } elseif (Test-Path -LiteralPath $live -PathType Leaf) {
        # It did not exist before this run, so the run's own write is what a
        # rollback must undo.
        Remove-Item -LiteralPath $live -Force -ErrorAction Stop
      }
      $restored++
    } catch {
      $failed++
      Write-Log ("bindings: cannot restore {0} -- {1}" -f [string]$entry.live, $_.Exception.Message)
    }
  }
  Write-Log ("bindings: restored={0} failed={1}" -f $restored, $failed)
  return ($failed -eq 0)
}

function Write-ConvergenceRecord(
  [string]$head,
  [string]$publication,
  [string]$recordPath,
  [bool]$LauncherReady = $true,
  [bool]$NoChange = $false,
  [bool]$Forced = $false,
  [bool]$Drained = $false
) {
  # T-1613: PUBLICATION and CONSUMER CONVERGENCE are two questions and this
  # record is where both answers live. Collapsing them into one boolean is
  # what produced the incident: a locked, non-blocking plugin directory made a
  # valid published generation look like a failed publication, and the rollback
  # that followed left consumer homes on the NEW generation while
  # scheduled-source went back to the old one -- generation skew under a
  # tidier name. Nothing here decides anything; it records what the two
  # components already decided, so no reader has to infer one from the other.
  $record = $null
  if (Test-Path -LiteralPath $recordPath) {
    try {
      $record = Get-Content -LiteralPath $recordPath -Raw -Encoding utf8 | ConvertFrom-Json
    } catch {
      $record = $null
    }
  }
  $consumers = @()
  $pending = @()
  $verdict = "CURRENT"
  if ($null -ne $record) {
    if ($record.PSObject.Properties.Name -contains "consumers") { $consumers = @($record.consumers) }
    if ($record.PSObject.Properties.Name -contains "pending") { $pending = @($record.pending) }
    if ($record.PSObject.Properties.Name -contains "convergence") { $verdict = [string]$record.convergence }
  }
  if ($NoChange -and $consumers.Count -gt 0) {
    $updatedConsumers = @()
    foreach ($c in $consumers) {
      $row = [ordered]@{}
      foreach ($prop in $c.PSObject.Properties) { $row[$prop.Name] = $prop.Value }
      if ($row["result"] -eq "APPLIED") {
        $row["result"] = "ALREADY_CURRENT"
        $row["detail"] = "already current (verified no-change)"
      }
      $updatedConsumers += [pscustomobject]$row
    }
    $consumers = $updatedConsumers
  }
  if (-not $LauncherReady) {
    if ($pending -notcontains "scheduled-source launcher") {
      $pending = @($pending) + @("scheduled-source launcher")
    }
    $verdict = "DEGRADED"
  }
  if ($pending.Count -gt 0 -and $verdict -eq "CURRENT") { $verdict = "DEGRADED" }
  $policy = if ($NoChange) {
    "no_change"
  } elseif ($Forced) {
    "forced_after_drain_exhausted"
  } elseif ($Drained) {
    "drained"
  } else {
    "immediate"
  }
  $summary = [ordered]@{
    schema                          = "SAIPEN_CONVERGENCE_1"
    generated_at                    = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    published_head                  = $head
    publication                     = $publication
    publication_policy              = $policy
    forced_over_active_verification = $Forced
    convergence                     = $verdict
    launcher_ready                  = $LauncherReady
    no_change                       = $NoChange
    # T-1951: does the path every launcher and installed hook names resolve to
    # a generation? Separate from `publication`, which answers whether THIS run
    # published. A reader that collapses them reports a healthy machine while
    # every operator prompt fails to reach an engine.
    binding           = (Get-BindingState)
    consumers         = $consumers
    pending           = $pending
    pending_consumers = $pending
    requires_human    = $false
    retry             = "scheduled"
  }
  if ($summary.binding -ne "bound") {
    # Only a human can put a generation back once the path is empty, so this is
    # the one rollback shape that must ask instead of retrying forever.
    $summary.requires_human = $true
    $summary.retry = "human: reinstall the published source, then run 'saipen host repair'"
  }
  try {
    [System.IO.File]::WriteAllText($recordPath, ($summary | ConvertTo-Json -Depth 6), (New-Object System.Text.UTF8Encoding($false)))
  } catch {
    Write-Log "convergence: record not written -- $($_.Exception.Message)"
  }
  $shortHead = if ($head.Length -ge 8) { $head.Substring(0, 8) } else { $head }
  Write-Log ("convergence: head={0} publication={1} convergence={2} launcher_ready={3} no_change={4} pending={5} requires_human={6}" -f `
    $shortHead, $publication, $verdict, $LauncherReady, $NoChange, $pending.Count, $summary.requires_human)
}

function Test-HealthyNoChange([string]$sourceRoot, [string]$head) {
  # Cheap healthy same-generation check (Audit V §6): skip 400+ MB git archive,
  # zip extraction, swap and reinstall ONLY when HEAD, published runtime bytes,
  # required launchers, consumer homes and machine runtime are all proven current.
  if ((Get-PublishedState) -ne "present") { return $false }
  if (-not (Test-LaunchersPresent $published)) { return $false }
  if (Test-Path -LiteralPath $previous) { return $false }
  $recordPath = Join-Path $logDir "convergence.json"
  if (-not (Test-Path -LiteralPath $recordPath -PathType Leaf)) { return $false }
  $record = $null
  try {
    $record = Get-Content -LiteralPath $recordPath -Raw -Encoding utf8 | ConvertFrom-Json
  } catch {
    return $false
  }
  if ($null -eq $record) { return $false }
  if ([string]$record.published_head -ne $head) { return $false }
  if ([string]$record.publication -ne "CURRENT") { return $false }
  if ([string]$record.convergence -ne "CURRENT") { return $false }
  if ([string]$record.binding -ne "bound") { return $false }
  if ($record.requires_human -eq $true) { return $false }
  if ($record.PSObject.Properties.Name -contains "launcher_ready" -and $record.launcher_ready -eq $false) { return $false }
  $pending = @()
  if ($record.PSObject.Properties.Name -contains "pending" -and $null -ne $record.pending) { $pending = @($record.pending) }
  if ($pending.Count -gt 0) { return $false }
  $py = Resolve-SaipenPython
  if (-not $py) { return $false }
  $checkScript = @'
import json, os, sys
from pathlib import Path

source_root = Path(sys.argv[1])
published_root = Path(sys.argv[2])
conv_path = Path(sys.argv[3])
sys.path.insert(0, str(published_root / "tools"))
from saipen_engine import runtime_surface as rs
import autoinject

with rs.identity_session():
    src_gen = rs.runtime_generation_identity(source_root)
    pub_gen = rs.runtime_generation_identity(published_root)
    if not src_gen or src_gen != pub_gen:
        sys.exit(2)
    # Verify every installed registry target is byte-exact current.
    present = [t for t in autoinject.TARGETS if t.is_dir()]
    for target in present:
        if rs.runtime_generation_identity(target) != pub_gen:
            sys.exit(3)
    # Verify Antigravity plugin-local skill directories if present.
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    plugins_dir = home / ".gemini" / "config" / "plugins"
    if plugins_dir.is_dir():
        for skill in plugins_dir.glob("*/skills/saipen"):
            if skill.is_dir() and rs.runtime_generation_identity(skill) != pub_gen:
                sys.exit(4)
    # Verify every previously-converged consumer in convergence.json still exists
    # on disk (catches deleted/corrupted blocking surfaces like test_G).
    conv = json.loads(conv_path.read_text(encoding="utf-8"))
    adapter_to_paths = {}
    for path_str, adapter in autoinject.registry_home_adapters().items():
        aid_key = adapter.get("id")
        if aid_key:
            adapter_to_paths.setdefault(aid_key, []).append(Path(path_str))
    for row in conv.get("consumers") or ():
        if row.get("result") not in ("APPLIED", "ALREADY_CURRENT"):
            continue
        aid = row.get("adapter")
        if aid == "antigravity":
            cname = str(row.get("consumer") or "")
            if "[" in cname and "]" in cname:
                plugin = cname.split("[", 1)[1].rsplit("]", 1)[0]
                p = plugins_dir / plugin / "skills" / "saipen"
                if not p.is_dir() or rs.runtime_generation_identity(p) != pub_gen:
                    sys.exit(5)
        elif aid in adapter_to_paths:
            if not any(
                p.is_dir() and rs.runtime_generation_identity(p) == pub_gen
                for p in adapter_to_paths[aid]
            ):
                sys.exit(6)
    if autoinject.machine_runtime_drift(published_root, source_root=source_root) is not None:
        sys.exit(7)
    # Verify installed profile hooks (including profile-level ZAICODE hook even
    # when $ZAICODE_HOME is unset) agree with the published generation.
    try:
        import install_host_guard as ihg
        reg = autoinject.load_adapter_registry()
        for adapter in reg.get("adapters") or ():
            if not adapter.get("hook_installer"):
                continue
            aid = str(adapter.get("id") or "")
            hook_rel = adapter.get("hook_install_surface") or (adapter.get("install") or {}).get("hook")
            if not aid or not hook_rel:
                continue
            hook_path = autoinject._expand_home(str(hook_rel))
            if hook_path.is_file() and not ihg.is_retired(hook_path):
                hstat = ihg.install(aid, home, published_root, check=True)
                if not hstat.get("current"):
                    sys.exit(8)
    except Exception:
        sys.exit(8)
sys.exit(0)
'@
  try {
    $null = @($checkScript | & $py -B - $sourceRoot $published $recordPath 2>&1)
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  }
}

function Stop-Run([string]$message, [int]$code) {
  Write-Log $message
  # T-2243: a refusal before the gate wrote no lease; one after it must never
  # leave a live publication lease or admission lock behind.
  Exit-AdmissionLock $null
  Remove-PublicationLease
  Exit-SchedulerRunLock
  $cleanupOk = Remove-RunFiles
  # T-1951: a refusal here never swapped the published source, so the binding
  # snapshot describes a machine nothing was written against yet. The rollback
  # path exits without calling Stop-Run precisely so it keeps its snapshot.
  if ($script:bindingManifest) {
    $dir = Split-Path -Parent $script:bindingManifest
    if (Test-Path -LiteralPath $dir) {
      try { Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction Stop }
      catch { Write-Log ("bindings: snapshot not cleaned -- {0}" -f $_.Exception.Message) }
    }
  }
  if (-not $cleanupOk -and $code -eq 0) { $code = 1 }
  Write-Log "=== end rc=$code ==="
  exit $code
}

function Invoke-Git([string[]]$Arguments) {
  $output = @(& $script:GitPath @Arguments 2>&1)
  $rc = $LASTEXITCODE
  return [pscustomobject]@{ Rc = $rc; Output = @($output | ForEach-Object { "$_" }) }
}

function Get-InjectedSurface([string]$sourceRoot) {
  # The paths the injector actually copies, read from the ONE owner of that
  # list: saipen/MANIFEST.json. Duplicating it here would drift, and a drifted
  # copy would either block on something harmless or -- far worse -- publish an
  # edited protocol file this check no longer watches.
  $manifestPath = Join-Path $sourceRoot "saipen/MANIFEST.json"
  if (-not (Test-Path -LiteralPath $manifestPath)) {
    Stop-Run "REFUSE: MANIFEST_MISSING $manifestPath" 1
  }
  try {
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
  } catch {
    Stop-Run "REFUSE: MANIFEST_UNREADABLE $($_.Exception.Message)" 1
  }
  $surface = New-Object System.Collections.Generic.List[string]
  foreach ($tree in @($manifest.copy_trees)) { if ($tree.src) { $surface.Add([string]$tree.src) } }
  foreach ($file in @($manifest.files)) { if ($file.src) { $surface.Add([string]$file.src) } }
  # The manifest decides what ships, so an edit to it is an edit to the surface.
  $surface.Add("saipen/MANIFEST.json")
  if ($surface.Count -eq 0) {
    Stop-Run "REFUSE: MANIFEST_EMPTY_SURFACE" 1
  }
  return ($surface | Sort-Object -Unique)
}

function Invoke-DependencyMaintenance([string]$homeRoot) {
  # SRC-487 §6: automatic routine dependency maintenance through the ONE
  # existing scheduler (no competing scheduler). Bounded by the updater's own
  # 24h discovery cache and FileWriterLock; never replaces a dependency while a
  # live verification lease is active, and never rolls back publication.
  if ($env:SAIPEN_SKIP_DEPENDENCY_MAINTENANCE -eq "1") { return }
  if ([string]::IsNullOrWhiteSpace($homeRoot)) { return }
  $updater = Join-Path $homeRoot "tools\rust_anything_update.py"
  if (-not (Test-Path -LiteralPath $updater -PathType Leaf)) { return }
  $depState = Join-Path $logDir "deps\rust-anything\update-state.json"
  if (-not (Test-Path -LiteralPath $depState -PathType Leaf)) { return }
  $activeLeases = @(Get-LiveVerificationLeases)
  if ($activeLeases.Count -gt 0) {
    Write-Log ("deps: DEFERRED {0} live verification lease(s) active" -f $activeLeases.Count)
    return
  }
  $py = $null
  if ($env:SAIPEN_PYTHON -and (Test-Path -LiteralPath $env:SAIPEN_PYTHON -PathType Leaf)) {
    $py = $env:SAIPEN_PYTHON
  } else {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command python3 -ErrorAction SilentlyContinue }
    if ($cmd) { $py = $cmd.Source }
  }
  if (-not $py) {
    Write-Log "deps: SKIPPED no python on PATH"
    return
  }
  try {
    $depOut = @(& $py $updater "apply" "--json" 2>&1)
    $depRc = $LASTEXITCODE
    $summary = (($depOut -join " ") -replace "\s+", " ").Trim()
    if ($summary.Length -gt 240) { $summary = $summary.Substring(0, 240) + "..." }
    Write-Log ("deps: rc={0} {1}" -f $depRc, $summary)
  } catch {
    Write-Log ("deps: ERROR {0}" -f $_.Exception.Message)
  }
}

function Read-CleanStatus([string]$sourceRoot) {
  # T-1251: the guard exists so an EDITED PROTOCOL is never published to the
  # consumer homes. It used to reject any line of `git status -uall`, which on
  # a live project means the translation cache, the subSaipen kitchens, the
  # improve cycles and the user's own notes -- thousands of untracked files
  # that change nothing about what gets copied. The task was healthy, fired
  # every 15 minutes, and skipped every single time: a feature shipped inert.
  # Scoping the question to the injected surface keeps the property that
  # matters (an unstaged saipen/CORE.md still blocks) and drops the one that
  # made it useless.
  $surface = Get-InjectedSurface $sourceRoot
  $result = Invoke-Git (@("-C", $sourceRoot, "status", "--porcelain=v1",
                          "--untracked-files=all", "--") + $surface)
  if ($result.Rc -ne 0) {
    foreach ($line in $result.Output) { Write-Log ("status: " + $line) }
    Stop-Run "REFUSE: SOURCE_STATUS_FAILED rc=$($result.Rc)" 1
  }
  if (($result.Output -join "").Length -gt 0) {
    Write-Log ("surface: " + ($surface -join " "))
    foreach ($line in $result.Output) { Write-Log ("dirty: " + $line) }
    if (Test-Path -LiteralPath $published) {
      $depHome = $published
      if (-not (Test-Path -LiteralPath (Join-Path $depHome "tools\rust_anything_update.py") -PathType Leaf)) {
        $regPath = Join-Path (Join-Path $env:ProgramData "SAI\SAIPEN") "registration.json"
        if (Test-Path -LiteralPath $regPath -PathType Leaf) {
          try {
            $reg = Get-Content -LiteralPath $regPath -Raw -Encoding utf8 | ConvertFrom-Json
            if ($reg.runtime) { $depHome = Join-Path (Join-Path $env:ProgramData "SAI\SAIPEN") $reg.runtime }
          } catch { }
        }
      }
      Invoke-DependencyMaintenance $depHome
    }
    Stop-Run "SKIP: DIRTY_SOURCE" 2
  }
  Write-Log ("clean: injected surface matches HEAD (" + $surface.Count + " path(s))")
}

Write-Log "=== saipen scheduled inject run=$runId ==="
if (-not (Enter-SchedulerRunLock)) {
  Write-Log "=== end rc=0 (already in flight) ==="
  exit 0
}
$env:GIT_OPTIONAL_LOCKS = "0"
$git = Get-Command git -ErrorAction SilentlyContinue
if (-not $git) {
  Stop-Run "REFUSE: GIT_UNAVAILABLE" 1
}
$GitPath = $git.Source

$rootResult = Invoke-Git @("-C", $CloneRoot, "rev-parse", "--show-toplevel")
if ($rootResult.Rc -ne 0 -or $rootResult.Output.Count -ne 1) {
  foreach ($line in $rootResult.Output) { Write-Log ("root: " + $line) }
  Stop-Run "REFUSE: SOURCE_ROOT_UNAVAILABLE rc=$($rootResult.Rc)" 1
}
$sourceRoot = $rootResult.Output[0].Trim()
try {
  $requestedRoot = [System.IO.Path]::GetFullPath(
    (Resolve-Path -LiteralPath $CloneRoot).Path).TrimEnd('\', '/')
  $resolvedRoot = [System.IO.Path]::GetFullPath($sourceRoot).TrimEnd('\', '/')
} catch {
  Stop-Run "REFUSE: SOURCE_ROOT_INVALID $($_.Exception.Message)" 1
}
if (-not $requestedRoot.Equals(
    $resolvedRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
  Stop-Run "REFUSE: SOURCE_ROOT_MISMATCH requested=$requestedRoot git=$resolvedRoot" 1
}

Read-CleanStatus $sourceRoot
$headResult = Invoke-Git @("-C", $sourceRoot, "rev-parse", "--verify", "HEAD")
if ($headResult.Rc -ne 0 -or $headResult.Output.Count -ne 1) {
  Stop-Run "REFUSE: SOURCE_HEAD_UNAVAILABLE rc=$($headResult.Rc)" 1
}
$head = $headResult.Output[0].Trim()
Write-Log "source: HEAD $head"

# Audit V §6: healthy same-generation NO_CHANGE fast-path. Avoids repeated
# 400+ MB git-archive/extract/reinstall cycles and prevents unnecessary swaps
# that invalidate verifications or drop scheduled-source/bin launchers.
if (Test-HealthyNoChange $sourceRoot $head) {
  Clear-DeferralState
  Write-ConvergenceRecord $head "CURRENT" (Join-Path $logDir "convergence.json") -LauncherReady $true -NoChange $true
  Invoke-DependencyMaintenance $published
  $shortHead = if ($head.Length -ge 8) { $head.Substring(0, 8) } else { $head }
  Write-Log ("NO_CHANGE: head={0} (healthy current; skipped archive/swap/reinstall)" -f $shortHead)
  Exit-SchedulerRunLock
  [void](Remove-RunFiles)
  Write-Log "=== end rc=0 ==="
  exit 0
}

# Audit V §5: pre-archive verification lease check avoids burning 10 minutes
# archiving/extracting while a verifier is already live. The authoritative
# WRITE-THEN-CHECK admission section still runs again right before the swap.
$preAdmission = Enter-AdmissionLock 10
if (-not $preAdmission) {
  Write-PublicationAdmissionBusy $head
  Write-Log "defer: publication admission lock unavailable (pre-archive) -- nothing swapped; the next scheduled tick retries"
  Exit-SchedulerRunLock
  [void](Remove-RunFiles)
  Write-Log "=== end rc=0 (deferred: admission busy) ==="
  exit 0
}
try {
  $preLeases = @(Get-LiveVerificationLeases)
  $preLimit = Get-DeferralLimit
  $preDeferrals = Get-DeferralCount
  if ($preLeases.Count -gt 0 -and $preDeferrals -lt $preLimit) {
    $preDeferrals++
    Set-DeferralCount $preDeferrals $preLimit
    Write-PublicationDeferralRecord $head $preLeases $preDeferrals $preLimit
    Write-Log ("defer: publication deferred (pre-archive) -- {0} live verification lease(s) ({1}/{2}); the next scheduled tick retries" -f $preLeases.Count, $preDeferrals, $preLimit)
    foreach ($lease in $preLeases) {
      Write-Log ("defer: pid={0} ticket={1} project={2}" -f $lease.pid, $lease.ticket, $lease.project)
    }
    Exit-AdmissionLock $preAdmission
    Exit-SchedulerRunLock
    [void](Remove-RunFiles)
    Write-Log "=== end rc=0 (deferred) ==="
    exit 0
  }
} finally {
  Exit-AdmissionLock $preAdmission
}

try {
  $archiveResult = Invoke-Git @("-C", $sourceRoot, "archive", "--format=zip",
                                "--output=$archive", $head)
  if ($archiveResult.Rc -ne 0) {
    foreach ($line in $archiveResult.Output) { Write-Log ("archive: " + $line) }
    Stop-Run "REFUSE: SOURCE_SNAPSHOT_FAILED rc=$($archiveResult.Rc)" 1
  }
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  if (Test-Path -LiteralPath $snapshot) {
    Remove-Item -LiteralPath $snapshot -Recurse -Force -ErrorAction Stop
  }
  [System.IO.Compression.ZipFile]::ExtractToDirectory($archive, $snapshot)

  # Catch edits or branch movement during preflight. Injection below reads only
  # the archive, so even a later edit can never produce a mixed-source install.
  Read-CleanStatus $sourceRoot
  $headAfter = Invoke-Git @("-C", $sourceRoot, "rev-parse", "--verify", "HEAD")
  if ($headAfter.Rc -ne 0 -or $headAfter.Output.Count -ne 1 -or
      $headAfter.Output[0].Trim() -ne $head) {
    Stop-Run "SKIP: SOURCE_CHANGED" 2
  }

  $injector = Join-Path $snapshot "bootstrap\inject.ps1"
  if (-not (Test-Path -LiteralPath $injector)) {
    Stop-Run "REFUSE: SNAPSHOT_INJECTOR_MISSING head=$head" 1
  }

  # Audit V §6: prepare scheduled-source/bin launchers INSIDE the candidate
  # snapshot BEFORE swapping $published. Eliminates the 45-second disappearing-
  # launcher window and refuses activation BEFORE touching live state when the
  # required renderer fails.
  $pythonSource = Resolve-SaipenPython
  $candidateRenderer = Join-Path $snapshot "bootstrap\cli_launcher.py"
  $candidateCli = Join-Path $snapshot "tools\saipen.py"
  $publishedCli = Join-Path $published "tools\saipen.py"
  $launcherRequired = (Test-Path -LiteralPath $candidateRenderer) -and (Test-Path -LiteralPath $candidateCli)
  $candidateLaunchersReady = -not $launcherRequired
  if ($launcherRequired) {
    if (-not $pythonSource) {
      Stop-Run "REFUSE: CANDIDATE_LAUNCHER_NO_PYTHON head=$head" 1
    }
    try {
      $launcherOutput = @(& $pythonSource $candidateRenderer `
        "--python" $pythonSource "--cli" $publishedCli `
        "--out-dir" (Join-Path $snapshot "bin") 2>&1)
      $launcherRc = $LASTEXITCODE
      foreach ($line in $launcherOutput) { Write-Log ("launcher: " + $line) }
      if ($launcherRc -ne 0 -or -not (Test-LaunchersPresent $snapshot)) {
        Stop-Run "REFUSE: CANDIDATE_LAUNCHER_FAILED rc=$launcherRc head=$head" 1
      }
      $candidateLaunchersReady = $true
    } catch {
      Stop-Run "REFUSE: CANDIDATE_LAUNCHER_ERROR $($_.Exception.Message) head=$head" 1
    }
  } else {
    Write-Log "launcher: SKIPPED renderer or engine absent from candidate snapshot"
  }

  # T-2243 / Audit VI §3: WRITE-THEN-CHECK admission with bounded non-destructive
  # drain before forced activation.
  #
  # Candidate preparation (archive, extract, launcher rendering) has already
  # completed without touching $published or publication-attempt.json.
  #
  # When deferrals are exhausted while valid verification leases remain live:
  # 1. Inside admission.lock, write a live publication lease with phase=draining
  #    (WITHOUT touching $published or publication-attempt.json). Newly arriving
  #    verifiers observe active_publications() and wait instead of starving
  #    publication, while already-running verifiers continue undisturbed.
  # 2. Poll up to SAIPEN_PUBLICATION_DRAIN_WAIT_S (default 120s) for active
  #    verifiers to finish. If they complete (or crash and are swept), activate
  #    cleanly with ZERO invalidation of the finished verification.
  # 3. Only if the drain budget also expires while a live verifier still holds
  #    its lease does the documented bounded-starvation forced-publication
  #    trade-off proceed (recorded explicitly in publication-attempt.json and
  #    convergence.json; the verifier's generation snapshot types the move as
  #    INFRA_INVALIDATED, never PASS and never product red).
  $forcedPublish = $false
  $drainedPublish = $false
  $drainWaitedS = 0.0
  $needsDrain = $false
  $drainDeferrals = 0
  $drainLimit = 0
  $drainInitialLeases = @()

  $admission = Enter-AdmissionLock 10
  if (-not $admission) {
    Write-PublicationAdmissionBusy $head
    Write-Log "defer: publication admission lock unavailable -- nothing swapped; the next scheduled tick retries"
    Exit-SchedulerRunLock
    [void](Remove-RunFiles)
    Write-Log "=== end rc=0 (deferred: admission busy) ==="
    exit 0
  }
  try {
    $leases = @(Get-LiveVerificationLeases)
    $deferralLimit = Get-DeferralLimit
    $deferrals = Get-DeferralCount
    if ($leases.Count -gt 0 -and $deferrals -lt $deferralLimit) {
      $deferrals++
      Set-DeferralCount $deferrals $deferralLimit
      Write-PublicationDeferralRecord $head $leases $deferrals $deferralLimit
      Write-Log ("defer: publication deferred -- {0} live verification lease(s) ({1}/{2}); the next scheduled tick retries" -f $leases.Count, $deferrals, $deferralLimit)
      foreach ($lease in $leases) {
        Write-Log ("defer: pid={0} ticket={1} project={2}" -f $lease.pid, $lease.ticket, $lease.project)
      }
      Exit-AdmissionLock $admission
      Exit-SchedulerRunLock
      [void](Remove-RunFiles)
      Write-Log "=== end rc=0 (deferred) ==="
      exit 0
    }
    if (Test-Path -LiteralPath $previous) {
      Stop-Run "REFUSE: PUBLISHED_SOURCE_BACKUP_EXISTS path=$previous" 1
    }
    if ($leases.Count -gt 0) {
      # Deferral budget exhausted: reserve the publication slot in draining mode
      # inside admission.lock so new verifiers wait without destroying active ones.
      $script:publicationLeasePath = New-PublicationLease $head -Phase "draining"
      if (-not $script:publicationLeasePath) {
        Stop-Run "REFUSE: PUBLICATION_LEASE_UNAVAILABLE head=$head" 1
      }
      $needsDrain = $true
      $drainDeferrals = $deferrals
      $drainLimit = $deferralLimit
      $drainInitialLeases = $leases
    } else {
      $bindingRoots = @()
      if (Test-Path -LiteralPath $published) { $bindingRoots += $published }
      $bindingRoots += $snapshot
      $bindingManifest = Backup-Bindings $bindingRoots (Join-Path $logDir ("bindings-{0}" -f $runId))
      if (-not $bindingManifest) {
        Stop-Run "Binding snapshot failed; publication not started" 1
      }
      Clear-DeferralState
      Write-PublicationAttempt $head -Forced $false -Drained $false -DrainWaitedSeconds 0.0 -InterruptedLeases @()
      $script:publicationLeasePath = New-PublicationLease $head -Phase "activating"
      if (-not $script:publicationLeasePath) {
        Stop-Run "REFUSE: PUBLICATION_LEASE_UNAVAILABLE head=$head" 1
      }
    }
  } finally {
    Exit-AdmissionLock $admission
  }

  if ($needsDrain) {
    $drainBudgetS = Get-DrainWaitSeconds
    Write-Log ("drain: {0} consecutive deferral(s) reached limit {1} with {2} live verification lease(s) -- holding publication reservation (phase=draining) to block new verifiers while in-flight verification completes (budget={3}s)" -f $drainDeferrals, $drainLimit, $drainInitialLeases.Count, $drainBudgetS)
    foreach ($lease in $drainInitialLeases) {
      Write-Log ("drain: waiting pid={0} ticket={1} project={2}" -f $lease.pid, $lease.ticket, $lease.project)
    }
    $drainStart = [DateTimeOffset]::UtcNow
    $drainDeadline = $drainStart.AddSeconds($drainBudgetS)
    while ($true) {
      $remainingLeases = @(Get-LiveVerificationLeases)
      if ($remainingLeases.Count -eq 0) { break }
      if ([DateTimeOffset]::UtcNow -ge $drainDeadline) { break }
      Start-Sleep -Milliseconds 250
    }
    $drainWaitedS = [Math]::Round(([DateTimeOffset]::UtcNow - $drainStart).TotalSeconds, 3)

    # Re-verify source stability after drain BEFORE touching installed state or
    # writing publication-attempt.json (a source change during drain must abort
    # cleanly without invalidating any verifier).
    Read-CleanStatus $sourceRoot
    $headPostDrain = Invoke-Git @("-C", $sourceRoot, "rev-parse", "--verify", "HEAD")
    if ($headPostDrain.Rc -ne 0 -or $headPostDrain.Output.Count -ne 1 -or
        $headPostDrain.Output[0].Trim() -ne $head) {
      Stop-Run "SKIP: SOURCE_CHANGED" 2
    }

    $admission2 = Enter-AdmissionLock 10
    if (-not $admission2) {
      Write-PublicationAdmissionBusy $head
      Write-Log "defer: publication admission lock unavailable (post-drain) -- nothing swapped; the next scheduled tick retries"
      Remove-PublicationLease
      Exit-SchedulerRunLock
      [void](Remove-RunFiles)
      Write-Log "=== end rc=0 (deferred: admission busy) ==="
      exit 0
    }
    try {
      if (Test-Path -LiteralPath $previous) {
        Stop-Run "REFUSE: PUBLISHED_SOURCE_BACKUP_EXISTS path=$previous" 1
      }
      $finalLeases = @(Get-LiveVerificationLeases)
      $bindingRoots = @()
      if (Test-Path -LiteralPath $published) { $bindingRoots += $published }
      $bindingRoots += $snapshot
      $bindingManifest = Backup-Bindings $bindingRoots (Join-Path $logDir ("bindings-{0}" -f $runId))
      if (-not $bindingManifest) {
        Stop-Run "Binding snapshot failed; publication not started" 1
      }
      if ($finalLeases.Count -eq 0) {
        $drainedPublish = $true
        $forcedPublish = $false
        Write-Log ("drain: active verification(s) completed after {0}s -- activating prepared candidate without invalidating in-flight verification" -f $drainWaitedS)
      } else {
        $drainedPublish = $false
        $forcedPublish = $true
        Write-Log ("forced: publication drain window ({0}s) exhausted after {1}/{2} deferrals with {3} live verification lease(s) -- proceeding under bounded-starvation policy; active verifiers type the move as INFRA_INVALIDATED, not product red" -f $drainWaitedS, $drainDeferrals, $drainLimit, $finalLeases.Count)
        foreach ($lease in $finalLeases) {
          Write-Log ("forced: live pid={0} ticket={1} project={2}" -f $lease.pid, $lease.ticket, $lease.project)
        }
      }
      Clear-DeferralState
      if (-not (Set-PublicationLeasePhase $script:publicationLeasePath $head "activating")) {
        Stop-Run "REFUSE: PUBLICATION_LEASE_UNAVAILABLE head=$head" 1
      }
      Write-PublicationAttempt $head -Forced $forcedPublish -Drained $drainedPublish -DrainWaitedSeconds $drainWaitedS -InterruptedLeases $finalLeases
    } finally {
      Exit-AdmissionLock $admission2
    }
  }
  if (Test-Path -LiteralPath $published) {
    Move-Item -LiteralPath $published -Destination $previous -ErrorAction Stop
  }
  Move-Item -LiteralPath $snapshot -Destination $published -ErrorAction Stop
  $publishedChanged = $true

  $injector = Join-Path $published "bootstrap\inject.ps1"
  $psHost = $null
  try { $psHost = (Get-Process -Id $PID -ErrorAction Stop).Path } catch { $psHost = $null }
  if ([string]::IsNullOrWhiteSpace($psHost)) { $psHost = "powershell" }
  & $psHost -NoProfile -NonInteractive -ExecutionPolicy Bypass `
    -File $injector *> $raw
  $rc = $LASTEXITCODE
  if (Test-Path -LiteralPath $raw) {
    Get-Content -LiteralPath $raw | ForEach-Object { Write-Log ("inject: " + $_) }
  }
  if ($null -eq $rc) { $rc = 0 }
  Write-Log "inject: head=$head exit=$rc"
  # T-1613: the injector's exit code now answers ONE question -- did a
  # consumer the adapter registry declares BLOCKING fail to converge? A
  # non-blocking consumer that is locked, busy or absent no longer rolls a
  # valid publication back; it is recorded as pending and the next scheduled
  # run converges it. Rollback stays for failures that invalidate the
  # PUBLICATION itself, which are refused before this point or reported here
  # as a blocking failure.
  if ($rc -ne 0) {
    # T-1951: the rollback answers "is there still a generation at the path
    # every launcher and hook config names?". The exit code answers "did this
    # run publish?". They are separate facts, so the record reports both
    # instead of letting one stand in for the other.
    $restored = Restore-PublishedSource
    if (-not $restored) { $rc = 1 }
    # The source went back, so the bytes that were written against the NEW
    # generation have to go back with it -- otherwise the guard and launcher
    # disagree with the engine they delegate to and every operator prompt
    # fails to reach one.
    if (-not (Restore-Bindings $bindingManifest)) { $rc = 1 }
    Write-ConvergenceRecord $head "ROLLED_BACK" (Join-Path $logDir "convergence.json") -LauncherReady (Test-LaunchersPresent $published) -NoChange $false -Forced $forcedPublish -Drained $drainedPublish
    Write-Log ("rollback: binding={0} launchers_and_hooks_named={1}" -f `
      (Get-BindingState), $published)
  } else {
    # T-1252: inject.ps1 copies the protocol but writes no freshness stamp, so
    # every refreshed home read as "installed unstamped" forever and a drifted
    # copy was indistinguishable from a current one. The digest has exactly one
    # owner, tools/autoinject.py, so the stamp is written by calling it rather
    # than by a second implementation here that would drift from it. A missing
    # interpreter is logged and left visible: the COPY is good, only its
    # witness is absent, and `autoinject.py --check` says so out loud instead
    # of this run pretending it stamped something.
    $stamper = Join-Path $published "tools\autoinject.py"
    if (-not $pythonSource) { $pythonSource = Resolve-SaipenPython }
    if (-not $pythonSource) {
      Write-Log "stamp: SKIPPED no python on PATH -- copies are current but unstamped"
    } elseif (-not (Test-Path -LiteralPath $stamper)) {
      Write-Log "stamp: SKIPPED tools/autoinject.py absent from the published source"
    } else {
      $stampOutput = @(& $pythonSource $stamper "--stamp-only" "--source-head" $head "--source-root" $sourceRoot 2>&1)
      $stampRc = $LASTEXITCODE
      foreach ($line in $stampOutput) { Write-Log ("stamp: " + $line) }
      if ($stampRc -ne 0) { Write-Log "stamp: FAILED rc=$stampRc" }
    }
    # Audit V §6: verify candidate-prepared launchers survived activation BEFORE
    # recording convergence=CURRENT. Never report CURRENT when required
    # launchers are absent or failed.
    $launchersReady = if ($launcherRequired) {
      $candidateLaunchersReady -and (Test-LaunchersPresent $published)
    } else {
      $true
    }
    if (-not $launchersReady) {
      Write-Log "launcher: MISSING after activation; convergence cannot be CURRENT"
      $rc = 1
    }
    Write-ConvergenceRecord $head "CURRENT" (Join-Path $logDir "convergence.json") -LauncherReady $launchersReady -NoChange $false -Forced $forcedPublish -Drained $drainedPublish
    # SAIHANDOFF VII: generation swap, consumer homes, stamps, launchers and
    # convergence.json are all settled. Release the publication lease now so
    # waiting verifiers admit onto the new generation immediately instead of
    # stalling behind recursive backup cleanup or dependency maintenance
    # (SchedulerRunLock still serializes overlapping ticks, and
    # Invoke-DependencyMaintenance checks live verification leases itself).
    Remove-PublicationLease
    Invoke-DependencyMaintenance $published
    try {
      if (Test-Path -LiteralPath $previous) {
        Remove-Item -LiteralPath $previous -Recurse -Force -ErrorAction Stop
      }
      $publishedChanged = $false
    } catch {
      Write-Log "cleanup: failed previous published source -- $($_.Exception.Message)"
      $rc = 1
    }
    # T-1951: this run published, so the bytes the injector wrote are the bytes
    # that belong beside it. The pre-run snapshot is kept only on the rollback
    # path, where it is the thing a rollback restores.
    if ($bindingManifest) {
      $bindingDir = Split-Path -Parent $bindingManifest
      if (Test-Path -LiteralPath $bindingDir) {
        try { Remove-Item -LiteralPath $bindingDir -Recurse -Force -ErrorAction Stop }
        catch { Write-Log ("bindings: snapshot not cleaned -- {0}" -f $_.Exception.Message) }
      }
    }
  }
  Remove-PublicationLease
  Exit-SchedulerRunLock
  $cleanupOk = Remove-RunFiles
  if (-not $cleanupOk -and $rc -eq 0) { $rc = 1 }
  Write-Log "=== end rc=$rc ==="
  exit $rc
} catch {
  if ($publishedChanged -or (Test-Path -LiteralPath $previous)) {
    [void](Restore-PublishedSource)
    if ($bindingManifest) { [void](Restore-Bindings $bindingManifest) }
  }
  Stop-Run "REFUSE: PREFLIGHT_FAILED $($_.Exception.Message)" 1
}
