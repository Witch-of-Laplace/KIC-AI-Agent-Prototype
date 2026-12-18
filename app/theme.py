"""화면 모양 (#260): KIC 남색 사이드바, 흰 패널, 단추·상태 표시.

참고한 공개 저장소의 방식만 따랐고 코드를 가져오지는 않았다:
- primer/css (MIT) SideNav: 고른 메뉴를 왼쪽 막대와 바탕색으로 표시
- tabler/tabler (MIT): 흰 패널 + 옅은 회색 바탕, 목록 줄 전체를 누르는 방식
- shadcn-ui/ui (MIT): 단추 세 단계(채움·테두리·글자)와 또렷한 초점 테두리
"""

NAVY = "#00114D"  # KIC 홈페이지의 남색

CSS = """
<style>
:root {
  --navy: #00114D; --ink: #141B2E; --muted: #5A6478; --line: #DCE1EA; --panel: #FFFFFF;
  --wash: #F3F5F9; --accent: #1746C7; --accent-dark: #10349A; --tint: #EEF3FF;
}
.stApp { background: var(--wash); }
[data-testid="stHeader"] { background: transparent; }
/* 배포판 오른쪽 위 Fork·GitHub 버튼(Community Cloud가 붙임)을 숨긴다 (#35) */
[data-testid="stToolbarActions"], [data-testid="stAppDeployButton"] { display: none; }
/* 사이드바를 접으면 흰 로고가 밝은 바탕에 놓인다: 로고 색을 바꾸지 않고 남색 바탕을 깐다 */
[data-testid="stHeader"] [data-testid="stHeaderLogo"], [data-testid="stHeader"] [data-testid="stLogo"] {
  background: var(--navy); border-radius: 6px; padding: 6px 10px; }
[data-testid="stMainBlockContainer"] { max-width: 1280px; padding-top: 2.6rem; }
h1 { font-size: 1.7rem !important; font-weight: 700 !important; letter-spacing: -0.02em;
     color: var(--ink); padding: 0 !important; }
h2, h3 { color: var(--ink); font-weight: 650 !important; letter-spacing: -0.01em; }
h3 { font-size: 1.12rem !important; }
[data-testid="stCaptionContainer"] { color: var(--muted); opacity: 1; }

/* 사이드바 */
[data-testid="stSidebar"] { background: var(--navy); border-right: 0; }
[data-testid="stSidebarHeader"] { padding: 1.6rem 1.25rem 1rem; height: auto; }
/* 접기 단추(오른쪽 32px)가 로고 글자에 겹치지 않게 로고를 조금 줄인다 (#35) */
[data-testid="stSidebarHeader"] img { height: 22px; max-width: 158px; }
[data-testid="stSidebar"] [data-testid="stCaptionContainer"], [data-testid="stSidebar"] [data-testid="stCaptionContainer"] p {
  color: #A9B6DA; }
[data-testid="stSidebar"] [data-testid="stRadio"], [data-testid="stSidebar"] [data-testid="stElementContainer"]:has([data-testid="stRadio"]) {
  width: 100%; }
[data-testid="stSidebar"] [data-testid="stRadioGroup"] { gap: 3px; width: 100%; }
[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div { width: 100%; }
[data-testid="stSidebar"] [data-testid="stRadioOption"] {
  width: 100%; margin: 0; padding: 10px 12px; border-radius: 0 6px 6px 0; border-left: 3px solid transparent;
  transition: background .12s; }
[data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:not([data-testid]) { display: none; }
[data-testid="stSidebar"] [data-testid="stRadioOption"] p { color: #C9D3EE; font-size: 1rem; }
[data-testid="stSidebar"] [data-testid="stRadioOption"] [role="img"] { margin-right: 6px; font-size: 1.2rem; }
[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover { background: rgba(255,255,255,.07); }
[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) {
  background: rgba(255,255,255,.14); border-left-color: #8FB0FF; }
[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) p { color: #FFFFFF; font-weight: 600; }
[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:focus-visible) {
  outline: 2px solid #8FB0FF; outline-offset: 1px; }

/* 패널 */
[class*="st-key-panel_"], [class*="st-key-row_"] {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 18px 22px; }
[data-testid="stExpander"] details { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; }
[data-testid="stExpander"] summary { padding: 14px 18px; }
[data-testid="stExpander"] summary p { font-size: 1.02rem; }
[data-testid="stExpander"] details[open] > summary { border-bottom: 1px solid var(--line); }
[class*="st-key-decide_"] {
  background: var(--wash); border: 1px solid var(--line); border-radius: 8px; padding: 16px 18px; }
[class*="st-key-decide_"] [data-testid="stSelectbox"] [role="group"],
[class*="st-key-decide_"] textarea { background: #FFF; }
/* 근거를 끝까지 읽는 동안 결정 칸이 따라온다 */
[data-testid="stColumn"]:has(> [data-testid="stVerticalBlock"] > [class*="st-key-decide_"]),
[data-testid="stColumn"]:has(> div > [data-testid="stVerticalBlock"] > [class*="st-key-decide_"]) { align-self: stretch; }
[class*="st-key-decide_"] { position: sticky; top: 64px; }
[class*="st-key-abstract_"] {
  background: var(--tint); border-left: 3px solid var(--accent); border-radius: 0 6px 6px 0; padding: 12px 16px; }
[class*="st-key-abstract_"] p { line-height: 1.65; }

/* 목록 줄: 줄 전체가 단추처럼 눌린다 */
[class*="st-key-row_"] { position: relative; padding: 14px 20px; transition: border-color .12s, background .12s; }
[class*="st-key-row_"]:hover { border-color: var(--accent); background: #FBFCFF; }
[class*="st-key-row_"] .stButton, [class*="st-key-row_"] .stButton button,
[class*="st-key-row_"] [data-testid="stColumn"], [class*="st-key-row_"] [data-testid="stElementContainer"],
[class*="st-key-row_"] [data-testid="stVerticalBlock"], [class*="st-key-row_"] [data-testid="stTooltipHoverTarget"] {
  position: static; }
[class*="st-key-row_"] .stButton button::after { content: ""; position: absolute; inset: 0; border-radius: 10px; }
.co { font-size: 1.08rem; font-weight: 650; color: var(--ink); line-height: 1.35; }
.sub { font-size: .86rem; color: var(--muted); }
.val { font-size: .98rem; color: var(--ink); font-variant-numeric: tabular-nums; }
[class*="st-key-row_"] .val { white-space: nowrap; }  /* 주총일 '2025-11-06'이 줄바꿈되지 않게 (#35) */
.dday { display: inline-block; margin-top: 3px; font-size: .74rem; font-weight: 600; padding: 1px 7px;
  border-radius: 4px; background: var(--tint); color: var(--accent-dark); white-space: nowrap; }
.dday.past { background: #E8EBF0; color: #5A6478; }
.tiers { display: flex; gap: 6px; flex-wrap: wrap; }
.tier { font-size: .84rem; font-weight: 600; padding: 3px 9px; border-radius: 5px; white-space: nowrap; }
.tier.t1 { background: #FFE3CF; color: #8A3800; } .tier.t2 { background: #DCE7FF; color: #10349A; }
.tier.t3 { background: #E8EBF0; color: #454D5E; } .tier.zero { opacity: .45; }
.vote { font-weight: 650; } .vote.for { color: #146C3A; } .vote.against { color: #B3261E; }

/* 단추: 채움(저장·시작) / 테두리(보조) / 글자(이동) */
.stButton button, .stDownloadButton button, [data-testid="stPopover"] button {
  min-height: 40px; border-radius: 7px; font-weight: 600; padding: 0 16px; box-shadow: none;
  transition: background .12s, border-color .12s; }
button[data-testid="stBaseButton-primary"] { background: var(--accent); border-color: var(--accent); }
button[data-testid="stBaseButton-primary"]:hover { background: var(--accent-dark); border-color: var(--accent-dark); }
button[data-testid="stBaseButton-primary"]:disabled { background: #D5DAE4; border-color: #D5DAE4; color: #6B7486; }
button[data-testid="stBaseButton-secondary"] { background: #FFF; border: 1px solid #C3CAD8; color: var(--ink); }
button[data-testid="stBaseButton-secondary"]:hover { border-color: var(--accent); color: var(--accent); background: var(--tint); }
button[data-testid="stBaseButton-tertiary"] { color: var(--accent); padding: 0 4px; }
.stButton button:focus-visible { outline: 3px solid #9DB8FF; outline-offset: 2px; }

/* 상단 수치·필터·빠른 이동 */
[data-testid="stMetricValue"] { font-size: 1.55rem; font-weight: 650; font-variant-numeric: tabular-nums; }
[data-testid="stMetricLabel"] p { color: var(--muted); }
.jump { display: flex; flex-wrap: wrap; gap: 6px; padding-bottom: 1rem; }
[data-testid="stElementContainer"]:has(.anchor) { margin-bottom: -1rem; }
.anchor { scroll-margin-top: 16px; }
.jump a { font-size: .86rem; font-weight: 600; color: var(--ink); text-decoration: none; background: #FFF;
  border: 1px solid #C3CAD8; border-radius: 6px; padding: 4px 10px; }
.jump a:hover { border-color: var(--accent); color: var(--accent); }
.jump a.t1 { background: #FFE3CF; border-color: #F0B98F; color: #8A3800; }
.jump a.t2 { background: #DCE7FF; border-color: #A9C0F2; color: #10349A; }
.jump a.t3 { background: #E8EBF0; border-color: #C3CAD8; color: #454D5E; }
.jump a.done { box-shadow: inset 0 -2px 0 #146C3A; }
/* 카드 머리 배지('미저장' 등)가 글자 중간에서 줄바뀌지 않게 */
[data-testid="stExpander"] summary p { word-break: keep-all; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
"""
