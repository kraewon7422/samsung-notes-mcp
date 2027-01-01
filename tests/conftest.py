"""A made-up library: public sample notes placed in a fake Samsung Notes for Windows folder."""

import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

DATA = Path(__file__).parent / "data"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Kept between runs so that the renderer is downloaded once.
SHARED = Path(tempfile.gettempdir()) / "samsung-notes-mcp-tests"

MATH, LOCKED, KOREAN, DELETED = (f"00000000-0000-0000-0000-00000000000{i}" for i in range(1, 5))


@pytest.fixture(scope="session")
def home():
    SHARED.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="run-", dir=SHARED))  # own folder, so test runs can overlap
    state = root / "local" / "Packages" / "SAMSUNGELECTRONICSCoLtd.SamsungNotes_test" / "LocalState"
    state.mkdir(parents=True)
    con = sqlite3.connect(state / "Storage.sqlite")
    con.execute("create table CategoryTreeDB (UUID, ParentUUID, DisplayName, IsDeleted int)")
    con.executemany("insert into CategoryTreeDB values (?,?,?,0)",
                    [("f1", "", "School"), ("f2", "f1", "Math"), ("f3", "f1", "Math\u200b2"), ("loop", "loop", "Loop")])
    con.execute(
        "create table NoteDB (UUID, Title, CategoryUUID, CreatedAt int, LastModifiedAt int, IsFavorite int, IsLocked int, "
        "FilePath, ThumbnailPath, DeletedStatus int, StrippedContent, PDFTextContents, InsertedTextboxContents, "
        "StrokeTextContents)"
    )
    rows = [
        (MATH, "Worksheet", "f2", "handwriting.sdocx", 0, 0, "", "Writing tools Highlighter menu", 1_790_000_000_000),
        (LOCKED, "Diary", "f1", None, 1, 0, "secret words", "", 1_780_000_000_000),
        (KOREAN, "\u202eCalibration/PDF: <1>", "f3", "page-list.sdocx", 0, 0, "비교 우위와 기회비용 정리 100%", "", 1_795_000_000_000),
        (DELETED, "Old", "f1", None, 0, 2, "deleted words", "", 1_770_000_000_000),
    ]
    for uuid, title, folder, file, locked, deleted, typed, pdf, modified in rows:
        path = state / "wdoc" / uuid
        path.mkdir(parents=True)
        if file:
            with zipfile.ZipFile(DATA / file) as z:
                z.extractall(path)
        con.execute("insert into NoteDB values (?,?,?,?,?,0,?,?,'',?,?,?,'','')",
                    (uuid, title, folder, modified, modified, locked, str(path), deleted, typed, pdf))
    con.commit()
    con.close()
    exported = root / "exported" / "Trip"
    exported.mkdir(parents=True)
    shutil.copy(DATA / "basic-formatting.sdocx", exported / "Basic test.sdocx")
    (exported / "Locked one.sdocx").write_bytes(b"encrypted, not a zip" * 50)
    os.environ.update(
        LOCALAPPDATA=str(root / "local"), SAMSUNG_NOTES_FOLDER=str(root / "exported"),
        SAMSUNG_NOTES_DATA_DIR=str(root / "data"), SAMSUNG_NOTES_EXPORT_DIR=str(root / "export"),
    )
    (root / "data").mkdir()
    (SHARED / "renderer").mkdir(exist_ok=True)
    shutil.copytree(SHARED / "renderer", root / "data" / "renderer")
    yield root
    shutil.copytree(root / "data" / "renderer", SHARED / "renderer", dirs_exist_ok=True)
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def server(home):
    from samsung_notes_mcp import server

    return server
