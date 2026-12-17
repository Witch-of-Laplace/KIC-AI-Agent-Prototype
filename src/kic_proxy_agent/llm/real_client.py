"""RealAgentLLMClient 골격 (이슈 #10 2/2): AgentLLMClient Protocol 구현 + Mock 폴백.

- Planner·Drafter·Synthesis → Claude, Auditor → GPT(이종 교차 검토), Block 3 추출 → mini.
- 역할별 API 키(또는 주입 caller)가 없으면 MockAgentLLMClient로 동작하며 모든 호출을 CostTracker에 기록.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from kic_proxy_agent import schemas as s
from kic_proxy_agent.llm import claude_cli as cc
from kic_proxy_agent.llm import gemini as gm
from kic_proxy_agent.llm import prompts as pr
from kic_proxy_agent.llm import runtime as rt
from kic_proxy_agent.llm.client import (
    MockAgentLLMClient,
    check_numeric_consistency,
    enforce_synthesis_consistency,
    retry_with_backoff,
    validate_citations_deterministic,
    wrap_untrusted_document,
)
from kic_proxy_agent.llm.korean_text import KoreanTexts, is_korean, numbers_kept
from kic_proxy_agent.llm.runtime import ModelRole, ProviderCaller, RawLLMResponse

_M = TypeVar("_M", bound=BaseModel)


DEFAULT_MAX_SNIPPET_CHARS = 2500
DEFAULT_MAX_TABLE_SNIPPET_CHARS = 4000
DEFAULT_MAX_WHOLE_PROXY_CHARS = 350_000
_TRUNC_SUFFIX = "\n...[truncated]"
_EXCERPT_SEP = "\n...[excerpt]...\n"
_COMP_RED_FLAG_IDS = tuple(f"RF-COMP-0{i}" for i in range(1, 7))
_INTERNAL_FACT_KEYS = frozenset({"fact_sources", "tsr_sources", "ceo_pay_sources"})
_LLM_RULE_KEYS = ("rule_id", "level", "title", "condition", "thresholds", "default_action")
_OPTIONAL_PAYLOAD_KEYS = frozenset(
    {
        "precedents",
        "peer_precedents",
        "lessons",
        "replan_reason",
        "human_instruction",
        "human_question_answer",
        "missing_queries",
        "additional_filing_note",
        "recalculated_metrics",
        "audit_feedback",
        "synthesis_feedback",
    }
)
_SECTION_SIGNAL_RE = re.compile(
    r"\b(?:say[- ]?on[- ]?pay|(?:shareholder|stockholder)\s+(?:engagement|outreach|feedback)|"
    r"responsiveness|one[- ]?time|special\s+(?:grant|award|retention|bonus)|"
    r"retention\s+(?:grant|award|bonus)|sign[- ]?on|inducement|discretionary|"
    r"gross[- ]?up|280g|golden\s+parachute|single[- ]trigger|change[- ]in[- ]control|"
    r"severance|clawback|recoupment|repricing|peer\s+group|non[- ]gaap|"
    r"payout\s+floor|guaranteed|tsr|pay\s+versus\s+performance|"
    r"attendance|75%|outside\s+boards?|public\s+company\s+boards?|overboard\w*|"
    r"non[- ]audit|audit[- ]related|tax\s+fees)\b",
    re.IGNORECASE,
)
_GOVERNANCE_SIGNAL_RE = re.compile(
    r"\b(?:resolved|proponent|supporting\s+statement|statement\s+in\s+opposition|"
    r"opposition\s+statement|board\s+(?:of\s+directors\s+)?recommends|"
    r"simple\s+majority|supermajority|declassif\w*|classified\s+board|staggered\s+board|"
    r"special\s+meeting|written\s+consent|proxy\s+access|dual[- ]class|poison\s+pill|"
    r"exclusive\s+forum|exculpation|indemnification|overhang|burn\s+rate|dilution|"
    r"share\s+reserve|evergreen|repricing|clawback|emissions|scope\s+[123]|lobbying|"
    r"political\s+contributions?|human\s+rights)\b",
    re.IGNORECASE,
)
_GOVERNANCE_WINDOW_TYPES = frozenset(
    {
        s.AgendaType.SHAREHOLDER_PROPOSAL,
        s.AgendaType.CHARTER_AMENDMENT,
        s.AgendaType.OTHER,
    }
)
_SCHEMA_REPAIR_SYSTEM_PROMPT = (
    "Your previous response was not valid JSON matching the required schema. "
    "Fix ALL JSON syntax and schema validation errors listed in `validation_errors` "
    "using ONLY the facts already present in `raw_output` (never invent doc_ids, rule_ids, or numbers). "
    "Return ONLY a single valid JSON object."
)


def _truncate_snippet(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(_TRUNC_SUFFIX))
    return text[:keep] + _TRUNC_SUFFIX if keep > 0 else text[:max_chars]


def _snap_slice(text: str, start: int, end: int) -> str:
    """단어 중간이 잘리지 않도록 앞뒤 공백 경계로 살짝 조정해 원문 부분문자열을 반환한다."""
    s_idx, e_idx = max(0, start), min(len(text), end)
    if s_idx > 0:
        ws = text.find(" ", s_idx, min(e_idx, s_idx + 32))
        if ws != -1:
            s_idx = ws + 1
    if e_idx < len(text):
        ws = text.rfind(" ", max(s_idx, e_idx - 32), e_idx)
        if ws != -1:
            e_idx = ws
    return text[s_idx:e_idx].strip()


def _excerpt_section_snippet(
    text: str, max_chars: int, *, signal_re: re.Pattern[str] = _SECTION_SIGNAL_RE
) -> str:
    """긴 서술형 섹션을 앞 도입부 + 리스크 키워드 밀집 구간 1~2개 윈도우로 발췌한다.

    동일 문자 상한(`max_chars`)을 유지하면서 CD&A 후반부의 일회성 보상·주주 관여·세금 대납 등
    핵심 근거가 앞부분 단순 절단으로 유실되는 문제를 줄인다.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars < 1000:
        return _truncate_snippet(text, max_chars)
    head_chars = min(800, max_chars // 3)
    tail = text[head_chars:]
    matches = [
        (m.start(), m.end(), re.sub(r"[- ]+", " ", m.group(0).lower()))
        for m in signal_re.finditer(tail)
    ]
    if not matches:
        return _truncate_snippet(text, max_chars)

    rem = max_chars - head_chars - 2 * len(_EXCERPT_SEP)
    if rem < 400:
        return _truncate_snippet(text, max_chars)
    win_len = rem // 2
    max_start = max(0, len(tail) - win_len)

    # 매칭 시작점 기반 후보 윈도우(인접 100자 이내 중복 제거)
    cand_starts: list[int] = []
    for ms, _, _ in matches:
        ws = max(0, min(ms - win_len // 4, max_start))
        if not cand_starts or ws - cand_starts[-1] >= 100:
            cand_starts.append(ws)

    def _window_stats(ws: int, length: int) -> tuple[set[str], int]:
        we = ws + length
        terms: set[str] = set()
        cnt = 0
        for ms, me, term in matches:
            if me > ws and ms < we:
                terms.add(term)
                cnt += 1
        return terms, cnt

    best1 = max(
        cand_starts,
        key=lambda ws: (len(_window_stats(ws, win_len)[0]), _window_stats(ws, win_len)[1], -ws),
    )
    covered1, _ = _window_stats(best1, win_len)
    w1 = (best1, min(len(tail), best1 + win_len))

    non_overlap = [ws for ws in cand_starts if (ws + win_len <= w1[0] or ws >= w1[1])]
    picked = [w1]
    if non_overlap:
        best2 = max(
            non_overlap,
            key=lambda ws: (
                len(_window_stats(ws, win_len)[0] - covered1),
                len(_window_stats(ws, win_len)[0]),
                _window_stats(ws, win_len)[1],
                -ws,
            ),
        )
        terms2, cnt2 = _window_stats(best2, win_len)
        if cnt2 > 0 and (terms2 - covered1 or len(tail) > win_len):
            picked.append((best2, min(len(tail), best2 + win_len)))

    if len(picked) == 1:
        single_len = min(len(tail), max_chars - head_chars - len(_EXCERPT_SEP))
        ws = max(0, min(w1[0] - (single_len - win_len) // 4, len(tail) - single_len))
        picked = [(ws, min(len(tail), ws + single_len))]
    else:
        picked.sort()

    head = _snap_slice(text, 0, head_chars)
    parts = [head]
    for idx, (ws, we) in enumerate(picked):
        if idx == 0 and ws <= 20:
            parts[0] = _snap_slice(text, 0, head_chars + we)
        else:
            chunk = _snap_slice(tail, ws, we)
            if chunk:
                parts.append(chunk)
    out = _EXCERPT_SEP.join(parts)
    return out if len(out) <= max_chars else _truncate_snippet(out, max_chars)


def _non_empty_evidences(evidences: list[s.EvidenceItem]) -> list[s.EvidenceItem]:
    """본문이 비어 있는 청크를 제외하되, 전체가 비어 있으면 원본 목록을 그대로 유지한다."""
    non_empty = [e for e in evidences if e.snippet.strip()]
    return non_empty or list(evidences)


def _slim_agenda_for_llm(ag: s.AgendaItem) -> dict[str, Any]:
    """LLM 프롬프트용 안건 직렬화: 원시 HTML 파싱 그리드(`sct.extraction`)·중복 출처·빈 선택 필드 제외 (#150)."""
    d = ag.model_dump(mode="json")
    facts = d.get("extracted_facts")
    if isinstance(facts, dict) and facts:
        slim = {k: v for k, v in facts.items() if k not in _INTERNAL_FACT_KEYS}
        if isinstance(slim.get("sct"), dict):
            slim["sct"] = {k: v for k, v in slim["sct"].items() if k != "extraction"}
        d["extracted_facts"] = slim
    for k in ("prior_year_support_pct", "agency_recommendation", "management_rec"):
        if d.get(k) is None:
            d.pop(k, None)
    return d


def _slim_plan_for_drafter(plan: s.InvestigationPlan) -> dict[str, Any]:
    """Drafter에 불필요한 budget·planned_queries·중복 ID·빈 선택 필드를 제외해 입력 토큰을 절감한다."""
    d = plan.model_dump(
        mode="json", exclude={"budget", "planned_queries", "agenda_id", "mapped_rule_ids"}
    )
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def _slim_rules_for_llm(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """LLM 판단에 불필요한 규칙 메타(source_id·version·agenda_type·min_tier)만 제외 (#150)."""
    out: list[dict[str, Any]] = []
    for r in rules:
        slim = {k: r[k] for k in _LLM_RULE_KEYS if k in r and r[k] not in (None, "", [], {})}
        out.append(slim or dict(r))
    return out


def _compact_payload(data: dict[str, Any]) -> dict[str, Any]:
    """값이 비어 있는 선택적 최상위 키(null·빈 리스트·빈 딕셔너리)를 생략해 입력 토큰을 절감한다 (#150)."""
    return {
        k: v
        for k, v in data.items()
        if not (k in _OPTIONAL_PAYLOAD_KEYS and v in (None, "", [], {}))
    }


def _compact_table_snippet(text: str) -> str:
    """표 원문의 열 정렬을 유지하면서 공통 빈 여백 열·통화 분리 칸·제로폭 공백만 압축한다 (#150)."""
    if "|" not in text:
        return text
    parsed: list[tuple[bool, list[str] | str]] = []
    groups: dict[int, list[list[str]]] = defaultdict(list)

    for ln in text.splitlines():
        clean_ln = ln.replace("\u200b", "")
        if "|" not in clean_ln:
            s_ln = clean_ln.strip()
            if s_ln:
                parsed.append((False, s_ln))
            continue
        cells = [c.strip() for c in clean_ln.split("|")]
        if not any(cells):
            continue
        merged: list[str] = []
        i = 0
        while i < len(cells):
            c = cells[i]
            if c == "$" and i + 1 < len(cells) and cells[i + 1]:
                merged.append("$" + cells[i + 1])
                i += 2
            elif c == "%" and merged and merged[-1]:
                merged[-1] = merged[-1] + "%"
                i += 1
            else:
                merged.append(c)
                i += 1
        parsed.append((True, merged))
        groups[len(merged)].append(merged)

    keep_cols: dict[int, list[int]] = {}
    for w, rows in groups.items():
        if len(rows) >= 2:
            keep_cols[w] = [j for j in range(w) if any(r[j] for r in rows)]
        else:
            r = rows[0]
            lo = 0
            while lo < w and not r[lo]:
                lo += 1
            hi = w
            while hi > lo and not r[hi - 1]:
                hi -= 1
            keep_cols[w] = list(range(lo, hi))

    out_lines: list[str] = []
    for is_row, val in parsed:
        if not is_row:
            out_lines.append(val)  # type: ignore[arg-type]
        else:
            row = val  # type: ignore[assignment]
            kept = [row[j] for j in keep_cols[len(row)]]
            if any(kept):
                out_lines.append(" | ".join(kept))
    return "\n".join(out_lines)


def _wrap_evidences(
    evidences: list[s.EvidenceItem],
    *,
    max_snippet_chars: int = DEFAULT_MAX_SNIPPET_CHARS,
    max_table_snippet_chars: int | None = None,
    agenda_type: s.AgendaType | None = None,
) -> list[dict[str, Any]]:
    """외부 공시 원문 조각을 길이 제한 후 프롬프트 인젝션 격리 데이터 칸으로 감싼다 (기획서 p.6).

    표·각주(`table`·`footnote`)는 기본 4,000자까지 보존해 SCT 마지막 줄·각주 절단을 막고,
    서술형 섹션(`section`)은 `max_snippet_chars`(기본 2,500자)로 제한한다 (#150).
    """
    table_limit = (
        max(max_snippet_chars, DEFAULT_MAX_TABLE_SNIPPET_CHARS)
        if (max_table_snippet_chars is None and max_snippet_chars >= DEFAULT_MAX_SNIPPET_CHARS)
        else (max_table_snippet_chars if max_table_snippet_chars is not None else max_snippet_chars)
    )
    sig_re = (
        _GOVERNANCE_SIGNAL_RE if agenda_type in _GOVERNANCE_WINDOW_TYPES else _SECTION_SIGNAL_RE
    )
    out: list[dict[str, Any]] = []
    for e in _non_empty_evidences(evidences):
        item: dict[str, Any] = {
            "doc_id": e.doc_id,
            "kind": e.kind,
            "content": wrap_untrusted_document(
                e.doc_id,
                e.section,
                (
                    _truncate_snippet(
                        _compact_table_snippet(e.snippet) if e.kind == "table" else e.snippet,
                        table_limit,
                    )
                    if e.kind in ("table", "footnote")
                    else _excerpt_section_snippet(e.snippet, max_snippet_chars, signal_re=sig_re)
                ),
            ),
        }
        if e.page:
            item["page"] = e.page
        out.append(item)
    return out


def _compact_json_schema(node: Any, *, in_properties: bool = False) -> Any:
    """JSON Schema 장식 키(title·description)만 제거(properties 하위 필드명은 보존, #150)."""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if not in_properties and k in ("title", "description"):
                continue
            out[k] = _compact_json_schema(v, in_properties=(k == "properties"))
        return out
    if isinstance(node, list):
        return [_compact_json_schema(x) for x in node]
    return node


@lru_cache(maxsize=16)
def _schema_instruction(schema: type[BaseModel]) -> str:
    spec = json.dumps(
        _compact_json_schema(schema.model_json_schema()),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return (
        f"\n\nReturn ONLY a single valid JSON object matching this {schema.__name__} JSON Schema "
        f"(no extra prose, no markdown code fences):\n{spec}"
    )


def _enforce_plan_budget(
    plan: s.InvestigationPlan,
    agenda: s.AgendaItem,
    budget: s.SearchBudget,
    mapped_rules: list[dict[str, Any]],
    pre_tier: s.PreTierResult | None = None,
) -> s.InvestigationPlan:
    """Block 6 예산 강제: LLM이 Tier별 탐색 턴·샘플 수·생략 플래그를 초과하지 못하게 차단 (#20)."""
    if budget.skip_investigation:
        queries: list[str] = []
    else:
        deduped = list(dict.fromkeys(q.strip() for q in plan.planned_queries if q.strip()))
        queries = deduped[: max(0, budget.max_search_turns)]
    default_rules = [str(r["rule_id"]) for r in mapped_rules if r.get("rule_id")] or ["L1-GOV-01"]
    triggered = list(pre_tier.triggered_rule_ids) if pre_tier is not None else []
    allowed_rules = (
        set(default_rules)
        | set(triggered)
        | set(agenda.detected_red_flags)
        | {
            "GATE-001",
            "RISK-001",
            "RISK-002",
            "RISK-003",
            "RISK-004",
            "L1-GOV-01",
            "L1-GOV-02",
            "L1-CONTEST-01",
        }
        | (set(_COMP_RED_FLAG_IDS) if agenda.agenda_type == s.AgendaType.SAY_ON_PAY else set())
    )
    valid_plan_rules = [rid for rid in plan.mapped_rule_ids if rid in allowed_rules]
    rule_ids = list(dict.fromkeys((valid_plan_rules or default_rules) + triggered))
    return plan.model_copy(
        update={
            "agenda_id": agenda.agenda_id,
            "budget": budget,
            "planned_queries": queries,
            "mapped_rule_ids": rule_ids,
        }
    )


_CANONICAL_REPAIR: dict[s.AuditFailureType, s.RepairAction] = {
    s.AuditFailureType.INVALID_CITATION: s.RepairAction.REDRAFT,
    s.AuditFailureType.MISSING_EVIDENCE: s.RepairAction.REPLAN_SEARCH,
    s.AuditFailureType.NUMERIC_ERROR: s.RepairAction.RECALCULATE,
    s.AuditFailureType.CONTRADICTION: s.RepairAction.REDRAFT,
    s.AuditFailureType.RULE_CONFLICT: s.RepairAction.ESCALATE_TIER1,
    s.AuditFailureType.LOW_CONFIDENCE: s.RepairAction.ESCALATE_TIER1,
    s.AuditFailureType.NONE: s.RepairAction.ESCALATE_TIER1,
}


def _dump_precedent(p: s.Precedent) -> dict[str, Any]:
    # created_at(실행 시각)을 제외해 한도 중단 후 재실행해도 ResponseCache 키가 100% 일치하게 한다
    d = p.model_dump(mode="json", exclude={"created_at"})
    if p.company_name == "[COMPANY_MASKED]":
        d["company_cik"] = "[CIK_MASKED]"
    return d


def _dump_lesson(ls: s.LessonMemory) -> dict[str, Any]:
    return ls.model_dump(mode="json", exclude={"created_at"})


def _normalize_audit_result(
    res: s.AuditResult, replan_count: int, max_replan: int = 2
) -> s.AuditResult:
    """실패 시 수리 경로 정규화 + 재계획 2회 상한 불변식 강제 (#22)."""
    if res.passed:
        return res
    action = res.repair_action
    if action == s.RepairAction.ACCEPT:
        action = _CANONICAL_REPAIR.get(res.failure_type, s.RepairAction.ESCALATE_TIER1)
    if action == s.RepairAction.REPLAN_SEARCH and replan_count >= max_replan:
        action = s.RepairAction.ESCALATE_TIER1
    return res.model_copy(update={"repair_action": action})


class RealAgentLLMClient:
    """AgentLLMClient Protocol 구현 — 키 없으면 Mock 폴백, 있으면 실모델·캐시·비용·Langfuse."""

    def __init__(
        self,
        *,
        anthropic_api_key: str | None = None,
        openai_api_key: str | None = None,
        models: dict[ModelRole, str] | None = None,
        cache: rt.ResponseCache | None = None,
        cache_dir: Path | None = None,
        use_cache: bool = True,
        cost_tracker: rt.CostTracker | None = None,
        tracer: rt.LangfuseTracer | None = None,
        usd_to_krw: float | None = None,
        callers: dict[ModelRole, ProviderCaller] | None = None,
        fallback_mock: MockAgentLLMClient | None = None,
        force_mock: bool = False,
        load_dotenv: bool = False,
        dotenv_path: Path | None = None,
        max_retries: int = 3,
        retry_delay_sec: float = 0.05,
        max_snippet_chars: int = DEFAULT_MAX_SNIPPET_CHARS,
        timeout_sec: float = rt.DEFAULT_TIMEOUT_SEC,
        routine_tier3_auditor_to_claude: bool | None = None,
    ) -> None:
        dotenv_vals = rt.read_llm_dotenv(dotenv_path) if load_dotenv else {}
        self._anthropic_key = (
            anthropic_api_key
            or os.environ.get("ANTHROPIC_API_KEY")
            or dotenv_vals.get("ANTHROPIC_API_KEY")
            or None
        )
        self._openai_key = (
            openai_api_key
            or os.environ.get("OPENAI_API_KEY")
            or dotenv_vals.get("OPENAI_API_KEY")
            or None
        )
        backend = os.environ.get(cc.BACKEND_ENV_VAR) or dotenv_vals.get(cc.BACKEND_ENV_VAR) or ""
        self.backend = backend.strip().lower() or "api"
        use_cli = self.backend == cc.BACKEND_NAME
        self._use_gemini = self.backend == gm.BACKEND_NAME
        defaults = cc.CLAUDE_CLI_DEFAULT_MODELS if use_cli else rt.DEFAULT_MODELS
        # 백엔드가 부를 수 없는 모델 설정값(예: claude_cli에 gpt-4o)은 건너뛴다
        usable: Callable[[str], bool] = cc.is_claude_model if use_cli else bool
        if self._use_gemini:
            defaults, usable = gm.GEMINI_DEFAULT_MODELS, gm.is_gemini_model
        self.models = {}
        for r in ModelRole:
            candidates = [
                (models or {}).get(r),
                os.environ.get(rt.MODEL_ENV_VARS[r]),
                dotenv_vals.get(rt.MODEL_ENV_VARS[r]),
                os.environ.get(rt.LEGACY_MODEL_ENV_VARS[r]),
                dotenv_vals.get(rt.LEGACY_MODEL_ENV_VARS[r]),
            ]
            picked = [m for m in candidates if m and usable(m)]
            self.models[r] = picked[0] if picked else defaults[r]
            if self._use_gemini:
                self.models[r] = self.models[r].strip()
        self.cache = cache or (rt.ResponseCache(cache_dir) if use_cache else None)
        self.cost_tracker = cost_tracker or rt.CostTracker(usd_to_krw=usd_to_krw)
        self.tracer = tracer or rt.LangfuseTracer()
        self._callers, self._mock = dict(callers or {}), fallback_mock or MockAgentLLMClient()
        self._resolved_callers: dict[ModelRole, ProviderCaller] = {}
        self.force_mock, self.max_retries, self.retry_delay_sec = (
            force_mock,
            max_retries,
            retry_delay_sec,
        )
        self.max_snippet_chars = max_snippet_chars
        self.timeout_sec = timeout_sec
        # 옵트인(#150 Case B A/B): 사전 Tier 3·무힌트·찬성 초안만 감사 역할을 CLAUDE(Sonnet)로 낮춤
        routine_aud = (
            (
                os.environ.get("KIC_ROUTINE_TIER3_AUDITOR")
                or dotenv_vals.get("KIC_ROUTINE_TIER3_AUDITOR")
                or ""
            )
            .strip()
            .lower()
        )
        self.routine_tier3_auditor_to_claude = (
            routine_aud in ("sonnet", "claude", "1", "true")
            if routine_tier3_auditor_to_claude is None
            else bool(routine_tier3_auditor_to_claude)
        )
        self.supports_routine_tier3_auditor = True
        if use_cli:  # 키 없이 Claude 구독(Claude Code CLI)으로 세 역할 모두 실호출 (#30, #150)
            cli_timeout = max(timeout_sec, cc.DEFAULT_CLI_TIMEOUT_SEC)
            for r in ModelRole:
                role_effort = cc.resolve_role_effort(r, dotenv_vals)
                self._callers.setdefault(
                    r, cc.claude_cli_caller(timeout=cli_timeout, effort=role_effort)
                )
        if self._use_gemini:
            self.retry_delay_sec = max(retry_delay_sec, gm.MIN_RETRY_DELAY_SEC)
            gemini_key = (
                os.environ.get(gm.API_KEY_ENV_VAR) or dotenv_vals.get(gm.API_KEY_ENV_VAR) or ""
            ).strip()
            for r in ModelRole if gemini_key else ():
                self._callers.setdefault(
                    r,
                    gm.gemini_caller(
                        gemini_key,
                        timeout=max(timeout_sec, gm.DEFAULT_GEMINI_TIMEOUT_SEC),
                        thinking_level=gm.GEMINI_THINKING_LEVELS.get(r),
                    ),
                )

    def has_live_backend(self, role: ModelRole) -> bool:
        if self.force_mock:
            return False
        if role in self._callers:
            return True
        if self._use_gemini:  # Gemini 키가 없다고 다른 회사 키로 넘어가지 않는다
            return False
        return bool(self._anthropic_key if role is ModelRole.CLAUDE else self._openai_key)

    def _resolve_caller(self, role: ModelRole) -> tuple[str, ProviderCaller]:
        provider = "anthropic" if role is ModelRole.CLAUDE else "openai"
        if role in self._callers:
            return provider, self._callers[role]
        if role in self._resolved_callers:
            return provider, self._resolved_callers[role]
        if self._use_gemini:
            raise RuntimeError(f"{gm.API_KEY_ENV_VAR}가 설정되지 않았습니다")
        if role is ModelRole.CLAUDE and self._anthropic_key:
            caller = rt.anthropic_caller(self._anthropic_key, timeout=self.timeout_sec)
            self._resolved_callers[role] = caller
            return provider, caller
        if role in (ModelRole.GPT, ModelRole.MINI) and self._openai_key:
            caller = rt.openai_caller(self._openai_key, timeout=self.timeout_sec)
            self._resolved_callers[role] = caller
            return provider, caller
        raise RuntimeError(f"{role.value} 호출용 API 키가 설정되지 않았습니다")

    def _finish(
        self,
        role: ModelRole,
        op: str,
        sp: str,
        up: str,
        resp: RawLLMResponse,
        t0: float,
        meta: dict[str, Any] | None,
    ) -> RawLLMResponse:
        dt = (time.perf_counter() - t0) * 1000
        rec = self.cost_tracker.record(
            role.value,
            resp.provider or "cache",
            resp.model,
            op,
            resp.input_tokens,
            resp.output_tokens,
            cached=resp.cached,
            latency_ms=dt,
            metadata=meta,
            cost_usd=resp.cost_usd,
        )
        self.tracer.log_generation(system=sp, user=up, output=resp.text, rec=rec)
        return resp

    def complete(
        self,
        role: ModelRole,
        system_prompt: str,
        user_prompt: str,
        *,
        operation: str = "complete",
        temperature: float = 0.0,
        max_tokens: int = 2048,
        use_cache: bool | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RawLLMResponse:
        """Claude·GPT·mini 공통 호출: 캐시 조회 → 3회 재시도 → 비용 집계 → Langfuse 기록."""
        model = self.models[role]
        cache = self.cache if use_cache is not False else None
        key = rt.ResponseCache.make_key(model, system_prompt, user_prompt, temperature, max_tokens)
        t0 = time.perf_counter()
        if cache is not None and (hit := cache.get(key)) is not None:
            return self._finish(role, operation, system_prompt, user_prompt, hit, t0, metadata)
        provider, caller = self._resolve_caller(role)
        resp = retry_with_backoff(
            lambda: caller(model, system_prompt, user_prompt, temperature, max_tokens),
            max_retries=self.max_retries,
            base_delay_sec=self.retry_delay_sec,
            retry_if=rt.is_retryable_llm_error,
        )
        if not resp.provider:
            resp = RawLLMResponse(
                resp.text,
                resp.model,
                resp.input_tokens,
                resp.output_tokens,
                False,
                provider,
                resp.cost_usd,
            )
        if cache is not None:
            cache.set(key, resp, operation=operation)
        return self._finish(role, operation, system_prompt, user_prompt, resp, t0, metadata)

    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        role: ModelRole = ModelRole.MINI,
        operation: str = "extract_json",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """소형(mini) 폴백 추출·구조화 JSON 파싱 공통 유틸 (검증 통과 시에만 캐시 저장)."""
        model = self.models[role]
        key = rt.ResponseCache.make_key(model, system_prompt, user_prompt, 0.0, 2048)
        if self.cache is not None and (hit := self.cache.get(key)) is not None:
            t0 = time.perf_counter()
            try:
                cached_data = json.loads(rt.strip_json_fence(hit.text))
                if not isinstance(cached_data, dict):
                    raise TypeError("cached JSON is not a dict")
            except (ValueError, TypeError):
                logging.getLogger(__name__).warning(
                    "%s 캐시 응답 JSON 객체 검증 실패 — 오염 캐시 무시 후 재호출", operation
                )
            else:
                self._finish(role, operation, system_prompt, user_prompt, hit, t0, metadata)
                return cached_data
        resp = self.complete(
            role,
            system_prompt,
            user_prompt,
            operation=operation,
            use_cache=False,
            metadata=metadata,
        )
        data = json.loads(rt.strip_json_fence(resp.text))
        if not isinstance(data, dict):
            raise TypeError("LLM JSON 응답이 객체(dict)가 아닙니다")
        if self.cache is not None:
            self.cache.set(key, resp, operation=operation)
        return data

    def call_whole_proxy(
        self,
        prompt: str,
        *,
        role: ModelRole = ModelRole.CLAUDE,
        max_prompt_chars: int = DEFAULT_MAX_WHOLE_PROXY_CHARS,
    ) -> dict[str, str]:
        """기준선 B2(`WholeProxyLLM`) 어댑터 — 키가 없으면 MockWholeProxyLLM으로 폴백."""
        if not self.has_live_backend(role):
            from kic_proxy_agent.engine.baselines import MockWholeProxyLLM

            return self._mock_call(role, "whole_proxy", lambda: MockWholeProxyLLM()(prompt))
        clipped = _truncate_snippet(prompt, max_prompt_chars)
        try:
            raw = self.extract_json(
                "Return JSON mapping agenda_id to vote.",
                clipped,
                role=role,
                operation="whole_proxy",
            )
        except (ValueError, TypeError) as exc:
            logging.getLogger(__name__).warning(
                "B2 whole_proxy JSON 파싱 실패(미응답 처리): %s", exc
            )
            return {}
        return {str(k): str(v) for k, v in raw.items()}

    def _mock_call(
        self, role: ModelRole, op: str, fn: Callable[[], Any], meta: dict[str, Any] | None = None
    ) -> Any:
        t0 = time.perf_counter()
        out = fn()
        self.cost_tracker.record(
            role.value,
            "mock",
            "mock",
            op,
            latency_ms=(time.perf_counter() - t0) * 1000,
            metadata=meta,
        )
        return out

    def _model_call(
        self,
        role: ModelRole,
        schema: type[_M],
        op: str,
        payload: dict[str, Any],
        *,
        temperature: float = 0.0,
        system_prompt: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> _M:
        base_sp = system_prompt or f"Return valid JSON only conforming to {schema.__name__} schema."
        sp = base_sp + _schema_instruction(schema)
        up = json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))
        model = self.models[role]
        key = rt.ResponseCache.make_key(model, sp, up, temperature, 2048)

        if self.cache is not None and (hit := self.cache.get(key)) is not None:
            t0 = time.perf_counter()
            try:
                parsed = schema.model_validate_json(rt.strip_json_fence(hit.text))
            except ValidationError:
                logging.getLogger(__name__).warning(
                    "%s 캐시 응답 스키마 검증 실패 — 오염 캐시 무시 후 재호출", op
                )
            else:
                self._finish(role, op, sp, up, hit, t0, metadata)
                return parsed

        resp = self.complete(
            role, sp, up, operation=op, temperature=temperature, use_cache=False, metadata=metadata
        )
        try:
            parsed = schema.model_validate_json(rt.strip_json_fence(resp.text))
            if self.cache is not None:
                self.cache.set(key, resp, operation=op)
            return parsed
        except ValidationError as exc:
            errs = [
                {"loc": list(e.get("loc", ())), "msg": str(e.get("msg", ""))}
                for e in exc.errors()[:5]
            ]
            repair_sp = _SCHEMA_REPAIR_SYSTEM_PROMPT + _schema_instruction(schema)
            repair_up = json.dumps(
                {
                    "schema": schema.__name__,
                    "validation_errors": errs,
                    "raw_output": _truncate_snippet(resp.text, 4000),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            repaired = self.complete(
                role,
                repair_sp,
                repair_up,
                operation=f"{op}_schema_repair",
                temperature=0.0,
                use_cache=False,
                metadata=metadata,
            )
            parsed = schema.model_validate_json(rt.strip_json_fence(repaired.text))
            if self.cache is not None:
                self.cache.set(key, repaired, operation=op)
            return parsed

    # --- AgentLLMClient Protocol 구현 (#20~#23 도메인 프롬프트·가드 연동) ---

    def plan_investigation(self, *args: Any, **kwargs: Any) -> s.InvestigationPlan:
        ag: s.AgendaItem = args[0] if args else kwargs["agenda"]
        if not self.has_live_backend(ModelRole.CLAUDE):
            return self._mock_call(
                ModelRole.CLAUDE,
                "plan_investigation",
                lambda: self._mock.plan_investigation(*args, **kwargs),
                {"agenda_id": ag.agenda_id},
            )
        pre: s.PreTierResult = args[1] if len(args) > 1 else kwargs["pre_tier"]
        rules: list[dict[str, Any]] = args[2] if len(args) > 2 else kwargs["mapped_rules"]
        bgt: s.SearchBudget = args[3] if len(args) > 3 else kwargs["budget"]
        precs: list[s.Precedent] = args[4] if len(args) > 4 else kwargs["precedents"]
        lessons: list[s.LessonMemory] = args[5] if len(args) > 5 else kwargs["lessons"]
        replan_reason = args[6] if len(args) > 6 else kwargs.get("replan_reason")
        human_instruction = args[7] if len(args) > 7 else kwargs.get("human_instruction")
        human_question_answer = args[8] if len(args) > 8 else kwargs.get("human_question_answer")
        missing_queries = args[9] if len(args) > 9 else kwargs.get("missing_queries")
        additional_filing_note = (
            args[10] if len(args) > 10 else kwargs.get("additional_filing_note")
        )
        # 기획서 p.5·p.9 비용 절감(-45%): 일상 Tier 3(탐색 생략)는 불필요한 Planner LLM 호출을 생략
        if (
            bgt.skip_investigation
            and not replan_reason
            and not human_instruction
            and not additional_filing_note
            and not ag.extracted_facts.get("requires_human_clarification")
        ):
            return _enforce_plan_budget(
                s.InvestigationPlan(
                    agenda_id=ag.agenda_id,
                    hypothesis="사전 Tier 3(기존 정책 충족) 안건으로 탐색 및 Planner LLM 호출 생략",
                    required_evidence=["기본 추출 표 1건"],
                    planned_queries=[],
                    mapped_rule_ids=[],
                    budget=bgt,
                ),
                ag,
                bgt,
                rules,
                pre,
            )
        data = _compact_payload(
            {
                "agenda": _slim_agenda_for_llm(ag),
                "pre_tier": pre.model_dump(mode="json"),
                "mapped_rules": _slim_rules_for_llm(rules),
                "budget": bgt.model_dump(mode="json"),
                "precedents": [_dump_precedent(p) for p in precs],
                "lessons": [_dump_lesson(ls) for ls in lessons],
                "replan_reason": replan_reason,
                "human_instruction": human_instruction,
                "human_question_answer": human_question_answer,
                "missing_queries": missing_queries,
                "additional_filing_note": additional_filing_note,
            }
        )
        plan = self._model_call(
            ModelRole.CLAUDE,
            s.InvestigationPlan,
            "plan_investigation",
            data,
            system_prompt=pr.PLANNER_SYSTEM_PROMPT,
            metadata={"agenda_id": ag.agenda_id},
        )
        return _enforce_plan_budget(plan, ag, bgt, rules, pre)

    def draft_votes(self, *args: Any, **kwargs: Any) -> list[s.VoteDraft]:
        ag: s.AgendaItem = args[0] if args else kwargs["agenda"]
        if not self.has_live_backend(ModelRole.CLAUDE):
            return self._mock_call(
                ModelRole.CLAUDE,
                "draft_votes",
                lambda: self._mock.draft_votes(*args, **kwargs),
                {"agenda_id": ag.agenda_id},
            )
        plan: s.InvestigationPlan = args[1] if len(args) > 1 else kwargs["plan"]
        evs: list[s.EvidenceItem] = args[2] if len(args) > 2 else kwargs["evidences"]
        precs: list[s.Precedent] = args[3] if len(args) > 3 else kwargs["precedents"]
        peers: list[s.Precedent] = args[4] if len(args) > 4 else kwargs["peer_precedents"]
        rules: list[dict[str, Any]] = args[5] if len(args) > 5 else kwargs["mapped_rules"]
        n = max(1, plan.budget.draft_samples)
        non_empty_ids = {e.doc_id for e in evs if e.snippet.strip()}
        valid_docs = sorted(non_empty_ids) or sorted(
            {e.doc_id for e in evs} | set(ag.source_doc_ids)
        )
        valid_rules = sorted(
            {str(r["rule_id"]) for r in rules if r.get("rule_id")}
            | set(ag.detected_red_flags)
            | set(plan.mapped_rule_ids)
            | (set(_COMP_RED_FLAG_IDS) if ag.agenda_type == s.AgendaType.SAY_ON_PAY else set())
        ) or ["L1-GOV-01", "L1-GOV-02"]
        conf_precs = [
            p for p in precs if p.status == s.PrecedentStatus.CONFIRMED and p.rationale.strip()
        ]
        conf_peers = [
            p for p in peers if p.status == s.PrecedentStatus.CONFIRMED and p.rationale.strip()
        ]
        valid_prec_ids = {p.precedent_id for p in (*conf_precs, *conf_peers)}
        audit_feedback = args[9] if len(args) > 9 else kwargs.get("audit_feedback")
        base = _compact_payload(
            {
                "agenda": _slim_agenda_for_llm(ag),
                "plan": _slim_plan_for_drafter(plan),
                "evidences": _wrap_evidences(
                    evs, max_snippet_chars=self.max_snippet_chars, agenda_type=ag.agenda_type
                ),
                "valid_doc_ids": valid_docs,
                "valid_rule_ids": valid_rules,
                "precedents": [_dump_precedent(p) for p in conf_precs],
                "peer_precedents": [_dump_precedent(p) for p in conf_peers],
                "mapped_rules": _slim_rules_for_llm(rules),
                "human_instruction": args[6] if len(args) > 6 else kwargs.get("human_instruction"),
                "human_question_answer": (
                    args[7] if len(args) > 7 else kwargs.get("human_question_answer")
                ),
                "recalculated_metrics": (
                    args[8] if len(args) > 8 else kwargs.get("recalculated_metrics")
                ),
                "audit_feedback": audit_feedback,
            }
        )
        doc_set, rule_set = set(valid_docs), set(valid_rules)
        drafts: list[s.VoteDraft] = []
        for i in range(n):
            meta = {"agenda_id": ag.agenda_id, "sample": i + 1}
            draft = self._model_call(
                ModelRole.CLAUDE,
                s.VoteDraft,
                "draft_votes",
                {**base, "sample": i + 1},
                temperature=0.0 if n == 1 else 0.2,
                system_prompt=pr.DRAFTER_SYSTEM_PROMPT,
                metadata=meta,
            ).model_copy(update={"agenda_id": ag.agenda_id, "sample_index": i + 1})
            if doc_set and rule_set:
                ok, invalid = validate_citations_deterministic(draft, doc_set, rule_set)
                if not ok:
                    repair_payload = {
                        "agenda": {
                            "agenda_id": ag.agenda_id,
                            "title": ag.title,
                            "agenda_type": ag.agenda_type.value,
                        },
                        "sample": i + 1,
                        "valid_doc_ids": valid_docs,
                        "valid_rule_ids": valid_rules,
                        "evidence_index": [
                            {
                                "doc_id": e.doc_id,
                                "content": wrap_untrusted_document(
                                    e.doc_id, e.section, _truncate_snippet(e.snippet, 300)
                                ),
                            }
                            for e in _non_empty_evidences(evs)
                        ],
                        "previous_draft": draft.model_dump(mode="json"),
                        "invalid_ids": invalid,
                    }
                    draft = self._model_call(
                        ModelRole.CLAUDE,
                        s.VoteDraft,
                        "draft_votes_citation_repair",
                        repair_payload,
                        temperature=0.0,
                        system_prompt=pr.DRAFTER_CITATION_REPAIR_PROMPT,
                        metadata=meta,
                    ).model_copy(update={"agenda_id": ag.agenda_id, "sample_index": i + 1})
            draft = draft.model_copy(
                update={
                    "cited_precedent_ids": [
                        pid for pid in draft.cited_precedent_ids if pid in valid_prec_ids
                    ]
                }
            )
            drafts.append(self._draft_in_korean(draft, meta))
        return drafts

    def _in_korean(self, texts: list[str], metadata: dict[str, Any]) -> list[str]:
        """영어로 답한 문장만 다시 불러 한국어로 바꾼다 (최대 2번, #264).

        끝내 실패하거나 수치가 달라진 문장은 원문을 둔다: 분석을 멈추거나 틀린 수치를 보이지 않게.
        한도 초과·인증 오류처럼 실행을 멈춰야 하는 것은 그대로 올린다.
        """
        out = list(texts)
        for attempt in (1, 2):
            todo = [i for i, t in enumerate(out) if t.strip() and not is_korean(t)]
            if not todo:
                return out
            payload: dict[str, Any] = {"texts": [out[i] for i in todo]}
            if attempt > 1:  # 응답 캐시가 같은 답을 돌려주지 않게
                payload["attempt"] = attempt

            try:
                answer = self._model_call(
                    ModelRole.CLAUDE,
                    KoreanTexts,
                    "rewrite_korean",
                    payload,
                    system_prompt=pr.KOREAN_REWRITE_PROMPT,
                    metadata=metadata,
                )
            except ValidationError:
                continue
            except Exception as exc:
                # 잘림·차단·시간 초과(HTTP 상태 없음)는 원문을 두고 계속한다 (#277)
                no_answer = (
                    isinstance(exc, (rt.LLMStoppedError, gm.GeminiError))
                    and getattr(exc, "status_code", None) is None
                )
                if not (no_answer or rt.is_retryable_llm_error(exc)):
                    raise
                logging.getLogger(__name__).warning("한국어 다시 쓰기 실패: %s", exc)
                break
            if len(answer.texts) != len(todo):
                continue
            for i, ko in zip(todo, answer.texts, strict=True):
                if is_korean(ko) and numbers_kept(out[i], ko):
                    out[i] = ko
        if left := sum(1 for t in out if t.strip() and not is_korean(t)):
            logging.getLogger(__name__).warning("한국어로 바꾸지 못한 문장 %d개", left)
        return out

    def _draft_in_korean(self, draft: s.VoteDraft, metadata: dict[str, Any]) -> s.VoteDraft:
        """요약·근거·반론을 한국어로. 찬반·인용·확신도는 건드리지 않는다."""
        texts = [draft.summary, draft.counter_argument, *(c.statement for c in draft.claims)]
        ko = self._in_korean(texts, metadata)
        if ko == texts:
            return draft
        claims = [
            c.model_copy(update={"statement": t}) for c, t in zip(draft.claims, ko[2:], strict=True)
        ]
        return draft.model_copy(
            update={"summary": ko[0], "counter_argument": ko[1], "claims": claims}
        )

    def audit_draft(self, *args: Any, **kwargs: Any) -> s.AuditResult:
        ag: s.AgendaItem = args[0] if args else kwargs["agenda"]
        routine_t3 = bool(kwargs.pop("routine_tier3", False))
        role = (
            ModelRole.CLAUDE
            if (
                routine_t3
                and self.routine_tier3_auditor_to_claude
                and self.has_live_backend(ModelRole.CLAUDE)
            )
            else ModelRole.GPT
        )
        if not self.has_live_backend(role):
            return self._mock_call(
                role,
                "audit_draft",
                lambda: self._mock.audit_draft(*args, **kwargs),
                {"agenda_id": ag.agenda_id},
            )
        draft: s.VoteDraft = args[1] if len(args) > 1 else kwargs["draft"]
        evs: list[s.EvidenceItem] = args[2] if len(args) > 2 else kwargs["evidences"]
        docs: set[str] = args[3] if len(args) > 3 else kwargs["valid_doc_ids"]
        rules: set[str] = args[4] if len(args) > 4 else kwargs["valid_rule_ids"]
        # 기획서 p.6 환각 방지 하드 가드 1: 읽히지 않았거나 본문이 빈 문서·없는 조항 ID 인용 차단
        non_empty_ev_ids = {e.doc_id for e in evs if e.snippet.strip()}
        effective_docs = docs & non_empty_ev_ids
        ok, invalid = validate_citations_deterministic(draft, effective_docs, rules)
        if not ok:
            return s.AuditResult(
                passed=False,
                failure_type=s.AuditFailureType.INVALID_CITATION,
                repair_action=s.RepairAction.REDRAFT,
                confidence=0.0,
                notes=f"결정론적 인용 검증 실패 (미조회/빈 문서 또는 없는 ID): {', '.join(invalid)}",
                invalid_ids=invalid,
            )
        replan_count: int = args[5] if len(args) > 5 else kwargs["replan_count"]
        recalc: dict[str, float] | None = (
            args[6] if len(args) > 6 else kwargs.get("recalculated_metrics")
        )
        # 하드 가드 2: 추출·주장 수치 불일치 감지 시 결정론적 재계산/재작성 경로로 즉시 라우팅 (#22)
        if (num_err := check_numeric_consistency(ag, recalc, draft=draft)) is not None:
            return num_err
        data = _compact_payload(
            {
                "agenda": _slim_agenda_for_llm(ag),
                "draft": draft.model_dump(mode="json"),
                "evidences": _wrap_evidences(
                    evs, max_snippet_chars=self.max_snippet_chars, agenda_type=ag.agenda_type
                ),
                "valid_doc_ids": sorted(effective_docs),
                "valid_rule_ids": sorted(rules),
                "replan_count": replan_count,
                "recalculated_metrics": recalc,
                "synthesis_feedback": args[7]
                if len(args) > 7
                else kwargs.get("synthesis_feedback"),
            }
        )
        res = self._model_call(
            role,
            s.AuditResult,
            "audit_draft",
            data,
            system_prompt=pr.AUDITOR_SYSTEM_PROMPT,
            metadata={"agenda_id": ag.agenda_id},
        )
        return _normalize_audit_result(res, replan_count)

    def check_meeting_synthesis(
        self, meeting: s.MeetingBundle, agenda_results: dict[str, s.AgendaAnalysisResult]
    ) -> s.SynthesisReport:
        if not self.has_live_backend(ModelRole.CLAUDE):
            return self._mock_call(
                ModelRole.CLAUDE,
                "check_meeting_synthesis",
                lambda: self._mock.check_meeting_synthesis(meeting, agenda_results),
                {"meeting_id": meeting.meeting_id},
            )
        agendas_summary: dict[str, dict[str, Any]] = {}
        for aid, r in agenda_results.items():
            entry: dict[str, Any] = {
                "title": r.agenda.title,
                "agenda_type": r.agenda.agenda_type.value,
                "is_comp_committee_chair": bool(
                    r.agenda.extracted_facts.get("is_comp_committee_chair", False)
                ),
                "final_tier": int(r.final_tier),
                "recommended_vote": r.selected_draft.recommended_vote.value,
                "engagement_flag": r.selected_draft.engagement_flag,
                "summary": _truncate_snippet(r.selected_draft.summary, 400),
                "claims": [c.statement for c in r.selected_draft.claims],
            }
            if dir_name := r.agenda.extracted_facts.get("director_name"):
                entry["director_name"] = dir_name
            if r.agenda.detected_red_flags:
                entry["detected_red_flags"] = r.agenda.detected_red_flags
            agendas_summary[aid] = entry
        data = {
            "meeting_id": meeting.meeting_id,
            "company_name": meeting.company_name,
            "agendas": agendas_summary,
        }
        report = self._model_call(
            ModelRole.CLAUDE,
            s.SynthesisReport,
            "check_meeting_synthesis",
            data,
            system_prompt=pr.SYNTHESIS_SYSTEM_PROMPT,
            metadata={"meeting_id": meeting.meeting_id},
        )
        ko = self._in_korean(
            [i.description for i in report.issues], {"meeting_id": meeting.meeting_id}
        )
        report = report.model_copy(
            update={
                "issues": [
                    i.model_copy(update={"description": t})
                    for i, t in zip(report.issues, ko, strict=True)
                ]
            }
        )
        return enforce_synthesis_consistency(meeting, agenda_results, report)


def make_llm_client(**kwargs: Any) -> RealAgentLLMClient:
    """기본 LLM 클라이언트 팩토리 (API 키 없으면 자동으로 Mock 폴백)."""
    return RealAgentLLMClient(**kwargs)
