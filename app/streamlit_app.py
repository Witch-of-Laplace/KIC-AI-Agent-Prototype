"""Block 12 담당자 승인 화면 (Streamlit Prototype).

기능 (기획서 p.4, p.8):
- Tier 1 심층 -> Tier 2 요약 카드 -> Tier 3 기존 정책(+무작위 표본 검사 배지) 순 정렬
- Planner 가설·탐색 예산, 대행사(가상) 권고 2차 검증 차이, 판단 보류 표시
- 해당 안건만 재조사 지시(Block 6 직행) / 사람 전용 Tier 하향 / 선례 제외·교훈 확정 / 표본 오류 신고
- Block 13 결재 요약 및 대행사 플랫폼 업로드용 투표 지시 CSV 다운로드(제출 금지)
- 데모 캐시 모드(#34): 미리 저장한 결과를 LLM·SEC·DB 없이 읽기 전용으로 시연 (app/demo_cache.py)

실행:
    streamlit run app/streamlit_app.py
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "app"))

import streamlit as st
from demo_cache import (
    DemoCacheError,
    cache_dir,
    cache_label,
    list_caches,
    load_cache,
    save_cache,
)
from langgraph.types import Command

from kic_proxy_agent.db import make_checkpointer, make_memory_store
from kic_proxy_agent.engine.approval import (
    ApprovalError,
    evidence_locations,
    format_holding_weight,
    format_location_md,
    is_finished,
    render_vote_instruction_csv,
    validate_approval,
)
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


def _md(text: str) -> str:
    """원문·초안 글을 Markdown에 넣을 때 $를 이스케이프한다 (SCT 표의 $가 LaTeX 수식으로 바뀌지 않게)."""
    return str(text).replace("$", "\\$")


def _render_card(meeting, res) -> None:
    """Tier 2/3 요약 카드 (30초 검토): 요약·논거 한 줄·인용 원문 위치."""
    with st.container(border=True):
        st.markdown(f"**요약**: {_md(res.selected_draft.summary)}")
        st.caption(f"반대/대안 논거: {_md(res.selected_draft.counter_argument)}")
        locs = [loc for loc in evidence_locations(meeting, res) if loc["cited"]]
        if locs:
            st.markdown("원문 위치: " + " / ".join(format_location_md(loc) for loc in locs))


def _widget_ns(cfg, state) -> str:
    """위젯 키 이름공간: 주총 ID + 실행 thread(캐시 모드는 'cache').

    안건 ID(AG-01 등)는 회사마다 겹쳐서, 키를 안건 ID만으로 두면 앞서 본 주총의 최종 Tier·결정 값이
    다음 주총 같은 ID 안건의 기본값을 덮는다.
    """
    thread = (cfg or {}).get("configurable", {}).get("thread_id", "cache")
    return f"{state['meeting'].meeting_id}:{thread}"


def _render_questions(graph, cfg, state, readonly: bool = False) -> None:
    """Block 6·7 담당자 질문: 답변을 받아 해당 안건만 Block 6 재계획으로 재개."""
    st.warning("공개 자료만으로 판단할 수 없는 안건이 있어 담당자 답변이 필요합니다.")
    answers = {}
    for aid, question in state["pending_human_questions"].items():
        answers[aid] = st.text_area(
            f"[{aid}] 담당자 질문: {question}", key=f"qa_{aid}@{_widget_ns(cfg, state)}"
        )
    if st.button("답변 제출", disabled=readonly or not all(a.strip() for a in answers.values())):
        resume = {aid: ans.strip() for aid, ans in answers.items()}
        st.session_state.state = graph.invoke(Command(resume=resume), config=cfg)
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="KIC 의결권 직접 행사 지원 Agent", layout="wide")
    st.title("KIC 의결권 직접 행사 지원 Agent (Prototype)")
    st.caption("위험 상향은 Agent가, 하향과 결정은 사람이 — Block 12 담당자 승인 화면")

    with st.sidebar:
        mode = st.radio(
            "실행 모드",
            options=["live", "cache"],
            format_func=lambda m: (
                "실행 (Mock 그래프)" if m == "live" else "데모 캐시 (읽기 전용·LLM 없음)"
            ),
            horizontal=True,
        )
    if mode == "cache":
        state = _load_cached_state()
        graph, cfg, readonly = None, None, True
    else:
        graph, _ = get_graph()
        state, readonly = _run_live_sidebar(graph), False
        cfg = st.session_state.thread_cfg  # '분석 시작'이 새 thread를 만들 수 있어 다시 읽는다
    _render_state(graph, cfg, state, readonly)


def _load_cached_state():
    """데모 캐시 모드: 캐시 폴더(기본 data/cache/demo/)의 JSON 하나를 골라 상태를 복원한다."""
    with st.sidebar:
        st.header("데모 캐시")
        caches = list_caches()
        if not caches:
            st.info(
                "캐시가 없습니다. `uv run python app/demo_cache.py`로 Mock 샘플을 저장하거나 "
                "KIC_DEMO_CACHE_DIR를 확인하세요."
            )
            return None
        path = st.selectbox("캐시 파일", options=caches, format_func=cache_label)
        st.caption(f"읽는 폴더: {path.parent.name}/")
    try:
        state, meta = load_cache(path)
    except (DemoCacheError, OSError, ValueError) as exc:
        st.error(f"캐시를 읽지 못했습니다: {exc}")
        return None
    st.info(
        f"데모 캐시 재생 — 출처 {meta['source']} · 저장 {meta['saved_at']} · "
        "승인·재조사 버튼은 비활성화됩니다 (실행 모드에서만 동작)."
    )
    return state


def _run_live_sidebar(graph):
    cfg = st.session_state.thread_cfg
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
            st.session_state.meeting_ref = sample_choice
        if st.session_state.state and st.button("현재 결과를 데모 캐시로 저장"):
            ref = st.session_state.get("meeting_ref", "run")
            name = f"{ref}-{st.session_state.state['meeting'].meeting_id}.json"
            try:
                path = save_cache(
                    cache_dir() / name,
                    st.session_state.state,
                    source="ui-run",
                    meeting_ref=ref,
                )
            except OSError as exc:  # 읽기 전용 배포 환경 등: 화면은 계속 그린다
                st.error(f"데모 캐시 저장 실패: {exc}")
            else:
                st.success(f"저장: {path}")
    return st.session_state.state


def _render_state(graph, cfg, state, readonly: bool) -> None:
    if not state:
        st.info("좌측 사이드바에서 대상 주총을 선택하고 '주총 분석 시작'을 눌러주세요.")
        return

    meeting = state["meeting"]
    if state.get("pending_human_questions"):
        _render_questions(graph, cfg, state, readonly)
        return
    st.subheader(
        f"{meeting.company_name} ({meeting.ticker}) — 주총일 {meeting.meeting_date} "
        f"| 13F 근사 비중 {format_holding_weight(meeting.kic_holding_weight_bps)}"
    )

    syn = state.get("synthesis")
    if syn and syn.issues:
        for issue in syn.issues:
            st.warning(f"**[Block 11 Synthesis {issue.issue_id}]** {_md(issue.description)}")

    # 그래프가 END에 도달해 결재 요약이 나오면 종료된 thread로 resume하지 않도록 버튼을 잠근다
    finished = is_finished(state)
    if finished:
        st.info("이 주총은 승인이 끝났습니다. 다시 검토하려면 사이드바에서 분석을 새로 시작하세요.")

    results = sorted(
        state["agenda_results"].values(),
        key=lambda r: (int(r.final_tier), r.agenda.proposal_number),
    )
    # 승인 저장한 안건은 배지로 표시한다 (다시 저장하면 그 안건 결정을 고쳐 쓴다)
    decided = state.get("human_decisions") or {}
    ns = _widget_ns(cfg, state)
    if decided and not finished:
        st.caption(f"승인 저장 {len(decided)}/{len(results)}건 — 전 안건을 저장하면 결재 요약 생성")

    for res in results:
        aid = res.agenda.agenda_id
        wid = f"{aid}@{ns}"  # 주총·실행마다 다른 위젯 키 (같은 AG-xx 값이 새지 않게)
        badges = [f"Tier {int(res.final_tier)}"]
        if aid in decided:
            vote = decided[aid].final_vote or res.selected_draft.recommended_vote
            badges.append(f"승인 저장됨({vote.value.upper()})")
        if res.judgment_deferred:
            badges.append("판단 보류")
        if res.differs_from_agency:
            badges.append("대행사 권고 상이")
        if res.tier3_audit_sampled:
            badges.append("Tier 3 표본 검사")

        with st.expander(
            f"[{' | '.join(badges)}] 안건 {res.agenda.proposal_number}: {_md(res.agenda.title)} "
            f"— 초안: {res.selected_draft.recommended_vote.value.upper()}",
            expanded=(res.final_tier == Tier.TIER_1),
        ):
            col1, col2 = st.columns([3, 2])
            tier1 = res.final_tier == Tier.TIER_1
            if not tier1:
                with col1:
                    _render_card(meeting, res)
            # Tier 1은 전체 근거를 바로, Tier 2·3은 요약 카드 아래 '상세 보기'로 접어 둔다
            with col1 if tier1 else col1.popover("상세 보기 (근거 전체)"):
                budget = res.plan.budget
                st.caption(
                    f"Planner 가설: {_md(res.plan.hypothesis)} | "
                    f"예산(탐색 {budget.max_search_turns}턴, 초안 {budget.draft_samples}회, "
                    f"탐색생략={budget.skip_investigation}) | 재탐색 {res.replan_count}회"
                )
                if res.agency_rec_diff:
                    st.info(f"**대행사 권고 2차 검증**: {_md(res.agency_rec_diff)}")
                st.markdown(f"**요약**: {_md(res.selected_draft.summary)}")
                st.markdown(f"**반대/대안 논거**: {_md(res.selected_draft.counter_argument)}")
                if res.selected_draft.cited_precedent_ids:
                    st.markdown(
                        f"**인용 선례**: `{', '.join(res.selected_draft.cited_precedent_ids)}`"
                    )
                st.markdown("**근거 인용 주장**:")
                for claim in res.selected_draft.claims:
                    st.write(
                        f"- {_md(claim.statement)} `근거: {claim.evidence_ids}` `조항: {claim.rule_ids}`"
                    )
                st.markdown("**원문 위치 (직접 확인 필수)**:")
                for loc in evidence_locations(meeting, res):
                    st.markdown(f"- {format_location_md(loc)}")
                    st.caption(_md(loc["snippet"]))

            with col2:
                st.markdown("**담당자 판단 · 추가 조사 지시**")
                follow_up = st.text_input(
                    "추가 조사 지시 (해당 안건만 Block 6 재계획)", key=f"instr_{wid}"
                )
                if st.button(
                    "해당 안건만 재조사", key=f"reinv_{wid}", disabled=readonly or finished
                ):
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
                    key=f"vote_{wid}",
                )
                tier_override = st.selectbox(
                    "최종 Tier (사람만 하향 가능)",
                    options=[1, 2, 3],
                    index=int(res.final_tier) - 1,
                    key=f"tier_{wid}",
                )
                engagement = st.checkbox(
                    "관여 플래그(찬성 시 관여 대상 등록)",
                    value=res.selected_draft.engagement_flag,
                    key=f"eng_{wid}",
                )
                confirm_lessons = st.checkbox(
                    "발견된 교훈 메모리 확정 (다음 기업 계획 반영)",
                    value=False,
                    key=f"les_{wid}",
                )
                exclude_prec = st.checkbox(
                    "선례에서 제외 (excluded)",
                    value=False,
                    key=f"exc_{wid}",
                )
                sample_err = False
                if res.final_tier == Tier.TIER_3:
                    sample_err = st.checkbox(
                        "Tier 3 표본 오류 발견 (해당 유형 Tier 2 격상)",
                        value=False,
                        key=f"err_{wid}",
                    )
                rationale = st.text_area(
                    "승인 사유 (필수 — 사유를 쓴 승인만 선례로 확정)", key=f"rat_{wid}"
                )
                try:
                    reason = validate_approval(HumanAction.APPROVE, rationale)
                    reason_error = None
                except ApprovalError as exc:
                    reason, reason_error = "", str(exc)
                if reason_error:
                    (st.error if rationale.strip() else st.caption)(reason_error)
                if st.button(
                    "이 안건 승인 저장",
                    key=f"approve_{wid}",
                    disabled=readonly or finished or reason_error is not None,
                ):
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
                                    rationale=reason,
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
        st.markdown(_md(deliverable.executive_summary_md))
        csv_text = render_vote_instruction_csv(deliverable)
        col_md, col_csv = st.columns(2)
        col_md.download_button(
            label="결재 요약 Markdown 다운로드",
            data=deliverable.executive_summary_md.encode("utf-8"),
            file_name=f"{deliverable.meeting_id}_summary.md",
            mime="text/markdown",
        )
        col_csv.download_button(
            label="투표 지시 CSV 다운로드 (대행사 플랫폼 업로드용, 제출 아님)",
            data=csv_text.encode("utf-8-sig"),
            file_name=f"{deliverable.meeting_id}_voting_instructions.csv",
            mime="text/csv",
        )


if __name__ == "__main__":
    main()
