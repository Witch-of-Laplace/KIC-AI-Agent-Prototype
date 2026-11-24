"""eval/benchmark.py 누수 방지 마스킹 회귀 테스트 (빈 티커·1글자 티커·연도)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.benchmark import anonymize_meeting_for_eval
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def test_anonymize_handles_empty_ticker_and_company_without_corrupting_text() -> None:
    meeting = SampleSecProvider().fetch_meeting("acorp")
    empty_meta = meeting.model_copy(update={"ticker": "", "company_name": ""})
    masked = anonymize_meeting_for_eval(empty_meta)
    text = masked.documents[0].text
    assert "[TICKER]" not in text and "[COMPANY_MASKED]" not in text
    assert "CEO Total Compensation" in text
    assert "2025" not in text and "FY20XX" in text


def test_anonymize_single_char_ticker_uses_word_boundary() -> None:
    meeting = SampleSecProvider().fetch_meeting("acorp")
    doc = meeting.documents[0].model_copy(
        update={"text": "CEO Total Compensation for (T) in FY2025 rose 20%."}
    )
    m = meeting.model_copy(update={"ticker": "T", "documents": [doc, *meeting.documents[1:]]})
    masked = anonymize_meeting_for_eval(m)
    text = masked.documents[0].text
    assert "CEO Total Compensation" in text
    assert "([TICKER])" in text
    assert "2025" not in text
