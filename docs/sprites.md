# Sprites: alle Symbole, Muster und Figuren

Übersicht über alle Bilder, die in die Karten-Sprites kommen: POI-Symbole, Flächenmuster, Figuren und die Grimdark-Siegel. Wer ein Symbol sucht oder wissen will, ob es ein Motiv schon gibt, findet es hier.

Das eigentliche Sprite baut `poi_sprite()` in `make-tiles.py` für jeden Stil eigens, in dessen Farben (in `style/sprites/`, nicht im Repo). Die Bögen hier zeigen die Quellen in neutralen Farben.

Neu erzeugen, wenn sich Symbole, Muster oder Figuren ändern (~5 s):

```sh
tools/gen_sprite_docs.py
```

## Inhalt

1. [POI-Symbole](#poi-symbole)
2. [Muster](#muster)
3. [Figuren](#figuren)
4. [Grimdark: Reinheitssiegel](#grimdark-reinheitssiegel)

## POI-Symbole

104 Symbole. Oben steht der Bildname im OSM-Bright-Sprite (= OpenMapTiles-Klasse), darunter das [Phosphor-Icon](https://phosphoricons.com/) (MIT). Rot mit `*` = eigene Nachzeichnung im Phosphor-Stil, weil Phosphor das Motiv nicht hat (`vendor/phosphor-extra/`).

- Zuordnung: `style/icons.toml`
- Auf der Karte: Symbol in der POI-Farbe des Stils auf einem Kreis in einer dezenten Variante der Akzentfarbe. Strichstärke nach Schriftgruppe (Mono fett, Serif leicht, sonst normal; hier: normal).

![POI-Symbole](sprites/poi.png)

## Muster

Flächenmuster für `fill-pattern` (32×32 px, hier 2× vergrößert und gekachelt), in den Farben des ersten Stils, der sie nutzt. Darunter: Stile, die das Muster verwenden.

- Zeichnungen: `vendor/patterns/<name>.svg`
- Im Stil: `[patterns] name = { symbol, color, bg[, fill, stretch] }`

![Muster](sprites/muster.png)

## Figuren

Alle Figuren in ihrer Grundpose (`steht` oder `sitzt`, sonst die erste), mit Anzahl der Posen. `-sepia` und `-kupfer` sind die Farbfassungen für Kupferstich und Kupferplatte.

- Zeichnungen: `vendor/figures/<figur>/<pose>.svg`, erzeugt von `tools/gen_figures.py`
- Regeln, Looks und No-Gos: [figuren.md](figuren.md)

![Figuren](sprites/figuren.png)

## Grimdark: Reinheitssiegel

In Grimdark und Grimdark Asche werden die POI-Symbole zu Wachssiegeln mit Pergamentstreifen (`poi_badge` im Stil). Je Symbol gibt es 10 Varianten; welche ein POI bekommt, hängt an seiner OSM-ID. Hier drei Symbole mit allen Varianten.

![Grimdark-Siegel](sprites/siegel.png)
