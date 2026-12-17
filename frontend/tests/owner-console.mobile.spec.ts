import { expect,test } from "@playwright/test";

test.use({viewport:{width:360,height:800},isMobile:true,hasTouch:true,
    ...(process.env.JOBSIFT_TEST_CHROMIUM ? {
      channel:undefined,launchOptions:{executablePath:process.env.JOBSIFT_TEST_CHROMIUM,args:["--no-sandbox"]},
    } : {})});

test.describe("private owner console on mobile",()=>{
  test.skip(!process.env.JOBSIFT_OWNER_TEST_KEY,"Requires isolated owner credentials");


  test("separates apparent workflow success from verified delivery",async({page,request})=>{
    const origin="http://127.0.0.1:3000";
    expect((await request.get("/api/owner/overview")).status()).toBe(401);
    const response=await page.request.post("/api/owner/session",{ headers:{Origin:origin},
      form:{access_key:process.env.JOBSIFT_OWNER_TEST_KEY??""} });
    expect(response.status()).toBe(200);
    // Only the new API is mocked. Login, middleware and the page run normally.
    await page.route("**/api/owner/overview",route=>route.fulfill({
      json:{data:{
        observedAt:"2026-12-17T16:00:00Z",complete:false,
        clients:[{name:"Studio North",destination:"US jobs",status:"active",delivered:0,dailyLimit:20,sheetReady:true,recoveryRequired:false},
          {name:"Workshop Demo",destination:"Europe jobs",status:"paused",delivered:null,dailyLimit:10,sheetReady:null,recoveryRequired:true}],
        latestRun:{id:42,number:42,state:"failure",origin:"Scheduled",observedAt:"2026-12-17T16:00:00Z",url:"https://github.com/NicoCipher/JobSift/actions/runs/42"},
        stages:[{label:"Plan the run",state:"success",explanation:"Choose which boards are due."},
          {label:"Check employer boards",state:"success",explanation:"Collection finished. This does not verify delivery."},
          {label:"Save inventory",state:"success",explanation:"Inventory was saved."},
          {label:"Connect to Sheets",state:"failure",explanation:"Google access is required."},
          {label:"Run delivery checks",state:"skipped",explanation:"Delivery did not start in this example."}],
      }},
    }));
    await page.goto("/owner");
    await expect(page.getByRole("heading",{name:"Owner console"})).toBeVisible();
    await expect(page.getByText("First stage needing attention: Connect to Sheets.")).toBeVisible();
    await expect(page.getByText(/Run #42 · Needs attention/)).toBeVisible();
    await expect(page.getByText("New rows on the Sheet")).toBeVisible();
    await expect(page.getByText("Studio North")).toBeVisible();
    await expect(page.getByText("Workshop Demo")).toBeVisible();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    if (process.env.JOBSIFT_OWNER_CAPTURE) {
      await page.screenshot({ path:process.env.JOBSIFT_OWNER_CAPTURE,fullPage:true });
    }
  });
});
