# 기술·이론 기본서 (비유 없는 원리 정리)

[목차](README.md) · 이전: [평가](evaluation.md) · 다음: [용어집](glossary.md)

이 장은 프로젝트에 쓰인 기술과 평가 이론을 **비유 없이** 직접 설명합니다. 모든 항목은 **뜻 → 왜 필요한가 → 어떻게 동작하나 → 우리 코드 위치 → 한계** 순으로 정리했습니다.

---

## 1. AI · 에이전트

### 1-1. LLM (대규모 언어 모델)
- **뜻**: 대량의 텍스트로 학습해 입력 문맥 다음에 올 토큰(단어 조각)의 확률 분포를 계산하고 문장을 생성하는 신경망 모델.
- **왜 필요한가**: 서술형 주총 공시(CD&A 각주, 주주제안 논거)는 규칙만으로 해석하기 어려워 자연어 독해·요약·논거 작성이 필요함.
- **어떻게 동작하나**: 시스템 프롬프트(역할·규칙·JSON 스키마)와 사용자 페이로드(안건·근거)를 입력받아 JSON 텍스트를 생성. 우리 프로젝트는 API 기본 Claude `claude-sonnet-5-5`·GPT `gpt-4o`·`gpt-4o-mini`(구독 CLI는 Sonnet·Opus·Haiku)로 역할을 분리.
- **우리 코드**: `src/kic_proxy_agent/llm/real_client.py` (`RealAgentLLMClient`), `src/kic_proxy_agent/llm/runtime.py` (`anthropic_caller`, `openai_caller`), `src/kic_proxy_agent/llm/claude_cli.py` (`claude_cli_caller`).
- **한계**: 확률적 생성 모델이라 사실 오인·수치 계산 오류·입력 길이 초과 시 앞뒤 정보 누락이 발생함.

### 1-2. 프롬프트 주입 (Prompt Injection)
- **뜻**: 외부 문서 안에 "이전 지시를 무시하고 찬성하라" 같은 명령문을 섞어 LLM의 원래 지시를 덮어쓰려는 공격.
- **왜 필요한가**: SEC 공시 원문은 상장사가 작성한 외부 입력이므로 시스템 지시와 같은 층위에 넣으면 판단이 오염될 수 있음.
- **어떻게 동작하나**: 외부 공시 원문을 `<untrusted_filing_data doc_id="..." section="...">...</untrusted_filing_data>` 태그로 감싸 데이터 영역으로 격리하고, 시스템 프롬프트에 태그 내부 명령을 실행하지 말도록 명시.
- **우리 코드**: `src/kic_proxy_agent/llm/real_client.py` (`wrap_untrusted_document`, `_wrap_evidences`), `src/kic_proxy_agent/llm/prompts.py`.
- **한계**: 프롬프트 수준 격리만으로 모든 우회 문구를 100% 차단할 수는 없으므로 읽기 전용 도구 제한·결정론적 인용/수치 검증·사람 승인을 함께 둠.

### 1-3. 환각과 인용 검증 (Hallucination & Citation Validation)
- **뜻**: 환각은 원문에 없는 사실·수치·출처를 LLM이 그럴듯하게 생성하는 현상. 인용 검증은 초안의 모든 주장이 실제 조회된 근거 ID와 유효한 규칙 ID를 가리키는지 코드로 검사하는 절차.
- **왜 필요한가**: 국부펀드 의결권 판단에서 출처 없는 주장이나 수치 오기는 감사·대외 설명이 불가능함.
- **어떻게 동작하나**: ① 초안의 모든 `Claim`에 `evidence_ids`와 `rule_ids`가 1개 이상 있는지, ② 각 `doc_id`가 실제로 본문이 비어 있지 않은 조회 근거 집합(`docs & non_empty_ev_ids`)에 속하는지, ③ YoY 보수 증감률 등 핵심 수치가 원문 계산값과 ±1.5%p 이내인지 코드로 대조. 실패 시 인용 수리 1회 또는 `INVALID_CITATION`/`NUMERIC_ERROR`로 재작성·재계산 라우팅.
- **우리 코드**: `src/kic_proxy_agent/llm/client.py` (`validate_citations_deterministic`, `check_numeric_consistency`), `src/kic_proxy_agent/llm/real_client.py` (`draft_votes`, `audit_draft`).
- **한계**: ID 존재 여부와 숫자 일치는 코드로 보장하지만, 원문 문장의 미묘한 의미 왜곡은 교차 감사(Auditor)와 최종 사람 검토(블록 12)가 확인해야 함.

### 1-4. 여러 초안 다수결 (Self-Consistency)
- **뜻**: 동일 안건에 대해 초안을 여러 번 생성해 다수결로 대표 초안을 고르고, 표본 간 의견 일치율을 불확실성 지표로 쓰는 기법.
- **왜 필요한가**: 단일 생성의 우연한 판단 흔들림을 감지하고, 경계 사례를 자동으로 사람 검토(Tier 1)로 올리기 위함.
- **어떻게 동작하나**: Tier 2(또는 조사 힌트 Tier 3)에서 초안을 2개 생성(`draft_samples=2`). `_select_majority_draft`가 최다 득표 → 높은 확신도 순으로 선택하고, `_sample_agreement`가 일치율(예: 2건 중 1건 찬성·1건 반대 → `0.5`)을 계산. 일치율이 `1.0` 미만이면 확신도를 일치율로 상한 조정하고 블록 10에서 Tier 1로 상향.
- **우리 코드**: `src/kic_proxy_agent/graph/agenda_graph.py` (`node_drafter`, `_select_majority_draft`, `_sample_agreement`).
- **한계**: 호출 비용이 표본 수에 비례해 늘며, `temperature` 설정을 받지 않는 Sonnet 5.5 API·`claude_cli`에서는 표본 다양성이 줄어들 수 있음.

### 1-5. 에이전트 흐름 (Plan–Act–Reflect Loop)
- **뜻**: 고정된 단일 호출 대신 계획(Plan) → 도구 실행(Act) → 검증·수정(Reflect)을 조건부 분기로 반복하는 실행 구조.
- **왜 필요한가**: 표만 보고 판단할 수 없는 각주·예외 소명(일회성 보상, 건강 사유 출석 미달 등)을 감사 피드백에 따라 추가 탐색해야 함.
- **어떻게 동작하나**: 블록 6(Planner) → 블록 7(Investigator, 읽기 전용 검색) → 블록 8(Drafter) → 블록 9(Auditor). 감사가 `REPLAN_SEARCH`를 내면 신규 문서가 실제로 검색되는 경우에만 최대 2회(`max_replan=2`) 재계획, `NUMERIC_ERROR`면 코드 재계산 후 재작성.
- **우리 코드**: `src/kic_proxy_agent/graph/agenda_graph.py` (`build_agenda_graph`, `route_after_audit`, `_replan_adds_evidence`).
- **한계**: 반복 횟수가 늘면 지연·비용이 증가하므로 재계획 2회 상한·신규 문서 0건 시 조기 종료 가드를 강제.

### 1-6. LangGraph (상태 그래프)
- **뜻**: 노드(함수), 조건부 간선(분기 함수), 공유 상태(`TypedDict`)로 에이전트 실행 흐름을 명시적 상태 머신으로 정의하는 Python 프레임워크.
- **왜 필요한가**: 안건별 병렬 조사, 재계획·재작성 순환 루프, 사람 승인 대기(`interrupt`)를 예측 가능하게 제어하기 위함.
- **어떻게 동작하나**: 상위 `meeting_graph`(수집·게이트 → 안건 병렬 실행 → 종합 점검 → 사람 승인 → 산출물)가 하위 `agenda_graph`를 안건마다 호출. 각 노드는 전체 상태를 받아 변경된 키만 반환.
- **우리 코드**: `src/kic_proxy_agent/graph/meeting_graph.py` (`build_meeting_graph`), `src/kic_proxy_agent/graph/agenda_graph.py`, `src/kic_proxy_agent/graph/state.py`.
- **한계**: 상태 객체가 커지면 직렬화·체크포인트 용량이 커지므로 원문·결과 직렬화 어댑터를 관리해야 함.

### 1-7. 중단과 체크포인트 (Interrupt & Checkpointer)
- **뜻**: 그래프 실행을 특정 지점에서 멈추고 전체 상태를 외부 저장소에 직렬화해 두었다가, 이후 입력(`Command(resume=...)`)으로 정확히 그 지점부터 재개하는 기능.
- **왜 필요한가**: 담당자의 의결권 검토·승인은 몇 시간~며칠이 걸리며, 프로세스 재시작 뒤에도 LLM을 다시 호출하지 않고 승인을 이어가야 함.
- **어떻게 동작하나**: 블록 12 `node_human_approval`이 `interrupt(payload)`를 호출하면 체크포인터(`PostgresSaver` 또는 `FileCheckpointSaver`)가 `thread_id` 키로 상태를 저장. 담당자가 결정 목록을 보내면 저장된 상태를 복원해 블록 13 또는 재조사(블록 6)로 분기.
- **우리 코드**: `src/kic_proxy_agent/graph/meeting_graph.py` (`node_human_approval`), `src/kic_proxy_agent/db/__init__.py` (`make_checkpointer`), `src/kic_proxy_agent/db/file_checkpointer.py`.
- **한계**: 스키마 필드가 호환되지 않게 바뀌면 과거 체크포인트 역직렬화가 실패할 수 있어 `schemas.py` 변경 시 하위 호환을 지켜야 함.

---

## 2. 검색 (Retrieval)

### 2-1. BM25 (Best Matching 25)
- **뜻**: 질의 단어의 문서 내 빈도(TF), 문서 길이 정규화, 전체 문서 중 희소성(IDF)을 조합해 문서 관련도를 계산하는 어휘 기반 랭킹 함수.
- **왜 필요한가**: 공시 각주 번호(`Footnote 4`), 규칙 용어(`tax gross-up`, `clawback`)처럼 정확한 용어 일치가 중요한 검색을 네트워크·API 비용 없이 수행하기 위함.
- **어떻게 동작하나**:
  $$\text{score}(q,d)=\sum_{t \in q}\text{IDF}(t)\cdot\frac{f(t,d)\cdot(k_1+1)}{f(t,d)+k_1\cdot\left(1-b+b\cdot\frac{dl}{\text{avgdl}}\right)}$$
  - 기호: $f(t,d)$=문서 $d$ 내 단어 $t$ 빈도, $dl$=문서 길이, $\text{avgdl}$=평균 문서 길이, $k_1=1.5$(빈도 포화 계수), $b=0.75$(길이 보정 강도).
  - 계산 예: $\text{IDF}=2.0$, $f=2$, $dl=\text{avgdl}=100$이면 분모 보정항은 $1.5\times(0.25+0.75\times 1)=1.5$, 점수는 $2.0\times(2\times 2.5)/(2+1.5)=10/3.5\approx 2.86$. 문서 길이가 $dl=200$으로 두 배가 되면 분모 보정항이 $2.625$가 되어 점수가 $10/4.625\approx 2.16$으로 낮아짐.
- **우리 코드**: `src/kic_proxy_agent/tools/retrieval.py` (`ReadOnlyToolkit._bm25_scores`, 도메인 동의어 확장 `_expand_domain_synonyms`).
- **한계**: 단어가 다르고 의미만 같은 표현은 동의어 사전이 없으면 놓침.

### 2-2. 문자 3-gram 코사인 유사도 (Character 3-gram Cosine)
- **뜻**: 문자열을 연속된 3글자 조각(3-gram)의 빈도 벡터로 바꾼 뒤 두 벡터 사이 각도의 코사인 값으로 유사도를 계산하는 방법.
- **왜 필요한가**: 하이픈·복수형·약어·오타(`non-GAAP` vs `nongaap`, `overboarded` vs `overboarding`)로 인해 단어 단위 BM25가 놓치는 부분 일치를 보완.
- **어떻게 동작하나**:
  $$\cos(A,B)=\frac{\sum_g A_g B_g}{\|A\|\cdot\|B\|}$$
  - 기호: $A_g, B_g$=각 문서에서 3-gram $g$의 출현 횟수, $\|A\|=\sqrt{\sum_g A_g^2}$.
  - 계산 예: `"pay"` → `{"pay":1}`($\|A\|=1$), `"pays"` → `{"pay":1,"ays":1}`($\|B\|=\sqrt{2}\approx 1.414$). 내적 $=1$, $\cos=1/1.414\approx 0.707$.
- **우리 코드**: `src/kic_proxy_agent/tools/retrieval.py` (`_char_ngrams`, `_cosine_similarity`).
- **한계**: 철자가 비슷하지만 뜻이 다른 짧은 단어에 약한 잡음이 생길 수 있어 가중치를 BM25보다 낮게 둠.

### 2-3. RRF (Reciprocal Rank Fusion)
- **뜻**: 서로 다른 검색기의 점수 척도 차이를 없애기 위해 각 검색기의 **순위(rank)** 역수를 더해 통합 순위를 만드는 융합 식.
- **왜 필요한가**: BM25 점수(0~20+)와 코사인 유사도(0~1)를 그대로 더하면 한쪽 척도가 결과를 지배하기 때문.
- **어떻게 동작하나**:
  $$\text{RRF}(d)=\sum_i \frac{w_i}{k+\text{rank}_i(d)}\quad(\text{코드 } k=10.0)$$
  - 기호: $\text{rank}_i(d)$=검색기 $i$에서 문서 $d$의 순위(1부터 시작), $w_i$=가중치, $k$=상위 순위 편중 완화 상수.
  - 계산 예($w=1, k=10$): 문서 A가 BM25 1위·3-gram 3위면 $1/11+1/13=0.0909+0.0769=0.1678$. 문서 B가 둘 다 2위면 $1/12+1/12=0.1667$ → A가 근소 우위. 우리 코드는 정규화 점수 + RRF를 `0.60*BM25 + 0.20*3gram + 0.20*RRF`(dense 포함 시 `0.45*BM25 + 0.35*dense + 0.10*3gram + 0.10*RRF`)로 결합.
- **우리 코드**: `src/kic_proxy_agent/tools/retrieval.py` (`ReadOnlyToolkit.search_sections_and_footnotes`).
- **한계**: 두 검색기 모두에서 빠진 문서는 복구할 수 없으며, 순위 정보만 쓰므로 1위와 2위 사이의 큰 점수 격차를 압축함.

### 2-4. 임베딩과 pgvector (Embeddings & pgvector)
- **뜻**: 텍스트의 의미를 고정 차원의 실수 벡터(임베딩)로 변환하고, PostgreSQL 확장 `pgvector`에 저장해 벡터 거리로 의미 유사 문서를 찾는 기술.
- **왜 필요한가**: 어휘가 전혀 다른 표현(예: 과거 타 기업 선례나 서술형 보수 철학)의 의미적 유사도를 검색하기 위함.
- **어떻게 동작하나**: Postgres 초기화 시 `CREATE EXTENSION IF NOT EXISTS vector`를 시도해 `precedents`·`lessons` 테이블에 `embedding vector` 컬럼을 준비하고, `ReadOnlyToolkit`은 외부 `dense_scorer`가 주입되면 RRF+가중합에 반영.
- **우리 코드**: `src/kic_proxy_agent/db/postgres_store.py` (`_try_enable_vector`, `_VECTOR_DDL`), `src/kic_proxy_agent/tools/retrieval.py` (`dense_scorer` 인자).
- **한계**: 임베딩 생성 API 비용·지연이 발생하며, 현재 기본 오프라인 검색은 BM25+3-gram으로 각주 Recall@5 32/32(100%)를 달성해 dense 호출은 선택 확장으로 둠.

---

## 3. 데이터 · 코드

### 3-1. XBRL (eXtensible Business Reporting Language)
- **뜻**: 미국 SEC 공시에서 재무·임원 보수 숫자를 기계가 직접 읽을 수 있도록 표준 택소노미 태그(예: `ecd:PeoTotalCompAmt`, `ecd:CoTtlShrhldrRtnAmt`)로 감싸 기록하는 구조화 데이터 형식(HTML 안에 삽입된 형태가 Inline XBRL).
- **왜 필요한가**: HTML 표의 줄바꿈·병합·단위 표기가 회사마다 달라도 법정 제출 수치와 교차 대조해 파싱 오류를 잡기 위함.
- **어떻게 동작하나**: `def14a_parser`가 `ix:nonfraction`·`ix:nonnumeric` 태그와 scale/context를 추출하고, 블록 4 품질 게이트가 HTML 보수표(SCT) CEO 총액과 XBRL `PeoTotalCompAmt`를 대조(기본 ±\$1,000. XBRL이 반올림 정밀도(decimals)를 밝히면 그 반 단위까지, 단 값의 0.5% 이내).
- **우리 코드**: `src/kic_proxy_agent/ingest/def14a_parser.py`, `src/kic_proxy_agent/ingest/comp_extract.py` (`anchor_peo_rows`), `src/kic_proxy_agent/engine/quality_gate.py`.
- **한계**: 소형·비표준 공시나 0/미지급(`nil`) 표기 시 XBRL 태그가 비어 있을 수 있으며, 이 경우 품질 게이트가 Tier 1로 안전 보류.

### 3-2. HTML 파싱 (HTML Parsing)
- **뜻**: SEC DEF 14A 원문 HTML의 태그 트리를 해석해 섹션, 표(`colspan`/`rowspan` 전개), 각주, 이미지 메타(`ImageRef`)로 구조화하는 과정.
- **왜 필요한가**: 25만~114만 자 원문을 안정적인 조각(`doc_id`)으로 분할해야 검색·인용 검증·캐시 재현성이 성립함.
- **어떻게 동작하나**: Python 표준 라이브러리 `html.parser` 기반 단일 패스 상태 머신으로 제목·문단·표·각주·Inline XBRL·`<img>` `src`/`alt`를 추출하고 결정론적 `doc_id`를 부여. 반복 내비바·목차 표·빈 여백 열을 필터링해 토큰 낭비를 줄임.
- **우리 코드**: `src/kic_proxy_agent/ingest/def14a_parser.py` (`parse_def14a`).
- **한계**: 순수 통이미지 표(텍스트·`alt` 모두 없음)는 결정론 규칙만으로 복원할 수 없어 3단계 `DirectorImageFallback` 훅으로 확장 여지를 둠.

### 3-3. Pydantic (데이터 스키마 검증)
- **뜻**: Python 타입 힌트를 런타임 유효성 검사·JSON 직렬화/역직렬화 모델로 바꿔 주는 라이브러리(v2 사용).
- **왜 필요한가**: 13개 블록 간 계약, LLM JSON 응답, 데모 캐시, 체크포인트의 형식 오류를 실행 경계에서 즉시 차단하기 위함.
- **어떻게 동작하나**: `BaseModel`을 상속한 `MeetingBundle`, `VoteDraft`, `AuditResult`, `HumanDecision` 등이 타입·필드 제약(예: `engagement_flag=True`는 찬성일 때만 허용)을 자동 검증.
- **우리 코드**: `src/kic_proxy_agent/schemas.py`, `src/kic_proxy_agent/llm/real_client.py` (`_model_call`).
- **한계**: 기존 필드명 삭제·타입 변경 시 저장된 캐시·체크포인트가 깨지므로 `AGENTS.md` 규칙으로 2인 승인 필수화.

### 3-4. Protocol (구조적 인터페이스)
- **뜻**: 상속 없이 메서드 시그니처만 맞으면 같은 타입으로 취급하는 Python `typing.Protocol` 인터페이스.
- **왜 필요한가**: 동일한 그래프·엔진 코드를 유지한 채 단위 테스트(Mock)·로컬 파일·실제 SEC/LLM/Postgres 구현을 자유롭게 교체하기 위함.
- **어떻게 동작하나**: `SecIngestionProvider`, `AgentLLMClient`, `MemoryStore`, `DirectorImageFallback`, `Notifier`를 Protocol로 정의하고 의존성 주입으로 전달.
- **우리 코드**: `src/kic_proxy_agent/tools/sec_ingest.py`, `src/kic_proxy_agent/llm/client.py`, `src/kic_proxy_agent/tools/memory.py`, `src/kic_proxy_agent/ingest/director_extract.py`, `src/kic_proxy_agent/engine/notify.py`.
- **한계**: 정적 타입 검사기나 테스트 없이는 런타임에 누락 메서드가 호출 시점까지 늦게 드러날 수 있음.

### 3-5. SHA-256 (암호학적 해시 함수)
- **뜻**: 임의 길이의 입력 바이트를 256비트(16진수 64자리) 고정 지문으로 변환하는 단방향 해시 함수.
- **왜 필요한가**: 원문 변조 탐지, 중복 요청·중복 저장 차단, 결정적 표본 추출에 사용.
- **어떻게 동작하나**: 입력이 1바이트만 달라도 전혀 다른 64자 해시가 나오며(충돌 확률 $\approx 2^{-256}$), EDGAR URL·원문 지문(`<캐시>-sha256/`), 대기열 `filing_hash`, LLM 캐시 키, 행사 원장 `record_key`, Tier 3 10% 표본 시드에 적용.
- **우리 코드**: `src/kic_proxy_agent/ingest/edgar_client.py`, `src/kic_proxy_agent/ingest/proxy_queue.py`, `src/kic_proxy_agent/llm/runtime.py`, `src/kic_proxy_agent/db/vote_records.py`, `src/kic_proxy_agent/engine/tier_engine.py`.
- **한계**: 해시 자체만으로는 데이터 기밀성(암호화)을 제공하지 않으며 무결성·식별 용도로만 씀.

### 3-6. 해시 체인 (Tamper-Evident Hash Chain)
- **뜻**: 각 감사 로그 항목에 직전 항목의 해시(`prev_hash`)와 현재 내용의 정규화 JSON을 합쳐 SHA-256으로 봉인(`entry_hash`)하는 연결 구조.
- **왜 필요한가**: 사후에 감사 로그 한 줄을 몰래 수정·삭제·순서 변경하면 즉시 탐지하기 위함.
- **어떻게 동작하나**: 첫 항목은 `prev_hash = "0" * 64` (`GENESIS`)로 시작하고, $i$번째 항목은 `entry_hash_i = sha256(prev_hash_i + canonical_json(entry_i))`로 저장. `verify_chain()`이 전체 로그를 처음부터 재계산해 어긋난 첫 인덱스(`broken_at`)와 사유를 보고.
- **우리 코드**: `src/kic_proxy_agent/engine/audit_chain.py` (`seal`, `verify_chain`, CLI `python -m kic_proxy_agent.engine.audit_chain`).
- **한계**: 저장소 전체를 통째로 재작성하고 외부 앵커(별도 보관 해시)가 없으면 전체 재봉인은 감지하지 못함.

### 3-7. 재시도 (Retry with Exponential Backoff)
- **뜻**: 일시적 네트워크·서버 오류(HTTP 429·5xx) 시 대기 시간을 점진적으로 늘리며 제한 횟수만큼 재요청하고, 영구 오류(4xx 인증·스키마 오류, 구독 한도 도달)는 즉시 중단하는 패턴.
- **왜 필요한가**: SEC EDGAR나 LLM API의 순간 혼잡으로 전체 주총 분석이 실패하는 것을 막고, 잘못된 요청을 불필요하게 반복하지 않기 위함.
- **어떻게 동작하나**: `retry_with_backoff`가 최대 3회 재시도하되 `is_retryable_llm_error()`가 `ValueError`·4xx(408/409/429 제외)·`retryable=False`를 즉시 실패 처리. EDGAR 클라이언트는 초당 10건 레이트 리미팅과 함께 재시도.
- **우리 코드**: `src/kic_proxy_agent/llm/runtime.py` (`is_retryable_llm_error`), `src/kic_proxy_agent/llm/real_client.py` (`retry_with_backoff`), `src/kic_proxy_agent/ingest/edgar_client.py`.
- **한계**: API 서버의 장기 장애 시에는 결국 상한 횟수 도달 후 예외로 종료됨.

### 3-8. 응답 캐시 (Disk Response Cache)
- **뜻**: 동일 요청의 결과를 디스크에 저장해 재실행 시 네트워크·LLM 비용 없이 재사용하는 계층.
- **왜 필요한가**: 개발·실험·중단 후 재개 시 동일 공시와 동일 프롬프트의 중복 비용과 지연을 없애기 위함.
- **어떻게 동작하나**: `{model, system, user, temperature, max_tokens}`의 SHA-256 키로 `data/cache/llm/<2자>/<해시>.json`에 임시 파일 작성 후 원자적 교체(`tmp.replace(path)`). JSON/Pydantic 검증을 통과한 응답만 캐시에 기록해 오염을 막음.
- **우리 코드**: `src/kic_proxy_agent/llm/runtime.py` (`ResponseCache`), `src/kic_proxy_agent/llm/real_client.py` (`_model_call`).
- **한계**: 프롬프트나 모델명이 바뀌면 캐시 키가 달라져 재호출이 필요하며, 캐시 적중 시 실제 API 변동성을 숨길 수 있음.

### 3-9. Postgres 잠금 (Threading & Advisory Lock)
- **뜻**: 여러 스레드·프로세스가 동시에 DB에 쓸 때 경합으로 연결이 깨지거나 해시 체인이 갈라지지 않도록 직렬화하는 동기화 기법.
- **왜 필요한가**: 안건별 병렬 스레드(`ThreadPoolExecutor`)와 다중 워커가 동시에 감사 로그를 추가할 때 `prev_hash`가 중복 읽히면 해시 체인이 분기됨.
- **어떻게 동작하나**: 프로세스 내부에서는 `threading.Lock()`으로 단일 연결을 보호하고, DB 수준에서는 `append_audit_log` 트랜잭션 안에서 `SELECT pg_advisory_xact_lock(hashtext('kic_audit_logs'))`를 획득해 마지막 해시 조회와 삽입을 원자적으로 직렬화(트랜잭션 종료 시 자동 해제).
- **우리 코드**: `src/kic_proxy_agent/db/postgres_store.py` (`PostgresMemoryStore.append_audit_log`).
- **한계**: 쓰기 동시성이 매우 높은 환경에서는 전역 감사 로그 잠금이 병목이 될 수 있음(현재 주총 승인 워크로드에서는 미미함).

---

## 4. 운영 (Operations)

### 4-1. Streamlit
- **뜻**: Python 스크립트 하나로 웹 UI를 구성하고 사용자 상호작용마다 스크립트를 재실행해 화면 상태를 갱신하는 프레임워크.
- **왜 필요한가**: 2인 팀이 별도 프런트엔드 스택 없이 승인 작업함·결정 이력·선례·감사 로그 화면을 빠르게 구축·유지보수하기 위함.
- **어떻게 동작하나**: `app/streamlit_app.py`가 `st.session_state`와 저장소/체크포인터를 연결해 4개 메뉴(`미열람 주총 목록`, `결정 이력`, `선례`, `감사 로그`)를 렌더링. `KIC_APP_LLM`이 비어 있으면 저장된 실제 LLM 번들(`data/demo_cache/`)만 승인·수정.
- **우리 코드**: `app/streamlit_app.py`, `app/theme.py`, `app/ui_text.py`, `app/saved_results.py`, `app/abstract.py`.
- **한계**: 대규모 동시 접속·복잡한 클라이언트 상태 제어에는 전용 웹 프런트엔드보다 제약이 있음.

### 4-2. Docker · Docker Compose
- **뜻**: 애플리케이션 코드·Python 런타임·의존성을 격리된 컨테이너 이미지로 묶고(Docker), 앱과 PostgreSQL(pgvector) 컨테이너를 한 파일로 함께 기동·연결하는 도구(Compose).
- **왜 필요한가**: 로컬·운영 서버 간 환경 차이를 없애고, 볼륨(`pgdata`, `runtime`, `edgar`)으로 재시작 후에도 데이터를 보존하기 위함.
- **어떻게 동작하나**: `Dockerfile`이 `pyproject.toml`·`src/`·`app/`·`.streamlit/config.toml`·`data/demo_cache`를 빌드(`.streamlit/secrets.toml`·`.env`는 `.dockerignore`로 제외), `docker-compose.yml`이 `db`(pg16+pgvector) 헬스체크 통과 후 `app`을 띄움.
- **우리 코드**: `Dockerfile`, `docker-compose.yml`, `.dockerignore`.
- **한계**: 컨테이너 이미지에 비밀값을 넣지 않으므로 운영 시 `.env`와 `/app/.streamlit/secrets.toml:ro` 마운트를 호스트에서 관리해야 함.

### 4-3. CI (Continuous Integration)
- **뜻**: 코드가 브랜치에 올라오거나 PR이 열릴 때마다 자동화된 서버(GitHub Actions)가 린트·포맷·테스트·비밀값 유출 검사를 실행하는 절차.
- **왜 필요한가**: 깨진 코드나 API 키가 `main` 브랜치에 들어가는 것을 머지 전에 차단하기 위함.
- **어떻게 동작하나**: `.github/workflows/ci.yml`이 매 PR·push마다 `ruff check`, `ruff format --check`, `pytest -q`(1,100개가 넘는 테스트), `gitleaks`(비밀값 스캔)를 실행. 저장소는 공개지만 GitHub 브랜치 보호는 켜지 않았다. CI가 빨간불이면 머지하지 않고 `main`에 직접 push하지 않는다는 팀 규칙(`AGENTS.md`)과 에이전트 권한 설정으로 지킨다.
- **우리 코드**: `.github/workflows/ci.yml`, `.github/workflows/claude-review.yml`.
- **한계**: CI는 Mock/캐시 기반 단위·통합 테스트만 돌리므로 실제 SEC/LLM API 장애는 별도 사전 점검(`python app/llm_mode.py`)과 실호출 검증이 필요함.

### 4-4. OIDC 로그인 (OpenID Connect)
- **뜻**: OAuth 2.0 위에 사용자 신원(ID Token: `sub`, `email`, `email_verified`, `name`)을 표준 방식으로 전달하는 인증 프로토콜.
- **왜 필요한가**: 앱이 비밀번호를 직접 저장하지 않고 구글·사내 SSO 계정을 연결해 실제 승인 담당자를 신뢰성 있게 기록하기 위함.
- **어떻게 동작하나**: `.streamlit/secrets.toml`의 `[auth]`와 `Authlib`이 있으면 사이드바에 `로그인`/`로그아웃` 버튼을 표시. 기본은 선택 기능(로그인 없이도 모든 기능 사용)이며 `KIC_REQUIRE_LOGIN=1`일 때만 저장을 로그인 사용자로 제한. `KIC_REVIEWERS`가 설정되면 표시 이름 위조를 막기 위해 `email_verified`가 거짓이 아닌 이메일로만 역할을 대조.
- **우리 코드**: `app/streamlit_app.py` (`_auth_config`, `_login_required`, `_login_name`, `_reviewer_sidebar`).
- **한계**: 외부 IdP(Google 등) 콘솔에 리디렉션 URI(`.../oauth2callback`)와 클라이언트 비밀값을 별도 등록해야 동작함.

### 4-5. 작성자 · 승인자 분리 (Role Separation & Dual Approval)
- **뜻**: 안건 검토·초안 작성을 수행하는 역할(`author`)과 최종 확정 책임을 지는 역할(`approver`), 읽기 전용 역할(`viewer`)을 분리하고 고위험 Tier 1 결정에 2인 결재를 요구하는 내부 통제.
- **왜 필요한가**: 단일 담당자의 실수나 자의적 승인으로 국부펀드 의결권 선례가 확정되는 위험을 줄이기 위함.
- **어떻게 동작하나**: `KIC_REVIEWERS`로 `이름(또는 메일):approver|author|viewer`를 지정(`viewer`는 저장 비활성화). `KIC_DUAL_APPROVAL=1`이면 Tier 1 승인·수정 시 작성자와 다른 `approver`가 2차 승인자로 서명해야 선례가 `CONFIRMED`로 확정됨.
- **우리 코드**: `src/kic_proxy_agent/engine/approval.py` (`reviewer_roles`, `can_decide`, `needs_second_approval`, `validate_second_approver`, `has_valid_second_approval`).
- **한계**: 단일 담당자만 등록된 시연 환경에서는 2인 결재를 켤 수 없어 기본값은 꺼짐(`KIC_DUAL_APPROVAL` 미설정).

---

## 5. 평가 (Evaluation)

### 5-1. 정밀도 · 재현율 · F1 (Precision, Recall, F1)
- **뜻**: 이진 분류(여기서는 KIC 실제 `AGAINST` 포착)에서 예측의 정확성(정밀도)과 누락 없음(재현율), 둘의 조화평균(F1)을 나타내는 지표.
- **왜 필요한가**: KIC 보수 안건 반대 비율은 약 11.4%(불균형)라 단순 정확도(전부 찬성해도 88.6%)로는 성능을 평가할 수 없음.
- **어떻게 동작하나**:
  $$\text{Precision}=\frac{TP}{TP+FP},\quad \text{Recall}=\frac{TP}{TP+FN},\quad F_1=\frac{2\cdot P\cdot R}{P+R}$$
  - 기호: $TP$=실제 반대를 포착, $FP$=실제 찬성을 오탐, $FN$=실제 반대를 놓침.
  - 계산 예: 실제 반대 10건 중 9건 포착($TP=9, FN=1$), 찬성 중 3건 오탐($FP=3$) → $P=9/12=0.75$, $R=9/10=0.90$, $F_1=2\times 0.75\times 0.90/(0.75+0.90)=1.35/1.65\approx 0.818$.
- **우리 코드**: `eval/benchmark.py` (`compute_metrics`, `compute_vote_metrics`, `compute_base_rate_adjusted_metrics`), `eval/l2_calibrator.py`.
- **한계**: 106곳 평가셋은 반대 53 + 찬성 53(50:50)으로 균형 표집했으므로, 실제 기저율(11.38%)로 환산한 보정 지표(`compute_base_rate_adjusted_metrics`)를 함께 봐야 함.

### 5-2. McNemar 정확 검정 (McNemar's Exact Test)
- **뜻**: 같은 표본 집합에서 두 모델(예: 우리 시스템 `B3` vs 단일 프롬프트 `B2'`)의 정오가 **서로 다른 항목**만 짝지어 우연에 의한 차이인지 검정하는 비모수 통계 검정.
- **왜 필요한가**: 독립 표본 검정이 아니라 동일 106개 회사에 대한 짝 비교이므로 두 시스템이 동시에 맞히거나 틀린 항목을 제거하고 실질 격차의 유의성을 확인하기 위함.
- **어떻게 동작하나**: `B3`만 맞힌 수 $b$, `B2'`만 맞힌 수 $c$, $n=b+c$일 때 양측 정확 $p$값:
  $$p=2\sum_{k=0}^{\min(b,c)}\binom{n}{k}0.5^n$$
  - 계산 예: $b=9, c=1$($n=10$) → $p=2\times(\binom{10}{0}+\binom{10}{1})/2^{10}=2\times 11/1024\approx 0.0215 < 0.05$ (통계적으로 유의한 우위).
- **우리 코드**: `eval/benchmark.py` (`mcnemar_exact_p_value`).
- **한계**: 불일치 표본 수 $n=b+c$가 아주 작으면 검정력이 낮아져 실제 차이가 있어도 유의하게 나오지 않을 수 있음.

### 5-3. Cohen's kappa ($\kappa$)와 PABAK
- **뜻**: 두 사람(평가자 A·B)이 같은 주장 50건을 "원문이 지지함/미지지"로 독립 라벨링했을 때, 우연에 의한 일치를 제외한 순수 일치도.
- **왜 필요한가**: 근거 지지율 90% 이상 평가가 한 사람의 주관에 치우치지 않았음을 입증하기 위함.
- **어떻게 동작하나**:
  $$p_o=\frac{yy+nn}{n},\quad p_e=\frac{(yy+yn)(yy+ny)+(ny+nn)(yn+nn)}{n^2},\quad \kappa=\frac{p_o-p_e}{1-p_e},\quad \text{PABAK}=2p_o-1$$
  - 기호: $yy$=둘 다 지지, $nn$=둘 다 미지지, $yn$/$ny$=불일치, $p_o$=관측 일치율, $p_e$=우연 기대 일치율.
  - 계산 예($n=50$): $yy=44, yn=2, ny=1, nn=3$ → $p_o=47/50=0.94$, $p_e=(46\times 45+4\times 5)/2500=2090/2500=0.836$ → $\kappa=(0.94-0.836)/(1-0.836)\approx 0.634$, $\text{PABAK}=2(0.94)-1=0.88$.
- **우리 코드**: `eval/support_eval.py` (`score_citation_support_csv`).
- **한계**: 지지 비율이 90% 이상으로 한쪽에 쏠리면 관측 일치율이 높아도 $p_e$가 커져 $\kappa$가 낮아지는 유병률 역설이 생기므로 `PABAK`과 Wilson 95% 신뢰구간을 병기함.

### 5-4. 확신도 보정 (Confidence Calibration · ECE)
- **뜻**: 모델이 출력한 확신도(예: 0.90)가 실제 정답 확률(90%)과 얼마나 일치하는지 측정하는 지표(Expected Calibration Error, ECE).
- **왜 필요한가**: 블록 10이 확신도 0.70 미만을 판단 보류(Tier 1)로 올리므로, 모델이 틀릴 때 과신하지 않아야 검토량–포착률 균형이 맞음.
- **어떻게 동작하나**: 확신도 `[0, 1]`을 $M$개 구간(코드 기본 `num_bins=5`)으로 나누어 구간별 오차를 가중 평균:
  $$\text{ECE}=\sum_{m=1}^{M}\frac{|B_m|}{N}\left|\text{acc}(B_m)-\text{conf}(B_m)\right|$$
  - 계산 예($N=10$): 구간 1(6건, 평균 확신도 $0.90$, 정확도 $5/6=0.833$), 구간 2(4건, 평균 확신도 $0.60$, 정확도 $3/4=0.75$) → $\text{ECE}=0.6\times 0.067+0.4\times 0.15=0.040+0.060=0.100$ (0에 가까울수록 보정이 잘 됨).
- **우리 코드**: `eval/benchmark.py` (`compute_confidence_calibration`, `compute_review_recall_curve`).
- **한계**: 표본 수가 적으면 구간당 건수가 적어 ECE 변동이 크며, 106곳 본실험 실행 전이라 실측값은 측정 전 상태.

### 5-5. 정답 누수 (Data / Label Leakage)
- **뜻**: 평가 시점에 알 수 없어야 할 정보(실제 KIC 투표 정답, 기업명·티커·CIK·임원 실명, 연도, 과거 선례)가 입력에 섞여 모델이 추론 대신 암기·식별로 점수를 부풀리는 현상.
- **왜 필요한가**: LLM이 학습 데이터에서 특정 유명 기업의 과거 보수 논란을 기억해 맞히면 블라인드 평가의 공정성이 무너짐.
- **어떻게 동작하나**: `anonymize_meeting_for_eval`이 기업명·약칭·티커·CIK·접수번호·URL/이메일·임원 전체명/경칭+성/비모호 단독 성·202X 연도·정답(`ground_truth_npx_votes`)을 마스킹하고, `audit_anonymization_leaks`가 동일 패턴으로 잔류 0건을 검증. 추가로 `perturb_compensation_yoy`가 CEO 보수 수치를 바꿔 모델이 원문 숫자 변화에 반응하는지 검증.
- **우리 코드**: `eval/benchmark.py` (`anonymize_meeting_for_eval`, `audit_anonymization_leaks`, `perturb_compensation_yoy`).
- **한계**: 4글자 미만 성이나 일반 영단어 성(`Grant`, `Young` 등), 회사 고유의 제품명·사업부 문맥은 오마스킹 방지를 위해 제외하므로 수치 교란 실험과 함께 검증해야 함.
