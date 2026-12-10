"""Refuse requests that change state when they come from a web page of another site.

CORS only tells a browser whether a page may *read* a response. A page can still
make the browser send a "simple" POST (for example with no ``Content-Type``,
whose JSON body FastAPI reads all the same) without asking permission first.
Browsers always add an ``Origin`` header to such requests, so rejecting an
``Origin`` that is not one of the dashboard's closes that door. A plain GET (an
image, a link) carries no ``Origin``, but current browsers still label it
``Sec-Fetch-Site: cross-site``, and such a request is refused too unless it comes
from an allowed origin. The CLI and other programs send neither header and are not
affected.
"""

from __future__ import annotations

from typing import Iterable

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
FORBIDDEN_BODY = b'{"detail":"Origin not allowed"}'


class OriginGuardMiddleware:
    def __init__(self, app, allowed_origins: Iterable[str]):
        self.app = app
        self.allowed = frozenset(allowed_origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self._refuses(scope):
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(FORBIDDEN_BODY)).encode())]})
            await send({"type": "http.response.body", "body": FORBIDDEN_BODY})
            return
        await self.app(scope, receive, send)

    def _refuses(self, scope) -> bool:
        if "*" in self.allowed:
            return False
        headers = dict(scope["headers"])
        raw_origin = headers.get(b"origin")
        origin = raw_origin.decode("latin-1") if raw_origin is not None else None
        foreign_origin = origin is not None and origin not in self.allowed
        if foreign_origin and scope["method"] not in SAFE_METHODS:
            return True
        return headers.get(b"sec-fetch-site") == b"cross-site" and origin not in self.allowed
