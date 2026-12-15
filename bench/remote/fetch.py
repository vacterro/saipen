"""Copies a test machine project here for verify.py. Usage: fetch.py <remote project> <local dir (recreated)>"""
import pathlib, shutil, subprocess, sys, zipfile, dshost
remote, local = sys.argv[1], pathlib.Path(sys.argv[2])
code, out = dshost.remote(dshost.HOST, f"""$z = Join-Path $env:TEMP 'saipen-fetch.zip'
Remove-Item $z -ErrorAction SilentlyContinue
Compress-Archive -Path (Join-Path '{remote}' '*') -DestinationPath $z
$z""")
zpath = out.strip().splitlines()[-1]
shutil.rmtree(local, ignore_errors=True)
local.mkdir(parents=True)
key = ["-i", dshost.SSH_KEY] if dshost.SSH_KEY else []
subprocess.run(["scp", "-q", *key, f"{dshost.HOST}:{zpath.replace(chr(92), '/')}", str(local / "p.zip")], check=True)
with zipfile.ZipFile(local / "p.zip") as z:
    for i in z.infolist():
        name = i.filename.replace("\\", "/")
        if name.endswith("/"):
            continue
        p = local / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(z.read(i))
(local / "p.zip").unlink()
print("fetched", sum(1 for _ in local.rglob("*")), "entries")
