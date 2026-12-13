"""JSON Schema draft-07 子集校验器（技术方案 §3.2 实现取舍：约 60 行、零依赖）。

切片归属：S0。

支持关键字（写死，超出即加载报错，防「schema 里悄悄用了没实现的关键字」）：
  type（string/integer/number/boolean/object/array/null，或列表）
  required / properties / items / enum / pattern
  format: date-time（委托 lib.clock）
  additionalProperties（bool 或子 schema）
用途：schemas/ 七份文件的**反向校验**——构造出的记录/清单/令牌必须过 schema
（记录形状由 dataclass/构造器保证，schema 是回归锚点，见 §3.2 R14）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

KNOWN_KEYWORDS = {
    "type", "required", "properties", "items", "enum", "pattern",
    "format", "additionalProperties", "description", "definitions", "$defs",
}

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "null": type(None),
}


def _type_ok(value: object, tname: str) -> bool:
    if tname == "boolean":
        return isinstance(value, bool)
    if tname == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if tname == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[tname])


class SchemaError(Exception):
    """schema 文件自身不合法（未知关键字、结构错误）。"""


def _check_node(schema: dict, value: object, path: str, errors: "list[str]") -> None:
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        for name in names:
            if name not in _TYPES and name not in ("boolean", "integer", "number"):
                raise SchemaError(f"{path}: unknown type {name!r}")
        if not any(_type_ok(value, n) for n in names):
            errors.append(f"{path}: type {names} expected, got {type(value).__name__}")
            return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in enum {schema['enum']}")
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: {value!r} does not match {schema['pattern']!r}")
        if schema.get("format") == "date-time":
            from lib.clock import is_iso_datetime
            if not is_iso_datetime(value):
                errors.append(f"{path}: not an ISO8601 timezone-aware datetime: {value!r}")
    if isinstance(value, dict):
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{path}: missing required key {req!r}")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                _check_node(props[k], v, f"{path}.{k}", errors)
            elif extra is False:
                errors.append(f"{path}: additional property {k!r} not allowed")
            elif isinstance(extra, dict):
                _check_node(extra, v, f"{path}.{k}", errors)
    if isinstance(value, list) and "items" in schema:
        items = schema["items"]
        for i, v in enumerate(value):
            _check_node(items, v, f"{path}[{i}]", errors)


def validate(schema: dict, value: object) -> "list[str]":
    """返回错误列表；空列表 = 合法。schema 自身引用未支持关键字时抛 SchemaError。"""
    errors: "list[str]" = []
    _check_node(schema, value, "$", errors)
    return errors


def is_valid(schema: dict, value: object) -> bool:
    return not validate(schema, value)


def _assert_known_keywords(node: object, where: str) -> None:
    if isinstance(node, dict):
        unknown = set(node) - KNOWN_KEYWORDS
        if unknown:
            raise SchemaError(f"{where}: unsupported keywords {sorted(unknown)}")
        for k, v in node.items():
            if k in ("properties", "definitions", "$defs"):
                for sub in (v or {}).values():
                    _assert_known_keywords(sub, where)
            elif k in ("items", "additionalProperties") and isinstance(v, dict):
                _assert_known_keywords(v, where)
            elif k == "pattern" and isinstance(v, str):
                re.compile(v)  # bad regex fails at load, not mid-validate


def load_schema(path: Path) -> dict:
    """加载并自检 schema 文件（S0 判据 3：七份均能被校验器加载）。"""
    with open(path, "r", encoding="utf-8") as fh:
        schema = json.load(fh)
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: top level must be an object")
    _assert_known_keywords(schema, str(path))
    return schema
