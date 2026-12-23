(() => {
  "use strict";

  const POLL_INTERVAL_MS = 2000;
  const AGY_LOGIN_GUIDE = "请在终端运行 agy login 登录你的 Google 账号";
  const NO_MATCH_EXACT = "没有采集到相应同款产品";

  const ACTIVE_STATUSES = new Set([
    "created",
    "collecting",
    "awaiting_human_verification",
    "collected",
    "processing_ai",
  ]);

  const STATUS_META = {
    created: { label: "已创建", pillClass: "pill-neutral" },
    collecting: { label: "采集中", pillClass: "pill-info" },
    awaiting_human_verification: { label: "等待人工验证", pillClass: "pill-warning" },
    collected: { label: "采集完成", pillClass: "pill-info" },
    processing_ai: { label: "AI 处理中", pillClass: "pill-info" },
    completed: { label: "已完成", pillClass: "pill-success" },
    no_match: { label: "无同款", pillClass: "pill-warning" },
    failed: { label: "失败", pillClass: "pill-danger" },
    cancelled: { label: "已取消", pillClass: "pill-neutral" },
  };

  const SUBSTAGE_LABELS = {
    waiting_for_chrome: "正在等待上一任务的 Chrome 采集完成…",
    collecting_taobao: "正在淘宝跨店采集候选图片…",
    collected: "采集完成，准备启动 AI 核验与出图…",
    no_match_generating_temu: "未找到同款，准备仅基于原图生成 5 张 Temu 图…",
    starting_ai: "正在启动 Nano Banana 处理流水线…",
    verifying_same_item: "正在进行同款同色视觉核验…",
    selecting_diverse: "正在按跨店铺与多角度策略精选（≤15 张）…",
    cleaning_images: "正在并发调用 Nano Banana 去字清理…",
    generating_temu: "正在生成 5 张 Temu 风格图…",
    regenerating_cleaned: "正在重新处理单张去字参考图…",
    regenerating_temu: "正在重新生成单张 Temu 风格图…",
  };

  const state = {
    health: null,
    defaultTemplates: [],
    templates: [],
    runs: [],
    currentRunId: null,
    currentRun: null,
    activeTab: "cleaned",
    cleanedPreviewMode: new Map(), // item_id -> "cleaned" | "orig"
    selectedFile: null,
    previewObjectUrl: null,
    pollTimer: null,
    pollToken: 0,
    loadedSettings: null,
    presetAppliedOnInit: false,
    userEditedTemplates: false,
    itemVersions: new Map(), // `${runId}:${kind}:${itemId}` -> integer bump after regenerate
    pendingRegen: new Map(), // `${runId}:${kind}:${itemId}` -> { beforeUpdatedAt, seenActive }
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function encodePathSegment(seg) {
    return encodeURIComponent(String(seg ?? ""));
  }

  function getItemCacheKey(runId, kind, item) {
    if (!item || !item.output_filename) return "";
    const parts = [item.output_filename];
    if (item.size_bytes != null) parts.push(item.size_bytes);
    if (item.width != null) parts.push(item.width);
    if (item.height != null) parts.push(item.height);
    const ver = state.itemVersions.get(`${runId}:${kind}:${item.item_id}`);
    if (ver) parts.push(`r${ver}`);
    return parts.join("_");
  }

  function buildRunFileUrl(runId, relativePath, cacheKey) {
    const cleanRel = String(relativePath || "")
      .replace(/^\/+/, "")
      .split("/")
      .filter((s) => s && s !== "." && s !== "..")
      .map(encodePathSegment)
      .join("/");
    const base = `/api/runs/${encodePathSegment(runId)}/files/${cleanRel}`;
    return cacheKey ? `${base}?v=${encodeURIComponent(cacheKey)}` : base;
  }

  function normalizeSubpath(prefix, filename) {
    const raw = String(filename || "").replace(/^\/+/, "");
    if (!raw) return "";
    if (raw.startsWith(`${prefix}/`)) return raw;
    return `${prefix}/${raw}`;
  }

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || Number.isNaN(bytes) || bytes < 0) return "--";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function formatTime(iso) {
    if (!iso) return "--";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    const pad = (n) => String(n).padStart(2, "0");
    return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
  }

  function getStatusMeta(status) {
    return STATUS_META[status] || { label: status || "未知", pillClass: "pill-neutral" };
  }

  function getPresetLabel(presetKey) {
    const presets = state.health && state.health.presets;
    if (presets && presets[presetKey]) {
      return presets[presetKey].label;
    }
    return presetKey === "portrait_3_4" ? "3:4 服饰/鞋帽" : "1:1 通用百货";
  }

  function showToast(message, tone = "default") {
    const container = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${tone === "default" ? "" : `toast-${tone}`}`;
    el.textContent = message;
    container.appendChild(el);
    window.setTimeout(() => {
      el.remove();
    }, 3400);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    let data = null;
    const ct = resp.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      data = await resp.json();
    } else if (!resp.ok) {
      const txt = await resp.text();
      throw new Error(txt || `请求失败（HTTP ${resp.status}）`);
    }
    if (!resp.ok) {
      const detail = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `HTTP ${resp.status}`;
      throw new Error(detail);
    }
    return data;
  }

  // Health Bar
  async function loadHealth() {
    const chromePill = $("chrome-pill");
    const chromeText = $("chrome-pill-text");
    const agyPill = $("agy-pill");
    const agyText = $("agy-pill-text");
    const engineBadge = $("engine-badge");
    const authGuideBar = $("auth-guide-bar");
    const authGuideText = $("auth-guide-text");

    try {
      const health = await apiFetch("/api/health");
      state.health = health;

      // Chrome status
      chromePill.className = `status-pill ${health.chrome_available ? "pill-success" : "pill-danger"}`;
      chromeText.textContent = health.chrome_available ? "Chrome 已就绪" : "未检测到 Chrome";

      // AI engine badge
      engineBadge.textContent = `引擎：${health.ai_engine || "--"}`;

      // agy / AI status
      const isAgyEngine = health.ai_engine === "agy_cli";
      const aiDetail = String(health.ai_detail || "").trim();
      const needsAgyLogin = isAgyEngine && /agy login|登录状态目录/.test(aiDetail);
      agyPill.title = aiDetail || (isAgyEngine ? "agy CLI 状态" : "AI 引擎状态");
      if (health.ai_ready && health.ai_authenticated !== false) {
        agyPill.className = "status-pill pill-success";
        agyText.textContent = isAgyEngine ? "agy 已登录" : "AI 已就绪";
        authGuideBar.classList.add("hidden");
      } else if (isAgyEngine && health.ai_authenticated === false && (needsAgyLogin || !aiDetail)) {
        agyPill.className = "status-pill pill-warning";
        agyText.textContent = "agy 未登录";
        authGuideText.textContent = aiDetail
          ? `${AGY_LOGIN_GUIDE}（${aiDetail}）`
          : AGY_LOGIN_GUIDE;
        authGuideBar.classList.remove("hidden");
      } else {
        agyPill.className = "status-pill pill-danger";
        agyText.textContent = isAgyEngine ? "agy 未就绪" : "AI 未就绪";
        authGuideText.textContent = aiDetail
          || (isAgyEngine
            ? AGY_LOGIN_GUIDE
            : "当前 AI 引擎不可用，请在设置中检查配置。");
        authGuideBar.classList.remove("hidden");
      }

      // Sync preset spec hints
      if (health.presets) {
        for (const [key, spec] of Object.entries(health.presets)) {
          const el = document.querySelector(`[data-preset-spec="${key}"]`);
          if (el) {
            const maxMb = Math.max(1, Math.round((spec.max_bytes || 2097152) / (1024 * 1024)));
            el.textContent = `${spec.width}×${spec.height} · < ${maxMb}MB JPEG`;
          }
        }
      }

      // Default preset on first load
      if (!state.presetAppliedOnInit && health.default_preset) {
        const radio = document.querySelector(`input[name="temu_preset"][value="${CSS.escape(health.default_preset)}"]`);
        if (radio) radio.checked = true;
        state.presetAppliedOnInit = true;
      }

      // Default templates
      if (Array.isArray(health.default_templates) && health.default_templates.length > 0) {
        state.defaultTemplates = health.default_templates.map((t) => ({ ...t }));
        if (!state.userEditedTemplates) {
          state.templates = state.defaultTemplates.map((t) => ({ ...t }));
          renderTemplateEditor();
        }
      }
    } catch (err) {
      chromePill.className = "status-pill pill-danger";
      chromeText.textContent = "健康检测失败";
      agyPill.className = "status-pill pill-danger";
      agyText.textContent = "后端离线";
      engineBadge.textContent = "引擎：--";
      authGuideText.textContent = `无法连接后端健康检查接口：${err.message}`;
      authGuideBar.classList.remove("hidden");
    }
  }

  // Template Editor
  function renderTemplateEditor() {
    const container = $("template-editor-list");
    container.innerHTML = state.templates
      .map(
        (tpl, idx) => `
      <div class="template-editor-item" data-tpl-index="${idx}">
        <div class="template-editor-head">
          <span class="mono">${escapeHtml(tpl.template_id)}</span>
          <span>第 ${idx + 1} 张</span>
        </div>
        <input
          type="text"
          class="text-input tpl-name-input"
          data-tpl-field="name"
          data-tpl-index="${idx}"
          value="${escapeHtml(tpl.name)}"
          placeholder="模板名称"
          required
        />
        <textarea
          class="textarea-input tpl-prompt-input"
          data-tpl-field="prompt"
          data-tpl-index="${idx}"
          rows="3"
          placeholder="生成提示词"
          required
        >${escapeHtml(tpl.prompt)}</textarea>
      </div>`
      )
      .join("");
  }

  function handleTemplateInput(event) {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;
    const field = target.dataset.tplField;
    const idx = Number(target.dataset.tplIndex);
    if (!field || Number.isNaN(idx) || !state.templates[idx]) return;
    state.templates[idx][field] = target.value;
    state.userEditedTemplates = true;
  }

  function resetTemplates() {
    state.templates = state.defaultTemplates.map((t) => ({ ...t }));
    state.userEditedTemplates = false;
    renderTemplateEditor();
    showToast("已恢复默认 5 张 Temu 风格模板", "info");
  }

  // File Upload & Dropzone
  function clearSelectedFile() {
    state.selectedFile = null;
    if (state.previewObjectUrl) {
      URL.revokeObjectURL(state.previewObjectUrl);
      state.previewObjectUrl = null;
    }
    $("source-file-input").value = "";
    $("dropzone-empty").classList.remove("hidden");
    $("dropzone-preview").classList.add("hidden");
    $("preview-img").removeAttribute("src");
  }

  function setSelectedFile(file) {
    if (!file) {
      clearSelectedFile();
      return;
    }
    if (file.type && !file.type.startsWith("image/")) {
      showFormError("请上传有效的图片文件（JPG、PNG、WEBP 等）。");
      return;
    }
    hideFormError();
    state.selectedFile = file;
    if (state.previewObjectUrl) {
      URL.revokeObjectURL(state.previewObjectUrl);
    }
    state.previewObjectUrl = URL.createObjectURL(file);
    $("preview-img").src = state.previewObjectUrl;
    $("preview-name").textContent = file.name || "未命名图片";
    $("preview-size").textContent = formatBytes(file.size);
    $("dropzone-empty").classList.add("hidden");
    $("dropzone-preview").classList.remove("hidden");
  }

  function showFormError(msg) {
    const el = $("form-error");
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function hideFormError() {
    const el = $("form-error");
    el.textContent = "";
    el.classList.add("hidden");
  }

  function parseManualUrlTokens(rawText) {
    return String(rawText || "")
      .split(/[\r\n,，]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function updateManualUrlCounter() {
    const tokens = parseManualUrlTokens($("manual-urls-input").value);
    const el = $("manual-url-counter");
    el.textContent = `当前 ${tokens.length} 条链接（最多 12 条）`;
    el.style.color = tokens.length > 12 ? "var(--danger)" : "";
  }

  // History Sidebar
  async function loadRunsList() {
    try {
      const runs = await apiFetch("/api/runs");
      state.runs = Array.isArray(runs) ? runs : [];
      renderHistoryList();
    } catch (err) {
      showToast(`加载历史任务失败：${err.message}`, "error");
    }
  }

  function renderHistoryList() {
    const listEl = $("history-list");
    $("history-count").textContent = String(state.runs.length);
    if (state.runs.length === 0) {
      listEl.innerHTML = `<div class="history-empty">暂无历史任务</div>`;
      return;
    }
    listEl.innerHTML = state.runs
      .map((run) => {
        const meta = getStatusMeta(run.status);
        const title = run.product_hint && run.product_hint.trim()
          ? run.product_hint.trim()
          : run.run_id;
        const thumbUrl = buildRunFileUrl(run.run_id, run.source_filename || "source.jpg");
        const activeClass = run.run_id === state.currentRunId ? "active" : "";
        return `
        <button type="button" class="history-item ${activeClass}" data-run-id="${escapeHtml(run.run_id)}">
          <img class="history-thumb" src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" />
          <div class="history-item-body">
            <div class="history-item-title">${escapeHtml(title)}</div>
            <div class="history-item-meta">
              <span>${escapeHtml(formatTime(run.created_at))}</span>
              <span class="status-pill ${meta.pillClass}" style="padding:1px 6px;font-size:10.5px;">${escapeHtml(meta.label)}</span>
            </div>
          </div>
        </button>`;
      })
      .join("");
  }

  // View Switching & Polling
  function stopPolling() {
    if (state.pollTimer !== null) {
      window.clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    state.pollToken += 1;
  }

  function showUploadView() {
    stopPolling();
    state.currentRunId = null;
    state.currentRun = null;
    state.cleanedPreviewMode.clear();
    $("upload-view").classList.remove("hidden");
    $("run-view").classList.add("hidden");
    renderHistoryList();
  }

  async function selectRun(runId) {
    stopPolling();
    state.currentRunId = runId;
    state.cleanedPreviewMode.clear();
    $("upload-view").classList.add("hidden");
    $("run-view").classList.remove("hidden");
    renderHistoryList();
    await fetchAndRenderRun(runId, state.pollToken);
  }

  async function fetchAndRenderRun(runId, token, retriesLeft = 0) {
    try {
      const run = await apiFetch(`/api/runs/${encodePathSegment(runId)}`);
      if (token !== state.pollToken || state.currentRunId !== runId) return;
      state.currentRun = run;
      renderRunWorkspace(run);

      // Keep history status synced cleanly
      const idx = state.runs.findIndex((r) => r.run_id === run.run_id);
      if (idx >= 0) {
        state.runs[idx] = { ...state.runs[idx], ...run };
      } else {
        state.runs.unshift(run);
      }
      renderHistoryList();

      if (ACTIVE_STATUSES.has(run.status)) {
        state.pollTimer = window.setTimeout(() => {
          fetchAndRenderRun(runId, token);
        }, POLL_INTERVAL_MS);
      } else if (retriesLeft > 0) {
        state.pollTimer = window.setTimeout(() => {
          fetchAndRenderRun(runId, token, retriesLeft - 1);
        }, 500);
      }
    } catch (err) {
      if (token !== state.pollToken) return;
      showToast(`读取任务失败：${err.message}`, "error");
    }
  }

  function computeStepperStates(run) {
    const status = run.status;
    const sub = run.sub_stage || "";
    const hasCleaned = Array.isArray(run.cleaned_items) && run.cleaned_items.length > 0;
    const hasTemu = Array.isArray(run.temu_items) && run.temu_items.length > 0;
    const noMatch = run.match_found === false || status === "no_match";

    // Step array 1..5 states: pending | active | done | warning | error | skipped
    const steps = ["pending", "pending", "pending", "pending", "pending"];

    if (status === "created") {
      steps[0] = "active";
    } else if (status === "collecting") {
      steps[0] = "active";
    } else if (status === "awaiting_human_verification") {
      steps[0] = "warning";
    } else if (status === "collected") {
      steps[0] = "done";
      if (sub === "no_match_generating_temu") {
        steps[1] = "done";
        steps[2] = "skipped";
        steps[3] = "skipped";
        steps[4] = "active";
      } else {
        steps[1] = "active";
      }
    } else if (status === "processing_ai") {
      steps[0] = "done";
      if (sub === "verifying_same_item" || sub === "starting_ai") {
        steps[1] = "active";
      } else if (sub === "selecting_diverse") {
        steps[1] = "done";
        steps[2] = "active";
      } else if (sub === "cleaning_images" || sub === "regenerating_cleaned") {
        steps[1] = "done";
        steps[2] = "done";
        steps[3] = "active";
      } else if (sub === "generating_temu" || sub === "regenerating_temu") {
        steps[1] = "done";
        steps[2] = noMatch ? "skipped" : "done";
        steps[3] = noMatch && !hasCleaned ? "skipped" : "done";
        steps[4] = "active";
      } else if (hasTemu) {
        steps[1] = "done";
        steps[2] = noMatch ? "skipped" : "done";
        steps[3] = noMatch && !hasCleaned ? "skipped" : "done";
        steps[4] = "active";
      } else if (hasCleaned) {
        steps[1] = "done";
        steps[2] = "done";
        steps[3] = "active";
      } else {
        steps[1] = "active";
      }
    } else if (status === "no_match") {
      steps[0] = "done";
      steps[1] = "done";
      steps[2] = "skipped";
      steps[3] = "skipped";
      steps[4] = "skipped";
    } else if (status === "completed") {
      steps[0] = "done";
      steps[1] = "done";
      steps[2] = noMatch && !hasCleaned ? "skipped" : "done";
      steps[3] = noMatch && !hasCleaned ? "skipped" : "done";
      steps[4] = hasTemu ? "done" : "skipped";
    } else if (status === "failed") {
      if (hasTemu) {
        steps[0] = "done";
        steps[1] = "done";
        steps[2] = noMatch ? "skipped" : "done";
        steps[3] = noMatch && !hasCleaned ? "skipped" : "done";
        steps[4] = "error";
      } else if (hasCleaned) {
        steps[0] = "done";
        steps[1] = "done";
        steps[2] = "done";
        steps[3] = "error";
      } else if (Array.isArray(run.candidates) && run.candidates.length > 0) {
        steps[0] = "done";
        steps[1] = "error";
      } else {
        steps[0] = "error";
      }
    } else if (status === "cancelled") {
      if (hasCleaned) {
        steps[0] = "done";
        steps[1] = "done";
        steps[2] = "done";
      } else if (Array.isArray(run.candidates) && run.candidates.length > 0) {
        steps[0] = "done";
      }
    }
    return steps;
  }

  function renderRunWorkspace(run) {
    const meta = getStatusMeta(run.status);
    const isActive = ACTIVE_STATUSES.has(run.status);

    if (state.pendingRegen.size > 0) {
      const prefix = `${run.run_id}:`;
      for (const [key, entry] of Array.from(state.pendingRegen.entries())) {
        if (!key.startsWith(prefix)) continue;
        if (isActive) {
          entry.seenActive = true;
        } else if (entry.seenActive || run.updated_at !== entry.beforeUpdatedAt) {
          state.itemVersions.set(key, (state.itemVersions.get(key) || 0) + 1);
          state.pendingRegen.delete(key);
        }
      }
    }

    // Header
    $("run-source-thumb").src = buildRunFileUrl(run.run_id, run.source_filename || "source.jpg");
    $("run-title").textContent = run.product_hint && run.product_hint.trim()
      ? run.product_hint.trim()
      : "未命名商品任务";
    const statusPill = $("run-status-pill");
    statusPill.className = `status-pill ${meta.pillClass}`;
    statusPill.textContent = meta.label;
    $("run-preset-pill").textContent = getPresetLabel(run.temu_preset);
    $("run-mode-pill").classList.toggle("hidden", !run.is_manual_links);
    $("run-id-text").textContent = run.run_id;
    $("run-time-text").textContent = `创建于 ${formatTime(run.created_at)}`;

    // Cancel button in header
    $("cancel-run-btn").classList.toggle("hidden", !isActive || run.status === "awaiting_human_verification");

    // Human verification banner
    const verBanner = $("verification-banner");
    if (run.status === "awaiting_human_verification") {
      verBanner.classList.remove("hidden");
      $("verification-reason").textContent =
        run.verification_reason || "淘宝触发了安全验证，请切到弹出的 Chrome 窗口完成操作后点击继续。";
    } else {
      verBanner.classList.add("hidden");
    }

    // Error / Cancelled banners
    const errBanner = $("run-error-banner");
    if (run.status === "failed" && run.error_message) {
      errBanner.textContent = `任务执行失败：${run.error_message}`;
      errBanner.classList.remove("hidden");
    } else {
      errBanner.textContent = "";
      errBanner.classList.add("hidden");
    }
    $("run-cancelled-banner").classList.toggle("hidden", run.status !== "cancelled");

    // Stepper & sub-stage text
    const substageEl = $("substage-text");
    if (run.status === "awaiting_human_verification") {
      substageEl.textContent = "等待你在 Chrome 窗口完成验证";
    } else if (run.sub_stage && SUBSTAGE_LABELS[run.sub_stage]) {
      substageEl.textContent = SUBSTAGE_LABELS[run.sub_stage];
    } else if (run.status === "completed") {
      substageEl.textContent = "全部阶段已执行完毕";
    } else if (run.status === "no_match") {
      substageEl.textContent = "核验完成，未找到同款商品";
    } else if (run.status === "failed") {
      substageEl.textContent = "执行中止";
    } else if (run.status === "cancelled") {
      substageEl.textContent = "任务已手动取消";
    } else {
      substageEl.textContent = run.sub_stage || "";
    }

    const candidates = Array.isArray(run.candidates) ? run.candidates : [];
    const selectedCount = candidates.filter((c) => c.selected).length;
    const cleaned = Array.isArray(run.cleaned_items) ? run.cleaned_items : [];
    const cleanedDone = cleaned.filter((i) => i.status === "done").length;
    const cleanedTotal = cleaned.length || selectedCount;
    const temu = Array.isArray(run.temu_items) ? run.temu_items : [];
    const temuDone = temu.filter((i) => i.status === "done").length;
    const temuTarget = Array.isArray(run.templates) && run.templates.length > 0 ? run.templates.length : 5;

    const counters = [];
    if (candidates.length > 0) counters.push(`候选 ${candidates.length}`);
    if (selectedCount > 0) counters.push(`精选 ${selectedCount}`);
    if (cleanedTotal > 0 || run.sub_stage === "cleaning_images") {
      counters.push(`去字 ${cleanedDone}/${cleanedTotal || 15}`);
    }
    if (temu.length > 0 || run.sub_stage === "generating_temu") {
      counters.push(`Temu ${temuDone}/${temuTarget}`);
    }
    $("progress-counters").innerHTML = counters
      .map((text) => `<span class="counter-chip">${escapeHtml(text)}</span>`)
      .join("");

    const stepStates = computeStepperStates(run);
    document.querySelectorAll("#stepper-list .step-item").forEach((el, idx) => {
      const st = stepStates[idx] || "pending";
      el.className = `step-item ${st}`;
      const circle = el.querySelector(".step-circle");
      if (circle) {
        if (st === "done") circle.textContent = "✓";
        else if (st === "error") circle.textContent = "×";
        else if (st === "warning") circle.textContent = "!";
        else circle.textContent = String(idx + 1);
      }
    });

    // Live log tail
    const logOutput = $("log-output");
    const logHint = $("log-status-hint");
    const logText = typeof run.log_tail === "string" && run.log_tail.trim() ? run.log_tail : "";
    if (logText) {
      logOutput.textContent = logText;
      logHint.textContent = `${logText.split(/\r?\n/).length} 行日志`;
      if ($("log-drawer").open) {
        logOutput.scrollTop = logOutput.scrollHeight;
      }
    } else {
      logOutput.textContent = "暂无日志输出";
      logHint.textContent = isActive ? "等待写入…" : "暂无日志";
    }

    // No-match banner
    const noMatchBanner = $("no-match-banner");
    if (run.match_found === false || run.status === "no_match") {
      $("no-match-title").textContent = NO_MATCH_EXACT;
      const baseDesc = run.generate_temu_on_no_match
        ? "已按设置仅基于你上传的产品原图继续生成 5 张 Temu 风格图。"
        : "已按设置跳过 Temu 风格图生成；如需兜底出图，可新建任务并勾选“无同款时仍基于原图生成 5 张 Temu 图”。";
      const extraMsg = typeof run.match_message === "string" ? run.match_message.trim() : "";
      $("no-match-desc").textContent = extraMsg && extraMsg !== NO_MATCH_EXACT
        ? `${baseDesc} 补充说明：${extraMsg}`
        : baseDesc;
      noMatchBanner.classList.remove("hidden");
    } else {
      noMatchBanner.classList.add("hidden");
    }

    // Delivery links
    const zipBtn = $("download-zip-btn");
    zipBtn.href = `/api/runs/${encodePathSegment(run.run_id)}/zip`;
    zipBtn.setAttribute("download", `${run.run_id}_temu_outputs.zip`);

    // Tabs & counts
    $("tab-count-cleaned").textContent = cleaned.length > 0 ? `${cleanedDone}/${cleaned.length}` : "0/15";
    $("tab-count-temu").textContent = `${temuDone}/${temuTarget}`;

    renderCleanedGrid(run, isActive);
    renderTemuGrid(run, isActive);
    applyActiveTab();
  }

  function applyActiveTab() {
    const isCleaned = state.activeTab === "cleaned";
    $("tab-btn-cleaned").classList.toggle("active", isCleaned);
    $("tab-btn-cleaned").setAttribute("aria-selected", String(isCleaned));
    $("tab-btn-temu").classList.toggle("active", !isCleaned);
    $("tab-btn-temu").setAttribute("aria-selected", String(!isCleaned));
    $("tab-panel-cleaned").classList.toggle("hidden", !isCleaned);
    $("tab-panel-temu").classList.toggle("hidden", isCleaned);
  }

  function renderCleanedGrid(run, isActive) {
    const grid = $("cleaned-grid");
    const empty = $("cleaned-empty");
    const items = Array.isArray(run.cleaned_items) ? run.cleaned_items : [];

    if (items.length === 0) {
      grid.innerHTML = "";
      empty.classList.remove("hidden");
      empty.textContent = run.match_found === false
        ? "未采集到同款产品，暂无去字参考图。"
        : (isActive ? "正在处理去字参考图，完成后将自动展示…" : "暂无去字参考图。");
      return;
    }

    empty.classList.add("hidden");

    grid.innerHTML = items
      .map((item) => {
        const isDone = item.status === "done" && item.output_filename;
        const origRel = normalizeSubpath("candidates", item.source_filename);
        const origUrl = origRel ? buildRunFileUrl(run.run_id, origRel) : "";
        const cleanedRel = isDone ? normalizeSubpath("01_cleaned", item.output_filename) : "";
        const cleanedUrl = cleanedRel
          ? buildRunFileUrl(run.run_id, cleanedRel, getItemCacheKey(run.run_id, "cleaned", item))
          : "";
        const viewMode = state.cleanedPreviewMode.get(item.item_id) || (isDone ? "cleaned" : "orig");
        const displayUrl = viewMode === "orig" ? origUrl : (cleanedUrl || origUrl);

        const tags = [];
        if (item.angle) tags.push(`<span class="tag">${escapeHtml(item.angle)}</span>`);
        if (item.presentation) tags.push(`<span class="tag">${escapeHtml(item.presentation)}</span>`);
        if (item.aspect_warning) {
          tags.push(`<span class="tag tag-warn" title="去字前后宽高比变化偏大，建议点开对比确认未裁剪">比例警告</span>`);
        }
        if (item.status !== "done") {
          tags.push(`<span class="tag tag-danger">${escapeHtml(item.status === "failed" ? "处理失败" : item.status)}</span>`);
        }

        const dimText = item.width && item.height ? `${item.width}×${item.height}` : "--";
        const sizeText = item.size_bytes != null ? formatBytes(item.size_bytes) : "--";

        const mediaHtml = isDone || origUrl
          ? `
            <div class="img-card-media" data-action="lightbox-cleaned" data-item-id="${escapeHtml(item.item_id)}">
              ${isDone ? `
                <div class="media-mode-switch" role="group" aria-label="原图与去字图切换">
                  <button type="button" class="media-mode-btn ${viewMode === "orig" ? "active" : ""}" data-action="toggle-cleaned-view" data-item-id="${escapeHtml(item.item_id)}" data-mode="orig">原图</button>
                  <button type="button" class="media-mode-btn ${viewMode === "cleaned" ? "active" : ""}" data-action="toggle-cleaned-view" data-item-id="${escapeHtml(item.item_id)}" data-mode="cleaned">去字图</button>
                </div>` : ""}
              <img src="${escapeHtml(displayUrl)}" alt="${escapeHtml(item.shop_name || item.item_id)}" loading="lazy" />
            </div>`
          : `
            <div class="img-card-media">
              <div class="img-card-failed">
                <strong>处理失败</strong>
                <span>${escapeHtml(item.error || "未知错误")}</span>
              </div>
            </div>`;

        return `
        <article class="img-card" data-cleaned-id="${escapeHtml(item.item_id)}">
          ${mediaHtml}
          <div class="img-card-body">
            <div class="img-card-title" title="${escapeHtml(item.shop_name)}">${escapeHtml(item.shop_name || "未知店铺")}</div>
            <div class="badge-row">${tags.join("")}</div>
            <div class="img-card-meta">${escapeHtml(dimText)} · ${escapeHtml(sizeText)}</div>
            ${!isDone && item.error ? `<div class="muted-sm" style="color:var(--danger);">${escapeHtml(item.error)}</div>` : ""}
            <div class="img-card-actions">
              ${isDone ? `<a class="btn btn-secondary btn-xs" href="${escapeHtml(cleanedUrl)}" download="${escapeHtml(item.output_filename)}">下载</a>` : ""}
              <button
                type="button"
                class="btn btn-secondary btn-xs"
                data-action="regenerate"
                data-kind="cleaned"
                data-item-id="${escapeHtml(item.item_id)}"
                ${isActive ? "disabled" : ""}
              >重新处理</button>
            </div>
          </div>
        </article>`;
      })
      .join("");
  }

  function renderTemuGrid(run, isActive) {
    const grid = $("temu-grid");
    const empty = $("temu-empty");
    const items = Array.isArray(run.temu_items) ? run.temu_items : [];
    const isPortrait = run.temu_preset === "portrait_3_4";

    if (items.length === 0) {
      grid.innerHTML = "";
      empty.classList.remove("hidden");
      empty.textContent = run.status === "no_match" && !run.generate_temu_on_no_match
        ? "未找到同款，且未开启无同款生成 Temu 图。"
        : (isActive ? "正在生成 5 张 Temu 风格图，完成后将自动展示…" : "暂无 Temu 风格图。");
      return;
    }

    empty.classList.add("hidden");

    grid.innerHTML = items
      .map((item) => {
        const isDone = item.status === "done" && item.output_filename;
        const temuRel = isDone ? normalizeSubpath("02_temu_style", item.output_filename) : "";
        const temuUrl = temuRel
          ? buildRunFileUrl(run.run_id, temuRel, getItemCacheKey(run.run_id, "temu", item))
          : "";
        const dimText = item.width && item.height ? `${item.width}×${item.height}` : "--";
        const kbText = item.size_bytes != null ? `${Math.round(item.size_bytes / 1024)}KB` : "--";
        const specBadge = `${dimText} · ${kbText}`;

        const mediaHtml = isDone
          ? `
            <div class="img-card-media ${isPortrait ? "portrait" : ""}" data-action="lightbox-temu" data-item-id="${escapeHtml(item.item_id)}">
              <span class="media-corner-badge">${escapeHtml(specBadge)}</span>
              <img src="${escapeHtml(temuUrl)}" alt="${escapeHtml(item.template_name || item.template_id)}" loading="lazy" />
            </div>`
          : `
            <div class="img-card-media ${isPortrait ? "portrait" : ""}">
              <div class="img-card-failed">
                <strong>生成失败</strong>
                <span>${escapeHtml(item.error || "未知错误")}</span>
              </div>
            </div>`;

        return `
        <article class="img-card" data-temu-id="${escapeHtml(item.item_id)}">
          ${mediaHtml}
          <div class="img-card-body">
            <div class="img-card-title" title="${escapeHtml(item.template_name)}">${escapeHtml(item.template_name || item.template_id)}</div>
            <div class="badge-row">
              <span class="tag mono">${escapeHtml(item.template_id)}</span>
              <span class="tag">${escapeHtml(specBadge)}</span>
              ${item.status !== "done" ? `<span class="tag tag-danger">失败</span>` : ""}
            </div>
            <div class="img-card-actions">
              ${isDone ? `<a class="btn btn-secondary btn-xs" href="${escapeHtml(temuUrl)}" download="${escapeHtml(item.output_filename)}">下载</a>` : ""}
              <button
                type="button"
                class="btn btn-secondary btn-xs"
                data-action="regenerate"
                data-kind="temu"
                data-item-id="${escapeHtml(item.item_id)}"
                ${isActive ? "disabled" : ""}
              >重新生成</button>
            </div>
          </div>
        </article>`;
      })
      .join("");
  }

  // Lightbox
  function openCleanedLightbox(itemId) {
    const run = state.currentRun;
    if (!run) return;
    const item = (run.cleaned_items || []).find((i) => i.item_id === itemId);
    if (!item) return;

    const origRel = normalizeSubpath("candidates", item.source_filename);
    const origUrl = origRel ? buildRunFileUrl(run.run_id, origRel) : "";
    const isDone = item.status === "done" && item.output_filename;
    const cleanedRel = isDone ? normalizeSubpath("01_cleaned", item.output_filename) : "";
    const cleanedUrl = cleanedRel
      ? buildRunFileUrl(run.run_id, cleanedRel, getItemCacheKey(run.run_id, "cleaned", item))
      : "";

    $("lightbox-title").textContent = `${item.shop_name || "未知店铺"} · 原图 / 去字对比`;
    const metaParts = [item.angle, item.presentation, item.width && item.height ? `${item.width}×${item.height}` : null, item.aspect_warning ? "比例警告" : null].filter(Boolean);
    $("lightbox-subtitle").textContent = metaParts.join(" · ");

    const dl = $("lightbox-download");
    if (isDone) {
      dl.href = cleanedUrl;
      dl.setAttribute("download", item.output_filename);
      dl.classList.remove("hidden");
    } else {
      dl.classList.add("hidden");
    }

    $("lightbox-body").innerHTML = `
      <div class="lightbox-compare">
        <div class="lightbox-pane">
          <div class="lightbox-pane-title">淘宝原图（候选）</div>
          ${origUrl ? `<img src="${escapeHtml(origUrl)}" alt="淘宝原图" />` : `<div class="empty-state">原图不存在</div>`}
        </div>
        <div class="lightbox-pane">
          <div class="lightbox-pane-title">Nano Banana 去字图</div>
          ${isDone ? `<img src="${escapeHtml(cleanedUrl)}" alt="去字图" />` : `<div class="empty-state">${escapeHtml(item.error || "尚未生成去字图")}</div>`}
        </div>
      </div>`;
    $("lightbox-modal").classList.remove("hidden");
  }

  function openTemuLightbox(itemId) {
    const run = state.currentRun;
    if (!run) return;
    const item = (run.temu_items || []).find((i) => i.item_id === itemId);
    if (!item || item.status !== "done" || !item.output_filename) return;

    const temuRel = normalizeSubpath("02_temu_style", item.output_filename);
    const temuUrl = buildRunFileUrl(run.run_id, temuRel, getItemCacheKey(run.run_id, "temu", item));
    const dimText = item.width && item.height ? `${item.width}×${item.height}` : "--";
    const kbText = item.size_bytes != null ? `${Math.round(item.size_bytes / 1024)}KB` : "--";

    $("lightbox-title").textContent = item.template_name || item.template_id;
    $("lightbox-subtitle").textContent = `${item.template_id} · ${dimText} · ${kbText}`;

    const dl = $("lightbox-download");
    dl.href = temuUrl;
    dl.setAttribute("download", item.output_filename);
    dl.classList.remove("hidden");

    $("lightbox-body").innerHTML = `
      <div class="lightbox-single">
        <img src="${escapeHtml(temuUrl)}" alt="${escapeHtml(item.template_name || item.template_id)}" />
      </div>`;
    $("lightbox-modal").classList.remove("hidden");
  }

  function closeLightbox() {
    $("lightbox-modal").classList.add("hidden");
    $("lightbox-body").innerHTML = "";
  }

  // Actions
  async function handleCreateRun(event) {
    event.preventDefault();
    hideFormError();

    if (!state.selectedFile) {
      showFormError("请先上传一张产品原图。");
      return;
    }

    const manualRaw = $("manual-urls-input").value.trim();
    const manualTokens = parseManualUrlTokens(manualRaw);
    if (manualTokens.length > 12) {
      showFormError("手动粘贴的淘宝商品链接最多支持 12 条。");
      return;
    }

    const presetRadio = document.querySelector('input[name="temu_preset"]:checked');
    const temuPreset = presetRadio ? presetRadio.value : "square_1_1";

    const formData = new FormData();
    formData.append("source", state.selectedFile);
    formData.append("product_hint", $("product-hint-input").value.trim());
    formData.append("temu_preset", temuPreset);
    formData.append("generate_temu_on_no_match", $("generate-on-no-match").checked ? "true" : "false");
    if (state.templates.length > 0) {
      const hasBlankTemplate = state.templates.some(
        (tpl) => !String(tpl.name || "").trim() || !String(tpl.prompt || "").trim()
      );
      if (hasBlankTemplate) {
        $("templates-details").open = true;
        showFormError("自定义 5 张 Temu 风格模板的名称和提示词均不能为空。");
        return;
      }
      const normalizedTemplates = state.templates.map((tpl) => ({
        template_id: tpl.template_id,
        name: String(tpl.name).trim(),
        prompt: String(tpl.prompt).trim(),
      }));
      formData.append("templates_json", JSON.stringify(normalizedTemplates));
    }
    if (manualRaw) {
      formData.append("manual_urls", manualRaw);
    }

    const btn = $("start-run-btn");
    btn.disabled = true;
    btn.textContent = "正在创建任务…";
    try {
      const manifest = await apiFetch("/api/runs", { method: "POST", body: formData });
      showToast("任务已创建并开始执行", "success");
      await loadRunsList();
      await selectRun(manifest.run_id);
    } catch (err) {
      showFormError(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "开始采集并自动出图";
    }
  }

  async function handleResumeRun() {
    const runId = state.currentRunId;
    if (!runId) return;
    const btn = $("resume-run-btn");
    btn.disabled = true;
    try {
      await apiFetch(`/api/runs/${encodePathSegment(runId)}/resume`, { method: "POST" });
      showToast("已通知继续采集", "success");
      if (state.currentRunId === runId) {
        stopPolling();
        await fetchAndRenderRun(runId, state.pollToken);
      }
    } catch (err) {
      showToast(`继续采集失败：${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleCancelRun() {
    const runId = state.currentRunId;
    if (!runId) return;
    try {
      await apiFetch(`/api/runs/${encodePathSegment(runId)}/cancel`, { method: "POST" });
      showToast("已取消当前任务", "info");
      if (state.currentRunId === runId) {
        stopPolling();
        await fetchAndRenderRun(runId, state.pollToken);
      }
    } catch (err) {
      showToast(`取消任务失败：${err.message}`, "error");
    }
  }

  async function handleRegenerate(kind, itemId, btn) {
    const runId = state.currentRunId;
    if (!runId) return;
    if (btn) btn.disabled = true;
    try {
      await apiFetch(`/api/runs/${encodePathSegment(runId)}/regenerate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind, item_id: itemId }),
      });
      state.pendingRegen.set(`${runId}:${kind}:${itemId}`, {
        beforeUpdatedAt: state.currentRun ? state.currentRun.updated_at || "" : "",
        seenActive: false,
      });
      showToast(kind === "cleaned" ? "已发起单张去字重新处理" : "已发起单张 Temu 图重新生成", "info");
      if (state.currentRunId === runId) {
        stopPolling();
        await fetchAndRenderRun(runId, state.pollToken, 4);
      }
    } catch (err) {
      showToast(`重新生成失败：${err.message}`, "error");
      if (btn && state.currentRunId === runId) btn.disabled = false;
    }
  }

  async function handleOpenFolder() {
    if (!state.currentRunId) return;
    const btn = $("open-folder-btn");
    btn.disabled = true;
    try {
      await apiFetch(`/api/runs/${encodePathSegment(state.currentRunId)}/open-folder`, { method: "POST" });
      showToast("已在 Finder 中打开任务目录", "success");
    } catch (err) {
      showToast(`打开文件夹失败：${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  }

  // Settings Modal
  async function openSettingsModal() {
    $("settings-error").classList.add("hidden");
    $("settings-modal").classList.remove("hidden");
    try {
      const cfg = await apiFetch("/api/settings");
      state.loadedSettings = cfg;
      $("set-max-shops").value = cfg.max_shops ?? 12;
      $("set-detail-shops").value = cfg.detail_shops ?? 3;
      $("set-max-per-shop").value = cfg.max_per_shop ?? 6;
      $("set-max-dedup").value = cfg.max_dedup_candidates ?? 45;
      $("set-max-cleaned").value = cfg.max_cleaned_images ?? 15;
      $("set-concurrency").value = cfg.nano_banana_concurrency ?? 5;
      $("set-default-preset").value = cfg.default_preset || "square_1_1";
      $("set-ai-engine").value = cfg.ai_engine || "agy_cli";
      $("set-agy-path").value = cfg.agy_path || "";
      $("set-agy-model").value = cfg.agy_model || "";
      $("set-onebound-key").value = cfg.onebound_api_key || "";
      $("set-gemini-key").value = cfg.gemini_api_key || "";
      $("set-gemini-url").value = cfg.gemini_base_url || "";
    } catch (err) {
      const el = $("settings-error");
      el.textContent = `读取设置失败：${err.message}`;
      el.classList.remove("hidden");
    }
  }

  function closeSettingsModal() {
    $("settings-modal").classList.add("hidden");
  }

  async function handleSaveSettings(event) {
    event.preventDefault();
    const errEl = $("settings-error");
    errEl.classList.add("hidden");

    const payload = {
      ...(state.loadedSettings || {}),
      max_shops: Number($("set-max-shops").value),
      detail_shops: Number($("set-detail-shops").value),
      max_per_shop: Number($("set-max-per-shop").value),
      max_dedup_candidates: Number($("set-max-dedup").value),
      max_cleaned_images: Number($("set-max-cleaned").value),
      nano_banana_concurrency: Number($("set-concurrency").value),
      default_preset: $("set-default-preset").value,
      ai_engine: $("set-ai-engine").value,
      agy_path: $("set-agy-path").value.trim(),
      agy_model: $("set-agy-model").value.trim(),
      onebound_api_key: $("set-onebound-key").value.trim(),
      gemini_api_key: $("set-gemini-key").value.trim(),
      gemini_base_url: $("set-gemini-url").value.trim(),
    };

    const btn = $("save-settings-btn");
    btn.disabled = true;
    try {
      const saved = await apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.loadedSettings = saved;
      closeSettingsModal();
      showToast("设置已保存", "success");
      await loadHealth();
    } catch (err) {
      errEl.textContent = `保存失败：${err.message}`;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  }

  // Event Wiring
  function bindEvents() {
    // Health & Settings
    $("open-settings-btn").addEventListener("click", openSettingsModal);
    $("close-settings-btn").addEventListener("click", closeSettingsModal);
    $("cancel-settings-btn").addEventListener("click", closeSettingsModal);
    $("settings-form").addEventListener("submit", handleSaveSettings);
    $("recheck-health-btn").addEventListener("click", loadHealth);

    // Lightbox
    $("close-lightbox-btn").addEventListener("click", closeLightbox);
    $("lightbox-modal").addEventListener("click", (e) => {
      if (e.target === $("lightbox-modal")) closeLightbox();
    });
    $("settings-modal").addEventListener("click", (e) => {
      if (e.target === $("settings-modal")) closeSettingsModal();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!$("lightbox-modal").classList.contains("hidden")) closeLightbox();
        else if (!$("settings-modal").classList.contains("hidden")) closeSettingsModal();
      }
    });

    // Sidebar navigation
    $("new-run-btn").addEventListener("click", showUploadView);
    $("back-to-upload-btn").addEventListener("click", showUploadView);
    $("refresh-runs-btn").addEventListener("click", loadRunsList);
    $("history-list").addEventListener("click", (e) => {
      const btn = e.target.closest(".history-item");
      if (!btn || !btn.dataset.runId) return;
      selectRun(btn.dataset.runId);
    });

    // Upload dropzone
    const dropzone = $("dropzone");
    const fileInput = $("source-file-input");
    dropzone.addEventListener("click", (e) => {
      if (
        e.target === fileInput
        || e.target.closest("#clear-img-btn")
        || e.target.closest("#replace-img-btn")
      ) {
        return;
      }
      fileInput.click();
    });
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener("click", (e) => e.stopPropagation());
    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      if (file) setSelectedFile(file);
    });
    $("replace-img-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      fileInput.click();
    });
    $("clear-img-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      clearSelectedFile();
    });
    ["dragenter", "dragover"].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.remove("dragover");
      });
    });
    dropzone.addEventListener("drop", (e) => {
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) setSelectedFile(file);
    });

    // Template editor & manual links
    $("template-editor-list").addEventListener("input", handleTemplateInput);
    $("reset-templates-btn").addEventListener("click", resetTemplates);
    $("manual-urls-input").addEventListener("input", updateManualUrlCounter);

    // Create / Resume / Cancel / Open folder
    $("create-run-form").addEventListener("submit", handleCreateRun);
    $("resume-run-btn").addEventListener("click", handleResumeRun);
    $("cancel-run-btn").addEventListener("click", handleCancelRun);
    $("cancel-verification-btn").addEventListener("click", handleCancelRun);
    $("open-folder-btn").addEventListener("click", handleOpenFolder);

    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        if (tab === "cleaned" || tab === "temu") {
          state.activeTab = tab;
          applyActiveTab();
        }
      });
    });

    // Delegated clicks inside results grids
    $("results-panel").addEventListener("click", (e) => {
      const modeBtn = e.target.closest('[data-action="toggle-cleaned-view"]');
      if (modeBtn) {
        e.stopPropagation();
        const itemId = modeBtn.dataset.itemId;
        const mode = modeBtn.dataset.mode;
        if (itemId && (mode === "orig" || mode === "cleaned")) {
          state.cleanedPreviewMode.set(itemId, mode);
          if (state.currentRun) {
            renderCleanedGrid(state.currentRun, ACTIVE_STATUSES.has(state.currentRun.status));
          }
        }
        return;
      }

      if (e.target.closest(".media-mode-switch")) {
        e.stopPropagation();
        return;
      }

      const regenBtn = e.target.closest('[data-action="regenerate"]');
      if (regenBtn) {
        e.stopPropagation();
        handleRegenerate(regenBtn.dataset.kind, regenBtn.dataset.itemId, regenBtn);
        return;
      }

      const cleanedMedia = e.target.closest('[data-action="lightbox-cleaned"]');
      if (cleanedMedia) {
        openCleanedLightbox(cleanedMedia.dataset.itemId);
        return;
      }

      const temuMedia = e.target.closest('[data-action="lightbox-temu"]');
      if (temuMedia) {
        openTemuLightbox(temuMedia.dataset.itemId);
      }
    });
  }

  async function init() {
    bindEvents();
    updateManualUrlCounter();
    await Promise.all([loadHealth(), loadRunsList()]);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
