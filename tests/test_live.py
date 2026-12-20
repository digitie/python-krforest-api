from __future__ import annotations

import os
from urllib.parse import quote

import pytest

from krforest import ForestAuthError, ForestClient, ForestNoDataError
from krforest._mountain_stations import MOUNTAIN_STATIONS
from krforest.processor import csv_records

pytestmark = pytest.mark.live

LIVE_TIMEOUT = 60


def _service_key() -> str:
    value = os.getenv("DATA_GO_KR_SERVICE_KEY")
    if value:
        return value
    pytest.skip("DATA_GO_KR_SERVICE_KEY is not set")


def _file_client() -> ForestClient:
    """파일데이터는 API 키를 쓰지 않으므로 키가 없어도 placeholder로 실행한다."""
    return ForestClient(
        api_key=os.getenv("DATA_GO_KR_SERVICE_KEY") or "file-dataset-only",
        timeout=LIVE_TIMEOUT,
    )


def _assert_no_secret_leak(text: str, key: str) -> None:
    assert key not in text
    encoded = quote(key, safe="")
    if encoded != key:
        assert encoded not in text


async def test_live_legacy_forest_services_returns_items() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        page = await client.travel.forest_services(num_of_rows=3)

    assert page.page_no >= 1
    assert page.num_of_rows >= 1
    assert page.total_count >= len(page.items)
    assert page.context.provider == "forest.go.kr"
    assert page.context.endpoint == "getforestservice"
    assert "ServiceKey" not in page.context.request_params
    _assert_no_secret_leak(repr(page.context.request_params), key)
    assert page.items


async def test_live_iter_pages_multi_page_pagination() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        pages = [
            page
            async for page in client.iter_pages(
                client.travel.forest_services,
                num_of_rows=2,
                max_pages=2,
            )
        ]

    assert len(pages) == 2
    assert pages[0].page_no == 1
    assert pages[1].page_no == 2
    assert pages[0].items
    assert pages[1].items


@pytest.mark.parametrize(
    "endpoint_key",
    [
        "mountain_stories",
        "forest_spatial_trails",
        "baekdu_trails",
        "famous_mountain_trails",
        "past_landslides",
        "landslide_predictions",
        "roadside_landslides",
    ],
)
async def test_live_raw_endpoints_return_page_or_clean_auth_error(endpoint_key: str) -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.raw_endpoint(endpoint_key, num_of_rows=3)
        except ForestAuthError as exc:
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail(f"{endpoint_key} is not approved for this key")
        else:
            assert "ServiceKey" not in page.context.request_params
            assert "serviceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_file_dataset_download_url_and_csv_parse() -> None:
    async with _file_client() as client:
        try:
            url = await client.files.download_url("15112801")
        except ForestNoDataError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "no_data"
            pytest.xfail(
                "data.go.kr fileData.do no longer exposes anonymous DataDownload contentUrl"
            )
        assert url.startswith("https://www.data.go.kr/cmm/cmm/fileDownload.do")
        assert "atchFileId=" in url
        assert "fileDetailSn=" in url

        data = await client.files.download("15112801")

    records = csv_records(data)
    assert records
    assert isinstance(records[0], dict)


async def test_live_data_go_safety_endpoint_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.wildfire_stats(
                search_start_date="20240101",
                search_end_date="20241231",
                num_of_rows=3,
            )
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 1400000 forest safety APIs are not approved for this key")
        else:
            assert page.context.provider == "data.go.kr"
            assert page.total_count >= len(page.items)


async def test_live_mountain_weather_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            # obsid 필터는 vendor 측 버그로 totalCount=1인데 items가 항상 비어
            # 반환된다(라이브로 확인). 그 필터에 의존하지 않고, 필터 없이 받은
            # 배치 중 정적 참조 테이블에 있는 항목만 골라 그 값이 표와 일치하는지
            # 확인한다 — 표(454개)가 라이브 관측소 전체(약 513개, ADR-010 참조)를
            # 100% 덮지 않으므로 "전부 좌표가 있어야 한다"고 가정하지 않는다.
            page = await client.travel.mountain_weather(num_of_rows=20)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15084696 mountain weather API is not approved")
        else:
            assert page.context.provider == "data.go.kr"
            assert page.context.endpoint == "mountListSearch"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)
            assert page.items
            covered = [item for item in page.items if item.obs_id in MOUNTAIN_STATIONS]
            assert covered, "no station in this batch was found in the static reference table"
            for item in covered:
                expected = MOUNTAIN_STATIONS[item.obs_id]
                assert item.latitude == expected.latitude
                assert item.longitude == expected.longitude
                assert item.elevation == expected.elevation
                assert item.region_name == expected.region_name


async def test_live_standard_recreation_forests_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.travel.standard_recreation_forests(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15013111 standard recreation forests API is not approved")
        else:
            assert page.context.provider == "data.go.kr"
            assert page.context.endpoint == "tn_pubr_public_rcrfrst_api"
            assert "serviceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_wildfire_risk_v2_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.wildfire_risk_forecast(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15084817 V2 wildfire risk API is not approved")
        else:
            assert page.context.endpoint == "forestPointListGeongugSearchV2"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_wildfire_risk_v2_sido_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.wildfire_risk_forecast_sido(
                local_areas="11", num_of_rows=5
            )
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15084817 V2 wildfire risk sido API is not approved")
        else:
            assert page.context.endpoint == "forestPointListSidoSearchV2"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_wildfire_risk_v2_sigungu_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.wildfire_risk_forecast_sigungu(
                upper_local_code="11", num_of_rows=5
            )
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15084817 V2 wildfire risk sigungu API is not approved")
        else:
            assert page.context.endpoint == "forestPointListSigunguSearchV2"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_landslide_forecast_issues_are_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.landslide_forecast_issues(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15074798 landslide forecast API is not approved")
        else:
            assert page.context.endpoint == "forecastIssueList"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_erosion_control_dams_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.erosion_control_dams(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15074803 erosion control dams API is not approved")
        else:
            assert page.context.endpoint == "ecndmInfoList"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_recreation_forest_reservations_is_either_authorized_or_clean_auth_error() -> (
    None
):
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.travel.recreation_forest_reservations(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15134227 recreation forest reservation API is not approved")
        else:
            assert page.context.provider == "data.go.kr"
            assert page.context.endpoint == "nationalRecreationForestReservationList"
            assert "serviceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_recreation_forests_composite_csv_join() -> None:
    async with _file_client() as client:
        try:
            forests = await client.travel.recreation_forests()
        except ForestNoDataError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "no_data"
            pytest.xfail(
                "data.go.kr fileData.do no longer exposes anonymous DataDownload contentUrl"
            )

    assert forests
    assert any(forest.name for forest in forests)


async def test_live_forest_education_centers_download_and_parse() -> None:
    async with _file_client() as client:
        records = await client.travel.forest_education_centers()

    assert records
    assert records[0].dataset_id == "PBD0000221"
    assert records[0].latitude is not None
    assert records[0].longitude is not None


async def test_live_kid_forest_centers_download_and_parse() -> None:
    async with _file_client() as client:
        records = await client.travel.kid_forest_centers()

    assert records
    assert records[0].dataset_id == "PBD0000220"
    assert any(record.latitude is not None and record.longitude is not None for record in records)


async def test_live_traditional_village_forests_download_and_parse() -> None:
    async with _file_client() as client:
        records = await client.travel.traditional_village_forests()

    assert records
    assert records[0].dataset_id == "PBD0000077"
    assert any(record.latitude is not None and record.longitude is not None for record in records)


async def test_live_recreation_forest_arboretums_download_and_parse() -> None:
    async with _file_client() as client:
        records = await client.travel.recreation_forest_arboretums()

    assert records
    assert records[0].dataset_id == "PBD0000180"
    assert any(record.latitude is not None and record.longitude is not None for record in records)


async def test_live_dulle_trail_features_are_line_features_with_source_ids() -> None:
    async with _file_client() as client:
        features = await client.travel.dulle_trail_features()

    line_features = [
        feature
        for feature in features
        if feature.geometry_type in {"LineString", "MultiLineString"}
    ]
    assert line_features
    assert all(feature.source_id for feature in line_features)
    assert all(feature.geometry for feature in line_features)


async def test_live_mountain_trail_features_are_line_features_with_source_ids() -> None:
    async with _file_client() as client:
        features = await client.travel.forest_trail_file_features()

    assert features
    assert all(
        feature.geometry_type in {"LineString", "MultiLineString"} for feature in features
    )
    assert all(feature.source_id for feature in features)
    assert all(feature.geometry for feature in features)


async def test_live_dust_measurements_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.dust_measurements(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15078005 청정넷 측정데이터 API is not approved")
        else:
            assert page.context.provider == "data.go.kr"
            assert page.context.endpoint == "dustData"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)
            assert page.items
            assert page.items[0].observed_at is not None


async def test_live_dust_stations_is_either_authorized_or_clean_auth_error() -> None:
    key = _service_key()
    async with ForestClient(api_key=key, timeout=LIVE_TIMEOUT) as client:
        try:
            page = await client.safety.dust_stations(num_of_rows=5)
        except ForestAuthError as exc:
            assert exc.provider == "data.go.kr"
            assert exc.failure_kind == "auth"
            _assert_no_secret_leak(str(exc), key)
            pytest.xfail("data.go.kr 15078013 청정넷 운영현황 API is not approved")
        else:
            assert page.context.provider == "data.go.kr"
            assert page.context.endpoint == "obsrrInfo"
            assert "ServiceKey" not in page.context.request_params
            _assert_no_secret_leak(repr(page.context.request_params), key)
            assert page.total_count >= len(page.items)


async def test_live_landslide_risk_map_archive_downloads_files() -> None:
    async with _file_client() as client:
        files = await client.safety.landslide_risk_map_files()

    assert any(name.endswith(".tif") for name in files)
    assert any(name.endswith(".xml") for name in files)


async def test_live_forest_welfare_institutions():
    async with ForestClient(files_only=True, timeout=LIVE_TIMEOUT) as client:
        rows = await client.travel.forest_welfare_institutions()
    for row in rows:
        if row.legal_code == "3017011200" and row.raw["경도"] == "128.387856":
            assert row.coordinate_conflict and row.latitude is row.longitude is None
        else:
            assert row.latitude and row.longitude
    assert all(row.name and row.address and "" not in row.raw for row in rows)
    assert rows and len({row.source_id for row in rows}) == len(rows)
