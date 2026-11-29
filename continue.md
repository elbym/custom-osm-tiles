# Weitermachen: Klötzchen 3D und LoD2-Gebäudehöhen

Stand 2026-11-29. Alles ist committet und gepusht (custom-osm-tiles `a3774c7`, `1ed6d0f`; osm-gebaeudehoehen-nrw `b6daf51`).
Diese Datei nach getaner Arbeit löschen.

## Was neu ist

- **Klötzchen 3D** (`styles/kloetzchen-iso.toml`, Entwurf, eigene Familie): Steine als Voxeltürme in Schrägansicht,
  `[bricks] iso = { lean, skew, level_m, max_px }` → `brick_iso()` in `make-tiles.py`. Würfel = ceil(Höhe / 6 m).
  Getestet: Altstadt, 154 z16-Retina-Kacheln in 37 s, keine Nähte. Höhen bisher nur OMT-Schätzungen.
  `site.toml` schließt die Familie nicht aus, der nächste `--site`-Lauf veröffentlicht sie.
- **Gebäudehöhen vor Planetiler**: `.osm`-Dateien in `data/heights/` → `ensure_mbtiles()`/`add_heights()` trägt
  ihr `height` (nur wo OSM keins hat) in `data/sources/<gebiet>-hoehen.osm.pbf` ein → Planetiler `--osm-path`.
  Eine Höhen-Datei, die neuer ist als die mbtiles, löst den Neubau aus. Alle Stile sehen die Höhen über `render_height`.
  `add_heights()` getestet: 449 Höhen, 74 s für den ganzen Regierungsbezirk. Neubau der mbtiles noch **nicht** getestet.
- Über-Dialog nennt GeoBasis NRW LoD2 (steht dort immer, auch ohne Höhen-Dateien).

## Auf dem neuen Rechner

1. Pakete (Ubuntu; Fedora: `sudo dnf install osmium-tool python3-osmium`):
   ```sh
   sudo apt install python3-pyosmium osmium-tool pyosmium
   ```
   `python3-pyosmium` reicht für `make-tiles.py`; `lod2_heights.py` braucht zusätzlich `osmium` und
   `pyosmium-up-to-date` (Pakete `osmium-tool`, `pyosmium`).
2. Höhen erzeugen (Renderbereich, Standard ist 5 km um Bielefeld; erst klein anfangen, LoD2-Kacheln sind bis ~50 MB je km²):
   ```sh
   cd ~/repos/osm-gebaeudehoehen-nrw
   ./lod2_heights.py --lat 52.0205 --lon 8.5335 --radius 1 --out ~/repos/custom-osm-tiles/data/heights/altstadt.osm
   ```
   (`data/heights/` vorher anlegen.) `lod2_heights.py` hat einen eigenen, per Tagesdiff aktuellen Auszug; die IDs
   passen fast immer zum älteren Auszug von custom-osm-tiles, fehlende Wege werden einfach übersprungen.
3. mbtiles neu bauen und Klötzchen 3D rendern (Planetiler einige Minuten; danach rendert jeder Stil neu):
   ```sh
   cd ~/repos/custom-osm-tiles
   ./make-tiles.py --style styles/kloetzchen-iso.toml --lat 52.0205 --lon 8.5335 --radius 0.5 --zoom 16-16 --retina --out out/kloetzchen-iso
   magick \( out/kloetzchen-iso/tiles/16/34320/21640@2x.png out/kloetzchen-iso/tiles/16/34321/21640@2x.png +append \) \
          \( out/kloetzchen-iso/tiles/16/34320/21641@2x.png out/kloetzchen-iso/tiles/16/34321/21641@2x.png +append \) -append /tmp/iso.png
   ```
   Prüfen: Ausgabe „Gebäudehöhen: N Gebäude ergänzt“, Türme in der Altstadt unterschiedlich hoch.
   Auch Hologramm/Holotisch/Cyberspace/Stadtlichter ansehen, die profitieren mit.

## Offen

- Planetiler-Flag `--only-download` (nur nötig, wenn `data/sources/<gebiet>.osm.pbf` fehlt) ist ungetestet.
- Klötzchen 3D: `level_m`, `lean`, `skew` mit echten Höhen nachjustieren; Nachtvariante fehlt; README-Tabelle
  (Renderzeit-Stufe „heavy“) und Galerie (`--readme-previews`) noch nicht ergänzt.
- osm-gebaeudehoehen-nrw: lokaler Zweig `sicherung-geofabrik-pyosmium` (alter, ersetzter Commit) nur auf dem
  ersten Rechner, kann gelöscht werden.
