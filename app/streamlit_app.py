"""Block 12 담당자 승인 화면 (Streamlit Prototype).

기능 (기획서 p.4, p.8):
- 안건 번호 순서(1A → 1B → 2 → 3) 카드, Tier는 카드 머리 배지 · 상단 요약(Tier별 건수·저장 진행·필터·빠른 이동) (#206)
- 카드 4단(권고 비교 → 핵심 판단·기준선 대비 수치 → 찬반 근거·원문 → 담당자 결정), 내부 코드 대신 담당자 문구 (#206)
- 해당 안건만 재조사 지시(Block 6 직행) / 담당자 Tier 수정 / 선례 제외·교훈 확정 / 표본 오류 신고
- Block 13 결재 요약 및 대행사 플랫폼 업로드용 투표 지시 CSV 다운로드(제출 금지)
- 데모 캐시 모드(#34): 미리 저장한 결과를 LLM·SEC·DB 없이 읽기 전용으로 시연 (app/demo_cache.py)

실행:
    streamlit run app/streamlit_app.py
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "app"))

import streamlit as st
from demo_cache import (
    DemoCacheError,
    cache_dir,
    cache_label,
    list_caches,
    load_cache,
    save_cache,
)
from langgraph.types import Command
from real_jobs import Job, JobBoard, queue_job, run_job, run_queue
from streamlit.errors import StreamlitSecretNotFoundError
from ui_text import (
    VIEW_FILTERS,
    VIEW_LABEL,
    anchor_id,
    key_metrics,
    link_sentence,
    order_results,
    plain_text,
    visible,
)

from kic_proxy_agent.db import (
    make_checkpointer,
    make_memory_store,
    make_run_store,
    make_vote_record_store,
)
from kic_proxy_agent.db.runs import (
    RunRecord,
    inbox,
    record_progress,
    resume_state,
    run_config,
    start_run,
    usage_totals,
)
from kic_proxy_agent.db.vote_records import build_vote_records, latest_records, render_npx_xml
from kic_proxy_agent.engine.approval import (
    APPROVER,
    VIEWER,
    ApprovalError,
    can_decide,
    dual_approval_enabled,
    evidence_locations,
    format_holding_weight,
    format_location_md,
    is_fictional_sample,
    is_finished,
    needs_second_approval,
    render_vote_instruction_csv,
    reviewer_options,
    reviewer_roles,
    second_approver_options,
    validate_approval,
    validate_second_approver,
)
from kic_proxy_agent.engine.history import (
    STATUS_KO,
    all_precedents,
    decision_rows,
    precedent_citations,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.edgar_client import DEFAULT_CACHE_DIR
from kic_proxy_agent.ingest.proxy_queue import (
    LOCK_FILE,
    PENDING,
    QUEUE_FILE,
    ProxyQueue,
    QueueLock,
)
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.llm.metering import LLMMeter
from kic_proxy_agent.schemas import HumanAction, HumanDecision, Tier, VoteChoice
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

RUNTIME_DIR_ENV = "KIC_RUNTIME_DIR"
MODE_LABEL = {"live": "직접 실행 (Mock)", "cache": "저장된 결과 보기", "history": "지난 결정"}
REVIEWERS_ENV = "KIC_REVIEWERS"
APP_LLM_ENV = "KIC_APP_LLM"  # "real"이면 실제 주총 분석에 RealAgentLLMClient (구독·API 사용)
EDGAR_CACHE_ENV = "KIC_EDGAR_CACHE_DIR"


@st.cache_resource
def _job_board() -> JobBoard:
    return JobBoard()


def _app_llm():
    """기본은 Mock (토큰 0). KIC_APP_LLM=real일 때만 실제 LLM을 부른다."""
    if os.environ.get(APP_LLM_ENV, "mock").strip().lower() == "real":
        from kic_proxy_agent.llm.real_client import RealAgentLLMClient

        return RealAgentLLMClient(), "real"
    return MockAgentLLMClient(), "mock"


@st.cache_resource
def _thresholds():
    """카드 기준선은 rules.yaml 임계값에서 읽는다 (화면에서 숫자를 새로 정하지 않는다)."""
    return RuleEngine().thresholds


def _job_deps(llm) -> dict:
    """실제 주총 분석 작업이 쓰는 저장소·LLM (대기열 일괄 분석)."""
    memory, checkpointer, runs = _shared_storage()
    return {
        "memory": memory,
        "checkpointer": checkpointer,
        "runs": runs,
        "llm": llm,
        "cache_dir": Path(os.environ.get(EDGAR_CACHE_ENV) or DEFAULT_CACHE_DIR),
        "rules_version": RuleEngine().rules_version,
    }


QUEUE_BATCH = 5  # 한 번에 분석할 대기 건 (SEC 접속 한도·LLM 사용량)
QUEUE_STATES = ("대기", "분석 중", "분석 완료", "실패")


def _render_queue() -> None:
    """새 위임장 대기열 (#186·#207): 13F 보유 종목에 올라온 새 DEF 14A. 버튼 하나로 분석 → 작업함."""
    queue = ProxyQueue(_runtime_dir() / QUEUE_FILE)
    items = queue.items()
    if not items:
        return
    pending = queue.pending()
    counts = {s: sum(1 for i in items if i.status == s) for s in QUEUE_STATES}
    summary = " · ".join(f"{s} {n}" for s, n in counts.items())
    with st.expander(f"새 위임장 대기열 · {summary}", expanded=bool(pending)):
        st.caption(
            "최근 1년 13F 보유 종목과 KIC가 투표했던 회사에 새로 올라온 위임장입니다. "
            "비중이 큰 회사부터 분석합니다."
        )
        show = sorted(items, key=lambda i: (i.status != PENDING, -i.weight_bps))[:20]
        st.dataframe(
            [
                {
                    "회사": i.issuer_name,
                    "티커": i.ticker or i.cik,
                    "접수일": i.filing_date,
                    "13F 비중": _short_weight(i.weight_bps),
                    "대상 근거": i.target_source,
                    "상태": i.status,
                    "사유": (
                        i.error
                        or (f"같은 원문 이미 분석: {i.duplicate_of}" if i.duplicate_of else "")
                    )[:60],
                }
                for i in show
            ],
            hide_index=True,
            width="stretch",
        )
        lock = QueueLock(_runtime_dir() / LOCK_FILE)
        busy = lock.held()
        if busy:
            st.caption("다른 곳(하루 한 번 도는 워커 등)에서 대기열을 분석 중입니다.")
        offline = st.checkbox("캐시만 사용 (네트워크 없음)", value=True, key="queue_offline")
        n = min(len(pending), QUEUE_BATCH)
        if st.button(f"대기 {n}건 분석 시작", disabled=n == 0 or busy, key="queue_start"):
            try:
                llm, llm_name = _app_llm()
                deps = _job_deps(llm)
            except Exception as exc:  # noqa: BLE001  인증·설정 오류를 화면에 알린다
                st.error(f"실제 LLM을 준비하지 못했습니다: {type(exc).__name__}: {exc}")
                return
            if not lock.acquire():
                st.warning("방금 다른 곳에서 분석을 시작했습니다. 잠시 뒤 다시 보세요.")
                return
            jobs = [queue_job(i, offline=offline, llm=llm_name) for i in pending[:n]]
            _job_board().submit_sequence(jobs, lambda js: run_queue(js, queue, lock=lock, **deps))
            st.success(f"{n}건 분석을 시작했습니다. 끝나는 대로 아래 작업함에 뜹니다.")


def _real_meeting_sidebar() -> None:
    """실제 주총 분석 시작 (#185): 티커·CIK → EDGAR(또는 캐시) → 백그라운드 분석 → 작업함."""
    st.markdown("#### 실제 주총 분석 (EDGAR)")
    query = st.text_input("티커 또는 CIK", key="real_query", placeholder="예: AAPL")
    offline = st.checkbox("캐시만 사용 (네트워크 없음)", value=True, key="real_offline")
    real = os.environ.get(APP_LLM_ENV, "mock").strip().lower() == "real"
    st.caption("LLM: 실제 (구독·API 사용)" if real else "LLM: Mock (토큰 0)")
    if st.button("실제 주총 분석 시작", disabled=not query.strip(), key="real_start"):
        try:
            llm, llm_name = _app_llm()
        except Exception as exc:  # noqa: BLE001  인증·설정 오류를 화면에 알린다
            st.error(f"실제 LLM을 준비하지 못했습니다: {type(exc).__name__}: {exc}")
            return
        memory, checkpointer, runs = _shared_storage()
        cache = Path(os.environ.get(EDGAR_CACHE_ENV) or DEFAULT_CACHE_DIR)

        def work(job: Job) -> None:
            run_job(
                job,
                memory=memory,
                checkpointer=checkpointer,
                runs=runs,
                llm=llm,
                cache_dir=cache,
                rules_version=RuleEngine().rules_version,
            )

        _job_board().submit(Job(query=query.strip(), offline=offline, llm=llm_name), work)
        st.success(f"{query.strip()} 분석을 시작했습니다. 작업함에서 진행을 볼 수 있습니다.")


@st.fragment(run_every=2)
def _running_jobs() -> None:
    """분석 중인 실제 주총 (2초마다 갱신). 끝난 작업이 생기면 작업함 전체를 다시 그린다."""
    board = _job_board()
    seen = st.session_state.setdefault("jobs_seen_done", set())
    finished = {j.job_id for j in board.jobs() if j.done}
    if finished - seen:
        st.session_state.jobs_seen_done = finished
        st.rerun(scope="app")
    for job in board.running():
        label = f"{job.query} ({job.accession})" if job.accession else job.query
        st.info(f"분석 중: {label} · {job.status} · {job.last_step}")


def _auth_config() -> str:
    """`.streamlit/secrets.toml`의 [auth] 상태: "off"(파일·섹션 없음) / "on" / "broken"."""
    try:
        has_auth = "auth" in st.secrets
    except StreamlitSecretNotFoundError as exc:  # FileNotFoundError의 하위 클래스라 먼저 잡는다
        # 파일이 없을 때와 TOML 오류를 같은 예외로 낸다: 오류면 로그인 없이 승인되지 않게 잠근다
        return "off" if str(exc).startswith("No secrets found") else "broken"
    except FileNotFoundError:
        return "off"
    return "on" if has_auth else "off"


ROLE_KO = {VIEWER: "열람자", "author": "작성자", APPROVER: "승인자"}


def _role_of(name: str | None) -> str | None:
    """담당자 역할 (#190). KIC_REVIEWERS에 없는 로그인 사용자는, 목록을 정했으면 열람자, 안 정했으면 승인자."""
    if name is None:
        return None
    raw = os.environ.get(REVIEWERS_ENV)
    roles = reviewer_roles(raw)
    if name in roles:
        return roles[name]
    return VIEWER if (raw or "").strip() else APPROVER


def _reviewer_sidebar() -> str | None:
    """승인·감사 로그·CSV에 남을 담당자 (#183). 로그인을 켰는데 안 했으면 None → 승인 잠금."""
    st.markdown("#### 담당자")
    auth = _auth_config()
    if auth == "broken":
        st.error("secrets.toml을 읽지 못했습니다. 고치기 전에는 승인을 저장할 수 없습니다.")
        return None
    if auth == "on":
        try:
            import authlib  # noqa: F401  st.login이 쓰는 OIDC 라이브러리
        except ImportError:
            st.error("로그인을 켰지만 Authlib이 없습니다: `uv pip install Authlib>=1.3.2`")
            return None
        if not st.user.is_logged_in:
            st.button("로그인", on_click=st.login)
            st.caption("로그인해야 승인을 저장할 수 있습니다.")
            return None
        name = st.user.get("name") or st.user.get("email") or st.user.get("sub")
        if not name:
            st.error("로그인 정보에 이름·메일이 없어 담당자를 정할 수 없습니다.")
            return None
        st.caption(f"{name} (로그인)")
        st.button("로그아웃", on_click=st.logout)
        return name
    options = reviewer_options(os.environ.get(REVIEWERS_ENV))
    keep = st.session_state.get("reviewer_pick")  # 캐시 모드에 다녀와도 고른 담당자를 유지
    picked = st.selectbox(
        "승인 담당자",
        options=options,
        index=options.index(keep) if keep in options else 0,
        key="reviewer",
        help=(
            f"목록은 환경 변수 {REVIEWERS_ENV}로 바꿉니다. "
            "역할은 '이름:approver|author|viewer'(승인자·작성자·열람자), 없으면 승인자."
        ),
    )
    st.session_state.reviewer_pick = picked
    return picked


def _runtime_dir() -> Path:
    return Path(os.environ.get(RUNTIME_DIR_ENV) or ROOT / "data" / "runtime")


@st.cache_resource
def _shared_storage():
    """저장소·체크포인터·실행 기록은 프로세스당 하나 (Postgres 연결이 세션마다 쌓이지 않게).

    DB가 없으면 체크포인트를 파일에 남겨 앱을 다시 켜도 이어서 승인한다 (#181).
    """
    base = _runtime_dir()
    return (
        make_memory_store(base_dir=base / "memory"),
        make_checkpointer(path=base / "checkpoints.pkl"),
        make_run_store(base_dir=base),
    )


@st.cache_resource
def _vote_record_store():
    """행사 기록 저장소 (#213). 프로세스당 하나."""
    return make_vote_record_store(base_dir=_runtime_dir())


def _save_vote_records(state: dict) -> list:
    """승인 완료 주총의 행사 기록을 남기고(같은 결정은 다시 쓰지 않음) 이 주총의 최신 기록을 돌려준다."""
    meeting, deliverable = state["meeting"], state["deliverable"]
    try:
        store = _vote_record_store()
        store.append(build_vote_records(meeting, deliverable, state.get("human_decisions") or {}))
        return latest_records(store.list_records(meeting.meeting_id))
    except Exception as e:  # noqa: BLE001 — DB·파일 어느 오류든 결재 요약·CSV 화면까지 막지 않게
        st.warning(f"행사 기록을 저장하지 못했습니다: {type(e).__name__}: {e}")
        return []


def get_graph():
    if "graph" not in st.session_state:
        memory, checkpointer, runs = _shared_storage()
        st.session_state.runs = runs
        st.session_state.memory = memory
        st.session_state.meter = LLMMeter(MockAgentLLMClient())  # 실행별 호출 수 (#188)
        st.session_state.graph = build_meeting_graph(
            sec_provider=SampleSecProvider(),
            rule_engine=RuleEngine(),
            llm=st.session_state.meter,
            memory=memory,
            checkpointer=checkpointer,
        )
        st.session_state.thread_cfg = None
        st.session_state.run = None
        st.session_state.state = None
    return st.session_state.graph, st.session_state.thread_cfg


def _md(text: str) -> str:
    """원문·초안 글을 Markdown에 넣을 때 $를 이스케이프한다 (SCT 표의 $가 LaTeX 수식으로 바뀌지 않게)."""
    return str(text).replace("$", "\\$")


VOTE_KO = {"for": "찬성", "against": "반대", "abstain": "기권"}
# Tier 색은 발표자료와 같다: 1 주황(사람이 직접), 2 파랑(요약 검토), 3 회색(정책 확인)
TIER_NAME = {1: "직접 검토", 2: "요약 검토", 3: "정책 확인"}
TIER_TAG = {
    1: f":orange-background[**Tier 1 · {TIER_NAME[1]}**]",
    2: f":blue-background[**Tier 2 · {TIER_NAME[2]}**]",
    3: f":gray-background[Tier 3 · {TIER_NAME[3]}]",
}
_CSS = """
<style>
h1 { font-size: 1.6rem !important; font-weight: 600 !important; padding-bottom: 0 !important; }
h3 { font-weight: 600 !important; }
[data-testid="stMetricValue"] { font-size: 2.2rem; font-weight: 600; }
[data-testid="stExpander"] summary p { font-size: 1.02rem; }
[data-testid="stCaptionContainer"] { color: #525252; }
</style>
"""


def _vote_ko(vote) -> str:
    return VOTE_KO.get(getattr(vote, "value", vote), str(vote))


def _short_weight(bps: float) -> str:
    """제목 줄용 짧은 13F 비중. 0은 미연결과 구분되지 않아 숫자로 쓰지 않는다."""
    return format_holding_weight(bps) if bps > 0 else "미확인"


def _clean_snippet(text: str, limit: int = 240) -> str:
    """원문 표 조각의 빈 칸 구분자(| | |)를 줄여 한 줄로 보여 준다. 값은 바꾸지 않는다."""
    flat = re.sub(r"[\s\u200b\u00a0]+", " ", str(text))  # SEC 표의 빈 칸은 폭 없는 공백(U+200B)
    flat = re.sub(r"(\s*\|\s*)+", " | ", flat).strip(" |")
    return flat if len(flat) <= limit else flat[:limit].rstrip() + " …"


def _loc_link(loc: dict) -> str:
    label = _md(f"{loc['doc_id']} · {loc['section']} p.{loc['page']}")
    label = label.replace("[", "\\[").replace("]", "\\]")
    return f"[{label}]({loc['url']})" if loc.get("url") else label


def _rec_ko(vote) -> str:
    return _vote_ko(vote) if vote is not None else "없음"


def _render_card_head(res, agendas: dict) -> None:
    """① 머리 아래 한 줄: Agent 초안·이사회·대행사(가상) 권고를 나란히. 다르면 차이를 풀어 쓴다."""
    d, a = res.selected_draft, res.agenda
    st.caption(
        f"Agent 초안 **{_vote_ko(d.recommended_vote)}** (확신도 {d.confidence:.2f}) · "
        f"이사회 권고 {_rec_ko(a.management_rec)} · 대행사(가상) 권고 {_rec_ko(a.mock_agency_rec)}"
    )
    if res.differs_from_agency and res.agency_rec_diff:
        diff = plain_text(res.agency_rec_diff, agendas)
        st.info(f"**대행사(가상) 권고와 다릅니다.** {_md(diff)}")
    if res.judgment_deferred:
        st.warning("Agent가 판단을 보류했습니다. 원문을 직접 확인하고 결정해 주세요.")
    if res.tier_escalation_reasons:
        why = " · ".join(_md(plain_text(r, agendas)) for r in res.tier_escalation_reasons)
        st.caption(f"Tier {int(res.final_tier)}인 이유: {why}")


def _render_key_numbers(meeting, res) -> None:
    """② 핵심 판단과 수치: 요약 한 줄 + 결과에 있는 수치와 rules.yaml 기준선만."""
    st.markdown("**핵심 판단**")
    st.markdown(_md(res.selected_draft.summary))
    for m in key_metrics(res.agenda, _thresholds()):
        mark = {True: " :red[기준 밖]", False: " :green[기준 안]"}.get(m["outside"], "")
        base = f" · {m['baseline']}" if m["baseline"] else ""
        st.markdown(f"- {m['label']} **{_md(m['value'])}**{_md(base)}{mark}")


@st.cache_resource
def _rule_titles() -> dict[str, str]:
    """규칙·레드 플래그 ID → rules.yaml의 이름 (화면에서 ID 대신 이름을 보인다)."""
    config = RuleEngine().config
    titles = {r["rule_id"]: r.get("title", "") for r in config.get("rules", [])}
    for flag in config.get("compensation_red_flags", []):
        titles[flag["flag_id"]] = flag.get("name", "")
    return {k: v for k, v in titles.items() if v}


def _render_arguments(meeting, res) -> None:
    """③ 찬반 근거·선례·원문 위치. 인용 없는 주장은 보여 주지 않고, 긴 원문 발췌는 접어 둔다."""
    d = res.selected_draft
    locs = {loc["doc_id"]: loc for loc in evidence_locations(meeting, res)}
    st.markdown("**찬반 근거와 원문**")
    cited = [c for c in d.claims if c.evidence_ids]
    for claim in cited:
        refs = [_loc_link(locs[e]) if e in locs else f"`{e}`" for e in claim.evidence_ids]
        st.markdown(f"- {_md(claim.statement)}  \n  원문: {' · '.join(refs)}")
    if len(cited) < len(d.claims):
        st.warning(
            f"원문 인용이 없는 주장 {len(d.claims) - len(cited)}건은 보여 주지 않습니다. "
            "필요하면 '이 안건만 다시 조사'를 지시해 주세요."
        )
    st.markdown(f"**반론** {_md(d.counter_argument)}")
    if d.cited_precedent_ids:
        st.markdown(f"**참고한 선례** `{', '.join(d.cited_precedent_ids)}`")
    with st.popover(f"원문 발췌 {len(locs)}건 · 조사 과정 보기", width="stretch"):
        # 조사 턴·초안 수 같은 실행 정보 대신, 담당자가 판단에 쓸 확인 내용만 풀어 쓴다
        st.caption(f"Agent가 확인하려던 것: {_md(res.plan.hypothesis)}")
        if res.plan.budget.skip_investigation:
            st.caption("기존 정책을 충족하는 안건이라 추가 조사는 하지 않았습니다.")
        if res.replan_count:
            st.caption(f"검증 단계 요청으로 {res.replan_count}회 다시 조사했습니다.")
        rules = sorted({r for c in d.claims for r in c.rule_ids})
        if rules:
            titles = _rule_titles()
            names = [f"{titles.get(r, r)} ({r})" for r in rules]
            st.caption("적용한 기준: " + "; ".join(_md(n) for n in names))
        st.markdown("**원문 위치 (직접 확인 필수)**")
        for loc in locs.values():
            st.markdown(f"- {format_location_md(loc)}")
            st.caption(_md(_clean_snippet(loc["snippet"])))


def _widget_ns(cfg, state) -> str:
    """위젯 키 이름공간: 주총 ID + 실행 thread(캐시 모드는 'cache').

    안건 ID(AG-01 등)는 회사마다 겹쳐서, 키를 안건 ID만으로 두면 앞서 본 주총의 최종 Tier·결정 값이
    다음 주총 같은 ID 안건의 기본값을 덮는다.
    """
    thread = (cfg or {}).get("configurable", {}).get("thread_id", "cache")
    return f"{state['meeting'].meeting_id}:{thread}"


def _cannot_save() -> bool:
    """담당자가 없거나 열람자면 결정·답변을 저장할 수 없다 (#183, #190)."""
    reviewer = st.session_state.get("reviewer_name")
    return reviewer is None or not can_decide(_role_of(reviewer))


def _render_questions(graph, cfg, state, readonly: bool = False) -> None:
    """Block 6·7 담당자 질문: 답변을 받아 해당 안건만 Block 6 재계획으로 재개."""
    st.warning("공개 자료만으로 판단할 수 없는 안건이 있습니다. 아래 질문에 답해 주세요.")
    answers = {}
    for aid, question in state["pending_human_questions"].items():
        answers[aid] = st.text_area(f"{aid} · {question}", key=f"qa_{aid}@{_widget_ns(cfg, state)}")
    locked = not readonly and _cannot_save()
    if locked:
        st.caption(":orange[담당자(열람자 제외)를 정해야 답변을 제출할 수 있습니다.]")
    if st.button(
        "답변 제출",
        disabled=readonly or locked or not all(a.strip() for a in answers.values()),
    ):
        resume = {aid: ans.strip() for aid, ans in answers.items()}
        st.session_state.state = graph.invoke(Command(resume=resume), config=cfg)
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="KIC 의결권 직접 행사 지원 Agent", layout="wide")
    st.markdown(_CSS, unsafe_allow_html=True)
    st.title("KIC 의결권 검토")
    st.caption(
        "Agent가 Tier와 초안을 제안하고, 최종 결정과 Tier는 담당자가 정합니다. "
        "투표는 이 화면에서 제출되지 않습니다."
    )

    with st.sidebar:
        mode = st.radio(
            "화면",
            options=["live", "cache", "history"],
            format_func=MODE_LABEL.get,
            horizontal=True,
            key="mode",
        )
    if mode == "history":
        graph, _ = get_graph()
        _render_history(graph)
        return
    if mode == "cache":
        state = _load_cached_state()
        graph, cfg, readonly = None, None, True
    else:
        graph, _ = get_graph()
        state, readonly = _run_live_sidebar(graph), False
        cfg = (
            st.session_state.thread_cfg
        )  # '분석 시작'·'이어서 하기'가 thread를 바꿀 수 있어 다시 읽는다
        _save_progress(state)
    _render_state(graph, cfg, state, readonly)


def _load_cached_state():
    """데모 캐시 모드: 캐시 폴더(기본 data/cache/demo/)의 JSON 하나를 골라 상태를 복원한다."""
    with st.sidebar:
        st.markdown("#### 저장된 결과")
        caches = list_caches()
        if not caches:
            st.info(
                "캐시가 없습니다. `uv run python app/demo_cache.py`로 Mock 샘플을 저장하거나 "
                "KIC_DEMO_CACHE_DIR를 확인하세요."
            )
            return None
        path = st.selectbox("회사", options=caches, format_func=cache_label)
        st.caption(f"읽는 폴더: {path.parent.name}/")
    try:
        state, meta = load_cache(path)
    except (DemoCacheError, OSError, ValueError) as exc:
        st.error(f"캐시를 읽지 못했습니다: {exc}")
        return None
    saved = str(meta.get("saved_at") or "")[:10]
    st.caption(
        f"저장된 결과를 보는 중입니다 ({meta['source']}, {saved} 저장). "
        "승인과 다시 조사는 '직접 실행'에서만 됩니다."
    )
    return state


def _open_run(graph, record: RunRecord) -> bool:
    state = resume_state(graph, record)
    if not state:  # 체크포인트 파일이 지워졌거나 DB 설정이 바뀐 경우
        st.session_state.open_error = (
            f"{record.company_name or record.meeting_ref} 실행의 체크포인트를 찾지 못했습니다. "
            "다시 분석해 주세요."
        )
        return False
    st.session_state.run = record
    st.session_state.thread_cfg = run_config(record.thread_id)
    st.session_state.meeting_ref = record.meeting_ref
    st.session_state.state = state
    return True


def _save_progress(state) -> None:
    """승인 뒤 다시 그릴 때 진행(n/m)·완료가 바뀌었으면 실행 기록에 남긴다 (#181)."""
    run: RunRecord | None = st.session_state.get("run")
    runs = st.session_state.get("runs")
    if run is None or runs is None or not state:
        return
    updated = run.with_state(state)
    if (updated.decided, updated.finished) != (run.decided, run.finished):
        st.session_state.run = record_progress(runs, run, state)


def _open_from_history(graph, record: RunRecord) -> None:
    """지난 결정 화면에서 인용한 실행으로 이동 (버튼 콜백이라 위젯 그리기 전에 mode를 바꿀 수 있다)."""
    if _open_run(graph, record):
        st.session_state.mode = "live"


def _render_history(graph) -> None:
    """지난 결정·선례·감사 로그 (#184, 읽기 전용)."""
    memory, runs = st.session_state.memory, st.session_state.runs
    records = runs.list_runs()
    companies = {r.meeting_id: r.company_name or r.meeting_ref for r in records if r.meeting_id}
    logs = memory.list_audit_logs()
    st.subheader("지난 결정")
    if err := st.session_state.pop("open_error", None):
        st.error(err)
    t_dec, t_prec, t_audit = st.tabs(["결정 이력", "선례", "감사 로그"])
    with t_dec:
        rows = decision_rows(logs, companies)
        if rows:
            st.dataframe(rows, hide_index=True, width="stretch")
        else:
            st.info("아직 저장된 담당자 결정이 없습니다.")
    with t_prec:
        status = st.selectbox(
            "상태",
            options=[None, *STATUS_KO],
            format_func=lambda v: "전체" if v is None else STATUS_KO[v],
            key="prec_status",
        )
        by_thread = {r.thread_id: r for r in records}
        openable = [r for r in records if not r.error and r.agenda_total]
        # 다시 그릴 때마다 모든 체크포인트를 읽지 않게, 실행 목록·진행이 바뀔 때만 다시 계산
        cache_key = tuple((r.thread_id, r.decided, r.finished) for r in openable)
        if st.session_state.get("cited_key") != cache_key:
            st.session_state.cited = precedent_citations(
                (r, resume_state(graph, r)) for r in openable
            )
            st.session_state.cited_key = cache_key
        cited = st.session_state.cited
        precedents = all_precedents(memory, status)
        if not precedents:
            st.info("해당 상태의 선례가 없습니다.")
        for prec in precedents:
            title = (
                f"{prec.company_name} · {prec.year} · {prec.agenda_type.value} · {prec.vote.value}"
            )
            with st.expander(f"[{STATUS_KO[prec.status]}] {title}"):
                st.text(prec.rationale)
                st.caption(f"{prec.precedent_id} · 규칙 {', '.join(prec.rule_ids) or '-'}")
                for i, c in enumerate(cited.get(prec.precedent_id, [])):
                    st.button(
                        f"인용: {c.company} {c.agenda_id} 열기",
                        key=f"cite_{prec.precedent_id}_{i}",
                        on_click=_open_from_history,
                        args=(graph, by_thread[c.thread_id]),
                    )
    with t_audit:
        meeting = st.selectbox(
            "주총",
            options=[None, *companies],
            format_func=lambda m: "전체" if m is None else companies[m],
            key="audit_meeting",
        )
        entries = [e for e in logs if meeting is None or e.meeting_id == meeting]
        st.dataframe(
            [
                {
                    "시각": e.timestamp[:19].replace("T", " "),
                    "회사": companies.get(e.meeting_id, e.meeting_id),
                    "안건": e.agenda_id or "",
                    "단계": e.block,
                    "이벤트": e.event,
                }
                for e in entries
            ],
            hide_index=True,
            width="stretch",
        )


def _close_run() -> None:
    st.session_state.run = None
    st.session_state.thread_cfg = None
    st.session_state.state = None


def _usage_text(r) -> str:
    """실행 한 줄의 LLM 사용량 (#188). 남기지 않은 값은 쓰지 않는다."""
    if r.llm_calls is None:
        return ""
    parts = [f"LLM {r.llm_calls}회"]
    if r.input_tokens is not None:
        parts.append(f"토큰 {(r.input_tokens or 0) + (r.output_tokens or 0):,}")
    if r.cost_krw:
        parts.append(f"약 ₩{r.cost_krw:,.0f}")
    if r.elapsed_s is not None:
        parts.append(f"{r.elapsed_s:,.0f}초")
    if r.replans:
        parts.append(f"재계획 {r.replans}회")
    return " · ".join(parts)


def _render_usage_totals(records) -> None:
    """작업함 위 합계: 실행 수, LLM 호출, 토큰, 비용 추정, 시간, 재계획 (#188)."""
    t = usage_totals(records)
    if not t["runs"]:
        return
    st.caption(
        f"LLM 사용 합계 (기록이 있는 실행 {t['runs']}건): 호출 {t['llm_calls']:,}회 · "
        f"토큰 {t['tokens']:,} · 비용 추정 약 ₩{t['cost_krw']:,.0f} · "
        f"분석 시간 {t['elapsed_s']:,.0f}초 · 재계획 {t['replans']}회"
    )


def _render_inbox(graph) -> None:
    """작업함 (#182): 분석한 주총을 Tier 1 건수 → 13F 비중 → 주총일 순으로 보여 주고 줄을 열면 승인 화면."""
    runs = st.session_state.get("runs")
    records = inbox(runs.list_runs()) if runs is not None else []
    st.subheader("주총 작업함")
    _running_jobs()
    _render_queue()
    if err := st.session_state.pop("open_error", None):
        st.error(err)
    if not records:
        st.info(
            "아직 분석한 주총이 없습니다. 좌측 사이드바에서 주총을 고르고 '주총 분석 시작'을 눌러주세요."
        )
        return
    _render_usage_totals(records)
    widths = [3, 1, 1.4, 1.2, 0.7, 0.7, 0.7, 1.4, 0.8]
    head = ["회사", "티커", "주총일", "13F 비중", "T1", "T2", "T3", "상태", ""]
    for col, text in zip(st.columns(widths), head, strict=True):
        col.caption(text)
    for r in records:
        cols = st.columns(widths)
        cols[0].text(r.company_name or r.meeting_ref)  # 회사명의 _ * [ ] 가 서식으로 바뀌지 않게
        cols[1].write(r.ticker or "-")
        cols[2].write(r.meeting_date or "-")
        cols[3].write(_short_weight(r.holding_weight_bps or 0.0))
        for k, col in zip(("1", "2", "3"), cols[4:7], strict=True):
            col.write(str(r.tier_counts.get(k, 0)))
        if r.error:
            cols[7].write("실패")
            cols[8].caption(r.error[:40])
            continue
        cols[7].write(r.status if r.status != "진행 중" else f"진행 중 {r.progress}")
        if usage := _usage_text(r):
            cols[7].caption(usage)
        if cols[8].button("열기", key=f"open_{r.thread_id}"):
            _open_run(graph, r)
            st.rerun()


def _run_live_sidebar(graph):
    with st.sidebar:
        context = st.container()  # 맨 위: 지금 보는 주총·담당자 (아래 위젯을 그린 뒤 채운다)
        st.markdown("#### 샘플 주총 분석 (Mock)")
        sample_choice = st.selectbox(
            "대상 주총 샘플",
            options=["acorp", "bcorp"],
            format_func=lambda k: (
                "A사 (AlphaTech Corp)" if k == "acorp" else "B사 (BetaSemi Inc — 후속 기업)"
            ),
        )
        user_goal = st.text_input(
            "담당자 목표", value="이번 주 마감 주총의 반대 후보와 근거를 정리해줘"
        )
        if st.button("주총 분석 시작", type="primary"):
            record, state = start_run(
                graph,
                st.session_state.runs,
                meeting_ref=sample_choice,
                user_goal=user_goal,
                source="sample",
                llm="mock",
                rules_version=RuleEngine().rules_version,
                meter=st.session_state.get("meter"),
            )
            st.session_state.run = record
            st.session_state.thread_cfg = run_config(record.thread_id)
            st.session_state.state = state
            st.session_state.meeting_ref = sample_choice
        if st.session_state.state and st.button("현재 결과를 데모 캐시로 저장", type="tertiary"):
            ref = st.session_state.get("meeting_ref", "run")
            name = f"{ref}-{st.session_state.state['meeting'].meeting_id}.json"
            try:
                path = save_cache(
                    cache_dir() / name,
                    st.session_state.state,
                    source="ui-run",
                    meeting_ref=ref,
                )
            except OSError as exc:  # 읽기 전용 배포 환경 등: 화면은 계속 그린다
                st.error(f"데모 캐시 저장 실패: {exc}")
            else:
                st.success(f"저장: {path}")
        st.divider()
        _real_meeting_sidebar()
        st.divider()
        st.session_state.reviewer_name = _reviewer_sidebar()
        with context:
            _sidebar_context(st.session_state.state, st.session_state.reviewer_name)
    return st.session_state.state


def _sidebar_context(state, reviewer: str | None) -> None:
    """사이드바 맨 위 요약: 지금 보는 주총과 승인에 남을 담당자. 다른 주총 분석을 시작해도 헷갈리지 않게."""
    if state:
        m = state["meeting"]
        st.info(f"**지금 보는 주총** {m.company_name} ({m.ticker}) · {m.meeting_date}")
    else:
        st.caption("지금 보는 주총이 없습니다. 작업함에서 열거나 아래에서 분석을 시작하세요.")
    if reviewer:
        st.caption(f"승인 담당자: {reviewer} · {ROLE_KO.get(_role_of(reviewer) or '', '')}")
    else:
        st.caption(":orange[승인 담당자를 정해야 저장할 수 있습니다 (맨 아래 '담당자').]")


CARD_INPUTS = ("vote_", "tier_", "rat_", "eng_", "les_", "exc_", "err_", "instr_", "second_")


def _keep_card_inputs(ns: str) -> None:
    """필터로 카드를 숨겨도 고른 결정·Tier·사유·체크가 지워지지 않게 한다.

    Streamlit은 한 번 그리지 않은 위젯 값을 버린다. 값을 세션에 다시 넣어 두면 남는다
    (그래서 카드 위젯은 기본값을 인자가 아니라 `_seed`로 세션에 넣는다).
    """
    for key in [k for k in st.session_state if isinstance(k, str)]:
        if key.startswith(CARD_INPUTS) and key.endswith(f"@{ns}"):
            st.session_state[key] = st.session_state[key]


def _seed(key: str, default) -> str:
    """위젯 기본값을 세션에 넣는다. 담당자가 바꾼 값은 두고, Agent 값(기본값)이 바뀌면
    (예: 다시 조사로 초안이 바뀜) 새 기본값으로 돌린다."""
    marks = st.session_state.setdefault("_widget_defaults", {})
    if key not in st.session_state or marks.get(key) != default:
        st.session_state[key] = default
        marks[key] = default
    return key


def _render_summary(results, decided: dict, ns: str) -> str:
    """상단 요약: Tier별 건수·저장 진행, 보기 필터, 안건 번호 빠른 이동. 고른 필터를 돌려준다."""
    cols = st.columns(4)
    for col, tier in zip(cols, (1, 2, 3), strict=False):
        n = sum(1 for r in results if int(r.final_tier) == tier)
        col.metric(f"Tier {tier} · {TIER_NAME[tier]}", f"{n}건")
    saved = sum(1 for r in results if r.agenda.agenda_id in decided)
    cols[3].metric("저장 진행", f"{saved}/{len(results)} 저장")
    _keep_card_inputs(ns)
    view = st.radio(
        "보기",
        options=VIEW_FILTERS,
        format_func=VIEW_LABEL.get,
        horizontal=True,
        key=f"view@{ns}",
    )
    jumps = []
    for r in results:
        aid = r.agenda.agenda_id
        if not visible(r, view, aid in decided):
            continue
        mark = " ✓" if aid in decided else ""
        jumps.append(f"[{_md(r.agenda.proposal_number)}](#{anchor_id(aid)}){mark}")
    if jumps:
        st.markdown("빠른 이동 (✓ 저장 완료): " + " · ".join(jumps))
    else:
        st.info("이 보기에 해당하는 안건이 없습니다.")
    return view


def _render_state(graph, cfg, state, readonly: bool) -> None:
    if not state:
        if readonly:
            st.info("좌측 사이드바에서 저장된 결과를 골라주세요.")
        else:
            _render_inbox(graph)
        return
    if not readonly and st.button("← 목록으로", key="back_to_inbox"):
        _close_run()
        st.rerun()

    meeting = state["meeting"]
    if state.get("pending_human_questions"):
        _render_questions(graph, cfg, state, readonly)
        return
    st.subheader(
        f"{meeting.company_name} ({meeting.ticker}) · 주총 {meeting.meeting_date} · "
        f"13F 비중 {_short_weight(meeting.kic_holding_weight_bps)}"
    )
    if meeting.kic_holding_weight_bps <= 0:
        st.caption(f"13F 비중: {format_holding_weight(meeting.kic_holding_weight_bps)}")
    if is_fictional_sample(meeting):
        st.caption("가상 샘플 회사입니다. SEC에 원문이 없어 원문 위치에는 링크를 걸지 않습니다.")

    # 안건 번호 순서(1A → 1B → 2 → 3). Tier는 나누는 기준이 아니라 카드 머리의 배지다 (#206)
    results = order_results(state["agenda_results"].values())
    decided = state.get("human_decisions") or {}
    ns = _widget_ns(cfg, state)
    view = _render_summary(results, decided, ns)
    agendas = {r.agenda.agenda_id: r.agenda for r in results}  # 안건 ID → '안건 2(…)' 문구용

    syn = state.get("synthesis")
    if syn and syn.issues:
        for issue in syn.issues:
            st.warning(
                f"**안건 연계 점검** {_md(link_sentence(issue.related_agenda_ids, agendas))}"
            )
            st.caption(_md(plain_text(issue.description, agendas)))

    # 그래프가 END에 도달해 결재 요약이 나오면 종료된 thread로 resume하지 않도록 버튼을 잠근다
    finished = is_finished(state)
    reviewer = st.session_state.get("reviewer_name")
    no_reviewer = reviewer is None and not readonly
    if no_reviewer:
        st.warning("담당자를 정해야 승인·재조사를 저장할 수 있습니다 (사이드바 '담당자').")
    elif not readonly and not can_decide(_role_of(reviewer)):
        # 열람자는 보기만 한다 (#190): 저장 버튼을 모두 잠근다
        no_reviewer = True
        st.warning(f"{reviewer}님은 열람자라 승인·재조사를 저장할 수 없습니다.")
    dual = dual_approval_enabled()
    if finished:
        st.info("이 주총은 승인이 끝났습니다. 다시 검토하려면 사이드바에서 분석을 새로 시작하세요.")

    if decided and not finished:
        st.caption("모든 안건을 저장하면 결재 요약과 투표 지시 파일이 만들어집니다.")

    for res in results:
        aid = res.agenda.agenda_id
        if not visible(res, view, aid in decided):
            continue
        wid = f"{aid}@{ns}"  # 주총·실행마다 다른 위젯 키 (같은 AG-xx 값이 새지 않게)
        st.markdown(f'<div id="{anchor_id(aid)}"></div>', unsafe_allow_html=True)
        # 저장 상태는 모든 카드에 붙인다 (다시 저장하면 그 안건 결정을 고쳐 쓴다)
        if aid in decided:
            vote = decided[aid].final_vote or res.selected_draft.recommended_vote
            badges = [f":green-background[저장 완료 · {_vote_ko(vote)}]"]
        else:
            badges = [":gray[미저장]"]
        if res.judgment_deferred:
            badges.append(":orange[판단 보류]")
        if res.differs_from_agency:
            badges.append(":violet[대행사 권고와 다름]")
        if res.tier3_audit_sampled:
            badges.append(":gray[표본 검사 대상]")

        with st.expander(
            f"{TIER_TAG[int(res.final_tier)]} 안건 {res.agenda.proposal_number}. "
            f"{_md(res.agenda.title)} — Agent 초안 **{_vote_ko(res.selected_draft.recommended_vote)}**"
            + "  "
            + " ".join(badges),
            expanded=(res.final_tier == Tier.TIER_1),
        ):
            # 카드 4단: ① 권고 비교 ② 핵심 판단·수치 ③ 찬반 근거·원문 ④ 담당자 결정 (#206)
            _render_card_head(res, agendas)
            col1, col2 = st.columns([3, 2])
            with col1:
                _render_key_numbers(meeting, res)
                _render_arguments(meeting, res)

            with col2:
                st.markdown("**담당자 결정**")
                vote_choice = st.selectbox(
                    "최종 결정",
                    options=[v.value for v in VoteChoice],
                    format_func=_vote_ko,
                    key=_seed(f"vote_{wid}", res.selected_draft.recommended_vote.value),
                )
                tier_override = st.selectbox(
                    "최종 Tier (담당자가 정합니다)",
                    options=[1, 2, 3],
                    format_func=lambda t: f"Tier {t} · {TIER_NAME[t]}",
                    key=_seed(f"tier_{wid}", int(res.final_tier)),
                )
                rationale = st.text_area(
                    "승인 사유 (필수, 사유가 있는 승인만 선례로 남습니다)", key=f"rat_{wid}"
                )
                # 2인 결재 (#190): Agent·담당자 Tier 중 위험한 쪽이 Tier 1이면 2차 승인자 필요
                second = None
                check_tier = min(int(res.final_tier), int(tier_override))
                if needs_second_approval(check_tier, HumanAction.APPROVE, enabled=dual):
                    picks = second_approver_options(os.environ.get(REVIEWERS_ENV), reviewer or "")
                    if not picks:
                        st.error(
                            f"2차 승인자로 고를 사람이 없습니다. {REVIEWERS_ENV}에 승인자를 "
                            "2명 이상 지정하세요 (예: 김영건:approver,박승호:approver)."
                        )
                    second = st.selectbox(
                        "2차 승인자 (Tier 1 안건, 작성자와 다른 승인자)",
                        options=[None, *picks],
                        format_func=lambda n: "선택하세요" if n is None else n,
                        key=f"second_{wid}",
                    )
                action_area = st.container()  # 승인 버튼은 사유 바로 아래에 둔다
                extra = st.popover("추가 옵션", width="stretch")
                reinv = st.popover("이 안건만 다시 조사", width="stretch")

                with extra:
                    engagement = st.checkbox(
                        "관여 대상으로 등록 (찬성하더라도 회사와 대화)",
                        key=_seed(f"eng_{wid}", res.selected_draft.engagement_flag),
                    )
                    confirm_lessons = st.checkbox(
                        "이번에 찾은 교훈을 다음 회사 분석에 반영",
                        key=_seed(f"les_{wid}", False),
                    )
                    exclude_prec = st.checkbox(
                        "이 판단을 선례로 쓰지 않음",
                        key=_seed(f"exc_{wid}", False),
                    )
                    sample_err = False
                    if res.final_tier == Tier.TIER_3:
                        sample_err = st.checkbox(
                            "표본 검사에서 오류 발견 (같은 유형을 Tier 2로 올림)",
                            key=_seed(f"err_{wid}", False),
                        )

                with reinv:
                    follow_up = st.text_input(
                        "무엇을 더 확인할까요? (이 안건만 계획부터 다시 조사)",
                        key=f"instr_{wid}",
                    )
                    if st.button(
                        "해당 안건만 재조사",
                        key=f"reinv_{wid}",
                        disabled=readonly or finished or no_reviewer,
                    ):
                        st.session_state.state = graph.invoke(
                            Command(
                                resume=[
                                    HumanDecision(
                                        agenda_id=aid,
                                        reviewer=reviewer,
                                        action=HumanAction.REQUEST_REINVESTIGATION,
                                        follow_up_instruction=follow_up or "추가 근거 확인",
                                    ).model_dump()
                                ]
                            ),
                            config=cfg,
                        )
                        st.rerun()

                with action_area:
                    try:
                        reason = validate_approval(HumanAction.APPROVE, rationale)
                        second = validate_second_approver(
                            reviewer or "", second, check_tier, HumanAction.APPROVE, enabled=dual
                        )
                        reason_error = None
                    except ApprovalError as exc:
                        reason, reason_error = "", str(exc)
                    if reason_error:
                        (st.error if rationale.strip() else st.caption)(reason_error)
                    if st.button(
                        "이 안건 승인 저장",
                        key=f"approve_{wid}",
                        type="primary",
                        width="stretch",
                        disabled=readonly or finished or no_reviewer or reason_error is not None,
                    ):
                        changed = (
                            VoteChoice(vote_choice) != res.selected_draft.recommended_vote
                            or Tier(tier_override) != res.final_tier
                        )
                        st.session_state.state = graph.invoke(
                            Command(
                                resume=[
                                    HumanDecision(
                                        agenda_id=aid,
                                        reviewer=reviewer,
                                        action=(
                                            HumanAction.OVERRIDE if changed else HumanAction.APPROVE
                                        ),
                                        final_vote=VoteChoice(vote_choice),
                                        final_tier=Tier(tier_override),
                                        engagement_flag=engagement,
                                        rationale=reason,
                                        exclude_from_precedent=exclude_prec,
                                        confirm_lessons=confirm_lessons,
                                        tier3_sample_error_found=sample_err,
                                        second_reviewer=second,
                                    ).model_dump()
                                ]
                            ),
                            config=cfg,
                        )
                        st.rerun()

    if state.get("deliverable"):
        deliverable = state["deliverable"]
        st.success("모든 안건을 승인했습니다. 결재 요약과 투표 지시 파일을 받을 수 있습니다.")
        st.markdown(_md(deliverable.executive_summary_md))
        deadline = st.date_input(
            "내부 처리 기한 (선택, 담당자가 직접 입력 — 파일에만 적힘)",
            value=None,
            key=f"deadline_{deliverable.meeting_id}",
        )
        csv_text = render_vote_instruction_csv(
            deliverable,
            decisions=state.get("human_decisions") or {},
            internal_deadline=deadline.isoformat() if deadline else None,
        )
        records = _save_vote_records(state)
        col_md, col_csv, col_npx = st.columns(3)
        col_md.download_button(
            label="결재 요약 받기 (Markdown)",
            data=deliverable.executive_summary_md.encode("utf-8"),
            file_name=f"{deliverable.meeting_id}_summary.md",
            mime="text/markdown",
        )
        col_csv.download_button(
            label="투표 지시 받기 (CSV, 대행사 업로드용, 제출 아님)",
            data=csv_text.encode("utf-8-sig"),
            file_name=f"{deliverable.meeting_id}_voting_instructions.csv",
            mime="text/csv",
        )
        col_npx.download_button(
            label="행사 기록 받기 (N-PX 형식 XML 초안, 제출 아님)",
            data=render_npx_xml(records).encode("utf-8"),
            file_name=f"{deliverable.meeting_id}_npx_draft.xml",
            mime="application/xml",
            disabled=not records,
        )
        st.caption(
            f"행사 기록 {len(records)}건을 남겼습니다 (N-PX 칸 + 사유·근거). "
            "CUSIP·투표 주식 수처럼 원문에서 확인되지 않은 칸은 비워 둡니다."
        )


if __name__ == "__main__":
    main()
