# 기획서 대비 구현물 검증 리포트 (Proposal Gap Audit)

기획서(`독서삼매경_KIC_의결권_직접_행사_지원_Agent.pdf`, 10p)와 Prototype 구현물을 블록·기능·불변식·평가·보안 단위로 1:1 대조한 결과 및 수정 내역입니다.

---

## 검증 결과 요약 (15건 식별 → 수정 대상)

| # | 심각도 | 기획서 출처 | 기획서 요구사항 | 기존 구현 상태 (Gap) | 수정 방향 |
|---|---|---|---|---|---|
| 1 | **Critical** | p.5 (Block 11) | `Synthesis · 모순 시 9 재검증` | 모순 시 Tier만 상향하고 Block 9 재검증 없이 바로 Block 12로 이동 | `meeting_graph`에 `route_after_synthesis` 분기 추가 → 모순 안건에 피드백을 붙여 재검증(`recheck`) 루프 실행(최대 1회) |
| 2 | **Critical** | p.5 (Block 6, 12) | `추가 공시 · 담당자 지시 → 6 조사 계획`(해당 안건만 재계획) | 재조사 시 Block 5부터 재실행, 추가 공시(`DEFA14A`/`8-K`) 재계획 트리거 미연결 | `agenda_graph`에서 재계획 시 Block 5 생략 → Block 6 직행, `additional_filing_event` 재계획 경로 추가 |
| 3 | **High** | p.5, p.6 (Block 6·7) | `담당자 질문` Tool (`공개 자료로 안 되면 질문 → 승인 대기 후 재개`) | `needs_human_question` 필드만 선언, 실제 질문·중단·재개 흐름 없음 | `AgendaAnalysisResult.needs_human_question` 감지 시 `meeting_graph`에서 `interrupt()`로 담당자 답변 수신 후 해당 안건 재개 |
| 4 | **High** | p.5, p.6 (Block 9) | `수치 오류 → 재계산` 자기 수리 경로 | `RECALCULATE` 시 계산 없이 바로 `drafter`로 이동 | `agenda_graph`에 결정론적 코드 계산 노드(`recalculate`) 신설 → `auditor → recalculate → drafter` 경로 구현 |
| 5 | **High** | p.5, p.6 (Block 9) | `되돌림 2회 상한`, `확신도 낮으면 판단 보류 → Tier 1` | `replan_count` 카운팅이 3까지 증가(off-by-one), `judgment_deferred` 상태 없음 | `replan_count < max_replan`으로 정확화 + `judgment_deferred` 플래그 도입 및 낮은 확신도 시 보류·Tier 1 강제 |
| 6 | **High** | p.7 (규칙집 L1) | 이사 반대 **5대 사유** 전체(`주주권리 보호 미흡·부적절 보상·비효율 자본 배분·과도한 겸직·낮은 참석률`), 시차임기제 폐지·단순과반 찬성, 위임장 경쟁 우선 고려 | `rules.yaml`에 5대 사유 중 2건(`주주권리 보호 미흡`, `비효율 자본 배분`) 및 `단순과반 찬성` 누락 | `config/rules.yaml`에 `L1-DIR-01`~`05`, `L1-GOV-01`~`02`, `L1-CONTEST-01` 완비 + `rules_version`·`source_id` 전파 |
| 7 | **High** | p.6, p.7 (Block 5) | 사전 Tier `유형 × 보유 비중`, `13F 45일 시차 → 경계 종목 상향` | 고비중 체크 시 문자열 로그만 남기고 실제 Tier 상향 미적용 | `rules.yaml`에 `exposure_tier_matrix`·13F 시차 경계(`borderline_weight_bps`) 정의 및 실제 `escalate_tier` 적용 |
| 8 | **High** | p.2, p.4, p.7 | `대행사 권고까지 2차 검증(MVP는 가상 권고)` · 권고와 초안의 차이 분석 | `mock_agency_rec` 필드만 있고 비교/상향/리포트 출력 누락 | Block 10에서 `mock_agency_rec` 대비 불일치 분석(`differs_from_agency`, `agency_rec_diff`) + 불일치 시 최소 Tier 2 상향 + 결재 요약/UI 표시 |
| 9 | **High** | p.5, p.6 (Memory) | 선례 생애주기(`후보→확정→제외`), 교훈 메모리(`Auditor 실패·담당자 수정 저장` + 사람 확정) | 담당자 `OVERRIDE` 시 교훈 미저장, 선례 `excluded`/교훈 확정 전이 메서드 없음 | `MemoryStore`에 상태 전이 메서드 추가, `OVERRIDE` 시 교훈 자동 저장, `HumanDecision`에 선례 제외/교훈 확정 필드 반영 |
| 10 | **Medium** | p.4, p.8, p.9 | `Tier 3 무작위 표본 검사(5~10%)`, 오류 시 해당 유형 Tier 2 격상 | 미구현 | `RuleEngine`/`meeting_graph`에 결정론적 시드 기반 Tier 3 표본 마킹(`tier3_sample_selected`) 및 유형 격상(`escalated_agenda_types`) 구현 |
| 11 | **Medium** | p.8 (데모 시나리오 1~5) | 시나리오 1(사전 Tier·탐색 예산 제시) 및 시나리오 5(**다음 기업에서 선례 인용 · N-PX 비교**) | `run_demo.py`가 A사 1건만 실행하고 탐색 예산/다음 기업 인용/N-PX 비교 누락 | B사 샘플(`sample_meeting_bcorp.json`) 추가 및 `run_demo.py`에서 시나리오 1~5 전체(다음 기업 선례·교훈 인용 + N-PX 비교 포함) 시연 |
| 12 | **Medium** | p.9 (평가 설계) | 기준선 5종(`B0, B1, B2, B2', B3`), `Tier 1 ≤ 20%`, 근거 지지율, 비용 절감률, 누수 방지(마스킹·수치 교란), 소거 실험 | `benchmark.py`에 `B2'`, `B3` 더미 3건만 존재 | `AblationConfig`, 5종 기준선 비교, `Tier 1 ≤ 20%`/근거 지지율/비용 산식, 기업명 마스킹·수치 교란 유틸 구현 |
| 13 | **Medium** | p.6, p.10 (보안·신뢰성) | 외부 문서는 데이터 칸 격리, API 3회 재시도, 민감정보/개인정보 미포함 | 데이터 칸 포매터·재시도 래퍼 부재, `run_demo.py`에 팀장 실명 하드코딩 | `wrap_untrusted_document()`, `retry_with_backoff(max_retries=3)` 추가 및 `run_demo.py` 실명 제거 |
| 14 | **Medium** | p.8, p.10 (문서) | `AI 코딩 도구 사용 내역은 README에 기록` | `README.md`에 해당 섹션 누락 | `README.md`에 AI 개발 도구 활용 내역·보안 점검·검증 리포트 링크 추가 |
| 15 | **Low** | p.4, p.8 (승인 UI) | Tier 2 요약 카드, 대행사 권고 차이, Planner 예산, CSV 다운로드 | `streamlit_app.py`에 기본 승인 폼만 존재 | 대행사 권고 비교·Planner 가설/예산·Tier 3 표본 배지·교훈 확정·CSV 다운로드 추가 |
