# New session in current or another folder: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `.` then `c` and `.` then `f` in the session list start a new session in the current folder or a typed folder, through the MCP panel

**Architecture:** Pure helpers (`complete_path`, `resolve_folder`) plus a footer line editor (`path_prompt`) in `ccpick.py`; `interactive_select` calls the existing `on_pick("new", meta)` with a synthetic meta

**Tech Stack:** Python 3 stdlib, unittest

**Spec:** `docs/superpowers/specs/2026-12-11-ccpick-new-session-folder-design.md`

## Global constraints

- No new dependencies; single-file `ccpick.py`
- Not active in `--trash` mode
- Synthetic meta is `{"cwd": folder, "title": "", "sessionId": None}`

## Review focus

- Path typed with a trailing separator or `~`: resolves to the expanded absolute folder
- Tab on a fragment with no matches: text unchanged
- Path that exists as a file: notice, no launch
- y/N declined on create: back to the list, nothing created
- `.` then `c` with an empty filter result: still launches

---

### Task 1: path helpers and prompt

**Files:** Modify `ccpick.py` (after `confirm_prompt`); Test `test_ccpick.py` (new class `FolderPromptTests`)

**Interfaces (produces):**
- `complete_path(text: str) -> str`: longest common prefix of subfolders of `dirname(expanduser(text))` whose names start with `basename(text)`; unique match appends `os.sep`; hidden folders only when the fragment starts with `.`; case-insensitive on Windows; returns text unchanged when nothing matches or the folder is unreadable. Keeps the user's typed prefix (does not expand `~` in the returned text)
- `resolve_folder(text: str, base: str) -> str`: `abspath(join(base, expanduser(text.strip())))`
- `path_prompt(initial: str, cols: int) -> str | None`: footer editor; printable keys append, `K_BS` deletes, `K_TAB` calls `complete_path`, `K_ENTER` returns text, `K_ESC`/`K_CTRLC` returns None

- [ ] Tests: `complete_path` on a temp tree `alpha/`, `alpine/`, `beta/`, `.hid/`, `file.txt`: `"<tmp>/al"` -> `"<tmp>/alp"`; `"<tmp>/alph"` -> `"<tmp>/alpha" + os.sep`; `"<tmp>/zz"` unchanged; `"<tmp>/fi"` unchanged (files ignored); `"<tmp>/."` -> `"<tmp>/.hid" + os.sep`; `"<tmp>/"` -> `"<tmp>/"` (common prefix of all is empty). `resolve_folder("sub", base)` == `join(base,"sub")`; `resolve_folder("~", base)` == `expanduser("~")`. `path_prompt` with scripted keys `["x", K_BS, "a", K_ENTER]` from `"/p/"` -> `"/p/a"`; `[K_ESC]` -> None
- [ ] Run `python -m unittest test_ccpick.FolderPromptTests -v`: fails
- [ ] Implement
- [ ] Run the full suite `python -m unittest -v`: all pass
- [ ] Commit

### Task 2: wire keys, footer, docs

**Files:** Modify `ccpick.py` (`render` footer, `interactive_select` action mode); `README.md` key table; `CHANGELOG.md` new `v0.5.0`

**Interfaces (consumes):** Task 1 functions; `on_pick(action, meta)`

- `interactive_select` action mode, when `on_pick` is set (does not need `view`):
  - `c`: `on_pick("new", new_meta(os.getcwd()))`
  - `f`: `path_prompt(os.getcwd() + os.sep, cols)`; None -> back; `resolve_folder`; if a file -> notice `not a folder: <path>`; if missing -> `confirm_prompt('Create "<path>"? y/N', cols)`, decline -> back, `os.makedirs` OSError -> notice `could not create: <err>`; then `on_pick("new", new_meta(path))`
- `new_meta(cwd) -> dict` helper returns the synthetic meta
- Footer action text: `· [p]in  [b]ookmark  [r]esume with last servers  [n]ew session here  [c]urrent folder  [f]older...   Esc`
- [ ] Test (`FolderKeyTests`): patch `read_key`, `_write`, `sys.stdin/stdout.isatty`, `shutil.get_terminal_size`; `interactive_select([], ...)` is not possible since main exits on no sessions, so use one meta and `query="zzz"` (no matches); keys `[".", "c"]` with `on_pick` recording calls and returning `"ok"` -> returns `"ok"`, recorded `("new", cwd == os.getcwd())`. Keys `[".", "f", ...type tmp path..., K_ENTER]` for an existing dir -> recorded cwd is that dir. Missing dir with `"n"` at confirm then `K_ESC` -> not created, returns None. File path then `K_ESC` -> no on_pick call
- [ ] Run: fails; implement; run full suite: pass
- [ ] Update README key table and CHANGELOG
- [ ] Commit
