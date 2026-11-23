"""기획서 p.8 데모 시나리오 1~5번 End-to-End 관통 실행 스크립트.

시나리오 흐름:
  1) 위임장 입력(A사) -> Block 1~6 사전 Tier · Planner 가설/탐색 예산 제시 (Tier 3 탐색 생략)
  2) Block 9 Auditor 근거 부족(Footnote 누락) -> Block 6 재계획 / Block 7 재탐색 -> 각주 발견 후 판정 변경
  3) Block 11 Synthesis: 보수안(AG-03) <-> 보수위원장 선임(AG-01) 연계 점검 -> Block 9 재검증
  4) Block 12 담당자 추가 조사 지시: AG-03 '작년 반대 사유 해소?' -> 해당 안건만 Block 6 재계획
  5) Block 12 승인(선례·교훈 확정) -> 다음 기업(B사)에서 선례·교훈 자동 인용 + Synthesis 모순 재검증 + N-PX 비교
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


def _write_deliverable(out_dir: Path, deliverable) -> tuple[Path, Path]:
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
    return md_path, csv_path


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

    cfg_a = {"configurable": {"thread_id": "demo-acorp-2026"}}

    print("=" * 76)
    print(
        "[Step 1~3] A사 위임장 입력 -> 사전 Tier · 탐색 예산 -> Auditor 재탐색 -> Synthesis 재검증"
    )
    print("=" * 76)
    state_a = graph.invoke(
        {
            "meeting_ref": "acorp",
            "user_goal": "이번 주 마감 주총(A사)의 반대 후보와 근거를 정리해줘",
        },
        config=cfg_a,
    )

    for aid in sorted(state_a["agenda_results"].keys()):
        res = state_a["agenda_results"][aid]
        b = res.plan.budget
        print(
            f"- {res.agenda.agenda_id} ({res.agenda.title})\n"
            f"  사전 Tier {int(res.pre_tier.pre_tier)} -> 확정 Tier {int(res.final_tier)} | "
            f"예산(탐색={b.max_search_turns}턴, 초안={b.draft_samples}회, 생략={b.skip_investigation}) | "
            f"재탐색={res.replan_count}회 | 대행사차이={res.differs_from_agency}\n"
            f"  초안: {res.selected_draft.recommended_vote.value.upper()} "
            f"(관여={res.selected_draft.engagement_flag}, 보류={res.judgment_deferred}) | "
            f"근거={[e.doc_id for e in res.evidences]}\n"
            f"  요약: {res.selected_draft.summary}"
        )

    syn_a = state_a["synthesis"]
    print(f"\n[Block 11 Synthesis 점검 (Round {state_a['synthesis_round']})]")
    for issue in syn_a.issues:
        print(f"  * [{issue.issue_id}] {issue.description}")

    print("\n" + "=" * 76)
    print("[Step 4] 담당자 추가 조사 지시 -> AG-03('작년 반대 사유 해소?')만 Block 6 재계획")
    print("=" * 76)
    state_a = graph.invoke(
        Command(
            resume=[
                HumanDecision(
                    agenda_id="AG-03",
                    reviewer="스튜어드십 담당자",
                    action=HumanAction.REQUEST_REINVESTIGATION,
                    follow_up_instruction="작년 KIC 반대 사유(세금 대납, 성과연동 비중)가 해소되었는지 원문 확인해줘",
                ).model_dump()
            ]
        ),
        config=cfg_a,
    )
    ag03 = state_a["agenda_results"]["AG-03"]
    print(f"- AG-03 재조사 완료 | 확보근거: {[e.doc_id for e in ag03.evidences]}")
    print(
        f"  갱신 초안: {ag03.selected_draft.recommended_vote.value.upper()} (관여={ag03.selected_draft.engagement_flag})"
    )
    print(f"  대행사 2차 검증: {ag03.agency_rec_diff}")
    print(f"  요약: {ag03.selected_draft.summary}")

    print("\n" + "=" * 76)
    print("[Step 5A] A사 최종 승인 -> 선례·교훈 확정 & Block 13 산출물 생성")
    print("=" * 76)
    decisions_a = [
        HumanDecision(
            agenda_id="AG-01",
            reviewer="스튜어드십 담당자",
            action=HumanAction.OVERRIDE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_3,  # 사람만 Tier 하향 가능
            rationale="보수안 개선 확인 완료 — 보수위원장 선임 찬성 및 Tier 3 하향 확정",
        ),
        HumanDecision(
            agenda_id="AG-02",
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.AGAINST,
            final_tier=Tier.TIER_2,
            rationale="질병 사유 각주는 확인했으나 상장사 5곳 과다 겸직(L3-DIR-02)으로 반대 확정",
        ),
        HumanDecision(
            agenda_id="AG-03",
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_1,
            engagement_flag=True,
            confirm_lessons=True,  # Auditor 각주 교훈을 사람이 확정 -> 다음 기업 계획에 반영
            rationale="원문 2곳(FN-COMP-4, SEC-COMP-RESP-1) 확인: 세금대납 폐지 및 성과조건부 일회성 보상으로 찬성하되 TSR 부진 관여 대상 등록",
        ),
        HumanDecision(
            agenda_id="AG-04",
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_3,
            rationale="",  # 사유 미기재 -> candidate로만 보관(선례 미확정)
        ),
    ]
    final_a = graph.invoke(
        Command(resume=[d.model_dump() for d in decisions_a]),
        config=cfg_a,
    )
    deliv_a = final_a["deliverable"]
    out_dir = ROOT / "outputs"
    md_a, csv_a = _write_deliverable(out_dir, deliv_a)
    print(deliv_a.executive_summary_md)
    print(
        f"\n-> A사 확정 선례: {deliv_a.saved_precedent_ids} | "
        f"후보 선례: {deliv_a.candidate_precedent_ids} | "
        f"확정 교훈: {deliv_a.confirmed_lesson_ids}"
    )

    print("\n" + "=" * 76)
    print(
        "[Step 5B] 다음 기업(B사) 실행 -> A사 선례·교훈 자동 반영 + Synthesis 모순 재검증 + N-PX 비교"
    )
    print("=" * 76)
    cfg_b = {"configurable": {"thread_id": "demo-bcorp-2026"}}
    state_b = graph.invoke(
        {
            "meeting_ref": "bcorp",
            "user_goal": "후속 주총(B사) 보수 안건과 보수위원장 선임 일관성 점검",
        },
        config=cfg_b,
    )
    for aid in sorted(state_b["agenda_results"].keys()):
        res = state_b["agenda_results"][aid]
        print(
            f"- {res.agenda.agenda_id} ({res.agenda.title})\n"
            f"  사전 Tier {int(res.pre_tier.pre_tier)} -> 확정 Tier {int(res.final_tier)} | "
            f"재탐색={res.replan_count}회(교훈 반영={res.plan.applied_lesson_ids}) | "
            f"인용선례={res.selected_draft.cited_precedent_ids}\n"
            f"  초안: {res.selected_draft.recommended_vote.value.upper()} "
            f"(판단보류={res.judgment_deferred}, 대행사차이={res.differs_from_agency})\n"
            f"  Auditor: {res.audit.notes}"
        )

    decisions_b = [
        HumanDecision(
            agenda_id="BG-01",
            reviewer="스튜어드십 담당자",
            action=HumanAction.OVERRIDE,
            final_vote=VoteChoice.AGAINST,
            final_tier=Tier.TIER_1,
            rationale="Synthesis 모순 재검증 확인: 비성과 재량 보너스 승인 책임으로 보수위원장 반대 확정",
        ),
        HumanDecision(
            agenda_id="BG-02",
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.AGAINST,
            final_tier=Tier.TIER_1,
            rationale="대행사 가상 권고(FOR)와 달리 비성과 일회성 재량 보상 확인 -> A사 선례 대비 반대 확정",
        ),
        HumanDecision(
            agenda_id="BG-03",
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            final_vote=VoteChoice.FOR,
            final_tier=Tier.TIER_3,
            rationale="",
        ),
    ]
    final_b = graph.invoke(
        Command(resume=[d.model_dump() for d in decisions_b]),
        config=cfg_b,
    )
    deliv_b = final_b["deliverable"]
    md_b, csv_b = _write_deliverable(out_dir, deliv_b)
    print("\n" + deliv_b.executive_summary_md)
    print("\n" + "-" * 76)
    print(f"총 감사 로그 기록 수: {len(memory.list_audit_logs())}건")
    print(f"A사 산출물: {md_a.name}, {csv_a.name}")
    print(f"B사 산출물: {md_b.name}, {csv_b.name}")


if __name__ == "__main__":
    main()
