# Does ZAICODE's runtime see the hooks `saipen init --claude` writes? Calls the
# runtime's own project-config loader (loadProjectConfigs) and the trust-review
# reader on a project and prints what each found, as one JSON line.
[CmdletBinding(PositionalBinding = $false)]
param(
  [string]$Proj,
  [string]$Tree = 'C:\saipen-test\zaicode\zcode',
  [string]$ZNode = 'C:\saipen-test\node\node-v24.14.0-win-x64'
)
$ErrorActionPreference = 'Continue'
$env:PATH = "$ZNode;$env:PATH"
Set-Location (Join-Path $Tree 'apps\zcode-cli\packages\adapters')
$p = $Proj -replace '\\', '/'
$js = @"
const { loadProjectConfigs } = await import('./src/config/project-config.adapter.ts');
const { readWorkspaceHookProjectSources } = await import('@zcode/shared/workspace-hook-discovery');
const d = loadProjectConfigs('$p');
const r = await readWorkspaceHookProjectSources({ workingDirectory: '$p' });
const events = d.hookCandidates.flatMap(c => Object.keys(c.hooks?.events ?? {}));
console.log(JSON.stringify({ project: '$p',
  runtime: { files: d.paths, hookCandidates: d.hookCandidates.length, events, diagnostics: d.diagnostics.map(x => x.code + ': ' + x.message) },
  trust_review: { sources: r.sources.length, errors: r.errors.length } }));
"@
$f = "probe-loader-$PID.mts"
Set-Content -Path $f -Value $js -Encoding ascii
cmd /c "node --import tsx $f 2>&1"
Remove-Item $f
