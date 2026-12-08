"""The pinned OpenWebUI generator is ast-extracted, not imported.

If the submodule moves, the functions extracted by owuinc/schema_introspect.py
may behave differently in ways the contract tests never exercise. This guard
turns that into a deliberate step: review, then update the hash below.
"""

import hashlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLS_PY = (
    ROOT
    / "third_party"
    / "open-webui"
    / "backend"
    / "open_webui"
    / "utils"
    / "tools.py"
)

# sha256 of the pinned generator, reviewed against the owuinc 4.2.2 surface.
REVIEWED_SHA256 = "751081fc53fb4de839e4a9cde09eec9c8b1846469f0a7747facde8eedf88b095"


@pytest.mark.skipif(
    not TOOLS_PY.exists(), reason="third_party/open-webui is not initialised"
)
def test_pinned_generator_is_the_reviewed_one():
    digest = hashlib.sha256(TOOLS_PY.read_bytes()).hexdigest()
    assert digest == REVIEWED_SHA256, (
        "third_party/open-webui moved. Review owuinc/schema_introspect.py — the "
        "NEEDED list and the assumptions baked into load_pinned() — then update "
        f"REVIEWED_SHA256. Current digest: {digest}"
    )
