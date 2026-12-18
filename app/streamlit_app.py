"""담당자 화면 (Streamlit).

- 좌측 메뉴: 처리할 주총(첫 화면) · 결정 이력 · 선례 · 감사 로그 (#260)
- 처리할 주총: 아직 처리하지 않은 주총. 저장된 실제 분석을 이어받아 승인한다 (LLM 재호출 없음)
- 주총 화면: 안건 번호 순서 카드. 승인이 끝나면 결재 요약·투표 지시 파일
- 결정 이력: 안건을 눌러 그 안건으로 돌아가 결정을 고친다. 앞 결정은 감사 로그에 남는다
- 투표는 제출하지 않는다 (파일만 만든다)

실행:
    streamlit run app/streamlit_app.py      # LLM 설정은 app/llm_mode.py
"""

from __future__ import annotations

import html
import importlib.util
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "app"))

import streamlit as st
from abstract import agenda_abstract
from agent_trace import render_agent_trace, render_meeting_summary
from auto_analyze import (
    SCAN_LABEL,
    daily_limit,
    fetch_and_analyze,
    find_new_filings,
    kic_data_dir,
    manual_left,
    manual_limit,
)
from demo_cache import BUNDLED_CACHE_DIR, cache_dir, list_caches, load_cache
from display_labels import KST, audit_event, audit_stage, citation_link, kst, kst_date
from errors import friendly_error, friendly_stored
from holding_weight import display_weight
from korean import english_original, korean
from langgraph.types import Command
from llm_mode import NoLLM, llm_mode, make_llm, runtime_dir
from real_jobs import Job, JobBoard, queue_job, run_direct_job, run_queue
from saved_results import SavedMeeting, is_stale_adoption, saved_meetings
from streamlit.errors import StreamlitSecretNotFoundError
from theme import CSS
from ui_text import (
    VIEW_FILTERS,
    VIEW_LABEL,
    anchor_id,
    badge_html,
    display_title,
    draft_headline,
    hide_rule_codes,
    key_metrics,
    link_sentence,
    order_results,
    plain_text,
    proposal_key,
    rule_label,
    visible,
)
from user_flow import (
    NO_REASON_TITLE,
    SORT_OPTIONS,
    checked_options_line,
    hide_view_events,
    preview_summary_md,
    reason_placeholder,
    sort_inbox,
)

from kic_proxy_agent.db import (
    make_checkpointer,
    make_memory_store,
    make_run_store,
    make_vote_record_store,
)
from kic_proxy_agent.db.runs import (
    RunRecord,
    adopt_saved_state,
    inbox,
    record_progress,
    resume_state,
    revise_decision,
    run_config,
    start_run,
)
from kic_proxy_agent.db.vote_records import build_vote_records, latest_records, render_npx_xml
from kic_proxy_agent.engine.approval import (
    APPROVER,
    MIN_REASON_LEN,
    VIEWER,
    ApprovalError,
    can_decide,
    dual_approval_enabled,
    evidence_locations,
    format_holding_weight,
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
    decided_agendas,
    precedent_citations,
)
from kic_proxy_agent.engine.rule_scope import applicable_rule_ids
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
from kic_proxy_agent.llm.metering import LLMMeter
from kic_proxy_agent.schemas import AuditLogEntry, HumanAction, HumanDecision, Tier, VoteChoice
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

PAGES = {
    "inbox": ":material/inbox: 처리할 주총",
    "history": ":material/history: 결정 이력",
    "precedents": ":material/gavel: 선례",
    "audit": ":material/receipt_long: 감사 로그",
}
ASSETS = ROOT / "app" / "assets"
REVIEWERS_ENV = "KIC_REVIEWERS"
EDGAR_CACHE_ENV = "KIC_EDGAR_CACHE_DIR"


@st.cache_resource
def _job_board() -> JobBoard:
    return JobBoard()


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
        "kic_dir": kic_data_dir(),
        "rules_version": RuleEngine().rules_version,
    }


def _manual_left() -> int:
    """오늘 더 시작할 수 있는 실제 AI 분석 수 (하루 한도, 비용 안전장치). 기록을 못 읽으면 0."""
    if llm_mode() != "real":
        return QUEUE_BATCH  # 연습용 AI는 비용이 들지 않는다
    try:
        return manual_left(_shared_storage()[2].list_runs(), manual_limit())
    except Exception:  # noqa: BLE001  기록을 못 읽으면 비용이 드는 쪽으로 틀리지 않게 막는다
        return 0


def _limit_note(left: int) -> None:
    if llm_mode() != "real":
        return
    if left <= 0:
        st.warning(
            f"오늘 실제 AI 분석 한도({manual_limit()}건)를 다 썼습니다. 내일 다시 시도해 주세요."
        )
    else:
        st.caption(f"오늘 더 분석할 수 있는 건수: {left}건 (하루 {manual_limit()}건)")


QUEUE_BATCH = 5  # 한 번에 분석할 대기 건 (SEC 접속 한도·LLM 사용량)
OFFLINE_LABEL = "받아 둔 공시만 사용 (인터넷 연결 없이)"
QUEUE_STATES = ("대기", "분석 중", "분석 완료", "실패")


def _render_queue() -> None:
    """새 위임장 대기열 (#186·#207): 13F 보유 종목에 올라온 새 DEF 14A. 버튼 하나로 분석 → 목록."""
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
                        friendly_stored(i.error)
                        or (f"같은 원문 이미 분석: {i.duplicate_of}" if i.duplicate_of else "")
                    )[:160],
                }
                for i in show
            ],
            hide_index=True,
            width="stretch",
        )
        lock = QueueLock(_runtime_dir() / LOCK_FILE)
        busy = lock.held()
        if busy:
            st.caption(
                "지금 공시를 찾거나 분석하는 중입니다. 끝나면 남은 건을 이어서 분석할 수 있습니다."
            )
        # 실제 AI 모드(배포판)는 받아 둔 공시 폴더가 비어 있어, 켜 두면 모든 건이 '실패'로 굳는다
        offline = st.checkbox(
            OFFLINE_LABEL,
            value=llm_mode() != "real" or not os.environ.get("SEC_USER_AGENT"),
            key="queue_offline",
        )
        left = _manual_left()
        n = min(len(pending), QUEUE_BATCH, left)
        if (
            st.button(
                f"대기 {len(pending)}건 중 {n}건 분석 시작"
                if n < len(pending)
                else f"대기 {n}건 분석 시작",
                disabled=n == 0 or busy or llm_mode() == "off" or _cannot_save(),
                key="queue_start",
            )
            and not _cannot_save()
        ):
            try:
                llm, llm_name = make_llm()
                deps = _job_deps(llm)
            except Exception as exc:  # noqa: BLE001  인증·설정 오류를 화면에 알린다
                st.error(f"실제 AI를 준비하지 못했습니다. {friendly_error(exc)}")
                return
            if not lock.acquire():
                st.warning("방금 다른 곳에서 분석을 시작했습니다. 잠시 뒤 다시 보세요.")
                return
            jobs = [queue_job(i, offline=offline, llm=llm_name) for i in pending[:n]]
            _job_board().submit_sequence(jobs, lambda js: run_queue(js, queue, lock=lock, **deps))
            st.success(f"{n}건 분석을 시작했습니다. 끝나는 대로 아래 목록에 뜹니다.")
        st.caption(
            f"이 버튼은 한 번에 최대 {QUEUE_BATCH}건씩 분석합니다. 남은 건은 다시 누르면 이어서 "
            f"분석합니다. '새 공시 가져오기'의 자동 분석은 하루 {daily_limit()}건까지입니다."
        )
        _limit_note(left)


def _new_meeting() -> None:
    """새 주총 분석 (#185·#207): 공시를 가져오면 바로 백그라운드에서 분석하고 목록에 올린다."""
    off, locked = llm_mode() == "off", _cannot_save()
    if off:
        st.info(
            "공개 시연판에서는 새 분석을 꺼 두었습니다. 실제 운영에서는 새 주총 공시를 가져오면 "
            "AI가 바로 분석해 목록에 올립니다. 아래 목록은 실제 AI로 미리 분석한 결과입니다."
        )
    elif locked:
        st.warning("담당자(열람자 제외)를 정해야 새 분석을 시작할 수 있습니다.")
    blocked = off or locked
    offline = off or st.checkbox(
        OFFLINE_LABEL,
        value=not os.environ.get("SEC_USER_AGENT"),
        key="real_offline",
        disabled=blocked,
    )
    if (
        st.button(
            "새 공시 가져오기",
            type="primary",
            icon=":material/travel_explore:",
            disabled=blocked,
            key="scan_start",
            width="stretch",
        )
        and not blocked
    ):
        _start_scan(offline)
    st.caption(
        "KIC 보유 종목에 새로 올라온 주총 공시를 찾아 바로 분석합니다. "
        f"비중이 큰 회사부터 하루 최대 {daily_limit()}건입니다."
    )
    st.caption("한 곳에 2\\~4분, 비용은 약 1\\~2달러입니다.")
    st.divider()
    query = st.text_input(
        "급한 회사는 티커나 CIK로 바로 분석",
        key="real_query",
        placeholder="예: AAPL",
        disabled=blocked,
    )
    left = 0 if blocked else _manual_left()
    _limit_note(left)
    if (
        st.button("분석 시작", disabled=blocked or not query.strip() or left <= 0, key="real_start")
        and not blocked
        and left > 0
    ):
        try:
            llm, llm_name = make_llm()
        except Exception as exc:  # noqa: BLE001  인증·설정 오류를 화면에 알린다
            st.error(f"실제 AI를 준비하지 못했습니다. {friendly_error(exc)}")
            return
        deps = _job_deps(llm)
        queue = ProxyQueue(_runtime_dir() / QUEUE_FILE)  # 같은 공시가 대기열에 있으면 완료로 적는다
        _job_board().submit(
            Job(query=query.strip(), offline=offline, llm=llm_name),
            lambda job: run_direct_job(job, queue, **deps),
        )
        st.success(f"{query.strip()} 분석을 시작했습니다. 끝나면 목록에 뜹니다.")


def _start_scan(offline: bool) -> None:
    """공시 찾기 → 자동 분석을 백그라운드에서 시작한다 (#207)."""
    try:
        llm, llm_name = make_llm()
        deps = _job_deps(llm)
    except Exception as exc:  # noqa: BLE001  인증·설정 오류를 화면에 알린다
        st.error(f"실제 AI를 준비하지 못했습니다. {friendly_error(exc)}")
        return
    queue = ProxyQueue(_runtime_dir() / QUEUE_FILE)
    lock = QueueLock(_runtime_dir() / LOCK_FILE)
    if not lock.acquire():
        st.warning("이미 다른 곳에서 공시를 찾거나 분석하고 있습니다.")
        return
    board, limit = _job_board(), daily_limit()
    board.submit(
        Job(query=SCAN_LABEL, offline=offline, llm=llm_name),
        lambda job: fetch_and_analyze(
            job,
            find=lambda: find_new_filings(job, queue, cache_dir=deps["cache_dir"], lock=lock),
            queue=queue,
            lock=lock,
            board=board,
            limit=limit,
            **deps,
        ),
    )
    st.success("새 공시를 찾기 시작했습니다. 찾는 대로 바로 분석합니다.")


@st.fragment(run_every=2)
def _running_jobs() -> None:
    """분석 중인 실제 주총 (2초마다 갱신). 끝난 작업이 생기면 목록 전체를 다시 그린다."""
    board = _job_board()
    seen = st.session_state.setdefault("jobs_seen_done", set())
    finished = {j.job_id for j in board.jobs() if j.done}
    if finished - seen:
        st.session_state.jobs_seen_done = finished
        st.rerun(scope="app")
    scan = next((j for j in board.jobs() if j.query == SCAN_LABEL), None)  # 가장 최근 공시 찾기
    if scan and scan.done and kst_date(scan.started_at) != kst_date(datetime.now(UTC)):
        scan = None  # 지난 결과를 오늘 것처럼 보이지 않게
    if scan and scan.error:
        st.error(
            f"새 공시 찾기 실패 ({_when(scan.started_at.isoformat())}): {friendly_stored(scan.error)}"
        )
    elif scan:
        icon = ":material/task_alt:" if scan.done else ":material/travel_explore:"
        head = f"새 공시 찾기 완료 ({_when(scan.started_at.isoformat())})"
        st.info(f"{head if scan.done else '새 공시 찾는 중'} · {scan.note}", icon=icon)
    for job in reversed(board.running()):
        if job is scan:
            continue
        label = job.label or job.query
        if job.status == "대기":
            st.info(f"분석 대기: {label}", icon=":material/schedule:")
        else:
            st.info(f"AI 분석 중: {label} · {job.last_step}", icon=":material/neurology:")


AUTH_KEYS = ("redirect_uri", "cookie_secret", "client_id", "client_secret", "server_metadata_url")
REQUIRE_LOGIN_ENV = "KIC_REQUIRE_LOGIN"


def _auth_config() -> str:
    """로그인 설정(`.streamlit/secrets.toml`의 [auth]) 상태.

    "off" 설정 없음 / "on" 쓸 수 있음 / "incomplete" 빠진 값·라이브러리 있음 / "broken" 파일을 못 읽음.
    """
    try:
        if "auth" not in st.secrets:
            return "off"
        auth = st.secrets["auth"]
    except StreamlitSecretNotFoundError as exc:  # FileNotFoundError의 하위 클래스라 먼저 잡는다
        # 파일이 없을 때와 TOML 오류를 같은 예외로 낸다: 오류면 로그인 없이 승인되지 않게 잠근다
        return "off" if str(exc).startswith("No secrets found") else "broken"
    except FileNotFoundError:
        return "off"
    ready = (
        hasattr(auth, "get")
        and all(str(auth.get(k) or "").strip() for k in AUTH_KEYS)
        and importlib.util.find_spec("authlib")
    )
    return "on" if ready else "incomplete"


def _login_required() -> bool:
    """KIC_REQUIRE_LOGIN=1이면 로그인한 사람만 결정을 저장한다. 기본은 로그인 없이도 모두 쓴다 (#267)."""
    return os.environ.get(REQUIRE_LOGIN_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _login_name(user) -> str | None:
    """로그인 계정에서 담당자 이름을 정한다.

    표시 이름은 본인이 마음대로 바꿀 수 있어, 역할 목록(KIC_REVIEWERS)이 있으면 확인된 메일로만 대조한다.
    목록이 없으면 이름을 쓴다(결정 이력에 메일이 드러나지 않게).
    """
    email = user.get("email") if user.get("email_verified") is not False else None
    if (os.environ.get(REVIEWERS_ENV) or "").strip():
        return email or user.get("sub")
    return user.get("name") or email or user.get("sub")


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
    """승인·감사 로그·CSV에 남을 담당자 (#183). None이면 저장이 잠긴다.

    로그인은 선택이다 (#267): 로그인하면 그 계정이 담당자, 아니면 목록에서 고른다.
    """
    auth, required = _auth_config(), _login_required()
    if auth == "broken":
        st.error("secrets.toml을 읽지 못했습니다. 고치기 전에는 승인을 저장할 수 없습니다.")
        return None
    if auth == "on" and st.user.is_logged_in:
        name = _login_name(st.user)
        if name:
            st.text(
                f"{name} 님으로 로그인했습니다."
            )  # 이름은 바깥에서 온 값: 서식으로 해석하지 않는다
            st.caption(f"승인 담당자로 기록됩니다. 역할: {ROLE_KO.get(_role_of(name) or '', '')}")
        else:
            st.error("로그인 정보에 이름·메일이 없어 담당자를 정할 수 없습니다.")
        st.button("로그아웃", on_click=st.logout, icon=":material/logout:", width="stretch")
        return name
    if auth == "on":
        st.button("로그인", on_click=st.login, icon=":material/login:", width="stretch")
    elif required or auth == "incomplete":
        st.warning("로그인 설정이 없거나 빠진 값이 있어 로그인할 수 없습니다.")
    if required:
        st.caption("로그인해야 결정을 저장할 수 있습니다. 보기는 로그인 없이 됩니다.")
        return None
    if auth == "on":
        st.caption("로그인하지 않아도 모든 기능을 쓸 수 있습니다.")
    options = reviewer_options(os.environ.get(REVIEWERS_ENV))
    keep = st.session_state.get("reviewer_pick")  # 캐시 모드에 다녀와도 고른 담당자를 유지
    picked = st.selectbox(
        "승인 담당자",
        options=options,
        index=options.index(keep) if keep in options else 0,
        key="reviewer",
        help="데모용 담당자 목록입니다.",
    )
    st.session_state.reviewer_pick = picked
    st.caption(f"역할: {ROLE_KO.get(_role_of(picked) or '', '')}")
    return picked


def _runtime_dir() -> Path:
    return runtime_dir()


@st.cache_resource
def _shared_storage():
    """저장소·체크포인터·실행 기록은 프로세스당 하나 (Postgres 연결이 세션마다 쌓이지 않게).

    DB가 없으면 체크포인트를 파일에 남겨 앱을 다시 켜도 이어서 승인한다 (#181).
    DB 연결에 실패하면 먼저 연 저장소를 닫고 안내만 띄운다. 예외라 캐시되지 않아 새로고침하면 다시 연다 (#34).
    """
    import contextlib
    import logging

    from kic_proxy_agent.db import close_checkpointer

    base = _runtime_dir()
    opened: list = []
    try:
        opened.append(make_memory_store(base_dir=base / "memory"))
        opened.append(make_checkpointer(path=base / "checkpoints.pkl"))
        opened.append(make_run_store(base_dir=base))
    except Exception:
        logging.getLogger(__name__).exception("저장소 연결 실패")
        for obj in opened:  # 저장소는 close(), 체크포인터는 saver.conn(풀)을 닫는다
            with contextlib.suppress(Exception):
                if callable(getattr(obj, "close", None)):
                    obj.close()
                else:
                    close_checkpointer(obj)
        st.error("저장소(DB)에 연결하지 못했습니다. 잠시 뒤 새로고침해 주세요.")
        st.stop()
    return tuple(opened)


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
        st.warning(f"행사 기록을 저장하지 못했습니다. {friendly_error(e)}")
        return []


def get_graph():
    if "graph" not in st.session_state:
        memory, checkpointer, runs = _shared_storage()
        st.session_state.runs = runs
        st.session_state.memory = memory
        try:
            llm, _ = make_llm()
        except Exception:  # noqa: BLE001  LLM 없이도 저장된 분석의 승인·수정은 된다
            llm = NoLLM()
        st.session_state.can_analyze = not isinstance(llm, NoLLM)
        st.session_state.meter = LLMMeter(llm)  # 실행별 호출 수 (#188)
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


def _draft_md(meeting, text: str) -> str:
    """초안 문장을 화면용으로: 안건·규칙 ID를 쉬운 말로 바꾸고 $를 이스케이프한다."""
    if not re.search("[가-힣]", text):  # 번역이 없는 영어 원문은 그대로 둔다
        return _md(text)
    agendas = {a.agenda_id: a for a in meeting.agendas}
    return _md(hide_rule_codes(plain_text(text, agendas)))


AGENDA_TYPE_KO = {
    "say_on_pay": "경영진 보수",
    "director_election": "이사 선임",
    "auditor_ratification": "감사인 선임",
    "shareholder_proposal": "주주제안",
    "charter_amendment": "정관 변경",
    "other": "기타 안건",
}
VOTE_KO = {"for": "찬성", "against": "반대", "abstain": "기권"}
# Tier 색은 발표자료와 같다: 1 주황(사람이 직접), 2 파랑(요약 검토), 3 회색(정책 확인)
TIER_NAME = {1: "직접 검토", 2: "요약 검토", 3: "정책 확인"}
TIER_TAG = {
    1: f":orange-background[**Tier 1 · {TIER_NAME[1]}**]",
    2: f":blue-background[**Tier 2 · {TIER_NAME[2]}**]",
    3: f":gray-background[Tier 3 · {TIER_NAME[3]}]",
}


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


def _css_key(text: str) -> str:
    """컨테이너 key에 쓸 글자만 남긴다 (CSS 클래스가 된다)."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", text)


def _when(iso: str) -> str:
    """UTC ISO 시각 → 한국 시간 '2026-12-16 14:03' (배포 서버 시간대와 상관없이)."""
    return kst(iso)


def _tier_chips(counts: dict[str, int]) -> str:
    chips = (
        f'<span class="tier t{k}{"" if counts.get(k) else " zero"}">'
        f"{TIER_NAME[int(k)]} {counts.get(k, 0)}</span>"
        for k in ("1", "2", "3")
    )
    return f'<div class="tiers">{"".join(chips)}</div>'


def _cell(main: str, sub: str = "", cls: str = "val", tip: str = "") -> None:
    """목록 한 칸: 값 한 줄 + 설명 한 줄(+ 마우스를 올리면 보이는 설명). 바깥 글자는 HTML로 해석하지 않는다."""
    tail = f'<div class="sub">{html.escape(sub)}</div>' if sub else ""
    title = f' title="{html.escape(tip)}"' if tip else ""
    st.html(f'<div class="{cls}"{title}>{html.escape(main)}</div>{tail}')


def _loc_link(loc: dict) -> str:
    """짧은 구역 이름으로 링크하고 원문 ID는 풍선 도움말로 둔다 (확인할 수 있게)."""
    text, url = citation_link(loc)
    label = _md(text).replace("[", "\\[").replace("]", "\\]")
    doc_id = str(loc.get("doc_id") or "").replace('"', "")
    return f'[{label}]({url} "원문 ID {doc_id}")' if url else f"{label} ({_md(doc_id)})"


def _rec_ko(vote) -> str:
    return _vote_ko(vote) if vote is not None else "없음"


def _render_card_head(res, agendas: dict) -> None:
    """① 권고 비교: Agent 초안·이사회, 대행사 권고는 있을 때만. 다르면 차이를 풀어 쓴다."""
    a = res.agenda
    parts = [
        draft_headline(res),
        f"이사회 권고 **{_rec_ko(a.management_rec)}**",
    ]
    if a.mock_agency_rec is not None:
        parts.append(f"대행사(가상) 권고 **{_rec_ko(a.mock_agency_rec)}**")
    st.markdown("&emsp;".join(parts))
    if res.differs_from_agency and res.agency_rec_diff:
        diff = plain_text(res.agency_rec_diff, agendas)
        st.info(f"**대행사(가상) 권고와 다릅니다.** {_md(diff)}")
    if res.judgment_deferred:
        st.warning("Agent가 판단을 보류했습니다. 원문을 직접 확인하고 결정해 주세요.")


def _render_abstract(res, wid: str) -> None:
    """② 요약(초록): 무엇을 묻는 안건인지 100자 안팎 (의견 없이, #260)."""
    with st.container(key=f"abstract_{_css_key(wid)}"):
        st.markdown("**요약**")
        st.markdown(_md(agenda_abstract(res)))


def _render_key_numbers(meeting, res) -> None:
    """② 핵심 판단과 수치: 요약 한 줄 + 결과에 있는 수치와 rules.yaml 기준선만."""
    st.markdown("**핵심 판단**")
    st.markdown(_draft_md(meeting, korean(res.selected_draft.summary)))
    for m in key_metrics(res.agenda, _thresholds()):
        mark = {True: " :red[기준 미충족]", False: " :green[기준 충족]"}.get(m["outside"], "")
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


@st.cache_resource
def _rule_types() -> dict[str, str]:
    """규칙 ID → rules.yaml의 안건 유형 (다른 유형 안건에 인용된 규칙을 걸러 낸다)."""
    return {r["rule_id"]: r["agenda_type"] for r in RuleEngine().config.get("rules", [])}


def _render_arguments(meeting, res) -> None:
    """③ 찬반 근거·선례·원문 위치. 인용 없는 주장은 보여 주지 않고, 긴 원문 발췌는 접어 둔다."""
    d = res.selected_draft
    locs = {loc["doc_id"]: loc for loc in evidence_locations(meeting, res)}
    st.markdown("**찬반 근거와 원문**")
    cited = [c for c in d.claims if c.evidence_ids]
    for claim in cited:
        refs = [_loc_link(locs[e]) if e in locs else f"`{e}`" for e in claim.evidence_ids]
        st.markdown(
            f"- {_draft_md(meeting, korean(claim.statement))}  \n  원문: {' · '.join(refs)}"
        )
    if len(cited) < len(d.claims):
        st.warning(
            f"원문 인용이 없는 주장 {len(d.claims) - len(cited)}건은 보여 주지 않습니다. "
            "필요하면 '이 안건만 다시 조사'를 지시해 주세요."
        )
    st.markdown(f"**반론** {_draft_md(meeting, korean(d.counter_argument))}")
    if d.cited_precedent_ids:
        st.markdown(f"**참고한 선례** `{', '.join(d.cited_precedent_ids)}`")
    with st.popover(f"원문 발췌 {len(locs)}건 보기", icon=":material/article:", width="stretch"):
        cited_rules = sorted({r for c in d.claims for r in c.rule_ids})
        rules = applicable_rule_ids(  # 안건에 맞지 않게 인용된 규칙은 저장된 결과에서도 뺀다 (#35)
            cited_rules,
            agenda=res.agenda,
            is_proxy_contest=meeting.is_proxy_contest,
            triggered=res.pre_tier.triggered_rule_ids,
            rule_types=_rule_types(),
        )
        if rules:
            titles = _rule_titles()
            st.caption("적용한 기준: " + "; ".join(_md(rule_label(r, titles)) for r in rules))
        elif cited_rules:
            st.caption("적용한 기준: 이 안건에 해당하는 규칙집 기준 없음")
        st.markdown("**원문 위치 (직접 확인 필수)**")
        for loc in locs.values():
            st.markdown(f"- {_loc_link(loc)}")
            st.caption(f"{_md(loc['doc_id'])} · {_md(_clean_snippet(loc['snippet']))}")
        originals = english_original([d.summary, *(c.statement for c in cited), d.counter_argument])
        if originals:  # 번역해 보여 준 예전 분석은 원래 문장과 대조할 수 있게 둔다
            st.markdown("**AI가 쓴 영어 원본** (위 내용은 이 문장을 번역한 것입니다)")
            for text in originals:
                st.caption(_md(text))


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


def _render_questions(graph, cfg, state) -> None:
    """Block 6·7 담당자 질문: 답변을 받아 해당 안건만 Block 6 재계획으로 재개."""
    st.warning("공개 자료만으로 판단할 수 없는 안건이 있습니다. 아래 질문에 답해 주세요.")
    answers = {}
    for aid, question in state["pending_human_questions"].items():
        answers[aid] = st.text_area(f"{aid} · {question}", key=f"qa_{aid}@{_widget_ns(cfg, state)}")
    no_llm = not st.session_state.get("can_analyze", False)  # 답변하면 그 안건을 다시 조사한다
    locked = _cannot_save() or no_llm
    if no_llm:
        st.caption("실제 LLM이 연결되지 않아 답변을 제출할 수 없습니다. 질문은 그대로 남습니다.")
    if _cannot_save():
        st.caption(":orange[담당자(열람자 제외)를 정해야 답변을 제출할 수 있습니다.]")
    if st.button(
        "답변 제출",
        disabled=locked or not all(a.strip() for a in answers.values()),
    ):
        resume = {aid: ans.strip() for aid, ans in answers.items()}
        try:
            with st.spinner("답변을 반영해 안건을 다시 조사하고 있습니다. 몇 분 걸릴 수 있습니다."):
                st.session_state.state = graph.invoke(Command(resume=resume), config=cfg)
        except Exception as exc:  # noqa: BLE001  AI·저장소 오류를 한국어로 알린다
            st.error(f"답변을 반영하지 못했습니다. {friendly_error(exc)}")
            return
        st.rerun()


def main() -> None:
    st.set_page_config(
        page_title="KIC 의결권 검토", page_icon=":material/how_to_vote:", layout="wide"
    )
    st.logo(ASSETS / "kic_logo.svg", size="large")
    st.markdown(CSS, unsafe_allow_html=True)
    graph, _ = get_graph()
    with st.sidebar:
        page = st.radio(
            "메뉴",
            options=list(PAGES),
            format_func=PAGES.get,
            key="nav",
            label_visibility="collapsed",
            on_change=_close_run,  # 메뉴를 바꾸면 보던 주총을 닫고 그 화면을 연다
        )
        if llm_mode() == "mock":
            st.divider()
            _sample_sidebar(graph)
        st.divider()
        st.session_state.reviewer_name = _reviewer_sidebar()
        st.caption("투표는 이 화면에서 제출되지 않습니다. 결재 요약과 투표 지시 파일만 만듭니다.")
    state = st.session_state.state
    if state:
        _save_progress(state)
        _render_state(graph, st.session_state.thread_cfg, state)
    elif page == "history":
        _render_history(graph)
    elif page == "precedents":
        _render_precedents(graph)
    elif page == "audit":
        _render_audit()
    else:
        _render_inbox(graph)


@st.cache_resource(max_entries=1)
def _load_saved(stamp: tuple) -> list[SavedMeeting]:
    """저장된 분석 목록. stamp(파일·수정 시각)가 바뀔 때만 다시 읽는다."""
    return saved_meetings()


def _saved() -> list[SavedMeeting]:
    if llm_mode() == "mock":  # 개발·테스트 모드에는 실제 결과를 섞지 않는다
        return []
    paths = [p for d in (cache_dir(), BUNDLED_CACHE_DIR) for p in list_caches(d)]
    return _load_saved(tuple((str(p), p.stat().st_mtime_ns) for p in paths))


def _runs() -> list[RunRecord]:
    """화면에 보이는 실행. Mock LLM으로 돌린 기록은 개발 모드에서만 보인다 (#260)."""
    records = st.session_state.runs.list_runs()
    return records if llm_mode() == "mock" else [r for r in records if r.llm != "mock"]


def _open_saved(graph, saved: SavedMeeting) -> None:
    """저장된 분석을 새 실행으로 이어받아 승인 화면을 연다 (분석을 다시 하지 않는다)."""
    try:
        # 다른 창에서 먼저 열었으면 그 실행을 연다 (같은 주총의 결정이 두 실행으로 갈리지 않게)
        for r in _runs():
            if is_stale_adoption(r, [saved]):
                continue  # 번들이 새로 바뀌었다: 새 번들로 연다
            if r.meeting_id == saved.record.meeting_id and not r.error and r.agenda_total:
                _open_run(graph, r)
                return
        state, _ = load_cache(saved.path)
        if state["meeting"].prior_kic_votes:  # 작년 KIC 투표도 선례 화면에서 보이게
            st.session_state.memory.seed_precedents(state["meeting"].prior_kic_votes)
        record, state = adopt_saved_state(
            graph,
            st.session_state.runs,
            state,
            meeting_ref=saved.record.meeting_ref,
            source="saved",
            llm=saved.record.llm,
            rules_version=RuleEngine().rules_version,
        )
        st.session_state.memory.append_audit_log(
            AuditLogEntry(
                meeting_id=record.meeting_id,
                block="저장된 분석",
                event="adopt",
                detail={"file": saved.path.name, "thread_id": record.thread_id},
            )
        )
    except Exception as exc:  # noqa: BLE001  파일·저장소 어느 오류든 한국어로 알린다
        st.session_state.open_error = f"저장된 분석을 열지 못했습니다. {friendly_error(exc)}"
        return
    st.session_state.run = record
    st.session_state.thread_cfg = run_config(record.thread_id)
    st.session_state.state = state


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


def _open_from_history(graph, record: RunRecord, agenda_id: str | None = None) -> None:
    """이력·선례에서 그 주총의 그 안건으로 이동 (버튼 콜백)."""
    try:
        if _open_run(graph, record):
            st.session_state.focus_agenda = agenda_id
    except Exception as exc:  # noqa: BLE001  콜백 오류는 화면 위 안내로 보인다
        st.session_state.open_error = f"이 주총을 열지 못했습니다. {friendly_error(exc)}"


def _page_head(title: str, text: str) -> None:
    st.title(title, anchor=False)
    st.caption(text)
    if err := st.session_state.pop("open_error", None):
        st.error(err)


def _decided_runs(graph) -> list[tuple[RunRecord, dict]]:
    """결정이 하나라도 있는 주총과 그 상태. 주총마다 가장 최근 실행 하나.

    체크포인트는 실행·진행이 바뀔 때만 다시 읽는다.
    """
    latest: dict[str, RunRecord] = {}
    for r in _runs():  # 최근 실행부터
        if r.decided and not r.error and r.meeting_id:
            latest.setdefault(r.meeting_id, r)
    key = tuple((r.thread_id, r.decided, r.updated_at) for r in latest.values())
    if st.session_state.get("decided_key") != key:
        st.session_state.decided_runs = [
            (r, state) for r in latest.values() if (state := resume_state(graph, r))
        ]
        st.session_state.decided_key = key
    return st.session_state.decided_runs


def _render_history(graph) -> None:
    """결정 이력 (#184, #260): 주총별로 저장한 결정. 안건을 누르면 그 안건으로 돌아가 고친다."""
    _page_head(
        "결정 이력",
        "안건을 누르면 그 안건으로 돌아가 결정을 고칠 수 있습니다. 고치기 전 결정도 남습니다.",
    )
    runs = _decided_runs(graph)
    if not runs:
        st.info("아직 저장한 결정이 없습니다. 처리할 주총에서 주총을 열어 결정해 주세요.")
        st.button("처리할 주총으로", icon=":material/inbox:", on_click=_go_inbox)
        return
    logs = st.session_state.memory.list_audit_logs()
    for n, (record, state) in enumerate(runs):
        status = "처리 완료" if record.finished else f"진행 중 {record.progress}"
        with st.expander(
            f"**{_md(record.company_name or record.meeting_ref)}** ({record.ticker or '-'})"
            f"&emsp;주총 {record.meeting_date or '-'}&emsp;{status}",
            expanded=n == 0,
        ):
            items = decided_agendas(record, state, logs)
            for item in sorted(items, key=lambda d: proposal_key(d.result.agenda.proposal_number)):
                _history_row(graph, record, item)


def _history_row(graph, record: RunRecord, item) -> None:
    res, dec = item.result, item.decision
    vote = dec.final_vote or res.selected_draft.recommended_vote
    tier = int(dec.final_tier or res.final_tier)
    key = f"{record.thread_id}_{item.agenda_id}"
    with st.container(key=f"row_{_css_key(key)}"):
        cols = st.columns([4.2, 0.9, 1.3, 2, 1.1], vertical_alignment="center")
        with cols[0]:
            _cell(f"{res.agenda.proposal_number}. {display_title(res.agenda.title)}", dec.rationale)
        with cols[1]:
            _cell(_vote_ko(vote), cls=f"val vote {getattr(vote, 'value', vote)}")
        cols[2].html(f'<span class="tier t{tier}">{TIER_NAME[tier]}</span>')
        with cols[3]:
            who = dec.reviewer + (f", {dec.second_reviewer}" if dec.second_reviewer else "")
            changed = f" (수정 {len(item.previous)}회)" if item.previous else ""
            _cell(who, _when(item.saved_at) + changed)
        cols[4].button(
            "수정",
            icon=":material/edit:",
            key=f"edit_{key}",
            width="stretch",
            on_click=_open_from_history,
            args=(graph, record, item.agenda_id),
        )


def _render_precedents(graph) -> None:
    """선례 (#184, 읽기 전용): 작년 KIC 투표와 사유를 쓴 승인."""
    _page_head("선례", "작년 KIC 투표 기록과, 담당자가 사유를 써서 승인한 결정입니다.")
    records = _runs()
    status = st.selectbox(
        "상태",
        options=[None, *STATUS_KO],
        format_func=lambda v: "전체" if v is None else STATUS_KO[v],
        key="prec_status",
        width=240,
    )
    by_thread = {r.thread_id: r for r in records}
    openable = [r for r in records if not r.error and r.agenda_total]
    # 다시 그릴 때마다 모든 체크포인트를 읽지 않게, 실행 목록·진행이 바뀔 때만 다시 계산
    cache_key = tuple((r.thread_id, r.decided, r.finished) for r in openable)
    if st.session_state.get("cited_key") != cache_key:
        st.session_state.cited = precedent_citations((r, resume_state(graph, r)) for r in openable)
        st.session_state.cited_key = cache_key
    cited = st.session_state.cited
    precedents = all_precedents(st.session_state.memory, status)
    if not precedents:
        st.info("해당하는 선례가 없습니다. 주총을 열거나 승인하면 여기에 쌓입니다.")
    for prec in precedents:
        kind = AGENDA_TYPE_KO.get(prec.agenda_type.value, prec.agenda_type.value)
        title = f"{prec.company_name} {prec.year}년 {kind}, {_vote_ko(prec.vote)}"
        if not prec.rationale.strip():  # 사유 없는 기록은 선례로 확정되지 않는다
            title += f" · {NO_REASON_TITLE}"
        trace = f"{prec.precedent_id} (규칙 {', '.join(prec.rule_ids) or '없음'})"
        with st.expander(f"{_md(title)} :gray-background[{STATUS_KO[prec.status]}]"):
            st.text(prec.rationale or NO_REASON_TITLE)
            st.caption("기록 번호 (추적용)", help=trace)
            for i, c in enumerate(cited.get(prec.precedent_id, [])):
                st.button(
                    f"이 선례를 인용한 안건 열기: {c.company} {c.agenda_id}",
                    key=f"cite_{prec.precedent_id}_{i}",
                    on_click=_open_from_history,
                    args=(graph, by_thread[c.thread_id], c.agenda_id),
                )


def _render_audit() -> None:
    """감사 로그 (#184, 읽기 전용)."""
    _page_head("감사 로그", "분석과 결정이 남긴 기록입니다. 고치거나 지울 수 없습니다.")
    companies = {r.meeting_id: r.company_name or r.meeting_ref for r in _runs() if r.meeting_id}
    logs = [e for e in st.session_state.memory.list_audit_logs() if e.meeting_id in companies]
    meeting = st.selectbox(
        "주총",
        options=[None, *companies],
        format_func=lambda m: "전체" if m is None else companies[m],
        key="audit_meeting",
        width=320,
    )
    views = st.checkbox("열람 기록 포함", value=False, key="audit_views")
    every = [e for e in logs if meeting is None or e.meeting_id == meeting]
    entries = hide_view_events(every, views)
    if not entries:
        st.info("열람 기록만 있습니다." if every else "아직 남은 기록이 없습니다.")
        return
    st.dataframe(
        [
            {
                "시각": _when(e.timestamp),
                "회사": companies[e.meeting_id],
                "안건": e.agenda_id or "",
                "단계": audit_stage(e.block),
                "이벤트": audit_event(e.event),
                "담당자": str(e.detail.get("reviewer") or ""),
                "사유": str(e.detail.get("rationale") or ""),
            }
            for e in reversed(entries)
        ],
        hide_index=True,
        width="stretch",
        height=min(560, 38 + 35 * len(entries)),
    )


def _go_inbox() -> None:
    st.session_state.nav = "inbox"


def _close_run() -> None:
    st.session_state.focus_agenda = None
    st.session_state.run = None
    st.session_state.thread_cfg = None
    st.session_state.state = None


def _render_inbox(graph) -> None:
    """처리할 주총 (#182, #260): 아직 처리하지 않은 주총. 줄을 누르면 분석 결과와 승인 화면."""
    head, action = st.columns([5, 1.2], vertical_alignment="bottom")
    with head:
        _page_head(
            "처리할 주총",
            "아직 처리하지 않은 주총입니다. 주총일이 가까운 회사부터 보여 줍니다.",
        )
    with action.popover("새 주총 분석", icon=":material/add:", width="stretch"):
        _new_meeting()
    _running_jobs()
    _render_queue()

    all_saved = _saved()
    runs = [r for r in _runs() if not is_stale_adoption(r, all_saved)]
    started = {r.meeting_id for r in runs if not r.error and r.agenda_total}
    saved = {s.record.thread_id: s for s in all_saved if s.record.meeting_id not in started}
    latest = inbox([*runs, *(s.record for s in saved.values())])
    failed = [r for r in latest if r.error]
    todo = [r for r in latest if not r.error and not r.finished]
    if todo:
        order = st.selectbox(
            "정렬",
            options=list(SORT_OPTIONS),
            format_func=SORT_OPTIONS.get,
            key="inbox_sort",
            width=240,
        )
        todo = sort_inbox(todo, order, datetime.now(KST).date())
    if not todo:
        st.info(
            "모든 주총을 처리했습니다. 저장한 결정은 결정 이력에서 볼 수 있습니다."
            if any(r.finished for r in latest)
            else "처리할 주총이 없습니다. 새 위임장을 분석하면 여기에 뜹니다."
        )
    for r in todo:
        with st.container(key=f"row_{_css_key(r.thread_id)}"):
            cols = st.columns([3, 1.4, 1.3, 3.3, 1.2, 1.3], vertical_alignment="center")
            with cols[0]:
                _cell(r.company_name or r.meeting_ref, r.ticker or "", cls="co")
            with cols[1]:
                _cell(r.meeting_date or "미확인", "주총일")
                st.html(badge_html(r.meeting_date, kst_date(datetime.now(UTC))))
            with cols[2]:
                bps, period = display_weight(
                    r.holding_weight_bps, ticker=r.ticker, meeting_date=r.meeting_date
                )
                _cell(_short_weight(bps), "13F 비중", tip=f"{period} 13F 기준" if period else "")
            cols[3].html(_tier_chips(r.tier_counts))
            with cols[4]:
                _cell(r.progress, "결정한 안건")
            if cols[5].button(
                "이어서 검토" if r.decided else "검토하기",
                key=f"open_{r.thread_id}",
                width="stretch",
            ):
                if r.thread_id in saved:
                    _open_saved(graph, saved[r.thread_id])
                else:
                    _open_run(graph, r)
                st.rerun()
    if failed:
        with st.expander(f"분석 실패 {len(failed)}건"):
            for r in failed:
                st.text(f"{r.company_name or r.meeting_ref}: {friendly_stored(r.error)}")


def _sample_sidebar(graph) -> None:
    """개발·테스트 모드(KIC_APP_LLM=mock)에서만: 가상 회사 A·B를 Mock LLM으로 분석한다."""
    st.caption("개발 모드: 가상 회사 + Mock LLM")
    sample = st.selectbox(
        "샘플 주총",
        options=["acorp", "bcorp"],
        format_func={"acorp": "A사 (AlphaTech Corp)", "bcorp": "B사 (BetaSemi Inc)"}.get,
    )
    if st.button("주총 분석 시작", type="primary"):
        record, state = start_run(
            graph,
            st.session_state.runs,
            meeting_ref=sample,
            user_goal="이번 주 마감 주총의 반대 후보와 근거를 정리해줘",
            source="sample",
            llm="mock",
            rules_version=RuleEngine().rules_version,
            meter=st.session_state.get("meter"),
        )
        st.session_state.focus_agenda = None
        st.session_state.run = record
        st.session_state.thread_cfg = run_config(record.thread_id)
        st.session_state.state = state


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
    cols = st.columns(4, vertical_alignment="center")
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
        tier, done = int(r.final_tier), aid in decided
        tip = f"{TIER_NAME[tier]}{' · 저장 완료' if done else ''}"
        number = ("✓ " if done else "") + html.escape(r.agenda.proposal_number)
        cls = f"t{tier}{' done' if done else ''}"
        jumps.append(
            f'<a href="#{anchor_id(aid)}" target="_self" class="{cls}" title="{tip}">{number}</a>'
        )
    if jumps:
        st.markdown(f'<div class="jump">{"".join(jumps)}</div>', unsafe_allow_html=True)
    else:
        st.info("이 보기에 해당하는 안건이 없습니다.")
    return view


def _save_decision(graph, cfg, shown: HumanDecision | None, decision: HumanDecision) -> str | None:
    """결정 저장. 저장하지 못했으면 담당자에게 보일 이유를 돌려준다.

    화면의 state는 다른 창에서 바뀌었을 수 있어 체크포인트를 다시 읽고 판단한다. 끝난 주총이면
    그 안건만 고치고 결재 요약·투표 지시를 다시 만든다.
    """
    aid = decision.agenda_id
    try:
        snapshot = graph.get_state(cfg)
        if snapshot.next == ("generate_deliverable",):  # 지난 저장이 산출물 단계에서 멈춘 경우
            graph.invoke(None, config=cfg)
            snapshot = graph.get_state(cfg)
        latest = dict(snapshot.values)
        if (latest.get("human_decisions") or {}).get(aid) != shown:
            st.session_state.state = latest
            return (
                "다른 창에서 이 안건의 결정이 바뀌어 저장하지 않았습니다. 최신 결정을 불러왔습니다."
            )
        if is_finished(latest):
            out = revise_decision(graph, st.session_state.memory, st.session_state.run, decision)
        else:
            out = graph.invoke(Command(resume=[decision.model_dump()]), config=cfg)
    except Exception as exc:  # noqa: BLE001  저장소 오류 등을 숨기지 않고 알린다
        return f"결정을 저장하지 못했습니다. {friendly_error(exc)}"
    st.session_state.state = out
    if (out.get("human_decisions") or {}).get(aid) != decision:
        return "결정이 저장되지 않았습니다. 목록에서 주총을 다시 열어 확인해 주세요."
    if is_finished(out):
        if run := st.session_state.run:
            st.session_state.run = record_progress(st.session_state.runs, run, out)
        _save_vote_records(out)  # 안건 하나만 열어 고쳐도 행사 기록에 남긴다
    return None


def _show_all() -> None:
    st.session_state.focus_agenda = None


def _render_links(state, agendas: dict) -> None:
    """안건 연계 점검 (Block 11)."""
    syn = state.get("synthesis")
    if not syn or not syn.issues:
        return
    with st.expander(f"안건 연계 점검 {len(syn.issues)}건", icon=":material/link:"):
        for issue in syn.issues:
            st.markdown(f"**{_md(link_sentence(issue.related_agenda_ids, agendas))}**")
            st.caption(_md(plain_text(korean(issue.description), agendas)))


def _render_state(graph, cfg, state) -> None:
    if st.button("목록으로", icon=":material/arrow_back:", type="tertiary", key="back_to_inbox"):
        _close_run()
        st.rerun()

    meeting = state["meeting"]
    if state.get("pending_human_questions"):
        _render_questions(graph, cfg, state)
        return
    st.title(f"{meeting.company_name} ({meeting.ticker})", anchor=False)
    bps, period = display_weight(
        meeting.kic_holding_weight_bps, cik=meeting.cik, meeting_date=meeting.meeting_date
    )
    st.caption(
        f"주총 {meeting.meeting_date or '미확인'}&emsp;"
        f"13F 비중 {_short_weight(bps)}{f' ({period} 13F 기준)' if period else ''}&emsp;"
        "최종 결정과 Tier는 담당자가 정합니다."
    )
    if is_fictional_sample(meeting):
        st.caption("가상 샘플 회사입니다. SEC에 원문이 없어 원문 위치에는 링크를 걸지 않습니다.")
    render_meeting_summary(state, st.session_state.get("run"))  # Agent가 한 일 요약 (#35)

    # 안건 번호 순서(1A → 1B → 2 → 3). Tier는 나누는 기준이 아니라 카드 머리의 배지다 (#206)
    results = order_results(state["agenda_results"].values())
    decided = state.get("human_decisions") or {}
    ns = _widget_ns(cfg, state)
    agendas = {r.agenda.agenda_id: r.agenda for r in results}  # 안건 ID → '안건 2(…)' 문구용
    finished = is_finished(state)
    focus = st.session_state.get("focus_agenda")
    if focus in agendas:  # 이력·선례에서 온 안건 하나만 (#260)
        results = [r for r in results if r.agenda.agenda_id == focus]
        _keep_card_inputs(ns)
        view = "all"
        st.button("이 주총의 전체 안건 보기", icon=":material/list:", on_click=_show_all)
    else:
        focus = None
        if finished:
            _render_deliverable(state)
        else:
            _render_preview(state, agendas)
        with st.container(key="panel_summary"):
            view = _render_summary(results, decided, ns)
        _render_links(state, agendas)

    reviewer = st.session_state.get("reviewer_name")
    no_reviewer = _cannot_save()
    if reviewer is None:
        st.warning("담당자를 정해야 결정·재조사를 저장할 수 있습니다 (왼쪽 아래 담당자).")
    elif no_reviewer:  # 열람자는 보기만 한다 (#190): 저장 버튼을 모두 잠근다
        st.warning(f"{reviewer}님은 열람자라 결정·재조사를 저장할 수 없습니다.")
    if problem := st.session_state.pop("save_error", None):
        st.error(problem)

    for res in results:
        aid = res.agenda.agenda_id
        if not visible(res, view, aid in decided):
            continue
        st.markdown(f'<div class="anchor" id="{anchor_id(aid)}"></div>', unsafe_allow_html=True)
        # 저장 상태는 모든 카드에 붙인다 (다시 저장하면 그 안건 결정을 고쳐 쓴다)
        if aid in decided:
            vote = decided[aid].final_vote or res.selected_draft.recommended_vote
            badges = [f":green-background[저장 완료 · {_vote_ko(vote)}]"]
        else:
            badges = [":gray[미저장]"]
        if res.differs_from_agency:
            badges.append(":violet[대행사 권고와 다름]")
        if res.tier3_audit_sampled:
            badges.append(":gray[표본 검사 대상]")

        with st.expander(
            f"{TIER_TAG[int(res.final_tier)]} 안건 {res.agenda.proposal_number}. "
            f"{_md(display_title(res.agenda.title))}&emsp;"
            + (
                "Agent :orange[**판단 보류**]&emsp;"
                if res.judgment_deferred
                else f"Agent 초안 **{_vote_ko(res.selected_draft.recommended_vote)}**&emsp;"
            )
            + " ".join(badges),
            expanded=bool(focus) or res.final_tier == Tier.TIER_1,
        ):
            # ① 권고 비교 ② 초록 ③ 핵심 판단·수치 ④ 찬반 근거·원문 | 오른쪽: 담당자 결정
            wid = f"{aid}@{ns}"  # 주총·실행마다 다른 위젯 키 (같은 AG-xx 값이 새지 않게)
            col1, col2 = st.columns([3, 2], gap="large")
            with col1:
                _render_card_head(res, agendas)
                _render_abstract(res, wid)
                _render_key_numbers(meeting, res)
                _render_arguments(meeting, res)
                render_agent_trace(res, agendas)  # 계획·조사·감사·재계획 (#35)
            with col2, st.container(key=f"decide_{_css_key(wid)}"):
                _render_decision(graph, cfg, state, res, wid)


def _has_lesson(state, res) -> bool:
    """이 안건에서 나온 교훈이 저장소에 있는지 (저장된 분석은 교훈 본문이 없을 수 있다)."""
    ids = set((state.get("meeting_lesson_ids_by_agenda") or {}).get(res.agenda.agenda_id, []))
    memory = st.session_state.get("memory")
    if not ids or memory is None:
        return False
    stored = memory.query_lessons(res.agenda.agenda_type, only_confirmed=False)
    return any(lesson.lesson_id in ids for lesson in stored)


def _render_decision(graph, cfg, state, res, wid: str) -> None:
    """담당자 결정. 이미 저장한 안건이면 저장한 값으로 채워 두고 고칠 수 있게 한다 (#260)."""
    aid, draft = res.agenda.agenda_id, res.selected_draft
    old: HumanDecision | None = (state.get("human_decisions") or {}).get(aid)
    reviewer, no_reviewer = st.session_state.get("reviewer_name"), _cannot_save()
    dual, finished = dual_approval_enabled(), is_finished(state)

    st.markdown("**담당자 결정**")
    # 판단 보류 안건은 Agent 표를 미리 골라 두지 않는다: 담당자가 직접 고른다
    blank = res.judgment_deferred and not (old and old.final_vote)
    vote_choice = st.selectbox(
        "최종 결정",
        options=[v.value for v in VoteChoice],
        format_func=_vote_ko,
        placeholder="선택하세요",
        key=_seed(
            f"vote_{wid}",
            None if blank else ((old and old.final_vote) or draft.recommended_vote).value,
        ),
    )
    tier_override = st.selectbox(
        "최종 Tier (담당자가 정합니다)",
        options=[1, 2, 3],
        format_func=lambda t: f"Tier {t} · {TIER_NAME[t]}",
        key=_seed(f"tier_{wid}", int((old and old.final_tier) or res.final_tier)),
    )
    rationale = st.text_area(
        f"결정 사유 (필수, {MIN_REASON_LEN}자 이상)",
        key=_seed(f"rat_{wid}", old.rationale if old else ""),
        placeholder=reason_placeholder(korean(draft.summary)),
        help="사유가 있는 결정만 선례로 남습니다.",
    )
    # 2인 결재 (#190): Agent·담당자 Tier 중 위험한 쪽이 Tier 1이면 2차 승인자 필요
    second = None
    # 앞 결정이 Tier 1이었으면 낮춰 고칠 때도 2차 승인을 받는다
    old_tier = int((old and old.final_tier) or res.final_tier)
    check_tier = min(int(res.final_tier), int(tier_override), old_tier)
    if needs_second_approval(check_tier, HumanAction.APPROVE, enabled=dual):
        picks = second_approver_options(os.environ.get(REVIEWERS_ENV), reviewer or "")
        if not picks:
            st.error(
                f"2차 승인자로 고를 사람이 없습니다. {REVIEWERS_ENV}에 승인자를 "
                "2명 이상 지정하세요 (예: 김영건:approver,박승호:approver)."
            )
        # 고칠 때는 2차 승인을 다시 받는다: 앞 결정의 승인자를 채워 두지 않는다
        second = st.selectbox(
            "2차 승인자 (Tier 1 안건, 작성자와 다른 승인자)",
            options=[None, *picks],
            format_func=lambda n: "선택하세요" if n is None else n,
            key=f"second_{_css_key(old.decided_at)}_{wid}" if old else f"second_{wid}",
        )
    action_area = st.container()  # 승인 버튼은 사유 바로 아래에 둔다
    can_rerun = st.session_state.get("can_analyze", False) and not finished
    why_locked = (
        "승인이 끝난 주총은 다시 조사할 수 없습니다."
        if finished
        else "실제 LLM이 연결되지 않아 다시 조사할 수 없습니다."
    )
    with st.popover("추가 옵션", icon=":material/tune:", width="stretch"):
        engagement = st.checkbox(
            "관여 대상으로 등록 (찬성하더라도 회사와 대화)",
            key=_seed(
                f"eng_{wid}",
                draft.engagement_flag
                if old is None or old.engagement_flag is None
                else old.engagement_flag,
            ),
        )
        has_lesson = _has_lesson(state, res)
        confirm_lessons = st.checkbox(
            "이번에 찾은 교훈을 다음 회사 분석에 반영",
            key=_seed(f"les_{wid}", bool(old and old.confirm_lessons)),
            disabled=not has_lesson,
            help=None if has_lesson else "이 안건에서 저장된 교훈이 없습니다.",
        )
        exclude_prec = st.checkbox(
            "이 판단을 선례로 쓰지 않음",
            key=_seed(f"exc_{wid}", bool(old and old.exclude_from_precedent)),
        )
        sample_err = False
        if res.final_tier == Tier.TIER_3:
            sample_err = st.checkbox(
                "표본 검사에서 오류 발견 (같은 유형을 Tier 2로 올림)",
                key=_seed(f"err_{wid}", bool(old and old.tier3_sample_error_found)),
            )

    with st.popover(
        "이 안건만 다시 조사",
        icon=":material/search:",
        width="stretch",
        disabled=not can_rerun,
        help=None if can_rerun else why_locked,
    ):
        follow_up = st.text_input(
            "무엇을 더 확인할까요? (이 안건만 계획부터 다시 조사)", key=f"instr_{wid}"
        )
        if st.button(
            "해당 안건만 재조사", key=f"reinv_{wid}", disabled=not can_rerun or no_reviewer
        ):
            again = HumanDecision(
                agenda_id=aid,
                reviewer=reviewer,
                action=HumanAction.REQUEST_REINVESTIGATION,
                follow_up_instruction=follow_up or "추가 근거 확인",
            )
            try:
                with st.spinner("이 안건을 다시 조사하고 있습니다. 몇 분 걸릴 수 있습니다."):
                    st.session_state.state = graph.invoke(
                        Command(resume=[again.model_dump()]), config=cfg
                    )
            except Exception as exc:  # noqa: BLE001  AI·저장소 오류를 한국어로 알린다
                st.session_state.save_error = f"재조사하지 못했습니다. {friendly_error(exc)}"
            st.rerun()

    with action_area:
        try:
            reason = validate_approval(HumanAction.APPROVE, rationale)
            checked = validate_second_approver(
                reviewer or "", second, check_tier, HumanAction.APPROVE, enabled=dual
            )
            reason_error = None
        except ApprovalError as exc:
            reason, checked, reason_error = rationale.strip(), second, str(exc)
        if vote_choice is None:
            reason_error = "판단을 보류한 안건입니다. 최종 결정을 골라 주세요."
            vote_choice = draft.recommended_vote.value  # 저장 버튼은 잠긴다
        changed = (
            VoteChoice(vote_choice) != draft.recommended_vote
            or Tier(tier_override) != res.final_tier
        )
        decision = HumanDecision(
            agenda_id=aid,
            reviewer=reviewer or "",
            action=HumanAction.OVERRIDE if changed else HumanAction.APPROVE,
            final_vote=VoteChoice(vote_choice),
            final_tier=Tier(tier_override),
            engagement_flag=engagement,
            rationale=reason,
            exclude_from_precedent=exclude_prec,
            confirm_lessons=confirm_lessons,
            tier3_sample_error_found=sample_err,
            second_reviewer=checked,
        )
        skip = {"decided_at", "reviewer", "second_reviewer", "action"}
        same = False
        if old:  # 예전 기록의 빈 칸은 초안 값과 같은 뜻이다
            filled = old.model_copy(
                update={
                    "final_vote": old.final_vote or draft.recommended_vote,
                    "final_tier": old.final_tier or res.final_tier,
                    "engagement_flag": draft.engagement_flag
                    if old.engagement_flag is None
                    else old.engagement_flag,
                }
            )
            same = filled.model_dump(exclude=skip) == decision.model_dump(exclude=skip) and (
                checked in (None, old.second_reviewer)  # 빠진 2차 승인자는 따로 더할 수 있다
            )
        ai_engage = draft.engagement_flag and (old is None or old.engagement_flag is None)
        options = {"관여 대상으로 등록": engagement, "교훈 반영": confirm_lessons}
        options |= {"선례로 쓰지 않음": exclude_prec, "표본 오류 발견": sample_err}
        if line := checked_options_line(options, ["관여 대상으로 등록"] if ai_engage else []):
            st.caption(line)
        if same:
            st.caption("저장한 결정입니다. 값을 바꾸면 고쳐서 저장할 수 있습니다.")
        elif reason_error:
            (st.error if rationale.strip() else st.caption)(reason_error)
        if st.button(
            "결정 수정 저장" if old else "이 결정 저장",
            key=f"approve_{wid}",
            type="primary",
            icon=":material/check:",
            width="stretch",
            disabled=no_reviewer or reason_error is not None or same,
        ):
            if problem := _save_decision(graph, cfg, old, decision):
                st.session_state.save_error = problem
            else:
                st.toast("결정을 저장했습니다.", icon=":material/check:")
            st.rerun()


def _render_preview(state, agendas: dict) -> None:
    """승인이 끝나기 전에도 결과물을 미리 본다 (#35). 최종 결재 요약은 _render_deliverable."""
    st.caption("모든 안건을 저장하면 결재 요약과 투표 지시 파일이 만들어집니다.")
    with st.expander("결재 요약 미리보기", icon=":material/preview:"):
        text = preview_summary_md(state, rules_version=RuleEngine().rules_version)
        st.markdown(_md(plain_text(text, agendas)))  # 화면만 안건 ID를 '안건 n'으로
        st.download_button(
            "미리보기 내려받기 (Markdown)",
            icon=":material/download:",
            data=text.encode("utf-8"),
            file_name=f"{state['meeting'].meeting_id}_summary_preview.md",
            mime="text/markdown",
            key="preview_download",
        )


def _render_deliverable(state) -> None:
    """승인이 끝난 주총의 결재 요약과 파일 (제출 아님)."""
    deliverable = state["deliverable"]
    with st.container(key="panel_deliverable"):
        st.success(
            "모든 안건을 승인했습니다. 결정을 고치면 아래 요약과 파일도 새로 만들어집니다.",
            icon=":material/task_alt:",
        )
        with st.expander("결재 요약 보기"):
            st.markdown(_md(deliverable.executive_summary_md))
        deadline = st.date_input(
            "내부 처리 기한 (선택, 담당자가 직접 입력하며 파일에만 적힘)",
            value=None,
            key=f"deadline_{deliverable.meeting_id}",
            width=320,
        )
        csv_text = render_vote_instruction_csv(
            deliverable,
            decisions=state.get("human_decisions") or {},
            internal_deadline=deadline.isoformat() if deadline else None,
        )
        records = _save_vote_records(state)
        col_md, col_csv, col_npx = st.columns(3)
        col_md.download_button(
            label="결재 요약 (Markdown)",
            icon=":material/download:",
            width="stretch",
            data=deliverable.executive_summary_md.encode("utf-8"),
            file_name=f"{deliverable.meeting_id}_summary.md",
            mime="text/markdown",
        )
        col_csv.download_button(
            label="투표 지시 (CSV)",
            icon=":material/download:",
            width="stretch",
            help="대행사 플랫폼 업로드용 파일입니다. 여기서 제출되지 않습니다.",
            data=csv_text.encode("utf-8-sig"),
            file_name=f"{deliverable.meeting_id}_voting_instructions.csv",
            mime="text/csv",
        )
        col_npx.download_button(
            label="행사 기록 (N-PX XML 초안)",
            icon=":material/download:",
            width="stretch",
            help="N-PX 형식 초안입니다. 여기서 제출되지 않습니다.",
            data=render_npx_xml(records).encode("utf-8"),
            file_name=f"{deliverable.meeting_id}_npx_draft.xml",
            mime="application/xml",
            disabled=not records,
        )
        st.caption(
            f"행사 기록 {len(records)}건을 남겼습니다. "
            "CUSIP·투표 주식 수처럼 원문에서 확인되지 않은 칸은 비워 둡니다."
        )


if __name__ == "__main__":
    main()
