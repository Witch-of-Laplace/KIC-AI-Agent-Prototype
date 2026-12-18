# 용어집

[목차](README.md) · 이전: [기술·이론 기본서](tech-basics.md)

표마다 알파벳 → 가나다 순. 처음 나오는 장을 함께 적었습니다.

## 투자·공시

| 용어 | 뜻 | 처음 나오는 장 |
|---|---|---|
| 8-K Item 5.07 | 주총 직후 회사가 내는 투표 결과 공시. 작년 Say-on-Pay 지지율을 여기서 읽음 | [블록 3](block-03-extract.md) |
| 13F | 미국 기관투자자의 분기별 보유 주식 공시. 분기 말 후 최대 45일 늦게 나옴. KIC 보유 비중 계산에 씀 | [블록 5](block-05-pre-tier.md) |
| CD&A | Compensation Discussion and Analysis. 위임장 안의 보수 설명 장 | [블록 3](block-03-extract.md) |
| CIK | SEC가 회사마다 붙이는 고유 번호 | [블록 1](block-01-ingest.md) |
| CUSIP | 미국 증권 식별 번호. 행사 기록에 13F에서 하나로 특정될 때만 채움 | [블록 13](block-13-deliverable.md) |
| DEF 14A | 정기 주총 위임장 설명서. 이 시스템의 주 입력 | [블록 1](block-01-ingest.md) |
| DEFA14A | 위임장 추가 자료. 승인 도중 나오면 영향 안건만 다시 조사 | [블록 12](block-12-approval.md) |
| EDGAR | SEC 공시 검색·다운로드 시스템 | [블록 1](block-01-ingest.md) |
| Inline XBRL | 공시 HTML 안에 숫자를 기계가 읽을 수 있게 태그로 심은 것. 품질 게이트가 표 숫자와 대조 | [블록 4](block-04-quality-gate.md) |
| N-PX | 미국 등록 운용사의 연간 의결권 행사 기록 공시. KIC 위탁분 투표를 정답으로 씀 | [평가](evaluation.md) |
| PEO | Principal Executive Officer. 보통 CEO | [블록 4](block-04-quality-gate.md) |
| PvP | Pay versus Performance. 보수와 TSR을 함께 공시하는 표 | [블록 3](block-03-extract.md) |
| Say-on-Pay | 임원 보수에 대한 주주 권고 투표 | [블록 3](block-03-extract.md) |
| SCT | Summary Compensation Table. 임원 보수 요약표 | [블록 3](block-03-extract.md) |
| TSR | Total Shareholder Return. 배당 포함 주주 수익률 | [블록 3](block-03-extract.md) |
| bps | 0.01%. 보유 비중 12bps = 0.12% | [블록 5](block-05-pre-tier.md) |
| 겸직 | 다른 상장사 이사직 수. 현직 CEO는 2곳, 그 밖은 4곳 초과면 위험 신호 | [블록 3](block-03-extract.md) |
| 관여 표시 (engagement flag) | 찬성하되 다음에 회사와 대화할 대상으로 표시 | [블록 8](block-08-drafter.md) |
| 비감사 보수 비율 | 감사인에게 준 보수 중 감사 외 업무 비율. 50% 초과면 위험 신호 | [블록 5](block-05-pre-tier.md) |
| 위임장 경쟁 (proxy contest) | 주주와 회사가 이사 자리를 두고 표 대결. 무조건 Tier 1 | [블록 5](block-05-pre-tier.md) |
| 의결권 자문사 (대행사) | 투표 권고를 파는 회사. 이 시스템은 권고를 비교 신호로만 쓰고 샘플의 가상 값으로만 시연 | [블록 10](block-10-finalize-tier.md) |
| 황금낙하산 | 경영권 변경 시 임원에게 주는 큰 보상. 보수 위험 신호 중 하나 | [블록 3](block-03-extract.md) |

## 시스템

| 용어 | 뜻 | 처음 나오는 장 |
|---|---|---|
| doc_id | 원문 조각의 고유 이름(예: `SEC-COMP-TABLE-1`, `FN-COMP-4`). 모든 인용이 이것을 가리킴 | [블록 2](block-02-parse.md) |
| Tier | 위험 등급. 1 직접 검토 · 2 요약 검토 · 3 정책 확인(가볍게, 약 10%는 표본 검사) | [요약](00-summary.md) |
| 기준선 (사전 등급) | 블록 5가 조사 전에 매긴 등급. 탐색 예산을 정하고, 최종 등급은 블록 10이 조사 결과로 다시 정함(낮아질 수 있음) | [블록 5](block-05-pre-tier.md) |
| 교훈 | 조사 요령과 추천 질의. 감사 실패나 담당자 수정에서 생기고, 사람이 확정해야 쓰임 | [메모리](memory.md) |
| 규칙집 | `config/rules.yaml`. 규칙 ID·임계값·출처·예산. 버전이 결과에 남음 | [블록 5](block-05-pre-tier.md) |
| 단조 상향 | (2026-12-15 제거) 등급은 올리기만 한다는 옛 불변식. 지금은 최종 등급을 조사 결과로 다시 정하고, `escalate_tier`(= `min`)는 한 단계 안의 신호 합치기에만 씀 | [블록 10](block-10-finalize-tier.md) |
| 선례 | 확정된 과거 투표와 사유. 후보 → 확정 → 제외 | [메모리](memory.md) |
| 수리 경로 | 감사 실패 종류별 되돌리기: 다시 쓰기·다시 계산·다시 조사·바로 Tier 1 | [블록 9](block-09-auditor.md) |
| 조사 힌트 | 등급은 올리지 않고 조사 예산만 Tier 2로 주는 약한 신호 | [블록 5](block-05-pre-tier.md) |
| 판단 보류 | AI가 결론을 못 내 사람에게 넘긴다는 명시적 표시. 항상 Tier 1 | [블록 10](block-10-finalize-tier.md) |
| 품질 게이트 | 추출한 보수 숫자를 XBRL과 대조하는 관문. 실패하면 그 안건은 Tier 1 | [블록 4](block-04-quality-gate.md) |
| 표본 검사 | 최종 Tier 3 중 약 10%를 결정적 해시로 뽑아 깊게 보는 것 | [블록 10](block-10-finalize-tier.md) |
| 2인 결재 (`KIC_DUAL_APPROVAL`) | Tier 1 승인·수정 시 작성자와 다른 승인자(`approver`)가 2차 승인해야 선례가 확정되는 운영 통제(`#190`) | [블록 12](block-12-approval.md) |
| `KIC_APP_LLM` | 앱 LLM 모드 환경 변수: 비움(저장된 실제 결과만 승인·수정), `real`(실제 분석), `mock`(개발용) | [블록 12](block-12-approval.md) |
| 한국어 초록 (`app/abstract.py`) | 영문 주총 안건 제목·핵심 쟁점을 담당자 화면 카드 맨 위에 한국어로 요약해 보여 주는 블록(`#260`) | [블록 12](block-12-approval.md) |
| 해시 체인 (`audit_chain.py`) | 감사 로그 각 행에 직전 해시(`prev_hash`)와 내용 SHA-256(`entry_hash`)을 연결해 변조를 탐지(`#190`) | [메모리](memory.md) |
| 행사 기록 | 승인한 결정을 N-PX 필드에 맞춰 추가 전용으로 남긴 기록 | [블록 13](block-13-deliverable.md) |

## AI·엔지니어링

| 용어 | 뜻 | 처음 나오는 장 |
|---|---|---|
| BM25 | 단어 빈도 기반 검색 점수 | [블록 7](block-07-investigator.md) |
| Checkpointer | 그래프 상태 저장소. 승인 대기 중 상태를 보관(Postgres·파일·메모리) | [블록 12](block-12-approval.md) |
| Cohen's κ | 두 판정자의 일치도(우연 일치 보정) | [평가](evaluation.md) |
| interrupt / Command(resume) | LangGraph에서 실행을 멈추고 사람 입력으로 이어 가는 방법 | [블록 12](block-12-approval.md) |
| LangGraph | 노드와 분기로 에이전트 흐름을 짜는 라이브러리. 주총 그래프와 안건 그래프 두 층 | [요약](00-summary.md) |
| Mock LLM | 정해진 답을 내는 가짜 LLM. 테스트·데모를 비용 없이 결정적으로 돌림 | [요약](00-summary.md) |
| Protocol | 파이썬 인터페이스 정의. Mock과 실제 구현을 바꿔 끼우는 자리 | [요약](00-summary.md) |
| Recall@5 | 상위 5개 결과 안에 정답이 든 비율 | [블록 7](block-07-investigator.md) |
| RRF | Reciprocal Rank Fusion. 여러 검색 결과를 순위로 합치는 방법 | [블록 7](block-07-investigator.md) |
| self-consistency | 같은 질문에 여러 번 답하게 해 일치도를 신뢰 신호로 쓰는 방법 | [블록 8](block-08-drafter.md) |
| 누수 (leakage) | 평가 중 모델이 정답을 미리 보거나 기억으로 맞히는 것 | [평가](evaluation.md) |
| 소거 실험 (ablation) | 장치를 하나씩 끄고 성능 변화를 보는 실험 | [평가](evaluation.md) |
| 이종 교차 검토 | 초안과 다른 모델이 감사하는 것 | [블록 9](block-09-auditor.md) |
| 프롬프트 주입 | 입력 문서 안의 지시문으로 LLM을 조종하려는 공격. 원문을 `<untrusted_filing_data>`로 감싸 막음 | [블록 8](block-08-drafter.md) |
| OIDC 로그인 | OAuth 2.0 기반 표준 인증(선택 기능, `#267`). 비밀번호를 앱에 두지 않고 구글·사내 계정으로 승인 담당자를 기록 | [기술 기본서](tech-basics.md) |
| 하이브리드 검색 | 어휘 검색(BM25)과 유사도(3-gram, 선택적 임베딩)를 섞는 검색 | [블록 7](block-07-investigator.md) |
