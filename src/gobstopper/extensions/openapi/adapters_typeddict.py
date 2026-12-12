"""Cycle-safe type adapter for ``typing.TypedDict`` (including ``Required`` / ``NotRequired``)."""

from __future__ import annotations

from typing import Any, get_type_hints

try:
    from typing import TypedDict
except Exception:  # pragma: no cover
    TypedDict = None  # type: ignore[assignment]

from .typing_adapters import TypeRegistry, _stable_name


class TypedDictAdapter:
    """OpenAPI type adapter for ``typing.TypedDict`` definitions."""

    def can_handle(self, tp: Any) -> bool:
        if TypedDict is None:
            return False
        try:
            return (
                isinstance(tp, type)
                and hasattr(tp, "__total__")
                and hasattr(tp, "__annotations__")
            )
        except Exception:
            return False

    def to_json_schema(self, tp: Any, registry: TypeRegistry) -> dict[str, Any]:
        name = _stable_name(tp)
        if name not in registry.components and name not in registry._in_progress:
            registry._in_progress.add(name)
            try:
                annotations = getattr(tp, "__annotations__", {}) or {}
                try:
                    type_hints = get_type_hints(tp, include_extras=True)
                except Exception:
                    type_hints = annotations

                properties: dict[str, Any] = {}
                required: list[str] = []
                req = set(getattr(tp, "__required_keys__", set()))
                opt = set(getattr(tp, "__optional_keys__", set()))

                for field_name, atype in type_hints.items():
                    properties[field_name] = registry.resolve_schema(atype)
                    if field_name in req or (not req and field_name not in opt):
                        required.append(field_name)

                schema: dict[str, Any] = {"type": "object", "properties": properties}
                if required:
                    schema["required"] = required
                registry.components[name] = schema
            finally:
                registry._in_progress.discard(name)
        return {"$ref": f"#/components/schemas/{name}"}
