"""The frozen tool contract: validators for memory.schema.json definitions and the tools' input schemas.

Used by: service.py (request validation, tools/list), tests/test_tools.py (response validation)
Input schemas inline record.schema.json under $defs so each one is self-contained.
"""
import copy
import json

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from emeril_memory.store import PLUGIN

TOOLS_SCHEMA = json.loads((PLUGIN / "memory.schema.json").read_text())
RECORD_SCHEMA = json.loads((PLUGIN / "record.schema.json").read_text())
REGISTRY = Registry().with_resources(
    (s["$id"], Resource.from_contents(s)) for s in (TOOLS_SCHEMA, RECORD_SCHEMA)
)
TOOLS = ["memory_open", "memory_recall", "memory_peek", "memory_write", "memory_suppress", "memory_close"]


def validator(name):
    return Draft202012Validator({"$ref": f"{TOOLS_SCHEMA['$id']}#/$defs/{name}"}, registry=REGISTRY)


def _rewrite(node, fn):
    if isinstance(node, dict):
        return {k: (fn(v) if k == "$ref" else _rewrite(v, fn)) for k, v in node.items() if k != "examples"}
    if isinstance(node, list):
        return [_rewrite(v, fn) for v in node]
    return node


def input_schema(tool):
    record = _rewrite(copy.deepcopy(RECORD_SCHEMA), lambda r: r.replace("#/$defs/", "#/$defs/record_"))
    defs = {k: v for k, v in TOOLS_SCHEMA["$defs"].items() if not k.startswith("memory_")}
    defs |= {f"record_{k}": v for k, v in record.pop("$defs").items()}
    for k in ("$id", "$schema"):
        record.pop(k)
    defs["record"] = record
    req = _rewrite(TOOLS_SCHEMA["$defs"][f"{tool}_request"], lambda r: "#/$defs/record" if r == RECORD_SCHEMA["$id"] else r)
    return {**req, "$defs": defs}
