"""MCP server tests: the real server over HTTP, with a fake chompass-meal binary.

Needs the packages in mcp/requirements.txt (skipped without them):
    python3.12 -m venv .venv && .venv/bin/pip install -r mcp/requirements.txt
    .venv/bin/python -m unittest discover tests
"""

import asyncio
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "mcp" / "chompass_mcp.py"
HAVE_MCP = importlib.util.find_spec("mcp") is not None and importlib.util.find_spec("uvicorn") is not None
TOKEN = "t0k3n-" + "a1" * 20
PUBLIC_HOST = "chompass.example.org"

FAKE_BIN = r'''
import json, os, sys
args = sys.argv[1:]
if any("FAIL" in a for a in args):
    print(json.dumps({"error": "WebDAV GET failed: HTTP 401"}), file=sys.stderr)
    sys.exit(1)
if any("CRASH" in a for a in args):
    print("Traceback (most recent call last):\nValueError: boom", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"argv": args, "note": os.environ.get("CHOMPASS_NOTE"),
                  "leaked": sorted(k for k in os.environ if k.startswith("CHOMPASS_MCP_"))}))
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAVE_MCP, "mcp/uvicorn not installed (pip install -r mcp/requirements.txt)")
class McpServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="chompass-mcp-test-"))
        (cls.tmp / "token").write_text(TOKEN + "\n")
        fake = cls.tmp / "fake_chompass_meal.py"
        fake.write_text(FAKE_BIN)
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.log_path = cls.tmp / "server.log"
        env = dict(os.environ,
                   CHOMPASS_MCP_TOKEN_FILE=str(cls.tmp / "token"),
                   CHOMPASS_MCP_PORT=str(cls.port),
                   CHOMPASS_MCP_ALLOWED_HOSTS=PUBLIC_HOST,
                   CHOMPASS_MEAL_BIN=f"{shlex.quote(sys.executable)} {shlex.quote(str(fake))}")
        cls.log_file = cls.log_path.open("w")
        cls.proc = subprocess.Popen([sys.executable, str(SERVER)], env=env, cwd=cls.tmp,
                                    stdout=cls.log_file, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            cls.tearDownClass()
            raise RuntimeError("server did not start: " + cls.log_path.read_text())

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(10)
        cls.log_file.close()

    # -- helpers

    def http(self, path, body=None, headers=None, method=None):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, raw.decode()

    def rpc(self, method, params=None, path=None, headers=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        return self.http(path or f"/mcp/{TOKEN}", body, headers)

    def call(self, name, arguments):
        status, out = self.rpc("tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(status, 200, out)
        return out["result"]

    # -- HTTP and auth

    def test_healthz_needs_no_auth(self):
        status, out = self.http("/healthz", method="GET")
        self.assertEqual(status, 200)
        self.assertTrue(out["ok"])

    def test_no_token_is_401(self):
        status, out = self.rpc("tools/list", path="/mcp")
        self.assertEqual(status, 401)
        self.assertEqual(out, {"error": "unauthorized"})

    def test_bad_tokens_are_401(self):
        self.assertEqual(self.rpc("tools/list", path="/mcp", headers={"Authorization": "Bearer nope"})[0], 401)
        self.assertEqual(self.rpc("tools/list", path="/mcp/nope")[0], 401)
        self.assertEqual(self.rpc("tools/list", path=f"/mcp/{TOKEN[:-1]}")[0], 401)
        self.assertEqual(self.rpc("tools/list", path=f"/mcp/{TOKEN}/extra")[0], 401)
        self.assertEqual(self.rpc("tools/list", path="/mcp", headers={"Authorization": f"Basic {TOKEN}"})[0], 401)
        self.assertEqual(self.rpc("tools/list", path=f"/{TOKEN}")[0], 401)
        self.assertEqual(self.http("/", method="GET")[0], 401)

    def test_oauth_discovery_is_404(self):
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"):
            self.assertEqual(self.http(path, method="GET")[0], 404)
        self.assertEqual(self.http(f"/.well-known/oauth-protected-resource/mcp/{TOKEN}", method="GET")[0], 404)

    def test_get_and_delete_are_405_when_authed(self):
        for m in ("GET", "DELETE", "HEAD"):
            status, _ = self.http(f"/mcp/{TOKEN}", method=m)
            self.assertEqual(status, 405, m)
        self.assertEqual(self.http("/mcp/nope", method="GET")[0], 401)

    def test_log_has_rpc_method_not_params(self):
        self.call("log_meal", {"description": "secret-porridge-text"})
        time.sleep(0.2)
        log = self.log_path.read_text()
        self.assertIn("rpc=tools/call:log_meal", log)
        self.assertNotIn("secret-porridge-text", log)

    def test_bearer_token_works(self):
        status, out = self.rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "curl", "version": "1"}}, path="/mcp",
            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["result"]["serverInfo"]["name"], "chompass-meal")
        self.assertIn("log_meal", out["result"]["instructions"])

    def test_path_token_works_with_trailing_slash(self):
        status, out = self.rpc("tools/list", path=f"/mcp/{TOKEN}/")
        self.assertEqual(status, 200, out)

    def test_host_check_allows_public_name_only(self):
        status, _ = self.rpc("tools/list", headers={"Host": PUBLIC_HOST})
        self.assertEqual(status, 200)
        status, _ = self.rpc("tools/list", headers={"Host": "evil.example"})
        self.assertEqual(status, 421)

    def test_token_never_logged(self):
        self.rpc("tools/list")
        self.rpc("tools/list", path="/mcp/wrong-token-value")
        self.http(f"/.well-known/oauth-protected-resource/mcp/{TOKEN}", method="GET")
        time.sleep(0.2)
        log = self.log_path.read_text()
        self.assertNotIn(TOKEN, log)
        self.assertNotIn("wrong-token-value", log)
        self.assertIn("/mcp/[redacted] 200", log)

    # -- tools

    def test_tools_list(self):
        status, out = self.rpc("tools/list")
        self.assertEqual(status, 200, out)
        tools = {t["name"]: t for t in out["result"]["tools"]}
        self.assertEqual(set(tools), {"log_meal", "log_items", "get_day", "update_entry", "delete_entries",
                                      "remember_food_fact", "get_food_memory"})
        self.assertTrue(tools["get_day"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["get_food_memory"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["delete_entries"]["annotations"]["destructiveHint"])
        self.assertFalse(tools["log_meal"]["annotations"]["readOnlyHint"])
        self.assertIn("verbatim", tools["log_meal"]["inputSchema"]["properties"]["description"]["description"])
        self.assertIn("photo", tools["log_meal"]["description"])
        self.assertNotIn("ctx", tools["log_meal"]["inputSchema"]["properties"])

    def test_log_meal_round_trip(self):
        res = self.call("log_meal", {"description": "-two eggs on toast for breakfast", "date": "yesterday"})
        self.assertFalse(res["isError"], res)
        out = res["structuredContent"]
        self.assertEqual(out["argv"], ["log", "--date", "yesterday", "--", "-two eggs on toast for breakfast"])
        self.assertEqual(json.loads(res["content"][0]["text"])["argv"], out["argv"])
        self.assertEqual(out["leaked"], [])  # the token file path does not reach the CLI

    def test_other_tools_build_argv(self):
        a = self.call("log_items", {"items": [{"name": "Protein Bar", "calories": 210, "protein_g": 20,
                                               "fiber_g": 3, "meal_type": "snack"}]})["structuredContent"]["argv"]
        self.assertEqual(a[:2], ["add-json", "--"])
        self.assertEqual(json.loads(a[2]), [{"name": "Protein Bar", "calories": 210.0, "protein_g": 20.0,
                                             "meal_type": "snack", "fiber_g": 3}])
        self.assertEqual(self.call("get_day", {})["structuredContent"]["argv"], ["day", "--", "today"])
        a = self.call("update_entry", {"entry_id": "1249dc3f", "changes": {"quantity_g": 300},
                                       "scale_to_grams": True})["structuredContent"]["argv"]
        self.assertEqual(a, ["update", "--scale-to-grams", "--", "1249dc3f", '{"quantity_g": 300}'])
        a = self.call("delete_entries", {"entry_ids": ["1249dc3f", "24de7ca3"]})["structuredContent"]["argv"]
        self.assertEqual(a, ["delete", "--", "1249dc3f", "24de7ca3"])
        a = self.call("remember_food_fact", {"fact": "I use 0% Greek yoghurt"})["structuredContent"]["argv"]
        self.assertEqual(a, ["remember", "--", "I use 0% Greek yoghurt"])
        self.assertEqual(self.call("get_food_memory", {})["structuredContent"]["argv"], ["memory"])

    def test_cli_error_becomes_tool_error(self):
        res = self.call("log_meal", {"description": "FAIL please"})
        self.assertTrue(res["isError"])
        self.assertIn("WebDAV GET failed: HTTP 401", res["content"][0]["text"])
        res = self.call("get_day", {"date": "CRASH"})  # rejected before the CLI runs
        self.assertTrue(res["isError"])
        self.assertIn("YYYY-MM-DD", res["content"][0]["text"])
        res = self.call("remember_food_fact", {"fact": "CRASH test"})
        self.assertTrue(res["isError"])
        self.assertIn("ValueError: boom", res["content"][0]["text"])
        res = self.call("delete_entries", {"entry_ids": [""]})
        self.assertTrue(res["isError"])

    def test_note_uses_client_name(self):
        """Legacy stateless requests carry no clientInfo; 2026-07-28 requests and the SDK client do."""
        note = self.call("log_meal", {"description": "a banana"})["structuredContent"]["note"]
        self.assertEqual(note, "Logged via an AI chat (MCP)")

        from mcp import Client
        from mcp.types import Implementation

        async def go(mode):
            async with Client(f"{self.base}/mcp/{TOKEN}", mode=mode,
                              client_info=Implementation(name="Test Chat", version="1.0")) as c:
                tools = await c.list_tools()
                self.assertEqual(len(tools.tools), 7)
                r = await c.call_tool("log_meal", {"description": "a banana"})
                return r.structured_content["note"]

        self.assertEqual(asyncio.run(go("auto")), "Logged via Test Chat (MCP)")
        self.assertEqual(asyncio.run(go("legacy")), "Logged via an AI chat (MCP)")


@unittest.skipUnless(HAVE_MCP, "mcp/uvicorn not installed")
class StartupTests(unittest.TestCase):
    def start(self, token_file):
        env = dict(os.environ, CHOMPASS_MCP_PORT=str(free_port()))
        env.pop("CHOMPASS_MCP_TOKEN_FILE", None)
        if token_file is not None:
            env["CHOMPASS_MCP_TOKEN_FILE"] = token_file
        return subprocess.run([sys.executable, str(SERVER)], env=env, capture_output=True, text=True, timeout=30)

    def test_refuses_to_start_without_token(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "empty").write_text("\n")
        for tf in (None, str(tmp / "missing"), str(tmp / "empty")):
            r = self.start(tf)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("CHOMPASS_MCP_TOKEN_FILE", r.stderr)


if __name__ == "__main__":
    unittest.main()
