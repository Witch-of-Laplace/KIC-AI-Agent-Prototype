# KIC 의결권 직접 행사 지원 Agent (Prototype Skeleton)

> **위험 상향은 Agent가, 하향과 결정은 사람이** — 위임장 설명서(DEF 14A)를 읽고 사람이 깊게 볼 안건만 골라 주는 AI Agent

이 저장소는 예선 AI Agent 기획서(**KIC 의결권 직접 행사 지원 Agent**)의 **13개 블록 전 구간을 Top-down으로 먼저 관통(Walking Skeleton)**시킨 기본 골자입니다.  
상세 Top-down MVP 구현 계획은 [docs/implementation_plan.md](./docs/implementation_plan.md)에서 확인할 수 있습니다.  
현재 상태는 **Mock LLM + 샘플 주총(A사) + 로컬 JSON 메모리**로 데모 시나리오 1~5번이 끝단까지 실행되며, 각 계층이 Protocol/인터페이스로 분리되어 있어 실제 SEC EDGAR 수집기·LLM API·PostgreSQL+pgvector로 단계적 교체가 가능합니다.

---

## 1. 기획서 13개 블록 ↔ 코드 매핑

| 구분 | 블록 | 책임 | 코드 위치 | 현재 상태 |
|---|---|---|---|---|
| 감지·수집·추출 | Block 1~3 | 공시 감시·XML/XBRL 파싱·표/각주 추출 | `src/kic_proxy_agent/tools/sec_ingest.py` | 샘플 로더 (`SampleSecProvider`) |
| 감지·수집·추출 | Block 4 | 품질 게이트 (실패 시 무조건 Tier 1) | `src/kic_proxy_agent/engine/quality_gate.py` | **결정론적 코드 구현 완료** |
| 계획·판단 | Block 5 | 사전 분류 (규칙집 L1~L3 · 레드 플래그 6종) | `src/kic_proxy_agent/engine/tier_engine.py`, `config/rules.yaml` | **결정론적 코드 + YAML 구현 완료** |
| 계획·판단 | Block 6 | `Planner` (가설·필수 근거·Tier별 탐색 예산) | `src/kic_proxy_agent/graph/agenda_graph.py`, `llm/client.py` | LangGraph 노드 + Mock LLM |
| 계획·판단 | Block 7 | `Investigator` (읽기 전용 표·각주 검색/선례 조회) | `src/kic_proxy_agent/tools/retrieval.py` | 읽기 전용 Toolkit 구현 |
| 계획·판단 | Block 8 | `Drafter` (찬반 초안 + 반대 논거 + 관여 플래그) | `src/kic_proxy_agent/graph/agenda_graph.py`, `llm/client.py` | LangGraph 노드 + Mock LLM |
| 계획·판단 | Block 9 | `Auditor` (인용 무결성 검증·재탐색 최대 2회·교훈 기록) | `src/kic_proxy_agent/graph/agenda_graph.py`, `llm/client.py` | **결정론적 인용 가드** + Mock 교차검증 |
| 계획·판단 | Block 10 | Tier 확정 (**코드 · 단조 상향 전용**) | `src/kic_proxy_agent/engine/tier_engine.py` | **구현 완료 (`escalate_tier`)** |
| 통합·승인 | Block 11 | `Synthesis` (보수안 ↔ 보수위원 선임 모순 점검) | `src/kic_proxy_agent/graph/meeting_graph.py` | LangGraph 노드 + Mock LLM |
| 통합·승인 | Block 12 | 담당자 승인 (`interrupt` 대기·재개·재조사 지시·Tier 하향) | `src/kic_proxy_agent/graph/meeting_graph.py`, `app/streamlit_app.py` | LangGraph `interrupt()` + Streamlit 골자 |
| 통합·승인 | Block 13 | 결재 요약(MD)·투표 지시(CSV)·사유 기재 건 선례 확정 | `src/kic_proxy_agent/graph/meeting_graph.py`, `scripts/run_demo.py` | **구현 완료** |
| 메모리·평가 | Memory / Eval | 선례(`candidate→confirmed→excluded`)·교훈·감사 로그 / B0~B3 | `src/kic_proxy_agent/tools/memory.py`, `eval/benchmark.py` | 로컬 JSON 구현체 / 평가 하네스 골자 |

---

## 2. 코드 레벨에서 강제되는 5대 불변 원칙 (Invariants)

1. **단조 상향(Monotonic Escalation)**: Agent와 코드는 `escalate_tier()`로 위험 등급을 **상향(3→2→1)**만 할 수 있으며, 하향은 Block 12 담당자 승인에서만 허용됩니다.
2. **인용 없는 주장 불가(Zero Uncited Claims)**: `validate_citations_deterministic()`가 원문 `doc_id`와 규칙집 `rule_id` 존재 여부를 코드로 검증합니다.
3. **폭주 방지(Bounded Loops)**: `replan_count`, `redraft_count` 상한(2회) 초과 시 자동 `Tier 1` 에스컬레이션 후 종료됩니다.
4. **읽기 전용 & 투표 제출 금지**: 모든 도구는 읽기 전용이며, Block 13은 기존 대행사 플랫폼용 CSV/MD 산출물만 생성합니다.
5. **선례 승격 조건**: Block 12에서 담당자가 승인 사유(`rationale`)를 명시한 건만 `confirmed` 선례로 저장됩니다.

---

## 3. 빠른 실행 (Mock End-to-End 데모)

```bash
# uv 가상환경 생성 및 의존성 설치
uv venv
uv pip install -e ".[ui,dev]"

# 기획서 데모 시나리오 1~5번 End-to-End CLI 실행
uv run python scripts/run_demo.py

# Block 12 담당자 승인 Streamlit UI 실행
uv run streamlit run app/streamlit_app.py

# 평가 지표 하네스(B2' vs B3) 실행
uv run python eval/benchmark.py
```

---

## 4. Top-Down 발전 로드맵 (Stub → Real 교체 순서)

1. **Phase 1 (데이터 파이프라인 교체)**: `SampleSecProvider` → `EdgarSecProvider`
   - SEC EDGAR Fair Access(`User-Agent`, ≤10 req/s, 캐시) 수집기
   - DEF 14A / DEFA14A / 8-K 5.07 / 13F / N-PX 파싱 및 Inline XBRL 대조
   - OpenFIGI(CUSIP → CIK) 및 N-PX 주총일·안건 매칭
2. **Phase 2 (LLM & 검색 교체)**: `MockAgentLLMClient` → `RealAgentLLMClient`
   - Planner/Drafter/Synthesis: Claude Sonnet급 + Pydantic Structured Output
   - Auditor: GPT급 교차 검토 모델(자기 평가 편향 방지)
   - `ReadOnlyToolkit`: 하이브리드 검색(BM25 + pgvector) 확장
3. **Phase 3 (저장소 & 관측성 교체)**: `LocalJsonMemoryStore` → `PostgresMemoryStore`
   - PostgreSQL + pgvector 스키마 전환, LangGraph `PostgresSaver` 체크포인터 연결
   - Langfuse 트레이싱 및 비용 실측 로깅
4. **Phase 4 (평가 & 데모 동결)**: `eval/benchmark.py`
   - 2024~25 N-PX로 규칙 L2 임계값 보정 → 2026 미국 보수 안건 반대 전수 + 찬성 표본으로 B0/B1/B2'/B3 비교
