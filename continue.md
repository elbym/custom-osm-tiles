# Weitermachen: Klötzchen 3D und LoD2-Gebäudehöhen

Stand 2026-11-29 (zweiter Rechner). Diese Datei nach getaner Arbeit löschen.

## Erledigt

- `data/heights/altstadt.osm` (1 km um 52.0205/8.5335): 3549 neue Höhen aus LoD2, 18 s.
- mbtiles-Neubau mit Höhen getestet: `data/sources/detmold-regbez-hoehen.osm.pbf` → Planetiler, ganzer Lauf
  inkl. Klötzchen-3D-Render 3 min. In der z14-Kachel der Altstadt liegen die `render_height` jetzt fein verteilt
  bei 1–41 m (statt OMT-Schätzstufen), die Türme sind sichtbar unterschiedlich hoch (1–7 Würfel, < `max_px`).

- `data/heights/bielefeld-5km.osm` (5 km um den Standard-Marker 52.0211/8.5347, 132 LoD2-Kacheln): 58014 neue
  Höhen (lockerere Zuordnung, osm-gebaeudehoehen-nrw `2fffe67`; unklar 13227 -> 2290); ersetzt `altstadt.osm`. Die mbtiles baut der nächste `make-tiles.py`-Lauf damit neu.

## Offen

- Hologramm/Holotisch/Cyberspace/Stadtlichter mit echten Höhen ansehen (rendern beim nächsten Lauf eh neu).
- Planetiler-Flag `--only-download` (nur nötig, wenn `data/sources/<gebiet>.osm.pbf` fehlt) ist ungetestet.
- Klötzchen 3D: `level_m`, `lean`, `skew` nach Geschmack nachjustieren; Nachtvariante fehlt; README-Tabelle
  (Renderzeit-Stufe „heavy“) und Galerie (`--readme-previews`) noch nicht ergänzt.
- osm-gebaeudehoehen-nrw: lokaler Zweig `sicherung-geofabrik-pyosmium` nur auf dem ersten Rechner, kann weg.
