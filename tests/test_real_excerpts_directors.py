"""실제 DEF 14A 발췌(tests/fixtures/real_excerpts)로 이사 후보·안건 추출 회귀 테스트 (#14, #16).

발췌 파일 상단에 출처(SEC EDGAR CIK·schemaRef)가 있고, 표·문장·숫자는 원문 그대로다.
기대값은 각 원문을 직접 열어 확인한 값이다 (예: LLY "the following four nominees").

15건 전체 측정은 opt-in: 환경변수 KIC_DEF14A_DIR에 원문 폴더(<CIK10>_<TICKER>.htm)를 주면
아래 `test_real_def14a_folder`가 회사별 후보 수·안건 수·주주제안 수를 원문 기준값과 비교한다.
"""

import os
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.agenda_builder import build_agendas
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors
from kic_proxy_agent.schemas import AgendaType

DIR = Path(__file__).parent / "fixtures" / "real_excerpts"


def _run(name: str):
    parsed = parse_def14a((DIR / name).read_text(encoding="utf-8"))
    dirs = extract_directors(parsed)
    return parsed, dirs, build_agendas(parsed, directors=dirs)


def _nominees(built) -> list[str]:
    return [
        a.extracted_facts["director_name"]
        for a in built.agendas
        if a.agenda_type is AgendaType.DIRECTOR_ELECTION and "director_name" in a.extracted_facts
    ]


def _by_name(dirs, name: str):
    rec = dirs.get(name)
    assert rec is not None, name
    return rec


def test_lly_horizontal_nominee_list_and_snapshot_values() -> None:
    """LLY: 'Nominees' 머리 한 칸 아래 가로 이름 목록 + 스냅샷 표(이름 칸 'Independent Director', 'ü' 구분)."""
    _, dirs, built = _run("lly_directors.htm")
    assert _nominees(built) == [
        "Carolyn Bertozzi",
        "William Kaelin, Jr.",
        "Jon Moeller",
        "David Ricks",
    ]
    kaelin = _by_name(dirs, "William Kaelin, Jr.")
    assert kaelin.is_independent is True and kaelin.outside_boards == 1
    assert kaelin.committees == ["Directors and Corporate Governance", "Science and Technology"]
    assert kaelin.committee_chairs == ["Science and Technology"]
    # Ricks 칸은 'President, CEO and Chair' — 독립성 표기가 없으면 추정하지 않는다
    assert _by_name(dirs, "David Ricks").is_independent is None


def test_amd_excludes_director_not_renominated() -> None:
    """AMD: 위원회 표엔 현 이사 9명, 'the following eight nominees' + Olson 재지명 없음 → 8명."""
    _, dirs, built = _run("amd_nominees.htm")
    assert len(dirs.directors) == 9
    noms = _nominees(built)
    assert len(noms) == 8 and "Jon A. Olson" not in noms
    denzel = _by_name(dirs, "Nora M. Denzel")
    assert denzel.committee_chairs == ["Nominating and Corporate Governance"]


def test_panw_classified_board_attendance_and_fees() -> None:
    """PANW: Class II 3명만 후보, 'No director attended fewer than 75% … exception of Ms. Bawa',
    감사 보수 표의 연도 머리행이 설명 문장(“fiscal 2026”) 아래에 있어도 2025 열을 읽는다."""
    _, dirs, built = _run("panw_classified.htm")
    assert _nominees(built) == ["John M. Donovan", "James J. Goetz", "Helle Thorning-Schmidt"]
    assert _by_name(dirs, "Aparna Bawa").attendance_below_75 is True
    assert _by_name(dirs, "John M. Donovan").attendance_below_75 is False
    assert _by_name(dirs, "Aparna Bawa").committees == [
        "Audit",
        "Compensation and People",
        "Corporate Development",
        "Security",
    ]
    aud = next(a for a in built.agendas if a.agenda_type is AgendaType.AUDITOR_RATIFICATION)
    f = aud.extracted_facts
    assert f["audit_fees_usd"] == 7_059_000
    # 비감사 = 16,000 + 1,399,000 + 12,000
    assert f["non_audit_fees_usd"] == 1_427_000
    assert f["non_audit_fee_ratio"] == pytest.approx(1_427_000 / 8_486_000, abs=1e-4)


def test_orcl_split_nominee_table_and_independence_committee() -> None:
    """ORCL: 두 쪽으로 나뉜 후보 표 13명, 이름 칸에 붙은 직함('Tully M. Friedman Professor')은
    위원회 표 이름으로 바로잡고, 위원회 표의 'Independence' 열은 독립성이 아니다."""
    _, dirs, built = _run("orcl_nominees.htm")
    noms = _nominees(built)
    assert len(noms) == 13 and "Michael J. Boskin" in noms
    assert "Leon E. Panetta" not in noms  # 불출마
    berg = _by_name(dirs, "Jeffrey S. Berg")
    assert berg.is_independent is None
    assert berg.committees == ["Independence", "Finance and Audit"]
    assert berg.committee_chairs == ["Independence"]


def test_wfc_shifted_name_column() -> None:
    """WFC: 굵지 않은 상자 표 'Item 1' / 'Election of 12 Director Nominees'가 안건 헤딩,
    머리행 colspan으로 이름이 한 칸 밀린 표 — 이름은 읽고, 밀린 행의 위원회 칸은 읽지 않는다."""
    parsed, dirs, built = _run("wfc_nominees.htm")
    assert [(s.key, s.heading) for s in parsed.sections] == [
        ("PROP-1", "Item 1 — Election of 12 Director Nominees")
    ]
    assert built.agendas[0].management_rec.value == "for"
    assert built.agendas[0].extracted_facts["board_recommendation"]["vote"] == "for"
    noms = _nominees(built)
    assert len(noms) == 12 and noms[0] == "Steven D. Black"
    assert _by_name(dirs, "Steven D. Black").is_independent is True  # 'Lead Independent Director'
    assert _by_name(dirs, "Charles W. Scharf").is_independent is None
    assert all("committees" not in d.sources for d in dirs.directors)


def test_tsla_bare_heading_title_and_class_iii_nominees() -> None:
    """TSLA: 'Proposal One' 헤딩 + 제목 줄, 이사 9명 중 'has nominated …' 문단의 3명만 후보."""
    _, _, built = _run("tsla_bare_heading.htm")
    assert built.agendas[0].extracted_facts["proposal_kind"] == "director_election"
    assert _nominees(built) == ["Ira Ehrenpreis", "Joe Gebbia", "Kathleen Wilson-Thompson"]


def test_tmo_proxy_card_nominees() -> None:
    """TMO: 이름 열 표가 없을 때 원문에 실린 위임장 후보 칸 1a~1k (11명, Mullen 불출마)."""
    _, dirs, built = _run("tmo_proxy_card.htm")
    noms = _nominees(built)
    assert len(noms) == 11 and noms[0] == "Marc N. Casper" and noms[-1] == "Dion J. Weisler"
    assert "James C. Mullen" not in noms
    assert all(d.is_independent is None for d in dirs.directors)  # 위임장엔 독립성 정보 없음


def test_aapl_independence_and_attendance_sentences() -> None:
    """AAPL: 'all Board members, other than Mr. Cook, are independent', 'Each member of the Board …
    attended or participated in 75% or more'."""
    _, dirs, built = _run("aapl_independence.htm")
    assert len(_nominees(built)) == 8
    assert _by_name(dirs, "Tim Cook").is_independent is False
    assert _by_name(dirs, "Sue Wagner").is_independent is True
    assert all(d.attendance_below_75 is False for d in dirs.directors)
    assert _by_name(dirs, "Tim Cook").sources["is_independent"].section == "Board Independence"


def test_msft_group_ceo_title_is_trimmed() -> None:
    """MSFT: 'Catherine MacGregor Group CEO and Director, ENGIE' → 이름 (Group은 직함)."""
    _, dirs, _ = _run("msft_nominees.htm")
    assert len(dirs.directors) == 12
    mac = _by_name(dirs, "Catherine MacGregor")
    assert mac.name == "Catherine MacGregor" and mac.outside_boards == 1


# --- opt-in: 실원문 15건 ------------------------------------------------------------

# 원문을 직접 열어 확인한 값: (후보 수, 안건 수, 주주제안 수)
_EXPECTED = {
    "AMZN": (11, 7, 4),
    "NVDA": (10, 7, 4),
    "TSLA": (3, 14, 8),
    "PANW": (3, 6, 2),
    "ORCL": (13, 3, 0),
    "SNOW": (3, 5, 0),
    "MRVL": (8, 4, 1),
    "AMD": (8, 5, 1),
    "AAPL": (8, 5, 1),
    "LLY": (4, 7, 2),
    "MU": (8, 5, 1),
    "WFC": (12, 10, 6),
    "WELL": (9, 3, 0),
    "MSFT": (12, 10, 6),
    "TMO": (11, 3, 0),
}
_REAL_DIR = os.environ.get("KIC_DEF14A_DIR")


@pytest.mark.skipif(not _REAL_DIR, reason="KIC_DEF14A_DIR 미설정 (실원문 15건 opt-in)")
@pytest.mark.parametrize("ticker", sorted(_EXPECTED))
def test_real_def14a_folder(ticker: str) -> None:
    path = next(Path(_REAL_DIR or ".").glob(f"*_{ticker}.htm"), None)
    if path is None:
        pytest.skip(f"{ticker} 원문 없음")
    parsed = parse_def14a(path.read_bytes())
    built = build_agendas(parsed, directors=extract_directors(parsed))
    n_nom, n_prop, n_shp = _EXPECTED[ticker]
    props = {a.proposal_number.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for a in built.agendas}
    shp = [a for a in built.agendas if a.agenda_type is AgendaType.SHAREHOLDER_PROPOSAL]
    assert len(_nominees(built)) == n_nom
    assert len(props) == n_prop
    assert len(shp) == n_shp
