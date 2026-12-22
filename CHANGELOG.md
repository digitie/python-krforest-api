# CHANGELOG

본 문서는 [Keep a Changelog](https://keepachangelog.com/ko/1.1.0/) 형식을 따른다. 버전은 [Semantic Versioning](https://semver.org/lang/ko/)을 따른다.

## [Unreleased]
- Python 기준을 3.12로 올렸다(`requires-python >=3.12`). 쓰는 앱이 모두 3.12다. CI도 3.12 하나로 돌린다. 공개 API와 해석 결과는 그대로다.

### 산림복지진흥원 소속기관 (2026-12-20)

- 소속기관 파일 크기를 제한하고 주소 충돌 표시 및 본원 좌표 격리를 적용했다.
- [파일 전용 모드와 소속기관 조회](docs/map-1691.md)를 추가했다.


### `http_transport=` 주입 (2026-12-12)

- `ForestClient(http_transport=...)`가 `httpx.AsyncBaseTransport | None = None`을 받는다. 주면 client가 만드는
  세션의 모든 요청(API·파일 다운로드·redirect 후속 포함)이 그 transport로 나간다(호출 로그 래퍼 등) —
  User-Agent·timeout·redirect 정책은 라이브러리 것을 그대로 쓴다. transport는 **빌린 것**이라 `aclose()`가
  닫지 않는다(호출자 소유). 연결 한도 같은 transport 옵션은 호출자 몫이다. `session=`과 함께 주면
  `ValueError`. 생략하면 종전과 같다.

### 형식 변경 감지 (2026-12-02)

- typed 모델로 파싱하는 endpoint(산악기상·산불위험 3종·청정넷 2종·산사태 예보발령·휴양림 예약·
  전국휴양림표준데이터)와 등산로·둘레길 SHP 레이어에서, 선언 필드의 원천 key 별칭이 응답 전체에서
  하나도 없으면 `ForestSchemaDriftError`(`ForestParseError` 하위, `failure_kind="schema_drift"`)를
  낸다. 종전엔 오류 없이 그 필드가 모든 행에서 None이었다. 값은 메시지에 싣지 않는다.
- 정상 코드·`totalCount>0`인데 그 page 범위에 행이 0건이면(`items` key 없음·`"items": ""` 모두)
  `ForestParseError(failure_kind="envelope")`. 마지막 page를 지난 빈 page는 정상, 산악기상 `obsid` 단건
  조회의 상류 quirk(`totalCount=1`·빈 items)는 경고만.
- 값 키는 응답 행 3개 이상일 때만 검사한다(식별 키는 항상). 모든 drift는 `krforest` logger에 남는다.
- `ForestClient(schema_drift="warn")`으로 경고만 남기게 낮출 수 있다(기본 `"raise"`).
- 실측하지 못한 필드는 `verified=False`로 표시해 사라져도 경고만 낸다: 전국휴양림표준데이터(403,
  표준 명세 기준), 사방댐(403), 포인트 SHP 4종(다운로드 이력 POST 없이 표본 불가). 함께 사라진 검증
  필드가 있으면 예외 메시지에 `[미검증]`, 속성 `unverified_fields`로 싣는다. 승격 절차는
  `krforest/_drift.py` 모듈 문서.
- `apis.data.go.kr` endpoint URL을 전부 `https://`로 바꿨다(산불통계·과거산사태·산사태예측·임도
  산사태·사방댐·휴양림 예약). data.go.kr 평문 http는 응답 없이 멈춘다.

### Fixed

- 전국휴양림표준데이터: data.go.kr 표준 명세 이름 `rcrfrstAr`(면적)·`mainFcltyNm`(주요시설)·
  `telephoneNumber`(전화)를 읽는다. 종전 파서는 `rcrfrstFcltyAr`·`mstrFclty`·`phoneNumber`만 읽어
  `area`·`main_facilities`·`phone_number`가 늘 None이었다. 옛 이름도 계속 읽는다.

### TPS 제어 변경

- 공통 `AsyncTokenBucket`으로 FIFO·취소·유한한 수치 검증·1 TPS 미만 설정을 지원한다.
- 파일 상세 조회, forest.go.kr 팝업 GET·이력 POST·재시도와 최종 다운로드가 같은 버킷을 사용한다.
- 사용법과 범위: `docs/async-tps.md`.

`docs/tasks.md`에서 "0.2.0 파괴적 변경을 계기로 도입"으로 계획됐던 문서다. 과거 변경 이력은 `docs/journal.md`와 `docs/decisions.md`(ADR)에 이미 기록되어 있으므로 여기서는 소급 작성하지 않고, 이 시점 이후의 사용자 가시 변경만 기록한다.

### Added

- `client.safety.dust_measurements()`와 `client.safety.dust_stations()`를 추가했다. 청정넷(AICAN) 산림 미세먼지 측정넷의 실시간 PM10/PM2.5/PM1.0·기상 측정값과 관측소 메타데이터(명칭, 좌표, 주소, 장비)를 각각 `ForestDustMeasurement`/`ForestDustStation` typed model로 제공한다. 두 모델의 `station_code`(`obsrr_tpcd`)가 서로의 join key다.
- `ApiEndpoint`/`CatalogEntry`에 `response_type_value` 필드를 추가했다. 응답 타입 파라미터의 값이 provider별로 다른 경우(예: 청정넷의 `contentType=JSON` 대문자 필수) catalog 선언만으로 override할 수 있다.
- `_http._normalize_payload`가 `response.header`/`response.body`로 감싸지 않고 `resultCode`/`items`를 최상위에 바로 반환하는 응답 envelope(청정넷/AICAN 계열)도 인식하도록 확장했다. JSON은 `resultCode`가 root에 바로 오고, XML은 벤더의 임의 root tag(`<ResponseBaseDTO>` 등, `<response>`가 아님) 바로 아래에 온다 — 둘 다 인식한다.
- `MountainWeather`에 `region_name`/`elevation` 필드를 추가했다. `client.travel.mountain_weather()`에 `local_area`/`obs_id`/`observation_time` 파라미터를 추가했다(vendor의 `localArea`/`obsid`/`tm`에 대응; `observation_time`은 `MountainWeather.observed_at`의 파싱된 `datetime`과 구분하기 위한 이름이다).
- `client.travel.mountain_weather_stations()`를 추가했다. `mountain_weather()`가 좌표 보완에 쓰는 454개 관측지점 정적 참조 테이블을 새 `MountainStation` typed model 튜플로 직접 반환한다. 원격 호출 없는 로컬 데이터라 `client.catalog()`처럼 동기(sync) 메서드다.

### Fixed

- `parser.parse_datetime`이 구분자 없는 12자리 `yyyyMMddHHmm` 문자열(예: `mountain_weather`의 `tm`, `wildfire_risk_forecast`의 `analdate`)에서 분(minute) 값을 잘못 파싱하던 기존 버그를 수정했다. `strptime("%Y%m%d%H%M%S")`가 자릿수를 넘나들며 역추적해 예를 들어 `"202511011530"`을 `15:30` 대신 `15:03`으로 잘못 해석했다. 숫자 전용 문자열은 이제 `datetime.fromisoformat`도 거치지 않고 길이(8/10/12/14자리)로만 형식을 고정한다(애매한 길이의 숫자열에서 `fromisoformat`도 같은 종류의 오류를 낼 수 있어서다).
- `client.travel.mountain_weather()`가 실제 서비스키로 호출될 때 `latitude`/`longitude`가 항상 `None`이었던 결함을 고쳤다(**주의: 이 endpoint를 좌표가 항상 비어 있다고 가정하고 다루던 다운스트림 코드가 있다면 이제 실제 값이 채워지므로 확인이 필요하다**). 실제 `mountListSearch` 응답에는 좌표 필드가 전혀 없는데, 기존 parser는 존재하지 않는 필드(`xValue`/`yValue` 등)를 찾고 있었다. 이제 벤더 기술문서의 관측지점 표(454개, `mountain_weather_stations()`로도 조회 가능)를 `obs_id` 기준으로 조회해 좌표·고도·지역명을 채운다. 이 표는 라이브 API의 실제 관측소 전체(약 513개)를 100% 덮지 않는다(~88% coverage) — 커버되지 않는 `obs_id`는 이 네 필드가 여전히 `None`이다.
- `MountainWeather.wind_direction_10m_name`/`wind_direction_2m_name`이 결측 sentinel 문자열 `"-"`를 그대로 노출하던 것을 `None`으로 고쳤다(같은 API의 숫자 필드는 이미 `None`으로 정규화되고 있었다).
- 청정넷(AICAN) 응답의 flat envelope에서 `resultMsg`가 없으면 에러 메시지에 문자열 `"None"`이 새던 것을 고쳤다.
- `client.travel.mountain_weather(local_area=, obs_id=, observation_time=)`와 `client.safety.dust_measurements(start_date=, end_date=)`가 도입 직후 `**params`로 vendor 원본 파라미터 이름(`localArea`/`obsid`/`tm`, `startDt`/`endDt`)을 직접 전달하는 방식을 무조건 덮어써 조용히 무시하던 것을 고쳤다(named 인자가 `None`이면 `**params` 값을 그대로 둔다).
