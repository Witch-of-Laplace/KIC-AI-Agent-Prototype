"""심사 의견 화면 손질 (#35): 13F 비중 채우기, 내부 용어, 판단 보류 머리, 주총일 배지, 인용 링크."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from display_labels import citation_link, text_fragment
from holding_weight import display_weight
from korean import screen_terms, screen_text
from ui_text import badge_html, draft_headline

from kic_proxy_agent.schemas import VoteChoice

KIC = Path(__file__).resolve().parents[1] / "data" / "kic"


def _holding(cik: str, ticker: str, period: str, bps: float, i: int) -> dict:
    return {
        "cusip": f"00000000{i}",
        "issuer_name": ticker,
        "ticker": ticker,
        "cik": cik,
        "value_usd_thousands": 1.0,
        "weight_bps": bps,
        "report_period": period,
        "source_accession_number": f"ACC-{period}",
        "source_section": f"infoTable[{i}]",
    }


def _kic_dir(tmp_path: Path) -> Path:
    for period, bps in (("2025-06-30", 150.0), ("2025-09-30", 160.0)):
        rows = [_holding("0001318605", "TSLA", period, bps, 1)]
        (tmp_path / f"13f_{period}.json").write_text(json.dumps({"holdings": rows}), "utf-8")
    return tmp_path


def test_saved_weight_is_kept(tmp_path: Path) -> None:
    assert display_weight(14.1, cik="0001318605", kic_dir=_kic_dir(tmp_path)) == (14.1, None)


def test_zero_weight_uses_13f_public_by_meeting_date(tmp_path: Path) -> None:
    d = _kic_dir(tmp_path)
    # 9월 말 13F는 11월 6일까지 공시 기한(45일)이 지나지 않아 6월 말 분기를 쓴다
    assert display_weight(0.0, cik="0001318605", meeting_date="2025-11-06", kic_dir=d) == (
        150.0,
        "2025-06-30",
    )
    assert display_weight(0.0, ticker="tsla", meeting_date=None, kic_dir=d) == (160.0, "2025-09-30")
    # 주총일 전에 공시된 분기가 없으면 가장 최근 분기
    assert display_weight(0.0, cik="0001318605", meeting_date="2025-01-01", kic_dir=d)[1] == (
        "2025-09-30"
    )


def test_unknown_company_stays_unknown(tmp_path: Path) -> None:
    assert display_weight(0.0, ticker="ZZZZ", kic_dir=_kic_dir(tmp_path)) == (0.0, None)


def test_bundled_13f_fills_demo_companies() -> None:
    bps, period = display_weight(0.0, ticker="TSLA", meeting_date="2025-11-06", kic_dir=KIC)
    assert bps > 0 and period == "2025-06-30"


def test_screen_terms() -> None:
    text = "AgendaType.OTHER로 분류되어 pre_tier=T3, final_tier 확인. Synthesis 재검증 (파서 오류)"
    assert screen_terms(text) == (
        "기타 안건으로 분류되어 사전 등급 Tier 3, 최종 등급 확인. 종합 점검 재검증 (자동 추출 오류)"
    )
    assert screen_terms("AgendaType.SAY_ON_PAY 안건") == "경영진 보수 안건"
    assert screen_terms("Block 11 Synthesis 결과") == "종합 점검 결과"
    assert screen_terms("SynthesisX AgendaType") == "SynthesisX AgendaType"


def test_screen_text_agenda_ids() -> None:
    assert screen_text("AG-15와 AG-03 비교") == "안건 15와 안건 3 비교"
    agendas = {"AG-15": SimpleNamespace(proposal_number="4")}
    assert screen_text("AG-15 찬성, AG-15와", agendas) == "안건 4 찬성, 안건 4와"


def _res(deferred: bool) -> SimpleNamespace:
    draft = SimpleNamespace(recommended_vote=VoteChoice.FOR, confidence=0.45)
    return SimpleNamespace(selected_draft=draft, judgment_deferred=deferred)


def test_deferred_headline_is_not_a_verdict() -> None:
    assert draft_headline(_res(True)) == "Agent **판단 보류** (기울기: 찬성, 확신도 0.45)"
    assert draft_headline(_res(False)) == "Agent 초안 **찬성** (확신도 0.45)"


def test_meeting_date_badge() -> None:
    today = date(2026, 12, 18)
    assert "지난 주총" in badge_html("2025-11-06", today)
    assert ">D-3<" in badge_html("2026-12-21", today)
    assert ">D-day<" in badge_html("2026-12-18", today)
    assert badge_html(None, today) == badge_html("미확인", today) == ""


def test_citation_link_uses_section_and_text_fragment() -> None:
    loc = {
        "doc_id": "SEC-THE-FOLLOWING-TABLE-PRESENTS-FEES",
        "section": "The following table presents fees billed by Ernst & Young LLP",
        "page": None,
        "url": "https://www.sec.gov/a.htm",
        "snippet": "Audit\u200b | fees (1) $ 12,300 | Audit-related fees — tax",
    }
    label, url = citation_link(loc)
    assert label == "The following table presents f…"
    assert (
        url
        == "https://www.sec.gov/a.htm#:~:text=Audit%20fees%20%281%29%2012%2C300%20Audit%2Drelated%20fees"
    )
    assert citation_link({**loc, "url": None})[1] is None
    assert citation_link({"doc_id": "D1", "section": "", "page": 3})[0] == "D1 p.3"
    assert text_fragment("| — |") == ""
