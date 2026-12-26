"""
bootstrap.py — Initial graph population from cortex.db or vault scan
Python 3.12 compatible

Strategy:
1. cortex.db exists → import existing graph data
2. cortex.db missing → scan vault for wikilinks + tags (rule-based)
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from graphrag_core import (
    _SCHEMA_SQL,
    get_connection,
    close_connection,
    compute_content_hash,
    compute_frontmatter_hash,
    validate_db_path,
)

_PROJECT_DIR = Path(__file__).resolve().parents[3]
_DEFAULT_DB = str(_PROJECT_DIR / ".team-os/graphrag/index/vault_graph.db")


def not_stored_line(paths: list[str]) -> str:
    return (f"{len(paths)} note(s) could not be written into the index, or not completely: "
            f"{', '.join(paths[:3])}{' …' if len(paths) > 3 else ''}. Run it again.")


# ---------------------------------------------------------------------------
# Bootstrap from cortex.db
# ---------------------------------------------------------------------------

def bootstrap_from_cortex(
    cortex_db: str | Path,
    target_conn: sqlite3.Connection,
    source: sqlite3.Connection | None = None,
) -> dict[str, int]:
    """
    Import entities and relationships from an existing cortex.db.
    Cortex schema assumed: nodes(id, name, type, ...), edges(id, source, target, type, ...)
    Falls back gracefully if schema differs.
    """
    cortex_path = Path(cortex_db)
    if not cortex_path.exists():
        raise FileNotFoundError(f"cortex.db not found: {cortex_path}")

    stats = {"entities": 0, "relationships": 0, "errors": 0}

    try:
        src = source or sqlite3.connect(str(cortex_path))
        src.row_factory = sqlite3.Row

        # Try to detect schema
        tables = {
            row[0]
            for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

        # --- Import entities/nodes ---
        if "nodes" in tables:
            for row in src.execute("SELECT * FROM nodes"):
                d = dict(row)
                target_conn.execute(
                    """INSERT INTO entities (id, name, name_ko, type, description, source_note)
                       VALUES (:id, :name, :name_ko, :type, :description, :source_note)
                       ON CONFLICT(id) DO NOTHING""",
                    {
                        "id": d.get("id", ""),
                        "name": d.get("name", ""),
                        "name_ko": d.get("name_ko"),
                        "type": d.get("type", "concept"),
                        "description": d.get("description"),
                        "source_note": d.get("source_note") or d.get("note_path"),
                    },
                )
                stats["entities"] += 1

        elif "entities" in tables:
            for row in src.execute("SELECT * FROM entities"):
                d = dict(row)
                target_conn.execute(
                    """INSERT INTO entities (id, name, name_ko, type, description, source_note)
                       VALUES (:id, :name, :name_ko, :type, :description, :source_note)
                       ON CONFLICT(id) DO NOTHING""",
                    {
                        "id": d.get("id", ""),
                        "name": d.get("name", ""),
                        "name_ko": d.get("name_ko"),
                        "type": d.get("type", "concept"),
                        "description": d.get("description"),
                        "source_note": d.get("source_note"),
                    },
                )
                stats["entities"] += 1

        # --- Import relationships/edges ---
        edge_table = "edges" if "edges" in tables else ("relationships" if "relationships" in tables else None)
        if edge_table:
            for row in src.execute(f"SELECT * FROM {edge_table}"):
                d = dict(row)
                target_conn.execute(
                    """INSERT INTO relationships
                       (id, source_id, target_id, type, strength, evidence_text, source_note)
                       VALUES (:id, :source_id, :target_id, :type, :strength, :evidence_text, :source_note)
                       ON CONFLICT(id) DO NOTHING""",
                    {
                        "id": d.get("id", ""),
                        "source_id": d.get("source_id") or d.get("source", ""),
                        "target_id": d.get("target_id") or d.get("target", ""),
                        "type": d.get("type", "related_to"),
                        "strength": d.get("strength", 1.0),
                        "evidence_text": d.get("evidence_text"),
                        "source_note": d.get("source_note"),
                    },
                )
                stats["relationships"] += 1

        target_conn.commit()
        src.close()

    except Exception as e:
        stats["errors"] += 1
        try:
            src.close()
        except Exception:
            pass
        raise RuntimeError(f"cortex.db import failed: {e}") from e

    return stats


# ---------------------------------------------------------------------------
# Bootstrap from vault (fallback)
# ---------------------------------------------------------------------------

def bootstrap_from_vault(
    vault_path: str | Path,
    target_conn: sqlite3.Connection,
    batch_size: int = 100,
) -> dict[str, Any]:
    """
    Scan all .md files in vault, extract entities + relationships via rule-based parsing.
    Uses entity_extractor for wikilink + tag parsing.

    Over an index that has notes it first does what ``update`` does (notes that were moved, changed or
    deleted), and at the end takes out what the notes do not say (any more) but an earlier version left. A note
    that somebody changes meanwhile, or that cannot be written ("not_stored" has those), stays as it was: the next
    update takes it in.
    """
    from entity_extractor import extract_entities_from_note, is_from_note_sentence, is_from_note_text, save_to_db, set_note_path_cache

    vault = Path(vault_path)
    stats: dict[str, Any] = {"notes": 0, "entities": 0, "relationships": 0, "errors": 0}
    known: dict[str, str] = {}
    failed: dict[str, Exception] = {}

    # Exclude rule — single source of truth in vault_filter.py
    # (covers symlinked/duplicate dirs, Obsidian internals, _archive*, _attachments)
    from incremental import _name, _parse_frontmatter, detect_changes, give_back, give_back_rest, incremental_update
    from vault_filter import walk_vault_md
    had_notes = target_conn.execute("SELECT 1 FROM note_graph_state LIMIT 1").fetchone()
    if had_notes:
        changes = detect_changes(target_conn, vault_path)
        names_gone = {_name(path) for path in changes["deleted"]}
        changes["added"] = [path for path in changes["added"] if _name(path) in names_gone]  # the scan takes in the others
        if any(changes.values()):
            incremental_update(target_conn, vault_path, changes, failed=failed)
        known = {row[0]: row[1] for row in target_conn.execute("SELECT note_path, content_hash FROM note_graph_state")}
    read: set[str] = set()
    said: set[str] = set()
    print("Scanning vault for .md files (NTFS — may take 1-2 min)...")
    md_files = walk_vault_md(vault)
    print(f"Found {len(md_files)} notes. Pre-building wikilink cache...")
    # Share file list with entity_extractor to avoid a second NTFS scan
    set_note_path_cache(md_files)
    print(f"Cache ready ({len(md_files)} stems). Starting extraction...")

    for i, md_file in enumerate(md_files):
        rel_path = str(md_file.relative_to(vault))
        try:
            content = md_file.read_text(encoding="utf-8")
            fm, body = _parse_frontmatter(content)

            content_hash = compute_content_hash(body, fm)
            if known.get(rel_path, content_hash) != content_hash:
                continue  # taken in here it would count as done, with what an update does for a changed note left out
            fm_hash = compute_frontmatter_hash(fm)

            entities, relationships, reified = extract_entities_from_note(rel_path, content, use_llm=False)
            save_to_db(target_conn, entities, relationships, rel_path, reified)
            give_back(target_conn, rel_path, content)

            target_conn.execute(
                """INSERT OR REPLACE INTO note_graph_state
                   (note_path, content_hash, frontmatter_hash, graph_synced)
                   VALUES (?, ?, ?, 0)""",
                (rel_path, content_hash, fm_hash),
            )
            target_conn.commit()

            read.add(rel_path)
            said.update(row["id"] for row in relationships + reified)
            stats["notes"] += 1
            stats["entities"] += len(entities)
            stats["relationships"] += len(relationships)

            if (i + 1) % batch_size == 0:
                print(f"  Progress: {i + 1}/{len(md_files)} notes processed...")

        except Exception as e:
            target_conn.rollback()  # nothing of a note, rather than half of it
            stats["errors"] += 1
            failed[rel_path] = e
            try:
                target_conn.execute(
                    "INSERT INTO sync_log (operation, note_path, status, source) VALUES ('bootstrap', ?, 'error', ?)",
                    (rel_path, str(e)),
                )
            except Exception:
                pass

    if had_notes:
        there = {row[0] for row in target_conn.execute("SELECT note_path FROM note_graph_state")}
        for table, from_text in (("relationships", lambda row: row["evidence_text"] and is_from_note_text(row)),
                                 ("reified_relationships", is_from_note_sentence)):
            left = [(row["id"],) for row in target_conn.execute(f"SELECT * FROM {table}").fetchall()
                    if row["id"] not in said and (row["source_note"] in read or row["source_note"] not in there) and from_text(row)]
            target_conn.executemany(f"DELETE FROM {table} WHERE id = ?", left)
        give_back_rest(target_conn, vault)
    target_conn.commit()
    unread = sorted(path for path, reason in failed.items() if isinstance(reason, (OSError, UnicodeDecodeError)) and not isinstance(reason, FileNotFoundError))
    if unread and not had_notes:  # (else the update above has named them)
        print(f"{len(unread)} note(s) cannot be read right now (not UTF-8 text, no permission, or a drive that does not answer) and are not in the index: "
              f"{', '.join(unread[:3])}{' …' if len(unread) > 3 else ''}", file=sys.stderr)
    # (One that went away or cannot be read is no failed write.)
    not_stored = sorted(path for path, reason in failed.items() if not isinstance(reason, (OSError, UnicodeError)))
    if not_stored:
        stats["not_stored"] = not_stored
    return stats


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def check_sources(vault_path, db_path, cortex_db=None) -> None:
    """Is there anything to build from? Raises VaultUnavailable. Leaves no file behind.

    Without a usable vault only cortex.db is left: when there is no index yet, and
    when all of it can be read. That is tried in memory first.
    """
    from vault_filter import VaultUnavailable, check_vault, index_holds, read_untouched
    cortex_path = Path(cortex_db) if cortex_db else Path(db_path).parent / ".cortex.db"
    try:
        check_vault(vault_path, db_path)
    except VaultUnavailable:
        if not cortex_path.exists() or index_holds(db_path):
            raise
        trial = sqlite3.connect(":memory:")
        try:
            trial.executescript(_SCHEMA_SQL)
            with read_untouched(cortex_path) as source:
                readable = bootstrap_from_cortex(cortex_path, trial, source)["entities"] > 0
        except (RuntimeError, OSError, sqlite3.Error) as e:
            print(f"Cortex import failed ({e})", file=sys.stderr)
            readable = False
        finally:
            trial.close()
        if not readable:
            raise


def rebuild(vault_path, db_path, cortex_db=None) -> list[str]:
    """``bootstrap --force``: build the index anew. Raises VaultUnavailable. Returns what main() does.

    It is built in the system's temporary folder and put in with one transaction at the end. The index stays as it
    was when that does not come: the vault went away, a note could not be read or written, somebody stopped it.
    """
    from incremental import detect_changes, give_back_rest, incremental_update, keep_what_was_refused, make_room_aside, put_meanings_back, waiting
    from vault_filter import VaultUnavailable, can_be_read, still_there, walk_vault_md
    check_sources(vault_path, db_path, cortex_db)
    old_index = Path(cortex_db) if cortex_db else Path(db_path).parent / ".cortex.db"

    def known(db):
        return {row[0] for row in db.execute("SELECT note_path FROM note_graph_state")}

    def on_disk():
        return {str(f.relative_to(vault_path)) for f in walk_vault_md(Path(vault_path))}

    def rows(db):
        return db.execute("SELECT (SELECT COUNT(*) FROM note_graph_state) + (SELECT COUNT(*) FROM entities)").fetchone()[0]

    folder = tempfile.mkdtemp()
    try:
        seen, trial = on_disk(), Path(folder) / "new.db"
        print("Building the index anew beside the one that is there.")
        not_stored = main(vault_path=vault_path, db_path=trial, cortex_db=old_index)
        with contextlib.closing(get_connection(db_path)) as conn, contextlib.closing(get_connection(trial)) as new:
            if known(conn) and not known(new):  # built from an old .cortex.db, which knows no notes: those of the vault are added
                stats = bootstrap_from_vault(vault_path, new)
                not_stored = stats.get("not_stored", [])
                print(f"Vault scan: {stats}")
            if not not_stored and known(new):  # what came, went or was changed meanwhile
                with contextlib.redirect_stderr(io.StringIO()):  # (what cannot be read is said already, or below)
                    changes = detect_changes(new, vault_path)
                if any(changes.values()):
                    failed: dict[str, Exception] = {}
                    incremental_update(new, vault_path, changes, failed=failed)
                    not_stored = [path for path, reason in failed.items() if not isinstance(reason, (OSError, UnicodeError))]
            for table in ("entities", "relationships", "reified_relationships", "entity_aliases"):  # columns and rules that somebody added
                have = {row[1] for row in new.execute(f"PRAGMA table_info({table})")}
                for column in conn.execute(f"PRAGMA table_info({table})").fetchall():
                    if column[1] not in have:
                        default = "" if column[4] is None else f"{'NOT NULL ' if column[3] else ''}DEFAULT {column[4]}"
                        new.execute(f'ALTER TABLE {table} ADD COLUMN "{column[1]}" {column[2]} {default}')
                for name, rule in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql LIKE 'CREATE UNIQUE%'", (table,)).fetchall():
                    if not new.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone():
                        try:
                            new.execute(rule)
                        except sqlite3.OperationalError as e:
                            if "no such column" not in str(e):  # (one that SQLite computes: the index itself has the rule)
                                raise
            listed = on_disk()
            conn.execute("BEGIN IMMEDIATE")
            # Every note of before is in it again, or is really gone.
            before, had_rows = known(conn), rows(conn)
            missing = before - known(new)
            held = waiting(missing, listed - known(new))
            lost = sorted(missing & (seen | listed) | set(still_there(Path(vault_path), missing, listed)) | held.keys())
            unwritten = [path for path in lost if held.get(path, path) in not_stored]
            unread = [f"{path}, perhaps moved to {held[path]}" if held.get(path, path) != path else path for path in lost if path not in unwritten]
            if had_rows and (unread or not lost and not rows(new)):
                why = ("cannot be read right now" if not all(can_be_read(Path(vault_path) / held.get(path, path)) for path in lost if path not in unwritten)
                       else "came or were changed while it was built, run it again")
                also = f" Besides, {not_stored_line(not_stored)}" if not_stored else ""
                raise VaultUnavailable(
                    (f"{len(unread)} note(s) of the index {why} ({', '.join(unread[:3])}{' …' if len(unread) > 3 else ''})"
                     if unread else f"nothing to build the index from in {old_index if old_index.exists() else vault_path}") + f"; index left unchanged.{also}")
            if unwritten:
                print("The index is left as it was.", file=sys.stderr)
                return not_stored
            make_room_aside(conn)
            make_room_aside(new)
            for row in conn.execute("SELECT * FROM set_aside ORDER BY rowid"):
                new.execute("INSERT OR IGNORE INTO set_aside VALUES (?, ?, ?, ?)", tuple(row))
            put_meanings_back(new, conn, vault_path)  # (after them: the newest is given back first)
            give_back_rest(new, Path(vault_path))
            new.commit()
            for table in ("set_aside", "entity_aliases", "entities", "relationships", "reified_relationships", "note_graph_state"):
                conn.execute(f"DELETE FROM {table}")
            for table in ("entities", "relationships", "reified_relationships", "entity_aliases", "note_graph_state", "set_aside"):
                found = new.execute(f"SELECT * FROM {table} ORDER BY rowid")  # (in set_aside the newest is the last)
                names = ", ".join('"%s"' % column[0] for column in found.description)
                conn.executemany(f"INSERT INTO {table} ({names}) VALUES ({', '.join('?' * len(found.description))})", map(tuple, found))
            keep_what_was_refused(conn, new)
            conn.commit()
        return not_stored
    except sqlite3.Error as e:  # another program holds it, the disk is full, ...
        raise SystemExit(f"error: the index could not be written ({e}). It is as it was before.") from e
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main(
    vault_path: str = "<vault>",
    db_path: str = _DEFAULT_DB,
    cortex_db: str | None = None,
) -> list[str]:
    """
    Bootstrap GraphRAG index:
    1. Try cortex.db import if available
    2. Fall back to vault scan

    Returns the notes that could not be written into it.
    """
    cortex_path = Path(cortex_db) if cortex_db else Path(db_path).parent / ".cortex.db"
    check_sources(vault_path, db_path, cortex_path)
    conn = get_connection(db_path)

    # Check existing data
    existing = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    if existing > 0:
        print(f"DB already has {existing} entities. Use --force to re-bootstrap.")
        close_connection(conn)
        return []

    # Try cortex.db
    if cortex_path.exists():
        print(f"Importing from cortex.db: {cortex_path}")
        try:
            stats = bootstrap_from_cortex(cortex_path, conn)
            print(f"Cortex import: entities={stats['entities']}, "
                  f"relationships={stats['relationships']}, errors={stats['errors']}")
        except Exception as e:
            print(f"Cortex import failed ({e}), falling back to vault scan...", file=sys.stderr)
            from vault_filter import check_vault
            check_vault(vault_path)
            stats = bootstrap_from_vault(vault_path, conn)
            print(f"Vault scan: notes={stats['notes']}, entities={stats['entities']}, "
                  f"relationships={stats['relationships']}, errors={stats['errors']}")
    else:
        print(f"No cortex.db found at {cortex_path}. Running vault scan...")
        stats = bootstrap_from_vault(vault_path, conn)
        print(f"Vault scan complete: notes={stats['notes']}, entities={stats['entities']}, "
              f"relationships={stats['relationships']}, errors={stats['errors']}")

    close_connection(conn)
    return stats.get("not_stored", [])


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Bootstrap GraphRAG index from cortex.db or vault scan")
    parser.add_argument("--db", default=_DEFAULT_DB)
    parser.add_argument("--vault", default="<vault>")
    parser.add_argument("--cortex", default=None, help="Path to cortex.db (auto-detected if not specified)")
    parser.add_argument("--force", action="store_true", help="Re-bootstrap even if DB has data")
    args = parser.parse_args()

    from vault_filter import VaultUnavailable
    try:
        not_stored = (rebuild if args.force else main)(vault_path=args.vault, db_path=args.db, cortex_db=args.cortex)
    except VaultUnavailable as e:
        raise SystemExit(f"error: {e}")
    if not_stored:
        raise SystemExit(f"error: {not_stored_line(not_stored)}")
