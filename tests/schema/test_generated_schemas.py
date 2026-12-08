"""The committed generated-schema payload must match a fresh generation."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_introspect():
    spec = importlib.util.spec_from_file_location(
        "owuinc_schema_introspect", ROOT / "owuinc" / "schema_introspect.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_si = _load_introspect()


def test_committed_schemas_are_current():
    fresh = _si.render_payload()
    committed = (ROOT / "docs" / "generated" / "tool-schemas.json").read_text()
    assert committed == fresh, (
        "docs/generated/tool-schemas.json is stale — run "
        "scripts/dump_tool_schemas.py and commit the result"
    )
