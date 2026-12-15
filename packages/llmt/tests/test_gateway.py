# -*- coding: utf-8 -*-
"""release llmt gateway: model map, on-demand start state machine, idle stop, GPU-busy 503, proxy (tools, stream, lora).
CPU only: fake probes, a fake upstream llama-server on an ephemeral port, no schtasks, no GPU."""
import http.client
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from _fixture import Tree

from llmt import gateway as G
from llmt import registry, serve

REG = {"loras": [
    {"name": "tool_v4_orca", "status": "active", "base": "orca"},
    {"name": "zh_j_v1_orca", "status": "active", "base": "orca"},
    {"name": "zh_b_v1_orca", "status": "active", "base": "orca"},
    {"name": "zh_old_v1_orca", "status": "archived", "base": "orca"},
    {"name": "en_b_v1", "status": "active", "base": "qwen"},
    {"name": "gone_v1_orca", "status": "active", "base": "orca", "missing_since": "2026-11-01"},
]}
CARDS = "共同規矩：先講結論。"
ADAPTERS = [{"id": 0, "path": "D:\\x\\gguf\\zh_j_v1_orca-lora-f16.gguf"},
            {"id": 1, "path": "D:\\x\\gguf\\tool_v4_orca-lora-f16.gguf"},
            {"id": 2, "path": "D:\\x\\gguf\\zh_b_v1_orca-lora-f16.gguf"}]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Fake:
    """Mutable world the Backend probes: 8098 health/state, GPU, queue, listeners, slots."""

    def __init__(self):
        self.h = "down (URLError)"
        self.st = {}
        self.gpu_ok = (True, "free")
        self.q = {"_queue": {"state": "finished", "current": None}}
        self.listen = []
        self.slots = False
        self.starts, self.stops = [], 0

    def start(self, req):
        self.starts.append(req)
        return 0

    def stop(self):
        self.stops += 1
        self.h = "down (URLError)"
        self.st = {}
        return 0

    def up(self, by=None, codes=("zh_j_v1_orca", "tool_v4_orca", "zh_b_v1_orca")):
        self.h = "ok"
        req = {"by": by} if by else {}
        self.st = {"pid": 42, "started": "t", "codes": list(codes), "request": req}


def backend(tree, fake, clock, **gw):
    s = {**G.settings(tree.cfg), **gw}
    b = G.Backend(tree.cfg, s, health=lambda: fake.h, state=lambda: fake.st, gpu=lambda: fake.gpu_ok,
                  queue=lambda: fake.q, start=fake.start, stop=fake.stop, listeners=lambda: fake.listen,
                  adapters=lambda: ADAPTERS, busy_slots=lambda: fake.slots, clock=clock)
    return b, s


class TestModelMap(unittest.TestCase):
    def setUp(self):
        self.tree = Tree()
        self.mm = G.ModelMap(self.tree.cfg, G.settings(self.tree.cfg), reg_loader=lambda: REG,
                             cards_reader=lambda p: CARDS)

    def tearDown(self):
        self.tree.cleanup()

    def test_hermes_wire_names(self):
        for n in ("base-model", "local27b", "locallocal", "local-qwen3.8-27b", "", "base-model"):
            self.assertEqual(self.mm.resolve(n)["kind"], "base", n)
        for n in ("model-b", "Qwen-Strata", "localflash", "localmodel-b"):
            self.assertEqual(self.mm.resolve(n)["kind"], "dead", n)

    def test_fixed_and_registry_loras(self):
        t = self.mm.resolve("local-tool")
        self.assertEqual((t["kind"], t["lora"], t["system_prefix"]), ("lora", "tool_v4_orca", CARDS))
        self.assertEqual(self.mm.resolve("local-interview")["lora"], "zh_j_v1_orca")
        self.assertEqual(self.mm.resolve("local-zh_b_v1_orca")["lora"], "zh_b_v1_orca")
        self.assertEqual(self.mm.resolve("local-zh_b_v1")["lora"], "zh_b_v1_orca")  # _orca suffix optional
        for n in ("local-zh_old_v1_orca", "local-en_b_v1", "local-gone_v1_orca", "gpt-4"):  # archived / other base / missing
            self.assertEqual(self.mm.resolve(n)["kind"], "unknown", n)

    def test_listing_default_is_the_8_friendly_names(self):
        data = self.mm.listing()["data"]
        self.assertEqual([x["id"] for x in data],
                         ["local27b", "local-tool", "local-interview", "local-sample",
                          "local-sample_style-sodom", "local-sample_style-juliette", "local-sample_style-justine", "local-sample_style-boudoir"])
        self.assertEqual({x["context_length"] for x in data}, {65536})   # 11-04: one 64k slot = Hermes' 65536
        for hidden in ("base-model", "local-zh_b_v1_orca"):                  # not listed, still callable
            self.assertNotIn(hidden, [x["id"] for x in data])
            self.assertNotEqual(self.mm.resolve(hidden)["kind"], "unknown")
        self.assertEqual(self.mm.resolve("local-sample_style-sodom")["lora"], "zh_a_sodom_v1_orca")
        self.assertEqual(self.mm.resolve("local-sample")["lora"], "sample_style_v1_orca")

    def test_listing_expose_all(self):
        gw = {**G.settings(self.tree.cfg), "expose_all": True}
        mm = G.ModelMap(self.tree.cfg, gw, reg_loader=lambda: REG, cards_reader=lambda p: CARDS)
        ids = [x["id"] for x in mm.listing()["data"]]
        self.assertEqual(ids[:8], G.DEFAULTS["expose"])
        self.assertIn("base-model", ids)
        self.assertIn("local-zh_b_v1_orca", ids)
        self.assertNotIn("local-zh_old_v1_orca", ids)
        self.assertNotIn("model-b", ids)

    def test_system_prefix_and_lora_field(self):
        m = G.apply_system_prefix([{"role": "system", "content": "HERMES"}, {"role": "user", "content": "hi"}], "CARD")
        self.assertEqual(m[0]["content"], "CARD\n\nHERMES")
        m = G.apply_system_prefix([{"role": "user", "content": "hi"}], "CARD")
        self.assertEqual(m[0], {"role": "system", "content": "CARD"})
        lf, hit = G.lora_field(ADAPTERS, "tool_v4_orca")
        self.assertTrue(hit)
        self.assertEqual(lf, [{"id": 0, "scale": 0.0}, {"id": 1, "scale": 1.0}, {"id": 2, "scale": 0.0}])
        lf, hit = G.lora_field(ADAPTERS, None)
        self.assertTrue(hit)
        self.assertEqual({x["scale"] for x in lf}, {0.0})
        self.assertFalse(G.lora_field(ADAPTERS, "zh_q1_v1_orca")[1])


class TestBackend(unittest.TestCase):
    def setUp(self):
        self.tree = Tree()
        self.f, self.c = Fake(), Clock()
        self.b, self.gw = backend(self.tree, self.f, self.c)

    def tearDown(self):
        self.tree.cleanup()

    def test_on_demand_start_then_ready(self):
        st, msg = self.b.ensure(None)
        self.assertEqual(st, "loading")
        self.assertIn("載入中", msg)
        req = self.f.starts[0]
        self.assertEqual((req["by"], req["ctx"], req["parallel"], req["port"], req["cache_type"]),
                         ("gateway", 65536, 1, 18098, "q8_0"))
        self.assertEqual(req["loras"], self.tree.cfg.serve["default_loras"])
        self.c.t += 40
        self.assertEqual(self.b.ensure(None)[0], "loading")  # no second start while loading
        self.assertEqual(len(self.f.starts), 1)
        self.f.up(by="gateway")
        self.c.t += 40
        st, info = self.b.ensure(None)
        self.assertEqual(st, "ready")
        self.assertEqual(info, ADAPTERS)
        self.assertEqual(self.b.last_load_s, 80.0)

    def test_requested_lora_is_added_to_the_set(self):
        self.b.ensure("zh_b_v1_orca")
        self.assertEqual(self.f.starts[0]["loras"][-1], "zh_b_v1_orca")

    def test_load_timeout(self):
        self.b.ensure(None)
        self.c.t += 901
        self.assertEqual(self.b.ensure(None)[0], "failed")

    def test_gpu_busy_never_starts(self):
        self.f.gpu_ok = (False, "python trainer running (pid [7])")
        st, msg = self.b.ensure(None)
        self.assertEqual(st, "busy_gpu")
        self.assertIn("顯卡在訓練", msg)
        self.f.gpu_ok = (True, "free")
        self.f.q = {"_queue": {"state": "running", "current": "tool_v7_orca"}}
        st, msg = self.b.ensure(None)
        self.assertEqual(st, "busy_gpu")
        self.assertIn("tool_v7_orca", msg)
        self.assertEqual(self.f.starts, [])

    def test_foreign_listener_coming_up_is_left_alone(self):
        self.f.listen = [11252]
        self.assertEqual(self.b.ensure(None)[0], "busy_foreign")
        self.assertEqual(self.f.starts, [])

    def test_foreign_server_shared_but_never_restarted(self):
        self.f.up(by=None, codes=["tool_v4_orca", "tool_v6_orca"])
        self.assertEqual(self.b.ensure("tool_v4_orca")[0], "ready")
        st, msg = self.b.ensure("zh_j_v1_orca")
        self.assertEqual(st, "busy_foreign")
        self.assertIn("zh_j_v1_orca", msg)
        self.assertEqual((self.f.starts, self.f.stops), ([], 0))
        b2, _ = backend(self.tree, self.f, self.c, share_foreign=False)
        self.assertEqual(b2.ensure(None)[0], "busy_foreign")

    def test_owned_server_restarts_to_add_lora_only_when_idle(self):
        self.f.up(by="gateway", codes=["tool_v4_orca"])
        self.b.begin()
        self.assertEqual(self.b.ensure("zh_j_v1_orca")[0], "busy_foreign")  # a request is running: no restart
        self.b.end()
        st, _ = self.b.ensure("zh_j_v1_orca")
        self.assertEqual(st, "loading")
        self.assertEqual(self.f.stops, 1)
        self.assertEqual(self.f.starts[0]["loras"][-2:], ["tool_v4_orca", "zh_j_v1_orca"])

    def test_idle_stop_only_owned_and_idle(self):
        self.f.up(by="gateway")
        self.c.t += 29 * 60
        self.assertIsNone(self.b.tick())
        self.c.t += 2 * 60
        self.b.begin()                       # in flight: never
        self.assertIsNone(self.b.tick())
        self.b.end()
        self.c.t += 31 * 60
        self.f.slots = True                  # someone uses 8098 directly: postpone
        self.assertIsNone(self.b.tick())
        self.f.slots = False
        self.c.t += 31 * 60
        self.assertIn("idle", self.b.tick())
        self.assertEqual(self.f.stops, 1)

    def test_idle_never_stops_foreign(self):
        self.f.up(by=None)
        self.c.t += 120 * 60
        self.assertIsNone(self.b.tick())
        self.assertEqual(self.f.stops, 0)

    def test_yield_to_waiting_queue(self):
        self.f.up(by="gateway")
        self.f.q = {"_queue": {"state": "running", "current": "x"}, "x": {"state": "waiting_gpu (GPU used 27000 MiB)"}}
        self.c.t += 30
        self.assertIsNone(self.b.tick())
        self.c.t += 31
        self.assertIn("queue", self.b.tick())


class Upstream(BaseHTTPRequestHandler):
    """Fake llama-server /v1/chat/completions: records the body, answers JSON or SSE."""
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        Upstream.seen.append(body)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part in ("你", "好"):
                self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'content': part}}]})}\n\n".encode())
                self.wfile.flush()
            last = {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 2}}
            self.wfile.write(f"data: {json.dumps(last)}\n\ndata: [DONE]\n\n".encode())
            return
        msg = {"role": "assistant", "content": "SECRET_REPLY"}
        if body.get("tools"):
            msg = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "report_status", "arguments": "{}"}}]}
        out = json.dumps({"choices": [{"message": msg, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 20, "completion_tokens": 5}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class TestHttp(unittest.TestCase):
    def setUp(self):
        self.tree = Tree()
        self.f, self.c = Fake(), Clock()
        b, gw = backend(self.tree, self.f, self.c)
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        mm = G.ModelMap(self.tree.cfg, gw, reg_loader=lambda: REG, cards_reader=lambda p: CARDS)
        self.log = self.tree.root / "logs" / "gw.jsonl"
        self.g = G.Gateway(self.tree.cfg, gw, backend=b, models=mm, upstream_port=self.up.server_address[1],
                           log_path=self.log)
        self.srv = self.g.make_server("127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        Upstream.seen = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.up.shutdown()
        self.up.server_close()
        self.tree.cleanup()

    def call(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r, raw

    def chat(self, model, **kw):
        return self.call("POST", "/v1/chat/completions",
                         {"model": model, "messages": [{"role": "system", "content": "HERMES_SYS"},
                                                       {"role": "user", "content": "PRIVATE_TEXT"}], **kw})

    def test_models(self):
        r, raw = self.call("GET", "/v1/models")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(raw)["data"][0]["id"], "local27b")

    def test_503_while_loading_with_retry_after(self):
        r, raw = self.chat("base-model")
        self.assertEqual(r.status, 503)
        self.assertEqual(r.getheader("Retry-After"), "150")
        self.assertIn("模型載入中", json.loads(raw)["error"]["message"])
        self.assertEqual(len(self.f.starts), 1)

    def test_503_gpu_busy(self):
        self.f.gpu_ok = (False, "GPU used 27000 MiB >= 6144 MiB")
        r, raw = self.chat("base-model")
        self.assertEqual(r.status, 503)
        self.assertIn("顯卡在訓練", json.loads(raw)["error"]["message"])
        self.assertEqual(self.f.starts, [])

    def test_dead_model_is_a_clear_404(self):
        r, raw = self.chat("model-b")
        self.assertEqual(r.status, 404)
        self.assertIn("CPU 版", json.loads(raw)["error"]["message"])
        self.assertEqual(self.f.starts, [])

    def test_tool_call_passthrough_with_lora_and_cards(self):
        self.f.up(by="gateway")
        tools = [{"type": "function", "function": {"name": "report_status", "parameters": {"type": "object"}}}]
        r, raw = self.chat("local-tool", tools=tools)
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "report_status")
        sent = Upstream.seen[-1]
        self.assertEqual(sent["tools"], tools)
        self.assertEqual(sent["lora"], [{"id": 0, "scale": 0.0}, {"id": 1, "scale": 1.0}, {"id": 2, "scale": 0.0}])
        self.assertTrue(sent["messages"][0]["content"].startswith(CARDS))
        self.assertTrue(sent["messages"][0]["content"].endswith("HERMES_SYS"))

    def test_base_sends_all_zero_and_same_text_otherwise(self):
        self.f.up(by="gateway")
        r, raw = self.chat("base-model")
        self.assertEqual(r.status, 200)
        sent = Upstream.seen[-1]
        self.assertEqual({x["scale"] for x in sent["lora"]}, {0.0})
        self.assertEqual(sent["messages"][0]["content"], "HERMES_SYS")

    def test_stream_passthrough_and_usage(self):
        self.f.up(by="gateway")
        r, raw = self.chat("base-model", stream=True)
        self.assertEqual(r.status, 200)
        txt = raw.decode("utf-8")
        self.assertIn("[DONE]", txt)
        self.assertEqual(txt.count("data:"), 4)
        self.assertTrue(Upstream.seen[-1]["stream_options"]["include_usage"])
        rec = [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()][-1]
        self.assertEqual((rec["prompt_tokens"], rec["completion_tokens"], rec["status"]), (11, 2, 200))

    def test_log_has_no_message_text(self):
        self.f.up(by="gateway")
        self.chat("base-model")
        self.chat("local-tool", tools=[{"type": "function", "function": {"name": "f"}}])
        self.chat("model-b")
        txt = self.log.read_text(encoding="utf-8")
        for secret in ("PRIVATE_TEXT", "HERMES_SYS", "SECRET_REPLY", CARDS):
            self.assertNotIn(secret, txt)
        self.assertIn('"prompt_tokens": 20', txt)

    def test_activity_resets_idle_clock(self):
        self.f.up(by="gateway")
        self.c.t += 29 * 60
        self.chat("base-model")
        self.c.t += 29 * 60
        self.assertIsNone(self.g.backend.tick())


class TestLanBind(unittest.TestCase):
    """release B: default loopback; a LAN bind needs a token; loopback clients (Hermes) still need none."""

    def setUp(self):
        self.tree = Tree()

    def tearDown(self):
        self.tree.cleanup()

    def test_default_is_loopback_and_lan_without_token_refused(self):
        gw = G.settings(self.tree.cfg)
        self.assertEqual(gw["bind"], "127.0.0.1")
        G.check_bind(gw)
        with self.assertRaises(SystemExit):
            G.check_bind({**gw, "bind": "0.0.0.0"})
        with self.assertRaises(SystemExit):
            G.check_bind({**gw, "bind": "0.0.0.0", "token": "short"})
        G.check_bind({**gw, "bind": "0.0.0.0", "token": "x" * 32})
        with self.assertRaises(SystemExit):                                   # LAN listener without keys
            G.check_bind({**gw, "lan_binds": ["198.51.100.151:8100"]})
        tf = self.tree.root / "gw_token.txt"
        tf.write_text("y" * 40 + "\n", encoding="utf-8")
        self.assertEqual(G.load_token({**gw, "token_file": str(tf)}), "y" * 40)

    def test_keys_file_same_shape_as_old_shared_api_secrets(self):
        kf = self.tree.root / "keys.json"
        kf.write_text(json.dumps({"bind": "x", "keys": {"client-b": "s" * 48, "client-c": "b" * 48, "short": "abc"}}),
                      encoding="utf-8")
        gw = {**G.settings(self.tree.cfg), "lan_binds": ["198.51.100.151:8100"], "keys_file": str(kf)}
        self.assertEqual(sorted(G.load_keys(gw)), ["client-b", "client-c"])      # < 16 chars dropped
        G.check_bind(gw)
        self.assertEqual(G.parse_bind("198.51.100.151:8100"), ("198.51.100.151", 8100))

    def test_authorized_rules(self):
        kf = self.tree.root / "keys.json"
        kf.write_text(json.dumps({"keys": {"client-b": "s" * 48, "client-d": "t" * 48}}), encoding="utf-8")
        gw = {**G.settings(self.tree.cfg), "lan_binds": ["198.51.100.151:8100"], "keys_file": str(kf)}
        g = G.Gateway(self.tree.cfg, gw, backend=object(), models=object())
        self.assertEqual(g.authorized("127.0.0.1", None), (True, "loopback"))   # client-a on local: no key
        self.assertEqual(g.authorized("198.51.100.152", None), (False, "bad_or_missing_key"))
        self.assertEqual(g.authorized("198.51.100.152", "Bearer wrong"), (False, "bad_or_missing_key"))
        self.assertEqual(g.authorized("198.51.100.152", "Bearer " + "s" * 48), (True, "client-b"))
        self.assertEqual(g.authorized("198.51.100.88", "bearer " + "t" * 48), (True, "client-d"))
        self.assertEqual(g.authorized("203.0.113.2", "Bearer " + "s" * 48), (False, "outside_lan_allow"))  # Tailscale
        g2 = G.Gateway(self.tree.cfg, G.settings(self.tree.cfg), backend=object(), models=object())
        self.assertFalse(g2.authorized("198.51.100.20", "Bearer anything")[0])  # no keys configured: LAN never

    def test_http_401_then_ok_with_bearer(self):
        f, c = Fake(), Clock()
        b, gw = backend(self.tree, f, c, loopback_no_token=False, token="k" * 32)
        mm = G.ModelMap(self.tree.cfg, gw, reg_loader=lambda: REG, cards_reader=lambda p: CARDS)
        g = G.Gateway(self.tree.cfg, gw, backend=b, models=mm, log_path=self.tree.root / "logs" / "a.jsonl")
        srv = g.make_server("127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            for hdr, want in (({}, 401), ({"Authorization": "Bearer nope"}, 401),
                              ({"Authorization": "Bearer " + "k" * 32}, 200)):
                cn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                cn.request("GET", "/v1/models", headers=hdr)
                r = cn.getresponse()
                r.read()
                cn.close()
                self.assertEqual(r.status, want, hdr)
            cn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            cn.request("POST", "/v1/chat/completions", body=b'{"model":"base-model","messages":[]}',
                       headers={"Content-Type": "application/json"})
            r = cn.getresponse()
            r.read()
            cn.close()
            self.assertEqual(r.status, 401)
            self.assertEqual(f.starts, [])  # an unauthorized call never wakes 8098
        finally:
            srv.shutdown()
            srv.server_close()

    def test_firewall_cmd_limits_to_lan(self):
        cmd = G.firewall_cmd({**G.settings(self.tree.cfg), "lan_binds": ["198.51.100.151:8100"]})
        self.assertIn('name="LLMT_Gateway_LAN"', cmd)
        self.assertIn("remoteip=198.51.100.0/24", cmd)
        self.assertIn("localport=8100", cmd)
        self.assertIn("localip=198.51.100.151", cmd)

    def test_two_listeners_share_one_backend(self):
        """8099 loopback and the LAN listener are one Gateway: one idle clock, one view of 8098."""
        f, c = Fake(), Clock()
        b, gw = backend(self.tree, f, c, token="k" * 32)
        mm = G.ModelMap(self.tree.cfg, gw, reg_loader=lambda: REG, cards_reader=lambda p: CARDS)
        g = G.Gateway(self.tree.cfg, gw, backend=b, models=mm, log_path=self.tree.root / "logs" / "b.jsonl")
        s1, s2 = g.make_server("127.0.0.1", 0), g.make_server("127.0.0.1", 0)
        for s in (s1, s2):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            for s in (s1, s2):
                cn = http.client.HTTPConnection("127.0.0.1", s.server_address[1], timeout=10)
                cn.request("POST", "/v1/chat/completions", body=b'{"model":"base-model","messages":[]}',
                           headers={"Content-Type": "application/json"})
                r = cn.getresponse()
                r.read()
                cn.close()
                self.assertEqual(r.status, 503)
            self.assertEqual(len(f.starts), 1)  # the second listener saw the same "loading" state
            recs = [json.loads(x) for x in (self.tree.root / "logs" / "b.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual({r["port"] for r in recs}, {s1.server_address[1], s2.server_address[1]})
            self.assertEqual({r["client"] for r in recs}, {"loopback"})
        finally:
            for s in (s1, s2):
                s.shutdown()
                s.server_close()


class TestServeCtxOverride(unittest.TestCase):
    def test_request_ctx_parallel_override_only_when_given(self):
        tree = Tree()
        try:
            cfg = tree.cfg
            plain = serve.build_cmd(cfg, "orca", [], 18098)
            self.assertEqual(plain[plain.index("-c") + 1], "16384")
            over = serve.build_cmd(cfg, "orca", [], 18098, ctx=32768, parallel=1)
            self.assertEqual((over[over.index("-c") + 1], over[over.index("-np") + 1]), ("32768", "1"))
            self.assertEqual(cfg.serve["ctx"], 16384)  # config itself untouched
        finally:
            tree.cleanup()

    def test_create_denied_but_task_exists_uses_run_result(self):
        """11-04 live bug: the non-elevated gateway could not /create over LLM_Tryout, /run still started 8098."""
        tree = Tree()
        self.addCleanup(tree.cleanup)
        self.addCleanup(setattr, serve, "TR_LIMIT", serve.TR_LIMIT)
        serve.TR_LIMIT = 10 ** 6
        registry.sync(tree.cfg)
        calls = []

        class R:
            def __init__(self, rc):
                self.returncode, self.stdout, self.stderr = rc, "", "ERROR: Access is denied." if rc else ""

        def run(cmd, **kw):
            calls.append(cmd[1])
            return R(1 if cmd[1] == "/create" else 0)
        req = serve.make_request(tree.cfg, loras=["zh_b"], port=18098)
        self.assertEqual(serve.start_background(tree.cfg, req, run=run), 0)
        self.assertEqual(calls, ["/create", "/run", "/query"])
        log = (tree.cfg.logs_dir / "tryout_18098_start.txt").read_text(encoding="utf-8")
        self.assertIn("Access is denied", log)
        self.assertIn("task exists=True", log)

        def run_missing(cmd, **kw):
            return R(0 if cmd[1] == "/run" else 1)
        self.assertEqual(serve.start_background(tree.cfg, req, run=run_missing), 1)  # no task at all: still a failure

    def test_task_xml(self):
        tree = Tree()
        try:
            x = G.task_xml(tree.cfg)
            self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", x)
            self.assertIn("<Interval>PT5M</Interval>", x)
            self.assertIn("<LogonTrigger>", x)
            self.assertIn("IgnoreNew", x)
            self.assertIn("llmt_run.py\" gateway serve", x)
            self.assertIn("pythonw.exe", x)
        finally:
            tree.cleanup()


if __name__ == "__main__":
    unittest.main()
