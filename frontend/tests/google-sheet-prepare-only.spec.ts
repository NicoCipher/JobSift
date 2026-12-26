import { expect, test } from "@playwright/test";

const origin = "https://sheet-setup.fixture.invalid";
const fixtureId = "synthetic_sheet";
const mime = "application/vnd.google-apps.spreadsheet";
const config = { enabled: true, origin, clientId: "fixture.apps.googleusercontent.com",
  pickerApiKey: "synthetic_browser_key_only", projectNumber: "123456",
  serviceAccountEmail: "fixture@project.iam.gserviceaccount.com" };

for (const held of [false, true]) {
  test(`Google Sheet ${held ? "unconfirmed" : "prepared"} stops before any registration or job calls`, async ({ page, baseURL }) => {
    if (!baseURL) throw new Error("Local test server required");
    const actions: string[] = [];
    const unexpected: string[] = [];
    // Keep the test at an HTTPS browser origin while serving only local app
    // assets through intercepted requests. No Google scripts or API calls.
    await page.routeWebSocket("wss://sheet-setup.fixture.invalid/**", socket => socket.close());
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
      if (address.pathname.startsWith("/api/")) { unexpected.push(`${request.method()} ${address.pathname}`); await route.abort(); return; }
      const local = new URL(address.pathname + address.search, baseURL);
      const response = await route.fetch({ url: local.href, maxRedirects: 0 });
      await route.fulfill({ response });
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
    await page.goto(`${origin}/clients/new`);
    await page.getByLabel("Client name").fill("Synthetic setup");
    await page.getByLabel("Google Sheet URL").fill(`https://docs.google.com/spreadsheets/d/${fixtureId}/edit`);
    await page.getByRole("button", { name: "Connect this Sheet" }).click();
    await page.getByRole("button", { name: "Continue with Google" }).click();
    await expect(page.getByRole("heading", { name: held ? "Sheet preparation needs confirmation" : "Sheet prepared", exact: true })).toBeVisible();
    await expect(page.getByText(/Registration and delivery are paused/)).toBeVisible();
    await expect(page.getByRole("button", { name: /Inspect Sheet|Check existing access|Create client|Check backend|Continue|Connect this Sheet/ })).toHaveCount(0);
    expect(actions).toEqual(["start", "exchange", "inspect", "prepare"]);
    expect(unexpected).toEqual([]);
  });
}
