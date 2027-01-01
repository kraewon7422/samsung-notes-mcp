"""Search over titles, typed text, text boxes, printed PDF text and saved handwriting text."""

import json
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import config, render, textstore
from .sources import Library, Note, NotesError, date

WEIGHTS = {"title": 12, "handwriting": 6, "typed": 4, "pdf": 1}
_HANGUL = re.compile("[\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f]")
_index_lock = threading.Lock()


def fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def parse_query(query: str) -> list[str]:
    """Words, with "quoted phrases" kept together."""
    terms = [fold(a or b) for a, b in re.findall(r'"([^"]+)"|(\S+)', query)]
    terms = list(dict.fromkeys(t.strip() for t in terms if t.strip(" \"'")))
    if not terms:
        raise NotesError("query is empty.")
    return terms[:12]


def find_term(text: str, term: str, loose: bool) -> int:
    """Position of a term. loose: ignore spaces, because Korean spacing differs from writer to writer."""
    pos = text.find(term)
    if pos < 0 and loose and len(term) > 1 and _HANGUL.search(term):
        m = re.search(r"\s*".join(map(re.escape, term.replace(" ", ""))), text)
        pos = m.start() if m else -1
    return pos


def snippet(text: str, term: str, radius: int = 70) -> str:
    pos = find_term(text.casefold(), term, True)
    if pos < 0:
        text = fold(text)
        pos = max(0, find_term(text, term, True))
    start, end = max(0, pos - radius), min(len(text), pos + len(term) + radius)
    body = re.sub(r"\s+", " ", text[start:end]).strip()
    return ("…" if start else "") + body + ("…" if end < len(text) else "")


def _day(value: str, name: str, end: bool = False) -> int:
    try:
        moment = datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError:
        raise NotesError(f"{name} must look like 2026-11-30.") from None
    return int(moment.timestamp() * 1000) + (86_400_000 if end else 0)


# ── Text of exported .sdocx notes (the Windows database already has its own) ──

def _folder_index() -> sqlite3.Connection:
    con = sqlite3.connect(config.data_dir() / "folder-index.sqlite", timeout=15)
    con.execute("create table if not exists note_text (note_id text primary key, stamp text, fields text)")
    return con


def folder_text(note: Note) -> dict[str, str]:
    """Typed and PDF text of an exported note, read from the file itself."""
    opened = render.open_note(note)
    typed, pdf = [opened.meta.get("text", "").strip()], []
    for i, page in enumerate(opened.pages):
        if page["objects"] > page["pen_strokes"] + page["highlighter_strokes"]:  # text boxes, shapes with text
            typed.append(render.typed_text(opened, i).strip())
        if page["pdf"]:
            pdf.append(render.pdf_text(opened, i))
    return {k: v for k, v in (("typed_text", "\n".join(filter(None, typed))), ("pdf_text", "\n".join(pdf))) if v.strip()}


def index_folder_notes(notes: list[Note], budget: float = 25) -> tuple[dict[str, dict], int, list[str]]:
    """({note id: text fields}, notes still unread, notes that can't be read)."""
    texts, todo, failed = {}, [], []
    with _index_lock:
        con = _folder_index()
        try:
            known = {r[0]: (r[1], r[2]) for r in con.execute("select * from note_text")}
            for n in notes:
                stamp = f"{render.FORMAT}-{n.path}-{n.modified_ms}"
                if known.get(n.id, ("",))[0] == stamp:
                    texts[n.id] = json.loads(known[n.id][1])
                else:
                    todo.append((n, stamp))
            stop = time.monotonic() + budget

            def read(item):
                if time.monotonic() > stop:
                    return item, None, False
                try:
                    return item, folder_text(item[0]), False
                except render.RendererMissing:
                    raise
                except Exception:
                    return item, None, True

            left = 0
            with ThreadPoolExecutor(2) as pool:
                for (n, stamp), fields, bad in pool.map(read, todo):
                    if fields is None:
                        failed.append(n.title) if bad else None
                        left += not bad
                        continue
                    texts[n.id] = fields
                    with con:
                        con.execute("insert or replace into note_text values (?,?,?)",
                                    (n.id, stamp, json.dumps(fields, ensure_ascii=False)))
        finally:
            con.close()
    return texts, left, failed


# ── Search ──────────────────────────────────────────────────────

def _pdf_pages(note: Note, terms: list[str], limit: int = 3) -> list[dict]:
    """Which pages of the note show the terms in their printed PDF text."""
    opened = render.open_note(note)
    hits = []
    stop = time.monotonic() + 4
    for i, page in enumerate(opened.pages):
        if not page["pdf"]:
            continue
        text = render.pdf_text(opened, i)
        folded = fold(text)
        found = [t for t in terms if find_term(folded, t, True) >= 0]
        if found:
            hits.append({"page": i, "where": "pdf", "text": snippet(text, found[0]), "_n": len(found)})
        if time.monotonic() > stop or len([h for h in hits if h["_n"] == len(terms)]) >= limit:
            break
    hits.sort(key=lambda h: (-h["_n"], h["page"]))
    return [{k: v for k, v in h.items() if k != "_n"} for h in hits[:limit]]


def search(library: Library, query: str, top: int = 20, folder: str = "", modified_after: str = "",
           modified_before: str = "", where: str = "all") -> dict:
    terms = parse_query(query)
    kinds = {"all": set(WEIGHTS), "title": {"title"}, "handwriting": {"handwriting"}, "typed": {"typed"}, "pdf": {"pdf"}}
    if where not in kinds:
        raise NotesError(f"where must be one of {', '.join(kinds)}.")
    textstore.sync_imports()
    notes = library.in_folder(library.notes(), folder)
    if modified_after:
        since = _day(modified_after, "modified_after")
        notes = [n for n in notes if n.modified_ms >= since]
    if modified_before:
        until = _day(modified_before, "modified_before", end=True)
        notes = [n for n in notes if n.modified_ms < until]
    by_id = {n.id: n for n in notes}
    found: dict[str, dict] = {n.id: {"terms": set(), "score": 0.0, "kinds": {}} for n in notes}
    wanted = kinds[where]

    plain = all(t == t.upper() for t in terms)  # Hangul and digits have no upper/lower case

    def add(note_id: str, kind: str, text: str) -> set[str]:
        # Normalising Unicode is slow on a library's worth of PDF text, and rarely matters there.
        folded = fold(text) if len(text) < 20_000 else text if plain else text.casefold()
        hit = {t for t in terms if find_term(folded, t, True) >= 0}
        if hit:
            entry = found[note_id]
            entry["terms"] |= hit
            count = sum(min(folded.count(t), 20) for t in hit)
            entry["score"] += WEIGHTS[kind] * (len(hit) + min(count, 20) / 20)
            if kind == "title" and folded.strip() == " ".join(terms):
                entry["score"] += 20
            entry["kinds"].setdefault(kind, set()).update(hit)
        return hit

    handwriting: dict[str, list] = {}
    if "title" in wanted:
        for n in notes:
            add(n.id, "title", n.title)
    if "handwriting" in wanted:
        for item in textstore.everything():
            if item.note_id in by_id and not by_id[item.note_id].locked:
                hit = add(item.note_id, "handwriting", item.text)
                if hit:
                    handwriting.setdefault(item.note_id, []).append((len(hit), item, next(t for t in terms if t in hit)))

    texts: dict[str, dict] = {}
    unread, failed, problem = 0, [], "; ".join(library.problems)
    if wanted & {"typed", "pdf", "handwriting"}:
        folder_notes = [n for n in notes if n.source == "folder" and not n.locked]
        if folder_notes:
            try:
                indexed, unread, failed = index_folder_notes(folder_notes)
            except render.RendererMissing as e:
                indexed, problem = {}, f"Text inside exported .sdocx notes was not searched: {e}"
        else:
            indexed = {}
        windows = library.windows.all_texts() if any(n.source == "windows" for n in notes) else ()
        for stream in (indexed.items(), windows):
            for note_id, fields in stream:
                if note_id not in by_id:
                    continue
                keep = {}
                for kind, key in (("typed", "typed_text"), ("typed", "textbox_text"), ("pdf", "pdf_text"),
                                  ("handwriting", "handwriting_text")):  # recognised by Samsung Notes itself
                    value = fields.get(key)
                    if kind in wanted and value and add(note_id, kind, value):
                        keep[key] = value
                if keep:
                    texts[note_id] = keep

    hits = [i for i, e in found.items() if e["terms"]]
    complete = [i for i in hits if len(found[i]["terms"]) == len(terms)]
    partial = not complete and len(terms) > 1
    chosen = hits if partial else complete
    chosen.sort(key=lambda i: (-len(found[i]["terms"]), -found[i]["score"], -by_id[i].modified_ms))
    shown = chosen[:top]

    stop = time.monotonic() + 5
    results = []
    for note_id in shown:
        n, entry = by_id[note_id], found[note_id]
        matches = []
        for _, item, term in sorted(handwriting.get(note_id, []), key=lambda h: (-h[0], h[1].page))[:3]:
            matches.append({"page": item.page, "where": "handwriting", "text": snippet(item.text, term)})
        for key in ("typed_text", "textbox_text"):
            value = texts.get(note_id, {}).get(key)
            if value:
                term = next(t for t in terms if t in entry["kinds"]["typed"])
                if find_term(fold(value), term, True) >= 0:
                    matches.append({"where": "typed", "text": snippet(value, term)})
        value = texts.get(note_id, {}).get("handwriting_text")
        if value:
            term = next(t for t in terms if t in entry["kinds"]["handwriting"])
            if find_term(fold(value), term, True) >= 0:
                matches.append({"where": "handwriting", "text": snippet(value, term)})
        value = texts.get(note_id, {}).get("pdf_text")
        if value:
            pages = []
            if len(results) < 5 and time.monotonic() < stop:
                try:
                    pages = _pdf_pages(n, [t for t in terms if t in entry["kinds"]["pdf"]])
                except Exception:
                    pages = []  # no renderer, or a note it can't read: still a valid hit
            term = next(t for t in terms if t in entry["kinds"]["pdf"])
            matches += pages or [{"where": "pdf", "text": snippet(value, term)}]
        results.append({
            "id": n.id, "title": n.title, "folder": n.folder, "modified": date(n.modified_ms),
            **({"missing_words": [t for t in terms if t not in entry["terms"]]} if partial else {}),
            "matches": matches[:6],
        })
    out = {"query": query, "result_count": len(chosen), "results": results}
    if len(chosen) > len(shown):
        out["note"] = f"Showing the best {len(shown)} of {len(chosen)}. Add words, folder or dates to narrow it."
    if partial and chosen:
        out["note"] = "No note has all the words; these have some of them."
    if unread:
        out["not_searched_yet"] = f"{unread} exported notes are still being read. Call again to include them."
    if problem:
        out["problem"] = problem
    if failed:
        out["unreadable"] = failed[:10]
    return out
