"""Schema-contract tests: pin EXACTLY what owui sends to the model.

Two layers:

1. Generator rules — the real v0.14.0 schema-gen functions are ast-extracted
   from the pinned submodule source (no open_webui import needed) and probed
   with synthetic tools. Each test documents one rule of what reaches the model.
2. Surface tests — the real owuinc.py Tools class is spec-generated and
   guarded by an allowlist + description coverage + a token budget.

The wire truth lives in two stages (see docs/ext/schema-generation.md):
save-time `get_tool_specs` freezes specs into the DB `tool.specs` column;
chat-time `get_tools` strips `__`-prefixed properties and patches
`type: 'str' -> 'string'` from legacy saves. These tests cover stage one;
stage two is covered by the strip/patch emulation below.
"""

import importlib.util
import json
from pathlib import Path

import pytest
from pydantic import Field

ROOT = Path(__file__).resolve().parents[2]


def _load_introspect():
    # The pinned-generator helpers live in owuinc/schema_introspect.py, shared
    # with scripts/dump_tool_schemas.py. Loaded by file path so tests never
    # depend on package install state.
    spec = importlib.util.spec_from_file_location(
        "owuinc_schema_introspect", ROOT / "owuinc" / "schema_introspect.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_si = _load_introspect()
load_pinned = _si.load_pinned
spec_of = _si.spec_of
chat_strip = _si.chat_strip


@pytest.fixture(scope="module")
def pinned():
    return load_pinned()


# ---------------------------------------------------------------------------
# 1. Generator rules (what reaches the model, and what never does)
# ---------------------------------------------------------------------------


class TestGeneratorRules:
    def test_private_methods_hidden(self, pinned):
        class Tools:
            async def _helper(self):
                """internal"""

            async def public_tool(self):
                """visible"""

        names = [f.__name__ for f in pinned.get_functions_from_tool(Tools)]
        assert names == ["public_tool"]

    def test_field_description_preserved(self, pinned):
        """A pydantic Field(...) instance used as a signature default IS the
        field definition — its description DOES reach the model. This is the
        one place parameter docs can live outside the docstring."""

        class Tools:
            async def get(
                self,
                ticker: str = Field(
                    default="^GSPC", description="TICKER-DOCS-REACH-MODEL"
                ),
            ):
                """desc"""

        (tool,) = pinned.get_functions_from_tool(Tools())
        prop = spec_of(tool, pinned)["parameters"]["properties"]["ticker"]
        assert prop == {
            "default": "^GSPC",
            "type": "string",
            "description": "TICKER-DOCS-REACH-MODEL",
        }

    def test_param_doc_from_docstring(self, pinned):
        """Only reST :param name: lines become parameter descriptions."""

        class Tools:
            async def read(self, path: str, limit: int | None = None):
                """Reads.

                :param path: The file to read.
                :param limit: Maximum lines.
                    Continuation lines belong to the same param.
                """

        (tool,) = pinned.get_functions_from_tool(Tools())
        spec = spec_of(tool, pinned)
        props = spec["parameters"]["properties"]
        assert props["path"]["description"] == "The file to read."
        assert "Continuation lines" in props["limit"]["description"]
        assert "required" in spec["parameters"] and spec["parameters"]["required"] == [
            "path"
        ]

    def test_dunder_params_dropped_by_pydantic(self, pinned):
        """Pydantic v2 silently drops `__`-prefixed fields at build time, so
        dunders never reach the saved spec. The chat loop still strips
        `__`-prefixed properties as a belt-and-braces guard for legacy saves."""

        class Tools:
            async def act(self, __user__: dict = {}, x: int = 5):
                """desc"""

        (tool,) = pinned.get_functions_from_tool(Tools())
        spec = spec_of(tool, pinned)
        assert "__user__" not in spec["parameters"]["properties"]
        assert chat_strip(spec)["parameters"]["properties"] == {
            "x": {"default": 5, "type": "integer"}
        }

    def test_optional_collapses_and_none_default_dropped(self, pinned):
        class Tools:
            async def act(self, count: int | None = None):
                """desc"""

        (tool,) = pinned.get_functions_from_tool(Tools())
        prop = spec_of(tool, pinned)["parameters"]["properties"]["count"]
        assert prop == {"type": "integer"}

    def test_typeless_param_becomes_string(self, pinned):
        class Tools:
            async def act(self, mystery):
                """desc"""

        (tool,) = pinned.get_functions_from_tool(Tools())
        prop = spec_of(tool, pinned)["parameters"]["properties"]["mystery"]
        assert prop == {"type": "string"}

    def test_return_never_sent(self, pinned):
        class Tools:
            async def act(self):
                """First line is the description.
                :return: never reaches the model
                """

        (tool,) = pinned.get_functions_from_tool(Tools())
        assert "never reaches" not in json.dumps(spec_of(tool, pinned))

    def test_google_style_args_is_a_pitfall(self, pinned):
        """Google-style `Args:` blocks produce NO param descriptions —
        the whole block lands inside the tool description instead."""

        class Tools:
            async def act(self, path: str):
                """Does a thing.

                Args:
                    path: this is NOT a param description
                """

        (tool,) = pinned.get_functions_from_tool(Tools())
        spec = spec_of(tool, pinned)
        assert "NOT a param description" not in spec["parameters"]["properties"][
            "path"
        ].get("description", "")
        assert "NOT a param description" in spec["description"]

    def test_legacy_str_type_patched_at_chat_time(self, pinned):
        """Saved specs can carry type 'str'; get_tools patches it to 'string'."""

        spec = {"parameters": {"properties": {"x": {"type": "str"}}, "required": []}}
        assert chat_strip(spec)["parameters"]["properties"]["x"] == {"type": "string"}


# ---------------------------------------------------------------------------
# 2. Surface tests on the real owuinc.py Tools class
# ---------------------------------------------------------------------------


def _load_owuinc_tools():
    spec = importlib.util.spec_from_file_location(
        "owuinc_tool_module", ROOT / "owuinc" / "owuinc.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The exact tool surface the model may see. A method that joins or leaves this
# list is a deliberate surface decision — update this allowlist in the same
# commit that changes it.
OWUINC_TOOL_ALLOWLIST = [
    "calendars",
    "task_lists",
    "mkdir",
    "ls",
    "find",
    "grep",
    "write",
    "cat",
    "append",
    "edit",
    "rm",
    "mv",
    "cp",
    "stat",
    "tasks",
    "add_task",
    "edit_task",
    "complete_task",
    "delete_task",
    "create_calendar_event",
    "edit_calendar_event",
    "calendar_events",
    "delete_calendar_event",
]

# Rough spec-size budget: catches accidental surface/docstring growth.
OWUINC_SPEC_CHAR_BUDGET = 9500


class TestOwuincSurface:
    @pytest.fixture(scope="class")
    def tools(self):
        return _load_owuinc_tools()

    @pytest.fixture(scope="class")
    def specs(self, tools, pinned):
        return [spec_of(f, pinned) for f in pinned.get_functions_from_tool(tools.Tools)]

    def test_allowlist(self, pinned, tools):
        names = [f.__name__ for f in pinned.get_functions_from_tool(tools.Tools)]
        # dir() order is alphabetical — that is the order the model receives.
        assert names == sorted(OWUINC_TOOL_ALLOWLIST)

    def test_every_tool_has_description(self, specs):
        empty = [s["function"]["name"] for s in specs if not s["description"].strip()]
        assert empty == [], f"tools without description: {empty}"

    def test_specs_stay_lean(self, specs):
        total = sum(len(json.dumps(s)) for s in specs)
        assert (
            total <= OWUINC_SPEC_CHAR_BUDGET
        ), f"tool spec surface grew: {total} chars > budget {OWUINC_SPEC_CHAR_BUDGET}"
