# 메모리 (선례와 교훈)

[목차](README.md) · 이전: [블록 13 산출물](block-13-deliverable.md) · 다음: [평가](evaluation.md)

> **어디에 걸쳐 있나:** 블록 5(표본 오류 유형) · 6(교훈) · 8(선례) · 9(교훈 후보) · 10(작년 투표) · 12~13(저장·확정)

## 무엇을 하나

에이전트가 **이전 결정에서 배우게** 하는 저장소입니다. 네 가지를 저장합니다.

| 저장하는 것 | 무엇 | 누가 쓰나 |
|---|---|---|
| 선례 | 회사·연도·안건 유형별 최종 투표와 사유, 인용한 근거·규칙 | 블록 8(초안이 인용), 블록 10(작년 투표와 비교) |
| 교훈 | "보수 안건은 각주도 찾을 것" 같은 조사 요령과 추천 질의 | 블록 6(계획에 반영) |
| 표본 오류 유형 | Tier 3 표본 검사에서 오류가 나온 안건 유형 | 블록 5(그 유형을 최소 Tier 2로) |
| 감사 로그 | 블록마다 무엇을 했는지 (검색한 doc_id, 감사 결과, 등급 변화, 승인). `prev_hash`·`entry_hash` 해시 체인으로 변조 탐지(`#190`) | 화면의 "감사 로그", 사후 감사 |

## 왜 필요한가

- **같은 회사를 해마다 다시 봅니다.** 작년에 왜 반대했는지 알아야 올해 판단이 일관됩니다.
- **같은 실수를 반복하지 않습니다.** 한 회사에서 감사가 잡은 누락이 교훈이 되면, 다음 회사는 처음부터 그 근거를 찾습니다.
- **나중에 설명할 수 있어야 합니다.** 감사 로그는 "이 결론이 어떤 과정으로 나왔는가"에 답합니다.

## 사례

### 학습 루프 **[가상]**

1. A사에서 감사가 "각주 미확인"으로 재계획을 지시 → 교훈 후보 `LES-say_on_pay-FN` 저장(추천 질의 포함).
2. 담당자가 A사 승인 때 "이번에 찾은 교훈을 다음 회사 분석에 반영"을 체크 → 교훈 확정.
3. B사 보수 안건의 첫 계획에 그 추천 질의가 자동으로 들어가, 재계획 없이 각주를 찾습니다.
4. A사 승인 사유가 확정 선례가 되어, B사 초안이 "동종 선례"로 인용합니다.

## 세 줄 요약

1. 선례·교훈·표본 오류 유형·감사 로그를 저장해 다음 분석이 이전 결정에서 배우게 합니다.
2. 초안이 인용하는 선례와 계획에 넣는 교훈은 사람이 확정한 것만 씁니다. 사유 없는 후보 선례(N-PX 유래 등)는 계획 참고와 블록 10의 작년 투표 비교에만 씁니다.
3. 저장소는 로컬 JSON과 Postgres 두 구현이 같은 인터페이스를 따릅니다.

## 확인 질문

**1. 감사가 만든 교훈 후보는 다음 계획에 바로 쓰이나요?**
<details><summary>정답</summary>아니요. 담당자가 확정해야 쓰입니다. 잘못된 교훈이 쌓여 계획을 오염시키는 것을 막기 위해서입니다.</details>

**2. 작년 KIC의 실제 투표(N-PX)는 어떻게 들어오나요?**
<details><summary>정답</summary>N-PX에서 같은 회사·같은 안건 유형의 과거 투표를 "후보" 선례로 만들어 블록 10의 작년 투표 비교에 씁니다. 사유가 없으므로 초안이 인용하는 확정 선례는 아닙니다. 주총일 이전 투표만 씁니다.</details>

## 🔧 기술 심화 (면접·질의응답용)

### 구현 한눈에

| 항목 | 내용 |
|---|---|
| 인터페이스 | `MemoryStore` Protocol (`tools/memory.py`): 선례 조회·저장·상태 전이, 교훈 조회·저장·확정, 표본 오류 유형 조회·추가, 감사 로그 추가·조회 |
| 구현 1 | `LocalJsonMemoryStore`: `data/runtime/memory/`의 `precedents.json`, `lessons.json`, `escalated_types.json`, `audit_logs.jsonl` |
| 구현 2 | `PostgresMemoryStore` (`db/postgres_store.py`): 테이블 `precedents`, `lessons`, `escalated_agenda_types`, `audit_logs` |
| 선택 | `DATABASE_URL`이 있으면 Postgres, 없으면 로컬 JSON (`db/__init__.py`) |
| 모델 | `Precedent`, `LessonMemory`, `AuditLogEntry` (`schemas.py`) |

### 선례 조회 규칙

- `query_precedents(company_cik, agenda_type, only_confirmed=True)`: 기본은 **확정** 선례만. `company_cik=None`이면 같은 안건 유형의 모든 회사(동종 선례). 연도 내림차순.
- 초안(블록 8)은 확정 + 사유가 비어 있지 않은 것만 받습니다.
- 작년 투표 비교(블록 10)는 후보까지 포함하고 제외(EXCLUDED)만 뺍니다.
- N-PX 선례(`prior_votes_for_bundle`)는 주총일을 모르면 아예 만들지 않습니다. 당해 투표 결과가 섞이면 정답을 미리 보는 셈(누수)이기 때문입니다.

### Postgres 설계

- 모델 전체를 `payload JSONB`로 저장하고, 조회 열(`precedent_id`, `company_cik`, `agenda_type`, `status`, `year`)은 payload에서 계산되는 **generated column**입니다. 모델과 조회 열이 어긋날 수 없습니다.
- 정렬을 로컬 JSON과 같게 맞췄습니다(선례: 연도 내림차순 → 최초 저장 순서, `seq BIGSERIAL`).
- pgvector 확장이 있으면 선례·교훈 테이블에 `embedding` 열만 만들어 둡니다. 유사 선례 검색은 아직 구현 전입니다.
- 체크포인터(`PostgresSaver`)와 행사 기록(`vote_records`)도 같은 데이터베이스를 씁니다.

### 동시성

안건이 최대 4개 스레드로 병렬 실행되므로:

- 로컬 JSON: 모든 읽기·쓰기를 `RLock`으로 직렬화(`_locked`)하고, 임시 파일에 쓴 뒤 교체(`_atomic_write`)해 반쯤 쓰인 파일을 읽지 않게 합니다.
- Postgres 감사 로그 해시 체인(`#190`): `append_audit_log` 트랜잭션 안에서 `pg_advisory_xact_lock(hashtext('kic_audit_logs'))`를 잡아 병렬 스레드·다중 프로세스가 마지막 해시를 동시에 읽고 체인이 갈라지는 문제를 막습니다(`engine/audit_chain.py`의 `seal`, `verify_chain`).
- 교훈 ID 생성은 그래프 쪽 `lesson_lock`으로 감싸 같은 ID를 두 스레드가 만들지 않게 합니다.

### 설계 결정과 버린 대안

| 결정 | 버린 대안 | 이유 |
|---|---|---|
| Protocol + 두 구현 | 처음부터 Postgres만 | 로컬·테스트·데모는 DB 없이 돌고, 운영은 Postgres. 같은 테스트를 두 구현에 돌려 동작을 맞춤 |
| 인용·교훈은 사람이 확정한 것만 (후보는 비교용) | 모든 결정을 자동 재사용 | "사유 없는 선례 미확정" 불변식. 근거 없는 선례를 따라 하는 오류 전파를 막음 |
| JSONB + generated column | 필드마다 정규화된 열 | 스키마가 자주 바뀌는 프로토타입 단계에서 마이그레이션 부담을 줄이면서 조회 열은 일관 |
| 유사 선례는 아직 회사·유형 일치로만 | 처음부터 임베딩 유사 검색 | 선례 수가 적은 지금은 정확 일치로 충분. 선례가 쌓이면 `embedding` 열로 확장 |

### 테스트

- `tests/test_postgres_store.py`: Postgres 구현이 로컬 JSON과 같은 결과를 내는지(DB가 있을 때만 실행).
- `tests/test_meeting_invariants.py`: 교훈 확정 범위가 이번 주총·안건으로 제한되는지.
- 데모 시나리오 5(A사 확정 선례를 B사가 인용): `scripts/run_demo.py`.

### 꼬리 질문

**Q. 선례가 쌓이면 오래된 판단이 계속 영향을 주지 않나요?**
선례에 연도가 있어 최신순으로 넘기고, 블록 10은 선례와 초안 방향이 다르면 막는 대신 Tier 1로 올려 사람이 판단하게 합니다. 정책이 바뀌어 더는 맞지 않는 선례는 담당자가 "선례로 쓰지 않음"으로 제외할 수 있습니다.

**Q. 학습 루프의 효과를 측정했나요?**
교훈 메모리를 끈 소거 실험(`B3_no_lessons`)을 평가 하네스에 넣어 두었고, 본실험에서 잴 계획입니다(측정 전). 지금 확인한 것은 데모 시나리오에서 B사 첫 계획에 A사 교훈 질의가 들어가는 동작입니다.

## 근거

- `src/kic_proxy_agent/tools/memory.py` (`MemoryStore`, `LocalJsonMemoryStore`)
- `src/kic_proxy_agent/db/postgres_store.py`, `src/kic_proxy_agent/db/__init__.py`
- `src/kic_proxy_agent/engine/precedent_lookup.py`의 `prior_votes_for_bundle`
- 선례·교훈 저장 시점: `src/kic_proxy_agent/graph/meeting_graph.py`의 `node_generate_deliverable`, `graph/agenda_graph.py`의 `node_auditor`
