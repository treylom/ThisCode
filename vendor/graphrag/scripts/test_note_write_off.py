"""No command may change a byte of a note.

Before: `--apply` re-serialised the whole front matter (12:30 -> 750, 0012 -> 10,
1.10 -> 1.1, no -> false, comments and line endings lost) and wiped a block it
could not read while reporting errors=0. Blank lines and the indentation at the
beginning of the text went too.
"""
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import frontmatter_sync  # noqa: E402
from graphrag_core import close_connection, get_connection, populate_fts5  # noqa: E402

VALUES = ('---\ntitle: "one"\n# my own remark\nstart: 12:30\ncode: 0012\nversion: 1.10\ndone: no\n'
          'phone: 010\ntags: [a, b]\nempty:\ndate: 2026-12-25\n---\nbody [[other]]\n')
NOTES = {
    "values.md": VALUES,
    "other.md": "---\ntitle: other\n---\nbody [[values]]\n",
    "no-block.md": "body [[values]] [[other]]\n",
    "crlf.md": "---\r\ntitle: a\r\n---\r\nbody [[values]]\r\n",
    "bom.md": "\ufeff---\ntitle: b\nstart: 12:30\n---\nbody [[values]]\n",
    "blank-lines.md": "---\ntitle: c\n---\n\n\n\nbody [[values]]\n",
    "indented.md": "---\ntitle: d\n---\n    code [[values]]\n  - item\n",
    # no header, but the scanner reads the text up to the next rule as one: 1.6.0 dropped that text
    "rule-first.md": "---\n\nfirst: part: of the text [[values]]\n\n---\n\nsecond part\n",
    "empty-header.md": "---\n---\nfirst: part: of the text [[values]]\n\n---\nsecond part\n",
    "rule-first-valid.md": "---\n\nfirst: part [[values]]\n\n---\nsecond part\n",
    "empty-header-valid.md": "---\n---\nfirst: 12:30\n---\nsecond part [[values]]\n",
    "empty-header-only.md": "---\n---\nbody [[values]]\n",
    "one-rule.md": "---\n\nbody [[values]]\n",
    "long-rule.md": "-----\nfirst: part: of the text [[values]]\n-----\nsecond part\n",
    "dashes-in-header.md": "---\ntitle: e\nnote: |\n  a\n---- not the end\nid: 007\n---\nbody [[values]]\n",
    "list.md": "---\n- one\n- two\n---\nbody [[values]]\n",
    "text.md": "---\njust a line between rules\n---\nbody [[values]]\n",
    "broken.md": "---\ntitle: meeting: day one\n---\nbody [[values]]\n",
}


class NoteWriteOffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.db = self.root / "vault_graph.db"
        for name, text in NOTES.items():
            (self.vault / name).write_bytes(text.encode("utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *argv):
        return subprocess.run([sys.executable, *argv], cwd=self.root, capture_output=True, text=True,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=120)

    def _assert_notes_untouched(self):
        for name, text in NOTES.items():
            with self.subTest(note=name):
                self.assertEqual((self.vault / name).read_bytes(), text.encode("utf-8"))

    def test_build_apply_builds_the_index_and_leaves_notes_alone(self):
        cli = str(HERE / "cli.py")
        base = [cli, "--db", str(self.db), "--vault", str(self.vault)]
        built = self._run(*base, "build", "--skip-embeddings", "--apply")
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(built.stdout.rstrip().splitlines()[-1], frontmatter_sync.NOTE_WRITE_DISABLED_MESSAGE)
        conn = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM note_graph_state").fetchone()[0], len(NOTES))
            self.assertGreater(conn.execute("SELECT COUNT(*) FROM entities_fts").fetchone()[0], 0)
        finally:
            conn.close()
        for command in ([*base, "sync", "--apply"], [*base, "sync", "--direction", "both", "--apply"],
                        [str(HERE / "frontmatter_sync.py"), "--db", str(self.db), "--vault", str(self.vault),
                         "to-frontmatter", "--apply"]):
            with self.subTest(command=command[-3:]):
                done = self._run(*command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(frontmatter_sync.NOTE_WRITE_DISABLED_MESSAGE, done.stderr)
        self._assert_notes_untouched()

    def test_the_library_call_refuses_and_the_preview_names_unreadable_notes(self):
        conn = get_connection(str(self.db))
        try:
            for name in NOTES:
                conn.execute("INSERT INTO entities (id, name, type, source_note) VALUES (?, ?, 'concept', ?)",
                             (name, name[:-3], name))
                conn.execute("INSERT INTO note_graph_state (note_path, content_hash, frontmatter_hash, graph_synced) "
                             "VALUES (?, 'c', 'f', 0)", (name,))
            conn.commit()
            with self.assertRaises(frontmatter_sync.NoteWriteDisabled):
                frontmatter_sync.sync_graph_to_frontmatter(conn, self.vault, dry_run=False)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                stats = frontmatter_sync.sync_graph_to_frontmatter(conn, self.vault)
            self.assertEqual(stats["skipped"], 5)
            self.assertEqual(len(err.getvalue().splitlines()), 1)
            self.assertIn("of 5 note(s) cannot be read", err.getvalue())
            for name in ("list.md", "text.md", "broken.md", "rule-first.md", "empty-header.md"):
                self.assertIn(name, err.getvalue())
        finally:
            close_connection(conn)
        self._assert_notes_untouched()

    def test_a_plain_build_says_one_line_however_many_notes_are_unreadable(self):
        for i in range(8):
            (self.vault / f"template-{i}.md").write_text("---\ntitle: {{title}}\n---\nbody\n", encoding="utf-8")
        built = self._run(str(HERE / "cli.py"), "--db", str(self.db), "--vault", str(self.vault), "build", "--skip-embeddings")
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(len(built.stderr.splitlines()), 1, built.stderr)
        self.assertIn("of 13 note(s) cannot be read", built.stderr)
        self.assertEqual(built.stderr.count(".md"), 5, built.stderr)
        self.assertTrue(built.stderr.rstrip().endswith("and 8 more"), built.stderr)

    def test_the_preview_finds_a_note_by_index_and_leaves_the_index_file_as_it_is(self):
        # Before: every note read the whole graph (8,000 notes took over an hour). An index line in the
        # schema would do too, but then an older index that is read-only or locked no longer opens.
        self._run(str(HERE / "cli.py"), "--db", str(self.db), "--vault", str(self.vault), "build", "--skip-embeddings")
        conn = sqlite3.connect(f"{self.db.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            schema = [tuple(r) for r in conn.execute("SELECT name, sql FROM main.sqlite_master ORDER BY name")]
            asked = []
            conn.set_trace_callback(asked.append)
            with contextlib.redirect_stderr(io.StringIO()):
                stats = frontmatter_sync.sync_graph_to_frontmatter(conn, self.vault)
            conn.set_trace_callback(None)
            self.assertGreater(stats["updated"], 0)
            self.assertEqual(stats["errors"], 0)
            per_note = {" ".join(q.split()) for q in asked if "source_note = '" in " ".join(q.split())}
            self.assertGreaterEqual(len(per_note), 3)
            self.assertTrue(any(q.startswith("CREATE TEMP TABLE entities") for q in asked))
            with frontmatter_sync._entities_by_note(conn):
                for query in per_note:
                    plan = [r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + query)]
                    self.assertEqual([step for step in plan if step.startswith("SCAN")], [], query)
            self.assertEqual([tuple(r) for r in conn.execute("SELECT name, sql FROM main.sqlite_master ORDER BY name")], schema)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM temp.sqlite_master").fetchone()[0], 0)
        finally:
            conn.close()

    def test_a_note_that_fails_does_not_end_the_preview_and_the_real_entities_come_back(self):
        self._run(str(HERE / "cli.py"), "--db", str(self.db), "--vault", str(self.vault), "build", "--skip-embeddings")
        for name in ("0-bad.md", "zz-bad.md"):
            (self.vault / name).write_bytes(b"\xff\xfe")
        conn = get_connection(str(self.db))
        try:
            conn.executemany("INSERT INTO note_graph_state (note_path, content_hash, frontmatter_hash, graph_synced) VALUES (?, 'c', 'f', 0)",
                             [("0-bad.md",), ("zz-bad.md",)])
            conn.execute("UPDATE entities SET name_ko = 'only in the index file' WHERE id = (SELECT id FROM entities LIMIT 1)")
            conn.commit()
            with contextlib.redirect_stderr(io.StringIO()):
                stats = frontmatter_sync.sync_graph_to_frontmatter(conn, self.vault)
            self.assertEqual(stats["errors"], 2)
            self.assertEqual(sum(stats.values()), conn.execute("SELECT COUNT(*) FROM note_graph_state").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_log WHERE status = 'error' AND operation = 'fm_sync_db_to_fm'").fetchone()[0], 2)
            # step 4 of a build reads all columns of the real table
            self.assertEqual(populate_fts5(conn), conn.execute("SELECT COUNT(*) FROM main.entities").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM entities_fts WHERE name_ko = 'only in the index file'").fetchone()[0], 1)
        finally:
            close_connection(conn)

    def test_an_index_made_by_1_6_0_opens_while_it_is_written_or_read_only(self):
        # A new CREATE INDEX or table in the schema would have to be written into such a file on the first
        # status or search, and those would fail. Fill new things in where the index is built instead.
        of_1_6_0 = {"idx_entities_type", "idx_entities_community", "idx_relationships_source", "idx_relationships_target",
                    "idx_relationships_type", "idx_relationships_confidence", "idx_reified_event_type", "idx_communities_level",
                    "idx_communities_parent", "idx_sync_log_status", "idx_sync_log_note", "idx_alias_name"}
        conn = get_connection(str(self.db))
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL").fetchall():
            if name not in of_1_6_0:
                conn.execute(f"DROP INDEX {name}")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if not row[0].startswith(("sqlite_", "entities_fts"))}
        self.assertEqual(tables, {"entities", "relationships", "reified_relationships", "communities", "note_graph_state", "sync_log", "entity_aliases", "tbox"})
        conn.commit()
        close_connection(conn)
        writer = sqlite3.connect(str(self.db), isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            close_connection(get_connection(str(self.db)))
            writer.execute("ROLLBACK")
        finally:
            writer.close()
        self.db.chmod(0o444)
        try:
            close_connection(get_connection(str(self.db)))
        finally:
            self.db.chmod(0o644)

    def test_to_db_keeps_the_aliases_of_an_unreadable_note(self):
        conn = get_connection(str(self.db))
        try:
            conn.execute("INSERT INTO entities (id, name, type, source_note) VALUES ('b', 'broken', 'concept', 'broken.md')")
            conn.execute("INSERT INTO entity_aliases (entity_id, alias_name, alias_type) VALUES ('b', 'kept', 'frontmatter')")
            conn.commit()
            with contextlib.redirect_stderr(io.StringIO()) as err:
                frontmatter_sync.sync_frontmatter_to_graph(conn, self.vault)
            self.assertEqual([r[0] for r in conn.execute("SELECT alias_name FROM entity_aliases")], ["kept"])
            self.assertIn("broken.md", err.getvalue())
        finally:
            close_connection(conn)


if __name__ == "__main__":
    unittest.main()
