# KIC 의결권 직접 행사 지원 Agent — Top-Down MVP 구현 계획

※ 기획 당시 계획입니다. 지금 공개 배포판은 Gemini로 돌립니다(README의 '사용 기술').

## Goal Description

현재 저장소에는 예선 AI Agent 기획서(**KIC 의결권 직접 행사 지원 Agent**)의 13개 블록 전 구간을 Mock LLM·샘플 주총·로컬 JSON 메모리로 관통하는 기본 골자(Walking Skeleton)가 구축되어 있습니다.

본 계획은 이 골자를 **Top-down 교체 원칙(Interface 유지 → Stub을 Real 구현으로 순차 치환)**에 따라 본선 마감(2026-12-22 10:00) 기준 **P0 전 구간 동작 MVP**로 발전시키는 **전체 마스터 플랜(Phase 0~4)**을 수립하고, 기획서 1단계(`11/12~12/2`)에 맞춰 즉시 착수할 **Phase 0(실행·테스트 기반 확립) 및 Phase 1(실제 SEC EDGAR 수집·파싱·N-PX 연결 파이프라인)**의 구체적인 코드 설계를 정의합니다.

---

## System Architecture & Top-Down Roadmap

```mermaid
flowchart LR
    subgraph P0["Phase 0: 기반 검증"]
        ENV["Python 3.12 venv + 의존성"]
        TST["5대 불변식 & Mock E2E 테스트"]
    end

    subgraph P1["Phase 1: SEC 실데이터 (Block 1-5)"]
        EDG["EDGAR Fair Access 수집기"]
        KIC["KIC 13F · N-PX · OpenFIGI"]
        PRS["DEF 14A / Inline XBRL / 8-K 파서"]
        RF["핵심 표·각주 추출 + 레드플래그 6종"]
    end

    subgraph P2["Phase 2: 실제 LLM (Block 6-11)"]
        AGT["Claude Sonnet: Planner/Drafter/Synthesis"]
        AUD["OpenAI GPT: Auditor 교차검토"]
        EXT["mini급: 비정형 표 폴백 추출"]
    end

    subgraph P3["Phase 3: DB · UI (Block 12-13)"]
        PG["Docker PostgreSQL + pgvector + PostgresSaver"]
        UI["Streamlit 승인·원문 확인 UI 고도화"]
    end

    subgraph P4["Phase 4: 평가 · 동결"]
        CAL["2024-25 N-PX 규칙 L2 보정"]
        EVL["2026 보수안 B0~B3 · B2' 비교 & 소거 실험"]
    end

    P0 --> P1 --> P2 --> P3 --> P4
```

### 전체 마스터 일정 (기획서 p.8 기준)

| Phase | 목표 기간 | 교체 대상 (Stub → Real) | 핵심 완료 기준 |
|---|---|---|---|
| **Phase 0** | 즉시 (Day 1) | 환경·테스트 부재 → Python 3.12 + `pytest` + Mock E2E 검증 | `run_demo.py` 및 불변식 단위 테스트 100% 통과 |
| **Phase 1** | 11/19 ~ 12/2 | `SampleSecProvider` → `EdgarSecProvider` (Block 1~5) | KIC N-PX ↔ 기업 연결 정확도 ≥ 95%, 실기업 1건 수집→승인 관통 |
| **Phase 2** | 12/3 ~ 12/12 | `MockAgentLLMClient` → `RealAgentLLMClient` (Claude + GPT + mini) | 15개 기업 보수 안건 전체 루프 + 이사 겸직·출석 추출 ≥ 95% |
| **Phase 3** | 12/12 ~ 12/16 | `LocalJsonMemoryStore` / `MemorySaver` → PostgreSQL + pgvector / `PostgresSaver` + UI 완성 | **12/16 P0 기능 동결**, 데모 시나리오 1~5 실시간+캐시 완주 |
| **Phase 4** | 12/17 ~ 12/22 | `eval/benchmark.py` 실측 실행 | 포착률 ≥ 90%, 사람 검토 ≤ 60%, `B3 - B2'` ≥ +10%p, 발표·제출 |

---

## Key Technical Notes

> [!IMPORTANT]
> **1. Python 런타임 버전(3.12 권장) 및 패키지 설치**
> `langgraph`, `pydantic`, `lxml`, `streamlit`, `psycopg`의 프리빌드 바이너리 호환성을 확보하기 위해 Phase 0에서 `uv venv --python 3.12`로 안정 버전 가상환경을 구성하고 의존성을 설치합니다.

> [!IMPORTANT]
> **2. SEC EDGAR Fair Access User-Agent 및 네트워크 호출**
> SEC EDGAR API는 모든 요청에 `"기관/프로젝트명 이메일"` 형식의 `User-Agent` 헤더를 요구하며 초당 10회 이하 제한이 있습니다. Phase 1에서는 `.env`의 `SEC_USER_AGENT`를 강제 검증하고, **로컬 디스크 캐시(`data/cache/edgar/`)**를 우선 조회하여 동일 공시 원문을 재요청하지 않도록 구현합니다.

> [!WARNING]
> **3. Phase 1 범위 경계 (실제 LLM 호출 전 단계)**
> Phase 1의 Block 3(`fact_extractor.py`)은 **결정론적 HTML/XBRL 파서로 1차 추출**하고, 파싱 신뢰도가 낮은 비정형 서식은 `ExtractorLLM` 폴백 인터페이스를 거쳐 `QualityGate`(Block 4)가 자동으로 **Tier 1**로 승격하도록 설계합니다. 실제 `mini` / `Claude Sonnet` / `GPT` API 연결은 Phase 2에서 진행합니다.

---

## Proposed Changes (Phase 0 & Phase 1)

### Component 1: Phase 0 — 실행 환경 정비 및 5대 불변식·E2E 테스트 스위트

골자의 모든 핵심 계약이 향후 Phase 1~3 교체 과정에서 깨지지 않도록 회귀 테스트 안전망을 먼저 구축합니다.

#### [MODIFY] [pyproject.toml](../pyproject.toml)
- `requires-python = ">=3.11,<3.14"`로 호환 범위를 명시하고, Phase 1에 필요한 `httpx`, `beautifulsoup4`, `lxml`을 `sec` extra에 정리합니다.
- `pytest` 설정(`[tool.pytest.ini_options]`) 추가.

#### [NEW] `tests/test_invariants.py`
기획서 5대 불변식을 코드 레벨로 검증하는 단위 테스트:
- `test_tier_monotonic_escalation_only`: `escalate_tier`가 어떤 입력에서도 하향(`1 → 2`, `2 → 3`)을 반환하지 않음을 검증.
- `test_zero_uncited_claims_guard`: 존재하지 않는 `doc_id` 또는 `rule_id`가 포함된 `VoteDraft`를 `validate_citations_deterministic`가 즉시 차단함을 검증.
- `test_quality_gate_forces_tier1`: XBRL 불일치(`status="mismatch"` 또는 차이 > $1,000) 및 원문 ID 누락 시 해당 안건이 무조건 `Tier 1`으로 강제됨을 검증.
- `test_replan_limit_escalates_tier1`: `replan_count >= max_replan` 상태에서 미해결 Auditor 실패 시 무한 루프 없이 `Tier 1`으로 종료됨을 검증.
- `test_precedent_requires_rationale`: Block 12 승인 시 `rationale`이 비어 있으면 선례로 저장되지 않고, 사유가 있는 건만 `confirmed`로 저장됨을 검증.

#### [NEW] `tests/test_meeting_graph_e2e.py`
[meeting_graph.py](../src/kic_proxy_agent/graph/meeting_graph.py)의 데모 시나리오 1~5번 전체 자동화 통합 테스트:
1. 사전 Tier 분류 및 Tier 3(AG-04) 탐색 생략 확인
2. Auditor의 `Footnote 4` 누락 탐지 → 재계획·재탐색 1회 수행 후 `FN-COMP-4` 확보 및 초안 보정 확인
3. Synthesis의 보수안(AG-03) ↔ 보수위원장(AG-01) 연계 점검 확인
4. 담당자 재조사 지시(`REQUEST_REINVESTIGATION`) 시 AG-03만 부분 재실행되고 `SEC-COMP-RESP-1` 확보 확인
5. 전 안건 승인(AG-01 사람 Tier 하향 포함) 후 Block 13 산출물 및 선례·감사 로그 저장 확인

---

### Component 2: Phase 1 — 도메인 스키마 확장 & 보수 레드 플래그 6종 탐지기

실제 SEC 공시 메타데이터(13F, N-PX, 8-K, DEFA14A)를 표현할 수 있도록 스키마를 확장하고, 원문 텍스트에서 보수 레드 플래그 6종을 결정론적으로 탐지하는 모듈을 추가합니다.

#### [MODIFY] [schemas.py](../src/kic_proxy_agent/schemas.py)
다음 수집·매칭용 Pydantic 모델 추가 (기존 스키마 호환성 100% 유지):
```python
class HoldingRecord(BaseModel):
    """KIC 13F-HR 보유 종목 레코드."""

    cusip: str
    issuer_name: str
    ticker: str | None = None
    cik: str | None = None
    value_usd_thousands: float
    weight_bps: float
    report_period: str


class NpxVoteRecord(BaseModel):
    """KIC N-PX 실제 의결권 행사 기록 (2024~2026)."""

    issuer_name: str
    cusip: str | None = None
    cik: str | None = None
    meeting_date: str
    proposal_desc: str
    agenda_type: AgendaType
    management_rec: VoteChoice | None = None
    kic_vote: VoteChoice
    filing_year: int


class FilingMetadata(BaseModel):
    """SEC EDGAR 개별 공시 메타데이터 + 출처 해시."""

    cik: str
    accession_number: str
    form_type: str  # "DEF 14A" | "DEFA14A" | "8-K" | "13F-HR" | "N-PX"
    filing_date: str
    primary_document: str
    source_url: str
    sha256_hash: str | None = None
```

#### [NEW] `src/kic_proxy_agent/engine/red_flag_detector.py`
기획서 p.6 보수 레드 플래그 6종(`RF-COMP-01` ~ `RF-COMP-06`)을 위임장 섹션·각주 텍스트에서 결정론적으로 탐지하고 근거 `doc_id`를 반환:
- `RF-COMP-01` (황금낙하산): `golden parachute`, `single-trigger`, `excessive severance` (> 3x) 패턴
- `RF-COMP-02` (세금 대납): `excise tax gross-up`, `280G gross-up` 패턴 (단, "eliminated / do not provide" 부정 문맥 필터링)
- `RF-COMP-03` (재량·일회성 성과급): `discretionary bonus`, `one-time`, `special retention award`, `sign-on grant` 패턴
- `RF-COMP-04` (옵션 리프라이싱): `option repricing`, `exchange of underwater options` 패턴
- `RF-COMP-05` (비교군 왜곡): `peer group` 변경·상위 백분위(`75th percentile`) 타게팅 패턴
- `RF-COMP-06` (Non-GAAP 왜곡): `adjusted EBITDA`, `non-GAAP` 조정 항목 과다 차이 패턴

---

### Component 3: Phase 1 — SEC EDGAR 수집·파싱·추출 파이프라인 (`src/kic_proxy_agent/ingest/`)

기존 [sec_ingest.py](../src/kic_proxy_agent/tools/sec_ingest.py)의 `SecIngestionProvider` 프로토콜을 준수하는 실제 구현 패키지 `src/kic_proxy_agent/ingest/`를 신설합니다.

```mermaid
flowchart TD
    A["edgar_client.py: Fair Access + Local Cache"] --> B["kic_filings.py: KIC 13F + N-PX + OpenFIGI"]
    A --> C["def14a_parser.py: 목차/표/각주 + Inline XBRL + 8-K 5.07"]
    C --> D["fact_extractor.py: 보수/이사/감사인 구조화 추출 + mini 폴백 훅"]
    C --> E["red_flag_detector.py: 보수 레드 플래그 6종"]
    B --> F["edgar_provider.py: MeetingBundle 조립"]
    D --> F
    E --> F
    F --> G["기존 Block 4 QualityGate -> Block 5~13 LangGraph"]
```

- `edgar_client.py` (Block 1): SEC Fair Access(`User-Agent`, ≤8~10 req/s), 로컬 디스크 캐시, SHA-256 해시 자동 기록, `DEF 14A`/`DEFA14A`/`8-K`/`13F-HR`/`N-PX` 목록 및 다운로드.
- `kic_filings.py`: KIC CIK `0001441689`의 13F-HR XML 파싱, OpenFIGI(CUSIP → Ticker) + SEC `company_tickers.json` 조인으로 CIK 매핑, N-PX XML 파싱 및 주총 매칭 정확도(목표 ≥ 95%) 리포트.
- `def14a_parser.py` (Block 2): 목차/헤딩 기반 섹션·표·각주 분할(`doc_id` 부여), Inline XBRL(`ecd:*` Pay-vs-Performance) 대조, 전년 `8-K` Item 5.07 Say-on-Pay 지지율 파싱.
- `fact_extractor.py` (Block 3): 보수·이사 겸직/출석·감사인 비율 구조화 추출(코드 우선 + Phase 2 `mini` 모델 폴백 훅).
- `edgar_provider.py`: `SecIngestionProvider` 구현체 조립 및 `DEFA14A` 추가 공시 감지.
- `scripts/sync_kic_npx.py` & `scripts/run_real_meeting.py`: N-PX 연결 정확도 검증 및 실제 기업 1건 Block 1→13 관통 CLI.

---

### Component 4: Phase 2 ~ 4 설계 개요 (후속 단계 청사진)

- **Phase 2 (LLM 연동)**: [client.py](../src/kic_proxy_agent/llm/client.py)의 `RealAgentLLMClient` 구현 — Anthropic SDK(`Claude Sonnet`: Planner/Drafter/Synthesis) + OpenAI SDK(`GPT`: Auditor 교차 검토 + `mini`: Block 3 폴백 추출), Pydantic Structured Output, `Langfuse` 트레이싱 및 토큰/비용 실측.
- **Phase 3 (DB & UI)**: `docker-compose.yml`(PostgreSQL 16 + `pgvector`), `PostgresMemoryStore` + `PostgresSaver` 체크포인터 전환, `ReadOnlyToolkit` 하이브리드 검색(BM25 + pgvector), [streamlit_app.py](../app/streamlit_app.py) 원문 하이라이트·데모 캐시 모드 고도화.
- **Phase 4 (평가 & 제출)**: 2024~25 N-PX × XBRL 결합으로 규칙 L2 임계값 역추정 보정 → [benchmark.py](../eval/benchmark.py)에서 2026 미국 보수 안건 반대 전수 + 찬성 표본 대상으로 `B0`, `B1`, `B2`, `B2'`, `B3` 평가, 누수 방지(기업명 마스킹·수치 교란 50건), 소거 실험 수행.

---

## Verification Plan

### Automated Tests
```powershell
uv venv --python 3.12
uv pip install -e ".[sec,ui,dev]"
uv run pytest -v tests/
uv run python scripts/run_demo.py
```

### Manual & Live Data Verification
1. **KIC N-PX 연결 정확도 검증 (≥ 95%)**: `uv run python scripts/sync_kic_npx.py --years 2024 2025 2026`
2. **실제 기업 1건 수집 → 승인 전 구간 관통**: `uv run python scripts/run_real_meeting.py --ticker AAPL`
3. **Streamlit 승인 UI 수동 확인**: `uv run streamlit run app/streamlit_app.py`
