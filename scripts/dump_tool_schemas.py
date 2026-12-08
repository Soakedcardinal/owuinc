#!/usr/bin/env python3
"""Dump the exact tools payload sent to the model to docs/generated/tool-schemas.json.

Run from the repo root: python scripts/dump_tool_schemas.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from owuinc.schema_introspect import render_payload  # noqa: E402

out = ROOT / "docs" / "generated" / "tool-schemas.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(render_payload())
print(f"wrote {out.relative_to(ROOT)} ({out.stat().st_size} bytes)")
