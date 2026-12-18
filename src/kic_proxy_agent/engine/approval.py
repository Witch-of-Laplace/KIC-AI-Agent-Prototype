"""Block 12 승인 사유 검증 + Block 13 결재 요약 MD·투표 지시 CSV (state 값만 사용, 생성 금지)."""

from __future__ import annotations

import csv
import io
import os
from collections.abc import Collection, Mapping
from datetime import date

from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    FinalDeliverable,
    HumanAction,
    HumanDecision,
    MeetingBundle,
    SynthesisReport,
    Tier,
    VoteChoice,
    VotingInstructionRow,
)

MIN_REASON_LEN = 5

# 기존 투표 지시 CSV 컬럼 순서 그대로 + 끝에 agenda_id·agenda_type (VotingInstructionRow 필드 순)
CSV_COLUMNS = list(VotingInstructionRow.model_fields)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class ApprovalError(ValueError):
    """사유 없는 승인 등 Block 12 입력 오류."""


DEFAULT_REVIEWER = "스튜어드십 담당자"


# 권한 역할 (#190): 열람자는 보기만, 작성자는 결정 저장, 승인자는 결정 저장 + 2차 승인
VIEWER, AUTHOR, APPROVER = "viewer", "author", "approver"
ROLES = (VIEWER, AUTHOR, APPROVER)
_ROLE_ALIASES = {
    "viewer": VIEWER, "열람자": VIEWER, "author": AUTHOR, "작성자": AUTHOR,
    "approver": APPROVER, "승인자": APPROVER,
}  # fmt: skip


def reviewer_roles(raw: str | None) -> dict[str, str]:
    """`KIC_REVIEWERS` → {이름: 역할}. "김영건:approver,박승호:작성자,감사팀:viewer"처럼 쓴다.

    역할을 적지 않은 이름은 승인자다 (#183 이전 설정 그대로 모두가 결정·승인 가능).
    모르는 역할 이름은 가장 좁은 열람자로 본다. 비면 기본 담당자 하나(승인자).
    """
    roles: dict[str, str] = {}
    for part in (raw or "").split(","):
        name, _, role = part.partition(":")
        name = " ".join(name.split())
        if not name or name in roles:
            continue
        role = role.strip().lower()
        roles[name] = _ROLE_ALIASES.get(role, VIEWER) if role else APPROVER
    return roles or {DEFAULT_REVIEWER: APPROVER}


def reviewer_options(raw: str | None) -> list[str]:
    """담당자 목록 (#183): `KIC_REVIEWERS`처럼 쉼표로 구분한 이름(역할 표기 제외). 비면 기본 담당자 하나."""
    return list(reviewer_roles(raw))


def can_decide(role: str | None) -> bool:
    """결정(승인·수정·재조사 지시)을 저장할 수 있는가."""
    return role in (AUTHOR, APPROVER)


def second_approver_options(raw: str | None, author: str) -> list[str]:
    """2차 승인자로 고를 수 있는 사람: 승인자 역할이면서 작성자가 아닌 사람.
    목록을 정하지 않았으면 없다 (기본 이름 '스튜어드십 담당자'는 실제 사람이 아니다)."""
    if not (raw or "").strip():
        return []
    return [n for n, r in reviewer_roles(raw).items() if r == APPROVER and n != author]


DUAL_APPROVAL_ENV = "KIC_DUAL_APPROVAL"


def dual_approval_enabled(raw: str | None = None) -> bool:
    """2인 결재 정책 (#190). `KIC_DUAL_APPROVAL=1`이면 Tier 1 승인·수정에 2차 승인자가 필요하다."""
    value = os.environ.get(DUAL_APPROVAL_ENV, "") if raw is None else raw
    return value.strip().lower() in ("1", "true", "yes", "on")


def needs_second_approval(tier: Tier | int, action: HumanAction | str, *, enabled: bool) -> bool:
    """Tier 1 안건을 승인·수정할 때만 2차 승인이 필요하다 (재조사 지시는 결정이 아님)."""
    return (
        enabled
        and Tier(tier) == Tier.TIER_1
        and HumanAction(action) in (HumanAction.APPROVE, HumanAction.OVERRIDE)
    )


def validate_second_approver(
    reviewer: str,
    second: str | None,
    tier: Tier | int,
    action: HumanAction | str,
    *,
    enabled: bool,
) -> str | None:
    """2차 승인자를 검사해 정리한 이름을 돌려준다. 필요 없으면 None."""
    if not needs_second_approval(tier, action, enabled=enabled):
        return None
    name = " ".join((second or "").split())
    if not name:
        raise ApprovalError("Tier 1 안건은 2차 승인자를 골라야 저장할 수 있습니다.")
    if name == " ".join(reviewer.split()):
        raise ApprovalError("2차 승인자는 작성자와 다른 사람이어야 합니다.")
    return name


def approval_tier(res: AgendaAnalysisResult, dec: HumanDecision) -> Tier:
    """2인 결재 판정 Tier: Agent 최종 Tier와 담당자 Tier 중 더 위험한 쪽.
    작성자가 Tier를 낮춰 2차 승인을 피하지 못하게 한다."""
    _, tier = final_vote_and_tier(res, dec)
    return Tier(min(int(res.final_tier), int(tier)))


def recorded_second_reviewer(dec: HumanDecision) -> str | None:
    """기록에 남길 2차 승인자: 공백을 정리하고, 비었거나 작성자와 같으면 남기지 않는다."""
    name = " ".join((dec.second_reviewer or "").split())
    return name if name and name != " ".join(dec.reviewer.split()) else None


def has_valid_second_approval(dec: HumanDecision, tier: Tier | int, *, enabled: bool) -> bool:
    try:
        validate_second_approver(
            dec.reviewer, dec.second_reviewer, tier, dec.action, enabled=enabled
        )
    except ApprovalError:
        return False
    return True


def is_finished(state: Mapping) -> bool:
    """Block 13 결재 요약(deliverable)이 나왔으면 그래프가 끝난 것이라 재조사·승인을 잠근다."""
    return bool(state.get("deliverable"))


def validate_approval(decision: HumanAction | str, reason: str | None) -> str:
    """승인·수정(approve/override)은 사유가 있어야 한다. 정리된 사유를 반환한다."""
    action = HumanAction(decision)
    cleaned = (reason or "").strip()
    if action == HumanAction.REQUEST_REINVESTIGATION:
        return cleaned
    if len(cleaned) < MIN_REASON_LEN:
        raise ApprovalError(f"승인 사유를 {MIN_REASON_LEN}자 이상 입력해야 승인할 수 있습니다.")
    return cleaned


def final_vote_and_tier(res: AgendaAnalysisResult, dec: HumanDecision) -> tuple[VoteChoice, Tier]:
    """담당자 결정이 우선, 비어 있으면 Agent 초안·확정 Tier."""
    return (
        dec.final_vote or res.selected_draft.recommended_vote,
        Tier(dec.final_tier or res.final_tier),
    )


def final_engagement_flag(res: AgendaAnalysisResult, dec: HumanDecision) -> bool:
    """담당자가 정했으면 그 값, 비어 있으면 초안 승계 — 단 최종 투표가 찬성일 때만 (#53)."""
    if dec.engagement_flag is not None:
        return dec.engagement_flag
    vote, _ = final_vote_and_tier(res, dec)
    return res.selected_draft.engagement_flag and vote == VoteChoice.FOR


def cited_ids(res: AgendaAnalysisResult) -> tuple[list[str], list[str]]:
    """선택 초안 주장들이 인용한 근거 ID·규칙 ID (정렬, 중복 제거)."""
    claims = res.selected_draft.claims
    return (
        sorted({e for c in claims for e in c.evidence_ids}),
        sorted({r for c in claims for r in c.rule_ids}),
    )


SAMPLE_HASH_PREFIX = "sha256:demo-"


def is_fictional_sample(meeting: MeetingBundle) -> bool:
    """가상 샘플(A사·B사)이면 True. filing_url이 SEC에 없는 주소라 링크를 걸면 404 XML이 뜬다."""
    return (meeting.filing_hash or "").startswith(SAMPLE_HASH_PREFIX)


def evidence_locations(meeting: MeetingBundle, res: AgendaAnalysisResult) -> list[dict]:
    """근거별 원문 위치(doc_id·section·page·url·snippet). 인용 ID를 우선, 나머지 확보 근거 순."""
    chunks = {d.doc_id: d for d in meeting.documents}
    evs = {e.doc_id: e for e in res.evidences}
    cited, _ = cited_ids(res)
    order = cited + [d for d in evs if d not in cited]
    out: list[dict] = []
    for doc_id in order:
        src = evs.get(doc_id) or chunks.get(doc_id)
        if src is None:
            continue  # 원문에 없는 ID는 위치를 만들지 않는다
        url = getattr(chunks.get(doc_id), "source_url", None) or meeting.filing_url or None
        if is_fictional_sample(meeting):
            url = None  # 가상 샘플: SEC에 없는 주소로 링크하지 않는다
        out.append(
            {
                "doc_id": doc_id,
                "section": src.section,
                "page": src.page,
                "url": url,
                "snippet": getattr(src, "snippet", None) or getattr(src, "text", ""),
                "cited": doc_id in cited,
            }
        )
    return out


def format_location_md(loc: dict) -> str:
    label = f"{loc['doc_id']} · {loc['section']} · p.{loc['page']}"
    return f"[{label}]({loc['url']})" if loc.get("url") else label


def format_holding_weight(bps: float) -> str:
    """13F 근사 비중 표시. 0은 스키마 기본값이라 '보유 0'과 '13F 미연결'을 가를 수 없어 숫자로 단정하지 않는다."""
    return f"{bps:.1f}bps" if bps > 0 else "미확인(13F 보유 행 미연결 — 0bps로 계산)"


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_meeting_summary_md(
    meeting: MeetingBundle,
    results: Mapping[str, AgendaAnalysisResult],
    decisions: Mapping[str, HumanDecision],
    *,
    synthesis: SynthesisReport | None = None,
    rules_version: str | None = None,
    unsaved: Collection[str] = (),
) -> str:
    """결재 요약 Markdown: 안건 표 + 안건별 원문 위치 근거 + Synthesis + N-PX 사후 비교.

    unsaved: 아직 저장하지 않은 안건 (미리보기 전용). 그 줄은 AI 초안 값임을 표시한다.
    """
    lines = [
        f"# KIC 의결권 행사 결재 요약 — {meeting.company_name} ({meeting.ticker})",
        f"- **주총일**: {meeting.meeting_date} | **공시**: {meeting.filing_type} "
        f"(`{meeting.filing_hash}`)"
        + (
            " | 가상 샘플 (SEC 원문 없음)"
            if is_fictional_sample(meeting)
            else (f" | [원문]({meeting.filing_url})" if meeting.filing_url else "")
        ),
        f"- **보유 비중(13F 근사)**: {format_holding_weight(meeting.kic_holding_weight_bps)}"
        + (f" | **규칙집 버전**: `{rules_version}`" if rules_version else ""),
        "",
        "## 안건별 최종 결정 (대행사 가상 권고 2차 검증 포함)",
        (
            "| 안건 | 제목 | 최종 Tier | 대행사 권고(가상) | Agent 초안 | 최종 결정 | 관여 "
            "| 근거 ID | 승인 사유 |"
        ),
        "|---|---|---|---|---|---|---|---|---|",
    ]
    details: list[str] = ["", "## 안건별 근거 (원문 위치)"]
    for agenda in meeting.agendas:
        res, dec = results[agenda.agenda_id], decisions[agenda.agenda_id]
        vote, tier = final_vote_and_tier(res, dec)
        ev_ids, _ = cited_ids(res)
        rec = agenda.mock_agency_rec
        agency = f"{rec.value.upper()}{' (차이)' * res.differs_from_agency}" if rec else "-"
        draft_only = agenda.agenda_id in unsaved
        reason = (
            "미저장(AI 초안)"
            if draft_only
            else dec.rationale.strip() or "(사유 미기재 — 후보 보관)"
        )
        mark = " 미저장(AI 초안)" if draft_only else ""
        lines.append(
            f"| {agenda.proposal_number} | {_md_cell(agenda.title)} | Tier {int(tier)} | "
            f"{agency} | {res.selected_draft.recommended_vote.value.upper()} | "
            f"**{vote.value.upper()}**{mark} | {'YES' if final_engagement_flag(res, dec) else '-'} | "
            f"{', '.join(ev_ids)} | {_md_cell(reason)} |"
        )
        details += [
            "",
            f"### 안건 {agenda.proposal_number}: {agenda.title} (`{agenda.agenda_id}`)",
            f"- 최종 **{vote.value.upper()}** · Tier {int(tier)} "
            + (
                "| 미저장(AI 초안)"
                if draft_only
                else f"({dec.action.value}) | 사유: {_md_cell(reason)}"
            ),
            "- 결재: 아직 없음"
            if draft_only
            else f"- 결재: {_md_cell(dec.reviewer)}" + _second_md(res, dec),
        ]
        if res.needs_human_question:
            details.append(
                f"- 담당자 질문: {res.needs_human_question} → "
                f"답변: {res.human_question_answer or '(미응답)'}"
            )
        locs = evidence_locations(meeting, res)
        details.append("- 원문 위치:" if locs else "- 원문 위치: (확보 근거 없음)")
        details += [f"  - {format_location_md(loc)}" for loc in locs]

    lines += details
    if synthesis and synthesis.issues:
        lines += ["", "## 주총 단위 일관성 점검(Synthesis)"]
        lines += [f"- **[{i.issue_id}]** {i.description}" for i in synthesis.issues]
    if meeting.ground_truth_npx_votes:
        lines += ["", "## KIC 실제 N-PX 투표 비교 (사후 검증)"]
        for agenda in meeting.agendas:
            gt = meeting.ground_truth_npx_votes.get(agenda.agenda_id)
            if gt is None:
                continue
            res = results[agenda.agenda_id]
            vote, _ = final_vote_and_tier(res, decisions[agenda.agenda_id])
            lines.append(
                f"- **{agenda.agenda_id} ({agenda.title})**: 최종 `{vote.value.upper()}` vs "
                f"KIC N-PX `{gt.value.upper()}` -> **{'일치' if vote == gt else '불일치'}** "
                f"(Tier {int(res.final_tier)})"
            )
    return "\n".join(lines)


def _second_md(res: AgendaAnalysisResult, dec: HumanDecision) -> str:
    if second := recorded_second_reviewer(dec):
        return f" → 2차 승인 {_md_cell(second)}"
    enabled = dual_approval_enabled()
    tier = approval_tier(res, dec)
    if needs_second_approval(tier, dec.action, enabled=enabled):
        return " (2차 승인 없음 · 선례 후보로만 보관)"
    return ""


def csv_safe(value: object) -> str:
    """스프레드시트 수식 주입 방지: =,+,-,@,탭,CR로 시작하는 셀 앞에 ' 를 붙인다."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def validate_internal_deadline(value: str | None) -> str | None:
    """담당자가 직접 넣는 내부 처리 기한 (#187). 비우면 None, 넣으면 YYYY-MM-DD만 받는다."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ApprovalError(f"내부 처리 기한은 YYYY-MM-DD 형식이어야 합니다: {text}") from exc


def render_vote_instruction_csv(
    deliverable: FinalDeliverable,
    *,
    decisions: Mapping[str, HumanDecision] | None = None,
    internal_deadline: str | None = None,
) -> str:
    """투표 지시 CSV (대행사 플랫폼 업로드용 파일만, 제출 기능 없음). 단일 출처는
    FinalDeliverable.voting_instructions이며 안건당 1행, 줄바꿈은 CRLF.

    decisions를 주면 안건별 결정 시각(decided_at)을, internal_deadline을 주면 담당자가 넣은
    내부 처리 기한을 채운다. 둘 다 없으면 빈 칸 (값을 지어내지 않는다).
    """
    deadline = validate_internal_deadline(internal_deadline)
    decisions = decisions or {}
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    for row in deliverable.voting_instructions:
        dec = decisions.get(row.agenda_id or "")
        row = row.model_copy(
            update={
                "decided_at": row.decided_at or (dec.decided_at if dec else None),
                "internal_deadline": row.internal_deadline or deadline,
            }
        )
        dumped = row.model_dump(mode="json")
        dumped["evidence_ids"] = ";".join(row.evidence_ids)
        dumped["rule_ids"] = ";".join(row.rule_ids)
        writer.writerow({k: csv_safe(v) for k, v in dumped.items()})
    return buf.getvalue()
