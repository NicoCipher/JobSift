import assert from "node:assert/strict";
import { test } from "@playwright/test";
import {
  currentSheetInspection, matchesOnboardingReceipt, readSheetInspection, sheetMappingReady, uniqueSheetHeaders, validSheetLink,
} from "../lib/onboarding-sheet";

const target = { url: "https://docs.google.com/spreadsheets/d/fixture/edit#gid=0", tab: "Jobs" };
const receipt = {
  tabs: ["Jobs", "Archive"],
  selected_tab: "Jobs",
  headers: ["Role", "Company", "URL", "Description"],
  proposed_mapping: { "Job Title": "Role", "Company Name": "Company", "Job Link": "URL" },
  missing_required_fields: [],
};

test("only exact Google Sheet links enter the existing inspect path", () => {
  assert.ok(validSheetLink(target.url));
  assert.ok(validSheetLink("https://drive.google.com/open?id=fixture"));
  for (const value of ["", "http://docs.google.com/spreadsheets/d/fixture", "https://docs.google.com.evil.invalid/spreadsheets/d/fixture",
    "https://owner@docs.google.com/spreadsheets/d/fixture", "https://docs.google.com:8443/spreadsheets/d/fixture",
    "https://docs.google.com/document/d/fixture", "https://docs.google.com/spreadsheets/d/%2F"]) assert.equal(validSheetLink(value), false);
});

test("an inspected mapping is bound to the selected Sheet and tab", () => {
  const observed = readSheetInspection(receipt, target);
  assert.ok(observed);
  assert.ok(sheetMappingReady(currentSheetInspection(observed, target), observed.proposed_mapping));
  assert.equal(currentSheetInspection(observed, { ...target, url: "https://docs.google.com/spreadsheets/d/new/edit" }), null);
  assert.equal(currentSheetInspection(observed, { ...target, tab: "Archive" }), null);
  assert.equal(readSheetInspection({ ...receipt, selected_tab: "Archive" }, target), null);
  assert.equal(readSheetInspection({ ...receipt, tabs: ["Jobs", "Jobs"] }, target), null);
});

test("recognizable required mappings need no manual selection, ambiguous headers fail closed", () => {
  const observed = readSheetInspection(receipt, target)!;
  assert.ok(sheetMappingReady(observed, observed.proposed_mapping));
  assert.ok(sheetMappingReady(observed, { ...observed.proposed_mapping, "Job Description": "Description" }));
  assert.equal(sheetMappingReady(observed, { ...observed.proposed_mapping, "Job Description": "" }), false);
  assert.equal(sheetMappingReady(observed, { ...observed.proposed_mapping, "Job Description": "Role" }), false);
  assert.equal(sheetMappingReady(observed, { ...observed.proposed_mapping, arbitrary: "Description" }), false);
  const ambiguous = readSheetInspection({ ...receipt, headers: ["Role", "Role", "Company", "URL"] }, target)!;
  assert.deepEqual(uniqueSheetHeaders(ambiguous.headers), ["Company", "URL"]);
  assert.equal(sheetMappingReady(ambiguous, ambiguous.proposed_mapping), false);
  const empty = readSheetInspection({ ...receipt, headers: [], proposed_mapping: {} }, target)!;
  assert.equal(sheetMappingReady(empty, empty.proposed_mapping), false);
});


test("an unrelated operation or stale request cannot supply a ready receipt", () => {
  const value = { operation: "inspect_sheet", request_id: "one", control_request_id: "control" };
  assert.ok(matchesOnboardingReceipt(value, "inspect_sheet", "one", "control"));
  assert.equal(matchesOnboardingReceipt(value, "inspect_sheet", "two", "control"), false);
  assert.equal(matchesOnboardingReceipt(value, "create_client", "one", "control"), false);
  assert.equal(matchesOnboardingReceipt(value, "inspect_sheet", "one", "other"), false);
  assert.equal(matchesOnboardingReceipt(undefined, "inspect_sheet", "one", "control"), false);
});
