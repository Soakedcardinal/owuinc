"""Introspect the model-facing tool schema without importing open_webui.

The pinned owui v0.13.5 schema-gen functions are ast-extracted from the
third_party/open-webui submodule (module imports never run), so only
pydantic + langchain_core + stdlib are needed. Shared by the schema
contract tests and scripts/dump_tool_schemas.py.
"""

import ast
import importlib.util
import json
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PINNED_TOOLS_PY = (
    ROOT
    / "third_party"
    / "open-webui"
    / "backend"
    / "open_webui"
    / "utils"
    / "tools.py"
)
OWUINC_PY = ROOT / "owuinc" / "owuinc.py"

# Functions ast-extracted from the pinned source (module imports never run,
# so no open_webui/fastapi dependency — only pydantic + stdlib).
NEEDED = [
    "parse_description",
    "parse_docstring",
    "convert_function_to_pydantic_model",
    "clean_properties",
    "clean_openai_tool_schema",
    "get_functions_from_tool",
]

_pinned = None


def load_pinned():
    """Ast-extract the pinned owui generator into a synthetic module (cached)."""
    global _pinned
    if _pinned is not None:
        return _pinned
    from pydantic import BaseModel, Field, create_model

    src = PINNED_TOOLS_PY.read_text()
    tree = ast.parse(src)
    mod = types.ModuleType("pinned_owui_schema_utils")
    import copy
    import inspect
    import re
    import typing

    mod.re = re
    mod.inspect = inspect
    mod.copy = copy
    mod.typing = typing
    mod.BaseModel = BaseModel
    mod.Field = Field
    mod.create_model = create_model
    from typing import (
        Any,
        Callable,
        get_type_hints,
    )  # noqa: F401 — used by extracted bodies

    mod.Any = Any
    mod.Callable = Callable
    mod.get_type_hints = get_type_hints
    future = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in NEEDED:
            mod_node = ast.fix_missing_locations(ast.Module([future, node], []))
            exec(compile(mod_node, str(PINNED_TOOLS_PY), "exec"), mod.__dict__)
    missing = [n for n in NEEDED if not hasattr(mod, n)]
    assert not missing, f"pinned source lost functions: {missing}"
    _pinned = mod
    return mod


def spec_of(fn, pinned=None) -> dict:
    """Mirror owui's save-time get_tool_specs for one function (stage one)."""
    from langchain_core.utils.function_calling import convert_to_openai_function

    pinned = pinned or load_pinned()
    model = pinned.convert_function_to_pydantic_model(fn)
    spec = convert_to_openai_function(model)
    return pinned.clean_openai_tool_schema(spec)


def chat_strip(spec: dict) -> dict:
    """Mirror owui's chat-time get_tools post-processing (stage two)."""
    spec = json.loads(json.dumps(spec))  # deep copy
    if "parameters" in spec:
        for val in spec["parameters"].get("properties", {}).values():
            if val.get("type") == "str":
                val["type"] = "string"
        spec["parameters"]["properties"] = {
            key: val
            for key, val in spec["parameters"]["properties"].items()
            if not key.startswith("__")
        }
    return spec


def owuinc_tools_module():
    """Load the real owuinc.py tool module (same mechanism the tests use)."""
    spec = importlib.util.spec_from_file_location("owuinc_tool_module", OWUINC_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def wire_specs() -> dict:
    """Final chat-time schema per tool, keyed by name, in wire (alphabetical) order."""
    pinned = load_pinned()
    tools_mod = owuinc_tools_module()
    specs = {}
    for fn in pinned.get_functions_from_tool(tools_mod.Tools()):
        spec = chat_strip(spec_of(fn, pinned))
        specs[spec["name"]] = spec
    return dict(sorted(specs.items()))


def owuinc_version() -> str:
    import tomllib

    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def render_payload(specs=None) -> str:
    """The exact tools payload sent to the model — pure JSON, nothing else."""
    specs = wire_specs() if specs is None else specs
    tools = [{"type": "function", "function": spec} for spec in specs.values()]
    return json.dumps(tools, indent=2) + "\n"
