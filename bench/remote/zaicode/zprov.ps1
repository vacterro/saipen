# Which ZAICODE build scenario Z runs: zbuild.ps1's record for the commit and
# the sha256 of the bundle as it is now, as one JSON line.
[CmdletBinding(PositionalBinding = $false)]
param(
  [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{9,40}$')][string]$Commit,
  [Parameter(Mandatory = $true)][string]$Cjs,
  [string]$Root = 'C:\saipen-test\zaicode'
)
$record = Join-Path $Root ('zcode-' + $Commit.Substring(0, 9) + '.build.json')
$stamp = if (Test-Path -LiteralPath $record) { [IO.File]::ReadAllText($record) | ConvertFrom-Json } else { $null }
$h = if (Test-Path -LiteralPath $Cjs) { (Get-FileHash -LiteralPath $Cjs -Algorithm SHA256).Hash.ToLowerInvariant() } else { $null }
@{ zcode = @{ stamp = $stamp; cjs = $Cjs; cjs_sha256 = $h } } | ConvertTo-Json -Depth 6 -Compress
