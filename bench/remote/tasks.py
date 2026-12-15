"""Prints the registered tasks of a test machine project on one line. Usage: tasks.py <remote project>"""
import sys, dshost
code, out = dshost.remote(dshost.HOST, f"Set-Location -LiteralPath '{sys.argv[1]}'; & \"$env:USERPROFILE\\.cargo\\bin\\saipen.exe\" task list --all")
print(" | ".join(l.split(" | ")[0] for l in out.strip().splitlines()) or "(none)")
