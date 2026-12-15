# KIC 의결권 직접 행사 지원 Agent

DACON 국부펀드 KIC AI 에이전트 공모전 · 팀 독서삼매경 (김영건, 박승호)
이 파일이 팀 규칙의 유일한 원본이다. Claude Code(CLAUDE.md의 @AGENTS.md)와 Antigravity(agy)가 모두 이 파일을 읽는다.
GEMINI.md는 만들지 않는다. 규칙을 다른 파일에 복제하지 않는다. 이 파일은 짧게 유지한다.

## 현재 상태와 방향
- 13개 블록이 Mock LLM·샘플 주총(A사·B사)·로컬 JSON 메모리로 끝까지 도는 골격이 있다.
- 남은 일은 인터페이스를 유지한 채 Stub을 Real로 바꾸는 것이다 (docs/implementation_plan.md).
  - `SecIngestionProvider`: `SampleSecProvider` → `EdgarSecProvider`
  - `AgentLLMClient`: `MockAgentLLMClient` → `RealAgentLLMClient`
  - `MemoryStore`: `LocalJsonMemoryStore` → Postgres 구현, `MemorySaver` → `PostgresSaver`
- 새 구현은 기존 Protocol을 따르고, 기존 Mock 경로와 테스트를 깨지 않는다.

## 명령
- 설치: `uv venv --python 3.12 && uv pip install -e ".[dev,ui]"`
- 테스트: `uv run pytest` / 데모: `uv run python scripts/run_demo.py`
- 정리: `uv run ruff check --fix <파일> && uv run ruff format <파일>`

## 담당
- 김영건 (블록 1~5, 10, 12 화면, 13 출력, 저장소):
  `src/kic_proxy_agent/tools/sec_ingest.py`, `src/kic_proxy_agent/ingest/`, `src/kic_proxy_agent/engine/`,
  `src/kic_proxy_agent/tools/memory.py`, `src/kic_proxy_agent/db/`, `app/`
- 박승호 (블록 6~9, 11, 재계획 그래프, LLM, 평가):
  `src/kic_proxy_agent/graph/agenda_graph.py`, `src/kic_proxy_agent/llm/`, `src/kic_proxy_agent/tools/retrieval.py`, `eval/`
- 공동 (고치기 전에 상대에게 알린다): `src/kic_proxy_agent/schemas.py`, `src/kic_proxy_agent/graph/meeting_graph.py`,
  `src/kic_proxy_agent/graph/state.py`, `config/`, `data/samples/`, `tests/`, `scripts/`, `docs/`

## 작업 시작 전에 읽을 것
1. 맡은 이슈 (`gh issue view <번호>`)
2. `docs/decisions.md` (설계 결정)
3. 바꿀 부분의 Protocol과 `schemas.py` 모델

## 작업 방식
- 완료 기준은 항상 명령으로 확인한다. 직접 실행해 보지 않은 코드는 PR로 올리지 않는다.
- 계획부터 보여 주기는 여러 파일이나 `schemas.py`를 건드릴 때만. 한 문장으로 설명되는 수정은 바로 구현한다.
- 테스트 먼저는 순수 로직(규칙·Tier·파서·추출·계산)에만. 화면·스크립트는 구현 후 테스트.
- 단위 테스트에서 LLM과 SEC 네트워크는 Mock/캐시로 대체한다.
- 숫자·근거는 원문 위치(doc_id·section)와 함께 다룬다. 원문이나 샘플에 없는 값은 만들지 않는다.
- 핵심 불변식(인용 없는 주장 불가, 재계획 2회 상한, 사유 없는 선례 미확정)은 깨지 않는다.
  최종 Tier는 조사 결과로 다시 정한다(사전 Tier보다 낮아질 수 있음). 하한: 게이트 실패·위임장 경쟁 Tier 1, 범위 밖 안건·표본 오류 유형 Tier 2.
- 같은 수정 요청이 두 번 실패하면 대화를 새로 시작하고 요청을 다시 쓴다.
- AI 리뷰 지적은 정확성·완료 기준에 관한 것만 반영한다.

## 브랜치·PR
- 브랜치 이름과 커밋은 GitHub 이슈 번호를 쓴다: `feat/<번호>-<짧은이름>`, Conventional Commits.
- PR은 400줄 이하 (`data/`, lock 파일 제외). 같은 블록의 작은 이슈는 PR 하나로 함께 닫아도 된다.
- 본인 담당 파일만 바꾸고 CI가 통과하면 바로 본인이 머지한다. 상대는 24시간 안에 훑고, 문제는 이슈로 남긴다.
- 머지 전 상대 승인이 필요한 경우: `schemas.py` 필드 이름 변경·삭제·타입 변경, `AGENTS.md` 변경.
- 두 사람 코드를 같이 고치는 통합 작업은 PR에 `integration` 라벨을 붙인다. 이때만 상대 담당 파일을 고칠 수 있다.
- CI가 빨간불이면 머지하지 않는다.

## 데이터 형식(schemas.py) 변경
- Optional 필드·새 모델 추가: 한 사람으로 충분하다. 기존 샘플·테스트가 그대로 통과해야 한다.
- 이름 변경·삭제·타입 변경: 두 사람 승인 + `data/samples/`·테스트 갱신을 한 PR로.
- 결정 이유는 `docs/decisions.md`에 한 줄 남긴다.

## 기록
- `docs/log/YYYY-MM-DD.md`에 하루 3줄: 한 일 / 막힌 것 / 상대에게 필요한 것. 승인 없이 바로 커밋해도 된다.

## 금지
- `.env` 읽기·출력·커밋
- `main` 직접 push
- `integration` 라벨 없이 상대 담당 파일 수정
- 투표를 실제로 제출하는 기능 추가
