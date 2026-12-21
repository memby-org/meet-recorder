"""Writes the call-audio helper's Swift source and Info.plist (kept inside meet.py) to build/."""
from pathlib import Path
src = Path("meet.py").read_text()
ns = {}
exec(src[src.index("TAP_SWIFT = "):src.index("TAP = {")], ns)
Path("build").mkdir(exist_ok=True)
Path("build/main.swift").write_text(ns["TAP_SWIFT"])
Path("build/Info.plist").write_text(ns["TAP_PLIST"])
