"""Text of handwritten pages, written down by the AI that read them.

Kept in text.sqlite in the data folder, by page UUID, so it survives pages being
added or moved. Samsung's own files are never touched.
"""

import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import config

MAX_TEXT = 60_000
_lock = threading.Lock()


@dataclass
class PageText:
    note_id: str
    page_uuid: str
    page: int
    text: str
    page_hash: str       # the page's content when the text was saved ("" = unknown)
    note_modified: int   # the note's modified time then (imports only know this)
    saved_ms: int
    source: str


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.data_dir() / "text.sqlite", timeout=15)
    con.row_factory = sqlite3.Row
    con.execute(
        "create table if not exists page_text (note_id text, page_uuid text, page int, text text, page_hash text, "
        "note_modified int, saved_ms int, source text, primary key (note_id, page_uuid))"
    )
    con.execute("create table if not exists imported (path text primary key, stamp text)")
    return con


def _rows(query: str, args: tuple = ()) -> list[PageText]:
    con = _connect()
    try:
        return [PageText(**dict(r)) for r in con.execute(query, args)]
    finally:
        con.close()


def for_note(note_id: str) -> dict[str, PageText]:
    """Saved text by page UUID. Imported pages without a UUID use the key '#<page>'."""
    return {r.page_uuid: r for r in _rows("select * from page_text where note_id=?", (note_id,))}


def everything() -> list[PageText]:
    return _rows("select * from page_text order by note_id, page")


def save(item: PageText) -> None:
    with _lock:
        con = _connect()
        try:
            with con:
                con.execute("delete from page_text where note_id=? and page_uuid=?", (item.note_id, f"#{item.page}"))
                con.execute(
                    "insert or replace into page_text values (?,?,?,?,?,?,?,?)",
                    (item.note_id, item.page_uuid, item.page, item.text, item.page_hash, item.note_modified,
                     item.saved_ms, item.source),
                )
        finally:
            con.close()


def delete(note_id: str, page_uuid: str, page: int) -> bool:
    with _lock:
        con = _connect()
        try:
            with con:
                return con.execute("delete from page_text where note_id=? and page_uuid in (?,?)",
                                   (note_id, page_uuid, f"#{page}")).rowcount > 0
        finally:
            con.close()


def lookup(saved: dict[str, PageText], page_uuid: str, page: int) -> PageText | None:
    return saved.get(page_uuid) or saved.get(f"#{page}")


def is_outdated(item: PageText, page_hash: str, note_modified: int) -> bool:
    """True when the page (or, for imports, the note) changed after its text was saved."""
    if item.page_hash:
        return bool(page_hash) and item.page_hash != page_hash
    return bool(item.note_modified) and item.note_modified != note_modified


# ── Import from Markdown ────────────────────────────────────────

_PAGE = re.compile(r"^##[ \t]+(?:p|page[ \t]*)(\d+)\b[^\n]*$", re.I | re.M)


def parse_markdown(text: str) -> tuple[str, int, dict[int, str]]:
    """(note id, note modified ms, {0-based page: text}) from a file with an 'id:' front matter and '## Page N' parts."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    head = re.match(r"---\n(.*?)\n---\n", text, re.S)
    fields = dict(re.findall(r"^(\w+):[ \t]*(.*?)[ \t]*$", head[1], re.M)) if head else {}
    marks = list(_PAGE.finditer(text))
    pages = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[m.end():end]
        if "exported_by" in fields:  # our own export: only the marked part was read from handwriting
            part = re.search(r"<!-- handwriting -->(.*?)<!-- /handwriting -->", body, re.S)
            body = part[1] if part else ""
        body = re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()
        if body and int(m[1]) > 0:
            pages[int(m[1]) - 1] = body[:MAX_TEXT]
    modified = fields.get("modified", "")
    return fields.get("id", "").strip("\"'"), int(modified) if modified.isdigit() else 0, pages


def import_folder(folder: Path) -> dict:
    """Load new or changed .md files. Text saved by hand on a page is replaced only by a newer import."""
    done = {"files": 0, "pages": 0, "skipped": []}
    with _lock:
        con = _connect()
        try:
            known = dict(con.execute("select path, stamp from imported").fetchall())
            for path in sorted(folder.glob("*.md")):
                stat = path.stat()
                stamp = f"{stat.st_size}-{stat.st_mtime_ns}"
                if known.get(str(path)) == stamp:
                    continue
                note_id, modified, pages = parse_markdown(path.read_text("utf-8", errors="replace"))
                if not note_id or not pages:
                    done["skipped"].append(path.name)
                    continue
                saved_ms = int(stat.st_mtime * 1000)
                with con:
                    con.execute("delete from page_text where note_id=? and source='import'", (note_id,))
                    con.executemany(
                        "insert or replace into page_text values (?,?,?,?,'',?,?,'import')",
                        [(note_id, f"#{p}", p, t, modified, saved_ms) for p, t in pages.items()],
                    )
                    con.execute("insert or replace into imported values (?,?)", (str(path), stamp))
                done["files"] += 1
                done["pages"] += len(pages)
        finally:
            con.close()
    return done


_last_sync = 0.0


def sync_imports() -> None:
    """Pick up changes in the folders listed as import_dirs in config.json (at most every 30 s)."""
    global _last_sync
    if time.monotonic() - _last_sync < 30 and _last_sync:
        return
    _last_sync = time.monotonic()
    for folder in config.settings().get("import_dirs") or []:
        path = Path(str(folder)).expanduser()
        if path.is_dir():
            import_folder(path)
