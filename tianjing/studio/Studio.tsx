import React, { useState, useRef, useEffect, useMemo } from "react";
import {
  Layers,
  SlidersHorizontal,
  Table2,
  FolderOpen,
  Folder,
  Globe,
  Scan,
  PanelRight,
  ZoomIn,
  ZoomOut,
  Search,
  Maximize,
  Play,
  X,
  ChevronRight,
  ChevronDown,
  CheckCircle2,
  Columns2,
  SplitSquareHorizontal,
  Eye,
  EyeOff,
  Star,
  Download,
  RotateCcw,
  ArrowRight,
  Upload,
  Calculator,
  Cpu,
  Sparkles,
  Filter,
  Grid3x3,
  List,
  GitBranch,
  BarChart3,
  Image as ImageIcon,
} from "lucide-react";
import { mountAccuracy } from "./accuracy.js";
import "./studio.css";

interface StudioTaskParam {
  name: string;
  label?: string;
  type?: string;
  default?: any;
  options?: Array<string | { label: string; value: any }>;
  min?: number;
  max?: number;
  step?: number;
  required?: boolean;
  description?: string;
}

interface StudioTask {
  name: string;
  display?: string;
  en?: string;
  category?: string;
  enabled?: boolean;
  local?: boolean;
  mode?: string;
  description?: string;
  schema?: StudioTaskParam[];
  params?: Record<string, string[]>;
  breadcrumb?: string;
}

interface TreeNode {
  name: string;
  label?: string;
  children?: TreeNode[];
  tasks?: StudioTask[];
}

interface CatalogNode {
  type: "folder" | "action";
  id: string;
  label: string;
  en?: string;
  note?: string;
  task_name?: string;
  children?: CatalogNode[];
}

function catalogTree(nodes: CatalogNode[], tasks: StudioTask[]): TreeNode[] {
  const byName = new Map(tasks.map(t => [t.name, t]));
  const linked = new Set<string>();
  const folder = (node: CatalogNode): TreeNode => {
    const children: TreeNode[] = [];
    const entries: StudioTask[] = [];
    for (const child of node.children || []) {
      if (child.type === "folder") {
        children.push(folder(child));
        continue;
      }
      const tool = child.task_name && byName.get(child.task_name);
      if (tool) {
        linked.add(tool.name);
        entries.push({...tool, description: child.note || tool.description});
      } else {
        entries.push({name: "desktop_" + child.id, display: child.label, en: child.en,
          category: node.label, enabled: false, mode: "desktop", description: child.note});
      }
    }
    return {name: node.id, label: node.label, children, tasks: entries};
  };
  const roots = nodes.map(folder);
  const extra = tasks.filter(t => !linked.has(t.name));
  if (extra.length) roots.push({name: "其他模板", tasks: extra});
  return roots;
}

interface PreviewStats {
  band: number;
  min?: number;
  max?: number;
  mean?: number;
  std?: number;
}

interface PreviewInfo {
  image: string;
  width: number;
  height: number;
  count: number;
  crs: string;
  dtype: string;
  bands: number[];
  name: string;
  stats?: PreviewStats[];
}

interface PipelineStep {
  auxId: string;
  name: string;
  label: string;
  size: number;
  file: File;
  meta: any | null;
  indexTag: string;
}

interface AuxUploadState {
  group: string;
  files: Array<{ name: string; auxId: string }>;
  uploading: boolean;
  error: string;
}

interface InventoryAction {
  id: string;
  label: string;
  en?: string;
  path: string;
  task_name: string | null;
  note?: string;
}

interface InventoryResult {
  status: "passed" | "alternative" | "local_only" | "failed" | "blocked";
  detail?: string;
  seconds?: number;
}

interface InventoryData {
  actions: InventoryAction[];
  results: Record<string, InventoryResult>;
}

interface ReportArtifact {
  name: string;
  auxId: string;
}

const INVENTORY_STATUS_META: Record<"passed" | "alternative" | "local_only" | "failed" | "blocked" | "untested", { label: string; cls: string }> = {
  passed: { label: "已通过", cls: "is-passed" },
  alternative: { label: "替代已测", cls: "is-alternative" },
  local_only: { label: "仅本地验证", cls: "is-local" },
  failed: { label: "失败", cls: "is-failed" },
  blocked: { label: "阻塞", cls: "is-blocked" },
  untested: { label: "未测", cls: "is-untested" },
};

const LOCAL_TASKS: StudioTask[] = [
  {
    name: "subset",
    display: "裁剪与波段组合",
    en: "Spatial / Spectral Subset",
    category: "栅格管理",
    enabled: true,
    local: true,
    mode: "builtin",
    description: "按指定像元窗口与波段列表生成无损裁剪或组合 GeoTIFF。",
  },
  {
    name: "ndvi",
    display: "归一化植被指数",
    en: "NDVI",
    category: "光谱分析",
    enabled: true,
    local: true,
    mode: "builtin",
    description: "使用近红外与红光波段计算归一化植被指数 (NIR - Red) / (NIR + Red)。",
  },
  {
    name: "gain",
    display: "增益和偏移",
    en: "Apply Gain and Offset",
    category: "辐射处理",
    enabled: true,
    local: true,
    mode: "builtin",
    description: "按线性系数执行像元定标：输出 = 原值 × 增益 + 偏移。",
  },
];

const CN_MAP: Record<string, string> = {
  RadiometricCalibration: "辐射定标",
  QUAC: "快速大气校正",
  DarkSubtractionCorrection: "暗像元校正",
  MedianFilter: "中值滤波",
  IARReflectanceCorrection: "内部平均相对反射率",
  band_math: "波段运算",
  spectral_index: "光谱指数",
  pca: "主成分分析 PCA",
  kmeans: "非监督分类",
  isodata: "ISODATA 分类",
};

const INDEX_TAGS = ["NDVI", "NDWI", "MNDWI", "EVI", "SAVI", "MSAVI2", "NDBI"];
const STRETCH_OPTIONS = [
  { value: "p2_98", label: "2–98% 线性" },
  { value: "minmax", label: "最小-最大" },
  { value: "hist", label: "直方图均衡" },
];
const FAV_KEY = "tj-studio-favorites";

function loadFavorites(): string[] {
  try {
    const raw = localStorage.getItem(FAV_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((x) => typeof x === "string") : [];
  } catch {
    return [];
  }
}

function decodeMetaHeader(raw: string | null): any | null {
  if (!raw) return null;
  try {
    const bin = atob(raw);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const text = new TextDecoder("utf-8").decode(bytes);
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function makeUuid(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return "aux-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
}

async function api(path: string, data: Record<string, any> = {}): Promise<any> {
  const r = await fetch("/studio/" + path, {
    method: "POST",
    headers: { "X-Studio": "1", "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  if (!r.ok) {
    let msg = "请求失败";
    try {
      const err = await r.json();
      if (err?.error) msg = err.error;
    } catch {
      // ignore
    }
    throw Error(msg);
  }
  if (r.headers.get("Content-Type")?.includes("image/tiff")) {
    const blob = await r.blob();
    const auxId = r.headers.get("X-Studio-Aux") || null;
    const meta = decodeMetaHeader(r.headers.get("X-Studio-Meta"));
    return { __isTiff: true, blob, auxId, meta };
  }
  return r.json();
}

async function uploadAuxFile(file: File, group: string): Promise<{ auxId: string; name: string }> {
  const r = await fetch("/studio/aux", {
    method: "POST",
    headers: {
      "X-Studio": "1",
      "X-Aux-Name": encodeURIComponent(file.name),
      "X-Aux-Group": group,
    },
    body: file,
  });
  if (!r.ok) {
    let msg = "辅助文件上传失败";
    try {
      const err = await r.json();
      if (err?.error) msg = err.error;
    } catch {
      // ignore
    }
    throw Error(msg);
  }
  return r.json();
}

function taskLabel(t: StudioTask): string {
  return CN_MAP[t.name] || t.display || t.name;
}

function engineBadge(t: StudioTask): { text: string; cls: string } {
  if (PUBLISH_TASKS.has(t.name)) return {text:"田镜本地",cls:"is-builtin"};
  if (t.local || t.mode === "builtin") {
    return { text: "内置极速", cls: "is-builtin" };
  }
  if (t.enabled) {
    return { text: "ENVI 5.6 引擎", cls: "" };
  }
  return { text: "桌面端", cls: "is-desktop" };
}

function resolveIndexTag(task: StudioTask, params: Record<string, any>): string {
  if (task.name === "ndvi") return "NDVI";
  if (task.name === "spectral_index") {
    const cand = String(params.index || params.type || params.name || "NDVI").toUpperCase();
    return INDEX_TAGS.includes(cand) ? cand : cand;
  }
  return "";
}

function buildFallbackTree(tasks: StudioTask[]): TreeNode[] {
  const map = new Map<string, StudioTask[]>();
  for (const t of tasks) {
    const key = t.category || "其他工具";
    const arr = map.get(key) || [];
    arr.push(t);
    map.set(key, arr);
  }
  return Array.from(map.entries()).map(([name, list]) => ({
    name,
    label: name,
    tasks: list,
  }));
}

function collectTreeTasks(node: TreeNode): StudioTask[] {
  const out: StudioTask[] = [...(node.tasks || [])];
  for (const child of node.children || []) {
    out.push(...collectTreeTasks(child));
  }
  return out;
}

function getDefaultParamValues(t: StudioTask, info: PreviewInfo | null): Record<string, any> {
  const next: Record<string, any> = {};
  if (Array.isArray(t.schema)) {
    for (const p of t.schema) {
      if (p.default !== undefined) {
        next[p.name] = p.default;
      } else if (p.type === "select" && Array.isArray(p.options) && p.options.length > 0) {
        const first = p.options[0];
        next[p.name] = typeof first === "string" ? first : first.value;
      } else if (p.type === "boolean") {
        next[p.name] = false;
      } else if (p.type === "subrect" && info) {
        next[p.name] = [0, 0, info.width - 1, info.height - 1];
      }
    }
  } else if (t.params) {
    for (const [k, vs] of Object.entries(t.params)) {
      if (Array.isArray(vs) && vs.length > 0) next[k] = vs[0];
    }
  }
  return next;
}

const PUBLISH_TASKS = new Set([
  "RegisterRasterWithGeoServer",
  "RegisterVectorWithGeoServer",
  "UploadVectorToArcGISPortal",
]);

export default function Studio({
  kind,
  session,
  ready,
  year,
  realProject = true,
  run,
  disabled,
  busy,
  classes,
  receive,
}: {
  kind: string;
  session: string;
  ready: string;
  year?: number;
  realProject?: boolean;
  run: () => Promise<any>;
  disabled?: boolean;
  busy?: boolean;
  classes?: any;
  receive: (file: File, indexTag?: string) => void;
}) {
  const dlg = useRef<HTMLDialogElement | null>(null);
  const acc = useRef<HTMLDivElement | null>(null);
  const wait = useRef(false);
  const dragRef = useRef<{ x: number; y: number; ox: number; oy: number } | null>(null);

  const [tab, setTab] = useState<"image" | "accuracy" | "inventory">("image");
  const [inventory, setInventory] = useState<InventoryData | null>(null);
  const [inventoryLoading, setInventoryLoading] = useState(false);
  const [inventoryError, setInventoryError] = useState("");
  const [inventoryQuery, setInventoryQuery] = useState("");
  const [inventoryStatusFilter, setInventoryStatusFilter] = useState<"all" | "passed" | "alternative" | "local_only" | "failed" | "blocked" | "untested">("all");
  const [ribbonTab, setRibbonTab] = useState<"home" | "spectral" | "classify" | "filter" | "view">("home");
  const [leftTab, setLeftTab] = useState<"toolbox" | "contents">("toolbox");
  const [treeMode, setTreeMode] = useState<boolean>(true);
  const [collapsedFolders, setCollapsedFolders] = useState<Record<string, boolean>>({});
  const [favorites, setFavorites] = useState<string[]>(() => loadFavorites());

  const [info, setInfo] = useState<PreviewInfo | null>(null);
  const [resultInfo, setResultInfo] = useState<PreviewInfo | null>(null);
  const [tools, setTools] = useState<StudioTask[]>(LOCAL_TASKS);
  const [serverTree, setServerTree] = useState<TreeNode[] | null>(null);
  const [desk, setDesktop] = useState(false);

  const [task, setTask] = useState<StudioTask>(LOCAL_TASKS[0]);
  const [text, setText] = useState("");
  const [cat, setCat] = useState("已接入");
  const [status, setStatus] = useState("");
  const [working, setWorking] = useState(false);

  const [bands, setBands] = useState("");
  const [win, setWin] = useState<number[]>([]);
  const [params, setParams] = useState<Record<string, any>>({});
  const [auxUploads, setAuxUploads] = useState<Record<string, AuxUploadState>>({});

  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);
  const [rgb, setRgb] = useState<number[]>([]);
  const [stretch, setStretch] = useState("p2_98");

  const [viewMode, setViewMode] = useState<"original" | "result" | "split" | "swipe">("original");
  const [swipePos, setSwipePos] = useState(50);
  const [showOrigLayer, setShowOrigLayer] = useState(true);
  const [showResultLayer, setShowResultLayer] = useState(true);
  const [resultOpacity, setResultOpacity] = useState(1);
  const [pixelMode, setPixelMode] = useState(false);
  const [pixelInfo, setPixelInfo] = useState<{
    x: number;
    y: number;
    values: number[];
    coordinates?: [number, number];
    crs?: string;
  } | null>(null);

  const [output, setOutput] = useState<File | null>(null);
  const [outputAuxId, setOutputAuxId] = useState<string | null>(null);
  const [outputMeta, setOutputMeta] = useState<any | null>(null);
  const [outputTaskName, setOutputTaskName] = useState<string>("");
  const [outputIndexTag, setOutputIndexTag] = useState<string>("");
  const [report, setReport] = useState<any | null>(null);

  const [activeSourceAuxId, setActiveSourceAuxId] = useState<string | null>(null);
  const [pipeline, setPipeline] = useState<PipelineStep[]>([]);

  const [publishOpen, setPublishOpen] = useState(false);
  const [publishKind, setPublishKind] = useState<"raster" | "vector" | "asset">("raster");
  const [publishTitle, setPublishTitle] = useState("");
  const [publishYear, setPublishYear] = useState<string>(
    year && Number.isInteger(year) ? String(year) : String(new Date().getFullYear()),
  );
  const [publishSource, setPublishSource] = useState<string>("auto");
  const [publishVecAux, setPublishVecAux] = useState<{ auxId: string; name: string; uploading: boolean; error: string } | null>(null);
  const [publishing, setPublishing] = useState(false);
  const [publishMsg, setPublishMsg] = useState<{ text: string; bad: boolean } | null>(null);

  useEffect(() => {
    if (year && Number.isInteger(year)) setPublishYear(String(year));
  }, [year]);

  useEffect(() => {
    if (PUBLISH_TASKS.has(task.name)) {
      setPublishKind(task.name === "RegisterRasterWithGeoServer" ? "raster" : task.name === "UploadVectorToArcGISPortal" ? "asset" : "vector");
      setPublishMsg(null);
    }
  }, [task.name]);

  const uploadedVectorOptions = useMemo(() => {
    const out: Array<{ auxId: string; label: string }> = [];
    for (const st of Object.values(auxUploads)) {
      const main = st.files.find(f => /\.(shp|geojson|gpkg|json)$/i.test(f.name));
      if (main) out.push({auxId:main.auxId,label:main.name});
    }
    if (publishVecAux?.auxId) {
      out.unshift({ auxId: publishVecAux.auxId, label: `${publishVecAux.name} (已上传矢量)` });
    }
    return out;
  }, [auxUploads, publishVecAux]);

  const uploadPublishVector = () => {
    const inp = document.createElement("input");
    inp.type = "file";
    inp.multiple = true;
    inp.accept = ".shp,.shx,.dbf,.prj,.cpg,.geojson,.json,.gpkg";
    inp.onchange = async () => {
      const files = Array.from(inp.files || []);
      if (!files.length) return;
      const group = makeUuid();
      setPublishVecAux({ auxId: "", name: files.map((f) => f.name).join("、"), uploading: true, error: "" });
      try {
        for (const file of files) await uploadAuxFile(file,group);
        const lastId = group;
        setPublishVecAux({ auxId: lastId, name: files.map((f) => f.name).join("、"), uploading: false, error: "" });
        setPublishSource(`vector:${lastId}`);
        setPublishKind("vector");
      } catch (e: any) {
        setPublishVecAux({ auxId: "", name: "", uploading: false, error: e?.message || "矢量上传失败" });
      }
    };
    inp.click();
  };

  useEffect(() => {
    setPublishSource("auto");
    setPublishTitle("");
    setPublishMsg(null);
    setPublishOpen(false);
    setPublishVecAux(null);
  }, [ready]);

  const doPublish = async () => {
    if (!realProject || publishing) return;
    if (publishKind === "vector" && !/^(vector|artifact):/.test(publishSource)) {
      setPublishMsg({text:"请上传矢量文件或选择 GeoJSON 附件",bad:true});
      return;
    }
    const title = publishTitle.trim() || outputTaskName || taskLabel(task) || "分析成果";
    const yr = publishYear.trim();
    if (!/^\d{4}$/.test(yr) || Number(yr) < 1900 || Number(yr) > 2100) {
      setPublishMsg({ text: "请输入 1900—2100 之间的四位年份。", bad: true });
      return;
    }
    const body: Record<string, any> = {
      action: "publish",
      kind: publishKind,
      title,
      year: Number(yr),
      session,
      batch: ready,
    };
    if (publishSource === "output" && outputAuxId) {
      body.sourceAuxId = outputAuxId;
    } else if (publishSource === "auto" && outputAuxId) {
      body.sourceAuxId = outputAuxId;
    } else if (publishSource === "auto" && activeSourceAuxId) {
      body.sourceAuxId = activeSourceAuxId;
    } else if (publishSource.startsWith("vector:")) {
      body.vectorAuxId = publishSource.slice("vector:".length);
    } else if (publishSource.startsWith("artifact:")) {
      body.artifactId = publishSource.slice("artifact:".length);
    }
    setPublishing(true);
    setPublishMsg(null);
    try {
      const res = await fetch("/studio/results", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Studio": "1" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "本地成果发布失败");
      window.dispatchEvent(new Event("tj-results-changed"));
      const destLabel =
        publishKind === "raster"
          ? "田镜影像图层"
          : publishKind === "vector"
            ? "矢量图层"
            : "项目成果库";
      const okMsg = `已发布“${data?.item?.title || title}”（${yr} 年）到${destLabel}，请进入地图成果库查看或管理。`;
      setPublishMsg({ text: okMsg, bad: false });
      setStatus(okMsg);
    } catch (e: any) {
      setPublishMsg({ text: e?.message || "本地成果发布失败", bad: true });
    } finally {
      setPublishing(false);
    }
  };

  const renderPublishPanel = (inline = false) => {
    if (!realProject) return <p className="ts-hint">请进入真实项目后再发布成果。演示数据不会写入项目。</p>;
    const artifacts: ReportArtifact[] = Array.isArray(report?.artifacts) ? report.artifacts : [];
    return (
      <div className={inline ? "ts-publish-inline" : "ts-publish-card"} data-testid="ts-publish-panel">
        {!inline && (
          <div className="ts-publish-head">
            <strong>成果发布 · 容城县</strong>
            <button type="button" className="ts-chip-btn" onClick={() => setPublishOpen(false)} aria-label="关闭发布面板">
              <X size={14} />
            </button>
          </div>
        )}
        <p className="ts-hint">
          成果保存在本机，可在地图的「田镜成果库」查看和管理。
        </p>
        <label>
          发布目标
          <select
            data-testid="ts-publish-kind"
            value={publishKind}
            onChange={(e) => {
              const next=e.target.value as "raster" | "vector" | "asset";
              setPublishKind(next);
              setPublishMsg(null);
              if (next!=="vector" && publishSource.startsWith("vector:")) setPublishSource("auto");
            }}
          >
            <option value="raster">田镜影像图层</option>
            <option value="vector">田镜矢量图层</option>
            <option value="asset">田镜项目成果库</option>
          </select>
        </label>
        <label>
          成果来源
          <select
            data-testid="ts-publish-source"
            value={publishSource}
            onChange={(e) => {
              const v = e.target.value;
              setPublishMsg(null);
              setPublishSource(v);
              if (v.startsWith("vector:")) setPublishKind("vector");
              else if (v.startsWith("artifact:")) {
                const art = artifacts.find((a) => `artifact:${a.auxId}` === v);
                if (art && /\.geojson$/i.test(art.name)) setPublishKind("vector");
                else setPublishKind("asset");
              } else if (v === "output" || v === "preflight" || v === "auto") {
                if (publishKind !== "asset") setPublishKind("raster");
              }
            }}
          >
            <option value="auto">
              {outputAuxId ? "当前处理结果" : activeSourceAuxId ? "当前流水线输入" : "当前预检影像"}
            </option>
            {(outputAuxId || activeSourceAuxId) && <option value="preflight">原始预检影像</option>}
            {uploadedVectorOptions.map((v) => (
              <option key={v.auxId} value={`vector:${v.auxId}`}>
                矢量：{v.label}
              </option>
            ))}
            {artifacts.map((art) => (
              <option key={art.auxId} value={`artifact:${art.auxId}`}>
                附件：{art.name}
              </option>
            ))}
          </select>
        </label>
        <div className="ts-inline-actions">
          <button
            type="button"
            className="ts-chip-btn"
            disabled={publishing || publishVecAux?.uploading}
            onClick={uploadPublishVector}
          >
            <Upload size={12} /> 上传矢量组
          </button>
          {publishVecAux?.uploading && <small>上传中…</small>}
          {publishVecAux?.error && <small className="ts-aux-error">{publishVecAux.error}</small>}
        </div>
        <label>
          成果名称
          <input
            data-testid="ts-publish-title"
            placeholder="例如：2026 容城 NDVI 成果"
            value={publishTitle}
            onChange={(e) => setPublishTitle(e.target.value)}
          />
        </label>
        <label>
          年份
          <input
            data-testid="ts-publish-year"
            type="text"
            inputMode="numeric"
            maxLength={4}
            placeholder="1900-2100"
            value={publishYear}
            onChange={(e) => setPublishYear(e.target.value)}
          />
        </label>
        <button
          type="button"
          className="ts-go"
          data-testid="ts-publish-submit"
          disabled={publishing || !ready || publishVecAux?.uploading || working}
          onClick={() => void doPublish()}
        >
          <CheckCircle2 size={15} />
          {publishing ? "发布中…" : "确认发布"}
        </button>
        {publishMsg && (
          <div
            role="status"
            data-testid="ts-publish-status"
            className={publishMsg.bad ? "ts-aux-error" : "ts-publish-ok"}
          >
            {publishMsg.text}
          </div>
        )}
      </div>
    );
  };

  const image = kind === "imagery";
  const payload = { session, batch: ready };

  const toggleFavorite = (name: string) => {
    setFavorites((prev) => {
      const next = prev.includes(name) ? prev.filter((x) => x !== name) : [...prev, name];
      try {
        localStorage.setItem(FAV_KEY, JSON.stringify(next));
      } catch {
        // ignore storage quota errors
      }
      return next;
    });
  };

  const show = async (to: "image" | "accuracy" | "inventory") => {
    if (dlg.current && !dlg.current.open) dlg.current.showModal();
    setTab(to);
    if (acc.current && !acc.current.childNodes.length) {
      mountAccuracy(acc.current, classes);
    }
    try {
      const resp = await api("tools");
      const serverTasks: StudioTask[] = Array.isArray(resp.tasks) ? resp.tasks : [];
      const seen = new Set(LOCAL_TASKS.map((t) => t.name));
      const merged = [...LOCAL_TASKS, ...serverTasks.filter((t) => !seen.has(t.name))];
      setTools(merged);
      setServerTree(Array.isArray(resp.tree) && resp.tree.length > 0 ? catalogTree(resp.tree, merged) : null);
      setDesktop(Boolean(resp.desktop));
    } catch {
      setStatus("本机任务目录暂不可用，仍可使用内置处理与精度评价。");
    }
    if (to === "inventory") {
      void loadInventory();
    }
  };

  const loadInventory = async () => {
    setInventoryLoading(true);
    setInventoryError("");
    try {
      const resp = await api("inventory", {});
      setInventory({
        actions: Array.isArray(resp?.actions) ? resp.actions : [],
        results: resp?.results && typeof resp.results === "object" ? resp.results : {},
      });
    } catch (e: any) {
      setInventoryError(e?.message || "读取全功能清单失败");
    } finally {
      setInventoryLoading(false);
    }
  };

  const downloadArtifact = async (art: ReportArtifact) => {
    try {
      setStatus(`正在下载 ${art.name}…`);
      const r = await fetch("/studio/download", {
        method: "POST",
        headers: { "X-Studio": "1", "Content-Type": "application/json" },
        body: JSON.stringify({ auxId: art.auxId }),
      });
      if (!r.ok) {
        let msg = "下载失败";
        try {
          const err = await r.json();
          if (err?.error) msg = err.error;
        } catch {
          // ignore
        }
        throw Error(msg);
      }
      const blob = await r.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = art.name || "report_artifact";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setStatus(`已下载 ${art.name}`);
    } catch (e: any) {
      setStatus(e?.message || "下载失败");
    }
  };

  function select(t: StudioTask | undefined, i: PreviewInfo | null = info) {
    if (!t) return;
    setTab("image");
    setPublishSource("auto");
    setPublishMsg(null);
    setPublishTitle("");
    setTask(t);
    if (PUBLISH_TASKS.has(t.name)) return;
    setParams(getDefaultParamValues(t, i));
    setAuxUploads({});
    setOutput(null);
    setOutputAuxId(null);
    setOutputMeta(null);
    setOutputTaskName("");
    setOutputIndexTag("");
    setReport(null);
    setResultInfo(null);
    setViewMode("original");
    setStatus("");
    if (i) {
      setBands(
        t.name === "ndvi"
          ? ""
          : Array.from({ length: Math.min(i.count, 128) }, (_, j) => j + 1).join(","),
      );
    }
  }

  const preview = async (
    nextRgb?: number[] | null,
    nextStretch: string = stretch,
    sourceAux: string | null = activeSourceAuxId,
    isResultPreview = false,
  ): Promise<PreviewInfo | null> => {
    setStatus(isResultPreview ? "正在生成结果预览…" : "正在读取影像…");
    setWorking(true);
    try {
      const body: Record<string, any> = {
        ...payload,
        op: "preview",
        stretch: nextStretch,
      };
      if (nextRgb && nextRgb.length === 3) body.rgb = nextRgb;
      if (sourceAux) body.sourceAuxId = sourceAux;
      const i: PreviewInfo = await api("raster", body);
      if (isResultPreview) {
        setResultInfo(i);
      } else {
        setInfo(i);
        setRgb(i.bands);
        if (!nextRgb) {
          setWin([0, 0, i.width, i.height]);
          setZoom(1);
          setPan({ x: 0, y: 0 });
          if (!sourceAux) {
            select(LOCAL_TASKS[0], i);
          } else {
            // Sync bands and schema band/window params to the new chained input dimensions
            setBands((prevBands) => {
              if (task.name === "ndvi") return "";
              const valid = prevBands
                .split(/[,， ]+/)
                .map(Number)
                .filter((n) => Number.isInteger(n) && n >= 1 && n <= i.count);
              return valid.length > 0
                ? valid.join(",")
                : Array.from({ length: Math.min(i.count, 128) }, (_, j) => j + 1).join(",");
            });
            setParams((prevParams) => {
              if (!Array.isArray(task.schema)) return prevParams;
              const nextParams = { ...prevParams };
              for (const p of task.schema) {
                if (p.type === "subrect") {
                  nextParams[p.name] = [0, 0, i.width - 1, i.height - 1];
                } else if (p.type === "band_list" && typeof nextParams[p.name] === "string") {
                  const clamped = nextParams[p.name]
                    .split(/[,， ]+/)
                    .map(Number)
                    .filter((n: number) => Number.isInteger(n) && n >= 1 && n <= i.count);
                  nextParams[p.name] = clamped.length > 0 ? clamped.join(",") : "1";
                }
              }
              return nextParams;
            });
          }
        }
      }
      setStatus("");
      return i;
    } catch (e: any) {
      setStatus(e?.message || "预览失败");
      return null;
    } finally {
      setWorking(false);
    }
  };

  const launch = () => {
    setActiveSourceAuxId(null);
    setPipeline([]);
    setResultInfo(null);
    setViewMode("original");
    show("image");
    setCat("已接入");
    setText("");
    preview(null, stretch, null, false);
  };

  useEffect(() => {
    if (wait.current && !busy) {
      wait.current = false;
      if (ready) launch();
    }
  }, [ready, busy]);

  useEffect(() => {
    if (!ready) {
      setInfo(null);
      setResultInfo(null);
      setOutput(null);
      setOutputAuxId(null);
      setOutputMeta(null);
      setReport(null);
      setActiveSourceAuxId(null);
      setPipeline([]);
      setRgb([]);
    }
  }, [ready]);

  function start() {
    if (ready) launch();
    else {
      wait.current = true;
      run().then(() => {
        setTimeout(() => {
          wait.current = false;
        }, 300);
      });
    }
  }

  const original = async () => {
    try {
      await api("desktop");
      setStatus("已向本机发送 ENVI 5.6 启动请求，请在原版软件中打开文件。");
    } catch (e: any) {
      setStatus(e?.message || "启动桌面端失败");
    }
  };

  const handleAuxFiles = async (paramName: string, fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const files = Array.from(fileList);
    const group = makeUuid();
    setAuxUploads((prev) => ({
      ...prev,
      [paramName]: { group, files: [], uploading: true, error: "" },
    }));
    const uploaded: Array<{ name: string; auxId: string }> = [];
    try {
      for (const f of files) {
        const res = await uploadAuxFile(f, group);
        uploaded.push({ name: f.name, auxId: res.auxId });
      }
      setAuxUploads((prev) => ({
        ...prev,
        [paramName]: { group, files: uploaded, uploading: false, error: "" },
      }));
      setParams((prev) => ({
        ...prev,
        [paramName]: uploaded.length === 1 ? uploaded[0].auxId : group,
        [`${paramName}_group`]: group,
        [`${paramName}_files`]: uploaded,
      }));
      setOutput(null);
    } catch (e: any) {
      setAuxUploads((prev) => ({
        ...prev,
        [paramName]: {
          group,
          files: uploaded,
          uploading: false,
          error: e?.message || "上传失败",
        },
      }));
    }
  };

  const process = async () => {
    setWorking(true);
    setOutput(null);
    setOutputAuxId(null);
    setOutputMeta(null);
    setReport(null);
    setStatus("正在处理工作副本，请稍候…");
    try {
      const isDirectLocal = ["subset", "ndvi", "gain"].includes(task.name);
      const op =
        task.local || task.mode === "builtin"
          ? isDirectLocal
            ? task.name
            : "builtin"
          : "engine";

      const preparedParams: Record<string, any> = { ...params };
      if (Array.isArray(task.schema)) {
        for (const p of task.schema) {
          const val = preparedParams[p.name];
          if (p.type === "band_list" && typeof val === "string") {
            preparedParams[p.name] = val
              .split(/[,， ]+/)
              .map(Number)
              .filter((n) => Number.isFinite(n) && n > 0);
          } else if (p.type === "number_list" && typeof val === "string") {
            if (val.trim().startsWith("[")) {
              const matrix = JSON.parse(val);
              if (!Array.isArray(matrix) || !matrix.flat(Infinity).every(Number.isFinite)) {
                throw Error((p.label || p.name) + "需要数值数组");
              }
              preparedParams[p.name] = matrix;
              continue;
            }
            const values = val.trim().split(/[,， ]+/).filter(Boolean).map(Number);
            if (!values.every(Number.isFinite)) throw Error((p.label || p.name) + "含有无效数字");
            preparedParams[p.name] = values;
          } else if (p.type === "string_list" && typeof val === "string") {
            preparedParams[p.name] = val
              .split(/[,，\n]+/)
              .map((s) => s.trim())
              .filter(Boolean);
          }
        }
      }

      const body: Record<string, any> = {
        ...payload,
        op,
        name: task.name,
        params: preparedParams,
        window: win,
        bands: bands
          .split(/[,， ]+/)
          .map(Number)
          .filter((n) => Number.isFinite(n) && n > 0),
        gain: preparedParams.gain ?? 1,
        offset: preparedParams.offset ?? 0,
      };
      if (activeSourceAuxId) body.sourceAuxId = activeSourceAuxId;

      const resp = await api("raster", body);
      if (resp && resp.__isTiff) {
        const fileName = "TJ_" + task.name + "_" + Date.now() + ".tif";
        const file = new File([resp.blob], fileName, { type: resp.blob.type || "image/tiff" });
        const idxTag = resolveIndexTag(task, preparedParams);
        setOutput(file);
        setOutputAuxId(resp.auxId);
        setOutputMeta(resp.meta);
        setOutputTaskName(task.name);
        setOutputIndexTag(idxTag);
        setStatus(
          "处理完成 · " + (resp.blob.size / 1048576).toFixed(2) + " MB" + (resp.auxId ? " · 已生成预览" : ""),
        );
        if (resp.auxId) {
          try {
            const pInfo: PreviewInfo = await api("raster", {
              ...payload,
              sourceAuxId: resp.auxId,
              op: "preview",
              stretch,
            });
            setResultInfo(pInfo);
            setViewMode((cur) => (cur === "original" ? "result" : cur));
          } catch (e: any) {
            setStatus("处理完成，可下载成果。结果预览失败，" + (e?.message || "请检查影像格式"));
          }
        }
      } else {
        setReport(resp);
        setStatus("处理完成 · 已生成统计报表");
      }
    } catch (e: any) {
      setStatus(e?.message || "处理失败");
    } finally {
      setWorking(false);
    }
  };

  const applyResultAsNextInput = async () => {
    if (!outputAuxId || !output) return;
    const stepNum = pipeline.length + 1;
    const step: PipelineStep = {
      auxId: outputAuxId,
      name: outputTaskName || task.name,
      label: taskLabel(task),
      size: output.size,
      file: output,
      meta: outputMeta,
      indexTag: outputIndexTag,
    };
    const nextInfo = await preview(null, stretch, outputAuxId, false);
    if (!nextInfo) return;
    setPipeline((prev) => [...prev, step]);
    setActiveSourceAuxId(outputAuxId);
    setOutput(null);
    setOutputAuxId(null);
    setOutputMeta(null);
    setOutputTaskName("");
    setOutputIndexTag("");
    setReport(null);
    setResultInfo(null);
    setViewMode("original");
    setStatus(`已将「${step.label}」作为下一步输入（第 ${stepNum} 步，${nextInfo.count} 波段）`);
  };

  const revertToOriginal = async () => {
    const origInfo = await preview(null, stretch, null, false);
    if (!origInfo) return;
    setActiveSourceAuxId(null);
    setPipeline([]);
    setOutput(null);
    setOutputAuxId(null);
    setOutputMeta(null);
    setOutputTaskName("");
    setOutputIndexTag("");
    setReport(null);
    setResultInfo(null);
    setViewMode("original");
    setStatus("已切回原始预检影像");
  };

  const downloadOutput = () => {
    if (!output) return;
    const url = URL.createObjectURL(output);
    const a = document.createElement("a");
    a.href = url;
    a.download = output.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const exportViewPng = () => {
    const srcInfo = viewMode === "result" && resultInfo ? resultInfo : info;
    if (!srcInfo) {
      setStatus("当前无可导出的影像视图");
      return;
    }
    const img = new Image();
    img.onload = () => {
      const c = document.createElement("canvas");
      c.width = img.naturalWidth || srcInfo.width;
      c.height = img.naturalHeight || srcInfo.height;
      const ctx = c.getContext("2d");
      if (!ctx) return;
      ctx.drawImage(img, 0, 0);
      c.toBlob((blob) => {
        if (!blob) return;
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `TJ_view_${Date.now()}.png`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        setStatus("已导出当前视图 PNG");
      }, "image/png");
    };
    img.src = "data:image/png;base64," + srcInfo.image;
  };

  const handleImagePixelClick = async (
    e: React.MouseEvent<HTMLImageElement>,
    useResult: boolean,
  ) => {
    if (!pixelMode) return;
    e.stopPropagation();
    const targetInfo = useResult ? resultInfo : info;
    if (!targetInfo) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const natW = e.currentTarget.naturalWidth || targetInfo.width;
    const natH = e.currentTarget.naturalHeight || targetInfo.height;
    const elemRatio = rect.width / Math.max(rect.height, 1);
    const natRatio = natW / Math.max(natH, 1);
    let drawW = rect.width;
    let drawH = rect.height;
    let offX = 0;
    let offY = 0;
    if (natRatio > elemRatio) {
      drawH = rect.width / natRatio;
      offY = (rect.height - drawH) / 2;
    } else {
      drawW = rect.height * natRatio;
      offX = (rect.width - drawW) / 2;
    }
    const rx = (e.clientX - rect.left - offX) / Math.max(drawW, 1);
    const ry = (e.clientY - rect.top - offY) / Math.max(drawH, 1);
    const px = Math.max(0, Math.min(targetInfo.width - 1, Math.floor(rx * targetInfo.width)));
    const py = Math.max(0, Math.min(targetInfo.height - 1, Math.floor(ry * targetInfo.height)));
    try {
      const body: Record<string, any> = {
        ...payload,
        op: "pixel",
        x: px,
        y: py,
      };
      const srcAux = useResult ? outputAuxId : activeSourceAuxId;
      if (srcAux) body.sourceAuxId = srcAux;
      const res = await api("raster", body);
      setPixelInfo(res);
      setStatus(
        `像元 (${res.x}, ${res.y})：${Array.isArray(res.values) ? res.values.join(", ") : ""}`,
      );
    } catch (err: any) {
      setStatus(err?.message || "像元值查询失败");
    }
  };

  const uiActions: Record<string, { label: string; run: () => void }> = {
    "ui_menu:ToolBars/Zoom/ZoomIn": {
      label: "放大",
      run: () => {
        setTab("image");
        setZoom((z) => Math.min(z * 1.25, 8));
      },
    },
    "ui_menu:ToolBars/Zoom/ZoomOut": {
      label: "缩小",
      run: () => {
        setTab("image");
        setZoom((z) => Math.max(z / 1.25, 0.2));
      },
    },
    "ui_menu:ToolBars/Zoom/ZoomFull": {
      label: "缩放至全图",
      run: () => {
        setTab("image");
        setZoom(1);
        setPan({ x: 0, y: 0 });
      },
    },
    "ui_menu:ToolBars/Manipulators/ViewPan": {
      label: "平移模式",
      run: () => {
        setTab("image");
        setPixelMode(false);
        setStatus("已切换为拖拽平移模式");
      },
    },
    "ui_menu:ToolBars/Manipulators/ViewZoom": {
      label: "缩放视图",
      run: () => {
        setTab("image");
        setZoom((z) => Math.min(z * 1.25, 8));
      },
    },
    "ui_menu:ToolBars/Manipulators/ViewCrosshair": {
      label: "像元取值",
      run: () => {
        setTab("image");
        setPixelMode(true);
        setStatus("已开启像元取值模式，请点击影像");
      },
    },
    "ui_menu:ToolBars/File/ChipFromDisplay": {
      label: "导出视图PNG",
      run: () => {
        setTab("image");
        exportViewPng();
      },
    },
    "ui_menu:Menus/File/ExportViewTo/ExportViewToImage": {
      label: "导出视图PNG",
      run: () => {
        setTab("image");
        exportViewPng();
      },
    },
    "ui_menu:Menus/Display/ViewSwipe": {
      label: "卷帘对比",
      run: () => {
        setTab("image");
        setViewMode(resultInfo ? "swipe" : "original");
      },
    },
    "ui_menu:Menus/Views/OneView": {
      label: "单视图",
      run: () => {
        setTab("image");
        setViewMode("original");
      },
    },
    "ui_menu:Menus/Views/TwoVerticalViews": {
      label: "双屏对比",
      run: () => {
        setTab("image");
        setViewMode(resultInfo ? "split" : "original");
      },
    },
    "ctx_layermgr:ContextMenus/ViewGroup/TurnAllOn": {
      label: "显示图层",
      run: () => {
        setTab("image");
        setLeftTab("contents");
        setShowOrigLayer(true);
        setShowResultLayer(true);
      },
    },
    "ctx_layermgr:ContextMenus/ViewGroup/TurnAllOff": {
      label: "隐藏图层",
      run: () => {
        setTab("image");
        setLeftTab("contents");
        setShowOrigLayer(false);
        setShowResultLayer(false);
      },
    },
  };

  const findTask = (...names: string[]): StudioTask | undefined =>
    names.map((n) => tools.find((t) => t.name === n)).find(Boolean);

  const groups = useMemo(
    () => [...new Set(tools.map((t) => t.category).filter(Boolean) as string[])],
    [tools],
  );

  const matchesFilter = (t: StudioTask): boolean => {
    const scopeOk =
      cat === "全部"
        ? true
        : cat === "已接入"
          ? Boolean(t.enabled)
          : cat === "内置极速"
            ? Boolean(t.local || t.mode === "builtin")
            : cat === "ENVI 5.6 引擎"
              ? Boolean(t.enabled && !t.local && t.mode !== "builtin")
              : cat === "常用收藏"
                ? favorites.includes(t.name)
                : t.category === cat;
    if (!scopeOk) return false;
    if (!text.trim()) return true;
    const hay = [t.display, t.name, t.en, CN_MAP[t.name], t.category].join(" ").toLowerCase();
    return hay.includes(text.trim().toLowerCase());
  };

  const hits = useMemo(() => tools.filter(matchesFilter), [tools, cat, text, favorites]);
  const treeRoots = useMemo(
    () => (serverTree && serverTree.length > 0 ? serverTree : buildFallbackTree(tools)),
    [serverTree, tools],
  );

  const renderToolRow = (t: StudioTask, index: number) => {
    const badge = engineBadge(t);
    const isFav = favorites.includes(t.name);
    return (
      <div className="ts-tool-row" key={t.name + "-" + index}>
        <button
          type="button"
          className="ts-tool-btn"
          disabled={working}
          aria-pressed={task.name === t.name}
          onClick={() => select(t)}
        >
          <span>{taskLabel(t)}</span>
          <small>
            {t.en || t.name} · {badge.text}
          </small>
        </button>
        <button
          type="button"
          className={`ts-fav-btn${isFav ? " is-fav" : ""}`}
          title={isFav ? "取消收藏" : "收藏工具"}
          onClick={() => toggleFavorite(t.name)}
        >
          <Star size={12} fill={isFav ? "currentColor" : "none"} />
        </button>
      </div>
    );
  };

  const renderTreeNode = (node: TreeNode, pathKey: string): React.ReactNode => {
    const directTasks = (node.tasks || []).filter(matchesFilter);
    const childNodes = node.children || [];
    const totalMatches = collectTreeTasks(node).filter(matchesFilter).length;
    if (totalMatches === 0) return null;
    const isCollapsed = Boolean(collapsedFolders[pathKey]);
    return (
      <div className="ts-tree-folder" key={pathKey}>
        <div
          className="ts-tree-folder-head"
          onClick={() =>
            setCollapsedFolders((prev) => ({ ...prev, [pathKey]: !prev[pathKey] }))
          }
        >
          {isCollapsed ? <ChevronRight size={13} /> : <ChevronDown size={13} />}
          {isCollapsed ? <Folder size={13} /> : <FolderOpen size={13} />}
          <span>{node.label || node.name}</span>
          <span className="ts-tree-folder-count">{totalMatches}</span>
        </div>
        {!isCollapsed && (
          <div className="ts-tree-children">
            {childNodes.map((c, idx) => renderTreeNode(c, `${pathKey}/${c.name}-${idx}`))}
            {directTasks.map(renderToolRow)}
          </div>
        )}
      </div>
    );
  };

  const ribbonButtons = (items: Array<[any, string, StudioTask | "accuracy" | undefined]>) =>
    items.map(([Icon, label, target]) => (
      <button
        key={label}
        type="button"
        disabled={!target || working}
        aria-pressed={
          target === "accuracy"
            ? tab === "accuracy"
            : Boolean(target && task.name === target.name)
        }
        onClick={() => (target === "accuracy" ? setTab("accuracy") : select(target))}
      >
        <Icon size={20} />
        <span>{label}</span>
      </button>
    ));

  const handleCanvasWheel = (e: React.WheelEvent) => {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
    setZoom((z) => Math.max(0.2, Math.min(8, z * factor)));
  };

  const handleCanvasMouseDown = (e: React.MouseEvent) => {
    if (e.button !== 0 && e.button !== 1) return;
    if ((e.target as HTMLElement).closest("input,button,select")) return;
    dragRef.current = { x: e.clientX, y: e.clientY, ox: pan.x, oy: pan.y };
    setDragging(true);
  };

  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      if (!dragRef.current) return;
      setPan({
        x: dragRef.current.ox + (e.clientX - dragRef.current.x),
        y: dragRef.current.oy + (e.clientY - dragRef.current.y),
      });
    };
    const onUp = () => {
      if (dragRef.current) {
        dragRef.current = null;
        setDragging(false);
      }
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, []);

  const currentImgSrc = info ? "data:image/png;base64," + info.image : "";
  const resultImgSrc = resultInfo ? "data:image/png;base64," + resultInfo.image : "";
  const stageStyle: React.CSSProperties = {
    transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
  };

  const activeBadge = engineBadge(task);
  const currentBandCount = info?.count || 4;

  const renderSchemaControl = (p: StudioTaskParam) => {
    const val = params[p.name];
    const labelText = p.label || p.name;
    const setVal = (next: any) => {
      setParams((prev) => ({ ...prev, [p.name]: next }));
      setOutput(null);
    };

    if (p.type === "select" && Array.isArray(p.options)) {
      return (
        <label key={p.name}>
          {labelText}
          <select value={val ?? ""} onChange={(e) => setVal(e.target.value)}>
            {p.options.map((opt) => {
              const ov = typeof opt === "string" ? opt : opt.value;
              const ol = typeof opt === "string" ? opt : opt.label;
              return (
                <option key={String(ov)} value={ov}>
                  {ol}
                </option>
              );
            })}
          </select>
        </label>
      );
    }

    if (p.type === "boolean") {
      return (
        <label key={p.name} className="ts-checkbox-label">
          <input
            type="checkbox"
            checked={Boolean(val)}
            onChange={(e) => setVal(e.target.checked)}
          />
          <span>{labelText}</span>
        </label>
      );
    }

    if (p.type === "integer" || p.type === "number") {
      return (
        <label key={p.name}>
          {labelText}
          <input
            type="number"
            min={p.min}
            max={p.max}
            step={p.step ?? (p.type === "integer" ? 1 : "any")}
            value={val ?? ""}
            onChange={(e) =>
              setVal(e.target.value === "" ? "" : e.target.valueAsNumber)
            }
          />
        </label>
      );
    }

    if (p.type === "band_list") {
      const curStr = Array.isArray(val) ? val.join(",") : String(val ?? "");
      return (
        <div key={p.name} style={{ marginBottom: 8 }}>
          <label style={{ marginBottom: 2 }}>
            {labelText}
            <input
              value={curStr}
              placeholder="例如 1,2,3"
              onChange={(e) => setVal(e.target.value)}
            />
          </label>
          <div className="ts-chips">
            {Array.from({ length: Math.min(currentBandCount, 12) }, (_, i) => (
              <button
                key={i}
                type="button"
                className="ts-chip-btn"
                onClick={() => {
                  const next = curStr.trim() ? `${curStr.trim()},${i + 1}` : String(i + 1);
                  setVal(next);
                }}
              >
                B{i + 1}
              </button>
            ))}
          </div>
        </div>
      );
    }

    if (p.type === "number_list" || p.type === "string_list") {
      const curStr = Array.isArray(val) ? (Array.isArray(val[0]) ? JSON.stringify(val) : val.join(",")) : String(val ?? "");
      return (
        <label key={p.name}>
          {labelText}
          <input
            value={curStr}
              placeholder={p.type === "number_list" ? "逗号分隔数值或 [[1,2],[3,4]]" : "逗号分隔文本"}
            onChange={(e) => setVal(e.target.value)}
          />
        </label>
      );
    }

    if (p.type === "subrect") {
      const rect: number[] =
        Array.isArray(val) && val.length === 4
          ? val
          : info
            ? [0, 0, info.width - 1, info.height - 1]
            : [0, 0, 0, 0];
      return (
        <div key={p.name} style={{ marginBottom: 8 }}>
          <div className="ts-inline-actions">
            <span style={{ fontSize: 12, fontWeight: 500 }}>{labelText}</span>
            {info && (
              <button
                type="button"
                className="ts-chip-btn"
                  onClick={() => setVal([0, 0, info.width - 1, info.height - 1])}
              >
                填入全图
              </button>
            )}
          </div>
          <div className="ts-grid">
              {["起始列", "起始行", "结束列（含）", "结束行（含）"].map((lbl, idx) => (
              <label key={lbl} style={{ marginBottom: 0 }}>
                {lbl}
                <input
                  type="number"
                  value={rect[idx]}
                  onChange={(e) => {
                    const next = rect.map((n, j) => (j === idx ? +e.target.value : n));
                    setVal(next);
                  }}
                />
              </label>
            ))}
          </div>
        </div>
      );
    }

    if (p.type === "secondary_raster" || p.type === "vector_file") {
      const up = auxUploads[p.name];
      const accept =
        p.type === "vector_file"
          ? ".pts,.osm,.shp,.dbf,.shx,.prj,.cpg,.geojson,.json,.xml,.txt,.gpkg,.las,.laz,.roi,.sli,.hdr,.avi,.mp4,.csv,.rfc,.efc,.h5,.nc,.hdf,.hdf5,.tif,.tiff,.dat,.img,.dsr"
          : ".rpb,.tif,.tiff,.dat,.hdr,.img,.xml,.txt,.gpkg,.las,.laz,.roi,.sli,.avi,.mp4";
      return (
        <div key={p.name} style={{ marginBottom: 8 }}>
          <label style={{ marginBottom: 2 }}>
            {labelText}
            <input
              type="file"
              multiple
              accept={accept}
              onChange={(e) => void handleAuxFiles(p.name, e.target.files)}
            />
          </label>
          {up?.uploading && <small className="ts-hint">正在上传辅助文件…</small>}
          {up && !up.uploading && !up.error && up.files.length > 0 && (
            <div className="ts-aux-list">
              <Upload size={11} /> 已上传 {up.files.length} 个文件：{up.files.map((f) => f.name).join("、")}
            </div>
          )}
          {up?.error && <div className="ts-aux-error">{up.error}</div>}
        </div>
      );
    }

    // Default text / band_math formula builder
    const isBandMath = task.name === "band_math" && (p.name === "expression" || p.name === "formula" || p.type === "text");
    return (
      <div key={p.name} style={{ marginBottom: 8 }}>
        <label style={{ marginBottom: 2 }}>
          {labelText}
          {isBandMath ? (
            <textarea
              value={String(val ?? "")}
              placeholder="例如 (b4-b3)/(b4+b3)"
              onChange={(e) => setVal(e.target.value)}
            />
          ) : (
            <input
              value={String(val ?? "")}
              onChange={(e) => setVal(e.target.value)}
            />
          )}
        </label>
        {isBandMath && (
          <div className="ts-chips">
            {Array.from({ length: Math.min(currentBandCount, 8) }, (_, i) => (
              <button
                key={`b${i + 1}`}
                type="button"
                className="ts-chip-btn"
                onClick={() => setVal(`${String(val ?? "")}b${i + 1}`)}
              >
                b{i + 1}
              </button>
            ))}
            {[
              ["NDVI", "(b4-b3)/(b4+b3)"],
              ["NDWI", "(b2-b4)/(b2+b4)"],
              ["NDBI", "(b5-b4)/(b5+b4)"],
              ["+", "+"],
              ["-", "-"],
              ["*", "*"],
              ["/", "/"],
            ].map(([lbl, expr]) => (
              <button
                key={lbl}
                type="button"
                className="ts-chip-btn"
                onClick={() =>
                  setVal(lbl.length > 1 ? expr : `${String(val ?? "")}${expr}`)
                }
              >
                {lbl}
              </button>
            ))}
          </div>
        )}
      </div>
    );
  };

  return (
    <>
      <div className="iw-row tj-studio-buttons">
        {image && (
          <button
            type="button"
            data-testid="studio-open"
            disabled={disabled}
            className="iw-btn"
            onClick={start}
          >
            影像预处理…
          </button>
        )}
        <button
          type="button"
          data-testid="accuracy-open"
          className="iw-btn"
          onClick={() => show("accuracy")}
        >
          精度评价…
        </button>
        {image && <small>无需处理时，直接预检并保存原图。</small>}
      </div>

      <dialog
        className="tjs"
        ref={dlg}
        onKeyDown={(e) => e.stopPropagation()}
        onCancel={(e) => {
          if (working) e.preventDefault();
        }}
      >
        <header>
          <span className="ts-brand">
            <Globe size={17} />
            田镜遥感工作台
          </span>
          <div className="ts-title-meta">
            <span className="ts-filename">{info?.name || "本机项目"}</span>
            <span className={`ts-stage-pill${activeSourceAuxId ? " is-chained" : ""}`}>
              {activeSourceAuxId
                ? `流水线第 ${pipeline.length} 步结果`
                : "原始影像"}
            </span>
          </div>
          <div className="ts-header-actions">
            <button
              type="button"
              className="ts-publish-entry-btn"
              data-testid="ts-publish-open"
              disabled={!ready || working || !realProject}
              onClick={() => {
                setPublishMsg(null);
                if (PUBLISH_TASKS.has(task.name)) {setTab("image");return;}
                setPublishSource("auto");
                setPublishKind("raster");
                setPublishOpen(true);
              }}
              title="发布到本地地图成果库"
            >
              <CheckCircle2 size={13} /> 成果发布
            </button>
            {activeSourceAuxId && (
              <button
                type="button"
                disabled={working}
                onClick={() => void revertToOriginal()}
                title="切回原始预检影像"
              >
                <RotateCcw size={13} /> 切回原图
              </button>
            )}
            <button
              type="button"
              disabled={!desk}
              onClick={original}
              title="打开原版 ENVI 5.6"
            >
              <FolderOpen size={14} /> 打开原版 ENVI 5.6
            </button>
            <button
              type="button"
              className="ts-close-btn"
              disabled={working}
              title="返回导入"
              onClick={() => dlg.current?.close()}
            >
              <X size={16} />
            </button>
          </div>
        </header>

        <nav>
          {image && info && (
            <button
              type="button"
              aria-pressed={tab === "image"}
              onClick={() => setTab("image")}
            >
              影像处理
            </button>
          )}
          <button
            type="button"
            aria-pressed={tab === "accuracy"}
            onClick={() => setTab("accuracy")}
          >
            精度评价
          </button>
          <button
            type="button"
            data-testid="ts-inventory-tab"
            aria-pressed={tab === "inventory"}
            onClick={() => {
              setTab("inventory");
              if (!inventory && !inventoryLoading) void loadInventory();
            }}
          >
            全功能清单
          </button>
          {tab === "image" && (
            <>
              <span className="ts-nav-sep" />
              {[
                ["home", "常用/预处理"],
                ["spectral", "光谱与波段运算"],
                ["classify", "分类与变化"],
                ["filter", "滤波与几何"],
                ["view", "视图与对比"],
              ].map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  aria-pressed={ribbonTab === key}
                  onClick={() => setRibbonTab(key as any)}
                >
                  {label}
                </button>
              ))}
            </>
          )}
        </nav>

        <div className="ts-accuracy" hidden={tab !== "accuracy"} ref={acc} />

        {tab === "inventory" && (() => {
          const actions = inventory?.actions ?? [];
          const results = inventory?.results ?? {};
          const resolveStatus = (a: InventoryAction): "passed" | "alternative" | "local_only" | "failed" | "blocked" | "untested" => {
            const st = results[a.task_name || a.id]?.status;
            return st === "passed" || st === "alternative" || st === "local_only" || st === "failed" || st === "blocked" ? st : "untested";
          };
          const counts = { total: actions.length, passed: 0, alternative: 0, local_only: 0, failed: 0, blocked: 0, untested: 0 };
          for (const a of actions) {
            counts[resolveStatus(a)] += 1;
          }
          const q = inventoryQuery.trim().toLowerCase();
          const filteredActions = actions.filter((a) => {
            const st = resolveStatus(a);
            if (inventoryStatusFilter !== "all" && st !== inventoryStatusFilter) return false;
            if (!q) return true;
            const hay = [a.id, a.label, a.en, a.path, a.task_name, a.note].join(" ").toLowerCase();
            return hay.includes(q);
          });
          return (
            <section className="ts-inventory" data-testid="ts-inventory-panel">
              <div className="ts-inv-toolbar">
                <div className="ts-inv-stats">
                    <span className="ts-inv-chip">菜单及工具条目 {counts.total}</span>
                  <span className="ts-inv-chip is-passed">已通过 {counts.passed}</span>
                  <span className="ts-inv-chip is-alternative">替代已测 {counts.alternative}</span>
                  <span className="ts-inv-chip is-local">仅本地验证 {counts.local_only}</span>
                  <span className="ts-inv-chip is-failed">失败 {counts.failed}</span>
                  <span className="ts-inv-chip is-blocked">阻塞 {counts.blocked}</span>
                  <span className="ts-inv-chip is-untested">未测 {counts.untested}</span>
                </div>
                <div className="ts-inv-controls">
                  <div className="ts-search-box">
                    <Search size={13} />
                    <input
                      data-testid="ts-inventory-search"
                      placeholder="搜索名称 / 英文 / 路径 / 任务名"
                      value={inventoryQuery}
                      onChange={(e) => setInventoryQuery(e.target.value)}
                    />
                  </div>
                  <select
                    data-testid="ts-inventory-status-filter"
                    value={inventoryStatusFilter}
                    onChange={(e) => setInventoryStatusFilter(e.target.value as any)}
                  >
                    <option value="all">全部状态</option>
                    <option value="passed">已通过</option>
                    <option value="alternative">替代已测</option>
                    <option value="local_only">仅本地验证</option>
                    <option value="failed">失败</option>
                    <option value="blocked">阻塞</option>
                    <option value="untested">未测</option>
                  </select>
                  <button
                    type="button"
                    className="ts-chip-btn"
                    data-testid="ts-inventory-refresh"
                    disabled={inventoryLoading}
                    onClick={() => void loadInventory()}
                  >
                    <RotateCcw size={12} /> {inventoryLoading ? "刷新中…" : "刷新清单"}
                  </button>
                </div>
              </div>
              {inventoryError && (
                <div className="ts-inv-error" role="alert">
                  {inventoryError}
                </div>
              )}
              <div className="ts-inv-table-wrap">
                <table className="ts-inv-table">
                  <thead>
                    <tr>
                      <th>功能名称</th>
                      <th>ENVI 路径</th>
                      <th>关联任务</th>
                      <th>实测状态</th>
                      <th>耗时 / 说明</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredActions.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="ts-inv-empty">
                          {inventoryLoading ? "正在加载全功能清单…" : "暂无匹配的清单项"}
                        </td>
                      </tr>
                    ) : (
                      filteredActions.map((a) => {
                        const st = resolveStatus(a);
                        const meta = INVENTORY_STATUS_META[st];
                        const res = results[a.task_name || a.id];
                        const matched = a.task_name
                          ? tools.find((t) => t.name === a.task_name)
                          : undefined;
                        return (
                          <tr key={a.id}>
                            <td>
                              <strong>{a.label}</strong>
                              {a.en && <small className="ts-inv-sub">{a.en}</small>}
                            </td>
                            <td className="ts-inv-path">{a.path}</td>
                            <td className="ts-inv-task">{a.task_name || "—"}</td>
                            <td>
                              <span className={`ts-inv-badge ${meta.cls}`}>
                                {meta.label}
                              </span>
                            </td>
                            <td className="ts-inv-detail">
                              {typeof res?.seconds === "number" ? `${res.seconds.toFixed(2)}s · ` : ""}
                              {res?.detail || a.note || (st === "untested" ? "尚未实测" : "—")}
                            </td>
                            <td>
                                {matched?.enabled && info ? (
                                <button
                                  type="button"
                                  className="ts-chip-btn"
                                  onClick={() => select(matched)}
                                >
                                  打开参数
                                </button>
                                ) : uiActions[a.id] && info ? (
                                <button
                                  type="button"
                                  className="ts-chip-btn"
                                  data-testid={`ts-inv-ui-${a.id}`}
                                  onClick={() => uiActions[a.id].run()}
                                >
                                  {uiActions[a.id].label}
                                </button>
                              ) : (
                                  matched?.enabled || uiActions[a.id] ? (
                                    <span className="ts-inv-sub">请先预检影像</span>
                                  ) : (
                                    <button type="button" className="ts-chip-btn" disabled={!desk}
                                      title="启动本机 ENVI，按清单路径手动选择功能" onClick={original}>启动原版</button>
                                  )
                              )}
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>
            </section>
          );
        })()}

        {tab === "image" && (
          <>
            <div className="ts-ribbon">
              {ribbonTab === "home" && (
                <>
                  <div className="ts-ribbon-group">
                    <div className="ts-ribbon-group-body">
                      {ribbonButtons([
                        [Scan, "裁剪与组合", findTask("subset") || LOCAL_TASKS[0]],
                        [SlidersHorizontal, "辐射定标", findTask("RadiometricCalibration")],
                        [Globe, "大气校正", findTask("QUAC", "DarkSubtractionCorrection")],
                      ])}
                    </div>
                    <div className="ts-ribbon-group-title">预处理</div>
                  </div>
                  <div className="ts-ribbon-group">
                    <div className="ts-ribbon-group-body">
                      {ribbonButtons([
                        [Calculator, "波段运算", findTask("band_math")],
                        [Layers, "植被指数", findTask("ndvi") || LOCAL_TASKS[1]],
                        [Sparkles, "光谱指数", findTask("spectral_index")],
                        [BarChart3, "主成分PCA", findTask("pca")],
                      ])}
                    </div>
                    <div className="ts-ribbon-group-title">光谱与变换</div>
                  </div>
                  <div className="ts-ribbon-group">
                    <div className="ts-ribbon-group-body">
                      {ribbonButtons([
                        [Filter, "中值滤波", findTask("MedianFilter")],
                        [Grid3x3, "非监督分类", findTask("unsupervised_classify")],
                        [Table2, "精度评价", "accuracy"],
                      ])}
                    </div>
                    <div className="ts-ribbon-group-title">滤波与评价</div>
                  </div>
                </>
              )}

              {ribbonTab === "spectral" && (
                <div className="ts-ribbon-group">
                  <div className="ts-ribbon-group-body">
                    {ribbonButtons([
                      [Calculator, "波段运算", findTask("band_math")],
                      [Layers, "植被指数", findTask("ndvi") || LOCAL_TASKS[1]],
                      [Sparkles, "光谱指数", findTask("spectral_index")],
                      [BarChart3, "主成分PCA", findTask("pca")],
                      [SlidersHorizontal, "增益和偏移", findTask("gain") || LOCAL_TASKS[2]],
                    ])}
                  </div>
                  <div className="ts-ribbon-group-title">光谱与波段运算</div>
                </div>
              )}

              {ribbonTab === "classify" && (
                <div className="ts-ribbon-group">
                  <div className="ts-ribbon-group-body">
                    {ribbonButtons([
                      [Grid3x3, "非监督分类", findTask("unsupervised_classify")],
                      [Layers, "监督分类", findTask("supervised_classify")],
                      [Filter, "分类后处理", findTask("classification_post")],
                      [Columns2, "变化检测", findTask("change_builtin")],
                      [Table2, "精度评价", "accuracy"],
                    ])}
                  </div>
                  <div className="ts-ribbon-group-title">分类与精度评价</div>
                </div>
              )}

              {ribbonTab === "filter" && (
                <div className="ts-ribbon-group">
                  <div className="ts-ribbon-group-body">
                    {ribbonButtons([
                      [Filter, "中值滤波", findTask("MedianFilter")],
                      [SlidersHorizontal, "空间滤波", findTask("filter_builtin")],
                      [Globe, "重投影", findTask("reproject_resample")],
                      [Layers, "叠加与镶嵌", findTask("layer_stack_builtin")],
                      [Scan, "裁剪与组合", findTask("subset") || LOCAL_TASKS[0]],
                    ])}
                  </div>
                  <div className="ts-ribbon-group-title">滤波与几何</div>
                </div>
              )}

              {ribbonTab === "view" && (
                <div className="ts-ribbon-group">
                  <div className="ts-ribbon-group-body">
                    <button
                      type="button"
                      aria-pressed={viewMode === "original"}
                      onClick={() => setViewMode("original")}
                    >
                      <ImageIcon size={20} />
                      <span>原图</span>
                    </button>
                    <button
                      type="button"
                      disabled={!resultInfo}
                      aria-pressed={viewMode === "result"}
                      onClick={() => setViewMode("result")}
                    >
                      <Layers size={20} />
                      <span>处理结果</span>
                    </button>
                    <button
                      type="button"
                      disabled={!resultInfo}
                      aria-pressed={viewMode === "split"}
                      onClick={() => setViewMode("split")}
                    >
                      <Columns2 size={20} />
                      <span>双屏并排</span>
                    </button>
                    <button
                      type="button"
                      disabled={!resultInfo}
                      aria-pressed={viewMode === "swipe"}
                      onClick={() => setViewMode("swipe")}
                    >
                      <SplitSquareHorizontal size={20} />
                      <span>卷帘对比</span>
                    </button>
                  </div>
                  <div className="ts-ribbon-group-title">视图与对比</div>
                </div>
              )}

              <div className="ts-ribbon-group" style={{ marginLeft: "auto" }}>
                <div className="ts-ribbon-display">
                  <div className="ts-ribbon-display-row ts-ribbon-rgb">
                    <span>RGB</span>
                    {info &&
                      rgb.map((v, j) => (
                        <select
                          key={j}
                          aria-label={"RGB"[j] + " 通道"}
                          value={v}
                          disabled={working}
                          onChange={(e) => {
                            const nextRgb = rgb.map((b, k) => (k === j ? +e.target.value : b));
                            void preview(nextRgb, stretch, activeSourceAuxId, false);
                          }}
                        >
                          {Array.from({ length: info.count }, (_, k) => (
                            <option key={k} value={k + 1}>
                              {k + 1}
                            </option>
                          ))}
                        </select>
                      ))}
                  </div>
                  <div className="ts-ribbon-display-row ts-ribbon-stretch">
                    <span>拉伸</span>
                    <select
                      aria-label="显示拉伸方式"
                      value={stretch}
                      disabled={working || !info}
                      onChange={async (e) => {
                        const next = e.target.value;
                        setStretch(next);
                        await preview(rgb.length === 3 ? rgb : null, next, activeSourceAuxId, false);
                        if (outputAuxId) {
                          await preview(null, next, outputAuxId, true);
                        }
                      }}
                    >
                      {STRETCH_OPTIONS.map((o) => (
                        <option key={o.value} value={o.value}>
                          {o.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>
                <div className="ts-ribbon-group-title">显示与拉伸</div>
              </div>
            </div>

            {pipeline.length > 0 && (
              <div className="ts-pipeline-bar">
                <GitBranch size={13} />
                <span>流水线：</span>
                <span className="ts-pipeline-step">原始影像</span>
                {pipeline.map((step, i) => (
                  <React.Fragment key={step.auxId}>
                    <ArrowRight size={12} />
                    <span
                      className={`ts-pipeline-step${i === pipeline.length - 1 ? " is-current" : ""}`}
                    >
                      {i + 1}. {step.label}
                    </span>
                  </React.Fragment>
                ))}
              </div>
            )}

            <div className="ts-main">
              {/* 左侧停靠面板：Toolbox / Contents */}
              <aside className="ts-panel">
                <div className="ts-panel-tabs">
                  <button
                    type="button"
                    aria-pressed={leftTab === "toolbox"}
                    onClick={() => setLeftTab("toolbox")}
                  >
                    <Cpu size={13} /> 工具箱
                  </button>
                  <button
                    type="button"
                    aria-pressed={leftTab === "contents"}
                    onClick={() => setLeftTab("contents")}
                  >
                    <Layers size={13} /> 内容
                  </button>
                </div>

                {leftTab === "toolbox" ? (
                  <>
                    <div className="ts-filter">
                      <div className="ts-search-box">
                        <Search size={13} />
                        <input
                          placeholder="搜索中英文工具名称"
                          value={text}
                          onChange={(e) => {
                            setText(e.target.value);
                            if (e.target.value) setCat("全部");
                          }}
                        />
                      </div>
                      <div className="ts-filter-row">
                        <select value={cat} onChange={(e) => setCat(e.target.value)}>
                          {[
                            "已接入",
                            "全部",
                            "内置极速",
                            "ENVI 5.6 引擎",
                            "常用收藏",
                            ...groups,
                          ].map((c) => (
                            <option key={c} value={c}>
                              {c}
                            </option>
                          ))}
                        </select>
                        <button
                          type="button"
                          className="ts-icon-btn"
                          title={treeMode ? "切换平铺列表" : "切换树形目录"}
                          aria-pressed={treeMode}
                          onClick={() => setTreeMode((m) => !m)}
                        >
                          {treeMode ? <List size={14} /> : <FolderOpen size={14} />}
                        </button>
                      </div>
                    </div>
                    <div className="ts-tools">
                      {treeMode
                        ? treeRoots.map((node, i) => renderTreeNode(node, `${node.name}-${i}`))
                        : hits.map(renderToolRow)}
                    </div>
                  </>
                ) : (
                  <div className="ts-contents">
                    <div className={`ts-layer-card${!resultInfo ? " is-active" : ""}`}>
                      <div className="ts-layer-head">
                        <button
                          type="button"
                          className="ts-icon-btn"
                          style={{ width: 22, height: 22 }}
                          onClick={() => setShowOrigLayer((v) => !v)}
                        >
                          {showOrigLayer ? <Eye size={12} /> : <EyeOff size={12} />}
                        </button>
                        <span>{activeSourceAuxId ? "当前步骤输入影像" : "原始输入影像"}</span>
                      </div>
                      {info ? (
                        <>
                          <div className="ts-layer-meta">
                            {info.name}
                            <br />
                            {info.width} × {info.height} · {info.count} 波段 · {info.dtype}
                            <br />
                            {info.crs}
                          </div>
                          {Array.isArray(info.stats) && info.stats.length > 0 && (
                            <table className="ts-stats-table">
                              <caption>预览采样统计</caption>
                              <thead>
                                <tr>
                                  <th>波段</th>
                                  <th>最小</th>
                                  <th>最大</th>
                                  <th>均值</th>
                                </tr>
                              </thead>
                              <tbody>
                                {info.stats.map((s) => (
                                  <tr key={s.band}>
                                    <td>B{s.band}</td>
                                    <td>{s.min?.toFixed(2) ?? "—"}</td>
                                    <td>{s.max?.toFixed(2) ?? "—"}</td>
                                    <td>{s.mean?.toFixed(2) ?? "—"}</td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          )}
                        </>
                      ) : (
                        <div className="ts-layer-meta">尚未加载影像</div>
                      )}
                    </div>

                    {resultInfo && (
                      <div className="ts-layer-card is-active">
                        <div className="ts-layer-head">
                          <button
                            type="button"
                            className="ts-icon-btn"
                            style={{ width: 22, height: 22 }}
                            onClick={() => setShowResultLayer((v) => !v)}
                          >
                            {showResultLayer ? <Eye size={12} /> : <EyeOff size={12} />}
                          </button>
                          <span>处理结果图层</span>
                        </div>
                        <div className="ts-layer-meta">
                          {output?.name || resultInfo.name}
                          <br />
                          {resultInfo.width} × {resultInfo.height} · {resultInfo.count} 波段 · {resultInfo.dtype}
                        </div>
                        <div className="ts-layer-slider">
                          <span>透明度</span>
                          <input
                            type="range"
                            min={0}
                            max={1}
                            step={0.05}
                            value={resultOpacity}
                            onChange={(e) => setResultOpacity(+e.target.value)}
                          />
                          <span>{Math.round(resultOpacity * 100)}%</span>
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </aside>

              {/* 中央交互遥感视窗 */}
              <div className="ts-view">
                <div className="ts-view-toolbar">
                  <button
                    type="button"
                    title="放大"
                    onClick={() => setZoom((z) => Math.min(z * 1.25, 8))}
                  >
                    <ZoomIn size={15} />
                  </button>
                  <button
                    type="button"
                    title="缩小"
                    onClick={() => setZoom((z) => Math.max(z / 1.25, 0.2))}
                  >
                    <ZoomOut size={15} />
                  </button>
                  <button
                    type="button"
                    title="全图复位"
                    onClick={() => {
                      setZoom(1);
                      setPan({ x: 0, y: 0 });
                    }}
                  >
                    <Maximize size={15} />
                  </button>
                  <span>{Math.round(zoom * 100)}%</span>
                  <span className="ts-view-sep" />
                  <button
                    type="button"
                    aria-pressed={viewMode === "original"}
                    onClick={() => setViewMode("original")}
                  >
                    原图
                  </button>
                  <button
                    type="button"
                    disabled={!resultInfo}
                    aria-pressed={viewMode === "result"}
                    onClick={() => setViewMode("result")}
                  >
                    处理结果
                  </button>
                  <button
                    type="button"
                    disabled={!resultInfo}
                    aria-pressed={viewMode === "split"}
                    onClick={() => setViewMode("split")}
                  >
                    <Columns2 size={13} /> 双屏
                  </button>
                  <button
                    type="button"
                    disabled={!resultInfo}
                    aria-pressed={viewMode === "swipe"}
                    onClick={() => setViewMode("swipe")}
                  >
                    <SplitSquareHorizontal size={13} /> 卷帘
                  </button>
                  <span className="ts-view-sep" />
                  <button
                    type="button"
                    data-testid="ts-pixel-toggle"
                    aria-pressed={pixelMode}
                    title="开启后点击影像查询像元值"
                    onClick={() => {
                      setPixelMode((m) => !m);
                      setPixelInfo(null);
                    }}
                  >
                    <Scan size={13} /> 像元值
                  </button>
                  <button
                    type="button"
                    data-testid="ts-export-png"
                    disabled={!info && !resultInfo}
                    title="导出当前视图 PNG"
                    onClick={exportViewPng}
                  >
                    <Download size={13} /> 导出PNG
                  </button>
                  {viewMode === "swipe" && resultInfo && (
                    <div className="ts-swipe-control">
                      <span>卷帘 {swipePos}%</span>
                      <input
                        type="range"
                        min={0}
                        max={100}
                        value={swipePos}
                        onChange={(e) => setSwipePos(+e.target.value)}
                      />
                    </div>
                  )}
                </div>

                <div
                  className={`ts-canvas${dragging ? " is-dragging" : ""}`}
                  onWheel={handleCanvasWheel}
                  onMouseDown={handleCanvasMouseDown}
                >
                  {viewMode === "split" && info && resultInfo ? (
                    <div className="ts-split-grid">
                      <div className="ts-split-pane">
                        <span className="ts-pane-badge">
                          {activeSourceAuxId ? `步骤 ${pipeline.length} 输入` : "原始影像"}
                        </span>
                        <div className="ts-stage" style={stageStyle}>
                          {showOrigLayer && <img src={currentImgSrc} alt="原始影像预览" />}
                        </div>
                      </div>
                      <div className="ts-split-pane">
                        <span className="ts-pane-badge">处理结果</span>
                        <div className="ts-stage" style={stageStyle}>
                          {showResultLayer && (
                            <img
                              src={resultImgSrc}
                              alt="处理结果预览"
                              style={{ opacity: resultOpacity }}
                            />
                          )}
                        </div>
                      </div>
                    </div>
                  ) : viewMode === "swipe" && info && resultInfo ? (
                    <div className="ts-swipe-wrap">
                      <span className="ts-pane-badge">卷帘对比：{swipePos}%</span>
                      <div className="ts-swipe-layer">
                        <div className="ts-stage" style={stageStyle}>
                          {showOrigLayer && <img src={currentImgSrc} alt="原始影像预览" />}
                        </div>
                      </div>
                      <div
                        className="ts-swipe-layer"
                        style={{ clipPath: `inset(0 0 0 ${swipePos}%)` }}
                      >
                        <div className="ts-stage" style={stageStyle}>
                          {showResultLayer && (
                            <img
                              src={resultImgSrc}
                              alt="处理结果预览"
                              style={{ opacity: resultOpacity }}
                            />
                          )}
                        </div>
                      </div>
                      <div className="ts-swipe-line" style={{ left: `${swipePos}%` }} />
                    </div>
                  ) : (
                    <div className="ts-stage" style={stageStyle}>
                      {viewMode === "result" && resultInfo ? (
                        <img
                          src={resultImgSrc}
                          alt="处理结果预览"
                          style={{
                            opacity: showResultLayer ? resultOpacity : 0.1,
                            pointerEvents: pixelMode ? "auto" : "none",
                            cursor: pixelMode ? "crosshair" : "inherit",
                          }}
                          onClick={(e) => void handleImagePixelClick(e, true)}
                        />
                      ) : info ? (
                        <img
                          src={currentImgSrc}
                          alt="原始影像预览"
                          style={{
                            opacity: showOrigLayer ? 1 : 0.1,
                            pointerEvents: pixelMode ? "auto" : "none",
                            cursor: pixelMode ? "crosshair" : "inherit",
                          }}
                          onClick={(e) => void handleImagePixelClick(e, false)}
                        />
                      ) : null}
                    </div>
                  )}
                </div>

                <div className="ts-view-status">
                  <span>
                    {info
                      ? `${info.width} × ${info.height}　${info.count} 波段　${info.dtype}　${info.crs}`
                      : "等待加载影像"}
                  </span>
                  {pixelInfo && (
                    <span data-testid="ts-pixel-info">
                      像元({pixelInfo.x},{pixelInfo.y}) = [
                      {Array.isArray(pixelInfo.values) ? pixelInfo.values.join(", ") : ""}]
                    </span>
                  )}
                  <span>
                    拉伸：{STRETCH_OPTIONS.find((s) => s.value === stretch)?.label}
                  </span>
                </div>
              </div>

              {/* 右侧：地理处理 Geoprocessing */}
              <aside className="ts-panel">
                <div className="ts-panel-head">
                  <span>地理处理　Geoprocessing</span>
                  <PanelRight size={14} />
                </div>
                <div className="ts-form" key={task.name}>
                  <div className="ts-gp-header">
                    <div className="ts-gp-breadcrumb">
                      {PUBLISH_TASKS.has(task.name) ? "田镜 / 成果发布" : (task.breadcrumb || task.category || "工具箱")+" / "+task.name}
                    </div>
                    <div className="ts-gp-title">
                      <strong>{taskLabel(task)}</strong>
                      <span className={`ts-engine-badge ${activeBadge.cls}`}>
                        {activeBadge.text}
                      </span>
                    </div>
                    <small style={{ color: "#627d98" }}>{task.en || task.name}</small>
                    {task.description && <p className="ts-hint">{task.description}</p>}
                  </div>

                  {PUBLISH_TASKS.has(task.name) ? (
                    renderPublishPanel(true)
                  ) : !task.enabled ? (
                    <p className="ts-hint">
                      该任务请在原版 ENVI 工具箱中按上方英文名称查找，网页端暂未接入。
                    </p>
                  ) : (
                    <fieldset disabled={working || !info}>
                      {["subset", "ndvi", "gain"].includes(task.name) ? (
                        <>
                          <label>
                            {task.name === "ndvi"
                              ? "近红外、红光波段号（按顺序）"
                              : "输出波段号（逗号分隔）"}
                            <input
                              data-testid="ts-bands"
                              value={bands}
                              onChange={(e) => {
                                setBands(e.target.value);
                                setOutput(null);
                              }}
                            />
                          </label>
                          {task.name === "gain" &&
                            ["增益", "偏移"].map((l, j) => (
                              <label key={j}>
                                {l}
                                <input
                                  type="number"
                                  value={params[j ? "offset" : "gain"] ?? 1 - j}
                                  onChange={(e) => {
                                    setParams({
                                      ...params,
                                      [j ? "offset" : "gain"]: e.target.valueAsNumber,
                                    });
                                    setOutput(null);
                                  }}
                                />
                              </label>
                            ))}
                          <div className="ts-inline-actions">
                            <span style={{ fontSize: 12, fontWeight: 500 }}>裁剪窗口</span>
                            {info && (
                              <button
                                type="button"
                                className="ts-chip-btn"
                                onClick={() => setWin([0, 0, info.width, info.height])}
                              >
                                填入全图
                              </button>
                            )}
                          </div>
                          <div className="ts-grid">
                            {win.map((v, i) => (
                              <label key={i} style={{ marginBottom: 0 }}>
                                {["起始列 (0)", "起始行 (0)", "宽度 px", "高度 px"][i]}
                                <input
                                  type="number"
                                  value={v}
                                  onChange={(e) => {
                                    setWin(win.map((n, j) => (j === i ? +e.target.value : n)));
                                    setOutput(null);
                                  }}
                                />
                              </label>
                            ))}
                          </div>
                          <p className="ts-hint">
                            {task.name === "ndvi"
                              ? "请使用可比的反射率波段，分母为零时标记无效。"
                              : task.name === "gain"
                                ? "输出 = 原值 × 增益 + 偏移。系数请按产品元数据填写。"
                                : "输入波段号从 1 开始。RGB 显示设置不改变输出。"}
                          </p>
                        </>
                      ) : Array.isArray(task.schema) && task.schema.length > 0 ? (
                        task.schema.map((p) => renderSchemaControl(p))
                      ) : (
                        <>
                          {Object.entries(task.params || {}).map(([k, vs]) => (
                            <label key={k}>
                              {k}
                              <select
                                value={params[k] ?? ""}
                                onChange={(e) => {
                                  setParams({ ...params, [k]: e.target.value });
                                  setOutput(null);
                                }}
                              >
                                {(vs as string[]).map((v) => (
                                  <option key={v} value={v}>
                                    {v}
                                  </option>
                                ))}
                              </select>
                            </label>
                          ))}
                          <p className="ts-hint">
                            本机 ENVI 引擎运行整景，需要有效许可、匹配的数据和传感器元数据。
                          </p>
                        </>
                      )}

                      <button
                        data-testid="ts-run"
                        type="button"
                        className="ts-go"
                        disabled={!ready}
                        onClick={process}
                      >
                        <Play size={15} />
                        运行
                      </button>
                    </fieldset>
                  )}

                  {output && (
                    <div style={{ marginTop: 6 }}>
                      {outputAuxId && (
                        <button
                          type="button"
                          className="ts-secondary-btn"
                          onClick={() => void applyResultAsNextInput()}
                        >
                          <ArrowRight size={14} /> 以此结果作为下一步输入
                        </button>
                      )}
                      <button
                        type="button"
                        className="ts-secondary-btn"
                        onClick={downloadOutput}
                      >
                        <Download size={14} /> 下载成果 TIF
                      </button>
                      <button
                        type="button"
                        className="ts-go"
                        data-testid="ts-import"
                        onClick={() => {
                          dlg.current?.close();
                          receive(output, outputIndexTag || (task.name === "ndvi" ? "NDVI" : ""));
                          setTimeout(
                            () =>
                              (
                                document.querySelector(
                                  '[data-testid="import-preflight-btn"]',
                                ) as HTMLElement | null
                              )?.click(),
                            50,
                          );
                        }}
                      >
                        <CheckCircle2 size={15} />
                        送回导入并预检
                      </button>
                    </div>
                  )}

                  {outputMeta && (
                    <div className="ts-meta-card">
                      <h4>处理摘要（X-Studio-Meta）</h4>
                      <pre className="ts-meta-pre">
                        {JSON.stringify(outputMeta, null, 2)}
                      </pre>
                    </div>
                  )}

                  {report && (
                    <div className="ts-meta-card">
                      <h4>统计报表结果</h4>
                      {Array.isArray(report.artifacts) && report.artifacts.length > 0 && (
                        <div className="ts-artifact-list">
                          {report.artifacts.map((art: ReportArtifact) => (
                            <button
                              key={art.auxId}
                              type="button"
                              className="ts-secondary-btn"
                              onClick={() => void downloadArtifact(art)}
                            >
                              <Download size={14} /> 下载 {art.name}
                            </button>
                          ))}
                        </div>
                      )}
                      <pre className="ts-meta-pre">
                        {JSON.stringify(report, null, 2)}
                      </pre>
                    </div>
                  )}
                </div>
              </aside>
            </div>
          </>
        )}

        {publishOpen && (
          <div className="ts-publish-backdrop" onClick={() => setPublishOpen(false)}>
            <div onClick={(e) => e.stopPropagation()}>{renderPublishPanel(false)}</div>
          </div>
        )}

        <footer role="status">
          <span>{status || "本机处理　·　原始文件保持不变"}</span>
          <span>
            {pipeline.length > 0
              ? `流水线：${pipeline.length} 步`
              : info
                ? `输入：${info.name}`
                : "就绪"}
          </span>
        </footer>
      </dialog>
    </>
  );
}
