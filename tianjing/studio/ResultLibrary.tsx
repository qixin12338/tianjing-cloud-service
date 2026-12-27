import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArchiveRestore,
  Download,
  Eye,
  EyeOff,
  FolderArchive,
  LocateFixed,
  RefreshCw,
  Search,
  Trash2,
  X,
} from "lucide-react";
import "./result-library.css";

export type ResultKind = "raster" | "vector" | "asset";

export interface ResultItem {
  id: string;
  kind: ResultKind;
  title: string;
  year: number;
  created: string;
  visible: boolean;
  bounds: [number, number, number, number] | null;
  filename: string;
  size: number;
  summary: string;
  withdrawn?: boolean;
}

const KIND_LABELS: Record<ResultKind, string> = {
  raster: "栅格",
  vector: "矢量",
  asset: "附件",
};

const RESULTS_CHANGED_EVENT = "tj-results-changed";
const RESULT_FOCUS_EVENT = "tj-result-focus";

function formatSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function formatDate(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function postResults(body: Record<string, unknown>): Promise<Response> {
  const resp = await fetch("/studio/results", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Studio": "1",
    },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    let message = `请求失败（${resp.status}）`;
    try {
      const err = await resp.json();
      if (err && typeof err.error === "string" && err.error.trim()) {
        message = err.error;
      }
    } catch {
      // ignore non-json error body
    }
    throw new Error(message);
  }
  return resp;
}

export default function ResultLibrary() {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<ResultItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  const [tab, setTab] = useState<"active" | "trash">("active");
  const [search, setSearch] = useState("");
  const [kindFilter, setKindFilter] = useState<"all" | ResultKind>("all");
  const [yearFilter, setYearFilter] = useState<string>("all");
  const [confirmWithdrawId, setConfirmWithdrawId] = useState<string | null>(null);
  const [adding,setAdding] = useState(false);
  const [target,setTarget] = useState<ResultKind>("raster");
  const [files,setFiles] = useState<File[]>([]);
  const [title,setTitle] = useState("");
  const [year,setYear] = useState(String(new Date().getFullYear()));
  const [sending,setSending] = useState(false);
  async function publishFiles(){
    if (sending || !files.length || !title.trim()) return;
    setSending(true);
    setError("");
    try {
      const group=crypto.randomUUID();
      for (const file of files) {
        const res=await fetch("/studio/aux",{method:"POST",headers:{"X-Studio":"1","X-Aux-Group":group,"X-Aux-Name":encodeURIComponent(file.name)},body:file});
        if(!res.ok)throw Error((await res.json()).error || "上传失败");
      }
      const key={vector:"vectorAuxId",raster:"sourceAuxId",asset:"fileAuxId"}[target];
      const {item}=await (await postResults({action:"publish",kind:target,title,year:Number(year),[key]:group})).json();
      setFiles([]); setTitle(""); setAdding(false); setTab("active");
      setSearch("");setKindFilter("all");setYearFilter("all");
      setStatus("已发布 "+item.title);
      emitChanged();
      if(item.bounds)window.dispatchEvent(new CustomEvent(RESULT_FOCUS_EVENT,{detail:item}));
    } catch(err) {
      setError(err instanceof Error ? err.message : "发布失败");
    } finally { setSending(false); }
  }

  const loadList = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    setError("");
    try {
      const resp = await postResults({ action: "list" });
      const data = await resp.json();
      const list = Array.isArray(data?.items) ? (data.items as ResultItem[]) : [];
      setItems(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载成果列表失败");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadList(false);
  }, [loadList]);

  useEffect(() => {
    const onChanged = () => {
      void loadList(true);
    };
    window.addEventListener(RESULTS_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(RESULTS_CHANGED_EVENT, onChanged);
  }, [loadList]);

  const activeCount = useMemo(
    () => items.filter((item) => !item.withdrawn).length,
    [items],
  );
  const trashCount = useMemo(
    () => items.filter((item) => Boolean(item.withdrawn)).length,
    [items],
  );

  const years = useMemo(() => {
    const uniq = new Set<number>();
    for (const item of items) {
      if (Number.isFinite(item.year)) uniq.add(item.year);
    }
    return Array.from(uniq).sort((a, b) => b - a);
  }, [items]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return items.filter((item) => {
      const isTrash = Boolean(item.withdrawn);
      if (tab === "trash" ? !isTrash : isTrash) return false;
      if (kindFilter !== "all" && item.kind !== kindFilter) return false;
      if (yearFilter !== "all" && String(item.year) !== yearFilter) return false;
      if (q) {
        const hay = `${item.title} ${item.filename} ${item.summary} ${item.year}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [items, tab, kindFilter, yearFilter, search]);

  const emitChanged = () => {
    window.dispatchEvent(new Event(RESULTS_CHANGED_EVENT));
  };

  const handleToggleVisible = async (item: ResultItem) => {
    const nextVisible = !item.visible;
    setBusyId(item.id);
    setError("");
    setStatus("");
    try {
      await postResults({ action: "visibility", id: item.id, visible: nextVisible });
      setItems((prev) =>
        prev.map((it) => (it.id === item.id ? { ...it, visible: nextVisible } : it)),
      );
      setStatus(nextVisible ? `已显示：${item.title}` : `已隐藏：${item.title}`);
      emitChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "切换显隐失败");
    } finally {
      setBusyId(null);
    }
  };

  const handleLocate = async (item: ResultItem) => {
    setBusyId(item.id);
    setError("");
    setStatus("");
    try {
      let target = item;
      if (!item.visible) {
        await postResults({ action: "visibility", id: item.id, visible: true });
        target = { ...item, visible: true };
        setItems((prev) =>
          prev.map((it) => (it.id === item.id ? target : it)),
        );
        emitChanged();
      }
      window.dispatchEvent(new CustomEvent<ResultItem>(RESULT_FOCUS_EVENT, { detail: target }));
      setStatus(`已定位：${item.title}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "定位成果失败");
    } finally {
      setBusyId(null);
    }
  };

  const handleDownload = async (item: ResultItem) => {
    setBusyId(item.id);
    setError("");
    setStatus("");
    try {
      const resp = await postResults({ action: "download", id: item.id });
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = item.filename || `${item.title || "result"}.bin`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setStatus(`已开始下载：${item.filename || item.title}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "下载失败");
    } finally {
      setBusyId(null);
    }
  };

  const handleWithdraw = async (item: ResultItem) => {
    setBusyId(item.id);
    setError("");
    setStatus("");
    try {
      await postResults({ action: "withdraw", id: item.id });
      setConfirmWithdrawId(null);
      setItems((prev) =>
        prev.map((it) => (it.id === item.id ? { ...it, withdrawn: true, visible: false } : it)),
      );
      setStatus(`已撤下至回收站：${item.title}`);
      emitChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "撤下失败");
    } finally {
      setBusyId(null);
    }
  };

  const handleRestore = async (item: ResultItem) => {
    setBusyId(item.id);
    setError("");
    setStatus("");
    try {
      await postResults({ action: "restore", id: item.id });
      setItems((prev) =>
        prev.map((it) => (it.id === item.id ? { ...it, withdrawn: false } : it)),
      );
      setStatus(`已恢复成果：${item.title}`);
      emitChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "恢复失败");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="tj-reslib-root">
      <button
        type="button"
        className={`tj-reslib-trigger${open ? " is-open" : ""}`}
        data-testid="results-open"
        aria-expanded={open}
        aria-controls="tj-reslib-panel"
        onClick={() => {
          const next = !open;
          setOpen(next);
          if (next) void loadList(false);
        }}
      >
        <FolderArchive size={15} />
        <span>田镜成果库</span>
        <span className="tj-reslib-badge">{activeCount}</span>
      </button>

      {open && (
        <section
          id="tj-reslib-panel"
          className="tj-reslib-panel"
          role="dialog"
          aria-label="田镜成果库"
          data-testid="results-panel"
        >
          <header className="tj-reslib-head">
            <div className="tj-reslib-title">
              <FolderArchive size={15} />
              <span>田镜成果库</span>
              <span className="tj-reslib-proj">容城县</span>
            </div>
            <div className="tj-reslib-head-actions">
              <button
                type="button"
                className="tj-reslib-icon-btn"
                title="刷新列表"
                aria-label="刷新列表"
                disabled={loading}
                onClick={() => void loadList(false)}
              >
                <RefreshCw size={14} className={loading ? "tj-reslib-spin" : ""} />
              </button>
              <button
                type="button"
                className="tj-reslib-icon-btn"
                title="关闭面板"
                aria-label="关闭面板"
                onClick={() => {
                  setOpen(false);
                  setConfirmWithdrawId(null);
                }}
              >
                <X size={15} />
              </button>
            </div>
          </header>

          {adding ? <form className="tj-reslib-add" onSubmit={e=>{e.preventDefault(); void publishFiles();}}>
            <label>发布目标
              <select disabled={sending} value={target} onChange={e=>{setTarget(e.target.value as ResultKind);setFiles([]);setTitle("");setError("");}}>
                <option value="raster">田镜影像图层</option>
                <option value="vector">田镜矢量图层</option>
                <option value="asset">项目成果文件</option>
              </select>
            </label>
            <label>{target==="vector"?"GeoJSON、GPKG 或同选 SHP、SHX、DBF、PRJ":target==="raster"?"带坐标系的 GeoTIFF":"CSV、TXT、JSON、GeoJSON、GeoTIFF 或 GPKG"}
              <input key={target} disabled={sending} type="file" data-testid="results-file" required multiple={target==="vector"}
                accept={target==="vector"?".geojson,.json,.gpkg,.shp,.shx,.dbf,.prj,.cpg":target==="raster"?".tif,.tiff":".csv,.txt,.json,.geojson,.tif,.tiff,.gpkg"}
                onChange={e=>{const f=Array.from(e.target.files || []); setFiles(f); setTitle(f[0]?.name.replace(/\.[^.]+$/,"").slice(0,100) || "");}}/>
            </label>
            <label>成果名称<input required maxLength={100} disabled={sending} value={title} onChange={e=>setTitle(e.target.value)}/></label>
            <label>年份<input type="number" min={1900} max={2100} required disabled={sending} value={year} onChange={e=>setYear(e.target.value)}/></label>
            <div className="tj-reslib-actions">
              <button className="tj-reslib-btn is-active" disabled={sending || !files.length || !title.trim()}>{sending?"发布中…":"确认发布"}</button>
              <button className="tj-reslib-btn" type="button" disabled={sending} onClick={()=>{setFiles([]);setAdding(false);setError("");}}>取消</button>
            </div>
          </form> : <>
          <div className="tj-reslib-tabs">
            <button type="button" className="tj-reslib-btn is-active" data-testid="results-create" onClick={()=>{setAdding(true);setError("");setStatus("");setFiles([]);setTitle("");}}>＋ 发布</button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "active"}
              data-testid="results-tab-active"
              className={`tj-reslib-tab${tab === "active" ? " is-active" : ""}`}
              onClick={() => {
                setTab("active");
                setConfirmWithdrawId(null);
              }}
            >
              已发布 ({activeCount})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "trash"}
              data-testid="results-tab-trash"
              className={`tj-reslib-tab${tab === "trash" ? " is-active" : ""}`}
              onClick={() => {
                setTab("trash");
                setConfirmWithdrawId(null);
              }}
            >
              回收站 ({trashCount})
            </button>
          </div>

          <div className="tj-reslib-filters">
            <label className="tj-reslib-search">
              <Search size={13} />
              <input
                type="search"
                data-testid="results-search"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="搜索名称、文件名或摘要"
              />
            </label>
            <select
              data-testid="results-kind"
              aria-label="按类别筛选"
              value={kindFilter}
              onChange={(e) => setKindFilter(e.target.value as "all" | ResultKind)}
            >
              <option value="all">全部类别</option>
              <option value="raster">栅格</option>
              <option value="vector">矢量</option>
              <option value="asset">附件</option>
            </select>
            <select
              data-testid="results-year"
              aria-label="按年份筛选"
              value={yearFilter}
              onChange={(e) => setYearFilter(e.target.value)}
            >
              <option value="all">全部年份</option>
              {years.map((y) => (
                <option key={y} value={String(y)}>
                  {y}
                </option>
              ))}
            </select>
          </div>

          </>}
          {error && (
            <div className="tj-reslib-msg is-error" role="alert">
              {error}
            </div>
          )}
          {!error && status && (
            <div className="tj-reslib-msg is-info" role="status">
              {status}
            </div>
          )}

          <div className="tj-reslib-list" style={adding?{display:"none"}:undefined}>
            {loading && items.length === 0 ? (
              <div className="tj-reslib-empty">正在读取本地成果…</div>
            ) : filtered.length === 0 ? (
              <div className="tj-reslib-empty">
                {tab === "trash" ? "回收站暂无撤下成果" : "暂无匹配的已发布成果"}
              </div>
            ) : (
              filtered.map((item) => {
                const isBusy = busyId === item.id;
                const confirming = confirmWithdrawId === item.id;
                return (
                  <article
                    key={item.id}
                    className={`tj-reslib-card${item.withdrawn ? " is-withdrawn" : ""}`}
                    data-testid={`result-item-${item.id}`}
                  >
                    <div className="tj-reslib-card-top">
                      <span className={`tj-reslib-kind is-${item.kind}`}>
                        {KIND_LABELS[item.kind] ?? item.kind}
                      </span>
                      <strong className="tj-reslib-card-title" title={item.title}>
                        {item.title}
                      </strong>
                      <span className="tj-reslib-year">{item.year}</span>
                    </div>

                    {item.summary && (
                      <p className="tj-reslib-summary">{item.summary}</p>
                    )}

                    <div className="tj-reslib-meta">
                      <span title={item.filename}>{item.filename}</span>
                      <span>{formatSize(item.size)}</span>
                      {item.created && <span>{formatDate(item.created)}</span>}
                    </div>

                    <div className="tj-reslib-actions">
                      {!item.withdrawn ? (
                        <>
                          {item.kind!=="asset" && <><button
                            type="button"
                            className={`tj-reslib-btn${item.visible ? " is-active" : ""}`}
                            disabled={isBusy}
                            onClick={() => void handleToggleVisible(item)}
                            title={item.visible ? "在地图上隐藏" : "在地图上显示"}
                          >
                            {item.visible ? <Eye size={13} /> : <EyeOff size={13} />}
                            <span>{item.visible ? "隐藏" : "显示"}</span>
                          </button>
                          <button
                            type="button"
                            className="tj-reslib-btn"
                            disabled={isBusy || !item.bounds}
                            onClick={() => void handleLocate(item)}
                            title={item.bounds ? "先显示并定位到成果范围" : "该成果无空间范围信息"}
                          >
                            <LocateFixed size={13} />
                            <span>定位</span>
                          </button></>}
                          <button
                            type="button"
                            className="tj-reslib-btn"
                            disabled={isBusy}
                            onClick={() => void handleDownload(item)}
                            title="下载成果文件"
                          >
                            <Download size={13} />
                            <span>下载</span>
                          </button>
                          <button
                            type="button"
                            className="tj-reslib-btn is-danger"
                            disabled={isBusy}
                            onClick={() => setConfirmWithdrawId(confirming ? null : item.id)}
                            title="撤下到回收站"
                          >
                            <Trash2 size={13} />
                            <span>撤下</span>
                          </button>
                        </>
                      ) : (
                        <>
                          <button
                            type="button"
                            className="tj-reslib-btn is-active"
                            disabled={isBusy}
                            onClick={() => void handleRestore(item)}
                            title="从回收站恢复"
                          >
                            <ArchiveRestore size={13} />
                            <span>恢复</span>
                          </button>
                          <button
                            type="button"
                            className="tj-reslib-btn"
                            disabled={isBusy}
                            onClick={() => void handleDownload(item)}
                            title="下载成果文件"
                          >
                            <Download size={13} />
                            <span>下载</span>
                          </button>
                        </>
                      )}
                    </div>

                    {confirming && !item.withdrawn && (
                      <div className="tj-reslib-confirm" role="alertdialog" aria-label="确认撤下">
                        <span>确认将「{item.title}」撤下至回收站？可在回收站恢复。</span>
                        <div className="tj-reslib-confirm-btns">
                          <button
                            type="button"
                            className="tj-reslib-btn is-danger-solid"
                            disabled={isBusy}
                            onClick={() => void handleWithdraw(item)}
                          >
                            确认撤下
                          </button>
                          <button
                            type="button"
                            className="tj-reslib-btn"
                            disabled={isBusy}
                            onClick={() => setConfirmWithdrawId(null)}
                          >
                            取消
                          </button>
                        </div>
                      </div>
                    )}
                  </article>
                );
              })
            )}
          </div>
        </section>
      )}
    </div>
  );
}
