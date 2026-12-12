"""Type adapter system for converting Python types to JSON Schema 2020-12.

Provides a pluggable priority-based ``TypeRegistry`` backed by Gobstopper's shared
:class:`gobstopper.core.schemas.SchemaEngine`. Custom :class:`TypeAdapter` plugins
continue to work seamlessly while built-in types get full cycle-safe JSON Schema 2020-12
support (``datetime``, ``UUID``, ``Decimal``, ``Path``, ``IPv4/IPv6``, ``set``,
``tuple`` ``prefixItems``, ``Annotated``, ``NotRequired``, ``Literal``, ``Enum``).
"""

from __future__ import annotations

from typing import Any, Protocol

from ...core.schemas import SchemaEngine


class TypeAdapter(Protocol):
    """Protocol defining the interface for custom OpenAPI type adapters."""

    def can_handle(self, tp: Any) -> bool:  # noqa: ARG002
        ...

    def to_json_schema(self, tp: Any, registry: TypeRegistry) -> dict[str, Any]:
        ...


def _stable_name(tp: Any) -> str:
    """Generate a stable schema component name for a Python type."""
    mod = getattr(tp, "__module__", "builtins")
    qual = getattr(tp, "__qualname__", getattr(tp, "__name__", str(tp)))
    return f"{mod}.{qual}"


class TypeRegistry:
    """Priority-ordered registry mapping Python types to JSON Schema 2020-12 with cycle safety."""

    def __init__(self) -> None:
        self._adapters: list[tuple[int, TypeAdapter]] = []
        self.components: dict[str, dict[str, Any]] = {}
        self._in_progress: set[str] = set()

    def register_adapter(self, adapter: TypeAdapter, priority: int) -> None:
        self._adapters.append((priority, adapter))
        self._adapters.sort(key=lambda x: x[0])

    def resolve_schema(self, tp: Any) -> dict[str, Any]:
        for _prio, adapter in self._adapters:
            if adapter.can_handle(tp):
                return adapter.to_json_schema(tp, self)
        return FallbackAdapter().to_json_schema(tp, self)

    def ref_or_inline(self, tp: Any, schema: dict[str, Any]) -> dict[str, Any]:
        if isinstance(tp, type) and (
            hasattr(tp, "__mro__") and tp not in (str, int, float, bool, bytes)
        ):
            name = _stable_name(tp)
            if name not in self.components:
                self.components[name] = schema
            return {"$ref": f"#/components/schemas/{name}"}
        return schema


class FallbackAdapter:
    """Catch-all adapter delegating to Gobstopper's shared JSON Schema 2020-12 ``SchemaEngine``."""

    def can_handle(self, tp: Any) -> bool:  # noqa: ARG002
        return True

    def to_json_schema(self, tp: Any, registry: TypeRegistry) -> dict[str, Any]:
        engine = SchemaEngine(ref_template="#/components/schemas/{name}")
        engine.components = registry.components
        engine._in_progress = registry._in_progress
        return engine.resolve(tp)
