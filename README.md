# agent-board

Lightweight, zero-dependency workspace monitor and status board for AI agent runs: multi-lane `/team` batches, single-item `/ship` runs, and loose/standalone agents — all tracked in one local browser dashboard with cross-agent isolation guardrails.

**Requirements:** Python 3.9+ on Linux, WSL, or macOS (stdlib only; uses POSIX `fcntl.flock`).

## Demo Picture
![alt text](assets/image.png)

## Features

- **Workspace Monitor (`http://127.0.0.1:<port>/`):** live overview of all active, stale (`>12h`), and completed runs across `/team`, `/ship`, and loose `agent` sessions, with kind filter pills, per-stage KPIs, shared-repo warnings, and item-conflict alerts.
- **Single-Run Board (`http://127.0.0.1:<port>/?batch=<id>`):** dedicated view for one batch/run with clickable brief and worktree links, copyable session IDs, decisions, and standing notes.
- **Per-Lane Event History:** clicking any lane row (in either view) expands an inline chronological timeline showing state transitions, step durations, past session IDs (preserving both `brief-writer` and `implementer` sessions), notes, and lane-scoped decisions.
- **Cross-Agent Isolation Guardrails:** prevents concurrent leads, `/ship` runs, loose agents, and subagents from hijacking each other's boards, items, or base checkouts.
- **Hardened Read-Only HTTP Server:** binds only to `127.0.0.1`, blocks dotfiles (`.git`, `.env`, etc.), secret filename patterns, `sessions.json`, and out-of-tree symlinks (`403 Forbidden`).

---

## Architecture

Keep the **code repo** (`agent-board/`) separate from your workspace's **runtime state directory** (`.team-status/`):

```text
~/repos/agent-board/              # git repo (this project)
├── board                         # CLI + hardened HTTP server (stdlib Python 3)
├── index.html                    # Workspace Monitor + Single-Run Board UI
├── brief.html                    # Read-only brief viewer
├── README.md
└── tests/test_board.py

<workspace>/.team-status/         # runtime state only (not a git repo)
├── board -> ~/repos/agent-board/board
├── index.html -> ~/repos/agent-board/index.html
├── brief.html -> ~/repos/agent-board/brief.html
├── project.json                  # machine contract: issues/briefs/closeout roots
├── briefs -> <path/to/prompts>   # auto-created by `board serve`/`monitor`
├── worktrees -> <workspace>/.worktrees
├── batches.json                  # workspace-wide live index (atomic)
├── sessions.json                 # session ID -> batch ownership map
├── current                       # fallback for single-batch shells
├── .lock                         # flock serializing concurrent writers
└── <batch-id>/status.json        # per-run state + lane event history
```

### State Directory Resolution

`board` determines its runtime state directory (`ROOT`) in this order:
1. `AGENT_BOARD_DIR` (or `BOARD_DIR`) environment variable, if set.
2. Parent directory of the invoked symlink (e.g. `<workspace>/.team-status/board` → `<workspace>/.team-status`).
3. When invoked directly from inside the `agent-board` git repo, walks up from `cwd` looking for `.team-status/`.

Static UI assets (`index.html`, `brief.html`) are served from the `agent-board` code directory automatically even if only `board` is symlinked.

### Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `AGENT_BOARD_DIR` / `BOARD_DIR` | Runtime state directory | Symlink parent / `<workspace>/.team-status` |
| `AGENT_BOARD_BRIEFS` / `BOARD_BRIEFS` | Briefs directory linked as `briefs/` | `project.json` `briefs.dir`, then `<ROOT>/briefs-root` file, if present |
| `AGENT_BOARD_WORKTREES` / `BOARD_WORKTREES` | Worktrees root linked as `worktrees/` | `<ROOT>/../.worktrees` |
| `AGENT_BOARD_SESSION_ID` | Harness-agnostic session ownership key (also auto-reads `OPENCODE_SESSION_ID`, `CLAUDE_SESSION_ID`, `CODEX_SESSION_ID`) | *(unbound shell)* |
| `AGENT_BOARD_ITEM_REGEX` | Custom regex for extracting claimed item IDs | `\b([A-Z]{2,}(?:-[A-Z0-9]+)*)-(\d+)((?:\s*,\s*\d+)*)\b` |
| `BOARD_BATCH` | Explicit batch override (same as `--batch`) | *(unset)* |

---

## Wiring Into a Workspace

### 1. Link `agent-board` into your workspace

```bash
mkdir -p <workspace>/.team-status
ln -sfn /path/to/agent-board/board      <workspace>/.team-status/board
ln -sfn /path/to/agent-board/index.html <workspace>/.team-status/index.html
ln -sfn /path/to/agent-board/brief.html <workspace>/.team-status/brief.html

# Optional: point briefs viewer at your prompts/briefs folder
echo "/path/to/prompts" > <workspace>/.team-status/briefs-root

# Start (or reuse) the server and print the Workspace Monitor URL
<workspace>/.team-status/board monitor
```

### Project profile (`project.json`)

`<workspace>/.team-status/project.json` is the machine contract for one workspace. When present, `board project` reports the validated profile and `serve`/`monitor` resolve only `briefs.dir` from it for the served `briefs/` link; the rest is consumed by the `/ship` and `/team` prompt stack instead of hardcoded per-project paths:

```json
{
  "schema_version": 1,
  "project": "<name>",
  "issues": {"adapter": "obsidian-frontmatter", "root": "<vault>/<project>", "layout": "flat"},
  "briefs": {"dir": "<vault>/<project>/prompts", "archive_dir": "<vault>/<project>/prompts/_archive"},
  "closeout": {"adapter": "register-sync"},
  "repos": {"<repo>": "main@<sha>"}
}
```

- `board project` prints the resolved profile as aligned human lines; `board project --json` prints it as JSON. A missing or invalid profile exits `2` and lists every missing required key. `archive_dir` defaults to `<briefs.dir>/_archive` and `repos` defaults to `{}`.
- `issues.layout` has exactly two values: `nested` = `<root>/<repo>/{bugs,ideas}` and `flat` = `<root>/{bugs,ideas}`. Any other value (including the retired `bugs-ideas`) is rejected, and the error names `flat, nested`.
- Briefs link precedence: `AGENT_BOARD_BRIEFS`/`BOARD_BRIEFS` > `project.json` `briefs.dir` > the legacy `<ROOT>/briefs-root` file. When the profile supplies the directory and no `briefs-root` exists, `serve`/`monitor` write it for compatibility; an existing `briefs-root` is never overwritten.
- **SCOPE MISMATCH — stop and ask** if the target repo is neither the workspace root nor listed in `repos`, or if any write path falls outside the resolved profile's briefs/issues roots; never fall back to another project's vault. A named legacy fallback applies only when no profile exists and the working directory is inside that legacy workspace.

### 2. Wire multi-lane team orchestrators (e.g. `/team`)

Works with any agent harness (OpenCode, Claude Code, Codex, Antigravity, or custom orchestrators). In your coordinator/lead prompt:

- **Phase 0 (pre-flight):** run `.team-status/board check` before proposing lanes. Exclude items already claimed by an active run, and call out any shared-repo overlap.
- **Init before serve:**
  ```bash
  .team-status/board init --batch <YYYYMMDD-HHMM> --repo <repo> --base "<branch>@<sha>" --lanes "A=BUG-101; B=BUG-102"
  .team-status/board serve
  ```
  - Never pass `--restart` to `board serve` during normal runs (it bounces the shared server for other live runs).
  - If two leads start in the same minute, append a suffix (e.g. `-b`) instead of `--force`.
- **Lane transitions (one lane at a time, lead-driven):**
  - Launch brief-writer: `.team-status/board A=b --brief A prompts/BUG-101.md --session A <sid>`
  - Brief ready, implementer slot free: transition directly `A=r --worktree A <abs-path> --session A <impl-sid>`
  - Brief ready, implementer cap full: `A=w` (`brief-ready`; never use `d` for a finished brief)
  - Committed: `A=d:<short-sha>` (or `A=x --note A "<blocker>"`)
  - Merged into review: `A=e`
  - Decisions & standing notes: `--decision "<text>" --lane A`, `--standing "<text>"`
- **Lane sequencing is lead-managed:** `init --lanes` creates every lane at `q`, and every later transition (`A=b`, `A=w`, `A=r`) is an explicit CLI call by the orchestrator. The board never advances a lane because another lane reached `d`; a lane left at `q` stays at `q` until the lead promotes it. When lanes have a logical order, the lead starts the next one itself once the earlier lane is committed.
- **Subagents (`register-sync`):** always pass `--batch <batch>` explicitly (`.team-status/board --batch <batch> show --md`, `.team-status/board --batch <batch> --brief A prompts/_archive/...`) — never call `board use` or rely on `.team-status/current`.
- **Closing merge:** verify `git rev-parse --short HEAD` still equals `<pinned-sha>` before merging `team/<batch>/review` into `<base-branch>`, then run `.team-status/board --done`.

### 3. Wire single-item workflows (e.g. `/ship`)

In your single-item shipper/worker prompt:

```bash
# 1. Pre-flight check for active item/repo claims
.team-status/board check --items "<ID>" --repo "<repo>"

# 2. Register the /ship run (auto-generates ship-YYYYMMDD-HHMM, binds session)
.team-status/board register --kind ship --repo "<repo>" --base "<branch>@<sha>" --items "<ID>"
.team-status/board serve

# 3. Update milestones
.team-status/board A=w --brief A prompts/<ID>.md
.team-status/board A=r --session A <impl-session-id>
.team-status/board A=d:<short-sha>
.team-status/board --add AUD "diff review" AUD=r --session AUD <rev-session-id>
.team-status/board AUD=d
.team-status/board --brief A prompts/_archive/<ID>.md --done
```

### 4. Wire Loose / Standalone Agents

For ad-hoc sessions (default `build` agent, debugging sessions, standalone scripts) that edit code outside `/team` and `/ship`, add a short rule in your global `AGENTS.md`:

```bash
# 1. Check active teams/ships/agents in the target repo
.team-status/board check --repo "<repo>" [--items "<ID>"]

# 2. Register on the monitor
.team-status/board agent start --repo "<repo>" --base "<branch>@<sha>" --task "<short summary>" [--items "<ID>"]

# 3. Optional progress updates
.team-status/board agent update --note "reproducing edge case in parser"

# 4. Close out (releases item/repo claims immediately)
.team-status/board agent done --evidence "<short-sha>" --note "fixed & tests green"
# or:
.team-status/board agent fail --note "<blocker>"
```

### 5. Optional Child Heartbeats (`board pulse`)

Canonical lane states (`q/b/w/r/v/d/x/e`) stay strictly parent-owned so subagents can never mark themselves done prematurely or hijack another lane. For mid-run visibility, a subagent — or a zero-token harness hook (e.g. Claude Code `PostToolUse` or an OpenCode plugin) — can emit a session-locked heartbeat:

```bash
# Auto-discovers batch + lane by caller session ID env var
.team-status/board pulse "running pytest on parser"

# Or from an external harness hook/watcher (no session env var set)
.team-status/board pulse --batch <id> --lane A --session <child-sid> "editing parser.py"
```

- **Session-locked:** only succeeds when the session ID matches `lane.session`; rejects mismatches, terminal lanes (`d`/`e`/`x`), and completed runs.
- **Non-intrusive:** updates `activity` + `heartbeat_at` (displayed under the state badge with staleness warning at `≥5m`) and appends deduplicated, bounded `pulse` entries (last 25) to lane history; cleared automatically when the parent transitions state or reassigns the lane.

#### OpenCode Zero-Token Adapter (`adapters/opencode_watcher.py`)

For OpenCode users who want live mid-run subagent pulses with **zero prompt changes and zero agent tokens**, run the read-only SQLite watcher alongside the board server:

```bash
# Start background watcher (reads ~/.local/share/opencode/opencode.db read-only)
/path/to/agent-board/adapters/opencode_watcher.py start --board <workspace>/.team-status/board

# Check status or stop
/path/to/agent-board/adapters/opencode_watcher.py status --board <workspace>/.team-status/board
/path/to/agent-board/adapters/opencode_watcher.py stop   --board <workspace>/.team-status/board
```

It polls only active, non-terminal lanes that have a `session` recorded, classifies tool calls into short secret-free milestones (`reading <file>`, `editing <file>`, `running tests`, `running lint gate`, `thinking`, `session error`), feeds them through `board pulse`, and syncs live `in` / `out` / `cache` / `reasoning` token counts via `board usage`.

### 6. Token Usage Tracking (`in / out`)

`agent-board` tracks cumulative input/output (plus optional cache-read and reasoning) tokens per session, rolling them up per lane (summing across brief-writer + implementer + fix passes without double-counting), per run, and across active runs on the Workspace Monitor.

> **Harness-agnosticism note:** The `board usage` / `board pulse --tokens-*` CLI, `status.json` schema, and dashboard UI are **harness-agnostic**. However, **automatic zero-token collection is NOT harness-agnostic** — it currently ships only for **OpenCode** via `adapters/opencode_watcher.py` (which reads `session_v2.tokens_*` from OpenCode's local SQLite DB). Other harnesses (Claude Code, Codex, custom orchestrators) must call `board usage` from their own hook or log parser to populate token counts.

```bash
# Push token totals for any session belonging to a batch (child lane or LEAD)
.team-status/board usage --batch <id> --session <sid> --in 125000 --out 8400 --cache 900000 --reasoning 12000

# Or attach token totals directly to a child pulse
.team-status/board pulse --tokens-in 42000 --tokens-out 3100 "running tests"
```

---

## Cross-Agent Isolation Guardrails

1. **Session ownership (`sessions.json`):** every `init` / `register` / `agent start` binds the active session ID (`AGENT_BOARD_SESSION_ID`, or auto-detected `OPENCODE_SESSION_ID` / `CLAUDE_SESSION_ID` / `CODEX_SESSION_ID`) to that run.
2. **Cross-session mutation block:** a session bound to run `A` is refused from mutating run `B`, even if `--batch B` is passed (read-only `show` / `check` remain allowed).
3. **Fail-closed `current` fallback:** if no session ID env var is set and no `--batch` is given, mutating commands refuse to guess `.team-status/current` whenever >1 live run is active.
4. **Safe `board use`:** refuses to rebind a session that already owns a live run, and never overwrites `.team-status/current` when a session ID env var is set.
5. **Active item claim lock:** `init`, `register`, `agent start`, and `--add` parse uppercase tracker IDs (`JIRA-42`, `GH-99`, `LIN-7`, `BUG-186`, `BUG-187,188`, `EX-IDEA-019`, etc., or `AGENT_BOARD_ITEM_REGEX`) and hard-block collisions with live runs (`done: false` and updated `<12h` ago) unless `--allow-overlap` is explicitly passed. Stale open runs (`>12h`) warn instead of deadlocking.
6. **Protected `--force`:** `board init --force` refuses to overwrite a live run owned by another session.
7. **Shared-repo visibility:** concurrent live runs targeting the same repo trigger a stderr warning in `board` and an amber banner on the Workspace Monitor.

---

## States Reference

Each code describes one lane's own progress. The board stores no relation between
lanes and has no dependency model: nothing auto-advances when another lane reaches
`d`. Cross-lane sequencing is the orchestrator's job.

| Code | Label | Meaning |
|---|---|---|
| `q` | `queued` | Not started yet — the lead decides when to start it |
| `b` | `briefing` | Brief authoring in flight |
| `w` | `brief-ready` | Brief `READY` (or `BRIEF: direct`), waiting for an implementer slot |
| `r` | `implementing` | Implementation / active agent work in flight |
| `v` | `revising` | Revision / follow-up pass |
| `d` | `done` | Implementation committed (or meta lane `INT`/`AUD`/`M-*`/`SYNC` complete) — never used for finished briefs |
| `x` | `failed` | Blocked or failed |
| `e` | `merged` | Merged into pair-merge or review branch |

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```
