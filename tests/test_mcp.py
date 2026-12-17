"""The MCP server: its stdio protocol, and whole tasks run through it against the fake CLI."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness_lite.mcp import Server  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_claude.py"


class McpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_backup = dict(os.environ)
        os.environ.update(HARNESS_CLAUDE_BIN=f"{sys.executable} {FAKE}", FAKE_STATE=str(self.base / "fake-state"),
                          HARNESS_LITE_HOME=str(self.base / "home"))
        self.server = Server()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def call(self, name, **args):
        reply = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": args}})
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def wait(self, task_id, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            status, _ = self.call("get_status", task_id=task_id)
            if status["status"] != "running":
                return status
            time.sleep(0.3)
        self.fail(f"task still running after {timeout} s")

    def test_stdio_protocol(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "get_status", "arguments": {"task_id": "nope"}}}]
        out = subprocess.run([sys.executable, "-m", "harness_lite", "mcp"], cwd=ROOT, capture_output=True,
                             text=True, timeout=30, input="".join(json.dumps(m) + "\n" for m in msgs))
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])  # no reply to the notification
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertEqual(names, {"submit_task", "get_status", "get_result", "answer", "cancel", "list_tasks"})
        self.assertTrue(replies[2]["result"]["isError"])

    def test_deliverable_task_end_to_end(self):
        sub, err = self.call("submit_task", brief="A launch email.", deliverables=["out/email.md"],
                             rubric=["**Clarity**: the ask is obvious"], research=False)
        self.assertFalse(err, sub)
        status = self.wait(sub["task_id"])
        self.assertEqual((status["status"], status["exit_code"]), ("finished", 0), status)
        res, err = self.call("get_result", task_id=sub["task_id"])
        self.assertFalse(err)
        self.assertIn("candidate email", res["deliverables"][0]["content"])
        listed, _ = self.call("list_tasks")
        self.assertEqual(listed["tasks"][0]["brief"], "A launch email.")

    def test_blocked_task_resumes_on_answer(self):
        os.environ["FAKE_RESEARCH"] = "ask_once"
        sub, _ = self.call("submit_task", brief="A launch email.", deliverables=["out/email.md"])
        status = self.wait(sub["task_id"])
        self.assertEqual(status["status"], "blocked")
        self.assertEqual(status["question"], "Formal or friendly tone?")
        _, err = self.call("get_result", task_id=sub["task_id"])
        self.assertFalse(err)  # a blocked task has a result to read
        _, err = self.call("answer", task_id=sub["task_id"], answer="friendly")
        self.assertFalse(err)
        self.assertEqual(self.wait(sub["task_id"])["exit_code"], 0)

    def test_code_task_returns_the_diff_without_harness_files(self):
        repo = self.base / "project"
        (repo / "tests_dir").mkdir(parents=True)
        (repo / "tests_dir" / "base.txt").write_text("ok\n")
        (repo / "check.py").write_text("import sys; sys.exit(0)\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "init"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        sub, err = self.call("submit_task", brief="Add T1.", kind="code", repo=str(repo),
                             check_cmd=f"{sys.executable} check.py")
        self.assertFalse(err, sub)
        self.assertEqual(self.wait(sub["task_id"])["exit_code"], 0)
        res, _ = self.call("get_result", task_id=sub["task_id"])
        self.assertIn("src/T1.txt", res["diff"])
        self.assertNotIn("harness/", res["diff"])
        self.assertEqual(res["branch"], f"harness/{sub['task_id']}")

    def test_bad_input_is_a_tool_error(self):
        self.assertTrue(self.call("submit_task", brief="x", kind="code")[1])  # no repo, no check
        self.assertTrue(self.call("get_status", task_id="../etc")[1])
        self.assertTrue(self.call("answer", task_id="nope", answer="a")[1])
        os.environ["HARNESS_CLAUDE_BIN"] = "no-such-claude-binary"
        out, err = self.call("submit_task", brief="x")
        self.assertTrue(err)
        self.assertIn("not found", out["error"])


if __name__ == "__main__":
    unittest.main()
