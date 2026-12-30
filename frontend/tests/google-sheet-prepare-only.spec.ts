import { expect, test } from "@playwright/test";
const fixtureId = "synthetic_sheet";
const mime = "application/vnd.google-apps.spreadsheet";
const publicConfig = { enabled: true, clientId: "fixture.apps.googleusercontent.com",
  pickerApiKey: "synthetic_browser_key_only", projectNumber: "123456",
  serviceAccountEmail: "fixture@project.iam.gserviceaccount.com" };

for (const held of [false, true]) {
  test(`Google Sheet ${held ? "unconfirmed" : "prepared"} stops before any registration or job calls`, async ({ page, baseURL }) => {
    if (baseURL !== "https://127.0.0.1:3443") throw new Error("Dedicated local HTTPS test server required");
    const origin = baseURL;
    const config = { ...publicConfig, origin };
    const actions: string[] = [];
    const unexpected: string[] = [];
    const assets: Record<string, number> = {};
    let pageErrors = 0;
    let failedAssets = 0;
    let capabilityObserved = false;
    page.on("pageerror", () => { pageErrors++; });
    page.on("response", response => {
      const url = new URL(response.url());
      if (url.origin === origin && url.pathname.startsWith("/_next/")) {
        const resource = response.request().resourceType();
        const key = `${resource === "script" || resource === "stylesheet" ? resource : "asset"}:${response.status()}`;
        assets[key] = (assets[key] ?? 0) + 1;
      }
    });
    page.on("requestfailed", request => {
      const url = new URL(request.url());
      if (url.origin === origin && url.pathname.startsWith("/_next/")) failedAssets++;
    });
    try {
      // Only genuine native Next loopback HTTPS serves pages/assets. Do not
      // intercept Next's own dev HMR; block all other WebSocket authorities.
      const devSocketOrigin = origin.replace("https:", "wss:");
      await page.routeWebSocket(url => url.origin !== devSocketOrigin || !url.pathname.startsWith("/_next/"), async socket => {
        unexpected.push("unexpected websocket"); await socket.close();
      });
      await page.route("**/*", async route => {
        const request = route.request();
        const address = new URL(request.url());
        if (address.origin !== origin) { unexpected.push("foreign request"); await route.abort(); return; }
        if (address.pathname === "/api/onboarding/google") {
          if (request.method() === "GET") {
            await route.fulfill({ json: { available: true, config } }); return;
          }
          if (request.method() !== "POST") { unexpected.push("unexpected Google method"); await route.abort(); return; }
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
          unexpected.push("unexpected Google action"); await route.abort(); return;
        }
        if (address.pathname === "/api" || address.pathname.startsWith("/api/") || !["GET", "HEAD"].includes(request.method())) {
          unexpected.push("unmocked API or mutation"); await route.abort(); return;
        }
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
      const capability = page.waitForResponse(response => response.url() === `${origin}/api/onboarding/google` && response.request().method() === "GET", { timeout: 15000 });
      await page.goto("/clients/new");
      const observed = await capability;
      capabilityObserved = true;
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
    } catch (error) {
      // Fixed, privacy-safe diagnostics only; never raw page errors, URLs,
      // request payloads, or OAuth values in a public CI log.
      console.error("Local HTTPS fixture diagnostics", JSON.stringify({ capabilityObserved, assets, failedAssets, pageErrors,
        mockedActionCount: actions.length, unexpectedCount: unexpected.length }));
      throw error;
    }
  });
}
