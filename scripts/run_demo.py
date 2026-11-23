"""기획서 p.8 데모 시나리오 1~5번 End-to-End 관통 실행 스크립트.

시나리오 흐름:
  1) 위임장 입력 -> Block 1~5 사전 Tier · Planner 탐색 예산 제시 (Tier 3 탐색 생략)
  2) Block 9 Auditor 근거 부족(Footnote 4 누락) -> Block 6 재계획 / Block 7 재탐색 -> 각주 발견 후 판정 변경
  3) Block 11 Synthesis: 보수안(AG-03) <-> 보수위원장 선임(AG-01) 연계 점검
  4) Block 12 담당자 추가 조사 지시: AG-03 '작년 반대 사유 해소?' -> 해당 안건만 재조사
  5) Block 12 전 안건 승인(사유 기록) -> Block 13 결재 요약·투표 지시 CSV 생성 및 선례 저장
"""

from __future__ import annotations

import csv
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from langgraph.types import Command

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, Tier, VoteChoice
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def main() -> None:
    runtime_mem_dir = ROOT / "data" / "runtime" / "demo_memory"
    if runtime_mem_dir.exists():
        shutil.rmtree(runtime_mem_dir)

    memory = LocalJsonMemoryStore(base_dir=runtime_mem_dir)
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
    )

    config = {"configurable": {"thread_id": "demo-acorp-2026"}}

    print("=" * 72)
    print("[Step 1~3] 위임장 입력 -> 사전 Tier -> 탐색·초안·Auditor 재탐색 -> Synthesis")
    print("=" * 72)
    state = graph.invoke(
        {
            "meeting_ref": "sample",
            "user_goal": "이번 주 마감 주총(A사)의 반대 후보와 근거를 정리해줘",
        },
        config=config,
    )

    # interrupt 직전까지 완료된 안건별 분석 출력
    results = state["agenda_results"]
    for aid in sorted(results.keys()):
        res = results[aid]
        print(
            f"- {res.agenda.agenda_id} ({res.agenda.title})\n"
            f"  사전 Tier {int(res.pre_tier.pre_tier)} -> 확정 Tier {int(res.final_tier)} | "
            f"초안: {res.selected_draft.recommended_vote.value.upper()} "
            f"(관여플래그={res.selected_draft.engagement_flag}) | "
            f"재탐색={res.replan_count}회 | 확보근거={[e.doc_id for e in res.evidences]}\n"
            f"  요약: {res.selected_draft.summary}"
        )

    syn = state["synthesis"]
    print("\n[Block 11 Synthesis 주총 단위 점검]")
    if syn.issues:
        for issue in syn.issues:
            print(f"  * [{issue.issue_id}] {issue.description}")
    else:
        print("  * 안건 간 모순 없음")

    print("\n" + "=" * 72)
    print("[Step 4] 담당자 추가 조사 지시 -> AG-03('작년 반대 사유 해소?')만 재계획")
    print("=" * 72)
    state = graph.invoke(
        Command(
            resume=[
                HumanDecision(
                    agenda_id="AG-03",
                    reviewer="스튜어드십 담당자(김영건)",
                    action=HumanAction.REQUEST_REINVESTIGATION,
                    follow_up_instruction="작년 KIC 반대 사유(세금 대납, 성과연동 비중)가 해소되었는지 원문 확인해줘",
                ).model_dump()
            ]
        ),
        config=config,
    )
    ag03 = state["agenda_results"]["AG-03"]
    print(f"- AG-03 재조사 완료 | 확보근거: {[e.doc_id for e in ag03.evidences]}")
    print(f"  갱신 초안: {ag03.selected_draft.recommended_vote.value.upper()} (관여={ag03.selected_draft.engagement_flag})")
    print(f"  요약: {ag03.selected_draft.summary}")

    print("\n" + "=" * 72)
    print("[Step 5] 담당자 최종 승인 (AG-01 Tier 하향 + 사유 기재 건 선례 확정)")
    print("=" * 72)
    decisions = [
        HumanDecision(
            agenda_id="AG-01",
            reviewer="스튜어드십 담당자(김영건)",
            action=HumanAction.OVERRIDE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_3,  # 사람만 Tier 하향 가능
            rationale="보수안 개선 확인 완료 — 보수위원장 선임 찬성 및 Tier 3 하향 확정",
        ),
        HumanDecision(
            agenda_id="AG-02",
            reviewer="스튜어드십 담당자(김영건)",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.AGAINST,
            final_tier=Tier.TIER_2,
            rationale="질병 사유 각주는 확인했으나 상장사 5곳 과다 겸직(L3-DIR-02)으로 반대 확정",
        ),
        HumanDecision(
            agenda_id="AG-03",
            reviewer="스튜어드십 담당자(김영건)",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_1,
            engagement_flag=True,
            rationale="원문 2곳(FN-COMP-4, SEC-COMP-RESP-1) 확인: 세금대납 폐지 및 성과조건부 일회성 보상으로 찬성하되 TSR 부진 관여 대상 등록",
        ),
        HumanDecision(
            agenda_id="AG-04",
            reviewer="스튜어드십 담당자(김영건)",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_3,
            rationale="",  # 이유 미기재 -> 선례 미저장 테스트
        ),
    ]
    final_state = graph.invoke(
        Command(resume=[d.model_dump() for d in decisions]),
        config=config,
    )

    deliverable = final_state["deliverable"]
    out_dir = ROOT / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)

    md_path = out_dir / f"{deliverable.meeting_id}_summary.md"
    md_path.write_text(deliverable.executive_summary_md, encoding="utf-8")

    csv_path = out_dir / f"{deliverable.meeting_id}_voting_instructions.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "meeting_id",
                "company_name",
                "ticker",
                "meeting_date",
                "proposal_number",
                "agenda_title",
                "final_vote",
                "engagement_flag",
                "final_tier",
                "reviewer",
                "rationale",
                "evidence_ids",
                "rule_ids",
            ],
        )
        writer.writeheader()
        for row in deliverable.voting_instructions:
            dumped = row.model_dump(mode="json")
            dumped["evidence_ids"] = ";".join(row.evidence_ids)
            dumped["rule_ids"] = ";".join(row.rule_ids)
            writer.writerow(dumped)

    print(deliverable.executive_summary_md)
    print("\n" + "-" * 72)
    print(f"저장된 선례 ID (사유 기재 건만): {deliverable.saved_precedent_ids}")
    print(f"감사 로그 기록 수: {len(memory.list_audit_logs(deliverable.meeting_id))}건")
    print(f"결재 요약 파일: {md_path}")
    print(f"투표 지시 CSV : {csv_path}")


if __name__ == "__main__":
    main()
