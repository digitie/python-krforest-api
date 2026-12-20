"""원격 응답 레코드를 공개 Pydantic 모델로 파싱하는 함수."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from ._convert import (
    ADDRESS_KEYS,
    LATITUDE_KEYS,
    LONGITUDE_KEYS,
    extract_address,
    extract_coordinate,
    to_float_or_none,
)
from ._drift import FieldAliases, live, unverified
from ._mountain_stations import MOUNTAIN_STATIONS
from .exceptions import ForestParseError
from .models import (
    ErosionControlDam,
    ForestDustMeasurement,
    ForestDustStation,
    ForestWelfareInstitution,
    LandslideForecastIssue,
    MountainWeather,
    RecreationForestReservation,
    StandardRecreationForest,
    WildfireRiskForecast,
)

KST = timezone(timedelta(hours=9))
WildfireScope = Literal["national", "sido", "sigungu"]

_INSTITUTION_ID_KEYS = (
    "institution_id",
    "insttId",
    "insttid",
    "기관ID",
    "기관아이디",
    "기관코드",
    "휴양림ID",
)
_INSTITUTION_NAME_KEYS = (
    "institution_name",
    "insttNm",
    "insttnm",
    "기관명",
    "휴양림명",
    "자연휴양림명",
    "명칭",
)
_GOODS_NAME_KEYS = ("goodsNm", "goodsnm", "상품명", "객실명", "시설명")
_STAY_DATE_KEYS = ("stngDt", "stngdt", "숙박일자", "이용일자")
_STATUS_KEYS = ("status", "상태", "예약상태")

# ---------------------------------------------------------------------------
# 모델 필드 → 원천 key 별칭 표
# ---------------------------------------------------------------------------
# 파서와 형식 변경 검사(:mod:`krforest._drift`)가 같은 표를 쓴다. ``RESPONSE_SCHEMAS``는
# endpoint마다 "원천이 보내는 필드"만 고른다 — 원천에 처음부터 없거나 희소한 필드는 빼고
# 그 이유를 적는다. 2026-12-02 live 응답(page 1)으로 맞췄다.

MOUNTAIN_WEATHER_FIELDS: dict[str, tuple[str, ...]] = {
    "obs_id": ("obsid", "obsId", "obs_id", "관측소ID"),
    "obs_name": ("obsname", "obsName", "obs_name", "관측소명"),
    "local_area": ("localarea", "localArea", "local_area", "지역"),
    "observed_at": ("tm", "observedAt", "관측시간"),
    "temperature_10m": ("tm10m", "temperature10m", "기온10m"),
    "temperature_2m": ("tm2m", "temperature2m", "기온2m"),
    "humidity_10m": ("hm10m", "humidity10m", "습도10m"),
    "humidity_2m": ("hm2m", "humidity2m", "습도2m"),
    "pressure": ("pa", "pressure", "기압"),
    "rainfall_tipping": ("rn", "rainfallTipping", "전도식강우량"),
    "rainfall_weight": ("cprn", "rainfallWeight", "무게식강우량"),
    "ground_temperature": ("ts", "groundTemperature", "지면온도"),
    "wind_direction_10m": ("wd10m", "windDirection10m", "풍향10m"),
    "wind_direction_10m_name": ("wd10mstr", "windDirection10mName", "풍향10m문자"),
    "wind_direction_2m": ("wd2m", "windDirection2m", "풍향2m"),
    "wind_direction_2m_name": ("wd2mstr", "windDirection2mName", "풍향2m문자"),
    "wind_speed_10m": ("ws10m", "windSpeed10m", "풍속10m"),
    "wind_speed_2m": ("ws2m", "windSpeed2m", "풍속2m"),
}

_WILDFIRE_COMMON_FIELDS: dict[str, tuple[str, ...]] = {
    "analysis_at": ("analdate", "analysisAt", "분석일시"),
    "area": ("area", "areaName", "지역"),
    "upper_region_code": ("upplocalcd", "upperRegionCode", "상위지역코드"),
    "d1": ("d1",),
    "d2": ("d2",),
    "d3": ("d3",),
    "d4": ("d4",),
    "maximum": ("maxi", "maximum", "max"),
    "mean_average": ("meanavg", "meanAverage", "평균"),
    "minimum": ("mini", "minimum", "min"),
    "standard_deviation": ("std", "standardDeviation", "표준편차"),
}
WILDFIRE_FIELDS: dict[WildfireScope, dict[str, tuple[str, ...]]] = {
    "national": {
        **_WILDFIRE_COMMON_FIELDS,
        "region_code": ("regioncode", "regionCode", "지역코드", "sigucode"),
        "region_name": ("doname", "regionName", "시도명", "sigun", "시군구명"),
    },
    "sigungu": {
        **_WILDFIRE_COMMON_FIELDS,
        "region_code": (
            "sigucode", "sigunguCode", "시군구코드", "regioncode", "regionCode", "지역코드"
        ),
        "region_name": ("sigun", "sigunguName", "regionName", "시군구명", "doname", "시도명"),
    },
}
WILDFIRE_FIELDS["sido"] = WILDFIRE_FIELDS["national"]

DUST_MEASUREMENT_FIELDS: dict[str, tuple[str, ...]] = {
    "station_code": ("obsrr_tpcd",),
    "observed_at": ("obsrt_dtm",),
    "temperature": ("obsrt_tmprt",),
    "humidity": ("obsrt_hmdt",),
    "wind_direction": ("obsrt_wndrc_val",),
    "wind_speed": ("obsrt_ws",),
    "pm10": ("obsrt_pm10_val",),
    "pm25": ("obsrt_pm25_val",),
    "pm01": ("obsrt_pm01_val",),
    "avoc_pm10": ("avoc_obsrt_pm10_val",),
    "avoc_pm25": ("avoc_obsrt_pm25_val",),
    "avoc_pm01": ("avoc_obsrt_pm01_val",),
}

DUST_STATION_FIELDS: dict[str, tuple[str, ...]] = {
    "station_name": ("obsrr_nm",),
    "station_code": ("obsrr_tpcd",),
    "station_group_code": ("obsrr_group_cd",),
    "description": ("obsrr_dscrt",),
    "address": (*ADDRESS_KEYS, "obsrr_addr"),
    "installed_at": ("obsrr_instl_dt",),
    "equipment_name": ("eqpmn_nm",),
    "equipment_model": ("eqpmn_model_nm",),
    "equipment_maker": ("eqpmn_mkr_nm",),
    "equipment_reference_number": ("obsrr_mdm_no",),
    "elevation": ("obsrr_haslv",),
    "latitude": (*LATITUDE_KEYS, "obsrr_lttd"),
    "longitude": (*LONGITUDE_KEYS, "obsrr_lngtd"),
}

LANDSLIDE_FORECAST_ISSUE_FIELDS: dict[str, tuple[str, ...]] = {
    "issue_kind_code": ("frcstIssuKindCd", "forecastIssueKindCode"),
    "issue_kind_name": ("frcstIssuKindNm", "forecastIssueKindName"),
    "issuing_institution": ("ocrnFrcstIssuInsttNm", "issuingInstitution", "발생예보발령기관명"),
    "status": ("frcstIssuStts", "status", "예보발령상태"),
    "issued_at": ("frstFrcstIssuDt", "firstForecastIssueDate", "발령일시"),
}

RECREATION_FOREST_RESERVATION_FIELDS: dict[str, tuple[str, ...]] = {
    "institution_id": _INSTITUTION_ID_KEYS,
    "institution_name": _INSTITUTION_NAME_KEYS,
    "goods_name": _GOODS_NAME_KEYS,
    "stay_date": _STAY_DATE_KEYS,
    "status": _STATUS_KEYS,
}

# 전국휴양림표준데이터(tn_pubr_public_rcrfrst_api). data.go.kr 표준 명세(2026-12-02 확인)는
# 면적 ``rcrfrstAr``·주요시설 ``mainFcltyNm``·전화 ``telephoneNumber``다. 종전 파서는
# ``rcrfrstFcltyAr``·``mstrFclty``·``phoneNumber``만 읽어 세 필드가 늘 None이었다 — 옛 이름도 둔다.
STANDARD_RECREATION_FOREST_FIELDS: dict[str, tuple[str, ...]] = {
    "name": ("rcrfrstNm", "휴양림명"),
    "sido_name": ("ctprvnNm", "시도명"),
    "forest_type": ("rcrfrstType", "휴양림구분"),
    "area": ("rcrfrstAr", "rcrfrstFcltyAr", "휴양림면적"),
    "capacity": ("aceptncCo", "수용인원수"),
    "entrance_fee": ("admfee", "입장료"),
    "accommodation_available": ("stayngPosblYn", "숙박가능여부"),
    "main_facilities": ("mainFcltyNm", "mstrFclty", "주요시설명"),
    "address": (*ADDRESS_KEYS, "소재지도로명주소", "소재지지번주소"),
    "management_agency": ("institutionNm", "관리기관명"),
    "phone_number": ("telephoneNumber", "phoneNumber", "휴양림전화번호", "관리기관전화번호"),
    "homepage_url": ("homepageUrl", "홈페이지주소"),
    "latitude": LATITUDE_KEYS,
    "longitude": LONGITUDE_KEYS,
    "reference_date": ("referenceDate", "데이터기준일자"),
    "institution_code": ("instt_code", "제공기관코드"),
}


def _pick(fields: dict[str, tuple[str, ...]], *exclude: str) -> dict[str, tuple[str, ...]]:
    return {name: aliases for name, aliases in fields.items() if name not in exclude}


EROSION_CONTROL_DAM_FIELDS: dict[str, tuple[str, ...]] = {
    "latitude": LATITUDE_KEYS,
    "longitude": LONGITUDE_KEYS,
}

_STANDARD_SPEC = (
    "data.go.kr 표준 명세 15013111(2026-12-02 확인) — 로컬·prod Map 키 모두 403이라 실측 없음"
)
_DAM_GUESS = "파서 별칭(추정) — 이 키로 403이고 공개 명세에 출력 필드가 없어 실측·명세 없음"

_WILDFIRE_IDENTITY = ("analysis_at", "area", "region_code", "region_name")

RESPONSE_SCHEMAS: dict[str, FieldAliases] = {
    # 응답에 좌표·고도·지역명이 없다(정적 관측지점 표로 채운다) — 표의 필드는 전부 온다.
    "mountain_weather": live(
        MOUNTAIN_WEATHER_FIELDS, identity=("obs_id", "obs_name", "local_area", "observed_at")
    ),
    # 전국·시도 응답에는 상위지역코드가 없다(시군구만).
    "wildfire_risk_forecast": live(
        _pick(WILDFIRE_FIELDS["national"], "upper_region_code"), identity=_WILDFIRE_IDENTITY
    ),
    "wildfire_risk_forecast_sido": live(
        _pick(WILDFIRE_FIELDS["sido"], "upper_region_code"), identity=_WILDFIRE_IDENTITY
    ),
    "wildfire_risk_forecast_sigungu": live(WILDFIRE_FIELDS["sigungu"], identity=_WILDFIRE_IDENTITY),
    # 측정값 key는 값이 비면 빠질 수 있다(1행 page 실측) — 관측소·시각만 식별 키다.
    "forest_dust_measurements": live(
        DUST_MEASUREMENT_FIELDS, identity=("station_code", "observed_at")
    ),
    # 관측소 응답은 빈 값을 key째 뺀다: 좌표 73/84·고도 53/84·설명 39/84·장비 82/84·
    # 관리번호 33/84행에만 있다(2026-12-02) — 한 page가 통째로 그런 행일 수 있어 검사하지 않는다.
    "forest_dust_stations": live(_pick(
        DUST_STATION_FIELDS,
        "description",
        "equipment_name",
        "equipment_model",
        "equipment_maker",
        "equipment_reference_number",
        "elevation",
        "latitude",
        "longitude",
    ), identity=("station_name", "station_code")),
    "landslide_forecast_issues": live(
        LANDSLIDE_FORECAST_ISSUE_FIELDS, identity=("issue_kind_code", "issued_at")
    ),
    "national_recreation_forest_reservations": live(
        RECREATION_FOREST_RESERVATION_FIELDS,
        identity=("institution_id", "institution_name", "goods_name", "stay_date"),
    ),
    # 로컬 키·prod Map 키 모두 403(미등록)이라 live 응답을 못 떴다 — 표준 명세의 출력 필드로
    # 맞추고 미검증(경고만)으로 둔다.
    "standard_recreation_forests": unverified(
        STANDARD_RECREATION_FOREST_FIELDS, _STANDARD_SPEC, identity=("name",)
    ),
    "erosion_control_dams": unverified(EROSION_CONTROL_DAM_FIELDS, _DAM_GUESS),
}
"""``ForestClient``가 typed 모델로 파싱하는 endpoint별 선언 필드. raw endpoint는 key를 해석하지
않으므로 검사하지 않는다. 미검증 필드를 검증으로 올리는 절차는 :mod:`krforest._drift` 참고."""


def parse_mountain_weather(row: dict[str, Any]) -> MountainWeather:
    """산악기상 원본 레코드를 typed 관측 모델로 파싱한다.

    ``mountListSearch`` 응답 자체는 좌표·고도·지역명을 담지 않으므로,
    ``obs_id``로 관측지점 정적 참조 테이블(라이브러리에 내장된 벤더 기술문서
    스냅샷)을 조회해 ``latitude``/``longitude``/``elevation``/``region_name``
    을 채운다. 응답에 좌표 필드가 실제로 포함된 경우(향후 provider 변경 등)에는
    그 값을 우선한다. ``obs_name``은 항상 응답 그대로이며(참조 테이블로
    보완하지 않는다), 참조 테이블에 없는 ``obs_id``는 네 필드 모두 ``None``으로
    남는다.
    """

    key_map = _lower_key_map(row)
    fields = MOUNTAIN_WEATHER_FIELDS

    def text(name: str) -> str | None:
        return first_text(row, *fields[name], key_map=key_map)

    def number(name: str) -> float | None:
        return _first_float(row, *fields[name], key_map=key_map)

    obs_id = text("obs_id")
    station = MOUNTAIN_STATIONS.get(obs_id) if obs_id else None
    latitude, longitude = extract_coordinate(row)
    if latitude is None and longitude is None and station is not None:
        latitude, longitude = station.latitude, station.longitude
    return MountainWeather(
        obs_id=obs_id,
        obs_name=text("obs_name"),
        local_area=text("local_area"),
        region_name=station.region_name if station else None,
        elevation=station.elevation if station else None,
        latitude=latitude,
        longitude=longitude,
        observed_at=parse_datetime(text("observed_at")),
        temperature_10m=number("temperature_10m"),
        temperature_2m=number("temperature_2m"),
        humidity_10m=number("humidity_10m"),
        humidity_2m=number("humidity_2m"),
        pressure=number("pressure"),
        rainfall_tipping=number("rainfall_tipping"),
        rainfall_weight=number("rainfall_weight"),
        ground_temperature=number("ground_temperature"),
        wind_direction_10m=number("wind_direction_10m"),
        wind_direction_10m_name=_none_if_dash(text("wind_direction_10m_name")),
        wind_direction_2m=number("wind_direction_2m"),
        wind_direction_2m_name=_none_if_dash(text("wind_direction_2m_name")),
        wind_speed_10m=number("wind_speed_10m"),
        wind_speed_2m=number("wind_speed_2m"),
        raw=row,
    )


def parse_wildfire_risk_forecast(
    row: dict[str, Any], *, scope: WildfireScope = "national"
) -> WildfireRiskForecast:
    """산불위험지수 V2 전국·시도·시군구 row를 typed 모델로 파싱한다."""

    if scope not in {"national", "sido", "sigungu"}:
        raise ValueError(f"unsupported wildfire risk scope: {scope!r}")
    key_map = _lower_key_map(row)
    fields = WILDFIRE_FIELDS[scope]

    def text(name: str) -> str | None:
        return first_text(row, *fields[name], key_map=key_map)

    def number(name: str) -> float | None:
        return _first_float(row, *fields[name], key_map=key_map)

    return WildfireRiskForecast(
        scope=scope,
        analysis_at=parse_datetime(text("analysis_at")),
        area=text("area"),
        region_code=text("region_code"),
        region_name=text("region_name"),
        upper_region_code=text("upper_region_code"),
        d1=number("d1"),
        d2=number("d2"),
        d3=number("d3"),
        d4=number("d4"),
        maximum=number("maximum"),
        mean_average=number("mean_average"),
        minimum=number("minimum"),
        standard_deviation=number("standard_deviation"),
        raw=row,
    )


def parse_forest_dust_measurement(row: dict[str, Any]) -> ForestDustMeasurement:
    """청정넷(AICAN) 측정데이터 row를 typed 모델로 파싱한다."""

    key_map = _lower_key_map(row)
    fields = DUST_MEASUREMENT_FIELDS

    def number(name: str) -> float | None:
        return _first_float(row, *fields[name], key_map=key_map)

    return ForestDustMeasurement(
        station_code=first_text(row, *fields["station_code"], key_map=key_map),
        observed_at=parse_datetime(first_text(row, *fields["observed_at"], key_map=key_map)),
        temperature=number("temperature"),
        humidity=number("humidity"),
        wind_direction=number("wind_direction"),
        wind_speed=number("wind_speed"),
        pm10=number("pm10"),
        pm25=number("pm25"),
        pm01=number("pm01"),
        avoc_pm10=number("avoc_pm10"),
        avoc_pm25=number("avoc_pm25"),
        avoc_pm01=number("avoc_pm01"),
        raw=row,
    )


def parse_forest_dust_station(row: dict[str, Any]) -> ForestDustStation:
    """청정넷(AICAN) 운영현황(관측소 속성) row를 typed 모델로 파싱한다."""

    latitude, longitude = extract_coordinate(
        row,
        extra_latitude_keys=("obsrr_lttd",),
        extra_longitude_keys=("obsrr_lngtd",),
    )
    address = extract_address(row, extra_keys=("obsrr_addr",))
    key_map = _lower_key_map(row)
    fields = DUST_STATION_FIELDS

    def text(name: str) -> str | None:
        return first_text(row, *fields[name], key_map=key_map)

    return ForestDustStation(
        station_name=text("station_name"),
        station_code=text("station_code"),
        station_group_code=text("station_group_code"),
        description=text("description"),
        address=address,
        installed_at=text("installed_at"),
        equipment_name=text("equipment_name"),
        equipment_model=text("equipment_model"),
        equipment_maker=text("equipment_maker"),
        equipment_reference_number=text("equipment_reference_number"),
        elevation=_first_float(row, *fields["elevation"], key_map=key_map),
        latitude=latitude,
        longitude=longitude,
        raw=row,
    )


def parse_landslide_forecast_issue(row: dict[str, Any]) -> LandslideForecastIssue:
    """산사태 예보발령 API row를 typed 모델로 파싱한다."""

    key_map = _lower_key_map(row)
    fields = LANDSLIDE_FORECAST_ISSUE_FIELDS

    def text(name: str) -> str | None:
        return first_text(row, *fields[name], key_map=key_map)

    return LandslideForecastIssue(
        issue_kind_code=text("issue_kind_code"),
        issue_kind_name=text("issue_kind_name"),
        issuing_institution=text("issuing_institution"),
        status=text("status"),
        issued_at=parse_datetime(text("issued_at")),
        raw=row,
    )


def parse_erosion_control_dam(row: dict[str, Any]) -> ErosionControlDam:
    """사방댐 원본 레코드를 좌표 포함 모델로 파싱한다."""

    latitude, longitude = extract_coordinate(row)
    return ErosionControlDam(latitude=latitude, longitude=longitude, raw=row)


def parse_recreation_forest_reservation(row: dict[str, Any]) -> RecreationForestReservation:
    """국립자연휴양림 예약정보 레코드를 안정적인 필드로 파싱한다."""

    key_map = _lower_key_map(row)
    return RecreationForestReservation(
        institution_id=first_text(row, *_INSTITUTION_ID_KEYS, key_map=key_map),
        institution_name=first_text(row, *_INSTITUTION_NAME_KEYS, key_map=key_map),
        goods_name=first_text(row, *_GOODS_NAME_KEYS, key_map=key_map),
        stay_date=first_text(row, *_STAY_DATE_KEYS, key_map=key_map),
        status=first_text(row, *_STATUS_KEYS, key_map=key_map),
        raw=row,
    )


def parse_standard_recreation_forest(row: dict[str, Any]) -> StandardRecreationForest:
    """전국휴양림표준데이터 레코드를 주소와 좌표 포함 모델로 파싱한다."""

    latitude, longitude = extract_coordinate(row)
    address = extract_address(row, extra_keys=("소재지도로명주소", "소재지지번주소"))
    key_map = _lower_key_map(row)
    fields = STANDARD_RECREATION_FOREST_FIELDS

    def text(name: str) -> str | None:
        return first_text(row, *fields[name], key_map=key_map)

    return StandardRecreationForest(
        name=text("name"),
        sido_name=text("sido_name"),
        forest_type=text("forest_type"),
        area=text("area"),
        capacity=text("capacity"),
        entrance_fee=text("entrance_fee"),
        accommodation_available=text("accommodation_available"),
        main_facilities=text("main_facilities"),
        address=address,
        management_agency=text("management_agency"),
        phone_number=text("phone_number"),
        homepage_url=text("homepage_url"),
        latitude=latitude,
        longitude=longitude,
        reference_date=text("reference_date"),
        institution_code=text("institution_code"),
        raw=row,
    )


def _lower_key_map(row: Mapping[str, Any]) -> dict[str, str]:
    """row의 키를 소문자 기준으로 한 번만 색인한다."""

    return {str(key).lower(): key for key in row}


def first_text(
    row: Mapping[str, Any], *keys: str, key_map: Mapping[str, str] | None = None
) -> str | None:
    """대소문자 차이를 흡수해 첫 번째 비어 있지 않은 문자열 값을 찾는다."""

    lower_key_map = key_map if key_map is not None else _lower_key_map(row)
    for key in keys:
        value = _strip_or_none(row.get(key))
        if value is not None:
            return value
        actual_key = lower_key_map.get(key.lower())
        if actual_key is None:
            continue
        value = _strip_or_none(row.get(actual_key))
        if value is not None:
            return value
    return None


def _strip_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _none_if_dash(value: str | None) -> str | None:
    """산악기상(mtweather) 등 일부 provider는 결측값을 문자열 "-"로 반환한다.

    숫자 필드는 ``to_float_or_none``의 ``ValueError`` 처리로 이미 ``None``이
    되지만, 문자열 필드(예: 풍향 방위 문자)는 그대로 "-"가 남으므로 명시적으로
    걸러낸다.
    """

    return None if value == "-" else value


def _first_float(
    row: Mapping[str, Any], *keys: str, key_map: Mapping[str, str] | None = None
) -> float | None:
    value = first_text(row, *keys, key_map=key_map)
    return to_float_or_none(value)


def parse_datetime(value: Any) -> datetime | None:
    """공공 API 날짜 문자열을 KST aware datetime으로 변환한다."""

    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=KST)
    text = _strip_or_none(value)
    if text is None:
        return None
    normalized = text.replace("/", "-").replace("T", " ")
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"

    if normalized.isdigit():
        # 구분자 없는 숫자열(예: yyyyMMddHHmm)은 길이로 형식을 고정해서만 파싱한다.
        # datetime.fromisoformat()도 strptime의 %H%M%S 등도 자릿수를 넘나들며
        # 잘못 역추적할 수 있어(예: "202511011530"을 15:03으로 오인), 둘 다 거치지
        # 않고 이 분기에서 바로 처리해야 한다.
        digit_format = {
            14: "%Y%m%d%H%M%S",
            12: "%Y%m%d%H%M",
            10: "%Y%m%d%H",
            8: "%Y%m%d",
        }.get(len(normalized))
        if digit_format is None:
            return None
        try:
            digit_parsed = datetime.strptime(normalized, digit_format)
        except ValueError:
            return None
        return digit_parsed.replace(tzinfo=KST)

    parsed: datetime | None
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = None
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
        ):
            try:
                parsed = datetime.strptime(normalized, fmt)
            except ValueError:
                continue
            break
    if parsed is None:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=KST)


WELFARE_SCHEMA = live(
    {
        "source_id": ("연번",),
        "name": ("기관",),
        "tel": ("연락처",),
        "address": ("도로명주소",),
        "jibun_address": ("구주소",),
        "latitude": ("위도",),
        "longitude": ("경도",),
        "legal_code": ("법정코드",),
    },
    source="15061976 CSV 2026-12-20",
    identity=("source_id", "name"),
)


def parse_forest_welfare_institution(row: Mapping[str, str]) -> ForestWelfareInstitution:
    if not row.get("연번") or not row.get("기관"):
        raise ForestParseError(
            "15061976: 연번 또는 기관 누락", endpoint="15061976", failure_kind="parse"
        )
    latitude, longitude = extract_coordinate(row)
    coordinate_conflict = (
        row.get("법정코드") == "3017011200" and longitude == 128.387856
    )
    if coordinate_conflict:
        latitude = longitude = None
    address_conflict = "양서동로 372" in row.get("구주소", "") and "계정리 산6" in row.get(
        "도로명주소", ""
    )
    return ForestWelfareInstitution(
        source_id=row["연번"],
        name=row["기관"],
        tel=row.get("연락처"),
        address=row.get("도로명주소") or row.get("구주소"),
        jibun_address=row.get("구주소"),
        latitude=latitude,
        longitude=longitude,
        legal_code=row.get("법정코드"),
        coordinate_conflict=coordinate_conflict,
        address_conflict=address_conflict,
        raw=row,
    )
