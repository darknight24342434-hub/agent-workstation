"""舊三分頁頁面（2026-10-20 改名留存為 index_v1_tabs.html）靜態檢查（離線）：無對外請求、無被禁用的 API、動詞集合、ENABLE 二次確認路徑。"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

WEB = Path(__file__).resolve().parents[1]
INDEX = WEB / "index_v1_tabs.html"
WHITELIST = {"bots", "bot", "tasks", "task", "pairs", "pair", "runs", "run",
             "create", "assign", "memory-add", "memory-forget", "routine-set", "upload", "run-start", "run-control"}
WRITE_VERBS = {"create", "assign", "memory-add", "memory-forget", "routine-set", "upload", "run-start", "run-control"}


def text():
    raw = INDEX.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "不得有 BOM"
    return raw.decode("utf-8")


class Scan(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs, self.scripts, self.styles = [], [], [], []
        self._in = None

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        for k, v in attrs:
            self.attrs.append((tag, k, v or ""))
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


def scan():
    s = Scan()
    s.feed(text())
    return s


def script_text():
    return "\n".join(scan().scripts)


def strip_comments(js):
    js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"(?m)(^|[^:\\\x27\"])//[^\n]*", r"\1", js)


def test_single_file_with_inline_script_and_style_only():
    s = scan()
    assert len(s.scripts) == 1 and s.styles
    for tag, key, val in s.attrs:
        assert not (tag == "script" and key == "src"), "不得有外部腳本"
        assert not (tag == "link" and key == "href"), "不得有外部 link"
        assert tag not in ("img", "iframe", "embed", "object", "video", "audio", "source", "frame"), tag
    assert "link" not in s.tags and "iframe" not in s.tags


def test_no_external_urls_anywhere():
    t = text()
    assert not re.search(r"https?://", t, re.I), "掃到絕對網址"
    assert not re.search(r"(?<![:\w])//[\w.-]+\.[a-z]{2,}", t, re.I), "掃到無協定的對外網址"
    assert "@import" not in t
    assert not re.search(r"url\(\s*[\x27\"]?(?!#)", t), "CSS 不得引用任何 url()"
    for tag, key, val in scan().attrs:
        if key in ("href", "src", "action", "poster", "data", "srcset"):
            assert not re.match(r"(?i)\s*(https?:|//|ftp:|data:|javascript:)", val), (tag, key, val)
    for ws in ("WebSocket", "EventSource", "XMLHttpRequest", "sendBeacon", "importScripts", "import("):
        assert ws not in script_text(), ws


def test_fetch_urls_are_relative_and_only_two_shapes():
    js = script_text()
    calls = re.findall(r"fetch\(\s*([^,)]+)", js)
    assert calls, "應該有 fetch 呼叫"
    for arg in calls:
        arg = arg.strip()
        assert arg in ("\x27/agent/api/session\x27", "\x27/bots/api/\x27 + verb"), arg


def test_forbidden_apis_absent():
    code = strip_comments(script_text())
    for pat in (r"\.innerHTML", r"\.outerHTML", r"insertAdjacentHTML", r"document\.write",
                r"\beval\s*\(", r"new\s+Function", r"\bFunction\s*\(", r"createContextualFragment",
                r"DOMParser", r"\.srcdoc", r"setAttribute\(\s*[\x27\"]on", r"\.on[a-z]+\s*=\s*[\x27\"]"):
        assert not re.search(pat, code), pat
    # 整份檔案（含註解與屬性）連字面都不該出現
    t = text()
    for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert word not in t, word
    assert not re.search(r"\son[a-z]+\s*=", t.split("<script>")[0]), "HTML 內不得有行內事件屬性"


def test_timers_never_take_strings():
    code = strip_comments(script_text())
    for m in re.finditer(r"set(Timeout|Interval)\(\s*([^,)]*)", code):
        first = m.group(2).strip()
        assert not first.startswith(("\x27", "\"", "`")), m.group(0)
        assert first.startswith("function") or re.match(r"^[A-Za-z_]\w*$", first), m.group(0)


def test_no_persistent_storage_and_token_not_rendered():
    code = strip_comments(script_text())
    for word in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert word not in code, word
    # token 變數只出現在：宣告、賦值、請求標頭、遮蔽函式
    for m in re.finditer(r"\btoken\b", code):
        line = code[code.rfind("\n", 0, m.start()) + 1: code.find("\n", m.end())]
        assert not re.search(r"textContent|setText|toast\(|showBanner\(|el\(", line) or "maskSecrets" in line or "split(token)" in line, line


def test_api_text_goes_through_textcontent_only():
    code = strip_comments(script_text())
    assert "textContent" in code and "createElement" in code
    # el()/setText 是唯一把字串放進節點的路徑；其餘 appendChild 只收節點或 createTextNode
    assert re.search(r"function setText\(node, v\) \{ node\.textContent = maskSecrets\(S\(v\)\)", code)
    assert "document.createTextNode(c)" in code


def test_verbs_used_by_page_are_subset_of_whitelist_of_sixteen():
    js = script_text()
    declared = set(re.findall(r"\x27([a-z-]+)\x27", re.search(r"const VERBS = \[(.*?)\];", js, re.S).group(1)))
    assert declared == WHITELIST and len(declared) == 16
    used = set(re.findall(r"\bapi\(\s*\x27([a-z-]+)\x27", js))
    assert used and used <= WHITELIST, used - WHITELIST
    # 寫入動詞集合與規格一致
    writes = set(re.findall(r"\x27([a-z-]+)\x27", re.search(r"const WRITE_VERBS = \[(.*?)\];", js, re.S).group(1)))
    assert writes == WRITE_VERBS
    # dev_server 的白名單也只有這十六個（WU7 加 upload，WU8b 加 runs、run、run-start、run-control）
    import dev_server
    assert set(dev_server.VERBS) == WHITELIST and len(dev_server.VERBS) == 16


def test_token_header_and_json_content_type_and_retry_policy():
    js = script_text()
    assert "\x27X-Agent-Loop-Token\x27: token" in js and "\x27Content-Type\x27: \x27application/json\x27" in js
    assert "agent loop token required" in js
    # 寫入請求不自動重試：令牌被拒時，寫入動詞在重試前就丟錯
    m = re.search(r"if \(tokenRejected\(r\)\) \{(.*?)\n  \}", js, re.S)
    assert m and m.group(1).index("isWrite") < m.group(1).index("sendOnce")


def test_enable_confirmation_path_exists():
    js = script_text()
    sec = js[js.index("SECTION: ROUTINE_ENABLE"):js.index("SECTION: CREATE")]
    assert "\x27ENABLE\x27" in sec and "typed.value !== \x27ENABLE\x27" in sec
    assert "ctx.ok.disabled = true" in sec, "確認鈕預設停用"
    assert "confirm: \x27ENABLE\x27" in sec
    # 沒有任何帶 enabled:true 卻不經 ENABLE 的 routine-set
    for m in re.finditer(r"api\(\x27routine-set\x27,\s*\{([^}]*)\}", js):
        body = m.group(1)
        assert ("enabled: true" not in body) or "confirm: \x27ENABLE\x27" in body, body
    assert "開啟後排程會自己向 8791 派真實工單，每次觸發都會花錢並經品管" in sec


def test_assign_confirmation_and_rejection_texts():
    js = script_text()
    assert "這會建立一張真實工單，由 8791 派工並經獨立品管" in js
    assert "前一張還在進行，這張會排隊或被拒" in js
    assert "已送出但回覆逾時，請重新整理任務列表核對，不要重送" in js
    assert "提交結果不明，請核對，不要重送" in js
    assert "REJECTED_BY_8791" in js and "REJECTED_BEFORE_SUBMIT" in js and "UNVERIFIED_SUBMIT" in js
    # assign 只能出現在 confirmAndAssign 裡 modal 確認之後
    body = js[js.index("async function confirmAndAssign"):js.index("function showAssignError")]
    assert body.index("await modal(") < body.index("api(\x27assign\x27")
    assert js.count("api(\x27assign\x27") == 1


def test_style_and_branding_rules():
    t = text()
    assert ":root{" in t and "prefers-color-scheme: dark" in t
    assert "Noto Sans TC" in t and "Microsoft JhengHei" in t
    low = t.lower()
    for word in ("grok", "xai", "x.ai"):
        assert word not in low, word
    assert "lang=\"zh-Hant\"" in t and "viewport" in t
    assert "max-width:899.98px" in t, "窄螢幕版面斷點"
    assert ":focus-visible" in t
    assert "showModal()" in t and "<dialog" in t
