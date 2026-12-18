# claude-code-toolkit

Small, self-contained command-line helpers I use around Claude Code. Each tool lives in its own folder, has no third-party dependencies unless stated, and can be used on its own.

## Tools

### tokmeter/
Offline token meter and hook-latency auditor for Claude Code. It reads the per-message usage that Claude Code already writes to `~/.claude/projects/**/*.jsonl` and makes zero API calls.
Run: `python tokmeter/tokmeter.py [summary|watch|sessions|chats|models|days|audit|line|hooks [days]|leaks [days]|live 5h=15@<iso> wk=36@<iso>]` (no argument = summary). Keep `tokmeter_leaks.py` next to `tokmeter.py`; `hooks`, `leaks` and `live` are served by it.
`hooks` lists every hook configured in `~/.claude/settings.json` with fires, timeouts, average latency and tokens injected; `leaks` shows where tokens go (per-hook injection, session-start overhead, heaviest sessions). Reads: transcripts, `~/.claude/settings.json`, optionally `~/.claude/state/hook-heartbeat.log` and `~/.claude/state/claude-ctx/ratelimits.json` (real plan percentages, if your statusline writes them; `live` can write that file by hand). Writes: an incremental cache under `~/.cache/tokmeter/`, a default `~/.config/tokmeter/config.json` on first run, and `ratelimits.json` only when you run `live`. Optional: `TOKMETER_TRACK_CWD=<substring>` adds a line breaking out sessions whose working directory contains that substring.

### structure-map/
Builds a structure model of an existing folder (or single file) and, after you change it, checks that everything that describes or references the changed parts was updated in the same step. No file names or types are hard-coded; relations are derived from content.
Run: `python -I structure-map/structure_map.py map <folder>`, then `impact <folder> <path>...`, edit, then `check <folder>` (exit 0 pass, 1 fail, 2 usage); `ack <folder> <doc> --reason "..."` records that a doc was read and needs no edit. Writes `<folder>/.structure/STRUCTURE.md` and `model.json`; changes nothing else. Self-test: `python -I structure-map/structure_map_tests.py`.

### skill-lint/
Documentation-sync lint for a Claude Code skill folder: every file is named in README.md and SKILL.md, every relative path they mention exists, README.md is not older than the newest file. `pack_skill.ps1` zips the skill only if the lint passes.
Run: `python -I skill-lint/skill_lint.py <skill folder>` (exit 0 pass, 1 fail); `pwsh -File skill-lint/pack_skill.ps1 -Skill <skill folder> -Out <zip> [-KeepNotebooks]`. Reads the skill folder; the packer writes only the zip (via a temp folder).

### file-brief/
Static, plain-language brief of a script before you run it: size and sha256, network endpoints, service start/stop commands, paths it writes or deletes, commands it runs, privilege use, with the matching lines. Nothing is executed.
Run: `python file-brief/file-brief.py <file> [--review <path>] [--purpose "<one line>"] [--out <brief.md>]`. Prints the brief, or writes it to `--out`. Pattern-based, so it can miss things; it is an aid for review, not a security scanner.

### ralph-verify/
An external "Ralph loop" for unattended agent runs: `ralph.sh` re-runs a task command (a fresh agent each time) until a machine-checkable gate passes. `verify.py` holds the gates (file exists, non-blank HTML, valid JSON, tests pass, py_compile, HTTP 200, `all_of` / `any_of`); `visual_verify_loop.py` is a headless-browser blank-page / console-error / SSIM-diff gate. See `ralph-verify/README` for details.
Run: `TASK_CMD='...' VERIFY_CMD='python3 verify.py file_exists out.html' bash ralph-verify/ralph.sh`. Logs go to `./ralph-logs` and screenshots to `./ralph-screens` by default. `visual_verify_loop.py` needs `pip install playwright scikit-image numpy pillow` and `python -m playwright install chromium`; its LLM-fix step is a stub.

## Requirements
Python 3.12 (stdlib only, except `visual_verify_loop.py`). Windows, Linux or macOS for the Python tools (tokmeter was ported from Linux to Windows and is exercised mainly on Windows; the other platforms are less tested). PowerShell 7 for `pack_skill.ps1`. bash for `ralph.sh`.

## Status
Personal tools, used daily by one person, shared as-is. The only automated tests are `structure-map/structure_map_tests.py` (21 cases); the other tools have none beyond manual use. Interfaces may change without notice.

## Non-goals
- Not a billing or cost tool: tokmeter counts tokens only and never converts them to money.
- Not a security scanner or sandbox (file-brief is a reading aid).
- Not packaged: no pip/npm install, no stable API; copy the folder you need.
- No telemetry and no network calls from the meter, map or lint tools.