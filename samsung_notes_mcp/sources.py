"""Where notes come from. Strictly read-only.

WindowsSource  the Samsung Notes for Windows database and note folders
FolderSource   a folder of .sdocx files exported from Samsung Notes (any OS)
"""

import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import config

APP_PACKAGE_GLOB = "SAMSUNGELECTRONICSCoLtd.SamsungNotes_*"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic", ".heif"}
AUDIO_EXTS = {".m4a", ".3ga", ".amr", ".aac", ".mp3", ".wav", ".ogg"}
MAX_UNPACKED_BYTES = 2 * 1024**3
MAX_ENTRIES = 50_000

# Zero-width characters Samsung Notes embeds in names, plus the bidi controls
# that can make a name read backwards, plus control characters.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\x00-\x1f\x7f]")
_MEDIA_INDEX = re.compile(r"^(\d+)@")


class NotesError(ValueError):
    """A problem the calling agent can act on; the message says how."""


@dataclass
class Note:
    id: str
    title: str
    folder: str
    created_ms: int
    modified_ms: int
    locked: bool = False
    favorite: bool = False
    path: Path | None = None        # note folder, or the .sdocx file for FolderSource
    thumbnail: Path | None = None
    source: str = "windows"

    def why_locked(self) -> str:
        if self.source == "folder":
            return (f"Note {self.title!r} can't be read: the file is either locked (locked notes are exported encrypted) "
                    "or incomplete. Unlock the note in Samsung Notes if it is locked, then export it again.")
        return f"Note {self.title!r} is locked. Unlock it in Samsung Notes first."

    def folder_on_disk(self) -> Path:
        """Folder holding the note's .page files and media."""
        if self.locked:
            raise NotesError(self.why_locked())
        if self.source == "folder":
            return unpack(self)
        if not self.path or not self.path.is_dir():
            raise NotesError(
                f"Note {self.title!r} is not downloaded on this PC yet. Open it once in Samsung Notes for Windows."
            )
        return self.path


def clean(text: str | None) -> str:
    return _INVISIBLE.sub("", text or "").strip()


def date(ms: int | None) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


# ── Samsung Notes for Windows ───────────────────────────────────

class WindowsSource:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stamp: tuple = ()
        # One snapshot per process: Claude Desktop, Claude Code and the HTTP
        # server can all run at once and must not overwrite each other's copy.
        self._snapshot = Path(tempfile.gettempdir()) / f"samsung_notes_mcp_snapshot_{os.getpid()}_0.sqlite"
        self._count = 0
        for old in Path(tempfile.gettempdir()).glob("samsung_notes_mcp_snapshot_*.sqlite*"):
            try:
                if time.time() - old.stat().st_mtime > 2 * 86_400:  # a running server touches its own
                    old.unlink()
            except OSError:
                pass

    @staticmethod
    def local_state() -> Path | None:
        base = os.environ.get("LOCALAPPDATA")  # only set on Windows
        packages = Path(base or "-") / "Packages"
        if not base or not packages.is_dir():
            return None
        for match in sorted(packages.glob(APP_PACKAGE_GLOB)):
            if (match / "LocalState" / "Storage.sqlite").is_file():
                return match / "LocalState"
        return None

    def connect(self) -> sqlite3.Connection:
        """Connection to a temp copy of Storage.sqlite; the live file is never opened by SQLite."""
        state = self.local_state()
        if state is None:
            raise NotesError("Samsung Notes for Windows has no data on this PC. Install it, sign in and let it sync.")
        src = state / "Storage.sqlite"
        with self._lock:
            files = [Path(str(src) + s) for s in ("", "-wal", "-shm")]
            stamp = tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in files)
            if stamp != self._stamp or not self._snapshot.exists():
                # Always a new file: another thread may still be reading the previous one.
                self._count += 1
                mine = f"samsung_notes_mcp_snapshot_{os.getpid()}_"
                fresh = Path(tempfile.gettempdir()) / f"{mine}{self._count}.sqlite"
                for p, suffix in zip(files, ("", "-wal", "-shm")):
                    copy = Path(str(fresh) + suffix)
                    copy.unlink(missing_ok=True)
                    if p.exists():
                        shutil.copyfile(p, copy)
                self._snapshot, self._stamp = fresh, stamp
                for old in fresh.parent.glob(f"{mine}*.sqlite*"):
                    if not old.name.startswith(fresh.name):
                        try:
                            old.unlink()
                        except OSError:
                            pass  # still being read; removed next time
            os.utime(self._snapshot)
            con = sqlite3.connect(self._snapshot)
            con.execute("select count(*) from sqlite_master").fetchone()  # opens the files while they are sure to exist
        con.row_factory = sqlite3.Row
        return con

    def folders(self) -> dict[str, str]:
        """Folder UUID -> 'Parent/Child'."""
        con = self.connect()
        try:
            rows = con.execute("select UUID, ParentUUID, DisplayName from CategoryTreeDB where IsDeleted=0").fetchall()
        finally:
            con.close()
        nodes = {r["UUID"]: (r["ParentUUID"], clean(r["DisplayName"]) or "(unnamed)") for r in rows}

        def path(uuid: str, depth: int = 0) -> str:
            parent, name = nodes[uuid]
            above = path(parent, depth + 1) if parent in nodes and parent != uuid and depth < 16 else ""
            return f"{above}/{name}" if above else name

        return {uuid: path(uuid) for uuid in nodes}

    def notes(self) -> list[Note]:
        names = self.folders()
        con = self.connect()
        try:
            rows = con.execute(
                "select UUID, Title, CategoryUUID, CreatedAt, LastModifiedAt, IsFavorite, IsLocked, FilePath, "
                "ThumbnailPath from NoteDB where DeletedStatus=0 order by LastModifiedAt desc"
            ).fetchall()
        finally:
            con.close()
        return [
            Note(
                id=r["UUID"], title=clean(r["Title"]) or "(untitled)", folder=names.get(r["CategoryUUID"], ""),
                created_ms=r["CreatedAt"] or 0, modified_ms=r["LastModifiedAt"] or 0,
                locked=bool(r["IsLocked"]), favorite=bool(r["IsFavorite"]),
                path=Path(r["FilePath"]) if r["FilePath"] else None,
                thumbnail=Path(r["ThumbnailPath"]) if r["ThumbnailPath"] else None,
            )
            for r in rows
        ]

    def texts(self, note: Note) -> dict[str, str]:
        con = self.connect()
        try:
            row = con.execute(
                "select StrippedContent, PDFTextContents, InsertedTextboxContents, StrokeTextContents "
                "from NoteDB where UUID=? and IsLocked=0", (note.id,)
            ).fetchone()
        finally:
            con.close()
        return _text_fields(row) if row else {}

    def all_texts(self):
        """Yield (note id, text fields) for every unlocked note, one row at a time."""
        con = self.connect()
        try:
            for row in con.execute(
                "select UUID, StrippedContent, PDFTextContents, InsertedTextboxContents, StrokeTextContents "
                "from NoteDB where DeletedStatus=0 and IsLocked=0"
            ):
                yield row["UUID"], _text_fields(row)
        finally:
            con.close()

    def cached_page_image(self, note: Note, page: int) -> Path | None:
        """The app's own small render of a page (used only when the renderer is missing)."""
        state = self.local_state()
        order = page_order(note.path) if note.path else []
        if state and page < len(order):
            base = state / "Thumbnail" / note.id
            hits = [p for p in (*base.glob(f"*/{order[page]}.jpeg"), *base.glob(f"{order[page]}.jpeg"))]
            if hits:
                return max(hits, key=lambda p: p.stat().st_size)
        if page == 0 and note.thumbnail and note.thumbnail.exists():
            return note.thumbnail
        return None


def _text_fields(row: sqlite3.Row) -> dict[str, str]:
    out = {}
    for key, column in (("typed_text", "StrippedContent"), ("pdf_text", "PDFTextContents"),
                        ("textbox_text", "InsertedTextboxContents"), ("handwriting_text", "StrokeTextContents")):
        value = (row[column] or "").strip()
        if value.strip("/ \n\r\t"):
            out[key] = value
    return out


def page_order(note_dir: Path) -> list[str]:
    """Page UUIDs in order, from pageIdInfo.dat ('$' + UTF-16LE UUID)."""
    try:
        raw = (note_dir / "pageIdInfo.dat").read_bytes()
    except OSError:
        return []
    return [m.decode("utf-16-le") for m in re.findall(rb"\$\x00((?:[0-9a-f-]\x00){36})", raw)]


def missing_files(note_dir: Path) -> list[str]:
    """Files the note lists but that are not on this computer (not fully synced)."""
    missing = [f"{u}.page" for u in page_order(note_dir) if not (note_dir / f"{u}.page").is_file()]
    try:
        raw = (note_dir / "media" / "mediaInfo.dat").read_bytes()
    except OSError:
        return missing
    names = set()
    for data in (raw, raw[1:]):  # UTF-16 names can start at an odd position
        for m in re.finditer(rb"(?:[0-9]\x00){1,5}@\x00(?:[^\x00-\x1f]\x00|[\x00-\xff][\x01-\xff])+?\.\x00(?:[a-z0-9]\x00){2,4}", data):
            names.add(m[0].decode("utf-16-le", "replace"))
    present = {p.name for p in (note_dir / "media").iterdir()}
    return missing + sorted(names - present)


# ── A folder of exported .sdocx files ───────────────────────────

class FolderSource:
    def __init__(self, root: Path) -> None:
        self.root = root

    def notes(self) -> list[Note]:
        if not self.root.is_dir():
            raise NotesError(f"Notes folder not found: {self.root}. Create it and put exported .sdocx files in it.")
        notes = []
        for path in sorted(self.root.rglob("*")):
            if path.suffix.lower() != ".sdocx" or path.name.startswith("."):
                continue
            try:
                stat = path.stat()
                rel = path.relative_to(self.root).as_posix()
                readable = zipfile.is_zipfile(path)
            except OSError:
                continue  # removed or still being written
            modified = int(stat.st_mtime * 1000)
            notes.append(Note(
                id="sdocx-" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16],
                title=clean(path.stem) or "(untitled)",
                folder=clean("/".join(rel.split("/")[:-1])),
                created_ms=modified, modified_ms=modified,
                locked=not readable,  # encrypted (locked note) or incomplete: either way nothing can be read
                path=path, source="folder",
            ))
        return sorted(notes, key=lambda n: -n.modified_ms)


_unpack_lock = threading.Lock()
_DEVICE = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$) *(\..*)?$", re.I)
IN_USE_SECONDS = 900  # cached folders used more recently than this are never deleted


def _touch(folder: Path) -> None:
    try:
        os.utime(folder)
    except OSError:
        pass


def trim_cache() -> None:
    """Delete the least recently used notes from the cache while it is over its limit."""
    cache = config.data_dir() / "cache"
    entries, total = [], 0
    for folder in (*cache.glob("pages/*/*"), *cache.glob("unpacked/*")):
        try:
            size = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
            entries.append((folder.stat().st_mtime, size, folder))
            total += size
        except OSError:
            continue
    limit = config.cache_limit_bytes()
    for used, size, folder in sorted(entries, key=lambda e: e[0]):
        if total <= limit or time.time() - used < IN_USE_SECONDS:
            break
        shutil.rmtree(folder, ignore_errors=True)
        total -= size


def retire(folders, keep: Path) -> None:
    """Delete cached older states of a note, unless another process may still be using them."""
    for old in folders:
        try:
            if old != keep and time.time() - old.stat().st_mtime > IN_USE_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass


def unpack(note: Note) -> Path:
    """Extract an exported note into the cache (kept until the file changes)."""
    stat = note.path.stat()
    base = config.data_dir() / "cache" / "unpacked"
    target = base / f"{note.id}-{stat.st_size:x}-{stat.st_mtime_ns:x}"
    with _unpack_lock:
        if (target / ".complete").exists():
            _touch(target)
            return target
        base.mkdir(parents=True, exist_ok=True)
        retire(base.glob(f"{note.id}-*"), target)
        trim_cache()
        # Filled under a private name and then renamed, so no other process sees a half-filled folder.
        work = Path(tempfile.mkdtemp(prefix="new-", dir=base))
        try:
            with zipfile.ZipFile(note.path) as archive:
                entries = [e for e in archive.infolist() if not e.is_dir()]
                if len(entries) > MAX_ENTRIES or sum(e.file_size for e in entries) > MAX_UNPACKED_BYTES:
                    raise NotesError(f"Note {note.title!r} is too large to open.")
                for entry in entries:
                    parts = PurePosixPath(entry.filename.replace("\\", "/")).parts
                    if not parts or any(p in ("..", "/") or ":" in p or p != clean(p) or _DEVICE.match(p) for p in parts):
                        continue  # never write outside the cache folder
                    out = work.joinpath(*parts)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as src, open(out, "wb") as dst:
                        remaining = entry.file_size
                        while chunk := src.read(min(1 << 20, remaining + 1)):
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise NotesError(f"Note {note.title!r} is damaged (wrong sizes inside the file).")
                            dst.write(chunk)
            (work / ".complete").touch()
            try:
                work.rename(target)
            except OSError:
                if not (target / ".complete").exists():  # else another process was faster
                    raise
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as e:
            raise NotesError(f"Note {note.title!r} can't be opened ({e}). Export it from Samsung Notes again.") from e
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return target


# ── Files inside a note ─────────────────────────────────────────

def media(note_dir: Path, exts: set[str]) -> list[Path]:
    """Media files of a note in Samsung's order ('<index>@name'); older notes keep them at the top level."""
    found = []
    for folder in (note_dir, note_dir / "media"):
        if folder.is_dir():
            found += [p for p in folder.iterdir() if p.suffix.lower() in exts and p.is_file()]

    def order(p: Path) -> tuple[int, str]:
        m = _MEDIA_INDEX.match(p.name)
        return (int(m.group(1)) if m else 10**9, p.name)

    return sorted(found, key=order)


def media_by_id(note_dir: Path, media_id: int, exts: set[str]) -> Path | None:
    for p in media(note_dir, exts):
        m = _MEDIA_INDEX.match(p.name)
        if m and int(m.group(1)) == media_id:
            return p
    return None


# ── Both sources together ───────────────────────────────────────

class Library:
    def __init__(self) -> None:
        self.windows = WindowsSource()
        self.problems: list[str] = []  # sources left out of the last notes()

    def _folder_source(self) -> FolderSource | None:
        root = config.notes_folder()
        return FolderSource(root) if root else None

    def sources(self) -> list:
        found: list = [self.windows] if self.windows.local_state() else []
        folder = self._folder_source()
        if folder:
            found.append(folder)
        if not found:
            raise NotesError(
                "No Samsung Notes found. On Windows: install Samsung Notes from the Microsoft Store, sign in and let "
                "it sync. On macOS or Linux (or for exported notes): in Samsung Notes on the phone or tablet select "
                "notes, Share > Samsung Notes file, put the .sdocx files in one folder and set SAMSUNG_NOTES_FOLDER "
                "to that folder."
            )
        return found

    def notes(self) -> list[Note]:
        notes, problems, found = [], [], self.sources()
        for source in found:
            try:
                notes += source.notes()
            except (NotesError, OSError) as e:  # e.g. a notes folder on an unplugged drive
                if len(found) == 1:
                    raise
                problems.append(str(e))
        self.problems = problems
        return sorted(notes, key=lambda n: -n.modified_ms)

    def find(self, key: str) -> Note:
        """By id, else by exact title, else by a unique part of the title."""
        key = (key or "").strip()
        if not key:
            raise NotesError("note_id is empty. Use samsung_notes_search or samsung_notes_list_notes to get one.")
        notes = self.notes()
        for n in notes:
            if n.id == key:
                return n
        low = key.casefold()
        hits = [n for n in notes if n.title.casefold() == low] or [n for n in notes if low in n.title.casefold()]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise NotesError(f"No note has the id or title {key!r}. Try samsung_notes_search.")
        listed = "\n".join(f"{n.title} | {n.folder} | {date(n.modified_ms)} | id={n.id}" for n in hits[:10])
        raise NotesError(f"{len(hits)} notes match {key!r}. Call again with one of these ids:\n{listed}")

    def in_folder(self, notes: list[Note], folder: str) -> list[Note]:
        """Notes in a folder given by UUID, by path or name, or by part of the path (subfolders included)."""
        if not folder:
            return notes
        want = folder.strip().strip("/").casefold()
        if self.windows.local_state():
            want = self.windows.folders().get(folder.strip(), folder).strip("/").casefold()
        exact = [n for n in notes if f"/{n.folder.casefold()}/".find(f"/{want}/") >= 0]
        hits = exact or [n for n in notes if want in n.folder.casefold()]
        if not hits:
            names = sorted({n.folder for n in notes if n.folder})
            raise NotesError(f"No notes in a folder matching {folder!r}. Folders: {', '.join(names[:80])}")
        return hits
