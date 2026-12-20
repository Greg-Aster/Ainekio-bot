const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const REPO_ROOT = path.resolve(__dirname, "..");
const STATIC_DIR = path.join(REPO_ROOT, "Master/gateway/dashboard/static");
const PREVIEW_WASM_PATH = path.join(STATIC_DIR, "face-preview.wasm");
const FACE_THEME_JS_PATH = path.join(STATIC_DIR, "face-theme.js");
const SIM_FIRMWARE_MJS_PATH = path.join(
  REPO_ROOT,
  "apps/simulator/public/sim/ainekio-v2-firmware.mjs"
);
const SIM_FIRMWARE_WASM_PATH = path.join(
  REPO_ROOT,
  "apps/simulator/public/sim/ainekio-v2-firmware.wasm"
);

const { createAinekioFaceTheme } = require(FACE_THEME_JS_PATH);

function makeElement(id, tag = "div", dataset = {}) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  let lastImageData = null;
  return {
    id,
    tagName: tag.toUpperCase(),
    dataset: { ...dataset },
    hidden: tag === "canvas",
    disabled: false,
    checked: false,
    value: "190",
    textContent: "",
    width: 320,
    height: 170,
    children,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    fire(type, ev = {}) {
      for (const fn of listeners.get(type) || []) fn(ev);
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.get(k) ?? null;
    },
    querySelector(sel) {
      if (sel === "canvas.face-card-canvas") {
        return children.find((c) => c.className === "face-card-canvas") || null;
      }
      if (sel === "img") {
        return children.find((c) => c.tagName === "IMG") || null;
      }
      return null;
    },
    insertBefore(node) {
      children.unshift(node);
      return node;
    },
    getContext() {
      return {
        createImageData(w, h) {
          return { width: w, height: h, data: new Uint8ClampedArray(w * h * 4) };
        },
        putImageData(img) {
          lastImageData = img;
        },
      };
    },
    getLastImageData() {
      return lastImageData;
    },
  };
}

function buildMockEnv() {
  const byIdMap = new Map();
  const styleBtns = ["visor", "cyclops", "retro_oled", "mecha_slit", "aperture"].map((s) =>
    makeElement(`style-${s}`, "button", { faceStyle: s })
  );
  const presetBtns = [-1, 190, 38, 145, 215, 275, 350].map((h) =>
    makeElement(`preset-${h}`, "button", { faceHuePreset: String(h) })
  );
  const tintBtns = ["false", "true"].map((t) =>
    makeElement(`tint-${t}`, "button", { faceTintAll: t })
  );
  const exprBtns = ["default", "happy", "angry", "talk_happy"].map((e) => {
    const btn = makeElement(`expr-${e}`, "button", { faceExpression: e });
    btn.children.push(makeElement(`img-${e}`, "img"));
    return btn;
  });

  for (const [id, tag] of [
    ["faces-section", "div"],
    ["face-theme-controls", "div"],
    ["face-theme-save-badge", "span"],
    ["face-hue-slider", "input"],
    ["face-hue-value", "output"],
    ["face-hue-auto", "button"],
    ["face-preview-canvas", "canvas"],
    ["face-preview", "img"],
    ["face-preview-talking", "input"],
  ]) {
    byIdMap.set(id, makeElement(id, tag));
  }
  byIdMap.get("faces-section").hidden = false;

  const wasmBytes = fs.readFileSync(PREVIEW_WASM_PATH);
  let clockMs = 1000;
  const timers = [];

  const document = {
    hidden: false,
    getElementById(id) {
      return byIdMap.get(id) || null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-face-style]") return styleBtns;
      if (sel === "[data-face-hue-preset]") return presetBtns;
      if (sel === "[data-face-tint-all]") return tintBtns;
      if (sel === "[data-face-expression]") return exprBtns;
      return [];
    },
    createElement(tag) {
      return makeElement("", tag);
    },
    addEventListener() {},
  };

  return {
    document,
    byIdMap,
    styleBtns,
    presetBtns,
    tintBtns,
    exprBtns,
    advanceClock(ms) {
      clockMs += ms;
    },
    flushTimers() {
      while (timers.length) {
        const fn = timers.shift();
        fn();
      }
    },
    env: {
      document,
      performance: { now: () => clockMs },
      fetch: async () => ({
        ok: true,
        arrayBuffer: async () =>
          wasmBytes.buffer.slice(wasmBytes.byteOffset, wasmBytes.byteOffset + wasmBytes.byteLength),
      }),
      setTimeout(fn) {
        timers.push(fn);
        return timers.length;
      },
      clearTimeout() {
        timers.length = 0;
      },
    },
  };
}

test("Cockpit face-preview.wasm + face-theme.js live scrubbing, save readback, and legacy gate", async () => {
  const html = fs.readFileSync(path.join(STATIC_DIR, "dashboard.html"), "utf8");
  assert.match(html, /id="face-theme-controls"/);
  assert.match(html, /id="face-preview-canvas"/);
  assert.match(html, /data-face-style="retro_oled"/);

  const mock = buildMockEnv();
  const sentWire = [];
  let selectedRobot = null;
  const ctrl = createAinekioFaceTheme(mock.env);
  const loaded = await ctrl.init({
    wasmUrl: "/assets/face-preview.wasm",
    getSelectedRobotId: () => selectedRobot,
    sendFaceTheme: async (params, description) => {
      sentWire.push({ params, description });
    },
  });
  assert.equal(loaded, true);
  ctrl.setCatalog([
    { name: "default" },
    { name: "happy" },
    { name: "angry" },
    { name: "talk_happy" },
  ]);

  // Offline local WASM preview paints hero canvas and retints gallery cards without sending wire intents
  assert.equal(mock.byIdMap.get("face-preview-canvas").hidden, false);
  assert.equal(mock.byIdMap.get("face-preview").hidden, true);
  assert.equal(mock.byIdMap.get("face-theme-save-badge").textContent, "Local WASM preview");
  assert.ok(mock.byIdMap.get("face-preview-canvas").getLastImageData());
  assert.ok(mock.exprBtns[0].querySelector("canvas.face-card-canvas"));
  mock.styleBtns[2].fire("click"); // retro_oled offline
  assert.equal(sentWire.length, 0);
  assert.equal(ctrl.getState().style, "retro_oled");

  // Legacy robot without face_style_v1 disables theme wire controls cleanly
  selectedRobot = "legacy-p4";
  ctrl.syncRobot(
    {
      epoch: 1,
      model: "v2-12servo",
      connection_state: "online",
      features: ["face_feedback_v1"],
      status: { face: "default" },
    },
    true,
    selectedRobot
  );
  assert.equal(mock.styleBtns[0].disabled, true);
  assert.equal(
    mock.byIdMap.get("face-theme-save-badge").textContent,
    "Requires face_style_v1 firmware"
  );

  // Connected face_style_v1 robot adopts telemetry, dispatches save:false on scrub and save:true on commit
  selectedRobot = "p4-v2";
  ctrl.syncRobot(
    {
      epoch: 4,
      model: "v2-12servo",
      connection_state: "online",
      features: ["face_feedback_v1", "face_style_v1"],
      status: {
        face: "happy",
        face_style: "visor",
        face_hue: -1,
        face_tint_all: false,
        face_style_saved: true,
      },
    },
    true,
    selectedRobot
  );
  assert.equal(mock.styleBtns[0].disabled, false);
  assert.equal(ctrl.getState().style, "visor");
  assert.equal(mock.byIdMap.get("face-theme-save-badge").textContent, "Saved on robot");

  // Scrubbing hue slider sends save: false
  const slider = mock.byIdMap.get("face-hue-slider");
  slider.value = "38";
  slider.fire("input");
  mock.flushTimers();
  await Promise.resolve();
  assert.equal(sentWire.length, 1);
  assert.deepEqual(sentWire[0].params, {
    style: "visor",
    hue_deg: 38,
    tint_all: false,
    save: false,
  });

  // Committing slider + clicking Aperture skin sends save: true
  slider.fire("change");
  await Promise.resolve();
  assert.equal(sentWire.length, 2);
  assert.equal(sentWire[1].params.save, true);
  assert.equal(sentWire[1].params.hue_deg, 38);

  mock.styleBtns[4].fire("click"); // aperture
  await Promise.resolve();
  assert.equal(sentWire.length, 3);
  assert.deepEqual(sentWire[2].params, {
    style: "aperture",
    hue_deg: 38,
    tint_all: false,
    save: true,
  });

  // Telemetry readback confirms "Saved on robot"
  mock.advanceClock(2000);
  ctrl.syncRobot(
    {
      epoch: 4,
      model: "v2-12servo",
      connection_state: "online",
      features: ["face_feedback_v1", "face_style_v1"],
      status: {
        face: "happy",
        face_style: "aperture",
        face_hue: 38,
        face_tint_all: false,
        face_style_saved: true,
      },
    },
    true,
    selectedRobot
  );
  assert.equal(mock.byIdMap.get("face-theme-save-badge").textContent, "Saved on robot");
});

test("Simulator ainekio-v2-firmware.wasm advertises face_style_v1 and renders all 5 themed skins", async () => {
  const mod = await import(pathToFileURL(SIM_FIRMWARE_MJS_PATH).href);
  const wasmBinary = fs.readFileSync(SIM_FIRMWARE_WASM_PATH);
  const fw = await mod.default({ wasmBinary });
  const cfg = JSON.parse(
    fs.readFileSync(
      path.join(REPO_ROOT, "apps/simulator/public/sim/v2-physics-config.json"),
      "utf8"
    )
  );
  const writeDoubles = (arr) => {
    const f64 = Float64Array.from(arr);
    const ptr = fw._malloc(f64.byteLength);
    fw.HEAPF64.set(f64, ptr / 8);
    return ptr;
  };
  const flatMapping = new Float64Array(60);
  for (let j = 0; j < 12; j++) {
    const row = cfg.mapping[j] || [];
    for (let k = 0; k < 5; k++) flatMapping[j * 5 + k] = row[k] || 0;
  }
  const flatFeedback = new Float64Array(84);
  for (let j = 0; j < 12; j++) {
    const row = cfg.feedbackTable[j] || [];
    for (let k = 0; k < 7; k++) flatFeedback[j * 7 + k] = row[k] || 0;
  }
  const mapPtr = writeDoubles(flatMapping);
  const fbPtr = writeDoubles(flatFeedback);
  const fbsPtr = writeDoubles(cfg.feedbackSettings);
  const simPtr = fw._simulation_new(mapPtr, fbPtr, fbsPtr);
  fw._free(mapPtr);
  fw._free(fbPtr);
  fw._free(fbsPtr);
  assert.ok(simPtr !== 0);
  const refPtr = writeDoubles(cfg.referenceJointDeg);
  const setPtr = writeDoubles([
    cfg.jointSpeedDegS,
    1.0,
    cfg.balanceEnabled ? 1 : 0,
    cfg.headingFeedbackEnabled ? 1 : 0,
    cfg.balanceTuning[0],
    cfg.balanceTuning[1],
    cfg.balanceTuning[2],
    cfg.balanceTuning[3],
    0,
    cfg.pwmOscillatorHz,
    cfg.pwmFrequencyHz,
  ]);
  const textPtr = fw._malloc(32768);
  const rgbaPtr = fw._malloc(320 * 170 * 4);
  const namePtr = fw._malloc(64);
  const tokPtr = fw._malloc(96);

  try {

    const writeStr = (s) => {
      const len = fw.lengthBytesUTF8(s) + 1;
      const p = fw._malloc(len);
      fw.stringToUTF8(s, p, len);
      return p;
    };

    assert.equal(fw._virtual_body_reset(simPtr, refPtr, setPtr, 1000000n), 1);
    fw._virtual_body_set_full_parity(1);
    fw._virtual_body_open(1n, 1000000n);

    const idP = writeStr("ainekio-v2-sim");
    const tkP = writeStr("tok");
    const helloLen = fw._virtual_body_hello(idP, tkP, 1000000n, textPtr, 32768);
    fw._free(idP);
    fw._free(tkP);
    const hello = JSON.parse(fw.UTF8ToString(textPtr, helloLen));
    assert.ok(hello.features.includes("face_style_v1"));

    const welcomeP = writeStr(
      JSON.stringify({ t: "welcome", ver: 1, epoch: 1, profile: "home", command_deadline_v1: true })
    );
    fw._virtual_body_receive(welcomeP, 1n, 1000000n, textPtr, 32768);
    fw._free(welcomeP);

    const frameHashes = new Set();
    let seq = 1;
    for (const [style, hue, tintAll, save] of [
      ["visor", -1, false, true],
      ["cyclops", -1, false, true],
      ["retro_oled", 38, true, true],
      ["mecha_slit", 350, false, false],
      ["aperture", 190, false, true],
    ]) {
      const cmdP = writeStr(
        JSON.stringify({
          t: "intent",
          seq: seq++,
          epoch: 1,
          deadline_ms: 5000,
          name: "face",
          style,
          hue_deg: hue,
          tint_all: tintAll,
          save,
        })
      );
      const n = fw._virtual_body_receive(cmdP, 1n, 1100000n + BigInt(seq) * 1000n, textPtr, 32768);
      fw._free(cmdP);
      const replies = JSON.parse(fw.UTF8ToString(textPtr, n));
      assert.equal(Array.isArray(replies), true);
      assert.equal(replies.length, 3);
      assert.equal(replies[0].t, "ack");
      assert.equal(replies[1].t, "done");
      assert.equal(replies[2].t, "status");
      assert.equal(replies[2].face_style, style);
      assert.equal(replies[2].face_hue, hue);
      assert.equal(replies[2].face_tint_all, tintAll);
      assert.equal(replies[2].face_style_saved, save);

      assert.equal(
        fw._virtual_body_face_frame(1200n, 1, 0, rgbaPtr, namePtr, 64, tokPtr, 96),
        1
      );
      const rgba = fw.HEAPU8.subarray(rgbaPtr, rgbaPtr + 320 * 170 * 4);
      let h = 2166136261;
      for (let i = 0; i < rgba.length; i += 16) {
        h ^= rgba[i];
        h = Math.imul(h, 16777619);
      }
      frameHashes.add(h >>> 0);
    }
    assert.equal(frameHashes.size, 5, "Each of the 5 simulator skins must produce distinct RGBA output");
  } finally {
    fw._virtual_body_close();
    fw._simulation_free(simPtr);
    fw._free(refPtr);
    fw._free(setPtr);
    fw._free(textPtr);
    fw._free(rgbaPtr);
    fw._free(namePtr);
    fw._free(tokPtr);
  }
});
