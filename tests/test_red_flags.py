"""보수 레드 플래그 6종 탐지기 + 규칙집 출처 점검 테스트 (#11).

모든 원문은 테스트용 합성(synthetic) 문장이며 실제 기업 공시가 아니다.
"""

from __future__ import annotations

import pytest
import yaml

from kic_proxy_agent.engine.red_flags import FACT_KEYS, detect_red_flags, detected_flag_ids
from kic_proxy_agent.engine.tier_engine import DEFAULT_RULES_PATH, RuleEngine

# (flag_id, 양성, 근접 음성(앞쪽 부정·유사 용어), 음성(뒤쪽 부정)) — 모두 합성 문장
CASES = [
    (
        "RF-COMP-01",
        "The CEO agreement provides single-trigger vesting of all equity upon a change in control.",
        "All equity awards vest only on a double-trigger basis following a change in control.",
        "Single-trigger vesting was eliminated in 2024.",
    ),
    (
        "RF-COMP-02",
        "The CFO is entitled to an excise tax gross-up under Section 280G.",
        "We do not provide any excise tax gross-up payments to executives.",
        "Excise tax gross-ups are not provided.",
    ),
    (
        "RF-COMP-03",
        "The Committee granted the CEO a special one-time retention award of $5 million.",
        "Annual bonuses were paid strictly according to the pre-set formula.",
        "Special one-time awards were not granted in 2025.",
    ),
    (
        "RF-COMP-04",
        "In 2025 the Board repriced 2.1 million underwater stock options.",
        "Our equity plan prohibits repricing of options without shareholder approval.",
        "Repricing of options is prohibited under the plan.",
    ),
    (
        "RF-COMP-05",
        "During the year the Committee removed three lower-paying companies from the peer group.",
        "Our peer group was unchanged from the prior year and pay is set near the median.",
        "The peer group was not changed this year.",
    ),
    (
        "RF-COMP-06",
        "Annual incentive payouts are based on non-GAAP adjusted EBITDA excluding restructuring.",
        "We present non-GAAP financial measures in Appendix A for investor reference.",
        "Non-GAAP measures are not used for incentive payouts.",
    ),
]
NEGATIVES = [(c[0], neg) for c in CASES for neg in c[2:]]


@pytest.mark.parametrize(("flag_id", "positive"), [c[:2] for c in CASES])
def test_flag_positive_with_offset_and_source(flag_id: str, positive: str) -> None:
    """합성 양성 문장: 플래그 탐지 + 원문 오프셋·출처 ID 기록."""
    prefix = "Compensation Discussion and Analysis. "
    text = prefix + positive
    hits = [h for h in detect_red_flags(text, doc_id="SYN", section="CD&A") if h.flag_id == flag_id]
    assert len(hits) == 1
    hit = hits[0]
    assert hit.offset is not None and len(prefix) <= hit.offset < len(text)
    assert hit.evidence == positive
    assert hit.source_id and hit.ref_source_ids
    assert (hit.doc_id, hit.section) == ("SYN", "CD&A")


@pytest.mark.parametrize(("flag_id", "negative"), NEGATIVES)
def test_flag_negative_not_detected(flag_id: str, negative: str) -> None:
    """합성 음성 문장(앞·뒤쪽 부정, 유사 용어): 해당 플래그 미탐지."""
    assert flag_id not in detected_flag_ids(detect_red_flags(negative))


def test_negation_does_not_cross_clause_boundary() -> None:
    """합성 문장: 앞 절의 부정(does not allow)은 but 뒤 절의 재량 성과급을 가리지 않는다."""
    text = "The plan does not allow repricing, but the Board granted a special award."
    assert detected_flag_ids(detect_red_flags(text)) == ["RF-COMP-03"]


@pytest.mark.parametrize("flag_id", [c[0] for c in CASES])
def test_flag_from_structured_facts(flag_id: str) -> None:
    """합성 facts만으로도 탐지되고, 거짓 값은 무시한다."""
    key = FACT_KEYS[flag_id]
    hits = detect_red_flags("", {key: True})
    assert [h.flag_id for h in hits] == [flag_id] and hits[0].offset is None
    assert detect_red_flags("", {key: False}) == []


def test_multiple_flags_sorted_by_offset() -> None:
    """합성 2문장: 원문 순서대로 정렬된다."""
    hits = detect_red_flags("The Board repriced options. The CEO also keeps a 280G gross-up.")
    assert [h.flag_id for h in hits] == ["RF-COMP-04", "RF-COMP-02"]
    assert hits[0].offset < hits[1].offset


def test_every_rule_has_source_id_and_version() -> None:
    """규칙집의 모든 규칙·플래그에 source_id·version이 있고, 출처 목록에 등록되어 있다."""
    config = yaml.safe_load(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    sources, pre = config["sources"], config["pre_tier_policy"]
    rng = pre["prior_support_tier2_range"]
    entries = [
        (r.get("rule_id") or r["flag_id"], r.get("source_id"), r.get("version"))
        for r in config["unconditional_tier1"] + config["rules"] + config["compensation_red_flags"]
    ]
    entries.append((rng["rule_id"], rng.get("source_id"), rng.get("version")))
    entries.append((pre["exposure_rule_id"], pre["exposure_source_id"], pre["exposure_version"]))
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


@pytest.mark.parametrize(
    "text",
    [
        "In 2023 the Committee approved the removal of single-trigger vesting from all plans.",
        "Single-trigger vesting was discontinued for awards granted after 2022.",
        "We may provide sign-on bonuses to attract new executives.",
        "Special awards are only appropriate in exceptional circumstances.",
    ],
)
def test_abolished_or_policy_sentence_not_flagged(text: str) -> None:
    """합성 문장: 폐지 문맥·정책 일반론은 플래그가 아니다 (#11 실원문 점검)."""
    assert detected_flag_ids(detect_red_flags(text)) == []


def test_policy_word_with_actual_grant_still_flagged() -> None:
    """합성 문장: 'must' 같은 정책 표현이 있어도 금액·연도가 있는 실제 지급은 탐지한다."""
    text = "In 2025 the Committee granted a $2 million retention award that must vest over 4 years."
    assert detected_flag_ids(detect_red_flags(text)) == ["RF-COMP-03"]


def test_percentile_distribution_is_not_peer_distortion() -> None:
    """합성 문장: 25th·50th·75th 분포 설명은 제외하고, 75th percentile 목표는 탐지한다."""
    assert detect_red_flags("We reviewed the 25th, 50th and 75th percentile of peer pay.") == []
    hits = detect_red_flags("We target CEO pay at the 75th percentile of our peer group.")
    assert detected_flag_ids(hits) == ["RF-COMP-05"]


@pytest.mark.parametrize(
    "text",
    [
        "The amendment provides for the removal of the repricing prohibition from the plan.",
        "In 2025 the Board eliminated the prohibition on repricing of stock options.",
        "The amended plan removes the provision prohibiting repricing of underwater options.",
        "The ban on option repricing was repealed by the Board in 2025.",
    ],
)
def test_lifted_repricing_ban_is_flagged(text: str) -> None:
    """합성 문장: 리프라이싱 금지(보호 장치)를 없앤 것은 RF-COMP-04다 (#94)."""
    assert detected_flag_ids(detect_red_flags(text)) == ["RF-COMP-04"]


@pytest.mark.parametrize(
    "text",
    [
        "We prohibit repricing without shareholder approval.",
        "The plan prohibits repricing, and this prohibition may not be removed.",
        "Any removal of the repricing prohibition would require shareholder approval.",
        (
            "Amendments are subject to approval if they would (a) add shares, "
            "(b) delete the repricing prohibition, or (c) extend the term."
        ),
    ],
)
def test_existing_repricing_ban_not_flagged(text: str) -> None:
    """합성 문장: 금지가 유지되거나 폐지에 주주 승인이 필요하면 탐지하지 않는다 (#94)."""
    assert detected_flag_ids(detect_red_flags(text)) == []
