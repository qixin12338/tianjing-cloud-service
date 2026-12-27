import { chromium } from "playwright";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync, copyFileSync, writeFileSync, readFileSync } from "node:fs";
import path from "node:path";

const dir = mkdtempSync("ui-qa-");
copyFileSync("../.local-imagery/monitor.zip", path.join(dir, "monitor.zip"));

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

const results = {};

async function record(id, fn) {
  const t0 = Date.now();
  try {
    const detail = (await fn()) || "ok";
    results[id] = { status: "passed", detail, seconds: +((Date.now() - t0) / 1000).toFixed(2) };
  } catch (err) {
    results[id] = {
      status: "failed",
      detail: err?.message || String(err),
      seconds: +((Date.now() - t0) / 1000).toFixed(2),
    };
  }
}

let browser;
let page;
try {
  const port = Number((await once(srv.stdout, "data"))[0].toString().trim());
  browser = await chromium.launch({
    channel: "msedge",
    args: ["--enable-unsafe-swiftshader"],
  });
  page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.on("dialog", (d) => d.accept());
  page.setDefaultTimeout(15000);

  const byId = (s) => page.getByTestId(s);
  await page.goto("http://127.0.0.1:" + port);
  await byId("enter-real-btn").click();
  await byId("nav-data").click();
  await byId("catalog-import-btn").click();
  await byId("import-auth-checkbox").check();
  await byId("import-kind-select").selectOption("imagery");
  await byId("import-file-input").setInputFiles(path.join(dir, "test.tif"));
  await byId("studio-open").click();
  await page.locator(".ts-canvas img").waitFor();

  await record("ui_menu:ToolBars/Zoom/ZoomIn", async () => {
    await page.locator('.ts-view-toolbar button[title="放大"]').click();
    const txt = await page.locator(".ts-view-toolbar").innerText();
    if (!txt.includes("125%")) throw new Error(`unexpected zoom: ${txt}`);
    return "zoom -> 125%";
  });

  await record("ui_menu:ToolBars/Zoom/ZoomOut", async () => {
    await page.locator('.ts-view-toolbar button[title="缩小"]').click();
    const txt = await page.locator(".ts-view-toolbar").innerText();
    if (!txt.includes("100%")) throw new Error(`unexpected zoom: ${txt}`);
    return "zoom -> 100%";
  });

  await record("ui_menu:ToolBars/Zoom/ZoomFull", async () => {
    await page.locator('.ts-view-toolbar button[title="放大"]').click();
    await page.locator('.ts-view-toolbar button[title="全图复位"]').click();
    const txt = await page.locator(".ts-view-toolbar").innerText();
    if (!txt.includes("100%")) throw new Error(`reset failed: ${txt}`);
    return "reset -> 100%";
  });

  await record("ui_menu:ToolBars/Manipulators/ViewPan", async () => {
    const box = await page.locator(".ts-canvas").boundingBox();
    if (!box) throw new Error("missing canvas");
    const cx = box.x + box.width / 2;
    const cy = box.y + box.height / 2;
    await page.mouse.move(cx, cy);
    await page.mouse.down({ button: "left" });
    await page.mouse.move(cx + 40, cy + 25, { steps: 4 });
    await page.mouse.up({ button: "left" });
    return "drag pan ok";
  });

  await record("ui_menu:ToolBars/Manipulators/ViewCrosshair", async () => {
    await byId("ts-pixel-toggle").click();
    const imgBox = await page.locator(".ts-canvas img").boundingBox();
    if (!imgBox) throw new Error("missing img");
    await page.mouse.click(imgBox.x + imgBox.width / 2, imgBox.y + imgBox.height / 2);
    await byId("ts-pixel-info").waitFor({ timeout: 8000 });
    return await byId("ts-pixel-info").innerText();
  });

  await record("ui_menu:ToolBars/File/ChipFromDisplay", async () => {
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      byId("ts-export-png").click(),
    ]);
    return download.suggestedFilename();
  });

  await record("ui_menu:Menus/Views/OneView", async () => {
    await page.locator(".ts-view-toolbar").getByRole("button", { name: "原图" }).click();
    return "single view ok";
  });

  await record("ctx_layermgr:ContextMenus/ViewGroup/TurnAllOff", async () => {
    await page.locator(".ts-panel-tabs").getByRole("button", { name: /内容/ }).click();
    await page.locator(".ts-layer-card .ts-icon-btn").first().click();
    return "layer hidden";
  });

  await record("ctx_layermgr:ContextMenus/ViewGroup/TurnAllOn", async () => {
    await page.locator(".ts-layer-card .ts-icon-btn").first().click();
    return "layer shown";
  });

  await record("ui_menu:Menus/Display/ViewSwipe", async () => {
    await page.locator(".ts-panel-tabs").getByRole("button", { name: /工具箱/ }).click();
    await page.locator(".ts-ribbon").getByText("植被指数").click();
    await byId("ts-bands").fill("4,3");
    await byId("ts-run").click();
    await byId("ts-import").waitFor({ timeout: 30000 });
    await page.locator(".ts-view-toolbar").getByRole("button", { name: /卷帘/ }).click();
    await page.locator(".ts-swipe-line").waitFor();
    return "swipe view ok";
  });

  await record("ui_menu:Menus/Views/TwoVerticalViews", async () => {
    await page.locator(".ts-view-toolbar").getByRole("button", { name: /双屏/ }).click();
    await page.locator(".ts-split-grid").waitFor();
    return "split view ok";
  });
  async function inventoryAction(id) {
    await byId("ts-inventory-tab").click();
    await byId("ts-inventory-search").fill(id);
    await byId("ts-inv-ui-" + id).click();
  }
  await record("ui_menu:ToolBars/Manipulators/ViewZoom",async()=>{
    await inventoryAction("ui_menu:ToolBars/Manipulators/ViewZoom");
    await page.locator(".ts-view-toolbar").filter({hasText:"125%"}).waitFor();
    return "清单缩放 125%";
  });
  await record("ui_menu:Menus/File/ExportViewTo/ExportViewToImage",async()=>{
    const wait=page.waitForEvent("download");
    await inventoryAction("ui_menu:Menus/File/ExportViewTo/ExportViewToImage");
    const file=await wait;
    if(readFileSync(await file.path()).subarray(1,4).toString()!=="PNG")throw Error("invalid PNG");
    return "已校验 PNG";
  });
  await byId("ts-inventory-tab").click();
  await byId("ts-inventory-search").fill("RasterProperties");
  await page.locator(".ts-inv-table tbody tr").filter({hasText:/RasterProperties/}).first().getByText("打开参数").click();
  await byId("ts-run").click();
  const button=page.locator(".ts-artifact-list button").filter({hasText:"RasterProperties.json"});
  await button.waitFor({timeout:90000});
  const [report]=await Promise.all([page.waitForEvent("download"),button.click()]);
  const data=JSON.parse(readFileSync(await report.path(),"utf8"));
  if(data.outputParameters.NBANDS!==4 || data.outputParameters.NROWS!==90)throw Error("invalid raster properties");
  console.log("INVENTORY / RASTER PROPERTIES / DOWNLOAD PASS");
  async function publish(title){
    await byId("ts-publish-title").fill(title);
    await byId("ts-publish-year").fill("2024");
    const response=page.waitForResponse(r=>r.url().endsWith("/studio/results") && r.request().postDataJSON()?.action==="publish");
    await byId("ts-publish-submit").click();
    const r=await (await response).json();
    if(!r.item)throw Error(JSON.stringify(r));
    await byId("ts-publish-status").filter({hasText:title}).waitFor();
    return r.item;
  }
  await byId("ts-publish-open").click();
  await byId("ts-publish-source").selectOption({index:1});
  const doc=await publish("影像属性报告");
  if(doc.kind!=="asset" || !doc.filename.endsWith(".json"))throw Error("wrong artifact "+doc.filename);
  await page.getByLabel("关闭发布面板").click();
  let vector,raster;
  for(const name of ["ENVIChinaFY3MERSI","ENVIChinaFY3VIRR","ENVIChinaFY4AGRI","FilterTiePointsByPushbroomModel",
      "PanSharpeningAutoMatching4Server","PanSharpening4ServerDuBatch","NNDiffuseBatchforLandsatDuBatch",
      "RadarBackscatter","RandomForestClassifyRasterBatch","RunTask","DownloadOSMVectors","ExportLayersToTIFFDuBatch",
      "UploadVectorToArcGISPortal","RegisterVectorWithGeoServer","RegisterRasterWithGeoServer"]) {
    await byId("ts-inventory-tab").click();
    await byId("ts-inventory-search").fill(name);
    await page.locator(".ts-inv-table tbody tr").filter({hasText:name}).first().getByText("打开参数").click({timeout:5000});
    if(!/GeoServer|ArcGISPortal/.test(name)){await byId("ts-run").waitFor({timeout:5000});continue;}
    const target=name.includes("VectorWith")?"vector":name.includes("Raster")?"raster":"asset";
    await page.waitForFunction(v=>document.querySelector('[data-testid="ts-publish-kind"]')?.value===v,target);
    if(target==="vector"){
      const [chooser]=await Promise.all([page.waitForEvent("filechooser"),page.getByText("上传矢量组").click()]);
      await chooser.setFiles({name:"验证点.geojson",mimeType:"application/geo+json",buffer:Buffer.from(JSON.stringify({type:"FeatureCollection",features:[{type:"Feature",properties:{name:"容城"},geometry:{type:"Point",coordinates:[115.89,39.00]}}]}))});
      await page.waitForFunction(()=>document.querySelector('[data-testid="ts-publish-source"]').value.startsWith("vector:"));
      vector=await publish("容城验证点");
    }else if(target==="raster")raster=await publish("容城影像");
  }
  console.log("LOCAL PUBLICATION PASS");
  const layers=[];
  page.on("response",r=>{if(r.url().includes("/studio/layers/")&&r.ok())layers.push(r.url())});
  await page.locator(".ts-close-btn").click();
  await byId("import-close-btn").click();
  await byId("nav-map").click();
  await byId("results-open").click();
  const row=item=>byId("result-item-"+item.id);
  await row(raster).getByText("定位").click();
  await row(vector).getByText("撤下",{exact:true}).click();
  await page.getByText("确认撤下",{exact:true}).click();
  await byId("results-tab-trash").click();
  await row(vector).getByText("恢复",{exact:true}).click();
  await byId("results-tab-active").click();
  await row(vector).waitFor();
  const [dl]=await Promise.all([page.waitForEvent("download"),row(doc).getByText("下载",{exact:true}).click()]);
  if(JSON.parse(readFileSync(await dl.path(),"utf8")).outputParameters.NBANDS!==4)throw Error("attachment mismatch");
  for(let i=0;i<80 && ![raster,vector].every(item=>layers.some(url=>url.includes(item.id)));i++)await page.waitForTimeout(150);
  if(![raster,vector].every(item=>layers.some(url=>url.includes(item.id))))throw Error("missing map data "+layers.slice(0,4));
  console.log("MAP TILES / VECTOR / RESTORE / ASSET PASS");
  await row(raster).getByText("隐藏",{exact:true}).click();
  await row(raster).getByText("显示",{exact:true}).click();
  await byId("results-create").click();
  await page.locator(".tj-reslib-add select").selectOption("asset");
  await byId("results-file").setInputFiles({name:"对照表.csv",mimeType:"text/csv",buffer:Buffer.from("编号,名称\n1,水体")});
  await page.locator(".tj-reslib-add").getByText("确认发布").click();
  await byId("results-panel").getByText("对照表",{exact:true}).waitFor();
  console.log("MAP DIRECT UPLOAD / VISIBILITY PASS");
  if(Object.values(results).some(r=>r.status!=="passed"))throw Error("UI checks failed");
} finally {
  writeFileSync("ui_live.json", JSON.stringify(results, null, 2), "utf-8");
  await browser?.close();
  if (srv.exitCode === null && srv.kill()) await once(srv, "exit");
  rmSync(dir, { recursive: true, force: true, maxRetries: 3 });
}
