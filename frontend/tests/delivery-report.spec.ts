import { expect, test } from "@playwright/test";
import { projectReceiptReport, summarizeReceiptReports } from "../lib/delivery-report";

const start = "2026-12-30T23:00:00Z";
const end = "2026-12-31T23:00:00Z";
const observed = "2026-12-31T22:59:00Z";
const evidence = { delivered_today: 3, receipt_confirmed_links: 2, receipt_report_complete: true,
  delivery_report_window_start: start, delivery_report_window_end: end };

test("receipt projection cannot claim an invented or unscoped quantity", () => {
  const receipt = projectReceiptReport(evidence)!;
  expect(receipt.confirmedLinks).toBe(2);
  expect(projectReceiptReport({...evidence,receipt_confirmed_links:4})).toBeNull();
  expect(projectReceiptReport({...evidence,receipt_confirmed_links:-1})).toBeNull();
  expect(projectReceiptReport({...evidence,receipt_report_complete:"true"})).toBeNull();
  expect(projectReceiptReport({...evidence,delivery_report_window_end:"unknown"})).toBeNull();
  expect(projectReceiptReport({delivered_today:3})).toBeNull();
  expect(summarizeReceiptReports([receipt], observed, Date.parse(observed)).value).toBe("2");
  expect(summarizeReceiptReports([receipt, null], observed, Date.parse(observed)).value).toBe("—");
  expect(summarizeReceiptReports([{...receipt,complete:false}], observed, Date.parse(observed)).value).toBe("2+");
  expect(summarizeReceiptReports([{...receipt,confirmedLinks:0,complete:false}], observed, Date.parse(observed)).value).toBe("—");
  expect(summarizeReceiptReports([receipt], observed, Date.parse(end)).title).toBe("Last reported confirmations");
  expect(summarizeReceiptReports([receipt], observed, Date.parse(end)).value).toBe("2");
  expect(summarizeReceiptReports([receipt], end, Date.parse(end)).value).toBe("—");
});

test("signed Home separates two receipt-confirmed links from three counted and expires local day without dispatch", async ({ page }, testInfo) => {
  test.skip(process.env.NEXT_PUBLIC_JOBSIFT_OPERATOR !== "1", "Runs on signed operator UI.");
  const key = process.env.JOBSIFT_OWNER_TEST_KEY;
  expect(key).toMatch(/^[A-Za-z0-9_-]{43}$/);
  let dispatches=0, statusReads=0;
  await page.route("**/api/control/status**", route => {
    statusReads++;
    return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({data:{
      control_ready:true, source_runtime:{ready:false,request:null}, inventory:{name:"Sourcing",state:"active",url:"https://example.com",runs:[]},
      delivery:{name:"Delivery",state:"active",url:"https://example.com",runs:[]}, operator_snapshot:{
        complete:true,truncated:false,observed_at:observed,control_request_id:null,confirmed_control_request_id:null,state_error:null,run:null,
        profiles:[{action:"status",profile_id:"0123456789abcdef",profile_status:"active",delivery_mode:"auto",daily_quota:10,sheet_status:"ready",delivered_today:3,
          delivery_report:projectReceiptReport(evidence),batch_id:null,selected_count:null,recovery_required:false,operator_managed:true,client_name:"Fixture",destination_name:"Fixture Sheet",pending_items:[]}],
      }}})});
  });
  await page.route("**/api/control/dispatch**", route=>{dispatches++;return route.abort();});
  await page.setViewportSize({width:360,height:800});
  await page.clock.install({time:new Date("2026-12-31T22:59:30Z")});
  await page.goto("/");
  await page.getByLabel("Owner access key").fill(key!);
  await page.getByRole("button",{name:"Unlock JobSift"}).click();
  const receipts=page.locator(".js-receipt-summary");
  await expect(receipts.getByText("Links confirmed by JobSift")).toBeVisible();
  await expect(receipts.locator(".js-receipt-value")).toHaveText("2");
  const home=page.locator(".operator-driving-home");
  await expect(home.getByRole("progressbar",{name:"Reported cap usage"})).toHaveAttribute("aria-valuetext","3 links counted toward a cap of 10");
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(361);
  if(process.env.JOBSIFT_UI_EVIDENCE==="1") await home.screenshot({path:testInfo.outputPath("delivery-receipts-mobile.png")});
  const previousReads=statusReads;
  await page.clock.fastForward(31_000);
  await expect(receipts.getByText("Last reported confirmations")).toBeVisible();
  await expect(receipts.locator(".js-receipt-value")).toHaveText("2");
  expect(statusReads).toBe(previousReads);
  expect(dispatches).toBe(0);
});
