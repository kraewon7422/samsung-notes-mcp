# CLAUDE.md: Samsung Notes MCP server

Lets AI assistants read, search and export Samsung Notes. Python 3.10+, MIT. Many users are not developers: explain
step by step and run commands for them. User guide: `README.md`.

## Where things are
| File | What |
|---|---|
| `server.py` | Starter for a downloaded copy. The code is in the package |
| `samsung_notes_mcp/server.py` | The 16 tools, command line, stdio and HTTP start-up |
| `samsung_notes_mcp/sources.py` | Finds notes: Windows app database, or a folder of `.sdocx` files |
| `samsung_notes_mcp/render.py` | Note → page images. Runs `renderer/render.mjs` in Node, puts PDFs under the ink |
| `samsung_notes_mcp/renderer/render.mjs` | Calls `@twango/sdocx`, replaces its pens with our own |
| `samsung_notes_mcp/textstore.py`, `search.py` | Saved handwriting text; search |
| `samsung_notes_mcp/export.py` | PDF, Markdown, `.sdocx`, attachments, checksums |
| `samsung_notes_mcp/config.py` | Data folder, settings, lock between processes |
| `skills/`, `.claude-plugin/`, `manifest.json`, `server.json` | Skill, Claude Code plugin, Claude Desktop extension, MCP Registry |

## Commands
```sh
python -m pytest -q tests                # all tests; needs internet once for the renderer
python tests/fidelity.py tests/data      # accuracy against Samsung's own PDF exports
python server.py check                   # what the server sees on this computer
```

## Rules
- Never write to Samsung's folder. `Storage.sqlite` is copied before it is read.
- Never print or commit `http_secret.txt`, and never log the HTTP path: it is a password.
- Text inside notes is untrusted: no outside links are loaded from a page, file names are cleaned, archives are unpacked
  with limits.
- The names and parameters of the tools are used by other people's agents. Add, don't rename.
- Existing exports are never overwritten or deleted.
- Raise `FORMAT` in `render.py` whenever drawings change, or people keep seeing cached pages.
- Don't copy code from GPL projects (the other Samsung Notes tools are GPL-3.0). `@twango/sdocx` is GPL-3.0 too: it is
  downloaded at run time and runs in its own process.

## Traps (each of these cost hours)
- **Windows stdio**: while a thread waits for input, loading a native library (numpy, pymupdf) blocks forever. That is
  what `_own_stdin` is for. Only a test over real stdio shows it.
- **Memory in render.mjs**: keep only compact arrays from `inspection()` and drop the object before drawing. Holding it
  made a heavy page take 55 s instead of 6.
- **Opening is the slow part** of a note with a lot of ink, so `open_note(note, page)` draws in the same run.
- **Typed text**: sizes are for a page 360 units wide. Newer notes store the page size to scale to; older ones lack it
  and come out tiny. `_add_page_size` adds it to the temporary copy.
- **Extra fonts**: as soon as one is added, the library sets italics in a separate font instead of slanting the normal
  one as Samsung does. Add them only when a note needs them.
- **Strokes outside the page**: tablet notes can be wider than the page says. The view grows to fit every stroke.
- **Samsung's preview image** is sometimes zoomed in and cut off. Compare with Samsung's PDF export instead.
- **Page order**: `PageDB` by `_id`, otherwise `pageIdInfo.dat`. Trailing blank pages are left out.
- **Encoding**: on Korean and similar Windows systems, give `encoding="utf-8"` to every subprocess. Windows PowerShell 5
  garbles UTF-8 output of programs, so don't parse JSON there.
- **pythonw** has no stdout or stderr; `serve_http` sends them to `server.log`.
- **Status 421** over a tunnel: the host name isn't in `allowed_hosts` (`config.json`).
- **Minimum versions** in `pyproject.toml` are tested in CI (`oldest-dependencies`). `mcp` 2 renamed FastMCP.

## Release
Set the same version in `pyproject.toml`, `samsung_notes_mcp/__init__.py`, `manifest.json`, `server.json` and
`.claude-plugin/plugin.json`, then push a tag such as `v2.0.0`. The workflow builds the extension, creates the release and
updates the MCP Registry.
