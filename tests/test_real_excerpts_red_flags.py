"""실제 DEF 14A CD&A 문장으로 보수 레드 플래그 정밀도 회귀 테스트 (#11, #13).

fixtures/real_excerpts/cda_red_flag_sentences.htm 의 각 <p>는 원문 한 문장을 글자 그대로 옮긴 것이고
(출처 URL·accession은 파일 머리), data-expect는 원문을 직접 읽고 내린 판정이다.
- none: 정책 일반론·폐지·주주 의견 인용·비교군 분포 설명 → 그 플래그가 뜨면 오탐
- flag: 회사가 실제로 그 관행을 가진 문장 → 반드시 탐지

15건 전체 측정은 opt-in: KIC_DEF14A_DIR(<CIK10>_<TICKER>.htm 폴더)를 주면 회사별 플래그 집합을
원문 점검으로 확정한 값과 비교한다.
"""

from __future__ import annotations

import html
import os
import re
from pathlib import Path

import pytest

from kic_proxy_agent.engine.red_flags import detect_red_flags, detected_flag_ids

FIXTURE = Path(__file__).parent / "fixtures" / "real_excerpts" / "cda_red_flag_sentences.htm"
_P = re.compile(
    r'<p data-ticker="(\w+)" data-flag="(RF-COMP-0\d)" data-expect="(flag|none)">(.*?)</p>'
)
CASES = [
    (tk, flag, exp, html.unescape(text))
    for tk, flag, exp, text in _P.findall(FIXTURE.read_text(encoding="utf-8"))
]


def test_fixture_has_both_true_and_false_cases() -> None:
    assert len(CASES) >= 20
    assert {exp for *_, exp, _ in CASES} == {"flag", "none"}


@pytest.mark.parametrize(
    ("ticker", "flag_id", "sentence"),
    [(tk, f, s) for tk, f, e, s in CASES if e == "none"],
)
def test_real_false_positive_sentence_not_flagged(ticker: str, flag_id: str, sentence: str) -> None:
    """원문 오탐 문장(정책·폐지·인용·분포 설명): 해당 플래그 미탐지."""
    assert flag_id not in detected_flag_ids(detect_red_flags(sentence)), ticker


@pytest.mark.parametrize(
    ("ticker", "flag_id", "sentence"),
    [(tk, f, s) for tk, f, e, s in CASES if e == "flag"],
)
def test_real_true_sentence_flagged_with_whole_sentence(
    ticker: str, flag_id: str, sentence: str
) -> None:
    """원문 진짜 문장: 탐지되고, 근거는 경칭(Mr.)에서 잘리지 않은 문장 전체다."""
    hits = [h for h in detect_red_flags(sentence, doc_id="X") if h.flag_id == flag_id]
    assert len(hits) == 1, ticker
    assert hits[0].evidence == sentence[:200]


# 원문 15건을 직접 읽어 확정한 회사별 플래그 (#11 점검; ORCL 재량 보너스는 '불확실'이라 보수적으로 유지)
EXPECTED = {
    "AAPL": ["RF-COMP-05"],
    "AMD": ["RF-COMP-03", "RF-COMP-06"],
    "AMZN": [],
    "LLY": [],
    "MRVL": ["RF-COMP-03", "RF-COMP-06"],
    "MSFT": [],
    "MU": ["RF-COMP-06"],
    "NVDA": ["RF-COMP-06"],
    "ORCL": ["RF-COMP-03"],
    "PANW": ["RF-COMP-03", "RF-COMP-06"],
    "SNOW": ["RF-COMP-05"],
    "TMO": ["RF-COMP-03", "RF-COMP-05", "RF-COMP-06"],
    "TSLA": [],
    "WELL": ["RF-COMP-03", "RF-COMP-06"],
    "WFC": ["RF-COMP-03"],
}


@pytest.mark.skipif(not os.environ.get("KIC_DEF14A_DIR"), reason="opt-in: KIC_DEF14A_DIR")
def test_real_def14a_folder_red_flags() -> None:
    """CD&A 전체 + SCT 각주(enrich_say_on_pay와 같은 범위)의 회사별 플래그 집합."""
    from kic_proxy_agent.ingest.comp_extract import extract_sct
    from kic_proxy_agent.ingest.def14a_parser import parse_def14a

    got = {}
    for f in sorted(Path(os.environ["KIC_DEF14A_DIR"]).glob("*_*.htm")):
        parsed = parse_def14a(f.read_text(encoding="utf-8", errors="replace"))
        ex = extract_sct(parsed)
        texts = [s.text for s in parsed.section_span("CDA")]
        texts += [fn.text for fn in parsed.footnotes if fn.owner_doc_id == ex.table_doc_id]
        got[f.stem.split("_")[-1]] = detected_flag_ids(
            [h for t in texts for h in detect_red_flags(t)]
        )
    assert got and got == {k: EXPECTED.get(k) for k in got}
