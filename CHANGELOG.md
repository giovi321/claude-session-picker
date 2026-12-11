# Changelog

## v0.5.0

- `.` then `c` in the session list starts a new session in the current folder, and `.` then `f` in a typed folder (Tab completes subfolders, a missing folder is created after a y/N prompt); both open the MCP panel and work when the filter matches nothing

## v0.4.0

- YAML MCP config: `CCPICK_CONFIG` names one file with `default`, `secrets`, `prelaunch`, the `groups` and an `off` section; groups keep file order. Needs PyYAML; a clear error says so when it is missing
- `CCPICK_MCP_DIR` with JSON group files still works; `CCPICK_CONFIG` wins when both are set, and the `CCPICK_MCP_DEFAULT`, `CCPICK_SECRETS` and `CCPICK_PRELAUNCH` variables override the YAML
- `--list-mcp` shows which config was read and the default groups
- A server listed in two groups is reported at load

## v0.3.0

- MCP server picker, off unless `CCPICK_MCP_DIR` points at a folder of group config files: choosing a session opens a panel to select groups or single servers (Space, Right/Left, `a`, `0`, `d`, `s` for strict mode), saved per folder in `~/.claude/ccpick-mcp.json`
- `.` then `r` resumes with the folder's last selection; `.` then `n` starts a new session in the highlighted session's folder
- `ccpick --new [groups/servers] [--only] [--pick] [--list-mcp] [claude arguments]` starts a new session in the current folder
- `CCPICK_SECRETS` loads a `KEY=VALUE` file into Claude Code's environment; `CCPICK_PRELAUNCH` runs a command first when a chosen server is a local HTTP server; `CCPICK_MCP_DEFAULT` sets the default groups
- Left and Right arrow keys are now read on Windows and POSIX

## v0.2.0

- Pin sessions to a capped top group (`--max-pins N`, default 3) and save others to an unlimited "save for later" group, toggled in the picker with `.` then `p` / `b` (a `.=pin/save` hint shows in the header); state persists in `~/.claude/ccpick-marks.json`, separate from the disposable metadata cache
- Pinned and saved sessions render as their own groups when the filter is empty and collapse into the ranked list while filtering; `--list` prefixes a marker glyph and `--json` gains `pinned` / `saved` booleans

## v0.1.1

- Fix `project_label()` unconditionally rendering with a backslash separator, which showed paths like `giovanni\project` on macOS/Linux instead of `giovanni/project`. The project column now always displays with the current platform's native separator regardless of how the path was recorded.

## v0.1.0

Initial release.

- Interactive picker that scans every `~/.claude/projects` transcript (not just the current directory) and resumes the chosen session with `claude --resume`
- Fuzzy subsequence search (fzf/Obsidian-style) across title, project path, git branch and first prompt, with matched-character highlighting
- Sort by recent / oldest / project / title, cycled with Tab
- Delete a session to a recoverable trash folder (`Delete` key, inline confirm); browse and restore trash with `--trash`; expired trash auto-purges (`--purge-after`, default 30 days)
- Non-interactive modes: `-l`/`--list`, `--json`, `-p`/`--project`, `--no-launch`
- Metadata cache keyed by file mtime+size so repeat launches are instant
- Zero third-party dependencies (Python 3 standard library only), works on Windows and POSIX
- Install scripts for PowerShell and POSIX shells
