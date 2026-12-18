# KIC 의결권 직접 행사 지원 Agent — 시스템 아키텍처 및 기술 설계 문서

> 기준: `main` `287f31b` (2026-12-17). 구조·스키마·숫자는 저장소 코드와 기록(`README.md`, `docs/decisions.md`, `docs/log/`, PR 본문)에서 확인한 것만 적었습니다. 확인할 수 없는 항목은 `[작성 필요]`로 남겼습니다.

---

## 1. 프로젝트 개요

**KIC 의결권 직접 행사 지원 Agent (`kic-proxy-agent`)**
미국 상장사의 주총 공시(SEC DEF 14A)를 코드로 정확히 읽고 AI가 교차 검토해서, 담당자가 **위험한 안건에만 시간을 쓰게** 돕는 시스템입니다.

| 항목 | 내용 |
|---|---|
| 개발 기간 | `2026-11-24 ~ 2026-12-17` (진행 중, `docs/log/` 일일 기록 기준 · 최종 제출 2026-12-22 10:00) |
| 인원 | 2명 (팀 독서삼매경: 김영건, 박승호). 처음에는 블록별로 나눠 맡았고, PR #245부터 모든 파일을 함께 관리 |
| 대회 | DACON 국부펀드 KIC AI 에이전트 공모전 |

### 왜 만들었나 (문제)

- **사람이 다 읽기 어렵다.** 공시 한 건이 25만~114만 자입니다. 주총 시즌에 보수표, 각주(일회성 보상·세금 대납 등), 이사 겸직, 주주제안 논거를 적은 인원이 모두 검토하기 어렵습니다.
- **LLM에 통째로 넣으면 틀린다.** 긴 문서의 뒷부분을 놓치고, 숫자를 지어내고, 출처를 대지 못하고, 비용이 큽니다.
- **자문사 권고만 따르면 KIC 기준과 어긋날 수 있다.** 국부펀드 고유 원칙(KIC L1 규칙)에 맞는지 따로 확인해야 합니다.

### 무엇을 목표로 했나

1. **숫자는 코드가 책임진다.** 파싱, XBRL 대조, 규칙 판정은 모두 코드로 해서 같은 입력이면 같은 결과가 나옵니다.
2. **AI는 위험한 곳에만 쓴다.** 안건을 Tier 1~3으로 미리 나눠, 일상 안건은 조사를 생략하고 위험 안건에만 깊은 조사와 교차 감사를 합니다.
3. **사람이 최종 결정하고, 모든 근거가 남는다.** 승인 화면, 감사 로그, 선례·교훈 메모리를 거쳐 결재 요약·투표 지시 CSV·N-PX XML 초안을 만듭니다. **투표 제출은 하지 않습니다.**

### 핵심 기능 3가지

| # | 기능 | 블록 | 하는 일 |
|---|---|---|---|
| 1 | 공시 수집·파싱·검증 | 1~5 | KIC 보유·투표 종목의 새 공시를 감지하고, 원문을 조각(`doc_id`)으로 나누고, 보수·이사·TSR 숫자를 뽑아 XBRL과 대조한 뒤 사전 Tier를 정합니다 |
| 2 | AI 조사·교차 감사 | 6~11 | 안건마다 계획 → 근거 검색 → 초안 → 감사를 돌고, 부족하면 다시 찾습니다(최대 2회). 끝나면 주총 전체에서 안건 간 모순을 점검합니다 |
| 3 | 사람 승인·산출물 | 12~13 | 담당자가 화면에서 승인·재조사·Tier 조정을 하고, 결재 요약·CSV·N-PX XML 초안과 행사 기록을 남깁니다 |

---

## 2. 기술 스택

| 계층 | 쓰는 것 | 고른 이유 |
|---|---|---|
| **Core** | Python 3.12, Pydantic v2, PyYAML, 표준 라이브러리(`html.parser`, `urllib`, `concurrent.futures`) | 모든 블록의 입출력·체크포인트·LLM 응답을 하나의 Pydantic 모델로 검증합니다. 파서와 SEC 클라이언트는 표준 라이브러리로 만들어 설치 문제를 줄였습니다 |
| **AI** | LangGraph, Anthropic(`claude-sonnet-5-5`)·OpenAI SDK, Gemini REST(httpx, 공개 배포판), Claude Code CLI, 자체 하이브리드 검색(BM25 + 문자 3-gram, 선택적 dense) | LangGraph로 "다시 찾기·다시 쓰기" 반복과 사람 승인 대기(`interrupt()`)를 상태 머신으로 표현합니다. LLM은 `AgentLLMClient` 인터페이스 하나로 API·구독 CLI·Mock을 바꿔 끼우며, 한국어 재작성(`korean_text.py`)·실행 관측(`metering.py`)·0원 점검 CLI(`app/llm_mode.py`)를 둡니다 |
| **저장소** | PostgreSQL 16 + pgvector, `langgraph-checkpoint-postgres`, 로컬 JSON/JSONL | `DATABASE_URL`이 있으면 Postgres, 없으면 로컬 파일을 씁니다. 감사 로그는 SHA-256 해시 체인(`audit_chain.py`)과 Postgres 트랜잭션 잠금(`pg_advisory_xact_lock`)으로 변조·분기를 막습니다 |
| **UI·인프라** | Streamlit(메뉴 4개·한국어 초록), Authlib(선택적 OIDC 로그인), Docker Compose, uv, pytest, ruff, GitHub Actions(gitleaks·ruff·pytest) | 승인 화면·역할 분리·Tier 1 2인 결재·알림을 Python 하나로 구성하고, 공시 감지 워커(`app/queue_worker.py`)는 cron으로 돌립니다. CI가 비밀값·형식·1,067개 테스트를 매번 검사합니다 |

---

## 3. 시스템 아키텍처

### 전체 흐름

```mermaid
flowchart TD
    subgraph SRC["① 외부 자료"]
        SEC["SEC EDGAR<br/>DEF 14A · 8-K · 13F · N-PX"]
        MAP["OpenFIGI · SEC 티커 목록<br/>CUSIP → CIK"]
    end

    subgraph ING["② 수집·파싱 (코드, 블록 1~3)"]
        Q["공시 대기열<br/>13F 4분기 + N-PX 종목 + 외부 CSV"]
        EC["EDGAR 클라이언트<br/>초당 10건 제한 · 재시도 · sha256 캐시"]
        P["DEF 14A 파서<br/>섹션·표·각주 → doc_id 조각, Inline XBRL"]
        X["추출기<br/>보수표(SCT) · 이사 · TSR · 8-K 찬성률"]
    end

    subgraph GATE["③ 검증·사전 Tier (코드, 블록 4~5)"]
        QG["품질 게이트<br/>SCT ↔ XBRL CEO 보수 대조"]
        RE["규칙 엔진<br/>rules.yaml L1 > L2 > L3"]
    end

    subgraph AI["④ AI 조사 (LangGraph, 블록 6~11)"]
        PL["6 Planner<br/>검색 계획"]
        INV["7 Investigator<br/>읽기 전용 검색"]
        DR["8 Drafter<br/>투표 초안 + 인용"]
        AU["9 Auditor<br/>교차 감사"]
        FT["10 최종 Tier<br/>조사 신호 + 하한"]
        SY["11 Synthesis<br/>안건 간 모순 점검"]
    end

    subgraph HUM["⑤ 사람·산출물 (블록 12~13)"]
        UI["Streamlit 작업함<br/>승인 · 재조사 · Tier 조정"]
        OUT["결재 요약 MD · 투표 지시 CSV<br/>N-PX XML 초안 (제출 안 함)"]
    end

    subgraph DB["⑥ 저장소"]
        PG["PostgreSQL + pgvector<br/>선례 · 교훈 · 감사 로그 · 실행 · 행사 기록"]
        FS["로컬 대체 · 디스크 캐시<br/>JSON · 체크포인트 · EDGAR/LLM 캐시"]
    end

    SEC --> EC
    MAP --> Q
    Q --> EC --> P --> X --> QG --> RE --> PL
    PL --> INV --> DR --> AU
    AU -- "근거 부족: 다시 찾기 (최대 2회)" --> PL
    AU -- "숫자·문장 수정" --> DR
    AU -- "통과 또는 보류" --> FT --> SY
    SY -- "모순 발견: 재감사" --> AU
    SY --> UI --> OUT
    AI <--> PG
    OUT --> PG
    EC <--> FS
```

### 설계 의도

**1) 코드가 할 일과 AI가 할 일을 나눴다**

| 코드가 한다 (항상 같은 결과) | AI가 한다 (판단) |
|---|---|
| 원문 파싱, 숫자 추출, XBRL 대조 | 무엇을 더 찾아볼지 계획 |
| 사전 Tier·최종 Tier 계산, 하한 적용 | 투표 초안과 논거 작성 |
| 인용한 문서가 실제로 있는지, 숫자가 원문과 맞는지 검사 | 초안이 근거에 맞는지 감사 |

- 최종 Tier는 사전 Tier를 그대로 물려받지 않습니다(PR #238). 조사에서 위험 신호(반대 초안, 찬반 불일치, 감사 실패, 확신도 0.70 미만, 선례와 상충 등)가 나올 때만 올라가고, 신호가 없으면 내려가며 사유를 남깁니다.
- 내려가도 넘을 수 없는 하한이 있습니다. 품질 게이트 실패·위임장 경쟁은 Tier 1, 범위 밖 안건은 Tier 2입니다.

**2) 인터페이스(Protocol)로 가짜와 진짜를 바꿔 끼운다**

공시 수집, LLM, 메모리, 실행 기록, 행사 기록을 모두 인터페이스로 정의했습니다. 덕분에 CI와 단위 테스트는 API 키·SEC 네트워크·DB 없이 13개 블록을 끝까지 돌립니다.

**3) 패키지는 책임별로 나눴다**

`ingest/`(수집·파싱·추출) · `engine/`(게이트·규칙·승인) · `graph/`(LangGraph) · `llm/`(프롬프트·클라이언트) · `tools/`(검색·메모리) · `db/`(저장소) · `app/`(화면·워커) · `eval/`(평가)

**4) 성능과 안정성**

| 문제 | 대응 | 위치 |
|---|---|---|
| 안건이 많아 느리다 | 주총 안의 안건을 최대 4개씩 병렬로 처리. 공유 저장소는 잠금과 원자적 파일 쓰기로 보호 | `graph/meeting_graph.py` |
| SEC 접속 제한 | 초당 10건 제한, 429·5xx는 3회까지 재시도, `sec.gov`만 허용 | `ingest/edgar_client.py` |
| 캐시가 깨지거나 바뀌었는지 모름 | 받은 원문마다 sha256 지문을 저장하고 읽을 때 대조. 불일치하면 다시 받거나 오프라인에서는 오류 (PR #239) | `ingest/edgar_client.py` |
| 같은 공시가 다시 올라옴 | 접수번호와 원문 해시를 함께 봐서 같은 내용 재공시는 건너뛰고, 같은 번호인데 내용이 바뀌면 멈춤 (PR #239) | `ingest/proxy_queue.py` |
| LLM 비용·한도·모델 변경 | 같은 요청은 캐시로 재사용, 한도에 걸리면 안전하게 멈춤. API는 Sonnet 5.5(`thinking="between_tools"`, `effort="low"`, `stop_reason` 차단)와 `app/llm_mode.py` 0원 점검 CLI 지원 (PR #272) | `llm/runtime.py`, `app/llm_mode.py` |
| 헛도는 재검색 | 감사가 이미 받은 근거를 다시 달라고 하면 LLM 없이 먼저 검색해 보고, 새 문서가 없으면 재검색을 건너뜀 (PR #242) | `graph/agenda_graph.py` |
| 감사 로그 변조·동시성·권한 통제 | SHA-256 해시 체인 + Postgres `pg_advisory_xact_lock`, 역할 분리(`approver`·`author`·`viewer`), Tier 1 2인 결재, 선택적 OIDC 로그인·이메일 대조, 승인 대기 알림 (PR #251~#256, #269) | `engine/audit_chain.py`, `engine/approval.py`, `engine/notify.py`, `app/streamlit_app.py` |

---

## 4. 데이터 모델

### 엔티티 관계도

```mermaid
erDiagram
    MEETING_BUNDLE ||--|{ DOCUMENT_CHUNK : "원문 조각"
    MEETING_BUNDLE ||--|{ AGENDA_ITEM : "안건"
    AGENDA_ITEM ||--|| AGENDA_ANALYSIS_RESULT : "분석 결과"
    RUNS ||--|| CHECKPOINTS : "thread_id로 이어서 실행"
    RUNS }o--|| MEETING_BUNDLE : "실행 대상"
    MEETING_BUNDLE ||--o{ AUDIT_LOGS : "감사 로그"
    MEETING_BUNDLE ||--o{ VOTE_RECORDS : "승인된 결정 (추가만)"
    MEETING_BUNDLE ||--o{ PRECEDENTS : "회사·안건 유형별 선례"
    AGENDA_ITEM }o--o{ LESSONS : "안건 유형별 교훈"

    MEETING_BUNDLE {
        string meeting_id PK
        string cik "10자리"
        string ticker
        string meeting_date
        string filing_hash "원문 sha256"
        bool is_proxy_contest
    }
    DOCUMENT_CHUNK {
        string doc_id PK "예: SEC-SCT-TABLE-1"
        string section
        string kind "section, table, footnote"
        string text
    }
    AGENDA_ITEM {
        string agenda_id PK
        string agenda_type "say_on_pay, director_election ..."
        float prior_year_support_pct "작년 찬성률"
        json extracted_facts "보수·TSR 등 추출값"
    }
    AGENDA_ANALYSIS_RESULT {
        int pre_tier "탐색 예산용"
        int final_tier "하한 적용"
        int replan_count "0~2"
        bool judgment_deferred "보류"
    }
    RUNS {
        text thread_id PK
        jsonb payload
    }
    CHECKPOINTS {
        text thread_id PK
        bytea checkpoint
    }
    PRECEDENTS {
        text precedent_id PK
        text company_cik
        text status "candidate, confirmed, excluded"
        jsonb payload
        vector embedding "선택"
    }
    LESSONS {
        text lesson_id PK
        bool confirmed
        jsonb payload
    }
    AUDIT_LOGS {
        bigserial seq PK
        text meeting_id
        jsonb payload
    }
    VOTE_RECORDS {
        bigserial seq PK
        text record_key UK "결정 내용 sha256"
        text meeting_id
        jsonb payload "N-PX 칸 + 사유·근거"
    }
```

`MEETING_BUNDLE`, `DOCUMENT_CHUNK`, `AGENDA_ITEM`, `AGENDA_ANALYSIS_RESULT`는 Pydantic 모델(`schemas.py`)이고, 나머지는 Postgres 테이블(`db/postgres_store.py`, LangGraph 체크포인트)입니다.

### 설계 포인트

- **원본은 JSONB 한 칸, 조회용 칸은 자동 생성.** 각 테이블은 Pydantic 모델 전체를 `payload JSONB`에 넣고, 조회·정렬에 쓰는 키(`precedent_id`, `company_cik`, `meeting_id` 등)만 `GENERATED ALWAYS AS ... STORED` 칸으로 뽑습니다.
  - 모델에 선택 필드가 늘어도 DDL을 바꿀 필요가 없습니다.
  - 원본과 조회 칸이 어긋날 수 없습니다.
  - 로컬 JSON 저장소와 조회 결과가 같습니다.
- **행사 기록은 추가만 한다.** 승인된 결정은 고치거나 지우지 않습니다. 결정 내용의 sha256(`record_key`, 기록 시각 제외)이 같으면 저장하지 않고, 바뀐 결정만 새 줄로 쌓습니다.
- **감사 로그는 순서대로, 주총별로 찾는다.** 모든 블록의 사건을 순번(`seq`)대로 쌓고 `meeting_id` 인덱스로 주총 단위로 조회합니다.
- **체크포인트는 허용한 클래스만 복원한다.** `schemas.py`의 모델·Enum만 역직렬화를 허용해 임의 객체 복원을 막습니다.
- **벡터 칸은 미리 만들어 뒀다.** pgvector를 쓸 수 있으면 선례·교훈 테이블에 `embedding` 칸을 만들어, 나중에 의미 기반 검색을 붙일 자리를 둡니다.
- **캐시는 해시 앞 2글자로 폴더를 나눈다.** EDGAR 원문과 LLM 응답 캐시가 많아져도 한 폴더에 몰리지 않습니다.

---

## 5. 핵심 구현과 문제 해결

### 이슈 1. 정해진 형식이 없는 공시를 코드로 정확히 읽기

**문제**
- 회사마다 HTML 모양이 다릅니다. 병합 셀, 쪽마다 반복되는 목차 링크, 그림으로 된 위원회 표, 한 해에 CEO가 둘인 회사, 반올림한 XBRL 값 등 예외가 많습니다.
- 목차 링크가 본문을 잘게 쪼개서, TMO 실제 실행에서는 감사가 "근거 부족"으로 재검색을 반복하며 토큰이 크게 늘었습니다.
- 보수표에서 CEO 행을 이름 규칙으로 찾다 보니 약칭·오타·결산 연도 표기 같은 변형마다 규칙을 덧붙여야 했습니다.

**해결**
- **파서** (`ingest/def14a_parser.py`): 외부 라이브러리 없이 병합 셀을 펼친 격자, 항상 같은 `doc_id`, Inline XBRL 값, 그림 정보(`ImageRef`)를 한 번에 읽습니다. 목차 링크·쪽 꼬리말은 지웁니다(PR #208).
- **CEO 행은 이름이 아니라 값으로 찾는다** (`ingest/comp_extract.py`, PR #240): XBRL의 CEO 총보수(`ecd:PeoTotalCompAmt`)와 Total이 맞는 행을 고릅니다. 이 값은 규정상 보수표 Total과 같아야 해서 회사가 바꿀 수 없는 기준입니다.
- **열은 머리말 단어가 아니라 내용으로 정한다** (PR #241): 값이 모두 연도인 열이 Year, 구성 항목 합계와 맞는 열이 Total입니다. 제목 없는 보수표는 XBRL 값과 맞을 때만 인정합니다.
- **이사 정보** (`ingest/director_extract.py`, PR #243): 그림 체크 표시·범례·본문 문장으로 독립성과 위원장을 읽고, 그래도 남는 경우를 위해 그림 판독 플러그인 자리(`DirectorImageFallback`)를 열어 뒀습니다.

**결과**

| 지표 | 결과 |
|---|---|
| 파일럿 15곳 보수 추출 (사람 검수) | 15/15 |
| 보수표 품질 게이트 통과 (학습 표본) | 2025 **77 → 90**/98, 2024 **66 → 77**/95, 기존 통과 회사 값 변화 0건 |
| 이사 속성 일치율 | 331/369 (89.7%) → **347/369 (94.0%)** |
| 평가 106곳 Say-on-Pay 안건 인식 | 106/106 |
| 목차 오분할 섹션 (파일럿 15곳) | 464 → **13** |
| TMO 실제 실행 | LLM 호출 87 → **38회**, 입력 토큰 **-51%** |

### 이슈 2. 긴 공시에서 맞는 근거만 찾고, 지어낸 인용을 막기

**문제**
- 공시가 너무 길어 통째로 넣을 수 없고, 앞부분만 자르면 뒤쪽의 일회성 보상·주주제안 논거를 놓칩니다.
- 공시 안의 지시문(프롬프트 인젝션), 없는 문서 인용, 다른 안건 내용이 섞이는 문제가 생길 수 있습니다.

**해결**
- **하이브리드 검색** (`tools/retrieval.py`): BM25와 문자 3-gram 유사도를 순위 융합(RRF)합니다. 제목 가중치, 도메인 동의어, 각주 번호 직접 연결, 안건 번호 범위 가산·감산을 더했습니다.
- **잡음 제거:** 여러 줄 목차 표, 15번 넘게 반복되는 상단 메뉴는 검색 대상에서 뺍니다(PR #230, #231).
- **원문은 격리해서 넣는다** (`llm/real_client.py`): 모든 원문 조각을 `<untrusted_filing_data>` 태그로 감싸 지시문으로 읽히지 않게 합니다. 긴 섹션은 핵심 구간만, 표는 빈 열을 줄여 넣습니다.
- **코드가 마지막에 검사한다:** 초안 직후와 감사 전에 "인용한 문서가 실제로 있는가", "숫자가 원문과 맞는가"를 코드로 확인합니다(`validate_citations_deterministic`, `check_numeric_consistency`).

**결과**

| 지표 | 결과 |
|---|---|
| 각주 질의 Recall@5 (파일럿 15곳, 사람 검수) | 32/32 |
| 검색 결과의 목차·메뉴 오염 | 24/225 → **0/225** |
| MSFT 반복 상단 메뉴 | 98개 모두 제거, 오탐 0 |
| 표 문자 수 (파일럿 15곳) | **-9.4%** (보수표 -33~58%) |

### 이슈 3. 조사 결과로 Tier를 다시 정하고, LLM 반복 낭비 줄이기

**문제**
- 사전 Tier를 그대로 물려받아 Say-on-Pay 대부분이 Tier 1·2로 남았습니다. 그래서 검토량이 줄지 않았습니다.
- 실제 실행에서 감사가 이미 XBRL로 확인된 숫자를 원문 표가 없다며 두 번 연속 재검색을 요구해 Tier 1이 100%가 됐습니다. 안건당 호출도 12.5회까지 늘었습니다.
- 반대 초안의 `engagement_flag`가 자동으로 꺼져 재작성이 3번 반복되는 교착이 있었습니다.

**해결**
- **Tier 재판정** (PR #227, #238): 최종 Tier는 하한에서 시작해 조사 신호로만 올립니다. 재진입해도 이전 초안 신호(찬반 불일치·반대 초안·합의도)를 잃지 않게 보존합니다.
- **감사·초안 프롬프트 보정** (PR #234, #235): XBRL로 확인된 숫자는 인정하고, `engagement_flag` 규칙을 양쪽 프롬프트에 명시했습니다. 재검색 패스는 초안 샘플을 1개로 줄였습니다.
- **입력 줄이기** (PR #228, #230, #244): 규칙 메타·스키마 장식을 빼고, 인용 수리 요청을 가볍게 하고, 요약은 공백 포함 300자 이내로 안내합니다.
- **헛도는 재검색 막기** (PR #242): 실제 LLM 감사 기록을 보니 "근거 없음" 재요청의 88%(28/32)가 이미 받은 문서였습니다. 재검색 전에 LLM 없이 검색해 보고 새 문서가 없으면 건너뜁니다.

**결과**

| 지표 | 결과 |
|---|---|
| B3 안건당 평균 LLM 호출 (블라인드 실행 6곳) | 12.5 → **5.5회 (-56%)** |
| B3 Tier 1 비율 | 100% → **0%** |
| 감사 통과 | 0/2 → **2/2** |
| 소요 시간 | 53분 41초 → **15분 55초 (-70%)** |
| 정상 경로 입력 / 인용 수리 입력 (6곳 86안건) | **-8.6%** / **-63.4%** |
| 반대 포착 / 인용 지지 (6곳 누적) | 3/3 / 100% |
| 실제 LLM 2곳 Tier 재판정 | KIC 반대 PANW는 Tier 1 유지, KIC 찬성 LLY는 Tier 2 → 3으로 하향 |

---

## 6. 성과와 앞으로의 방향

### 성과

**확인된 숫자** (위 표 외)

| 지표 | 결과 |
|---|---|
| N-PX 안건 매칭 (사람 검수 100건) | 97/100 |
| 2026 N-PX 미국 620사 공시 감지율 | 74.7% → **87.3%** (PR #237) |
| 누수 방지 검증 / 수치 교란 동기화 | 누수 0/15 (임원 단독 성 마스킹·대칭 감사 포함, PR #247) / 13/13 |
| 파일럿 15곳 실제 LLM 검증 및 배포 번들 | 15/15 완주 (마지막 3곳 AMZN·MRVL·MU 2026-12-16, PR #258), 배포 웹 실제 번들 **9곳** (`1.63 MB`, 한국어 100%, PR #259·#271) |
| 13개 블록 실데이터 완주 · 자동 검증 | 15/15, CI(`ruff`·`gitleaks`·`pytest` **1,067 passed**) 통과 |

**아직 없는 숫자**
- `[작성 필요: 평가 106곳 본실험 B0~B3·B2′ 반대 포착률(목표 90% 이상), 사람 검토량(목표 60% 이하, Tier 1 20% 이하), B3 vs B2′ McNemar p-value, 소거 실험 4종, 비용 절감률]`
- `[작성 필요: 주장 50건 2인 교차 근거 지지율(목표 90% 이상)과 Cohen's κ]`
- `[작성 필요: 공모전 심사·수상 결과와 시연 피드백]`

### 일부러 단순하게 둔 것 (MVP 범위)

| 항목 | 지금 | 이유 |
|---|---|---|
| 교차 감사 모델 | 구독 CLI로 돌릴 때는 GPT 감사를 Claude Opus로 대신함 (API 경로에는 GPT 자리 유지) | API 키 없이 실험하기 위해 |
| 배포판 모델 | 공개 배포판(2026-12-18~)은 `LLM_BACKEND=gemini`로 초안·계획·종합 `gemini-4-neon`, 감사 `gemini-4-carbon`, 추출 `gemini-3.5-flash-lite`를 씀. 코드 기본은 꺼짐 | OpenAI 결제가 안 돼 키 하나로 세 역할을 돌림. 초안과 감사가 같은 회사 모델이라 이종 교차 검토가 약해짐 |
| 공시 감지 | 13F·N-PX·외부 CSV를 로컬 JSON 대기열과 잠금 파일로 처리 | 대행사 실시간 피드와는 아직 연결하지 않음 |
| 통이미지 표 | 본문 언급 없이 그림 한 장에만 있는 정보는 `None`으로 보류 | 그림 판독 플러그인 자리만 열어 둠 |
| 투표 제출 | 하지 않음. CSV와 N-PX XML 초안만 만듦 | 제출 책임은 사람에게 있어야 하고, 대행사 업로드 양식은 공개돼 있지 않음 |

### 앞으로 할 것

- **확장성:** 대상 CSV를 기관 주총 피드로 바꾸고, 대기열을 Postgres 테이블(`SKIP LOCKED`)이나 작업 큐로 옮겨 수천 건을 동시에 처리합니다.
- **검색·파싱:** 미리 만든 pgvector 칸과 검색기의 `dense_scorer` 자리를 연결해 의미 기반 검색을 켭니다. 표 구조 롱테일은 XBRL 일치와 합계 항등식으로 검증한다는 조건을 걸고 AI 보조 추출(`CompFallback`)과 그림 판독(`DirectorImageFallback`)을 붙입니다.
- **관측:** 준비된 `langfuse` 옵션을 연결해 블록별 지연·토큰·재검색률·감사 실패를 실시간으로 봅니다. 공급자 장애에 대비해 Anthropic·OpenAI 사이에 전환 경로를 둡니다.
- **운영 연계:** KIC가 쓰는 대행사 플랫폼의 업로드 양식을 받으면 투표 지시 CSV를 그 형식으로 내보냅니다. 업로드와 제출은 계속 사람이 하고, 이중 결재와 사전 검증(dry-run)을 붙입니다.
