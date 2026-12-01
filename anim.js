// Animationen im Browser über den Kacheln ([anim] im Stil, Nutzerwunsch 2026-11-29). Die Kacheln bleiben fertige
// Bilder; was sich bewegt, liegt als eigene Leaflet-Ebene darüber. Klassisches Skript (kein ES-Modul), weil Chrome
// Module von file:// nicht lädt. Gemeinsam für template.html (eine Karte) und streifen.html (je Streifen eine Pane).
//   mapAnim(map, c, pane) -> [Leaflet-Ebenen]; c = Variantenkonfiguration mit c.anim aus make-tiles.py
//   candles: pixelfx fire/candle (vendor/pixelfx.js) an den Kerzenplätzen aus candles() in make-tiles.py
//   breath:  pixelfx fire/fire-breath am Maul der Drachen mit feuer (figures() in make-tiles.py), in Stößen
//   aurora:  pixelfx weather/aurora (src/fx/aurora.js) als Raster über den Ausschnitt, aufhellend gemischt
//   figfx:   pixelfx-Effekte an Figuren (Wasserwesen: Wellenringe, Irrlicht: Irrwisch, Gespenst: Geist), dauernd oder in Stößen
//   clouds:  weiche Wolken (CSS-Verläufe) oder mit pixel = true pixelfx-Pixelwolken (src/fx/wolken.js), treiben mit
//            dem Wind über den Kartenausschnitt, Schatten am Boden
// Ruhig bei prefers-reduced-motion (ein Standbild), keine Arbeit in verborgenen Tabs (requestAnimationFrame ruht).
const ANIM_STILL = matchMedia('(prefers-reduced-motion: reduce)').matches;
const ANIM_ITEMS = [];   // je Ebene { live(), step(dt) }; eine Schleife für alle
let animLast = 0;
function animTick(now) {
  const dt = Math.min(0.1, (now - animLast) / 1000);
  if (dt >= 1 / 30 - 0.004) {   // 30 Bilder je Sekunde reichen (pixelfx-Kerze: fps 30); Spielraum für Taktschwankungen bei 60 Hz
    animLast = now;
    for (const it of ANIM_ITEMS) if (it.live()) it.step(dt);
  }
  if (!ANIM_STILL) requestAnimationFrame(animTick);
}

// Zufall je Index, gleich bei jedem Laden (Wolkenplätze, Kerzensamen)
const animRand = (i, s) => { const x = Math.sin(i * 127.1 + s * 311.7) * 43758.5453; return x - Math.floor(x); };

function mapAnim(map, c, pane) {
  const a = c.anim || {}, out = [];
  const box = L.latLngBounds(c.bounds);   // nur im Kartenausschnitt, daneben gibt es keine Kacheln
  // eigene Unter-Panes über den Kacheln: Leaflet setzt den z-index eines Markers auf seine y-Position, im Streifen-Pane
  // lägen Kerzen sonst je nach Lage unter den Kacheln (z 1) oder über/unter den Wolken
  const sub = (name, z, top) => {   // top: direkt unter mapPane (template.html), damit mix-blend-mode die Kacheln sieht
    const p = map.getPane(name) || map.createPane(name, top && pane === 'overlayPane' ? undefined : map.getPane(pane));
    p.style.zIndex = z;
    return name;
  };
  if (a.aurora && window.pixelfx) out.push(animAurora(map, a.aurora, c.bounds, sub(pane + '-licht', pane === 'overlayPane' ? 250 : 5, true)));
  if (a.candles?.points?.length && window.pixelfx)
    out.push(animCandles(map, { ...a.candles, points: a.candles.points.filter(p => box.contains(p)) }, sub(pane + '-kerzen', 10)));
  if (a.breath?.points?.length && window.pixelfx)
    out.push(animBreath(map, { ...a.breath, points: a.breath.points.filter(p => box.contains(p.slice(0, 2))) }, sub(pane + '-feuer', 10)));
  (a.figfx || []).forEach((r, i) => {
    const l = window.pixelfx && r.points?.length && animFigFx(map, { ...r, points: r.points.filter(p => box.contains(p.slice(0, 2))) }, sub(pane + '-figfx', 9));
    if (l) out.push(l);
  });
  if (a.clouds) out.push(animClouds(map, a.clouds, c.bounds, sub(pane + '-wolken', 11)));
  if (out.length) animStart();
  return out;
}
function animStart() { if (!animLast) { animLast = performance.now() - 1000; requestAnimationFrame(animTick); } }

// Kerzen im Rahmen von overlay = "kathedrale" (Nutzerwunsch 2026-11-30, ersetzt die gezeichneten im Eck-SVG): je drei
// pixelfx-Kerzen oben links und gespiegelt oben rechts, vor der oberen Eisenplatte. el = Overlay-Element (template.html:
// #map, streifen.html: das zugeschnittene .ov-kathedrale), Farben und motes aus [anim] candles. Ohne [anim] (8 Bit) keine.
function animFrame(el, c) {
  const cfg = c.anim?.candles, P = window.pixelfx;
  if (c.overlay !== 'kathedrale' || !cfg || !P) return;
  const W = 96, H = 84, OX = 48, OY = 70, FOOT = [65, 44];   // Fußpunkt der mittleren Kerze im 150-px-Eck (CSS-Pixel)
  const opts = {};
  for (const k of ['palette', 'root', 'wax', 'brass', 'motes']) if (k in cfg) opts[k] = cfg[k];
  const items = ['left', 'right'].map((side, k) => {
    const cv = Object.assign(document.createElement('canvas'), { width: W, height: H });
    cv.style.cssText = `position:absolute;top:${FOOT[1] - OY}px;${side}:${FOOT[0] - OX}px;width:${W}px;height:${H}px;z-index:651;`
      + `pointer-events:none;image-rendering:pixelated${side === 'right' ? ';transform:scaleX(-1)' : ''}`;
    el.appendChild(cv);
    const fx = [[-10, -3], [10, -2], [0, 2]].map(([dx, dy], j) => {
      const f = P.createFx(P.candle, { ...opts, x: OX + dx, y: OY + dy, seed: 7 + j * 13 + k * 5 });
      f.update(animRand(k + 50, j) * 4);
      return f;
    });
    return { cv, ctx: cv.getContext('2d'), frame: P.createFrame(W, H), img: new ImageData(W, H), fx };
  });
  const draw = dt => items.forEach(it => {
    P.clearFrame(it.frame);
    for (const f of it.fx) { f.update(dt); f.draw(it.frame); }
    P.composite(it.frame, it.img.data, null);
    it.ctx.putImageData(it.img, 0, 0);
  });
  draw(0);
  ANIM_ITEMS.push({ live: () => items[0].cv.offsetParent !== null, step: draw });   // verborgener Streifen: nicht zeichnen
  animStart();
}

// Kerzengruppe je Platz: bis zu drei pixelfx-Kerzen (verschiedene Samen, die mittlere vorn) in einem kleinen Canvas,
// als Marker ohne Interaktion. Ein Rahmenpixel = scale(zoom) CSS-Pixel, ohne Glättung (Pixel-Art).
function animCandles(map, cfg, pane) {
  const P = window.pixelfx, W = 96, H = 84, OX = 48, OY = 70;   // Rahmen und Fußpunkt (Platz der Kerzen)
  const SPOTS = [[-10, -3], [10, -2], [0, 2]].slice(-Math.max(1, Math.min(3, cfg.count ?? 3)));
  const from = cfg.minzoom ?? 15;
  const scale = z => z < from ? 0 : (cfg.scale ?? 1) * 2 ** ((z - 16) / 2);   // wächst mit dem Zoom wie das alte Symbol
  const opts = {};
  for (const k of ['palette', 'root', 'wax', 'brass', 'motes']) if (k in cfg) opts[k] = cfg[k];
  const group = L.layerGroup(), items = [];
  cfg.points.forEach(([lat, lon], k) => {
    const cv = Object.assign(document.createElement('canvas'), { width: W, height: H });
    cv.style.cssText = 'display:block;width:100%;height:100%;image-rendering:pixelated';
    const fx = SPOTS.map(([dx, dy], j) => {
      const f = P.createFx(P.candle, { ...opts, x: OX + dx, y: OY + dy, seed: 1 + Math.floor(animRand(k, j) * 97), flip: animRand(k, j + 5) < .5 });
      f.update(animRand(k, j + 9) * 4);   // nicht alle im Gleichtakt
      return f;
    });
    const m = L.marker([lat, lon], { pane, interactive: false, keyboard: false,
      icon: L.divIcon({ className: '', html: cv, iconSize: [W, H], iconAnchor: [OX, OY] }) });
    items.push({ m, ctx: cv.getContext('2d'), frame: P.createFrame(W, H), img: new ImageData(W, H), fx });
    group.addLayer(m);
  });
  const draw = (it, dt) => {
    P.clearFrame(it.frame);
    for (const f of it.fx) { f.update(dt); f.draw(it.frame); }
    P.composite(it.frame, it.img.data, null);
    it.ctx.putImageData(it.img, 0, 0);
  };
  const size = () => {   // Größe je Zoomstufe über Breite/Rand des Marker-Elements (setIcon würde das Canvas neu bauen)
    const s = scale(map.getZoom());
    for (const it of items) {
      const el = it.m.getElement();
      if (!el) continue;
      el.style.display = s ? '' : 'none';
      Object.assign(el.style, { width: W * s + 'px', height: H * s + 'px', marginLeft: -OX * s + 'px', marginTop: -OY * s + 'px' });
    }
  };
  group.on('add', () => { size(); items.forEach(it => draw(it, 0)); });
  map.on('zoomend', size);
  ANIM_ITEMS.push({
    live: () => map.hasLayer(group) && scale(map.getZoom()) > 0,
    step: dt => { const b = map.getBounds().pad(0.1); for (const it of items) if (b.contains(it.m.getLatLng())) draw(it, dt); },
  });
  return group;
}

// Figurgröße je Leaflet-Zoom = icon-size der Ebene figures in make-tiles.py (Stilzoom = Leaflet-Zoom − 1): dort mit ändern
const figIcon = z => { const s = z - 1; return s <= 14 ? .55 : s <= 16 ? .55 + (s - 14) * .15 : Math.min(1, .85 + (s - 16) * .15); };

// Effekte an Figuren ([anim] figfx, Nutzerwunsch 2026-12-01: Wasserwesen, Irrlicht, Gespenst): je Regel { names, fx,
// points: [lat, lon, gespiegelt] aus anim_cfg(), dx/dy = Ursprung des Effekts in der 64er-Zeichnung der Figur (Anker der
// Figur unten Mitte = 32/64), scale = CSS-Pixel je Effektpixel bei Figurgröße 1, mirror = mit der Figur spiegeln,
// speed = Zeitfaktor, every/burst = nur in Stößen (sonst dauernd), Optionen palette, hover }.
function animFigFx(map, r, pane) {
  const P = window.pixelfx, mod = P[r.fx];
  if (!mod) return null;
  const [W, H] = mod.meta.size, [OX, OY] = mod.meta.origin, unit = r.unit ?? 1, speed = r.speed ?? 1;
  const opts = {};
  for (const k of ['palette', 'hover']) if (k in r) opts[k] = r[k];
  const group = L.layerGroup(), items = [];
  r.points.forEach(([lat, lon, flip], k) => {
    flip = flip && r.mirror;
    const cv = Object.assign(document.createElement('canvas'), { width: W, height: H });
    cv.style.cssText = 'display:block;width:100%;height:100%;image-rendering:pixelated' + (flip ? ';transform:scaleX(-1)' : '');
    const fx = P.createFx(mod, { ...opts, x: OX, y: OY, seed: 1 + Math.floor(animRand(k, 21) * 97) });
    fx.update(animRand(k, 22) * (mod.meta.duration ?? 2));   // nicht alle im Gleichtakt
    const m = L.marker([lat, lon], { pane, interactive: false, keyboard: false,
      icon: L.divIcon({ className: '', html: cv, iconSize: [W, H], iconAnchor: [0, 0] }) });
    items.push({ m, cv, flip, fx, ctx: cv.getContext('2d'), frame: P.createFrame(W, H), img: new ImageData(W, H),
                 per: (r.every ?? 0) * (0.8 + 0.4 * animRand(k, 23)), ph: animRand(k, 24) });
    group.addLayer(m);
  });
  const size = () => {
    const s = figIcon(map.getZoom()) * unit, k = (r.scale ?? 0.5) * s;
    for (const it of items) {
      const el = it.m.getElement();
      if (!el) continue;
      const dx = ((r.dx ?? 32) - 32) * s * (it.flip ? -1 : 1), dy = ((r.dy ?? 64) - 64) * s;
      Object.assign(el.style, { width: W * k + 'px', height: H * k + 'px', marginTop: dy - OY * k + 'px',
                                marginLeft: (it.flip ? dx - (W - OX) * k : dx - OX * k) + 'px' });
    }
  };
  const draw = (it, dt) => {
    let a = 1;
    if (it.per) {   // Stoß: c Sekunden im eigenen Takt, ein- und ausgeblendet
      const c = (performance.now() / 1000 / it.per + it.ph) % 1 * it.per, b = r.burst ?? 3;
      a = ANIM_STILL ? 1 : Math.max(0, Math.min(1, c / .6, (b - c) / .8));
      it.cv.style.opacity = a;
    }
    if (!a) return;
    it.fx.update(dt * speed);
    P.clearFrame(it.frame);
    it.fx.draw(it.frame);
    P.composite(it.frame, it.img.data, null);
    it.ctx.putImageData(it.img, 0, 0);
  };
  group.on('add', () => { size(); items.forEach(it => draw(it, 0)); });
  map.on('zoomend', size);
  ANIM_ITEMS.push({
    live: () => map.hasLayer(group),
    step: dt => { const b = map.getBounds().pad(0.1); for (const it of items) if (b.contains(it.m.getLatLng())) draw(it, dt); },
  });
  return group;
}

// Drachenfeuer (Historisch, Nutzerwunsch 2026-12-01): Drachen mit feuer stehen in Pose faucht (Maul offen, ohne gemalte
// Flamme) in den Kacheln; hier speit je einer alle every Sekunden (±20 %) für burst Sekunden pixelfx fire-breath, ein- und
// ausgeblendet. points: [lat, lon, Maul x, y (64er-Zeichnung), Grad, gespiegelt]; unit = Sprite-px je Zeichnungseinheit.
// Die Figurgröße folgt icon-size der Ebene figures in make-tiles.py (Stilzoom = Leaflet-Zoom − 1): dort mit ändern.
function animBreath(map, cfg, pane) {
  const P = window.pixelfx, W = 176, H = 140, OX = 14, OY = 70;   // Rahmen, Ursprung = Maul
  const every = cfg.every ?? 8, burst = cfg.burst ?? 2.2, unit = cfg.unit ?? 1;
  const opts = {};
  for (const k of ['palette', 'spread', 'speed']) if (k in cfg) opts[k] = cfg[k];
  const group = L.layerGroup(), items = [];
  cfg.points.forEach(([lat, lon, mx, my, deg, flip], k) => {
    const cv = Object.assign(document.createElement('canvas'), { width: W, height: H });
    cv.style.cssText = 'display:block;width:100%;height:100%;image-rendering:pixelated' + (flip ? ';transform:scaleX(-1)' : '');
    const fx = P.createFx(P.breath, { ...opts, x: OX, y: OY, angle: deg * Math.PI / 180, seed: 1 + Math.floor(animRand(k, 3) * 97) });
    const m = L.marker([lat, lon], { pane, interactive: false, keyboard: false,
      icon: L.divIcon({ className: '', html: cv, iconSize: [W, H], iconAnchor: [0, 0] }) });
    items.push({ m, cv, mx, my, flip, fx, ctx: cv.getContext('2d'), frame: P.createFrame(W, H), img: new ImageData(W, H),
                 per: every * (0.8 + 0.4 * animRand(k, 5)), ph: animRand(k, 6) });
    group.addLayer(m);
  });
  const size = () => {   // Maul relativ zum Ankerpunkt der Figur (unten Mitte), Feuer cfg.scale CSS-Pixel je Rahmenpixel × Figurgröße
    const s = figIcon(map.getZoom()) * unit, k = (cfg.scale ?? 0.4) * s;
    for (const it of items) {
      const el = it.m.getElement();
      if (!el) continue;
      const dx = (it.mx - 32) * s * (it.flip ? -1 : 1), dy = (it.my - 64) * s;
      Object.assign(el.style, { width: W * k + 'px', height: H * k + 'px', marginTop: dy - OY * k + 'px',
                                marginLeft: (it.flip ? dx - (W - OX) * k : dx - OX * k) + 'px' });
    }
  };
  const draw = (it, dt) => {
    const t = performance.now() / 1000, c = (t / it.per + it.ph) % 1 * it.per;   // Sekunden im eigenen Takt
    const a = ANIM_STILL ? 1 : Math.max(0, Math.min(1, c / .25, (burst - c) / .4));
    it.cv.style.opacity = a;
    if (!a) return;
    it.fx.update(dt);
    P.clearFrame(it.frame);
    it.fx.draw(it.frame);
    P.composite(it.frame, it.img.data, null);
    it.ctx.putImageData(it.img, 0, 0);
  };
  group.on('add', () => { size(); items.forEach(it => draw(it, 0)); });
  map.on('zoomend', size);
  ANIM_ITEMS.push({
    live: () => map.hasLayer(group),
    step: dt => { const b = map.getBounds().pad(0.1); for (const it of items) if (b.contains(it.m.getLatLng())) draw(it, dt); },
  });
  return group;
}

// Polarlicht (Nordlicht, Nutzerwunsch 2026-12-01, ersetzt stains blend = "aurora" in den Kacheln): pixelfx-Szene
// 320 × 180 ohne Sterne in einem Raster aus Feldern zu je 320·scale × 180·scale CSS-Pixeln (bildschirmfest wie das alte
// Polarlicht, Feldnummer aus den Weltpixeln des Zooms, eigener Samen und Zeitversatz je Feld), nur sichtbare Felder im
// Ausschnitt (bounds), die Pane aufhellend (screen) über den Kacheln. Je Schritt wird nur ein Teil der Felder neu
// gezeichnet (fps je Feld, Standard 15), die Szene ist mit 12 s Schleife langsam. Optionen palette, upper (Farbrampen),
// curtain (nur dieser Vorhang 0–2 der Szene), every = [x, y] (nur jedes x-te/y-te Feld leuchtet), speed (Zeitfaktor, < 1 = langsamer).
function animAurora(map, cfg, bounds, pane) {
  const P = window.pixelfx, W = 320, H = 180, k = cfg.scale ?? 2.5, cw = W * k, ch = H * k, fps = cfg.fps ?? 15;
  const [ei, ej] = cfg.every ?? [1, 1], speed = cfg.speed ?? 1;   // nur jedes ei-te/ej-te Feld leuchtet; Zeitlupe
  const opts = { stars: false };
  for (const o of ['palette', 'upper', 'curtain']) if (o in cfg) opts[o] = cfg[o];
  map.getPane(pane).style.mixBlendMode = 'screen';
  const cells = new Map();   // "z i j" -> Feld
  let acc = 0, turn = 0;
  const Layer = L.Layer.extend({
    onAdd() {
      this._el = L.DomUtil.create('div', '', map.getPane(pane));
      this._el.style.cssText = 'position:absolute;overflow:hidden;pointer-events:none';
      map.on('zoomstart', this._hide, this).on('zoomend viewreset moveend resize', this._fit, this);
      this._fit();
    },
    onRemove() { map.off('zoomstart', this._hide, this).off('zoomend viewreset moveend resize', this._fit, this); this._el.remove(); cells.clear(); },
    _hide() { this._el.style.display = 'none'; },
    _fit() {   // Kasten = bounds ∩ Ansicht, darin die berührten Felder
      const z = map.getZoom(), org = map.getPixelOrigin(), size = map.getSize();
      const v0 = map.containerPointToLayerPoint([0, 0]), v1 = v0.add(size);
      const b0 = map.latLngToLayerPoint([bounds[1][0], bounds[0][1]]), b1 = map.latLngToLayerPoint([bounds[0][0], bounds[1][1]]);
      const p0 = L.point(Math.max(v0.x, b0.x), Math.max(v0.y, b0.y)), p1 = L.point(Math.min(v1.x, b1.x), Math.min(v1.y, b1.y));
      Object.assign(this._el.style, { left: p0.x + 'px', top: p0.y + 'px', width: Math.max(0, p1.x - p0.x) + 'px',
                                      height: Math.max(0, p1.y - p0.y) + 'px', display: '' });
      const keep = new Set();
      for (let j = Math.floor((p0.y + org.y) / ch); j * ch < p1.y + org.y; j++)
        for (let i = Math.floor((p0.x + org.x) / cw); i * cw < p1.x + org.x; i++) {
          if (((i % ei) + ei) % ei || ((j % ej) + ej) % ej) continue;
          const key = `${z} ${i} ${j}`;
          keep.add(key);
          let c = cells.get(key);
          if (!c) {
            const cv = L.DomUtil.create('canvas', '', this._el);
            Object.assign(cv, { width: W, height: H });
            cv.style.cssText = `position:absolute;width:${cw}px;height:${ch}px;image-rendering:pixelated`;
            const r = animRand(i * 31 + j, 11), fx = P.createFx(P.aurora, { ...opts, x: 160, y: 180, seed: 1 + Math.floor(r * 97) });
            fx.update(r * 12);
            c = { i, j, cv, fx, ctx: cv.getContext('2d'), frame: P.createFrame(W, H), img: new ImageData(W, H), dt: 0 };
            cells.set(key, c);
            this._draw(c);
          }
          c.cv.style.left = i * cw - org.x - p0.x + 'px';
          c.cv.style.top = j * ch - org.y - p0.y + 'px';
        }
      for (const [key, c] of cells) if (!keep.has(key)) { c.cv.remove(); cells.delete(key); }
    },
    _draw(c) {
      c.fx.update(c.dt);
      c.dt = 0;
      P.clearFrame(c.frame);
      c.fx.draw(c.frame);
      P.composite(c.frame, c.img.data, null);
      c.ctx.putImageData(c.img, 0, 0);
    },
    step(dt) {   // reihum: je Schritt so viele Felder, dass jedes fps-mal je Sekunde drankommt
      const list = [...cells.values()];
      if (!list.length) return;
      for (const c of list) c.dt += dt * speed;
      acc += dt * fps * list.length;
      for (; acc >= 1; acc--) this._draw(list[turn++ % list.length]);
    },
  });
  const layer = new Layer();
  ANIM_ITEMS.push({ live: () => map.hasLayer(layer) && layer._el?.style.display !== 'none', step: dt => layer.step(dt) });
  return layer;
}

// Wolken: count Stück, je size Meter groß, ziehen mit wind m/s Richtung dir (Grad, 0 = Nord, 90 = Ost) über den
// Kartenausschnitt (bounds plus eine Wolkengröße Rand) und kommen am anderen Rand wieder herein. Jede Wolke = ein div
// aus mehreren radialen Verläufen in em (1 em = size/100 m), font-size in CSS-Pixeln je em, damit Zoomen nur eine Zahl ändert.
// shadow: Deckkraft des Schattens am Boden, versetzt nach shadow_dir um lift Meter (Sonne gegenüber).
// pixel = true (Anime, Nutzerwunsch 2026-12-01): statt der Verläufe je Wolke ein 120 × 64-Canvas mit der pixelfx-Wolke,
// 1 Rahmenpixel = 1 em, Optionen palette/tone; der Schatten ist dieselbe Wolke schwarz (shadow_color gilt dann nicht).
function animClouds(map, cfg, bounds, pane) {
  const n = cfg.count ?? 5, sz = cfg.size ?? 400, col = cfg.color ?? '#ffffff', op = cfg.opacity ?? 0.6;
  const wind = cfg.wind ?? 12, dir = (cfg.dir ?? 70) * Math.PI / 180, lift = cfg.lift ?? 120;
  const sdir = (cfg.shadow_dir ?? 135) * Math.PI / 180, shadow = cfg.shadow ?? 0.18;
  const P = cfg.pixel && window.pixelfx, BH = P ? 64 : 80;   // Wolkenkasten 120 × BH em
  const popts = {};
  if (P) for (const k of ['palette', 'tone']) if (k in cfg) popts[k] = cfg[k];
  const [[s, w], [nn, e]] = bounds, lat0 = (s + nn) / 2, mlat = 111320, mlon = 111320 * Math.cos(lat0 * Math.PI / 180);
  const span = [(e - w) * mlon + 2 * sz, (nn - s) * mlat + 2 * sz];   // Wanderfläche in Metern (Ost, Nord)
  const rgba = (c, a) => `color-mix(in srgb, ${c} ${+(a * 100).toFixed(1)}%, transparent)`;   // jede CSS-Farbe
  const puff = (c, a, k) => Array.from({ length: 7 }, (_, j) => {   // Wolke im Kasten 120 × 80 em, Ballen ganz darin
    const r = 14 + animRand(k, j) * 12, x = 30 + animRand(k, j + 20) * 60, y = 32 + animRand(k, j + 40) * 16;
    return `radial-gradient(${r}em ${r * .8}em at ${x}em ${y}em, ${rgba(c, a)} 0, ${rgba(c, a * .7)} 45%, transparent 100%)`;
  }).join(',');
  const Layer = L.Layer.extend({
    onAdd() {
      this._el = L.DomUtil.create('div', '', map.getPane(pane));
      // beschnitten auf Kartenausschnitt (bounds) ∩ sichtbare Karte mit Rand (_fit), Ränder weich ausgeblendet
      const fade = 'linear-gradient(90deg, transparent, #000 60px, #000 calc(100% - 60px), transparent), linear-gradient(transparent, #000 60px, #000 calc(100% - 60px), transparent)';
      this._el.style.cssText = `position:absolute;overflow:hidden;pointer-events:none;mask-image:${fade};mask-composite:intersect;-webkit-mask-composite:source-in`;
      this._c = Array.from({ length: n }, (_, k) => {
        const mk = (c, a) => {
          const d = L.DomUtil.create(P ? 'canvas' : 'div', '', this._el);
          d.style.cssText = `position:absolute;left:0;top:0;width:120em;height:${BH}em;will-change:transform;`
            + (P ? `image-rendering:pixelated;opacity:${a}` + (c ? '' : ';filter:brightness(0)') : `background:${puff(c, a, k)}`);
          if (P) Object.assign(d, { width: 120, height: BH });
          return d;
        };
        const o = { sh: shadow ? mk(P ? null : cfg.shadow_color ?? '#000000', shadow) : null, cl: mk(col, op),
                    u: animRand(k, 1), v: animRand(k, 2), sp: wind * (0.75 + animRand(k, 3) * 0.5), t0: performance.now() / 1000 };
        if (P) {
          o.fx = P.createFx(P.wolke, { ...popts, x: 60, y: 50, seed: 1 + Math.floor(animRand(k, 7) * 97), flip: animRand(k, 8) < .5 });
          o.fx.update(animRand(k, 9) * 12);   // nicht alle im Gleichtakt
          Object.assign(o, { frame: P.createFrame(120, BH), img: new ImageData(120, BH), ctx: o.cl.getContext('2d') });
        }
        return o;
      });
      map.on('zoomstart', this._hide, this).on('zoomend viewreset moveend resize', this._fit, this);
      this._fit();
    },
    onRemove() { map.off('zoomstart', this._hide, this).off('zoomend viewreset moveend resize', this._fit, this); this._el.remove(); },
    _hide() { this._el.style.display = 'none'; },
    _fit() {   // nach Zoom/Verschieben: Größe je em und Kasten neu, nie größer als die sichtbare Karte plus halbe Breite je Seite
      const mpp = 40075016.7 * Math.cos(lat0 * Math.PI / 180) / (256 * 2 ** map.getZoom());   // Meter je CSS-Pixel
      this._fs = sz / 100 / mpp;   // CSS-Pixel je em
      this._el.style.fontSize = this._fs + 'px';
      const size = map.getSize(), v0 = map.containerPointToLayerPoint([0, 0]).subtract(size.divideBy(2));
      const v1 = v0.add(size.multiplyBy(2)), b0 = map.latLngToLayerPoint([nn, w]), b1 = map.latLngToLayerPoint([s, e]);
      const p0 = L.point(Math.max(v0.x, b0.x), Math.max(v0.y, b0.y)), p1 = L.point(Math.min(v1.x, b1.x), Math.min(v1.y, b1.y));
      this._o = p0;
      Object.assign(this._el.style, { left: p0.x + 'px', top: p0.y + 'px', width: Math.max(0, p1.x - p0.x) + 'px', height: Math.max(0, p1.y - p0.y) + 'px' });
      this._el.style.display = '';
      this.step(0);
    },
    step(dt = 0) {
      const t = performance.now() / 1000;
      const place = (d, ex, ny) => {   // Meter (Ost, Nord) ab Südwest der Wanderfläche -> Layer-Pixel, Mitte der Wolke
        const p = map.latLngToLayerPoint([s + (ny - sz) / mlat, w + (ex - sz) / mlon]);
        d.style.transform = `translate3d(${p.x - this._o.x - 60 * this._fs}px, ${p.y - this._o.y - BH / 2 * this._fs}px, 0)`;
      };
      for (const o of this._c) {
        const run = o.sp * (t - o.t0);
        const ex = ((o.u * span[0] + run * Math.sin(dir)) % span[0] + span[0]) % span[0];
        const ny = ((o.v * span[1] + run * Math.cos(dir)) % span[1] + span[1]) % span[1];
        if (o.sh) place(o.sh, ex + lift * Math.sin(sdir), ny + lift * Math.cos(sdir));
        place(o.cl, ex, ny);
        if (o.fx && (dt || !o.drawn)) {   // Pixelwolke: Ballen atmen; Schatten = Kopie des Bildes
          o.drawn = true;
          o.fx.update(dt);
          P.clearFrame(o.frame);
          o.fx.draw(o.frame);
          P.composite(o.frame, o.img.data, null);
          o.ctx.putImageData(o.img, 0, 0);
          if (o.sh) { const g = o.sh.getContext('2d'); g.clearRect(0, 0, 120, BH); g.drawImage(o.cl, 0, 0); }
        }
      }
    },
  });
  const layer = new Layer();
  ANIM_ITEMS.push({ live: () => map.hasLayer(layer) && layer._el?.style.display !== 'none', step: dt => layer.step(dt) });
  return layer;
}
