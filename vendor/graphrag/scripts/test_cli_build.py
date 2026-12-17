"""KM 2.0.2 — `cli.py build` on a fresh DB must leave a searchable word index.

Before: build = bootstrap + communities + frontmatter dry-run only, so entities_fts stayed at 0 rows
and the sparse channel found nothing until an `update` happened to see changes.
"""
import argparse
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli  # noqa: E402


class CliBuildWordIndexTest(unittest.TestCase):
    def _vault(self, root: Path) -> Path:
        v = root / "vault"
        (v / "20-concepts").mkdir(parents=True)
        (v / "20-concepts" / "hallucination.md").write_text(
            "---\ntitle: hallucination\ntags: [llm]\n---\n# hallucination\nGrounding reduces it. See [[retrieval]].\n",
            encoding="utf-8")
        (v / "20-concepts" / "retrieval.md").write_text(
            "---\ntitle: retrieval\n---\n# retrieval\nFind notes first. See [[hallucination]].\n", encoding="utf-8")
        return v

    def test_build_fills_entities_fts_without_embeddings(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            vault = self._vault(root)
            db = root / "index" / "vault_graph.db"
            db.parent.mkdir()
            args = argparse.Namespace(db=str(db), vault=str(vault), apply=False, skip_embeddings=True)
            with patch("frontmatter_sync.sync_graph_to_frontmatter", return_value={}):
                rc = cli.cmd_build(args, {})
            self.assertEqual(rc, 0)
            conn = sqlite3.connect(str(db))
            n_ent = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            n_fts = conn.execute("SELECT COUNT(*) FROM entities_fts").fetchone()[0]
            conn.close()
            self.assertGreater(n_ent, 0)
            self.assertEqual(n_fts, n_ent)  # every entity searchable by words right after build

    def test_build_parser_has_skip_embeddings(self):
        ns = cli.build_parser().parse_args(["build", "--skip-embeddings"])
        self.assertTrue(ns.skip_embeddings)


class RequirementsTest(unittest.TestCase):
    def test_dense_and_rerank_dependencies_listed(self):
        req = (Path(__file__).parent / "requirements.txt").read_text(encoding="utf-8").lower()
        self.assertIn("sentence-transformers", req)
        self.assertIn("torch", req)


if __name__ == "__main__":
    unittest.main()
