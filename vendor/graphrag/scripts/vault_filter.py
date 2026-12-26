"""Vault file filter — central exclude rule for archive/duplicate dirs.

Single source of truth for `vault.rglob("*.md")` filtering across the
GraphRAG ingest pipeline. Edit `EXCLUDE_DIRS` / `EXCLUDE_PREFIXES` here
to change actual ingest behavior in every script.

Why centralized:
- bootstrap.py / entity_extractor.py / embedding_index.py /
  frontmatter_sync.py / incremental.py / repair_search_quality.py all
  walked the vault separately; some had drift (frontmatter_sync,
  incremental had no exclude rule at all). Drift caused archive
  duplicates in the entity index.
- 2026-05-03 vault path duplicate cleanup cycle — see
  `feedback_vault_path_normalization.md` for the full incident.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from typing import Iterable

# Exact directory names to exclude (any depth)
EXCLUDE_DIRS = {
    ".obsidian",                # Obsidian app config
    ".trash",
    ".tmp.drivedownload",
    ".tmp.driveupload",
    "Second_Brain",             # nested duplicate vault copy
    # 2026-06-16 WSL≠Mac 색인 divergence dedup (operator option 2 GO, meetings/2026-06-16-wsl-mac-index-divergence/).
    # 무번호 parallel = symlink/rsync 분기 (vault-ops §1: 번호철자 020-/090-/010-가 정본).
    # 측정(dup_measure): Library∩020-Library=3434 dup / Resources⊂090-Resources(고유0) / Mine=venv정크20.
    "Library",                  # = 020-Library 중복본 (정본=020-Library; Library 고유 6 Reposts만 collateral)
    "Resources",                # = 090-Resources 부분집합 (unique 손실 0)
    "Mine",                     # = 010-Mine 무번호 (Mine 20개=전부 .venv LICENSE 정크, 실노트 0)
    # build/venv 정크 (어디 depth든) — venv LICENSE/패키지 md 가 노트로 오색인되던 노이즈 차단
    ".venv",
    "node_modules",
    "site-packages",
}

# Extra exact directory names to exclude, comma-separated via env (e.g. the
# directory name of an outer git source root or a nested duplicate vault copy
# that is rsynced into the vault itself).
EXCLUDE_DIRS |= {
    d.strip() for d in os.environ.get("GRAPHRAG_EXCLUDE_DIRS", "").split(",") if d.strip()
}

# Directory name prefixes to exclude (e.g. "_archive-2026-04",
# "_archive_per_session_20260412_002123", "_attachments")
EXCLUDE_PREFIXES = (
    "_archive",
    "_attachments",
)


def is_excluded_path(rel_parts: Iterable[str]) -> bool:
    """True if any path part matches an exclude rule (set or prefix)."""
    for part in rel_parts:
        if part in EXCLUDE_DIRS:
            return True
        if any(part.startswith(prefix) for prefix in EXCLUDE_PREFIXES):
            return True
    return False


_named: set[str] = set()


def _can_be_written(name: str) -> bool:
    """Linux allows file names that are no text. The index cannot hold them: such a file is no note, and is named once."""
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:
        shown = name.encode("utf-8", "backslashreplace").decode("utf-8")
        if shown not in _named:
            _named.add(shown)
            if len(_named) <= 3:
                print(f"left out, because its name is not UTF-8 text (rename it): {shown}", file=sys.stderr)
            elif len(_named) == 4:
                print("left out for the same reason: more files", file=sys.stderr)
        return False


def filter_md_files(md_files: Iterable[Path], vault: Path) -> list[Path]:
    """Filter list of .md Path objects, excluding archive/duplicate dirs
    and entries that are no file (broken symlinks, a folder named "x.md")."""
    out: list[Path] = []
    for f in md_files:
        try:
            rel = f.relative_to(vault)
        except ValueError:
            continue
        if is_excluded_path(rel.parts) or not _can_be_written(str(rel)):
            continue
        # The vault is a symlink farm (Obsidian /search exposure); rglob yields
        # dangling symlinks by name. Skip anything that doesn't resolve so a
        # single broken link can't abort a consumer's whole index build.
        try:
            if not f.is_file():
                continue
        except OSError:
            continue
        out.append(f)
    return out


# Filename substrings marking a content-duplicate copy. Pair-safe: dropped ONLY
# when the canonical twin (same name without the marker) is also present.
DUP_FILENAME_MARKERS = (" (zet-version)",)


def _drop_dup_twins(files: list[Path], vault: Path) -> list[Path]:
    """Set-based dedup pass applied AFTER dir/prefix filtering (2026-06-16 WSL≠Mac
    색인 divergence dedup — meetings/2026-06-16-wsl-mac-index-divergence/).
    Both rules are safe-by-construction (never drop a unique note):
      (a) "(zet-version)" filename copies dropped IFF the canonical twin
          (same path without the marker) is also in the kept set.
      (b) "Tofu_Wiki/<inner>" dropped IFF "<inner>" exists as a non-Tofu_Wiki note
          (Tofu_Wiki mirror of another dir). Tofu_Wiki-unique notes are kept.
    Canonical = the non-marker / non-Tofu_Wiki copy (matches Mac index = Tofu_Wiki 0)."""
    rel = {str(f.relative_to(vault)): f for f in files}
    relset = set(rel)
    out: list[Path] = []
    for r, f in rel.items():
        # (a) zet-version pair-safe drop
        if any(m in r and r.replace(m, "") in relset for m in DUP_FILENAME_MARKERS):
            continue
        # (b) Tofu_Wiki mirror drop (twin exists outside Tofu_Wiki)
        if r.startswith("Tofu_Wiki/") and r[len("Tofu_Wiki/"):] in relset:
            continue
        out.append(f)
    return out


def walk_vault_md(vault: Path) -> list[Path]:
    """Walk vault for .md files with exclude rule applied. Most common entry point."""
    return _drop_dup_twins(filter_md_files(vault.rglob("*.md"), vault), vault)


def still_there(vault: Path, indexed: Iterable[str], listed: Iterable[str]) -> list[str]:
    """Which of the indexed notes are missing in the list although they are not gone?

    The list leaves out, without a word, what is in a folder that cannot be opened
    right now. Such a note must stay in the index. Really gone is one that is no
    note by the rules above, or that its folder does not name (letter by letter:
    many disks also find "a.md" when the file is called "A.md"), or that is no
    file: a link to nothing, a folder.
    """
    listed = set(listed)
    names: dict[Path, set[str] | None] = {}

    def named(folder: Path) -> set[str] | None:
        """None: it is there and cannot be opened."""
        if folder not in names:
            try:
                names[folder] = set(os.listdir(folder))
            except (FileNotFoundError, NotADirectoryError):
                names[folder] = set()
            except OSError:
                names[folder] = None
        return names[folder]

    def gone(rel: str) -> bool:
        parts = Path(rel).parts
        same = [rel, *(rel.replace(m, "") for m in DUP_FILENAME_MARKERS)]
        same += [name[len("Tofu_Wiki/"):] for name in same if name.startswith("Tofu_Wiki/")]
        if is_excluded_path(parts) or any(name in listed for name in same):
            return True
        folder = vault
        for part in parts:
            if folder != vault and folder.is_symlink():
                return True  # the list does not go into linked folders
            inside = named(folder)
            if inside is None:
                return False
            if part not in inside:
                return True
            folder = folder / part
        try:
            return not stat.S_ISREG(folder.stat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            return False

    return [rel for rel in indexed if rel not in listed and not gone(rel)]


class VaultUnavailable(RuntimeError):
    """The vault folder cannot be used, so the index must not be touched."""


# The files of the index next to its database: the vectors and the names that belong to them.
VECTOR_FILES = ("embeddings.npy", "embedding_meta.json", "entity_embeddings.npy", "entity_meta.json")


@contextlib.contextmanager
def read_untouched(db_path):
    """A connection that reads the database and changes no file, nor makes one next to it.

    SQLite makes -wal and -shm files even for a read-only connection. ``immutable``
    does not, but it leaves out what is still in a -wal file and what a -journal file
    takes back. Only for a database with one of these a copy is read, in a folder of
    its own in the system's temporary folder, which is removed again. OSError when
    somebody keeps writing meanwhile.
    """
    path = Path(db_path).resolve()
    beside = [path.with_name(path.name + end) for end in ("-wal", "-journal")]
    if not any(f.exists() and f.stat().st_size for f in beside):
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            yield conn
        finally:
            conn.close()
        return

    def state():
        return [(f, f.stat().st_size, f.stat().st_mtime_ns) for f in (path, *beside) if f.exists()]

    with tempfile.TemporaryDirectory() as copy:
        for _ in range(5):
            before = state()
            for old in Path(copy).iterdir():
                old.unlink()
            for file, _size, _time in before:
                shutil.copyfile(file, Path(copy) / file.name)
            if state() == before:
                break
        else:
            raise OSError(f"{path} is being written")
        conn = sqlite3.connect(str(Path(copy) / path.name))
        try:
            yield conn
        finally:
            conn.close()


def _database_holds_rows(db_path: Path) -> bool:
    if not db_path.is_file():
        return False
    try:
        with read_untouched(db_path) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            return any(table in tables and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                       for table in ("note_graph_state", "entities", "relationships", "communities", "entities_fts"))
    except (sqlite3.Error, OSError):  # it cannot be read, so nobody knows what would be lost
        return True


def _file_holds_entries(path: Path) -> bool:
    try:
        if not path.exists():
            return False
        if path.suffix == ".npy":
            import numpy as np
            return len(np.load(path, allow_pickle=False)) > 0
        meta = json.loads(path.read_text(encoding="utf-8"))
        # Empty is only what this engine writes for nothing: a bare list, or its list next to the model's name.
        if not isinstance(meta, dict):
            return meta != []
        names = "entities" if path.name.startswith("entity") else "notes"
        return set(meta) != {"model", names} or not isinstance(meta["model"], str) or meta[names] != []
    except Exception:  # as above
        return True


def can_be_read(note: Path) -> bool:
    """All of it, the way the graph index reads it."""
    try:
        note.read_text(encoding="utf-8")
        return True
    except (OSError, UnicodeError):
        return False


def index_holds(db_path=None, *index_dirs) -> Path | None:
    """The first file of the index that holds something or cannot be read; None when there is no index yet."""
    if db_path and _database_holds_rows(Path(db_path)):
        return Path(db_path)
    folders = ([Path(db_path).parent] if db_path else []) + [Path(d) for d in index_dirs]
    return next((folder / name for folder in folders for name in VECTOR_FILES if _file_holds_entries(folder / name)), None)


def check_vault(vault_path, db_path=None, *index_dirs, md_files=None) -> None:
    """Call before anything of the index is opened for writing. Raises VaultUnavailable. Leaves no file behind.

    Refuses an unset folder (empty or the literal "<vault>"), a path that is not
    a folder (unmounted drive, moved vault), and a folder with no notes, or none that
    can be read, while the index holds some: in the database, or in the vector files next to it or in
    ``index_dirs``. What cannot be read counts as held. Without ``db_path`` and
    ``index_dirs`` only the folder itself is looked at.
    """
    text = "" if vault_path is None else str(vault_path)
    if not text.strip() or text == "<vault>":
        raise VaultUnavailable(
            "no vault folder is set (pass --vault; the search server reads GRAPHRAG_VAULT_PATH); index left unchanged")
    vault = Path(text)
    if not vault.is_dir():
        raise VaultUnavailable(
            f"vault folder not found: {text} (drive not mounted, or vault moved?); index left unchanged")
    if not db_path and not index_dirs:
        return
    notes = (f for f in vault.rglob("*.md") if filter_md_files([f], vault)) if md_files is None else md_files
    if any(can_be_read(note) for note in notes):
        return
    held = index_holds(db_path, *index_dirs)
    if held:
        raise VaultUnavailable(
            f"no notes that can be read in {text} but the index is not empty: {held} (wrong or empty folder?); "
            "index left unchanged. To start over, move the index files away first.")
