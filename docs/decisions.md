# 설계 결정 기록

에이전트는 작업 전에 이 파일을 읽는다. 결정 하나에 한 줄: 날짜 · 결정 · 이유.

- 2026-11-23 · 박승호의 Walking Skeleton(13개 블록 Mock 관통)을 기준 코드로 쓴다 · 이미 끝까지 돌고 기획서와 맞아 새로 짜는 것보다 빠름
- 2026-11-23 · 남은 일은 Protocol을 유지한 Stub → Real 교체로 진행한다 (SecIngestionProvider, AgentLLMClient, MemoryStore) · 두 사람이 서로 기다리지 않고 교체 가능
- 2026-11-23 · 팀 규칙은 AGENTS.md 하나에만 둔다 · Claude Code와 agy가 같은 규칙을 읽게
- 2026-11-23 · 본인 담당 파일 PR은 CI 통과 시 본인 머지, 상대는 사후 리뷰 · 2인·4주에서 승인 대기가 가장 큰 병목
- 2026-11-23 · Claude 리뷰봇은 Ready for review·@claude 호출 때만 돈다 · 김영건 구독 사용량 절약
- 2026-11-23 · CIK는 10자리(앞자리 0) 문자열로 정규화해 저장한다 (`normalize_cik`) · EDGAR URL·N-PX·13F 매칭 키를 통일
- 2026-11-23 · 주총 찬성률은 기본 찬성/(찬성+반대), 기권 포함 여부는 `support_pct(include_abstentions=)`로 호출부가 정한다 · L1 "지지율 70%" 규칙의 분모 정의를 출처에서 확인 전까지 열어 둠 (#16에서 확정)
- 2026-11-23 · Postgres 저장소는 모델을 JSONB payload로 두고 조회 컬럼은 generated column으로 만든다. DATABASE_URL이 있으면 Postgres/PostgresSaver, 없으면 로컬 JSON/MemorySaver · 스키마 변경 때 컬럼 동기화가 필요 없고, Mock 데모·테스트는 DB 없이 돈다
