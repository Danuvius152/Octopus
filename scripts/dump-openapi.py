#!/usr/bin/env python3
"""Dump the FastAPI app's OpenAPI schema to stdout as JSON.

Used by `bun run generate:contracts` in web/ to regenerate
`web/src/api/contracts.ts` whenever a server route or pydantic model
changes. Run from the repo root:

  .venv/bin/python scripts/dump-openapi.py > openapi.json

Doesn't trigger the FastAPI lifespan (DB init, scheduler startup, etc.);
just walks the registered routes.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, get_args

# Allow `from server import ...` whether we're invoked from repo root,
# from web/, or anywhere else.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.main import app  # noqa: E402
from server.models import RuntimeMessageKind  # noqa: E402


def _project_legacy_message_for_typescript(openapi: dict[str, Any]) -> None:
    schemas = openapi["components"]["schemas"]
    legacy = schemas["LegacyMessageContent"]
    nonterminal_kinds = [kind for kind in get_args(RuntimeMessageKind) if kind not in {"result", "tool_patch"}]
    # TypeScript cannot subtract reserved literals from string. The API
    # wrapper's guard checks them before narrowing an unknown legacy kind.
    # The phantom property is used only in generated types.
    schemas["LegacyNonterminalMessageKind"] = {"anyOf": [
        {"type": "string", "enum": nonterminal_kinds},
        {"allOf": [
            {"type": "string"},
            {"type": "object", "required": ["__legacyNonterminalKind"],
             "properties": {"__legacyNonterminalKind": {"type": "boolean", "const": True}}},
        ]},
    ]}
    non_object = [{"type": ["string", "number", "boolean", "null"]}, {"type": "array", "items": {}}]
    unversioned_answer = {"anyOf": [*non_object, {
        "type": "object", "properties": {"version": False}, "additionalProperties": True,
    }]}
    unversioned_body = {"anyOf": [*non_object, {
        "type": "object", "properties": {"final_answer": unversioned_answer}, "additionalProperties": True,
    }]}
    legacy["allOf"] = [{"anyOf": [
        {"type": "object", "required": ["type"], "properties": {
            "type": {"$ref": "#/components/schemas/LegacyNonterminalMessageKind"},
        }},
        {"type": "object", "required": ["type"], "properties": {
            "type": {"type": "string", "const": "result"}, "content": unversioned_body,
        }},
    ]}]


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--typescript", action="store_true", help="Project the schema for the checked-in TypeScript types.")
args = parser.parse_args()

schema = app.openapi()
if args.typescript:
    _project_legacy_message_for_typescript(schema)
json.dump(schema, sys.stdout, indent=2)
sys.stdout.write("\n")
