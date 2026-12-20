"""사용자용 산림청 공공데이터 비동기 클라이언트."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Any, TypeVar
from urllib.parse import urljoin, urlparse

import httpx

from ._convert import redact_secret
from ._drift import (
    FieldAliases,
    SchemaDriftMode,
    check_schema_drift,
    validate_schema_drift_mode,
)
from ._http import AsyncSessionLike, ForestHttp, ResponseLike, _redact_payload
from ._httpx import send_after_token
from ._mountain_stations import mountain_stations
from ._ratelimit import AsyncTokenBucket
from .catalog import (
    FOREST_GO_FILE_DOWNLOAD_HISTORY_URL,
    FOREST_GO_FILE_DOWNLOAD_POPUP_URL,
    api_endpoint,
    api_endpoints,
    catalog_entries,
    catalog_entry,
    file_dataset,
    file_datasets,
)
from .config import ForestConfig
from .debug import DebugRun, debug_error, jsonable, redact_sensitive
from .exceptions import (
    ForestAuthError,
    ForestNoDataError,
    ForestParseError,
    ForestRateLimitError,
    ForestRequestError,
    ForestServerError,
)
from .models import (
    ApiEndpoint,
    CatalogEntry,
    ErosionControlDam,
    FileDataset,
    ForestDustMeasurement,
    ForestDustStation,
    ForestSpatialFeature,
    ForestSpatialPoint,
    ForestWelfareInstitution,
    LandslideForecastIssue,
    MountainStation,
    MountainWeather,
    Page,
    RawRecord,
    RecreationForest,
    RecreationForestReservation,
    StandardRecreationForest,
    WildfireRiskForecast,
)
from .parser import (
    RESPONSE_SCHEMAS,
    WELFARE_SCHEMA,
    parse_erosion_control_dam,
    parse_forest_dust_measurement,
    parse_forest_dust_station,
    parse_forest_welfare_institution,
    parse_landslide_forecast_issue,
    parse_mountain_weather,
    parse_recreation_forest_reservation,
    parse_standard_recreation_forest,
    parse_wildfire_risk_forecast,
)
from .processor import (
    RECREATION_FOREST_FACILITY_ID,
    RECREATION_FOREST_POLICY_ID,
    RECREATION_FOREST_PROMOTION_ID,
    RECREATION_FOREST_RESERVATION_FILE_ID,
    build_recreation_forests,
    csv_records,
)
from .spatial import (
    SPATIAL_FEATURE_SCHEMAS,
    forest_spatial_features,
    forest_spatial_points,
)
from .spatial import (
    archive_files as parse_archive_files,
)

T = TypeVar("T")
_LOGGER = logging.getLogger("krforest")
_ITER_PAGES_HARD_PAGE_CAP = 10_000


class ForestClient:
    """산림청 여행·안전 공공데이터 비동기 facade."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        files_only: bool = False,
        timeout: float | str | None = None,
        max_rps: float | str | None = None,
        session: AsyncSessionLike | None = None,
        service_key_param: str = "ServiceKey",
        schema_drift: SchemaDriftMode = "raise",
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """``schema_drift``: 원천 응답의 선언 필드 key가 통째로 사라졌을 때의 처리.

        기본 ``"raise"``는 :class:`~krforest.exceptions.ForestSchemaDriftError`,
        ``"warn"``은 ``krforest`` logger 경고만 남기고 종전처럼 None 필드로 계속한다.

        ``http_transport``: 주면 이 client가 만드는 세션의 모든 요청(API·파일 다운로드·redirect
        후속 포함)이 그 ``httpx.AsyncBaseTransport``로 나간다(호출 로그 래퍼 등). User-Agent·
        timeout·redirect 정책은 라이브러리 것을 그대로 쓴다. transport는 빌린 것이라
        :meth:`aclose`가 닫지 않는다(호출자 소유). 연결 한도 같은 transport 옵션은 호출자
        몫이다. ``session``과 함께 주면 ``ValueError``.
        """
        self.schema_drift: SchemaDriftMode = validate_schema_drift_mode(schema_drift)
        self.config = ForestConfig.from_env(
            api_key=api_key,
            files_only=files_only,
            timeout=timeout,
            max_rps=max_rps,
        )
        self.api_key = self.config.api_key
        self.timeout = self.config.timeout
        self._http = ForestHttp(
            self.api_key,
            timeout=self.timeout,
            session=session,
            service_key_param=service_key_param,
            max_rps=self.config.max_rps,
            http_transport=http_transport,
        )
        self.travel = TravelNamespace(self)
        self.safety = SafetyNamespace(self)
        self.files = FileDataNamespace(self)
        self.closed = False

    @classmethod
    def from_env(
        cls,
        *,
        api_key: str | None = None,
        timeout: float | str | None = None,
        max_rps: float | str | None = None,
        session: AsyncSessionLike | None = None,
        service_key_param: str = "ServiceKey",
        schema_drift: SchemaDriftMode = "raise",
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> ForestClient:
        """환경 변수 기반 설정으로 클라이언트를 만든다."""

        return cls(
            api_key=api_key,
            timeout=timeout,
            max_rps=max_rps,
            session=session,
            service_key_param=service_key_param,
            schema_drift=schema_drift,
            http_transport=http_transport,
        )

    async def __aenter__(self) -> ForestClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()
        self.closed = True

    def endpoints(self, category: str | None = None) -> tuple[ApiEndpoint, ...]:
        """정리된 API endpoint 메타데이터를 반환한다."""

        return api_endpoints(category)

    def file_datasets(self, category: str | None = None) -> tuple[FileDataset, ...]:
        """정리된 파일데이터 메타데이터를 반환한다."""

        return file_datasets(category)

    def catalog(self, category: str | None = None) -> tuple[CatalogEntry, ...]:
        """디버그 UI와 선택 목록에서 쓰는 human-readable 카탈로그를 반환한다."""

        return catalog_entries(category)

    async def raw_endpoint(
        self,
        endpoint_key: str,
        params: Mapping[str, Any] | None = None,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        response_format: str | None = None,
    ) -> Page[RawRecord]:
        """정리된 endpoint key로 호출하고 raw item mapping을 반환한다."""

        endpoint = api_endpoint(endpoint_key)
        return await self._page(
            endpoint,
            _page_params(params, page_no=page_no, num_of_rows=num_of_rows),
            dict,
            lambda row: row,
            response_format=response_format,
        )

    async def debug_endpoint(
        self,
        endpoint_key: str,
        params: Mapping[str, Any] | None = None,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        response_format: str | None = None,
    ) -> DebugRun:
        """디버그 UI가 저장 가능한 endpoint replay 결과를 반환한다."""

        endpoint = api_endpoint(endpoint_key)
        fmt = response_format or endpoint.response_format or (
            "json" if endpoint.provider == "data.go.kr" else "xml"
        )
        trace = [
            f"endpoint={endpoint.key}",
            f"provider={endpoint.provider}",
            f"response_format={fmt}",
        ]
        entry = catalog_entry(endpoint.key)
        input_data = {
            "endpoint_key": endpoint_key,
            "params": dict(params or {}),
            "page_no": page_no,
            "num_of_rows": num_of_rows,
            "response_format": response_format,
        }
        request: dict[str, Any] = {}
        started_at = time.monotonic()
        try:
            query = _page_params(params, page_no=page_no, num_of_rows=num_of_rows)
            request = {
                "method": "GET",
                "url": endpoint.url,
                "query": {key: value for key, value in query.items() if value is not None},
                "headers": {"Accept": "application/json" if fmt == "json" else "application/xml"},
            }
            page = await self.raw_endpoint(
                endpoint_key,
                params,
                page_no=page_no,
                num_of_rows=num_of_rows,
                response_format=response_format,
            )
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started_at) * 1000, 1)
            trace.append(f"failed after {elapsed_ms}ms: {type(exc).__name__}")
            return DebugRun(
                function=endpoint.key,
                input=redact_sensitive(jsonable(input_data)),
                request=redact_sensitive(jsonable(request)),
                response={},
                parsed=None,
                processed=None,
                trace=trace,
                catalog=jsonable(entry),
                error=debug_error(exc, secret=self.api_key),
            )

        elapsed_ms = round((time.monotonic() - started_at) * 1000, 1)
        trace.append(f"success in {elapsed_ms}ms")
        request["url"] = page.context.request_url or endpoint.url
        request["query"] = dict(page.context.request_params)
        response = {
            "status_code": 200,
            "headers": {},
            "elapsed_ms": elapsed_ms,
            "body": page.raw,
        }
        return DebugRun(
            function=endpoint.key,
            input=redact_sensitive(jsonable(input_data)),
            request=redact_sensitive(jsonable(request)),
            response=redact_sensitive(jsonable(response)),
            parsed=page,
            processed=list(page.items),
            trace=trace,
            catalog=jsonable(entry),
        )

    async def iter_pages(
        self,
        fetch_page: Callable[..., Awaitable[Page[T]]],
        *args: Any,
        page_no: int = 1,
        num_of_rows: int = 10,
        max_pages: int | None = None,
        max_items: int | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Page[T]]:
        """Page 반환 메서드를 비동기 페이지 단위로 순회한다."""

        if max_pages is not None and max_pages < 0:
            raise ValueError("max_pages must be >= 0")
        if max_items is not None and max_items < 0:
            raise ValueError("max_items must be >= 0")
        if max_pages == 0 or max_items == 0:
            return

        fetched = 0
        current = page_no
        pages = 0
        page_ceiling = max_pages
        while True:
            page = await fetch_page(*args, page_no=current, num_of_rows=num_of_rows, **kwargs)
            if page.is_empty:
                return
            if page_ceiling is None:
                effective_rows = (
                    min(page.num_of_rows, len(page.items))
                    if page.num_of_rows > 0
                    else len(page.items)
                )
                estimated = -(-page.total_count // effective_rows) if effective_rows > 0 else 1
                page_ceiling = min(max(estimated, 1), _ITER_PAGES_HARD_PAGE_CAP)
            yield page
            pages += 1
            fetched += len(page.items)
            if pages >= page_ceiling:
                return
            if max_items is not None and fetched >= max_items:
                return
            if not page.has_next_page:
                return
            current += 1

    async def _page(
        self,
        endpoint: ApiEndpoint,
        params: Mapping[str, Any] | None,
        model: type[T],
        parser: Callable[[dict[str, Any]], T],
        *,
        response_format: str | None = None,
        empty_page_quirk: str | None = None,
    ) -> Page[T]:
        fmt = response_format or endpoint.response_format or (
            "json" if endpoint.provider == "data.go.kr" else "xml"
        )
        payload = await self._http.get(
            endpoint.url,
            dict(params or {}),
            provider=endpoint.provider,
            endpoint=endpoint.operation,
            response_format=fmt,
            service_key_param=endpoint.service_key_param,
            response_type_param=endpoint.response_type_param,
            response_type_value=endpoint.response_type_value,
        )
        requested_page_no = int(params["pageNo"]) if params and "pageNo" in params else 1
        self._check_empty_page(
            endpoint,
            items=len(payload.items),
            total_count=payload.total_count,
            page_no=requested_page_no,
            num_of_rows=(
                int(params["numOfRows"])
                if params and "numOfRows" in params
                else payload.num_of_rows
            ),
            quirk=empty_page_quirk,
        )
        if model is not dict:
            # typed 모델로 파싱하는 endpoint만 본다 — raw endpoint는 key를 해석하지 않는다.
            check_schema_drift(
                endpoint.key,
                payload.items,
                RESPONSE_SCHEMAS.get(endpoint.key, {}),
                mode=self.schema_drift,
                provider=endpoint.provider,
            )
        parsed: list[T] = []
        for row in payload.items:
            try:
                parsed.append(parser(row))
            except (TypeError, ValueError) as exc:
                safe_msg = redact_secret(str(exc), self.api_key)
                raise ForestParseError(
                    f"{endpoint.key}: failed to parse item: {safe_msg}",
                    provider=endpoint.provider,
                    endpoint=endpoint.operation,
                    failure_kind="parse",
                    response=_redact_payload(row, self.api_key),
                ) from None
        requested_num_of_rows = (
            int(params["numOfRows"]) if params and "numOfRows" in params else max(len(parsed), 10)
        )
        return Page[model](  # type: ignore[valid-type]
            items=tuple(parsed),
            total_count=payload.total_count if payload.total_count is not None else len(parsed),
            page_no=payload.page_no or requested_page_no,
            num_of_rows=payload.num_of_rows or requested_num_of_rows,
            raw=payload.raw,
            header=payload.header,
            context=payload.context,
        )


    def _check_empty_page(
        self,
        endpoint: ApiEndpoint,
        *,
        items: int,
        total_count: int | None,
        page_no: int,
        num_of_rows: int | None,
        quirk: str | None,
    ) -> None:
        """``totalCount>0``인데 이 page 범위에 있어야 할 행이 0건이면 envelope 변경이다.

        data.go.kr는 형식이 바뀌거나 item 구조가 달라지면 ``"items": ""``를 ``totalCount``와 함께
        준다 — 그대로 두면 빈 page가 성공이 되고 페이지 순회가 거기서 조용히 끝난다. 마지막 page를
        지난 요청(``(pageNo-1)*numOfRows >= totalCount``)의 빈 page는 정상이다. 결과 없음(``03``)은
        ``totalCount=0``이라 걸리지 않는다. 알려진 상류 quirk(``quirk``)와 ``schema_drift="warn"``은
        경고만 남긴다.
        """

        if items or not total_count or total_count <= 0:
            return
        if num_of_rows and (page_no - 1) * num_of_rows >= total_count:
            return
        message = (
            f"krforest {endpoint.key} envelope: totalCount={total_count} but page {page_no} "
            f"(numOfRows={num_of_rows}) has no items"
        )
        if quirk is not None or self.schema_drift == "warn":
            _LOGGER.warning("%s%s", message, f" — known upstream quirk: {quirk}" if quirk else "")
            return
        _LOGGER.error(message)
        raise ForestParseError(
            message,
            provider=endpoint.provider,
            endpoint=endpoint.operation,
            failure_kind="envelope",
        )


# 산악기상 ``obsid`` 단건 조회는 2026-12-02 실측에서 목록의 40개 지점 전부가
# ``totalCount=1``·``items: ""``를 돌려줬다(필터 없는 조회·``localArea`` 조회는 정상).
# 상류 quirk라 실패시키지 않는다.
MOUNTAIN_WEATHER_OBSID_QUIRK = (
    "mountain_weather obsid filter returns totalCount=1 with empty items "
    "(2026-12-02, 40/40 stations)"
)


_WELFARE_MAX_BYTES = 1024**2


@dataclass(frozen=True, slots=True)
class TravelNamespace:
    _client: ForestClient

    async def forest_services(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """숲길 서비스와 둘레길 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "forest_trail_services",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def mountain_stories(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """산 정보 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "mountain_stories",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def forest_spatial_trails(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """등산로 산림공간정보 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "forest_spatial_trails",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def baekdu_trails(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """백두대간 등산로 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "baekdu_trails",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def famous_mountain_trails(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """명산 등산로 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "famous_mountain_trails",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def mountain_weather(
        self,
        *,
        local_area: str | None = None,
        obs_id: str | None = None,
        observation_time: str | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[MountainWeather]:
        """국립산림과학원 산악기상 레코드를 조회한다.

        `local_area`는 지역코드(01=서울특별시 ... 17=제주도), `obs_id`는
        지점번호, `observation_time`은 정확한 관측시간(yyyyMMddHHmm 문자열, vendor
        파라미터명 `tm`)으로 필터링한다. `MountainWeather.observed_at`(파싱된
        `datetime`)과 이름이 겹치지 않도록 의도적으로 다른 이름을 쓴다.
        """

        query = dict(params)
        if local_area is not None:
            query["localArea"] = local_area
        if obs_id is not None:
            query["obsid"] = obs_id
        if observation_time is not None:
            query["tm"] = observation_time
        return await self._client._page(
            api_endpoint("mountain_weather"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            MountainWeather,
            parse_mountain_weather,
            empty_page_quirk=MOUNTAIN_WEATHER_OBSID_QUIRK if "obsid" in query else None,
        )

    def mountain_weather_stations(self) -> tuple[MountainStation, ...]:
        """산악기상 관측지점 454개의 위치·고도 정적 참조 테이블을 반환한다.

        원격 호출이 아니라 라이브러리에 내장된 로컬 데이터라 동기 함수다
        (`client.catalog()`/`client.endpoints()`와 동일한 성격). `obs_id`로
        정렬돼 있으며, `mountain_weather()`가 반환하는 `MountainWeather.obs_id`
        와 join할 수 있다. 라이브 API가 실제로 운영하는 관측소(약 513개)를
        100% 덮지는 않는다(~88% coverage, ADR-010 참조).
        """

        return mountain_stations()

    async def recreation_forest_reservations(
        self,
        *,
        goods_name: str | None = None,
        start_stay_date: str | None = None,
        end_stay_date: str | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RecreationForestReservation]:
        """국립자연휴양림 예약 정보 OpenAPI 레코드를 조회한다."""

        query = dict(params)
        if goods_name is not None:
            query["goodsNm"] = goods_name
        if start_stay_date is not None:
            query["startStngDt"] = start_stay_date
        if end_stay_date is not None:
            query["endStngDt"] = end_stay_date
        return await self._client._page(
            api_endpoint("national_recreation_forest_reservations"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            RecreationForestReservation,
            parse_recreation_forest_reservation,
        )

    async def standard_recreation_forests(
        self,
        *,
        name: str | None = None,
        sido_name: str | None = None,
        forest_type: str | None = None,
        accommodation_available: str | bool | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[StandardRecreationForest]:
        """전국 휴양림 표준데이터를 주소와 좌표 포함 모델로 조회한다."""

        query = dict(params)
        if name is not None:
            query["rcrfrstNm"] = name
        if sido_name is not None:
            query["ctprvnNm"] = sido_name
        if forest_type is not None:
            query["rcrfrstType"] = forest_type
        if accommodation_available is not None:
            query["stayngPosblYn"] = _yn_value(accommodation_available)
        return await self._client._page(
            api_endpoint("standard_recreation_forests"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            StandardRecreationForest,
            parse_standard_recreation_forest,
        )

    async def forest_trail_file_features(
        self,
        *,
        name: str | None = None,
    ) -> tuple[ForestSpatialFeature, ...]:
        """산림청 등산로정보 ZIP을 공간 feature DTO로 반환한다."""

        return await self._client.files._spatial_features(
            "PBD0000041",
            name=name,
            geometry_types={"LineString", "MultiLineString"},
            schema=SPATIAL_FEATURE_SCHEMAS["PBD0000041"],
        )

    async def dulle_trail_features(
        self,
        *,
        name: str | None = None,
    ) -> tuple[ForestSpatialFeature, ...]:
        """산림청 둘레길정보 ZIP을 공간 feature DTO로 반환한다."""

        return await self._client.files._spatial_features(
            "PBD0000031",
            name=name,
            geometry_types={"LineString", "MultiLineString"},
            schema=SPATIAL_FEATURE_SCHEMAS["PBD0000031"],
        )

    async def forest_welfare_institutions(self) -> tuple[ForestWelfareInstitution, ...]:
        """한국산림복지진흥원 소속기관 파일(15061976)을 조회한다."""
        data = await self._client.files.download("15061976", max_bytes=_WELFARE_MAX_BYTES + 1)
        if len(data) > _WELFARE_MAX_BYTES:
            raise ForestParseError(
                "15061976: CSV 크기 초과", endpoint="15061976", failure_kind="parse"
            )
        rows = csv_records(data)
        if not rows:
            raise ForestParseError("15061976: 빈 CSV", endpoint="15061976", failure_kind="parse")
        check_schema_drift(
            "15061976", rows, WELFARE_SCHEMA, mode=self._client.schema_drift, provider="data.go.kr"
        )
        return tuple(parse_forest_welfare_institution(row) for row in rows)

    async def forest_education_centers(
        self,
        *,
        name: str | None = None,
    ) -> tuple[ForestSpatialPoint, ...]:
        """산림교육센터 SHP를 주소와 WGS84 좌표 포함 레코드로 반환한다."""

        dataset = file_dataset("PBD0000221")
        data = await self._client.files.download(dataset.data_go_id)
        return await asyncio.to_thread(
            forest_spatial_points,
            data,
            dataset,
            name=name,
            schema_drift=self._client.schema_drift,
        )

    async def kid_forest_centers(
        self,
        *,
        name: str | None = None,
    ) -> tuple[ForestSpatialPoint, ...]:
        """유아숲체험원 SHP를 주소와 WGS84 좌표 포함 레코드로 반환한다."""

        dataset = file_dataset("PBD0000220")
        data = await self._client.files.download(dataset.data_go_id)
        return await asyncio.to_thread(
            forest_spatial_points,
            data,
            dataset,
            name=name,
            schema_drift=self._client.schema_drift,
        )

    async def traditional_village_forests(
        self,
        *,
        name: str | None = None,
    ) -> tuple[ForestSpatialPoint, ...]:
        """전통마을숲 위치 SHP를 주소와 WGS84 좌표 포함 레코드로 반환한다."""

        dataset = file_dataset("PBD0000077")
        data = await self._client.files.download(dataset.data_go_id)
        return await asyncio.to_thread(
            forest_spatial_points,
            data,
            dataset,
            name=name,
            schema_drift=self._client.schema_drift,
        )

    async def recreation_forest_arboretums(
        self,
        *,
        name: str | None = None,
    ) -> tuple[ForestSpatialPoint, ...]:
        """휴양림 수목원 SHP를 주소와 WGS84 좌표 포함 레코드로 반환한다."""

        dataset = file_dataset("PBD0000180")
        data = await self._client.files.download(dataset.data_go_id)
        return await asyncio.to_thread(
            forest_spatial_points,
            data,
            dataset,
            name=name,
            schema_drift=self._client.schema_drift,
        )

    async def recreation_forests(
        self,
        *,
        name: str | None = None,
        institution_id: str | None = None,
    ) -> tuple[RecreationForest, ...]:
        """휴양림 파일데이터를 조합해 위치, 주소, 시설, 예약 상세를 반환한다."""

        promotion_data, facility_data, policy_data, reservation_data = await asyncio.gather(
            self._client.files.download(RECREATION_FOREST_PROMOTION_ID),
            self._client.files.download(RECREATION_FOREST_FACILITY_ID),
            self._client.files.download(RECREATION_FOREST_POLICY_ID),
            self._client.files.download(RECREATION_FOREST_RESERVATION_FILE_ID),
        )
        return await asyncio.to_thread(
            _parse_recreation_forests,
            promotion_data,
            facility_data,
            policy_data,
            reservation_data,
            name=name,
            institution_id=institution_id,
        )


@dataclass(frozen=True, slots=True)
class SafetyNamespace:
    _client: ForestClient

    async def wildfire_stats(
        self,
        *,
        search_start_date: str | None = None,
        search_end_date: str | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """산불 발생 통계 레코드를 조회한다."""

        query = dict(params)
        if search_start_date is not None:
            query["searchStDt"] = search_start_date
        if search_end_date is not None:
            query["searchEdDt"] = search_end_date
        return await self._client.raw_endpoint(
            "wildfire_stats",
            query,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def wildfire_risk_forecast(
        self,
        *,
        exclude_forecast: bool | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[WildfireRiskForecast]:
        """V2 전국 산불위험 예보지수 레코드를 typed 모델로 조회한다."""

        query = dict(params)
        if exclude_forecast is not None:
            query["excludeForecast"] = _exclude_forecast_value(exclude_forecast)
        return await self._client._page(
            api_endpoint("wildfire_risk_forecast"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            WildfireRiskForecast,
            lambda row: parse_wildfire_risk_forecast(row, scope="national"),
        )

    async def wildfire_risk_forecast_sido(
        self,
        *,
        local_areas: str | None = None,
        exclude_forecast: bool | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[WildfireRiskForecast]:
        """V2 시도별 산불위험 예보지수 레코드를 조회한다."""

        query = dict(params)
        if local_areas is not None:
            query["localAreas"] = local_areas
        if exclude_forecast is not None:
            query["excludeForecast"] = _exclude_forecast_value(exclude_forecast)
        return await self._client._page(
            api_endpoint("wildfire_risk_forecast_sido"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            WildfireRiskForecast,
            lambda row: parse_wildfire_risk_forecast(row, scope="sido"),
        )

    async def wildfire_risk_forecast_sigungu(
        self,
        *,
        local_areas: str | None = None,
        upper_local_code: str | None = None,
        exclude_forecast: bool | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[WildfireRiskForecast]:
        """V2 시군구별 산불위험 예보지수 레코드를 조회한다."""

        query = dict(params)
        if local_areas is not None:
            query["localAreas"] = local_areas
        if upper_local_code is not None:
            query["upplocalcd"] = upper_local_code
        if exclude_forecast is not None:
            query["excludeForecast"] = _exclude_forecast_value(exclude_forecast)
        return await self._client._page(
            api_endpoint("wildfire_risk_forecast_sigungu"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            WildfireRiskForecast,
            lambda row: parse_wildfire_risk_forecast(row, scope="sigungu"),
        )

    async def past_landslides(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """과거 산사태 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "past_landslides",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def landslide_predictions(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """산사태 예측정보 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "landslide_predictions",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def landslide_forecast_issues(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[LandslideForecastIssue]:
        """산사태 예보 발령 레코드를 typed 모델로 조회한다."""

        return await self._client._page(
            api_endpoint("landslide_forecast_issues"),
            _page_params(params, page_no=page_no, num_of_rows=num_of_rows),
            LandslideForecastIssue,
            parse_landslide_forecast_issue,
        )

    async def roadside_landslides(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[RawRecord]:
        """임도별 산사태 예방·복구 레코드를 조회한다."""

        return await self._client.raw_endpoint(
            "roadside_landslides",
            params,
            page_no=page_no,
            num_of_rows=num_of_rows,
        )

    async def erosion_control_dams(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[ErosionControlDam]:
        """사방댐 레코드를 조회한다."""

        return await self._client._page(
            api_endpoint("erosion_control_dams"),
            _page_params(params, page_no=page_no, num_of_rows=num_of_rows),
            ErosionControlDam,
            parse_erosion_control_dam,
        )

    async def landslide_risk_map_files(self) -> dict[str, bytes]:
        """산사태위험지도 ZIP을 파일명 기준 bytes dict로 반환한다."""

        return await self._client.files.archive_files("PBD0000210")

    async def dust_measurements(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[ForestDustMeasurement]:
        """청정넷(AICAN) 관측소별 미세먼지·기상 측정 레코드를 조회한다.

        `start_date`/`end_date`는 초 단위까지 포함한 `yyyyMMddHHmmss` 문자열
        (vendor 파라미터명 `startDt`/`endDt`)이다. 날짜만 있는 값이 아니다.
        """

        query = dict(params)
        if start_date is not None:
            query["startDt"] = start_date
        if end_date is not None:
            query["endDt"] = end_date
        return await self._client._page(
            api_endpoint("forest_dust_measurements"),
            _page_params(query, page_no=page_no, num_of_rows=num_of_rows),
            ForestDustMeasurement,
            parse_forest_dust_measurement,
        )

    async def dust_stations(
        self,
        *,
        page_no: int = 1,
        num_of_rows: int = 10,
        **params: Any,
    ) -> Page[ForestDustStation]:
        """청정넷(AICAN) 미세먼지 관측소 속성(명칭, 좌표, 장비) 레코드를 조회한다."""

        return await self._client._page(
            api_endpoint("forest_dust_stations"),
            _page_params(params, page_no=page_no, num_of_rows=num_of_rows),
            ForestDustStation,
            parse_forest_dust_station,
        )


@dataclass(frozen=True, slots=True)
class FileDataNamespace:
    _client: ForestClient

    def datasets(self, category: str | None = None) -> tuple[FileDataset, ...]:
        """정리된 파일데이터 목록을 반환한다."""

        return file_datasets(category)

    def dataset(self, data_go_id: str) -> FileDataset:
        """정리된 파일데이터 하나를 반환한다."""

        return file_dataset(data_go_id)

    async def download_url(self, data_go_id: str) -> str:
        """상세 페이지에서 직접 파일 다운로드 URL을 찾는다."""

        dataset = file_dataset(data_go_id)
        if dataset.provider == "forest.go.kr":
            if dataset.download_url is None:
                raise ForestNoDataError(
                    "forest.go.kr file dataset does not define a download URL",
                    provider=dataset.provider,
                    endpoint=dataset.detail_url,
                    failure_kind="no_data",
                )
            return dataset.download_url
        if dataset.download_url:
            return dataset.download_url
        response = await _get_detail_page(
            self._client._http.session,
            dataset.detail_url,
            timeout=self._client.timeout,
            rate_limiter=self._client._http._rate_limiter,
        )
        _raise_for_file_status(
            response,
            provider="data.go.kr",
            endpoint=dataset.detail_url,
        )
        return _extract_download_url(response.text, base_url=dataset.detail_url)

    async def download(self, data_go_id: str, *, max_bytes: int | None = None) -> bytes:
        """정리된 파일데이터를 다운로드해 bytes로 반환한다."""

        dataset = file_dataset(data_go_id)
        if dataset.provider == "forest.go.kr":
            await _submit_forest_go_download_history(
                self._client._http.session,
                dataset,
                timeout=self._client.timeout,
                rate_limiter=self._client._http._rate_limiter,
            )
        url = await self.download_url(data_go_id)
        return await self._client._http.get_bytes(
            url,
            max_bytes=max_bytes,
            provider=dataset.provider,
            endpoint=dataset.data_go_id,
        )

    async def archive_files(self, data_go_id: str) -> dict[str, bytes]:
        """ZIP 파일데이터를 다운로드한 뒤 파일명 key의 bytes dict로 반환한다."""

        data = await self.download(data_go_id)
        return await asyncio.to_thread(parse_archive_files, data)

    async def spatial_features(
        self,
        data_go_id: str,
        *,
        name: str | None = None,
        geometry_types: Collection[str] | None = None,
    ) -> tuple[ForestSpatialFeature, ...]:
        """SHP/GeoJSON/GPX 파일데이터를 공간 feature DTO로 반환한다.

        `geometry_types`를 주면 해당 geometry만 좌표 변환·DTO 생성한다. 대형
        aggregate route archive에서 Point 레코드를 제외할 때 사용한다.
        """

        return await self._spatial_features(
            data_go_id, name=name, geometry_types=geometry_types
        )

    async def _spatial_features(
        self,
        data_go_id: str,
        *,
        name: str | None = None,
        geometry_types: Collection[str] | None = None,
        schema: FieldAliases | None = None,
    ) -> tuple[ForestSpatialFeature, ...]:
        dataset = file_dataset(data_go_id)
        data = await self.download(data_go_id)
        return await asyncio.to_thread(
            forest_spatial_features,
            data,
            dataset,
            name=name,
            geometry_types=geometry_types,
            schema=schema,
            schema_drift=self._client.schema_drift,
        )


def _page_params(
    params: Mapping[str, Any] | None,
    *,
    page_no: int,
    num_of_rows: int,
) -> dict[str, Any]:
    if page_no < 1:
        raise ValueError("page_no must be >= 1")
    if not 1 <= num_of_rows <= 1000:
        raise ValueError("num_of_rows must be between 1 and 1000")
    query: dict[str, Any] = dict(params) if params else {}
    query["pageNo"] = page_no
    query["numOfRows"] = num_of_rows
    return query


def _parse_recreation_forests(
    promotion_data: bytes,
    facility_data: bytes,
    policy_data: bytes,
    reservation_data: bytes,
    *,
    name: str | None,
    institution_id: str | None,
) -> tuple[RecreationForest, ...]:
    return build_recreation_forests(
        csv_records(promotion_data),
        csv_records(facility_data),
        csv_records(policy_data),
        csv_records(reservation_data),
        name=name,
        institution_id=institution_id,
    )


def _yn_value(value: str | bool | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "Y" if value else "N"
    if isinstance(value, str):
        return value
    raise TypeError(f"expected str, bool, or None, got {type(value).__name__}")


def _exclude_forecast_value(value: bool | None) -> int | None:
    if value is None:
        return None
    return int(value)


async def _submit_forest_go_download_history(
    session: AsyncSessionLike,
    dataset: FileDataset,
    *,
    timeout: float,
    rate_limiter: AsyncTokenBucket,
) -> None:
    if dataset.download_path is None or dataset.source_path is None:
        return

    tabs = _forest_go_tabs(dataset)
    popup_params = {
        "pblicDataId": dataset.data_go_id,
        "tabs": tabs,
        "searchSrvc": "",
        "subTitle": "",
        "fileNum": dataset.download_path,
        "url": dataset.source_path,
    }
    popup = await _forest_go_request_with_retry(
        lambda: _send_file_request(
            session,
            "GET",
            FOREST_GO_FILE_DOWNLOAD_POPUP_URL,
            rate_limiter=rate_limiter,
            params=popup_params,
            timeout=timeout,
        ),
        dataset=dataset,
        endpoint=FOREST_GO_FILE_DOWNLOAD_POPUP_URL,
        rate_limiter=rate_limiter,
    )
    _raise_for_file_status(
        popup,
        provider=dataset.provider,
        endpoint=FOREST_GO_FILE_DOWNLOAD_POPUP_URL,
    )

    history_data = {
        "dataType": dataset.download_path,
        "url": dataset.source_path,
        "pblicDataId": dataset.data_go_id,
        "tabs": tabs,
        "searchSrvc": "",
        "searchWrd": "",
        "searchCnd": "",
        "dnldPrps": dataset.download_purpose_code or "3",
        "dnldDetlPrps": "",
        "useAgree01": "Y",
    }
    response = await _forest_go_request_with_retry(
        lambda: _send_file_request(
            session,
            "POST",
            FOREST_GO_FILE_DOWNLOAD_HISTORY_URL,
            rate_limiter=rate_limiter,
            data=history_data,
            timeout=timeout,
            follow_redirects=False,
        ),
        dataset=dataset,
        endpoint=FOREST_GO_FILE_DOWNLOAD_HISTORY_URL,
        rate_limiter=rate_limiter,
        attempts=1,
    )
    _raise_for_file_status(
        response,
        provider=dataset.provider,
        endpoint=FOREST_GO_FILE_DOWNLOAD_HISTORY_URL,
    )


def _raise_for_file_status(
    response: ResponseLike,
    *,
    provider: str,
    endpoint: str,
) -> None:
    status = int(response.status_code)
    if status < 400:
        return
    message = f"HTTP {status}: {response.text[:200]}"
    if status in {401, 403}:
        raise ForestAuthError(
            message,
            provider=provider,
            endpoint=endpoint,
            status_code=status,
            failure_kind="auth",
        )
    if status == 429:
        raise ForestRateLimitError(
            message,
            provider=provider,
            endpoint=endpoint,
            status_code=status,
            failure_kind="rate_limit",
        )
    if 500 <= status < 600:
        raise ForestServerError(
            message,
            provider=provider,
            endpoint=endpoint,
            status_code=status,
            failure_kind="server",
        )
    raise ForestRequestError(
        message,
        provider=provider,
        endpoint=endpoint,
        status_code=status,
        failure_kind="request",
    )


def _forest_go_tabs(dataset: FileDataset) -> str:
    return "4" if "safety" in dataset.categories else "3"


async def _forest_go_request_with_retry(
    request: Callable[[], Awaitable[ResponseLike]],
    *,
    dataset: FileDataset,
    endpoint: str,
    rate_limiter: AsyncTokenBucket,
    attempts: int = 3,
    backoff: float = 0.5,
) -> ResponseLike:
    last_exc: httpx.HTTPError | None = None
    for attempt in range(attempts):
        await rate_limiter.acquire()
        try:
            return await request()
        except httpx.HTTPError as exc:  # pragma: no cover - network-dependent
            last_exc = exc
            if attempt + 1 < attempts:
                await asyncio.sleep(backoff * (2**attempt))
    raise ForestRequestError(
        f"forest.go.kr request failed: {last_exc}",
        provider=dataset.provider,
        endpoint=endpoint,
        failure_kind="network",
    ) from last_exc


_DATA_GO_KR_DOWNLOAD_HOSTS = frozenset({"www.data.go.kr", "data.go.kr"})


def _validate_download_url(url: str, *, base_url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _DATA_GO_KR_DOWNLOAD_HOSTS:
        raise ForestRequestError(
            f"data.go.kr file detail page linked to an untrusted download host: {url}",
            provider="data.go.kr",
            endpoint=base_url,
            failure_kind="untrusted_host",
        )
    return url


def _extract_download_url(html: str, *, base_url: str) -> str:
    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.IGNORECASE | re.DOTALL,
    ):
        text = match.group(1).strip()
        try:
            data = json.loads(text)
        except ValueError:
            continue
        urls = list(_walk_content_urls(data))
        if urls:
            return _validate_download_url(urljoin(base_url, urls[0]), base_url=base_url)

    fallback_match = re.search(r'"contentUrl"\s*:\s*"([^"]+)"', html)
    if fallback_match:
        return _validate_download_url(
            urljoin(base_url, fallback_match.group(1).replace("\\/", "/")),
            base_url=base_url,
        )

    raise ForestNoDataError(
        "data.go.kr file detail page did not contain a DataDownload contentUrl",
        provider="data.go.kr",
        endpoint=base_url,
        failure_kind="no_data",
    )


async def _get_detail_page(
    session: AsyncSessionLike,
    url: str,
    *,
    timeout: float,
    rate_limiter: AsyncTokenBucket,
) -> ResponseLike:
    await rate_limiter.acquire()
    try:
        return await _send_file_request(
            session, "GET", url, timeout=timeout, rate_limiter=rate_limiter
        )
    except httpx.HTTPError as exc:
        raise ForestRequestError(
            f"failed to fetch data.go.kr file detail page: {exc}",
            provider="data.go.kr",
            endpoint=url,
            failure_kind="network",
        ) from exc


async def _send_file_request(
    session: AsyncSessionLike,
    method: str,
    url: str,
    *,
    rate_limiter: AsyncTokenBucket,
    **kwargs: Any,
) -> ResponseLike:
    """첫 토큰을 확보한 파일 보조 요청을 redirect 과금과 함께 전송한다."""
    if isinstance(session, httpx.AsyncClient):
        follow_redirects = kwargs.pop("follow_redirects", None)
        return await send_after_token(
            session, session.build_request(method, url, **kwargs), rate_limiter,
            follow_redirects=follow_redirects,
        )
    if method == "POST":
        return await session.post(url, **kwargs)
    return await session.get(url, **kwargs)


def _walk_content_urls(value: Any) -> Iterator[str]:
    if isinstance(value, Mapping):
        content_url = value.get("contentUrl")
        if isinstance(content_url, str) and content_url:
            yield content_url
        for child in value.values():
            yield from _walk_content_urls(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_content_urls(child)
