"""보수 레드 플래그 6종 탐지기 + 규칙집 출처 점검 테스트 (#11).

모든 원문은 테스트용 합성(synthetic) 문장이며 실제 기업 공시가 아니다.
"""

from __future__ import annotations

import pytest
import yaml

from kic_proxy_agent.engine.red_flags import FACT_KEYS, detect_red_flags, detected_flag_ids
from kic_proxy_agent.engine.tier_engine import DEFAULT_RULES_PATH, RuleEngine

# (flag_id, 합성 양성 문장, 합성 근접 음성 문장)
CASES = [
    (
        "RF-COMP-01",
        "The CEO agreement provides single-trigger vesting of all equity upon a change in control.",
        "All equity awards vest only on a double-trigger basis following a change in control.",
    ),
    (
        "RF-COMP-02",
        "The CFO is entitled to an excise tax gross-up under Section 280G.",
        "We do not provide any excise tax gross-up payments to executives.",
    ),
    (
        "RF-COMP-03",
        "The Committee granted the CEO a special one-time retention award of $5 million.",
        "Annual bonuses were paid strictly according to the pre-set formula.",
    ),
    (
        "RF-COMP-04",
        "In 2025 the Board repriced 2.1 million underwater stock options.",
        "Our equity plan prohibits repricing of options without shareholder approval.",
    ),
    (
        "RF-COMP-05",
        "During the year the Committee removed three lower-paying companies from the peer group.",
        "Our peer group was unchanged from the prior year and pay is set near the median.",
    ),
    (
        "RF-COMP-06",
        "Annual incentive payouts are based on non-GAAP adjusted EBITDA excluding restructuring.",
        "We present non-GAAP financial measures in Appendix A for investor reference.",
    ),
]


@pytest.mark.parametrize(("flag_id", "positive", "_negative"), CASES)
def test_flag_positive_with_offset_and_source(flag_id: str, positive: str, _negative: str) -> None:
    """합성 양성 문장: 플래그 탐지 + 원문 오프셋·출처 ID 기록."""
    prefix = "Compensation Discussion and Analysis. "
    text = prefix + positive
    hits = [
        h for h in detect_red_flags(text, doc_id="SYN-DOC", section="CD&A") if h.flag_id == flag_id
    ]
    assert len(hits) == 1
    hit = hits[0]
    assert hit.offset is not None and len(prefix) <= hit.offset < len(text)
    assert hit.evidence == positive
    assert hit.source_id and hit.ref_source_ids
    assert (hit.doc_id, hit.section) == ("SYN-DOC", "CD&A")


@pytest.mark.parametrize(("flag_id", "_positive", "negative"), CASES)
def test_flag_near_miss_not_detected(flag_id: str, _positive: str, negative: str) -> None:
    """합성 근접 음성 문장(부정 문맥·유사 용어): 해당 플래그 미탐지."""
    assert flag_id not in detected_flag_ids(detect_red_flags(negative))


@pytest.mark.parametrize("flag_id", [c[0] for c in CASES])
def test_flag_from_structured_facts(flag_id: str) -> None:
    """합성 facts만으로도 탐지되고, 거짓 값은 무시한다."""
    key = FACT_KEYS[flag_id]
    hits = detect_red_flags("", {key: True})
    assert [h.flag_id for h in hits] == [flag_id] and hits[0].offset is None
    assert detect_red_flags("", {key: False}) == []


def test_multiple_flags_sorted_by_offset() -> None:
    """합성 2문장: 원문 순서대로 정렬된다."""
    text = "The Board repriced options. The CEO also keeps a 280G gross-up."
    hits = detect_red_flags(text)
    assert [h.flag_id for h in hits] == ["RF-COMP-04", "RF-COMP-02"]
    assert hits[0].offset < hits[1].offset


def _all_rule_entries(config: dict) -> list[tuple[str, str | None, str | None]]:
    entries = [
        (r["rule_id"], r.get("source_id"), r.get("version"))
        for r in config["unconditional_tier1"] + config["rules"]
    ]
    entries += [
        (r["flag_id"], r.get("source_id"), r.get("version"))
        for r in config["compensation_red_flags"]
    ]
    pre = config["pre_tier_policy"]
    rng = pre["prior_support_tier2_range"]
    entries.append((rng["rule_id"], rng.get("source_id"), rng.get("version")))
    entries.append(
        (pre["exposure_rule_id"], pre.get("exposure_source_id"), pre.get("exposure_version"))
    )
    return entries


def test_every_rule_has_source_id_and_version() -> None:
    """규칙집의 모든 규칙·플래그에 source_id·version이 있고, 출처 목록에 등록되어 있다."""
    config = yaml.safe_load(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    sources = config["sources"]
    entries = _all_rule_entries(config)
    assert len(entries) == len(RuleEngine().get_valid_rule_ids())
    for rule_id, source_id, version in entries:
        assert source_id and version, rule_id
        assert source_id in sources, f"{rule_id}: {source_id} not in sources"
    for rf in config["compensation_red_flags"]:
        for ref in rf["ref_source_ids"]:
            assert sources[ref]["source_verified"] is True, ref
    for sid, src in sources.items():
        assert src["version"] and "source_verified" in src, sid
        if src["source_verified"]:
            assert str(src["url"]).startswith("https://"), sid
