"""Snapshot-scoped note lookup for the KM deep-search wire contract."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import unicodedata
from pathlib import Path
from uuid import uuid4

from graphrag_core import compute_content_hash
from incremental import _parse_frontmatter

MAX_NOTE_BYTES = 4 * 1024 * 1024
MAX_DOCUMENT_CHARS = 1800


def note_path(value: str) -> str | None:
    value = unicodedata.normalize('NFC', value)
    if (not value.endswith('.md') or '\\' in value or '\x00' in value
            or re.match(r'^[A-Za-z]:', value) or any(p in ('', '.', '..') for p in value.split('/'))):
        return None
    return value


class RerankIndex:
    def __init__(self, conn: sqlite3.Connection, root: Path):
        self.conn = conn
        self.root = root.absolute()
        self.snapshot_id = uuid4().hex
        self.version = self.data_version()
        self.by_id: dict[str, tuple[str, str]] = {}
        self.by_path: dict[str, str] = {}
        collisions: set[str] = set()
        for rel, content_hash in conn.execute('SELECT note_path, content_hash FROM note_graph_state'):
            normalized = note_path(rel)
            if not normalized or not content_hash:
                continue
            nid = hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:16]
            if nid in self.by_id or nid in collisions:
                collisions.add(nid)
                for path in (normalized, note_path(self.by_id[nid][0]) if nid in self.by_id else None):
                    self.by_path.pop(path, None)
                self.by_id.pop(nid, None)
                continue
            self.by_path[normalized] = nid
            self.by_id[nid] = (rel, content_hash)

    def data_version(self) -> int:
        return self.conn.execute('PRAGMA data_version').fetchone()[0]

    def current(self) -> bool:
        try:
            return self.data_version() == self.version
        except sqlite3.Error:
            return False

    def search_rows(self, rows: list[dict], limit: int) -> list[dict]:
        found = []
        seen = set()
        for row in rows:
            rel = row.get('source_note')
            path = note_path(rel) if isinstance(rel, str) else None
            nid = self.by_path.get(path)
            if nid and nid not in seen:
                seen.add(nid)
                found.append({**row, 'source_note': path, 'note_id': nid})
                if len(found) == limit:
                    break
        return found

    def _read(self, rel: str) -> str:
        # Walk only indexed paths, directory-relative, never following a symlink below the root.
        root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            *dirs, filename = rel.split('/')
            for part in dirs:
                next_dir = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
                os.close(root)
                root = next_dir
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, 'rb') as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ValueError('not a regular note')
                raw = handle.read(MAX_NOTE_BYTES + 1)
        finally:
            os.close(root)
        if len(raw) > MAX_NOTE_BYTES:
            raise ValueError('note too large')
        return raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')

    def documents(self, ids: list[str], q: str) -> list[str]:
        terms = set(re.findall(r'\w{2,}', unicodedata.normalize('NFC', q).casefold()))
        docs = []
        for nid in ids:
            rel, expected = self.by_id[nid]
            fm, body = _parse_frontmatter(self._read(rel))
            if compute_content_hash(body, fm) != expected:
                raise ValueError('note differs from index')
            # A bounded matching passage, not graph metadata or a caller-supplied document.
            best = ''
            best_hits = -1
            text = body.strip()
            for i in range(0, len(text), MAX_DOCUMENT_CHARS // 2):
                passage = text[i:i + MAX_DOCUMENT_CHARS]
                hay = unicodedata.normalize('NFC', passage).casefold()
                hits = sum(term in hay for term in terms)
                if hits > best_hits:
                    best, best_hits = passage, hits
                if i + MAX_DOCUMENT_CHARS >= len(text) or hits == len(terms):
                    break
            docs.append(best or Path(rel).stem)
        return docs
