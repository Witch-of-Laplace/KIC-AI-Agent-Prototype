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


_TYPE_KO = {
    "SAY_ON_PAY": "경영진 보수",
    "DIRECTOR_ELECTION": "이사 선임",
    "AUDITOR_RATIFICATION": "감사인 선임",
    "SHAREHOLDER_PROPOSAL": "주주제안",
    "CHARTER_AMENDMENT": "정관 변경",
    "OTHER": "기타 안건",
}


def _batchim(word: str) -> bool:
    last = word[-1:]
    return "가" <= last <= "힣" and (ord(last) - 0xAC00) % 28 != 0


def _agenda_type(m: re.Match[str]) -> str:
    name = _TYPE_KO.get(m.group(1), m.group(1))
    tail = m.group(2) or ""  # 'AgendaType.OTHER로' → '기타 안건으로'
    return name + ("으로" if tail and _batchim(name) else tail)


# 영문 낱말 경계. \b는 한글도 낱말 글자로 봐 "OTHER로"·"AG-15와"를 놓친다
_L, _R = r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"

# LLM이 저장 글에 옮겨 쓴 내부 이름 (#35). 화면에서만 바꾸고 저장본은 그대로 둔다
_TERMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(_L + r"(pre|final)_tier\s*=\s*T(?:ier)?\s*([123])" + _R), r"\1_tier Tier \2"),
    (re.compile(_L + "pre_tier" + _R), "사전 등급"),
    (re.compile(_L + "final_tier" + _R), "최종 등급"),
    (re.compile(_L + r"(?:Block\s*11\s*)?Synthesis" + _R), "종합 점검"),
    (re.compile(r"파서"), "자동 추출"),
)


def screen_terms(text: str) -> str:
    """AgendaType.OTHER·pre_tier=T3·final_tier·Synthesis·파서 → 담당자 말."""
    out = re.sub(_L + r"AgendaType\.([A-Z_]+)" + _R + "(로)?", _agenda_type, str(text))
    for pattern, repl in _TERMS:
        out = pattern.sub(repl, out)
    return out


def screen_text(text: str, agendas: dict | None = None) -> str:
    """screen_terms + 안건 ID. agendas(안건 ID → AgendaItem)가 있으면 안건 번호, 없으면 'AG-15' → '안건 15'."""
    out = screen_terms(text)
    if agendas:
        from ui_text import plain_text

        return plain_text(out, agendas)
    return re.sub(r"(?<![A-Za-z0-9_-])AG-0*(\d+)(?![A-Za-z0-9_-])", r"안건 \1", out)


# "반대(AGAINST)"처럼 한국어 표결 뒤에 붙은 영어 중복을 뺀다. 권고가 없다는 영어 표기는 한국어로
_VOTE_EN = re.compile(r"(찬성|반대|기권)\s*\((?:FOR|AGAINST|ABSTAIN)\)")
_NO_REC = re.compile(r"\s*\(no recommendation\)", re.IGNORECASE)


def korean(text: str) -> str:
    """번역이 있으면 한국어, 없으면 그대로. 내부 이름은 담당자 말로."""
    out = _VOTE_EN.sub(r"\1", screen_terms(_NONE_TAG.sub("", _table().get(text, text))))
    if not re.search("[가-힣]", out):  # 영어 원문은 그대로 둔다
        return out
    return _NO_REC.sub(lambda m: "" if "권고 없음" in out else " (이사회 권고 없음)", out)


def english_original(texts: list[str]) -> list[str]:
    """화면에서 한국어로 바꿔 보여 준 문장의 영어 원본 (담당자가 대조할 수 있게)."""
    return [t for t in texts if t in _table()]
