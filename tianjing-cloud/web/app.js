"use strict";

/* 田镜独立云端版前端（原生 JS，离线图标，零 innerHTML，严格遵循 CONTRACT.md） */
(() => {
  const SVG_NS = "http://www.w3.org/2000/svg";

  const ICON_PATHS = {
    brand: ["M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3z", "M12 12l8-4.5", "M12 12v9", "M12 12L4 7.5"],
    overview: ["M3 3h7v7H3z", "M14 3h7v7h-7z", "M14 14h7v7h-7z", "M3 14h7v7H3z"],
    projects: ["M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z"],
    files: ["M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z", "M14 2v6h6"],
    jobs: ["M13 2L3 14h7l-1 8 10-12h-7l1-8z"],
    users: ["M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2", "M9 7a4 4 0 100 8 4 4 0 000-8z", "M23 21v-2a4 4 0 00-3-3.87", "M16 3.13a4 4 0 010 7.75"],
    logs: ["M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2", "M9 5a2 2 0 012-2h2a2 2 0 012 2", "M9 12h6", "M9 16h4"],
    refresh: ["M21 12a9 9 0 11-2.64-6.36", "M21 3v6h-6"],
    upload: ["M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4", "M17 8l-5-5-5 5", "M12 3v12"],
    download: ["M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4", "M7 10l5 5 5-5", "M12 15V3"],
    trash: ["M3 6h18", "M8 6V4a1 1 0 011-1h6a1 1 0 011 1v2", "M19 6l-1 14a2 2 0 01-2 2H8a2 2 0 01-2-2L5 6"],
    restore: ["M3 12a9 9 0 109-9 9.75 9.75 0 00-6.74 2.74L3 8", "M3 3v5h5"],
    plus: ["M12 5v14", "M5 12h14"],
    logout: ["M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4", "M16 17l5-5-5-5", "M21 12H9"],
    menu: ["M3 6h18", "M3 12h18", "M3 18h18"],
    shield: ["M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"],
    up: ["M18 15l-6-6-6 6"],
    down: ["M6 9l6 6 6-6"],
    x: ["M18 6L6 18", "M6 6l12 12"],
    check: ["M20 6L9 17l-5-5"],
    wrench: ["M14.7 6.3a1 1 0 000 1.4l1.6 1.6a1 1 0 001.4 0l3.77-3.77a6 6 0 01-7.94 7.94l-6.91 6.91a2.12 2.12 0 01-3-3l6.91-6.91a6 6 0 017.94-7.94l-3.76 3.76z"],
  };

  const STATUS_META = {
    queued: { label: "排队中", cls: "badge-warn" },
    running: { label: "运行中", cls: "badge-info" },
    succeeded: { label: "已完成", cls: "badge-teal" },
    failed: { label: "失败", cls: "badge-danger" },
    cancelled: { label: "已取消", cls: "badge-neutral" },
  };

  const state = {
    integrated: false,
    returnToSite: new URLSearchParams(location.search).get("next")==="workspace",
    booted: false,
    setup: false,
    user: null,
    health: null,
    section: "overview",
    sidebarOpen: false,
    loading: false,
    projects: [],
    files: [],
    tools: [],
    jobs: [],
    users: [],
    logs: [],
    // Filters & selections
    projectSearch: "",
    fileTab: "active", // active | trash
    fileProjectId: "all",
    fileKind: "all",
    fileSearch: "",
    selectedFileIds: new Set(),
    uploadProjectId: "",
    jobProjectFilter: "all",
    jobStatusFilter: "all",
    jobForm: {
      projectId: "",
      toolId: "",
      inputs: [],
      paramsText: "{}",
    },
    logSearch: "",
    maintenance: null,
    maintenanceError: "",
    maintenanceLoading: false,
    maintenanceMsgDraft: "",
    maintenanceMsgDirty: false,
    sessionMaintenance: null,
    pollTimer: null,
  };

  const appRoot = document.getElementById("app");
  const toastRoot = document.getElementById("toast-root");
  const modalRoot = document.getElementById("modal-root");

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, val] of Object.entries(attrs)) {
        if (val === undefined || val === null || val === false) continue;
        if (key === "class") {
          node.className = String(val);
        } else if (key === "text") {
          node.textContent = String(val);
        } else if (key.startsWith("on") && typeof val === "function") {
          node.addEventListener(key.slice(2).toLowerCase(), val);
        } else if (val === true) {
          node.setAttribute(key, "");
        } else {
          node.setAttribute(key, String(val));
        }
      }
    }
    if (children !== undefined && children !== null) {
      const list = Array.isArray(children) ? children : [children];
      for (const child of list) {
        if (child === undefined || child === null || child === false) continue;
        if (typeof child === "string" || typeof child === "number") {
          node.appendChild(document.createTextNode(String(child)));
        } else {
          node.appendChild(child);
        }
      }
    }
    return node;
  }

  function icon(name, size = 16, cls = "") {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(size));
    svg.setAttribute("height", String(size));
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.9");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    if (cls) svg.setAttribute("class", cls);
    const paths = ICON_PATHS[name] || [];
    for (const d of paths) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    }
    return svg;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function toast(message, isError = false) {
    const node = el("div", {
      class: `toast${isError ? " is-error" : ""}`,
      role: isError ? "alert" : "status",
      text: message,
    });
    toastRoot.appendChild(node);
    setTimeout(() => {
      node.remove();
    }, isError ? 4600 : 2800);
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n < 0) return "—";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function formatTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19);
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function projectNameById(id) {
    const p = state.projects.find((item) => item.id === id);
    return p ? p.name : (id ? id.slice(0, 8) : "—");
  }

  function fileNameById(id) {
    const f = state.files.find((item) => item.id === id);
    return f ? f.name : (id ? id.slice(0, 8) : "—");
  }

  function toolTitleById(id) {
    const t = state.tools.find((item) => item.id === id);
    return t ? t.title : id;
  }

  function isAdmin() {
    return Boolean(state.user && state.user.role === "admin");
  }

  function isSuperAdmin() {
    return Boolean(state.user && state.user.superadmin === true);
  }

  function formatUnixTime(sec) {
    if (sec === null || sec === undefined || sec === "") return "未知";
    const n = Number(sec);
    if (!Number.isFinite(n) || n <= 0) return "未知";
    const d = new Date(n * 1000);
    if (Number.isNaN(d.getTime())) return "未知";
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function formatUptime(sec) {
    if (sec === null || sec === undefined || sec === "") return "未知";
    const n = Number(sec);
    if (!Number.isFinite(n) || n < 0) return "未知";
    const total = Math.floor(n);
    const days = Math.floor(total / 86400);
    const hours = Math.floor((total % 86400) / 3600);
    const mins = Math.floor((total % 3600) / 60);
    if (days > 0) return `${days}天 ${hours}小时`;
    if (hours > 0) return `${hours}小时 ${mins}分`;
    return `${mins}分 ${total % 60}秒`;
  }

  function formatPercent(val) {
    if (val === null || val === undefined || val === "") return "未知";
    const n = Number(val);
    if (!Number.isFinite(n)) return "未知";
    return `${n.toFixed(1)}%`;
  }

  function formatNullableBytes(val) {
    if (val === null || val === undefined || val === "") return "未知";
    return formatBytes(val);
  }

  async function api(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = Object.assign({}, options.headers || {});
    if (method !== "GET") {
      headers["X-TJ"] = "1";
    }
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: options.json !== undefined ? JSON.stringify(options.json) : options.body,
    });
    if (resp.status === 401 && path !== "/api/login" && path !== "/api/setup" && path !== "/api/session") {
      state.user = null;
      render();
      throw new Error("登录状态已过期，请重新登录");
    }
    if (!resp.ok) {
      let msg = `请求失败（${resp.status}）`;
      try {
        const data = await resp.json();
        if (data && typeof data.detail === "string" && data.detail.trim()) {
          msg = data.detail;
        }
      } catch {
        // ignore non-json
      }
      throw new Error(msg);
    }
    if (options.raw) return resp;
    const ct = resp.headers.get("Content-Type") || "";
    if (ct.includes("application/json")) return resp.json();
    return null;
  }

  function closeModal() {
    clear(modalRoot);
  }

  function openModal({ title, wide = false, body, foot }) {
    closeModal();
    const card = el("div", { class: `modal-card${wide ? " is-wide" : ""}`, role: "dialog", "aria-modal": "true" }, [
      el("div", { class: "modal-head" }, [
        el("h3", { text: title }),
        el("button", {
          type: "button",
          class: "btn btn-sm",
          "aria-label": "关闭弹窗",
          onclick: closeModal,
        }, [icon("x", 14)]),
      ]),
      el("div", { class: "modal-body" }, body),
      foot ? el("div", { class: "modal-foot" }, foot) : null,
    ]);
    const backdrop = el("div", {
      class: "modal-backdrop",
      onclick: (ev) => {
        if (ev.target === backdrop) closeModal();
      },
    }, [card]);
    modalRoot.appendChild(backdrop);
  }

  function confirmAction({ title, message, confirmText = "确认", danger = false, onConfirm }) {
    const btn = el("button", {
      type: "button",
      class: `btn ${danger ? "btn-danger-solid" : "btn-primary"}`,
      text: confirmText,
      onclick: async () => {
        btn.disabled = true;
        try {
          await onConfirm();
          closeModal();
        } catch (err) {
          toast(err.message || "操作失败", true);
          btn.disabled = false;
        }
      },
    });
    openModal({
      title,
      body: [el("div", { text: message })],
      foot: [
        el("button", { type: "button", class: "btn", text: "取消", onclick: closeModal }),
        btn,
      ],
    });
  }

  function syncUrl() {
    let targetPath = "/login";
    if (state.setup) {
      targetPath = "/login";
    } else if (state.user) {
      const adminSection = state.section === "users" || state.section === "logs";
      if (!isAdmin() && adminSection) {
        state.section = "overview";
      }
      if (!isSuperAdmin() && state.section === "maintenance") {
        state.section = "overview";
      }
      targetPath = isAdmin() ? "/admin" : "/account";
    }
    if (window.location.pathname !== targetPath) {
      try {
        window.history.replaceState(null, "", targetPath);
      } catch {
        // ignore history error
      }
    }
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function schedulePolling() {
    stopPolling();
    if (!state.user) return;
    const hasActiveJob = state.jobs.some((j) => j.status === "queued" || j.status === "running");
    if (!hasActiveJob) return;
    state.pollTimer = setInterval(async () => {
      if (!state.user) {
        stopPolling();
        return;
      }
      try {
        const [jobs, files] = await Promise.all([
          api("/api/jobs"),
          api("/api/files"),
        ]);
        if (Array.isArray(jobs)) state.jobs = jobs;
        if (Array.isArray(files)) state.files = files;
        render();
        schedulePolling();
      } catch {
        // silent poll failure
      }
    }, 4000);
  }

  function ensureDefaultSelections() {
    if (state.projects.length > 0) {
      if (!state.projects.some((p) => p.id === state.uploadProjectId)) {
        state.uploadProjectId = state.projects[0].id;
      }
      if (!state.projects.some((p) => p.id === state.jobForm.projectId)) {
        state.jobForm.projectId = state.projects[0].id;
      }
    } else {
      state.uploadProjectId = "";
      state.jobForm.projectId = "";
    }
    if (state.tools.length > 0 && !state.tools.some((t) => t.id === state.jobForm.toolId)) {
      const firstTool = state.tools[0];
      state.jobForm.toolId = firstTool.id;
      state.jobForm.paramsText = JSON.stringify(firstTool.defaults || {}, null, 2);
    }
    const validFileIds = new Set(state.files.map((f) => f.id));
    for (const fid of Array.from(state.selectedFileIds)) {
      if (!validFileIds.has(fid)) state.selectedFileIds.delete(fid);
    }
    state.jobForm.inputs = state.jobForm.inputs.filter((id) => {
      const f = state.files.find((item) => item.id === id);
      return Boolean(f && !f.deleted);
    });
  }

  async function refreshHealth() {
    try {
      state.health = await api("/api/health");
    } catch {
      state.health = { ok: false };
    }
  }

  async function loadMaintenance(silent = false) {
    if (!isSuperAdmin()) {
      state.maintenance = null;
      state.maintenanceError = "";
      return;
    }
    if (!silent) state.maintenanceLoading = true;
    state.maintenanceError = "";
    try {
      const data = await api("/api/admin/maintenance");
      state.maintenance = data && typeof data === "object" ? data : null;
      if (!state.maintenanceMsgDirty) {
        state.maintenanceMsgDraft = state.maintenance && typeof state.maintenance.message === "string"
          ? state.maintenance.message
          : "";
      }
    } catch (err) {
      state.maintenanceError = err.message || "获取系统维护状态失败";
      if (!silent) toast(state.maintenanceError, true);
    } finally {
      if (!silent) state.maintenanceLoading = false;
      render();
    }
  }

  async function loadAllData() {
    if (!state.user) return;
    state.loading = true;
    try {
      const calls = [
        api("/api/projects"),
        api("/api/files"),
        api("/api/tools"),
        api("/api/jobs"),
        refreshHealth(),
      ];
      if (isAdmin()) {
        calls.push(api("/api/admin/users"));
        calls.push(api("/api/admin/logs"));
      }
      const res = await Promise.all(calls);
      state.projects = Array.isArray(res[0]) ? res[0] : [];
      state.files = Array.isArray(res[1]) ? res[1] : [];
      state.tools = Array.isArray(res[2]) ? res[2] : [];
      state.jobs = Array.isArray(res[3]) ? res[3] : [];
      if (isAdmin()) {
        state.users = Array.isArray(res[5]) ? res[5] : [];
        state.logs = Array.isArray(res[6]) ? res[6] : [];
      } else {
        state.users = [];
        state.logs = [];
      }
      if (isSuperAdmin() && state.section === "maintenance") {
        await loadMaintenance(true);
      } else if (!isSuperAdmin()) {
        state.maintenance = null;
        state.maintenanceError = "";
      }
      ensureDefaultSelections();
    } catch (err) {
      toast(err.message || "拉取数据失败", true);
    } finally {
      state.loading = false;
      render();
      schedulePolling();
    }
  }

  async function bootstrap() {
    try {
      const [session] = await Promise.all([
        api("/api/session"),
        refreshHealth(),
      ]);
      state.setup = Boolean(session && session.setup);
      state.integrated = !!session.workspace;
      state.sessionMaintenance = session && session.maintenance && typeof session.maintenance === "object"
        ? session.maintenance
        : null;
      state.user = session && session.user ? session.user : null;
      if (state.user && state.integrated && state.returnToSite) {location.replace("/workspace");return;}
      if (state.user) {
        const path = window.location.pathname;
        if (isAdmin() && path === "/admin") {
          state.section = "overview";
        } else {
          state.section = "overview";
        }
        state.booted = true;
        await loadAllData();
        return;
      }
    } catch (err) {
      toast(err.message || "连接服务失败", true);
    }
    state.booted = true;
    render();
  }

  /* ==================== Auth / Setup Screen ==================== */
  function renderAuth() {
    const isSetup = state.setup;
    const errorBox = el("div", { class: "alert-error", hidden: true });
    const usernameInput = el("input", {
      class: "input",
      type: "text",
      name: "username",
      autocomplete: "username",
      placeholder: isSetup ? "例如 admin（3-32位中英文、数字或下划线）" : "请输入用户名",
      required: true,
    });
    const passwordInput = el("input", {
      class: "input",
      type: "password",
      name: "password",
      autocomplete: isSetup ? "new-password" : "current-password",
      placeholder: isSetup ? "至少 12 个字符" : "请输入密码",
      required: true,
    });
    const tokenInput = el("input", {
      class: "input",
      type: "password",
      name: "setup_token",
      placeholder: "本机可留空，生产环境必填",
    });
    const submitBtn = el("button", {
      type: "submit",
      class: "btn btn-primary btn-block",
      text: isSetup ? "初始化管理员并进入后台" : "登录田镜云端",
    });

    const form = el("form", {
      class: "form-stack",
      onsubmit: async (ev) => {
        ev.preventDefault();
        errorBox.hidden = true;
        const username = usernameInput.value.trim();
        const password = passwordInput.value;
        if (!username || !password) {
          errorBox.textContent = "请输入用户名和密码";
          errorBox.hidden = false;
          return;
        }
        if (isSetup && password.length < 12) {
          errorBox.textContent = "密码长度至少需要 12 个字符";
          errorBox.hidden = false;
          return;
        }
        const payload = { username, password };
        if (isSetup && tokenInput.value.trim()) {
          payload.setup_token = tokenInput.value.trim();
        }
        submitBtn.disabled = true;
        try {
          const user = await api(isSetup ? "/api/setup" : "/api/login", {
            method: "POST",
            json: payload,
          });
          let resolvedUser = user;
          try {
            const sess = await api("/api/session");
            if (sess && sess.user) {
              resolvedUser = Object.assign({}, user, sess.user);
            }
            if (sess && sess.maintenance && typeof sess.maintenance === "object") {
              state.sessionMaintenance = sess.maintenance;
            }
          } catch {
            // fall back to direct login/setup response
          }
          state.setup = false;
          state.user = resolvedUser;
          if (state.integrated && (state.returnToSite || !isAdmin())) {location.replace("/workspace");return;}
          state.section = "overview";
          toast(isSetup ? "管理员初始化成功" : "登录成功");
          await loadAllData();
        } catch (err) {
          errorBox.textContent = err.message || "操作失败";
          errorBox.hidden = false;
          submitBtn.disabled = false;
        }
      },
    }, [
      errorBox,
      el("label", { class: "field" }, [
        el("span", { class: "field-label", text: "用户名" }),
        usernameInput,
      ]),
      el("label", { class: "field" }, [
        el("span", { class: "field-label", text: "密码" }),
        passwordInput,
        isSetup ? el("span", { class: "field-hint", text: "安全要求：至少 12 位字符" }) : null,
      ]),
      isSetup
        ? el("label", { class: "field" }, [
            el("span", { class: "field-label", text: "初始化口令" }),
            tokenInput,
          ])
        : null,
      submitBtn,
    ]);

    const brand = el("div", { class: "auth-brand" }, [
      el("div", {}, [
        el("div", { class: "auth-brand-top" }, [
          el("div", { class: "brand-mark" }, [icon("brand", 20)]),
          el("div", {}, [
            el("h1", { text: "田镜云端" }),
            el("p", { class: "auth-brand-sub", text: "遥感数据管理与云端任务平台" }),
          ]),
        ]),
        el("div", { class: "auth-features" }, [
          el("div", { class: "auth-feature" }, [
            icon("projects", 18, "auth-feature-icon"),
            el("div", {}, [
              el("strong", { text: "项目与数据隔离" }),
              el("span", { text: "支持多项目数据上传、下载、回收站恢复与权限隔离。" }),
            ]),
          ]),
          el("div", { class: "auth-feature" }, [
            icon("jobs", 18, "auth-feature-icon"),
            el("div", {}, [
              el("strong", { text: "受控任务调度" }),
              el("span", { text: "独立子进程执行遥感工具，支持有序多文件、参数 JSON、取消与重试。" }),
            ]),
          ]),
          el("div", { class: "auth-feature" }, [
            icon("shield", 18, "auth-feature-icon"),
            el("div", {}, [
              el("strong", { text: "安全审计与管理" }),
              el("span", { text: "管理员统一管理账号、启用状态与完整审计日志。" }),
            ]),
          ]),
        ]),
      ]),
      el("div", { class: "auth-foot" }, [
        el("span", { text: state.health && state.health.ok ? `存储：${state.health.storage || "local"}` : "存储：检测中" }),
        el("span", { text: state.health && state.health.ok ? `数据库：${state.health.database || "sqlite"}` : "数据库：检测中" }),
        el("span", { text: "离线原生界面 · 无外部依赖" }),
      ]),
    ]);

    const main = el("div", { class: "auth-main" }, [
      el("div", { class: "auth-card" }, [
        el("h2", { text: isSetup ? "初始化管理员账号" : "登录工作空间" }),
        el("p", {
          class: "muted",
          text: isSetup
            ? "首次访问系统，请创建首个管理员账号以启用田镜云端。"
            : "请使用已分配的账号登录，普通用户将直接进入工作空间。",
        }),
        form,
      ]),
    ]);

    return el("div", { class: "auth-shell" }, [brand, main]);
  }

  /* ==================== Section Views ==================== */
  function renderOverview() {
    const activeFiles = state.files.filter((f) => !f.deleted);
    const trashFiles = state.files.filter((f) => f.deleted);
    const runningJobs = state.jobs.filter((j) => j.status === "running" || j.status === "queued");
    const doneJobs = state.jobs.filter((j) => j.status === "succeeded");
    const totalBytes = activeFiles.reduce((acc, f) => acc + (Number(f.size) || 0), 0);

    const kpis = el("div", { class: "kpi-grid" }, [
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label" }, [el("span", { text: "项目总数" }), icon("projects", 15)]),
        el("div", { class: "kpi-value", text: String(state.projects.length) }),
        el("div", { class: "kpi-sub", text: isAdmin() ? "平台全部项目" : "我的项目" }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label" }, [el("span", { text: "有效数据文件" }), icon("files", 15)]),
        el("div", { class: "kpi-value", text: String(activeFiles.length) }),
        el("div", { class: "kpi-sub", text: `占用 ${formatBytes(totalBytes)}` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label" }, [el("span", { text: "排队 / 运行任务" }), icon("jobs", 15)]),
        el("div", { class: "kpi-value", text: String(runningJobs.length) }),
        el("div", { class: "kpi-sub", text: `总任务 ${state.jobs.length} 项` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label" }, [el("span", { text: "已完成任务" }), icon("check", 15)]),
        el("div", { class: "kpi-value", text: String(doneJobs.length) }),
        el("div", { class: "kpi-sub", text: `工具可用 ${state.tools.length} 个` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label" }, [el("span", { text: "回收站文件" }), icon("trash", 15)]),
        el("div", { class: "kpi-value", text: String(trashFiles.length) }),
        el("div", { class: "kpi-sub", text: isAdmin() ? "管理员可永久删除" : "支持随时恢复" }),
      ]),
    ]);

    const recentJobs = [...state.jobs]
      .sort((a, b) => String(b.created).localeCompare(String(a.created)))
      .slice(0, 6);

    const jobCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("jobs", 15), el("span", { text: "最近任务动态" })]),
        el("button", {
          type: "button",
          class: "btn btn-sm",
          text: "查看全部任务",
          onclick: () => {
            state.section = "jobs";
            render();
          },
        }),
      ]),
      recentJobs.length === 0
        ? el("div", { class: "empty-state" }, [
            el("strong", { text: "暂无任务记录" }),
            el("span", { text: "上传数据文件后即可在「任务管理」中提交云端处理任务。" }),
          ])
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "工具" }),
                  el("th", { text: "项目" }),
                  el("th", { text: "状态" }),
                  el("th", { text: "输入/输出" }),
                  el("th", { text: "创建时间" }),
                ]),
              ]),
              el("tbody", {}, recentJobs.map((job) => {
                const st = STATUS_META[job.status] || { label: job.status, cls: "badge-neutral" };
                return el("tr", {}, [
                  el("td", { text: toolTitleById(job.tool) }),
                  el("td", { text: projectNameById(job.project_id) }),
                  el("td", {}, [el("span", { class: `badge ${st.cls}`, text: st.label })]),
                  el("td", { text: `${(job.inputs || []).length} / ${(job.outputs || []).length}` }),
                  el("td", { class: "cell-mono", text: formatTime(job.created) }),
                ]);
              })),
            ]),
          ]),
    ]);

    const sysCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("shield", 15), el("span", { text: "服务健康状态" })]),
      ]),
      el("div", { class: "card-body form-row" }, [
        el("span", {
          class: `badge ${state.health && state.health.ok ? "badge-teal" : "badge-danger"}`,
          text: state.health && state.health.ok ? "API 正常" : "API 异常",
        }),
        el("span", {
          class: "badge badge-neutral",
          text: `对象存储：${state.health && state.health.storage ? state.health.storage : "未知"}`,
        }),
        el("span", {
          class: "badge badge-neutral",
          text: `数据库：${state.health && state.health.database ? state.health.database : "未知"}`,
        }),
        el("span", {
          class: "badge badge-info",
          text: `当前身份：${isAdmin() ? "管理员" : "普通用户"}`,
        }),
      ]),
    ]);

    return el("div", { class: "form-stack" }, [kpis, sysCard, jobCard]);
  }

  function renderProjects() {
    const nameInput = el("input", {
      class: "input input-inline",
      type: "text",
      placeholder: "新项目名称",
      required: true,
    });
    const searchInput = el("input", {
      class: "input input-inline",
      type: "search",
      placeholder: "搜索项目名称或创建者",
      value: state.projectSearch,
      oninput: (ev) => {
        state.projectSearch = ev.target.value;
        renderProjectsTableOnly();
      },
    });

    const createForm = el("form", {
      class: "form-row",
      onsubmit: async (ev) => {
        ev.preventDefault();
        const name = nameInput.value.trim();
        if (!name) return;
        try {
          await api("/api/projects", { method: "POST", json: { name } });
          nameInput.value = "";
          toast(`已创建项目：${name}`);
          await loadAllData();
        } catch (err) {
          toast(err.message || "创建项目失败", true);
        }
      },
    }, [
      nameInput,
      el("button", { type: "submit", class: "btn btn-primary" }, [icon("plus", 14), el("span", { text: "新建项目" })]),
    ]);

    const tableContainer = el("div", { id: "projects-table-slot" });

    function renderProjectsTableOnly() {
      clear(tableContainer);
      const q = state.projectSearch.trim().toLowerCase();
      const rows = state.projects.filter((p) => {
        if (!q) return true;
        return `${p.name} ${p.owner}`.toLowerCase().includes(q);
      });
      if (rows.length === 0) {
        tableContainer.appendChild(
          el("div", { class: "empty-state" }, [
            el("strong", { text: state.projects.length === 0 ? "暂无项目" : "无匹配项目" }),
            el("span", { text: "请在上方输入名称创建第一个项目。" }),
          ]),
        );
        return;
      }
      tableContainer.appendChild(
        el("div", { class: "table-wrap" }, [
          el("table", { class: "table" }, [
            el("thead", {}, [
              el("tr", {}, [
                el("th", { text: "项目名称" }),
                el("th", { text: "创建者" }),
                el("th", { text: "文件数" }),
                el("th", { text: "创建时间" }),
                el("th", { text: "操作" }),
              ]),
            ]),
            el("tbody", {}, rows.map((p) => {
              const fileCount = state.files.filter((f) => f.project_id === p.id && !f.deleted).length;
              return el("tr", {}, [
                el("td", {}, [el("strong", { text: p.name })]),
                el("td", { text: p.owner || "—" }),
                el("td", { text: String(fileCount) }),
                el("td", { class: "cell-mono", text: formatTime(p.created) }),
                el("td", {}, [
                  el("div", { class: "cell-actions" }, [
                    el("button", {
                      type: "button",
                      class: "btn btn-sm",
                      text: "查看数据",
                      onclick: () => {
                        state.fileProjectId = p.id;
                        state.uploadProjectId = p.id;
                        state.section = "files";
                        render();
                      },
                    }),
                    el("button", {
                      type: "button",
                      class: "btn btn-sm btn-danger",
                      text: "删除",
                      title: "仅允许删除空项目",
                      onclick: () => confirmAction({
                        title: "确认删除项目",
                        message: `确定删除项目「${p.name}」吗？系统仅允许删除不包含数据的空项目。`,
                        confirmText: "确认删除",
                        danger: true,
                        onConfirm: async () => {
                          await api(`/api/projects/${encodeURIComponent(p.id)}`, { method: "DELETE" });
                          toast(`已删除项目：${p.name}`);
                          await loadAllData();
                        },
                      }),
                    }),
                  ]),
                ]),
              ]);
            })),
          ]),
        ]),
      );
    }

    renderProjectsTableOnly();

    return el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("projects", 15), el("span", { text: "项目管理" })]),
        createForm,
      ]),
      el("div", { class: "toolbar" }, [
        searchInput,
        el("span", { class: "field-hint", text: `共 ${state.projects.length} 个项目（仅空项目可删除）` }),
      ]),
      tableContainer,
    ]);
  }

  function renderFiles() {
    const fileInput = el("input", {
      class: "input upload-input",
      type: "file",
      multiple: true,
    });
    const uploadProjSelect = el("select", {
      class: "select input-inline",
      onchange: (ev) => {
        state.uploadProjectId = ev.target.value;
      },
    }, state.projects.length === 0
      ? [el("option", { value: "", text: "请先创建项目" })]
      : state.projects.map((p) =>
          el("option", { value: p.id, text: p.name, selected: p.id === state.uploadProjectId }),
        ));

    const uploadBtn = el("button", {
      type: "button",
      class: "btn btn-primary",
      disabled: state.projects.length === 0,
      onclick: async () => {
        const projectId = uploadProjSelect.value || state.uploadProjectId;
        if (!projectId) {
          toast("请先选择目标项目", true);
          return;
        }
        const selected = fileInput.files ? Array.from(fileInput.files) : [];
        if (selected.length === 0) {
          toast("请先选择要上传的文件", true);
          return;
        }
        uploadBtn.disabled = true;
        let okCount = 0;
        try {
          for (const f of selected) {
            const fd = new FormData();
            fd.append("project_id", projectId);
            fd.append("file", f);
            await api("/api/files", { method: "POST", body: fd });
            okCount += 1;
          }
          fileInput.value = "";
          toast(`成功上传 ${okCount} 个文件`);
          await loadAllData();
        } catch (err) {
          toast(`已上传 ${okCount}/${selected.length}，出错：${err.message}`, true);
          await loadAllData();
        } finally {
          uploadBtn.disabled = state.projects.length === 0;
        }
      },
    }, [icon("upload", 14), el("span", { text: "上传数据" })]);

    const visibleFiles = state.files.filter((f) => {
      if (state.fileTab === "trash" ? !f.deleted : f.deleted) return false;
      if (state.fileProjectId !== "all" && f.project_id !== state.fileProjectId) return false;
      if (state.fileKind !== "all" && f.kind !== state.fileKind) return false;
      const q = state.fileSearch.trim().toLowerCase();
      if (q && !`${f.name} ${f.owner}`.toLowerCase().includes(q)) return false;
      return true;
    });

    const selectedInView = visibleFiles.filter((f) => state.selectedFileIds.has(f.id));
    const allChecked = visibleFiles.length > 0 && selectedInView.length === visibleFiles.length;

    const batchAction = async (mode) => {
      const ids = Array.from(state.selectedFileIds);
      if (ids.length === 0) return;
      let done = 0;
      try {
        for (const id of ids) {
          await api(`/api/files/${encodeURIComponent(id)}/${mode}`, { method: "POST" });
          done += 1;
        }
        state.selectedFileIds.clear();
        toast(mode === "trash" ? `已将 ${done} 个文件移入回收站` : `已恢复 ${done} 个文件`);
        await loadAllData();
      } catch (err) {
        toast(`处理 ${done}/${ids.length} 个文件后失败：${err.message}`, true);
        await loadAllData();
      }
    };

    const trashCount = state.files.filter((f) => f.deleted).length;
    const activeCount = state.files.length - trashCount;

    return el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("div", { class: "tabs", role: "tablist" }, [
          el("button", {
            type: "button",
            role: "tab",
            class: `tab-btn${state.fileTab === "active" ? " is-active" : ""}`,
            text: `数据文件 (${activeCount})`,
            onclick: () => {
              state.fileTab = "active";
              state.selectedFileIds.clear();
              render();
            },
          }),
          el("button", {
            type: "button",
            role: "tab",
            class: `tab-btn${state.fileTab === "trash" ? " is-active" : ""}`,
            text: `回收站 (${trashCount})`,
            onclick: () => {
              state.fileTab = "trash";
              state.selectedFileIds.clear();
              render();
            },
          }),
        ]),
        el("div", { class: "upload-bar" }, [uploadProjSelect, fileInput, uploadBtn]),
      ]),
      el("div", { class: "toolbar" }, [
        el("div", { class: "toolbar-group" }, [
          el("input", {
            class: "input input-inline",
            type: "search",
            placeholder: "搜索文件名",
            value: state.fileSearch,
            oninput: (ev) => {
              state.fileSearch = ev.target.value;
              render();
            },
          }),
          el("select", {
            class: "select input-inline",
            onchange: (ev) => {
              state.fileProjectId = ev.target.value;
              state.selectedFileIds.clear();
              render();
            },
          }, [
            el("option", { value: "all", text: "全部项目", selected: state.fileProjectId === "all" }),
            ...state.projects.map((p) =>
              el("option", { value: p.id, text: p.name, selected: state.fileProjectId === p.id }),
            ),
          ]),
          el("select", {
            class: "select",
            style: "width:auto",
            onchange: (ev) => {
              state.fileKind = ev.target.value;
              render();
            },
          }, [
            el("option", { value: "all", text: "全部类型", selected: state.fileKind === "all" }),
            el("option", { value: "input", text: "输入数据", selected: state.fileKind === "input" }),
            el("option", { value: "output", text: "输出成果", selected: state.fileKind === "output" }),
          ]),
        ]),
        el("div", { class: "toolbar-group" }, [
          state.selectedFileIds.size > 0
            ? el("span", { class: "field-hint", text: `已选 ${state.selectedFileIds.size} 项` })
            : null,
          state.fileTab === "active"
            ? el("button", {
                type: "button",
                class: "btn btn-sm btn-danger",
                disabled: state.selectedFileIds.size === 0,
                onclick: () => confirmAction({
                  title: "批量移入回收站",
                  message: `确定将已选择的 ${state.selectedFileIds.size} 个文件移入回收站吗？`,
                  confirmText: "移入回收站",
                  danger: true,
                  onConfirm: () => batchAction("trash"),
                }),
              }, [icon("trash", 13), el("span", { text: "批量移回收站" })])
            : el("button", {
                type: "button",
                class: "btn btn-sm btn-primary",
                disabled: state.selectedFileIds.size === 0,
                onclick: () => batchAction("restore"),
              }, [icon("restore", 13), el("span", { text: "批量恢复" })]),
        ]),
      ]),
      visibleFiles.length === 0
        ? el("div", { class: "empty-state" }, [
            el("strong", { text: state.fileTab === "trash" ? "回收站为空" : "暂无数据文件" }),
            el("span", { text: state.fileTab === "trash" ? "已移入回收站的文件会在这里显示。" : "选择项目并上传遥感数据文件。" }),
          ])
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { style: "width:34px" }, [
                    el("input", {
                      type: "checkbox",
                      checked: allChecked,
                      "aria-label": "全选",
                      onchange: (ev) => {
                        if (ev.target.checked) {
                          for (const f of visibleFiles) state.selectedFileIds.add(f.id);
                        } else {
                          for (const f of visibleFiles) state.selectedFileIds.delete(f.id);
                        }
                        render();
                      },
                    }),
                  ]),
                  el("th", { text: "文件名" }),
                  el("th", { text: "项目" }),
                  el("th", { text: "类型" }),
                  el("th", { text: "大小" }),
                  el("th", { text: "所有者" }),
                  el("th", { text: "上传时间" }),
                  el("th", { text: "操作" }),
                ]),
              ]),
              el("tbody", {}, visibleFiles.map((f) =>
                el("tr", {}, [
                  el("td", {}, [
                    el("input", {
                      type: "checkbox",
                      checked: state.selectedFileIds.has(f.id),
                      "aria-label": `选择 ${f.name}`,
                      onchange: (ev) => {
                        if (ev.target.checked) state.selectedFileIds.add(f.id);
                        else state.selectedFileIds.delete(f.id);
                        render();
                      },
                    }),
                  ]),
                  el("td", { class: "cell-ellipsis", title: f.name }, [el("strong", { text: f.name })]),
                  el("td", { text: projectNameById(f.project_id) }),
                  el("td", {}, [
                    el("span", {
                      class: `badge ${f.kind === "output" ? "badge-teal" : "badge-info"}`,
                      text: f.kind === "output" ? "输出" : "输入",
                    }),
                  ]),
                  el("td", { class: "cell-mono", text: formatBytes(f.size) }),
                  el("td", { text: f.owner || "—" }),
                  el("td", { class: "cell-mono", text: formatTime(f.created) }),
                  el("td", {}, [
                    el("div", { class: "cell-actions" }, [
                      el("a", {
                        class: "btn btn-sm",
                        href: `/api/files/${encodeURIComponent(f.id)}/download`,
                        download: f.name,
                      }, [icon("download", 13), el("span", { text: "下载" })]),
                      !f.deleted
                        ? el("button", {
                            type: "button",
                            class: "btn btn-sm btn-danger",
                            onclick: async () => {
                              try {
                                await api(`/api/files/${encodeURIComponent(f.id)}/trash`, { method: "POST" });
                                toast(`已移入回收站：${f.name}`);
                                await loadAllData();
                              } catch (err) {
                                toast(err.message || "操作失败", true);
                              }
                            },
                          }, [icon("trash", 13), el("span", { text: "移回收站" })])
                        : el("button", {
                            type: "button",
                            class: "btn btn-sm btn-primary",
                            onclick: async () => {
                              try {
                                await api(`/api/files/${encodeURIComponent(f.id)}/restore`, { method: "POST" });
                                toast(`已恢复：${f.name}`);
                                await loadAllData();
                              } catch (err) {
                                toast(err.message || "恢复失败", true);
                              }
                            },
                          }, [icon("restore", 13), el("span", { text: "恢复" })]),
                      f.deleted && isAdmin()
                        ? el("button", {
                            type: "button",
                            class: "btn btn-sm btn-danger-solid",
                            text: "永久删除",
                            onclick: () => confirmAction({
                              title: "管理员永久删除确认",
                              message: `此操作不可逆！确定永久删除回收站文件「${f.name}」吗？`,
                              confirmText: "永久删除",
                              danger: true,
                              onConfirm: async () => {
                                await api(`/api/files/${encodeURIComponent(f.id)}`, { method: "DELETE" });
                                toast(`已永久删除：${f.name}`);
                                await loadAllData();
                              },
                            }),
                          })
                        : null,
                    ]),
                  ]),
                ]),
              )),
            ]),
          ]),
    ]);
  }

  function renderJobs() {
    const activeTool = state.tools.find((t) => t.id === state.jobForm.toolId) || null;
    const candidateFiles = state.files.filter(
      (f) => !f.deleted && (!state.jobForm.projectId || f.project_id === state.jobForm.projectId),
    );
    const paramsInput = el("textarea", {
      class: "textarea",
      value: state.jobForm.paramsText,
      placeholder: "{}",
      oninput: (ev) => {
        state.jobForm.paramsText = ev.target.value;
      },
    });
    paramsInput.value = state.jobForm.paramsText;

    const moveInput = (idx, delta) => {
      const next = [...state.jobForm.inputs];
      const target = idx + delta;
      if (target < 0 || target >= next.length) return;
      const tmp = next[idx];
      next[idx] = next[target];
      next[target] = tmp;
      state.jobForm.inputs = next;
      render();
    };

    const formCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("plus", 15), el("span", { text: "提交云端任务" })]),
      ]),
      el("div", { class: "card-body form-stack" }, [
        el("label", { class: "field" }, [
          el("span", { class: "field-label", text: "所属项目" }),
          el("select", {
            class: "select",
            onchange: (ev) => {
              state.jobForm.projectId = ev.target.value;
              state.jobForm.inputs = [];
              render();
            },
          }, state.projects.length === 0
            ? [el("option", { value: "", text: "请先创建项目" })]
            : state.projects.map((p) =>
                el("option", { value: p.id, text: p.name, selected: p.id === state.jobForm.projectId }),
              )),
        ]),
        el("label", { class: "field" }, [
          el("span", { class: "field-label", text: "处理工具" }),
          el("select", {
            class: "select",
            onchange: (ev) => {
              const id = ev.target.value;
              state.jobForm.toolId = id;
              const t = state.tools.find((item) => item.id === id);
              state.jobForm.paramsText = JSON.stringify(t && t.defaults ? t.defaults : {}, null, 2);
              render();
            },
          }, state.tools.length === 0
            ? [el("option", { value: "", text: "暂无可用工具" })]
            : state.tools.map((t) =>
                el("option", { value: t.id, text: t.title, selected: t.id === state.jobForm.toolId }),
              )),
          activeTool
            ? el("span", {
                class: "field-hint",
                text: `${activeTool.description || ""}（需 ${activeTool.min_files}–${activeTool.max_files} 个输入文件）`,
              })
            : null,
        ]),
        el("div", { class: "field" }, [
          el("span", { class: "field-label", text: `有序输入文件（已选 ${state.jobForm.inputs.length} 个）` }),
          el("div", { class: "picker-box" }, [
            state.jobForm.inputs.length > 0
              ? el("div", { class: "picker-selected" }, state.jobForm.inputs.map((fid, idx) =>
                  el("div", { class: "picker-chip" }, [
                    el("span", { class: "picker-chip-name", text: `${idx + 1}. ${fileNameById(fid)}` }),
                    el("div", { class: "picker-chip-btns" }, [
                      el("button", {
                        type: "button",
                        class: "btn btn-sm",
                        disabled: idx === 0,
                        title: "上移",
                        onclick: () => moveInput(idx, -1),
                      }, [icon("up", 12)]),
                      el("button", {
                        type: "button",
                        class: "btn btn-sm",
                        disabled: idx === state.jobForm.inputs.length - 1,
                        title: "下移",
                        onclick: () => moveInput(idx, 1),
                      }, [icon("down", 12)]),
                      el("button", {
                        type: "button",
                        class: "btn btn-sm btn-danger",
                        title: "移除",
                        onclick: () => {
                          state.jobForm.inputs = state.jobForm.inputs.filter((id) => id !== fid);
                          render();
                        },
                      }, [icon("x", 12)]),
                    ]),
                  ]),
                ))
              : el("span", { class: "field-hint", text: "点击下方文件按顺序添加为任务输入" }),
            candidateFiles.length === 0
              ? el("span", { class: "field-hint", text: "当前项目暂无可用数据文件" })
              : el("div", { class: "picker-candidates" }, candidateFiles.map((f) => {
                  const chosen = state.jobForm.inputs.includes(f.id);
                  return el("button", {
                    type: "button",
                    class: "picker-option",
                    disabled: chosen || (activeTool && state.jobForm.inputs.length >= activeTool.max_files),
                    onclick: () => {
                      if (activeTool && state.jobForm.inputs.length >= activeTool.max_files) return;
                      state.jobForm.inputs = [...state.jobForm.inputs, f.id];
                      render();
                    },
                  }, [
                    el("span", { class: "cell-ellipsis", text: f.name }),
                    el("span", { class: "badge badge-neutral", text: chosen ? "已选" : "添加" }),
                  ]);
                })),
          ]),
        ]),
        el("label", { class: "field" }, [
          el("span", { class: "field-label", text: "参数 JSON" }),
          paramsInput,
        ]),
        el("button", {
          type: "button",
          class: "btn btn-primary btn-block",
          disabled: !activeTool || !state.jobForm.projectId,
          onclick: async () => {
            if (!activeTool) return;
            const count = state.jobForm.inputs.length;
            if (count < activeTool.min_files || count > activeTool.max_files) {
              toast(`该工具需要 ${activeTool.min_files}–${activeTool.max_files} 个输入文件，当前已选 ${count} 个`, true);
              return;
            }
            let parsedParams = {};
            try {
              const raw = state.jobForm.paramsText.trim() || "{}";
              parsedParams = JSON.parse(raw);
              if (!parsedParams || typeof parsedParams !== "object" || Array.isArray(parsedParams)) {
                throw new Error("参数必须为 JSON 对象");
              }
            } catch (err) {
              toast(`参数 JSON 无效：${err.message}`, true);
              return;
            }
            try {
              await api("/api/jobs", {
                method: "POST",
                json: {
                  project_id: state.jobForm.projectId,
                  tool: activeTool.id,
                  inputs: state.jobForm.inputs,
                  params: parsedParams,
                },
              });
              toast("任务已提交至队列");
              state.jobForm.inputs = [];
              await loadAllData();
            } catch (err) {
              toast(err.message || "提交任务失败", true);
            }
          },
        }, [icon("jobs", 14), el("span", { text: "提交执行" })]),
      ]),
    ]);

    const filteredJobs = [...state.jobs]
      .sort((a, b) => String(b.created).localeCompare(String(a.created)))
      .filter((j) => {
        if (state.jobProjectFilter !== "all" && j.project_id !== state.jobProjectFilter) return false;
        if (state.jobStatusFilter !== "all" && j.status !== state.jobStatusFilter) return false;
        return true;
      });

    const openJobDetail = (job) => {
      openModal({
        title: `任务详情 · ${toolTitleById(job.tool)}`,
        wide: true,
        body: [
          el("div", { class: "form-row" }, [
            el("span", { class: `badge ${(STATUS_META[job.status] || { cls: "badge-neutral" }).cls}`, text: (STATUS_META[job.status] || { label: job.status }).label }),
            el("span", { class: "cell-mono", text: `ID: ${job.id}` }),
            el("span", { class: "cell-mono", text: formatTime(job.created) }),
          ]),
          job.error ? el("div", { class: "alert-error", text: `错误信息：${job.error}` }) : null,
          el("div", { class: "field" }, [
            el("span", { class: "field-label", text: "输入文件" }),
            el("div", { class: "form-row" }, (job.inputs || []).length === 0
              ? [el("span", { class: "field-hint", text: "无" })]
              : job.inputs.map((id, i) =>
                  el("span", { class: "badge badge-neutral", text: `${i + 1}. ${fileNameById(id)}` }),
                )),
          ]),
          el("div", { class: "field" }, [
            el("span", { class: "field-label", text: "输出成果" }),
            el("div", { class: "form-row" }, (job.outputs || []).length === 0
              ? [el("span", { class: "field-hint", text: "暂无输出" })]
              : job.outputs.map((id) =>
                  el("a", {
                    class: "btn btn-sm btn-primary",
                    href: `/api/files/${encodeURIComponent(id)}/download`,
                    download: fileNameById(id),
                  }, [icon("download", 13), el("span", { text: fileNameById(id) })]),
                )),
          ]),
          el("div", { class: "field" }, [
            el("span", { class: "field-label", text: "参数 JSON" }),
            el("pre", { class: "detail-pre", text: JSON.stringify(job.params || {}, null, 2) }),
          ]),
        ],
        foot: [el("button", { type: "button", class: "btn", text: "关闭", onclick: closeModal })],
      });
    };

    const listCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("jobs", 15), el("span", { text: "任务队列与记录" })]),
        el("div", { class: "toolbar-group" }, [
          el("select", {
            class: "select",
            style: "width:auto",
            onchange: (ev) => {
              state.jobProjectFilter = ev.target.value;
              render();
            },
          }, [
            el("option", { value: "all", text: "全部项目", selected: state.jobProjectFilter === "all" }),
            ...state.projects.map((p) =>
              el("option", { value: p.id, text: p.name, selected: state.jobProjectFilter === p.id }),
            ),
          ]),
          el("select", {
            class: "select",
            style: "width:auto",
            onchange: (ev) => {
              state.jobStatusFilter = ev.target.value;
              render();
            },
          }, [
            el("option", { value: "all", text: "全部状态", selected: state.jobStatusFilter === "all" }),
            ...Object.entries(STATUS_META).map(([k, v]) =>
              el("option", { value: k, text: v.label, selected: state.jobStatusFilter === k }),
            ),
          ]),
        ]),
      ]),
      filteredJobs.length === 0
        ? el("div", { class: "empty-state" }, [
            el("strong", { text: "暂无任务" }),
            el("span", { text: "从左侧选择工具与输入文件提交任务。" }),
          ])
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "工具" }),
                  el("th", { text: "项目" }),
                  el("th", { text: "状态" }),
                  el("th", { text: "输出" }),
                  el("th", { text: "创建时间" }),
                  el("th", { text: "操作" }),
                ]),
              ]),
              el("tbody", {}, filteredJobs.map((job) => {
                const st = STATUS_META[job.status] || { label: job.status, cls: "badge-neutral" };
                const canCancel = job.status === "queued" || job.status === "running";
                const canRetry = job.status === "failed" || job.status === "cancelled" || job.status === "succeeded";
                return el("tr", {}, [
                  el("td", {}, [
                    el("strong", { text: toolTitleById(job.tool) }),
                    job.error ? el("div", { class: "field-hint cell-ellipsis", title: job.error, text: job.error }) : null,
                  ]),
                  el("td", { text: projectNameById(job.project_id) }),
                  el("td", {}, [el("span", { class: `badge ${st.cls}`, text: st.label })]),
                  el("td", { text: `${(job.outputs || []).length} 个` }),
                  el("td", { class: "cell-mono", text: formatTime(job.created) }),
                  el("td", {}, [
                    el("div", { class: "cell-actions" }, [
                      el("button", { type: "button", class: "btn btn-sm", text: "详情", onclick: () => openJobDetail(job) }),
                      canCancel
                        ? el("button", {
                            type: "button",
                            class: "btn btn-sm btn-danger",
                            text: "取消",
                            onclick: async () => {
                              try {
                                await api(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
                                toast("已发送取消请求");
                                await loadAllData();
                              } catch (err) {
                                toast(err.message || "取消失败", true);
                              }
                            },
                          })
                        : null,
                      canRetry
                        ? el("button", {
                            type: "button",
                            class: "btn btn-sm btn-primary",
                            text: "重试",
                            onclick: async () => {
                              try {
                                await api(`/api/jobs/${encodeURIComponent(job.id)}/retry`, { method: "POST" });
                                toast("已重新入队");
                                await loadAllData();
                              } catch (err) {
                                toast(err.message || "重试失败", true);
                              }
                            },
                          })
                        : null,
                    ]),
                  ]),
                ]);
              })),
            ]),
          ]),
    ]);

    return el("div", { class: "split-grid" }, [formCard, listCard]);
  }

  function renderUsers() {
    if (!isAdmin()) {
      return el("div", { class: "empty-state", text: "仅管理员可访问用户权限管理。" });
    }
    const usernameInput = el("input", {
      class: "input input-inline",
      type: "text",
      placeholder: "新用户名（3-32位）",
      required: true,
    });
    const passwordInput = el("input", {
      class: "input input-inline",
      type: "password",
      placeholder: "初始密码（至少12位）",
      required: true,
    });
    const roleSelect = el("select", { class: "select", style: "width:auto" }, [
      el("option", { value: "user", text: "普通用户" }),
      el("option", { value: "admin", text: "管理员" }),
    ]);

    const addForm = el("form", {
      class: "form-row",
      onsubmit: async (ev) => {
        ev.preventDefault();
        const username = usernameInput.value.trim();
        const password = passwordInput.value;
        if (password.length < 12) {
          toast("密码至少需要 12 个字符", true);
          return;
        }
        try {
          await api("/api/admin/users", {
            method: "POST",
            json: { username, password, role: roleSelect.value },
          });
          usernameInput.value = "";
          passwordInput.value = "";
          toast(`已创建用户：${username}`);
          await loadAllData();
        } catch (err) {
          toast(err.message || "创建用户失败", true);
        }
      },
    }, [
      usernameInput,
      passwordInput,
      roleSelect,
      el("button", { type: "submit", class: "btn btn-primary" }, [icon("plus", 14), el("span", { text: "创建账号" })]),
    ]);

    const openResetPassword = (u) => {
      const pwInput = el("input", {
        class: "input",
        type: "password",
        placeholder: "请输入新密码（至少 12 个字符）",
      });
      const saveBtn = el("button", {
        type: "button",
        class: "btn btn-primary",
        text: "保存新密码",
        onclick: async () => {
          const password = pwInput.value;
          if (password.length < 12) {
            toast("密码至少需要 12 个字符", true);
            return;
          }
          saveBtn.disabled = true;
          try {
            await api(`/api/admin/users/${encodeURIComponent(u.id)}`, {
              method: "PATCH",
              json: { password },
            });
            toast(`已重置 ${u.username} 的密码`);
            closeModal();
            await loadAllData();
          } catch (err) {
            toast(err.message || "重置失败", true);
            saveBtn.disabled = false;
          }
        },
      });
      openModal({
        title: `重置密码 · ${u.username}`,
        body: [el("label", { class: "field" }, [el("span", { class: "field-label", text: "新密码" }), pwInput])],
        foot: [el("button", { type: "button", class: "btn", text: "取消", onclick: closeModal }), saveBtn],
      });
    };

    const openDeleteUser = (u) => {
      const delBtn = el("button", {
        type: "button",
        class: "btn btn-danger",
        text: "确认删除",
        onclick: async () => {
          delBtn.disabled = true;
          try {
            await api(`/api/admin/users/${encodeURIComponent(u.id)}`, {
              method: "DELETE",
            });
            toast(`已删除账号：${u.username}`);
            closeModal();
            await loadAllData();
          } catch (err) {
            toast(err.message || "删除失败", true);
            delBtn.disabled = false;
          }
        },
      });
      openModal({
        title: `删除账号 · ${u.username}`,
        body: [
          el("p", {
            style: "margin:0;line-height:1.6",
            text: `确认永久删除用户「${u.username}」吗？该账号名下的项目、文件和任务记录会自动转移至当前管理员名下，不会丢失数据。`,
          }),
        ],
        foot: [el("button", { type: "button", class: "btn", text: "取消", onclick: closeModal }), delBtn],
      });
    };

    return el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("users", 15), el("span", { text: "用户权限管理" })]),
        addForm,
      ]),
      state.users.length === 0
        ? el("div", { class: "empty-state", text: "暂无用户记录" })
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "用户名" }),
                  el("th", { text: "角色" }),
                  el("th", { text: "状态" }),
                  el("th", { text: "创建时间" }),
                  el("th", { text: "操作" }),
                ]),
              ]),
              el("tbody", {}, state.users.map((u) => {
                const isProtected = Boolean((state.user && u.id === state.user.id) || u.superadmin);
                const nextRole = u.role === "admin" ? "user" : "admin";
                return el("tr", {}, [
                  el("td", {}, [el("strong", { text: u.username })]),
                  el("td", {}, [
                    el("span", {
                      class: `badge ${u.role === "admin" ? "badge-info" : "badge-neutral"}`,
                      text: u.role === "admin" ? "管理员" : "普通用户",
                    }),
                  ]),
                  el("td", {}, [
                    el("span", {
                      class: `badge ${u.active ? "badge-teal" : "badge-danger"}`,
                      text: u.active ? "已启用" : "已停用",
                    }),
                  ]),
                  el("td", { class: "cell-mono", text: formatTime(u.created) }),
                  el("td", {}, [
                    el("div", { class: "cell-actions" }, [
                      el("button", {
                        type: "button",
                        class: "btn btn-sm",
                        disabled: isProtected,
                        text: u.role === "admin" ? "设为普通用户" : "设为管理员",
                        onclick: async () => {
                          try {
                            await api(`/api/admin/users/${encodeURIComponent(u.id)}`, {
                              method: "PATCH",
                              json: { role: nextRole },
                            });
                            toast(`已将 ${u.username} ${nextRole === "admin" ? "设为管理员" : "设为普通用户"}`);
                            await loadAllData();
                          } catch (err) {
                            toast(err.message || "更新角色失败", true);
                          }
                        },
                      }),
                      el("button", {
                        type: "button",
                        class: "btn btn-sm",
                        text: "重置密码",
                        onclick: () => openResetPassword(u),
                      }),
                      el("button", {
                        type: "button",
                        class: `btn btn-sm ${u.active ? "btn-danger" : "btn-primary"}`,
                        disabled: isProtected,
                        text: u.active ? "停用" : "启用",
                        onclick: async () => {
                          try {
                            await api(`/api/admin/users/${encodeURIComponent(u.id)}`, {
                              method: "PATCH",
                              json: { active: !u.active },
                            });
                            toast(`${u.active ? "已停用" : "已启用"}：${u.username}`);
                            await loadAllData();
                          } catch (err) {
                            toast(err.message || "更新状态失败", true);
                          }
                        },
                      }),
                      el("button", {
                        type: "button",
                        class: "btn btn-sm btn-danger",
                        disabled: isProtected,
                        text: "删除",
                        onclick: () => openDeleteUser(u),
                      }),
                    ]),
                  ]),
                ]);
              })),
            ]),
          ]),
    ]);
  }

  function renderLogs() {
    if (!isAdmin()) {
      return el("div", { class: "empty-state", text: "仅管理员可查看审计日志。" });
    }
    const q = state.logSearch.trim().toLowerCase();
    const rows = state.logs.filter((l) => {
      if (!q) return true;
      return `${l.actor} ${l.action} ${l.target}`.toLowerCase().includes(q);
    });

    return el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("logs", 15), el("span", { text: "审计日志" })]),
        el("input", {
          class: "input input-inline",
          type: "search",
          placeholder: "筛选操作者 / 动作 / 目标",
          value: state.logSearch,
          oninput: (ev) => {
            state.logSearch = ev.target.value;
            render();
          },
        }),
      ]),
      rows.length === 0
        ? el("div", { class: "empty-state", text: state.logs.length === 0 ? "暂无审计日志" : "无匹配日志" })
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "时间" }),
                  el("th", { text: "操作者" }),
                  el("th", { text: "动作" }),
                  el("th", { text: "目标" }),
                ]),
              ]),
              el("tbody", {}, rows.map((l) =>
                el("tr", {}, [
                  el("td", { class: "cell-mono", text: formatTime(l.created) }),
                  el("td", { text: l.actor || "—" }),
                  el("td", {}, [el("span", { class: "badge badge-neutral", text: l.action || "—" })]),
                  el("td", { class: "cell-mono cell-ellipsis", title: l.target || "", text: l.target || "—" }),
                ]),
              )),
            ]),
          ]),
    ]);
  }

  function renderMaintenance() {
    if (!isSuperAdmin()) {
      return el("div", { class: "empty-state", text: "仅超级管理员可访问系统维护中心。" });
    }
    const m = state.maintenance;
    const metrics = m && m.metrics ? m.metrics : {};
    const errors = m && Array.isArray(m.errors) ? m.errors : [];
    const backups = m && Array.isArray(m.backups) ? m.backups : [];
    const releases = m && Array.isArray(m.releases) ? m.releases : [];
    const isMaint = Boolean(m && m.enabled);

    const releaseStatusLabel = (status) => {
      const map = {
        unverified: "未校验",
        staged: "已计划切换",
        available: "可用",
        rollback_planned: "已计划回退",
      };
      return map[status] || status || "待命";
    };

    const runMaintPost = async (subpath, payload, fallbackMsg) => {
      const res = await api(`/api/admin/maintenance${subpath}`, {
        method: "POST",
        json: payload,
      });
      toast((res && res.message) ? res.message : fallbackMsg);
      state.maintenanceMsgDirty = false;
      await loadMaintenance(false);
    };

    const msgInput = el("input", {
      class: "input",
      type: "text",
      placeholder: "例如：系统正在例行维护与备份，预计 10 分钟内恢复。",
      value: state.maintenanceMsgDraft,
      oninput: (ev) => {
        state.maintenanceMsgDraft = ev.target.value;
        state.maintenanceMsgDirty = true;
      },
    });

    const headerCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("wrench", 15), el("span", { text: "系统维护中心" })]),
        el("div", { class: "toolbar-group" }, [
          el("span", {
            class: `badge ${isMaint ? "badge-warn" : "badge-teal"}`,
            text: m ? (isMaint ? "维护模式已开启" : "系统正常运行") : "待读取状态",
          }),
          el("span", {
            class: "badge badge-info",
            text: `运行版本：${m && m.version ? m.version : "未知"}（非生产上线标识）`,
          }),
          el("button", {
            type: "button",
            class: "btn btn-sm",
            disabled: state.maintenanceLoading,
            onclick: () => loadMaintenance(false),
          }, [icon("refresh", 13), el("span", { text: state.maintenanceLoading ? "刷新中…" : "刷新状态" })]),
        ]),
      ]),
      state.maintenanceError
        ? el("div", { class: "card-body" }, [el("div", { class: "alert-error", text: state.maintenanceError })])
        : el("div", { class: "card-body form-stack" }, [
            el("div", { class: "maint-notice" }, [
              el("strong", { text: "安全说明：" }),
              el("span", { text: "仅读取运维预置可信目录；「生成切换计划」与「生成回退计划」仅生成离线计划，不在线覆盖服务。维护模式仅阻止新任务，不取消在途任务。" }),
            ]),
            m && m.message
              ? el("div", { class: "field-hint", text: `当前公告：${m.message}` })
              : null,
          ]),
    ]);

    const diskText = metrics.disk_free !== null && metrics.disk_free !== undefined
      ? `${formatNullableBytes(metrics.disk_free)} / ${formatNullableBytes(metrics.disk_total)}`
      : "未知";

    const metricsCard = el("div", { class: "kpi-grid maint-kpi-grid" }, [
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label", text: "CPU 使用率" }),
        el("div", { class: "kpi-value maint-kpi-val", text: formatPercent(metrics.cpu_percent) }),
        el("div", { class: "kpi-sub", text: `运行时长：${formatUptime(metrics.uptime)}` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label", text: "内存使用率" }),
        el("div", { class: "kpi-value maint-kpi-val", text: formatPercent(metrics.memory_percent) }),
        el("div", { class: "kpi-sub", text: `磁盘可用：${diskText}` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label", text: "队列 / 运行任务" }),
        el("div", {
          class: "kpi-value maint-kpi-val",
          text: `${metrics.queued === null || metrics.queued === undefined ? "未知" : metrics.queued} / ${metrics.running === null || metrics.running === undefined ? "未知" : metrics.running}`,
        }),
        el("div", { class: "kpi-sub", text: `计算进程：${metrics.worker || "未知"}` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label", text: "数据库 / 存储" }),
        el("div", { class: "kpi-value maint-kpi-val-sm", text: metrics.database || "未知" }),
        el("div", { class: "kpi-sub", text: `存储：${metrics.storage || "未知"}` }),
      ]),
      el("div", { class: "kpi-card" }, [
        el("div", { class: "kpi-label", text: "ENVI 引擎状态" }),
        el("div", { class: "kpi-value maint-kpi-val-sm", text: metrics.envi || "未知" }),
        el("div", { class: "kpi-sub", text: "由服务端探测上报" }),
      ]),
    ]);

    const modeCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("shield", 15), el("span", { text: "维护模式开关" })]),
      ]),
      el("div", { class: "card-body form-stack" }, [
        el("label", { class: "field" }, [
          el("span", { class: "field-label", text: "维护公告文案" }),
          msgInput,
        ]),
        el("div", { class: "form-row" }, [
          el("button", {
            type: "button",
            class: `btn ${isMaint ? "btn-primary" : "btn-danger"}`,
            disabled: state.maintenanceLoading || !m,
            text: isMaint ? "关闭维护模式（恢复服务）" : "开启维护模式",
            onclick: () => confirmAction({
              title: isMaint ? "确认关闭维护模式" : "高风险操作：开启维护模式",
              message: isMaint
                ? "关闭维护模式后将恢复新计算任务提交与常规访问，确认继续吗？"
                : "开启维护模式后仅阻止新计算任务提交，不会取消已在途执行的任务，并向用户展示维护公告。确认立即切换吗？",
              confirmText: isMaint ? "确认恢复" : "确认开启",
              danger: !isMaint,
              onConfirm: () => runMaintPost(
                "/mode",
                { enabled: !isMaint, message: msgInput.value.trim() },
                !isMaint ? "已开启维护模式" : "已关闭维护模式",
              ),
            }),
          }),
          el("button", {
            type: "button",
            class: "btn",
            disabled: state.maintenanceLoading || !m,
            text: "仅更新公告文案",
            onclick: async () => {
              try {
                await runMaintPost(
                  "/mode",
                  { enabled: isMaint, message: msgInput.value.trim() },
                  "已更新维护公告",
                );
              } catch (err) {
                toast(err.message || "更新公告失败", true);
              }
            },
          }),
        ]),
      ]),
    ]);

    const backupUnavailable = Boolean(m && m.backup_available === false);
    const backupsCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("files", 15), el("span", { text: "系统备份与校验" })]),
        el("button", {
          type: "button",
          class: "btn btn-sm btn-primary",
          disabled: state.maintenanceLoading || backupUnavailable,
          title: backupUnavailable ? "当前环境禁用本地备份，生产环境需使用外部备份" : "创建本地元数据与配置备份",
          onclick: () => confirmAction({
            title: "创建系统备份",
            message: "将备份本地 SQLite 数据库、云端本地存储对象及分用户工作区（含上传的影像），不含管理员独立的 4183 工作台资料/原始影像目录，不含远程 S3。确认立即创建备份吗？",
            confirmText: "立即备份",
            onConfirm: () => runMaintPost("/backup", {}, "备份任务已提交"),
          }),
        }, [icon("plus", 13), el("span", { text: "创建备份" })]),
      ]),
      backupUnavailable
        ? el("div", { class: "card-body" }, [
            el("div", {
              class: "alert-error",
              text: "当前环境不支持本地备份，生产环境需配置外部数据库与对象存储备份方案。",
            }),
          ])
        : null,
      backups.length === 0
        ? el("div", { class: "empty-state", text: "暂无备份记录，点击右上角「创建备份」生成快照。" })
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table maint-table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "备份 ID" }),
                  el("th", { text: "备份时间" }),
                  el("th", { text: "大小" }),
                  el("th", { text: "校验状态" }),
                  el("th", { text: "操作" }),
                ]),
              ]),
              el("tbody", {}, backups.map((b) =>
                el("tr", {}, [
                  el("td", { class: "cell-mono cell-ellipsis", "data-label": "备份 ID", title: b.id, text: b.id }),
                  el("td", { class: "cell-mono", "data-label": "备份时间", text: formatUnixTime(b.time) }),
                  el("td", { class: "cell-mono", "data-label": "大小", text: formatNullableBytes(b.size) }),
                  el("td", { "data-label": "校验状态" }, [
                    el("span", {
                      class: `badge ${b.verified ? "badge-teal" : "badge-warn"}`,
                      text: b.verified ? "已校验" : "未校验",
                    }),
                  ]),
                  el("td", { "data-label": "操作" }, [
                    el("button", {
                      type: "button",
                      class: "btn btn-sm",
                      disabled: state.maintenanceLoading,
                      text: "校验备份",
                      onclick: async () => {
                        try {
                          await runMaintPost("/verify-backup", { id: b.id }, `已完成备份校验：${b.id}`);
                        } catch (err) {
                          toast(err.message || "校验失败", true);
                        }
                      },
                    }),
                  ]),
                ]),
              )),
            ]),
          ]),
    ]);

    const releasesCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("upload", 15), el("span", { text: "可信发布包与离线切换计划" })]),
        el("span", { class: "field-hint", text: "仅来自运维预置可信目录" }),
      ]),
      releases.length === 0
        ? el("div", { class: "empty-state", text: "可信发布目录暂无可用版本包。" })
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table maint-table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "版本" }),
                  el("th", { text: "发布 ID" }),
                  el("th", { text: "时间" }),
                  el("th", { text: "完整性" }),
                  el("th", { text: "状态" }),
                  el("th", { text: "离线操作" }),
                ]),
              ]),
              el("tbody", {}, releases.map((r) =>
                el("tr", {}, [
                  el("td", { "data-label": "版本" }, [el("strong", { text: r.version || "—" })]),
                  el("td", { class: "cell-mono cell-ellipsis", "data-label": "发布 ID", title: r.id, text: r.id }),
                  el("td", { class: "cell-mono", "data-label": "时间", text: formatUnixTime(r.time) }),
                  el("td", { "data-label": "完整性" }, [
                    el("span", {
                      class: `badge ${r.verified ? "badge-teal" : "badge-danger"}`,
                      text: r.verified ? "已验证" : "未验证",
                    }),
                  ]),
                  el("td", { "data-label": "状态" }, [
                    el("span", { class: "badge badge-neutral", text: releaseStatusLabel(r.status) }),
                  ]),
                  el("td", { "data-label": "离线操作" }, [
                    el("div", { class: "cell-actions" }, [
                      el("button", {
                        type: "button",
                        class: "btn btn-sm btn-primary",
                        disabled: state.maintenanceLoading || !r.verified,
                        title: r.verified ? "仅生成离线切换计划，不在线覆盖运行服务" : "发布包未通过校验",
                        text: "生成切换计划",
                        onclick: () => confirmAction({
                          title: "高风险操作：生成离线更新切换计划",
                          message: `将为版本「${r.version}」（${r.id}）生成离线切换计划。此操作不会在线覆盖当前服务，需运维在维护窗口按计划执行离线切换。确认继续吗？`,
                          confirmText: "确认生成",
                          danger: true,
                          onConfirm: () => runMaintPost("/stage", { id: r.id }, `已生成 ${r.version} 离线切换计划`),
                        }),
                      }),
                      el("button", {
                        type: "button",
                        class: "btn btn-sm btn-danger",
                        disabled: state.maintenanceLoading,
                        title: "仅生成离线回退计划，不在线覆盖运行服务",
                        text: "生成回退计划",
                        onclick: () => confirmAction({
                          title: "高风险操作：生成离线回退计划",
                          message: `将为版本「${r.version}」（${r.id}）生成离线回退计划。此操作不会在线覆盖运行服务，需运维在维护窗口执行回退。确认继续吗？`,
                          confirmText: "确认回退计划",
                          danger: true,
                          onConfirm: () => runMaintPost("/rollback", { id: r.id }, `已生成回退至 ${r.version} 的离线计划`),
                        }),
                      }),
                    ]),
                  ]),
                ]),
              )),
            ]),
          ]),
    ]);

    const errorsCard = el("div", { class: "card" }, [
      el("div", { class: "card-head" }, [
        el("h3", { class: "card-title" }, [icon("logs", 15), el("span", { text: "最近错误记录" })]),
        el("span", { class: "field-hint", text: `共 ${errors.length} 条` }),
      ]),
      errors.length === 0
        ? el("div", { class: "empty-state", text: "暂无系统错误记录。" })
        : el("div", { class: "table-wrap" }, [
            el("table", { class: "table maint-table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "发生时间" }),
                  el("th", { text: "错误信息" }),
                ]),
              ]),
              el("tbody", {}, errors.map((e) =>
                el("tr", {}, [
                  el("td", { class: "cell-mono", "data-label": "发生时间", style: "white-space:nowrap", text: formatUnixTime(e.time) }),
                  el("td", { "data-label": "错误信息", text: e.message || "—" }),
                ]),
              )),
            ]),
          ]),
    ]);

    return el("div", { class: "form-stack" }, [
      headerCard,
      metricsCard,
      modeCard,
      backupsCard,
      releasesCard,
      errorsCard,
    ]);
  }

  /* ==================== Shell ==================== */
  function renderWorkspace() {
    const navGroups = [
      {
        label: "工作空间",
        items: [
          { id: "overview", label: "系统概览", icon: "overview" },
          { id: "projects", label: "项目管理", icon: "projects" },
          { id: "files", label: "数据文件", icon: "files" },
          { id: "jobs", label: "任务管理", icon: "jobs" },
        ],
      },
    ];
    if (isAdmin()) {
      const sysItems = [
        { id: "users", label: "用户权限", icon: "users" },
        { id: "logs", label: "审计日志", icon: "logs" },
      ];
      if (isSuperAdmin()) {
        sysItems.push({ id: "maintenance", label: "系统维护", icon: "wrench" });
      }
      navGroups.push({
        label: "系统管理",
        items: sysItems,
      });
    }

    const sectionTitles = {
      overview: "系统概览",
      projects: "项目管理",
      files: "数据文件与回收站",
      jobs: "云端任务管理",
      users: "用户权限管理",
      logs: "审计日志",
      maintenance: "系统维护中心",
    };

    const sidebar = el("aside", { class: `sidebar${state.sidebarOpen ? " is-open" : ""}` }, [
      el("div", { class: "sidebar-brand" }, [
        el("div", { class: "brand-mark brand-mark-sm" }, [icon("brand", 17)]),
        el("div", { class: "sidebar-brand-text" }, [
          el("div", { class: "sidebar-brand-title", text: "田镜云端" }),
          el("div", { class: "sidebar-brand-sub", text: isAdmin() ? "管理后台" : "用户工作空间" }),
        ]),
      ]),
      el("nav", { class: "sidebar-nav", "aria-label": "主导航" }, navGroups.flatMap((g) => [
        el("div", { class: "nav-group-label", text: g.label }),
        ...g.items.map((item) =>
          el("button", {
            type: "button",
            class: `nav-item${state.section === item.id ? " is-active" : ""}`,
            onclick: () => {
              state.section = item.id;
              state.sidebarOpen = false;
              if (item.id === "maintenance" && isSuperAdmin() && !state.maintenance) {
                void loadMaintenance(false);
                return;
              }
              render();
            },
          }, [icon(item.icon, 16), el("span", { text: item.label })]),
        ),
      ])),
      el("div", { class: "sidebar-footer" }, [
        el("div", { class: "health-pills" }, [
          el("span", { class: "health-pill" }, [
            el("span", { class: `health-dot${state.health && state.health.ok ? "" : " is-bad"}` }),
            el("span", { text: state.health && state.health.storage ? state.health.storage : "local" }),
          ]),
          el("span", { class: "health-pill", text: state.health && state.health.database ? state.health.database : "sqlite" }),
        ]),
        el("div", { class: "user-box" }, [
          el("div", { class: "user-meta" }, [
            el("div", { class: "user-name", text: state.user ? state.user.username : "" }),
            el("div", { class: "user-role", text: isSuperAdmin() ? "超级管理员" : (isAdmin() ? "管理员" : "普通用户") }),
          ]),
          el("button", {
            type: "button",
            class: "logout-btn",
            onclick: async () => {
              stopPolling();
              try {
                await api("/api/logout", { method: "POST" });
              } catch {
                // ignore
              }
              state.user = null;
              state.projects = [];
              state.files = [];
              state.jobs = [];
              state.users = [];
              state.logs = [];
              state.maintenance = null;
              state.maintenanceError = "";
              state.maintenanceMsgDirty = false;
              render();
            },
          }, [icon("logout", 13), el("span", { text: "退出" })]),
        ]),
      ]),
    ]);

    let bodyNode = null;
    switch (state.section) {
      case "projects":
        bodyNode = renderProjects();
        break;
      case "files":
        bodyNode = renderFiles();
        break;
      case "jobs":
        bodyNode = renderJobs();
        break;
      case "users":
        bodyNode = renderUsers();
        break;
      case "logs":
        bodyNode = renderLogs();
        break;
      case "maintenance":
        bodyNode = renderMaintenance();
        break;
      default:
        bodyNode = renderOverview();
        break;
    }

    const main = el("div", { class: "main" }, [
      el("header", { class: "topbar" }, [
        el("div", { class: "topbar-left" }, [
          el("button", {
            type: "button",
            class: "menu-btn",
            "aria-label": "打开菜单",
            onclick: () => {
              state.sidebarOpen = !state.sidebarOpen;
              render();
            },
          }, [icon("menu", 18)]),
          el("h2", { class: "page-title", text: sectionTitles[state.section] || "系统概览" }),
        ]),
        el("div", { class: "topbar-actions" }, [
          state.integrated && el("a",{class:"btn btn-sm btn-primary",href:"/workspace",text:"进入田镜工作台"}),
          el("button", {
            type: "button",
            class: "btn btn-sm",
            disabled: state.loading,
            onclick: () => loadAllData(),
          }, [icon("refresh", 14), el("span", { text: state.loading ? "同步中…" : "刷新数据" })]),
        ]),
      ]),
      el("main", { class: "content" }, [
        state.sessionMaintenance && state.sessionMaintenance.enabled
          ? el("div", { class: "maint-notice", role: "status" }, [
              el("strong", { text: "系统维护提醒：" }),
              el("span", {
                text: state.sessionMaintenance.message
                  ? state.sessionMaintenance.message
                  : "系统当前处于维护模式，暂不接受新计算任务提交，已在途任务不受影响。",
              }),
            ])
          : null,
        bodyNode,
      ]),
    ]);

    return el("div", { class: "layout" }, [
      state.sidebarOpen
        ? el("div", {
            class: "sidebar-backdrop",
            onclick: () => {
              state.sidebarOpen = false;
              render();
            },
          })
        : null,
      sidebar,
      main,
    ]);
  }

  function render() {
    if (!state.booted) return;
    syncUrl();
    clear(appRoot);
    appRoot.className = "";
    if (state.setup || !state.user) {
      stopPolling();
      appRoot.appendChild(renderAuth());
    } else {
      appRoot.appendChild(renderWorkspace());
    }
  }

  void bootstrap();
})();
