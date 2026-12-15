"""MyBots 介面改版階段 1（2026-10-20）新頁 web/index.html 的靜態檢查（離線）：單檔、無對外請求、無標記注入、
動詞白名單與 dev_server／board_api 一致、看板只看（唯一寫入＝主 CEO 對話格的 chief-say）、主頁不出現 agent 用語、
舊三分頁頁改名留存。"""
from __future__ import annotations

import re
from html.parser import HTMLParser

import board_api
import dev_server
from test_dev_server import WEB
from test_web_static import strip_comments

INDEX = WEB / "index.html"
LEGACY = WEB / "index_v1_tabs.html"


class Scan(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.attrs, self.scripts, self.styles, self.tags = [], [], [], []
        self._in = None

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [(tag, k, v or "") for k, v in attrs]
        if tag in ("script", "style"):
            self._in = tag

    def handle_endtag(self, tag):
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "script":
            self.scripts.append(data)
        elif self._in == "style":
            self.styles.append(data)


def page():
    raw = INDEX.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    t = raw.decode("utf-8")
    s = Scan()
    s.feed(t)
    return t, s, "\n".join(s.scripts)


def js_list(js, name):
    return set(re.findall(r"\x27([a-z-]+)\x27", re.search(r"const %s = \[(.*?)\];" % name, js, re.S).group(1)))


def test_single_file_no_external_requests_no_markup_sinks():
    t, s, js = page()
    assert len(s.scripts) == 1 and s.styles
    for tag, key, val in s.attrs:
        assert not (tag == "script" and key == "src") and not (tag == "link" and key == "href")
        assert tag not in ("img", "iframe", "embed", "object", "video", "audio", "source", "frame"), tag
    assert not re.search(r"https?://", t, re.I) and "@import" not in t
    # 唯一的連結：Claude 框「在 App 開」，格式寫死 claude://claude.ai/epitaxy/local_…，href 只由 appLink() 設
    assert re.findall(r"setAttribute\(\x27href\x27", js) == ["setAttribute(\x27href\x27"] and "APP_LINK_RE.test(f.link)" in js
    assert "<a " not in t[t.index("<body>"):t.index("<script>")]
    assert not re.search(r"url\(\s*[\x27\"]?(?!#)", t)
    code = strip_comments(js)
    for pat in ("innerHTML", "outerHTML", "insertAdjacentHTML", r"\beval\s*\(", "new Function", "file://", "document.write",
                "WebSocket", "EventSource", "XMLHttpRequest", "sendBeacon", "sessionStorage"):
        assert not re.search(pat, code), pat


def test_verbs_match_backends_and_board_is_look_only():
    t, s, js = page()
    verbs, writes, board = js_list(js, "VERBS"), js_list(js, "WRITE_VERBS"), js_list(js, "BOARD_VERBS")
    # 2-F：第二個寫入＝⚙ 設定頁「儲存」的 settings-set（只在 saveSection 送）
    assert verbs <= set(dev_server.VERBS) | set(dev_server.CHIEF_VERBS) | set(dev_server.SETTINGS_VERBS)
    assert writes == {"chief-say", "settings-set"} and writes <= verbs
    assert set(dev_server.CHIEF_VERBS) <= verbs and dev_server.CHIEF_READ_VERBS == ("chief-log",)
    assert board <= set(board_api.READ_VERBS) and board <= set(dev_server.BOARD_READ_VERBS)
    used = set(re.findall(r"\bapi\(\s*\x27([a-z-]+)\x27", js))
    assert used == verbs | board, used
    # 唯一寫入：主 CEO 對話格 onSend 裡的 chief-say（後端 D）；看板沒有 assign／run-control／run-start／agent-launch／reply／gate-resolve
    assert js.count("api(\x27chief-say\x27") == 1
    body = js[js.index("async function onSend"):js.index("function chatTick")]
    assert "api(\x27chief-say\x27, body)" in body and "shell: \x27web\x27" in body and "retry_request: rid" in body
    assert js.count("api(\x27settings-set\x27") == 1
    save = js[js.index("async function saveSection"):js.index("function opt(")]
    assert "api(\x27settings-set\x27, body)" in save and "expected_hash: st.settings.etags[name]" in save
    assert "by: \x27boss\x27" in save and "retry_request: newRid(name)" in save
    for w in ("run-control", "run-start", "agent-launch", "gate-resolve", "\x27reply\x27", "\x27upload\x27", "memory-add",
              "\x27create\x27", "\x27assign\x27"):
        assert w not in strip_comments(js), w
    assert "BOARD_POLL_MS = 15000" in js and "AGENT_POLL_MS = 12000" in js and "CHAT_POLL_MS = 3000" in js
    # RT：只有 CEO 選項按鈕，仍共用 chief-say 與同一重送編號。
    chat = js[js.index("// ==== SECTION: CHAT ===="):js.index("// ==== SECTION: ENGINEERING ====")]
    assert chat.count("btn(") == 1 and "RT_TEXT.choosePrefix + S(model); onSend(m.run_id);" in chat
    assert set(re.findall(r"(?:storedChat|saveChat)\('([^']+)'", js)) == {"mybots.mode", "mybots.lineup"}
    assert js.count("localStorage.getItem") == 1 and js.count("localStorage.setItem") == 1


def test_main_page_markup_has_no_agent_jargon_and_settings_has_nine_pages():
    t, s, js = page()
    body = t[t.index("<body>"):t.index('<div class="over" id="eng"')]
    for w in ("互驗", "品管", "job_", "task_", "run_", "pair", "收據"):
        assert w not in body, w
    assert "七個大群" in body and "各模型額度" in body and 'id="ceoPane"' in body and 'id="chatIn"' in body
    pages = re.findall(r"\[\x27s\d\x27, \x27([^\x27]+)\x27\]", js)
    assert len(pages) == 9 and pages[0].startswith("①") and pages[-1].startswith("⑨")
    assert "HIDDEN_TEAMS = [\x27ops\x27]" in js and "video: \x27導演\x27" in js


def test_legacy_three_tab_page_kept():
    raw = LEGACY.read_bytes().decode("utf-8")
    assert 'id="navMon"' in raw and 'id="navRuns"' in raw
    assert INDEX.read_bytes() != LEGACY.read_bytes()


def test_unknown_submit_never_says_not_sent():
    t, s, js = page()
    body = js[js.index("async function onSend"):js.index("function chatTick")]
    assert "UNVERIFIED_SUBMIT" in body and "TIMEOUT" in body and "不確定主 CEO 有沒有收到" in body and "不會重複" in body
    # 「沒有送出」只在結果明確的錯誤分支；結果不明時保留同一個 retry_request（再送不會重複）
    assert body.index("UNVERIFIED_SUBMIT") < body.index("沒有送出：") and body.index("e.kind === \x27network\x27") < body.index("沒有送出：")
    assert "const unsure = !rejected;" in body and "e.status >= 400 && e.status < 500" in body  # 只有 4xx 拒絕才算結果明確
    import protocol  # 頁面的「結果不明」代碼表要跟後端同一張
    page_codes = set(re.findall(r"'([A-Z_]+)'", re.search(r"const UNKNOWN_CODES = \[(.*?)\];", js).group(1)))
    assert page_codes == set(protocol.UNKNOWN_CODES) and "UNKNOWN_CODES.indexOf(e.code) < 0" in body
    assert body.index("st.sayRetry = null; st.sayNoteBad = true; st.sayNote = notWired(e)") > body.index("if (unsure)")


def test_chat_poll_never_overlaps_and_init_respects_hidden():
    t, s, js = page()
    body = js[js.index("async function loadChat"):js.index("function chatWho")]
    assert "if (st.chatBusy) { st.chatAgain = true; return; }" in body and "st.chatBusy = false" in body
    assert "if (last >= st.chatSeq)" in body and "st.chatIds = {};" in body  # 舊回應不覆蓋；去重表跟著修剪
    init = js[js.index("async function init"):]
    assert "if (document.visibilityState !== \x27hidden\x27) startPolling();" in init
