"""Cycle-safe type adapter for Python dataclasses with JSON Schema 2020-12 support."""

from __future__ import annotations

import dataclasses as dc
from typing import Any, get_type_hints

from ...core.schemas import _json_safe_default
from .typing_adapters import TypeRegistry, _stable_name


class DataclassesAdapter:
    """OpenAPI type adapter for Python dataclasses (cycle-safe, ``Annotated``-aware)."""

    def can_handle(self, tp: Any) -> bool:
        try:
            return isinstance(tp, type) and dc.is_dataclass(tp)
        except Exception:
            return False

    def to_json_schema(self, tp: Any, registry: TypeRegistry) -> dict[str, Any]:
        name = _stable_name(tp)
        if name not in registry.components and name not in registry._in_progress:
            registry._in_progress.add(name)
            try:
                try:
                    hints = get_type_hints(tp, include_extras=True)
                except Exception:
                    hints = getattr(tp, "__annotations__", {}) or {}

                props: dict[str, Any] = {}
                required: list[str] = []
                for f in dc.fields(tp):
                    ft = hints.get(f.name, f.type)
                    field_schema = registry.resolve_schema(ft)
                    if f.default is not dc.MISSING:
                        ok, safe = _json_safe_default(f.default)
                        if ok:
                            field_schema = dict(field_schema)
                            field_schema["default"] = safe
                    elif f.default_factory is dc.MISSING:
                        required.append(f.name)
                    props[f.name] = field_schema

                schema: dict[str, Any] = {"type": "object", "properties": props}
                if required:
                    schema["required"] = required
                registry.components[name] = schema
            finally:
                registry._in_progress.discard(name)
        return {"$ref": f"#/components/schemas/{name}"}
