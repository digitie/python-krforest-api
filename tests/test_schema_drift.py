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

from krforest import ForestClient
from krforest._drift import check_schema_drift
from krforest.exceptions import ForestParseError, ForestSchemaDriftError
from krforest.parser import RESPONSE_SCHEMAS
from krforest.spatial import SPATIAL_FEATURE_SCHEMAS

from .conftest import FakeResponse, public_payload
from .test_client import KOREA_2000_UNIFIED_WKT

LIVE: dict[str, Any] = json.loads(
    (Path(__file__).parent / "data" / "krforest_live_keys_2026-12-02.json").read_text("utf-8")
)
ENDPOINTS = sorted(key for key in LIVE if not key.startswith("_"))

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
}


def _live_row(endpoint: str) -> dict[str, str]:
    """모든 행에 오는 key만으로 만든 한 행. 값은 의미 없는 자리표시다."""

    sample = LIVE[endpoint]
    return {key: "1" for key, count in sample["keys"].items() if count == sample["items"]}


async def _call(fake_client_factory: Any, endpoint: str, items: Any, **kwargs: Any) -> Any:
    client, _session = fake_client_factory(FakeResponse(public_payload(items)), **kwargs)
    return await CALLS[endpoint](client)


def test_every_typed_endpoint_has_a_live_sample() -> None:
    assert set(RESPONSE_SCHEMAS) == set(ENDPOINTS) == set(CALLS)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_live_keys_pass(fake_client_factory: Any, endpoint: str) -> None:
    page = await _call(fake_client_factory, endpoint, [_live_row(endpoint)])
    assert len(page.items) == 1


@pytest.mark.parametrize(
    ("endpoint", "field"),
    [(endpoint, field) for endpoint in ENDPOINTS for field in RESPONSE_SCHEMAS[endpoint]],
)
async def test_renamed_key_is_schema_drift(
    fake_client_factory: Any, endpoint: str, field: str
) -> None:
    aliases = {alias.lower() for alias in RESPONSE_SCHEMAS[endpoint][field]}
    row = {
        (f"renamed_{key}" if key.lower() in aliases else key): value
        for key, value in _live_row(endpoint).items()
    }
    with pytest.raises(ForestSchemaDriftError) as caught:
        await _call(fake_client_factory, endpoint, [row, row])
    error = caught.value
    assert field in error.missing_fields
    assert error.endpoint == endpoint
    assert error.failure_kind == "schema_drift"
    assert any(key.startswith("renamed_") for key in error.unmapped_keys)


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
            fake_client_factory, "landslide_forecast_issues", [row], schema_drift="warn"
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
    with pytest.raises(ForestSchemaDriftError) as caught:
        check_schema_drift("x", [{"secretValueKey": "SENSITIVE"}], {"name": ("nm",)})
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
