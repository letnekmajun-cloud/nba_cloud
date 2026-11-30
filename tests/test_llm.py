"""LLM 调用层测试：Command Code 适配（无外网、无真实 key）。

用本地假 HTTP 服务器模拟 Command Code 的 /messages、/models 与各类错误码；
openai SDK 用桩替换（CI/云端采集不装它），所以这里只覆盖 /messages 路径与重试/降级逻辑，
/chat/completions 路径走的是官方 SDK，另见 test_chat_path_uses_sdk_with_expected_kwargs。

运行：  python -m unittest discover -t . -s tests -v
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import types
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")   # 沙箱代理不要拦本地假服务器
os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

import nba_llm_pipeline as pipe  # noqa: E402


class _FakeOpenAI:
    """openai.OpenAI 的桩：记录调用参数，返回固定内容或抛指定异常。"""
    instances: list["_FakeOpenAI"] = []

    def __init__(self, **kw):
        self.init_kw = kw
        self.calls: list[dict] = []
        self.raise_first: Exception | None = None
        _FakeOpenAI.instances.append(self)
        outer = self

        class _Completions:
            def create(self, **kwargs):
                outer.calls.append(kwargs)
                if outer.raise_first is not None:
                    e, outer.raise_first = outer.raise_first, None
                    raise e
                msg = types.SimpleNamespace(content='{"ok": true}')
                return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

        self.chat = types.SimpleNamespace(completions=_Completions())


class _Server:
    """记录请求、按脚本依次返回 (status, body) 的本地假服务器。"""

    def __init__(self):
        self.requests: list[dict] = []
        self.script: list[tuple[int, dict]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                # HTTP 头名不区分大小写（urllib 会改写成 Anthropic-version），统一小写便于断言
                outer.requests.append({"method": self.command, "path": self.path,
                                       "headers": {k.lower(): v for k, v in self.headers.items()},
                                       "body": body})
                status, payload = outer.script.pop(0) if outer.script else (200, {})
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _reply

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}/provider/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


OK_MSG = {"content": [{"type": "text", "text": '{"hello": "world"}'}]}


class TestRouting(unittest.TestCase):
    def test_messages_only(self):
        for m in ("claude-sonnet-5-5", "claude-haiku-4-5-20251001", "Claude-Opus-5-5"):
            self.assertTrue(pipe.messages_only(m), m)
        for m in ("deepseek/deepseek-v4-flash", "gpt-5.4", "glm-5.3-flash",
                  "z-ai/glm-5.3-flash", "moonshotai/Kimi-K3", "", None):
            self.assertFalse(pipe.messages_only(m), m)


class TestProviderPrefix(unittest.TestCase):
    """配置优先级：LLM > COMMANDCODE > CMD > OPENCODE；其余项与 key 取自同一前缀。"""

    def _load(self, env: dict):
        keys = [f"{p}_{n}" for p in pipe._PREFIXES for n in ("API_KEY", "BASE_URL", "MODEL_A",
                                                             "MODEL_B")]
        clean = {k: v for k, v in os.environ.items() if k not in keys}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
                mock.patch("pathlib.Path.is_file", return_value=False):   # 不读真实 .env
            return importlib.reload(pipe)

    def tearDown(self):
        self._load({})

    def test_docs_default_cmd_api_key(self):
        m = self._load({"CMD_API_KEY": "k", "CMD_MODEL_A": "a", "CMD_MODEL_B": "b"})
        self.assertEqual((m.PROVIDER_PREFIX, m.API_KEY, m.MODEL_A, m.MODEL_B), ("CMD", "k", "a", "b"))
        self.assertEqual(m.BASE_URL, "https://api.commandcode.ai/provider/v1")

    def test_new_key_beats_leftover_opencode_vars(self):
        m = self._load({"OPENCODE_API_KEY": "old", "OPENCODE_MODEL_A": "oa",
                        "OPENCODE_BASE_URL": "https://opencode.ai/zen/v1",
                        "COMMANDCODE_API_KEY": "new", "COMMANDCODE_MODEL_A": "na",
                        "COMMANDCODE_MODEL_B": "nb"})
        self.assertEqual((m.PROVIDER_PREFIX, m.API_KEY, m.MODEL_A), ("COMMANDCODE", "new", "na"))
        self.assertEqual(m.BASE_URL, "https://api.commandcode.ai/provider/v1")   # 旧 base 不串用

    def test_legacy_opencode_only_still_works(self):
        m = self._load({"OPENCODE_API_KEY": "old", "OPENCODE_MODEL_A": "x"})
        self.assertEqual(m.PROVIDER_PREFIX, "OPENCODE")
        self.assertEqual(m.MODEL_A, "x")


class TestMessagesPath(unittest.TestCase):
    def setUp(self):
        self.srv = _Server()
        sys.modules["openai"] = types.SimpleNamespace(OpenAI=_FakeOpenAI)
        _FakeOpenAI.instances.clear()

    def tearDown(self):
        self.srv.close()
        sys.modules.pop("openai", None)

    def _client(self, **kw):
        return pipe.LLMClient(base_url=self.srv.base, api_key="secret", **kw)

    def test_request_shape(self):
        self.srv.script = [(200, OK_MSG)]
        out = self._client().chat("claude-sonnet-5-5", [
            {"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}], 0.3)
        self.assertEqual(json.loads(out), {"hello": "world"})
        r = self.srv.requests[0]
        self.assertEqual((r["method"], r["path"]), ("POST", "/provider/v1/messages"))
        self.assertEqual(r["headers"]["authorization"], "Bearer secret")
        self.assertEqual(r["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(r["body"]["system"], "SYS")                       # system 单独上提
        self.assertEqual(r["body"]["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(r["body"]["max_tokens"], 8192)                    # /messages 必填
        self.assertEqual(r["body"]["temperature"], 0.3)
        self.assertNotIn("opencode", json.dumps(r["headers"]).lower())     # 不带旧服务商头

    def test_opencode_session_header_only_for_opencode_host(self):
        c = pipe.LLMClient(base_url="https://opencode.ai/zen/v1", api_key="k")
        self.assertIn("x-opencode-session", c.headers)
        self.assertNotIn("x-opencode-session", self._client().headers)

    def test_temperature_rejected_falls_back_and_is_remembered(self):
        self.srv.script = [
            (400, {"error": {"type": "invalid_request_error",
                             "message": "`temperature` may not be set for this model"}}),
            (200, OK_MSG), (200, OK_MSG)]
        c = self._client()
        with mock.patch("time.sleep"):
            c.chat("claude-opus-5-5", [{"role": "user", "content": "x"}], 0.3)
            c.chat("claude-opus-5-5", [{"role": "user", "content": "y"}], 0.3)
        bodies = [r["body"] for r in self.srv.requests]
        self.assertIn("temperature", bodies[0])
        self.assertNotIn("temperature", bodies[1])
        self.assertNotIn("temperature", bodies[2])                         # 记住了，不再试

    def test_fatal_statuses_are_not_retried(self):
        for code in (401, 403, 413):
            self.srv.requests.clear()
            self.srv.script = [(code, {"error": {"type": "x", "message": "nope"}})]
            with mock.patch("time.sleep"), self.assertRaises(pipe.LLMHTTPError) as cm:
                self._client().chat("claude-sonnet-5-5", [{"role": "user", "content": "x"}], 0)
            self.assertEqual(cm.exception.status_code, code)
            self.assertEqual(len(self.srv.requests), 1, code)

    def test_transient_statuses_are_retried(self):
        # 注意：429 已改为「切兜底模型」（见 test_core.TestRateLimitFallback），
        # 这里用其它瞬时错误验证同模型重试 + 指数退避。
        self.srv.script = [(502, {"error": {}}), (503, {"error": {}}), (200, OK_MSG)]
        with mock.patch("time.sleep") as sl:
            out = self._client().chat("claude-sonnet-5-5", [{"role": "user", "content": "x"}], 0)
        self.assertEqual(json.loads(out), {"hello": "world"})
        self.assertEqual(len(self.srv.requests), 3)
        self.assertEqual([c.args[0] for c in sl.call_args_list], [1, 2])   # 指数退避

    def test_list_models_shows_supported_endpoints(self):
        self.srv.script = [(200, {"data": [
            {"id": "claude-sonnet-5-5", "supported_endpoints": ["/messages"]},
            {"id": "deepseek/deepseek-v4-flash",
             "supported_endpoints": ["/chat/completions", "/responses"]},
            {"id": "plain"}]})]
        out = self._client().list_models()
        self.assertEqual(self.srv.requests[0]["path"], "/provider/v1/models")
        self.assertEqual(out[0], "claude-sonnet-5-5  [/messages]")
        self.assertEqual(out[2], "plain")

    def test_chat_path_uses_sdk_with_expected_kwargs(self):
        c = self._client()
        sdk = _FakeOpenAI.instances[-1]
        self.assertEqual(sdk.init_kw["base_url"], self.srv.base)
        self.assertEqual(sdk.init_kw["max_retries"], 0)
        c.chat("deepseek/deepseek-v4-flash", [{"role": "user", "content": "x"}], 0.3)
        self.assertEqual(sdk.calls[0]["model"], "deepseek/deepseek-v4-flash")
        self.assertEqual(sdk.calls[0]["temperature"], 0.3)
        self.assertEqual(self.srv.requests, [])                            # 没走 /messages

    def test_chat_path_temperature_fallback(self):
        c = self._client()
        sdk = _FakeOpenAI.instances[-1]
        err = RuntimeError("Error code: 400 - temperature is not supported")
        err.status_code = 400
        sdk.raise_first = err
        with mock.patch("time.sleep"):
            c.chat("gpt-6-luna", [{"role": "user", "content": "x"}], 0.3)
        self.assertIn("temperature", sdk.calls[0])
        self.assertNotIn("temperature", sdk.calls[1])

    def test_timeout_configurable(self):
        with mock.patch.dict(os.environ, {"LLM_TIMEOUT": "240"}):
            self.assertEqual(self._client().timeout, 240.0)


class TestStageBFailureIsNotSilent(unittest.TestCase):
    """调用层故障（鉴权/权限）不能被阶段 B 当成"样本不足"吞掉。"""

    def _args(self):
        game = pipe.Game("g", "BOS", "NYK", datetime.now(timezone.utc))
        base = pipe.Baseline(0.6, 3.0, 12.0, 220.0, 18.0, [])
        market = {"spread_line": -3.0, "total_line": 220.0, "home_odds": 1.6, "away_odds": 2.4}
        facts = pipe.FactsA(game_id="g", as_of="now")
        return game, datetime.now(timezone.utc), base, market, facts, {}

    class _Raises:
        def __init__(self, exc):
            self.exc = exc

        def chat(self, model, messages, temperature):
            raise self.exc

    def test_auth_error_propagates(self):
        with self.assertRaises(pipe.LLMHTTPError):
            pipe.review(self._Raises(pipe.LLMHTTPError(403, "upgrade_required")), *self._args())

    def test_schema_garbage_is_tolerated(self):
        class Garbage:
            def chat(self, model, messages, temperature):
                return "not json"
        with mock.patch.object(pipe, "log_call"):
            self.assertEqual(pipe.review(Garbage(), *self._args()), [])    # 样本作废，不抛


if __name__ == "__main__":
    unittest.main()
