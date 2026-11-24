"""데모 결과 캐시 (#34): Mock 샘플 실행 상태의 저장·복원 왕복 검증 (네트워크 없음)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import demo_cache

from kic_proxy_agent.schemas import AgendaAnalysisResult, MeetingBundle


@pytest.fixture(scope="module")
def acorp_state():
    return demo_cache.run_mock_sample("acorp")


def test_roundtrip_restores_models(tmp_path, acorp_state):
    path = demo_cache.save_cache(
        tmp_path / "acorp.json", acorp_state, source="mock-sample", meeting_ref="acorp"
    )
    state, meta = demo_cache.load_cache(path)

    assert meta["source"] == "mock-sample" and meta["meeting_ref"] == "acorp"
    assert isinstance(state["meeting"], MeetingBundle)
    assert state["meeting"] == acorp_state["meeting"]
    assert set(state["agenda_results"]) == set(acorp_state["agenda_results"])
    for aid, res in state["agenda_results"].items():
        assert isinstance(res, AgendaAnalysisResult)
        assert res == acorp_state["agenda_results"][aid]
    # 승인 대기 상태만 저장: 사람 결정·산출물을 지어내지 않는다
    assert "deliverable" not in state
    assert "__interrupt__" not in json.loads(path.read_text(encoding="utf-8"))["state"]


def test_citations_survive_roundtrip(tmp_path, acorp_state):
    path = demo_cache.save_cache(
        tmp_path / "a.json", acorp_state, source="mock-sample", meeting_ref="acorp"
    )
    state, _ = demo_cache.load_cache(path)
    doc_ids = {d.doc_id for d in state["meeting"].documents}
    for res in state["agenda_results"].values():
        for claim in res.selected_draft.claims:
            assert claim.evidence_ids, "인용 없는 주장은 캐시에도 없어야 한다"
        assert {e.doc_id for e in res.evidences} <= doc_ids


def test_rejects_wrong_version(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"cache_version": 999, "state": {}}), encoding="utf-8")
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.load_cache(bad)


def test_rejects_missing_meeting_and_broken_json(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"cache_version": 1, "state": {}}), encoding="utf-8")
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.load_cache(empty)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.load_cache(broken)


def test_rejects_state_without_agenda_results(tmp_path, acorp_state):
    """Block 1~4에서 멈춘(또는 손상된) 캐시는 화면 KeyError 대신 DemoCacheError로 거부."""
    path = demo_cache.save_cache(
        tmp_path / "partial.json", acorp_state, source="mock-sample", meeting_ref="acorp"
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["state"]["agenda_results"]
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(demo_cache.DemoCacheError, match="agenda_results"):
        demo_cache.load_cache(path)


def test_run_mock_sample_rejects_unknown_ref():
    with pytest.raises(ValueError):
        demo_cache.run_mock_sample("ZZZZ")


def test_cli_writes_caches_and_lists(tmp_path, capsys):
    assert demo_cache.main(["bcorp", "--out-dir", str(tmp_path)]) == 0
    assert demo_cache.list_caches(tmp_path) == [tmp_path / "bcorp.json"]
    state, meta = demo_cache.load_cache(tmp_path / "bcorp.json")
    assert meta["meeting_ref"] == "bcorp" and state["agenda_results"]
    assert demo_cache.list_caches(tmp_path / "missing") == []


def test_cli_without_samples_saves_all(tmp_path):
    assert demo_cache.main(["--out-dir", str(tmp_path)]) == 0
    assert [p.name for p in demo_cache.list_caches(tmp_path)] == ["acorp.json", "bcorp.json"]


def test_cache_dir_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_cache.CACHE_DIR_ENV, str(tmp_path))
    assert demo_cache.cache_dir() == tmp_path
    monkeypatch.delenv(demo_cache.CACHE_DIR_ENV)
    assert demo_cache.cache_dir() == demo_cache.DEFAULT_CACHE_DIR


def test_rejects_state_that_breaks_schema(tmp_path):
    bad = tmp_path / "schema.json"
    bad.write_text(
        json.dumps({"cache_version": 1, "state": {"meeting": {"meeting_id": 1}}}),
        encoding="utf-8",
    )
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.load_cache(bad)


def test_streamlit_cache_mode_renders_readonly(tmp_path, monkeypatch, acorp_state):
    """화면 스모크: 캐시 모드는 그래프 없이 안건 카드를 그리고 승인·재조사 버튼을 막는다."""
    testing = pytest.importorskip("streamlit.testing.v1")
    demo_cache.save_cache(
        tmp_path / "acorp.json", acorp_state, source="mock-sample", meeting_ref="acorp"
    )
    monkeypatch.setenv(demo_cache.CACHE_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)  # 첫 화면(실행 모드)이 DB에 붙지 않게
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60)
    at.run()
    at.sidebar.radio[0].set_value("cache").run()
    assert not at.exception
    assert len(at.expander) == len(acorp_state["agenda_results"])
    locked = [b for b in at.button if b.label in ("이 안건 승인 저장", "해당 안건만 재조사")]
    assert locked and all(b.disabled for b in locked)
