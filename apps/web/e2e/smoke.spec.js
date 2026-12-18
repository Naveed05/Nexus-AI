import { test, expect } from "@playwright/test";
import { readFile } from "node:fs/promises";

test("NEXUS browser smoke: workspace, chat, and Data Autopilot", async ({ page },testInfo) => {
  const userId = "e2e-" + Date.now();
  await page.addInitScript((id) => localStorage.setItem("nexus-user-id", id), userId);

  await page.route("**/api/v1/byok/credentials", async route => {
    await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({preferred:"groq",providers:[{provider:"groq",configured:true,masked_key:"gsk-****"}]})});
  });
  await page.route("**/api/v1/jobs", async route => {
    if(route.request().method()!=="POST") return route.continue();
    await route.fulfill({status:202,contentType:"application/json",body:JSON.stringify({job_id:"00000000-0000-0000-0000-000000000001",status:"queued",objective:"E2E chat smoke",retries:0,max_retries:3})});
  });
  await page.route("**/api/v1/jobs/00000000-0000-0000-0000-000000000001", async route => {
    await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({job_id:"00000000-0000-0000-0000-000000000001",status:"queued",retries:0,max_retries:3})});
  });
  await page.route("**/api/v1/jobs/00000000-0000-0000-0000-000000000001/stream", async route => {
    await route.fulfill({status:200,headers:{"Content-Type":"text/event-stream","Cache-Control":"no-cache"},body:"event: job\ndata: "+JSON.stringify({job_id:"00000000-0000-0000-0000-000000000001",status:"completed",retries:0,max_retries:3,result:{output:"E2E response delivered successfully.",model:"groq/test-model",verification_passed:true,tool_calls:0,grounding_score:1}})+"\n\n"});
  });

  // Paid provider output is mocked. The API unit test independently verifies
  // real authorized tool start/end events, source previews, and job ownership.
  await page.route("**/api/v1/jobs/00000000-0000-0000-0000-000000000001/activity", async route => {
    const timestamp=new Date().toISOString();
    await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({
      status:"completed",event_count:2,events:[
        {event_id:"e2e-tool-start",event_type:"tool_started",timestamp,message:"Running calculator.",data:{tool_name:"calculator",call:"calculator(expression='14*3')",source:"def calculator(expression):\n    return evaluate(expression)",inputs_omitted:false}},
        {event_id:"e2e-tool-finish",event_type:"tool_finished",timestamp,message:"calculator completed.",data:{tool_name:"calculator",success:true,duration_ms:12}}
      ]
    })});
  });

  await page.route("**/api/v1/models/arena", async route => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        models: [
          {key:"groq-gpt-oss-120b",model_id:"openai/gpt-oss-120b",provider:"groq",description:"E2E model",context_window:131072,supports_tools:true,configured:true,available:true,latency_ms:12,cost_score:4,latency_score:2},
          {key:"nemotron-3-super-120b-a12b",model_id:"nvidia/nemotron-3-super-120b-a12b",provider:"nemotron",description:"E2E Nemotron",context_window:1000000,supports_tools:true,configured:true,available:true,latency_ms:18,cost_score:1,latency_score:3}
        ]
      })
    });
  });
  await page.route("**/api/v1/models/arena/run", async route => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        prompt:"E2E arena benchmark",
        results:[{model:"nemotron-3-super-120b-a12b",model_id:"nvidia/nemotron-3-super-120b-a12b",provider:"nemotron",status:"completed",latency_ms:25,output:"Evidence-backed benchmark response",output_chars:34,assertion_score:1,matched_assertions:["evidence"]}],
        completed:1,failed:0,skipped:0
      })
    });
  });

  await page.goto("/");
  await expect(page.locator("#connection-status")).toHaveText("Operational",{timeout:15000});
  await expect(page.locator("#chat-provider-pill")).toHaveText("Provider: GROQ");
  await expect(page.locator("#page-title")).toHaveText("AI Chat");
  await expect(page.locator("html")).toHaveClass(/light/);
  await expect(page.locator(".workbench-nav > a[data-nav]")).toHaveCount(5);
  await expect(page.locator("#advanced-navigation")).not.toHaveAttribute("open","");
  await expect(page.locator("#overview .metric-grid")).toHaveCount(0);
  await expect(page.locator("#activity-panel")).toBeVisible();
  await expect(page.locator("#activity-list")).toContainText("No task running");
  await expect(page.locator("#boot-screen")).toBeHidden();
  await expect(page.locator(".skip-link")).toHaveCSS("opacity","0");
  await testInfo.attach("Workbench home",{body:await page.screenshot({fullPage:true,animations:"disabled"}),contentType:"image/png"});

  // The API preflight also creates a workspace, so select the unique name
  // rather than relying on the number or order of options in a shared runtime.
  const workspaceName="E2E Workspace "+userId;
  page.once("dialog",async d=>await d.accept(workspaceName));
  await page.locator("#new-workspace-btn").click();
  await expect(page.locator("#workspace-select option",{hasText:workspaceName})).toHaveCount(1,{timeout:10000});
  await page.locator("#workspace-select").selectOption({label:workspaceName});
  await expect(page.locator("#workspace-select option:checked")).toHaveText(workspaceName);
  await page.locator("#chat-attach-btn").click();
  await expect(page).toHaveURL(/#workspace/);
  await page.locator("[data-nav='overview']").click();

  await page.locator("#task-input").fill("E2E chat smoke");
  await page.locator("#execute-btn").click();
  await expect(page.locator(".chat-message.assistant")).toContainText("E2E response delivered successfully.",{timeout:10000});
  await expect(page.locator(".chat-message.assistant")).toContainText("Verified");
  await expect(page.locator("#activity-list")).toContainText("Running calculator.");
  await expect(page.locator("#activity-call")).toHaveText("calculator(expression='14*3')");
  await page.locator("#activity-source-details summary").click();
  await expect(page.locator("#activity-source")).toContainText("def calculator");
  await expect(page.locator(".toast-stack .toast")).toHaveCount(0);
  await testInfo.attach("Live execution code",{body:await page.screenshot({fullPage:true,animations:"disabled"}),contentType:"image/png"});
  await page.locator("#activity-toggle").click();
  await expect(page.locator("#activity-panel")).toBeHidden();
  await page.locator("#activity-toggle").click();
  await expect(page.locator("#activity-panel")).toBeVisible();
  await expect(page.locator("#execute-btn")).toBeEnabled();

  // Upload real data through the UI; no dataset or analysis API stubs.
  await page.locator("[data-nav='workspace']").click();
  const csv=await readFile("../../examples/customer_churn_demo.csv");
  await page.locator("#file-input").setInputFiles({name:"e2e-dataset.csv",mimeType:"text/csv",buffer:Buffer.from(csv)});
  await expect(page.locator("#file-list")).toContainText("e2e-dataset.csv");
  await expect(page.locator("#file-list")).toContainText("Dataset ready");

  await page.locator("[data-nav='data-lab']").click();
  await expect(page).toHaveURL(/#data-lab/);
  await expect(page.locator("#data-lab-dataset option:checked")).toHaveText("e2e-dataset.csv");
  await expect(page.locator("#data-lab-target option[value=churn]")).toHaveCount(1);
  await page.locator("#data-lab-target").selectOption("churn");
  await expect(page.locator("#data-lab-results")).toBeHidden();
  await page.locator("#data-autopilot-run").click();
  await expect(page.locator("#dl-rows")).toHaveText("41");
  await expect(page.locator("#dl-columns")).toHaveText("4");
  await expect(page.locator("#dl-quality")).toHaveText("95/100");
  await expect(page.locator("#dl-problem")).toHaveText("classification");
  await expect(page.locator("#dl-model-badge")).toHaveText("Benchmarked");
  await expect(page.locator("#dl-trace li")).toHaveCount(6);
  await expect(page.locator("#data-lab-status")).toContainText("Data Autopilot complete");
  await expect(page.locator("#data-lab-execution")).toBeVisible();
  await page.locator("#data-lab-execution > summary").click();
  await expect(page.locator("#data-lab-code-list")).toContainText("self.pipeline.analyze(frame, target=target)");
  await expect(page.locator("#data-lab-code-list")).toContainText("self.ml.baseline(frame, target)");
  await expect(page.locator(".toast-stack .toast")).toHaveCount(0);
  await testInfo.attach("Data Lab",{body:await page.screenshot({fullPage:true,animations:"disabled"}),contentType:"image/png"});

  // If the optional baseline fails, keep real EDA and report the partial outcome.
  await page.route("**/api/v1/datasets/*/intelligence/baseline",route=>route.fulfill({status:422,contentType:"application/json",body:JSON.stringify({detail:"Baseline unavailable in this test"})}));
  await page.locator("#data-autopilot-run").click();
  await expect(page.locator("#data-lab-status")).toContainText("Analysis complete; baseline could not be trained");
  await expect(page.locator("#dl-model-badge")).toHaveText("Not run");
  await expect(page.locator("#dl-trace")).toContainText("Baseline training failed");
  await expect(page.locator("#dl-rows")).toHaveText("41");

  await page.locator("#advanced-navigation summary").click();
  await page.locator("[data-nav='evaluation']").click();
  await expect(page).toHaveURL(/#evaluation/);
  await expect(page.locator("#model-arena-list")).toContainText("NEMOTRON");
  await page.locator("#model-arena-prompt").fill("E2E arena benchmark");
  await page.locator("#model-arena-expected").fill("evidence");
  await page.locator(".model-arena-check[value='nemotron-3-super-120b-a12b']").check();
  await page.locator("#model-arena-run").click();
  await expect(page.locator("#model-arena-results")).toContainText("Evidence-backed benchmark response");
  await expect(page.locator("#model-arena-run-status")).toContainText("1 completed");
  await page.setViewportSize({width:390,height:844});
  await page.goto("/#overview");
  await expect(page.locator("#page-title")).toHaveText("AI Chat");
  await expect(page.locator("#mobile-menu")).toBeVisible();
  await expect(page.locator("#sidebar")).toBeHidden();
  await page.locator("#mobile-menu").click();
  await expect(page.locator("#sidebar")).toBeVisible();
  await page.locator("#mobile-close").click();
  await expect(page.locator("#sidebar")).toBeHidden();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBeTruthy();
  await expect(page.locator(".toast-stack .toast")).toHaveCount(0);
  await testInfo.attach("Mobile workbench",{body:await page.screenshot({fullPage:true,animations:"disabled"}),contentType:"image/png"});
});
