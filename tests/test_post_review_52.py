"""이슈 #52: PR #41~#46 사후 리뷰 지적 회귀 테스트.

안건·수치는 모두 테스트용 합성 값이다 (실제 기업 수치 아님).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kic_proxy_agent.db import close_checkpointer, open_checkpointer
from kic_proxy_agent.engine.baselines import predict_b1
from kic_proxy_agent.engine.tier_engine import DEFAULT_RULES_PATH, RuleEngine, RuleThresholds
from kic_proxy_agent.ingest.additional_filings import match_affected_agendas
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    QualityGateResult,
    Tier,
    VoteChoice,
)
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

GATE_OK = QualityGateResult(passed=True)


def _agenda(aid: str, pn: str, agenda_type: AgendaType, **kw) -> AgendaItem:
    return AgendaItem(
        agenda_id=aid, proposal_number=pn, title="Synthetic", agenda_type=agenda_type, **kw
    )


# 1) 문자 전용 proposal_number 오탐
def test_letter_only_proposal_numbers_not_matched_by_numeric_mention() -> None:
    agendas = [
        _agenda("X-1", "1", AgendaType.SHAREHOLDER_PROPOSAL),
        _agenda("X-A", "A", AgendaType.SHAREHOLDER_PROPOSAL),
        _agenda("X-B", "B", AgendaType.SHAREHOLDER_PROPOSAL),
    ]
    ids, _ = match_affected_agendas("Proxy supplement: Proposal 1 is amended.", agendas)
    assert ids == ["X-1"]


def test_numeric_prefix_with_letter_still_matched() -> None:
    agendas = [
        _agenda("Y-1A", "1A", AgendaType.SHAREHOLDER_PROPOSAL),
        _agenda("Y-2", "2", AgendaType.SHAREHOLDER_PROPOSAL),
    ]
    ids, _ = match_affected_agendas("Proxy supplement: Proposal 1 is amended.", agendas)
    assert ids == ["Y-1A"]


# 2) non_audit_fee_ratio=None
MEETING = SampleSecProvider().fetch_meeting("acorp")


def test_auditor_none_ratio_does_not_raise() -> None:
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": None}
    )
    pre = RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK)
    assert pre.pre_tier == Tier.TIER_3
    assert "L3-AUD-01" in pre.triggered_rule_ids


def test_auditor_ratio_above_threshold_escalates() -> None:
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": 0.6}
    )
    assert RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK).pre_tier == Tier.TIER_2


# 3) 임계값은 rules.yaml에서 읽는다
def _engine_with(tmp_path: Path, mutate) -> RuleEngine:
    cfg = yaml.safe_load(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    mutate(cfg)
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return RuleEngine(rules_path=path)


def _rule(cfg: dict, rule_id: str) -> dict:
    return next(r for r in cfg["rules"] if r["rule_id"] == rule_id)


def test_default_thresholds_match_previous_hardcoded_values() -> None:
    t = RuleEngine().thresholds
    assert (t.say_on_pay_tier1_below_pct, t.say_on_pay_tier2_max_pct) == (70.0, 80.0)
    assert t.ceo_pay_yoy_pct == 20.0 and t.min_attendance_pct == 75.0
    assert (t.max_boards_active_ceo, t.max_boards_non_ceo) == (2, 4)
    assert t.max_non_audit_fee_ratio == 0.50


def test_missing_threshold_keys_fall_back_to_defaults(tmp_path: Path) -> None:
    def strip(cfg: dict) -> None:
        for r in cfg["rules"]:
            r.pop("thresholds", None)
        cfg["pre_tier_policy"].pop("prior_support_tier2_range")
        for item in cfg["unconditional_tier1"]:
            item.pop("threshold_pct", None)

    assert _engine_with(tmp_path, strip).thresholds == RuleThresholds()


def test_attendance_threshold_from_yaml(tmp_path: Path) -> None:
    eng = _engine_with(
        tmp_path, lambda c: _rule(c, "L3-DIR-01")["thresholds"].update(min_attendance_pct=80.0)
    )
    a = _agenda("D", "1", AgendaType.DIRECTOR_ELECTION, extracted_facts={"attendance_pct": 78.0})
    assert "L3-DIR-01" in eng.evaluate_pre_tier(MEETING, a, GATE_OK).triggered_rule_ids
    assert "L3-DIR-01" not in RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK).triggered_rule_ids


def test_say_on_pay_support_threshold_from_yaml(tmp_path: Path) -> None:
    def mutate(cfg: dict) -> None:
        next(i for i in cfg["unconditional_tier1"] if i["rule_id"] == "RISK-002")[
            "threshold_pct"
        ] = 60.0

    a = _agenda("P", "2", AgendaType.SAY_ON_PAY, prior_year_support_pct=65.0)
    pre = _engine_with(tmp_path, mutate).evaluate_pre_tier(MEETING, a, GATE_OK)
    assert "RISK-003" in pre.triggered_rule_ids and "RISK-002" not in pre.triggered_rule_ids


def test_auditor_threshold_from_yaml(tmp_path: Path) -> None:
    eng = _engine_with(
        tmp_path,
        lambda c: _rule(c, "L3-AUD-01")["thresholds"].update(max_non_audit_fee_ratio=0.30),
    )
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": 0.4}
    )
    assert eng.evaluate_pre_tier(MEETING, a, GATE_OK).pre_tier == Tier.TIER_2


# 4) B1: 비감사 보수 임계 초과 감사인은 AGAINST
def test_b1_auditor_over_threshold_is_against() -> None:
    raw = MEETING.model_dump(mode="json")
    aud = next(a for a in raw["agendas"] if a["agenda_type"] == "auditor_ratification")
    aud["extracted_facts"]["non_audit_fee_ratio"] = 0.6
    from kic_proxy_agent.schemas import MeetingBundle

    preds = {p.agenda_id: p for p in predict_b1([MeetingBundle.model_validate(raw)])}
    p = preds[aud["agenda_id"]]
    assert p.vote == VoteChoice.AGAINST and p.rule_ids == ["L3-AUD-01"]
    assert p.tier == Tier.TIER_2


# 5) 체크포인터 정리 경로
class _Conn:
    closed = False

    def close(self) -> None:
        self.closed = True


class _Saver:
    def __init__(self) -> None:
        self.conn = _Conn()


def test_close_checkpointer_closes_connection_and_tolerates_memory_saver() -> None:
    saver = _Saver()
    close_checkpointer(saver)
    assert saver.conn.closed
    close_checkpointer(object())  # conn 없는 MemorySaver 등은 무시


def test_open_checkpointer_context_without_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    from langgraph.checkpoint.memory import MemorySaver

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with open_checkpointer() as saver:
        assert isinstance(saver, MemorySaver)


def _install_fake_postgres(monkeypatch: pytest.MonkeyPatch, setup_error: Exception | None):
    """psycopg·연결 풀·PostgresSaver를 가짜 모듈로 바꿔 네트워크 없이 make_checkpointer 경로를 탄다.

    체크포인터는 연결 하나 대신 풀을 받는다 (#34). 돌려주는 `conn`이 그 풀이다.
    """
    import sys
    import types

    conn = _Conn()
    calls: list[dict] = []

    class _ConnectionPool:
        check_connection = staticmethod(lambda c: None)

        def __new__(cls, dsn: str, **kw) -> _Conn:
            calls.append(kw)
            return conn

    class _PostgresSaver:
        def __init__(self, c: _Conn, serde=None) -> None:
            self.conn = c
            self.serde = serde

        def setup(self) -> None:
            if setup_error is not None:
                raise setup_error

    psycopg = types.ModuleType("psycopg")
    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _ConnectionPool
    rows = types.ModuleType("psycopg.rows")
    rows.dict_row = object()
    pg = types.ModuleType("langgraph.checkpoint.postgres")
    pg.PostgresSaver = _PostgresSaver
    monkeypatch.setitem(sys.modules, "psycopg", psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)
    monkeypatch.setitem(sys.modules, "psycopg_pool", pool_mod)
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres", pg)
    conn.pool_calls = calls
    return conn


def test_make_checkpointer_closes_connection_when_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kic_proxy_agent.db import make_checkpointer

    conn = _install_fake_postgres(monkeypatch, RuntimeError("setup 실패"))
    with pytest.raises(RuntimeError, match="setup 실패"):
        make_checkpointer(dsn="postgresql://fake/none")
    assert conn.closed


def test_open_checkpointer_postgres_closes_after_block(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _install_fake_postgres(monkeypatch, None)
    with open_checkpointer(dsn="postgresql://fake/none") as saver:
        assert saver.conn is conn and not conn.closed
        assert saver.serde is not None  # 체크포인트 역직렬화 허용 목록을 넘긴다
    assert conn.closed


def test_checkpointer_pool_checks_connections_and_keeps_conn_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#34: 끊긴 연결은 빌려 줄 때 걸러 내고, PostgresSaver가 요구하는 연결 옵션을 유지한다."""
    import sys

    from kic_proxy_agent.db import make_checkpointer

    pool = _install_fake_postgres(monkeypatch, None)
    make_checkpointer(dsn="postgresql://fake/none")
    (kw,) = pool.pool_calls
    assert kw["check"] is not None and kw["min_size"] == 0 and kw["max_idle"] == 60
    conn_kw = kw["kwargs"]
    assert conn_kw["autocommit"] is True and conn_kw["prepare_threshold"] == 0
    assert conn_kw["row_factory"] is sys.modules["psycopg.rows"].dict_row
    assert conn_kw["connect_timeout"] == 10


# 2-1) 숫자가 아닌 비감사 보수 비율은 None과 같이 '미추출, 원문 확인' 경로
@pytest.mark.parametrize("bad", ["45%", "", "n/a", True])
def test_auditor_non_numeric_ratio_treated_as_unextracted(bad: object) -> None:
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": bad}
    )
    eng = RuleEngine()
    pre = eng.evaluate_pre_tier(MEETING, a, GATE_OK)
    assert pre.pre_tier == Tier.TIER_3
    assert "L3-AUD-01" in pre.triggered_rule_ids
    assert any("미추출" in r for r in pre.reasons)
    assert not eng.non_audit_fee_exceeded(a)


def test_auditor_numeric_string_ratio_still_compared() -> None:
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": "0.6"}
    )
    assert RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK).pre_tier == Tier.TIER_2


# 6) deliverable이 생기면 재조사·승인 버튼을 잠근다
def test_is_finished_depends_on_deliverable() -> None:
    from kic_proxy_agent.engine.approval import is_finished

    assert not is_finished({})
    assert not is_finished({"deliverable": None})
    assert is_finished({"deliverable": object()})


def test_streamlit_buttons_disabled_after_deliverable(tmp_path: Path) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    from langgraph.types import Command

    from kic_proxy_agent.engine.approval import is_finished
    from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.schemas import HumanAction, HumanDecision
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    )
    cfg = {"configurable": {"thread_id": "test-ui-finished"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    decisions = [
        HumanDecision(
            agenda_id=aid,
            reviewer="담당자",
            action=HumanAction.OVERRIDE,
            final_vote=VoteChoice.FOR,
            rationale="원문 확인 후 승인",
        ).model_dump()
        for aid in state["agenda_results"]
    ]
    state = graph.invoke(Command(resume=decisions), config=cfg)
    assert is_finished(state)

    root = Path(__file__).resolve().parents[1]
    at = testing.AppTest.from_file(str(root / "app" / "streamlit_app.py"), default_timeout=30)
    for k, v in {"graph": graph, "thread_cfg": cfg, "session_seq": 1, "state": state}.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception
    # 위젯 키 = 안건@주총:thread (#34)
    aid = f"AG-01@{state['meeting'].meeting_id}:test-ui-finished"
    # 저장한 값 그대로면 잠그고, 바꾸면 고칠 수 있다 (#260). 다시 조사는 끝난 주총에서 막는다
    assert at.text_area(f"rat_{aid}").value == "원문 확인 후 승인"
    assert at.button(f"approve_{aid}").disabled
    at.text_area(f"rat_{aid}").input("사유를 고침: 추가 확인").run()
    assert not at.button(f"approve_{aid}").disabled
    assert at.button(f"reinv_{aid}").disabled
