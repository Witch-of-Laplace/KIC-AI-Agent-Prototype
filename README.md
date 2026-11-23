# KIC 의결권 직접 행사 지원 Agent (Prototype)

> **위험 상향은 Agent가, 하향과 결정은 사람이** — 위임장 설명서(DEF 14A)를 읽고 사람이 깊게 볼 안건만 골라 주는 AI Agent

이 저장소는 예선 AI Agent 기획서(**KIC 의결권 직접 행사 지원 Agent**)의 **13개 블록 전 구간을 Top-down으로 먼저 관통(Walking Skeleton)**시키고, 기획서 대비 15개 검증 항목을 반영한 Prototype입니다.
- 상세 Top-down MVP 구현 계획: [docs/implementation_plan.md](./docs/implementation_plan.md)
- 기획서 대비 1:1 검증 리포트: [docs/proposal_gap_audit.md](./docs/proposal_gap_audit.md)

---

## 1. 기획서 13개 블록 ↔ 코드 매핑

| 구분 | 블록 | 책임 | 코드 위치 | 현재 상태 |
|---|---|---|---|---|
| 감지·수집·추출 | Block 1~3 | 공시 감시(추가 공시 DEFA14A/8-K)·XML/XBRL 파싱·표/각주 추출 | `src/kic_proxy_agent/tools/sec_ingest.py`, `graph/meeting_graph.py` | 샘플 로더(A사·B사) + 추가 공시 재계획 경로 구현 |
| 감지·수집·추출 | Block 4 | 품질 게이트 (실패 시 무조건 Tier 1) | `src/kic_proxy_agent/engine/quality_gate.py` | **결정론적 코드 구현 완료** |
| 계획·판단 | Block 5 | 사전 분류 (`L1` 이사 반대 5대 사유~`L3`, 레드 플래그 6종, `유형×보유 비중` 13F 시차 상향) | `src/kic_proxy_agent/engine/tier_engine.py`, `config/rules.yaml` | **결정론적 코드 + YAML v0.2.0 구현 완료** |
| 계획·판단 | Block 6 | `Planner` (가설·필수 근거·Tier별 예산·담당자 질문·교훈 반영·재계획 시 Block 5 생략 직행) | `src/kic_proxy_agent/graph/agenda_graph.py`, `llm/client.py` | LangGraph 노드 + Mock LLM |
| 계획·판단 | Block 7 | `Investigator` (읽기 전용 표·각주 검색, 선례/동종 선례 조회, 계산기, 담당자 질문 interrupt) | `src/kic_proxy_agent/tools/retrieval.py`, `graph/meeting_graph.py` | 읽기 전용 Toolkit + `ask_human_question` interrupt 구현 |
| 계획·판단 | Block 8 | `Drafter` (찬반 초안 + 반대 논거 + 관여 플래그 + 선례 인용) | `src/kic_proxy_agent/graph/agenda_graph.py`, `llm/client.py` | LangGraph 노드 + Mock LLM |
| 계획·판단 | Block 9 | `Auditor` (인용 무결성 가드·근거 부족 재탐색 최대 2회·**수치 오류 코드 재계산**·모순 재작성·교훈 기록) | `src/kic_proxy_agent/graph/agenda_graph.py`, `llm/client.py` | **결정론적 인용 가드 + `recalculate` 노드** + Mock 교차검증 |
| 계획·판단 | Block 10 | Tier 확정 (**코드 · 단조 상향 전용**, 대행사 가상 권고 2차 검증 차이, 판단 보류, Tier 3 무작위 표본 10%) | `src/kic_proxy_agent/engine/tier_engine.py` | **구현 완료 (`escalate_tier`, `FinalizeTierOutput`)** |
| 통합·승인 | Block 11 | `Synthesis` (보수안 ↔ 보수위원 선임 모순 점검 → **모순 시 Block 9 재검증 루프**) | `src/kic_proxy_agent/graph/meeting_graph.py` | **LangGraph 재검증 루프 구현 완료** |
| 통합·승인 | Block 12 | 담당자 승인 (`interrupt` 대기·재개·해당 안건만 Block 6 재계획·사람 전용 Tier 하향·교훈/표본 오류 처리) | `src/kic_proxy_agent/graph/meeting_graph.py`, `app/streamlit_app.py` | LangGraph `interrupt()` + Streamlit UI |
| 통합·승인 | Block 13 | 결재 요약(MD, 대행사 권고 차이·N-PX 비교 포함)·투표 지시(CSV)·선례(`candidate→confirmed→excluded`) | `src/kic_proxy_agent/graph/meeting_graph.py`, `scripts/run_demo.py` | **구현 완료** |
| 메모리·평가 | Memory / Eval | 선례·교훈(Auditor 실패 + 담당자 OVERRIDE)·감사 로그·유형 격상 / `B0~B3·B2'`, 소거·누수 방지 | `src/kic_proxy_agent/tools/memory.py`, `eval/benchmark.py` | 로컬 JSON 구현체 / 평가 하네스 |

---

## 2. 코드 레벨에서 강제되는 핵심 불변 원칙 (Invariants)

1. **단조 상향(Monotonic Escalation)**: Agent와 코드는 `escalate_tier()`로 위험 등급을 **상향(3→2→1)**만 할 수 있으며, 하향은 Block 12 담당자 승인에서만 허용됩니다.
2. **인용 없는 주장 불가(Zero Uncited Claims)**: `validate_citations_deterministic()`가 원문 `doc_id`와 규칙집 `rule_id` 존재 여부를 코드로 검증합니다.
3. **폭주 방지 및 보안 격리**: `replan_count` 최대 2회 상한(초과 시 판단 보류 + `Tier 1`), API 3회 재시도(`retry_with_backoff`), 외부 문서는 데이터 칸(`wrap_untrusted_document`) 격리, 모든 도구는 읽기 전용이며 투표 제출 권한이 없습니다.
4. **선례 생애주기 & 교훈 확정**: 승인 사유를 기재한 건만 `confirmed` 선례로 확정(미기재 시 `candidate`, 제외 시 `excluded`), Auditor 실패 및 담당자 수정(`OVERRIDE`)은 교훈 메모리에 저장되어 다음 기업 Planner 계획에 반영됩니다.
5. **조용한 오류 대응**: Tier 3 안건 중 10%를 무작위 표본 검사 대상으로 마킹하고, 표본 오류 보고 시 해당 안건 유형의 사전 Tier를 최소 `Tier 2`로 격상합니다.

---

## 3. 빠른 실행 (Mock End-to-End 데모 및 테스트)

```bash
# Python 3.12 가상환경 생성 및 의존성 설치
uv venv --python 3.12
uv pip install -e ".[ui,dev]"

# 기획서 데모 시나리오 1~5번 (A사 -> 선례·교훈 확정 -> B사 인용·Synthesis 모순 재검증·N-PX 비교)
uv run python scripts/run_demo.py

# 불변식 및 워크플로우 단위·통합 테스트
uv run pytest -v tests/

# Block 12 담당자 승인 Streamlit UI 실행
uv run streamlit run app/streamlit_app.py

# 평가 지표 하네스(B0 / B1 / B2' / B3) 실행
uv run python eval/benchmark.py
```

---

## 4. Top-Down 발전 로드맵 (Stub → Real 교체 순서)

1. **Phase 1 (데이터 파이프라인 교체)**: `SampleSecProvider` → `EdgarSecProvider` (SEC EDGAR Fair Access, DEF 14A/DEFA14A/8-K/13F/N-PX, Inline XBRL, OpenFIGI)
2. **Phase 2 (LLM & 검색 교체)**: `MockAgentLLMClient` → `RealAgentLLMClient` (Claude Sonnet Agent + OpenAI GPT Auditor 교차 검토 + mini 추출)
3. **Phase 3 (저장소 & 관측성 교체)**: `LocalJsonMemoryStore` / `MemorySaver` → PostgreSQL + pgvector / `PostgresSaver`, Langfuse
4. **Phase 4 (평가 & 데모 동결)**: 2024~25 N-PX로 L2 임계값 보정 → 2026 미국 보수 안건 반대 전수 + 찬성 표본 `B0~B3·B2'` 평가 및 소거 실험

---

## 5. 생성형 AI · AI 개발 도구 활용 내역 (기획서 p.8, p.10)

- **활용 도구**: Antigravity AI 코딩 에이전트(Gemini / Claude 모델 기반 코드 작성·기획서 대조 검증·리팩터링 보조)
- **활용 범위**:
  - Top-down Prototype 골자(13개 블록 LangGraph, Pydantic 스키마, YAML 규칙집, Mock 데모, Streamlit UI, 평가 하네스) 초안 구현
  - 기획서 10쪽 전체 대비 15개 갭 감사([docs/proposal_gap_audit.md](./docs/proposal_gap_audit.md)) 및 수정·테스트 작성
- **검증 및 보안 점검**:
  - 민감정보·개인정보·API Key 미포함 확인 (`.env`는 `.gitignore` 제외, `.env.example` 템플릿만 포함)
  - 모든 규칙 출처 ID(`KIC-SI2025-P31` 등) 및 불변식(단조 상향·인용 무결성·투표 제출 금지)은 기획서 원문 기준으로 팀이 검토·확정
