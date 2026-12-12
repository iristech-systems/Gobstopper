"""Type adapter for ``msgspec.Struct`` models using native ``msgspec.json.schema_components``.

Preserves ``msgspec.Meta`` constraints, ``rename`` field aliases, ``tag=True``
discriminated unions, ``msgspec.UNSET``, ``default_factory``, ``Annotated`` metadata,
and recursive structs without crashing on non-JSON default factories.
"""

from __future__ import annotations

from typing import Any

try:
    import msgspec
except Exception:  # pragma: no cover - msgspec is a core dependency
    msgspec = None  # type: ignore[assignment]

from ...core.schemas import SchemaEngine, _schema_hook
from .typing_adapters import TypeRegistry


class MsgspecAdapter:
    """High-priority OpenAPI adapter for ``msgspec.Struct`` types."""

    def can_handle(self, tp: Any) -> bool:
        if msgspec is None:
            return False
        try:
            return isinstance(tp, type) and issubclass(tp, msgspec.Struct)
        except Exception:
            return False

    def to_json_schema(self, tp: Any, registry: TypeRegistry) -> dict[str, Any]:
        assert msgspec is not None
        try:
            (schema,), comps = msgspec.json.schema_components(
                (tp,),
                ref_template="#/components/schemas/{name}",
                schema_hook=_schema_hook,
            )
            for name, comp_schema in comps.items():
                if name not in registry.components:
                    registry.components[name] = comp_schema
            return schema
        except Exception:
            # Cycle-safe fallback for structs containing exotic non-msgspec field types
            engine = SchemaEngine(ref_template="#/components/schemas/{name}")
            engine.components = registry.components
            engine._in_progress = registry._in_progress
            return engine._resolve_fallback(tp)
