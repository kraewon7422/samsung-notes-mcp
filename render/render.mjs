// Renders a Samsung Notes .sdocx with @twango/sdocx (GPL-3.0, run as a
// separate program by server.py).
//   node render.mjs <note.sdocx>                 -> {"page_count": N}
//   node render.mjs <note.sdocx> <page> <out.svg> -> also writes that page as
//                                                   SVG (skipped if out of range)
import { readFileSync, writeFileSync } from "node:fs";
import { initSync, DocumentSession } from "@twango/sdocx";

initSync({ module: readFileSync(new URL("./node_modules/@twango/sdocx/sdocx_bg.wasm", import.meta.url)) });

const MARGIN = 16; // px of breathing room around strokes that overflow the page

/** Union bbox of every object on a page (fallback when content_bbox is missing). */
function objectsBbox(page) {
  let box = null;
  for (const o of page.objects ?? []) {
    const b = Object.values(o.content ?? {})[0]?.bbox;
    if (!b) continue;
    box = box
      ? { x_max: Math.max(box.x_max, b.x_max), y_max: Math.max(box.y_max, b.y_max) }
      : { x_max: b.x_max, y_max: b.y_max };
  }
  return box;
}

const [file, page, out] = process.argv.slice(2);
const doc = new DocumentSession(new Uint8Array(readFileSync(file)));
if (page !== undefined && Number(page) < doc.page_count) {
  const i = Number(page);
  let svg = doc.render_svg(i, "light");
  // Pages written on a tablet can use a wider canvas (e.g. 1600 px) than the
  // note's page size (1080 px); sdocx clips to the page size and loses the
  // right/bottom of the writing. Grow the viewport to cover every stroke.
  //
  // render_svg/page_count skip blank pages, so look the page up in
  // layout.pages (same visible-page index); document.pages counts blank
  // pages too and is only a fallback for older sdocx builds.
  const ins = doc.inspection();
  const p = ins.layout?.pages?.[i]?.page ?? ins.document?.pages?.[i];
  if (p?.width && p?.height) {
    const box = p.content_bbox ?? objectsBbox(ins.document?.pages?.[ins.layout?.pages?.[i]?.source_page_index ?? i] ?? p);
    const w = Math.ceil(Math.max(p.width, p.background?.width ?? 0, box ? box.x_max + MARGIN : 0));
    const h = Math.ceil(Math.max(p.height, (p.height * w) / p.width, box ? box.y_max + MARGIN : 0));
    // Only touch the SVG when something actually sticks out of the page.
    // (page sizes can be fractional, so compare against the rounded-up size)
    if (w > Math.ceil(p.width) || h > Math.ceil(p.height)) {
      const dims = (s) => s
        .replaceAll(`height="${p.height}"`, `height="${h}"`)
        .replaceAll(`width="${p.width}"`, `width="${w}"`);
      svg = dims(svg).replace(/viewBox="[^"]*"/, `viewBox="0 0 ${w} ${h}"`);
    }
  }
  writeFileSync(out, svg);
}
console.log(JSON.stringify({ page_count: doc.page_count }));
