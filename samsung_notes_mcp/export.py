"""Copies of notes on disk: searchable PDF, Markdown, original .sdocx and attachments.

Everything goes into one folder (config.export_dir()). Nothing there is ever
overwritten or deleted: a note that changed gets a new file next to the old one.
"""

import hashlib
import json
import os
import re
import shutil
import threading
import time
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path

from . import config, render, sources, textstore
from .sources import Note, NotesError, date

FORMATS = ("pdf", "markdown", "sdocx", "attachments")
_lock = threading.Lock()


def safe_name(name: str, fallback: str = "untitled") -> str:
    """A file name that is valid on Windows, macOS and Linux."""
    name = unicodedata.normalize("NFC", sources.clean(name))
    name = re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")[:80]
    name = name.encode("utf-8", "ignore")[:180].decode("utf-8", "ignore").strip(" .")  # Linux allows 255 bytes in all
    if not name or sources._DEVICE.match(name):
        name = f"_{name or fallback}"
    return name


def _folder_for(note: Note, root: Path) -> Path:
    parts = [safe_name(p) for p in note.folder.split("/") if p][:16]
    return root.joinpath(*parts)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _place(temp: Path, folder: Path, stem: str, suffix: str) -> Path:
    """Move a finished file to its name without ever replacing one that is there."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime(" (%Y-%m-%d %H%M)")
    for extra in ("", stamp, *(f"{stamp} {i}" for i in range(2, 1000))):
        target = folder / f"{stem}{extra}{suffix}"
        try:
            with target.open("xb"):  # claims the name, fails if it exists
                pass
        except FileExistsError:
            continue
        os.replace(temp, target)
        return target
    raise NotesError(f"Too many copies of {stem}{suffix} in {folder}.")


# ── The formats ─────────────────────────────────────────────────

def write_sdocx(note: Note, temp: Path) -> None:
    """The note in Samsung's own format (can be imported again), checked file by file."""
    if note.source == "folder":
        shutil.copyfile(note.path, temp)
        return
    folder = note.folder_on_disk()
    sums = {}
    with zipfile.ZipFile(temp, "w", zipfile.ZIP_STORED) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                name = p.relative_to(folder).as_posix()
                h = hashlib.sha256()
                with p.open("rb") as src, z.open(zipfile.ZipInfo(name), "w", force_zip64=p.stat().st_size > 2**31) as dst:
                    while chunk := src.read(1 << 20):
                        h.update(chunk)
                        dst.write(chunk)
                sums[name] = h.hexdigest()
    with zipfile.ZipFile(temp) as z:
        for name, expected in sums.items():
            with z.open(name) as f:
                h = hashlib.sha256()
                while chunk := f.read(1 << 20):
                    h.update(chunk)
            if h.hexdigest() != expected:
                raise NotesError(f"The copy of {note.title!r} did not verify. Try again.")
    if "note.note" not in sums:
        raise NotesError(f"Note {note.title!r} is not fully downloaded on this computer.")


def _blend_groups(ink: str) -> tuple[str, str]:
    """(ordinary ink, highlighter). Groups are cut out with their nested groups intact."""
    plain, marks, pos = [], [], 0
    for start in re.finditer(r'<g style="mix-blend-mode:\w+">', ink):
        if start.start() < pos:
            continue
        depth, end = 0, None
        for tag in re.compile(r"<g\b[^>]*?(/?)>|</g>").finditer(ink, start.start()):
            if tag[0] == "</g>":
                depth -= 1
            elif not tag[1]:
                depth += 1
            if depth == 0:
                end = tag.end()
                break
        if end is None:
            break
        plain.append(ink[pos:start.start()])
        marks.append(ink[start.end():end - 4])
        pos = end
    plain.append(ink[pos:])
    return "".join(plain), "".join(marks)


def _has_drawing(svg: str) -> bool:
    return bool(re.search(r"<(path|line|polyline|polygon|circle|ellipse|image|text|rect)\b", re.sub(r"<defs>.*?</defs>", "", svg, flags=re.S)))


def write_pdf(note: Note, temp: Path) -> None:
    """One PDF: original PDF pages stay vector and selectable, ink on top, and the
    saved handwriting text as an invisible layer, so the file can be searched."""
    import pymupdf

    opened = render.open_note(note)
    if not opened.pages:
        raise NotesError(f"Note {note.title!r} is empty.")
    saved = textstore.for_note(note.id)
    with render._pdf_lock:
        out = pymupdf.open()
        originals: dict[Path, pymupdf.Document] = {}
        try:
            for i, info in enumerate(opened.pages):
                w, h = render.page_size(info)
                k = 595.0 / w  # A4 width
                page = out.new_page(width=595.0, height=h * k)
                paper, ink = render.split_svg(render.page_svg(opened, i))
                page.draw_rect(page.rect, color=None, fill=tuple(int(paper[j:j + 2], 16) / 255 for j in (1, 3, 5)))
                for sheet in render.pdf_papers(opened, i):
                    if not sheet["file"]:
                        continue
                    try:
                        if sheet["file"] not in originals:
                            originals[sheet["file"]] = pymupdf.open(sheet["file"])
                        place = pymupdf.Rect(*(v * k for v in sheet["rect"]))
                        page.draw_rect(place, color=None, fill=(1, 1, 1))  # PDF pages are see-through
                        page.show_pdf_page(place, originals[sheet["file"]],
                                           sheet["page"], keep_proportion=False)
                    except Exception:
                        continue  # damaged original: the ink is still exported
                plain, marks = _blend_groups(ink)
                for layer, multiply in ((marks, True), (plain, False)):
                    if not _has_drawing(layer):
                        continue
                    png = render.rasterize(layer, (0, 0, w, h), int(min(1800, 1800 * 4096 / max(4096, 1800 * h / w))))
                    _insert_image(out, page, png, multiply)
                hidden = []
                item = textstore.lookup(saved, info["uuid"], i)
                if item:
                    hidden.append(item.text)
                typed = render.typed_text(opened, i)
                if typed:
                    hidden.append(typed)
                if hidden:
                    _hide_text(page, "\n".join(hidden))
            out.set_metadata({"title": note.title, "creator": "samsung-notes-mcp"})
            out.save(temp, garbage=3, deflate=True)
        finally:
            out.close()
            for doc in originals.values():
                doc.close()


def _insert_image(out, page, png: bytes, multiply: bool) -> None:
    xref = page.insert_image(page.rect, stream=png)
    if not multiply:
        return
    # Blend the highlighter with the page below it, like ink on paper.
    name = next(i[7] for i in page.get_images() if i[0] == xref)
    state = out.get_new_xref()
    out.update_object(state, "<</Type/ExtGState/BM/Multiply>>")
    page.clean_contents()
    resources = out.xref_get_key(page.xref, "Resources")
    owner, prefix = (int(resources[1].split()[0]), "") if resources[0] == "xref" else (page.xref, "Resources/")
    out.xref_set_key(owner, f"{prefix}ExtGState/SNMul", f"{state} 0 R")
    contents = page.get_contents()[0]
    stream = out.xref_stream(contents)
    target = f"/{name} Do".encode()
    out.update_stream(contents, stream.replace(target, b"/SNMul gs " + target))


def _hide_text(page, text: str) -> None:
    import pymupdf

    box = pymupdf.Rect(20, 20, page.rect.width - 20, page.rect.height - 20)
    text = text.replace("\t", "    ")
    for size in (8, 5, 3, 1.5):
        if page.insert_textbox(box, text, fontsize=size, fontname="korea", render_mode=3) >= 0:
            return
    page.insert_text((20, 20), text.replace("\n", " ")[:20_000], fontsize=1, fontname="korea", render_mode=3)


def write_markdown(note: Note, temp: Path) -> None:
    opened = render.open_note(note)
    saved = textstore.for_note(note.id)
    parts = [f"---\nid: {note.id}\ntitle: {json.dumps(note.title, ensure_ascii=False)}\n"
             f"folder: {json.dumps(note.folder, ensure_ascii=False)}\nmodified: {note.modified_ms}\n"
             f"exported_by: samsung-notes-mcp\n---\n\n# {note.title}\n"]
    for i, info in enumerate(opened.pages):
        parts.append(f"\n## Page {i + 1}\n")
        item = textstore.lookup(saved, info["uuid"], i)
        typed, printed = render.typed_text(opened, i), render.pdf_text(opened, i)
        if item:
            parts.append(f"\n<!-- handwriting -->\n{item.text}\n<!-- /handwriting -->\n")
        elif info["pen_strokes"]:
            parts.append("\n*(handwriting, not transcribed yet)*\n")
        if typed:
            parts.append(f"\n{typed}\n")
        if printed:
            parts.append("\n" + "\n".join(f"> {line}" for line in printed.splitlines()) + "\n")
    temp.write_text("".join(parts), encoding="utf-8", newline="\n")


# ── Running an export ───────────────────────────────────────────

def _manifest_path(root: Path) -> Path:
    return root / "samsung-notes-manifest.json"


def load_manifest(root: Path) -> dict:
    path = _manifest_path(root)
    try:
        data = json.loads(path.read_text("utf-8"))
        if isinstance(data.get("notes"), dict):
            return data
    except FileNotFoundError:
        return {"version": 1, "notes": {}}
    except (ValueError, AttributeError):
        pass
    raise NotesError(f"{path} is damaged. Rename it to start a new list; the exported files themselves are not affected.")


def _save_manifest(root: Path, manifest: dict) -> None:
    temp = root / f".manifest.{os.getpid()}.tmp"
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(temp, _manifest_path(root))
            return
        except PermissionError:  # Windows: someone is reading it right now
            if attempt == 19:
                raise
            time.sleep(.1)


def _absent(note: Note) -> list[str]:
    """Files of the note that Samsung Notes has not downloaded to this computer."""
    return sources.missing_files(note.path) if note.source == "windows" and note.path and note.path.is_dir() else []


def _state_of(note: Note, kind: str) -> str:
    """What the exported file depends on; equal state means the existing export is current."""
    if kind in ("sdocx", "attachments"):
        absent = _absent(note)
        return f"{note.modified_ms}-{len(absent)} files missing" if absent else str(note.modified_ms)
    texts = sorted((t.page_uuid, t.saved_ms) for t in textstore.for_note(note.id).values())
    return f"{note.modified_ms}-{hashlib.sha1(repr(texts).encode()).hexdigest()[:10]}"


def _inside(root: Path, relative: str) -> Path | None:
    path = (root / relative).resolve()
    return path if path.is_relative_to(root.resolve()) else None


def _current(root: Path, entry: dict | None, state: str) -> bool:
    if not entry or entry.get("state") != state:
        return False
    for f in entry["files"]:
        path = _inside(root, f["path"])
        if not path or not path.is_file() or path.stat().st_size != f["bytes"]:
            return False
    return True


def export(notes: list[Note], formats: list[str], budget: float | None = 40) -> dict:
    """Export notes; stops after `budget` seconds and says how many are left. Running it again continues."""
    unknown = [f for f in formats if f not in FORMATS]
    if unknown or not formats:
        raise NotesError(f"format must be one or more of: {', '.join(FORMATS)} (comma-separated).")
    root = config.export_dir()
    root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    written, current, failed, left, incomplete = [], 0, [], 0, []
    with _lock, config.process_lock("export", 10 if budget else 3600) as alone:
        if not alone:
            raise NotesError("Another export is running on this computer. Try again when it has finished.")
        manifest = load_manifest(root)
        for note in notes:
            if note.locked:
                failed.append({"title": note.title, "reason": note.why_locked()[:200]})
                continue
            record = manifest["notes"].setdefault(note.id, {"exports": {}})
            record.update(title=note.title, folder=note.folder, modified=date(note.modified_ms))
            for kind in formats:
                state = _state_of(note, kind)
                if "missing" in state and note.title not in incomplete:
                    incomplete.append(note.title)
                if _current(root, record["exports"].get(kind), state):
                    current += 1
                    continue
                if budget is not None and written and time.monotonic() - started > budget:
                    left += 1
                    continue
                try:
                    files = _export_one(note, kind, root)
                except Exception as e:
                    reason = str(e) if isinstance(e, NotesError) else f"{type(e).__name__}: {e}"
                    failed.append({"title": note.title, "format": kind, "reason": reason[:200]})
                    continue
                record["exports"][kind] = {"state": state, "files": files}
                written += [f["path"] for f in files]
                _save_manifest(root, manifest)
        _save_manifest(root, manifest)
    result = {"export_folder": str(root), "files_written": len(written), "already_up_to_date": current}
    if written:
        result["files"] = written[:50]
    if left:
        result["not_finished"] = f"{left} exports left. Call again with the same arguments to continue."
    if incomplete:
        result["incomplete"] = incomplete[:20]
        result["incomplete_note"] = ("Samsung Notes has not downloaded every file of these notes. Open them in the app, "
                                     "then export again. Until then they do not count as backed up.")
    if failed:
        result["failed_count"], result["failed"] = len(failed), failed[:20]
    return result


def _export_one(note: Note, kind: str, root: Path) -> list[dict]:
    folder, stem = _folder_for(note, root), safe_name(note.title)
    work = root / f".working-{os.getpid()}-{threading.get_ident()}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        made: list[Path] = []
        if kind == "attachments":
            for p in sources.media(note.folder_on_disk(), sources.IMAGE_EXTS | sources.AUDIO_EXTS | {".pdf"}):
                shutil.copyfile(p, work / "file")
                name = safe_name(re.sub(r"^\d+@", "", p.name))
                made.append(_place(work / "file", folder / f"{stem} files", Path(name).stem, p.suffix.lower()))
        else:
            write, suffix = {"pdf": (write_pdf, ".pdf"), "markdown": (write_markdown, ".md"),
                             "sdocx": (write_sdocx, ".sdocx")}[kind]
            write(note, work / "file")
            made.append(_place(work / "file", folder, stem, suffix))
        return [{"path": p.relative_to(root).as_posix(), "bytes": p.stat().st_size, "sha256": _sha(p)} for p in made]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def verify(library: sources.Library) -> dict:
    """Re-read every exported file and compare it with the checksum taken when it was written."""
    root = config.export_dir()
    manifest = load_manifest(root)
    good, bad = 0, []
    backed_up = set()
    for note_id, record in manifest["notes"].items():
        for kind, entry in record["exports"].items():
            fine = True
            for f in entry["files"]:
                path = _inside(root, f["path"])
                if not path or not path.is_file():
                    bad.append({"file": f["path"], "problem": "missing"})
                elif _sha(path) != f["sha256"]:
                    bad.append({"file": f["path"], "problem": "changed since the export"})
                else:
                    good += 1
                    continue
                fine = False
            if fine and kind == "sdocx":
                backed_up.add((note_id, entry["state"]))
    notes = library.notes()
    missing = [n for n in notes if (n.id, str(n.modified_ms)) not in backed_up]
    return {
        "export_folder": str(root), "files_checked_ok": good, "problems": bad[:50], "problem_count": len(bad),
        "notes_total": len(notes), "notes_with_current_sdocx_backup": len(notes) - len(missing),
        "notes_without_current_backup": [n.title + (" (locked)" if n.locked else "") for n in missing[:30]],
    }
