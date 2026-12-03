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
        indexed_ts = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
                      if r["batch"] == "20261203-1200"][0]["ts"]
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

        # Regression (BUG-001): a token-less pulse must still refresh the cached index row
        row = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
               if r["batch"] == "20261203-1200"][0]
        self.assertEqual(row["ts"], doc["ts"])
        self.assertGreater(row["ts"], indexed_ts)
        self.assertTrue(row["live"])
        self.assertFalse(row["done"])

        # Positive control: a token-bearing pulse still records usage in the same row
        self.run_board(
            "pulse", "--tokens-in", "1000", "--tokens-out", "100", "token sync",
            sid="ses_child_a",
        )
        doc = json.loads((self.state / "20261203-1200" / "status.json").read_text())
        row = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
               if r["batch"] == "20261203-1200"][0]
        self.assertEqual(row["ts"], doc["ts"])
        self.assertEqual(row["tokens"], {"in": 1000, "out": 100, "cache": 0, "reasoning": 0})
        self.assertEqual(doc["usage"]["ses_child_a"]["in"], 1000)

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
    def test_unknown_flags_rejected_per_command(self):
        # init: typo fails closed and creates nothing
        r = self.run_board(
            "init", "--batch", "badinit", "--repo", "app", "--lanes", "A=BUG-1",
            "--brnach", "main", expect=2,
        )
        self.assertIn("unknown init flag", r.stderr)
        self.assertIn("--brnach", r.stderr)
        self.assertFalse((self.state / "badinit" / "status.json").exists())

        # register: typo fails closed and creates nothing
        r = self.run_board(
            "register", "--id", "badreg", "--repo", "app", "--items", "BUG-1",
            "--brnach", "main", expect=2,
        )
        self.assertIn("unknown register flag", r.stderr)
        self.assertIn("--brnach", r.stderr)
        self.assertFalse((self.state / "badreg" / "status.json").exists())

        # agent start: typo fails closed and creates nothing
        r = self.run_board(
            "agent", "start", "--id", "badagent", "--repo", "app", "--task", "t",
            "--worktre", str(self.wt), expect=2,
        )
        self.assertIn("unknown agent start flag", r.stderr)
        self.assertIn("--worktre", r.stderr)
        self.assertFalse((self.state / "badagent" / "status.json").exists())

        # fixture for the mutating subcommands
        self.run_board(
            "agent", "start", "--id", "agent-typo", "--repo", "app",
            "--task", "typo guard", "--items", "BUG-1", expect=0,
        )
        self.run_board("agent", "update", "--note", "keep-note", "--evidence", "keep-ev")
        p = self.state / "agent-typo" / "status.json"

        def snapshot():
            doc = json.loads(p.read_text())
            lane = doc["lanes"][0]
            return (doc["done"], lane.get("note", ""), lane.get("evidence", ""), lane.get("state", ""))

        before = snapshot()
        for sub in ("update", "done", "fail"):
            r = self.run_board("agent", sub, "--evidnce", "deadbeef", expect=2)
            self.assertIn(f"unknown agent {sub} flag", r.stderr)
            self.assertIn("--evidnce", r.stderr)
            self.assertEqual(snapshot(), before)

    def test_documented_flags_accepted_per_command(self):
        self.run_board(
            "init", "--batch", "20261203-1300", "--repo", "app", "--base", "main@aaa111",
            "--lanes", "A=BUG-10; B=BUG-11", "--kind", "team", "--title", "Flag sweep",
            "--allow-overlap", expect=0,
        )
        doc = json.loads((self.state / "20261203-1300" / "status.json").read_text())
        self.assertEqual(doc["repo"], "app")
        self.assertEqual(doc["base"], "main@aaa111")
        self.assertEqual(doc["kind"], "team")
        self.assertEqual(doc["title"], "Flag sweep")
        self.assertEqual([l["items"] for l in doc["lanes"]], ["BUG-10", "BUG-11"])

        self.run_board(
            "init", "--batch", "20261203-1301", "--repos", "app=main@sha",
            "--lanes", "A=BUG-12", expect=0,
        )
        doc = json.loads((self.state / "20261203-1301" / "status.json").read_text())
        self.assertEqual(doc["repos"], {"app": "main@sha"})

        self.run_board(
            "register", "--kind", "ship", "--repo", "app", "--base", "main@bbb222",
            "--items", "BUG-20", "--title", "Ship it", "--state", "b", "--id", "ship-flags",
            "--note", "registered", "--brief", "prompts/BUG-101.md", "--branch", "team/x",
            "--worktree", str(self.wt), "--session", "ses_lane", "--allow-overlap",
            sid="ses_reg", expect=0,
        )
        doc = json.loads((self.state / "ship-flags" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(doc["kind"], "ship")
        self.assertEqual(doc["title"], "Ship it")
        self.assertEqual(doc["base"], "main@bbb222")
        self.assertEqual(lane["repo"], "app")
        self.assertEqual(lane["items"], "BUG-20")
        self.assertEqual(lane["state"], "b")
        self.assertEqual(lane["note"], "registered")
        self.assertEqual(lane["brief"], "prompts/BUG-101.md")
        self.assertEqual(lane["branch"], "team/x")
        self.assertEqual(lane["worktree"], str(self.wt))
        self.assertEqual(lane["session"], "ses_lane")

        self.run_board(
            "agent", "start", "--id", "agent-flags", "--repo", "app", "--base", "main@ccc333",
            "--task", "agent task", "--items", "BUG-21", "--worktree", str(self.wt),
            "--state", "r", "--allow-overlap", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-flags" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(doc["kind"], "agent")
        self.assertEqual(lane["state"], "r")
        self.assertEqual(lane["items"], "BUG-21")
        self.assertEqual(lane["note"], "agent task")
        self.assertEqual(lane["worktree"], str(self.wt))

        self.run_board(
            "agent", "update", "--batch", "agent-flags", "--state", "v",
            "--note", "updated note", "--evidence", "cafe123", "--items", "BUG-22",
            "--repo", "app2", "--base", "dev@ddd444", "--branch", "team/y",
            "--worktree", str(self.wt), "--title", "Agent title", "--allow-overlap",
            sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-flags" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(lane["state"], "v")
        self.assertEqual(lane["note"], "updated note")
        self.assertEqual(lane["evidence"], "cafe123")
        self.assertEqual(lane["items"], "BUG-22")
        self.assertEqual(lane["repo"], "app2")
        self.assertEqual(lane["branch"], "team/y")
        self.assertEqual(lane["worktree"], str(self.wt))
        self.assertEqual(doc["title"], "Agent title")
        self.assertEqual(doc["repos"]["app2"], "dev@ddd444")

        self.run_board(
            "agent", "start", "--id", "agent-done-flags", "--repo", "app",
            "--task", "done flags", "--items", "BUG-23", sid="ses_agent", expect=0,
        )
        self.run_board(
            "agent", "done", "--batch", "agent-done-flags", "--evidence", "deadbee",
            "--note", "closed", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-done-flags" / "status.json").read_text())
        self.assertTrue(doc["done"])
        self.assertEqual(doc["lanes"][0]["evidence"], "deadbee")
        self.assertEqual(doc["lanes"][0]["note"], "closed")

        self.run_board(
            "agent", "start", "--id", "agent-fail-flags", "--repo", "app",
            "--task", "fail flags", "--items", "BUG-24", sid="ses_agent", expect=0,
        )
        self.run_board(
            "agent", "fail", "--batch", "agent-fail-flags", "--evidence", "deadbef",
            "--note", "blocked", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-fail-flags" / "status.json").read_text())
        self.assertTrue(doc["done"])
        self.assertEqual(doc["lanes"][0]["state"], "x")

        self._write_project_profile()
        r = self.run_board("project", "--json", expect=0)
        self.assertEqual(json.loads(r.stdout)["project"], "agent-board")

    def test_flag_missing_value_rejected_but_booleans_accepted(self):
        r = self.run_board("init", "--batch", "X", "--repo", expect=2)
        self.assertIn("--repo needs a value", r.stderr)
        self.assertFalse((self.state / "X" / "status.json").exists())

        r = self.run_board("register", "--items", expect=2)
        self.assertIn("needs a value", r.stderr)

        r = self.run_board("agent", "update", "--note", expect=2)
        self.assertIn("needs a value", r.stderr)

        self.run_board(
            "init", "--batch", "bool-force", "--repo", "app",
            "--lanes", "A=BUG-30", "--force", expect=0,
        )
        self.run_board(
            "init", "--batch", "bool-overlap", "--repo", "app",
            "--lanes", "A=BUG-31", "--allow-overlap", expect=0,
        )

    def _inactive_current_fixture(self):
        self.run_board(
            "init", "--batch", "20261203-1400", "--repo", "app",
            "--lanes", "A=BUG-201", sid="ses_y", expect=0,
        )
        self.run_board(
            "init", "--batch", "20261203-0900", "--repo", "app",
            "--lanes", "A=BUG-200", sid="ses_x", expect=0,
        )
        self.run_board("--batch", "20261203-0900", "--done", sid="ses_x", expect=0)
        (self.state / "current").write_text("20261203-0900\n")

    def test_inactive_current_redirects_writes_to_unique_live_batch(self):
        self._inactive_current_fixture()
        # A fresh session binds to the live batch without rewriting `current`
        self.run_board("use", "20261203-1400", sid="ses_fresh", expect=0)
        self.assertEqual((self.state / "current").read_text().strip(), "20261203-0900")

        r = self.run_board("A=r")
        self.assertIn("inactive batch", r.stderr)
        self.assertIn("20261203-1400", r.stderr)
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        self.assertEqual(y["lanes"][0]["state"], "r")
        self.assertEqual(x["lanes"][0]["state"], "q")

        # Read path still honours `current`
        r = self.run_board("show")
        self.assertIn("20261203-0900", r.stdout)

        # Same current, but now the batch it names is merely stale (not done)
        p = self.state / "20261203-0900" / "status.json"
        doc = json.loads(p.read_text())
        doc["done"] = False
        doc["ts"] = int(time.time() * 1000) - 24 * 3600 * 1000
        p.write_text(json.dumps(doc))
        r = self.run_board("A=b")
        self.assertIn("inactive batch", r.stderr)
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        x = json.loads(p.read_text())
        self.assertEqual(y["lanes"][0]["state"], "b")
        self.assertEqual(x["lanes"][0]["state"], "q")

    def test_explicit_batch_overrides_inactive_current(self):
        self._inactive_current_fixture()
        r = self.run_board("--batch", "20261203-0900", "A=v")
        self.assertNotIn("inactive batch", r.stderr)
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        self.assertEqual(x["lanes"][0]["state"], "v")
        self.assertEqual(y["lanes"][0]["state"], "q")

    def test_session_binding_overrides_inactive_current(self):
        self._inactive_current_fixture()
        r = self.run_board("A=r", sid="ses_y")
        self.assertNotIn("inactive batch", r.stderr)
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        self.assertEqual(y["lanes"][0]["state"], "r")
        self.assertEqual(x["lanes"][0]["state"], "q")

        # A bound session may still update its own finished batch
        self.run_board("A=v", sid="ses_x", expect=0)
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        self.assertEqual(x["lanes"][0]["state"], "v")

    def test_inactive_current_with_no_live_batch_fails_closed(self):
        self.run_board(
            "init", "--batch", "20261203-0900", "--repo", "app",
            "--lanes", "A=BUG-200", sid="ses_x", expect=0,
        )
        self.run_board("--batch", "20261203-0900", "--done", sid="ses_x", expect=0)
        (self.state / "current").write_text("20261203-0900\n")
        p = self.state / "20261203-0900" / "status.json"

        r = self.run_board("A=r", expect=2)
        self.assertIn("inactive batch", r.stderr)
        self.assertIn("20261203-0900", r.stderr)
        self.assertIn("--batch", r.stderr)
        self.assertEqual(json.loads(p.read_text())["lanes"][0]["state"], "q")

        self.run_board("--batch", "20261203-0900", "A=r", expect=0)
        self.assertEqual(json.loads(p.read_text())["lanes"][0]["state"], "r")

        (self.state / "current").write_text("ghost\n")
        r = self.run_board("A=b", expect=2)
        self.assertIn("unknown batch 'ghost'", r.stderr)

    def _write_project_profile(self, **overrides):
        profile = {
            "schema_version": 1,
            "project": "agent-board",
            "issues": {
                "adapter": "obsidian-frontmatter",
                "root": str(self.ws / "vault"),
                "layout": "flat",
            },
            "briefs": {"dir": str(self.briefs)},
            "closeout": {"adapter": "register-sync"},
            "repos": {"demo": "main@abc123"},
        }
        profile.update(overrides)
        (self.state / "project.json").write_text(json.dumps(profile))
        return profile

    def test_project_profile_reader_and_defaults(self):
        self._write_project_profile()
        r = self.run_board("project", "--json", expect=0)
        data = json.loads(r.stdout)
        self.assertEqual(
            list(data),
            ["schema_version", "project", "profile", "issues", "briefs", "closeout", "repos"],
        )
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["project"], "agent-board")
        self.assertEqual(data["profile"], str(self.state / "project.json"))
        self.assertEqual(data["issues"], {
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
            "layout": "flat",
        })
        self.assertEqual(data["briefs"], {
            "dir": str(self.briefs),
            "archive_dir": str(self.briefs / "_archive"),
        })
        self.assertEqual(data["closeout"], {"adapter": "register-sync"})
        self.assertEqual(data["repos"], {"demo": "main@abc123"})

        r = self.run_board("project", expect=0)
        self.assertIn("agent-board", r.stdout)
        self.assertIn(str(self.briefs / "_archive"), r.stdout)
        self.assertIn("register-sync", r.stdout)
        self._write_project_profile(repos={})
        self.assertIn("(none)", self.run_board("project", expect=0).stdout)

    def test_project_requires_profile(self):
        r = self.run_board("project", expect=2)
        self.assertIn("no project profile", r.stderr)
        self.assertIn("project.json", r.stderr)

    def test_project_incomplete_profile_names_missing_keys(self):
        (self.state / "project.json").write_text(
            json.dumps({"schema_version": 1, "project": "agent-board"})
        )
        r = self.run_board("project", "--json", expect=2)
        for key in ("issues.adapter", "issues.root", "issues.layout", "briefs.dir", "closeout.adapter"):
            self.assertIn(key, r.stderr)

    def test_project_accepts_live_issue_layouts(self):
        for layout in ("flat", "nested"):
            self._write_project_profile(issues={
                "adapter": "obsidian-frontmatter",
                "root": str(self.ws / "vault"),
                "layout": layout,
            })
            r = self.run_board("project", "--json", expect=0)
            self.assertEqual(json.loads(r.stdout)["issues"]["layout"], layout)

        self._write_project_profile(issues={
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
            "layout": "bugs-ideas",
        })
        r = self.run_board("project", "--json", expect=2)
        self.assertIn("issues.layout", r.stderr)
        self.assertIn("flat", r.stderr)
        self.assertIn("nested", r.stderr)
        self.assertIn("bugs-ideas", r.stderr)

    def test_ensure_links_profile_precedence(self):
        second = self.ws / "profile-prompts"
        second.mkdir()
        self._write_project_profile(briefs={"dir": str(second)})
        self.run_board(
            "agent", "start", "--repo", "app", "--task", "link check",
            "--id", "agent-links", expect=0,
        )

        # Empty env is falsy, so the profile's briefs.dir wins and seeds briefs-root.
        self.run_board("serve", extra_env={"AGENT_BOARD_BRIEFS": ""}, expect=0)
        link = self.state / "briefs"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), second.resolve())
        self.assertEqual((self.state / "briefs-root").read_text().strip(), str(second))

        # A real env value still wins and never overwrites the legacy pointer.
        self.run_board("serve", expect=0)
        self.assertEqual(link.resolve(), self.briefs.resolve())
        self.assertEqual((self.state / "briefs-root").read_text().strip(), str(second))

    def test_unknown_project_flag_rejected(self):
        r = self.run_board("project", "--jsn", expect=2)
        self.assertIn("unknown project flag", r.stderr)
        self.assertIn("--jsn", r.stderr)


if __name__ == "__main__":
    unittest.main()
