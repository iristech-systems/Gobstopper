"""HTML generators for interactive OpenAPI 3.1 / 3.2 documentation UIs.

Supported UIs:
- **Scalar** (``scalar_html``): Modern OpenAPI 3.1/3.2 explorer with interactive client & dark mode
- **ReDoc** (``redoc_html``): Three-panel reference documentation layout
- **Stoplight Elements** (``stoplight_elements_html``): Interactive API explorer

All user-provided URLs and titles are HTML-escaped to prevent attribute injection.
"""

from __future__ import annotations

import html


def scalar_html(spec_url: str, title: str = "API Docs - Scalar") -> str:
    """Generate a standalone HTML page with Scalar interactive OpenAPI 3.1/3.2 documentation."""
    safe_url = html.escape(spec_url, quote=True)
    safe_title = html.escape(title, quote=True)
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <title>{safe_title}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1" />
  </head>
  <body>
    <script
      id="api-reference"
      data-url="{safe_url}"
      data-configuration='{{"theme":"purple"}}'
    ></script>
    <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.25.120/dist/browser/standalone.min.js" crossorigin="anonymous"></script>
  </body>
</html>
"""


def redoc_html(spec_url: str, title: str = "API Docs - ReDoc") -> str:
    """Generate a standalone HTML page with ReDoc interactive documentation."""
    safe_url = html.escape(spec_url, quote=True)
    safe_title = html.escape(title, quote=True)
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <title>{safe_title}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1" />
  </head>
  <body>
    <redoc spec-url="{safe_url}"></redoc>
    <script src="https://cdn.redoc.ly/redoc/v2.2.0/bundles/redoc.standalone.js" crossorigin="anonymous"></script>
  </body>
</html>
"""


def stoplight_elements_html(
    spec_url: str, title: str = "API Docs - Stoplight Elements"
) -> str:
    """Generate a standalone HTML page with Stoplight Elements documentation."""
    safe_url = html.escape(spec_url, quote=True)
    safe_title = html.escape(title, quote=True)
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <title>{safe_title}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <script src="https://unpkg.com/@stoplight/elements@8.4.2/web-components.min.js" crossorigin="anonymous"></script>
    <link rel="stylesheet" href="https://unpkg.com/@stoplight/elements@8.4.2/styles.min.css" crossorigin="anonymous" />
  </head>
  <body>
    <elements-api apiDescriptionUrl="{safe_url}" router="hash"></elements-api>
  </body>
</html>
"""
