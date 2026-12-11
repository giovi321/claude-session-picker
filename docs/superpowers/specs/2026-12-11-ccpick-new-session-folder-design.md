# ccpick: new session in the current or another folder

## Intent

From inside the session list, start a new session in the folder ccpick was launched from, or in any other folder (including one with no sessions yet), with the same MCP server panel and per-folder memory as resume and `.` then `n`

## Approaches

- A. Path prompt in the footer, prefilled with the current folder, Tab completes subfolders. Picked: reaches folders with no sessions; known folders are already covered by `.` then `n`
- B. Filterable list of folders that have sessions. Rejected: adds little over `.` then `n`, cannot reach new folders
- C. A and B combined. Rejected: most code for little gain

## Design

- `.` then `c`: new session in `os.getcwd()`; MCP panel opens (when MCP config is set), selection remembered for that folder
- `.` then `f`: footer path prompt, prefilled with the current folder. Typing edits, Backspace deletes, Tab completes to the longest common prefix of matching subfolders (adds a separator when unique), Enter accepts, Esc cancels back to the list. `~` is expanded, relative paths resolve against the current folder
- Nonexistent path: y/N confirm, then create it (with parents). A path that is a file, or a failed create, shows a notice and returns to the list
- Both work with an empty filter result (no highlighted session needed)
- Both go through the existing `on_pick("new", meta)` with a minimal meta `{"cwd": folder, "title": "", "sessionId": None}`, so `launch()` and `--no-launch` behave as for `.` then `n`
- Not in `--trash` mode
- Footer hint for action mode lists `[c]urrent folder  [f]older...`

## Left to the builder

- Completion is case-insensitive on Windows, case-sensitive elsewhere
- Hidden folders (leading `.`) are offered only when the typed fragment starts with `.`
