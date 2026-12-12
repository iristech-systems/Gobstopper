"""Multipart form data parser for file uploads (Rust SIMD GIL-free accelerated).

Automatically uses ``gobstopper._core.parse_multipart`` (SIMD ``memchr`` scanning
running inside ``py.allow_threads`` with ``max_parts`` and ``max_header_bytes``
DoS guards) when the Rust Core extension is available, with a pure-Python fallback.
"""

from __future__ import annotations

import asyncio
import re

from .file_storage import FileStorage

try:
    from .._core import parse_multipart as _rs_parse_multipart
except ImportError:  # pragma: no cover - pure Python fallback
    _rs_parse_multipart = None


def parse_multipart(
    body: bytes,
    content_type: str,
    *,
    max_parts: int = 1000,
    max_header_bytes: int = 16_384,
) -> tuple[dict[str, list[str]], dict[str, FileStorage]]:
    """Parse a ``multipart/form-data`` request body into ``(form_data, files)``."""
    if _rs_parse_multipart is not None:
        raw_fields, raw_files = _rs_parse_multipart(
            body, content_type, max_parts, max_header_bytes
        )
        form_data: dict[str, list[str]] = {}
        for name, val in raw_fields:
            form_data.setdefault(name, []).append(val)
        files: dict[str, FileStorage] = {}
        for field_name, filename, part_ct, data_bytes in raw_files:
            files[field_name] = FileStorage(
                file=data_bytes,
                filename=filename,
                name=field_name,
                content_type=part_ct,
            )
        return form_data, files

    return _parse_multipart_python(
        body, content_type, max_parts=max_parts, max_header_bytes=max_header_bytes
    )


async def parse_multipart_async(
    body: bytes,
    content_type: str,
    *,
    max_parts: int = 1000,
    max_header_bytes: int = 16_384,
    thread_offload_bytes: int = 65_536,
) -> tuple[dict[str, list[str]], dict[str, FileStorage]]:
    """Async multipart parser: offloads large uploads off the event loop & GIL."""
    if len(body) >= thread_offload_bytes:
        return await asyncio.to_thread(
            parse_multipart,
            body,
            content_type,
            max_parts=max_parts,
            max_header_bytes=max_header_bytes,
        )
    return parse_multipart(
        body,
        content_type,
        max_parts=max_parts,
        max_header_bytes=max_header_bytes,
    )


def _parse_multipart_python(
    body: bytes,
    content_type: str,
    *,
    max_parts: int = 1000,
    max_header_bytes: int = 16_384,
) -> tuple[dict[str, list[str]], dict[str, FileStorage]]:
    boundary_match = re.search(r"boundary=([^;]+)", content_type)
    if not boundary_match:
        raise ValueError("No boundary found in Content-Type header")

    boundary = boundary_match.group(1).strip('"')
    boundary_bytes = f"--{boundary}".encode()

    form_data: dict[str, list[str]] = {}
    files: dict[str, FileStorage] = {}

    parts = body.split(boundary_bytes)
    if len(parts) > max_parts + 2:
        raise ValueError(f"Multipart body exceeds max_parts limit ({max_parts})")

    for part in parts:
        if not part or part in (b"--\r\n", b"--") or part.startswith(b"--"):
            continue
        try:
            header_end = part.index(b"\r\n\r\n")
        except ValueError:
            continue
        if header_end > max_header_bytes:
            raise ValueError(
                f"Multipart part headers exceed max_header_bytes ({max_header_bytes})"
            )

        headers_bytes = part[:header_end]
        content = part[header_end + 4 :]
        if content.endswith(b"\r\n"):
            content = content[:-2]

        headers_text = headers_bytes.decode("utf-8", errors="ignore")
        headers: dict[str, str] = {}
        for line in headers_text.split("\r\n"):
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()

        disposition = headers.get("content-disposition", "")
        if not disposition:
            continue
        name_match = re.search(r'name="([^"]+)"', disposition)
        if not name_match:
            continue
        field_name = name_match.group(1)

        filename_match = re.search(r'filename="([^"]*)"', disposition)
        if filename_match:
            filename = filename_match.group(1)
            part_ct = headers.get("content-type", "application/octet-stream")
            files[field_name] = FileStorage(
                file=content,
                filename=filename,
                name=field_name,
                content_type=part_ct,
            )
        else:
            value = content.decode("utf-8", errors="ignore")
            form_data.setdefault(field_name, []).append(value)

    return form_data, files
