// Eine einzelne Wolke nach pixelfx fx/weather/clouds.js (patch-gg/pixelfx @5294518, MIT) für vendor/anim.js
// (Nutzerwunsch 2026-12-01, Anime). Übernommen ist nur cloud(): Ballenreihe auf flachem Bauch, Töne von hellem Rand
// zum dunklen Bauch, Bayer an den Stufen. Weg sind Mond, Mondlicht, Werden/Vergehen und das Treiben (macht anim.js);
// die Ballen atmen weiter. Palette (8 Töne, dunkel -> hell) als Tageshimmel.
// The banded volumes are adapted from Sprite Fusion's open-source fog (https://www.spritefusion.com/pixel-art-vfx/fog),
// MIT License, Copyright (c) 2026 Hugo Duprez.
import { fit, rand, TAU } from "pixelfx";
import { clip, box, bayer } from "pixelfx/fx/weather/_lib";

export const meta = {
  name: "Wolke",
  size: [120, 64],
  origin: [60, 50],
  duration: 12,
  loop: true,
  fps: 30,
  options: {
    palette: ["#8ea3d6", "#b4c3ea", "#d3ddf5", "#e9eefa", "#f6f8fd", "#fdfdff", "#ffffff", "#ffffff"],
    tone: [1, 2, 4, 6],   // Bauch, Körper, oben, Rand
    seed: 7,
  },
};

const D = meta.duration;

export function draw(p, t, o) {
  const q = clip(p, meta), C = fit(o.palette, 8), T = o.tone, R = (k) => rand(o.seed, k);
  const w = 60 + R(3) * 18, H = 12 + R(6) * 6, x0 = 0, base = 0;
  // a row of puffs along the base, and a tier of bigger ones heaped in the middle
  const n = 4 + Math.floor(R(7) * 4), puffs = [];
  for (let k = 0; k < n; k++) {
    const f = (k + 0.5) / n, r = H * (0.5 + 0.35 * Math.sin(Math.PI * f)) * (0.75 + 0.5 * R(10 + k)) * (1 + 0.06 * Math.sin((TAU * t) / D + k));
    puffs.push([x0 + w * (f - 0.5) + (R(20 + k) - 0.5) * 6, base - r * 0.3 - R(30 + k) * H * 0.15, r]);
  }
  for (let k = 0; k < 1 + Math.floor(R(8) * 3); k++) {
    const f = 0.3 + R(40 + k) * 0.4, r = H * (0.75 + 0.35 * R(50 + k)) * (1 + 0.05 * Math.sin((TAU * t) / D + k * 2));
    puffs.push([x0 + w * (f - 0.5), base - H * 0.55 - r * 0.2, r]);
  }
  const x1 = x0 - w / 2 - H, x2 = x0 + w / 2 + H, B = box(meta), s = o.seed;
  for (let x = Math.max(B.x0, Math.floor(x1)); x <= Math.min(B.x1 - 1, Math.ceil(x2)); x++) {
    const cx = x + 0.5;
    let top = Infinity, top2 = Infinity;
    for (const [px, py, r] of puffs) {
      const dx = cx - px;
      if (dx * dx >= r * r) continue;
      const y = py - Math.sqrt(r * r - dx * dx);
      if (y < top) (top2 = top), (top = y);
      else if (y < top2) top2 = y;
    }
    if (top === Infinity) continue;
    // a belly that's nearly flat, lifting at the ends and rippling a little
    const end = Math.min(cx - x1, x2 - cx) / H, bot = base + 1.5 + Math.sin(cx * 0.21 + s) * 0.8 - (end < 1 ? (1 - end) * 4 : 0);
    if (bot <= top) continue;
    const h = bot - top, inner = top2 - top > 2.5 && top2 < bot - 2 ? Math.floor(top2) : -999;
    for (let y = Math.max(B.y0, Math.floor(top)); y < Math.min(B.y1, bot); y++) {
      const d = y + 0.5 - top, v = d / h, th = bayer(x, y) * 0.12;
      let c = d < 1 ? T[3] : v < 0.25 + th ? T[2] : v < 0.62 + th ? T[1] : T[0];
      if (y === inner) c = Math.max(c, T[2]);   // the top of a lower puff shows inside the body as a lit line
      if (bot - y - 0.5 < 1 && v > 0.5) c = Math.max(0, T[0] - 1);
      q.px(x, y, C[c]);
    }
  }
}
