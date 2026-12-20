"""산림청과 data.go.kr API 비동기 HTTP helper."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, cast

import httpx

from ._convert import (
    mask_params,
    normalize_items,
    public_params,
    redact_secret,
    to_int_or_none,
    without_none,
    xml_to_dict,
)
from ._httpx import send_after_token
from ._ratelimit import AsyncTokenBucket
from ._transport import borrow_transport, reject_session_with_transport
from .exceptions import (
    ForestAuthError,
    ForestNoDataError,
    ForestParseError,
    ForestRateLimitError,
    ForestRequestError,
    ForestServerError,
)
from .models import CallContext


class ResponseLike(Protocol):
    status_code: int
    text: str
    content: bytes

    def json(self) -> Any: ...


class AsyncSessionLike(Protocol):
    async def get(self, url: str, **kwargs: Any) -> ResponseLike: ...

    async def post(self, url: str, **kwargs: Any) -> ResponseLike: ...

    async def aclose(self) -> None: ...


def _new_session(
    timeout: float, *, http_transport: httpx.AsyncBaseTransport | None = None
) -> AsyncSessionLike:
    """기본 세션. ``http_transport``를 주면 그 transport로 보내고 닫지 않는다(호출자 소유)."""

    extra: dict[str, Any] = {}
    if http_transport is not None:
        extra["transport"] = borrow_transport(http_transport)
    return cast(
        AsyncSessionLike,
        httpx.AsyncClient(
            **extra,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; krforest/0.2; "
                    "+https://github.com/digitie/python-krforest-api)"
                )
            },
        ),
    )


@dataclass(frozen=True, slots=True)
class NormalizedPayload:
    items: list[dict[str, Any]]
    page_no: int | None
    num_of_rows: int | None
    total_count: int | None
    raw: dict[str, Any]
    header: dict[str, Any]
    context: CallContext


class ForestHttp:
    """data.go.kr와 forest.go.kr 응답 envelope를 처리하는 비동기 HTTP 클라이언트."""

    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 10.0,
        session: AsyncSessionLike | None = None,
        service_key_param: str = "ServiceKey",
        max_rps: float = 5.0,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        reject_session_with_transport(session, http_transport)
        api_key = "".join(str(api_key).split())
        if not service_key_param:
            raise ValueError("service_key_param must not be empty")
        self.api_key = api_key
        self.timeout = timeout
        self._rate_limiter = AsyncTokenBucket(max_rps=max_rps)
        self.session = session or _new_session(timeout, http_transport=http_transport)
        self._owns_session = session is None
        self.service_key_param = service_key_param

    async def aclose(self) -> None:
        """내부에서 만든 HTTP 세션을 닫는다."""

        if self._owns_session:
            await self.session.aclose()

    async def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        provider: str,
        endpoint: str,
        response_format: str = "xml",
        service_key_param: str | None = None,
        response_type_param: str | None = None,
        response_type_value: str | None = None,
    ) -> NormalizedPayload:
        if not self.api_key:
            raise ForestAuthError("api_key is required", failure_kind="auth")
        key_param = service_key_param or self.service_key_param
        query: dict[str, Any] = {}
        if provider == "data.go.kr" and response_format.lower() == "json":
            # response_type_value는 JSON을 요청할 때만 쓰인다(예: 청정넷은 소문자
            # "json"이 아니라 대문자 "JSON"만 인식). XML 응답 형식에는 적용되지 않는다.
            query[response_type_param or "_type"] = response_type_value or "json"
        if params:
            query.update(params)
        query[key_param] = self.api_key

        safe_context = CallContext(
            provider=provider,
            endpoint=endpoint,
            request_url=url,
            request_params=public_params(query),
            collected_at=datetime.now(UTC),
        )
        await self._rate_limiter.acquire()
        try:
            if isinstance(self.session, httpx.AsyncClient):
                response = await send_after_token(
                    self.session,
                    self.session.build_request(
                        "GET", url, params=without_none(query), timeout=self.timeout
                    ),
                    self._rate_limiter,
                )
            else:
                response = await self.session.get(
                    url, params=without_none(query), timeout=self.timeout
                )
        except httpx.HTTPError as exc:
            message = redact_secret(str(exc), self.api_key)
            raise ForestRequestError(
                f"request failed: {message}",
                provider=provider,
                endpoint=endpoint,
                params=mask_params(query),
                failure_kind="network",
            ) from None
        _raise_for_status(
            response,
            provider=provider,
            endpoint=endpoint,
            api_key=self.api_key,
            params=query,
        )

        payload = _decode_payload(
            response,
            provider=provider,
            endpoint=endpoint,
            api_key=self.api_key,
            response_format=response_format,
        )
        return _normalize_payload(
            payload,
            provider=provider,
            endpoint=endpoint,
            api_key=self.api_key,
            context=safe_context,
        )

    async def get_bytes(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
        provider: str = "data.go.kr",
        endpoint: str | None = None,
    ) -> bytes:
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be >= 0")
        safe_endpoint = endpoint or redact_secret(url, self.api_key)
        await self._rate_limiter.acquire()
        if isinstance(self.session, httpx.AsyncClient) and max_bytes is not None:
            try:
                stream_response = await send_after_token(
                    self.session,
                    self.session.build_request("GET", url, timeout=self.timeout),
                    self._rate_limiter,
                    stream=True,
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                message = redact_secret(str(exc), self.api_key)
                raise ForestRequestError(
                    f"request failed: {message}",
                    provider=provider,
                    endpoint=safe_endpoint,
                    failure_kind="network",
                ) from None
            try:
                if int(stream_response.status_code) >= 300:
                    _raise_for_status(
                        httpx.Response(stream_response.status_code),
                        provider=provider,
                        endpoint=safe_endpoint,
                        api_key=self.api_key,
                        params={},
                    )
                if max_bytes == 0:
                    return b""
                buf = bytearray()
                async for chunk in stream_response.aiter_bytes():
                    buf.extend(chunk[: max_bytes - len(buf)])
                    if len(buf) >= max_bytes:
                        break
                return bytes(buf[:max_bytes])
            except httpx.HTTPError as exc:
                message = redact_secret(str(exc), self.api_key)
                raise ForestRequestError(
                    f"request failed: {message}",
                    provider=provider,
                    endpoint=safe_endpoint,
                    failure_kind="network",
                ) from None
            finally:
                await stream_response.aclose()

        try:
            if isinstance(self.session, httpx.AsyncClient):
                response: ResponseLike = await send_after_token(
                    self.session,
                    self.session.build_request("GET", url, timeout=self.timeout),
                    self._rate_limiter,
                    follow_redirects=False,
                )
            else:
                response = await self.session.get(
                    url, timeout=self.timeout, follow_redirects=False
                )
        except httpx.HTTPError as exc:
            message = redact_secret(str(exc), self.api_key)
            raise ForestRequestError(
                f"request failed: {message}",
                provider=provider,
                endpoint=safe_endpoint,
                failure_kind="network",
            ) from None
        _raise_for_status(
            response,
            provider=provider,
            endpoint=safe_endpoint,
            api_key=self.api_key,
            params={},
        )
        data = getattr(response, "content", b"")
        if isinstance(data, bytes):
            return data if max_bytes is None else data[:max_bytes]
        encoded = str(data).encode()
        return encoded if max_bytes is None else encoded[:max_bytes]


def _decode_payload(
    response: ResponseLike,
    *,
    provider: str,
    endpoint: str,
    api_key: str,
    response_format: str,
) -> dict[str, Any]:
    text = response.text.strip()
    try_json = response_format.lower() == "json" or text.startswith("{")
    if try_json:
        try:
            payload = response.json()
        except ValueError:
            if not text.startswith("<"):
                message = redact_secret(text, api_key)[:300]
                raise ForestParseError(
                    f"response was not valid JSON: {message}",
                    provider=provider,
                    endpoint=endpoint,
                    failure_kind="parse",
                ) from None
        else:
            if not isinstance(payload, dict):
                raise ForestParseError(
                    "JSON response root must be an object",
                    provider=provider,
                    endpoint=endpoint,
                    response=_redact_payload(payload, api_key),
                    failure_kind="parse",
                )
            return payload
    if text.startswith("<"):
        try:
            return xml_to_dict(text)
        except Exception as exc:
            message = redact_secret(str(exc), api_key)
            raise ForestParseError(
                f"response was not valid XML: {message}",
                provider=provider,
                endpoint=endpoint,
                failure_kind="parse",
            ) from None
    message = redact_secret(text, api_key)[:300]
    raise ForestParseError(
        f"unsupported response body: {message}",
        provider=provider,
        endpoint=endpoint,
        failure_kind="parse",
    )


def _as_flat_result_body(payload: dict[str, Any]) -> dict[str, Any] | None:
    """response.header/body로 감싸지 않는 flat envelope의 body를 찾는다.

    JSON은 ``resultCode``가 최상위에 바로 온다. XML은 ``xml_to_dict``가 항상
    root tag 이름으로 한 번 더 감싸므로(예: ``<ResponseBaseDTO>`` ->
    ``{"ResponseBaseDTO": {...}}``), root tag가 ``response``가 아닌 provider의
    XML도 같은 방식으로 인식해야 한다. 두 경우 모두 아니면 ``None``을 반환한다.
    """

    if "resultCode" in payload:
        return payload
    if len(payload) == 1:
        (root_value,) = payload.values()
        if isinstance(root_value, dict) and "resultCode" in root_value:
            return root_value
    return None


def _normalize_payload(
    payload: dict[str, Any],
    *,
    provider: str,
    endpoint: str,
    api_key: str,
    context: CallContext,
) -> NormalizedPayload:
    if "OpenAPI_ServiceResponse" in payload:
        _raise_openapi_service_error(
            payload["OpenAPI_ServiceResponse"],
            provider=provider,
            endpoint=endpoint,
            api_key=api_key,
        )

    flat_body = _as_flat_result_body(payload)
    if "response" in payload:
        try:
            response = payload["response"]
            header = response.get("header", {})
            body = response.get("body", {})
        except AttributeError:
            raise ForestParseError(
                "response did not contain response.header/body",
                provider=provider,
                endpoint=endpoint,
                response=_redact_payload(payload, api_key),
                failure_kind="parse",
            ) from None
    elif isinstance(payload.get("header"), dict) and isinstance(
        payload.get("body"), dict
    ):
        # data.go.kr **표준데이터** gateway(`api.data.go.kr/openapi/tn_pubr_*`)는
        # `response` 래퍼 없이 `header`/`body`를 최상위에 둔다. 2026-09-19 실측:
        # `tn_pubr_public_rcrfrst_api`가
        # `{"header":{"resultCode":"00",...},"body":{"items":...,"totalCount":186}}`를
        # 돌려준다. 2026-06-12에는 같은 엔드포인트가 래퍼를 줬으므로(그때 파서는
        # `payload["response"]`를 엄격히 요구했고 적재가 성공했다) **상류가 바뀐
        # 것**이다. 이 카탈로그에서 그 gateway를 쓰는 것은
        # `standard_recreation_forests` 하나뿐이고 나머지 13건은
        # `apis.data.go.kr/<부처코드>/...`로 아직 래퍼를 준다.
        #
        # **`payload.get("response", payload)` 식의 통짜 관용화는 쓰지 않는다.**
        # 그러면 `header`/`body`가 아예 없는 쓰레기 payload도 `resultCode=""`로
        # 미끄러져 **빈 페이지가 성공으로 보인다** — 스냅샷 적재에서 그것은 조용한
        # 전면 은퇴로 번진다. 두 키가 **둘 다 dict일 때만** 여는 좁은 가지라
        # 기존 거부 집합이 그대로 남는다.
        header = payload["header"]
        body = payload["body"]
    elif flat_body is not None:
        # 청정넷(AICAN) 계열 등 일부 provider는 response.header/body로 감싸지 않고
        # resultCode/resultMsg/items를 최상위에(JSON) 또는 임의의 XML root
        # 태그(예: <ResponseBaseDTO>) 바로 아래에 반환한다. 빠진 키는 빈 문자열로
        # 취급해 header.get(key, "")가 기대하는 "키 없음" 의미를 유지한다(값이
        # 명시적으로 None/null이었던 경우에도 문자열 "None"이 새지 않도록 한다).
        header = {
            "resultCode": flat_body.get("resultCode") or "",
            "resultMsg": flat_body.get("resultMsg") or "",
        }
        body = flat_body
    else:
        raise ForestParseError(
            "response contained neither response.header/body nor a "
            "top-level resultCode",
            provider=provider,
            endpoint=endpoint,
            response=_redact_payload(payload, api_key),
            failure_kind="parse",
        )

    if not isinstance(header, dict) or not isinstance(body, dict):
        raise ForestParseError(
            "response.header and response.body must be objects",
            provider=provider,
            endpoint=endpoint,
            response=_redact_payload(payload, api_key),
            failure_kind="parse",
        )

    code = str(header.get("resultCode") or "").strip()
    message = str(header.get("resultMsg") or "").strip()
    if code not in {"", "00", "0000", "NORMAL_CODE"}:
        if code == "03":
            return NormalizedPayload(
                items=[],
                page_no=to_int_or_none(body.get("pageNo")),
                num_of_rows=to_int_or_none(body.get("numOfRows")),
                total_count=0,
                raw=payload,
                header=header,
                context=context,
            )
        _raise_result_code(
            code,
            message,
            provider=provider,
            endpoint=endpoint,
            payload=payload,
            api_key=api_key,
        )

    parsed_total_count = to_int_or_none(body.get("totalCount"))
    if "items" not in body and (parsed_total_count or 0) > 0:
        # 정상 코드인데 건수를 선언하고 items key가 없으면 envelope 형식이 바뀐 것이다 —
        # 빈 page를 성공으로 돌려주면 페이지 순회가 거기서 조용히 끝난다.
        raise ForestParseError(
            f"response declared totalCount={parsed_total_count} but body has no items key "
            f"(body keys={sorted(str(key) for key in body)[:10]})",
            provider=provider,
            endpoint=endpoint,
            failure_kind="envelope",
        )
    try:
        items = normalize_items(body.get("items", []))
    except TypeError as exc:
        raise ForestParseError(
            redact_secret(str(exc), api_key),
            provider=provider,
            endpoint=endpoint,
            response=_redact_payload(payload, api_key),
            failure_kind="parse",
        ) from None

    return NormalizedPayload(
        items=items,
        page_no=to_int_or_none(body.get("pageNo")),
        num_of_rows=to_int_or_none(body.get("numOfRows")),
        total_count=parsed_total_count if parsed_total_count is not None else len(items),
        raw=payload,
        header=header,
        context=context,
    )


def _raise_for_status(
    response: ResponseLike,
    *,
    provider: str,
    endpoint: str,
    api_key: str,
    params: dict[str, Any],
) -> None:
    status = int(response.status_code)
    if status < 300:
        return
    text = redact_secret(response.text, api_key)[:300]
    kwargs: dict[str, Any] = {
        "provider": provider,
        "endpoint": endpoint,
        "status_code": status,
        "params": mask_params(params),
    }
    if status in {401, 403}:
        raise ForestAuthError(f"HTTP {status}: {text}", failure_kind="auth", **kwargs)
    if status == 429:
        raise ForestRateLimitError(f"HTTP {status}: {text}", failure_kind="rate_limit", **kwargs)
    if 300 <= status < 400:
        raise ForestRequestError(f"HTTP {status}: {text}", failure_kind="redirect", **kwargs)
    if 400 <= status < 500:
        raise ForestRequestError(f"HTTP {status}: {text}", failure_kind="request", **kwargs)
    if 500 <= status < 600:
        raise ForestServerError(f"HTTP {status}: {text}", failure_kind="server", **kwargs)


def _raise_result_code(
    code: str,
    message: str,
    *,
    provider: str,
    endpoint: str,
    payload: dict[str, Any],
    api_key: str,
) -> None:
    text = f"{provider} returned {code}: {message}" if code else message
    text = redact_secret(text, api_key)
    kwargs: dict[str, Any] = {
        "provider": provider,
        "endpoint": endpoint,
        "result_code": code or None,
        "response": _redact_payload(payload, api_key),
    }
    upper = text.upper()
    if code in {"20", "30", "31", "32", "33"} or "SERVICE_KEY" in upper or "AUTH" in upper:
        raise ForestAuthError(text, failure_kind="auth", **kwargs)
    if code == "22" or "LIMIT" in upper or "QUOTA" in upper:
        raise ForestRateLimitError(text, failure_kind="rate_limit", **kwargs)
    if code in {"04", "99"} or code.startswith("5"):
        raise ForestServerError(text, failure_kind="server", **kwargs)
    if code == "03":
        raise ForestNoDataError(text, failure_kind="no_data", **kwargs)
    raise ForestRequestError(text, failure_kind="request", **kwargs)


def _raise_openapi_service_error(
    data: Any,
    *,
    provider: str,
    endpoint: str,
    api_key: str,
) -> None:
    if not isinstance(data, dict):
        raise ForestParseError(
            "OpenAPI_ServiceResponse must be an object",
            provider=provider,
            endpoint=endpoint,
            response=_redact_payload(data, api_key),
            failure_kind="parse",
        )
    header = data.get("cmmMsgHeader", data)
    if not isinstance(header, dict):
        raise ForestParseError(
            "OpenAPI_ServiceResponse header must be an object",
            provider=provider,
            endpoint=endpoint,
            response=_redact_payload(data, api_key),
            failure_kind="parse",
        )
    code = str(header.get("returnReasonCode") or "").strip()
    message = str(
        header.get("returnAuthMsg")
        or header.get("errMsg")
        or header.get("resultMsg")
        or json.dumps(header, ensure_ascii=False)
    )
    _raise_result_code(
        code,
        message,
        provider=provider,
        endpoint=endpoint,
        payload=data,
        api_key=api_key,
    )


def _redact_payload(value: Any, api_key: str) -> Any:
    """body-level provider error payload에서 service key를 재귀적으로 제거한다."""

    if isinstance(value, str):
        return redact_secret(value, api_key)
    if isinstance(value, dict):
        return {key: _redact_payload(item, api_key) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_payload(item, api_key) for item in value]
    return value
