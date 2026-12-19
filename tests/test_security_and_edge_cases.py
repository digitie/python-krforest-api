from __future__ import annotations

import importlib.metadata
import io
import json
import zipfile
from typing import Any

import httpx
import pytest
import shapefile  # type: ignore[import-untyped]

import krforest
from krforest import (
    ForestAuthError,
    ForestClient,
    ForestConfig,
    ForestParseError,
    ForestRateLimitError,
    ForestRequestError,
    ForestServerError,
    debug_error,
    redact_sensitive,
    save_fixture,
)
from krforest._convert import redact_secret
from krforest._http import ForestHttp
from krforest.catalog import file_dataset
from krforest.processor import build_recreation_forests
from krforest.spatial import archive_files, forest_spatial_features, forest_spatial_points


def test_redact_secret_handles_percent_encoded_variants() -> None:
    secret = "abc+def/ghi=123%40"
    encoded_upper = "abc%2Bdef%2Fghi%3D123%2540"
    encoded_lower = "abc%2bdef%2fghi%3d123%2540"
    text = f"raw={secret} upper={encoded_upper} lower={encoded_lower}"

    redacted = redact_secret(text, secret)

    assert secret not in redacted
    assert encoded_upper not in redacted
    assert encoded_lower not in redacted
    assert redacted == "raw=[redacted] upper=[redacted] lower=[redacted]"


async def test_http_error_redacts_percent_encoded_api_key() -> None:
    secret = "my+secret/key=="

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed connecting to {request.url}", request=request)

    transport = httpx.MockTransport(handler)
    async with ForestClient(api_key=secret, http_transport=transport) as client:
        with pytest.raises(ForestRequestError) as exc_info:
            await client.travel.forest_services(num_of_rows=1)

    message = str(exc_info.value)
    assert secret not in message
    assert "my%2Bsecret%2Fkey%3D%3D" not in message
    assert "[redacted]" in message


@pytest.mark.parametrize(
    ("body", "response_format"),
    [
        ('["echoed my+secret/key=="]', "json"),
        ("<broken>my+secret/key==", "xml"),
        ('{"response": "my+secret/key=="}', "json"),
        ('{"unexpected": "my+secret/key=="}', "json"),
        ('{"response": {"header": "my+secret/key==", "body": {}}}', "json"),
        (
            '{"response": {"header": {"resultCode": "00"}, '
            '"body": {"items": "my+secret/key=="}}}',
            "json",
        ),
        ('{"OpenAPI_ServiceResponse": "my+secret/key=="}', "json"),
        ('{"OpenAPI_ServiceResponse": {"cmmMsgHeader": "my+secret/key=="}}', "json"),
    ],
)
async def test_parse_errors_redact_response_and_drop_cause(
    body: str, response_format: str
) -> None:
    secret = "my+secret/key=="

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, request=request)

    http = ForestHttp(secret, http_transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ForestParseError) as exc_info:
            await http.get(
                "https://apis.data.go.kr/test",
                provider="data.go.kr",
                endpoint="test",
                response_format=response_format,
            )
    finally:
        await http.aclose()

    exc = exc_info.value
    assert exc.__cause__ is None
    assert secret not in str(exc)
    assert secret not in repr(exc.response)


def test_forest_config_repr_hides_api_key_and_rejects_non_finite_floats() -> None:
    config = ForestConfig.from_env(api_key="SUPER_SECRET_KEY", timeout=15.0, max_rps=3.0)
    assert "SUPER_SECRET_KEY" not in repr(config)

    for bad_value in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            ForestConfig.from_env(api_key="KEY", timeout=bad_value)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ForestConfig.from_env(api_key="KEY", max_rps=bad_value)  # type: ignore[arg-type]


def test_debug_redaction_and_kst_save_fixture(tmp_path: Any) -> None:
    redacted = redact_sensitive({"key": "A", "authKey": "B", "access_key": "C", "ok": "D"})
    assert redacted == {
        "key": "<REDACTED>",
        "authKey": "<REDACTED>",
        "access_key": "<REDACTED>",
        "ok": "D",
    }

    secret = "raw+secret/val="
    err = RuntimeError(f"boom https://example.com?ServiceKey=INLINE_KEY&raw={secret}")
    payload = debug_error(err, secret=secret)
    assert "INLINE_KEY" not in payload["message"]
    assert secret not in payload["message"]
    assert all("INLINE_KEY" not in line and secret not in line for line in payload["traceback"])

    path = save_fixture(
        base_dir=tmp_path,
        function_name="test_fn",
        case_name="kst_check",
        description="KST timestamp check",
        input_data={},
        request_data={},
        response_data={},
        parsed_result={},
        processed_result={},
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["meta"]["created_at"].endswith("+09:00")


def _zip_bomb_bytes(member_name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, b"0" * (2 * 1024 * 1024))
    return buf.getvalue()


def test_zip_bomb_guards_apply_to_archive_files_geojson_and_gpx() -> None:
    dataset = file_dataset("PBD0000041")
    for member_name in ("data.txt", "routes.geojson", "routes.gpx"):
        bomb = _zip_bomb_bytes(member_name)
        with pytest.raises(ForestParseError, match="compression ratio"):
            archive_files(bomb)
        if member_name.endswith((".geojson", ".gpx")):
            with pytest.raises(ForestParseError, match="compression ratio"):
                forest_spatial_features(bomb, dataset)


def test_shp_cpg_utf8_invalid_prj_and_zero_point_fallback() -> None:
    shp_buf = io.BytesIO()
    shx_buf = io.BytesIO()
    dbf_buf = io.BytesIO()
    writer = shapefile.Writer(shp=shp_buf, shx=shx_buf, dbf=dbf_buf, encoding="utf-8")
    writer.field("name", "C", 40)
    writer.field("POINT_X", "F", 12, 6)
    writer.field("POINT_Y", "F", 12, 6)
    writer.point(127.1234, 37.5678)
    writer.record("한글UTF8센터", 0.0, 0.0)
    writer.close()

    def build_zip(prj_text: str | None) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("layer.shp", shp_buf.getvalue())
            zf.writestr("layer.shx", shx_buf.getvalue())
            zf.writestr("layer.dbf", dbf_buf.getvalue())
            zf.writestr("layer.cpg", "UTF-8")
            if prj_text is not None:
                zf.writestr("layer.prj", prj_text)
        return buf.getvalue()

    dataset = file_dataset("PBD0000221")
    points = forest_spatial_points(build_zip("   "), dataset, schema_drift="warn")
    assert len(points) == 1
    assert points[0].name == "한글UTF8센터"
    assert points[0].longitude == pytest.approx(127.1234)
    assert points[0].latitude == pytest.approx(37.5678)

    with pytest.raises(ForestParseError, match="invalid .prj"):
        forest_spatial_points(build_zip("NOT_A_VALID_WKT"), dataset, schema_drift="warn")


async def test_vendor_kwargs_not_clobbered_and_reserved_params_protected() -> None:
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={"response": {"header": {"resultCode": "00"}, "body": {"items": []}}},
            request=request,
        )

    transport = httpx.MockTransport(handler)
    async with ForestClient(api_key="REAL_KEY", http_transport=transport) as client:
        await client.travel.recreation_forest_reservations(
            goodsNm="숲속의집", page_no=2, num_of_rows=5, pageNo="bad", serviceKey="EVIL"
        )
        await client.travel.standard_recreation_forests(rcrfrstNm="유명산", stayngPosblYn="Y")
        await client.safety.wildfire_stats(searchStDt="20240101", searchEdDt="20240131")
        await client.safety.wildfire_risk_forecast_sido(localAreas="11")
        await client.safety.wildfire_risk_forecast_sigungu(localAreas="11110", upplocalcd="11")

    assert seen_params[0]["goodsNm"] == "숲속의집"
    assert seen_params[0]["pageNo"] == "2"
    assert seen_params[0]["numOfRows"] == "5"
    assert seen_params[0]["serviceKey"] == "REAL_KEY"
    assert seen_params[1]["rcrfrstNm"] == "유명산"
    assert seen_params[1]["stayngPosblYn"] == "Y"
    assert seen_params[2]["searchStDt"] == "20240101"
    assert seen_params[2]["searchEdDt"] == "20240131"
    assert seen_params[3]["localAreas"] == "11"
    assert seen_params[4]["localAreas"] == "11110"
    assert seen_params[4]["upplocalcd"] == "11"


async def test_iter_pages_zero_limits_negative_limits_and_clamped_rows() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page_no = int(request.url.params["pageNo"])
        calls.append(page_no)
        all_items = [{"id": str(i)} for i in range(1, 6)]
        start = (page_no - 1) * 2
        chunk = all_items[start : start + 2]
        return httpx.Response(
            200,
            json={
                "response": {
                    "header": {"resultCode": "00"},
                    "body": {
                        "pageNo": page_no,
                        "numOfRows": 2,
                        "totalCount": 5,
                        "items": {"item": chunk},
                    },
                }
            },
            request=request,
        )

    async with ForestClient(api_key="KEY", http_transport=httpx.MockTransport(handler)) as client:
        zero_pages = [
            page async for page in client.iter_pages(client.travel.forest_services, max_pages=0)
        ]
        zero_items = [
            page async for page in client.iter_pages(client.travel.forest_services, max_items=0)
        ]
        assert zero_pages == []
        assert zero_items == []
        assert calls == []

        with pytest.raises(ValueError, match="max_pages"):
            _ = [
                page
                async for page in client.iter_pages(client.travel.forest_services, max_pages=-1)
            ]
        with pytest.raises(ValueError, match="max_items"):
            _ = [
                page
                async for page in client.iter_pages(client.travel.forest_services, max_items=-1)
            ]

        # Request 1000 rows, server clamps to 2 rows/page out of 5 total -> must fetch all 3 pages.
        pages = [
            page
            async for page in client.iter_pages(
                client.travel.forest_services, num_of_rows=1000
            )
        ]
        assert [len(p.items) for p in pages] == [2, 2, 1]
        assert calls == [1, 2, 3]


async def test_file_download_status_classification_and_streaming_max_bytes() -> None:
    chunks_yielded = 0

    class ChunkedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            nonlocal chunks_yielded
            for _ in range(20):
                chunks_yielded += 1
                yield b"abcdefghij"

    def handler(request: httpx.Request) -> httpx.Response:
        if "429" in str(request.url):
            return httpx.Response(429, text="rate limited", request=request)
        if "503" in str(request.url):
            return httpx.Response(503, text="service unavailable", request=request)
        if "403" in str(request.url):
            return httpx.Response(403, text="forbidden", request=request)
        if "stream" in str(request.url):
            return httpx.Response(200, stream=ChunkedStream(), request=request)
        return httpx.Response(429, text="too many requests", request=request)

    http = ForestHttp("SECRET+KEY", http_transport=httpx.MockTransport(handler))
    try:
        data = await http.get_bytes("https://www.data.go.kr/stream", max_bytes=15)
        assert data == b"abcdefghijabcde"
        assert chunks_yielded == 2

        with pytest.raises(ForestRateLimitError) as rl_exc:
            await http.get_bytes("https://www.data.go.kr/429?ServiceKey=SECRET+KEY", max_bytes=10)
        assert "SECRET+KEY" not in (rl_exc.value.endpoint or "")
    finally:
        await http.aclose()

    def detail_handler(status: int) -> httpx.MockTransport:
        return httpx.MockTransport(lambda req: httpx.Response(status, text="err", request=req))

    async with ForestClient(api_key="KEY", http_transport=detail_handler(429)) as client:
        with pytest.raises(ForestRateLimitError) as exc_429:
            await client.files.download_url("15112801")
        assert exc_429.value.failure_kind == "rate_limit"

    async with ForestClient(api_key="KEY", http_transport=detail_handler(503)) as client:
        with pytest.raises(ForestServerError) as exc_503:
            await client.files.download_url("15112801")
        assert exc_503.value.failure_kind == "server"

    async with ForestClient(api_key="KEY", http_transport=detail_handler(403)) as client:
        with pytest.raises(ForestAuthError) as exc_403:
            await client.files.download_url("15112801")
        assert exc_403.value.failure_kind == "auth"


async def test_null_result_code_in_wrapped_envelope_does_not_become_none_string() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "response": {
                    "header": {"resultCode": None, "resultMsg": None},
                    "body": {"items": [], "totalCount": 0},
                }
            },
            request=request,
        )

    http = ForestHttp("KEY", http_transport=httpx.MockTransport(handler))
    try:
        payload = await http.get(
            "https://apis.data.go.kr/test",
            provider="data.go.kr",
            endpoint="test",
            response_format="json",
        )
        assert payload.items == []
        assert payload.total_count == 0
    finally:
        await http.aclose()


def test_recreation_forest_join_deduplicates_partial_key_rows() -> None:
    promotion_rows = ({"insttId": "101", "insttNm": "유명산자연휴양림", "주소": "경기 가평군"},)
    facility_rows = ({"insttNm": "유명산자연휴양림", "시설명": "숲속의집"},)

    forests = build_recreation_forests(
        promotion_rows,
        facility_rows,
        (),
        (),
        name=None,
        institution_id=None,
    )
    assert len(forests) == 1
    assert forests[0].institution_id == "101"
    assert forests[0].name == "유명산자연휴양림"
    assert len(forests[0].facilities) == 1


def test_package_metadata_version_matches_dunder_version() -> None:
    assert importlib.metadata.version("python-krforest-api") == krforest.__version__
