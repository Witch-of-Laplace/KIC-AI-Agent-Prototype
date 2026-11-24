"""Block 12 담당자 승인 화면 (Streamlit Prototype).

기능 (기획서 p.4, p.8):
- Tier 1 심층 -> Tier 2 요약 카드 -> Tier 3 기존 정책(+무작위 표본 검사 배지) 순 정렬
- Planner 가설·탐색 예산, 대행사(가상) 권고 2차 검증 차이, 판단 보류 표시
- 해당 안건만 재조사 지시(Block 6 직행) / 사람 전용 Tier 하향 / 선례 제외·교훈 확정 / 표본 오류 신고
- Block 13 결재 요약 및 대행사 플랫폼 업로드용 투표 지시 CSV 다운로드(제출 금지)

실행:
    streamlit run app/streamlit_app.py
"""

from __future__ import annotations

import csv
import io
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import streamlit as st
from langgraph.types import Command

from kic_proxy_agent.db import make_checkpointer, make_memory_store
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, Tier, VoteChoice
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


@st.cache_resource
def _shared_storage():
    """저장소·체크포인터는 프로세스당 하나만 만든다 (Postgres 연결이 세션마다 쌓이지 않게)."""
    return make_memory_store(), make_checkpointer()


def _new_thread_cfg() -> dict:
    # Postgres 체크포인트는 앱을 다시 켜도 남으므로, 실행마다 고유한 thread_id를 쓴다
    return {"configurable": {"thread_id": f"ui-{uuid.uuid4().hex}"}}


def get_graph():
    if "graph" not in st.session_state:
        memory, checkpointer = _shared_storage()
        st.session_state.memory = memory
        st.session_state.graph = build_meeting_graph(
            sec_provider=SampleSecProvider(),
            rule_engine=RuleEngine(),
            llm=MockAgentLLMClient(),
            memory=memory,
            checkpointer=checkpointer,
        )
        st.session_state.session_seq = 1
        st.session_state.thread_cfg = _new_thread_cfg()
        st.session_state.state = None
    return st.session_state.graph, st.session_state.thread_cfg


def _deliverable_to_csv_bytes(deliverable) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=[
            "meeting_id",
            "company_name",
            "ticker",
            "meeting_date",
            "proposal_number",
            "agenda_title",
            "mock_agency_rec",
            "differs_from_agency",
            "final_vote",
            "engagement_flag",
            "final_tier",
            "reviewer",
            "rationale",
            "evidence_ids",
            "rule_ids",
            "rules_version",
        ],
    )
    writer.writeheader()
    for row in deliverable.voting_instructions:
        dumped = row.model_dump(mode="json")
        dumped["evidence_ids"] = ";".join(row.evidence_ids)
        dumped["rule_ids"] = ";".join(row.rule_ids)
        writer.writerow(dumped)
    return buf.getvalue().encode("utf-8-sig")


def main() -> None:
    st.set_page_config(page_title="KIC 의결권 직접 행사 지원 Agent", layout="wide")
    st.title("KIC 의결권 직접 행사 지원 Agent (Prototype)")
    st.caption("위험 상향은 Agent가, 하향과 결정은 사람이 — Block 12 담당자 승인 화면")

    graph, cfg = get_graph()

    with st.sidebar:
        st.header("주총 분석 실행")
        sample_choice = st.selectbox(
            "대상 주총 샘플",
            options=["acorp", "bcorp"],
            format_func=lambda k: (
                "A사 (AlphaTech Corp)" if k == "acorp" else "B사 (BetaSemi Inc — 후속 기업)"
            ),
        )
        user_goal = st.text_input(
            "담당자 목표", value="이번 주 마감 주총의 반대 후보와 근거를 정리해줘"
        )
        if st.button("주총 분석 시작", type="primary"):
            st.session_state.session_seq += 1
            st.session_state.thread_cfg = _new_thread_cfg()
            cfg = st.session_state.thread_cfg
            st.session_state.state = graph.invoke(
                {"meeting_ref": sample_choice, "user_goal": user_goal},
                config=cfg,
            )

    state = st.session_state.state
    if not state:
        st.info("좌측 사이드바에서 대상 주총을 선택하고 '주총 분석 시작'을 눌러주세요.")
        return

    meeting = state["meeting"]
    st.subheader(
        f"{meeting.company_name} ({meeting.ticker}) — 주총일 {meeting.meeting_date} "
        f"| 13F 근사 비중 {meeting.kic_holding_weight_bps:.1f}bps"
    )

    syn = state.get("synthesis")
    if syn and syn.issues:
        for issue in syn.issues:
            st.warning(f"**[Block 11 Synthesis {issue.issue_id}]** {issue.description}")

    results = sorted(
        state["agenda_results"].values(),
        key=lambda r: (int(r.final_tier), r.agenda.proposal_number),
    )

    for res in results:
        aid = res.agenda.agenda_id
        badges = [f"Tier {int(res.final_tier)}"]
        if res.judgment_deferred:
            badges.append("판단 보류")
        if res.differs_from_agency:
            badges.append("대행사 권고 상이")
        if res.tier3_audit_sampled:
            badges.append("Tier 3 표본 검사")

        with st.expander(
            f"[{' | '.join(badges)}] 안건 {res.agenda.proposal_number}: {res.agenda.title} "
            f"— 초안: {res.selected_draft.recommended_vote.value.upper()}",
            expanded=(res.final_tier == Tier.TIER_1),
        ):
            col1, col2 = st.columns([3, 2])
            with col1:
                budget = res.plan.budget
                st.caption(
                    f"Planner 가설: {res.plan.hypothesis} | "
                    f"예산(탐색 {budget.max_search_turns}턴, 초안 {budget.draft_samples}회, "
                    f"탐색생략={budget.skip_investigation}) | 재탐색 {res.replan_count}회"
                )
                if res.agency_rec_diff:
                    st.info(f"**대행사 권고 2차 검증**: {res.agency_rec_diff}")
                st.markdown(f"**요약**: {res.selected_draft.summary}")
                st.markdown(f"**반대/대안 논거**: {res.selected_draft.counter_argument}")
                if res.selected_draft.cited_precedent_ids:
                    st.markdown(
                        f"**인용 선례**: `{', '.join(res.selected_draft.cited_precedent_ids)}`"
                    )
                st.markdown("**근거 인용 주장**:")
                for claim in res.selected_draft.claims:
                    st.write(
                        f"- {claim.statement} `근거: {claim.evidence_ids}` `조항: {claim.rule_ids}`"
                    )
                st.markdown("**확보된 원문 조각**:")
                for ev in res.evidences:
                    st.caption(f"[{ev.doc_id} | p.{ev.page} | {ev.section}] {ev.snippet}")

            with col2:
                st.markdown("**담당자 판단 · 추가 조사 지시**")
                follow_up = st.text_input(
                    "추가 조사 지시 (해당 안건만 Block 6 재계획)", key=f"instr_{aid}"
                )
                if st.button("해당 안건만 재조사", key=f"reinv_{aid}"):
                    st.session_state.state = graph.invoke(
                        Command(
                            resume=[
                                HumanDecision(
                                    agenda_id=aid,
                                    reviewer="스튜어드십 담당자",
                                    action=HumanAction.REQUEST_REINVESTIGATION,
                                    follow_up_instruction=follow_up or "추가 근거 확인",
                                ).model_dump()
                            ]
                        ),
                        config=cfg,
                    )
                    st.rerun()

                vote_choice = st.selectbox(
                    "최종 결정",
                    options=[v.value for v in VoteChoice],
                    index=[v.value for v in VoteChoice].index(
                        res.selected_draft.recommended_vote.value
                    ),
                    key=f"vote_{aid}",
                )
                tier_override = st.selectbox(
                    "최종 Tier (사람만 하향 가능)",
                    options=[1, 2, 3],
                    index=int(res.final_tier) - 1,
                    key=f"tier_{aid}",
                )
                engagement = st.checkbox(
                    "관여 플래그(찬성 시 관여 대상 등록)",
                    value=res.selected_draft.engagement_flag,
                    key=f"eng_{aid}",
                )
                confirm_lessons = st.checkbox(
                    "발견된 교훈 메모리 확정 (다음 기업 계획 반영)",
                    value=False,
                    key=f"les_{aid}",
                )
                exclude_prec = st.checkbox(
                    "선례에서 제외 (excluded)",
                    value=False,
                    key=f"exc_{aid}",
                )
                sample_err = False
                if res.final_tier == Tier.TIER_3:
                    sample_err = st.checkbox(
                        "Tier 3 표본 오류 발견 (해당 유형 Tier 2 격상)",
                        value=False,
                        key=f"err_{aid}",
                    )
                rationale = st.text_area(
                    "승인 사유 (기재 시 confirmed 선례 확정)", key=f"rat_{aid}"
                )
                if st.button("이 안건 승인 저장", key=f"approve_{aid}"):
                    changed = (
                        VoteChoice(vote_choice) != res.selected_draft.recommended_vote
                        or Tier(tier_override) != res.final_tier
                    )
                    st.session_state.state = graph.invoke(
                        Command(
                            resume=[
                                HumanDecision(
                                    agenda_id=aid,
                                    reviewer="스튜어드십 담당자",
                                    action=(
                                        HumanAction.OVERRIDE if changed else HumanAction.APPROVE
                                    ),
                                    final_vote=VoteChoice(vote_choice),
                                    final_tier=Tier(tier_override),
                                    engagement_flag=engagement,
                                    rationale=rationale,
                                    exclude_from_precedent=exclude_prec,
                                    confirm_lessons=confirm_lessons,
                                    tier3_sample_error_found=sample_err,
                                ).model_dump()
                            ]
                        ),
                        config=cfg,
                    )
                    st.rerun()

    if state.get("deliverable"):
        deliverable = state["deliverable"]
        st.success("전 안건 승인 완료! Block 13 결재 요약 및 투표 지시 파일이 생성되었습니다.")
        st.markdown(deliverable.executive_summary_md)
        st.download_button(
            label="투표 지시 CSV 다운로드 (기존 대행사 플랫폼 업로드용)",
            data=_deliverable_to_csv_bytes(deliverable),
            file_name=f"{deliverable.meeting_id}_voting_instructions.csv",
            mime="text/csv",
        )


if __name__ == "__main__":
    main()
