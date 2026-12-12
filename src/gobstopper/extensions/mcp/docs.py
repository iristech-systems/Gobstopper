"""XSS-safe interactive MCP documentation UI generator.

Displays tools (with ``title``, ``inputSchema``, ``outputSchema``, and ``annotations``
badges), resources, resource templates, and prompts. Never overwrites ``GET {path}``;
mounts strictly at ``{path}/ui`` and ``{path}/manifest.json`` with the same optional
``auth`` and ``component_auth`` guards as the MCP endpoint itself.
"""

from __future__ import annotations

import html
import inspect
import json
from typing import Any

from ...http.response import JSONResponse, Response

PAGE_STYLE = """
:root {
    --sidebar-width: 280px;
    --header-height: 60px;
    --bg-primary: #0f0f1a;
    --bg-secondary: #1a1a2e;
    --bg-tertiary: #252542;
    --accent-primary: #6366f1;
    --accent-secondary: #818cf8;
    --text-primary: #f1f5f9;
    --text-secondary: #94a3b8;
    --text-muted: #64748b;
    --border-color: #334155;
    --success: #10b981;
    --error: #ef4444;
    --warning: #f59e0b;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: system-ui, -apple-system, sans-serif; background: var(--bg-primary); color: var(--text-primary); line-height: 1.6; }
.sidebar { position: fixed; left: 0; top: 0; bottom: 0; width: var(--sidebar-width); background: var(--bg-secondary); border-right: 1px solid var(--border-color); overflow-y: auto; padding: 1.5rem; }
.sidebar-header { margin-bottom: 1.5rem; padding-bottom: 1rem; border-bottom: 1px solid var(--border-color); }
.sidebar-header h1 { font-size: 1.2rem; font-weight: 700; }
.subtitle { font-size: 0.75rem; color: var(--text-muted); }
.nav-item { display: flex; align-items: center; gap: 0.75rem; padding: 0.5rem 0.75rem; border-radius: 8px; color: var(--text-secondary); text-decoration: none; font-size: 0.875rem; margin-bottom: 0.25rem; }
.nav-item:hover { background: var(--bg-tertiary); color: var(--text-primary); }
.count { margin-left: auto; background: var(--bg-tertiary); padding: 0.1rem 0.5rem; border-radius: 999px; font-size: 0.7rem; }
.main-content { margin-left: var(--sidebar-width); min-height: 100vh; }
.header { position: sticky; top: 0; height: var(--header-height); background: rgba(15, 15, 26, 0.92); border-bottom: 1px solid var(--border-color); display: flex; align-items: center; justify-content: space-between; padding: 0 2rem; }
.section { padding: 2rem; border-bottom: 1px solid var(--border-color); }
.card { background: var(--bg-secondary); border: 1px solid var(--border-color); border-radius: 12px; padding: 1.25rem; margin-bottom: 1rem; }
.card-title { font-size: 1rem; font-weight: 600; display: flex; align-items: center; flex-wrap: wrap; gap: 0.5rem; margin-bottom: 0.4rem; }
.card-desc { color: var(--text-secondary); font-size: 0.875rem; margin-bottom: 0.75rem; }
.badge { display: inline-flex; padding: 0.2rem 0.55rem; border-radius: 999px; font-size: 0.7rem; font-weight: 600; text-transform: uppercase; }
.badge-tool { background: rgba(99, 102, 241, 0.2); color: #818cf8; }
.badge-resource { background: rgba(16, 185, 129, 0.2); color: #34d399; }
.badge-template { background: rgba(139, 92, 246, 0.2); color: #a78bfa; }
.badge-prompt { background: rgba(245, 158, 11, 0.2); color: #fbbf24; }
.badge-hint { background: rgba(148, 163, 184, 0.15); color: #cbd5e1; }
.badge-danger { background: rgba(239, 68, 68, 0.2); color: #fca5a5; }
.schema-container { background: var(--bg-primary); border: 1px solid var(--border-color); border-radius: 8px; margin-top: 0.5rem; overflow: hidden; }
.schema-header { padding: 0.6rem 0.9rem; background: var(--bg-tertiary); cursor: pointer; font-size: 0.78rem; font-weight: 600; text-transform: uppercase; }
.schema-body { padding: 0.9rem; overflow-x: auto; }
.schema-body pre { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.8rem; color: var(--text-secondary); }
.btn { padding: 0.5rem 1rem; border-radius: 8px; font-size: 0.85rem; cursor: pointer; border: none; }
.btn-primary { background: var(--accent-primary); color: #fff; }
.btn-secondary { background: var(--bg-tertiary); color: var(--text-primary); border: 1px solid var(--border-color); }
.form-group { margin-bottom: 0.75rem; }
.form-label { display: block; font-size: 0.8rem; color: var(--text-secondary); margin-bottom: 0.3rem; }
.form-input, .form-textarea, .form-select { width: 100%; padding: 0.5rem 0.75rem; background: var(--bg-primary); border: 1px solid var(--border-color); border-radius: 6px; color: var(--text-primary); font-size: 0.85rem; }
.response-area { margin-top: 0.75rem; padding: 0.75rem; background: var(--bg-primary); border: 1px solid var(--border-color); border-radius: 8px; }
.response-area pre { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.8rem; white-space: pre-wrap; word-break: break-word; }
.response-success { border-color: var(--success); }
.response-error { border-color: var(--error); }
"""


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def tool_card(tool: dict[str, Any], index: int, endpoint: str) -> str:
    """Generate an XSS-safe HTML card for an MCP tool."""
    raw_name = str(tool.get("name", "unnamed"))
    title = tool.get("title")
    desc = str(tool.get("description", "No description provided"))
    input_schema = tool.get("inputSchema", {})
    output_schema = tool.get("outputSchema")
    annotations = tool.get("annotations") or {}

    if isinstance(input_schema, str):
        try:
            input_schema = json.loads(input_schema)
        except Exception:
            input_schema = {"type": "object"}

    schema_json = _esc(json.dumps(input_schema, indent=2))
    props = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    required = set(input_schema.get("required", ())) if isinstance(input_schema, dict) else set()

    hint_badges = ""
    if annotations.get("readOnlyHint"):
        hint_badges += '<span class="badge badge-hint">read-only</span>'
    if annotations.get("destructiveHint"):
        hint_badges += '<span class="badge badge-danger">destructive</span>'
    if annotations.get("idempotentHint"):
        hint_badges += '<span class="badge badge-hint">idempotent</span>'
    if annotations.get("openWorldHint") is False:
        hint_badges += '<span class="badge badge-hint">closed-world</span>'

    form_fields_parts: list[str] = []
    for field_name, field_schema in props.items():
        if not isinstance(field_schema, dict):
            field_schema = {}
        f_esc = _esc(field_name)
        field_type = field_schema.get("type", "string")
        field_desc = _esc(field_schema.get("description", ""))
        req_mark = " *" if field_name in required else ""
        default_val = field_schema.get("default")
        default_esc = _esc(default_val) if default_val is not None else ""

        if field_type == "boolean":
            form_fields_parts.append(
                f'<div class="form-group"><label class="form-label">{f_esc}{req_mark}</label>'
                f'<select name="args.{f_esc}" class="form-select">'
                f'<option value="">(unset)</option><option value="true">True</option><option value="false">False</option>'
                f"</select></div>"
            )
        elif field_type in ("integer", "number"):
            form_fields_parts.append(
                f'<div class="form-group"><label class="form-label">{f_esc}{req_mark}</label>'
                f'<input type="number" step="any" name="args.{f_esc}" class="form-input" value="{default_esc}" placeholder="{field_desc}"></div>'
            )
        elif field_type in ("array", "object"):
            form_fields_parts.append(
                f'<div class="form-group"><label class="form-label">{f_esc}{req_mark}</label>'
                f'<textarea name="args.{f_esc}" class="form-textarea" placeholder="{field_desc}"></textarea></div>'
            )
        else:
            form_fields_parts.append(
                f'<div class="form-group"><label class="form-label">{f_esc}{req_mark}</label>'
                f'<input type="text" name="args.{f_esc}" class="form-input" value="{default_esc}" placeholder="{field_desc}"></div>'
            )

    output_block = ""
    if output_schema is not None:
        out_json = _esc(json.dumps(output_schema, indent=2))
        output_block = (
            f'<details class="schema-container">'
            f'<summary class="schema-header">Output Schema (Structured)</summary>'
            f'<div class="schema-body"><pre>{out_json}</pre></div>'
            f"</details>"
        )

    title_suffix = f' <span style="color: var(--text-muted); font-weight: 400;">({_esc(title)})</span>' if title else ""
    safe_name = _esc(raw_name)
    safe_endpoint = _esc(endpoint)

    return f"""
<div class="card" id="tool-{index}">
    <div class="card-title"><span class="badge badge-tool">Tool</span>{safe_name}{title_suffix}{hint_badges}</div>
    <div class="card-desc">{_esc(desc)}</div>
    <details class="schema-container">
        <summary class="schema-header">Input Schema</summary>
        <div class="schema-body"><pre>{schema_json}</pre></div>
    </details>
    {output_block}
    <div style="margin-top: 0.75rem;">
        <button type="button" class="btn btn-secondary" data-toggle-form="{index}">Test This Tool</button>
    </div>
    <div id="test-form-{index}" style="display: none; margin-top: 0.75rem;">
        <form class="mcp-tool-form" data-index="{index}" data-tool-name="{safe_name}" data-endpoint="{safe_endpoint}">
            {"".join(form_fields_parts)}
            <div style="display: flex; gap: 0.5rem;">
                <button type="submit" class="btn btn-primary" id="submitBtn-{index}">Run Tool</button>
                <button type="button" class="btn btn-secondary" data-toggle-form="{index}">Cancel</button>
            </div>
        </form>
        <div id="response-{index}" class="response-area" style="display: none;"><pre id="responseText-{index}"></pre></div>
    </div>
</div>
"""


def resource_card(resource: dict[str, Any], is_template: bool = False) -> str:
    uri = _esc(resource.get("uriTemplate") or resource.get("uri", "unknown"))
    desc = _esc(resource.get("description", "No description"))
    mime_type = _esc(resource.get("mimeType", "application/json"))
    badge_cls = "badge-template" if is_template else "badge-resource"
    badge_lbl = "Template" if is_template else "Resource"
    return (
        f'<div class="card"><div class="card-title"><span class="badge {badge_cls}">{badge_lbl}</span>{uri}</div>'
        f'<div class="card-desc">{desc}</div>'
        f'<div style="font-size:0.75rem;color:var(--text-muted);">MIME: <code>{mime_type}</code></div></div>'
    )


def prompt_card(prompt: dict[str, Any]) -> str:
    name = _esc(prompt.get("name", "unnamed"))
    desc = _esc(prompt.get("description", "No description"))
    arguments = prompt.get("arguments", [])
    args_parts: list[str] = []
    for arg in arguments:
        an = _esc(arg.get("name", ""))
        ad = _esc(arg.get("description", ""))
        req = ' <span style="color:var(--error);">(required)</span>' if arg.get("required") else ""
        args_parts.append(
            f'<div style="font-size:0.8rem;padding:0.4rem;background:var(--bg-primary);border-radius:6px;margin-top:0.25rem;">'
            f"<strong>{an}</strong>{req}"
            + (f'<div style="color:var(--text-secondary);">{ad}</div>' if ad else "")
            + "</div>"
        )
    return (
        f'<div class="card"><div class="card-title"><span class="badge badge-prompt">Prompt</span>{name}</div>'
        f'<div class="card-desc">{desc}</div>{"".join(args_parts)}</div>'
    )


def mcp_docs_html(
    manifest: dict[str, Any],
    endpoint: str = "/mcp",
    title: str = "MCP Documentation",
) -> str:
    """Generate a complete, XSS-safe MCP interactive documentation HTML page."""
    server_name = _esc(manifest.get("name", "MCP Server"))
    server_version = _esc(manifest.get("version", "1.0.0"))
    protocol_version = _esc(manifest.get("protocolVersion", "2026-07-28"))
    safe_title = _esc(title)
    safe_manifest_url = _esc(f"{endpoint.rstrip('/')}/manifest.json")

    tools = manifest.get("tools", [])
    resources = manifest.get("resources", [])
    resource_templates = manifest.get("resourceTemplates", [])
    prompts = manifest.get("prompts", [])

    tools_html = (
        "\n".join(tool_card(t, i, endpoint) for i, t in enumerate(tools))
        if tools
        else "<p style='color:var(--text-muted);'>No tools available.</p>"
    )
    resources_html = (
        "\n".join(resource_card(r, False) for r in resources)
        + "\n".join(resource_card(r, True) for r in resource_templates)
        if (resources or resource_templates)
        else "<p style='color:var(--text-muted);'>No resources available.</p>"
    )
    prompts_html = (
        "\n".join(prompt_card(p) for p in prompts)
        if prompts
        else "<p style='color:var(--text-muted);'>No prompts available.</p>"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{safe_title}</title>
    <style>{PAGE_STYLE}</style>
</head>
<body>
    <nav class="sidebar">
        <div class="sidebar-header">
            <h1>{server_name}</h1>
            <div class="subtitle">v{server_version} · MCP {protocol_version}</div>
        </div>
        <a href="#tools" class="nav-item"><span>Tools</span><span class="count">{len(tools)}</span></a>
        <a href="#resources" class="nav-item"><span>Resources</span><span class="count">{len(resources) + len(resource_templates)}</span></a>
        <a href="#prompts" class="nav-item"><span>Prompts</span><span class="count">{len(prompts)}</span></a>
        <div style="margin-top:1.5rem;padding-top:1rem;border-top:1px solid var(--border-color);">
            <a href="{safe_manifest_url}" class="nav-item" target="_blank" rel="noopener"><span>Manifest JSON</span></a>
        </div>
    </nav>
    <main class="main-content">
        <header class="header">
            <h2>{safe_title}</h2>
            <input id="mcp-bearer-token" type="password" placeholder="Optional Bearer token" class="form-input" style="max-width:260px;" />
        </header>
        <section id="tools" class="section">
            <h2 style="margin-bottom:1rem;">Tools</h2>
            {tools_html}
        </section>
        <section id="resources" class="section">
            <h2 style="margin-bottom:1rem;">Resources &amp; Templates</h2>
            {resources_html}
        </section>
        <section id="prompts" class="section">
            <h2 style="margin-bottom:1rem;">Prompts</h2>
            {prompts_html}
        </section>
    </main>
    <script>
        document.addEventListener('click', (e) => {{
            const btn = e.target.closest('[data-toggle-form]');
            if (!btn) return;
            const form = document.getElementById('test-form-' + btn.dataset.toggleForm);
            if (form) form.style.display = form.style.display === 'none' ? 'block' : 'none';
        }});
        document.addEventListener('submit', async (e) => {{
            const form = e.target.closest('.mcp-tool-form');
            if (!form) return;
            e.preventDefault();
            const index = form.dataset.index;
            const toolName = form.dataset.toolName;
            const endpoint = form.dataset.endpoint;
            const args = {{}};
            for (const [key, value] of new FormData(form).entries()) {{
                if (!key.startsWith('args.') || value.trim() === '') continue;
                const field = key.slice(5);
                try {{ args[field] = JSON.parse(value); }} catch {{ args[field] = value; }}
            }}
            const headers = {{ 'Content-Type': 'application/json', 'Accept': 'application/json' }};
            const tok = document.getElementById('mcp-bearer-token')?.value?.trim();
            if (tok) headers['Authorization'] = 'Bearer ' + tok;
            const area = document.getElementById('response-' + index);
            const txt = document.getElementById('responseText-' + index);
            try {{
                const res = await fetch(endpoint, {{
                    method: 'POST',
                    headers,
                    body: JSON.stringify({{ jsonrpc: '2.0', id: Number(index) + 1, method: 'tools/call', params: {{ name: toolName, arguments: args }} }})
                }});
                const data = await res.json();
                area.style.display = 'block';
                area.className = 'response-area ' + (data.error ? 'response-error' : 'response-success');
                txt.textContent = JSON.stringify(data, null, 2);
            }} catch (err) {{
                area.style.display = 'block';
                area.className = 'response-area response-error';
                txt.textContent = 'Error: ' + err.message;
            }}
        }});
    </script>
</body>
</html>
"""


async def _authenticate_docs(request: Any, auth: Any, component_auth: Any):
    effective_auth = auth or (
        getattr(component_auth, "auth", None) if component_auth else None
    )
    if effective_auth is None:
        return None, None
    token = request.headers.get("authorization")
    if hasattr(effective_auth, "get_auth_context_async"):
        ctx = await effective_auth.get_auth_context_async(token)
    else:
        ctx = effective_auth.get_auth_context(token)
        if inspect.isawaitable(ctx):
            ctx = await ctx
    if not getattr(ctx, "authenticated", False):
        return None, JSONResponse({"error": "Unauthorized"}, status=401)
    return ctx, None


async def mcp_docs_handler(
    request: Any,
    server: Any,
    endpoint: str = "/mcp",
    *,
    auth: Any = None,
    component_auth: Any = None,
) -> Response:
    """Handle MCP docs UI requests (enforcing auth & component RBAC when configured)."""
    if request.method != "GET":
        return Response("Method not allowed", status=405)
    auth_ctx, err = await _authenticate_docs(request, auth, component_auth)
    if err is not None:
        return err
    manifest = await _filtered_manifest(server, auth_ctx, component_auth)
    server_name = getattr(server, "name", "MCP Server")
    return Response(
        mcp_docs_html(manifest, endpoint, f"{server_name} - Documentation"),
        content_type="text/html; charset=utf-8",
    )


async def _filtered_manifest(server: Any, auth_ctx: Any, component_auth: Any) -> dict[str, Any]:
    manifest = dict(server.get_manifest())
    if component_auth is not None and auth_ctx is not None:
        manifest["tools"] = component_auth.filter_tools(manifest.get("tools", []), auth_ctx)
        manifest["resources"] = component_auth.filter_resources(
            manifest.get("resources", []), auth_ctx
        )
        manifest["resourceTemplates"] = component_auth.filter_resource_templates(
            manifest.get("resourceTemplates", []), auth_ctx
        )
        manifest["prompts"] = component_auth.filter_prompts(
            manifest.get("prompts", []), auth_ctx
        )
    return manifest


async def mcp_manifest_handler(
    request: Any,
    server: Any,
    *,
    auth: Any = None,
    component_auth: Any = None,
) -> Response:
    """Handle MCP manifest JSON requests (mounted at ``{path}/manifest.json``)."""
    auth_ctx, err = await _authenticate_docs(request, auth, component_auth)
    if err is not None:
        return err
    manifest = await _filtered_manifest(server, auth_ctx, component_auth)
    return JSONResponse(manifest)


def attach_mcp_docs(
    app: Any,
    path: str,
    server: Any,
    *,
    name: str | None = None,
    auth: Any = None,
    component_auth: Any = None,
) -> dict[str, str]:
    """Attach MCP documentation UI and manifest JSON without clobbering ``GET {path}``.

    Registers:
    - ``GET {path}/manifest.json`` — filtered MCP manifest JSON
    - ``GET {path}/ui`` — XSS-safe interactive documentation UI
    """
    from ...http.routing import RouteHandler

    docs_name = name or getattr(server, "name", "MCP")
    base_path = path.rstrip("/")
    manifest_path = f"{base_path}/manifest.json"
    ui_path = f"{base_path}/ui"

    async def manifest_handler(request: Any) -> Response:
        return await mcp_manifest_handler(
            request, server, auth=auth, component_auth=component_auth
        )

    async def docs_handler(request: Any) -> Response:
        return await mcp_docs_handler(
            request, server, base_path, auth=auth, component_auth=component_auth
        )

    manifest_route = RouteHandler(manifest_path, manifest_handler, ["GET"])
    docs_route = RouteHandler(ui_path, docs_handler, ["GET"])

    if getattr(app, "rust_router_available", False):
        app.http_router.insert(
            manifest_path, "GET", manifest_route, f"{docs_name}_manifest"
        )
        app.http_router.insert(ui_path, "GET", docs_route, f"{docs_name}_docs")
    else:
        app.routes.append(manifest_route)
        app.routes.append(docs_route)

    app._all_routes.append(manifest_route)
    app._all_routes.append(docs_route)

    return {"manifest": manifest_path, "docs": ui_path}


__all__ = ["attach_mcp_docs", "mcp_docs_html", "mcp_docs_handler", "mcp_manifest_handler"]
