# KIC 의결권 직접 행사 지원 Agent — 아키텍처·운영·고도화 Q&A (1~11)

> 기준 커밋: `main` (`515bd26`, 2026-12-15, `PR #227~#245` 반영 완료) · 시스템 전체 구조와 ERD는 [`docs/architecture.md`](./architecture.md)를 참고하세요.  
> 아래 내용은 팀 내부 검토 질문 11건에 대해 현재 코드베이스(`src/`, `config/`, `eval/`, `data/targets/`)와 2026-12-15 기준 최신 구현·실검증 결과를 근거로 정리한 기술 답변서입니다.

---

## 목차
1. [단조 상향 유지 여부 및 제외 시 논리적 정확도](#1-단조-상향-유지-여부-및-제외-시-논리적-정확도)
2. [감지 기관 범위(13F 보유종목 한정) 및 13F 제외 공시 규모](#2-감지-기관-범위13f-보유종목-한정-및-13f-제외-공시-규모)
3. [SHA-256 중복(충돌) 가능성 및 대비 현황](#3-sha-256-중복충돌-가능성-및-대비-현황)
4. [주총 공시 파서(블록 2) 현재 성능 및 고도화 방안](#4-주총-공시-파서블록-2-현재-성능-및-고도화-방안)
5. [표가 아닌 그림(이미지)일 경우의 가능성과 대응 방안](#5-표가-아닌-그림이미지일-경우의-가능성과-대응-방안)
6. [품질 게이트 실패와 파서 내 AI 도입 여부](#6-품질-게이트-실패와-파서-내-ai-도입-여부)
7. [Planner의 Tier 1 검색 최대 5회 의미 및 적정성](#7-planner의-tier-1-검색-최대-5회-의미-및-적정성)
8. [벡터 임베딩 + BM25 하이브리드 및 Re-ranker 적용 가능성](#8-벡터-임베딩--bm25-하이브리드-및-re-ranker-적용-가능성)
9. [Drafter 요약 `2문장 → 공백 포함 300자 이내` 검토 의견](#9-drafter-요약-2문장--공백-포함-300자-이내-검토-의견)
10. [미측정 항목 정리 및 파일럿 실검증 결과 · 기록 전략](#10-미측정-항목-정리-및-파일럿-실검증-결과--기록-전략)
11. [마지막 블럭(Block 13)의 의결권 대행 플랫폼 업로드 연계 가능성](#11-마지막-블럭block-13의-의결권-대행-플랫폼-업로드-연계-가능성)

---

## 1. 단조 상향 유지 여부 및 제외 시 논리적 정확도

- **결정·반영 (2026-12-15, `PR #238`)**: **단조 상향을 제거했습니다.** 최종 Tier는 사전 Tier를 물려받지 않고 `PreTierResult.final_tier_floor`(하한: 게이트 실패·위임장 경쟁 Tier 1, 범위 밖 안건·표본 오류 유형 Tier 2, 그 외 Tier 3)에서 시작해 조사 신호로만 상향하고, 하향 시 사유(`retag_tier_change`)를 남깁니다. 실LLM 2곳 시험에서 KIC 반대 `PANW`는 선례 상충으로 Tier 1 유지, KIC 찬성 `LLY`는 Tier 2→3로 정상 하향했습니다. 아래는 결정 전 검토 기록입니다.
- **(결정 전 의견)**: 유지해야 합니다.
- **근거**:
  - `src/kic_proxy_agent/engine/tier_engine.py`의 `escalate_tier()`는 `Tier(min(int(current), int(candidate)))` 연산만 수행해, 코드·LLM은 위험 등급 상향(3→2→1)만 담당하고 하향은 Block 12 담당자만 수행하도록 강제합니다.
  - 국부펀드 스튜어드십 업무에서 가장 치명적인 오류는 반대(`AGAINST`)해야 할 고위험 안건을 AI가 임의로 Tier 3로 내려 **사람 검토 없이 통과시키는 미탐(False Negative)**입니다.
  - 실제로 `PR #234`·`#235`에서 Auditor의 불필요한 재탐색과 `engagement_flag` 스키마 데드락을 보정한 결과, **단조 상향을 유지한 채로도 `AAPL`은 `Tier 3 FOR`(사람 검토 0%), `SNOW`·`WELL`은 `Tier 2 AGAINST`(`Tier 1 0%`)로 정확히 수렴**했습니다. 즉 과잉 상향의 원인은 단조 상향 불변식이 아니라 Auditor 프롬프트·스키마 정합성이었음이 실증되었습니다.
- **단조 상향을 뺐을 때의 논리적 정확도**:
  - 2024~25년 N-PX×XBRL 278건 역추정 기준 `L2-COMP-01` 단일 규칙 F1은 **24.39%** 수준이며, 평가 106곳 실 LLM(`B3`) 전체 정확도는 아직 미측정입니다. 따라서 AI 자동 하향을 허용할 만큼의 검증된 정확도가 확보되기 전까지 단조 상향은 필수 안전장치입니다.

---

## 2. 감지 기관 범위(13F 보유종목 한정) 및 13F 제외 공시 규모

- **현재 감지 범위 (`PR #237` 확장 반영)**: 기존 최신 분기 13F 단일 조회에서 **`(1) 최근 4분기 KIC 13F 보유 종목(holding_targets)` + `(2) KIC N-PX 투표 종목(npx_targets, 13F 누락분 보완)` + `(3) 외부 주총 일정 CSV(--extra-targets, load_target_list)`** 3중 소스로 확장했습니다(`src/kic_proxy_agent/ingest/proxy_queue.py`, `QueueItem.target_source` 및 화면 `대상 근거` 열 표시).
- **확장 전후 감지율 및 N-PX 기준 규모 (`data/targets/us_npx_summary.json`, `PR #237` 실측)**:
  - 2026 N-PX 미국 투표 회사 **620곳 기준 감지율 `74.7% → 87.3%`** 향상
  - 2024~2026년 전체 N-PX 기록 **3,889건** (13F 12분기 8,510행) 중 CUSIP→CIK 미매핑 **101건(2.6%)**, 비-DEF 14A 제외 CIK **175개**, 최종 DEF 14A 매핑 **1,873건** (Say-on-Pay **1,872건**, 반대 **213건 · 11.38%**)
- **확장성**: 실운영에서 수탁은행·대행사(Broadridge 등) 주총 피드가 들어오면 이미 연결된 `load_target_list(--extra-targets)` 어댑터 계층만 API/SFTP로 교체해 전체 보유 계좌 기준으로 확장됩니다.

---

## 3. SHA-256 중복(충돌) 가능성 및 대비 현황

- **암호학적 충돌 가능성**: SHA-256(64 hex, $2^{256}$)이 서로 다른 입력에서 우연히 충돌할 확률은 사실상 0이므로 별도 충돌 해소 로직은 불필요합니다.
- **코드 내 실제 사용 5곳의 중복·무결성·멱등성 대비 (`PR #239` 보강 반영)**:
  1. **EDGAR URL 디스크 캐시 (`ingest/edgar_client.py`)**: URL SHA-256 64자 + 2자리 샤딩으로 중복 요청을 막고, 저장 시 원문 SHA-256 지문을 `<캐시>-sha256/`에 기록해 읽기 시 대조합니다(불일치 시 온라인 재수집, 오프라인 `CacheIntegrityError`).
  2. **대기열 중복·원문 변조 방지 (`ingest/proxy_queue.py`)**: 공시 고유 `accession_number` 중복 차단 + 분석 완료 원문 `filing_hash` 기록으로, 동일 접수번호 원문이 바뀌면 `SourceChangedError`로 차단(`queue_worker --accept-new-source`로 확인 후 재실행)하고, 같은 회사의 다른 접수번호가 동일 원문이면 `duplicate_of`로 중복 분석을 생략합니다.
  3. **LLM 응답 캐시 (`llm/runtime.py`)**: `{model, system, user, temperature, max_tokens}` 전체 SHA-256 키 사용(`created_at` 제외, `sample: 1/2`는 별도 `user` 페이로드로 충돌 없음).
  4. **행사 원장 멱등성 (`db/vote_records.py`, `db/postgres_store.py`)**: `recorded_at` 제외 전체 결정의 SHA-256(`record_key TEXT UNIQUE` + `ON CONFLICT DO NOTHING`)으로 동일 결정 중복 저장 차단, 변경 결정만 새 행 누적.
  5. **Tier 3 표본 시드 (`engine/tier_engine.py`)**: `sha256(f"{meeting_id}:{agenda_id}").hexdigest()[:8]`(앞 32비트)를 10% 결정적 버킷 판별에만 사용.

---

## 4. 주총 공시 파서(블록 2~3) 현재 성능 및 고도화 방안

- **현재 구현 및 실측 성능 (`main` `515bd26`)**:
  - 표준 라이브러리 `html.parser` 단일 패스로 섹션·표(`colspan`/`rowspan` 격자 전개)·각주·Inline XBRL·`ImageRef` 메타를 파싱하고 결정론적 `doc_id`를 부여합니다.
  - 평가 106곳 일괄 수집: **`ok 98 / partial 8 / failed 0`**, `SAY_ON_PAY` 탐지 **106/106(100%)**
  - 파일럿 15곳 사람 검수 라벨 기준: SCT CEO 보수 **15/15(100%)**, 각주 검색 Recall@5 **32/32(100%)**, 이사 속성(`is_independent`·`is_comp_committee_chair`·`attendance_below_75`) 일치율 **`331/369(89.7%) → 347/369(94.0%)`**(`PR #243`).
  - **2026-12-14~15 머지 개선 (`PR #230~#233·#240~#241·#243`)**:
    - `PR #230~#232`: 표 여백 열 압축(`-9.4%`, SCT `-33~58%`), 다중행 목차 표·15회+ 반복 상단 내비바 제거(`MSFT` 98개 전량), 초소형 표 BM25 왜곡 차단 및 서술형 안건 `prefer_footnotes=False`.
    - `PR #233`: `0`자 `SEC-PROP-n`(`AMZN·MU·PANW·LLY`) 직후 본문 하위 섹션 연결(잔여 9사 116안건 `empty_src=0`), `AMZN` 전 CEO `ecd:PeoName` 간섭 해소(`$2.07M`, `YoY +29.62%` 복구; `NFLX·ILMN` 0·nil 제외), `TMO` 2열 보수위원회 서명표(`Scott M. Sperling`) 복구.
    - `PR #240·#241`: 이름·연도 표기 규칙 대신 법정 XBRL `ecd:PeoTotalCompAmt` 값으로 SCT PEO 행 앵커링(`anchor_peo_rows`), 내용 기반 Year 열·합계 항등식 Total 열·무제목 SCT 표 XBRL 인정 → 학습 표본 Say-on-Pay 품질 게이트 통과 **`2025 77→90/98`, `2024 66→77/95`**(기존 통과 값 무변경).
    - `PR #243`: `ImageRef` 메타 보존 + 1+2단계 결정론 이미지/본문 이사 추출 + 3단계 `DirectorImageFallback` 훅 구현.
- **향후 고도화 방안**: `partial 8`건 잔여 비표준 XBRL/HTML 보강, 청크별 상위 섹션 breadcrumb 메타 부여, 추가 공시(`DEFA14A`·`8-K`) diff 태깅.

---

## 5. 표가 아닌 그림(이미지)일 경우의 가능성과 대응 방안

- **실데이터 전수 스캔 결과 (파일럿 15사 DEF 14A HTML 원본 실측)**:
  - 15개 공시 전체에서 **`<img>` 총 2,788개**, 그중 **글자 없이 그림만 단독으로 들어간 `<td>` 셀이 1,822개**(`PANW` 617셀, `ORCL` 199셀, `WFC` 168셀, `LLY` 134셀, `AAPL` 133셀 등) 관측되었습니다.
  - **유형별 발생 가능성 및 실제 영향**:
    1. **핵심 보수표(SCT·PvP) 통이미지**: SEC Inline XBRL(`ecd:*`) 의무로 **사실상 0%(실측 0건)** — 보수 안건(`SAY_ON_PAY`) 판정 장애 0건.
    2. **위원회·독립성 매트릭스 셀 아이콘 (`ORCL·PANW·TSLA·TMO`)**: **매우 높음** — `ORCL` 독립성 체크마크(`greenbgtick.jpg`), `PANW` 위원장 전용 아이콘(`alt="...Committee Chair.jpg"`), `TSLA` 단일 원 아이콘(`ic_circle-pn.jpg`), `TMO` 대형 통이미지(`g66426g27a01.jpg`) 등으로 실제 이사 결측 및 `SYN-COMP-CHAIR-01` 미작동 위험이 반복 발생.
    3. **안건 번호 헤딩 배너 (`TSN·TMUS·PRU·JNJ·V·ABBV`)**: 결의문·권고 본문 역추적(`agenda_builder.py`, `#123`)으로 **106/106(100%)** 해소.
    4. **보조 도표·그래프 (`ORCL·SNOW·TMO·TSLA·WFC·PANW·MU`)**: PvP 추이·보수 믹스 차트 등으로 대부분 본문/표와 중복.
- **구현 완료된 단계적 대응 (`PR #243`, 1+2단계 결정론 → 3단계 플러그인 확장)**:
  1. **1단계 (`def14a_parser.py` `ImageRef` + `director_extract.py`)**: `rows`/`doc_id` 변경 없이 표·섹션·통이미지 `<table>`의 `<img>` `src`/`alt` 메타를 보존하고, `Independent` 열 이미지 체크마크(`ORCL` 5/5명 `False` 복구)·위원회 매트릭스 `alt`/범례 `src`(`PANW` `John M. Donovan` 복구)·단일 아이콘 표 비위원 `False` 확정(`TSLA Joe Gebbia` 복구, `chairs_unknown` 추측 금지) 적용.
  2. **2단계 (`director_extract.py`)**: `"each of its current members and director nominees, other than ..."` + 동성 이명 모호성 보호(`TSLA` 3/3명 `True` 복구) 및 위원회 전원 독립 문장 + 보수/감사위원회 보고서 서명 연동(`TMO` 6/9명 `True` 복구) → 파일럿 15사 사람 검수 라벨 **`331/369(89.7%) → 347/369(94.0%)`**(+16건, 오탐·회귀 0건).
  3. **3단계 플러그인 훅 (`DirectorImageFallback` Protocol, 기본 `None`)**: 1+2단계 후에도 결측이 남는 순수 통이미지 표(예: `TMO` 잔여 3명)에 한정해 추후 소형 Vision 구현체를 주입할 수 있도록 로스터·원문 `image_src` 검증·비덮어쓰기·`[image:<src>]` 출처 추적 가드와 함께 `EdgarSecProvider`까지 연결 완료.

---

## 6. 품질 게이트 실패와 파서 내 AI 도입 여부

- **결론**: **Block 2(구조 파싱)는 AI 없이 100% 결정론 코드 유지가 맞고, Block 3(표 추출)은 "결정론 우선 + `low confidence` 한정 소형 AI 폴백 + 코드 재검증"이 최적입니다.**
- **근거**:
  1. 25만~114만 자 원문 분할에 LLM을 쓰면 비용 폭증 및 `doc_id` 비결정성으로 인용 검증·캐시·감사 재현성이 붕괴합니다.
  2. 품질 게이트 실패가 모두 파서 버그는 아닙니다(예: `TSLA`는 SCT `"—"` + XBRL `nil`로 정상 Tier 1 보류; `PR #234`에서는 QualityGate XBRL 검증 통과 수치를 Auditor가 사전 검증 사실로 신뢰하도록 보정해 불필요한 재탐색 폭주를 `2.0 → 0~0.5회`로 해소했습니다).
  3. `comp_extract.py`의 `extract_sct(parsed, fallback: CompFallback | None)` 훅을 통해 `confidence == "low"` 소수 표에만 소형 모델 좌표 제안 + 원문 셀/XBRL 코드 재검증을 적용하는 것이 가장 안전합니다.

---

## 7. Planner의 Tier 1 검색 최대 5회 의미 및 적정성

- **현재 설정**: Tier 1 예산 `max_search_turns: 5`(쿼리당 `top_k: 2`, 추가 근거 상한 8건), Tier 2 예산 `max_search_turns: 2`(상한 4건), Tier 3 `skip_investigation: true`.
- **실측 관찰 및 개선 (`PR #234·#242`)**:
  - 검색(`ReadOnlyToolkit`) 자체는 로컬 BM25라 API 비용이 `0`원이며, 사전 Tier 1 비중은 낮습니다.
  - 실전 비용을 결정하는 주원인은 초기 검색 5회보다 **Auditor의 반복 `replan_search`**였습니다. `PR #234`(재탐색 1샘플 절감 + Auditor 기준 보정)로 `AAPL·WELL`은 `replan=0`(4호출), `SNOW`는 `replan=1`(7호출, 실제 PvP 표 + 각주 9 확보)로 안정화됐고, `PR #242`에서는 감사가 요청한 검색어가 이미 제공된 근거 묶음 밖의 신규 문서를 하나도 찾지 못하면 재계획 패스를 건너뛰고 즉시 보류하도록 차단했습니다(사람 지시·답변·추가 공시 재실행은 예외).
- **적정성 판단**: 현 `5회` 설정은 유지하되, 향후 106곳 본실험 로그에서 사전 Tier 1의 4·5번째 쿼리 신규 근거 적중률을 측정해 `3~4회` 축소 여부를 결정하는 것이 합리적입니다.

---

## 8. 벡터 임베딩 + BM25 하이브리드 및 Re-ranker 적용 가능성

- **BM25 + Dense 벡터 하이브리드**:
  - `tools/retrieval.py`에 이미 **BM25(섹션·각주 `2x`, 하위 `table` 상속 제목 `1x`, 초소형 표 `avgdl` 하한, 도메인 동의어 `0.35`) + 문자 3-gram + 외부 `dense_scorer` RRF + 정규화 융합**이 구현되어 있고, `PR #231·#232`에서 15회+ 반복 내비바 제거·초소형 표 역전 차단·주주제안/정관변경 `prefer_footnotes=False`까지 추가했습니다.
  - 현재 BM25+3-gram+앵커 조합만으로 공식 각주 **Recall@5 32/32(100%)**를 유지하며 `MSFT PROP-5/6`, `AMZN PROP-4`, `SNOW PROP-5` 서술 본문도 정상 복구되었습니다. `pgvector` Dense 임베딩은 CD&A 서술형 철학 탐색·타 기업 유사 선례 검색에서 체감 효과가 큽니다.
- **Re-ranker 도입 가능성**: 106곳 본실험 오답 중 "검색 누락" 비중을 먼저 계측한 뒤, 검색 실패가 유의미할 때만 후보 15~20건 대상 Cross-Encoder 재정렬을 도입하는 것이 지연·의존성 대비 합리적입니다.

---

## 9. Drafter 요약 `2문장 → 공백 포함 300자 이내` 검토 의견

- **비블라인드 6사 86안건 실측 (`selected_draft.summary`)**: 최소 46자 · 중앙값 123자 · 평균 121.7자 · 90백분위 183자 · 최대 315자 (**86건 중 85건 = 98.8%가 이미 300자 이내**).
- **검토 의견 및 반영 (`PR #244`)**: Pydantic `max_length=300` 하드 검증은 305자 출력 시 불필요한 `_schema_repair` LLM 호출을 유발하므로, `DRAFTER_SYSTEM_PROMPT` Rule 9에 **Soft 지침(`<=300 chars including spaces, ideally <=2 sentences`)**으로 반영 완료했습니다.

---

## 10. 미측정 항목 정리 및 파일럿 실검증 결과 · 기록 전략

- **2026-12-14~15 완료된 파일럿 실검증 실적 (파일럿 `12/15 = 80%` 실 LLM 검증 완료)**:
  - **경로 A (전 안건 데모 캐시 6사 86안건)**: `LLY·NVDA·ORCL·PANW·TSLA·WFC` (`data/cache/demo/real_*.json`)
  - **경로 B (무상태 블라인드 `B2'` vs `B3` 6사 `SAY_ON_PAY`, `anonymize=True`, 누수 `0`건)**:

| 배치 (코드 시점) | 대상 2사 (정답) | 소요 시간 | 총 호출 (`B3` 평균) | `B3` Auditor 통과 | `B3` `Tier 1` | 비고 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| 1차 (`PR #234` 전) | `MSFT`(FOR) · `TMO`(AGAINST) | 53분 41초 | 28회 (`12.5회`) | `0/2` | `100%` | 완벽주의 `replan=2`·`YoY 20%` 오탐 발견 → `#234` 수정 |
| 2차 (`PR #234` 후) | `AMD`(FOR) · `AAPL`(FOR) | 18분 9초 | 16회 (`6.0회`) | `1/2` | `50%` | `AAPL` 4호출 `T3 FOR` 정확 / `AMD` `engagement_flag` 데드락 발견 → `#235` 수정 |
| 3차 (`PR #235` 후) | `SNOW`(AGAINST) · `WELL`(AGAINST) | **15분 55초** | **14회 (`5.5회`)** | **`2/2 (100%)`** | **`0%`** | `SNOW` 1회 재탐색으로 PvP+각주9 확보 / `WELL` 4호출 `T2 AGAINST` (`B2'`는 둘 다 `T1`) |

  - 누적 무상태 블라인드 6사 반대 포착률 **`3/3(100%)`**, 인용 지지율 **`100%`**. `PR #233`·`#238`·`#240~#244` 머지 완료로 파일럿 잔여 3사(`AMZN`·`MRVL`·`MU`) 즉시 실행 가능 상태였고, 2026-12-16에 3곳을 실행해 `15/15`를 마쳤습니다(`docs/log/2026-12-16.md`).
- **남은 미측정 항목 (12/16 `v0.9` 동결 이후 본실험 핵심)**:
  1. **평가 홀드아웃 106곳(`data/targets/eval_2026.csv`, 봉인 유지)**: `B0~B3`·`B2′` 포착률(>=90%), 사람 검토량(<=60%, Tier 1 <=20%), `B3−B2′`(+10%p)·McNemar p-value, 소거 4종, 비용 절감률 (`#31`·`#32`)
  2. **주장 50건 2인 교차 근거 지지율(>=90%)·Cohen's κ 및 주총 1건 API 비용 실측** (`#33`)
  3. **미세 엣지 1줄 보강**: `WELL B2'`에서 발견된 1,000% 이상 쉼표 표기(`"3,964.64% YoY"`) `_CLAIM_YOY_RE` 매칭 보완
- **기록 원칙**: 경로 A(전 안건 6사), 경로 B(무상태 블라인드 워크플로 `B2'` vs `B3`), 최종 API/CLI 홀드아웃 106사 결과는 실행 경로가 다르므로 **단일 수치로 섞지 않고 경로별로 분리해 병기**합니다.

---

## 11. 마지막 블럭(Block 13)의 의결권 대행 플랫폼 업로드 연계 가능성

- **실무 프로세스와의 정합성**: 기관투자자 실무에서는 AI 에이전트가 주총 플랫폼에 직접 표를 송신하지 않고, 승인 완료 후 **(a) 대행사 표준 CSV 업로드 후 담당자 최종 확인·전송**하거나 **(b) Enterprise API/SFTP 연동 시에도 권한 분리 + 이중 결재(Maker-Checker) + Dry-Run 검증**을 거칩니다.
- **결론**: `AGENTS.md` 금지 규칙 및 이슈 `#214` 합의대로 **실제 투표 제출 기능은 구현하지 않습니다.** 현행 Block 13(`engine/approval.py`, `db/vote_records.py`)의 수식 주입 방지 CSV + N-PX XML 초안 + append-only `vote_records` 원장(Stage B)을 유지하고, 향후 운영 고도화 시 `VoteRecordStore` 뒤에 대행사 API 어댑터·이중 승인·`record_key` 멱등성 키를 붙이는 단계적 확장(Stage A)을 [`docs/architecture.md`](./architecture.md) 6절에 반영했습니다.
