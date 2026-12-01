// Einstieg für vendor/pixelfx.js (npm run fx): nur die Teile von pixelfx (patch-gg, MIT), die vendor/anim.js braucht,
// als klassisches Skript mit globalem pixelfx, weil Chrome ES-Module von file:// nicht lädt (out/index.html).
export { createFx, createFrame, clearFrame, composite } from "pixelfx";
export * as candle from "./fx/candle.js";   // eigene Kopie mit Option motes
export * as wolke from "./fx/wolken.js";   // eigene Wolke aus weather/clouds, für [anim] clouds pixel = true
export * as breath from "pixelfx/fx/fire/fire-breath";   // Drachenfeuer, [anim] breath (Historisch)
export * as aurora from "./fx/aurora.js";   // eigene Kopie mit Option stars, [anim] aurora (Nordlicht)
export * as ripples from "pixelfx/fx/water/ripples";   // [anim] figfx: Wasserwesen
export * as wisp from "pixelfx/fx/critters/wisp";   // [anim] figfx: Irrlicht
export * as ghost from "pixelfx/fx/critters/ghost";   // [anim] figfx: Gespenst
