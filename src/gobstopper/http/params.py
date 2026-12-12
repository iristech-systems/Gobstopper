"""Typed HTTP parameter and body descriptors for runtime validation and OpenAPI 3.1/3.2.

Use with ``typing.Annotated`` on Gobstopper route handlers for single-source-of-truth
runtime coercion/validation AND automatic OpenAPI schema generation::

    from typing import Annotated
    from gobstopper import Gobstopper, Query, Header, Body

    @app.post("/orders/<int:org_id>")
    async def create_order(
        request,
        org_id: int,
        payload: Annotated[CreateOrder, Body(description="Order payload")],
        dry_run: Annotated[bool, Query(description="Simulate without saving")] = False,
        tenant: Annotated[str, Header(alias="X-Tenant-ID", min_length=1)] = "default",
    ):
        ...

Routes that do not use these descriptors stay on the zero-overhead fast path.
"""

from __future__ import annotations

from typing import Any

_UNSET: Any = object()


class Param:
    """Base metadata descriptor for HTTP parameters and request bodies."""

    __slots__ = (
        "in_",
        "alias",
        "description",
        "deprecated",
        "example",
        "examples",
        "title",
        "gt",
        "ge",
        "lt",
        "le",
        "multiple_of",
        "min_length",
        "max_length",
        "pattern",
        "media_type",
        "required",
        "extra",
    )

    def __init__(
        self,
        *,
        in_: str,
        alias: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        example: Any = _UNSET,
        examples: dict[str, Any] | None = None,
        title: str | None = None,
        gt: int | float | None = None,
        ge: int | float | None = None,
        lt: int | float | None = None,
        le: int | float | None = None,
        multiple_of: int | float | None = None,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str | None = None,
        media_type: str | None = None,
        required: bool | None = None,
        **extra: Any,
    ) -> None:
        self.in_ = in_
        self.alias = alias
        self.description = description
        self.deprecated = deprecated
        self.example = example
        self.examples = examples
        self.title = title
        self.gt = gt
        self.ge = ge
        self.lt = lt
        self.le = le
        self.multiple_of = multiple_of
        self.min_length = min_length
        self.max_length = max_length
        self.pattern = pattern
        self.media_type = media_type
        self.required = required
        self.extra = extra

    def apply_schema_constraints(self, schema: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of ``schema`` enriched with any declared JSON Schema 2020-12 constraints."""
        out = dict(schema)
        if self.title is not None:
            out["title"] = self.title
        if self.description is not None and "description" not in out:
            out["description"] = self.description
        if self.gt is not None:
            out["exclusiveMinimum"] = self.gt
        if self.ge is not None:
            out["minimum"] = self.ge
        if self.lt is not None:
            out["exclusiveMaximum"] = self.lt
        if self.le is not None:
            out["maximum"] = self.le
        if self.multiple_of is not None:
            out["multipleOf"] = self.multiple_of
        if self.min_length is not None:
            key = "minItems" if out.get("type") == "array" else "minLength"
            out[key] = self.min_length
        if self.max_length is not None:
            key = "maxItems" if out.get("type") == "array" else "maxLength"
            out[key] = self.max_length
        if self.pattern is not None:
            out["pattern"] = self.pattern
        if self.example is not _UNSET:
            out["examples"] = [self.example]
        return out

    def validate_value(self, value: Any, field_name: str) -> None:
        """Validate numeric/string/collection bounds on a coerced value; raise ValueError on failure."""
        if value is None:
            return
        if isinstance(value, int | float) and not isinstance(value, bool):
            if self.gt is not None and not (value > self.gt):
                raise ValueError(f"'{field_name}' must be > {self.gt}")
            if self.ge is not None and not (value >= self.ge):
                raise ValueError(f"'{field_name}' must be >= {self.ge}")
            if self.lt is not None and not (value < self.lt):
                raise ValueError(f"'{field_name}' must be < {self.lt}")
            if self.le is not None and not (value <= self.le):
                raise ValueError(f"'{field_name}' must be <= {self.le}")
        if isinstance(value, str | list | tuple | set):
            length = len(value)
            if self.min_length is not None and length < self.min_length:
                raise ValueError(
                    f"'{field_name}' length must be >= {self.min_length}"
                )
            if self.max_length is not None and length > self.max_length:
                raise ValueError(
                    f"'{field_name}' length must be <= {self.max_length}"
                )
        if self.pattern is not None and isinstance(value, str):
            import re

            if re.search(self.pattern, value) is None:
                raise ValueError(
                    f"'{field_name}' does not match pattern {self.pattern!r}"
                )


class Query(Param):
    """Query string parameter descriptor (``in: query``)."""

    __slots__ = ()

    def __init__(self, alias: str | None = None, **kwargs: Any) -> None:
        super().__init__(in_="query", alias=alias, **kwargs)


class Header(Param):
    """HTTP header parameter descriptor (``in: header``)."""

    __slots__ = ()

    def __init__(self, alias: str | None = None, **kwargs: Any) -> None:
        super().__init__(in_="header", alias=alias, **kwargs)


class Cookie(Param):
    """HTTP cookie parameter descriptor (``in: cookie``)."""

    __slots__ = ()

    def __init__(self, alias: str | None = None, **kwargs: Any) -> None:
        super().__init__(in_="cookie", alias=alias, **kwargs)


class Path(Param):
    """URL path parameter descriptor (``in: path``)."""

    __slots__ = ()

    def __init__(self, alias: str | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("required", True)
        super().__init__(in_="path", alias=alias, **kwargs)


class Body(Param):
    """HTTP request body descriptor."""

    __slots__ = ()

    def __init__(
        self,
        *,
        media_type: str = "application/json",
        **kwargs: Any,
    ) -> None:
        super().__init__(in_="body", media_type=media_type, **kwargs)


__all__ = ["Param", "Query", "Header", "Cookie", "Path", "Body"]
