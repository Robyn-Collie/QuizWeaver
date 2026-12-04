"""Dataclass <-> JSON: strict parsing, plain-data output, and JSON Schema.

The REST API's OpenAPI document (ADR 0006) and, later, the MCP tool schemas
(feature 6) are generated from the service request and result dataclasses by
``json_schema()``, so the contract cannot drift from the code.

Constraints live in field metadata, built with ``meta()``:

    num_questions: int = field(default=10, metadata=meta("How many questions", minimum=1, maximum=100))
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import math
import types
import typing
from collections.abc import Mapping
from typing import Any, Literal, TypeVar, Union

from src.services.errors import invalid

_CONSTRAINTS = ("minimum", "maximum", "min_length", "max_length", "max_items")

JsonObject = dict[str, Any]
T = TypeVar("T")


def meta(description: str = "", **constraints: Any) -> JsonObject:
    """Field metadata: a description plus optional JSON Schema constraints."""
    unknown = set(constraints) - set(_CONSTRAINTS)
    if unknown:
        raise ValueError(f"Unknown constraint(s): {', '.join(sorted(unknown))}")
    return {"description": description, **constraints}


def _hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


def _fields(cls: type) -> tuple[dataclasses.Field[Any], ...]:
    return dataclasses.fields(cls)


def _is_optional(tp: Any) -> tuple[bool, Any]:
    origin = typing.get_origin(tp)
    if origin is Union or (hasattr(types, "UnionType") and origin is types.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(args) != len(typing.get_args(tp)):
            return True, args[0] if len(args) == 1 else Union[tuple(args)]  # noqa: UP007 -- built at runtime from a tuple; X | Y needs two operands
    return False, tp


# --- JSON Schema ------------------------------------------------------------------


def _type_schema(tp: Any, components: JsonObject) -> JsonObject:
    optional, inner = _is_optional(tp)
    if optional:
        return {"anyOf": [_type_schema(inner, components), {"type": "null"}]}
    origin = typing.get_origin(tp)
    if tp is str:
        return {"type": "string"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is bytes:
        return {"type": "string", "contentEncoding": "base64"}
    if tp is _dt.datetime:
        return {"type": "string", "format": "date-time"}
    if tp is Any:
        return {}
    if origin is Literal:
        values = list(typing.get_args(tp))
        return {"type": "string", "enum": values} if all(isinstance(v, str) for v in values) else {"enum": values}
    if origin is list:
        (item,) = typing.get_args(tp) or (Any,)
        return {"type": "array", "items": _type_schema(item, components)}
    if origin is dict or tp is dict:
        args = typing.get_args(tp)
        value = args[1] if len(args) == 2 else Any
        schema: JsonObject = {"type": "object"}
        value_schema = _type_schema(value, components)
        if value_schema:
            schema["additionalProperties"] = value_schema
        return schema
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        add_component(tp, components)
        return {"$ref": f"#/components/schemas/{tp.__name__}"}
    raise TypeError(f"No JSON Schema mapping for {tp!r}")


def _field_schema(f: dataclasses.Field[Any], tp: Any, components: JsonObject) -> JsonObject:
    schema = _type_schema(tp, components)
    md: Mapping[str, Any] = f.metadata or {}
    target = schema["anyOf"][0] if "anyOf" in schema else schema
    for key, json_key in (
        ("minimum", "minimum"),
        ("maximum", "maximum"),
        ("min_length", "minLength"),
        ("max_length", "maxLength"),
        ("max_items", "maxItems"),
    ):
        if key in md:
            target[json_key] = md[key]
    if md.get("description"):
        schema["description"] = md["description"]
    if f.default is not dataclasses.MISSING and isinstance(f.default, (str, int, float, bool, type(None))):
        schema["default"] = f.default
    elif f.default_factory is not dataclasses.MISSING:
        schema["default"] = f.default_factory()
    return schema


def add_component(cls: type, components: JsonObject) -> None:
    name = cls.__name__
    if name in components:
        return
    components[name] = {}  # placeholder stops recursion
    hints = _hints(cls)
    props: JsonObject = {}
    required: list[str] = []
    for f in dataclasses.fields(cls):
        props[f.name] = _field_schema(f, hints[f.name], components)
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            required.append(f.name)
    schema: JsonObject = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    doc = (cls.__doc__ or "").strip()
    if doc and not doc.startswith(f"{name}("):
        schema["description"] = doc.splitlines()[0]
    components[name] = schema


def json_schema(cls: type) -> JsonObject:
    """JSON Schema for one dataclass, with nested dataclasses under ``$defs``."""
    import json

    components: JsonObject = {}
    add_component(cls, components)
    root = dict(components.pop(cls.__name__))
    if components:
        root["$defs"] = components
    rewritten: JsonObject = json.loads(json.dumps(root).replace("#/components/schemas/", "#/$defs/"))
    return rewritten


# --- Parsing ----------------------------------------------------------------------


def _coerce(value: Any, tp: Any, path: str) -> Any:
    optional, inner = _is_optional(tp)
    if value is None:
        if optional:
            return None
        raise invalid(f"'{path}' must not be null.")
    tp = inner
    origin = typing.get_origin(tp)
    if tp is Any:
        return value
    if tp is bool:
        if isinstance(value, bool):
            return value
        raise invalid(f"'{path}' must be true or false.")
    if tp is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise invalid(f"'{path}' must be a whole number.")
    if tp is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
        raise invalid(f"'{path}' must be a finite number.")
    if tp is str:
        if isinstance(value, str):
            return value
        raise invalid(f"'{path}' must be text.")
    if origin is Literal:
        allowed = typing.get_args(tp)
        if value in allowed:
            return value
        raise invalid(f"'{path}' must be one of: {', '.join(map(str, allowed))}.")
    if origin is list:
        if not isinstance(value, list):
            raise invalid(f"'{path}' must be a list.")
        (item,) = typing.get_args(tp) or (Any,)
        return [_coerce(v, item, f"{path}[{i}]") for i, v in enumerate(value)]
    if origin is dict or tp is dict:
        if not isinstance(value, dict):
            raise invalid(f"'{path}' must be an object.")
        args = typing.get_args(tp)
        vt = args[1] if len(args) == 2 else Any
        return {str(k): _coerce(v, vt, f"{path}.{k}") for k, v in value.items()}
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        return from_dict(tp, value, path)
    raise invalid(f"'{path}' has an unsupported type.")


def _check_constraints(value: Any, md: Mapping[str, Any], path: str) -> None:
    if value is None:
        return
    if "minimum" in md and value < md["minimum"]:
        raise invalid(f"'{path}' must be at least {md['minimum']}.")
    if "maximum" in md and value > md["maximum"]:
        raise invalid(f"'{path}' must be at most {md['maximum']}.")
    if "min_length" in md and len(value) < md["min_length"]:
        raise invalid(f"'{path}' must be at least {md['min_length']} characters.")
    if "max_length" in md and len(value) > md["max_length"]:
        raise invalid(f"'{path}' must be at most {md['max_length']} characters.")
    if "max_items" in md and len(value) > md["max_items"]:
        raise invalid(f"'{path}' may have at most {md['max_items']} items.")


def from_dict(cls: type[T], data: Any, path: str = "body") -> T:
    """Build ``cls`` from untrusted JSON-like data, or raise ``ServiceError(invalid_request)``.

    Unknown fields are refused so a typo is not silently ignored.
    """
    if not isinstance(data, dict):
        raise invalid(f"'{path}' must be a JSON object.")
    hints = _hints(cls)
    names = {f.name for f in _fields(cls)}
    unknown = sorted(set(data) - names)
    if unknown:
        raise invalid(f"Unknown field(s) in {path}: {', '.join(unknown)}.")
    kwargs: dict[str, Any] = {}
    for f in _fields(cls):
        fpath = f.name if path == "body" else f"{path}.{f.name}"
        if f.name not in data:
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise invalid(f"'{fpath}' is required.")
            continue
        value = _coerce(data[f.name], hints[f.name], fpath)
        _check_constraints(value, f.metadata or {}, fpath)
        kwargs[f.name] = value
    return cls(**kwargs)


# --- Output -----------------------------------------------------------------------


def to_jsonable(obj: Any) -> Any:
    """Plain JSON data from a result dataclass (datetimes become ISO 8601 text)."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, _dt.datetime):
        return obj.isoformat()
    if isinstance(obj, _dt.date):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray)):
        import base64

        return base64.b64encode(bytes(obj)).decode("ascii")
    return obj
