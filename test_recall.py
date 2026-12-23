import io
import json
import os
import pty
import re
import select
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import recall
from recall_core import indexing
from recall_core.context_creation import SOURCE_MAX_EVIDENCE_CHARS
from recall_core.context_policy import sections
from recall_core.graph import build_graph, extract_entities, render_graph


class ReleaseManifestTests(unittest.TestCase):
    def test_package_versions_stay_synchronized(self):
        package_version = json.loads(Path("package.json").read_text(encoding="utf-8"))["version"]
        pyproject_text = Path("pyproject.toml").read_text(encoding="utf-8")
        pyproject_match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, re.M)

        self.assertIsNotNone(pyproject_match)
        self.assertEqual(package_version, pyproject_match.group(1))


class TranscriptEncodingTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "session.jsonl"
        self.source = recall.PiSource(Path(self.tempdir.name))
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        recall.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tempdir.cleanup()

    def _index(self, row=None):
        return indexing._reindex_file(self.conn, self.source, self.path, row, False)

    def test_surrogates_are_repaired_at_the_database_boundary(self):
        records = [
            r'{"type":"session","cwd":"/tmp/bad\ud83d-project"}',
            r'{"type":"message","message":{"role":"user","content":"high \ud83d end"}}',
            r'{"type":"message","message":{"role":"user","content":"low \ude00 end"}}',
            r'{"type":"message","message":{"role":"user","content":"pair \ud83d\ude00 end"}}',
            r'{"type":"message","message":{"role":"user","content":"normal café"}}',
            r'{"type":"message","message":{"role":"user","content":"after malformed text"}}',
        ]
        self.path.write_text("\n".join(records) + "\n", encoding="utf-8")

        self.assertEqual(self._index(), 5)
        rows = self.conn.execute(
            "SELECT project,text FROM messages ORDER BY line_no"
        ).fetchall()

        self.assertEqual(rows[0]["project"], "/tmp/bad\ufffd-project")
        self.assertEqual([row["text"] for row in rows], [
            "high \ufffd end", "low \ufffd end", "pair 😀 end", "normal café",
            "after malformed text",
        ])

    def test_valid_manual_surrogate_pair_is_combined(self):
        self.assertEqual(indexing._sanitize_db_text("\ud83d\ude00"), "😀")

    def test_malformed_utf8_preserves_raw_incremental_offset(self):
        first = b'{"type":"message","message":{"role":"user","content":"bad \xff byte"}}\n'
        partial = b'{"type":"message","message":{"role":"user","content":"sec'
        self.path.write_bytes(first + partial)

        self.assertEqual(self._index(), 1)
        file_row = self.conn.execute(
            "SELECT * FROM files WHERE path=?", (str(self.path),)
        ).fetchone()
        self.assertEqual(file_row["byte_offset"], len(first))
        self.assertEqual(file_row["lines"], 1)

        with self.path.open("ab") as stream:
            stream.write(b'ond"}}\n')
        self.assertEqual(self._index(file_row), 1)

        rows = self.conn.execute(
            "SELECT line_no,text FROM messages ORDER BY line_no"
        ).fetchall()
        self.assertEqual([(row["line_no"], row["text"]) for row in rows], [
            (0, "bad \ufffd byte"), (1, "second"),
        ])

    def test_utf8_bom_does_not_hide_first_record(self):
        payload = (
            b'\xef\xbb\xbf{"type":"session","cwd":"/tmp/bom-project"}\n'
            b'{"type":"message","message":{"role":"user","content":"visible"}}\n'
        )
        self.path.write_bytes(payload)

        self.assertEqual(self._index(), 1)
        row = self.conn.execute("SELECT project,text FROM messages").fetchone()
        self.assertEqual(dict(row), {"project": "/tmp/bom-project", "text": "visible"})

    def test_embedded_nul_is_replaced_and_text_remains_searchable(self):
        self.path.write_text(
            r'{"type":"message","message":{"role":"user","content":"before\u0000after"}}' + "\n",
            encoding="utf-8",
        )

        self.assertEqual(self._index(), 1)
        text = self.conn.execute("SELECT text FROM messages").fetchone()[0]
        hits = self.conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'before AND after'"
        ).fetchone()[0]
        self.assertEqual(text, "before\ufffdafter")
        self.assertNotIn("\x00", text)
        self.assertEqual(hits, 1)

    def test_same_size_rewrite_triggers_full_replacement(self):
        # Same byte length, different content, newer mtime. The stored size is
        # identical, so this must not be treated as an append (which would leave
        # the stale message and seek past the real content).
        self.path.write_text(
            '{"type":"message","message":{"role":"user","content":"AAAA"}}\n',
            encoding="utf-8",
        )
        self.assertEqual(self._index(), 1)

        self.path.write_text(
            '{"type":"message","message":{"role":"user","content":"BBBB"}}\n',
            encoding="utf-8",
        )
        st = self.path.stat()
        os.utime(self.path, (st.st_atime, st.st_mtime + 10))
        row = self.conn.execute("SELECT * FROM files WHERE source='pi'").fetchone()

        self.assertEqual(self._index(row=row), 1)
        texts = [r["text"] for r in self.conn.execute("SELECT text FROM messages")]
        self.assertEqual(texts, ["BBBB"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

    def test_existing_nul_rows_are_repaired_in_place_without_rebuild(self):
        # Simulate pre-fix data already stored: a row with an embedded NUL that
        # old code persisted. The fix must repair it in place (no --full needed),
        # preserving the rowid so any chunk/embedding references stay valid.
        self.conn.execute(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("/sess/1.jsonl", "ses", "pi", None, "user", "user", "", 0, 1,
             "bad\x00word", "bad\x00word"),
        )
        message_id = self.conn.execute("SELECT id FROM messages").fetchone()[0]
        self.conn.commit()

        self.assertEqual(recall.index(self.conn, source=self.source, quiet=True), 0)

        row = self.conn.execute("SELECT id,text,nl_text FROM messages").fetchone()
        self.assertEqual(row["id"], message_id)  # rowid preserved
        self.assertEqual(row["text"], "bad\ufffdword")
        self.assertEqual(row["nl_text"], "bad\ufffdword")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'bad AND word'"
        ).fetchone()[0], 1)
        marker = self.conn.execute(
            "SELECT value FROM index_meta WHERE key='text-normalization:pi'"
        ).fetchone()[0]
        self.assertEqual(marker, indexing.TEXT_NORMALIZATION_VERSION)

        # A second run must be a no-op (marker set, nothing re-repaired).
        self.assertEqual(recall.index(self.conn, source=self.source, quiet=True), 0)


class KnowledgeGraphTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        recall.init_db(self.conn)
        rows = [
            ("/a", "s1", "pi", "/work/alpha", "user", "user", "2026-01-01", 10, 1,
             "React works with SQLite in recall_core/graph.py",
             "React works with SQLite in recall_core/graph.py"),
            ("/a", "s1", "pi", "/work/alpha", "assistant", "assistant", "2026-01-02", 20, 2,
             "React, SQLite, and recall_core/graph.py again",
             "React, SQLite, and recall_core/graph.py again"),
            ("/b", "s2", "codex", "/work/beta", "user", "user", "2026-02-01", 30, 1,
             "OpenAI.com discusses #Space", "OpenAI.com discusses #Space"),
        ]
        self.conn.executemany(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)

    def test_entity_extraction_prefers_precise_token_classes(self):
        entities = extract_entities("React and recall_core/graph.py #Space @viggy28 gh-123 OpenAI.com")
        by_id = {entity["id"]: entity for entity in entities}

        self.assertEqual(by_id["react"]["type"], "technology")
        self.assertEqual(by_id["recall_core/graph.py"]["type"], "file")
        self.assertEqual(by_id["space"]["type"], "topic")
        self.assertEqual(by_id["viggy28"]["type"], "person")
        self.assertEqual(by_id["gh123"]["type"], "reference")
        self.assertEqual(by_id["openai"]["type"], "organization")

    def test_numeric_hashtags_are_references_not_topics(self):
        types = {entity["id"]: entity["type"] for entity in extract_entities("#53 and #Space")}

        self.assertEqual(types["53"], "reference")
        self.assertEqual(types["space"], "topic")

    def test_at_mentions_distinguish_people_from_packages_and_decorators(self):
        entities = extract_entities("@viggy28 thanked @anthropic/sdk and used @param and @README.md and @github")
        by_id = {entity["id"]: entity for entity in entities}

        self.assertEqual(by_id["viggy28"]["type"], "person")
        self.assertEqual(by_id["anthropic"]["type"], "organization")
        self.assertEqual(by_id["readme.md"]["type"], "file")
        self.assertEqual(by_id["github"]["type"], "technology")
        self.assertNotIn("param", by_id)

    def test_hex_colors_and_list_markers_are_not_topics(self):
        types = {entity["id"]: entity["type"] for entity in extract_entities("#0a0a0a #fff #1. #Space #DatabaseEngineering")}

        self.assertNotIn("0a0a0a", types)
        self.assertNotIn("fff", types)
        self.assertEqual(types["1"], "reference")
        self.assertEqual(types["space"], "topic")
        self.assertEqual(types["databaseengineering"], "topic")

    def test_capitalized_prose_words_are_not_entities(self):
        self.assertEqual(extract_entities("Add the Files to Documents and Keep Best practices"), [])

    def test_graph_has_weighted_edges_and_source_references(self):
        graph = build_graph(self.conn)
        edge = next(edge for edge in graph["edges"]
                    if {edge["source"], edge["target"]} == {"react", "sqlite"})
        node = next(node for node in graph["nodes"] if node["id"] == "react")

        self.assertEqual(edge["weight"], 2)
        self.assertEqual(node["mentions"], 2)
        self.assertEqual(node["references"][0]["session_id"], "s1")
        self.assertEqual(node["references"][0]["line_no"], 1)

    def test_graph_filters_and_limits_entities(self):
        graph = build_graph(self.conn, source="codex", entity_type="organization", max_nodes=1)

        self.assertEqual([node["id"] for node in graph["nodes"]], ["openai"])
        self.assertEqual(graph["edges"], [])

    def test_dot_output_is_a_usable_undirected_graph(self):
        output = render_graph(build_graph(self.conn, min_edge_weight=2), "dot")

        self.assertIn("graph recall {", output)
        self.assertIn('"react" -- "sqlite" [weight=2', output)

    def test_html_output_is_a_self_contained_explorer(self):
        output = render_graph(build_graph(self.conn), "html")

        self.assertIn("<!doctype html>", output)
        self.assertIn("<svg", output)
        self.assertIn("Recall graph", output)
        self.assertIn('"react"', output)   # embedded graph data
        self.assertNotIn("<script src", output)   # no external/CDN dependency

    def test_ner_is_optional_and_reports_missing_dependency(self):
        try:
            import spacy  # noqa: F401
        except ImportError:
            pass
        else:
            self.skipTest("spaCy is installed")

        from recall_core.graph import NerUnavailable, _ner_dependency_error

        self.assertIn("spacy", _ner_dependency_error())
        with self.assertRaises(NerUnavailable):
            build_graph(self.conn, ner=True)


class TuiPresentationTests(unittest.TestCase):
    def test_search_modes_use_plain_language_labels(self):
        self.assertEqual(recall._tui_mode_label("fuzzy"), "all words")
        self.assertEqual(recall._tui_mode_label("regex"), "exact pattern")
        self.assertEqual(recall._tui_mode_label("semantic"), "meaning")

    def test_search_results_reserve_a_row_for_the_matching_excerpt(self):
        self.assertEqual(recall._tui_rows_per_result(home=False), 3)
        self.assertEqual(recall._tui_rows_per_result(home=True), 2)

    def test_long_identity_text_is_bounded(self):
        lines = recall._bounded_lines("word " * 100, width=24, max_lines=2)

        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith("…"))
        self.assertTrue(all(len(line) <= 24 for line in lines))

    def test_match_preview_wraps_and_rehighlights_query(self):
        marked = f"Before {recall.HL[0]}merge{recall.HL[1]} after " + "context " * 20

        lines = recall._preview_lines(marked, "merge", "fuzzy", width=32, max_lines=4)

        self.assertGreater(len(lines), 1)
        self.assertLessEqual(len(lines), 4)
        self.assertIn(recall.HL[0] + "merge" + recall.HL[1], " ".join(lines))
        self.assertTrue(all(len(line.replace(recall.HL[0], "").replace(recall.HL[1], "")) <= 32
                            for line in lines))

    def test_tui_clipping_counts_wide_characters_as_two_cells(self):
        self.assertEqual(recall._tui_cell_width("ab〉c"), 5)
        self.assertEqual(recall._tui_clip_cells("ab〉c", 4), "ab〉")
        self.assertEqual(recall._tui_clip_cells("ab〉c", 3), "ab")

    def test_detail_pane_reserves_the_terminal_last_column(self):
        list_width, detail_x, detail_width = recall._tui_split_widths(200)

        self.assertEqual(list_width, 58)
        self.assertEqual(detail_x, 60)
        self.assertEqual(detail_x + detail_width, 199)


class SemanticCliStartupTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        recall.init_db(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_semantic_search_does_not_build_embeddings_during_invocation(self):
        with mock.patch.object(recall, "connect", return_value=self.conn), \
                mock.patch.object(recall, "index_all") as index_all, \
                mock.patch.object(recall, "build_embeddings") as build_embeddings, \
                mock.patch.object(recall, "search_semantic", return_value=[]), \
                mock.patch.object(recall, "render"):
            recall.main(["search", "startup latency", "--semantic"])

        index_all.assert_called_once_with(self.conn, quiet=True)
        build_embeddings.assert_not_called()

    def test_semantic_tui_does_not_build_embeddings_during_invocation(self):
        self.conn.execute(
            "INSERT INTO chunks(message_id,session_id,ord,text) VALUES(?,?,?,?)",
            (1, "session", 0, "startup latency"),
        )
        chunk_id = self.conn.execute("SELECT id FROM chunks").fetchone()[0]
        self.conn.execute("INSERT INTO embeddings(chunk_id,vec) VALUES(?,?)", (chunk_id, b"vector"))
        self.conn.commit()

        with mock.patch.object(recall, "connect", return_value=self.conn), \
                mock.patch.object(recall, "index_all") as index_all, \
                mock.patch.object(recall, "build_embeddings") as build_embeddings, \
                mock.patch.object(recall, "_semantic_dependency_error", return_value=None), \
                mock.patch.object(recall, "tui") as tui:
            recall.main(["tui", "--semantic"])

        index_all.assert_called_once_with(self.conn, quiet=True)
        build_embeddings.assert_not_called()
        tui.assert_called_once()

    def test_semantic_tui_fails_when_embeddings_are_absent(self):
        stderr = io.StringIO()
        with mock.patch.object(recall, "connect", return_value=self.conn), \
                mock.patch.object(recall, "index_all"), \
                mock.patch.object(recall, "build_embeddings") as build_embeddings, \
                mock.patch.object(recall, "tui") as tui, redirect_stderr(stderr), \
                self.assertRaisesRegex(SystemExit, "1"):
            recall.main(["tui", "--semantic"])

        self.assertIn("no embeddings yet", stderr.getvalue())
        self.assertIn("recall index -s", stderr.getvalue())
        build_embeddings.assert_not_called()
        tui.assert_not_called()


class SessionScopedFuzzySearchTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        recall.init_db(self.conn)
        rows = [
            ("/same", "same-message", "pi", "/tmp", "user", "user", "2026-01-01", 1, 1,
             "merge atlantis checkpoint together", "merge atlantis checkpoint together"),
            ("/split", "split-session", "pi", "/tmp", "user", "user", "2026-01-02", 2, 1,
             "merge workflow", "merge workflow"),
            ("/split", "split-session", "pi", "/tmp", "assistant", "assistant", "2026-01-02", 3, 2,
             "atlantis deployment", "atlantis deployment"),
            ("/split", "split-session", "pi", "/tmp", "user", "user", "2026-01-02", 4, 3,
             "checkpoint row", "checkpoint row"),
            ("/partial", "partial-session", "pi", "/tmp", "user", "user", "2026-01-03", 5, 1,
             "merge atlantis only", "merge atlantis only"),
        ]
        self.conn.executemany(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows,
        )
        self.conn.commit()

    def _args(self, query):
        return SimpleNamespace(query=query, typo=False, project=None, source=None,
                               role=None, since=None, until=None, limit=10)

    def test_terms_split_across_messages_match_at_session_scope(self):
        rows = recall.search_fuzzy(self.conn, self._args("merge atlantis checkpoint"))
        sessions = {row["session_id"] for row in rows}

        self.assertIn("split-session", sessions)
        self.assertNotIn("partial-session", sessions)

    def test_same_message_match_ranks_before_scattered_match(self):
        rows = recall.search_fuzzy(self.conn, self._args("merge atlantis checkpoint"))
        first_seen = list(dict.fromkeys(row["session_id"] for row in rows))

        self.assertEqual(first_seen[:2], ["same-message", "split-session"])


class IntegrationJsonTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        recall.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("/tmp/pi-session.jsonl", "abcd-1234", "pi", "/tmp", "user", "user",
             "2026-01-01T00:00:00Z", 1, 1, "extension search", "extension search"),
        )
        self.conn.execute(
            "INSERT INTO files(path,session_id,source,project,size,mtime,byte_offset,lines,present,last_indexed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("/tmp/pi-session.jsonl", "abcd-1234", "pi", "/tmp", 1, 1, 1, 1, 1, 1),
        )
        self.conn.commit()

    def test_search_json_contains_extension_navigation_fields(self):
        args = SimpleNamespace(
            query="extension", regex=False, semantic=False, typo=False, project=None,
            source=None, role=None, since=None, until=None, limit=10, json=True,
        )
        rows = recall.search_fuzzy(self.conn, args)
        out = io.StringIO()

        with redirect_stdout(out):
            recall.render(self.conn, [dict(row) for row in rows], args)

        result = __import__("json").loads(out.getvalue())[0]
        self.assertEqual(result["title"], "extension search")
        self.assertEqual(result["resume_arg"], "/tmp/pi-session.jsonl")

    def test_recent_json_contains_stable_pi_resume_argument(self):
        out = io.StringIO()

        with redirect_stdout(out):
            recall.render_recent_json(self.conn, limit=1)

        result = __import__("json").loads(out.getvalue())[0]
        self.assertEqual(result["session_id"], "abcd-1234")
        self.assertEqual(result["resume_arg"], "/tmp/pi-session.jsonl")


def structured_fixture(name="project", summary="Use Markdown."):
    return recall.blank_context(name).replace("## Summary\nNot established.", f"## Summary\n{summary}")


def creation_model(draft):
    def respond(prompt, model):
        if prompt.startswith("Review the Summary of a Recall context"):
            return json.dumps({"summary": sections(draft)["Summary"], "notes": [], "blocked": False})
        return draft
    return respond


class ContextBankTests(unittest.TestCase):
    def _legacy_context(self, name):
        path = recall._context_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}\n\n## Current state\n\n## Decisions\n\n## Constraints\n\n## Open questions\n\n## References\n", encoding="utf-8")
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_contexts_dir = recall.CONTEXTS_DIR
        self.old_context_history_dir = recall.CONTEXT_HISTORY_DIR
        recall.CONTEXTS_DIR = Path(self.tmp.name) / "contexts"
        recall.CONTEXT_HISTORY_DIR = Path(self.tmp.name) / "context-history"

    def tearDown(self):
        recall.CONTEXTS_DIR = self.old_contexts_dir
        recall.CONTEXT_HISTORY_DIR = self.old_context_history_dir
        self.tmp.cleanup()

    def test_create_uses_template_and_refuses_overwrite(self):
        path = recall._context_create("events-db")

        self.assertEqual(path, recall.CONTEXTS_DIR / "events-db.md")
        self.assertIn("# Events db", path.read_text(encoding="utf-8"))
        self.assertIn("## Summary", path.read_text(encoding="utf-8"))
        recall.validate_context(path.read_text(encoding="utf-8"), require_structured=True)
        with self.assertRaisesRegex(recall.ContextError, "already exists"):
            recall._context_create("events-db")

    def test_update_evidence_requires_prior_transmission_approval(self):
        args = SimpleNamespace(session=["session-one"], focus="Fileman", model=None, yes=False)
        with self.assertRaisesRegex(recall.ContextError, "prior transmission approval"):
            recall._context_update_evidence_command(None, args)

    def test_update_evidence_synthesizes_every_requested_session_without_saving(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        recall.init_db(conn)
        self.addCleanup(conn.close)
        for number, session_id in enumerate(("session-one", "session-two"), 1):
            path = f"/tmp/{session_id}.jsonl"
            finding = f"Qualified finding from source {number}."
            conn.execute(
                "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (path, session_id, "pi", "/tmp/fileman", "user", "user",
                 f"2026-01-0{number}T00:00:00Z", number, 1, finding, finding),
            )
            conn.execute(
                "INSERT INTO files(path,session_id,source,project,size,mtime,byte_offset,lines,present,last_indexed) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (path, session_id, "pi", "/tmp/fileman", 1, number, 1, 1, 1, number),
            )
        conn.commit()
        args = SimpleNamespace(
            session=["session-one", "session-two"],
            focus="Update Fileman with both sessions", model="test/model", yes=True,
        )
        draft = structured_fixture("selected-session-update-evidence", "Both source sessions were synthesized.")
        output = io.StringIO()

        with mock.patch.object(recall, "_generate_creation_draft", return_value=(draft, ["Reviewed."])) as generate, redirect_stdout(output):
            recall._context_update_evidence_command(conn, args)

        payload = json.loads(output.getvalue())
        self.assertEqual(payload["sessions"], ["session-one", "session-two"])
        self.assertEqual(payload["editorial_notes"], ["Reviewed."])
        self.assertIn("`session-one`, `session-two`", payload["evidence"])
        self.assertIn("file:///tmp/session-one.jsonl", payload["evidence"])
        chunks = generate.call_args.args[3]
        self.assertTrue(any("Qualified finding from source 1" in chunk for chunk in chunks))
        self.assertTrue(any("Qualified finding from source 2" in chunk for chunk in chunks))
        self.assertFalse(recall.CONTEXTS_DIR.exists(), "evidence synthesis must not create or overwrite a context")

    def test_context_name_rejects_paths_and_invalid_names(self):
        for name in ("../events", "Events", "events_db", "-events", "events-", "a" * 65):
            with self.subTest(name=name), self.assertRaises(recall.ContextError):
                recall._context_path(name)

    def test_import_and_export_round_trip(self):
        source = Path(self.tmp.name) / "handoff.md"
        source.write_text("# Handoff\n\nDecision: keep Markdown.\n", encoding="utf-8")
        imported = recall._context_import(str(source), name="events-db")
        destination = Path(self.tmp.name) / "exported.md"

        exported = recall._context_export("events-db", str(destination))

        self.assertEqual(imported.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))
        self.assertEqual(exported.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(recall.ContextError, "already exists"):
            recall._context_export("events-db", str(destination))

    def test_force_delete_removes_context(self):
        path = recall._context_create("events-db")

        self.assertTrue(recall._context_delete("events-db", force=True))
        self.assertFalse(path.exists())

    def test_context_path_and_name_shorthand(self):
        path = recall._context_create("events-db")

        out = io.StringIO()
        with redirect_stdout(out):
            recall.main(["context", "path", "events-db"])
        self.assertEqual(out.getvalue().strip(), str(path))

        out = io.StringIO()
        with redirect_stdout(out):
            recall.main(["context", "events-db"])
        self.assertEqual(out.getvalue(), path.read_text(encoding="utf-8"))

    def test_context_patch_updates_multiple_unique_statements(self):
        original = "# Project\n\n## Current state\n\n- Migration is planned.\n\n## Open questions\n\n- Is it ready?\n"
        response = __import__("json").dumps({"edits": [
            {"old_text": "- Migration is planned.", "new_text": "- Migration is complete."},
            {"old_text": "- Is it ready?\n", "new_text": ""},
        ]})

        edits = recall._parse_context_patch(response)
        updated = recall._apply_context_patch(original, edits)

        self.assertIn("Migration is complete", updated)
        self.assertNotIn("Migration is planned", updated)
        self.assertNotIn("Is it ready?", updated)
        diff = recall._context_diff("project", original, updated, color=False)
        self.assertIn("-- Migration is planned", diff)
        self.assertIn("+- Migration is complete", diff)
        self.assertNotIn(" ## Current state", diff)

    def test_context_diff_uses_pr_style_colors_on_a_terminal(self):
        original = "# Project\n\n- Planned.\n"
        updated = "# Project\n\n- Complete.\n"

        diff = recall._context_diff("project", original, updated, color=True)

        self.assertIn("\033[1m--- project (current)", diff)
        self.assertIn("\033[36m@@", diff)
        self.assertIn("\033[31m-- Planned.", diff)
        self.assertIn("\033[32m+- Complete.", diff)

    def test_context_patch_rejects_malformed_model_output(self):
        for response in ("not json", "{}", '{"edits":[]}', '{"edits":[{"old_text":"","new_text":"x"}]}'):
            with self.subTest(response=response), self.assertRaises(recall.ContextError):
                recall._parse_context_patch(response)

    def test_context_patch_rejects_ambiguous_and_overlapping_edits(self):
        with self.assertRaisesRegex(recall.ContextError, "exactly once"):
            recall._apply_context_patch("same same", [{"old_text": "same", "new_text": "new"}])
        with self.assertRaisesRegex(recall.ContextError, "overlapping"):
            recall._apply_context_patch("abcdef", [
                {"old_text": "abc", "new_text": "x"},
                {"old_text": "bcde", "new_text": "y"},
            ])

    def test_context_update_writes_verified_backup_and_undo(self):
        path = self._legacy_context("project")
        original = path.read_text(encoding="utf-8")
        updated = original.replace("## Decisions", "## Decisions\n\n- Done.")

        written = recall._write_context_update("project", original, updated)

        self.assertEqual(written.read_text(encoding="utf-8"), updated)
        self.assertEqual(recall._context_backup_path("project").read_text(encoding="utf-8"), original)
        recall._context_undo("project")
        self.assertEqual(written.read_text(encoding="utf-8"), original)
        self.assertEqual(recall._context_backup_path("project").read_text(encoding="utf-8"), updated)

    def test_context_update_detects_concurrent_change(self):
        path = self._legacy_context("project")
        original = path.read_text(encoding="utf-8")
        path.write_text(original + "\nConcurrent change.\n", encoding="utf-8")

        with self.assertRaisesRegex(recall.ContextError, "changed while"):
            recall._write_context_update("project", original, original + "\nProposed.\n")

    @unittest.skipUnless(os.name == "posix", "requires a pseudo-terminal")
    def test_context_update_prompt_supports_shell_cursor_controls(self):
        script = (
            "import recall; "
            "print(input('Describe what changed: '), flush=True)"
        )
        pid, fd = pty.fork()
        if pid == 0:
            os.execv(sys.executable, [sys.executable, "-c", script])
        output = bytearray()
        try:
            while b"Describe what changed: " not in output:
                ready, _, _ = select.select([fd], [], [], 2)
                self.assertTrue(ready, "prompt did not appear")
                output.extend(os.read(fd, 1024))
            # Exercise Option/Alt-B word movement, Home, and Ctrl-A.
            os.write(fd, b"hello world\x1bbnew \x1b[HStart \x01First \r")
            while b"First Start hello new world" not in output:
                ready, _, _ = select.select([fd], [], [], 2)
                self.assertTrue(ready, "prompt did not finish")
                output.extend(os.read(fd, 1024))
        finally:
            _, status = os.waitpid(pid, 0)
            os.close(fd)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertIn(b"First Start hello new world", output)
        self.assertNotIn(b"^A", output)
        self.assertNotIn(b"^[", output)

    def test_context_update_cli_is_one_operation(self):
        path = self._legacy_context("project")
        original = path.read_text(encoding="utf-8")
        response = __import__("json").dumps({"edits": [{
            "old_text": "## Open questions",
            "new_text": "## Open questions\n\n- None.",
        }]})
        out = io.StringIO()

        with mock.patch.object(recall, "_run_pi_generation", return_value=response), redirect_stdout(out):
            recall.main(["context", "update", "project", "No open questions remain.", "--yes"])

        self.assertIn("Generating a proposed update", out.getvalue())
        self.assertIn("updated and verified", out.getvalue())
        self.assertIn(f"previous revision: {recall._context_backup_path('project')}", out.getvalue())
        self.assertIn("undo: recall context undo project", out.getvalue())
        self.assertIn("- None.", path.read_text(encoding="utf-8"))
        self.assertEqual(recall._context_backup_path("project").read_text(encoding="utf-8"), original)

    def test_context_update_cancel_never_writes(self):
        path = self._legacy_context("project")
        original = path.read_text(encoding="utf-8")
        response = '{"edits":[{"old_text":"## Decisions","new_text":"## Decisions\\n\\n- Done."}]}'
        args = SimpleNamespace(name="project", instruction="Done.", instruction_file=None,
                               replace=None, model=None, dry_run=False, yes=False)

        with mock.patch.object(recall, "_run_pi_generation", return_value=response), \
                mock.patch.object(recall.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", return_value="cancel"):
            self.assertIsNone(recall._context_update(args))

        self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertFalse(recall._context_backup_path("project").exists())

    def test_context_update_supports_model_free_replacement(self):
        path = self._legacy_context("project")
        args = SimpleNamespace(name="project", instruction=None, instruction_file=None,
                               replace=[["## Decisions", "## Decisions\n\n- Done."]],
                               model=None, dry_run=False, yes=True)

        with mock.patch.object(recall, "_run_pi_generation") as generate:
            recall._context_update(args)

        generate.assert_not_called()
        self.assertIn("- Done.", path.read_text(encoding="utf-8"))

    def test_context_update_dry_run_never_writes(self):
        path = self._legacy_context("project")
        original = path.read_text(encoding="utf-8")
        response = '{"edits":[{"old_text":"## Decisions","new_text":"## Decisions\\n\\n- Done."}]}'
        out = io.StringIO()

        with mock.patch.object(recall, "_run_pi_generation", return_value=response), redirect_stdout(out):
            recall.main(["context", "update", "project", "Done.", "--dry-run"])

        self.assertIn("project (proposed)", out.getvalue())
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertFalse(recall._context_backup_path("project").exists())

    def test_context_discovery_command_never_indexes(self):
        conn = self._generation_db()
        out = io.StringIO()
        with mock.patch.object(recall, "connect", return_value=conn), \
                mock.patch.object(recall, "index_all") as index_all, redirect_stdout(out):
            recall.main(["context", "discover", "markdown"])
        index_all.assert_not_called()
        self.assertIsInstance(__import__("json").loads(out.getvalue()), list)

    def test_context_discovery_preserves_string_query(self):
        conn = self._generation_db()
        out = io.StringIO()
        with mock.patch.object(recall, "connect", return_value=conn), \
                mock.patch.object(recall, "discover_sessions", return_value=[]) as discover, \
                redirect_stdout(out):
            recall.main(["context", "discover", "streambed internals"])

        discover.assert_called_once_with(conn, "streambed internals", offset=0, limit=5)

    def test_context_discovery_searches_titles_and_messages_and_ranks_title_first(self):
        conn = self._generation_db()
        conn.execute(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("/tmp/other.jsonl", "title-match", "pi", "/tmp/streambed", "user", "user",
             "2026-07-02T00:00:00Z", 3, 1, "Streambed internals", "Streambed internals"),
        )
        conn.commit()

        rows = recall.discover_sessions(conn, "streambed internals", limit=5)

        self.assertEqual(rows[0]["session_id"], "title-match")
        self.assertGreater(rows[0]["score"], 0)

    def test_context_discovery_includes_message_only_matches(self):
        conn = self._generation_db()
        conn.executemany(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("/tmp/message.jsonl", "message-match", "pi", "/tmp/other", "user", "user",
                 "2026-07-02T00:00:00Z", 3, 1, "Generic work", "Generic work"),
                ("/tmp/message.jsonl", "message-match", "pi", "/tmp/other", "assistant", "assistant",
                 "2026-07-02T00:01:00Z", 4, 2, "Streambed internals use Iceberg.", "Streambed internals use Iceberg."),
            ],
        )
        conn.commit()
        rows = recall.discover_sessions(conn, "streambed internals", limit=5)
        self.assertIn("message-match", {row["session_id"] for row in rows})

    def test_focus_is_applied_to_map_and_final_generation_prompts(self):
        focus = "Implementation architecture and invariants"
        mapped = recall._map_generation_prompt("evidence", 1, 2, focus)
        final = recall._final_generation_prompt(["summary"], "streambed-internals", focus)

        self.assertIn(focus, mapped)
        self.assertIn(focus, final)
        self.assertIn("Treat session evidence as historical", mapped)
        self.assertIn("## Current understanding", final)
        self.assertIn("## Evidence", final)
        self.assertIn("separate 4000-word budget", final)
        self.assertIn("at most 150 words", final)

    def test_flexible_context_draft_does_not_require_standard_sections(self):
        draft = recall._validate_context_draft(
            "streambed-marketing", "# streambed-marketing\n\n## Positioning\n\nFor agents."
        )
        self.assertIn("## Positioning", draft)

    def test_interactive_discovery_supports_show_more_and_multi_select(self):
        first = [{"session_id": f"first-{i}", "title": f"First {i}", "last_epoch": 1,
                  "message_hits": 1, "snippet": None} for i in range(5)]
        second = [{"session_id": "sixth", "title": "Sixth", "last_epoch": 2,
                   "message_hits": 1, "snippet": None},
                  {"session_id": "seventh", "title": "Seventh", "last_epoch": 2,
                   "message_hits": 1, "snippet": None}]
        with mock.patch.object(recall, "discover_sessions", side_effect=[first, second]) as discover, \
                mock.patch("builtins.input", side_effect=["more", "1,2"]):
            sessions, source, blank = recall._interactive_creation_source(object(), "streambed")
        self.assertEqual(sessions, ["sixth", "seventh"])
        self.assertIsNone(source)
        self.assertFalse(blank)
        self.assertEqual(discover.call_args_list[1].kwargs["offset"], 5)

    def test_interactive_focus_offers_opinionated_presets(self):
        args = SimpleNamespace(general=False, focus=None, focus_preset=None)
        with mock.patch.object(recall.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=["", "durable"]):
            self.assertEqual(recall._creation_focus(args), ("Durable project focus", "durable"))

        with mock.patch.object(recall.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", return_value="history"):
            self.assertEqual(recall._creation_focus(args), ("Decision history focus", "decision-history"))

    def test_custom_focus_uses_conservative_custom_policy(self):
        args = SimpleNamespace(general=False, focus="  Query\narchitecture  ", focus_preset=None)
        focus, preset = recall._creation_focus(args)
        prompt = recall._final_generation_prompt(["proposal"], "streambed", focus, preset)

        self.assertEqual((focus, preset), ("Query architecture", "custom"))
        self.assertIn("preserve whether claims are implemented, proposed, superseded, or uncertain", prompt)

    def test_custom_focus_is_single_line_and_bounded(self):
        args = SimpleNamespace(general=False, focus="x" * 241, focus_preset=None)
        with self.assertRaisesRegex(recall.ContextError, "exceeds 240 characters"):
            recall._creation_focus(args)

    def test_oversized_initial_draft_is_compressed_once(self):
        oversized = structured_fixture(summary="word " * 151)
        compact = structured_fixture()

        with mock.patch.object(recall, "_run_pi_generation", side_effect=[oversized, compact, json.dumps({"summary": "Use Markdown.", "notes": [], "blocked": False})]) as generate:
            draft, notes = recall._generate_creation_draft(
                "project", "Durable project focus", "durable", ["evidence"], None,
            )

        self.assertEqual(draft, compact)
        self.assertEqual(notes, [])
        self.assertEqual(generate.call_count, 3)

    def test_model_backed_create_without_source_fails_non_interactively(self):
        args = SimpleNamespace(name="project", session=None, source=None, blank=False,
                               focus=None, general=False, model=None, dry_run=False,
                               yes=False, force=False, draft_only=False, json=False)
        conn = self._generation_db()
        with mock.patch.object(recall.sys.stdin, "isatty", return_value=False), \
                self.assertRaisesRegex(recall.ContextError, "requires --session"):
            recall._context_create_evidence(conn, args)

    def test_session_create_has_separate_transmission_and_save_review(self):
        conn = self._generation_db()
        response = structured_fixture(summary="Portable.")
        args = SimpleNamespace(name="project", session=["abcd"], source=None, blank=False,
                               focus="Implementation architecture", general=False, model=None,
                               dry_run=False, yes=False, force=False, draft_only=False, json=False)
        with mock.patch.object(recall, "_run_pi_generation", side_effect=creation_model(response)) as generate, \
                mock.patch.object(recall.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=["yes", "cancel"]):
            self.assertIsNone(recall._context_create_evidence(conn, args))
        self.assertEqual(generate.call_count, 2)
        self.assertFalse(recall._context_path("project").exists())

    def test_session_create_editor_returns_to_review_without_regenerating(self):
        conn = self._generation_db()
        response = structured_fixture(summary="Portable.")
        args = SimpleNamespace(name="project", session=["abcd"], source=None, blank=False,
                               focus="Implementation architecture", general=False, model=None,
                               dry_run=False, yes=False, force=False, draft_only=False, json=False)
        edited = structured_fixture(summary="Edited.")
        with mock.patch.object(recall, "_run_pi_generation", side_effect=creation_model(response)) as generate, \
                mock.patch.object(recall, "_edit_proposed_context", return_value=edited), \
                mock.patch.object(recall.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=["yes", "editor", "cancel"]):
            self.assertIsNone(recall._context_create_evidence(conn, args))
        self.assertEqual(generate.call_count, 2)
        self.assertFalse(recall._context_path("project").exists())

    def test_source_info_protocol_is_lexical_and_does_not_require_path(self):
        missing = str(Path(self.tmp.name) / "not-there")
        out = io.StringIO()
        with redirect_stdout(out):
            recall.main(["context", "source-info", missing, "--model", "test/model"])
        payload = __import__("json").loads(out.getvalue())
        self.assertEqual(payload["path"], missing)
        self.assertIn("not yet accessed", payload["disclosure"])

    def test_source_denial_does_not_access_missing_path(self):
        conn = self._generation_db()
        missing = str(Path(self.tmp.name) / "must-not-be-accessed")
        args = SimpleNamespace(name="project", session=None, source=missing, blank=False,
                               focus="Architecture", general=False, model=None, dry_run=False,
                               yes=False, force=False, draft_only=False, json=False)
        with mock.patch.object(recall.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", return_value="no"), \
                mock.patch.object(recall, "collect_source_snapshot") as collect:
            self.assertIsNone(recall._context_create_evidence(conn, args))
        collect.assert_not_called()

    def test_source_create_sends_one_bounded_prepared_prompt(self):
        conn = self._generation_db()
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        snapshot = {
            "files": [{"path": "README.md", "content": "Evidence", "bytes": 8, "truncated": False}],
            "listing": ["README.md"], "skipped": [], "bytesRead": 8,
        }
        args = SimpleNamespace(name="project", session=None, source=str(source), blank=False,
                               focus="Architecture", general=False, model=None, dry_run=False,
                               yes=True, force=False, draft_only=True, json=True,
                               source_device=None, source_inode=None, include_snapshot=True)
        out = io.StringIO()
        with mock.patch.object(recall, "collect_source_snapshot", return_value=snapshot), \
                mock.patch.object(recall, "_run_pi_generation", side_effect=creation_model(structured_fixture(summary="Supported."))) as generate, \
                redirect_stdout(out):
            recall._context_create_evidence(conn, args)

        self.assertEqual(generate.call_count, 2)
        prompt = generate.call_args_list[0].args[0]
        self.assertIn("## Selected evidence", prompt)
        self.assertLessEqual(len(prompt), SOURCE_MAX_EVIDENCE_CHARS)
        self.assertEqual(__import__("json").loads(out.getvalue())["source_snapshot"], snapshot)

    def test_source_prompt_bounds_listing_without_truncating_selected_evidence(self):
        snapshot = {
            "files": [{"path": "README.md", "content": "END-OF-EVIDENCE", "bytes": 15, "truncated": False}],
            "listing": [f"path/{i}/" + "x" * 2000 for i in range(100)],
            "skipped": [], "bytesRead": 15,
        }

        prompt = recall.source_generation_prompt("project", None, snapshot, "durable")

        self.assertLessEqual(len(prompt), SOURCE_MAX_EVIDENCE_CHARS)
        self.assertIn("END-OF-EVIDENCE", prompt)
        self.assertTrue(prompt.rstrip().endswith("END-OF-EVIDENCE"))

    def test_source_revision_reuses_snapshot_without_recollecting_directory(self):
        conn = self._generation_db()
        snapshot = {
            "files": [{"path": "README.md", "content": "Approved", "bytes": 8, "truncated": False}],
            "listing": ["README.md"], "skipped": [], "bytesRead": 8,
        }
        snapshot_path = Path(self.tmp.name) / "snapshot.json"
        snapshot_path.write_text(__import__("json").dumps(snapshot), encoding="utf-8")
        args = SimpleNamespace(name="project", session=None, source=None, snapshot_file=str(snapshot_path),
                               blank=False, focus="Revised architecture", general=False, model=None,
                               dry_run=False, yes=True, force=False, draft_only=True, json=True,
                               include_snapshot=False)
        out = io.StringIO()
        with mock.patch.object(recall, "collect_source_snapshot") as collect, \
                mock.patch.object(recall, "_run_pi_generation", side_effect=creation_model(structured_fixture(summary="Approved."))), \
                redirect_stdout(out):
            recall._context_create_evidence(conn, args)

        collect.assert_not_called()
        self.assertIn("Approved", __import__("json").loads(out.getvalue())["draft"])

    def _generation_db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        recall.init_db(conn)
        conn.executemany(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("/tmp/session.jsonl", "abcd-1234", "pi", "/tmp/project", "user", "user",
                 "2026-07-01T00:00:00Z", 1, 1, "Choose Markdown", "Choose Markdown"),
                ("/tmp/session.jsonl", "abcd-1234", "pi", "/tmp/project", "assistant", "assistant",
                 "2026-07-01T00:01:00Z", 2, 2, "Markdown is portable", "Markdown is portable"),
            ],
        )
        conn.commit()
        return conn

    def test_generation_uses_latest_claude_compaction_and_tail(self):
        conn = self._generation_db()
        conn.execute("UPDATE messages SET source='claude-code'")
        summary = recall._COMPACTION_PREFIX + "\n\nDecision: use the latest design."
        conn.executemany(
            "INSERT INTO messages(path,session_id,source,project,role,type,ts,epoch,line_no,text,nl_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("/tmp/session.jsonl", "abcd-1234", "claude-code", "/tmp/project", "user", "user",
                 "2026-07-01T00:02:00Z", 3, 3, summary, summary),
                ("/tmp/session.jsonl", "abcd-1234", "claude-code", "/tmp/project", "assistant", "assistant",
                 "2026-07-01T00:03:00Z", 4, 4, "Tail update", "Tail update"),
            ],
        )
        conn.commit()
        session = recall._resolve_context_session(conn, "abcd")

        text, compacted = recall._session_generation_text(conn, session)

        self.assertTrue(compacted)
        self.assertIn("Decision: use the latest design", text)
        self.assertIn("Tail update", text)
        self.assertNotIn("Choose Markdown", text)

    def test_original_session_link_reaches_generation_before_provenance_is_appended(self):
        conn = self._generation_db()
        conn.execute("INSERT INTO files(path,session_id,source,mtime,present) VALUES(?,?,?,?,?)",
                     ("/tmp/session.jsonl", "abcd-1234", "pi", 1, 1))
        sessions, chunks, _ = recall._session_creation_evidence(conn, ["abcd"])
        self.assertIn("Original session reference: [Source session abcd-1234 (pi)](file:///tmp/session.jsonl)", chunks[0])
        self.assertEqual(sessions[0]["session_id"], "abcd-1234")

    def test_generate_context_with_pi_and_deterministic_source(self):
        conn = self._generation_db()
        args = SimpleNamespace(
            name="events-db", session=["abcd"], source=None, focus="Durable implementation decisions", general=False,
            model="test/model", dry_run=False, yes=True, force=False, draft_only=False, json=False,
        )

        with mock.patch.object(
                recall, "_run_pi_generation", side_effect=creation_model(structured_fixture("events-db"))
        ) as generate:
            path = recall._context_create_evidence(conn, args)

        text = path.read_text(encoding="utf-8")
        self.assertIn("### Context metadata", text)
        self.assertIn("- Generated: `", text)
        self.assertIn("- Evidence through: `1970-01-01T00:00:02+00:00`", text)
        self.assertIn("Use Markdown", text)
        self.assertIn("- Source sessions: `abcd-1234`", text)
        self.assertLess(text.index("## Summary"), text.index("- Generated:"))
        self.assertEqual(generate.call_count, 2)
        self.assertTrue(all(call.args[1] == "test/model" for call in generate.call_args_list))

    def test_initial_context_keeps_structure_and_evidence_beyond_the_summary_budget(self):
        conn = self._generation_db()
        args = SimpleNamespace(
            name="events-db", session=["abcd"], source=None, focus=None, focus_preset="durable",
            general=False, model=None, dry_run=False, yes=True, force=False, draft_only=False, json=False,
        )
        body = structured_fixture("events-db").replace("## Current understanding\nNot established.", "## Current understanding\n" + "word " * 200)
        with mock.patch.object(recall, "_session_title", return_value="x" * 500), \
                mock.patch.object(recall, "_run_pi_generation", side_effect=creation_model(body)):
            path = recall._context_create_evidence(conn, args)

        text = path.read_text(encoding="utf-8")
        report = recall.validate_context(text, require_structured=True)
        self.assertLessEqual(report["summary_words"], 150)
        self.assertGreater(report["detail_words"], 150)
        self.assertIn("### Context metadata", text)
        self.assertIn("- **E1** — Source session", text)
        self.assertNotIn("x" * 20, text)

    def test_chunked_generation_reports_final_synthesis(self):
        conn = self._generation_db()
        conn.execute(
            "UPDATE messages SET nl_text=?, text=? WHERE role='assistant'",
            ("x" * (recall.GENERATION_CHUNK_CHARS + 1),) * 2,
        )
        conn.commit()
        args = SimpleNamespace(
            name="events-db", session=["abcd"], source=None, focus="General project context", general=False,
            model=None, dry_run=False, yes=True, force=False, draft_only=False, json=False,
        )
        stderr = io.StringIO()

        with mock.patch.object(
                recall, "_run_pi_generation", side_effect=creation_model(structured_fixture("events-db", "Ready."))
        ) as generate, redirect_stderr(stderr):
            recall._context_create_evidence(conn, args)

        self.assertGreaterEqual(generate.call_count, 3)
        self.assertIn("combining 2 summaries...", stderr.getvalue())

    def test_draft_protocol_returns_json_without_saving(self):
        conn = self._generation_db()
        args = SimpleNamespace(
            name="events-db", session=["abcd"], source=None, focus="Architecture", general=False,
            model=None, dry_run=False, yes=True, force=False, draft_only=True, json=True,
        )
        out = io.StringIO()
        with mock.patch.object(recall, "_run_pi_generation", side_effect=creation_model(structured_fixture("events-db", "Portable."))), \
                redirect_stdout(out):
            self.assertIsNone(recall._context_create_evidence(conn, args))
        payload = __import__("json").loads(out.getvalue())
        self.assertIn("## Current understanding", payload["draft"])
        recall.validate_context(payload["draft"], require_structured=True)
        self.assertFalse(recall._context_path("events-db").exists())

    def test_generate_dry_run_does_not_call_model_or_write(self):
        conn = self._generation_db()
        args = SimpleNamespace(
            name="events-db", session=["abcd"], source=None, focus="General project context", general=False,
            model=None, dry_run=True, yes=False, force=False, draft_only=False, json=False,
        )

        with mock.patch.object(recall, "_run_pi_generation") as generate:
            self.assertIsNone(recall._context_create_evidence(conn, args))

        generate.assert_not_called()
        self.assertFalse(recall._context_path("events-db").exists())

    def test_pi_generation_is_ephemeral_tool_free_and_supports_model(self):
        prompt_path = None

        def fake_run(argv, **kwargs):
            nonlocal prompt_path
            prompt_path = Path(argv[-1][1:])
            self.assertEqual(prompt_path.read_text(encoding="utf-8"), "summarize this")
            return SimpleNamespace(returncode=0, stdout="# Summary\n", stderr="")

        with mock.patch.object(recall.subprocess, "run", side_effect=fake_run) as run:
            output = recall._run_pi_generation("summarize this", "anthropic/test")

        self.assertEqual(output, "# Summary")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], ["pi", "--print", "--no-session", "--no-tools"])
        self.assertIn("--model", argv)
        self.assertFalse(prompt_path.exists())


class CoreModuleBoundaryTests(unittest.TestCase):
    def test_public_facade_exports_ingestion_types(self):
        from recall_core import ingestion

        self.assertIs(recall.Source, ingestion.Source)
        self.assertIs(recall.ChatGPTSource, ingestion.ChatGPTSource)
        self.assertIs(recall.ClaudeCodeSource, ingestion.ClaudeCodeSource)
        self.assertIs(recall.PiSource, ingestion.PiSource)
        self.assertIs(recall.CodexSource, ingestion.CodexSource)
        self.assertIs(recall.OpenCodeSource, ingestion.OpenCodeSource)

    def test_public_facade_exports_semantic_config(self):
        from recall_core import ingestion

        self.assertEqual(recall.EMBED_MODEL, ingestion.EMBED_MODEL)
        self.assertEqual(recall.CHUNK_MAX, ingestion.CHUNK_MAX)
        self.assertEqual(recall.CHUNK_TARGET, ingestion.CHUNK_TARGET)
        self.assertGreater(len(list(recall._chunk("x" * (ingestion.CHUNK_MAX + 1)))), 1)

    def test_public_facade_exports_index_and_retrieval_functions(self):
        from recall_core import indexing, retrieval

        self.assertIs(recall.connect, indexing.connect)
        self.assertIs(recall.init_db, indexing.init_db)
        self.assertIs(recall.index, indexing.index)
        self.assertIs(recall.search_fuzzy, retrieval.search_fuzzy)
        self.assertIs(recall.search_regex, retrieval.search_regex)


class ChatGPTSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "conversations.json"
        self.payload = [{
            "id": "conv-1234",
            "conversation_id": "conv-1234",
            "title": "Retry design",
            "create_time": 1_700_000_000,
            "current_node": "assistant-new",
            "mapping": {
                "root": {"id": "root", "parent": None, "children": ["user"]},
                "user": {
                    "id": "user", "parent": "root",
                    "children": ["assistant-old", "assistant-new"],
                    "message": {
                        "author": {"role": "user"}, "create_time": 1_700_000_001,
                        "content": {"content_type": "text", "parts": ["How should retries work?"]},
                    },
                },
                "assistant-old": {
                    "id": "assistant-old", "parent": "user", "children": [],
                    "message": {
                        "author": {"role": "assistant"}, "create_time": 1_700_000_002,
                        "content": {"content_type": "text", "parts": ["Use abandoned fixed delays."]},
                    },
                },
                "assistant-new": {
                    "id": "assistant-new", "parent": "user", "children": [],
                    "message": {
                        "author": {"role": "assistant"}, "create_time": 1_700_000_003,
                        "content": {"content_type": "text", "parts": ["Use exponential backoff."]},
                    },
                },
            },
        }]
        self.path.write_text(json.dumps(self.payload), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_discovers_and_indexes_active_conversation_branch(self):
        source = recall.ChatGPTSource(self.root)
        conn = recall.connect(Path(self.root / "recall.db"))

        self.assertEqual(source.files(), [self.path])
        self.assertEqual(recall.index(conn, source=source, quiet=True), 3)
        rows = conn.execute(
            "SELECT session_id,source,role,type,text,ts FROM messages ORDER BY line_no"
        ).fetchall()

        self.assertEqual({row["session_id"] for row in rows}, {"conv-1234"})
        self.assertTrue(all(row["source"] == "chatgpt" for row in rows))
        self.assertEqual([(row["role"], row["type"], row["text"]) for row in rows], [
            ("meta", "ai-title", "Retry design"),
            ("user", "user", "How should retries work?"),
            ("assistant", "assistant", "Use exponential backoff."),
        ])
        self.assertTrue(rows[1]["ts"].startswith("2023-11-14T"))
        self.assertNotIn("abandoned", " ".join(row["text"] for row in rows))

    def test_indexes_original_export_zip_and_filters_search_by_source(self):
        archive_path = self.root / "chatgpt-export.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("export/conversations.json", json.dumps(self.payload))
        self.path.unlink()
        conn = recall.connect(Path(self.root / "recall.db"))

        self.assertEqual(recall.index(conn, source=recall.ChatGPTSource(archive_path), quiet=True), 3)
        args = SimpleNamespace(query="backoff", typo=False, project=None, source="chatgpt",
                               role=None, since=None, until=None, limit=10)
        rows = recall.search_fuzzy(conn, args)

        self.assertTrue(rows)
        self.assertTrue(all(row["source"] == "chatgpt" for row in rows))

    def test_rewritten_export_replaces_old_messages(self):
        conn = recall.connect(Path(self.root / "recall.db"))
        source = recall.ChatGPTSource(self.path)
        self.assertEqual(recall.index(conn, source=source, quiet=True), 3)
        self.payload[0]["mapping"]["assistant-new"]["message"]["content"]["parts"] = ["Use jitter."]
        self.path.write_text(json.dumps(self.payload) + " ", encoding="utf-8")

        self.assertEqual(recall.index(conn, source=source, quiet=True), 3)
        texts = [row[0] for row in conn.execute("SELECT text FROM messages ORDER BY line_no")]
        self.assertEqual(texts, ["Retry design", "How should retries work?", "Use jitter."])

    def test_malformed_export_is_skipped_without_aborting(self):
        self.path.write_text("not json", encoding="utf-8")
        conn = recall.connect(Path(self.root / "recall.db"))
        self.assertEqual(recall.index(
            conn, source=recall.ChatGPTSource(self.path), quiet=True
        ), 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)

    def test_malformed_conversation_does_not_hide_valid_conversations(self):
        broken = {"id": "broken", "current_node": [],
                  "mapping": {"bad": {"parent": [], "message": "invalid"}}}
        self.path.write_text(json.dumps([broken, *self.payload]), encoding="utf-8")
        conn = recall.connect(Path(self.root / "recall.db"))

        self.assertEqual(recall.index(
            conn, source=recall.ChatGPTSource(self.path), quiet=True
        ), 3)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id='conv-1234'"
        ).fetchone()[0], 3)

    def test_chatgpt_results_are_not_resumable(self):
        conn = recall.connect(Path(self.root / "recall.db"))
        recall.index(conn, source=recall.ChatGPTSource(self.path), quiet=True)
        result = recall._recent_sessions(conn, 1)[0]
        self.assertEqual(result["resume_status"], "unsupported")

        out = io.StringIO()
        with mock.patch.object(recall.subprocess, "run") as execute, redirect_stdout(out):
            recall._resume(result["session_id"], result["resume_status"],
                           result["resume_path"], source="chatgpt")
        execute.assert_not_called()
        self.assertIn("cannot be resumed", out.getvalue())


class OpenCodeSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "opencode.db"
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_created INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT);
        """)
        db.execute("INSERT INTO session VALUES(?,?,?,?)", ("ses_123", "/work/project", "Retry work", 1000))
        db.execute("INSERT INTO message VALUES(?,?,?,?)", ("msg_user", "ses_123", 2000, json.dumps({"role": "user"})))
        db.execute("INSERT INTO message VALUES(?,?,?,?)", ("msg_assistant", "ses_123", 3000, json.dumps({"role": "assistant"})))
        db.execute("INSERT INTO part VALUES(?,?,?,?)", ("prt_1", "msg_user", "ses_123", json.dumps({"type": "text", "text": "fix retry backoff"})))
        db.execute("INSERT INTO part VALUES(?,?,?,?)", ("prt_2", "msg_assistant", "ses_123", json.dumps({"type": "tool", "tool": "bash", "state": {"status": "completed", "input": {"command": "pytest"}, "output": "passed"}})))
        db.execute("INSERT INTO part VALUES(?,?,?,?)", ("prt_3", "msg_assistant", "ses_123", json.dumps({"type": "text", "text": "The retry is fixed."})))
        db.commit()
        db.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_indexes_sqlite_messages_parts_and_searches_by_source(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        source = recall.OpenCodeSource(self.path)

        self.assertEqual(recall.index(conn, source=source, quiet=True), 2)
        args = SimpleNamespace(query="retry", typo=False, project=None, source="opencode",
                               role=None, since=None, until=None, limit=10)
        rows = recall.search_fuzzy(conn, args)

        self.assertEqual({row["session_id"] for row in rows}, {"ses_123"})
        self.assertTrue(all(row["source"] == "opencode" for row in rows))
        assistant = conn.execute("SELECT text,nl_text FROM messages WHERE role='assistant'").fetchone()
        self.assertIn('[tool: bash] {"command": "pytest"}', assistant["text"])
        self.assertIn("passed", assistant["text"])
        self.assertEqual(assistant["nl_text"], "The retry is fixed.")
        self.assertEqual(recall.index(conn, source=source, quiet=True), 0)

    def test_opencode_text_is_sanitized_before_sqlite_insertion(self):
        remote = sqlite3.connect(self.path)
        remote.execute(
            "UPDATE part SET data=? WHERE id='prt_1'",
            (json.dumps({"type": "text", "text": "bad \ud83d\x00 tail"}),),
        )
        remote.commit()
        remote.close()
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row

        self.assertEqual(recall.index(conn, source=recall.OpenCodeSource(self.path), quiet=True), 2)
        text = conn.execute("SELECT text FROM messages WHERE role='user'").fetchone()[0]
        conn.close()

        self.assertEqual(text, "bad \ufffd\ufffd tail")

    def test_opencode_resume_command_uses_session_id(self):
        completed = SimpleNamespace(returncode=0)
        with mock.patch.object(recall.subprocess, "run", return_value=completed) as execute, \
                self.assertRaises(SystemExit):
            recall._resume("ses_123", "ok", "/work/project", source="opencode",
                           resume_arg="ses_123")

        execute.assert_called_once_with(["opencode", "--session", "ses_123"], cwd="/work/project")


class CortexCodeSourceTests(unittest.TestCase):
    def test_indexes_history_with_cwd_from_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sid = "e87bb7e0-d9ea-4272-a3d4-c09584e73631"
            (root / f"{sid}.json").write_text(json.dumps({"working_directory": "/work/proj"}))
            history = root / f"{sid}.history.jsonl"
            records = [
                {"role": "user", "user_sent_time": "2026-12-23T03:23:28Z", "content": [
                    {"type": "text", "text": "<system-reminder>boilerplate</system-reminder>"},
                    {"type": "text", "text": "tune the retry backoff"}]},
                {"role": "assistant", "assistant_sent_time": "2026-12-23T03:23:40Z", "content": [
                    {"type": "thinking", "thinking": {"text": "pondering", "signature": "x"}},
                    {"type": "tool_use", "tool_use": {"name": "bash", "input": {"command": "ls"}}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_result": {
                    "name": "bash", "content": [{"type": "text", "text": "file.txt"},
                                                {"type": "document", "source": {"data": "AAAA"}}]}}]},
            ]
            history.write_text("\n".join(json.dumps(r) for r in records) + "\n")
            source = recall.CortexCodeSource(root)
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            recall.init_db(conn)
            self.assertEqual(source.files(), [history])
            self.assertEqual(indexing._reindex_file(conn, source, history, None, False), 3)
            rows = conn.execute("SELECT session_id,project,role,text,nl_text FROM messages ORDER BY line_no").fetchall()
            self.assertEqual({r["session_id"] for r in rows}, {sid})
            self.assertEqual({r["project"] for r in rows}, {"/work/proj"})
            self.assertEqual(rows[0]["text"], "tune the retry backoff")   # reminder dropped
            self.assertIn("[tool: bash]", rows[1]["text"])
            self.assertEqual(rows[1]["nl_text"], "")
            self.assertEqual(rows[2]["role"], "tool")
            self.assertNotIn("AAAA", rows[2]["text"])
            conn.close()


if __name__ == "__main__":
    unittest.main()
