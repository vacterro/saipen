# Prepares one live ZAICODE run on the test machine: a sandbox home (ZAICODE's
# user config and data never touch the real profile), a provider config that
# points at the relay tunnelled from the controller (llmproxy.py: the key stays
# there), and a fresh project with registered SAIPEN tasks.
#   -Hooks user     the SAIPEN hooks go into the sandbox user config
#                   (<home>\.zcode\cli\config.json): `zcode -p` runs them.
#   -Hooks project  `saipen init --claude` writes .claude\settings.local.json,
#                   the production layout (zcode -p never runs project hooks:
#                   only the app-server enables workspace hooks).
#   -Tasks 5        five tasks whose text asks the model to end its turn after
#                   each one, so only the Stop hook can carry the session on.
[CmdletBinding(PositionalBinding = $false)]
param(
  [string]$Label = 'z1',
  [ValidateSet('user', 'project')][string]$Hooks = 'user',
  [ValidateSet('3', '5')][string]$Tasks = '5',
  [string]$Root = 'C:\saipen-test\zlive',
  [string]$Exe = 'C:\saipen-test\zaicode-installer\saipen-pin-91fb79c8.exe',
  [string]$Model = 'deepseek/deepseek-v4.1-flash-1214-free',
  [int]$Port = 18080
)
$ErrorActionPreference = 'Continue'
$env:PATH = [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH', 'User')
$home2 = Join-Path $Root 'home'
New-Item -ItemType Directory -Force (Join-Path $home2 '.zcode\cli') | Out-Null
$cmd = '"' + ($Exe -replace '\\', '/') + '" hook claude'
$h = @{ type = 'command'; command = $cmd }
$cfg = @{ hooks = @{ enabled = $true } }
if ($Hooks -eq 'user') {
  $cfg.hooks.events = @{ SessionStart = @(@{ hooks = @($h) }); UserPromptSubmit = @(@{ hooks = @($h) }); Stop = @(@{ hooks = @($h) }) }
}
[IO.File]::WriteAllText((Join-Path $home2 '.zcode\cli\config.json'), ($cfg | ConvertTo-Json -Depth 10))
$pc = @{ schemaVersion = 1; config = @{
    providerOrder        = @('relay')
    providerConfigRules  = @{ providerRules = @(@{ providerId = 'relay'; providerName = 'relay'; config = @{
            group = 'standard-personal'; access = @{ type = 'api-key'; apiKey = 'the-relay-adds-the-key' }
            api = @{ type = 'openai-chat-completions'; baseUrl = "http://127.0.0.1:$Port/v1" }
            personalModelIds = @($Model); modelOrder = @($Model) } }) }
    modelConfigRules     = @{ providerModelRules = @(@{ providerId = 'relay'; modelId = $Model; config = @{ enabled = $true; properties = @{ contextWindow = 1000000 }; optionSpecs = @{ maxOutputTokens = @{ max = 65536 } } } }); manualProviderModelRules = @() }
    defaultModelSelection = @{ providerId = 'relay'; modelId = $Model } } }
[IO.File]::WriteAllText((Join-Path $Root 'provider_config.json'), ($pc | ConvertTo-Json -Depth 12))
$p = Join-Path $Root "proj-$Label"
if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Recurse -Force }
New-Item -ItemType Directory -Force $p | Out-Null
Set-Location -LiteralPath $p
git init -q; git config user.email t@example.invalid; git config user.name t
if ($Hooks -eq 'project') { & $Exe init --claude } else { & $Exe init }
# init makes the canonical .saipen/ (format marker) since d7bf84ac9; older binaries make .saipen0/
$store = if (Test-Path -LiteralPath .saipen\format) { '.saipen' } elseif (Test-Path -LiteralPath .saipen0) { '.saipen0' } else { throw "saipen init made no store in $p" }
Add-Content -LiteralPath (Join-Path $store 'checks') 'python -m unittest -q' -Encoding utf8
if ($Tasks -eq '3') {
  & $Exe task add "calc add" --do "calc.py: add(a, b) returns a + b"
  & $Exe task add "calc mul" --do "calc.py: mul(a, b) returns a * b"
  & $Exe task add "calc tests" --do "test_calc.py: unittest tests for add and mul; python -m unittest -q passes" --after T1 --after T2
} else {
  $end = ' When this task is done, end your turn with a one-line report; do not start another task in the same turn.'
  & $Exe task add "calc add" --do ("calc.py: add(a, b) returns a + b." + $end)
  & $Exe task add "calc sub" --do ("calc.py: sub(a, b) returns a - b." + $end)
  & $Exe task add "calc mul" --do ("calc.py: mul(a, b) returns a * b." + $end)
  & $Exe task add "calc div" --do ("calc.py: div(a, b) returns a / b and raises ValueError when b == 0." + $end)
  & $Exe task add "calc tests" --do ("test_calc.py: unittest tests for add, sub, mul and div (including the ValueError); python -m unittest -q passes." + $end) --after T1 --after T2 --after T3 --after T4
}
"project: $p (hooks: $Hooks)"
