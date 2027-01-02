#!/usr/bin/env node
/**
 * Deterministic Playwright capture, frame-time profiler, and strict WebGL 2 gate.
 * Resolves playwright / playwright-core from SIM_LAB_PLAYWRIGHT_PATH, CWD node_modules,
 * or ~/.cache/sim-lab/node_modules so game repos need no extra dependencies.
 * The skill was named game-lab. The old variable and the old cache still work when the new ones are absent.
 */

import fs from 'node:fs/promises';
import { existsSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

function loadPlaywright() {
  const variable = ['SIM_LAB_PLAYWRIGHT_PATH', 'GAME_LAB_PLAYWRIGHT_PATH'].find((name) => process.env[name]);
  if (variable) {
    const direct = path.resolve(process.env[variable]);
    if (!existsSync(direct)) {
      throw new Error(`${variable} does not exist: ${direct}`);
    }
    const req = createRequire(import.meta.url);
    return req(direct);
  }
  const searchRoots = [
    process.cwd(),
    path.join(os.homedir(), '.cache', 'sim-lab'),
    path.join(os.homedir(), '.cache', 'game-lab'),
    path.dirname(new URL(import.meta.url).pathname),
  ];
  for (const root of searchRoots) {
    const req = createRequire(path.join(root, 'package.json'));
    for (const pkg of ['playwright', 'playwright-core']) {
      try {
        return req(pkg);
      } catch {
        // try next
      }
    }
  }
  throw new Error(
    'Could not load playwright or playwright-core. Install playwright-core in ~/.cache/sim-lab or set SIM_LAB_PLAYWRIGHT_PATH.'
  );
}

function parseArgs(argv) {
  const opts = {
    target: '',
    outDir: '',
    shotsFile: '',
    engine: 'chromium',
    width: 1280,
    height: 720,
    maxWidth: 1280,
    quality: 85,
    seed: 1337,
    fixedStepMs: 16.6667,
    strictWebgl2: false,
    offline: true,
    reducedMotion: false,
    timingFrames: 120,
    timeoutMs: 15000,
  };
  for (let i = 0; i < argv.length; i++) {
    const k = argv[i];
    const v = argv[i + 1];
    if (k === '--target') { opts.target = v; i++; }
    else if (k === '--out') { opts.outDir = v; i++; }
    else if (k === '--shots') { opts.shotsFile = v; i++; }
    else if (k === '--engine') { opts.engine = v; i++; }
    else if (k === '--width') { opts.width = Number(v); i++; }
    else if (k === '--height') { opts.height = Number(v); i++; }
    else if (k === '--max-width') { opts.maxWidth = Number(v); i++; }
    else if (k === '--quality') { opts.quality = Number(v); i++; }
    else if (k === '--seed') { opts.seed = v === 'none' ? null : Number(v); i++; }
    else if (k === '--fixed-step-ms') { opts.fixedStepMs = Number(v); i++; }
    else if (k === '--timing-frames') { opts.timingFrames = Number(v); i++; }
    else if (k === '--timeout-ms') { opts.timeoutMs = Number(v); i++; }
    else if (k === '--strict-webgl2') { opts.strictWebgl2 = true; }
    else if (k === '--online') { opts.offline = false; }
    else if (k === '--reduced-motion') { opts.reducedMotion = true; }
  }
  if (!opts.target || !opts.outDir) {
    throw new Error('Usage: capture.mjs --target <file-or-url> --out <dir> [--shots shots.json]');
  }
  if (opts.maxWidth > 0 && opts.width > opts.maxWidth) {
    const scale = opts.maxWidth / opts.width;
    opts.width = opts.maxWidth;
    opts.height = Math.max(1, Math.round(opts.height * scale));
  }
  return opts;
}

function percentile(sorted, p) {
  if (!sorted.length) return 0;
  const idx = Math.min(sorted.length - 1, Math.floor((sorted.length - 1) * p));
  return Number(sorted[idx].toFixed(2));
}

async function launchBrowser(pw, engine) {
  const launcher = pw[engine];
  if (!launcher) throw new Error(`Unsupported browser engine: ${engine}`);
  if (engine === 'chromium') {
    // Prefer installed Google Chrome when available; fall back to cached Chromium.
    for (const launchOpts of [{ channel: 'chrome', headless: true }, { headless: true }]) {
      try {
        return await launcher.launch(launchOpts);
      } catch {
        // try next fallback
      }
    }
    // Try explicit cached Chromium binary in macOS/Linux Playwright cache
    const cacheDirs = [
      path.join(os.homedir(), 'Library', 'Caches', 'ms-playwright'),
      path.join(os.homedir(), '.cache', 'ms-playwright'),
    ];
    for (const cd of cacheDirs) {
      if (!existsSync(cd)) continue;
      const entries = (await fs.readdir(cd)).filter((e) => e.startsWith('chromium-')).sort().reverse();
      for (const e of entries) {
        const candidates = [
          path.join(cd, e, 'chrome-mac-arm64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
          path.join(cd, e, 'chrome-mac', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'),
          path.join(cd, e, 'chrome-linux', 'chrome'),
        ];
        for (const exe of candidates) {
          if (existsSync(exe)) {
            return await launcher.launch({ executablePath: exe, headless: true });
          }
        }
      }
    }
    throw new Error('Failed to launch Chromium or Google Chrome.');
  }
  return await launcher.launch({ headless: true });
}

async function stepFramesAllFrames(page, frames, dt, fixedStepMs, pageErrors) {
  if (fixedStepMs > 0) {
    for (let i = 0; i < frames; i++) {
      for (const frame of page.frames()) {
        if (frame.isDetached()) continue;
        try {
          const errs = await frame.evaluate(
            async (stepDt) => {
              if (typeof window.__simLabStep === 'function') {
                return await window.__simLabStep(1, stepDt);
              }
              return [];
            },
            dt
          );
          if (Array.isArray(errs)) {
            for (const msg of errs) pageErrors.push(String(msg));
          }
        } catch (err) {
          if (!frame.isDetached()) {
            const msg = String(err?.message || err);
            if (!/Execution context was destroyed|Frame was detached/i.test(msg)) {
              pageErrors.push(`rAF step error (${frame.url()}): ${msg}`);
            }
          }
        }
      }
    }
  } else {
    await page.evaluate(async (count) => {
      for (let i = 0; i < count; i++) {
        await new Promise((resolve) => requestAnimationFrame(() => resolve()));
      }
    }, frames);
  }
}

async function stepVirtualClock(page, ms, stepMs, pageErrors) {
  const frames = Math.max(1, Math.round(ms / stepMs));
  await stepFramesAllFrames(page, frames, stepMs, stepMs, pageErrors);
}

async function runAction(page, action, fixedStepMs, pageErrors) {
  if (action.click) {
    await page.locator(action.click).first().click();
  } else if (action.press) {
    await page.keyboard.press(action.press);
  } else if (action.down) {
    await page.keyboard.down(action.down);
  } else if (action.up) {
    await page.keyboard.up(action.up);
  } else if (typeof action.stepFrames === 'number' && action.stepFrames > 0) {
    await stepFramesAllFrames(
      page,
      action.stepFrames,
      fixedStepMs > 0 ? fixedStepMs : 16.6667,
      fixedStepMs,
      pageErrors
    );
  } else if (typeof action.waitMs === 'number') {
    if (fixedStepMs > 0) {
      await stepVirtualClock(page, action.waitMs, fixedStepMs, pageErrors);
    } else {
      await page.waitForTimeout(action.waitMs);
    }
  } else if (action.waitForSelector) {
    await page.locator(action.waitForSelector).first().waitFor({ state: 'visible' });
  } else if (action.eval) {
    await page.evaluate(action.eval);
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const pw = loadPlaywright();
  await fs.mkdir(opts.outDir, { recursive: true });

  let shots = [{ name: 'start', waitMs: 600, actions: [] }];
  if (opts.shotsFile) {
    shots = JSON.parse(await fs.readFile(opts.shotsFile, 'utf8'));
  }

  const targetUrl = /^https?:\/\//i.test(opts.target)
    ? opts.target
    : pathToFileURL(path.resolve(opts.target)).href;

  const browser = await launchBrowser(pw, opts.engine);
  const consoleErrors = [];
  const consoleWarnings = [];
  const pageErrors = [];
  const externalRequests = [];

  try {
    const context = await browser.newContext({
      viewport: { width: opts.width, height: opts.height },
      deviceScaleFactor: 1,
      reducedMotion: opts.reducedMotion ? 'reduce' : 'no-preference',
    });
    if (opts.offline && targetUrl.startsWith('file://')) {
      await context.setOffline(true);
    }

    const page = await context.newPage();
    page.setDefaultTimeout(opts.timeoutMs);
    page.on('pageerror', (e) => pageErrors.push(String(e.message || e)));
    page.on('console', (m) => {
      if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 400));
      else if (m.type() === 'warning') consoleWarnings.push(m.text().slice(0, 180));
    });
    const targetOrigin = targetUrl.startsWith('file://') ? null : new URL(targetUrl).origin;
    page.on('request', (r) => {
      if (!opts.offline) return;
      const reqUrl = r.url();
      if (!/^https?:\/\//i.test(reqUrl)) return;
      if (targetOrigin === null) {
        externalRequests.push(reqUrl);
      } else {
        try {
          if (new URL(reqUrl).origin !== targetOrigin) {
            externalRequests.push(reqUrl);
          }
        } catch {
          externalRequests.push(reqUrl);
        }
      }
    });

    if (opts.seed !== null || opts.fixedStepMs > 0) {
      await page.addInitScript(
        ({ seed, fixedStepMs }) => {
          if (seed !== null && Number.isFinite(seed)) {
            let state = seed >>> 0;
            Math.random = function () {
              state = (state + 0x6d2b79f5) >>> 0;
              let t = Math.imul(state ^ (state >>> 15), 1 | state);
              t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
              return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
            };
          }
          if (fixedStepMs > 0) {
            const origRAF = window.requestAnimationFrame.bind(window);
            const origCAF = window.cancelAnimationFrame.bind(window);
            const origPerfNow = performance.now.bind(performance);
            const origDateNow = Date.now.bind(Date);
            const origSetTimeout = window.setTimeout.bind(window);
            const origClearTimeout = window.clearTimeout.bind(window);
            const origSetInterval = window.setInterval.bind(window);
            const origClearInterval = window.clearInterval.bind(window);
            const baseEpoch = 1700000000000;
            let virtualNow = 0;
            let realtimePerfOffset = 0;
            let realtimeDateOffset = 0;
            let mode = 'virtual';
            let nextRafId = 1000000;
            let nextTimerId = 1000000;
            let nextTimerSeq = 1;
            const queue = new Map();
            const virtualToNativeRaf = new Map();
            const timers = new Map();
            const virtualToNativeTimer = new Map();

            const continuousNow = () => (mode === 'virtual' ? virtualNow : origPerfNow() + realtimePerfOffset);
            performance.now = () => continuousNow();
            Date.now = () =>
              mode === 'virtual' ? baseEpoch + Math.floor(virtualNow) : Math.floor(origDateNow() + realtimeDateOffset);
            window.requestAnimationFrame = (cb) => {
              if (mode !== 'virtual') {
                return origRAF((nativeTs) => cb(nativeTs + realtimePerfOffset));
              }
              const id = nextRafId++;
              queue.set(id, cb);
              return id;
            };
            window.cancelAnimationFrame = (id) => {
              if (queue.has(id)) {
                queue.delete(id);
                return;
              }
              const nativeId = virtualToNativeRaf.get(id);
              if (nativeId !== undefined) {
                virtualToNativeRaf.delete(id);
                origCAF(nativeId);
                return;
              }
              origCAF(id);
            };
            const normalizeDelay = (delay) => {
              const raw = Number(delay);
              return Number.isFinite(raw) && raw > 0 ? raw : 0;
            };
            const scheduleVirtualTimer = (fn, delay, args, isInterval) => {
              if (mode !== 'virtual') {
                return isInterval
                  ? origSetInterval(fn, delay, ...args)
                  : origSetTimeout(fn, delay, ...args);
              }
              const ms = normalizeDelay(delay);
              const interval = isInterval ? Math.max(4, ms) : 0;
              const id = nextTimerId++;
              timers.set(id, {
                id,
                seq: nextTimerSeq++,
                cb: typeof fn === 'function' ? fn.bind(window) : null,
                args,
                due: virtualNow + (isInterval ? interval : ms),
                interval,
                isInterval,
              });
              return id;
            };
            const clearVirtualOrNativeTimer = (id) => {
              if (timers.has(id)) {
                timers.delete(id);
                return;
              }
              const rec = virtualToNativeTimer.get(id);
              if (rec) {
                rec.cleared = true;
                virtualToNativeTimer.delete(id);
                if (rec.kind === 'interval') origClearInterval(rec.nativeId);
                else origClearTimeout(rec.nativeId);
                return;
              }
              origClearTimeout(id);
              origClearInterval(id);
            };
            window.setTimeout = (fn, delay, ...args) => scheduleVirtualTimer(fn, delay, args, false);
            window.clearTimeout = (id) => clearVirtualOrNativeTimer(id);
            window.setInterval = (fn, delay, ...args) => scheduleVirtualTimer(fn, delay, args, true);
            window.clearInterval = (id) => clearVirtualOrNativeTimer(id);

            const flushDueTimers = async (targetNow, stepErrors) => {
              const maxFirings = 512;
              for (let fired = 0; fired < maxFirings; fired++) {
                if (mode !== 'virtual') break;
                let next = null;
                for (const entry of timers.values()) {
                  if (entry.due > targetNow) continue;
                  if (!next || entry.due < next.due || (entry.due === next.due && entry.seq < next.seq)) {
                    next = entry;
                  }
                }
                if (!next) break;
                virtualNow = Math.max(virtualNow, next.due);
                if (next.isInterval) {
                  next.due = virtualNow + next.interval;
                  next.seq = nextTimerSeq++;
                } else {
                  timers.delete(next.id);
                }
                if (typeof next.cb === 'function') {
                  try {
                    next.cb(...next.args);
                  } catch (err) {
                    stepErrors.push(String(err?.stack || err?.message || err));
                  }
                }
                // Drain queued microtasks/Promise continuations before the next timer or rAF
                await new Promise((resolve) => origSetTimeout(resolve, 0));
              }
            };

            window.__simLabStep = async (frames, dt) => {
              const step = dt || fixedStepMs;
              const stepErrors = [];
              for (let i = 0; i < frames; i++) {
                const targetNow = virtualNow + step;
                await flushDueTimers(targetNow, stepErrors);
                virtualNow = targetNow;
                const batchIds = [...queue.keys()];
                for (const id of batchIds) {
                  const cb = queue.get(id);
                  if (!cb) continue;
                  queue.delete(id);
                  try {
                    cb(virtualNow);
                  } catch (err) {
                    stepErrors.push(String(err?.stack || err?.message || err));
                  }
                }
                await flushDueTimers(targetNow, stepErrors);
                // Yield microtasks and a macrotask turn so async rAF/timer loops can reschedule
                await new Promise((resolve) => origSetTimeout(resolve, 0));
              }
              return stepErrors;
            };
            // Games built before the rename from game-lab open their lab mode only if this name exists.
            window.__gameLabStep = window.__simLabStep;
            window.__simLabRealtime = () => {
              if (mode === 'realtime') return;
              realtimePerfOffset = virtualNow - origPerfNow();
              realtimeDateOffset = baseEpoch + Math.floor(virtualNow) - origDateNow();
              mode = 'realtime';
              const pendingRafs = [...queue.entries()];
              queue.clear();
              for (const [id, cb] of pendingRafs) {
                const nativeId = origRAF((nativeTs) => {
                  if (!virtualToNativeRaf.has(id)) return;
                  virtualToNativeRaf.delete(id);
                  cb(nativeTs + realtimePerfOffset);
                });
                virtualToNativeRaf.set(id, nativeId);
              }
              const pendingTimers = [...timers.values()].sort(
                (a, b) => a.due - b.due || a.seq - b.seq
              );
              timers.clear();
              for (const entry of pendingTimers) {
                const remaining = Math.max(0, entry.due - virtualNow);
                const rec = { kind: 'timeout', nativeId: 0, cleared: false };
                if (!entry.isInterval) {
                  rec.nativeId = origSetTimeout(() => {
                    virtualToNativeTimer.delete(entry.id);
                    if (rec.cleared) return;
                    if (typeof entry.cb === 'function') entry.cb(...entry.args);
                  }, remaining);
                } else {
                  rec.nativeId = origSetTimeout(() => {
                    if (rec.cleared) return;
                    try {
                      if (typeof entry.cb === 'function') entry.cb(...entry.args);
                    } finally {
                      if (!rec.cleared) {
                        rec.kind = 'interval';
                        rec.nativeId = origSetInterval(() => {
                          if (rec.cleared) return;
                          if (typeof entry.cb === 'function') entry.cb(...entry.args);
                        }, entry.interval);
                      }
                    }
                  }, remaining);
                }
                virtualToNativeTimer.set(entry.id, rec);
              }
            };
          }
        },
        { seed: opts.seed, fixedStepMs: opts.fixedStepMs }
      );
    }

    if (opts.strictWebgl2) {
      await page.addInitScript(() => {
        if (typeof WebGL2RenderingContext === 'undefined') return;
        const proto = WebGL2RenderingContext.prototype;
        const origGetExt = proto.getExtension;
        const origGetExts = proto.getSupportedExtensions;
        const origFbTex2D = proto.framebufferTexture2D;
        const origFbTexLayer = proto.framebufferTextureLayer;
        const report = (window.__simLabWebgl2 = { masked: 0, targets: 0, floatTargets: 0, draws: 0 });
        const formats = new WeakMap();
        // Per-context map of framebuffer -> (attachment -> texture) and refcount of active color attachments per texture
        const fboAttachments = new WeakMap();
        const colorAttachCount = new WeakMap();

        const isFloatExt = (n) => /^(EXT_color_buffer_(half_)?float|WEBGL_color_buffer_float)$/i.test(n);
        proto.getExtension = function (n) {
          if (isFloatExt(n)) { report.masked++; return null; }
          return origGetExt.call(this, n);
        };
        proto.getSupportedExtensions = function () {
          return origGetExts.call(this)?.filter((n) => !isFloatExt(n));
        };
        Object.defineProperty(window, 'MediaRecorder', { value: undefined, configurable: true });

        const currentTextureForTarget = (gl, target) => {
          if (target === gl.TEXTURE_2D) return gl.getParameter(gl.TEXTURE_BINDING_2D);
          if (target === gl.TEXTURE_3D) return gl.getParameter(gl.TEXTURE_BINDING_3D);
          if (target === gl.TEXTURE_2D_ARRAY) return gl.getParameter(gl.TEXTURE_BINDING_2D_ARRAY);
          if (
            target === gl.TEXTURE_CUBE_MAP ||
            (target >= gl.TEXTURE_CUBE_MAP_POSITIVE_X && target <= gl.TEXTURE_CUBE_MAP_NEGATIVE_Z)
          ) {
            return gl.getParameter(gl.TEXTURE_BINDING_CUBE_MAP);
          }
          return null;
        };

        const currentFramebufferForTarget = (gl, target) => {
          if (target === gl.READ_FRAMEBUFFER) return gl.getParameter(gl.READ_FRAMEBUFFER_BINDING);
          return gl.getParameter(gl.DRAW_FRAMEBUFFER_BINDING);
        };

        const isHighFormat = (gl, fmt) =>
          [gl.RGBA16F, gl.RGBA32F, gl.R16F, gl.R32F, gl.RG16F, gl.RG32F, gl.R11F_G11F_B10F].includes(fmt);

        const isFloatPixelType = (gl, pixelType) =>
          pixelType === gl.FLOAT || pixelType === gl.HALF_FLOAT || pixelType === 0x8d61;

        const isFloatAllocation = (gl, internalFormat, pixelType) =>
          isHighFormat(gl, internalFormat) || (pixelType !== undefined && isFloatPixelType(gl, pixelType));

        const extractPixelType = (fn, args) => {
          if (fn === 'texImage2D') {
            if (args.length >= 8) return args[7];
            if (args.length === 6) return args[4];
          } else if (fn === 'texImage3D') {
            if (args.length >= 9) return args[8];
          }
          return undefined;
        };

        const isColorAttachment = (gl, attachment) => {
          const maxAtt = gl.getParameter(gl.MAX_COLOR_ATTACHMENTS) || 16;
          return attachment >= gl.COLOR_ATTACHMENT0 && attachment < gl.COLOR_ATTACHMENT0 + maxAtt;
        };

        const recordAttachment = (gl, target, attachment, tex) => {
          const fbo = currentFramebufferForTarget(gl, target);
          let ctxMap = fboAttachments.get(gl);
          if (!ctxMap) { ctxMap = new Map(); fboAttachments.set(gl, ctxMap); }
          let slots = ctxMap.get(fbo);
          if (!slots) { slots = new Map(); ctxMap.set(fbo, slots); }
          const prev = slots.get(attachment);
          if (prev && prev !== tex) {
            colorAttachCount.set(prev, Math.max(0, (colorAttachCount.get(prev) || 0) - 1));
          }
          if (tex) {
            if (prev !== tex) {
              colorAttachCount.set(tex, (colorAttachCount.get(tex) || 0) + 1);
            }
            slots.set(attachment, tex);
          } else {
            slots.delete(attachment);
          }
        };

        for (const fn of ['texStorage2D', 'texImage2D', 'texStorage3D', 'texImage3D']) {
          const orig = proto[fn];
          if (typeof orig !== 'function') continue;
          proto[fn] = function (...args) {
            const tex = currentTextureForTarget(this, args[0]);
            if (tex) {
              const floatTex = isFloatAllocation(this, args[2], extractPixelType(fn, args));
              formats.set(tex, floatTex);
              if ((colorAttachCount.get(tex) || 0) > 0 && floatTex) {
                report.floatTargets++;
                throw new Error('Float color target allocated while attached to framebuffer');
              }
            }
            return orig.apply(this, args);
          };
        }

        proto.framebufferTexture2D = function (target, attachment, kind, object, level) {
          if (isColorAttachment(this, attachment)) {
            recordAttachment(this, target, attachment, object || null);
            if (object) {
              report.targets++;
              if (formats.get(object) === true) {
                report.floatTargets++;
                throw new Error('Float color target attempted without extension');
              }
            }
          }
          return origFbTex2D.call(this, target, attachment, kind, object, level);
        };

        if (typeof origFbTexLayer === 'function') {
          proto.framebufferTextureLayer = function (target, attachment, object, level, layer) {
            if (isColorAttachment(this, attachment)) {
              recordAttachment(this, target, attachment, object || null);
              if (object) {
                report.targets++;
                if (formats.get(object) === true) {
                  report.floatTargets++;
                  throw new Error('Float layered color target attempted without extension');
                }
              }
            }
            return origFbTexLayer.call(this, target, attachment, object, level, layer);
          };
        }

        const origFbRb = proto.framebufferRenderbuffer;
        if (typeof origFbRb === 'function') {
          proto.framebufferRenderbuffer = function (target, attachment, rbTarget, rb) {
            if (isColorAttachment(this, attachment)) {
              recordAttachment(this, target, attachment, null);
            }
            return origFbRb.call(this, target, attachment, rbTarget, rb);
          };
        }

        const origDeleteFbo = proto.deleteFramebuffer;
        if (typeof origDeleteFbo === 'function') {
          proto.deleteFramebuffer = function (fbo) {
            if (fbo) {
              const ctxMap = fboAttachments.get(this);
              const slots = ctxMap?.get(fbo);
              if (slots) {
                for (const tex of slots.values()) {
                  if (tex) {
                    colorAttachCount.set(tex, Math.max(0, (colorAttachCount.get(tex) || 0) - 1));
                  }
                }
                ctxMap.delete(fbo);
              }
            }
            return origDeleteFbo.call(this, fbo);
          };
        }

        for (const fn of ['renderbufferStorage', 'renderbufferStorageMultisample']) {
          const orig = proto[fn];
          proto[fn] = function (...args) {
            const fmt = args[fn === 'renderbufferStorage' ? 1 : 2];
            if (isHighFormat(this, fmt)) {
              report.floatTargets++;
              throw new Error('Unsupported float renderbuffer');
            }
            return orig.apply(this, args);
          };
        }
        const origDraw = proto.drawElements;
        proto.drawElements = function (...args) {
          report.draws++;
          return origDraw.apply(this, args);
        };
      });
    }

    // Validate normalized shot names up front so reserved or colliding names cannot overwrite or bypass checks
    const seenShotNames = new Map();
    const validatedShots = shots.map((shot, idx) => {
      const raw = String(shot.name || `shot-${idx}`);
      const name = raw.replace(/[^a-zA-Z0-9_-]/g, '_');
      const low = name.toLowerCase();
      if (!name || low === 'contact-sheet' || low === 'diff-sheet' || low.startsWith('diff-')) {
        throw new Error(`Reserved or invalid shot name "${raw}" (normalized: "${name}")`);
      }
      if (seenShotNames.has(low)) {
        throw new Error(`Colliding shot names "${seenShotNames.get(low)}" and "${raw}" both normalize to "${name}"`);
      }
      seenShotNames.set(low, raw);
      return { shot, name };
    });

    await page.goto(targetUrl, { waitUntil: 'load' });

    const capturedShots = [];
    for (const { shot, name } of validatedShots) {
      for (const action of shot.actions || []) {
        await runAction(page, action, opts.fixedStepMs, pageErrors);
      }
      if (shot.waitMs) {
        if (opts.fixedStepMs > 0) {
          await stepVirtualClock(page, shot.waitMs, opts.fixedStepMs, pageErrors);
        } else {
          await page.waitForTimeout(shot.waitMs);
        }
      }
      const outPath = path.join(opts.outDir, `${name}.jpg`);
      await page.screenshot({ path: outPath, type: 'jpeg', quality: opts.quality });
      capturedShots.push({ name, file: `${name}.jpg` });
    }

    // Switch back to native real-time clock before measuring real frame timing
    if (opts.fixedStepMs > 0) {
      for (const frame of page.frames()) {
        try {
          await frame.evaluate(() => {
            if (typeof window.__simLabRealtime === 'function') window.__simLabRealtime();
          });
        } catch {
          // ignore detached/cross-origin frame
        }
      }
    }

    // Measure unrecorded requestAnimationFrame timing concurrently across visible/rendering frames with a hard timeout
    const frameTargetCount = Math.max(10, opts.timingFrames);
    const probeTimeoutMs = Math.max(5000, Math.min(30000, frameTargetCount * 80));
    const profilingErrors = [];

    const candidateFrames = [];
    for (const frame of page.frames()) {
      if (frame.isDetached()) continue;
      if (frame === page.mainFrame()) {
        candidateFrames.push(frame);
        continue;
      }
      // Skip hidden or zero-sized child iframes where browsers pause native rAF
      try {
        const el = await frame.frameElement();
        const box = el ? await el.boundingBox() : null;
        if (!box || box.width < 1 || box.height < 1) continue;
        const visible = await frame.evaluate(() => document.visibilityState === 'visible');
        if (!visible) continue;
        candidateFrames.push(frame);
      } catch {
        // detached or inaccessible frame element
      }
    }

    const perFrameRaw = await Promise.allSettled(
      candidateFrames.map(async (frame) => {
        const isMain = frame === page.mainFrame();
        const url = frame.url();
        const result = await frame.evaluate(
          async ({ nFrames, maxMs }) => {
            const out = [];
            let timedOut = false;
            await new Promise((resolve) => {
              let prev = performance.now();
              let count = 0;
              let rafId = 0;
              const timer = setTimeout(() => {
                timedOut = true;
                if (rafId) cancelAnimationFrame(rafId);
                resolve();
              }, maxMs);
              function step(now) {
                if (timedOut) return;
                if (count > 0) out.push(now - prev);
                prev = now;
                count++;
                if (count > nFrames) {
                  clearTimeout(timer);
                  resolve();
                } else {
                  rafId = requestAnimationFrame(step);
                }
              }
              rafId = requestAnimationFrame(step);
            });
            return { deltas: out, timedOut };
          },
          { nFrames: frameTargetCount, maxMs: probeTimeoutMs }
        );
        if (result.timedOut) {
          throw new Error(
            `rAF timing probe timed out after ${probeTimeoutMs}ms (${result.deltas.length}/${frameTargetCount} frames, ${url})`
          );
        }
        const deltas = result.deltas;
        const s = [...deltas].sort((a, b) => a - b);
        return {
          url,
          isMain,
          frames: deltas.length,
          timedOut: false,
          medianMs: percentile(s, 0.5),
          p95Ms: percentile(s, 0.95),
          p99Ms: percentile(s, 0.99),
          maxMs: s.length ? Number(s[s.length - 1].toFixed(2)) : 0,
          lateFramesOver20ms: deltas.filter((d) => d > 20.5).length,
        };
      })
    );

    const perFrame = [];
    for (let i = 0; i < perFrameRaw.length; i++) {
      const r = perFrameRaw[i];
      const frame = candidateFrames[i];
      const isMain = frame === page.mainFrame();
      if (r.status === 'fulfilled') {
        if (r.value.frames > 0) perFrame.push(r.value);
        else if (isMain) profilingErrors.push(`Main-frame timing probe recorded 0 frames (${frame.url()})`);
      } else {
        if (isMain || !frame.isDetached()) {
          profilingErrors.push(`Timing probe failed (${frame.url()}): ${String(r.reason?.message || r.reason)}`);
        }
      }
    }

    const mainFrameProfiled = perFrame.some((f) => f.isMain && f.frames > 0);
    if (!mainFrameProfiled && !profilingErrors.some((e) => e.includes('Main-frame'))) {
      profilingErrors.push('Main-frame timing measurement did not complete');
    }

    // Gate on the worst (highest) cadence across all profiled frames so slow iframes cannot hide behind a fast parent
    const timingSummary = {
      frames: perFrame.length ? Math.min(...perFrame.map((f) => f.frames)) : 0,
      medianMs: perFrame.length ? Math.max(...perFrame.map((f) => f.medianMs)) : 0,
      p95Ms: perFrame.length ? Math.max(...perFrame.map((f) => f.p95Ms)) : 0,
      p99Ms: perFrame.length ? Math.max(...perFrame.map((f) => f.p99Ms)) : 0,
      maxMs: perFrame.length ? Math.max(...perFrame.map((f) => f.maxMs)) : 0,
      lateFramesOver20ms: perFrame.length ? Math.max(...perFrame.map((f) => f.lateFramesOver20ms)) : 0,
      framesProfiled: perFrame.length,
      mainFrameProfiled,
      perFrame,
      viewport: `${opts.width}x${opts.height}`,
      note: 'Local machine headless measurement, not a guaranteed frame rate on all devices.',
    };

    let webgl2Stats = null;
    for (const frame of page.frames()) {
      try {
        const r = await frame.evaluate(() => window.__simLabWebgl2 || null);
        if (!r) continue;
        if (!webgl2Stats) {
          webgl2Stats = { masked: 0, targets: 0, floatTargets: 0, draws: 0, framesReporting: 0 };
        }
        webgl2Stats.masked += r.masked || 0;
        webgl2Stats.targets += r.targets || 0;
        webgl2Stats.floatTargets += r.floatTargets || 0;
        webgl2Stats.draws += r.draws || 0;
        webgl2Stats.framesReporting += 1;
      } catch {
        // ignore detached or cross-origin frame
      }
    }
    const captureMeta = {
      engine: opts.engine,
      browserVersion: browser.version(),
      target: opts.target,
      seed: opts.seed,
      fixedStepMs: opts.fixedStepMs,
      strictWebgl2: opts.strictWebgl2,
      offline: opts.offline,
      shots: capturedShots,
      timing: timingSummary,
      webgl2: webgl2Stats,
      consoleErrors: [...new Set(consoleErrors)].slice(0, 20),
      consoleWarnings: [...new Set(consoleWarnings)].slice(0, 10),
      pageErrors: [...new Set(pageErrors)].slice(0, 20),
      profilingErrors: [...new Set(profilingErrors)].slice(0, 20),
      externalRequests: [...new Set(externalRequests)].slice(0, 20),
    };

    await fs.writeFile(path.join(opts.outDir, 'timing.json'), JSON.stringify(timingSummary, null, 2));
    await fs.writeFile(path.join(opts.outDir, 'capture.json'), JSON.stringify(captureMeta, null, 2));
    process.stdout.write(JSON.stringify(captureMeta, null, 2) + '\n');
    if ((opts.strictWebgl2 && webgl2Stats && webgl2Stats.floatTargets > 0) || profilingErrors.length > 0) {
      process.exitCode = 2;
    }
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  process.stderr.write(`sim-lab capture error: ${err?.stack || err}\n`);
  process.exit(1);
});
