#!/usr/bin/env python3
"""Portable compatibility entry point for the canonical Home Assistant bridge."""
from pathlib import Path as _Path
_entry = _Path(__file__).resolve()
_root = _entry.parents[1] if _entry.parent.name == "tools" else _entry.parents[2]
_source = _root / "bridges/home-assistant/home-assistant-bridge.py"
exec(compile(_source.read_bytes(), str(_source), "exec"), globals())
