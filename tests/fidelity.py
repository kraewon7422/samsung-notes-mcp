"""Scores rendered pages against Samsung Notes' own PDF exports of the same notes.

  python tests/fidelity.py CORPUS_FOLDER [--images OUT]

CORPUS_FOLDER: a copy of https://huggingface.co/datasets/twangodev/sdocx-compatibility (CC BY 4.0).
Score: F1 of inked pixels at 1000 px page width, where a pixel counts as matched when the
other image has ink within 1 px. 1.000 means everything is drawn, and in the right place.
"""

import io
import os
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter

WIDTH, NEAR = 1000, 3  # NEAR: filter size for +-1 px


def ink(image: Image.Image) -> Image.Image:
    """White where the page differs from its paper colour."""
    image = image.convert("RGB")
    paper = max(image.getcolors(image.width * image.height))[1]
    red, green, blue = ImageChops.difference(image, Image.new("RGB", image.size, paper)).split()
    diff = ImageChops.lighter(ImageChops.lighter(red, green), blue)  # any colour counts, pale yellow too
    return diff.point(lambda v: 255 if v > 24 else 0)


def count(mask: Image.Image) -> int:
    return mask.histogram()[255]


def score(ours: Image.Image, theirs: Image.Image) -> float:
    a, b = ink(ours), ink(theirs)
    if not count(a) and not count(b):
        return 1.0
    near_a, near_b = (m.filter(ImageFilter.MaxFilter(NEAR)) for m in (a, b))
    precision = count(ImageChops.darker(a, near_b)) / max(1, count(a))
    recall = count(ImageChops.darker(b, near_a)) / max(1, count(b))
    return 2 * precision * recall / max(1e-9, precision + recall)


def main() -> None:
    corpus = Path(sys.argv[1]).resolve()
    images = Path(sys.argv[sys.argv.index("--images") + 1]) if "--images" in sys.argv else None
    least = float(sys.argv[sys.argv.index("--least") + 1]) if "--least" in sys.argv else 0
    os.environ.setdefault("SAMSUNG_NOTES_DATA_DIR", tempfile.mkdtemp())
    os.environ["SAMSUNG_NOTES_FOLDER"] = str(corpus)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import pymupdf

    from samsung_notes_mcp import render, sources

    scores = []
    for note in sources.FolderSource(corpus).notes():
        if not note.path.with_suffix(".pdf").exists():
            continue
        opened = render.open_note(note)
        with pymupdf.open(note.path.with_suffix(".pdf")) as reference:
            for i in range(min(len(opened.pages), len(reference))):
                drawn = render.draw_page(opened, i, WIDTH)
                ours = Image.open(io.BytesIO(drawn.data)).convert("RGB")
                sheet = reference[i]
                pix = sheet.get_pixmap(matrix=pymupdf.Matrix(ours.width / sheet.rect.width, ours.height / sheet.rect.height))
                theirs = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).resize(ours.size)
                value = score(ours, theirs)
                scores.append(value)
                print(f"{value:.3f}  {note.title} page {i}  {opened.pages[i]['width']}x{opened.pages[i]['height']}"
                      f"  ref {len(reference)} pages, ours {len(opened.pages)}")
                if images:
                    images.mkdir(exist_ok=True)
                    both = Image.new("RGB", (ours.width * 2 + 10, ours.height), "red")
                    both.paste(ours, (0, 0))
                    both.paste(theirs, (ours.width + 10, 0))
                    both.save(images / f"{note.title}-{i}.png")
    print(f"mean {sum(scores) / len(scores):.3f} over {len(scores)} pages")
    if sum(scores) / len(scores) < least:
        sys.exit(f"below {least}")


if __name__ == "__main__":
    main()
