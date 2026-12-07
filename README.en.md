# agy-quota-statusline

[简体中文](README.md) | **English**

Zero-dependency **single-line real-time quota status bar, local SQLite token ledger, and interactive split sidebar for Antigravity CLI (`agy`)** -- displaying your **5-hour rolling quota**, **weekly remaining quota**, **live output token speed (`t/s`)**, **prompt cache hit ratio (`cache %`)**, **estimated token cost (`~$` with burn-spike alerts)**, reset countdown, active model, and context window usage on a single adaptive line, paired with rich local reports (`aq status`, `aq sessions`, `aq daily`, `aq weekly`, `aq monthly`, `aq sidebar`, `aq open`, `aq doctor`, `aq export`).

```text
⚙ 5h ━━━━━━── 78% (2h45m) · wk ━━━━━━━╸ 92% (6d) │ ⚡85 t/s · auto · Gemini 4 Neon (High) · ctx 18% · cache 73% · ~$0.42
```

## Key Features

- **Strict Single-Line Adaptive Layout**: Dynamically degrades based on `terminal_width` and East Asian character widths, staying on one clean line from 140-column wide displays down to 36-column narrow panes without wrapping.
- **Dual-Window Real-Time Quota**: Shows both 5h rolling and weekly remaining quotas with sleek dual-tone Unicode progress bars, reset countdowns, and automatic green (>50%) / yellow (20%--50%) / red (≤20%) thresholds.
- **Live Output Token Speed**: Computes generation rate from `context_window.total_output_tokens` deltas with EMA smoothing and bright cyan highlight during active streaming (`⚡85 t/s`), retains the previous turn's rate while idle (`85 t/s`), and handles batch reporting and `/rewind` resets cleanly.
- **Cache Hit Rate & Estimated Token Cost (with Burn Alerts)**: Displays Prompt Cache hit ratio (`cache 73%`) on wide panes; prefers provider-reported `cost.total_usd` and falls back to public model API pricing (`~$0.42`) on subscription plans; raises a bright red `[!]` alert when a session exceeds the threshold (default `$5`) or surges sharply within 2 minutes (≥150k tokens or ≥`$1.50`).
- **Local SQLite Ledger & Multi-Dimensional Reports**: Silently persists throttled session totals and daily incremental deltas via Python's built-in `sqlite3` (storing only the project directory basename -- never full paths -- with cross-day delta accuracy and `/rewind` protection). Inspect usage anytime with `aq status`, `aq sessions --sort cost`, `aq daily` (12-week heatmap), and `aq weekly` / `aq monthly` (model family breakdown).
- **Pure-Stdlib Live Split Sidebar (`aq sidebar`)**: Built-in ANSI alternate-screen narrow sidebar (zero wrapping at 32--50 columns) that resolves real `agy` conversation titles and short IDs. **Left-click any session card** (or use `↑`/`↓` + `Enter` / keys `1`--`9`) to jump straight to that conversation -- focusing the live iTerm2 / tmux tab if running, or opening a new tab with `agy --resume` in the original workspace if closed. Supports `aq sidebar --split` for a 1/3 right-hand split and the `/aq-sidebar` slash command.
- **Diagnostics, Budget Guards & Data Export**: Run `aq doctor` to audit installation paths, `settings.json`, skills, SQLite health, split backend, and cold-start latency; set daily/weekly USD caps for live budget progress bars and status-bar overage alerts; export sessions or daily rows to CSV/JSON with `aq export`.
- **Automatic Model-Family Tracking**: Automatically matches quota buckets to the active model family (Gemini / Claude / GPT) and infers 5h vs. weekly windows by bucket ID and `reset_in_seconds`.
- **Native Theme Integration & High Fault Tolerance**: Pure Python 3.10+ standard library and ANSI 16 colors with zero third-party packages; fails gracefully with exit code `0` on invalid input or unwritable storage so `agy` never auto-disables the status line.

## Quick Start

Prerequisites: macOS or Linux, `python3` (3.10+), and Antigravity CLI (`agy`).

### Option 1: One-Line Remote Install (Recommended)

```bash
curl -fsSL https://raw.githubusercontent.com/Swevyn/agy-quota-statusline/main/install.sh | bash
```

To enable English UI permanently for the status bar and all `aq` reports, add this to your `~/.zshrc` or `~/.bashrc`:

```bash
export AGY_STATUSLINE_LANG=en
```

The installer automatically:
1. Installs the executable to `~/.local/bin/agy-quota-statusline` and creates the short alias symlink `aq`.
2. Installs the `/aq` and `/aq-sidebar` slash-command skills into `~/.gemini/config/skills/` (never overwriting unmanaged skills).
3. Backs up your existing `~/.gemini/antigravity-cli/settings.json` to `.bak.<timestamp>`.
4. Atomically merges `statusLine` into `settings.json` while preserving your theme, permissions, and trusted workspaces.

> If an `agy` session is already open, run `/statusline ~/.local/bin/agy-quota-statusline` to load immediately; if quota initially shows `--`, run `/usage` once to trigger a refresh.

### Option 2: Local Clone Install

```bash
git clone https://github.com/Swevyn/agy-quota-statusline.git
cd agy-quota-statusline
./install.sh
```

Keep the default Antigravity status line above this bar:

```bash
./install.sh --stack
```

Local development install (symlink mode -- edits take effect immediately):

```bash
./install.sh --link
```

## Usage

Offline previews, local ledger reports, live sidebar, and diagnostics (short alias `aq` is auto-created when no unmanaged `aq` binary exists):

```bash
aq                         # Print local usage summary directly in interactive terminals
aq --demo
aq --version
aq status                  # Last 24h / 7d / all-time token & estimated cost summary
aq sessions --sort cost    # Rank sessions (supports tokens|cache|time, --today, --week, --model, --json)
aq daily                   # 12-week terminal heatmap & peak summary (--weeks 4..26, --model, --demo, --json)
aq weekly                  # Weekly usage trend & Gemini / Claude / GPT share (--limit, --model)
aq monthly                 # Monthly usage trend & model family share (--limit, --model)
aq sidebar                 # Live narrow sidebar (click or ↑↓+Enter to jump/resume, q quit, r refresh)
aq sidebar --split         # Open sidebar in a right-side 1/3 split (tmux / iTerm2 / Ghostty, keeps focus)
aq open <ID_PREFIX|TITLE>  # Focus a running agy tab or resume a closed session in its workspace
aq doctor                  # Read-only health check (binary, settings, skills, ledger, latency; supports --json)
aq export --format csv     # Export sessions or daily rows to CSV/JSON (--table daily, --days N, --model, -o FILE)
```

Inside the `agy` TUI (restart `agy` once after installation), you can also invoke slash commands directly: `/aq`, `/aq sessions --sort cost`, `/aq daily`, `/aq weekly`, `/aq monthly`, `/aq open <id>`, `/aq doctor`, `/aq export`, or `/aq-sidebar` to open the live right-side split.

Clean one-line uninstall (removes the installed binary, managed `aq` symlink, `/aq` and `/aq-sidebar` skills, and plugin-managed `statusLine` entry without touching other custom status lines):

```bash
curl -fsSL https://raw.githubusercontent.com/Swevyn/agy-quota-statusline/main/install.sh | bash -s -- --uninstall
```

Or from a local clone:

```bash
./install.sh --uninstall
```

## Configuration

- `AGY_STATUSLINE_LANG`: Optional. Set to `en` for English labels and reports (`5h` / `wk`); defaults to `zh`.
- `AGY_STATUSLINE_DB_PATH`: Optional. Custom SQLite ledger path (defaults to `~/.local/share/agy-quota-statusline/usage.db`; set `off` to disable persistence).
- `AGY_STATUSLINE_BURN_ALERT_USD`: Optional. Single-session burn alert threshold in USD (default `5.0`).
- `AGY_STATUSLINE_DAILY_BUDGET_USD`: Optional. Daily estimated USD budget cap; shows progress bars in `aq status` / `aq sidebar` and triggers a status-bar `[!]` alert when exceeded.
- `AGY_STATUSLINE_WEEKLY_BUDGET_USD`: Optional. Rolling 7-day estimated USD budget cap with progress bar and overage alert.
- `AGY_STATUSLINE_DUMP`: Optional. Set to `1` (or create an empty `.agy-quota-debug` file beside the script) to dump sanitized `quota`, `model`, `cost`, and `context_window` payloads to `/tmp/agy-quota-debug.json` (never writes email or local paths).
- `AGY_STATUSLINE_STATE_DIR`: Optional. Custom directory for token speed and quota smoothing cache (defaults to system temp dir).
- `AGY_STATUSLINE_INSTALL_DIR`: Optional. Override install directory (defaults to `~/.local/bin`).
- `AGY_STATUSLINE_SKILL_DIR`: Optional. Override `/aq` skill directory (defaults to `~/.gemini/config/skills/aq`).
- `AGY_STATUSLINE_SIDEBAR_SKILL_DIR`: Optional. Override `/aq-sidebar` skill directory (defaults to `~/.gemini/config/skills/aq-sidebar`).
- `AGY_CONVERSATIONS_DB_PATH`: Optional. Override read-only path to `agy`'s `conversation_summaries.db` (defaults to `~/.gemini/antigravity-cli/conversation_summaries.db`; set `off` to disable title lookup).
- `AGY_SETTINGS_PATH`: Optional. Override `settings.json` path (defaults to `~/.gemini/antigravity-cli/settings.json`).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh
```

## Documentation

- [中文说明 (Chinese README)](README.md)
- [Roadmap & Verification Log](ROADMAP.md)
- [Documentation Index](docs/README.md)

## License

Released under the [MIT License](LICENSE).
