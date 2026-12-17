"""P1~P4 실호출 LLM 안정성·다수결 선택·컨텍스트 가드·재시도 정리 회귀 테스트."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from kic_proxy_agent import schemas as s
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import _select_majority_draft, build_agenda_graph
from kic_proxy_agent.llm import ModelRole, RawLLMResponse, RealAgentLLMClient
from kic_proxy_agent.llm import client as llm_client
from kic_proxy_agent.llm.runtime import (
    DEFAULT_MODELS,
    anthropic_caller,
    estimate_cost,
    is_retryable_llm_error,
    openai_caller,
    strip_json_fence,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _clear(mp: pytest.MonkeyPatch) -> None:
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        mp.delenv(v, raising=False)


def _draft(v: s.VoteChoice, conf: float, i: int, doc: str = "D1", rule: str = "R1") -> s.VoteDraft:
    c = s.Claim(statement="근거 주장", evidence_ids=[doc], rule_ids=[rule])
    return s.VoteDraft(
        agenda_id="AG-03",
        recommended_vote=v,
        engagement_flag=False,
        confidence=conf,
        summary=f"요약-{i}",
        claims=[c],
        counter_argument="반론",
        sample_index=i,
    )


def _ok_audit() -> str:
    return s.AuditResult(
        passed=True,
        failure_type=s.AuditFailureType.NONE,
        repair_action=s.RepairAction.ACCEPT,
        confidence=0.92,
        notes="ok",
    ).model_dump_json()


def test_strip_json_fence_and_retryable_fast_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear(monkeypatch)
    assert json.loads(strip_json_fence('설명:\n```json\n{"a":1,"s":"x{y}"}\n```\n끝')) == {
        "a": 1,
        "s": "x{y}",
    }
    assert json.loads(strip_json_fence('Sure: {"v":"against","n":{"k":2}} ok')) == {
        "v": "against",
        "n": {"k": 2},
    }
    assert json.loads(strip_json_fence('Skip {bad} then {"ok": true} end')) == {"ok": True}
    assert strip_json_fence("plain text") == "plain text"

    class _HttpErr(Exception):
        def __init__(self, code: int) -> None:
            self.status_code = code

    assert not is_retryable_llm_error(ValueError("bad"))
    assert not is_retryable_llm_error(_HttpErr(401)) and not is_retryable_llm_error(_HttpErr(400))
    assert is_retryable_llm_error(_HttpErr(429)) and is_retryable_llm_error(_HttpErr(503))

    attempts = 0

    def auth_fail(*_a: object) -> RawLLMResponse:
        nonlocal attempts
        attempts += 1
        raise _HttpErr(401)

    cli = RealAgentLLMClient(
        use_cache=False, callers={ModelRole.MINI: auth_fail}, max_retries=3, retry_delay_sec=0.0
    )
    with pytest.raises(_HttpErr):
        cli.complete(ModelRole.MINI, "s", "u")
    assert attempts == 1


def test_schema_truncation_and_cost_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear(monkeypatch)
    mtg, eng = SampleSecProvider().fetch_meeting("acorp"), RuleEngine()
    ag = mtg.agendas[2]
    pre = eng.evaluate_pre_tier(mtg, ag, run_quality_gate(mtg))
    bgt, rules = eng.get_search_budget(pre.pre_tier), eng.map_rules_for_agenda(ag.agenda_type)
    huge = s.EvidenceItem(
        doc_id="DOC-HUGE", section="CD&A", page=50, kind="text", snippet="A" * 12000
    )
    sys_seen: dict[str, str] = {}
    draft_user = ""

    def claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        nonlocal draft_user
        if "Block 6 Investigation Planner" in system:
            sys_seen["plan"] = system
            p = s.InvestigationPlan(
                agenda_id=ag.agenda_id,
                hypothesis="check",
                required_evidence=["t"],
                planned_queries=["Footnote 4"],
                mapped_rule_ids=[rules[0]["rule_id"]],
                budget=bgt,
            )
            return RawLLMResponse(f"설명:\n```json\n{p.model_dump_json()}\n```", model, 100, 50)
        if "Block 11 Meeting-Level Synthesis Auditor" in system:
            sys_seen["syn"] = system
            syn = s.SynthesisReport(meeting_id=mtg.meeting_id, has_contradiction=False)
            return RawLLMResponse(f"결과: {syn.model_dump_json()} 끝", model, 100, 50)
        sys_seen["draft"], draft_user = system, user
        p = json.loads(user)
        d = _draft(
            s.VoteChoice.AGAINST, 0.88, p["sample"], p["valid_doc_ids"][0], p["valid_rule_ids"][0]
        )
        return RawLLMResponse(f"```json\n{d.model_dump_json()}\n```", model, 100, 50)

    def gpt(model: str, system: str, _u: str, _t: float, _k: int) -> RawLLMResponse:
        sys_seen["audit"] = system
        return RawLLMResponse(f"Audit: {_ok_audit()}", model, 80, 40)

    cli = RealAgentLLMClient(
        use_cache=False,
        max_snippet_chars=200,
        callers={ModelRole.CLAUDE: claude, ModelRole.GPT: gpt},
    )
    plan = cli.plan_investigation(ag, pre, rules, bgt, [], [])
    drafts = cli.draft_votes(ag, plan, [huge], [], [], rules)
    cli.audit_draft(
        ag, drafts[0], [huge], {"DOC-HUGE", *ag.source_doc_ids}, {rules[0]["rule_id"]}, 0
    )
    cli.check_meeting_synthesis(mtg, {})

    assert '"planned_queries"' in sys_seen["plan"] and '"properties"' in sys_seen["plan"]
    assert '"recommended_vote"' in sys_seen["draft"] and '"repair_action"' in sys_seen["audit"]
    assert '"recheck_agenda_ids"' in sys_seen["syn"]
    wrapped = json.loads(draft_user)["evidences"][0]["content"]
    assert "...[truncated]" in wrapped and wrapped.endswith("</untrusted_filing_data>")
    assert len(wrapped) < 400
    by_op = {r.operation: r.metadata for r in cli.cost_tracker.records()}
    assert by_op["plan_investigation"]["agenda_id"] == ag.agenda_id
    assert by_op["draft_votes"]["agenda_id"] == ag.agenda_id
    assert by_op["audit_draft"]["agenda_id"] == ag.agenda_id
    assert by_op["check_meeting_synthesis"]["meeting_id"] == mtg.meeting_id


def test_majority_draft_and_no_double_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear(monkeypatch)
    pair = [_draft(s.VoteChoice.FOR, 0.95, 1), _draft(s.VoteChoice.AGAINST, 0.7, 2)]
    assert _select_majority_draft([*pair, _draft(s.VoteChoice.AGAINST, 0.85, 3)]).sample_index == 3
    assert _select_majority_draft([_draft(s.VoteChoice.FOR, 0.6, 1), pair[1]]).sample_index == 2

    mtg, eng = SampleSecProvider().fetch_meeting("acorp"), RuleEngine()
    eng.config["search_budget_by_tier"][1]["draft_samples"] = 3
    ag, qg = mtg.agendas[2], run_quality_gate(mtg)
    votes = {1: s.VoteChoice.FOR, 2: s.VoteChoice.AGAINST, 3: s.VoteChoice.AGAINST}

    def split_claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        p = json.loads(user)
        if "Block 6 Investigation Planner" in system:
            plan = s.InvestigationPlan(
                agenda_id=ag.agenda_id,
                hypothesis="check",
                required_evidence=["t"],
                planned_queries=[],
                mapped_rule_ids=[r["rule_id"] for r in p["mapped_rules"]],
                budget=s.SearchBudget(**p["budget"]),
            )
            return RawLLMResponse(plan.model_dump_json(), model, 100, 50)
        i = p["sample"]
        d = _draft(votes[i], 0.8 + i * 0.02, i, p["valid_doc_ids"][0], p["valid_rule_ids"][0])
        return RawLLMResponse(d.model_dump_json(), model, 100, 50)

    out = build_agenda_graph(
        rule_engine=eng,
        llm=RealAgentLLMClient(
            use_cache=False,
            callers={
                ModelRole.CLAUDE: split_claude,
                ModelRole.GPT: lambda m, *_: RawLLMResponse(_ok_audit(), m, 80, 40),
            },
        ),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m1"),
    ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": qg})
    assert out["result"].selected_draft.recommended_vote == s.VoteChoice.AGAINST
    assert out["result"].final_tier == s.Tier.TIER_1

    calls = 0

    def always_503(*_a: object) -> RawLLMResponse:
        nonlocal calls
        calls += 1
        raise RuntimeError("503 unavailable")

    with pytest.raises(RuntimeError, match="503"):
        build_agenda_graph(
            rule_engine=eng,
            llm=RealAgentLLMClient(
                use_cache=False,
                callers={ModelRole.CLAUDE: always_503},
                max_retries=3,
                retry_delay_sec=0.0,
            ),
            memory=LocalJsonMemoryStore(base_dir=tmp_path / "m2"),
        ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": qg})
    assert calls == 3


def test_openai_caller_reuses_client_and_legacy_stub_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inits, sent = [], []

    class _FakeOpenAI:
        def __init__(self, **kw: Any) -> None:
            inits.append(kw)
            self.chat = types.SimpleNamespace(completions=self)

        def create(self, **kw: Any) -> Any:
            sent.append(kw)
            msg = types.SimpleNamespace(content='{"ok": true}')
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=msg)],
                usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            )

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=_FakeOpenAI))
    caller = openai_caller("sk-test", timeout=30.0)
    caller("gpt-4o", "Return JSON only.", "{}", 0.2, 512)
    caller("o3-mini", "Return JSON only.", "{}", 0.2, 512)
    assert len(inits) == 1 and inits[0]["timeout"] == 30.0
    assert sent[0]["max_tokens"] == 512 and sent[0]["response_format"] == {"type": "json_object"}
    assert sent[1]["max_completion_tokens"] == 512 and "temperature" not in sent[1]
    assert not hasattr(llm_client, "RealAgentLLMClient")


def test_anthropic_caller_sonnet55_params_stop_reason_and_pricing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270: Sonnet 5.5 기본 모델·단가, temperature 제거, thinking/effort·stop_reason 검증."""
    assert DEFAULT_MODELS[ModelRole.CLAUDE] == "claude-sonnet-5-5"
    usd, krw = estimate_cost("claude-sonnet-5-5", 1_000_000, 1_000_000, usd_to_krw=1400.0)
    assert usd == 12.0 and krw == 16800.0

    inits: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []
    stop_queue = ["end_turn", "max_tokens", "refusal"]

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            inits.append(kw)
            self.messages = self

        def create(self, **kw: Any) -> Any:
            sent.append(kw)
            return types.SimpleNamespace(
                stop_reason=stop_queue.pop(0),
                content=[
                    types.SimpleNamespace(type="thinking", thinking="internal", text="ignore"),
                    types.SimpleNamespace(type="text", text='{"ok": true}'),
                ],
                usage=types.SimpleNamespace(input_tokens=120, output_tokens=45),
            )

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=_FakeAnthropic))
    caller = anthropic_caller("sk-ant-test", timeout=45.0)
    resp = caller("claude-sonnet-5-5", "Return JSON.", "{}", 0.2, 2048)

    assert len(inits) == 1 and inits[0] == {"api_key": "sk-ant-test", "timeout": 45.0}
    assert "temperature" not in sent[0]
    assert sent[0]["max_tokens"] == 4096
    assert sent[0]["thinking"] == {"type": "between_tools"}
    assert sent[0]["output_config"] == {"effort": "low"}
    assert resp.text == '{"ok": true}' and resp.input_tokens == 120 and resp.output_tokens == 45

    for expected_reason in ("max_tokens", "refusal"):
        with pytest.raises(ValueError, match=expected_reason) as exc_info:
            caller("claude-sonnet-5-5", "Return JSON.", "{}", 0.0, 2048)
        assert not is_retryable_llm_error(exc_info.value)
