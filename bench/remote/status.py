"""Prints '<goal status> <inbox count>' for a test machine project. Usage: status.py <remote project>"""
import json, sys, dshost
code, out = dshost.remote(dshost.HOST, f"Set-Location -LiteralPath '{sys.argv[1]}'; & \"$env:USERPROFILE\\.cargo\\bin\\saipen.exe\" json")
try:
    d = json.loads(out[out.index("{"):])
    print((d["goal"] or {}).get("status"), len(d["inbox"]["pending"]) + len(d["inbox"]["taken"]))
except ValueError:
    print("unknown", "?")
