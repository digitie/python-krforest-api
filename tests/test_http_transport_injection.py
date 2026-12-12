"""``http_transport=`` 주입 — 라이브러리 세션이 주입 transport로 보내고, 닫지 않는다."""

from __future__ import annotations

import httpx
import pytest

from krforest import ForestClient
from krforest._http import ForestHttp


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.closed = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) == 1:
            return httpx.Response(302, headers={"location": "/redirected-detail"})
        return httpx.Response(200, text='{"contentUrl":"https://www.data.go.kr/file"}')

    async def aclose(self) -> None:
        self.closed += 1


async def test_client_routes_requests_and_redirects_through_injected_transport() -> None:
    transport = RecordingTransport()
    async with ForestClient(api_key="TEST_KEY", http_transport=transport, max_rps=1000) as client:
        assert await client.files.download_url("15112801") == "https://www.data.go.kr/file"
    assert len(transport.requests) == 2
    assert transport.requests[1].url.path == "/redirected-detail"
    assert transport.requests[0].headers["User-Agent"].startswith(
        "Mozilla/5.0 (compatible; krforest/"
    )
    assert transport.closed == 0


async def test_default_session_unchanged() -> None:
    http = ForestHttp("TEST_KEY")
    try:
        assert isinstance(http.session, httpx.AsyncClient)
        assert isinstance(http.session._transport, httpx.AsyncHTTPTransport)
        assert http.session.follow_redirects is True
    finally:
        await http.aclose()


async def test_session_and_http_transport_together_is_rejected() -> None:
    async with httpx.AsyncClient() as session:
        with pytest.raises(ValueError, match="session or http_transport"):
            ForestClient(api_key="TEST_KEY", session=session, http_transport=RecordingTransport())


def test_http_transport_type_is_checked() -> None:
    with pytest.raises(TypeError, match="AsyncBaseTransport"):
        ForestClient(api_key="TEST_KEY", http_transport=object())  # type: ignore[arg-type]
