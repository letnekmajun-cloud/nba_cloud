"""run_live：LLM 配置不全时报空（不产生假数据）。

运行：  python -m unittest discover -t . -s tests -v
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")

import nba_llm_pipeline as pipe  # noqa: E402
import run_live  # noqa: E402
from nba_data.store import Store  # noqa: E402


class TestConfigProblems(unittest.TestCase):
    def test_complete(self):
        self.assertEqual(run_live.llm_config_problems("k", "a", "b", "CMD", {}), [])

    def test_lists_every_missing_item_with_prefix(self):
        out = run_live.llm_config_problems("", "", "b", "LLM", {})
        self.assertEqual(out, ["缺少 LLM_API_KEY", "缺少 LLM_MODEL_A"])

    def test_hints_when_models_left_under_old_prefix(self):
        # 真实场景：key 已换成 CMD_API_KEY，模型还留在 OPENCODE_MODEL_*
        env = {"OPENCODE_MODEL_A": "x", "OPENCODE_MODEL_B": "y"}
        out = run_live.llm_config_problems("k", "", "", "CMD", env)
        self.assertEqual(len(out), 2)
        self.assertIn("OPENCODE_MODEL_A", out[0])
        self.assertIn("请改名为 CMD_MODEL_A", out[0])
        self.assertIn("请改名为 CMD_MODEL_B", out[1])


class TestPickLlm(unittest.TestCase):
    def test_incomplete_raises_never_fake(self):
        with mock.patch.object(pipe, "API_KEY", "k"), \
                mock.patch.object(pipe, "MODEL_A", ""), \
                mock.patch.object(pipe, "MODEL_B", "b"):
            with self.assertRaises(run_live.LLMConfigError) as cm:
                run_live.pick_llm(False)
        self.assertIn("MODEL_A", str(cm.exception))

    def test_missing_openai_package_raises_config_error(self):
        sys.modules.pop("openai", None)          # 本环境本就没有；确保导入失败
        with mock.patch.object(pipe, "API_KEY", "k"), \
                mock.patch.object(pipe, "MODEL_A", "a"), \
                mock.patch.object(pipe, "MODEL_B", "b"), \
                mock.patch.dict(sys.modules, {"openai": None}):
            with self.assertRaises(run_live.LLMConfigError) as cm:
                run_live.pick_llm(False)
        self.assertIn("pip install openai", str(cm.exception))

    def test_explicit_fake_llm_still_allowed(self):
        self.assertIsInstance(run_live.pick_llm(True), pipe.FakeLLM)


class TestRunReportsEmpty(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nba_rl_")
        self.cwd = os.getcwd()
        os.chdir(self.tmp)                        # reports/ results.jsonl 都是相对路径
        self.db = os.path.join(self.tmp, "nba.sqlite")
        Store(self.db).close()
        self.args = argparse.Namespace(
            db=self.db, hours=24, game_id=None, baseline="market", model_weight=0.7,
            fake_llm=False, fake_market=False, out="results.jsonl", json=False)

    def tearDown(self):
        os.chdir(self.cwd)

    def _run(self, **cfg):
        defaults = {"API_KEY": "k", "MODEL_A": "a", "MODEL_B": "b"}
        defaults.update(cfg)
        with mock.patch.multiple(pipe, **defaults):
            return run_live._run(self.args)

    def test_empty_report_with_reason_and_no_predictions(self):
        rc = self._run(MODEL_B="")
        self.assertEqual(rc, 2)
        reports = os.listdir(os.path.join(self.tmp, "reports"))
        self.assertEqual(len(reports), 1)
        text = open(os.path.join(self.tmp, "reports", reports[0]), encoding="utf-8-sig").read()
        self.assertTrue(text.startswith("# 分析为空"))
        self.assertIn("缺少", text)
        self.assertIn("MODEL_B", text)
        self.assertIn("没有使用假数据", text)
        self.assertFalse(os.path.exists("results.jsonl"))        # 没产生任何机器档
        self.assertFalse(os.path.exists("analysis.sqlite"))      # 也没记账
        # 不会被弹窗脚本的 ^## 场次计数当成比赛
        self.assertFalse(any(line.startswith("## ") for line in text.splitlines()))

    def test_empty_even_when_there_are_games(self):
        # 配置不全优先于一切：即使窗口内有比赛也不能退回假数据去分析
        s = Store(self.db)
        t = datetime.now(timezone.utc).replace(microsecond=0)
        s.upsert_game("g1", (t.replace(hour=(t.hour + 2) % 24)).isoformat(), "BOS", "NYK",
                      None, None, "pre", None)
        s.close()
        self.assertEqual(self._run(API_KEY=""), 2)
        self.assertFalse(os.path.exists("results.jsonl"))

    def test_report_appends_not_overwrites(self):
        self._run(MODEL_A="")
        self._run(MODEL_A="")
        text = open(os.path.join(self.tmp, "reports", os.listdir("reports")[0]),
                    encoding="utf-8-sig").read()
        self.assertEqual(text.count("# 分析为空"), 2)

    def test_complete_config_proceeds_past_the_check(self):
        # 配置完整但窗口内没有比赛：正常返回 0，不写空报告
        with mock.patch.object(run_live, "pick_llm", return_value=pipe.FakeLLM()):
            self.assertEqual(self._run(), 0)
        self.assertFalse(os.path.exists("reports"))


if __name__ == "__main__":
    unittest.main()
