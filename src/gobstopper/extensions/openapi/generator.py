"""OpenAPI 3.1 / 3.2 specification generator for Gobstopper applications.

Features:
- Automatic JSON Schema 2020-12 resolution for ``msgspec.Struct``, ``dataclass``,
  ``TypedDict``, ``Enum``, ``Literal``, stdlib primitives, and ``Annotated`` types.
- Signature introspection: automatically reads typed ``Query``/``Header``/``Cookie``/
  ``Path``/``Body`` parameters, native ``msgspec.Struct`` body arguments, return type
  annotations, and Google/Sphinx docstrings.
- OpenAPI 3.1.0 / 3.2.0 compliance: ``jsonSchemaDialect``, ``webhooks``, ``QUERY`` HTTP
  method, streaming ``itemSchema`` (SSE / JSONL), hierarchical ``tags``, unique
  ``operationId``s, and merged path parameters (no duplicates).
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import logging
import re
from typing import Any, get_type_hints

from ...core.schemas import (
    _json_safe_default,
    extract_param_descriptor,
    parse_docstring_sections,
    unwrap_annotated,
)
from ...http.response import Response
from .adapters_dataclasses import DataclassesAdapter
from .adapters_msgspec import MsgspecAdapter
from .adapters_typeddict import TypedDictAdapter
from .typing_adapters import FallbackAdapter, TypeRegistry

logger = logging.getLogger(__name__)

_INTERNAL_AUTO_EXCLUDE_PREFIXES: tuple[str, ...] = (
    "/_gobstopper",
)
_INTERNAL_AUTO_EXCLUDE_EXACT: frozenset[str] = frozenset(
    {"/openapi.json", "/redoc", "/elements", "/scalar", "/health", "/ready", "/metrics"}
)

_HTTP_METHODS_VALID: frozenset[str] = frozenset(
    {"get", "post", "put", "patch", "delete", "options", "head", "trace", "query"}
)

_PARAM_TOKEN = re.compile(r"<([^>]+)>")


def build_default_info(
    title: str,
    version: str,
    description: str | None,
    tos: str | None,
    contact: dict[str, Any] | None,
    license: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build an OpenAPI info object from individual fields."""
    info: dict[str, Any] = {"title": title, "version": version}
    if description:
        info["description"] = description
    if tos:
        info["termsOfService"] = tos
    if contact:
        info["contact"] = contact
    if license:
        info["license"] = license
    return info


def _param_schema_for(conv_name: str | None) -> dict[str, Any]:
    """Map Gobstopper path converter names to JSON Schema 2020-12 types."""
    if conv_name == "int":
        return {"type": "integer"}
    if conv_name == "float":
        return {"type": "number"}
    if conv_name == "uuid":
        return {"type": "string", "format": "uuid"}
    if conv_name == "date":
        return {"type": "string", "format": "date"}
    return {"type": "string"}


def _oa_path_from(pattern: str) -> str:
    """Convert Gobstopper route pattern ``/users/<int:id>`` to OpenAPI ``/users/{id}``."""

    def repl(m: re.Match[str]) -> str:
        token = m.group(1)
        name = token.split(":", 1)[1] if ":" in token else token
        return "{" + name + "}"

    return re.sub(_PARAM_TOKEN, repl, pattern)


def _collect_path_params(pattern: str) -> list[dict[str, Any]]:
    """Extract path parameter specifications from a Gobstopper route pattern."""
    params: list[dict[str, Any]] = []
    for token in re.findall(_PARAM_TOKEN, pattern):
        if ":" in token:
            conv, name = token.split(":", 1)
        else:
            conv, name = None, token
        params.append(
            {
                "name": name,
                "in": "path",
                "required": True,
                "schema": _param_schema_for(conv),
            }
        )
    return params


def _default_dialect_for(openapi_version: str) -> str | None:
    if openapi_version.startswith("3.2"):
        return "https://spec.openapis.org/oas/3.2/dialect/base"
    if openapi_version.startswith("3.1"):
        return "https://spec.openapis.org/oas/3.1/dialect/base"
    return None


def _is_response_class(tp: Any) -> bool:
    base, _ = unwrap_annotated(tp)
    if base is None or base is type(None) or base is Any or base is inspect.Signature.empty:
        return True
    try:
        if isinstance(base, type) and issubclass(base, Response):
            return True
    except Exception:
        pass
    return False


class OpenAPIGenerator:
    """Core OpenAPI 3.1 / 3.2 specification generator for Gobstopper applications."""

    def __init__(self, app: Any, state: Any) -> None:
        self.app = app
        self.state = state

    def _route_in_scope(self, rh: Any) -> bool:
        include_blueprints = self.state.config.get("include_blueprints") or []
        include_prefixes = self.state.config.get("include_prefixes") or []
        exclude_paths = set(self.state.config.get("exclude_paths") or ())

        if rh.pattern in exclude_paths:
            return False

        if include_blueprints:
            bp_names = {
                bp if isinstance(bp, str) else getattr(bp, "name", None)
                for bp in include_blueprints
            }
            bp_names.discard(None)
            chain = getattr(rh, "blueprint_chain", []) or []
            route_bp_names = {getattr(bp, "name", None) for bp in chain}
            route_bp_names.discard(None)
            if not (route_bp_names & bp_names):
                return False

        return not (include_prefixes and not any(rh.pattern.startswith(pfx) for pfx in include_prefixes))

    def _is_internal_route(self, pattern: str) -> bool:
        if pattern in _INTERNAL_AUTO_EXCLUDE_EXACT:
            return True
        if any(pattern.startswith(pfx) for pfx in _INTERNAL_AUTO_EXCLUDE_PREFIXES):
            return True
        # Also exclude this generator's own spec & docs paths
        own_paths = self.state.config.get("_own_paths") or ()
        return pattern in own_paths

    def _validate_spec(self, spec: dict[str, Any]) -> list[str]:
        warnings: list[str] = []

        if not isinstance(spec.get("openapi"), str):
            warnings.append("Top-level 'openapi' must be a string")

        info = spec.get("info")
        if not isinstance(info, dict):
            warnings.append("Top-level 'info' must be an object")
        else:
            if not info.get("title"):
                warnings.append("info.title is required")
            if not info.get("version"):
                warnings.append("info.version is required")

        paths = spec.get("paths")
        if not isinstance(paths, dict):
            warnings.append("Top-level 'paths' must be an object")
            return warnings

        seen_op_ids: set[str] = set()
        for path, path_item in paths.items():
            if not isinstance(path_item, dict):
                warnings.append(f"Path item for '{path}' must be an object")
                continue
            for method, op in path_item.items():
                if method not in _HTTP_METHODS_VALID:
                    continue
                if not isinstance(op, dict):
                    warnings.append(
                        f"Operation '{method.upper()} {path}' must be an object"
                    )
                    continue
                op_id = op.get("operationId")
                if op_id:
                    if op_id in seen_op_ids:
                        warnings.append(
                            f"Duplicate operationId '{op_id}' on '{method.upper()} {path}'"
                        )
                    seen_op_ids.add(op_id)
                responses = op.get("responses")
                if not isinstance(responses, dict) or not responses:
                    warnings.append(
                        f"Operation '{method.upper()} {path}' must define responses"
                    )
                else:
                    for code, resp in responses.items():
                        if not isinstance(resp, dict):
                            warnings.append(
                                f"Response '{code}' on '{method.upper()} {path}' must be an object"
                            )
                            continue
                        if "description" not in resp:
                            warnings.append(
                                f"Response '{code}' on '{method.upper()} {path}' missing description"
                            )
        return warnings

    def _introspect_handler(
        self,
        rh: Any,
        registry: TypeRegistry,
        path_param_names: set[str],
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None, Any | None, str, str]:
        """Extract typed parameters, body spec, return model, and docstring metadata."""
        func = rh.handler
        summary, description, param_docs = parse_docstring_sections(
            getattr(func, "__doc__", None)
        )

        sig = getattr(rh, "signature", None)
        if sig is None:
            try:
                sig = inspect.signature(func)
            except Exception:
                return [], None, None, summary, description

        try:
            hints = get_type_hints(func, include_extras=True)
        except Exception:
            hints = getattr(rh, "_param_annotations", {}) or {}

        inferred_params: list[dict[str, Any]] = []
        inferred_body: dict[str, Any] | None = None

        for pname, sp in sig.parameters.items():
            if pname in ("self", "cls", "request") or sp.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue

            ann = hints.get(pname, sp.annotation)
            if ann is inspect.Parameter.empty:
                continue

            base_ann, desc, _rest = extract_param_descriptor(ann)
            has_default = sp.default is not inspect.Parameter.empty

            if desc is not None and desc.in_ == "body":
                media_type = desc.media_type or "application/json"
                schema = desc.apply_schema_constraints(registry.resolve_schema(base_ann))
                inferred_body = {
                    "required": desc.required if desc.required is not None else not has_default,
                    "content": {media_type: {"schema": schema}},
                }
                if desc.description:
                    inferred_body["description"] = desc.description
                continue

            if desc is not None and desc.in_ in ("query", "header", "cookie", "path", "querystring"):
                wire_name = desc.alias or pname
                schema = registry.resolve_schema(ann)
                if has_default:
                    ok, safe = _json_safe_default(sp.default)
                    if ok:
                        schema = dict(schema)
                        schema["default"] = safe
                p_obj: dict[str, Any] = {
                    "name": wire_name,
                    "in": desc.in_,
                    "required": (
                        True
                        if desc.in_ == "path"
                        else (desc.required if desc.required is not None else not has_default)
                    ),
                    "schema": schema,
                }
                p_desc = desc.description or param_docs.get(pname)
                if p_desc:
                    p_obj["description"] = p_desc
                if desc.deprecated:
                    p_obj["deprecated"] = True
                if desc.examples:
                    p_obj["examples"] = desc.examples
                if desc.extra:
                    p_obj.update(desc.extra)
                inferred_params.append(p_obj)
                continue

            if pname in path_param_names:
                p_desc = param_docs.get(pname)
                if p_desc:
                    inferred_params.append(
                        {"name": pname, "in": "path", "required": True, "description": p_desc}
                    )
                continue

        # Native RouteHandler._body_param (e.g. `payload: CreateUserStruct` without Body())
        if inferred_body is None:
            bp = getattr(rh, "_body_param", None)
            if bp is not None:
                _bname, bmodel = bp
                inferred_body = {
                    "required": True,
                    "content": {
                        "application/json": {"schema": registry.resolve_schema(bmodel)}
                    },
                }

        # Return type annotation
        ret_ann = hints.get("return")
        ret_model = None if _is_response_class(ret_ann) else ret_ann

        return inferred_params, inferred_body, ret_model, summary, description

    @staticmethod
    def _merge_parameters(
        base_params: list[dict[str, Any]],
        inferred_params: list[dict[str, Any]],
        decorator_params: list[dict[str, Any]],
        registry: TypeRegistry,
    ) -> list[dict[str, Any]]:
        """Merge auto-collected, inferred, and decorator parameters without duplicates."""
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []

        def _upsert(p: dict[str, Any]) -> None:
            key = (p.get("in", "query"), p.get("name", ""))
            if key not in by_key:
                by_key[key] = dict(p)
                order.append(key)
            else:
                merged = by_key[key]
                for k, v in p.items():
                    if k == "schema" and isinstance(v, dict) and isinstance(merged.get("schema"), dict):
                        s = dict(merged["schema"])
                        s.update(v)
                        merged["schema"] = s
                    else:
                        merged[k] = v

        for p in base_params:
            _upsert(p)
        for p in inferred_params:
            _upsert(p)
        for p in decorator_params:
            schema = p.get("schema")
            if schema is not None and not isinstance(schema, dict):
                p = dict(p)
                p["schema"] = registry.resolve_schema(schema)
            _upsert(p)

        return [by_key[k] for k in order]

    def build_spec(self) -> dict[str, Any]:
        """Build a complete OpenAPI 3.1 / 3.2 specification from application routes."""
        registry = TypeRegistry()
        with contextlib.suppress(Exception):
            registry.register_adapter(MsgspecAdapter(), priority=10)
        with contextlib.suppress(Exception):
            registry.register_adapter(TypedDictAdapter(), priority=20)
        with contextlib.suppress(Exception):
            registry.register_adapter(DataclassesAdapter(), priority=30)
        registry.register_adapter(FallbackAdapter(), priority=1000)

        paths: dict[str, Any] = {}
        used_op_ids: set[str] = set()
        include_mode = self.state.config.get("include_mode", "opt_in")

        for rh in getattr(self.app, "_all_routes", []) or []:
            if getattr(rh, "is_websocket", False):
                continue
            if not self._route_in_scope(rh):
                continue

            meta = getattr(rh.handler, "__openapi__", {}) or {}
            has_typed_inputs = bool(
                getattr(rh, "_typed_params", None) or getattr(rh, "_body_param", None)
            )
            if include_mode == "opt_in" and not meta:
                continue
            if include_mode == "auto" and not meta and self._is_internal_route(rh.pattern):
                continue

            path_oa = _oa_path_from(rh.pattern)
            path_item = paths.setdefault(path_oa, {})
            base_params = _collect_path_params(rh.pattern)
            path_param_names = {p["name"] for p in base_params}
            extra_params = meta.get("parameters", [])

            inferred_params, inferred_body, ret_model, doc_summary, doc_desc = (
                self._introspect_handler(rh, registry, path_param_names)
                if (meta or has_typed_inputs or include_mode == "auto")
                else ([], None, None, "", "")
            )

            merged_params = self._merge_parameters(
                base_params, inferred_params, extra_params, registry
            )

            multi_method = len(rh.methods) > 1
            for method in rh.methods:
                m = method.lower()
                if m not in _HTTP_METHODS_VALID:
                    continue

                base_op_id = (
                    meta.get("operationId")
                    or f"{m}_{path_oa.strip('/').replace('/', '_').replace('{', '').replace('}', '') or 'root'}"
                )
                if multi_method and meta.get("operationId"):
                    candidate_op_id = f"{m}_{base_op_id}"
                else:
                    candidate_op_id = base_op_id
                op_id = candidate_op_id
                suffix = 2
                while op_id in used_op_ids:
                    op_id = f"{candidate_op_id}_{suffix}"
                    suffix += 1
                used_op_ids.add(op_id)

                op: dict[str, Any] = {
                    "operationId": op_id,
                    "responses": {},
                }

                # Populate summary/description from docstring unless overridden by @doc
                if doc_summary:
                    op["summary"] = doc_summary
                elif include_mode == "auto" and "doc" not in meta:
                    op["summary"] = (
                        getattr(rh.handler, "__name__", op_id)
                        .replace("_", " ")
                        .strip()
                        .title()
                    )
                if doc_desc and doc_desc != doc_summary:
                    op["description"] = doc_desc

                # Merge explicit @doc fields (takes precedence)
                doc_fields = meta.get("doc", {})
                for k, v in doc_fields.items():
                    if k == "operationId":
                        continue
                    op[k] = v

                if merged_params:
                    op["parameters"] = copy.deepcopy(merged_params)

                # Request body: explicit @request_body overrides inferred Body / Struct param
                rb = meta.get("requestBody")
                if rb:
                    rb_out = {k: v for k, v in rb.items() if not k.startswith("__")}
                    model = rb.get("__model__")
                    if model is not None:
                        media_types = rb.get("__media_types__") or ["application/json"]
                        schema = registry.resolve_schema(model)
                        rb_out["content"] = {mt: {"schema": schema} for mt in media_types}
                    op["requestBody"] = rb_out
                elif inferred_body is not None and m in ("post", "put", "patch", "query", "delete"):
                    op["requestBody"] = copy.deepcopy(inferred_body)

                # Responses: explicit @response or inferred from return annotation
                resp_meta = meta.get("responses")
                out_responses: dict[str, Any] = {}
                if resp_meta:
                    for code, r in resp_meta.items():
                        r_out = {k: v for k, v in r.items() if not k.startswith("__")}
                        model = r.get("__model__")
                        item_model = r.get("__item_model__")
                        if model is not None:
                            media_types = r.get("__media_types__") or ["application/json"]
                            schema = registry.resolve_schema(model)
                            r_out["content"] = {
                                mt: {"schema": schema} for mt in media_types
                            }
                        elif item_model is not None:
                            # OpenAPI 3.2 streaming media type itemSchema (SSE / JSONL)
                            media_types = r.get("__media_types__") or ["text/event-stream"]
                            item_schema = registry.resolve_schema(item_model)
                            r_out["content"] = {
                                mt: {"itemSchema": item_schema} for mt in media_types
                            }
                        if "description" not in r_out:
                            r_out["description"] = ""
                        out_responses[str(code)] = r_out
                elif ret_model is not None:
                    out_responses["200"] = {
                        "description": "Success",
                        "content": {
                            "application/json": {
                                "schema": registry.resolve_schema(ret_model)
                            }
                        },
                    }
                else:
                    out_responses["200"] = {"description": "Success"}

                op["responses"] = out_responses

                if meta.get("security"):
                    op["security"] = meta["security"]
                path_item[m] = op

        oa_version = self.state.config.get("openapi", "3.1.0")
        spec: dict[str, Any] = {
            "openapi": oa_version,
            "info": copy.deepcopy(
                self.state.config.get("info", {"title": "Gobstopper", "version": "0.1.0"})
            ),
            "paths": paths,
        }

        dialect = self.state.config.get("jsonSchemaDialect") or _default_dialect_for(oa_version)
        if dialect:
            spec["jsonSchemaDialect"] = dialect

        for key in ("servers", "tags", "externalDocs", "components", "security", "webhooks"):
            val = self.state.config.get(key)
            if val:
                spec[key] = copy.deepcopy(val)

        if registry.components:
            comps = spec.get("components", {})
            schemas = comps.get("schemas", {})
            for cname, cschema in registry.components.items():
                schemas.setdefault(cname, cschema)
            comps["schemas"] = schemas
            spec["components"] = comps

        if self.state.config.get("validate_spec", False):
            warnings = self._validate_spec(spec)
            self.state.last_validation_warnings = warnings
            if warnings:
                if self.state.config.get("strict_validation", False):
                    raise ValueError(
                        "OpenAPI validation failed: " + "; ".join(warnings)
                    )
                logger.warning(
                    "OpenAPI spec generated with %d validation warning(s): %s",
                    len(warnings),
                    warnings,
                )
        else:
            self.state.last_validation_warnings = []
        return spec
