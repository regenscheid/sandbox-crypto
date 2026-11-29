# SPDX-License-Identifier: MIT
"""Where a value departs from a JSON schema: the check the text contracts make of an
example call in the platform's text against the schema the model is offered.

It covers the keywords the harness's tool schemas use: ``type``, ``properties``,
``required``, ``additionalProperties``, ``items``, ``enum``, ``const``, ``anyOf``,
``oneOf``, ``$ref`` into ``$defs``, and the bounds of strings, numbers and arrays. It is
no general validator: a keyword it does not know is a problem it reports, so a schema
that grows one is noticed rather than passed unread."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final, cast

ANNOTATIONS: Final = frozenset({"description", "title", "default", "format", "examples", "$defs"})
"""Keywords that describe a value without constraining it."""
KNOWN: Final = ANNOTATIONS | {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "anyOf",
    "oneOf",
    "$ref",
    "minLength",
    "maxLength",
    "pattern",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minItems",
    "maxItems",
    "uniqueItems",
}
_TYPES: Final[dict[str, tuple[type, ...]]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def problems(
    value: object, schema: Mapping[str, Any], defs: Mapping[str, Any] | None = None, at: str = "$"
) -> list[str]:
    """Each place where ``value`` departs from ``schema``, as ``path: what``; none when it
    conforms. ``defs`` are the definitions a ``$ref`` names, the root's ``$defs`` when not
    given."""
    known: Mapping[str, Any] = schema.get("$defs", {}) if defs is None else defs
    found = [f"{at}: the checker does not know {key}" for key in schema if key not in KNOWN]
    if "$ref" in schema:
        target = cast(dict[str, Any], known)[str(schema["$ref"]).rsplit("/", 1)[-1]]
        return found + problems(value, target, known, at)
    for key, needed in (("anyOf", 1), ("oneOf", 1)):
        if key in schema:
            options = cast(list[dict[str, Any]], schema[key])
            fitting = sum(not problems(value, option, known, at) for option in options)
            if fitting < needed or (key == "oneOf" and fitting > 1):
                found.append(f"{at}: {value!r} fits {fitting} of the {key} options")
    if "enum" in schema and value not in schema["enum"]:
        found.append(f"{at}: {value!r} is none of {schema['enum']}")
    if "const" in schema and value != schema["const"]:
        found.append(f"{at}: {value!r} is not {schema['const']!r}")
    kinds = schema.get("type")
    if kinds is not None:
        allowed = [kinds] if isinstance(kinds, str) else cast(list[str], kinds)
        if not any(_is(value, kind) for kind in allowed):
            return [*found, f"{at}: {value!r} is not {' or '.join(allowed)}"]
    if isinstance(value, dict):
        found += _object(cast(dict[str, object], value), schema, known, at)
    elif isinstance(value, list):
        found += _array(cast(list[object], value), schema, known, at)
    elif isinstance(value, str):
        found += _string(value, schema, at)
    elif isinstance(value, int | float) and not isinstance(value, bool):
        found += _number(value, schema, at)
    return found


def _is(value: object, kind: str) -> bool:
    if kind == "null":
        return value is None
    if isinstance(value, bool) and kind != "boolean":
        return False
    types = _TYPES.get(kind)
    return types is not None and isinstance(value, types)


def _object(
    value: dict[str, object], schema: Mapping[str, Any], defs: Mapping[str, Any], at: str
) -> list[str]:
    found = [f"{at}: missing {key}" for key in schema.get("required", ()) if key not in value]
    properties = cast(dict[str, Any], schema.get("properties", {}))
    extra = schema.get("additionalProperties", True)
    for key, item in value.items():
        if key in properties:
            found += problems(item, properties[key], defs, f"{at}.{key}")
        elif extra is False:
            found.append(f"{at}: no property {key}")
        elif isinstance(extra, dict):
            found += problems(item, cast(dict[str, Any], extra), defs, f"{at}.{key}")
    return found


def _array(
    value: list[object], schema: Mapping[str, Any], defs: Mapping[str, Any], at: str
) -> list[str]:
    found: list[str] = []
    if len(value) < schema.get("minItems", 0):
        found.append(f"{at}: fewer than {schema['minItems']} items")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        found.append(f"{at}: more than {schema['maxItems']} items")
    if schema.get("uniqueItems") and len({repr(item) for item in value}) < len(value):
        found.append(f"{at}: items repeat")
    items = cast(dict[str, Any] | None, schema.get("items"))
    if items is not None:
        for number, item in enumerate(value):
            found += problems(item, items, defs, f"{at}[{number}]")
    return found


def _string(value: str, schema: Mapping[str, Any], at: str) -> list[str]:
    found: list[str] = []
    if len(value) < schema.get("minLength", 0):
        found.append(f"{at}: shorter than {schema['minLength']} characters")
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        found.append(f"{at}: longer than {schema['maxLength']} characters")
    if "pattern" in schema and re.search(str(schema["pattern"]), value) is None:
        found.append(f"{at}: {value!r} does not match {schema['pattern']}")
    return found


def _number(value: float, schema: Mapping[str, Any], at: str) -> list[str]:
    found: list[str] = []
    if "minimum" in schema and value < schema["minimum"]:
        found.append(f"{at}: under {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        found.append(f"{at}: over {schema['maximum']}")
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        found.append(f"{at}: not over {schema['exclusiveMinimum']}")
    if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
        found.append(f"{at}: not under {schema['exclusiveMaximum']}")
    return found


def at_path(schema: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    """The sub-schema of an object's property path, through array items, references to the
    schema's ``$defs`` and the object branch of an ``anyOf`` (an optional model, an item
    given as text or as an object): ``("changes", "links")`` is the schema of one link of
    one change."""
    defs = cast(Mapping[str, Any], schema.get("$defs", {}))
    node: dict[str, Any] = dict(schema)
    for key in keys:
        node = _holder(node, defs)
        node = cast(dict[str, Any], node["properties"][key])
    while node.get("type") == "array" and "items" in node:
        node = cast(dict[str, Any], node["items"])
    return node


def _holder(node: dict[str, Any], defs: Mapping[str, Any]) -> dict[str, Any]:
    """The object schema ``node`` holds properties in: itself, its array's items, the
    definition it refers to, or the one branch of its ``anyOf`` that is an object."""
    while "properties" not in node:
        if "$ref" in node:
            node = dict(defs[str(node["$ref"]).rsplit("/", 1)[1]])
        elif node.get("type") == "array" and "items" in node:
            node = cast(dict[str, Any], node["items"])
        elif "anyOf" in node:
            (node,) = [
                held
                for branch in cast(list[dict[str, Any]], node["anyOf"])
                if "properties" in (held := _holder_or_none(dict(branch), defs))
            ]
        else:
            raise KeyError("properties")
    return node


def _holder_or_none(node: dict[str, Any], defs: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return _holder(node, defs)
    except KeyError:
        return {}
