#!/usr/bin/env node
/**
 * Deterministic Playwright capture, frame-time profiler, and strict WebGL 2 gate.
 * Resolves playwright / playwright-core from GAME_LAB_PLAYWRIGHT_PATH, CWD node_modules,
 * or ~/.cache/game-lab/node_modules so game repos need no extra dependencies.
 */

import fs from 'node:fs/promises';
import { existsSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

function loadPlaywright() {
  const candidates = [];
  if (process.env.GAME_LAB_PLAYWRIGHT_PATH) {
    candidates.push(process.env.GAME_LAB_PLAYWRIGHT_PATH);
  }
  const searchRoots = [
    process.cwd(),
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
  for (const direct of candidates) {
    if (existsSync(direct)) {
      const req = createRequire(import.meta.url);
      return req(direct);
    }
  }
  throw new Error(
    'Could not load playwright or playwright-core. Install playwright-core in ~/.cache/game-lab or set GAME_LAB_PLAYWRIGHT_PATH.'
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
    quality: 85,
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
    else if (k === '--quality') { opts.quality = Number(v); i++; }
    else if (k === '--timing-frames') { opts.timingFrames = Number(v); i++; }
    else if (k === '--timeout-ms') { opts.timeoutMs = Number(v); i++; }
    else if (k === '--strict-webgl2') { opts.strictWebgl2 = true; }
    else if (k === '--online') { opts.offline = false; }
    else if (k === '--reduced-motion') { opts.reducedMotion = true; }
  }
  if (!opts.target || !opts.outDir) {
    throw new Error('Usage: capture.mjs --target <file-or-url> --out <dir> [--shots shots.json]');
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

async function runAction(page, action) {
  if (action.click) {
    await page.locator(action.click).first().click();
  } else if (action.press) {
    await page.keyboard.press(action.press);
  } else if (action.down) {
    await page.keyboard.down(action.down);
  } else if (action.up) {
    await page.keyboard.up(action.up);
  } else if (typeof action.waitMs === 'number') {
    await page.waitForTimeout(action.waitMs);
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
    page.on('request', (r) => {
      if (targetUrl.startsWith('file://') && /^https?:\/\//i.test(r.url())) {
        externalRequests.push(r.url());
      }
    });

    if (opts.strictWebgl2) {
      await page.addInitScript(() => {
        if (typeof WebGL2RenderingContext === 'undefined') return;
        const proto = WebGL2RenderingContext.prototype;
        const origGetExt = proto.getExtension;
        const origGetExts = proto.getSupportedExtensions;
        const origBindTex = proto.bindTexture;
        const origFbTex = proto.framebufferTexture2D;
        const report = (window.__gameLabWebgl2 = { masked: 0, targets: 0, floatTargets: 0, draws: 0 });
        const formats = new WeakMap();
        const bound = new Map();
        const isFloatExt = (n) => /^(EXT_color_buffer_(half_)?float|WEBGL_color_buffer_float)$/i.test(n);
        proto.getExtension = function (n) {
          if (isFloatExt(n)) { report.masked++; return null; }
          return origGetExt.call(this, n);
        };
        proto.getSupportedExtensions = function () {
          return origGetExts.call(this)?.filter((n) => !isFloatExt(n));
        };
        Object.defineProperty(window, 'MediaRecorder', { value: undefined, configurable: true });
        proto.bindTexture = function (kind, t) {
          bound.set(kind, t);
          return origBindTex.call(this, kind, t);
        };
        for (const fn of ['texStorage2D', 'texImage2D']) {
          const orig = proto[fn];
          proto[fn] = function (...args) {
            const tex = bound.get(args[0]);
            if (tex) formats.set(tex, args[2]);
            return orig.apply(this, args);
          };
        }
        const isHigh = (gl, fmt) =>
          [gl.RGBA16F, gl.RGBA32F, gl.R16F, gl.R32F, gl.RG16F, gl.RG32F, gl.R11F_G11F_B10F].includes(fmt);
        proto.framebufferTexture2D = function (target, attachment, kind, object, level) {
          if (attachment === this.COLOR_ATTACHMENT0 && object) {
            report.targets++;
            if (isHigh(this, formats.get(object))) {
              report.floatTargets++;
              throw new Error('Float color target attempted without extension');
            }
          }
          return origFbTex.call(this, target, attachment, kind, object, level);
        };
        for (const fn of ['renderbufferStorage', 'renderbufferStorageMultisample']) {
          const orig = proto[fn];
          proto[fn] = function (...args) {
            const fmt = args[fn === 'renderbufferStorage' ? 1 : 2];
            if (isHigh(this, fmt)) {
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

    await page.goto(targetUrl, { waitUntil: 'load' });

    const capturedShots = [];
    for (const shot of shots) {
      const name = String(shot.name || `shot-${capturedShots.length}`).replace(/[^a-zA-Z0-9_-]/g, '_');
      for (const action of shot.actions || []) {
        await runAction(page, action);
      }
      if (shot.waitMs) {
        await page.waitForTimeout(shot.waitMs);
      }
      const outPath = path.join(opts.outDir, `${name}.jpg`);
      await page.screenshot({ path: outPath, type: 'jpeg', quality: opts.quality });
      capturedShots.push({ name, file: `${name}.jpg` });
    }

    // Measure unrecorded requestAnimationFrame timing
    const timing = await page.evaluate(async (nFrames) => {
      const deltas = [];
      await new Promise((resolve) => {
        let prev = performance.now();
        let count = 0;
        function step(now) {
          if (count > 0) deltas.push(now - prev);
          prev = now;
          count++;
          if (count > nFrames) resolve();
          else requestAnimationFrame(step);
        }
        requestAnimationFrame(step);
      });
      return deltas;
    }, Math.max(10, opts.timingFrames));

    const sorted = [...timing].sort((a, b) => a - b);
    const lateCount = timing.filter((d) => d > 20.5).length;
    const timingSummary = {
      frames: timing.length,
      medianMs: percentile(sorted, 0.5),
      p95Ms: percentile(sorted, 0.95),
      p99Ms: percentile(sorted, 0.99),
      maxMs: sorted.length ? Number(sorted[sorted.length - 1].toFixed(2)) : 0,
      lateFramesOver20ms: lateCount,
      viewport: `${opts.width}x${opts.height}`,
      note: 'Local machine headless measurement, not a guaranteed frame rate on all devices.',
    };

    const webgl2Stats = await page.evaluate(() => window.__gameLabWebgl2 || null);
    const captureMeta = {
      engine: opts.engine,
      browserVersion: browser.version(),
      target: opts.target,
      strictWebgl2: opts.strictWebgl2,
      offline: opts.offline,
      shots: capturedShots,
      timing: timingSummary,
      webgl2: webgl2Stats,
      consoleErrors: [...new Set(consoleErrors)].slice(0, 20),
      consoleWarnings: [...new Set(consoleWarnings)].slice(0, 10),
      pageErrors: [...new Set(pageErrors)].slice(0, 20),
      externalRequests: [...new Set(externalRequests)].slice(0, 20),
    };

    await fs.writeFile(path.join(opts.outDir, 'timing.json'), JSON.stringify(timingSummary, null, 2));
    await fs.writeFile(path.join(opts.outDir, 'capture.json'), JSON.stringify(captureMeta, null, 2));
    process.stdout.write(JSON.stringify(captureMeta, null, 2) + '\n');
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  process.stderr.write(`game-lab capture error: ${err?.stack || err}\n`);
  process.exit(1);
});
