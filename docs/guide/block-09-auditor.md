# 블록 9. Auditor (감사와 자기 수리)

[목차](README.md) · 이전: [블록 8 Drafter](block-08-drafter.md) · 다음: [블록 10 Tier 확정](block-10-finalize-tier.md)

> **지금 여기:** 1~5 수집·등급 → 6 계획 → 7 조사 → 8 초안 → **9 감사** → 10 Tier 확정 → 11 종합 → 12 승인 → 13 산출물
>
> **누가 하나:** ⚙️ 코드 + 🤖 AI (초안과 **다른 모델**)

## 무엇을 하나

초안을 검사하고, 문제가 있으면 **문제 종류에 맞는 수리 경로**로 돌려보냅니다.

| 문제 종류 | 예 | 수리 |
|---|---|---|
| 잘못된 인용 | 없는 doc_id, 빈 조각 인용 | 초안 다시 쓰기 |
| 숫자 오류 | 증가율 50.3%를 30%로 씀 | 코드로 다시 계산 → 초안 다시 쓰기 |
| 근거 부족 | 표에 각주 표시가 있는데 각주를 안 봄 | 재계획 → 다시 조사 (최대 2회) |
| 모순 | 주장과 추천 방향이 반대 | 초안 다시 쓰기 |
| 규칙 충돌 | 두 규칙이 반대 방향을 가리킴 | 바로 Tier 1, 판단 보류 |
| 확신도 낮음 | 근거가 애매함 | 바로 Tier 1, 판단 보류 |

## 왜 필요한가

- **AI가 자기 글을 스스로 검사하면 같은 실수를 반복합니다.** 그래서 초안(Claude Sonnet)과 다른 모델(기본 GPT, 구독 CLI 모드에서는 Claude Opus, 공개 배포판(`LLM_BACKEND=gemini`)에서는 `gemini-4-carbon`)이 감사합니다.
- **무조건 다시 쓰라고 하면 고쳐지지 않습니다.** 숫자 오류는 다시 써도 같은 숫자를 낼 수 있어, 코드가 계산한 값을 넣어 줘야 고쳐집니다. 문제 종류마다 맞는 수리가 있습니다.
- **끝없이 고치지 않습니다.** 재계획은 최대 2회, 풀리지 않으면 사람에게 넘깁니다.

## 사례

### A사 각주 누락 **[가상]**

첫 초안은 보수 요약표만 보고 "보수 +50.3% 급증 대비 TSR 부진"으로 반대였습니다(확신도 0.68). 감사자가 "표에 Footnote 표시가 있는데 각주 원문이 근거에 없다"고 판단해 **근거 부족 → 재계획**을 지시했습니다. 재조사에서 Footnote 4를 찾아 급증분이 100% 성과 조건부 일회성 보상임을 확인했고, 두 번째 초안은 "찬성 + 관여 표시"로 바뀌었습니다. 이 실패는 "보수 안건은 각주를 함께 찾을 것"이라는 **교훈 후보**로 저장됩니다.

## 다음 단계로 넘기는 것

감사 결과(`AuditResult`): 통과 여부, 문제 종류, 수리 경로, 확신도, 메모, 부족한 근거 질의, 잘못된 ID 목록

## 세 줄 요약

1. 초안과 다른 모델이 초안을 감사하고, 코드가 인용과 숫자를 먼저 검사합니다.
2. 문제 종류마다 수리 경로가 다릅니다: 다시 쓰기, 다시 계산, 다시 조사, 바로 Tier 1.
3. 재계획은 최대 2회이고, 풀리지 않으면 판단을 보류해 사람에게 넘깁니다.

## 확인 질문

**1. 숫자 오류를 "다시 쓰기"로만 고치지 않는 이유는?**
<details><summary>정답</summary>같은 입력이면 AI가 같은 틀린 숫자를 다시 낼 수 있습니다. 코드가 원문 값으로 다시 계산한 숫자를 넣어 주고 그 값을 믿으라고 지시해야 고쳐집니다.</details>

**2. 감사 실패가 교훈으로 남으면 다음 계획에 바로 쓰이나요?**
<details><summary>정답</summary>아니요. 사람이 확정하기 전까지는 "후보"이고, 계획(블록 6)은 확정된 교훈만 씁니다.</details>

## 🔧 기술 심화 (면접·질의응답용)

### 구현 한눈에

| 항목 | 내용 |
|---|---|
| 노드 | `node_auditor`, `node_recalculate`, 분기 `route_after_audit` (`graph/agenda_graph.py`) |
| LLM 호출 | `AgentLLMClient.audit_draft(...) -> AuditResult` |
| 모델 (기본값) | GPT 슬롯(`gpt-4o`). `LLM_BACKEND=claude_cli`면 Claude Opus. 공개 배포판(`LLM_BACKEND=gemini`)에서는 `gemini-4-carbon`. 선택 옵션 `KIC_ROUTINE_TIER3_AUDITOR`를 켜면 평범한 Tier 3 찬성 초안(위험 신호·반대 샘플 없음)만 Sonnet으로 낮춤 (#150 Case B, 기본 꺼짐) |
| 실패 종류 | `AuditFailureType`: missing_evidence, invalid_citation, numeric_error, contradiction, rule_conflict, low_confidence |
| 수리 경로 | `RepairAction`: accept, replan_search, recalculate, redraft, escalate_tier1 |

### 감사 순서: 코드 먼저, LLM은 나중

1. **인용 검사(코드):** 초안의 `doc_id`가 실제 조회된 비공백 근거 집합(`docs & non_empty_ev_ids`)에 있는지, 규칙 ID가 규칙집에 있는지 확인합니다. 조회 근거가 비었거나 공백뿐이면 전체 문서 목록으로 fallback하지 않고 차단합니다(`#247`). 틀리면 LLM을 부르지 않고 곧바로 `invalid_citation → redraft`.
2. **숫자 검사(코드, `check_numeric_consistency`):** 보수 안건은 전년·올해 CEO 보수로 증가율을 다시 계산해 추출값과 1%p 넘게(초안 주장 속 증가율은 천 단위 쉼표·한국어 증가/감소 문장까지 파싱해 1.5%p 넘게, `#247·#264`), 감사인 안건은 비감사 보수 비율을 다시 계산해 2%p 넘게 다르면 `numeric_error → recalculate`.
3. **LLM 감사:** 위를 통과한 초안만 근거 본문과 대조해 근거 부족·모순·규칙 충돌·확신도를 판정.
4. **정규화(코드, `_normalize_audit_result`):** LLM이 "실패인데 accept" 같은 앞뒤 안 맞는 답을 내면 실패 종류에 맞는 기본 수리 경로로 바꾸고, 재계획 횟수가 상한이면 `replan_search`를 `escalate_tier1`로 바꿈.

코드로 판정할 수 있는 것은 LLM을 부르기 전에 걸러 비용을 아끼고, LLM의 판단이 불변식을 어기지 못하게 합니다.

### 분기와 상한

| 수리 | 다음 노드 | 상한 |
|---|---|---|
| replan_search | planner → investigator → drafter → auditor | `max_replan` 2회 (게이트 강제 Tier 1 안건은 첫 실행에서 1회) |
| recalculate | recalculate → drafter | `max_redraft` 2회 |
| redraft | drafter | `max_redraft` 2회 |
| accept / escalate_tier1 | finalize_tier | — |

상한에 닿으면 finalize_tier로 가서 판단 보류·Tier 1이 됩니다. 재계획을 일찍 끊는 조건(규칙 충돌, 같은 질의 반복, 새 근거 0개)은 [블록 6](block-06-planner.md)에 있습니다.

### 확신도 보정 (self-consistency)

초안 샘플들의 합의도(최다 득표 비율)가 1보다 낮으면, 감사자의 확신도를 합의도 이하로 깎습니다. 이전 패스의 최저 합의도도 기억합니다. 초안끼리 의견이 갈렸는데 감사자가 "확신 0.9"라고 하는 과신을 막고, 확신도가 0.70 아래로 내려가면 블록 10에서 판단 보류가 됩니다.

### 설계 결정과 버린 대안

| 결정 | 버린 대안 | 이유 |
|---|---|---|
| 초안과 다른 모델로 감사 (이종 교차 검토) | 같은 모델이 자기 검토 | 같은 모델은 같은 맹점을 공유. 구독 CLI 모드에서 GPT를 못 쓸 때는 다른 Claude 모델(Opus)로 대체하고 `docs/decisions.md`에 기획서 이탈로 기록 |
| 실패 종류별 수리 경로 | 실패면 무조건 재작성 | 숫자 오류는 계산, 근거 부족은 검색이 필요. 원인에 맞지 않는 재시도는 토큰만 씀 |
| 인용·숫자 검사를 LLM 앞에 둠 | LLM이 모두 판정 | 결정적 검사는 싸고 정확함. LLM 호출 자체를 줄임 |
| 감사 실패를 교훈 "후보"로 저장 | 자동 확정 | 잘못된 교훈이 이후 계획을 오염시키지 않게 사람이 확정 |

### 테스트

- `tests/test_auditor_synthesis_llm.py`: 심어 둔 오류 세 가지(근거 없음·숫자 오류·모순)가 각각 맞는 수리 경로로 가는지, LLM이 실패인데 accept를 내면 정규화가 고치는지.
- `tests/test_eval_hygiene.py`, `tests/test_token_budget_opt.py`: 감사 결과 정규화와 재계획 상한.
- 데모 시나리오 2(A사 각주 누락 → 재계획 → 판단 변경): `scripts/run_demo.py`.

### 꼬리 질문

**Q. 감사자도 틀리면요? 감사자를 누가 감사하나요?**
세 가지로 막습니다. 첫째, 결정적으로 판정할 수 있는 인용·숫자는 코드가 봅니다. 둘째, 감사 통과만으로 등급이 정해지지 않습니다. 초안끼리 엇갈리거나, 반대 의견이 하나라도 있거나, 작년 KIC 투표와 방향이 다르면 등급을 올립니다. 셋째, Tier 3 통과 안건도 약 10%는 무작위 표본으로 사람이 깊게 보고, 거기서 오류가 나오면 그 안건 유형을 최소 Tier 2로 올립니다.

**Q. 이종 모델 교차 검토가 실제로 효과가 있었나요?**
같은 모델 자기 검토와의 비교 실험은 아직 측정 전입니다. 지금 근거는 설계 원칙(같은 모델은 맹점을 공유)이고, 본실험에서 감사 실패 유형별 빈도와 사람 수정률로 확인할 계획입니다.

**Q. 재작성 상한(`max_redraft`)은 왜 2회인가요?**
재계획 상한과 같은 이유입니다. 같은 근거로 두 번 고쳐도 안 되는 초안은 사람이 봐야 할 안건이고, 계속 돌리면 비용만 듭니다.

## 근거

- 감사·수리 노드와 분기: `src/kic_proxy_agent/graph/agenda_graph.py` (`node_auditor`, `node_recalculate`, `route_after_audit`)
- 하드 가드: `src/kic_proxy_agent/llm/client.py`의 `validate_citations_deterministic`, `check_numeric_consistency`
- LLM 감사·정규화: `src/kic_proxy_agent/llm/real_client.py`의 `audit_draft`, `_normalize_audit_result`
- 모델 배정: `src/kic_proxy_agent/llm/runtime.py`, `src/kic_proxy_agent/llm/claude_cli.py`
