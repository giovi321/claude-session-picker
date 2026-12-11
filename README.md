# claude-session-picker (ccpick)

Interactive picker to resume any Claude Code session from any project.

See [CHANGELOG.md](CHANGELOG.md) for release notes.

## Quick start

Clone the repo, then install a `ccpick` alias for your shell so you never
type `python ccpick.py` again.

**Windows (PowerShell)**

```powershell
git clone https://github.com/giovi321/claude-session-picker.git
cd claude-session-picker
./install.ps1
. $PROFILE
```

**macOS / Linux (bash or zsh)**

```sh
git clone https://github.com/giovi321/claude-session-picker.git
cd claude-session-picker
./install.sh
source ~/.zshrc   # or ~/.bashrc -- whichever the installer picked
```

Then from any directory, on any OS:

```
ccpick
```

See [Install as a `ccpick` quick command](#install-as-a-ccpick-quick-command)
below for what the installers do, how to uninstall, and manual alternatives.

Claude Code stores one JSONL transcript per session under
`~/.claude/projects/<encoded-project-dir>/<session-id>.jsonl`. The built-in
`claude --resume` (and `/resume`) only lists sessions for the current working
directory. `ccpick` scans every project, lets you fuzzy-filter and pick a
session interactively, then resumes it in its original directory.

## Features

- Scans all projects under `~/.claude/projects` (skips nested subagent/workflow transcripts)
- Live fuzzy filter across title, project path, git branch and first prompt
- Sorted by last activity by default; cycle sort with Tab (recent / oldest / project / title)
- Shows title (custom name, then AI title, then first prompt), relative time, project and branch
- Footer preview of the selected session's directory and first prompt
- On select: launches `claude --resume <id>` in the session's original directory. Set `CCPICK_LAUNCHER` to start a wrapper instead of `claude`; it is split like a command line and the arguments are appended
- Optional MCP server picker: choose which MCP server groups, or single servers, a session starts with, and start new sessions with `ccpick --new`. Groups live in one YAML file or a folder of JSON files (see [MCP server selection](#mcp-server-selection))
- Head+tail parsing never loads multi-MB transcripts fully; results cached by mtime+size so repeat launches are instant
- Zero third-party dependencies (Python 3 standard library), works on Windows and POSIX
- Delete a session to a recoverable trash folder (`Delete` key); browse/restore trash with `--trash`; auto-purges after a configurable retention period
- Pin sessions (default max 3, `--max-pins N`) to float them to a top group, and save others to an unlimited "save for later" group; both persist in `~/.claude/ccpick-marks.json`. Toggle with `.` then `p` / `b`. Typing a filter flattens the groups into the ranked results

## Requirements

- Python 3.8+
- `claude` CLI on `PATH`
- PyYAML, only for a YAML MCP config (`CCPICK_CONFIG`)

## Usage

```
python ccpick.py                 # interactive picker
python ccpick.py obsidian n8n    # start with a filter query pre-typed
python ccpick.py -p myproject    # only sessions whose directory contains "myproject"
python ccpick.py -l              # print matches, no picker
python ccpick.py -l -n 20        # print the 20 most recent
python ccpick.py --json          # dump session metadata as JSON
python ccpick.py --no-launch     # print the cd + resume command instead of launching
python ccpick.py --refresh       # ignore the cache and rescan
```

### Keys (interactive)

| Key | Action |
| --- | --- |
| type | filter (fuzzy subsequence, token-AND) |
| Up / Down | move cursor |
| PgUp / PgDn | page |
| Home / End | jump to top / bottom |
| Tab | cycle sort mode |
| Backspace | edit filter |
| Enter | resume selected session (with MCP selection on: choose servers first) |
| Delete | delete the highlighted session (moves to trash; permanently removes in `--trash` mode) |
| `.` then `p` | pin / unpin the highlighted session (top group, capped) |
| `.` then `b` | save / unsave the highlighted session ("save for later" group) |
| `.` then `r` | resume with the MCP servers last used in that folder, skipping the server panel |
| `.` then `n` | start a new session in the highlighted session's folder |
| `.` then `c` | start a new session in the current folder (where ccpick was started) |
| `.` then `f` | start a new session in a folder you type, prefilled with the current folder; Tab completes, a missing folder is created after a y/N prompt |
| Esc / Ctrl-C | cancel |

## MCP server selection

Off unless `CCPICK_CONFIG` or `CCPICK_MCP_DIR` is set.

### YAML config (`CCPICK_CONFIG`)

One file holds the settings and every group. A server belongs to the group it
is listed under; a server's settings are what Claude Code's `--mcp-config`
takes. Reading it needs PyYAML (`python -m pip install pyyaml`).

```yaml
default: [core]                       # groups preselected for a new folder
secrets: ~/.claude/mcp/secrets.env    # optional, see below
prelaunch: start-shared-servers -q    # optional, see below

groups:
  core:
    github:
      type: http
      url: https://api.githubcopilot.com/mcp/
      headers:
        Authorization: ${GITHUB_PAT}
  homelab:
    home-assistant:
      command: uvx
      args: [ha-mcp@latest]
      env:
        HOMEASSISTANT_TOKEN: ${HA_TOKEN}

off:                                  # kept here, never offered
  obsidian:
    command: uvx
    args: [mcp-obsidian]
```

Groups appear in file order. Quote values that start with `{` or contain
`: `. `ccpick --new --list-mcp` prints the groups as ccpick reads them.

### JSON folder (`CCPICK_MCP_DIR`)

Without PyYAML, point `CCPICK_MCP_DIR` at a folder with one JSON file per
group instead; `CCPICK_CONFIG` wins when both are set:

```
mcp/
  core.json       {"mcpServers": {"github": {...}, "playwright": {...}}}
  homelab.json    {"mcpServers": {"home-assistant": {...}}}
  _off.json       files starting with "_" are never offered
```

### The panel

Choosing a session then opens a panel listing the groups. Expand a group to
pick single servers. ccpick writes one temporary config holding only the
chosen servers, starts Claude Code with `--mcp-config <file>` (plus
`--strict-mcp-config` in strict mode), and removes the file when Claude Code
exits. `${VAR}` references in the files stay as they are; Claude Code expands
them.

| Key (panel) | Action |
| --- | --- |
| Up / Down, PgUp / PgDn, Home / End | move |
| Space | toggle the group or server under the cursor |
| Right / Left | expand / collapse a group |
| `a` / `0` | select all / none |
| `d` | back to the default selection |
| `s` | strict mode: only the chosen servers, without plugin servers or claude.ai connectors |
| Enter | launch |
| Esc | back to the session list |

The panel marks a server "not running" when its URL points at this machine
and nothing listens on the port. The selection is saved per folder in
`~/.claude/ccpick-mcp.json` and preselected next time; a folder with no saved
selection starts with the default groups.

Settings (YAML key, or environment variable; a set variable overrides the YAML):

| YAML | Variable | Meaning |
| --- | --- | --- |
| | `CCPICK_CONFIG` | the YAML file; turns the feature on |
| | `CCPICK_MCP_DIR` | folder of JSON group files, when no YAML is used |
| `default` | `CCPICK_MCP_DEFAULT` | default groups (default: `core`); a list in YAML, comma-separated in the variable |
| `secrets` | `CCPICK_SECRETS` | `KEY=VALUE` file loaded into Claude Code's environment only, for `${VAR}` references |
| `prelaunch` | `CCPICK_PRELAUNCH` | command run before launch when a chosen server is an HTTP server on this machine, for example a script that starts shared servers; a leading `~` in its parts is expanded |

### New sessions: `ccpick --new`

`ccpick --new` starts a new session in the current folder without the
session list. Words that name a group (`homelab`), a group's server
(`homelab/wazuh`) or a server (`wazuh`) are added to the default groups;
everything else goes to Claude Code unchanged.

```
ccpick --new                         # default groups
ccpick --new homelab browser         # default groups + homelab + browser
ccpick --new homelab -r              # same, resuming the folder's last conversation
ccpick --new --only extras           # extras only, strict
ccpick --new --pick                  # open the panel first
ccpick --new --list-mcp              # list groups and servers
ccpick --new homelab -- --pick       # everything after -- goes to Claude Code
```

The flags also accept `-Only`, `-Pick` and `-List`. A short shell function
makes this a one-word command, for example in PowerShell:

```powershell
function cc { & python "C:\path\to\ccpick.py" --new @args }
```

## Install as a `ccpick` quick command

The installers add a `ccpick` function to your shell profile so you can run
`ccpick` from anywhere. They are re-runnable (the managed block between the
`# >>> ccpick >>>` / `# <<< ccpick <<<` markers is replaced in place) and
resolve the script path relative to themselves, so they work wherever you
cloned the repo.

Windows (PowerShell) — adds a `ccpick` function to `$PROFILE`:

```powershell
./install.ps1
. $PROFILE      # reload, then:  ccpick
```

POSIX (zsh / bash) — adds a `ccpick` function to your shell rc (auto-detected
from `$SHELL`; override with `--rc <file>`):

```sh
./install.sh
source ~/.zshrc   # or ~/.bashrc; then:  ccpick
```

To uninstall, delete the marked block from your profile / rc.

### Manual alternatives

PowerShell — define the function yourself:

```powershell
function ccpick { & python "Z:\git\claude-session-picker\ccpick.py" @args }
```

POSIX — symlink the launcher onto your `PATH`:

```sh
ln -s /path/to/claude-session-picker/ccpick.sh ~/.local/bin/ccpick
```

## Options

| Flag | Meaning |
| --- | --- |
| `query...` | initial filter query |
| `-l`, `--list` | print matches and exit (no picker) |
| `--json` | dump session metadata as JSON and exit |
| `-p`, `--project SUBSTR` | only sessions whose directory contains SUBSTR |
| `-s`, `--sort {recent,oldest,project,title}` | sort order (default: recent) |
| `-n`, `--limit N` | show at most N sessions |
| `--refresh` | ignore the metadata cache and rescan |
| `--no-launch` | print the `cd` + resume command instead of launching |
| `--trash` | browse trash instead of live sessions (`Enter` restores, `Delete` permanently removes) |
| `--purge-after N` | trash retention in days before auto-purge (default: 30) |
| `--max-pins N` | maximum pinned sessions (default: 3) |
| `--new ...` | start a new session in the current folder instead (see [New sessions](#new-sessions-ccpick---new)) |

## Notes

- The picker launches `claude --resume <id>` with the working directory set to
  the session's recorded `cwd`. If that directory no longer exists it prints the
  manual resume command instead.
- Claude Code reads MCP servers only at start, so changing them means quitting
  and resuming from ccpick with another selection.
- With `--no-launch` the temporary MCP config is kept so the printed command
  works; leftover `launch-*` files in `~/.claude/ccpick-mcp/` older than a day
  are removed on the next launch.
- The metadata cache lives at `~/.claude/ccpick-cache.json` and is rebuilt from
  scratch each run (stale entries for deleted sessions are dropped), reusing
  entries whose file mtime and size are unchanged.
- Deleted sessions move to `~/.claude/ccpick-trash/` (mirroring the live layout) rather than being removed immediately; browse and restore them with `ccpick --trash`. Expired trash (older than `--purge-after` days, default 30) is purged automatically at the start of every run.
- Pins and saved sessions are stored by session id in `~/.claude/ccpick-marks.json`, separate from the disposable metadata cache. Pinned and saved groups show only when the filter is empty; any query collapses them into one ranked list. Trashing a session also clears its pin/save.
