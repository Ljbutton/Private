// node --test tests/js/*.test.mjs
//
// The stylesheet has one property worth a test: what its always-running
// animations animate. A page that is doing nothing should cost nothing, and
// the dot in the header pulses for as long as the window is open.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../../nflpicker/web/style.css", import.meta.url), "utf8")
  // Comments describe the old implementation by name; only rules count.
  .replace(/\/\*[\s\S]*?\*\//g, "");

// Properties the compositor can animate by itself. Anything else -- a
// box-shadow, a colour, a width -- is a style recalculation and a repaint on
// the main thread for every frame of the animation.
const COMPOSITED = new Set(["transform", "opacity"]);

function keyframes(name) {
  const at = css.indexOf(`@keyframes ${name}`);
  assert.ok(at >= 0, `no @keyframes ${name}`);
  let depth = 0, end = at;
  for (let i = css.indexOf("{", at); i < css.length; i++) {
    if (css[i] === "{") depth++;
    if (css[i] === "}" && --depth === 0) { end = i; break; }
  }
  const body = css.slice(css.indexOf("{", at) + 1, end);
  const props = new Set();
  for (const block of body.matchAll(/\{([^}]*)\}/g)) {
    for (const decl of block[1].split(";")) {
      const prop = decl.split(":")[0].trim();
      if (prop) props.add(prop);
    }
  }
  return props;
}

function infiniteAnimations() {
  const names = new Set();
  for (const m of css.matchAll(/animation:\s*([a-z-]+)\s[^;]*\binfinite\b/g)) names.add(m[1]);
  return names;
}

test("the pulse that never stops is animated by the compositor alone", () => {
  // It was a box-shadow, which made an idle window recalculate style and
  // repaint sixty times a second: measured on a throttled CPU, six seconds of
  // main-thread work in every twenty of doing nothing.
  const props = keyframes("live-pulse");
  assert.ok(props.size > 0);
  for (const prop of props) {
    assert.ok(COMPOSITED.has(prop),
      `live-pulse animates ${prop}, which repaints on the main thread every frame`);
  }
});

test("every animation that runs forever is one the compositor can run", () => {
  const forever = infiniteAnimations();
  assert.ok(forever.has("live-pulse"), "the pulse should be among them");
  for (const name of forever) {
    for (const prop of keyframes(name)) {
      assert.ok(COMPOSITED.has(prop),
        `${name} runs forever and animates ${prop} on the main thread`);
    }
  }
});

test("the ring is painted under the dot, not over it", () => {
  // ::before is painted first. The other way round the red ring lies on top
  // of the green dot in the header and turns it brown -- which is exactly
  // what the first version of this did, on the one dot that is not red.
  const ring = /\.pulse::before,\s*\.live-dot::before\s*\{[^}]*animation:\s*live-pulse/.test(css);
  const dot = /\.pulse::after,\s*\.live-dot::after\s*\{[^}]*background:\s*inherit/.test(css);
  assert.ok(ring, "the animated ring should be ::before");
  assert.ok(dot, "the dot painted over it should be ::after");
});

test("reduced motion stops the pseudo-elements too", () => {
  // `*` does not match ::before or ::after, and that is where the pulse is.
  assert.match(css, /prefers-reduced-motion:\s*reduce\)\s*\{\s*\*,\s*\*::before,\s*\*::after\s*\{[^}]*animation:\s*none/);
});
