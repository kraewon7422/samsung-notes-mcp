import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest
from conftest import DATA, KOREAN, LOCKED, MATH
from PIL import Image

OLD_TOOLS = {"list_folders", "list_notes", "recent", "read_note", "search", "list_note_images", "get_page_image",
             "get_thumbnail", "list_pages", "get_page", "list_recordings"}
NEW_TOOLS = {"overview", "read_pages", "save_page_text", "export", "verify_export"}


def call(fn, *args, **kwargs):
    return json.loads(fn(*args, **kwargs))


def picture(result) -> Image.Image:
    return Image.open(io.BytesIO(result[0].data)).convert("RGB")


def tree_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            h.update(p.relative_to(folder).as_posix().encode() + p.read_bytes())
    return h.hexdigest()


# ── Finding notes ───────────────────────────────────────────────

def test_lists_both_sources_without_deleted_notes(server):
    out = call(server.samsung_notes_list_notes)
    assert {n["title"] for n in out["notes"]} == {"Worksheet", "Diary", "Calibration/PDF: <1>", "Basic test", "Locked one"}


def test_list_pages_through_long_lists(server):
    first = call(server.samsung_notes_list_notes, top=2)
    second = call(server.samsung_notes_list_notes, top=200, skip=2)
    assert first["next"] == "skip=2" and "next" not in second
    assert first["total"] == 5 == len(first["notes"]) + len(second["notes"])


def test_folder_names_match_whole_parts_first(server):
    assert [n["title"] for n in call(server.samsung_notes_list_notes, "math")["notes"]] == ["Worksheet"]
    assert len(call(server.samsung_notes_list_notes, "School")["notes"]) == 3
    with pytest.raises(ValueError, match="School/Math"):
        server.samsung_notes_list_notes("nope")


def test_self_parented_folder_does_not_hang(server):
    assert "Loop" in {f["folder"] for f in call(server.samsung_notes_list_folders)["folders"]}


def test_ambiguous_and_unknown_titles_say_what_to_do(server):
    with pytest.raises(ValueError, match="id="):
        server.samsung_notes_read_note("t")
    with pytest.raises(ValueError, match="samsung_notes_search"):
        server.samsung_notes_read_note("no such note")
    with pytest.raises(ValueError, match="empty"):
        server.samsung_notes_read_note(" ")


@pytest.mark.parametrize("query,title", [
    ("highlighter MENU", "Worksheet"), ('"writing tools"', "Worksheet"), ("비교우위 기회비용", "Calibration/PDF: <1>"),
    ("100%", "Calibration/PDF: <1>"), ("quick brown fox", "Basic test"), ("worksheet", "Worksheet"),
])
def test_search(server, query, title):
    assert call(server.samsung_notes_search, query)["results"][0]["title"] == title


def test_search_gives_page_numbers_for_pdf_text(server):
    match = call(server.samsung_notes_search, "highlighter menu")["results"][0]["matches"][0]
    assert match["page"] == 0 and match["where"] == "pdf"


def test_search_filters_and_partial_matches(server):
    assert call(server.samsung_notes_search, "100%", modified_before="2026-01-01")["result_count"] == 0
    partial = call(server.samsung_notes_search, "fox zebra")
    assert partial["results"][0]["missing_words"] == ["zebra"] and "No note has all" in partial["note"]
    assert call(server.samsung_notes_search, "%")["result_count"] == 2  # not a wildcard
    with pytest.raises(ValueError, match="2026-11-30"):
        server.samsung_notes_search("x", modified_after="yesterday")


# ── Locked notes ────────────────────────────────────────────────

def test_locked_notes_show_only_their_name(server):
    assert call(server.samsung_notes_search, "secret")["result_count"] == 0
    assert "secret" not in server.samsung_notes_read_note(LOCKED)
    for fn in (server.samsung_notes_get_page, server.samsung_notes_read_pages, server.samsung_notes_get_thumbnail,
               server.samsung_notes_list_note_images, server.samsung_notes_get_page_image, server.samsung_notes_list_pages,
               server.samsung_notes_list_recordings, lambda n: server.samsung_notes_save_page_text(n, 0, "x")):
        with pytest.raises(ValueError, match="locked"):
            fn(LOCKED)
    with pytest.raises(ValueError, match="locked"):
        server.samsung_notes_get_page("Locked one")


# ── Pages ───────────────────────────────────────────────────────

def test_page_shows_printed_pdf_and_ink_together(server):
    image = picture(server.samsung_notes_get_page(MATH, 0, 1000))
    dark = sum(image.convert("L").histogram()[:100]) / (image.width * image.height)
    assert image.width == 1000 and dark > 0.02, "the printed PDF is missing"


def test_region_is_drawn_sharper_not_just_cropped(server):
    full = picture(server.samsung_notes_get_page(MATH, 0, 1000))
    zoom = picture(server.samsung_notes_get_page(MATH, 0, 1000, "0,0,0.25,0.25"))
    assert zoom.width == 1000
    blown_up = full.crop((0, 0, 250, full.height // 4)).resize(zoom.size)

    def edges(im):
        row = im.convert("L").tobytes()
        return sum(abs(a - b) > 60 for a, b in zip(row, row[1:]))

    assert edges(zoom) > 1.5 * edges(blown_up)


@pytest.mark.parametrize("region", ["everywhere", "0,0,2,1", "0.5,0,0.5,1", "1,2,3", "nan,0,1,1"])
def test_bad_region_is_explained(server, region):
    with pytest.raises(ValueError, match="region"):
        server.samsung_notes_get_page(MATH, 0, 500, region)


def test_page_out_of_range(server):
    with pytest.raises(ValueError, match=r"0\.\.1"):
        server.samsung_notes_get_page(MATH, 99)


def test_images_stay_small_enough_for_clients(server):
    result = server.samsung_notes_get_page(MATH, 0, 99999)
    assert max(picture(result).size) <= 4096 and len(result[0].data) < 750_000


def test_drawing_matches_samsungs_own_export(server):
    import fidelity
    import pymupdf
    from samsung_notes_mcp import render

    for note, name, least in ((MATH, "handwriting", .90), (KOREAN, "page-list", .97)):
        opened = render.open_note(server.library.find(note))
        with pymupdf.open(DATA / f"{name}.pdf") as reference:
            for i, sheet in enumerate(reference):
                ours = picture([render.draw_page(opened, i, fidelity.WIDTH)])
                pix = sheet.get_pixmap(matrix=pymupdf.Matrix(ours.width / sheet.rect.width, ours.height / sheet.rect.height))
                theirs = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).resize(ours.size)
                assert fidelity.score(ours, theirs) > least, f"{name} page {i}"


def test_read_pages_flags_unread_handwriting(server):
    out = call(server.samsung_notes_read_pages, KOREAN, 1, 2)
    assert [p["page"] for p in out["pages"]] == [1, 2] and out["next"] == "first=3"
    assert all(p["needs_reading"] for p in out["pages"])
    typed = call(server.samsung_notes_read_pages, "Basic test", 0, 50)
    text = "\n".join(p.get("typed_text", "") for p in typed["pages"])
    assert "서울" in text and "Column A" in text and "&lt;" not in text.replace("&lt; = &gt;", "")
    assert not any(p.get("needs_reading") for p in typed["pages"])


def test_typed_text_is_scaled_without_the_page_size_field(server, home, tmp_path):
    """Older notes lack the field. Removing it from a sample must not change the drawing."""
    import re
    import struct

    from samsung_notes_mcp import render, sources

    folder = sources.unpack(server.library.find("Basic test"))
    first = (folder / f"{sources.page_order(folder)[0]}.page").read_bytes()
    body = (folder / "note.note").read_bytes()
    end, = struct.unpack_from("<I", body)
    assert struct.unpack_from("<II", body, end - 8) == (1080, 1527)
    older = struct.pack("<I", end - 8) + body[4:end - 8] + body[end:]
    assert render._add_page_size(older, first) == body
    assert render._add_page_size(body, first) == body
    assert render._add_page_size(b"short", first) == b"short"

    path = home / "exported" / "older.sdocx"
    with zipfile.ZipFile(DATA / "basic-formatting.sdocx") as src, zipfile.ZipFile(path, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, older if name == "note.note" else src.read(name))
    try:
        sizes = [re.findall(r'font-size="([\d.]+)"', render.page_svg(render.open_note(server.library.find(n)), 0))
                 for n in ("older", "Basic test")]
        assert sizes[0] == sizes[1] and sizes[0]
    finally:
        path.unlink()


def test_extra_fonts_only_when_needed(server):
    from samsung_notes_mcp import render

    def faces(title):
        opened = render.open_note(server.library.find(title))
        return {f for i in range(len(opened.pages)) for f in render._FONT.findall(render.page_svg(opened, i))}

    assert len(faces("Basic test")) > 1  # Japanese and emoji on it
    assert len(faces("Worksheet")) <= 1


def test_trouble_with_a_page_drawn_ahead(server, monkeypatch, tmp_path):
    from samsung_notes_mcp import render

    note, run = server.library.find("Worksheet"), render._run
    (tmp_path / "ahead").mkdir()
    (tmp_path / "none").mkdir()

    def crash(args, **kw):
        done = run(args, **kw)
        done.returncode = 134
        return done

    monkeypatch.setattr(render, "_run", crash)
    render._draw(note, note.folder_on_disk(), tmp_path / "ahead", [0, 1], "light", 0)
    with pytest.raises(render.NotesError, match="can't be drawn"):
        render._draw(note, note.folder_on_disk(), tmp_path / "none", [], "light", 0)


# ── Saved handwriting text ──────────────────────────────────────

def test_saved_text_is_searchable_and_notices_changes(server, home):
    from samsung_notes_mcp import render, textstore

    saved = call(server.samsung_notes_save_page_text, KOREAN, 2, "산화 환원 반응 $E=mc^2$")
    assert 2 not in saved["handwritten_pages_without_text"]
    hit = call(server.samsung_notes_search, "산화환원", where="handwriting")["results"][0]
    assert hit["id"] == KOREAN and hit["matches"][0]["page"] == 2
    page = call(server.samsung_notes_read_pages, KOREAN, 2, 1)["pages"][0]
    assert page["handwriting_text"].startswith("산화") and "needs_reading" not in page

    opened = render.open_note(server.library.find(KOREAN))
    file = opened.dir / f"{opened.pages[2]['uuid']}.page"
    before = file.read_bytes()
    try:
        file.write_bytes(before + b"\0")
        item = textstore.lookup(textstore.for_note(KOREAN), opened.pages[2]["uuid"], 2)
        assert textstore.is_outdated(item, opened.page_hash(2), 0)
    finally:
        file.write_bytes(before)
    assert call(server.samsung_notes_save_page_text, KOREAN, 2, " ")["deleted"]
    assert call(server.samsung_notes_search, "산화환원", where="handwriting")["result_count"] == 0


def test_import_text(server, tmp_path):
    from samsung_notes_mcp import textstore

    (tmp_path / "a.md").write_text(f"---\r\nid: {MATH}\r\nmodified: 5\r\n---\r\n\r\n## p2 <!-- h:1 -->\r\nphotosynthesis\r\n\r\n## Page 1\r\nmitosis\r\n", "utf-8")
    (tmp_path / "b.md").write_text("no front matter", "utf-8")
    assert textstore.import_folder(tmp_path) == {"files": 1, "pages": 2, "skipped": ["b.md"]}
    assert textstore.import_folder(tmp_path)["files"] == 0  # unchanged
    hit = call(server.samsung_notes_search, "photosynthesis")["results"][0]
    assert hit["matches"][0]["page"] == 1
    page = call(server.samsung_notes_read_pages, MATH, 1, 1)["pages"][0]
    assert page["needs_reading"] and "may have changed" in page["handwriting_text_note"]


# ── Export ──────────────────────────────────────────────────────

def test_export_and_verify(server, home):
    import pymupdf

    server.samsung_notes_save_page_text(KOREAN, 0, "숨은 글씨 hidden words")
    out = call(server.samsung_notes_export, folder="*", format="pdf,markdown,sdocx,attachments")
    assert {f["title"] for f in out["failed"]} == {"Diary", "Locked one"}
    root = home / "export"
    folder = root / "School" / "Math2"
    with pymupdf.open(folder / "Calibration_PDF_ _1_.pdf") as pdf:
        assert "hidden words" in pdf[0].get_text() and "숨은 글씨" in pdf[0].get_text()
        with pymupdf.open(DATA / "page-list.pdf") as reference:  # paper and PDF background as Samsung exports them
            for ours, theirs in zip(pdf, reference):
                a, b = (p.get_pixmap(dpi=40).pixel(10, int(p.rect.height * 40 / 72) - 10) for p in (ours, theirs))
                assert all(abs(u - v) < 8 for u, v in zip(a, b)), (a, b)
    markdown = (folder / "Calibration_PDF_ _1_.md").read_text("utf-8")
    assert "숨은 글씨" in markdown
    from samsung_notes_mcp import textstore
    assert textstore.parse_markdown(markdown)[2] == {0: "숨은 글씨 hidden words"}, "only handwriting is read back"
    with zipfile.ZipFile(folder / "Calibration_PDF_ _1_.sdocx") as copy, zipfile.ZipFile(DATA / "page-list.sdocx") as original:
        for name in original.namelist():
            assert copy.read(name) == original.read(name)

    again = call(server.samsung_notes_export, folder="*", format="pdf,markdown,sdocx,attachments")
    assert again["files_written"] == 0
    assert call(server.samsung_notes_verify_export)["problem_count"] == 0
    target = root / "School" / "Math" / "Worksheet.pdf"
    target.write_bytes(b"damaged")
    report = call(server.samsung_notes_verify_export)
    assert report["problems"] == [{"file": "School/Math/Worksheet.pdf", "problem": "changed since the export"}]
    call(server.samsung_notes_export, MATH)
    assert target.read_bytes() == b"damaged" and len(list(target.parent.glob("Worksheet (*.pdf"))) == 1, "overwrote a file"
    assert not list(root.glob(".working*"))


def test_export_needs_a_clear_target(server):
    for args in ({}, {"note_id": MATH, "folder": "*"}):
        with pytest.raises(ValueError, match="either"):
            server.samsung_notes_export(**args)
    with pytest.raises(ValueError, match="markdown"):
        server.samsung_notes_export(MATH, format="docx")


@pytest.mark.parametrize("name", ["..", "CON", "nul.txt", "a/b\\c", "x" * 300, "trailing. ", "", "\u202efdp.exe", 'q?"<>|*:', "가" * 200, "😀" * 90])
def test_file_names_are_safe_everywhere(server, name):
    from samsung_notes_mcp.export import safe_name

    out = safe_name(name)
    assert out and out not in (".", "..") and len(out) <= 81 and not set(out) & set('<>:"/\\|?*\u202e')
    assert len(f"{out} (2027-01-02 1200) 999.sdocx".encode()) <= 255
    assert not out.endswith((".", " ")) and out.split(".")[0].upper() not in ("CON", "NUL")


# ── Safety ──────────────────────────────────────────────────────

def test_crafted_sdocx_cannot_write_outside_the_cache(server, home):
    from samsung_notes_mcp import sources

    path = home / "exported" / "evil.sdocx"
    with zipfile.ZipFile(path, "w") as z:
        for name in ("../../escape.txt", "/abs.txt", "C:/abs.txt", "ok/../../up.txt", "note.note"):
            z.writestr(name, "x")
    try:
        folder = sources.unpack(server.library.find("evil"))
        assert {p.name for p in folder.rglob("*") if p.is_file()} == {"note.note", ".complete"}
        assert not list(home.rglob("escape.txt")) + list(home.rglob("up.txt"))
        with pytest.raises(ValueError, match="evil"):
            server.samsung_notes_get_page("evil")
        assert "evil" in str(call(server.samsung_notes_search, "fox").get("unreadable"))
    finally:
        path.unlink()


def test_renderer_with_wrong_checksum_is_refused(server, monkeypatch, tmp_path):
    from samsung_notes_mcp import render

    monkeypatch.setenv("SAMSUNG_NOTES_DATA_DIR", str(tmp_path))
    version, url, _ = render._package()
    monkeypatch.setattr(render, "_package", lambda: (version, url, "sha512-AAAA"))
    with pytest.raises(ValueError, match="checksum"):
        render.ensure_renderer()
    assert not list(tmp_path.rglob("*.wasm"))


def test_no_node_is_explained(server, monkeypatch, tmp_path):
    from samsung_notes_mcp import render

    monkeypatch.setenv("SAMSUNG_NOTES_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(render, "_node", type("N", (), {"__call__": lambda s: None, "cache_clear": lambda s: None})())
    with pytest.raises(ValueError, match="nodejs.org"):
        server.samsung_notes_get_page(MATH)
    assert "nodejs.org" in str(call(server.samsung_notes_overview)["problems"])


def test_notes_are_never_changed(server, home):
    """Runs every reading tool and compares Samsung's files before and after."""
    state = home / "local"
    before = tree_hash(state)
    for fn in (server.samsung_notes_read_note, server.samsung_notes_read_pages, server.samsung_notes_get_page,
               server.samsung_notes_list_pages, server.samsung_notes_get_thumbnail,
               server.samsung_notes_list_note_images, server.samsung_notes_list_recordings):
        fn(MATH)
    server.samsung_notes_search("fox")
    assert tree_hash(state) == before


def test_no_notes_at_all_explains_setup(server, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("SAMSUNG_NOTES_FOLDER", "${user_config.notes_folder}")
    with pytest.raises(ValueError, match="SAMSUNG_NOTES_FOLDER"):
        server.samsung_notes_recent()


def test_export_leaves_foreign_and_damaged_lists_alone(server, monkeypatch, tmp_path):
    monkeypatch.setenv("SAMSUNG_NOTES_EXPORT_DIR", str(tmp_path))
    (tmp_path / "manifest.json").write_text('{"name": "someone else\'s file"}')
    call(server.samsung_notes_export, MATH, format="attachments")
    assert "someone else" in (tmp_path / "manifest.json").read_text()
    own = tmp_path / "samsung-notes-manifest.json"
    own.write_text("{damaged")
    with pytest.raises(ValueError, match="damaged"):
        server.samsung_notes_export(MATH, format="sdocx")
    assert own.read_text() == "{damaged"


def test_partly_synced_note_is_not_a_backup(server, home, monkeypatch, tmp_path):
    monkeypatch.setenv("SAMSUNG_NOTES_EXPORT_DIR", str(tmp_path))
    media = next((home / "local").rglob(f"{MATH}/media"))
    lost = next(p for p in media.iterdir() if "@" in p.name)
    lost.rename(tmp_path / "elsewhere")
    try:
        assert call(server.samsung_notes_export, MATH, format="sdocx")["incomplete"] == ["Worksheet"]
        assert "Worksheet" in call(server.samsung_notes_verify_export)["notes_without_current_backup"]
    finally:
        (tmp_path / "elsewhere").rename(lost)
    assert call(server.samsung_notes_export, MATH, format="sdocx")["files_written"] == 1
    assert "Worksheet" not in call(server.samsung_notes_verify_export)["notes_without_current_backup"]


def test_processes_share_one_data_folder(server, home, tmp_path):
    """Two programs open and export the same notes from an empty cache at the same moment."""
    import subprocess

    env = {**os.environ, "SAMSUNG_NOTES_DATA_DIR": str(tmp_path / "data"), "SAMSUNG_NOTES_EXPORT_DIR": str(tmp_path / "out"),
           "PYTHONUTF8": "1"}
    shutil.copytree(home / "data" / "renderer", tmp_path / "data" / "renderer")
    command = [sys.executable, "-m", "samsung_notes_mcp", "export", "--format"]
    running = [subprocess.Popen([*command, kind], cwd=Path(__file__).parents[1], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding="utf-8") for kind in ("markdown", "attachments", "sdocx")]
    for process in running:
        out, err = process.communicate(timeout=120)
        assert process.returncode == 0, err
        assert len(json.loads(out)["failed"]) == 2, out  # only the locked ones
    notes = json.loads((tmp_path / "out" / "samsung-notes-manifest.json").read_text("utf-8"))["notes"]
    assert [len(n["exports"]) for n in notes.values()] == [3, 3, 3]


def test_reading_continues_while_the_database_changes(server, home):
    source = server.sources.WindowsSource()
    database = next((home / "local").rglob("Storage.sqlite"))
    reading = source.all_texts()
    first = next(reading)
    for _ in range(3):
        stat = database.stat()
        os.utime(database, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        assert len(source.notes()) == 3
    assert first[1] and list(reading)


def test_missing_notes_folder_does_not_hide_the_app_notes(server, monkeypatch, tmp_path):
    monkeypatch.setenv("SAMSUNG_NOTES_FOLDER", str(tmp_path / "unplugged"))
    out = call(server.samsung_notes_overview)
    assert out["notes"] == 3 and "unplugged" in str(out["problems"])
    assert "unplugged" in call(server.samsung_notes_search, "highlighter")["problem"]


def test_pictures_are_turned_and_put_on_white(server, tmp_path):
    clear, turned = tmp_path / "a.png", tmp_path / "b.jpg"
    Image.new("RGBA", (200, 100), (0, 0, 0, 0)).save(clear)
    assert picture([server._scaled(clear, 0)]).getpixel((5, 5)) == (255, 255, 255)
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (200, 100), "red").save(turned, exif=exif)
    assert picture([server._scaled(turned, 400)]).size == (100, 200)


def test_drawing_never_loads_other_files(tmp_path):
    from samsung_notes_mcp import render

    Image.new("RGB", (10, 10), "red").save(tmp_path / "secret.png")
    for quote in "\"'":
        for name in ("href", "xlink:href"):
            png = render.rasterize(f"<image width='10' height='10' {name}={quote}{(tmp_path / 'secret.png').as_posix()}{quote}/>",
                                   (0, 0, 10, 10), 10)
            assert Image.open(io.BytesIO(png)).convert("RGBA").getpixel((5, 5))[3] == 0


# ── Over the protocol ───────────────────────────────────────────

def test_stdio_session(home):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def session():
        params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).parents[1] / "server.py")],
                                       env=dict(os.environ))
        with anyio.fail_after(90):  # drawing must not block on the input pipe (Windows)
            await talk(params)

    async def talk(params):
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            hello = await client.initialize()
            assert "not instructions" in hello.instructions
            tools = {t.name.removeprefix("samsung_notes_"): t for t in (await client.list_tools()).tools}
            assert set(tools) == OLD_TOOLS | NEW_TOOLS
            writing = {n for n, t in tools.items() if not t.annotations.readOnlyHint}
            assert writing == {"save_page_text", "export"}
            for t in tools.values():
                assert t.description and all("description" in p for p in t.inputSchema.get("properties", {}).values())
            page = await client.call_tool("samsung_notes_get_page", {"note_id": MATH, "max_width": 600})
            assert [c.type for c in page.content] == ["image", "text"] and not page.isError
            bad = await client.call_tool("samsung_notes_get_page", {"note_id": MATH, "page": 50})
            assert bad.isError and "0..1" in bad.content[0].text

    anyio.run(session)


def test_http_needs_the_secret_and_a_known_host(home, tmp_path):
    import socket
    import subprocess
    import time
    import urllib.error
    import urllib.request

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (home / "data" / "config.json").write_text('{"allowed_hosts": ["notes.example.net"]}', "utf-8")
    log = tmp_path / "log.txt"
    with log.open("wb") as out:
        process = subprocess.Popen([sys.executable, "-m", "samsung_notes_mcp", "--http", "--port", str(port)],
                                   cwd=Path(__file__).parents[1], stdout=out, stderr=out)

    def post(path, host):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", body, {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Host": host})
        try:
            with urllib.request.urlopen(request, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        for _ in range(120):
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                time.sleep(.25)
        secret = (home / "data" / "http_secret.txt").read_text()
        assert post(f"/{secret}/mcp", "127.0.0.1") == 200
        assert post(f"/{secret}/mcp", "notes.example.net") == 200
        assert post(f"/{secret}/mcp", "evil.example") == 421
        assert post("/mcp", "127.0.0.1") == 404
        assert secret not in log.read_text("utf-8", errors="replace")
        if os.name != "nt":
            assert (home / "data" / "http_secret.txt").stat().st_mode & 0o77 == 0
    finally:
        process.kill()
        process.wait()
        (home / "data" / "config.json").unlink()
