#!/usr/bin/env python3
"""Übersicht der Sprite-Bilder für docs/sprites.md (Nutzerwunsch 2026-11-29): POI-Symbole, Muster, Figuren und
Grimdark-Siegel als Kontaktbögen in docs/sprites/. Zeichnet dieselben Quellen wie poi_sprite() in make-tiles.py.

    tools/gen_sprite_docs.py      ->  docs/sprites/{poi,muster,figuren,siegel}.png (~20 s)
"""
import importlib.util, re, subprocess, sys, tempfile, tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("mt", ROOT / "make-tiles.py")
mt = importlib.util.module_from_spec(spec)
sys.argv[1:] = []
spec.loader.exec_module(mt)
OUT = ROOT / "docs" / "sprites"
strip = lambda t: re.sub(r"<!--.*?-->|^\s*<\?xml[^>]*>|^\s*<svg[^>]*>|</svg>\s*$", "", t.strip(), flags=re.S | re.M)
text = lambda x, y, s, size=11, c="#333": (f'<text x="{x}" y="{y}" font-family="sans-serif" font-size="{size}" '
                                           f'text-anchor="middle" fill="{c}">{s}</text>')


def sheet(name, cells, cw, ch, cols, bg="#f4f4f2"):
    """cells: Liste von SVG-Schnipseln im Raster cw×ch, mit translate an ihren Platz gesetzt, per Inkscape als PNG."""
    rows = -(-len(cells) // cols)
    body = "".join(f'<g transform="translate({k % cols * cw},{k // cols * ch})">{c}</g>' for k, c in enumerate(cells))
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{cols * cw}" height="{rows * ch}">'
           f'<rect width="100%" height="100%" fill="{bg}"/>{body}</svg>')
    with tempfile.NamedTemporaryFile("w", suffix=".svg") as f:
        f.write(svg)
        f.flush()
        png = OUT / f"{name}.png"
        subprocess.run(["inkscape", "--export-type=png", f"--export-filename={png}", f.name], capture_output=True, check=True)
    subprocess.run(["pngquant", "64", "--force", "--strip", "--ext", ".png", str(png)], check=True)
    print(png.relative_to(ROOT), len(cells))


def poi():
    cells = []
    for key, icon in tomllib.loads((ROOT / "style" / "icons.toml").read_text()).items():
        f = ROOT / "vendor" / "phosphor" / "regular" / f"{icon}.svg"
        extra = not f.exists()
        f = ROOT / "vendor" / "phosphor-extra" / f"{icon}.svg" if extra else f
        cells.append(f'<circle cx="60" cy="30" r="22" fill="#e2e6ea" stroke="#9aa5b0"/>'
                     f'<g transform="translate(46,16) scale({28 / 256})" fill="#25303a" color="#25303a">{strip(f.read_text())}</g>'
                     + text(60, 68, key) + text(60, 81, icon + (" *" if extra else ""), 10, "#c0392b" if extra else "#888"))
    sheet("poi", cells, 120, 92, 8)


def muster():
    uses = {}
    for st in sorted((ROOT / "styles").glob("*.toml")):
        for pn, s in tomllib.loads(st.read_text()).get("patterns", {}).items():
            if st.stem not in uses.setdefault(s["symbol"], (s, []))[1]:
                uses[s["symbol"]][1].append(st.stem)
    cells = []
    for i, (sym, (s, styles)) in enumerate(sorted(uses.items())):
        body = strip((ROOT / "vendor" / "patterns" / f"{sym}.svg").read_text()).replace("FILL", s.get("fill", "none"))
        cells.append(f'<defs><pattern id="p{i}" width="32" height="32" patternUnits="userSpaceOnUse" '
                     f'patternTransform="translate(28,8) scale(2)"><rect width="32" height="32" fill="{s["bg"]}"/>'
                     f'<g color="{s["color"]}">{body}</g></pattern></defs>'
                     f'<rect x="28" y="8" width="128" height="128" fill="url(#p{i})" stroke="#bbb"/>'
                     + text(92, 154, sym, 12) + text(92, 168, ", ".join(styles[:2]) + (" …" if len(styles) > 2 else ""), 10, "#888"))
    sheet("muster", cells, 184, 180, 6)


def figuren():
    cells = []
    for d in sorted(p for p in (ROOT / "vendor" / "figures").iterdir() if p.is_dir()):
        poses = sorted(d.glob("*.svg"))
        f = next((p for p in poses if p.stem in ("steht", "sitzt")), poses[0])
        body = strip(f.read_text())
        cells.append(f'<g transform="translate(33,4) scale(1.0)" stroke-linejoin="round" stroke-linecap="round">'
                     f'<g stroke="#fff" color="#fff" stroke-width="5">{body}</g>'
                     f'<g stroke="#2a2420" color="#2a2420" stroke-width="1.4">{body}</g></g>'
                     + text(65, 82, d.name, 10) + text(65, 94, f"{len(poses)} Posen", 9, "#888"))
    sheet("figuren", cells, 130, 102, 9, "#d9d4c8")


def siegel():
    badge = tomllib.loads((ROOT / "styles" / "grimdark.toml").read_text())["poi_badge"]
    cells = []
    for key, icon in (("cafe", "coffee"), ("town_hall", "bank"), ("place_of_worship", "church")):
        body = strip((ROOT / "vendor" / "phosphor" / "light" / f"{icon}.svg").read_text())
        for v in range(badge.get("variants", 10)):
            cells.append(f'<g transform="scale(3)">{mt.seal_svg(16, 12, 21, 1, badge, body, f"{key}-{v}")}</g>'
                         + text(42, 112, f"{key} {v}", 9, "#a9b7c1"))
    sheet("siegel", cells, 96, 122, 10, "#0d1216")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for f in (poi, muster, figuren, siegel):
        f()
