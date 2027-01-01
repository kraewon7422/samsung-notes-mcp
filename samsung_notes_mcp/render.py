"""Draws note pages: printed PDF below, handwriting on top, any region at any zoom.

Step 1 (slow, cached)  renderer/render.mjs turns a page's strokes into SVG.
Step 2 (fast)          the imported PDF is drawn under it and resvg makes the image.
"""

import base64
import functools
import gzip
import hashlib
import html
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import config, sources
from .sources import Note, NotesError, media_by_id

# pymupdf prints warnings to stdout by default, which belongs to the protocol.
os.environ.setdefault("PYMUPDF_MESSAGE", "logging:")

FORMAT = 9                       # raise when cached files change shape
MAX_EDGE = 4096                  # longest side of a returned image, px
MAX_IMAGE_BYTES = 700_000        # stays under the 1 MB tool-result limit some clients have
PARSER_LIMIT = 240 * 1024**2     # sdocx refuses files over 250 MiB
RENDER_TIMEOUT = 180
MARGIN = 16

REGIONS = {
    "full": (0, 0, 1, 1), "top": (0, 0, 1, .5), "middle": (0, .25, 1, .75), "bottom": (0, .5, 1, 1),
    "left": (0, 0, .5, 1), "right": (.5, 0, 1, 1),
    "top-left": (0, 0, .55, .4), "top-right": (.45, 0, 1, .4),
    "middle-left": (0, .3, .55, .7), "middle-right": (.45, .3, 1, .7),
    "bottom-left": (0, .6, .55, 1), "bottom-right": (.45, .6, 1, 1),
}

_pdf_lock = threading.RLock()            # MuPDF must not be used from two threads at once
_node_slots = threading.BoundedSemaphore(2)
_note_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()
_install_lock = threading.Lock()


class RendererMissing(NotesError):
    pass


# ── The stroke renderer (Node.js + @twango/sdocx) ───────────────

def _renderer_source() -> Path:
    return Path(__file__).resolve().parent / "renderer"


def _package() -> tuple[str, str, str]:
    """(version, download address, checksum) of @twango/sdocx from package-lock.json."""
    lock = json.loads((_renderer_source() / "package-lock.json").read_text("utf-8"))
    entry = lock["packages"]["node_modules/@twango/sdocx"]
    return entry["version"], entry["resolved"], entry["integrity"]


@functools.lru_cache(maxsize=1)
def _node() -> str | None:
    """A Node.js 20+ program: the installed one, else the copy that comes with nodejs-wheel-binaries."""
    candidates = [shutil.which("node")]
    spec = importlib.util.find_spec("nodejs_wheel")
    if spec and spec.submodule_search_locations:
        home = Path(list(spec.submodule_search_locations)[0])
        candidates += [str(home / "node.exe"), str(home / "bin" / "node")]
    for node in candidates:
        if not node or not Path(node).is_file():
            continue
        try:
            version = _run([node, "--version"], timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.match(r"v(\d+)", version)
        if m and int(m[1]) >= 20:
            return node
    return None


def renderer_problem() -> str | None:
    """Why handwriting can't be drawn right now, or None when everything is in place."""
    if not _node():
        return "Node.js 20 or newer is missing. Install the LTS version from https://nodejs.org and restart the AI app."
    return None


def ensure_renderer() -> Path:
    """Folder of the sdocx package. Downloaded once from npm (about 2 MB) and checked against a fixed checksum."""
    problem = renderer_problem()
    if problem:
        _node.cache_clear()  # it may be installed while we run
        raise RendererMissing(problem)
    version, url, integrity = _package()
    home = config.data_dir() / "renderer" / f"sdocx-{version}"
    with _install_lock:
        if (home / "sdocx_bg.wasm").is_file():
            return home
        home.parent.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read(64 * 1024**2)
        except OSError as e:
            raise RendererMissing(
                f"The handwriting renderer could not be downloaded from {url} ({e}). It is needed once; check the "
                "internet connection and try again."
            ) from None
        algorithm, expected = integrity.split("-", 1)
        if base64.b64encode(hashlib.new(algorithm, data).digest()).decode() != expected:
            raise RendererMissing("The downloaded handwriting renderer has the wrong checksum and was not used.")
        work = Path(tempfile.mkdtemp(prefix="install-", dir=home.parent))
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                for member in archive:
                    name = member.name.removeprefix("package/")
                    if member.isfile() and "/" not in name and "\\" not in name:
                        (work / name).write_bytes(archive.extractfile(member).read())
            if not (work / "sdocx_bg.wasm").is_file():
                raise RendererMissing("The handwriting renderer package is incomplete.")
            try:
                work.rename(home)
            except OSError:
                if not (home / "sdocx_bg.wasm").is_file():  # else another process finished first
                    raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return home


def _run(args: list[str], timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, capture_output=True, timeout=timeout, cwd=cwd, stdin=subprocess.DEVNULL,
        encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


# ── Cache ───────────────────────────────────────────────────────

def _note_lock(note_id: str) -> threading.Lock:
    with _guard:
        return _note_locks.setdefault(note_id, threading.Lock())


def _fingerprint(note_dir: Path) -> str:
    """Changes whenever any file of the note changes."""
    h = hashlib.sha1(f"v{FORMAT}".encode())
    for p in sorted(note_dir.rglob("*")):
        if p.is_file() and p.name != ".complete":
            s = p.stat()
            h.update(f"{p.relative_to(note_dir).as_posix()}|{s.st_size}|{s.st_mtime_ns}\n".encode("utf-8"))
    return h.hexdigest()[:20]


def _cache_for(note: Note, note_dir: Path) -> Path:
    base = config.data_dir() / "cache" / "pages" / re.sub(r"[^\w-]", "_", note.id)
    target = base / _fingerprint(note_dir)
    if not target.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        sources.retire(base.iterdir(), target)
        sources.trim_cache()
    else:
        sources._touch(target)
    return target


# ── Step 1: strokes to SVG ──────────────────────────────────────

def _add_page_size(body: bytes, first_page: bytes) -> bytes:
    """Typed text is stored for a page 360 units wide. Newer notes say at the end of their fixed part which
    page size to scale it to; without that the parser does not scale at all and text comes out tiny.
    Notes that lack it get the size of their first page, which is what Samsung Notes uses."""
    if len(body) < 64 or len(first_page) < 30:
        return body
    end, = struct.unpack_from("<I", body)
    width, height = struct.unpack_from("<II", first_page, 22)
    if not (64 <= end <= len(body) and 200 <= width <= 20_000 and 200 <= height <= 200_000):
        return body
    w, h = struct.unpack_from("<II", body, end - 8)
    if 200 <= w <= 20_000 and 200 <= h <= 200_000:
        return body  # already there
    return struct.pack("<I", end + 8) + body[4:end] + struct.pack("<II", width, height) + body[end:]


def _pack(note_dir: Path, target: Path) -> list[str]:
    """Zip a note for the parser without what it can't use: PDFs are drawn by us, .spi are app caches."""
    files = [p for p in sorted(note_dir.rglob("*"))
             if p.is_file() and p.suffix.lower() not in (".pdf", ".spi", ".m4a", ".3ga") and p.name != ".complete"]
    dropped = []
    total = sum(p.stat().st_size for p in files)
    for p in sorted(files, key=lambda p: -p.stat().st_size):
        if total <= PARSER_LIMIT:
            break
        if p.suffix.lower() in (".page", ".note", ".dat", ".bin"):
            continue
        files.remove(p)
        dropped.append(p.name)
        total -= p.stat().st_size
    order = sources.page_order(note_dir)
    with zipfile.ZipFile(target, "w") as z:
        for p in files:
            info = zipfile.ZipInfo(p.relative_to(note_dir).as_posix())  # fixed date: files can predate 1980
            if p.name == "note.note" and order:
                try:
                    first = (note_dir / f"{order[0]}.page").read_bytes()[:64]
                except OSError:
                    first = b""
                z.writestr(info, _add_page_size(p.read_bytes(), first))
                continue
            with p.open("rb") as src, z.open(info, "w", force_zip64=True) as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
    return dropped


def _draw(note: Note, note_dir: Path, cache: Path, pages: list[int], mode: str, budget_ms: int) -> None:
    library = ensure_renderer()
    with _node_slots, tempfile.TemporaryDirectory(prefix="samsung_notes_mcp_", ignore_cleanup_errors=True) as tmp:
        packed = Path(tmp) / "note.sdocx"
        dropped = _pack(note_dir, packed)
        job = {
            "id": note.id, "file": str(packed), "budget_ms": budget_ms,
            "fonts": _system_fonts(), "font_folder": str(_font_folder()),
            "svgs": [{"page": p, "mode": mode, "out": str(cache / f"{p}.{mode}.svg.gz")} for p in pages],
        }
        if not (cache / "meta.json").exists():
            job["meta"] = str(cache / "meta.json")
        jobs = Path(tmp) / "jobs.json"
        jobs.write_text(json.dumps([job]), encoding="utf-8")
        args = [_node(), "--max-old-space-size=4096", str(_renderer_source() / "render.mjs"),
                str(library), str(jobs)]
        # Trouble with a page drawn ahead must not spoil the page that was asked for.
        wanted = cache / f"{pages[0]}.{mode}.svg.gz" if pages else None
        try:
            done = _run(args, timeout=RENDER_TIMEOUT)
            out, err = done.stdout, done.stderr
        except subprocess.TimeoutExpired:
            if wanted and wanted.exists():
                return
            raise NotesError(f"Drawing {note.title!r} took longer than {RENDER_TIMEOUT} s and was stopped.") from None
        error = ""
        for line in out.splitlines():
            try:
                step = json.loads(line)
            except ValueError:
                continue
            if "text" in step:
                _write(cache / f"{step['page']}.txt", step["text"])
            error = step.get("error", error)
        if dropped:
            _write(cache / "dropped.txt", "\n".join(dropped))
        if (error or done.returncode) and not (wanted and wanted.exists()):
            raise NotesError(f"{note.title!r} can't be drawn: {error or err.strip()[-300:]}. Still available "
                             "for this note: samsung_notes_get_thumbnail (first page), samsung_notes_list_note_images "
                             "(pictures in it) and samsung_notes_read_note (typed and PDF text).")


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Opened:
    note: Note
    dir: Path
    cache: Path
    meta: dict

    @property
    def pages(self) -> list[dict]:
        return self.meta["pages"]

    def check_page(self, page: int) -> dict:
        if not self.pages:
            raise NotesError(f"Note {self.note.title!r} has no pages with content.")
        if not 0 <= page < len(self.pages):
            raise NotesError(f"page must be 0..{len(self.pages) - 1}: {self.note.title!r} has {len(self.pages)} pages.")
        return self.pages[page]

    def page_hash(self, page: int) -> str:
        """Fingerprint of one page's own content, to notice when saved text is out of date."""
        try:
            return hashlib.sha1((self.dir / f"{self.pages[page]['uuid']}.page").read_bytes()).hexdigest()[:16]
        except OSError:
            return ""


AHEAD = 4  # pages drawn along with the one asked for, while that takes little extra time


def open_note(note: Note, page: int | None = None, mode: str = "light") -> Opened:
    """Page list of a note (from the cache when nothing changed). Naming the page that is wanted next has it
    drawn in the same run: reading a note with a lot of ink is the slow part."""
    note_dir = note.folder_on_disk()
    with _note_lock(note.id):
        cache = _cache_for(note, note_dir)
        if not (cache / "meta.json").exists():
            pages = [] if page is None else list(range(page, page + 1 + AHEAD))
            _draw(note, note_dir, cache, pages, mode, 1500)
        meta = json.loads((cache / "meta.json").read_text("utf-8"))
    return Opened(note, note_dir, cache, meta)


def page_svg(opened: Opened, page: int, mode: str = "light") -> str:
    opened.check_page(page)
    target = opened.cache / f"{page}.{mode}.svg.gz"
    with _note_lock(opened.note.id):
        if not target.exists():
            todo = [p for p in range(page, min(page + 1 + AHEAD, len(opened.pages)))
                    if not (opened.cache / f"{p}.{mode}.svg.gz").exists()]
            opened.cache.mkdir(parents=True, exist_ok=True)
            _draw(opened.note, opened.dir, opened.cache, todo, mode, 1500)
        if not target.exists():
            raise NotesError(f"Page {page} of {opened.note.title!r} can't be drawn.")
        return gzip.decompress(target.read_bytes()).decode("utf-8")


def typed_text(opened: Opened, page: int) -> str:
    """Typed text, text boxes and tables of one page."""
    path = opened.cache / f"{page}.txt"
    if not path.exists():
        for mode in ("light", "dark"):
            (opened.cache / f"{page}.{mode}.svg.gz").unlink(missing_ok=True)
        page_svg(opened, page)
    return path.read_text("utf-8")


# ── The imported PDF below the handwriting ──────────────────────

def page_size(info: dict) -> tuple[float, float]:
    """Declared page size, grown to cover strokes written clearly outside it."""
    w, h = info["width"], info["height"]
    if info["right"] > w * 1.01:
        w, h = info["right"] + MARGIN, h * (info["right"] + MARGIN) / w
    if info["bottom"] > h * 1.01:
        h = info["bottom"] + MARGIN
    return w, h


def pdf_papers(opened: Opened, page: int) -> list[dict]:
    """[{file, page, rect}] for the PDF pages printed on a note page; rect is in page units."""
    papers = []
    info = opened.pages[page]
    for paper in info["pdf"]:
        path = media_by_id(opened.dir, paper["media_id"], {".pdf"})
        rect = paper["rect"]
        if isinstance(rect, dict):
            rect = [rect.get(k, 0) for k in ("x_min", "y_min", "x_max", "y_max")]
        if not rect or len(rect) != 4 or rect[2] <= rect[0] or rect[3] <= rect[1]:
            rect = [0, 0, info["width"], info["height"]]
        papers.append({"file": path, "page": paper["page"], "rect": rect})
    return papers


def _words(page) -> str:
    """Text of a PDF page in its own order, with the spaces many Korean PDFs only draw as gaps."""
    import pymupdf

    lines = []
    for block in page.get_text("rawdict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP)["blocks"]:
        for line in block.get("lines", ()):
            out, last = [], None
            for span in line["spans"]:
                for char in span["chars"]:
                    if last is not None and char["bbox"][0] - last > 0.2 * span["size"] and out[-1] != " " != char["c"]:
                        out.append(" ")
                    out.append(char["c"])
                    last = char["bbox"][2]
            text = "".join(out).strip()
            if text:
                lines.append(text)
    return "\n".join(lines)


def pdf_text(opened: Opened, page: int) -> str:
    """Printed text of the PDF page(s) behind a note page."""
    import pymupdf

    if not opened.pages[page]["pdf"]:
        return ""
    cached = opened.cache / f"{page}.pdf.txt"
    if cached.exists():
        return cached.read_text("utf-8")
    parts = []
    with _pdf_lock:
        for paper in pdf_papers(opened, page):
            if not paper["file"]:
                continue
            try:
                with pymupdf.open(paper["file"]) as doc:
                    parts.append(_words(doc[paper["page"]]))
            except Exception:
                continue  # damaged or password-protected PDF: the image still shows the ink
    text = "\n".join(p for p in parts if p)
    _write(cached, text)
    return text


def _pdf_layers(opened: Opened, page: int, view: tuple, scale: float) -> tuple[str, list[str]]:
    """<image> tags with the visible part of each PDF page, drawn at the output resolution."""
    import pymupdf

    tags, problems = [], []
    vx, vy, vw, vh = view
    for paper in pdf_papers(opened, page):
        if not paper["file"]:
            problems.append("the PDF behind this page is missing on this computer")
            continue
        x0, y0, x1, y1 = paper["rect"]
        a0, b0, a1, b1 = max(x0, vx), max(y0, vy), min(x1, vx + vw), min(y1, vy + vh)
        if a1 <= a0 or b1 <= b0:
            continue
        try:
            with _pdf_lock, pymupdf.open(paper["file"]) as doc:
                if doc.needs_pass:
                    problems.append("the PDF behind this page is password-protected")
                    continue
                source = doc[paper["page"]]
                fx, fy = source.rect.width / (x1 - x0), source.rect.height / (y1 - y0)
                clip = pymupdf.Rect((a0 - x0) * fx, (b0 - y0) * fy, (a1 - x0) * fx, (b1 - y0) * fy)
                pix = source.get_pixmap(matrix=pymupdf.Matrix(scale / fx, scale / fy), clip=clip, alpha=False)
                data = base64.b64encode(pix.tobytes("png")).decode()
        except Exception as e:
            problems.append(f"the PDF behind this page can't be drawn ({type(e).__name__})")
            continue
        tags.append(
            f'<image x="{a0:.3f}" y="{b0:.3f}" width="{a1 - a0:.3f}" height="{b1 - b0:.3f}" '
            f'preserveAspectRatio="none" href="data:image/png;base64,{data}"/>'
        )
    return "".join(tags), problems


# ── Step 2: SVG to image ────────────────────────────────────────

_FONT = re.compile(r"sdocx-face-[0-9a-f]+")
_OUTSIDE_LINK = re.compile(r"""\s(?:xlink:)?href\s*=\s*(?:"(?!data:|#)[^"]*"|'(?!data:|#)[^']*')""")
_BACKGROUND = re.compile(r'<rect fill="(#[0-9a-fA-F]{6})"[^>]*/>')


def _font_folder() -> Path:
    folder = config.data_dir() / "cache" / "fonts"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@functools.lru_cache(maxsize=1)
def _system_fonts() -> list[str]:
    """Fonts for scripts the parser has no font for (Korean, Japanese, Chinese, emoji)."""
    if os.name == "nt":
        folder = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        found = [folder / n for n in ("malgun.ttf", "malgunbd.ttf", "msgothic.ttc", "msyh.ttc", "seguiemj.ttf")]
    elif sys.platform == "darwin":
        folder = Path("/System/Library/Fonts")
        found = [folder / n for n in ("AppleSDGothicNeo.ttc", "Hiragino Sans GB.ttc", "PingFang.ttc")]
    else:
        roots = [Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), Path.home() / ".local/share/fonts"]
        found = [p for r in roots for n in ("NotoSansCJK-Regular.*", "NotoSansKR-Regular.*", "NanumGothic.ttf",
                                            "NotoColorEmoji.ttf") for p in sorted(r.rglob(n))[:1]]
    return [str(p) for p in found if p.is_file()]


def _fonts(svg: str) -> tuple[str, list[bytes]]:
    """Hand the fonts a page uses to resvg under their real family names."""
    from PIL import ImageFont

    fonts = []
    for alias in set(_FONT.findall(svg)):
        try:
            data = (_font_folder() / alias).read_bytes()
            family = ImageFont.truetype(io.BytesIO(data)).getname()[0]
        except OSError:
            continue
        fonts.append(data)
        svg = svg.replace(alias, html.escape(family))
    return svg, fonts


def split_svg(svg: str) -> tuple[str, str]:
    """(paper colour, everything drawn on the paper)."""
    body = svg[svg.index(">", svg.index("<svg")) + 1: svg.rindex("</svg>")]
    m = _BACKGROUND.search(body)
    if m and body[:m.start()].strip() == "":
        return m[1], body[m.end():]
    return "#ffffff", body


def rasterize(body: str, view: tuple, width: int) -> bytes:
    """PNG of an SVG fragment; view = (x, y, w, h) in page units."""
    import resvg_py

    body, fonts = _fonts(_OUTSIDE_LINK.sub("", body))  # a page never loads other files
    x, y, w, h = view
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
           f'viewBox="{x:.3f} {y:.3f} {w:.3f} {h:.3f}" width="{w:.3f}" height="{h:.3f}">{body}</svg>')
    return bytes(resvg_py.svg_to_bytes(
        svg_string=svg, width=width, font_data=fonts or None, skip_system_fonts="<text" not in body,
    ))


def parse_region(region: str) -> tuple[float, float, float, float]:
    name = (region or "full").strip().lower().replace("_", "-").replace(" ", "-")
    if name in REGIONS:
        return REGIONS[name]
    try:
        x0, y0, x1, y1 = (float(v) for v in re.split(r"[,\s]+", region.strip(" []()")))
    except ValueError:
        raise NotesError(
            f"Unknown region {region!r}. Use one of {', '.join(REGIONS)}, or 'x0,y0,x1,y1' as fractions of the page "
            "(0,0 is the top left, 1,1 the bottom right), e.g. '0,0.5,1,0.75'."
        ) from None
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1) or x1 - x0 < .02 or y1 - y0 < .02:
        raise NotesError("region must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1, at least 0.02 wide and high.")
    return x0, y0, x1, y1


@dataclass
class PageImage:
    data: bytes
    format: str
    width: int
    height: int
    problems: list[str]


def draw_page(opened: Opened, page: int, width: int = 1100, region: str = "full", dark: bool = False) -> PageImage:
    info = opened.check_page(page)
    x0, y0, x1, y1 = parse_region(region)
    w, h = page_size(info)
    view = (x0 * w, y0 * h, (x1 - x0) * w, (y1 - y0) * h)
    width = max(64, min(int(width), MAX_EDGE))
    if width * view[3] / view[2] > MAX_EDGE:
        width = max(1, int(MAX_EDGE * view[2] / view[3]))
    paper, ink = split_svg(page_svg(opened, page, "dark" if dark else "light"))
    layers, problems = _pdf_layers(opened, page, view, width / view[2])
    background = f'<rect x="0" y="0" width="{w:.3f}" height="{h:.3f}" fill="{paper}"/>'
    png = rasterize(background + layers + ink, view, width)
    if (opened.cache / "dropped.txt").exists():
        problems.append("the note is too large for the parser, so some photos are left out")
    with Image.open(io.BytesIO(png)) as image:
        data, fmt = encode(image)
        return PageImage(data, fmt, image.width, image.height, problems)


def encode(image: Image.Image) -> tuple[bytes, str]:
    """Smallest readable file: PNG when it is small (crisp), else JPEG at the best quality that fits."""
    image = image.convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    if buffer.tell() <= 250_000:
        return buffer.getvalue(), "png"
    for quality in (90, 82, 72, 60, 45):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality, optimize=True)
        if buffer.tell() <= MAX_IMAGE_BYTES:
            break
    return buffer.getvalue(), "jpeg"
