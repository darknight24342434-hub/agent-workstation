# -*- coding: utf-8 -*-
import tomllib
import unittest
from pathlib import Path

from _fixture import Tree, P, FIX  # noqa: F401
from llmt import registry, util

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "llmt.toml"


class TestPaths(unittest.TestCase):
    def setUp(self):
        self.t = Tree()

    def tearDown(self):
        self.t.cleanup()

    def test_example_toml_parses_with_required_fields(self):
        with open(EXAMPLE, "rb") as f:
            raw = tomllib.load(f)
        cfg = P.Config(raw, EXAMPLE)
        self.assertEqual(cfg.ports, {"tryout": 8098, "rate": 8099, "eval": 8104})
        self.assertEqual(cfg.default_base, "main")
        self.assertEqual(cfg.base("main")["label"], "Main model")
        self.assertFalse(cfg.base("main")["hf"].is_absolute())

    def test_relative_paths_follow_root(self):
        cfg = self.t.cfg
        self.assertEqual(cfg.gguf_dir, self.t.root / "gguf")
        raw = dict(cfg.raw, root="E:/moved/llm_train")
        moved = P.Config(raw)
        self.assertEqual(str(moved.runs_dir).replace("\\", "/"), "E:/moved/llm_train/runs")
        self.assertEqual(moved.llama_server, cfg.llama_server)  # absolute stays

    def test_checks_report_missing(self):
        cfg = self.t.cfg
        res = {n: (ok, req) for n, _, ok, req in cfg.checks()}
        self.assertTrue(res["root"][0] and res["gguf_dir"][0] and res["llama_server"][0])
        self.assertEqual(res["base.qwen.hf"], (False, False))     # optional base absent
        self.assertEqual(res["side_dirs[1]"], (False, False))     # asoiaf not in fake tree
        self.assertEqual(P.cmd_paths(cfg), 0)
        (self.t.root / "logs").rmdir()
        self.assertEqual(P.cmd_paths(P.load(self.t.config)), 1)

    def test_base_key_for_path(self):
        cfg = self.t.cfg
        self.assertEqual(cfg.base_key_for_path(str(self.t.root / "models/Qwen3.8-27B-base-model")), "orca")
        self.assertIsNone(cfg.base_key_for_path("C:/nothing"))


class TestRegistry(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.reg, self.s = registry.sync(self.t.cfg)
        self.e = registry.by_name(self.reg)

    def tearDown(self):
        self.t.cleanup()

    def test_names(self):
        self.assertEqual(registry.name_from_gguf("zh_a_v2_orca-lora-f16.gguf"), "zh_a_v2_orca")
        self.assertEqual(registry.name_from_gguf("task_router_v2_orca-step50-f16.gguf"), "task_router_v2_orca-step50")
        self.assertEqual(registry.line_of("zh_a_boudoir_v1_orca"), "zh_a")
        self.assertEqual(registry.line_of("zh_q1_v1_orca"), "zh_q1")
        self.assertEqual(registry.line_of("task_router_v2_orca-step50"), "task_router")
        self.assertEqual(registry.line_of("tool_v5_orca"), "tool")
        self.assertEqual(registry.line_of("x", side="sample_style"), "sample")

    def test_all_products_collected_and_conversion_json_ignored(self):
        expect = {"zh_a_v2_orca", "zh_b_v1_orca", "zh_c_v2_orca", "en_b_v1", "task_router_v2_orca-step50", "zh_a_sodom",
                  "tool_v5_orca", "zh_q1_v1_orca", "zh_sample_v1_orca", "sample_style_v1_orca"}
        self.assertEqual(set(self.e), expect)
        self.assertEqual(self.s["total"], len(expect))
        self.assertEqual(self.s["by_source"], {"gguf_dir": 8, "run_gguf": 1, "side": 1})

    def test_fields(self):
        e = self.e["zh_b_v1_orca"]
        for k in registry.FIELDS:
            self.assertIn(k, e)
        self.assertEqual((e["label"], e["lang"], e["label_source"], e["status"], e["base"]), ("文言筆記志怪", "zh", "cfg", "active", "orca"))
        self.assertEqual((e["eval_loss_first"], e["eval_loss_last"]), (3.0, 2.5))
        self.assertTrue(e["train_report"].endswith("runs/zh_b_v1_orca/train_report.json"))
        self.assertTrue(e["adapter"].endswith("runs/zh_b_v1_orca/adapter"))

    def test_label_rules(self):
        self.assertEqual(self.e["zh_a_v2_orca"]["label"], "樣本式黑暗情色")              # prep_<stem>_sample_style.json
        c2 = self.e["zh_c_v2_orca"]
        self.assertEqual((c2["label"], c2["label_source"]), ("章回白話世情小說", "cfg_line"))  # bracket stripped
        self.assertIn("bracketed", c2["notes"])
        self.assertEqual(self.e["zh_q1_v1_orca"]["label_source"], "fallback")
        self.assertEqual(self.e["zh_q1_v1_orca"]["label"], "zh_q1_v1_orca")
        self.assertEqual(self.e["en_b_v1"]["lang"], "en")
        self.assertIn("zh_q1_v1_orca", self.s["fallback"])

    def test_status_and_base(self):
        self.assertEqual((self.e["en_b_v1"]["base"], self.e["en_b_v1"]["status"]), ("qwen", "archived"))
        self.assertEqual(self.e["task_router_v2_orca-step50"]["status"], "experimental")
        self.assertEqual(self.e["task_router_v2_orca-step50"]["eval_loss_last"], 0.8)
        self.assertEqual(self.e["tool_v5_orca"]["status"], "experimental")
        so = self.e["zh_a_sodom"]
        self.assertEqual((so["base"], so["status"]), ("orca", "experimental"))
        self.assertIsNone(so["train_report"])
        self.assertIn("zh_a_sodom", self.s["no_train_report"])
        j = self.e["sample_style_v1_orca"]
        self.assertEqual((j["line"], j["base"], j["status"], j["eval_loss_last"]), ("sample", "orca", "active", 2.0))

    def test_manual_fields_survive_resync_and_missing_files_are_kept(self):
        registry.set_fields(self.t.cfg, "zh_q1_v1_orca", ["label=黑暗言情", "status=archived", "notes=hand"])
        (self.t.root / "gguf/zh_b_v1_orca-lora-f16.gguf").unlink()
        reg, s = registry.sync(self.t.cfg)
        e = registry.by_name(reg)
        self.assertEqual((e["zh_q1_v1_orca"]["label"], e["zh_q1_v1_orca"]["label_source"]), ("黑暗言情", "manual"))
        self.assertEqual((e["zh_q1_v1_orca"]["status"], e["zh_q1_v1_orca"]["notes"]), ("archived", "hand"))
        self.assertEqual(s["missing_on_disk"], ["zh_b_v1_orca"])
        self.assertEqual(e["zh_b_v1_orca"]["status"], "active")          # REVIEW_01 item 3: status not forced
        self.assertTrue(e["zh_b_v1_orca"]["missing_since"])

    def test_missing_file_keeps_hand_status_and_clears_when_back(self):
        registry.set_fields(self.t.cfg, "zh_b_v1_orca", ["status=experimental", "notes=keep me"])
        g = self.t.root / "gguf/zh_b_v1_orca-lora-f16.gguf"
        data = g.read_bytes()
        g.unlink()
        e = registry.by_name(registry.sync(self.t.cfg)[0])["zh_b_v1_orca"]
        self.assertEqual((e["status"], e["notes"]), ("experimental", "keep me"))
        since = e["missing_since"]
        e = registry.by_name(registry.sync(self.t.cfg)[0])["zh_b_v1_orca"]
        self.assertEqual(e["missing_since"], since)                          # not re-stamped
        g.write_bytes(data)
        e = registry.by_name(registry.sync(self.t.cfg)[0])["zh_b_v1_orca"]
        self.assertNotIn("missing_since", e)
        self.assertEqual((e["status"], e["notes"]), ("experimental", "keep me"))

    def test_line_toml_label_survives_sync(self):
        reg = registry.load(self.t.cfg)
        e = registry.by_name(reg)["zh_q1_v1_orca"]
        e.update(label="清末譴責", label_source="line_toml", line="zh_q1x")
        registry.save(self.t.cfg, reg)
        e = registry.by_name(registry.sync(self.t.cfg)[0])["zh_q1_v1_orca"]
        self.assertEqual((e["label"], e["label_source"], e["line"]), ("清末譴責", "line_toml", "zh_q1x"))

    def test_role_default_tool_is_unique_and_survives_resync(self):  # release
        registry.set_fields(self.t.cfg, "tool_v5_orca", ["role=default_tool"])
        self.assertEqual(registry.default_tool(registry.load(self.t.cfg)), "tool_v5_orca")
        registry.set_fields(self.t.cfg, "zh_b_v1_orca", ["role=default_tool"])
        registry.set_fields(self.t.cfg, "tool_v5_orca", ["role=backup_tool"])
        reg, _ = registry.sync(self.t.cfg)
        e = registry.by_name(reg)
        self.assertEqual(registry.default_tool(reg), "zh_b_v1_orca")
        self.assertEqual(registry.with_role(reg, "default_tool"), ["zh_b_v1_orca"])
        self.assertEqual(e["tool_v5_orca"]["role"], "backup_tool")
        self.assertEqual(e["zh_q1_v1_orca"]["role"], "")
        with self.assertRaises(SystemExit):
            registry.set_fields(self.t.cfg, "zh_q1_v1_orca", ["role=maintainer"])

    def test_set_rejects_bad_input(self):
        with self.assertRaises(SystemExit):
            registry.set_fields(self.t.cfg, "zh_q1_v1_orca", ["status=bogus"])
        with self.assertRaises(SystemExit):
            registry.set_fields(self.t.cfg, "nope", ["label=x"])

    def test_registry_file_and_report(self):
        d = util.read_json(self.t.cfg.registry)
        self.assertEqual(len(d["loras"]), self.s["total"])
        md = registry.summary_md(self.t.cfg, self.reg, self.s)
        self.assertIn("total LoRAs: **10**", md)
        self.assertIn("| zh_b_v1_orca | zh_b | orca | active | 文言筆記志怪 |", md)

    def test_export_providers_is_valid_toml(self):
        txt = registry.export_providers(self.t.cfg, self.reg)
        d = tomllib.loads(txt)["local_local"]
        self.assertEqual(d["models"][0], "local-base")
        self.assertIn("local-sample_style_v1_orca", d["models"])
        self.assertIn("local-tool_v5_orca", d["models"])
        self.assertNotIn("local-en_b_v1", d["models"])  # archived / qwen
        self.assertEqual(d["ssh_tunnel"]["remote_port"], 18098)


if __name__ == "__main__":
    unittest.main()
