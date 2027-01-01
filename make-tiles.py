#!/usr/bin/env python3
"""Statische Leaflet-Kacheln für einen kleinen Bereich rendern.

Beispiel:
  ./make-tiles.py                               # styles/clear.toml, Bielefeld -> out/clear
  ./make-tiles.py --lat 52.115 --lon 8.67 --style styles/north.toml --out out/kunde-xy
  ./make-tiles.py --all --zoom 16-16 --radius 1.5 --retina   # jeder Stil × jede Schrift zum Vergleichen
"""
import argparse, fcntl, fnmatch, inspect, functools, gzip, hashlib, http.client, os, re, io, random, sqlite3, struct, tempfile, threading, json, math, shutil, subprocess, sys, time, tomllib, urllib.parse, urllib.error, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
PORT = 8089
PLANETILER = "ghcr.io/onthegomap/planetiler:0.12.0"   # fest: latest ist eine Vorabversion, 0.13-SNAPSHOT stürzte am 2027-01-01 ab (SIGILL in libdeflate)
TILESERVER = "docker.io/maptiler/tileserver-gl:latest"
NOTO = "https://github.com/openmaptiles/fonts/releases/download/v2.0/noto-sans.zip"
WORKERS = 4   # gleichzeitige Kachel-Anfragen; gemessen: mehr bremst (Rendern + WebP nutzen schon mehrere Kerne)
# Pixel-Nachbearbeitung (watercolor/halftone/stains) ist numpy und gibt die GIL frei: Threads skalieren gemessen linear
# mit den Kernen (4 Threads = 4,1× auf 4 Kernen), daher dort so viele Threads wie Kerne. ~240 MB je Kachel gleichzeitig.
# Nicht mehr als Kerne (bis 2026-11-27 mindestens 4): auf ionos (2 vCPU, 3,8 GB ohne Swap) Cyberspace 154 z16-Retina-
# Kacheln mit 2 Threads 249 s / 0,9 GB, mit 3 Threads 282 s / 1,05 GB. Überschreibbar mit der Umgebungsvariable POST_WORKERS.
CORES = os.cpu_count() or 1


def free_mb():
    """Gerade verfügbarer Arbeitsspeicher in MB (MemAvailable), None wenn unbekannt (kein Linux)."""
    try:
        return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024
    except (OSError, TypeError):
        return None


def by_memory(per_mb, reserve_mb=1000):
    """So viele gleichzeitige Arbeiter wie Kerne, aber nur so viele, wie bei per_mb MB je Arbeiter in den freien Speicher
    minus reserve_mb passen (Nutzerwunsch 2026-11-29: wenig Speicher -> kleine Pools), mindestens 1."""
    m = free_mb()
    return CORES if m is None else max(1, min(CORES, (m - reserve_mb) // per_mb))


POST_WORKERS = int(os.environ.get("POST_WORKERS") or by_memory(300))  # ~240 MB je Kachel in Arbeit, gemessen


def tile(lat, lon, z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def bbox(lat, lon, km):
    dlat = km / 111.32
    dlon = km / (111.32 * math.cos(math.radians(lat)))
    return lat - dlat, lon - dlon, lat + dlat, lon + dlon


def tiles_for(b, z, vw, vh):
    # maxBounds keeps the view inside b; if the view is bigger than b, Leaflet centres it on b.
    # So cover b, grown to at least one viewport (vw x vh px) around its centre.
    x0, y0 = tile(b[2], b[1], z)  # north-west
    x1, y1 = tile(b[0], b[3], z)  # south-east
    n = 2 ** z
    w, h = max(x1 - x0, vw / 256), max(y1 - y0, vh / 256)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    for x in range(max(0, int(cx - w / 2)), min(n - 1, int(cx + w / 2)) + 1):
        for y in range(max(0, int(cy - h / 2)), min(n - 1, int(cy + h / 2)) + 1):
            yield x, y


def run(*cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def ensure_mbtiles(area):
    """data/<area>.mbtiles aus dem Geofabrik-Auszug (Planetiler). Liegen Höhen-Dateien in data/heights/*.osm
    (lod2_heights.py aus elbym/osm-gebaeudehoehen-nrw), kommen deren height-Werte vorher in eine Kopie des Auszugs, nur
    bei Gebäuden ohne height in OSM; neuere Höhen-Dateien bauen die mbtiles neu."""
    f = DATA / f"{area}.mbtiles"
    hs = sorted((DATA / "heights").glob("*.osm"))
    if f.exists() and not (hs and max(h.stat().st_mtime for h in hs) > f.stat().st_mtime):
        return f  # ponytail: cached per area; delete data/<area>.mbtiles to refresh OSM data
    DATA.mkdir(exist_ok=True)
    pl = ["podman", "run", "--rm", "-v", f"{DATA}:/data:Z", PLANETILER, "--download", f"--area={area}"]
    osm = []
    if hs:
        src = DATA / "sources" / f"{area.replace('-', '_')}.osm.pbf"
        if not src.exists():
            run(*pl, "--only-download")
        dst = src.with_name(f"{area}-hoehen.osm.pbf")
        add_heights(src, dst, hs)
        osm = [f"--osm-path=/data/sources/{dst.name}"]
    run(*pl, *osm, f"--output=/data/{area}.mbtiles", "--force")
    return f


def add_heights(src, dst, files):
    """Kopie des OSM-Auszugs src nach dst, Wege aus den .osm-Dateien bekommen ihr height (nur wo OSM keins hat)."""
    import osmium
    from xml.etree import ElementTree as ET
    hs = {int(w.get("id")): t.get("v") for p in files for w in ET.parse(p).iter("way")
          for t in w.iter("tag") if t.get("k") == "height"}
    print(f"Gebäudehöhen: {len(hs)} aus {len(files)} Datei(en) -> {dst.name}", flush=True)
    dst.unlink(missing_ok=True)
    n = 0
    with osmium.SimpleWriter(str(dst)) as w:
        for o in osmium.FileProcessor(str(src)):
            if o.is_way() and o.id in hs and "height" not in o.tags:
                o = o.replace(tags={**{t.k: t.v for t in o.tags}, "height": hs[o.id]})
                n += 1
            w.add(o)
    print(f"Gebäudehöhen: {n} Gebäude ergänzt", flush=True)


def ensure_noto():
    # ponytail: Noto Sans fallback is 100 MB, so it is not in git; fetched once on first run
    fonts = ROOT / "style" / "fonts"
    if not (fonts / "Noto Sans Regular").exists():
        print("Lade Noto Sans (Ersatzschrift) ...", flush=True)
        zipfile.ZipFile(io.BytesIO(fetch(NOTO))).extractall(fonts)


def fetch(url, tries=3):
    """GET mit zwei Wiederholungen: auf ionos (2 Kerne) brach einmal eine Verbindung ab (RemoteDisconnected) und kostete
    den ganzen Stil. HTTP-Fehler (404 usw.) werden nicht wiederholt."""
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except (OSError, http.client.HTTPException):
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def geocode(query):
    """Ortsname -> (lat, lon) über Nominatim (OSM); erster Treffer. Eine Anfrage je Lauf, Nutzungsregeln: max. 1/s."""
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({"q": query, "format": "jsonv2", "limit": 1})
    req = urllib.request.Request(url, headers={"User-Agent": "make-tiles/1.0"})  # Nominatim verlangt einen User-Agent
    with urllib.request.urlopen(req, timeout=30) as r:
        hits = json.load(r)
    if not hits:
        sys.exit(f"--place: nichts gefunden für {query!r}")
    print(f"{query}: {hits[0]['display_name']} -> {hits[0]['lat']}, {hits[0]['lon']}", flush=True)
    return float(hits[0]["lat"]), float(hits[0]["lon"])


def font_config():
    """style/fonts.toml: Schriften, ihre Schnitte und Einstellungen."""
    return tomllib.loads((ROOT / "style" / "fonts.toml").read_text())


def fonts(groups=("sans", "serif")):
    """Schriften der Gruppen für --all (Noto Sans ist nur Ersatzschrift und steht nicht in fonts.toml)."""
    return sorted(f for f, cfg in font_config().items() if cfg.get("group", "sans") in groups)


def ensure_glyphs():
    """Fehlende Glyphen aus fonts-src/ erzeugen (style/fonts/ ist nicht im Git)."""
    dest = ROOT / "style" / "fonts"
    todo = [(font, face, spec) for font, cfg in font_config().items() for face, spec in cfg.items()
            if isinstance(spec, dict) and not (dest / f"{font} {face}").exists()]
    if not todo:
        return
    tool = shutil.which("build_pbf_glyphs") or shutil.which(str(Path.home() / ".cargo/bin/build_pbf_glyphs")) or sys.exit(
        "build_pbf_glyphs fehlt: cargo install build_pbf_glyphs (siehe requirements.txt)")
    with tempfile.TemporaryDirectory() as tmp:
        for font, face, spec in todo:
            src = ROOT / "fonts-src" / spec["file"]
            # Dateiname = Ordnername der Glyphen, z. B. "Literata Bold"
            out = Path(tmp) / f"{font} {face}{src.suffix}"
            axes = [f"{k}={v}" for k, v in spec.items() if k != "file"]
            if axes:
                run(sys.executable, "-m", "fontTools.varLib.instancer", str(src), *axes, "-o", str(out))
            else:
                shutil.copy(src, out)
        run(tool, tmp, str(dest))


def build_style(toml_path, font=None, center=None, pixel=False, figs_at=None):
    """styles/<name>.toml + style/base.json (OSM Bright) -> fertiger Stil, Titel, Namensnennung.
    center (lat, lon): Mittelpunkt für das Koordinatengitter (graticule = true im Stil).
    figs_at (mbtiles, (süd, west, nord, ost)): Daten und Ausschnitt für die Figuren (figures im Stil).
    pixel: 8-Bit-Modus (2 oder 4 = Pixelgröße), Pixelschriften dann nur in ganzen Rasterschritten; bei 4 jede Schrift
    genau ein Rasterschritt groß und Beschriftungen zwei Stufen früher, weil die Kachel zwei Stufen gröber gerendert
    wird (sonst fehlen Straßennamen und POIs)."""
    t = tomllib.loads(Path(toml_path).read_text())
    s = json.loads((ROOT / "style" / "base.json").read_text())
    font = font or t.get("font", "Noto Sans")
    # Beschriftungssprache: OSM Bright bevorzugt name_en; stattdessen name:<language> (Standard de), sonst Originalname
    lang_key = f"name:{t.get('language', 'de')}"

    def localize(expr):
        if expr == ["get", "name_en"]:
            return ["get", lang_key]
        return [localize(e) for e in expr] if isinstance(expr, list) else expr
    fcfg = font_config().get(font, {})
    # Pixelschrift im 8-Bit-Modus: ohne scale, sonst sprängen zu viele Größen auf den doppelten Rasterschritt
    scale = t.get("text_scale", 1) * (1 if pixel and "grid" in fcfg else fcfg.get("scale", 1))
    r = lambda v: round(v * scale * 2) / 2
    for l in s["layers"]:
        lay = l.setdefault("layout", {})
        if "text-field" in lay:
            lay["text-field"] = localize(lay["text-field"])
        if "text-font" in lay:  # Basis nutzt "Noto Sans X"; Noto bleibt Ersatz für fehlende Zeichen
            lay["text-font"] = [f.replace("Noto Sans", font) for f in lay["text-font"]] + \
                ([] if font == "Noto Sans" else lay["text-font"])
            if l["id"].startswith("highway-name") and "streets" in fcfg:
                lay["text-font"][0] = lay["text-font"][0].replace("Regular", fcfg["streets"])
        size = lay.get("text-size")
        if size is not None and "shield" not in l["id"]:  # Schildtext muss ins Schild passen
            if isinstance(size, (int, float)):
                lay["text-size"] = r(size)
            elif size[0] == "interpolate":
                for i in range(4, len(size), 2):
                    size[i] = r(size[i])
        if pixel == 4 and "grid" not in fcfg and l["type"] == "symbol" and "text-field" in lay:
            # andere Schrift im 8-Bit-Modus: feste Größe in Rasterpixeln (sonst Kartengröße ×4); dither_tiles() rastert
            lay["text-size"] = PIXEL_TEXT
            l.setdefault("paint", {})["text-halo-blur"] = 0
        if "grid" in fcfg and l["type"] == "symbol":  # Pixelschrift: Größen aufs Raster, Halo ohne Weichzeichnung
            lay["text-size"] = fcfg["grid"] if pixel == 4 else on_grid(lay.get("text-size", 16), fcfg["grid"], 1 if pixel else 2)
            l.setdefault("paint", {})["text-halo-blur"] = 0
            if lay.get("symbol-placement", "point") != "point":  # Straßennamen waagerecht: schräg passt nie ins Raster
                lay["text-rotation-alignment"] = lay["text-pitch-alignment"] = "viewport"
        if any(fnmatch.fnmatch(l["id"], g) for g in t.get("hide", [])) or pixel and "shield" in l["id"]:
            lay["visibility"] = "none"   # 8 Bit: Straßennummern zerfielen im Raster ("L 785")
        for glob, classes in t.get("hide_class", {}).items():  # einzelne Klassen (z. B. POIs) statt ganzer Ebenen
            if fnmatch.fnmatch(l["id"], glob) and "filter" in l:
                l["filter"] = ["all", l["filter"], ["!", ["in", ["get", "class"], ["literal", classes]]]]
        # [paint."muster"] / [layout."muster"]: nur Eigenschaften, die zum Ebenentyp passen
        prefixes = ("text-", "icon-", "symbol-") if l["type"] == "symbol" else (l["type"] + "-",)
        for kind in ("paint", "layout"):
            for glob, props in t.get(kind, {}).items():
                if fnmatch.fnmatch(l["id"], glob):
                    l.setdefault(kind, {}).update(   # 8 Bit mit Pixelschrift: eigene text-font (Orbitron …) nicht, sonst
                        {k: v for k, v in props.items()   # stünden Ortsnamen in einer glatten Schrift im Pixelraster; eigene text-size wäre um pixel zu groß
                         if (k.startswith(prefixes) or k == "visibility") and not (k in ("text-font", "text-size") and pixel and "grid" in fcfg)})
        if pixel:  # Stil wie auf der Zielzoomstufe auswerten, nur 1/pixel so groß gezeichnet (siehe zoom_shift)
            dz = pixel.bit_length() - 1
            for kind in ("paint", "layout"):
                for k, v in l.get(kind, {}).items():
                    if k != "text-size":
                        l[kind][k] = zoom_shift(v, dz)
            for k in ("line-width", "line-gap-width", "line-offset"):  # Breiten maßstäblich, Linien mindestens
                if k in l.get("paint", {}):                              # PIXEL_MIN_LINE, sonst reißen sie im Raster
                    l["paint"][k] = scale_out(l["paint"][k], 1 / pixel, PIXEL_MIN_LINE if k == "line-width" else 0)
            for k in ("minzoom", "maxzoom"):
                if k in l:
                    l[k] = max(0, l[k] - dz)
            # Straßenränder wären im groben Raster nur einen halben Pixel breit und zerfielen in Punkte; den Rand zieht
            # der Umriss in dither_tiles(). Leuchtränder (line-blur) bleiben.
            if l["id"].endswith("-casing") and l["type"] == "line" and not l.get("paint", {}).get("line-blur"):
                lay["visibility"] = "none"
            if l["id"] == "highway-name-major":   # z14: Straßen sind kürzer als ihr Name, entlang der Linie fiele jeder weg
                lay["symbol-placement"] = ["step", ["zoom"], "point", 11.5, "line"]   # split_labels() schiebt um +1
                lay["text-padding"] = ["step", ["zoom"], 24, 11.5, 2]   # sonst je Straßenstück ein Name
        if pixel and "grid" in fcfg and "text-halo-color" in l.get("paint", {}):  # 8 Bit: Rand hält Raster von Schrift fern
            l["paint"]["text-halo-width"] = PIXEL_HALO * 2 // pixel
    # POI-Symbole: Phosphor im Kreis, Stärke nach Schriftgruppe, Farben aus dem Stil
    p, accent = t["paint"], t.get("marker", {}).get("color", "#888888")
    fspec = t.get("figures")
    figs = fspec and {"names": fspec["names"], "ink": fspec.get("ink", accent),
                      "sticker": fspec.get("sticker", t.get("marker", {}).get("bg", "#ffffff")),
                      "size": fspec.get("size", FIG), "line": fspec.get("line", 2), "rim": fspec.get("rim", 7),
                      "poses": fspec.get("poses"), **({"feuer": fspec["feuer"]} if fspec.get("feuer") else {})}
    weight = {"mono": "bold", "pixel": "bold", "serif": "light"}.get(fcfg.get("group"), "regular")
    # dunkle Stile ohne eigene Schild-Regel: Straßenschilder in der Farbe der Straßennamen statt weiß
    sign = p.get("highway-name-*", {}).get("text-color") if t.get("mode") == "dark" and not any(
        "shield" in g for kind in ("paint", "layout") for g in t.get(kind, {})) else None
    if sign:
        next(l for l in s["layers"] if l["id"] == "highway-shield-non-us").setdefault("paint", {})["text-color"] = sign
    s["sprite"] = poi_sprite(weight, p["background"]["background-color"], accent, p["poi_*"]["text-color"],
                             t.get("mode") == "dark", t.get("patterns"), figs, t.get("poi_badge"), sign)
    if t.get("poi_badge"):  # Siegelvariante je POI aus der Feature-ID (letzte Ziffer = OSM-Typ, daher /10)
        m = ["%", ["floor", ["/", ["to-number", ["id"], 0], 10]], t["poi_badge"].get("variants", 10)]
        for l in s["layers"]:
            if l["id"].startswith("poi_") and "icon-image" in l.get("layout", {}):
                img = l["layout"]["icon-image"]
                l["layout"]["icon-image"] = ["case", [">", m, 0], ["concat", img, "-", ["to-string", m]], img]
    if "water_lines" in t:
        water_lines(s, **t["water_lines"])
    for lid, spec in t.get("outlines", {}).items():
        outline(s, lid, **spec)
    for spec in t.get("layers", []):
        add_layer(s, dict(spec))
    if t.get("floodlights") and figs_at:
        floodlights(s, figs_at[1], figs_at[0], **t["floodlights"])
    if t.get("candles") and figs_at:
        candles(s, figs_at[1], figs_at[0], **t["candles"], symbol=pixel or not t.get("anim", {}).get("candles"))
    if fspec and figs_at:
        figures(s, figs_at[1], figs_at[0], fspec["names"], fspec.get("places"), fspec.get("density", 0.45),
                fspec.get("density_rich", 0.85), fspec.get("areas", ()), fspec.get("poses"), fspec.get("feuer", ()),
                fspec.get("distinct", False))
    if t.get("old_railways") and center:
        old_railways(s, center)
    if t.get("graticule") and center:
        graticule(s, center, accent, p["background"]["background-color"], font)
    if t.get("portolan") and center:
        portolan(s, center, **t["portolan"])
    return s, f"{t.get('title', Path(toml_path).stem)} · {font}", t.get("attribution", ""), font


def zoom_shift(expr, dz):
    """--pixel: zoomabhängige Ausdrücke dz Stufen früher. Die Vorfahrkachel wird dz Stufen gröber gerendert; so sieht
    sie aus wie die Zielzoomstufe (sonst fehlen z. B. Füllungen der Nebenstraßen, Breite 0 unter z13,5)."""
    if not isinstance(expr, list):
        return expr
    expr = [zoom_shift(e, dz) for e in expr]
    if expr[:1] in (["interpolate"], ["interpolate-hcl"], ["interpolate-lab"]) and expr[2] == ["zoom"]:
        expr[3::2] = [z - dz for z in expr[3::2]]
    elif expr[:1] == ["step"] and expr[1] == ["zoom"]:
        expr[3::2] = [z - dz for z in expr[3::2]]
    return expr


def scale_out(expr, k, least=0):
    """Zahl oder Ausgaben eines interpolate/step-Ausdrucks mal k, aber mindestens least (0 bleibt 0: unsichtbar)."""
    if isinstance(expr, (int, float)):
        return max(expr * k, least) if expr else expr
    if isinstance(expr, list) and expr[:1] in (["interpolate"], ["step"]):
        first = 4 if expr[0] == "interpolate" else 2
        return expr[:first] + [scale_out(v, k, least) if i % 2 == 0 else v for i, v in enumerate(expr[first:])]
    return expr


def on_grid(size, grid, sub=1):
    """text-size auf ganze Vielfache des Pixelrasters einer Pixelschrift (grid = Geviert in px bei 1 Schriftpixel
    = 1 Bildpixel). Zoomabhängige Größen werden je ganzer Stufe ausgewertet und als step-Ausdruck geschrieben,
    damit auch zwischen den Stützstellen kein Zwischenwert entsteht. sub = 2 (außerhalb von --pixel): auch halbe
    Schritte (VT323 18,75 px), die Kacheln sind dann ohnehin geglättet; kleiner als ein ganzer Schritt nie."""
    snap = lambda v: max(grid, round(v * sub / grid) * grid / sub)
    if isinstance(size, (int, float)):
        return snap(size)
    curve, stops = size[1], list(zip(size[3::2], size[4::2]))
    base = curve[1] if curve[0] == "exponential" else 1
    def at(z):
        if z <= stops[0][0]:
            return stops[0][1]
        for (z0, v0), (z1, v1) in zip(stops, stops[1:]):
            if z <= z1:
                f = (z - z0) / (z1 - z0) if base == 1 else (base ** (z - z0) - 1) / (base ** (z1 - z0) - 1)
                return v0 + (v1 - v0) * f
        return stops[-1][1]
    out = ["step", ["zoom"], snap(at(0))]
    for z in range(1, 23):
        if snap(at(z)) != snap(at(z - 1)):
            out += [z, snap(at(z))]
    return out if len(out) > 3 else out[2]


# Koordinatengitter: (Abstand in Grad, Nachkommastellen, Leaflet-Zoom von, bis); um den Mittelpunkt je 150 Linien.
# tileserver-gl zeichnet 256er-Kacheln eine Stufe tiefer (MapLibre rechnet in 512er-Kacheln), daher z - 1 im Stil.
GRID = [(0.1, 1, 0, 12), (0.02, 2, 12, 14), (0.01, 2, 14, 16), (0.002, 3, 16, 18), (0.001, 3, 18, 24)]


def graticule(s, center, color, bg, font):
    """Längen-/Breitengrade als GeoJSON-Linien direkt im Stil (Nerd-Stile, graticule = true): gestrichelt in der
    Akzentfarbe, unter der Beschriftung; Gradzahlen dezimal an den Linien entlang, nachrangig zu Karten-Namen."""
    feats = []
    for k, (d, nd, _, _) in enumerate(GRID):
        lat0, lon0 = round(center[0] / d) * d, round(center[1] / d) * d
        for i in range(-150, 151):
            la, lo = round(lat0 + i * d, 6), round(lon0 + i * d, 6)
            if -85 < la < 85:
                feats.append({"type": "Feature", "properties": {"k": k, "t": f"{abs(la):.{nd}f}°{'N' if la >= 0 else 'S'}"},
                              "geometry": {"type": "LineString", "coordinates": [[lon0 - 150 * d, la], [lon0 + 150 * d, la]]}})
            feats.append({"type": "Feature", "properties": {"k": k, "t": f"{abs(lo):.{nd}f}°{'E' if lo >= 0 else 'W'}"},
                          "geometry": {"type": "LineString", "coordinates": [[lo, max(-85, lat0 - 150 * d)], [lo, min(85, lat0 + 150 * d)]]}})
    s["sources"]["grid"] = {"type": "geojson", "data": {"type": "FeatureCollection", "features": feats}}
    lines, labels = [], []
    for k, (_, _, z0, z1) in enumerate(GRID):
        flt, rng = ["==", ["get", "k"], k], {"minzoom": max(0, z0 - 1), "maxzoom": z1 - 1}
        lines.append({"id": f"grid-{k}", "type": "line", "source": "grid", "filter": flt, **rng,
                      "paint": {"line-color": color, "line-opacity": 0.6, "line-width": 1, "line-dasharray": [3, 3]}})
        labels.append({"id": f"grid-label-{k}", "type": "symbol", "source": "grid", "filter": flt, **rng,
                       "layout": {"symbol-placement": "line", "symbol-spacing": 350, "text-field": ["get", "t"],
                                  "text-font": [f"{font} Regular", "Noto Sans Regular"], "text-size": 10},
                       "paint": {"text-color": color, "text-opacity": 0.75, "text-halo-color": bg, "text-halo-width": 1.5}})
    first_symbol = next(i for i, l in enumerate(s["layers"]) if l["type"] == "symbol")
    s["layers"][first_symbol:first_symbol] = lines   # Linien unter alle Beschriftungen und Symbole
    s["layers"] += labels                            # zuletzt = geringster Vorrang, Ortsnamen gewinnen


def portolan(s, center, radius=800, reach=3.0, rose=120, roses=(0, 4, 8, 12), ink="#2b1d12", red="#a3261c",
             green="#3f6b3a", gold="#c9a24a", light="#f3e6c4", width=0.8, opacity=0.55):
    """Kursnetz einer Portolankarte (portolan = {…} im Stil, Nutzerwunsch 2026-12-01): ein verborgener Kreis aus 16
    Knoten (radius m) um den Mittelpunkt, von jedem Knoten und der Mitte 32 Windstrahlen bis reach × radius: 8 Hauptwinde
    in ink, 8 Halbwinde green, 16 Viertelwinde red. Kurslinien (Loxodromen) sind in Mercator gerade, daher genügen zwei
    Punkte je Strahl. Windrosen als Polygone (bleiben bei jedem Zoom scharf) an den Knoten roses, keine auf dem Marker."""
    x0, y0 = fig_xy(center[1], center[0])
    u = 40075016.686 * math.cos(math.radians(center[0])) / 2 ** FIG_Z   # m je z14-Kachel
    R = radius / u
    nodes = [(x0, y0)] + [(x0 + R * math.sin(math.radians(k * 22.5)), y0 - R * math.cos(math.radians(k * 22.5)))
                          for k in range(16)]
    ll = lambda x, y: list(fig_lonlat(x, y))
    feat = lambda geom, **p: {"type": "Feature", "properties": p, "geometry": geom}
    lines, polys = [], []
    for nx, ny in nodes:
        for d in range(32):
            a, L = math.radians(d * 11.25), reach * R
            w = 0 if d % 4 == 0 else 1 if d % 2 == 0 else 2   # Haupt-, Halb-, Viertelwind
            lines.append(feat({"type": "LineString", "coordinates": [ll(nx, ny), ll(nx + L * math.sin(a), ny - L * math.cos(a))]}, w=w))
    for k in roses:   # Windrose: je Strahl zwei Dreiecke (Schattenseite, Lichtseite); kurze zuerst, Hauptwinde obenauf
        nx, ny = nodes[1 + k]
        r = rose / u
        pt = lambda a, rr: ll(nx + rr * math.sin(a), ny - rr * math.cos(a))
        for d in sorted(range(32), key=lambda d: -(d % 4 != 0) - (d % 2 != 0)):
            a = math.radians(d * 11.25)
            L, wd = (1, .13) if d % 4 == 0 else (.72, .09) if d % 2 == 0 else (.5, .06)
            dark, lite = ((red if d == 0 else ink), gold) if d % 4 == 0 else (green, light) if d % 2 == 0 else (red, light)
            tip, c = pt(a, L * r), ll(nx, ny)
            polys.append(feat({"type": "Polygon", "coordinates": [[c, tip, pt(a - wd * 2.2, L * r * .3), c]]}, w=4, c=dark))
            polys.append(feat({"type": "Polygon", "coordinates": [[c, pt(a + wd * 2.2, L * r * .3), tip, c]]}, w=4, c=lite))
        for rr in (.36, .4):   # Doppelring um die Mitte der Rose
            lines.append(feat({"type": "LineString", "coordinates": [pt(math.radians(i * 5), rr * r) for i in range(73)]}, w=3))
    s["sources"]["portolan"] = {"type": "geojson", "data": {"type": "FeatureCollection", "features": lines + polys}}
    color = ["match", ["get", "w"], 0, ink, 1, green, 2, red, ink]
    first_symbol = next(i for i, l in enumerate(s["layers"]) if l["type"] == "symbol")
    s["layers"][first_symbol:first_symbol] = [
        {"id": "portolan-linien", "type": "line", "source": "portolan", "filter": ["<", ["get", "w"], 3],
         "paint": {"line-color": color, "line-width": width,   # weit herausgezoomt ballt sich das Netz zum Knäuel
                   "line-opacity": ["interpolate", ["linear"], ["zoom"], 12, opacity * .2, 14, opacity]}},
        {"id": "portolan-rose", "type": "fill", "source": "portolan", "filter": ["==", ["get", "w"], 4],
         "paint": {"fill-color": ["get", "c"]}},
        {"id": "portolan-ring", "type": "line", "source": "portolan", "filter": ["==", ["get", "w"], 3],
         "paint": {"line-color": ink, "line-width": 1.2}}]


OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter"]


def overpass(q, timeout=120):
    """Elemente einer Overpass-Abfrage, None wenn kein Server antwortet."""
    for url in OVERPASS:  # ponytail: Hauptserver antwortet öfter mit 502, dann der Spiegel
        try:
            req = urllib.request.Request(url, urllib.parse.urlencode({"data": q}).encode(),
                                         headers={"User-Agent": "make-tiles/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)["elements"]
        except OSError as e:
            print(f"Overpass {url}: {e}", flush=True)
    return None


def old_railways(s, center):
    """Stillgelegte und abgebaute Bahnstrecken (old_railways = true im Stil), die OpenMapTiles nicht enthält: einmal per
    Overpass um den Mittelpunkt (±0,15° Breite, ±0,25° Länge) geholt, in data/ zwischengespeichert, als GeoJSON-Quelle
    mit denselben Farben und Breiten wie die Ebenen railway und railway-hatching gezeichnet (also wie in Betrieb)."""
    f = DATA / f"old-railways-{center[0]:.3f}-{center[1]:.3f}.geojson"
    if not f.exists():
        b = f"{center[0] - .15},{center[1] - .25},{center[0] + .15},{center[1] + .25}"
        ways = overpass(f'[out:json][timeout:90];(way["railway"~"^(abandoned|disused|razed)$"]({b});'
                        f'way["abandoned:railway"]({b});way["disused:railway"]({b});way["razed:railway"]({b}););out tags geom;')
        if ways is None:
            print("old_railways: Overpass nicht erreichbar, ohne alte Bahnstrecken", flush=True)
            return
        DATA.mkdir(exist_ok=True)
        f.write_text(json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {},
             "geometry": {"type": "LineString", "coordinates": [[p["lon"], p["lat"]] for p in w["geometry"]]}}
            for w in ways if w.get("geometry")]}))
    s["sources"]["oldrail"] = {"type": "geojson", "data": json.loads(f.read_text())}
    ids = [l["id"] for l in s["layers"]]
    new = []
    for k in ("railway", "railway-hatching"):
        l = {key: v for key, v in s["layers"][ids.index(k)].items() if key not in ("source-layer", "filter")}
        new.append(dict(l, id=f"old-{k}", source="oldrail", minzoom=13))
    i = ids.index("railway-hatching") + 1
    s["layers"][i:i] = new


def outline(s, lid, color, width=1, minzoom=0):
    """Kontur als eigene Linienebene über der Flächenebene lid (outlines im Stil, z. B. Tuschelinien um Gebäude):
    fill-outline-color ist immer nur 1 px breit. Übernimmt Quelle, Filter und fill-translate der Fläche."""
    i = next(k for k, l in enumerate(s["layers"]) if l["id"] == lid)
    f = s["layers"][i]
    l = {"id": f"{lid}-outline", "type": "line", "source": f["source"], "source-layer": f["source-layer"],
         "minzoom": max(minzoom, f.get("minzoom", 0)), "layout": {"line-join": "round"},
         "paint": {"line-color": color, "line-width": width}}
    if "filter" in f:
        l["filter"] = f["filter"]
    if "fill-translate" in f.get("paint", {}):
        l["paint"]["line-translate"] = f["paint"]["fill-translate"]
    s["layers"].insert(i + 1, l)


def add_layer(s, spec):
    """[[layers]] im Stil: zusätzliche Ebene. like = Vorlage (kopiert samt Filter, Paint, Layout; ein eigener filter wird
    mit dem der Vorlage verknüpft); mit source-layer statt dessen nur die Quelle, filter dann allein. Eingefügt hinter
    after (Standard: like). Die Globs aus [paint]/[layout] gelten hier nicht, die Ebene bringt ihre Werte selbst mit."""
    ids = [l["id"] for l in s["layers"]]
    base = s["layers"][ids.index(spec.pop("like", spec.get("after")))]
    after = spec.pop("after", base["id"])
    if "source-layer" in spec:
        l = {"type": base["type"], "source": base["source"]}
    else:
        l = json.loads(json.dumps(base))
        if "filter" in spec and "filter" in l:
            spec["filter"] = ["all", l["filter"], spec["filter"]]
    for kind in ("paint", "layout"):
        l[kind] = {**l.get(kind, {}), **spec.pop(kind, {})}
    l.update(spec)
    s["layers"].insert(ids.index(after) + 1, l)


def water_lines(s, color, count=3, gap=2, width=0.6, minzoom=13):
    """Wasserlinien wie auf gestochenen Karten (water_lines im Stil): count feine Linien innen am Ufer entlang, je gap px
    weiter und schwächer. Positiver line-offset liegt bei Vektorkacheln innen (Außenringe im Uhrzeigersinn).
    count × gap unter dem Kachelpuffer (8 px) halten, sonst zeigen sich Linien an den Schnittkanten der Kacheln."""
    i = next(k for k, l in enumerate(s["layers"]) if l["id"] == "water")
    w = s["layers"][i]
    s["layers"][i + 1:i + 1] = [
        {"id": f"water-line-{n}", "type": "line", "source": w["source"], "source-layer": w["source-layer"],
         "filter": w["filter"], "minzoom": minzoom,
         "paint": {"line-color": color, "line-width": width, "line-offset": n * gap,
                   "line-opacity": round(0.8 * (1 - (n - 1) / count), 2)}}
        for n in range(1, count + 1)]


STROKE = {"light": 12, "regular": 16, "bold": 24}  # Phosphor-Strichstärken im 256er-Raster


FIG = 48     # Figuren im Sprite: FIG × FIG px (je pixelRatio; figures.size im Stil), Zeichnungen vendor/figures/<figur>/<pose>.svg, viewBox 64×64
FIG_CELL = (0.004, 0.006)  # Raster für Figuren in Grad (Breite, Länge), ~450 × 410 m bei 52° N


FIG_FIRE = "faucht"   # Drachenpose mit offenem Maul ohne gemalte Flamme; das Feuer kommt im Browser (feuer im Stil)
# Maul in der 64er-Zeichnung (x, y) und Richtung des Feuers in Grad (positiv = nach unten), aus tools/gen_figures.py
FIG_FIRE_BESIDE = 90   # m: Feuer-Drachen stehen weiter neben ihrem POI, damit dessen Symbol nicht Kopf und Maul verdeckt
FIG_MAUL = {"lindwurm": (38, 14.5, -12), "flugdrache": (52, 27.5, 18)}


def fig_poses(name, only=None, fire=()):
    """Posen einer Figur, mit only (figures.poses im Stil) nur diese, z. B. ["schlaeft"]; als Tabelle je Figur, "*" für
    alle übrigen (Nordlicht: Tiere schlafen, Trolle sind wach). FIG_FIRE nur für Figuren in fire (figures.feuer)."""
    if isinstance(only, dict):
        only = only.get(name, only.get("*"))
    return sorted(f for f in (ROOT / "vendor" / "figures" / name).glob("*.svg")
                  if (not only or f.stem in only) and (f.stem != FIG_FIRE or name.split("-")[0] in fire))


# --- Figuren: Ortswahl aus den eigenen mbtiles (z14, OpenMapTiles) ---------------------------------------------------
# Früher per Overpass; das ist für größere Gebiete zu langsam (Rate-Limit). Die mbtiles haben alles und sind genau die
# Daten der Karte. Minimaler Vector-Tile-Leser (Protobuf von Hand), keine Abhängigkeit.

def _varint(b, i):
    r = s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 0x7f) << s
        s += 7
        if x < 128:
            return r, i


def _fields(b):
    """Protobuf-Felder (Nummer, Wert): Varint als int, Längenfeld als bytes, fest 32/64 Bit als bytes."""
    i = 0
    while i < len(b):
        k, i = _varint(b, i)
        t = k & 7
        if t == 0:
            v, i = _varint(b, i)
        elif t == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        else:
            n = 8 if t == 1 else 4
            v, i = b[i:i + n], i + n
        yield k >> 3, v


def _packed(b):
    out, i = [], 0
    while i < len(b):
        v, i = _varint(b, i)
        out.append(v)
    return out


def _mvt_value(b):
    for f, v in _fields(b):
        if f == 1:
            return v.decode()
        if f in (2, 3):
            return struct.unpack("<f" if f == 2 else "<d", v)[0]
        if f == 6:
            return (v >> 1) ^ -(v & 1)
        return v


def _mvt_geom(cmds):
    """Geometriebefehle -> Liste von Punktfolgen (Kacheleinheiten); Ringe geschlossen."""
    x = y = i = 0
    parts = []
    while i < len(cmds):
        c, n = cmds[i] & 7, cmds[i] >> 3
        i += 1
        if c == 7:
            parts[-1].append(parts[-1][0])
            continue
        for _ in range(n):
            dx, dy = cmds[i], cmds[i + 1]
            i += 2
            x, y = x + ((dx >> 1) ^ -(dx & 1)), y + ((dy >> 1) ^ -(dy & 1))
            if c == 1:
                parts.append([(x, y)])
            else:
                parts[-1].append((x, y))
    return parts


def mvt(data, want):
    """Vector Tile -> {Ebene: [(Eigenschaften, Geometrie)]}, nur Ebenen aus want."""
    out = {}
    for f, lay in _fields(data):
        if f != 3:
            continue
        fs = list(_fields(lay))
        name = next(v.decode() for k, v in fs if k == 1)
        if name not in want:
            continue
        keys = [v.decode() for k, v in fs if k == 3]
        vals = [_mvt_value(v) for k, v in fs if k == 4]
        feats = []
        for k, v in fs:
            if k == 2:
                tags, geom = [], []
                for fk, fv in _fields(v):
                    if fk == 2:
                        tags = _packed(fv)
                    elif fk == 4:
                        geom = _mvt_geom(_packed(fv))
                feats.append(({keys[tags[n]]: vals[tags[n + 1]] for n in range(0, len(tags), 2)}, geom))
        out[name] = feats
    return out


FIG_Z, FIG_EXT = 14, 4096   # Zoomstufe und Kachelraster der Daten
FIG_GREEN = {"wood", "forest", "park", "garden", "meadow", "grassland", "village_green", "recreation_ground", "heath",
             "scrub", "playground", "cemetery"}   # ohne grass: in OSM meist Straßenbegleitgrün
FIG_LANDMARK = {"attraction", "viewpoint", "museum", "art_gallery", "artwork", "town_hall", "castle", "ruins",
                "place_of_worship", "theatre", "zoo", "stadium"}   # POIs ohne passende Figur, neben denen eine stehen darf
# Mindestabstand des Fußpunkts zur Straßenmitte in m (die Figur ist bei z16 etwa 50 m hoch, ganz frei geht in der Stadt nicht)
FIG_ROAD = {"motorway": 25, "trunk": 25, "primary": 22, "secondary": 18, "tertiary": 18, "minor": 12, "service": 9,
            "busway": 12, "raceway": 12, "rail": 12}
FIG_BESIDE = 35   # m neben einem POI, das Symbol bleibt frei


def fig_xy(lon, lat):
    """Weltkoordinaten in z14-Kacheln (Bruchzahlen)."""
    n = 2 ** FIG_Z
    return (lon + 180) / 360 * n, (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n


def fig_lonlat(x, y):
    n = 2 ** FIG_Z
    return x / n * 360 - 180, math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))


@functools.lru_cache(maxsize=None)
def fig_tile(mb, x, y):
    """z14-Kachel -> (Flächen nach Streifen, Kontexte je Fläche, Straßen nach Gitter, POIs). Kacheleinheiten."""
    with sqlite3.connect(f"file:{mb}?mode=ro", uri=True) as con:
        r = con.execute("select tile_data from tiles where zoom_level=? and tile_column=? and tile_row=?",
                        (FIG_Z, x, 2 ** FIG_Z - 1 - y)).fetchone()
    m = mvt(gzip.decompress(r[0]), {"landcover", "landuse", "water", "transportation", "poi"}) if r else {}
    bands, ctxs, roads, pois = {}, [], {}, []
    areas = [({p.get("class"), p.get("subclass")} - {None}, g) for p, g in m.get("landcover", []) + m.get("landuse", [])]
    for ctx, g in areas + [({"water"}, g) for _, g in m.get("water", [])]:
        ctxs.append(ctx)
        for ring in g:   # Kanten nach 64er-Streifen, Punkt-in-Fläche zählt Kreuzungen gerade/ungerade
            for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                for b in range(min(y1, y2) // 64, max(y1, y2) // 64 + 1):
                    bands.setdefault(b, []).append((len(ctxs) - 1, x1, y1, x2, y2))
    for p, g in m.get("transportation", []):
        d = FIG_ROAD.get(p.get("class"))
        if d and p.get("brunnel") != "tunnel":
            for line in g:   # Segmente nach 256er-Gitter (> größter Abstand in Einheiten)
                for (x1, y1), (x2, y2) in zip(line, line[1:]):
                    for gx in range(min(x1, x2) // 256, max(x1, x2) // 256 + 1):
                        for gy in range(min(y1, y2) // 256, max(y1, y2) // 256 + 1):
                            roads.setdefault((gx, gy), []).append((d, x1, y1, x2, y2))
    for p, g in m.get("poi", []):
        if g and 0 <= g[0][0][0] < FIG_EXT and 0 <= g[0][0][1] < FIG_EXT:   # Puffer gehört der Nachbarkachel
            pois.append(({p.get("class"), p.get("subclass")} - {None}, (x + g[0][0][0] / FIG_EXT, y + g[0][0][1] / FIG_EXT)))
    return bands, ctxs, roads, pois


def fig_at(mb, lon, lat):
    """(Flächen-Kontexte, frei von Straßen?) am Ort: Klassen/Unterklassen aus landcover/landuse, "water"."""
    X, Y = fig_xy(lon, lat)
    bands, ctxs, roads, _ = fig_tile(mb, int(X), int(Y))
    px, py = (X - int(X)) * FIG_EXT, (Y - int(Y)) * FIG_EXT
    odd = set()
    for pid, x1, y1, x2, y2 in bands.get(int(py // 64), ()):
        if (y1 > py) != (y2 > py) and px < x1 + (py - y1) * (x2 - x1) / (y2 - y1):
            odd ^= {pid}
    unit = 40075016.7 * math.cos(math.radians(lat)) / 2 ** FIG_Z / FIG_EXT   # m je Kacheleinheit
    gx, gy = int(px // 256), int(py // 256)
    for d, x1, y1, x2, y2 in (s for a in (-1, 0, 1) for b in (-1, 0, 1) for s in roads.get((gx + a, gy + b), ())):
        vx, vy = x2 - x1, y2 - y1
        t = max(0, min(1, ((px - x1) * vx + (py - y1) * vy) / (vx * vx + vy * vy or 1)))
        if math.hypot(px - x1 - t * vx, py - y1 - t * vy) * unit < d:
            return set().union(*(ctxs[p] for p in odd)), False
    return set().union(*(ctxs[p] for p in odd)), True


def fig_pois(mb, box):
    """POIs in box (süd, west, nord, ost): [(Kontexte, lon, lat)], sortiert."""
    south, west, north, east = box
    (x0, y1), (x1, y0) = fig_xy(west, south), fig_xy(east, north)
    out = []
    for x in range(int(x0), int(x1) + 1):
        for y in range(int(y0), int(y1) + 1):
            for ctx, (X, Y) in fig_tile(mb, x, y)[3]:
                lon, lat = fig_lonlat(X, Y)
                if south <= lat < north and west <= lon < east:
                    out.append((sorted(ctx), round(lon, 6), round(lat, 6)))
    return sorted(out)


def fig_beside(mb, lon, lat, b, d=FIG_BESIDE):
    """Platz d m (FIG_BESIDE) neben einem POI: erste von 8 Richtungen (ab Hash-Richtung b), frei von Straßen und Wasser."""
    spots = []
    for k in range(8):
        a = (b + k) % 8 * math.pi / 4
        spots.append((lon + d * math.cos(a) / (111320 * math.cos(math.radians(lat))),
                      lat + d * math.sin(a) / 111320))
    for s in spots:
        ctx, free = fig_at(mb, *s)
        if free and "water" not in ctx:
            return s
    return spots[0]


FIG_SPLIT = 6   # ab so vielen passenden POIs/Wahrzeichen wird die Zelle in 2×2 geteilt (Innenstadt)


def fig_cell(mb, key, box, names, fit, density, density_rich, areas=frozenset(), only=None, fire=(), taken=frozenset()):
    """(Name, Figur) für eine Zelle oder None, siehe figures(). key: Hash-Schlüssel, box: (süd, west, nord, ost), taken: in
    der Nachbarschaft schon vergebene Namen (distinct)."""
    south, west, north, east = box
    h = hashlib.sha256(key.encode()).digest()
    pick = lambda xs, k: xs[h[k] % len(xs)]
    cand = [(west + (0.1 + 0.8 * h[6 + 2 * k] / 256) * (east - west), south + (0.1 + 0.8 * h[7 + 2 * k] / 256) * (north - south))
            for k in range(12)]
    info = [(c, *fig_at(mb, *c)) for c in cand]
    pois = fig_pois(mb, box)
    theme = [p for p in pois if fit(p[0])]
    marks = [p for p in pois if FIG_LANDMARK & set(p[0])]
    wet = set(fit({"water"}))   # Wasserwesen (places mit "water"): nur im Wasser, sonst nirgends
    land = [n for n in names if n not in wet]
    green = [x for x in info if (FIG_GREEN | areas) & x[1] and ("water" not in x[1] or "water" in areas)]
    if h[0] / 256 >= (density_rich if theme or marks or green else density):
        return None
    pool, at, poi = [], False, None
    if theme and (not green or h[1] < 154) or marks and not green:   # Thema gewinnt zu 60 % vor Grün
        ctx, plon, plat = pick(theme or marks, 30)
        spot, pool, at, poi = fig_beside(mb, plon, plat, h[31]), [n for n in fit(ctx) if n not in wet], bool(theme), (plon, plat)
    elif green:
        spot, ctx, _ = next((x for x in green if x[2]), green[0])
        pool = [n for n in fit(ctx) if n in wet] if "water" in ctx else fit(ctx) if h[2] < 171 else []
    else:
        dry = [x for x in info if "water" not in x[1]] or info
        spot = next((x for x in dry if x[2]), dry[0])[0]
    pool = pool or land
    free = [n for n in pool if n not in taken]
    if not free and not set(pool) <= wet:   # passende Figuren alle vergeben: lieber eine andere als eine Wiederholung
        free = [n for n in land if n not in taken]
    n = pick(free or pool, 3)
    poses = fig_poses(n, only)
    fire = n in fire and (at or h[8] < 171)   # Drache an seinem Ort (Burg, Ruine) immer, sonst zwei von drei: speit im Browser Feuer
    mirror = h[5] & 1
    if fire and poi:   # weiter weg vom POI-Symbol (es lag über dem Kopf), Blick und Feuer vom POI weg
        spot = fig_beside(mb, *poi, h[31], FIG_FIRE_BESIDE)
        mirror = spot[0] < poi[0]
    img = f"fig-{n}-{FIG_FIRE if fire else poses[h[4] % len(poses)].stem}{'-m' if mirror else ''}"
    return n, {"type": "Feature", "properties": {"f": img, **({"feuer": 1} if fire else {})},
               "geometry": {"type": "Point", "coordinates": [round(spot[0], 6), round(spot[1], 6)]}}


def floodlights(s, bounds, mb, color="#eaffef", opacity=0.4, mast="#ffffff", classes=("pitch",), after="flutlicht", max_r=40, min_diag=25):
    """Flutlicht aus den Ecken (floodlights im Stil, Stadtlichter, Nutzerwunsch 2026-11-26): Sportplätze nicht ganz
    erleuchtet, sondern Masten in den Ecken, deren Licht schräg ins Feld fällt. Ecken = Knicke über 50° im Umriss der
    landuse-Flächen (classes) aus den z14-Daten; Ecken im Kachelpuffer gehören der Nachbarkachel. Je Ecke ein Mast
    (kleiner heller Punkt) und ein weicher Lichtkegel, 30 % zur Feldmitte versetzt, Radius 55 % der Felddiagonale,
    höchstens max_r m; Plätze mit Diagonale unter min_diag m bleiben dunkel. Nur Sportplätze (pitch): Stadien haben viele Knicke im Umriss und wurden zum weißen Fleck."""
    south, west, north, east = bounds
    (x0, y1), (x1, y0) = fig_xy(west, south), fig_xy(east, north)
    lat0 = (south + north) / 2
    unit = 40075016.7 * math.cos(math.radians(lat0)) / 2 ** FIG_Z / FIG_EXT   # m je Kacheleinheit
    feats = []
    for tx in range(int(x0), int(x1) + 1):
        for ty in range(int(y0), int(y1) + 1):
            with sqlite3.connect(f"file:{mb}?mode=ro", uri=True) as con:
                r = con.execute("select tile_data from tiles where zoom_level=? and tile_column=? and tile_row=?",
                                (FIG_Z, tx, 2 ** FIG_Z - 1 - ty)).fetchone()
            for prop, geom in (mvt(gzip.decompress(r[0]), {"landuse"}).get("landuse", []) if r else []):
                if prop.get("class") not in classes:
                    continue
                for ring in geom:
                    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
                    if len(pts) < 3:
                        continue
                    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                    diag = math.hypot(max(xs) - min(xs), max(ys) - min(ys)) * unit
                    if diag < min_diag:   # kleine Plätze ohne Masten
                        continue
                    cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
                    for i, (px, py) in enumerate(pts):
                        if not (0 <= px < FIG_EXT and 0 <= py < FIG_EXT):
                            continue
                        (ax, ay), (bx, by) = pts[i - 1], pts[(i + 1) % len(pts)]
                        u, v = (px - ax, py - ay), (bx - px, by - py)
                        nu, nv = math.hypot(*u), math.hypot(*v)
                        if not nu or not nv or math.degrees(math.acos(max(-1, min(1, (u[0] * v[0] + u[1] * v[1]) / nu / nv)))) < 50:
                            continue
                        ll = lambda X, Y: [round(c, 7) for c in fig_lonlat(tx + X / FIG_EXT, ty + Y / FIG_EXT)]
                        feats.append({"type": "Feature", "properties": {"k": "mast"},
                                      "geometry": {"type": "Point", "coordinates": ll(px, py)}})
                        feats.append({"type": "Feature", "properties": {"k": "kegel", "r": round(min(max_r, 0.55 * diag), 1)},
                                      "geometry": {"type": "Point", "coordinates": ll(px + 0.3 * (cx - px), py + 0.3 * (cy - py))}})
    s["sources"]["floodlights"] = {"type": "geojson", "data": {"type": "FeatureCollection", "features": feats}}
    mpp = lambda z: 40075016.7 * math.cos(math.radians(lat0)) / (512 * 2 ** z)   # m je Pixel (512er-Kacheln)
    radius = ["interpolate", ["exponential", 2], ["zoom"], 10, ["/", ["get", "r"], mpp(10)], 20, ["/", ["get", "r"], mpp(20)]]
    i = next(k for k, l in enumerate(s["layers"]) if l["id"] == after) + 1
    s["layers"][i:i] = [
        {"id": "flutlicht-kegel", "type": "circle", "source": "floodlights", "minzoom": 13, "filter": ["==", ["get", "k"], "kegel"],
         "paint": {"circle-color": color, "circle-opacity": opacity, "circle-blur": 1, "circle-radius": radius}},
        {"id": "flutlicht-mast-schein", "type": "circle", "source": "floodlights", "minzoom": 14, "filter": ["==", ["get", "k"], "mast"],
         "paint": {"circle-color": color, "circle-opacity": 0.7, "circle-blur": 1,
                   "circle-radius": ["interpolate", ["exponential", 1.5], ["zoom"], 14, 3, 17, 9]}},
        {"id": "flutlicht-mast", "type": "circle", "source": "floodlights", "minzoom": 14, "filter": ["==", ["get", "k"], "mast"],
         "paint": {"circle-color": mast, "circle-blur": 0.3,
                   "circle-radius": ["interpolate", ["exponential", 1.5], ["zoom"], 14, 0.8, 17, 2]}}]


def candles(s, bounds, mb, image="kerzen", classes=("place_of_worship", "memorial", "monument", "wayside_shrine"),
            glow="#ff8a2a", opacity=0.85, symbol=True):
    """Kerzen (candles im Stil, Grimdark, Nutzerwunsch 2026-11-28): neben jedem POI der classes (OMT-Klasse oder
    Unterklasse, aus den z14-mbtiles wie die Figuren) eine Kerzengruppe (Musterbild image aus [patterns]) mit weichem
    Lichtschein darunter. Neben dem POI (fig_beside()), damit sein Symbol frei bleibt. symbol=False ([anim] candles):
    nur der Schein, die Kerzen zeichnet vendor/anim.js animiert an denselben Plätzen (anim_cfg())."""
    feats = [{"type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": [round(c, 6) for c in
              fig_beside(mb, lon, lat, int(hashlib.sha256(f"{lon} {lat}".encode()).digest()[0]))]}}
             for ctx, lon, lat in fig_pois(mb, bounds) if set(classes) & set(ctx)]
    s["sources"]["candles"] = {"type": "geojson", "data": {"type": "FeatureCollection", "features": feats}}
    first_symbol = next(k for k, l in enumerate(s["layers"]) if l["type"] == "symbol")
    s["layers"][first_symbol:first_symbol] = [
        {"id": "kerzen-schein", "type": "circle", "source": "candles", "minzoom": 13,
         "paint": {"circle-color": glow, "circle-opacity": opacity, "circle-blur": 1, "circle-translate": [0, -6],
                   "circle-radius": ["interpolate", ["exponential", 1.5], ["zoom"], 13, 8, 15, 26, 17, 52]}}] + ([
        {"id": "kerzen", "type": "symbol", "source": "candles", "minzoom": 14,
         "layout": {"icon-image": image, "icon-anchor": "bottom", "icon-allow-overlap": True, "icon-ignore-placement": True,
                    "icon-size": ["interpolate", ["linear"], ["zoom"], 14, 0.8, 16, 1.3, 17, 1.7]}}] if symbol else [])


def figures(s, bounds, mb, names, places=None, density=0.45, density_rich=0.85, areas=(), poses=None, fire=(), distinct=False):
    """Kleine Figuren an festen Orten (figures im Stil). Stabil: ein weltweit verankertes Raster aus FIG_CELL-Zellen
    (~450 m); alles hängt nur vom SHA-256 der Zellnummer und den mbtiles ab, nicht von Mittelpunkt, Radius oder Stil.
    Zellen mit mindestens FIG_SPLIT passenden POIs/Wahrzeichen (Innenstadt) werden in 2×2 Unterzellen geteilt.
    Je (Unter-)Zelle, in dieser Reihenfolge:
      1. POI mit passender Figur (places: Figur = [OMT-Klassen/Unterklassen]) -> diese Figur daneben (Samurai an der
         Burg); liegt auch Grün in der Zelle, nur zu 60 %, sonst gewinnen häufige POIs (Spielplatz, Sportplatz) überall
      2. Grünfläche/Wald (FIG_GREEN, dazu areas aus dem Stil, z. B. water, farmland) unter 12 Kandidatenorten -> dort,
         Figur zu 2/3 passend zur Fläche (Kitsune im Wald); im Wasser immer ein Wasserwesen (places mit "water"),
         die sonst nirgends stehen
      3. sonstiges Wahrzeichen (FIG_LANDMARK) -> daneben, beliebige Figur
      4. sonst ein Kandidat nicht im Wasser
    Kandidaten mit FIG_ROAD-Abstand zur Straße werden vorgezogen. Zellen mit POI oder Grün bekommen mit density_rich
    eine Figur, die übrigen mit density.
    distinct (Nutzerwunsch 2027-01-01, Anime und Island): dieselbe Figur nicht in der eigenen oder einer der acht
    Nachbarzellen. Reihenfolge nach Parität (i mod 2, j mod 2): eine Zelle weicht nur Nachbarn mit kleinerer Parität aus,
    Nachbarn haben nie dieselbe, also hängt das Ergebnis weiter nur an der Zellnummer und höchstens drei Zellen Umkreis.
    Unter allen Beschriftungen und ohne Kollision (allow-overlap), sonst würden Kacheln an ihren Rändern je nach
    eigener Beschriftung unterschiedlich entscheiden und Figuren halbieren."""
    by_ctx = {}
    for n in names:
        for c in (places or {}).get(n, []):
            by_ctx.setdefault(c, []).append(n)
    fit = lambda ctx: sorted({n for c in ctx for n in by_ctx.get(c, [])})
    dy, dx = FIG_CELL
    south, west, north, east = bounds

    @functools.cache
    def cell(i, j):   # [(Name, Figur)] einer Rasterzelle
        box = (i * dy, j * dx, (i + 1) * dy, (j + 1) * dx)
        busy = sum(1 for p in fig_pois(mb, box) if fit(p[0]) or FIG_LANDMARK & set(p[0])) >= FIG_SPLIT
        subs = [(f"fig {i} {j} {k}", (box[0] + k // 2 * dy / 2, box[1] + k % 2 * dx / 2,
                                       box[0] + (k // 2 + 1) * dy / 2, box[1] + (k % 2 + 1) * dx / 2))
                for k in range(4)] if busy else [(f"fig {i} {j}", box)]
        rank = lambda i, j: i % 2 * 2 + j % 2
        taken = {n for a in (-1, 0, 1) for b in (-1, 0, 1) if rank(i + a, j + b) < rank(i, j)
                 for n, _ in cell(i + a, j + b)} if distinct else set()
        out = []
        for key, b in subs:
            f = fig_cell(mb, key, b, names, fit, density, density_rich, frozenset(areas), poses, fire, taken)
            if f:
                out.append(f)
                if distinct:
                    taken.add(f[0])
        return out

    feats = [f for i in range(math.floor(south / dy), math.floor(north / dy) + 1)
             for j in range(math.floor(west / dx), math.floor(east / dx) + 1) for _, f in cell(i, j)]
    s["sources"]["figures"] = {"type": "geojson", "data": {"type": "FeatureCollection", "features": feats}}
    first_symbol = next(k for k, l in enumerate(s["layers"]) if l["type"] == "symbol")
    s["layers"].insert(first_symbol, {   # Stilzoom = Leaflet-Zoom - 1 (512er-Kacheln): ab Leaflet z15
        "id": "figures", "type": "symbol", "source": "figures", "minzoom": 14,
        "layout": {"icon-image": ["get", "f"], "icon-anchor": "bottom", "icon-allow-overlap": True,
                   "icon-ignore-placement": True,
                   "icon-size": ["interpolate", ["linear"], ["zoom"], 14, 0.55, 16, 0.85, 17, 1]}})


def poi_sprite(weight, bg, accent, glyph, dark, patterns=None, figs=None, badge=None, sign=None):
    """Sprite wie style/ofm(@2x), aber die POI-Bilder aus style/icons.toml neu: Phosphor-Symbol in der POI-Farbe
    auf einem Kreis in dezentem Akzent (dunkel 22 %, hell 16 % Akzent über dem Grund), Ring 45 %.
    Liegt in style/sprites/ (gitignored, im Container unter /data); je Kombination nur einmal erzeugt.
    patterns ([patterns] im Stil): name = { symbol, color, bg[, fill] } -> 32×32-Musterbild für fill-pattern, Symbol aus
    vendor/patterns/<symbol>.svg in color auf bg (fill-pattern ersetzt die Füllfarbe), unten an das Sprite angehängt.
    figs (figures im Stil): {names, ink, sticker} -> Bilder fig-<figur>-<pose>[-m] aus vendor/figures/<figur>/<pose>.svg
    (-m gespiegelt), mit Tuschekontur ink und breitem Sticker-Rand sticker (Lesbarkeit auf jedem Grund), in Zeilen
    unter den Mustern. size/line/rim: Bildgröße, Kontur- und Randbreite (im 64er-Raster). currentColor in den Zeichnungen = ink (Schraffur, Konturen mit eigener Breite).
    sign: Farbe für Straßenschilder (road_1 … road_6) dunkler Stile, dunkles Schild mit Rand in dieser Farbe; die weißen
    aus OSM Bright blendeten (Nutzerwunsch 2027-01-01)."""
    hexrgb = lambda h: [int(h[i:i + 2], 16) for i in (1, 3, 5)]
    mix = lambda t, c=accent: "#%02x%02x%02x" % tuple(round(b + (a - b) * t) for b, a in zip(hexrgb(bg), hexrgb(c)))
    disc, ring = mix(0.22 if dark else 0.16), mix(0.45)
    name = f"sprites/{weight}-{bg[1:]}-{accent[1:]}-{glyph[1:]}"
    if sign:
        name += f"-s{sign[1:]}"
    if badge:  # poi_badge im Stil: Plakette statt Kreis
        name += "-" + hashlib.sha1((json.dumps(badge, sort_keys=True) + inspect.getsource(seal_svg)).encode()).hexdigest()[:6]
    if patterns or figs:  # Figuren und Muster mit Dateiinhalt im Hash, sonst bliebe nach dem Nachzeichnen das alte Sprite
        drawn = [f.read_text() for n in (figs or {}).get("names", []) for f in fig_poses(n, (figs or {}).get("poses"), (figs or {}).get("feuer", ()))]
        drawn += [(ROOT / "vendor" / "patterns" / f"{s['symbol']}.svg").read_text() for s in (patterns or {}).values()]
        name += "-" + hashlib.sha1(json.dumps([patterns, figs, drawn], sort_keys=True).encode()).hexdigest()[:8]
    icons = tomllib.loads((ROOT / "style" / "icons.toml").read_text())
    for sfx in ("", "@2x"):
        out = ROOT / "style" / f"{name}{sfx}.png"
        if out.exists():
            continue
        out.parent.mkdir(exist_ok=True)
        src = ROOT / "style" / f"ofm{sfx}"
        idx = json.loads(src.with_suffix(".json").read_text())
        w, h = map(int, subprocess.run(["magick", "identify", "-format", "%w %h", f"{src}.png"],
                                       capture_output=True, text=True, check=True).stdout.split())
        px = bytearray(subprocess.run(["magick", f"{src}.png", "RGBA:-"], capture_output=True, check=True).stdout)
        svg, pr = [], 2 if sfx else 1
        ph = 32 * pr if patterns else 0  # Musterzeile unter dem Sprite
        px += bytes(w * ph * 4)
        for k, (pn, spec) in enumerate(sorted((patterns or {}).items())):
            x, d = k * 32 * pr, 32 * pr
            body = re.sub(r"<!--.*?-->|^\s*<svg[^>]*>|</svg>\s*$", "",
                          (ROOT / "vendor" / "patterns" / f"{spec['symbol']}.svg").read_text().strip(), flags=re.S | re.M)
            svg.append(f'<rect x="{x}" y="{h}" width="{d}" height="{d}" fill="{spec["bg"]}"/>'
                       f'<g transform="translate({x},{h}) scale({pr})" color="{spec["color"]}">'
                       f'{body.replace("FILL", spec.get("fill", "none"))}</g>')
            idx[pn] = {"x": x, "y": h, "width": d, "height": d, "pixelRatio": pr}
            if spec.get("stretch"):  # dehnbares Schild für icon-text-fit: Ecken (stretch px) bleiben, Mitte dehnt sich
                c = spec["stretch"] * pr
                idx[pn].update(stretchX=[[c, d - c]], stretchY=[[c, d - c]], content=[c, c, d - c, d - c])
        h += ph
        if figs:  # Figurenzeilen, jede Pose normal und gespiegelt; Zeichnung zweimal: breiter Sticker-Rand, darüber Tusche
            fh = figs["size"] * pr
            per = w // fh
            imgs = [(f"fig-{n}-{f.stem}{m}", f, m) for n in figs["names"] for f in fig_poses(n, figs.get("poses"), figs.get("feuer", ())) for m in ("", "-m")]
            rows = -(-len(imgs) // per)
            px += bytes(w * fh * rows * 4)
            for k, (key, f, m) in enumerate(imgs):
                x, y = k % per * fh, h + k // per * fh
                body = re.sub(r"<!--.*?-->|^\s*<svg[^>]*>|</svg>\s*$", "", f.read_text().strip(), flags=re.S | re.M)
                flip = " translate(64,0) scale(-1,1)" if m else ""
                svg.append(f'<g transform="translate({x},{y}) scale({fh / 68}) translate(2,2){flip}" stroke-linejoin="round" '
                           f'stroke-linecap="round"><g stroke="{figs["sticker"]}" color="{figs["sticker"]}" stroke-width="{figs["rim"]}">{body}</g>'
                           f'<g stroke="{figs["ink"]}" color="{figs["ink"]}" stroke-width="{figs["line"]}">{body}</g></g>')
                idx[key] = {"x": x, "y": y, "width": fh, "height": fh, "pixelRatio": pr}
            h += fh * rows
        if badge:  # Siegel brauchen Platz für die Streifen: eigene Zeilen unter dem Sprite, Zellen d × (d + tail)
            cell_w, cell_h, cx0 = 21 * pr, (21 + badge["tail"]) * pr, 0
            px += bytes(w * cell_h * 4)
        for key, r in idx.items() if sign else ():
            if re.fullmatch(r"road_\d", key):
                x, y, rw, rh, q = r["x"], r["y"], r["width"], r["height"], r["pixelRatio"]
                for row in range(y, y + rh):
                    px[(row * w + x) * 4:(row * w + x + rw) * 4] = bytes(rw * 4)
                svg.append(f'<rect x="{x + q / 2}" y="{y + q / 2}" width="{rw - q}" height="{rh - q}" rx="{2 * q}" '
                           f'fill="{mix(.12, sign)}" stroke="{mix(.55, sign)}" stroke-width="{q}"/>')
        for key, r in list(idx.items()):
            icon = icons.get(key.removesuffix("_11"))
            if not icon or key in (patterns or {}):
                continue
            for y in range(r["y"], r["y"] + r["height"]):  # altes Bild ausradieren
                px[(y * w + r["x"]) * 4:(y * w + r["x"] + r["width"]) * 4] = bytes(r["width"] * 4)
            d, pr = r["width"], r["pixelRatio"]
            f = ROOT / "vendor" / "phosphor" / weight / f"{icon}.svg"
            if not f.exists():  # eigene Ergänzung: Linien, Strichstärke je Phosphor-Stärke
                f = ROOT / "vendor" / "phosphor-extra" / f"{icon}.svg"
            body = re.sub(r"^<svg[^>]*>|</svg>\s*$", "", f.read_text()).replace(
                'stroke-width="16"', f'stroke-width="{STROKE[weight]}" color="{glyph}"')
            g = d * 0.62  # Symbolgröße relativ zum Kreis
            if badge:  # Reinheitssiegel (Grimdark): Wachssiegel mit erhabenem Symbol, darunter zwei Pergamentstreifen
                for v in range(badge.get("variants", 10)):  # Varianten <key>-<v>, build_style() wählt sie per Feature-ID
                    svg.append(seal_svg(cx0 + cell_w / 2, h + cell_w / 2, d, pr, badge,
                                        body.replace(f' color="{glyph}"', ""), f"{key}-{v}"))
                    idx[f"{key}-{v}" if v else key] = {"x": cx0, "y": h, "width": cell_w, "height": cell_h, "pixelRatio": pr}
                    cx0 += cell_w
                    if cx0 + cell_w > w:
                        cx0, h = 0, h + cell_h
                        px += bytes(w * cell_h * 4)
                continue
            svg.append(f'<circle cx="{r["x"] + d / 2}" cy="{r["y"] + d / 2}" r="{d / 2 - pr / 2}" fill="{disc}" '
                       f'stroke="{ring}" stroke-width="{pr}"/>'
                       f'<g transform="translate({r["x"] + (d - g) / 2},{r["y"] + (d - g) / 2}) scale({g / 256})" '
                       f'fill="{glyph}">{body}</g>')
        if badge:
            h += cell_h if cx0 else 0
            px = px[:w * h * 4]
        base, over = out.with_suffix(".base.png"), out.with_suffix(".svg")
        subprocess.run(["magick", "-size", f"{w}x{h}", "-depth", "8", "RGBA:-", str(base)], input=bytes(px), check=True)
        over.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}">{"".join(svg)}</svg>')
        over_png = out.with_suffix(".over.png")
        subprocess.run(["inkscape", "--export-type=png", f"--export-filename={over_png}", str(over)],
                       capture_output=True, check=True)
        subprocess.run(["magick", str(base), str(over_png), "-composite", str(out)], check=True)
        for f in (base, over, over_png):
            f.unlink()
        out.with_suffix(".json").write_text(json.dumps(idx))
    return name


def seal_svg(cx, cy, d, pr, b, body, key):
    """Reinheitssiegel für poi_sprite(): gewellter Wachsklecks (Farbe b["wax"]) um (cx, cy), Durchmesser d, eingedrückter
    Innenring, Symbol erhaben (Schatten unten rechts, Licht oben links), Glanzlicht; darunter zwei schräge Pergamentstreifen
    (b["parchment"]) mit ausgerissenem Ende und Schriftzeilen (b["ink"]), b["tail"] px lang. Form je Bild leicht anders (key)."""
    hx = lambda c, t, to: "#%02x%02x%02x" % tuple(round(int(c[i:i + 2], 16) * (1 - t) + to * t) for i in (1, 3, 5))
    rnd = random.Random(key)
    u, R, L = pr, d / 2 - 0.4 * pr, b["tail"] * pr
    out = []
    n = rnd.choice((1, 2, 2, 2, 3))  # ein bis drei Streifen, gefächert
    for k in range(n):
        side = (k - (n - 1) / 2) or rnd.uniform(-0.3, 0.3)
        ang = -side * rnd.uniform(4, 11)
        sw, sl = R * rnd.uniform(0.5, 0.7), R * 0.6 + L * rnd.uniform(0.7, 1)
        x0 = side * (sw + 0.6 * u) - sw / 2
        teeth = [(x0 + sw * k / 5, sl - rnd.uniform(0, 2.2) * u) for k in range(6)]
        pts = [(x0, 0), (x0 + sw, 0)] + teeth[::-1]
        lines = "".join(f'<line x1="{x0 + 0.8 * u:.2f}" y1="{y:.2f}" x2="{x0 + sw * rnd.uniform(0.6, 0.85):.2f}" y2="{y:.2f}"/>'
                        for y in [R * 0.75 + k * 1.3 * u for k in range(int((sl - R * 0.75 - 2.5 * u) / (1.3 * u)))])
        out.append(f'<g transform="translate({cx:.2f},{cy:.2f}) rotate({ang:.1f})">'
                   f'<polygon points="{" ".join(f"{x:.2f},{y:.2f}" for x, y in pts)}" fill="{b["parchment"]}" '
                   f'stroke="{hx(b["parchment"], 0.45, 0)}" stroke-width="{0.35 * u}" stroke-linejoin="round"/>'
                   f'<g stroke="{b["ink"]}" stroke-width="{0.4 * u}" stroke-opacity="0.75">{lines}</g></g>')
    ph, lobes, amp, wob = rnd.uniform(0, 6.3), rnd.randint(7, 11), rnd.uniform(0.05, 0.09), rnd.uniform(0.4, 1.2)
    rad = lambda t: R * (1 - amp + amp * math.cos(lobes * t + ph + wob * math.sin(2 * t + ph)))  # Wachsrand mit Wülsten
    blob = " ".join(f"{cx + rad(t) * math.cos(t):.2f},{cy + rad(t) * math.sin(t):.2f}"
                    for t in (k * math.pi / 36 for k in range(72)))
    wax = hx(b["wax"], *rnd.choice(((rnd.uniform(0, 0.2), 0),) * 2 + ((rnd.uniform(0, 0.08), 255),)))  # mal dunkler, mal heller
    dark, light, g = hx(wax, 0.55, 0), hx(wax, 0.35, 255), d * 0.5
    ri = R * 0.66
    rot = rnd.uniform(-12, 12)  # Stempel nicht ganz gerade eingedrückt
    glyph = lambda dx, c: (f'<g transform="translate({cx + dx:.2f},{cy + dx:.2f}) rotate({rot:.1f}) translate({-g / 2:.2f},{-g / 2:.2f}) scale({g / 256})" '
                           f'fill="{c}" color="{c}">{body}</g>')
    out.append(f'<polygon points="{blob}" fill="{wax}" stroke="{dark}" stroke-width="{0.4 * u}"/>'
               f'<circle cx="{cx - 0.3 * u:.2f}" cy="{cy - 0.3 * u:.2f}" r="{ri:.2f}" fill="none" stroke="{dark}" stroke-width="{0.6 * u}"/>'
               f'<circle cx="{cx + 0.3 * u:.2f}" cy="{cy + 0.3 * u:.2f}" r="{ri:.2f}" fill="none" stroke="{light}" stroke-width="{0.5 * u}"/>'
               f'<circle cx="{cx}" cy="{cy}" r="{ri:.2f}" fill="{hx(wax, 0.15, 0)}"/>'
               + glyph(0.6 * u, hx(wax, 0.75, 0)) + glyph(0, b.get("glyph", b["parchment"]))  # ponytail: Symbol hell statt Wachs auf Wachs, sonst unlesbar (Nutzer 2026-11-29)
               + f'<ellipse cx="{cx - R * 0.45:.2f}" cy="{cy - R * 0.5:.2f}" rx="{R * 0.28:.2f}" ry="{R * 0.14:.2f}" '
               f'transform="rotate(-35 {cx - R * 0.45:.2f} {cy - R * 0.5:.2f})" fill="#fff" fill-opacity="0.45"/>')
    return "".join(out)


def write_page(out, cfg):
    """index.html einer Variante aus template.html und ihrer Konfiguration."""
    page = (ROOT / "template.html").read_text().replace("<title>Karte</title>", f"<title>{cfg['title']}</title>")
    for f in ANIM_FILES:  # Animationen ([anim] im Stil) liegen neben der Seite; Inhalts-Hash gegen Safaris Cache
        shutil.copy(ROOT / "vendor" / f, out / f)
        page = page.replace(f'"{f}"', f'"{f}?v={hashlib.sha256((out / f).read_bytes()).hexdigest()[:8]}"')
    (out / "index.html").write_text(page.replace("/*CONFIG*/{}", json.dumps(cfg, ensure_ascii=False)))


def tile_lab(d, n=25):
    """Mittlere OKLab-Farbe der Kacheln einer Variante (n Kacheln aus der Mitte der höchsten Zoomstufe)."""
    import numpy as np
    from PIL import Image
    z = max((p for p in (d / "tiles").iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
    files = sorted(f for f in z.rglob("*.*") if "@" not in f.name and ".labels." not in f.name)
    k = max(0, len(files) // 2 - n // 2)
    px = np.concatenate([np.asarray(Image.open(f).convert("RGB").reduce(4)).reshape(-1, 3) for f in files[k:k + n]]) / 255
    c = np.where(px <= 0.04045, px / 12.92, ((px + 0.055) / 1.055) ** 2.4)
    lms = np.cbrt(c @ np.array([[0.4122214708, 0.5363325363, 0.0514459929], [0.2119034982, 0.6806995451, 0.1073969566],
                                [0.0883024619, 0.2817188376, 0.6299787005]]).T)
    return (lms @ np.array([[0.2104542553, 0.7936177850, -0.0040720468], [1.9779984951, -2.4285922050, 0.4505937099],
                            [0.0259040371, 0.7827717662, -0.8086757660]]).T).mean(0)


def colour_order(outdir, configs):
    """Streifen-Reihenfolge mit sanftem Farbübergang (Nutzerwunsch 2026-11-25): je Gruppe eine Kette der Familien, in der
    Nachbarn farblich möglichst nah sind, gemessen an Hell- und Dunkel-Variante zusammen, damit der Moduswechsel die
    Reihenfolge nicht ändert. Nur Familien mit order 50 (Standard) werden sortiert; ein eigenes order (Cyberpunk 99 …)
    bleibt fest rechts. Schreibt order = 50 + Rang/100 in die Konfiguration, streifen.html sortiert wie bisher danach."""
    try:
        import numpy as np
    except ImportError:
        return
    lab = {}
    for n, c in configs.items():   # je (Gruppe, Familie, Modus) die erste normale Variante
        key = (c.get("category"), c.get("family"), c.get("mode"))
        if key not in lab and not c.get("pixel") and (outdir / n / "tiles").exists():
            lab[key] = tile_lab(outdir / n)
    for cat in {k[0] for k in lab}:
        fams = {f for c, f, _ in lab if c == cat}
        vec = {f: np.concatenate([lab.get((cat, f, m), lab.get((cat, f, "dark" if m == "light" else "light")))
                                  for m in ("light", "dark")]) for f in fams}
        order = {f: min(c.get("order", 50) for c in configs.values() if c.get("family") == f) for f in fams}
        free = [f for f in sorted(fams) if order[f] == 50]
        pinned = sorted((f for f in fams if order[f] != 50), key=lambda f: (order[f], f))
        d = lambda a, b: float(np.linalg.norm(vec[a] - vec[b]))
        best, cost = free, math.inf
        for start in free:   # gierige Kette von jedem Start aus, die kürzeste gewinnt (bis zum ersten festen Streifen)
            path, rest = [start], set(free) - {start}
            while rest:
                path.append(min(sorted(rest), key=lambda r: d(path[-1], r)))
                rest.remove(path[-1])
            c = sum(d(a, b) for a, b in zip(path, path[1:] + pinned[:1]))
            if c < cost:
                best, cost = path, c
        for c in configs.values():
            if c.get("category") == cat and c.get("family") in best:
                c["order"] = 50 + best.index(c["family"]) / 100


ANIM_FILES = ("anim.js", "pixelfx.js", "pixelfx.LICENSE")   # Animationen im Browser ([anim] im Stil), neben jede Seite


def strip_anim(text):
    """Stil-TOML ohne [anim] samt Kommentar- und Leerzeilen direkt darüber: [anim] läuft nur im Browser und zählt nicht
    zum Fingerabdruck der Kacheln. Stile ohne [anim] bleiben Zeichen für Zeichen gleich (sonst rendert alles neu)."""
    return re.sub(r"(?m)(?:^[ \t]*\r?\n)*(?:^[ \t]*#.*\r?\n)*^\[anim(?:\.[^\]]*)?\][^\n]*\n(?:(?!\[).*\n?)*", "", text)


def anim_cfg(meta, style, off=False, points=None, points_b=None, old_fx=None):
    """[anim] im Stil für die Seite (config.json -> vendor/anim.js), None ohne. candles: Optionen der pixelfx-Kerze plus
    points = [[lat, lon], …] von candles() (Quelle candles im gebauten Stil, sonst die übergebenen points).
    breath: Optionen des Drachenfeuers plus points aus den Figuren mit feuer (points_b: aus dem letzten Lauf).
    figfx: Liste von Effekten an Figuren ({ names, fx, … }), je Regel points = [[lat, lon, gespiegelt], …] aller Figuren
    aus names (old_fx: figfx aus dem letzten Lauf, für --reindex ohne gebauten Stil).
    off (8 Bit, Nur-Straßen): keine Animationen."""
    an = dict(meta.get("anim", {}))
    if not an or off:
        return None
    if "candles" in an:
        feats = style.get("sources", {}).get("candles", {}).get("data", {}).get("features", [])
        an["candles"] = dict(an["candles"], points=[f["geometry"]["coordinates"][::-1] for f in feats] if feats else points or [])
    if "breath" in an:   # Feuer speiende Drachen: [lat, lon, Maul x, y, Grad, gespiegelt] je Figur mit feuer (fig_cell())
        feats = style.get("sources", {}).get("figures", {}).get("data", {}).get("features", [])
        pts = [f["geometry"]["coordinates"][::-1] + list(FIG_MAUL[f["properties"]["f"].split("-")[1]]) + [f["properties"]["f"].endswith("-m")]
               for f in feats if f["properties"].get("feuer")]
        an["breath"] = dict(an["breath"], points=pts if feats else (points_b or []), unit=meta.get("figures", {}).get("size", 48) / 64)
    if "figfx" in an:   # Wasserwesen, Irrlicht, Gespenst (Nutzerwunsch 2026-12-01): Effekt an jeder Figur aus names
        feats = style.get("sources", {}).get("figures", {}).get("data", {}).get("features", [])
        unit = meta.get("figures", {}).get("size", 48) / 64
        an["figfx"] = [dict(r, unit=unit, points=[f["geometry"]["coordinates"][::-1] + [f["properties"]["f"].endswith("-m")] for f in feats
                                                   if any(f["properties"]["f"].startswith(f"fig-{n}-") for n in r["names"])]
                            if feats else ((old_fx or [])[k]["points"] if k < len(old_fx or []) else []))
                       for k, r in enumerate(an["figfx"])]
    return an


def set_anim(out, cfg, anim):
    """anim in eine fertige Variante schreiben, ohne die Kacheln anzufassen: config.json, eigene Seite, variants.js."""
    if cfg.get("anim") == anim:
        return
    cfg["anim"] = anim
    (out / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))
    if (out / "index.html").exists():
        write_page(out, dict(cfg, font_url=marker_font(cfg["marker"].get("font") or cfg.get("font", ""), out)))
    write_previews(out.parent)


def refresh_anim(a, style_file, out, mb, font):
    """--missing überspringt vorhandene Varianten; [anim] trotzdem aktuell halten. Kerzenplätze brauchen den gebauten Stil
    (candles()), daher build_style() nur bei [anim] candles."""
    if not (out / "config.json").exists():
        return
    meta, cfg = tomllib.loads(Path(style_file).read_text()), json.loads((out / "config.json").read_text())
    if not meta.get("anim") and not cfg.get("anim"):
        return
    style = (build_style(style_file, font, (a.lat, a.lon), a.pixel, (mb, bbox(a.lat, a.lon, a.radius + 1)))[0]
             if {"candles", "breath", "figfx"} & set(meta.get("anim", {})) and not a.pixel else {})
    set_anim(out, cfg, anim_cfg(meta, style, a.pixel))


def write_previews(outdir):
    """Vorschauseite (index.html = streifen.html) + variants.js (Titel und Konfiguration aller Varianten) nach outdir."""
    for old in ("compare.html", "streifen.html"):  # frühere Vorschauseiten
        (outdir / old).unlink(missing_ok=True)
    shutil.copy(ROOT / "vendor" / "streifen.css", outdir / "streifen.css")  # Tailwind, gebaut mit npm run css
    shutil.copytree(ROOT / "vendor" / "leaflet", outdir / "leaflet", dirs_exist_ok=True)
    for f in ("manifest.webmanifest", "icon-180.png", "icon-512.png", *ANIM_FILES):  # iPhone: Web-App vom Home-Bildschirm = Vollbild
        shutil.copy(ROOT / "vendor" / f, outdir / f)
    names = sorted(d.name for d in outdir.iterdir() if (d / "config.json").exists())
    configs = {n: json.loads((outdir / n / "config.json").read_text()) for n in names}
    for c in configs.values():  # Marker in der Schrift des Stils (oder [marker] font)
        c["font_url"] = marker_font(c.get("marker", {}).get("font") or c.get("font", ""), outdir)
        st = ROOT / "styles" / f"{c['style']}.toml"  # Grundfarbe: färbt in der Einzelansicht die Safari-Leisten
        if st.exists():
            c["bg"] = tomllib.loads(st.read_text()).get("paint", {}).get("background", {}).get("background-color")
    colour_order(outdir, configs)
    titles = {n: c["title"] for n, c in configs.items()}
    (outdir / "variants.js").write_text(
        f"const VARIANTS = {json.dumps(names)};\n"
        f"const TITLES = {json.dumps(titles, ensure_ascii=False)};\n"
        f"const CONFIGS = {json.dumps(configs, ensure_ascii=False)};\n")
    index = outdir / "index.html"
    if not index.exists() or "variants.js" in index.read_text():  # fremde index.html (--out in eine Website) nie überschreiben
        html = (ROOT / "streifen.html").read_text()
        for f in ("streifen.css", "variants.js", "anim.js", "pixelfx.js"):  # Inhalts-Hash in der URL: sonst mischt Safari neue Seite mit altem Cache
            v = hashlib.sha256((outdir / f).read_bytes()).hexdigest()[:8]
            html = html.replace(f'"{f}"', f'"{f}?v={v}"')
        index.write_text(html)


def reindex(outdir, label=None):
    """config.json (und ggf. index.html) aller Varianten aus den aktuellen Stil-Dateien neu schreiben, ohne Rendern."""
    for d in sorted(outdir.iterdir()):
        conf, page = d / "config.json", d / "index.html"
        if conf.exists():
            cfg = json.loads(conf.read_text())
        elif page.exists():  # ältere Ausgabe ohne config.json
            cfg = json.loads(re.search(r"const c = (\{.*\});", page.read_text())[1])
        else:
            continue
        st = ROOT / "styles" / f"{cfg['style']}.toml"
        if not st.exists():
            continue
        meta = tomllib.loads(st.read_text())
        cfg.update(category=meta.get("category", "standard"), mode=meta.get("mode", "light"),
                   family=meta.get("family", meta.get("title", st.stem)),
                   attribution=", ".join(filter(None, [meta.get("attribution", ""), *cfg.get("credits", [cfg.get("lod2")])])),
                   order=meta.get("order", 50), overlay=meta.get("overlay"),
                   marker=dict(meta.get("marker", {"type": "leaflet"}),
                               label=label or cfg.get("marker", {}).get("label", "hier")),
                   title=f"{meta.get('title', st.stem)} · {cfg['font']}",
                   anim=anim_cfg(meta, {}, cfg.get("pixel"),   # Kerzenplätze aus dem letzten Lauf
                                 ((cfg.get("anim") or {}).get("candles") or {}).get("points"),
                                 ((cfg.get("anim") or {}).get("breath") or {}).get("points"),
                                 (cfg.get("anim") or {}).get("figfx")))
        conf.write_text(json.dumps(cfg, ensure_ascii=False))
        if page.exists():
            write_page(d, dict(cfg, font_url=marker_font(cfg["marker"].get("font") or cfg.get("font", ""), d)))
    write_previews(outdir)


@contextmanager
def tileserver(style, tag, mb):
    """tileserver-gl mit diesem Stil starten; liefert die Basis-URL, stoppt den Container danach."""
    built = DATA / f"style-{tag}.json"
    built.write_text(json.dumps(style, ensure_ascii=False))
    # Renderer-Pools je Start nach freiem Speicher (gemessen 2026-11-29 auf ionos, Stadtlichter z16 @2x: ~170 MB Grundlast
    # + ~25 MB je Renderer; 100 MB angesetzt, weil der Speicher über lange Läufe wächst). Mehr Renderer als Kerne
    # brachten nichts (8 statt 2 auf 2 Kernen: 2,3 statt 1,6 s). Feste 4/4/2 hatten --site auf ionos in OOM getrieben.
    n = by_memory(100)
    cfg = json.loads((ROOT / "style" / "config.json").read_text())
    cfg["options"]["minRendererPoolSizes"] = cfg["options"]["maxRendererPoolSizes"] = [n, n, max(1, n // 2)]
    cfg["options"]["maxSize"] = BLOCK * 512   # Blöcke, siehe cutter(); zählt Retina-Pixel
    rel = style.get("metadata", {}).get("relief")   # add_relief(): Schummerung als zweite Datenquelle
    if rel:
        cfg["data"]["relief"] = {"mbtiles": "relief.mbtiles"}
    conf = DATA / f"config-{tag}.json"
    conf.write_text(json.dumps(cfg))
    name = f"tiles-{PORT}"
    run("podman", "run", "-d", "--rm", "--replace", "--name", name,  # --replace: Rest eines abgebrochenen Laufs
        "-p", f"127.0.0.1:{PORT}:8080",
        "-v", f"{ROOT / 'style'}:/data:Z", "-v", f"{mb}:/data/tiles.mbtiles:ro,Z",
        *(["-v", f"{DATA / rel}:/data/relief.mbtiles:ro,Z"] if rel else []),
        "-v", f"{built}:/data/style.json:ro,Z", "-v", f"{conf}:/data/config.json:ro,Z",
        TILESERVER, "--config", "/data/config.json")
    try:
        for _ in range(300):  # bis 60 s; Start dauert meist < 1 s
            try:
                fetch(f"http://127.0.0.1:{PORT}/health", tries=1)
                break
            except (OSError, http.client.HTTPException):
                time.sleep(0.2)
        else:
            sys.exit("tileserver-gl startet nicht: podman logs " + name)
        yield f"http://127.0.0.1:{PORT}/styles/map"
    finally:
        subprocess.run(["podman", "stop", name], capture_output=True)


def regenerate(root):
    """--regenerate (Nutzerwunsch 2026-11-26): gerenderte Stile in root (site/ oder out/) nummeriert auflisten, Nummern
    einlesen und deren Ordner (alle Schriften/8-Bit-Varianten des Stils) löschen; der folgende Lauf baut sie neu."""
    by = {}
    for c in sorted(root.glob("*/config.json")):
        by.setdefault(json.loads(c.read_text()).get("style", c.parent.name), []).append(c.parent)
    names = sorted(by)
    if not names:
        sys.exit(f"keine gerenderten Stile in {root}")
    for i, n in enumerate(names, 1):
        print(f"{i:3}  {n:24} {', '.join(d.name for d in by[n])}")
    try:
        nums = [int(x) for x in input("Neu erstellen (Nummern, mit Komma oder Leerzeichen getrennt): ").replace(",", " ").split()]
    except (ValueError, EOFError):
        sys.exit("ungültige Eingabe, nur ganze Zahlen")
    if bad := [n for n in nums if not 1 <= n <= len(names)]:
        sys.exit(f"keine solche Nummer: {', '.join(map(str, bad))}")
    for n in dict.fromkeys(nums):
        for d in by[names[n - 1]]:
            shutil.rmtree(d)
        print(f"gelöscht: {names[n - 1]}")


def build_site(a):
    """Öffentliche Vorschau nach site/ (GitHub Pages): Einstellungen aus site.toml, je Stil die Schriften seiner Gruppe."""
    cfg = tomllib.loads((ROOT / "site.toml").read_text())
    mb = ensure_mbtiles(cfg["area"])
    s = argparse.Namespace(**vars(a))
    s.lat, s.lon, s.label, s.zoom = cfg["lat"], cfg["lon"], cfg["label"], cfg["zoom"]
    s.radius, s.viewport, s.retina = cfg["radius"], cfg["viewport"], cfg["retina"]
    s.detail_from, s.detail_radius = 99, cfg["radius"]  # kein Detailbereich
    site = ROOT / "site"
    site.mkdir(exist_ok=True)
    wanted, jobs = set(), []
    for st in sorted((ROOT / "styles").glob("*.toml")):
        meta = tomllib.loads(st.read_text())
        cat = meta.get("category", "standard")
        if meta.get("family") in cfg.get("exclude", []):  # nur README, nicht auf der öffentlichen Vorschau
            continue
        # Schriften der Gruppe, dazu für Gruppen/Familien in pixel = [...] eine 8-Bit-Variante (Schalter "8 Bit")
        site_fonts = [meta["site_font"]] if "site_font" in meta else cfg["fonts"][cat]  # z. B. Phosphor: VT323
        variants = [(f, False) for f in site_fonts]
        variants += [("Silkscreen", 4)] if {cat, meta.get("family")} & set(cfg.get("pixel", [])) else []
        for font, s.pixel in variants:
            suffix = "-8bit" if s.pixel else ""
            out = site / f"{st.stem}-{font.lower().replace(' ', '-')}{suffix}"
            wanted.add(out)
            done = out / "config.json"
            keep = a.missing and done.exists()
            old = json.loads(done.read_text()) if keep else {}
            z0, z1 = map(int, s.zoom.split("-"))  # neue Zoomstufe/@2x: fehlende Kacheln ergänzen
            if keep and (old.get("retina"), old.get("zmin"), old.get("zmax"), sum(old.get("bounds", []), [])) \
                    == (s.retina, z0, z1, list(bbox(s.lat, s.lon, s.radius))):  # neuer Radius: Randkacheln ergänzen
                refresh_anim(s, st, out, mb, font)
                continue
            jobs.append((st, out, font, s.pixel, keep))
    t0 = time.time()
    for i, (st, out, font, s.pixel, keep) in enumerate(jobs):
        status(stil=f"{i + 1}/{len(jobs)}" + (f" ETA {time.strftime('%H:%M', time.localtime(eta))}" if i else ""))
        render(s, st, out, mb, font, standalone=False, keep=keep)  # keep: nur fehlende Kacheln (z. B. @2x)
        eta = t0 + (time.time() - t0) / (i + 1) * len(jobs)  # ponytail: Mittel über alle Stile, Aquarell/CMYK dauern länger
        print(f"== {i + 1} von {len(jobs)} Stilen fertig, ETA {time.strftime('%H:%M', time.localtime(eta))}", flush=True)
    for old in site.glob("*/config.json"):              # Varianten aus früheren site.toml-Ständen (andere Schrift/Ort)
        if old.parent not in wanted:
            shutil.rmtree(old.parent)
    write_previews(site)
    (site / ".nojekyll").touch()                          # GitHub Pages: Dateien unverändert ausliefern
    size = sum(f.stat().st_size for f in site.rglob("*") if f.is_file())
    print(f"site/: {size / 1e6:.0f} MB")


def quantize(data, colors):
    """PNG auf eine Palette reduzieren (pngquant, ohne Dithering). --speed 4 statt 1 (2026-11-26, 248 Kacheln, 32 Farben):
    38 % schneller, 0,4 % größer, RMSE 0,873 statt 0,860 %."""
    return subprocess.run(["pngquant", str(colors), "--nofs", "--strip", "--speed", "4", "-"],
                          input=data, capture_output=True, check=True).stdout


def optimize(files):
    """PNGs verlustfrei nachkomprimieren (oxipng, falls installiert), nach dem Stoppen des Containers.
    Gemessen (8 Kerne, 652 Kacheln): -o 1 spart 5,6 % in 5 s, -o 2 7,2 % in 11–13 s; oxipng belegt ~6,5 Kerne,
    parallel zum nächsten Stil gewinnt man daher nichts. 32 Farben + oxipng so groß wie 24 Farben ohne, aber genauer."""
    files = [str(f) for f in files]
    if OXIPNG and files:
        subprocess.run([OXIPNG, "-q", "-o", "1", "--strip", "safe", *files], check=True)


def marker_font(font, dest):
    """Schriftdatei für den Marker nach dest/fonts/<schrift>/: die unveränderte Originaldatei (Fett, bei Pixelschriften
    Normal; variable Schriften ganz) samt Lizenzdateien. Keine Teilmenge: das wäre nach der OFL eine veränderte Fassung,
    und viele Schriften haben einen reservierten Namen. Gibt die URL relativ zu dest zurück."""
    cfg = font_config().get(font)
    if not cfg:
        return None
    src = ROOT / "fonts-src" / cfg["Regular" if cfg.get("group") == "pixel" else "Bold"]["file"]
    d = dest / "fonts" / font.lower().replace(" ", "-")
    d.mkdir(parents=True, exist_ok=True)
    for f in [src] + [f for f in src.parent.iterdir() if re.match(r"(OFL|LICEN[CS]E|GUST)", f.name, re.I)]:
        if not (d / f.name).exists():
            shutil.copy(f, d / f.name)
    return f"fonts/{d.name}/{src.name}"


OXIPNG = shutil.which("oxipng") or shutil.which(str(Path.home() / ".cargo/bin/oxipng"))


@functools.lru_cache(maxsize=None)
def parent(url):
    """Elternkachel für --pixel; jede wird von vier Kindern (und @2x) gebraucht."""
    return fetch(url)


BLOCK = 12   # Kacheln je Kante eines Blocks (cutter()); @2x 6144 px, dekodiert ~110 MB


def cutter(base, jobs):
    """Kacheln mit Beschriftung aus großen Blöcken schneiden (Nutzerwunsch 2027-01-01): tileserver-gl platziert Namen je
    Kachel, an den Rändern waren sie deshalb abgeschnitten ("Kriemhil|dstraße"). Innerhalb eines Blocks (ein Bild der
    Static-API, pixelgleich mit den Kacheln) gibt es keine Nähte; BLOCK Kacheln reichen für die öffentliche Vorschau,
    größere Gebiete haben nur noch zwischen den Blöcken welche (Aufträge dann nach get.order sortieren). tileMargin von tileserver-gl genügt nicht, damit
    platziert weiter jede Kachel für sich. jobs: alle (z, x, y, Suffix), die gebraucht werden; liefert get(z, x, y, Suffix) -> PIL-Bild."""
    from PIL import Image
    span, locks = {}, {}
    for z, x, y, sfx in jobs:
        a = span.setdefault((z, sfx), [x, y, x, y])
        a[:] = min(a[0], x), min(a[1], y), max(a[2], x), max(a[3], y)

    @functools.lru_cache(maxsize=3)
    def block(z, sfx, x, y, w, h):
        n = 2 ** z
        lon = (x + w / 2) / n * 360 - 180
        lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + h / 2) / n))))
        data = fetch(f"{base}/static/{lon:.9f},{lat:.9f},{z}/{w * 256}x{h * 256}{sfx}.png")
        im = Image.open(io.BytesIO(data))
        im.load()
        return im

    def place(z, x, y, sfx):   # Block einer Kachel: Ecke und Größe
        x0, y0, x1, y1 = span[z, sfx]
        n = BLOCK * 2 // max(2, int(sfx[1:2] or 1))   # @3x (8 Bit): 8, sonst sprengt das Bild die GL-Grenze (8192 px)
        bx, by = x0 + (x - x0) // n * n, y0 + (y - y0) // n * n
        return bx, by, min(n, x1 - bx + 1), min(n, y1 - by + 1)

    def get(z, x, y, sfx):
        bx, by, w, h = place(z, x, y, sfx)
        with locks.setdefault((z, sfx, bx, by), threading.Lock()):   # jeden Block nur einmal holen
            im = block(z, sfx, bx, by, w, h)
        s = im.width // w
        return im.crop(((x - bx) * s, (y - by) * s, (x - bx + 1) * s, (y - by + 1) * s))
    get.order = lambda j: (j[0], j[3], *place(*j))   # Sortierschlüssel: blockweise abarbeiten, sonst wird oft neu geholt
    return get


def png(im, fmt="PNG"):
    buf = io.BytesIO()
    im.save(buf, fmt, **({"compress_level": 1} if fmt == "PNG" else {"quality": 80}))
    return buf.getvalue()


def ihash(a, b, seed):
    """Zufallswert 0..1 je ganzzahligem Gitterpunkt (a, b): Grundlage von vnoise(), direkt für Werte je Rasterzelle."""
    n = (a * 73856093 ^ b * 19349663 ^ seed * 83492791) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return (n ^ (n >> 16)) / 0xFFFFFFFF


def vnoise(u, v, seed):
    """Wertrauschen 0..1 an Weltkoordinaten (u, v in Zellen): Gitterwerte per Integer-Hash, weich interpoliert;
    gleiche Koordinate = gleicher Wert, daher nahtlos über Kachelgrenzen (stain_png, watercolor)."""
    import numpy as np
    i, j = np.floor(u).astype(np.int64), np.floor(v).astype(np.int64)
    fu, fv = u - i, v - j
    fu, fv = fu * fu * (3 - 2 * fu), fv * fv * (3 - 2 * fv)
    h = lambda a, b: ihash(a, b, seed)
    top = h(i, j) * (1 - fu) + h(i + 1, j) * fu
    bot = h(i, j + 1) * (1 - fu) + h(i + 1, j + 1) * fu
    return top * (1 - fv) + bot * fv


def stain_png(data, x, y, cfg):
    """Altersflecken in die Kachel einbacken (stains im Stil, Versuch): Wertrauschen in globalen Pixelkoordinaten der
    Zoomstufe, daher nahtlos über Kachelgrenzen; je Zoomstufe gleich groß auf dem Bildschirm (andere Stufe = anderes
    Blatt). Fleckenfarbe multipliziert (blend = "patina": Grünspan-Kruste, "aurora": Nordlicht, "dunst": Rauchschwaden),
    Stärke cfg["strength"]; danach wie immer pngquant."""
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB")
    size = im.size[0]
    yy, xx = np.mgrid[0:size, 0:size] * (256 / size)
    gx, gy = x * 256 + xx, y * 256 + yy

    noise = vnoise
    def fbm(u, v):  # Fleckenfeld 0..1; Fleckengröße in px (× scale), feinere Oktaven fransen die Ränder aus
        n, tot, amp = 0, 0, 1
        for cell in (640, 320, 160, 80, 40):
            cell *= cfg.get("scale", 1)
            n, tot, amp = n + amp * noise(u / cell, v / cell, round(cell)), tot + amp, amp * .5
        return n / tot
    n, tot = fbm(gx / cfg.get("stretch", 1), gy), 1   # stretch > 1: Flecken waagerecht gezogen (Rauchschwaden)
    a = np.clip((n / tot - cfg.get("threshold", .55)) * cfg.get("edge", 4), 0, 1)[..., None] * cfg.get("strength", .35)  # edge: Randschärfe
    col = np.array([int(cfg.get("color", "#8c642d")[i:i + 2], 16) for i in (1, 3, 5)]) / 255
    if cfg.get("blend") == "patina":  # Grünspan (Kupferplatte, nach Fotos oxidierter Kupferplatten): körnige Kruste in hellem
        # Türkis bis Grün, die in den Zonen dicht ist und zum Rand in Krümel zerfällt (Lücken lassen die Linien durch),
        # ringsum ein rostiger Saum; Farben mit eigener Helligkeit, damit es auf dunklem Grund leuchtet
        px = np.asarray(im, float)
        z = n / tot - cfg.get("threshold", .55)          # > 0: Zone
        grain = sum(noise(gx / c, gy / c, round(7 + 10 * c)) * w for c, w in ((1.5, .5), (4, .3), (12, .2)))   # Korn, 0..1
        zone = np.clip(z * cfg.get("edge", 4), 0, 1)
        if cfg.get("drips"):  # Grünspan läuft in Rinnsalen nach unten (Nutzerfoto 2026-11-25): Zone von weiter oben,
            # nur in schmalen Spalten (Rauschen über x), je länger, desto dünner; drips = größte Länge in px.
            # Fleckenfeld einmal mit Rand nach oben berechnet und zeilenweise verschoben (12× fbm kostete 4 min)
            d = int(cfg["drips"] * size / 256)
            ey, ex = np.mgrid[-d:size, 0:size] * (256 / size)
            far = np.clip((fbm(x * 256 + ex, y * 256 + ey) - cfg.get("threshold", .55)) * cfg.get("edge", 4), 0, 1)
            col = noise(gx / 6, np.full_like(gx, 5.5), 41) * .65 + noise(gx / 2, np.full_like(gx, 3.5), 43) * .35
            for k in range(1, d + 1, max(1, d // 24)):
                zone = np.maximum(zone, far[d - k:d - k + size] * (col > .45 + .25 * k / d) * (1.15 - .3 * k / d))
        crust = np.clip((zone * .75 + grain - 1.05) * 6, 0, 1)[..., None] * cfg.get("strength", .35)
        hue = noise(gx / 30, gy / 30, 99)[..., None]       # Türkis ↔ Grün, fleckig
        hexc = lambda h: np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], float)
        green = hexc(cfg.get("color", "#40bfae")) * (1 - hue) + hexc(cfg.get("color2", "#6a9a52")) * hue
        rust = (np.clip(1 - np.abs(z + .02) * 45, 0, 1) * np.clip(grain * 2 - .6, 0, 1))[..., None] * .5   # Saum um die Zone
        px = px * (1 - rust) + hexc(cfg.get("rust", "#b0582a")) * rust
        out = np.clip(px * (1 - crust) + green * crust, 0, 255)
    elif cfg.get("blend") == "aurora":  # Nordlicht (Island-Partner, Nutzerwunsch 2026-11-25): Lichtvorhänge in Bändern alle
        # ~900 px, die sich schlängeln; unten scharfe helle Kante in color (grün), nach oben ausblassend zu color2
        # (violett), feine senkrechte Strahlen, nicht überall gleich stark; aufhellend (screen), sonst verschwindet es
        s = cfg.get("scale", 1)
        wob = ((noise(gx / (520 * s), np.full_like(gx, 3.5), 11) - .5) * 420 + (noise(gx / (150 * s), np.full_like(gx, 1.5), 13) - .5) * 120) * s
        v = (gy + wob) / (900 * s)
        band = np.floor(v)
        r = v - band                                     # 0 oben … 1 Unterkante
        ray = noise(gx / (7 * s), band * 7.3, 21) * .6 + noise(gx / (23 * s), band * 5.1, 23) * .4   # Strahlen, 0..1
        reach = 1.2 + 5 * (1 - ray)                      # helle Strahlen reichen weit nach oben, dunkle kaum
        glow = (r ** reach + .8 * r ** 14) * np.clip((1 - r) * 18, 0, 1) * (.25 + .75 * ray)   # + heller Saum unten
        env = np.clip(noise((gx + band * 977) / (650 * s), band * 3.1, 31) * 1.8 - .45, 0, 1)
        a = (glow * env)[..., None] * cfg.get("strength", .35)
        hexc = lambda h: np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], float)
        t = (r ** 3)[..., None]
        light = hexc(cfg.get("color", "#4af0a0")) * t + hexc(cfg.get("color2", "#a070f0")) * (1 - t)
        px = np.asarray(im, float)
        out = np.clip(255 - (255 - px) * (1 - a * light / 255), 0, 255)
    elif cfg.get("blend") == "dunst":  # Rauch und Dunst (Grimdark, Nutzerwunsch 2026-11-28): waagerecht gezogene Schwaden in
        # color deckend über die Karte gemischt (hellt dunklen Grund auf, trübt hellen)
        out = np.asarray(im, float) * (1 - a) + col * 255 * a
    else:
        out = np.asarray(im, float) * (1 - a * (1 - col))
    buf = io.BytesIO()
    Image.fromarray(out.round().astype(np.uint8)).save(buf, "PNG")
    return buf.getvalue()


def watercolor(img, ox, oy, k, cfg, z=None):
    """Wasserfarben (watercolor im Stil, Aquarell; nach dem Vorbild von Stamen Watercolor): img = RGB 0..1 der Karte
    ohne Beschriftung, ox/oy = Weltkoordinate (256er-Pixel der Zoomstufe) der linken oberen Ecke, k = Bildpixel je
    Weltpixel (@2x: 2). Alles Rauschen hängt an Weltkoordinaten, daher nahtlos, solange img rundum Rand hat (Nachbarn).
    1. Ränder ausfransen: Bild um Rauschen verschoben (warp, Weltpixel)
    2. leicht verwaschen, dann als Pigmentdichte A = -ln(Helligkeit) gerechnet (Papier ~ 0, mehr Farbe = mehr A)
    3. Pigment sammelt sich an den Rändern jeder Fläche (edge): A dort höher, beidseits, nach innen auslaufend
    4. ungleichmäßiger Auftrag (wash) in großen Wolken, Körnung (grain) im Pigment, Papierstruktur (paper)
    5. Wassertropfen (drops > 0, water_drops())"""
    import numpy as np
    from scipy import ndimage
    h, w, _ = img.shape
    yy, xx = np.mgrid[0:h, 0:w]
    gx, gy = ox + xx / k, oy + yy / k
    def fbm(s, seed):  # grobes Rauschen (Ränder, Wolken) auf jedem 4. Pixel, dann hochgerechnet: 16× weniger Arbeit
        q = lambda v: v[::4, ::4]
        n = sum(vnoise(q(gx) / (s * f), q(gy) / (s * f), seed + i) * a
                for i, (f, a) in enumerate(((1, .6), (.4, .28), (.15, .12))))
        return ndimage.zoom(n, 4, order=1)[:h, :w] if n.shape[0] * 4 >= h and n.shape[1] * 4 >= w else \
            np.pad(ndimage.zoom(n, 4, order=1), ((0, h), (0, w)), mode="edge")[:h, :w]
    amp, ws = cfg.get("warp", 3) * k, cfg.get("warp_scale", 30)
    dx, dy = (fbm(ws, 51) - .5) * 2 * amp, (fbm(ws, 61) - .5) * 2 * amp
    img = np.stack([ndimage.map_coordinates(img[..., c], [yy + dy, xx + dx], order=1, mode="nearest")
                    for c in range(3)], -1)
    img = ndimage.gaussian_filter(img, (cfg.get("soft", .7) * k, cfg.get("soft", .7) * k, 0))
    A = -np.log(np.clip(img, 1 / 255, 1))
    # Rand: Farbabstand zur weichgezeichneten Umgebung, groß an Flächenrändern, klingt über ~edge_width aus
    ew = cfg.get("edge_width", 3) * k
    e = np.clip(np.abs(img - ndimage.gaussian_filter(img, (ew, ew, 0))).sum(-1) * 6, 0, 1)
    e = ndimage.gaussian_filter(e, ew / 3)[..., None]
    wash = 1 + (fbm(cfg.get("wash_scale", 160), 71) - .5) * 2 * cfg.get("wash", .35)
    grain = (vnoise(gx / 1.3, gy / 1.3, 81) * .6 + vnoise(gx / 4, gy / 4, 82) * .4 - .5)
    A = A * (1 + cfg.get("edge", 1.2) * e) * wash[..., None] * (1 + grain[..., None] * cfg.get("grain", .5))
    A += np.clip(grain, 0, None)[..., None] * cfg.get("paper", .05)
    if cfg.get("drops"):
        A = A * water_drops(gx, gy, cfg)[..., None]
    return np.exp(-A)


def water_drops(gx, gy, cfg):
    """Wassertropfen vom Pinsel (drops im watercolor-Stil, Nutzerwunsch 2026-11-26): Faktor auf die Pigmentdichte.
    Weltfestes Zellraster (drop_cell Weltpixel), je Zelle mit Wahrscheinlichkeit drops ein Tropfen an zufälliger Stelle,
    Radius drop_size × Zelle (höchstens 1 Zelle, daher reichen die 3×3 Nachbarzellen). Rand mit Rauschen ausgefranst;
    innen Farbe ausgewaschen (drop_out, fleckig), verdrängtes Pigment als dunkler Saum am Rand (drop_ring)."""
    import numpy as np
    cell = cfg.get("drop_cell", 140)
    lo, hi = cfg.get("drop_size", [.25, .6])
    rag = (vnoise(gx / 9, gy / 9, 91) - .5) * .35 + (vnoise(gx / 3, gy / 3, 92) - .5) * .12
    ci, cj = np.floor(gx / cell).astype(np.int64), np.floor(gy / cell).astype(np.int64)
    # Zufallswerte je Zelle nur für die wenigen vorkommenden Zellen berechnen, dann aufs Bild verteilen
    # (vorher je Pixel: 36 Rauschfelder in Bildgröße, 85 % der Zeit von watercolor())
    ui, ii = np.unique(ci, return_inverse=True)
    uj, jj = np.unique(cj, return_inverse=True)
    ii, jj = ii.reshape(ci.shape), jj.reshape(cj.shape)
    f = np.full(gx.shape, 9.0)
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            I, J = np.meshgrid(ui + di, uj + dj)   # kleines Gitter der Nachbarzellen
            cell_of = lambda v: v[jj, ii]
            on = cell_of(ihash(I, J, 93) < cfg["drops"])
            cx, cy = cell_of((I + .15 + .7 * ihash(I, J, 94)) * cell), cell_of((J + .15 + .7 * ihash(I, J, 95)) * cell)
            r = cell_of((lo + (hi - lo) * ihash(I, J, 96)) * cell)
            f = np.where(on, np.minimum(f, np.hypot(gx - cx, gy - cy) / r), f)
    f = f + rag   # ausgefranster Rand
    inside = np.clip((1 - f) / .15, 0, 1)   # weicher Übergang nach innen
    mottle = .7 + .6 * vnoise(gx / 14, gy / 14, 97)   # nicht gleichmäßig ausgewaschen
    ring = np.exp(-((f - 1) / cfg.get("drop_rim", .05)) ** 2)
    return (1 - cfg.get("drop_out", .6) * inside * np.clip(mottle, 0, 1)) * (1 + cfg.get("drop_ring", .8) * ring)


def halftone(img, ox, oy, k, cfg, z=17):
    """Druckraster (halftone im Stil, CMYK; Nutzerwunsch 2026-11-26 mit CMYK-Rasterbildern): jede Farbe der Karte
    in Druckfarben zerlegt, jede Farbe als eigenes Punktraster unter ihrem Winkel (Gelb 0°, Cyan 15°, Schwarz 45°,
    Magenta 75° wie im Offsetdruck, daher Rosetten), Punktgröße nach Farbmenge, volle Fläche ab ~100 % (Straßen in
    kräftigen Farben bleiben durchgehend), Platten je um offset Weltpixel versetzt (Passer), übereinander gedruckt.
    mode = "cmyk": Tinte auf Papier (paper), multipliziert. mode = "light": drei Leuchtfarben auf schwarzem Karton,
    hellen auf (screen). inks = { c, m, y[, k] } ersetzt die Druckfarben. Raster weltfest (ox/oy wie watercolor()), nahtlos;
    Rasterweite pitch (Weltpixel bei z17), je Zoomstufe darunter pitch_step feiner. Volltöne (eine Platte > fine_from)
    im feinen Raster (fine × pitch, Farbmenge höchstens fine_amount), damit auch Straßen aus Punkten bestehen.
    soft: Punktkante als radialer Verlauf, Breite in Rasterzellen (0 = harte Kante, 1 px).
    Unregelmäßig wie gedruckt (Nutzerwunsch 2026-11-26 mit Foto eines Druckrasters; alle Standard 0 = exakt):
    jitter = Punktmitte verschoben (Anteil der Rasterzelle), size_jitter = Punktgröße ± (Anteil), ragged = ausgefranster
    Rand (Weltpixel), grain = fleckiger Farbauftrag im Punkt (Anteil). Alles hängt an Weltkoordinaten bzw. Rasterzelle."""
    import numpy as np
    from scipy import ndimage
    h, w, _ = img.shape
    yy, xx = np.mgrid[0:h, 0:w]
    gx, gy = ox + xx / k, oy + yy / k
    hexc = lambda c: np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)]) / 255
    pitch = max(2, cfg.get("pitch", 6) + cfg.get("pitch_step", 1) * ((z or 17) - 17))
    light = cfg.get("mode", "cmyk") == "light"
    paper = hexc(cfg.get("paper", "#000000" if light else "#ffffff"))
    names = ("c", "m", "y")
    inks = {**({"c": "#2ec8ff", "m": "#ff48b0", "y": "#ffe14d"} if light else
               {"c": "#00a3e0", "m": "#ff3fa4", "y": "#ffe500", "k": "#231f20"}), **cfg.get("inks", {})}
    ink = {c: hexc(v) for c, v in inks.items()}
    # Farbmengen je Platte aus den echten Druckfarben (3×3-Gleichung je Pixel): Tinte in Dichten (−ln, Papier = 0),
    # Leuchtfarbe linear über Schwarz; so wird eine Fläche in Druckfarbe nur von ihrer eigenen Platte gedruckt
    if light:
        M, rhs = np.stack([ink[c] - paper for c in names], 1), img - paper
    else:
        dens = lambda v: -np.log(np.clip(v / paper, 1e-3, 1))
        M, rhs = np.stack([dens(ink[c]) for c in names], 1), dens(img)
    amt = np.clip(rhs @ np.linalg.inv(M).T, 0, 1.2)
    plates = {c: amt[..., n] for n, c in enumerate(names)}
    if not light:  # Schwarz übernimmt den gemeinsamen Anteil (Unterfarbenentfernung)
        kk = amt.min(-1) * cfg.get("black", 1)
        plates = {c: v - kk for c, v in plates.items()} | {"k": kk}
    angle = {"y": 0, "c": 15, "k": 45, "m": 75, **cfg.get("angles", {})}
    o = cfg.get("offset", 1)
    off = {"c": (o, 0), "m": (0, o), "y": (-o, 0), "k": (0, 0)}
    # Volltöne (Straßen, Wege, Bahn: eine Platte fast voll) im feinen Raster aus kleinen, getrennten Punkten (Nutzerwunsch
    # 2026-11-26), sonst wären sie durchgehende Flächen; hellere Flächen im groben Raster
    fine = (amt.max(-1) > cfg.get("fine_from", .8)).astype(float)
    fine = ndimage.gaussian_filter(fine, .5 * k) > .5   # Kanten der Linien glätten
    out = np.broadcast_to(paper, img.shape).copy()
    jit, sjit, rag_px, grain = (cfg.get(n, 0) for n in ("jitter", "size_jitter", "ragged", "grain"))
    for c, val in plates.items():
        seed = 300 + 10 * "cmyk".index(c)
        # ein Rauschfeld je Platte für ausgefransten Rand und fleckigen Auftrag (zwei Felder kosteten 3,5× Rechenzeit)
        nz = vnoise(gx / 1.3, gy / 1.3, seed) * .7 + vnoise(gx / .5, gy / .5, seed + 1) * .3 if rag_px or grain else 0
        rag = (nz - .5) * 2 * rag_px
        val = ndimage.shift(val, (off[c][1] * k, off[c][0] * k), order=1, mode="nearest")   # Passer-Versatz
        fn = ndimage.shift(fine.astype(float), (off[c][1] * k, off[c][0] * k), order=0, mode="nearest")
        near = ndimage.maximum_filter(fn, size=int(2 * k) * 2 + 1)   # grobe Punkte halten Abstand von Volltönen
        a, gain, soft = np.radians(angle[c]), cfg.get("gain", 1.1), cfg.get("soft", 0)

        def screen(pt, fine_cell, cap):
            """Punkte der Rasterweite pt: Farbmenge am Punktmittelpunkt abgelesen, damit jeder Punkt ganz oder gar nicht
            gedruckt wird (Kanten schneiden keine Punkte an, Punkte ragen wie im Druck etwas über die Kante)."""
            u, v = (gx * np.cos(a) + gy * np.sin(a)) / pt, (-gx * np.sin(a) + gy * np.cos(a)) / pt
            ru, rv = np.round(u), np.round(v)
            cx, cy = ((ru * np.cos(a) - rv * np.sin(a)) * pt - ox) * k, ((ru * np.sin(a) + rv * np.cos(a)) * pt - oy) * k
            at = lambda arr, o: ndimage.map_coordinates(arr, [cy, cx], order=o, mode="nearest")
            mine = at(fn, 0) > .5 if fine_cell else at(near, 0) <= .5   # Punkt gehört zum feinen bzw. groben Raster
            r = np.sqrt(np.clip(np.minimum(at(val, 1), cap) * gain, 0, 1.6) / np.pi)   # flächentreu; ab ~1,6 voll
            sd = seed + 5 * fine_cell   # je Platte und Raster eigene Zufallswerte je Punkt
            iu, iv = ru.astype(np.int64), rv.astype(np.int64)
            if sjit:
                r = r * (1 + (ihash(iu, iv, sd + 2) - .5) * 2 * sjit)
            ju, jv = ((ihash(iu, iv, sd + 3) - .5) * 2 * jit, (ihash(iu, iv, sd + 4) - .5) * 2 * jit) if jit else (0, 0)
            px, d = pt * k, np.hypot(u - ru - ju, v - rv - jv) + rag / pt
            # weiche Kante (soft = Breite in Rasterzellen, Nutzerwunsch 2026-11-26): radialer Verlauf um den Rand r,
            # symmetrisch, daher bleibt die Farbmenge etwa gleich; kleine Punkte erreichen nie volle Deckung (blasser Hof)
            e = max(1, soft * px)
            t = np.clip((r - d) * px / e + .5, 0, 1)
            return t * t * (3 - 2 * t) * np.clip(r * px * 2 - .5, 0, 1) * mine   # kein Staub

        # Volltöne fein (kleine, getrennte Punkte), sonst grob
        dot = np.maximum(screen(pitch, False, 9), screen(pitch * cfg.get("fine", .35), True, cfg.get("fine_amount", .85)))
        if grain:  # Farbe im Punkt nicht ganz gleichmäßig
            dot = dot * (1 - grain * nz)
        dot = dot[..., None]
        out = 1 - (1 - out) * (1 - dot * ink[c]) if light else out * (1 - dot * (1 - ink[c] / paper))
    return out


IRIS = ["#00f0ff", "#48b4ff", "#8a8cff", "#b86cff", "#f05ce8", "#ff7ab4", "#ffb894", "#9affd8"]  # Hologrammfolie


BEBAUT = ["residential", "neighbourhood", "suburb", "commercial", "industrial", "retail", "garages", "railway", "hospital",
          "school", "university", "college", "kindergarten", "stadium"]   # OMT-landuse-Klassen, in denen das Geländeraster flach bleibt


def holo_split(style, terrain=False):
    """holo im Stil (Hologramm): Karte ohne Gebäude-Zusatzebenen (nur der dunkle Grundriss "building" bleibt) und ein
    Gebäude-Durchgang: nur "building" auf Schwarz, Farbe rgb(Höhe in m, 255, 0). Kantenglättung mischt mit Schwarz,
    daher Deckung = G, Höhe = R / Deckung (holo_light()). Dazu jede Hauskante als Linie mit B = 255: Planetiler fasst
    Nachbarhäuser zu einem Objekt zusammen, in der Maske allein verschmölzen die Altstadtblöcke zu einer Fläche."""
    m, b = json.loads(json.dumps(style)), json.loads(json.dumps(style))
    for l in m["layers"]:
        if l.get("source-layer") == "building" and l["id"] != "building":
            l.setdefault("layout", {})["visibility"] = "none"
    h = ["min", ["coalesce", ["get", "render_height"], 0], 255]
    for l in b["layers"]:
        if l["type"] == "background":
            l["paint"] = {"background-color": "#000000"}
        elif l["id"] == "building":
            l["paint"] = {"fill-color": ["rgb", h, 255, 0], "fill-antialias": True}
        else:
            l.setdefault("layout", {})["visibility"] = "none"
    i = next(i for i, l in enumerate(b["layers"]) if l["id"] == "building")
    if terrain:  # bebaute Flächen in Blau unter die Gebäude (terrain_grid() hält das Raster dort flach)
        b["layers"].insert(i, {"id": "bebaut", "type": "fill", "source": b["layers"][i]["source"], "source-layer": "landuse",
                               "filter": ["in", ["get", "class"], ["literal", BEBAUT]], "paint": {"fill-color": "#0000ff"}})
        i += 1
    b["layers"].insert(i + 1, {"id": "building-kante", "type": "line", "source": b["layers"][i]["source"],
                               "source-layer": "building", "paint": {"line-color": ["rgb", h, 255, 255], "line-width": .6}})
    return m, b


def mini_split(style):
    """mini im Stil (Grimdark, Nutzerwunsch 2026-11-28): Gebäude-Durchgang für mini_paint(). Auf Schwarz: Grundriss
    rgb(255, 0, 0), darüber das versetzte Dach (building-top samt fill-translate) rgb(255, 255, 0), auf dem Dach jede
    Hauskante weiß (B = Fugen zwischen den von Planetiler zusammengefassten Häusern). Also R = Haus samt Wandstreifen,
    G = Dach, B = Fugen."""
    b = json.loads(json.dumps(style))
    roof = next(l for l in b["layers"] if l["id"] == "building-top")
    tr = roof.get("paint", {}).get("fill-translate", [0, 0])
    for l in b["layers"]:
        if l["type"] == "background":
            l["paint"] = {"background-color": "#000000"}
        elif l["id"] == "building":
            l["paint"] = {"fill-color": "#ff0000", "fill-antialias": True}
        elif l["id"] == "building-top":
            l["paint"] = {"fill-color": "#ffff00", "fill-antialias": True, "fill-translate": tr}
        else:
            l.setdefault("layout", {})["visibility"] = "none"
    i = next(i for i, l in enumerate(b["layers"]) if l["id"] == "building-top")
    b["layers"].insert(i + 1, {"id": "mini-fuge", "type": "line", "source": roof["source"], "source-layer": "building",
                               "paint": {"line-color": "#ffffff", "line-width": .8, "line-translate": tr}})
    return b


LOD2 = "https://www.opengeodata.nrw.de/produkte/geobasis/3dg/lod2_gml/lod2_gml/LoD2_32_{}_{}_1_NW.gml"   # 1-km-Kacheln
LOD2_CREDIT = "3D-Gebäude: GeoBasis NRW LoD2 (dl-de/zero-2-0)"
LOD2_MINZOOM = 15   # darunter sind Dächer zu klein für das Relief


def utm32(lat, lon):
    """WGS84 -> UTM Zone 32 (E, N) in m (Krüger-Reihe); Zahlen oder numpy-Raster."""
    import numpy as np
    f = 1 / 298.257222101
    n = f / (2 - f)
    A = 0.9996 * 6378137.0 / (1 + n) * (1 + n * n / 4 + n ** 4 / 64)
    al = (n / 2 - 2 * n * n / 3 + 5 * n ** 3 / 16, 13 * n * n / 48 - 3 * n ** 3 / 5, 61 * n ** 3 / 240)
    phi, lam = np.radians(lat), np.radians(lon - 9)
    c = 2 * math.sqrt(n) / (1 + n)
    t = np.sinh(np.arctanh(np.sin(phi)) - c * np.arctanh(c * np.sin(phi)))
    xi, eta = np.arctan2(t, np.cos(lam)), np.arctanh(np.sin(lam) / np.sqrt(1 + t * t))
    E = eta + sum(a * np.cos(2 * j * xi) * np.sinh(2 * j * eta) for j, a in enumerate(al, 1))
    N = xi + sum(a * np.sin(2 * j * xi) * np.cosh(2 * j * eta) for j, a in enumerate(al, 1))
    return 500000 + A * E, A * N


def utm32_inv(E, N):
    """UTM Zone 32 -> (lat, lon) in Bogenmaß; E, N als numpy-Felder."""
    import numpy as np
    f = 1 / 298.257222101
    n = f / (2 - f)
    A = 0.9996 * 6378137.0 / (1 + n) * (1 + n * n / 4 + n ** 4 / 64)
    beta = (n / 2 - 2 * n * n / 3 + 37 * n ** 3 / 96, n * n / 48 + n ** 3 / 15, 17 * n ** 3 / 480)
    delta = (2 * n - 2 * n * n / 3 - 2 * n ** 3, 7 * n * n / 3 - 8 * n ** 3 / 5, 56 * n ** 3 / 15)
    xi, eta = N / A, (E - 500000) / A
    x = xi - sum(b * np.sin(2 * j * xi) * np.cosh(2 * j * eta) for j, b in enumerate(beta, 1))
    y = eta - sum(b * np.cos(2 * j * xi) * np.sinh(2 * j * eta) for j, b in enumerate(beta, 1))
    chi = np.arcsin(np.sin(x) / np.cosh(y))
    return (chi + sum(d * np.sin(2 * j * chi) for j, d in enumerate(delta, 1)),
            math.radians(9) + np.arctan2(np.sinh(y), np.cos(x)))


def ears(pts):
    """Einfaches Polygon [(x, y)] ohne Schlusspunkt in Dreiecke zerlegen (Ear-Clipping) -> Indextripel."""
    cross = lambda a, b, c: (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    idx = list(range(len(pts)))
    if sum(pts[i - 1][0] * pts[i][1] - pts[i][0] * pts[i - 1][1] for i in idx) < 0:
        idx.reverse()   # gegen den Uhrzeigersinn
    out = []
    while len(idx) > 3:
        for k in range(len(idx)):
            i, j, l = idx[k - 1], idx[k], idx[(k + 1) % len(idx)]
            a, b, c = pts[i], pts[j], pts[l]
            if cross(a, b, c) > 0 and not any(
                    cross(a, b, pts[q]) >= 0 and cross(b, c, pts[q]) >= 0 and cross(c, a, pts[q]) >= 0
                    for q in idx if q not in (i, j, l)):
                out.append((i, j, l))
                del idx[k]
                break
        else:
            del idx[0]   # entartet (Punkte auf einer Linie)
    return out + [tuple(idx)] if len(idx) == 3 else out


def lod2_roofs(gml):
    """Dachflächen einer CityGML-Kachel als Dreiecke n×3×3 (Rechtswert, Hochwert, Höhe über dem Boden des Gebäudes).
    ponytail: Löcher in Dachflächen (innere Ringe) werden überzeichnet."""
    import numpy as np
    ns = {"bldg": "http://www.opengis.net/citygml/building/1.0", "gml": "http://www.opengis.net/gml"}
    rings = lambda el, kind: [np.array(p.text.split(), float).reshape(-1, 3) for p in
                              el.iterfind(f".//bldg:{kind}//gml:exterior//gml:posList", ns)]
    tris = []
    for _, el in ElementTree.iterparse(gml):
        if el.tag != "{%s}Building" % ns["bldg"]:
            continue
        roofs, ground = rings(el, "RoofSurface"), rings(el, "GroundSurface")
        if roofs:
            z0 = min(r[:, 2].min() for r in ground or roofs)
            for r in roofs:
                r = r[:-1] - (0, 0, z0)   # letzter Punkt = erster
                tris += [r[list(t)] for t in ears((r[:, :2] - r[0, :2]).tolist())]
        el.clear()
    return np.array(tris).reshape(-1, 3, 3)


def lod2_tile(e, n):
    """Dachflächen einer 1-km-Kachel, als data/lod2/*.npz gecacht (die GML sind bis ~50 MB); None = keine Kachel
    (außerhalb von NRW)."""
    import numpy as np
    cache = ROOT / "data" / "lod2" / f"{e}_{n}.npz"
    if cache.exists():
        return np.load(cache)["tris"]
    try:
        gml = fetch(LOD2.format(e, n))
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise
    tris = lod2_roofs(io.BytesIO(gml))
    cache.parent.mkdir(parents=True, exist_ok=True)
    part = cache.with_suffix(".part.npz")
    np.savez_compressed(part, tris=tris)
    part.rename(cache)
    return tris


def lod2_load(b):
    """LoD2-Dachflächen im Ausschnitt b (S, W, N, O) aus den offenen Daten von Geobasis NRW: (Dreiecke n×3×2 in
    Web-Mercator 0..1, Höhen n×3 über dem Boden in m, Normalen n×2 nach Ost und Süd); None, wenn dort nichts liegt."""
    import numpy as np
    corners = [utm32(la, lo) for la in (b[0], b[2]) for lo in (b[1], b[3])]
    span = lambda i: range(int(min(c[i] for c in corners) // 1000), int(max(c[i] for c in corners) // 1000) + 1)
    keys = [(e, n) for e in span(0) for n in span(1)]
    with ThreadPoolExecutor(WORKERS) as pool:
        parts = [t for t in pool.map(lambda key: lod2_tile(*key), keys) if t is not None and len(t)]
    if not parts:
        return None
    t = np.concatenate(parts)
    lat, lon = utm32_inv(t[..., 0], t[..., 1])
    xy = np.stack([(np.degrees(lon) + 180) / 360, (1 - np.arcsinh(np.tan(lat)) / np.pi) / 2], -1)
    h, lat = t[..., 2], lat[:, 0]
    metre = 40075016.686 * np.cos(lat)   # Meter je Mercator-Einheit
    v = [np.column_stack([(xy[:, i] - xy[:, 0]) * metre[:, None], h[:, i] - h[:, 0]]) for i in (1, 2)]
    nv = np.cross(*v)
    length = np.linalg.norm(nv, axis=1)
    roof = (length > 0) & (np.abs(nv[:, 2]) >= .25 * length)   # Steiles und Entartetes weg
    nv = nv[roof] / length[roof, None]
    nv *= np.sign(nv[:, 2])[:, None]
    print(f"LoD2: {len(parts)} Kacheln, {int(roof.sum())} Dachflächen-Dreiecke", flush=True)
    return xy[roof], h[roof], nv[:, :2]


def lod2_window(tris, z, ox, oy, w, h, k):
    """Dachflächen als Raster für ein Fenster: ox/oy Weltpixel (Zoom z) links oben, w×h Bildpixel, k je Weltpixel.
    -> (Höhe in Weltpixeln, Maske, Normale x, Normale y); je Pixel zählt die höchste Fläche."""
    import numpy as np
    xy, hm, nv = tris
    n = 256 * 2 ** z
    px = (xy[..., 0] * n - ox) * k
    py = (xy[..., 1] * n - oy) * k
    top = np.full((h, w), -np.inf)
    nx, ny = np.zeros((h, w)), np.zeros((h, w))
    near = (px.max(1) >= 0) & (px.min(1) <= w) & (py.max(1) >= 0) & (py.min(1) <= h)
    for i in np.flatnonzero(near):
        (x0, x1, x2), (y0, y1, y2) = px[i], py[i]
        det = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if det == 0:
            continue
        xa, xb = max(int(min(x0, x1, x2)), 0), min(int(max(x0, x1, x2)) + 1, w)
        ya, yb = max(int(min(y0, y1, y2)), 0), min(int(max(y0, y1, y2)) + 1, h)
        if xa >= xb or ya >= yb:
            continue
        gx, gy = np.arange(xa, xb) + .5, np.arange(ya, yb)[:, None] + .5
        l0 = ((y1 - y2) * (gx - x2) + (x2 - x1) * (gy - y2)) / det
        l1 = ((y2 - y0) * (gx - x2) + (x0 - x2) * (gy - y2)) / det
        l2 = 1 - l0 - l1
        zz = l0 * hm[i, 0] + l1 * hm[i, 1] + l2 * hm[i, 2]
        sl = (slice(ya, yb), slice(xa, xb))
        up = (l0 >= -.02) & (l1 >= -.02) & (l2 >= -.02) & (zz > top[sl])
        top[sl][up], nx[sl][up], ny[sl][up] = zz[up], nv[i, 0], nv[i, 1]
    have = np.isfinite(top)
    lat = math.atan(math.sinh(math.pi * (1 - 2 * (oy + h / k / 2) / n)))
    metres = 40075016.686 * math.cos(lat) / n   # Meter je Weltpixel
    return np.where(have, top, 0) / metres, have, nx, ny


def zoom_value(v, zoom):
    """Wert einer ["interpolate", ["linear"], ["zoom"], z, w, …]-Angabe bei zoom (für fill-translate); sonst v selbst."""
    if not (isinstance(v, list) and v and v[0] == "interpolate"):
        return v
    import numpy as np
    stops, vals = v[3::2], [x[1] if x and x[0] == "literal" else x for x in v[4::2]]
    return [float(np.interp(zoom, stops, [q[i] for q in vals])) for i in range(2)]


def mini_paint(img, mask, ox, oy, k, cfg, lod=None):
    """Bemalung wie bei einer Miniatur (mini im Stil, Grimdark): img = Karte RGB 0..1, mask = mini_split()-Durchgang,
    ox/oy Weltkoordinate der linken oberen Ecke, k Bildpixel je Weltpixel. Licht kommt von oben links. Alles hängt an
    Weltkoordinaten oder an der nahen Umgebung, daher nahtlos (Rand aus Nachbarn). Trockenbürsten braucht etwas
    Erhabenes (Nutzerwunsch 2027-01-01: eine gleichmäßige Kantenlinie sah wie ein Photoshop-Ebeneneffekt aus):
    1. Dachrelief: mit lod (lod2_window(), `lod2` im Stil) die echten Dachflächen, hell oder dunkel nach Neigung; ohne
       Daten erfunden: Walmdach aus dem Abstand zur Kante (Firste folgen dem Grundriss), Luken, Lüfter, Rippenfelder
       und Ziegelreihen
    2. Wash: dunkle Säume um die Häuser, rund um die Aufbauten und in den Fugen
    3. Drybrush: kurze Striche, nur wo es erhaben ist, körnig abreißend und mit wechselnder Pinselladung; Rostflecken"""
    import numpy as np
    from scipy import ndimage
    hexc = lambda h: np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], float) / 255
    mix = lambda a, c, t: a * (1 - t[..., None]) + hexc(c) * t[..., None]
    h, w, _ = img.shape
    yy, xx = np.mgrid[0:h, 0:w]
    gx, gy = ox + xx / k, oy + yy / k
    house, roof, seam = mask[..., 0], mask[..., 1], mask[..., 2] * mask[..., 1]
    blur = lambda a, s: ndimage.gaussian_filter(a, s * k)
    solid = (roof > .5) & (seam < .4)

    # 1. Relief
    dist = ndimage.distance_transform_edt(solid) / k
    cell = lambda size: (np.floor(gx / size).astype(np.int64), np.floor(gy / size).astype(np.int64))
    size = 6.5
    cx, cy = cell(size)
    r, fx, fy = ihash(cx, cy, 401), gx - cx * size - size / 2, gy - cy * size - size / 2
    box = (np.abs(fx) < .8 + 1.4 * ihash(cx, cy, 402)) & (np.abs(fy) < .8 + 1.1 * ihash(cx, cy, 403)) & (r < .22)
    vent = (np.hypot(fx, fy) < 1.1) & (r > .88)
    px, py = cell(18)
    o = ihash(px, py, 404)
    rib = np.where(o < .5, np.mod(gx, 2.2) < .8, np.mod(gy, 2.2) < .8) & (ihash(px, py, 405) < .35)
    rows = np.where(o < .5, np.mod(gy, 2) < .8, np.mod(gx, 2) < .8)
    H = np.minimum(dist, 6) * .55 + np.where(dist > 1.2, box * 1.8 + vent * 2.2 + rib * .6 + rows * .35, 0)
    H = blur(H * solid, .25)
    dy, dx = np.gradient(H)
    sun = (dx + dy) * k / np.sqrt(2)
    if lod is None:
        lh, real, nx, ny = H, np.zeros_like(solid), H, H
    else:
        lh, have, nx, ny = lod
        real = have & solid
    H = np.where(real, lh, H)
    face = np.clip(-(nx + ny) / np.sqrt(2) * 1.8, -1, 1) * real   # LoD2: Neigung der Dachfläche zum Licht oben links
    sun = np.where(real, -(nx + ny) / np.sqrt(2), sun)
    out = img * np.where(solid, .82 * (1 + np.clip(sun, -1, 1) * .28), 1)[..., None]
    if lod is not None:
        flat = img * (.95 * (1 + face * np.where(face > 0, .35, .6)))[..., None]
        flat = mix(flat, cfg.get("metal", "#6d7e8a"), np.clip(face, 0, 1) * .6)
        out = np.where(real[..., None], flat, out)

    # 2. Wash
    ao = blur(house, 4) * (1 - house)
    out = out * (1 - np.clip(ao * 1.6, 0, 1) * cfg.get("wash", .55))[..., None]
    inner = blur(H * solid, .8) / np.maximum(blur(solid.astype(float), .8), 1e-3)   # LoD2: der Boden zählt nicht mit
    drop = np.where(real, np.clip((inner - H) * 1.2, 0, 1), np.clip(blur(H, .8) - H, 0, 1))
    out = out * (1 - np.clip(drop * np.where(real, .9, 1.4) + blur(seam, .7) * 2, 0, 1)
                 * cfg.get("wash_seam", .6))[..., None]

    # 3. Was der Pinsel trifft: Firste, Grate, Oberkanten der Aufbauten, Traufe
    peak = np.clip((H - blur(H, .8)) * 3.2, 0, 1) * solid
    eave = solid * np.clip((roof - blur(roof, 1.2)) * 3, 0, 1)
    catch = np.clip(peak * .8 + eave * .45 + np.clip(sun, 0, 1) * .25, 0, 1)
    if lod is not None:   # Firste, Grate und Höhenstufen
        edge = np.clip((H - inner) * 3.5, 0, 1) * .95 + eave * .25 + np.clip(sun, 0, 1) * .3
        catch = np.where(real, np.clip(edge, 0, 1), catch)
    catch = catch * solid

    def strokes(ang, seed):  # schmale, kurze Striche
        u, v = gx * np.cos(ang) + gy * np.sin(ang), -gx * np.sin(ang) + gy * np.cos(ang)
        return vnoise(u / 5, v / .6, seed) * .65 + vnoise(u / 1.8, v / .5, seed + 1) * .35
    t = np.clip((vnoise(gx / 60, gy / 60, 411) - .35) * 3, 0, 1)          # Richtung wechselt weich über die Karte
    st = strokes(-.9, 412) * (1 - t) + strokes(-.35, 414) * t
    load = .25 + 1.5 * np.clip((vnoise(gx / 26, gy / 26, 416) - .25) * 1.6, 0, 1)   # Pinsel mal satt, mal fast leer
    mid = np.clip((catch * load * 1.5 + st - 1.05) * 3.5, 0, 1) * solid
    hi = np.clip((catch * load + st - 1.22) * 5, 0, 1) * solid
    grain = vnoise(gx / .5, gy / .5, 431) * .7 + vnoise(gx / 1.0, gy / 1.0, 432) * .3   # Farbe sitzt nur auf den Körnern (@2x 1 px)
    skip = np.clip((grain - .40) * 4, 0, 1)
    out = mix(out, cfg.get("metal", "#6d7e8a"), mid * (.25 + .75 * skip) * .6)
    out = mix(out, cfg.get("edge", "#b9c6ce"), hi * skip * .75)

    rust = np.clip((vnoise(gx / 5, gy / 5, 341) * .7 + vnoise(gx / 1.5, gy / 1.5, 343) * .3 - .68) * 5, 0, 1) * roof
    streak = drop * .3 * (vnoise(gx / 11, gy / 11, 420) > .6)
    out = mix(out, cfg.get("rust", "#7a3b1c"), np.clip(rust * cfg.get("rust_amt", .45) + streak, 0, 1))
    return np.clip(out, 0, 1)


def mini_tile(tiles, base, z, x, y, sfx, cfg, tris=None, shift=(0, 0)):
    """Eine Kachel bemalen (mini_paint()): Karte aus den fertig gerenderten Nachbarkacheln auf der Platte (fehlt eine,
    Rand des Gebiets: Mitte wiederholt), Gebäude-Durchgang über parent(); mit einem Achtel Kachel Rand."""
    import numpy as np
    from PIL import Image
    def disk(i, j):
        f = tiles / str(z) / str(x + i) / f"{y + j}{sfx}.png"
        return np.asarray(Image.open(f if f.exists() else tiles / str(z) / str(x) / f"{y}{sfx}.png").convert("RGB"))
    def srv(i, j):
        return np.asarray(Image.open(io.BytesIO(parent(f"{base}/{z}/{x + i}/{y + j}{sfx}.png"))).convert("RGB"))
    big = lambda g: np.concatenate([np.concatenate([g(i, j) for i in (-1, 0, 1)], 1) for j in (-1, 0, 1)], 0)
    mp, mk = big(disk), big(srv)
    s = mp.shape[0] // 3
    m, k = s // 8, s / 256
    cut = lambda a: a[s - m:2 * s + m, s - m:2 * s + m] / 255
    ox, oy, lod = x * 256 - m / k, y * 256 - m / k, None
    if tris is not None and z >= LOD2_MINZOOM:   # shift: Versatz des Dachs (building-top) in Weltpixeln
        lod = lod2_window(tris, z, ox - shift[0], oy - shift[1], s + 2 * m, s + 2 * m, k)
    out = mini_paint(cut(mp), cut(mk), ox, oy, k, cfg, lod)[m:m + s, m:m + s]
    buf = io.BytesIO()
    Image.fromarray((out * 255).round().astype(np.uint8)).save(buf, "PNG")
    return buf.getvalue()


def brick_split(style):
    """bricks im Stil (Klötzchen, Nutzerwunsch 2026-11-28): Karte ohne Gebäude und ein Gebäude-Durchgang für
    brick_paint(): Grundriss ohne Kantenglättung auf Schwarz, R = 32 × (1 + OSM-ID/10 mod 7) = Steinfarbe, R = 255 für
    von Planetiler zusammengefasste Blöcke (ID endet auf 0, sonst ein einfarbiger Riesenblock)."""
    m, b = json.loads(json.dumps(style)), json.loads(json.dumps(style))
    for l in m["layers"]:
        if l.get("source-layer") == "building":
            l.setdefault("layout", {})["visibility"] = "none"
    r = ["case", ["==", ["%", ["id"], 10], 0], 255, ["*", 32, ["+", 1, ["%", ["floor", ["/", ["id"], 10]], 7]]]]
    for l in b["layers"]:
        if l["type"] == "background":
            l["paint"] = {"background-color": "#000000"}
        elif l["id"] == "building":
            # G = Höhe in m (bis 255) für die Voxeltürme (iso in bricks)
            l["paint"] = {"fill-color": ["rgb", r, ["min", ["coalesce", ["get", "render_height"], 0], 255], 0],
                          "fill-antialias": False}
        else:
            l.setdefault("layout", {})["visibility"] = "none"
    return m, b


def brick_paint(img, ox, oy, k, cfg, z=16):
    """Gebäude aus ganzen Spielsteinen (bricks im Stil, wie die Rasterpunkte bei CMYK): weltfestes Raster aus cell
    Weltpixeln; eine Zelle wird ein Stein, wenn Gebäude sie zu mindestens cover bedecken, in der häufigsten Steinfarbe
    darin (zusammengefasste Blöcke: Zufallsfarbe je Zweierstein, Zeilen versetzt). Je Stein Lichtkante oben/links,
    Schattenkante unten/rechts (bevel Weltpixel), darunter ein Schlagschatten nach unten rechts (drop). Rückgabe RGBA."""
    import numpy as np
    hexc = lambda h: np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], float) / 255
    pal = np.array([hexc(c) for c in cfg["colors"]])
    h, w, _ = img.shape
    yy, xx = np.mgrid[0:h, 0:w]
    # unter Zoom full kleinere Steine (halb je Stufe, mindestens cell_min), sonst fallen auf z15 die meisten Häuser
    # unter cover durch (Nutzer 2026-11-29); Kante und Schatten schrumpfen mit, die Kante bleibt ≥ 1 Bildpixel
    f = 2.0 ** min(0, z - cfg.get("full", 16))
    cell = max(cfg.get("cell", 8) * f, cfg.get("cell_min", 4))
    f = cell / cfg.get("cell", 8)
    gx, gy = (ox + (xx + .5) / k) / cell, (oy + (yy + .5) / k) / cell
    cx, cy = np.floor(gx).astype(np.int64), np.floor(gy).astype(np.int64)
    lx, ly = cx - cx.min(), cy - cy.min()
    nx = lx.max() + 1
    cid = ly * nx + lx
    n = cid.max() + 1
    cls = np.clip(np.round(img[..., 0] * 255 / 32), 0, 8).astype(np.int64)   # 0 nichts, 1–7 Farbe, 8 Haufen
    cnt = np.bincount((cid * 9 + cls).ravel(), minlength=n * 9).reshape(n, 9)
    brick = 1 - cnt[:, 0] / cnt.sum(1) >= cfg.get("cover", .5)
    ci = cnt[:, 1:].argmax(1)                                                 # 0–6 Farbe, 7 Haufen
    ccx, ccy = np.arange(n) % nx + cx.min(), np.arange(n) // nx + cy.min()
    rnd = (ihash((ccx + ccy % 2) // 2, ccy, 401) * len(pal)).astype(np.int64) % len(pal)
    ci = np.where(ci == 7, rnd, ci % len(pal))
    bm, col = brick[cid], pal[ci[cid]]
    fx, fy, e = gx - cx, gy - cy, max(cfg.get("bevel", 1) * f, 1 / k) / cell
    lite, dark = (fx < e) | (fy < e), (fx > 1 - e) | (fy > 1 - e)
    col = np.where(dark[..., None], col * (1 - cfg.get("dark", .35)), col)
    col = np.where((lite & ~dark)[..., None], col + (1 - col) * cfg.get("light", .5), col)
    d = max(1, round(cfg.get("drop", 2) * f * k))
    sh = np.roll(np.roll(bm, d, 0), d, 1) & ~bm
    if "iso" in cfg:
        hm = np.zeros(n)
        np.maximum.at(hm, cid.ravel(), np.where(cls > 0, img[..., 1] * 255, 0).ravel())
        return brick_iso(h, w, ox, oy, k, cell, f, brick, pal[ci], hm, ccx, ccy, sh, cfg)
    out = np.zeros((h, w, 4))
    out[..., :3] = np.where(bm[..., None], col, hexc(cfg.get("shadow", "#000000")))
    out[..., 3] = np.where(bm, 1, sh * cfg.get("shadow_amt", .6))
    return out


def brick_iso(h, w, ox, oy, k, cell, f, brick, col, hm, ccx, ccy, sh, cfg):
    """bricks.iso (Nutzerwunsch 2026-11-29): jeder Stein wird ein Voxelturm in Schrägansicht, der Grundriss bleibt an
    seinem Ort (echte Isometrie passt nicht zu Leaflet-Kacheln). Würfel = ceil(Höhe / level_m), jeder hebt die Deckfläche
    um lean × cell Weltpixel nach oben und skew × das nach links; höchstens max_px (unter dem Kachelrand von wc_tile()).
    Sichtbar: Deckel (Lichtkante oben/links), Südseite (side) und Ostseite (dark), Würfelfugen (seam). Gemalt von hinten
    nach vorn: Zeilen von Norden, darin von Westen. ponytail: Turmhöhe in Weltpixeln, also auf jedem Zoom gleich groß."""
    import numpy as np
    from PIL import Image, ImageDraw
    iso = cfg["iso"]
    step = iso.get("lean", .5) * cell
    im = Image.new("RGBA", (w, h))
    shade = Image.new("RGBA", (w, h))
    shade.putalpha(Image.fromarray((sh * cfg.get("shadow_amt", .6) * 255).astype(np.uint8)))
    sc = tuple(int(cfg.get("shadow", "#000000")[i:i + 2], 16) for i in (1, 3, 5))
    im.paste(Image.new("RGBA", (w, h), sc + (255,)), mask=shade.getchannel("A"))
    dr = ImageDraw.Draw(im)
    rgb = lambda c: tuple(int(v) for v in np.clip(c * 255, 0, 255)) + (255,)
    sk, dk, lt = iso.get("side", .2), cfg.get("dark", .35), cfg.get("light", .5)
    seam = iso.get("seam", .15)
    b = max(cfg.get("bevel", 1) * f * k, 1)
    for i in np.lexsort((ccx, ccy))[brick[np.lexsort((ccx, ccy))]]:
        n = max(1, math.ceil(hm[i] / iso.get("level_m", 6)))
        lift = min(n * step, iso.get("max_px", 48))
        x0, y0, c = (ccx[i] * cell - ox) * k, (ccy[i] * cell - oy) * k, cell * k
        dx, dy = -iso.get("skew", .5) * lift * k, -lift * k
        base = col[i]
        # Ostseite: Parallelogramm zwischen rechter Kante unten und oben; Südseite: zwischen Unterkante unten und oben
        dr.polygon([(x0 + c, y0), (x0 + c, y0 + c), (x0 + c + dx, y0 + c + dy), (x0 + c + dx, y0 + dy)], fill=rgb(base * (1 - dk)))
        dr.polygon([(x0, y0 + c), (x0 + c, y0 + c), (x0 + c + dx, y0 + c + dy), (x0 + dx, y0 + c + dy)], fill=rgb(base * (1 - sk)))
        for j in range(1, n if lift >= n * step else 0):   # Fugen zwischen den Würfeln (nicht, wenn gekappt)
            t = j / n
            e = rgb(base * (1 - sk) * (1 - seam))
            dr.line([(x0 + dx * t, y0 + c + dy * t), (x0 + c + dx * t, y0 + c + dy * t), (x0 + c + dx * t, y0 + dy * t)], fill=e, width=max(1, round(k / 2)))
        tx, ty = x0 + dx, y0 + dy
        dr.rectangle([tx, ty, tx + c - 1, ty + c - 1], fill=rgb(base))
        hi = rgb(base + (1 - base) * lt)
        dr.rectangle([tx, ty, tx + c - 1, ty + b - 1], fill=hi)
        dr.rectangle([tx, ty, tx + b - 1, ty + c - 1], fill=hi)
    return np.asarray(im) / 255


def pixel_holo(holo, fl, line):
    """holo-Einstellungen für 8 Bit: das Licht entsteht fl-mal gröber (Vorfahrkachel eine Stufe feiner als die Karte),
    also Weltpixel-Werte ÷ fl (Meter-Werte bleiben, mpp kommt aus z). Vereinfacht, weil dünne Kanten und Rauschen in
    verstreute Pixel zerfielen: Rasterzelle doppelt, Linien genau ein 8-Bit-Pixel (line Weltpixel), kein Schein/Funkeln/
    Rauschen; Gebäude 3 gefüllte Scheiben, Kanten ein 8-Bit-Pixel, ohne Scanlinien, Schimmer, Glitch, Versatz, Unschärfe."""
    def px(c, keys):
        return {n: c[n] / fl for n in keys if n in c}
    hp = dict(holo, **px(holo, ("period", "bloom_r", "band")), slices=3, fill=.3, fill_top=0, edge_w=line, scan=0,
              shimmer=0, glitch=0, aberration=0, soft=0, bloom=0)
    if "terrain" in holo:
        t = holo["terrain"]
        hp["terrain"] = dict(t, **px(t, ("scale", "max_px", "fade", "star_r", "cloud_scale")),
                             cell=t.get("cell", 16) / fl * 2, width=line, line_shift=line / 2,
                             glow=0, sparkle=0, static=0)
    return hp


def holo_light(img, ox, oy, k, cfg, z=16):
    """Hologramm-Licht (holo im Stil; Nutzerwunsch 2026-11-26): img = Gebäude-Durchgang (holo_split()), Rückgabe RGB-Licht
    0..1 (Schwarz = nichts), das screen() über die Karte legt. Je Gebäude slices Kopien des Grundrisses, die k-te um
    k/(slices-1) × Höhe × lean nach oben versetzt (echte Höhe je Pixel, nicht in Klassen); die Neigung schwankt weich mit
    Rauschen an Weltkoordinaten (spread, Grad), so ist jedes Hologramm etwas anders verzerrt. Farbe aus dem Farbkreis IRIS:
    Ton = Abstand zur Kante / period (Interferenzringe wie Ölfilm) + Rauschen (shimmer) + Scheibe (slice_shift) + Höhe.
    Kanten hell (edge), Fläche schwach (fill) mit Ringen (fringe) und Scanlinien (scan). Danach Glitch: waagerechte
    Bänder seitlich verrutscht (glitch = Anteil, glitch_px = Weite), Farbkanäle um aberration Weltpixel auseinander.
    by = "height" (Holotisch, nach einem Referenzbild): Farbe als Verlauf durch colors nach Höhe (0 … hmax m) statt
    Farbkreis, shimmer verschiebt dann nur leicht; fill_top macht die Fläche nach oben und bei hohen Gebäuden deckender
    (Lichtsäulen); edge_low = Kantenstärke der untersten Scheibe relativ zu edge (Standard 0.75), steigt linear bis
    zur obersten; bloom = Stärke eines weichen Leuchtscheins (Radius bloom_r Weltpixel) um alles Licht; soft = Unschärfe in Weltpixeln am Ende (weiche Kanten,
    auch der Farbsäume), hellt anders als bloom nicht auf."""
    import numpy as np
    from scipy import ndimage
    h, w, _ = img.shape
    cov = img[..., 1]
    height = np.where(cov > .05, img[..., 0] / np.maximum(cov, 1e-3), 0) * 255
    mask = cov > .5
    yy, xx = np.mgrid[0:h, 0:w]
    gx, gy = ox + xx / k, oy + yy / k
    lat = math.radians(cfg["lat"]) if "lat" in cfg else math.atan(math.sinh(math.pi * (1 - 2 * (oy + h / k / 2) / (256 * 2 ** z))))
    mpp = 156543.03 * math.cos(lat) / 2 ** z            # Meter je Weltpixel
    iris = np.array([[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in cfg.get("colors", IRIS)], float) / 255
    def hue(u):  # zyklisch durch den Farbkreis
        u = (u % 1) * len(iris)
        i = np.floor(u).astype(int)
        f = (u - i)[..., None]
        return iris[i % len(iris)] * (1 - f) + iris[(i + 1) % len(iris)] * f
    q = lambda v: v[::4, ::4]   # grobes Rauschen auf jedem 4. Pixel
    up = lambda n: ndimage.zoom(n, 4, order=1)[:h, :w]
    ang = np.radians(cfg.get("angle", 15) + (up(vnoise(q(gx) / 220, q(gy) / 220, 5)) - .5) * 2 * cfg.get("spread", 25))
    shim = up(vnoise(q(gx) / 60, q(gy) / 60, 7)) * cfg.get("shimmer", .8)
    dist = ndimage.distance_transform_edt(mask) / k      # Weltpixel bis zur Kante
    edge = mask & (~ndimage.binary_erosion(mask, iterations=max(1, round(cfg.get("edge_w", .6) * k))) | (img[..., 2] > .4))
    scan = .5 + .5 * ((yy // max(1, round(1.5 * k))) % 2) if cfg.get("scan", 1) else 1
    ring = .55 + .45 * np.cos(2 * np.pi * dist / cfg.get("fringe", 5))
    n = cfg.get("slices", 6)
    off = height / mpp * cfg.get("lean", .5) * k        # volle Höhe in Bildpixeln
    light = np.zeros((h, w, 3))
    ys, xs = np.nonzero(mask)
    for j in range(n):
        t = j / (n - 1)
        top = j == n - 1
        rise = np.clip(height / cfg.get("hmax", 60), 0, 1)
        fill = cfg.get("fill", .12) * (1 + cfg.get("fill_top", 0) * t * rise)
        lo = cfg.get("edge_low", .75)   # Kantenstärke der untersten Scheibe; klein = unten durchsichtig, nach oben heller
        a = np.where(edge, cfg.get("edge", .9) * (1.15 if top else lo + (1 - lo) * t), fill * ring * scan)
        if cfg.get("by") == "height":   # Verlauf nach Höhe und Scheibe, nicht zyklisch
            u = np.clip(rise * (.4 + .6 * t) + (shim - .5 * cfg.get("shimmer", .8)) * .15, 0, .999)
            col = hue(u * (len(iris) - 1) / len(iris))
        else:
            col = hue(dist / cfg.get("period", 14) + shim + j * cfg.get("slice_shift", .12) + height / 60)
        val = (col * a[..., None])[ys, xs]
        if top:  # Deckel: Kante zu Weiß hin
            val = np.where(edge[ys, xs, None], val * .5 + .5 * a[ys, xs, None], val)
        s = off[ys, xs] * t
        ty = np.clip(np.round(ys - s * np.cos(ang[ys, xs])).astype(int), 0, h - 1)
        tx = np.clip(np.round(xs + s * np.sin(ang[ys, xs])).astype(int), 0, w - 1)
        layer = np.zeros((h, w, 3))
        layer[ty, tx] = val
        light = 1 - (1 - light) * (1 - layer)
    if cfg.get("bloom"):
        glow = ndimage.gaussian_filter(light, (cfg.get("bloom_r", 6) * k, cfg.get("bloom_r", 6) * k, 0))
        light = 1 - (1 - light) * (1 - np.clip(glow * cfg["bloom"], 0, 1))
    band = np.floor(gy / cfg.get("band", 4)).astype(np.int64)
    col = np.floor(gx / 300).astype(np.int64)
    hit = ihash(band, col, 91) < cfg.get("glitch", .05)
    shift = np.where(hit, (ihash(band, col, 92) - .5) * 2 * cfg.get("glitch_px", 8) * k, 0).round().astype(int)
    light = light[yy, np.clip(xx - shift, 0, w - 1)]
    ab = round(cfg.get("aberration", 1) * k)
    if ab:
        light[..., 0] = np.roll(light[..., 0], -ab, 1)
        light[..., 2] = np.roll(light[..., 2], ab, 1)
    if cfg.get("soft"):  # weiche Kanten (Cyberspace Hell): Unschärfe soft Weltpixel, hellt anders als bloom nicht auf
        light = ndimage.gaussian_filter(light, (cfg["soft"] * k, cfg["soft"] * k, 0))
    return light


def glitch(img, ox, oy, k, cfg, z=None):
    """Datenfehler (glitch im Stil, Familie Glitch; Nutzerwunsch 2026-11-27, Streifen nach jpg-glitch von snorpey):
    A. JPEG-Streifen: Ausschnitt als JPEG kodiert, 1–3 Bytes im Scan gekippt, wieder dekodiert (Farbkippung und
       versetzte Blockzeilen ab der Fehlerstelle). Raster 128 Weltpixel breit, um 64 gegen die Kacheln versetzt,
       Zeilenblöcke 64 hoch: jeder Streifen liegt ganz im Bild (wc_tile-Rand 3/4 Kachel), beide Nachbarn rechnen ihn gleich.
    B. Makroblöcke (16 Weltpixel): Kopie aus bis zu 2 Blöcken Entfernung, verpixelt (mush) oder Neonfarbe (neon = [hex…]).
    C. Bänder (4 bzw. 16 Weltpixel hoch, 512 breit): seitlich versetzt (shift) mit RGB-Split (aberration).
    D. Pixel-Sorting in wenigen Zellen (64×8 Weltpixel) nach Helligkeit. E. Scanlines (scan = Helligkeit).
    Alles per ihash() an Weltkoordinaten; Reichweite A 0 + B 32 + C ≤ 80 bleibt im Rand von 192 Weltpixeln."""
    import numpy as np
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True  # gekippte Bytes beenden den Scan oft vorzeitig
    kk = int(round(k))
    h, w, _ = img.shape
    X0, Y0 = round(ox), round(oy)
    a = (img * 255).round().astype(np.uint8)
    # A. JPEG-Streifen auf dem sauberen Bild
    for b in range(-(-Y0 // 64), (Y0 + h // kk) // 64):
        if ihash(b, 0, 401) >= cfg.get("strips", .3):
            continue
        y0 = (64 * b + 16 * int(ihash(b, 1, 401) * 2) - Y0) * kk
        y1 = min(y0 + 16 * kk * (1 + int(ihash(b, 2, 401) * 3)), (64 * b + 64 - Y0) * kk)
        for i in range(-(-(X0 - 64) // 128), (X0 + w // kk - 192) // 128 + 1):
            if ihash(i, b, 403) >= cfg.get("strip_cells", .6):
                continue
            x0 = (128 * i + 64 - X0) * kk
            strip = a[y0:y1, x0:x0 + 128 * kk]
            rng = np.random.default_rng(int(ihash(i, b, 409) * 2 ** 31))
            for _ in range(4):  # Fehler ohne sichtbare Wirkung (unwichtiges Byte): neu würfeln
                buf = io.BytesIO()
                Image.fromarray(strip).save(buf, "JPEG", quality=int(rng.integers(20, 60)))
                d = bytearray(buf.getvalue())
                sos = d.index(b"\xff\xda") + 20
                for _ in range(int(rng.integers(1, 4))):
                    j = int(rng.integers(sos, len(d) - 2))
                    if d[j] != 0xFF and d[j - 1] != 0xFF:  # nie 0xFF: Marker
                        d[j] = int(rng.integers(0, 255))
                try:
                    g = np.asarray(Image.open(io.BytesIO(bytes(d))).convert("RGB"))
                except Exception:
                    continue
                if g.shape == strip.shape and np.abs(g.astype(int) - strip).mean() > 6:
                    a[y0:y1, x0:x0 + 128 * kk] = g
                    break
    yy, xx = np.mgrid[0:h, 0:w]
    gx, gy = X0 * kk + xx, Y0 * kk + yy  # Weltkoordinate in Bildpixeln
    # B. Makroblöcke
    bx, by = gx // (16 * kk), gy // (16 * kk)
    u = ihash(bx, by, 503)
    cp, mu = cfg.get("copy", .025), cfg.get("mush", .006)
    c = u < cp
    sx = np.where(c, xx + (np.floor(ihash(bx, by, 509) * 5) - 2).astype(int) * 16 * kk, xx)
    sy = np.where(c, yy + (np.floor(ihash(bx, by, 521) * 5) - 2).astype(int) * 16 * kk, yy)
    m = (u >= cp) & (u < cp + mu)
    q = 4 * kk
    sx, sy = np.where(m, gx // q * q - X0 * kk, sx), np.where(m, gy // q * q - Y0 * kk, sy)
    a = a[sy.clip(0, h - 1), sx.clip(0, w - 1)].astype(float)
    if cfg.get("neon"):
        cols = np.array([[int(s[i:i + 2], 16) for i in (1, 3, 5)] for s in cfg["neon"]], float)
        n = (u >= cp + mu) & (u < cp + mu + cfg.get("neon_p", .012))
        col = cols[np.floor(ihash(bx, by, 523) * len(cols)).astype(int) % len(cols)]
        lum = a.mean(2, keepdims=True) / 255
        a = np.where(n[..., None], a * .3 + (.35 + lum * 2).clip(0, 1) * col * .7, a)
    # C. versetzte Bänder mit RGB-Split
    sg = gx // (512 * kk)
    rc, rf = gy // (16 * kk), gy // (4 * kk)
    p = cfg.get("bands", .12)
    on_c, on_f = ihash(sg, rc, 601) < p * .5, ihash(sg, rf, 607) < p * .5
    key = np.where(on_c, rc, rf)
    on = on_c | on_f
    sh = np.where(on, np.round((ihash(sg, key, 611) - .5) * 2 * cfg.get("shift", 48)), 0).astype(int) * kk
    ab = np.where(on, 1 + np.floor(ihash(sg, key, 613) * cfg.get("aberration", 8)), 0).astype(int) * kk
    a = np.stack([a[yy, (xx - sh + d).clip(0, w - 1), ch] for ch, d in ((0, ab), (1, 0), (2, -ab))], -1)
    # D. Pixel-Sorting
    ps = cfg.get("sort", .004)
    for cy in range(-(-gy[0, 0] // (8 * kk)), (gy[-1, 0] + 1) // (8 * kk)):
        for cx in range(-(-gx[0, 0] // (64 * kk)), (gx[0, -1] + 1) // (64 * kk)):
            if ihash(cx, cy, 701) < ps:
                ya, xa = cy * 8 * kk - Y0 * kk, cx * 64 * kk - X0 * kk
                seg = a[ya:ya + 8 * kk, xa:xa + 64 * kk]
                a[ya:ya + 8 * kk, xa:xa + 64 * kk] = np.take_along_axis(seg, np.argsort(seg.sum(2), 1)[..., None], 1)
    # E. Scanlines
    a[gy[:, 0] % 4 == 1] *= cfg.get("scan", .8)
    return (a / 255).clip(0, 1)

@functools.lru_cache(maxsize=None)
def star_kernel(r):
    """Vierstrahliger Stern (Leuchtpunkt auf dem Raster, nach der Vorlage des Nutzers 2026-11-27): je Achse ein Strahl,
    der zur Spitze (r Bildpixel) schmaler und dunkler wird, dazu ein kleiner heller Kern; Maximum 1."""
    import numpy as np
    n = max(1, math.ceil(r))
    y, x = np.mgrid[-n:n + 1, -n:n + 1].astype(float)
    def arm(a, b):  # Strahl entlang a, Breite quer dazu (b) verjüngt sich zur Spitze
        f = np.clip(1 - np.abs(a) / r, 0, 1)
        return f ** 1.5 * np.exp(-(b / (r * .06 * f + .45)) ** 2)
    core = np.exp(-(np.hypot(x, y) / (r * .12 + .5)) ** 2)
    v = np.maximum(arm(x, y), arm(y, x)) + .6 * core
    return v / v.max()


def terrain_light(img, ox, oy, k, cfg, z=16):
    """Geländeraster als eigene Ebene (holo.terrain, eigene Mischart blend, siehe screen()): post-Funktion für wc_tile()/
    wc_static() auf dem Gebäude-Durchgang. screen: Licht auf Schwarz; overlay: auf neutralem Grau 0.5 (dort keine Wirkung).
    README-Vorschau (lat, keine Weltposition): flach."""
    import numpy as np
    h = img.shape[0]
    lat = math.radians(cfg["lat"]) if "lat" in cfg else math.atan(math.sinh(math.pi * (1 - 2 * (oy + h / k / 2) / (256 * 2 ** z))))
    mpp = 156543.03 * math.cos(lat) / 2 ** z
    alpha, col, sa, scol = terrain_grid(img, ox, oy, k, z, cfg, mpp, flat="lat" in cfg)
    a, sa = alpha[..., None], sa[..., None]
    if cfg.get("blend") == "overlay":  # Sterne normal über das Raster, beides auf Grau 0.5
        lay = .5 + (col - .5) * a
        return lay + (scol - lay) * sa
    return 1 - (1 - col * a) * (1 - scol * sa)


TERRAIN_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"   # Terrain Tiles, AWS Open Data


@functools.lru_cache(maxsize=None)
def dem_tile(z, x, y):
    """Höhen in m einer Terrarium-Kachel (256×256; Europa: EU-DEM/Copernicus), zwischengespeichert in data/terrain/."""
    import numpy as np
    from PIL import Image
    f = ROOT / "data" / "terrain" / str(z) / str(x) / f"{y}.png"
    if not f.exists():  # erst fertig schreiben, dann umbenennen: parallele Kacheln fragen dieselbe DEM-Kachel gleichzeitig an
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(fetch(TERRAIN_URL.format(z=z, x=x % 2 ** z, y=y)))
        tmp.replace(f)
    a = np.asarray(Image.open(f).convert("RGB"), float)
    return a[..., 0] * 256 + a[..., 1] + a[..., 2] / 256 - 32768


def relief(gx, gy, z, cfg):
    """Geländehöhe über der Umgebung (m) an Weltpixeln gx, gy der Zoomstufe z: DEM der Stufe dem_zoom minus dasselbe weich
    gezeichnet (relief_m), so zählen nur Hügel und Täler, nicht die absolute Höhe. Eine DEM-Kachel Rand für die Unschärfe,
    daher an jeder Stelle gleich, egal welche Kartenkachel fragt."""
    import numpy as np
    from scipy import ndimage
    zt = cfg.get("dem_zoom", 12)
    u, v = gx * 2.0 ** (zt - z), gy * 2.0 ** (zt - z)
    tx0, tx1 = int(u.min() // 256) - 1, int(u.max() // 256) + 1
    ty0, ty1 = int(v.min() // 256) - 1, int(v.max() // 256) + 1
    dem = np.concatenate([np.concatenate([dem_tile(zt, tx, ty) for tx in range(tx0, tx1 + 1)], 1)
                          for ty in range(ty0, ty1 + 1)], 0)
    lat = math.atan(math.sinh(math.pi * (1 - 2 * (ty0 + ty1 + 1) / 2 / 2 ** zt)))
    mpp = 156543.03 * math.cos(lat) / 2 ** zt
    rel = dem - ndimage.gaussian_filter(dem, cfg.get("relief_m", 2500) / mpp, mode="nearest")
    return ndimage.map_coordinates(rel, [v - ty0 * 256, u - tx0 * 256], order=3, mode="nearest")


DGM1 = "https://www.opengeodata.nrw.de/produkte/geobasis/hm/dgm1_tiff/dgm1_tiff/"   # GeoTIFF, 1-km-Kacheln, EPSG:25832
DGM1_CREDIT = "Gelände: GeoBasis NRW DGM1 (dl-de/zero-2-0)"
DGM1_MINZOOM = 15   # darunter reicht der Ausschnitt (--viewport) zu weit über --radius hinaus: Terrain Tiles
TERRAIN_CREDIT = ("Höhendaten: Terrain Tiles (AWS Open Data); Europe terrain data produced using Copernicus data and information "
                  "funded by the European Union - EU-DEM layers; SRTM and GMTED2010 terrain data courtesy of the U.S. Geological Survey")


@functools.cache
def dgm_index():
    """{"467_5762": Dateiname} aller DGM1-Kacheln; die Namen enthalten das Jahr der Befliegung. Einmal geholt, in
    data/dgm1/index.json gecacht; dgm_load() holt es neu, wenn eine Datei umbenannt wurde."""
    f = ROOT / "data" / "dgm1" / "index.json"
    if not f.exists():
        names = re.findall(r'"(dgm1_32_(\d+)_(\d+)_1_nw_\d+\.tif)"', fetch(DGM1 + "index.json").decode())
        f.parent.mkdir(parents=True, exist_ok=True)
        part = f.with_suffix(".part")
        part.write_text(json.dumps({f"{e}_{n}": name for name, e, n in names}))
        part.rename(f)
    return json.loads(f.read_text())


@functools.lru_cache(maxsize=48)
def dgm_tile(e, n):
    """Geländehöhe in m (DHHN2016, ohne Gebäude, Bewuchs und Brücken) einer 1-km-Kachel: 1000×1000 float32, Zeile 0 im
    Norden, Werte in Pixelmitte, Lücken NaN; None = keine Kachel (außerhalb von NRW). Gecacht in data/dgm1/ als
    16-Bit-PNG in cm über dem tiefsten Punkt (0,8 statt 2,5 MB)."""
    import numpy as np
    from PIL import Image, PngImagePlugin
    name = dgm_index().get(f"{e}_{n}")
    if not name:
        return None
    f = ROOT / "data" / "dgm1" / f"{e}_{n}.png"
    if not f.exists():
        h = np.array(Image.open(io.BytesIO(fetch(DGM1 + name))), np.float32)
        gap = h < -1000   # NoData -9999
        low = float(h[~gap].min()) if not gap.all() else 0
        cm = np.where(gap, 65535, np.clip(np.round((h - low) * 100), 0, 65534)).astype(np.uint16)
        info = PngImagePlugin.PngInfo()
        info.add_text("low", repr(low))
        part = f.with_suffix(".part")
        Image.fromarray(cm).save(part, "PNG", pnginfo=info)
        part.rename(f)
    im = Image.open(f)
    cm = np.array(im)
    return np.where(cm == 65535, np.nan, cm / 100 + float(im.text["low"])).astype(np.float32)


def dgm_load(keys):
    """DGM1-Kacheln (e, n) vorab parallel in den Cache laden; True, wenn mindestens eine existiert."""
    def get(key):
        try:
            return dgm_tile(*key) is not None
        except urllib.error.HTTPError as err:
            if err.code != 404:
                raise
            return None
    with ThreadPoolExecutor(WORKERS) as pool:
        got = list(pool.map(get, keys))
    if None in got:   # Datei umbenannt (neues Jahr): Verzeichnis einmal neu holen
        (ROOT / "data" / "dgm1" / "index.json").unlink()
        dgm_index.cache_clear()
        got = [dgm_tile(*key) is not None for key in keys]
    return any(got)


def tile_lonlat(z, x, y, n, pad=0):
    """Breite und Länge (Grad) der n×n Pixelmitten einer Kartenkachel, pad Pixel Rand."""
    import numpy as np
    t = (np.arange(-pad, n + pad) + .5) / n
    lon = (x + t) / 2 ** z * 360 - 180
    lat = np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * (y + t) / 2 ** z))))
    return np.broadcast_to(lat[:, None], (len(t), len(t))), np.broadcast_to(lon, (len(t), len(t)))


def dgm_keys(z, x, y, margin):
    """(e, n) der 1-km-Kacheln unter einer Kartenkachel samt Rand in m."""
    w = lambda i: (x + i) / 2 ** z * 360 - 180
    b = lambda j: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + j) / 2 ** z))))
    c = [utm32(b(j), w(i)) for i in (0, 1) for j in (0, 1)]
    span = lambda i: range(int((min(p[i] for p in c) - margin) // 1000), int((max(p[i] for p in c) + margin) // 1000) + 1)
    return [(e, n) for e in span(0) for n in span(1)]


def terrain_slope(z, x, y, n):
    """Steigung (Ost, Süd; m je m) des Terrain-Tiles-DEM an den Pixelmitten einer Kartenkachel. EU-DEM hat ~25 m Raster,
    also DEM-Stufe 12, auf ~1,5 Pixel geglättet; eine DEM-Kachel Rand, daher nahtlos."""
    import numpy as np
    from scipy import ndimage
    zt = 12
    t, f = (np.arange(n) + .5) / n, 256 * 2.0 ** (zt - z)
    u, v = (x + t) * f, (y + t) * f
    tx0, tx1, ty0, ty1 = (int(c // 256) + d for c, d in ((u[0], -1), (u[-1], 1), (v[0], -1), (v[-1], 1)))
    dem = np.concatenate([np.concatenate([dem_tile(zt, i, j) for i in range(tx0, tx1 + 1)], 1)
                          for j in range(ty0, ty1 + 1)], 0)
    mpp = 156543.03 * math.cos(math.atan(math.sinh(math.pi * (1 - 2 * (y + .5) / 2 ** z)))) / 2 ** zt
    at = np.meshgrid(v - ty0 * 256 - .5, u - tx0 * 256 - .5, indexing="ij")
    return [ndimage.map_coordinates(ndimage.gaussian_filter(dem, 1.5, order=o, mode="nearest") / mpp, at, order=1,
                                    mode="nearest") for o in ((0, 1), (1, 0))]


def dgm_slope(z, x, y, n, smooth):
    """Steigung (Ost, Süd) aus dem DGM1 an den Pixelmitten und ihr Gewicht 0..1: am Rand der Daten (Landesgrenze) fällt es
    über 60 m auf 0. Gemischt werden die Steigungen, nicht die Höhen, sonst gäbe der Versatz der Modelle eine Stufe."""
    import numpy as np
    from scipy import ndimage
    m = int(4 * smooth) + 70
    keys = dgm_keys(z, x, y, m)
    e0, n1 = min(k[0] for k in keys), max(k[1] for k in keys) + 1
    E, N = utm32(*tile_lonlat(z, x, y, n))
    c, r = E - e0 * 1000 - .5, n1 * 1000 - N - .5
    c0, r0 = int(c.min()) - m, int(r.min()) - m
    H = np.full((int(r.max()) + m + 2 - r0, int(c.max()) + m + 2 - c0), np.nan, np.float32)
    for e, k in keys:
        t = dgm_tile(e, k)
        if t is None:
            continue
        top, left = (n1 - 1 - k) * 1000 - r0, (e - e0) * 1000 - c0   # Ecke der Kachel im Fenster
        ys, xs = (slice(max(q, 0), max(min(q + 1000, size), 0)) for q, size in ((top, H.shape[0]), (left, H.shape[1])))
        H[ys, xs] = t[ys.start - top:ys.stop - top, xs.start - left:xs.stop - left]
    gap = np.isnan(H)
    if gap.all():
        return None
    weight = None
    if gap.any():
        weight = np.clip((ndimage.distance_transform_edt(~gap) - 4 * smooth) / 60, 0, 1)
        H = H[tuple(ndimage.distance_transform_edt(gap, return_distances=False, return_indices=True))]
    at = [r - r0, c - c0]
    out = [ndimage.map_coordinates(ndimage.gaussian_filter(H, smooth, order=o), at, order=1) for o in ((0, 1), (1, 0))]
    return *out, 1 if weight is None else ndimage.map_coordinates(weight, at, order=1)


def shade_tile(z, x, y, cfg, dgm):
    """Schummerung einer Kartenkachel: (PNG 512×512, also @2x scharf, Terrain Tiles verwendet?, DGM1 verwendet?). Schwarz =
    Schatten, Weiß = Licht, eben = durchsichtig. Licht von oben links wie in mini_paint(). dgm: DGM1 verfügbar."""
    import numpy as np
    from PIL import Image
    fine = dgm_slope(z, x, y, 512, cfg.get("smooth_m", 4)) if dgm and z >= DGM1_MINZOOM else None
    gx, gy, w = fine or (0, 0, 0)
    far = np.min(w) < 1   # Lücken im DGM1 oder kleine Zoomstufe
    if far:
        tx, ty = terrain_slope(z, x, y, 512)
        gx, gy = tx * (1 - w) + gx * w, ty * (1 - w) + gy * w
    k = cfg.get("exaggerate", 2)
    gx, gy = gx * k, gy * k
    lit = (gx + gy) / math.sqrt(2) / np.sqrt(1 + gx * gx + gy * gy)   # steigt es nach Südosten, liegt der Hang im Licht
    a = np.clip(np.abs(lit) * cfg.get("shade", .35) * 2, 0, 1)
    im = np.zeros((512, 512, 2), np.uint8)
    im[..., 0], im[..., 1] = np.where(lit > 0, 255, 0), np.round(a * 255)
    buf = io.BytesIO()
    Image.fromarray(im, "LA").convert("RGBA").save(buf, "PNG", compress_level=1)
    return buf.getvalue(), far, fine is not None


def dem_mosaic(tiles):
    """Terrain Tiles (Stufe 12) unter den Kartenkacheln, geglättet: (Höhen, x0, y0) mit der Ecke in Weltpixeln der Stufe 12."""
    import numpy as np
    from scipy import ndimage
    span = lambda i: (min(int(t[i] * 2.0 ** (12 - t[0])) for t in tiles) - 1, max(math.ceil((t[i] + 1) * 2.0 ** (12 - t[0])) for t in tiles) + 1)
    (x0, x1), (y0, y1) = span(1), span(2)
    with ThreadPoolExecutor(WORKERS) as pool:
        rows = [list(pool.map(lambda x: dem_tile(12, x, y).astype(np.float32), range(x0, x1))) for y in range(y0, y1)]
    return ndimage.gaussian_filter(np.block(rows), 1.5), x0 * 256, y0 * 256


def contour_features(H, step, min_len, lonlat):
    """Höhenlinien eines Rasters als GeoJSON-Features, jede fünfte mit w = 1. min_len: kürzere Linien (in Rasterzellen)
    sind Kuppen und Dellen von wenigen Metern und fallen weg. lonlat: (Spalte, Zeile) -> Länge, Breite in Grad."""
    import numpy as np
    from contourpy import contour_generator
    gen = contour_generator(z=H)
    feats = []
    for k in range(math.ceil(np.nanmin(H) / step), math.floor(np.nanmax(H) / step) + 1):
        lines = []
        for p in gen.lines(k * step):
            if np.hypot(*np.diff(p, axis=0).T).sum() >= min_len:
                lon, lat = lonlat(*simplify(p, .15).T)
                lines.append([[round(a, 6), round(b, 6)] for a, b in zip(lon.tolist(), lat.tolist())])
        if lines:
            feats.append({"type": "Feature", "properties": {"ele": k * step, "w": int(k % 5 == 0)},
                          "geometry": {"type": "MultiLineString", "coordinates": lines}})
    return feats


def simplify(p, tol):
    """Douglas-Peucker: Punkte weglassen, die weniger als tol neben der Linie liegen. Geschlossene Linien bleiben zu."""
    import numpy as np
    keep = np.zeros(len(p), bool)
    keep[[0, -1]] = True
    todo = [(0, len(p) - 1)]
    while todo:
        a, b = todo.pop()
        if b - a < 2:
            continue
        d, q = p[b] - p[a], p[a + 1:b] - p[a]
        n = math.hypot(*d)
        dist = np.abs(d[0] * q[:, 1] - d[1] * q[:, 0]) / n if n else np.hypot(*q.T)
        i = int(dist.argmax())
        if dist[i] > tol:
            keep[a + 1 + i] = True
            todo += [(a, a + 1 + i), (a + 1 + i, b)]
    return p[keep]


def contours_far(tiles, step):
    """Höhenlinien aus Terrain Tiles für die Kartenkacheln bis z14."""
    import numpy as np
    H, x0, y0 = dem_mosaic(tiles)
    size = 256 * 2 ** 12
    return contour_features(H, step, 12, lambda c, r: (
        (x0 + c + .5) / size * 360 - 180, np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * (y0 + r + .5) / size))))))


def contours_near(tiles, step, smooth):
    """Höhenlinien für die Kartenkacheln ab z15 aus dem DGM1, gemittelt auf 4 m. Lücken (Landesgrenze) füllen Terrain
    Tiles; die Höhen beider Modelle gehen über 200 m ineinander über. Gibt (Features, Terrain Tiles verwendet?) zurück.
    ponytail: ein Raster für die ganze Fläche (20 km im Quadrat = 100 MB), für größere Radien in Blöcke teilen."""
    import numpy as np
    from scipy import ndimage
    keys = {k for t in tiles for k in dgm_keys(*t, 0)}
    e0, e1, n0, n1 = min(k[0] for k in keys), max(k[0] for k in keys) + 1, min(k[1] for k in keys), max(k[1] for k in keys) + 1
    H = np.full(((n1 - n0) * 250, (e1 - e0) * 250), np.nan, np.float32)
    for e, n in keys:
        t = dgm_tile(e, n)
        if t is not None:
            r, c = (n1 - 1 - n) * 250, (e - e0) * 250
            H[r:r + 250, c:c + 250] = t.reshape(250, 4, 250, 4).mean((1, 3))
    lonlat = lambda c, r: [np.degrees(v) for v in utm32_inv(e0 * 1000 + 2 + 4 * np.asarray(c, float), n1 * 1000 - 2 - 4 * np.asarray(r, float))][::-1]
    gap = np.isnan(H)
    if gap.any():
        dem, x0, y0 = dem_mosaic(tiles)
        lon, lat = lonlat(*np.meshgrid(np.arange(H.shape[1]), np.arange(H.shape[0])))
        size = 256 * 2 ** 12
        x, y = (lon + 180) / 360 * size - x0 - .5, (1 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2 * size - y0 - .5
        far = ndimage.map_coordinates(dem, [y, x], order=1, mode="nearest")
        w = np.clip(ndimage.distance_transform_edt(~gap) / 50, 0, 1) if not gap.all() else 0
        H = np.where(gap, far, far * (1 - w) + np.nan_to_num(H) * w)
    return contour_features(ndimage.gaussian_filter(H, smooth / 4), step, 40, lonlat), gap.any()


def add_contours(style, cfg, tiles, dgm, before):
    """Höhenlinien ([relief] contours/contours_far/color) unter Wasser, Häusern und Straßen, über der Schummerung: bis z14
    aus Terrain Tiles, ab z15 aus dem DGM1. Auf z12 nur jede fünfte Linie, darunter keine. Gibt die Quellenangaben zurück."""
    used = set()
    layers = []
    far = [t for t in tiles if 12 <= t[0] < DGM1_MINZOOM]
    near = [t for t in tiles if t[0] >= DGM1_MINZOOM]
    for name, part, step in (("far", far, cfg.get("contours_far", 0)), ("near", near, cfg.get("contours", 0))):
        if not (part and step):
            continue
        if name == "near" and dgm:
            # Linien brauchen mehr Glättung als die Schummerung, sonst zittern sie an Böschungen und Hauskanten
            feats, terrain = contours_near(part, step, 2 * cfg.get("smooth_m", 4))
            used |= {DGM1_CREDIT} | ({TERRAIN_CREDIT} if terrain else set())
        else:
            feats = contours_far(part, step)
            used.add(TERRAIN_CREDIT)
        style["sources"][f"contours-{name}"] = {"type": "geojson", "data": {"type": "FeatureCollection", "features": feats}}
        for w in (0, 1):   # Stil-Zoom = Leaflet-Zoom - 1
            layers.append({"id": f"contours-{name}-{w}", "type": "line", "source": f"contours-{name}", "filter": ["==", ["get", "w"], w],
                           "minzoom": DGM1_MINZOOM - 1 if name == "near" else 12 - w,
                           **({"maxzoom": DGM1_MINZOOM - 1} if name == "far" else {}),
                           "layout": {"line-join": "round"},
                           "paint": {"line-color": cfg["color"], "line-opacity": cfg.get("line_opacity", .5) * (1 if w else .7),
                                     "line-width": ["interpolate", ["linear"], ["zoom"], 12, .9 if w else .5, 17, 1.8 if w else 1]}})
    style["layers"][before:before] = layers
    return used


def shade_tiles(f, cfg, tiles, dgm):
    """Schummerung aller Kartenkacheln als MBTiles-Datei f. Gibt die Quellenangaben zurück."""
    f.unlink(missing_ok=True)
    used, zs = set(), [t[0] for t in tiles]
    with closing(sqlite3.connect(f)) as db, ThreadPoolExecutor(POST_WORKERS) as pool:
        db.executescript("create table metadata (name text, value text);"
                         "create table tiles (zoom_level integer, tile_column integer, tile_row integer, tile_data blob);"
                         "create unique index tile_index on tiles (zoom_level, tile_column, tile_row);")
        db.executemany("insert into metadata values (?, ?)", {
            "name": "relief", "format": "png", "type": "overlay", "version": "1", "bounds": "-180,-85,180,85",
            "minzoom": str(min(zs)), "maxzoom": str(max(zs))}.items())
        for (z, x, y), (data, far, near) in zip(
                tiles, progress(pool.map(lambda t: shade_tile(*t, cfg, dgm), tiles), len(tiles), "Relief")):
            db.execute("insert into tiles values (?, ?, ?, ?)", (z, x, 2 ** z - 1 - y, data))
            used |= ({TERRAIN_CREDIT} if far else set()) | ({DGM1_CREDIT} if near else set())
        db.commit()
    return used


def add_relief(style, cfg, tiles, name):
    """[relief] im Stil (Nutzerwunsch 2027-01-01): Schummerung als Rasterebene und Höhenlinien unter Wasser, Häusern,
    Straßen und Beschriftung, über den Flächen; die decken beides also von selbst ab. tiles: gebrauchte Kartenkacheln (z, x, y).
    Ab z15 in NRW aus dem DGM1, sonst Terrain Tiles. Gibt die Quellenangaben zurück."""
    dgm = False
    fine = [t for t in tiles if t[0] >= DGM1_MINZOOM]
    if fine:
        keys = sorted({k for t in fine for k in dgm_keys(*t, 4 * cfg.get("smooth_m", 4) + 70)})
        try:
            dgm = dgm_load(keys)
        except (OSError, ValueError, http.client.HTTPException) as e:
            print(f"DGM1 nicht geladen ({e}), Relief nur aus Terrain Tiles; später mit --force neu rendern", flush=True)
    i = next(i for i, l in enumerate(style["layers"]) if l["id"] == "waterway_tunnel")
    try:
        used = add_contours(style, cfg, tiles, dgm, i)
        if cfg.get("shade"):
            used |= shade_tiles(DATA / f"relief-{name}.mbtiles", cfg, tiles, dgm)
            style.setdefault("metadata", {})["relief"] = f"relief-{name}.mbtiles"   # tileserver() bindet die Datei ein
            style["sources"]["relief"] = {"type": "raster", "url": "mbtiles://{relief}", "tileSize": 256}
            style["layers"].insert(i, {"id": "relief", "type": "raster", "source": "relief", "paint": {"raster-fade-duration": 0}})
    except (OSError, http.client.HTTPException) as e:
        print(f"Terrain Tiles nicht geladen ({e}), Relief unvollständig; später mit --force neu rendern", flush=True)
        used = {c for c in (DGM1_CREDIT, TERRAIN_CREDIT) if any(k.startswith("contours-") for k in style["sources"])}
    return sorted(used)


def terrain_grid(img, ox, oy, k, z, cfg, mpp, flat=False):
    """Geländeraster (terrain im holo-Block, Holotisch; Nutzerwunsch 2026-11-27): Quadratraster (cell Weltpixel, also
    gleich groß auf dem Bildschirm wie das alte Muster), jede Linie um die Geländehöhe (relief(), m × scale Weltpixel,
    höchstens max_px) in Richtung angle nach oben versetzt, wie die Gebäudescheiben. Auf bebauten Flächen (Blau im
    Gebäude-Durchgang, BEBAUT) und um Gebäude (pad_m) flach, weich ausgeblendet (fade Weltpixel, ≤ 24 wegen des Kachelrands).
    Unter Gebäudegrundrissen kein Raster (wie vorher das Hintergrundmuster). Rückgabe (Deckung, Farbe, Deckung der Sterne,
    Sternfarbe), terrain_light() macht daraus die Ebene für screen()."""
    import numpy as np
    from PIL import Image, ImageDraw
    from scipy import ndimage
    h, w, _ = img.shape
    cov = img[..., 1]
    cell, cap = cfg.get("cell", 16), cfg.get("max_px", 40)
    ang = math.radians(cfg.get("angle", 12))
    if flat:
        flatness = np.ones((h, w))
    else:
        built = img[..., 2] > .5
        bld = cov > .3
        if bld.any():
            built |= ndimage.distance_transform_edt(~bld) <= cfg.get("pad_m", 25) / mpp * k
        sig = min(cfg.get("fade", 20), 24) * k
        flatness = np.clip(2 * ndimage.gaussian_filter(built.astype(float), sig, mode="nearest"), 0, 1)
    ss = 2   # Linien doppelt so fein zeichnen und verkleinern = Kantenglättung
    W, H = w * ss, h * ss
    core, glow, cells = (Image.new("L", (W, H)) for _ in range(3))
    dc, dg, dz = (ImageDraw.Draw(im) for im in (core, glow, cells))
    stars = np.zeros((2, h, w))   # Knoten: [hell, schwach] als Einzelpunkte, danach mit star_kernel() gefaltet
    wc = max(1, round(cfg.get("width", .7) * k * ss))
    wg = max(1, round(cfg.get("glow_width", 1.6) * k * ss))
    x0, x1 = ox - cap - cell, ox + w / k + cap + cell          # Weltpixel; Linien von unterhalb können hereinragen
    y0, y1 = oy - cap - cell, oy + h / k + cap + cell
    cxs = np.arange(math.ceil(x0 / cell) * cell, x1, cell)
    cys = np.arange(math.ceil(y0 / cell) * cell, y1, cell)
    def lift(gx, gy):  # Weltpixel -> versetzte Bildpixel (× ss)
        sh = cfg.get("line_shift", 0)   # 8-Bit: halbes Weltpixel, damit eine 1 px breite Linie genau einen Block füllt
        px, py = (gx + sh - ox) * k, (gy + sh - oy) * k
        f = ndimage.map_coordinates(flatness, [py, px], order=1, mode="nearest")
        d = 0 if flat else np.clip(relief(gx, gy, z, cfg) * cfg.get("scale", .25), -cap, cap) * (1 - f) * k
        return (px + d * math.sin(ang)) * ss, (py - d * math.cos(ang)) * ss
    # Unregelmäßigkeit (Nutzerwunsch 2026-11-27, Vorbilder: Partikelraster und Raster mit Leuchtknoten), alles per ihash an
    # ganzzahligen Rasterindizes, daher nahtlos: Segmente (zwischen zwei Knoten) in zufälliger Helligkeit seg_low … 1,
    # ein Anteil lit davon voll mit stärkerem Schein; Knoten als Lichtpunkte, ein Anteil nodes hell mit Schein; ein Anteil
    # cells der Zellen schwach gefüllt (cell_fill)
    rnd = lambda a, b, sd: float(ihash(np.int64(a), np.int64(b), sd))
    lo, lit = cfg.get("seg_low", 1), cfg.get("lit", 0)
    step = 1 / k                                               # ein Bildpixel Abstand zwischen den Stützpunkten
    lines = [(vertical, c, t) for vertical, consts, t in ((True, cxs, np.arange(y0, y1, step)), (False, cys, np.arange(x0, x1, step)))
             for c in consts]
    QX, QY = lift(np.concatenate([np.full_like(t, c) if v else t for v, c, t in lines]),
                  np.concatenate([t if v else np.full_like(t, c) for v, c, t in lines]))   # ein relief()-Aufruf für alle
    o = 0
    for vertical, c, t in lines:
        qx, qy = QX[o:o + len(t)], QY[o:o + len(t)]
        o += len(t)
        seg = np.floor(t / cell).astype(np.int64)
        cuts = np.flatnonzero(np.diff(seg)) + 1
        ci = round(c / cell)
        for a, b in zip(np.r_[0, cuts], np.r_[cuts, len(t) - 1]):
            sj = int(seg[a])
            key = (ci, sj) if vertical else (sj + 100003, ci)
            on = rnd(*key, 61) < lit
            v = 1 if on else lo + (1 - lo) * rnd(*key, 62)
            pts = list(zip(qx[a:b + 1].tolist(), qy[a:b + 1].tolist()))
            dg.line(pts, fill=int(255 * min(1, v * (2.5 if on else 1))), width=wg * (2 if on else 1))
            dc.line(pts, fill=int(255 * v), width=wc)
    if cfg.get("nodes") or cfg.get("cells"):
        GX, GY = np.meshgrid(cxs, cys)
        NX, NY = lift(GX.ravel(), GY.ravel())
        NX, NY = NX.reshape(GX.shape), NY.reshape(GX.shape)
        II, JJ = np.round(GX / cell).astype(np.int64), np.round(GY / cell).astype(np.int64)
        for x, y, a, b in zip(NX.ravel() / ss, NY.ravel() / ss, II.ravel(), JJ.ravel()):
            xi, yi = int(round(x)), int(round(y))
            if 0 <= xi < w and 0 <= yi < h:
                stars[0 if rnd(a, b, 63) < cfg.get("nodes", 0) else 1, yi, xi] += 1
        for yy in range(GX.shape[0] - 1):
            for xx in range(GX.shape[1] - 1):
                if rnd(II[yy, xx], JJ[yy, xx], 64) < cfg.get("cells", 0):
                    dz.polygon([(NX[yy, xx], NY[yy, xx]), (NX[yy, xx + 1], NY[yy, xx + 1]),
                                (NX[yy + 1, xx + 1], NY[yy + 1, xx + 1]), (NX[yy + 1, xx], NY[yy + 1, xx])], fill=255)
    small = lambda im: np.asarray(im.resize((w, h), Image.BOX), float) / 255
    c_, g_ = small(core), small(glow)
    alpha = c_ + cfg.get("glow", .25) * g_
    sa = np.zeros((h, w))
    if stars.any():  # Leuchtpunkte als vierstrahliger Stern (Nutzervorlage star-grid-corner.svg), Strahlen auf den Linien;
        from scipy.signal import fftconvolve   # eigene Lage in star_color, sonst nie heller als die Linie darunter
        r = cfg.get("star_r", 9) * k
        sa = cfg.get("node_glow", 1) * fftconvolve(stars[0], star_kernel(r), mode="same")
        sa += .55 * fftconvolve(stars[1], star_kernel(r * .35), mode="same")
    alpha += cfg.get("cell_fill", .08) * small(cells)
    if cfg.get("clouds"):  # Differenz-Wolken: |fbm1 - fbm2| an Weltkoordinaten, Adern mit geringer Deckung
        yy, xx = np.mgrid[0:h:4, 0:w:4]
        u, v = ox + xx / k, oy + yy / k
        sc = cfg.get("cloud_scale", 300)
        fbm = lambda sd: sum(wt * vnoise(u / (sc * f), v / (sc * f), sd + o) for o, (wt, f) in enumerate(((.55, 1), (.3, .5), (.15, .25))))
        cover = np.clip(np.abs(fbm(71) - fbm(81)) * cfg.get("cloud_gain", 3.5), 0, 1)
        cover = ndimage.zoom(cover, 4, order=1)[:h, :w]
        floor = 1 - cfg["clouds"]
        mod = floor + (1 - floor) * cover
        if cfg.get("sparkle"):  # Partikel: in schwachen Zonen zerfallen die Linien in Pünktchen, im Schein funkelt es
            ix = np.round(ox * k).astype(np.int64) + np.arange(w)[None, :]
            iy = np.round(oy * k).astype(np.int64) + np.arange(h)[:, None]
            grain = ihash(ix, iy, 91)
            keep = grain < .3 + .7 * cover
            alpha = alpha * np.where(keep, 1, .12)
            alpha += cfg["sparkle"] * (ihash(ix, iy, 92) < .06 * cover) * np.clip(g_ * 3, 0, 1)
        alpha = alpha * mod
        sa = sa * mod
    if cfg.get("static"):  # Rauschen wie ein toter Fernsehkanal (Cyberspace): Körnung je Bildpixel, an Weltkoordinaten
        ix = np.round(ox * k).astype(np.int64) + np.arange(w)[None, :]
        iy = np.round(oy * k).astype(np.int64) + np.arange(h)[:, None]
        alpha = alpha + cfg["static"] * ihash(ix, iy, 93) ** 3
    free = 1 - np.clip(cov / .5, 0, 1)
    rgb = lambda c: np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)]) / 255
    col = rgb(cfg.get("color", "#1f5a80"))
    return np.clip(alpha, 0, 1) * free, col, np.clip(sa, 0, 1) * free, rgb(cfg.get("star_color", cfg.get("color", "#1f5a80")))


def mosaic(img, ox, oy, k, cfg, z=None):
    """Römisches Mosaik (mosaic = {…} im Stil, Nutzerwunsch 2026-12-01): unregelmäßige Steine aus einem weltfesten
    Raster (cell Weltpixel, je Zelle ein um jitter versetzter Mittelpunkt, jedes Pixel gehört zum nächsten = Voronoi),
    Steinfarbe = Mittel der Karte im Stein, gerastet auf die Farben des Stils (palette, setzt post_of()), je Stein eine
    von drei Helligkeiten (shade), Fugen (grout Weltpixel breit, Farbe grout_color), Steinkante dunkler (bevel).
    Alles hängt an ganzzahligen Zellen (ihash), daher nahtlos."""
    import numpy as np
    hexc = lambda c: np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], float) / 255
    h, w, _ = img.shape
    yy, xx = np.mgrid[0:h, 0:w]
    cell = cfg.get("cell", 6)
    u, v = (ox + (xx + .5) / k) / cell, (oy + (yy + .5) / k) / cell
    ci, cj = np.floor(u).astype(np.int64), np.floor(v).astype(np.int64)
    jit = cfg.get("jitter", .8)
    d1, d2 = np.full((h, w), 9.), np.full((h, w), 9.)
    bi, bj = ci.copy(), cj.copy()
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            i, j = ci + di, cj + dj
            px, py = i + .5 + (ihash(i, j, 501) - .5) * jit, j + .5 + (ihash(i, j, 502) - .5) * jit
            d = np.hypot(u - px, v - py)
            closer = d < d1
            d2 = np.where(closer, d1, np.minimum(d2, d))
            bi, bj, d1 = np.where(closer, i, bi), np.where(closer, j, bj), np.where(closer, d, d1)
    lab = (bi - bi.min()) * (bj.max() - bj.min() + 1) + (bj - bj.min())
    n = lab.max() + 1
    # Steinfarbe = häufigste Palettenfarbe im Stein (ein Mittelwert rastete Kantenpixel auf fremde Farben: Sprenkel);
    # Linienfarben (Straßen, Wege, Bahn) zählen line_boost-fach, sonst verschwänden schmale Straßen zwischen den Steinen
    pal = np.array([hexc(c) for c in cfg["palette"]])
    P = len(pal)
    idx = ((img[..., None, :] - pal) ** 2).sum(-1).argmin(-1)
    wt = np.where(np.isin(np.arange(P), [cfg["palette"].index(c) for c in cfg.get("lines", [])]), cfg.get("line_boost", 3), 1.)
    votes = np.bincount((lab * P + idx).ravel(), wt[idx].ravel(), n * P).reshape(n, P)
    stone = pal[votes.argmax(1)][lab]
    shade = 1 + np.round((ihash(bi, bj, 503) - .5) * 2.99) * cfg.get("shade", .06)   # −1, 0, +1 Stufen
    e = (d2 - d1) / 2 * cell   # Abstand zur Steingrenze in Weltpixeln (Näherung)
    g = cfg.get("grout", .7) / 2
    edge = np.clip(1 - (e - g) / cfg.get("bevel_w", 1.2), 0, 1) * cfg.get("bevel", .25)
    out = np.clip(stone * (shade * (1 - edge))[..., None], 0, 1)
    return np.where((e < g)[..., None], hexc(cfg.get("grout_color", "#d9d0bf")), out)


def linocut(img, ox, oy, k, cfg, z=None):
    """Linolschnitt (linocut = {…} im Stil, Nutzerwunsch 2026-12-01): Papier, Schwarz und eine Zweitfarbe. Jeder Pixel
    wird als Anteil a einer Druckfarbe gelesen (Gerade Papier→ink bzw. Papier→ink2, die mit dem kleineren Rest gewinnt);
    a ≥ solid = volle Farbe, a ≤ blank = Papier, dazwischen Schnittlinien (Hohleisen) der Breite a mit eigener Richtung
    je Tonband (bands/angles), gewellt (bend) und an- und abschwellend. Ränder per Weltrauschen ausgefranst (warp),
    Papierflecken in der Farbe (speck). Alles an Weltkoordinaten, daher nahtlos."""
    import numpy as np
    hexc = lambda c: np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], float) / 255
    h, w, _ = img.shape
    yy, xx = np.mgrid[0:h, 0:w]
    u, v = ox + (xx + .5) / k, oy + (yy + .5) / k   # Weltpixel
    ws, wp = cfg.get("warp_scale", 5), cfg.get("warp", 1.2)
    sx = np.clip(np.round(xx + (vnoise(u / ws, v / ws, 601) - .5) * 2 * wp * k), 0, w - 1).astype(int)
    sy = np.clip(np.round(yy + (vnoise(u / ws, v / ws, 602) - .5) * 2 * wp * k), 0, h - 1).astype(int)
    src = img[sy, sx]
    paper = hexc(cfg.get("paper", "#efe6d2"))
    inks = [hexc(cfg.get("ink", "#1b1a19")), hexc(cfg.get("ink2", "#c23a2b"))]
    fit = []   # (Anteil, Rest) je Druckfarbe: Projektion auf die Gerade Papier → Farbe
    for ink in inks:
        d = ink - paper
        a = np.clip(((src - paper) @ d) / (d @ d), 0, 1)
        fit.append((a, ((src - paper - a[..., None] * d) ** 2).sum(-1)))
    use2 = fit[1][1] < fit[0][1]
    a = np.where(use2, fit[1][0], fit[0][0])
    band = np.digitize(a, cfg.get("bands", [.3, .5, .7]))
    th = np.radians(np.array(cfg.get("angles", [45, -30, 0, 60]), float))[band]
    p = cfg.get("period", 3.5)
    bend = cfg.get("bend", .8) * (vnoise(u / 40, v / 40, 603) - .5) * 2   # in Perioden: Schnitte folgen keiner Linealkante
    phase = (u * np.cos(th) + v * np.sin(th)) / p + bend
    swell = (vnoise(u / 9, v / 9, 604) - .5) * cfg.get("swell", .35)   # Schnitt mal breiter, mal schmaler
    ink = (phase % 1) < a + swell
    ink = np.where(a >= cfg.get("solid", .85), True, np.where(a <= cfg.get("blank", .08), False, ink))
    ink &= vnoise(u / 1.6, v / 1.6, 605) > cfg.get("speck", .1)   # Linol nimmt die Farbe nie ganz an
    return np.where(ink[..., None], np.where(use2[..., None], inks[1], inks[0]), paper)


@functools.lru_cache(maxsize=None)
def glyph_atlas(file, chars, w, h):
    """Masken (0..1) der Zeichen chars, je w×h Pixel, Grundlinie bei 78 %, Schriftgröße so, dass die Dickte w füllt."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(str(ROOT / "fonts-src" / file), round(w / .6))
    out = []
    for c in chars:
        im = Image.new("L", (w, h))
        ImageDraw.Draw(im).text((w / 2, h * .78), c, fill=255, font=font, anchor="ms")
        out.append(np.asarray(im) / 255)
    return np.array(out)


def ascii_art(img, ox, oy, k, cfg, z=None):
    """ASCII (ascii = {…} im Stil, Nutzerwunsch 2026-12-01): weltfestes Zeichenraster (cell = [Breite, Höhe] Weltpixel),
    je Zelle ein Zeichen wie in einem Roguelike. Die häufigste Stilfarbe der Zelle entscheidet (palette/lines setzt
    post_of(), Linienfarben zählen line_boost-fach): Farbe aus chars (Hex → Zeichen: # Haus, ≈ Wasser …) = dieses
    Zeichen; Linienfarbe = - / | \\ nach der Lage ihrer Pixel in der Zelle, + an Kreuzungen; sonst ramp nach Helligkeit.
    Zeichenfarbe = die Stilfarbe, aufgehellt (lift). Ganzzahlige Zellen, daher nahtlos."""
    import numpy as np
    hexc = lambda c: np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], float) / 255
    h, w, _ = img.shape
    cw, ch = cfg.get("cell", [5, 10])
    W, H = round(cw * k), round(ch * k)
    X, Y = round(ox * k) + np.arange(w), round(oy * k) + np.arange(h)
    ci, cj = X // W, Y // H
    lab = (cj - cj.min())[:, None] * (ci.max() - ci.min() + 1) + (ci - ci.min())[None, :]
    n = lab.max() + 1
    pal = np.array([hexc(c) for c in cfg["palette"]])
    P = len(pal)
    idx = ((img[..., None, :] - pal) ** 2).sum(-1).argmin(-1)
    lines = [cfg["palette"].index(c) for c in cfg.get("lines", []) if c != cfg["bg"]]   # Ränder in Grundfarbe zählen nicht
    wt = np.where(np.isin(np.arange(P), lines), cfg.get("line_boost", 3), 1.)
    wt[cfg["palette"].index(cfg["bg"])] = cfg.get("bg_weight", .5)   # Grund nur, wo wirklich nichts ist
    dom = np.bincount((lab * P + idx).ravel(), wt[idx].ravel(), n * P).reshape(n, P).argmax(1)
    # Lage der Pixel der Zellfarbe: Kovarianz → Richtung und Streckung
    on = (idx == dom[lab]).ravel()
    lx = np.broadcast_to((X % W)[None, :] - W / 2, (h, w)).ravel()
    ly = np.broadcast_to((Y % H)[:, None] - H / 2, (h, w)).ravel()
    m = lambda q: np.bincount(lab.ravel()[on], q[on], n)
    c0 = np.maximum(m(np.ones_like(lx)), 1)
    mx, my = m(lx) / c0, m(ly) / c0
    sxx, syy, sxy = m(lx * lx) / c0 - mx * mx, m(ly * ly) / c0 - my * my, m(lx * ly) / c0 - mx * my
    ang = np.degrees(.5 * np.arctan2(2 * sxy, sxx - syy)) % 180   # Hauptachse, Bild-y nach unten
    ev = np.hypot(sxx - syy, 2 * sxy)
    elong = ev / np.maximum(sxx + syy, 1e-9)
    ramp = cfg.get("ramp", " .:;=+*#%@")
    chars = ramp + "-\\|/+" + "".join(cfg.get("chars", {}).values())
    lum = pal.max(-1)
    out = np.round(np.clip((lum - lum.min()) / max(1 - lum.min(), 1e-6), 0, 1) * (len(ramp) - 1)).astype(int)[dom]
    isline = np.isin(dom, lines)
    out = np.where(isline, np.where(elong < cfg.get("cross", .35), len(ramp) + 4,
                                    len(ramp) + np.round(ang / 45).astype(int) % 4), out)
    for i, hx in enumerate(cfg.get("chars", {})):
        out = np.where(dom == cfg["palette"].index(hx.lower()), len(ramp) + 5 + i, out)
    col = pal / np.maximum(lum[:, None], 1e-6) * np.clip(cfg.get("lift", .35) + lum, 0, 1)[:, None]
    atlas = glyph_atlas(cfg.get("font", "ibm-plex-mono/IBMPlexMono-Bold.ttf"), chars, W, H)
    g = atlas[out[lab], (Y % H)[:, None], (X % W)[None, :]][..., None]
    bg = hexc(cfg["bg"])
    return bg * (1 - g) + col[dom][lab] * g


def ascii_gap(data, labels, x, y, cfg):
    """ASCII: Zeichenzellen unter der Beschriftung (samt Rand) leeren, sonst laufen die Zeichen durch Straßennamen und
    Nummern (Nutzerwunsch 2027-01-01). Ganze Zellen im selben weltfesten Raster wie ascii_art().
    ponytail: eine Zelle auf der Kachelgrenze sieht nur die Schrift der eigenen Kachel, ihr Zeichen kann halb stehen."""
    import numpy as np
    from PIL import Image
    im, a = np.array(Image.open(io.BytesIO(data)).convert("RGB")), np.asarray(labels.convert("RGBA"))[..., 3] > 60
    n = a.shape[0]
    k = n // 256
    (cw, ch), t = cfg.get("cell", [5, 10]), np.arange(n)
    ci, cj = (x * n + t) // round(cw * k), (y * n + t) // round(ch * k)
    ci, cj = ci - ci[0], cj - cj[0]
    hit = np.zeros((cj[-1] + 1, ci[-1] + 1), bool)
    yy, xx = np.nonzero(a)
    hit[cj[yy], ci[xx]] = True
    hit[:, 1:-1] |= hit[:, :-2] | hit[:, 2:]   # eine Zelle Luft links und rechts, sonst stehen Zeichen in den Wortlücken
    im[hit[cj][:, ci]] = [int(cfg["bg"][i:i + 2], 16) for i in (1, 3, 5)]
    return png(Image.fromarray(im))


def screen(data, light, blend=None):
    """Licht (PNG, Schwarz = nichts) aufhellend über die Kachel legen (Hologramm). blend = "overlay": Ebene auf Grau 0.5
    (Geländeraster). blend = "folie" (helle Partner,
    2026-11-27): als Farbfilter multiplizieren, Filter = 1 - max(Licht) + Licht, also färbt Licht im Farbton ein und
    dunkelt ab, Schwarz bleibt ohne Wirkung. Fast weißes Licht (Deckelkanten) verschwindet dabei auf hellem Grund."""
    import numpy as np
    from PIL import Image
    a = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), float) / 255
    b = np.asarray(Image.open(io.BytesIO(light)).convert("RGB"), float) / 255
    if blend == "folie":
        out = a * (1 - b.max(-1, keepdims=True) + b)
    elif blend == "overlay":  # Ebene mit neutralem Grau 0.5 (terrain_light()); Kontrast steigt, Farbton der Karte bleibt
        out = np.where(a < .5, 2 * a * b, 1 - 2 * (1 - a) * (1 - b))
    else:
        out = 1 - (1 - a) * (1 - b)
    buf = io.BytesIO()
    Image.fromarray((out * 255).round().astype(np.uint8)).save(buf, "PNG")
    return buf.getvalue()


def wc_tile(base, z, x, y, sfx, post):
    """Kachel mit Pixel-Nachbearbeitung post = (watercolor|halftone, cfg): 3×3 Nachbarn (parent() merkt sie sich, jede wird von bis zu neun Kacheln gebraucht)
    zusammensetzen, mit einem Viertel Kachel Rand bearbeiten, Mitte ausschneiden."""
    import numpy as np
    from PIL import Image
    n = 2 ** z
    def get(i, j):
        try:
            if callable(base):   # cutter(): Karte samt Beschriftung (glitch)
                return np.asarray(base(z, x + i, y + j, sfx).convert("RGB"))
            return np.asarray(Image.open(io.BytesIO(parent(f"{base}/{z}/{(x + i) % n}/{y + j}{sfx}.png"))).convert("RGB"))
        except OSError:  # außerhalb der Welt (Pol): Mitte wiederholen
            return get(0, 0)
    big = np.concatenate([np.concatenate([get(i, j) for i in (-1, 0, 1)], 1) for j in (-1, 0, 1)], 0)
    s = big.shape[0] // 3
    m = s * 3 // 4 if post[0] is glitch else s // 4  # glitch verschiebt weiter (Reichweite in glitch())
    img = big[s - m:2 * s + m, s - m:2 * s + m] / 255
    k = s / 256
    out = post[0](img, x * 256 - m / k, y * 256 - m / k, k, post[1], z)[m:m + s, m:m + s]
    buf = io.BytesIO()
    Image.fromarray((out * 255).round().astype(np.uint8)).save(buf, "PNG")
    return buf.getvalue()


def wc_static(data, post, k=1, z=17):
    """Wasserfarben auf einem einzelnen Bild (README-Vorschau, Static-API; k = Bildpixel je Weltpixel), ohne Nachbarn."""
    import numpy as np
    from PIL import Image
    img = np.asarray(Image.open(io.BytesIO(data)).convert("RGB")) / 255
    buf = io.BytesIO()
    Image.fromarray((post[0](img, 0, 0, k, post[1], z) * 255).round().astype(np.uint8)).save(buf, "PNG")
    return buf.getvalue()


def post_of(meta):
    """Pixel-Nachbearbeitung eines Stils: (Funktion, Einstellungen) aus watercolor/halftone/glitch = {…}, sonst None."""
    for key, fn in (("watercolor", watercolor), ("halftone", halftone), ("glitch", glitch), ("linocut", linocut)):
        if key in meta:
            return fn, meta[key]
    for key, fn in (("mosaic", mosaic), ("ascii", ascii_art)):
        if key in meta:   # Palette = Flächen- und Linienfarben des Stils (ohne Schrift)
            paint = {g: {p: v for p, v in props.items() if not p.startswith("text-")} for g, props in meta.get("paint", {}).items()}
            hexes = lambda o: sorted(set(c.lower() for c in re.findall(r"#[0-9a-fA-F]{6}", json.dumps(o))))
            lines = hexes({g: v.get("line-color") for g, v in paint.items() if "fill-color" not in v and "background-color" not in v})
            bg = paint.get("background", {}).get("background-color", "#000000").lower()
            return fn, {**meta[key], "palette": hexes(paint), "lines": lines, "bg": bg}
    return None


def over(data, labels):
    """Beschriftung (RGBA, transparenter Grund) über die Kachel legen."""
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    im.alpha_composite(Image.open(io.BytesIO(labels)).convert("RGBA"))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "PNG")
    return buf.getvalue()


PIXEL_TEXT = 11  # --pixel 4 mit normaler Schrift: Geviert in Rasterpixeln (9 unlesbar; Regel in CLAUDE.md)
PIXEL_SS = 3  # --pixel: Vorfahrkachel in 3-facher Auflösung, je 3×3 = ein 8-Bit-Pixel (Schrift rastet ins Pixelraster)


def lowres(data, f, qx, qy):
    """--pixel f: Stück (qx, qy) der Vorfahrkachel (f = 2: Eltern, 4: Großeltern), in PIXEL_SS-facher Auflösung
    gerendert = die 256/f echten 8-Bit-Pixel der Kachel, je PIXEL_SS² Bildpixel. Die Vorfahrkachel ist im Stil gröber
    gezeichnet, Striche und Schrift sind also 1/f so groß; dither_tiles() fasst zusammen und vergrößert um f."""
    from PIL import Image
    s = 256 * PIXEL_SS // f
    im = Image.open(io.BytesIO(data)).convert("RGBA").crop((qx * s, qy * s, qx * s + s, qy * s + s))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


PIXEL_MIN_LINE = 1.7  # --pixel: Mindestbreite von Linien in Rasterpixeln, sonst reißen sie im Raster ab
PIXEL_COLORS = 16   # --pixel: Farben der Karte je Stil (eine Palette für alle Kacheln)
ROAD_GLOBS = ("minor", "service", "link", "secondary", "primary", "trunk", "motorway", "path")  # --pixel: Umrisse
LABEL_COLORS = 8    # --pixel: Farben der Beschriftungsebene (Schrift, Rand, Symbole), kommen zur Palette dazu
OUTLINE_STEP = 24   # --pixel: Helligkeitssprung (0–255), ab dem ein Flächenpixel zum Umriss wird
PIXEL_HALO = 2      # --pixel: Randbreite um Schrift (px im 128er-Raster, also 2 Schriftpixel)
TEXT_MERGE = 24     # --pixel: Textfarben näher als das (RGB-Abstand) werden eine Palettenfarbe


def style_colors(toml_path):
    """Alle Hex-Farben der Stil-Datei und die Textfarben darunter (auch in match-Ausdrücken)."""
    src = Path(toml_path).read_text()
    texts = set(re.findall(r'#[0-9a-fA-F]{6}', " ".join(re.findall(r'text-color\s*=(.*)', src))))
    return sorted(set(re.findall(r'"(#[0-9a-fA-F]{6})"', src))), texts


def pixel_palette(px, cand, force=(), n=PIXEL_COLORS):
    """Palette aus den Farben cand (Hex) der Stil-Datei: jede gewichtet mit der Zahl der Pixel px, die ihr am nächsten
    liegen. Erst die häufigste, dann alle Farben aus force, auch ohne Gewicht (dünne Schrift hat kaum reine Pixel),
    fast gleiche zusammengefasst; dann jeweils die mit dem größten Abstand × log(Gewicht)."""
    import numpy as np
    cv = np.array([[int(h[i:i + 2], 16) for i in (1, 3, 5)] for h in cand], float)
    u, c = np.unique(px, axis=0, return_counts=True)
    w = np.bincount((((u[:, None].astype(float) - cv[None]) ** 2).sum(-1)).argmin(1), weights=c, minlength=len(cv))
    order = np.argsort(-w)
    pal = [cv[order[0]]]
    for i in order:
        if cand[i] in force and min(((cv[i] - q) ** 2).sum() for q in pal) > TEXT_MERGE ** 2:
            pal.append(cv[i])
    pal = pal[:n]
    while len(pal) < n:
        score = np.min([((cv - q) ** 2).sum(1) for q in pal], axis=0) ** .5 * np.log1p(w)
        if score.max() <= 0:  # keine weitere Farbe kommt in den Pixeln vor
            break
        pal.append(cv[score.argmax()])
    return np.array(pal)


def split_labels(style, shift=True):
    """--pixel: Stil in Karte ohne Beschriftung und Beschriftung allein (transparenter Grund) teilen. MapLibre richtet
    Beschriftungen nur nach anderen Beschriftungen aus. Die Beschriftung wird eine Stufe feiner gerendert als die Karte
    (OpenMapTiles hat POIs erst ab z14, zwei Stufen gröber fehlten sie ganz): Zoomverschiebung eine Stufe zurück,
    Schrift und Rand doppelt so groß, dither_tiles() fasst doppelt so große Blöcke zusammen.
    shift=False (watercolor): nur teilen, die Beschriftung bleibt, wie sie ist."""
    m, lab = json.loads(json.dumps(style)), json.loads(json.dumps(style))
    for l in m["layers"]:
        if l["type"] == "symbol":
            l.setdefault("layout", {})["visibility"] = "none"
    for l in lab["layers"]:
        lay, paint = l.setdefault("layout", {}), l.setdefault("paint", {})
        if l["type"] != "symbol":
            lay["visibility"] = "none"
            continue
        if not shift:
            continue
        for kind in (lay, paint):
            for k, v in kind.items():
                if k != "text-size":
                    kind[k] = zoom_shift(v, -1)
        for k in ("minzoom", "maxzoom"):
            if k in l:
                l[k] += 1
        if "text-size" in lay:
            lay["text-size"] = scale_out(lay["text-size"], 2)
        if "text-halo-width" in paint:
            paint["text-halo-width"] = scale_out(paint["text-halo-width"], 2)
    return m, lab


def snap_labels(li, text, b):
    """Beschriftung ins 8-Bit-Raster: MapLibre setzt sie auf Bruchteile von Pixeln, Striche liegen dann halb in zwei
    b×b-Blöcken und keiner bekommt genug (Querbalken verschwinden). Je Beschriftung (zusammenhängende Pixel der
    Ebene) die Verschiebung um 0 bis b-1 Bildpixel wählen, bei der die Schrift die Blöcke am eindeutigsten
    füllt oder frei lässt. li: Palettenindex je Bildpixel (-1 = leer), text: Schriftmaske, Seiten Vielfache von b."""
    import numpy as np
    from scipy import ndimage
    lab, _ = ndimage.label(ndimage.binary_dilation(li >= 0, iterations=b))
    out = np.full_like(li, -1)
    for i, sl in enumerate(ndimage.find_objects(lab), 1):
        sl = tuple(slice(q.start // b * b, -(-q.stop // b) * b) for q in sl)   # auf ganze Blöcke
        own = lab[sl] == i
        part, tpart = np.where(own, li[sl], -1), text[sl] & own
        best = None
        for dy in range(b):
            for dx in range(b):
                tmp = np.roll(tpart, (dy, dx), (0, 1))  # Rand der Region ist leer (Dilatation), kein Umlauf
                c = tmp.reshape(tmp.shape[0] // b, b, tmp.shape[1] // b, b).sum((1, 3))
                score = np.minimum(c, b * b - c).sum()
                if best is None or score < best[0]:
                    best = (score, dy, dx)
        shifted = np.roll(part, best[1:], (0, 1))
        out[sl] = np.where(shifted >= 0, shifted, out[sl])
    return out


def snap_tiles(lis, is_text, b):
    """snap_labels() über Gruppen von BLOCK × BLOCK Kacheln statt je Kachel, sonst rückt ein Name diesseits und jenseits
    einer Kachelgrenze verschieden weit und zerfranst dort. lis: {Kacheldatei: Palettenindizes}, wird ersetzt."""
    import numpy as np
    groups = {}
    for f in lis:
        z, x, y = int(f.parts[-3]), int(f.parts[-2]), int(f.stem)
        groups.setdefault((z, x // BLOCK, y // BLOCK), []).append((f, x % BLOCK, y % BLOCK))
    for g in groups.values():
        s = lis[g[0][0]].shape[0]
        big = np.full((BLOCK * s, BLOCK * s), -1, np.int8)
        for f, x, y in g:
            big[y * s:y * s + s, x * s:x * s + s] = lis[f]
        big = snap_labels(big, (big >= 0) & is_text[np.maximum(big, 0)], b)
        for f, x, y in g:
            lis[f] = big[y * s:y * s + s, x * s:x * s + s].copy()


def dither_tiles(files, toml_path, retina):
    """--pixel, zweiter Durchgang im Stil von 8-Bit-Kunst. Karte (f) und Beschriftung (f.labels.png, transparent)
    kommen getrennt in PIXEL_SS-facher Auflösung. Karte: eine Palette für alle Kacheln, je PIXEL_SS² Bildpixel die
    häufigste Palettenfarbe (Leuchtschein und Glättung werden harte Stufen), verirrte Einzelpixel weg, dunkle Umrisse,
    Wasser mit Wellenstrichen und Grün mit Punktmuster. Beschriftung: eigene kleine Palette, ins Raster gerückt, je
    Block Schrift ab 4/9 Deckung, sonst Rand/Symbol ab 4/9; dann in die Kachel eingebacken. Ohne Glättung auf 256
    (@2x 512) px."""
    if not files:                                         # --missing ohne neue Kacheln (z. B. nur zmax gesenkt)
        return []
    import numpy as np
    from PIL import Image
    t = tomllib.loads(Path(toml_path).read_text())
    cand, texts = style_colors(toml_path)
    maps = {f: np.asarray(Image.open(f).convert("RGB")) for f in files}
    labs = {f: np.asarray(Image.open(f.with_suffix(".labels.png")).convert("RGBA")) for f in files}
    sample = np.concatenate([m[::2, ::2].reshape(-1, 3) for m in maps.values()])
    pal = pixel_palette(sample, cand)
    ls = np.concatenate([l[l[..., 3] > 200][:, :3] for l in labs.values()] + [np.zeros((1, 3), np.uint8)])
    lpal = pixel_palette(ls, cand, texts, LABEL_COLORS)
    is_text = np.array([any(((lpal[i] - np.array([int(h[j:j + 2], 16) for j in (1, 3, 5)])) ** 2).sum()
                            <= TEXT_MERGE ** 2 for h in texts) for i in range(len(lpal))])
    hexrgb = lambda h: np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], float)
    nearest = lambda c, skip=-1: int(np.where(np.arange(len(pal)) == skip, np.inf, ((pal - c) ** 2).sum(1)).argmin())
    paint = t["paint"]  # Ortsnamen: je nach Stil label_* oder *label*
    ink = hexrgb((paint.get("label_*") or paint["*label*"])["text-color"])
    n = next(iter(maps.values())).shape[0] // PIXEL_SS  # 128 oder 64 echte Pixel je Kachel
    y, x = np.mgrid[:n, :n]
    textures = []  # (Palettenindex der Fläche, Musterfarbe, Maske)
    for key, mask in [("water*", (y % 4 == 1) & ((x + 3 * (y // 4)) % 8 < 3)),          # Wellenstriche
                      ("park", ((x % 4 == 0) & (y % 4 == 0)) | ((x % 4 == 2) & (y % 4 == 2)))]:  # Punkte
        c = t["paint"].get(key, {}).get("fill-color")
        i = nearest(hexrgb(c)) if c else 0
        if i > 0 and i not in [j for j, _, _ in textures]:  # nur eigene Flächenfarbe, nie der Grund (0)
            textures.append((i, nearest(pal[i] * .65 + ink * .35, skip=i), mask))
    # Umrisse wie in Sierra-Spielen: Flächenpixel (Grund, Landnutzung, Gebäude …: je > 3 % der Pixel) neben einem
    # deutlich helleren Pixel werden zur dunkelsten Farbe; Leuchtstufen lösen das nicht aus
    lum = pal @ [.299, .587, .114]
    share = np.bincount(((sample[:, None].astype(float) - pal) ** 2).sum(-1).argmin(1), minlength=len(pal)) / len(sample)
    area, dark = share > .03, int(lum.argmin())
    road = np.zeros(len(pal), bool)  # Palettenfarben der Straßen und Wege (line-color der Straßen-Muster im Stil)
    for glob, props in t.get("paint", {}).items():
        if any(k in glob for k in ROAD_GLOBS) and isinstance(props.get("line-color"), str):
            road[nearest(hexrgb(props["line-color"]))] = True
    flat = [int(v) for v in np.concatenate([pal, lpal]).flatten()]
    flat += [0] * (768 - len(flat))
    blocks = lambda m: m.reshape(n, PIXEL_SS, n, PIXEL_SS).transpose(0, 2, 1, 3).reshape(n, n, -1, 1)
    near = lambda img, p: (((img[..., None, :].astype(float) - p) ** 2).sum(-1)).argmin(-1)
    b = 2 * PIXEL_SS  # Beschriftung eine Stufe feiner gerendert (split_labels)
    lis = {f: np.where(l[..., 3] > 127, near(l[..., :3], lpal), -1).astype(np.int8) for f, l in labs.items()}
    snap_tiles(lis, is_text, b)
    out = []
    for f in files:
        idx = (blocks(near(maps[f], pal)) == np.arange(len(pal))).sum(2).argmax(-1)  # je Block die häufigste Farbe
        # verirrte Einzelpixel: alle vier Nachbarn gleich und anders als das Pixel -> Nachbarfarbe
        p = np.pad(idx, 1, mode="edge")
        n4 = np.stack([p[:-2, 1:-1], p[2:, 1:-1], p[1:-1, :-2], p[1:-1, 2:]])
        idx = np.where((n4 == n4[0]).all(0) & (n4[0] != idx), n4[0], idx)
        p = np.pad(idx, 1, mode="edge")
        n4 = np.stack([p[:-2, 1:-1], p[2:, 1:-1], p[1:-1, :-2], p[1:-1, 2:]])
        # Umriss nur an Straßen und Wegen (nicht an Gebäuden und Landnutzung, sonst bekommt jeder helle Fleck schwarze
        # Nachbarn), und nur neben Stellen aus mindestens zwei Pixeln; einzeln übrig gebliebene Umrisspixel fallen weg
        twin = np.pad((n4 == idx).any(0), 1)
        t4 = np.stack([twin[:-2, 1:-1], twin[2:, 1:-1], twin[1:-1, :-2], twin[1:-1, 2:]])
        edge = (np.where(t4 & road[n4], lum[n4], -1e9).max(0) - lum[idx] > OUTLINE_STEP) & area[idx]
        e = np.pad(edge, 1)
        friends = sum(e[1 + dy:e.shape[0] - 1 + dy, 1 + dx:e.shape[1] - 1 + dx]
                      for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx)
        idx = np.where(edge & (friends > 0), dark, idx)
        for i, c, mask in textures:
            idx = np.where((idx == i) & mask, c, idx)
        li = lis[f]  # Beschriftung: je Block entscheiden
        cnt = (li.reshape(n, b, n, b).transpose(0, 2, 1, 3).reshape(n, n, -1, 1) == np.arange(len(lpal))).sum(2)
        tc = np.where(is_text, cnt, 0)
        need = b * b * 4 / 9
        lab = np.where(tc.sum(-1) >= need, tc.argmax(-1), np.where(cnt.sum(-1) >= need, cnt.argmax(-1), -1))
        idx = np.where(lab >= 0, len(pal) + lab, idx)
        f.with_suffix(".labels.png").unlink()
        im = Image.fromarray(idx.astype(np.uint8), "P")
        im.putpalette(flat)
        if retina:
            out.append(f.with_name(f.stem + "@2x.png"))
            im.resize((512, 512), Image.NEAREST).save(out[-1])
        im.resize((256, 256), Image.NEAREST).save(f)
        out.append(f)
    return out


def readme_previews(a, mb):
    """Je Stil ein 512×512-Bild auf Zoom 12 ohne Marker nach docs/previews/<stil>.png (für die README)."""
    dest = ROOT / "docs" / "previews"
    dest.mkdir(parents=True, exist_ok=True)
    for st in sorted((ROOT / "styles").glob("*.toml")):
        meta = tomllib.loads(st.read_text())
        style = build_style(st, meta.get("preview_font", meta.get("font")), (a.lat, a.lon))[0]
        url = f"/static/{a.lon},{a.lat},12/512x512.png"
        post, holo = post_of(meta), meta.get("holo")
        if holo:
            style, bld = holo_split(style, "terrain" in holo)
        crisp = holo or (post and post[0] is not glitch)   # wie in render(): glitch trifft auch die Schrift
        if crisp:  # Karte und Beschriftung getrennt, wie in render()
            style, labels = split_labels(style, shift=False)
        with tileserver(style, f"readme-{st.stem}", mb) as base:
            data = fetch(base + url)
        if post:
            data = wc_static(data, post, 1, 13)
        if holo:
            with tileserver(bld, f"readme-{st.stem}-holo", mb) as base:
                bimg = fetch(base + url)
                if "terrain" in holo:
                    data = screen(data, wc_static(bimg, (terrain_light, dict(holo["terrain"], lat=a.lat)), 1, 13),
                                  holo["terrain"].get("blend"))
                data = screen(data, wc_static(bimg, (holo_light, dict(holo, lat=a.lat)), 1, 13), holo.get("blend"))
        if crisp:
            with tileserver(labels, f"readme-{st.stem}-labels", mb) as base:
                data = over(data, fetch(base + url))
        if meta.get("stains"):   # Flecken/Nordlicht wie in den Kacheln (Bild wie eine @2x-Kachel bei 0/0)
            data = stain_png(data, 0, 0, meta["stains"])
        data = quantize(data, a.colors or meta.get("colors", 32))
        (dest / f"{st.stem}.png").write_bytes(data)
        optimize([dest / f"{st.stem}.png"])
        data = (dest / f"{st.stem}.png").read_bytes()
        print(f"{st.stem}: {len(data) / 1e3:.0f} kB", flush=True)
    readme_gallery()


def readme_gallery():
    """Je Kategorie eine Collage docs/previews/grid-<kategorie>.png (zwei Familien je Zeile, Hell links, Dunkel rechts)
    und der README-Abschnitt zwischen den vorschau-Markern: Collage plus eine Linkzeile je Familie (Nutzerwunsch 2026-11-28,
    die Tabelle mit 62 Bildern war zu lang und zu breit fürs Handy)."""
    dest = ROOT / "docs" / "previews"
    fams = {}
    for st in (ROOT / "styles").glob("*.toml"):
        m = tomllib.loads(st.read_text())
        if (dest / f"{st.stem}.png").exists():
            fams.setdefault((m.get("category", "standard"), m.get("family", m["title"])), []).append((m, st.stem))
    md = []
    for cat, head in (("standard", "Standard"), ("nerd", "Nerd")):
        rows = sorted(((min(m.get("order", 50) for m, _ in v), fam), sorted(v, key=lambda e: e[0].get("mode") == "dark"))
                      for (c, fam), v in fams.items() if c == cat)
        args = []
        for _, v in rows:
            for m, stem in v:
                args += ["-label", m["title"], str(dest / f"{stem}.png")]
        grid = dest / f"grid-{cat}.png"
        out = subprocess.run(["magick", "montage", "-font", str(ROOT / "fonts-src/fira-sans/FiraSans-Regular.ttf"),
                              "-pointsize", "15", "-fill", "#1f2328", "-background", "#eaeef2", *args,
                              "-tile", "4x", "-geometry", "256x256+4+4", "png:-"], capture_output=True, check=True).stdout
        grid.write_bytes(quantize(out, 256))
        optimize([grid])
        md += [f"### {head}", "", f'<a href="docs/previews/{grid.name}"><img src="docs/previews/{grid.name}" '
               f'alt="Alle {head}-Stile"></a>', ""]
        md += [f"**{fam}**: " + " · ".join(f"[{m['title']}](docs/previews/{stem}.png)" for m, stem in v) + "  "
               for (_, fam), v in rows]
        md += [""]
    readme = ROOT / "README.md"
    text = readme.read_text()
    a, b = "<!-- vorschau:start -->", "<!-- vorschau:end -->"
    readme.write_text(text[:text.index(a) + len(a)] + "\n" + "\n".join(md) + text[text.index(b):])


STATUS = {"stil": "", "kacheln": ""}
_status_lock = threading.Lock()


def status(**kw):
    """Statuszeile unten im Terminal (Nutzerwunsch 2026-11-27): Stilfortschritt mit ETA und Kacheln des aktuellen Stils.
    Scrollbereich ohne die letzte Zeile, so scrollt auch die Ausgabe von podman & Co. darüber weg. Nur auf einem Terminal."""
    if not sys.stdout.isatty():
        return
    with _status_lock:
        STATUS.update(kw)
        cols, rows = shutil.get_terminal_size()  # ponytail: Größenänderung während des Laufs wird erst beim nächsten Aufruf beachtet
        if not getattr(status, "rows", None) == rows:
            if not getattr(status, "rows", None):
                import atexit
                atexit.register(lambda: sys.stdout.write("\0337\033[r\0338\n") and sys.stdout.flush())
            sys.stdout.write(f"\n\033[1A\0337\033[1;{rows - 1}r\0338")   # Platz schaffen, dann Bereich setzen
            status.rows = rows
        text = " · ".join(v for v in STATUS.values() if v)[:cols - 1]
        sys.stdout.write(f"\0337\033[{rows};1H\033[2K\033[7m{text}\033[0m\0338")
        sys.stdout.flush()


def progress(it, n, phase):
    """pool.map-Ergebnisse durchreichen und dabei die Kachelzahl in der Statuszeile zählen."""
    for i, r in enumerate(it, 1):
        status(kacheln=f"{phase} {i}/{n} {100 * i // max(n, 1)}%")
        yield r


def render(a, style_file, out, mb, font=None, standalone=True, keep=False):
    """Kacheln + config.json nach out/; standalone: zusätzlich eigene index.html mit Leaflet (Website-Karte)."""
    zmin, zmax = map(int, a.zoom.split("-"))
    tag = style_file.stem + ("-8bit" if a.pixel else "")   # kurz für die Statuszeile (schmale Terminals)
    status(kacheln=f"{tag} baut")
    vw, vh = map(int, a.viewport.split("x"))
    b = bbox(a.lat, a.lon, a.radius)
    # ponytail: high zooms only near the marker; Leaflet upscales z(detail_from-1) outside
    d = bbox(a.lat, a.lon, min(a.radius, a.detail_radius))
    fb = bbox(a.lat, a.lon, a.radius + 1)   # Figuren bis 1 km über den Rand (Leaflet zeigt bei z15 etwas mehr)
    style, title, attribution, font = build_style(style_file, font, (a.lat, a.lon), a.pixel, (mb, fb))
    # Fingerabdruck aller Eingaben: Style-JSON (Figuren, Bahnen, Sprite-Name mit Inhalts-Hash stecken darin), Stil-TOML,
    # Ausschnitt/Format und die mbtiles. ponytail: Python-Code (stain_png, dither_tiles …) fehlt, dann --force
    # [anim] läuft nur im Browser: nicht im Fingerabdruck, sonst rendert jede Änderung an Wolken alle Kacheln neu
    toml_text = strip_anim(Path(style_file).read_text())
    params = [a.lat, a.lon, a.zoom, a.radius, a.viewport, a.retina, a.detail_from, a.detail_radius, a.format,
              a.colors, a.pixel, False, mb.stat().st_mtime, toml_text]   # False: früher --streets-only, hält alte Hashes gültig
    fp = hashlib.sha256(json.dumps([style, params], sort_keys=True, default=str).encode()).hexdigest()[:16]
    done = out / "config.json"
    meta = tomllib.loads(Path(style_file).read_text())
    anim = anim_cfg(meta, style, a.pixel)
    if not a.force and done.exists() and (old := json.loads(done.read_text())).get("hash") == fp:
        set_anim(out, old, anim)  # nur [anim] geändert: Konfiguration nachtragen, Kacheln bleiben
        print(f"unverändert, übersprungen: {out}")
        return
    jobs = [(z, x, y, sfx) for z in range(zmin, zmax + 1)
            for x, y in (tiles_for(d, z, 0, 0) if z >= a.detail_from else tiles_for(b, z, vw, vh))
            for sfx in (["", "@2x"] if a.retina else [""])]
    credits = []   # Quellen, die nur genannt werden, wenn sie verwendet wurden (für --reindex in config.json)
    if meta.get("relief") and not a.pixel:   # nach dem Fingerabdruck: [relief] steht schon im Stil-TOML
        pad = range(-1, 2) if post_of(meta) else (0,)   # wc_tile() braucht die Nachbarkacheln
        credits += add_relief(style, meta["relief"], sorted({(z, x + i, y + j) for z, x, y, _ in jobs for i in pad for j in pad}), out.name)
    wc = post_of(meta)  # Wasserfarben/Druckraster: nur die Karte bearbeiten, Beschriftung danach scharf obenauf
    holo = meta.get("holo")  # Hologramm: Gebäude als eigener Durchgang, holo_light() legt sie aufhellend über die Karte
    if holo:
        style, bld = holo_split(style, "terrain" in holo)
    mini = None if a.pixel else meta.get("mini")  # Miniatur-Bemalung (Grimdark): Gebäudemasken als eigener Durchgang
    if mini:
        mbld = mini_split(style)
    tris = None
    if mini and mini.get("lod2") and zmax >= LOD2_MINZOOM:
        try:
            tris = lod2_load(bbox(a.lat, a.lon, a.radius + .5))
        except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
            print(f"LoD2 nicht geladen ({e}), Dachrelief wird erfunden; später mit --force neu rendern")
        if tris is not None:
            credits.append(LOD2_CREDIT)
    attribution = ", ".join(filter(None, [attribution, *credits]))
    bricks = None if a.pixel else meta.get("bricks")  # Klötzchen: Gebäude aus ganzen Steinen (brick_paint())
    if bricks:
        style, kbld = brick_split(style)
    # Beschriftung scharf obenauf, außer bei glitch: dort trifft der Fehler auch die Schrift (Nutzerwunsch 2026-11-27)
    crisp = holo or mini or bricks or (wc and wc[0] is not glitch)
    if a.pixel or crisp:  # Beschriftung getrennt rendern, dither_tiles()/over() backt sie ein
        style, labels = split_labels(style, shift=bool(a.pixel) or not (wc or holo or mini or bricks))  # 8-Bit: eine Stufe feiner
    stains = meta.get("stains")  # Versuch: Flecken eingebacken
    colors = a.colors or meta.get("colors", 32)  # colors im Stil: weiche Verläufe (Lichthöfe) brauchen mehr als 32
    crops = []   # --pixel: (Kachel, Beschriftungs-Vorfahrkachel (z, x, y, Suffix), f, qx, qy)
    with tileserver(style, out.name, mb) as base:
        if not keep:  # keep: vorhandene Kacheln behalten (z. B. nur @2x ergänzen)
            shutil.rmtree(out / "tiles", ignore_errors=True)
        ext = "webp" if a.format == "webp" else "png"
        parent.cache_clear()  # gleiche URL (Port 8089) für jeden Stil
        if a.pixel and ext != "png":
            sys.exit("--pixel nur mit PNG")
        if ext == "png" and not shutil.which("pngquant"):
            sys.exit("pngquant fehlt (für --format png): sudo dnf install pngquant, oder --format webp")

        path = lambda z, x, y, sfx: out / "tiles" / str(z) / str(x) / f"{y}{sfx}.{ext}"
        count = len(jobs)
        if keep:
            jobs = [j for j in jobs if not path(*j).exists()]
        glitched = wc and wc[0] is glitch and not a.pixel   # Schrift steckt in der Karte, braucht Nachbarn
        baked = not (a.pixel or wc or holo or mini or bricks)   # Karte samt Beschriftung in einem Durchgang
        if glitched:
            cut = cutter(base, [(z, x + i, y + j, sfx) for z, x, y, sfx in jobs for i in (-1, 1) for j in (-1, 1)])
        elif baked:
            cut = cutter(base, jobs)
        if glitched or baked:
            jobs = sorted(jobs, key=cut.order)

        def get(job):
            z, x, y, sfx = job
            f = path(*job)
            f.parent.mkdir(parents=True, exist_ok=True)
            if a.pixel:  # 8-Bit: Viertel der Elternkachel; Palette, Muster und @2x erst in dither_tiles()
                if sfx:
                    return None
                n, fl = a.pixel.bit_length() - 1, a.pixel // 2  # Zoomstufen nach oben; Beschriftung eine weniger
                crops.append((f, (z - n + 1, x >> n - 1, y >> n - 1, f"@{PIXEL_SS}x"), fl, x % fl, y % fl))
                f.write_bytes(lowres(parent(f"{base}/{z - n}/{x >> n}/{y >> n}@{PIXEL_SS}x.png"),
                                     a.pixel, x % a.pixel, y % a.pixel))
                return f
            elif wc or holo or mini or bricks:  # Gebäude, Bemalung, Beschriftung und pngquant erst in weiteren Durchgängen
                if ext != "png":
                    sys.exit("watercolor/halftone/glitch/holo nur mit PNG")
                data = wc_tile(cut if glitched else base, z, x, y, sfx, wc) if wc else fetch(f"{base}/{z}/{x}/{y}{sfx}.png")
                f.write_bytes(data if crisp else quantize(data, colors))
                return f
            else:
                data = png(cut(*job), "WEBP" if ext == "webp" else "PNG")
                if stains and ext == "png":
                    data = stain_png(data, x, y, stains)
            if ext == "png":  # Palette mit wenigen Farben, ohne Dithering (gemessen: kleiner als WebP, gleiche Qualität)
                data = quantize(data, colors)
            f.write_bytes(data)
            return f if ext == "png" else None

        # tileserver-gl rendert parallel (Renderer-Pools in style/config.json); so viele Anfragen gleichzeitig
        with ThreadPoolExecutor(POST_WORKERS if wc or stains else WORKERS) as pool:
            written = [f for f in progress(pool.map(get, jobs), len(jobs), tag) if f]
    if a.pixel and holo:  # 8-Bit-Hologramm: Licht auf der ganzen Vorfahrkachel, jedes Kind schneidet sich sein Stück heraus,
        # dann pixelt dither_tiles() alles zusammen. Eine Stufe feiner als die Karte (wie die Beschriftung): Planetiler
        # hat in z13 fast keine Gebäude (Innenstadt: 1 statt 216 in z14), z15 in 8 Bit kommt sonst aus z13
        fl = a.pixel // 2
        hp, n = pixel_holo(holo, fl, line=a.pixel / fl), a.pixel.bit_length() - 2
        def tz(f):
            return int(f.parts[-3]), int(f.parts[-2]), int(f.stem)
        parent.cache_clear()
        with tileserver(bld, out.name + "-holo", mb) as base:
            def anc(key):  # (Raster, Gebäude) als PNG für eine Vorfahrkachel in PIXEL_SS-facher Auflösung
                z, x, y = key
                sfx = f"@{PIXEL_SS}x"
                ter = wc_tile(base, z, x, y, sfx, (terrain_light, hp["terrain"])) if "terrain" in hp else None
                return key, ter, wc_tile(base, z, x, y, sfx, (holo_light, hp))
            keys = sorted({(z - n, x >> n, y >> n) for z, x, y in map(tz, written)})
            with ThreadPoolExecutor(WORKERS) as pool:
                lights = {k_: (t_, h_) for k_, t_, h_ in progress(pool.map(anc, keys), len(keys), f"{tag} Holo")}
        from PIL import Image
        side = 256 * PIXEL_SS // a.pixel   # Größe des Kartenstücks
        def cut(d, x, y):  # Stück der feineren Vorfahrkachel, auf die Größe des Kartenstücks verkleinert
            im = Image.open(io.BytesIO(lowres(d, fl, x % fl, y % fl))).convert("RGB").resize((side, side), Image.BOX)
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return buf.getvalue()
        for f in written:
            z, x, y = tz(f)
            ter, hol = lights[(z - n, x >> n, y >> n)]
            data = f.read_bytes()
            if ter:
                data = screen(data, cut(ter, x, y), hp["terrain"].get("blend"))
            f.write_bytes(screen(data, cut(hol, x, y), hp.get("blend")))
    if a.pixel:
        parent.cache_clear()
        with tileserver(labels, out.name + "-labels", mb) as base:
            cut = cutter(base, [c[1] for c in crops])
            crops.sort(key=lambda c: cut.order(c[1]))
            with ThreadPoolExecutor(WORKERS) as pool:
                list(progress(pool.map(lambda c: c[0].with_suffix(".labels.png").write_bytes(
                    lowres(png(cut(*c[1])), *c[2:])), crops), len(crops), f"{tag} Text"))
        status(kacheln=f"{tag} 8-Bit {len(written)}")
        written = dither_tiles(written, style_file, a.retina)
    def zxy(f):  # Kacheldatei -> z, x, y, Suffix
        y, sfx = f.stem.split("@") if "@" in f.stem else (f.stem, "")
        return int(f.parts[-3]), int(f.parts[-2]), int(y), "@" + sfx if sfx else ""
    if holo and not a.pixel:
        parent.cache_clear()
        with tileserver(bld, out.name + "-holo", mb) as base:
            with ThreadPoolExecutor(WORKERS) as pool:
                def holo_tile(f):
                    data = f.read_bytes()
                    if "terrain" in holo:  # Geländeraster zuerst, mit eigener Mischart, Gebäude darüber
                        data = screen(data, wc_tile(base, *zxy(f), (terrain_light, holo["terrain"])), holo["terrain"].get("blend"))
                    f.write_bytes(screen(data, wc_tile(base, *zxy(f), (holo_light, holo)), holo.get("blend")))
                list(progress(pool.map(holo_tile, written), len(written), f"{tag} Holo"))
    if mini:  # Bemalung; Ergebnis erst neben die Kachel schreiben, die Nachbarn brauchen noch die unbemalte Karte
        parent.cache_clear()
        with tileserver(mbld, out.name + "-mini", mb) as base:
            def mini_one(f):
                z, x, y, sfx = zxy(f)
                top = next(l for l in mbld["layers"] if l["id"] == "building-top")   # tileserver: Stil-Zoom = z − 1
                shift = zoom_value(top["paint"].get("fill-translate", [0, 0]), z - 1)
                data = mini_tile(out / "tiles", base, z, x, y, sfx, mini, tris, shift)
                if stains:  # Dunst über die bemalte Karte, unter die Beschriftung
                    data = stain_png(data, x, y, stains)
                (f.parent / f"{f.stem}.mini.png").write_bytes(data)
            with ThreadPoolExecutor(POST_WORKERS) as pool:
                list(progress(pool.map(mini_one, written), len(written), f"{tag} Bemalung"))
        for f in written:
            (f.parent / f"{f.stem}.mini.png").replace(f)
    if bricks:  # Steine über die Karte, Beschriftung danach
        parent.cache_clear()
        with tileserver(kbld, out.name + "-steine", mb) as base:
            with ThreadPoolExecutor(POST_WORKERS) as pool:
                list(progress(pool.map(lambda f: f.write_bytes(over(f.read_bytes(), wc_tile(
                    base, *zxy(f), (brick_paint, bricks)))), written), len(written), f"{tag} Steine"))
    if crisp and not a.pixel:  # 8-Bit: Beschriftung hat dither_tiles() schon eingebacken
        parent.cache_clear()
        with tileserver(labels, out.name + "-labels", mb) as base:
            cut = cutter(base, [zxy(f) for f in written])
            written.sort(key=lambda f: cut.order(zxy(f)))
            def lab(f):
                z, x, y, sfx = zxy(f)
                data, text = f.read_bytes(), cut(z, x, y, sfx)
                if wc and wc[0] is ascii_art:
                    data = ascii_gap(data, text, x, y, wc[1])
                f.write_bytes(quantize(over(data, png(text)), colors))
            with ThreadPoolExecutor(WORKERS) as pool:
                list(progress(pool.map(lab, written), len(written), f"{tag} Text"))
    status(kacheln=f"{tag} oxipng {len(written)}")
    optimize(written)  # nach dem Stoppen des Containers

    cfg = dict(lat=a.lat, lon=a.lon, zmin=zmin, zmax=zmax, retina=a.retina,
               detail_from=a.detail_from, bounds=[[b[0], b[1]], [b[2], b[3]]],
               detail=[[d[0], d[1]], [d[2], d[3]]], attribution=attribution,
               style=Path(style_file).stem, font=font, ext=ext, pixel=a.pixel, hash=fp, anim=anim)
    if credits:
        cfg["credits"] = credits  # für --reindex
    meta = tomllib.loads(Path(style_file).read_text())  # Gliederung der Vorschau
    cfg.update(category=meta.get("category", "standard"), mode=meta.get("mode", "light"),
               family=meta.get("family", meta.get("title", Path(style_file).stem)), order=meta.get("order", 50),
               overlay=meta.get("overlay"),
               marker=dict(meta.get("marker", {"type": "leaflet"}), label=a.label or "hier"), title=title)
    (out / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))  # liest write_previews()
    if standalone:  # eigenständige Kartenseite; für die Vorschau-Seite (--site) nicht nötig
        shutil.copytree(ROOT / "vendor" / "leaflet", out / "leaflet", dirs_exist_ok=True)
        write_page(out, dict(cfg, font_url=marker_font(cfg["marker"].get("font") or font, out)))
    write_previews(out.parent)
    size = sum(f.stat().st_size for f in (out / "tiles").rglob(f"*.{ext}"))
    print(f"{count} Kacheln, {size / 1e6:.1f} MB -> {out}")


def single_run():
    """Nur ein Lauf gleichzeitig (Nutzerwunsch 2027-01-01): Container und Port sind für alle Läufe dieselben, ein zweiter
    ersetzte den Container des ersten, und dessen restliche Kacheln kamen dann im falschen Stil. Die Sperre hängt am
    offenen Dateideskriptor: nach Absturz oder Strg+C gibt der Kernel sie frei. Ort je Port, nicht je Arbeitskopie."""
    f = open(Path(tempfile.gettempdir()) / f"make-tiles-{os.getuid()}-{PORT}.lock", "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.seek(0)
        sys.exit(f"make-tiles.py läuft schon ({f.read().strip() or 'unbekannter Prozess'}). Bitte warten, bis der Lauf "
                 "fertig ist, oder ihn mit Strg+C abbrechen.")
    f.truncate(0)
    f.write(f"PID {os.getpid()}: {' '.join(sys.argv[1:]) or 'ohne Optionen'}")
    f.flush()
    return f   # offen halten, sonst fällt die Sperre


def main():
    p = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Rendert Kartenkacheln für eine Website: ein kleiner Kartenausschnitt um einen Ort, als fertige\n"
                    "Bilddateien plus index.html mit Leaflet. Die Website lädt die Karte dann ohne fremde Server.\n"
                    "Ohne Angaben: Stil Clear, Bielefeld-Innenstadt, 5 km Umkreis -> out/clear/",
        epilog="Beispiele:\n"
               '  ./make-tiles.py --place "Sparrenburg, Bielefeld" --retina\n'
               "  ./make-tiles.py --lat 52.115 --lon 8.67 --style styles/north.toml --out out/kunde-xy\n"
               "  ./make-tiles.py --all --zoom 16-16 --radius 1.5    # alle Stile zum Vergleichen, Vorschau: out/index.html\n"
               "\nDas Ergebnis (Ordner mit tiles/, leaflet/, index.html) einfach auf den Webserver kopieren.")
    p._optionals.title = "Allgemein"
    p._actions[0].help = "diese Hilfe anzeigen"
    g = p.add_argument_group("Ort")
    g.add_argument("--place", metavar="ORT", help='Ort oder Adresse, z. B. "Sparrenburg, Bielefeld"; wird über '
                   "OpenStreetMap (Nominatim) in Koordinaten umgerechnet. Ersetzt --lat/--lon")
    g.add_argument("--lat", type=float, default=52.0211, help="Breitengrad des Markers (Standard: Bielefeld)")
    g.add_argument("--lon", type=float, default=8.5347, help="Längengrad des Markers")
    g.add_argument("--area", default="detmold-regbez", metavar="GEBIET",
                   help="OSM-Daten, die heruntergeladen werden: Gebietsname bei download.geofabrik.de, "
                        "muss den Ort enthalten (Standard: detmold-regbez)")
    g = p.add_argument_group("Ausschnitt")
    g.add_argument("--radius", type=float, default=5, metavar="KM",
                   help="wie weit man die Karte verschieben kann, in km um den Marker (Standard: 5)")
    g.add_argument("--zoom", default="10-18", metavar="VON-BIS",
                   help="Zoomstufen, 10 = Region, 14 = Stadtteil, 18 = Hausnummern (Standard: 10-18)")
    g.add_argument("--detail-from", type=int, default=17, metavar="STUFE",
                   help="ab dieser Zoomstufe nur noch die nähere Umgebung rendern, spart Dateien (Standard: 17)")
    g.add_argument("--detail-radius", type=float, default=1, metavar="KM",
                   help="Größe dieser näheren Umgebung in km (Standard: 1)")
    g.add_argument("--viewport", default="2560x1440", metavar="BxH",
                   help="größte erwartete Kartengröße auf dem Bildschirm in Pixeln (Standard: 2560x1440)")
    g = p.add_argument_group("Aussehen")
    g.add_argument("--style", metavar="DATEI", help="Kartenstil, eine Datei aus styles/ (Standard: styles/clear.toml)")
    g.add_argument("--font", metavar="SCHRIFT", help='Schrift der Beschriftung, z. B. "Fira Sans" (Liste: '
                   "style/fonts.toml; Standard: die Schrift des Stils)")
    g.add_argument("--label", metavar="TEXT", help='Text am Marker (Standard: "hier")')
    g.add_argument("--retina", action="store_true", help="zusätzlich Kacheln in doppelter Auflösung für scharfe "
                   "Darstellung auf Handys und hochauflösenden Bildschirmen (etwa 4× so viel Speicher)")
    g.add_argument("--pixel", type=int, nargs="?", const=4, default=0, choices=[2, 4],
                   help="Pixel-Look wie in alten Computerspielen; --pixel allein = grobe Pixel, --pixel 2 = feinere")
    g = p.add_argument_group("Dateien")
    g.add_argument("--out", metavar="ORDNER", help="Zielordner (Standard: out/<stilname>)")
    g.add_argument("--format", choices=["png", "webp"], default="png",
                   help="Bildformat der Kacheln; png ist meist am kleinsten (Standard: png)")
    g.add_argument("--colors", type=int, metavar="ANZAHL",
                   help="Farben je PNG-Kachel; weniger = kleinere Dateien (Standard: colors im Stil, sonst 32)")
    g = p.add_argument_group("Stile vergleichen")
    g.add_argument("--all", action="store_true",
                   help="alle Stile rendern, je in einen eigenen Ordner out/<stil>-<schrift>; Vergleich: out/index.html")
    g.add_argument("--all-fonts", action="store_true", help="mit --all: jeden Stil in allen passenden Schriften (dauert lange)")
    g.add_argument("--missing", action="store_true", help="mit --all oder --site: schon gerenderte überspringen")
    g.add_argument("--regenerate", action="store_true", help="mit --all oder --site: gerenderte Stile auflisten, "
                   "ausgewählte (Nummern) löschen und neu bauen; mit --missing nur diese und fehlende")
    g.add_argument("--force", action="store_true", help="auch unveränderte Stile neu rendern (sonst übersprungen; "
                   "nötig nach Änderungen am Python-Code, z. B. an Flecken oder 8-Bit)")
    g = p.add_argument_group("Wartung")
    g.add_argument("--reindex", action="store_true",
                   help="nur die HTML-Seiten in out/ und site/ neu schreiben, ohne neu zu rendern (nach Stil-Änderungen)")
    g.add_argument("--site", action="store_true", help="öffentliche Vorschau-Website nach site/ bauen (Einstellungen: site.toml)")
    g.add_argument("--readme-previews", action="store_true", help="Vorschaubilder der Stile für die README erzeugen")
    a = p.parse_args()
    lock = single_run()  # noqa: F841  bis zum Programmende halten
    if a.place:
        a.lat, a.lon = geocode(a.place)
    if a.pixel and not a.font:
        a.font = "VT323" if a.pixel == 2 else "Silkscreen"  # Alternativen in fonts.toml: Press Start 2P
    if a.reindex:
        for d in (ROOT / "out", ROOT / "site"):
            if d.exists():
                reindex(d, a.label)
        return
    zmin, zmax = map(int, a.zoom.split("-"))
    if not (0 <= zmin <= zmax <= 20):
        sys.exit("--zoom ungültig")

    if a.regenerate:
        if not (a.site or a.all):
            sys.exit("--regenerate nur mit --all oder --site")
        regenerate(ROOT / ("site" if a.site else "out"))
    if a.site:
        ensure_noto()
        ensure_glyphs()
        return build_site(a)
    mb = ensure_mbtiles(a.area)
    ensure_noto()
    ensure_glyphs()
    if a.readme_previews:
        return readme_previews(a, mb)
    if not a.all:
        st = Path(a.style or ROOT / "styles" / "clear.toml")
        render(a, st, Path(a.out) if a.out else ROOT / "out" / st.stem, mb, a.font)
        return
    for st in [Path(a.style)] if a.style else sorted((ROOT / "styles").glob("*.toml")):
        meta = tomllib.loads(st.read_text())
        if a.font:
            todo = [a.font]
        elif a.all_fonts:  # volle Matrix: jede Schrift der Gruppen des Stils
            todo = fonts(meta.get("fonts", ["sans", "serif"]))
        else:              # Vorschau: nur die Vorschau-Schrift des Stils
            todo = [meta.get("preview_font", meta.get("font", "Fira Sans"))]
        for font in todo:
            out = ROOT / "out" / f"{st.stem}-{font.lower().replace(' ', '-')}"
            if a.missing and (out / "index.html").exists():
                refresh_anim(a, st, out, mb, font)
                continue
            render(a, st, out, mb, font)


if __name__ == "__main__":
    main()
