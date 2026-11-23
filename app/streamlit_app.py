"""Block 12 담당자 승인 화면 (Streamlit Prototype 골자).

실행:
    streamlit run app/streamlit_app.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import streamlit as st
from langgraph.types import Command

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, Tier, VoteChoice
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def get_graph():
    if "graph" not in st.session_state:
        st.session_state.memory = LocalJsonMemoryStore()
        st.session_state.graph = build_meeting_graph(
            sec_provider=SampleSecProvider(),
            rule_engine=RuleEngine(),
            llm=MockAgentLLMClient(),
            memory=st.session_state.memory,
        )
        st.session_state.thread_cfg = {"configurable": {"thread_id": "ui-session-1"}}
        st.session_state.state = None
    return st.session_state.graph, st.session_state.thread_cfg


def main() -> None:
    st.set_page_config(page_title="KIC 의결권 직접 행사 지원 Agent", layout="wide")
    st.title("KIC 의결권 직접 행사 지원 Agent (Prototype)")
    st.caption("위험 상향은 Agent가, 하향과 결정은 사람이 — Block 12 담당자 승인 화면")

    graph, cfg = get_graph()

    with st.sidebar:
        st.header("주총 실행")
        user_goal = st.text_input(
            "담당자 목표", value="이번 주 마감 주총(A사)의 반대 후보와 근거"
        )
        if st.button("샘플 주총(A사) 분석 시작", type="primary"):
            st.session_state.state = graph.invoke(
                {"meeting_ref": "sample", "user_goal": user_goal},
                config=cfg,
            )

    state = st.session_state.state
    if not state:
        st.info("좌측 사이드바에서 '샘플 주총(A사) 분석 시작'을 눌러주세요.")
        return

    meeting = state["meeting"]
    st.subheader(f"{meeting.company_name} ({meeting.ticker}) — 주총일 {meeting.meeting_date}")

    # Block 11 Synthesis 배너
    syn = state.get("synthesis")
    if syn and syn.issues:
        for issue in syn.issues:
            st.warning(f"**[Synthesis {issue.issue_id}]** {issue.description}")

    # Tier 1 -> 2 -> 3 순 정렬 표시
    results = sorted(
        state["agenda_results"].values(),
        key=lambda r: (int(r.final_tier), r.agenda.proposal_number),
    )

    for res in results:
        aid = res.agenda.agenda_id
        with st.expander(
            f"[Tier {int(res.final_tier)}] 안건 {res.agenda.proposal_number}: {res.agenda.title} "
            f"— 초안: {res.selected_draft.recommended_vote.value.upper()}",
            expanded=(res.final_tier == Tier.TIER_1),
        ):
            col1, col2 = st.columns([3, 2])
            with col1:
                st.markdown(f"**요약**: {res.selected_draft.summary}")
                st.markdown(f"**반대/대안 논거**: {res.selected_draft.counter_argument}")
                st.markdown("**근거 인용 주장**:")
                for claim in res.selected_draft.claims:
                    st.write(
                        f"- {claim.statement} "
                        f"`근거: {claim.evidence_ids}` `조항: {claim.rule_ids}`"
                    )
                st.markdown("**확보된 원문 조각**:")
                for ev in res.evidences:
                    st.caption(f"[{ev.doc_id} | p.{ev.page} | {ev.section}] {ev.snippet}")

            with col2:
                st.markdown("**담당자 판단 · 추가 조사 지시**")
                follow_up = st.text_input(
                    "추가 조사 지시 (해당 안건만 재계획)", key=f"instr_{aid}"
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
                rationale = st.text_area(
                    "승인 사유 (기재 시 선례 확정)", key=f"rat_{aid}"
                )
                if st.button("이 안건 승인 저장", key=f"approve_{aid}"):
                    st.session_state.state = graph.invoke(
                        Command(
                            resume=[
                                HumanDecision(
                                    agenda_id=aid,
                                    reviewer="스튜어드십 담당자",
                                    action=HumanAction.APPROVE,
                                    final_vote=VoteChoice(vote_choice),
                                    final_tier=Tier(tier_override),
                                    engagement_flag=engagement,
                                    rationale=rationale,
                                ).model_dump()
                            ]
                        ),
                        config=cfg,
                    )
                    st.rerun()

    if state.get("deliverable"):
        st.success("전 안건 승인 완료! Block 13 결재 요약이 생성되었습니다.")
        st.markdown(state["deliverable"].executive_summary_md)


if __name__ == "__main__":
    main()
