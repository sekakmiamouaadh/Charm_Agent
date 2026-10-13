#!/usr/bin/env python3
"""Discover all agent and account regressions, independent of the working directory."""
import os, subprocess, sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
labels=[]
for app in ("charm","accounts"):
 for path in sorted((root/"backend/apps"/app).rglob("test_*.py")):
  labels.append(".".join(path.relative_to(root/"backend").with_suffix("").parts))
 legacy=root/"backend/apps"/app/"tests.py"
 if legacy.exists():labels.append("apps."+app+".tests")
raise SystemExit(subprocess.call([sys.executable,str(root/"backend/manage.py"),"test",*(sys.argv[1:] or labels),"--settings=config.settings.test","--noinput"],cwd=root))
