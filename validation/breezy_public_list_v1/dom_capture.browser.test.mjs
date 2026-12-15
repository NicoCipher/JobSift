// Opt-in browser contract test; required only when reviewing the Breezy DOM schema.
// Run with PLAYWRIGHT_CORE_PATH, CHROMIUM_EXECUTABLE_PATH, and:
// node --test validation/breezy_public_list_v1/dom_capture.browser.test.mjs
// All browser requests are intercepted. This test never contacts a real board.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";


const rootUrl = "https://fixture-board.breezy.hr/";
const listed = "/p/ab0000000001-listed";
const hidden = "/p/ab0000000002-hidden";
const notListed = "/p/ab0000000003-not-listed";
const dependency = process.env.PLAYWRIGHT_CORE_PATH;
const binary = process.env.CHROMIUM_EXECUTABLE_PATH;
const skip = !dependency || !binary ? "Set PLAYWRIGHT_CORE_PATH and CHROMIUM_EXECUTABLE_PATH" : false;

function row(path, attributes = "") {
  return `<li ${attributes || 'class="position"'}><ul class="position-wrap">
    <li class="position-details"><a href="${path}">Position</a></li>
  </ul></li>`;
}

function board(base) {
  return `<!doctype html><html><head><base href="${base}">
  <style>.muted {opacity: 0} .blocked {visibility: hidden}</style></head><body>
  <div class="container positions"><h1>Our Openings</h1>
  <div class="positions-container"><ul class="positions">
    ${row(listed)}
    ${row(rootUrl.slice(0, -1) + listed)}
    ${row(hidden, 'class="position" hidden')}
    ${row(hidden, 'class="position muted"')}
    ${row(hidden, 'class="position blocked"')}
    ${row(hidden, 'class="position" aria-hidden="true"')}
    ${row(notListed + "/apply")}
    ${row("https://other.breezy.hr" + notListed)}
  </ul><details><summary>Closed</summary><ul class="positions">
    ${row(notListed)}
  </ul></details></div></div><a href="${notListed}">Not in openings</a></body></html>`;
}

function review(paths) {
  const code = [
    "import json, sys",
    "from datetime import datetime, timezone",
    "from validation.breezy_public_list_v1.review import reviewed_public_ids",
    "now = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)",
    "print(json.dumps(sorted(reviewed_public_ids(",
    "    board='fixture-board', shortlisted=['ab0000000001', 'ab0000000002', 'ab0000000003'],",
    "    observed_at=now, now=now, response_url='https://fixture-board.breezy.hr/',",
    "    status=200, redirected=False, bounded_complete=True, visible_openings=json.load(sys.stdin),",
    "))))",
  ].join("\n");
  const result = spawnSync(process.env.PYTHON || "python3", ["-B", "-c", code], {
    input: JSON.stringify(paths),
    cwd: fileURLToPath(new URL("../../", import.meta.url)),
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr || String(result.error));
  return JSON.parse(result.stdout);
}

test("real Chromium confirms visible listing membership and rejects a different base URL", {skip}, async () => {
  const { chromium } = createRequire(import.meta.url)(dependency);
  const browser = await chromium.launch({ executablePath: binary, headless: true });
  try {
    const context = await browser.newContext({serviceWorkers: "block"});
    let base = "/";
    let boardReads = 0;
    const unexpected = [];
    await context.route("**/*", (route) => {
      if (route.request().url() !== rootUrl || !route.request().isNavigationRequest()) {
        unexpected.push(route.request().url());
        return route.abort();
      }
      boardReads += 1;
      return route.fulfill({status: 200, contentType: "text/html", body: board(base)});
    });

    const page = await context.newPage();
    const source = await readFile(new URL("./dom_capture.mjs", import.meta.url), "utf8");
    const capture = () => page.evaluate(async ({source, url}) => {
      const moduleUrl = URL.createObjectURL(new Blob([source], {type: "text/javascript"}));
      try {
        const {captureVisibleOpeningHrefs} = await import(moduleUrl);
        return captureVisibleOpeningHrefs(document, url);
      } finally {
        URL.revokeObjectURL(moduleUrl);
      }
    }, {source, url: rootUrl});
    const openBoard = async () => {
      const response = await page.goto(rootUrl, {waitUntil: "load"});
      assert.equal(response.status(), 200);
      assert.equal(page.url(), rootUrl);
    };

    await openBoard();
    const visiblePaths = await capture();
    assert.deepEqual(visiblePaths, [listed]);
    assert.deepEqual(review(visiblePaths), ["ab0000000001"]);
    assert.equal(boardReads, 1);

    base = "https://different.breezy.hr/";
    await openBoard();
    assert.equal(await capture(), null);
    assert.equal(boardReads, 2);
    assert.deepEqual(unexpected, []);
  } finally {
    await browser.close();
  }
});
