"""핵심 판단·근거·반론·연계 점검은 한국어로만 보인다 (#264)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from demo_cache import BUNDLED_CACHE_DIR, list_caches, load_cache
from korean import korean

from kic_proxy_agent import schemas as s
from kic_proxy_agent.llm import ModelRole, RawLLMResponse, RealAgentLLMClient
from kic_proxy_agent.llm.claude_cli import ClaudeCLIError, ClaudeCLIQuotaError
from kic_proxy_agent.llm.client import check_numeric_consistency
from kic_proxy_agent.llm.gemini import GeminiError, GeminiQuotaError
from kic_proxy_agent.llm.korean_text import is_korean, numbers_kept
from kic_proxy_agent.llm.runtime import LLMStoppedError


def _shown_texts(path: Path) -> list[str]:
    state, _ = load_cache(path)
    texts = [i.description for i in state["synthesis"].issues]
    for res in state["agenda_results"].values():
        d = res.selected_draft
        texts += [d.summary, d.counter_argument, *(c.statement for c in d.claims)]
    return texts


@pytest.mark.parametrize("path", list_caches(BUNDLED_CACHE_DIR), ids=lambda p: p.name)
def test_every_bundled_sentence_is_shown_in_korean(path: Path) -> None:
    """회사를 번들에 더하면서 영어 문장의 번역을 빠뜨리면 여기서 걸린다."""
    for text in _shown_texts(path):
        shown = korean(text)
        assert is_korean(shown), f"번역 없음: {text[:80]}"
        assert numbers_kept(text, shown), f"수치가 다름: {text[:80]}"


def _client(answers: dict[str, object], calls: list[str]) -> RealAgentLLMClient:
    def claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        op = "korean" if "KoreanTexts" in system else "other"
        calls.append(op)
        return RawLLMResponse(json.dumps(answers[op], ensure_ascii=False), model, 10, 10)

    return RealAgentLLMClient(callers={ModelRole.CLAUDE: claude}, use_cache=False)


def _english_draft() -> s.VoteDraft:
    return s.VoteDraft(
        agenda_id="AG-01",
        recommended_vote=s.VoteChoice.FOR,
        confidence=0.9,
        summary="CEO pay rose 2.93% and TSR beat peers.",
        claims=[
            s.Claim(statement="이미 한국어인 근거입니다.", evidence_ids=["D1"], rule_ids=["R1"])
        ],
        counter_argument="Pay of $31M is large.",
    )


def test_english_answer_is_rewritten_once_without_touching_the_vote() -> None:
    calls: list[str] = []
    ko = ["CEO 보수는 2.93% 늘었고 TSR은 비교군보다 높습니다.", "보수 $31M은 큰 금액입니다."]
    draft = _english_draft()
    out = _client({"korean": {"texts": ko}}, calls)._draft_in_korean(draft, {})
    assert [out.summary, out.counter_argument] == ko
    assert out.claims == draft.claims and out.recommended_vote == draft.recommended_vote
    assert calls == ["korean"]


def test_korean_answer_costs_no_extra_call() -> None:
    calls: list[str] = []
    draft = _english_draft().model_copy(
        update={"summary": "보수가 늘었습니다.", "counter_argument": "금액이 큽니다."}
    )
    assert _client({}, calls)._draft_in_korean(draft, {}) is draft
    assert calls == []


@pytest.mark.parametrize(
    "texts",
    [
        ["CEO 보수는 29.3% 늘었습니다.", "보수 $13M은 큰 금액입니다."],  # 수치가 바뀜
        ["하나만 돌려준 경우입니다."],  # 개수가 다름
    ],
)
def test_bad_translation_is_not_used(texts: list[str]) -> None:
    draft = _english_draft()
    assert _client({"korean": {"texts": texts}}, [])._draft_in_korean(draft, {}) == draft


@pytest.mark.parametrize(
    ("source", "translated", "ok"),
    [
        ("pay fell -22.06% YoY", "보수가 22.06% YoY 증가했습니다", False),
        ("pay fell -22.06% YoY", "보수가 22.06% 줄었습니다", True),
        ("spending of $150 billion", "$150 million 지출", False),
        ("66 of 100 holders", "주주 100곳 중 56곳", False),
        ("3 boards", "이사 5곳", False),
        ("sits on one board since March", "3월부터 이사 1곳을 맡습니다", True),
        ("at least 75 percent", "75% 이상", True),
        ("attendance_below_75 is false", "출석률 75% 미만이 아닙니다", True),
        ("an L3-DIR-02 limit of 4", "겸직 한도 4곳", True),
    ],
)
def test_numbers_kept(source: str, translated: str, ok: bool) -> None:
    assert numbers_kept(source, translated) is ok


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("The structure is clean and no red flags were found. 찬성하되 대화가 필요합니다.", False),
        ("MaryAnn Wright는 Group 1 Automotive, Brunswick, Solid Power 이사입니다.", True),
        ("non-GAAP 지표를 씁니다.", True),
        ("Support the election.", False),
    ],
)
def test_is_korean(text: str, ok: bool) -> None:
    assert is_korean(text) is ok


@pytest.mark.parametrize(
    ("statement", "expected", "caught"),
    [
        ("CEO 총보수는 전년 대비 45.0% 증가했습니다.", 29.62, True),
        ("CEO 총보수는 전년보다 29.62% 늘었습니다.", 29.62, False),
        ("CEO 총보수는 22.06% YoY 감소했습니다.", -22.06, False),
        ("CEO 총보수는 전년 대비 22.06% 감소했습니다.", -22.06, False),
        ("CEO 총보수는 전년 대비 22.06% 증가했습니다.", -22.06, True),
        ("순이익은 전년 대비 35% 증가했습니다.", 29.62, False),  # 보수 얘기가 아님
    ],
)
def test_pay_change_guard_reads_korean(statement: str, expected: float, caught: bool) -> None:
    """한국어로 써도 틀린 보수 증감률은 잡고, 맞는 감소율을 오류로 보지 않는다."""
    agenda = s.AgendaItem.model_construct(
        agenda_id="AG-01", agenda_type=s.AgendaType.SAY_ON_PAY, extracted_facts={}
    )
    draft = _english_draft().model_copy(
        update={
            "claims": [s.Claim(statement=statement, evidence_ids=["D1"], rule_ids=["R1"])],
        }
    )
    result = check_numeric_consistency(agenda, {"ceo_pay_yoy_pct": expected}, draft=draft)
    assert (result is not None) is caught


def _failing(exc: Exception) -> RealAgentLLMClient:
    def claude(*_: object) -> RawLLMResponse:
        raise exc

    return RealAgentLLMClient(
        callers={ModelRole.CLAUDE: claude}, use_cache=False, max_retries=1, retry_delay_sec=0
    )


def test_timeout_keeps_the_draft_but_quota_stops_the_run() -> None:
    draft = _english_draft()
    assert _failing(ClaudeCLIError("시간 초과"))._draft_in_korean(draft, {}) == draft
    with pytest.raises(ClaudeCLIQuotaError):
        _failing(ClaudeCLIQuotaError("한도"))._draft_in_korean(draft, {})


def test_stopped_answer_keeps_the_draft_but_auth_error_stops_the_run() -> None:
    """잘림·차단은 원문을 두고 계속하고, 인증·한도 오류만 올린다 (#277)."""
    draft = _english_draft()
    for exc in (GeminiError("finishReason=MAX_TOKENS", retryable=False), LLMStoppedError("잘림")):
        assert _failing(exc)._draft_in_korean(draft, {}) == draft
    for exc in (GeminiError("인증", status_code=403), GeminiQuotaError("한도")):
        with pytest.raises(GeminiError):
            _failing(exc)._draft_in_korean(draft, {})


def test_rejected_translation_is_asked_again_even_with_cache(tmp_path: Path) -> None:
    """수치가 틀린 첫 답이 캐시에 남아도 두 번째 물음으로 한국어가 된다."""
    replies = [["보수가 29.3% 늘었습니다."], ["보수가 2.93% 늘었습니다."]]

    def claude(model: str, *_: object) -> RawLLMResponse:
        return RawLLMResponse(json.dumps({"texts": replies.pop(0)}), model, 1, 1)

    client = RealAgentLLMClient(callers={ModelRole.CLAUDE: claude}, cache_dir=tmp_path)
    source = ["CEO pay rose 2.93%."]
    assert client._in_korean(source, {}) == ["보수가 2.93% 늘었습니다."]
    assert client._in_korean(source, {}) == ["보수가 2.93% 늘었습니다."]  # 이제 캐시만 쓴다


def test_cross_agenda_issues_are_rewritten() -> None:
    answers = {
        "other": {
            "meeting_id": "M",
            "has_contradiction": False,
            "issues": [
                {
                    "issue_id": "I1",
                    "related_agenda_ids": [],
                    "description": "The two votes conflict.",
                    "suggested_action": "recheck",
                }
            ],
            "recheck_agenda_ids": [],
        },
        "korean": {"texts": ["두 표결이 서로 어긋납니다."]},
    }
    meeting = load_cache(BUNDLED_CACHE_DIR / "real_MU.json.gz")[0]["meeting"]
    report = _client(answers, []).check_meeting_synthesis(meeting, {})
    assert report.issues[0].description == "두 표결이 서로 어긋납니다."


def test_rule_codes_become_plain_words():
    """초안 문장의 규칙 ID는 화면에서만 쉬운 말이 되고, 수치와 영어 원문은 그대로다."""
    from ui_text import hide_rule_codes

    cases = {
        "겸직 1건(L3-DIR-02 기준 이내)": "겸직 1건(겸직 기준 이내)",
        "단순과반 원칙(L1-GOV-01·L1-GOV-02)에 정합": "단순과반 원칙에 정합",
        "'—'(미지급/GATE-001 사유)이고 +1,348%": "'—'(미지급/자료 품질 확인 실패 사유)이고 +1,348%",
        "약 79%(RISK-003 주의 구간)": "약 79%(전년 보수안 찬성률 70~80% 주의 구간)",
        "원칙 L1-GOV-01(시차임기제 폐지 찬성)에": "원칙(시차임기제 폐지 찬성)에",
        "원칙(L1-GOV-01: 시차임기제 폐지 찬성)에": "원칙(시차임기제 폐지 찬성)에",
        "현행 KIC 규칙(L1-GOV-01)이": "현행 KIC 규칙(시차임기제 폐지 찬성 기준)이",
        "400% 상한(RF-COMP-06)": "400% 상한(Non-GAAP 지표 위험 신호)",
        "above the 20% L2-COMP-01 threshold": "above the 20% L2-COMP-01 threshold",
    }
    for text, expected in cases.items():
        assert hide_rule_codes(text) == expected


def test_every_rule_id_has_words_and_none_left_on_screen():
    """rules.yaml의 모든 ID에 쉬운 말이 있고, 저장된 9곳의 한국어 문장에 규칙 ID가 남지 않는다."""
    import gzip
    import json
    import re

    import yaml
    from ui_text import RULE_WORDS, hide_rule_codes

    root = Path(__file__).resolve().parents[1]
    rules = yaml.safe_load((root / "config/rules.yaml").read_text(encoding="utf-8"))
    ids = {r["rule_id"] for r in rules["rules"]}
    ids |= {f["flag_id"] for f in rules["compensation_red_flags"]}
    assert ids <= set(RULE_WORDS)

    def texts(obj, key=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                yield from texts(v, k)
        elif isinstance(obj, list):
            for v in obj:
                yield from texts(v, key)
        elif isinstance(obj, str) and key in {"summary", "statement", "counter_argument"}:
            yield obj

    code = re.compile(r"(?:GATE|RISK|RF|L[123])-[A-Z0-9-]*\d")
    files = sorted((root / "data/demo_cache").glob("real_*.json.gz"))
    assert files
    for path in files:
        for text in texts(json.loads(gzip.decompress(path.read_bytes()))):
            shown = hide_rule_codes(korean(text))
            if re.search("[가-힣]", shown):
                assert not code.search(shown), (path.name, shown[:80])
