# KIC 의결권 직접 행사 지원 Agent (Prototype)

> **위험 상향은 Agent가, 하향과 결정은 사람이** — 위임장 설명서(DEF 14A)를 읽고 사람이 깊게 볼 안건만 골라 주는 AI Agent

DACON 국부펀드 KIC AI 에이전트 공모전 · 팀 독서삼매경 (김영건, 박승호)

예선 기획서의 **13개 블록을 Mock으로 끝까지 관통(Walking Skeleton)** 시킨 뒤, Protocol을 유지한 채 Stub을 Real로 교체해 왔습니다. 지금은 **실제 SEC EDGAR 공시**로 15곳 파일럿·106곳 평가 표본을 수집·추출하고, 실제 LLM 클라이언트(키가 없으면 Mock 폴백)로 그래프를 돌릴 수 있습니다.
- 구현 계획: [docs/implementation_plan.md](./docs/implementation_plan.md) · 설계 결정: [docs/decisions.md](./docs/decisions.md) · 기획서 대비 검증: [docs/proposal_gap_audit.md](./docs/proposal_gap_audit.md) · 작업 로그: [docs/log/](./docs/log/)
- 발표 초안: [docs/presentation/outline.md](./docs/presentation/outline.md)

---

## 1. 기획서 13개 블록 ↔ 코드 매핑 (2026-12-02 기준)

| 블록 | 책임 | 코드 위치 | 현재 상태 |
|---|---|---|---|
| 1 감지·수집 | DEF 14A·DEFA14A·8-K, KIC 13F·N-PX, 8-K 5.07, CUSIP→OpenFIGI→CIK | `tools/sec_ingest.py`(`EdgarSecProvider`), `ingest/edgar_*.py`, `ingest/kic_filings.py`, `ingest/security_map.py` | **실데이터** (EDGAR 캐시·`--offline` 재실행) |
| 2 파싱 | DEF 14A 섹션·표·각주 `doc_id`, Inline XBRL | `ingest/def14a_parser.py` | **실데이터** (#12, 15/15 섹션 분할) |
| 3 추출 | SCT 보수 표(+mini 폴백), 이사 겸직·출석·독립성·위원회, PvP TSR, 안건 생성 | `ingest/comp_extract.py`, `ingest/director_extract.py`, `ingest/agenda_builder.py` | **실데이터** (#13·#14·#133) |
| 4 품질 게이트 | SCT↔XBRL PEO 보수 대조, 실패·보류 시 Tier 1 | `engine/quality_gate.py` | **실데이터** (#15·#85) |
| 5 사전 Tier | L1~L3 규칙, 레드 플래그 6종, 유형×13F 비중, 전년 지지율, 위임장 경쟁 | `engine/tier_engine.py`, `engine/red_flags.py`, `engine/pretier_inputs.py`, `config/rules.yaml` | **실데이터** 입력 연결 (#11·#16) |
| 6~9 Planner·Investigator·Drafter·Auditor | 가설·예산, 읽기 전용 검색(BM25+n-gram RRF), 초안, 교차 검토·수리 경로 | `graph/agenda_graph.py`, `tools/retrieval.py`, `llm/` | **실 LLM 클라이언트** + Mock 폴백 (#10·#18·#20~#22) |
| 10 Tier 확정 | 코드·조사 결과로 재판정(하향 가능, 하한 유지), 대행사 가상 권고 차이, Tier 3 표본 10% | `engine/tier_engine.py` | 구현 완료 |
| 11 Synthesis | 보수안↔보수위원 선임 모순 → Block 9 재검증 | `graph/meeting_graph.py` | 실 LLM 연결 (#23) |
| 12 담당자 승인 | `interrupt` 대기·재개, 사유 필수, 원문 위치·Tier 2 카드·담당자 질문 | `graph/meeting_graph.py`, `app/streamlit_app.py` | Streamlit UI: 주총 목록·승인·결정 이력 수정 (#25·#260) |
| 13 산출물 | 결재 요약 MD, 투표 지시 CSV(수식 주입 차단), 선례 생애주기 | `graph/meeting_graph.py` | 구현 완료 (#25) |
| 메모리 | 선례·교훈·감사 로그, 작년 KIC N-PX 선례(candidate) | `tools/memory.py`, `db/postgres_store.py`, `engine/precedent_lookup.py` | `DATABASE_URL` 있으면 Postgres+pgvector/`PostgresSaver`, 없으면 로컬 JSON (#19·#24) |
| 평가 | B0~B3·B2′, 소거 4종, 누수 방지(마스킹·수치 교란), L2 보정, 라벨 채점, 근거 지지율 | `eval/benchmark.py`, `eval/report.py`, `eval/l2_calibrator.py`, `eval/evaluate_labels.py`, `eval/support_eval.py` | CLI 구현 완료, **실 LLM 본실험 대기** (#31·#32·#33) |

경로는 `src/kic_proxy_agent/` 기준입니다. 실제 LLM 실험은 API 키 없이 Claude 구독 CLI(`LLM_BACKEND=claude_cli`)로 돌리며 역할별로 Claude Sonnet(Planner·Drafter·Synthesis)·Claude Opus(Auditor 교차 검토)·Claude Haiku(추출 폴백)를 씁니다(API 키 경로의 기본값은 Claude Sonnet·GPT-4o·GPT-4o-mini, `AGENT_MODEL`·`AUDITOR_MODEL`·`EXTRACTOR_MODEL`로 변경). 감사 모델을 GPT에서 Opus로 바꾼 것은 기획서와 다른 점이라 `docs/decisions.md`에 기록했고, 모든 호출은 `CostTracker`에 원화 비용으로 기록되고 응답은 `data/cache/llm/`에 캐시됩니다.

---

## 2. 코드로 강제되는 불변식 (Invariants)

1. **조사 결과로 Tier 재판정**: 사전 Tier는 탐색 예산만 정하고, 최종 Tier는 조사 신호(반대 초안·찬반 불일치·감사 실패·선례 상충 등)로 다시 정합니다. 신호가 없으면 사전 Tier보다 낮아질 수 있고 하향 사유를 남깁니다. 하한은 품질 게이트 실패·위임장 경쟁 Tier 1, 범위 밖 안건·표본 오류 유형 Tier 2입니다.
2. **인용 없는 주장 불가**: `validate_citations_deterministic()`가 원문 `doc_id`·규칙 `rule_id` 존재를 코드로 검증합니다. 원문에 없는 수치는 만들지 않고 비워 둡니다(예: 평균 출석률을 이사별 값으로 쓰지 않음, 겸직 항목이 없으면 0이 아니라 모름).
3. **폭주 방지·격리**: 재계획 2회 상한(초과 시 판단 보류 + Tier 1), API 3회 재시도, 외부 문서는 데이터 칸으로 격리, 모든 도구는 읽기 전용이며 **투표 제출 기능은 없습니다**.
4. **사유 없는 선례 미확정**: 승인 사유가 있어야 `confirmed`. 작년 N-PX 선례는 사유가 없으므로 항상 `candidate`입니다.
5. **조용한 오류 대응**: 품질 게이트 실패·추출 불확실은 Tier 1, Tier 3 표본 10% 검사에서 오류가 나오면 해당 유형을 Tier 2로 격상합니다.

---

## 3. 실행 방법

```bash
uv venv --python 3.12
uv pip install -e ".[dev,ui,llm,sec,db]"

uv run pytest -q                       # 단위·통합 테스트 (LLM·SEC는 Mock/캐시)
uv run python scripts/run_demo.py      # 기획서 데모 시나리오 1~5 (Mock 샘플 A사·B사)
uv run streamlit run app/streamlit_app.py   # 담당자 화면 (저장된 실제 결과 승인·수정, KIC_APP_LLM=mock이면 가상 A·B사)
```

uv를 쓸 수 없는 환경(예: 애플리케이션 제어 정책으로 uv Python이 막힌 PC)에서는 시스템 Python venv에서 `python -m pytest -q`로 같은 테스트를 돌립니다(`PYTHONPATH=src` 필요 시 지정).

실데이터 명령 (`.env`의 `SEC_USER_AGENT` 필요, 캐시가 있으면 `--offline`):

```bash
uv run python -m kic_proxy_agent.ingest kic --since 2024-01-01            # KIC 13F·N-PX
uv run python -m kic_proxy_agent.ingest batch data/targets/eval_2026.csv --offline   # 블록 1~4 일괄
uv run python scripts/run_real_15.py --demo-cache data/cache/demo          # 15곳 완주 + 데모 캐시
uv run python -m eval.evaluate_labels score --labels data/labels/extraction_labels_15_2026.json --batch-dir data/cache/batch
uv run python -m eval.l2_calibrator calibrate --kic-dir data/cache/kic --batch-dir data/cache/batch_eval --edgar-cache-dir data/cache/edgar --out data/targets/l2_calibration_2024_2025.json
uv run python -m eval.report run --batch-dir data/cache/batch_eval --targets data/targets/eval_2026.csv --live --out outputs/eval_report.json --md-out outputs/eval_report.md
```

`--live`를 빼면 Mock LLM으로 돕니다. `data/cache/`·`outputs/`·`.env`는 커밋하지 않습니다.

---

## 4. 지금까지 측정한 결과

표본: 파일럿 15곳(`data/targets/pilot_15_2026.csv`), 평가 106곳(`data/targets/eval_2026.csv`), 정답 라벨 `data/labels/extraction_labels_15_2026.json`(15곳 원문 HTML·Inline XBRL 사람 검수, 이사 123명·각주 질의 32건).

| 항목 | 결과 | 날짜 · 출처 |
|---|---|---|
| #7 미국 N-PX 재집계 (2024~26) | 전체 3,889건(13F 12분기 8,510행) → 비-DEF 14A 175개 CIK 제외 미국 DEF 14A **1,873건**(`say_on_pay` **1,872건** 중 반대 **213건·11.38%**; 2024 11.16% · 2025 13.39% · 2026 9.69%) | `data/targets/us_npx_summary.json` (#7) |
| #7 N-PX 안건 매칭 검수 (표본 100건) | **97/100 = 97.00%** 통과 (목표 ≥95%, 매칭 정밀도 97/97, 평가 106곳 `SAY_ON_PAY` 106/106; 미매칭 3건 전부 `false`) | 12-02 PR #139·#141, `npx_audit_100.csv` |
| #13 SCT 보수 표 추출 | **15/15 = 100%** (목표 ≥95%) | 11-29 PR #125, 11-30 재채점 #14 코멘트 |
| #18 각주 검색 Recall@5 | **32/32 = 100%** (목표 ≥90%) | 11-29 PR #125 |
| #14 이사 추출(겸직·75% 미만 출석) | **123/123 = 100%** (목표 ≥95%, 겸직 항목 생략 10건 라벨 `null` 확정 반영) | 12-02 PR #136·#143, #14 코멘트 |
| 106곳 오프라인 일괄 수집(블록 1~4) | **ok 98 / partial 8 / failed 0** (partial은 원문 자체 불일치·XBRL 없음 등 의도된 보류) | 11-28 PR #122, 12-02 PR #136 |
| 15곳 그래프 완주 (오프라인·Mock LLM) | **15/15 완주**, 품질 게이트 통과 14/15(TSLA는 CEO 보수 "—"·XBRL nil → 보수 안건 Tier 1) | 11-27 PR #103, #30 코멘트 |
| 데모 캐시 | **15/15** 파일, Streamlit 캐시 모드 렌더 예외 0 | 11-27 PR #103, #34 코멘트 |
| 누수 방지·수치 교란 검증 | 누수 **0/15**, 품질 게이트 15/15 보존, 교란 13/13 원문·사실 동기화 | 11-29 PR #127 |
| L2-COMP-01 실데이터 발동 | PvP TSR 추출 65/67 보수 안건(구 30% 기준 **11/106곳**·파일럿 2/15; 20% 보정 후 파일럿 **3/15**) | 12-02 PR #135·#143 |
| #17 L2 임계값 역추정 (2024~25) | 결합 278건(반대 40) · 최고 F1 YoY **≥20.0%** (F1 24.39%, Recall 25.0%, 표시 15.11%) `config/rules.yaml` v0.3.0 반영 | 12-02 PR #143, #17 코멘트 |
| B0~B3·B2′ 포착률·검토량·근거 지지율 | **미측정 — 실 LLM 본실험(#31·#32·#33) 대기** | — |

---

## 5. 생성형 AI · AI 개발 도구 활용 내역 (기획서 p.8, p.10)

**사용 도구**
- **Claude Code (Anthropic)**: 김영건 주 사용. 이슈 단위 구현·테스트·PR 작성, 실원문 대조 디버깅. 커밋의 `Co-Authored-By: Claude …`·`Claude-Session` 줄로 기록이 남아 있습니다.
- **Antigravity (agy)**: 박승호 주 사용. 같은 규칙 파일(`AGENTS.md`)을 읽고 구현·리뷰·실데이터 점검에 사용했습니다.
- **Claude 리뷰봇 (GitHub Action)**: `.github/workflows/claude-review.yml`. PR을 Ready for review로 바꿀 때와 댓글에 `@claude`를 쓸 때만 돌며, 버그·원문에 없는 값·완료 기준 테스트 누락만 지적합니다.
- **서비스 안의 LLM**: Agent 본체(Block 6~9·11)는 역할별로 Claude를 호출합니다(계획·초안·종합 Sonnet, 감사 Opus, 추출 Haiku. 실험은 구독 CLI `LLM_BACKEND=claude_cli`로 실행, §1). 처음 계획한 GPT 감사는 Claude Opus로 바꿨고 이유는 `docs/decisions.md`에 있습니다. 이는 개발 도구와 별개인 제품 기능입니다.

**활용 범위**
- 13개 블록 Walking Skeleton 초안, EDGAR 수집·DEF 14A 파서·추출기, 평가 CLI 구현과 테스트 작성
- 사후 리뷰: 상대가 머지한 PR을 AI로 훑어 문제를 이슈로 등록(#52·#72 등)
- 병렬 작업: 서로 독립인 이슈를 별도 git worktree의 하위 에이전트에게 나눠 맡기고, 사람이 결과 PR을 확인

**검증 방식**
- 완료 기준은 명령으로 확인합니다. CI(`ruff`·`pytest`·gitleaks·담당 파일 검사)가 빨간불이면 머지하지 않습니다.
- 단위 테스트에서 LLM·SEC 네트워크는 Mock/오프라인 캐시로 대체하고, 실원문 발췌를 회귀 테스트로 고정합니다.
- 추출 정확도는 사람이 원문을 직접 대조해 만든 정답 라벨(`verified_by_human=true`)로 채점합니다.
- 판단이 들어간 규칙(분모 정의, 모름 처리 등)은 `docs/decisions.md`에 한 줄씩 남기고, 라벨 기준·규칙 임계값·머지는 사람이 결정합니다.

**보안**
- `.env`·API 키는 커밋하지 않고(gitleaks), 에이전트는 `.env`를 읽거나 출력하지 않도록 `AGENTS.md`에 금지했습니다.
- `main` 직접 push 금지(브랜치 보호, CI 필수). 투표를 실제로 제출하는 기능은 만들지 않습니다.
- 데모 실행 스크립트에서 실명을 제거했고, 외부 공시 원문은 LLM 프롬프트에서 데이터 칸으로 격리합니다.

## 6. 외부 자료·이미지 출처

| 자료 | 출처 | 쓰는 곳 |
|---|---|---|
| 위임장(DEF 14A)·8-K·13F·N-PX 공시, XBRL | 미국 SEC EDGAR (`sec.gov`) | 분석 원문, 보유 비중, 작년 KIC 투표 |
| CUSIP → 종목 식별자 | OpenFIGI API | 보유 종목과 공시 연결 |
| KIC 로고 (`app/assets/kic_logo.svg`) | 한국투자공사 홈페이지 (`www.kic.kr`), 2026-12-16 내려받음, 색·모양 변경 없음 | 화면 왼쪽 위. 공모전 시연용이며 KIC의 공식 서비스가 아닙니다 |
