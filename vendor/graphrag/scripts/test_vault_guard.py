"""An unusable vault folder must stop an update before the index changes.

Before: a placeholder, unmounted or moved vault scanned as zero notes, so every
indexed note counted as deleted and `update` emptied the index with exit 0.
"""
import argparse
import contextlib
import io
import itertools
import json
import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import numpy as np  # noqa: E402

import cli  # noqa: E402
import embedding_index  # noqa: E402
import embedding_worker  # noqa: E402
import entity_extractor  # noqa: E402
import incremental  # noqa: E402
import search_server  # noqa: E402
import vault_filter  # noqa: E402
from graphrag_core import close_connection, get_connection  # noqa: E402


class VaultGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "vault_graph.db"
        conn = get_connection(str(self.db))
        for name in ("a.md", "b.md"):
            conn.execute("INSERT INTO entities (id, name, type, source_note) VALUES (?, ?, 'concept', ?)",
                         (name, name, name))
            conn.execute("INSERT INTO note_graph_state (note_path, content_hash, frontmatter_hash) "
                         "VALUES (?, 'c', 'f')", (name,))
        conn.commit()
        close_connection(conn)
        (self.root / "empty").mkdir()
        (self.root / "file").write_text("x", encoding="utf-8")
        # label -> the value a user ends up passing
        self.bad = {
            "placeholder": "<vault>",
            "blank": "",
            "missing": str(self.root / "gone"),
            "not a folder": str(self.root / "file"),
            "no notes left": str(self.root / "empty"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _counts(self):
        conn = sqlite3.connect(str(self.db))
        try:
            return tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                         for t in ("entities", "note_graph_state"))
        finally:
            conn.close()

    def _run(self, *argv):
        return subprocess.run([sys.executable, *argv], cwd=self.root, capture_output=True, text=True,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=120)

    def test_cli_and_incremental_exit_nonzero_and_keep_the_index(self):
        commands = {
            "cli update": lambda v: [str(HERE / "cli.py"), "--db", str(self.db), "--vault", v, "update"],
            "cli build": lambda v: [str(HERE / "cli.py"), "--db", str(self.db), "--vault", v,
                                    "build", "--skip-embeddings"],
            "cli bootstrap --force": lambda v: [str(HERE / "cli.py"), "--db", str(self.db), "--vault", v,
                                                "bootstrap", "--force"],
            "bootstrap.py --force": lambda v: [str(HERE / "bootstrap.py"), "--db", str(self.db),
                                               "--vault", v, "--force"],
            "incremental.py": lambda v: [str(HERE / "incremental.py"), "--db", str(self.db), "--vault", v],
        }
        for command, argv in commands.items():
            for label, value in self.bad.items():
                if value == "" and command.startswith("cli"):
                    continue  # cli treats --vault "" as not given and reads the config
                with self.subTest(command=command, vault=label):
                    done = self._run(*argv(value))
                    self.assertNotEqual(done.returncode, 0, done.stdout)
                    self.assertIn("index left unchanged", done.stderr)
                    self.assertEqual(self._counts(), (2, 2))

    def test_server_update_and_worker_refuse(self):
        for label, value in self.bad.items():
            with self.subTest(path="server update", vault=label):
                with self.assertRaises(Exception) as caught:
                    search_server._run_incremental_index_update(
                        db_path=self.db, vault_path=value or "<vault>", index_dir=self.root / "index")
                self.assertIn("index left unchanged", str(caught.exception))
                self.assertEqual(self._counts(), (2, 2))
            with self.subTest(path="embedding worker", vault=label):
                with self.assertRaises(Exception) as caught:
                    embedding_worker.build_and_promote(
                        root=self.root / "generations-root", vault_path=value, db_path=self.db, activate_url=None)
                self.assertIn("index left unchanged", str(caught.exception))
                self.assertFalse((self.root / "generations-root" / "current").exists())

    def test_the_vector_index_is_not_overwritten_with_nothing(self):
        index = self.root / "index"
        index.mkdir()
        for name in ("embeddings.npy", "embedding_meta.json"):
            (index / name).write_bytes(b"kept")
        cases = [(label, value, ["--db", str(self.db)]) for label, value in self.bad.items()]
        cases += [(label + ", no --db", self.bad[label], []) for label in ("placeholder", "blank", "missing", "not a folder")]
        for label, value, db in cases:
            with self.subTest(vault=label):
                done = self._run(str(HERE / "embedding_index.py"), "build", "--vault", value, *db, "--output", str(index))
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("index left unchanged", done.stderr)
                self.assertNotIn("Traceback", done.stderr)
                self.assertEqual([p.read_bytes() for p in sorted(index.iterdir())], [b"kept", b"kept"])

    def test_server_request_is_rejected_before_it_is_queued(self):
        from fastapi import BackgroundTasks, HTTPException
        import asyncio

        tasks = BackgroundTasks()
        state = search_server.app.state
        with patch.object(state, "db_path", str(self.db), create=True), \
             patch.object(state, "index_dir", str(self.root), create=True), \
             self.assertRaises(HTTPException) as caught:
            asyncio.run(search_server.update_index(
                tasks, vault_path=self.bad["missing"], rebuild_embeddings=False, rebuild_entities=False,
                use_llm=False, reload_runtime=False))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(tasks.tasks, [])
        self.assertTrue(search_server._index_update_lock.acquire(blocking=False))
        search_server._index_update_lock.release()

    def test_a_partly_deleted_vault_still_updates(self):
        vault = self.root / "vault"
        vault.mkdir()
        (vault / "a.md").write_text("a\n", encoding="utf-8")
        conn = get_connection(str(self.db))
        try:
            self.assertEqual(incremental.detect_changes(conn, vault)["deleted"], ["b.md"])
        finally:
            close_connection(conn)


def _npy(rows):
    out = io.BytesIO()
    np.save(out, np.ones((rows, 4), dtype=np.float32) if rows else np.array([], dtype=np.float32))
    return out.getvalue()


def _meta(rows, model=None, key="notes"):
    return json.dumps({"model": model or embedding_index.MODEL_NAME,
                       key: [{"note_path": f"{i}.md", "mtime": 1} for i in range(rows)]}).encode()


# What can lie in the index folder without a usable database next to it. Every one of them holds something.
VECTORS = {
    "vectors and names": {"embeddings.npy": _npy(1), "embedding_meta.json": _meta(1)},
    "another model": {"embeddings.npy": _npy(1), "embedding_meta.json": _meta(1, "another-model")},
    "names as a bare list": {"embeddings.npy": _npy(1), "embedding_meta.json": b'[{"note_path": "a.md"}]'},
    "names that cannot be read": {"embeddings.npy": _npy(1), "embedding_meta.json": b'{"model": "x", "notes": [{"no'},
    "names that cannot be read, no vectors in the file": {"embeddings.npy": _npy(0), "embedding_meta.json": b"\xff\xfe"},
    "names of an unknown shape": {"embeddings.npy": _npy(0), "embedding_meta.json": b'{"notes": {"a.md": 1}}'},
    "names under another word": {"embedding_meta.json": b'{"model": "x", "items": [{"path": "a.md"}]}'},
    "names under another word, an empty list too": {"embedding_meta.json": b'{"notes": [], "items": [{"path": "a.md"}]}'},
    "an empty word where the list was": {"embedding_meta.json": b'{"notes": ""}'},
    "a word instead of the names": {"embedding_meta.json": b'""'},
    "names where the model's name was": {"embedding_meta.json": b'{"model": {"a.md": 1}, "notes": []}'},
    "names without anything": {"embedding_meta.json": b"{}"},
    "only the model's name": {"embedding_meta.json": b'{"model": "x"}'},
    "only an empty list": {"embedding_meta.json": b'{"notes": []}'},
    "the list of the other file": {"embedding_meta.json": b'{"model": "x", "entities": []}'},
    "another word with an empty list": {"embedding_meta.json": b'{"model": "x", "notes": [], "parts": []}'},
    "vectors that cannot be read": {"embeddings.npy": b"cut off", "embedding_meta.json": _meta(0)},
    "only vectors": {"embeddings.npy": _npy(1)},
    "only names": {"embedding_meta.json": _meta(1)},
    "vectors, and no names in the file": {"embeddings.npy": _npy(1), "embedding_meta.json": _meta(0)},
    "only entity vectors": {embedding_index.ENTITY_EMBEDDINGS_FILE: _npy(1),
                            embedding_index.ENTITY_META_FILE: _meta(1, key="entities")},
}
NOTHING = {
    "nothing": {},
    "a bare list of no names": {"embedding_meta.json": b"[]"},
    "an index of no notes": {"embeddings.npy": _npy(0), "embedding_meta.json": _meta(0)},
}


class _Model:
    def encode(self, texts, **_):
        return np.ones((len(texts), 4), dtype=np.float32)


class EmptyVaultTest(unittest.TestCase):
    """A vault without notes and whatever the index folder holds × the database × every command that changes the index."""

    COMMANDS = {
        "cli build": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "build"]),
        "cli build --skip-embeddings": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "build", "--skip-embeddings"]),
        "cli update": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "update"]),
        "cli update --rebuild-embeddings": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "update", "--rebuild-embeddings"]),
        "cli bootstrap --force": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "bootstrap", "--force"]),
        "cli bootstrap": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "bootstrap"]),
        "cli sync": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "sync"]),
        "cli sync --direction to-db": ("cli.py", ["--db", "{db}", "--vault", "{vault}", "sync", "--direction", "to-db"]),
        "frontmatter_sync.py to-db": ("frontmatter_sync.py", ["--db", "{db}", "--vault", "{vault}", "to-db"]),
        "bootstrap.py": ("bootstrap.py", ["--db", "{db}", "--vault", "{vault}"]),
        "bootstrap.py --force": ("bootstrap.py", ["--db", "{db}", "--vault", "{vault}", "--force"]),
        "incremental.py": ("incremental.py", ["--db", "{db}", "--vault", "{vault}"]),
        "embedding_index.py build": ("embedding_index.py", ["build", "--vault", "{vault}", "--db", "{db}", "--output", "{index}"]),
        "embedding_index.py build, no --db": ("embedding_index.py", ["build", "--vault", "{vault}", "--output", "{index}"]),
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.count = 0

    def _place(self, files, db="missing"):
        """A fresh computer: (vault, database, index folder)."""
        self.count += 1
        root = Path(self.tmp.name) / str(self.count)
        vault, index = root / "vault", root / "index"
        (vault / "_archive").mkdir(parents=True)
        (vault / "Folder.md").mkdir()  # a folder is no note, whatever its name
        (vault / "_archive" / "old.md").write_text("not a note of this vault\n", encoding="utf-8")
        index.mkdir()
        for name, data in files.items():
            (index / name).write_bytes(data)
        path = index / "vault_graph.db"
        if db == "empty":
            close_connection(get_connection(str(path)))
        elif db in ("not closed", "not closed, with rows"):  # a computer that went off: the last changes are in the -wal file only
            made = root / "made"
            made.mkdir()
            conn = get_connection(str(made / path.name))
            if db != "not closed":
                conn.execute("INSERT INTO entities (id, name, type) VALUES ('a', 'a', 'concept')")
                conn.commit()
            for file in made.iterdir():
                if not file.name.endswith("-shm"):
                    (index / file.name).write_bytes(file.read_bytes())
            close_connection(conn)
            shutil.rmtree(made)
        elif db == "cut off":
            conn = get_connection(str(path))
            conn.execute("INSERT INTO entities (id, name, type) VALUES ('a', 'a', 'concept')")
            conn.commit()
            conn.execute("PRAGMA journal_mode=DELETE")
            close_connection(conn)
            self._cut_off(path, "entities")
        elif db in ("communities", "entities_fts"):  # what an index emptied by an older version can still hold
            conn = get_connection(str(path))
            conn.execute({"communities": "INSERT INTO communities (id, name, level) VALUES ('c', 'c', 0)",
                          "entities_fts": "INSERT INTO entities_fts (entity_id, name) VALUES ('a', 'a')"}[db])
            conn.commit()
            close_connection(conn)
        elif db == "zero bytes":
            path.touch()
        elif db == "not a database":
            path.write_bytes(b"this is no database at all, only some text " * 200)
        elif db == "one table":  # made before there was a note_graph_state
            conn = sqlite3.connect(str(path))
            conn.execute("CREATE TABLE entities (id TEXT, name TEXT, type TEXT, source_note TEXT)")
            conn.execute("INSERT INTO entities VALUES ('a', 'a', 'concept', NULL)")
            conn.commit()
            conn.close()
        return vault, path, index

    @staticmethod
    def _cut_off(path, table):
        """The computer went off while the table was being emptied: the rows are still there, by way of the -journal file."""
        conn = sqlite3.connect(str(path), isolation_level=None)
        conn.execute("PRAGMA cache_size=5")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"DELETE FROM {table}")
        conn.execute("CREATE TABLE filler (x)")
        conn.executemany("INSERT INTO filler VALUES (?)", [(b"x" * 900,)] * 300)
        journal = path.with_name(path.name + "-journal")
        as_left = {file: file.read_bytes() for file in (path, journal)}
        conn.execute("ROLLBACK")
        conn.close()
        for file, data in as_left.items():
            file.write_bytes(data)

    @staticmethod
    def _files(folder):
        """All there is in and under the folder, whatever its name: SQLite's own -wal and -shm, status and lock files too."""
        return {str(p.relative_to(folder)): os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
                for p in sorted(folder.rglob("*"))}

    def _call(self, command, vault, db, index):
        """(exit code, what it said) of the command line, inside this process."""
        script, argv = self.COMMANDS[command]
        said, code = io.StringIO(), 0
        with patch.object(sys, "argv", [script] + [a.format(vault=vault, db=db, index=index) for a in argv]), \
             contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                runpy.run_path(str(HERE / script), run_name="__main__")
            except SystemExit as e:
                code = e.code
                if isinstance(code, str):
                    print(code, file=sys.stderr)
                    code = 1
        return code or 0, said.getvalue()

    def _refused(self, command, vault, db, index):
        before = self._files(index.parent)
        try:
            code, said = self._call(command, vault, db, index)
        except Exception as e:  # a Traceback for the user
            self.fail(f"{type(e).__name__}: {e}")
        self.assertNotEqual(code, 0, said)
        self.assertEqual(self._files(index.parent), before)
        self.assertIn("index left unchanged", said)
        if command.startswith("cli"):
            self.assertEqual(code, 2)

    def test_whatever_the_index_folder_holds_stays(self):
        for db in ("missing", "empty", "zero bytes"):
            for held, files in VECTORS.items():
                for command in self.COMMANDS:
                    with self.subTest(db=db, held=held, command=command):
                        self._refused(command, *self._place(files, db))

    def test_a_database_that_cannot_be_read_or_is_old_stays(self):
        for db in ("not a database", "one table", "communities", "entities_fts", "not closed, with rows", "cut off"):
            for command in self.COMMANDS:
                if command.endswith("no --db"):
                    continue
                with self.subTest(db=db, command=command):
                    self._refused(command, *self._place({}, db))

    def test_notes_that_cannot_be_read_are_no_notes(self):
        """No permission, a cloud drive that is offline, or no text the engine can read: the names are there and nothing else."""
        for why, command in itertools.product(("no permission", "utf-16", "breaks off after good words"), self.COMMANDS):
            with self.subTest(why=why, command=command):
                vault, db, index = self._place(VECTORS["vectors and names"], "communities")
                (vault / "new.md").write_bytes({"utf-16": "words".encode("utf-16"),
                                                "breaks off after good words": b"good words " * 2000 + b"\xff\xfe\x80"}.get(why, b"a\n"))
                if why == "no permission":
                    (vault / "new.md").chmod(0)
                files = self._files
                with patch.object(self, "_files", lambda _: files(index)):  # the note itself cannot be read here either
                    self._refused(command, vault, db, index)

    def test_an_update_deletes_nothing_when_it_could_read_nothing(self):
        """The last look is the reading itself, whatever was seen before it."""
        vault, db, index = self._place({}, "communities")
        conn = get_connection(str(db))
        conn.execute("INSERT INTO note_graph_state (note_path, content_hash, frontmatter_hash) VALUES ('old.md', 'c', 'f')")
        conn.commit()
        (vault / "new.md").write_text("words\n", encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=OSError("gone")), patch.object(vault_filter, "check_vault"), \
             self.assertRaises(vault_filter.VaultUnavailable):
            incremental.detect_changes(conn, vault)
        close_connection(conn)

    def test_a_note_that_cannot_be_read_now_keeps_its_vector(self):
        vault, db, index = self._place({})
        for name in ("a.md", "b.md"):
            (vault / name).write_text("words\n", encoding="utf-8")
        with patch.object(embedding_index, "_get_model", return_value=_Model()), contextlib.redirect_stdout(io.StringIO()):
            embedding_index.build_index(str(vault), str(db), str(index))
            before = self._files(index)
            os.utime(vault / "a.md", (5, 5))
            (vault / "a.md").chmod(0)
            embedding_index.build_index(str(vault), str(db), str(index))
        self.assertEqual(self._files(index), before)

    def _built(self, notes):
        """A vault with these notes, and its index with vectors."""
        vault, db, index = self._place({})
        for name, text in notes.items():
            (vault / name).parent.mkdir(parents=True, exist_ok=True)
            (vault / name).write_text(text, encoding="utf-8")
        with patch.object(embedding_index, "_get_model", return_value=_Model()):
            self.assertEqual(self._call("cli build --skip-embeddings", vault, db, index)[0], 0)
            with contextlib.redirect_stdout(io.StringIO()):
                embedding_index.build_index(str(vault), str(db), str(index))
        return vault, db, index

    def _indexed(self, db, index):
        """The notes in the graph index and in the vector index."""
        conn = sqlite3.connect(str(db))
        try:
            graph = {r[0] for r in conn.execute("SELECT note_path FROM note_graph_state")}
        finally:
            conn.close()
        return graph, {n["note_path"] for n in json.loads((index / "embedding_meta.json").read_text())["notes"]}

    def _update(self, vault, db, index):
        with patch.object(embedding_index, "_get_model", return_value=_Model()):
            code, said = self._call("cli update", vault, db, index)
            self.assertEqual(code, 0, said)
            with contextlib.redirect_stdout(io.StringIO()):
                embedding_index.build_index(str(vault), str(db), str(index))
        self.assertEqual(np.load(index / "embeddings.npy").shape[0], len(self._indexed(db, index)[1]))

    def test_a_note_leaves_the_index_only_when_it_is_really_gone(self):
        notes = {"top.md": "# top\n", "sub/one.md": "# one\n[[top]]\n", "sub/two.md": "# two\n[[top]]\n"}
        real = vault_filter.walk_vault_md
        for what, do, left in (
            ("deleted", lambda v: (v / "sub/one.md").unlink(), {"top.md", "sub/two.md"}),
            ("folder deleted", lambda v: shutil.rmtree(v / "sub"), {"top.md"}),
            ("folder moved", lambda v: (v / "sub").rename(v / "new"), {"top.md", "new/one.md", "new/two.md"}),
            ("other capitals", lambda v: (v / "top.md").rename(v / "Top.md"), {"Top.md", "sub/one.md", "sub/two.md"}),
            ("folder in other capitals", lambda v: (v / "sub").rename(v / "Sub"), {"top.md", "Sub/one.md", "Sub/two.md"}),
            ("other capitals in the ending", lambda v: (v / "top.md").rename(v / "top.MD"), {"sub/one.md", "sub/two.md"}),
            ("archived", lambda v: (v / "sub").rename(v / "_archive_sub"), {"top.md"}),
            ("now a link to nothing", lambda v: ((v / "top.md").unlink(), (v / "top.md").symlink_to("/nowhere")), {"sub/one.md", "sub/two.md"}),
            ("folder cannot be opened", lambda v: (v / "sub").chmod(0), set(notes)),
        ):
            with self.subTest(what=what):
                vault, db, index = self._built(notes)
                self.addCleanup(lambda v=vault: (v / "sub").exists() and (v / "sub").chmod(0o755))
                do(vault)
                self._update(vault, db, index)
                self.assertEqual(self._indexed(db, index), (left, left))
        for old, new in (("library", "Library"), ("_Archive", "_archive")):
            with self.subTest(what="now a folder that is left out", new=new):
                vault, db, index = self._built({"top.md": "# top\n", old + "/one.md": "# one\n"})
                if (vault / new).exists() and not (vault / new).samefile(vault / old):  # Linux: two folders
                    (vault / old / "one.md").rename(vault / new / "one.md")
                else:
                    (vault / old).rename(vault / new)
                self._update(vault, db, index)
                self.assertEqual(self._indexed(db, index), ({"top.md"}, {"top.md"}))
        with self.subTest(what="letters written another way"):
            vault, db, index = self._built({"t\u00f3p.md": "# top\n"})
            (vault / "t\u00f3p.md").rename(vault / "to\u0301p.md")
            self._update(vault, db, index)
            self.assertEqual(self._indexed(db, index), ({"to\u0301p.md"}, {"to\u0301p.md"}))
        with self.subTest(what="a copy by both rules"):
            vault, db, index = self._built({"Tofu_Wiki/c (zet-version).md": "# c\n"})
            for name in ("c.md", "Tofu_Wiki/c.md"):
                (vault / name).write_text("# c\n", encoding="utf-8")
            self._update(vault, db, index)
            self.assertEqual(self._indexed(db, index), ({"c.md"}, {"c.md"}))
        with self.subTest(what="missed in the list once"):
            vault, db, index = self._built(notes)
            missed = lambda v: [f for f in real(v) if "sub" not in f.parts]
            with patch.object(vault_filter, "walk_vault_md", missed):
                self._update(vault, db, index)
            self.assertEqual(self._indexed(db, index), (set(notes), set(notes)))

    def test_force_brings_the_index_back_when_the_vault_goes_during_the_work(self):
        notes = {"a.md": "# a\n[[b]]\n", "b.md": "# b\n[[a]]\n", "c.md": "# c\n"}
        read = Path.read_text
        for command in ("cli bootstrap --force", "bootstrap.py --force"):
            for good in (0, 1, 2):
                with self.subTest(command=command, good_reads_after_the_look=good):
                    vault, db, index = self._built(notes)
                    rows = lambda: [sqlite3.connect(str(db)).execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3").fetchall()
                                    for t in ("entities", "relationships", "note_graph_state")]
                    before, cleared, count = rows(), [], []

                    def going(path, *args, **kwargs):
                        if path.suffix == ".md" and cleared:
                            count.append(path)
                            if len(count) > good:
                                raise OSError("the drive is gone")
                        return read(path, *args, **kwargs)
                    out = io.StringIO()
                    write = out.write
                    out.write = lambda text: (cleared.append(1) if "Building the index anew" in text else None, write(text))[1]
                    script, argv = self.COMMANDS[command]
                    code = 0
                    with patch.object(sys, "argv", [script] + [a.format(vault=vault, db=db, index=index) for a in argv]), \
                         patch.object(Path, "read_text", going), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                        # the second look does not see it either
                        with patch.object(vault_filter, "can_be_read", return_value=True):
                            try:
                                runpy.run_path(str(HERE / script), run_name="__main__")
                            except SystemExit as e:
                                code = e.code
                    self.assertTrue(cleared)
                    self.assertNotIn(code, (0, None), out.getvalue())
                    self.assertIn("index left unchanged", out.getvalue() + str(code))
                    self.assertEqual(rows(), before)

    def test_force_brings_the_index_back_when_the_whole_folder_goes(self):
        notes = {f"{n}.md": f"# {n}\n[[a]]\n" for n in "abcdef"}
        read = Path.read_text
        for command, left, good in itertools.product(("cli bootstrap --force", "bootstrap.py --force"), ("nothing", "an empty folder"), (1, 3, 5)):
            with self.subTest(command=command, left=left, notes_read_again=good):
                vault, db, index = self._built(notes)
                before, count, out = self._indexed(db, index), [], io.StringIO()

                def going(path, *args, **kwargs):
                    if path.suffix == ".md" and "Starting extraction" in out.getvalue():
                        count.append(path)
                        if len(count) == good + 1:
                            vault.rename(index.parent / "away")
                            if left == "an empty folder":
                                vault.mkdir()
                    return read(path, *args, **kwargs)
                script, argv = self.COMMANDS[command]
                code = 0
                with patch.object(sys, "argv", [script] + [a.format(vault=vault, db=db, index=index) for a in argv]), \
                     patch.object(Path, "read_text", going), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    try:
                        runpy.run_path(str(HERE / script), run_name="__main__")
                    except SystemExit as e:
                        code = e.code
                self.assertGreater(len(count), good)
                self.assertNotIn(code, (0, None), out.getvalue())
                self.assertEqual(self._indexed(db, index), before)

    def test_force_beside_an_old_index_without_anything_in_it(self):
        for command in ("cli bootstrap --force", "bootstrap.py --force"):
            with self.subTest(command=command):
                vault, db, index = self._built({"a.md": "# a\n"})
                self._old_index(index, "holds nothing")
                before = self._indexed(db, index)
                code, said = self._call(command, vault, db, index)
                self.assertIn(code, (0, None), said)
                self.assertEqual(self._indexed(db, index), before)

    def test_force_builds_anew(self):
        for command in ("cli bootstrap --force", "bootstrap.py --force"):
            with self.subTest(command=command):
                vault, db, index = self._built({"a.md": "# a\n", "b.md": "# b\n"})
                (vault / "b.md").unlink()
                (vault / "c.md").write_text("# c\n", encoding="utf-8")
                code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 0, said)
                self.assertEqual(self._indexed(db, index)[0], {"a.md", "c.md"})

    def test_a_note_that_is_no_text_any_more_keeps_what_the_index_has(self):
        for why in ("no text", "no permission"):
            with self.subTest(why=why):
                vault, db, index = self._built({"a.md": "# a\n[[b]]\n", "b.md": "# b\n"})
                before = self._files(index)
                (vault / "b.md").write_bytes(b"# b\n\xff\xfe new words")
                os.utime(vault / "b.md", (5, 5))
                if why == "no permission":
                    (vault / "b.md").chmod(0)
                self._update(vault, db, index)
                self.assertEqual(self._files(index), before)
                (vault / "b.md").chmod(0o644)
                (vault / "b.md").write_text("# b\nnew words\n", encoding="utf-8")
                self._update(vault, db, index)
                now = {n["note_path"]: n["mtime"] for n in json.loads((index / "embedding_meta.json").read_text())["notes"]}
                self.assertEqual(now["b.md"], (vault / "b.md").stat().st_mtime)

    def test_force_beside_a_good_old_index_keeps_the_notes(self):
        for command, b in itertools.product(("cli bootstrap --force", "bootstrap.py --force"), ("as it was", "no text", "deleted")):
            with self.subTest(command=command, b=b):
                vault, db, index = self._built({"a.md": "# a\n[[b]]\n", "b.md": "# b\n"})
                self._old_index(index, "good")
                before = self._indexed(db, index)
                if b == "no text":
                    (vault / "b.md").write_bytes(b"# b\n\xff\xfe")
                elif b == "deleted":
                    (vault / "b.md").unlink()
                code, said = self._call(command, vault, db, index)
                self.assertEqual(code in (0, None), b != "no text", said)
                self.assertEqual(self._indexed(db, index)[0], {"a.md"} if b == "deleted" else before[0])

    def test_other_names_of_a_note_stay(self):
        """entity_aliases holds the names from the note's header, and names somebody added by hand."""
        def look(db):
            conn = sqlite3.connect(str(db))
            try:
                return (conn.execute("SELECT entity_id, alias_name, alias_type FROM entity_aliases ORDER BY 2").fetchall(),
                        conn.execute("SELECT COUNT(*) FROM relationships WHERE source_note = 'kim.md'").fetchone()[0],
                        conn.execute("SELECT COUNT(*) FROM entity_aliases WHERE entity_id NOT IN (SELECT id FROM entities)").fetchone()[0])
            finally:
                conn.close()
        for command, change in itertools.product(("cli update", "incremental.py", "cli bootstrap --force", "bootstrap.py --force"), ("edited", "deleted")):
            with self.subTest(command=command, change=change):
                vault, db, index = self._built({"kim.md": "---\naliases: [KD]\n---\n# Kim\n[[lee]] [[plan]]\n", "lee.md": "# lee\n[[plan]]\n"})
                self.assertEqual(self._call("cli sync --direction to-db", vault, db, index)[0], 0)
                conn = sqlite3.connect(str(db))
                conn.execute("INSERT INTO entity_aliases (entity_id, alias_name) SELECT entity_id, 'by hand' FROM entity_aliases LIMIT 1")
                conn.commit()
                conn.close()
                names, links, _ = look(db)
                self.assertEqual((len(names), links), (2, 2))
                if change == "edited":
                    with open(vault / "kim.md", "a", encoding="utf-8") as note:
                        note.write("[[park]]\n")
                else:
                    (vault / "kim.md").unlink()
                code, said = self._call(command, vault, db, index)
                self.assertIn(code, (0, None), said)
                self.assertNotIn("'errors': 1", said)
                self.assertEqual(look(db), (names, 3, 0) if change == "edited" else ([], 0, 0))

    def test_links_with_a_meaning_stay(self):
        """Relations somebody gave a meaning (parent, cites ...) are not in the notes' text: no reading brings them back."""
        def look(db):
            conn = sqlite3.connect(str(db))
            try:
                return {r[0] for r in conn.execute("SELECT r.id FROM relationships r JOIN entities a ON a.id = r.source_id "
                                                   "JOIN entities b ON b.id = r.target_id WHERE r.type = 'parent'")}
            finally:
                conn.close()
        for command, change, names, others in itertools.product(("cli update", "incremental.py", "cli bootstrap --force", "bootstrap.py --force"),
                                                        ("edited", "deleted"), ("", "aliases: [KD]\n"), ({"of lee", "of no note"}, {"of no note"}, set())):
            with self.subTest(command=command, change=change, names=names, others=others):
                every = {"of kim", "to a word of its own"} | others
                vault, db, index = self._built({"kim.md": f"---\n{names}tags: [t]\n---\n# Kim\n[[lee]]\n", "lee.md": "# lee\n[[plan]]\n"})
                self.assertEqual(self._call("cli sync --direction to-db", vault, db, index)[0], 0)
                conn = sqlite3.connect(str(db))
                entity = lambda note: conn.execute("SELECT id FROM entities WHERE lower(name) = ?", (note[:-3],)).fetchone()[0]
                kim, lee = entity("kim.md"), entity("lee.md")
                conn.execute("INSERT INTO entities (id, name, type) VALUES ('w', 'a word', 'concept')")
                for name, a, b, note in (("of kim", kim, lee, "kim.md"), ("of lee", lee, kim, "lee.md"),
                                         ("of no note", kim, lee, None), ("to a word of its own", kim, "w", "kim.md")):
                    if name in every:
                        conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) VALUES (?, ?, ?, 'parent', ?)", (name, a, b, note))
                conn.commit()
                conn.close()
                self.assertEqual(look(db), every)
                if change == "edited":
                    with open(vault / "kim.md", "a", encoding="utf-8") as note:
                        note.write("one more line\n")
                else:
                    (vault / "kim.md").unlink()
                code, said = self._call(command, vault, db, index)
                self.assertIn(code, (0, None), said)
                self.assertEqual(look(db), every if change == "edited" else others)
                self.assertEqual(self._indexed(db, index)[0], {"kim.md", "lee.md"} if change == "edited" else {"lee.md"})

    def _links(self, db):
        conn = sqlite3.connect(str(db))
        try:
            return sorted(tuple(r) for r in conn.execute(
                "SELECT a.name, r.type, b.name, r.source_note FROM relationships r JOIN entities a ON a.id = r.source_id JOIN entities b ON b.id = r.target_id"))
        finally:
            conn.close()

    WRITERS = ("cli update", "incremental.py", "cli bootstrap --force", "bootstrap.py --force", "cli build --skip-embeddings")

    def test_what_is_taken_out_of_a_note_leaves_the_index(self):
        text = "---\nparent: \"[[{0} team]]\"\n---\n# Kim\n[[lee]] #{0}\n\n## 참고\n[[{0} book]]\n"
        for command, other in itertools.product(self.WRITERS, ("# lee\n", "# lee\n[[kim]]\n")):
            with self.subTest(command=command, other=other):
                vault, db, index = self._built({"kim.md": text.format("old"), "lee.md": other})
                for word in ("older", "new"):
                    (vault / "kim.md").write_text(text.format(word), encoding="utf-8")
                    code, said = self._call(command, vault, db, index)
                    self.assertIn(code, (0, None), said)
                fresh = self._built({"kim.md": text.format("new"), "lee.md": other})[1]
                self.assertEqual(self._links(db), self._links(fresh))

    def test_notes_of_one_name_keep_what_the_other_one_says(self):
        """They are one entity and share the relation: it goes when the last of them stops saying it."""
        said_by_both = "\n\n## 참고\n[[lee]] #project\n"
        for command, change, (first, second) in itertools.product(self.WRITERS, ("edited", "deleted", "both"), (("a", "b"), ("b", "a"))):
            with self.subTest(command=command, change=change, first=first):
                notes = {"a/README.md": "# A" + said_by_both, "b/README.md": "# B" + said_by_both, "lee.md": "# lee\n[[README]]\n"}
                vault, db, index = self._built(notes)
                if change == "deleted":
                    del notes[f"{first}/README.md"]
                    (vault / first / "README.md").unlink()
                else:
                    for folder in (first, second) if change == "both" else (first,):
                        notes[f"{folder}/README.md"] = "# nothing\n"
                        (vault / folder / "README.md").write_text("# nothing\n", encoding="utf-8")
                code, said = self._call(command, vault, db, index)
                self.assertIn(code, (0, None), said)
                fresh = self._links(self._built(notes)[1])
                self.assertEqual({row[:3] for row in self._links(db)}, {row[:3] for row in fresh})
                self.assertEqual(len(fresh), 1 if change == "both" else 3)

    def test_one_note_goes_while_another_of_its_name_changes(self):
        """All between two updates: the one that goes held the relation for both, or its place is taken by the other."""
        says = "# A\n[[lee]] #project\n"
        for command, (first, second), change in itertools.product(self.WRITERS, (("a", "b"), ("b", "a")), ("edited", "moved there", "moved away")):
            with self.subTest(command=command, first=first, change=change):
                there, here = f"{first}/README.md", f"{second}/README.md"
                vault, db, index = self._built({there: says if change == "edited" else "# A\n", here: "# B\n" if change == "edited" else says, "lee.md": "# lee\n"})
                (vault / there).unlink()
                if change == "edited":
                    (vault / here).write_text(says, encoding="utf-8")
                else:
                    (vault / "c").mkdir()
                    here = (vault / here).rename(vault / (there if change == "moved there" else "c/README.md")).relative_to(vault).as_posix()
                code, said = self._call(command, vault, db, index)
                self.assertIn(code, (0, None), said)
                self.assertEqual(self._links(db), self._links(self._built({here: says, "lee.md": "# lee\n"})[1]))

    def test_a_link_that_got_its_meaning_later_keeps_it(self):
        """relabel/ gives a plain link another type under the number it has."""
        for command, names, edited in itertools.product(self.WRITERS, ("", "aliases: [KD]\n"), (False, True)):
            with self.subTest(command=command, names=names, edited=edited):
                vault, db, index = self._built({"kim.md": f"---\n{names}tags: [t]\n---\n# Kim\n\n## 관련\n[[lee]]\n", "lee.md": "# lee\n"})
                self.assertEqual(self._call("cli sync --direction to-db", vault, db, index)[0], 0)
                conn = sqlite3.connect(str(db))
                self.assertEqual(conn.execute("UPDATE relationships SET type = 'cites' WHERE type = 'related_to'").rowcount, 1)
                conn.commit()
                conn.close()
                before = self._links(db)
                if edited:
                    with open(vault / "kim.md", "a", encoding="utf-8") as note:
                        note.write("one more line\n")
                code, said = self._call(command, vault, db, index)
                self.assertIn(code, (0, None), said)
                self.assertEqual(self._links(db), before)

    def test_a_relation_with_another_type_keeps_all_that_was_written_with_it(self):
        """Its words can look like a link, and the note can write that link in another way later."""
        given = ("cites", 0.35, "[[lee]]", 0.45)
        for command, text in itertools.product(self.WRITERS, ("# kim\none more line\n[[lee]]\n", "# kim\n[[LEE]]\n", "# kim\nno link\n")):
            with self.subTest(command=command, text=text):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    changed = conn.execute("UPDATE relationships SET type = ?, strength = ?, evidence_text = ?, confidence = ?", given).rowcount
                    conn.commit()
                    self.assertEqual(changed, 1)
                    (vault / "kim.md").write_text(text, encoding="utf-8")
                    code, said = self._call(command, vault, db, index)
                    self.assertIn(code, (0, None), said)
                    self.assertIn(given, conn.execute("SELECT type, strength, evidence_text, confidence FROM relationships").fetchall())

    def test_a_build_over_an_index_does_not_call_done_what_failed(self):
        """A build does first what an update does. When that fails for a note, the build says so, and the next
        update or build ends where one without a failure ends."""
        import incremental
        head = "---\ngraph_connections: [{0}]\n---\n# kim\n{1}\n"
        notes = {"kim.md": head.format('"lee (cites)", "park (next)"', "[[lee]]"), "lee.md": "# lee\n"}
        cases = {
            "moved": (lambda v: ((v / "sub").mkdir(), (v / "kim.md").rename(v / "sub/kim.md"))),
            "moved and edited": (lambda v: ((v / "sub").mkdir(), (v / "kim.md").unlink(),
                                            (v / "sub/kim.md").write_text(head.format('"lee (cites)"', "[[choi]]"), encoding="utf-8"))),
            "edited": (lambda v: (v / "kim.md").write_text(head.format('"lee (cites)"', "[[choi]]"), encoding="utf-8")),
            "deleted": (lambda v: (v / "kim.md").unlink()),
        }
        real = incremental._all_or_nothing

        @contextlib.contextmanager
        def failing(conn):
            with real(conn):
                yield
                raise sqlite3.OperationalError("disk I/O error")
        for (name, change), then in itertools.product(cases.items(), ("cli update", "cli build --skip-embeddings")):
            with self.subTest(change=name, then=then):
                ends = []
                for fails in (False, True):
                    vault, db, index = self._built(notes)
                    self._call("cli sync --direction to-db", vault, db, index)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) SELECT 'hand', a.id, b.id, 'supports', 'kim.md' "
                                     "FROM entities a, entities b WHERE a.name = 'kim' AND b.name = 'lee'")
                        conn.commit()
                    change(vault)
                    if fails:
                        with patch.object(incremental, "_all_or_nothing", failing):
                            code, said = self._call("cli build --skip-embeddings", vault, db, index)
                        self.assertEqual(code, 1, said)
                        self.assertIn("kim.md", said)
                    code, said = self._call(then, vault, db, index)
                    self.assertEqual(code, 0, said)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        ends.append(self._whole(conn))
                self.assertEqual(ends[0], ends[1])
                self.assertEqual("hand" in {row[0] for row in ends[1][2]}, name != "deleted")

    def test_a_note_that_changes_while_a_build_runs_is_left_to_the_next_update(self):
        import entity_extractor, incremental
        head = "---\ngraph_connections: [{0}]\n---\n# kim\n{1}\n"
        changes = {
            "moved": (lambda v: ((v / "sub").mkdir(), (v / "kim.md").rename(v / "sub/kim.md"))),
            "edited": (lambda v: (v / "kim.md").write_text(head.format('"lee (cites)"', "[[choi]]"), encoding="utf-8")),
            "deleted": (lambda v: (v / "kim.md").unlink()),
        }
        moments = {"after the changes were looked for": (incremental, "detect_changes"), "after the notes were listed": (entity_extractor, "set_note_path_cache")}
        for (name, change), (moment, place) in itertools.product(changes.items(), moments.items()):
            with self.subTest(change=name, moment=moment):
                real = getattr(*place)
                ends = []
                for during in (False, True):
                    vault, db, index = self._built({"kim.md": head.format('"lee (cites)", "park (next)"', "[[lee]]"), "lee.md": "# lee\n"})
                    self._call("cli sync --direction to-db", vault, db, index)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) SELECT 'hand', a.id, b.id, 'supports', 'kim.md' "
                                     "FROM entities a, entities b WHERE a.name = 'kim' AND b.name = 'lee'")
                        conn.commit()

                    def then_somebody_writes(*args, **kwargs):
                        found = real(*args, **kwargs)
                        change(vault)
                        return found
                    if during:
                        with patch.object(*place, then_somebody_writes):
                            code, said = self._call("cli build --skip-embeddings", vault, db, index)
                        self.assertEqual(code, 0, said)
                    else:
                        change(vault)
                    code, said = self._call("cli update", vault, db, index)
                    self.assertEqual(code, 0, said)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        ends.append(self._whole(conn))
                self.assertEqual(ends[0], ends[1])

    def _with_hand(self, notes, note, *names):
        """An index of these notes with relations that somebody added to one of them."""
        vault, db, index = self._built(notes)
        self._call("cli sync --direction to-db", vault, db, index)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            for name in names:
                conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) SELECT ?, a.id, b.id, 'supports', ? "
                             "FROM entities a, entities b WHERE a.name = 'kim' AND b.name = 'lee'", (name, note))
            conn.execute("INSERT INTO reified_relationships (id, event_type, participant_ids, source_note) VALUES ('own event', 'met', '[]', ?)", (note,))
            conn.commit()
        return vault, db, index

    def test_a_note_that_is_moved_while_the_folder_is_read(self):
        """The folder of the old place was read before the move and that of the new place after it: both are listed."""
        import vault_filter
        real = vault_filter.walk_vault_md
        for first, then, edited in itertools.product(("cli build --skip-embeddings", "cli update"),
                                                     ("cli update", "cli build --skip-embeddings", "cli bootstrap --force"), (False, True)):
            for listing in (1, 2, 3):
                with self.subTest(first=first, then=then, edited=edited, listing=listing):
                    vault, db, index = self._with_hand({"a/kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"}, "a/kim.md", "hand")
                    count = [0]

                    def walk(folder):
                        found = list(real(folder))
                        count[0] += 1
                        if count[0] == listing:
                            (vault / "z").mkdir()
                            (vault / "a/kim.md").rename(vault / "z/kim.md")
                            if edited:
                                (vault / "z/kim.md").write_text("# kim\n[[park]]\n", encoding="utf-8")
                            found.append(vault / "z/kim.md")
                        return found
                    with patch.object(vault_filter, "walk_vault_md", walk):
                        self._call(first, vault, db, index)
                    if count[0] < listing:
                        continue  # this command does not read it so often
                    code, said = self._call(then, vault, db, index)
                    self.assertEqual(code, 0, said)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        self.assertEqual(conn.execute("SELECT id, source_note FROM relationships WHERE type = 'supports'").fetchall(), [("hand", "z/kim.md")])
                        self.assertEqual(conn.execute("SELECT source_note FROM reified_relationships WHERE id = 'own event'").fetchall(), [("z/kim.md",)])
                        self.assertEqual({row[0] for row in conn.execute("SELECT note_path FROM note_graph_state")}, {"z/kim.md", "lee.md"})
                        self.assertEqual(conn.execute("SELECT e.name FROM relationships r JOIN entities e ON e.id = r.target_id WHERE r.type = 'mentions'").fetchall(),
                                         [("park" if edited else "lee",)])

    def test_what_was_added_goes_to_the_other_note_of_the_name(self):
        """Two notes of one name are one entity. A connection from a header goes only to one that has it too."""
        import vault_filter
        real = vault_filter.walk_vault_md
        head = "---\ngraph_connections: [{0}]\n---\n# kim\n"
        for then in ("cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
            # In this order everywhere: only the header of the note that was read first is looked at, and disks list them as they like.
            with self.subTest(then=then), patch.object(vault_filter, "walk_vault_md", lambda folder: sorted(real(folder))):
                vault, db, index = self._with_hand({"a/kim.md": head.format('"lee (cites)", "park (next)"'), "b/kim.md": "# kim\n",
                                                    "c/kim.md": head.format('"lee (cites)"'), "lee.md": "# lee\n"}, "a/kim.md", "hand")
                (vault / "a/kim.md").unlink()
                code, said = self._call(then, vault, db, index)
                self.assertEqual(code, 0, said)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual(set(conn.execute("SELECT type, source_note FROM relationships")), {("supports", "b/kim.md"), ("cites", "c/kim.md")})
                (vault / "b/kim.md").unlink()
                (vault / "c/kim.md").unlink()
                code, said = self._call(then, vault, db, index)
                self.assertEqual(code, 0, said)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual(conn.execute("SELECT * FROM relationships").fetchall(), [])
                    self.assertEqual(conn.execute("SELECT * FROM reified_relationships").fetchall(), [])

    def test_a_note_that_could_not_be_written_is_named_whenever_it_fails(self):
        import entity_extractor
        real = entity_extractor.save_to_db

        def failing(conn, entities, relationships, note_path, *rest):
            real(conn, entities, relationships, note_path, *rest)
            if note_path == "new.md":
                raise sqlite3.OperationalError("disk I/O error")
        for there, command in itertools.product((True, False), ("cli build --skip-embeddings", "cli bootstrap --force", "bootstrap.py --force")):
            with self.subTest(there=there, command=command):
                vault, db, index = self._built({"lee.md": "# lee\n"}) if there else self._place({})
                (vault / "lee.md").write_text("# lee\n", encoding="utf-8")
                (vault / "new.md").write_text("# new\n[[lee]]\n", encoding="utf-8")
                with patch.object(entity_extractor, "save_to_db", failing):
                    code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 1, said)
                self.assertIn("1 note(s) could not be written into the index, or not completely: new.md", said)
                code, said = self._call("cli update", vault, db, index)
                self.assertEqual(code, 0, said)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual({row[0] for row in conn.execute("SELECT note_path FROM note_graph_state")}, {"lee.md", "new.md"})

    def test_a_build_says_so_when_the_other_note_of_a_name_could_not_be_read_again(self):
        import incremental
        vault, db, index = self._built({"a/kim.md": "# kim\n[[lee]]\n", "b/kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
        (vault / "a/kim.md").unlink()
        with patch.object(incremental, "_read_namesakes_again", side_effect=sqlite3.OperationalError("disk I/O error")):
            code, said = self._call("cli build --skip-embeddings", vault, db, index)
        self.assertEqual(code, 1, said)
        self.assertIn("not completely: b/kim.md", said)
        code, said = self._call("cli build --skip-embeddings", vault, db, index)
        self.assertEqual(code, 0, said)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            self.assertEqual(conn.execute("SELECT type, source_note FROM relationships").fetchall(), [("mentions", "b/kim.md")])

    def test_a_note_that_goes_to_a_folder_read_before_it_is_not_deleted(self):
        """The folder of the new place was read before the move and that of the old one after it: neither has it."""
        import vault_filter
        real = vault_filter.walk_vault_md
        for command in ("cli update", "cli build --skip-embeddings"):
            with self.subTest(command=command):
                vault, db, index = self._with_hand({"z/kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"}, "z/kim.md", "hand")
                moves = [None]

                def walk(folder):
                    if moves:
                        moves.pop()
                        found = [f for f in real(folder) if f.name != "kim.md"]
                        (vault / "a").mkdir()
                        (vault / "z/kim.md").rename(vault / "a/kim.md")
                        return found
                    return real(folder)
                with patch.object(vault_filter, "walk_vault_md", walk):
                    code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 0, said)
                self._call("cli update", vault, db, index)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual(conn.execute("SELECT id, source_note FROM relationships WHERE type = 'supports'").fetchall(), [("hand", "a/kim.md")])

    def test_a_note_whose_name_is_written_in_parts_after_the_move(self):
        """Programs on a Mac write 회의록.md in parts (NFD) when they move it; most files have it whole (NFC)."""
        import unicodedata
        whole, parts = (unicodedata.normalize(form, "회의록") for form in ("NFC", "NFD"))
        for (before, after), then in itertools.product(((whole, parts), (parts, whole), (parts, parts)), ("cli update", "cli build --skip-embeddings", "cli bootstrap --force")):
            with self.subTest(then=then, after=len(after), before=len(before)):
                vault, db, index = self._built({f"a/{before}.md": "[[lee]]\n", "lee.md": f"[[{whole}]]\n"})
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) VALUES ('hand', ?, ?, 'supports', ?)",
                                 (entity_extractor._entity_id(before), entity_extractor._entity_id("lee"), f"a/{before}.md"))
                    conn.commit()
                (vault / f"a/{before}.md").unlink()
                (vault / "b").mkdir()
                (vault / f"b/{after}.md").write_text("[[lee]]\n", encoding="utf-8")
                for command in (then, "cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
                    code, said = self._call(command, vault, db, index)
                    self.assertEqual(code, 0, said)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        self.assertEqual([unicodedata.normalize("NFC", row[0]) for row in conn.execute("SELECT source_note FROM relationships WHERE id = 'hand'")], [f"b/{whole}.md"])
                        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    HAND = ("SELECT id, type, evidence_text, source_note FROM relationships WHERE type = 'supports' OR evidence_text = 'my words'",
            "SELECT id, event_type, source_note FROM reified_relationships WHERE event_type = 'met'",
            "SELECT e.name, a.alias_name FROM entity_aliases a JOIN entities e ON e.id = a.entity_id WHERE a.alias_type = 'manual'")

    def _with_all_kinds(self, note="0/kim.md"):
        """Everything that somebody can add to a note: a relation, a type of a link, an event, another name."""
        vault, db, index = self._with_hand({note: "# kim\n[[lee]] [[park]]\n", "lee.md": "# lee\n", "park.md": "# park\n"}, note, "hand")
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            conn.execute("UPDATE relationships SET type = 'precedes', evidence_text = 'my words', strength = 0.9 WHERE type = 'mentions' AND target_id = ?", (entity_extractor._entity_id("park"),))
            conn.execute("INSERT INTO entity_aliases (entity_id, alias_name, alias_type) VALUES (?, 'by hand', 'manual')", (entity_extractor._entity_id("kim"),))
            conn.commit()
        return vault, db, index

    def _hand(self, db):
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            return [sorted(tuple(str(x).rsplit("/", 1)[-1] for x in row) for row in conn.execute(query)) for query in self.HAND]

    def test_a_note_that_is_moved_at_every_look_at_the_folders(self):
        """However often it moves, and wherever the look misses it: what somebody added comes back with the note."""
        import vault_filter
        real = vault_filter.walk_vault_md
        commands = ("cli update", "incremental.py", "cli build --skip-embeddings", "cli bootstrap --force")
        for command, then, moves in itertools.product(commands, commands, (1, 2, 3, 4, 9)):
            with self.subTest(command=command, then=then, moves=moves):
                vault, db, index = self._with_all_kinds()
                before, place, left = self._hand(db), [0], [moves]

                def walk(folder):
                    found = real(folder)
                    if left[0]:  # it goes to a folder that was read before: not in this list
                        left[0] -= 1
                        (vault / str(place[0] + 1)).mkdir()
                        (vault / f"{place[0]}/kim.md").rename(vault / f"{place[0] + 1}/kim.md")
                        place[0] += 1
                        found = [f for f in found if f.name != "kim.md"]
                    return found
                with patch.object(vault_filter, "walk_vault_md", walk):
                    self._call(command, vault, db, index)
                    self._call(command, vault, db, index)
                code, said = self._call(then, vault, db, index)
                self.assertEqual(code, 0, said)
                self.assertEqual(self._hand(db), before)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual(conn.execute("SELECT note_path FROM note_graph_state WHERE note_path LIKE '%kim.md'").fetchall(), [(f"{place[0]}/kim.md",)])
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'set_aside'").fetchone():
                        self.assertEqual(conn.execute("SELECT * FROM set_aside").fetchall(), [])
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM relationships WHERE type = 'mentions'").fetchone(), (1,))

    def test_what_was_added_to_a_deleted_note(self):
        """It leaves the index, other commands leave it alone, and a note of that name gets it."""
        for command, back in itertools.product(("cli update", "cli build --skip-embeddings", "cli bootstrap --force"), repeat=2):
            with self.subTest(command=command, back=back):
                vault, db, index = self._with_all_kinds()
                before = self._hand(db)
                (vault / "0/kim.md").unlink()
                for step in (command, "cli update", "cli build --skip-embeddings", "cli bootstrap --force", "cli sync --direction to-db"):
                    self.assertEqual(self._call(step, vault, db, index)[0], 0)
                    self.assertEqual(self._hand(db), [[], [], []])
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        self.assertEqual(conn.execute("SELECT * FROM entities WHERE name = 'kim'").fetchall(), [])
                (vault / "kim.md").write_text("# kim\n[[lee]] [[park]]\n", encoding="utf-8")
                self.assertEqual(self._call(back, vault, db, index)[0], 0)
                self.assertEqual(self._hand(db), before)

    def test_force_that_cannot_write_a_note_says_so(self):
        """Not that the note cannot be read. The index is as it was, and the exit code that of a failed write."""
        real = sqlite3.connect

        class Failing(sqlite3.Connection):
            def execute(self, sql, *args):
                if "INTO note_graph_state" in sql and args and args[0][0] == bad[0]:
                    raise sqlite3.OperationalError("disk I/O error")
                return super().execute(sql, *args)
        for command, moved in itertools.product(("cli bootstrap --force", "bootstrap.py --force"), (False, True)):
            with self.subTest(command=command, moved=moved):
                vault, db, index = self._with_all_kinds()
                with contextlib.closing(real(str(db))) as conn:
                    before = sorted(conn.execute("SELECT id, type, source_note FROM relationships"))
                bad = ["0/kim.md"]
                if moved:
                    (vault / "0/kim.md").rename(vault / "kim.md")
                    bad = ["kim.md"]
                with patch.object(sqlite3, "connect", lambda *args, **kwargs: real(*args, **{"factory": Failing, **kwargs})):
                    code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 1, said)
                self.assertIn(f"could not be written into the index, or not completely: {bad[0]}", said)
                self.assertNotIn("cannot be read", said)
                self.assertIn("The index is left as it was.", said)
                with contextlib.closing(real(str(db))) as conn:
                    self.assertEqual(sorted(conn.execute("SELECT id, type, source_note FROM relationships")), before)

    def test_force_that_is_stopped_anywhere_leaves_the_index(self):
        """Ctrl-C or a failed write at each statement: the old index, or the whole new one."""
        real, count, stop = sqlite3.connect, [0], [0, None]

        def hit():
            count[0] += 1
            if count[0] == stop[0]:
                raise stop[1]

        class Stopping(sqlite3.Connection):
            def execute(self, *args):
                hit()
                return super().execute(*args)

            def executemany(self, *args):
                hit()
                return super().executemany(*args)

            def commit(self):
                hit()
                return super().commit()
        vault, db, index = self._with_all_kinds()
        (vault / "new.md").write_text("# new\n[[lee]]\n", encoding="utf-8")
        start, tables = db.read_bytes(), ("entities", "relationships", "reified_relationships", "entity_aliases", "note_graph_state", "set_aside")
        columns = {"entities": "id, name, source_note", "entity_aliases": "entity_id, alias_name", "note_graph_state": "note_path, content_hash"}

        def look():
            with contextlib.closing(real(str(db))) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                there = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
                return [sorted(conn.execute(f"SELECT {columns.get(table, '*')} FROM {table}"), key=str) if table in there else [] for table in tables]
        with contextlib.closing(real(str(db))) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        start, before = db.read_bytes(), look()
        temp = index.parent / "temp"
        temp.mkdir()
        with patch.object(sqlite3, "connect", lambda *args, **kwargs: real(*args, **{"factory": Stopping, **kwargs})), patch.object(tempfile, "tempdir", str(temp)):
            code, said = self._call("cli bootstrap --force", vault, db, index)
            self.assertEqual(code, 0, said)
            after, total = look(), count[0]
            self.assertNotEqual(before, after)
            for number, problem in itertools.product(range(1, total + 1), (KeyboardInterrupt(), sqlite3.OperationalError("disk I/O error"))):
                for part in ("-wal", "-shm"):
                    Path(f"{db}{part}").unlink(missing_ok=True)
                db.write_bytes(start)
                count[0], stop[:] = 0, [number, problem]
                try:
                    code, said = self._call("cli bootstrap --force", vault, db, index)
                except KeyboardInterrupt:
                    code, said = "stopped", ""
                with self.subTest(statement=number, problem=type(problem).__name__, said=said[-300:]):
                    now = look()
                    if code == 0:
                        self.assertEqual(now, after)
                    elif "new.md. Run it again" not in said:
                        self.assertEqual(now, before)
                    self.assertNotIn("Traceback", said)
                    self.assertEqual(list(temp.iterdir()), [])

    def test_what_is_set_aside_comes_back_to_the_right_place_or_stays_there(self):
        me = entity_extractor._entity_id
        relation = "INSERT INTO relationships (id, source_id, target_id, type, evidence_text, source_note) VALUES (?, ?, ?, 'knows', ?, ?)"
        aside = lambda db: self._rows(db, "SELECT table_name, note_name FROM set_aside ORDER BY 1, 2")
        for back in ("cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
            with self.subTest("an end that is not in the index", back=back):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
                self._rows(db, relation, "own", me("kim"), me("nobody"), "x", "kim.md")
                (vault / "kim.md").rename(vault.parent / "kim.md")
                self._call("cli update", vault, db, index)
                (vault.parent / "kim.md").rename(vault / "kim.md")
                for _ in range(2):
                    self.assertEqual(self._call(back, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT note_path FROM note_graph_state ORDER BY 1"), [("kim.md",), ("lee.md",)])
                self.assertEqual(aside(db), [("relationships", "kim")])
                self._rows(db, "INSERT INTO entities (id, name, type) VALUES (?, 'nobody', 'concept')", me("nobody"))
                self._call("cli build --skip-embeddings", vault, db, index)
                self.assertEqual(self._rows(db, "SELECT source_note FROM relationships WHERE id = 'own'"), [("kim.md",)])
            with self.subTest("the same id was used again", back=back):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n[[park]]\n"})
                self._rows(db, relation, "own", me("kim"), me("lee"), "first", "kim.md")
                (vault / "kim.md").unlink()
                self._call("cli update", vault, db, index)
                self._rows(db, relation, "own", me("lee"), me("park"), "second", "lee.md")
                (vault / "kim.md").write_text("# kim\n[[lee]]\n", encoding="utf-8")
                self.assertEqual(self._call(back, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT evidence_text FROM relationships WHERE id = 'own'"), [("second",)])
                self.assertEqual(aside(db), [("relationships", "kim")])
            with self.subTest("the other name of a tag is not that of a note", back=back):
                vault, db, index = self._built({"kim.md": "# kim\n#project\n", "lee.md": "# lee\n"})
                self._rows(db, "INSERT INTO entity_aliases (entity_id, alias_name, alias_type) VALUES (?, 'jobs', 'manual')", me("#tag:project"))
                (vault / "kim.md").write_text("# kim\n", encoding="utf-8")
                self._call("cli update", vault, db, index)
                self._call("cli bootstrap --force", vault, db, index)
                (vault / "project.md").write_text("# project\n[[lee]]\n", encoding="utf-8")
                self.assertEqual(self._call(back, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT * FROM entity_aliases"), [])
                (vault / "kim.md").write_text("# kim\n#project\n", encoding="utf-8")
                self.assertEqual(self._call(back, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT entity_id, alias_name FROM entity_aliases"), [(me("#tag:project"), "jobs")])
            with self.subTest("both ends go and come back", back=back):
                notes = {"kim.md": '---\ngraph_connections: ["park (cites)"]\n---\n# kim\n', "lee.md": '---\ngraph_connections: ["park (cites)"]\n---\n# lee\n', "park.md": "# park\n"}
                vault, db, index = self._built(notes)
                for name in ("kim", "lee"):
                    self._rows(db, "INSERT OR IGNORE INTO entities (id, name, type, source_note) VALUES (?, ?, 'concept', ?)", me(name), name, f"{name}.md")
                self._rows(db, relation, "own", me("kim"), me("lee"), "x", "kim.md")
                for name in ("kim", "lee"):
                    (vault / f"{name}.md").unlink()
                self._call("cli update", vault, db, index)
                for name in ("kim", "lee"):
                    (vault / f"{name}.md").write_text(notes[f"{name}.md"], encoding="utf-8")
                self.assertEqual(self._call(back, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT name, source_note FROM entities WHERE name IN ('kim', 'lee') ORDER BY 1"), [("kim", "kim.md"), ("lee", "lee.md")])
                self.assertEqual(aside(db), [])

    def test_what_could_not_come_back_does_so_with_the_next_update(self):
        for command in ("cli update", "incremental.py"):
            vault, db, index = self._with_all_kinds()
            before = self._hand(db)
            (vault / "0/kim.md").unlink()
            self._call("cli update", vault, db, index)
            (vault / "kim.md").write_text("# kim\n[[lee]] [[park]]\n", encoding="utf-8")
            import incremental
            with patch.object(incremental, "give_back", lambda *args: None):
                self._call("cli update", vault, db, index)
            self.assertNotEqual(self._hand(db), before)
            code, said = self._call(command, vault, db, index)
            self.assertIn("No changes", said)
            self.assertEqual((code, self._hand(db)), (0, before))

    def test_the_vault_and_the_index_change_while_force_works(self):
        import bootstrap
        real = bootstrap.main
        for meanwhile, column in itertools.product(("new", "moved", "changed", "deleted"), (False, True)):
            with self.subTest(meanwhile=meanwhile, column=column):
                vault, db, index = self._with_all_kinds()
                if column:
                    self._rows(db, 'ALTER TABLE relationships ADD COLUMN "my own" TEXT')
                    self._rows(db, """UPDATE relationships SET "my own" = 'x' WHERE id = 'hand'""")
                before = self._hand(db)

                def then(*args, **kwargs):
                    result = real(*args, **kwargs)
                    if meanwhile == "new":
                        (vault / "a.md").write_text("# a\n[[kim]]\n", encoding="utf-8")
                    elif meanwhile == "moved":
                        (vault / "0/kim.md").rename(vault / "kim.md")
                    elif meanwhile == "changed":
                        (vault / "0/kim.md").write_text("# kim\n[[lee]] [[zoo]]\n", encoding="utf-8")
                    else:
                        (vault / "lee.md").unlink()
                    with patch.object(bootstrap, "main", real):
                        self._call("cli update", vault, db, index)
                    return result
                with patch.object(bootstrap, "main", then):
                    code, said = self._call("cli bootstrap --force", vault, db, index)
                self.assertEqual(code, 0, said)
                self.assertEqual(self._hand(db), before)
                self.assertEqual({row[0] for row in self._rows(db, "SELECT note_path FROM note_graph_state")}, {str(f.relative_to(vault)) for f in vault_filter.walk_vault_md(vault)})
                self.assertIn("No changes detected", self._call("cli update", vault, db, index)[1])
                if column:
                    self.assertEqual(self._rows(db, """SELECT "my own" FROM relationships WHERE id = 'hand'"""), [("x",)])

    def test_a_name_that_was_added_again_does_not_cost_the_first_one(self):
        kim = entity_extractor._entity_id("kim")
        names = "SELECT alias_type, mine FROM entity_aliases WHERE alias_name = 'by hand' ORDER BY 1"
        for command, kind in itertools.product(("cli update", "incremental.py", "cli build --skip-embeddings", "cli bootstrap --force"), ("manual", "another kind", "frontmatter")):
            with self.subTest(command=command, kind=kind):
                vault, db, index = self._with_all_kinds()
                self._rows(db, "ALTER TABLE entity_aliases ADD COLUMN mine TEXT DEFAULT 'nothing'")
                self._rows(db, "UPDATE entity_aliases SET mine = 'my words'")
                (vault / "0/kim.md").unlink()
                self._call(command, vault, db, index)
                self._rows(db, "INSERT OR IGNORE INTO entities (id, name, type) VALUES (?, 'kim', 'concept')", kim)
                self.assertEqual(self._rows(db, names), [])
                self._rows(db, "INSERT INTO entity_aliases (entity_id, alias_name, alias_type) VALUES (?, 'by hand', ?)", kim, kind)
                (vault / "kim.md").write_text("# kim\n[[lee]] [[park]]\n", encoding="utf-8")
                for _ in range(2):
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                if kind != "frontmatter":  # that one is there: the first one waits
                    self.assertEqual(self._rows(db, names), [(kind, "nothing")])
                    self._rows(db, "DELETE FROM entity_aliases WHERE alias_name = 'by hand'")
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, names), [("manual", "my words")])

    def test_what_somebody_wrote_in_a_column_of_their_own_stays_with_their_rows(self):
        for command in ("cli update", "incremental.py", "cli build --skip-embeddings", "cli bootstrap --force"):
            for change in ("none", "edited", "moved", "away and back"):
                with self.subTest(command=command, change=change):
                    vault, db, index = self._with_all_kinds()
                    look = ["SELECT id, mine FROM relationships WHERE id = 'hand' OR type = 'precedes'", "SELECT mine FROM entity_aliases WHERE alias_name = 'by hand'"]
                    for table in ("relationships", "entity_aliases"):
                        self._rows(db, f"ALTER TABLE {table} ADD COLUMN mine TEXT DEFAULT 'nothing'")
                        self._rows(db, f"UPDATE {table} SET mine = 'my words'")
                    before = [sorted(self._rows(db, query)) for query in look]
                    self.assertEqual([len(rows) for rows in before], [2, 1])
                    if change == "edited":
                        (vault / "0/kim.md").write_text("# kim\n[[lee]] [[park]] more\n", encoding="utf-8")
                    elif change == "moved":
                        (vault / "0/kim.md").rename(vault / "kim.md")
                    elif change == "away and back":
                        (vault / "0/kim.md").rename(vault.parent / "kim.md")
                        self.assertEqual(self._call(command, vault, db, index)[0], 0)
                        (vault.parent / "kim.md").rename(vault / "kim.md")
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                    self.assertEqual([sorted(self._rows(db, query)) for query in look], before)

    def test_a_dry_run_makes_no_index(self):
        for script, *argv in (("incremental.py", "--db", "{db}", "--vault", "{vault}", "--dry-run"), ("cli.py", "--db", "{db}", "--vault", "{vault}", "sync"),
                              ("frontmatter_sync.py", "--db", "{db}", "--vault", "{vault}", "to-frontmatter")):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as folder:
                vault, index = Path(folder) / "vault", Path(folder) / "not there"
                vault.mkdir()
                (vault / "a.md").write_text("# a\n", encoding="utf-8")
                with patch.dict(self.COMMANDS, {"dry": (script, argv)}):
                    code, said = self._call("dry", vault, index / "vault_graph.db", index)
                self.assertEqual((code, index.exists()), (0, False), said)
                self.assertIn("added=1" if script == "incremental.py" else "updated=0", said)

    def test_an_update_without_changes_says_when_it_could_not_give_back(self):
        import incremental
        for command in ("cli update", "incremental.py"):
            with self.subTest(command=command):
                vault, db, index = self._with_all_kinds()
                before = self._hand(db)
                (vault / "0/kim.md").unlink()
                self._call(command, vault, db, index)
                (vault / "kim.md").write_text("# kim\n[[lee]] [[park]]\n", encoding="utf-8")
                with patch.object(incremental, "give_back", lambda *args: None):
                    self._call("cli update", vault, db, index)
                self._rows(db, "CREATE TRIGGER no BEFORE INSERT ON relationships BEGIN SELECT RAISE(ABORT, 'made up'); END")
                code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 1, said)
                self.assertIn("made up", said)
                self.assertNotIn("Up to date", said)
                self.assertNotIn("Nothing to do", said)
                self._rows(db, "DROP TRIGGER no")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._hand(db), before)

    def test_rows_without_an_id_wait_and_come_back_too(self):
        kim, lee = map(entity_extractor._entity_id, ("kim", "lee"))
        for command, twin in itertools.product(("cli update", "incremental.py", "cli build --skip-embeddings", "cli bootstrap --force"), (False, True)):
            with self.subTest(command=command, twin=twin):
                files = {"0/kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"}
                vault, db, index = self._built({**files, "1/kim.md": "# other\n"} if twin else files)
                for word in ("one", "two"):
                    self._rows(db, "INSERT INTO relationships (source_id, target_id, type, evidence_text, source_note) VALUES (?, ?, 'knows', ?, '0/kim.md')", kim, lee, word)
                    self._rows(db, "INSERT INTO reified_relationships (event_type, participant_ids, properties, source_note) VALUES ('meeting', '[]', ?, '0/kim.md')", word)
                look = lambda: (self._rows(db, "SELECT evidence_text FROM relationships WHERE type = 'knows' ORDER BY 1"), self._rows(db, "SELECT properties FROM reified_relationships WHERE event_type = 'meeting' ORDER BY 1"))
                before = look()
                self.assertEqual(len(before[0]), 2)
                (vault / "0/kim.md").rename(vault.parent / "kim.md")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(look(), before if twin else ([], []))
                (vault.parent / "kim.md").rename(vault / "0/kim.md")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(look(), before)

    def test_odd_things_that_somebody_put_into_the_index(self):
        kim, lee, later = map(entity_extractor._entity_id, ("kim", "lee", "later"))
        for command in ("cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
            with self.subTest("words that are bytes", command=command):
                vault, db, index = self._built({"kim.md": "# kim\n", "lee.md": "# lee\n"})
                self._rows(db, "INSERT INTO relationships (id, source_id, target_id, type, evidence_text, source_note) VALUES ('own', ?, ?, 'cites', x'616263', 'kim.md')", kim, lee)
                (vault / "kim.md").write_text("# kim\n[[lee]]\n", encoding="utf-8")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT evidence_text FROM relationships ORDER BY id = 'own'"), [("[[lee]]",), (b"abc",)])
            with self.subTest("a column that is gone since", command=command):
                vault, db, index = self._with_all_kinds()
                before = self._hand(db)
                self._rows(db, "ALTER TABLE relationships ADD COLUMN mine TEXT")
                (vault / "0/kim.md").rename(vault.parent / "kim.md")
                self._call(command, vault, db, index)
                self._rows(db, "ALTER TABLE relationships DROP COLUMN mine")
                (vault.parent / "kim.md").rename(vault / "0/kim.md")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._hand(db), before)
            with self.subTest("a column with another name since", command=command):
                vault, db, index = self._with_all_kinds()
                self._rows(db, "ALTER TABLE relationships ADD COLUMN mine TEXT")
                self._rows(db, "UPDATE relationships SET mine = 'my words' WHERE id = 'hand'")
                (vault / "0/kim.md").rename(vault.parent / "kim.md")
                self._call(command, vault, db, index)
                self._rows(db, "ALTER TABLE relationships RENAME COLUMN mine TO remark")
                (vault.parent / "kim.md").rename(vault / "0/kim.md")
                for _ in range(2):
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                    self.assertEqual(self._rows(db, "SELECT COUNT(*) FROM relationships WHERE id = 'hand'"), [(1,)])
                    self.assertIn("my words", str(self._rows(db, "SELECT content FROM set_aside WHERE row_key = 'hand'")))
                self._rows(db, "DELETE FROM relationships WHERE id = 'hand'")
                for again in ("cli update", "incremental.py", "cli build --skip-embeddings", "cli bootstrap --force"):
                    self.assertEqual(self._call(again, vault, db, index)[0], 0)
                    self.assertEqual(self._rows(db, "SELECT COUNT(*) FROM relationships WHERE id = 'hand'"), [(0,)], again)
                self.assertIn("my words", str(self._rows(db, "SELECT content FROM set_aside WHERE row_key = 'hand'")))
            with self.subTest("the newest of two that wait", command=command):
                vault, db, index = self._with_all_kinds()
                self._rows(db, "UPDATE relationships SET evidence_text = 'old words' WHERE id = 'hand'")
                (row,) = self._rows(db, "SELECT source_id, target_id, type, source_note FROM relationships WHERE id = 'hand'")
                (vault / "0/kim.md").rename(vault.parent / "kim.md")
                self._call("cli update", vault, db, index)
                self._rows(db, "INSERT OR IGNORE INTO entities (id, name, type) VALUES (?, 'x', 'concept')", row[0])
                self._rows(db, "INSERT OR IGNORE INTO entities (id, name, type) VALUES (?, 'y', 'concept')", row[1])
                self._rows(db, "INSERT INTO relationships (id, source_id, target_id, type, source_note, evidence_text) VALUES ('hand', ?, ?, ?, ?, 'new words')", *row)
                for _ in range(2):
                    (vault.parent / "kim.md").rename(vault / "0/kim.md")
                    self._call("cli update", vault, db, index)
                    self.assertEqual(self._rows(db, "SELECT evidence_text FROM relationships WHERE id = 'hand'"), [("new words",)])
                    (vault / "0/kim.md").rename(vault.parent / "kim.md")
                    self._call(command, vault, db, index)
            with self.subTest("a column that SQLite computes", command=command):
                vault, db, index = self._with_all_kinds()
                self._rows(db, "ALTER TABLE relationships ADD COLUMN g TEXT GENERATED ALWAYS AS (type || '!') VIRTUAL")
                self._rows(db, "CREATE UNIQUE INDEX one ON relationships (id, g)")
                before = self._hand(db)
                for _ in range(2):
                    (vault / "0/kim.md").rename(vault.parent / "kim.md")
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                    (vault.parent / "kim.md").rename(vault / "0/kim.md")
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._hand(db), before)
                self.assertEqual(self._rows(db, "SELECT COUNT(*) FROM set_aside"), [(0,)])
            with self.subTest("a column that has to have a value since", command=command):
                vault, db, index = self._with_all_kinds()
                before, tables = self._hand(db), ("relationships", "entities", "entity_aliases", "reified_relationships")
                for table in tables:
                    self._rows(db, f"ALTER TABLE {table} ADD COLUMN mine TEXT")
                (vault / "0/kim.md").rename(vault.parent / "kim.md")
                self._call(command, vault, db, index)
                for table in tables:
                    self._rows(db, f"ALTER TABLE {table} DROP COLUMN mine")
                    self._rows(db, f"ALTER TABLE {table} ADD COLUMN mine INTEGER NOT NULL DEFAULT 0")
                (vault.parent / "kim.md").rename(vault / "0/kim.md")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._hand(db), before)
            with self.subTest("a rule that a newer row meets", command=command):
                vault, db, index = self._built({"kim.md": "# kim\n", "lee.md": "# lee\n"})
                self._rows(db, "CREATE UNIQUE INDEX one ON relationships (source_id, target_id, type)")
                self._rows(db, "CREATE UNIQUE INDEX two ON entity_aliases (alias_name)")
                add = "INSERT INTO relationships (id, source_id, target_id, type, source_note) VALUES (?, ?, ?, 'knows', ?)"
                self._rows(db, add, "old", kim, lee, "kim.md")
                self._rows(db, "INSERT INTO entity_aliases (entity_id, alias_name) VALUES (?, 'KD')", kim)
                (vault / "kim.md").rename(vault.parent / "kim.md")
                self._call("cli update", vault, db, index)
                self._rows(db, "INSERT OR IGNORE INTO entities (id, name, type) VALUES (?, 'kim', 'concept')", kim)
                self._rows(db, add, "new", kim, lee, "lee.md")
                self._rows(db, "INSERT INTO entity_aliases (entity_id, alias_name) VALUES (?, 'KD')", lee)
                (vault.parent / "kim.md").rename(vault / "kim.md")
                look = lambda: (self._rows(db, "SELECT id FROM relationships WHERE type = 'knows'"), self._rows(db, "SELECT entity_id FROM entity_aliases"))
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(look(), ([("new",)], [(lee,)]))
                self._rows(db, "DELETE FROM relationships WHERE id = 'new'")
                self._rows(db, "DELETE FROM entity_aliases")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(look(), ([("old",)], [(kim,)]))
            with self.subTest("for an entry that is not there yet", command=command):
                vault, db, index = self._built({"kim.md": "# kim\n", "lee.md": "# lee\n"})
                self._rows(db, "INSERT INTO relationships (id, source_id, target_id, type) VALUES ('own', ?, ?, 'knows')", kim, later)
                self._rows(db, "INSERT INTO entity_aliases (entity_id, alias_name) VALUES (?, 'soon')", later)
                self.assertEqual(self._call("cli bootstrap --force", vault, db, index)[0], 0)
                (vault / "later.md").write_text("# later\n", encoding="utf-8")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._rows(db, "SELECT id FROM relationships WHERE type = 'knows'"), [("own",)])
                self.assertEqual(self._rows(db, "SELECT alias_name FROM entity_aliases"), [("soon",)])

    def test_a_first_build_names_what_failed_for_another_reason(self):
        vault, db, index = self._place({})
        for name in "ab":
            (vault / f"{name}.md").write_text("# x\n", encoding="utf-8")
        real = entity_extractor.save_to_db

        def fail(conn, entities, relationships, path, *rest):
            if path == "b.md":
                raise TypeError("made up")
            return real(conn, entities, relationships, path, *rest)
        with patch.object(entity_extractor, "save_to_db", fail):
            code, said = self._call("cli build --skip-embeddings", vault, db, index)
        self.assertEqual(code, 1, said)
        self.assertIn("b.md", said)

    def test_a_dry_run_leaves_a_file_that_is_no_index(self):
        for what in ("empty", "somebody else's"):
            with self.subTest(what=what):
                vault, db, index = self._place({})
                (vault / "a.md").write_text("# a\n", encoding="utf-8")
                db.parent.mkdir(parents=True, exist_ok=True)
                db.write_bytes(b"")
                if what != "empty":
                    self._rows(db, "CREATE TABLE other (a)")
                before = self._files(db.parent)
                with patch.dict(self.COMMANDS, {"dry": ("incremental.py", ["--db", "{db}", "--vault", "{vault}", "--dry-run"])}):
                    self.assertEqual(self._call("dry", vault, db, index)[0], 0)
                self.assertEqual(self._files(db.parent), before)

    def test_a_dry_run_only_looks(self):
        vault, db, index = self._with_all_kinds()
        (vault / "0/kim.md").unlink()
        self._call("cli update", vault, db, index)
        (vault / "kim.md").write_text("# kim\n[[lee]] [[park]]\n", encoding="utf-8")
        import incremental
        with patch.object(incremental, "give_back", lambda *args: None):
            self._call("cli update", vault, db, index)
        before = self._hand(db), self._rows(db, "SELECT * FROM set_aside")
        self.assertTrue(before[1])
        with patch.dict(self.COMMANDS, {"dry": ("incremental.py", ["--db", "{db}", "--vault", "{vault}", "--dry-run"])}):
            code, said = self._call("dry", vault, db, index)
        self.assertIn("No changes", said)
        self.assertEqual((code, (self._hand(db), self._rows(db, "SELECT * FROM set_aside"))), (0, before))

    def test_a_look_writes_nothing_to_an_index_of_an_older_kind(self):
        looks = {"dry": ("incremental.py", ["--db", "{db}", "--vault", "{vault}", "--dry-run"]),
                 "cli sync": self.COMMANDS["cli sync"],
                 "to-frontmatter": ("frontmatter_sync.py", ["--db", "{db}", "--vault", "{vault}", "to-frontmatter"])}
        for name in looks:
            with self.subTest(command=name), patch.dict(self.COMMANDS, looks):
                vault, db, index = self._with_all_kinds()
                conn = sqlite3.connect(str(db))
                conn.execute("PRAGMA journal_mode=DELETE")
                virtual = conn.execute("SELECT name FROM sqlite_master WHERE sql LIKE 'CREATE VIRTUAL%'").fetchall()
                for (table,) in virtual + [("sync_log",), ("entity_aliases",)]:
                    conn.execute(f"DROP TABLE {table}")
                conn.commit()
                conn.close()
                before = db.read_bytes()
                code, said = self._call(name, vault, db, index)
                self.assertEqual((code, db.read_bytes() == before), (0, True), said)

    def test_what_a_trigger_refuses_is_not_lost(self):
        """Somebody's own rule in the index can refuse a row without an error, or take it out again."""
        for table in ("relationships", "reified_relationships", "entity_aliases"):
            for rule in ("BEFORE INSERT ON {0} BEGIN SELECT RAISE(IGNORE); END",
                         "AFTER INSERT ON {0} BEGIN DELETE FROM {0} WHERE rowid = NEW.rowid; END"):
                for command in ("cli update", "cli bootstrap --force"):
                    with self.subTest(table=table, rule=rule[:6], command=command):
                        vault, db, index = self._with_all_kinds()
                        before, text = self._hand(db), (vault / "0/kim.md").read_text(encoding="utf-8")
                        (vault / "0/kim.md").unlink()
                        self._call("cli update", vault, db, index)
                        self._rows(db, "CREATE TRIGGER mine " + rule.format(table))
                        (vault / "0/kim.md").write_text(text, encoding="utf-8")
                        for _ in range(2):
                            self._call(command, vault, db, index)
                        self.assertNotEqual(self._hand(db), before)
                        self._rows(db, "DROP TRIGGER mine")
                        code, said = self._call("cli update", vault, db, index)
                        self.assertEqual((code, self._hand(db)), (0, before), said)

    def test_force_keeps_columns_that_somebody_added(self):
        for column, value in (("n INTEGER NOT NULL DEFAULT 0", 0), ("n TEXT DEFAULT 'it''s new'", "it's new"), ("n", None)):
            for table in ("entities", "relationships", "reified_relationships", "entity_aliases"):
                with self.subTest(column=column, table=table):
                    vault, db, index = self._with_all_kinds()
                    self._rows(db, f"ALTER TABLE {table} ADD COLUMN {column}")
                    before = self._hand(db)
                    for _ in range(2):
                        code, said = self._call("cli bootstrap --force", vault, db, index)
                        self.assertEqual((code, self._hand(db)), (0, before), said)
                        self.assertEqual({row[0] for row in self._rows(db, f"SELECT n FROM {table}")}, {value})

    def test_force_says_once_what_it_cannot_read_and_fails_when_a_late_note_is_not_stored(self):
        vault, db, index = self._with_all_kinds()
        (vault / "bad.md").write_bytes(b"caf\xe9")
        code, said = self._call("cli bootstrap --force", vault, db, index)
        self.assertEqual((code, said.count("bad.md")), (0, 1), said)
        import bootstrap
        import entity_extractor
        real, save = bootstrap.main, entity_extractor.save_to_db

        def then(*args, **kwargs):
            result = real(*args, **kwargs)
            (vault / "late.md").write_text("# late\n", encoding="utf-8")
            return result

        def fail(conn, entities, relationships, path, *rest):
            if path == "late.md":
                raise sqlite3.OperationalError("made up")
            return save(conn, entities, relationships, path, *rest)
        before = self._hand(db)
        with patch.object(bootstrap, "main", then), patch.object(entity_extractor, "save_to_db", fail):
            code, said = self._call("cli bootstrap --force", vault, db, index)
        self.assertEqual(code, 1, said)
        self.assertIn("late.md", said)
        self.assertEqual(self._hand(db), before)
        self.assertEqual(self._call("cli update", vault, db, index)[0], 0)
        self.assertEqual(self._rows(db, "SELECT note_path FROM note_graph_state WHERE note_path = 'late.md'"), [("late.md",)])

    def _rows(self, db, sql, *values):
        """As sqlite3 on the command line: foreign keys are not looked at."""
        with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
            return conn.execute(sql, values).fetchall()

    def test_two_ways_to_write_a_name_are_two_entities(self):
        import unicodedata
        whole, parts = (unicodedata.normalize(form, "회의록") for form in ("NFC", "NFD"))
        me = entity_extractor._entity_id(parts)
        with self.subTest("a connection in the header of the moved note is that note's"):
            for then in ("cli update", "cli bootstrap --force"):
                vault, db, index = self._built({f"a/{whole}.md": "[[lee]]\n", "lee.md": f"[[{whole}]]\n"})
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    conn.execute("UPDATE entities SET source_note = ? WHERE name = ?", (f"a/{whole}.md", whole))
                    conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) VALUES ('hand', ?, ?, 'supports', ?)",
                                 (entity_extractor._entity_id(whole), entity_extractor._entity_id("lee"), f"a/{whole}.md"))
                    conn.commit()
                (vault / f"a/{whole}.md").unlink()
                (vault / "b").mkdir()
                (vault / f"b/{parts}.md").write_text('---\ngraph_connections: ["lee (cites)"]\n---\n[[lee]]\n', encoding="utf-8")
                for command in (then, "cli sync --direction to-db"):
                    code, said = self._call(command, vault, db, index)
                    self.assertEqual(code, 0, said)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    self.assertEqual(conn.execute("SELECT source_id FROM relationships WHERE type = 'cites'").fetchall(), [(me,)])
                    self.assertEqual(conn.execute("SELECT id FROM entities WHERE source_note LIKE 'b/%'").fetchall(), [(me,)])
        with self.subTest("one of two notes is deleted"):
            vault, db, index = self._built({f"a/{whole}.md": "[[lee]]\n", f"b/{parts}.md": "[[lee]]\n", "lee.md": "# lee\n"})
            (vault / f"a/{whole}.md").unlink()
            self.assertEqual(self._call("cli update", vault, db, index)[0], 0)
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                self.assertEqual({row[0] for row in conn.execute("SELECT id FROM entities")}, {me, entity_extractor._entity_id("lee")})

    def test_a_file_name_that_is_no_text_does_not_stop_the_others(self):
        """Linux allows it. (A Mac does not, so the list of files gets one here.)"""
        import vault_filter
        real = vault_filter.filter_md_files
        vault, db, index = self._built({"kim.md": "# kim\n", "lee.md": "# lee\n"})
        (vault / "kim.md").write_text("# kim\n[[lee]]\n", encoding="utf-8")
        (vault / "lee.md").unlink()
        for command in ("cli update", "cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
            vault_filter._named.clear()
            with patch.object(vault_filter, "filter_md_files", lambda files, folder: real([*files, folder / "caf\udce9.md"], folder)):
                code, said = self._call(command, vault, db, index)
            self.assertEqual(code, 0, said)
            self.assertEqual(said.count("its name is not UTF-8 text (rename it): caf"), 1, said)
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                self.assertEqual(conn.execute("SELECT note_path FROM note_graph_state").fetchall(), [("kim.md",)])
                self.assertEqual(conn.execute("SELECT type FROM relationships").fetchall(), [("mentions",)])

    def test_the_note_in_the_way_is_named(self):
        vault, db, index = self._built({"y/README.md": "# y\n", "lee.md": "# lee\n"})
        (vault / "x").mkdir()
        (vault / "x/README.md").write_bytes("café".encode("latin-1"))
        (vault / "y/README.md").unlink()
        for command, code in (("cli update", 0), ("cli build --skip-embeddings", 0), ("cli bootstrap --force", 2)):
            got, said = self._call(command, vault, db, index)
            self.assertEqual(got, code, said)
            self.assertIn("y/README.md, perhaps moved to x/README.md" if code else "y/README.md (x/README.md)", said)
        (vault / "x/README.md").unlink()
        code, said = self._call("cli update", vault, db, index)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            self.assertEqual(conn.execute("SELECT note_path FROM note_graph_state").fetchall(), [("lee.md",)])

    def test_rows_that_only_look_like_the_engines_stay(self):
        from entity_extractor import _entity_id, _rel_id, _reified_id
        kim, lee, park = (_entity_id(name) for name in ("kim", "lee", "park"))
        event = _reified_id("co_occurs", [kim, lee, park])
        for kind, properties, there in itertools.product(("meeting", "co_occurs"), ('{"when": "today"}',), (True, False)):
            for command in ("cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
                with self.subTest(kind=kind, there=there, command=command):
                    vault, db, index = self._built({"kim.md": "[[lee]] and [[park]]\n" if there else "[[lee]]\n\n[[park]]\n"})
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        conn.execute("INSERT OR REPLACE INTO reified_relationships (id, event_type, participant_ids, properties, source_note, confidence) VALUES (?, ?, ?, ?, 'kim.md', 0.9)",
                                     (event, kind, json.dumps([kim, lee, park]), properties))
                        conn.execute("INSERT INTO relationships (id, source_id, target_id, type, evidence_text, source_note) VALUES (?, ?, ?, 'supports', '[[lee]]', 'kim.md')",
                                     (_rel_id(kim, lee, "supports"), kim, lee))
                        conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) VALUES ('minutes', ?, ?, 'supports', 'minutes 2026.md')", (kim, lee))
                        conn.commit()
                    if command == "cli update":
                        (vault / "kim.md").write_text((vault / "kim.md").read_text(encoding="utf-8") + "more\n", encoding="utf-8")
                    code, said = self._call(command, vault, db, index)
                    self.assertEqual(code, 0, said)
                    with contextlib.closing(sqlite3.connect(str(db))) as conn:
                        self.assertEqual(conn.execute("SELECT event_type, properties, confidence FROM reified_relationships").fetchall(), [(kind, properties, 0.9)])
                        self.assertEqual({row[0] for row in conn.execute("SELECT id FROM relationships WHERE type = 'supports'")}, {_rel_id(kim, lee, "supports"), "minutes"})

    def test_force_finds_the_note_of_a_row_that_still_has_the_old_place(self):
        """Up to 1.6.0 a sentence of somebody's own kept the place that its note had before a move."""
        vault, db, index = self._built({"b/kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
        people = json.dumps([entity_extractor._entity_id("kim"), entity_extractor._entity_id("lee")])
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            for key, note in (("own", "a/kim.md"), ("other", "minutes 2026.md"), ("word", "kim"), ("none", None)):
                conn.execute("INSERT INTO reified_relationships (id, event_type, participant_ids, source_note) VALUES (?, 'met', ?, ?)", (key, people, note))
            conn.commit()
        code, said = self._call("cli bootstrap --force", vault, db, index)
        self.assertEqual(code, 0, said)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            self.assertEqual(dict(conn.execute("SELECT id, source_note FROM reified_relationships")),
                             {"own": "b/kim.md", "other": "minutes 2026.md", "word": "kim", "none": None})

    def test_a_header_that_the_index_cannot_hold_counts_as_unreadable(self):
        """Else its note would fail in every build, and every build would end with exit code 1."""
        headers = {"keys.md": "1: a\nb: c", "half.md": 'title: "\\ud800"', "bytes.md": "up: !!binary aGk=", "itself.md": "up: &a [*a]",
                   "graph.md": 'graph_entity: {1: a, b: c}'}
        notes = {name: f"---\n{header}\n---\n[[lee]]\n" for name, header in headers.items()}
        vault, db, index = self._place({})
        for name, text in notes.items():
            (vault / name).write_text(text, encoding="utf-8")
        for command in ("cli build --skip-embeddings", "cli update", "cli build --skip-embeddings", "cli bootstrap --force"):
            code, said = self._call(command, vault, db, index)
            self.assertEqual(code, 0, said)
            if "build" in command:
                self.assertIn("The header (front matter) of 5 note(s) cannot be read", said)
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                self.assertEqual({row[0] for row in conn.execute("SELECT note_path FROM note_graph_state")}, set(notes))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM relationships WHERE type = 'mentions'").fetchone()[0], 5)

    def test_a_moved_note_keeps_its_links(self):
        notes = {"kim.md": "---\naliases: [KD]\n---\n# Kim\n[[lee]] #tag\n", "lee.md": "# lee\n[[kim]]\n", "sub/plan.md": "# plan\n[[lee]]\n"}
        for command, move, edited in itertools.product(self.WRITERS, (("kim.md", "sub/kim.md"), ("sub/plan.md", "plan.md")), (False, True)):
            with self.subTest(command=command, move=move, edited=edited):
                vault, db, index = self._built(notes)
                self.assertEqual(self._call("cli sync --direction to-db", vault, db, index)[0], 0)
                old, new = move
                conn = sqlite3.connect(str(db))
                conn.execute("INSERT INTO entity_aliases (entity_id, alias_name) SELECT id, 'by hand' FROM entities WHERE name = ?", (Path(old).stem,))
                conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) SELECT 'm', a.id, b.id, 'parent', ? "
                             "FROM entities a, entities b WHERE a.name = ? AND b.name = 'lee'", (old, Path(old).stem))
                conn.commit()
                conn.close()
                before = [(a, t, b, new if note == old else note) for a, t, b, note in self._links(db)]
                self.assertIn("parent", [row[1] for row in before])
                (vault / old).rename(vault / new)
                if edited:
                    with open(vault / new, "a", encoding="utf-8") as note:
                        note.write("[[park]]\n")
                    before.append((Path(new).stem, "mentions", "park", new))
                for _ in range(2):
                    code, said = self._call(command, vault, db, index)
                    self.assertIn(code, (0, None), said)
                    self.assertEqual(self._links(db), sorted(before))
                self.assertEqual(self._indexed(db, index)[0], {new if n == old else n for n in notes})
                conn = sqlite3.connect(str(db))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM entity_aliases a JOIN entities e ON e.id = a.entity_id "
                                              "WHERE alias_name = 'by hand' AND e.name = ?", (Path(new).stem,)).fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM entities WHERE source_note = ?", (old,)).fetchone()[0], 0)
                conn.close()

    def test_a_move_that_fails_half_way_leaves_the_old_place_in_the_index(self):
        import entity_extractor
        vault, db, index = self._built({"a.md": "# a\n[[b]]\n", "b.md": "# b\n"})
        before = self._links(db), self._indexed(db, index)[0]
        (vault / "sub").mkdir()
        (vault / "a.md").rename(vault / "sub/a.md")
        with patch.object(entity_extractor, "save_to_db", side_effect=RuntimeError("half way")):
            self._call("cli update", vault, db, index)
        self.assertEqual((self._links(db), self._indexed(db, index)[0]), before)
        self._call("cli update", vault, db, index)
        self.assertEqual(self._indexed(db, index)[0], {"sub/a.md", "b.md"})
        self.assertEqual(len(self._links(db)), len(before[0]))

    def test_force_with_a_relation_that_leads_nowhere(self):
        vault, db, index = self._built({"a.md": "# a\n[[b]]\n", "b.md": "# b\n"})
        before = self._links(db)
        conn = sqlite3.connect(str(db))
        conn.execute("INSERT INTO relationships (id, source_id, target_id, type) VALUES ('x', 'nobody', 'nobody2', 'cites')")
        conn.commit()
        conn.close()
        code, said = self._call("cli bootstrap --force", vault, db, index)
        self.assertEqual(code, 0, said)
        self.assertEqual(self._links(db), before)

    def test_a_note_that_fails_half_way_stays_as_it_was(self):
        import entity_extractor
        vault, db, index = self._built({"a.md": "# a\n[[b]]\n", "b.md": "# b\n"})
        rows = lambda: [sqlite3.connect(str(db)).execute(q).fetchall() for q in (
            "SELECT id, name, source_note FROM entities ORDER BY 1", "SELECT id, source_note FROM relationships ORDER BY 1",
            "SELECT note_path, content_hash FROM note_graph_state ORDER BY 1")]
        before = rows()
        (vault / "a.md").write_text("# a\n[[c]]\n", encoding="utf-8")
        with patch.object(entity_extractor, "save_to_db", side_effect=RuntimeError("half way")):
            self._call("cli update", vault, db, index)
        self.assertEqual(rows(), before)

    def _whole(self, conn):
        """All that an update writes about notes, without the times."""
        return [sorted(map(tuple, conn.execute(q))) for q in (
            "SELECT id, name, type, source_note FROM entities", "SELECT entity_id, alias_name, alias_type FROM entity_aliases",
            "SELECT id, source_id, target_id, type, strength, evidence_text, source_note, confidence FROM relationships",
            "SELECT id, participant_ids, source_note FROM reified_relationships",
            "SELECT note_path, content_hash, frontmatter_hash FROM note_graph_state")]

    def test_a_relation_added_by_hand_stays_whatever_its_type(self):
        from entity_extractor import _entity_id, _rel_id
        ends = _entity_id("kim"), _entity_id("lee")
        types = ("mentions", "related_to", "references", "cites", "parent", "belongs_to")
        for command, said_too in itertools.product(self.WRITERS, (False, True)):
            with self.subTest(command=command, said_too=said_too):
                # said_too: the note has links that say the same, and loses them later
                links = "[[lee]]\n\n## 관련\n[[lee]]\n\n## 참고\n[[lee]]\n" if said_too else ""
                vault, db, index = self._built({"kim.md": "# kim\n" + links, "lee.md": "# lee\n"})
                hand = {}
                for number, (kind, own_id, words) in enumerate(itertools.product(types, (True, False), (None, "my own words", "[[lee]]"))):
                    if own_id or (words is None and kind != "cites") or (words == "my own words" and kind == "cites"):
                        name = f"hand {number}" if own_id else _rel_id(*ends, kind)
                        hand[name] = (name, *ends, kind, 0.7, words, "kim.md", 0.6)
                conn = sqlite3.connect(str(db))
                conn.executemany("INSERT OR REPLACE INTO relationships (id, source_id, target_id, type, strength, evidence_text, source_note, confidence) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", hand.values())
                conn.commit()
                for text in ("# kim\nanother sentence\n" + links, "# kim\nno link\n"):
                    (vault / "kim.md").write_text(text, encoding="utf-8")
                    code, said = self._call(command, vault, db, index)
                    self.assertEqual(code, 0, said)
                    self.assertEqual({row[0]: row for row in self._whole(conn)[2]}, hand)
                conn.close()

    def test_a_connection_in_the_header_is_there_as_long_as_the_header_has_it(self):
        head = "---\ngraph_connections: [{0}]\n---\n# kim\n{1}\n"
        types = ("mentions", "related_to", "cites")
        for command in self.WRITERS:
            with self.subTest(command=command):
                vault, db, index = self._built({"kim.md": head.format(", ".join(f'"lee ({t})"' for t in types), "one"), "lee.md": "# lee\n"})
                self._call("cli sync --direction to-db", vault, db, index)
                there = [("kim", t, "lee", "kim.md") for t in types]
                self.assertEqual(self._links(db), sorted(there))
                (vault / "kim.md").write_text(head.format(", ".join(f'"lee ({t})"' for t in types), "two"), encoding="utf-8")
                self._call(command, vault, db, index)
                self.assertEqual(self._links(db), sorted(there))
                (vault / "kim.md").write_text("---\ngraph_connections: [\n---\n# kim\nnot readable now\n", encoding="utf-8")
                self._call(command, vault, db, index)
                self.assertEqual(self._links(db), sorted(there))
                (vault / "kim.md").write_text(head.format('"lee (cites)"', "three"), encoding="utf-8")
                self._call(command, vault, db, index)
                self.assertEqual(self._links(db), [("kim", "cites", "lee", "kim.md")])

    def test_an_update_that_fails_anywhere_is_made_good_by_the_next(self):
        """Every statement of an update fails once, or the computer goes off there. No note is ever half new and half
        old, and the next update ends where one without a failure ends."""
        import incremental
        one = "---\naliases: [K]\n---\n# kim\n[[lee]] and [[park]] #t\n"
        cases = {
            "edited": ({"kim.md": one, "lee.md": "# lee\n[[kim]]\n"}, lambda v: (v / "kim.md").write_text(one.replace("lee", "choi"), encoding="utf-8")),
            "moved": ({"kim.md": one, "lee.md": "# lee\n[[kim]]\n"}, lambda v: ((v / "sub").mkdir(), (v / "kim.md").rename(v / "sub/kim.md"))),
            "deleted": ({"kim.md": one, "lee.md": "# lee\n[[kim]]\n"}, lambda v: (v / "kim.md").unlink()),
            "one of two of a name": ({"a/kim.md": one, "b/kim.md": one}, lambda v: (v / "a/kim.md").write_text("# kim\n", encoding="utf-8")),
        }
        for (name, (notes, change)), stop in itertools.product(cases.items(), (sqlite3.OperationalError, KeyboardInterrupt)):
            vault, db, index = self._built(notes)
            conn = sqlite3.connect(str(db))
            conn.execute("INSERT INTO entity_aliases (entity_id, alias_name, alias_type) SELECT id, 'by hand', 'manual' FROM entities WHERE name = 'kim'")
            conn.commit()
            before = self._whole(conn)
            conn.close()
            change(vault)

            def update(path, fail_at):
                count = [-1000]  # not while it looks for changes

                class Failing(sqlite3.Connection):
                    def execute(self, sql, *values):
                        count[0] += 1
                        if count[0] == fail_at:
                            raise stop("here")
                        return super().execute(sql, *values)

                    def executemany(self, sql, values):
                        count[0] += 1
                        if count[0] == fail_at:
                            raise stop("here")
                        return super().executemany(sql, values)

                    def commit(self):
                        count[0] += 1
                        if count[0] == fail_at:
                            raise stop("here")
                        return super().commit()
                conn = sqlite3.connect(str(path), factory=Failing)
                conn.row_factory = sqlite3.Row
                changes = incremental.detect_changes(conn, str(vault))
                count[0] = 0
                try:
                    with contextlib.redirect_stderr(io.StringIO()):
                        incremental.incremental_update(conn, str(vault), changes)
                except stop:
                    pass
                conn.close()
                return count[0]

            def look(path):
                conn = sqlite3.connect(str(path))
                try:
                    return self._whole(conn)
                finally:
                    conn.close()
            good, tried = index / "good.db", index / "tried.db"
            shutil.copyfile(db, good)
            statements = update(good, 0)
            after = look(good)
            self.assertNotEqual(after, before)
            for number in range(1, statements + 1):
                with self.subTest(change=name, stop=stop.__name__, statement=number, of=statements):
                    shutil.copyfile(db, tried)
                    update(tried, number)
                    got = look(tried)
                    if name == "one of two of a name" and any(row[1] == "" for row in got[4]):
                        got = after  # they are marked: the next update reads them again
                    self.assertIn(got, (before, after))
                    update(tried, 0)
                    self.assertEqual(look(tried), after)

    def test_a_full_disk_leaves_what_did_not_fit_as_it_was(self):
        """SQLite takes back a whole transaction by itself then."""
        import incremental
        vault, db, _ = self._built({"a/kim.md": "# kim\n[[lee]]\n", "zoo.md": "# zoo\n"})
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) "
                     "SELECT 'hand', a.id, b.id, 'cites', 'a/kim.md' FROM entities a, entities b WHERE a.name = 'kim' AND b.name = 'lee'")
        conn.commit()
        (vault / "b").mkdir()
        (vault / "a/kim.md").rename(vault / "b/kim.md")
        (vault / "zoo.md").write_text("# zoo\n" + "".join(f"[[a rather long word number {n} of the zoo]]\n" for n in range(20000)), encoding="utf-8")
        size = conn.execute("PRAGMA page_count").fetchone()[0]
        for room, errors in ((size + 40, 1), (10 ** 9, 0)):
            conn.execute(f"PRAGMA max_page_count = {room}")
            with contextlib.redirect_stderr(io.StringIO()) as said:
                stats = incremental.incremental_update(conn, str(vault), incremental.detect_changes(conn, str(vault)))
            self.assertEqual(stats["errors"], errors, said.getvalue())
            self.assertEqual({("kim", "mentions", "lee", "b/kim.md"), ("kim", "cites", "lee", "b/kim.md")} - set(self._links(db)), set())
        self.assertEqual(len(self._links(db)), 20002)
        conn.close()

    def test_a_note_that_fails_is_not_read_with_its_namesakes(self):
        vault, db, index = self._built({"a/readme.md": "# a\n[[lee]]\n", "b/readme.md": "# b\n[[lee]]\n"})
        before = self._links(db)
        (vault / "a/readme.md").write_text("# a\n[[lee]] [[new]]\n", encoding="utf-8")
        (vault / "b/readme.md").write_text("# b\n[[lee]] [[other]]\n", encoding="utf-8")
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TRIGGER bad BEFORE INSERT ON note_graph_state WHEN NEW.note_path = 'a/readme.md' BEGIN SELECT RAISE(ABORT, 'made to fail'); END")
        conn.commit()
        self.assertEqual(self._call("cli update", vault, db, index)[0], 1)
        self.assertEqual({row[2] for row in self._links(db)}, {"lee", "other"})
        conn.execute("DROP TRIGGER bad")
        conn.commit()
        conn.close()
        self.assertEqual(self._call("cli update", vault, db, index)[0], 0)
        self.assertEqual({row[2] for row in self._links(db)}, {"lee", "other", "new"})
        self.assertEqual(len(before), 1)

    def test_a_moved_note_is_not_taken_for_a_new_one_of_its_name(self):
        """What was added by hand goes with the note that was moved, not with another one that is new."""
        for old, now, other, edited in (("a/plan.md", "a/PLAN.md", "Plan.md", True), ("a/plan.md", "z/plan.md", "b/plan.md", False),
                                        ("z/plan.md", "z/sub/plan.md", "b/plan.md", False)):
            for command in self.WRITERS:
                with self.subTest(command=command, now=now):
                    vault, db, index = self._built({old: "# plan\n[[lee]]\n", "lee.md": "# lee\n"})
                    conn = sqlite3.connect(str(db))
                    conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) "
                                 "SELECT 'hand', a.id, b.id, 'cites', ? FROM entities a, entities b WHERE a.name = 'plan' AND b.name = 'lee'", (old,))
                    conn.commit()
                    (vault / old).rename(vault / "moving")
                    (vault / now).parent.mkdir(parents=True, exist_ok=True)
                    (vault / "moving").rename(vault / now)
                    if edited:
                        (vault / now).write_text("# plan\n[[lee]] and more\n", encoding="utf-8")
                    (vault / other).parent.mkdir(exist_ok=True)
                    (vault / other).write_text("# another plan\n", encoding="utf-8")
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                    self.assertEqual(conn.execute("SELECT source_note FROM relationships WHERE id = 'hand'").fetchall(), [(now,)])
                    (vault / other).unlink()
                    self.assertEqual(self._call(command, vault, db, index)[0], 0)
                    self.assertEqual(conn.execute("SELECT source_note FROM relationships WHERE id = 'hand'").fetchall(), [(now,)])
                    conn.close()

    def test_what_an_earlier_version_left_goes_with_a_build(self):
        """The index says more than the note, and the hash of the note says that nothing changed."""
        for command, stays in (("cli update", True), ("cli build --skip-embeddings", False), ("cli bootstrap --force", False)):
            with self.subTest(command=command):
                full = "---\nparent: \"[[boss]]\"\n---\n# kim\n[[lee]] and [[park]] and #old \n"
                vault, db, index = self._built({"kim.md": full, "lee.md": "# lee\n[[kim]]\n"})
                conn = sqlite3.connect(str(db))
                conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) SELECT 'hand', source_id, target_id, "
                             "'cites', source_note FROM relationships WHERE type = 'parent'")
                (vault / "kim.md").write_text("# kim\n[[lee]]\n", encoding="utf-8")
                fm, body = incremental._parse_frontmatter("# kim\n[[lee]]\n")
                conn.execute("UPDATE note_graph_state SET content_hash = ? WHERE note_path = 'kim.md'", (incremental.compute_content_hash(body, fm),))
                conn.commit()
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                types = sorted(row[0] for row in conn.execute("SELECT type FROM relationships WHERE source_note = 'kim.md'"))
                self.assertEqual(types, ["belongs_to", "cites", "mentions", "mentions", "parent"] if stays else ["cites", "mentions"])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM reified_relationships").fetchone()[0], 1 if stays else 0)
                conn.close()

    def test_a_sentence_leaves_the_index_with_the_note_or_the_text(self):
        for command, change, twin in itertools.product(self.WRITERS, ("edited", "deleted", "moved", "moved and edited"), (False, True)):
            with self.subTest(command=command, change=change, twin=twin):
                notes = {"a/kim.md": "# kim\n[[lee]] and [[park]] private\n", "lee.md": "# lee\n[[kim]]\n"}
                if twin:
                    notes["b/kim.md"] = "# kim\n[[lee]] and [[park]] here too\n"
                vault, db, index = self._built(notes)
                conn = sqlite3.connect(str(db))
                conn.execute("INSERT INTO reified_relationships (id, event_type, participant_ids, source_note) VALUES ('mine', 'meeting', '[]', 'lee.md')")
                conn.commit()
                note = vault / "a/kim.md"
                if change == "deleted":
                    note.unlink()
                if change.startswith("moved"):
                    (vault / "c").mkdir()
                    note = note.rename(vault / "c/kim.md")
                if change.endswith("edited"):
                    note.write_text("# kim\n[[lee]]\n", encoding="utf-8")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                rows = conn.execute("SELECT id, properties, source_note FROM reified_relationships ORDER BY id = 'mine'").fetchall()
                self.assertEqual(rows.pop()[::2], ("mine", "lee.md"))
                self.assertEqual(len(rows), 1 if twin or change == "moved" else 0)
                for _, words, place in rows:
                    self.assertTrue((vault / place).is_file())
                    if change != "moved":
                        self.assertIn("here too", words)
                conn.close()

    def test_a_sentence_of_a_note_that_is_long_gone_goes_with_a_build(self):
        for command in ("cli build --skip-embeddings", "cli bootstrap --force"):
            with self.subTest(command=command):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
                conn = sqlite3.connect(str(db))
                people = [entity_extractor._entity_id(name) for name in ("old", "kim", "lee")]
                conn.execute("INSERT INTO reified_relationships (id, event_type, participant_ids, properties, source_note) VALUES (?, 'co_occurs', ?, '{\"sentence\": \"x\"}', 'old.md')",
                             (entity_extractor._reified_id("co_occurs", people), json.dumps(people)))
                for key, ids in (("odd 1", "kim, lee"), ("odd 2", '["kim", 1]')):  # somebody's own, in a form that the engine does not write
                    conn.execute("INSERT INTO reified_relationships (id, event_type, participant_ids, source_note) VALUES (?, 'co_occurs', ?, 'kim.md')", (key, ids))
                conn.commit()
                (vault / "kim.md").write_text("# kim\n[[lee]] again\n", encoding="utf-8")
                for step in ("cli update", command):
                    self.assertEqual(self._call(step, vault, db, index)[0], 0)
                self.assertEqual(conn.execute("SELECT id FROM reified_relationships ORDER BY id").fetchall(), [("odd 1",), ("odd 2",)])
                conn.close()

    def test_a_note_moved_to_where_it_cannot_be_read_keeps_its_old_place(self):
        for command in self.WRITERS:
            with self.subTest(command=command):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
                conn = sqlite3.connect(str(db))
                conn.execute("INSERT INTO relationships (id, source_id, target_id, type, source_note) SELECT 'hand', source_id, target_id, 'cites', source_note FROM relationships")
                conn.commit()
                (vault / "sub").mkdir()
                (vault / "kim.md").unlink()
                (vault / "sub/kim.md").write_bytes("# 한글".encode("cp949"))
                code, said = self._call(command, vault, db, index)
                self.assertEqual(code != 0, "force" in command, said)
                self.assertIn("kim.md", said)
                self.assertEqual(conn.execute("SELECT type, source_note FROM relationships ORDER BY type").fetchall(), [("cites", "kim.md"), ("mentions", "kim.md")])
                (vault / "sub/kim.md").write_text("# kim\n[[lee]]\n", encoding="utf-8")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(conn.execute("SELECT type, source_note FROM relationships ORDER BY type").fetchall(), [("cites", "sub/kim.md"), ("mentions", "sub/kim.md")])
                conn.close()

    def test_a_sentence_that_two_notes_say_stays_with_the_other_one(self):
        """The row is about the same three things, whichever of the notes says it."""
        for command, change, first in itertools.product(self.WRITERS, ("edited", "deleted", "renamed"), (True, False)):
            with self.subTest(command=command, change=change, first=first):
                texts = {"kim.md": "# kim\n[[lee]] and [[park]] by kim\n", "lee.md": "# lee\n[[kim]] and [[park]] by lee\n"}
                goes, stays = ("kim", "lee") if first else ("lee", "kim")
                vault, db, index = self._built(texts)
                note = vault / f"{goes}.md"
                if change == "edited":
                    note.write_text(f"# {goes}\n", encoding="utf-8")
                elif change == "deleted":
                    note.unlink()
                else:  # the same three things again, from a note with the name of the third
                    (vault / f"{stays}.md").write_text(f"# {stays}\n", encoding="utf-8")
                    note.write_text(f"# park\n[[lee]] and [[kim]] by {stays}\n", encoding="utf-8")
                    note.rename(vault / "park.md")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                conn = sqlite3.connect(str(db))
                rows = conn.execute("SELECT properties, source_note FROM reified_relationships").fetchall()
                self.assertEqual([place for _, place in rows], ["park.md" if change == "renamed" else f"{stays}.md"])
                self.assertIn(f"by {stays}", rows[0][0])
                conn.close()

    def test_words_that_only_begin_like_a_link_are_somebodys_own(self):
        for command, words, edited in itertools.product(self.WRITERS, ("[[lee]] says so", "#3 of the meeting", "[[lee]] and [[kim]]"), (False, True)):
            with self.subTest(command=command, words=words, edited=edited):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
                conn = sqlite3.connect(str(db))
                a, b = (entity_extractor._entity_id(name) for name in ("kim", "lee"))
                for kind, place in (("related_to", "kim.md"), ("cites", "manual")):
                    conn.execute("INSERT INTO relationships (id, source_id, target_id, type, evidence_text, source_note) VALUES (?, ?, ?, ?, ?, ?)",
                                 (entity_extractor._rel_id(a, b, kind), a, b, kind, words, place))
                conn.commit()
                if edited:
                    (vault / "kim.md").write_text("# kim\n[[lee]] more\n## related\n[[lee]]\n", encoding="utf-8")
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(conn.execute("SELECT type, evidence_text, source_note FROM relationships WHERE type != 'mentions' ORDER BY type").fetchall(),
                                 [("cites", words, "manual"), ("related_to", words, "kim.md")])
                conn.close()

    def test_an_update_names_the_notes_it_cannot_read(self):
        for command in ("cli update", "incremental.py"):
            with self.subTest(command=command):
                vault, db, index = self._built({"kim.md": "# kim\n[[lee]]\n", "lee.md": "# lee\n"})
                (vault / "kim.md").write_bytes("# 한글".encode("cp949"))
                (vault / "new.md").write_bytes("# 한글".encode("cp949"))
                code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 0)
                self.assertIn("2 note(s) cannot be read right now", said)
                self.assertIn("kim.md, new.md", said)
                self.assertEqual(len(self._links(db)), 1)

    def test_a_name_added_by_hand_stays_while_one_note_of_the_name_is_there(self):
        for gone, stays in (("a/kim.md", "b/kim.md"), ("b/kim.md", "a/kim.md")):
            with self.subTest(gone=gone):
                vault, db, index = self._built({"a/kim.md": "# a\n", "b/kim.md": "# b\n"})
                conn = sqlite3.connect(str(db))
                conn.execute("INSERT INTO entity_aliases (entity_id, alias_name, alias_type) SELECT id, 'by hand', 'manual' FROM entities WHERE name = 'kim'")
                conn.execute("UPDATE entities SET source_note = ? WHERE name = 'kim'", (gone,))
                conn.commit()
                (vault / gone).unlink()
                self._call("cli update", vault, db, index)
                self.assertEqual(conn.execute("SELECT e.name, e.source_note, a.alias_name FROM entities e JOIN entity_aliases a ON a.entity_id = e.id").fetchall(),
                                 [("kim", stays, "by hand")])
                (vault / stays).unlink()
                (vault / "lee.md").write_text("# lee\n", encoding="utf-8")
                self._call("cli update", vault, db, index)
                self.assertEqual(conn.execute("SELECT name FROM entities").fetchall(), [("lee",)])
                conn.close()

    def test_a_relation_from_an_old_index_leaves_with_the_text(self):
        """.cortex.db: its relations have other numbers and no words, but they came from the notes."""
        for command in ("cli update", "incremental.py"):
            with self.subTest(command=command):
                vault, db, index = self._place({})
                old = sqlite3.connect(str(db.parent / ".cortex.db"))
                old.executescript("CREATE TABLE nodes (id, name, type, source_note); CREATE TABLE edges (id, source_id, target_id, type, source_note);"
                                  "INSERT INTO nodes VALUES ('k1', 'kim', 'concept', 'kim.md'), ('k2', 'lee', 'concept', 'lee.md');"
                                  "INSERT INTO edges VALUES ('e1', 'k1', 'k2', 'related_to', 'kim.md')")
                old.close()
                (vault / "kim.md").write_text("# kim\n[[park]]\n", encoding="utf-8")
                self.assertEqual(self._call("cli bootstrap", vault, db, index)[0], 0)
                self.assertEqual(len(self._links(db)), 1)
                self.assertEqual(self._call(command, vault, db, index)[0], 0)
                self.assertEqual(self._links(db), [("kim", "mentions", "park", "kim.md")])

    def test_update_says_which_notes_failed(self):
        import entity_extractor
        for command in ("cli update", "incremental.py"):
            vault, db, index = self._built({"a.md": "# a\n[[b]]\n", "b.md": "# b\n"})
            (vault / "a.md").write_text("# a\n[[c]]\n", encoding="utf-8")
            with self.subTest(command=command), patch.object(entity_extractor, "save_to_db", side_effect=RuntimeError("half way")):
                code, said = self._call(command, vault, db, index)
                self.assertEqual(code, 1)
                self.assertRegex(said, r"1 note\(s\) .*a\.md.*half way")

    def test_only_an_open_database_needs_a_copy(self):
        """The system's temporary folder is used only for a database whose last changes are not in the file itself."""
        for state, copies in (("communities", 0), ("not closed, with rows", 1), ("cut off", 1)):
            with self.subTest(state=state), patch.object(vault_filter.tempfile, "TemporaryDirectory",
                                                         side_effect=tempfile.TemporaryDirectory) as made:
                _, db, _ = self._place({}, state)
                self.assertEqual(vault_filter.index_holds(db), db)
                self.assertEqual(made.call_count, copies)

    def test_a_copy_taken_while_somebody_writes_is_not_believed(self):
        _, db, index = self._place({}, "not closed, with rows")
        real, times = shutil.copyfile, []

        def busy(source, target):
            real(source, target)
            times.append(source)
            os.utime(db, ns=(len(times), len(times)))
        with patch.object(shutil, "copyfile", busy), self.assertRaises(OSError):
            with vault_filter.read_untouched(db):
                pass
        with patch.object(shutil, "copyfile", busy):
            self.assertEqual(vault_filter.index_holds(db), db)

    def test_a_second_copy_has_nothing_of_the_first(self):
        """The writer finishes between the two: its -journal is gone, and must not be applied to the finished database."""
        db = Path(self.tmp.name) / "writing.db"
        conn = sqlite3.connect(str(db), isolation_level=None)
        conn.execute("CREATE TABLE entities (id INTEGER PRIMARY KEY, t TEXT)")
        conn.execute("PRAGMA cache_size=2")
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("INSERT INTO entities VALUES (?, ?)", ((i, "x" * 300) for i in range(2000)))
        real, copied = shutil.copyfile, []

        def busy(source, target):
            real(source, target)
            copied.append(source)
            if len(copied) == 2:
                conn.execute("COMMIT")
                conn.close()
        with patch.object(shutil, "copyfile", busy):
            self.assertEqual(vault_filter.index_holds(db), db)

    def test_a_missing_vault_makes_no_index_either(self):
        for vault in ("<vault>", "{root}/gone"):
            for command in self.COMMANDS:
                with self.subTest(vault=vault, command=command):
                    there, db, index = self._place({})
                    self._refused(command, vault.format(root=there.parent), db, index)

    def _old_index(self, index, kind):
        """The index of a program before this one (.cortex.db), from which `bootstrap` can take over."""
        path = index / ".cortex.db"
        if kind == "cannot be read":
            path.write_bytes(b"this is no database at all, only some text " * 200)
            return
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE nodes (id, name, type)")
        if kind != "holds nothing":
            conn.execute("INSERT INTO nodes VALUES ('a', 'a', 'concept')")
        if kind == "breaks off half way":
            conn.execute("INSERT INTO nodes VALUES ('b', NULL, 'concept')")
        conn.commit()
        conn.close()
        if kind == "cut off":
            conn = sqlite3.connect(str(path))
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.close()
            self._cut_off(path, "nodes")

    def test_an_old_index_that_cannot_be_taken_over_makes_no_new_one(self):
        for kind in ("cannot be read", "breaks off half way"):
            for held, files in {"nothing": {}, "vectors": VECTORS["vectors and names"]}.items():
                for vault in ("<vault>", "{root}/gone", "{root}/vault"):
                    if held == "nothing" and vault == "{root}/vault":
                        continue  # nothing anywhere: a first time
                    for command in self.COMMANDS:
                        if "bootstrap" not in command:
                            continue
                        with self.subTest(kind=kind, held=held, vault=vault, command=command):
                            there, db, index = self._place(files)
                            self._old_index(index, kind)
                            self._refused(command, vault.format(root=there.parent), db, index)

    def test_an_old_index_does_not_open_an_index_that_is_there(self):
        """Without a vault a good .cortex.db is taken over only when there is no index yet, and only when it holds something."""
        for kind, held, database in (("good", "vectors", "missing"), ("good", "nothing", "communities"), ("good", "nothing", "not a database"),
                                     ("good", "nothing", "not closed, with rows"), ("holds nothing", "nothing", "missing")):
            for vault in ("{root}/gone", "{root}/vault"):
                if kind == "holds nothing" and vault == "{root}/vault":
                    continue  # nothing anywhere: a first time
                for command in ("bootstrap.py", "cli bootstrap"):
                    with self.subTest(kind=kind, held=held, database=database, vault=vault, command=command):
                        there, db, index = self._place(VECTORS["vectors and names"] if held == "vectors" else {}, database)
                        self._old_index(index, kind)
                        self._refused(command, vault.format(root=there.parent), db, index)

    def test_a_good_old_index_is_taken_over_without_a_vault(self):
        for vault, kind, command in itertools.product(("{root}/gone", "{root}/vault", "{root}/vault with a note"), ("good", "cut off"),
                                                      [c for c in self.COMMANDS if "bootstrap" in c]):
                with self.subTest(vault=vault, kind=kind, command=command):
                    there, db, index = self._place({})
                    (there.parent / "vault with a note").mkdir()
                    (there.parent / "vault with a note" / "n.md").write_text("n\n", encoding="utf-8")
                    self._old_index(index, kind)
                    code, said = self._call(command, vault.format(root=there.parent), db, index)
                    self.assertEqual(code, 0, said)
                    conn = sqlite3.connect(str(db))
                    self.assertEqual(conn.execute("SELECT id FROM entities").fetchall(), [("a",)])
                    conn.close()

    def test_the_first_time_is_as_before(self):
        for held, files in NOTHING.items():
            for db in ("missing", "empty", "not closed"):
                for command in self.COMMANDS:
                    with self.subTest(db=db, held=held, command=command):
                        vault, path, index = self._place(files, db)
                        code, said = self._call(command, vault, path, index)
                        self.assertEqual(code, 0, said)
                        if command.startswith("embedding_index"):
                            self.assertEqual(json.loads((index / "embedding_meta.json").read_text())["notes"], [])

    def test_an_empty_vault_can_be_built_twice(self):
        vault, path, index = self._place({})
        for _ in range(2):
            code, said = self._call("cli build", vault, path, index)
            self.assertEqual(code, 0, said)

    def test_a_note_whose_header_cannot_be_read_is_in_the_index_and_named(self):
        headers = {"date.md": "date: 2026-02-30", "list.md": "- a\n- b", "divider.md": "Some words of mine", "broken.md": "title: a: b"}
        vault, path, index = self._place({})
        for name, header in headers.items():
            (vault / name).write_text(f"---\n{header}\n---\nabout something\n", encoding="utf-8")
        with patch.object(embedding_index, "_get_model", return_value=_Model()):
            code, said = self._call("cli build --skip-embeddings", vault, path, index)
            self.assertEqual(code, 0, said)
            with contextlib.redirect_stdout(io.StringIO()):
                embedding_index.build_index(str(vault), str(path), str(index))
        self.assertIn("The header (front matter) of 4 note(s) cannot be read", said)
        conn = sqlite3.connect(str(path))
        self.assertEqual({r[0] for r in conn.execute("SELECT note_path FROM note_graph_state")}, set(headers))
        conn.close()
        self.assertEqual({n["note_path"] for n in json.loads((index / "embedding_meta.json").read_text())["notes"]}, set(headers))
        code, said = self._call("cli update", vault, path, index)
        self.assertIn("No changes detected", said)

    def test_a_vault_with_notes_is_built_over_anything(self):
        for held, files in {**VECTORS, **NOTHING}.items():
            with self.subTest(held=held):
                vault, db, index = self._place(files)
                (vault / "a.md").write_text("a\n", encoding="utf-8")
                with patch.object(embedding_index, "_get_model", return_value=_Model()), \
                     contextlib.redirect_stdout(io.StringIO()):
                    embedding_index.build_index(str(vault), str(db), str(index))
                self.assertEqual([n["note_path"] for n in json.loads((index / "embedding_meta.json").read_text())["notes"]], ["a.md"])
                self.assertEqual(np.load(index / "embeddings.npy").shape, (1, 4))

    def test_the_server_looks_at_the_folder_it_serves(self):
        """Its vectors can lie in another folder than the database."""
        for db in ("missing", "empty"):
            for held, files in VECTORS.items():
                with self.subTest(db=db, held=held):
                    vault, path, index = self._place({}, db)
                    served = index.parent / "served"
                    served.mkdir()
                    for name, data in files.items():
                        (served / name).write_bytes(data)
                    before = self._files(index), self._files(served)
                    with self.assertRaises(Exception) as caught:
                        search_server._run_incremental_index_update(db_path=path, vault_path=vault, index_dir=served)
                    self.assertIn("index left unchanged", str(caught.exception))
                    self.assertEqual((self._files(index), self._files(served)), before)

    def test_the_worker_keeps_the_generation_in_use(self):
        for db in ("missing", "empty"):
            for where in ("current", "next to the database"):
                for held, files in VECTORS.items():
                    with self.subTest(db=db, held=held, where=where):
                        vault, path, index = self._place(files if where != "current" else {}, db)
                        root = index.parent / "generations-root"
                        if where == "current":
                            old = root / "generations" / "gen-1"
                            old.mkdir(parents=True)
                            for name, data in files.items():
                                (old / name).write_bytes(data)
                            (root / "current").symlink_to("generations/gen-1")
                        before = self._files(index.parent)
                        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Exception) as caught:
                            embedding_worker.build_and_promote(root=root, vault_path=vault, db_path=path, activate_url=None)
                        self.assertIn("index left unchanged", str(caught.exception))
                        self.assertEqual(self._files(index.parent), before)

    def test_the_worker_keeps_a_request_it_cannot_do_now(self):
        for vault_is in ("gone", "vault"):
            with self.subTest(vault=vault_is):
                vault, path, index = self._place(VECTORS["vectors and names"])
                root = index.parent / "generations-root"
                embedding_worker.PendingQueue(root).request({"reason": "test"})
                before = self._files(index.parent)
                with patch.object(sys, "argv", ["embedding_worker.py", "run", "--root", str(root), "--vault", str(index.parent / vault_is),
                                                "--db", str(path), "--activate-url", ""]), self.assertRaises(SystemExit) as caught:
                    embedding_worker.main()
                self.assertIn("index left unchanged", str(caught.exception))
                self.assertEqual(self._files(index.parent), before)

    def test_the_worker_keeps_a_request_that_comes_while_the_drive_goes(self):
        vault, path, index = self._place({})
        (vault / "a.md").write_text("a\n", encoding="utf-8")
        root = index.parent / "generations-root"
        queue = embedding_worker.PendingQueue(root)
        queue.request({"reason": "first"})

        class Slow(_Model):
            def encode(self, texts, **_):
                queue.request({"reason": "second"})
                vault.rename(index.parent / "away")
                return super().encode(texts)
        with patch.object(sys, "argv", ["embedding_worker.py", "run", "--root", str(root), "--vault", str(vault), "--db", str(path),
                                        "--activate-url", ""]), patch.object(embedding_index, "_get_model", return_value=Slow()), \
             contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
            embedding_worker.main()
        self.assertIn("index left unchanged", str(caught.exception))
        self.assertEqual(json.loads((root / "pending.json").read_text())["reason"], "second")
        self.assertTrue((root / "current" / "embeddings.npy").exists())

    def test_the_worker_puts_a_request_back_when_the_drive_goes_during_the_work(self):
        for moment in ("before the first word", "while it reads the notes", "a newer request came"):
            with self.subTest(moment=moment):
                vault, path, index = self._place({})
                (vault / "a.md").write_text("a\n", encoding="utf-8")
                root = index.parent / "generations-root"
                queue = embedding_worker.PendingQueue(root)
                queue.request({"reason": "first"})

                def go(*_, **__):
                    if vault.exists():
                        vault.rename(index.parent / "away")
                    if moment == "a newer request came":
                        queue.request({"reason": "newer"})
                consume = embedding_worker.PendingQueue._consume
                first = patch.object(embedding_worker.PendingQueue, "_consume", lambda q: (consume(q), go())[0])
                later = patch.object(embedding_index, "_get_model", side_effect=lambda: (go(), (_ for _ in ()).throw(OSError("drive gone"))))
                with patch.object(sys, "argv", ["embedding_worker.py", "run", "--root", str(root), "--vault", str(vault), "--db", str(path),
                                                "--activate-url", ""]), first if moment == "before the first word" else later, \
                     contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
                    embedding_worker.main()
                self.assertIn("index left unchanged", str(caught.exception))
                self.assertEqual(json.loads((root / "pending.json").read_text())["reason"],
                                 "newer" if moment == "a newer request came" else "first")

    def test_a_request_that_comes_at_the_worst_moment_stays(self):
        gone = vault_filter.VaultUnavailable("gone")
        for moment in ("while the old one is put back", "while the old one is taken"):
            with self.subTest(moment=moment):
                root = self._place({})[2].parent / "generations-root"
                queue = embedding_worker.PendingQueue(root)
                queue.request({"reason": "first"})
                came, calls = [], []

                def comes(real):
                    def call(*args, **kwargs):
                        # a request by another process, between looking and writing (or between reading and removing)
                        if moment == "while the old one is taken":
                            result = real(*args, **kwargs)
                        if not came and (calls or moment == "while the old one is taken"):
                            came.append(1)
                            queue.request({"reason": "newer"})
                        return result if moment == "while the old one is taken" else real(*args, **kwargs)
                    return call

                def work(payload):
                    calls.append(payload["reason"])
                    if moment == "while the old one is put back":
                        raise gone

                def ready():
                    if calls and moment == "while the old one is put back":
                        raise gone
                write, link, read = embedding_worker._atomic_write_json, os.link, embedding_worker._read_json
                if moment == "while the old one is put back":
                    def late(path, payload):
                        if payload.get("reason") == "first" and calls and not came:
                            came.append(1)
                            write(queue.pending_path, {"reason": "newer"})
                        return write(path, payload)
                    with patch.object(embedding_worker, "_atomic_write_json", late), patch.object(embedding_worker.os, "link", comes(link)), \
                         self.assertRaises(vault_filter.VaultUnavailable):
                        queue.drain(work, ready=ready)
                    self.assertEqual(json.loads(queue.pending_path.read_text())["reason"], "newer")
                else:
                    with patch.object(embedding_worker, "_read_json", comes(read)):
                        queue.drain(work, max_jobs=1, ready=ready)
                    self.assertEqual(calls, ["first"])
                    self.assertTrue(queue.pending_path.exists())
                    self.assertEqual(json.loads(queue.pending_path.read_text())["reason"], "newer")
                self.assertEqual(sorted(f.name for f in root.iterdir() if "pending" in f.name), ["pending.json"])

    def test_a_request_that_fails_for_another_reason_is_not_repeated(self):
        vault, path, index = self._place({})
        (vault / "a.md").write_text("a\n", encoding="utf-8")
        root = index.parent / "generations-root"
        embedding_worker.PendingQueue(root).request({"reason": "first"})
        with patch.object(sys, "argv", ["embedding_worker.py", "run", "--root", str(root), "--vault", str(vault), "--db", str(path),
                                        "--activate-url", ""]), patch.object(embedding_index, "_get_model", side_effect=RuntimeError("no model")), \
             contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
            embedding_worker.main()
        self.assertFalse((root / "pending.json").exists())

    def test_the_worker_without_a_request_does_nothing(self):
        vault, path, index = self._place(VECTORS["vectors and names"])
        with patch.object(sys, "argv", ["embedding_worker.py", "run", "--root", str(index.parent / "generations-root"),
                                        "--vault", str(index.parent / "gone"), "--db", str(path)]), \
             contextlib.redirect_stdout(io.StringIO()) as said:
            before = self._files(index.parent)
            self.assertEqual(embedding_worker.main(), 0)
            self.assertEqual(self._files(index.parent), before)
        self.assertIn('"completed_jobs": 0', said.getvalue())

    def test_the_worker_never_puts_an_empty_generation_into_use(self):
        vault, db, index = self._place({})
        root = index.parent / "generations-root"
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
            embedding_worker.build_and_promote(root=root, vault_path=vault, db_path=db, activate_url=None)
        self.assertFalse((root / "current").is_symlink())


if __name__ == "__main__":
    unittest.main()
