"""Creates a fresh test project on the test machine. Usage: setup_proj.py <remote project dir>"""
import sys, dshost
proj = sys.argv[1]
code, out = dshost.remote(dshost.HOST, f"""
$env:PATH = [Environment]::GetEnvironmentVariable('PATH','Machine') + ';' + [Environment]::GetEnvironmentVariable('PATH','User')
$p = '{proj}'
if (Test-Path -LiteralPath $p) {{ Remove-Item -LiteralPath $p -Recurse -Force }}
New-Item -ItemType Directory -Force -Path $p | Out-Null
Set-Location -LiteralPath $p
git init -q; git config user.email t@example.invalid; git config user.name t
& {dshost.EXE} init
$store = if (Test-Path -LiteralPath .saipen\\format) {{ '.saipen' }} else {{ '.saipen0' }}
Add-Content -LiteralPath (Join-Path $store 'checks') 'python -m unittest -q' -Encoding utf8
"cwd: $((Get-Location).Path)"
""")
print(code, out)
