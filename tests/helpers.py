"""Shared HTTP fakes for the ETRA client tests."""

from __future__ import annotations

import json
from typing import Any

from yarl import URL


class FakeResponse:
    """Minimal aiohttp response for ``async with session.get()``."""

    def __init__(
        self,
        status: int,
        url: str,
        *,
        body: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.url = URL(url)
        self.headers = headers or {}
        self._body = body

    async def read(self) -> bytes:
        return self._body.encode()

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class FakeSession:
    """Scripted aiohttp session that records calls."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", str(url), kwargs))
        return self.handler("GET", str(url), kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", str(url), kwargs))
        return self.handler("POST", str(url), kwargs)


def json_response(url: str, payload: Any, status: int = 200) -> FakeResponse:
    return FakeResponse(status, url, body=json.dumps(payload))


def html_response(url: str, body: str, status: int = 200) -> FakeResponse:
    return FakeResponse(status, url, body=body)


def redirect(url: str, location: str, status: int = 302) -> FakeResponse:
    return FakeResponse(status, url, headers={"Location": location})
