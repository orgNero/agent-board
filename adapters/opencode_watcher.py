#!/usr/bin/env python3
"""Read-only OpenCode SQLite watcher that feeds `board pulse` automatically.

Zero agent tokens, zero OpenCode plugin coupling, zero prompt changes.
Polls active (non-terminal) lanes in a workspace's .team-status/ directory,
inspects matching child sessions in ~/.local/share/opencode/opencode.db
(strictly read-only), and emits concise, secret-free activity milestones via
the session-locked `board pulse` CLI.

Usage:
  opencode_watcher.py start  [--board PATH] [--db PATH] [--interval SEC]
  opencode_watcher.py stop   [--board PATH]
  opencode_watcher.py status [--board PATH]
  opencode_watcher.py run    [--once] [--board PATH] [--db PATH] [--interval SEC]
"""
import json
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = pathlib.Path.home() / ".local/share/opencode/opencode.db"
TERMINAL_STATES = frozenset({"d", "e", "x"})
STALE_MS = 12 * 3600 * 1000
HEARTBEAT_REFRESH_SEC = 30.0
BLOCKED_DIRS = frozenset({"briefs", "worktrees", "__pycache__"})

SHELL_PATTERNS = (
    (re.compile(r"\b(pytest|unittest|vitest|jest|cargo\s+test|go\s+test)\b"), "running tests"),
    (re.compile(r"\b(ruff|ratchet|lint-imports|gitleaks|mypy|flake8|eslint|pre-commit)\b"), "running lint gate"),
    (re.compile(r"\bgit\b[^\n]*\bcommit\b"), "committing changes"),
    (re.compile(r"\bgit\b[^\n]*\bmerge\b"), "merging branch"),
    (re.compile(r"\bgit\b[^\n]*\b(diff|log|status|show|rev-parse)\b"), "inspecting git"),
    (re.compile(r"\bregister_locate\b"), "locating issue notes"),
)


def die(msg):
    print(f"opencode-watcher: {msg}", file=sys.stderr)
    sys.exit(2)


def resolve_board_and_state(board_arg=None):
    if board_arg:
        board_bin = pathlib.Path(board_arg).expanduser()
    elif os.environ.get("AGENT_BOARD_DIR") or os.environ.get("BOARD_DIR"):
        state = pathlib.Path(os.environ.get("AGENT_BOARD_DIR") or os.environ["BOARD_DIR"]).expanduser().resolve()
        cand = state / "board"
        board_bin = cand if cand.exists() else (pathlib.Path(__file__).resolve().parent.parent / "board")
        return board_bin, state
    else:
        cwd = pathlib.Path.cwd()
        found = None
        for base in (cwd, *cwd.parents):
            cand = base / ".team-status" / "board"
            if cand.exists():
                found = cand
                break
        if found is None:
            die("could not locate .team-status/board; pass --board /path/to/.team-status/board")
        board_bin = found
    state = pathlib.Path(os.path.abspath(str(board_bin))).parent
    if not board_bin.exists():
        die(f"board binary not found at {board_bin}")
    return board_bin, state


def _pid_file(state_dir):
    return state_dir / ".opencode-watcher.pid"


def _is_watcher_pid(pid):
    proc_cmd = pathlib.Path(f"/proc/{pid}/cmdline")
    if proc_cmd.exists():
        try:
            cmdline = proc_cmd.read_bytes().decode("utf-8", "ignore")
        except OSError:
            return False
    else:
        try:
            r = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                               capture_output=True, text=True, timeout=2)
            if r.returncode != 0:
                return False
            cmdline = r.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    return "opencode_watcher" in cmdline and "run" in cmdline


def _basename(path_val):
    if not path_val or not isinstance(path_val, str):
        return ""
    name = pathlib.PurePosixPath(path_val.replace("\\", "/")).name
    return name[:48] if name else ""


def classify_tool(tool_name, tool_input, tool_status=""):
    tool = (tool_name or "").lower()
    inp = tool_input if isinstance(tool_input, dict) else {}

    if tool in ("edit", "write", "patch", "apply_patch"):
        target = _basename(inp.get("filePath") or inp.get("path") or inp.get("file"))
        label = f"editing {target}" if target else "editing files"
    elif tool in ("read", "view"):
        target = _basename(inp.get("filePath") or inp.get("path") or inp.get("file"))
        label = f"reading {target}" if target else "reading files"
    elif tool in ("grep", "glob", "search", "find"):
        label = "searching codebase"
    elif tool == "skill":
        label = "loading skill"
    elif tool in ("subagent", "task"):
        label = "delegating subagent"
    elif tool == "question":
        label = "waiting on question"
    elif tool == "execute":
        label = "running script"
    elif tool in ("shell", "bash"):
        cmd = str(inp.get("command") or "")
        label = "running shell"
        for pat, desc in SHELL_PATTERNS:
            if pat.search(cmd):
                label = desc
                break
    elif tool:
        label = f"running {tool}"
    else:
        label = "working"

    if tool_status == "error":
        label += " (error)"
    return label


def classify_session(sess_row, part_row):
    """Return (activity_label, is_running_tool, time_updated)."""
    time_busy = sess_row["time_busy"] or 0
    time_idle = sess_row["time_idle"] or 0
    time_upd = sess_row["time_updated"] or 0
    outcome = (sess_row["idle_outcome"] or "").lower()

    if time_idle and time_idle >= time_busy:
        if outcome in ("failed", "error"):
            return "session error", False, time_upd
        if outcome in ("aborted", "cancelled", "canceled"):
            return "session aborted", False, time_upd
        if outcome == "succeeded":
            return "finished turn (awaiting lead)", False, time_upd
        return "idle", False, time_upd

    if part_row is None:
        return "starting", False, time_upd

    ptype = part_row["type"] or ""
    part_upd = part_row["time_updated"] or time_upd
    try:
        pdata = json.loads(part_row["data"]) if part_row["data"] else {}
    except ValueError:
        pdata = {}

    if ptype == "tool":
        tname = pdata.get("tool") or pdata.get("name") or ""
        tstate = pdata.get("state") if isinstance(pdata.get("state"), dict) else {}
        tstatus = (tstate.get("status") or "").lower()
        tinp = tstate.get("input", pdata.get("input"))
        label = classify_tool(tname, tinp, tstatus)
        return label, tstatus in ("running", "pending"), max(time_upd, part_upd)
    if ptype == "reasoning":
        return "thinking", False, max(time_upd, part_upd)
    if ptype == "text":
        return "writing response", False, max(time_upd, part_upd)
    return "working", False, max(time_upd, part_upd)


def active_lane_targets(state_dir):
    """Return list of (batch_id, lane_id, session_id) for open, non-terminal lanes."""
    now_ms = int(time.time() * 1000)
    targets = []
    try:
        entries = list(state_dir.iterdir())
    except OSError:
        return targets
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in BLOCKED_DIRS:
            continue
        sp = entry / "status.json"
        if not sp.is_file():
            continue
        try:
            doc = json.loads(sp.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("done"):
            continue
        if (now_ms - (doc.get("ts") or 0)) >= STALE_MS:
            continue
        bid = doc.get("batch") or entry.name
        for lane in doc.get("lanes") or []:
            if lane.get("state") in TERMINAL_STATES:
                continue
            sid = (lane.get("session") or "").strip()
            if sid:
                targets.append((bid, lane["id"], sid))
    return targets


def query_sessions(db_path, session_ids):
    """Read-only SQLite lookup of session_v2 + latest session_part per session_id."""
    if not session_ids or not db_path.is_file():
        return {}
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        out = {}
        for sid in session_ids:
            sess = cur.execute(
                "SELECT id, time_busy, time_idle, idle_outcome, time_updated "
                "FROM session_v2 WHERE id = ?",
                (sid,),
            ).fetchone()
            if not sess:
                continue
            part = cur.execute(
                "SELECT type, time_updated, data FROM session_part "
                "WHERE session_id = ? ORDER BY time_updated DESC, ordinal DESC LIMIT 1",
                (sid,),
            ).fetchone()
            out[sid] = (sess, part)
        return out
    finally:
        conn.close()


def send_pulse(board_bin, state_dir, batch, lane, sid, activity):
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("AGENT_BOARD_SESSION_ID", "OPENCODE_SESSION_ID",
                     "CLAUDE_SESSION_ID", "CODEX_SESSION_ID", "BOARD_BATCH")
    }
    env["AGENT_BOARD_DIR"] = str(state_dir)
    subprocess.run(
        [sys.executable, str(board_bin), "pulse",
         "--batch", batch, "--lane", lane, "--session", sid, activity],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )


def poll_once(board_bin, state_dir, db_path, cache):
    targets = active_lane_targets(state_dir)
    active_keys = set()
    if not targets:
        cache.clear()
        return 0

    unique_sids = sorted({sid for _, _, sid in targets})
    try:
        snap = query_sessions(db_path, unique_sids)
    except sqlite3.Error:
        return 0

    now_mono = time.monotonic()
    sent = 0
    for bid, lid, sid in targets:
        key = (bid, lid, sid)
        active_keys.add(key)
        row_pair = snap.get(sid)
        if not row_pair:
            continue
        activity, is_running, db_upd = classify_session(*row_pair)
        prev = cache.get(key)
        should_send = False
        if prev is None:
            should_send = True
        else:
            prev_act, prev_upd, prev_mono = prev
            if activity != prev_act:
                should_send = True
            elif (now_mono - prev_mono) >= HEARTBEAT_REFRESH_SEC and (db_upd > prev_upd or is_running):
                should_send = True
        if should_send:
            send_pulse(board_bin, state_dir, bid, lid, sid, activity)
            cache[key] = (activity, db_upd, now_mono)
            sent += 1

    for stale_key in list(cache.keys()):
        if stale_key not in active_keys:
            del cache[stale_key]
    return sent


def parse_common(args):
    opts = {"board": None, "db": str(DEFAULT_DB), "interval": 2.0, "once": False}
    i = 0
    while i < len(args):
        if args[i] == "--once":
            opts["once"] = True
            i += 1
        elif args[i] == "--board" and i + 1 < len(args):
            opts["board"] = args[i + 1]
            i += 2
        elif args[i] == "--db" and i + 1 < len(args):
            opts["db"] = args[i + 1]
            i += 2
        elif args[i] == "--interval" and i + 1 < len(args):
            opts["interval"] = max(0.5, float(args[i + 1]))
            i += 2
        else:
            die(f"unknown argument {args[i]!r}")
    return opts


def cmd_run(args):
    opts = parse_common(args)
    board_bin, state_dir = resolve_board_and_state(opts["board"])
    db_path = pathlib.Path(opts["db"]).expanduser()
    cache = {}
    if opts["once"]:
        n = poll_once(board_bin, state_dir, db_path, cache)
        print(f"pulsed {n} lane(s)")
        return

    pid_file = _pid_file(state_dir)
    pid_file.write_text(f"{os.getpid()}\n")

    def _stop(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        while True:
            poll_once(board_bin, state_dir, db_path, cache)
            time.sleep(opts["interval"])
    finally:
        try:
            if pid_file.exists() and pid_file.read_text().strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


def cmd_start(args):
    opts = parse_common(args)
    board_bin, state_dir = resolve_board_and_state(opts["board"])
    pid_file = _pid_file(state_dir)
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_watcher_pid(pid):
                print(f"opencode-watcher already running (pid {pid})")
                return
        except ValueError:
            pass
    proc = subprocess.Popen(
        [sys.executable, str(pathlib.Path(__file__).resolve()), "run",
         "--board", str(board_bin), "--db", opts["db"], "--interval", str(opts["interval"])],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    for _ in range(20):
        if pid_file.exists() and pid_file.read_text().strip() == str(proc.pid):
            break
        time.sleep(0.05)
    print(f"started opencode-watcher (pid {proc.pid})")


def cmd_stop(args):
    opts = parse_common(args)
    _, state_dir = resolve_board_and_state(opts["board"])
    pid_file = _pid_file(state_dir)
    stopped = False
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_watcher_pid(pid):
                os.kill(pid, signal.SIGTERM)
                for _ in range(30):
                    if not _is_watcher_pid(pid):
                        break
                    time.sleep(0.05)
                stopped = True
        except (ValueError, OSError):
            pass
        try:
            pid_file.unlink()
        except OSError:
            pass
    print("stopped opencode-watcher" if stopped else "no opencode-watcher running")


def cmd_status(args):
    opts = parse_common(args)
    _, state_dir = resolve_board_and_state(opts["board"])
    pid_file = _pid_file(state_dir)
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_watcher_pid(pid):
                print(f"running (pid {pid})")
                return
        except ValueError:
            pass
    print("stopped")


def main(argv):
    if not argv:
        die(__doc__)
    sub = argv[0]
    if sub == "start":
        return cmd_start(argv[1:])
    if sub == "stop":
        return cmd_stop(argv[1:])
    if sub == "status":
        return cmd_status(argv[1:])
    if sub == "run":
        return cmd_run(argv[1:])
    die(f"unknown subcommand {sub!r}; use start | stop | status | run")


if __name__ == "__main__":
    main(sys.argv[1:])
