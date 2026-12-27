import { build } from "vite";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
const dir = dirname(fileURLToPath(import.meta.url));
const unified = process.argv.includes("--cloud");
const cloud = unified ? await import("../../tianjing-cloud/integrate.mjs") : null;
await build({
  root: resolve(dir, ".."),
  configFile: false,
  cacheDir: cloud?.cache || resolve(dir, "cache"),
  resolve: unified ? {dedupe:["react","react-dom"]} : {},
  build: { outDir: cloud?.dest || resolve(dir, "web"), emptyOutDir: true },
  plugins: [
    cloud?.integration,
    {
      name: "studio-import",
      enforce: "pre",
      transform(code, id) {
        if (id.endsWith("/src/map/MapWorkspace.tsx")) {
          if (!code.includes("<MapCore\n") && !code.includes("<MapCore\r\n"))
            throw Error("地图工作区挂载点已变化");
          return "import ResultLibrary from '../../studio/ResultLibrary';\n" +
            code.replace(/<MapCore(?=\r?\n)/, `{state.mode === 'real' && <ResultLibrary />}
              <MapCore key={state.mode} studioResults={state.mode === 'real'}`);
        }
        if (id.endsWith("/src/map/MapCore.tsx")) {
          const hooks = ["export interface MapCoreProps {", "raster,otherRaster,removedCodes,basemap,", "mapRef.current = map;", "map.remove();"];
          if (hooks.some(part => !code.includes(part))) throw Error("地图内核挂载点已变化");
          return "import { attachResultMap } from '../../studio/ResultMap';\n" + code
            .replace(hooks[0], hooks[0]+" studioResults?: boolean;")
            .replace(hooks[1], "studioResults, "+hooks[1])
            .replace(hooks[2], hooks[2]+"\n    const detachResults = studioResults ? attachResultMap(map) : undefined;")
            .replace(hooks[3], "detachResults?.(); "+hooks[3]);
        }
        if (!id.endsWith("/src/imports/ImportWorkspace.tsx")) return;
        const anchor =
          '<div className="iw-row">\n                    <button\n                      type="button"\n                      className="iw-btn iw-btn-primary"\n                      data-testid="import-preflight-btn"';
        code = code.replaceAll("\r\n", "\n");
        if (!code.includes(anchor))
          throw Error("导入页结构已变化，请核对插件挂载位置");
        return (
          "import Studio from '../../studio/Studio';\n" +
          code
            .replace(
              anchor,
              `
 {['imagery','classification','accuracy','dictionary'].includes(kind) && <Studio key={kind}
 kind={kind} realProject={appMode==='real'} year={parsedUploadYear ?? defaultYear} session={session} ready={preflightValid && authorized ? batchId:null}
 disabled={!authorized||loading||!chosenNames.length}
 busy={loading} run={handleUploadAndPreflight} classes={draftDict?.rows.map(r=>r.name).filter(Boolean)??[]}
 receive={(file,index)=>{manualYear.current=true;handleFilesSelected([file],true);setIndexType(index);setDivisor(1)}}
 />}
 ` + anchor,
            )
            .replace(
              "if (e.key === 'Escape'",
              "if (document.querySelector('dialog.tjs[open]'))return; if (e.key === 'Escape'",
            )
        );
      },
    },
  ],
});
