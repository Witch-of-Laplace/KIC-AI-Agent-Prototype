# 설계 결정 기록

에이전트는 작업 전에 이 파일을 읽는다. 결정 하나에 한 줄: 날짜 · 결정 · 이유.

- 2026-11-23 · 박승호의 Walking Skeleton(13개 블록 Mock 관통)을 기준 코드로 쓴다 · 이미 끝까지 돌고 기획서와 맞아 새로 짜는 것보다 빠름
- 2026-11-23 · 남은 일은 Protocol을 유지한 Stub → Real 교체로 진행한다 (SecIngestionProvider, AgentLLMClient, MemoryStore) · 두 사람이 서로 기다리지 않고 교체 가능
- 2026-11-23 · 팀 규칙은 AGENTS.md 하나에만 둔다 · Claude Code와 agy가 같은 규칙을 읽게
- 2026-11-23 · 본인 담당 파일 PR은 CI 통과 시 본인 머지, 상대는 사후 리뷰 · 2인·4주에서 승인 대기가 가장 큰 병목
- 2026-11-23 · Claude 리뷰봇은 Ready for review·@claude 호출 때만 돈다 · 김영건 구독 사용량 절약
- 2026-11-23 · CIK는 10자리(앞자리 0) 문자열로 정규화해 저장한다 (`normalize_cik`) · EDGAR URL·N-PX·13F 매칭 키를 통일
- 2026-11-23 · 주총 찬성률은 기본 찬성/(찬성+반대), 기권 포함 여부는 `support_pct(include_abstentions=)`로 호출부가 정한다 · L1 "지지율 70%" 규칙의 분모 정의를 출처에서 확인 전까지 열어 둠 (#16에서 확정)
- 2026-11-24 · 13F weight_bps 분모는 informationTable 전체 행 합계(put/call 포함), put/call 행은 의결권이 없어 HoldingRecord에서 제외하고 위치만 보고, 2023-01-03 이후 접수분 value는 달러→천 달러로 환산 · 보고서 합계 대비 비중 + 13F 단위 개정 반영 (#6)
- 2026-11-24 · N-PX `WITHHOLD`는 AGAINST로, 빈도 투표(1 YEAR 등)·분할 투표는 레코드를 만들지 않고 skipped로 보고 · VoteChoice 3종에 없는 값을 지어내지 않음 (#6)
- 2026-11-24 · 8-K 5.07은 머리행이 투표 항목만인 단일 결과 표만 파싱(이사 후보별·빈도 표 제외), 표 안 대시(—)는 0표 · 안건 종류는 표 바로 앞 글로 판단 (#6)
