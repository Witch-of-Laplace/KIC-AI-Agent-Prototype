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


# --- 배포 번들 (data/demo_cache/*.json.gz) ------------------------------------------


def test_bundle_is_deterministic_gzip_and_loads(tmp_path, acorp_state):
    src = tmp_path / "src"
    demo_cache.save_cache(
        src / "acorp.json", acorp_state, source="mock-sample", meeting_ref="acorp"
    )
    out = tmp_path / "bundle"
    assert demo_cache.main(["--bundle-from", str(src), "--out-dir", str(out)]) == 0
    gz = out / "acorp.json.gz"
    first = gz.read_bytes()
    assert demo_cache.list_caches(out) == [gz] and demo_cache.cache_label(gz) == "acorp"
    state, meta = demo_cache.load_cache(gz)
    assert (
        meta["meeting_ref"] == "acorp" and state["agenda_results"] == acorp_state["agenda_results"]
    )
    demo_cache.bundle_caches(src, out)  # 다시 묶어도 바이트가 같다 (git diff 없음)
    assert gz.read_bytes() == first


def test_bundle_rejects_empty_or_broken_source(tmp_path):
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.bundle_caches(tmp_path / "none", tmp_path / "out")
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.bundle_caches(tmp_path, tmp_path / "out")
    (tmp_path / "bad.json.gz").write_bytes(b"not gzip")
    with pytest.raises(demo_cache.DemoCacheError):
        demo_cache.load_cache(tmp_path / "bad.json.gz")


def test_list_caches_falls_back_to_bundle(tmp_path, monkeypatch):
    """환경 변수 없음 + 기본 폴더 비어 있음 → 커밋된 번들. 환경 변수가 있으면 그 폴더만 본다."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "x.json.gz").write_bytes(b"")
    monkeypatch.delenv(demo_cache.CACHE_DIR_ENV, raising=False)
    monkeypatch.setattr(demo_cache, "DEFAULT_CACHE_DIR", tmp_path / "empty")
    monkeypatch.setattr(demo_cache, "BUNDLED_CACHE_DIR", bundle)
    assert demo_cache.list_caches() == [bundle / "x.json.gz"]
    local = tmp_path / "empty"
    local.mkdir()
    (local / "y.json").write_text("{}", encoding="utf-8")
    assert demo_cache.list_caches() == [local / "y.json"]
    monkeypatch.setenv(demo_cache.CACHE_DIR_ENV, str(tmp_path / "other"))
    assert demo_cache.list_caches() == []


def test_committed_bundle_has_15_real_and_mock_samples():
    paths = demo_cache.list_caches(demo_cache.BUNDLED_CACHE_DIR)
    labels = [demo_cache.cache_label(p) for p in paths]
    assert {"acorp", "bcorp"} <= set(labels)
    assert len([x for x in labels if x.startswith("real_")]) == 15
    assert sum(p.stat().st_size for p in paths) < 5_000_000  # 저장소에 큰 파일을 올리지 않는다
    for path in paths:
        state, meta = demo_cache.load_cache(path)
        assert state["agenda_results"] and "deliverable" not in state, path.name
        assert meta["source"], path.name


def _app(monkeypatch, cache_dir):
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.setenv(demo_cache.CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=120)
    at.run()
    return at


def test_streamlit_renders_real_bundle_without_fake_weight(monkeypatch):
    at = _app(monkeypatch, demo_cache.BUNDLED_CACHE_DIR)
    at.sidebar.radio[0].set_value("cache").run()
    at.sidebar.selectbox[0].select(demo_cache.BUNDLED_CACHE_DIR / "real_TSLA.json.gz").run()
    assert not at.exception
    assert "Tesla" in at.subheader[0].value and "미확인" in at.subheader[0].value
    assert at.expander and all(b.disabled for b in at.button if b.label == "이 안건 승인 저장")
    # SCT 표의 $가 LaTeX 수식으로 렌더링되지 않게 이스케이프한다
    snippets = [c.value for c in at.caption if "Salary" in c.value]
    assert snippets and all("\\$" in s for s in snippets if "$" in s)


def test_streamlit_widget_defaults_do_not_leak_between_meetings(monkeypatch):
    """회사마다 겹치는 안건 ID(AG-04 등)의 최종 Tier 기본값이 앞서 본 주총 값으로 덮이지 않는다."""
    at = _app(monkeypatch, demo_cache.BUNDLED_CACHE_DIR)
    at.sidebar.radio[0].set_value("cache").run()
    for name in ("acorp.json.gz", "real_TSLA.json.gz"):
        at.sidebar.selectbox[0].select(demo_cache.BUNDLED_CACHE_DIR / name).run()
        state, _ = demo_cache.load_cache(demo_cache.BUNDLED_CACHE_DIR / name)
        tiers = [s for s in at.selectbox if s.label.startswith("최종 Tier")]
        assert len(tiers) == len(state["agenda_results"])
        for widget in tiers:
            aid = widget.key[len("tier_") :].split("@")[0]
            assert widget.value == int(state["agenda_results"][aid].final_tier), (name, aid)


def test_streamlit_live_marks_saved_approval(tmp_path, monkeypatch):
    """승인 저장한 안건은 배지·진행 수로 보인다 (전에는 화면이 그대로라 같은 안건을 또 저장했다)."""
    at = _app(monkeypatch, tmp_path)
    at.sidebar.selectbox[0].select("acorp").run()
    at.sidebar.button[0].click().run()
    rationale = next(t for t in at.text_area if t.key.startswith("rat_"))
    wid = rationale.key[len("rat_") :]
    rationale.input("데모 검증: 원문 위치 확인 후 초안 동의").run()
    next(b for b in at.button if b.key == f"approve_{wid}").click().run()
    assert not at.exception
    assert len([e for e in at.expander if "저장 완료" in e.label]) == 1
    assert [m.value for m in at.metric][-1] == f"1/{len(at.expander)} 저장"


def test_streamlit_live_reinvestigates_only_that_agenda(tmp_path, monkeypatch):
    """녹화 시나리오 4: 추가 조사 지시는 해당 안건만 Block 6 재계획하고 화면은 승인 대기로 돌아온다."""
    at = _app(monkeypatch, tmp_path)
    at.sidebar.button[0].click().run()
    before = dict(at.session_state["state"]["agenda_results"])
    box = next(t for t in at.text_input if t.key.startswith("instr_AG-03@"))
    box.input("작년 반대 사유가 해소되었는지 확인").run()
    next(b for b in at.button if b.key == "reinv_" + box.key[len("instr_") :]).click().run()
    assert not at.exception
    state = at.session_state["state"]
    assert state["human_instructions"] == {"AG-03": "작년 반대 사유가 해소되었는지 확인"}
    after = state["agenda_results"]
    assert after["AG-01"] == before["AG-01"] and after["AG-03"] != before["AG-03"]
    assert len(at.expander) == len(before)
