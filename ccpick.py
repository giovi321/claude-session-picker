#!/usr/bin/env python3
"""ccpick - interactive picker for Claude Code sessions across all projects.

Claude Code stores one JSONL transcript per session under
``~/.claude/projects/<encoded-project-dir>/<session-id>.jsonl``. The built-in
``claude --resume`` / ``/resume`` picker only lists sessions for the current
working directory. This tool scans every project, lets you fuzzy-filter and
pick a session interactively, then resumes it in its original directory.

Zero third-party dependencies: standard library only, works on Windows and
POSIX. Reads transcripts head+tail (never loads multi-MB files fully) and
caches parsed metadata by mtime+size so repeat launches are instant.
"""

import argparse
import codecs
import glob
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import unicodedata
from urllib.parse import urlparse
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")
TRASH_DIR = os.path.join(HOME, ".claude", "ccpick-trash")
CACHE_PATH = os.path.join(HOME, ".claude", "ccpick-cache.json")
CACHE_VERSION = 3
MARKS_PATH = os.path.join(HOME, ".claude", "ccpick-marks.json")
MARKS_VERSION = 1
MCP_STATE_PATH = os.path.join(HOME, ".claude", "ccpick-mcp.json")
MCP_STATE_VERSION = 1
MCP_LAUNCH_DIR = os.path.join(HOME, ".claude", "ccpick-mcp")

# How much of each transcript to read from each end. Titles/first-prompt/cwd
# live near the start; the latest ai-title and last timestamp live near the end.
HEAD_BYTES = 256 * 1024
TAIL_BYTES = 128 * 1024

# Cap the stored first-prompt so the cache file and per-keystroke filtering stay
# bounded regardless of how long the opening message was.
FIRST_PROMPT_MAX = 500

# User "messages" that are not real prompts (slash-command echoes, hook and
# harness injections, tool results). A prompt starting with one of these is skipped.
META_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-",
    "<system-reminder>",
    "<task-notification>",
    "<user-prompt-submit-hook>",
    "Caveat:",
)

SORT_MODES = ("recent", "oldest", "project", "title")

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def clean_text(s):
    """Collapse whitespace and strip control characters from a display string."""
    if not s:
        return s
    return _CTRL_RE.sub(" ", s)


def reconfigure_streams():
    """Force UTF-8 output so emoji/CJK titles never raise UnicodeEncodeError on
    Windows (redirected pipes default to cp1252) or legacy consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def extract_text(content):
    """Pull plain text out of a message ``content`` (str or list of parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                t = part.get("text")
                if isinstance(t, str):
                    out.append(t)
        return "\n".join(out)
    return ""


def is_real_prompt(text):
    if not text:
        return False
    s = text.strip()
    if not s:
        return False
    for pref in META_PREFIXES:
        if s.startswith(pref):
            return False
    return True


def _absorb(meta, d):
    """Fold one transcript record into the accumulating metadata dict."""
    if not isinstance(d, dict):
        return
    t = d.get("type")
    ts = d.get("timestamp")
    if isinstance(ts, str):
        if meta["firstTs"] is None or ts < meta["firstTs"]:
            meta["firstTs"] = ts
        if meta["lastTs"] is None or ts > meta["lastTs"]:
            meta["lastTs"] = ts
    if isinstance(d.get("cwd"), str) and not meta["cwd"]:
        meta["cwd"] = d["cwd"]
    if isinstance(d.get("gitBranch"), str) and not meta["gitBranch"]:
        meta["gitBranch"] = d["gitBranch"]
    if d.get("version"):
        meta["version"] = d["version"]
    if t == "custom-title" and isinstance(d.get("customTitle"), str):
        meta["customTitle"] = clean_text(d["customTitle"])
    elif t == "ai-title" and isinstance(d.get("aiTitle"), str):
        # Tail is parsed after head, so this keeps the most recent auto-title.
        meta["aiTitle"] = clean_text(d["aiTitle"])
    elif t == "summary" and isinstance(d.get("summary"), str) and not meta["summary"]:
        meta["summary"] = clean_text(d["summary"])
    elif t == "user" and not d.get("isSidechain") and not meta["firstPrompt"]:
        msg = d.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        txt = extract_text(content)
        if is_real_prompt(txt):
            meta["firstPrompt"] = clean_text(" ".join(txt.split()))[:FIRST_PROMPT_MAX]


def _iter_json_lines(raw, drop_first=False):
    """Yield parsed JSON *objects* from a decoded byte blob, tolerating partial
    lines at either end (a head blob's last line and a tail blob's first line
    may be truncated at the byte boundary) and skipping non-object records."""
    text = raw.decode("utf-8", "replace")
    lines = text.split("\n")
    if drop_first and lines:
        lines = lines[1:]
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            yield obj


def parse_session(path):
    size = os.path.getsize(path)
    meta = {
        "path": path,
        "sessionId": os.path.splitext(os.path.basename(path))[0],
        "cwd": None,
        "customTitle": None,
        "aiTitle": None,
        "summary": None,
        "firstPrompt": None,
        "gitBranch": None,
        "version": None,
        "firstTs": None,
        "lastTs": None,
        "size": size,
    }
    with open(path, "rb") as fb:
        head = fb.read(HEAD_BYTES)
        if size > HEAD_BYTES + TAIL_BYTES:
            # Big file: parse the two ends separately, skip the unread middle.
            fb.seek(-TAIL_BYTES, os.SEEK_END)
            tail = fb.read()
            for d in _iter_json_lines(head):
                _absorb(meta, d)
            for d in _iter_json_lines(tail, drop_first=True):
                _absorb(meta, d)
        else:
            # Small/medium file: head + remainder covers everything, so parse
            # it as one blob (no record split at the head boundary).
            rest = fb.read()
            for d in _iter_json_lines(head + rest):
                _absorb(meta, d)

    if not meta["cwd"]:
        meta["cwd"] = decode_project_dir(os.path.basename(os.path.dirname(path)))

    meta["title"] = (
        meta["customTitle"]
        or meta["aiTitle"]
        or meta["summary"]
        or (meta["firstPrompt"][:160] if meta["firstPrompt"] else None)
        or "(untitled)"
    )
    return meta


def decode_project_dir(name):
    """Best-effort reverse of Claude Code's project-dir encoding. Very lossy:
    the encoder replaces *every* non-alphanumeric character (dots, spaces,
    underscores, literal dashes, both slashes) with '-', so the original path
    cannot be reconstructed unambiguously. Used only when no cwd is recorded."""
    if len(name) >= 3 and name[1:3] == "--" and name[0].isalpha():
        return name[0] + ":\\" + name[3:].replace("-", "\\")
    return name.replace("-", os.sep)


# --------------------------------------------------------------------------- #
# Scan + cache
# --------------------------------------------------------------------------- #
def session_files():
    if not os.path.isdir(PROJECTS_DIR):
        return []
    files = glob.glob(os.path.join(PROJECTS_DIR, "*", "*.jsonl"))
    # Exclude nested subagent/workflow transcripts; keep only top-level sessions.
    sep = os.sep
    return [f for f in files if (sep + "subagents" + sep) not in f]


def load_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("v") == CACHE_VERSION:
            return data.get("entries", {})
    except (OSError, ValueError):
        pass
    return {}


def save_cache(entries):
    try:
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"v": CACHE_VERSION, "entries": entries}, fh)
        os.replace(tmp, CACHE_PATH)
    except OSError:
        pass


def scan(refresh=False, progress=True):
    files = session_files()
    cache = {} if refresh else load_cache()
    new_cache = {}
    metas = []
    total = len(files)
    for i, path in enumerate(files):
        try:
            st = os.stat(path)
        except OSError:
            continue
        cached = cache.get(path)
        if (
            cached
            and cached.get("mtime") == st.st_mtime
            and cached.get("size") == st.st_size
        ):
            meta = cached["meta"]
        else:
            if progress and total > 40:
                sys.stderr.write(f"\rscanning sessions {i + 1}/{total}...")
                sys.stderr.flush()
            try:
                meta = parse_session(path)
            except Exception:
                # A single unreadable/atypical transcript must not abort the scan.
                continue
        new_cache[path] = {"mtime": st.st_mtime, "size": st.st_size, "meta": meta}
        metas.append(meta)
    if progress and total > 40:
        sys.stderr.write("\r" + " " * 40 + "\r")
        sys.stderr.flush()
    save_cache(new_cache)
    return metas


def sort_metas(metas, mode):
    if mode == "oldest":
        return sorted(metas, key=lambda m: m["lastTs"] or "")
    if mode == "project":
        return sorted(metas, key=lambda m: ((m["cwd"] or "").lower(), m["lastTs"] or ""))
    if mode == "title":
        return sorted(metas, key=lambda m: (m["title"] or "").lower())
    return sorted(metas, key=lambda m: m["lastTs"] or "", reverse=True)  # recent


# --------------------------------------------------------------------------- #
# Marks (pin / save-for-later)
# --------------------------------------------------------------------------- #
class Marks:
    """Durable pin / save-for-later state, keyed by sessionId. Pin and save
    are mutually exclusive per session; pins are order-preserving (that order
    is the pinned-group display order) and capped by a caller-supplied max."""

    def __init__(self, pins=None, saved=None):
        self.pins = list(pins) if pins else []
        self.saved = list(saved) if saved else []

    def is_pinned(self, sid):
        return sid in self.pins

    def is_saved(self, sid):
        return sid in self.saved

    def toggle_pin(self, sid, max_pins):
        if sid in self.pins:
            self.pins.remove(sid)
            return "unpinned"
        if len(self.pins) >= max_pins:
            return "cap"
        if sid in self.saved:
            self.saved.remove(sid)  # promote a saved item to pinned
        self.pins.append(sid)
        return "pinned"

    def toggle_save(self, sid):
        if sid in self.saved:
            self.saved.remove(sid)
            return "unsaved"
        if sid in self.pins:
            self.pins.remove(sid)  # move a pinned item to saved
        self.saved.append(sid)
        return "saved"

    def drop(self, sid):
        """Remove sid from both lists (used when a session is trashed).
        Returns True if anything was removed."""
        changed = False
        if sid in self.pins:
            self.pins.remove(sid)
            changed = True
        if sid in self.saved:
            self.saved.remove(sid)
            changed = True
        return changed


def load_marks():
    """Read durable pin/save state. Missing, unreadable, malformed, or
    wrong-version content all yield an empty Marks (same defensive posture as
    load_cache -- a lost marks file must never crash the picker)."""
    try:
        with open(MARKS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("v") == MARKS_VERSION:
            pins = data.get("pins")
            saved = data.get("saved")
            return Marks(
                pins if isinstance(pins, list) else [],
                saved if isinstance(saved, list) else [],
            )
    except (OSError, ValueError):
        pass
    return Marks()


def save_marks(marks):
    try:
        tmp = MARKS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {"v": MARKS_VERSION, "pins": marks.pins, "saved": marks.saved}, fh
            )
        os.replace(tmp, MARKS_PATH)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Trash (soft delete / restore / purge)
# --------------------------------------------------------------------------- #
def _mirror_path(path, src_root, dst_root):
    """Map a session path from one root (PROJECTS_DIR or TRASH_DIR) to its
    mirrored location under the other, preserving the
    <encoded-project-dir>/<session-id>.jsonl structure."""
    rel = os.path.relpath(path, src_root)
    return os.path.join(dst_root, rel)


def trash_path_for(session_path):
    return _mirror_path(session_path, PROJECTS_DIR, TRASH_DIR)


def live_path_for(trash_session_path):
    return _mirror_path(trash_session_path, TRASH_DIR, PROJECTS_DIR)


def move_to_trash(session_path):
    """Soft-delete: move a live session's .jsonl into its mirrored trash
    location, stamping its mtime to now so retention can be measured from
    the filesystem alone (no separate manifest). Returns the trash path."""
    dst = trash_path_for(session_path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(session_path, dst)
    now = time.time()
    os.utime(dst, (now, now))
    return dst


def restore_from_trash(trash_session_path):
    """Move a trashed session back to its live location. Returns the live
    path."""
    dst = live_path_for(trash_session_path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(trash_session_path, dst)
    return dst


def purge_expired_trash(retention_days):
    """Permanently delete trashed sessions whose mtime is older than
    retention_days. Returns the number of files purged."""
    if not os.path.isdir(TRASH_DIR):
        return 0
    cutoff = time.time() - retention_days * 86400
    purged = 0
    for path in glob.glob(os.path.join(TRASH_DIR, "*", "*.jsonl")):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                purged += 1
        except OSError:
            continue
    return purged


def trash_session_files():
    if not os.path.isdir(TRASH_DIR):
        return []
    return glob.glob(os.path.join(TRASH_DIR, "*", "*.jsonl"))


def scan_trash():
    """Parse every trashed session (no cache -- trash is typically small
    and this only runs for --trash)."""
    metas = []
    for path in trash_session_files():
        try:
            metas.append(parse_session(path))
        except Exception:
            continue
    return metas


# --------------------------------------------------------------------------- #
# Fuzzy matching
# --------------------------------------------------------------------------- #
SEPARATORS = " /\\-_.:"
BOUNDARY_BONUS = 10
CONSECUTIVE_BONUS = 5


def _is_word_boundary(s, j):
    """True if position j in s starts a new 'word' -- position 0, or
    immediately preceded by a separator character."""
    return j == 0 or s[j - 1] in SEPARATORS


def fuzzy_score(token, haystack):
    """Optimal fuzzy subsequence alignment of ``token`` inside
    ``haystack`` (case-insensitive), fzf/Sublime-style: contiguous runs
    and word-boundary matches score better, gaps score worse. Returns
    ``(score, matched_indices)`` -- lower score is a better match,
    ``matched_indices`` are positions in ``haystack`` in ascending order,
    one per character of ``token`` -- or ``None`` if ``token``'s
    characters don't all appear, in order, somewhere in ``haystack``."""
    token = token.lower()
    haystack = haystack.lower()
    m, n = len(token), len(haystack)
    if m == 0:
        return (0, [])
    if m > n:
        return None

    # Cheap rejection: a plain left-to-right subsequence scan. Most
    # candidates fail this while the user is still typing, so the
    # expensive DP below only runs on sessions that can possibly match.
    scan = 0
    for ch in token:
        scan = haystack.find(ch, scan)
        if scan == -1:
            return None
        scan += 1

    UNREACHABLE = float("inf")
    # parent[i][j]: haystack index used for token[i - 1] in the best
    # alignment that matches token[i] at haystack index j.
    parent = [[-1] * n for _ in range(m)]
    row = [UNREACHABLE] * n
    for j in range(n):
        if haystack[j] == token[0]:
            bonus = BOUNDARY_BONUS if _is_word_boundary(haystack, j) else 0
            row[j] = j - bonus

    for i in range(1, m):
        new_row = [UNREACHABLE] * n
        # best_gap tracks min(row[j'] - j') for every j' < (current j - 1)
        # seen so far, so the "skip some characters" case can be evaluated
        # in O(1) per j instead of rescanning all earlier j' each time.
        best_gap = UNREACHABLE
        best_gap_idx = -1
        for j in range(1, n):
            prior = j - 1
            if row[prior] != UNREACHABLE:
                candidate = row[prior] - prior
                if candidate < best_gap:
                    best_gap, best_gap_idx = candidate, prior
            if haystack[j] != token[i]:
                continue
            bonus = BOUNDARY_BONUS if _is_word_boundary(haystack, j) else 0
            best_score, best_from = UNREACHABLE, -1
            if row[prior] != UNREACHABLE:
                best_score, best_from = row[prior] - CONSECUTIVE_BONUS, prior
            if best_gap != UNREACHABLE:
                gapped = best_gap + prior
                if gapped < best_score:
                    best_score, best_from = gapped, best_gap_idx
            new_row[j] = best_score - bonus
            parent[i][j] = best_from
        row = new_row

    best_j, best_score = -1, UNREACHABLE
    for j in range(n):
        if row[j] < best_score:
            best_score, best_j = row[j], j
    if best_j == -1:
        return None

    indices = [0] * m
    j = best_j
    for i in range(m - 1, -1, -1):
        indices[i] = j
        j = parent[i][j]
    return (best_score, indices)


# --------------------------------------------------------------------------- #
# Filtering + formatting
# --------------------------------------------------------------------------- #
def haystack(m):
    return " ".join(
        x for x in (m["title"], m["cwd"], m["gitBranch"], m["firstPrompt"]) if x
    ).lower()


def match(query, m):
    """Fuzzy token-AND match. Empty query matches everything. Returns a
    sort score (lower = better) or None if any token fails to fuzzy-match."""
    if not query:
        return 0
    h = haystack(m)
    total = 0
    for tok in query.lower().split():
        result = fuzzy_score(tok, h)
        if result is None:
            return None
        total += result[0]
    return total


def apply_filter(metas, query):
    if not query:
        return list(metas)
    scored = []
    for m in metas:
        s = match(query, m)
        if s is not None:
            scored.append((s, m))
    scored.sort(key=lambda x: x[0])
    return [m for _, m in scored]


def rel_time(iso):
    if not iso:
        return "   -"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "   ?"
    s = (datetime.now(timezone.utc) - dt).total_seconds()
    if s < 0:
        s = 0
    if s < 60:
        return f"{int(s)}s"
    if s < 3600:
        return f"{int(s // 60)}m"
    if s < 86400:
        return f"{int(s // 3600)}h"
    if s < 86400 * 30:
        return f"{int(s // 86400)}d"
    if s < 86400 * 365:
        return f"{int(s // (86400 * 30))}mo"
    return f"{int(s // (86400 * 365))}y"


def project_label(cwd):
    """Compact "parent/leaf"-style label for a project directory. Accepts
    either slash style on input (recorded cwds may use either) but always
    displays with the current platform's separator, so POSIX paths don't
    render with stray backslashes."""
    if not cwd:
        return "?"
    norm = cwd.replace("\\", "/")
    home_norm = HOME.replace("\\", "/")
    if norm.rstrip("/").lower() == home_norm.rstrip("/").lower():
        return "~"
    parts = [x for x in norm.split("/") if x]
    if not parts:
        return cwd
    if len(parts) >= 2:
        return parts[-2] + os.sep + parts[-1]
    return parts[-1]


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1


def display_width(s):
    return sum(char_width(c) for c in s)


def clip_prefix(s, n):
    """Like clip(), but returns (chars, truncated): the list of original
    characters that fit within a display width of n cells (reserving room
    for an ellipsis when truncation is needed) and whether truncation
    occurred, instead of a single joined+ellipsized string. Lets callers
    color individual surviving characters before re-joining."""
    if s is None:
        s = ""
    if display_width(s) <= n:
        return list(s), False
    if n <= 1:
        return list(s[:1]), False
    out = []
    w = 0
    for ch in s:
        cw = char_width(ch)
        if w + cw > n - 1:
            break
        out.append(ch)
        w += cw
    return out, True


def clip(s, n):
    """Truncate to a terminal display width of ``n`` cells (accounting for
    wide/zero-width characters), appending an ellipsis when truncated."""
    chars, truncated = clip_prefix(s, n)
    return "".join(chars) + ("…" if truncated else "")


def pad(s, n):
    """Left-justify ``s`` to a display width of ``n`` cells."""
    s = clip(s, n)
    return s + " " * (n - display_width(s))


def colorize_title(title, rest_width, highlight_idxs):
    """Build the title fragment for a picker row within rest_width cells,
    wrapping characters whose original index is in highlight_idxs with
    BOLD+CYAN. Falls back to plain clip() output when there is nothing to
    highlight."""
    if not highlight_idxs:
        return clip(title, rest_width)
    chars, truncated = clip_prefix(title, rest_width)
    parts = []
    for i, ch in enumerate(chars):
        if i in highlight_idxs:
            parts.append(BOLD + CYAN + ch + RESET)
        else:
            parts.append(ch)
    if truncated:
        parts.append("…")
    return "".join(parts)


def title_highlights(query, title):
    """Union of matched character indices (in title) across every
    whitespace-separated query token, for rendering highlights. Returns an
    empty set when there is no query or no title."""
    if not query or not title:
        return set()
    idxs = set()
    for tok in query.lower().split():
        result = fuzzy_score(tok, title)
        if result:
            idxs.update(result[1])
    return idxs


def row_marker(marks, sid):
    """Two-cell leading marker for a session row: pinned, saved, or blank.
    Uses pad() so the column is exactly 2 display cells regardless of whether
    the terminal renders the glyph as 1 or 2 wide."""
    if marks.is_pinned(sid):
        ch = PIN_GLYPH
    elif marks.is_saved(sid):
        ch = SAVE_GLYPH
    else:
        ch = ""
    return pad(ch, 2)


def partition_marked(sorted_metas, marks):
    """Split an already-sorted meta list into (pinned, saved, others). Pinned
    follow marks.pins order; saved and others keep the incoming (sort-mode)
    order. Each session lands in exactly one bucket; pin ids with no matching
    session (dangling) are skipped."""
    by_id = {m["sessionId"]: m for m in sorted_metas}
    pinned_ids = set(marks.pins)
    pinned = [by_id[sid] for sid in marks.pins if sid in by_id]
    saved = [
        m for m in sorted_metas
        if m["sessionId"] not in pinned_ids and marks.is_saved(m["sessionId"])
    ]
    others = [
        m for m in sorted_metas
        if m["sessionId"] not in pinned_ids and not marks.is_saved(m["sessionId"])
    ]
    return pinned, saved, others


def build_rows(pinned, saved, others, grouped):
    """Build the picker's display-row list. Header rows are
    {'kind': 'header', 'label': ...} (non-selectable); session rows are
    {'kind': 'session', 'meta': m}. When not grouped, returns a flat list of
    session rows for `others` (pinned/saved are ignored). Empty groups omit
    both their header and their rows."""
    if not grouped:
        return [{"kind": "session", "meta": m} for m in others]
    rows = []
    for label, group in (
        ("PINNED", pinned),
        ("SAVED FOR LATER", saved),
        ("── sessions ──", others),
    ):
        if not group:
            continue
        rows.append({"kind": "header", "label": label})
        rows.extend({"kind": "session", "meta": m} for m in group)
    return rows


def session_row_indices(rows):
    """Indices of the selectable (session) rows, in order. The cursor indexes
    the session list; this maps a session position to its display-row index
    so scroll math can keep headers on-screen."""
    return [i for i, r in enumerate(rows) if r["kind"] == "session"]


# --------------------------------------------------------------------------- #
# Non-interactive output
# --------------------------------------------------------------------------- #
def print_list(metas, marks=None, show_markers=False):
    for m in metas:
        prefix = row_marker(marks, m["sessionId"]) if show_markers else ""
        print(
            f"{prefix}"
            f"{rel_time(m['lastTs']):>4}  "
            f"{pad(project_label(m['cwd']), 28)}  "
            f"{pad(m['title'], 60)}  "
            f"{m['sessionId']}"
        )


# --------------------------------------------------------------------------- #
# Interactive picker (ANSI, single-key, no third-party deps)
# --------------------------------------------------------------------------- #
CSI = "\x1b["
RESET = CSI + "0m"
DIM = CSI + "2m"
BOLD = CSI + "1m"
INV = CSI + "7m"
CYAN = CSI + "36m"
PIN_GLYPH = "★"
SAVE_GLYPH = "◆"


def enable_vt_windows():
    if os.name != "nt":
        return
    try:
        import ctypes

        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VT_PROCESSING
    except Exception:
        pass


# Key names returned by read_key()
K_UP, K_DOWN, K_PGUP, K_PGDN, K_HOME, K_END = (
    "UP",
    "DOWN",
    "PGUP",
    "PGDN",
    "HOME",
    "END",
)
K_ENTER, K_ESC, K_BS, K_TAB, K_CTRLC = "ENTER", "ESC", "BS", "TAB", "CTRLC"
K_DEL = "DEL"
K_LEFT, K_RIGHT = "LEFT", "RIGHT"


if os.name == "nt":
    import msvcrt

    _WIN_SPECIAL = {
        "H": K_UP,
        "P": K_DOWN,
        "K": K_LEFT,
        "M": K_RIGHT,
        "I": K_PGUP,
        "Q": K_PGDN,
        "G": K_HOME,
        "O": K_END,
        "S": K_DEL,  # delete key -> delete the highlighted session
    }

    def read_key():
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            ch2 = msvcrt.getwch()
            return _WIN_SPECIAL.get(ch2, None)
        if ch in ("\r", "\n"):
            return K_ENTER
        if ch == "\x1b":
            return K_ESC
        if ch == "\x08":
            return K_BS
        if ch == "\t":
            return K_TAB
        if ch == "\x03":
            return K_CTRLC
        if not ch.isprintable():  # drop C0/C1 controls, DEL, lone surrogates
            return None
        return ch

else:
    import select as _select
    import termios
    import tty

    _POSIX_SEQ = {
        "[A": K_UP,
        "[B": K_DOWN,
        "[C": K_RIGHT,
        "[D": K_LEFT,
        "[3~": K_DEL,
        "[5~": K_PGUP,
        "[6~": K_PGDN,
        "[H": K_HOME,
        "[F": K_END,
        "OH": K_HOME,
        "OF": K_END,
    }

    _decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def read_key():
        # Read the raw fd directly. Going through the buffered sys.stdin would
        # let read-ahead pull a whole escape sequence into Python's buffer,
        # leaving select() to see an empty kernel fd and mis-report a bare ESC.
        fd = sys.stdin.fileno()
        b = os.read(fd, 1)
        if not b:
            return None
        byte = b[0]
        if byte == 0x03:
            return K_CTRLC
        if byte in (0x0D, 0x0A):
            return K_ENTER
        if byte in (0x7F, 0x08):
            return K_BS
        if byte == 0x09:
            return K_TAB
        if byte == 0x1B:
            seq = ""
            while len(seq) < 6:
                r, _, _ = _select.select([fd], [], [], 0.05)
                if not r:
                    break
                nb = os.read(fd, 1)
                if not nb:
                    break
                seq += nb.decode("latin-1")
            if seq == "":
                return K_ESC
            return _POSIX_SEQ.get(seq, None)
        # Printable byte, possibly the first of a multibyte UTF-8 sequence.
        ch = _decoder.decode(b)
        while ch == "":
            nb = os.read(fd, 1)
            if not nb:
                break
            ch = _decoder.decode(nb)
        if not ch or not ch.isprintable():
            return None
        return ch


class _RawInput:
    """Context manager: cbreak on POSIX (no-op on Windows/msvcrt)."""

    def __enter__(self):
        if os.name != "nt":
            self.fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *a):
        if os.name != "nt":
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)


def _write(s):
    sys.stdout.write(s)


def render(display_rows, sel, cursor, top, query, sort_mode, height, cols,
           marks, show_markers, action_mode, notice, trash_mode=False,
           launch_keys=False):
    out = [CSI + "H"]  # cursor home
    total = len(sel)  # selectable sessions, not display rows
    hint = "" if trash_mode else "  .=pin/save"
    suffix = (
        f"  {total} match{'' if total == 1 else 'es'}  "
        f"{DIM}[sort:{sort_mode}]{hint}{RESET}"
    )
    fixed = (
        len("ccpick  ") + 1
        + len(f"  {total} matches  [sort:{sort_mode}]") + len(hint)
    )
    q = clip(query, max(0, cols - fixed))
    header = f"{BOLD}ccpick{RESET}  {CYAN}{q}{RESET}{DIM}▏{RESET}{suffix}"
    out.append(CSI + "2K" + header + "\r\n")

    time_w = 4
    proj_w = min(30, max(14, cols // 4))
    marker_w = 2 if show_markers else 0
    rest = max(0, cols - time_w - proj_w - 4 - marker_w)

    cur_row = sel[cursor] if (sel and 0 <= cursor < len(sel)) else -1

    for r in range(height):
        idx = top + r
        out.append(CSI + "2K")
        if idx >= len(display_rows):
            out.append("\r\n")
            continue
        row = display_rows[idx]
        if row["kind"] == "header":
            out.append(DIM + pad(row["label"], cols) + RESET + "\r\n")
            continue
        m = row["meta"]
        glyph = row_marker(marks, m["sessionId"]) if show_markers else ""
        if idx == cur_row:
            line = (
                f"{glyph}"
                f"{rel_time(m['lastTs']):>{time_w}}  "
                f"{pad(project_label(m['cwd']), proj_w)}  "
                f"{clip(m['title'], rest)}"
            )
            out.append(INV + pad(line, cols) + RESET)
        else:
            title_frag = colorize_title(
                m['title'], rest, title_highlights(query, m['title'])
            )
            out.append(
                f"{glyph}"
                f"{rel_time(m['lastTs']):>{time_w}}  "
                f"{pad(project_label(m['cwd']), proj_w)}  "
                f"{title_frag}"
            )
        out.append("\r\n")

    # Footer line 1: action prompt / transient notice / detail of highlighted row.
    out.append(CSI + "2K")
    if action_mode:
        extra = ("  [r]esume with last servers  [n]ew session here"
                 "  [c]urrent folder  [f]older..." if launch_keys else "")
        out.append(BOLD + clip("· [p]in  [b]ookmark" + extra + "   Esc", cols) + RESET + "\r\n")
    elif notice:
        out.append(BOLD + clip("· " + notice, cols) + RESET + "\r\n")
    elif cur_row >= 0:
        m = display_rows[cur_row]["meta"]
        detail = m["cwd"] or "?"
        if m["gitBranch"] and m["gitBranch"] != "HEAD":
            detail += f"  ({m['gitBranch']})"
        out.append(DIM + clip("→ " + detail, cols) + RESET + "\r\n")
    else:
        out.append(DIM + "no matching sessions" + RESET + "\r\n")

    # Footer line 2: preview of the highlighted row's first prompt / summary.
    out.append(CSI + "2K")
    if cur_row >= 0:
        m = display_rows[cur_row]["meta"]
        preview = m["firstPrompt"] or m["summary"] or ""
        out.append(DIM + clip("  " + preview, cols) + RESET)
    out.append(RESET)
    out.append(CSI + "0J")  # clear anything below
    _write("".join(out))
    sys.stdout.flush()


def confirm_prompt(message, cols):
    """Show an inline y/N confirmation in the footer area and block for a
    single keypress. Returns True only for an explicit y/Y; everything
    else (including Esc, Ctrl-C, or a dropped keypress) cancels."""
    _write("\r" + CSI + "2K" + BOLD + clip(message, cols) + RESET)
    sys.stdout.flush()
    key = read_key()
    return key in ("y", "Y")


def complete_path(text):
    """Tab completion for a folder path: extend ``text`` to the longest
    common prefix of the subfolders it matches, adding a separator when only
    one matches. Folders starting with '.' are offered only when the typed
    fragment does. Returns ``text`` unchanged when nothing matches."""
    cut = max(text.rfind(os.sep), text.rfind(os.altsep) if os.altsep else -1)
    head, frag = text[:cut + 1], text[cut + 1:]
    folder = os.path.expanduser(head) if head else os.getcwd()
    fold = (lambda s: s.lower()) if os.name == "nt" else (lambda s: s)
    try:
        names = [e.name for e in os.scandir(folder) if e.is_dir()]
    except OSError:
        return text
    names = [n for n in names
             if fold(n).startswith(fold(frag)) and (frag.startswith(".") or not n.startswith("."))]
    if not names:
        return text
    if len(names) == 1:
        return head + names[0] + os.sep
    prefix = os.path.commonprefix([fold(n) for n in names])
    # Keep the folder's own spelling for the completed part.
    return head + frag + names[0][len(frag):len(prefix)]


def resolve_folder(text, base):
    """The absolute folder for a typed path; relative paths resolve
    against ``base``."""
    return os.path.abspath(os.path.join(base, os.path.expanduser(text.strip())))


def path_prompt(initial, cols):
    """One-line folder prompt in the footer, prefilled with ``initial``.
    Tab completes, Enter returns the text, Esc or Ctrl-C returns None."""
    text = initial
    while True:
        label = "New session in: "
        shown = text[-max(1, cols - len(label) - 2):]
        _write("\r" + CSI + "2K" + BOLD + label + RESET + shown + DIM + "▏" + RESET)
        sys.stdout.flush()
        key = read_key()
        if key in (K_ESC, K_CTRLC):
            return None
        if key == K_ENTER:
            return text
        if key == K_BS:
            text = text[:-1]
        elif key == K_TAB:
            text = complete_path(text)
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            text += key


def new_meta(cwd):
    """A stand-in for a session row, for a new session in ``cwd``."""
    return {"cwd": cwd, "title": "", "sessionId": None}


# --------------------------------------------------------------------------- #
# MCP server selection
# --------------------------------------------------------------------------- #
# Optional. ccpick lets you choose which groups or single servers a session
# starts with when one of these is set:
#   CCPICK_CONFIG   a YAML file with the groups and the launch settings
#                   (needs PyYAML)
#   CCPICK_MCP_DIR  a folder of JSON files, one per group, each holding
#                   {"mcpServers": {...}}; files starting with "_" are skipped
# CCPICK_CONFIG wins when both are set. With neither, ccpick behaves as a
# plain resume picker.


class ConfigError(Exception):
    pass


class McpConfig:
    """The groups to offer and the settings used at launch."""

    def __init__(self, groups, default=None, secrets=None, prelaunch=None, source=""):
        self.groups = groups
        self.default = list(default) if default is not None else ["core"]
        self.secrets = secrets or None
        self.prelaunch = prelaunch or None
        self.source = source


def _split_list(value):
    if value is None:
        return None
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    raise ConfigError("default must be a list of group names")


def _env_value(environ, key):
    raw = environ.get(key)
    return raw.strip() if raw is not None and raw.strip() else None


def load_yaml_config(path, environ=None):
    """Read a YAML config:

        default: [core]
        secrets: ~/.claude/mcp/secrets.env
        prelaunch: some-command --quiet
        groups:
          core:
            github: {type: http, url: ...}
        off:                # ignored: a place to keep servers switched off
          ...

    Groups keep the order of the file. CCPICK_MCP_DEFAULT, CCPICK_SECRETS
    and CCPICK_PRELAUNCH, when set, override the file."""
    environ = os.environ if environ is None else environ
    try:
        import yaml
    except ImportError:
        raise ConfigError(f"{path} is a YAML file, which needs PyYAML: python -m pip install pyyaml")
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}")
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} is not valid YAML: {e}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be a mapping")
    raw_groups = data.get("groups") or {}
    if not isinstance(raw_groups, dict):
        raise ConfigError(f"{path}: groups must map group names to servers")
    groups, seen = [], {}
    for g, servers in raw_groups.items():
        if not servers:
            continue
        if not isinstance(servers, dict):
            raise ConfigError(f"{path}: group {g} must map server names to their settings")
        for name, cfg in servers.items():
            if not isinstance(cfg, dict):
                raise ConfigError(f"{path}: {g}/{name} must be a mapping of settings")
            if name in seen:
                sys.stderr.write(f"warning: server {name} is in both {seen[name]} and {g}; "
                                 "a session with both uses the later one\n")
            seen[name] = g
        groups.append((str(g), {str(k): v for k, v in servers.items()}))
    default = _split_list(_env_value(environ, "CCPICK_MCP_DEFAULT")) or _split_list(data.get("default"))
    secrets = _env_value(environ, "CCPICK_SECRETS") or data.get("secrets")
    prelaunch = _env_value(environ, "CCPICK_PRELAUNCH") or data.get("prelaunch")
    if secrets is not None and not isinstance(secrets, str):
        raise ConfigError(f"{path}: secrets must be a file path")
    if prelaunch is not None and not isinstance(prelaunch, str):
        raise ConfigError(f"{path}: prelaunch must be a command line")
    return McpConfig(groups, default if default is not None else ["core"],
                     os.path.expanduser(secrets) if secrets else None, prelaunch, path)


def mcp_config(environ=None):
    """The MCP configuration in use, or None when MCP selection is off.
    Raises ConfigError for a configured but unusable file."""
    environ = os.environ if environ is None else environ
    path = _env_value(environ, "CCPICK_CONFIG")
    if path:
        return load_yaml_config(os.path.expanduser(path), environ)
    directory = mcp_dir(environ)
    if directory is None:
        return None
    first = default_groups(environ)
    return McpConfig(load_groups(directory, first), first,
                     _env_value(environ, "CCPICK_SECRETS"),
                     _env_value(environ, "CCPICK_PRELAUNCH"), directory)


def mcp_dir(environ=None):
    environ = os.environ if environ is None else environ
    raw = (environ.get("CCPICK_MCP_DIR") or "").strip()
    if not raw:
        return None
    d = os.path.expanduser(raw)
    return d if os.path.isdir(d) else None


def default_groups(environ=None):
    """Groups preselected for a folder with no saved selection."""
    environ = os.environ if environ is None else environ
    raw = environ.get("CCPICK_MCP_DEFAULT")
    if raw is None:
        raw = "core"
    return [g.strip() for g in raw.split(",") if g.strip()]


def load_groups(directory, first=None):
    """Return [(group, {server: config})], the default groups first, then
    the rest by name. Unreadable or empty files are skipped with a warning."""
    groups = []
    for path in sorted(glob.glob(os.path.join(directory, "*.json"))):
        name = os.path.splitext(os.path.basename(path))[0]
        if name.startswith("_"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                servers = json.load(f).get("mcpServers") or {}
        except (OSError, ValueError, AttributeError) as e:
            sys.stderr.write(f"warning: skipping MCP group file {path}: {e}\n")
            continue
        if servers:
            groups.append((name, dict(servers)))
    first = default_groups() if first is None else first
    groups.sort(key=lambda g: (first.index(g[0]) if g[0] in first else len(first), g[0]))
    return groups


def all_keys(groups):
    return [f"{g}/{s}" for g, servers in groups for s in servers]


def default_selection(groups, environ=None, default=None):
    wanted = set(default_groups(environ) if default is None else default)
    return {f"{g}/{s}" for g, servers in groups if g in wanted for s in servers}


def resolve_tokens(groups, tokens):
    """Split command-line tokens into (selected keys, leftover tokens).

    A token selects a whole group ("homelab"), one server of a group
    ("homelab/wazuh") or one server by its bare name ("wazuh"). Anything
    else is left over, to be passed to Claude Code unchanged."""
    by_group = {g: servers for g, servers in groups}
    by_server = {}
    for g, servers in groups:
        for s in servers:
            by_server.setdefault(s, f"{g}/{s}")
    chosen, rest = [], []
    for t in tokens:
        if t in by_group:
            chosen += [f"{t}/{s}" for s in by_group[t]]
        elif "/" in t and t.split("/", 1)[0] in by_group and t.split("/", 1)[1] in by_group[t.split("/", 1)[0]]:
            chosen.append(t)
        elif t in by_server:
            chosen.append(by_server[t])
        else:
            rest.append(t)
    return chosen, rest


def server_config(groups, key):
    g, s = key.split("/", 1)
    for name, servers in groups:
        if name == g:
            return servers.get(s)
    return None


def build_mcp_config(groups, selected):
    """One {"mcpServers": {...}} holding only the selected servers, in group
    order. ${VAR} references stay as they are; Claude Code expands them."""
    out = {}
    for g, servers in groups:
        for s, cfg in servers.items():
            if f"{g}/{s}" in selected:
                out[s] = cfg
    return {"mcpServers": out}


def server_kind(cfg):
    if not isinstance(cfg, dict):
        return "?", ""
    if cfg.get("url"):
        u = urlparse(cfg["url"])
        return cfg.get("type") or "http", u.netloc or cfg["url"]
    cmd = cfg.get("command") or ""
    return "stdio", os.path.basename(str(cmd))


def local_port(cfg):
    """(host, port) when the server is an HTTP server on this machine."""
    if not isinstance(cfg, dict) or not cfg.get("url"):
        return None
    u = urlparse(cfg["url"])
    if u.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None
    port = u.port or (443 if u.scheme == "https" else 80)
    return u.hostname, port


def port_open(host, port, timeout=0.2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def state_key(cwd):
    return os.path.normcase(os.path.abspath(cwd)) if cwd else ""


def load_mcp_state(path=None):
    path = path or MCP_STATE_PATH
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") == MCP_STATE_VERSION and isinstance(data.get("folders"), dict):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {"version": MCP_STATE_VERSION, "folders": {}}


def save_mcp_state(state, path=None):
    path = path or MCP_STATE_PATH
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        sys.stderr.write(f"warning: could not save MCP selection: {e}\n")


def remembered_selection(state, groups, cwd, default=None):
    """(selected keys, strict) saved for this folder, else the defaults.
    Keys whose server no longer exists are dropped."""
    entry = state["folders"].get(state_key(cwd))
    if not entry:
        return default_selection(groups, default=default), False
    valid = set(all_keys(groups))
    return {k for k in entry.get("servers", []) if k in valid}, bool(entry.get("strict"))


def remember_selection(state, cwd, selected, strict):
    state["folders"][state_key(cwd)] = {"servers": sorted(selected), "strict": bool(strict)}


def load_env_file(path):
    """KEY=VALUE lines; blank lines and # comments are skipped."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v
    return out


def mcp_rows(groups, expanded):
    rows = []
    for g, servers in groups:
        rows.append(("group", g, None))
        if g in expanded:
            rows += [("server", g, s) for s in servers]
    return rows


def group_state(groups, g, selected):
    keys = [f"{g}/{s}" for s in dict(groups)[g]]
    n = sum(k in selected for k in keys)
    return n, len(keys)


def mcp_panel(groups, selected, strict, heading, prelaunch=False, default=None):
    """Full-screen checkbox list of groups and servers. Must run inside the
    alternate screen with raw input. Returns (selected, strict), or None
    when the user backs out with Esc."""
    selected = set(selected)
    expanded = {g for g, _ in groups if 0 < group_state(groups, g, selected)[0] < group_state(groups, g, selected)[1]}
    down = set()
    for g, servers in groups:
        for s, cfg in servers.items():
            lp = local_port(cfg)
            if lp and not port_open(*lp):
                down.add(f"{g}/{s}")
    cursor, top = 0, 0
    while True:
        rows = mcp_rows(groups, expanded)
        cols, lines = shutil.get_terminal_size((100, 30))
        height = max(3, lines - 5)
        cursor = min(max(0, cursor), len(rows) - 1)
        if cursor < top:
            top = cursor
        elif cursor >= top + height:
            top = cursor - height + 1

        out = [CSI + "H", CSI + "2K", BOLD + "MCP servers" + RESET + "  ",
               clip(heading, max(0, cols - 14)), "\r\n"]
        for r in range(height):
            i = top + r
            out.append(CSI + "2K")
            if i < len(rows):
                kind, g, s = rows[i]
                if kind == "group":
                    n, total = group_state(groups, g, selected)
                    box = "[x]" if n == total else "[ ]" if n == 0 else "[~]"
                    arrow = "v" if g in expanded else ">"
                    main, detail = f"{arrow} {box} {g}", f"{n}/{total}"
                else:
                    key = f"{g}/{s}"
                    box = "[x]" if key in selected else "[ ]"
                    kname, where = server_kind(server_config(groups, key))
                    note = ""
                    if key in down:
                        note = "  not running" + (", prelaunch starts it" if prelaunch else "")
                    main, detail = f"    {box} {s}", f"{kname} {where}{note}"
                text = clip(main + "  " + detail, cols)
                if i == cursor:
                    out.append(INV + pad(text, cols) + RESET)
                elif len(text) > len(main):
                    out.append(text[:len(main)] + DIM + text[len(main):] + RESET)
                else:
                    out.append(text)
            out.append("\r\n")
        n_sel = len(selected)
        out.append(CSI + "2K")
        mode = ("strict: only these servers, no plugin servers or claude.ai connectors"
                if strict else "plus plugin servers and claude.ai connectors")
        out.append(BOLD + clip(f"· {n_sel} server{'' if n_sel == 1 else 's'} selected, {mode}", cols) + RESET + "\r\n")
        out.append(CSI + "2K")
        out.append(DIM + clip("  Space toggle  Right/Left expand  a all  0 none  d default  s strict  Enter launch  Esc back", cols) + RESET)
        out.append(CSI + "0J")
        _write("".join(out))
        sys.stdout.flush()

        key = read_key()
        kind, g, s = rows[cursor]
        if key in (K_ESC, K_CTRLC):
            return None
        if key == K_ENTER:
            return selected, strict
        if key == K_UP:
            cursor -= 1
        elif key == K_DOWN:
            cursor += 1
        elif key == K_PGUP:
            cursor -= height
        elif key == K_PGDN:
            cursor += height
        elif key == K_HOME:
            cursor = 0
        elif key == K_END:
            cursor = len(rows) - 1
        elif key == K_RIGHT:
            if kind == "group":
                expanded.add(g)
        elif key == K_LEFT:
            if g in expanded:
                expanded.discard(g)
                cursor = rows.index(("group", g, None))
        elif key == " ":
            if kind == "group":
                keys = {f"{g}/{x}" for x in dict(groups)[g]}
                if keys <= selected:
                    selected -= keys
                else:
                    selected |= keys
            else:
                selected ^= {f"{g}/{s}"}
        elif key == "a":
            selected = set(all_keys(groups))
        elif key == "0":
            selected = set()
        elif key == "d":
            selected, strict = default_selection(groups, default=default), False
        elif key == "s":
            strict = not strict


def run_fullscreen(fn, *a, **kw):
    """Run a full-screen function outside the session list (alternate
    screen, hidden cursor, raw input), restoring the terminal afterwards."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("interactive picker needs a TTY")
    enable_vt_windows()
    _write(CSI + "?1049h" + CSI + "?25l")
    try:
        with _RawInput():
            return fn(*a, **kw)
    finally:
        _write(CSI + "?25h" + CSI + "?1049l")
        sys.stdout.flush()


def interactive_select(metas, initial_query="", sort_mode="recent",
                       trash_mode=False, marks=None, max_pins=3, on_pick=None):
    """Return the chosen meta dict, or None if cancelled.

    With ``on_pick``, choosing a session calls ``on_pick(action, meta)``
    inside the full-screen view instead, where action is "resume" (Enter),
    "quick" (. then r) or "new" (. then n). A None result returns to the
    list with its state kept; anything else is returned."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("interactive picker needs a TTY (use --list / --json)")
    enable_vt_windows()
    if marks is None:
        marks = Marks()

    all_metas = metas
    query = initial_query
    sort_idx = SORT_MODES.index(sort_mode) if sort_mode in SORT_MODES else 0
    action_mode = False
    notice = None  # transient one-frame footer message

    def build_view():
        """Recompute (display_rows, sel, view, show_markers) from the current
        query / sort / marks. Grouping is on only for an empty query with at
        least one *resolvable* mark; any query flattens to the fuzzy rank."""
        sorted_all = sort_metas(all_metas, SORT_MODES[sort_idx])
        show = not trash_mode and bool(marks.pins or marks.saved)
        if query:
            rows = build_rows([], [], apply_filter(sorted_all, query), False)
        else:
            pinned, saved, others = partition_marked(sorted_all, marks)
            rows = build_rows(pinned, saved, others, bool(pinned or saved))
        sel = session_row_indices(rows)
        view = [rows[i]["meta"] for i in sel]
        return rows, sel, view, show

    display_rows, sel, view, show_markers = build_view()
    cursor = 0
    top = 0

    def rebuild(keep=None, reset_scroll=True):
        nonlocal display_rows, sel, view, show_markers, cursor, top
        display_rows, sel, view, show_markers = build_view()
        if keep is not None and keep in view:
            cursor = view.index(keep)
        elif reset_scroll:
            cursor = 0
        if reset_scroll:
            top = 0

    _write(CSI + "?1049h")  # alternate screen buffer
    _write(CSI + "?25l")  # hide cursor
    try:
        with _RawInput():
            while True:
                cols, lines = shutil.get_terminal_size((100, 30))
                height = max(3, lines - 4)  # header(1) + 2 footer + margin
                if cursor < 0:
                    cursor = 0
                if cursor >= len(view):
                    cursor = max(0, len(view) - 1)
                # Scroll in display-row space so group headers stay on-screen.
                target = sel[cursor] if (sel and cursor < len(sel)) else 0
                if target < top:
                    top = target
                elif target >= top + height:
                    top = target - height + 1
                top = min(max(0, top), max(0, len(display_rows) - height))

                render(display_rows, sel, cursor, top, query,
                       SORT_MODES[sort_idx], height, cols, marks,
                       show_markers, action_mode, notice, trash_mode,
                       launch_keys=on_pick is not None)
                notice = None  # cleared after one rendered frame

                key = read_key()

                if action_mode:
                    action_mode = False
                    if view and on_pick is not None and key in ("r", "n"):
                        res = on_pick("quick" if key == "r" else "new", view[cursor])
                        if res is not None:
                            return res
                        continue
                    if on_pick is not None and key in ("c", "f"):
                        here = os.getcwd()
                        folder = here
                        if key == "f":
                            typed = path_prompt(here + os.sep, cols)
                            if typed is None:
                                continue
                            folder = resolve_folder(typed, here)
                            if os.path.exists(folder) and not os.path.isdir(folder):
                                notice = f"not a folder: {folder}"
                                continue
                            if not os.path.exists(folder):
                                if not confirm_prompt(f'Create "{folder}"? y/N', cols):
                                    continue
                                try:
                                    os.makedirs(folder)
                                except OSError as e:
                                    notice = f"could not create: {e}"
                                    continue
                        res = on_pick("new", new_meta(folder))
                        if res is not None:
                            return res
                        continue
                    if view and key in ("p", "b"):
                        keep = view[cursor]
                        sid = keep["sessionId"]
                        if key == "p":
                            res = marks.toggle_pin(sid, max_pins)
                            notice = {
                                "pinned": "pinned",
                                "unpinned": "unpinned",
                                "cap": f"{max_pins} pins max — unpin one first",
                            }[res]
                        else:
                            res = marks.toggle_save(sid)
                            notice = {"saved": "saved", "unsaved": "unsaved"}[res]
                        if res != "cap":
                            save_marks(marks)
                            rebuild(keep=keep)
                    continue

                if key in (K_ESC, K_CTRLC):
                    return None
                if key == K_ENTER:
                    if view:
                        if on_pick is None:
                            return view[cursor]
                        res = on_pick("resume", view[cursor])
                        if res is not None:
                            return res
                    continue
                if key == ".":
                    # Leader for the pin/save action mode. Consume it in both
                    # modes so it never leaks into the filter; in --trash mode
                    # marks are meaningless, so it is simply a no-op there.
                    if not trash_mode:
                        action_mode = True
                    continue
                if key == K_UP:
                    cursor -= 1
                elif key == K_DOWN:
                    cursor += 1
                elif key == K_PGUP:
                    cursor -= height
                elif key == K_PGDN:
                    cursor += height
                elif key == K_HOME:
                    cursor = 0
                elif key == K_END:
                    cursor = len(view) - 1
                elif key == K_TAB:
                    sort_idx = (sort_idx + 1) % len(SORT_MODES)
                    rebuild(keep=view[cursor] if view else None)
                elif key == K_DEL:
                    if view:
                        target_meta = view[cursor]
                        verb = "Permanently delete" if trash_mode else "Delete"
                        if confirm_prompt(f'{verb} "{target_meta["title"]}"? y/N', cols):
                            try:
                                if trash_mode:
                                    os.remove(target_meta["path"])
                                else:
                                    move_to_trash(target_meta["path"])
                            except OSError as e:
                                sys.stderr.write(f"warning: could not delete session: {e}\n")
                            else:
                                all_metas.remove(target_meta)
                                if not trash_mode and marks.drop(target_meta["sessionId"]):
                                    save_marks(marks)
                                # Keep the highlight where it was (the row below
                                # the deleted one slides up under the cursor),
                                # matching the pre-feature picker: don't reset
                                # cursor/scroll to the top.
                                rebuild(reset_scroll=False)
                                if cursor >= len(view):
                                    cursor = max(0, len(view) - 1)
                elif key == K_BS:
                    if query:
                        query = query[:-1]
                        rebuild()
                elif isinstance(key, str) and len(key) == 1 and key.isprintable():
                    query += key
                    rebuild()
    finally:
        _write(CSI + "?25h")  # show cursor
        _write(CSI + "?1049l")  # leave alternate screen
        sys.stdout.flush()


# --------------------------------------------------------------------------- #
# Launch
# --------------------------------------------------------------------------- #
def launcher_command(environ=None):
    """The command that starts Claude Code, before its arguments.

    ``claude`` on PATH by default. ``CCPICK_LAUNCHER`` replaces it with a
    wrapper. Split like a shell command line; quotes group a path with spaces.
    """
    environ = os.environ if environ is None else environ
    raw = (environ.get("CCPICK_LAUNCHER") or "").strip()
    if not raw:
        return [shutil.which("claude") or "claude"]
    return split_command(raw)


def split_command(raw):
    parts = shlex.split(raw, posix=(os.name != "nt"))
    return [p[1:-1] if len(p) > 1 and p[0] == p[-1] == '"' else p for p in parts]


def quote_command(cmd):
    return subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)


def mcp_summary(groups, selected, strict):
    parts = []
    for g, servers in groups:
        keys = [f"{g}/{s}" for s in servers]
        on = [k for k in keys if k in selected]
        if on and len(on) == len(keys):
            parts.append(g)
        else:
            parts += on
    text = ", ".join(parts) if parts else "none"
    return text + (" (strict)" if strict else "")


def purge_launch_files(max_age_s=86400):
    try:
        names = os.listdir(MCP_LAUNCH_DIR)
    except OSError:
        return
    cutoff = time.time() - max_age_s
    for n in names:
        path = os.path.join(MCP_LAUNCH_DIR, n)
        try:
            if n.startswith("launch-") and os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def write_launch_config(config):
    os.makedirs(MCP_LAUNCH_DIR, exist_ok=True)
    path = os.path.join(MCP_LAUNCH_DIR, f"launch-{os.getpid()}-{int(time.time() * 1000)}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=1)
    return path


def launch_env(groups, selected, environ=None, secrets=None, prelaunch=None):
    """The child's environment: ours, plus the secrets file when servers are
    selected. Runs the prelaunch command first when a selected server is an
    HTTP server on this machine, so a wrapper can start shared servers.
    ``secrets`` and ``prelaunch`` default to CCPICK_SECRETS and
    CCPICK_PRELAUNCH."""
    environ = dict(os.environ if environ is None else environ)
    if not selected:
        return environ
    secrets = secrets or _env_value(environ, "CCPICK_SECRETS")
    if secrets:
        try:
            environ.update(load_env_file(os.path.expanduser(secrets)))
        except OSError as e:
            sys.stderr.write(f"warning: could not read the secrets file: {e}\n")
    pre = prelaunch or _env_value(environ, "CCPICK_PRELAUNCH")
    if pre and any(local_port(server_config(groups, k)) for k in selected):
        cmd = [os.path.expanduser(x) if x.startswith("~") else x for x in split_command(pre)]
        try:
            subprocess.run(cmd, env=environ, check=False)
        except OSError as e:
            sys.stderr.write(f"warning: the prelaunch command failed: {e}\n")
    return environ


def launch(cwd, sid=None, groups=None, mcp=None, extra=(), no_launch=False, config=None):
    """Start Claude Code in ``cwd``: resume ``sid`` or, without one, start a
    new session. ``mcp`` is (selected keys, strict) or None for no MCP
    arguments. ``extra`` goes to Claude Code unchanged."""
    missing = not cwd or not os.path.isdir(cwd)
    args = ["--resume", sid] if sid else []
    env = None
    config_path = None
    if mcp is not None and groups is not None:
        selected, strict = mcp
        purge_launch_files()
        if selected:
            config_path = write_launch_config(build_mcp_config(groups, selected))
            args += ["--mcp-config", config_path]
        if strict:
            args.append("--strict-mcp-config")
    args += list(extra)

    if no_launch:
        # Emit copy-pasteable commands. The MCP config file is kept for them.
        print(f'cd "{cwd}"')
        print(quote_command(["claude"] + args))
        if missing:
            sys.stderr.write(f"warning: recorded directory does not exist: {cwd}\n")
            return 1
        return 0

    try:
        if missing:
            sys.stderr.write(
                f"warning: recorded directory does not exist:\n  {cwd}\n"
                f"start manually with:  {quote_command(['claude'] + args)}\n"
            )
            return 1
        if mcp is not None and groups is not None:
            env = launch_env(groups, mcp[0],
                             secrets=config.secrets if config else None,
                             prelaunch=config.prelaunch if config else None)
            sys.stderr.write(f"MCP servers: {mcp_summary(groups, *mcp)}\n")
        sys.stderr.write((f"resuming {sid}\n" if sid else "new session\n") + f"  in {cwd}\n")
        try:
            return subprocess.run(launcher_command() + args, cwd=cwd, env=env).returncode
        except FileNotFoundError:
            sys.stderr.write(
                "error: could not find the 'claude' executable on PATH.\n"
                f'cd "{cwd}" && {quote_command(["claude"] + args)}\n'
            )
            return 1
    finally:
        if config_path and not no_launch:
            try:
                os.remove(config_path)
            except OSError:
                pass


def resume(meta, no_launch=False):
    return launch(meta["cwd"], meta["sessionId"], no_launch=no_launch)


def restore(meta):
    try:
        dst = restore_from_trash(meta["path"])
    except OSError as e:
        sys.stderr.write(f"error: could not restore session: {e}\n")
        return 1
    sys.stderr.write(f"restored {meta['sessionId']}\n  to {dst}\n")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(
        prog="ccpick",
        description="Interactively pick and resume a Claude Code session from any project.",
    )
    p.add_argument("query", nargs="*", help="initial filter query")
    p.add_argument("-l", "--list", action="store_true", help="print matches and exit (no picker)")
    p.add_argument("--json", action="store_true", help="dump session metadata as JSON and exit")
    p.add_argument("-p", "--project", metavar="SUBSTR", help="only sessions whose directory contains SUBSTR")
    p.add_argument("-s", "--sort", choices=SORT_MODES, default="recent", help="sort order (default: recent)")
    p.add_argument("-n", "--limit", type=int, default=0, help="show at most N sessions (0 = all)")
    p.add_argument("--refresh", action="store_true", help="ignore the metadata cache and rescan")
    p.add_argument("--no-launch", action="store_true", help="print the cd + resume command instead of launching")
    p.add_argument("--trash", action="store_true", help="browse trash instead of live sessions (Enter restores, Delete permanently removes)")
    p.add_argument("--purge-after", type=int, default=30, metavar="N", help="trash retention in days before auto-purge (default: 30)")
    p.add_argument("--max-pins", type=int, default=3, metavar="N", help="maximum pinned sessions (default: 3)")
    p.epilog = (
        "ccpick --new [GROUP|GROUP/SERVER|SERVER ...] [--only] [--pick] [--list-mcp] "
        "[--no-launch] [claude arguments]: start a new session in the current folder "
        "instead (see README)."
    )
    return p


NEW_FLAGS = {
    "--only": "only", "-Only": "only",
    "--pick": "pick", "-Pick": "pick",
    "--list-mcp": "list", "-List": "list",
    "--no-launch": "no_launch",
}


def split_new_args(tokens):
    """Parse ``--new`` mode tokens into (flags, words). Flags are ccpick's
    own; words are server selections or Claude Code arguments, decided
    later against the groups. Everything after ``--`` is a word."""
    flags, words, i = set(), [], 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            words += tokens[i + 1:]
            break
        if t == "--new":
            pass
        elif t in NEW_FLAGS:
            flags.add(NEW_FLAGS[t])
        else:
            words.append(t)
        i += 1
    return flags, words


def run_new(tokens):
    """``ccpick --new ...``: start a new session in the current folder."""
    flags, words = split_new_args(tokens)
    cwd = os.getcwd()
    try:
        cfg = mcp_config()
    except ConfigError as e:
        sys.stderr.write(f"error: {e}\n")
        return 2
    if cfg is None:
        if flags & {"only", "pick", "list"}:
            sys.stderr.write("error: --only, --pick and --list-mcp need CCPICK_CONFIG or CCPICK_MCP_DIR\n")
            return 2
        return launch(cwd, extra=words, no_launch="no_launch" in flags)
    groups = cfg.groups
    if "list" in flags:
        print(f"# {cfg.source}  (default: {', '.join(cfg.default) or 'none'})")
        for g, servers in groups:
            print(f"{g:<12} {', '.join(servers)}")
        return 0
    chosen, rest = resolve_tokens(groups, words)
    strict = "only" in flags
    if strict and not chosen:
        sys.stderr.write("error: --only needs at least one group or server: "
                         + ", ".join(g for g, _ in groups) + "\n")
        return 2
    selected = set(chosen) | (set() if strict else default_selection(groups, default=cfg.default))
    if "pick" in flags:
        state = load_mcp_state()
        if not chosen and not strict:
            selected, strict = remembered_selection(state, groups, cwd, cfg.default)
        try:
            res = run_fullscreen(mcp_panel, groups, selected, strict,
                                 f"new session in {cwd}",
                                 prelaunch=bool(cfg.prelaunch), default=cfg.default)
        except RuntimeError as e:
            sys.stderr.write(str(e) + "\n")
            return 2
        if res is None:
            sys.stderr.write("cancelled\n")
            return 130
        selected, strict = res
        remember_selection(state, cwd, selected, strict)
        save_mcp_state(state)
    return launch(cwd, None, groups, (selected, strict), rest,
                  no_launch="no_launch" in flags, config=cfg)


def make_on_pick(cfg, state):
    """The session list's launch callback. Without MCP groups it only
    records the action; with them it asks for servers (or reuses the
    folder's last choice for the quick action)."""
    groups = cfg.groups if cfg else None
    default = cfg.default if cfg else None
    prelaunch = bool(cfg and cfg.prelaunch)

    def on_pick(action, meta):
        plan = {"action": "new" if action == "new" else "resume", "meta": meta, "mcp": None}
        if not groups:
            return plan
        cwd = meta["cwd"]
        selected, strict = remembered_selection(state, groups, cwd, default)
        if action != "quick":
            heading = (f"new session in {cwd}" if action == "new"
                       else f'resume "{meta["title"]}"  in {cwd}')
            res = mcp_panel(groups, selected, strict, heading, prelaunch=prelaunch,
                            default=default)
            if res is None:
                return None
            selected, strict = res
            remember_selection(state, cwd, selected, strict)
            save_mcp_state(state)
        plan["mcp"] = (selected, strict)
        return plan

    return on_pick


def main(argv=None):
    reconfigure_streams()
    argv = sys.argv[1:] if argv is None else list(argv)
    head = argv[:argv.index("--")] if "--" in argv else argv
    if "--new" in head:
        return run_new(argv)
    args = build_parser().parse_args(argv)

    purged = purge_expired_trash(args.purge_after)
    if purged:
        sys.stderr.write(f"purged {purged} expired trash session(s)\n")

    if args.trash:
        metas = scan_trash()
        if not metas:
            sys.stderr.write(f"no trashed sessions found under {TRASH_DIR}\n")
            return 1
    else:
        metas = scan(refresh=args.refresh)
        if not metas:
            sys.stderr.write(f"no sessions found under {PROJECTS_DIR}\n")
            return 1

    if args.project:
        needle = args.project.lower()
        metas = [m for m in metas if m["cwd"] and needle in m["cwd"].lower()]

    metas = sort_metas(metas, args.sort)
    marks = Marks() if args.trash else load_marks()
    query = " ".join(args.query)

    # Non-interactive output: filter by query first, then apply the limit.
    if args.json or args.list:
        if query:
            metas = apply_filter(metas, query)
        if args.limit and args.limit > 0:
            metas = metas[: args.limit]
        show_markers = bool(marks.pins or marks.saved)
        if args.json:
            out = [
                dict(m, pinned=marks.is_pinned(m["sessionId"]),
                     saved=marks.is_saved(m["sessionId"]))
                for m in metas
            ]
            print(json.dumps(out, indent=2))
        else:
            print_list(metas, marks=marks, show_markers=show_markers)
        return 0

    # Interactive: filtering happens live inside the picker, so pass the full
    # candidate pool (never pre-truncated by --limit, which would hide matches).
    if not metas:
        sys.stderr.write("no sessions match the filter\n")
        return 1

    cfg = None
    on_pick = None
    if not args.trash:
        try:
            cfg = mcp_config()
        except ConfigError as e:
            sys.stderr.write(f"error: {e}\n")
            return 2
        on_pick = make_on_pick(cfg, load_mcp_state() if cfg and cfg.groups else None)
    try:
        chosen = interactive_select(
            metas, initial_query=query, sort_mode=args.sort, trash_mode=args.trash,
            marks=marks, max_pins=args.max_pins, on_pick=on_pick,
        )
    except RuntimeError as e:
        sys.stderr.write(str(e) + "\n")
        return 2
    if chosen is None:
        sys.stderr.write("cancelled\n")
        return 130
    if args.trash:
        return restore(chosen)
    meta = chosen["meta"]
    sid = meta["sessionId"] if chosen["action"] == "resume" else None
    return launch(meta["cwd"], sid, cfg.groups if cfg else None, chosen["mcp"],
                  no_launch=args.no_launch, config=cfg)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
