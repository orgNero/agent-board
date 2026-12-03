import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"


class AgentBoardTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name)
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        self.wt = self.ws / ".worktrees"
        self.wt.mkdir()
        self.briefs = self.ws / "prompts"
        self.briefs.mkdir()
        (self.briefs / "BUG-101.md").write_text("# BUG-101 brief\n")

        # Symlink board + UI assets just like a real workspace
        self.board = self.state / "board"
        self.board.symlink_to(BOARD_BIN)
        (self.state / "index.html").symlink_to(REPO_DIR / "index.html")
        (self.state / "brief.html").symlink_to(REPO_DIR / "brief.html")

    def tearDown(self):
        # Ensure any test server started in this temp state dir is stopped
        self.run_board("stop", expect=0)
        self._td.cleanup()

    def run_board(self, *args, sid=None, expect=0, extra_env=None, board_path=None):
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_BOARD_SESSION_ID", "OPENCODE_SESSION_ID",
                         "CLAUDE_SESSION_ID", "CODEX_SESSION_ID", "BOARD_BATCH",
                         "AGENT_BOARD_DIR", "BOARD_DIR", "AGENT_BOARD_BRIEFS",
                         "BOARD_BRIEFS", "AGENT_BOARD_WORKTREES", "BOARD_WORKTREES",
                         "AGENT_BOARD_ITEM_REGEX")
        }
        env["AGENT_BOARD_BRIEFS"] = str(self.briefs)
        if sid is not None:
            env["AGENT_BOARD_SESSION_ID"] = sid
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, str(board_path or self.board), *args]
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if expect is not None:
            self.assertEqual(
                r.returncode, expect,
                f"args={args} sid={sid} rc={r.returncode} (want {expect})\nout={r.stdout}\nerr={r.stderr}",
            )
        return r

    def test_team_history_and_states(self):
        self.run_board(
            "init", "--batch", "20261203-1000", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102,103",
            sid="ses_lead_1",
        )
        self.run_board(
            "A=b:th-101", "--brief", "A", "prompts/BUG-101.md",
            "--session", "A", "ses_brief_a", sid="ses_lead_1",
        )
        self.run_board("A=w:brief-ready", sid="ses_lead_1")
        self.run_board(
            "A=r:th-101", "--worktree", "A", str(self.wt),
            "--session", "A", "ses_impl_a", sid="ses_lead_1",
        )
        self.run_board("--decision", "use strict mode", "--lane", "A", sid="ses_lead_1")
        self.run_board("A=d:9f8e7d6", sid="ses_lead_1")
        self.run_board("A=e", sid="ses_lead_1")
        # Duplicate no-op should not append another history event
        self.run_board("A=e", sid="ses_lead_1")

        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        self.assertEqual(doc["kind"], "team")
        hist = doc["lanes"][0]["history"]
        self.assertEqual(len(hist), 7)
        self.assertEqual(hist[0]["kind"], "init")
        self.assertEqual((hist[1]["from"], hist[1]["state"]), ("q", "b"))
        self.assertEqual(hist[1]["changes"]["session"], "ses_brief_a")
        self.assertEqual((hist[2]["from"], hist[2]["state"]), ("b", "w"))
        self.assertEqual((hist[3]["from"], hist[3]["state"]), ("w", "r"))
        self.assertEqual(hist[3]["changes"]["session"], "ses_impl_a")
        self.assertEqual(hist[4]["kind"], "decision")
        self.assertEqual((hist[5]["from"], hist[5]["state"]), ("r", "d"))
        self.assertEqual((hist[6]["from"], hist[6]["state"]), ("d", "e"))

    def test_ship_and_loose_agent_lifecycle_and_overlap_guardrails(self):
        # 1. Start a /team batch owning BUG-101..103
        self.run_board(
            "init", "--batch", "20261203-1000", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102,103",
            sid="ses_team",
        )

        # 2. /ship trying to claim BUG-103 -> hard-blocked!
        r = self.run_board(
            "register", "--kind", "ship", "--repo", "demo-repo",
            "--base", "main@aaa111", "--items", "BUG-103",
            sid="ses_ship", expect=2,
        )
        self.assertIn("item overlap with active run", r.stderr)

        # 3. /ship claiming disjoint BUG-200 in same repo -> succeeds with repo warning
        r = self.run_board(
            "register", "--kind", "ship", "--repo", "demo-repo",
            "--base", "main@aaa111", "--items", "BUG-200", "--id", "ship-20261203-1005",
            sid="ses_ship", expect=0,
        )
        self.assertIn("also target repo(s)", r.stderr)
        self.run_board("A=r", "--session", "A", "ses_impl_ship", sid="ses_ship")
        self.run_board("A=d:deadbeef", sid="ses_ship")
        self.run_board("--add", "AUD", "diff review", "AUD=d", "--done", sid="ses_ship")

        # 4. Loose agent lifecycle
        r = self.run_board(
            "agent", "start", "--repo", "demo-repo", "--base", "main@aaa111",
            "--task", "debug flaky fixture", "--items", "BUG-300", "--id", "agent-20261203-1006",
            sid="ses_loose", expect=0,
        )
        self.assertIn("agent-20261203-1006", r.stdout)

        # Team cannot --add BUG-300 while loose agent owns it!
        r = self.run_board("--add", "C", "BUG-300", sid="ses_team", expect=2)
        self.assertIn("BUG-300@A", r.stderr)

        # Cross-session mutation block: loose agent cannot mutate team batch
        r = self.run_board("--batch", "20261203-1000", "A=x", sid="ses_loose", expect=2)
        self.assertIn("refusing to mutate", r.stderr)

        # Unbound shell fails closed when >1 active run exists
        r = self.run_board("A=r", sid=None, expect=2)
        self.assertIn("multiple active batches", r.stderr)

        # Loose agent updates and finishes, releasing BUG-300
        self.run_board("agent", "update", "--note", "found root cause", sid="ses_loose")
        self.run_board("agent", "done", "--evidence", "cafebabe", "--note", "fixed", sid="ses_loose")

        # Check batches.json reflects all 3 kinds cleanly
        idx = json.loads((self.state / "batches.json").read_text())
        by_id = {b["batch"]: b for b in idx["batches"]}
        self.assertEqual(by_id["20261203-1000"]["kind"], "team")
        self.assertEqual(by_id["ship-20261203-1005"]["kind"], "ship")
        self.assertTrue(by_id["ship-20261203-1005"]["done"])
        self.assertEqual(by_id["agent-20261203-1006"]["kind"], "agent")
        self.assertTrue(by_id["agent-20261203-1006"]["done"])
        self.assertEqual(by_id["agent-20261203-1006"]["evidence"], "cafebabe")

        # Now BUG-300 is released and board check passes
        r = self.run_board("check", "--items", "BUG-300", expect=0)
        self.assertIn("CHECK: OK", r.stdout)

    def test_http_serving_with_symlinked_assets_and_dotfile_blocking(self):
        # Start isolated server on this temp state dir
        self.run_board(
            "agent", "start", "--repo", "demo-repo", "--task", "smoke test",
            "--id", "agent-smoke", sid="ses_smoke",
        )
        r = self.run_board("monitor", sid="ses_smoke")
        url = r.stdout.strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"))

        # Root serves index.html (200)
        with urllib.request.urlopen(url) as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Workspace monitor", body)

        # batches.json is served (200)
        with urllib.request.urlopen(url + "batches.json") as resp:
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["batches"][0]["batch"], "agent-smoke")

        # brief.html is served (200)
        with urllib.request.urlopen(url + "brief.html") as resp:
            self.assertEqual(resp.status, 200)

        # sessions.json, board, and dotfiles return 403
        for blocked in ("sessions.json", "board", ".lock", ".git/HEAD"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + blocked)
            try:
                self.assertEqual(ctx.exception.code, 403, f"{blocked} should return 403")
            finally:
                ctx.exception.close()

    def test_stale_open_batch_warns_instead_of_blocking(self):
        stale_p = self.state / "20261201-1210" / "status.json"
        stale_p.parent.mkdir()
        stale_p.write_text(json.dumps({
            "batch": "20261201-1210", "repo": "demo-repo", "base": "main@000",
            "done": False, "ts": int(time.time() * 1000) - 24 * 3600 * 1000,
            "updated": "12:10", "lanes": [{"id": "A", "items": "TD-007", "state": "b"}],
        }))
        r = self.run_board(
            "register", "--kind", "ship", "--repo", "demo-repo",
            "--items", "TD-007", "--id", "ship-stale-ok", sid="ses_s", expect=0,
        )
        self.assertIn("stale open run", r.stderr)

    def test_harness_agnostic_sessions_and_generic_item_ids(self):
        # Claude Code session claims generic Jira & GitHub IDs; lowercase prose like phase-1 ignored
        self.run_board(
            "init", "--batch", "20261203-1100", "--repo", "app",
            "--lanes", "A=JIRA-42,43 phase-1; B=GH-99",
            extra_env={"CLAUDE_SESSION_ID": "claude_abc"},
        )
        # Codex session blocked on JIRA-43, allowed on phase-1 (not an issue ID)
        r = self.run_board(
            "agent", "start", "--repo", "app", "--task", "phase-1 refactor",
            "--items", "JIRA-43", "--id", "agent-codex",
            extra_env={"CODEX_SESSION_ID": "codex_xyz"}, expect=2,
        )
        self.assertIn("JIRA-43@A", r.stderr)
        self.run_board(
            "agent", "start", "--repo", "app", "--task", "phase-1 refactor",
            "--id", "agent-codex",
            extra_env={"CODEX_SESSION_ID": "codex_xyz"}, expect=0,
        )
        # Codex session cannot mutate Claude session's batch
        r = self.run_board(
            "--batch", "20261203-1100", "A=x",
            extra_env={"CODEX_SESSION_ID": "codex_xyz"}, expect=2,
        )
        self.assertIn("refusing to mutate", r.stderr)

    def test_pulse_session_locked_and_bounded(self):
        self.run_board(
            "init", "--batch", "20261203-1200", "--repo", "app",
            "--lanes", "A=JIRA-1; B=JIRA-2", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_child_a", sid="ses_lead")
        self.run_board("B=r", "--session", "B", "ses_child_b", sid="ses_lead")

        # Child A auto-discovers its batch + lane by session ID and posts progress
        r = self.run_board("pulse", "reading brief", sid="ses_child_a")
        self.assertIn("pulse 20261203-1200/A: reading brief", r.stdout)

        # Child B cannot pulse lane A (hijack blocked!)
        r = self.run_board("pulse", "--batch", "20261203-1200", "--lane", "A", "fake", sid="ses_child_b", expect=2)
        self.assertIn("does not own lane", r.stderr)

        # Child B cannot spoof --session to impersonate child A when its own env session is set
        r = self.run_board(
            "pulse", "--batch", "20261203-1200", "--lane", "A",
            "--session", "ses_child_a", "spoof", sid="ses_child_b", expect=2,
        )
        self.assertIn("does not match caller session", r.stderr)

        # External hook (no session env) can pulse with matching --session
        self.run_board(
            "pulse", "--batch", "20261203-1200", "--lane", "A",
            "--session", "ses_child_a", "running pytest", sid=None, expect=0,
        )
        # Consecutive identical pulse deduplicates
        self.run_board("pulse", "running pytest", sid="ses_child_a")

        doc = json.loads((self.state / "20261203-1200" / "status.json").read_text())
        lane_a = doc["lanes"][0]
        self.assertEqual(lane_a["state"], "r")
        self.assertEqual(lane_a["activity"], "running pytest")
        self.assertGreater(lane_a["heartbeat_at"], 0)
        pulses = [ev for ev in lane_a["history"] if ev.get("kind") == "pulse"]
        self.assertEqual([p["text"] for p in pulses], ["reading brief", "running pytest"])

        # Parent transitions A -> d: clears activity/heartbeat and blocks further pulses
        self.run_board("A=d:abc1234", sid="ses_lead")
        doc = json.loads((self.state / "20261203-1200" / "status.json").read_text())
        self.assertNotIn("activity", doc["lanes"][0])
        self.assertNotIn("heartbeat_at", doc["lanes"][0])
        r = self.run_board("pulse", "--batch", "20261203-1200", "--lane", "A", "late", sid="ses_child_a", expect=2)
        self.assertIn("terminal state", r.stderr)

    def test_usage_multi_session_rollup_and_ownership_guard(self):
        self.run_board(
            "init", "--batch", "20261203-1215", "--repo", "app",
            "--lanes", "A=JIRA-50", sid="ses_lead",
        )
        # Lane A runs brief-writer (ses_bw) then implementer (ses_impl)
        self.run_board("A=b", "--session", "A", "ses_bw", sid="ses_lead")
        self.run_board(
            "pulse", "--tokens-in", "10000", "--tokens-out", "1200",
            "--tokens-cache", "50000", "drafting brief", sid="ses_bw",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_impl",
            "--in", "25000", "--out", "4000", "--reasoning", "3000", sid=None,
        )
        # Lead session usage attributed to LEAD
        self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_lead",
            "--in", "5000", "--out", "800", sid=None,
        )
        # Foreign session cannot inject usage
        r = self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_foreign",
            "--in", "999", "--out", "999", sid=None, expect=2,
        )
        self.assertIn("does not belong to batch", r.stderr)

        # Past session (ses_bw) can still receive a final usage update after lane moved on
        self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_bw",
            "--in", "12000", "--out", "1500", "--cache", "60000", sid=None,
        )

        doc = json.loads((self.state / "20261203-1215" / "status.json").read_text())
        self.assertEqual(doc["usage"]["ses_bw"]["lane"], "A")
        self.assertEqual(doc["usage"]["ses_impl"]["lane"], "A")
        self.assertEqual(doc["usage"]["ses_lead"]["lane"], "LEAD")

        # batches.json rolls up exact sum across ses_bw + ses_impl + ses_lead (no double-count)
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261203-1215"][0]
        self.assertEqual(b["tokens"], {"in": 42000, "out": 6300, "cache": 60000, "reasoning": 3000})


if __name__ == "__main__":
    unittest.main()
