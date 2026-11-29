"""Home Energy Management System (HEMS) Home Assistant App."""
from __future__ import annotations

import re
from pathlib import Path


def _read_version() -> str:
    cfg_path = Path(__file__).resolve().parent.parent / "config.yaml"
    try:
        text = cfg_path.read_text(encoding="utf-8")
        m = re.search(r'^version:\s*["\']?([^"\'\r\n]+)["\']?', text, re.MULTILINE)
        if m:
            return m.group(1).strip()
    except OSError:
        pass
    return "0.0.0"


__version__ = _read_version()
