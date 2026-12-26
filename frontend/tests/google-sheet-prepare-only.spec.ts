import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { request as httpRequest, type IncomingHttpHeaders } from "node:http";
import { createServer } from "node:https";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

test.use({ ignoreHTTPSErrors: true });

const fixtureId = "synthetic_sheet";
const mime = "application/vnd.google-apps.spreadsheet";
const publicConfig = { enabled: true, clientId: "fixture.apps.googleusercontent.com",
  pickerApiKey: "synthetic_browser_key_only", projectNumber: "123456",
  serviceAccountEmail: "fixture@project.iam.gserviceaccount.com" };

// Serve the actual local Next app over a genuine loopback HTTPS origin. The
// strict production Picker origin check is unchanged. Rewrite only development
// proxy headers to the same local Next origin; never forward unmocked APIs.
async function localHttpsApp(baseURL: string) {
  const upstream = new URL(baseURL);
  if (upstream.origin !== "http://127.0.0.1:3000") throw new Error("Unexpected non-local test server");
  const directory = mkdtempSync(join(tmpdir(), "jobsift-sheet-fixture-"));
  const key = join(directory, "key.pem");
  const cert = join(directory, "cert.pem");
  try {
    execFileSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
      "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert], { stdio: "ignore" });
    const denied: string[] = [];
    const server = createServer({ key: readFileSync(key), cert: readFileSync(cert) }, (incoming, response) => {
      const path = incoming.url ?? "";
      if (!path.startsWith("/") || path.startsWith("//")) { denied.push("invalid path"); response.writeHead(400).end(); return; }
      const target = new URL(path, upstream);
      if (target.origin !== upstream.origin || target.pathname === "/api" || target.pathname.startsWith("/api/")) {
        denied.push("unmocked API or authority"); response.writeHead(403).end(); return;
      }
      const headers: IncomingHttpHeaders = { ...incoming.headers, host: upstream.host };
      if (headers.origin) headers.origin = upstream.origin;
      if (headers.referer) {
        try {
          const referring = new URL(headers.referer);
          headers.referer = new URL(referring.pathname + referring.search, upstream).href;
        } catch { denied.push("invalid referrer"); response.writeHead(400).end(); return; }
      }
      const forwarded = httpRequest(target, { method: incoming.method, headers }, (result) => {
        response.writeHead(result.statusCode ?? 502, result.headers);
        result.pipe(response);
      });
      forwarded.on("error", () => { if (!response.headersSent) response.writeHead(502); response.end(); });
      incoming.pipe(forwarded);
    });
    await new Promise<void>((resolve, reject) => {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
    const port = (server.address() as AddressInfo).port;
    return { origin: `https://127.0.0.1:${port}`, denied, async close() {
      server.closeAllConnections();
      await new Promise<void>(resolve => server.close(() => resolve()));
      rmSync(directory, { recursive: true, force: true });
    } };
  } catch (error) { rmSync(directory, { recursive: true, force: true }); throw error; }
}

for (const held of [false, true]) {
  test(`Google Sheet ${held ? "unconfirmed" : "prepared"} stops before any registration or job calls`, async ({ page, baseURL }) => {
    if (!baseURL) throw new Error("Local test server required");
    const app = await localHttpsApp(baseURL);
    const origin = app.origin;
    const config = { ...publicConfig, origin };
    const actions: string[] = [];
    const unexpected: string[] = [];
    try {
    // Actual HTTPS app assets stay on loopback. All APIs and foreign requests
    // are intercepted and no real Google libraries are loaded.
    await page.routeWebSocket(origin.replace("https:", "wss:") + "/**", socket => socket.close());
    await page.route("**/*", async route => {
      const request = route.request();
      const address = new URL(request.url());
      if (address.origin !== origin) { unexpected.push(address.origin); await route.abort(); return; }
      if (address.pathname === "/api/onboarding/google") {
        if (request.method() === "GET") {
          await route.fulfill({ json: { available: true, config } }); return;
        }
        const payload = request.postDataJSON() as Record<string, unknown>;
        const action = String(payload.action);
        actions.push(action);
        if (action === "start") { await route.fulfill({ json: { state: "signed-state", config } }); return; }
        if (action === "exchange") {
          await route.fulfill({ json: { access_token: "synthetic-temporary-token", picker_receipt: "signed-receipt", expires_at: Date.now() + 60000 } }); return;
        }
        if (action === "inspect") { await route.fulfill({ json: { worksheets: [{ sheetId: 0, title: "Jobs" }] } }); return; }
        if (action === "prepare") {
          expect(payload.selected_file_id).toBe(fixtureId);
          expect(payload.sheet_id).toBe(0);
          await route.fulfill(held ? { status: 409, json: { error: { code: "GOOGLE_RESPONSE_UNCONFIRMED" } } } :
            { json: { access: "writer_confirmed", headers: ["Job Title"], existingRows: 0, existingLinkCells: 0, initialized: true, bindingStatus: "awaiting_registered_runtime_admission" } });
          return;
        }
        unexpected.push(action); await route.abort(); return;
      }
      if (address.pathname === "/api" || address.pathname.startsWith("/api/")) { unexpected.push(`${request.method()} ${address.pathname}`); await route.abort(); return; }
      await route.continue();
    });
    await page.addInitScript(({ fileId, mimeType }) => {
      class View {
        setMimeTypes() { return this; }
        setMode() { return this; }
      }
      class Builder {
        private callback: ((value: unknown) => void) | undefined;
        addView() { return this; }
        setOAuthToken() { return this; }
        setDeveloperKey() { return this; }
        setAppId() { return this; }
        setOrigin() { return this; }
        setSelectableMimeTypes() { return this; }
        setMaxItems() { return this; }
        setCallback(callback: (value: unknown) => void) { this.callback = callback; return this; }
        build() {
          return { setVisible: (visible: boolean) => { if (visible) this.callback?.({ action: "picked", docs: [{ id: fileId, mimeType }] }); }, dispose() {} };
        }
      }
      Object.defineProperty(window, "google", { value: {
        accounts: { oauth2: { initCodeClient(options: { state: string; scope: string; callback: (value: unknown) => void }) {
          return { requestCode() { options.callback({ code: "synthetic-code", state: options.state, scope: options.scope }); } };
        } } },
        picker: { DocsView: View, DocsViewMode: { LIST: "list" }, ViewId: { SPREADSHEETS: "spreadsheets" },
          Action: { PICKED: "picked", CANCEL: "cancel", ERROR: "error" }, PickerBuilder: Builder },
      } });
      Object.defineProperty(window, "gapi", { value: { load(_name: string, options: { callback: () => void }) { options.callback(); } } });
    }, { fileId: fixtureId, mimeType: mime });
    const capability = page.waitForResponse(response => response.url() === `${origin}/api/onboarding/google` && response.request().method() === "GET");
    await page.goto(`${origin}/clients/new`);
    const observed = await capability;
    expect(observed.ok()).toBe(true);
    expect(await observed.json()).toEqual({ available: true, config });
    await page.getByLabel("Client name").fill("Synthetic setup");
    await page.getByLabel("Google Sheet URL").fill(`https://docs.google.com/spreadsheets/d/${fixtureId}/edit`);
    await page.getByRole("button", { name: "Connect this Sheet" }).click();
    await page.getByRole("button", { name: "Continue with Google" }).click();
    await expect(page.getByRole("heading", { name: held ? "Sheet preparation needs confirmation" : "Sheet prepared", exact: true })).toBeVisible();
    await expect(page.getByText(/Registration and delivery are paused/)).toBeVisible();
    await expect(page.getByRole("button", { name: /Inspect Sheet|Check existing access|Create client|Check backend|Continue|Connect this Sheet/ })).toHaveCount(0);
    expect(actions).toEqual(["start", "exchange", "inspect", "prepare"]);
    expect(unexpected).toEqual([]);
    expect(app.denied).toEqual([]);
    } finally { await app.close(); }
  });
}
