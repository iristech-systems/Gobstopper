"""Phase A tests: Shared JSON Schema 2020-12 Engine, Typed HTTP Primitives, and OpenAPI 3.1/3.2."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import ipaddress
import pathlib
import uuid
from typing import Annotated, Any, Literal, NotRequired, TypedDict

import msgspec

from gobstopper import Body, Cookie, Gobstopper, Header, Path, Query
from gobstopper.core.schemas import (
    SchemaEngine,
    build_function_input_schema,
    build_function_output_schema,
)
from gobstopper.extensions.openapi import (
    PROBLEM_DETAILS_SCHEMA,
    attach_openapi,
    bearer_auth_scheme,
    doc,
    oauth2_scheme,
    param,
    response,
    scalar_html,
)
from gobstopper.testing import TestClient


class TreeNode(msgspec.Struct, rename="camel"):
    id: uuid.UUID
    label: Annotated[str, msgspec.Meta(min_length=1, max_length=64, description="Node label")]
    tags: list[str] = msgspec.field(default_factory=list)
    parent: TreeNode | None = None
    optional_note: str | msgspec.UnsetType = msgspec.UNSET


@dataclasses.dataclass
class RecursiveDC:
    name: str
    children: list[RecursiveDC] = dataclasses.field(default_factory=list)


class ArticleTD(TypedDict):
    title: str
    views: NotRequired[int]


class CreateOrderBody(msgspec.Struct):
    sku: Annotated[str, msgspec.Meta(min_length=2)]
    qty: Annotated[int, msgspec.Meta(ge=1)]


class OrderOut(msgspec.Struct):
    order_id: str
    sku: str
    qty: int


class StreamEvent(msgspec.Struct):
    event: str
    data: dict[str, Any]


def test_schema_engine_primitives_recursion_and_msgspec_meta():
    engine = SchemaEngine(ref_template="#/components/schemas/{name}")

    # Recursive msgspec.Struct with default_factory, UNSET, rename='camel', Meta
    node_ref = engine.resolve(TreeNode)
    assert node_ref == {"$ref": "#/components/schemas/TreeNode"}
    node_schema = engine.components["TreeNode"]
    assert "optionalNote" in node_schema["properties"]
    assert "optionalNote" not in node_schema.get("required", [])
    assert node_schema["properties"]["label"]["minLength"] == 1
    assert node_schema["properties"]["label"]["maxLength"] == 64
    assert node_schema["properties"]["id"]["format"] == "uuid"
    # Must serialize cleanly to JSON (no raw default_factory or UNSET objects!)
    encoded = msgspec.json.encode(engine.components)
    assert b"TreeNode" in encoded

    # Recursive dataclass does not hit RecursionError
    dc_ref = engine.resolve(RecursiveDC)
    assert "$ref" in dc_ref

    # TypedDict NotRequired[int] unwraps properly to integer
    td_ref = engine.resolve(ArticleTD)
    td_name = td_ref["$ref"].rsplit("/", 1)[-1]
    td_schema = engine.components[td_name]
    assert td_schema["properties"]["views"]["type"] == "integer"
    assert td_schema["required"] == ["title"]

    # Core stdlib primitives & JSON Schema 2020-12 features
    assert engine.resolve(datetime.datetime)["format"] == "date-time"
    assert engine.resolve(datetime.date)["format"] == "date"
    assert engine.resolve(datetime.time)["format"] == "time"
    assert engine.resolve(datetime.timedelta)["format"] == "duration"
    assert engine.resolve(uuid.UUID)["format"] == "uuid"
    assert engine.resolve(decimal.Decimal)["format"] == "decimal"
    assert engine.resolve(pathlib.Path)["type"] == "string"
    assert engine.resolve(ipaddress.IPv4Address)["format"] == "ipv4"
    assert engine.resolve(ipaddress.IPv6Address)["format"] == "ipv6"
    assert engine.resolve(set[str]) == {
        "type": "array",
        "items": {"type": "string"},
        "uniqueItems": True,
    }
    assert engine.resolve(tuple[int, str]) == {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "minItems": 2,
        "maxItems": 2,
    }
    # Literal[True, False] must be boolean, NOT integer!
    assert engine.resolve(Literal[True, False])["type"] == "boolean"
    assert engine.resolve(Any) == {}


def test_function_input_and_output_schema_helpers():
    def my_tool(
        node: TreeNode,
        limit: Annotated[int, msgspec.Meta(ge=1, le=50)] = 10,
    ) -> OrderOut:
        """Process a tree node.

        Args:
            node: Root tree node to inspect
            limit: Maximum items to return
        """
        return OrderOut(order_id="1", sku="a", qty=limit)

    in_schema = build_function_input_schema(my_tool)
    assert in_schema["type"] == "object"
    assert in_schema["required"] == ["node"]
    assert in_schema["properties"]["limit"]["minimum"] == 1
    assert in_schema["properties"]["limit"]["maximum"] == 50
    assert in_schema["properties"]["limit"]["description"] == "Maximum items to return"
    assert "TreeNode" in in_schema["$defs"]

    out_schema = build_function_output_schema(my_tool)
    assert out_schema is not None
    assert out_schema["type"] == "object"
    assert set(out_schema["required"]) == {"order_id", "sku", "qty"}


def test_typed_http_primitives_runtime_validation():
    app = Gobstopper()

    @app.post("/orgs/<int:org_id>/orders")
    async def create_order(
        request,
        org_id: Annotated[int, Path(ge=1, description="Organization ID")],
        payload: Annotated[CreateOrderBody, Body(description="Order input")],
        dry_run: Annotated[bool, Query(description="Dry run flag")] = False,
        tags: Annotated[list[str], Query()] = (),  # type: ignore[assignment]
        tenant: Annotated[str, Header(alias="X-Tenant-ID", min_length=2)] = "acme",
        session_tag: Annotated[str | None, Cookie(alias="stag")] = None,
    ) -> OrderOut:
        return {  # type: ignore[return-value]
            "org_id": org_id,
            "sku": payload.sku,
            "qty": payload.qty,
            "dry_run": dry_run,
            "tags": tags,
            "tenant": tenant,
            "session_tag": session_tag,
        }

    client = TestClient(app, raise_server_errors=False)

    # Valid call
    r_ok = client.post(
        "/orgs/42/orders?dry_run=true&tags=vip&tags=fast",
        json={"sku": "WIDGET-1", "qty": 3},
        headers={"X-Tenant-ID": "globex", "Cookie": "stag=blue"},
    )
    assert r_ok.status == 200
    assert r_ok.json() == {
        "org_id": 42,
        "sku": "WIDGET-1",
        "qty": 3,
        "dry_run": True,
        "tags": ["vip", "fast"],
        "tenant": "globex",
        "session_tag": "blue",
    }

    # Constraint violation on Header (min_length=2) -> 422 Problem Details
    r_bad_hdr = client.post(
        "/orgs/42/orders",
        json={"sku": "WIDGET-1", "qty": 1},
        headers={"X-Tenant-ID": "a"},
    )
    assert r_bad_hdr.status == 422
    assert r_bad_hdr.json()["errors"][0]["loc"] == ["header", "X-Tenant-ID"]

    # Constraint violation on Path (ge=1) -> 422
    r_bad_path = client.post(
        "/orgs/0/orders",
        json={"sku": "WIDGET-1", "qty": 1},
    )
    assert r_bad_path.status == 422
    assert r_bad_path.json()["errors"][0]["loc"] == ["path", "org_id"]


def test_openapi_32_features_introspection_dedup_and_scalar_ui():
    app = Gobstopper()
    attach_openapi(
        app,
        title='Enterprise "API" <v2>',
        version="2.0.0",
        openapi="3.2.0",
        include_mode="auto",
        validate_spec=True,
        strict_validation=True,
        tags=[{"name": "Orders", "summary": "Order APIs", "kind": "nav"}],
        webhooks={
            "orderCreated": {
                "post": {
                    "summary": "Order created webhook",
                    "responses": {"200": {"description": "Ack"}},
                }
            }
        },
        components={
            "schemas": {"ProblemDetails": PROBLEM_DETAILS_SCHEMA},
            "securitySchemes": {
                "bearer": bearer_auth_scheme(),
                "oauth": oauth2_scheme(
                    flows={},
                    oauth2_metadata_url="https://auth.example.com/.well-known/oauth-authorization-server",
                ),
            },
        },
    )

    @app.route("/items/<int:item_id>", methods=["GET", "POST"])
    @doc(operationId="handleItem", tags=["Orders"])
    @param("item_id", in_="path", description="Unique item identifier")
    async def handle_item(
        request,
        item_id: int,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> OrderOut:
        """Manage an item.

        Detailed markdown description.
        """
        return {"order_id": str(item_id), "sku": "X", "qty": limit}  # type: ignore[return-value]

    @app.query("/search")
    async def search_query(request, body: CreateOrderBody) -> list[OrderOut]:
        """Run an idempotent QUERY search."""
        return []

    @app.get("/events")
    @response(200, description="Live SSE stream", item_model=StreamEvent)
    async def stream_events(request):
        return ""

    client = TestClient(app, raise_server_errors=False)

    # OpenAPI 3.2 spec
    r_spec = client.get("/openapi.json")
    assert r_spec.status == 200
    spec = r_spec.json()
    assert spec["openapi"] == "3.2.0"
    assert spec["jsonSchemaDialect"] == "https://spec.openapis.org/oas/3.2/dialect/base"
    assert "orderCreated" in spec["webhooks"]

    # Internal routes excluded in auto mode!
    assert "/openapi.json" not in spec["paths"]
    assert "/scalar" not in spec["paths"]
    assert "/redoc" not in spec["paths"]
    assert "/health" not in spec["paths"]
    assert "/ready" not in spec["paths"]

    # Path param merged (no duplicate item_id!) + Query param auto-introspected
    get_op = spec["paths"]["/items/{item_id}"]["get"]
    post_op = spec["paths"]["/items/{item_id}"]["post"]
    assert get_op["operationId"] != post_op["operationId"]
    path_params = [p for p in get_op["parameters"] if p["name"] == "item_id"]
    assert len(path_params) == 1
    assert path_params[0]["description"] == "Unique item identifier"
    assert path_params[0]["schema"]["type"] == "integer"
    q_params = [p for p in get_op["parameters"] if p["name"] == "limit"]
    assert len(q_params) == 1
    assert q_params[0]["schema"]["minimum"] == 1
    assert q_params[0]["schema"]["maximum"] == 100
    assert get_op["summary"] == "Manage an item."
    assert "$ref" in get_op["responses"]["200"]["content"]["application/json"]["schema"]

    # OpenAPI 3.2 QUERY method + auto-inferred body & return list
    q_op = spec["paths"]["/search"]["query"]
    assert "$ref" in q_op["requestBody"]["content"]["application/json"]["schema"]
    assert q_op["responses"]["200"]["content"]["application/json"]["schema"]["type"] == "array"

    # OpenAPI 3.2 itemSchema for SSE streaming
    sse_op = spec["paths"]["/events"]["get"]
    assert "$ref" in sse_op["responses"]["200"]["content"]["text/event-stream"]["itemSchema"]

    # Scalar UI endpoint mounted & HTML-escaped
    r_scalar = client.get("/scalar")
    assert r_scalar.status == 200
    html_body = r_scalar.text()
    assert "@scalar/api-reference" in html_body
    assert "&lt;v2&gt;" in html_body
    assert "<v2>" not in html_body

    # Escapes malicious spec_url in scalar_html
    escaped = scalar_html('/openapi.json"><script>alert(1)</script>')
    assert "<script>alert(1)</script>" not in escaped
