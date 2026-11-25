"""Validate the memory schemas and their examples.

Used by: CI and by hand
  python3 check_schemas.py [schema_dir]
Checks each schema against the draft 2020-12 metaschema, then every examples
entry against its schema. Exits 0 when all pass, 1 naming each failure.
"""
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

DEFAULT_DIR = Path(__file__).resolve().parent.parent


def main(argv) -> int:
    root = Path(argv[1]) if len(argv) > 1 else DEFAULT_DIR
    record = json.loads((root / "record.schema.json").read_text())
    memory = json.loads((root / "memory.schema.json").read_text())
    registry = Registry().with_resources(
        [(s["$id"], Resource.from_contents(s)) for s in (record, memory)]
    )
    failures = []
    records = 0
    tools = 0

    for name, schema in (("record.schema.json", record), ("memory.schema.json", memory)):
        for err in Draft202012Validator(Draft202012Validator.META_SCHEMA).iter_errors(schema):
            failures.append(f"{name}: metaschema: {err.message}")

    # -- each example is checked against the schema that holds it
    for i, example in enumerate(record.get("examples", [])):
        validator = Draft202012Validator(record, registry=registry)
        label = f"record.schema.json: examples[{i}] ({example.get('id', '?')})"
        errs = list(validator.iter_errors(example))
        failures += [f"{label}: {e.message}" for e in errs]
        records += 1

    for def_name, definition in memory.get("$defs", {}).items():
        for i, example in enumerate(definition.get("examples", [])):
            validator = Draft202012Validator(
                {"$ref": f"urn:emeril:memory:tools#/$defs/{def_name}"}, registry=registry
            )
            errs = list(validator.iter_errors(example))
            failures += [f"memory.schema.json: {def_name} examples[{i}]: {e.message}" for e in errs]
            tools += 1

    for line in failures:
        print(f"FAIL {line}", file=sys.stderr)
    if failures:
        return 1
    print(f"ok: {records} record examples, {tools} tool examples validated")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
