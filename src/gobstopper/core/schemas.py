"""Shared JSON Schema 2020-12 engine for Gobstopper OpenAPI 3.1/3.2 and MCP.

Unifies Python type introspection across:
- ``msgspec.Struct`` (via native C ``msgspec.json.schema_components`` with full
  ``msgspec.Meta``, ``rename``, ``tag`` discriminated unions, ``UNSET``, and recursion)
- ``dataclasses.dataclass``
- ``typing.TypedDict`` (including ``Required`` / ``NotRequired``)
- ``Enum`` / ``StrEnum`` / ``IntEnum`` and ``Literal``
- Standard library primitives (``datetime``, ``date``, ``time``, ``timedelta``,
  ``UUID``, ``Decimal``, ``Path``, ``IPv4Address``, ``IPv6Address``, ``bytes``,
  ``set``, ``frozenset``, ``tuple`` with JSON Schema 2020-12 ``prefixItems``)
- ``typing.Annotated`` (extracting ``msgspec.Meta``, Gobstopper ``Param``, and strings)
- Optional Pydantic v2 models (via ``model_json_schema``)
- Cycle-safe recursive models (never hits ``RecursionError``)
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import inspect
import ipaddress
import pathlib
import re
import types
import typing
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any, get_args, get_origin, get_type_hints

import msgspec

from ..http.params import Param

_SIMPLE_PRIMITIVES: dict[Any, dict[str, Any]] = {
    str: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    bool: {"type": "boolean"},
    bytes: {"type": "string", "contentEncoding": "base64"},
    bytearray: {"type": "string", "contentEncoding": "base64"},
    type(None): {"type": "null"},
    datetime.datetime: {"type": "string", "format": "date-time"},
    datetime.date: {"type": "string", "format": "date"},
    datetime.time: {"type": "string", "format": "time"},
    datetime.timedelta: {"type": "string", "format": "duration"},
    uuid.UUID: {"type": "string", "format": "uuid"},
    decimal.Decimal: {"type": "string", "format": "decimal"},
    pathlib.Path: {"type": "string"},
    pathlib.PosixPath: {"type": "string"},
    pathlib.PurePath: {"type": "string"},
    ipaddress.IPv4Address: {"type": "string", "format": "ipv4"},
    ipaddress.IPv6Address: {"type": "string", "format": "ipv6"},
    ipaddress.IPv4Network: {"type": "string"},
    ipaddress.IPv6Network: {"type": "string"},
    re.Pattern: {"type": "string", "format": "regex"},
}

_REQUIRED_ORIGINS: tuple[Any, ...] = tuple(
    x
    for x in (getattr(typing, "Required", None), getattr(typing, "NotRequired", None))
    if x is not None
)


def _schema_hook(tp: type) -> dict[str, Any]:
    """Custom ``msgspec.json.schema_components`` hook for extra stdlib / Pydantic types."""
    if tp in _SIMPLE_PRIMITIVES:
        return dict(_SIMPLE_PRIMITIVES[tp])
    if hasattr(tp, "model_json_schema") and callable(tp.model_json_schema):
        return tp.model_json_schema()
    raise NotImplementedError(f"Unsupported type for msgspec schema_hook: {tp!r}")


def _json_safe_default(val: Any) -> tuple[bool, Any]:
    """Return ``(is_safe, serialized_value)`` for a Python default value."""
    if val is None or isinstance(val, str | int | float | bool):
        return True, val
    if isinstance(val, enum.Enum):
        return _json_safe_default(val.value)
    if val is msgspec.UNSET or val is dataclasses.MISSING:
        return False, None
    if isinstance(val, datetime.datetime | datetime.date | datetime.time):
        return True, val.isoformat()
    if isinstance(val, uuid.UUID | decimal.Decimal | pathlib.Path):
        return True, str(val)
    if isinstance(val, list | tuple):
        out = []
        for item in val:
            ok, conv = _json_safe_default(item)
            if not ok:
                return False, None
            out.append(conv)
        return True, out
    if isinstance(val, dict):
        out_d = {}
        for k, v in val.items():
            if not isinstance(k, str):
                return False, None
            ok, conv = _json_safe_default(v)
            if not ok:
                return False, None
            out_d[k] = conv
        return True, out_d
    try:
        msgspec.json.encode(val)
        return True, val
    except Exception:
        return False, None


def _apply_msgspec_meta(schema: dict[str, Any], meta: msgspec.Meta) -> dict[str, Any]:
    """Apply ``msgspec.Meta`` constraints onto a JSON Schema 2020-12 dict."""
    out = dict(schema)
    if meta.title is not None:
        out["title"] = meta.title
    if meta.description is not None:
        out["description"] = meta.description
    if meta.examples is not None:
        out["examples"] = list(meta.examples)
    if meta.gt is not None:
        out["exclusiveMinimum"] = meta.gt
    if meta.ge is not None:
        out["minimum"] = meta.ge
    if meta.lt is not None:
        out["exclusiveMaximum"] = meta.lt
    if meta.le is not None:
        out["maximum"] = meta.le
    if meta.multiple_of is not None:
        out["multipleOf"] = meta.multiple_of
    if meta.min_length is not None:
        key = "minItems" if out.get("type") == "array" else "minLength"
        out[key] = meta.min_length
    if meta.max_length is not None:
        key = "maxItems" if out.get("type") == "array" else "maxLength"
        out[key] = meta.max_length
    if meta.pattern is not None:
        out["pattern"] = meta.pattern
    if meta.extra_json_schema:
        out.update(meta.extra_json_schema)
    return out


def _enrich_datetime_formats(schema: Any, tp: Any) -> Any:
    """Ensure datetime.datetime fields carry ``format: date-time`` if omitted by msgspec."""
    if (
        tp is datetime.datetime
        and isinstance(schema, dict)
        and schema.get("type") == "string"
        and "format" not in schema
    ):
        out = dict(schema)
        out["format"] = "date-time"
        return out
    return schema


def parse_docstring_sections(doc: str | None) -> tuple[str, str, dict[str, str]]:
    """Parse ``(summary, description, param_descriptions)`` from a Python docstring.

    Supports Google-style ``Args:`` and Sphinx-style ``:param name:`` blocks.
    """
    if not doc:
        return "", "", {}
    cleaned = inspect.cleandoc(doc)
    lines = cleaned.splitlines()
    summary = lines[0].strip() if lines else ""
    param_docs: dict[str, str] = {}

    # Parse Sphinx :param name: desc (line-by-line avoids multiline regex backtracking)
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(":param") and ":" in stripped[6:]:
            rest = stripped[6:]
            if rest and rest[0] in (" ", "\t"):
                head, desc = rest.split(":", 1)
                param_name = head.strip()
                desc_text = desc.strip()
                if param_name.isidentifier() and desc_text:
                    param_docs[param_name] = desc_text

    # Parse Google-style Args: / Parameters: block
    in_args = False
    current_param: str | None = None
    desc_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped in ("Args:", "Arguments:", "Parameters:"):
            in_args = True
            current_param = None
            continue
        if in_args:
            if stripped in ("Returns:", "Raises:", "Yields:", "Examples:", "Example:", "Note:", "Notes:", "See Also:"):
                in_args = False
                current_param = None
                continue
            if line and line[0] in (" ", "\t") and ":" in stripped:
                head, desc = stripped.split(":", 1)
                name_part = head.split("(", 1)[0].strip()
                if name_part.isidentifier():
                    current_param = name_part
                    param_docs[current_param] = desc.strip()
                    continue
            if current_param and stripped:
                param_docs[current_param] = (param_docs[current_param] + " " + stripped).strip()
            continue
        if not stripped.startswith(":param") and not stripped.startswith(":return"):
            desc_lines.append(line)

    description = "\n".join(desc_lines).strip()
    return summary, description, param_docs


def unwrap_annotated(tp: Any) -> tuple[Any, tuple[Any, ...]]:
    """Split ``Annotated[T, m1, m2]`` into ``(T, (m1, m2))``; non-Annotated returns ``(tp, ())``."""
    if get_origin(tp) is typing.Annotated:
        args = get_args(tp)
        return args[0], args[1:]
    return tp, ()


def extract_param_descriptor(tp: Any) -> tuple[Any, Param | None, tuple[Any, ...]]:
    """Extract ``(base_type, Param | None, remaining_metadata)`` from a type annotation."""
    base, metadata = unwrap_annotated(tp)
    descriptor: Param | None = None
    rest: list[Any] = []
    for item in metadata:
        if isinstance(item, Param) and descriptor is None:
            descriptor = item
        else:
            rest.append(item)
    return base, descriptor, tuple(rest)


class SchemaEngine:
    """Shared JSON Schema 2020-12 generator with component/``$defs`` tracking and cycle safety."""

    def __init__(self, *, ref_template: str = "#/components/schemas/{name}") -> None:
        self.ref_template = ref_template
        self.components: dict[str, dict[str, Any]] = {}
        self._in_progress: set[str] = set()

    def _component_name(self, tp: Any) -> str:
        name = getattr(tp, "__name__", None) or str(tp)
        # Disambiguate if another distinct class already registered the short name
        existing = self.components.get(name)
        if existing is not None:
            mod = getattr(tp, "__module__", "")
            qual = getattr(tp, "__qualname__", name)
            candidate = f"{mod}.{qual}" if mod else qual
            if candidate != name:
                return candidate
        return name

    def resolve(self, tp: Any) -> dict[str, Any]:
        """Resolve any Python type into a JSON Schema 2020-12 dict."""
        if tp is Any or tp is inspect.Parameter.empty or tp is object:
            return {}

        # Unwrap typing.Required / typing.NotRequired
        origin = get_origin(tp)
        if origin in _REQUIRED_ORIGINS:
            args = get_args(tp)
            return self.resolve(args[0]) if args else {}

        # Unwrap Annotated[T, ...]
        if origin is typing.Annotated:
            base, metadata = unwrap_annotated(tp)
            # If metadata only has msgspec.Meta, let msgspec handle it natively when possible
            schema = self.resolve(base)
            for item in metadata:
                if isinstance(item, msgspec.Meta):
                    schema = _apply_msgspec_meta(schema, item)
                elif isinstance(item, Param):
                    schema = item.apply_schema_constraints(schema)
                elif isinstance(item, str) and "description" not in schema:
                    schema = dict(schema)
                    schema["description"] = item
            return schema

        # Direct primitives
        if tp in _SIMPLE_PRIMITIVES:
            return dict(_SIMPLE_PRIMITIVES[tp])

        # Fast-path via msgspec.json.schema_components for Structs, dataclasses, TypedDicts, Enums
        if self._can_use_msgspec(tp):
            try:
                (schema,), comps = msgspec.json.schema_components(
                    (tp,),
                    ref_template=self.ref_template,
                    schema_hook=_schema_hook,
                )
                for cname, cschema in comps.items():
                    if cname not in self.components:
                        self.components[cname] = cschema
                return _enrich_datetime_formats(schema, tp)
            except Exception:
                # Fall through to Python fallback resolver for unsupported field types
                pass

        return self._resolve_fallback(tp)

    @staticmethod
    def _can_use_msgspec(tp: Any) -> bool:
        if isinstance(tp, type):
            if issubclass(tp, msgspec.Struct | enum.Enum):
                return True
            if dataclasses.is_dataclass(tp):
                return True
            if hasattr(tp, "__total__") and hasattr(tp, "__annotations__"):
                return True
        return False

    def _resolve_fallback(self, tp: Any) -> dict[str, Any]:
        origin = get_origin(tp)
        args = get_args(tp)

        # Pydantic v2 models
        if isinstance(tp, type) and hasattr(tp, "model_json_schema"):
            name = self._component_name(tp)
            if name not in self.components:
                raw = tp.model_json_schema(ref_template=self.ref_template)
                defs = raw.pop("$defs", None) or {}
                for k, v in defs.items():
                    self.components.setdefault(k, v)
                self.components[name] = raw
            return {"$ref": self.ref_template.format(name=name)}

        # Enum (bool-safe!)
        if isinstance(tp, type) and issubclass(tp, enum.Enum):
            name = self._component_name(tp)
            if name not in self.components:
                vals = [m.value for m in tp]
                sch: dict[str, Any] = {"enum": vals}
                if vals and all(isinstance(v, bool) for v in vals):
                    sch["type"] = "boolean"
                elif vals and all(isinstance(v, str) for v in vals):
                    sch["type"] = "string"
                elif vals and all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
                    sch["type"] = "integer"
                self.components[name] = sch
            return {"$ref": self.ref_template.format(name=name)}

        # Union / Optional (typing.Union + PEP 604 `|`)
        if origin in (typing.Union, types.UnionType):
            # Ignore msgspec.UnsetType inside unions
            filtered = [a for a in args if a is not msgspec.UnsetType]
            non_null = [a for a in filtered if a is not type(None)]
            has_null = len(non_null) != len(filtered)
            if not non_null:
                return {"type": "null"}
            if len(non_null) == 1:
                inner = self.resolve(non_null[0])
                if has_null:
                    return {"anyOf": [inner, {"type": "null"}]}
                return inner
            subs = [self.resolve(a) for a in non_null]
            if has_null:
                subs.append({"type": "null"})
            return {"anyOf": subs}

        # Literal (bool checked BEFORE int because isinstance(True, int) is True!)
        if origin is typing.Literal:
            vals = list(args)
            sch = {"enum": vals}
            if vals and all(isinstance(v, bool) for v in vals):
                sch["type"] = "boolean"
            elif vals and all(isinstance(v, str) for v in vals):
                sch["type"] = "string"
            elif vals and all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
                sch["type"] = "integer"
            elif vals and all(isinstance(v, int | float) and not isinstance(v, bool) for v in vals):
                sch["type"] = "number"
            return sch

        # list / Sequence
        if origin in (list, Sequence) or tp is list:
            item_tp = args[0] if args else Any
            return {"type": "array", "items": self.resolve(item_tp)}

        # set / frozenset
        if origin in (set, frozenset) or tp in (set, frozenset):
            item_tp = args[0] if args else Any
            return {
                "type": "array",
                "items": self.resolve(item_tp),
                "uniqueItems": True,
            }

        # tuple[T, ...] and fixed-length tuple[A, B] -> JSON Schema 2020-12 prefixItems
        if origin is tuple or tp is tuple:
            if not args:
                return {"type": "array"}
            if len(args) == 2 and args[1] is Ellipsis:
                return {"type": "array", "items": self.resolve(args[0])}
            return {
                "type": "array",
                "prefixItems": [self.resolve(a) for a in args],
                "minItems": len(args),
                "maxItems": len(args),
            }

        # dict / Mapping
        if origin in (dict, Mapping) or tp is dict:
            val_tp = args[1] if len(args) > 1 else Any
            val_schema = self.resolve(val_tp)
            out: dict[str, Any] = {"type": "object"}
            if val_schema:
                out["additionalProperties"] = val_schema
            return out

        # Cycle-safe dataclass / TypedDict / msgspec.Struct fallback
        if isinstance(tp, type):
            name = self._component_name(tp)
            ref = {"$ref": self.ref_template.format(name=name)}
            if name in self.components or name in self._in_progress:
                return ref
            self._in_progress.add(name)
            try:
                if dataclasses.is_dataclass(tp):
                    self.components[name] = self._dataclass_schema(tp)
                    return ref
                if hasattr(tp, "__total__") and hasattr(tp, "__annotations__"):
                    self.components[name] = self._typeddict_schema(tp)
                    return ref
                if issubclass(tp, msgspec.Struct):
                    self.components[name] = self._struct_schema_fallback(tp)
                    return ref
            finally:
                self._in_progress.discard(name)

            self.components[name] = {"type": "object"}
            return ref

        return {}

    def _dataclass_schema(self, tp: type) -> dict[str, Any]:
        try:
            hints = get_type_hints(tp, include_extras=True)
        except Exception:
            hints = getattr(tp, "__annotations__", {}) or {}
        props: dict[str, Any] = {}
        required: list[str] = []
        for f in dataclasses.fields(tp):
            ft = hints.get(f.name, f.type)
            fsch = self.resolve(ft)
            if f.default is not dataclasses.MISSING:
                ok, safe = _json_safe_default(f.default)
                if ok:
                    fsch = dict(fsch)
                    fsch["default"] = safe
            elif f.default_factory is dataclasses.MISSING:
                required.append(f.name)
            props[f.name] = fsch
        out: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out

    def _typeddict_schema(self, tp: type) -> dict[str, Any]:
        try:
            hints = get_type_hints(tp, include_extras=True)
        except Exception:
            hints = getattr(tp, "__annotations__", {}) or {}
        req = set(getattr(tp, "__required_keys__", set()))
        opt = set(getattr(tp, "__optional_keys__", set()))
        props: dict[str, Any] = {}
        required: list[str] = []
        for fname, ftype in hints.items():
            props[fname] = self.resolve(ftype)
            if fname in req or (not req and fname not in opt):
                required.append(fname)
        out: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out

    def _struct_schema_fallback(self, tp: type) -> dict[str, Any]:
        try:
            hints = get_type_hints(tp, include_extras=True)
        except Exception:
            hints = getattr(tp, "__annotations__", {}) or {}
        fields = getattr(tp, "__struct_fields__", None) or tuple(hints.keys())
        defaults = getattr(tp, "__struct_defaults__", ())
        num_required = len(fields) - len(defaults)
        props: dict[str, Any] = {}
        required: list[str] = []
        for idx, fname in enumerate(fields):
            fsch = self.resolve(hints.get(fname, Any))
            if idx < num_required:
                required.append(fname)
            else:
                dval = defaults[idx - num_required]
                if dval is not msgspec.NODEFAULT and dval is not msgspec.UNSET:
                    ok, safe = _json_safe_default(dval)
                    if ok:
                        fsch = dict(fsch)
                        fsch["default"] = safe
            props[fname] = fsch
        out: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out


def build_function_input_schema(
    func: Callable[..., Any],
    *,
    skip_params: tuple[str, ...] = ("self", "cls", "request", "ctx", "context"),
) -> dict[str, Any]:
    """Generate a self-contained JSON Schema 2020-12 object for a function's parameters.

    Ideal for MCP tool ``inputSchema``. Handles PEP 563 string annotations,
    ``Annotated[T, ...]``, ``msgspec.Struct``, ``dataclass``, ``TypedDict``,
    ``Enum``, ``Literal``, nested generics, and docstring ``Args:`` descriptions.
    """
    engine = SchemaEngine(ref_template="#/$defs/{name}")
    sig = inspect.signature(func)
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception:
        hints = getattr(func, "__annotations__", {}) or {}

    _, _, param_docs = parse_docstring_sections(func.__doc__)

    properties: dict[str, Any] = {}
    required: list[str] = []

    for param_name, param in sig.parameters.items():
        if param_name in skip_params or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue

        ann = hints.get(param_name, param.annotation)
        # Skip injected MCPContext parameter even if named differently
        ann_base, _ = unwrap_annotated(ann)
        if getattr(ann_base, "__name__", None) == "MCPContext":
            continue

        schema = engine.resolve(ann if ann is not inspect.Parameter.empty else str)
        schema = dict(schema)

        if "description" not in schema and param_name in param_docs:
            schema["description"] = param_docs[param_name]

        if param.default is inspect.Parameter.empty:
            required.append(param_name)
        else:
            ok, safe = _json_safe_default(param.default)
            if ok:
                schema["default"] = safe

        properties[param_name] = schema

    out: dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if required:
        out["required"] = required
    if engine.components:
        out["$defs"] = engine.components
    return out


def build_function_output_schema(func: Callable[..., Any]) -> dict[str, Any] | None:
    """Generate a self-contained JSON Schema 2020-12 object for a function's return type.

    Returns ``None`` if the function has no return annotation or returns a non-object
    primitive (per MCP ``outputSchema``, tool output schemas MUST have ``"type": "object"``).
    """
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception:
        hints = getattr(func, "__annotations__", {}) or {}

    ret = hints.get("return")
    if ret is None or ret is inspect.Signature.empty or ret is type(None) or ret is Any:
        return None

    engine = SchemaEngine(ref_template="#/$defs/{name}")
    schema = engine.resolve(ret)

    # Resolve top-level $ref so outputSchema always has explicit top-level `"type": "object"`
    if "$ref" in schema and len(schema) == 1:
        ref_name = schema["$ref"].rsplit("/", 1)[-1]
        resolved = engine.components.get(ref_name)
        if resolved and resolved.get("type") == "object":
            out = dict(resolved)
            remaining_defs = {k: v for k, v in engine.components.items() if k != ref_name}
            # Keep ref_name in $defs if self-referential
            if f"#/$defs/{ref_name}" in msgspec.json.encode(out).decode("utf-8"):
                remaining_defs[ref_name] = resolved
            if remaining_defs:
                out["$defs"] = remaining_defs
            return out
        return None

    if schema.get("type") != "object":
        return None

    out = dict(schema)
    if engine.components:
        out["$defs"] = engine.components
    return out


__all__ = [
    "SchemaEngine",
    "build_function_input_schema",
    "build_function_output_schema",
    "extract_param_descriptor",
    "parse_docstring_sections",
    "unwrap_annotated",
]
