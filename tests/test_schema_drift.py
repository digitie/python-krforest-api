"""원천 형식 변경(schema drift) 감지 회귀.

``tests/data/krforest_live_keys_2026-12-02.json``은 그날 live 응답 page 1의 **item key 이름만**
담는다(값 없음). 이 key로는 검사가 조용해야 하고, 선언 필드의 key가 응답 전체에서 사라지면
:class:`ForestSchemaDriftError`가 나야 한다.
"""

from __future__ import annotations

import json
import logging
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

import krforest
from krforest import ForestClient
from krforest._drift import SourceField, check_schema_drift
from krforest.catalog import api_endpoints
from krforest.exceptions import ForestParseError, ForestSchemaDriftError
from krforest.parser import RESPONSE_SCHEMAS
from krforest.spatial import SPATIAL_FEATURE_SCHEMAS, SPATIAL_POINT_SCHEMAS

from .conftest import FakeResponse, public_payload
from .test_client import KOREA_2000_UNIFIED_WKT

LIVE: dict[str, Any] = json.loads(
    (Path(__file__).parent / "data" / "krforest_live_keys_2026-12-02.json").read_text("utf-8")
)
ENDPOINTS = sorted(key for key in LIVE if not key.startswith("_"))
# 실측 표본이 있는 endpoint(검증) / 명세·추정으로만 아는 endpoint(미검증, 경고만).
VERIFIED = sorted(
    key for key, fields in RESPONSE_SCHEMAS.items() if all(f.verified for f in fields.values())
)
UNVERIFIED = sorted(
    key for key, fields in RESPONSE_SCHEMAS.items() if not any(f.verified for f in fields.values())
)

CALLS: dict[str, Callable[[ForestClient], Awaitable[Any]]] = {
    "mountain_weather": lambda c: c.travel.mountain_weather(),
    "wildfire_risk_forecast": lambda c: c.safety.wildfire_risk_forecast(),
    "wildfire_risk_forecast_sido": lambda c: c.safety.wildfire_risk_forecast_sido(),
    "wildfire_risk_forecast_sigungu": lambda c: c.safety.wildfire_risk_forecast_sigungu(),
    "landslide_forecast_issues": lambda c: c.safety.landslide_forecast_issues(),
    "forest_dust_stations": lambda c: c.safety.dust_stations(),
    "forest_dust_measurements": lambda c: c.safety.dust_measurements(),
    "national_recreation_forest_reservations": (
        lambda c: c.travel.recreation_forest_reservations()
    ),
    "standard_recreation_forests": lambda c: c.travel.standard_recreation_forests(),
    "erosion_control_dams": lambda c: c.safety.erosion_control_dams(),
}


def _live_row(endpoint: str) -> dict[str, str]:
    """모든 행에 오는 key만으로 만든 한 행. 값은 의미 없는 자리표시다."""

    sample = LIVE[endpoint]
    return {key: "1" for key, count in sample["keys"].items() if count == sample["items"]}


async def _call(fake_client_factory: Any, endpoint: str, items: Any, **kwargs: Any) -> Any:
    client, _session = fake_client_factory(FakeResponse(public_payload(items)), **kwargs)
    return await CALLS[endpoint](client)


def test_every_typed_endpoint_is_either_verified_or_unverified() -> None:
    assert set(RESPONSE_SCHEMAS) == set(CALLS) == set(VERIFIED) | set(UNVERIFIED)
    # 검증 endpoint는 모두 실측 표본이 있다. 미검증은 근거(source)를 적는다.
    assert {key for key in VERIFIED} <= {
        key for key in ENDPOINTS if LIVE[key]["source"] == "live"
    }
    assert set(UNVERIFIED) == {"standard_recreation_forests", "erosion_control_dams"}
    for key in UNVERIFIED:
        assert all("실측" in field.source for field in RESPONSE_SCHEMAS[key].values())


def _row_for(endpoint: str) -> dict[str, str]:
    if endpoint in LIVE:
        return _live_row(endpoint)
    # 사방댐은 표본도 명세도 없다 — 파서 별칭 첫 이름으로 행을 만든다.
    return {field.aliases[0]: "1" for field in RESPONSE_SCHEMAS[endpoint].values()}


@pytest.mark.parametrize("endpoint", sorted(RESPONSE_SCHEMAS))
async def test_sample_keys_pass(
    fake_client_factory: Any, endpoint: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="krforest"):
        page = await _call(fake_client_factory, endpoint, [_row_for(endpoint)])
    assert len(page.items) == 1
    assert "schema drift" not in caplog.text


@pytest.mark.parametrize(
    ("endpoint", "field"),
    [(endpoint, field) for endpoint in VERIFIED for field in RESPONSE_SCHEMAS[endpoint]],
)
async def test_renamed_key_is_schema_drift(
    fake_client_factory: Any, endpoint: str, field: str
) -> None:
    aliases = {alias.lower() for alias in RESPONSE_SCHEMAS[endpoint][field].aliases}
    row = {
        (f"renamed_{key}" if key.lower() in aliases else key): value
        for key, value in _live_row(endpoint).items()
    }
    with pytest.raises(ForestSchemaDriftError) as caught:
        await _call(fake_client_factory, endpoint, [row, row, row])
    error = caught.value
    assert field in error.missing_fields
    assert error.endpoint == endpoint
    assert error.failure_kind == "schema_drift"
    assert any(key.startswith("renamed_") for key in error.unmapped_keys)
    assert error.unverified_fields == ()


@pytest.mark.parametrize(
    ("endpoint", "field"),
    [(endpoint, field) for endpoint in UNVERIFIED for field in RESPONSE_SCHEMAS[endpoint]],
)
async def test_renamed_unverified_key_only_warns(
    fake_client_factory: Any, endpoint: str, field: str, caplog: pytest.LogCaptureFixture
) -> None:
    # 명세·추정으로만 아는 필드는 명세가 틀렸을 수 있어 raise 모드에서도 경고만 낸다.
    aliases = {alias.lower() for alias in RESPONSE_SCHEMAS[endpoint][field].aliases}
    row = {
        (f"renamed_{key}" if key.lower() in aliases else key): value
        for key, value in _row_for(endpoint).items()
    }
    with caplog.at_level(logging.WARNING, logger="krforest"):
        page = await _call(fake_client_factory, endpoint, [row, row, row])
    assert len(page.items) == 3
    assert f"{field}<-" in caplog.text
    assert "[미검증]" in caplog.text


def test_verified_and_unverified_missing_together_raises_with_tags() -> None:
    schema = {
        "name": SourceField(("nm",), True, "실측", identity=True),
        "phone": SourceField(("tel",), False, "명세", identity=True),
    }
    with pytest.raises(ForestSchemaDriftError) as caught:
        check_schema_drift("x", [{"other": "1"}], schema)
    assert set(caught.value.missing_fields) == {"name", "phone"}
    assert caught.value.unverified_fields == ("phone",)
    assert "phone<-['tel'][미검증]" in str(caught.value)
    assert "name<-['nm'];" in str(caught.value)


def test_no_plain_http_data_go_kr_urls_remain() -> None:
    # data.go.kr 평문 http는 응답 없이 멈춘다(https만 정상) — catalog·소스 어디에도 두지 않는다.
    assert not [e.key for e in api_endpoints() if e.url.startswith("http://apis.data.go.kr")]
    src = Path(krforest.__file__).parent
    plain = "http://apis.data.go.kr"
    offenders = [path.name for path in src.rglob("*.py") if plain in path.read_text("utf-8")]
    assert offenders == []


async def test_standard_recreation_forest_reads_spec_names(fake_client_factory: Any) -> None:
    # data.go.kr 표준 명세 이름 — 종전 파서는 이 셋을 못 읽어 늘 None이었다.
    row = {
        "rcrfrstNm": "중미산자연휴양림",
        "rcrfrstAr": "1,400,000",
        "mainFcltyNm": "숲속의집+산림문화휴양관",
        "telephoneNumber": "031-771-7166",
    }
    page = await _call(
        fake_client_factory, "standard_recreation_forests", [row], schema_drift="warn"
    )
    forest = page.items[0]
    assert forest.area == "1,400,000"
    assert forest.main_facilities == "숲속의집+산림문화휴양관"
    assert forest.phone_number == "031-771-7166"


async def test_standard_recreation_forest_still_reads_old_names(fake_client_factory: Any) -> None:
    row = {"rcrfrstFcltyAr": "1", "mstrFclty": "숲속의집", "phoneNumber": "031-000-0000"}
    page = await _call(
        fake_client_factory, "standard_recreation_forests", [row], schema_drift="warn"
    )
    forest = page.items[0]
    assert (forest.area, forest.main_facilities, forest.phone_number) == (
        "1",
        "숲속의집",
        "031-000-0000",
    )


async def test_empty_values_are_not_drift(fake_client_factory: Any) -> None:
    row = {key: "" for key in _live_row("landslide_forecast_issues")}
    page = await _call(fake_client_factory, "landslide_forecast_issues", [row])
    assert page.items[0].status is None


async def test_sparse_key_present_in_some_rows_is_not_drift(fake_client_factory: Any) -> None:
    full = _live_row("landslide_forecast_issues")
    partial = {key: value for key, value in full.items() if key != "frcstIssuStts"}
    page = await _call(fake_client_factory, "landslide_forecast_issues", [partial, full])
    assert [item.status for item in page.items] == [None, "1"]


async def test_warn_mode_logs_and_keeps_none(
    fake_client_factory: Any, caplog: pytest.LogCaptureFixture
) -> None:
    row = {
        ("issueState" if key == "frcstIssuStts" else key): value
        for key, value in _live_row("landslide_forecast_issues").items()
    }
    with caplog.at_level(logging.WARNING, logger="krforest"):
        page = await _call(
            fake_client_factory, "landslide_forecast_issues", [row, row, row], schema_drift="warn"
        )
    assert page.items[0].status is None
    assert "landslide_forecast_issues schema drift" in caplog.text
    assert "issueState" in caplog.text


async def test_empty_page_is_not_checked(fake_client_factory: Any) -> None:
    page = await _call(fake_client_factory, "landslide_forecast_issues", None)
    assert page.items == ()


async def test_raw_endpoint_is_not_checked(fake_client_factory: Any) -> None:
    client, _session = fake_client_factory(FakeResponse(public_payload([{"unknown": "1"}])))
    page = await client.raw_endpoint("landslide_forecast_issues")
    assert page.items == ({"unknown": "1"},)


async def test_declared_total_without_items_key_is_an_envelope_error(
    fake_client_factory: Any,
) -> None:
    payload = public_payload([{"a": "1"}])
    body = payload["response"]["body"]
    body["rows"] = body.pop("items")
    client, _session = fake_client_factory(FakeResponse(payload))
    with pytest.raises(ForestParseError) as caught:
        await client.safety.landslide_forecast_issues()
    assert caught.value.failure_kind == "envelope"


def test_invalid_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="schema_drift"):
        ForestClient(api_key="TEST_KEY", schema_drift="ignore")  # type: ignore[arg-type]


def test_check_schema_drift_messages_carry_no_values() -> None:
    schema = {"name": SourceField(("nm",), True, "실측", identity=True)}
    with pytest.raises(ForestSchemaDriftError) as caught:
        check_schema_drift("x", [{"secretValueKey": "SENSITIVE"}], schema)
    assert "SENSITIVE" not in str(caught.value)
    assert caught.value.unmapped_keys == ("secretValueKey",)


# --- SHP 노선 레이어 ---------------------------------------------------------


def _line_layer(tmp_path: Path, stem: str, fields: dict[str, str]) -> dict[str, bytes]:
    import shapefile

    base = tmp_path / stem
    writer = shapefile.Writer(str(base), shapeType=shapefile.POLYLINE, encoding="cp949")
    for field in fields:
        writer.field(field, "C", size=80)
    writer.line([[(953901.165, 1952032.08), (954901.165, 1953032.08)]])
    writer.record(*fields.values())
    writer.close()
    base.with_suffix(".prj").write_text(KOREA_2000_UNIFIED_WKT, encoding="ascii")
    suffixes = (".shp", ".shx", ".dbf", ".prj")
    return {f"{stem}{s}": base.with_suffix(s).read_bytes() for s in suffixes}


def _point_layer(tmp_path: Path, stem: str) -> dict[str, bytes]:
    import shapefile

    base = tmp_path / stem
    writer = shapefile.Writer(str(base), shapeType=shapefile.POINT, encoding="cp949")
    writer.field("SPOT_KIND", "C", size=20)
    writer.point(953901.165, 1952032.08)
    writer.record("정상")
    writer.close()
    base.with_suffix(".prj").write_text(KOREA_2000_UNIFIED_WKT, encoding="ascii")
    suffixes = (".shp", ".shx", ".dbf", ".prj")
    return {f"{stem}{s}": base.with_suffix(s).read_bytes() for s in suffixes}


def _zip(entries: dict[str, bytes], tmp_path: Path, name: str) -> bytes:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        for member, data in entries.items():
            archive.writestr(member, data)
    return path.read_bytes()


async def _trails(fake_client_factory: Any, archive: bytes, **kwargs: Any) -> Any:
    client, _session = fake_client_factory(
        FakeResponse(text="<html>popup</html>"),
        FakeResponse(status_code=302, text="moved"),
        FakeResponse(content=archive),
        **kwargs,
    )
    return await client.travel.forest_trail_file_features()


def test_spatial_schemas_cover_the_route_methods() -> None:
    assert set(SPATIAL_FEATURE_SCHEMAS) == {"PBD0000041", "PBD0000031"}
    for schema in SPATIAL_FEATURE_SCHEMAS.values():
        assert all(field.verified for field in schema.values())
    # 포인트 SHP는 표본이 없어 전부 미검증(경고만)이다.
    assert set(SPATIAL_POINT_SCHEMAS) == {"PBD0000180", "PBD0000221", "PBD0000220", "PBD0000077"}
    for schema in SPATIAL_POINT_SCHEMAS.values():
        assert not any(field.verified for field in schema.values())


def _point_zip(tmp_path: Path, fields: dict[str, str]) -> bytes:
    import shapefile

    base = tmp_path / "points"
    writer = shapefile.Writer(str(base), shapeType=shapefile.POINT, encoding="cp949")
    for field in fields:
        writer.field(field, "C", size=80)
    writer.point(953901.165, 1952032.08)
    writer.record(*fields.values())
    writer.close()
    base.with_suffix(".prj").write_text(KOREA_2000_UNIFIED_WKT, encoding="ascii")
    suffixes = (".shp", ".shx", ".dbf", ".prj")
    entries = {f"points{s}": base.with_suffix(s).read_bytes() for s in suffixes}
    return _zip(entries, tmp_path, "points.zip")


async def _arboretums(fake_client_factory: Any, archive: bytes) -> Any:
    client, _session = fake_client_factory(
        FakeResponse(text="<html>popup</html>"),
        FakeResponse(status_code=302, text="moved"),
        FakeResponse(content=archive),
    )
    return await client.travel.recreation_forest_arboretums()


async def test_point_shp_with_parser_aliases_is_quiet(
    fake_client_factory: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _point_zip(tmp_path, {"명칭": "국립수목원", "주소": "경기도 포천시"})
    with caplog.at_level(logging.WARNING, logger="krforest"):
        points = await _arboretums(fake_client_factory, archive)
    assert points[0].name == "국립수목원"
    assert "schema drift" not in caplog.text


async def test_point_shp_without_name_field_only_warns(
    fake_client_factory: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _point_zip(tmp_path, {"수목원명": "국립수목원", "소재지": "경기도 포천시"})
    with caplog.at_level(logging.WARNING, logger="krforest"):
        points = await _arboretums(fake_client_factory, archive)
    assert points[0].name is None
    assert "PBD0000180 schema drift" in caplog.text
    assert "[미검증]" in caplog.text


async def test_trail_layer_with_documented_fields_passes_next_to_a_point_layer(
    fake_client_factory: Any, tmp_path: Path
) -> None:
    # 노선 method는 Point 레이어를 걸러 내므로 필드가 다른 지점 레이어는 검사하지 않는다.
    entries = {
        **_line_layer(
            tmp_path, "trail", {"MNTN_CODE": "111100101", "MNTN_NM": "북악산", "PMNTN_SN": "1"}
        ),
        **_point_layer(tmp_path, "spot"),
    }
    features = await _trails(fake_client_factory, _zip(entries, tmp_path, "a.zip"))
    assert [feature.name for feature in features] == ["북악산"]


async def test_trail_layer_without_name_or_id_fields_is_drift(
    fake_client_factory: Any, tmp_path: Path
) -> None:
    entries = _line_layer(tmp_path, "trail", {"MNT_CODE": "1", "MNT_NAME": "북악산"})
    with pytest.raises(ForestSchemaDriftError) as caught:
        await _trails(fake_client_factory, _zip(entries, tmp_path, "b.zip"))
    assert set(caught.value.missing_fields) == {"name", "source_id"}
    assert caught.value.endpoint is not None
    assert caught.value.endpoint.startswith("PBD0000041:")
    assert set(caught.value.unmapped_keys) == {"MNT_CODE", "MNT_NAME"}


async def test_trail_layer_with_empty_name_values_is_not_drift(
    fake_client_factory: Any, tmp_path: Path
) -> None:
    entries = _line_layer(tmp_path, "trail", {"MNTN_NM": "", "PMNTN_SN": "1"})
    features = await _trails(fake_client_factory, _zip(entries, tmp_path, "c.zip"))
    assert features[0].name is None


# --- 적대 리뷰 반영(2026-12-02) ---------------------------------------------


async def test_real_empty_items_shape_with_declared_total_is_an_envelope_error(
    fake_client_factory: Any,
) -> None:
    # data.go.kr 실제 형태: 정상 코드, totalCount>0, "items": "".
    payload = public_payload(None, total_count=513)
    assert payload["response"]["body"]["items"] == ""
    client, _session = fake_client_factory(FakeResponse(payload))
    with pytest.raises(ForestParseError) as caught:
        await client.travel.mountain_weather(num_of_rows=10)
    assert caught.value.failure_kind == "envelope"


async def test_page_past_the_end_stays_empty_success(fake_client_factory: Any) -> None:
    payload = public_payload(None, total_count=5, page_no=2, num_of_rows=10)
    client, _session = fake_client_factory(FakeResponse(payload))
    page = await client.travel.mountain_weather(page_no=2, num_of_rows=10)
    assert page.items == ()


async def test_mountain_weather_obsid_quirk_only_warns(
    fake_client_factory: Any, caplog: pytest.LogCaptureFixture
) -> None:
    # 2026-12-02 실측: obsid 단건 조회는 totalCount=1·items ""(상류 quirk).
    client, _session = fake_client_factory(FakeResponse(public_payload(None, total_count=1)))
    with caplog.at_level(logging.WARNING, logger="krforest"):
        page = await client.travel.mountain_weather(obs_id="1910", num_of_rows=5)
    assert page.items == ()
    assert "known upstream quirk" in caplog.text


async def test_single_row_page_missing_value_key_is_not_drift(fake_client_factory: Any) -> None:
    # 청정넷 1행 page는 빈 측정값 key를 뺀다 — 값 키는 행 3개 이상일 때만 본다.
    row = {
        key: value
        for key, value in _live_row("forest_dust_measurements").items()
        if key not in {"obsrt_pm01_val", "avoc_obsrt_pm01_val"}
    }
    page = await _call(fake_client_factory, "forest_dust_measurements", [row])
    assert page.items[0].pm01 is None


async def test_single_row_page_missing_identity_key_is_drift(fake_client_factory: Any) -> None:
    row = {k: v for k, v in _live_row("forest_dust_measurements").items() if k != "obsrr_tpcd"}
    with pytest.raises(ForestSchemaDriftError) as caught:
        await _call(fake_client_factory, "forest_dust_measurements", [row])
    assert set(caught.value.missing_fields) == {"station_code"}


def test_every_drift_is_logged_with_names_only(caplog: pytest.LogCaptureFixture) -> None:
    schema = {"name": SourceField(("nm",), True, "실측", identity=True)}
    with caplog.at_level(logging.WARNING, logger="krforest"):
        with pytest.raises(ForestSchemaDriftError):
            check_schema_drift("x", [{"other": "SENSITIVE"}], schema)
    assert "x schema drift" in caplog.text
    assert "other" in caplog.text
    assert "SENSITIVE" not in caplog.text
