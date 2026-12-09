"""#150: "will be held on" 꼴이 아닌 주총일(안내 칸·시각 옆 날짜)을 보조로 읽는다. 마감·기준일 날짜는 제외."""

from __future__ import annotations

from kic_proxy_agent.ingest.def14a_parser import meeting_date_mentions
from kic_proxy_agent.tools.sec_ingest import _pick_fallback_date


def test_reads_date_next_to_meeting_time() -> None:
    text = (
        "The Annual Meeting will take place virtually at 1:00 p.m. Pacific time on "
        "Thursday, May 28, 2026. DATE AND TIME May 28, 2026 9:00 a.m. Eastern Time"
    )
    assert meeting_date_mentions(text) == {"2026-05-28": 2}


def test_upper_case_month_and_extra_spaces() -> None:
    text = "MEETING DATE |   APRIL 30,  2026 | MEETING TIME 12:00 p.m. ET"
    assert meeting_date_mentions(text) == {"2026-04-30": 1}


def test_skips_record_date_and_deadlines() -> None:
    text = (
        "Annual meeting record date: March 2, 2026 at 5:00 p.m. "
        "A stockholder proposal must be received at or before the close of business "
        "(5:00 p.m. local time) on December 4, 2025 for the next annual meeting. "
        "To be valid, a proxy must be received by no later than 5:00 PM (Irish Standard Time) "
        "on June 25, 2026 for the meeting. Vote until 11:59 p.m. ET on June 9, 2026 before the meeting."
    )
    assert meeting_date_mentions(text) == {}


def test_date_without_time_or_meeting_context_is_ignored() -> None:
    assert meeting_date_mentions("Fiscal year ended June 30, 2026 at 5:00 p.m.") == {}
    assert meeting_date_mentions("The meeting is on May 5, 2026.") == {}


def test_pick_fallback_uses_filing_window_and_refuses_ties() -> None:
    mentions = {"2026-05-20": 3, "2027-05-19": 5, "2026-03-01": 9}
    assert _pick_fallback_date(mentions, filing="2026-04-01", anchor=None) == "2026-05-20"
    assert _pick_fallback_date({"2026-05-20": 2, "2026-05-21": 2}, "2026-04-01", None) is None
    assert _pick_fallback_date({}, "2026-04-01", None) is None


def test_pick_fallback_without_filing_uses_sample_date_window() -> None:
    mentions = {"2026-05-20": 1, "2026-09-01": 4}
    assert _pick_fallback_date(mentions, filing=None, anchor="2026-05-22") == "2026-05-20"
    assert _pick_fallback_date(mentions, filing=None, anchor=None) is None


def test_later_top_candidate_is_not_trusted() -> None:
    """리뷰: 가장 많이 나온 날짜가 더 이른 후보보다 늦으면 기준일이 늦게 잡혀 그사이 결과가 섞인다 → 비움."""
    later_wins = {"2026-05-20": 1, "2026-06-10": 3}
    assert _pick_fallback_date(later_wins, "2026-04-01", None) is None
    earliest_wins = {"2026-05-20": 3, "2026-06-10": 1}
    assert _pick_fallback_date(earliest_wins, "2026-04-01", None) == "2026-05-20"


def test_as_of_fallback_without_filing_uses_sample_meeting_date() -> None:
    """리뷰: 접수일을 모르는 캐시 경로(run_real_15)에서도 기준일이 비지 않는다."""
    from kic_proxy_agent.tools.sec_ingest import _as_of_fallback

    assert _as_of_fallback(None, "2026-05-14") == "2026-05-14"
    assert _as_of_fallback(None, None) is None
