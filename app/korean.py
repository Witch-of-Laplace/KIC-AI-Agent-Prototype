"""저장된 영어 초안을 화면에서 한국어로 보여 준다 (#264).

2026-12-16 전에 저장한 실제 LLM 결과는 요약·근거·반론이 영어다. 저장본은 감사 기록이라 고치지 않고,
`data/translations/ko.json`(영어 원문 → 한국어)으로 화면에서만 바꾼다. 이후 분석은 LLM이 한국어로 쓴다
(`llm/prompts.py`, 영어로 답하면 `RealAgentLLMClient`가 다시 쓰게 한다).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

TRANSLATIONS = Path(__file__).resolve().parents[1] / "data" / "translations" / "ko.json"


@lru_cache(maxsize=1)
def _table() -> dict[str, str]:
    try:
        return json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# LLM이 내부 경고 문구를 옮겨 쓴 "권고 없음(None)"의 파이썬 값 표기를 화면에서 뺀다
_NONE_TAG = re.compile(r"(?<=[가-힣])\s*\(None\)")


def korean(text: str) -> str:
    """번역이 있으면 한국어, 없으면 그대로."""
    return _NONE_TAG.sub("", _table().get(text, text))


def english_original(texts: list[str]) -> list[str]:
    """화면에서 한국어로 바꿔 보여 준 문장의 영어 원본 (담당자가 대조할 수 있게)."""
    return [t for t in texts if t in _table()]
