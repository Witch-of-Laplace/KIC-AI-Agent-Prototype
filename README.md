# KIC 의결권 직접 행사 지원 Agent (Prototype)

> **등급은 조사 결과로 코드가 정하고, 결정은 사람이** — 미국 회사의 주총 안내서(위임장 설명서, DEF 14A)를 읽고 담당자가 깊게 볼 안건만 골라 주는 AI Agent

DACON 국부펀드 KIC AI 에이전트 공모전 · 팀 독서삼매경 (김영건, 박승호)

| 바로 가기 | |
|---|---|
| **프로토타입** | https://kic-ai-agent-voting-prototype.streamlit.app/ (로그인 없이 열립니다. 잠든 상태면 "Yes, get this app back up!"을 누르세요) |
| **실행 방법** | [아래 3장](#3-실행-방법) · 자세한 것은 [데모 런북](docs/demo_runbook.md) |
| **5분 요약** | [docs/guide/00-summary.md](docs/guide/00-summary.md) |

## 0. 한눈에 보기

![미열람 주총 목록 화면](docs/images/inbox.png)

1. **새 주총 공시를 가져오면 AI가 바로 분석합니다.** KIC가 가진 종목의 공시를 SEC EDGAR에서 찾고, 안건마다 원문을 조사해 찬반 의견 초안을 씁니다.
2. **안건을 세 단계로 나눕니다.** 위험하거나 확실하지 않은 안건은 Tier 1(직접 검토), 살펴볼 점이 있으면 Tier 2(요약 검토), 신호가 없으면 Tier 3(정책 확인)입니다. 등급은 AI가 아니라 코드가 조사 결과로 정합니다.
3. **결정은 사람이 합니다.** 모든 주장에는 원문 위치가 붙고, 담당자가 사유를 적고 승인해야 확정됩니다. 투표를 실제로 제출하는 기능은 없습니다.

배포판은 비용 때문에 새 분석을 꺼 두고, 실제 AI로 미리 분석한 9곳(`AMZN·LLY·MRVL·MU·NVDA·ORCL·PANW·TSLA·WFC`)을 보여 줍니다. 승인·수정·결과 파일 받기는 모두 써 볼 수 있습니다.

---

## 1. 폴더 구조와 주요 파일

| 위치 | 내용 | 먼저 볼 파일 |
|---|---|---|
| `app/` | 담당자 화면(Streamlit)과 새 공시 자동 분석 | `streamlit_app.py`(화면), `auto_analyze.py`(공시 찾기→바로 분석), `real_jobs.py`(분석 작업), `queue_worker.py`(하루 한 번 도는 워커), `llm_mode.py`(AI 켜기·끄기) |
| `src/kic_proxy_agent/graph/` | Agent의 흐름(LangGraph) | `meeting_graph.py`(주총 전체), `agenda_graph.py`(안건 하나: 계획→조사→초안→감사) |
| `src/kic_proxy_agent/ingest/` | SEC 공시 수집·파싱·추출 | `edgar_client.py`, `def14a_parser.py`, `comp_extract.py`, `director_extract.py`, `proxy_queue.py` |
| `src/kic_proxy_agent/engine/` | 규칙으로 정하는 부분(AI 아님) | `tier_engine.py`(등급), `quality_gate.py`, `red_flags.py`, `approval.py`, `audit_chain.py` |
| `src/kic_proxy_agent/llm/` | AI 호출 | `real_client.py`(Claude·GPT·Gemini), `claude_cli.py`(구독 CLI), `prompts.py`, `metering.py`(토큰·비용 기록) |
| `src/kic_proxy_agent/db/`, `tools/` | 저장소와 읽기 전용 도구 | `postgres_store.py`, `tools/retrieval.py`(원문 검색), `tools/memory.py`(선례) |
| `src/kic_proxy_agent/schemas.py` | 모든 데이터 형식(Pydantic) | — |
| `config/rules.yaml` | 등급 규칙과 임계값 | — |
| `data/demo_cache/` | 배포판이 보여 주는 실제 분석 결과 9곳 | — |
| `data/targets/`, `data/labels/` | 평가 표본(15곳·106곳)과 사람이 검수한 정답 라벨 | — |
| `eval/` | 평가 도구(기준선 비교·라벨 채점·임계값 보정) | `benchmark.py`, `report.py` |
| `tests/` | 단위·통합 테스트(AI·SEC는 가짜나 캐시로 대체) | — |
| `scripts/` | 데모·실측 실행 스크립트 | `run_demo.py`(가상 A·B사), `run_real_meeting.py`(실제 회사 1곳), `measure_*.py`(추출 정확도 측정) |
| `docs/` | 설계 문서·안내서·작업 일지 | `architecture.md`, `decisions.md`, `guide/` |
| `Dockerfile`, `docker-compose.yml` | 운영형 실행(앱+Postgres) | — |

## 2. 사용 기술

| 분야 | 기술 |
|---|---|
| 언어·데이터 형식 | Python 3.12, Pydantic 2 |
| Agent 흐름 | LangGraph(분기·재계획 상한·사람 승인 대기 `interrupt`) |
| AI 모델 | Claude(계획·초안·종합), GPT 또는 Claude Opus(교차 감사), 작은 모델(추출 보조). Gemini 한 회사 키로도 돌릴 수 있음. 구독 CLI(`claude_cli`)로 실험 |
| 공시 데이터 | SEC EDGAR(DEF 14A·8-K·13F·N-PX), Inline XBRL, OpenFIGI. httpx·BeautifulSoup·lxml |
| 검색 | BM25 + 3-gram을 RRF로 합친 읽기 전용 원문 검색 |
| 화면 | Streamlit(선택적 OIDC 로그인) |
| 저장 | 로컬 JSON(기본), Postgres + pgvector · `PostgresSaver`(운영형) |
| 배포·운영 | Streamlit Community Cloud(시연판), Docker Compose(앱+DB) |
| 품질 | pytest, ruff, GitHub Actions CI, gitleaks |

## 3. 실행 방법

설치 (Python 3.12, [uv](https://docs.astral.sh/uv/) 사용):

```bash
uv venv --python 3.12
uv pip install -e ".[dev,ui,llm,sec,db]"
```

**① 화면 실행 (API 키 없이)**: 배포판과 같이 실제 AI로 분석해 둔 9곳을 승인·수정합니다.

```bash
uv run streamlit run app/streamlit_app.py
```

**② 실제 AI로 새 공시 분석**: 아래 값을 **환경 변수**로 주고 실행합니다(앱은 `.env`를 읽지 않습니다. 배포판은 Streamlit Secrets에 같은 이름으로 넣습니다). 화면의 '새 주총 분석'에서 '새 공시 가져오기'를 누르면 KIC 보유 종목의 새 공시를 찾아 하루 한도(`KIC_AUTO_ANALYZE_LIMIT`, 기본 5건)까지 바로 분석합니다. 티커를 넣어 한 곳만 분석할 수도 있습니다.

```bash
export KIC_APP_LLM=real
export SEC_USER_AGENT="이름 이메일"     # SEC가 요구하는 연락처
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...   # 또는 LLM_BACKEND=gemini, GEMINI_API_KEY=...
export KIC_AUTO_ANALYZE_LIMIT=1         # 시험할 때는 1건
uv run streamlit run app/streamlit_app.py
```

`python app/llm_mode.py`로 돈을 쓰지 않고 설정을 먼저 점검할 수 있습니다. 회사 한 곳 분석은 정가 기준 1~2달러 정도입니다(실측: 마이크론 14개 안건 $1.57).

**③ 테스트와 가상 데모**

```bash
uv run pytest -q                    # AI·SEC 네트워크 없이 돕니다
uv run python scripts/run_demo.py   # 가상 A·B사로 기획서 시나리오 1~5
```

uv를 쓸 수 없는 PC에서는 일반 Python 가상환경에서 `python -m pytest -q`로 같은 테스트를 돌립니다(`PYTHONPATH=src`).

<details><summary>실데이터 수집·평가 명령 (재현용)</summary>

`.env`의 `SEC_USER_AGENT`가 필요하고, 캐시가 있으면 `--offline`으로 다시 돌립니다.

```bash
uv run python -m kic_proxy_agent.ingest kic --since 2024-01-01            # KIC 13F·N-PX
uv run python -m kic_proxy_agent.ingest batch data/targets/eval_2026.csv --offline   # 블록 1~4 일괄
uv run python scripts/run_real_15.py --demo-cache data/cache/demo          # 15곳 완주 + 데모 캐시
uv run python -m eval.evaluate_labels score --labels data/labels/extraction_labels_15_2026.json --batch-dir data/cache/batch
uv run python -m eval.l2_calibrator calibrate --kic-dir data/cache/kic --batch-dir data/cache/batch_eval --edgar-cache-dir data/cache/edgar --out data/targets/l2_calibration_2024_2025.json
uv run python -m eval.report run --batch-dir data/cache/batch_eval --targets data/targets/eval_2026.csv --live --out outputs/eval_report.json --md-out outputs/eval_report.md
```

`--live`를 빼면 가짜 AI(Mock)로 돕니다. `data/cache/`·`outputs/`·`.env`는 커밋하지 않습니다.
</details>

Docker로 앱과 Postgres를 함께 띄우는 방법, Streamlit Cloud 배포, 로그인 설정은 [데모 런북](docs/demo_runbook.md)에 있습니다.

---

## 4. 기획서 13개 블록 ↔ 코드 매핑 (2026-12-17 기준)

| 블록 | 책임 | 코드 위치 | 현재 상태 |
|---|---|---|---|
| 1 감지·수집 | DEF 14A·DEFA14A·8-K, 4분기 13F+N-PX+외부 CSV 대기열, sha256 무결성 검증 | `tools/sec_ingest.py`, `ingest/edgar_*.py`, `ingest/proxy_queue.py`, `ingest/kic_filings.py`, `ingest/security_map.py` | **실데이터** (#237·#239, `--offline` 재실행) |
| 2 파싱 | DEF 14A 섹션·표·각주 `doc_id`, Inline XBRL, `ImageRef` 메타 | `ingest/def14a_parser.py` | **실데이터** (#12·#243) |
| 3 추출 | SCT 보수표(XBRL 값 앵커링+mini 폴백), 이사(이미지/본문+플러그인 훅), PvP TSR, 안건 생성 | `ingest/comp_extract.py`, `ingest/director_extract.py`, `ingest/agenda_builder.py` | **실데이터** (#13·#14·#240~#243·#247) |
| 4 품질 게이트 | SCT↔XBRL PEO 보수 대조, 실패·보류 시 Tier 1 | `engine/quality_gate.py` | **실데이터** (#15·#85) |
| 5 사전 Tier | L1~L3 규칙, 레드 플래그 6종, 유형×13F 비중, 전년 지지율, 위임장 경쟁 | `engine/tier_engine.py`, `engine/red_flags.py`, `engine/pretier_inputs.py`, `config/rules.yaml` | **실데이터** 입력 연결 (#11·#16) |
| 6~9 Planner·Investigator·Drafter·Auditor | 가설·예산, 읽기 전용 검색(BM25+3-gram RRF), 한국어 초안·300자 요약, 교차 감사·수리 경로 | `graph/agenda_graph.py`, `tools/retrieval.py`, `llm/` (`korean_text.py`, `metering.py`) | **실 LLM 클라이언트** + 0원 점검 CLI (#242·#244·#247·#264·#270) |
| 10 Tier 확정 | 코드·조사 결과로 재판정(하향 가능, 하한 유지), 대행사 가상 권고 차이, Tier 3 표본 10% | `engine/tier_engine.py` | 구현 완료 (#238) |
| 11 Synthesis | 보수안↔보수위원 선임 모순 → Block 9 재검증 | `graph/meeting_graph.py` | 실 LLM 연결 (#23) |
| 12 담당자 승인 | `interrupt` 대기·재개, 메뉴 4개·한국어 초록·결정 수정, 선택적 OIDC 로그인·역할·2인 결재·알림 | `graph/meeting_graph.py`, `app/streamlit_app.py`, `app/abstract.py`, `engine/approval.py`, `engine/notify.py` | **Streamlit UI 개편·운영 통제 완료** (#188·#190·#206·#260·#267) |
| 13 산출물 | 결재 요약 MD, 투표 지시 CSV(수식 주입 차단), N-PX XML 초안, 선례 생애주기 | `graph/meeting_graph.py`, `db/vote_records.py` | 구현 완료 (#25·#213) |
| 메모리 | 선례·교훈·해시 체인 감사 로그(`pg_advisory_xact_lock`), 작년 KIC N-PX 선례(candidate) | `tools/memory.py`, `engine/audit_chain.py`, `db/postgres_store.py`, `engine/precedent_lookup.py` | `DATABASE_URL` 있으면 Postgres+pgvector/`PostgresSaver`, 없으면 로컬 JSON (#19·#24·#190) |
| 평가 | B0~B3·B2′, 소거 4종, 누수 방지(임원 단독 성 마스킹·수치 교란), L2 보정, 라벨 채점, 근거 지지율 | `eval/benchmark.py`, `eval/report.py`, `eval/l2_calibrator.py`, `eval/evaluate_labels.py`, `eval/support_eval.py` | CLI 구현 완료, **실 LLM 본실험 대기** (#31·#32·#33·#247) |

경로는 `src/kic_proxy_agent/` 기준입니다. 실제 LLM 실험은 구독 CLI(`LLM_BACKEND=claude_cli`, Sonnet·Opus·Haiku) 또는 API 키 경로(기본 Claude `claude-sonnet-5-5`·GPT `gpt-4o`·`gpt-4o-mini`, `KIC_CLAUDE_MODEL`·`KIC_GPT_MODEL`·`KIC_MINI_MODEL`로 변경, `python app/llm_mode.py`로 0원 사전 점검, `#270`)를 씁니다. 앱은 `KIC_APP_LLM`을 비우면 저장된 실제 LLM 결과 9곳만 승인·수정하고, `real`은 실제 분석, `mock`은 개발용입니다. 모든 호출은 `CostTracker`·`LLMMeter`에 기록되고 응답은 `data/cache/llm/`에 캐시됩니다.

---

## 5. 코드로 강제되는 불변식 (Invariants)

1. **조사 결과로 Tier 재판정**: 사전 Tier는 탐색 예산만 정하고, 최종 Tier는 조사 신호(반대 초안·찬반 불일치·감사 실패·선례 상충 등)로 다시 정합니다. 신호가 없으면 사전 Tier보다 낮아질 수 있고 하향 사유를 남깁니다. 하한은 품질 게이트 실패·위임장 경쟁 Tier 1, 범위 밖 안건·표본 오류 유형 Tier 2입니다.
2. **인용 없는 주장 불가**: `validate_citations_deterministic()`가 원문 `doc_id`·규칙 `rule_id` 존재를 코드로 검증합니다. 원문에 없는 수치는 만들지 않고 비워 둡니다(예: 평균 출석률을 이사별 값으로 쓰지 않음, 겸직 항목이 없으면 0이 아니라 모름).
3. **폭주 방지·격리**: 재계획 2회 상한(초과 시 판단 보류 + Tier 1), API 3회 재시도, 외부 문서는 데이터 칸으로 격리, 모든 도구는 읽기 전용이며 **투표 제출 기능은 없습니다**.
4. **사유 없는 선례 미확정**: 승인 사유가 있어야 `confirmed`. 작년 N-PX 선례는 사유가 없으므로 항상 `candidate`입니다.
5. **조용한 오류 대응**: 품질 게이트 실패·추출 불확실은 Tier 1, Tier 3 표본 10% 검사에서 오류가 나오면 해당 유형을 Tier 2로 격상합니다.

---

## 6. 지금까지 측정한 결과

표본: 파일럿 15곳(`data/targets/pilot_15_2026.csv`), 평가 106곳(`data/targets/eval_2026.csv`), 정답 라벨 `data/labels/extraction_labels_15_2026.json`(15곳 원문 HTML·Inline XBRL 사람 검수, 이사 123명·각주 질의 32건).

| 항목 | 결과 | 날짜 · 출처 |
|---|---|---|
| #7 미국 N-PX 재집계 (2024~26) | 전체 3,889건(13F 12분기 8,510행) → 비-DEF 14A 175개 CIK 제외 미국 DEF 14A **1,873건**(`say_on_pay` **1,872건** 중 반대 **213건·11.38%**; 2024 11.16% · 2025 13.39% · 2026 9.69%) | `data/targets/us_npx_summary.json` (#7) |
| #7 N-PX 안건 매칭 검수 (표본 100건) | **97/100 = 97.00%** 통과 (목표 ≥95%, 매칭 정밀도 97/97, 평가 106곳 `SAY_ON_PAY` 106/106; 미매칭 3건 전부 `false`) | 12-02 PR #139·#141, `npx_audit_100.csv` |
| #13 SCT 보수 표 추출 | **15/15 = 100%** (목표 ≥95%) | 11-29 PR #125, 11-30 재채점 #14 코멘트 |
| #18 각주 검색 Recall@5 | **32/32 = 100%** (목표 ≥90%) | 11-29 PR #125 |
| #14·#243 이사 추출(겸직·출석 / 3속성 합산) | 겸직·출석 **123/123(100%)**, 독립성·보수위원장·출석 합산 **347/369(94.0%)** | 12-02 PR #136·#143, 12-15 PR #243 |
| 106곳 오프라인 일괄 수집(블록 1~4) | **ok 98 / partial 8 / failed 0** (partial은 원문 자체 불일치·XBRL 없음 등 의도된 보류) | 11-28 PR #122, 12-02 PR #136 |
| 파일럿 15곳 실 LLM 완주 및 배포 번들 | **15/15 완주**(12-16 `AMZN·MRVL·MU` 보수안 3/3 일치), 배포 웹 실제 번들 **9곳**(`AMZN·LLY·MRVL·MU·NVDA·ORCL·PANW·TSLA·WFC`, `1.63 MB`, 한국어 100%) | 12-16 PR #258·#259, 12-17 PR #271 |
| 누수 방지·수치 교란 검증 | 파일럿 누수 **0/15**(임원 단독 성·대칭 감사 포함), 품질 게이트 15/15 보존, 교란 13/13 원문·사실 동기화 | 11-29 PR #127, 12-15 PR #247 |
| L2-COMP-01 실데이터 발동 | PvP TSR 추출 65/67 보수 안건(구 30% 기준 **11/106곳**·파일럿 2/15; 20% 보정 후 파일럿 **3/15**) | 12-02 PR #135·#143 |
| #17 L2 임계값 역추정 (2024~25) | 결합 278건(반대 40) · 최고 F1 YoY **≥20.0%** (F1 24.39%, Recall 25.0%, 표시 15.11%) `config/rules.yaml` v0.3.0 반영 | 12-02 PR #143, #17 코멘트 |
| B0~B3·B2′ 포착률·검토량·근거 지지율 | **미측정 — 실 LLM 본실험(#31·#32·#33) 대기** | — |

---

## 7. 생성형 AI · AI 개발 도구 활용 내역 (기획서 p.8, p.10)

**사용 도구**
- **Claude Code (Anthropic)**: 김영건 주 사용. 이슈 단위 구현·테스트·PR 작성, 실원문 대조 디버깅. 커밋의 `Co-Authored-By: Claude …`·`Claude-Session` 줄로 기록이 남아 있습니다.
- **Antigravity (agy)**: 박승호 주 사용. 같은 규칙 파일(`AGENTS.md`)을 읽고 구현·리뷰·실데이터 점검에 사용했습니다.
- **Claude 리뷰봇 (GitHub Action)**: `.github/workflows/claude-review.yml`. PR을 Ready for review로 바꿀 때와 댓글에 `@claude`를 쓸 때만 돌며, 버그·원문에 없는 값·완료 기준 테스트 누락만 지적합니다.
- **서비스 안의 LLM**: Agent 본체(Block 6~9·11)는 역할별로 Claude를 호출합니다(계획·초안·종합 Sonnet, 감사 Opus, 추출 Haiku. 실험은 구독 CLI `LLM_BACKEND=claude_cli`로 실행, §4). 처음 계획한 GPT 감사는 Claude Opus로 바꿨고 이유는 `docs/decisions.md`에 있습니다. 이는 개발 도구와 별개인 제품 기능입니다.

**활용 범위**
- 13개 블록 Walking Skeleton 초안, EDGAR 수집·DEF 14A 파서·추출기, 평가 CLI 구현과 테스트 작성
- 사후 리뷰: 상대가 머지한 PR을 AI로 훑어 문제를 이슈로 등록(#52·#72 등)
- 병렬 작업: 서로 독립인 이슈를 별도 git worktree의 하위 에이전트에게 나눠 맡기고, 사람이 결과 PR을 확인

**검증 방식**
- 완료 기준은 명령으로 확인합니다. CI(`ruff`·`pytest`·`gitleaks`)가 빨간불이면 머지하지 않습니다. (폴더별 담당 파일 검사는 PR #245로 공동 소유 전환 시 제거)
- 단위 테스트에서 LLM·SEC 네트워크는 Mock/오프라인 캐시로 대체하고, 실원문 발췌를 회귀 테스트로 고정합니다.
- 추출 정확도는 사람이 원문을 직접 대조해 만든 정답 라벨(`verified_by_human=true`)로 채점합니다.
- 판단이 들어간 규칙(분모 정의, 모름 처리 등)은 `docs/decisions.md`에 한 줄씩 남기고, 라벨 기준·규칙 임계값·머지는 사람이 결정합니다.

**보안**
- `.env`·API 키는 커밋하지 않고(gitleaks), 에이전트는 `.env`를 읽거나 출력하지 않도록 `AGENTS.md`에 금지했습니다.
- `main` 직접 push 금지(브랜치 보호, CI 필수). 투표를 실제로 제출하는 기능은 만들지 않습니다.
- 데모 실행 스크립트에서 실명을 제거했고, 외부 공시 원문은 LLM 프롬프트에서 데이터 칸으로 격리합니다.

## 8. 문서 길잡이

| 목적 | 먼저 읽을 문서 |
|---|---|
| 5분 만에 프로젝트 전체 흐름 파악 | [5분 요약](docs/guide/00-summary.md) |
| 블록 1~13·메모리·평가를 처음부터 공부 | [처음 보는 사람을 위한 안내서 목차](docs/guide/README.md) |
| 쓰인 AI·검색·DB·운영·평가 기술·수식을 비유 없이 정리 | [기술·이론 기본서](docs/guide/tech-basics.md) |
| 시스템 구조·ERD·핵심 트러블슈팅 한눈에 보기 | [시스템 아키텍처](docs/architecture.md) |
| 설계·운영 11대 질문의 짧은 답과 기술 근거 | [아키텍처·운영 Q&A](docs/technical_qa.md) |
| 로컬·Streamlit Cloud·Docker 실행, OIDC 로그인, 실제 LLM 켜기·끄기 | [데모 런북](docs/demo_runbook.md) |
| 주요 설계 결정·기획서 대비 변경 이력 | [설계 결정](docs/decisions.md) · [구현 계획](docs/implementation_plan.md) · [기획서 검증](docs/proposal_gap_audit.md) |
| 일자별 작업 기록 및 발표 초안 | [작업 로그](docs/log/) · [발표 초안](docs/presentation/outline.md) |

## 9. 외부 자료·이미지 출처

| 자료 | 출처 | 쓰는 곳 |
|---|---|---|
| 위임장(DEF 14A)·8-K·13F·N-PX 공시, XBRL | 미국 SEC EDGAR (`sec.gov`) | 분석 원문, 보유 비중, 작년 KIC 투표 |
| CUSIP → 종목 식별자 | OpenFIGI API | 보유 종목과 공시 연결 |
| KIC 로고 (`app/assets/kic_logo.svg`) | 한국투자공사 홈페이지 (`www.kic.kr`), 2026-12-16 내려받음, 색·모양 변경 없음 | 화면 왼쪽 위. 공모전 시연용이며 KIC의 공식 서비스가 아닙니다 |
