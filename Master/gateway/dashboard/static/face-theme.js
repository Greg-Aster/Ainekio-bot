(function (root) {
  "use strict";

  const FACE_STYLES = [
    { key: "visor", index: 0, label: "Visor (V2)" },
    { key: "cyclops", index: 1, label: "Cyclops (V3)" },
    { key: "retro_oled", index: 2, label: "Retro OLED (V1)" },
    { key: "mecha_slit", index: 3, label: "Mecha Slit" },
    { key: "aperture", index: 4, label: "Aperture" },
  ];
  const STYLE_INDEX = new Map(FACE_STYLES.map((item) => [item.key, item.index]));
  const FRAME_INTERVAL_MS = 1000 / 15;
  const SCRUB_THROTTLE_MS = 90;
  const LOCAL_EDIT_HOLD_MS = 1600;

  function createController(env) {
    const doc = env.document;
    const nowMs = () => (env.performance ? env.performance.now() : Date.now());
    const byId = (id) => doc.getElementById(id);

    const state = {
      expression: "default",
      expressionStartedMs: nowMs(),
      style: "visor",
      hueDeg: -1,
      tintAll: false,
      talkingPreview: false,
      robotSession: null,
      robotEntry: null,
      displayAvailable: false,
      supportsFaceStyle: false,
      canSendWire: false,
      scrubbing: false,
      savingInFlight: false,
      holdLocalUntilMs: 0,
      lastError: "",
      wasmReady: false,
    };

    let sendFaceTheme = null;
    let getSelectedRobotId = () => null;
    let wasmExports = null;
    let faceNameToIndex = new Map();
    let catalog = [];
    let rafHandle = null;
    let lastFramePaintMs = 0;
    let scrubTimer = null;
    let scrubInFlight = false;
    let queuedScrubPayload = null;
    let requestGeneration = 0;
    let lastThumbnailSignature = "";
    let thumbnailJobId = 0;

    function readCString(memBytes, ptr) {
      if (!ptr) return "";
      let end = ptr;
      while (end < memBytes.length && memBytes[end] !== 0) end++;
      if (typeof TextDecoder !== "undefined") {
        return new TextDecoder("utf-8").decode(memBytes.subarray(ptr, end));
      }
      let out = "";
      for (let i = ptr; i < end; i++) out += String.fromCharCode(memBytes[i]);
      return out;
    }

    function formatHue(hueDeg) {
      return hueDeg < 0 ? "Auto" : `${hueDeg}°`;
    }

    function updateControlsDom() {
      const panel = byId("face-theme-controls");
      if (!panel) return;

      const hasRobot = Boolean(state.robotEntry);
      const online = Boolean(state.robotEntry && state.robotEntry.connection_state !== "stale");
      const interactive = !hasRobot || state.canSendWire;
      panel.dataset.wireState = !hasRobot
        ? "local"
        : !online
          ? "offline"
          : !state.supportsFaceStyle
            ? "legacy"
            : !state.displayAvailable
              ? "unavailable"
              : "live";

      doc.querySelectorAll("[data-face-style]").forEach((btn) => {
        const active = btn.dataset.faceStyle === state.style;
        btn.setAttribute("aria-pressed", String(active));
        btn.disabled = !interactive;
      });

      doc.querySelectorAll("[data-face-hue-preset]").forEach((btn) => {
        const preset = Number(btn.dataset.faceHuePreset);
        btn.setAttribute("aria-pressed", String(preset === state.hueDeg));
        btn.disabled = !interactive;
      });

      doc.querySelectorAll("[data-face-tint-all]").forEach((btn) => {
        const mode = btn.dataset.faceTintAll === "true";
        btn.setAttribute("aria-pressed", String(mode === state.tintAll));
        btn.disabled = !interactive;
      });

      const slider = byId("face-hue-slider");
      if (slider) {
        if (state.hueDeg >= 0) slider.value = String(state.hueDeg);
        slider.disabled = !interactive;
      }
      const hueOut = byId("face-hue-value");
      if (hueOut) hueOut.textContent = formatHue(state.hueDeg);

      const autoBtn = byId("face-hue-auto");
      if (autoBtn) {
        autoBtn.disabled = !interactive || state.hueDeg === -1;
      }

      updateBadgeDom();
    }

    function updateBadgeDom() {
      const badge = byId("face-theme-save-badge");
      if (!badge) return;
      const hasRobot = Boolean(state.robotEntry);
      const online = Boolean(state.robotEntry && state.robotEntry.connection_state !== "stale");

      if (state.lastError) {
        badge.textContent = state.lastError;
        badge.dataset.badgeState = "error";
        return;
      }
      if (!hasRobot) {
        badge.textContent = state.wasmReady ? "Local WASM preview" : "Local preview";
        badge.dataset.badgeState = "local";
        return;
      }
      if (!online) {
        badge.textContent = "Robot offline";
        badge.dataset.badgeState = "muted";
        return;
      }
      if (!state.supportsFaceStyle) {
        badge.textContent = "Requires face_style_v1 firmware";
        badge.dataset.badgeState = "muted";
        return;
      }
      if (!state.displayAvailable) {
        badge.textContent = "Display unavailable";
        badge.dataset.badgeState = "muted";
        return;
      }
      if (state.savingInFlight) {
        badge.textContent = "Saving…";
        badge.dataset.badgeState = "pending";
        return;
      }
      const st = state.robotEntry.status || {};
      const matchesTelemetry =
        st.face_style === state.style &&
        Number(st.face_hue) === state.hueDeg &&
        Boolean(st.face_tint_all) === state.tintAll;
      if (state.scrubbing) {
        badge.textContent = "Live preview (unsaved)";
        badge.dataset.badgeState = "preview";
      } else if (matchesTelemetry && st.face_style_saved === true) {
        badge.textContent = "Saved on robot";
        badge.dataset.badgeState = "saved";
      } else if (matchesTelemetry && st.face_style_saved === false) {
        badge.textContent = "Active on robot (unsaved)";
        badge.dataset.badgeState = "preview";
      } else {
        badge.textContent = "Ready · face_style_v1";
        badge.dataset.badgeState = "ready";
      }
    }

    function paintCanvasFrame(canvas, faceName, elapsedMs, talking) {
      if (!wasmExports || !canvas || typeof canvas.getContext !== "function") return false;
      const faceIdx = faceNameToIndex.has(faceName) ? faceNameToIndex.get(faceName) : 0;
      const styleIdx = STYLE_INDEX.has(state.style) ? STYLE_INDEX.get(state.style) : 0;
      const ok = wasmExports.face_preview_render(
        faceIdx,
        elapsedMs >>> 0,
        talking ? 1 : 0,
        styleIdx,
        state.hueDeg,
        state.tintAll ? 1 : 0
      );
      if (!ok) return false;
      const width = wasmExports.face_preview_width();
      const height = wasmExports.face_preview_height();
      const ptr = wasmExports.face_preview_rgba_ptr();
      const rgba = new Uint8ClampedArray(wasmExports.memory.buffer, ptr, width * height * 4);
      const ctx = canvas.getContext("2d");
      if (!ctx) return false;
      if (typeof env.ImageData === "function") {
        const copy = new Uint8ClampedArray(rgba);
        ctx.putImageData(new env.ImageData(copy, width, height), 0, 0);
      } else if (typeof ctx.createImageData === "function") {
        const img = ctx.createImageData(width, height);
        img.data.set(rgba);
        ctx.putImageData(img, 0, 0);
      }
      return true;
    }

    function paintHeroPreview(atMs) {
      const canvas = byId("face-preview-canvas");
      if (!canvas || !wasmExports) return;
      const elapsed = Math.max(0, Math.round(atMs - state.expressionStartedMs));
      if (paintCanvasFrame(canvas, state.expression, elapsed, state.talkingPreview)) {
        canvas.hidden = false;
        const fallbackImg = byId("face-preview");
        if (fallbackImg) fallbackImg.hidden = true;
      }
    }

    function scheduleThumbnailRefresh() {
      if (!wasmExports) return;
      const sig = `${state.style}:${state.hueDeg}:${state.tintAll ? 1 : 0}:${catalog.length}`;
      if (sig === lastThumbnailSignature) return;
      lastThumbnailSignature = sig;
      const job = ++thumbnailJobId;
      const buttons = Array.from(doc.querySelectorAll("[data-face-expression]"));
      let index = 0;

      function step() {
        if (job !== thumbnailJobId || !wasmExports) return;
        const sliceEnd = Math.min(buttons.length, index + 12);
        for (; index < sliceEnd; index++) {
          const btn = buttons[index];
          const expr = btn.dataset.faceExpression;
          if (!expr) continue;
          let thumbCanvas = btn.querySelector ? btn.querySelector("canvas.face-card-canvas") : null;
          if (!thumbCanvas && doc.createElement && typeof btn.insertBefore === "function") {
            thumbCanvas = doc.createElement("canvas");
            thumbCanvas.className = "face-card-canvas";
            thumbCanvas.width = 320;
            thumbCanvas.height = 170;
            const img = btn.querySelector ? btn.querySelector("img") : null;
            if (img) {
              btn.insertBefore(thumbCanvas, img);
              img.hidden = true;
            }
          }
          if (thumbCanvas) {
            const isTalkExpr = expr.startsWith("talk_");
            paintCanvasFrame(thumbCanvas, expr, 360, isTalkExpr);
          }
        }
        if (index < buttons.length && typeof env.requestAnimationFrame === "function") {
          env.requestAnimationFrame(step);
        }
      }

      if (typeof env.requestAnimationFrame === "function") {
        env.requestAnimationFrame(step);
      } else {
        while (index < buttons.length) step();
      }
    }

    function animationLoop(ts) {
      rafHandle = null;
      const section = byId("faces-section");
      const visible = !doc.hidden && (!section || !section.hidden);
      if (visible && wasmExports) {
        const now = typeof ts === "number" ? ts : nowMs();
        if (now - lastFramePaintMs >= FRAME_INTERVAL_MS) {
          lastFramePaintMs = now;
          paintHeroPreview(now);
        }
      }
      if (typeof env.requestAnimationFrame === "function") {
        rafHandle = env.requestAnimationFrame(animationLoop);
      }
    }

    async function loadWasm(wasmUrl) {
      if (typeof env.fetch !== "function" || typeof WebAssembly === "undefined") return false;
      try {
        const res = await env.fetch(wasmUrl, { credentials: "same-origin" });
        if (!res.ok) return false;
        const bytes = await res.arrayBuffer();
        const instantiated = await WebAssembly.instantiate(bytes, {});
        const exportsObj = instantiated.instance ? instantiated.instance.exports : instantiated.exports;
        if (typeof exportsObj._initialize === "function") exportsObj._initialize();
        wasmExports = exportsObj;
        const memBytes = new Uint8Array(wasmExports.memory.buffer);
        const count = wasmExports.face_preview_count();
        faceNameToIndex = new Map();
        for (let i = 0; i < count; i++) {
          const name = readCString(memBytes, wasmExports.face_preview_name_ptr(i));
          if (name) faceNameToIndex.set(name, i);
        }
        state.wasmReady = true;
        paintHeroPreview(nowMs());
        scheduleThumbnailRefresh();
        updateBadgeDom();
        if (!rafHandle && typeof env.requestAnimationFrame === "function") {
          rafHandle = env.requestAnimationFrame(animationLoop);
        }
        return true;
      } catch (_err) {
        state.wasmReady = false;
        return false;
      }
    }

    async function flushScrubPreview() {
      if (scrubInFlight || !queuedScrubPayload || !state.canSendWire || !sendFaceTheme) return;
      const payload = queuedScrubPayload;
      queuedScrubPayload = null;
      scrubInFlight = true;
      const robotId = getSelectedRobotId();
      const gen = requestGeneration;
      const isCurrent = () => getSelectedRobotId() === robotId && gen === requestGeneration;
      try {
        await sendFaceTheme(payload, "", isCurrent);
      } catch (err) {
        if (isCurrent()) {
          state.lastError = err && err.message ? err.message : "Preview failed";
          updateBadgeDom();
        }
      } finally {
        scrubInFlight = false;
        if (queuedScrubPayload && state.canSendWire) {
          flushScrubPreview();
        }
      }
    }

    function queueScrubWire() {
      if (!state.canSendWire || !sendFaceTheme) return;
      state.holdLocalUntilMs = nowMs() + LOCAL_EDIT_HOLD_MS;
      queuedScrubPayload = {
        style: state.style,
        hue_deg: state.hueDeg,
        tint_all: state.tintAll,
        save: false,
      };
      if (scrubTimer !== null) return;
      const schedule = typeof env.setTimeout === "function" ? env.setTimeout : setTimeout;
      scrubTimer = schedule(() => {
        scrubTimer = null;
        flushScrubPreview();
      }, SCRUB_THROTTLE_MS);
    }

    async function commitThemeToRobot(summaryLabel) {
      state.scrubbing = false;
      queuedScrubPayload = null;
      if (scrubTimer !== null) {
        const clear = typeof env.clearTimeout === "function" ? env.clearTimeout : clearTimeout;
        clear(scrubTimer);
        scrubTimer = null;
      }
      state.lastError = "";
      updateControlsDom();
      paintHeroPreview(nowMs());
      scheduleThumbnailRefresh();

      if (!state.canSendWire || !sendFaceTheme) return;
      const robotId = getSelectedRobotId();
      const gen = ++requestGeneration;
      const isCurrent = () => getSelectedRobotId() === robotId && gen === requestGeneration;
      state.savingInFlight = true;
      state.holdLocalUntilMs = nowMs() + LOCAL_EDIT_HOLD_MS;
      updateBadgeDom();
      try {
        await sendFaceTheme(
          {
            style: state.style,
            hue_deg: state.hueDeg,
            tint_all: state.tintAll,
            save: true,
          },
          summaryLabel,
          isCurrent
        );
        if (isCurrent()) {
          state.holdLocalUntilMs = nowMs() + LOCAL_EDIT_HOLD_MS;
        }
      } catch (err) {
        if (isCurrent()) {
          state.lastError = err && err.message ? err.message : "Failed to save face theme";
        }
      } finally {
        if (isCurrent()) {
          state.savingInFlight = false;
          updateBadgeDom();
        }
      }
    }

    function bindDomEvents() {
      doc.querySelectorAll("[data-face-style]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const nextStyle = btn.dataset.faceStyle;
          if (!STYLE_INDEX.has(nextStyle)) return;
          state.style = nextStyle;
          const label = FACE_STYLES[STYLE_INDEX.get(nextStyle)].label;
          commitThemeToRobot(`Face skin set to ${label}`);
        });
      });

      doc.querySelectorAll("[data-face-hue-preset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const hue = Number(btn.dataset.faceHuePreset);
          if (!Number.isInteger(hue) || hue < -1 || hue > 359) return;
          state.hueDeg = hue;
          commitThemeToRobot(`Face accent hue set to ${formatHue(hue)}`);
        });
      });

      const slider = byId("face-hue-slider");
      if (slider) {
        slider.addEventListener("input", () => {
          const hue = Number(slider.value);
          if (!Number.isFinite(hue)) return;
          state.hueDeg = Math.max(0, Math.min(359, Math.round(hue)));
          state.scrubbing = true;
          state.lastError = "";
          updateControlsDom();
          paintHeroPreview(nowMs());
          scheduleThumbnailRefresh();
          queueScrubWire();
        });
        slider.addEventListener("change", () => {
          const hue = Number(slider.value);
          if (!Number.isFinite(hue)) return;
          state.hueDeg = Math.max(0, Math.min(359, Math.round(hue)));
          commitThemeToRobot(`Face accent hue saved (${formatHue(state.hueDeg)})`);
        });
      }

      const autoBtn = byId("face-hue-auto");
      if (autoBtn) {
        autoBtn.addEventListener("click", () => {
          state.hueDeg = -1;
          commitThemeToRobot("Face accent hue reset to Auto");
        });
      }

      doc.querySelectorAll("[data-face-tint-all]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.tintAll = btn.dataset.faceTintAll === "true";
          commitThemeToRobot(
            state.tintAll ? "Monochrome tint enabled" : "Identity emotion colors enabled"
          );
        });
      });

      const talkToggle = byId("face-preview-talking");
      if (talkToggle) {
        talkToggle.addEventListener("change", () => {
          state.talkingPreview = Boolean(talkToggle.checked);
          paintHeroPreview(nowMs());
        });
      }

      if (doc.addEventListener) {
        doc.addEventListener("visibilitychange", () => {
          if (!doc.hidden) paintHeroPreview(nowMs());
        });
      }
    }

    return {
      FACE_STYLES,
      init(options = {}) {
        sendFaceTheme = options.sendFaceTheme || null;
        getSelectedRobotId = options.getSelectedRobotId || (() => null);
        bindDomEvents();
        updateControlsDom();
        if (options.wasmUrl !== null) {
          return loadWasm(options.wasmUrl || "/assets/face-preview.wasm");
        }
        return Promise.resolve(false);
      },
      setCatalog(nextCatalog) {
        catalog = Array.isArray(nextCatalog) ? nextCatalog : [];
        lastThumbnailSignature = "";
        scheduleThumbnailRefresh();
      },
      setExpression(name) {
        if (typeof name === "string" && name) {
          state.expression = name;
          state.expressionStartedMs = nowMs();
          paintHeroPreview(state.expressionStartedMs);
        }
      },
      syncRobot(entry, displayAvailable, robotId) {
        const session = entry ? `${robotId || ""}:${entry.epoch}` : null;
        const sessionChanged = session !== state.robotSession;
        if (sessionChanged) {
          state.robotSession = session;
          requestGeneration++;
          state.savingInFlight = false;
          state.scrubbing = false;
          state.holdLocalUntilMs = 0;
          state.lastError = "";
        }
        state.robotEntry = entry || null;
        state.displayAvailable = Boolean(displayAvailable);
        const online = Boolean(entry && entry.connection_state !== "stale");
        state.supportsFaceStyle = Boolean(
          entry && Array.isArray(entry.features) && entry.features.includes("face_style_v1")
        );
        state.canSendWire = Boolean(online && state.displayAvailable && state.supportsFaceStyle);

        if (entry && state.supportsFaceStyle) {
          const st = entry.status || {};
          const canAdopt =
            sessionChanged ||
            (!state.scrubbing && !state.savingInFlight && nowMs() >= state.holdLocalUntilMs);
          if (canAdopt) {
            let changed = false;
            if (typeof st.face_style === "string" && STYLE_INDEX.has(st.face_style)) {
              if (state.style !== st.face_style) {
                state.style = st.face_style;
                changed = true;
              }
            } else if (sessionChanged) {
              const fallbackStyle = entry.model === "v3-12servo" ? "cyclops" : "visor";
              if (state.style !== fallbackStyle) {
                state.style = fallbackStyle;
                changed = true;
              }
            }
            if (typeof st.face_hue === "number" && st.face_hue >= -1 && st.face_hue <= 359) {
              if (state.hueDeg !== st.face_hue) {
                state.hueDeg = st.face_hue;
                changed = true;
              }
            } else if (sessionChanged && state.hueDeg !== -1) {
              state.hueDeg = -1;
              changed = true;
            }
            if (typeof st.face_tint_all === "boolean") {
              if (state.tintAll !== st.face_tint_all) {
                state.tintAll = st.face_tint_all;
                changed = true;
              }
            } else if (sessionChanged && state.tintAll) {
              state.tintAll = false;
              changed = true;
            }
            if (typeof st.face === "string" && st.face && sessionChanged) {
              state.expression = st.face;
            }
            if (changed) {
              paintHeroPreview(nowMs());
              scheduleThumbnailRefresh();
            }
          }
        }
        updateControlsDom();
      },
      getState() {
        return { ...state };
      },
    };
  }

  root.createAinekioFaceTheme = createController;
  if (root.document) {
    root.AinekioFaceTheme = createController(root);
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { createAinekioFaceTheme: createController };
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
