# Samsung Notes MCP

[![test](https://github.com/kraewon7422/samsung-notes-mcp/actions/workflows/test.yml/badge.svg)](https://github.com/kraewon7422/samsung-notes-mcp/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Windows, macOS, Linux](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0078D6)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB)

**Lets Claude and other AI assistants read, search and back up your Samsung Notes, handwriting included.**

Samsung Notes has no public API. On Windows, this [MCP](https://modelcontextprotocol.io) server reads the notes the
Samsung Notes app keeps on your PC, so notes written with an S Pen on a Galaxy tablet are there once they have synced.
On macOS and Linux it reads a folder of exported `.sdocx` files.

> **You:** Open my physics note and check my working on page 5.
>
> **Claude:** *looks at page 5, zooms into the third line, and shows you where the sign flipped.*

- **Sees the page as you wrote it.** Pen, pencil, highlighter, calligraphy pen, typed text, photos and imported PDFs
  are drawn together. Zooming redraws the strokes, so small writing really gets sharper (up to 4096 px wide).
- **Makes handwriting searchable.** The assistant reads a page once and saves the text. From then on search finds it,
  with the page number, and tells you if the page has changed since.
- **Makes real backups.** Export to searchable PDF, Markdown or Samsung's own `.sdocx`, then verify every file against
  its checksum.
- **Leaves your notes alone.** Nothing is ever written to Samsung's files. No account, no telemetry.

## Install

### Windows, one click

1. Install [Samsung Notes](https://apps.microsoft.com/search?query=samsung+notes) from the Microsoft Store, sign in and
   let it sync.
2. Download this repository (**Code → Download ZIP**), unzip it somewhere permanent and double-click **`install.bat`**.
   If Windows shows a warning, choose **More info → Run anyway**.
3. Restart Claude Desktop, or open a new Claude Code session, and ask: *"Show my Samsung Notes folders."*

The installer adds Python if it is missing, and registers the server with Claude Desktop and Claude Code.

### Claude Desktop extension

Download `samsung-notes-mcp.mcpb` from the [latest release](https://github.com/kraewon7422/samsung-notes-mcp/releases/latest)
and open it with Claude Desktop. On macOS and Linux, choose the folder with your exported notes when asked.

### Claude Code

With [uv](https://docs.astral.sh/uv/) installed:

```sh
claude mcp add --scope user samsung-notes -- uvx --from git+https://github.com/kraewon7422/samsung-notes-mcp samsung-notes-mcp
```

Or as a plugin, which also teaches Claude how to work with the notes:

```
/plugin marketplace add kraewon7422/samsung-notes-mcp
/plugin install samsung-notes@samsung-notes-mcp
```

### Any other MCP client

It is a standard stdio server:

```json
{
  "mcpServers": {
    "samsung-notes": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/kraewon7422/samsung-notes-mcp", "samsung-notes-mcp"]
    }
  }
}
```

### macOS and Linux

There is no Samsung Notes app to read from, so export your notes first: in Samsung Notes select them, tap **Share** or
**Save as file**, and choose the **Samsung Notes file (`.sdocx`)** type. Put them in one folder (subfolders become note
folders) and tell the server where it is, with `--notes-folder /path/to/notes` after `samsung-notes-mcp` in the commands
above, or with the environment variable `SAMSUNG_NOTES_FOLDER`. On Windows the same option adds a folder next to the
app's own notes. On Linux, install `fonts-noto-cjk` for typed Korean, Chinese and Japanese text.

To see whether everything works, run `samsung-notes-mcp check` (after `uvx --from git+…` if you use uvx). If you used
`install.bat`, open a terminal in that folder and run `.venv\Scripts\python.exe server.py check`. The other commands on this
page work the same way.

## What you can ask

| Goal | Try saying |
|---|---|
| Find | "Which of my notes mention photosynthesis?" |
| Read handwriting | "Read page 3 of my lecture note" · "Check my practice problems on page 2" |
| Make it searchable | "Read all pages of my chemistry note and save the text" |
| Study | "Make flashcards from my history notes" |
| Back up | "Export my Math folder as PDF and sdocx, then verify it" |

## Tools

| Tool | What it does |
|---|---|
| `samsung_notes_overview` | Number of notes, folders, saved handwriting, and setup problems |
| `samsung_notes_search` | Titles, typed text, PDF text and saved handwriting, with page numbers |
| `samsung_notes_list_folders`, `_list_notes`, `_recent` | Browse |
| `samsung_notes_read_note`, `_read_pages` | All known text of a note or page range, and which handwriting is still unread |
| `samsung_notes_get_page` | A page as an image, whole or zoomed into a region |
| `samsung_notes_save_page_text` | Stores what was read on a handwritten page |
| `samsung_notes_list_pages`, `_get_thumbnail` | Page list; small preview of the first page |
| `samsung_notes_list_note_images`, `_get_page_image` | Photos and pictures inside a note, without the ink |
| `samsung_notes_list_recordings` | Voice recordings with their length (not transcribed) |
| `samsung_notes_export`, `_verify_export` | Copies on disk, and the check that they are intact |

Every tool is marked read-only except `save_page_text` and `export`, which write only to this server's data folder and
to the export folder. Existing exports are never overwritten.

The command line does the long jobs: `samsung-notes-mcp export --format sdocx,pdf` copies the whole library and
`samsung-notes-mcp verify` checks the copies.

## How good is it?

**Accuracy.** `tests/fidelity.py` compares drawn pages with the PDFs that Samsung Notes itself exported, for the 16
reference pages of the public [SDOCX Compatibility Corpus](https://huggingface.co/datasets/twangodev/sdocx-compatibility).
A pixel counts only if the other image has ink within one pixel.

| | All 16 pages | Two handwriting pages |
|---|---|---|
| This server | 0.985 | 0.994, 0.993 |
| The `sdocx` library by itself | 0.983 | 0.965, 0.980 |

Most of the credit belongs to [sdocx](https://github.com/twangodev/sdocx), which decodes the format. This server adds its
own pens, the PDFs behind the ink, Korean, Japanese, Chinese and emoji fonts, and correct text sizes for older notes. CI
fails if the average drops below 0.95.

**Speed.** In two random samples of a real library, 64 notes in all, the first look at a page took about 1 second for
half of the notes and under 3 seconds for nine in ten. The slowest took 21 seconds. Later looks took about 0.4 seconds.
Notes with a very large amount of ink can take longer. Measured on one Windows laptop.

## Compared with similar projects

As their READMEs describe them on 2 January 2027. A dash means the README doesn't mention it.

| | This project | [Inkport](https://github.com/Mhemd139/Samsung_Notes) | [samsung-notes-exporter](https://github.com/anymeofu/samsung-notes-exporter) |
|---|---|---|---|
| For AI assistants (MCP) | 16 tools | 6 tools | Inkport's, included |
| Search in handwriting | Yes, once a page has been read | No: typed text and titles | – |
| Assistant can zoom, with strokes redrawn | Yes | – | – |
| PDF export | Searchable | Pages as images | Yes |
| `.sdocx` backup, verified by checksum | Yes | – | Yes |
| macOS and Linux | From exported `.sdocx` files | From exported `.sdocx` files | Mac, with Windows in Parallels |
| **Viewer in the browser** | **No** | **Yes, on phones too** | **Yes, local** |
| **Signed release bundles** | **No** | **Yes** | – |
| **Interface languages** | **English** | **21** | – |
| Licence | MIT | GPL-3.0 | GPL-3.0 |

If you want to read your notes yourself in a browser, take one of the other two. There is also a
[Node.js port](https://github.com/SimoneFaricelli/samsung-notes-mcp) of this server (GPL-3.0, Windows).

## Privacy

- Notes are read on your computer. The server itself sends them nowhere. What the assistant asks for goes to the
  assistant you use, under its terms.
- The first start downloads the handwriting renderer (about 2 MB) from npm and checks its checksum. After that the
  server makes no connections of its own.
- Saved handwriting text, page cache and settings are in `%LOCALAPPDATA%\samsung-notes-mcp` (Windows),
  `~/Library/Application Support/samsung-notes-mcp` (macOS) or `~/.local/share/samsung-notes-mcp` (Linux). Delete the
  folder to remove everything. Exports go to `Documents/Samsung Notes Export`.

## Settings

| Environment variable | Meaning |
|---|---|
| `SAMSUNG_NOTES_FOLDER` | Folder of exported `.sdocx` files |
| `SAMSUNG_NOTES_EXPORT_DIR` | Where exports are saved |
| `SAMSUNG_NOTES_DATA_DIR` | Where the server keeps its own data |
| `SAMSUNG_NOTES_CACHE_MB` | Size limit of the page cache (default 1024) |

`config.json` in the data folder can hold `notes_folder`, `import_dirs` (folders of Markdown files with page texts that
are loaded automatically) and `allowed_hosts` (see below).

## Use from claude.ai on the web or a tablet

Optional, and off by default. `samsung-notes-mcp --http` serves on `127.0.0.1:8788` behind a random secret path. Put a
tunnel you control in front, for example [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) with
`tailscale funnel --bg 8788`, and add `https://<your-host>/<secret>/mcp` as a custom connector on claude.ai. The start-up
message says which file holds the secret.

> **That address is a password.** Anyone who has it can read your notes. To change it, delete the secret file, restart
> the server and add the connector again.

If requests are refused with status 421, add your host name to `config.json`: `{"allowed_hosts": ["your-host"]}`.

## Limits

- Handwriting is read by the assistant's own vision. There is no OCR engine in the server, so a page has to be looked at
  once before search finds its handwriting.
- Locked notes show only their title. Unlock them in Samsung Notes first.
- Notes are as recent as the last sync of the Samsung Notes app.
- The file format is undocumented. A few notes can't be drawn (2 of 267 in a test on a real library); the error then says
  what is still available. Tape is drawn see-through on purpose, and emoji come from your system's font.

## Troubleshooting

| Problem | What to do |
|---|---|
| Claude doesn't see the tools | Restart Claude Desktop or start a new Claude Code session; check `claude mcp list` |
| New notes are missing | Open Samsung Notes once so that it syncs |
| The first page doesn't appear | Run the `check` command (see [Install](#install)). The renderer needs internet access once |
| The installer stops after installing Python | Run `install.bat` again |

Found a note that is drawn wrong? Please [open an issue](https://github.com/kraewon7422/samsung-notes-mcp/issues) with a
description or a made-up sample. Don't attach private notes.

## Development

```sh
pip install -e . pytest
pytest tests
python tests/fidelity.py tests/data
```

[`CLAUDE.md`](CLAUDE.md) explains how the code is organised and the traps we know of.

## Credits

- [@SurajBhari](https://github.com/SurajBhari) contributed the first full-page handwriting rendering, page order for
  tablet notes, voice recordings and the English translation.
- [@SimoneFaricelli](https://github.com/SimoneFaricelli) pointed out the page geometry the renderer uses.
- [sdocx](https://github.com/twangodev/sdocx) by [@twangodev](https://github.com/twangodev) decodes the format. The
  compatibility corpus (CC BY 4.0) is theirs too.

## License

[MIT](LICENSE). Dependencies are downloaded from their own registries and keep their own licences. Among them,
[`@twango/sdocx`](https://www.npmjs.com/package/@twango/sdocx) is GPL-3.0 and runs as a separate process, and
[PyMuPDF](https://pymupdf.readthedocs.io) is AGPL-3.0.

Not affiliated with Samsung or Anthropic.
