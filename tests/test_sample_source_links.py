"""가상 샘플(A사·B사)은 SEC에 없는 주소라 원문 링크를 걸지 않는다 (열면 404 XML이 뜬다)."""

from kic_proxy_agent.engine import approval as ap
from tests.test_approval_outputs import approved_acorp  # noqa: F401  (fixture 재사용)


def test_fictional_sample_has_no_sec_links(approved_acorp: dict) -> None:  # noqa: F811
    state = approved_acorp
    meeting = state["meeting"]
    assert ap.is_fictional_sample(meeting)
    for res in state["agenda_results"].values():
        assert all(loc["url"] is None for loc in ap.evidence_locations(meeting, res))
    md = ap.render_meeting_summary_md(meeting, state["agenda_results"], state["human_decisions"])
    assert meeting.filing_url not in md
    assert "가상 샘플 (SEC 원문 없음)" in md


def test_real_filing_keeps_sec_links(approved_acorp: dict) -> None:  # noqa: F811
    state = approved_acorp
    real = state["meeting"].model_copy(update={"filing_hash": "sha256:0123abcd"})
    assert not ap.is_fictional_sample(real)
    res = next(iter(state["agenda_results"].values()))
    assert all(loc["url"] for loc in ap.evidence_locations(real, res))
    md = ap.render_meeting_summary_md(real, state["agenda_results"], state["human_decisions"])
    assert f"[원문]({real.filing_url})" in md
