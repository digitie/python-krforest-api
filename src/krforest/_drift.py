"""원천 형식 변경(schema drift) 감지.

파서는 key가 없으면 조용히 None을 넣는다. 원천이 필드 이름을 바꾸면 오류 없이 모든 행이
비게 된다(python-krex-api#22 휴게소 표준데이터 사고와 같은 부류). 그래서 응답마다 "원천이
보내는 필드 → key 별칭" 표(:mod:`krforest.parser`·:mod:`krforest.spatial`)를 두고, 응답의
**모든 행에서** 어떤 선언 필드의 별칭이 하나도 없으면 형식 변경으로 본다.

## 검증된 필드와 미검증 필드

표의 각 필드는 :class:`SourceField` ``(aliases, verified, source)``다.

- ``verified=True``: 실제 응답 표본으로 key가 온다는 것을 확인한 필드. 사라지면 기본
  (``schema_drift="raise"``)에서 :class:`~krforest.exceptions.ForestSchemaDriftError`를 낸다.
- ``verified=False``: 원천 명세나 파서 별칭으로만 아는 필드(이 키로 403인 endpoint, 다운로드 이력
  POST 없이는 받을 수 없는 forest.go.kr 포인트 SHP). 명세·추정이 틀렸을 수 있으므로 사라져도
  클라이언트 모드와 무관하게 ``krforest`` logger 경고만 낸다. 검증된 필드가 함께 사라지면 예외
  메시지에 ``[미검증]`` 표시로 같이 싣고 ``unverified_fields``에 이름을 담는다.

## 식별 키와 값 키

``identity=True``인 필드(id·이름·시각처럼 행마다 반드시 오는 key)는 행 수와 무관하게 본다. 나머지
값 키는 원천이 빈 값을 key째 빼기도 하므로(청정넷 1행 page에서 측정값 key가 빠진다) 응답 행이
:data:`MIN_ROWS_FOR_VALUE_KEYS`개 이상일 때만 본다. SHP처럼 key가 행이 아니라 레이어 필드 목록에서
오면 ``row_count``로 실제 행 수를 넘긴다.

모든 drift(경고·예외 모두)는 ``krforest`` logger에 필드·key 이름만으로 남는다(값 없음).

미검증 필드를 검증으로 올리는 법:

1. 그 endpoint가 등록된 키로 읽기 전용 GET을 한두 번 해 실제 응답을 뜬다(키는 출력하지 않는다).
   forest.go.kr 파일은 폼 제출(다운로드 이력 POST) 허락을 받은 뒤에만 받는다.
2. item key 이름(값 없이)을 ``tests/data/krforest_live_keys_<YYYY-MM-DD>.json``에 남긴다.
3. 표에서 그 필드를 ``live(...)``로 바꾼다(명세와 실측이 다르면 실측을 따르고 별칭을 고친다).
4. ``tests/test_schema_drift.py``의 live 표본 시험이 그 endpoint를 돌게 한다.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from .exceptions import ForestSchemaDriftError

SchemaDriftMode = Literal["raise", "warn"]
SCHEMA_DRIFT_MODES: tuple[SchemaDriftMode, ...] = ("raise", "warn")

LIVE_2026_12_02 = "2026-12-02 live 응답 page 1 실측"
MIN_ROWS_FOR_VALUE_KEYS = 3

_LOGGER = logging.getLogger("krforest")
_MAX_UNMAPPED_KEYS = 10


@dataclass(frozen=True, slots=True)
class SourceField:
    """파서가 읽는 원천 필드 하나: 받아들이는 key 이름들과 그 근거."""

    aliases: tuple[str, ...]
    verified: bool
    source: str
    identity: bool = False


FieldAliases = Mapping[str, SourceField]
"""모델 필드 → 원천 필드(대소문자 무시, :func:`krforest.parser.first_text`와 같은 규칙)."""


def live(
    fields: Mapping[str, tuple[str, ...]],
    source: str = LIVE_2026_12_02,
    *,
    identity: Iterable[str] = (),
) -> dict[str, SourceField]:
    """실측 표본으로 확인한 필드 표. ``identity``는 행마다 반드시 오는 필드 이름이다."""

    return _table(fields, True, source, identity)


def unverified(
    fields: Mapping[str, tuple[str, ...]], source: str, *, identity: Iterable[str] = ()
) -> dict[str, SourceField]:
    """명세·추정으로만 아는 필드 표(사라져도 경고만)."""

    return _table(fields, False, source, identity)


def _table(
    fields: Mapping[str, tuple[str, ...]], verified: bool, source: str, identity: Iterable[str]
) -> dict[str, SourceField]:
    ids = set(identity)
    if ids - set(fields):
        raise ValueError(f"identity fields not in table: {sorted(ids - set(fields))}")
    return {
        name: SourceField(aliases, verified, source, name in ids)
        for name, aliases in fields.items()
    }


def validate_schema_drift_mode(mode: str) -> SchemaDriftMode:
    """``schema_drift`` 인자를 검증한다."""

    if mode not in SCHEMA_DRIFT_MODES:
        raise ValueError(f"schema_drift must be one of {SCHEMA_DRIFT_MODES}, got {mode!r}")
    return mode


def check_schema_drift(
    endpoint: str,
    key_sets: Iterable[Iterable[object]],
    schema: FieldAliases,
    *,
    mode: SchemaDriftMode = "raise",
    provider: str | None = None,
    row_count: int | None = None,
) -> None:
    """한 응답의 행별 key 집합에서 선언 필드의 별칭이 모두 사라졌는지 본다.

    행이 없으면 아무것도 하지 않는다. 값이 빈 key(``""``·null)는 있는 것으로 본다 —
    키 부재와 값 비어 있음은 다르다. 일부 행에만 key가 없는 것은 정상(희소 필드)이다.
    검증된 필드가 사라지면 ``mode``를 따르고(기본 raise), 미검증 필드만 사라지면 항상 경고다.
    메시지에 값은 싣지 않는다.
    """

    keys: dict[str, None] = {}
    rows = 0
    for key_set in key_sets:
        rows += 1
        for key in key_set:
            keys.setdefault(str(key))
    if row_count is not None and rows:
        rows = row_count
    if not rows or not schema:
        return
    check_values = rows >= MIN_ROWS_FOR_VALUE_KEYS
    lowered = {key.lower() for key in keys}
    missing = {
        field: spec.aliases
        for field, spec in schema.items()
        if (check_values or spec.identity)
        and not any(alias.lower() in lowered for alias in spec.aliases)
    }
    if not missing:
        return
    unverified_fields = tuple(field for field in missing if not schema[field].verified)
    known = {alias.lower() for spec in schema.values() for alias in spec.aliases}
    unmapped = tuple(key for key in keys if key.lower() not in known)[:_MAX_UNMAPPED_KEYS]
    detail = "; ".join(
        f"{field}<-{list(aliases)}" + ("[미검증]" if field in unverified_fields else "")
        for field, aliases in missing.items()
    )
    message = (
        f"krforest {endpoint} schema drift: no key for declared fields ({detail}) "
        f"in any of {rows} rows; unmapped keys={list(unmapped)}"
    )
    if mode == "warn" or len(unverified_fields) == len(missing):
        _LOGGER.warning(message)
        return
    _LOGGER.error(message)
    raise ForestSchemaDriftError(
        message,
        provider=provider,
        endpoint=endpoint,
        missing_fields=dict(missing),
        unmapped_keys=unmapped,
        unverified_fields=unverified_fields,
    )
