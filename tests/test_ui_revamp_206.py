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
