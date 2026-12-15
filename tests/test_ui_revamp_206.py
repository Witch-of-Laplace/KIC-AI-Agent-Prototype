"""승인 화면 개편 (#206): 안건 번호 순서, Tier 배지, 상단 요약·필터."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import ui_text


def test_proposal_key_orders_numbers_naturally():
    pns = ["10", "2", "1B", "3", "1A", "9", "1M", "Other"]
    assert sorted(pns, key=ui_text.proposal_key) == ["1A", "1B", "1M", "2", "3", "9", "10", "Other"]


def test_anchor_id_is_html_safe():
    assert ui_text.anchor_id("AG-01") == "agenda-ag-01"
    assert ui_text.anchor_id("meeting:X/AG 3") == "agenda-meeting-x-ag-3"


def _app(monkeypatch, tmp_path):
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.setenv("KIC_DEMO_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60)
    at.run()
    return at


@pytest.mark.parametrize("sample", ["acorp", "bcorp"])
def test_cards_follow_proposal_order_with_tier_badge(monkeypatch, tmp_path, sample):
    at = _app(monkeypatch, tmp_path)
    at.sidebar.selectbox[0].select(sample).run()
    at.sidebar.button[0].click().run()
    assert not at.exception
    labels = [e.label for e in at.expander]
    results = at.session_state["state"]["agenda_results"].values()
    expected = [r.agenda.proposal_number for r in ui_text.order_results(results)]
    assert expected[0] == "1A" and len(labels) == len(expected)
    for label, pn in zip(labels, expected, strict=True):
        assert f"안건 {pn}." in label and "Tier " in label and "미저장" in label
    assert [m.value for m in at.metric][-1] == f"0/{len(expected)} 저장"


def test_view_filter_keeps_typed_rationale(monkeypatch, tmp_path):
    at = _app(monkeypatch, tmp_path)
    at.sidebar.button[0].click().run()
    t1 = [e for e in at.expander if "Tier 1" in e.label]
    box = next(t for t in at.text_area if t.key.startswith("rat_AG-04@"))  # Tier 3 감사인
    box.input("감사인 비감사 보수 확인").run()
    next(s for s in at.selectbox if s.key.startswith("vote_AG-04@")).select("against").run()
    next(s for s in at.selectbox if s.key.startswith("tier_AG-04@")).select(1).run()
    view = next(r for r in at.radio if r.key.startswith("view@"))
    view.set_value("1").run()
    assert len(at.expander) == len(t1)
    assert not [t for t in at.text_area if t.key.startswith("rat_AG-04@")]
    next(r for r in at.radio if r.key.startswith("view@")).set_value("all").run()
    box = next(t for t in at.text_area if t.key.startswith("rat_AG-04@"))
    assert box.value == "감사인 비감사 보수 확인"
    # 숨겼다 돌아와도 바꾼 결정·Tier가 Agent 초안 값으로 돌아가지 않는다 (사유와 결정이 어긋나지 않게)
    assert next(s for s in at.selectbox if s.key.startswith("vote_AG-04@")).value == "against"
    assert next(s for s in at.selectbox if s.key.startswith("tier_AG-04@")).value == 1


def test_saved_real_result_follows_proposal_order(monkeypatch):
    """저장된 결과 보기(real_*)도 1A → 1B → … → 2 → … → 10 순서다."""
    demo_cache = pytest.importorskip("demo_cache")
    at = _app(monkeypatch, demo_cache.BUNDLED_CACHE_DIR)
    at.sidebar.radio[0].set_value("cache").run()
    path = demo_cache.BUNDLED_CACHE_DIR / "real_TSLA.json.gz"
    at.sidebar.selectbox[0].select(path).run()
    assert not at.exception
    state, _ = demo_cache.load_cache(path)
    expected = [
        r.agenda.proposal_number for r in ui_text.order_results(state["agenda_results"].values())
    ]
    shown = [e.label.split("안건 ", 1)[1].split(".", 1)[0] for e in at.expander]
    assert shown == expected and shown[0] == "1A"


def _agenda(agenda_type, **facts):
    from kic_proxy_agent.schemas import AgendaItem

    return AgendaItem(
        agenda_id="AG-1",
        proposal_number="1",
        title="t",
        agenda_type=agenda_type,
        extracted_facts=facts,
    )


def test_key_metrics_use_rule_thresholds_and_only_present_values():
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.schemas import AgendaType

    th = RuleEngine().thresholds
    m = ui_text.key_metrics(_agenda(AgendaType.DIRECTOR_ELECTION, outside_boards=5), th)
    assert [(x["value"], x["outside"]) for x in m] == [("5곳", True)]
    assert f"{th.max_boards_non_ceo}곳" in m[0]["baseline"]
    m = ui_text.key_metrics(
        _agenda(AgendaType.DIRECTOR_ELECTION, outside_boards=3, is_active_ceo=True), th
    )
    assert m[0]["outside"] is True and "현직 CEO" in m[0]["baseline"]
    # 숫자가 아닌 값('45%')·bool·없는 키는 수치로 만들지 않는다
    auditor = _agenda(AgendaType.AUDITOR_RATIFICATION, non_audit_fee_ratio="45%")
    assert ui_text.key_metrics(auditor, th) == []
    assert ui_text.key_metrics(_agenda(AgendaType.SAY_ON_PAY, company_tsr_pct=3.0), th) == []
    m = ui_text.key_metrics(
        _agenda(AgendaType.SAY_ON_PAY, company_tsr_pct=8.4, peer_median_tsr_pct=14.2), th
    )
    assert m[0]["value"] == "8.4% vs 14.2%" and m[0]["outside"] is True


def test_prior_support_watch_band_is_outside():
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.schemas import AgendaType

    th = RuleEngine().thresholds
    for pct, outside in (
        (69.9, True),
        (75.0, True),
        (th.say_on_pay_tier2_max_pct, True),
        (85.0, False),
    ):
        agenda = _agenda(AgendaType.SAY_ON_PAY).model_copy(update={"prior_year_support_pct": pct})
        (m,) = ui_text.key_metrics(agenda, th)
        assert m["outside"] is outside, pct


def _injected_app(tmp_path, mutate):
    testing = pytest.importorskip("streamlit.testing.v1")
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
    from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    )
    cfg = {"configurable": {"thread_id": "test-206"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    state["agenda_results"] = mutate(dict(state["agenda_results"]))
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60)
    for k, v in {"graph": graph, "thread_cfg": cfg, "session_seq": 1, "state": state}.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception
    return at, state


def test_card_shows_numbers_and_hides_uncited_claims(tmp_path):
    from kic_proxy_agent.schemas import Claim

    def mutate(results):
        res = results["AG-03"]
        claims = [
            *res.selected_draft.claims,
            Claim(statement="인용 없는 가짜 주장", evidence_ids=[]),
        ]
        draft = res.selected_draft.model_copy(update={"claims": claims})
        results["AG-03"] = res.model_copy(update={"selected_draft": draft})
        return results

    at, _ = _injected_app(tmp_path, mutate)
    text = " ".join(m.value for m in at.markdown)
    assert "다른 상장사 이사 겸직 **5곳** · 기준 4곳 이하 :red[기준 밖]" in text
    assert "8.4% vs 14.2%" in text and "비감사 보수 비율 **10.9%**" in text
    assert "인용 없는 가짜 주장" not in text
    assert [w.value for w in at.warning if "원문 인용이 없는 주장 1건" in w.value]


def test_card_head_flags_only_real_agency_difference_and_deferral(tmp_path):
    def mutate(results):
        results["AG-04"] = results["AG-04"].model_copy(update={"judgment_deferred": True})
        return results

    at, state = _injected_app(tmp_path, mutate)
    results = state["agenda_results"].values()
    differs = [i for i in at.info if "대행사(가상) 권고와 다릅니다" in i.value]
    assert len(differs) == sum(1 for r in results if r.differs_from_agency) >= 1
    assert any(r.agency_rec_diff and not r.differs_from_agency for r in results)
    deferred = [w for w in at.warning if "판단을 보류했습니다" in w.value]
    assert len(deferred) == sum(1 for r in results if r.judgment_deferred) >= 1
    heads = [c.value for c in at.caption if c.value.startswith("Agent 초안")]
    assert len(heads) == len(state["agenda_results"])


def test_plain_text_replaces_internal_codes():
    from kic_proxy_agent.schemas import AgendaType

    def item(aid, pn, title, kind):
        return _agenda(kind).model_copy(
            update={"agenda_id": aid, "proposal_number": pn, "title": title}
        )

    agendas = {
        "AG-01": item(
            "AG-01", "1A", "이사 선임 — Jane Doe (보수위원회 위원장)", AgendaType.DIRECTOR_ELECTION
        ),
        "AG-03": item("AG-03", "2", "임원 보수 승인 (Say-on-Pay)", AgendaType.SAY_ON_PAY),
        "AG-010": item("AG-010", "10", "기타", AgendaType.OTHER),
    }
    text = "보수 안건(AG-03)과 보수위원장(AG-01) 연계(Block 9 재검증 및 최소 Tier 2) -> AG-010"
    assert ui_text.plain_text(text, agendas) == (
        "보수 안건(안건 2)과 보수위원장(안건 1A) 연계(근거 재검증 및 최소 Tier 2) → 안건 10"
    )
    assert (
        ui_text.plain_text("Block 11 Synthesis 주총 단위 일관성 점검 연동 상향", agendas)
        == "주총 전체 일관성 점검(안건 연계)에 따라 상향"
    )
    assert ui_text.link_sentence(["AG-03", "AG-01"], agendas) == (
        "안건 2(임원 보수 승인)에 연계된 안건 1A(이사 선임 — Jane Doe) 검토 필요"
    )
    assert ui_text.link_sentence(["AG-01", "AG-03"], agendas).startswith(
        "안건 1A(이사 선임 — Jane Doe)에 연계된"
    )


@pytest.mark.parametrize("sample", ["acorp", "bcorp"])
def test_screen_text_has_no_internal_codes(monkeypatch, tmp_path, sample):
    import re

    at = _app(monkeypatch, tmp_path)
    at.sidebar.selectbox[0].select(sample).run()
    at.sidebar.button[0].click().run()
    assert not at.exception
    shown = [e.label for e in at.expander]
    for kind in (at.markdown, at.caption, at.warning, at.info):
        shown += [el.value for el in kind]
    text = "\n".join(shown)
    assert "안건 연계 점검" in text and "연계된 안건 1A" in text
    # 규칙 ID는 rules.yaml 이름과 함께, Tier 사유는 담당자 문구로
    assert re.search(r"적용한 기준: .*성과-보수 연계성 및 주주권리 부합 여부 \(L1-COMP-01\)", text)
    assert "Tier 1인 이유:" in text
    assert not re.search(
        r"\b[AB]G-\d+|Block\s*\d+|Synthesis|Auditor (확신도|미해결)|관여플래그", text
    )
