"""Agent가 한 일 (#35): 사전 등급 → 계획 → 조사 → 감사 → 재계획 → 최종 등급.

저장된 분석 상태에 있는 값만 보여 준다. 값이 없는 단계는 빼고, 내부 이름은 한국어로 바꾼다.
번역이 없는 AI 영어 문장은 지어 옮기지 않고 'AI가 쓴 영어 원문'으로 따로 보인다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from korean import korean
from ui_text import RULE_WORDS, hide_rule_codes, plain_text

from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AgendaItem,
    AuditFailureType,
    RepairAction,
)

FAILURE_KO = {
    AuditFailureType.MISSING_EVIDENCE: "근거 누락",
    AuditFailureType.INVALID_CITATION: "잘못된 인용",
    AuditFailureType.NUMERIC_ERROR: "수치 오류",
    AuditFailureType.CONTRADICTION: "주장끼리 모순",
    AuditFailureType.RULE_CONFLICT: "규칙 충돌",
    AuditFailureType.LOW_CONFIDENCE: "확신도 낮음",
}
REPAIR_KO = {
    RepairAction.REPLAN_SEARCH: "조사 계획을 다시 세워 재검색",
    RepairAction.RECALCULATE: "수치를 코드로 다시 계산",
    RepairAction.REDRAFT: "초안 다시 작성",
    RepairAction.ESCALATE_TIER1: "Tier 1로 올려 담당자 확인",
}
_HANGUL = re.compile("[가-힣]")


@dataclass
class Step:
    title: str
    lines: list[str] = field(default_factory=list)
    originals: list[str] = field(default_factory=list)  # 번역이 없는 AI 영어 원문


def _shown(text: str | None, agendas: dict[str, AgendaItem], step: Step) -> str | None:
    """한국어면 쉬운 말로 바꿔 돌려주고, 영어뿐이면 원문 칸에 넣고 None."""
    out = korean(text or "").strip()
    if not out:
        return None
    if not _HANGUL.search(out):
        step.originals.append(out)
        return None
    return hide_rule_codes(plain_text(out, agendas))


def _move(pre: int, final: int) -> str:
    if final < pre:
        return f"사전 Tier {pre}에서 올림"
    if final > pre:
        return f"사전 Tier {pre}에서 내림"
    return "사전 등급 유지"


def agenda_steps(res: AgendaAnalysisResult, agendas: dict[str, AgendaItem]) -> list[Step]:
    """안건 하나의 작업 단계. 저장된 값이 없는 단계는 넣지 않는다."""
    steps: list[Step] = []
    pre, plan, audit = res.pre_tier, res.plan, res.audit

    s = Step(f"사전 등급 Tier {int(pre.pre_tier)}")
    s.lines += [hide_rule_codes(plain_text(r, agendas)) for r in pre.reasons if r.strip()]
    rules = [RULE_WORDS[r] for r in pre.triggered_rule_ids if r in RULE_WORDS]
    if rules:
        s.lines.append("걸린 기준: " + ", ".join(rules))
    steps.append(s)

    s = Step("조사 계획")
    if plan.budget.skip_investigation:
        s.lines.append("위험 신호가 없어 추가 검색 없이 기본 추출 자료로 판단하기로 했습니다.")
    else:
        if hyp := _shown(plan.hypothesis, agendas, s):
            s.lines.append(f"가설: {hyp}")
        elif plan.hypothesis.strip():
            s.lines.append("가설: 아래 'AI가 쓴 영어 원문'에 있습니다.")
        need = [t for t in (_shown(e, agendas, s) for e in plan.required_evidence) if t]
        if plan.required_evidence:
            listed = f": {'; '.join(need)}" if len(need) == len(plan.required_evidence) else ""
            s.lines.append(f"찾을 근거 {len(plan.required_evidence)}가지{listed}")
        if plan.planned_queries:
            s.lines.append(f"검색어 {len(plan.planned_queries)}개")
            s.originals += plan.planned_queries
        if plan.applied_lesson_ids:
            s.lines.append(f"과거 교훈 {len(plan.applied_lesson_ids)}건 반영")
    if s.lines or s.originals:
        steps.append(s)

    s = Step("조사")
    if res.evidences:
        s.lines.append(f"원문 근거 {len(res.evidences)}건 확보")
    if not plan.budget.skip_investigation and plan.planned_queries:
        s.lines.append(f"검색 {len(plan.planned_queries)}회 (마지막 계획 기준)")
    if len(res.draft_samples) > 1:
        split = "찬반이 갈림" if res.had_sample_disagreement else "찬반 일치"
        s.lines.append(f"초안 {len(res.draft_samples)}개를 따로 써서 비교: {split}")
    if s.lines:
        steps.append(s)

    if audit.passed:
        s = Step("감사 통과", [f"확신도 {audit.confidence:.2f}"])
    else:
        s = Step(f"감사 실패: {FAILURE_KO.get(audit.failure_type, '사유 미기록')}")
        s.lines.append(f"확신도 {audit.confidence:.2f}")
        if action := REPAIR_KO.get(audit.repair_action):
            s.lines.append(f"조치: {action}")
        if audit.missing_queries:
            s.lines.append(f"빠진 근거 {len(audit.missing_queries)}건")
        if audit.invalid_ids:
            s.lines.append(f"잘못된 인용 {len(audit.invalid_ids)}건")
    steps.append(s)

    if res.replan_count:
        s = Step(f"재계획 {res.replan_count}회")
        if why := _shown(plan.replan_reason, agendas, s):
            s.lines.append(f"이유: {why}")
        elif s.originals:
            s.lines.append("이유: 아래 'AI가 쓴 영어 원문'에 있습니다.")
        steps.append(s)

    final = int(res.final_tier)
    s = Step(f"최종 등급 Tier {final} ({_move(int(pre.pre_tier), final)})")
    s.lines += [hide_rule_codes(plain_text(r, agendas)) for r in res.tier_escalation_reasons]
    if res.judgment_deferred:
        s.lines.append("판단 보류: 담당자가 원문을 직접 확인해야 합니다.")
    steps.append(s)
    return steps


def meeting_summary(state: dict[str, Any], record: Any = None) -> str:
    """주총 머리 한 줄. 상태·실행 기록에 있는 값만 (없는 항목은 뺀다)."""
    results = list((state.get("agenda_results") or {}).values())
    if not results:
        return ""
    parts = [f"안건 {len(results)}개"]
    searches = sum(
        len(r.plan.planned_queries) for r in results if not r.plan.budget.skip_investigation
    )
    if searches:
        parts.append(f"검색 {searches}회")
    failed = sum(not r.audit.passed for r in results)
    replans = sum(r.replan_count for r in results)
    parts.append(f"감사 실패 {failed}건 → 재계획 {replans}회")
    if (syn := state.get("synthesis")) is not None:
        parts.append(f"주총 전체 점검 지적 {len(syn.issues)}건")
    if (calls := getattr(record, "llm_calls", None)) is not None:
        parts.append(f"LLM 호출 {calls}회")
    tokens = [getattr(record, k, None) for k in ("input_tokens", "output_tokens")]
    if all(t is not None for t in tokens):
        parts.append(f"토큰 {sum(tokens):,}개")
    if (cost := getattr(record, "cost_usd", None)) is not None:
        parts.append(f"비용 ${cost:.2f}")
    return "Agent 작업: " + " · ".join(parts)


def _md(text: str) -> str:
    return str(text).replace("$", "\\$")


def render_agent_trace(res: AgendaAnalysisResult, agendas: dict[str, AgendaItem]) -> None:
    """안건 카드 안의 접힌 칸 'Agent가 한 일'."""
    import streamlit as st

    with st.expander("Agent가 한 일", icon=":material/route:"):
        steps = agenda_steps(res, agendas)
        for n, step in enumerate(steps, start=1):
            st.markdown(f"**{n}. {_md(step.title)}**")
            for line in step.lines:
                st.caption(_md(line))
        originals = [(st_.title, t) for st_ in steps for t in st_.originals]
        if originals:  # 번역 없는 계획·검색어는 지어 옮기지 않고 접어 둔다
            with st.expander("AI가 쓴 영어 원문 (가설·검색어·재계획 이유)"):
                for title, text in originals:
                    st.caption(f"{_md(title)}: {_md(text)}")


def render_meeting_summary(state: dict[str, Any], record: Any = None) -> None:
    import streamlit as st

    if line := meeting_summary(state, record):
        st.caption(_md(line))
