# -*- coding: utf-8 -*-
"""llmt gateway: one OpenAI-compatible front door on local 127.0.0.1:8099 for the GPU try-out server (8098).

Workorder 10 (2026-11-03). Hermes (client-a), MyBots and later runners talk to 8099; the gateway
  * maps the requested model name to the base or one LoRA (registry) and sends llama-server the per-request
    `lora` list (every loaded adapter, scale 1.0 for the chosen one, 0.0 for the rest; 8098 runs with
    --lora-init-without-apply so nothing is applied unless asked);
  * starts 8098 on demand through the existing `serve` code (fixed task LLM_Tryout) and answers 503 + Retry-After
    while it loads; never starts it while the GPU is busy (training queue running, or `util.gpu_free` says no);
  * stops 8098 after [gateway].idle_stop_min (30) minutes without requests - but only a server the gateway itself
    started (serve_request.json / tryout state carry "by": "gateway"). A server someone else started is shared
    (when it has the LoRA) and never stopped or restarted by the gateway;
  * logs model, LoRA, status, token counts and timings only - never message text.

Hermes' wire names (config.yaml provider local-local): base-model (= /model local27b, locallocal), model-b, Qwen-Strata.
The two Flash-Next ones were CPU-only and do not fit the GPU: they get a clear 404 instead of hanging.

Settings: optional [gateway] table in llmt.toml (none needed; DEFAULTS below are the workorder values).
"""
import hashlib
import hmac
import http.client
import json
import logging
import re
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import guard as maintainerguard, native, registry, serve, trainq, util

TASK = "LLMT_Gateway_8099"
DEFAULTS = {
    "bind": "127.0.0.1",        # main listener (Hermes client-a); a non-loopback bind needs keys like lan_binds
    "port": 8099,
    "lan_binds": [],            # extra listeners of the same service, e.g. ["198.51.100.151:8100"] (old shared-API address)
    "lan_allow": "198.51.100.0/24",   # non-loopback clients outside this subnet are refused even with a key
    "token": "",                # Bearer keys for non-loopback clients: token (one), token_file (one per line),
    "token_file": "",           # keys_file (JSON {"keys": {name: key}}, same shape as the old shared-api-secrets.json)
    "keys_file": "",
    "loopback_no_token": True,  # requests from 127.0.0.1 need no key (client-a's local-local has no api_key)
    "expose": ["local27b", "local-tool", "local-interview", "local-sample",
               "local-sample_style-sodom", "local-sample_style-juliette", "local-sample_style-justine", "local-sample_style-boudoir"],
    "expose_all": False,        # true: /v1/models also lists every registry local-<name>
    "aliases": {"local-sample": "sample_style_v1_orca", "local-sample_style-sodom": "zh_a_sodom_v1_orca",
                "local-sample_style-juliette": "zh_a_juliette_v1_orca", "local-sample_style-justine": "zh_a_justine_v1_orca",
                "local-sample_style-boudoir": "zh_a_boudoir_v1_orca"},
    "idle_stop_min": 30,        # stop a gateway-started 8098 after this many idle minutes
    "yield_idle_s": 60,         # ... or after this many idle seconds when the training queue waits for the GPU
    "tick_s": 30,               # idle-check period
    "load_eta_s": 150,          # what the 503 tells clients (11-04 measured ~155 s: 8 LoRAs + 32k ctx, request to healthy)
    "load_timeout_s": 900,      # give up on a start that never turns healthy
    "hold_s": 0,                # >0: hold a request up to this long while 8098 loads instead of answering 503
    "ctx": 65536,               # 11-04 Fable: = Hermes' local-local context_length (65536). Its prompt alone is ~19k
    "parallel": 1,              # tokens and it compresses at 50%, so 32k slots overflowed (client-a reset); one slot,
    "cache_type": "q8_0",       # q8_0 KV cache to stay in VRAM. Concurrent requests queue in FifoGate.
    "share_foreign": True,      # use an 8098 someone else started (when it has the LoRA); never stop it
    "upstream_timeout_s": 1800,  # Hermes agent.gateway_timeout
    "tool_lora": "tool_v4_orca",  # last fallback only; release: local-tool = registry role=default_tool, else
                                  # [agent].default_lora; set [gateway].tool_lora to pin it instead
    "tool_cards": "skill_cards_v3/_common.md",   # relative to the deploy dir (<root>/llmt)
    "traj": True,               # release: one trajectory line per tool-bearing request (no message text)
    "queue_wait_s": 300,        # release (Fable 11-04, one slot): a request waits its FIFO turn this long, then 503
    "queue_max": 16,            # ... and at most this many wait; more -> 503 + Retry-After at once
    "interview_lora": "zh_j_v1_orca",
    "tool_prefix_names": [],    # alias names that also get the skill-card prefix local-tool gets
    "guard": {},                # [gateway.guard]: the maintainer comes first on the GPU (llmt.guard); not enabled = as before
    "models": {},               # release: [gateway.models.<name>] whole-model profiles (model-b, Qwen-Strata) on 8098
    "switch_idle_s": 60,        # release anti-thrash: switch models only when the loaded one has been idle this long
    "switch_hold_max_s": 600,   # ... or has held the GPU this long (so a busy model cannot starve the others)
}
MODEL_NAMES = {   # release: wire names Hermes uses (model_aliases localmodel-b / localflash point at these)
    "model-b": ("model-b", "localmodel-b", "local-flash-next-model-b"),
    "Qwen-Strata": ("qwen-strata", "localflash", "local-flash-next-official", "strata"),
}
MSG_SWITCH = "切換模型中（{frm}→{to}），約 1～2 分鐘後再試"
MSG_IN_USE = "8098 正在用 {have}（{ago} 秒前還有人用），{to} 要等它閒置約 {wait} 秒後才換，稍後再試"
MSG_SWITCH_WAIT = "8098 正在回覆別的請求，結束後就切換到 {to}，約 1～2 分鐘後再試"
GUARD_SETTLE_S = 30   # after the guard unloads: wait this long before the claim may be freed (late-starting server)
MSG_LEASED = "8098 正借給 {by}（約 {m} 分鐘），租約結束才能換成 {to}，稍後再試"
MSG_FOREIGN_MODEL = "8098 正被別的工作使用（載入 {have}），沒辦法換成 {want}，稍後再試"
BASE_NAMES = ("base-model", "local-qwen3.8-27b", "local27b", "locallocal", "local-base", "qwen3.8-27b-styles")
DEAD_NAMES = ("model-b", "localmodel-b", "qwen-strata", "localflash", "local-flash-next-model-b", "local-flash-next-official")
DEAD_MSG = ("{name}（Flash-Next）是 10-28 的 CPU 版本地模型，已停用：GPU 裝不下（每套約 111GB）、CPU 版一句要 4 分鐘以上。"
            "請改用 base-model（/model local27b），或 local-tool。")
MSG_LOADING = "模型載入中，約 {eta} 秒後再試（GPU 8098 按需啟動）"
MSG_GPU = "顯卡在訓練，排隊中：{why}。訓練結束後再試"
MSG_FOREIGN = "8098 正被別的工作使用，載入的 LoRA 沒有 {lora}（有：{have}），稍後再試或改用 base-model"
MSG_FOREIGN_START = "8098 正在被別的工作啟動中（port 有程序在聽但還沒好），稍後再試"
MSG_FAILED = "8098 啟動失敗：{why}"

MSG_QUEUE = "閘道排隊中：前面還有 {n} 個請求（8098 一次只跑一個），約 {s} 秒後再試"
MSG_HOLD = "顯卡暫借給 {by}（約 {m} 分鐘後歸還），8098 先不啟動，稍後再試"

log = logging.getLogger("llmt.gateway")


class FifoGate:
    """release (Fable 11-04): 8098 has one slot, so simultaneous requests line up here first-come-first-served instead of
    asking for a second slot. enter() -> (True, 0) when it is your turn; (False, ahead) when the line is full or you
    waited `timeout` seconds (you leave the line)."""

    def __init__(self, slots=1):
        from collections import deque
        self.cv = threading.Condition()
        self.q = deque()
        self.active = 0
        self.slots = max(1, int(slots))
        # 2026-12-09 (maintainer): Track one active profile at a time so its bounded slots cannot mix models.
        self.active_profile = None
        self.active_slots = self.slots

    # 2026-12-09 (maintainer): Keep FIFO admission while sharing slots only with the currently running profile.
    def enter(self, timeout, max_queue=16, profile="base-model", slots=1):
        slots = max(1, int(slots))
        with self.cv:
            def can_enter(who, limit):
                return self.active == 0 or (self.active_profile == who and self.active < limit)

            if not self.q and can_enter(profile, slots):
                self.active += 1
                self.active_profile, self.active_slots = profile, slots
                return True, 0
            if len(self.q) >= max_queue:
                return False, len(self.q)
            me = object()
            self.q.append((me, profile, slots))
            end = time.monotonic() + float(timeout)
            while not (self.q[0][0] is me and can_enter(profile, slots)):
                left = end - time.monotonic()
                if left <= 0:
                    ahead = next(i for i, item in enumerate(self.q) if item[0] is me)
                    self.q.remove(next(item for item in self.q if item[0] is me))
                    self.cv.notify_all()
                    return False, ahead
                self.cv.wait(left)
            self.q.popleft()
            self.active += 1
            self.active_profile, self.active_slots = profile, slots
            self.cv.notify_all()
            return True, 0

    def leave(self):
        with self.cv:
            self.active = max(0, self.active - 1)
            if not self.active:
                self.active_profile = None
                self.active_slots = self.slots
            self.cv.notify_all()

    def state(self):
        with self.cv:
            return {"active": self.active, "waiting": len(self.q),
                    "slots": self.active_slots if self.active else self.slots}


def settings(cfg):
    user = dict(cfg.raw.get("gateway", {}) or {})
    s = {**DEFAULTS, **user}
    s["aliases"] = {**DEFAULTS["aliases"], **dict(user.get("aliases") or {})}
    s["tool_lora_pinned"] = bool(str(user.get("tool_lora") or "").strip())
    s["agent_default_lora"] = str((cfg.raw.get("agent", {}) or {}).get("default_lora") or "").strip()
    if s.get("host") and "bind" not in user:  # tolerate host= as an alias of bind=
        s["bind"] = s["host"]
    return s


def is_loopback(addr):
    return addr in ("127.0.0.1", "::1", "localhost") or str(addr).startswith("127.")


def load_keys(gw):
    """{name: key} from token / token_file / keys_file (keys_file wins on name clashes). Values are never logged."""
    keys = {}
    if str(gw.get("token") or "").strip():
        keys["token"] = str(gw["token"]).strip()
    tf = str(gw.get("token_file") or "").strip()
    if tf:
        for i, line in enumerate(Path(tf).read_text(encoding="utf-8-sig").splitlines()):
            if line.strip() and not line.lstrip().startswith("#"):
                keys[f"token_file#{i + 1}"] = line.strip()
    kf = str(gw.get("keys_file") or "").strip()
    if kf:
        for name, v in (json.loads(Path(kf).read_text(encoding="utf-8-sig")).get("keys") or {}).items():
            if str(v).strip():
                keys[str(name)] = str(v).strip()
    return {k: v for k, v in keys.items() if len(v) >= 16}


def load_token(gw):  # kept for the one-token case
    return next(iter(load_keys(gw).values()), "")


def parse_bind(s):
    host, _, port = str(s).rpartition(":")
    return host, int(port)


def check_bind(gw):
    """A non-loopback listener (bind or lan_binds) without any key >= 16 chars is refused."""
    lan = [parse_bind(b)[0] for b in gw.get("lan_binds") or []]
    if not is_loopback(gw["bind"]):
        lan.append(gw["bind"])
    if lan and not load_keys(gw):
        raise SystemExit(f"[gateway] non-loopback listeners {lan} need token / token_file / keys_file "
                         f"(>= 16 chars); refusing to start")


def in_subnet(addr, subnet):
    import ipaddress
    try:
        return ipaddress.ip_address(addr) in ipaddress.ip_network(subnet, strict=False)
    except ValueError:
        return False


# ------------------------------------------------------------------------------------------- model names
class ModelMap:
    """Model name -> {"kind": base|lora|dead|unknown, "lora": name|None, "system_prefix": str|None}."""

    def __init__(self, cfg, gw, reg_loader=None, cards_reader=None, ttl_s=60):
        self.cfg, self.gw = cfg, gw
        self._load = reg_loader or (lambda: registry.load(cfg))
        self._cards = cards_reader or (lambda p: Path(p).read_text(encoding="utf-8"))
        self.ttl_s, self._t, self._active, self._default_tool = ttl_s, 0.0, [], None

    def _refresh(self):
        if time.monotonic() - self._t > self.ttl_s or not self._t:
            reg = self._load()
            self._active = sorted(e["name"] for e in reg.get("loras", [])
                                  if e.get("status") == "active" and e.get("base") == self.cfg.default_base
                                  and not e.get("missing_since"))
            self._default_tool = next((e["name"] for e in reg.get("loras", [])
                                       if e.get("role") == "default_tool" and e.get("status") != "archived"
                                       and e.get("base") == self.cfg.default_base and not e.get("missing_since")),
                                      None)
            self._t = time.monotonic()

    def active(self):
        """Active LoRAs on the default base whose GGUF is present (cached ttl_s)."""
        self._refresh()
        return self._active

    def tool_lora(self):
        """release: [gateway].tool_lora when pinned, else registry role=default_tool (re-read every ttl_s, so a
        `llmt loop` promotion switches local-tool without a gateway restart), else [agent].default_lora, else DEFAULTS."""
        if self.gw.get("tool_lora_pinned"):
            return self.gw["tool_lora"]
        self._refresh()
        return self._default_tool or self.gw.get("agent_default_lora") or self.gw["tool_lora"]

    def tool_prefix(self):
        p = Path(self.gw["tool_cards"])
        if not p.is_absolute():
            p = self.cfg.deploy_dir / p
        return self._cards(p)

    def profile_of(self, key):
        """Whole-model profile name for a wire name (case-insensitive), or None when it is not configured."""
        for name, prof in (self.gw.get("models") or {}).items():
            names = {name.lower()} | {x.lower() for x in MODEL_NAMES.get(name, ())} | \
                    {str(x).lower() for x in (prof or {}).get("names") or []}
            if key in names:
                return name
        return None

    def resolve(self, name):
        n = (name or "").strip()
        key = n.lower()
        if not key or key in BASE_NAMES:
            return {"kind": "base", "lora": None, "system_prefix": None}
        prof = self.profile_of(key)
        if prof:   # release: model-b / Qwen-Strata (configured in [gateway.models]) - before the old 404 names
            return {"kind": "model", "lora": None, "system_prefix": None, "profile": prof}
        if key in DEAD_NAMES:
            return {"kind": "dead", "lora": None, "system_prefix": None}
        if key == "local-tool":
            return {"kind": "lora", "lora": self.tool_lora(), "system_prefix": self.tool_prefix()}
        if key == "local-tool-raw":   # release console: llmt agent sends the whole card set itself (no prefix, not listed)
            return {"kind": "lora", "lora": self.tool_lora(), "system_prefix": None}
        if key == "local-interview":
            return {"kind": "lora", "lora": self.gw["interview_lora"], "system_prefix": None}
        al = {k.lower(): v for k, v in (self.gw.get("aliases") or {}).items()}
        if key in al:
            carded = key in {str(x).lower() for x in self.gw.get("tool_prefix_names") or []}
            return {"kind": "lora", "lora": al[key], "system_prefix": self.tool_prefix() if carded else None}
        if key.startswith("local-"):
            act = set(self.active())
            prefix = "local-"
            for cand in (n[len(prefix):], n[len(prefix):] + "_orca"):
                if cand in act:
                    return {"kind": "lora", "lora": cand, "system_prefix": None}
        return {"kind": "unknown", "lora": None, "system_prefix": None}

    def listing(self):
        """[gateway].menu (ordered ids, 2026-12-05 maintainer menu) when set: exactly those, in that order, each with the
        context one request really gets. Otherwise as before: [gateway].expose (friendly names), expose_all adds every
        registry local-<name>. Hidden / old names (base-model, local-<name>, Qwen-Strata ...) still work when called."""
        models = self.gw.get("models") or {}
        now, ctx = int(time.time()), int(self.gw["ctx"]) // max(1, int(self.gw["parallel"]))

        def cl(x):
            prof = models.get(x)
            if not prof:
                return ctx
            # 2026-12-09 (maintainer): A configured KV pool funds concurrency; each candidate request keeps the full context.
            profile_ctx = int(prof.get("ctx") or self.gw["ctx"])
            if prof.get("kv_tokens") is not None:
                return profile_ctx
            return profile_ctx // max(1, int(prof.get("parallel") or self.gw["parallel"]))

        menu = self.gw.get("menu")
        if menu:
            names = [n for n in menu if self.resolve(n)["kind"] in ("base", "lora", "model")]
            rows = []
            for x in names:
                resolved = self.resolve(x)
                context = cl(x)
                row = {"id": x, "object": "model", "created": now, "owned_by": "local-llmt",
                       "name": (self.gw.get("display_names") or {}).get(x, x),
                       "input": ["text"], "context_length": context, "max_model_len": context}
                prof = models.get(resolved.get("profile") or x) if resolved["kind"] == "model" else None
                if prof and prof.get("max_output_tokens"):
                    row["max_output_tokens"] = int(prof["max_output_tokens"])
                rows.append(row)
            return {"object": "list", "data": rows}
        names = [n for n in self.gw.get("expose") or [] if self.resolve(n)["kind"] in ("base", "lora")]
        if models:   # release: the three names Hermes uses (base-model, model-b, Qwen-Strata) next to the friendly ones
            names += [x for x in ["base-model"] + list(models) if x not in names]
        if self.gw.get("expose_all"):
            names += [x for x in ["base-model", "local-qwen3.8-27b"] + ["local-" + a for a in self.active()] if x not in names]
        return {"object": "list", "data": [{"id": x, "object": "model", "created": now, "owned_by": "local-llmt",
                                            "context_length": cl(x), "max_model_len": cl(x)} for x in names]}


def apply_system_prefix(messages, prefix):
    """Put the skill-card text in front of the client's system message (or add one)."""
    msgs = list(messages or [])
    if not prefix:
        return msgs
    if msgs and msgs[0].get("role") == "system":
        m = dict(msgs[0])
        c = m.get("content")
        if isinstance(c, list):
            m["content"] = [{"type": "text", "text": prefix}] + c
        else:
            m["content"] = prefix + "\n\n" + (c or "")
        msgs[0] = m
    else:
        msgs.insert(0, {"role": "system", "content": prefix})
    return msgs


# ------------------------------------------------------------------------------------------- small-context guard
SHORT_CHAT = ("Q4 原版目前僅支援 4096 token 的文字短對話。請用現有 8100 的 /v1/chat/completions，"
              "送短 user 訊息、不附工具。完整 Pi 代理提示或長對話請選其他模型。")
Q4_FIELDS = frozenset({
    "model", "messages", "stream", "stream_options", "max_tokens", "max_completion_tokens",
    "temperature", "top_p", "seed", "stop", "frequency_penalty", "presence_penalty",
    "chat_template_kwargs", "reasoning_effort", "tools",
})


def q4_chat_hint(prof):
    # 2026-12-09 (maintainer): Give all large native Q4 profiles their actual context size.
    if prof.get("kind") in ("native_strata", "native_sglang") and prof["ctx"] > 4096:
        name = "Q4 Strata" if prof.get("kind") == "native_strata" else "Q4 SGLang"
        return (f'{name} 上下文為 {prof["ctx"]:,} token。'
                '請使用 /v1/chat/completions 傳送基本文字對話。')
    return SHORT_CHAT


def budget_check(body, prof):
    """Reserve template and output space before loading. Strata enforces exact rendered length."""
    ctx = int(prof["ctx"])
    hint = q4_chat_hint(prof)
    agent = bool(prof.get("agent"))
    # 2026-12-09 (maintainer): Use the shared Qwen4 tokenizer for large native contexts and agent payloads.
    use_strata_tokens = prof.get("kind") in ("native_strata", "native_sglang") and (ctx > 4096 or agent)
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError(f"需要文字 chat messages。{hint}")
    # 2026-12-09 (maintainer): Native agent requests support one completion only.
    if agent and isinstance(body.get("n"), (int, float)) and body["n"] > 1:
        raise ValueError(f"n 不可大於 1。{hint}")
    est = 32
    normalized = []
    tokenizer = None
    def text_tokens(value):
        nonlocal tokenizer
        if use_strata_tokens:
            try:
                if tokenizer is None:
                    tokenizer = native.strata_text_tokenizer()
                return len(tokenizer.encode(value, add_special_tokens=False).ids)
            except (OSError, ImportError) as exc:
                raise ValueError("Q4 分詞器無法載入。") from exc
        return len(value.encode("utf-8"))

    for message in messages:
        allowed = {"role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content"} if agent else {"role", "content"}
        roles = ("system", "user", "assistant", "tool") if agent else ("system", "user", "assistant")
        if (not isinstance(message, dict) or message.get("role") not in roles
                or set(message).difference(allowed)):
            role_names = "、tool" if agent else ""
            raise ValueError(f"只接受文字 system、user、assistant{role_names} 訊息。{hint}")
        content = message.get("content")
        if isinstance(content, list) and all(isinstance(part, dict) and set(part) == {"type", "text"}
                                             and part["type"] == "text" and isinstance(part["text"], str)
                                             for part in content):
            content = "".join(part["text"] for part in content)
        if content is None and agent and message.get("role") == "assistant":
            content = None
        elif not isinstance(content, str):
            raise ValueError(f"只接受文字，圖像與影片欄位未開放。{hint}")
        item = dict(message) if agent else {"role": message["role"], "content": content}
        item["content"] = content
        count = text_tokens(content or "")
        if agent and message.get("tool_calls") is not None:
            count += text_tokens(json.dumps(message["tool_calls"], ensure_ascii=False, separators=(",", ":")))
        est += 16 + count
        normalized.append(item)
    if agent and body.get("tools") is not None:
        est += text_tokens(json.dumps(body["tools"], ensure_ascii=False, separators=(",", ":")))
    if agent:
        # 2026-12-09 (maintainer): Include tool schemas and metadata in the conservative prompt estimate.
        est = int(est * 1.05 + 0.5)
    want = body.get("max_tokens", body.get("max_completion_tokens", prof["default_max_tokens"]))
    if type(want) is not int or want < 1:
        raise ValueError(f"max_tokens 必須是正整數。{hint}")
    want = min(want, int(prof["max_output_tokens"]))
    room = ctx - est - int(prof["reserve_tokens"])
    if room < want:
        return (f"提示以保守預算估算需 {est} token，預留 {want} token 回覆後超出長度。"
                f"請求未送往後端，原文未截斷。{hint}"), None, est
    if not agent and (body.get("tools") or set(body).difference(Q4_FIELDS)):
        raise ValueError(f"此介面僅接受基本文字對話欄位。{hint}")
    body["messages"] = normalized
    return None, want, est


def merge_defaults(body, defaults):
    for k, v in (defaults or {}).items():
        if isinstance(v, dict) and isinstance(body.get(k), dict):
            for kk, vv in v.items():
                body[k].setdefault(kk, vv)
        else:
            body.setdefault(k, v)


def lora_field(adapters, want):
    """llama-server per-request lora list: every loaded id, 1.0 for the wanted file, 0.0 for the rest.
    adapters: [{"id", "path"}] from GET /lora-adapters; want: LoRA name or None (base)."""
    out, hit = [], want is None
    for a in adapters:
        stem = Path(str(a.get("path", "")).replace("\\", "/")).name.lower()
        on = want is not None and (stem == f"{want.lower()}-lora-f16.gguf" or stem.startswith(want.lower() + "-"))
        hit = hit or on
        out.append({"id": int(a["id"]), "scale": 1.0 if on else 0.0})
    return out, hit


# ------------------------------------------------------------------------------------------- 8098 backend
class Backend:
    """State machine around 8098. Every probe is injectable so the tests need no GPU, no schtasks, no network."""

    def __init__(self, cfg, gw, health=None, state=None, gpu=None, queue=None, start=None, stop=None,
                 listeners=None, adapters=None, busy_slots=None, clock=time.monotonic, guard=None):
        self.cfg, self.gw = cfg, gw
        self.port = int(cfg.ports["tryout"])
        self.health = health or (lambda: serve.health(self.port))
        self.state = state or (lambda: util.read_json(serve.state_path(cfg, self.port), {}) or {})
        self.gpu = gpu
        self.queue = queue or (lambda: util.read_json(trainq.status_path(cfg), {}) or {})
        self.start_fn = start or (lambda req: serve.start_background(cfg, req))
        self.stop_fn = stop or (lambda: serve.stop(cfg, self.port, owned_only=True))
        self.listeners = listeners or (lambda: serve.port_listeners(self.port))
        self.adapters_fn = adapters or (lambda: _get_json(self.port, "/lora-adapters") or [])
        self.busy_slots = busy_slots or self._busy_slots
        self.clock = clock
        self.lock = threading.RLock()
        self.loading_since = None
        self.load_loras = None
        self.inflight = 0
        self.last_activity = clock()
        self.last_load_s = None
        self.lease_until, self.lease_by = 0.0, None   # release warmup lease: no idle stop before this
        self.loading_profile, self.loading_from = None, None   # release model switching
        self.loading_token = None   # the `requested` stamp of the start in flight (to recognise its state file)
        self.model_ready_at = 0.0   # when the running model became healthy (anti-thrash residency)
        self.hold_until, self.hold_by = 0.0, None     # release hold: GPU lent out (e.g. ComfyUI 8190), never start 8098
        self.persist_path = Path(cfg.logs_dir) / "gateway_lease.json" if getattr(cfg, "logs_dir", None) else None
        self._restore()
        self._adapters_key, self._adapters = None, []
        if guard is None and maintainerguard.settings(gw.get("guard")).get("enabled"):
            guard = maintainerguard.Guard(gw.get("guard"), port=self.port)
        self.guard = guard
        self.unloaded_at, self.unload_msg = float("-inf"), ""

    # --- the maintainer comes first (llmt.guard) --------------------------------------------------------------
    # 2026-12-09 (maintainer): Supply model-specific sharing policy to guard decisions.
    def _guard_profile(self, profile):
        return (self.gw.get("models") or {}).get(profile) or {}

    # 2026-12-10 (maintainer): Resolve the configured need for every profile at final GPU admission.
    def _gpu_room(self, profile):
        if self.gpu is not None: return self.gpu()
        guard = maintainerguard.settings(self.gw.get("guard"))
        prof = self._guard_profile(profile)
        need = int(prof.get("vram_need_mib", guard["vram_need_mib"].get(profile, guard["vram_need_default_mib"])))
        return util.gpu_free(self.cfg, required_vram_mib=need)

    def _guard_before_stop(self, profile):
        """A swap or a restart: look at the maintainer before the running model is thrown away."""
        why = self.guard.preload(profile, activity_only=True, model_profile=self._guard_profile(profile)) if self.guard else None
        return ("maintainer_busy", why) if why else None

    def unloaded_since(self, t):
        return self.unloaded_at >= t

    def _busy_slots(self):
        return _slots_busy(self.port, (self.state() or {}).get("request") or {})

    def _native_healthy(self, req):
        if req["kind"] == "native_strata":
            data = _get_json(self.port, "/health") or {}
            return (data.get("service") == "strata" and data.get("model") == req["alias"]
                    and data.get("max_context") == req["ctx"] and bool(data.get("loaded")))
        data = _get_json(self.port, "/v1/models") or {}
        return any(row.get("id") == req["alias"] for row in data.get("data", []))

    def guard_free(self):
        """FREE the claim only when nothing is loading and the guard confirms no server of ours exists."""
        with self.lock:
            if self.guard and self.loading_since is None and self.clock() - self.unloaded_at >= GUARD_SETTLE_S:
                if not serve.native_pending(self.state()):
                    self.guard.free_if_gone()

    def guard_unload(self, why):
        """Take our model off the card now, whatever it is doing (loading, idle or answering)."""
        with self.lock:
            self.unloaded_at, self.unload_msg = self.clock(), why
            log.warning("guard unloads 8098: %s", why)
            st = self.state() or {}
            if native.is_native(st.get("request")):
                bad = self._stop_checked()
                if bad:
                    log.error("native guard cleanup unverified: %s", bad)
                self.loading_since, self.loading_profile = None, None
                self.lease_until, self.lease_by = 0.0, None
                self._persist()
                return
            try:
                # the normal stop kills the pid in the state file: only when that pid really is our server now
                # (while a model is still starting the file holds an old pid that Windows may have reused)
                if (self.state() or {}).get("pid") in self.guard.our_processes():
                    self.stop_fn()
            except Exception as e:
                log.warning("guard stop failed: %s", e)
            try:
                left = self.guard.our_processes()
                if left:  # e.g. still starting, not yet listening
                    self.guard.kill(left)
            except Exception as e:
                log.warning("guard cannot confirm the server is gone: %s", e)
            self.loading_since, self.loading_profile = None, None
            self.lease_until, self.lease_by = 0.0, None
            self._adapters_key, self._adapters = None, []
            self._persist()

    def guard_tick(self):
        """Every watch interval: while our model is on the card, watch the maintainer. -> the reason when it unloaded."""
        if not self.guard:
            return None
        req = (self.state() or {}).get("request") or {}
        try:
            pids = self.guard.probe.native() if native.is_native(req) else self.guard.our_processes()
        except Exception as e:
            log.warning("guard cannot list processes: %s", e)
            pids = None   # unknown: treat as possibly there
        loading = self.loading_since is not None
        owned = self.owned(self.state() or {})
        if not loading and (pids == [] or not owned):
            self.guard.reset_watch()
            self.guard_free()   # keeps the claim while any server of ours exists
            return None
        if pids and not self.guard.owns_claim() and not native.is_native((self.state() or {}).get("request")):
            self.guard.lock(self.loading_profile or serve.loaded_model(self.state() or {}))
        # 2026-12-09 (maintainer): Pass the resident profile into watch so shared-GPU policy follows the loaded model.
        active_profile = (req.get("model") or self.loading_profile or serve.loaded_model(self.state() or {}))
        active_config = self._guard_profile(active_profile)
        why = self.guard.blocked(active_profile)
        if why and pids:
            self.guard_unload(why)
            return why
        why = self.guard.watch(active_profile, share_gpu=bool(active_config.get("share_gpu")))   # about a second, outside the lock
        if why and (self.loading_since is not None or self.owned(self.state() or {})):
            self.guard_unload(why)
            return why
        return None

    # --- helpers ---------------------------------------------------------------------------------------
    @staticmethod
    def owned(st):
        return (st.get("request") or {}).get("by") == "gateway"

    def queue_running(self):
        q = (self.queue() or {}).get("_queue") or {}
        return q.get("state") == "running", q.get("current")

    def queue_waiting_gpu(self):
        running, cur = self.queue_running()
        if not running or not cur:
            return False
        return str(((self.queue() or {}).get(cur) or {}).get("state", "")).startswith("waiting_gpu")

    def default_loras(self):
        return list(self.cfg.serve.get("default_loras") or [])

    def adapters(self, st):
        key = (st.get("pid"), st.get("started"))
        if key != self._adapters_key or not self._adapters:
            self._adapters = list(self.adapters_fn() or [])
            self._adapters_key = key
        return self._adapters

    def _start(self, extra=None, profile="base-model", frm=None):
        """profile base-model = base + [serve].default_loras + extra; any other = [gateway.models.<profile>].
        frm = the model that was running (a switch): the 503 text says so."""
        if self.guard:
            why = self.guard.preload(profile, model_profile=self._guard_profile(profile))
            if why:
                return "maintainer_busy", why
        if profile != "base-model":
            prof = (self.gw.get("models") or {}).get(profile)
            if not prof:
                return "failed", MSG_FAILED.format(why=f"沒有設定 {profile}（[gateway.models]）")
            want = []
            try:
                req = serve.make_model_request(self.cfg, profile, prof, port=self.port)
            except (KeyError, ValueError) as e:
                return "failed", MSG_FAILED.format(why=f"{profile} 設定不完整：{e}")
            req["by"] = "gateway"
        else:
            want = self.default_loras()
            for x in extra or []:
                if x and x not in want:
                    want.append(x)
            req = serve.make_request(self.cfg, loras=want, port=self.port)
            req.update({"by": "gateway", "ctx": int(self.gw["ctx"]), "parallel": int(self.gw["parallel"]),
                        "cache_type": str(self.gw.get("cache_type") or "")})
        self.loading_profile, self.loading_from = profile, (frm if frm and frm != profile else None)
        log.info("start 8098 model=%s loras=%s ctx=%s np=%s from=%s", profile, want, req["ctx"], req["parallel"], frm)
        if self.guard:
            self.guard.lock(profile, share_gpu=bool(self._guard_profile(profile).get("share_gpu")))
        try:
            rc = self.start_fn(req)
        except (SystemExit, Exception) as e:  # serve.select raises SystemExit for missing LoRA files
            log.warning("serve start refused: %s", e)
            self.guard_free()
            return "failed", MSG_FAILED.format(why=str(e)[:200])
        if rc:
            self.guard_free()
            return "failed", MSG_FAILED.format(why=f"serve start rc={rc}")
        self.loading_since, self.load_loras = self.clock(), want
        self.loading_token = req.get("requested")
        return "loading", self._loading_msg()

    def _pv(self, profile, key, default=None):
        """Per-profile override from [gateway.models.<profile>] (load_timeout_s, eta_s, idle_stop_min), else the gateway value."""
        prof = (self.gw.get("models") or {}).get(profile) or {}
        if key in prof and prof[key] is not None:
            return prof[key]
        return self.gw.get(default or key)

    def _stop_checked(self):
        """stop_fn() that reports failure: -> None when 8098 is gone, else the plain-words reason."""
        try:
            rc = self.stop_fn()
        except Exception as e:
            return f"{type(e).__name__}: {e}"
        return None if rc in (0, None) else f"serve stop rc={rc}"

    def _loading_msg(self):
        if getattr(self, "loading_from", None):
            return MSG_SWITCH.format(frm=self.loading_from, to=self.loading_profile)
        eta = float(self._pv(self.loading_profile, "eta_s", "load_eta_s") or self.gw["load_eta_s"])
        left = max(5, int(eta - (self.clock() - self.loading_since)))
        return MSG_LOADING.format(eta=left)

    def switch(self, st, loaded, profile, extra=None):
        """8098 runs `loaded`, the request wants `profile`: switch when it is ours, unleased and idle."""
        if not self.owned(st):
            return "busy_foreign", MSG_FOREIGN_MODEL.format(have=loaded, want=profile)
        if self.clock() < self.lease_until:
            m = max(1, int((self.lease_until - self.clock()) // 60) + 1)
            return "busy_lease", MSG_LEASED.format(by=self.lease_by or "別的工作", m=m, to=profile)
        if self.held():
            return "busy_gpu", self.hold_msg()
        if self.inflight or self.busy_slots():
            return "loading", MSG_SWITCH_WAIT.format(to=profile)
        idle = self.clock() - self.last_activity
        held = self.clock() - self.model_ready_at
        need = float(self.gw.get("switch_idle_s", 60))
        if idle < need and held < float(self.gw.get("switch_hold_max_s", 600)):
            return "busy_switch", MSG_IN_USE.format(have=loaded, ago=int(idle), to=profile, wait=int(need - idle) + 1)
        refused = self._guard_before_stop(profile)
        if refused:
            return refused
        log.info("switch 8098 %s -> %s", loaded, profile)
        bad = self._stop_checked()
        self._adapters_key, self._adapters = None, []
        if bad:   # never start the next model while the old one may still be on the card / port
            log.warning("switch aborted: old model did not stop: %s", bad)
            return "failed", MSG_FAILED.format(why=f"舊模型 {loaded} 沒有停乾淨（{bad}），不載入 {profile}")
        return self._start(extra=extra, profile=profile, frm=loaded)

    # --- the one decision ------------------------------------------------------------------------------
    def ensure(self, lora=None, profile="base-model"):
        """-> (status, info). status: ready (info = adapters list) | loading | busy_gpu | busy_foreign | busy_lease |
        failed. profile: base-model (27B + LoRAs) or a [gateway.models] name; a different running model is switched."""
        with self.lock:
            h = self.health()
            st = self.state() or {}
            req = st.get("request") or {}
            native_req = native.is_native(req)
            if native_req and h == "ok":
                if not self.owned(st) or not serve.pid_alive(st.get("pid")):
                    return "busy_foreign", MSG_FOREIGN_START
                if not self._native_healthy(req):
                    h = "native identity or readiness pending"
            if h == "ok":
                if self.loading_since is not None:
                    self.last_load_s = round(self.clock() - self.loading_since, 1)
                    log.info("8098 healthy after %.1f s", self.last_load_s)
                    self.loading_since = None
                    self.model_ready_at = self.last_activity = self.clock()   # the requester gets its turn first
                mine = self.owned(st)
                if self.guard and mine and self.guard.blocked():
                    return "maintainer_busy", self.guard.blocked()
                codes = list(st.get("codes") or [])
                loaded = serve.loaded_model(st)
                if loaded != profile:
                    return self.switch(st, loaded, profile, extra=[lora] if lora else None)
                if profile != "base-model":
                    return "ready", []
                if not mine and not self.gw["share_foreign"]:
                    return "busy_foreign", MSG_FOREIGN.format(lora=lora or "底座", have=",".join(codes) or "-")
                if lora and lora not in codes:
                    if mine and self.inflight == 0 and not self.busy_slots() and not self.held():
                        refused = self._guard_before_stop(profile)
                        if refused:
                            return refused
                        log.info("restart owned 8098 to add %s", lora)
                        bad = self._stop_checked()
                        if bad:
                            return "failed", MSG_FAILED.format(why=bad)
                        return self._start(extra=codes + [lora])
                    return "busy_foreign", MSG_FOREIGN.format(lora=lora, have=",".join(codes) or "-")
                return "ready", self.adapters(st)
            # not healthy
            if self.loading_since is not None:
                tmo = float(self._pv(self.loading_profile, "load_timeout_s"))
                st0 = self.state() or {}
                dead_early = ((st0.get("request") or {}).get("requested") == self.loading_token
                              and not serve.pid_alive(st0.get("pid")) and self.loading_token)
                if dead_early or self.clock() - self.loading_since > tmo:
                    why = ("載入程序提早結束（看 native_runs 內 watchdog_result.json）" if dead_early else
                           f"{int(tmo)} 秒內沒有 healthy（看 logs\\tryout_{self.port}.log）")
                    self.loading_since = None
                    log.warning("8098 load failed: %s", why)
                    bad = self._stop_checked()
                    self.guard_free()
                    return "failed", MSG_FAILED.format(why=why + (f"；清理：{bad}" if bad else ""))
                return "loading", self._loading_msg()
            if self.guard and self.guard.blocked(profile):   # same reason again: no new load attempt
                return "maintainer_busy", self.guard.blocked(profile)
            if self.held():   # the GPU is lent out (ComfyUI etc.): do not start 8098 under it
                return "busy_gpu", self.hold_msg()
            if serve.native_pending(st):
                # 2026-12-09 (maintainer): Keep a live owned native process in loading while readiness recovers.
                if self.owned(st) and serve.pid_alive(st.get("pid")):
                    if self.loading_since is None:
                        self.loading_since = self.clock()
                        self.loading_profile = profile
                    return "loading", self._loading_msg()
                return "failed", MSG_FAILED.format(why="原生後端尚未證明釋卡，禁止重新載入")
            if self.listeners():  # someone else's llama-server is coming up (or hung): never start a second one
                return "busy_foreign", MSG_FOREIGN_START
            running, cur = self.queue_running()
            if running:
                return "busy_gpu", MSG_GPU.format(why=f"訓練佇列執行中（{cur or '換項中'}）")
            # 2026-12-10 (maintainer): All profiles need configured actual free VRAM; training queue checks remain above.
            ok, why = self._gpu_room(profile)
            if not ok:
                return "busy_gpu", MSG_GPU.format(why=why)
            return self._start(extra=[lora] if lora else None, profile=profile)

    def ensure_request(self, lora, profile):
        with self.lock:
            status, info = self.ensure(lora, profile)
            if status == "ready":
                self.begin()
            return status, info

    def begin(self):
        with self.lock:
            self.inflight += 1
            self.last_activity = self.clock()

    def end(self):
        with self.lock:
            self.inflight = max(0, self.inflight - 1)
            self.last_activity = self.clock()

    def tick(self):
        """Idle stop. Returns the reason string when it stopped 8098, else None."""
        with self.lock:
            if self.inflight:
                return None
            st = self.state() or {}
            req = st.get("request") or {}
            if self.loading_since is not None:
                if not native.is_native(req):
                    return None
                if self._native_healthy(req) and serve.pid_alive(st.get("pid")):
                    self.last_load_s = round(self.clock() - self.loading_since, 1)
                    self.loading_since = None
                    self.model_ready_at = self.last_activity = self.clock()
                    return None
                if not serve.pid_alive(st.get("pid")) or self.clock() - self.loading_since > float(self._pv(self.loading_profile, "load_timeout_s")):
                    self.loading_since = None
                    bad = self._stop_checked()
                    self.guard_free()
                    return f"native startup ended: {bad or 'stopped'}"
                return None
            if self.health() != "ok":
                return None
            if not self.owned(st):
                return None
            if self.clock() < self.lease_until:   # an agent run / loop holds it (llmt agent talks to 8098 directly)
                return None
            idle = self.clock() - self.last_activity
            reason = None
            limit_min = float(self._pv(serve.loaded_model(st), "idle_stop_min"))
            if idle >= limit_min * 60:
                reason = f"idle {idle / 60:.1f} min"
            elif idle >= float(self.gw["yield_idle_s"]) and self.queue_waiting_gpu():
                reason = f"training queue waits for the GPU, idle {idle:.0f} s"
            if not reason:
                return None
            if self.busy_slots():  # someone uses 8098 directly (try-out page, agent run): leave it
                self.last_activity = self.clock()
                return None
            log.info("stop owned 8098: %s", reason)
            bad = self._stop_checked()
            if bad:
                log.warning("idle stop incomplete: %s", bad)
                return None
            self._adapters_key, self._adapters = None, []
            self.guard_free()
            return reason

    def warmup(self, loras=(), lease_s=0, by=None):
        """release /admin/warmup: make sure 8098 runs with these LoRAs, started with the gateway profile when it is off.
        -> (status, info) like ensure(); also sets a lease so the idle stop leaves it alone (agent runs bypass us)."""
        loras = [x for x in loras or [] if x and x != "base"]
        with self.lock:
            h = self.health()
            if h == "ok":
                st = self.state()
                codes = list(st.get("codes") or [])
                loaded = serve.loaded_model(st)
                if loaded != "base-model":   # release: a whole-model profile is running; agent runs need the LoRA set
                    return self.switch(st, loaded, "base-model", extra=loras)
                missing = [x for x in loras if x not in codes]
                if missing:
                    if self.owned(st) and self.inflight == 0 and not self.busy_slots() and self.clock() >= self.lease_until \
                            and not self.held():
                        refused = self._guard_before_stop("base-model")
                        if refused:
                            return refused
                        log.info("warmup: restart owned 8098 to add %s", missing)
                        self.stop_fn()
                        return self._start(extra=codes + missing)
                    return "busy_foreign", MSG_FOREIGN.format(lora=",".join(missing), have=",".join(codes) or "-")
            elif self.loading_since is None and not self.listeners():
                if self.held():
                    return "busy_gpu", self.hold_msg()
                running, cur = self.queue_running()
                if running:
                    return "busy_gpu", MSG_GPU.format(why=f"訓練佇列執行中（{cur or '換項中'}）")
                # 2026-12-10 (maintainer): Warmup admission also uses the base model's actual free-VRAM requirement.
                ok, why = self._gpu_room("base-model")
                if not ok:
                    return "busy_gpu", MSG_GPU.format(why=why)
                return self._start(extra=loras)
            status, info = self.ensure(loras[0] if loras else None)
            if status == "ready" and lease_s:
                self.lease_until = max(self.lease_until, self.clock() + float(lease_s))
                self.lease_by = by
                self.last_activity = self.clock()
                self._persist()
            return status, info

    def held(self):
        return self.clock() < self.hold_until

    def hold_msg(self):
        left = max(1, int((self.hold_until - self.clock()) // 60) + 1)
        return MSG_HOLD.format(by=self.hold_by or "別的工作", m=left)

    def _persist(self):
        """Lease and hold survive a gateway restart (agent runs keep talking to 8098 directly meanwhile)."""
        if not self.persist_path:
            return
        now, wall = self.clock(), time.time()
        d = {"lease_until": wall + max(0.0, self.lease_until - now), "lease_by": self.lease_by,
             "hold_until": wall + max(0.0, self.hold_until - now), "hold_by": self.hold_by, "written": util.now()}
        try:
            util.write_json(self.persist_path, d)
        except Exception as e:  # never break a request over bookkeeping
            log.warning("lease persist failed: %s", e)

    def _restore(self):
        try:
            d = util.read_json(self.persist_path, None) if self.persist_path and self.persist_path.is_file() else None
        except Exception:
            d = None
        if not d:
            return
        now, wall = self.clock(), time.time()
        if float(d.get("lease_until") or 0) > wall:
            self.lease_until, self.lease_by = now + float(d["lease_until"]) - wall, d.get("lease_by")
        if float(d.get("hold_until") or 0) > wall:
            self.hold_until, self.hold_by = now + float(d["hold_until"]) - wall, d.get("hold_by")

    def release(self, by=None, stop=False, hold_s=None):
        """release /admin/release: drop the lease; stop=True also stops a gateway-started, idle 8098 (e.g. before t3
        needs the GPU for ComfyUI). Never touches someone else's 8098. hold_s (seconds): the gateway will not start
        8098 for that long (0 lifts an earlier hold), so nothing grabs the GPU between the stop and ComfyUI loading."""
        with self.lock:
            self.lease_until, self.lease_by = 0.0, None
            if hold_s is not None:
                self.hold_until = self.clock() + float(hold_s) if float(hold_s) > 0 else 0.0
                self.hold_by = by if float(hold_s) > 0 else None
            self._persist()
            st = self.state() or {}
            if not stop or (self.health() != "ok" and not serve.native_pending(st)):
                return "released" + (f" (hold {int(float(hold_s) // 60)} min)" if hold_s else "")
            if not self.owned(self.state()):
                return "released (8098 is not ours: left running)"
            if self.inflight or (self.health() == "ok" and self.busy_slots()):
                return "released (8098 busy: not stopped)"
            bad = self._stop_checked()
            if bad:
                return f"released (8098 cleanup unverified: {bad})"
            self.loading_since, self.loading_profile = None, None
            self._adapters_key, self._adapters = None, []
            self.guard_free()
            return "released and stopped"

    def slot_ctx(self, st=None):
        """Context per slot of the running 8098 (request ctx / parallel, else [serve])."""
        st = st if st is not None else (self.state() or {})
        req = st.get("request") or {}
        ctx = int(req.get("ctx") or self.cfg.serve.get("ctx") or 0)
        par = int(req.get("parallel") or self.cfg.serve.get("parallel") or 1)
        return ctx // max(1, par)

    def snapshot(self):
        # A health read is observational. Do not wait behind a long model switch, start, or release operation.
        h = self.health()
        st = self.state() if h == "ok" else {}
        return {"backend_port": self.port, "backend_health": h, "owned": self.owned(st) if st else None,
                "model": serve.loaded_model(st) if st else None,
                "loaded_loras": st.get("codes"), "loading": self.loading_since is not None,
                "inflight": self.inflight, "idle_s": round(self.clock() - self.last_activity),
                "idle_stop_min": self.gw["idle_stop_min"], "last_load_s": self.last_load_s,
                "lease_s_left": max(0, round(self.lease_until - self.clock())), "lease_by": self.lease_by,
                "hold_s_left": max(0, round(self.hold_until - self.clock())), "hold_by": self.hold_by,
                "slot_ctx": self.slot_ctx(st) if st else None}


def _get_json(port, path, timeout=5):
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        c.close()
        return json.loads(body.decode("utf-8")) if r.status == 200 else None
    except Exception:
        return None


def _slots_busy(port, req=None):
    req = req or {}
    if req.get("kind") == "native_sglang":
        info = _get_json(port, "/v1/loads?include=core") or {}
        ranks = info.get("loads") or []
        return not ranks or any(row.get("num_running_reqs") != 0 or row.get("num_waiting_reqs") != 0 for row in ranks)
    slots = _get_json(port, "/slots")
    if req.get("kind") == "native_strata" and not isinstance(slots, list):
        return True
    return bool(slots) and any(x.get("is_processing") for x in slots if isinstance(x, dict))


# ------------------------------------------------------------------------------------------- usage (no text)
def usage_of(obj):
    """(prompt_tokens, completion_tokens) from an OpenAI usage block or llama.cpp timings."""
    if not isinstance(obj, dict):
        return None, None
    u = obj.get("usage") or {}
    t = obj.get("timings") or {}
    return u.get("prompt_tokens", t.get("prompt_n")), u.get("completion_tokens", t.get("predicted_n"))


def usage_from_sse_tail(tail):
    """Scan the last bytes of an SSE stream for the final chunk carrying usage/timings."""
    pt = ct = None
    for line in tail.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line.startswith("data:") and ("usage" in line or "timings" in line):
            try:
                a, b = usage_of(json.loads(line[5:].strip()))
            except ValueError:
                continue
            pt, ct = a if a is not None else pt, b if b is not None else ct
    return pt, ct


# ------------------------------------------------------------------------------------------- trajectories (release)
KEY_PREFIX = "(?:" + "|".join(re.escape(x) for x in ("sk" + "-", "ghp" + "_", "gho" + "_", "xoxb-", "xoxp-", "AI" + "za")) + ")"
SECRET_SUBS = [(re.compile(p, re.I), r) for p, r in (
    (r"(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***"),
    (r"\b" + KEY_PREFIX + r"[A-Za-z0-9_\-]{8,}", "***"),
    (r"((?:password|passwd|pwd|token|api[_-]?key|secret|cookie)\\?[\"']?\s*[=:]\s*\\?[\"']?)[^\s\"'\\,;&]+", r"\1***"))]
ARG_CAP = 2000


def redact(s):
    """Mask key-looking strings in tool-call arguments before they are written anywhere."""
    s = str(s)
    for rx, rep in SECRET_SUBS:
        s = rx.sub(rep, s)
    return s


class ToolCalls:
    """Collect what the model answered (tool calls, finish reason, text length) from a JSON reply or an SSE stream.
    Text itself is never kept - only its length."""

    def __init__(self):
        self.calls, self.finish, self.content_chars, self._buf = {}, None, 0, b""

    def _choice(self, ch, delta_key):
        d = ch.get(delta_key) or {}
        self.content_chars += len(d.get("content") or "")
        for i, t in enumerate(d.get("tool_calls") or []):
            k = t.get("index", i)
            c = self.calls.setdefault(k, {"name": "", "arguments": ""})
            f = t.get("function") or {}
            c["name"] = c["name"] or (f.get("name") or "")
            if len(c["arguments"]) < ARG_CAP * 2:
                c["arguments"] += f.get("arguments") or ""
        if ch.get("finish_reason"):
            self.finish = ch["finish_reason"]

    def feed_json(self, obj):
        for ch in (obj or {}).get("choices") or []:
            self._choice(ch, "message")

    def feed_sse(self, chunk):
        self._buf += chunk
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            line = line.strip()
            if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                continue
            try:
                obj = json.loads(line[5:].strip().decode("utf-8"))
            except ValueError:
                continue
            for ch in obj.get("choices") or []:
                self._choice(ch, "delta")

    def summary(self):
        return [{"name": c["name"], "arguments": redact(c["arguments"])[:ARG_CAP]}
                for _, c in sorted(self.calls.items())]


SMALL_SLOT = 16384
MSG_SMALL_SLOT = "目前 8098 由他框以小槽啟動（每槽 {slot} token），長提示放不下；請 serve stop 後重試（之後由閘道設定起）"


def small_slot_note(g, raw):
    """release (Fable 11-04): a 400 from someone else's small-slot 8098 gets a Chinese explanation appended."""
    try:
        st = g.backend.state() or {}
        if g.backend.owned(st):
            return raw
        slot = g.backend.slot_ctx(st)
        if not slot or slot >= SMALL_SLOT:
            return raw
        obj = json.loads(raw.decode("utf-8"))
        err = obj.get("error") if isinstance(obj.get("error"), dict) else {"message": str(obj.get("error") or "")}
        err["message"] = (str(err.get("message") or "") + "｜" + MSG_SMALL_SLOT.format(slot=slot)).lstrip("｜")
        obj["error"] = err
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:  # never break the reply over a note
        return raw


def episode_key(messages):
    """Stable id of a conversation (sha1 of the first user message, 12 hex) - groups the turns of one task
    without storing the message."""
    for m in messages or []:
        if m.get("role") == "user":
            c = m.get("content")
            c = json.dumps(c, ensure_ascii=False) if not isinstance(c, str) else c
            return hashlib.sha1(c.encode("utf-8")).hexdigest()[:12]
    return None


def tool_result_stats(messages):
    """(tool results in the request, how many look like errors) - counts only."""
    n = err = 0
    for m in messages or []:
        if m.get("role") == "tool":
            n += 1
            c = m.get("content")
            c = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
            if re.match(r"\s*(ERROR|Error:|error:|\{\s*\"error\")", c[:200]):
                err += 1
    return n, err


# ------------------------------------------------------------------------------------------- HTTP server
class Gateway:
    def __init__(self, cfg, gw=None, backend=None, models=None, upstream_port=None, log_path=None):
        self.cfg = cfg
        self.gw = gw or settings(cfg)
        self.backend = backend or Backend(cfg, self.gw)
        self.models = models or ModelMap(cfg, self.gw)
        self.upstream_port = int(upstream_port or cfg.ports["tryout"])
        self.log_path = Path(log_path) if log_path else cfg.logs_dir / "gateway_8099.jsonl"
        self.started = util.now()
        self._log_lock = threading.Lock()
        self.keys = load_keys(self.gw)
        self.fifo = FifoGate(int(self.gw.get("parallel") or 1))
        self.remote_lock = threading.RLock()

    def remote_control(self, profile, conf, action):
        """Control only the explicitly managed p1 model service over the configured SSH alias."""
        target = str(conf.get("ssh_target") or "workstation")
        script = str(conf.get("controller") or "")
        if not script:
            return "failed", "p1 \u9060\u7aef\u63a7\u5236\u8173\u672c\u672a\u8a2d\u5b9a"
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", target,
               "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", script, "-Action", action, "-Model", profile]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=float(conf.get("control_timeout_s") or 900), creationflags=util.NOWIN)
        except Exception as e:
            return "failed", f"p1 SSH \u63a7\u5236\u5931\u6557\uff08{type(e).__name__}\uff09"
        lines = [x.strip() for x in (r.stdout or "").splitlines() if x.strip().startswith("{")]
        if r.returncode or not lines:
            return "failed", "p1 SSH \u63a7\u5236\u672a\u56de\u50b3\u72c0\u614b" + (f"\uff1a{(r.stderr or r.stdout or '')[-500:]}" if r.returncode else "")
        try:
            obj = json.loads(lines[-1])
        except ValueError:
            return "failed", "p1 SSH ????????"
        return str(obj.get("status") or "failed"), str(obj.get("message") or "")

    def authorized(self, client_addr, header):
        """-> (ok, who). Loopback passes without a key (loopback_no_token). Others must be inside lan_allow AND send
        `Authorization: Bearer <key>` matching one of the configured keys; `who` is the key's name, never the key."""
        if is_loopback(client_addr) and self.gw.get("loopback_no_token", True):
            return True, "loopback"
        if not is_loopback(client_addr) and not in_subnet(client_addr, self.gw.get("lan_allow") or "0.0.0.0/32"):
            return False, "outside_lan_allow"
        h = (header or "").strip()
        given = (h[7:].strip() if h.lower().startswith("bearer ") else "").encode("utf-8")
        for name, k in self.keys.items():
            if given and hmac.compare_digest(given, k.encode("utf-8")):
                return True, name
        return False, "bad_or_missing_key"

    def record(self, **kw):
        """One jsonl line per request: model, LoRA, status, tokens, seconds. Never message text."""
        kw = {"ts": util.now(), **kw}
        with self._log_lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(kw, ensure_ascii=False) + "\n")

    def traj_path(self):
        return Path(self.cfg.root) / "agent_runs" / "gateway_traj" / (time.strftime("%Y%m%d") + ".jsonl")

    def trajectory(self, rec, body, tc, status, secs):
        """release trajectory hook: one line per tool-bearing request -> <root>/agent_runs/gateway_traj/YYYYMMDD.jsonl.
        Model, LoRA, client name, offered tool names, the tool calls the model made (arguments redacted, capped),
        finish reason, counts. No message text. verdict stays "unjudged" (the gateway cannot judge a task;
        `llmt curate` counts these but trains only on judged runs)."""
        msgs = body.get("messages") or []
        n_res, n_err = tool_result_stats(msgs)
        line = {"ts": util.now(), "source": "gateway", "model": rec.get("model"), "lora": rec.get("lora"),
                "client": rec.get("client"), "episode": episode_key(msgs), "turn": sum(1 for m in msgs if m.get("role") == "assistant"),
                "n_messages": len(msgs), "tools_offered": sorted({(t.get("function") or {}).get("name", "") for t in body.get("tools") or []}),
                "tool_results": n_res, "tool_errors": n_err, "status": status, "secs": secs,
                "tool_calls": tc.summary() if tc else [], "finish_reason": tc.finish if tc else None,
                "content_chars": tc.content_chars if tc else None, "verdict": "unjudged"}
        p = self.traj_path()
        with self._log_lock:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def make_server(self, host=None, port=None):
        gwy = self

        class Handler(_Handler):
            gateway = gwy

        srv = _Server((host or self.gw["bind"], int(self.gw["port"] if port is None else port)), Handler)
        return srv

    def guard_loop(self, stop_event):
        every = float(self.backend.guard.c["watch_interval_s"])
        while not stop_event.is_set():
            t = time.monotonic()
            try:
                why = self.backend.guard_tick()
                if why:
                    self.record(event="guard_unload", why=why)
            except Exception:
                log.exception("guard tick failed")
            stop_event.wait(max(1.0, every - (time.monotonic() - t)))

    def ticker(self, stop_event):
        while not stop_event.wait(float(self.gw["tick_s"])):
            try:
                r = self.backend.tick()
                if r:
                    self.record(event="idle_stop", reason=r)
            except Exception as e:  # the ticker must never die
                log.exception("tick failed: %s", e)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows SO_REUSEADDR would let a second gateway bind the same port

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _Handler(BaseHTTPRequestHandler):
    gateway = None
    server_version = "llmt-gateway/1"

    def log_message(self, fmt, *args):  # pythonw has no stderr; access lines go to the module logger
        log.debug("%s %s", self.address_string(), fmt % args)

    # --- replies -----------------------------------------------------------------------------------------
    def _json(self, code, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg, typ, headers=None):
        self._json(code, {"error": {"message": msg, "type": typ, "code": typ}}, headers)

    def _auth_ok(self):
        ok, who = self.gateway.authorized(self.client_address[0], self.headers.get("Authorization"))
        self.who = who
        if ok:
            return True
        self.gateway.record(event="unauthorized", client=self.client_address[0], why=who, path=self.path.split("?")[0])
        self._err(401, "需要 Authorization: Bearer <token>", "unauthorized", {"WWW-Authenticate": "Bearer"})
        return False

    # --- routes -----------------------------------------------------------------------------------------
    def do_GET(self):
        g = self.gateway
        if not self._auth_ok():
            return
        p = self.path.split("?")[0].rstrip("/")
        if p in ("/v1/models", "/models"):
            return self._json(200, g.models.listing())
        if p in ("/health", "/v1/health", ""):
            return self._json(200, {"status": "ok", "gateway": "llmt", "started": g.started,
                                    "tool_lora": g.models.tool_lora(), "queue": g.fifo.state(), **g.backend.snapshot()})
        return self._err(404, f"no route {p}", "not_found")

    def _admin(self, p):
        """release: POST /admin/warmup {"loras": [...], "lease_min": 120, "wait": true, "by": "..."} and
        POST /admin/release {"stop": false}. Loopback only (workstation reaches it through ssh), keys never accepted."""
        g = self.gateway
        if not is_loopback(self.client_address[0]):
            g.record(event="admin_refused", client=self.client_address[0], path=p)
            return self._err(403, "admin 端點只收本機（127.0.0.1）", "forbidden")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except ValueError:
            return self._err(400, "body is not JSON", "invalid_request_error")
        by = str(body.get("by") or "")[:60] or None
        if p == "/admin/release":
            hold = min(float(body["hold_min"]), 120.0) * 60 if body.get("hold_min") is not None else None
            r = g.backend.release(by, bool(body.get("stop")), hold)
            g.record(event="admin_release", by=by, result=r, hold_min=body.get("hold_min"))
            return self._json(200, {"status": r, **g.backend.snapshot()})
        loras = [str(x) for x in body.get("loras") or []]
        lease = min(float(body.get("lease_min") or 0), 240.0) * 60
        t0 = time.monotonic()
        status, info = g.backend.warmup(loras, lease, by)
        while body.get("wait", True) and status == "loading" and time.monotonic() - t0 < float(g.gw["load_timeout_s"]):
            time.sleep(3)
            status, info = g.backend.warmup(loras, lease, by)
        g.record(event="admin_warmup", by=by, loras=loras, status=status, secs=round(time.monotonic() - t0, 1))
        code = 200 if status == "ready" else (500 if status == "failed" else 503)
        msg = None if status == "ready" else info
        return self._json(code, {"status": status, "message": msg, "secs": round(time.monotonic() - t0, 1),
                                 **g.backend.snapshot()})

    def do_POST(self):
        p = self.path.split("?")[0].rstrip("/")
        if p in ("/admin/warmup", "/admin/release"):
            return self._admin(p)
        if not self._auth_ok():
            return
        if p not in ("/v1/chat/completions", "/chat/completions", "/v1/completions", "/completions"):
            return self._err(404, f"no route {p}", "not_found")
        g = self.gateway
        t0 = time.monotonic()
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 32 * 1024 * 1024:
            return self._err(400, "need a JSON body (Content-Length 1..32MB)", "invalid_request_error")
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return self._err(400, "body is not JSON", "invalid_request_error")
        if not isinstance(body, dict) or not isinstance(body.get("model", ""), str):
            return self._err(400, "need a JSON object and a string model", "invalid_request_error")
        if body.get("tools") is not None and not isinstance(body.get("tools"), list):
            return self._err(400, "tools must be an array", "invalid_request_error")
        name = body.get("model") or ""
        m = g.models.resolve(name)
        rec = {"model": name, "lora": m["lora"], "path": p, "stream": bool(body.get("stream")),
               "tools": len(body.get("tools") or []), "client": getattr(self, "who", None),
               "port": self.server.server_address[1]}
        if m["kind"] == "dead":
            g.record(**rec, status=404, why="dead_model")
            return self._err(404, DEAD_MSG.format(name=name), "model_not_found")
        if m["kind"] == "unknown":
            have = ", ".join(x["id"] for x in g.models.listing()["data"])
            g.record(**rec, status=404, why="unknown_model")
            return self._err(404, f"沒有型號 {name}；可用：{have}", "model_not_found")

        pcfg = ((g.gw.get("models") or {}).get(m.get("profile")) or {}) if m["kind"] == "model" else {}
        if pcfg.get("prompt_guard"):   # small verified context: decide before any model is loaded
            if not p.endswith("/chat/completions"):
                return self._err(400, q4_chat_hint(pcfg), "invalid_request_error")
            try:
                bad, allowed, est = budget_check(body, pcfg)
            except ValueError as e:
                return self._err(400, str(e), "invalid_request_error")
            rec["est_prompt"] = est
            if bad:
                g.record(**rec, status=400, why="context_guard")
                return self._err(400, bad, "context_length_exceeded")
            body["max_tokens"] = allowed
            body.pop("max_completion_tokens", None)
            # 2026-12-09 (maintainer): Preserve agent tools for native proxy profiles.
            if not pcfg.get("agent"):
                body.pop("tools", None)
            body.update(pcfg["request_defaults"])
            rec["max_tokens"] = allowed

        # 2026-12-11 (maintainer): kind = "remote" forwards to a model on another machine (P1Q4 on p1 Strata) - no local
        # load, no local GPU queue; the remote server keeps its own single slot.
        if pcfg.get("kind") == "remote":
            rec["profile"] = m["profile"]
            with g.remote_lock:  # p1 exposes one model slot; switch/ensure and stream stay serialized
                status, info = g.remote_control(m["profile"], pcfg, "ensure")
                if status != "ready":
                    code = 503 if status == "busy" else 502
                    g.record(**rec, status=code, why=status)
                    return self._err(code, info or "p1 \u670d\u52d9\u672a\u5c31\u7dd2", "p1_busy" if status == "busy" else "p1_control_error",
                                     {"Retry-After": "60" if status == "busy" else "30"})
                body.pop("lora", None)
                body["model"] = str(pcfg.get("alias") or m["profile"])
                merge_defaults(body, pcfg.get("request_defaults"))
                for k in pcfg.get("drop_fields") or []:
                    body.pop(k, None)
                if body.get("stream"):
                    so = dict(body.get("stream_options") or {})
                    so.setdefault("include_usage", True)
                    body["stream_options"] = so
                try:
                    return self._proxy(p if p.startswith("/v1") else "/v1" + p, body, rec, t0)
                finally:
                    g.remote_control(m["profile"], pcfg, "touch")

        # 2026-12-09 (maintainer): Only native SGLang candidates share slots; every other profile keeps one gateway slot.
        prof = m.get("profile") or "base-model"
        parallel = (int(pcfg.get("parallel") or 1)
                    if pcfg.get("kind") == "native_sglang" and pcfg.get("model_path_wsl") else 1)
        ok, ahead = g.fifo.enter(float(g.gw["queue_wait_s"]), int(g.gw["queue_max"]), prof, parallel)
        if not ok:   # FIFO head blocks later requests when its profile cannot enter the running model.
            g.record(**rec, status=503, why="gateway_queue", ahead=ahead)
            return self._err(503, MSG_QUEUE.format(n=ahead, s=30), "busy_queue", {"Retry-After": "30"})
        reserved = False
        try:
            rec["profile"] = prof
            status, info = g.backend.ensure_request(m["lora"], prof)
            hold_until = t0 + float(g.gw["hold_s"])
            while status == "loading" and time.monotonic() < hold_until:
                time.sleep(3)
                status, info = g.backend.ensure_request(m["lora"], prof)
            reserved = status == "ready"
            if status != "ready":
                code = 500 if status == "failed" else 503
                retry = str(int(g.backend._pv(prof, "eta_s", "load_eta_s"))) if status == "loading" else ("30" if status == "busy_switch" else "120")
                if status == "maintainer_busy":
                    retry = str(g.backend.guard.retry_s(prof))
                g.record(**rec, status=code, why=status)
                return self._err(code, info, status, {"Retry-After": retry})

            if m["kind"] == "model":   # whole-model profile: no adapters, its own alias
                body.pop("lora", None)
                body["model"] = str(((g.gw.get("models") or {}).get(prof) or {}).get("alias") or prof)
                merge_defaults(body, ((g.gw.get("models") or {}).get(prof) or {}).get("request_defaults"))
                # 2026-12-09 (maintainer): a profile can drop client fields its template rejects (Hy4: Hermes' reasoning_effort "medium").
                for k in ((g.gw.get("models") or {}).get(prof) or {}).get("drop_fields") or []:
                    body.pop(k, None)
            else:
                lf, hit = lora_field(info, m["lora"])
                if not hit:
                    g.record(**rec, status=503, why="lora_not_in_adapters")
                    return self._err(503, MSG_FOREIGN.format(lora=m["lora"], have="（/lora-adapters 對不上）"),
                                     "busy_foreign", {"Retry-After": "120"})
                body["lora"] = lf
                body["model"] = str(g.cfg.serve.get("alias") or body.get("model"))
            if "messages" in body and m["system_prefix"]:
                body["messages"] = apply_system_prefix(body["messages"], m["system_prefix"])
            if body.get("stream"):
                so = dict(body.get("stream_options") or {})
                so.setdefault("include_usage", True)
                body["stream_options"] = so
            self._proxy(p if p.startswith("/v1") else "/v1" + p, body, rec, t0)
        finally:
            if reserved:
                g.backend.end()
            g.fifo.leave()

    def _maintainer_cut(self, rec, t0):
        """The guard took the model away while this request was waiting for its answer: say so plainly."""
        g = self.gateway
        g.record(**{**rec, "why": "maintainer_busy_unloaded"}, status=503, secs=round(time.monotonic() - t0, 2))
        return self._err(503, g.backend.unload_msg, "maintainer_busy", {"Retry-After": str(g.backend.guard.retry_s())})

    def _proxy(self, path, body, rec, t0):
        g = self.gateway
        started = g.backend.clock()
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            conf = (g.gw.get("models") or {}).get(rec.get("profile")) or {}
            timeout = float(g.gw["upstream_timeout_s"])
            is_native = native.is_native(conf)
            if is_native:
                timeout = min(timeout, 180.0)
            deadline = time.monotonic() + timeout
            remote = conf.get("kind") == "remote"
            host, port = (str(conf["remote_host"]), int(conf["remote_port"])) if remote else ("127.0.0.1", g.upstream_port)
            c = http.client.HTTPConnection(host, port, timeout=timeout)
            c.request("POST", path, body=data, headers={"Content-Type": "application/json"})
            r = c.getresponse()
        except (OSError, http.client.HTTPException) as e:
            c.close()
            if not remote and g.backend.unloaded_since(started):
                return self._maintainer_cut(rec, t0)
            g.record(**rec, status=502, why=f"upstream {type(e).__name__}", secs=round(time.monotonic() - t0, 2))
            return self._err(502, (f"{host}:{port} 連不上（{type(e).__name__}），稍後再試" if remote else f"8098 連不上（{type(e).__name__}），稍後再試"), "upstream_error", {"Retry-After": "30"})
        ttfb = round(time.monotonic() - t0, 2)
        ctype = r.getheader("Content-Type", "application/json")
        if "text/event-stream" in ctype:
            self.send_response(r.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            tail = b""
            tc = ToolCalls() if body.get("tools") else None
            try:
                while True:
                    if is_native and time.monotonic() >= deadline:
                        raise TimeoutError("native response deadline")
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    tail = (tail + chunk)[-16384:]
                    if tc:
                        tc.feed_sse(chunk)
            except (OSError, http.client.HTTPException) as e:
                rec["why"] = f"stream cut {type(e).__name__}"
            c.close()
            if not remote and g.backend.unloaded_since(started) and b"[DONE]" not in tail:
                rec["why"] = "maintainer_busy_unloaded"
                err = {"error": {"message": g.backend.unload_msg, "type": "maintainer_busy", "code": "maintainer_busy"}}
                try:
                    self.wfile.write(("\n\ndata: " + json.dumps(err, ensure_ascii=False) + "\n\ndata: [DONE]\n\n")
                                     .encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    pass
            pt, ct = usage_from_sse_tail(tail)
        else:
            try:
                raw = r.read()
            except (OSError, http.client.HTTPException) as e:
                c.close()
                if not remote and g.backend.unloaded_since(started):
                    return self._maintainer_cut(rec, t0)
                g.record(**rec, status=502, why=f"upstream {type(e).__name__}", secs=round(time.monotonic() - t0, 2))
                return self._err(502, f"8098 回覆中斷（{type(e).__name__}），稍後再試", "upstream_error", {"Retry-After": "30"})
            c.close()
            if r.status == 400:
                raw = small_slot_note(g, raw)
            tc = None
            try:
                obj = json.loads(raw.decode("utf-8"))
                pt, ct = usage_of(obj)
                if body.get("tools"):
                    tc = ToolCalls()
                    tc.feed_json(obj)
            except ValueError:
                pt = ct = None
            self.send_response(r.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        secs = round(time.monotonic() - t0, 2)
        g.record(**rec, status=r.status, prompt_tokens=pt, completion_tokens=ct, ttfb_s=ttfb, secs=secs)
        if body.get("tools") and g.gw.get("traj", True):
            try:
                g.trajectory(rec, body, tc, r.status, secs)
            except Exception as e:  # a trajectory write must never break a reply
                log.warning("trajectory write failed: %s", e)


# ------------------------------------------------------------------------------------------- CLI
def serve_forever(cfg, host=None, port=None):
    """`llmt gateway serve`: what LLMT_Gateway_8099 runs. Exits 0 at once when the port is already taken."""
    gw = settings(cfg)
    if host:
        gw["bind"] = host
    port = int(port or gw["port"])
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=str(cfg.logs_dir / "gateway_8099.log"), level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        check_bind(gw)
    except SystemExit as e:
        log.error("%s", e)
        raise
    taken = serve.port_listeners(port)
    if taken:
        log.info("port %s already LISTENING by %s; not starting a second gateway", port, taken)
        print(f"port {port} already LISTENING by {taken}")
        return 0
    g = Gateway(cfg, gw)
    try:
        srv = g.make_server(gw["bind"], port)
    except OSError as e:
        log.info("bind %s failed (%s); another gateway won the race", port, e)
        return 0
    extra = []
    for b in gw.get("lan_binds") or []:  # same Gateway/Backend: one idle clock, one ownership view of 8098
        h, p = parse_bind(b)
        try:
            s2 = g.make_server(h, p)
        except OSError as e:  # e.g. the LAN address changed: keep serving loopback, say so in the log
            log.error("lan bind %s failed: %s", b, e)
            g.record(event="lan_bind_failed", bind=b, why=type(e).__name__)
            continue
        threading.Thread(target=s2.serve_forever, daemon=True, name=f"gateway-{b}").start()
        extra.append(b)
    stop = threading.Event()
    threading.Thread(target=g.ticker, args=(stop,), daemon=True, name="gateway-ticker").start()
    if g.backend.guard:
        threading.Thread(target=g.guard_loop, args=(stop,), daemon=True, name="gateway-guard").start()
        log.info("maintainer-first guard on: %s", {k: g.backend.guard.c[k] for k in (
            "engine_pct", "vram_max_mib", "resident_vram_max_mib", "watch_interval_s", "cooldown_s", "claim_file")})
    log.info("gateway listening on %s:%s %s -> 8098 (pid %s, %d LAN keys)", gw["bind"], port, extra,
             __import__("os").getpid(), len(g.keys))
    g.record(event="gateway_start", port=port, lan=extra, lan_keys=sorted(g.keys))
    try:
        srv.serve_forever()
    finally:
        stop.set()
    return 0


def task_xml(cfg, user_id="workstation\\workstation"):
    """LLMT_Gateway_8099: at logon + every 5 minutes (IgnoreNew keeps the one instance), no run-time limit."""
    pyw = str(cfg.pythonw).replace("/", "\\")
    run = str(cfg.deploy_dir / "llmt_run.py").replace("/", "\\")
    start = time.strftime("%Y-%m-%dT%H:%M:00")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>llmt gateway (release)</Author>
    <Description>llmt gateway 127.0.0.1:8099 (OpenAI compatible) in front of the GPU try-out server 8098. Workorder 10, 2026-11-03.</Description>
    <URI>\\{TASK}</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user_id}</UserId>
    </LogonTrigger>
    <TimeTrigger>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user_id}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>"{pyw}"</Command>
      <Arguments>"{run}" gateway serve</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def install_task(cfg, out_dir=None, dry_run=False, user_id="workstation\\workstation", run=None):
    """Create/replace LLMT_Gateway_8099 from task_xml, then save `schtasks /query /xml` next to it as the record."""
    import subprocess
    run = run or subprocess.run
    gw = settings(cfg)
    xml = task_xml(cfg, user_id)
    out = Path(out_dir) if out_dir else cfg.logs_dir
    out.mkdir(parents=True, exist_ok=True)
    src = out / f"{TASK}.create.xml"
    src.write_text(xml, encoding="utf-16")
    if dry_run:
        print(xml)
        return 0
    taken = serve.port_listeners(int(gw["port"]))
    if taken:
        print(f"port {gw['port']} is LISTENING by {taken}; check it is not someone else before installing")
        return 4
    r = run(["schtasks", "/create", "/tn", TASK, "/xml", str(src), "/f"], capture_output=True, text=True,
            creationflags=util.NOWIN)
    print(f"schtasks /create rc={r.returncode} {r.stdout.strip()} {r.stderr.strip()}")
    if r.returncode:
        return r.returncode
    q = run(["schtasks", "/query", "/tn", TASK, "/xml"], capture_output=True, text=True, creationflags=util.NOWIN)
    clean = "\n".join(l.rstrip("\r") for l in q.stdout.splitlines() if l.strip()) + "\n"  # schtasks emits \r\r\n
    util.write_text(out / f"{TASK}.registered.xml", clean)
    r2 = run(["schtasks", "/run", "/tn", TASK], capture_output=True, text=True, creationflags=util.NOWIN)
    print(f"schtasks /run rc={r2.returncode}; record {out / (TASK + '.registered.xml')}")
    return r2.returncode


FW_RULE = "LLMT_Gateway_LAN"


def firewall_cmd(gw, subnet=None):
    """The inbound rule the LAN listeners need (printed only; 11-04 Fable ruling: rule LLMT_Gateway_LAN, LAN subnet)."""
    subnet = subnet or gw.get("lan_allow") or "198.51.100.0/24"
    binds = [parse_bind(b) for b in gw.get("lan_binds") or []]
    if not is_loopback(gw["bind"]):
        binds.append((gw["bind"], int(gw["port"])))
    if not binds:
        binds = [("any", int(gw["port"]))]
    ports = ",".join(str(p) for _, p in binds)
    ips = ",".join(sorted({h for h, _ in binds if h not in ("0.0.0.0", "any", "")})) or "any"
    return (f'netsh advfirewall firewall add rule name="{FW_RULE}" dir=in action=allow protocol=TCP '
            f'localport={ports} localip={ips} remoteip={subnet} profile=any')


def status(cfg):
    gw = settings(cfg)
    s = _get_json(int(gw["port"]), "/health")
    print(json.dumps(s, ensure_ascii=False, indent=1) if s else f"gateway {gw['port']} not answering")
    return 0 if s else 1


def add_parser(sp):
    g = sp.add_parser("gateway", help="OpenAI-compatible front door on 127.0.0.1:8099 for 8098 (release)")
    g.add_argument("action", choices=["serve", "status", "install-task", "firewall-cmd"])
    g.add_argument("--host")
    g.add_argument("--port", type=int)
    g.add_argument("--out-dir", help="install-task: where the XML record goes (default <root>/logs)")
    g.add_argument("--dry-run", action="store_true")
    g.set_defaults(fn=_cmd)


def _cmd(a):
    from . import paths as P
    cfg = P.load(a.config)
    if a.action == "serve":
        return serve_forever(cfg, a.host, a.port)
    if a.action == "status":
        return status(cfg)
    if a.action == "firewall-cmd":
        print(firewall_cmd(settings(cfg)))
        print(f'# undo: netsh advfirewall firewall delete rule name="{FW_RULE}"')
        return 0
    return install_task(cfg, a.out_dir, a.dry_run)
