from pathlib import Path

import httpx
import pytest

from krforest import ForestAuthError, ForestClient, ForestParseError
from krforest.parser import parse_forest_welfare_institution

from .conftest import FakeResponse, FakeSession

SAMPLE = Path(__file__).parent / "fixtures/forest_welfare_institutions/sample.csv"


@pytest.mark.parametrize("encoding", ["cp949", "utf-8-sig"])
async def test_welfare_file_replay(monkeypatch, encoding):
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", "must-not-be-sent")
    data = SAMPLE.read_text(encoding="utf-8").encode(encoding)
    session = FakeSession([FakeResponse(content=data)])
    async with ForestClient(files_only=True, session=session) as client:
        row, neighbor, swapped = await client.travel.forest_welfare_institutions()
        with pytest.raises(ForestAuthError):
            await client.travel.forest_services()
    assert len(session.calls) == 1 and "must-not-be-sent" not in str(session.calls)
    assert "FILE_000000002274873" in session.calls[0]["url"]
    assert row.name == "한국산림복지진흥원" and row.source_id == "1"
    assert "" not in row.raw and row.legal_code == "3017011200"
    assert row.coordinate_conflict and row.latitude is row.longitude is None
    assert row.raw["경도"] == "128.387856" and row.raw["위도"] == "36.356252"
    assert not neighbor.coordinate_conflict and not neighbor.address_conflict
    assert (neighbor.latitude, neighbor.longitude) == (36.857915, 128.471903)
    assert swapped.address_conflict and swapped.source_id == "16"
    assert swapped.jibun_address == swapped.raw["구주소"]
    assert swapped.address == swapped.raw["도로명주소"]
    assert row.address and row.address.endswith("121, 2F")


def test_sparse_welfare_row():
    row = parse_forest_welfare_institution(
        {"연번": "02", "기관": "숲체원", "위도": "-99", "경도": "128", "구주소": "주소"}
    )
    assert row.address == row.jibun_address == "주소"
    assert row.latitude is row.longitude is None
    with pytest.raises(ForestParseError):
        parse_forest_welfare_institution({"기관": "기관명"})


@pytest.mark.parametrize("status", [200, 403])
async def test_welfare_bounded_stream(status, monkeypatch):
    data = SAMPLE.read_bytes()
    monkeypatch.setattr("krforest.client._WELFARE_MAX_BYTES", len(data))

    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            assert status == 200
            yield data
            yield b"x"
            pytest.fail("불필요한 후속 읽기")

        async def aclose(self):
            self.closed = True

    stream = Stream()
    transport = httpx.MockTransport(lambda _: httpx.Response(status, stream=stream))
    async with httpx.AsyncClient(transport=transport) as session:
        async with ForestClient(files_only=True, session=session) as client:
            with pytest.raises(ForestParseError if status == 200 else ForestAuthError) as exc:
                await client.travel.forest_welfare_institutions()
            if status == 200:
                assert "크기 초과" in str(exc.value)
    assert stream.closed
