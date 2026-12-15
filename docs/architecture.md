# KIC 의결권 직접 행사 지원 Agent (`kic-proxy-agent`) — 시스템 아키텍처 및 기술 설계 문서

> 기준 커밋: `main` (`515bd26`, 2026-12-15) · 모든 구조·스키마·지표는 현재 저장소 코드 및 기록 문서(`README.md`, `docs/decisions.md`, `pyproject.toml`)와 실검증 로그를 근거로 작성했습니다.

---

## 1. 프로젝트 개요 (Overview)

- **프로젝트명 & 한 줄 소개**: **KIC 의결권 직접 행사 지원 Agent (`kic-proxy-agent`)** — 미국 상장사 위임장 설명서(SEC DEF 14A)를 결정론적으로 파싱·검증하고 멀티 역할 AI 에이전트로 교차 분석하여, 사전 Tier로 탐색 예산을 배분하고 조사 신호·하한 기준으로 최종 검토 Tier를 재판정해 담당자가 고위험 안건에만 집중할 수 있게 돕는 스튜어드십 의사결정 지원 시스템.
- **개발 기간 및 인원**: `[작성 필요: 2026.XX ~ 2026.XX]` / 총 2명 (팀 독서삼매경: 김영건·박승호 — 초기 블록 1~5·10·12·13·저장소 / 블록 6~9·11·LLM·검색·평가 분담 후 `PR #245`로 전체 파일 공동 소유 전환)
- **기획 배경 (Problem Statement)**:
  - **기존 방식의 한계**: 수십만~백만 자에 달하는 영문 SEC DEF 14A 공시에서 보수 요약표(SCT), 각주(일회성 보상·조기 귀속·세금 대납 등), 이사 겸직·출석률, 주주제안 반대 논거를 제한된 인력이 주총 시즌에 전수 검토하기 어렵습니다. 반대로 범용 LLM에 공시를 통째로 넣으면(B2 방식) 긴 문서 후반부 누락, 수치 환각, 근거 출처 부재, 비용 폭증이 발생하며, 의결권 대행 자문사 권고에만 의존할 경우 국부펀드 고유 정책(KIC L1 원칙)과의 정합성 확보가 어렵습니다.
  - **기술적·비즈니스적 목표**: (1) 코드 기반 파싱·Inline XBRL 교차 대조·규칙 엔진으로 수치 신뢰성과 재현성을 강제하고, (2) 사전 위험 분류(Tier 1~3)로 일상 안건 조사를 생략해 LLM 비용을 절감하면서 고위험 안건에만 심층 탐색·교차 감사·주총 단위 일관성 점검을 집중하며, (3) Human-in-the-Loop 승인·감사 로그·선례/교훈 메모리를 통해 설명 가능하고 감사 추적이 가능한 의결권 행사 산출물(결재 요약 MD, 대행사 업로드용 CSV, N-PX XML 초안)을 생성합니다.
- **핵심 기능 요약**:
  1. **결정론적 SEC 공시 수집·파싱·XBRL 검증 파이프라인 (Block 1~5)**: 최근 4분기 KIC 13F + N-PX 투표 종목 + 외부 주총 CSV 기반 DEF 14A 감지·SHA-256 무결성 검증·대기열화, 표준 라이브러리 HTML/Inline XBRL/`ImageRef` 파싱(`doc_id` 결정론 부여), XBRL 기반 SCT·이사(1+2단계 이미지/본문 규칙 + 3단계 폴백 훅)·TSR·8-K 5.07 추출 및 품질 게이트, 3계층 규칙(`L1 > L2 > L3`) 사전 Tier·하한(`final_tier_floor`) 산정.
  2. **멀티 역할 자기 수리 AI 조사·교차 감사·주총 종합 (Block 6~11)**: LangGraph 기반 안건 병렬 실행(Planner → Read-Only 하이브리드 검색 Investigator → Drafter → 이종/상위 모델 Auditor 교차 검증·자기 수리 루프 → 조사 결과 기반 최종 Tier 재판정(하한 유지) → 주총 단위 Synthesis 일관성 점검).
  3. **Human-in-the-Loop 승인 워크벤치 및 감사 추적 산출물 (Block 12~13 & Memory)**: LangGraph `interrupt()` 기반 승인 대기·재개, 재조사 지시·담당자 최종 Tier 조정·사유 필수 선례/교훈 확정, 수식 주입 방지 투표 지시 CSV 및 N-PX XML 초안 생성(실제 투표 자동 제출 금지).

---

## 2. 기술 스택 (Tech Stack)

| 계층 | 기술 / 라이브러리 | 선택 근거 (Why) |
|---|---|---|
| **Backend / Core** | Python `>=3.11` (운영·CI `3.12`), `pydantic>=2.7,<3.0`, `pyyaml>=6.0`, 표준 라이브러리 `html.parser`·`urllib.request`·`concurrent.futures` | Pydantic v2 스키마로 전 블록 입출력·체크포인트 직렬화·LLM JSON 검증을 단일 모델로 강제하며, 파서·EDGAR 클라이언트를 표준 라이브러리 중심으로 구현해 외부 네이티브 의존성·CI 설치 리스크를 최소화함. |
| **Data / AI** | `langgraph>=0.2.0`, `langchain-core>=0.3.0`, `anthropic>=0.39.0`, `openai>=1.50.0`, Claude Code CLI(`llm/claude_cli.py`), 내장 하이브리드 검색(`tools/retrieval.py`: BM25 + 문자 3-gram + 선택적 `dense_scorer` RRF) | LangGraph의 조건부 라우팅·체크포인트·`interrupt()`로 자기 수리 루프(재계획·재계산·재작성)와 사람 승인 대기/재개를 상태 머신으로 표현하고, `AgentLLMClient` Protocol로 API(Claude/GPT)·구독 CLI(Sonnet/Opus/Haiku)·Mock을 코드 변경 없이 교체함. |
| **Database / Storage** | `pgvector/pgvector:pg16`, `psycopg[binary]>=3.2.0`, `pgvector>=0.3.0`, `langgraph-checkpoint-postgres>=2.0.0`, 로컬 JSON/JSONL + `FileCheckpointSaver` | `DATABASE_URL` 유무에 따라 Postgres(`PostgresMemoryStore`·`PostgresRunStore`·`PostgresVoteRecordStore`·`PostgresSaver`)와 로컬 JSON/파일 체크포인터로 자동 전환해 DB 없는 테스트·데모와 운영 영속성을 동일 Protocol로 양립함. |
| **UI / Infra / Tools** | `streamlit>=1.68.0`, Docker / Docker Compose, `uv`, `pytest>=8.0.0`, `ruff>=0.6.0`, GitHub Actions (`gitleaks`, `ruff`, `pytest`, `pgvector` 서비스 컨테이너), 선택 extra `langfuse>=2.50.0` | Streamlit으로 Block 12 승인 작업함·읽기 전용 데모 캐시(`data/demo_cache/*.json.gz`)를 단일 Python 코드베이스로 제공하고, Docker Compose + `app/queue_worker.py`(cron) + GitHub Actions CI로 재현 가능한 빌드·보안 검증을 자동화함. |

---

## 3. 시스템 아키텍처 (System Architecture)

### 전체 계층별 아키텍처 흐름도

```mermaid
flowchart TD
    subgraph EXT["External Sources & Clients"]
        SEC["SEC EDGAR API (DEF 14A, DEFA14A, 8-K, 13F, N-PX)"]
        OPENFIGI["OpenFIGI & SEC Tickers (CUSIP -> CIK)"]
        USER["Stewardship Reviewer (Browser / CLI)"]
        CRON["Scheduled Worker (app/queue_worker.py)"]
    end

    subgraph INGEST["Layer 1: Ingest, Parse & Extract (Blocks 1-3, Deterministic Code)"]
        EC["EdgarClient (RateLimiter 10req/s, 3x Retry, SHA-256 Verified Cache)"]
        PQ["ProxyQueue & QueueLock (4Q 13F + N-PX + CSV Feed, Hash Dedup)"]
        PARSE["def14a_parser.py (html.parser, doc_id, Inline XBRL, ImageRef)"]
        EXT3["Extractors (XBRL SCT Anchor + Fallback, Director Image/Bio + Hook, PvP, 8-K)"]
    end

    subgraph GATE["Layer 2: Quality Gate & Pre-Tier Engine (Blocks 4-5, Code)"]
        QG["quality_gate.py (SCT vs XBRL PEO Reconciliation -> Fail = Tier 1 Floor)"]
        TE["RuleEngine & red_flags.py (rules.yaml L1>L2>L3, Pre-Tier Budget & Floor)"]
    end

    subgraph GRAPH["Layer 3: LangGraph Orchestration & AI Engine (Blocks 6-11)"]
        MG["meeting_graph.py (ThreadPoolExecutor Parallel Agenda Subgraphs)"]
        subgraph SUB["agenda_graph.py (Per-Agenda Loop)"]
            PL["Block 6: Planner (Tier Budget & Lesson Injection)"]
            INV["Block 7: Investigator (BM25 + 3-gram/Dense RRF + Chrome/Navbar Filter)"]
            DR["Block 8: Drafter (VoteDraft <=300c Summary, Citation Guard & 1-Sample Replan)"]
            AU["Block 9: Auditor (Cross-Review + YoY Guard + Duplicate-Query Skip + Replan<=2)"]
            FT["Block 10: Finalize Tier (Investigation-Driven Re-Tier + Floors + T3 10%)"]
        end
        SYN["Block 11: Synthesis (Cross-Agenda Contradiction -> Block 9 Recheck)"]
    end

    subgraph LLM["Layer 4: LLM Runtime & Cost Control"]
        RC["RealAgentLLMClient / MockAgentLLMClient (Untrusted XML, Compact Schema & Tables)"]
        CLI["Anthropic / OpenAI API or claude_cli (Sonnet / Opus / Haiku, CostTracker)"]
    end

    subgraph HITL["Layer 5: Human-in-the-Loop & Deliverables (Blocks 12-13)"]
        UI["app/streamlit_app.py (Inbox, Tier 1-3 Cards, Reinvestigate, Override)"]
        APP["Approval & Deliverable (interrupt(), Summary MD, Safe CSV, N-PX XML)"]
    end

    subgraph STORE["Layer 6: Persistence & Caches"]
        PG["PostgreSQL + pgvector (precedents, lessons, audit_logs, runs, vote_records)"]
        LOC["Local Fallback (JSON/JSONL, FileCheckpointSaver, Demo Cache .json.gz)"]
        CACHE["Disk Caches (data/cache/edgar, data/cache/llm)"]
    end

    SEC --> EC
    OPENFIGI --> EC
    CRON --> PQ
    PQ --> EC
    EC <--> CACHE
    EC --> PARSE --> EXT3 --> QG --> TE --> MG
    MG --> PL --> INV --> DR --> AU
    AU -->|"REPLAN_SEARCH (<=2)"| PL
    AU -->|"RECALCULATE / REDRAFT"| DR
    AU -->|"ACCEPT / ESCALATE_TIER1"| FT
    FT --> SYN
    SYN -->|"Contradiction Recheck"| AU
    SYN --> APP
    PL <--> RC
    DR <--> RC
    AU <--> RC
    SYN <--> RC
    RC <--> CLI
    CLI <--> CACHE
    USER <--> UI <--> APP
    MG <--> PG
    APP <--> PG
    MG <--> LOC
    APP <--> LOC
    CRON --> MG
```

### 핵심 설계 의도 (Architecture Decisions)

- **계층 및 모듈 분리 (Separation of Concerns & Protocol DI)**:
  - **Protocol 기반 Stub ↔ Real 교체**: 수집(`SecIngestionProvider`), LLM(`AgentLLMClient`), 메모리(`MemoryStore`), 실행 이력(`RunStore`), 행사 기록(`VoteRecordStore`), SCT 저신뢰 폴백(`CompFallback`), 이사 표 3단계 이미지 폴백(`DirectorImageFallback`, `PR #243`)을 모두 Python `Protocol`로 추상화했습니다. 덕분에 CI·단위 테스트·오프라인 데모는 API 키·SEC 네트워크·DB 없이도 전체 13개 블록을 끝까지 실행할 수 있습니다.
  - **코드 결정 영역과 LLM 추론 영역의 엄격한 경계**: 원문 파싱(Block 2), 수치 추출·XBRL 대조(Block 3~4), 사전 Tier 예산·하한 및 최종 Tier 산정(Block 5·10), 인용 존재 검증 및 수치 일관성 검증(`validate_citations_deterministic`, `check_numeric_consistency`)은 100% 결정론적 코드가 담당합니다. `PR #238` 이후 최종 Tier는 사전 Tier를 단조 상속하지 않고 `PreTierResult.final_tier_floor`(게이트 실패·위임장 경쟁 Tier 1, 범위 밖 안건·표본 오류 유형 Tier 2)에서 시작해 조사 신호(반대 초안·찬반 불일치·감사 실패·확신도 <0.70·선례/대행사 상충·종합 모순)로만 상향하고 하향 시 사유(`retag_tier_change`)를 기록합니다.
  - **책임 경계 기반 패키지 구조**: `ingest/`(공시 수집·파싱·추출), `engine/`(게이트·규칙·승인·기준선), `graph/`(LangGraph 오케스트레이션), `llm/`(프롬프트·클라이언트·런타임·CLI), `tools/`(검색·메모리·수집 파사드), `db/`(Postgres/로컬 영속성·체크포인터), `app/`(Streamlit UI·워커), `eval/`(벤치마크·보정·라벨 채점)로 분리하며, `PR #245`로 폴더별 CI 제한을 해제해 팀 전원 공동 소유로 전환했습니다.

- **성능 및 안정성 (Concurrency, Caching, Fault Tolerance)**:
  - **안건 병렬 실행과 스레드 안전성**: `meeting_graph.node_run_agendas_parallel`은 `ThreadPoolExecutor(max_workers=min(4, len(target_agendas)))`로 주총 내 여러 안건을 병렬 처리합니다. 공유 자원인 `PostgresMemoryStore`·`LocalJsonMemoryStore`·`ResponseCache`·`FileCheckpointSaver`·교훈 생성(`lesson_lock`)은 `threading.Lock`/`RLock`과 임시 파일 `os.replace()` 원자적 쓰기로 동시성 경합을 차단합니다.
  - **SEC Fair Access, 캐시 무결성 및 오프라인 재현성 (`PR #239`)**: `EdgarClient`는 `RateLimiter(10 req/s × 1.1 여유)`·`SEC_USER_AGENT` 형식 강제·허용 호스트 화이트리스트(`sec.gov`)·HTTP `429/5xx` 지수 백오프 3회 재시도·URL SHA-256 디스크 캐시와 함께 `<캐시>-sha256/` 무결성 지문 검증(불일치 시 온라인 재수집, 오프라인 `CacheIntegrityError`)을 적용합니다. `recording_transport`와 `cache_only_transport(--offline)`로 동일 원문 바이트 기반 완전 재현이 가능합니다.
  - **대기열 대상 확장·중복·원문 변조 감지 (`PR #237·#239`)**: `ProxyQueue`는 최근 4분기 13F·KIC N-PX 투표 종목(`npx_targets`)·외부 주총 CSV(`--extra-targets`)를 통합 감지(`2026 N-PX 미국 620사 감지율 74.7% → 87.3%`)하고, 접수번호 + `filing_hash` 이중 검증으로 동일 원문 재공시는 자동 생략(`duplicate_of`), 동일 접수번호 원문 변조는 `SourceChangedError`로 차단(`--accept-new-source`로 명시 승인)합니다. `QueueLock`(`O_EXCL`)과 6시간 초과 `reset_stale()`로 워커 장애를 복구합니다.
  - **LLM 응답 캐시·한도 안전 중단·입력 경량화 및 루프 제어 (`PR #228·#230~#232·#234~#235·#242·#244`)**: `ResponseCache`는 `(model, system, user, temperature, max_tokens)` SHA-256 키로 캐싱해 한도 중단 후 100% 재사용합니다. 표 여백 열 압축(`_compact_table_snippet`), 다중행 목차·15회+ 반복 내비바 필터(`_long_chrome_signature`), 재탐색(`replan_count > 0`) 1샘플 절감, QualityGate XBRL 검증 수치 인정, `engagement_flag` 스키마 규칙 명시, 이미 제공된 근거 재요청 시 재계획 단락(`PR #242`), Drafter 요약 `<=300 chars` Soft 지침(`PR #244`)으로 토큰 낭비와 재탐색·재작성 데드락을 차단했습니다.

---

## 4. 데이터 모델링 / DB 스키마 (Data Modeling)

### 핵심 엔티티 관계도 (PostgreSQL 테이블 + 핵심 도메인 모델)

```mermaid
erDiagram
    RUNS {
        text thread_id PK "GENERATED payload->>thread_id"
        text meeting_ref "GENERATED"
        int run_seq "GENERATED"
        text started_at "GENERATED"
        jsonb payload "RunRecord 전체 직렬화"
    }

    CHECKPOINTS {
        text thread_id PK "LangGraph PostgresSaver"
        text checkpoint_ns PK
        text checkpoint_id PK
        bytea checkpoint "JsonPlusSerializer(schemas allowlist)"
    }

    MEETING_BUNDLE {
        string meeting_id PK
        string cik "10-digit normalized"
        string ticker
        string meeting_date
        string filing_hash "SHA-256 64 hex"
        float kic_holding_weight_bps
        bool is_proxy_contest
    }

    DOCUMENT_CHUNK {
        string doc_id PK "Deterministic SEC/FN ID"
        string section
        int page "0 if unknown"
        string kind "section | table | footnote"
        string text
    }

    AGENDA_ITEM {
        string agenda_id PK
        string proposal_number
        string agenda_type
        string management_rec "Optional"
        float prior_year_support_pct "Optional"
        json extracted_facts
    }

    AGENDA_ANALYSIS_RESULT {
        string agenda_id PK
        int pre_tier "1 | 2 | 3 (Budget)"
        int final_tier "1 | 2 | 3 (Floor-Guarded)"
        int replan_count "0..2"
        bool judgment_deferred
        bool tier3_audit_sampled
        float min_sample_agreement
        bool had_sample_disagreement
        bool had_against_sample
    }

    PRECEDENTS {
        bigserial seq
        text precedent_id PK "GENERATED"
        text company_cik "GENERATED"
        text agenda_type "GENERATED"
        text status "candidate | confirmed | excluded"
        int year "GENERATED"
        jsonb payload "Precedent 모델"
        vector embedding "Optional pgvector"
    }

    LESSONS {
        bigserial seq
        text lesson_id PK "GENERATED"
        text agenda_type "GENERATED"
        bool confirmed "GENERATED"
        jsonb payload "LessonMemory 모델"
        vector embedding "Optional pgvector"
    }

    ESCALATED_AGENDA_TYPES {
        text agenda_type PK "Tier 3 표본 오류 격상 유형"
    }

    AUDIT_LOGS {
        bigserial seq PK
        text meeting_id "GENERATED + INDEX"
        jsonb payload "AuditLogEntry 모델"
    }

    VOTE_RECORDS {
        bigserial seq PK
        text record_key UK "SHA-256 (recorded_at 제외)"
        text meeting_id "GENERATED + INDEX"
        jsonb payload "VoteRecord (N-PX + 사유/근거)"
    }

    RUNS ||--|| CHECKPOINTS : "thread_id로 상태 재개"
    RUNS ||--o| MEETING_BUNDLE : "주총 실행 대상"
    MEETING_BUNDLE ||--|{ DOCUMENT_CHUNK : "contains"
    MEETING_BUNDLE ||--|{ AGENDA_ITEM : "contains"
    AGENDA_ITEM ||--|| AGENDA_ANALYSIS_RESULT : "analyzed_into"
    MEETING_BUNDLE ||--o{ AUDIT_LOGS : "meeting_id 감사 추적"
    MEETING_BUNDLE ||--o{ VOTE_RECORDS : "승인 시 append-only 기록"
    MEETING_BUNDLE ||--o{ PRECEDENTS : "company_cik / agenda_type 참조"
    AGENDA_ITEM }o--o{ LESSONS : "agenda_type 교훈 주입"
    AGENDA_ITEM }o--o| ESCALATED_AGENDA_TYPES : "사전 Tier 최소 2 격상"
```

### 설계 포인트

- **JSONB `payload` + `GENERATED ALWAYS AS ... STORED` 하이브리드 정규화**:
  - `db/postgres_store.py`의 `precedents`, `lessons`, `audit_logs`, `runs`, `vote_records` 테이블은 Pydantic 모델 전체를 `payload JSONB`에 원본 저장하고, 조회·정렬·유니크 제약에 쓰이는 키(`precedent_id`, `company_cik`, `agenda_type`, `status`, `year`, `thread_id`, `meeting_id` 등)만 Postgres Stored Generated Column으로 투영합니다.
  - 이 구조는 (1) Pydantic 스키마에 Optional 필드가 추가돼도 DDL 마이그레이션 없이 하위 호환되며, (2) 원본 JSON과 조회 인덱스 컬럼 간의 불일치가 구조적으로 불가능하고, (3) `LocalJsonMemoryStore`·`LocalJsonRunStore`·`LocalJsonVoteRecordStore`와 완전히 동일한 정렬·조회 의미론을 유지합니다.
- **데이터 성격에 따른 저장소 분리 및 멱등성·인덱싱 전략**:
  - **Append-Only 행사 원장 (`vote_records`)**: 승인 완료된 결정은 수정·삭제 없이 추가만 하며, `recorded_at`을 제외한 전체 결정 내용의 SHA-256(`record_key TEXT UNIQUE`)으로 동일 결정 중복 저장을 차단(`ON CONFLICT DO NOTHING`)하고 변경된 결정만 새 행으로 누적합니다.
  - **감사 로그 (`audit_logs`) & `meeting_id` 인덱스**: Block 1~13의 모든 이벤트를 `BIGSERIAL seq` 순서로 기록하고 `audit_logs_meeting_idx`, `vote_records_meeting_idx` 인덱스로 주총 단위 조회를 가속합니다.
  - **체크포인트 허용 목록 보안 (`file_checkpointer.py`)**: `PostgresSaver`·`FileCheckpointSaver`·`MemorySaver` 모두 `JsonPlusSerializer(allowed_msgpack_modules=...)`에 `kic_proxy_agent.schemas` 소속 `BaseModel`/`Enum`만 명시적으로 등록해 임의 클래스 역직렬화를 차단합니다.
  - **벡터 검색 확장 슬롯 (`pgvector`)**: `PostgresMemoryStore` 초기화 시 `CREATE EXTENSION IF NOT EXISTS vector`가 가능하면 `precedents`·`lessons` 테이블에 `embedding vector` 컬럼을 미리 생성해 두어, 향후 의미 기반 선례/교훈 검색으로 무중단 확장할 수 있습니다.
  - **2단계 접두사 디스크 캐시**: EDGAR 원문(`data/cache/edgar/<sha256[:2]>/<sha256>`)과 LLM 응답(`data/cache/llm/<sha256[:2]>/<sha256>.json`)은 해시 앞 2자리 하위 디렉터리로 샤딩해 대량 파일 시 파일시스템 탐색 저하를 방지합니다.

---

## 5. 핵심 구현 및 트러블슈팅 (Key Features & Troubleshooting)

### 이슈 1: 비정형 SEC DEF 14A HTML·Inline XBRL 결정론 파싱 및 수치 환각 차단

- **문제 (Problem)**:
  - 미국 상장사 DEF 14A HTML은 표준 레이아웃이 없어 `colspan`/`rowspan` 병합 셀, 쪽마다 반복되는 `"Table of Contents"` 링크·꼬리말, 그림(이미지)으로 대체된 위원회 표(예: TMO), 동일 회계연도 복수 PEO 교체(예: AMZN·SNOW), 반올림 정밀도가 명시된 XBRL 사실(예: DKNG `decimals=-5`) 등 예외가 속출했습니다. 특히 TMO 실모델 실행에서는 쪽머리 목차 링크가 본문을 토막 내어 LLM 감사가 근거 부족 재탐색을 반복하는 토큰 폭증이 발생했습니다.
- **해결 (Action)**:
  - `ingest/def14a_parser.py`에서 외부 DOM 라이브러리 없이 표준 `HTMLParser`만으로 `colspan`/`rowspan`을 펼친 `ParsedTable.grid`, 결정론 `doc_id`(`SEC-{KEY}`, `{SEC}-TABLE-{n}`, `FN-{주인}-{마커}`), Inline XBRL(`ix:nonFraction`·`ix:nonNumeric`의 `scale`·`sign`·`contextRef` 차원), `ImageRef` 메타(`PR #243`)를 단일 패스로 파싱했습니다.
  - `ingest/comp_extract.py`·`ingest/agenda_builder.py`·`ingest/director_extract.py`·`engine/quality_gate.py`에서 법정 XBRL `ecd:PeoTotalCompAmt` 값 기반 PEO 행 앵커링(`anchor_peo_rows`), 내용 기반 Year 열·합계 항등식 Total 열·무제목 SCT 표 인정(`PR #240·#241`), 0자 `SEC-PROP-n` 직후 본문 하위 섹션 연결 및 `AMZN` 전 CEO `ecd:PeoName` 간섭 해소(`PR #233`), `ImageRef` 기반 1+2단계 결정론 이사 추출(`Independent` 열 이미지 체크마크·위원회 매트릭스 `alt`/범례 `src`·단일 아이콘 안전 처리·예외형/위원회 보고서 독립성) + 3단계 `DirectorImageFallback` 플러그인 훅(`PR #243`)을 구현했습니다.
  - `PR #208`에서 목차 링크·쪽 꼬리말 제거 및 글머리표 1행 표 본문 병합을 적용했습니다.
- **결과 (Result)**:
  - 사람 검수 정답 라벨 기준 **SCT 보수 추출 15/15(100%)**, **이사 속성(`is_independent`·`is_comp_committee_chair`·`attendance_below_75`) 일치율 `331/369(89.7%) → 347/369(94.0%)`(`PR #243`, +16건 복구·오탐/회귀 0건)**, **학습 표본 Say-on-Pay 품질 게이트 통과 `2025 77→90/98`, `2024 66→77/95`(`PR #240·#241`)**, **평가 106곳 `SAY_ON_PAY` 안건 인식 106/106(100%)**, 잔여 9사 116안건 `empty_src 0/116`(`PR #233`)을 달성했습니다.
  - 청크 정제(#208)만으로 파일럿 15곳 조각 수가 `8,469 → 7,266`, 목차 오분할 섹션이 `464 → 13`으로 감소했고, TMO 실LLM 실행에서 호출 수 `87 → 38회`, 입력 토큰 `614,862 → 300,623(-51%)`, Tier 1 승격 `8 → 2건`으로 개선되었습니다.

### 이슈 2: 하이브리드 근거 검색(BM25 + 문자 3-gram/Dense RRF) 및 다층 환각·인젝션 방어

- **문제 (Problem)**:
  - DEF 14A는 25만~114만 자에 달해 전체 본문을 LLM에 넣을 수 없으며, 단순 앞부분 절단은 CD&A 후반부의 일회성 보상·조기 귀속·주주제안 반대 논거를 유실시킵니다. 또한 공시 원문에 포함된 지시문(Prompt Injection)이나 미조회 문서·없는 규칙 ID 인용 환각, 그리고 여러 안건(예: Proposal 10 vs 11) 간 검색 오염이 발생할 수 있습니다.
- **해결 (Action)**:
  - `tools/retrieval.py`(`ReadOnlyToolkit`)는 **BM25(섹션·각주 제목 `2x`, 하위 `table` 상속 제목 `1x` + 초소형 표 본문 30토큰 미만 시 `avgdl` 하한 적용 + 도메인 동의어 `0.35` 가중) + 문자 3-gram 코사인 유사도 + 선택적 외부 `dense_scorer`를 RRF와 정규화 점수로 융합**합니다. 명시적 각주 번호 앵커(`+0.35`), 안건별 `PROP-n` 범위 가산/감산(`+0.25 / -0.30`), 실질 표 판정(`_is_substantive_table`), 서술형 안건(`SHAREHOLDER_PROPOSAL`·`CHARTER_AMENDMENT`) `prefer_footnotes=False` 분기(`PR #232`), 다중행 목차 표(`PR #230`)·81~350자 15회+ 반복 상단 내비바(`_long_chrome_signature`, 권고·정족수 문구 보호, `PR #231`) 글로벌 크롬 필터를 결합했습니다.
  - `llm/real_client.py`는 서술형 섹션을 도입부 + 리스크/지배구조 키워드 밀집 윈도우 1~2개로 발췌(`_excerpt_section_snippet`, 2,500자; 표·각주는 4,000자)하고, 열 정렬을 유지한 채 공통 빈 여백 열·통화 기호 분리 셀만 압축(`_compact_table_snippet`, `PR #230`)하며, 모든 원문 조각(인용 수리용 `evidence_index` 포함)을 `<untrusted_filing_data doc_id="..." section="...">` 태그로 격리합니다.
  - Drafter 직후 및 Auditor 진입 전 `validate_citations_deterministic()`과 `check_numeric_consistency()` 하드 가드를 코드로 강제하며, `_CLAIM_YOY_RE`가 규칙 임계값 문구(`"YoY 20% 이상"`, `"20% YoY threshold"`)를 오계산으로 오탐하지 않도록 인접 임계값 수식어를 제외했습니다(`PR #234`).
- **결과 (Result)**:
  - 파일럿 15곳 사람 검수 각주 질의 세트에서 **Recall@5 32/32(100%)**를 유지했고, 크롬·내비바·랭킹 보강(`#212·#230·#231·#232`)으로 무스코프 크롬 오염 `24/225 → 0/225`, `MSFT` 반복 상단 내비바 98개 전량 제거(오탐 0건), `MSFT PROP-5/6`·`AMZN PROP-4`·`SNOW PROP-5` 서술 본문 상위 복구, 파일럿 15곳 표 문자 수 `-9.4%`(SCT 표 `-33~58%`)를 달성했습니다.

### 이슈 3: 조사 기반 최종 Tier 재판정, 무손실 토큰 효율화 및 실전 `B3` 감사 루프 안정화

- **문제 (Problem)**:
  - 재진입(`REDRAFT`·Synthesis 재검증·담당자 재조사) 시 이전 패스의 반대·찬반 불일치 신호 유실(#226)과 단조 상향 고정으로 인한 불필요한 검토량 누적 문제가 있었고, 다단계 LLM 호출 시 스키마 장식 키·규칙 메타·26k자 인용 수리 재전송이 토큰을 낭비했습니다.
  - 또한 `MSFT`·`TMO`·`AMD` 무상태 블라인드 `B2'` vs `B3` 실전 실행에서 (1) Auditor가 XBRL 검증된 TSR이 있는데도 원문 PvP HTML 표 미첨부를 이유로 2회 연속 `replan_search` → `Tier 1 100%` 보류 및 건당 `12.5`회 호출 폭주를 일으켰고, (2) `against` 초안의 `engagement_flag=false` 자동 초기화로 `redraft` 3회 데드락이 발생했으며, (3) 감사가 이미 제공된 근거를 재요청해도 불필요한 재계획을 도는 빈틈이 있었습니다.
- **해결 (Action)**:
  - `PR #227·#238`: 재진입 시 초안 신호 3필드(`min_sample_agreement`, `had_sample_disagreement`, `had_against_sample`)를 보존하고, `finalize_tier`를 사전 Tier 상속 대신 `PreTierResult.final_tier_floor`(게이트 실패·위임장 경쟁 Tier 1, 범위 밖·표본 오류 유형 Tier 2)에서 조사 신호로만 재산정(`retag_tier_change`)하도록 전환했습니다.
  - `PR #228·#230·#244`: `_slim_rules_for_llm`, `_compact_json_schema`, 경량 `draft_votes_citation_repair`, `_compact_payload`·`_wrap_evidences` 빈 키 생략, `_compact_table_snippet` 열 압축, `DRAFTER_SYSTEM_PROMPT` `summary` `<=300 chars` Soft 지침을 적용했습니다.
  - `PR #234·#235·#242`: (1) `replan_count > 0` 재탐색 패스 1샘플 절감, (2) `AUDITOR_SYSTEM_PROMPT` XBRL 검증 수치 인정 및 보조 누락 재탐색 억제, (3) `DRAFTER_SYSTEM_PROMPT` `L2-COMP-01` 경계 구간 종합 검토 지침, (4) Drafter·Auditor 양쪽 `against` 초안 `engagement_flag=false` 스키마 규칙 명시, (5) 감사가 이미 제공된 근거를 재요청할 때 로컬 검색으로 신규 문서 0건 확인 시 재계획을 건너뛰는 단락(`PR #242`)을 구현했습니다.
- **결과 (Result)**:
  - 비블라인드 6사 86안건 정상 경로 입력 프롬프트 `-8.6%` / 인용 수리 `-63.4%`(`PR #228`) 및 표 문자 수 `-9.4%`(`PR #230`)를 무손실로 절감했고, 전체 CI(`ruff`, `gitleaks`, `pytest` **922+ passed** + `pgvector`)가 녹색 통과했습니다.
  - 무상태 블라인드 `B2'` vs `B3` 실전 검증 3개 배치(누적 6사: `MSFT·TMO` → `AMD·AAPL` → `SNOW·WELL`)에서 **소요 시간 `53m41s → 15m55s (-70%)`**, **`B3` 평균 호출 `12.5 → 5.5회 (-56%)`**, **`B3` `Tier 1` 비율 `100% → 0%`**, **Auditor 통과율 `0/2 → 2/2 (100%)`**로 개선되었으며, 누적 6사 반대 포착률 **`3/3 (100%)`**·인용 지지율 **`100%`**를 확인했습니다(`PR #238` 실LLM 2사 검증에서도 KIC 반대 `PANW` Tier 1 유지, KIC 찬성 `LLY` Tier 2→3 정상 하향 확인).

---

## 6. 성과 및 향후 고도화 방향 (Retrospective & Future Work)

### 정량적·정성적 성과

- **코드베이스 확인 정량 지표 (`main` `515bd26`, `PR #208·#228·#230~#245` 실측)**:
  - 데이터 매칭·추출·감지·검색: N-PX 안건 매칭 검수 **97/100(97.00%)**, 2026 N-PX 미국 620사 대기열 감지율 **`74.7% → 87.3%`**(`#237`), 평가 106곳 `SAY_ON_PAY` 매칭 **106/106(100%)**, 파일럿 15곳 SCT 보수 추출 **15/15(100%)**, 학습 표본 Say-on-Pay 품질 게이트 통과 **`2025 77→90/98 · 2024 66→77/95`**(`#240·#241`), 파일럿 15곳 이사 속성 일치율 **`89.7% → 94.0%(347/369)`**(`#243`), 각주 검색 Recall@5 **32/32(100%)**, 누수 방지 검증 **누수 0/15**·수치 교란 동기화 **13/13**.
  - 비용·토큰·루프 효율화: 파서 청크 정제(#208)로 TMO 실LLM 입력 토큰 **-51%**, 무손실 프롬프트·스키마·표 압축(`#228·#230`)으로 정상 경로 **-8.6%**·인용 수리 **-63.4%**·표 **-9.4%**(SCT `-33~58%`), 감사·재탐색·`engagement_flag` 보정(`#234·#235`)으로 무상태 블라인드 `B3` 평균 호출 **`12.5 → 5.5회(-56%)`**·`Tier 1` 비율 **`100% → 0%`**·Auditor 통과 **`0/2 → 2/2(100%)`** 달성.
  - 파일럿 실 LLM 검증 진척: 파일럿 15곳 중 **12/15(80%)** 실 LLM 검증 완료(전 안건 데모 캐시 6사 86안건 + 무상태 블라인드 `B2'` vs `B3` 6사 `MSFT·TMO·AMD·AAPL·SNOW·WELL`, 반대 포착률 `3/3=100%`·인용 지지율 `100%`; 잔여 3사 `AMZN·MRVL·MU`).
  - 아키텍처 완성도: 13개 블록 전 구간 실데이터 완주(15/15, `pytest` **922+ passed**), Postgres+pgvector / 로컬 JSON 이중 백엔드, Docker Compose 배포, SHA-256 캐시 무결성·재공시 중복 차단, append-only N-PX 행사 원장 및 XML 초안, CI 자동 검증 구축 완료.
- **최종 본실험 및 외부 평가 성과**:
  - `[작성 필요: 평가 106곳 실 LLM 본실험 B0~B3·B2′ 포착률(목표 >=90%)·사람 검토량(목표 <=60%, Tier 1 <=20%)·B3−B2′ McNemar p-value·소거 4종·비용 절감률 결과]`
  - `[작성 필요: 주장 50건 2인 교차 근거 지지율(목표 >=90%) 및 Cohen's κ 결과]`
  - `[작성 필요: 공모전 심사/수상 결과 및 발표 시연 피드백]`

### 한계점 및 향후 고도화 계획

- **현재 버전의 MVP 트레이드오프 (의도적 단순화)**:
  1. **이종 모델 교차 검토의 단일 벤더 대체**: API 키 없이 Claude 구독 CLI(`LLM_BACKEND=claude_cli`)로 본실험을 수행할 때 GPT 감사를 Claude Opus로 대체해 공급자 다양성이 축소되었습니다(API 경로의 `ModelRole.GPT` 슬롯은 유지됨).
  2. **공시 감지 피드 및 대기열 저장소**: `ProxyQueue`는 4분기 13F·N-PX·외부 CSV(`--extra-targets`)까지 확장(`#237`)됐으나 로컬 JSON + `O_EXCL` 락 파일 구조이며, 실제 수탁은행/대행사 실시간 API 피드(Broadridge 등)와 직접 연결되지는 않았습니다.
  3. **순수 통이미지 표의 Vision 미연결**: `PR #243`의 1+2단계 결정론 규칙으로 `ORCL·PANW·TSLA·TMO`의 이미지 셀·본문 결측 대부분을 해소하고 3단계 `DirectorImageFallback` 훅까지 열어두었으나, 본문 언급 없이 대형 통이미지 1장에만 담긴 정보(예: `TMO` 일부 이사의 독립성·차트 단독 수치)는 현재 기본값(`image_fallback=None`)에서 `None`으로 보류합니다.
  4. **투표 실제 제출 제외 및 가상 대행사 권고**: 보안·통제 원칙(`AGENTS.md`)에 따라 실제 의결권 제출 기능은 구현하지 않고 업로드용 CSV·N-PX XML 초안만 생성하며, 대행사 권고 2차 검증은 샘플 데이터에서만 시연합니다.
- **향후 점진적 고도화 방향**:
  - **확장성 (Scalability)**: `load_target_list` CSV 어댑터를 기관 주총 피드(Broadridge/ISS Webhook·SFTP)로 교체하고, `ProxyQueue`를 Postgres 테이블(`SKIP LOCKED`) 또는 분산 작업 큐로 승격해 수백~수천 개 주총의 동시 처리를 지원합니다.
  - **검색·파싱 고도화**: `PostgresMemoryStore`에 미리 생성된 `pgvector` `embedding` 컬럼과 `ReadOnlyToolkit(dense_scorer=...)` 훅을 연결해 의미 기반 선례/각주 검색을 활성화하고, 1+2단계 후에도 결측이 남는 통이미지 표에 한정해 이미 준비된 `DirectorImageFallback` / `CompFallback` 훅에 소형 Vision 구현체를 주입합니다.
  - **관찰된 미세 엣지 보완**: 1,000% 이상 YoY 천 단위 쉼표 표기(`"3,964.64% YoY"`, `WELL B2'`)에 대한 `_CLAIM_YOY_RE` 매칭 보강 및 익명화 시 일부 성(surname)·비-CEO 임원명 잔존 패턴 마스킹 확대.
  - **장애 대응·관측 가능성 (Resilience & Observability)**: `pyproject.toml`에 정의된 `obs` extra(`langfuse>=2.50.0`)를 `RealAgentLLMClient`에 연결해 블록별 지연 시간·토큰·재계획률·감사 실패 분포를 실시간 추적하고, 멀티 프로바이더(Anthropic + OpenAI) 폴백 라우팅으로 단일 벤더 장애에 대응합니다.
  - **운영 연계 (Platform Integration)**: 실제 대행사 플랫폼 연계 시 현행 CSV 업로드 방식(Stage B)에서 시작해, 대행사 Sandbox/Enterprise API 어댑터 + 이중 결재(Maker-Checker) + Dry-Run 검증 + 멱등성 키(`record_key`)를 갖춘 단계적 연동(Stage A)으로 안전하게 확장할 수 있습니다.
