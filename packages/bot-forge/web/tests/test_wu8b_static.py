"""WU8b 靜態掃描（離線）：看板與主 CEO 入口新增的程式碼仍符合頁面的安全規則。"""
from __future__ import annotations

import re

from test_web_static import script_text, strip_comments, text


def section(js, start, end):
    return js[js.index(start):js.index(end)]


def test_no_markup_apis_eval_or_external_urls_in_the_new_code():
    js = strip_comments(script_text())
    for pat in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\(", r"new\s+Function",
                r"DOMParser", r"createContextualFragment", r"\.srcdoc"):
        assert not re.search(pat, js), pat
    t = text()
    assert not re.search(r"https?://", t, re.I)
    assert not re.search(r"(?<![:\w])//[\w.-]+\.[a-z]{2,}", t, re.I)
    for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert word not in t


def test_svg_namespace_is_built_not_written_as_a_url_and_svg_nodes_use_attributes_only():
    js = script_text()
    assert "['http:', '', 'www.w3.org', '2000', 'svg'].join('/')" in js
    body = section(js, "function svgNode", "function buildTree")
    assert "createElementNS(SVG_NS" in body and "setAttribute" in body and ".className" not in body


def test_run_verbs_are_called_only_after_a_confirm_dialog():
    js = script_text()
    start = section(js, "async function confirmAndStartRun", "function renderChief")
    assert start.index("await modal(") < start.index("api('run-start'")
    assert "body.confirm = 'RUN'" in start
    assert js.count("api('run-start'") == 1
    ctl = section(js, "async function controlRun", "function addTargets")
    assert ctl.count("await modal(") == 1 and ctl.index("await modal(") < ctl.index("api('run-control'")
    add = js[js.index("async function openAdd"):]
    add = add[:add.index("// ==== SECTION: ATTACH")]
    assert add.index("await modal(") < add.index("api('run-control'")
    assert js.count("api('run-control'") == 2
    # the fixed verbs the board reads
    assert "api('runs')" in js and "api('run', { run_id: id })" in js


def test_hash_routes_and_polling_constants():
    js = script_text()
    assert "'#runs'" in js and "#run=" in js and "RUNS_POLL_MS = 15000" in js
    assert "/^#run=([A-Za-z0-9_-]{1,64})$/" in js
    # polling stops when the page is hidden and when leaving the board
    assert "stopRunsPolling();" in section(js, "document.addEventListener('visibilitychange'", "refreshCount();\ninit();")
    assert "document.visibilityState === 'visible'" in section(js, "function updateRunsPolling", "function stopRunsPolling")


def test_limits_and_texts_the_work_order_requires():
    js = script_text()
    assert "MAX_TASKS_DEFAULT = 15" in js and "TASK_MAX = 8000" in js and "REQUIRE_MAX = 12" in js
    for word in ("自動排單並派出最多", "整棵樹合計", "每張都會花錢並經獨立品管", "任務看板暫停"):
        assert word in js, word
    assert "'尚未建立" in js  # the chief card when there is no chief bot
    assert "上游：" in js  # phone layout shows the upstream as text


def test_phone_layout_rules_exist_in_the_narrow_media_block():
    t = text()
    block = t[t.index("@media (max-width:899.98px)"):t.index("</style>")]
    assert ".tree svg.links{display:none}" in block and ".node{width:100%}" in block and ".topnav{display:none}" in block
    assert 'main[data-tab="runs"] #colRuns' in t and 'data-tab="runs"' in t
    assert "prefers-color-scheme: dark" in t and ".rt-running" in t and ".rt-failed" in t
    # status is never colour alone: every status dot sits next to its word
    js = script_text()
    assert "statusBadge(" in js and "runStatusText(" in js
