"""
Request ID middleware — threads X-Request-ID through the request lifecycle.

Echoes an incoming ``X-Request-ID`` header when present; generates a random
UUID4 otherwise. The ID is attached to ``request.request_id`` so route
handlers and other middleware can reference it (e.g. for structured logging or
error correlation).
"""

import re
import uuid

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class RequestIDMiddleware:
    """Middleware that assigns every request a unique ``X-Request-ID``.

    Priority recommendation: 100 (outermost) so the ID is available in all
    downstream middleware, route handlers, and error pages.

    Example::

        app.add_middleware(RequestIDMiddleware(), priority=100)
    """

    HEADER = "x-request-id"

    async def __call__(self, request, next_handler):
        incoming = request.headers.get(self.HEADER)
        if incoming and _SAFE_REQUEST_ID_RE.fullmatch(incoming):
            req_id = incoming
        else:
            req_id = str(uuid.uuid4())
        request.id = req_id
        response = await next_handler(request)
        if hasattr(response, "headers"):
            response.headers[self.HEADER] = req_id
        return response
