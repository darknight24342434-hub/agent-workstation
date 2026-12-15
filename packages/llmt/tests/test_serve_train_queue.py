# -*- coding: utf-8 -*-
import json
import tomllib
import unittest
from pathlib import Path

from _fixture import Tree, touch, wjson
from llmt import registry, serve, train, trainq, util


class FakeProc:
    pid = 4242

    def wait(self):
        return 0


class TestServe(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        registry.sync(self.t.cfg)
        self.cfg = self.t.cfg

    def tearDown(self):
        self.t.cleanup()

    def test_really_all_selects_active_on_base(self):
        reg = registry.load(self.cfg)
        names = [e["name"] for e in serve.select(self.cfg, reg, "orca", really_all=True)]
        self.assertEqual(names, sorted(["zh_a_v2_orca", "zh_b_v1_orca", "zh_c_v2_orca", "zh_q1_v1_orca", "zh_sample_v1_orca",
                                        "sample_style_v1_orca"]))

    def test_all_means_default_set(self):
        reg = registry.load(self.cfg)
        names = [e["name"] for e in serve.select(self.cfg, reg, "orca", all_=True)]
        self.assertEqual(names, ["zh_b_v1_orca", "zh_sample_v1_orca", "sample_style_v1_orca"])
        self.cfg.data["serve"]["default_loras"] = []
        with self.assertRaises(SystemExit):
            serve.select(self.cfg, reg, "orca", all_=True)

    def test_example_toml_default_set_is_configurable(self):
        import tomllib
        from _fixture import HERE
        with open(HERE.parent / "examples" / "llmt.toml", "rb") as f:
            d = tomllib.load(f)
        self.assertEqual(d["serve"]["default_loras"], [])
        self.assertEqual((d["gpu"]["free_below_mb"], d["gpu"]["max_util_pct"]), (6144, 5))

    def test_resolve_codes(self):
        reg = registry.load(self.cfg)
        got = [e["name"] for e in serve.resolve(reg, ["zh_b", "zh_a_v2_orca", "task_router_v2_orca-step50"], "orca")]
        self.assertEqual(got, ["zh_b_v1_orca", "zh_a_v2_orca", "task_router_v2_orca-step50"])
        with self.assertRaises(SystemExit):
            serve.resolve(reg, ["zh_zz"], "orca")
        with self.assertRaises(SystemExit):
            serve.select(self.cfg, reg, "orca", loras=["en_b_v1"])  # qwen LoRA on orca base

    def test_prepare_writes_page_files_and_one_lora_flag(self):
        req = serve.make_request(self.cfg, "orca", True, None, None)
        cmd, ents = serve.prepare(self.cfg, req)
        self.assertEqual(cmd.count("--lora"), 1)
        lora_arg = cmd[cmd.index("--lora") + 1]
        self.assertEqual(lora_arg.count(","), len(ents) - 1)
        self.assertIn("--lora-init-without-apply", cmd)
        self.assertEqual(cmd[cmd.index("--port") + 1], "18098")
        self.assertEqual(cmd[cmd.index("-m") + 1], str(self.t.base_gguf))
        styles = util.read_json(self.cfg.webui_dir / "styles.json")
        self.assertEqual([s["id"] for s in styles], list(range(len(ents))))
        self.assertEqual(set(styles[0]), {"id", "code", "label", "instruction", "lang"})
        self.assertFalse(any("（" in s["label"] or "(" in s["label"] for s in styles))
        meta = json.loads((self.cfg.webui_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta, {"base": "orca", "base_label": "orca 測試底座"})

    def test_dry_run_and_background_validation_write_nothing(self):
        styles = self.cfg.webui_dir / "styles.json"
        styles.write_text("[]", encoding="utf-8")
        from llmt.__main__ import main
        self.assertEqual(main(["--config", str(self.t.config), "serve", "start", "--all", "--dry-run"]), 0)
        self.assertEqual(styles.read_text(encoding="utf-8"), "[]")
        self.assertFalse((self.cfg.webui_dir / "meta.json").exists())

    def _netstat(self, listening):
        class R:
            returncode = 0
            stdout = ""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            r = R()
            if cmd[0] == "netstat":
                pids = listening.pop(0) if listening else []
                r.stdout = "\n".join(f"  TCP    127.0.0.1:18098        0.0.0.0:0              LISTENING       {p}" for p in pids)
                r.stdout += "\n  TCP    127.0.0.1:18099        0.0.0.0:0              LISTENING       999"
            return r
        return run, calls

    def test_stop_kills_tree_and_checks_port(self):
        util.write_json(serve.state_path(self.cfg, 18098), {"pid": 4242})
        run, calls = self._netstat([[]])
        self.assertEqual(serve.stop(self.cfg, run=run, sleep=lambda s: None), 0)
        self.assertEqual(calls[0], ["taskkill", "/pid", "4242", "/t", "/f"])

    def test_stop_without_state_kills_port_listener(self):
        run, calls = self._netstat([[555], []])
        self.assertEqual(serve.stop(self.cfg, run=run, sleep=lambda s: None), 0)
        self.assertIn(["taskkill", "/pid", "555", "/t", "/f"], calls)
        self.assertNotIn(["taskkill", "/pid", "999", "/t", "/f"], calls)   # other port untouched

    def test_stop_fails_if_port_still_listening(self):
        util.write_json(serve.state_path(self.cfg, 18098), {"pid": 4242})
        run, calls = self._netstat([[777], [777]])
        self.assertEqual(serve.stop(self.cfg, run=run, sleep=lambda s: None), 1)

    def test_sets_skip_missing_files(self):
        reg = registry.load(self.cfg)
        registry.by_name(reg)["zh_b_v1_orca"]["missing_since"] = "x"
        names = [e["name"] for e in serve.select(self.cfg, reg, "orca", all_=True)]
        self.assertNotIn("zh_b_v1_orca", names)

    def test_task_tr_is_fixed_and_short(self):
        tr = serve.tr_string(self.cfg)
        self.assertIn("llmt_run.py\" serve start --from-file", tr)
        real = tr.replace(str(self.cfg.root), "D:\\AI_Generation\\llm_train")
        self.assertLess(len(real), 261)
        old, serve.TR_LIMIT = serve.TR_LIMIT, 20
        try:
            with self.assertRaises(SystemExit):
                serve.task_tr(self.cfg)
        finally:
            serve.TR_LIMIT = old

    def test_run_foreground_writes_state(self):
        calls = []

        def popen(cmd, **kw):
            calls.append(cmd)
            return FakeProc()
        req = serve.make_request(self.cfg, "orca", False, ["zh_b", "zh_sample_v1_orca"], None)
        self.assertEqual(serve.run_foreground(self.cfg, req, popen=popen), 0)
        st = util.read_json(serve.state_path(self.cfg, 18098))
        self.assertEqual((st["pid"], st["n_loras"], st["codes"]), (4242, 2, ["zh_b_v1_orca", "zh_sample_v1_orca"]))

    def test_background_uses_fixed_task(self):
        runs = []
        self.addCleanup(setattr, serve, "TR_LIMIT", serve.TR_LIMIT)
        serve.TR_LIMIT = 10 ** 6  # temp dirs are long; real-root length is checked in test_task_tr_is_fixed_and_short

        class R:
            returncode = 0

        def run(cmd, **kw):
            runs.append(cmd)
            return R()
        req = serve.make_request(self.cfg, "orca", True, None, None)
        self.assertEqual(serve.start_background(self.cfg, req, run=run), 0)
        self.assertEqual(runs[0][:4], ["schtasks", "/create", "/tn", "LLM_Tryout"])
        self.assertEqual(runs[1], ["schtasks", "/run", "/tn", "LLM_Tryout"])
        self.assertEqual(util.read_json(serve.request_path(self.cfg))["all"], True)


def write_line(t, name, train_file=True):
    if train_file:
        touch(t.root / f"data/{name}/train.jsonl", b'{"text":"x"}\n')
    p = t.root / f"lines/{name}.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f'name = "{name}"\nbase = "orca"\ntrain = "data/{name}/train.jsonl"\nr = 16\nalpha = 32\n'
                 f'label = "測試文風"\nlang = "zh"\n', encoding="utf-8")
    return p


class TestTrain(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.cfg = self.t.cfg

    def tearDown(self):
        self.t.cleanup()

    def fake_engine(self, cfg, ec, log):
        run = Path(ec["run_dir"])
        touch(run / "adapter/adapter_config.json", b"{}")
        wjson(run / "train_report.json", {"config": ec, "eval": [{"eval_loss": 2.0}, {"eval_loss": 1.5}],
                                          "log": [{"loss": 3.0}, {"loss": 2.0}], "finished": "2026-11-02 23:00:00"})
        self.engine_cfg = ec
        return 0

    def fake_convert(self, cfg, adapter, base_hf, out, log):
        self.convert_args = (adapter, base_hf, out)
        touch(out)
        return 0

    def test_line_normalize(self):
        line = train.load_line(self.cfg, write_line(self.t, "zh_t_v1_orca"))
        self.assertEqual(line["base_key"], "orca")
        self.assertTrue(line["base_model"].endswith("models/Qwen3.8-27B-base-model"))
        self.assertTrue(line["run_dir"].endswith("runs/zh_t_v1_orca"))

    def test_full_train_registers(self):
        line = train.load_line(self.cfg, write_line(self.t, "zh_t_v1_orca"))
        res = train.train_line(self.cfg, line, engine=self.fake_engine, convert=self.fake_convert)
        self.assertEqual(res["state"], "done")
        self.assertTrue(res["lora_gguf"].endswith("zh_t_v1_orca-lora-f16.gguf"))
        e = registry.by_name(registry.load(self.cfg))["zh_t_v1_orca"]
        self.assertEqual((e["label"], e["label_source"], e["eval_loss_last"], e["status"]), ("測試文風", "line_toml", 1.5, "active"))
        self.assertNotIn("max_steps", self.engine_cfg)

    def test_smoke_skips_gguf_and_registry(self):
        line = train.load_line(self.cfg, write_line(self.t, "zh_t_v1_orca"))
        res = train.train_line(self.cfg, line, smoke=4, engine=self.fake_engine, convert=self.fake_convert)
        self.assertEqual(res["state"], "smoke_done")
        self.assertEqual((self.engine_cfg["max_steps"], self.engine_cfg["smoke_rows"]), (4, 32))
        self.assertTrue(self.engine_cfg["run_dir"].endswith("runs/zh_t_v1_orca_smoke"))
        self.assertFalse(hasattr(self, "convert_args"))
        self.assertIsNone(util.read_json(self.cfg.registry))

    def test_failed_engine(self):
        line = train.load_line(self.cfg, write_line(self.t, "zh_t_v1_orca"))
        res = train.train_line(self.cfg, line, engine=lambda c, e, l: 1, convert=self.fake_convert)
        self.assertEqual(res["state"], "failed_train rc=1")

    def test_convert_cfg(self):
        old = wjson(self.t.root / "scripts/cfg/train_zh_b_orca.json", {
            "name": "zh_b_v1_orca", "base_model": str(self.t.root / "models/Qwen3.8-27B-base-model"),
            "train": "D:/x/train.jsonl", "eval": "D:/x/eval.jsonl", "run_dir": "D:/x/runs/zh_b_v1_orca", "r": 16, "alpha": 32,
            "max_len": 3300, "epochs": 2, "lr": 0.0002, "grad_accum": 8, "save_steps": 200})
        d = tomllib.loads(train.convert_cfg(self.cfg, old))
        self.assertEqual((d["name"], d["base"], d["lr"], d["label"], d["lang"]), ("zh_b_v1_orca", "orca", 0.0002, "文言筆記志怪", "zh"))
        self.assertIn("{style}", d["instruction"])
        self.assertIn("\n", d["instruction"])


class TestQueue(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.cfg = self.t.cfg
        a = write_line(self.t, "q_a")
        b = write_line(self.t, "q_b")
        c = write_line(self.t, "q_c")
        self.q = self.t.root / "lines/queue.toml"
        self.q.write_text(f'name = "t"\nretries = 3\nitems = ["{a.name}", "{b.name}"]\n[[item]]\nline = "{c.name}"\n',
                          encoding="utf-8")
        util.write_json(self.cfg.logs_dir / "queue_status.json", {"old_lora": {"state": "done", "lora_mb": 152.0},
                                                                  "_queue": {"state": "finished"}})
        self.calls = []

    def tearDown(self):
        self.t.cleanup()

    def gpu_ok(self, cfg, on_wait=None, stop_flag=None, max_min=None):
        return True

    def test_runs_in_order_retries_and_keeps_old_keys(self):
        fails = {"q_b": 2}

        def tr(cfg, line, log=None):
            n = line["name"]
            self.calls.append(n)
            if fails.get(n):
                fails[n] -= 1
                return {"state": "failed_train rc=1"}
            return {"state": "done", "lora_gguf": f"{n}.gguf", "lora_mb": 1.0, "train": {"train_s": 1}, "loss": [1.0]}
        self.assertEqual(trainq.run_queue(self.cfg, self.q, train_fn=tr, wait_fn=self.gpu_ok), "finished")
        self.assertEqual(self.calls, ["q_a", "q_b", "q_b", "q_b", "q_c"])
        st = util.read_json(trainq.status_path(self.cfg))
        self.assertEqual([st[n]["state"] for n in ("q_a", "q_b", "q_c")], ["done"] * 3)
        self.assertEqual(st["old_lora"], {"state": "done", "lora_mb": 152.0})
        self.assertEqual(st["_queue"]["state"], "finished")
        self.calls.clear()
        trainq.run_queue(self.cfg, self.q, train_fn=tr, wait_fn=self.gpu_ok)
        self.assertEqual(self.calls, [])  # done items skipped

    def test_gives_up_after_retries(self):
        def tr(cfg, line, log=None):
            self.calls.append(line["name"])
            if line["name"] == "q_a":
                raise RuntimeError("OOM")
            return {"state": "done"}
        trainq.run_queue(self.cfg, self.q, train_fn=tr, wait_fn=self.gpu_ok)
        st = util.read_json(trainq.status_path(self.cfg))
        self.assertTrue(st["q_a"]["state"].startswith("error RuntimeError"))
        self.assertEqual(self.calls.count("q_a"), 3)
        self.assertEqual(st["q_b"]["state"], "done")

    def test_stop_flag_and_gpu_timeout(self):
        trainq.pause(self.cfg)
        self.assertEqual(trainq.run_queue(self.cfg, self.q, train_fn=lambda *a, **k: {"state": "done"}, wait_fn=self.gpu_ok),
                         "stopped_by_flag")
        trainq.stop_flag(self.cfg).unlink()
        waits = []
        busy = lambda cfg, on_wait=None, stop_flag=None, max_min=None: (on_wait("GPU used 20000 MiB"), waits.append(1), False)[2]
        self.assertEqual(trainq.run_queue(self.cfg, self.q, train_fn=lambda *a, **k: {"state": "done"}, wait_fn=busy),
                         "gpu_wait_timeout")
        st = util.read_json(trainq.status_path(self.cfg))
        self.assertEqual(st["q_a"]["state"], "gpu_wait_timeout")

    def test_retries_zero_is_rejected_not_crash(self):
        q = self.t.root / "lines/q0.toml"
        q.write_text('retries = 0\nitems = ["q_a.toml"]\n', encoding="utf-8")
        with self.assertRaises(SystemExit):
            trainq.run_queue(self.cfg, q, train_fn=lambda *a, **k: {"state": "done"}, wait_fn=self.gpu_ok)

    def test_cli_queue_run_exit_code(self):
        from llmt.__main__ import main
        trainq.pause(self.cfg)
        self.assertEqual(main(["--config", str(self.t.config), "queue", "run", str(self.q)]), 1)  # stopped != success

    def test_tokens_seen(self):
        from llmt import metrics
        # smoke: 4 steps x GA 8 = 32 rows of a 1000-row, 1,000,000-token epoch -> 32,000 tokens, not 2,000,000
        self.assertEqual(metrics.tokens_seen(1_000_000, 1000, 4, 8, epochs=2), 32_000)
        self.assertEqual(metrics.tokens_seen(1_000_000, 1000, 250, 8, epochs=2), 2_000_000)   # full 2 epochs
        self.assertEqual(metrics.tokens_seen(1_000_000, 1000, 260, 8, epochs=2), 2_000_000)   # capped
        self.assertEqual(metrics.tokens_seen(0, 0, 4, 8), 0)
        self.assertEqual(metrics.tokens_per_s(32_000, 51.1), 626.2)

    def test_failed_prep(self):
        (self.t.root / "data/q_a/train.jsonl").unlink()
        q = self.t.root / "lines/q2.toml"
        q.write_text('[[item]]\nline = "q_a.toml"\nprep_cfg = "D:/x/prep.json"\n', encoding="utf-8")
        trainq.run_queue(self.cfg, q, train_fn=lambda *a, **k: {"state": "done"}, wait_fn=self.gpu_ok,
                         prep_fn=lambda cfg, p, log: 1)
        self.assertEqual(util.read_json(trainq.status_path(self.cfg))["q_a"]["state"], "failed_prep")

    def test_gpu_free_rule(self):
        q = lambda used, pct: (lambda: (used, pct))
        none = lambda: []
        self.assertTrue(util.gpu_free(self.cfg, query=q(4584, 1), trainers=none)[0])      # desktop idle (11-03 local)
        self.assertFalse(util.gpu_free(self.cfg, query=q(4584, 5), trainers=none)[0])     # utilization 5% is busy
        self.assertFalse(util.gpu_free(self.cfg, query=q(6144, 0), trainers=none)[0])     # >= 6 GB
        self.assertFalse(util.gpu_free(self.cfg, query=q(100, 0), trainers=lambda: [77])[0])
        self.assertFalse(util.gpu_free(self.cfg, query=q(None, None), trainers=none)[0])
        ok, why = util.gpu_free(self.cfg, query=q(23593, 99), trainers=none)
        self.assertFalse(ok)
        self.assertIn("utilization", why)

    def test_gpu_query_parses_nvidia_smi(self):
        class R:
            stdout = "4584, 32607, 1\n"
        self.assertEqual(util.gpu_query(runner=lambda *a, **k: R()), (4584, 1))

    def test_wait_gpu_helper(self):
        seq = iter([(False, "busy"), (False, "busy"), (True, "free")])
        seen = []
        ok = util.wait_gpu(self.cfg, on_wait=seen.append, max_min=5, sleep=lambda s: None, probe=lambda: next(seq))
        self.assertTrue(ok)
        self.assertEqual(seen, ["busy", "busy"])
        self.assertFalse(util.wait_gpu(self.cfg, max_min=0, sleep=lambda s: None, probe=lambda: (False, "busy")))

    def test_queue_task_tr(self):
        tr = trainq.tr_string(self.cfg)
        self.assertIn("queue run", tr)
        self.assertIn("queue_current.toml", tr)
        self.assertLess(len(tr.replace(str(self.cfg.root), "D:\\AI_Generation\\llm_train")), 261)


if __name__ == "__main__":
    unittest.main()
