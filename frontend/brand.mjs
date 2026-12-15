// Share the same source with the workbench and desktop renderer.
import { readFile } from "node:fs/promises";

const pngSignature = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);

export async function loadBrand() {
  let icon;
  try {
    icon = await readFile("frontend/favicon.ico");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    const svg = await readFile("frontend/brand.svg", "utf8");
    const [, attributes, body] = svg.match(/<svg\s([^>]+)>([\s\S]*?)<\/svg>/);
    return {
      attributes: attributes.replace(/\s*xmlns="[^"]+"/, ""),
      body: body.trim(),
      favicon: "data:image/svg+xml;base64," + Buffer.from(svg).toString("base64"),
    };
  }

  // Modern ICOs can hold multiple PNG sizes. Use the largest frame for the wordmark.
  const frames = [];
  if (icon.length >= 6 && icon.readUInt16LE(0) === 0 && icon.readUInt16LE(2) === 1) {
    const count = icon.readUInt16LE(4);
    for (let i = 0; i < count && 6 + (i + 1) * 16 <= icon.length; i += 1) {
      const entry = 6 + i * 16;
      const length = icon.readUInt32LE(entry + 8);
      const offset = icon.readUInt32LE(entry + 12);
      const frame = icon.subarray(offset, offset + length);
      if (frame.subarray(0, 8).equals(pngSignature) && frame.length === length) {
        frames.push({ frame, area: (icon[entry] || 256) * (icon[entry + 1] || 256) });
      }
    }
  }
  const png = icon.subarray(0, 8).equals(pngSignature)
    ? icon : frames.sort((a, b) => b.area - a.area)[0]?.frame;
  if (!png) throw new Error("frontend/favicon.ico needs a PNG image or a PNG frame inside an ICO");
  const image = "data:image/png;base64," + png.toString("base64");
  return {
    attributes: 'viewBox="0 0 24 24"',
    body: `<image width="24" height="24" href="${image}"/>`,
    favicon: image,
  };
}

export function withFavicon(html, favicon) {
  return html.replace(/<\/head>/i, `  <link rel="icon" href="${favicon}">\n</head>`);
}
