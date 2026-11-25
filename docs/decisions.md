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
- 2026-11-24 · DEF 14A doc_id는 `{prefix}-{섹션KEY}`(SCT·CDA·PVP·PROP-n 등, 중복은 -2) / `{섹션}-TABLE-n` / `FN-{표·섹션}-{마커}`로 원문에서 결정론적으로 붙이고, 파서는 표준 라이브러리 html.parser만 쓴다 · 재파싱해도 인용 ID가 바뀌지 않고 CI(dev 의존성)에서 bs4 없이 돈다
- 2026-11-23 · 투표 지시 CSV는 FinalDeliverable.voting_instructions 하나를 출처로, 기존 컬럼은 그대로 두고 VotingInstructionRow에 Optional agenda_id·agenda_type를 끝에 추가한다. 셀 값은 수식 주입을 막도록 처리하고 utf-8-sig·CRLF로 저장한다 · 대행사 업로드 형식 호환, Excel 한글 표시, 수식 실행 차단 (#25)
- 2026-11-23 · 원문에 페이지 번호가 없는 DocumentChunk(추가 공시 HTML 등)는 `page=0`으로 표기한다 · `page`가 필수 int라 None 불가, 지어낸 쪽번호(1)를 쓰지 않기 위해 (#26)
- 2026-11-23 · Postgres 저장소는 모델을 JSONB payload로 두고 조회 컬럼은 generated column으로 만든다. DATABASE_URL이 있으면 Postgres/PostgresSaver, 없으면 로컬 JSON/MemorySaver · 스키마 변경 때 컬럼 동기화가 필요 없고, Mock 데모·테스트는 DB 없이 돈다
- 2026-11-23 · 규칙 source_id는 기획서 계층(L1=KIC SI 2025)을 유지하고, 원문 미확인 출처는 `sources`에 `source_verified: false`로 표시한다. 확인된 외부 근거(CalPERS·NBIM·SEC)는 레드 플래그의 `ref_source_ids`에 따로 둔다 · 미확인 인용을 다른 문서로 바꾸면 L1 우선순위가 흐려짐 (#11)
- 2026-11-24 · `RealAgentLLMClient`는 역할별(Claude·GPT·mini) API 키가 없으면 Mock으로 폴백하되 모든 호출(실호출·캐시·Mock)을 `CostTracker`에 기록한다. 응답 캐시는 `data/cache/llm/`, 기본 환율은 1,400 KRW/USD(`KIC_USD_KRW_RATE`로 재정의) · 키 없이 CI·데모가 깨지지 않고 비용 계측 경로를 단일화 (#10)
- 2026-11-24 · 데모 결과 캐시는 그래프 상태를 MeetingGraphState 키별 TypeAdapter로 JSON 직렬화해 `data/cache/demo/`(gitignore, `KIC_DEMO_CACHE_DIR`로 변경)에 두고, 캐시 모드 화면은 읽기 전용(승인·재조사 버튼 비활성)이다. CLI는 Mock 샘플의 승인 대기 상태만 저장 · LLM·SEC·DB 없이 시연하되 사람 결정·사유를 지어내지 않음 (#34)
- 2026-11-24 · 표본 일괄 실행(`ingest batch`)은 주총 연도를 DEF 14A 접수 연도로 보고 그해 최신 DEF 14A를 쓴다. 회사별 결과는 ok/partial/failed로 남기고 ok만 재실행 때 캐시를 재사용하며, 선행 추출기(#13·#14)가 없으면 해당 단계는 값 없이 skipped(XBRL 대조가 없으면 게이트도 skipped) · 1월 주총처럼 전년 12월 접수분은 연도를 명시해야 함, 기본값 matched로 게이트를 거짓 통과시키지 않음 (#28)
- 2026-11-24 · 전년 Say-on-Pay 지지율(RISK-002·003) 분모는 찬성+반대+기권(브로커 미투표 제외)로 확정, `connect_pretier_inputs(include_abstentions=True)` 기본값 · rules.yaml·기획서에 분모 정의가 없어 지지율을 더 낮게(위험 쪽으로) 잡는 쪽을 택해 Tier 단조 상향과 맞춤 (#16)
- 2026-11-24 · 사전 Tier의 13F 보유 비중은 `report_period + 45일 <= 주총일`인 보고서만 쓰고, 전년 Say-on-Pay 지지율은 같은 CIK의 주총 전 548일(약 18개월) 안 결과만 쓴다(없으면 비우고 경고) · HoldingRecord에 공시일이 없어 공시 기한으로 미래 정보를 막고, 3년 주기 Say-on-Pay의 오래된 값이 '전년'으로 들어가지 않게 (#16)
- 2026-11-24 · SCT 추출은 머리행(Year·Total) 기준 칸 정렬·구성 항목 합계($1)로 신뢰도를 정하고, low면 mini 폴백(Protocol, 기본 없음)이 답한 값의 [행][열] 원문 칸을 다시 읽어 같은 숫자일 때만 받는다. PEO는 ecd:PeoName(없으면 CEO 직함)·최근 연도, XBRL 대조는 같은 회계연도 context의 ecd:PeoTotalCompAmt와 $1,000 초과 차이·누락이면 실패. 보수 안건 추출 결과는 extracted_facts["sct"]로 실어 게이트(meeting_graph 무변경)가 신뢰도·인용 ID를 본다 · 원문에 없는 값 차단, 공동 그래프 파일을 건드리지 않음 (#13, #15)
- 2026-11-24 · 이사 추출 결과는 schemas.py가 아닌 `ingest/director_extract.py`의 DirectorRecord(값별 `sources` doc_id·section)로 두고 `to_extracted_facts()`로 AgendaItem.extracted_facts에 넘긴다. 수치 없는 "at least/fewer than 75%"는 `attendance_below_75` 플래그로만 기록하고 Tier 엔진이 L1-DIR-03 입력으로 받는다. outside_boards는 이 회사 외 현재 상장사 이사직 수 · 원문에 없는 출석률을 만들지 않고 #13과 schemas.py 충돌 회피 (#14)
- 2026-11-24 · B1 기준선은 L3-AUD-01(default "for", 조건 비율 <= 0.50)의 비감사 보수 비율이 임계값을 넘으면 AGAINST로 예측한다. 사전 Tier 수치 임계값은 rules.yaml의 기존 키(RISK-002 threshold_pct, prior_support_tier2_range.max_pct, 각 조항 thresholds)에서 읽고 키가 없으면 기존 값을 기본값으로 쓴다 · 출처(NBIM) 취지와 엔진의 Tier 2 상향에 맞추고, #17 보정이 엔진에 반영되게 (#52)
- 2026-11-24 · DEF 14A 안건은 Proposal 섹션(PROP-n)마다 하나(같은 번호는 본문이 가장 긴 섹션), 이사 선임은 샘플처럼 후보별(1A·1B…, 후보 표가 없으면 단일 안건+경고)로 만든다. AgendaType에 없는 say-on-frequency·주식 보상 계획·미분류는 OTHER + `extracted_facts["proposal_kind"]`(미분류는 경고), 이사회 권고는 "recommends … vote FOR/AGAINST" 문장과 doc_id를 `board_recommendation`에 두고 못 찾으면 경고(management_rec은 스키마 기본값). 비감사 보수 = Audit Fees 외 전부(Audit-Related·Tax·All Other), 최근 연도 칸, 표가 없으면 키를 두지 않는다. EdgarSecProvider는 받은 submissions로 위임장 경쟁을, 주입된 13F·5.07이 있을 때만 비중·지지율을 연결한다 · schemas.py 무변경, 비율을 위험 쪽으로 넓게 잡아 Tier 단조 상향과 맞춤 (#16)
- 2026-11-24 · 실기업 1건 관통(`scripts/run_real_meeting.py`)은 온라인 실행 때 submissions까지 모든 200 응답을 EDGAR 캐시에 남기고 `--offline`은 캐시만 읽는다. 승인은 `--auto-approve-demo`일 때만 '데모 사유'로 하고 선례는 excluded로 둔다(없으면 승인 대기 JSON만). 주총일을 못 찾으면 접수일로 대신하지 않고 그래프 전에 멈춘다 · 사람 검토 없는 선례 확정 방지, Block 13 meeting_date 연도 파싱(#53)은 공동 그래프 파일이라 xfail로 기록 (#30)
- 2026-11-25 · SCT는 colspan·rowspan을 펼친 격자 열(`ParsedTable.grid`)로 값 칸을 머리말 열에 맞추고(행 폭이 다르면 기존 순서 맞춤) '$'·폭 없는 공백 칸은 무시, 각주 마커 칸은 왼쪽 값에 붙인다. 표는 제목(섹션 헤딩 또는 표 앞 문단 `caption`)이 'Summary Compensation Table'인 Name·Year·Salary·Total 표 중 최근 연도 표(Pro Forma 제외), 열이 생략된 표도 구성 항목 3개 이상이면 합계 검사, KEY 모를 열 값·달러 아닌 단위는 low. 연도가 이어져도 이름 칸이 사람 이름으로 시작하면 새 사람, 최근 연도 행이 없는 사람이 생기면 low · 실원문 15건의 칸 어긋남·굵지 않은 제목을 고치되 검증은 완화하지 않음 (#13)
- 2026-11-25 · XBRL 보수 대조는 같은 회계연도 ecd:PeoTotalCompAmt 중 PEO가 여럿인 해는 ecd:IndividualAxis 멤버(같은 멤버 context의 ecd:PeoName, 없으면 멤버 이름)로 SCT PEO 행과 맞춘 사실만 쓰고, PeoName은 경칭을 뺀 단어 단위로 SCT 이름과 맞추며, ECD 네임스페이스의 다른 접두사는 ecd:로 통일한다. 표 신뢰도 low·PEO 행 문제·XBRL 최근 회계연도가 아닌 행이면 값이 같아도 missing으로 두고 원인을 XBRLReconciliation.missing_reason(Optional)에 남긴다 · 실원문 15건에서 PEO 교체(AMZN·SNOW)·"Mr. Ricks"형 PeoName을 처리하되, enrich 없는 실데이터 경로의 Tier 1 안전장치를 유지 (#15)
