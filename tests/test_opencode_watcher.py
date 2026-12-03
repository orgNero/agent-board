import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"
WATCHER_BIN = REPO_DIR / "adapters" / "opencode_watcher.py"


class OpenCodeWatcherTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name)
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        self.board = self.state / "board"
        self.board.symlink_to(BOARD_BIN)
        self.db_path = self.ws / "opencode.db"
        self._init_db()

    def tearDown(self):
        self._td.cleanup()

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                agent TEXT,
                time_busy INTEGER,
                time_idle INTEGER,
                idle_outcome TEXT,
                time_updated INTEGER
            );
            CREATE TABLE session_part (
                message_id TEXT,
                session_id TEXT,
                ordinal INTEGER,
                type TEXT,
                call_id TEXT,
                time_created INTEGER,
                time_updated INTEGER,
                data TEXT
            );
        """)
        conn.commit()
        conn.close()

    def _run_board(self, *args, sid=None):
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_BOARD_SESSION_ID", "OPENCODE_SESSION_ID",
                         "CLAUDE_SESSION_ID", "CODEX_SESSION_ID", "BOARD_BATCH",
                         "AGENT_BOARD_DIR", "BOARD_DIR")
        }
        if sid:
            env["OPENCODE_SESSION_ID"] = sid
        r = subprocess.run([sys.executable, str(self.board), *args],
                           capture_output=True, text=True, env=env, check=True)
        return r

    def _run_watcher_once(self):
        r = subprocess.run(
            [sys.executable, str(WATCHER_BIN), "run", "--once",
             "--board", str(self.board), "--db", str(self.db_path)],
            capture_output=True, text=True, check=True,
        )
        return r

    def test_watcher_translates_tools_and_outcomes_into_pulses(self):
        self._run_board(
            "init", "--batch", "20261203-1300", "--repo", "app",
            "--lanes", "A=JIRA-10; B=JIRA-11; C=JIRA-12", sid="ses_lead",
        )
        self._run_board("A=r", "--session", "A", "ses_a", sid="ses_lead")
        self._run_board("B=b", "--session", "B", "ses_b", sid="ses_lead")
        self._run_board("C=d:abc123", "--session", "C", "ses_c", sid="ses_lead")

        now = int(time.time() * 1000)
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO session_v2 VALUES (?, 'ses_lead', ?, ?, ?, ?, ?)",
            [
                ("ses_a", "implementer", now, now - 5000, None, now),
                ("ses_b", "brief-writer", now - 5000, now, "failed", now),
                ("ses_c", "implementer", now, now - 5000, None, now),
            ],
        )
        conn.executemany(
            "INSERT INTO session_part VALUES ('m1', ?, 0, ?, 'c1', ?, ?, ?)",
            [
                ("ses_a", "tool", now, now, json.dumps({
                    "tool": "shell",
                    "state": {"status": "running", "input": {"command": "SECRET=123 pytest -q tests/test_parser.py"}},
                })),
                ("ses_c", "tool", now, now, json.dumps({
                    "tool": "edit",
                    "state": {"status": "running", "input": {"filePath": "/tmp/should_not_pulse.py"}},
                })),
            ],
        )
        conn.commit()
        conn.close()

        self._run_watcher_once()

        doc = json.loads((self.state / "20261203-1300" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        # Lane A got secret-free classified milestone
        self.assertEqual(lanes["A"]["activity"], "running tests")
        self.assertNotIn("SECRET", lanes["A"]["activity"])
        self.assertEqual(lanes["A"]["state"], "r")
        # Lane B surfaced error outcome
        self.assertEqual(lanes["B"]["activity"], "session error")
        self.assertEqual(lanes["B"]["state"], "b")
        # Lane C is terminal (d) and was untouched
        self.assertNotIn("activity", lanes["C"])

        # Update lane A to an edit tool call and re-poll -> basename only, no full path
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO session_part VALUES ('m2', 'ses_a', 1, 'tool', 'c2', ?, ?, ?)",
            (now + 1000, now + 1000, json.dumps({
                "tool": "edit",
                "state": {"status": "running", "input": {"filePath": "/home/secret/repo/src/parser.py"}},
            })),
        )
        conn.commit()
        conn.close()

        self._run_watcher_once()
        doc = json.loads((self.state / "20261203-1300" / "status.json").read_text())
        lane_a = doc["lanes"][0]
        self.assertEqual(lane_a["activity"], "editing parser.py")
        pulses = [ev["text"] for ev in lane_a["history"] if ev.get("kind") == "pulse"]
        self.assertEqual(pulses, ["running tests", "editing parser.py"])


if __name__ == "__main__":
    unittest.main()
