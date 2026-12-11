"""Unit tests for ccpick's pure, TTY-independent functions."""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ccpick

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False


class FuzzyScoreTests(unittest.TestCase):
    def test_exact_prefix_match(self):
        score, indices = ccpick.fuzzy_score("abc", "abc")
        self.assertEqual(indices, [0, 1, 2])

    def test_scattered_subsequence_match(self):
        score, indices = ccpick.fuzzy_score("cspkr", "claude-session-picker")
        self.assertEqual(indices, [0, 7, 15, 18, 20])

    def test_missing_character_returns_none(self):
        self.assertIsNone(ccpick.fuzzy_score("xyz", "claude-session-picker"))

    def test_out_of_order_returns_none(self):
        self.assertIsNone(ccpick.fuzzy_score("ba", "ab"))

    def test_case_insensitive(self):
        score, indices = ccpick.fuzzy_score("ABC", "xabcx")
        self.assertEqual(indices, [1, 2, 3])

    def test_contiguous_run_scores_better_than_scattered(self):
        contiguous = ccpick.fuzzy_score("ab", "xxabxx")
        scattered = ccpick.fuzzy_score("ab", "xaxbxx")
        self.assertLess(contiguous[0], scattered[0])

    def test_word_boundary_scores_better_than_mid_word(self):
        boundary = ccpick.fuzzy_score("s", "session")
        mid_word = ccpick.fuzzy_score("s", "xsession")
        self.assertLess(boundary[0], mid_word[0])

    def test_empty_token_matches_trivially(self):
        self.assertEqual(ccpick.fuzzy_score("", "anything"), (0, []))


class MatchFilterTests(unittest.TestCase):
    def _meta(self, title="", cwd="", branch="", prompt=""):
        return {"title": title, "cwd": cwd, "gitBranch": branch, "firstPrompt": prompt}

    def test_empty_query_matches_everything(self):
        self.assertEqual(ccpick.match("", self._meta(title="anything")), 0)

    def test_single_token_fuzzy_match(self):
        m = self._meta(title="claude-session-picker")
        self.assertIsNotNone(ccpick.match("cspkr", m))

    def test_no_match_returns_none(self):
        m = self._meta(title="claude-session-picker")
        self.assertIsNone(ccpick.match("xyz", m))

    def test_multi_token_and_semantics(self):
        m = self._meta(title="ccpick", cwd=r"C:\git\obsidian-wiki", branch="n8n-fix")
        self.assertIsNotNone(ccpick.match("obsidian n8n", m))

    def test_multi_token_all_must_match(self):
        m = self._meta(title="ccpick", cwd=r"C:\git\obsidian-wiki")
        self.assertIsNone(ccpick.match("obsidian n8n", m))

    def test_fuzzy_and_substring_combined(self):
        m = self._meta(title="claude-session-picker", cwd=r"C:\git\obsidian-wiki")
        self.assertIsNotNone(ccpick.match("cspkr obsidian", m))

    def test_fuzzy_token_and_missing_token_fails(self):
        m = self._meta(title="claude-session-picker", cwd=r"C:\git\obsidian-wiki")
        self.assertIsNone(ccpick.match("cspkr n8n", m))


class ClipTests(unittest.TestCase):
    def test_clip_no_truncation(self):
        self.assertEqual(ccpick.clip("abc", 10), "abc")

    def test_clip_truncates_with_ellipsis(self):
        self.assertEqual(ccpick.clip("abcdef", 4), "abc…")

    def test_clip_narrow_width_no_ellipsis(self):
        self.assertEqual(ccpick.clip("abcdef", 1), "a")


class HighlightTests(unittest.TestCase):
    def test_clip_prefix_no_truncation(self):
        chars, truncated = ccpick.clip_prefix("abc", 10)
        self.assertEqual(chars, ["a", "b", "c"])
        self.assertFalse(truncated)

    def test_clip_prefix_truncates(self):
        chars, truncated = ccpick.clip_prefix("abcdef", 4)
        self.assertEqual("".join(chars), "abc")
        self.assertTrue(truncated)

    def test_colorize_title_no_highlights(self):
        self.assertEqual(ccpick.colorize_title("abc", 10, set()), "abc")

    def test_colorize_title_highlights_chars(self):
        result = ccpick.colorize_title("abc", 10, {0, 2})
        expected = (
            ccpick.BOLD + ccpick.CYAN + "a" + ccpick.RESET
            + "b"
            + ccpick.BOLD + ccpick.CYAN + "c" + ccpick.RESET
        )
        self.assertEqual(result, expected)

    def test_title_highlights_returns_matched_indices(self):
        idxs = ccpick.title_highlights("cspkr", "claude-session-picker")
        self.assertEqual(idxs, {0, 7, 15, 18, 20})

    def test_title_highlights_empty_query(self):
        self.assertEqual(ccpick.title_highlights("", "anything"), set())


class TrashPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig_projects = ccpick.PROJECTS_DIR
        self.orig_trash = ccpick.TRASH_DIR
        ccpick.PROJECTS_DIR = os.path.join(self.tmp.name, "projects")
        ccpick.TRASH_DIR = os.path.join(self.tmp.name, "trash")
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        ccpick.PROJECTS_DIR = self.orig_projects
        ccpick.TRASH_DIR = self.orig_trash

    def test_trash_path_for_mirrors_structure(self):
        live = os.path.join(ccpick.PROJECTS_DIR, "encoded-proj", "sess1.jsonl")
        expected = os.path.join(ccpick.TRASH_DIR, "encoded-proj", "sess1.jsonl")
        self.assertEqual(ccpick.trash_path_for(live), expected)

    def test_round_trip(self):
        live = os.path.join(ccpick.PROJECTS_DIR, "encoded-proj", "sess1.jsonl")
        trashed = ccpick.trash_path_for(live)
        self.assertEqual(ccpick.live_path_for(trashed), live)

    def test_move_to_trash_and_restore(self):
        live_dir = os.path.join(ccpick.PROJECTS_DIR, "encoded-proj")
        os.makedirs(live_dir)
        live_path = os.path.join(live_dir, "sess1.jsonl")
        with open(live_path, "w", encoding="utf-8") as fh:
            fh.write('{"type": "user"}\n')

        trash_path = ccpick.move_to_trash(live_path)

        self.assertFalse(os.path.exists(live_path))
        self.assertTrue(os.path.exists(trash_path))

        restored_path = ccpick.restore_from_trash(trash_path)

        self.assertFalse(os.path.exists(trash_path))
        self.assertTrue(os.path.exists(restored_path))
        self.assertEqual(restored_path, live_path)


class PurgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig_trash = ccpick.TRASH_DIR
        ccpick.TRASH_DIR = os.path.join(self.tmp.name, "trash")
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        ccpick.TRASH_DIR = self.orig_trash

    def _make_trashed(self, name, age_days):
        d = os.path.join(ccpick.TRASH_DIR, "proj")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
        return path

    def test_purge_removes_only_expired(self):
        old_path = self._make_trashed("old.jsonl", age_days=40)
        new_path = self._make_trashed("new.jsonl", age_days=5)

        purged = ccpick.purge_expired_trash(retention_days=30)

        self.assertEqual(purged, 1)
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(new_path))

    def test_purge_empty_trash_dir(self):
        self.assertEqual(ccpick.purge_expired_trash(retention_days=30), 0)


class TrashScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig_trash = ccpick.TRASH_DIR
        ccpick.TRASH_DIR = os.path.join(self.tmp.name, "trash")
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        ccpick.TRASH_DIR = self.orig_trash

    def test_trash_session_files_empty_when_no_dir(self):
        self.assertEqual(ccpick.trash_session_files(), [])

    def test_trash_session_files_finds_nested_jsonl(self):
        d = os.path.join(ccpick.TRASH_DIR, "proj")
        os.makedirs(d)
        path = os.path.join(d, "sess1.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"type": "user"}\n')
        self.assertEqual(ccpick.trash_session_files(), [path])


class ProjectLabelTests(unittest.TestCase):
    def test_posix_style_path_uses_native_separator(self):
        expected = "giovanni" + os.sep + "project"
        self.assertEqual(ccpick.project_label("/home/giovanni/project"), expected)

    def test_windows_style_path_uses_native_separator(self):
        expected = "Giovanni" + os.sep + "project"
        self.assertEqual(ccpick.project_label(r"C:\Users\Giovanni\project"), expected)

    def test_single_component_path(self):
        self.assertEqual(ccpick.project_label("/home"), "home")

    def test_home_directory_returns_tilde(self):
        self.assertEqual(ccpick.project_label(ccpick.HOME), "~")

    def test_empty_cwd_returns_question_mark(self):
        self.assertEqual(ccpick.project_label(""), "?")
        self.assertEqual(ccpick.project_label(None), "?")


class MarksTests(unittest.TestCase):
    def test_pin_and_unpin(self):
        m = ccpick.Marks()
        self.assertEqual(m.toggle_pin("a", 3), "pinned")
        self.assertTrue(m.is_pinned("a"))
        self.assertEqual(m.toggle_pin("a", 3), "unpinned")
        self.assertFalse(m.is_pinned("a"))

    def test_pin_cap_refuses(self):
        m = ccpick.Marks(pins=["a", "b", "c"])
        self.assertEqual(m.toggle_pin("d", 3), "cap")
        self.assertFalse(m.is_pinned("d"))
        self.assertEqual(m.pins, ["a", "b", "c"])

    def test_pin_custom_cap(self):
        m = ccpick.Marks(pins=["a"])
        self.assertEqual(m.toggle_pin("b", 1), "cap")
        m2 = ccpick.Marks(pins=["a"])
        self.assertEqual(m2.toggle_pin("b", 5), "pinned")

    def test_pin_preserves_order(self):
        m = ccpick.Marks()
        m.toggle_pin("a", 3)
        m.toggle_pin("b", 3)
        self.assertEqual(m.pins, ["a", "b"])

    def test_pinning_saved_item_promotes_it(self):
        m = ccpick.Marks(saved=["a"])
        self.assertEqual(m.toggle_pin("a", 3), "pinned")
        self.assertTrue(m.is_pinned("a"))
        self.assertFalse(m.is_saved("a"))

    def test_save_and_unsave(self):
        m = ccpick.Marks()
        self.assertEqual(m.toggle_save("a"), "saved")
        self.assertTrue(m.is_saved("a"))
        self.assertEqual(m.toggle_save("a"), "unsaved")
        self.assertFalse(m.is_saved("a"))

    def test_saving_pinned_item_moves_it(self):
        m = ccpick.Marks(pins=["a"])
        self.assertEqual(m.toggle_save("a"), "saved")
        self.assertTrue(m.is_saved("a"))
        self.assertFalse(m.is_pinned("a"))

    def test_drop_removes_from_both(self):
        m = ccpick.Marks(pins=["a"], saved=["b"])
        self.assertTrue(m.drop("a"))
        self.assertTrue(m.drop("b"))
        self.assertFalse(m.drop("c"))
        self.assertEqual(m.pins, [])
        self.assertEqual(m.saved, [])


class MarksPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig = ccpick.MARKS_PATH
        ccpick.MARKS_PATH = os.path.join(self.tmp.name, "ccpick-marks.json")
        self.addCleanup(self._restore)

    def _restore(self):
        ccpick.MARKS_PATH = self.orig

    def test_missing_file_returns_empty(self):
        m = ccpick.load_marks()
        self.assertEqual(m.pins, [])
        self.assertEqual(m.saved, [])

    def test_round_trip(self):
        ccpick.save_marks(ccpick.Marks(pins=["a", "b"], saved=["c"]))
        m = ccpick.load_marks()
        self.assertEqual(m.pins, ["a", "b"])
        self.assertEqual(m.saved, ["c"])

    def test_malformed_file_returns_empty(self):
        with open(ccpick.MARKS_PATH, "w", encoding="utf-8") as fh:
            fh.write("not json{{{")
        self.assertEqual(ccpick.load_marks().pins, [])

    def test_wrong_version_returns_empty(self):
        with open(ccpick.MARKS_PATH, "w", encoding="utf-8") as fh:
            json.dump({"v": 999, "pins": ["a"], "saved": []}, fh)
        self.assertEqual(ccpick.load_marks().pins, [])


class GroupingTests(unittest.TestCase):
    def _meta(self, sid, title="t"):
        return {"sessionId": sid, "title": title, "cwd": "", "gitBranch": "",
                "firstPrompt": "", "summary": None, "lastTs": ""}

    def test_row_marker_glyphs(self):
        marks = ccpick.Marks(pins=["a"], saved=["b"])
        self.assertEqual(ccpick.display_width(ccpick.row_marker(marks, "a")), 2)
        self.assertEqual(ccpick.display_width(ccpick.row_marker(marks, "b")), 2)
        self.assertEqual(ccpick.row_marker(marks, "c"), "  ")
        self.assertTrue(ccpick.row_marker(marks, "a").startswith(ccpick.PIN_GLYPH))
        self.assertTrue(ccpick.row_marker(marks, "b").startswith(ccpick.SAVE_GLYPH))

    def test_partition_orders_and_excludes(self):
        metas = [self._meta("a"), self._meta("b"), self._meta("c"), self._meta("d")]
        marks = ccpick.Marks(pins=["c", "a"], saved=["d"])
        pinned, saved, others = ccpick.partition_marked(metas, marks)
        self.assertEqual([m["sessionId"] for m in pinned], ["c", "a"])  # pin order
        self.assertEqual([m["sessionId"] for m in saved], ["d"])
        self.assertEqual([m["sessionId"] for m in others], ["b"])

    def test_partition_skips_dangling_pin(self):
        metas = [self._meta("a")]
        marks = ccpick.Marks(pins=["a", "ghost"])
        pinned, saved, others = ccpick.partition_marked(metas, marks)
        self.assertEqual([m["sessionId"] for m in pinned], ["a"])
        self.assertEqual(others, [])

    def test_build_rows_flat(self):
        metas = [self._meta("a"), self._meta("b")]
        rows = ccpick.build_rows([], [], metas, grouped=False)
        self.assertTrue(all(r["kind"] == "session" for r in rows))
        self.assertEqual(len(rows), 2)

    def test_build_rows_grouped_has_headers(self):
        rows = ccpick.build_rows(
            [self._meta("a")], [self._meta("b")], [self._meta("c")], grouped=True
        )
        kinds = [(r["kind"], r.get("label")) for r in rows]
        self.assertEqual(kinds[0], ("header", "PINNED"))
        self.assertEqual(rows[1]["meta"]["sessionId"], "a")
        self.assertEqual(kinds[2], ("header", "SAVED FOR LATER"))
        self.assertEqual(kinds[4][0], "header")  # "── sessions ──"

    def test_build_rows_omits_empty_group(self):
        rows = ccpick.build_rows(
            [self._meta("a")], [], [self._meta("c")], grouped=True
        )
        labels = [r["label"] for r in rows if r["kind"] == "header"]
        self.assertNotIn("SAVED FOR LATER", labels)
        self.assertIn("PINNED", labels)

    def test_session_row_indices_skips_headers(self):
        rows = ccpick.build_rows(
            [self._meta("a")], [self._meta("b")], [], grouped=True
        )
        sel = ccpick.session_row_indices(rows)
        self.assertEqual([rows[i]["meta"]["sessionId"] for i in sel], ["a", "b"])
        self.assertTrue(all(rows[i]["kind"] == "session" for i in sel))


import io
import contextlib


class ListMarkerTests(unittest.TestCase):
    def _meta(self, sid, title="t"):
        return {"sessionId": sid, "title": title, "cwd": "/x/y",
                "gitBranch": "", "firstPrompt": "", "summary": None, "lastTs": ""}

    def test_print_list_no_markers_by_default(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ccpick.print_list([self._meta("a")])
        self.assertFalse(buf.getvalue().startswith("★"))
        self.assertFalse(buf.getvalue().startswith("◆"))

    def test_print_list_shows_pin_glyph(self):
        marks = ccpick.Marks(pins=["a"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ccpick.print_list([self._meta("a")], marks=marks, show_markers=True)
        self.assertTrue(buf.getvalue().startswith(ccpick.PIN_GLYPH))


class LauncherCommandTests(unittest.TestCase):
    def test_default_is_claude(self):
        cmd = ccpick.launcher_command({})
        self.assertEqual(len(cmd), 1)
        self.assertTrue(os.path.basename(cmd[0]).lower().startswith("claude"))

    def test_blank_value_falls_back_to_claude(self):
        cmd = ccpick.launcher_command({"CCPICK_LAUNCHER": "   "})
        self.assertTrue(os.path.basename(cmd[0]).lower().startswith("claude"))

    def test_wrapper_with_quoted_path(self):
        cmd = ccpick.launcher_command(
            {"CCPICK_LAUNCHER": 'pwsh -NoProfile -File "C:/Users/a b/.claude/mcp/bin/cc.ps1"'})
        self.assertEqual(cmd, ["pwsh", "-NoProfile", "-File", "C:/Users/a b/.claude/mcp/bin/cc.ps1"])



def _write_groups(d):
    files = {
        "core.json": {"mcpServers": {
            "web": {"type": "http", "url": "http://127.0.0.1:1/mcp"},
            "gh": {"type": "http", "url": "https://example.invalid/mcp"},
        }},
        "home.json": {"mcpServers": {
            "lights": {"command": "uvx", "args": ["lights"]},
            "logs": {"type": "http", "url": "https://logs.example.invalid/mcp"},
        }},
        "_off.json": {"mcpServers": {"hidden": {"command": "x"}}},
        "empty.json": {"mcpServers": {}},
    }
    for name, data in files.items():
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            json.dump(data, f)


class McpGroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _write_groups(self.tmp.name)
        self.groups = ccpick.load_groups(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_underscore_and_empty_files_skipped_default_first(self):
        self.assertEqual([g for g, _ in self.groups], ["core", "home"])

    def test_mcp_dir_needs_existing_folder(self):
        self.assertIsNone(ccpick.mcp_dir({}))
        self.assertIsNone(ccpick.mcp_dir({"CCPICK_MCP_DIR": os.path.join(self.tmp.name, "nope")}))
        self.assertEqual(ccpick.mcp_dir({"CCPICK_MCP_DIR": self.tmp.name}), self.tmp.name)

    def test_default_selection_is_core(self):
        self.assertEqual(ccpick.default_selection(self.groups, {}), {"core/web", "core/gh"})
        self.assertEqual(ccpick.default_selection(self.groups, {"CCPICK_MCP_DEFAULT": ""}), set())

    def test_resolve_tokens(self):
        chosen, rest = ccpick.resolve_tokens(self.groups, ["home", "core/gh", "lights", "-r", "--model", "opus"])
        self.assertEqual(chosen, ["home/lights", "home/logs", "core/gh", "home/lights"])
        self.assertEqual(rest, ["-r", "--model", "opus"])

    def test_unknown_group_server_pair_is_passed_through(self):
        chosen, rest = ccpick.resolve_tokens(self.groups, ["core/lights"])
        self.assertEqual((chosen, rest), ([], ["core/lights"]))

    def test_build_config_only_selected(self):
        cfg = ccpick.build_mcp_config(self.groups, {"core/gh", "home/lights"})
        self.assertEqual(list(cfg["mcpServers"]), ["gh", "lights"])
        self.assertEqual(cfg["mcpServers"]["lights"]["command"], "uvx")

    def test_local_port(self):
        self.assertEqual(ccpick.local_port({"url": "http://127.0.0.1:1/mcp"}), ("127.0.0.1", 1))
        self.assertIsNone(ccpick.local_port({"url": "https://example.invalid/mcp"}))
        self.assertIsNone(ccpick.local_port({"command": "uvx"}))

    def test_summary(self):
        self.assertEqual(ccpick.mcp_summary(self.groups, {"core/web", "core/gh", "home/logs"}, False),
                         "core, home/logs")
        self.assertEqual(ccpick.mcp_summary(self.groups, set(), True), "none (strict)")


class McpStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _write_groups(self.tmp.name)
        self.groups = ccpick.load_groups(self.tmp.name)
        self.path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_unknown_folder_gets_defaults(self):
        state = ccpick.load_mcp_state(self.path)
        sel, strict = ccpick.remembered_selection(state, self.groups, self.tmp.name)
        self.assertEqual((sel, strict), ({"core/web", "core/gh"}, False))

    def test_round_trip_drops_vanished_servers(self):
        state = ccpick.load_mcp_state(self.path)
        ccpick.remember_selection(state, self.tmp.name, {"home/logs", "gone/x"}, True)
        ccpick.save_mcp_state(state, self.path)
        again = ccpick.load_mcp_state(self.path)
        sel, strict = ccpick.remembered_selection(again, self.groups, self.tmp.name)
        self.assertEqual((sel, strict), ({"home/logs"}, True))

    def test_corrupt_state_starts_empty(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(ccpick.load_mcp_state(self.path)["folders"], {})


class EnvFileTests(unittest.TestCase):
    def test_parse(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.env")
            with open(p, "w", encoding="utf-8") as f:
                f.write("# comment\n\nA=1\nB = x=y\nnoequals\n")
            self.assertEqual(ccpick.load_env_file(p), {"A": "1", "B": " x=y"})


class NewArgsTests(unittest.TestCase):
    def test_flags_and_words(self):
        flags, words = ccpick.split_new_args(["--new", "home", "-Only", "-r", "--", "--pick"])
        self.assertEqual(flags, {"only"})
        self.assertEqual(words, ["home", "-r", "--pick"])

    def test_powershell_spellings(self):
        flags, _ = ccpick.split_new_args(["-Pick", "-List", "--no-launch"])
        self.assertEqual(flags, {"pick", "list", "no_launch"})


class McpPanelTests(unittest.TestCase):
    """Drive the panel with a scripted key sequence; no TTY needed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _write_groups(self.tmp.name)
        self.groups = ccpick.load_groups(self.tmp.name)
        self._saved = (ccpick.read_key, ccpick._write, ccpick.port_open)
        ccpick._write = lambda s: None
        ccpick.port_open = lambda *a, **k: False

    def tearDown(self):
        ccpick.read_key, ccpick._write, ccpick.port_open = self._saved
        self.tmp.cleanup()

    def run_keys(self, keys, selected=None, strict=False):
        it = iter(keys)
        ccpick.read_key = lambda: next(it)
        sel = ccpick.default_selection(self.groups) if selected is None else selected
        return ccpick.mcp_panel(self.groups, sel, strict, "test")

    def test_enter_keeps_selection(self):
        self.assertEqual(self.run_keys([ccpick.K_ENTER]), ({"core/web", "core/gh"}, False))

    def test_esc_backs_out(self):
        self.assertIsNone(self.run_keys([ccpick.K_ESC]))

    def test_space_on_group_toggles_whole_group(self):
        sel, _ = self.run_keys([ccpick.K_DOWN, " ", ccpick.K_ENTER])
        self.assertEqual(sel, {"core/web", "core/gh", "home/lights", "home/logs"})

    def test_expand_and_toggle_one_server(self):
        # core expanded: rows are core, web, gh, home; untick gh
        sel, _ = self.run_keys([ccpick.K_RIGHT, ccpick.K_DOWN, ccpick.K_DOWN, " ", ccpick.K_ENTER])
        self.assertEqual(sel, {"core/web"})

    def test_left_on_server_collapses_to_group(self):
        sel, _ = self.run_keys([ccpick.K_RIGHT, ccpick.K_DOWN, ccpick.K_LEFT, " ", ccpick.K_ENTER])
        self.assertEqual(sel, set())

    def test_all_none_default_strict(self):
        self.assertEqual(self.run_keys(["0", ccpick.K_ENTER]), (set(), False))
        self.assertEqual(len(self.run_keys(["a", ccpick.K_ENTER])[0]), 4)
        self.assertEqual(self.run_keys(["s", ccpick.K_ENTER])[1], True)
        self.assertEqual(self.run_keys(["d", ccpick.K_ENTER], selected=set(), strict=True),
                         ({"core/web", "core/gh"}, False))


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _write_groups(self.tmp.name)
        self.groups = ccpick.load_groups(self.tmp.name)
        self._saved = (ccpick.MCP_LAUNCH_DIR, ccpick.subprocess.run)
        ccpick.MCP_LAUNCH_DIR = os.path.join(self.tmp.name, "launch")
        self.calls = []

        class R:
            returncode = 0

        def fake_run(cmd, **kw):
            self.calls.append((cmd, kw))
            if "--mcp-config" in cmd:
                with open(cmd[cmd.index("--mcp-config") + 1], encoding="utf-8") as f:
                    self.config = json.load(f)
            return R()

        ccpick.subprocess.run = fake_run

    def tearDown(self):
        ccpick.MCP_LAUNCH_DIR, ccpick.subprocess.run = self._saved
        self.tmp.cleanup()

    def test_new_session_with_servers_and_secrets(self):
        secrets = os.path.join(self.tmp.name, "s.env")
        with open(secrets, "w") as f:
            f.write("TOKEN_X=abc\n")
        os.environ["CCPICK_SECRETS"] = secrets
        try:
            rc = ccpick.launch(self.tmp.name, None, self.groups, ({"home/lights"}, True), ["-r"])
        finally:
            del os.environ["CCPICK_SECRETS"]
        self.assertEqual(rc, 0)
        cmd, kw = self.calls[-1]
        self.assertNotIn("--resume", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[-1], "-r")
        self.assertEqual(kw["env"]["TOKEN_X"], "abc")
        self.assertEqual(list(self.config["mcpServers"]), ["lights"])
        self.assertEqual(os.listdir(ccpick.MCP_LAUNCH_DIR), [])  # config removed after exit

    def test_prelaunch_only_for_local_http(self):
        os.environ["CCPICK_PRELAUNCH"] = "prelaunch-cmd --quiet"
        try:
            ccpick.launch(self.tmp.name, "sid", self.groups, ({"home/lights"}, False))
            self.assertEqual(len(self.calls), 1)
            ccpick.launch(self.tmp.name, "sid", self.groups, ({"core/web"}, False))
            self.assertEqual(self.calls[1][0], ["prelaunch-cmd", "--quiet"])
            self.assertIn("--resume", self.calls[2][0])
        finally:
            del os.environ["CCPICK_PRELAUNCH"]

    def test_plain_resume_has_no_mcp_args(self):
        ccpick.launch(self.tmp.name, "sid")
        cmd, kw = self.calls[-1]
        self.assertEqual(cmd[-2:], ["--resume", "sid"])
        self.assertNotIn("--mcp-config", cmd)
        self.assertIsNone(kw["env"])


YAML_SAMPLE = """\
# comment lines are fine
default: [work]
secrets: ~/s.env
prelaunch: start-shared --quiet
groups:
  work:
    gh:
      type: http
      url: https://example.invalid/mcp
      headers:
        Authorization: "Bearer ${GH_TOKEN}"
  core:
    web: {type: http, url: "http://127.0.0.1:1/mcp"}
  empty:
off:
  hidden: {command: x}
"""


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class YamlConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ccpick.yaml")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(YAML_SAMPLE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_groups_in_file_order_off_and_empty_skipped(self):
        cfg = ccpick.load_yaml_config(self.path, {})
        self.assertEqual([g for g, _ in cfg.groups], ["work", "core"])
        self.assertEqual(cfg.groups[0][1]["gh"]["headers"]["Authorization"], "Bearer ${GH_TOKEN}")

    def test_settings(self):
        cfg = ccpick.load_yaml_config(self.path, {})
        self.assertEqual(cfg.default, ["work"])
        self.assertEqual(cfg.secrets, os.path.expanduser("~/s.env"))
        self.assertEqual(cfg.prelaunch, "start-shared --quiet")
        self.assertEqual(ccpick.default_selection(cfg.groups, default=cfg.default), {"work/gh"})

    def test_env_overrides_file(self):
        cfg = ccpick.load_yaml_config(self.path, {"CCPICK_MCP_DEFAULT": "core,work",
                                                  "CCPICK_PRELAUNCH": "other"})
        self.assertEqual(cfg.default, ["core", "work"])
        self.assertEqual(cfg.prelaunch, "other")

    def test_config_wins_over_dir(self):
        _write_groups(self.tmp.name)
        cfg = ccpick.mcp_config({"CCPICK_CONFIG": self.path, "CCPICK_MCP_DIR": self.tmp.name})
        self.assertEqual(cfg.source, self.path)
        cfg = ccpick.mcp_config({"CCPICK_MCP_DIR": self.tmp.name})
        self.assertEqual([g for g, _ in cfg.groups], ["core", "home"])
        self.assertIsNone(ccpick.mcp_config({}))

    def test_bad_files_raise_config_error(self):
        cases = ["groups: [a, b]\n", "groups:\n  core: [x]\n", "groups:\n  core:\n    x: 3\n",
                 "- just\n- a list\n", "groups: {core: {x: {a: 1}}\n"]
        for text in cases:
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(text)
            with self.assertRaises(ccpick.ConfigError, msg=text):
                ccpick.load_yaml_config(self.path, {})

    def test_missing_file_is_config_error(self):
        with self.assertRaises(ccpick.ConfigError):
            ccpick.load_yaml_config(os.path.join(self.tmp.name, "nope.yaml"), {})


class YamlMissingTests(unittest.TestCase):
    def test_without_pyyaml_explains(self):
        saved = sys.modules.get("yaml")
        sys.modules["yaml"] = None  # import yaml now raises ImportError
        try:
            with self.assertRaises(ccpick.ConfigError) as cm:
                ccpick.load_yaml_config("x.yaml", {})
            self.assertIn("PyYAML", str(cm.exception))
        finally:
            if saved is None:
                del sys.modules["yaml"]
            else:
                sys.modules["yaml"] = saved


class ConfigLaunchTests(unittest.TestCase):
    def test_launch_uses_config_secrets_and_prelaunch(self):
        with tempfile.TemporaryDirectory() as d:
            secrets = os.path.join(d, "s.env")
            with open(secrets, "w") as f:
                f.write("TOK=1\n")
            groups = [("core", {"web": {"type": "http", "url": "http://127.0.0.1:1/mcp"}})]
            cfg = ccpick.McpConfig(groups, ["core"], secrets, "pre-cmd -q", "test")
            calls = []

            class R:
                returncode = 0

            saved = (ccpick.subprocess.run, ccpick.MCP_LAUNCH_DIR)
            ccpick.subprocess.run = lambda cmd, **kw: calls.append((cmd, kw)) or R()
            ccpick.MCP_LAUNCH_DIR = os.path.join(d, "launch")
            try:
                ccpick.launch(d, None, groups, ({"core/web"}, False), config=cfg)
            finally:
                ccpick.subprocess.run, ccpick.MCP_LAUNCH_DIR = saved
            self.assertEqual(calls[0][0], ["pre-cmd", "-q"])
            self.assertEqual(calls[1][1]["env"]["TOK"], "1")


class FolderPromptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        for d in ("alpha", "alpine", "beta", ".hid"):
            os.mkdir(os.path.join(self.root, d))
        open(os.path.join(self.root, "file.txt"), "w").close()
        self._saved = (ccpick.read_key, ccpick._write)
        ccpick._write = lambda s: None

    def tearDown(self):
        ccpick.read_key, ccpick._write = self._saved
        self.tmp.cleanup()

    def p(self, frag):
        return os.path.join(self.root, frag)

    def test_complete_common_prefix(self):
        self.assertEqual(ccpick.complete_path(self.p("al")), self.p("alp"))

    def test_complete_unique_adds_separator(self):
        self.assertEqual(ccpick.complete_path(self.p("alph")), self.p("alpha") + os.sep)

    def test_complete_no_match_unchanged(self):
        self.assertEqual(ccpick.complete_path(self.p("zz")), self.p("zz"))

    def test_complete_ignores_files(self):
        self.assertEqual(ccpick.complete_path(self.p("fi")), self.p("fi"))

    def test_complete_hidden_only_with_dot(self):
        self.assertEqual(ccpick.complete_path(self.p(".")), self.p(".hid") + os.sep)
        self.assertEqual(ccpick.complete_path(self.root + os.sep), self.root + os.sep)

    def test_complete_unreadable_dir_unchanged(self):
        t = self.p("nope") + os.sep + "x"
        self.assertEqual(ccpick.complete_path(t), t)

    def test_resolve_folder(self):
        self.assertEqual(ccpick.resolve_folder("sub", self.root), os.path.join(self.root, "sub"))
        self.assertEqual(ccpick.resolve_folder(" ~ ", self.root), os.path.expanduser("~"))
        self.assertEqual(ccpick.resolve_folder(self.p("beta") + os.sep, "/x"), self.p("beta"))

    def test_path_prompt_edit_and_accept(self):
        it = iter(["x", ccpick.K_BS, "a", ccpick.K_ENTER])
        ccpick.read_key = lambda: next(it)
        self.assertEqual(ccpick.path_prompt("/p/", 80), "/p/a")

    def test_path_prompt_tab_completes(self):
        it = iter([ccpick.K_TAB, ccpick.K_ENTER])
        ccpick.read_key = lambda: next(it)
        self.assertEqual(ccpick.path_prompt(self.p("be"), 80), self.p("beta") + os.sep)

    def test_path_prompt_esc(self):
        ccpick.read_key = lambda: ccpick.K_ESC
        self.assertIsNone(ccpick.path_prompt("/p/", 80))


class _NoRaw:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class FolderKeyTests(unittest.TestCase):
    """`.` then `c` / `f` in the session list, driven by scripted keys."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.mkdir(os.path.join(self.root, "there"))
        open(os.path.join(self.root, "afile"), "w").close()
        self._saved = (ccpick.read_key, ccpick._write, ccpick._RawInput,
                       ccpick.enable_vt_windows, sys.stdin, sys.stdout)
        ccpick._write = lambda s: None
        ccpick._RawInput = _NoRaw
        ccpick.enable_vt_windows = lambda: None
        tty_in, tty_out = io.StringIO(), io.StringIO()
        tty_in.isatty = tty_out.isatty = lambda: True
        sys.stdin, sys.stdout = tty_in, tty_out
        self.calls = []
        self.meta = {"sessionId": "s1", "cwd": "/elsewhere", "title": "t", "lastTs": "",
                     "firstPrompt": "", "summary": "", "gitBranch": "", "path": "x"}

    def tearDown(self):
        (ccpick.read_key, ccpick._write, ccpick._RawInput,
         ccpick.enable_vt_windows, sys.stdin, sys.stdout) = self._saved
        self.tmp.cleanup()

    def on_pick(self, action, meta):
        self.calls.append((action, meta))
        return "ok"

    def run_keys(self, keys, query="zzz"):
        it = iter(keys)
        ccpick.read_key = lambda: next(it)
        return ccpick.interactive_select([self.meta], initial_query=query, on_pick=self.on_pick)

    def typed(self, path):
        # Clear the prefilled current folder, then type ``path``.
        return [ccpick.K_BS] * (len(os.getcwd()) + 1) + list(path) + [ccpick.K_ENTER]

    def test_current_folder_with_no_matches(self):
        self.assertEqual(self.run_keys([".", "c"]), "ok")
        self.assertEqual(self.calls, [("new", ccpick.new_meta(os.getcwd()))])

    def test_other_folder(self):
        there = os.path.join(self.root, "there")
        self.assertEqual(self.run_keys([".", "f"] + self.typed(there)), "ok")
        self.assertEqual(self.calls[0][1]["cwd"], there)

    def test_missing_folder_declined(self):
        new = os.path.join(self.root, "new", "deep")
        self.assertIsNone(self.run_keys([".", "f"] + self.typed(new) + ["n", ccpick.K_ESC]))
        self.assertFalse(os.path.exists(new))
        self.assertEqual(self.calls, [])

    def test_missing_folder_created(self):
        new = os.path.join(self.root, "new", "deep")
        self.assertEqual(self.run_keys([".", "f"] + self.typed(new) + ["y"]), "ok")
        self.assertTrue(os.path.isdir(new))
        self.assertEqual(self.calls[0][1]["cwd"], new)

    def test_file_is_refused(self):
        f = os.path.join(self.root, "afile")
        self.assertIsNone(self.run_keys([".", "f"] + self.typed(f) + [ccpick.K_ESC]))
        self.assertEqual(self.calls, [])

    def test_prompt_esc_returns_to_list(self):
        self.assertIsNone(self.run_keys([".", "f", ccpick.K_ESC, ccpick.K_ESC]))
        self.assertEqual(self.calls, [])

    def test_trash_mode_ignores_keys(self):
        it = iter([".", "c", ccpick.K_ESC])
        ccpick.read_key = lambda: next(it)
        self.assertIsNone(ccpick.interactive_select([self.meta], initial_query="zzz", trash_mode=True))


if __name__ == "__main__":
    unittest.main()
