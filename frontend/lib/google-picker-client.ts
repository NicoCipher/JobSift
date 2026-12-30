// Browser-only GIS / Picker adapter. No Google REST calls, persistent credentials,
// or write authority; the server must independently bind and validate all receipts.
export const DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file";
export const SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet";

export type GooglePickerConfig = {
  enabled: true;
  clientId: string;
  pickerApiKey: string;
  projectNumber: string;
  origin: string;
  serviceAccountEmail: string;
  headerVersion?: "v2";
};

type CodeClient = { requestCode(): void };
type CodeClientOptions = {
  client_id: string;
  scope: string;
  include_granted_scopes: false;
  ux_mode: "popup";
  state: string;
  callback: (response: unknown) => void;
  error_callback: () => void;
};
type PickerDialog = { setVisible(value: boolean): void; dispose?: () => void };
type PickerView = { setMimeTypes(value: string): PickerView; setMode(value: string): PickerView };
type PickerBuilder = {
  addView(view: PickerView): PickerBuilder;
  setOAuthToken(token: string): PickerBuilder;
  setDeveloperKey(key: string): PickerBuilder;
  setAppId(appId: string): PickerBuilder;
  setOrigin(origin: string): PickerBuilder;
  setSelectableMimeTypes(value: string): PickerBuilder;
  setMaxItems(value: number): PickerBuilder;
  setCallback(callback: (data: unknown) => void): PickerBuilder;
  build(): PickerDialog;
};
export type GooglePickerSdk = {
  accounts: { oauth2: { initCodeClient(options: CodeClientOptions): CodeClient } };
  picker: {
    DocsView: new (view: string) => PickerView;
    DocsViewMode: { LIST: string };
    ViewId: { SPREADSHEETS: string };
    Action: { PICKED: string; CANCEL: string; ERROR: string };
    PickerBuilder: new () => PickerBuilder;
  };
};
type BrowserSdk = Window & {
  google?: Partial<GooglePickerSdk>;
  gapi?: { load: (module: string, options: { callback: () => void; onerror: () => void; timeout: number; ontimeout: () => void }) => void };
};

function validOrigin(origin: string) {
  try { return new URL(origin).origin === origin; } catch { return false; }
}

// Mirrors the server's stricter Picker URL boundary; legacy inspect still accepts other supported links.
export function googlePickerFileId(value: string): string | null {
  try {
    const url = new URL(value.trim());
    const match = /^\/spreadsheets\/d\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\/(?:edit|view)?$/.exec(url.pathname);
    if (url.origin !== "https://docs.google.com" || url.username || url.password || !match) return null;
    const gids = [...url.searchParams.getAll("gid"), ...new URLSearchParams(url.hash.slice(1)).getAll("gid")];
    if (gids.some((gid) => !/^(0|[1-9][0-9]{0,9})$/.test(gid) || Number(gid) > 2147483647) || new Set(gids).size > 1) return null;
    return match[1];
  } catch { return null; }
}

export function readGooglePickerConfig(value: unknown, origin: string): GooglePickerConfig | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const v = value as Record<string, unknown>;
  const expected = ["enabled", "clientId", "pickerApiKey", "projectNumber", "origin", "serviceAccountEmail"];
  if (Object.hasOwn(v, "headerVersion")) expected.push("headerVersion");
  if ((Object.hasOwn(v, "headerVersion") && v.headerVersion !== "v2") ||
      Object.keys(v).length !== expected.length || expected.some((key) => !(key in v)) ||
      v.enabled !== true || v.origin !== origin || !/^https:\/\//.test(origin) || !validOrigin(origin) ||
      typeof v.clientId !== "string" || !/^[A-Za-z0-9.-]+\.apps\.googleusercontent\.com$/.test(v.clientId) ||
      typeof v.pickerApiKey !== "string" || !/^[A-Za-z0-9_-]{20,128}$/.test(v.pickerApiKey) ||
      typeof v.projectNumber !== "string" || !/^[1-9][0-9]{2,20}$/.test(v.projectNumber) ||
      typeof v.serviceAccountEmail !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}@[A-Za-z0-9.-]+\.gserviceaccount\.com$/.test(v.serviceAccountEmail)) return null;
  return v as GooglePickerConfig;
}

let loaded: Promise<GooglePickerSdk> | undefined;
function loadScript(src: string): Promise<void> {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    const timer = window.setTimeout(() => fail(), 15000);
    function fail() {
      window.clearTimeout(timer);
      script.remove();
      reject(new Error("Google connection could not be loaded."));
    }
    script.src = src;
    script.async = true;
    script.onload = () => { window.clearTimeout(timer); resolve(); };
    script.onerror = fail;
    document.head.append(script);
  });
}

// Call only after the owner-authorized same-origin config is verified.
export function loadGooglePicker(): Promise<GooglePickerSdk> {
  if (!loaded) {
    loaded = (async () => {
      const browser = window as BrowserSdk;
      await Promise.all([
        browser.google?.accounts?.oauth2 ? Promise.resolve() : loadScript("https://accounts.google.com/gsi/client"),
        browser.gapi ? Promise.resolve() : loadScript("https://apis.google.com/js/api.js"),
      ]);
      if (!browser.gapi) throw new Error("Google connection could not be loaded.");
      await new Promise<void>((resolve, reject) => {
        const hold = () => reject(new Error("Google Picker could not be loaded."));
        browser.gapi!.load("picker", { callback: resolve, onerror: hold, timeout: 15000, ontimeout: hold });
      });
      if (!browser.google?.accounts?.oauth2 || !browser.google?.picker) throw new Error("Google connection could not be loaded.");
      return browser.google as GooglePickerSdk;
    })().catch(() => { loaded = undefined; throw new Error("Google connection could not be loaded."); });
  }
  return loaded;
}

export function requestGoogleCode(sdk: GooglePickerSdk, config: GooglePickerConfig, state: string): Promise<string | null> {
  // This executor invokes requestCode synchronously, preserving the button's user gesture.
  return new Promise((resolve) => {
    let settled = false;
    const timer = globalThis.setTimeout(() => finish(null), 120000);
    const finish = (code: string | null) => { if (!settled) { settled = true; globalThis.clearTimeout(timer); resolve(code); } };
    try {
      const client = sdk.accounts.oauth2.initCodeClient({
        client_id: config.clientId,
        scope: DRIVE_FILE_SCOPE,
        include_granted_scopes: false,
        ux_mode: "popup",
        state,
        callback: (response) => {
          if (!response || typeof response !== "object" || Array.isArray(response)) return finish(null);
          const data = response as Record<string, unknown>;
          const scope = data.scope;
          // Popup state may be omitted by GIS; if supplied it must match. The server independently validates signed state and granted scope.
          if (data.error || (data.state !== undefined && data.state !== state) ||
              (scope !== undefined && scope !== DRIVE_FILE_SCOPE) || typeof data.code !== "string" || !data.code || data.code.length > 4096) return finish(null);
          finish(data.code);
        },
        error_callback: () => finish(null),
      });
      client.requestCode();
    } catch { finish(null); }
  });
}

export function chooseExactSpreadsheet(
  sdk: GooglePickerSdk, config: GooglePickerConfig, token: string, expectedId: string,
): Promise<"selected" | "cancelled" | "wrong_file" | "unavailable"> {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(expectedId) || !token) return Promise.resolve("unavailable");
  return new Promise((resolve) => {
    let settled = false;
    let dialog: PickerDialog | undefined;
    const timer = globalThis.setTimeout(() => finish("unavailable"), 120000);
    const finish = (value: "selected" | "cancelled" | "wrong_file" | "unavailable") => {
      if (settled) return;
      settled = true;
      globalThis.clearTimeout(timer);
      try { dialog?.setVisible(false); dialog?.dispose?.(); } catch { /* best-effort close */ }
      resolve(value);
    };
    try {
      const picker = sdk.picker;
      const view = new picker.DocsView(picker.ViewId.SPREADSHEETS).setMimeTypes(SPREADSHEET_MIME).setMode(picker.DocsViewMode.LIST);
      dialog = new picker.PickerBuilder()
        .addView(view).setOAuthToken(token).setDeveloperKey(config.pickerApiKey).setAppId(config.projectNumber)
        .setOrigin(config.origin).setSelectableMimeTypes(SPREADSHEET_MIME).setMaxItems(1)
        .setCallback((data) => {
          if (!data || typeof data !== "object" || Array.isArray(data)) return finish("unavailable");
          const result = data as Record<string, unknown>;
          if (result.action === picker.Action.CANCEL) return finish("cancelled");
          if (result.action === picker.Action.ERROR) return finish("unavailable");
          if (result.action !== picker.Action.PICKED) return;
          if (!Array.isArray(result.docs) || result.docs.length !== 1) return finish("wrong_file");
          const doc = result.docs[0];
          finish(doc && typeof doc === "object" && doc.id === expectedId && doc.mimeType === SPREADSHEET_MIME ? "selected" : "wrong_file");
        }).build();
      if (!settled) dialog.setVisible(true);
      else { dialog.setVisible(false); dialog.dispose?.(); }
    } catch { finish("unavailable"); }
  });
}
