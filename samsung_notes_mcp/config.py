"""Folders and settings. Everything this server writes lives in the two folders below."""

import contextlib
import json
import os
import sys
import time
from pathlib import Path


def data_dir() -> Path:
    """Private data: saved handwriting text, page cache, renderer."""
    env = os.environ.get("SAMSUNG_NOTES_DATA_DIR")
    if env:
        base = Path(env).expanduser()
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "samsung-notes-mcp"
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support/samsung-notes-mcp"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "samsung-notes-mcp"
    base.mkdir(parents=True, exist_ok=True)
    return base


def settings() -> dict:
    """Optional config.json in the data folder: {"notes_folder": "...", "import_dirs": ["..."], "allowed_hosts": ["..."]}."""
    try:
        value = json.loads((data_dir() / "config.json").read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def export_dir() -> Path:
    """The only folder exports are written to."""
    # An unset option in Claude Desktop arrives as "" or as the literal "${user_config...}".
    env = _clean_option(os.environ.get("SAMSUNG_NOTES_EXPORT_DIR"))
    return Path(env).expanduser() if env else Path.home() / "Documents" / "Samsung Notes Export"


def notes_folder() -> Path | None:
    """Folder of exported .sdocx files (the way to use this on macOS and Linux)."""
    value = _clean_option(os.environ.get("SAMSUNG_NOTES_FOLDER")) or settings().get("notes_folder")
    return Path(value).expanduser() if value else None


@contextlib.contextmanager
def process_lock(name: str, wait: float = 10):
    """Only one process at a time (the app, the HTTP server and the command line can run together).
    Yields False when another one still has the lock after `wait` seconds. Released even if the process dies."""
    with open(data_dir() / f"{name}.lock", "a+b") as f:
        stop = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > stop:
                    yield False
                    return
                time.sleep(.2)
        try:
            yield True
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def cache_limit_bytes() -> int:
    try:
        return max(50, int(os.environ.get("SAMSUNG_NOTES_CACHE_MB", "1024"))) * 1024 * 1024
    except ValueError:
        return 1024 * 1024 * 1024


def _clean_option(value: str | None) -> str:
    value = (value or "").strip()
    return "" if value.startswith("${") else value
