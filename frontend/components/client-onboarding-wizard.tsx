"use client";

import { onboardingCountryCodes } from "../lib/onboarding-countries";
import {
  currentSheetInspection, matchesOnboardingReceipt, readSheetInspection, sheetMappingFields, sheetMappingReady, uniqueSheetHeaders,
  validSheetLink, type SheetInspection,
} from "../lib/onboarding-sheet";

import { chooseExactSpreadsheet, googlePickerFileId, loadGooglePicker, requestGoogleCode, type GooglePickerConfig, type GooglePickerSdk } from "../lib/google-picker-client";
import { exchangeGoogleSetup, findGoogleSetupTab, getGoogleSetupConfig, prepareGoogleSetup, startGoogleSetup, type GooglePreparationWitness } from "../lib/google-sheet-setup-client";
import Link from "next/link";
import { OperatorNotice } from "@/components/operator-notice";
import { UiIcon } from "@/components/ui-icon";
import { readOperatorJson } from "@/lib/operator-response";
import { FormEvent, useEffect, useMemo, useRef, useState } from "react";

const GOOGLE_CONSENT_WINDOW_MS = 5 * 60 * 1000;

type CreatedClient = {
  client_name: string;
  destination_name: string;
  delivery_mode: string;
  daily_limit: number | null;
  sheet_status: string;
  brief_revision: number | null;
};

type PendingAction = {
  control_request_id: string;
  request_id?: string;
};

type WorkerHealth = {
  database_status: string;
  google_auth_status: string;
  checked_at: string;
};


function splitTerms(value: string) {
  return value
    .split(/[\n,]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function validTimeZone(value: string) {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: value.trim() }).format(
      new Date(0),
    );
    return Boolean(value.trim());
  } catch {
    return false;
  }
}

async function readJson(response: Response) {
  return readOperatorJson(response, "JobSift onboarding request failed.");
}
function validRequestId(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
      value,
    )
  );
}

export function ClientOnboardingWizard() {
  const [step, setStep] = useState(1);
  const [clientName, setClientName] = useState("");
  const [roles, setRoles] = useState("");
  const [country, setCountry] = useState("US");
  const [workModes, setWorkModes] = useState<string[]>(["remote"]);
  const [exclusions, setExclusions] = useState("");
  const [preferred, setPreferred] = useState("");
  const [freshness, setFreshness] = useState("72");
  const [dailyLimit, setDailyLimit] = useState("100");
  const [deliveryMode, setDeliveryMode] = useState<"review" | "auto">("review");
  const [timezone, setTimezone] = useState("America/New_York");
  const [sheetUrl, setSheetUrl] = useState("");
  const [sheetTab, setSheetTab] = useState("Jobs");
  const [inspection, setInspection] = useState<SheetInspection | null>(null);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [mappingExpanded, setMappingExpanded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [traceId, setTraceId] = useState("");
  const [operationWarning, setOperationWarning] = useState("");
  const [healthState, setHealthState] = useState<"unchecked" | "checking" | "ready" | "attention">("unchecked");
  const [healthMessage, setHealthMessage] = useState("");
  const [created, setCreated] = useState<CreatedClient | null>(null);
  const pollTimer = useRef<number | null>(null);
  const sheetVersion = useRef(0);
  const [googleConfig, setGoogleConfig] = useState<GooglePickerConfig | null>(null);
  const [googleReady, setGoogleReady] = useState(false);
  const [googleNote, setGoogleNote] = useState("");
  const [googlePrepared, setGooglePrepared] = useState<{ state: "prepared"; initialized: boolean } | { state: "unconfirmed" } | null>(null);
  const googlePreparation = useRef<GooglePreparationWitness | null>(null);
  const googleStart = useRef<{ state: string; config: GooglePickerConfig; sdk: GooglePickerSdk; target: { url: string; tab: string; clientName: string }; version: number; expires: number } | null>(null);
  useEffect(() => {
    let active = true;
    void getGoogleSetupConfig(window.location.origin).then((config) => { if (active) setGoogleConfig(config); });
    return () => { active = false; googleStart.current = null; googlePreparation.current = null; sheetVersion.current = sheetVersion.current + 1; };
  }, []);

  const roleTitles = useMemo(() => splitTerms(roles), [roles]);
  const excludedTerms = useMemo(() => splitTerms(exclusions), [exclusions]);
  const preferredTerms = useMemo(() => splitTerms(preferred), [preferred]);
  const timezoneValid = validTimeZone(timezone);
  const countryCodes = onboardingCountryCodes(country.split(","));

  const inspectedSheet = currentSheetInspection(inspection, { url: sheetUrl, tab: sheetTab });
  const requiredMapped = sheetMappingReady(inspectedSheet, mapping);
  const showMapping = !requiredMapped || mappingExpanded;

  const canContinue =
    (step === 1 && clientName.trim().length > 0 && requiredMapped) ||
    (step === 2 &&
      roleTitles.length > 0 &&
      countryCodes !== null &&
      workModes.length > 0) ||
    (step === 3 &&
      Number.isInteger(Number(dailyLimit)) &&
      Number(dailyLimit) >= 1 &&
      Number(dailyLimit) <= 2000 &&
      timezoneValid);

  const canCreate =
    clientName.trim().length > 0 &&
    roleTitles.length > 0 &&
    countryCodes !== null &&
    workModes.length > 0 &&
    Number.isInteger(Number(dailyLimit)) &&
    Number(dailyLimit) >= 1 &&
    Number(dailyLimit) <= 2000 &&
    timezoneValid &&
    requiredMapped;

  function toggleMode(mode: string) {
    setWorkModes((current) =>
      current.includes(mode)
        ? current.filter((value) => value !== mode)
        : [...current, mode],
    );
  }

  async function pollAction(
    controlRequestId: string,
    requestId: string,
    operation: string,
    onReady: (value: Record<string, unknown>) => void,
    onFailure?: (message: string) => void,
    attempt = 0,
  ) {
    try {
      const response = await fetch(
        "/api/onboarding?control_request_id=" +
          encodeURIComponent(controlRequestId),
        { cache: "no-store" },
      );
      const body = (await readJson(response)) as {
        data?: {
          state?: unknown;
          result?: unknown;
          message?: unknown;
          workflow_warning?: unknown;
          request_id?: unknown;
          control_request_id?: unknown;
          operation?: unknown;
        };
        meta?: { trace_id?: unknown };
      };
      if (validRequestId(body.meta?.trace_id)) setTraceId(body.meta.trace_id);
      const state = typeof body.data?.state === "string" ? body.data.state : "";
      if (state === "ready" && body.data?.result && typeof body.data.result === "object") {
        if (!matchesOnboardingReceipt(body.data, operation, requestId, controlRequestId)) {
          const failure = "JobSift returned a different request. Check the operation reference before retrying.";
          setBusy(false);
          setMessage(failure);
          onFailure?.(failure);
          return;
        }
        setBusy(false);
        setMessage("");
        setOperationWarning(
          body.data.workflow_warning === "post_operation_workflow_step_failed"
            ? "The operation completed, but a later workflow step failed. Do not repeat it; use this reference while status is recovered."
            : "",
        );
        onReady(body.data.result as Record<string, unknown>);
        return;
      }
      if (state === "failed") {
        const failure = typeof body.data?.message === "string"
          ? body.data.message
          : "JobSift could not complete this step.";
        setBusy(false);
        setMessage(failure);
        onFailure?.(failure);
        return;
      }
      if (attempt >= 60) {
        const failure = "This action did not finish. Check its reference before retrying.";
        setBusy(false);
        setMessage(failure);
        onFailure?.(failure);
        return;
      }
      const delay = attempt < 8 ? 1500 : 5000;
      pollTimer.current = window.setTimeout(
        () => void pollAction(controlRequestId, requestId, operation, onReady, onFailure, attempt + 1),
        delay,
      );
    } catch (error) {
      const failure = error instanceof Error ? error.message : "Could not read onboarding status.";
      setBusy(false);
      setMessage(failure);
      onFailure?.(failure);
    }
  }

  async function dispatch(
    operation: "health_check" | "inspect_sheet" | "create_client",
    payload: Record<string, unknown>,
    onReady: (value: Record<string, unknown>) => void,
    onFailure?: (message: string) => void,
  ) {
    setBusy(true);
    setMessage("");
    setTraceId("");
    setOperationWarning("");
    try {
      const response = await fetch("/api/onboarding", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ operation, payload }),
      });
      const raw = await response.json().catch(() => null) as {
        data?: PendingAction;
        error?: { message?: unknown };
        meta?: { trace_id?: unknown };
      } | null;
      if (validRequestId(raw?.meta?.trace_id)) setTraceId(raw.meta.trace_id);
      if (!response.ok || !raw) {
        throw new Error(
          typeof raw?.error?.message === "string"
            ? raw.error.message
            : "JobSift could not start this action.",
        );
      }
      const controlRequestId = raw.data?.control_request_id;
      const requestId = raw.data?.request_id;
      if (!validRequestId(controlRequestId) || !validRequestId(requestId)) {
        throw new Error("JobSift could not correlate this action.");
      }
      setTraceId(controlRequestId);
      await pollAction(controlRequestId, requestId, operation, onReady, onFailure);
    } catch (error) {
      const failure = error instanceof Error ? error.message : "Could not start onboarding.";
      setBusy(false);
      setMessage(failure);
      onFailure?.(failure);
    }
  }

  async function checkBackend() {
    setMessage("");
    setTraceId("");
    setOperationWarning("");
    setHealthState("checking");
    setHealthMessage("Checking the backend launch path…");
    try {
      const response = await fetch("/api/onboarding/health", { cache: "no-store" });
      const body = (await readJson(response)) as {
        data?: { ready?: unknown; summary?: unknown };
        meta?: { trace_id?: unknown };
      };
      if (validRequestId(body.meta?.trace_id)) setTraceId(body.meta.trace_id);
      if (body.data?.ready !== true) {
        const failure = typeof body.data?.summary === "string"
          ? body.data.summary
          : "Backend preflight needs attention.";
        setHealthState("attention");
        setHealthMessage(failure);
        return;
      }
      setHealthMessage("Launch preflight passed. Verifying database and Google authentication…");
      await dispatch(
        "health_check",
        {},
        (value) => {
          const result = value as unknown as WorkerHealth;
          const healthy =
            result.database_status === "connected" &&
            result.google_auth_status === "authenticated";
          setHealthState(healthy ? "ready" : "attention");
          setHealthMessage(
            healthy
              ? "Backend verified: database and Google authentication are working."
              : "The worker returned an incomplete health result.",
          );
        },
        (failure) => {
          setHealthState("attention");
          setHealthMessage(failure);
        },
      );
    } catch (error) {
      const failure = error instanceof Error ? error.message : "Backend check could not be completed.";
      setHealthState("attention");
      setHealthMessage(failure);
    }
  }

  function clearSheetEvidence() {
    sheetVersion.current = sheetVersion.current + 1;
    googleStart.current = null;
    googlePreparation.current = null;
    setGoogleReady(false);
    setGoogleNote("");
    setInspection(null);
    setMapping({});
    setMappingExpanded(false);
  }

  async function inspectTarget(target: { url: string; tab: string }, version: number) {
    await dispatch(
      "inspect_sheet",
      { sheet_url: target.url, tab: target.tab },
      (value) => {
        if (version !== sheetVersion.current) return;
        const inspected = readSheetInspection(value, target);
        if (!inspected) {
          setMessage("The Sheet check did not confirm the selected tab. Check it again before continuing.");
          return;
        }
        setInspection(inspected);
        setMapping(inspected.proposed_mapping);
      },
    );
  }

  async function inspectSheet(event: FormEvent) {
    event.preventDefault();
    if (!validSheetLink(sheetUrl) || !sheetTab.trim()) {
      setMessage("Paste a valid Google Sheet link and enter the tab name.");
      return;
    }
    clearSheetEvidence();
    await inspectTarget({ url: sheetUrl.trim(), tab: sheetTab.trim() }, sheetVersion.current);
  }

  async function prepareGoogleConsent(eventTime: number) {
    if (!googleConfig || !clientName.trim() || !googlePickerFileId(sheetUrl) || !sheetTab.trim() || busy || !Number.isFinite(eventTime) || eventTime < 0) return;
    clearSheetEvidence();
    const version = sheetVersion.current;
    const target = { url: sheetUrl.trim(), tab: sheetTab.trim(), clientName: clientName.trim() };
    // Both form submissions carry the browser event clock; the server independently enforces signed state expiry.
    const expires = eventTime + GOOGLE_CONSENT_WINDOW_MS;
    setBusy(true);
    setMessage("");
    try {
      const [state, sdk] = await Promise.all([startGoogleSetup(target.url, googleConfig, fetch, target.clientName), loadGooglePicker()]);
      if (sheetVersion.current !== version) return;
      googleStart.current = { state, config: googleConfig, sdk, target, version, expires };
      setGoogleReady(true);
      setGoogleNote("Continue with Google and select the exact Sheet you pasted.");
    } catch {
      if (sheetVersion.current === version) setMessage("Google connection could not be prepared. No delivery has been registered.");
    } finally { if (sheetVersion.current === version) setBusy(false); }
  }

  async function connectGoogleSheet(eventTime: number) {
    const pending = googleStart.current;
    if (!pending || busy) return;
    googleStart.current = null;
    setGoogleReady(false);
    const { config, sdk, target, version } = pending;
    const id = googlePickerFileId(target.url);
    if (!id || target.clientName !== clientName.trim() || version !== sheetVersion.current || !Number.isFinite(eventTime) ||
        eventTime < pending.expires - GOOGLE_CONSENT_WINDOW_MS || pending.expires <= eventTime) {
      setMessage("Google access expired. Start the connection again.");
      return;
    }
    setBusy(true);
    setMessage("");
    setGoogleNote("Waiting for your Google consent…");
    let preparationAttempted = false;
    try {
      // The code popup must be opened directly from this button gesture.
      const code = await requestGoogleCode(sdk, config, pending.state);
      if (version !== sheetVersion.current) return;
      if (!code) { setGoogleNote("Google connection cancelled or unavailable. No delivery was registered."); return; }
      // The temporary access token lives only in this function's closure, never React state or storage.
      const session = await exchangeGoogleSetup(pending.state, code);
      if (version !== sheetVersion.current) return;
      const selection = await chooseExactSpreadsheet(sdk, config, session.access_token, id);
      if (version !== sheetVersion.current) return;
      if (selection !== "selected") {
        setGoogleNote(selection === "wrong_file" ? "Select the exact spreadsheet you pasted. No writer access was granted by JobSift." : "Google selection cancelled or unavailable. No writer access was granted by JobSift.");
        return;
      }
      const sheetId = await findGoogleSetupTab(session, id, target.tab);
      if (version !== sheetVersion.current) return;
      setGoogleNote("Checking existing rows and preparing the selected tab…");
      preparationAttempted = true;
      const result = await prepareGoogleSetup(session, id, sheetId, target.tab);
      if (version !== sheetVersion.current) return;
      // Google preparation is intentionally independent of registration. Do not
      // dispatch legacy inspect/provisioning or any database-dependent action.
      // Keep the opaque owner-bound witness in page memory only. It is not
      // a registration grant and is deliberately not dispatched.
      googlePreparation.current = result.preparation ?? null;
      setGooglePrepared({ state: "prepared", initialized: result.initialized });
    } catch {
      if (version === sheetVersion.current) {
        if (preparationAttempted) setGooglePrepared({ state: "unconfirmed" });
        else setMessage("Google setup could not be confirmed. No delivery has been registered.");
      }
    } finally { if (version === sheetVersion.current) setBusy(false); }
  }

  async function createClient() {
    if (!canCreate || !inspectedSheet) return;
    await dispatch(
      "create_client",
      {
        client_name: clientName.trim(),
        criteria: {
          role_titles: roleTitles,
          ...(countryCodes?.length === 1
            ? { country: countryCodes[0] }
            : { countries: countryCodes }),
          work_modes: workModes,
          exclusions: excludedTerms,
          preferred_terms: preferredTerms,
          freshness_hours: Number(freshness),
        },
        daily_limit: Number(dailyLimit),
        delivery_mode: deliveryMode,
        timezone,
        sheet: {
          url: sheetUrl.trim(),
          tab: sheetTab.trim(),
          column_mapping: mapping,
        },
      },
      (value) => {
        if (value.sheet_status !== "ready" || typeof value.client_name !== "string" ||
            value.client_name !== clientName.trim()) {
          setMessage("Client setup was not confirmed. Check its operation reference before retrying.");
          return;
        }
        setCreated(value as unknown as CreatedClient);
      },
    );
  }

  if (googlePrepared) {
    const confirmed = googlePrepared.state === "prepared";
    return (
      <section className="section-block onboarding-complete" aria-live="polite">
        {confirmed ? <div className="completion-mark" aria-hidden="true">✓</div> : null}
        <h2>{confirmed ? "Sheet prepared" : "Sheet preparation needs confirmation"}</h2>
        {confirmed ? <p>{googlePrepared.initialized ? "Writer access verified and standard headers prepared." : "Writer access verified; existing rows retained."}</p>
          : <p>Google may already have granted writer access or added headers. Check the original spreadsheet and its sharing permissions. Do not repeat setup until the outcome is confirmed.</p>}
        <p>Registration and delivery are paused. No client was registered, no jobs were sent, and no registration check was started.</p>
        <p className="metadata">You can close this page. JobSift will need a separately authorized registration step before using this Sheet.</p>
      </section>
    );
  }

  if (created) {
    return (
      <section className="section-block onboarding-complete">
        <div className="completion-mark" aria-hidden="true">✓</div>
        <h2>{created.client_name} is ready</h2>
        <p>
          The Sheet registration was verified. No jobs were sent during setup.
          Future {created.delivery_mode === "auto" ? "automatic" : "review"} deliveries still require backend safety checks.
        </p>
        <div className="onboarding-summary">
          <div><span>Daily limit</span><strong>{created.daily_limit ?? "—"}</strong></div>
          <div><span>Sheet</span><strong>{created.sheet_status === "ready" ? "Connected" : "Needs attention"}</strong></div>
          <div><span>Criteria revision</span><strong>{created.brief_revision ?? "—"}</strong></div>
        </div>
        {traceId ? <p className="metadata">Operation reference: <code>{traceId}</code></p> : null}
        {operationWarning ? <p className="metadata">{operationWarning}</p> : null}
        <div className="onboarding-actions">
          <Link href="/clients" className="client-primary-action"><UiIcon name="sheet" size={17}/> View sheets</Link>
        </div>
      </section>
    );
  }

  return (
    <div className="onboarding-wizard" aria-busy={busy}>
      <section className="section-block onboarding-head">
        <div>
          <p className="eyebrow">Add client · Step {step} of 4</p>
          <h2>
            {step === 1
              ? "Connect a Google Sheet"
              : step === 2
                ? "What jobs should JobSift find?"
                : step === 3
                  ? "How should jobs be delivered?"
                  : "Confirm this client"}
          </h2>
        </div>
        <Link href="/clients" className="operator-text-link"><UiIcon name="arrow-left" size={16}/> Cancel setup</Link>
      </section>

      <div className="backend-health-check" aria-live="polite">
        <button
          type="button"
          className="secondary-action"
          disabled={busy || healthState === "checking"}
          onClick={() => void checkBackend()}
        >
          {healthState === "checking" ? "Checking backend…" : "Check backend"}
        </button>
        <span>
          {healthMessage ||
            (healthState === "ready"
              ? "Backend verified."
              : "Check the backend before entering client details.")}
        </span>
      </div>

      <ol className="onboarding-steps" aria-label="Client setup progress">
        {["Client & Sheet", "Criteria", "Delivery", "Confirm"].map((label, index) => (
          <li
            key={label}
            className={index + 1 === step ? "current" : index + 1 < step ? "done" : ""}
          >
            <span>{index + 1}</span>{label}
          </li>
        ))}
      </ol>

      {message ? <OperatorNotice tone="error" title="Please check this step"><p>{message}</p></OperatorNotice> : null}
      {traceId ? <p className="metadata">Operation reference: <code>{traceId}</code></p> : null}
      {operationWarning ? <p className="metadata">{operationWarning}</p> : null}

      {step === 1 ? (
        <section className="section-block onboarding-panel">
          <label>
            Client name
            <input
              autoFocus
              value={clientName}
              disabled={busy}
              onChange={(event) => { clearSheetEvidence(); setClientName(event.target.value); }}
              placeholder="Example: Acme Software Search"
              maxLength={120}
            />
          </label>
          <p className="metadata">Use the name you recognize. JobSift generates internal IDs itself.</p>
          {googleConfig ? <div className="sheet-inspection">
            <p>Google may also authorize files you previously connected to JobSift. JobSift uses temporary access in memory and acts only on the exact spreadsheet you paste and select. All writes happen on the server: JobSift checks existing links, grants writer access, adds a nonsecret setup marker to prevent duplicate setup, and adds standard headers only when the selected tab is empty. Existing rows are not overwritten; a conflicting edit stops setup. JobSift’s delivery account receives edit access to the entire spreadsheet and keeps it after the temporary access token expires; JobSift writes only to the selected tab. Use a dedicated file if other tabs are private.</p>
            {googleConfig.headerVersion === "v2" ? <p className="metadata">New empty tabs also include Delivered On and automatic day highlighting. Existing tabs keep their layout.</p> : null}
            <p className="metadata">Writer account: {googleConfig.serviceAccountEmail}</p>
          </div> : null}
          <form className="sheet-inspect-form" onSubmit={(event) => {
            if (!googleConfig) return void inspectSheet(event);
            event.preventDefault();
            void (googleReady ? connectGoogleSheet(event.timeStamp) : prepareGoogleConsent(event.timeStamp));
          }}>
            <label>
              Google Sheet URL
              <input
                type="url"
                disabled={busy}
                value={sheetUrl}
                onChange={(event) => {
                  clearSheetEvidence();
                  setSheetUrl(event.target.value);
                }}
                placeholder="https://docs.google.com/spreadsheets/d/..."
              />
            </label>
            <label>
              Tab
              <input
                disabled={busy}
                value={sheetTab}
                onChange={(event) => {
                  clearSheetEvidence();
                  setSheetTab(event.target.value);
                }}
                placeholder="Jobs"
              />
            </label>
            <button type="submit" disabled={busy || Boolean(googleConfig && (!clientName.trim() || !googlePickerFileId(sheetUrl) || !sheetTab.trim()))}>
              {busy ? "Checking Sheet…" : googleConfig ? googleReady ? "Continue with Google" : "Connect this Sheet" : "Inspect Sheet"}
            </button>
          </form>
          {googleConfig ? <div>
            <p className="metadata" role="status">{googleNote || (sheetUrl.trim() && !googlePickerFileId(sheetUrl) ? "Use the spreadsheet link from docs.google.com to connect through Google." : "You will choose the exact spreadsheet and grant access in Google. Delivery registration is a separate check.")}</p>
            <button type="button" className="secondary-action" disabled={busy} onClick={() => {
              if (!validSheetLink(sheetUrl) || !sheetTab.trim()) { setMessage("Paste a valid Google Sheet link and enter the tab name."); return; }
              clearSheetEvidence();
              void inspectTarget({ url: sheetUrl.trim(), tab: sheetTab.trim() }, sheetVersion.current);
            }}>Check existing access</button>
          </div> : <p className="metadata" role="status">
            Automatic Google consent and sharing are not configured yet. If JobSift already has
            access, this check verifies the existing Sheet. It does not create permissions or change rows.
          </p>}

          {inspectedSheet ? (
            <div className="sheet-inspection">
              <div className="control-ready">Sheet tab found · {inspectedSheet.headers.length} headers</div>
              <div className="header-chips" aria-label="Detected Sheet headers">
                {uniqueSheetHeaders(inspectedSheet.headers).map((header) => <span key={header}>{header}</span>)}
              </div>
              {requiredMapped ? <p className="metadata">Required columns recognized. You can continue without changing them.</p> : null}
              {requiredMapped ? <button type="button" className="secondary-action" disabled={busy}
                aria-expanded={showMapping} onClick={() => setMappingExpanded((current) => !current)}>
                {showMapping ? "Hide column mapping" : "Customize columns"}
              </button> : null}
              {showMapping ? <div>
                <p className="metadata">Check the title, company, and application link columns.</p>
                <div className="mapping-grid">
                {sheetMappingFields.map((field) => (
                  <label key={field.key}>
                    {field.label}{field.required ? " *" : ""}
                    <select
                      disabled={busy}
                      value={mapping[field.key] ?? ""}
                      onChange={(event) => {
                        const value = event.target.value;
                        setMapping((current) => {
                          const updated = { ...current };
                          if (value) updated[field.key] = value;
                          else delete updated[field.key];
                          return updated;
                        });
                      }}
                    >
                      <option value="">Not mapped</option>
                      {uniqueSheetHeaders(inspectedSheet.headers).map((header) => (
                        <option key={header} value={header}>{header}</option>
                      ))}
                    </select>
                  </label>
                ))}
              </div>
              </div> : null}
              {!requiredMapped ? (
                <div className="notice">JobSift needs three different, unambiguous columns for job title, company, and application link. No headers or rows were changed.</div>
              ) : null}
            </div>
          ) : null}
        </section>
      ) : null}

      {step === 2 ? (
        <section className="section-block onboarding-panel">
          <label>
            Role titles
            <textarea
              value={roles}
              onChange={(event) => setRoles(event.target.value)}
              placeholder={"Software Engineer\nBackend Developer"}
              rows={4}
            />
            <span className="metadata">One per line or separated by commas.</span>
          </label>

          <div className="onboarding-two-col">
            <label>
              Target countries
              <input
                value={country}
                onChange={(event) => setCountry(event.target.value.toUpperCase())}
                maxLength={256}
                aria-describedby="country-help"
                aria-invalid={countryCodes === null}
              />
              <span id="country-help" className="metadata">Enter two-letter country codes separated by commas, e.g. PL, DE.</span>
            </label>
            <label>
              Freshness
              <select value={freshness} onChange={(event) => setFreshness(event.target.value)}>
                <option value="6">Last 6 hours</option>
                <option value="12">Last 12 hours</option>
                <option value="24">Last 24 hours</option>
                <option value="72">Last 72 hours</option>
              </select>
            </label>
          </div>

          <fieldset>
            <legend>Work mode</legend>
            <div className="choice-row">
              {[
                ["remote", "Remote"],
                ["hybrid", "Hybrid"],
                ["onsite", "On-site"],
              ].map(([value, label]) => (
                <label className="check-choice" key={value}>
                  <input
                    type="checkbox"
                    checked={workModes.includes(value)}
                    onChange={() => toggleMode(value)}
                  />
                  {label}
                </label>
              ))}
            </div>
          </fieldset>

          <label>
            Exclude
            <textarea
              value={exclusions}
              onChange={(event) => setExclusions(event.target.value)}
              placeholder="Senior Director, clearance required"
              rows={3}
            />
            <span className="metadata">Words or phrases that should count against a match.</span>
          </label>
          <label>
            Preferred terms <span className="metadata">(optional)</span>
            <textarea
              value={preferred}
              onChange={(event) => setPreferred(event.target.value)}
              placeholder="Python, backend, distributed systems"
              rows={3}
            />
          </label>
        </section>
      ) : null}

      {step === 3 ? (
        <section className="section-block onboarding-panel">
          <label>
            Daily limit
            <input
              type="number"
              min={1}
              max={2000}
              value={dailyLimit}
              onChange={(event) => setDailyLimit(event.target.value)}
            />
          </label>
          <label>
            Daily reset timezone
            <input
              value={timezone}
              onChange={(event) => setTimezone(event.target.value)}
              list="jobsift-timezones"
              placeholder="America/New_York"
              spellCheck={false}
            />
            <datalist id="jobsift-timezones">
              <option value="America/New_York" />
              <option value="America/Chicago" />
              <option value="America/Denver" />
              <option value="America/Los_Angeles" />
              <option value="America/Toronto" />
              <option value="America/Sao_Paulo" />
              <option value="Europe/London" />
              <option value="Europe/Paris" />
              <option value="Europe/Berlin" />
              <option value="Africa/Lagos" />
              <option value="Africa/Johannesburg" />
              <option value="Asia/Kolkata" />
              <option value="Asia/Singapore" />
              <option value="Asia/Tokyo" />
              <option value="Australia/Sydney" />
              <option value="UTC" />
            </datalist>
            <span className="metadata">
              Enter the client&apos;s IANA timezone. The daily sent limit resets at
              midnight there.
            </span>
            {!timezoneValid ? (
              <span className="error">Enter a valid IANA timezone, such as Asia/Kolkata.</span>
            ) : null}
          </label>
          <fieldset>
            <legend>Delivery mode</legend>
            <label className="radio-choice">
              <input
                type="radio"
                name="delivery-mode"
                checked={deliveryMode === "review"}
                onChange={() => setDeliveryMode("review")}
              />
              <span><strong>Review first</strong><small>You see the jobs before anything is sent.</small></span>
            </label>
            <label className="radio-choice">
              <input
                type="radio"
                name="delivery-mode"
                checked={deliveryMode === "auto"}
                onChange={() => setDeliveryMode("auto")}
              />
              <span><strong>Auto</strong><small>Eligible jobs can be sent automatically after backend safety checks.</small></span>
            </label>
          </fieldset>
        </section>
      ) : null}

      {step === 4 ? (
        <section className="section-block onboarding-panel">
          <div className="confirm-client">
            <div><span>Client</span><strong>{clientName}</strong></div>
            <div><span>Roles</span><strong>{roleTitles.join(", ")}</strong></div>
            <div><span>Market</span><strong>{countryCodes?.join(", ")} · {workModes.join(", ")}</strong></div>
            <div><span>Freshness</span><strong>Last {freshness} hours · undated jobs excluded</strong></div>
            <div><span>Delivery</span><strong>{deliveryMode === "review" ? "Review first" : "Auto"} · up to {dailyLimit}/day</strong></div>
            <div><span>Daily reset</span><strong>{timezone}</strong></div>
            <div><span>Sheet</span><strong>{sheetTab} · required columns mapped</strong></div>
          </div>
          <div className="notice">
            JobSift will still re-check freshness, quota, dedupe/history and Sheet state before every release.
          </div>
        </section>
      ) : null}

      <div className="onboarding-nav">
        <button
          type="button"
          className="secondary-action"
          disabled={busy || step === 1}
          onClick={() => {
            setMessage("");
            setStep((current) => Math.max(1, current - 1));
          }}
        >
          Back
        </button>
        {step < 4 ? (
          <button
            type="button"
            disabled={busy || !canContinue}
            onClick={() => {
              setMessage("");
              setStep((current) => Math.min(4, current + 1));
            }}
          >
            Continue
          </button>
        ) : (
          <button type="button" disabled={busy || !canCreate} onClick={() => void createClient()}>
            {busy ? "Creating client…" : "Create client"}
          </button>
        )}
      </div>
    </div>
  );
}
