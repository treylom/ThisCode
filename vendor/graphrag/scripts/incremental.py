"""
incremental.py — Incremental update: detect changes, re-extract, sync frontmatter hash
Python 3.12 compatible
"""
from __future__ import annotations

from pathlib import Path as _PathBootstrap
_PROJECT_DIR = _PathBootstrap(__file__).resolve().parents[3]
_DEFAULT_DB = str(_PROJECT_DIR / ".team-os/graphrag/index/vault_graph.db")

import contextlib
import json
import sqlite3
import sys
import unicodedata
from collections.abc import Container
from pathlib import Path
from typing import Any

from graphrag_core import (
    get_connection,
    check_frontmatter,
    close_connection,
    compute_content_hash,
    compute_frontmatter_hash,
    open_to_look,
)

try:
    import yaml
except ImportError:
    raise ImportError("pyyaml not installed. Run: pip install 'pyyaml>=6.0'")

import re

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


def _parse_frontmatter(content: str) -> tuple[dict, str]:
    m = _FM_RE.match(content)
    if not m:
        return {}, content
    try:
        fm = yaml.safe_load(m.group(1)) or {}
        if isinstance(fm, dict):
            check_frontmatter(fm)
    except Exception:  # YAMLError, and e.g. ValueError for an impossible date
        fm = {}
    return fm if isinstance(fm, dict) else {}, content[m.end():]


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------

def detect_changes(
    conn: sqlite3.Connection,
    vault_path: str | Path,
) -> dict[str, list[str]]:
    """
    Compare vault .md files against note_graph_state.
    Returns: {"added": [...], "modified": [...], "deleted": [...]}
    """
    vault = Path(vault_path)
    changes: dict[str, list[str]] = {"added": [], "modified": [], "deleted": []}

    # Build set of all current .md files — exclude rule in vault_filter.py
    from vault_filter import VaultUnavailable, check_vault, still_there, walk_vault_md
    check_vault(vault_path)
    current_files: dict[str, Path] = {}
    for f in walk_vault_md(vault):
        rel = str(f.relative_to(vault))
        current_files[rel] = f
    if any(row[0] not in current_files for row in conn.execute("SELECT note_path FROM note_graph_state")):
        # One that is moved while the folders are read may be in neither place: they are read again before it counts as deleted.
        for f in walk_vault_md(vault):
            current_files.setdefault(str(f.relative_to(vault)), f)
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    check_vault(vault_path, db_path, md_files=current_files.values())

    # Fetch all known states
    known_states: dict[str, str] = {
        row["note_path"]: row["content_hash"]
        for row in conn.execute("SELECT note_path, content_hash FROM note_graph_state")
    }

    could_read = False
    unread: list[str] = []
    for rel_path, abs_path in current_files.items():
        try:
            content = abs_path.read_text(encoding="utf-8")
            could_read = True
            fm, body = _parse_frontmatter(content)
            current_hash = compute_content_hash(body, fm)
        except Exception:
            unread.append(rel_path)
            continue

        if rel_path not in known_states:
            changes["added"].append(rel_path)
        elif known_states[rel_path] != current_hash:
            changes["modified"].append(rel_path)

    # The vault can go away after the look above: nothing is called deleted when not one note could be read.
    if known_states and not could_read:
        raise VaultUnavailable(f"no notes that can be read in {vault_path} but the index holds some; index left unchanged.")

    if unread:
        print(f"{len(unread)} note(s) cannot be read right now (not UTF-8 text, or no permission); what the index has of them stays as it is: "
              f"{', '.join(sorted(unread)[:3])}{' …' if len(unread) > 3 else ''}", file=sys.stderr)

    # Deleted: in DB but not on disk
    kept = set(still_there(vault, known_states, current_files))
    if kept:
        print(f"{len(kept)} note(s) cannot be looked at right now and stay in the index as they are: "
              f"{', '.join(sorted(kept)[:3])}{' …' if len(kept) > 3 else ''}", file=sys.stderr)
    held = waiting(known_states.keys() - current_files.keys() - kept, set(unread) - known_states.keys())
    if held:
        print(f"{len(held)} note(s) that are not in their place any more stay in the index, because a note of the same name cannot be read "
              f"and may be the one, moved: {', '.join(f'{old} ({new})' for old, new in sorted(held.items())[:3])}{' …' if len(held) > 3 else ''}. "
              "Save the one in brackets as UTF-8 text, or delete it.", file=sys.stderr)
    kept |= held.keys()
    for rel_path in known_states:
        if rel_path not in current_files and rel_path not in kept:
            changes["deleted"].append(rel_path)

    return changes


# ---------------------------------------------------------------------------
# Incremental update
# ---------------------------------------------------------------------------

def _names(conn: sqlite3.Connection, where: str = "", *values: Any) -> list[dict[str, Any]]:
    return [{key: value for key, value in row.items() if key != "id"} for row in _dicts(conn, f"SELECT * FROM entity_aliases {where}", *values)]


def _take_names(conn: sqlite3.Connection, rel_path: str) -> list[dict[str, Any]]:
    """The other names (entity_aliases) of this note's entities. They must go before the entities can."""
    mine = "entity_id IN (SELECT id FROM entities WHERE source_note = ?)"
    names = _names(conn, f"WHERE {mine}", rel_path)
    conn.execute(f"DELETE FROM entity_aliases WHERE {mine}", (rel_path,))
    return names


def put_names_back(conn: sqlite3.Connection, names: list[dict[str, Any]]) -> None:
    """For the entities that are there (again)."""
    for row in names:
        if conn.execute("SELECT 1 FROM entities WHERE id = ?", (row["entity_id"],)).fetchone():
            _put(conn, "entity_aliases", row)


def _same(name: str) -> str:
    return unicodedata.normalize("NFC", name).strip().lower()


def _name(path: str) -> str:
    """Notes with the same one are one entity. (Mac programs may write 한 or é in parts when they move a file: the same name.)"""
    return _same(Path(path).stem)


# No look at the folders proves that a note is gone: it can be on its way, however often one looks. So what somebody
# added to a note, and what no reading of notes brings back, is never deleted with it. It is set aside, and a note
# of that name gets it back with the very transaction that takes the note in.

def make_room_aside(conn: sqlite3.Connection) -> None:
    """The table comes with its first row, not with the others when an index is opened: a search has to
    open one of 1.6.0 that is read-only, or that another program writes."""
    conn.execute("""CREATE TABLE IF NOT EXISTS set_aside (
        table_name TEXT NOT NULL,
        row_key    TEXT NOT NULL,
        note_name  TEXT NOT NULL,
        content    TEXT NOT NULL,               -- JSON: [the row, the entities at both ends]
        PRIMARY KEY (table_name, row_key, note_name, content)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_set_aside_name ON set_aside(note_name)")


_REST = ": a column is gone"  # (after the name of the table: only kept, so that its value is not lost)


def _nothing_aside(conn: sqlite3.Connection) -> bool:
    return not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'set_aside'").fetchone()


def _keep_aside(conn: sqlite3.Connection, table: str, key: str, name: str, row: dict[str, Any], ends: list[dict[str, Any]]) -> None:
    make_room_aside(conn)
    text = json.dumps([row, ends], ensure_ascii=False, default=lambda value: {"hex": bytes(value).hex()})
    conn.execute("INSERT OR REPLACE INTO set_aside (table_name, row_key, note_name, content) VALUES (?, ?, ?, ?)", (table, key, name, text))  # (the newest has the highest rowid)


def _give_numbers(conn: sqlite3.Connection, where: str = "", *values: Any) -> None:
    """To rows that somebody put in without an id (SQLite takes them): without one they could not be found again."""
    for table in ("relationships", "reified_relationships"):
        conn.execute(f"UPDATE {table} SET id = lower(hex(randomblob(16))) WHERE id IS NULL {where}", values)


def _dicts(conn: sqlite3.Connection, sql: str, *values: Any) -> list[dict[str, Any]]:
    """The rows, of a SELECT * without the columns that SQLite computes itself (GENERATED ALWAYS AS)."""
    cursor = conn.execute(sql, values)
    rows = [dict(zip([column[0] for column in cursor.description], row)) for row in cursor]
    if rows and sql.startswith("SELECT * FROM "):
        computed = {column[1] for column in conn.execute(f"PRAGMA table_xinfo({sql.split()[3]})") if column[6]}
        if computed:
            rows = [{name: value for name, value in row.items() if name not in computed} for row in rows]
    return rows


def _set_names_aside(conn: sqlite3.Connection, names: list[dict[str, Any]], called: dict[str, str]) -> None:
    """Those of these other names (entity_aliases) that somebody added and that are not in: their entity is not there, or a
    rule of somebody's own refused them. called = {entity: name}"""
    from entity_extractor import _entity_id
    for row in names:
        key = row["entity_id"]
        if row["alias_type"] != "frontmatter" and not _is_in(conn, "entity_aliases", row):
            name = called.get(key, "")
            tag = "#tag:" if key == _entity_id(f"#tag:{name}") else ""
            _keep_aside(conn, "entity_aliases", f"{key}\n{row['alias_name']}", tag + _same(name), row, [])


def _give_back(conn: sqlite3.Connection, rel_path: str | None, content: str, found: list[Any]) -> None:
    """These rows of set_aside, to this note. What cannot be put in now, for example because somebody has
    added a row with the same id since, stays where it is."""
    from entity_extractor import _entity_id, is_from_note_sentence, is_from_note_text
    from frontmatter_sync import left_the_header

    there = lambda sql, *values: conn.execute(sql, values).fetchone()
    me = _entity_id(Path(rel_path).stem) if rel_path else ""
    for number, table, text in found:
        if table.endswith(_REST):
            continue
        whole = True
        row, ends = json.loads(text, object_hook=lambda value: bytes.fromhex(value["hex"]) if value.keys() == {"hex"} else value)
        if table == "entity_aliases":
            row["entity_id"] = next((key for key in (row["entity_id"], me) if there("SELECT 1 FROM entities WHERE id = ?", key)), None)
            if not row["entity_id"]:
                continue
            now = there("SELECT alias_type FROM entity_aliases WHERE entity_id = ? AND alias_name = ?", row["entity_id"], row["alias_name"])
            if now and now[0] != "frontmatter":
                continue
            try:
                whole = _put(conn, table, row, replace=True)
            except sqlite3.IntegrityError as e:
                if "constraint failed" not in str(e):
                    raise
                continue  # (a rule of somebody's own, that a newer row meets)
        elif not rel_path and table != "relationships":
            continue
        elif table == "entities":  # an end of such a relation, whose own note was away when that was put in
            conn.execute("UPDATE entities SET source_note = ? WHERE id = ? AND id = ? AND source_note IS NULL", (rel_path, row["id"], me))
        else:
            now = _dicts(conn, f"SELECT * FROM {table} WHERE id = ?", row["id"])
            if now and not (is_from_note_text if table == "relationships" else is_from_note_sentence)(now[0]):
                continue
            if table == "relationships":
                have = {entity["id"] for entity in ends} | {key for key in (row["source_id"], row["target_id"]) if there("SELECT 1 FROM entities WHERE id = ?", key)}
                if not {row["source_id"], row["target_id"]} <= have or rel_path and left_the_header(row, content):
                    continue
            for entity in ends:
                place = entity["source_note"]
                if place and place != rel_path and not there("SELECT 1 FROM note_graph_state WHERE note_path = ?", place):
                    entity["source_note"] = rel_path if entity["id"] == me else None
                    if entity["id"] == _entity_id(Path(place).stem) != me and not there("SELECT 1 FROM entities WHERE id = ?", entity["id"]):
                        _keep_aside(conn, "entities", entity["id"], _name(place), {"id": entity["id"]}, [])
                _put(conn, "entities", entity)
            row["source_note"] = rel_path or row["source_note"]
            try:
                whole = _put(conn, table, row, replace=True)
            except sqlite3.IntegrityError as e:
                if "constraint failed" not in str(e):
                    raise
                continue  # (a link with a type from relabel/ has the number of the plain one)
        if whole:
            conn.execute("DELETE FROM set_aside WHERE rowid = ?", (number,))
        elif whole is not None:  # the row is back, once: whoever deletes it now means it
            conn.execute("UPDATE OR REPLACE set_aside SET table_name = ? WHERE rowid = ?", (table + _REST, number))


def give_back(conn: sqlite3.Connection, rel_path: str, content: str) -> None:
    """The note is in the index now: it gets what was set aside for its name, the newest first."""
    if _nothing_aside(conn):
        return
    _give_back(conn, rel_path, content, conn.execute(
        "SELECT rowid, table_name, content FROM set_aside WHERE note_name = ? ORDER BY rowid DESC", (_name(rel_path),)).fetchall())


def give_back_rest(conn: sqlite3.Connection, vault: Path) -> None:
    """What was set aside although its note is there, or that needs none: when a note of the same name went, for example."""
    names = set() if _nothing_aside(conn) else {row[0] for row in conn.execute("SELECT DISTINCT note_name FROM set_aside")}
    if not names:
        return
    for (path,) in conn.execute("SELECT note_path FROM note_graph_state ORDER BY note_path").fetchall():
        if _name(path) in names:
            with contextlib.suppress(OSError, UnicodeDecodeError):
                give_back(conn, path, (vault / path).read_text(encoding="utf-8"))
    _give_back(conn, None, "", conn.execute("SELECT rowid, table_name, content FROM set_aside WHERE table_name = 'entity_aliases' OR note_name = '' ORDER BY rowid DESC").fetchall())


def _unlike(old: str, old_hash: str | None, new: str, new_hash: str | None) -> tuple[bool, bool]:
    """Sorts first, among notes of one name, the one with the same text, or else the one in the same folder."""
    return not old_hash or old_hash != new_hash, str(Path(old).parent).lower() != str(Path(new).parent).lower()


def moved_notes(gone: dict[str, str | None], new: dict[str, str | None]) -> dict[str, str]:
    """{new path: old path} of the notes that only lie in another folder now. Both are {path: content_hash}. When
    another note of the same name is new too: the one with the same text, or else the one in the same folder."""
    names: dict[str, list[str]] = {}
    for path in sorted(new):
        names.setdefault(_name(path), []).append(path)
    pairs = sorted((*_unlike(old, gone[old], path, new[path]), old, path)
                   for old in gone for path in names.get(_name(old), []))
    moved: dict[str, str] = {}
    taken: set[str] = set()
    for _, _, old, path in pairs:
        if path not in moved and old not in taken:
            moved[path] = old
            taken.add(old)
    return moved


def waiting(gone: set[str], unread: set[str]) -> dict[str, str]:
    """Those of ``gone`` that may only have been moved, each with the note of its name that cannot be read right now."""
    names = {_name(path): path for path in sorted(unread, reverse=True)}
    return {path: names[_name(path)] for path in gone if _name(path) in names}


def _hash_on_disk(vault: Path, path: str) -> str | None:
    try:
        fm, body = _parse_frontmatter((vault / path).read_text(encoding="utf-8"))
        return compute_content_hash(body, fm)
    except (OSError, ValueError):
        return None


def _move(conn: sqlite3.Connection, old: str, new: str) -> None:
    for table in ("entities", "relationships", "reified_relationships"):
        conn.execute(f"UPDATE {table} SET source_note = ? WHERE source_note = ?", (new, old))
    conn.execute("DELETE FROM note_graph_state WHERE note_path = ?", (old,))


def _take_sentences(conn: sqlite3.Connection, rel_path: str) -> dict[str, list[str]]:
    """{id: entities in it} of the rows that were read in a sentence of this note, which are taken out."""
    from entity_extractor import is_from_note_sentence
    rows = conn.execute("SELECT * FROM reified_relationships WHERE source_note = ?", (rel_path,)).fetchall()
    mine = {row["id"]: json.loads(row["participant_ids"]) for row in rows if is_from_note_sentence(row)}
    conn.executemany("DELETE FROM reified_relationships WHERE id = ?", [(key,) for key in mine])
    return mine


def _put_shared_sentences_back(conn: sqlite3.Connection, vault: Path, taken: dict[str, list[str]], failed: Container[str]) -> None:
    """A sentence of kim about lee and park and one of lee about kim and park are one row: it stays while one of them is there."""
    from entity_extractor import _entity_id, extract_entities_from_note, reified_row

    missing = {key for key in taken if not conn.execute("SELECT 1 FROM reified_relationships WHERE id = ?", (key,)).fetchone()}
    if not missing:
        return
    speakers = {entity for key in missing for entity in taken[key]}
    for path in [row[0] for row in conn.execute("SELECT note_path FROM note_graph_state")]:
        if path in failed or _entity_id(Path(path).stem) not in speakers:
            continue
        try:
            content = (vault / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for event in extract_entities_from_note(path, content, use_llm=False)[2]:
            if event["id"] in missing:
                _put(conn, "reified_relationships", reified_row(event))


def _is_in(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> bool:
    keys = ("entity_id", "alias_name") if table == "entity_aliases" else ("id",)
    return conn.execute(f"SELECT 1 FROM {table} WHERE {' AND '.join(f'{key} = ?' for key in keys)}", [row[key] for key in keys]).fetchone() is not None


def _put(conn: sqlite3.Connection, table: str, row: dict[str, Any], replace: bool = False) -> bool | None:
    """Is all of it in? (A column of one's own can be gone since, or have another name.)
    None: it is not in, without an error. A trigger of somebody's own can say RAISE(IGNORE), or take the row out again.
    ``replace``: the row with the same key. Never another one, when somebody made more columns UNIQUE: that raises IntegrityError."""
    there = {column[1]: column[3] for column in conn.execute(f"PRAGMA table_info({table})")}  # {name: NOT NULL}
    fits = {name: value for name, value in row.items() if name in there and not (value is None and there[name])}
    names = ['"%s"' % name for name in fits]
    key = "entity_id, alias_name" if table == "entity_aliases" else "id"
    same = ", ".join("%s = excluded.%s" % (name, name) for name in names)
    done = conn.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) ON CONFLICT "
                 + (f"({key}) DO UPDATE SET {same}" if replace else "DO NOTHING"), list(fits.values())).rowcount
    if replace and not done or not _is_in(conn, table, row):
        return None
    return all(value is None or name in there for name, value in row.items())


@contextlib.contextmanager
def _all_or_nothing(conn: sqlite3.Connection):
    """What is written inside is committed together, or not at all."""
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _namesakes(conn: sqlite3.Connection, changes: dict[str, list[str]], moved: dict[str, str]) -> dict[str, dict[str, str]]:
    """{name: {path: content_hash in the index}} of the changed notes that have, or had, another one of their name.
    Such notes are one entity and share its relations."""
    changed = {path for paths in changes.values() for path in paths}
    names: dict[str, dict[str, str]] = {_name(path): {} for path in changed}
    for path, content_hash in conn.execute("SELECT note_path, content_hash FROM note_graph_state ORDER BY note_path"):
        if _name(path) in names:
            names[_name(path)][path] = content_hash or ""
    for path in changes.get("added", []):
        names[_name(path)].setdefault(path, "")
    away = set(moved.values())
    return {name: group for name, group in names.items() if len(set(group) - away) > 1}


def _read_namesakes_again(conn: sqlite3.Connection, vault: Path, hashes: dict[str, str], failed: Container[str]) -> None:
    """What was taken out with one note of a name is put in again when another one says it too. Until this is done
    their content_hash is empty, so that the next update reads them again if this one does not come so far."""
    from entity_extractor import extract_entities_from_note, reified_row

    for path, content_hash in hashes.items():
        if path in failed:
            continue  # the index has its old text; the next update reads it again
        try:
            content = (vault / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            pass
        else:
            entities, relationships, reified = extract_entities_from_note(path, content, use_llm=False)
            for table, rows in (("entities", entities), ("relationships", relationships), ("reified_relationships", map(reified_row, reified))):
                for row in rows:
                    _put(conn, table, row)
        conn.execute("UPDATE note_graph_state SET content_hash = ? WHERE note_path = ?", (content_hash, path))


def _heir(row: Any, notes: list[str], vault: Path) -> str | None:
    """The one of these notes to which a relation that somebody added belongs now that its own note is gone.
    Notes of one name are one entity; a connection in a header goes to one that has it in its header too."""
    from frontmatter_sync import left_the_header
    for path in notes:
        try:
            if left_the_header(row, (vault / path).read_text(encoding="utf-8")):
                continue
        except (OSError, UnicodeDecodeError):
            pass
        return path
    return None


def _hand_over(conn: sqlite3.Connection, vault: Path, rel_path: str, others: list[str]) -> None:
    """The note goes and others of its name stay: what somebody added is theirs now, however it came that the
    index knew them both (e.g. the note was moved while its folder was read)."""
    from entity_extractor import is_from_note_text
    for rel in conn.execute("SELECT * FROM relationships WHERE source_note = ?", (rel_path,)).fetchall():
        heir = None if is_from_note_text(rel) else _heir(rel, others, vault)
        if heir:
            conn.execute("UPDATE relationships SET source_note = ? WHERE id = ?", (heir, rel["id"]))
    conn.execute("UPDATE reified_relationships SET source_note = ? WHERE source_note = ?", (others[0], rel_path))


def put_meanings_back(conn: sqlite3.Connection, before: sqlite3.Connection, vault_path: str | Path) -> None:
    """The relations that an index had ``before`` and that no reading of the notes brings back (see
    is_from_note_text), with the entities at both ends, and the other names. Those of a note that is gone, with no
    other one of its name, are set aside; a relation that was in a header and is not any more is left out."""
    from entity_extractor import _entity_id, is_from_note_sentence, is_from_note_text
    from frontmatter_sync import left_the_header

    def rows(sql, *values):
        return _dicts(before, sql, *values)

    _give_numbers(before)

    known, old = ({row[0]: row[1] for row in db.execute("SELECT note_path, content_hash FROM note_graph_state")} for db in (conn, before))
    now = {path: new for new, path in moved_notes({path: old[path] for path in old.keys() - known.keys()},
                                                  {path: known[path] for path in known.keys() - old.keys()}).items()}

    names: dict[str, list[str]] = {}
    for path in known:
        names.setdefault(_name(path), []).append(path)

    def gone(note):  # (source_note can also be a word of whoever added the row)
        return note not in known and (note in old or str(note).endswith(".md") and _name(note) in names)  # (up to 1.6.0 a row could keep the old place)

    def others(note):
        return sorted(names.get(_name(note), []), key=lambda path: (*_unlike(note, old.get(note), path, known[path]), path))

    for event in rows("SELECT * FROM reified_relationships"):
        event["source_note"] = now.get(event["source_note"], event["source_note"])
        if gone(event["source_note"]):
            event["source_note"] = next(iter(others(event["source_note"])), event["source_note"])
        if is_from_note_sentence(event):
            continue
        if gone(event["source_note"]):
            _keep_aside(conn, "reified_relationships", event["id"], _name(event["source_note"]), event, [])
        else:
            _put(conn, "reified_relationships", event, replace=True)
    for rel in rows("SELECT * FROM relationships"):
        if is_from_note_text(rel):
            continue
        rel["source_note"] = now.get(rel["source_note"], rel["source_note"])
        if gone(rel["source_note"]):
            rel["source_note"] = _heir(rel, others(rel["source_note"]), Path(vault_path)) or rel["source_note"]
        if gone(rel["source_note"]):
            _keep_aside(conn, "relationships", rel["id"], _name(rel["source_note"]), rel,
                        rows("SELECT * FROM entities WHERE id IN (?, ?)", rel["source_id"], rel["target_id"]))
            continue
        if rel["source_note"] in known:
            with contextlib.suppress(OSError, UnicodeDecodeError):  # (it can have been moved just now)
                if left_the_header(rel, (Path(vault_path) / rel["source_note"]).read_text(encoding="utf-8")):
                    continue
        ends = [rows("SELECT * FROM entities WHERE id = ?", rel[end]) for end in ("source_id", "target_id")]
        if all(ends):
            for (entity,) in ends:
                old_place = entity["source_note"]
                entity["source_note"] = now.get(old_place, old_place)
                if old_place in now and entity["id"] == _entity_id(Path(old_place).stem) != _entity_id(Path(now[old_place]).stem):
                    entity["source_note"] = None  # (the name is written in another way now: NFC, NFD)
                _put(conn, "entities", entity)
            # A link that got its meaning later (relabel/) has the number of the plain one, which is there again.
            _put(conn, "relationships", rel, replace=True)
        else:  # (put in while foreign keys were not looked at)
            _keep_aside(conn, "relationships", rel["id"], _name(rel["source_note"]) if rel["source_note"] in known else "", rel, [entity for end in ends for entity in end])
    names = _names(before)
    put_names_back(conn, names)
    _set_names_aside(conn, names, dict(before.execute("SELECT id, name FROM entities").fetchall()))


def keep_what_was_refused(conn: sqlite3.Connection, new: sqlite3.Connection) -> None:
    """``conn`` got the rows of ``new``: what somebody added and a rule of ``conn`` did not take (see _put) is set aside."""
    from entity_extractor import is_from_note_sentence, is_from_note_text
    known = {row[0] for row in new.execute("SELECT note_path FROM note_graph_state")}
    for table, from_text in (("relationships", is_from_note_text), ("reified_relationships", is_from_note_sentence)):
        for row in _dicts(new, f"SELECT * FROM {table}"):
            if not from_text(row) and not _is_in(conn, table, row):
                ends = _dicts(new, "SELECT * FROM entities WHERE id IN (?, ?)", row["source_id"], row["target_id"]) if table == "relationships" else []
                _keep_aside(conn, table, row["id"], _name(row["source_note"]) if table != "relationships" or row["source_note"] in known else "", row, ends)
    _set_names_aside(conn, _names(new), dict(new.execute("SELECT id, name FROM entities").fetchall()))


def incremental_update(
    conn: sqlite3.Connection,
    vault_path: str | Path,
    changes: dict[str, list[str]],
    use_llm: bool = False,
    failed: dict[str, Exception] | None = None,
) -> dict[str, Any]:
    """
    Process only changed notes:
    - added/modified: re-extract entities + relationships, update state
    - deleted: remove entities sourced from deleted notes

    After each note: immediately update frontmatter_hash to prevent infinite loop.

    A note that fails, or where the update is cut off, stays in the index as it was, all of it. The next update
    goes on from there. ``failed`` gets those notes, and why, and those of which only a part is in it for now.
    """
    from entity_extractor import _entity_id, extract_entities_from_note, is_from_note_text, save_to_db
    from frontmatter_sync import left_the_header

    vault = Path(vault_path)
    stats = {"added": 0, "modified": 0, "deleted": 0, "errors": 0}
    deleted = set(changes.get("deleted", []))
    gone = {path: content_hash for path, content_hash in conn.execute("SELECT note_path, content_hash FROM note_graph_state")
            if path in deleted}
    names_gone = {_name(path) for path in gone}
    moved = moved_notes(gone, {path: _hash_on_disk(vault, path) for path in changes.get("added", []) if _name(path) in names_gone})
    failed = {} if failed is None else failed
    namesakes = _namesakes(conn, changes, moved)
    marked: set[str] = set()
    sentences: dict[str, list[str]] = {}

    def mark_namesakes(name: str) -> None:
        if name in namesakes and name not in marked:
            conn.executemany("UPDATE note_graph_state SET content_hash = '' WHERE note_path = ?", [(path,) for path in namesakes[name]])

    # Process added + modified
    for rel_path in changes.get("added", []) + changes.get("modified", []):
        abs_path = vault / rel_path
        if not abs_path.exists():
            stats["errors"] += 1
            failed[rel_path] = FileNotFoundError("it is not there any more")
            continue

        try:
            content = abs_path.read_text(encoding="utf-8")
            fm, body = _parse_frontmatter(content)

            content_hash = compute_content_hash(body, fm)
            fm_hash = compute_frontmatter_hash(fm)

            with _all_or_nothing(conn):
                # Remove old extractions from this note.
                # track① guard (2026-07-15): only delete relations that come from the text of the
                # note, so that semantically re-labeled relations (parent/precedes/cites/... from the
                # track① merge) survive incremental re-extraction. Re-extraction regenerates the others.
                # NOTE: the deleted-note cleanup below (L~182) must stay unguarded —
                # full delete is correct there (guarding it would leave orphan relations).
                if rel_path in moved:
                    _move(conn, moved[rel_path], rel_path)
                conn.executemany(
                    "DELETE FROM relationships WHERE id = ?",
                    [(rel["id"],) for rel in conn.execute("SELECT * FROM relationships WHERE source_note = ?", (rel_path,)).fetchall()
                     if is_from_note_text(rel) or left_the_header(rel, content)],
                )
                sentences.update(_take_sentences(conn, rel_path))
                called = dict(conn.execute("SELECT id, name FROM entities WHERE source_note = ?", (rel_path,)).fetchall())
                names = _take_names(conn, rel_path)
                # Only remove entities that originated from this note and aren't referenced any more: not by
                # another note, and not by a relation the guard above has kept (it would go with its entity).
                conn.execute(
                    """DELETE FROM entities WHERE source_note = ?
                       AND id NOT IN (
                           SELECT source_id FROM relationships
                           UNION
                           SELECT target_id FROM relationships
                       )""",
                    (rel_path,),
                )
                if rel_path in moved and _entity_id(Path(moved[rel_path]).stem) != _entity_id(Path(rel_path).stem):
                    # Its name is written in another way now (NFC, NFD): the entity of the old one is that of no note.
                    conn.execute("UPDATE entities SET source_note = NULL WHERE source_note = ? AND id = ?", (rel_path, _entity_id(Path(moved[rel_path]).stem)))

                # Re-extract (entities + binary rels + reified N-ary)
                entities, relationships, reified = extract_entities_from_note(
                    rel_path, content, use_llm=use_llm
                )
                save_to_db(conn, entities, relationships, rel_path, reified)
                put_names_back(conn, names)
                _set_names_aside(conn, names, called)
                give_back(conn, rel_path, content)

                # G6: Immediately update frontmatter_hash to prevent infinite sync loop
                conn.execute(
                    """INSERT INTO note_graph_state (note_path, content_hash, frontmatter_hash, graph_synced)
                       VALUES (?, ?, ?, 0)
                       ON CONFLICT(note_path) DO UPDATE SET
                           content_hash     = excluded.content_hash,
                           frontmatter_hash = excluded.frontmatter_hash,
                           last_indexed     = datetime('now'),
                           graph_synced     = 0""",
                    (rel_path, "" if _name(rel_path) in namesakes else content_hash, fm_hash),
                )
                mark_namesakes(_name(rel_path))
            if _name(rel_path) in namesakes:
                marked.add(_name(rel_path))
                namesakes[_name(rel_path)][rel_path] = content_hash

            if rel_path in changes.get("added", []):
                stats["added"] += 1
            else:
                stats["modified"] += 1

        except Exception as e:  # the note stays in the index as it was
            failed[rel_path] = e
            stats["errors"] += 1
            with contextlib.suppress(sqlite3.Error), _all_or_nothing(conn):
                conn.execute(
                    "INSERT INTO sync_log (operation, note_path, status, source) VALUES ('incremental_update', ?, 'error', ?)",
                    (rel_path, str(e)),
                )

    # Process deleted
    not_yet = {moved[new] for new in failed if new in moved}  # the new place could not be read: the old one stays
    for rel_path in changes.get("deleted", []):
        if rel_path in not_yet:
            continue
        try:
            with _all_or_nothing(conn):
                _give_numbers(conn, "AND source_note = ?", rel_path)
                sentences.update(_take_sentences(conn, rel_path))
                hashes = namesakes.get(_name(rel_path), {})
                others = sorted((path for path in hashes if path != rel_path
                                 and conn.execute("SELECT 1 FROM note_graph_state WHERE note_path = ?", (path,)).fetchone()),
                                key=lambda path: (*_unlike(rel_path, gone.get(rel_path), path, hashes[path]), path))
                if others:
                    _hand_over(conn, vault, rel_path, others)
                for rel in _dicts(conn, "SELECT * FROM relationships WHERE source_note = ?", rel_path):
                    if not is_from_note_text(rel):
                        _keep_aside(conn, "relationships", rel["id"], _name(rel_path), rel,
                                    _dicts(conn, "SELECT * FROM entities WHERE id IN (?, ?)", rel["source_id"], rel["target_id"]))
                for event in _dicts(conn, "SELECT * FROM reified_relationships WHERE source_note = ?", rel_path):
                    _keep_aside(conn, "reified_relationships", event["id"], _name(rel_path), event, [])
                conn.execute("DELETE FROM relationships WHERE source_note = ?", (rel_path,))
                conn.execute("DELETE FROM reified_relationships WHERE source_note = ?", (rel_path,))
                # Another note of its name is still there: their entity is that one's now, with its other names.
                mine = _entity_id(Path(rel_path).stem)
                for other in [path for path in others if _entity_id(Path(path).stem) == mine][:1]:
                    conn.execute("UPDATE entities SET source_note = ? WHERE id = ? AND source_note = ?", (other, mine, rel_path))
                called = dict(conn.execute("SELECT id, name FROM entities WHERE source_note = ?", (rel_path,)).fetchall())
                names = _take_names(conn, rel_path)
                conn.execute(
                    """DELETE FROM entities WHERE source_note = ?
                       AND id NOT IN (
                           SELECT DISTINCT source_id FROM relationships
                           UNION
                           SELECT DISTINCT target_id FROM relationships
                       )""",
                    (rel_path,),
                )
                put_names_back(conn, names)
                _set_names_aside(conn, names, called)
                conn.execute("DELETE FROM note_graph_state WHERE note_path = ?", (rel_path,))
                conn.execute(
                    "INSERT INTO sync_log (operation, note_path, status, source) VALUES ('delete', ?, 'done', 'incremental')",
                    (rel_path,),
                )
                mark_namesakes(_name(rel_path))
            if _name(rel_path) in namesakes:
                marked.add(_name(rel_path))
                del namesakes[_name(rel_path)][rel_path]
            stats["deleted"] += 1
        except Exception as e:
            failed[rel_path] = e
            stats["errors"] += 1

    try:
        with _all_or_nothing(conn):
            give_back_rest(conn, vault)
    except sqlite3.Error as e:
        print(f"What was added to a note may be missing in the index until the next update: {e}", file=sys.stderr)
        stats["errors"] += 1
    if failed:
        print(f"{len(failed)} note(s) could not be taken in and stay in the index as they were; the next update tries again: "
              + ", ".join(f"{path} ({reason})" for path, reason in list(failed.items())[:3]) + (" …" if len(failed) > 3 else ""), file=sys.stderr)
    for name in sorted(marked):
        try:
            with _all_or_nothing(conn):
                _read_namesakes_again(conn, vault, namesakes[name], failed)
        except Exception as e:
            print(f"The notes called {name} are read again by the next update: {e}", file=sys.stderr)
            stats["errors"] += 1
            for path in namesakes[name]:
                failed.setdefault(path, e)
    try:
        with _all_or_nothing(conn):
            _put_shared_sentences_back(conn, vault, sentences, failed)
    except Exception as e:
        print(f"Sentences that two notes share may be missing in the index until the next build: {e}", file=sys.stderr)
        stats["errors"] += 1
    return stats


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Incremental GraphRAG update")
    parser.add_argument("--db", default=_DEFAULT_DB)
    parser.add_argument("--vault", default="<vault>")
    parser.add_argument("--llm", action="store_true", help="Enable LLM extraction")
    parser.add_argument("--dry-run", action="store_true", help="Detect changes only, don't update")
    args = parser.parse_args()

    from vault_filter import VaultUnavailable, check_vault
    try:
        check_vault(args.vault, args.db)
        conn = open_to_look(args.db) if args.dry_run else get_connection(args.db)
        changes = detect_changes(conn, args.vault)
    except VaultUnavailable as e:
        sys.exit(f"error: {e}")

    total_changes = sum(len(v) for v in changes.values())
    print(f"Changes detected: added={len(changes['added'])}, "
          f"modified={len(changes['modified'])}, deleted={len(changes['deleted'])}")

    if args.dry_run or total_changes == 0:
        # (Without changes: what was set aside, when its note is there after all.)
        errors = 0 if args.dry_run else incremental_update(conn, args.vault, changes)["errors"]
        if total_changes == 0:
            print("No note has changed." if errors else "No changes. Nothing to do.")
        close_connection(conn)
        sys.exit(1 if errors else 0)

    stats = incremental_update(conn, args.vault, changes, use_llm=args.llm)
    print(f"Update complete: {stats}")
    close_connection(conn)
    sys.exit(1 if stats["errors"] else 0)
