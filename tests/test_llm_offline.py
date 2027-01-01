import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from tracecoach.llm.providers import (
    AnthropicProvider,
    CodexCliProvider,
    LLMError,
    OpenAICompatProvider,
    extract_json,
    make_provider,
)
from tracecoach.llm.planner import LLMStrategyPlanner

SECRET_KEY = "sk-supersecretkey9876543210abcdef"

KEY_ENV_VARS = [
    "MOONSHOT_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "ZHIPUAI_API_KEY",
    "OPENAI_API_KEY", "MINIMAX_API_KEY", "ANTHROPIC_API_KEY", "TC_API_KEY",
]


class _MockState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.requests = []
        self.mode = "ok"
        self.sleep_s = 0.0


STATE = _MockState()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Keep test output quiet.
        pass

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {"_raw": raw.decode("utf-8", errors="replace")}
        STATE.requests.append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        })

        if STATE.sleep_s > 0:
            time.sleep(STATE.sleep_s)

        mode = STATE.mode

        if mode == "auth401":
            self._send_json(401, {"error": {"message": f"Invalid API key: {SECRET_KEY} (Bearer {SECRET_KEY})"}})
            return
        if mode == "auth403":
            self._send_json(403, {"error": {"message": f"forbidden key {SECRET_KEY}"}})
            return
        if mode == "retry400":
            if "response_format" in body:
                self._send_json(400, {"error": {"message": "response_format is not supported by this model"}})
            else:
                self._send_json(200, {"choices": [{"message": {"content": '{"summary":"retried-ok"}'}}]})
            return

        if self.path.endswith("/v1/messages") or self.path == "/v1/messages":
            self._send_json(200, {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "internal reasoning, not json"},
                    {"type": "text", "text": "```json\n{\"role\":\"decoupling\",\"summary\":\"ok-anthropic\"}\n```"},
                ],
            })
            return

        # Default OpenAI-compatible completion
        self._send_json(200, {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "Here is the plan:\n```json\n{\"role\":\"decoupling\",\"via_refdes\":[\"C4\"],\"warnings\":[]}\n```",
                }
            }]
        })


class FakeProvider:
    def __init__(self, result=None, name="fake-llm"):
        self.name = name
        self.result = result if result is not None else {"role": "signal", "summary": "ok"}
        self.calls = []

    def complete_json(self, system_prompt, user_prompt):
        self.calls.append((system_prompt, user_prompt))
        return self.result


class LLMOfflineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        STATE.reset()

    def test_01_extract_json_plain_and_dict(self):
        self.assertEqual(extract_json('{"a": 1}'), {"a": 1})
        self.assertEqual(extract_json('  \ufeff {"b": [1, 2]} \n'), {"b": [1, 2]})
        self.assertEqual(extract_json({"c": 3}), {"c": 3})

    def test_02_extract_json_fences_and_surrounding_text(self):
        self.assertEqual(extract_json("```json\n{\"x\": 1}\n```"), {"x": 1})
        self.assertEqual(extract_json("```\n{\"y\": 2}\n```"), {"y": 2})
        self.assertEqual(extract_json('前言说明文字...\n{"z": 3, "n": {"k": 9}}\n后置解释文字'), {"z": 3, "n": {"k": 9}})

    def test_03_extract_json_non_dict_raises_parse(self):
        for bad in ("[1, 2, 3]", "123", '"just a string"', "no braces at all", "{broken json", None, 42):
            with self.subTest(bad=bad):
                with self.assertRaises(LLMError) as cm:
                    extract_json(bad)
                self.assertEqual(cm.exception.kind, "parse")

    def test_04_llmerror_message_redacts_secret(self):
        err = LLMError("auth", status=401, provider="test", message=f"bad key {SECRET_KEY} and sk-anothersecret123456", api_key=SECRET_KEY)
        text = str(err)
        self.assertNotIn(SECRET_KEY, text)
        self.assertNotIn("sk-anothersecret123456", text)
        self.assertIn("sk-***", text)
        self.assertIn("auth", text)
        self.assertEqual(err.kind, "auth")
        self.assertEqual(err.status, 401)
        self.assertNotIn(SECRET_KEY, repr(err))

    def test_05_openai_url_join_variants(self):
        cases = [
            (self.base_url + "/v1", "/v1/chat/completions"),
            (self.base_url + "/v1/", "/v1/chat/completions"),
            (self.base_url + "/v4", "/v4/chat/completions"),
            (self.base_url + "/custom/chat/completions", "/custom/chat/completions"),
            (self.base_url + "/api", "/api/v1/chat/completions"),
            (self.base_url, "/v1/chat/completions"),
        ]
        for base, expected_path in cases:
            with self.subTest(base=base):
                STATE.requests.clear()
                p = OpenAICompatProvider(api_key="k", model="m", base_url=base)
                out = p.complete_json("sys", "usr")
                self.assertEqual(out["role"], "decoupling")
                self.assertEqual(len(STATE.requests), 1)
                self.assertEqual(STATE.requests[0]["path"], expected_path)

    def test_06_openai_request_fields_and_extra_body(self):
        p = OpenAICompatProvider(
            api_key=SECRET_KEY, model="my-model", base_url=self.base_url + "/v1",
            timeout_s=5.0, name="test-oai", extra_body={"top_p": 0.9},
        )
        out = p.complete_json("你是系统提示", "用户输入")
        self.assertEqual(out["via_refdes"], ["C4"])
        req = STATE.requests[-1]
        self.assertEqual(req["headers"].get("authorization"), f"Bearer {SECRET_KEY}")
        self.assertEqual(req["body"]["model"], "my-model")
        self.assertEqual(req["body"]["temperature"], 0.2)
        self.assertEqual(req["body"]["response_format"], {"type": "json_object"})
        self.assertEqual(req["body"]["top_p"], 0.9)
        self.assertEqual(req["body"]["messages"][0], {"role": "system", "content": "你是系统提示"})
        self.assertEqual(req["body"]["messages"][1], {"role": "user", "content": "用户输入"})

    def test_07_openai_400_retries_without_response_format(self):
        STATE.mode = "retry400"
        p = OpenAICompatProvider(api_key="k", model="m", base_url=self.base_url + "/v1")
        out = p.complete_json("sys", "usr")
        self.assertEqual(out, {"summary": "retried-ok"})
        self.assertEqual(len(STATE.requests), 2)
        self.assertIn("response_format", STATE.requests[0]["body"])
        self.assertNotIn("response_format", STATE.requests[1]["body"])
        # Model and messages still present on retry
        self.assertEqual(STATE.requests[1]["body"]["model"], "m")

    def test_08_openai_401_and_403_auth_and_redaction(self):
        for mode, status in (("auth401", 401), ("auth403", 403)):
            with self.subTest(mode=mode):
                STATE.mode = mode
                p = OpenAICompatProvider(api_key=SECRET_KEY, model="m", base_url=self.base_url + "/v1", name="sec-oai")
                with self.assertRaises(LLMError) as cm:
                    p.complete_json("s", "u")
                e = cm.exception
                self.assertEqual(e.kind, "auth")
                self.assertEqual(e.status, status)
                self.assertNotIn(SECRET_KEY, str(e))
                self.assertNotIn(SECRET_KEY, repr(e))
                self.assertIn("sk-***", str(e))
                # 401/403 must NOT trigger the 400 retry
                self.assertEqual(len(STATE.requests), 1)
                STATE.reset()

    def test_09_openai_timeout_within_1s(self):
        STATE.sleep_s = 2.5
        p = OpenAICompatProvider(api_key="k", model="m", base_url=self.base_url + "/v1", timeout_s=0.25)
        t0 = time.monotonic()
        with self.assertRaises(LLMError) as cm:
            p.complete_json("s", "u")
        elapsed = time.monotonic() - t0
        self.assertEqual(cm.exception.kind, "timeout")
        self.assertLess(elapsed, 1.0, f"timeout raised too late: {elapsed:.3f}s")
        STATE.sleep_s = 0.0

    def test_10_openai_malformed_content_raises_parse(self):
        # Serve a non-dict JSON inside content by intercepting extract response via mock handler mode:
        with mock.patch.object(OpenAICompatProvider, "_endpoint", return_value=self.base_url + "/v1/chat/completions"):
            with mock.patch("tracecoach.llm.providers._post_json", return_value={"choices": [{"message": {"content": "[1,2]"}}]}):
                p = OpenAICompatProvider(api_key="k", model="m", base_url=self.base_url)
                with self.assertRaises(LLMError) as cm:
                    p.complete_json("s", "u")
                self.assertEqual(cm.exception.kind, "parse")

    def test_11_anthropic_content_parse_headers_and_url(self):
        p = AnthropicProvider(api_key=SECRET_KEY, model="claude-test", base_url=self.base_url)
        out = p.complete_json("sys", "usr")
        self.assertEqual(out, {"role": "decoupling", "summary": "ok-anthropic"})
        req = STATE.requests[-1]
        self.assertEqual(req["path"], "/v1/messages")
        self.assertEqual(req["headers"].get("x-api-key"), SECRET_KEY)
        self.assertEqual(req["headers"].get("anthropic-version"), "2023-06-01")
        self.assertEqual(req["body"]["system"], "sys")

        # Base URL already containing /v1 must not duplicate /v1
        STATE.requests.clear()
        p2 = AnthropicProvider(api_key=SECRET_KEY, model="claude-test", base_url=self.base_url + "/v1")
        p2.complete_json("s", "u")
        self.assertEqual(STATE.requests[-1]["path"], "/v1/messages")

    def test_12_anthropic_never_reads_env_base_url(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9/evil-proxy"}):
            p = AnthropicProvider(api_key="k", model="claude-x")
            self.assertEqual(p.base_url, "https://api.anthropic.com")
            self.assertEqual(p._endpoint(), "https://api.anthropic.com/v1/messages")
            # make_provider('anthropic') must also ignore ANTHROPIC_BASE_URL
            p2 = make_provider("anthropic", api_key="k")
            self.assertIsInstance(p2, AnthropicProvider)
            self.assertEqual(p2.base_url, "https://api.anthropic.com")

    def test_13_make_provider_missing_key_auth_messages(self):
        clean_env = {k: v for k, v in os.environ.items() if k not in KEY_ENV_VARS}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            cases = [
                ("moonshot", "MOONSHOT_API_KEY"),
                ("kimi", "MOONSHOT_API_KEY"),
                ("deepseek", "DEEPSEEK_API_KEY"),
                ("qwen", "DASHSCOPE_API_KEY"),
                ("zhipu", "ZHIPUAI_API_KEY"),
                ("openai", "OPENAI_API_KEY"),
                ("minimax", "MINIMAX_API_KEY"),
                ("anthropic", "ANTHROPIC_API_KEY"),
                ("openai-compat", "OPENAI_API_KEY"),
            ]
            for spec, expected_env in cases:
                with self.subTest(spec=spec):
                    kwargs = {}
                    if spec == "openai-compat":
                        kwargs = {"base_url": self.base_url + "/v1", "model": "m"}
                    with self.assertRaises(LLMError) as cm:
                        make_provider(spec, **kwargs)
                    self.assertEqual(cm.exception.kind, "auth")
                    self.assertIn(expected_env, str(cm.exception))

    def test_14_make_provider_presets_defaults_and_overrides(self):
        env = {
            "MOONSHOT_API_KEY": "k1", "DEEPSEEK_API_KEY": "k2", "DASHSCOPE_API_KEY": "k3",
            "ZHIPUAI_API_KEY": "k4", "OPENAI_API_KEY": "k5", "MINIMAX_API_KEY": "k6",
            "ANTHROPIC_API_KEY": "k7", "TC_API_KEY": "tc-key",
        }
        with mock.patch.dict(os.environ, env):
            p_kimi = make_provider("kimi")
            self.assertIsInstance(p_kimi, OpenAICompatProvider)
            self.assertEqual(p_kimi.base_url, "https://api.moonshot.cn/v1")
            self.assertEqual(p_kimi.model, "kimi-k3.2-flash")
            self.assertEqual(p_kimi.api_key, "k1")

            self.assertEqual(make_provider("deepseek").model, "deepseek-chat")
            p_qwen = make_provider("aliyun")
            self.assertEqual(p_qwen.base_url, "https://dashscope.aliyuncs.com/compatible-mode/v1")
            self.assertEqual(p_qwen.model, "qwen-plus")
            p_glm = make_provider("glm")
            self.assertEqual(p_glm.base_url, "https://open.bigmodel.cn/api/paas/v4")
            self.assertEqual(p_glm.model, "glm-4-flash")
            self.assertEqual(make_provider("openai").model, "gpt-4o-mini")
            self.assertEqual(make_provider("minimax").model, "MiniMax-M2.7")
            self.assertEqual(make_provider("minimax").base_url, "https://api.minimaxi.com/v1")

            p_claude = make_provider("claude")
            self.assertIsInstance(p_claude, AnthropicProvider)
            self.assertEqual(p_claude.model, "claude-sonnet-4-5")

            p_codex = make_provider("codex")
            self.assertIsInstance(p_codex, CodexCliProvider)

            # Custom openai-compatible uses OPENAI_API_KEY first, then TC_API_KEY
            p_custom = make_provider("custom", base_url=self.base_url + "/v1", model="my-m")
            self.assertEqual(p_custom.api_key, "k5")
            # Remove OPENAI_API_KEY to test TC_API_KEY fallback explicitly
            with mock.patch.dict(os.environ, {"TC_API_KEY": "tc-only"}, clear=False):
                os.environ.pop("OPENAI_API_KEY", None)
                p_tc = make_provider("newapi", base_url=self.base_url + "/v1", model="m2")
                self.assertEqual(p_tc.api_key, "tc-only")

            # End-to-end through a make_provider instance against local mock server
            p_live = make_provider("deepseek", model="ds-custom", base_url=self.base_url + "/v1", api_key="explicit")
            res = p_live.complete_json("sys", "usr")
            self.assertEqual(res["role"], "decoupling")
            self.assertEqual(STATE.requests[-1]["body"]["model"], "ds-custom")

    def test_15_planner_propose_passes_context_and_user_prompt(self):
        fp = FakeProvider(result={"role": "decoupling", "via_refdes": ["C4"]}, name="stub-name")
        planner = LLMStrategyPlanner(fp)
        self.assertEqual(planner.provider_name, "stub-name")

        context = {
            "target_net": "3V3",
            "allowed_via_refdes": ["C4", "C3"],
            "safety_warnings": ["CC2 缺少 5.1k 下拉，请勿修改安全告警"],
            "load_current_ma": 150,
        }
        out = planner.propose(context, user_prompt="请优先靠近 MCU 电源脚")
        self.assertEqual(out, {"role": "decoupling", "via_refdes": ["C4"]})
        self.assertEqual(len(fp.calls), 1)
        sys_p, usr_p = fp.calls[0]
        for field in ("role", "summary", "explain_points", "via_refdes", "min_width_mil", "track_gap_mil", "recommended_vias", "avoid_sources", "warnings"):
            self.assertIn(field, sys_p)
        self.assertIn("allowed_via_refdes", sys_p)
        self.assertIn("safety_warnings", sys_p)
        self.assertIn(json.dumps(context, ensure_ascii=False), usr_p)
        self.assertIn("请优先靠近 MCU 电源脚", usr_p)

        # Without extra user_prompt
        fp.calls.clear()
        planner2 = LLMStrategyPlanner(fp, provider_name="custom-label")
        self.assertEqual(planner2.provider_name, "custom-label")
        planner2.propose({"target_net": "5V"})
        self.assertIn(json.dumps({"target_net": "5V"}, ensure_ascii=False), fp.calls[0][1])

    def test_16_planner_end_to_end_over_local_http(self):
        p = OpenAICompatProvider(api_key="k", model="m", base_url=self.base_url + "/v1", name="local-oai")
        planner = LLMStrategyPlanner(p)
        ctx = {"allowed_via_refdes": ["C4"], "safety_warnings": []}
        out = planner.propose(ctx, "extra")
        self.assertEqual(out["via_refdes"], ["C4"])
        sent_user = STATE.requests[-1]["body"]["messages"][1]["content"]
        self.assertIn(json.dumps(ctx, ensure_ascii=False), sent_user)
        self.assertIn("extra", sent_user)

    def test_17_no_env_proxy_used(self):
        # Even if HTTP_PROXY points at a dead port, direct ProxyHandler({}) reaches local server.
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
            p = OpenAICompatProvider(api_key="k", model="m", base_url=self.base_url + "/v1", timeout_s=3.0)
            out = p.complete_json("s", "u")
            self.assertEqual(out["role"], "decoupling")

    def test_18_codex_cli_provider_offline_and_env_scrub(self):
        with tempfile.TemporaryDirectory(prefix="tc_fake_codex_") as tmp:
            fake_py = os.path.join(tmp, "fake_codex.py")
            with open(fake_py, "w", encoding="utf-8") as f:
                f.write(
                    "import os, sys, json\n"
                    "args = sys.argv[1:]\n"
                    "if 'help' in ' '.join(args):\n"
                    "    print('--sandbox --skip-git-repo-check --output-last-message -C --model')\n"
                    "    sys.exit(0)\n"
                    "prompt = sys.stdin.read()\n"
                    "leaked = any(k in os.environ for k in ('ANTHROPIC_BASE_URL','ANTHROPIC_API_KEY','ANTHROPIC_AUTH_TOKEN'))\n"
                    "payload = {'ok': True, 'leaked': leaked, 'sandbox': '--sandbox' in args and 'read-only' in args}\n"
                    "out_file = args[args.index('--output-last-message') + 1] if '--output-last-message' in args else None\n"
                    "if out_file:\n"
                    "    open(out_file, 'w', encoding='utf-8').write(json.dumps(payload))\n"
                    "print(json.dumps(payload))\n"
                )
            with mock.patch.dict(os.environ, {
                "ANTHROPIC_BASE_URL": "http://proxy.invalid",
                "ANTHROPIC_API_KEY": "sk-anthropic-leak",
                "ANTHROPIC_AUTH_TOKEN": "tok-leak",
            }):
                cp = CodexCliProvider(model="gpt-test", timeout_s=15.0, codex_bin=fake_py)
                out = cp.complete_json("sys", "usr")
                self.assertTrue(out["ok"])
                self.assertFalse(out["leaked"], "CodexCliProvider must scrub ANTHROPIC_* env vars")
                self.assertTrue(out["sandbox"])

            # Timeout kill test with a sleeping fake codex
            sleep_py = os.path.join(tmp, "sleep_codex.py")
            with open(sleep_py, "w", encoding="utf-8") as f:
                f.write("import sys, time\nif '--help' not in sys.argv: time.sleep(10)\n")
            cp_slow = CodexCliProvider(timeout_s=0.3, codex_bin=sleep_py)
            t0 = time.monotonic()
            with self.assertRaises(LLMError) as cm:
                cp_slow.complete_json("s", "u")
            elapsed = time.monotonic() - t0
            self.assertEqual(cm.exception.kind, "timeout")
            self.assertLess(elapsed, 3.0)


if __name__ == "__main__":
    import unittest
    unittest.main()
