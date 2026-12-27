import { chromium } from "playwright";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync, copyFileSync, readFileSync } from "node:fs";
import assert from "node:assert/strict";
const dir = mkdtempSync("qa-");
copyFileSync("../.local-imagery/monitor.zip", dir + "/monitor.zip");
const srv = spawn(
  "python",
  [
    "-B",
    "-u",
    "-c",
    `
from server import *
data=Path(sys.argv[1]).resolve()
with rio.open(data/'test.tif','w',driver='GTiff',width=120,height=90,count=4,dtype='uint16',crs='EPSG:32650',transform=rio.transform.from_origin(403000,4323000,10,10)) as d:
 for i in range(1,5):
  d.write(np.arange(10800,dtype='uint16').reshape(90,120)+i*100,i)
s=serve(0,data)
print(s.server_port)
s.serve_forever()`,
    dir,
  ],
  { stdio: ["ignore", "pipe", "inherit"] },
);
let b, p;
try {
  const port = Number((await once(srv.stdout, "data"))[0].toString().trim());
  b = await chromium.launch({
    channel: "msedge",
    args: ["--enable-unsafe-swiftshader"],
  });
  p = await b.newPage({ viewport: { width: 1440, height: 900 } });
  p.on("pageerror", (e) => console.log(e.message));
  p.on("dialog", (d) => d.accept());
  p.on("response",r=>{if(r.url().includes('/api/imports/')&&r.request().method()==='POST')console.log(r.url().split('?')[0],r.status())})
  p.setDefaultTimeout(13000);
  const pending=new Set();p.on("request",r=>pending.add(r));p.on("requestfinished",r=>pending.delete(r));p.on("requestfailed",r=>pending.delete(r));p.pending=pending;
  const id = (s) => p.getByTestId(s);
  await p.goto("http://127.0.0.1:" + port);
  await id("enter-real-btn").click();
  await id("nav-data").click();
  await id("catalog-import-btn").click();
  await id("import-auth-checkbox").check();
  await id("import-kind-select").selectOption("imagery");
  const original = readFileSync(dir + "/test.tif");
  await id("import-file-input").setInputFiles(dir + "/test.tif");
  await id("studio-open").click();
  await p.locator(".ts-canvas img").waitFor();
  await p.locator(".ts-tools .ts-tool-btn").nth(17).waitFor();
  console.log("TREE ROWS", await p.locator(".ts-tools .ts-tool-btn").count());
  await p.screenshot({ path: "preview.png" });
  const ribbon = p.locator(".ts-ribbon");
  await ribbon.getByText("非监督分类", {exact:true}).click();
  await p.getByText(/聚类算法/).first().waitFor();
  await id("ts-run").click();
  await p.getByText(/非监督分类完成/).first().waitFor();
  console.log("CLASSIFICATION PASS");
  await ribbon.getByText("主成分PCA", {exact:true}).click();
  await id("ts-run").click();
  await p.getByText(/PCA 完成/).first().waitFor();
  await p.getByText("双屏", {exact:true}).click();
  await p.locator(".ts-split-grid img").nth(1).waitFor();
  await p.getByText("卷帘", {exact:true}).click();
  await p.locator(".ts-swipe-control input").fill("35");
  await p.getByText("卷帘 35%", {exact:true}).waitFor();
  await p.getByText("以此结果作为下一步输入", {exact:true}).click();
  await p.getByText("切回原图", {exact:true}).click({trial:true});
  await ribbon.getByText("裁剪与组合", {exact:true}).click();
  const request = p.waitForRequest(r=>r.url().endsWith("/studio/raster") && r.postDataJSON().op==="subset");
  await id("ts-run").click();
  assert.ok((await request).postDataJSON().sourceAuxId);
  await id("ts-import").waitFor();
  await p.getByText("切回原图", {exact:true}).click();
  await p.getByText("已切回原始预检影像",{exact:true}).waitFor();
  console.log("PCA / SPLIT / SWIPE / CHAIN PASS");
  await p.locator(".ts-ribbon").getByText("精度评价").click();
  await p
    .locator(".tj-eval input[type=file]")
    .setInputFiles(
      "../../挑战杯2016/随机/监督分类结果精度评价-参考模板(4).xlsx",
    );
  await p.locator(".ev-score").filter({ hasText: "0.7234" }).waitFor();
  await p.getByText("保存本机评价", { exact: true }).click();
  await p.getByText(/已保存本机副本/).waitFor();
  await p.getByText("清空评价", { exact: true }).click();
  await p.getByText("载入", { exact: true }).click();
  await p.locator(".ev-score").filter({ hasText: "0.7234" }).waitFor();
  console.log("ACCURACY", await p.locator(".ev-score").innerText());
  if (process.argv.includes("--real")) {
    await p.locator('[data-e="sampleFold"] summary').click();
    for (const [kind, files] of [
      ["Raster", ["分类/fenlei", "分类/fenlei.hdr"]],
      ["Ref", ["特征层/fenlei.xml"]],
    ]) {
      const chooser = p.waitForEvent("filechooser");
      await p.locator('[data-e="pick' + kind + '"]').click();
      await (await chooser).setFiles(files.map(f=>"../../挑战杯2024/"+f));
      await p.locator('[data-e="'+kind.toLowerCase()+'Status"]').filter({hasText:"已上传"}).waitFor({timeout:60000});
    }
    const sampled = p.waitForResponse(r=>r.url().endsWith("/studio/sample_accuracy"),{timeout:60000});
    await p.locator('[data-e="runSample"]').click();
    const report = await (await sampled).json();
    assert.equal(report.pairs?.length,20000,report.error);
    await p.locator(".ev-score").filter({hasText:/20,?000/}).waitFor();
    console.log("REAL SAMPLE PASS", report.pairs.length, report.labels.length);
  }
  await p.locator(".tjs nav").getByText("影像处理").click();
  await p.locator(".ts-ribbon").getByText("植被指数").click();
  await id("ts-bands").fill("4,3");
  await id("ts-run").click();
  await id("ts-import").click();
  await id("import-save-btn").waitFor();
  await p.getByTestId("scene-files").filter({ hasText: "TJ_ndvi" }).waitFor();
  await id("import-save-btn").click();
  await p.locator(".iw-item-card").filter({ hasText: "TJ_ndvi" }).waitFor();
  assert.deepEqual(original, readFileSync(dir + "/test.tif"));
  console.log("PREPROCESS PASS");
  await id("import-file-input").setInputFiles(dir + "/test.tif");
  await id("scene-files").filter({ hasText: "test.tif" }).waitFor();
  await p.waitForTimeout(900);
  console.log('state',await id('import-preflight-btn').isEnabled(),await id('import-auth-checkbox').isChecked(),await id('import-year-input').inputValue())
  await id("import-preflight-btn").click();
  await id("import-save-btn").click();
  await p.locator(".iw-item-card").filter({ hasText: "test.tif" }).waitFor();
  console.log("DIRECT PASS");
  await id("import-file-input").setInputFiles(dir + "/test.tif");
  await p.waitForTimeout(900);
  await id("studio-open").click();
  await p.locator(".ts-canvas img").waitFor();
  await p.locator(".ts-ribbon").getByText("中值滤波").click();
  await id("ts-run").click();
  await id("ts-import").waitFor({ timeout: 70000 });
  console.log("ENGINE PASS");
} catch (e) {
  if(p)console.log([...p.pending].map(r=>r.url().split("?")[0]).slice(-16));
  if (p) {
    console.log(
      await p.locator(".iw-alert-error").allTextContents(),
      (await p.locator("body").innerText()).slice(-950),
    );
    await p.screenshot({ path: "failure.png" });
  }
  throw e;
} finally {
  await b?.close();
  if (srv.exitCode === null && srv.kill()) await once(srv, "exit");
  rmSync(dir, { recursive: true, force: true, maxRetries: 3 });
}
