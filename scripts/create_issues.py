"""이슈 목록을 GitHub에 등록한다.

사용: python scripts/create_issues.py OWNER/REPO
필요: gh CLI 로그인. 라벨·마일스톤(W1~W4)·이슈를 만들고, 선행 이슈를 blocked by로 연결한다.
이미 같은 제목의 이슈가 있으면 다시 만들지 않는다.
"""

import json
import pathlib
import subprocess
import sys
import time

REPO = sys.argv[1]
ISSUES = json.loads((pathlib.Path(__file__).parent / "issues.json").read_text(encoding="utf-8"))
DUE = {
    "W1": ("2026-11-30", "세팅 + SEC 수집 (11/23~11/30)"),
    "W2": ("2026-12-07", "추출 + 실제 LLM 앞단 (12/1~12/7)"),
    "W3": ("2026-12-16", "LLM 뒷단·DB·화면 + 15곳 완주 → 12/16 동결"),
    "W4": ("2026-12-22", "평가 + 제출 (12/22 10:00 마감)"),
}
LABELS = {
    "담당:김영건": "1f6feb",
    "담당:박승호": "8250df",
    "담당:공동": "6e7781",
    "integration": "d93f0b",
}
FOLDERS = {
    "김영건": (
        "`tools/sec_ingest.py ingest/ engine/ tools/memory.py db/` (src/kic_proxy_agent 아래), `app/`"
    ),
    "박승호": "`graph/agenda_graph.py llm/ tools/retrieval.py` (src/kic_proxy_agent 아래), `eval/`",
    "공동": "`schemas.py graph/meeting_graph.py config/ data/samples/ tests/` + `integration` 라벨",
}


def gh(*args, data=None):
    cmd = ["gh", "api", *args]
    if data is not None:
        cmd += ["--input", "-"]
    r = subprocess.run(
        cmd, input=json.dumps(data) if data else None, capture_output=True, text=True, check=False
    )
    if r.returncode != 0:
        raise RuntimeError(r.stdout + r.stderr)
    return json.loads(r.stdout) if r.stdout.strip() else None


for name, color in LABELS.items():
    try:
        gh(f"repos/{REPO}/labels", "-X", "POST", data={"name": name, "color": color})
    except RuntimeError as e:
        if "already_exists" not in str(e):
            raise

milestones = {
    m["title"]: m["number"] for m in gh(f"repos/{REPO}/milestones?state=all&per_page=100")
}
for w, (due, desc) in DUE.items():
    if w not in milestones:
        m = gh(
            f"repos/{REPO}/milestones",
            "-X",
            "POST",
            data={"title": w, "due_on": f"{due}T14:59:59Z", "description": desc},
        )  # KST 23:59
        milestones[w] = m["number"]

existing = {}
page = 1
while True:
    batch = gh(f"repos/{REPO}/issues?state=all&per_page=100&page={page}")
    if not batch:
        break
    for i in batch:
        existing[i["title"]] = i
    page += 1

created = {}
for it in ISSUES:
    title = it["t"]
    if title in existing:
        created[it["key"]] = existing[title]
        continue
    deps = ", ".join(f"[{d}]" for d in it["d"]) or "없음"
    todo = "".join(f"- [ ] {t}\n" for t in it.get("todo", []))
    body = (
        f"**담당:** {it['o']} · **주차:** {it['w']} · **선행(계획 키):** {deps}\n\n"
        + (f"## 할 일\n{todo}\n" if todo else "")
        + f"## 완료 기준 (명령으로 확인)\n- [ ] {it['c']}\n\n"
        f"## 폴더\n{FOLDERS[it['o']]}\n\n"
        "## 하지 말 것\n- 담당 폴더 밖 수정 (통합 작업은 `integration` 라벨)\n"
        "- schemas.py 이름 변경·삭제 (Optional 필드·새 모델 추가는 가능)\n\n"
        "## AI에게 맡기는 법\n"
        "`gh issue view <이 번호>`와 AGENTS.md·docs/decisions.md 읽고 계획만 먼저 보여 줘"
        " → (확인) → 구현하고 완료 기준 명령까지 돌려 줘\n\n"
        "_브랜치는 `feat/<이 이슈의 GitHub 번호>-<짧은이름>`_"
    )
    issue = gh(
        f"repos/{REPO}/issues",
        "-X",
        "POST",
        data={
            "title": title,
            "body": body,
            "labels": [f"담당:{it['o']}"],
            "milestone": milestones[it["w"]],
        },
    )
    created[it["key"]] = issue
    time.sleep(1)  # secondary rate limit 방지
    print(f"#{issue['number']} {title}")

failed = []
for it in ISSUES:
    for d in it["d"]:
        try:
            gh(
                f"repos/{REPO}/issues/{created[it['key']]['number']}/dependencies/blocked_by",
                "-X",
                "POST",
                data={"issue_id": created[d]["id"]},
            )
        except RuntimeError as e:
            if "already" not in str(e).lower():
                failed.append((it["key"], d, str(e)[:120]))
        time.sleep(1)

print(f"\n이슈 {len(created)}개 준비 완료")
if failed:
    print(f"blocked by 연결 실패 {len(failed)}건 (본문 '선행' 칸에는 적혀 있음):")
    for f in failed[:5]:
        print(" ", f)

mapping = {it["key"]: created[it["key"]]["number"] for it in ISSUES}
(pathlib.Path(__file__).parent / "issue_map.json").write_text(
    json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8"
)
print("계획 번호 → GitHub 번호: scripts/issue_map.json")
