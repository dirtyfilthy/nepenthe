// Draws amo-icon.png, the icon on the store listing, from icons/icon.svg.
// addons.mozilla.org takes the listing's icon as a PNG and doesn't use the SVG in
// the extension, so without this the listing shows the default puzzle piece.
//
//   node tools/build-icon.mjs
//
// This isn't an SVG renderer. It knows the icon's shape: one rounded square with
// round holes cut out of it. It reads the sizes and the colour from the SVG and
// stops if the SVG has anything else in it.
import { readFileSync, writeFileSync } from "node:fs";
import { deflateSync, crc32 } from "node:zlib";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SIZE = 128; // the largest size the store keeps
const SAMPLES = 8; // per pixel, each way, for smooth edges

const attrs = (tag) => Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(([, k, v]) => [k, v]));

// { box, tile: { x, y, width, height, rx }, holes: [{ cx, cy, r }], colour: [r, g, b] }
export function readShape(svg) {
  const tags = [...svg.matchAll(/<(\w+)\b[^>]*>/g)].map(([tag, name]) => ({ name, ...attrs(tag) }));
  const known = ["svg", "style", "mask", "g", "rect", "circle"];
  const odd = tags.find((t) => !known.includes(t.name));
  if (odd) throw new Error(`icons/icon.svg has a <${odd.name}>, which tools/build-icon.mjs can't draw`);
  const num = (o, keys) => Object.fromEntries(keys.map((k) => [k, Number(o[k])]));
  const tiles = tags.filter((t) => t.name === "rect" && t.class === "tile");
  const colour = svg.match(/\.tile\s*\{\s*fill:\s*#([0-9a-f]{6})/i);
  const box = tags.find((t) => t.name === "svg").viewBox?.split(/\s+/).map(Number);
  if (tiles.length !== 1 || !colour || !box || box[0] || box[1] || box[2] !== box[3]) {
    throw new Error("icons/icon.svg isn't the shape tools/build-icon.mjs expects: one .tile rect with a hex fill in a square viewBox");
  }
  return {
    box: box[2],
    tile: num(tiles[0], ["x", "y", "width", "height", "rx"]),
    holes: tags.filter((t) => t.name === "circle").map((t) => num(t, ["cx", "cy", "r"])),
    colour: [0, 2, 4].map((i) => parseInt(colour[1].slice(i, i + 2), 16)),
  };
}

function inside({ tile, holes }, x, y) {
  const { x: left, y: top, width, height, rx } = tile;
  if (x < left || y < top || x > left + width || y > top + height) return false;
  // Distance past the straight part of each edge; both positive means a corner.
  const dx = Math.max(left + rx - x, x - (left + width - rx), 0);
  const dy = Math.max(top + rx - y, y - (top + height - rx), 0);
  if (dx * dx + dy * dy > rx * rx) return false;
  return !holes.some((h) => (x - h.cx) ** 2 + (y - h.cy) ** 2 < h.r * h.r);
}

function chunk(type, data) {
  const body = Buffer.concat([Buffer.from(type), data]);
  const out = Buffer.alloc(body.length + 8);
  out.writeUInt32BE(data.length, 0);
  body.copy(out, 4);
  out.writeUInt32BE(crc32(body), body.length + 4);
  return out;
}

// A PNG of the icon, size pixels square, with a transparent background and holes.
export function drawIcon(svg, size = SIZE) {
  const shape = readShape(svg);
  const rows = Buffer.alloc(size * (size * 4 + 1)); // each row starts with a filter byte of 0
  for (let py = 0; py < size; py++) {
    for (let px = 0; px < size; px++) {
      let hits = 0;
      for (let sy = 0; sy < SAMPLES; sy++) {
        for (let sx = 0; sx < SAMPLES; sx++) {
          const at = (p, s) => ((p + (s + 0.5) / SAMPLES) * shape.box) / size;
          if (inside(shape, at(px, sx), at(py, sy))) hits++;
        }
      }
      const i = py * (size * 4 + 1) + 1 + px * 4;
      rows.set([...shape.colour, Math.round((hits * 255) / SAMPLES ** 2)], i);
    }
  }
  const header = Buffer.alloc(13);
  header.writeUInt32BE(size, 0);
  header.writeUInt32BE(size, 4);
  header.set([8, 6, 0, 0, 0], 8); // 8 bits a channel, RGBA
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", header),
    chunk("IDAT", deflateSync(rows, { level: 9 })),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  writeFileSync(join(ROOT, "amo-icon.png"), drawIcon(readFileSync(join(ROOT, "icons/icon.svg"), "utf8")));
  console.log("amo-icon.png");
}
