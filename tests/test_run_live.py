"""run_live：LLM 配置不全时报空（不产生假数据）。

运行：  python -m unittest discover -t . -s tests -v
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")

import nba_llm_pipeline as pipe  # noqa: E402
import run_live  # noqa: E402
from nba_data import grading  # noqa: E402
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


class TestAnalysisWindow(unittest.TestCase):
    def test_afternoon_run_covers_next_24h(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)      # 北京 20:00
        self.assertEqual(run_live.analysis_window_end(now), now + timedelta(hours=24))

    def test_morning_run_stops_at_today_1500_beijing(self):
        now = datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc)       # 北京 08:00
        end = run_live.analysis_window_end(now)
        self.assertEqual(end, datetime(2026, 11, 6, 7, 0, tzinfo=timezone.utc))  # 北京 15:00

    def test_just_before_1300_boundary(self):
        now = datetime(2026, 11, 6, 4, 59, tzinfo=timezone.utc)      # 北京 12:59 → 剩 2 小时
        end = run_live.analysis_window_end(now)
        self.assertEqual(end, datetime(2026, 11, 6, 7, 0, tzinfo=timezone.utc))

    def test_hard_cap_36h(self):
        now = datetime(2026, 11, 6, 5, 0, tzinfo=timezone.utc)       # 北京 13:00 → +24h，低于 36h 顶
        self.assertLessEqual(run_live.analysis_window_end(now), now + timedelta(hours=36))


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
            fake_llm=False, fake_market=False, no_save=False, out="results.jsonl",
            json=False)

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

    def _pre_game_with_quote(self, hours_ahead: float = 0.5):
        # 每次运行用唯一 game_id：预测库跨测试共享（grading 在 import 时绑定路径），
        # 唯一 id 保证计数断言可重复。开赛默认 +30 分钟：任何时段运行都在窗口内
        #（窗口上限最紧的情形是北京 12:59 运行 → 当天 14:00，也有 61 分钟余量）
        self.gid = f"g{datetime.now(timezone.utc).strftime('%H%M%S%f')}"
        s = Store(self.db)
        t = datetime.now(timezone.utc).replace(microsecond=0)
        s.upsert_game(self.gid, (t + timedelta(hours=hours_ahead)).isoformat(), "BOS", "NYK",
                      None, None, "pre", None)
        s.add_market_quote(self.gid, "draftkings", t.isoformat(), spread_line=-4.5,
                           total_line=215.5, home_odds=1.5, away_odds=2.6)
        s.close()
        self.args.game_id = self.gid

    def _pred_count(self) -> int:
        con = grading.analysis_db()
        n = con.execute("SELECT COUNT(*) FROM predictions WHERE game_id=?",
                        (self.gid,)).fetchone()[0]
        con.close()
        return n

    def test_no_save_writes_nothing(self):
        # --no-save 试运行：有比赛、有盘口、分析成功，但不写任何文件/账本
        self._pre_game_with_quote()
        self.args.no_save = True
        with mock.patch.object(run_live, "pick_llm", return_value=pipe.FakeLLM()):
            self.assertEqual(self._run(), 0)
        self.assertFalse(os.path.exists("results.jsonl"))
        self.assertFalse(os.path.exists("reports"))
        self.assertEqual(self._pred_count(), 0)

    def test_default_run_saves_machine_record_and_report(self):
        self._pre_game_with_quote()
        with mock.patch.object(run_live, "pick_llm", return_value=pipe.FakeLLM()):
            self.assertEqual(self._run(), 0)
        self.assertTrue(os.path.exists("results.jsonl"))
        self.assertEqual(len(os.listdir("reports")), 1)
        self.assertEqual(self._pred_count(), 1)

    def test_game_id_outside_window_is_refused(self):
        # 手动指定单场同样遵守北京时间窗口规则：窗口外的比赛直接拒绝，不产生任何分析
        self._pre_game_with_quote(hours_ahead=40)
        with mock.patch.object(run_live, "pick_llm", return_value=pipe.FakeLLM()):
            self.assertEqual(self._run(), 1)
        self.assertFalse(os.path.exists("results.jsonl"))
        self.assertFalse(os.path.exists("reports"))
        self.assertEqual(self._pred_count(), 0)

    def test_arm_b_writes_to_analysis_db_b_only(self):
        self._pre_game_with_quote()
        db_a = os.path.join(self.tmp, "ana_a.sqlite")
        db_b = os.path.join(self.tmp, "ana_b.sqlite")
        self.args.arm = "b"
        with mock.patch.object(grading, "ANALYSIS_DB", db_a), \
                mock.patch.object(grading, "ANALYSIS_DB_B", db_b), \
                mock.patch.object(run_live, "pick_llm", return_value=pipe.FakeLLM()):
            self.assertEqual(self._run(), 0)
        self.assertFalse(os.path.exists(db_a))
        con_b = grading.analysis_db(db_b)
        n_b = con_b.execute("SELECT COUNT(*) FROM predictions WHERE game_id=?",
                            (self.gid,)).fetchone()[0]
        con_b.close()
        self.assertEqual(n_b, 1)
        self.assertTrue(os.path.exists("results_b.jsonl"))
        self.assertTrue(os.path.isdir("reports_b"))

    def test_model_and_weight_overrides_do_not_mutate_pipe_globals(self):
        self._pre_game_with_quote()
        self.args.no_save = True
        self.args.baseline = "ratings"
        self.args.model_a = "override-a"
        self.args.model_b = "override-b"
        self.args.model_weight = 0.42
        orig_w = dict(pipe.W)
        orig_a, orig_b = pipe.MODEL_A, pipe.MODEL_B
        fake_fit = {"n_rows": 10, "n_teams": 4, "hca": 2.5, "sd_m": 10.0, "sd_t": 14.0,
                    "ng": {"BOS": 10, "NYK": 10},
                    "att": {"BOS": 112.0, "NYK": 108.0},
                    "dfn": {"BOS": 107.0, "NYK": 109.0}}
        with mock.patch.object(run_live, "pick_llm", return_value=pipe.FakeLLM()), \
                mock.patch("nba_data.ratings.PowerRatingsBaseline._fit", return_value=fake_fit), \
                mock.patch.object(pipe, "run_snapshot", wraps=pipe.run_snapshot) as spy:
            self.assertEqual(self._run(), 0)
        self.assertEqual(pipe.MODEL_A, orig_a)
        self.assertEqual(pipe.MODEL_B, orig_b)
        self.assertEqual(pipe.W, orig_w)
        kwargs = spy.call_args.kwargs
        self.assertEqual(kwargs["model_a"], "override-a")
        self.assertEqual(kwargs["model_b"], "override-b")
        self.assertEqual(kwargs["weights"], {"p": 0.42, "spread": 0.42, "total": 0.42})


if __name__ == "__main__":
    unittest.main()
