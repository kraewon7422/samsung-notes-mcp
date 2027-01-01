// Reads Samsung Notes files with @twango/sdocx (GPL-3.0; runs as a separate program).
//   node render.mjs <sdocx package folder> <jobs.json>
// jobs.json: [{ id, file, meta?: path, svgs?: [{page, mode, out}], budget_ms? }]
// Prints one JSON line per finished step, so a slow job still delivers what it managed to do.
import { existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

const [library, jobsFile] = process.argv.slice(2);
const sdocx = await import(pathToFileURL(join(library, "sdocx.js")));
sdocx.initSync({ module: readFileSync(join(library, "sdocx_bg.wasm")) });

const say = (o) => process.stdout.write(JSON.stringify(o) + "\n");
const save = (path, data) => {
  const tmp = `${path}.${process.pid}.tmp`;
  writeFileSync(tmp, data);
  renameSync(tmp, path);
};

/** Move embedded fonts (megabytes each) into files shared by all pages; names are content hashes. */
function takeFonts(svg, folder) {
  return svg.replace(/@font-face\{font-family:"(sdocx-face-[0-9a-f]+)"[^}]*?;base64,([^"]+)"[^}]*\}/g, (_, name, data) => {
    const file = join(folder, name);
    if (!existsSync(file)) save(file, Buffer.from(data, "base64"));
    return "";
  });
}

const ENTITIES = { lt: "<", gt: ">", quot: '"', apos: "'", amp: "&" };
const decode = (s) =>
  s.replace(/&(#x[0-9a-f]+|#\d+|\w+);/gi, (all, e) => {
    if (e[0] !== "#") return ENTITIES[e] ?? all;
    const n = e[1] === "x" || e[1] === "X" ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
    return n > 0 && n <= 0x10ffff ? String.fromCodePoint(n) : all;
  });

/** Typed text of a drawn page (body, text boxes, tables), top to bottom. */
function textOf(svg) {
  const lines = [];
  for (const m of svg.matchAll(/<text\b([^>]*)>([\s\S]*?)<\/text>/g)) {
    const at = (name) => Number(new RegExp(`\\s${name}="(-?[\\d.]+)`).exec(m[1])?.[1] ?? 0);
    const text = decode(m[2].replace(/<[^>]*>/g, "")).replace(/\uFFFC/g, "");
    if (text.trim()) lines.push({ x: at("x"), y: at("y"), text });
  }
  return lines.map((l) => l.text).join("\n");
}

// Pens the library has no SVG drawing for come out as one <line> per sample with the width
// size x pressure, far thinner than Samsung draws them. They are redrawn here from the samples.
const OWN_PENS = {
  InkPen2: (s) => ({ width: s.pen_width }),
  Pencil2: (s) => ({ width: s.pen_width * 0.8, opacity: 0.6 }),
  Marker3: (s) => ({ width: s.pen_width, opacity: alpha(s) || 0.45 }),
  // Tape is see-through on purpose: whatever the writer covered stays readable.
  TapePen: (s) => ({ width: s.pen_width, opacity: 0.45, color: alpha(s) ? null : "#a9d8ea", flat: true }),
};
const alpha = (s) => ((s.rendering?.style?.color_argb ?? 0) >>> 24) / 255;
const penOf = (s) => (s.rendering?.pen_name ?? "").split(".").pop();

/**
 * What fixPens needs of a page, without the millions of small objects of the full inspection: the
 * library grows its memory in small steps, and at each step Node re-scans everything still held.
 */
const pensOf = (objects) =>
  objects
    .map((o) => o.content?.Stroke)
    .filter((s) => s?.points?.length && OWN_PENS[penOf(s)])
    .map((s) => ({
      own: OWN_PENS[penOf(s)](s),
      line: s.rendering?.style?.line_type_raw,
      xy: Float32Array.from(s.points.flatMap((p) => [p.x, p.y])),
    }));

/**
 * The library draws the calligraphy pen as tens of thousands of gradient triangles per stroke, too much
 * for a page full of writing. Here it is one shape: a flat nib at 45 degrees swept along the stroke.
 */
function sweepNib({ xy, width, color }) {
  const n = width * 0.42;
  let d = "";
  for (let k = 2; k < xy.length; k += 2) {
    const [ax, ay, bx, by] = xy.subarray(k - 2, k + 2);
    if (ax === bx && ay === by && xy.length > 4) continue;
    const corners = [[ax - n, ay + n], [bx - n, by + n], [bx + n, by - n], [ax + n, ay - n]];
    // All pieces turn the same way, so that overlaps fill up instead of cancelling out.
    if ((bx - ax) * n + (by - ay) * n > 0) corners.reverse();
    d += "M" + corners.map((c) => c.map((v) => v.toFixed(2)).join(" ")).join("L") + "Z";
  }
  return `<path d="${d}" fill="${color}" stroke="${color}" stroke-width="${(width * 0.12).toFixed(2)}" stroke-linejoin="round"/>`;
}

function sweepNibs(svg, nibs) {
  const open = /<g filter="url\(#sdocx-def-\d+\)" opacity="1">/g;
  const groups = [];
  for (let m; (m = open.exec(svg)); ) {
    const tag = /<g\b[^>]*?(\/?)>|<\/g>/g;
    tag.lastIndex = m.index;
    let depth = 0;
    let end = 0;
    for (let t; !end && (t = tag.exec(svg)); ) {
      if (t[0] === "</g>") depth--;
      else if (!t[1]) depth++;
      if (!depth) end = tag.lastIndex;
    }
    if (!end) return svg;
    if (svg.slice(m.index, end).includes("mix-blend-mode:lighten")) groups.push([m.index, end]);
    open.lastIndex = end;
  }
  if (!nibs.length || groups.length !== nibs.length) return svg; // not what we know: keep the library's drawing
  const unused = new Set();
  let out = "";
  let from = 0;
  groups.forEach(([start, end], i) => {
    for (const m of svg.slice(start, end).matchAll(/url\(#([\w-]+)\)/g)) unused.add(m[1]);
    out += svg.slice(from, start) + sweepNib(nibs[i]);
    from = end;
  });
  return (out + svg.slice(from)).replace(/<linearGradient\b[^>]*?id="([\w-]+)"[^>]*>.*?<\/linearGradient>/gs, (all, id) => (unused.has(id) ? "" : all));
}

const nibsOf = (objects) =>
  objects
    .map((o) => o.content?.Stroke)
    .filter((s) => s?.points?.length > 1 && penOf(s) === "ObliquePen" && s.rendering?.metadata?.visible !== false)
    .map((s) => ({
      width: s.pen_width,
      color: `#${((s.rendering?.style?.color_argb ?? 0) & 0xffffff).toString(16).padStart(6, "0")}`,
      xy: Float32Array.from(s.points.flatMap((p) => [p.x, p.y])),
    }));

function fixPens(svg, strokes) {
  if (!strokes.length) return svg;
  const at = (line, name) => {
    const i = line.indexOf(` ${name}="`) + name.length + 3;
    return Number(line.slice(i, line.indexOf('"', i)));
  };
  const near = (a, b) => Math.abs(a - b) < 0.02;
  // Start points -> strokes, in cells of 0.1 so that the library's rounding doesn't matter.
  const cell = (x, y) => `${Math.round(x * 10)},${Math.round(y * 10)}`;
  const starts = new Map();
  strokes.forEach((s, j) => {
    // The first samples can coincide, so the first drawn line may start a little later.
    for (let k = 0; k < Math.min(8, s.xy.length); k += 2) {
      const key = cell(s.xy[k], s.xy[k + 1]);
      if (!starts.has(key)) starts.set(key, []);
      starts.get(key).push([j, { x: s.xy[k], y: s.xy[k + 1] }]);
    }
  });
  const strokeAt = (x, y, from) => {
    let best = -1;
    for (const dx of [-0.05, 0.05])
      for (const dy of [-0.05, 0.05])
        for (const [j, p] of starts.get(cell(x + dx, y + dy)) ?? [])
          if (j >= from && (best < 0 || j < best) && near(p.x, x) && near(p.y, y)) best = j;
    return best;
  };
  let next = 0; // strokes are drawn in order
  return svg.replace(/(?:<line [^>]*>\s*)+/g, (run) => {
    const lines = run.match(/<line [^>]*>/g);
    let out = "";
    for (let i = 0; i < lines.length; ) {
      const x = at(lines[i], "x1");
      const y = at(lines[i], "y1");
      const found = strokeAt(x, y, next);
      if (found < 0) {
        out += lines[i++];
        continue;
      }
      const s = strokes[found];
      const { own, xy } = s;
      const color = own.color ?? /stroke="([^"]+)"/.exec(lines[i])[1];
      // Skip the lines this stroke produced: each starts where the one before ended.
      let n = i + 1;
      while (n < lines.length && near(at(lines[n], "x1"), at(lines[n - 1], "x2")) && near(at(lines[n], "y1"), at(lines[n - 1], "y2"))) n++;
      const w = own.width;
      // Dashes and dots measured on Samsung's own export, in pen widths.
      const dash = { 1: [2.5 * w, 2.6 * w], 2: [0.01, 2 * w] }[s.line];
      let d = "";
      let last = "";
      for (let k = 0; k < xy.length; k += 2) {
        // Small hooks at the ends of a stroke would become big flares at tape width.
        const inner = k > 0 && k < xy.length - 2;
        if (own.flat && inner && Math.hypot(xy[k] - xy[0], xy[k + 1] - xy[1]) <= w / 2) continue;
        const point = `${xy[k].toFixed(2)} ${xy[k + 1].toFixed(2)}`;
        if (point !== last) d += (d ? "L" : "M") + point;
        last = point;
      }
      if (!d.includes("L")) d += `L${last}`;
      out +=
        `<path fill="none" stroke="${color}" stroke-width="${own.width.toFixed(2)}" stroke-linejoin="round" ` +
        `stroke-linecap="${own.flat ? "butt" : "round"}"${own.opacity ? ` stroke-opacity="${own.opacity.toFixed(2)}"` : ""}${dash ? ` stroke-dasharray="${dash.map((v) => v.toFixed(2)).join(" ")}"` : ""} d="${d}"/>`;
      next = found + 1;
      i = n;
    }
    return out;
  });
}

function describe(doc, info) {
  const visible = info.layout.pages;
  const meta = info.document.metadata;
  return {
    title: meta.note_title?.text ?? "",
    created_ms: meta.created_ms ?? 0,
    modified_ms: meta.modified_ms ?? 0,
    dark: Boolean(meta.dark_mode_compatibility),
    text: (meta.note_text?.text ?? "").replace(/\uFFFC/g, ""),
    pages: visible.map((entry) => {
      const page = entry.page;
      const objects = info.document.pages[entry.source_page_index]?.objects ?? [];
      // Tablet strokes can lie outside the declared page size; measure what is really there.
      let right = page.content_bbox?.x_max ?? 0;
      let bottom = page.content_bbox?.y_max ?? 0;
      let pen = 0;
      let highlighter = 0;
      for (const object of objects) {
        const stroke = object.content?.Stroke;
        if (!stroke) continue;
        if (stroke.rendering?.metadata?.visible === false) continue;
        if (stroke.rendering?.properties?.top_layer_pen) highlighter++;
        else pen++;
        right = Math.max(right, stroke.bbox?.x_max ?? 0);
        bottom = Math.max(bottom, stroke.bbox?.y_max ?? 0);
      }
      return {
        uuid: page.uuid,
        width: page.width,
        height: page.height,
        right,
        bottom,
        pen_strokes: pen,
        highlighter_strokes: highlighter,
        objects: objects.length,
        body: [entry.body_text?.source_range?.start ?? 0, entry.body_text?.source_range?.end ?? 0],
        pdf: (page.background?.pdf_paper ?? []).map((p) => ({
          media_id: p.media_id,
          page: p.page_index,
          rect: p.rectangle?.Integer ?? p.rectangle?.Float ?? Object.values(p.rectangle ?? {})[0] ?? null,
        })),
      };
    }),
  };
}

for (const job of JSON.parse(readFileSync(jobsFile, "utf8"))) {
  const started = Date.now();
  let doc;
  try {
    doc = new sdocx.DocumentSession(new Uint8Array(readFileSync(job.file)));
    let info = doc.inspection();
    // Extra fonts only for text the library has no font for. With them it sets italics in a separate italic
    // font, whereas Samsung Notes slants the normal one, as the library does by itself.
    const written = (info.document.metadata.note_text?.text ?? "") + JSON.stringify(
      info.document.pages.flatMap((p) => p.objects.filter((o) => !o.content?.Stroke).map((o) => o.content)),
    );
    const needed = /[^\u0000-\u052F\u1E00-\u214F\uFFFC\uFFFD]/.test(written);
    for (const font of needed ? job.fonts ?? [] : []) {
      try {
        doc.add_pdf_font(new Uint8Array(readFileSync(font)));
      } catch {
        // a font the library can't use; text then falls back to its own
      }
    }
    if (job.meta) {
      save(job.meta, JSON.stringify(describe(doc, info)));
      say({ id: job.id, meta: true });
    }
    const pens = new Map();
    for (const { page } of job.svgs ?? []) {
      const objects = info.document.pages[info.layout.pages[page]?.source_page_index]?.objects ?? [];
      pens.set(page, [pensOf(objects), nibsOf(objects)]);
    }
    info = null;
    for (const [i, { page, mode, out }] of (job.svgs ?? []).entries()) {
      // The first page is the one being asked for; the rest are drawn ahead while time allows.
      if (i > 0 && Date.now() - started > (job.budget_ms ?? 0)) break;
      if (page >= doc.page_count) continue;
      const [strokes, nibs] = pens.get(page);
      const svg = fixPens(sweepNibs(takeFonts(doc.render_svg(page, mode), job.font_folder), nibs), strokes);
      save(out, gzipSync(svg, { level: 1 }));
      say({ id: job.id, page, mode, text: textOf(svg) });
    }
    say({ id: job.id, done: true });
  } catch (e) {
    say({ id: job.id, error: String(e?.message ?? e).slice(0, 300) });
  } finally {
    doc?.free();
  }
}
